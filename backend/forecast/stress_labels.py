"""
forecast/stress_labels.py — the A6 stress-event LABEL on stored daily history
(data preparation for S7 only: no model is built, fitted, calibrated or
registered here).

A6 (approved by the user 2026-11-12, definitions/approvals.toml; parameters
from the template's [stress_event] block, read at run time — never typed here):

  "A stress event occurs within the next 3 sessions if India VIX rises >= 25%
   close-to-close within the window, OR |NIFTY 1-day return| >= 2.5 x the
   trailing 20-session stdev of daily returns on any session in the window."

label(t) for decision session t, window W(t) = sessions t+1 .. t+H (H = horizon_sessions):

  VIX leg    VIX_close(s) / VIX_close(t) - 1 >= vix_close_to_close_rise_frac for some s in W(t)
  move leg   |r_s| >= return_sigma_multiple * sigma_s for some s in W(t), where
             r_s     = ln(NIFTY_close(s) / NIFTY_close(s-1))  (the codebase's c2c return, forecast/rv.py)
             sigma_s = sample stdev (ddof 1) of the L returns r_{s-L} .. r_{s-1}
                       (L = return_sigma_lookback_sessions; the return being tested is excluded)
  combine    "or" (or "and") of the two legs, as the block says.

The text fixes H, the 25 %, the 2.5 and L = 20.  It does NOT state (reported,
not silently chosen — see docs/STRESS_EPISODES.md, "readings"):
  R-a  the VIX base: read as the decision session's close VIX(t) (alternative: any
       rise between two closes inside [t, t+H]);
  R-b  where "trailing" ends: read as the session before the tested return
       (alternative: ending at the decision session t);
  R-c  log vs simple returns and ddof: log (codebase convention), ddof 1.
`readings` lets a caller compute the alternatives for a sensitivity table.

Tri-state: a leg is True when any of its comparisons is True, False only when
every comparison in the window could be evaluated and none is True, else None
(missing VIX close, too little history, window beyond the data).  label is the
combination of the legs under three-valued logic, so a missing VIX close never
turns into a "no stress" label.

POINT IN TIME.  The label for session t uses data through t+H: look-ahead is the
definition of a label.  A feature for a model of label(t) must use only data
available at the decision instant (for the 15:00 IST decision: closes through
t-1 and intraday data of t before 15:00) — never t's close, never anything later.

Sessions: the NSE sessions the caller gives (bhavcopy trade dates ∪ daily_ohlc
dates); a return across a missing close is not formed (None), it is never
stretched across a gap.

Special (non-decision) sessions.  A Diwali Muhurat session is a one-hour
special session (18:15-19:15, 18:00-19:00 or 13:45-14:45 IST, per the NSE
circular in MUHURAT_SESSIONS) in which no 15:00 IST decision exists.  Such a
date stays IN the series (its closes form returns, sigma and VIX comparisons,
and it can be a trigger or a window session exactly as the stored data has it)
but gets NO decision label row (label_series(non_decision=...)).  Only dates
with a saved NSE circular are listed; a date is never added from memory.
"""
from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass, field
from typing import Collection, Mapping, Optional, Sequence

# Diwali Muhurat special sessions present in stored history, each with the NSE
# circular that scheduled it (saved under research/event_sources/muhurat/,
# sha256 in research/event_sources/SOURCES.sha256).  2023's (Sun 12 Nov 2023)
# is absent from both bhavcopy and daily_ohlc, so it is not listed.
MUHURAT_SESSIONS: dict[dt.date, dict] = {
    dt.date(2021, 11, 4): {"hours_ist": "18:15-19:15", "circular": "NSE/FAOP/50049 (21 Oct 2021)",
                           "url": "https://archives.nseindia.com/content/circulars/FAOP50049.pdf"},
    dt.date(2022, 10, 24): {"hours_ist": "18:15-19:15", "circular": "NSE/FAOP/54024 (11 Oct 2022)",
                            "url": "https://archives.nseindia.com/content/circulars/FAOP54024.pdf"},
    dt.date(2024, 11, 1): {"hours_ist": "18:00-19:00",
                           "circular": "NSE/DS/64799 (29 Oct 2024, RFQ session) and NCL/CMPT/64632 (19 Oct 2024, "
                                       "SLBS session); no F&O circular saved",
                           "url": "https://nsearchives.nseindia.com/content/circulars/DS64799.pdf"},
    dt.date(2025, 10, 21): {"hours_ist": "13:45-14:45", "circular": "NSE/FAOP/70320 (22 Sep 2025)",
                            "url": "https://nsearchives.nseindia.com/content/circulars/FAOP70320.pdf"},
}

