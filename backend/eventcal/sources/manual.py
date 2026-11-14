"""
eventcal/sources/manual.py — the manual-entry writer (CLI / admin-route backend).

CALENDAR_DATA_QUALITY.md §6: manual entries are first-class revisions, not a
side channel.  Required on every entry: operator identity (stored
"manual:<name>"), basis_url (the tier-1 page the human read — no basis, no
entry), a reason, and the asserted lifecycle status (COMPLETED only with an
announcement URL).  Corrections are again revisions; the change_note records
the user action, previous values, new values and the reason, so the revision
log shows exactly who asserted what, when, on what basis.

Also seeds the manual categories the spec names for Stage 2
(EVENT_SOURCE_REGISTER.md manual-entry table): the Union Budget Feb-1
convention as ESTIMATED, and the OPEC ministerial as TBA.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
from typing import Optional

from sqlalchemy.orm import Session

from .. import store
from ..normalize import NormalizedEvent, normalize_event

log = logging.getLogger(__name__)

# statuses a human may assert directly (data-quality §6); COMPLETED needs an
# announcement URL; REVISED is only ever set by the store itself.
ASSERTABLE = ("TBA", "ESTIMATED", "PROVISIONAL", "CONFIRMED", "CANCELLED")

# Part 13 admin actions.  "auto" (the default, and the only behaviour before
# Part 13): create when no event matches, else correct.  The explicit actions
# make the operator's intent part of the audit trail: create refuses an
# existing event, correct / confirm / cancel refuse a missing one, confirm
# asserts CONFIRMED and cancel CANCELLED without moving any date or time.
ACTIONS = ("auto", "create", "correct", "confirm", "cancel")
_ACTION_STATUS = {"confirm": "CONFIRMED", "cancel": "CANCELLED"}


class ManualEntryError(ValueError):
    pass


def _operator(entered_by: str) -> str:
    name = (entered_by or "").strip()
    if not name:
        raise ManualEntryError("entered_by (operator identity) is required")
    return name if name.startswith("manual:") else f"manual:{name}"


def _note(user_action: str, reason: str, basis_url: str, previous: dict, new: dict,
          overrides_official: Optional[dict] = None) -> str:
    """The audit-trail payload: user action, previous value, new value, reason
    (timestamp = the revision's recorded_at; identity = entered_by).  A
    correction of an event an OFFICIAL source asserted additionally carries
    `overrides_official` (that source's latest assertion of the fields) — the
    revision is flagged as a manual override, never a silent overwrite."""
    out = {"user_action": user_action, "reason": reason, "basis_url": basis_url,
           "previous": previous, "new": new}
    if overrides_official is not None:
        out["overrides_official"] = overrides_official
    return json.dumps(out, sort_keys=True)


def _official_ref(db: Session, event_uid: str) -> Optional[dict]:
    """The latest OFFICIAL (non-manual) assertion on the event, for the
    override flag: source, revision, when, and its values of the
    material/status fields (store.OVERRIDE_FIELDS)."""
    off = store.latest_official_revision(db, event_uid)
    if off is None:
        return None
    return {"source_id": off.source_id, "source_url": off.source_url, "revision_seq": off.revision_seq,
            "recorded_at": off.recorded_at, "entered_by": off.entered_by,
            "values": {f: getattr(off, f) for f in store.OVERRIDE_FIELDS}}


def manual_source_id(category: str) -> str:
    cat = (category or "").strip().upper()
    if not cat:
        raise ManualEntryError("category is required")
    return cat if cat.startswith("MANUAL_") else f"MANUAL_{cat}"


def ensure_manual_source(db: Session, *, category: str, name: str, basis_tier: int, country: str,
                         url: str, notes: Optional[str] = None):
    """Manual sources appear in event_source_v2 like any other; the tier is
    the tier of the BASIS the human cites (data-quality §6)."""
    return store.register_source(db, source_id=manual_source_id(category), name=name, tier=basis_tier,
                                 country=country, url=url, feed_type="manual",
                                 access_policy="manual entry; human reads the cited tier-1 basis",
                                 refresh_cadence="manual", notes=notes)


def manual_entry(db: Session, *, category: str, entered_by: str, basis_url: str, reason: str,
                 event_type: str, event_date: dt.date | str, status: str, title: str,
                 event_ts: Optional[dt.datetime | str] = None, origin_tz: Optional[str] = None,
                 meeting_start: Optional[dt.date | str] = None, meeting_end: Optional[dt.date | str] = None,
                 decision_ts: Optional[dt.datetime | str] = None,
                 announcement_url: Optional[str] = None,
                 known_at: Optional[dt.datetime | str] = None, known_at_basis: Optional[str] = None,
                 uid_hint: Optional[str] = None, backfilled: bool = False,
                 recorded_at: Optional[dt.datetime | str] = None, action: str = "auto"):
    """Create or correct one event by hand.  Returns the head row.

    * basis_url is mandatory — "heard it somewhere" is not enterable.
    * entered_by is stored as "manual:<name>"; fetch_log_id stays NULL.
    * If a matching event exists (uid_hint, else event_type+event_date) the
      entry is a manual_correction revision; otherwise a first discovery.
    * The change_note records user_action, previous and new values, and the
      operator's reason (data-quality §6 audit trail).
    * `action` (Part 13): auto | create | correct | confirm | cancel — the
      recorded user_action; see ACTIONS.
    * A correction of an event an official source asserted is flagged
      (`overrides_official` in the note: that source's values).  It never
      blocks the next official fetch: store.ingest applies it as usual and a
      disagreement surfaces as a provider conflict (data-quality §4)."""
    act = (action or "auto").strip().lower()
    if act not in ACTIONS:
        raise ManualEntryError(f"action must be one of {ACTIONS}, not {action!r}")
    if act in _ACTION_STATUS and (status or "").strip().upper() != _ACTION_STATUS[act]:
        raise ManualEntryError(f"action {act!r} asserts status {_ACTION_STATUS[act]}, not {status!r}")
    if not (basis_url or "").strip():
        raise ManualEntryError("basis_url is required: a manual entry with no cited basis is rejected")
    if not (reason or "").strip():
        raise ManualEntryError("a reason / note is required on every manual entry")
    who = _operator(entered_by)
    st = (status or "").strip().upper()
    if st == "COMPLETED":
        if not (announcement_url or "").strip():
            raise ManualEntryError("COMPLETED may be asserted only with an announcement URL")
    elif st not in ASSERTABLE:
        raise ManualEntryError(f"a manual entry may assert one of {ASSERTABLE} "
                               f"(or COMPLETED with an announcement URL), not {status!r}")
    src = manual_source_id(category)
    ev = normalize_event(event_type=event_type, event_date=event_date, status=st, title=title,
                         source_id=src, source_url=(announcement_url or basis_url),
                         event_ts=event_ts, origin_tz=origin_tz, meeting_start=meeting_start,
                         meeting_end=meeting_end, decision_ts=decision_ts, known_at=known_at,
                         known_at_basis=known_at_basis or f"manual entry citing {basis_url}",
                         uid_hint=uid_hint, backfilled=backfilled)
    existing = store.get_head(db, uid_hint) if uid_hint else None
    if existing is None and not uid_hint:
        existing = store._match_head(db, ev)
    if existing is None:
        if act in ("correct", "confirm", "cancel"):
            raise ManualEntryError(f"action {act!r}: no existing event matches"
                                   + (f" uid {uid_hint!r}" if uid_hint else " (give uid_hint = the event_uid)"))
        note = _note("create", reason, basis_url, {}, ev.snapshot())
        return store.insert_event(db, ev, entered_by=who, recorded_at=recorded_at, change_note=note)
    if act == "create":
        raise ManualEntryError(f"action 'create': event {existing.event_uid} already exists — use correct")
    old = {f: getattr(existing, f) for f in NormalizedEvent.SNAPSHOT_FIELDS}
    new = ev.snapshot()
    if act in _ACTION_STATUS:
        moved = [f for f in ("event_date", "event_ts_utc", "decision_ts_utc", "meeting_start", "meeting_end")
                 if new[f] != old[f]]
        if moved:
            raise ManualEntryError(f"action {act!r} never moves a date or time ({', '.join(moved)} differ "
                                   "from the event) — use correct")
    changed = {f: new[f] for f in NormalizedEvent.SNAPSHOT_FIELDS if new[f] != old[f]}
    official = _official_ref(db, existing.event_uid)
    note = _note("correct" if act == "auto" else act, reason, basis_url,
                 {f: old[f] for f in changed}, changed, overrides_official=official)
    store.revise_event(db, existing.event_uid, new, entered_by=who, change_kind="manual_correction",
                       recorded_at=recorded_at, change_note=note)
    return existing


# ── Stage-2 seeded manual categories ──────────────────────────────────────────

def next_budget_date(today: dt.date) -> dt.date:
    """Union Budget Feb-1 convention (since 2017; weekends included — NSE held
    a special session Sun Feb 1 2026)."""
    feb1 = dt.date(today.year, 2, 1)
    return feb1 if feb1 >= today else dt.date(today.year + 1, 2, 1)


def seed_manual_categories(db: Session, *, today: Optional[dt.date] = None,
                           entered_by: str = "manual:seed",
                           opec_window_date: Optional[dt.date | str] = None) -> dict:
    """Seed the two manual categories the spec names for Stage 2 (idempotent):

    * UNION_BUDGET at the next Feb 1 as ESTIMATED — date from convention, not
      an official document; CONFIRMED later via the PIB session announcement.
    * OPEC ministerial as TBA — known to exist, date only a window; the
      tier-4-reported window date needs tier-1 confirmation before CONFIRMED.
    """
    today = today or dt.date.today()
    ensure_manual_source(db, category="UNION_BUDGET", name="Union Budget / Economic Survey (manual, PIB basis)",
                         basis_tier=1, country="India", url="https://www.indiabudget.gov.in/",
                         notes="Feb-1 convention pre-seeded ESTIMATED; CONFIRMED via PIB ~2-4 weeks ahead")
    ensure_manual_source(db, category="OPEC", name="OPEC/OPEC+ ministerial (manual; opec.org 402s automation)",
                         basis_tier=1, country="International", url="https://www.opec.org/press-releases.html",
                         notes="date appears only in the previous meeting's press release; tier-4 media is discovery only")
    out = {"budget_seeded": False, "opec_seeded": False}
    budget_date = next_budget_date(today)
    budget_uid = f"UNION_BUDGET:{budget_date.isoformat()}:1"
    if store.get_head(db, budget_uid) is None:
        manual_entry(db, category="UNION_BUDGET", entered_by=entered_by,
                     basis_url="https://www.indiabudget.gov.in/",
                     reason="Feb-1 convention (every Budget since 2017) — ESTIMATED until the PIB "
                            "Budget-session announcement confirms the date",
                     event_type="UNION_BUDGET", event_date=budget_date, status="ESTIMATED",
                     title=f"Union Budget {budget_date.year} (Feb-1 convention)",
                     origin_tz="Asia/Kolkata", uid_hint=budget_uid)
        out["budget_seeded"] = True
    opec_date = opec_window_date or dt.date(2026, 11, 29)   # secondary-report window, unconfirmed
    opec_date = dt.date.fromisoformat(opec_date) if isinstance(opec_date, str) else opec_date
    if opec_window_date is None and opec_date < today:
        # the hard-coded default window is already past: seeding it would
        # insert a TBA event in the past, and inventing a future date would be
        # a PIT bug — skip with a notice until a real window is supplied
        log.info("seed_manual_categories: default OPEC window %s is already past (today %s) "
                 "— skipping the OPEC seed; supply opec_window_date to seed it",
                 opec_date.isoformat(), today.isoformat())
    else:
        opec_uid = f"OPEC_MINISTERIAL:{opec_date.isoformat()}:1"
        if store.get_head(db, opec_uid) is None:
            manual_entry(db, category="OPEC", entered_by=entered_by,
                         basis_url="https://www.opec.org/press-releases.html",
                         reason="next ministerial known to exist; date is only a secondary-report window "
                                "(tier-4 discovery) — TBA until confirmed against the OPEC press release",
                         event_type="OPEC_MINISTERIAL", event_date=opec_date, status="TBA",
                         title="OPEC/OPEC+ ministerial meeting (date window, unconfirmed)",
                         uid_hint=opec_uid)
            out["opec_seeded"] = True
    db.flush()
    return out


__all__ = ["manual_entry", "ensure_manual_source", "manual_source_id", "seed_manual_categories",
           "next_budget_date", "ManualEntryError", "ASSERTABLE", "ACTIONS"]
