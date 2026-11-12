"""
rules/exits.py — IRON_CONDOR_V1 exit evaluation on ONE mark (step S3, pure python).

    decide_exit(position, mark, exits_rule, state) -> ExitDecision

Identical for every variant: everything comes from the template's ExitRules.

Liquidation debit (per unit, index points) = cost to close all four legs:
BUY the shorts back and SELL the longs.
  live snapshot (TIER_B_SNAPSHOT)  shorts at ASK, longs at BID
  daily bhavcopy (TIER_B_DAILY)    every leg at its traded CLOSE, labelled
                                   DERIVED-EOD (not executable; no bid/ask)

Triggers, with C = initial GROSS credit per unit, L = contractual max loss per
unit, D = liquidation debit:
  stop_a         D >= stop_a_debit_multiple_of_credit × C           (A1: 2.0 × C)
  stop_b         D − C >= stop_b_loss_frac_of_max_loss × L          (MTM loss >= 50 % max loss)
  profit_target  D <= profit_target_debit_frac_of_credit × C        (0.5 × C)
  time           live: mark at/after 15:00:00 IST on the last trading session before
                 expiry (or any later mark); daily: the close of that session
                 (labelled: the 15:00 instant cannot be observed in daily data)
  emergency      calibrated stress prob >= 0.35 OR touch prob >= 0.50 on
                 `consecutive_readings` (2) consecutive readings spaced
                 `reading_interval_min` (15) apart.  A missing / uncalibrated /
                 stale reading is recorded as "emergency check unavailable",
                 never an exit, and breaks the consecutive count.

Precedence (first_trigger_wins over the path; within one mark the template's
`simultaneous_priority`, version 1: emergency > stop > time > profit_target).
A stop and a target can only both be breached inside one BAR (a mark that
carries a worst/best debit range): that is an unresolved bar → adverse first,
the stop wins and fills at the bar's worst debit.

Incomplete mark: any leg without an executable price at the mark (missing
quote, non-positive price, zero-volume / untraded daily row) → NO exit
decision from that mark; it is recorded with the missing legs.  Nothing is
interpolated and no other strike is used.
"""
from __future__ import annotations

import datetime as dt
import math
from dataclasses import asdict, dataclass, field
from typing import Iterable, Mapping, Optional

import pytz

from .schema import ExitRules

IST = pytz.timezone("Asia/Kolkata")
ROLES = ("short_put", "long_put", "short_call", "long_call")
SHORTS = ("short_put", "short_call")
LONGS = ("long_put", "long_call")
LABEL_DERIVED_EOD = "DERIVED-EOD"
_EPS = 1e-9

EXIT_EMERGENCY, EXIT_STOP_A, EXIT_STOP_B, EXIT_TIME, EXIT_PROFIT = (
    "emergency", "stop_a", "stop_b", "time", "profit_target")


def _finite(x) -> bool:
    return x is not None and not isinstance(x, bool) and isinstance(x, (int, float)) and math.isfinite(float(x))


# ── inputs ─────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class LegMark:
    """One leg's observation at a mark.  For a live mark pass bid/ask; for a
    daily mark pass close/volume/traded."""
    role: str
    bid: Optional[float] = None
    ask: Optional[float] = None
    close: Optional[float] = None
    volume: Optional[int] = None
    traded: Optional[bool] = None


@dataclass(frozen=True)
class ForecastReading:
    value: Optional[float]
    calibrated: bool
    as_of: Optional[dt.datetime]
    model_id: str = "unknown"


@dataclass(frozen=True)
class Mark:
    ts_ist: dt.datetime                         # tz-aware; when the prices were observed
    data_tier: str                              # TIER_B_SNAPSHOT | TIER_B_DAILY
    legs: Mapping[str, LegMark]
    source: str = ""
    daily: bool = False                         # True → closes, DERIVED-EOD
    # bar bounds of the liquidation debit inside the interval ending at ts_ist
    # (None for a point observation).  Only a mark built from a real intrabar
    # path may set these; per-leg highs/lows of a daily bar are NOT simultaneous
    # and must not be combined into a debit range.
    debit_worst: Optional[float] = None
    debit_best: Optional[float] = None
    stress_prob: Optional[ForecastReading] = None
    touch_prob: Optional[ForecastReading] = None

    @property
    def result_label(self) -> Optional[str]:
        return LABEL_DERIVED_EOD if self.daily else None


