"""
eventcal/conflicts.py — provider-conflict detection + records
(CALENDAR_DATA_QUALITY.md §4, Stage 5).

A conflict exists when two DIFFERENT sources assert incompatible values for
the same real-world event — the cluster (event_type, event_date ± 3 calendar
days):
  date_disagreement    different dates (1..3 days apart)
  time_disagreement    same date, decision/scheduled instants > 30 min apart
  cancel_vs_scheduled  one asserts CANCELLED while another asserts it scheduled

Two detection paths, because the store can hold one real-world event either way:
  * cross-head  two live event_v2 heads of one type from different sources
                (each source's uid_hint kept them apart);
  * within-head one head whose revisions carry assertions from two sources
                (the (type, date) match merged them): the LATEST assertion of
                each source is compared — a fetcher re-asserting its date over
                a manual correction is exactly the provider override §4 wants
                surfaced for review.

Records: event_conflict_v2 is append-only.  eventcal_verify (weekly) calls
record_conflicts(): a newly detected conflict gets an 'opened' row; an open
conflict the re-fetch no longer shows gets a 'closed' row whose basis names
that re-fetch.  Conflicts are never closed by time.  /api/calendar/health
lists every open conflict — the recorded ones and any detected since the last
verify run (recorded=False), so nothing waits a week to become visible.

Not done here (left to the resolution stage): the head-status downgrade to
PROVISIONAL while a conflict is open — the store's lifecycle rules forbid a
backward CONFIRMED -> PROVISIONAL transition and changing them is a separate
decision.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import EventConflictV2, EventRevisionV2, EventV2
from .store import utc_now_iso

log = logging.getLogger(__name__)

CLUSTER_DAYS = 3                       # data-quality §4: event_date ± 3 calendar days
TIME_TOLERANCE = dt.timedelta(minutes=30)


def _instant(ts: Optional[str]) -> Optional[dt.datetime]:
    if not ts:
        return None
    t = dt.datetime.fromisoformat(ts)
    return t if t.tzinfo is not None else t.replace(tzinfo=dt.timezone.utc)


def _side(uid: str, source_id: str, event_date: str, status: str, ts: Optional[str]) -> dict:
    return {"event_uid": uid, "event_date": event_date, "source_id": source_id, "status": status,
            "instant_utc": ts}


def _classify(a: dict, b: dict) -> Optional[str]:
    """The conflict kind between two assertions of one cluster, or None."""
    ca, cb = a["status"] == "CANCELLED", b["status"] == "CANCELLED"
    gap = abs((dt.date.fromisoformat(a["event_date"]) - dt.date.fromisoformat(b["event_date"])).days)
    if gap > CLUSTER_DAYS:
        return None
    if ca and cb:
        return None                                    # both withdrawn: they agree
    if ca != cb:
        return "cancel_vs_scheduled"
    if gap > 0:
        return "date_disagreement"
    ta, tb = _instant(a["instant_utc"]), _instant(b["instant_utc"])
    if ta is not None and tb is not None and abs(ta - tb) > TIME_TOLERANCE:
        return "time_disagreement"
    return None


def _key(kind: str, event_type: str, a: dict, b: dict) -> str:
    sides = sorted(f"{s['event_uid']}@{s['source_id']}" for s in (a, b))
    return f"{kind}|{event_type}|{sides[0]}|{sides[1]}"[:200]


def detect_conflicts(db: Session) -> list[dict]:
    """Every conflict the store shows right now (pure read)."""
    heads = list(db.execute(select(EventV2).order_by(EventV2.event_type, EventV2.event_date,
                                                     EventV2.event_uid)).scalars())
    out: dict[str, dict] = {}

    def add(kind, t, a, b, within):
        k = _key(kind, t, a, b)
        out.setdefault(k, {"conflict_key": k, "event_type": t, "kind": kind, "within_head": within,
                           "a": a, "b": b})

    # cross-head
    by_type: dict[str, list[EventV2]] = {}
    for h in heads:
        if h.status != "COMPLETED":
            by_type.setdefault(h.event_type, []).append(h)
    for t, rows in by_type.items():
        for i in range(len(rows)):
            for j in range(i + 1, len(rows)):
                ha, hb = rows[i], rows[j]
                if ha.source_id == hb.source_id:
                    continue
                a = _side(ha.event_uid, ha.source_id, ha.event_date, ha.status,
                          ha.decision_ts_utc or ha.event_ts_utc)
                b = _side(hb.event_uid, hb.source_id, hb.event_date, hb.status,
                          hb.decision_ts_utc or hb.event_ts_utc)
                kind = _classify(a, b)
                if kind:
                    add(kind, t, a, b, False)

    # within-head: latest assertion per source of one head
    live = {h.event_uid: h for h in heads if h.status != "COMPLETED"}
    latest: dict[str, dict[str, EventRevisionV2]] = {}
    for r in db.execute(select(EventRevisionV2).order_by(EventRevisionV2.event_uid,
                                                         EventRevisionV2.revision_seq)).scalars():
        if r.event_uid in live:
            latest.setdefault(r.event_uid, {})[r.source_id] = r
    for uid, per_src in latest.items():
        if len(per_src) < 2:
            continue
        srcs = sorted(per_src)
        for i in range(len(srcs)):
            for j in range(i + 1, len(srcs)):
                ra, rb = per_src[srcs[i]], per_src[srcs[j]]
                newer = ra if ra.revision_seq > rb.revision_seq else rb
                if newer.source_id.startswith("MANUAL_"):
                    # a later manual entry WITH basis re-confirmed one side (§4):
                    # resolved — until the other source re-asserts after it
                    continue
                a = _side(uid, ra.source_id, ra.event_date, ra.status, ra.decision_ts_utc or ra.event_ts_utc)
                b = _side(uid, rb.source_id, rb.event_date, rb.status, rb.decision_ts_utc or rb.event_ts_utc)
                kind = _classify(a, b)
                if kind:
                    add(kind, live[uid].event_type, a, b, True)
    return list(out.values())


def recorded_open(db: Session) -> dict[str, EventConflictV2]:
    """conflict_key -> its latest record row, for keys whose latest row is 'opened'."""
    last: dict[str, EventConflictV2] = {}
    for r in db.execute(select(EventConflictV2).order_by(EventConflictV2.id)).scalars():
        last[r.conflict_key] = r
    return {k: r for k, r in last.items() if r.action == "opened"}


def record_conflicts(db: Session, *, entered_by: str = "job:eventcal_verify",
                     now: Optional[dt.datetime] = None) -> dict:
    """Append 'opened' rows for newly detected conflicts and 'closed' rows for
    open ones the store no longer shows (closed by that re-fetch, never by
    time).  Flushes; the caller commits."""
    rec = (now.astimezone(dt.timezone.utc).isoformat(timespec="seconds") if now is not None
           else utc_now_iso())
    detected = {c["conflict_key"]: c for c in detect_conflicts(db)}
    open_ = recorded_open(db)
    opened, closed = [], []
    for k, c in detected.items():
        if k in open_:
            continue
        db.add(EventConflictV2(conflict_key=k, action="opened", recorded_at=rec, event_type=c["event_type"],
                               kind=c["kind"], detail=json.dumps({"a": c["a"], "b": c["b"],
                                                                   "within_head": c["within_head"]},
                                                                  sort_keys=True),
                               basis=f"detected by the store scan of {rec}: two sources assert "
                                     f"incompatible values ({c['kind']})",
                               entered_by=entered_by))
        opened.append(k)
        log.warning("eventcal conflict OPENED %s", k)
    for k, r in open_.items():
        if k in detected:
            continue
        db.add(EventConflictV2(conflict_key=k, action="closed", recorded_at=rec, event_type=r.event_type,
                               kind=r.kind, detail=r.detail,
                               basis=f"re-fetch/store scan of {rec} no longer shows the disagreement "
                                     "(one side re-confirmed or withdrawn)",
                               entered_by=entered_by))
        closed.append(k)
        log.info("eventcal conflict closed %s", k)
    db.flush()
    return {"detected": len(detected), "opened": opened, "closed": closed,
            "open": len(detected)}


def health_open_conflicts(db: Session) -> list[dict]:
    """Every open conflict for /api/calendar/health: each detected one (with
    its record when eventcal_verify has recorded it) and every recorded-open
    one the store no longer shows (still_detected=False — the next verify run
    closes it on that re-fetch's basis)."""
    try:
        open_ = recorded_open(db)
    except Exception:                                      # table absent on an old DB: detection still runs
        open_ = {}
    out = []
    for c in detect_conflicts(db):
        r = open_.get(c["conflict_key"])
        out.append({**c, "recorded": r is not None, "opened_at": r.recorded_at if r else None,
                    "still_detected": True})
    seen = {c["conflict_key"] for c in out}
    for k, r in open_.items():
        if k in seen:
            continue
        d = json.loads(r.detail)
        out.append({"conflict_key": k, "event_type": r.event_type, "kind": r.kind,
                    "within_head": d.get("within_head"), "a": d.get("a"), "b": d.get("b"),
                    "recorded": True, "opened_at": r.recorded_at, "still_detected": False})
    return out


__all__ = ["CLUSTER_DAYS", "TIME_TOLERANCE", "detect_conflicts", "recorded_open", "record_conflicts",
           "health_open_conflicts"]
