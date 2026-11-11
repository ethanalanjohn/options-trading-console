"""
quant/definitions.py — the one place a volatility metric is defined.

Two things live here:

1. The REGISTRY: a `MetricDefinition` for every number the app shows or
   stores (formula, inputs, window, annualisation, units, horizon, where it
   is computed).  `GET /api/definitions` serves it verbatim and the frontend
   uses it for the ⓘ tooltips, so a label on screen can never drift from the
   code that produced the number.

2. The canonical formulas that more than one caller needs.  Every place
   that used to re-derive "VRP in vol points", "expected move", or
   "probability of profit" with its own convention now calls the function
   here.  Change a convention in one spot and every route, scorer and
   classifier moves together.

Naming note — what the app calls "VRP" (column `vrp`) is `iv_atm − rv_20`:
an implied-minus-realised *volatility* spread in decimal vol.  It is NOT the
variance risk premium (implied variance − expected realised variance).  The
labels below say "IV−RV spread" for that reason; see
docs/VOLATILITY_METHODOLOGY.md.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field, asdict
from typing import Optional

DEFINITIONS_VERSION = "1.3.0"

# Conventions shared by every definition below.
_RV_BASIS = "252 trading days"
_VIX_BASIS = "365 calendar days (India VIX is quoted on calendar time)"
_B76_BASIS = "weighted trading time: (trading days + 0.45 × non-trading days) / 252"


@dataclass(frozen=True)
class MetricDefinition:
    name: str              # column / API key
    label: str             # what the UI should call it
    formula: str           # human-readable formula
    inputs: tuple          # upstream fields it is built from
    window: str            # look-back / sample used
    annualisation: str     # time basis, or "n/a"
    units: str             # units of the stored value
    horizon: str           # what forward horizon the number speaks to
    source_module: str     # where the number is computed
    version: str = DEFINITIONS_VERSION
    notes: str = ""        # sign conventions, caveats

    def to_dict(self) -> dict:
        d = asdict(self)
        d["inputs"] = list(self.inputs)
        return d


def _d(**kw) -> MetricDefinition:
    kw.setdefault("version", DEFINITIONS_VERSION)
    kw["inputs"] = tuple(kw.get("inputs", ()))
    return MetricDefinition(**kw)


# ── the registry ──────────────────────────────────────────────────────────────

_DEFS: list[MetricDefinition] = [
    # ── implied volatility ──────────────────────────────────────────────────
    _d(name="iv_atm", label="ATM implied vol",
       formula="mean(iv_own CE, iv_own PE) at the strike nearest the forward; "
               "iv_own = Black-76 implied vol of the quote mid with T = dte_eff",
       inputs=("chain_row.iv_own", "chain_snapshot.forward"),
       window="current snapshot",
       annualisation=_B76_BASIS,
       units="decimal annualised vol (0.17 = 17%)",
       horizon="to the snapshot's expiry",
       source_module="backend.quant.features._atm_iv"),
    _d(name="iv_rank", label="IV rank",
       formula="(iv_atm − min(window ∪ today)) / (max(window ∪ today) − min) × 100",
       inputs=("iv_atm", "feature_snapshot.iv_atm history"),
       window="last 252 prior trading days, one value per day, same tenor series "
              "(dte_cal ≤ 12 vs > 12); needs ≥ 10 days",
       annualisation="n/a",
       units="0–100",
       horizon="n/a",
       source_module="backend.quant.features.compute_features",
       notes="Today's value is included in the range so the rank is always 0–100."),
    _d(name="iv_percentile", label="IV percentile",
       formula="100 × share of window days with iv_atm below today's iv_atm",
       inputs=("iv_atm", "feature_snapshot.iv_atm history"),
       window="last 252 prior trading days, one value per day, same tenor series; needs ≥ 10 days",
       annualisation="n/a",
       units="0–100",
       horizon="n/a",
       source_module="backend.quant.features.compute_features"),
    _d(name="india_vix", label="India VIX",
       formula="exchange-published India VIX (30-day model-free implied vol)",
       inputs=("feed allIndices 'INDIA VIX'",),
       window="current",
       annualisation=_VIX_BASIS,
       units="percent (17.4 = 17.4%)",
       horizon="30 calendar days",
       source_module="backend.feed.nse_scrape",
       notes="Used as σ wherever a calendar-time vol is needed (em, pop, ts_slope far leg)."),

    # ── realised volatility ─────────────────────────────────────────────────
    _d(name="rv_20", label="Realised vol (20d Yang-Zhang)",
       formula="σ²_YZ = var(ln O_t/C_{t−1}) + k·var(ln C_t/O_t) + (1−k)·mean(RS_t), "
               "k = 0.34/(1.34 + (n+1)/(n−1)); rv = sqrt(σ²_YZ × 252)",
       inputs=("daily_ohlc open/high/low/close",),
       window="20 complete daily bars (21 rows) known as of the snapshot time",
       annualisation=_RV_BASIS,
       units="decimal annualised vol",
       horizon="backward-looking",
       source_module="backend.quant.realized.yang_zhang"),

    # ── IV − RV spread (the column called `vrp`) ─────────────────────────────
    _d(name="vrp", label="IV−RV spread",
       formula="iv_atm − rv_20",
       inputs=("iv_atm", "rv_20"),
       window="iv_atm: current snapshot; rv_20: 20 daily bars",
       annualisation="mixed: iv_atm on weighted trading time, rv_20 on 252 trading days",
       units="decimal vol; shown as vol points (×100)",
       horizon="to expiry vs trailing 20 days",
       source_module="backend.quant.definitions.iv_rv_spread",
       notes="A volatility-point spread, not a variance risk premium. True VRP "
             "(implied variance − expected realised variance) is not implemented "
             "(Phase 3)."),
    _d(name="vrp_z", label="IV−RV spread z-score",
       formula="(vrp − mean(past vrp)) / std(past vrp, ddof=0)",
       inputs=("vrp", "feature_snapshot.vrp history"),
       window="all prior trading days in the same tenor series within the 600-day "
              "lookback (not capped at 252); needs ≥ 10 days",
       annualisation="n/a",
       units="z (unitless)",
       horizon="n/a",
       source_module="backend.quant.features.compute_features"),

    # ── term structure / skew ───────────────────────────────────────────────
    _d(name="ts_slope", label="Term-structure slope (ATM IV − VIX)",
       formula="iv_atm − india_vix/100",
       inputs=("iv_atm", "india_vix"),
       window="current snapshot",
       annualisation="mixed: iv_atm on weighted trading time, VIX on calendar time",
       units="decimal vol; shown as vol points",
       horizon="near (expiry) vs 30-day",
       source_module="backend.quant.features.compute_features",
       notes="Sign convention: positive = backwardation (near IV above the 30-day VIX), "
             "negative = contango."),
    _d(name="rr_25", label="25Δ risk reversal",
       formula="iv_own(CE with delta nearest +0.25) − iv_own(PE with delta nearest −0.25)",
       inputs=("chain_row.iv_own", "chain_row.delta"),
       window="current snapshot; each leg must be within 0.10 of its target delta",
       annualisation=_B76_BASIS,
       units="decimal vol",
       horizon="to expiry",
       source_module="backend.quant.features._find_25d_ivs",
       notes="Positive = calls richer than puts."),
    _d(name="bf_25", label="25Δ butterfly",
       formula="(iv_own CE_25 + iv_own PE_25) / 2 − iv_atm",
       inputs=("rr_25 legs", "iv_atm"),
       window="current snapshot",
       annualisation=_B76_BASIS,
       units="decimal vol",
       horizon="to expiry",
       source_module="backend.quant.features.compute_features"),
    _d(name="rr_25_z", label="Risk-reversal z-score",
       formula="(rr_25 − mean(past rr_25)) / std(past rr_25, ddof=0)",
       inputs=("rr_25", "feature_snapshot.rr_25 history"),
       window="prior trading days in the same tenor series; needs ≥ 5",
       annualisation="n/a",
       units="z (unitless)",
       horizon="n/a",
       source_module="backend.quant.features.compute_features"),

    # ── expected move ───────────────────────────────────────────────────────
    _d(name="em", label="Expected move (VIX, 1σ)",
       formula="spot × (india_vix/100) × sqrt(dte_cal / 365)",
       inputs=("spot", "india_vix", "dte_cal"),
       window="current snapshot",
       annualisation=_VIX_BASIS,
       units="index points (1σ)",
       horizon="to expiry (calendar days)",
       source_module="backend.quant.definitions.expected_move_vix"),
    _d(name="em_straddle", label="Expected move (market straddle)",
       formula="CE mid + PE mid at the strike nearest the forward (mid falls back to LTP)",
       inputs=("chain_row.mid", "chain_snapshot.forward"),
       window="current snapshot",
       annualisation="n/a (a price)",
       units="index points (≈ 0.8σ under a normal model)",
       horizon="to expiry",
       source_module="backend.quant.features._straddle_price"),
    _d(name="em_model", label="Expected move (model straddle)",
       formula="B76_call(F, F, dte_eff, r, iv_atm) + B76_put(F, F, dte_eff, r, iv_atm)",
       inputs=("forward", "dte_eff", "r", "iv_atm"),
       window="current snapshot",
       annualisation=_B76_BASIS,
       units="index points",
       horizon="to expiry",
       source_module="backend.quant.definitions.expected_move_model"),

    # ── probability of profit ───────────────────────────────────────────────
    _d(name="pop", label="Probability of profit (lognormal, VIX)",
       formula="Φ(ln(be_upper/spot) / (σ√T)) − Φ(ln(be_lower/spot) / (σ√T)); "
               "σ = india_vix/100, T = dte_remaining/365, zero drift",
       inputs=("spot", "be_lower", "be_upper", "dte_remaining", "india_vix"),
       window="current spot and VIX",
       annualisation=_VIX_BASIS,
       units="probability 0–1",
       horizon="at expiry",
       source_module="backend.quant.definitions.pop_lognormal",
       notes="Used by /positions/{id}/live. The risk-neutral density integrator in "
             "quant/rnd.py is not wired in. Not a real-world probability: VIX, not a "
             "forecast, and no drift."),

    # ── trend / direction ───────────────────────────────────────────────────
    _d(name="adx_14", label="ADX(14)",
       formula="Wilder ADX: smoothed |+DI − −DI| / (+DI + −DI) × 100 over 14 bars",
       inputs=("daily_ohlc high/low/close",),
       window="last 43 daily bars (14 × 3 + 1), Wilder-smoothed, seeded with the first value",
       annualisation="n/a",
       units="0–100",
       horizon="backward-looking",
       source_module="backend.quant.features.compute_adx"),
    _d(name="eff_ratio", label="Efficiency ratio (20d)",
       formula="|C_t − C_{t−20}| / Σ|C_i − C_{i−1}| over the 20 days, capped at 1",
       inputs=("daily_ohlc close",),
       window="20 daily closes (21 rows)",
       annualisation="n/a",
       units="0–1 (1 = straight-line trend)",
       horizon="backward-looking",
       source_module="backend.quant.features.compute_efficiency_ratio"),
    _d(name="range_score", label="Range score",
       formula="1 − eff_ratio",
       inputs=("eff_ratio",),
       window="20 daily closes",
       annualisation="n/a",
       units="0–1 (1 = pure chop)",
       horizon="backward-looking",
       source_module="backend.quant.features.compute_features"),
    _d(name="ret_z_20", label="20d return z-score",
       formula="Σ(last 20 log returns) / (std(last 20 log returns, ddof=1) × √20)",
       inputs=("daily_ohlc close",),
       window="20 daily log returns (needs 22 closes)",
       annualisation="n/a",
       units="z (unitless)",
       horizon="backward-looking",
       source_module="backend.quant.features.compute_features"),
    _d(name="trend", label="EMA20 / EMA50 − 1",
       formula="EMA(20 closes) / EMA(50 closes) − 1",
       inputs=("daily_ohlc close",),
       window="≥ 50 daily closes",
       annualisation="n/a",
       units="fraction",
       horizon="backward-looking",
       source_module="backend.quant.features.compute_features"),
    _d(name="ema_align", label="EMA alignment",
       formula="sign(EMA20 − EMA50)",
       inputs=("daily_ohlc close",),
       window="≥ 50 daily closes",
       annualisation="n/a",
       units="−1 / 0 / +1",
       horizon="backward-looking",
       source_module="backend.quant.features.compute_features"),

    # ── open interest ───────────────────────────────────────────────────────
    _d(name="oi_call_wall", label="Call wall",
       formula="strike with the largest call OI",
       inputs=("chain_row.oi",), window="current snapshot", annualisation="n/a",
       units="index points (strike)", horizon="to expiry",
       source_module="backend.quant.features._oi_metrics"),
    _d(name="oi_put_wall", label="Put wall",
       formula="strike with the largest put OI",
       inputs=("chain_row.oi",), window="current snapshot", annualisation="n/a",
       units="index points (strike)", horizon="to expiry",
       source_module="backend.quant.features._oi_metrics"),
    _d(name="pcr_oi", label="Put/call ratio (OI)",
       formula="Σ put OI / Σ call OI over all strikes",
       inputs=("chain_row.oi",), window="current snapshot", annualisation="n/a",
       units="ratio", horizon="to expiry",
       source_module="backend.quant.features._oi_metrics"),
    _d(name="pin_score", label="Pin score",
       formula="OI at ATM ± 1 strike / total OI",
       inputs=("chain_row.oi", "forward"), window="current snapshot", annualisation="n/a",
       units="0–1", horizon="to expiry",
       source_module="backend.quant.features._oi_metrics"),
    _d(name="event_flag", label="Event flag",
       formula="max impact weight of calendar events dated between the data date and expiry",
       inputs=("event_calendar",), window="data date … expiry", annualisation="n/a",
       units="0–1 weight (0 = none)", horizon="to expiry",
       source_module="backend.quant.features._event_flag"),

    # ── regime ──────────────────────────────────────────────────────────────
    _d(name="regime", label="Regime",
       formula="argmax of the soft three-layer classifier (vol × pricing × trend states)",
       inputs=("feature vector", "iv_chg_1d"), window="current snapshot", annualisation="n/a",
       units="label R1–R8", horizon="to expiry",
       source_module="backend.quant.regime.classify_regime"),
    _d(name="regime_confidence", label="Regime confidence",
       formula="probability mass on the winning regime",
       inputs=("regime distribution",), window="current snapshot", annualisation="n/a",
       units="0–1", horizon="n/a",
       source_module="backend.quant.regime.classify_regime"),

    # ── time conventions ────────────────────────────────────────────────────
    _d(name="dte_cal", label="Days to expiry (calendar)",
       formula="(expiry − exchange data date).days",
       inputs=("expiry", "data_ts_ist"), window="n/a", annualisation="n/a",
       units="integer calendar days", horizon="to expiry",
       source_module="backend.main._stamp_and_persist"),
    _d(name="dte_eff", label="Effective time to expiry",
       formula="Σ over calendar days d in (data date, expiry] of (1.0 if trading day else 0.45) / 252",
       inputs=("expiry", "data_ts_ist", "holiday calendar", "quant.weekend_weight"),
       window="n/a", annualisation=_B76_BASIS,
       units="years (252 basis)", horizon="to expiry",
       source_module="backend.quant.pricing.time_to_expiry",
       notes="Expiry day counts in full; the as-of day contributes the fraction of its "
             "09:15–15:30 session still to run (0 at/after the close). Used as T in every "
             "Black-76 call on chain data."),

    # ── pricing engine (backend/quant/pricing.py) ───────────────────────────
    # Every model price and Greek in the app comes from quant/pricing.py; the
    # entries below are the conventions it applies (also pricing.CONVENTIONS).
    _d(name="pricing_model", label="Option model",
       formula="Black-76 on the forward: d1 = [ln(F/K) + σ²T/2]/(σ√T), d2 = d1 − σ√T; "
               "C = e^{-rT}[F N(d1) − K N(d2)], P = e^{-rT}[K N(−d2) − F N(−d1)]",
       inputs=("forward", "strike", "T", "r", "sigma", "opt_type"),
       window="n/a", annualisation=_B76_BASIS,
       units="index points per unit (1 lot = lot_size units)", horizon="to expiry",
       source_module="backend.quant.pricing.price",
       notes="Kernel in backend/quant/black76.py. Carry is inside F; no dividend term."),
    _d(name="pricing_price", label="Model price",
       formula="Black-76 price at the leg's σ; a structure's net premium = "
               "Σ (+1 sell / −1 buy) × qty × price (= net credit = cost to close)",
       inputs=("pricing_model",), window="n/a", annualisation="n/a",
       units="index points per unit", horizon="to expiry",
       source_module="backend.quant.pricing.price_legs",
       notes="Chain tickets use quote fills (sell at bid, buy at ask), not the model."),
    _d(name="pricing_delta", label="Delta",
       formula="∂P/∂F: e^{-rT} N(d1) (call), −e^{-rT} N(−d1) (put)",
       inputs=("pricing_model",), window="n/a", annualisation="n/a",
       units="per 1 index point of the forward (|Δ| ≤ e^{-rT})", horizon="instantaneous",
       source_module="backend.quant.pricing.price",
       notes="Forward (discounted) delta, not spot delta: dF/dS = e^{(r−q)T}. "
             "Net = Σ (+1 buy / −1 sell) × qty × delta; stored per unit on chain_row.delta."),
    _d(name="pricing_gamma", label="Gamma",
       formula="∂²P/∂F² = e^{-rT} n(d1) / (F σ √T)",
       inputs=("pricing_model",), window="n/a", annualisation="n/a",
       units="per 1 index point of the forward, per unit", horizon="instantaneous",
       source_module="backend.quant.pricing.price",
       notes="Same for calls and puts. Short structures have negative net gamma."),
    _d(name="pricing_vega", label="Vega",
       formula="∂P/∂σ per vol point = e^{-rT} F n(d1) √T / 100",
       inputs=("pricing_model",), window="n/a", annualisation=_B76_BASIS,
       units="index points per 1 vol point (σ → σ + 0.01), per unit", horizon="instantaneous",
       source_module="backend.quant.pricing.price",
       notes="chain_row.vega and every net_vega are per vol point (the kernel's per-1.00-vol "
             "value ÷ 100). Position marks are × lot_size × n_lots → ₹ per vol point."),
    _d(name="pricing_theta", label="Theta",
       formula="∂P/∂t per day of the T clock = [r·P − e^{-rT} F n(d1) σ/(2√T)] / days_per_year",
       inputs=("pricing_model", "dte_eff"), window="n/a", annualisation=_B76_BASIS,
       units="index points per day, per unit; negative = decay for a long option",
       horizon="next day",
       source_module="backend.quant.pricing.price",
       notes="On the default weighted-trading clock days_per_year = 252 and the value is per "
             "trading day (a weekend step decays 0.45 × this). On the calendar clock (VIX-based "
             "paths) days_per_year = 365, per calendar day. Position marks are × lot_size × "
             "n_lots → ₹ per day."),
    _d(name="pricing_rho", label="Rho",
       formula="∂P/∂r with F held fixed = −T·P",
       inputs=("pricing_model",), window="n/a", annualisation="n/a",
       units="index points per 1.00 of rate, per unit", horizon="instantaneous",
       source_module="backend.quant.pricing.price",
       notes="Computed and returned by the engine; not stored on chain_row."),
    _d(name="pricing_T", label="Time to expiry (T)",
       formula="trading_weighted_252 (default): Σ_{d ∈ (as-of day, expiry]} "
               "(1.0 trading | weekend_weight non-trading) / 252 + remaining session fraction of "
               "the as-of day; calendar_act365: seconds to 15:30 IST on expiry / (365 × 86400)",
       inputs=("data_ts_ist", "expiry", "holiday calendar", "quant.weekend_weight"),
       window="n/a", annualisation="252 (trading clock) or 365 (calendar clock)",
       units="years", horizon="to expiry",
       source_module="backend.quant.pricing.time_to_expiry",
       notes="The trading clock is what every stored IV/Greek lives on (= dte_eff). The "
             "calendar clock is used wherever σ is a calendar-time vol: India VIX in PoP, the "
             "positions model fallback, and the backtest's assumed VIX."),
    _d(name="pricing_forward", label="Forward (F)",
       formula="median over the 3 nearest-ATM strikes with both mids > 0 of "
               "K + e^{rT}(C_mid − P_mid); fewer than 2 pairs → S·e^{(r−q)T}",
       inputs=("chain_row.mid", "spot", "r", "q", "T"),
       window="current snapshot", annualisation="n/a",
       units="index points", horizon="to expiry",
       source_module="backend.quant.pricing.forward",
       notes="Stored as chain_snapshot.forward. The backtest and the positions model fallback "
             "have no chain to read parity from and use the carry forward directly."),
    _d(name="pricing_rate", label="Risk-free rate (r)",
       formula="[quant].r from config.toml, stamped on chain_snapshot.r at capture",
       inputs=("config.toml [quant].r",), window="n/a", annualisation="continuous, annual",
       units="decimal (0.065 = 6.5%)", horizon="n/a",
       source_module="backend.settings.QuantSettings",
       notes="No literal rate anywhere in the pricing path; [quant].q enters only the carry forward."),
    _d(name="pricing_iv", label="Implied vol (σ input)",
       formula="root of Black-76 price(F, K, T, r, σ) − quote mid on [solver_iv_lo, solver_iv_hi]",
       inputs=("chain_row.mid", "forward", "dte_eff", "r"),
       window="current snapshot", annualisation=_B76_BASIS,
       units="decimal annualised vol", horizon="to expiry",
       source_module="backend.quant.pricing.implied_vol",
       notes="Newton then Brent (quant/iv_solver.py). Filters: mid ≥ min_option_price, "
             "spread/mid ≤ max_spread_pct_atm|wing."),
    # ── contract specification (quant/contracts.py; GET /api/contracts) ────────
    _d(name="contract_lot_size", label="Lot size",
       formula="config.toml [[contracts.<SYMBOL>.history]].lot_size of the newest record with "
               "effective_from ≤ as_of (entry date of a position, data date of a chain)",
       inputs=("config.toml [contracts]", "as_of date"), window="n/a", annualisation="n/a",
       units="units per lot (rupees per index point per lot = lot_size × multiplier)",
       horizon="n/a", source_module="backend.quant.contracts.lot_size_for",
       notes="A dated record, never a literal: no record covering the date → ContractSpecError. "
             "[risk].lot_size is a deprecated alias (primary symbol, as of today)."),
    _d(name="contract_strike_step", label="Strike step",
       formula="config.toml [contracts] strike_step (dated); grid rounding = nearest multiple, "
               "half-way up; chain-driven selection = nearest LISTED strike, ties to the lower",
       inputs=("config.toml [contracts]",), window="n/a", annualisation="n/a",
       units="index points", horizon="n/a",
       source_module="backend.quant.contracts.round_to_strike / nearest_listed_strike",
       notes="Only the backtest and the no-legs positions fallback round to the grid; every "
             "chain-driven builder picks from the strikes the exchange lists."),
    _d(name="contract_tick_size", label="Tick size",
       formula="config.toml [contracts] tick_size (dated)", inputs=("config.toml [contracts]",),
       window="n/a", annualisation="n/a", units="rupees per unit", horizon="n/a",
       source_module="backend.quant.contracts.round_to_tick",
       notes="Unset for NIFTY until confirmed; round_to_tick refuses while it is None. "
             "Fills use raw bid/ask and are not tick-rounded."),
    _d(name="contract_settlement", label="Settlement",
       formula="[contracts] settlement_style (cash) · exercise_style (european) · settlement_time "
               "(15:30 IST) on the expiry date; T = 0 after that instant",
       inputs=("config.toml [contracts]",), window="n/a", annualisation="n/a",
       units="n/a", horizon="expiry", source_module="backend.quant.contracts.settlement_datetime",
       notes="Settled at the daily close print (NSE's last-30-minute weighted average is not "
             "modelled). Expiry weekday ([contracts].expiry_weekday, Tuesday) feeds feed/calendar."),

    # ── cross-expiry comparison (quant/expiry_compare.py; GET /api/expiries/compare) ──
    # Every captured, fresh expiry gets the same tickets, sizer and gate as
    # /api/strategy/score; the entries below are the per-expiry numbers that
    # put those tickets on a common footing.
    _d(name="rv_horizon", label="Realised vol (horizon-matched Yang-Zhang)",
       formula="yang_zhang(daily_ohlc, window = max([features].rv_horizon_min_window, "
               "trading sessions in (data date, expiry]))",
       inputs=("daily_ohlc open/high/low/close", "expiry", "data_ts_ist", "holiday calendar"),
       window="as many complete daily bars as there are sessions left to expiry (the same "
              "day set dte_eff counts), floored at rv_horizon_min_window; bars known as of "
              "the snapshot time",
       annualisation=_RV_BASIS,
       units="decimal annualised vol",
       horizon="backward-looking, over a span equal to the contract's remaining life",
       source_module="backend.quant.expiry_compare.horizon_rv",
       notes="rv_20 compares a 6-day weekly and a 48-day monthly with the same trailing 20 "
             "sessions; this window grows with the contract so each IV is set against a "
             "realised vol of its own span. The window actually used is reported per row."),
    _d(name="vrp_horizon", label="IV−RV spread (horizon-matched)",
       formula="(iv_atm − rv_horizon) × 100",
       inputs=("iv_atm", "rv_horizon"),
       window="iv_atm: the expiry's own snapshot; rv_horizon: see rv_horizon",
       annualisation="mixed: iv_atm on weighted trading time, rv_horizon on 252 trading days",
       units="vol points",
       horizon="to expiry vs trailing span of equal length",
       source_module="backend.quant.expiry_compare.compare_expiries",
       notes="Like `vrp`, a volatility-point spread, not a variance risk premium. The "
             "eligibility gate still uses the stored `vrp` (20-day); this one only ranks."),
    _d(name="credit_to_risk", label="Credit / max loss",
       formula="net_credit / contractual max loss (sizing_max_loss of the payoff)",
       inputs=("ticket.net_credit", "ticket.max_loss"),
       window="current snapshot", annualisation="n/a",
       units="ratio (0.5 = credit is half the capped loss)", horizon="at expiry",
       source_module="backend.quant.expiry_compare.structure_metrics",
       notes="None when the loss is uncapped or the credit is not positive."),
    _d(name="theta_per_day_per_lot", label="Theta per day per lot",
       formula="net_theta × lot_size, net_theta = Σ (+1 buy / −1 sell) × qty × chain_row.theta",
       inputs=("ticket.net_theta", "contract_lot_size"),
       window="current snapshot", annualisation=_B76_BASIS,
       units="index points per trading day per lot (× multiplier = ₹ per day per lot); "
             "positive = decay earned by a net-short structure",
       horizon="next trading day",
       source_module="backend.quant.expiry_compare.structure_metrics",
       notes="Chain-row theta is per day of the weighted trading clock (pricing_theta). The "
             "ranking uses theta_to_risk = net_theta / max_loss so lot size cancels."),
    _d(name="be_width_ratio", label="Breakeven width / expected move",
       formula="(be_upper − be_lower) / em_model; em_model = Black-76 ATM straddle at the "
               "expiry's own iv_atm with T = dte_eff",
       inputs=("ticket.be_lower", "ticket.be_upper", "em_model"),
       window="current snapshot", annualisation="n/a",
       units="ratio (2.0 = each breakeven about one expected move from the forward, for a "
             "symmetric structure)",
       horizon="at expiry",
       source_module="backend.quant.expiry_compare.structure_metrics",
       notes="None when a breakeven is missing on either side or em_model is unavailable."),
    _d(name="expiry_score", label="Cross-expiry score",
       formula="100 × Σ w_i·c_i / Σ w_i over c ∈ {vrp_horizon, credit_to_risk, be_width_ratio, "
               "theta_to_risk}, c_i = clip(value_i / full_i, 0, 1); weights w_i and full_i "
               "from config.toml [expiry_compare]",
       inputs=("vrp_horizon", "credit_to_risk", "be_width_ratio", "theta_per_day_per_lot",
               "ticket.max_loss", "config.toml [expiry_compare]"),
       window="current snapshots of every compared expiry", annualisation="n/a",
       units="0–100 per (expiry, structure)", horizon="to each expiry",
       source_module="backend.quant.expiry_compare.expiry_score",
       notes="A ranking, not permission: only a structure whose eligibility is GREEN/AMBER "
             "can be `recommended`; when none is, the response says recommended = null and "
             "names the best-ranked row with its blocking reasons. A missing component "
             "scores 0 and is listed under `missing`."),
]

REGISTRY: dict[str, MetricDefinition] = {d.name: d for d in _DEFS}


def get_definition(name: str) -> Optional[MetricDefinition]:
    return REGISTRY.get(name)


def all_definitions() -> dict:
    """Payload for GET /api/definitions."""
    return {
        "definitions_version": DEFINITIONS_VERSION,
        "count": len(REGISTRY),
        "metrics": {name: d.to_dict() for name, d in REGISTRY.items()},
    }


# ── canonical formulas ────────────────────────────────────────────────────────

def iv_rv_spread(iv: Optional[float], rv: Optional[float]) -> Optional[float]:
    """The `vrp` column: implied minus realised vol, both decimal annualised."""
    if iv is None or rv is None:
        return None
    return float(iv) - float(rv)


def to_vol_points(x: Optional[float]) -> Optional[float]:
    """Decimal vol → vol points (0.0213 → 2.13).  None passes through."""
    return None if x is None else float(x) * 100.0


def expected_move_vix(spot: Optional[float], vix_pct: Optional[float],
                      dte_cal: Optional[float]) -> Optional[float]:
    """1σ expected move in index points from India VIX over calendar days."""
    if spot is None or vix_pct is None or dte_cal is None:
        return None
    if spot <= 0 or dte_cal <= 0:
        return None
    return float(spot) * (float(vix_pct) / 100.0) * math.sqrt(float(dte_cal) / 365.0)


def expected_move_model(forward: Optional[float], dte_eff: Optional[float],
                        r: float, iv_atm: Optional[float]) -> Optional[float]:
    """ATM straddle priced with Black-76 at the snapshot's own ATM IV."""
    if forward is None or dte_eff is None or iv_atm is None:
        return None
    if forward <= 0 or dte_eff <= 0 or iv_atm <= 0:
        return None
    from .pricing import value
    try:
        F, T = float(forward), float(dte_eff)
        return float(value(F, F, T, r, iv_atm, "CE") + value(F, F, T, r, iv_atm, "PE"))
    except Exception:
        return None


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def pop_lognormal(spot: float, be_lower: float, be_upper: float,
                  dte_rem_cal: float, vix_pct: float) -> Optional[float]:
    """P(be_lower ≤ S_T ≤ be_upper) under a zero-drift lognormal with σ = VIX.

    T is calendar days / 365 because the VIX is a calendar-time vol.
    Returns None when any input is missing or non-positive.
    """
    try:
        vals = [spot, be_lower, be_upper, dte_rem_cal, vix_pct]
        if any(v is None for v in vals) or not all(float(v) > 0 for v in vals):
            return None
        T = float(dte_rem_cal) / 365.0
        sigma = float(vix_pct) / 100.0
        sq = sigma * math.sqrt(T)
        d_up = math.log(float(be_upper) / float(spot)) / sq
        d_dn = math.log(float(be_lower) / float(spot)) / sq
        return float(_norm_cdf(d_up) - _norm_cdf(d_dn))
    except (ValueError, ZeroDivisionError, OverflowError):
        return None
