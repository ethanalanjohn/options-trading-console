"""
eventcal/service.py — the read API used by backend/api/routes/calendar.py
(Stage 3, spec §3).  Upcoming sessions × events × windows.

Design rule (spec §1): the gate path is never rewired.  Session mapping and
PIT coverage are NOT reimplemented here — every number comes from
`backend.rules.events.EventCalendar.window()` / `covered()` /
`event_session()`, the test-pinned PIT core, called on the same calendar the
gate itself reads (event_calendar_v1 when seeded, else the definitions seed —
the exact selection rule of rules/experiment.py).  event_v2 reads go through
the eventcal store/models.

Risk scores (Stage 4, PROVISIONAL) are computed only by eventcal/scoring.py
and served only by /api/calendar/risk[/range]: anything here shaped like a
risk cell carries the reference state RISK_SCORING_REF, never a number, and
UNKNOWN/UNAVAILABLE is always a distinct state — never rendered as LOW.
"""
from __future__ import annotations

import datetime as dt
import re
from typing import Optional, Sequence

import pytz
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.feed.calendar import is_trading_day, next_trading_day
from backend.rules import events as EV
from backend.rules.registry import RULE_VERSIONS

from .models import STATUSES, EventFetchLogV2, EventRevisionV2, EventSourceV2, EventV2
from . import store

IST = pytz.timezone("Asia/Kolkata")
UTC = dt.timezone.utc

# The live locked rule config is version 4: the decision fires at 15:00 IST.
DECISION_TIME_IST = dt.time(15, 0)

# The gate's per-profile exclusion windows run 0..3 session offsets.
MAX_OFFSET = 3

# Stage 4 is live: scores (PROVISIONAL) are served per decision session by
# /api/calendar/risk and /api/calendar/risk/range only.  An event row or an
# /upcoming session carries this reference STATE instead — never a number.
RISK_SCORING_REF = {"state": "SEE_RISK_ENDPOINT",
                    "endpoint": "/api/calendar/risk",
                    "range_endpoint": "/api/calendar/risk/range",
                    "note": ("Stage-4 scores (PROVISIONAL) are per decision session at /api/calendar/risk; "
                             "this row carries no score of its own")}

# Feed-health states (CALENDAR_DATA_QUALITY.md §5) + the honest never-fetched one,
# and REPLAY_ONLY: only offline-fixture replays are logged — no live fetch ever.
HEALTH_STATES = ("OK", "STALE", "BLOCKED", "PARSE_FAILED", "NEVER_FETCHED", "REPLAY_ONLY", "DISABLED")

# scripts/eventcal_ingest.py --offline-fixtures logs its rows under this url
# prefix; such a row is never a live fetch, success or failure.
REPLAY_URL_PREFIX = "fixture:"

_CADENCE_DAYS = {"daily": 1, "weekly": 7, "quarterly": 92, "manual": None}

# Stage-2 run_fetch files every OSError (urllib's HTTPError included) under
# outcome 'timeout'; data-quality §5 says HTTP 402/403/anti-bot is BLOCKED, so
# health derives BLOCKED from the logged error text as well as the outcome.
_BLOCKED_HTTP = re.compile(r"HTTP Error (402|403|429)\b")

# Per-source schedule-horizon flag threshold (data-quality §5: within 15 sessions).
HORIZON_WARN_SESSIONS = 15

_CONFIRMED_GRADE = ("CONFIRMED", "REVISED", "COMPLETED")
_PROVISIONAL_GRADE = ("TBA", "ESTIMATED", "PROVISIONAL")


# ── profile windows (reused unchanged from the locked rule config) ────────────

def profile_windows() -> dict[str, int]:
    """event_window_sessions per primary profile of the LATEST primary rule
    version (iron_condor_v1.toml: RELAXED_P1=1, BALANCED_P1=2, STRICT_P1=3) —
    read from the registered config, never restated here."""
    prim = [r for r in RULE_VERSIONS if r.kind == "primary"]
    latest = max(r.version for r in prim)
    return {r.profile.profile_id: r.profile.event_window_sessions
            for r in prim if r.version == latest}


# ── decision instants and session lists ───────────────────────────────────────

def decision_ts(session: dt.date) -> dt.datetime:
    """The 15:00 IST decision instant of a session (tz-aware)."""
    return IST.localize(dt.datetime.combine(session, DECISION_TIME_IST))


def decision_session_for(day: dt.date) -> dt.date:
    """The decision session a calendar day belongs to: itself when the
    exchange is open, else the next trading day (feed.calendar only — used
    when the day lies beyond the gate's session list; see gate_decision_session)."""
    return day if is_trading_day(day) else next_trading_day(day)


