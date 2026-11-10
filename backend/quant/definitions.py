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

DEFINITIONS_VERSION = "1.0.0"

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
       source_module="backend.feed.calendar.dte_effective",
       notes="Expiry day counts in full; no intraday fraction. Used as T in every Black-76 call."),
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
    from .black76 import call_price, put_price
    try:
        F, T = float(forward), float(dte_eff)
        return float(call_price(F, F, T, r, iv_atm) + put_price(F, F, T, r, iv_atm))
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
