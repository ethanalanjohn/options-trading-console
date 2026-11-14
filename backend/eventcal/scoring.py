"""
eventcal/scoring.py — Stage 4 scoring v0 (PROVISIONAL): Scheduled Event Risk,
the Tail Risk state chip, the strategy-specific composite and the horizon
summaries.  Calendar Confidence lives in confidence.py; Surprise
Vulnerability in fragility.py (another module — consumed here through
`surprise_vulnerability(db, decision_date)` only).

Binding design: docs/EVENT_RISK_SCORING_METHODOLOGY.md §1–§9 (formulas, state
machine, override order) with ONE product override from the user's spec:

DISPLAY BANDS (replace the 4-band table of methodology §8) — for SER, SV, CC
and the composite:  0–19 LOW · 20–39 MODERATE · 40–59 ELEVATED · 60–79 HIGH ·
80–100 EXTREME; plus the distinct states UNKNOWN, RESEARCH_ONLY, UNAVAILABLE,
RISK_ASSESSMENT_INCOMPLETE and the PROVISIONAL label.  The band is taken on
the DISPLAYED value (rounded to 0.1) so a shown "80.0" is never HIGH.  The
never-hide-critical rule (§8 rule 4) becomes: any individual component (SER or
SV) in the EXTREME band ⇒ composite EXTREME.  Bands are display
classifications only, NEVER trading permissions: gate 13 (rules/evaluate.py)
stays the sole trade arbiter and its verdict is carried verbatim beside every
composite.  Every number carries label PROVISIONAL until Stage 6.

Scheduled Event Risk (methodology §2–§5)
----------------------------------------
    w_i = B(type) × d(k) × s(status) [× 0.95 if untimed], clipped to [0, 0.99]
    d(k) = 1 for k ∈ {0,1};  2^(−(k−1)/3) for 2 ≤ k ≤ H;  0 for k > H = 10
    w_c = max(w_i : i ∈ cluster c)  (earnings exception below), clipped
    SER = 100 × (1 − ∏_c (1 − w_c))

* k is the session offset of the event's impact session from the decision
  session on the GATE's session list (service.gate_session_list — the
  rules/experiment LiveProvider list itself), and the impact session is the
  gate's own `event_session()` through service.impact_session — a timed event
  hits the first session whose 15:30 IST close is at/after it (a US 08:30 ET
  release = 19:00 IST hits the NEXT session), an untimed one the session on/
  after its date.  feed.calendar is never consulted for offsets.
* Clusters are dedup.cluster_key(type, impact-session date) (rules 1, 2, 4);
  the EARNINGS cluster (rule 3) is the sole additive exception:
  w_c = max(w) + 0.05 × (n_heavy − 1), capped at 0.45 (never below max(w)).
* Multi-day meetings score only their decision publication (decision_ts);
  the meeting dates are shown as context.

Event inputs and source precedence (no FOMC is ever counted twice)
------------------------------------------------------------------
Two sources are read at the decision instant T (15:00 IST of the decision
session, the live locked rule config version 4):
  (1) event_v2 via store.as_of(db, T) — the latest revision recorded at/before
      T per event; first discovery after T is invisible; backfilled rows need
      a citable known_at ≤ T (hindsight-only rows never score);
  (2) the gate's v1 calendar (service.gate_calendar → EventCalendar,
      event_calendar_v1 or the definitions seed — the gate's own selection
      rule) via EventCalendar.known_events(T) for the gate-required types —
      the known_by() discipline incl. withdrawals.
ALL rows (v1 and v2) are THE SAME real-world event when their types match
(US_FOMC_DECISION ≡ US_FOMC, RBI_MPC_DECISION ≡ RBI_MPC) and their event
dates are within ±3 calendar days of the group's earliest date (the
data-quality §4 conflict cluster) — grouped BEFORE session mapping, so a gate
row plus two event_v2 rows of one meeting are one event (NIFTY_EARNINGS_* are
per-company and never grouped).  The group is merged into ONE scored event:
  * existence and citation (known_at) come from the gate record (v1);
  * lifecycle status, SEP flag, last-checked clock and title detail from v2;
  * when the rows disagree on date (or on time by > 30 min, or v2 says
    CANCELLED while another row still lists it, or they map to different
    impact sessions — e.g. untimed vs timed) the group is a SOURCE CONFLICT:
    it is scored once, at the EARLIER impact session (the conservative,
    higher-weight one), its status is downgraded to PROVISIONAL (data-quality
    §4: confidence drops while sources disagree), and both values are shown.
A v1 event with no v2 twin scores with status CONFIRMED (a cited official
schedule document with known_at ≤ T; the v1 tables have no lifecycle).  A v2
event with no v1 twin scores on its own.  Independently of the merge, two
rows of one type/family on one impact session share a cluster key, so w_c =
max never sums them.

Missing inputs are never zero
-----------------------------
An event type with no base weight, a gate session list that ends before
offset H (the look-ahead is cut short; visible events just beyond its end
are listed), or days in the look-ahead (previous session .. D+H) where a
gate-required type is uncovered at T (daily_ser → _span_gaps) make SER state
UNKNOWN with the reason and a score_lower_bound from the mappable events —
never a 0.  SER = 0 with state
OK is a claim of verified absence only in combination with Calendar
Confidence; the composite turns missing coverage into
RISK_ASSESSMENT_INCOMPLETE.

Composite (methodology §8, override order; earlier rules are never
overridden by later ones), per profile RELAXED_P1 / BALANCED_P1 / STRICT_P1
of IRON_CONDOR_V1 (latest primary rule version):
  1. C_cov = 0 or CC < 70 ⇒ RISK_ASSESSMENT_INCOMPLETE: no number, no band;
     names the missing types/days.  Nothing outranks it, but an EXTREME SER /
     SV / holding period is named in `extreme_component` and the display.
  1b. Holding period (PROVISIONAL operator decision, Stage 6 tests it).  An
     EXTREME-grade event = the top contributor of a hold session whose OWN
     offset-0 events (noisy-OR of the clusters impacting that session, not the
     look-ahead daily SER; on the entry session, events published at or before
     the 15:00 IST entry excluded) reach >= 80.  (i) One on the ENTRY session or in the last
     two sessions up to and including the exit ⇒ band EXTREME, never green, the
     event and session named.  (ii) Otherwise, an EXTREME-grade event anywhere
     in the hold, or an EXTREME held-to-exit exposure / max daily SER (lower
     bound included) ⇒ the band of rules 3-5 stands, never green, and the
     always-rendered marker `hold_extreme` {event, date, session_offset, value}
     ("HOLD EXTREME FOMC 2026-12-09") rides on every composite state.
  2. The gate-13 verdict (evaluate_session's own event_risk outcome on the
     gate's own window_input) is carried verbatim alongside, always.
  3. Any component UNKNOWN ⇒ state UNKNOWN: "≥ <band from known components>
     (component X unknown)" — never LOW/green.  When that floor is EXTREME
     (a known component, or the SER lower bound, ≥ 80) the band IS EXTREME
     (rule 4 amendment: "regardless of the others", an unknown one included);
     state stays UNKNOWN and the score None.
  4. Any component EXTREME (≥ 80) ⇒ composite EXTREME.
  5. C = 100 × (1 − (1 − SER/100) × (1 − 0.5 × SV/100)); LOW is green only
     when every in-horizon gate-required event is CONFIRMED-grade without a
     SOURCE_CONFLICT, no source feeding a gate-required type is not OK, no
     horizon warning is active and CC >= 85 (green_blockers); a non-gate
     source (BoE/BoJ/ECB) not OK only lowers CC.
Calendar Confidence carries confidence wording, never a risk band:
HIGH CONFIDENCE >= 85 · ADEQUATE 70-84 · INSUFFICIENT < 70.
Tail Risk is a state chip from forecast_model_registry only, never a factor
(no CALIBRATED probability model exists).

Horizons (per /risk response, all evaluated with the knowledge at T):
selected_day, next_session, next_3/5/10_sessions (offsets 1..N), next 14
calendar days, and the IRON_CONDOR_V1 holding period (decision session
through the time-exit session = the last gate session before the candidate
expiry, 15:00 IST; candidate from the /upcoming expiry ladder,
feed/expiry_projection.build_upcoming_calendar).  Each reports the MAX daily
SER (never an average), the entry- and exit-session SER, the high-impact
(gate-required type) events inside, the clusters inside, the highest-risk
day, confirmed vs provisional/estimated counts, the held-to-exit exposure
(noisy-OR over the in-span clusters at undecayed weight B×s for a position
entered at the SELECTED session's 15:00 IST decision instant — events already
published before that instant excluded, so an overnight FOMC hitting the first
span session counts) and the data gaps.  The selected day's exposure holds
from D 15:00 through the NEXT session's 15:00 decision (one overnight).  The
holding period's daily SERs look ahead only to the exit session; the full
look-ahead max is the labelled secondary max_daily_ser_lookahead.  A span the gate session list cuts
short (gap `session_list_ends`) is state UNKNOWN: its max daily SER and its
exposure are lower bounds with no band, never LOW.
"""
from __future__ import annotations

import datetime as dt
import math
import re
from dataclasses import dataclass, field, replace
from typing import Callable, Optional, Sequence

from sqlalchemy.orm import Session

from . import confidence as CF
from . import dedup
from . import service
from . import store

UTC = dt.timezone.utc
LABEL = "PROVISIONAL"

# ── PROVISIONAL constants (methodology §2–§5, §8) ─────────────────────────────
HORIZON_SESSIONS = 10
HALF_LIFE_SESSIONS = 3.0
W_MAX = 0.99
UNTIMED_HAIRCUT = 0.95
EARNINGS_STEP = 0.05
EARNINGS_CAP = 0.45
FOMC_SEP_BONUS = 0.05
SV_ALPHA = 0.5
EXTREME_FLOOR = 80.0
SOURCE_MATCH_DAYS = 3                    # data-quality §4 conflict cluster: ±3 calendar days
TIME_CONFLICT_MINUTES = 30
# unmapped tail beyond the gate list's end: r missing offsets span at most
# ceil(r x 7/5) calendar days plus a cushion for exchange holidays
TAIL_HOLIDAY_CUSHION_DAYS = 4

BASE_IMPORTANCE: dict[str, float] = {
    "UNION_BUDGET": 0.95, "IN_ELECTION_RESULT": 0.95, "RBI_MPC": 0.85, "US_FOMC": 0.80,
    "US_CPI": 0.55, "US_NFP": 0.45, "STATE_ELECTION_RESULT": 0.35, "IN_CPI": 0.35,
    "NIFTY_EARNINGS_HEAVY": 0.30, "BOJ_MPM": 0.30, "GST_COUNCIL": 0.30, "OPEC_MINISTERIAL": 0.25,
    "US_GDP": 0.25, "US_PCE": 0.25, "ECB_GC": 0.20, "IN_GDP": 0.20, "INDEX_RECONSTITUTION": 0.15,
    "NIFTY_EARNINGS_OTHER": 0.10, "BOE_MPC": 0.10, "IN_WPI": 0.08, "IN_IIP": 0.08,
    # related-family members named in §5 rule 2 (decision variants carry the
    # decision's weight; the minutes weigh 0.05 per §5)
    "US_FOMC_DECISION": 0.80, "RBI_MPC_DECISION": 0.85, "RBI_MPC_MINUTES": 0.05,
}
TYPE_ALIASES = {"US_FOMC_DECISION": "US_FOMC", "RBI_MPC_DECISION": "RBI_MPC"}

