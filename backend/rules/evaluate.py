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
       than max_quote_age_s after it (I6: next quotes, no look-ahead); lot size known; strike
       interval = dated spec AND equal to that day's listed step (A3)
  4  strikes             REJECTED_NO_VALID_STRIKES                   2, 3
       validates a supplied candidate: 4 legs, equal 1:1 quantities, short
       |Δ| within 0.16 ± 0.03, wing ≥ ceil(1 % × spot) on the strike grid,
       long leg = nearest listed strike at least that far out.  STRIKE
       SELECTION ITSELF IS NOT HERE (step S2): with no candidate the gate is
       unavailable and reports REJECTED_NO_VALID_STRIKES.
  5  leg_quotes          REJECTED_DATA_QUALITY                       4
       bid > 0, ask ≥ bid, valid mid on every leg
  6  liquidity           REJECTED_LIQUIDITY                          5
       (ask − bid) ≤ 10 % of mid; depth > 0 on the traded side if present (I3)
  7  net_credit          REJECTED_NO_VALID_STRIKES (I1)              5
       sell at bid, buy at ask; credit × lot − round-trip cost estimate > 0
  8  risk_budget         REJECTED_RISK_BUDGET                        7
       whole lots within 0.5 % of equity per trade and 2 % aggregate
  9  iv_premium          REJECTED_IV_PREMIUM / _FORECAST_UNAVAILABLE 2
 10  adx15               REJECTED_ADX / _FEATURE_UNAVAILABLE (A10)   —
 11  stress_probability  REJECTED_STRESS_PROBABILITY / _FORECAST_UNAVAILABLE  —
 12  touch_probability   REJECTED_TOUCH_PROBABILITY / _FORECAST_UNAVAILABLE   4
 13  event_risk          REJECTED_EVENT_RISK ('event calendar unavailable', A5) —
 14  expected_value      REJECTED_EXPECTED_VALUE / _FORECAST_UNAVAILABLE      7

Gates 9–14 can be switched off by the profile (ablations); a disabled gate
records state "disabled" and never decides the status.  A gate whose
prerequisite did not pass records "not_evaluated".  Forecast inputs pass the
forecast-quality checks first (calibrated, as_of on the decision session and
not after the decision instant, value in range, I8); a failure there is
REJECTED_FORECAST_UNAVAILABLE.

