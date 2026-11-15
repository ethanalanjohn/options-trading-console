"""
eventcal/store.py — ALL writes to the event_v2 family go through here.

Invariants (spec §6, data-quality §1–§3):
  * event_revision_v2 is the source of truth; the event_v2 head is a projection
    of the latest revision, maintained in the SAME transaction as the revision
    append (insert_event / revise_event flush both, the caller's commit covers
    both or neither).
  * Revisions are full field snapshots, never diffs; there is no edit path and
    no delete path (SQLite triggers abort UPDATE/DELETE mechanically).
  * Lifecycle transitions outside the data-quality §1 diagram are rejected.
  * A date/time change on a CONFIRMED (or already REVISED) event sets head
    status REVISED — never a silent re-confirmation.
  * Idempotent re-ingest: unchanged content writes ONE fetch-log row with
    outcome 'unchanged' and ZERO revisions.
  * PIT: as_of(db, T) = per event_uid the latest revision with recorded_at <= T;
    uids whose first revision is after T do not exist at T; backfilled heads
    additionally require known_at <= T (the known_by() discipline).
"""
from __future__ import annotations

import datetime as dt
import logging
from typing import Optional, Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from .dedup import cluster_key
from .models import CHANGE_KINDS, STATUSES, EventFetchLogV2, EventRevisionV2, EventSourceV2, EventV2
from .normalize import NormalizedEvent, make_event_uid, to_utc_iso

log = logging.getLogger(__name__)

_FAILURE_OUTCOMES = ("parse_failed", "blocked", "timeout")
_TERMINAL = ("CANCELLED", "COMPLETED")
_CHAIN = {"TBA": 0, "ESTIMATED": 1, "PROVISIONAL": 2, "CONFIRMED": 3}


class StoreError(ValueError):
    pass


class TransitionError(StoreError):
    pass


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _canon(instant: dt.datetime | str) -> str:
    """Canonical UTC ISO string for comparisons (all recorded_at values are
    written in this exact format, so string order == time order)."""
    return to_utc_iso(instant, "UTC") if isinstance(instant, str) or instant.tzinfo is None \
        else instant.astimezone(dt.timezone.utc).isoformat(timespec="seconds")


# ── lifecycle transitions (CALENDAR_DATA_QUALITY.md §1) ───────────────────────

def allowed_transition(cur: str, new: str) -> bool:
    """Forward skips along TBA→ESTIMATED→PROVISIONAL→CONFIRMED→COMPLETED are
    allowed; backward moves are not; CONFIRMED⇄REVISED per the diagram; any
    non-terminal may CANCEL; CANCELLED/COMPLETED are terminal."""
    if cur not in STATUSES or new not in STATUSES:
        return False
    if cur in _TERMINAL:
        return False
    if new == cur:
        return True
    if new == "CANCELLED":
        return True
    if new == "COMPLETED":
        return True                                        # forward skip from any live state
    if new == "REVISED":
        return cur in ("CONFIRMED", "REVISED")
    if cur == "REVISED":
        return new == "CONFIRMED"                          # re-confirmation after change
    return _CHAIN[new] > _CHAIN[cur]                       # strict forward moves only


def _check_transition(event_uid: str, cur: str, new: str, change_kind: str, *,
                      reopen_manual_cancel: bool = False) -> None:
    if cur in _TERMINAL and new == cur and change_kind == "verify":
        return                                             # re-verifying a terminal row is fine
    if reopen_manual_cancel and cur == "CANCELLED" and new not in _TERMINAL:
        return                                             # official precedence over a MANUAL cancel (§8)
    if not allowed_transition(cur, new):
        raise TransitionError(f"{event_uid}: status transition {cur} -> {new} is not allowed "
                              "(CALENDAR_DATA_QUALITY.md §1)")


# ── source register ───────────────────────────────────────────────────────────

