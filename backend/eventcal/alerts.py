"""
eventcal/alerts.py — Part 12 ALERTS for the CALENDAR & EVENT RISK page.

An append-only alert store (eventcal_alert_v2: BEFORE UPDATE/DELETE triggers
abort everything except the one-time `acknowledged_at` stamp) filled by a
generator that runs after every eventcal scheduler job (refresh, horizon
watch, verify, seed verify, the per-source verify trigger, the startup
catch-up — once, at its end) and after every paper decision
(main.v1_paper_eval_job).  Delivery is IN-APP ONLY: GET /api/calendar/alerts,
the calendar page's alerts panel (history + acknowledge) and the
unacknowledged-count badge on the CALENDAR & EVENT RISK tab.  No e-mail, push
or external service exists.

Alert kinds (one row per underlying FACT — dedup_key UNIQUE, so a re-run, or a
wake-up that fires several jobs, inserts zero new rows):

  HIGH_IMPACT_APPROACHING   a high-impact event (a gate-required type, the
                            gate's own taxonomy) impacts a session inside a
                            profile's exclusion window (RELAXED 1 / BALANCED 2 /
                            STRICT 3 sessions from the next decision session)
                            key: profile + type + event date + impact session
  EVENT_DATE_REVISED        a revision moved an event's date      key: uid + revision
  EVENT_CANCELLED           a revision set CANCELLED              key: uid + revision
  EVENT_TIME_CHANGED        a revision moved the scheduled / decision instant
                            (same date)                           key: uid + revision
  RISK_CLUSTER              >= cluster_min (2) distinct high-impact clusters
                            within cluster_window_sessions (3) sessions inside
                            the H=10 look-ahead        key: the set of cluster keys
  SURPRISE_VULNERABILITY_HIGH  SV band crosses into HIGH or EXTREME (or HIGH ->
                            EXTREME), measured against the last KNOWN band
                            (an UNKNOWN blip never re-raises it)
                                                       key: the state change row
  TAIL_RISK_HIGH            Tail Risk enters a high-risk state: a model whose
                            forecast_model_registry row is CALIBRATED has a
                            recent reading at/above the rule's emergency
                            threshold (stress >= 0.35, touch >= 0.50).  Today
                            every S7 model is REJECTED, so this cannot fire;
                            it is wired to the registry state so it does once
                            a model is calibrated      key: the state change row
  CALENDAR_CONFIDENCE_LOW   a profile's Calendar Confidence drops below 70
                            (CC unknown counts as below: fail-closed)
                                                       key: the state change row
  POSITION_EVENT_APPROACHING  an OPEN paper shadow position's remaining hold
                            (to its time-exit session) contains a high-impact
                            event                      key: position + event
  ENTRY_BECAME_INELIGIBLE   gate 13's verdict for a future decision session
                            (the next gate_watch_sessions sessions, per
                            profile) flips ALLOW -> BLOCK between two
                            evaluations                key: the state change row
  ANNOUNCEMENT_DISCOVERED   a new high-impact event_v2 head  key: event_uid
  CALENDAR_HORIZON_WARNING  a feed-health horizon warning becomes active (the
                            same horizon_warnings / source_horizon_warnings the
                            horizon watch logs and /api/calendar/health shows,
                            e.g. SESSION_LIST_ENDING: the NSE holiday list of
                            next year not loaded; they lower C_health)
                                                       key: the state change row

Levels: INFO < WARN < CRITICAL.  EVERY alert is stored; config.toml
[eventcal.alerts] min_level (default WARN; an absent section works) is the
NOTIFICATION level — the panel lists, and the badge counts, unacknowledged
alerts at or above it unless the viewer asks for more.

State memory (eventcal_alert_state_v2, append-only): crossings and flips are
detected against the latest state row of their key; a row is written only
when the observed value CHANGES, so a re-run writes nothing.  A crossing
alert's dedup key names the state row it departs from ("after:<id>"), so even
a run whose writes were lost re-raises the SAME key, never a second alert.
The state-based kinds (SV, Tail Risk, CC, horizon warnings) compare against
"not observed" on the first run, so a state ALREADY in its alerting band
raises exactly one alert then (key "after:0"), never zero.  The first run
also writes a 'baseline' row: revisions / discoveries recorded before it are
history, not news (no flood of alerts for a calendar seeded before alerts
existed); lookback_days caps how old a revision / discovery may be.

Every number the generator reads comes from the existing scoring code
(scoring.build_context / daily structures, surprise_vulnerability_component,
calendar_confidence, gate13_verdicts, tail_risk) — nothing is recomputed
here, and nothing under backend/rules changes.  Gate 13 stays the sole trade
arbiter: an alert never grants or withholds permission.

Operation: run_alerts() runs in the scheduler's thread pool (it is called by
jobs that already do), takes its own lock, commits once, logs every outcome
(each new alert, the run's totals and any failing check) and NEVER raises.
It writes no eventcal_job_run_v2 row: each alert row records when it was first
seen and which job run raised it (run_trigger).
Every check only READS; the state rows and alerts are written together at the
end of the run.  One failing check is reported in the run's errors and never
stops the others.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import threading
from dataclasses import dataclass, field
from typing import Callable, Optional, Sequence

import pytz
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .models import ALERT_LEVELS, EventcalAlertStateV2, EventcalAlertV2, EventRevisionV2, EventV2

log = logging.getLogger(__name__)

IST = pytz.timezone("Asia/Kolkata")
UTC = dt.timezone.utc

LEVELS = ALERT_LEVELS
LEVEL_RANK = {lv: i for i, lv in enumerate(LEVELS)}

K_APPROACH = "HIGH_IMPACT_APPROACHING"
K_DATE = "EVENT_DATE_REVISED"
K_CANCEL = "EVENT_CANCELLED"
K_TIME = "EVENT_TIME_CHANGED"
K_CLUSTER = "RISK_CLUSTER"
K_SV = "SURPRISE_VULNERABILITY_HIGH"
K_TAIL = "TAIL_RISK_HIGH"
K_CC = "CALENDAR_CONFIDENCE_LOW"
K_POSITION = "POSITION_EVENT_APPROACHING"
K_GATE = "ENTRY_BECAME_INELIGIBLE"
K_DISCOVERED = "ANNOUNCEMENT_DISCOVERED"
K_HORIZON = "CALENDAR_HORIZON_WARNING"
ALERT_KINDS = (K_APPROACH, K_DATE, K_CANCEL, K_TIME, K_CLUSTER, K_SV, K_TAIL, K_CC, K_POSITION, K_GATE,
               K_DISCOVERED, K_HORIZON)

JOB_ALERTS = "eventcal_alerts"
LOCK_WAIT_S = 600.0
BASELINE_KEY = "baseline"
TAIL_READING_MAX_AGE = dt.timedelta(days=3)          # an older reading is not a current state
SV_RANK = {"HIGH": 1, "EXTREME": 2}
REVISIONS_PATH = "/api/calendar/events/{uid}/revisions"

_LOCK = threading.Lock()


class AlertNotFound(LookupError):
    pass


def get_session():
    from backend.db.session import get_session as _gs
    return _gs()


def _now() -> dt.datetime:
    return dt.datetime.now(UTC)


def _iso(t: dt.datetime) -> str:
    return t.astimezone(UTC).isoformat(timespec="seconds")


def _aware(ts: Optional[str]) -> Optional[dt.datetime]:
    if not ts:
        return None
    t = dt.datetime.fromisoformat(ts)
    return t if t.tzinfo is not None else t.replace(tzinfo=UTC)


# ── settings ──────────────────────────────────────────────────────────────────

def alert_settings():
    """[eventcal.alerts] with defaults (an absent section, or an unreadable
    config, is the documented default: min_level WARN)."""
    try:
        from backend.settings import get_settings
        return get_settings().eventcal.alerts
    except Exception:                                      # pragma: no cover - config validated at start
        from backend.settings import EventcalAlertsSettings
        return EventcalAlertsSettings()


def normalise_level(level: Optional[str], default: str = "WARN") -> str:
    lv = (level or default).strip().upper()
    if lv not in LEVEL_RANK:
        raise ValueError(f"level must be one of {LEVELS}, not {level!r}")
    return lv


def at_or_above(level: str) -> list[str]:
    return [lv for lv in LEVELS if LEVEL_RANK[lv] >= LEVEL_RANK[level]]


# ── candidates ────────────────────────────────────────────────────────────────

@dataclass
class Candidate:
    dedup_key: str
    kind: str
    level: str
    title: str
    message: str
    payload: dict = field(default_factory=dict)
    event_uid: Optional[str] = None


def _link(url: Optional[str], label: Optional[str] = None) -> Optional[dict]:
    """A source link, http(s) only (the page renders only those as links)."""
    if not url or not str(url).lower().startswith(("https://", "http://")):
        return None
    return {"label": label or url, "url": url}


def _links(*pairs) -> list[dict]:
    out, seen = [], set()
    for url, label in pairs:
        ln = _link(url, label)
        if ln and ln["url"] not in seen:
            seen.add(ln["url"])
            out.append(ln)
    return out


# ── state memory ──────────────────────────────────────────────────────────────

def latest_state(db: Session, key: str) -> Optional[EventcalAlertStateV2]:
    return db.execute(select(EventcalAlertStateV2).where(EventcalAlertStateV2.state_key == key)
                      .order_by(EventcalAlertStateV2.id.desc())).scalars().first()


def latest_known_state(db: Session, key: str, unknown: str) -> Optional[EventcalAlertStateV2]:
    """The latest state row of `key` whose value is not `unknown`."""
    return db.execute(select(EventcalAlertStateV2).where(EventcalAlertStateV2.state_key == key,
                                                         EventcalAlertStateV2.value != unknown)
                      .order_by(EventcalAlertStateV2.id.desc())).scalars().first()


class StateBook:
    """Reads the latest state per key; queues a new row for every key whose
    observed value changed.  Nothing is written until flush()."""

    def __init__(self, db: Session):
        self.db = db
        self.pending: dict[str, tuple[str, Optional[dict]]] = {}

    def observe(self, key: str, value: str, detail: Optional[dict] = None) -> tuple[Optional[str], int, bool]:
        """(previous value, previous row id (0 = none), changed)."""
        last = latest_state(self.db, key)
        prev, prev_id = (last.value, last.id) if last is not None else (None, 0)
        changed = prev != value
        if changed:
            self.pending[key] = (value, detail)
        else:
            self.pending.pop(key, None)
        return prev, prev_id, changed

    def flush(self, now: dt.datetime) -> int:
        for key, (value, detail) in self.pending.items():
            self.db.add(EventcalAlertStateV2(state_key=key, value=value, recorded_at=_iso(now),
                                             detail=json.dumps(detail, sort_keys=True, default=str)
                                             if detail else None))
        n = len(self.pending)
        self.pending = {}
        self.db.flush()
        return n


def baseline_of(db: Session) -> Optional[str]:
    row = db.execute(select(EventcalAlertStateV2).where(EventcalAlertStateV2.state_key == BASELINE_KEY)
                     .order_by(EventcalAlertStateV2.id)).scalars().first()
    return row.recorded_at if row is not None else None


def write_baseline(db: Session, now: dt.datetime) -> str:
    """The first run's instant (written once): revisions / discoveries
    recorded at or before it are history, never alerted."""
    have = baseline_of(db)
    if have is not None:
        return have
    db.add(EventcalAlertStateV2(state_key=BASELINE_KEY, value="started", recorded_at=_iso(now),
                                detail=json.dumps({"note": "alerts started: earlier revisions / discoveries "
                                                           "are history, not alerts"})))
    db.flush()
    return _iso(now)


# ── shared view of the calendar (the scoring code's own structures) ──────────

class View:
    """One scoring context at the next decision session (the /risk default)
    plus the helpers every check shares."""

    def __init__(self, db: Session, now: dt.datetime):
        from . import scoring
        self.scoring = scoring
        self.db = db
        self.now = now
        self.inputs = scoring.Inputs(db)
        self.ctx = scoring.build_context(db, None, now=now, inputs=self.inputs)
        self.D = self.ctx.decision_session
        self.sessions = sorted(set(self.ctx.sessions))
        self.required = set(self.ctx.cal.required)
        self.today = now.astimezone(IST).date()

    def high_impact(self, event_type: str) -> bool:
        return self.scoring.TYPE_ALIASES.get(event_type, event_type) in self.required

    def offset(self, session: dt.date) -> Optional[int]:
        if self.D not in self.sessions or session not in self.sessions:
            return None
        return self.sessions.index(session) - self.sessions.index(self.D)

    def upcoming_high_impact(self):
        """High-impact, still-live, not-yet-happened scored events with an
        impact session on/after the decision session — (event, offset)."""
        out = []
        for e in self.ctx.events:
            if not (e.gate_required or self.high_impact(e.event_type)):
                continue
            if e.impact_session is None or (self.scoring.status_factor(e.status) or 0.0) <= 0.0:
                continue
            if e.instant is not None and e.instant <= self.now:
                continue
            k = self.offset(e.impact_session)
            if k is None or k < 0:
                continue
            out.append((e, k))
        return out

    def event_key(self, e) -> str:
        t = self.scoring.TYPE_ALIASES.get(e.event_type, e.event_type)
        return f"{t}:{e.event_date.isoformat()}:{e.impact_session.isoformat() if e.impact_session else 'none'}"


def _event_payload(e) -> dict:
    d = e.ident()
    return {k: d.get(k) for k in ("event_type", "title", "event_date", "impact_session", "instant_utc", "status",
                                  "gate_required", "sources", "event_uid", "source_url", "known_at", "flags",
                                  "conflict")}


def _event_links(e) -> list[dict]:
    return _links((e.source_url, e.source_id or "source"))


def _when(e) -> str:
    if e.instant is not None:
        return e.instant.astimezone(IST).strftime("%Y-%m-%d %H:%M IST")
    return f"{e.event_date.isoformat()} (untimed)"


# ── checks ────────────────────────────────────────────────────────────────────

def check_approaching(v: View) -> list[Candidate]:
    from . import service
    out = []
    windows = service.profile_windows()
    for e, k in v.upcoming_high_impact():
        for pid, n in windows.items():
            if k > n:
                continue
            level = "CRITICAL" if k == 0 else "WARN"
            where = "the decision session itself" if k == 0 else f"{k} session(s) after the decision session"
            out.append(Candidate(
                dedup_key=f"approach|{pid}|{v.event_key(e)}", kind=K_APPROACH, level=level,
                title=f"{e.event_type} inside the {pid} window ({n} session{'s' if n != 1 else ''})",
                message=(f"{e.title} — {_when(e)} hits NSE session {e.impact_session} ({where}, decision session "
                         f"{v.D}); {pid}'s event window is {n} session(s). Gate 13 decides at 15:00 IST."),
                payload={"profile_id": pid, "window_sessions": n, "offset": k, "decision_session": v.D.isoformat(),
                         "event": _event_payload(e), "links": _event_links(e)},
                event_uid=e.event_uid))
    return out


def check_cluster(v: View, *, window: int = 3, min_clusters: int = 2,
                  horizon: Optional[int] = None) -> list[Candidate]:
    H = horizon if horizon is not None else v.scoring.HORIZON_SESSIONS
    evs = [(e, k) for e, k in v.upcoming_high_impact() if k <= H and e.cluster_key]
    if not evs or v.D not in v.sessions:
        return []
    i0 = v.sessions.index(v.D)
    span = v.sessions[i0:i0 + H + 1]
    sets: list[frozenset] = []
    for j in range(len(span)):
        win = set(span[j:j + window])
        keys = frozenset(e.cluster_key for e, _ in evs if e.impact_session in win)
        if len(keys) >= min_clusters:
            sets.append(keys)
    maximal = [s for s in set(sets) if not any(s < o for o in sets)]
    out = []
    for keys in sorted(maximal, key=lambda s: sorted(s)):
        members = sorted([(e, k) for e, k in evs if e.cluster_key in keys], key=lambda x: (x[1], x[0].event_type))
        first, last = members[0][0].impact_session, members[-1][0].impact_session
        names = ", ".join(f"{e.event_type} ({e.impact_session})" for e, _ in members)
        links = []
        for e, _ in members:
            links += [ln for ln in _event_links(e) if ln not in links]
        out.append(Candidate(
            dedup_key="cluster|" + "+".join(sorted(keys)), kind=K_CLUSTER, level="WARN",
            title=f"Risk cluster: {len(keys)} high-impact events within {window} sessions",
            message=(f"{names} — {len(keys)} distinct high-impact clusters impact sessions {first}..{last} "
                     f"(within {window} sessions; decision session {v.D}). Each cluster scores once (no double "
                     "counting); see /api/calendar/risk for the combined Scheduled Event Risk."),
            payload={"cluster_keys": sorted(keys), "window_sessions": window, "decision_session": v.D.isoformat(),
                     "events": [dict(_event_payload(e), offset=k) for e, k in members], "links": links}))
    return out


def check_sv(v: View, states: StateBook, sv_fn: Optional[Callable] = None) -> list[Candidate]:
    sv = v.scoring.surprise_vulnerability_component(v.db, v.D, sv_fn)
    band = sv.get("band") if sv.get("state") == "OK" else None
    value = band or "UNKNOWN"
    known = latest_known_state(v.db, "sv_band", "UNKNOWN")  # read BEFORE observe queues this run's row
    prev, prev_id, changed = states.observe("sv_band", value,
                                            {"decision_session": v.D.isoformat(), "score": sv.get("score")})
    # a crossing is measured against the last KNOWN band: HIGH -> UNKNOWN (a
    # missing input, e.g. the laptop slept through the snapshot) -> HIGH is
    # not a new crossing; HIGH -> LOW -> HIGH is
    base = known.value if known is not None else None
    if not changed or value not in SV_RANK or SV_RANK[value] <= SV_RANK.get(base or "", 0):
        return []
    score = sv.get("score")
    return [Candidate(
        dedup_key=f"sv_cross|{value}|after:{prev_id}", kind=K_SV,
        level="CRITICAL" if value == "EXTREME" else "WARN",
        title=f"Surprise Vulnerability crossed into {value}",
        message=(f"Surprise Vulnerability {score:.1f} ({value}, PROVISIONAL) at decision session {v.D}; "
                 f"previously {prev or 'not observed'}. Measures fragility if a shock occurs — not the "
                 "probability of an unforeseen event."),
        payload={"decision_session": v.D.isoformat(), "band": value, "previous": prev, "score": score,
                 "label": sv.get("label"), "links": [], "endpoint": "/api/calendar/risk"})]


def tail_readings(db: Session) -> dict:
    """Latest stress / touch probability readings on record (paper shadow
    marks — non-NULL only where the forecast was available): field ->
    {value, ts, position_id}.  Empty when nothing was ever read."""
    out: dict = {}
    if not _table_exists(db, "shadow_mark"):
        return out                                         # no paper tables yet: no readings
    for col in ("stress_prob", "touch_prob"):
        r = db.execute(text(f"SELECT {col}, ts_ist, position_id FROM shadow_mark WHERE {col} IS NOT NULL "
                            "ORDER BY id DESC LIMIT 1")).first()
        if r is not None:
            out[col] = {"value": float(r[0]), "ts": r[1], "position_id": r[2]}
    return out


def _table_exists(db: Session, name: str) -> bool:
    return db.execute(text("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = :n"),
                      {"n": name}).first() is not None


def tail_state(db: Session, decision_date: dt.date, *, readings_fn: Optional[Callable] = None,
               now: Optional[dt.datetime] = None) -> dict:
    """Tail Risk state for alerts, from the registry ONLY: a model counts
    when the latest registry row of its (model_id, version) is CALIBRATED; it
    is HIGH_RISK when its recent reading is at/above the emergency threshold
    of the latest primary rule template (exits.emergency).  A reading of a
    model that is not CALIBRATED never counts."""
    from . import scoring
    from backend.rules.registry import load_model_config, primary_rules
    now = now or _now()
    tr = scoring.tail_risk(db, decision_date)
    fc = load_model_config()["forecasters"]
    latest = max(r.version for r in primary_rules())
    em = next(r for r in primary_rules() if r.version == latest).template.exits.emergency
    spec = (("STRESS", "stress_prob", float(em.stress_prob_threshold)),
            ("TOUCH", "touch_prob", float(em.touch_prob_threshold)))
    by_id = {m["model_id"]: m for m in tr.get("models") or []}
    readings = (readings_fn or tail_readings)(db)
    models, calibrated_any, high = [], False, []
    for key, col, thr in spec:
        mid = fc[key]["model_id"]
        m = by_id.get(mid) or {}
        statuses = sorted({r.get("status") for r in m.get("registry_rows") or []})
        cal = "CALIBRATED" in statuses
        calibrated_any |= cal
        rd = readings.get(col)
        fresh = False
        if rd is not None and rd.get("ts"):
            t = _aware(rd["ts"])
            fresh = t is not None and now - t <= TAIL_READING_MAX_AGE
        is_high = bool(cal and rd is not None and fresh and rd["value"] >= thr)
        if is_high:
            high.append(key)
        models.append({"key": key, "model_id": mid, "registry_statuses": statuses, "calibrated": cal,
                       "reading": rd, "reading_fresh": fresh, "threshold": thr, "high": is_high})
    state = "HIGH_RISK" if high else ("NORMAL" if calibrated_any else (tr.get("state") or "UNAVAILABLE"))
    return {"state": state, "high_models": high, "models": models, "tile_state": tr.get("state"),
            "tile_display": tr.get("display")}


def check_tail(v: View, states: StateBook, readings_fn: Optional[Callable] = None) -> list[Candidate]:
    ts = tail_state(v.db, v.D, readings_fn=readings_fn, now=v.now)
    prev, prev_id, changed = states.observe("tail_risk", ts["state"], {"high_models": ts["high_models"]})
    if not changed or ts["state"] != "HIGH_RISK":
        return []
    parts = [f"{m['model_id']} reading {m['reading']['value']:.2f} >= threshold {m['threshold']:.2f}"
             for m in ts["models"] if m["high"]]
    return [Candidate(
        dedup_key=f"tail_high|after:{prev_id}", kind=K_TAIL, level="CRITICAL",
        title="Tail Risk entered a high-risk state",
        message=("; ".join(parts) + f" (CALIBRATED in forecast_model_registry; previously {prev or 'not observed'})."
                 " The emergency exit rule reads the same probabilities."),
        payload={"decision_session": v.D.isoformat(), "previous": prev, "models": ts["models"], "links": []})]


def check_cc(v: View, states: StateBook) -> list[Candidate]:
    from .confidence import CC_MIN
    cc_all = v.scoring.calendar_confidence(v.db, v.ctx)
    out = []
    for pid in sorted(cc_all):
        cc = cc_all[pid]
        score = cc.get("score")
        below = score is None or round(float(score), 1) < CC_MIN
        value = "BELOW" if below else "OK"
        prev, prev_id, changed = states.observe(f"cc|{pid}", value,
                                                {"decision_session": v.D.isoformat(), "score": score})
        if not changed or value != "BELOW":
            continue
        shown = "unknown" if score is None else f"{float(score):.1f}"
        out.append(Candidate(
            dedup_key=f"cc_low|{pid}|after:{prev_id}", kind=K_CC, level="WARN",
            title=f"Calendar Confidence below {CC_MIN:.0f} ({pid})",
            message=(f"Calendar Confidence {shown} for {pid} at decision session {v.D} (previously "
                     f"{prev or 'not observed'}): the composite shows RISK ASSESSMENT INCOMPLETE until it recovers."
                     + (" An unknown CC counts as below (missing data is never good)." if score is None else "")),
            payload={"profile_id": pid, "score": score, "threshold": CC_MIN, "decision_session": v.D.isoformat(),
                     "previous": prev, "points": cc.get("points"),
                     "links": [], "endpoint": "/api/calendar/risk"}))
    return out


HORIZON_PREFIX = "horizon|"


def check_horizon(v: View, states: StateBook, health: Optional[dict] = None) -> list[Candidate]:
    """One state key per active horizon warning ("ACTIVE"); a key seen before
    and no longer reported goes "CLEAR".  ACTIVE after not-observed / CLEAR
    raises one WARN (a daily-changing message, e.g. sessions remaining, is the
    same state: no repeat)."""
    from . import service
    h = health if health is not None else service.feed_health(v.db, now=v.now)
    active: dict[str, tuple[str, dict]] = {}
    for w in h.get("horizon_warnings") or []:
        what = w.get("warning") or "WARNING"
        active[f"{HORIZON_PREFIX}{w.get('event_type')}|{what}"] = (
            f"{w.get('event_type')} {what}", w)
    for w in h.get("source_horizon_warnings") or []:
        what = w.get("flag") or "WARNING"
        active[f"{HORIZON_PREFIX}source:{w.get('source_id')}|{what}"] = (f"source {w.get('source_id')} {what}", w)
    seen = set(v.db.execute(select(EventcalAlertStateV2.state_key)
                            .where(EventcalAlertStateV2.state_key.like(HORIZON_PREFIX + "%"))).scalars())
    for key in sorted(seen - set(active)):
        states.observe(key, "CLEAR")
    out = []
    for key, (label, w) in sorted(active.items()):
        prev, prev_id, changed = states.observe(key, "ACTIVE")
        if not changed:
            continue
        msg = w.get("message") or (f"covers to {w.get('covers_to')}" if w.get("covers_to") else
                                   f"schedule horizon {w.get('schedule_horizon')}, "
                                   f"{w.get('horizon_sessions_remaining')} session(s) left")
        out.append(Candidate(
            dedup_key=f"horizon|{key[len(HORIZON_PREFIX):]}|after:{prev_id}", kind=K_HORIZON, level="WARN",
            title=f"Calendar horizon warning: {label}",
            message=(f"{msg}" + (f" Remedy: {w['remedy']}" if w.get("remedy") else "")
                     + f" (previously {prev or 'not observed'}; lowers C_health / Calendar Confidence)."),
            payload={"warning": w, "previous": prev, "links": [], "endpoint": "/api/calendar/health"}))
    return out


PAPER_MODE = "paper"                                       # backend/rules/status.MODES: backtest | paper | live_shadow


def open_positions(db: Session) -> list[dict]:
    """Every OPEN paper shadow position (the paper ledgers' positions).
    shadow_position also holds backtest / live_shadow rows (column `mode`,
    CHECK mode IN backend.rules.status.MODES): only mode = 'paper' is read,
    so an open backtest position never raises a POSITION_EVENT_APPROACHING
    alert."""
    if not _table_exists(db, "shadow_position"):
        return []                                          # no paper tables yet: no positions
    rows = db.execute(text("SELECT id, rule_id, version, mode, expiry, entry_ts_ist, lots, symbol "
                           "FROM shadow_position WHERE status = 'open' AND mode = :mode ORDER BY id"),
                      {"mode": PAPER_MODE}).all()
    return [{"id": r[0], "rule_id": r[1], "version": r[2], "mode": r[3], "expiry": r[4], "entry_ts_ist": r[5],
             "lots": r[6], "symbol": r[7]} for r in rows]


def check_positions(v: View, positions: Optional[Sequence[dict]] = None) -> list[Candidate]:
    from backend.rules.exits import last_session_before_expiry
    pos = list(positions) if positions is not None else open_positions(v.db)
    if not pos:
        return []
    out = []
    evs = []
    for e in v.ctx.events:
        if not (e.gate_required or v.high_impact(e.event_type)) or e.impact_session is None:
            continue
        if (v.scoring.status_factor(e.status) or 0.0) <= 0.0:
            continue
        if e.instant is not None and e.instant <= v.now:
            continue
        if e.impact_session < v.today:
            continue
        evs.append(e)
    for p in pos:
        try:
            exp = dt.date.fromisoformat(str(p["expiry"])[:10])
            exit_s, _src = last_session_before_expiry(exp, v.sessions)
        except Exception:
            continue                                       # expiry beyond the session list: no exit session
        for e in evs:
            if e.impact_session > exit_s:
                continue
            k = v.offset(e.impact_session)
            near = k is not None and k <= 1
            out.append(Candidate(
                dedup_key=f"position|{p['id']}|{v.event_key(e)}", kind=K_POSITION,
                level="CRITICAL" if near else "WARN",
                title=f"Open paper position #{p['id']} holds through {e.event_type}",
                message=(f"{p['rule_id']} v{p['version']} ({p['mode']}) shadow position #{p['id']}, expiry {exp}, "
                         f"time exit {exit_s} 15:00 IST — {e.title} {_when(e)} hits session {e.impact_session} "
                         "inside the remaining hold."),
                payload={"position": {k2: p.get(k2) for k2 in ("id", "rule_id", "version", "mode", "expiry",
                                                                "entry_ts_ist", "lots", "symbol")},
                         "exit_session": exit_s.isoformat(), "offset": k, "event": _event_payload(e),
                         "links": _event_links(e)},
                event_uid=e.event_uid))
    return out


def gate_verdicts_ahead(v: View, n_sessions: int) -> dict:
    """{(profile_id, session): (ALLOW|BLOCK|<state>, verdict text)} for the
    next n decision sessions (from the decision session), each evaluated by
    gate 13 itself (scoring.gate13_verdicts) with today's knowledge."""
    if v.D not in v.sessions:
        return {}
    i0 = v.sessions.index(v.D)
    out = {}
    for s in v.sessions[i0:i0 + max(0, n_sessions)]:
        ctx = v.ctx if s == v.D else v.scoring.build_context(v.db, s, now=v.now, inputs=v.inputs)
        if ctx.decision_session != s:
            continue
        for pid, g in v.scoring.gate13_verdicts(ctx).items():
            st = g.get("state")
            perm = {"passed": "ALLOW", "failed": "BLOCK", "unavailable": "BLOCK"}.get(st, (st or "UNAVAILABLE").upper())
            out[(pid, s)] = (perm, g.get("verdict"), list(g.get("reasons") or []))
    return out


def check_gate(v: View, states: StateBook, n_sessions: int = 5) -> list[Candidate]:
    out = []
    for (pid, s), (perm, verdict, reasons) in sorted(gate_verdicts_ahead(v, n_sessions).items(),
                                                     key=lambda x: (x[0][1], x[0][0])):
        prev, prev_id, changed = states.observe(f"gate13|{pid}|{s.isoformat()}", perm,
                                                {"verdict": verdict, "evaluated_for": s.isoformat()})
        if not changed or prev != "ALLOW" or perm != "BLOCK":
            continue
        out.append(Candidate(
            dedup_key=f"gate_flip|{pid}|{s.isoformat()}|after:{prev_id}", kind=K_GATE,
            level="CRITICAL" if s == v.D else "WARN",
            title=f"{pid}: entry on {s} is no longer eligible (gate 13 ALLOW → BLOCK)",
            message=(f"Gate 13 (event_risk) for the {s} 15:00 IST decision was ALLOW at the previous evaluation and "
                     f"is now BLOCK: {verdict}"),
            payload={"profile_id": pid, "session": s.isoformat(), "previous": prev, "now": perm,
                     "verdict": verdict, "reasons": reasons, "links": [],
                     "endpoint": f"/api/calendar/risk?date={s.isoformat()}"}))
    return out


def _since(v_now: dt.datetime, base_iso: str, lookback_days: int) -> str:
    lo = _iso(v_now - dt.timedelta(days=max(0, lookback_days)))
    return max(lo, base_iso)


def check_revisions(db: Session, now: dt.datetime, base_iso: str, *, lookback_days: int = 14,
                    high_impact: Callable[[str], bool]) -> list[Candidate]:
    """Date moves, cancellations and time moves, one alert per revision,
    classified on the ACTUAL field diff against the previous revision (so a
    manual correction is covered exactly like a fetched one)."""
    lo = _since(now, base_iso, lookback_days)
    hi = _iso(now)
    today = now.astimezone(IST).date()
    revs = list(db.execute(select(EventRevisionV2).where(EventRevisionV2.recorded_at > lo,
                                                         EventRevisionV2.recorded_at <= hi,
                                                         EventRevisionV2.revision_seq > 1)
                           .order_by(EventRevisionV2.id)).scalars())
    out = []
    for r in revs:
        prev = db.execute(select(EventRevisionV2).where(EventRevisionV2.event_uid == r.event_uid,
                                                        EventRevisionV2.revision_seq == r.revision_seq - 1)
                          ).scalars().first()
        if prev is None:
            continue
        if r.status == "CANCELLED" and prev.status != "CANCELLED":
            kind, what = K_CANCEL, "cancelled"
        elif r.event_date != prev.event_date:
            kind, what = K_DATE, f"date {prev.event_date} → {r.event_date}"
        elif (r.event_ts_utc != prev.event_ts_utc) or (r.decision_ts_utc != prev.decision_ts_utc):
            kind, what = K_TIME, (f"time {prev.decision_ts_utc or prev.event_ts_utc or 'untimed'} → "
                                  f"{r.decision_ts_utc or r.event_ts_utc or 'untimed'} (UTC)")
        else:
            continue
        latest_date = max(r.event_date, prev.event_date)
        if dt.date.fromisoformat(latest_date) < today - dt.timedelta(days=7):
            continue                                       # long past: history, not an alert
        hi_imp = high_impact(r.event_type)
        manual = (r.entered_by or "").startswith("manual:")
        note = None
        if r.change_note:
            try:
                note = json.loads(r.change_note)
            except ValueError:
                note = r.change_note
        override = bool(isinstance(note, dict) and note.get("overrides_official"))
        out.append(Candidate(
            dedup_key=f"{kind.lower()}|{r.event_uid}|{r.revision_seq}", kind=kind,
            level="WARN" if hi_imp else "INFO",
            title=f"{r.event_type} {what}" + (" (manual)" if manual else ""),
            message=(f"{r.title}: {what} — revision #{r.revision_seq} by {r.entered_by} at {r.recorded_at} "
                     f"({r.change_kind}); status {prev.status} → {r.status}."
                     + (" Manual override of an official source's value — the official value stays in the "
                        "revision chain and is shown beside it." if override else "")),
            payload={"event_uid": r.event_uid, "revision_seq": r.revision_seq, "change_kind": r.change_kind,
                     "entered_by": r.entered_by, "manual": manual, "overrides_official": override,
                     "previous": {"event_date": prev.event_date, "event_ts_utc": prev.event_ts_utc,
                                  "decision_ts_utc": prev.decision_ts_utc, "status": prev.status,
                                  "source_id": prev.source_id},
                     "new": {"event_date": r.event_date, "event_ts_utc": r.event_ts_utc,
                             "decision_ts_utc": r.decision_ts_utc, "status": r.status, "source_id": r.source_id},
                     "high_impact": hi_imp, "revisions_endpoint": REVISIONS_PATH.format(uid=r.event_uid),
                     "links": _links((r.source_url, r.source_id), (prev.source_url, prev.source_id))},
            event_uid=r.event_uid))
    return out


def check_discovered(db: Session, now: dt.datetime, base_iso: str, *, lookback_days: int = 14,
                     high_impact: Callable[[str], bool]) -> list[Candidate]:
    lo = _since(now, base_iso, lookback_days)
    hi = _iso(now)
    today = now.astimezone(IST).date().isoformat()
    heads = db.execute(select(EventV2).where(EventV2.first_discovered > lo, EventV2.first_discovered <= hi,
                                             EventV2.event_date >= today,
                                             EventV2.status.notin_(("CANCELLED", "COMPLETED")))
                       .order_by(EventV2.id)).scalars()
    out = []
    for h in heads:
        if not high_impact(h.event_type):
            continue
        out.append(Candidate(
            dedup_key=f"discovered|{h.event_uid}", kind=K_DISCOVERED, level="WARN",
            title=f"New high-impact event: {h.event_type} {h.event_date}",
            message=(f"{h.title} ({h.status}) first stored {h.first_discovered} from {h.source_id}"
                     + (" (manual entry)" if h.source_id.startswith("MANUAL_") else "") + "."),
            payload={"event_uid": h.event_uid, "event_type": h.event_type, "event_date": h.event_date,
                     "status": h.status, "source_id": h.source_id, "first_discovered": h.first_discovered,
                     "event_ts_utc": h.event_ts_utc, "decision_ts_utc": h.decision_ts_utc,
                     "revisions_endpoint": REVISIONS_PATH.format(uid=h.event_uid),
                     "links": _links((h.source_url, h.source_id))},
            event_uid=h.event_uid))
    return out


# ── the generator ─────────────────────────────────────────────────────────────

def _insert(db: Session, cands: Sequence[Candidate], *, now: dt.datetime, trigger: str) -> list[EventcalAlertV2]:
    by_key: dict[str, Candidate] = {}
    for c in cands:
        if c.level not in LEVEL_RANK or c.kind not in ALERT_KINDS:
            raise ValueError(f"bad alert candidate {c.kind}/{c.level}")
        by_key.setdefault(c.dedup_key[:240], c)
    if not by_key:
        return []
    have = set()
    keys = list(by_key)
    for i in range(0, len(keys), 400):
        have |= set(db.execute(select(EventcalAlertV2.dedup_key)
                               .where(EventcalAlertV2.dedup_key.in_(keys[i:i + 400]))).scalars())
    new = []
    for k, c in by_key.items():
        if k in have:
            continue
        row = EventcalAlertV2(dedup_key=k, kind=c.kind, level=c.level, first_seen=_iso(now), title=c.title,
                              message=c.message, payload=json.dumps(c.payload, sort_keys=True, default=str),
                              event_uid=c.event_uid, run_trigger=(trigger or "manual")[:40])
        try:
            with db.begin_nested():                        # a concurrent writer of the same fact: skip it
                db.add(row)
                db.flush()
        except IntegrityError:
            continue
        new.append(row)
    return new


def generate(db: Session, *, now: Optional[dt.datetime] = None, trigger: str = "manual",
             settings=None, sv_fn: Optional[Callable] = None, readings_fn: Optional[Callable] = None,
             positions: Optional[Sequence[dict]] = None) -> dict:
    """Evaluate every check (reads only), then append — together, at the
    end — the changed state rows and the alerts whose fact is new.  Flushes;
    the caller commits.  A failing check is reported in `errors` and never
    stops the others."""
    now = now or _now()
    cfg = settings or alert_settings()
    base_iso = baseline_of(db) or _iso(now)
    states = StateBook(db)
    cands: list[Candidate] = []
    errors: list[dict] = []
    checks_run: list[str] = []

    def run(name: str, fn: Callable[[], list]):
        try:
            got = fn()
            cands.extend(got)
            checks_run.append(name)
        except Exception as exc:
            log.warning("eventcal alerts: check %s failed: %s: %s", name, type(exc).__name__, exc)
            errors.append({"check": name, "error": f"{type(exc).__name__}: {exc}"})

    view: Optional[View] = None
    try:
        view = View(db, now)
    except Exception as exc:
        log.warning("eventcal alerts: scoring context unavailable: %s: %s", type(exc).__name__, exc)
        errors.append({"check": "context", "error": f"{type(exc).__name__}: {exc}"})
    if view is not None:
        hi_imp = view.high_impact
        run("approaching", lambda: check_approaching(view))
        run("cluster", lambda: check_cluster(view, window=int(cfg.cluster_window_sessions),
                                             min_clusters=int(cfg.cluster_min)))
        run("surprise_vulnerability", lambda: check_sv(view, states, sv_fn))
        run("tail_risk", lambda: check_tail(view, states, readings_fn))
        run("calendar_confidence", lambda: check_cc(view, states))
        run("horizon", lambda: check_horizon(view, states))
        run("positions", lambda: check_positions(view, positions))
        run("gate_watch", lambda: check_gate(view, states, int(cfg.gate_watch_sessions)))
    else:
        from .scoring import TYPE_ALIASES
        req: set = set()
        try:
            from . import service
            req = set(service.gate_calendar(db)[0].required)
        except Exception as exc:
            errors.append({"check": "gate_calendar", "error": f"{type(exc).__name__}: {exc}"})

        def hi_imp(t: str) -> bool:
            return TYPE_ALIASES.get(t, t) in req
    run("revisions", lambda: check_revisions(db, now, base_iso, lookback_days=int(cfg.lookback_days),
                                             high_impact=hi_imp))
    run("discovered", lambda: check_discovered(db, now, base_iso, lookback_days=int(cfg.lookback_days),
                                               high_impact=hi_imp))
    # writes: baseline (first run), changed states, new alerts — one flush
    write_baseline(db, now)
    n_states = states.flush(now)
    new = _insert(db, cands, now=now, trigger=trigger)
    db.flush()
    min_level = normalise_level(getattr(cfg, "min_level", "WARN"))
    notified = [a for a in new if LEVEL_RANK[a.level] >= LEVEL_RANK[min_level]]
    return {"candidates": len(cands), "new": len(new), "notified": len(notified), "min_level": min_level,
            "state_changes": n_states,
            "new_alerts": [{"id": a.id, "kind": a.kind, "level": a.level, "dedup_key": a.dedup_key,
                            "title": a.title} for a in new],
            "checks": checks_run, "errors": errors,
            "decision_session": view.D.isoformat() if view is not None else None}


def run_alerts(trigger: str = "manual", now: Optional[dt.datetime] = None, *,
               session_factory: Optional[Callable] = None, source: Optional[str] = None, **kw) -> dict:
    """The scheduler entry point (called after each eventcal job and each
    paper decision; `source` names it): own lock, one commit, every
    outcome logged (the alert rows carry first_seen + run_trigger; the
    calling job's return value carries this summary), NEVER raises."""
    started = now or _now()
    label = f"{source}:{trigger}" if source else (trigger or "manual")
    try:
        cfg = alert_settings()
        if not getattr(cfg, "enabled", True):
            log.info("%s [%s]: disabled ([eventcal.alerts].enabled = false)", JOB_ALERTS, trigger)
            return {"job": JOB_ALERTS, "trigger": trigger, "outcome": "disabled"}
    except Exception:                                      # pragma: no cover
        cfg = None
    from backend import quiet_window as QW
    if not QW.acquire(_LOCK, LOCK_WAIT_S, JOB_ALERTS):
        if QW.deferred():                                  # decision window: the guard defers the run
            return {"job": JOB_ALERTS, "trigger": trigger, "outcome": "skipped", "reason": QW.deferred()}
        log.error("%s [%s]: another alert run held the lock for %.0f s — skipped", JOB_ALERTS, trigger, LOCK_WAIT_S)
        return {"job": JOB_ALERTS, "trigger": trigger, "outcome": "skipped", "reason": "lock wait timed out"}
    factory = session_factory or get_session
    try:
        with factory() as db:
            res = generate(db, now=now, trigger=label, settings=cfg, **kw)
            res["source"] = source
            outcome = "ok" if not res["errors"] else ("partial" if res["checks"] else "failed")
            res["started_at"] = _iso(started)
            db.commit()
        for a in res["new_alerts"]:
            (log.warning if LEVEL_RANK[a["level"]] >= LEVEL_RANK["WARN"] else log.info)(
                "%s [%s]: NEW %s %s — %s", JOB_ALERTS, trigger, a["level"], a["kind"], a["title"])
        log.info("%s [%s]: %s — %d new alert(s) (%d at/above %s), %d candidate(s), %d check error(s)",
                 JOB_ALERTS, trigger, outcome, res["new"], res["notified"], res["min_level"], res["candidates"],
                 len(res["errors"]))
        return {"job": JOB_ALERTS, "trigger": trigger, "outcome": outcome, **res}
    except Exception as exc:                               # scheduler jobs must not die
        log.exception("%s [%s] failed: %s", JOB_ALERTS, trigger, exc)
        return {"job": JOB_ALERTS, "trigger": trigger, "outcome": "failed", "error": f"{type(exc).__name__}: {exc}"}
    finally:
        _LOCK.release()


# ── reads + the acknowledgement stamp (routes) ────────────────────────────────

def alert_row(a: EventcalAlertV2) -> dict:
    try:
        payload = json.loads(a.payload)
    except ValueError:
        payload = {"raw": a.payload}
    return {"id": a.id, "kind": a.kind, "level": a.level, "dedup_key": a.dedup_key, "first_seen": a.first_seen,
            "title": a.title, "message": a.message, "payload": payload, "links": payload.get("links") or [],
            "event_uid": a.event_uid, "run_trigger": a.run_trigger, "acknowledged_at": a.acknowledged_at,
            "acknowledged": a.acknowledged_at is not None}


def list_alerts(db: Session, *, min_level: Optional[str] = None, include_acknowledged: bool = True,
                kinds: Optional[Sequence[str]] = None, limit: int = 200) -> dict:
    cfg_level = normalise_level(getattr(alert_settings(), "min_level", "WARN"))
    lv = normalise_level(min_level, cfg_level) if min_level else cfg_level
    q = select(EventcalAlertV2).where(EventcalAlertV2.level.in_(at_or_above(lv)))
    if not include_acknowledged:
        q = q.where(EventcalAlertV2.acknowledged_at.is_(None))
    if kinds:
        bad = [k for k in kinds if k not in ALERT_KINDS]
        if bad:
            raise ValueError(f"unknown alert kind(s) {bad}; one of {list(ALERT_KINDS)}")
        q = q.where(EventcalAlertV2.kind.in_(list(kinds)))
    rows = list(db.execute(q.order_by(EventcalAlertV2.id.desc()).limit(max(1, min(int(limit), 1000)))).scalars())
    return {"min_level": lv, "configured_min_level": cfg_level, "levels": list(LEVELS), "kinds": list(ALERT_KINDS),
            "include_acknowledged": include_acknowledged, "count": len(rows),
            "unacknowledged": unacknowledged_count(db, lv)["count"],
            "delivery": "in-app only (this panel and the tab badge); no e-mail, push or external service",
            "alerts": [alert_row(a) for a in rows]}


def unacknowledged_count(db: Session, min_level: Optional[str] = None) -> dict:
    lv = normalise_level(min_level, normalise_level(getattr(alert_settings(), "min_level", "WARN"))) \
        if min_level else normalise_level(getattr(alert_settings(), "min_level", "WARN"))
    by = {}
    for level, n in db.execute(text("SELECT level, COUNT(*) FROM eventcal_alert_v2 WHERE acknowledged_at IS NULL "
                                    "GROUP BY level")).all():
        by[level] = int(n)
    return {"min_level": lv, "count": sum(n for k, n in by.items() if k in at_or_above(lv)),
            "by_level": {k: by.get(k, 0) for k in LEVELS}}


def acknowledge(db: Session, alert_id: int, *, now: Optional[dt.datetime] = None) -> dict:
    """Set the one-time acknowledgement stamp (the ONLY permitted update).
    Idempotent: an already-acknowledged alert keeps its first stamp."""
    a = db.get(EventcalAlertV2, int(alert_id))
    if a is None:
        raise AlertNotFound(f"unknown alert id {alert_id}")
    already = a.acknowledged_at is not None
    if not already:
        db.execute(text("UPDATE eventcal_alert_v2 SET acknowledged_at = :t WHERE id = :i AND acknowledged_at IS NULL"),
                   {"t": _iso(now or _now()), "i": int(alert_id)})
        db.flush()
        db.expire(a)
    return {**alert_row(db.get(EventcalAlertV2, int(alert_id))), "already_acknowledged": already}


__all__ = ["ALERT_KINDS", "LEVELS", "LEVEL_RANK", "JOB_ALERTS", "Candidate", "View", "generate", "run_alerts",
           "list_alerts", "unacknowledged_count", "acknowledge", "alert_row", "tail_state", "tail_readings",
           "open_positions", "StateBook", "latest_state", "latest_known_state", "baseline_of", "write_baseline", "normalise_level",
           "AlertNotFound",
           "alert_settings", "check_approaching", "check_cluster", "check_sv", "check_tail", "check_cc", "check_horizon",
           "check_positions", "check_gate", "check_revisions", "check_discovered", "gate_verdicts_ahead"]