VIX_BASE_DECISION_CLOSE = "decision_close"      # R-a primary
VIX_BASE_ANY_IN_WINDOW = "any_close_in_window"  # R-a alternative
SIGMA_END_PREV_SESSION = "session_before_return"   # R-b primary
SIGMA_END_DECISION = "decision_session"            # R-b alternative


@dataclass(frozen=True)
class StressParams:
    horizon_sessions: int
    vix_rise_frac: float
    sigma_multiple: float
    sigma_lookback: int
    combine: str = "or"
    vix_base: str = VIX_BASE_DECISION_CLOSE
    sigma_end: str = SIGMA_END_PREV_SESSION

    def __post_init__(self):
        if self.horizon_sessions < 1 or self.sigma_lookback < 2:
            raise ValueError("horizon_sessions must be >= 1 and sigma_lookback >= 2")
        if self.combine not in ("or", "and"):
            raise ValueError("combine must be 'or' or 'and'")
        if self.vix_base not in (VIX_BASE_DECISION_CLOSE, VIX_BASE_ANY_IN_WINDOW):
            raise ValueError(f"unknown vix_base {self.vix_base!r}")
        if self.sigma_end not in (SIGMA_END_PREV_SESSION, SIGMA_END_DECISION):
            raise ValueError(f"unknown sigma_end {self.sigma_end!r}")

    @classmethod
    def from_definition(cls, se, **readings) -> "StressParams":
        """From a rules.schema.StressEventDefinition (the template's A6 block)."""
        return cls(int(se.horizon_sessions), float(se.vix_close_to_close_rise_frac), float(se.return_sigma_multiple),
                   int(se.return_sigma_lookback_sessions), str(se.combine), **readings)


@dataclass
class LabelRow:
    session: dt.date
    nifty_close: Optional[float]
    vix_close: Optional[float]
    ret: Optional[float]                 # r_t
    sigma_prev: Optional[float]          # sigma of r_{t-L}..r_{t-1}
    move_z: Optional[float]              # |r_t| / sigma_prev
    vix_max_rise_next: Optional[float]   # max over the window of VIX(s)/base - 1 (None if nothing evaluable)
    max_move_z_next: Optional[float]
    vix_leg: Optional[bool]
    move_leg: Optional[bool]
    label: Optional[bool]
    window_end: Optional[dt.date]


@dataclass
class Episode:
    start: dt.date
    end: dt.date
    sessions: list = field(default_factory=list)      # trigger sessions
    triggers: set = field(default_factory=set)        # {"VIX", "MOVE"}
    max_vix_rise: Optional[float] = None
    max_move_z: Optional[float] = None
    max_abs_move: Optional[float] = None

    @property
    def trigger(self) -> str:
        return "+".join(sorted(self.triggers))


def _or(a: Optional[bool], b: Optional[bool]) -> Optional[bool]:
    if a is True or b is True:
        return True
    if a is False and b is False:
        return False
    return None


def _and(a: Optional[bool], b: Optional[bool]) -> Optional[bool]:
    if a is False or b is False:
        return False
    if a is True and b is True:
        return True
    return None


def _any(vals) -> Optional[bool]:
    vals = list(vals)
    if any(v is True for v in vals):
        return True
    if vals and all(v is False for v in vals):
        return False
    return None


def _pos(x) -> bool:
    return x is not None and isinstance(x, (int, float)) and math.isfinite(x) and x > 0


def _stdev(xs: Sequence[float]) -> Optional[float]:
    n = len(xs)
    if n < 2:
        return None
    m = sum(xs) / n
    v = sum((x - m) ** 2 for x in xs) / (n - 1)
    return math.sqrt(v) if v > 0 else None


def returns(sessions: Sequence[dt.date], close: Mapping[dt.date, float]) -> list[Optional[float]]:
    out: list[Optional[float]] = [None]
    for prev, cur in zip(sessions, sessions[1:]):
        a, b = close.get(prev), close.get(cur)
        out.append(math.log(b / a) if _pos(a) and _pos(b) else None)
    return out


