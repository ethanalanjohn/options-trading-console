"""
quant/regime.py — hierarchical soft regime classifier R1–R8.

Architecture (three independent layers):

  Layer 1 — Volatility State  : CONTRACTING | STABLE | EXPANDING | STRESSED
  Layer 2 — Pricing State     : CHEAP | FAIR | RICH
  Layer 3 — Trend State       : RANGE | TREND | BREAKOUT

Each layer produces a soft probability vector (sums to 1).  A mixing table
maps 3-D combinations to unnormalised regime scores.  Scores are normalised
to a probability distribution.  The top regime wins; its probability is the
confidence score.

Regime definitions:
  R1  Sweet Spot   — Rich + Stable/Contracting + Range
  R2  Cheap Vol    — Cheap + Stable/Contracting + Range
  R3  Expanding    — Cheap + Expanding + Range or Trend  (vol cheap but building)
  R4  Strong Trend — Any × Any × Breakout
  R5  Vol Spike    — Stressed × Any × Any  OR  Rich + Expanding (expensive spike)
  R6  Event Window — event_flag override (checked first)
  R7  Ambiguous    — residual floor; wins when no regime clearly dominates
  R8  Recovery     — Rich + Expanding + Range (elevated vol contracting from stressed)

Confidence is the probability mass on the winning regime (e.g. 0.62 = 62%).
It is never artificially capped at 1.0; a genuine 0.95 is possible in
unambiguous environments, but transitions naturally produce 0.45–0.65.

VRP stored in the feature vector is in DECIMAL form (e.g. −0.022 = −2.2 vol pts).
"""
from __future__ import annotations
import logging
from typing import Optional

from .definitions import to_vol_points

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Soft threshold helpers
# ---------------------------------------------------------------------------

def _lerp(x: float, lo: float, hi: float) -> float:
    """Linear ramp: 0 when x ≤ lo, 1 when x ≥ hi, linear between."""
    if hi == lo:
        return 1.0 if x >= hi else 0.0
    return max(0.0, min(1.0, (x - lo) / (hi - lo)))


def _get(f: dict, key: str, default: float) -> float:
    v = f.get(key)
    return float(v) if v is not None else default


# ---------------------------------------------------------------------------
# Layer 1 — Volatility State
# ---------------------------------------------------------------------------

def _vol_state(f: dict, iv_chg_1d: Optional[float] = None) -> dict[str, float]:
    """
    Score the four volatility states as soft probabilities.

    Signals used:
      rv_excess   — how much RV exceeds IV (primary expanding signal)
      ts_slope    — feature is (near ATM IV − VIX): positive = backwardation
                    = expansion warning, negative = contango
      adx_14      — directional pressure building
      iv_chg_1d   — sudden IV spike → stressed; falling IV → contracting
      rr_25_z     — extreme put skew → stressed
      eff_ratio   — low efficiency = rangebound / contracting
    """
    iv      = _get(f, 'iv_atm',    0.12)
    rv      = _get(f, 'rv_20',     0.12)
    # The feature vector stores ts_slope = near ATM IV − VIX, i.e. POSITIVE means
    # backwardation (see features.py, and the r1/r5 ts_slope thresholds in
    # config).  This layer was written with the opposite sign in mind, so it
    # read every calm, contango market as "backwardated".  Convert once here:
    # below, `ts` is positive in contango and negative in backwardation.
    ts      = -_get(f, 'ts_slope', 0.0)
    adx     = _get(f, 'adx_14',   15.0)
    eff     = _get(f, 'eff_ratio', 0.0)
    rr_z    = abs(_get(f, 'rr_25_z', 0.0))
    if iv_chg_1d is None:
        iv_chg_1d = f.get('iv_chg_1d')
    iv_chg  = float(iv_chg_1d or 0.0)

    # RV premium over IV (normalised); positive = RV > IV = market more volatile than priced
    rv_excess = (rv - iv) / max(iv, 0.01)

    # ── EXPANDING ──────────────────────────────────────────────────────────
    # Primary: RV already exceeds IV (priced cheaply relative to realised)
    # Secondary: backwardation (term structure warning), ADX starting to build
    s_expand = (
        _lerp(rv_excess, -0.05, 0.30) * 0.50 +   # main signal
        _lerp(-ts,      -0.005, 0.035) * 0.35 +   # backwardation (-ts positive)
        _lerp(adx,      16.0,  26.0)   * 0.15      # ADX building (secondary)
    )

    # ── STRESSED ───────────────────────────────────────────────────────────
    # Sudden large IV move, extreme put skew, deep backwardation simultaneously
    s_stress = (
        _lerp(iv_chg,  5.0,  20.0) * 0.45 +
        _lerp(rr_z,    1.0,   3.0) * 0.30 +
        _lerp(-ts,     0.03,  0.08) * 0.25
    )

    # ── CONTRACTING ────────────────────────────────────────────────────────
    # IV falling, low ADX, contango, low directional efficiency
    s_contract = (
        _lerp(-iv_chg,      3.0,  12.0) * 0.35 +
        _lerp(25.0 - adx,   5.0,  15.0) * 0.30 +
        _lerp(ts,            0.005, 0.025) * 0.20 +
        _lerp(1.0 - eff,    0.70,  0.95) * 0.15
    )

    # ── STABLE ─────────────────────────────────────────────────────────────
    # Residual: present when no other state strongly dominates
    s_stable = max(0.05, 1.0
                   - 0.70 * s_expand
                   - 0.90 * s_stress
                   - 0.50 * s_contract)

    total = s_expand + s_stress + s_contract + s_stable
    return {
        'EXPANDING':   s_expand   / total,
        'STRESSED':    s_stress   / total,
        'CONTRACTING': s_contract / total,
        'STABLE':      s_stable   / total,
    }