STATUS_FACTOR: dict[str, float] = {"CONFIRMED": 1.00, "REVISED": 1.00, "PROVISIONAL": 0.85,
                                   "ESTIMATED": 0.70, "TBA": 0.60, "CANCELLED": 0.0, "COMPLETED": 0.0}
CONFIRMED_GRADE = ("CONFIRMED", "REVISED")
PROVISIONAL_GRADE = ("PROVISIONAL", "ESTIMATED", "TBA")

BANDS: tuple[tuple[float, str], ...] = ((80.0, "EXTREME"), (60.0, "HIGH"), (40.0, "ELEVATED"),
                                        (20.0, "MODERATE"), (0.0, "LOW"))
DISPLAY_STATES = ("OK", "UNKNOWN", "RESEARCH_ONLY", "UNAVAILABLE", "RISK_ASSESSMENT_INCOMPLETE")
BAND_NOTE = ("Bands are display classifications only, never trading permissions: gate 13 (event_risk) "
             "is the sole trade arbiter.")
TR_REJECTED_DISPLAY = "Research-only — evaluated and rejected"

_SEP_RE = re.compile(r"\bSEP\b")


# ── bands ─────────────────────────────────────────────────────────────────────

def band_of(score: Optional[float]) -> Optional[str]:
    """Display band of a 0–100 value (on the displayed, 0.1-rounded value).
    None in → None out: a missing value never has a band, never LOW."""
    if score is None or (isinstance(score, float) and math.isnan(score)):
        return None
    x = round(float(score), 1)
    for lo, name in BANDS:
        if x >= lo:
            return name
    return None


def band_table() -> list[dict]:
    return [{"band": "LOW", "from": 0, "to": 19}, {"band": "MODERATE", "from": 20, "to": 39},
            {"band": "ELEVATED", "from": 40, "to": 59}, {"band": "HIGH", "from": 60, "to": 79},
            {"band": "EXTREME", "from": 80, "to": 100}]


# ── per-event weight ──────────────────────────────────────────────────────────

def decay(k: int, horizon: int = HORIZON_SESSIONS) -> float:
    """d(k), methodology §3 (half-life 3 sessions, zero beyond H)."""
    if k < 0 or k > horizon:
        return 0.0
    if k <= 1:
        return 1.0
    return 2.0 ** (-(k - 1) / HALF_LIFE_SESSIONS)


def status_factor(status: str) -> Optional[float]:
    return STATUS_FACTOR.get(status)


def base_importance(event_type: str, *, sep: bool = False) -> Optional[float]:
    b = BASE_IMPORTANCE.get(event_type)
    if b is None:
        return None
    if sep and TYPE_ALIASES.get(event_type, event_type) == "US_FOMC":
        b += FOMC_SEP_BONUS
    return b


@dataclass
class ScoredEvent:
    """One real-world event as scoring sees it (after the v1/v2 merge)."""
    event_type: str
    title: str
    event_date: dt.date
    impact_session: Optional[dt.date]
    instant: Optional[dt.datetime]             # tz-aware; None = untimed
    status: str
    known_at: Optional[dt.datetime] = None
    sources: tuple[str, ...] = ()
    event_uid: Optional[str] = None
    source_id: Optional[str] = None
    source_url: str = ""
    sep: bool = False
    gate_required: bool = False
    last_checked: Optional[dt.datetime] = None
    meeting_start: Optional[str] = None
    meeting_end: Optional[str] = None
    flags: list = field(default_factory=list)
    conflict: Optional[dict] = None

    @property
    def cluster_key(self) -> Optional[str]:
        if self.impact_session is None:
            return None
        return dedup.cluster_key(TYPE_ALIASES.get(self.event_type, self.event_type), self.impact_session)

    def ident(self) -> dict:
        return {"event_type": self.event_type, "title": self.title, "event_date": self.event_date.isoformat(),
                "impact_session": self.impact_session.isoformat() if self.impact_session else None,
                "instant_utc": self.instant.astimezone(UTC).isoformat(timespec="seconds") if self.instant else None,
                "timed": self.instant is not None, "status": self.status,
                "status_grade": ("confirmed" if self.status in CONFIRMED_GRADE else
                                 "provisional_or_estimated" if self.status in PROVISIONAL_GRADE else "inactive"),
                "gate_required": self.gate_required, "sources": list(self.sources),
                "event_uid": self.event_uid, "source_url": self.source_url,
                "known_at": self.known_at.astimezone(UTC).isoformat(timespec="seconds") if self.known_at else None,
                "meeting_start": self.meeting_start, "meeting_end": self.meeting_end,
                "flags": list(self.flags), "conflict": self.conflict}


def event_weight(ev: ScoredEvent, k: int, horizon: int = HORIZON_SESSIONS) -> dict:
    """w = B × d(k) × s(status) [× 0.95 untimed], clipped — with the why."""
    B = base_importance(ev.event_type, sep=ev.sep)
    s = status_factor(ev.status)
    d = decay(k, horizon)
    u = 1.0 if ev.instant is not None else UNTIMED_HAIRCUT
    out = {"offset": k, "base_importance": B, "sep_bonus": bool(ev.sep and B is not None and
                                                                TYPE_ALIASES.get(ev.event_type, ev.event_type) == "US_FOMC"),
           "decay": round(d, 6), "status": ev.status, "status_factor": s,
           "untimed_haircut": None if ev.instant is not None else UNTIMED_HAIRCUT}
    if B is None:
        out.update(w=None, state="UNKNOWN",
                   why=f"no base importance for event type {ev.event_type!r} (methodology §2 table): "
                       "the event cannot be weighted — UNKNOWN, never 0")
        return out
    if s is None:
        out.update(w=None, state="UNKNOWN", why=f"unknown lifecycle status {ev.status!r}")
        return out
    raw = B * d * s * u
    w = max(0.0, min(W_MAX, raw))
    parts = [f"B({ev.event_type})={B:.2f}" + (" incl. +0.05 SEP" if out["sep_bonus"] else ""),
             f"d({k})={d:.3f}", f"s({ev.status})={s:.2f}"]
    if ev.instant is None:
        parts.append(f"untimed x{UNTIMED_HAIRCUT}")
    why = " x ".join(parts) + f" = {w:.4f}"
    if k > horizon:
        why += f" (offset {k} beyond the H={horizon} horizon: listed, scores 0)"
    out.update(w=w, state="OK", why=why)
    return out


# ── clusters + noisy-OR ───────────────────────────────────────────────────────

def cluster_weight(key: str, members: Sequence[dict]) -> dict:
    """w_c = max(w) (rule 1/2/4) or the earnings stacking exception (rule 3)."""
    ws = [m["w"] for m in members if m["w"] is not None]
    if not ws:
        return {"w": None, "rule": "no weighted member"}
    mx = max(ws)
    if key.startswith(dedup.EARNINGS_GROUP + ":"):
        n_heavy = sum(1 for m in members if m["event_type"] == "NIFTY_EARNINGS_HEAVY" and m["w"])
        if n_heavy >= 1:
            stacked = max(mx, min(mx + EARNINGS_STEP * (n_heavy - 1), EARNINGS_CAP))
            return {"w": max(0.0, min(W_MAX, stacked)),
                    "rule": f"earnings exception (§5 rule 3): max(w) {mx:.4f} + 0.05 x ({n_heavy} heavy - 1), "
                            f"capped at {EARNINGS_CAP}"}
    rule = "max of members (no double counting, §5)" if len(members) > 1 else "single member"
    return {"w": max(0.0, min(W_MAX, mx)), "rule": rule}


def noisy_or(weights: Sequence[float]) -> float:
    """100 × (1 − ∏(1 − w)) — exactly 0 for no weights."""
    p = 1.0
    for w in weights:
        p *= (1.0 - w)
    return 100.0 * (1.0 - p)


def score_session(events: Sequence[ScoredEvent], session: dt.date, sessions: Sequence[dt.date], *,
                  horizon: int = HORIZON_SESSIONS, coverage_gaps: Optional[Sequence[dict]] = None) -> dict:
    """SER as of decision session `session`, offsets on the gate list `sessions`.

    The look-ahead (previous session through D+H) must be fully known for an
    OK state: a gate session list that ends before offset H, or
    `coverage_gaps` (_span_gaps over that look-ahead: days where a
    gate-required type is uncovered at T, so events may be missing) make the
    state UNKNOWN with the mapped value as score_lower_bound — never LOW."""
    ss = sorted(set(sessions))
    base = {"session": session.isoformat(), "label": LABEL, "horizon_sessions": horizon}
    if session not in ss:
        return {**base, "score": None, "score_lower_bound": None, "band": None, "band_floor": None,
                "state": "UNKNOWN", "events": [], "clusters": [], "beyond_horizon": [],
                "reasons": [f"session {session} is not in the gate's session list: offsets cannot be computed"]}
    idx = {s: n for n, s in enumerate(ss)}
    i = idx[session]
    contrib, beyond, reasons = [], [], []
    for ev in events:
        if ev.impact_session is None or ev.impact_session < session or ev.impact_session not in idx:
            continue
        k = idx[ev.impact_session] - i
        wt = event_weight(ev, k, horizon)
        row = {**ev.ident(), **wt, "cluster_key": ev.cluster_key}
        if row["w"] is not None:
            row["w"] = round(row["w"], 6)
        if k > horizon:
            beyond.append(row)
            continue
        if ev.impact_session == session and ev.instant is not None and ev.instant <= service.decision_ts(session):
            row["flags"] = row["flags"] + ["published_before_decision_instant (offset 0, counted as the gate does)"]
        contrib.append(row)
    unknown = [r for r in contrib if r["state"] != "OK"]
    for r in unknown:
        reasons.append(f"{r['event_type']} {r['event_date']}: {r['why']}")
    # the session list ends before offset H: visible events just beyond it cannot be mapped
    tail = []
    truncated = i + horizon >= len(ss)
    if truncated:
        last = ss[-1]
        remaining = horizon - (len(ss) - 1 - i)            # offsets the list cannot reach
        tail_days = math.ceil(remaining * 7 / 5) + TAIL_HOLIDAY_CUSHION_DAYS
        # dated from the day before the list end (a timed event after the last
        # close maps beyond it) up to the longest 10-session calendar span
        tail = [ev for ev in events if ev.impact_session is None
                and last - dt.timedelta(days=1) <= ev.event_date <= last + dt.timedelta(days=tail_days)
                and status_factor(ev.status) not in (None, 0.0)]
        if tail:
            reasons.append(f"the gate session list ends at {last} (offset {len(ss) - 1 - i} < H={horizon}); "
                           f"{len(tail)} visible event(s) after it cannot be session-mapped: "
                           + ", ".join(f"{e.event_type} {e.event_date}" for e in tail))
        reasons.append(f"the look-ahead is cut short: the gate session list ends at {last} (offset "
                       f"{len(ss) - 1 - i} < H={horizon}); sessions after it are not known — UNKNOWN, never LOW")
    gaps = list(coverage_gaps or [])
    if gaps:
        reasons.append("gate-required type(s) uncovered inside the look-ahead (events may be missing): "
                       + "; ".join(f"{g['event_type']} {g['from']}..{g['to']}" for g in gaps))
    groups: dict[str, list] = {}
    for r in contrib:
        groups.setdefault(r["cluster_key"], []).append(r)
    clusters = []
    for key, members in sorted(groups.items(), key=lambda kv: kv[0]):
        cw = cluster_weight(key, members)
        clusters.append({"cluster_key": key, "w": None if cw["w"] is None else round(cw["w"], 6),
                         "rule": cw["rule"],
                         "impact_session": members[0]["impact_session"], "offset": members[0]["offset"],
                         "members": [{"event_type": m["event_type"], "title": m["title"], "w": m["w"],
                                      "event_uid": m["event_uid"], "sources": m["sources"]} for m in members]})
    raw = noisy_or([c["w"] for c in clusters if c["w"] is not None])
    contrib.sort(key=lambda r: (-(r["w"] or 0.0), r["impact_session"], r["event_type"]))
    out = {**base, "events": contrib, "clusters": clusters, "beyond_horizon": beyond,
           "unmapped_tail": [e.ident() for e in tail], "reasons": reasons,
           "lookahead_truncated": truncated, "coverage_gaps": gaps,
           "formula": "SER = 100 x (1 - prod_c (1 - w_c)); w_c = max member w (earnings exception)"}
    if unknown or tail or truncated or gaps:
        out.update(state="UNKNOWN", score=None, score_raw=None, score_lower_bound=round(raw, 1),
                   band=None, band_floor=band_of(raw))
    else:
        out.update(state="OK", score=round(raw, 1), score_raw=raw, score_lower_bound=None,
                   band=band_of(raw), band_floor=None)
        if not clusters:
            out["reasons"] = ["no visible scheduled event within offsets 0..H on the gate session list: "
                              "SER 0 — a claim of verified absence only together with Calendar Confidence"]
    return out