def trailing_sigma(rets: Sequence[Optional[float]], end_exclusive: int, lookback: int) -> Optional[float]:
    """stdev of rets[end_exclusive-lookback : end_exclusive]; None if any is missing."""
    lo = end_exclusive - lookback
    if lo < 1:                                    # rets[0] is never a return
        return None
    w = rets[lo:end_exclusive]
    if len(w) != lookback or any(x is None for x in w):
        return None
    return _stdev(w)


def label_series(sessions: Sequence[dt.date], nifty_close: Mapping[dt.date, float],
                 vix_close: Mapping[dt.date, float], p: StressParams,
                 non_decision: Collection[dt.date] = ()) -> list[LabelRow]:
    """One LabelRow per decision session.  Dates in `non_decision` (special
    sessions without a 15:00 decision, e.g. MUHURAT_SESSIONS) stay in the series
    for returns / sigma / window membership but get no row."""
    ss = sorted(set(sessions))
    skip = set(non_decision)
    H, L = p.horizon_sessions, p.sigma_lookback
    r = returns(ss, nifty_close)
    n = len(ss)
    sig_prev = [trailing_sigma(r, i, L) for i in range(n)]          # sigma for the return at i (r_{i-L}..r_{i-1})
    sig_incl = [trailing_sigma(r, i + 1, L) for i in range(n)]      # ending at i (r_{i-L+1}..r_i)
    z = [abs(r[i]) / sig_prev[i] if r[i] is not None and sig_prev[i] else None for i in range(n)]
    out: list[LabelRow] = []
    for i, t in enumerate(ss):
        if t in skip:
            continue
        win = list(range(i + 1, min(i + H, n - 1) + 1))
        complete_window = (i + H) <= n - 1
        # VIX leg
        vt = vix_close.get(t)
        vix_cmp, rises = [], []
        if p.vix_base == VIX_BASE_DECISION_CLOSE:
            for j in win:
                vs = vix_close.get(ss[j])
                if _pos(vt) and _pos(vs):
                    rises.append(vs / vt - 1.0)
                    vix_cmp.append(vs / vt - 1.0 >= p.vix_rise_frac)
                else:
                    vix_cmp.append(None)
        else:                                       # any close-to-close rise between closes in [t, t+H]
            idx = [i] + win
            for a_ in range(len(idx)):
                for b_ in range(a_ + 1, len(idx)):
                    va, vb = vix_close.get(ss[idx[a_]]), vix_close.get(ss[idx[b_]])
                    if _pos(va) and _pos(vb):
                        rises.append(vb / va - 1.0)
                        vix_cmp.append(vb / va - 1.0 >= p.vix_rise_frac)
                    else:
                        vix_cmp.append(None)
        if not complete_window:
            vix_cmp.append(None)                     # the window runs past the data
        vix_leg = _any(vix_cmp)
        # move leg
        mv_cmp, zs = [], []
        for j in win:
            sg = sig_prev[j] if p.sigma_end == SIGMA_END_PREV_SESSION else sig_incl[i]
            if r[j] is not None and sg:
                zz = abs(r[j]) / sg
                zs.append(zz)
                mv_cmp.append(zz >= p.sigma_multiple)
            else:
                mv_cmp.append(None)
        if not complete_window:
            mv_cmp.append(None)
        move_leg = _any(mv_cmp)
        lab = _or(vix_leg, move_leg) if p.combine == "or" else _and(vix_leg, move_leg)
        out.append(LabelRow(t, nifty_close.get(t), vt, r[i], sig_prev[i], z[i],
                            max(rises) if rises else None, max(zs) if zs else None,
                            vix_leg, move_leg, lab, ss[i + H] if complete_window else None))
    return out


def trigger_sessions(sessions: Sequence[dt.date], nifty_close: Mapping[dt.date, float],
                     vix_close: Mapping[dt.date, float], p: StressParams) -> list[dict]:
    """Sessions s on which an A6 trigger fires (the event days the labels look for):
    VIX: VIX(s)/VIX(t) - 1 >= frac for some t in s-H .. s-1 (so some label(t) has s in its window);
    MOVE: |r_s| >= multiple * sigma_s (sigma ending the session before s)."""
    ss = sorted(set(sessions))
    H, L = p.horizon_sessions, p.sigma_lookback
    r = returns(ss, nifty_close)
    out = []
    for j, s in enumerate(ss):
        vs = vix_close.get(s)
        best = None
        for i in range(max(0, j - H), j):
            vt = vix_close.get(ss[i])
            if _pos(vt) and _pos(vs):
                x = vs / vt - 1.0
                best = x if best is None or x > best else best
        sg = trailing_sigma(r, j, L)
        zz = abs(r[j]) / sg if r[j] is not None and sg else None
        trig = set()
        if best is not None and best >= p.vix_rise_frac:
            trig.add("VIX")
        if zz is not None and zz >= p.sigma_multiple:
            trig.add("MOVE")
        if trig:
            out.append({"session": s, "triggers": trig, "vix_rise": best, "move_z": zz, "ret": r[j], "index": j})
    return out