# The gate (rules/experiment.py LiveProvider.prepare) builds its session list
# through decision date + 60 calendar days.
GATE_SESSION_HORIZON_DAYS = 60
_GATE_BASE_CACHE: dict = {}


def _gate_base_sessions(db: Session, symbol: str) -> tuple[list[dt.date], list[dt.date]]:
    """(bhavcopy trade dates, ok live-snapshot days) read by the gate's OWN
    adapters (rules/select.py BhavcopyAdapter / LiveSnapshotAdapter), exactly
    as LiveProvider.__init__ reads them.  Each list is cached per DB on its
    own table's max rowid (both tables are append-only): the bhavcopy scan is
    seconds on the live DB and changes once a day, while chain_snapshot grows
    every capture — a new capture re-reads only the (cheap) live-day list."""
    from sqlalchemy import inspect, text
    from backend.rules.select import BhavcopyAdapter, LiveSnapshotAdapter
    bind = db.get_bind()
    tables = set(inspect(bind).get_table_names())
    with bind.connect() as c:
        bh_max, live_max = (c.execute(text(f"SELECT MAX(rowid) FROM {t}")).scalar() if t in tables else None
                            for t in ("fo_bhavcopy_row", "chain_snapshot"))
    base = (id(bind), str(bind.url), symbol)
    if _GATE_BASE_CACHE.get("base") != base:
        _GATE_BASE_CACHE.clear()                           # one DB per process in practice
        _GATE_BASE_CACHE["base"] = base
    bh = BhavcopyAdapter(bind, symbol)
    if _GATE_BASE_CACHE.get("bh_key") != bh_max or "bh" not in _GATE_BASE_CACHE:
        _GATE_BASE_CACHE["bh"] = bh.sessions() if "fo_bhavcopy_row" in tables else []
        _GATE_BASE_CACHE["bh_key"] = bh_max
    bh_sessions = _GATE_BASE_CACHE["bh"]
    if _GATE_BASE_CACHE.get("live_key") != (live_max, bool(bh_sessions)) or "live" not in _GATE_BASE_CACHE:
        _GATE_BASE_CACHE["live"] = (LiveSnapshotAdapter(bind, symbol, exchange_listing=bh if bh_sessions else None)
                                    .sessions() if "chain_snapshot" in tables else [])
        _GATE_BASE_CACHE["live_key"] = (live_max, bool(bh_sessions))
    return bh_sessions, _GATE_BASE_CACHE["live"]


def gate_session_list(db: Session, through: dt.date, *, symbol: str = "NIFTY") -> list[dt.date]:
    """THE session list the gate's event window reads: rules/experiment.py
    LiveProvider._session_list itself (bhavcopy trade dates ∪ ok live-snapshot
    days ∪ feed.calendar trading days of CALENDAR_COMPLETE_YEARS only), called
    on the same inputs — never re-derived from feed.calendar here.  Offsets
    beyond its end are the gate's own 'session list ends' result."""
    from types import SimpleNamespace
    from backend.rules.experiment import LiveProvider
    bh_sessions, live_sessions = _gate_base_sessions(db, symbol)
    return LiveProvider._session_list(SimpleNamespace(bh_sessions=bh_sessions, live_sessions=live_sessions),
                                      through)


def gate_decision_session(day: dt.date, sessions: Sequence[dt.date]) -> Optional[dt.date]:
    """The first gate session on/after `day` that is a decision session (not
    a special session such as a Diwali Muhurat — rules/experiment.special_session),
    or None when the gate's session list ends before it."""
    from backend.rules.experiment import special_session
    for s in sorted(set(sessions)):
        if s >= day and special_session(s) is None:
            return s
    return None


# ── the gate's calendar (selection rule identical to rules/experiment.py) ─────

def gate_calendar(db: Session) -> tuple[EV.EventCalendar, str]:
    """The EventCalendar the gate itself would read: event_calendar_v1 when it
    has rows, else the definitions seed — with the provenance string."""
    try:
        n_ev = db.execute(select(func.count()).select_from(EV.EventCalendarV1Row)).scalar_one()
    except Exception:
        n_ev = 0
    if n_ev:
        cal = EV.calendar_from_db(db)
        fp = cal.fingerprint()
        src = (f"event_calendar_v1 table ({fp['events']} events, {fp['schedule_docs']} schedule docs, "
               f"calendar sha256 {fp['sha256']})")
    else:
        cal = EV.EventCalendar.from_definitions()
        fp = cal.fingerprint()
        src = (f"rules/definitions/event_calendar_seed.toml sha256 {EV.seed_file_sha256()} "
               f"({fp['events']} events, {fp['schedule_docs']} schedule docs, calendar sha256 "
               f"{fp['sha256']}; event_calendar_v1 table empty or absent)")
    return cal, src