# ---------------------------------------------------------------------------
# Layer 2 — Pricing State
# ---------------------------------------------------------------------------

def _pricing_state(f: dict) -> dict[str, float]:
    """
    Score pricing cheapness/richness as soft probabilities.

    VRP is the primary signal; IV percentile/rank are secondary.
    When percentile/rank are None (common early in the session), VRP alone
    drives the classification.
    """
    vrp_vp  = to_vol_points(_get(f, 'vrp', 0.0))        # canonical decimal → vol points
    iv_pct  = _get(f, 'iv_percentile', 50.0)            # 0–100; 50 = neutral
    iv_rank = _get(f, 'iv_rank',       50.0)            # 0–100; 50 = neutral

    # RICH: VRP positive and large, elevated IV percentile
    s_rich = (
        _lerp(vrp_vp,  0.5, 3.5) * 0.55 +
        _lerp(iv_pct,  50,  80)   * 0.25 +
        _lerp(iv_rank, 50,  80)   * 0.20
    )

    # CHEAP: VRP negative and large, depressed IV percentile
    s_cheap = (
        _lerp(-vrp_vp,        0.5,  3.5) * 0.55 +
        _lerp(100 - iv_pct,   50,   80)  * 0.25 +
        _lerp(100 - iv_rank,  50,   80)  * 0.20
    )

    # FAIR: small VRP in either direction
    s_fair = max(0.05, _lerp(2.5 - abs(vrp_vp), 0.0, 2.5))

    total = s_rich + s_cheap + s_fair
    return {
        'RICH':  s_rich  / total,
        'CHEAP': s_cheap / total,
        'FAIR':  s_fair  / total,
    }


# ---------------------------------------------------------------------------
# Layer 3 — Trend State
# ---------------------------------------------------------------------------

def _trend_state(f: dict) -> dict[str, float]:
    """
    Score the market's directional structure as soft probabilities.

    RANGE    — market cycling without persistent direction (iron fly's natural habitat)
    TREND    — moderate directional drift
    BREAKOUT — strong sustained move, high directional efficiency
    """
    adx = _get(f, 'adx_14',     15.0)
    eff = _get(f, 'eff_ratio',   0.0)
    rng = _get(f, 'range_score', 0.5)
    ema = int(_get(f, 'ema_align', 0))

    # RANGE: high range score, low ADX, near-zero directional efficiency
    s_range = (
        _lerp(rng,       0.35, 0.90) * 0.45 +
        _lerp(25 - adx,  0,    10)   * 0.35 +
        _lerp(0.4 - eff, 0,    0.35) * 0.20
    )

    # TREND: moderate ADX and efficiency, EMA aligned
    s_trend = (
        _lerp(adx, 17, 35)        * 0.40 +
        _lerp(eff, 0.25, 0.65)    * 0.35 +
        (0.15 if ema else 0.0) +
        _lerp(1 - rng, 0.1, 0.6)  * 0.10
    )

    # BREAKOUT: high ADX, high directional efficiency simultaneously
    s_breakout = (
        _lerp(adx, 28, 45)    * 0.50 +
        _lerp(eff, 0.55, 0.9) * 0.50
    )

    s_range = max(0.02, s_range)
    total = s_range + s_trend + s_breakout
    return {
        'RANGE':    s_range    / total,
        'TREND':    s_trend    / total,
        'BREAKOUT': s_breakout / total,
    }


# ---------------------------------------------------------------------------
# Regime mixing table
# ---------------------------------------------------------------------------
# Each rule: (vol_states | None, price_states | None, trend_states | None, weight)
# None means "any" (full marginal probability, 1.0 contribution).

_MIXING_TABLE: dict[str, list[tuple]] = {
    'R1': [
        (['STABLE', 'CONTRACTING'], ['RICH'],           ['RANGE'],             1.00),
    ],
    'R2': [
        (['STABLE', 'CONTRACTING'], ['CHEAP', 'FAIR'],  ['RANGE'],             1.00),
    ],
    'R3': [
        (['EXPANDING'],             ['CHEAP'],           ['RANGE'],             1.00),
        (['EXPANDING'],             ['CHEAP'],           ['TREND'],             0.85),
        (['EXPANDING'],             ['FAIR'],            ['RANGE'],             0.50),
    ],
    'R4': [
        (None,                      None,                ['BREAKOUT'],          1.00),
    ],
    'R5': [
        (['STRESSED'],              None,                None,                  1.00),
        (['EXPANDING'],             ['RICH'],            None,                  0.85),
    ],
    'R8': [
        (['EXPANDING', 'STABLE'],   ['RICH'],            ['RANGE'],             0.80),
        (['EXPANDING'],             ['RICH'],            ['TREND'],             0.60),
    ],
}