@dataclass(frozen=True)
class PositionView:
    """What the exit rules need to know about an open position."""
    entry_credit_pts: float                     # initial GROSS credit per unit
    max_loss_pts: float                         # contractual max loss per unit
    expiry: dt.date
    last_session_before_expiry: dt.date
    last_session_source: str = ""
    entry_ts_ist: Optional[dt.datetime] = None


@dataclass
class EmergencyState:
    consecutive: int = 0
    last_reading_ts: Optional[dt.datetime] = None


# ── outputs ────────────────────────────────────────────────────────────────────

@dataclass
class ExitDecision:
    ts_ist: dt.datetime
    complete: bool
    liquidation_debit_pts: Optional[float]
    leg_prices: dict
    missing_legs: list
    mtm_loss_pts: Optional[float]
    triggers: dict                              # name -> True / False / None (not evaluable)
    exit_reason: Optional[str]                  # None = stay open
    exit_debit_pts: Optional[float]
    unresolved_bar: bool
    emergency_available: bool
    emergency_consecutive: int
    notes: list = field(default_factory=list)
    data_tier: Optional[str] = None
    result_label: Optional[str] = None
    time_exit_due: bool = False

    def to_dict(self) -> dict:
        d = asdict(self)
        d["ts_ist"] = self.ts_ist.isoformat()
        return d


# ── pieces ─────────────────────────────────────────────────────────────────────

def leg_close_price(role: str, lm: Optional[LegMark], *, daily: bool) -> tuple[Optional[float], str, Optional[str]]:
    """(price, side, why-missing).  Shorts are bought back, longs are sold."""
    buy_back = role in SHORTS
    if lm is None:
        return None, ("close" if daily else ("ask" if buy_back else "bid")), "no observation for the leg"
    if daily:
        if not lm.traded:
            return None, "close", f"untraded row (traded={lm.traded}, volume={lm.volume}): not a price"
        if lm.volume is not None and lm.volume <= 0:
            return None, "close", f"zero-volume row (volume={lm.volume}): not a price"
        if not (_finite(lm.close) and lm.close > 0):
            return None, "close", f"no positive close ({lm.close!r})"
        return float(lm.close), "close", None
    side = "ask" if buy_back else "bid"
    px = lm.ask if buy_back else lm.bid
    if not (_finite(px) and px > 0):
        return None, side, f"no executable {side} ({px!r})"
    return float(px), side, None


def liquidation_debit(mark: Mark, research=None) -> tuple[Optional[float], dict, list]:
    """(debit per unit or None, {role: {price, side}}, [missing descriptions]).

    `research` (a schema.DailyResearchRegime, DAILYRESEARCH family only) applies
    its per-leg spread haircut AGAINST us to a daily mark's closes: shorts are
    bought back at close + h, longs sold at close − h (R1).  None → unchanged."""
    prices, missing = {}, []
    for role in ROLES:
        px, side, why = leg_close_price(role, mark.legs.get(role), daily=mark.daily)
        prices[role] = {"price": px, "side": side}
        if research is not None and mark.daily and px is not None:
            adj = research.exit_price(role in SHORTS, px)
            prices[role] = {"price": adj, "side": ("close + haircut" if role in SHORTS else "close - haircut"),
                            "close": px, "haircut_pts": research.haircut_pts(px)}
        if why:
            missing.append(f"{role}: {why}")
    if missing:
        return None, prices, missing
    d = (prices["short_put"]["price"] + prices["short_call"]["price"]
         - prices["long_put"]["price"] - prices["long_call"]["price"])
    return d, prices, []


