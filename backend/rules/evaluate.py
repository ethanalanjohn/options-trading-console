"""
rules/evaluate.py — evaluate one rule version for one session (pure python).

    evaluate_session(rule_version, inputs) -> EvaluationResult

No DB, no network, no clock: everything comes in through `EvaluationInputs`.
Every gate runs in the FIXED order below and records its own outcome; the
result's status is the status of the FIRST gate that failed or was
unavailable (APPROVED only when no gate failed).

  #  gate                status when it fails / is unavailable      needs
  1  already_open        REJECTED_ALREADY_OPEN                       —
  2  dte                 REJECTED_DTE                                —
  3  data_quality        REJECTED_DATA_QUALITY                       —
       exchange stamp present; quote age = fetched − data ≤ 60 s (A2);
       quotes stamped at/after the decision, on the session date and no more
       than decision_lag_bound_s after it (I6: next quotes, no look-ahead; = max_quote_age_s
       60 s for v1-v5, max_decision_lag_s for v6+); lot size known; strike
       interval = dated spec AND equal to that day's listed step (A3)
  4  strikes             REJECTED_NO_VALID_STRIKES                   2, 3
       with no supplied candidate but a stored chain (`inputs.chain`), the
       candidate is SELECTED here by rules.select.select_condor (step S2);
       then — selected or supplied — it is validated: 4 legs, equal 1:1
       quantities, both shorts OTM against spot AND forward, each short the
       nearest OTM listed strike to |Δ| 0.16 in the chain (a supplied
       candidate with no chain to verify against is unavailable), short |Δ|
       within 0.16 ± 0.03, wing ≥ ceil(1 % × spot) on the strike grid, long
       leg = nearest listed strike at least that far out.  A selector
       data-quality failure (step mismatch, chain for the expiry not stored)
       reports REJECTED_DATA_QUALITY from this gate.
  5  leg_quotes          REJECTED_DATA_QUALITY                       4
       bid > 0, ask ≥ bid, valid mid on every leg
  6  liquidity           REJECTED_LIQUIDITY                          5
       (ask − bid) ≤ 10 % of mid; depth > 0 on the traded side if present (I3)
  7  net_credit          REJECTED_NO_VALID_STRIKES (I1)              5
       sell at bid, buy at ask; credit × lot − round-trip cost estimate > 0
  8  risk_budget         REJECTED_RISK_BUDGET                        7
       whole lots within 0.5 % of equity per trade and 2 % aggregate
  9  iv_premium          REJECTED_IV_PREMIUM / _FORECAST_UNAVAILABLE 2 (v1-v3, ATM)
                                                                     2, 4 (v4, short strikes)
       versions 1-3 (template iv_premium_measure "atm"): ATM IV − RV forecast,
       the supplied `iv_minus_forecast_rv_volpts`.  Version 4 ("short_strikes_mean",
       A16): mean IV of the two short strikes the strikes gate selected − the
       RV forecast, from `iv_premium_short_strikes` (same snapshot / session
       as the legs); a missing short-leg IV is unavailable, never ATM; the
       ATM premium is recorded as the informational atm_iv_minus_forecast_rv.
       Version 5 (A17, iv_premium_clock "session_matched"): each short IV is
       rescaled to the RV forecast's per-return clock, iv × sqrt(T_used·252/N)
       (T_used = the T the IV was solved with, N = close-to-close return units
       from the IV's as_of to settlement, both from the StrikeIVInput), and the
       RV term is over D..X (iv_premium_rv_horizon "decision_to_expiry");
       missing T_used / N is unavailable, never the raw premium.
 10  adx15              REJECTED_ADX / _FEATURE_UNAVAILABLE (A10)   —
 11  stress_probability  REJECTED_STRESS_PROBABILITY / _FORECAST_UNAVAILABLE  —
 12  touch_probability   REJECTED_TOUCH_PROBABILITY / _FORECAST_UNAVAILABLE   4
 13  event_risk          REJECTED_EVENT_RISK ('event calendar unavailable', A5) —
 14  expected_value      REJECTED_EXPECTED_VALUE / _FORECAST_UNAVAILABLE      7

Gates 9–14 can be switched off by the profile (ablations); a disabled gate
records state "disabled" and never decides the status.  Version 5 (A17): a
toggleable gate that is not in the template's `entry_gates` (stress, touch,
EV) is ABSENT — never evaluated and not in the result's gate list (the
remaining gates keep their order numbers, so event_risk is still gate 13).  A gate whose
prerequisite did not pass records "not_evaluated".  Forecast inputs pass the
forecast-quality checks first (calibrated, as_of on the decision session and
not after the decision instant, value in range, I8); a failure there is
REJECTED_FORECAST_UNAVAILABLE.

S4: rules/gate_inputs.py builds the gate-9..14 inputs (RV forecast + ATM IV,
15-min ADX, the point-in-time event calendar, and the unbuilt stress / touch /
EV models).  An input may carry `unavailable_reason`; the gate is then
unavailable with exactly that reason.  The stress / touch / EV models are not
built yet (S7), so those gates are unavailable and say so.

DAILYRESEARCH (Review-B; only for a rule version whose `research` regime is
set, never a primary): on TIER_B_DAILY gate 3 skips the quote-stamp / quote-age
/ I6 checks (R1); gate 5 requires a bhavcopy row with a positive close per leg
(REJECTED_DATA_QUALITY); gate 6 requires every leg to have traded on the
decision session (REJECTED_LIQUIDITY; an untraded long strike found by the
selector is reported by gate 4 as REJECTED_LIQUIDITY too); gate 7 prices legs
at the closes with the regime's spread haircut against us.  On any other tier
a research version fails gate 3.
"""
from __future__ import annotations

import datetime as dt
import json
import math
from dataclasses import asdict, dataclass, field
from typing import Any, Optional, Sequence

from backend.quant.contracts import ceil_to_strike, listed_strike_step

from .schema import IV_CLOCK_SESSION_MATCHED, DTERule, RuleVersion, SizingRule
from .status import Status

import pytz as _pytz
_IST = _pytz.timezone("Asia/Kolkata")

GATE_ORDER: tuple[str, ...] = (
    "already_open", "dte", "data_quality", "strikes", "leg_quotes", "liquidity",
    "net_credit", "risk_budget", "iv_premium", "adx15", "stress_probability",
    "touch_probability", "event_risk", "expected_value",
)
PREREQUISITES: dict[str, tuple[str, ...]] = {
    "strikes": ("dte", "data_quality"),
    "leg_quotes": ("strikes",),
    "liquidity": ("leg_quotes",),
    "net_credit": ("leg_quotes",),
    "risk_budget": ("net_credit",),
    "iv_premium": ("dte",),
    "touch_probability": ("strikes",),
    "expected_value": ("net_credit",),
}
# The iv_premium gate's prerequisites depend on WHAT it measures (template
# forecast_quality.iv_premium_measure).  ATM IV (versions 1-3) needs only the
# selected expiry; the short-strike measure (version 4, A16) needs the strikes
# gate to have selected and validated the two short strikes.
IV_PREMIUM_PREREQUISITES: dict[str, tuple[str, ...]] = {
    "atm": ("dte",),
    "short_strikes_mean": ("dte", "strikes"),
}
IV_MAX_VALID = 5.0          # an implied vol above 500 % is not a valid reading
_EPS = 1e-9

PASSED, FAILED, UNAVAILABLE, DISABLED, NOT_EVALUATED = (
    "passed", "failed", "unavailable", "disabled", "not_evaluated")


# ── inputs ─────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class LegQuote:
    side: str                       # "sell" | "buy"
    opt_type: str                   # "PE" | "CE"
    strike: float
    qty: int = 1                    # ratio units (1:1:1:1)
    bid: Optional[float] = None
    ask: Optional[float] = None
    delta: Optional[float] = None   # A4 convention (stored chain delta)
    bid_qty: Optional[int] = None
    ask_qty: Optional[int] = None


@dataclass(frozen=True)
class Candidate:
    expiry: dt.date
    legs: tuple[LegQuote, ...]
    est_round_trip_costs_inr_per_lot: Optional[float] = None   # I4; None = cost model unavailable
    source: str = "inputs.candidate"


@dataclass(frozen=True)
class ForecastInput:
    value: Optional[float]
    calibrated: bool
    as_of: Optional[dt.datetime]
    model_id: str = "unknown"
    source: str = "forecast"
    # S4: why the model could not produce a usable value (model not built,
    # insufficient history, not authorised …).  When set, the gate is
    # unavailable with exactly this reason.
    unavailable_reason: Optional[str] = None


@dataclass(frozen=True)
class FeatureInput:
    value: Optional[float]
    as_of: Optional[dt.datetime]
    source: str = "feature"
    unavailable_reason: Optional[str] = None     # S4: e.g. the 15-min bar gap rule


@dataclass(frozen=True)
class EventWindowInput:
    calendar_available: bool
    high_impact_session_offsets: tuple[int, ...] = ()   # 0 = decision session (I5)
    source: str = "event_calendar"
    as_of: Optional[dt.datetime] = None
    # S4 (rules/events.py): the last session offset for which every required
    # event type is point-in-time complete (−1 = not even the decision
    # session).  None = legacy input (calendar_available alone decides).  A
    # profile window N beyond it is unavailable: "event calendar incomplete".
    covered_through_offset: Optional[int] = None
    unavailable_reason: Optional[str] = None


STRIKE_BASIS_SELECTED = "selected"
STRIKE_BASIS_IV_SESSION_WINGS = "iv_session_target_delta_wings"