# ── timestamp rendering (constraint 8: UTC stored, IST + origin tz shown) ─────

def render_times(ts_utc: Optional[str], origin_tz: Optional[str]) -> Optional[dict]:
    """One stored UTC instant rendered as {utc, ist, origin_tz, origin_local}.
    None in → None out (untimed is an honest state, not 00:00)."""
    if not ts_utc:
        return None
    t = dt.datetime.fromisoformat(ts_utc)
    if t.tzinfo is None:                                   # stored strings are always aware; belt+braces
        t = t.replace(tzinfo=UTC)
    out = {"utc": t.astimezone(UTC).isoformat(timespec="seconds"),
           "ist": t.astimezone(IST).isoformat(timespec="seconds"),
           "origin_tz": origin_tz, "origin_local": None}
    if origin_tz:
        try:
            out["origin_local"] = t.astimezone(pytz.timezone(origin_tz)).isoformat(timespec="seconds")
        except Exception:
            out["origin_local"] = None                     # unknown tz string stays honest, not guessed
    return out


# ── session mapping for event_v2 rows (the gate's own event_session) ──────────

def impact_session(event_date: str, ts_utc: Optional[str], *, sessions: Sequence[dt.date],
                   event_type: str = "", source_url: str = "", title: str = "") -> Optional[str]:
    """The NSE session an event_v2 row hits, computed by the gate's own
    `event_session()` on the gate's own session list (`sessions`, from
    gate_session_list) — never reimplemented, never extrapolated.  `ts_utc`
    should be the decision instant where one exists (multi-day meetings), else
    the scheduled instant; None falls back to the date rule.  As in window(),
    the list starts at the last session before the event; None when the event
    lies outside the gate's session list."""
    day = dt.date.fromisoformat(event_date)
    ts = None
    if ts_utc:
        ts = dt.datetime.fromisoformat(ts_utc)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=UTC)
    base = min(day, ts.astimezone(IST).date()) if ts is not None else day
    ss = sorted(set(sessions))
    before = [s for s in ss if s < base]
    if not before:                                         # the overnight span cannot be bounded
        return None
    ev = EV.Event(event_type=event_type, event_date=day, event_ts=ts, known_at=None,
                  doc_id=None, source_url=source_url, title=title)
    s = EV.event_session(ev, ss[len(before) - 1:])
    return s.isoformat() if s is not None else None


# ── event_v2 serialisation ────────────────────────────────────────────────────

def event_row(h: EventV2, *, sessions: Sequence[dt.date]) -> dict:
    """One event_v2 head as the API renders it: lifecycle status, provenance,
    times in UTC + IST + origin tz, gate session mapping (on `sessions`, the
    gate's session list), and a risk cell that is the RISK_SCORING_REF state
    (scores are per decision session at /api/calendar/risk) — never a number."""
    map_ts = h.decision_ts_utc or h.event_ts_utc           # only the decision instant maps (data-quality §2)
    return {
        "event_uid": h.event_uid,
        "event_type": h.event_type,
        "cluster_key": h.cluster_key,
        "event_date": h.event_date,
        "status": h.status,
        "is_confirmed": h.status in _CONFIRMED_GRADE,
        "is_provisional": h.status in _PROVISIONAL_GRADE,
        "title": h.title,
        "source_id": h.source_id,
        "source_url": h.source_url,
        "event_ts": render_times(h.event_ts_utc, h.origin_tz),
        "decision_ts": render_times(h.decision_ts_utc, h.origin_tz),
        "meeting_start": h.meeting_start,
        "meeting_end": h.meeting_end,
        "impact_session": impact_session(h.event_date, map_ts, sessions=sessions, event_type=h.event_type,
                                         source_url=h.source_url, title=h.title),
        "provenance": {
            "first_discovered": h.first_discovered,
            "last_verified": h.last_verified,
            "revision_count": h.revision_seq,
            "known_at": h.known_at,
            "known_at_basis": h.known_at_basis,
            "backfilled": bool(h.backfilled),
            "gate_exported": bool(h.gate_exported),
            "source_doc_sha256": h.source_doc_sha256,
            "entered_manually": h.source_id.startswith("MANUAL_"),
        },
        "risk": dict(RISK_SCORING_REF),
    }