def last_session_before_expiry(expiry: dt.date, sessions: Optional[Iterable[dt.date]] = None
                               ) -> tuple[dt.date, str]:
    """The last trading session strictly before `expiry`.

    With `sessions` (e.g. the bhavcopy trade dates, an exchange record of the
    days that actually traded) the answer is the latest of them before the
    expiry.  Without, the feed.calendar holiday list is used; outside the years
    it covers (2025–2027) only weekends are skipped, and the result says so."""
    if sessions is not None:
        prior = [d for d in sessions if d < expiry]
        if not prior:
            raise ValueError(f"no session before expiry {expiry} in the supplied session list")
        return max(prior), "exchange session list (bhavcopy trade dates)"
    from backend.feed.calendar import NSE_HOLIDAYS, previous_trading_day
    d = previous_trading_day(expiry)
    years = {h.year for h in NSE_HOLIDAYS}
    src = "feed.calendar NSE holiday list"
    if d.year not in years or expiry.year not in years:
        src += f" (WARNING: no holiday list for {d.year}; only weekends skipped)"
    return d, src


def _reading_ok(r: Optional[ForecastReading], ts: dt.datetime, max_age: dt.timedelta) -> tuple[bool, str]:
    if r is None:
        return False, "no reading"
    if not r.calibrated:
        return False, f"{r.model_id}: not calibrated"
    if not _finite(r.value) or not (0.0 <= r.value <= 1.0):
        return False, f"{r.model_id}: value {r.value!r} not a probability"
    if r.as_of is None or r.as_of.tzinfo is None:
        return False, f"{r.model_id}: as_of missing or naive"
    if r.as_of > ts:
        return False, f"{r.model_id}: as_of {r.as_of.isoformat()} after the mark (look-ahead)"
    if ts - r.as_of > max_age:
        return False, f"{r.model_id}: stale (as_of {r.as_of.isoformat()})"
    return True, ""


def emergency_reading(mark: Mark, rule, state: EmergencyState) -> tuple[bool, Optional[bool], int, list]:
    """(available, hit, new consecutive count, notes).  Unavailable → count 0."""
    em = rule.emergency
    interval = dt.timedelta(minutes=em.reading_interval_min)
    notes = []
    s_ok, s_why = _reading_ok(mark.stress_prob, mark.ts_ist, interval)
    t_ok, t_why = _reading_ok(mark.touch_prob, mark.ts_ist, interval)
    if not (s_ok and t_ok):
        notes.append("emergency check unavailable: " + "; ".join(x for x in (
            None if s_ok else f"stress {s_why}", None if t_ok else f"touch {t_why}") if x))
        return False, None, 0, notes
    hit = (mark.stress_prob.value >= em.stress_prob_threshold - _EPS
           or mark.touch_prob.value >= em.touch_prob_threshold - _EPS)
    if not hit:
        return True, False, 0, notes
    prev = state.consecutive
    if prev and state.last_reading_ts is not None:
        gap = mark.ts_ist - state.last_reading_ts
        if gap > interval + dt.timedelta(minutes=1) or gap <= dt.timedelta(0):
            notes.append(f"emergency readings not consecutive (gap {gap}); count restarts")
            prev = 0
    return True, True, prev + 1, notes


def _time_due(pos: PositionView, mark: Mark, rule: ExitRules) -> tuple[bool, list]:
    notes = []
    d = mark.ts_ist.astimezone(IST)
    if d.date() >= pos.expiry:
        notes.append(f"mark on/after expiry {pos.expiry}: the time exit was missed earlier")
        return True, notes
    if d.date() > pos.last_session_before_expiry:
        notes.append("mark after the last session before expiry: time exit overdue")
        return True, notes
    if d.date() < pos.last_session_before_expiry:
        return False, notes
    if mark.daily:
        notes.append(f"time exit at the CLOSE of the last session before expiry ({pos.last_session_before_expiry}); "
                     f"DERIVED-EOD — the {rule.time_exit_time} IST rule cannot be observed in daily data")
        return True, notes
    h, m, s = (int(x) for x in rule.time_exit_time.split(":"))
    return d.time() >= dt.time(h, m, s), notes


# ── the decision ───────────────────────────────────────────────────────────────