@dataclass(frozen=True)
class StrikeIVInput:
    """Version 4 (A16): the inputs of the short-strike IV premium.

    `rv_forecast`  the RV forecast over the holding horizon in VOL POINTS
                   (annualised × 100), with the same authorisation as the ATM
                   premium (`calibrated` = authorised; `unavailable_reason`).
    `ivs`          ((strike, opt_type, iv), ...) of the selected expiry from
                   the tier's IV source (iv as a decimal): live, the decision
                   snapshot's chain_row.iv_own; daily, implied vols of the
                   PREVIOUS session's traded closes.  The evaluator looks up
                   the two short strikes it selected; a missing / invalid one
                   makes the gate unavailable (never an ATM fallback).
    `as_of`        when those IVs were observed (live: the snapshot capture;
                   daily: the previous session's close) — must not be later
                   than the decision + data_quality.decision_lag_bound_s
                   (no look-ahead).
    `snapshot_id`  live: the chain_snapshot the IVs come from; it must be the
                   snapshot the evaluator selected the legs from."""
    rv_forecast: Optional[ForecastInput]
    expiry: Optional[dt.date] = None
    ivs: tuple[tuple[float, str, Optional[float]], ...] = ()
    as_of: Optional[dt.datetime] = None
    source: str = "strike_iv"
    snapshot_id: Optional[int] = None
    unavailable_reason: Optional[str] = None
    detail: tuple[tuple[str, Any], ...] = ()
    # which strikes are measured.  STRIKE_BASIS_SELECTED (live): the two shorts
    # the strikes gate selected (same snapshot).  STRIKE_BASIS_IV_SESSION_WINGS
    # (daily): the IV session's own target-|delta| wings — `measured_strikes`
    # ((role, strike, opt_type), ...) chosen on the PREVIOUS session's chain
    # with the template's short-delta rule, so the IVs are 16-delta wing IVs on
    # that session and never stale IVs at strikes whose moneyness moved
    # overnight.  A role missing from measured_strikes has no IV (unavailable).
    strike_basis: str = "selected"
    measured_strikes: tuple[tuple[str, float, str], ...] = ()
    # Version 5 (A17, session-matched clock).  Read ONLY by a template whose
    # forecast_quality.iv_premium_clock is "session_matched"; v1-v4 ignore them.
    #   t_used_years   the T (years, trading_weighted_252) the IVs were solved
    #                  with: live chain_snapshot.dte_eff, daily ExpiryChain.T_years
    #   clock_as_of    the instant the IVs were solved for (live data_ts_ist,
    #                  daily the IV session's 15:30 close)
    #   clock_n        N, close-to-close return units from clock_as_of to the
    #                  expiry's settlement (None = unavailable, see clock_desc)
    #   atm_iv         the same chain's ATM IV (informational matched ATM premium)
    #   rv_forecast_v4_horizon  the RV forecast over v4's horizon D..E
    #                  (informational raw premium); rv_forecast is the gate's
    #   clock_info     ((name, value), ...) informational clock metrics
    t_used_years: Optional[float] = None
    clock_as_of: Optional[dt.datetime] = None
    clock_n: Optional[float] = None
    clock_desc: Optional[str] = None
    atm_iv: Optional[float] = None
    rv_forecast_v4_horizon: Optional[ForecastInput] = None
    clock_info: tuple[tuple[str, Any], ...] = ()

    def iv(self, strike: float, opt_type: str) -> Optional[float]:
        for k, ot, v in self.ivs:
            if ot == opt_type and abs(float(k) - float(strike)) < _EPS:
                return v
        return None


@dataclass(frozen=True)
class EvaluationInputs:
    session_date: dt.date
    decision_ts_ist: dt.datetime
    open_positions_this_variant: int
    data_tier: Optional[str] = None
    data_ts_ist: Optional[dt.datetime] = None
    fetched_ts_ist: Optional[dt.datetime] = None
    listed_expiries: Optional[tuple[dt.date, ...]] = None
    listed_strikes: Optional[tuple[float, ...]] = None
    contract_strike_step: Optional[float] = None
    lot_size: Optional[int] = None
    multiplier: float = 1.0
    spot_at_decision: Optional[float] = None
    equity_inr: Optional[float] = None
    # aggregate open contractual risk (I2 scope).  No default of 0: a missing,
    # non-finite or negative value makes the risk_budget gate unavailable
    # (REJECTED_RISK_BUDGET) instead of silently treating the book as flat.
    open_risk_inr: Optional[float] = None
    candidate: Optional[Candidate] = None
    iv_minus_forecast_rv_volpts: Optional[ForecastInput] = None
    adx15: Optional[FeatureInput] = None
    stress_prob: Optional[ForecastInput] = None
    touch_prob: Optional[ForecastInput] = None
    ev_net_inr: Optional[ForecastInput] = None
    events: Optional[EventWindowInput] = None
    # S2: the stored chain (rules.select.SessionChain).  Used to SELECT the
    # candidate when `candidate` is None, and to VERIFY a supplied candidate's
    # shorts are the nearest OTM strikes to the delta target.
    chain: Optional[Any] = None
    # round-trip cost estimate for a chain-selected candidate (I4); None =
    # cost model unavailable (the dated model is step S3)
    est_round_trip_costs_inr_per_lot: Optional[float] = None
    # S5: why the session has no data for its tier (e.g. an exchange session
    # with no bhavcopy file / no snapshot).  Reported on the dte and
    # data_quality gates; see the dte gate for the status.
    missing_data_reason: Optional[str] = None
    # Version 4 (A16): the short-strike IV premium inputs.  Read ONLY by a rule
    # version whose template measures the premium at the short strikes; the
    # ATM premium above stays the gating input of versions 1-3 and is an
    # informational metric for version 4.
    iv_premium_short_strikes: Optional[StrikeIVInput] = None


# ADX(14) on 15-minute bars: the reading must be on the decision session and
# no older than one bar (15 min) at the decision instant.  Evaluator
# interpretation of the adx15 gate name; the hashed version-1 config is unchanged.
ADX15_MAX_AGE_S = 15 * 60


# ── outputs ────────────────────────────────────────────────────────────────────

def _iso(v: Any) -> Any:
    if isinstance(v, (dt.datetime, dt.date)):
        return v.isoformat()
    return v


@dataclass
class Metric:
    name: str
    value: Any
    threshold: Any = None
    comparator: Optional[str] = None
    passed: Optional[bool] = None
    unit: Optional[str] = None
    source: Optional[str] = None
    as_of: Any = None

    def to_dict(self) -> dict:
        return {k: _iso(v) for k, v in asdict(self).items()}


@dataclass
class GateOutcome:
    gate: str
    order: int
    state: str
    status_on_fail: Optional[str]
    reasons: list[str] = field(default_factory=list)
    metrics: list[Metric] = field(default_factory=list)

    @property
    def failed(self) -> bool:
        return self.state in (FAILED, UNAVAILABLE)

    @property
    def status(self) -> Optional[str]:
        return self.status_on_fail if self.failed else None

    def to_dict(self) -> dict:
        return {"gate": self.gate, "order": self.order, "state": self.state,
                "status": self.status, "status_on_fail": self.status_on_fail,
                "reasons": list(self.reasons), "metrics": [m.to_dict() for m in self.metrics]}


@dataclass(frozen=True)
class ExpiryChoice:
    expiry: Optional[dt.date]
    dte: Optional[int]
    in_window: tuple[tuple[dt.date, int], ...]
    status: Optional[Status]
    reason: str


@dataclass(frozen=True)
class RiskBudget:
    lots: int
    per_trade_budget_inr: float
    aggregate_budget_inr: float
    aggregate_remaining_inr: float
    budget_inr: float
    max_loss_per_lot_inr: float
    trade_risk_inr: float
    binding: str                      # "per_trade" | "aggregate"
    status: Optional[Status]
    reason: str


@dataclass
class EvaluationResult:
    rule_id: str
    version: int
    content_hash: str
    session_date: dt.date
    decision_ts_ist: dt.datetime
    data_ts_ist: Optional[dt.datetime]
    data_tier: Optional[str]
    status: Status
    first_failed_gate: Optional[str]
    gates: list[GateOutcome]
    selected_expiry: Optional[dt.date] = None
    selected_dte: Optional[int] = None
    strikes: dict = field(default_factory=dict)
    wing_target_pts: Optional[float] = None
    wing_actual_pts: dict = field(default_factory=dict)
    lots: Optional[int] = None
    candidate_legs: Optional[list] = None

    @property
    def approved(self) -> bool:
        return self.status == Status.APPROVED

    def gate(self, name: str) -> GateOutcome:
        return next(g for g in self.gates if g.gate == name)

    def reasons(self) -> list[dict]:
        return [{"gate": g.gate, "status": g.status, "reasons": g.reasons} for g in self.gates if g.failed]

    def metrics(self) -> dict:
        return {g.gate: g.to_dict() for g in self.gates}

    def to_record(self) -> dict:
        """Column values for rules.models.RuleEvaluationRow (minus ids/mode)."""
        return {
            "session_date": self.session_date.isoformat(),
            "decision_ts_ist": self.decision_ts_ist.isoformat(),
            "data_ts_ist": self.data_ts_ist.isoformat() if self.data_ts_ist else None,
            "data_tier": self.data_tier,
            "status": self.status.value,
            "first_failed_gate": self.first_failed_gate,
            "reasons_json": json.dumps(self.reasons(), sort_keys=True),
            "metrics_json": json.dumps(self.metrics(), default=_iso),   # gate order kept
            "selected_expiry": self.selected_expiry.isoformat() if self.selected_expiry else None,
            "selected_dte": self.selected_dte,
            "short_put_strike": self.strikes.get("short_put"),
            "short_call_strike": self.strikes.get("short_call"),
            "long_put_strike": self.strikes.get("long_put"),
            "long_call_strike": self.strikes.get("long_call"),
            "wing_target_pts": self.wing_target_pts,
            "wing_put_actual_pts": self.wing_actual_pts.get("put"),
            "wing_call_actual_pts": self.wing_actual_pts.get("call"),
            "lots": self.lots,
            "candidate_legs_json": json.dumps(self.candidate_legs) if self.candidate_legs is not None else None,
        }

    def to_dict(self) -> dict:
        d = self.to_record()
        d.update({"rule_id": self.rule_id, "version": self.version, "content_hash": self.content_hash,
                  "reasons": self.reasons(), "metrics": self.metrics()})
        d.pop("reasons_json"); d.pop("metrics_json")
        return d