def register_source(db: Session, *, source_id: str, name: str, tier: int, country: str, url: str,
                    feed_type: str, access_policy: str, refresh_cadence: str, enabled: bool = True,
                    verified_at: Optional[str] = None, notes: Optional[str] = None) -> EventSourceV2:
    """Insert the register row if absent (idempotent on source_id)."""
    row = db.execute(select(EventSourceV2).where(EventSourceV2.source_id == source_id)).scalar_one_or_none()
    if row is not None:
        return row
    row = EventSourceV2(source_id=source_id, name=name, tier=tier, country=country, url=url,
                        feed_type=feed_type, access_policy=access_policy, refresh_cadence=refresh_cadence,
                        enabled=enabled, verified_at=verified_at, notes=notes)
    db.add(row)
    db.flush()
    return row


# ── reads ─────────────────────────────────────────────────────────────────────

def get_head(db: Session, event_uid: str) -> Optional[EventV2]:
    return db.execute(select(EventV2).where(EventV2.event_uid == event_uid)).scalar_one_or_none()


def revisions_of(db: Session, event_uid: str) -> list[EventRevisionV2]:
    return list(db.execute(select(EventRevisionV2).where(EventRevisionV2.event_uid == event_uid)
                           .order_by(EventRevisionV2.revision_seq)).scalars())


MANUAL_SOURCE_PREFIX = "MANUAL_"
OVERRIDE_FIELDS = ("event_date", "event_ts_utc", "decision_ts_utc", "meeting_start", "meeting_end", "status")


def is_manual_source(source_id: Optional[str]) -> bool:
    return (source_id or "").startswith(MANUAL_SOURCE_PREFIX)


def latest_official_revision(db: Session, event_uid: str, *, source_id: Optional[str] = None,
                             before_seq: Optional[int] = None) -> Optional[EventRevisionV2]:
    """The latest revision of `event_uid` asserting an OFFICIAL (non-manual)
    source's values — i.e. whose snapshot source_id is not MANUAL_* (a
    fetcher's verify stamp over a manual head copies the manual snapshot and
    is therefore not an official assertion).  Read only."""
    q = select(EventRevisionV2).where(EventRevisionV2.event_uid == event_uid,
                                      EventRevisionV2.source_id.notlike(MANUAL_SOURCE_PREFIX + "%"))
    if source_id is not None:
        q = q.where(EventRevisionV2.source_id == source_id)
    if before_seq is not None:
        q = q.where(EventRevisionV2.revision_seq < before_seq)
    return db.execute(q.order_by(EventRevisionV2.revision_seq.desc())).scalars().first()


# ── writes ────────────────────────────────────────────────────────────────────

def _snapshot_of_head(head: EventV2) -> dict:
    return {f: getattr(head, f) for f in NormalizedEvent.SNAPSHOT_FIELDS}


def _append_revision(db: Session, *, event_uid: str, revision_seq: int, recorded_at: str,
                     snapshot: dict, change_kind: str, change_note: Optional[str],
                     entered_by: str, fetch_log_id: Optional[int]) -> EventRevisionV2:
    if change_kind not in CHANGE_KINDS:
        raise StoreError(f"unknown change_kind {change_kind!r}")
    rev = EventRevisionV2(event_uid=event_uid, revision_seq=revision_seq, recorded_at=recorded_at,
                          change_kind=change_kind, change_note=change_note, entered_by=entered_by,
                          fetch_log_id=fetch_log_id, **snapshot)
    db.add(rev)
    return rev