# ── event collection (v2 PIT ∪ gate v1, merged) ───────────────────────────────

def _aware(ts: Optional[str]) -> Optional[dt.datetime]:
    if not ts:
        return None
    t = dt.datetime.fromisoformat(ts)
    return t if t.tzinfo is not None else t.replace(tzinfo=UTC)


def _session(event_date: dt.date, instant: Optional[dt.datetime], sessions, ev_type: str,
             url: str = "", title: str = "") -> Optional[dt.date]:
    s = service.impact_session(event_date.isoformat(),
                               instant.astimezone(UTC).isoformat() if instant else None,
                               sessions=sessions, event_type=ev_type, source_url=url, title=title)
    return dt.date.fromisoformat(s) if s else None


def _v2_events(inputs: "Inputs", T: dt.datetime, sessions, lo: dt.date, hi: dt.date,
               required: Sequence[str]) -> list[ScoredEvent]:
    revs = inputs.as_of(T)
    unchanged, _success = inputs.fetch_instants(T)
    out = []
    for uid, r in revs.items():
        d = dt.date.fromisoformat(r.event_date)
        if d < lo or d > hi:
            continue
        inst = _aware(r.decision_ts_utc or r.event_ts_utc)     # only the decision instant maps
        lc = _aware(r.recorded_at)
        u = unchanged.get(r.source_id)
        if u is not None and (lc is None or u > lc):
            lc = u
        flags = []
        if r.status == "TBA":
            flags.append("TBA: date is a window placeholder/midpoint (methodology §3)")
        if r.meeting_start:
            flags.append(f"multi-day meeting {r.meeting_start}..{r.meeting_end}: only the decision scores")
        t = r.event_type
        out.append(ScoredEvent(
            event_type=t, title=r.title, event_date=d,
            impact_session=_session(d, inst, sessions, t, r.source_url, r.title), instant=inst,
            status=r.status, known_at=_aware(r.known_at), sources=(f"event_v2:{r.source_id}",),
            event_uid=uid, source_id=r.source_id, source_url=r.source_url,
            sep=bool(t == "US_FOMC_SEP" or _SEP_RE.search(r.title or "")),
            gate_required=TYPE_ALIASES.get(t, t) in required, last_checked=lc,
            meeting_start=r.meeting_start, meeting_end=r.meeting_end, flags=flags))
    return out


def _v1_events(cal, T: dt.datetime, sessions, lo: dt.date, hi: dt.date) -> list[ScoredEvent]:
    out = []
    for e in cal.known_events(T):
        if e.event_type not in cal.required or e.event_date < lo or e.event_date > hi:
            continue
        out.append(ScoredEvent(
            event_type=e.event_type, title=e.title, event_date=e.event_date,
            impact_session=_session(e.event_date, e.event_ts, sessions, e.event_type, e.source_url, e.title),
            instant=e.event_ts, status="CONFIRMED", known_at=e.known_at,
            sources=("event_calendar_v1 (gate)",), source_url=e.source_url, gate_required=True,
            flags=["gate record (cited schedule document, known_at <= T): scored CONFIRMED"]))
    return out


# per-company / per-state types: several distinct real-world events of one type
# can fall inside a few days of each other — never grouped (§5 rule 3 stacks earnings)
_NO_GROUP_PREFIXES = ("NIFTY_EARNINGS_",)


def merge_sources(v1: Sequence[ScoredEvent], v2: Sequence[ScoredEvent]) -> list[ScoredEvent]:
    """The documented v1/v2 precedence: one scored event per real-world event.

    BEFORE any session mapping is used for clustering, ALL rows (gate v1 and
    event_v2) of one type or alias whose event dates lie within the ±3-day
    conflict window of the group's earliest date (data-quality §4; methodology
    §5 rule 1: same real-world event ⇒ one cluster, keyed by event, not by
    impact session) form ONE event.  It is scored once, at the EARLIEST impact
    session of its rows; rows that disagree (date, time > 30 min, cancelled vs
    scheduled, or a different impact session) make it a SOURCE CONFLICT with
    its status downgraded to PROVISIONAL.  Only then do the §5 rule-2/3 family
    cluster keys apply (ScoredEvent.cluster_key)."""
    gate_ids = {id(e) for e in v1}
    by_type: dict[str, list[ScoredEvent]] = {}
    for e in [*v1, *v2]:
        by_type.setdefault(TYPE_ALIASES.get(e.event_type, e.event_type), []).append(e)
    out: list[ScoredEvent] = []
    for t, evs in by_type.items():
        if t.startswith(_NO_GROUP_PREFIXES):
            out.extend(evs)
            continue
        evs = sorted(evs, key=lambda e: (e.event_date, 0 if id(e) in gate_ids else 1, e.event_uid or ""))
        group: list[ScoredEvent] = []
        for e in evs:
            if group and (e.event_date - group[0].event_date).days > SOURCE_MATCH_DAYS:
                out.append(_merge_group(group, gate_ids))
                group = []
            group.append(e)
        if group:
            out.append(_merge_group(group, gate_ids))
    out.sort(key=lambda e: (e.event_date, e.event_type, e.event_uid or ""))
    return out


def _merge_group(group: Sequence[ScoredEvent], gate_ids: set) -> ScoredEvent:
    if len(group) == 1:
        return group[0]
    gates = [e for e in group if id(e) in gate_ids]
    v2s = [e for e in group if id(e) not in gate_ids]
    src = lambda e: "gate" if id(e) in gate_ids else "event_v2"          # noqa: E731
    sessions_ = [e.impact_session for e in group if e.impact_session is not None]
    chosen = min(sessions_) if sessions_ else None
    at = [e for e in group if e.impact_session == chosen] if chosen is not None else list(group)
    timed = [e for e in at if e.instant is not None]                    # gate rows sort first
    inst = timed[0].instant if timed else None
    date_ = (timed[0] if timed else at[0]).event_date
    kinds = []
    if len({e.event_date for e in group}) > 1:
        kinds.append("date: " + " vs ".join(f"{src(e)} {e.event_date}" for e in group))
    by_date: dict[dt.date, list] = {}
    for e in group:
        if e.instant is not None:
            by_date.setdefault(e.event_date, []).append(e)
    for d_, rows in sorted(by_date.items()):
        ts = [e.instant for e in rows]
        if (max(ts) - min(ts)).total_seconds() > TIME_CONFLICT_MINUTES * 60:
            kinds.append("time: " + " vs ".join(f"{src(e)} {e.instant.astimezone(UTC):%Y-%m-%d %H:%M} UTC"
                                                for e in rows))
    if any(e.status == "CANCELLED" for e in v2s) and any(e.status != "CANCELLED" or id(e) in gate_ids
                                                          for e in group):
        kinds.append("cancel_vs_scheduled: event_v2 CANCELLED while "
                     + ("the gate still lists it" if gates else "another source still lists it"))
    if len(set(sessions_)) > 1 and not any(k.startswith(("date:", "time:")) for k in kinds):
        kinds.append("impact_session: " + " vs ".join(
            f"{src(e)} {'timed' if e.instant is not None else 'untimed'} -> {e.impact_session}" for e in group))
    v2_at = [e for e in at if id(e) not in gate_ids]
    primary = (sorted(v2_at, key=lambda e: e.instant is None) or v2s or gates)[0]
    status = primary.status if v2s else "CONFIRMED"
    conflict = None
    flags = list(dict.fromkeys(f for e in v2s for f in e.flags)) if v2s else list(gates[0].flags)
    flags.append("merged: gate record (v1) + event_v2 — scored once" if gates and v2s else
                 f"merged: {len(group)} rows of one real-world event — scored once")
    if kinds:
        if status in CONFIRMED_GRADE or status == "CANCELLED":
            status = "PROVISIONAL"
        g, b = (gates[0] if gates else None), (primary if v2s else None)
        conflict = {"kinds": kinds, "scored_at_session": chosen.isoformat() if chosen else None,
                    "gate": None if g is None else {
                        "event_date": g.event_date.isoformat(),
                        "impact_session": g.impact_session.isoformat() if g.impact_session else None},
                    "event_v2": None if b is None else {
                        "event_uid": b.event_uid, "event_date": b.event_date.isoformat(), "status": b.status,
                        "impact_session": b.impact_session.isoformat() if b.impact_session else None},
                    "members": [{"source": src(e), "event_uid": e.event_uid, "event_date": e.event_date.isoformat(),
                                 "timed": e.instant is not None, "status": e.status,
                                 "impact_session": e.impact_session.isoformat() if e.impact_session else None}
                                for e in group],
                    "resolution": "scored once at the EARLIEST impact session; status downgraded to "
                                  "PROVISIONAL while the sources disagree (data-quality §4)"}
        flags.append("SOURCE_CONFLICT: " + "; ".join(kinds))
    lcs = [e.last_checked for e in group if e.last_checked is not None]
    return replace(primary, event_type=(gates[0] if gates else primary).event_type,
                   title=primary.title or next((e.title for e in group if e.title), ""),
                   event_date=date_, impact_session=chosen, instant=inst, status=status,
                   known_at=next((e.known_at for e in [*gates, *v2s] if e.known_at is not None), None),
                   sources=tuple(x for e in [*gates, *v2s] for x in e.sources),
                   source_url=next((e.source_url for e in [*gates, *v2s] if e.source_url), ""),
                   sep=any(e.sep for e in group), gate_required=any(e.gate_required for e in group),
                   last_checked=max(lcs) if lcs else None, flags=flags, conflict=conflict)