Not built in this step (later steps feed these inputs): the strike
selector, ADX on 15-min bars, the RV / stress / touch / EV forecasts, the
event calendar and the dated cost model.  Until they exist the matching
gates are unavailable and say so.
"""
from __future__ import annotations

import datetime as dt
import json
import math
from dataclasses import asdict, dataclass, field
from typing import Any, Optional, Sequence

from backend.quant.contracts import ceil_to_strike, listed_strike_step

from .schema import DTERule, RuleVersion, SizingRule
from .status import Status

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


@dataclass(frozen=True)
class FeatureInput:
    value: Optional[float]
    as_of: Optional[dt.datetime]
    source: str = "feature"


@dataclass(frozen=True)
class EventWindowInput:
    calendar_available: bool
    high_impact_session_offsets: tuple[int, ...] = ()   # 0 = decision session (I5)
    source: str = "event_calendar"
    as_of: Optional[dt.datetime] = None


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
    if f.value is None or not isinstance(f.value, (int, float)) or not math.isfinite(float(f.value)):
        return "forecast value missing or not finite"
    if require_calibrated and not f.calibrated:
        return f"forecast model {f.model_id} is not calibrated"
    if f.as_of is None:
        return "forecast has no as_of"
    if reject_look_ahead and f.as_of > decision_ts:
        return f"forecast as_of {f.as_of.isoformat()} is after the decision instant (look-ahead)"
    if f.as_of.date() != session_date:
        return f"forecast as_of {f.as_of.isoformat()} is stale (not the decision session)"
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
    n_open = int(inp.open_positions_this_variant)
    check(g, Metric("open_positions_this_variant", n_open, t.concurrency.max_open_per_variant, "lt",
                    n_open < t.concurrency.max_open_per_variant, "positions", "inputs.open_positions_this_variant",
                    dts),
          f"{n_open} open position(s) for this variant; max {t.concurrency.max_open_per_variant} "
          f"(no averaging, pyramiding, rolling or adjusting)")

    # ---- 2 dte
    g = new("dte")
    if inp.listed_expiries is None:
        fail(g, "listed expiries unavailable", unavailable=True)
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
    if dq.require_exchange_stamp and inp.data_ts_ist is None:
        fail(g, "quotes have no exchange data timestamp (data_ts_ist)")
    if inp.data_ts_ist is not None:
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
            # stamped no later than decision + max_quote_age_s (the same 60 s
            # staleness bound, measured from the decision instant).  Evaluator
            # interpretation of the existing flag; the hashed version-1 config
            # is unchanged.
            data_local = inp.data_ts_ist.astimezone(dts.tzinfo)
            check(g, Metric("data_ts_on_session_date", data_local.date().isoformat(),
                            inp.session_date.isoformat(), "eq", data_local.date() == inp.session_date,
                            None, "inputs.data_ts_ist", inp.data_ts_ist),
                  f"quotes stamped {inp.data_ts_ist.isoformat()} are not on session date "
                  f"{inp.session_date} (I6)")
            lag = (inp.data_ts_ist - dts).total_seconds()
            check(g, Metric("data_ts_lag_after_decision_s", lag, dq.max_quote_age_s, "le",
                            lag <= dq.max_quote_age_s, "seconds", "inputs.data_ts_ist - decision_ts_ist",
                            inp.data_ts_ist),
                  f"quotes stamped {lag:.0f}s after the decision exceed {dq.max_quote_age_s}s: not the "
                  f"next executable quotes (I6, look-ahead)")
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

    def prereqs_ok(gate: str) -> bool:
        bad = [q for q in PREREQUISITES.get(gate, ()) if outcomes[q].state != PASSED]
        if bad:
            o = new(gate)
            o.state = NOT_EVALUATED
            o.reasons.append(f"not evaluated: prerequisite gate(s) {', '.join(bad)} did not pass")
            return False
        return True

    # ---- 4 strikes (validation of a supplied candidate; selection is S2)
    roles: dict[str, LegQuote] = {}
    if prereqs_ok("strikes"):
        g = new("strikes")
        c = inp.candidate
        if c is None:
            fail(g, "no candidate legs: strike selection is not available in this build (step S2)",
                 unavailable=True)
        else:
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
                spot = inp.spot_at_decision
                if spot is None or not (spot > 0):
                    fail(g, "spot at decision unavailable: wing width cannot be set", unavailable=True)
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

    # ---- 5 leg_quotes
    if prereqs_ok("leg_quotes"):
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
    if prereqs_ok("liquidity"):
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
    if prereqs_ok("net_credit"):
        g = new("net_credit")
        gross = sum((leg.bid if leg.side == "sell" else -leg.ask) * leg.qty for leg in roles.values()) \
            / max(1, roles["short_put"].qty)
        ctx["gross_credit_pts"] = gross
        lot = inp.lot_size or 0
        gross_inr = gross * lot * inp.multiplier
        g.metrics.append(Metric("gross_credit_pts", gross, None, None, None, "index_points_per_unit",
                                "sell at bid, buy at ask", inp.data_ts_ist))
        costs = inp.candidate.est_round_trip_costs_inr_per_lot if inp.candidate else None
        if costs is None:
            fail(g, "cost estimate unavailable: net credit after costs cannot be computed (I1)",
                 unavailable=True)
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
                                    f.source if f else "unavailable", f.as_of if f else None))
            fail(o, why, unavailable=True, status=fq.unavailable_status)
            return
        v = float(f.value)
        check(o, Metric(label, v, thr, op, compare(op, v, thr), unit, f"{f.source}:{f.model_id}", f.as_of),
              f"{label} {v:g} fails {op} {thr:g}")

    forecast_gate("iv_premium", inp.iv_minus_forecast_rv_volpts, -math.inf, math.inf, cmp.iv_premium,
                  p.iv_premium_min_volpts, "vol_points", "iv_minus_forecast_rv")

    # adx15 is a feature, not a forecast
    if not p.gate_enabled("adx15"):
        o = new("adx15"); o.state = DISABLED
        o.reasons.append(f"disabled by profile {p.profile_id} ({rv.kind})")
    else:
        o = new("adx15")
        f = inp.adx15
        if f is None or f.value is None or f.as_of is None:
            o.metrics.append(Metric("adx14_15min", None, p.adx15_max, cmp.adx15, None, "index",
                                    "unavailable", None))
            fail(o, "ADX(14) on 15-min bars unavailable (no 15-min bar source; daily ADX is never "
                    "substituted, A10)", unavailable=True, status=fq.feature_unavailable_status)
        elif fq.reject_look_ahead and f.as_of > dts:
            fail(o, f"ADX as_of {f.as_of.isoformat()} is after the decision (look-ahead)", unavailable=True,
                 status=fq.feature_unavailable_status)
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

    if not p.gate_enabled("event_risk"):
        o = new("event_risk"); o.state = DISABLED
        o.reasons.append(f"disabled by profile {p.profile_id} ({rv.kind})")
    else:
        o = new("event_risk")
        ev = inp.events
        if ev is None or not ev.calendar_available:
            o.metrics.append(Metric("high_impact_events_in_window", None, p.event_window_sessions, "none_within",
                                    None, "sessions", "unavailable", None))
            fail(o, "event calendar unavailable", unavailable=True)          # A5: REJECTED_EVENT_RISK
        else:
            hits = sorted(x for x in ev.high_impact_session_offsets if 0 <= x <= p.event_window_sessions)
            check(o, Metric("high_impact_events_in_window", hits, p.event_window_sessions, "none_within",
                            not hits, "session_offsets", ev.source, ev.as_of),
                  f"high-impact event(s) at session offset(s) {hits} within {p.event_window_sessions}")

    forecast_gate("expected_value", inp.ev_net_inr, -math.inf, math.inf, cmp.expected_value, 0.0,
                  "INR_per_lot", "forecast_net_ev_after_costs")

    gates = [outcomes[name] for name in GATE_ORDER]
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