def insert_event(db: Session, ev: NormalizedEvent, *, entered_by: str,
                 recorded_at: Optional[dt.datetime | str] = None,
                 fetch_log_id: Optional[int] = None,
                 change_note: Optional[str] = None) -> EventV2:
    """First discovery: head row + revision 1 (change_kind='discovered') in one
    transaction.  The event_uid is assigned here and never changes."""
    if ev.status == "REVISED":
        raise StoreError("a first discovery cannot assert REVISED — REVISED is set by the store "
                         "when a confirmed date/time later changes")
    if ev.status not in STATUSES:
        raise StoreError(f"unknown status {ev.status!r}")
    rec = _canon(recorded_at) if recorded_at is not None else utc_now_iso()
    if ev.uid_hint:
        uid = ev.uid_hint
        if get_head(db, uid) is not None:
            raise StoreError(f"event_uid {uid} already exists — use revise_event / ingest")
    else:
        seq = 1
        while get_head(db, make_event_uid(ev.event_type, ev.event_date, seq)) is not None:
            seq += 1
        uid = make_event_uid(ev.event_type, ev.event_date, seq)
    snap = ev.snapshot()
    head = EventV2(event_uid=uid, cluster_key=cluster_key(ev.event_type, ev.event_date),
                   first_discovered=rec, last_verified=None, backfilled=ev.backfilled,
                   revision_seq=1, gate_exported=False, **snap)
    db.add(head)
    _append_revision(db, event_uid=uid, revision_seq=1, recorded_at=rec, snapshot=snap,
                     change_kind="discovered", change_note=change_note, entered_by=entered_by,
                     fetch_log_id=fetch_log_id)
    db.flush()
    return head


_MATERIAL_DATE = ("event_date", "meeting_start", "meeting_end")
_MATERIAL_TIME = ("event_ts_utc", "decision_ts_utc")
_MATERIAL = frozenset(_MATERIAL_DATE + _MATERIAL_TIME)


def _infer_change_kind(diff: set[str], old_status: str, new_status: str) -> str:
    if new_status != old_status and new_status == "CANCELLED":
        return "cancel"
    if new_status != old_status and new_status == "COMPLETED":
        return "complete"
    if diff & set(_MATERIAL_DATE):
        return "date_change"
    if diff & set(_MATERIAL_TIME):
        return "time_change"
    if "status" in diff:
        return "status_change"
    return "verify"


def _plan_revision(event_uid: str, old: dict, changes: dict | NormalizedEvent,
                   change_kind: Optional[str], *, reopen_manual_cancel: bool = False) -> tuple[dict, str]:
    """Pure planning step shared by revise_event and ingest's per-event
    pre-check: the full post-revision snapshot plus the change kind, with the
    lifecycle rules applied.  Raises StoreError/TransitionError and writes
    nothing."""
    delta = changes.snapshot() if isinstance(changes, NormalizedEvent) else dict(changes)
    unknown = set(delta) - set(NormalizedEvent.SNAPSHOT_FIELDS)
    if unknown:
        raise StoreError(f"not snapshot fields: {sorted(unknown)}")
    new = {**old, **delta}
    diff = {f for f in NormalizedEvent.SNAPSHOT_FIELDS if new[f] != old[f]}
    if new["status"] not in STATUSES:
        raise StoreError(f"unknown status {new['status']!r}")
    kind = change_kind or _infer_change_kind(diff, old["status"], new["status"])
    # material date/time change after confirmation => REVISED (even if the
    # source still says CONFIRMED).  Keyed on the ACTUAL field diff, never on
    # the declared change_kind, so EVERY change source is covered — a
    # manual_correction that moves a confirmed date must not stay CONFIRMED.
    if (diff & _MATERIAL) and old["status"] in ("CONFIRMED", "REVISED") \
            and new["status"] in ("CONFIRMED", "REVISED"):
        new["status"] = "REVISED"
    _check_transition(event_uid, old["status"], new["status"], kind, reopen_manual_cancel=reopen_manual_cancel)
    return new, kind