class Inputs:
    """The reads one request shares (MEDIUM-3): the gate session list, the gate
    calendar, the event_v2 revision table, the fetch log, the feed-health
    inputs and the listed-expiry tick — each read ONCE, then evaluated per
    decision instant T (revisions filtered recorded_at <= T, fetch rows
    fetched_at <= T).  /risk builds one per call; /risk/range one per range,
    so every day is scored by the very same code from the very same rows."""

    def __init__(self, db: Session, *, through: Optional[dt.date] = None):
        self.db = db
        self._ss: Optional[list] = None
        self._ss_through: Optional[dt.date] = None
        self._cal = None
        self._revs = None
        self._backfilled = None
        self._fetch_rows = None
        self._health = None
        self._tick_expiries: dict = {}
        if through is not None:
            self.sessions(through)

    def sessions(self, through: dt.date) -> list:
        """= service.gate_session_list(db, through), cut from one longer read:
        the gate list is sorted(base ∪ calendar days lo..through), so the list
        through an earlier day is the longer one filtered to <= that day (plus
        any base day after it)."""
        if self._ss is not None and through <= self._ss_through:
            if through == self._ss_through:
                return list(self._ss)
            bh, live = service._gate_base_sessions(self.db, "NIFTY")
            base = set(bh) | set(live)
            if base:                                       # empty base: lo = through, not filterable
                return [d for d in self._ss if d <= through or d in base]
        ss = service.gate_session_list(self.db, through)
        if self._ss is None or through > self._ss_through:
            self._ss, self._ss_through = list(ss), through
        return list(ss)

    def calendar(self) -> tuple:
        if self._cal is None:
            self._cal = service.gate_calendar(self.db)
        return self._cal

    def as_of(self, T: dt.datetime) -> dict:
        """= store.as_of(db, T) from one ordered read of event_revision_v2."""
        from sqlalchemy import select
        from .models import EventRevisionV2, EventV2
        if self._revs is None:
            self._revs = list(self.db.execute(select(EventRevisionV2).order_by(
                EventRevisionV2.event_uid, EventRevisionV2.revision_seq)).scalars())

        def backfilled():
            if self._backfilled is None:
                self._backfilled = {h.event_uid for h in self.db.execute(
                    select(EventV2).where(EventV2.backfilled.is_(True))).scalars()}
            return self._backfilled
        return store.as_of_from(self._revs, backfilled, T)

    def fetch_instants(self, T: dt.datetime) -> tuple[dict, dict]:
        """= confidence.live_fetch_instants(db, T) from one fetch-log read."""
        if self._fetch_rows is None:
            self._fetch_rows = [(r.source_id, r.fetched_at, r.outcome, r.url) for r in self.health_inputs().logs]
        return CF.live_fetch_instants_from(self._fetch_rows, T)

    def health_inputs(self):
        if self._health is None:
            self._health = service.HealthInputs(self.db, cal=self.calendar()[0])
        return self._health

    def feed_health(self, T: dt.datetime) -> dict:
        """service.feed_health at T over fetch-log rows fetched_at <= T (LOW-1)."""
        return service.feed_health(self.db, now=T, pit=True, inputs=self.health_inputs())

    def sv_fn(self, last_day: dt.date) -> Callable:
        """A surprise_vulnerability_component `sv_fn` for decision dates up to
        `last_day` (+10 days of roll): the feature/VIX series and the RV
        context read once — each date gets exactly the rows its own
        load_feature_series / load_vix_series / load_vol_history call would
        return (rows dated D-600d .. D-1, VIX before D, the last
        VOL_HISTORY_ROWS vol_feature_history rows before D); later dates fall
        back to the per-date read."""
        import bisect
        from . import fragility as FG
        before_max = last_day + dt.timedelta(days=11)
        state: dict = {}

        def fn(db: Session, D: dt.date) -> dict:
            if D >= before_max:
                return FG.surprise_vulnerability(db, D)
            if not state:
                lo = min(D, last_day)
                state["series"] = FG.load_feature_series(
                    db, before_max, lookback_days=(before_max - lo).days + FG.FEATURE_LOOKBACK_DAYS)
                state["vix"] = FG.load_vix_series(db, before_max)
                # >= VOL_HISTORY_ROWS rows before every D in [lo, before_max)
                state["vol"] = FG.load_vol_history(db, before_max,
                                                   limit=FG.VOL_HISTORY_ROWS + (before_max - lo).days)
                try:
                    state["rv"] = FG._default_rv_ctx(db)
                except Exception:                          # each date then retries (and reports) itself
                    state["rv"] = None
                state["lo"] = lo
            if D < state["lo"]:
                return FG.surprise_vulnerability(db, D, rv_context=state["rv"])
            cut = (D - dt.timedelta(days=FG.FEATURE_LOOKBACK_DAYS)).isoformat()
            before = D.isoformat()
            series = [r for r in state["series"] if cut <= r["date"] < before]
            vd, vc = state["vix"]
            k = bisect.bisect_left(vd, before)
            vol = [r for r in state["vol"] if r["date"] < before][-FG.VOL_HISTORY_ROWS:]
            return FG.surprise_vulnerability(db, D, rv_context=state["rv"], feature_series=series,
                                             vix_series=(vd[:k], vc[:k]), vol_history=vol)
        return fn

    def listed_expiries(self, symbol: str, D: dt.date) -> list:
        """= listed_future_expiries(db, symbol, D): the latest tick's expiries
        (read once) after D."""
        from backend.feed.expiry_projection import listed_future_expiries
        if symbol not in self._tick_expiries:
            self._tick_expiries[symbol] = listed_future_expiries(self.db, symbol, dt.date.min)
        return [d for d in self._tick_expiries[symbol] if d > D]


@dataclass
class Context:
    """Everything one /risk evaluation needs, computed once."""
    decision_date: dt.date
    decision_session: dt.date
    T: dt.datetime
    sessions: list
    cal: object
    cal_source: str
    events: list
    coverage: dict
    uncited_gate_rows: list
    inputs: Optional[Inputs] = None
    covered_memo: dict = field(default_factory=dict)


def build_context(db: Session, on_date: Optional[dt.date] = None, *, now: Optional[dt.datetime] = None,
                  inputs: Optional[Inputs] = None) -> Context:
    inputs = inputs if inputs is not None else Inputs(db)
    cal, cal_source = inputs.calendar()
    cov = service.coverage(db, on_date=on_date, now=now, sessions_fn=inputs.sessions, cal_pair=(cal, cal_source),
                           per_type=False)
    D = dt.date.fromisoformat(cov["decision_session"])
    T = service.decision_ts(D)
    ss = inputs.sessions(D + dt.timedelta(days=service.GATE_SESSION_HORIZON_DAYS))
    lo, hi = D - dt.timedelta(days=7), D + dt.timedelta(days=service.GATE_SESSION_HORIZON_DAYS)
    v1 = _v1_events(cal, T, ss, lo, hi)
    v2 = _v2_events(inputs, T, ss, lo, hi, cal.required)
    events = merge_sources(v1, v2)
    uncited = [e for e in cal.events if e.known_at is None and e.withdrawn_at is None
               and e.event_type in cal.required and lo <= e.event_date <= hi]
    return Context(dt.date.fromisoformat(cov["decision_date"]), D, T, ss, cal, cal_source, events, cov, uncited,
                   inputs)


def _covered(ctx: Context, event_type: str, day: dt.date) -> bool:
    """ctx.cal.covered(type, day, T), memoised per context (T is fixed)."""
    k = (event_type, day)
    hit = ctx.covered_memo.get(k)
    if hit is None:
        hit = ctx.covered_memo[k] = ctx.cal.covered(event_type, day, ctx.T)
    return hit


def daily_ser(ctx: Context, session: dt.date, *, horizon: int = HORIZON_SESSIONS) -> dict:
    """score_session for `session` with its look-ahead coverage gaps: the
    previous session through D+horizon, checked with _span_gaps (HIGH-3)."""
    ss = sorted(set(ctx.sessions))
    gaps = None
    if session in ss:
        i = ss.index(session)
        gaps = _span_gaps(ctx, ss[i:i + horizon + 1])
    return score_session(ctx.events, session, ctx.sessions, horizon=horizon, coverage_gaps=gaps)


# ── Tail Risk: registry state only (methodology §7) ───────────────────────────

def tail_risk(db: Session, decision_date: dt.date) -> dict:
    """Registry statuses only — never a number presented as a forecast."""
    from backend.forecast import registry as FR
    from backend.rules.registry import load_model_config
    try:
        fc = load_model_config()["forecasters"]
    except Exception as exc:                               # pragma: no cover - config is shipped
        return {"state": "UNAVAILABLE", "display": "Unavailable", "value": None, "models": [],
                "reasons": [f"model config unreadable: {exc}"]}
    models = []
    for key in ("STRESS", "TOUCH", "EV"):
        mid, ver = fc[key]["model_id"], int(fc[key]["version"])
        try:
            rows = (db.query(FR.ForecastModelRow).filter(FR.ForecastModelRow.model_id == mid,
                                                         FR.ForecastModelRow.version == ver)
                    .order_by(FR.ForecastModelRow.id.desc()).all())
        except Exception:
            db.rollback()
            rows = []
        latest_per_cfg: dict[str, object] = {}
        for r in rows:
            latest_per_cfg.setdefault(r.config_hash, r)
        sts = sorted({r.status for r in latest_per_cfg.values()})
        if not rows:
            state, disp = "UNAVAILABLE", "Unavailable — no registry row"
        elif sts == ["REJECTED"]:
            state, disp = "RESEARCH_ONLY", TR_REJECTED_DISPLAY
        elif "CALIBRATED" in sts:
            state, disp = "RESEARCH_ONLY", ("a CALIBRATED row exists but no pre-registered TR factor is wired "
                                            "(Stage 6): not displayed as a forecast")
        else:
            state, disp = "RESEARCH_ONLY", f"Research-only — registry status {', '.join(sts)}: not authorised"
        models.append({"model_id": mid, "version": ver, "state": state, "display": disp, "value": None,
                       "registry_rows": [{"id": r.id, "config_hash": r.config_hash[:12], "status": r.status,
                                          "trained_until": r.trained_until,
                                          "criteria_failed": FR._criteria_failed(r)}
                                         for r in latest_per_cfg.values()]})
    rv = []
    min_oos = int(fc["IV_PREMIUM"]["min_oos_obs_before_decision"])
    for key in ("RV_HAR", "RV_EWMA"):
        if key not in fc:
            continue
        mid, ver = fc[key]["model_id"], int(fc[key]["version"])
        try:
            row = FR.latest(db, mid, ver)
        except Exception:
            db.rollback()
            row = None
        a = FR.authorise_point_forecast(row, decision_date, min_oos)
        rv.append({"model_id": mid, "version": ver, "registry_status": row.status if row else None,
                   "authorised_for_display": a.authorised, "reason": a.reason,
                   "note": "status only — the RV number belongs to the forecast engine, not this tile"})
    all_rej = models and all(m["state"] == "RESEARCH_ONLY" and m["display"] == TR_REJECTED_DISPLAY for m in models)
    any_unavail = any(m["state"] == "UNAVAILABLE" for m in models)
    state = "UNAVAILABLE" if any_unavail and not any(m["state"] == "RESEARCH_ONLY" for m in models) \
        else "RESEARCH_ONLY"
    return {"state": state, "value": None,
            "display": TR_REJECTED_DISPLAY if all_rej else
            ("Unavailable" if state == "UNAVAILABLE" else "Research-only — no authorised probability model"),
            "models": models, "rv_point_forecasts": rv, "is_composite_factor": False,
            "note": "Tail Risk is a state chip, never a composite factor: no CALIBRATED probability model "
                    "(forecast_model_registry is the only source)."}


# ── Surprise Vulnerability (consumed, not computed here) ──────────────────────

def _default_sv(db: Session, decision_date: dt.date) -> dict:
    from .fragility import surprise_vulnerability        # built in parallel (fragility.py)
    return surprise_vulnerability(db, decision_date)