def revision_row(r: EventRevisionV2) -> dict:
    return {
        "event_uid": r.event_uid,
        "revision_seq": r.revision_seq,
        "recorded_at": r.recorded_at,
        "change_kind": r.change_kind,
        "change_note": r.change_note,
        "entered_by": r.entered_by,
        "fetch_log_id": r.fetch_log_id,
        "snapshot": {
            "event_type": r.event_type, "event_date": r.event_date,
            "event_ts": render_times(r.event_ts_utc, r.origin_tz),
            "decision_ts": render_times(r.decision_ts_utc, r.origin_tz),
            "meeting_start": r.meeting_start, "meeting_end": r.meeting_end,
            "status": r.status, "title": r.title,
            "source_id": r.source_id, "source_url": r.source_url,
            "source_doc_sha256": r.source_doc_sha256,
            "known_at": r.known_at, "known_at_basis": r.known_at_basis,
        },
    }


class EventQueryError(ValueError):
    pass


def list_events(db: Session, *, date_from: Optional[str] = None, date_to: Optional[str] = None,
                types: Optional[str] = None, status: Optional[str] = None) -> dict:
    """event_v2 head rows, filterable by event_date range, comma-separated
    types and comma-separated lifecycle status."""
    q = select(EventV2)
    for v, what in ((date_from, "from"), (date_to, "to")):
        if v is not None:
            try:
                dt.date.fromisoformat(v)
            except ValueError as exc:
                raise EventQueryError(f"{what}: not an ISO date: {v!r}") from exc
    if date_from:
        q = q.where(EventV2.event_date >= date_from)
    if date_to:
        q = q.where(EventV2.event_date <= date_to)
    if types:
        tlist = [t.strip() for t in types.split(",") if t.strip()]
        q = q.where(EventV2.event_type.in_(tlist))
    if status:
        slist = [s.strip().upper() for s in status.split(",") if s.strip()]
        bad = [s for s in slist if s not in STATUSES]
        if bad:
            raise EventQueryError(f"unknown status value(s) {bad}; one of {list(STATUSES)}")
        q = q.where(EventV2.status.in_(slist))
    rows = list(db.execute(q.order_by(EventV2.event_date, EventV2.event_type, EventV2.event_uid)).scalars())
    ss = sessions_for_events(db, rows)
    return {
        "count": len(rows),
        "filters": {"from": date_from, "to": date_to, "types": types, "status": status},
        "risk_scoring": dict(RISK_SCORING_REF),
        "events": [event_row(h, sessions=ss) for h in rows],
    }


def sessions_for_events(db: Session, heads: Sequence[EventV2]) -> list[dt.date]:
    """One gate session list reaching past every given head's event date."""
    last = max((dt.date.fromisoformat(h.event_date) for h in heads), default=dt.date.today())
    return gate_session_list(db, last + dt.timedelta(days=GATE_SESSION_HORIZON_DAYS))


def event_revisions(db: Session, event_uid: str) -> Optional[dict]:
    """The full append-only revision chain of one event (audit view), oldest
    first, plus the current head.  None when the uid is unknown."""
    head = store.get_head(db, event_uid)
    if head is None:
        return None
    revs = store.revisions_of(db, event_uid)
    return {"event_uid": event_uid, "head": event_row(head, sessions=sessions_for_events(db, [head])),
            "revision_count": len(revs), "revisions": [revision_row(r) for r in revs]}


# ── coverage (EXACTLY the gate's covered() math) ──────────────────────────────

