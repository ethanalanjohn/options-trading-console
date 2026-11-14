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

# Feed-health BLOCKED needs two CONSECUTIVE blocked fetch attempts after a
# success (Stage-5 acceptance b: OK -> STALE -> BLOCKED); a source that has
# never succeeded is BLOCKED on its first blocked attempt (nothing to degrade
# from).  Fetch-log rows of one source closer together than ATTEMPT_GAP are
# ONE attempt (one run fetches a source's feeds back to back — BLS's two pages
# seconds apart, at most one fetch timeout apart); manual reruns minutes later
# are separate attempts.
BLOCKED_AFTER_ATTEMPTS = 2
ATTEMPT_GAP = dt.timedelta(minutes=5)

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
            # Part 13 (additive): the stored instants verbatim, so the admin
            # form can pre-fill a correct / confirm / cancel from the event's
            # latest revision without re-deriving anything from rendered text
            "event_ts_utc": r.event_ts_utc, "decision_ts_utc": r.decision_ts_utc, "origin_tz": r.origin_tz,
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
        try:
            self.session_list, self.session_list_error = gate_horizon_session_list(db), None
        except Exception as exc:                           # fail closed: surfaced as a warning
            self.session_list, self.session_list_error = None, f"{type(exc).__name__}: {exc}"
        self.job_runs = _latest_job_runs(db)
        self.config_disabled = config_disabled_sources()
        self.disabled_since = _config_disable_times(db, self.config_disabled)

    def disabled_at(self, source_id: str, now_utc: dt.datetime, pit: bool) -> bool:
        """Config-disabled at `now_utc`: always for a live read; in PIT mode
        only from the admin toggle's recorded instant on (a hand edit of
        config.toml has no instant: disabled throughout, the conservative
        reading) — a toggle today never rewrites yesterday's feed health."""
        if source_id not in self.config_disabled:
            return False
        if not pit:
            return True
        since = self.disabled_since.get(source_id)
        return since is None or since <= now_utc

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


def _config_disable_times(db: Session, disabled: set) -> dict:
    """source_id -> the instant of the latest admin 'source_disable' audit row
    (eventcal_admin_audit_v2) for each currently config-disabled source."""
    if not disabled:
        return {}
    try:
        from .models import EventcalAdminAuditV2
        rows = db.execute(select(EventcalAdminAuditV2).where(EventcalAdminAuditV2.action == "source_disable",
                                                             EventcalAdminAuditV2.target.in_(sorted(disabled)))
                          .order_by(EventcalAdminAuditV2.id)).scalars()
        out = {}
        for r in rows:
            t = dt.datetime.fromisoformat(r.recorded_at)
            out[r.target] = t if t.tzinfo is not None else t.replace(tzinfo=UTC)
        return out
    except Exception:                                      # table absent on an old DB: hand edit semantics
        db.rollback()
        return {}


def _log_dict(row: Optional[EventFetchLogV2]) -> Optional[dict]:
    if row is None:
        return None
    return {"fetched_at": row.fetched_at, "url": row.url, "http_status": row.http_status,
            "outcome": row.outcome, "events_seen": row.events_seen, "events_new": row.events_new,
            "events_revised": row.events_revised, "error": row.error, "latency_ms": row.latency_ms}


def _is_live(r: EventFetchLogV2) -> bool:
    return not (r.url is None or r.url.lower().startswith(REPLAY_URL_PREFIX.lower()))


def _is_blocked_row(r: EventFetchLogV2) -> bool:
    """outcome 'blocked', or a Stage-2 'timeout' row whose error is an HTTP
    402/403/429 (run_fetch filed urllib's HTTPError under timeout until Stage 5)."""
    return r.outcome == "blocked" or (r.outcome == "timeout" and bool(r.error)
                                      and bool(_BLOCKED_HTTP.search(r.error)))


def _ts(r: EventFetchLogV2) -> dt.datetime:
    t = dt.datetime.fromisoformat(r.fetched_at)
    return t if t.tzinfo is not None else t.replace(tzinfo=UTC)


