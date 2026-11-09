"""
quant/scorer.py — score each EvaluatedCandidate against current market conditions.

All dimension scores are floats in [0, 100].  Higher = more favourable for that
strategy type right now.  The composite is a weighted sum of dimensions.
"""
from __future__ import annotations
from dataclasses import dataclass
from typing import Optional

from .enumerator import EvaluatedCandidate


# ── strategy taxonomy ──────────────────────────────────────────────────────────

# Strategy name prefix → broad category
_CATEGORY_MAP: dict[str, str] = {
    "iron_fly":        "short_fly",
    "iron_condor":     "short_condor",
    "bull_put_spread": "short_spread",
    "bear_call_spread":"short_spread",
    "jade_lizard":     "short_spread",
    "long_straddle":   "long_vol",
    "long_strangle":   "long_vol",
    "bull_call_spread":"debit_spread",
    "bear_put_spread": "debit_spread",
}

# regime → category → affinity score [0-100]
_REGIME_AFFINITY: dict[str, dict[str, float]] = {
    "R1": {"short_fly": 100, "short_condor": 85, "short_spread": 70,
           "long_vol":    5, "debit_spread": 30},
    "R2": {"short_fly":  50, "short_condor": 55, "short_spread": 45,
           "long_vol":   30, "debit_spread": 40},
    "R3": {"short_fly":  40, "short_condor": 45, "short_spread": 60,
           "long_vol":   25, "debit_spread": 65},
    "R4": {"short_fly":  70, "short_condor": 65, "short_spread": 60,
           "long_vol":   15, "debit_spread": 50},
    "R5": {"short_fly":   5, "short_condor": 10, "short_spread": 20,
           "long_vol":  100, "debit_spread": 70},
    "R6": {"short_fly":  15, "short_condor": 20, "short_spread": 25,
           "long_vol":   80, "debit_spread": 50},
    "R7": {"short_fly":  45, "short_condor": 50, "short_spread": 55,
           "long_vol":   35, "debit_spread": 55},
    "R8": {"short_fly":  75, "short_condor": 80, "short_spread": 65,
           "long_vol":   10, "debit_spread": 35},
}

DEFAULT_WEIGHTS = {
    "vrp":    0.30,
    "regime": 0.20,
    "liq":    0.20,
    "rr":     0.20,
    "delta":  0.10,
}


# ── output type ────────────────────────────────────────────────────────────────

@dataclass
class CandidateScore:
    name: str
    vrp_score: float
    regime_score: float
    liq_score: float
    rr_score: float
    delta_score: float
    composite: float
    n_lots: int
    gated: bool       # True = passed all hard gates
    gate_reason: str  # empty when gated=True


# ── dimension scorers (pure functions, each returns float in [0, 100]) ─────────

def _clamp(v: float) -> float:
    return max(0.0, min(100.0, v))


def vrp_score(vrp: Optional[float], premium_type: str) -> float:
    """VRP alignment score.

    Credit strategies want VRP > 0 (implied rich).
    Debit strategies want VRP < 0 (implied cheap).

    Formula (credit): score = clamp((vrp + 0.01) / 0.05 × 100)
      → 0 at VRP ≤ −1 vol pt, 100 at VRP ≥ +4 vol pts.
    """
    if vrp is None:
        return 50.0
    if premium_type == "credit":
        return _clamp((vrp + 0.01) / 0.05 * 100)
    else:
        return _clamp((-vrp + 0.01) / 0.05 * 100)


def regime_score(regime: Optional[str], strategy_name: str) -> float:
    """Affinity of the current regime for this strategy category."""
    if regime is None or regime not in _REGIME_AFFINITY:
        return 50.0
    cat = _strategy_category(strategy_name)
    return float(_REGIME_AFFINITY[regime].get(cat, 50.0))


def rr_score(max_profit: float, max_loss: float) -> float:
    """Reward-to-risk: max_profit / (max_profit + max_loss) × 100."""
    total = max_profit + max_loss
    if total <= 0:
        return 0.0
    return _clamp(max_profit / total * 100)


def delta_score(net_delta: float) -> float:
    """Directional-neutrality score: 100 for flat delta, 0 for ±0.5 delta."""
    return _clamp(100.0 - abs(net_delta) * 200)


def _strategy_category(name: str) -> str:
    for prefix, cat in _CATEGORY_MAP.items():
        if name.startswith(prefix):
            return cat
    return "debit_spread"


# ── composite scorer ───────────────────────────────────────────────────────────

def score_candidate(
    ec: EvaluatedCandidate,
    *,
    vrp: Optional[float] = None,
    regime: Optional[str] = None,
    weights: Optional[dict] = None,
) -> CandidateScore:
    """Score an EvaluatedCandidate across all dimensions and compute composite."""
    if weights is None:
        weights = DEFAULT_WEIGHTS

    c  = ec.candidate
    vs  = vrp_score(vrp, c.premium_type)
    rs  = regime_score(regime, c.name)
    ls  = 100.0 if ec.liquid else 0.0
    rrs = rr_score(c.max_profit, c.max_loss)
    ds  = delta_score(c.net_delta)

    comp = (
        weights["vrp"]    * vs  +
        weights["regime"] * rs  +
        weights["liq"]    * ls  +
        weights["rr"]     * rrs +
        weights["delta"]  * ds
    )

    return CandidateScore(
        name=c.name,
        vrp_score=vs,
        regime_score=rs,
        liq_score=ls,
        rr_score=rrs,
        delta_score=ds,
        composite=comp,
        n_lots=ec.n_lots,
        gated=True,
        gate_reason="",
    )