# ── pure building blocks (tested on their own) ────────────────────────────────

def select_expiry(decision_date: dt.date, listed_expiries: Sequence[dt.date], rule: DTERule) -> ExpiryChoice:
    """The listed expiry whose CALENDAR days from the decision date is closest
    to the target, inside [window_min, window_max] inclusive; a tie goes to the
    later (or earlier, per rule) expiry; none in the window → REJECTED_DTE."""
    seen = sorted({e for e in listed_expiries})
    in_window = tuple((e, (e - decision_date).days) for e in seen
                      if rule.window_min_days <= (e - decision_date).days <= rule.window_max_days)
    if not in_window:
        dtes = [(e - decision_date).days for e in seen]
        return ExpiryChoice(None, None, (), Status.REJECTED_DTE,
                            f"no listed expiry with {rule.window_min_days}–{rule.window_max_days} "
                            f"calendar DTE (listed DTEs: {dtes or 'none'})")
    sign = 1 if rule.tie_break == "later" else -1
    e, d = min(in_window, key=lambda ed: (abs(ed[1] - rule.target_calendar_days), -sign * ed[1]))
    return ExpiryChoice(e, d, in_window, None,
                        f"{e.isoformat()} at {d} calendar DTE (target {rule.target_calendar_days})")


def condor_max_loss_per_lot(put_width_pts: float, call_width_pts: float, gross_credit_pts: float,
                            lot_size: int, multiplier: float = 1.0) -> float:
    """Contractual (expiry-payoff) max loss of one lot of a 1:1 iron condor:
    (wider wing − gross credit) × lot_size × multiplier."""
    return (max(put_width_pts, call_width_pts) - gross_credit_pts) * lot_size * multiplier


def size_by_risk_budget(equity_inr: float, max_loss_per_lot_inr: float, open_risk_inr: Optional[float],
                        rule: SizingRule) -> RiskBudget:
    """Whole lots such that the trade's contractual max loss stays within the
    per-trade budget AND the open aggregate stays within its limit.  Fewer than
    `min_lots` (i.e. even one lot is over budget) → REJECTED_RISK_BUDGET."""
    if equity_inr is None or not isinstance(equity_inr, (int, float)) or not math.isfinite(equity_inr) \
            or equity_inr <= 0:
        return RiskBudget(0, 0.0, 0.0, 0.0, 0.0, max_loss_per_lot_inr, 0.0, "per_trade",
                          Status.REJECTED_RISK_BUDGET,
                          f"equity {equity_inr!r} is missing, non-finite or not positive — cannot size")
    per_trade = rule.max_loss_per_trade_frac_equity * equity_inr
    aggregate = rule.max_aggregate_open_risk_frac_equity * equity_inr
    if open_risk_inr is None or not math.isfinite(open_risk_inr) or open_risk_inr < 0:
        # never clamp an unknown/invalid open risk to zero: that would approve
        return RiskBudget(0, per_trade, aggregate, 0.0, 0.0, max_loss_per_lot_inr, 0.0, "aggregate",
                          Status.REJECTED_RISK_BUDGET,
                          f"aggregate open risk {open_risk_inr!r} is missing or invalid — cannot size")
    remaining = max(0.0, aggregate - open_risk_inr)
    budget = min(per_trade, remaining)
    binding = "per_trade" if per_trade <= remaining else "aggregate"
    if not (max_loss_per_lot_inr > 0) or not math.isfinite(max_loss_per_lot_inr):
        return RiskBudget(0, per_trade, aggregate, remaining, budget, max_loss_per_lot_inr, 0.0, binding,
                          Status.REJECTED_RISK_BUDGET,
                          f"max loss per lot {max_loss_per_lot_inr} is not positive — cannot size")
    lots = int(math.floor(budget / max_loss_per_lot_inr + _EPS))
    if lots < rule.min_lots:
        return RiskBudget(0, per_trade, aggregate, remaining, budget, max_loss_per_lot_inr, 0.0, binding,
                          Status.REJECTED_RISK_BUDGET,
                          f"one lot risks ₹{max_loss_per_lot_inr:,.2f} > {binding} budget ₹{budget:,.2f}")
    return RiskBudget(lots, per_trade, aggregate, remaining, budget, max_loss_per_lot_inr,
                      lots * max_loss_per_lot_inr, binding, None,
                      f"{lots} lot(s) × ₹{max_loss_per_lot_inr:,.2f} ≤ {binding} budget ₹{budget:,.2f}")


def compare(op: str, value: float, threshold: float) -> bool:
    if op == "lt":
        return value < threshold
    if op == "le":
        return value <= threshold
    if op == "gt":
        return value > threshold
    if op == "ge":
        return value >= threshold
    raise ValueError(f"unknown comparator {op!r}")


def forecast_quality(f: Optional[ForecastInput], *, decision_ts: dt.datetime, session_date: dt.date,
                     lo: float = -math.inf, hi: float = math.inf, require_calibrated: bool = True,
                     reject_look_ahead: bool = True) -> Optional[str]:
    """None when the forecast is usable, else the reason it is unavailable (I8)."""
    if f is None:
        return "forecast missing (model not available)"
    if f.unavailable_reason:
        return f.unavailable_reason
    if f.value is None or not isinstance(f.value, (int, float)) or not math.isfinite(float(f.value)):
        return "forecast value missing or not finite"
    if require_calibrated and not f.calibrated:
        return f"forecast model {f.model_id} is not calibrated"
    if f.as_of is None:
        return "forecast has no as_of"
    if f.as_of.tzinfo is None:
        return f"forecast as_of {f.as_of.isoformat()} is timezone-naive (must be tz-aware, compared in IST)"
    as_of = f.as_of.astimezone(_IST)
    if reject_look_ahead and as_of > decision_ts:
        return f"forecast as_of {f.as_of.isoformat()} is after the decision instant (look-ahead)"
    if as_of.date() != session_date:
        return f"forecast as_of {f.as_of.isoformat()} is stale (not the decision session in IST)"
    if not (lo <= float(f.value) <= hi):
        return f"forecast value {f.value} outside its valid range [{lo}, {hi}]"
    return None


# ── the evaluator ──────────────────────────────────────────────────────────────

def _legs_by_role(c: Candidate) -> tuple[dict[str, LegQuote], list[str]]:
    roles: dict[str, LegQuote] = {}
    problems: list[str] = []
    names = {("sell", "PE"): "short_put", ("buy", "PE"): "long_put",
             ("sell", "CE"): "short_call", ("buy", "CE"): "long_call"}
    for leg in c.legs:
        role = names.get((leg.side, leg.opt_type))
        if role is None:
            problems.append(f"leg {leg.side} {leg.opt_type} {leg.strike} is not an iron-condor leg")
        elif role in roles:
            problems.append(f"two {role} legs")
        else:
            roles[role] = leg
    missing = [r for r in names.values() if r not in roles]
    if missing:
        problems.append(f"missing leg(s): {', '.join(missing)}")
    return roles, problems


def _parse_hms(s: str) -> dt.time:
    h, m, sec = (int(x) for x in s.split(":"))
    return dt.time(h, m, sec)