def live_attempts(logs: Sequence[EventFetchLogV2], source_id: str) -> list[list[EventFetchLogV2]]:
    """A source's LIVE fetch-log rows (logs ordered id DESC) grouped into
    attempts, newest first: consecutive rows less than ATTEMPT_GAP apart are
    one attempt (one run's feeds of one source)."""
    out: list[list[EventFetchLogV2]] = []
    for r in logs:
        if r.source_id != source_id or not _is_live(r) or not r.fetched_at:
            continue
        if out and (_ts(out[-1][-1]) - _ts(r)) < ATTEMPT_GAP:
            out[-1].append(r)
        else:
            out.append([r])
    return out


def _attempt_blocked(attempt: Sequence[EventFetchLogV2]) -> bool:
    """An attempt is blocked when, for some fetched URL, its LATEST row in the
    attempt is blocked (a later success of the same URL inside the attempt
    clears it)."""
    seen: set = set()
    for r in attempt:                                      # newest first
        if r.url in seen:
            continue
        seen.add(r.url)
        if _is_blocked_row(r):
            return True
    return False


def blocked_streak(attempts: Sequence[Sequence[EventFetchLogV2]]) -> int:
    """Number of most-recent consecutive blocked attempts."""
    n = 0
    for a in attempts:
        if not _attempt_blocked(a):
            break
        n += 1
    return n


def config_disabled_sources() -> set[str]:
    """Part 13 operator switch: config.toml [eventcal] disabled_sources (the
    admin pane's enable/disable toggle writes it; it never deletes data).
    An unreadable config disables nothing here (the register's own `enabled`
    column still applies)."""
    try:
        from backend.settings import get_settings
        return {str(x).strip() for x in (get_settings().eventcal.disabled_sources or []) if str(x).strip()}
    except Exception:                                      # pragma: no cover - config is validated at start
        return set()


CONFIG_SWITCH_REASON = "operator switch (config.toml [eventcal] disabled_sources)"


def _source_state(src: EventSourceV2, last: Optional[EventFetchLogV2],
                  last_ok: Optional[EventFetchLogV2], now_utc: dt.datetime,
                  last_replay: Optional[EventFetchLogV2] = None, *,
                  attempts: Optional[Sequence[Sequence[EventFetchLogV2]]] = None,
                  config_disabled: Optional[bool] = None) -> tuple[str, Optional[str]]:
    """`last` / `last_ok` are LIVE rows only; `last_replay` is the newest
    offline-fixture replay row, consulted only when no live row exists;
    `attempts` = live_attempts(...) of the source (None: the latest row alone
    is the latest attempt).

    Data-quality §5 state machine:
      OK --missed 2 cadence windows--> STALE (recovers on success)
      OK --1st blocked attempt--> STALE --2nd consecutive--> BLOCKED
         (never-succeeded source: BLOCKED at once); BLOCKED is left only by a
         successful fetch — the scheduler never retries a BLOCKED source, so
         that is the operator's manual re-enable (scripts/eventcal_ingest)
      OK/STALE --parse error--> PARSE_FAILED
      operator switch --> DISABLED"""
    if not src.enabled:
        return "DISABLED", "operator switch"
    if config_disabled is None:
        config_disabled = src.source_id in config_disabled_sources()
    if config_disabled:
        return "DISABLED", CONFIG_SWITCH_REASON
    if last is None and last_replay is not None:
        return "REPLAY_ONLY", (f"only offline-fixture replays are logged (latest {last_replay.fetched_at}, "
                               f"outcome {last_replay.outcome}); no live fetch has ever been attempted")
    if last is None:
        if src.feed_type == "manual":
            return "NEVER_FETCHED", ("manual source: entries are human-cited revisions; "
                                     "no automated fetch exists")
        return "NEVER_FETCHED", "no fetch has ever been attempted for this source"
    streak = blocked_streak(attempts) if attempts is not None else (1 if _is_blocked_row(last) else 0)
    if streak:
        blk = next((r for r in (attempts[0] if attempts else [last]) if _is_blocked_row(r)), last)
        reenable = (f"manual re-enable after review: python -m scripts.eventcal_ingest --db data/irondesk.db "
                    f"--source {src.source_id}")
        if streak >= BLOCKED_AFTER_ATTEMPTS:
            return "BLOCKED", (f"blocked on {streak} consecutive fetch attempts (latest {blk.fetched_at}: "
                               f"{blk.error}); the scheduler no longer retries it — {reenable}")
        if last_ok is None:
            return "BLOCKED", (f"blocked ({blk.fetched_at}: {blk.error}) and never fetched successfully; "
                               f"the scheduler does not retry it — {reenable}")
        return "STALE", (f"blocked on the latest fetch attempt ({blk.fetched_at}: {blk.error}) after a success "
                         f"at {last_ok.fetched_at}; a second consecutive blocked attempt marks it BLOCKED")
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
    """Data-quality §4: every open provider conflict — detected by the
    cluster scan (cross-head AND within-head, date / > 30 min time / cancel vs
    scheduled) plus the recorded-open ones of event_conflict_v2
    (eventcal/conflicts.py; recorded weekly by eventcal_verify)."""
    from .conflicts import health_open_conflicts
    return health_open_conflicts(db)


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


