"""
quant/recommender.py — apply hard gates, score, rank, and emit a Recommendation.

Entry point: build_recommendation(snap, rows, features, cfg, ...)
"""
from __future__ import annotations
import logging
from dataclasses import dataclass, field
from typing import Optional

from .enumerator import EvaluatedCandidate, enumerate_candidates, candidate_to_dict
from .scorer import CandidateScore, score_candidate

log = logging.getLogger(__name__)

_DISCLAIMER = (
    "DECISION SUPPORT ONLY — not financial advice. "
    "Any single trade can lose up to the capped max loss shown. "
    "This strategy is a repeated monthly process; no single month is guaranteed profitable. "
    "Credits shown are estimates until actually filled at the broker. "
    "Verify the current NIFTY lot size with NSE before placing orders."
)


@dataclass
class Recommendation:
    status: str                            # ok | no_candidates | killswitch | stale
    message: str
    top: Optional[dict]
    ranked: list[dict]
    disclaimer: str = field(default=_DISCLAIMER)
    snapshot_id: Optional[int] = None
    snap_ts: Optional[str] = None
    spot: Optional[float] = None
    vrp: Optional[float] = None
    regime: Optional[str] = None
    regime_confidence: Optional[float] = None


# ── hard gate ──────────────────────────────────────────────────────────────────

def _gate(ec: EvaluatedCandidate, lot_size: int) -> str:
    """Return empty string if the candidate passes all hard gates, else a reason."""
    if ec.candidate.max_loss <= 0:
        return "max_loss ≤ 0 pts (degenerate strategy)"
    if ec.n_lots < 1:
        cost_per_lot = ec.candidate.max_loss * lot_size
        return (
            f"n_lots=0: one lot risks ₹{cost_per_lot:,.0f} "
            f"({ec.candidate.max_loss:.0f} pts × {lot_size} lot_size) "
            f"> risk budget"
        )
    return ""


# ── main entry point ───────────────────────────────────────────────────────────

def build_recommendation(
    snap,
    rows: list,
    features,
    cfg,
    *,
    killswitch_active: bool = False,
    data_age_minutes: float = 0.0,
) -> Recommendation:
    """
    Gate → enumerate → score → rank → return top recommendation.

    snap     — ChainSnapshot ORM row (or compatible namespace)
    rows     — ChainRow list
    features — FeatureSnapshot ORM row, or None
    cfg      — Settings object
    """
    snap_id  = getattr(snap, "id", None)
    snap_ts  = str(getattr(snap, "ts_ist", ""))
    spot     = float(getattr(snap, "spot", 0) or 0)
    lot_size = cfg.risk.lot_size
    stale_limit = getattr(getattr(cfg, "killswitch", None), "data_staleness_min", 60)

    # ── system-level gates ───────────────────────────────────────────────────
    if killswitch_active:
        return Recommendation(
            status="killswitch",
            message="KILLSWITCH ACTIVE — no recommendations will be emitted until reset.",
            top=None, ranked=[],
            snapshot_id=snap_id, snap_ts=snap_ts, spot=spot,
        )

    if data_age_minutes > stale_limit:
        return Recommendation(
            status="stale",
            message=(
                f"Data is {data_age_minutes:.1f} min old "
                f"(staleness limit: {stale_limit} min). Refresh before trading."
            ),
            top=None, ranked=[],
            snapshot_id=snap_id, snap_ts=snap_ts, spot=spot,
        )

    # ── feature context ──────────────────────────────────────────────────────
    vrp               = getattr(features, "vrp", None) if features else None
    regime            = getattr(features, "regime", None) if features else None
    regime_confidence = getattr(features, "regime_confidence", None) if features else None

    # ── enumerate candidates ─────────────────────────────────────────────────
    evaluated = enumerate_candidates(snap, rows, cfg)
    if not evaluated:
        return Recommendation(
            status="no_candidates",
            message="No strategy candidates could be built from the current chain.",
            top=None, ranked=[],
            snapshot_id=snap_id, snap_ts=snap_ts, spot=spot,
            vrp=vrp, regime=regime, regime_confidence=regime_confidence,
        )

    # ── score + gate each candidate ──────────────────────────────────────────
    scored: list[tuple[CandidateScore, EvaluatedCandidate]] = []
    for ec in evaluated:
        sc = score_candidate(ec, vrp=vrp, regime=regime)
        reason = _gate(ec, lot_size)
        if reason:
            sc.gated = False
            sc.gate_reason = reason
        scored.append((sc, ec))

    # Sort: gated-pass first (composite desc), then gated-fail (composite desc)
    scored.sort(key=lambda t: (not t[0].gated, -t[0].composite))

    # ── build ranked output ──────────────────────────────────────────────────
    ranked = []
    for sc, ec in scored:
        d = candidate_to_dict(ec)
        d["score"] = {
            "composite":    round(sc.composite, 1),
            "vrp_score":    round(sc.vrp_score, 1),
            "regime_score": round(sc.regime_score, 1),
            "liq_score":    round(sc.liq_score, 1),
            "rr_score":     round(sc.rr_score, 1),
            "delta_score":  round(sc.delta_score, 1),
        }
        d["gated"]      = sc.gated
        d["gate_reason"] = sc.gate_reason
        ranked.append(d)

    top_list = [d for d in ranked if d["gated"]]
    top      = top_list[0] if top_list else None

    if top:
        status  = "ok"
        message = (
            f"Recommended: {top['name']}  "
            f"credit {top['net_credit']:.0f} pts  "
            f"max_loss {top['max_loss']:.0f} pts  "
            f"lots {top['n_lots']}  "
            f"score {top['score']['composite']:.1f}/100"
        )
    else:
        budget = cfg.risk.capital * cfg.risk.risk_per_trade
        status  = "no_candidates"
        message = (
            "No candidates passed the sizing gate. "
            f"Current budget: ₹{cfg.risk.capital:,.0f} × "
            f"{cfg.risk.risk_per_trade:.0%} = ₹{budget:,.0f}. "
            "Increase capital, widen risk_per_trade, or wait for narrower wings."
        )

    return Recommendation(
        status=status,
        message=message,
        top=top,
        ranked=ranked,
        snapshot_id=snap_id,
        snap_ts=snap_ts,
        spot=spot,
        vrp=vrp,
        regime=regime,
        regime_confidence=regime_confidence,
    )