def coverage(db: Session, *, on_date: Optional[dt.date] = None,
             now: Optional[dt.datetime] = None, sessions_fn=None, cal_pair=None,
             per_type: bool = True) -> dict:
    """PIT coverage through session offsets 0..MAX_OFFSET for the 15:00 IST
    decision instant — the gate's `covered()` math on the gate's own calendar,
    same numbers as `WindowCheck.covered_through_offset`.  Per required type:
    per-offset coverage, the `covers_to` horizon, and days until it expires.

    Sessions are the gate's own list (gate_session_list); the decision session
    is the first gate decision session on/after the day.  With no `on_date`,
    once the clock reaches 15:00 IST today's decision has fired, so the day
    rolls to tomorrow — the same rule /api/calendar/upcoming uses for its start.

    `sessions_fn` / `cal_pair` let a caller that already holds the gate's
    session list and calendar (scoring.Inputs, one /risk/range request) pass
    them in — the same objects gate_session_list / gate_calendar return.
    `per_type=False` skips the display-only per-type breakdown (its
    contiguous-horizon walk is the expensive part); scoring never reads it."""
    sessions_fn = sessions_fn or (lambda through: gate_session_list(db, through))
    now = now or dt.datetime.now(IST)
    now_ist = now.astimezone(IST)
    if on_date is not None:
        day = on_date
    else:
        day = now_ist.date() if now_ist.time() < DECISION_TIME_IST else now_ist.date() + dt.timedelta(days=1)
    D = gate_decision_session(day, sessions_fn(day + dt.timedelta(days=GATE_SESSION_HORIZON_DAYS)))
    if D is None:                                          # beyond the gate's list: window() says so
        D = decision_session_for(day)
    ss_sorted = sessions_fn(D + dt.timedelta(days=GATE_SESSION_HORIZON_DAYS))   # = prepare()'s list
    dts = decision_ts(D)
    cal, cal_source = cal_pair or gate_calendar(db)

    w = cal.window(dts, ss_sorted, MAX_OFFSET)             # the gate's own joint answer

    i = ss_sorted.index(D) if D in ss_sorted else None
    prev = ss_sorted[i - 1] if i else None                 # None: window() is unavailable too
    per_type_out = []
    for t in (cal.required if per_type else ()):
        offsets = []
        covered_through = -1
        broken = False
        for k in range(0, MAX_OFFSET + 1):
            if prev is None or i + k >= len(ss_sorted):    # the session list ends: no extrapolation
                break
            lo = prev if k == 0 else ss_sorted[i + k - 1] + dt.timedelta(days=1)
            hi = ss_sorted[i + k]
            d_ = lo
            ok = True
            while d_ <= hi:
                if not cal.covered(t, d_, dts):
                    ok = False
                    break
                d_ += dt.timedelta(days=1)
            offsets.append({"offset": k, "session": hi.isoformat(), "covered": ok})
            if ok and not broken:
                covered_through = k
            if not ok:
                broken = True                              # contiguity: the gate stops at the first gap
        horizon = None
        for doc in cal.docs:
            if doc.event_type != t or doc.covers_from is None or doc.published_at > dts:
                continue
            if horizon is None or doc.covers_to > horizon:
                horizon = doc.covers_to
        contiguous = _contiguous_covered_to(cal, t, prev, dts) if prev is not None else None
        per_type_out.append({
            "event_type": t,
            "required_by_gate": True,
            "covered_through_offset": covered_through,
            "offsets": offsets,
            "covers_to": horizon.isoformat() if horizon else None,
            "days_until_covers_to": (horizon - D).days if horizon else None,
            # the honest horizon: the last day of the UNBROKEN covered() run
            # that starts at offset 0's span — a later doc beyond a gap does
            # not extend it (historical gaps exist, e.g. UNION_BUDGET 2024-02..07)
            "contiguous_covered_to": contiguous.isoformat() if contiguous else None,
            "days_until_contiguous_end": (contiguous - D).days if contiguous else None,
        })

    return {
        "decision_date": day.isoformat(),
        "decision_session": D.isoformat(),
        "decision_ts_utc": dts.astimezone(UTC).isoformat(timespec="seconds"),
        "decision_ts_ist": dts.isoformat(timespec="seconds"),
        "max_offset": MAX_OFFSET,
        "calendar_source": cal_source,
        "required_types": list(cal.required),
        "covered_through_offset": w.covered_through_offset,
        "calendar_available": w.calendar_available,
        "reason": w.reason,
        "uncovered": w.uncovered,
        "sessions": {k: ss_sorted[i + k].isoformat() for k in range(0, MAX_OFFSET + 1)
                     if i is not None and i + k < len(ss_sorted)},
        "per_type": per_type_out,
    }


def _contiguous_covered_to(cal: EV.EventCalendar, event_type: str, start: dt.date,
                           as_of: dt.datetime, cap_days: int = 1500) -> Optional[dt.date]:
    """Last day d such that cal.covered(event_type, x, as_of) holds for every
    x in start..d — the gate's covered() walked day by day, no other rule.
    None when `start` itself is uncovered."""
    if not cal.covered(event_type, start, as_of):
        return None
    d = start
    for _ in range(cap_days):
        nxt = d + dt.timedelta(days=1)
        if not cal.covered(event_type, nxt, as_of):
            return d
        d = nxt
    return d


# ── upcoming × events × windows (the /upcoming enrichment) ────────────────────