def decide_exit(pos: PositionView, mark: Mark, rule: ExitRules, state: Optional[EmergencyState] = None,
                research=None) -> ExitDecision:
    if mark.ts_ist.tzinfo is None:
        raise ValueError("mark.ts_ist must be timezone-aware")
    state = state or EmergencyState()
    C, L = float(pos.entry_credit_pts), float(pos.max_loss_pts)
    D, prices, missing = liquidation_debit(mark, research)
    em_avail, em_hit, em_count, notes = emergency_reading(mark, rule, state)
    time_due, tnotes = _time_due(pos, mark, rule)
    notes += tnotes
    out = ExitDecision(ts_ist=mark.ts_ist, complete=D is not None, liquidation_debit_pts=D, leg_prices=prices,
                       missing_legs=missing, mtm_loss_pts=None, triggers={}, exit_reason=None,
                       exit_debit_pts=None, unresolved_bar=False, emergency_available=em_avail,
                       emergency_consecutive=em_count, notes=notes, data_tier=mark.data_tier,
                       result_label=mark.result_label, time_exit_due=time_due)
    if mark.daily and (mark.debit_worst is not None or mark.debit_best is not None):
        raise ValueError("a daily mark may not carry a debit range: per-leg daily highs/lows are not simultaneous")
    emergency = bool(em_avail and em_hit and em_count >= rule.emergency.consecutive_readings)
    if D is None:
        out.triggers = {"emergency": emergency if em_avail else None, "stop_a": None, "stop_b": None,
                        "time": time_due, "profit_target": None}
        out.notes.append("incomplete mark: no exit decision from it (" + "; ".join(missing) + ")")
        if time_due or emergency:
            out.notes.append("an exit is due but cannot be priced at this mark; the position stays open")
        return out

    worst = D if mark.debit_worst is None else max(D, float(mark.debit_worst))
    best = D if mark.debit_best is None else min(D, float(mark.debit_best))
    out.mtm_loss_pts = D - C
    stop_a = worst >= rule.stop_a_debit_multiple_of_credit * C - _EPS
    stop_b = (worst - C) >= rule.stop_b_loss_frac_of_max_loss * L - _EPS
    target = best <= rule.profit_target_debit_frac_of_credit * C + _EPS
    out.triggers = {"emergency": emergency if em_avail else None, "stop_a": stop_a, "stop_b": stop_b,
                    "time": time_due, "profit_target": target}
    stop = stop_a or stop_b
    if stop and target:
        out.unresolved_bar = True
        out.notes.append(f"unresolved bar: stop and target both breached ({rule.unresolved_bar_rule} → stop first)")

    fired = {"emergency": emergency, "stop": stop, "time": time_due, "profit_target": target}
    for name in rule.simultaneous_priority:
        if not fired.get(name):
            continue
        if name == "stop":
            out.exit_reason = EXIT_STOP_A if stop_a else EXIT_STOP_B
            if stop_a and stop_b:
                out.notes.append("stop_a and stop_b both breached; reported as stop_a")
            out.exit_debit_pts = worst
            if worst != D:
                out.notes.append(f"stop filled at the bar's worst debit {worst:.4f} (adverse first), not the bar close {D:.4f}")
        else:
            out.exit_reason = {"emergency": EXIT_EMERGENCY, "time": EXIT_TIME,
                               "profit_target": EXIT_PROFIT}[name]
            out.exit_debit_pts = D
        others = [n for n, v in fired.items() if v and n != name]
        if others:
            out.notes.append(f"also breached at this mark: {', '.join(others)}; {name} wins "
                             f"(priority {list(rule.simultaneous_priority)})")
        break
    return out


__all__ = [
    "LegMark", "ForecastReading", "Mark", "PositionView", "EmergencyState", "ExitDecision",
    "decide_exit", "liquidation_debit", "leg_close_price", "last_session_before_expiry",
    "emergency_reading", "EXIT_EMERGENCY", "EXIT_STOP_A", "EXIT_STOP_B", "EXIT_TIME", "EXIT_PROFIT",
    "LABEL_DERIVED_EOD",
]
