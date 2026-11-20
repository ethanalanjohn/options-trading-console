"""
rules/schema.py — immutable trading-rule definitions.

A *rule version* is the complete, frozen statement of one strategy variant:

  StrategyTemplate  everything the variants of a family share — instrument,
                    expiry (DTE) rule, strike/delta rule, wing rule, structure
                    and quantities, entry time and execution timing,
                    concurrency, sizing, exits (incl. the adverse-first
                    ordering and the emergency thresholds), data-quality and
                    forecast-quality gates, cost-model and execution ids and
                    the pinned delta convention.
  EntryProfile      ONLY the entry thresholds that distinguish RELAXED /
                    BALANCED / STRICT, plus which toggleable entry gates are
                    enabled (an ablation switches gates off; it never changes
                    a threshold).
  RuleVersion       (rule_id, version, kind, template, profile, assumptions)
                    → canonical JSON → sha256 `content_hash`.

Everything is a frozen dataclass; `build()` constructs one from a plain dict
(the TOML in rules/definitions/) and REFUSES unknown keys, missing keys and
wrong types, so a typo in a definition file fails at import instead of
silently falling back to a default.

Canonical JSON: `json.dumps(obj, sort_keys=True, separators=(",", ":"),
ensure_ascii=False, allow_nan=False)` of `to_plain(obj)` (dataclasses → dicts,
tuples → lists).  Python's float repr is the shortest round-tripping form and
is identical across processes and platforms, so the hash is stable.
`created_at` is metadata and is NOT part of the hash.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import math
import typing
from dataclasses import dataclass, field
from typing import Any, Optional

# Toggleable entry gates (an EntryProfile may switch these off; an ablation is
# exactly that).  The structural / data / risk gates in rules/evaluate.py are
# always on and cannot be disabled by a profile.
TOGGLEABLE_GATES: tuple[str, ...] = (
    "iv_premium", "adx15", "stress_probability", "touch_probability",
    "event_risk", "expected_value",
)
FORECAST_GATES: tuple[str, ...] = ("stress_probability", "touch_probability", "expected_value")
COMPARATORS = ("lt", "le", "gt", "ge")
KINDS = ("primary", "ablation")


class RuleDefinitionError(ValueError):
    """A definition is malformed (unknown/missing key, wrong type, bad value)."""


# ── generic strict builder ─────────────────────────────────────────────────────

def _check_type(value: Any, tp: Any, path: str) -> Any:
    origin = typing.get_origin(tp)
    args = typing.get_args(tp)
    if tp is Any:
        return value
    if origin is typing.Union:                       # Optional[X]
        if value is None and type(None) in args:
            return None
        inner = [a for a in args if a is not type(None)]
        if len(inner) == 1:
            return _check_type(value, inner[0], path)
        raise RuleDefinitionError(f"{path}: unsupported union {tp}")
    if origin is tuple:
        if not isinstance(value, (list, tuple)):
            raise RuleDefinitionError(f"{path}: expected a list, got {type(value).__name__}")
        elem = args[0] if args else Any
        return tuple(_check_type(v, elem, f"{path}[{i}]") for i, v in enumerate(value))
    if dataclasses.is_dataclass(tp):
        if isinstance(value, tp):
            return value
        if not isinstance(value, dict):
            raise RuleDefinitionError(f"{path}: expected a table, got {type(value).__name__}")
        return build(tp, value, path)
    if tp is bool:
        if not isinstance(value, bool):
            raise RuleDefinitionError(f"{path}: expected true/false, got {value!r}")
        return value
    if tp is int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise RuleDefinitionError(f"{path}: expected an integer, got {value!r}")
        return value
    if tp is float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise RuleDefinitionError(f"{path}: expected a number, got {value!r}")
        v = float(value)
        if not math.isfinite(v):
            raise RuleDefinitionError(f"{path}: must be finite, got {value!r}")
        return v
    if tp is str:
        if not isinstance(value, str) or not value:
            raise RuleDefinitionError(f"{path}: expected a non-empty string, got {value!r}")
        return value
    raise RuleDefinitionError(f"{path}: unsupported type {tp}")


def build(cls: type, data: dict, path: str = ""):
    """Construct dataclass `cls` from `data`, strictly."""
    path = path or cls.__name__
    hints = typing.get_type_hints(cls)
    fields = {f.name: f for f in dataclasses.fields(cls)}
    unknown = sorted(set(data) - set(fields))
    if unknown:
        raise RuleDefinitionError(f"{path}: unknown key(s) {unknown}")
    kwargs = {}
    for name, f in fields.items():
        if name in data:
            kwargs[name] = _check_type(data[name], hints[name], f"{path}.{name}")
        elif f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING:  # type: ignore[misc]
            raise RuleDefinitionError(f"{path}: missing key {name!r}")
    try:
        return cls(**kwargs)
    except RuleDefinitionError:
        raise
    except (TypeError, ValueError) as exc:
        raise RuleDefinitionError(f"{path}: {exc}") from exc


def _need(cond: bool, msg: str) -> None:
    if not cond:
        raise RuleDefinitionError(msg)


def _frac(v: float, name: str, *, allow_zero: bool = False) -> None:
    _need((0.0 <= v <= 1.0) if allow_zero else (0.0 < v <= 1.0),
          f"{name} must be in {'[0' if allow_zero else '(0'}, 1], got {v}")


# ── template parts ─────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class DTERule:
    target_calendar_days: int
    window_min_days: int
    window_max_days: int
    selection: str            # "closest_to_target"
    tie_break: str            # "later" | "earlier"
    day_count: str            # "calendar_days_from_decision_date"
    no_eligible_status: str   # "REJECTED_DTE"

    def __post_init__(self):
        _need(0 <= self.window_min_days <= self.target_calendar_days <= self.window_max_days,
              f"DTE window must contain the target: {self.window_min_days} ≤ "
              f"{self.target_calendar_days} ≤ {self.window_max_days}")
        _need(self.selection == "closest_to_target", f"unsupported DTE selection {self.selection!r}")
        _need(self.tie_break in ("later", "earlier"), f"unsupported DTE tie_break {self.tie_break!r}")
        _need(self.day_count == "calendar_days_from_decision_date",
              f"unsupported DTE day_count {self.day_count!r}")


@dataclass(frozen=True)
class StrikeRule:
    short_selection: str                  # "nearest_listed_otm_by_abs_delta"
    short_abs_delta_target: float
    short_abs_delta_max_deviation: float
    no_valid_status: str                  # "REJECTED_NO_VALID_STRIKES"
    delta_convention: str                 # pinned (A4)
    strike_interval_source: str           # A3
    strike_interval_mismatch_status: str  # "REJECTED_DATA_QUALITY"

    def __post_init__(self):
        _frac(self.short_abs_delta_target, "short_abs_delta_target")
        _need(0.0 <= self.short_abs_delta_max_deviation < self.short_abs_delta_target,
              "short_abs_delta_max_deviation must be in [0, target)")


@dataclass(frozen=True)
class WingRule:
    width_frac_of_spot: float             # 0.01 = 1.0 % × spot
    spot_reference: str                   # "spot_at_decision"
    rounding: str                         # "ceil_to_strike_interval"
    long_leg_rule: str                    # "nearest_listed_at_least_width_beyond_short"
    allow_substitution: bool

    def __post_init__(self):
        _frac(self.width_frac_of_spot, "width_frac_of_spot")
        _need(self.rounding == "ceil_to_strike_interval", f"unsupported wing rounding {self.rounding!r}")


@dataclass(frozen=True)
class Quantities:
    short_put: int
    long_put: int
    short_call: int
    long_call: int

    def __post_init__(self):
        q = (self.short_put, self.long_put, self.short_call, self.long_call)
        _need(all(x >= 1 for x in q), "every leg quantity must be ≥ 1")
        _need(len(set(q)) == 1, f"IRON_CONDOR_V1 requires equal 1:1 leg quantities, got {q}")


@dataclass(frozen=True)
class EntryRule:
    decision_time: str                    # "10:00:00"
    timezone: str                         # "Asia/Kolkata"
    frequency: str                        # "once_per_trading_session"
    execution_timing: str                 # "next_executable_quotes_after_decision"
    sell_at: str                          # "bid"
    buy_at: str                           # "ask"
    require_positive_net_credit_after_costs: bool
    credit_cost_basis: str                # I4

    def __post_init__(self):
        _need(len(self.decision_time) == 8 and self.decision_time[2] == ":" and self.decision_time[5] == ":",
              f"decision_time must be HH:MM:SS, got {self.decision_time!r}")
        _need(self.sell_at == "bid" and self.buy_at == "ask",
              "V1 executes sells at the bid and buys at the ask (no mid fills)")


@dataclass(frozen=True)
class ConcurrencyRule:
    max_open_per_variant: int
    already_open_status: str              # "REJECTED_ALREADY_OPEN"
    allow_averaging: bool
    allow_pyramiding: bool
    allow_rolling: bool
    allow_adjusting: bool

    def __post_init__(self):
        _need(self.max_open_per_variant >= 1, "max_open_per_variant must be ≥ 1")


@dataclass(frozen=True)
class SizingRule:
    risk_measure: str                     # "contractual_max_loss"
    max_loss_per_trade_frac_equity: float
    max_aggregate_open_risk_frac_equity: float
    equity_reference: str                 # "equity_at_entry"
    lot_rounding: str                     # "floor_whole_lots"
    min_lots: int
    aggregate_scope: str                  # I2
    over_budget_status: str               # "REJECTED_RISK_BUDGET"

    def __post_init__(self):
        _frac(self.max_loss_per_trade_frac_equity, "max_loss_per_trade_frac_equity")
        _frac(self.max_aggregate_open_risk_frac_equity, "max_aggregate_open_risk_frac_equity")
        _need(self.max_loss_per_trade_frac_equity <= self.max_aggregate_open_risk_frac_equity,
              "per-trade risk cannot exceed the aggregate limit")
        _need(self.lot_rounding == "floor_whole_lots", f"unsupported lot_rounding {self.lot_rounding!r}")
        _need(self.min_lots >= 1, "min_lots must be ≥ 1")


@dataclass(frozen=True)
class EmergencyRule:
    stress_horizon_sessions: int
    stress_prob_threshold: float          # ≥ → emergency reading
    touch_prob_threshold: float           # ≥ → emergency reading
    consecutive_readings: int
    reading_interval_min: int
    # Independently configured immediate-action threshold.  The user has not
    # set a value; None = the immediate rule is INACTIVE in this version.
    # Setting it is a rule change → a new version.
    extreme_stress_prob_threshold: Optional[float] = None
    extreme_touch_prob_threshold: Optional[float] = None

    def __post_init__(self):
        _frac(self.stress_prob_threshold, "stress_prob_threshold")
        _frac(self.touch_prob_threshold, "touch_prob_threshold")
        _need(self.consecutive_readings >= 1, "consecutive_readings must be ≥ 1")
        _need(self.reading_interval_min >= 1, "reading_interval_min must be ≥ 1")
        for name, v, base in (("extreme_stress_prob_threshold", self.extreme_stress_prob_threshold,
                               self.stress_prob_threshold),
                              ("extreme_touch_prob_threshold", self.extreme_touch_prob_threshold,
                               self.touch_prob_threshold)):
            if v is not None:
                _frac(v, name)
                _need(v >= base, f"{name} must be ≥ the consecutive-reading threshold")


@dataclass(frozen=True)
class ExitRules:
    profit_target_debit_frac_of_credit: float      # exit when liquidation debit ≤ this × initial net credit
    stop_a_debit_multiple_of_credit: float         # A1: liquidation debit ≥ this × initial gross net credit
    stop_b_loss_frac_of_max_loss: float            # mark-to-liquidation loss ≥ this × max contractual loss
    liquidation_pricing: str                       # "buy_back_shorts_at_ask_sell_longs_at_bid"
    time_exit_time: str                            # "15:00:00"
    time_exit_session: str                         # "last_trading_session_before_expiry"
    first_trigger_wins: bool
    unresolved_bar_rule: str                       # "adverse_first"
    simultaneous_priority: tuple[str, ...]         # adverse first
    emergency: EmergencyRule

    def __post_init__(self):
        _frac(self.profit_target_debit_frac_of_credit, "profit_target_debit_frac_of_credit")
        _need(self.stop_a_debit_multiple_of_credit > 1.0, "stop_a multiple must be > 1")
        _frac(self.stop_b_loss_frac_of_max_loss, "stop_b_loss_frac_of_max_loss")
        _need(self.unresolved_bar_rule == "adverse_first",
              "an unresolved bar that touches both target and stop must assume the stop first")
        names = set(self.simultaneous_priority)
        _need(names == {"emergency", "stop", "time", "profit_target"} and len(self.simultaneous_priority) == 4,
              f"simultaneous_priority must order emergency/stop/time/profit_target, got {self.simultaneous_priority}")
        _need(self.simultaneous_priority.index("stop") < self.simultaneous_priority.index("profit_target"),
              "adverse-first: stop must outrank profit_target")


# Field metadata for a field ADDED after versions were registered: the
# canonical JSON (and so every hash) omits the field while it holds this
# legacy default, so the versions defined before it existed keep their
# byte-identical canonical JSON and pinned hashes.  Any other value is hashed.
OMIT_IF_LEGACY_DEFAULT = "omit_from_canonical_json_if_legacy_default"


@dataclass(frozen=True)
class DataQualityRule:
    max_quote_age_s: int                  # A2 STALENESS: fetched_ts - data_ts (and, legacy, the decision lag)
    quote_age_source: str                 # A2
    require_exchange_stamp: bool
    require_quotes_at_or_after_decision: bool   # I6 (next executable quotes)
    require_bid_positive: bool
    require_ask_ge_bid: bool
    require_valid_mid: bool
    data_quality_status: str              # "REJECTED_DATA_QUALITY"
    max_spread_frac_of_mid: float         # liquidity
    depth_check: str                      # I3 "positive_at_trade_side_if_available"
    liquidity_status: str                 # "REJECTED_LIQUIDITY"
    stale_snapshot_handling: str          # A13
    # Version 6 (A18, 2026-11-20): the I6 DECISION-LAG bound — how long after
    # the decision the first quotes may be exchange-stamped (data_ts - decision,
    # snapshot captured/data lag, strike / ATM IV as_of lag).  None (legacy
    # default, v1-v5) = the same bound as max_quote_age_s, omitted from the
    # canonical JSON so every earlier hash is unchanged.
    max_decision_lag_s: Optional[int] = field(default=None, metadata={OMIT_IF_LEGACY_DEFAULT: True})

    def __post_init__(self):
        _need(self.max_quote_age_s > 0, "max_quote_age_s must be > 0")
        _need(self.max_decision_lag_s is None or self.max_decision_lag_s > 0,
              "max_decision_lag_s must be > 0 when set")
        _frac(self.max_spread_frac_of_mid, "max_spread_frac_of_mid")

    @property
    def decision_lag_bound_s(self) -> int:
        """I6 upper bound (seconds after the decision) for the quotes a
        decision may use: max_decision_lag_s when set (v6+), otherwise
        max_quote_age_s (v1-v5, where one 60 s bound served both)."""
        return self.max_quote_age_s if self.max_decision_lag_s is None else self.max_decision_lag_s


IV_MEASURE_ATM = "atm"
IV_MEASURE_SHORT_STRIKES_MEAN = "short_strikes_mean"
IV_PREMIUM_MEASURES: tuple[str, ...] = (IV_MEASURE_ATM, IV_MEASURE_SHORT_STRIKES_MEAN)

# Version 5 (A17, 2026-11-18): the clock on which the iv_premium gate compares
# the implied vol with the RV forecast, and the horizon of that gate's RV term.
IV_CLOCK_TRADING_WEIGHTED_RAW = "trading_weighted_raw"   # v1-v4: stored IV as solved (legacy default)
IV_CLOCK_SESSION_MATCHED = "session_matched"             # v5: IV rescaled to per-return units (A17)
IV_PREMIUM_CLOCKS: tuple[str, ...] = (IV_CLOCK_TRADING_WEIGHTED_RAW, IV_CLOCK_SESSION_MATCHED)
IV_RV_HORIZON_TIME_EXIT = "decision_to_time_exit"        # v1-v4: sessions D..E (legacy default)
IV_RV_HORIZON_EXPIRY = "decision_to_expiry"              # v5: sessions D..X (A17)
IV_PREMIUM_RV_HORIZONS: tuple[str, ...] = (IV_RV_HORIZON_TIME_EXIT, IV_RV_HORIZON_EXPIRY)

@dataclass(frozen=True)
class ForecastQualityRule:
    require_calibrated: bool
    reject_look_ahead: bool               # forecast as_of after the decision → unavailable
    staleness: str                        # "as_of_on_decision_session"
    range_check: bool
    unavailable_status: str               # "REJECTED_FORECAST_UNAVAILABLE"
    feature_unavailable_status: str       # "REJECTED_FEATURE_UNAVAILABLE"
    # Which implied vol the iv_premium gate compares with the RV forecast
    # (version 4, A16, 2026-11-12):
    #   "atm"                 ATM IV of the selected expiry (versions 1-3; the
    #                         legacy default, omitted from their canonical JSON)
    #   "short_strikes_mean"  mean IV of the two SELECTED short strikes (the
    #                         ~16-delta wings the condor sells), from the same
    #                         decision snapshot / session the legs came from;
    #                         needs the strikes gate to have passed
    iv_premium_measure: str = field(default=IV_MEASURE_ATM, metadata={OMIT_IF_LEGACY_DEFAULT: True})
    # Version 5 (A17, 2026-11-18):
    #   iv_premium_clock      "trading_weighted_raw" (v1-v4, legacy default, omitted
    #                         from their canonical JSON): the stored IV as solved on
    #                         the trading_weighted_252 clock.  "session_matched"
    #                         (v5): IV × sqrt(T_used·252 / N), N = close-to-close
    #                         return units from the IV's as_of to settlement, so the
    #                         implied variance is on the RV forecast's per-return clock.
    #   iv_premium_rv_horizon "decision_to_time_exit" (v1-v4, legacy default):
    #                         h = sessions D..E.  "decision_to_expiry" (v5):
    #                         h = return dates D..X.  Governs ONLY the RV term of
    #                         the iv_premium gate (never the S7 inputs / marks).
    iv_premium_clock: str = field(default=IV_CLOCK_TRADING_WEIGHTED_RAW, metadata={OMIT_IF_LEGACY_DEFAULT: True})
    iv_premium_rv_horizon: str = field(default=IV_RV_HORIZON_TIME_EXIT, metadata={OMIT_IF_LEGACY_DEFAULT: True})

    def __post_init__(self):
        _need(self.iv_premium_measure in IV_PREMIUM_MEASURES,
              f"iv_premium_measure must be one of {IV_PREMIUM_MEASURES}, got {self.iv_premium_measure!r}")
        _need(self.iv_premium_clock in IV_PREMIUM_CLOCKS,
              f"iv_premium_clock must be one of {IV_PREMIUM_CLOCKS}, got {self.iv_premium_clock!r}")
        _need(self.iv_premium_rv_horizon in IV_PREMIUM_RV_HORIZONS,
              f"iv_premium_rv_horizon must be one of {IV_PREMIUM_RV_HORIZONS}, got {self.iv_premium_rv_horizon!r}")
        _need(self.iv_premium_clock != IV_CLOCK_SESSION_MATCHED or self.iv_premium_measure == IV_MEASURE_SHORT_STRIKES_MEAN,
              "the session_matched IV clock is defined for the short_strikes_mean measure only (A17)")


@dataclass(frozen=True)
class GateComparators:
    """How each profile threshold is compared (identical for every profile)."""
    iv_premium: str          # value ≥ iv_premium_min_volpts
    adx15: str               # value <  adx15_max
    stress_probability: str  # value <  stress_prob_max
    touch_probability: str   # value ≤ touch_prob_max
    expected_value: str      # value >  0

    def __post_init__(self):
        for f in dataclasses.fields(self):
            _need(getattr(self, f.name) in COMPARATORS, f"comparator {f.name} must be one of {COMPARATORS}")


@dataclass(frozen=True)
class StressEventDefinition:
    status: str                           # "DRAFT_PENDING_USER_APPROVAL" (A6)
    horizon_sessions: int
    vix_close_to_close_rise_frac: float
    return_sigma_multiple: float
    return_sigma_lookback_sessions: int
    combine: str                          # "or"
    text: str

    def __post_init__(self):
        _need(self.horizon_sessions >= 1, "horizon_sessions must be ≥ 1")
        _need(self.combine in ("or", "and"), "combine must be 'or' or 'and'")


@dataclass(frozen=True)
class StrategyTemplate:
    template_id: str
    family: str
    instrument: str
    structure: str
    holding_horizon: str                  # "entry_to_time_exit"
    dte: DTERule
    strikes: StrikeRule
    wings: WingRule
    quantities: Quantities
    entry: EntryRule
    concurrency: ConcurrencyRule
    sizing: SizingRule
    exits: ExitRules
    data_quality: DataQualityRule
    forecast_quality: ForecastQualityRule
    comparators: GateComparators
    stress_event: StressEventDefinition
    cost_model_id: str
    execution_assumptions_id: str
    # Version 5 (A17, 2026-11-18): the toggleable entry gates this template's
    # rule HAS.  A gate not listed is absent from the rule (never evaluated,
    # never recorded) — not "unavailable" and not "disabled".  Legacy default
    # = every toggleable gate (v1-v4), omitted from their canonical JSON.
    entry_gates: tuple[str, ...] = field(default=TOGGLEABLE_GATES, metadata={OMIT_IF_LEGACY_DEFAULT: True})

    def __post_init__(self):
        _need(self.structure == "iron_condor", f"unsupported structure {self.structure!r}")
        bad = [g for g in self.entry_gates if g not in TOGGLEABLE_GATES]
        _need(bool(self.entry_gates) and not bad,
              f"{self.template_id}: entry_gates must be a non-empty subset of {TOGGLEABLE_GATES}, got "
              f"{list(self.entry_gates)}")
        _need(len(set(self.entry_gates)) == len(self.entry_gates), f"{self.template_id}: entry_gates has duplicates")
        # canonical order, so the hash does not depend on how the file lists them
        object.__setattr__(self, "entry_gates", tuple(g for g in TOGGLEABLE_GATES if g in self.entry_gates))
        from .status import is_valid_status

        def walk(obj: Any, path: str) -> None:
            if isinstance(obj, dict):
                for k, v in obj.items():
                    if k.endswith("_status") and k != "stale_snapshot_handling":
                        _need(isinstance(v, str) and is_valid_status(v), f"{path}.{k}: unknown status {v!r}")
                    walk(v, f"{path}.{k}")
        walk(to_plain(self), self.template_id)


@dataclass(frozen=True)
class EntryProfile:
    profile_id: str
    name: str                             # RELAXED | BALANCED | STRICT (+ ablation suffix)
    iv_premium_min_volpts: float
    adx15_max: float
    stress_prob_max: float
    touch_prob_max: float
    event_window_sessions: int
    require_positive_ev: bool
    enabled_gates: tuple[str, ...]

    def __post_init__(self):
        _need(0.0 < self.adx15_max <= 100.0, "adx15_max must be in (0, 100]")
        _frac(self.stress_prob_max, "stress_prob_max")
        _frac(self.touch_prob_max, "touch_prob_max")
        _need(self.event_window_sessions >= 0, "event_window_sessions must be ≥ 0")
        bad = [g for g in self.enabled_gates if g not in TOGGLEABLE_GATES]
        _need(not bad, f"unknown gate(s) {bad}; toggleable gates are {TOGGLEABLE_GATES}")
        _need(len(set(self.enabled_gates)) == len(self.enabled_gates), "enabled_gates has duplicates")
        _need(self.require_positive_ev == ("expected_value" in self.enabled_gates),
              "require_positive_ev must be true exactly when the expected_value gate is enabled")
        # canonical order, so the hash does not depend on how the file lists them
        object.__setattr__(self, "enabled_gates",
                           tuple(g for g in TOGGLEABLE_GATES if g in self.enabled_gates))

    def gate_enabled(self, gate: str) -> bool:
        return gate in self.enabled_gates

    # the fields that are thresholds (what the profiles may differ in)
    THRESHOLD_FIELDS: typing.ClassVar[tuple[str, ...]] = (
        "iv_premium_min_volpts", "adx15_max", "stress_prob_max", "touch_prob_max",
        "event_window_sessions", "require_positive_ev",
    )


ASSUMPTION_STATUSES: tuple[str, ...] = (
    "ACCEPTED_DEFAULT", "DRAFT_PENDING_USER_APPROVAL", "PROPOSED_IMPLEMENTATION_CHOICE",
    # research-family assumptions (DAILYRESEARCH): proposed for a research
    # study only, never part of a primary rule, awaiting the user's decision
    "PROPOSED_RESEARCH_ASSUMPTION_PENDING_USER",
)


@dataclass(frozen=True)
class Assumption:
    id: str
    title: str
    decision: str
    status: str               # one of ASSUMPTION_STATUSES

    def __post_init__(self):
        _need(self.status in ASSUMPTION_STATUSES, f"assumption {self.id}: unknown status {self.status!r}")


# ── research regime (DAILYRESEARCH family; never on a primary) ────────────────

RESEARCH_EVENT_TYPES_ALLOWED: tuple[str, ...] = ("UNION_BUDGET", "IN_ELECTION_RESULT")


@dataclass(frozen=True)
class DailyResearchRegime:
    """The documented, hashed differences of a daily-tier RESEARCH rule version
    from its primary (R1–R3).  The template is NOT changed (same template hash);
    these fields replace, for data tier `applies_to_data_tier` only, the
    template's quote-based data-quality / liquidity checks and the event-gate
    coverage rule for the listed event types."""
    regime_id: str
    family_suffix: str                         # "DAILYRESEARCH"
    applies_to_data_tier: str                  # "TIER_B_DAILY"
    result_label: str                          # "DERIVED-EOD"
    result_note: str                           # "not execution-grade"
    # R1 — tier-specific data quality / pricing
    data_quality_rule: str                     # "every_leg_traded_on_decision_and_execution_session"
    require_traded_on_decision_session: bool
    require_traded_on_execution_session: bool
    price_basis: str                           # "traded_close"
    spread_haircut_frac_of_close: float        # per leg, against us
    spread_haircut_min_pts: float              # per leg floor (index points)
    haircut_application: str                   # "against_us_on_entry_and_exit"
    untraded_leg_status: str                   # status when a leg did not trade
    missing_price_status: str                  # status when a leg has no row / no positive close
    # R2 — gates switched off (also reflected in the profile's enabled_gates)
    disabled_gates: tuple[str, ...]
    # R3 — event coverage rule, this family only
    event_year_complete_types: tuple[str, ...]
    event_year_complete_basis: str
    assumption_ids: tuple[str, ...]            # the R* assumptions that document this regime

    def __post_init__(self):
        from .status import is_valid_status
        _need(self.applies_to_data_tier == "TIER_B_DAILY",
              f"research regime {self.regime_id}: only TIER_B_DAILY is supported")
        _need(0.0 <= self.spread_haircut_frac_of_close < 1.0, "spread_haircut_frac_of_close must be in [0, 1)")
        _need(self.spread_haircut_min_pts >= 0.0, "spread_haircut_min_pts must be ≥ 0")
        _need(self.price_basis == "traded_close", f"unsupported price_basis {self.price_basis!r}")
        _need(self.haircut_application == "against_us_on_entry_and_exit",
              f"unsupported haircut_application {self.haircut_application!r}")
        for name in ("untraded_leg_status", "missing_price_status"):
            v = getattr(self, name)
            _need(is_valid_status(v), f"{name}: unknown status {v!r}")
        bad = [g for g in self.disabled_gates if g not in TOGGLEABLE_GATES]
        _need(self.disabled_gates and not bad, f"research disabled_gates invalid: {list(self.disabled_gates)}")
        badt = [t for t in self.event_year_complete_types if t not in RESEARCH_EVENT_TYPES_ALLOWED]
        _need(not badt, f"event_year_complete_types may only name {RESEARCH_EVENT_TYPES_ALLOWED}, got {badt}")
        _need(len(self.assumption_ids) > 0, "a research regime must name the assumptions that document it")

    def haircut_pts(self, close: float) -> float:
        """Per-leg spread haircut in index points for a traded close."""
        return max(self.spread_haircut_frac_of_close * float(close), self.spread_haircut_min_pts)

    def entry_price(self, side: str, close: float) -> float:
        """Sell legs receive close − h, buy legs pay close + h (never < 0)."""
        h = self.haircut_pts(close)
        return max(0.0, float(close) - h) if side == "sell" else float(close) + h

    def exit_price(self, role_is_short: bool, close: float) -> float:
        """Closing: shorts are bought back at close + h, longs sold at close − h (never < 0)."""
        h = self.haircut_pts(close)
        return float(close) + h if role_is_short else max(0.0, float(close) - h)


# ── canonical JSON / hashing ───────────────────────────────────────────────────

def _omitted(f: dataclasses.Field, value: Any) -> bool:
    """A field added after registration, still at its legacy default (see
    OMIT_IF_LEGACY_DEFAULT): left out of the canonical JSON."""
    return bool(f.metadata.get(OMIT_IF_LEGACY_DEFAULT)) and value == f.default


def to_plain(obj: Any, *, include_defaults: bool = False) -> Any:
    """Plain dicts / lists of a definition — what is hashed.  Fields marked
    OMIT_IF_LEGACY_DEFAULT are left out while at their legacy default, unless
    `include_defaults` (display / diff only; never for hashing)."""
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: to_plain(getattr(obj, f.name), include_defaults=include_defaults)
                for f in dataclasses.fields(obj)
                if include_defaults or not _omitted(f, getattr(obj, f.name))}
    if isinstance(obj, (list, tuple)):
        return [to_plain(x, include_defaults=include_defaults) for x in obj]
    if isinstance(obj, dict):
        return {str(k): to_plain(v, include_defaults=include_defaults) for k, v in obj.items()}
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise RuleDefinitionError("non-finite float in a rule definition")
        return obj
    return obj


def canonical_json(obj: Any) -> str:
    return json.dumps(to_plain(obj), sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False)


def sha256_of(obj: Any) -> str:
    return hashlib.sha256(canonical_json(obj).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class RuleVersion:
    rule_id: str
    version: int
    kind: str                             # primary | ablation
    ablation_of: Optional[str]            # rule_id of the primary it ablates
    description: str
    template: StrategyTemplate
    profile: EntryProfile
    assumptions: tuple[Assumption, ...]
    created_at: str                       # definition date (metadata, not hashed)
    # DAILYRESEARCH family only (None for every primary / ablation).  Stored
    # as kind "ablation" (the rule_version CHECK allows primary|ablation only)
    # with ablation_of = the primary; `research` is what makes it a separate
    # research family.  Hashed ONLY when set, so every existing hash is unchanged.
    research: Optional[DailyResearchRegime] = None

    def __post_init__(self):
        _need(self.version >= 1, "version must be ≥ 1")
        _need(self.kind in KINDS, f"kind must be one of {KINDS}")
        _need((self.kind == "ablation") == (self.ablation_of is not None),
              "an ablation names the primary it ablates (ablation_of); a primary does not")
        tg = self.template.entry_gates
        if self.kind == "primary":
            # v1-v4: the profile enables all six gates = the template's six.
            # v5 (A17): the template has three; the reused P1 profile enables
            # all six, and the three the template lacks are ABSENT (the
            # profile's stress / touch / EV values are inert, see gates).
            _need(set(tg) <= set(self.profile.enabled_gates),
                  f"{self.rule_id}: a primary rule must enable every entry gate of its template")
            _need(self.research is None, f"{self.rule_id}: a primary rule cannot carry a research regime")
        ids = [a.id for a in self.assumptions]
        _need(len(ids) == len(set(ids)), "duplicate assumption ids")
        if self.research is not None:
            r = self.research
            _need(self.rule_id.endswith("_" + r.family_suffix),
                  f"{self.rule_id}: a research rule_id must end with _{r.family_suffix}")
            _need(set(self.disabled_gates) == set(r.disabled_gates),
                  f"{self.rule_id}: profile gates off {list(self.disabled_gates)} != research regime "
                  f"{list(r.disabled_gates)}")
            missing = [a for a in r.assumption_ids if a not in ids]
            _need(not missing, f"{self.rule_id}: research assumptions {missing} not attached")

    @property
    def is_research(self) -> bool:
        return self.research is not None

    # what is hashed: everything that defines behaviour, nothing that is metadata
    def payload(self) -> dict:
        out = {
            "rule_id": self.rule_id,
            "version": self.version,
            "kind": self.kind,
            "ablation_of": self.ablation_of,
            "description": self.description,
            "template": to_plain(self.template),
            "profile": to_plain(self.profile),
            "assumptions": to_plain(self.assumptions),
        }
        if self.research is not None:              # absent key for every pre-existing version
            out["research"] = to_plain(self.research)
        return out

    @property
    def canonical_json(self) -> str:
        return canonical_json(self.payload())

    @property
    def content_hash(self) -> str:
        return hashlib.sha256(self.canonical_json.encode("utf-8")).hexdigest()

    @property
    def template_hash(self) -> str:
        return sha256_of(self.template)

    @property
    def profile_hash(self) -> str:
        return sha256_of(self.profile)

    @property
    def disabled_gates(self) -> tuple[str, ...]:
        """Gates the template HAS that this profile switches off (v1-v4: of all
        six; v5: of template.entry_gates — an absent gate is not 'disabled')."""
        return tuple(g for g in self.template.entry_gates if g not in self.profile.enabled_gates)

    @property
    def gates(self) -> tuple[str, ...]:
        """The toggleable entry gates this rule version EVALUATES: the
        template's entry_gates that the profile enables (v1-v4: the profile's
        enabled_gates; v5: never stress / touch / EV)."""
        return tuple(g for g in self.template.entry_gates if g in self.profile.enabled_gates)

    @property
    def absent_gates(self) -> tuple[str, ...]:
        """Toggleable gates that are not part of this rule at all (v5, A17)."""
        return tuple(g for g in TOGGLEABLE_GATES if g not in self.template.entry_gates)

    def summary(self) -> dict:
        return {
            "rule_id": self.rule_id, "version": self.version, "kind": self.kind,
            "ablation_of": self.ablation_of, "description": self.description,
            "content_hash": self.content_hash, "template_id": self.template.template_id,
            "template_hash": self.template_hash, "profile_id": self.profile.profile_id,
            "profile_hash": self.profile_hash, "disabled_gates": list(self.disabled_gates),
            "created_at": self.created_at,
            **({"research_family": self.research.family_suffix, "research_regime": self.research.regime_id}
               if self.research is not None else {}),
        }

    def full(self) -> dict:
        out = self.summary()
        out.update({"template": to_plain(self.template), "profile": to_plain(self.profile),
                    "assumptions": to_plain(self.assumptions)})
        if self.research is not None:
            out["research"] = to_plain(self.research)
        return out