def upcoming_event_hits(db: Session, session_dates: Sequence[str],
                        now: Optional[dt.datetime] = None) -> dict:
    """Per upcoming session: the known events mapping to it via the gate's own
    `window()`/`event_session()` mapping, plus per-profile offset flags for the
    1/2/3-session exclusion windows.  Additive — the G tab's existing keys are
    untouched.

    Per profile and session the state is the gate's own trichotomy:
      BLOCKED      a known high-impact event sits at offset 0..N
      CLEAR        coverage complete through offset N and no event in window
      UNAVAILABLE  calendar incomplete for offsets 0..N (never rendered clear)
    """
    now = now or dt.datetime.now(IST)
    windows = profile_windows()
    base = {"decision_time_ist": DECISION_TIME_IST.strftime("%H:%M"),
            "profile_windows": windows, "max_offset": MAX_OFFSET,
            "risk_scoring": dict(RISK_SCORING_REF)}
    if not session_dates:
        return {**base, "calendar_source": None, "sessions": {}}
    dates = [dt.date.fromisoformat(s) for s in session_dates]
    cal, cal_source = gate_calendar(db)
    ss = gate_session_list(db, dates[-1] + dt.timedelta(days=GATE_SESSION_HORIZON_DAYS))

    # one wide window at the first session lists every known event's impact
    # session over the whole horizon (the gate's own event_session mapping)
    wide = cal.window(decision_ts(dates[0]), ss, len(dates) - 1 + MAX_OFFSET)
    events_by_session: dict[str, list] = {}
    for e in wide.events_in_window:
        events_by_session.setdefault(e["session"], []).append(
            {k: e[k] for k in ("event_type", "event_date", "title", "source_url")})

    sessions_out = {}
    for d in dates:
        w = cal.window(decision_ts(d), ss, MAX_OFFSET)
        profiles = {}
        for pid, n in windows.items():
            if w.covered_through_offset >= n:
                hit = sorted(o for o in w.high_impact_session_offsets if 0 <= o <= n)
                profiles[pid] = {"window_sessions": n,
                                 "state": "BLOCKED" if hit else "CLEAR",
                                 "hit_offsets": hit}
            else:
                profiles[pid] = {"window_sessions": n, "state": "UNAVAILABLE",
                                 "hit_offsets": [],
                                 "reason": w.reason}
        sessions_out[d.isoformat()] = {
            "events": events_by_session.get(d.isoformat(), []),
            "profiles": profiles,
        }
    return {**base, "calendar_source": cal_source,
            "as_of_policy": "each session evaluated at its own 15:00 IST decision instant "
                            "with the gate's known_by() discipline",
            "sessions": sessions_out}


# ── feed health (CALENDAR_DATA_QUALITY.md §5 — honest states) ─────────────────

def _latest_log(logs: Sequence[EventFetchLogV2], source_id: str, *, success_only: bool = False,
                live_only: bool = False) -> Optional[EventFetchLogV2]:
    """The newest (highest id) fetch-log row of a source among `logs` (rows
    ordered id DESC, already restricted to fetched_at <= T in PIT mode)."""
    for r in logs:
        if r.source_id != source_id:
            continue
        if success_only and r.outcome not in ("ok", "unchanged"):
            continue
        if live_only and (r.url is None or r.url.lower().startswith(REPLAY_URL_PREFIX.lower())):
            continue                                       # = SQL url NOT LIKE 'fixture:%'
        return r
    return None


class HealthInputs:
    """Everything feed_health reads, read once: the source register, the
    fetch log (id DESC), each source's schedule horizon (latest live head
    event_date), the gate calendar and the open conflicts.  A /risk/range
    request evaluates health at many decision instants from one instance."""

    def __init__(self, db: Session, cal: Optional[EV.EventCalendar] = None):
        self.sources = list(db.execute(select(EventSourceV2).order_by(EventSourceV2.source_id)).scalars())
        self.logs = list(db.execute(select(EventFetchLogV2).order_by(EventFetchLogV2.id.desc())).scalars())
        self.horizon_last = {sid: last for sid, last in db.execute(
            select(EventV2.source_id, func.max(EventV2.event_date))
            .where(EventV2.status.notin_(("CANCELLED", "COMPLETED"))).group_by(EventV2.source_id)).all()}
        self.cal = cal if cal is not None else gate_calendar(db)[0]
        self.open_conflicts = _open_conflicts(db)

    def logs_at(self, now_utc: dt.datetime, pit: bool) -> list[EventFetchLogV2]:
        if not pit:
            return self.logs
        out = []
        for r in self.logs:
            if not r.fetched_at:
                continue
            t = dt.datetime.fromisoformat(r.fetched_at)
            if (t if t.tzinfo is not None else t.replace(tzinfo=UTC)) <= now_utc:
                out.append(r)
        return out


def _log_dict(row: Optional[EventFetchLogV2]) -> Optional[dict]:
    if row is None:
        return None
    return {"fetched_at": row.fetched_at, "url": row.url, "http_status": row.http_status,
            "outcome": row.outcome, "events_seen": row.events_seen, "events_new": row.events_new,
            "events_revised": row.events_revised, "error": row.error, "latency_ms": row.latency_ms}


