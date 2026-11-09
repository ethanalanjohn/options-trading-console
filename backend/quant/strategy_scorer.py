"""
quant/strategy_scorer.py — dimension-by-dimension strategy selection scores.

Computes 0–100 scores for Iron Fly, Iron Condor, and Short Strangle from
the live feature vector.  Higher score = environment suits this structure better.

Dimensions and thresholds (from volatility desk practice):
  VRP     — implied richness (vol points); fly > +2 vp, condor > +1 vp
  ADX     — directional trend strength (inverse); fly < 18, condor < 25
  Range   — eff_ratio (lower = range-bound); fly < 0.40, condor < 0.80
  Pin     — OI pin concentration near ATM; fly > 0.75, condor > 0.40
  DTE     — optimal calendar days to expiry; fly 0–3, condor 3–10

Short Strangle is scored for context only and is NEVER recommended by this
tool — it carries undefined max-loss (naked short strangle), which violates
the defined-risk guardrail.
"""
from __future__ import annotations


def _lerp(x: float, lo: float, hi: float) -> float:
    """Linear ramp: 0 at lo, 1 at hi."""
    if hi == lo:
        return 1.0 if x >= hi else 0.0
    return max(0.0, min(1.0, (x - lo) / (hi - lo)))


def _get(f: dict, key: str, default: float) -> float:
    v = f.get(key)
    return float(v) if v is not None else default


# ─────────────────────────────────────────────────────────────────────────────
# Dimension scorers  →  [0, 1]
# ─────────────────────────────────────────────────────────────────────────────

def _d_vrp(vrp_vp: float, thr: float) -> float:
    """Ramp from (thr−1) to (thr+3) vol points."""
    return _lerp(vrp_vp, thr - 1.0, thr + 3.0)


def _d_adx(adx: float, thr: float) -> float:
    """Inverse: full score below thr, falls to 0 at thr+17."""
    return 1.0 - _lerp(adx, thr - 3.0, thr + 17.0)


def _d_range(eff_ratio: float, thr: float) -> float:
    """Inverse of eff_ratio: lower eff_ratio = range-bound = better."""
    return 1.0 - _lerp(eff_ratio, thr - 0.10, thr + 0.30)


def _d_pin(pin: float, thr: float) -> float:
    """Ramp from (thr−0.30) to (thr+0.25)."""
    return _lerp(pin, thr - 0.30, thr + 0.25)


def _d_dte_fly(dte: float) -> float:
    """Iron fly DTE: optimal 0–3d (fast ATM theta), neutral at monthly entry."""
    if dte <= 3:  return 1.00
    if dte <= 10: return max(0.30, 1.0 - (dte - 3) * 0.10)
    if dte <= 21: return 0.30   # mid-cycle — neutral
    return 0.50                 # monthly entry — moderate


def _d_dte_condor(dte: float) -> float:
    """Iron condor DTE: optimal 3–10d (OTM theta + time buffer), moderate at entry."""
    if dte <= 2:       return 0.25
    if dte <= 3:       return 0.60
    if dte <= 10:      return 1.00
    if dte <= 21:      return max(0.40, 1.0 - (dte - 10) * 0.06)
    return 0.55                 # monthly entry — slightly higher than fly


# ─────────────────────────────────────────────────────────────────────────────
# Per-strategy dimension weights
# ─────────────────────────────────────────────────────────────────────────────

_W_FLY      = {'vrp': 0.25, 'adx': 0.20, 'range': 0.20, 'pin': 0.20, 'dte': 0.15}
_W_CONDOR   = {'vrp': 0.25, 'adx': 0.20, 'range': 0.20, 'pin': 0.15, 'dte': 0.20}
_W_STRANGLE = {'vrp': 0.35, 'adx': 0.25, 'range': 0.25, 'pin': 0.10, 'dte': 0.05}


def _weighted(comps: dict, weights: dict) -> int:
    return round(sum(comps[k] * weights[k] for k in weights) * 100)


# ─────────────────────────────────────────────────────────────────────────────
# Public entry point
# ─────────────────────────────────────────────────────────────────────────────

def score_strategies(features: dict, dte: float) -> dict:
    """
    Score three volatility-selling structures for the current market environment.

    Args:
        features  — dict with keys: vrp (decimal), adx_14, eff_ratio, pin_score
        dte       — calendar days to the target expiry

    Returns:
        scores        {iron_fly, iron_condor, short_strangle}  0–100
        recommendation  "iron_fly" or "iron_condor"  (never short_strangle —
                        undefined risk violates the defined-risk guardrail)
        confidence      score of the recommended strategy (0–100)
        components      per-strategy dimension scores [0–1]
        metrics         raw input values used in scoring
    """
    vrp_vp = _get(features, 'vrp',        0.0) * 100.0   # decimal → vol points
    adx    = _get(features, 'adx_14',    20.0)
    eff    = _get(features, 'eff_ratio',   0.5)
    pin    = _get(features, 'pin_score',   0.0)

    fly_c = {
        'vrp':   _d_vrp(vrp_vp, 2.0),
        'adx':   _d_adx(adx, 18),
        'range': _d_range(eff, 0.40),
        'pin':   _d_pin(pin, 0.75),
        'dte':   _d_dte_fly(dte),
    }
    condor_c = {
        'vrp':   _d_vrp(vrp_vp, 1.0),
        'adx':   _d_adx(adx, 25),
        'range': _d_range(eff, 0.80),
        'pin':   _d_pin(pin, 0.40),
        'dte':   _d_dte_condor(dte),
    }
    strangle_c = {
        'vrp':   _d_vrp(vrp_vp, 3.0),
        'adx':   _d_adx(adx, 15),
        'range': _d_range(eff, 0.30),
        'pin':   _d_pin(pin, 0.30),
        'dte':   0.50,
    }

    fly_score      = _weighted(fly_c,      _W_FLY)
    condor_score   = _weighted(condor_c,   _W_CONDOR)
    strangle_score = _weighted(strangle_c, _W_STRANGLE)

    # Recommendation is always from defined-risk strategies only
    defined = {'iron_fly': fly_score, 'iron_condor': condor_score}
    rec = max(defined, key=defined.get)

    return {
        'scores': {
            'iron_fly':       fly_score,
            'iron_condor':    condor_score,
            'short_strangle': strangle_score,
        },
        'recommendation': rec,
        'confidence':     defined[rec],   # winner's own score (0–100)
        'components': {
            'iron_fly':    {k: round(v, 3) for k, v in fly_c.items()},
            'iron_condor': {k: round(v, 3) for k, v in condor_c.items()},
        },
        'metrics': {
            'vrp_vp':    round(vrp_vp, 2),
            'adx':       round(adx, 1),
            'eff_ratio': round(eff, 3),
            'pin_score': round(pin, 3),
            'dte':       round(float(dte), 1),
        },
    }