_R7_FLOOR = 0.05   # guaranteed minimum probability mass for "ambiguous"

# Regimes whose definition depends on whether vol is cheap or rich.  Without a
# VRP reading they cannot be asserted — the neutral defaults used for missing
# inputs would otherwise produce a confident "R2 Cheap Vol" out of nothing.
_NEEDS_PRICING = frozenset({'R1', 'R2', 'R3', 'R8'})


def _mix(
    vol:   dict[str, float],
    price: dict[str, float],
    trend: dict[str, float],
) -> dict[str, float]:
    """Compute unnormalised regime scores from the three soft dimension vectors."""
    scores: dict[str, float] = {r: 0.0 for r in ['R1','R2','R3','R4','R5','R6','R7','R8']}

    for regime, rules in _MIXING_TABLE.items():
        for (vs, ps, ts, wt) in rules:
            vp = sum(vol[k]   for k in vs) if vs is not None else 1.0
            pp = sum(price[k] for k in ps) if ps is not None else 1.0
            tp = sum(trend[k] for k in ts) if ts is not None else 1.0
            scores[regime] += vp * pp * tp * wt

    scores['R7'] = _R7_FLOOR    # residual floor — always some ambiguity

    return scores


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def classify_regime(
    features: dict,
    regimes_cfg,                        # kept for API compat; thresholds not used
    *,
    iv_chg_1d: Optional[float] = None,
) -> tuple[str, float, dict[str, float]]:
    """
    Classify the current regime using the three-layer soft classifier.

    Args:
        features   — feature vector dict (keys: iv_atm, rv_20, vrp, etc.)
        regimes_cfg — config object (retained for API compatibility; not used)
        iv_chg_1d  — % relative IV change vs the previous session's close (optional)

    Returns:
        (label, confidence, distribution)
        label        — winning regime (e.g. "R3")
        confidence   — probability mass on the winner (e.g. 0.56)
        distribution — full dict of regime probabilities, sorted descending
    """
    f = dict(features)
    if iv_chg_1d is not None:
        f['iv_chg_1d'] = iv_chg_1d

    # ── R6 event override ─────────────────────────────────────────────────
    # LEGACY PATH, DECISION OPEN (comment only; behaviour unchanged): event_flag
    # comes from features._event_flag over the empty legacy event_calendar
    # table, so this override is currently unreachable.  Retire vs repoint (to
    # event_calendar_v1 with PIT known_by(), which WOULD change regimes and the
    # legacy dashboard's RED state) is the user's decision -- see
    # docs/CALENDAR_TRADING_RULES_INTEGRATION.md §12.
    event_flag = _get(f, 'event_flag', 0.0)
    if event_flag >= 0.5:
        dist = {r: 0.01 for r in ['R1','R2','R3','R4','R5','R7','R8']}
        dist['R6'] = 1.0 - 7 * 0.01
        total = sum(dist.values())
        dist = {k: v / total for k, v in dist.items()}
        log.debug("Regime: R6 (event override, flag=%.2f)", event_flag)
        return 'R6', dist['R6'], dist

    # ── Three soft layers ─────────────────────────────────────────────────
    vol   = _vol_state(f, iv_chg_1d)
    price = _pricing_state(f)
    trend = _trend_state(f)

    # ── Mix and normalise ─────────────────────────────────────────────────
    raw = _mix(vol, price, trend)
    total = sum(raw.values())
    dist = {k: v / total for k, v in raw.items()}

    # Sort descending for clean logging
    sorted_dist = dict(sorted(dist.items(), key=lambda x: -x[1]))
    top_label, top_conf = next(iter(sorted_dist.items()))

    # No VRP (ATM IV or realized vol unavailable) -> pricing state is unknown.
    # Stress, breakout and event regimes can still be called; the rest cannot.
    if features.get('vrp') is None and top_label in _NEEDS_PRICING:
        log.debug("Regime: R7 (no VRP; %s would have been a default-driven guess)", top_label)
        return 'R7', 0.0, {'R7': 1.0}

    log.debug(
        "Regime: %s  conf=%.2f  "
        "vol=[EXP=%.2f STB=%.2f STR=%.2f CON=%.2f]  "
        "price=[CHE=%.2f FAI=%.2f RIC=%.2f]  "
        "trend=[RNG=%.2f TRD=%.2f BRK=%.2f]  "
        "dist=%s",
        top_label, top_conf,
        vol['EXPANDING'], vol['STABLE'], vol['STRESSED'], vol['CONTRACTING'],
        price['CHEAP'], price['FAIR'], price['RICH'],
        trend['RANGE'], trend['TREND'], trend['BREAKOUT'],
        {k: round(v, 2) for k, v in sorted_dist.items() if v > 0.02},
    )

    return top_label, top_conf, sorted_dist