def _source_state(src: EventSourceV2, last: Optional[EventFetchLogV2],
                  last_ok: Optional[EventFetchLogV2], now_utc: dt.datetime,
                  last_replay: Optional[EventFetchLogV2] = None) -> tuple[str, Optional[str]]:
    """`last` / `last_ok` are LIVE rows only; `last_replay` is the newest
    offline-fixture replay row, consulted only when no live row exists."""
    if not src.enabled:
        return "DISABLED", "operator switch"
    if last is None and last_replay is not None:
        return "REPLAY_ONLY", (f"only offline-fixture replays are logged (latest {last_replay.fetched_at}, "
                               f"outcome {last_replay.outcome}); no live fetch has ever been attempted")
    if last is None:
        if src.feed_type == "manual":
            return "NEVER_FETCHED", ("manual source: entries are human-cited revisions; "
                                     "no automated fetch exists")
        return "NEVER_FETCHED", "no fetch has ever been attempted for this source"
    if last.outcome == "blocked":
        return "BLOCKED", last.error
    if last.outcome == "timeout" and last.error and _BLOCKED_HTTP.search(last.error):
        return "BLOCKED", last.error
    if last.outcome == "parse_failed":
        return "PARSE_FAILED", last.error
    cad = _CADENCE_DAYS.get(src.refresh_cadence)
    if cad is not None:
        if last_ok is None:
            return "STALE", f"attempted but never succeeded (last outcome {last.outcome})"
        age = now_utc - dt.datetime.fromisoformat(last_ok.fetched_at)
        if age > dt.timedelta(days=2 * cad):
            return "STALE", (f"last success {last_ok.fetched_at} is older than two "
                             f"{src.refresh_cadence} cadence windows")
    if last.outcome in ("timeout", "ingest_failed"):
        return "STALE", f"most recent attempt failed: {last.outcome}: {last.error}"
    return "OK", None


def _open_conflicts(db: Session) -> list[dict]:
    """Data-quality §4 cluster scan: two live heads of one event_type from
    DIFFERENT sources with event_dates ≤ 3 days apart but not equal, or one
    CANCELLED against one scheduled, are an open conflict.  Stage 3 only
    detects and reports; resolution machinery is Stage 5."""
    heads = list(db.execute(select(EventV2).order_by(EventV2.event_type, EventV2.event_date)).scalars())
    out = []
    by_type: dict[str, list[EventV2]] = {}
    for h in heads:
        if h.status == "COMPLETED":
            continue
        by_type.setdefault(h.event_type, []).append(h)
    for t, rows in by_type.items():
        for i in range(len(rows)):
            for j in range(i + 1, len(rows)):
                a, b = rows[i], rows[j]
                if a.source_id == b.source_id:
                    continue
                da, db_ = dt.date.fromisoformat(a.event_date), dt.date.fromisoformat(b.event_date)
                gap = abs((da - db_).days)
                if gap == 0 or gap > 3:
                    continue
                kind = "cancel_vs_scheduled" if "CANCELLED" in (a.status, b.status) else "date_disagreement"
                out.append({"event_type": t, "kind": kind,
                            "a": {"event_uid": a.event_uid, "event_date": a.event_date,
                                  "source_id": a.source_id, "status": a.status},
                            "b": {"event_uid": b.event_uid, "event_date": b.event_date,
                                  "source_id": b.source_id, "status": b.status}})
    return out


def _sessions_between(today: dt.date, until: dt.date) -> int:
    n, d = 0, today
    while d <= until:
        if is_trading_day(d):
            n += 1
        d += dt.timedelta(days=1)
    return n


def _source_schedule_horizon(last: Optional[str], today: dt.date) -> dict:
    """The source's own schedule horizon: `last` = the latest event_date among
    its live (not CANCELLED/COMPLETED) event_v2 heads (HealthInputs), with
    sessions remaining and the orthogonal HORIZON_EXPIRING / HORIZON_EXPIRED /
    NO_EVENTS flag."""
    if last is None:
        return {"schedule_horizon": None, "horizon_sessions_remaining": None,
                "horizon_flag": "NO_EVENTS"}
    h = dt.date.fromisoformat(last)
    n = _sessions_between(today, h)
    flag = None
    if h < today:
        flag = "HORIZON_EXPIRED"
    elif n <= HORIZON_WARN_SESSIONS:
        flag = "HORIZON_EXPIRING"
    return {"schedule_horizon": h.isoformat(), "horizon_sessions_remaining": n, "horizon_flag": flag}