def episodes(triggers: Sequence[dict], gap_sessions: int) -> list[Episode]:
    """Cluster trigger sessions: a new episode starts when the next trigger is more
    than `gap_sessions` sessions after the previous one (gap = the horizon H, so
    triggers whose label windows overlap are one episode)."""
    out: list[Episode] = []
    last = None
    for tr in triggers:
        if last is None or tr["index"] - last > gap_sessions:
            out.append(Episode(tr["session"], tr["session"]))
        e = out[-1]
        e.end = tr["session"]
        e.sessions.append(tr["session"])
        e.triggers |= tr["triggers"]
        if tr["vix_rise"] is not None:
            e.max_vix_rise = tr["vix_rise"] if e.max_vix_rise is None else max(e.max_vix_rise, tr["vix_rise"])
        if tr["move_z"] is not None and "MOVE" in tr["triggers"]:
            e.max_move_z = tr["move_z"] if e.max_move_z is None else max(e.max_move_z, tr["move_z"])
            a = abs(tr["ret"])
            e.max_abs_move = a if e.max_abs_move is None else max(e.max_abs_move, a)
        last = tr["index"]
    return out


# ── stored history (read-only) ────────────────────────────────────────────────

def load_history(engine, symbol: str = "NIFTY", through: Optional[dt.date] = None):
    """(sessions, nifty_close, vix_close, notes) from fo_bhavcopy_row trade dates ∪
    daily_ohlc dates, daily_ohlc closes and india_vix_daily closes, through `through`
    (default: the last bhavcopy trade date — a completed session; a daily_ohlc row
    for a later, possibly still-open session is not used)."""
    from sqlalchemy import text
    with engine.connect() as c:
        bh = [dt.date.fromisoformat(d) for (d,) in c.execute(text(
            "SELECT DISTINCT trade_date FROM fo_bhavcopy_row WHERE symbol = :s ORDER BY trade_date"), {"s": symbol})]
        oh = {dt.date.fromisoformat(d): cl for d, cl in c.execute(text(
            "SELECT date, close FROM daily_ohlc WHERE symbol = :s"), {"s": symbol})}
        vx = {dt.date.fromisoformat(d): cl for d, cl in c.execute(text("SELECT date, close FROM india_vix_daily"))}
    if through is None:
        through = bh[-1] if bh else max(oh)
    sessions = sorted(d for d in (set(bh) | set(oh)) if d <= through)
    nifty = {d: v for d, v in oh.items() if d <= through and _pos(v)}
    vix = {d: v for d, v in vx.items() if d <= through and _pos(v)}
    notes = {
        "through": through.isoformat(),
        "sessions": len(sessions), "first_session": sessions[0].isoformat() if sessions else None,
        "sessions_without_nifty_close": [d.isoformat() for d in sessions if d not in nifty],
        "sessions_without_vix_close": [d.isoformat() for d in sessions if d not in vix],
        "daily_ohlc_dates_not_in_bhavcopy": sorted(d.isoformat() for d in oh if d not in set(bh) and d <= through),
        "excluded_after_through": sorted(d.isoformat() for d in (set(oh) | set(vx)) if d > through),
        "non_decision_sessions": {d.isoformat(): f"Muhurat {MUHURAT_SESSIONS[d]['hours_ist']} IST "
                                                 f"({MUHURAT_SESSIONS[d]['circular']})"
                                  for d in sessions if d in MUHURAT_SESSIONS},
    }
    return sessions, nifty, vix, notes


__all__ = ["MUHURAT_SESSIONS", "StressParams", "LabelRow", "Episode", "label_series", "trigger_sessions", "episodes", "returns",
           "trailing_sigma", "load_history", "VIX_BASE_DECISION_CLOSE", "VIX_BASE_ANY_IN_WINDOW",
           "SIGMA_END_PREV_SESSION", "SIGMA_END_DECISION"]