def surprise_vulnerability_component(db: Session, decision_date: dt.date,
                                     sv_fn: Optional[Callable] = None) -> dict:
    """SV via fragility.surprise_vulnerability; any failure or missing module
    is UNKNOWN with the reason — never 0, never LOW."""
    try:
        sv = dict((sv_fn or _default_sv)(db, decision_date))
    except ImportError as exc:
        return {"score": None, "band": None, "state": "UNKNOWN", "label": LABEL, "components": [],
                "reasons": [f"Surprise Vulnerability module unavailable: {exc}"]}
    except Exception as exc:
        return {"score": None, "band": None, "state": "UNKNOWN", "label": LABEL, "components": [],
                "reasons": [f"Surprise Vulnerability failed: {type(exc).__name__}: {exc}"]}
    if not sv.get("reasons"):                              # fragility.py reports a single `reason`
        sv["reasons"] = [sv["reason"]] if sv.get("reason") else []
    score = sv.get("score")
    if sv.get("state") != "OK" or score is None:
        sv.update(state="UNKNOWN", score=None, band=None)
        sv.setdefault("reasons", []).append("SV state not OK or score missing: UNKNOWN")
        return {**sv, "label": LABEL}
    sv["band"] = band_of(score)                            # one band table for every indicator
    sv["label"] = LABEL
    return sv


# ── composite (methodology §8 override order, display-band amendment) ─────────

def _c_formula(ser: float, sv: float) -> float:
    return 100.0 * (1.0 - (1.0 - ser / 100.0) * (1.0 - SV_ALPHA * sv / 100.0))


def _fmt(v: float) -> str:
    return f"{round(float(v), 1):g}"


SHORT_LABEL = {"US_FOMC": "FOMC", "US_FOMC_DECISION": "FOMC", "RBI_MPC": "RBI MPC", "RBI_MPC_DECISION": "RBI MPC",
               "UNION_BUDGET": "Union Budget", "IN_ELECTION_RESULT": "Election result"}
# rule 1b(i) tail: the exit session and the session before it (PROVISIONAL operator decision, Stage 6 tests it)
HOLD_OVERRIDE_TAIL_SESSIONS = 2


def _hold_position(j: int, n: int) -> str:
    if j == 0:
        return "entry"
    if j == n - 1:
        return "exit"
    if j >= n - HOLD_OVERRIDE_TAIL_SESSIONS:
        return "pre_exit"
    return "mid"


_ROLE = {"entry": "entry session", "exit": "exit session", "pre_exit": "session before exit", "mid": "session"}


def extreme_grade_events(span: Sequence[dt.date], daily: dict) -> list[dict]:
    """Rule 1b: the holding period's EXTREME-grade sessions — a session whose
    OWN offset-0 events (the noisy-OR of the clusters whose impact_session is
    that session; never the look-ahead daily SER, which carries decayed weight
    from LATER events) reach >= 80.  Each is credited to its actual top
    contributor (the heaviest own event).  On the entry session an event
    published at or before the 15:00 IST entry instant is skipped, exactly as
    _exposure does.  Sorted most severe first (value, then own contribution,
    then the earliest session)."""
    out = []
    n = len(span)
    T_entry = service.decision_ts(span[0]) if span else None
    for j, s in enumerate(span):
        r = daily.get(s) or {}
        own_ev, groups = [], {}
        for i, e in enumerate(r.get("events") or []):
            if e.get("impact_session") != s.isoformat():
                continue
            if j == 0 and e.get("instant_utc") and dt.datetime.fromisoformat(e["instant_utc"]) <= T_entry:
                continue                                   # published before the 15:00 IST entry instant
            own_ev.append(e)
            groups.setdefault(e.get("cluster_key") or f"_event{i}", []).append(e)
        cws = [cluster_weight(k, m)["w"] for k, m in groups.items()]
        ses_v = round(noisy_or([w for w in cws if w is not None]), 1)
        weighted = [e for e in own_ev if e.get("w") is not None and e["w"] > 0]
        if band_of(ses_v) != "EXTREME" or not weighted:
            continue
        e = max(weighted, key=lambda x: x["w"])            # the actual top contributor
        own = round(100.0 * float(e["w"]), 1)
        lb = any(w is None for w in cws)
        out.append({"event_type": e["event_type"], "title": e.get("title") or e["event_type"],
                    "event_date": e.get("event_date"), "impact_session": s.isoformat(),
                    "session_offset": j, "position": _hold_position(j, n),
                    "own_contribution": own, "session_ser": ses_v, "session_ser_is_lower_bound": lb,
                    "n_session_events": len(own_ev), "value": ses_v, "is_lower_bound": lb,
                    "basis": "own contribution" if own >= ses_v and not lb
                             else "noisy-OR of the session's own events"})
    out.sort(key=lambda g: (-g["value"], -g["own_contribution"], g["session_offset"]))
    return out


def _hold_meta(holding: dict) -> dict:
    meta = holding.get("holding_period") or {}
    return {"entry_session": meta.get("entry_session"), "exit_session": meta.get("exit_session"),
            "expiry": meta.get("expiry")}


def holding_extreme(holding: Optional[dict]) -> Optional[dict]:
    """Rule 1b(i), the FULL override (PROVISIONAL operator decision): an
    EXTREME-grade event on the ENTRY session or within the last two sessions up
    to and including the time-exit session — None otherwise.  An EXTREME
    elsewhere in the hold is the rule 1b(ii) marker (hold_extreme_marker)."""
    if not holding or not holding.get("sessions"):
        return None
    hit = [g for g in holding.get("extreme_grade_events") or [] if g["position"] != "mid"]
    if not hit:
        return None
    g = hit[0]
    what = f"{g['title']} on {_ROLE[g['position']]} {g['impact_session']}" + (
        f" (+ {len(hit) - 1} other EXTREME-grade event(s) there)" if len(hit) > 1 else "")
    return {"tier": "OVERRIDE", "source": g["basis"], "value": g["value"], "is_lower_bound": g["is_lower_bound"],
            "event": {"event_type": g["event_type"], "title": g["title"], "event_date": g["event_date"],
                      "impact_session": g["impact_session"], "session_offset": g["session_offset"],
                      "position": g["position"]},
            **_hold_meta(holding), "event_text": what,
            "text": f"{what} ({g['basis']} {'≥ ' if g['is_lower_bound'] else ''}{_fmt(g['value'])} EXTREME)"}


def hold_extreme_marker(holding: Optional[dict]) -> Optional[dict]:
    """Rule 1b(ii): the holding period contains an EXTREME-grade event, or its
    held-to-exit exposure / max daily SER is EXTREME (a lower bound >= 80
    included), but no rule 1b(i) override applies — the composite keeps its own
    band, is never green, and always renders this marker.  A mid-hold
    EXTREME-grade event keeps its marker even when rule 1b(i) also fires.
    None otherwise."""
    if not holding or not holding.get("sessions"):
        return None
    span = list(holding.get("sessions") or [])
    grade = [g for g in holding.get("extreme_grade_events") or [] if g["position"] == "mid"]
    if not grade and holding_extreme(holding):
        return None
    ex = holding.get("exposure_ser") or {}
    ex_v = ex.get("score") if ex.get("state") == "OK" else ex.get("score_lower_bound")
    m = holding.get("max_daily_ser") or {}
    if grade:
        g = grade[0]
        ev = {"event_type": g["event_type"], "title": g["title"], "event_date": g["event_date"],
              "impact_session": g["impact_session"]}
        src, v, lb = g["basis"], g["value"], g["is_lower_bound"]
    elif band_of(ex_v) == "EXTREME":
        ev, src, v, lb = ex.get("top_event"), "held-to-exit exposure", ex_v, ex.get("state") != "OK"
    elif band_of(m.get("value")) == "EXTREME":
        ev, src, v, lb = holding.get("highest_risk_event"), "max daily SER", m["value"], bool(m.get("is_lower_bound"))
    else:
        return None
    ev = ev or {}
    day = ev.get("impact_session")
    label = SHORT_LABEL.get(ev.get("event_type"), ev.get("event_type") or "holding period")
    date = ev.get("event_date") or day or holding.get("from")
    return {"tier": "MARKER", "event": label, "event_type": ev.get("event_type"), "title": ev.get("title"),
            "date": date, "impact_session": day, "session_offset": span.index(day) if day in span else None,
            "value": round(float(v), 1), "is_lower_bound": lb, "source": src,
            "n_extreme_grade_events": len(grade), **_hold_meta(holding),
            "mid_hold_events": [{"event_type": g["event_type"], "title": g["title"], "event_date": g["event_date"],
                                 "impact_session": g["impact_session"], "session_offset": g["session_offset"],
                                 "value": g["value"]} for g in grade],
            "text": f"HOLD EXTREME {label} {date}",
            "detail": f"{ev.get('title') or label} on session {day} ({src} {'≥ ' if lb else ''}{_fmt(v)} EXTREME) "
                      f"inside the hold {holding.get('from')}..{holding.get('to')}, not on the entry session or "
                      f"the last two sessions before exit: the band stays, never green (rule 1b(ii))"}


def _extreme_marker(ser: dict, sv: dict, hp_ext: Optional[dict], hold_mark: Optional[dict] = None) -> Optional[dict]:
    """LOW-2: the critical component an INCOMPLETE composite would otherwise hide."""
    ser_ok = ser.get("state") == "OK" and ser.get("score") is not None
    ser_v = ser.get("score") if ser_ok else ser.get("score_lower_bound")
    if band_of(ser_v) == "EXTREME":
        lb = not ser_ok
        return {"component": "SER", "value": round(float(ser_v), 1), "is_lower_bound": lb,
                "text": f"contains EXTREME SER {'≥ ' if lb else ''}{_fmt(ser_v)}"}
    sv_v = sv.get("score") if sv.get("state") == "OK" else None
    if band_of(sv_v) == "EXTREME":
        return {"component": "SV", "value": round(float(sv_v), 1), "is_lower_bound": False,
                "text": f"contains EXTREME SV {_fmt(sv_v)}"}
    if hp_ext:
        return {"component": "holding_period", "value": hp_ext["value"], "is_lower_bound": hp_ext["is_lower_bound"],
                "text": f"contains EXTREME holding period: {hp_ext['text']}"}
    if hold_mark:
        return {"component": "holding_period_marker", "value": hold_mark["value"],
                "is_lower_bound": hold_mark["is_lower_bound"], "text": f"contains {hold_mark['text']}"}
    return None


def _green_blockers(ser: dict, cc: dict) -> list[str]:
    """MEDIUM-1: why a LOW composite must not render green."""
    out = []
    for r in ser.get("events") or []:
        if not r.get("gate_required") or r.get("status") in ("CANCELLED", "COMPLETED"):
            continue
        if r.get("conflict") or any(str(f).startswith("SOURCE_CONFLICT") for f in r.get("flags") or []):
            out.append(f"{r['event_type']} {r.get('event_date')}: SOURCE_CONFLICT")
        elif r.get("status") not in CONFIRMED_GRADE:
            out.append(f"{r['event_type']} {r.get('event_date')}: status {r.get('status')} (not CONFIRMED-grade)")
    # feed health blocks green only via (a) a not-OK source feeding a gate-required
    # type, (b) an active horizon warning, (c) CC < 85; a non-gate source (BoE /
    # BoJ / ECB) not OK only lowers C_health (and so CC)
    h = (cc.get("components") or {}).get("C_health") or {}
    if h.get("state") == "UNKNOWN":
        out.append(f"feed health unknown ({h.get('why')}): gate-feeding sources unverified")
    for g in h.get("gate_feed_not_ok") or []:
        out.append(f"source {g['source_id']} {g['state']} feeds gate-required "
                   + (", ".join(g["event_types"]) if g["event_types"] else "type(s) unknown (fail-closed)"))
    if h.get("horizon_warnings"):
        out.append(f"{len(h['horizon_warnings'])} calendar horizon warning(s) active")
    if cc.get("score") is not None and cc["score"] < CF.GREEN_CC_MIN:
        out.append(f"Calendar Confidence {cc['score']:.1f} < {CF.GREEN_CC_MIN:g} (not HIGH CONFIDENCE)")
    return out