def contiguous_covered_to(cal: EV.EventCalendar, event_type: str, start: dt.date,
                          as_of: Optional[dt.datetime], cap_days: int = 1500) -> Optional[dt.date]:
    """_contiguous_covered_to (the gate's covered() walked day by day) by
    interval merging over the same schedule docs — identical answer
    (test-pinned), linear in the docs instead of the days, so feed health can
    evaluate it at every decision instant of a /risk/range request.  None
    when `start` itself is uncovered."""
    spans = sorted((d.covers_from, d.covers_to) for d in cal.docs
                   if d.event_type == event_type and d.covers_from is not None and d.covers_to is not None
                   and (as_of is None or d.published_at <= as_of))
    reach: Optional[dt.date] = None
    for f, t in spans:
        if f <= start:
            if t >= start:
                reach = t if reach is None else max(reach, t)
            continue
        if reach is None or f > reach + dt.timedelta(days=1):
            break
        reach = max(reach, t)
    if reach is None:
        return None
    return min(reach, start + dt.timedelta(days=cap_days))


def _horizon_watch(cal: EV.EventCalendar, now: dt.datetime,
                   warn_sessions: int = HORIZON_WARN_SESSIONS) -> tuple[list[dict], list[dict]]:
    """Per gate-required type: the CONTIGUOUS coverage horizon — the last day
    of the unbroken covered() run from today as known at `now`, the
    `contiguous_covered_to` of service.coverage — and the trading sessions
    left before it ends.  `covers_to` (the latest doc horizon, which a gap may
    hide behind) is reported alongside.  A type whose contiguous coverage ends
    within `warn_sessions` sessions (or that is uncovered today, or has no
    coverage at all) is a warning — the audit's silently-expiring US_CPI
    failure mode (eventcal_horizon_watch, Stage 5 acceptance a)."""
    now_ist = now.astimezone(IST)
    today = now_ist.date()
    horizons, warnings = [], []
    for t in cal.required:
        horizon = None
        for doc in cal.docs:
            if doc.event_type != t or doc.covers_from is None or doc.published_at > now:
                continue
            if horizon is None or doc.covers_to > horizon:
                horizon = doc.covers_to
        if horizon is None:
            row = {"event_type": t, "covers_to": None, "contiguous_covered_to": None,
                   "days_remaining": None, "sessions_remaining": None, "warning": "NO_COVERAGE",
                   "message": f"{t}: no schedule document covers any date — the event gate blocks every profile"}
            horizons.append(row)
            warnings.append(row)
            continue
        cont = contiguous_covered_to(cal, t, today, now)
        end = cont if cont is not None else horizon
        n_sessions = _sessions_between(today, end) if cont is not None else 0
        row = {"event_type": t, "covers_to": horizon.isoformat(),
               "contiguous_covered_to": cont.isoformat() if cont else None,
               "days_remaining": (end - today).days if cont is not None else None,
               "sessions_remaining": n_sessions if cont is not None else None,
               "horizon_basis": "contiguous covered() run from today as known now (service.coverage "
                                "contiguous_covered_to)",
               "warning": None, "message": None}
        if cont is None:
            row["warning"] = "HORIZON_EXPIRED" if horizon < today else "COVERAGE_GAP"
            row["message"] = (f"{t}: not covered today ({today}) — the event gate is blocking now"
                              + ("" if horizon < today else f"; a later document covers to {horizon}"))
        elif n_sessions <= warn_sessions:
            row["warning"] = "HORIZON_EXPIRING"
            row["message"] = (f"{t} coverage ends {cont} ({n_sessions} session(s) left): from the first "
                              f"window reaching past it the event gate blocks — load the next schedule")
        horizons.append(row)
        if row["warning"]:
            warnings.append(row)
    return horizons, warnings