def revise_event(db: Session, event_uid: str, changes: dict | NormalizedEvent, *,
                 entered_by: str, change_kind: Optional[str] = None,
                 recorded_at: Optional[dt.datetime | str] = None,
                 fetch_log_id: Optional[int] = None,
                 change_note: Optional[str] = None,
                 reopen_manual_cancel: bool = False) -> EventRevisionV2:
    """Append one full-snapshot revision (head's current fields overlaid with
    `changes`) and project it onto the head — one transaction, no edit path.

    A material date/time change while the head is CONFIRMED/REVISED forces
    head status REVISED even when the source re-asserts CONFIRMED (data-quality
    §1: never silently 'PROVISIONAL again', never a silent re-confirmation)."""
    head = get_head(db, event_uid)
    if head is None:
        raise StoreError(f"unknown event_uid {event_uid}")
    old = _snapshot_of_head(head)
    new, kind = _plan_revision(event_uid, old, changes, change_kind, reopen_manual_cancel=reopen_manual_cancel)
    rec = _canon(recorded_at) if recorded_at is not None else utc_now_iso()
    rev = _append_revision(db, event_uid=event_uid, revision_seq=head.revision_seq + 1,
                           recorded_at=rec, snapshot=new, change_kind=kind,
                           change_note=change_note, entered_by=entered_by, fetch_log_id=fetch_log_id)
    for f, v in new.items():                               # head = projection of the latest revision
        setattr(head, f, v)
    head.revision_seq = rev.revision_seq
    head.cluster_key = cluster_key(new["event_type"], new["event_date"])
    if kind == "verify":
        head.last_verified = rec
    db.flush()
    return rev


# ── fetch logging + idempotent ingest ─────────────────────────────────────────

def record_fetch_failure(db: Session, *, source_id: str, url: str, outcome: str, error: str,
                         fetched_at: Optional[dt.datetime | str] = None,
                         http_status: Optional[int] = None,
                         latency_ms: Optional[int] = None) -> EventFetchLogV2:
    """A failed fetch/parse is a first-class, append-only log row — never a
    silent empty success (EVENT_SOURCE_REGISTER.md general rules)."""
    if outcome not in _FAILURE_OUTCOMES:
        raise StoreError(f"failure outcome must be one of {_FAILURE_OUTCOMES}, not {outcome!r}")
    row = EventFetchLogV2(source_id=source_id, url=url, http_status=http_status, outcome=outcome,
                          fetched_at=_canon(fetched_at) if fetched_at is not None else utc_now_iso(),
                          error=error, latency_ms=latency_ms)
    db.add(row)
    db.flush()
    return row


def record_detection(db: Session, *, source_id: str, url: str, outcome: str,
                     content_sha256: Optional[str], events_seen: int,
                     fetched_at: Optional[dt.datetime | str] = None,
                     http_status: Optional[int] = 200,
                     latency_ms: Optional[int] = None) -> EventFetchLogV2:
    """A successful poll of a DETECTION channel (RBI_PRESS_RSS: press-release
    items, no forward calendar) — ONE append-only fetch-log row, never an
    event_v2 head or revision.  events_seen = items the channel's filter
    matched; events_new / events_revised are 0 by construction.  Written
    inside a SAVEPOINT like store.ingest, so a failed insert leaves nothing."""
    if outcome not in ("ok", "unchanged"):
        raise StoreError(f"detection outcome must be 'ok' or 'unchanged', not {outcome!r}")
    with db.begin_nested():
        row = EventFetchLogV2(source_id=source_id, url=url, http_status=http_status, outcome=outcome,
                              fetched_at=_canon(fetched_at) if fetched_at is not None else utc_now_iso(),
                              content_sha256=content_sha256, events_seen=events_seen, events_new=0,
                              events_revised=0, latency_ms=latency_ms)
        db.add(row)
        db.flush()
    return row