def composite(ser: dict, sv: dict, cc: dict, gate13: dict, tr: dict, *, profile_id: str,
              coverage: Optional[dict] = None, holding: Optional[dict] = None) -> dict:
    """Rules 1, 1b, 3, 4, 5 in order; the gate-13 verdict rides along verbatim
    (rule 2).  `holding` is the holding-period horizon summary (rule 1b)."""
    base = {"profile_id": profile_id, "label": LABEL, "gate_13": gate13, "tail_risk_chip": tr.get("state"),
            "tail_risk_display": tr.get("display"), "band_note": BAND_NOTE,
            "formula": "C = 100 x (1 - (1 - SER/100) x (1 - 0.5 x SV/100))"}
    hp_ext = holding_extreme(holding)
    hold_mark = hold_extreme_marker(holding)
    base["holding_period_extreme"] = hp_ext                # rule 1b(i): the full override
    base["hold_extreme"] = hold_mark                       # rule 1b(ii): the always-rendered marker
    tag = f" · {hold_mark['text']}" if hold_mark else ""
    mark_reason = [f"rule 1b(ii): {hold_mark['detail']}"] if hold_mark else []
    comps = cc.get("components", {})
    # rule 1
    if comps.get("C_cov", {}).get("value") != 1.0 or (cc.get("score") is None) or cc["score"] < CF.CC_MIN:
        missing = []
        cov = comps.get("C_cov", {})
        for t, span in (cov.get("uncovered") or {}).items():
            missing.append({"event_type": t, "days": span} if t != "_sessions" else {"sessions": span})
        why = []
        if cov.get("value") != 1.0:
            why.append(f"calendar coverage insufficient for {profile_id}: {cov.get('why')}"
                       + (f" — gate: {cov.get('gate_reason')}" if cov.get("gate_reason") else ""))
        if cc.get("score") is not None and cc["score"] < CF.CC_MIN:
            weak = [k for k, v in comps.items() if v.get("value", 0) < 1.0]
            why.append(f"Calendar Confidence {cc['score']:.1f} < {CF.CC_MIN:g} (weak: {', '.join(weak)})")
        # LOW-2: rule 1 still outranks everything, but never hides a critical component
        mark = _extreme_marker(ser, sv, hp_ext, hold_mark)
        if mark:
            why.append(f"rule 1 outranks EXTREME, but the assessment {mark['text']}")
        return {**base, "state": "RISK_ASSESSMENT_INCOMPLETE", "score": None, "band": None,
                "display": "RISK ASSESSMENT INCOMPLETE" + (f" · {mark['text']}" if mark else ""),
                "rule_fired": 1, "missing": missing, "extreme_component": mark,
                "reasons": why, "green_eligible": False}
    unknown = [n for n, c in (("SER", ser), ("SV", sv)) if c.get("state") != "OK" or c.get("score") is None]
    # rule 1b(i) (HIGH-1, narrowed by the operator, PROVISIONAL until Stage 6): a
    # low score never conceals an EXTREME-grade event on the entry session or in
    # the last two sessions up to the exit — full override; elsewhere in the hold
    # it is the rule 1b(ii) marker (band kept, never green)
    if hp_ext:
        known = unknown == []
        c = _c_formula(float(ser["score"]), float(sv["score"])) if known else None
        floor_val = None if known else _c_formula(
            float(ser.get("score") if "SER" not in unknown else (ser.get("score_lower_bound") or 0.0)),
            float(sv.get("score") if "SV" not in unknown else 0.0))
        return {**base, "state": "OK" if known else "UNKNOWN", "score": round(c, 1) if known else None,
                "score_lower_bound": None if known else round(floor_val, 1),
                "band": "EXTREME", "band_floor": None if known else "EXTREME",
                "display": f"EXTREME (holding period: {hp_ext['event_text']})"
                           + ("" if known else f" (component {', '.join(unknown)} unknown)") + tag,
                "rule_fired": "1b", "unknown_components": unknown,
                "extreme_components": [n for n, c in (("SER", ser), ("SV", sv)) if n not in unknown
                                       and band_of(c.get("score")) == "EXTREME"]
                                      + (["SER (lower bound)"] if "SER" in unknown
                                         and band_of(ser.get("score_lower_bound")) == "EXTREME" else [])
                                      + ["holding period"],
                "reasons": [f"rule 1b(i): EXTREME-grade event on the entry session or in the last two sessions "
                            f"up to the exit: {hp_ext['text']} — never hidden by the selected-day score"
                            + (f" (selected-day composite {c:.1f})" if known else "")] + mark_reason,
                "green_eligible": False}
    # rule 3
    if unknown:
        ser_lb = ser.get("score") if "SER" not in unknown else (ser.get("score_lower_bound") or 0.0)
        sv_lb = sv.get("score") if "SV" not in unknown else 0.0
        floor_val = _c_formula(float(ser_lb), float(sv_lb))
        known_extreme = [n for n, c in (("SER", ser), ("SV", sv)) if n not in unknown
                         and band_of(c.get("score")) == "EXTREME"]
        if band_of(ser_lb) == "EXTREME" and "SER" in unknown:
            known_extreme.append("SER (lower bound)")
        floor = "EXTREME" if known_extreme else band_of(floor_val)
        utag = ", ".join(unknown)
        display = (f"≥ {floor} (component {utag} unknown)" if floor != "LOW"
                   else f"UNKNOWN (component {utag} unknown)") + tag
        # display-band amendment of rule 4: a component in the EXTREME band makes the
        # composite band EXTREME regardless of the others — an unknown one included.
        # "≥ EXTREME" is the top band, so the band is known even though the score is
        # not: state stays UNKNOWN, score None, never green.  Any other floor stays
        # band None (a "≥ X" floor below the top band is not a band).
        return {**base, "state": "UNKNOWN", "score": None, "score_lower_bound": round(floor_val, 1),
                "band": "EXTREME" if floor == "EXTREME" else None, "band_floor": floor, "display": display,
                "rule_fired": 3, "unknown_components": unknown, "extreme_components": known_extreme,
                "reasons": [f"component {n} unknown: " + "; ".join((ser if n == 'SER' else sv).get("reasons", []))
                            for n in unknown] + mark_reason,
                "green_eligible": False}
    c = _c_formula(float(ser["score"]), float(sv["score"]))
    extreme = [n for n, comp in (("SER", ser), ("SV", sv)) if band_of(comp["score"]) == "EXTREME"]
    if extreme:                                            # rule 4
        return {**base, "state": "OK", "score": round(c, 1), "band": "EXTREME",
                "display": f"EXTREME ({', '.join(extreme)} in the EXTREME band){tag}", "rule_fired": 4,
                "extreme_components": extreme,
                "reasons": [f"{n} >= {EXTREME_FLOOR:g}: a critical component is never averaged away" for n in extreme]
                           + mark_reason,
                "green_eligible": False}
    b = band_of(c)                                         # rule 5
    blockers = _green_blockers(ser, cc) if b == "LOW" else []
    if hold_mark and b == "LOW":
        blockers.append(f"holding period: {hold_mark['text']} (rule 1b(ii))")
    if b == "LOW" and (not holding or (holding.get("holding_period") or {}).get("state") != "OK"):
        blockers.append("holding period unavailable: rule 1b not evaluable")
    return {**base, "state": "OK", "score": round(c, 1), "band": b, "display": f"{b} ({c:.1f}){tag}",
            "rule_fired": 5, "reasons": [f"C = 100 x (1 - (1 - {ser['score']}/100) x (1 - 0.5 x {sv['score']}/100))"
                                         f" = {c:.2f}"] + mark_reason,
            "green_eligible": b == "LOW" and not blockers, "green_blockers": blockers}


# ── gate 13 verdict, verbatim ─────────────────────────────────────────────────

def gate13_verdicts(ctx: Context) -> dict[str, dict]:
    """evaluate_session's own event_risk outcome per primary profile, on the
    gate's own window_input (max window offsets, as LiveProvider builds it)."""
    from backend.rules.evaluate import EvaluationInputs, evaluate_session
    from backend.rules.experiment import _decision_ts
    from backend.rules.registry import primary_rules
    rvs = primary_rules()
    latest = max(r.version for r in rvs)
    rvs = [r for r in rvs if r.version == latest]
    max_n = max(r.profile.event_window_sessions for r in rvs)
    out = {}
    for rv in rvs:
        dts = _decision_ts(rv, ctx.decision_session)
        ev = ctx.cal.window_input(dts, ctx.sessions, max_n)
        res = evaluate_session(rv, EvaluationInputs(session_date=ctx.decision_session, decision_ts_ist=dts,
                                                    open_positions_this_variant=0, events=ev))
        g = res.gate("event_risk")
        verdict = g.status or "PASS"
        out[rv.profile.profile_id] = {
            "rule_id": rv.rule_id, "version": rv.version, "window_sessions": rv.profile.event_window_sessions,
            "state": g.state, "status": g.status, "reasons": list(g.reasons),
            "verdict": verdict + (": " + "; ".join(g.reasons) if g.reasons else ""),
            "note": "gate 13 is the sole trade arbiter; the composite is display only"}
    return out


# ── Calendar Confidence assembly ──────────────────────────────────────────────

def _in_horizon(ctx: Context, horizon: int = HORIZON_SESSIONS) -> tuple[list[ScoredEvent], list]:
    ss = sorted(set(ctx.sessions))
    if ctx.decision_session not in ss:
        return [], []
    i = ss.index(ctx.decision_session)
    span = ss[i:i + horizon + 1]
    evs = [e for e in ctx.events if e.impact_session is not None and span and span[0] <= e.impact_session <= span[-1]
           and status_factor(e.status) not in (0.0,)]
    lo = ss[i - 1] if i > 0 else ctx.decision_session
    hi = span[-1] if span else ctx.decision_session
    uncited = [e for e in ctx.uncited_gate_rows if lo <= e.event_date <= hi]
    return evs, uncited


CONFIDENCE_LEVELS: tuple[tuple[float, str], ...] = ((85.0, "HIGH CONFIDENCE"), (70.0, "ADEQUATE"),
                                                  (0.0, "INSUFFICIENT"))


def confidence_level(score: Optional[float]) -> Optional[str]:
    """Calendar Confidence wording (LOW-4) — never a risk band word:
    >= 85 HIGH CONFIDENCE · 70-84 ADEQUATE · < 70 INSUFFICIENT (on the
    displayed, 0.1-rounded value); None → None."""
    if score is None or (isinstance(score, float) and math.isnan(score)):
        return None
    x = round(float(score), 1)
    for lo, name in CONFIDENCE_LEVELS:
        if x >= lo:
            return name
    return CONFIDENCE_LEVELS[-1][1]


