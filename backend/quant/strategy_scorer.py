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
tool.  That guarantee is not a name check: each scored structure is classified
numerically from its expiry payoff (quant/risk_profile.py) and only those whose
max_loss_kind is "defined" may be recommended.  A naked strangle's payoff keeps
losing beyond both outer strikes, so it is `unlimited_both` and never eligible.
"""
from __future__ import annotations
from typing import Optional

from .risk_profile import RiskProfile, classify_structure
from .definitions import to_vol_points


# ── structure templates for payoff classification ─────────────────────────────
# Shapes only — relative strikes and a nominal credit; the classification does
# not depend on the actual levels.  Live tickets, when available, override
# these with their real legs (see score_strategies(risk_profiles=...)).

def _tmpl(*legs: tuple[float, str, str]) -> list[dict]:
    return [{"strike": k, "opt_type": t, "action": a, "qty": 1} for k, t, a in legs]


STRUCTURE_TEMPLATES: dict[str, list[dict]] = {
    "iron_fly":       _tmpl((100, "CE", "sell"), (100, "PE", "sell"),
                            (106, "CE", "buy"),  (94,  "PE", "buy")),
    "iron_condor":    _tmpl((102, "CE", "sell"), (105, "CE", "buy"),
                            (98,  "PE", "sell"), (95,  "PE", "buy")),
    "short_strangle": _tmpl((102, "CE", "sell"), (98,  "PE", "sell")),
}


def structure_risk_profile(name: str) -> RiskProfile:
    """Payoff classification of a scored structure's canonical shape."""
    legs = STRUCTURE_TEMPLATES[name]
    return classify_structure(legs, net_credit=1.0, spot=100.0)


def _as_profile(obj) -> Optional[RiskProfile]:
    """Accept a RiskProfile, a candidate carrying one, or a serialised dict."""
    if obj is None:
        return None
    if isinstance(obj, RiskProfile):
        return obj
    rp = getattr(obj, "risk_profile", None)
    if isinstance(rp, RiskProfile):
        return rp
    if isinstance(obj, dict) and "max_loss_kind" in obj:
        # minimal reconstruction: only the fields the scorer consults
        return RiskProfile(
            max_loss_kind=obj["max_loss_kind"],
            is_defined_risk=obj["max_loss_kind"] == "defined",
            contractual_max_loss=obj.get("contractual_max_loss"),
            theoretical_max_loss=obj.get("theoretical_max_loss"),
            max_profit=obj.get("max_profit"),
            max_profit_unbounded=bool(obj.get("max_profit_unbounded", False)),
            breakevens=list(obj.get("breakevens", [])),
            gamma_sign=int(obj.get("gamma_sign", 0)),
            vega_sign=int(obj.get("vega_sign", 0)),
            greeks_source=str(obj.get("greeks_source", "structure")),
            category=str(obj.get("category", "other")),
            slope_below=float(obj.get("slope_below", 0.0)),
            slope_above=float(obj.get("slope_above", 0.0)),
            n_legs=int(obj.get("n_legs", 0)),
            notes=list(obj.get("notes", [])),
        )
    return None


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

def score_strategies(
    features: dict,
    dte: float,
    *,
    risk_profiles: Optional[dict] = None,
) -> dict:
    """
    Score three volatility-selling structures for the current market environment.

    Args:
        features  — dict with keys: vrp (decimal), adx_14, eff_ratio, pin_score
        dte       — calendar days to the target expiry
        risk_profiles — optional {name: RiskProfile | candidate | dict} from the
                        live-priced tickets; a structure not supplied here is
                        classified from its canonical shape

    Returns:
        scores        {iron_fly, iron_condor, short_strangle}  0–100
        recommendation  the highest-scoring structure whose payoff
                        classification is defined-risk (never short_strangle:
                        its loss is uncapped on both sides), or None
        confidence      score of the recommended strategy (0–100)
        eligible        names whose max_loss_kind == "defined"
        risk            {name: max_loss_kind}
        components      per-strategy dimension scores [0–1]
        metrics         raw input values used in scoring
    """
    vrp_vp = to_vol_points(_get(features, 'vrp', 0.0))   # canonical decimal → vol points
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

    scores = {
        'iron_fly':       fly_score,
        'iron_condor':    condor_score,
        'short_strangle': strangle_score,
    }

    # Eligibility comes from the payoff classification, not the name: the
    # live ticket's legs when supplied, else the structure's canonical shape.
    risk_kinds: dict[str, str] = {}
    for name in scores:
        rp = _as_profile((risk_profiles or {}).get(name))
        if rp is None:
            rp = structure_risk_profile(name)
        risk_kinds[name] = rp.max_loss_kind
    eligible = [n for n in scores if risk_kinds[n] == "defined"]

    rec = max(eligible, key=scores.get) if eligible else None

    return {
        'scores':         scores,
        'recommendation': rec,
        'confidence':     scores[rec] if rec else 0,   # winner's own score (0–100)
        'eligible':       eligible,
        'risk':           risk_kinds,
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


# ─────────────────────────────────────────────────────────────────────────────
# Ranking vs permission (the R4 / condor "✓ REC" conflict)
# ─────────────────────────────────────────────────────────────────────────────

APPROVED_FINALS = ("GREEN", "AMBER")


def gate_recommendation(result: dict, decision: Optional[dict]) -> dict:
    """Split the ranking from the recommendation for an API response.

    `score_strategies()['recommendation']` is only the ranking leader (the
    best-scored defined-risk structure); it never asked whether trading is
    allowed.  For a response that also carries the eligibility `decision`:

      ranking_leader          the old value (best-ranked defined-risk structure)
      ranking_leader_blocked  True unless the decision approves that leader
      recommendation          the APPROVED structure — decision.structure when
                              decision.final is GREEN or AMBER — else None.
                              (Kept under its old name for compatibility; it is
                              null whenever the decision does not approve.)
      ranking_leader_block_reasons  the decision's reasons against, when blocked
    """
    leader = result.get('recommendation')
    final = (decision or {}).get('final')
    approved = final in APPROVED_FINALS
    rec = (decision or {}).get('structure') if approved else None
    blocked = leader is not None and leader != rec
    reasons: list = []
    if blocked:
        reasons = list((decision or {}).get('reasons_against') or [])
        if approved and rec is not None:
            reasons = [f"decision approves {rec}, not the ranking leader"] + reasons
        if not reasons:
            reasons = [f"decision is {final or 'missing'}"]
    return {
        'recommendation':               rec,
        'ranking_leader':               leader,
        'ranking_leader_blocked':       blocked,
        'ranking_leader_block_reasons': reasons,
    }