def _match_head(db: Session, ev: NormalizedEvent) -> Optional[EventV2]:
    """The existing head this assertion is about: the fetcher's stable
    uid_hint when given, else the (event_type, event_date) head (dedup rule 1:
    two providers listing the same print are ONE event)."""
    if ev.uid_hint:
        return get_head(db, ev.uid_hint)
    rows = list(db.execute(select(EventV2).where(EventV2.event_type == ev.event_type,
                                                 EventV2.event_date == ev.event_date)
                           .order_by(EventV2.id)).scalars())
    return rows[0] if rows else None


def _is_unchanged(head: EventV2, ev: NormalizedEvent) -> bool:
    old = _snapshot_of_head(head)
    new = ev.snapshot()
    diff = {f for f in NormalizedEvent.SNAPSHOT_FIELDS if new[f] != old[f]}
    if not diff:
        return True
    # a REVISED head re-asserted as CONFIRMED with identical material fields is
    # the same assertion — the REVISED flag is ours, not the source's
    if diff == {"status"} and old["status"] == "REVISED" and new["status"] == "CONFIRMED":
        return True
    # a LOWER-confidence source re-asserting identical material date/time
    # fields after a higher-confidence assertion (e.g. the ARC's eternal
    # PROVISIONAL after the register's PIB workflow manually CONFIRMED the
    # date) is the same knowledge, not a backward transition
    old_rank, new_rank = _CHAIN.get(old["status"]), _CHAIN.get(new["status"])
    return (old_rank is not None and new_rank is not None
            and new_rank < old_rank and not (diff & _MATERIAL))


def reopens_manual_cancel(head: EventV2, source_id: str) -> bool:
    """CALENDAR_DATA_QUALITY.md §4/§8 precedence: an OFFICIAL (non-manual)
    source re-asserting an event whose head a MANUAL entry CANCELLED.  A
    human's cancellation must never block the official feed, so this one
    terminal state may be left by that source's assertion (the disagreement
    then shows as a cancel_vs_scheduled provider conflict for review).  An
    official cancellation stays terminal, and a manual one is never re-opened
    by another manual entry."""
    return head.status == "CANCELLED" and is_manual_source(head.source_id) and not is_manual_source(source_id)


REOPEN_NOTE = ("official re-assertion over a MANUAL cancellation (CALENDAR_DATA_QUALITY.md §4/§8): applied — the "
               "manual entry stays in the revision chain and the disagreement is a provider conflict for review")


VERIFY_NOTE = ("eventcal_verify re-verification: the live source still asserts these exact fields "
               "(last_verified stamp)")