def evaluate_session(rv: RuleVersion, inp: EvaluationInputs) -> EvaluationResult:
    t = rv.template
    p = rv.profile
    dq = t.data_quality
    fq = t.forecast_quality
    cmp = t.comparators

    dts = inp.decision_ts_ist
    if dts.tzinfo is None:
        raise ValueError("decision_ts_ist must be timezone-aware (Asia/Kolkata)")
    if dts.date() != inp.session_date:
        raise ValueError(f"decision_ts_ist {dts.isoformat()} is not on session_date {inp.session_date}")
    if dts.time().replace(microsecond=0, tzinfo=None) != _parse_hms(t.entry.decision_time):
        raise ValueError(f"decision_ts_ist {dts.time()} is not the template decision time "
                         f"{t.entry.decision_time}")

    outcomes: dict[str, GateOutcome] = {}
    ctx: dict[str, Any] = {}
    status_map = {
        "already_open": t.concurrency.already_open_status,
        "dte": t.dte.no_eligible_status,
        "data_quality": dq.data_quality_status,
        "strikes": t.strikes.no_valid_status,
        "leg_quotes": dq.data_quality_status,
        "liquidity": dq.liquidity_status,
        "net_credit": t.strikes.no_valid_status,                 # I1
        "risk_budget": t.sizing.over_budget_status,
        "iv_premium": Status.REJECTED_IV_PREMIUM.value,
        "adx15": Status.REJECTED_ADX.value,
        "stress_probability": Status.REJECTED_STRESS_PROBABILITY.value,
        "touch_probability": Status.REJECTED_TOUCH_PROBABILITY.value,
        "event_risk": Status.REJECTED_EVENT_RISK.value,
        "expected_value": Status.REJECTED_EXPECTED_VALUE.value,
    }

    def new(gate: str) -> GateOutcome:
        g = GateOutcome(gate=gate, order=GATE_ORDER.index(gate) + 1, state=PASSED,
                        status_on_fail=status_map[gate])
        outcomes[gate] = g
        return g

    def fail(g: GateOutcome, reason: str, *, unavailable: bool = False,
             status: Optional[str] = None) -> GateOutcome:
        if g.state == PASSED:
            g.state = UNAVAILABLE if unavailable else FAILED
            if status:
                g.status_on_fail = status
        g.reasons.append(reason)
        return g

    def check(g: GateOutcome, m: Metric, reason: str) -> bool:
        g.metrics.append(m)
        if m.passed is False:
            fail(g, reason)
        return bool(m.passed)

    # ---- 1 already_open
    g = new("already_open")
    raw_open = inp.open_positions_this_variant
    if isinstance(raw_open, bool) or not isinstance(raw_open, int) or raw_open < 0:
        g.metrics.append(Metric("open_positions_this_variant", raw_open, 0, "ge", False, "positions",
                                "inputs.open_positions_this_variant", dts))
        fail(g, f"open position count {raw_open!r} is not a non-negative integer — cannot check "
                f"concurrency", unavailable=True)
    else:
        n_open = raw_open
        check(g, Metric("open_positions_this_variant", n_open, t.concurrency.max_open_per_variant, "lt",
                        n_open < t.concurrency.max_open_per_variant, "positions",
                        "inputs.open_positions_this_variant", dts),
            f"{n_open} open position(s) for this variant; max {t.concurrency.max_open_per_variant} "
            f"(no averaging, pyramiding, rolling or adjusting)")

    # ---- 2 dte
    g = new("dte")
    if inp.listed_expiries is None:
        # S5: no exchange listing for the session is a DATA problem, not a DTE
        # verdict, so the gate reports REJECTED_DATA_QUALITY (evaluator
        # interpretation; the hashed version-1 config is unchanged).
        fail(g, "listed expiries unavailable" + (f": {inp.missing_data_reason}" if inp.missing_data_reason else ""),
             unavailable=True, status=dq.data_quality_status)
    else:
        ch = select_expiry(inp.session_date, inp.listed_expiries, t.dte)
        g.metrics.append(Metric("selected_dte", ch.dte, [t.dte.window_min_days, t.dte.window_max_days],
                                "in_window", ch.status is None, "calendar_days", "inputs.listed_expiries",
                                inp.session_date))
        g.metrics.append(Metric("expiries_in_window", [[e.isoformat(), d] for e, d in ch.in_window],
                                t.dte.target_calendar_days, "closest_tie_" + t.dte.tie_break, None,
                                "calendar_days", "inputs.listed_expiries", inp.session_date))
        if ch.status is not None:
            fail(g, ch.reason)
        else:
            g.reasons.append(ch.reason)
            ctx["expiry"], ctx["dte"] = ch.expiry, ch.dte

    # ---- 3 data_quality (snapshot level)
    g = new("data_quality")
    if inp.missing_data_reason:
        fail(g, f"no session data: {inp.missing_data_reason}")
    # DAILYRESEARCH (R1): on its own data tier the quote-age / exchange-stamp /
    # I6 checks (here) and the bid/ask checks (gates 5-6) are replaced by the
    # traded-leg rule; lot size and the strike interval (A3) still apply.  On
    # any other tier a research version is refused outright.
    research = rv.research
    if research is not None:
        g.metrics.append(Metric("data_quality_regime", research.regime_id, research.applies_to_data_tier, "eq",
                                inp.data_tier == research.applies_to_data_tier, None,
                                f"{research.data_quality_rule} (R1)", inp.session_date))
        if inp.data_tier != research.applies_to_data_tier:
            fail(g, f"research family {research.family_suffix} is defined for {research.applies_to_data_tier} "
                    f"only, not {inp.data_tier}")
    if research is not None:
        pass                                   # R1: no quote stamps on daily data; see gates 5-6
    elif dq.require_exchange_stamp and inp.data_ts_ist is None:
        fail(g, "quotes have no exchange data timestamp (data_ts_ist)")
    if research is None and inp.data_ts_ist is not None:
        if inp.fetched_ts_ist is None:
            fail(g, "no fetch timestamp: quote age cannot be measured (A2)")
        else:
            age = (inp.fetched_ts_ist - inp.data_ts_ist).total_seconds()
            check(g, Metric("quote_age_s", age, dq.max_quote_age_s, "le",
                            0 <= age <= dq.max_quote_age_s, "seconds", dq.quote_age_source, inp.data_ts_ist),
                  f"quote age {age:.0f}s outside [0, {dq.max_quote_age_s}]s ({dq.quote_age_source})")
        if dq.require_quotes_at_or_after_decision:
            check(g, Metric("data_ts_at_or_after_decision", inp.data_ts_ist.isoformat(), dts.isoformat(), "ge",
                            inp.data_ts_ist >= dts, None, "inputs.data_ts_ist", inp.data_ts_ist),
                  f"quotes stamped {inp.data_ts_ist.isoformat()} precede the decision instant (I6)")
            # I6 also bounds the quotes from above: "next executable quotes"
            # means the first quotes after the decision, not ones taken hours
            # or days later (look-ahead).  They must be on the session date and
            # stamped no later than decision + dq.decision_lag_bound_s (v1-v5:
            # the same 60 s max_quote_age_s staleness bound, measured from the
            # decision instant; v6+: max_decision_lag_s, A18).  Evaluator
            # interpretation of the existing flag; the hashed version-1 config
            # is unchanged.
            data_local = inp.data_ts_ist.astimezone(dts.tzinfo)
            check(g, Metric("data_ts_on_session_date", data_local.date().isoformat(),
                            inp.session_date.isoformat(), "eq", data_local.date() == inp.session_date,
                            None, "inputs.data_ts_ist", inp.data_ts_ist),
                  f"quotes stamped {inp.data_ts_ist.isoformat()} are not on session date "
                  f"{inp.session_date} (I6)")
            lag = (inp.data_ts_ist - dts).total_seconds()
            lag_bound = dq.decision_lag_bound_s
            check(g, Metric("data_ts_lag_after_decision_s", lag, lag_bound, "le",
                            lag <= lag_bound, "seconds", "inputs.data_ts_ist - decision_ts_ist",
                            inp.data_ts_ist),
                  f"quotes stamped {lag:.0f}s after the decision exceed {lag_bound}s: not the "
                  f"next executable quotes (I6, look-ahead)")
    # When the evaluator itself SELECTS from a stored live chain (no supplied
    # candidate), the fills come from that chain's snapshot for the selected
    # expiry, so A2 / I6 apply to the snapshot's own stamps too — not only to
    # the caller-supplied inputs.data_ts_ist.  (Daily/bhavcopy chains carry no
    # executable quotes and are rejected at leg_quotes.)
    from .select import SOURCE_LIVE
    sel_chain = inp.chain
    sel_ec = (sel_chain.chains.get(ctx["expiry"])
              if research is None and inp.candidate is None and sel_chain is not None and getattr(sel_chain, "source", None) == SOURCE_LIVE
              and "expiry" in ctx else None)
    if sel_ec is not None:
        src = f"chain_snapshot {sel_ec.snapshot_id}"

        def i6(name: str, stamp: dt.datetime, what: str) -> None:
            if stamp.tzinfo is None:
                fail(g, f"{src}: {what} timestamp {stamp.isoformat()} is timezone-naive — I6 cannot be checked")
                return
            if dq.require_quotes_at_or_after_decision:
                check(g, Metric(f"{name}_at_or_after_decision", stamp.isoformat(), dts.isoformat(), "ge",
                                stamp >= dts, None, src, stamp),
                      f"chain snapshot {what} {stamp.isoformat()} precedes the decision instant (I6)")
                local = stamp.astimezone(dts.tzinfo)
                check(g, Metric(f"{name}_on_session_date", local.date().isoformat(),
                                inp.session_date.isoformat(), "eq", local.date() == inp.session_date,
                                None, src, stamp),
                      f"chain snapshot {what} {stamp.isoformat()} is not on session date {inp.session_date} (I6)")
                lag_s = (stamp - dts).total_seconds()
                lag_bound_s = dq.decision_lag_bound_s
                check(g, Metric(f"{name}_lag_after_decision_s", lag_s, lag_bound_s, "le",
                                lag_s <= lag_bound_s, "seconds", f"{src} - decision_ts_ist", stamp),
                      f"chain snapshot {what} {lag_s:.0f}s after the decision exceeds {lag_bound_s}s: "
                      f"not the next executable quotes (I6, look-ahead)")

        if sel_ec.captured_ts_ist is not None:
            i6("chain_captured_ts", sel_ec.captured_ts_ist, "captured")
        else:
            fail(g, f"{src}: no capture timestamp — I6 cannot be checked")
        if sel_ec.data_ts_ist is None:
            if dq.require_exchange_stamp:
                fail(g, f"{src}: quotes have no exchange data timestamp (data_ts_ist)")
        else:
            if sel_ec.fetched_ts_ist is None:
                fail(g, f"{src}: no fetch timestamp: quote age cannot be measured (A2)")
            else:
                age_c = (sel_ec.fetched_ts_ist - sel_ec.data_ts_ist).total_seconds()
                check(g, Metric("chain_quote_age_s", age_c, dq.max_quote_age_s, "le",
                                0 <= age_c <= dq.max_quote_age_s, "seconds", dq.quote_age_source,
                                sel_ec.data_ts_ist),
                      f"{src}: quote age {age_c:.0f}s outside [0, {dq.max_quote_age_s}]s ({dq.quote_age_source})")
            i6("chain_data_ts", sel_ec.data_ts_ist, "quotes stamped")
    check(g, Metric("lot_size", inp.lot_size, None, "known", inp.lot_size is not None and inp.lot_size >= 1,
                    "units", "contract_spec", inp.session_date),
          "contract lot size unknown for this date")
    listed_step = listed_strike_step(inp.listed_strikes) if inp.listed_strikes else None
    spec_step = inp.contract_strike_step
    step_ok = spec_step is not None and listed_step is not None and abs(spec_step - listed_step) < _EPS
    check(g, Metric("strike_interval", spec_step, listed_step, "eq", step_ok, "index_points",
                    t.strikes.strike_interval_source, inp.session_date),
          f"strike interval: dated spec {spec_step} vs listed {listed_step} (A3)")
    if step_ok:
        ctx["step"] = float(spec_step)

    iv_measure = fq.iv_premium_measure
    matched_clock = fq.iv_premium_clock == IV_CLOCK_SESSION_MATCHED
    has_gate = set(t.entry_gates).__contains__      # v5 (A17): absent gates are never created
    prerequisites = dict(PREREQUISITES)
    prerequisites["iv_premium"] = IV_PREMIUM_PREREQUISITES[iv_measure]

    def prereqs_ok(gate: str) -> bool:
        bad = [q for q in prerequisites.get(gate, ()) if outcomes[q].state != PASSED]
        if bad:
            o = new(gate)
            o.state = NOT_EVALUATED
            o.reasons.append(f"not evaluated: prerequisite gate(s) {', '.join(bad)} did not pass")
            return False
        return True

    # ---- 4 strikes (S2: select from the stored chain when no candidate is
    #      supplied, then validate — OTM, nearest to the delta target, wings)
    roles: dict[str, LegQuote] = {}
    cand: Optional[Candidate] = inp.candidate
    if prereqs_ok("strikes"):
        g = new("strikes")
        c = cand
        chain = inp.chain
        if c is None and chain is not None:
            from types import SimpleNamespace
            from .select import select_condor
            spec = SimpleNamespace(strike_step=ctx.get("step", inp.contract_strike_step), lot_size=inp.lot_size,
                                   multiplier=inp.multiplier)
            sel = select_condor(chain, dts, inp.spot_at_decision, t, spec)
            ctx["selection"] = sel
            g.metrics.append(Metric("selector_outcome", sel.outcome, None, None, sel.status is None or
                                    bool(sel.legs and len(sel.legs) == 4), None,
                                    f"rules.select:{sel.source}:{sel.data_tier}", sel.as_of))
            if len(sel.legs) == 4:
                c = sel.to_evaluation_candidate(inp.est_round_trip_costs_inr_per_lot)
                g.reasons.append(f"selected from stored chain: {sel.reason or sel.strikes}")
                if sel.status is not None:
                    g.reasons.append(f"selector: {sel.reason} (left to the leg-quote gate)")
            else:
                st = sel.status.value if sel.status else t.strikes.no_valid_status
                untraded = getattr(sel, "untraded_leg", None)
                if research is not None and untraded and research.require_traded_on_decision_session:
                    # R1: the rule's long strike exists but did not trade on the
                    # decision session — a liquidity failure, not a strike-rule one
                    st = research.untraded_leg_status
                    g.metrics.append(Metric(f"{untraded}_traded_on_decision_session", False, True, "eq", False,
                                            None, "nse_bhavcopy traded flag / volume (R1)", inp.session_date))
                fail(g, f"selector: {sel.reason}", status=st)
        elif c is None:
            fail(g, "no candidate legs and no stored chain to select from", unavailable=True)
        cand = c
        if c is not None:
            roles, problems = _legs_by_role(c)
            for pr in problems:
                fail(g, pr)
            if c.expiry != ctx.get("expiry"):
                fail(g, f"candidate expiry {c.expiry} is not the selected expiry {ctx.get('expiry')}")
            qs = {leg.qty for leg in c.legs}
            if len(qs) != 1:
                fail(g, f"leg quantities not 1:1 ({sorted(qs)})")
            if not problems:
                sp, lp, sc, lc = roles["short_put"], roles["long_put"], roles["short_call"], roles["long_call"]
                ctx["strikes"] = {"short_put": sp.strike, "long_put": lp.strike,
                                  "short_call": sc.strike, "long_call": lc.strike}
                if not (lp.strike < sp.strike < sc.strike < lc.strike):
                    fail(g, "strikes not ordered long put < short put < short call < long call")
                tgt = t.strikes.short_abs_delta_target
                tol = t.strikes.short_abs_delta_max_deviation
                for role, leg, sign in (("short_put", sp, -1), ("short_call", sc, 1)):
                    if leg.delta is None:
                        fail(g, f"{role} has no delta ({t.strikes.delta_convention})")
                        continue
                    dev = abs(abs(leg.delta) - tgt)
                    ok_sign = (leg.delta < 0) if sign < 0 else (leg.delta > 0)
                    check(g, Metric(f"{role}_abs_delta_deviation", dev, tol, "le", dev <= tol + _EPS and ok_sign,
                                    "delta", t.strikes.delta_convention, inp.data_ts_ist),
                          f"{role} delta {leg.delta} is {dev:.4f} from |{tgt}| (max {tol})"
                          + ("" if ok_sign else "; wrong sign"))
                # OTM against spot AND forward, and nearest OTM listed strike to the target
                from .select import SOURCE_DAILY, is_otm, nearest_otm_short, otm_bounds
                ec = chain.chains.get(c.expiry) if chain is not None else None
                fwd = ec.forward if ec is not None else None
                spot = inp.spot_at_decision
                lo, hi = otm_bounds(spot, fwd)
                for role, leg, ot in (("short_put", sp, "PE"), ("short_call", sc, "CE")):
                    if lo is None:
                        fail(g, f"{role}: spot/forward unavailable — OTM cannot be verified", unavailable=True)
                        continue
                    check(g, Metric(f"{role}_otm", leg.strike, lo if ot == "PE" else hi,
                                    "lt" if ot == "PE" else "gt", is_otm(ot, leg.strike, spot, fwd),
                                    "index_points", "spot_and_forward", inp.data_ts_ist),
                          f"{role} {leg.strike:g} is not OTM (spot {spot}, forward {fwd})")
                    if ec is None:
                        fail(g, f"{role}: no stored chain for {c.expiry} — cannot verify it is the nearest OTM "
                                f"strike to |Δ| {tgt}", unavailable=True)
                        continue
                    best, bdev, _ = nearest_otm_short(ec.rows, ot, spot, fwd, tgt,
                                                      require_daily_price=chain.source == SOURCE_DAILY)
                    want = best.strike if best is not None else None
                    check(g, Metric(f"{role}_is_nearest_to_delta_target", leg.strike, want, "eq",
                                    want is not None and abs(leg.strike - want) < _EPS, "index_points",
                                    t.strikes.short_selection, inp.data_ts_ist),
                          f"{role} {leg.strike:g} is not the nearest OTM listed strike to |Δ| {tgt} "
                          f"in the chain ({want})")
                if spot is None or not (spot > 0):
                    fail(g, "spot at decision unavailable: wing width cannot be set", unavailable=True)
                elif "step" not in ctx:
                    fail(g, "strike interval unavailable: wing width cannot be set", unavailable=True)
                else:
                    target = ceil_to_strike(t.wings.width_frac_of_spot * spot, ctx["step"])
                    ctx["wing_target"] = target
                    pw, cw = sp.strike - lp.strike, lc.strike - sc.strike
                    ctx["wing_actual"] = {"put": pw, "call": cw}
                    for side, w in (("put", pw), ("call", cw)):
                        check(g, Metric(f"{side}_wing_width", w, target, "ge", w >= target - _EPS, "index_points",
                                        t.wings.rounding, inp.data_ts_ist),
                              f"{side} wing {w} < required {target} (ceil {t.wings.width_frac_of_spot:.2%} × "
                              f"spot {spot} to {ctx['step']})")
                    if inp.listed_strikes:
                        ks = sorted(set(float(k) for k in inp.listed_strikes))
                        want_put = max((k for k in ks if k <= sp.strike - target + _EPS), default=None)
                        want_call = min((k for k in ks if k >= sc.strike + target - _EPS), default=None)
                        for side, have, want in (("put", lp.strike, want_put), ("call", lc.strike, want_call)):
                            check(g, Metric(f"long_{side}_is_nearest_listed", have, want, "eq",
                                            want is not None and abs(have - want) < _EPS, "index_points",
                                            t.wings.long_leg_rule, inp.data_ts_ist),
                                  f"long {side} {have} is not the nearest listed strike at least "
                                  f"{target} beyond the short ({want}); no substitution")
                    for role, leg in roles.items():
                        if inp.listed_strikes and float(leg.strike) not in {float(k) for k in inp.listed_strikes}:
                            fail(g, f"{role} strike {leg.strike} is not listed")
            ctx["legs"] = [asdict(leg) for leg in c.legs]

    # ---- 5..7 under DAILYRESEARCH (R1): traded closes + spread haircut
    def research_row(role: str, leg: LegQuote):
        ec_ = inp.chain.chains.get(cand.expiry) if (inp.chain is not None and cand is not None) else None
        return ec_.row(leg.strike, leg.opt_type) if ec_ is not None else None

    if research is not None:
        closes: dict[str, float] = {}
        if prereqs_ok("leg_quotes"):
            g = new("leg_quotes")
            for role, leg in roles.items():
                r_ = research_row(role, leg)
                c_ = r_.close if r_ is not None else None
                ok = c_ is not None and isinstance(c_, (int, float)) and math.isfinite(float(c_)) and c_ > 0
                if ok:
                    closes[role] = float(c_)
                check(g, Metric(f"{role}_close", c_, 0, "gt", ok, "index_points",
                                "nse_bhavcopy close (R1, DERIVED-EOD)", inp.session_date),
                      f"{role} {leg.strike:g}{leg.opt_type}: no bhavcopy row with a positive close on the decision "
                      f"session (R1)")
            if g.failed:
                g.status_on_fail = research.missing_price_status
        if prereqs_ok("liquidity"):
            g = new("liquidity")
            g.status_on_fail = research.untraded_leg_status
            for role, leg in roles.items():
                r_ = research_row(role, leg)
                vol = r_.volume if r_ is not None else None
                traded = bool(r_ is not None and r_.traded and vol is not None and vol > 0)
                check(g, Metric(f"{role}_traded_on_decision_session", vol, 0, "gt", traded, "contracts",
                                "nse_bhavcopy traded flag and volume (R1)", inp.session_date),
                      f"{role} {leg.strike:g}{leg.opt_type} did not trade on the decision session "
                      f"(traded={getattr(r_, 'traded', None)}, volume={vol}) (R1)")
                if role in closes:
                    h = research.haircut_pts(closes[role])
                    px = research.entry_price(leg.side, closes[role])
                    g.metrics.append(Metric(f"{role}_spread_haircut_pts", h, research.spread_haircut_frac_of_close,
                                            None, None, "index_points",
                                            f"max({research.spread_haircut_frac_of_close} x close, "
                                            f"{research.spread_haircut_min_pts}) against us (R1)", inp.session_date))
                    g.metrics.append(Metric(f"{role}_research_entry_price", px, None, None, None, "index_points",
                                            ("sell at close - haircut" if leg.side == "sell"
                                             else "buy at close + haircut") + " (R1, not execution-grade)",
                                            inp.session_date))
        if prereqs_ok("net_credit"):
            g = new("net_credit")
            gross = sum(research.entry_price(leg.side, closes[role]) * (1 if leg.side == "sell" else -1) * leg.qty
                        for role, leg in roles.items()) / max(1, roles["short_put"].qty)
            ctx["gross_credit_pts"] = gross
            lot = inp.lot_size or 0
            gross_inr = gross * lot * inp.multiplier
            g.metrics.append(Metric("gross_credit_pts", gross, None, None, None, "index_points_per_unit",
                                    "traded closes with the R1 spread haircut against us (DERIVED-EOD, "
                                    "not execution-grade)", inp.session_date))
            costs = cand.est_round_trip_costs_inr_per_lot if cand else None
            if costs is None:
                fail(g, "cost estimate unavailable: net credit after costs cannot be computed (I1)",
                     unavailable=True)
            elif not isinstance(costs, (int, float)) or not math.isfinite(costs) or costs < 0:
                fail(g, f"cost estimate {costs!r} is negative or not finite: net credit after costs cannot be "
                        f"computed (I1)", unavailable=True)
            else:
                net = gross_inr - costs
                ctx["net_credit_inr_per_lot"] = net
                check(g, Metric("net_credit_after_costs_inr_per_lot", net, 0, "gt", net > 0, "INR_per_lot",
                                t.entry.credit_cost_basis + " / " + t.cost_model_id, inp.session_date),
                      f"net credit after estimated costs ₹{net:,.2f}/lot is not positive")

    # ---- 5 leg_quotes
    if research is None and prereqs_ok("leg_quotes"):
        g = new("leg_quotes")
        for role, leg in roles.items():
            b, a = leg.bid, leg.ask
            if dq.require_bid_positive:
                check(g, Metric(f"{role}_bid", b, 0, "gt", b is not None and b > 0, "index_points",
                                "inputs.candidate", inp.data_ts_ist), f"{role} bid {b} is not > 0")
            if dq.require_ask_ge_bid:
                check(g, Metric(f"{role}_ask_ge_bid", a, b, "ge", a is not None and b is not None and a >= b,
                                "index_points", "inputs.candidate", inp.data_ts_ist),
                      f"{role} ask {a} < bid {b} or missing")
            if dq.require_valid_mid:
                mid = (a + b) / 2 if (a is not None and b is not None) else None
                check(g, Metric(f"{role}_mid", mid, 0, "gt", mid is not None and mid > 0, "index_points",
                                "inputs.candidate", inp.data_ts_ist), f"{role} has no valid mid")

    # ---- 6 liquidity
    if research is None and prereqs_ok("liquidity"):
        g = new("liquidity")
        for role, leg in roles.items():
            mid = (leg.ask + leg.bid) / 2
            spread = (leg.ask - leg.bid) / mid
            check(g, Metric(f"{role}_spread_frac_of_mid", spread, dq.max_spread_frac_of_mid, "le",
                            spread <= dq.max_spread_frac_of_mid + _EPS, "fraction", "inputs.candidate",
                            inp.data_ts_ist),
                  f"{role} spread {spread:.1%} of mid > {dq.max_spread_frac_of_mid:.0%}")
            depth = leg.bid_qty if leg.side == "sell" else leg.ask_qty
            if depth is None:
                g.metrics.append(Metric(f"{role}_depth", None, 0, "gt", None, "units", "unavailable (I3)",
                                        inp.data_ts_ist))
            else:
                check(g, Metric(f"{role}_depth", depth, 0, "gt", depth > 0, "units", dq.depth_check,
                                inp.data_ts_ist), f"{role} shows no quantity on the traded side")

    # ---- 7 net_credit
    if research is None and prereqs_ok("net_credit"):
        g = new("net_credit")
        gross = sum((leg.bid if leg.side == "sell" else -leg.ask) * leg.qty for leg in roles.values()) \
            / max(1, roles["short_put"].qty)
        ctx["gross_credit_pts"] = gross
        lot = inp.lot_size or 0
        gross_inr = gross * lot * inp.multiplier
        g.metrics.append(Metric("gross_credit_pts", gross, None, None, None, "index_points_per_unit",
                                "sell at bid, buy at ask", inp.data_ts_ist))
        costs = cand.est_round_trip_costs_inr_per_lot if cand else None
        if costs is None:
            fail(g, "cost estimate unavailable: net credit after costs cannot be computed (I1)",
                 unavailable=True)
        elif not isinstance(costs, (int, float)) or not math.isfinite(costs) or costs < 0:
            fail(g, f"cost estimate {costs!r} is negative or not finite: net credit after costs cannot be "
                    f"computed (I1)", unavailable=True)
        else:
            net = gross_inr - costs
            ctx["net_credit_inr_per_lot"] = net
            check(g, Metric("net_credit_after_costs_inr_per_lot", net, 0, "gt", net > 0, "INR_per_lot",
                            t.entry.credit_cost_basis + " / " + t.cost_model_id, inp.data_ts_ist),
                  f"net credit after estimated costs ₹{net:,.2f}/lot is not positive")

    # ---- 8 risk_budget
    if prereqs_ok("risk_budget"):
        g = new("risk_budget")
        if inp.equity_inr is None or not (inp.equity_inr > 0):
            fail(g, "equity at entry unavailable", unavailable=True)
        elif "wing_actual" not in ctx:
            fail(g, "wing widths unavailable", unavailable=True)
        elif (inp.open_risk_inr is None or not math.isfinite(inp.open_risk_inr)
              or inp.open_risk_inr < 0):
            g.metrics.append(Metric("open_risk_inr", inp.open_risk_inr, 0, "ge", False, "INR",
                                    t.sizing.aggregate_scope, dts))
            fail(g, f"aggregate open contractual risk {inp.open_risk_inr!r} is missing or invalid "
                    f"(I2): the {t.sizing.max_aggregate_open_risk_frac_equity:.1%} limit cannot be checked",
                 unavailable=True)
        else:
            ml = condor_max_loss_per_lot(ctx["wing_actual"]["put"], ctx["wing_actual"]["call"],
                                         ctx["gross_credit_pts"], inp.lot_size, inp.multiplier)
            rb = size_by_risk_budget(inp.equity_inr, ml, inp.open_risk_inr, t.sizing)
            g.metrics.extend([
                Metric("max_loss_per_lot_inr", ml, None, None, None, "INR", t.sizing.risk_measure, inp.data_ts_ist),
                Metric("per_trade_budget_inr", rb.per_trade_budget_inr, t.sizing.max_loss_per_trade_frac_equity,
                       None, None, "INR", t.sizing.equity_reference, dts),
                Metric("aggregate_remaining_inr", rb.aggregate_remaining_inr,
                       t.sizing.max_aggregate_open_risk_frac_equity, None, None, "INR", t.sizing.aggregate_scope, dts),
            ])
            check(g, Metric("lots", rb.lots, t.sizing.min_lots, "ge", rb.status is None, "lots",
                            t.sizing.lot_rounding, dts), rb.reason)
            if rb.status is None:
                ctx["lots"] = rb.lots
                g.reasons.append(rb.reason)

    # ---- 9..14 profile entry gates
    def forecast_gate(gate: str, f: Optional[ForecastInput], lo: float, hi: float, op: str,
                      thr: float, unit: str, label: str) -> None:
        if not has_gate(gate):
            return
        if not p.gate_enabled(gate):
            o = new(gate)
            o.state = DISABLED
            o.reasons.append(f"disabled by profile {p.profile_id} ({rv.kind})")
            return
        if not prereqs_ok(gate):
            return
        o = new(gate)
        why = forecast_quality(f, decision_ts=dts, session_date=inp.session_date, lo=lo, hi=hi,
                               require_calibrated=fq.require_calibrated, reject_look_ahead=fq.reject_look_ahead)
        if why:
            o.metrics.append(Metric(label, f.value if f else None, thr, op, None, unit,
                                    f"{f.source}:{f.model_id}" if f else "unavailable", f.as_of if f else None))
            fail(o, why, unavailable=True, status=fq.unavailable_status)
            return
        v = float(f.value)
        check(o, Metric(label, v, thr, op, compare(op, v, thr), unit, f"{f.source}:{f.model_id}", f.as_of),
              f"{label} {v:g} fails {op} {thr:g}")

    def short_strike_iv_premium_gate() -> None:
        """Version 4 (A16): mean(IV short put, IV short call) − RV forecast."""
        gate = "iv_premium"
        thr, op = p.iv_premium_min_volpts, cmp.iv_premium

        def informational() -> list[Metric]:
            # recorded on EVERY v4 outcome (also disabled / not_evaluated), so
            # the decision log always shows the measure and the ATM premium
            # the earlier versions gate on — informational, NOT gating
            atm = inp.iv_minus_forecast_rv_volpts
            atm_why = forecast_quality(atm, decision_ts=dts, session_date=inp.session_date,
                                       require_calibrated=fq.require_calibrated,
                                       reject_look_ahead=fq.reject_look_ahead)
            out = [Metric("iv_premium_measure", iv_measure, None, None, None, None,
                          "template.forecast_quality.iv_premium_measure (A16)", None),
                   Metric("atm_iv_minus_forecast_rv", None if atm_why else float(atm.value), thr, op, None,
                          "vol_points",
                          (f"{atm.source}:{atm.model_id}" if atm else "unavailable")
                          + " (informational, not gating" + (f"; unavailable: {atm_why}" if atm_why else "")
                          + ")", atm.as_of if atm else None)]
            if matched_clock:
                out.append(Metric("iv_premium_clock", fq.iv_premium_clock, None, None, None, None,
                                  "template.forecast_quality.iv_premium_clock (A17); RV horizon "
                                  f"{fq.iv_premium_rv_horizon}", None))
            return out

        if not has_gate(gate):
            return
        if not p.gate_enabled(gate):
            o = new(gate)
            o.state = DISABLED
            o.reasons.append(f"disabled by profile {p.profile_id} ({rv.kind})")
            o.metrics.extend(informational())
            return
        if not prereqs_ok(gate):
            outcomes[gate].metrics.extend(informational())
            return
        o = new(gate)
        s = inp.iv_premium_short_strikes
        unavailable: list[str] = []
        gating = Metric("iv_minus_forecast_rv", None, thr, op, None, "vol_points",
                        f"short_strikes_mean[{s.source if s else 'unavailable'}] − "
                        f"rv[{s.rv_forecast.model_id if s and s.rv_forecast else 'unavailable'}] (A16)",
                        None)
        o.metrics.append(gating)
        o.metrics.extend(informational())
        sp, sc = roles.get("short_put"), roles.get("short_call")
        if s is None:
            unavailable.append("short-strike IV premium input missing")
        else:
            if s.unavailable_reason:
                unavailable.append(s.unavailable_reason)
            if s.expiry != ctx.get("expiry"):
                unavailable.append(f"short-strike IVs are for expiry {s.expiry}, not the selected expiry "
                                   f"{ctx.get('expiry')}")
            if s.as_of is None or s.as_of.tzinfo is None:
                unavailable.append("short-strike IVs have no tz-aware as_of: look-ahead cannot be excluded")
            elif (s.as_of - dts).total_seconds() > dq.decision_lag_bound_s:
                unavailable.append(f"short-strike IVs observed {s.as_of.isoformat()}, "
                                   f"{(s.as_of - dts).total_seconds():.0f}s after the decision "
                                   f"(> {dq.decision_lag_bound_s}s): look-ahead")
            ec_ = inp.chain.chains.get(ctx.get("expiry")) if inp.chain is not None else None
            if (ec_ is not None and getattr(inp.chain, "source", None) == SOURCE_LIVE
                    and s.snapshot_id != ec_.snapshot_id):
                unavailable.append(f"short-strike IVs from snapshot {s.snapshot_id}, but the legs were selected "
                                   f"from snapshot {ec_.snapshot_id}")
        basis = s.strike_basis if s is not None else STRIKE_BASIS_SELECTED
        if basis not in (STRIKE_BASIS_SELECTED, STRIKE_BASIS_IV_SESSION_WINGS):
            unavailable.append(f"short-strike IVs: unknown strike basis {basis!r}")
        measured = {r_: (float(k), ot) for r_, k, ot in (s.measured_strikes if s is not None else ())}
        ivs: dict[str, Optional[float]] = {}
        for role, leg in (("short_put", sp), ("short_call", sc)):
            if basis == STRIKE_BASIS_SELECTED:
                at = (float(leg.strike), leg.opt_type) if leg is not None else None
                where = f" @ {at[0]:g}{at[1]}" if at else ""
            else:
                # daily: the IV session's own target-|delta| wing (not the
                # strike selected on D's closes, whose moneyness on the IV
                # session can differ a lot after a large move)
                at = measured.get(role)
                where = ((f" @ {at[0]:g}{at[1]} (IV-session target-|delta| wing" if at else
                          " @ none (no IV-session target-|delta| wing")
                         + (f"; traded short {leg.strike:g}{leg.opt_type})" if leg is not None else ")"))
            v = s.iv(*at) if (s is not None and at is not None and basis in
                              (STRIKE_BASIS_SELECTED, STRIKE_BASIS_IV_SESSION_WINGS)) else None
            ok = (v is not None and isinstance(v, (int, float)) and not isinstance(v, bool)
                  and math.isfinite(float(v)) and 0.0 < float(v) <= IV_MAX_VALID)
            ivs[role] = float(v) if ok else None
            o.metrics.append(Metric(f"{role}_iv", v, None, None, None, "vol_ann",
                                    (s.source if s else "unavailable") + where, s.as_of if s else None))
            if not ok:
                unavailable.append(f"{role} " + (f"{at[0]:g}{at[1]} " if at is not None else "")
                                   + f"IV {v!r} missing or invalid (no ATM fallback, A16)")
        rvf = s.rv_forecast if s is not None else None
        rv_why = forecast_quality(rvf, decision_ts=dts, session_date=inp.session_date, lo=0.0, hi=math.inf,
                                  require_calibrated=fq.require_calibrated, reject_look_ahead=fq.reject_look_ahead)
        o.metrics.append(Metric("forecast_rv", None if rv_why else float(rvf.value), None, None, None,
                                "vol_points", f"{rvf.source}:{rvf.model_id}" if rvf else "unavailable",
                                rvf.as_of if rvf else None))
        if rv_why:
            unavailable.append(f"RV forecast: {rv_why}")
        if unavailable:
            for why in unavailable:
                fail(o, why, unavailable=True, status=fq.unavailable_status)
            return
        mean_iv = (ivs["short_put"] + ivs["short_call"]) / 2.0
        o.metrics.append(Metric("short_strikes_mean_iv", mean_iv, None, None, None, "vol_ann",
                                "mean(short_put_iv, short_call_iv)", s.as_of))
        if matched_clock:
            session_matched_premium(o, gating, s, ivs, mean_iv, rvf, thr, op)
            return
        v = mean_iv * 100.0 - float(rvf.value)
        gating.value, gating.passed = v, compare(op, v, thr)
        gating.as_of = min(s.as_of, dts) if s.as_of is not None else dts
        if not gating.passed:
            fail(o, f"iv_minus_forecast_rv (short strikes) {v:g} fails {op} {thr:g}")
        else:
            o.reasons.append(f"short-strike IV {ivs['short_put']:.4f} / {ivs['short_call']:.4f} (mean "
                             f"{mean_iv:.4f}) − RV forecast {float(rvf.value):.4f} vol pts = {v:.4f} vol pts")

    def session_matched_premium(o: GateOutcome, gating: Metric, s: StrikeIVInput, ivs: dict, mean_iv: float,
                                rvf: ForecastInput, thr: float, op: str) -> None:
        """Version 5 (A17): premium = 100·mean(iv_k·sqrt(T_used·252/N)) − RV(D..X).
        Unavailable (never the raw trading-clock premium) without T_used / N."""
        tu, n = s.t_used_years, s.clock_n

        def num(x) -> bool:
            return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(float(x))

        info = dict(s.clock_info)
        o.metrics.append(Metric("t_used_x252", float(tu) * 252.0 if num(tu) else None, None, None, None,
                                "trading_weighted_day_units",
                                "T the IVs were solved with × 252 (" + str(info.get("t_used_source", "?")) + ")",
                                s.clock_as_of))
        o.metrics.append(Metric("n_session_units", float(n) if num(n) else None, None, None, None,
                                "close_to_close_return_units", s.clock_desc or "unavailable", s.clock_as_of))
        for k in ("h", "h_v4", "closed_days_to_expiry", "t_used_conformance"):
            if k in info:
                o.metrics.append(Metric(k, info[k], None, None, None, None, "informational (A17)", None))
        why = []
        if not num(tu) or float(tu) <= 0:
            why.append(f"T_used {tu!r} (the T the IV was solved with) missing or ≤ 0: the session-matched clock "
                       f"cannot be applied (no fallback, A17)")
        if not num(n) or float(n) <= 0:
            why.append(f"session units to settlement unavailable: {s.clock_desc or 'N missing'} (no fallback, A17)")
        rv4 = s.rv_forecast_v4_horizon
        raw = (mean_iv * 100.0 - float(rv4.value)) if (rv4 is not None and num(rv4.value)
                                                       and not rv4.unavailable_reason) else None
        o.metrics.append(Metric("iv_premium_raw_volpts", raw, None, None, None, "vol_points",
                                "raw trading-clock short-strike premium at v4's horizon D..E (v4 definition; "
                                "informational, not gating)", s.as_of))
        if why:
            o.metrics.append(Metric("iv_clock_factor", None, None, None, None, "ratio", "unavailable", None))
            for w in why:
                fail(o, w, unavailable=True, status=fq.unavailable_status)
            return
        factor = math.sqrt(float(tu) * 252.0 / float(n))
        m_put, m_call = ivs["short_put"] * factor, ivs["short_call"] * factor
        mean_m = (m_put + m_call) / 2.0
        o.metrics.extend([
            Metric("iv_clock_factor", factor, None, None, None, "ratio", "sqrt(T_used·252 / N) (A17)", s.clock_as_of),
            Metric("short_put_iv_matched", m_put, None, None, None, "vol_ann", "short_put_iv × factor", s.as_of),
            Metric("short_call_iv_matched", m_call, None, None, None, "vol_ann", "short_call_iv × factor", s.as_of),
            Metric("short_strikes_mean_iv_matched", mean_m, None, None, None, "vol_ann",
                   "mean of the matched short IVs", s.as_of),
        ])
        atm = s.atm_iv
        atm_ok = num(atm) and 0.0 < float(atm) <= IV_MAX_VALID
        o.metrics.append(Metric("atm_iv_minus_forecast_rv_matched",
                                (float(atm) * factor * 100.0 - float(rvf.value)) if atm_ok else None, thr, op, None,
                                "vol_points", "ATM IV × factor − gate RV forecast (informational, not gating)",
                                s.as_of))
        v = mean_m * 100.0 - float(rvf.value)
        gating.source = (f"short_strikes_mean × sqrt(T_used·252/N) [session-matched clock; {s.source}] − "
                         f"rv[{rvf.model_id}; {rvf.source}] (A17)")
        gating.value, gating.passed = v, compare(op, v, thr)
        gating.as_of = min(s.as_of, dts) if s.as_of is not None else dts
        if not gating.passed:
            fail(o, f"iv_minus_forecast_rv (short strikes, session-matched clock) {v:g} fails {op} {thr:g}")
        else:
            o.reasons.append(f"short-strike IV {ivs['short_put']:.4f} / {ivs['short_call']:.4f} × clock factor "
                             f"{factor:.6f} (mean {mean_m:.4f}) − RV forecast {float(rvf.value):.4f} vol pts = "
                             f"{v:.4f} vol pts")

    if iv_measure == "atm":
        forecast_gate("iv_premium", inp.iv_minus_forecast_rv_volpts, -math.inf, math.inf, cmp.iv_premium,
                      p.iv_premium_min_volpts, "vol_points", "iv_minus_forecast_rv")
    else:
        short_strike_iv_premium_gate()

    # adx15 is a feature, not a forecast
    if not has_gate("adx15"):
        pass
    elif not p.gate_enabled("adx15"):
        o = new("adx15"); o.state = DISABLED
        o.reasons.append(f"disabled by profile {p.profile_id} ({rv.kind})")
    else:
        o = new("adx15")
        f = inp.adx15
        if f is not None and f.unavailable_reason:
            o.metrics.append(Metric("adx14_15min", None, p.adx15_max, cmp.adx15, None, "index", f.source, f.as_of))
            fail(o, f.unavailable_reason + " (daily ADX is never substituted, A10)", unavailable=True,
                 status=fq.feature_unavailable_status)
        elif f is None or f.value is None or f.as_of is None:
            o.metrics.append(Metric("adx14_15min", None, p.adx15_max, cmp.adx15, None, "index",
                                    "unavailable", None))
            fail(o, "ADX(14) on 15-min bars unavailable (no 15-min bar source; daily ADX is never "
                    "substituted, A10)", unavailable=True, status=fq.feature_unavailable_status)
        elif f.as_of.tzinfo is None:
            fail(o, f"ADX as_of {f.as_of.isoformat()} is timezone-naive (must be tz-aware, compared in IST)",
                 unavailable=True, status=fq.feature_unavailable_status)
        elif fq.reject_look_ahead and f.as_of > dts:
            fail(o, f"ADX as_of {f.as_of.isoformat()} is after the decision (look-ahead)", unavailable=True,
                 status=fq.feature_unavailable_status)
        elif f.as_of.astimezone(_IST).date() != inp.session_date:
            fail(o, f"ADX as_of {f.as_of.isoformat()} is not on the decision session {inp.session_date} (stale)",
                 unavailable=True, status=fq.feature_unavailable_status)
        elif (dts - f.as_of).total_seconds() > ADX15_MAX_AGE_S:
            fail(o, f"ADX as_of {f.as_of.isoformat()} is {(dts - f.as_of).total_seconds() / 60:.1f} min old at "
                    f"the decision (max {ADX15_MAX_AGE_S // 60} min, one 15-min bar): stale",
                 unavailable=True, status=fq.feature_unavailable_status)
        elif not isinstance(f.value, (int, float)) or not math.isfinite(float(f.value)):
            fail(o, f"ADX {f.value!r} is not finite", unavailable=True, status=fq.feature_unavailable_status)
        elif not (0.0 <= float(f.value) <= 100.0):
            fail(o, f"ADX {f.value} outside [0, 100]", unavailable=True, status=fq.feature_unavailable_status)
        else:
            v = float(f.value)
            check(o, Metric("adx14_15min", v, p.adx15_max, cmp.adx15, compare(cmp.adx15, v, p.adx15_max),
                            "index", f.source, f.as_of), f"ADX(14, 15-min) {v:g} fails {cmp.adx15} {p.adx15_max:g}")

    forecast_gate("stress_probability", inp.stress_prob, 0.0, 1.0, cmp.stress_probability,
                  p.stress_prob_max, "probability",
                  f"stress_transition_prob_{t.stress_event.horizon_sessions}s")
    forecast_gate("touch_probability", inp.touch_prob, 0.0, 1.0, cmp.touch_probability,
                  p.touch_prob_max, "probability", "short_strike_touch_prob")

    if not has_gate("event_risk"):
        pass
    elif not p.gate_enabled("event_risk"):
        o = new("event_risk"); o.state = DISABLED
        o.reasons.append(f"disabled by profile {p.profile_id} ({rv.kind})")
    else:
        o = new("event_risk")
        ev = inp.events
        if ev is None or not ev.calendar_available:
            o.metrics.append(Metric("high_impact_events_in_window", None, p.event_window_sessions, "none_within",
                                    None, "sessions", "unavailable", None))
            fail(o, (ev.unavailable_reason if ev is not None and ev.unavailable_reason else
                     "event calendar unavailable"), unavailable=True)          # A5: REJECTED_EVENT_RISK
        elif ev.covered_through_offset is not None and ev.covered_through_offset < p.event_window_sessions:
            o.metrics.append(Metric("event_calendar_covered_through_offset", ev.covered_through_offset,
                                    p.event_window_sessions, "ge", False, "session_offsets", ev.source, ev.as_of))
            fail(o, ev.unavailable_reason or
                 (f"event calendar incomplete: complete through session offset {ev.covered_through_offset}, "
                  f"window needs 0..{p.event_window_sessions}"), unavailable=True)
        else:
            hits = sorted(x for x in ev.high_impact_session_offsets if 0 <= x <= p.event_window_sessions)
            check(o, Metric("high_impact_events_in_window", hits, p.event_window_sessions, "none_within",
                            not hits, "session_offsets", ev.source, ev.as_of),
                  f"high-impact event(s) at session offset(s) {hits} within {p.event_window_sessions}")

    forecast_gate("expected_value", inp.ev_net_inr, -math.inf, math.inf, cmp.expected_value, 0.0,
                  "INR_per_lot", "forecast_net_ev_after_costs")

    gates = [outcomes[name] for name in GATE_ORDER if name in outcomes]   # v5: absent gates left out
    first = next((gt for gt in gates if gt.failed), None)
    status = Status(first.status) if first else Status.APPROVED
    return EvaluationResult(
        rule_id=rv.rule_id, version=rv.version, content_hash=rv.content_hash,
        session_date=inp.session_date, decision_ts_ist=dts, data_ts_ist=inp.data_ts_ist,
        data_tier=inp.data_tier, status=status, first_failed_gate=first.gate if first else None,
        gates=gates, selected_expiry=ctx.get("expiry"), selected_dte=ctx.get("dte"),
        strikes=ctx.get("strikes", {}), wing_target_pts=ctx.get("wing_target"),
        wing_actual_pts=ctx.get("wing_actual", {}), lots=ctx.get("lots"),
        candidate_legs=ctx.get("legs"),
    )