def calendar_confidence(db: Session, ctx: Context, *, health: Optional[dict] = None) -> dict[str, dict]:
    """CC per profile (C_cov differs per window; the rest is shared).  Feed
    health is point-in-time: only fetch-log rows with fetched_at <= T."""
    inputs = ctx.inputs if ctx.inputs is not None else Inputs(db)
    if health is None:
        try:
            health = inputs.feed_health(ctx.T)
        except Exception:
            health = None
    evs, uncited = _in_horizon(ctx)
    ss = sorted(set(ctx.sessions))
    i = ss.index(ctx.decision_session) if ctx.decision_session in ss else None
    ages, n_no_clock = [], 0
    status_items, n_cited = [], 0
    for e in evs:
        if e.last_checked is not None:
            ages.append(max(0.0, (ctx.T - e.last_checked).total_seconds() / 86400.0))
        else:
            n_no_clock += 1
        k = ss.index(e.impact_session) - i if i is not None else 0
        B = base_importance(e.event_type, sep=e.sep)
        status_items.append(((B or 0.0) * decay(k), e.status))
        if e.known_at is not None:
            n_cited += 1
    _unch, success = inputs.fetch_instants(ctx.T)
    shared = {
        "C_fresh": CF.c_fresh(ages, n_without_clock=n_no_clock,
                              source_ages_days=CF.source_fetch_ages(health, success, ctx.T)),
        "C_health": CF.c_health(health),
        "C_status": CF.c_status(status_items),
        "C_cite": CF.c_cite(n_cited, len(evs), len(uncited)),
    }
    shared["C_health"]["gate_feed_not_ok"] = CF.gate_feed_not_ok(shared["C_health"], ctx.cal.required, health)
    shared["C_health"]["pit_note"] = ("point-in-time: feed health from fetch-log rows with fetched_at <= "
                                      "the decision instant only")
    out = {}
    for pid, n in service.profile_windows().items():
        comps = {"C_cov": CF.c_cov(ctx.coverage.get("covered_through_offset"), n,
                                   reason=ctx.coverage.get("reason", ""),
                                   uncovered=ctx.coverage.get("uncovered"))}
        comps.update({k: dict(v) for k, v in shared.items()})
        cc = CF.combine(comps)
        cc["band"] = confidence_level(cc["score"])
        cc["band_meaning"] = ("confidence in the calendar, not a risk band: HIGH CONFIDENCE >= 85 · "
                              "ADEQUATE 70-84 · INSUFFICIENT < 70")
        cc["profile_id"] = pid
        out[pid] = cc
    return out


# ── horizons ──────────────────────────────────────────────────────────────────

def holding_period(db: Session, ctx: Context, symbol: str = "NIFTY") -> dict:
    """Entry session → time-exit session (last gate session before the
    candidate expiry, 15:00 IST), the candidate from the /upcoming ladder."""
    from backend.feed.expiry_projection import build_upcoming_calendar
    from backend.rules.exits import last_session_before_expiry
    D = ctx.decision_session
    try:
        from backend.quant.contracts import expiry_weekday_for
        fb = expiry_weekday_for(symbol)
    except Exception:
        fb = None
    try:
        listed = (ctx.inputs or Inputs(db)).listed_expiries(symbol, D)
    except Exception as exc:                               # no chain_snapshot table: an honest gap
        db.rollback()
        return {"state": "UNAVAILABLE", "entry_session": D.isoformat(), "expiry": None, "exit_session": None,
                "reason": f"listed expiries unreadable: {type(exc).__name__}: {exc}"}
    cal = build_upcoming_calendar(D, 1, listed, fallback_weekday=fb)
    row = next((s for s in cal["sessions"] if s["date"] == D.isoformat()), None)
    if row is None or row.get("candidate") is None:
        return {"state": "UNAVAILABLE", "entry_session": D.isoformat(), "expiry": None, "exit_session": None,
                "reason": ("no expiry at 11-17 calendar DTE on the /upcoming ladder for this session"
                           if row is not None else "the session is not on the /upcoming ladder")}
    exp = dt.date.fromisoformat(row["candidate"]["expiry"])
    ss = sorted(set(ctx.sessions))
    if not ss or ss[-1] < exp - dt.timedelta(days=1):
        return {"state": "UNAVAILABLE", "entry_session": D.isoformat(), "expiry": exp.isoformat(),
                "expiry_projected": row["candidate"]["projected"], "exit_session": None,
                "reason": f"the gate session list ends at {ss[-1] if ss else None}, before the day preceding "
                          f"expiry {exp}: the time-exit session cannot be determined"}
    exit_s, src = last_session_before_expiry(exp, ss)
    return {"state": "OK", "entry_session": D.isoformat(), "expiry": exp.isoformat(),
            "expiry_projected": row["candidate"]["projected"], "dte": row["candidate"]["dte"],
            "exit_session": exit_s.isoformat(), "exit_time_ist": "15:00:00",
            "exit_session_source": "rules.exits.last_session_before_expiry on the gate session list",
            "listed_expiries": cal["listed_expiries"]}


def _span_gaps(ctx: Context, span: Sequence[dt.date]) -> list[dict]:
    """Days in the span (from the previous session) uncovered for a required
    type at T — the gate's covered() primitive, day by day."""
    if not span:
        return []
    ss = sorted(set(ctx.sessions))
    i = ss.index(span[0])
    lo = ss[i - 1] if i > 0 else span[0]
    out = []
    for t in ctx.cal.required:
        runs, cur = [], None
        d = lo
        while d <= span[-1]:
            if not _covered(ctx, t, d):
                if cur and cur[1] == d - dt.timedelta(days=1):
                    cur[1] = d
                else:
                    cur = [d, d]
                    runs.append(cur)
            d += dt.timedelta(days=1)
        for a, b in runs:
            out.append({"kind": "uncovered_required_type", "event_type": t,
                        "from": a.isoformat(), "to": b.isoformat()})
    return out


def _exposure(ctx: Context, span: Sequence[dt.date], entry: dt.date, *,
              truncated: Optional[str] = None, until: Optional[dt.datetime] = None,
              definition: Optional[str] = None) -> dict:
    """Held-to-exit exposure: noisy-OR over in-span clusters at d = 1, for a
    position entered at `entry`'s 15:00 IST decision instant (always the
    selected decision session: a next-N horizon is "enter now, hold through
    the span", so an overnight release that hits the first span session —
    FOMC 00:30 IST — counts).  A span the gate session list cuts short
    (`truncated`) is UNKNOWN with the in-list value as a lower bound: events
    beyond the list cannot be mapped, never a LOW."""
    T_entry = service.decision_ts(entry)
    groups: dict[str, list] = {}
    excluded = []
    for e in ctx.events:
        if e.impact_session is None or not (span[0] <= e.impact_session <= span[-1]):
            continue
        if e.impact_session == entry and e.instant is not None and e.instant <= T_entry:
            excluded.append({"event_type": e.event_type, "title": e.title,
                             "why": "published before the 15:00 IST entry instant"})
            continue
        if until is not None and e.impact_session == span[-1] and e.instant is not None and e.instant > until:
            excluded.append({"event_type": e.event_type, "title": e.title,
                             "why": f"published after the {until.isoformat(timespec='minutes')} hold end"})
            continue
        B, s = base_importance(e.event_type, sep=e.sep), status_factor(e.status)
        w = None if B is None or s is None else max(0.0, min(W_MAX, B * s * (1.0 if e.instant else UNTIMED_HAIRCUT)))
        groups.setdefault(e.cluster_key, []).append({"event_type": e.event_type, "w": w, "title": e.title,
                                                     "impact_session": e.impact_session.isoformat()})
    ws, unknown = [], False
    top = None
    for key, mem in groups.items():
        cw = cluster_weight(key, mem)
        if cw["w"] is None:
            unknown = True
        else:
            ws.append(cw["w"])
        for m in mem:                                      # the heaviest member drives the explanation
            if m["w"] is not None and (top is None or m["w"] > top["w"]):
                top = {**m, "w": round(m["w"], 6)}
    v = noisy_or(ws)
    reasons = []
    if unknown:
        reasons.append("an in-span cluster has no weight (unknown event type or status)")
    if truncated:
        reasons.append(f"span incompletely known (truncated): {truncated} — events there are not counted")
    unknown = unknown or bool(truncated)
    return {"score": None if unknown else round(v, 1), "score_lower_bound": round(v, 1) if unknown else None,
            "band": None if unknown else band_of(v), "state": "UNKNOWN" if unknown else "OK",
            "entry_session": entry.isoformat(), "excluded": excluded, "reasons": reasons, "top_event": top,
            "n_clusters": len(groups),
            "held_until": until.isoformat(timespec="seconds") if until is not None else None,
            "definition": definition or ("noisy-OR over in-span clusters at undecayed weight B x s (x0.95 untimed): "
                                         "the position is entered at the selected session's 15:00 IST decision "
                                         "and assumed held to the span end")}


def _summarise(ctx: Context, name: str, span: list, daily: dict, *, requested: Optional[int] = None,
               definition: str, extra_gaps: Sequence[dict] = ()) -> dict:
    gaps = list(extra_gaps)
    ss = sorted(set(ctx.sessions))
    if requested is not None and len(span) < requested:
        gaps.append({"kind": "session_list_ends",
                     "detail": f"the gate session list ends at {ss[-1] if ss else None}: only {len(span)} of "
                               f"{requested} session(s) available"})
    if not span:
        return {"horizon": name, "definition": definition, "state": "UNAVAILABLE", "sessions": [],
                "data_gaps": gaps, "max_daily_ser": None}
    rows = [daily[s] for s in span]
    unknown = [r for r in rows if r["state"] != "OK"]
    span_gaps = _span_gaps(ctx, span)
    # the span itself is incompletely known: cut short by the gate session list,
    # or a gate-required type uncovered on some of its days (events may be missing)
    trunc = [g["detail"] for g in gaps if g.get("kind") == "session_list_ends"]
    trunc += [f"{g['event_type']} not covered {g['from']}..{g['to']}" for g in span_gaps]
    truncated = "; ".join(trunc) if trunc else None
    vals = [(r["score"] if r["state"] == "OK" else r["score_lower_bound"] or 0.0, r["session"]) for r in rows]
    mx_val, mx_day = vals[0]
    for v, day in vals[1:]:                                # ties: the earliest session
        if v > mx_val:
            mx_val, mx_day = v, day
    inside = [e for e in ctx.events if e.impact_session is not None and span[0] <= e.impact_session <= span[-1]]
    clusters: dict[str, list] = {}
    for e in inside:
        clusters.setdefault(e.cluster_key, []).append(e)
    for e in inside:
        if e.conflict:
            gaps.append({"kind": "source_conflict", "event_type": e.event_type, "detail": e.conflict["kinds"]})
        if e.status == "TBA":
            gaps.append({"kind": "tba_event", "event_type": e.event_type, "event_date": e.event_date.isoformat()})
        if e.instant is None:
            gaps.append({"kind": "untimed_event", "event_type": e.event_type,
                         "event_date": e.event_date.isoformat(), "detail": "time not stated: x0.95 haircut"})
    for r in unknown:
        gaps.append({"kind": "daily_ser_unknown", "session": r["session"], "detail": r["reasons"]})
    gaps.extend(span_gaps)
    i0 = ss.index(span[0])
    lo = ss[i0 - 1] if i0 > 0 else span[0]
    for e in ctx.uncited_gate_rows:
        if lo <= e.event_date <= span[-1]:
            gaps.append({"kind": "uncited_gate_row", "event_type": e.event_type,
                         "event_date": e.event_date.isoformat(),
                         "detail": "known_at NULL: invisible to the gate and to SER (flagged, not silent)"})
    return {
        "horizon": name, "definition": definition, "label": LABEL,
        "state": "OK" if not (unknown or truncated) else "UNKNOWN",
        "truncated": truncated,
        "sessions": [s.isoformat() for s in span],
        "from": span[0].isoformat(), "to": span[-1].isoformat(),
        "max_daily_ser": {"value": mx_val, "band": band_of(mx_val) if not (unknown or truncated) else None,
                          "is_lower_bound": bool(unknown or truncated), "session": mx_day,
                          "aggregation": "max of the daily SER over the span (never an average)"},
        "entry_ser": _brief(rows[0]), "exit_ser": _brief(rows[-1]),
        "highest_risk_day": mx_day,
        "highest_risk_event": _top_event(daily[dt.date.fromisoformat(mx_day)]),
        "daily": [_brief(r) for r in rows],
        "high_impact_events": [e.ident() for e in inside if e.gate_required],
        "events": [e.ident() for e in inside],
        "clusters": [{"cluster_key": k, "impact_session": v[0].impact_session.isoformat(),
                      "members": [m.event_type for m in v]} for k, v in sorted(clusters.items())],
        "counts": {"events": len(inside),
                   "confirmed": sum(1 for e in inside if e.status in CONFIRMED_GRADE),
                   "provisional_or_estimated": sum(1 for e in inside if e.status in PROVISIONAL_GRADE),
                   "inactive": sum(1 for e in inside if e.status in ("CANCELLED", "COMPLETED"))},
        "exposure_ser": _exposure(ctx, span, ctx.decision_session, truncated=truncated),
        "data_gaps": gaps,
    }