def ingest(db: Session, *, source_id: str, url: str, events: Sequence[NormalizedEvent],
           fetched_at: Optional[dt.datetime | str] = None, http_status: Optional[int] = 200,
           content_sha256: Optional[str] = None, latency_ms: Optional[int] = None,
           entered_by: Optional[str] = None, verify: bool = False,
           verify_note: Optional[str] = None) -> EventFetchLogV2:
    """One successful fetch's normalized events → heads/revisions + ONE
    fetch-log row, all in one transaction.

    Idempotence (Stage-2 acceptance b): unchanged content — by content sha256
    short-circuit or field-by-field comparison — yields outcome 'unchanged'
    and ZERO revisions.  A changed date yields exactly one revision with
    change_kind=date_change and head status REVISED (acceptance c).

    Atomicity: the whole batch runs inside a SAVEPOINT (db.begin_nested), so a
    mid-batch failure rolls EVERY row of this ingest back — regardless of the
    caller's commit discipline — and one honest outcome='ingest_failed' row is
    written instead.  A per-event impossible lifecycle transition does NOT
    abort the batch: it is skipped, excluded from the new/revised counts, and
    recorded on the fetch-log row's error field as an anomaly.

    verify=True (Stage 5, the weekly eventcal_verify pass): the content-sha
    short-circuit is skipped and every head the source still asserts with
    IDENTICAL fields gets one change_kind='verify' revision carrying the
    head's own snapshot (so a REVISED flag or a manual CONFIRMED is kept,
    never overwritten by the source's status) — the store's verify path, which
    stamps last_verified.  Material changes are handled exactly as in a normal
    ingest.  events_revised counts every revision appended (material + verify);
    revision_kind_counts(fetch_log_id) splits them."""
    rec = _canon(fetched_at) if fetched_at is not None else utc_now_iso()
    who = entered_by or f"fetcher:{source_id}"

    def _log(outcome: str, n_new: int, n_rev: int, error: Optional[str] = None) -> EventFetchLogV2:
        # the fetch log is append-only (trigger-enforced), so the row is built
        # complete and INSERTed once — never updated afterwards
        row = EventFetchLogV2(source_id=source_id, url=url, fetched_at=rec, http_status=http_status,
                              outcome=outcome, content_sha256=content_sha256, events_seen=len(events),
                              events_new=n_new, events_revised=n_rev, latency_ms=latency_ms,
                              error=error)
        db.add(row)
        db.flush()
        return row

    if content_sha256 is not None and not verify:
        last = db.execute(select(EventFetchLogV2)
                          .where(EventFetchLogV2.source_id == source_id,
                                 EventFetchLogV2.outcome.in_(("ok", "unchanged")))
                          .order_by(EventFetchLogV2.id.desc())).scalars().first()
        if last is not None and last.content_sha256 == content_sha256:
            return _log("unchanged", 0, 0)
    try:
        with db.begin_nested():                            # SAVEPOINT: all-or-nothing batch
            # pass 1 (read-only): decide per event — new head, revision,
            # unchanged, or a per-event lifecycle anomaly (pre-checked so the
            # counts on the log row are honest BEFORE it is inserted)
            actions: list[tuple[str, NormalizedEvent, Optional[str]]] = []
            anomalies: list[str] = []
            n_new = n_rev = 0
            stamped: set[str] = set()
            stamps: list[tuple[NormalizedEvent, str]] = []
            reopen: set[str] = set()
            for ev in events:
                head = _match_head(db, ev)
                if head is None:
                    actions.append(("new", ev, None))
                    n_new += 1
                elif _is_unchanged(head, ev):
                    if verify and head.event_uid not in stamped:
                        stamped.add(head.event_uid)
                        stamps.append((ev, head.event_uid))
                else:
                    ro = reopens_manual_cancel(head, source_id)
                    try:
                        _plan_revision(head.event_uid, _snapshot_of_head(head), ev, None, reopen_manual_cancel=ro)
                    except TransitionError as exc:
                        anomalies.append(str(exc))
                        log.warning("ingest %s: per-event anomaly (skipped, not counted): %s",
                                    source_id, exc)
                        continue
                    actions.append(("revise", ev, head.event_uid))
                    if ro:
                        reopen.add(head.event_uid)
                    n_rev += 1
            # verify stamps for heads this batch does not revise anyway (a
            # revision re-checks the head by itself)
            touched = {uid for kind, _, uid in actions if kind == "revise"}
            for ev, uid in stamps:
                if uid not in touched:
                    actions.append(("stamp", ev, uid))
                    n_rev += 1
            outcome = "unchanged" if (n_new == 0 and n_rev == 0 and not anomalies) else "ok"
            log_row = _log(outcome, n_new, n_rev,
                           error=("anomalies: " + "; ".join(anomalies)) if anomalies else None)
            # pass 2: writes, each revision carrying the fetch-log id as provenance
            for kind, ev, uid in actions:
                if kind == "new":
                    insert_event(db, ev, entered_by=who, recorded_at=rec, fetch_log_id=log_row.id)
                elif kind == "stamp":
                    revise_event(db, uid, {}, entered_by=who, change_kind="verify", recorded_at=rec,
                                 fetch_log_id=log_row.id, change_note=verify_note or VERIFY_NOTE)
                elif uid in reopen:
                    revise_event(db, uid, ev, entered_by=who, recorded_at=rec, fetch_log_id=log_row.id,
                                 change_note=REOPEN_NOTE, reopen_manual_cancel=True)
                else:
                    revise_event(db, uid, ev, entered_by=who, recorded_at=rec, fetch_log_id=log_row.id)
            db.flush()
    except Exception as exc:
        # the SAVEPOINT rolled back every row of this batch (including its own
        # 'ok' log row); record the failure honestly — zero partial writes
        # survive the caller's commit, only this one 'ingest_failed' row
        db.add(EventFetchLogV2(source_id=source_id, url=url, fetched_at=rec,
                               http_status=http_status, outcome="ingest_failed",
                               content_sha256=content_sha256, events_seen=len(events),
                               events_new=0, events_revised=0, latency_ms=latency_ms,
                               error=f"{type(exc).__name__}: {exc}"))
        db.flush()
        raise
    return log_row