def _horizon_watch(cal: EV.EventCalendar, now: dt.datetime,
                   warn_sessions: int = HORIZON_WARN_SESSIONS) -> tuple[list[dict], list[dict]]:
    """Per gate-required type: the covers_to horizon and the trading sessions
    left before it expires.  A type within `warn_sessions` (or with no horizon
    at all) is a warning — the audit's silently-expiring US_CPI failure mode."""
    today = now.astimezone(IST).date()
    horizons, warnings = [], []
    for t in cal.required:
        horizon = None
        for doc in cal.docs:
            if doc.event_type != t or doc.covers_from is None:
                continue
            if horizon is None or doc.covers_to > horizon:
                horizon = doc.covers_to
        if horizon is None:
            row = {"event_type": t, "covers_to": None, "days_remaining": None,
                   "sessions_remaining": None, "warning": "NO_COVERAGE"}
            horizons.append(row)
            warnings.append(row)
            continue
        n_sessions = _sessions_between(today, horizon)
        row = {"event_type": t, "covers_to": horizon.isoformat(),
               "days_remaining": (horizon - today).days, "sessions_remaining": n_sessions,
               "warning": None}
        if horizon < today:
            row["warning"] = "HORIZON_EXPIRED"
        elif n_sessions <= warn_sessions:
            row["warning"] = "HORIZON_EXPIRING"
        horizons.append(row)
        if row["warning"]:
            warnings.append(row)
    return horizons, warnings


def feed_health(db: Session, now: Optional[dt.datetime] = None, *, pit: bool = False,
                inputs: Optional[HealthInputs] = None) -> dict:
    """Per-source feed health from event_fetch_log_v2 / event_source_v2 —
    honest states only: a never-fetched source is NEVER_FETCHED, a stale one
    STALE; nothing defaults to OK.  `pit=True` (scoring's C_health) reads only
    fetch-log rows with fetched_at <= `now`; `inputs` reuses one HealthInputs
    read across many instants."""
    now = now or dt.datetime.now(UTC)
    now_utc = now.astimezone(UTC)
    today = now_utc.astimezone(IST).date()
    inp = inputs if inputs is not None else HealthInputs(db)
    sources = inp.sources
    logs = inp.logs_at(now_utc, pit)
    registered = {s.source_id for s in sources}
    logged_ids = list(dict.fromkeys(r.source_id for r in logs))
    out_sources = []
    for src in sources:
        last = _latest_log(logs, src.source_id)
        last_live = _latest_log(logs, src.source_id, live_only=True)
        last_ok = _latest_log(logs, src.source_id, success_only=True, live_only=True)
        state, reason = _source_state(src, last_live, last_ok, now_utc, last_replay=last)
        out_sources.append({
            "source_id": src.source_id, "name": src.name, "tier": src.tier,
            "country": src.country, "feed_type": src.feed_type,
            "refresh_cadence": src.refresh_cadence, "enabled": bool(src.enabled),
            "registered": True, "state": state, "state_reason": reason,
            "last_fetch": _log_dict(last), "last_success": _log_dict(last_ok),
            **_source_schedule_horizon(inp.horizon_last.get(src.source_id), today),
        })
    for sid in sorted(set(logged_ids) - registered):       # honest: log rows without a register entry
        last = _latest_log(logs, sid)
        last_ok = _latest_log(logs, sid, success_only=True, live_only=True)
        out_sources.append({
            "source_id": sid, "name": None, "tier": None, "country": None,
            "feed_type": None, "refresh_cadence": None, "enabled": None,
            "registered": False, "state": "UNREGISTERED",
            "state_reason": "fetch log rows exist but the source is not in event_source_v2",
            "last_fetch": _log_dict(last), "last_success": _log_dict(last_ok),
            **_source_schedule_horizon(inp.horizon_last.get(sid), today),
        })
    horizons, warnings = _horizon_watch(inp.cal, now_utc)
    return {
        "generated_at_utc": now_utc.isoformat(timespec="seconds"),
        "states": list(HEALTH_STATES),
        "sources": out_sources,
        "gate_horizons": horizons,
        "horizon_warnings": warnings,
        "source_horizon_warnings": [
            {"source_id": s["source_id"], "schedule_horizon": s["schedule_horizon"],
             "horizon_sessions_remaining": s["horizon_sessions_remaining"], "flag": s["horizon_flag"]}
            for s in out_sources
            if s["horizon_flag"] in ("HORIZON_EXPIRING", "HORIZON_EXPIRED")
            and s.get("feed_type") != "manual"],
        "open_conflicts": inp.open_conflicts,
    }


__all__ = ["DECISION_TIME_IST", "MAX_OFFSET", "RISK_SCORING_REF", "HEALTH_STATES",
           "profile_windows", "decision_ts", "decision_session_for", "gate_session_list",
           "gate_decision_session", "sessions_for_events",
           "gate_calendar", "render_times", "impact_session", "event_row", "revision_row",
           "EventQueryError", "list_events", "event_revisions", "coverage",
           "upcoming_event_hits", "HealthInputs", "feed_health"]