def _top_event(r: dict) -> Optional[dict]:
    ev = [e for e in (r.get("events") or []) if e.get("w")]
    if not ev:
        return None
    e = ev[0]                                              # score_session sorts by w desc
    return {"event_type": e["event_type"], "title": e["title"], "impact_session": e["impact_session"],
            "offset": e["offset"], "w": e["w"]}


def _brief(r: dict) -> dict:
    return {"session": r["session"], "score": r["score"], "score_lower_bound": r.get("score_lower_bound"),
            "band": r["band"], "state": r["state"], "label": LABEL}


SELECTED_DAY_EXPOSURE_DEFINITION = (
    "selected day: a position entered at the selected session's 15:00 IST decision and held through the NEXT "
    "session's 15:00 IST decision (one overnight), so an overnight or next-morning release (FOMC 00:30 IST, "
    "RBI 10:00 IST) is captured; noisy-OR over those clusters at undecayed weight B x s (x0.95 untimed), events "
    "published before the entry instant or after the next decision instant excluded")
HOLDING_LOOKAHEAD_NOTE = ("secondary context only: each daily SER with its full H=10 look-ahead, which runs past "
                          "the exit session — NOT the holding-period max (events after the exit cannot hit a "
                          "position already closed)")


def holding_summary(db: Session, ctx: Context, symbol: str = "NIFTY", *, daily: Optional[dict] = None,
                    holding_period_override: Optional[dict] = None) -> dict:
    """The IRON_CONDOR_V1 holding-period horizon (LOW-3): every daily SER in
    the span has its look-ahead truncated at the exit session, so max_daily_ser
    / highest_risk_day only see events that can hit the open position; the
    full-look-ahead version is the labelled secondary max_daily_ser_lookahead.

    `holding_period_override` replaces ONLY the holding_period() lookup (its
    candidate expiry comes from the latest chain-snapshot tick, which is not
    point-in-time for history).  The Stage 6 reconstruction passes the
    s7_structure_sample expiry / time-exit session there (EVENTCAL
    pre-registration §2.5); everything downstream is unchanged.  Live callers
    never pass it."""
    ss = sorted(set(ctx.sessions))
    D = ctx.decision_session
    hp = holding_period_override if holding_period_override is not None else holding_period(db, ctx, symbol)
    hp_span: list = []
    hp_gaps = []
    if hp["state"] == "OK":
        ex = dt.date.fromisoformat(hp["exit_session"])
        hp_span = [s for s in ss if D <= s <= ex]
        if hp.get("expiry_projected"):
            hp_gaps.append({"kind": "projected_expiry", "detail": f"expiry {hp['expiry']} is projected, not listed"})
    else:
        hp_gaps.append({"kind": "holding_period_unavailable", "detail": hp["reason"]})
    trunc = {}
    if hp_span:
        j = ss.index(hp_span[-1])
        trunc = {s: daily_ser(ctx, s, horizon=min(HORIZON_SESSIONS, j - ss.index(s))) for s in hp_span}
    hp_sum = _summarise(ctx, "holding_period", hp_span, trunc,
                        definition="IRON_CONDOR_V1 entry session through the time-exit session "
                                   "(last gate session before the candidate expiry, exit 15:00 IST); each daily "
                                   "SER looks ahead only to the exit session",
                        extra_gaps=hp_gaps)
    hp_sum["holding_period"] = hp
    hp_sum["extreme_grade_events"] = extreme_grade_events(hp_span, trunc) if hp_span else []
    if hp_span:
        full = daily if daily is not None else {}
        rows = [full.get(s) or daily_ser(ctx, s) for s in hp_span]
        vals = [(r["score"] if r["state"] == "OK" else r["score_lower_bound"] or 0.0, r) for r in rows]
        mv, mr = vals[0]
        for v, r in vals[1:]:
            if v > mv:
                mv, mr = v, r
        lb = any(r["state"] != "OK" for r in rows) or bool(hp_sum.get("truncated"))
        hp_sum["max_daily_ser_lookahead"] = {"value": mv, "band": None if lb else band_of(mv), "is_lower_bound": lb,
                                             "session": mr["session"], "event": _top_event(mr),
                                             "note": HOLDING_LOOKAHEAD_NOTE}
        hp_sum["highest_risk_day_lookahead"] = mr["session"]
    return hp_sum


def horizons(db: Session, ctx: Context, symbol: str = "NIFTY") -> dict:
    ss = sorted(set(ctx.sessions))
    D = ctx.decision_session
    if D not in ss:
        return {"state": "UNAVAILABLE", "reason": f"decision session {D} is not in the gate session list"}
    i = ss.index(D)
    after = ss[i + 1:]
    spans = {
        "selected_day": ([D], None, "the selected decision session (its own SER looks ahead H=10 sessions)"),
        "next_session": (after[:1], 1, "session offset 1"),
        "next_3_sessions": (after[:3], 3, "session offsets 1..3"),
        "next_5_sessions": (after[:5], 5, "session offsets 1..5"),
        "next_10_sessions": (after[:10], 10, "session offsets 1..10"),
        "next_14_calendar_days": ([s for s in after if s <= D + dt.timedelta(days=14)], None,
                                  "gate sessions dated D+1..D+14 calendar days"),
    }
    need = set(s for span, _n, _d in spans.values() for s in span)
    daily = {s: daily_ser(ctx, s) for s in sorted(need)}
    out = {}
    for name, (span, req, definition) in spans.items():
        extra = []
        if name == "next_14_calendar_days" and ss and D + dt.timedelta(days=14) > ss[-1]:
            extra.append({"kind": "session_list_ends",
                          "detail": f"the gate session list ends at {ss[-1]}, before D+14 = {D + dt.timedelta(days=14)}"})
        out[name] = _summarise(ctx, name, span, daily, requested=req, definition=definition, extra_gaps=extra)
    # MEDIUM-2: the selected day's held exposure runs D 15:00 -> next session 15:00
    sel_span = [D] + after[:1]
    gaps = _span_gaps(ctx, sel_span)
    trunc = [f"{g['event_type']} not covered {g['from']}..{g['to']}" for g in gaps]
    if not after:
        trunc.append(f"the gate session list ends at {D}: no next session to hold through")
    out["selected_day"]["exposure_ser"] = _exposure(
        ctx, sel_span, D, truncated="; ".join(trunc) if trunc else None,
        until=service.decision_ts(after[0]) if after else None, definition=SELECTED_DAY_EXPOSURE_DEFINITION)
    out["holding_period"] = holding_summary(db, ctx, symbol, daily=daily)
    return out


# ── the /risk payload ─────────────────────────────────────────────────────────

def _profile_ids(profile: Optional[str]) -> list[str]:
    ids = list(service.profile_windows())
    if profile is None:
        return ids
    p = profile.strip().upper()
    match = [i for i in ids if i == p or i.split("_")[0] == p]
    if not match:
        raise ValueError(f"unknown profile {profile!r}; one of {ids} (or RELAXED/BALANCED/STRICT)")
    return match


def risk_report(db: Session, on_date: Optional[dt.date] = None, *, profile: Optional[str] = None,
                now: Optional[dt.datetime] = None, sv_fn: Optional[Callable] = None,
                symbol: str = "NIFTY", health: Optional[dict] = None) -> dict:
    """The four indicators + composite per profile + horizons, every number
    with its state and label — never a bare number."""
    pids = _profile_ids(profile)
    ctx = build_context(db, on_date, now=now)
    ser = daily_ser(ctx, ctx.decision_session)
    sv = surprise_vulnerability_component(db, ctx.decision_session, sv_fn)
    tr = tail_risk(db, ctx.decision_session)
    cc_all = calendar_confidence(db, ctx, health=health)
    g13 = gate13_verdicts(ctx)
    hz = horizons(db, ctx, symbol)
    comps = {pid: composite(ser, sv, cc_all[pid], g13.get(pid, {"verdict": "UNAVAILABLE: no primary rule"}),
                            tr, profile_id=pid, coverage=ctx.coverage, holding=hz.get("holding_period"))
             for pid in pids}
    return {
        "decision_date": ctx.decision_date.isoformat(),
        "decision_session": ctx.decision_session.isoformat(),
        "decision_ts_ist": ctx.T.isoformat(timespec="seconds"),
        "decision_ts_utc": ctx.T.astimezone(UTC).isoformat(timespec="seconds"),
        "knowledge_instant_utc": ctx.T.astimezone(UTC).isoformat(timespec="seconds"),
        "as_of_policy": ("every indicator and horizon uses only what was visible at the 15:00 IST decision "
                         "instant: event_v2 via store.as_of, the gate calendar via known_by()"),
        "label": LABEL, "bands": band_table(), "band_note": BAND_NOTE, "states": list(DISPLAY_STATES),
        "calendar_source": ctx.cal_source,
        "profiles": {pid: service.profile_windows()[pid] for pid in pids},
        "scheduled_event_risk": ser,
        "surprise_vulnerability": sv,
        "tail_risk": tr,
        "calendar_confidence": {pid: cc_all[pid] for pid in pids},
        "composite": comps,
        "horizons": hz,
        "coverage": {k: ctx.coverage[k] for k in ("covered_through_offset", "reason", "uncovered", "sessions",
                                                   "calendar_available")},
    }


__all__ = ["LABEL", "HORIZON_SESSIONS", "BASE_IMPORTANCE", "STATUS_FACTOR", "BANDS", "band_of", "band_table",
           "decay", "status_factor", "base_importance", "ScoredEvent", "event_weight", "cluster_weight",
           "noisy_or", "score_session", "merge_sources", "Context", "build_context", "tail_risk",
           "surprise_vulnerability_component", "composite", "gate13_verdicts", "calendar_confidence",
           "holding_period", "horizons", "risk_report", "TR_REJECTED_DISPLAY", "Inputs", "daily_ser",
           "holding_summary", "holding_extreme", "hold_extreme_marker", "extreme_grade_events",
           "confidence_level"]