# ── the gate's session-list horizon (the NSE holiday-list cliff) ──────────────

def gate_horizon_session_list(db: Session, *, symbol: str = "NIFTY",
                              far_days: int = 800) -> list[dt.date]:
    """The gate's session list (rules/experiment.LiveProvider._session_list on
    the gate's own inputs: bhavcopy dates ∪ ok live-snapshot days ∪
    feed.calendar trading days of CALENDAR_COMPLETE_YEARS) read far enough to
    show where it ENDS.  The list's lower bound is anchored at Jan 1 of the
    first complete year (the anchor is dropped unless it is a genuine
    session), so a DB without history still yields the true end."""
    from types import SimpleNamespace
    from backend.rules.experiment import CALENDAR_COMPLETE_YEARS, LiveProvider, _calendar_trading_days
    bh, live = _gate_base_sessions(db, symbol)
    anchor = dt.date(min(CALENDAR_COMPLETE_YEARS), 1, 1)
    through = max(dt.date.today(), anchor) + dt.timedelta(days=far_days)
    ss = LiveProvider._session_list(SimpleNamespace(bh_sessions=bh, live_sessions=list(live) + [anchor]),
                                    through)
    genuine = set(bh) | set(live) | set(_calendar_trading_days(anchor, anchor))
    return [d for d in ss if d != anchor or d in genuine]


def _session_list_horizon(ss: Optional[Sequence[dt.date]], now: dt.datetime, *,
                          error: Optional[str] = None,
                          warn_sessions: int = HORIZON_WARN_SESSIONS) -> tuple[dict, Optional[dict]]:
    """Where the gate's session list ends and, per profile window N, the first
    decision session from which the event gate blocks because offsets 0..N run
    past the list's end (window(): 'the session list ends before offset k').
    Warns when the end is within `warn_sessions` sessions of today OR inside
    the span the gate itself builds its list over (decision + 60 calendar
    days, LiveProvider.prepare) — the second condition is what makes the
    year-end cliff visible ~2 months ahead (the remedy, the next year's NSE
    holiday list in backend/feed/calendar.py + CALENDAR_COMPLETE_YEARS in
    backend/rules/experiment.py, is a reviewed rules change, not a fetch)."""
    today = now.astimezone(IST).date()
    if error is not None or not ss:
        row = {"event_type": "GATE_SESSION_LIST", "warning": "SESSION_LIST_UNAVAILABLE",
               "covers_to": None, "sessions_remaining": None, "days_remaining": None,
               "message": f"the gate's session list could not be read ({error or 'empty'}): "
                          "the event gate's window cannot be evaluated"}
        return {"session_list_end": None, "error": error, **row}, row
    from backend.rules.experiment import CALENDAR_COMPLETE_YEARS
    ss = sorted(set(ss))
    end = ss[-1]
    windows = profile_windows()
    n = len(ss)
    blocked_from = {pid: (ss[n - w].isoformat() if 0 < w <= n else None) for pid, w in sorted(windows.items())}
    all_from = ss[n - min(windows.values())].isoformat() if windows and 0 < min(windows.values()) <= n else None
    first_from = ss[n - max(windows.values())].isoformat() if windows and 0 < max(windows.values()) <= n else None
    remaining = sum(1 for d in ss if today <= d <= end)
    next_year = end.year + 1
    info = {"session_list_end": end.isoformat(), "error": None,
            "calendar_complete_years": list(CALENDAR_COMPLETE_YEARS),
            "sessions_remaining": remaining, "days_remaining": (end - today).days,
            "profile_blocked_from": blocked_from, "first_profile_blocked_from": first_from,
            "every_profile_blocked_from": all_from,
            "basis": "rules/experiment.LiveProvider._session_list on the gate's inputs; per profile window N "
                     "the decision session whose offset N is the list's last session is the last one "
                     "the window can evaluate"}
    warn = None
    lead = end < today + dt.timedelta(days=GATE_SESSION_HORIZON_DAYS)
    if remaining <= warn_sessions or lead:
        per = ", ".join(f"{pid} from {d}" for pid, d in sorted(blocked_from.items(), key=lambda kv: kv[1] or ""))
        warn = {"event_type": "GATE_SESSION_LIST", "warning": "SESSION_LIST_ENDING",
                "covers_to": end.isoformat(), "session_list_end": end.isoformat(),
                "sessions_remaining": remaining, "days_remaining": (end - today).days,
                "profile_blocked_from": blocked_from, "every_profile_blocked_from": all_from,
                "first_profile_blocked_from": first_from,
                "message": (f"NSE {next_year} holiday list not loaded: from {all_from} every profile is "
                            f"blocked by the event gate ({per}; the gate's session list ends {end})"),
                "remedy": (f"add the NSE {next_year} trading-holiday list to backend/feed/calendar.py and "
                           f"{next_year} to CALENDAR_COMPLETE_YEARS in backend/rules/experiment.py "
                           "(a reviewed rules change)")}
    info["warning"] = warn["warning"] if warn else None
    info["message"] = warn["message"] if warn else None
    return info, warn