def revision_kind_counts(db: Session, fetch_log_id: Optional[int]) -> dict[str, int]:
    """change_kind -> number of revisions one fetch appended (provenance via
    event_revision_v2.fetch_log_id).  'discovered' rows are the new events;
    'verify' rows are re-verifications (content bytes changed or a weekly
    verify stamp, material fields unchanged); every other kind is a material
    or lifecycle revision."""
    if fetch_log_id is None:
        return {}
    from sqlalchemy import func
    rows = db.execute(select(EventRevisionV2.change_kind, func.count())
                      .where(EventRevisionV2.fetch_log_id == fetch_log_id)
                      .group_by(EventRevisionV2.change_kind)).all()
    return {k: int(n) for k, n in rows}


# ── point-in-time reconstruction ──────────────────────────────────────────────

def as_of(db: Session, instant: dt.datetime | str) -> dict[str, EventRevisionV2]:
    """The point-in-time view at `instant` (spec §6 PIT query contract): for
    each event_uid the revision with the greatest revision_seq where
    recorded_at <= T; a uid whose first revision is after T does not exist at
    T; backfilled heads additionally require a citable known_at <= T (the
    known_by() discipline — rows failing it are hindsight-only and invisible)."""
    T = _canon(instant)
    rows = db.execute(select(EventRevisionV2).where(EventRevisionV2.recorded_at <= T)
                      .order_by(EventRevisionV2.event_uid, EventRevisionV2.revision_seq)).scalars()
    return as_of_from(rows, lambda: {h.event_uid for h in
                                     db.execute(select(EventV2).where(EventV2.backfilled.is_(True))).scalars()},
                      instant)


def as_of_from(revisions, backfilled, instant: dt.datetime | str) -> dict[str, EventRevisionV2]:
    """store.as_of over pre-read rows: `revisions` ordered by (event_uid,
    revision_seq) — rows recorded after T are skipped here, so the full table
    read once serves every T of a /risk/range request — and `backfilled` (a
    set of backfilled head uids, or a callable returning it)."""
    T = _canon(instant)
    out: dict[str, EventRevisionV2] = {}
    for rev in revisions:
        if rev.recorded_at is not None and rev.recorded_at <= T:
            out[rev.event_uid] = rev                       # ordered: last wins per uid
    if not out:
        return out
    if callable(backfilled):
        backfilled = backfilled()
    for uid in list(out):
        if uid in backfilled:
            ka = out[uid].known_at
            if ka is None or _canon(ka) > T:
                del out[uid]                               # hindsight-only at T
    return out


__all__ = ["StoreError", "TransitionError", "allowed_transition", "register_source", "get_head",
           "is_manual_source", "latest_official_revision", "MANUAL_SOURCE_PREFIX", "OVERRIDE_FIELDS",
           "revisions_of", "insert_event", "revise_event", "record_fetch_failure", "record_detection", "ingest",
           "revision_kind_counts", "VERIFY_NOTE", "REOPEN_NOTE", "reopens_manual_cancel",
           "as_of", "as_of_from", "utc_now_iso"]