def _latest_job_runs(db: Session) -> dict:
    """Latest finished run per eventcal scheduler job (eventcal_job_run_v2)."""
    try:
        from .models import EventcalJobRunV2
        rows = list(db.execute(select(EventcalJobRunV2).order_by(EventcalJobRunV2.id.desc()).limit(200)).scalars())
    except Exception:
        return {}
    out: dict = {}
    for r in rows:
        if r.job in out:
            continue
        out[r.job] = {"trigger": r.trigger, "started_at": r.started_at, "finished_at": r.finished_at,
                      "outcome": r.outcome}
    return out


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
        attempts = live_attempts(logs, src.source_id)
        cfg_off = inp.disabled_at(src.source_id, now_utc, pit) if hasattr(inp, "disabled_at") else False
        state, reason = _source_state(src, last_live, last_ok, now_utc, last_replay=last, attempts=attempts,
                                      config_disabled=cfg_off)
        out_sources.append({
            "source_id": src.source_id, "name": src.name, "tier": src.tier,
            "country": src.country, "feed_type": src.feed_type,
            "refresh_cadence": src.refresh_cadence, "enabled": bool(src.enabled) and not cfg_off,
            "registered": True, "state": state, "state_reason": reason,
            "last_fetch": _log_dict(last), "last_success": _log_dict(last_ok),
            "blocked_streak": blocked_streak(attempts),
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
    sl_info, sl_warn = _session_list_horizon(inp.session_list, now_utc, error=inp.session_list_error)
    if sl_warn is not None:
        warnings = warnings + [sl_warn]
    return {
        "generated_at_utc": now_utc.isoformat(timespec="seconds"),
        "states": list(HEALTH_STATES),
        "sources": out_sources,
        "gate_horizons": horizons,
        "gate_session_list": sl_info,
        "horizon_warnings": warnings,
        "source_horizon_warnings": [
            {"source_id": s["source_id"], "schedule_horizon": s["schedule_horizon"],
             "horizon_sessions_remaining": s["horizon_sessions_remaining"], "flag": s["horizon_flag"]}
            for s in out_sources
            if s["horizon_flag"] in ("HORIZON_EXPIRING", "HORIZON_EXPIRED")
            and s.get("feed_type") != "manual"],
        "open_conflicts": inp.open_conflicts,
        "scheduler": {"jobs": inp.job_runs,
                      "note": "latest finished eventcal job runs (eventcal_job_run_v2); refresh daily 07:30 IST "
                              "with per-source cadence gating, horizon watch daily 07:35 IST, verify weekly "
                              "Sun 08:00 IST; a run missed while the laptop slept runs once on wake"},
    }


__all__ = ["DECISION_TIME_IST", "MAX_OFFSET", "RISK_SCORING_REF", "HEALTH_STATES",
           "profile_windows", "decision_ts", "decision_session_for", "gate_session_list",
           "gate_decision_session", "sessions_for_events",
           "gate_calendar", "render_times", "impact_session", "event_row", "revision_row",
           "EventQueryError", "list_events", "event_revisions", "coverage",
           "upcoming_event_hits", "HealthInputs", "feed_health", "contiguous_covered_to",
           "gate_horizon_session_list", "live_attempts", "blocked_streak", "BLOCKED_AFTER_ATTEMPTS"]
