"""
quant/recommender.py — score, rank, then decide eligibility, and emit a Recommendation.

Entry point: build_recommendation(snap, rows, features, cfg, ...)

Ranking and permission are separate questions.  The composite score orders
the candidates; quant/eligibility.py then decides, layer by layer, whether
each one may be traded at all.  "top" is the best-ranked candidate whose
decision is GREEN or AMBER; when none is, the status is `no_trade` and the
reasons of the best few are aggregated so the UI can say why.
"""
from __future__ import annotations
import logging
from dataclasses import dataclass, field
from typing import Optional

from .eligibility import EligibilityDecision, evaluate as evaluate_eligibility, no_trade
from .enumerator import EvaluatedCandidate, enumerate_candidates, candidate_to_dict
from .scorer import CandidateScore, score_candidate
from .strategies import risk_profile_of
from .contracts import lot_size_for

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
    status: str                            # ok | no_trade | no_candidates | killswitch | stale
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
    # The one answer: top's eligibility decision (GREEN/AMBER) or the
    # NO_TRADE aggregate.  None only when nothing was enumerated.
    decision: Optional[dict] = None


# ── hard gate ──────────────────────────────────────────────────────────────────

def _gate(ec: EvaluatedCandidate, lot_size: int) -> str:
    """Return empty string if the candidate passes all hard gates, else a reason.

    The defined-risk gate reads the candidate's numeric payoff classification
    (risk_profile.max_loss_kind), never its name: any structure whose expiry
    payoff keeps losing beyond its outermost strike is refused outright.
    """
    rp = risk_profile_of(ec.candidate)
    if rp.max_loss_kind != "defined":
        side = {
            "unlimited_upside":   "on the upside",
            "unlimited_downside": "on the downside",
            "unlimited_both":     "on both sides",
        }.get(rp.max_loss_kind, "")
        return (
            f"undefined risk: expiry payoff loss is uncapped {side} "
            f"({rp.max_loss_kind}) — only contractually capped structures are recommended"
        )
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
    data_status: Optional[dict] = None,
    portfolio: Optional[dict] = None,
) -> Recommendation:
    """
    Enumerate → score → rank → decide eligibility → return top recommendation.

    snap        — ChainSnapshot ORM row (or compatible namespace)
    rows        — ChainRow list
    features    — FeatureSnapshot ORM row, or None
    cfg         — Settings object
    data_status — api.common.data_status() dict; None = "not blocked" (the
                  explicit staleness check below still applies)
    portfolio   — killswitch._portfolio_summary() dict (open positions and
                  capital at risk); None = empty book
    """
    snap_id  = getattr(snap, "id", None)
    snap_ts  = str(getattr(snap, "ts_ist", ""))
    spot     = float(getattr(snap, "spot", 0) or 0)
    lot_size = lot_size_for(getattr(snap, "symbol", None), snap_ts or None, cfg)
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

    # ── score each candidate, then decide its eligibility ────────────────────
    ds = data_status if data_status is not None else {"blocked": False}
    book = dict(portfolio or {})
    book.setdefault("killswitch_active", killswitch_active)

    scored: list[tuple[CandidateScore, EvaluatedCandidate, EligibilityDecision]] = []
    for ec in evaluated:
        sc = score_candidate(ec, vrp=vrp, regime=regime)
        dec = evaluate_eligibility(
            ec, features=features, data_status=ds, portfolio=book, cfg=cfg,
            composite=sc.composite,
        )
        # Legacy fields, now derived from the decision: `gated` is "may be
        # traded" (GREEN or AMBER); `gate_reason` lists what blocks it.
        sc.gated = dec.tradeable
        sc.gate_reason = "" if dec.tradeable else "; ".join(dec.reasons_against)
        scored.append((sc, ec, dec))

    # Sort: tradeable first (composite desc), then blocked (composite desc)
    scored.sort(key=lambda t: (not t[0].gated, -t[0].composite))

    # ── build ranked output ──────────────────────────────────────────────────
    ranked = []
    decisions: list[EligibilityDecision] = []
    for sc, ec, dec in scored:
        d = candidate_to_dict(ec)
        d["score"] = {
            "composite":    round(sc.composite, 1),
            "vrp_score":    round(sc.vrp_score, 1),
            "regime_score": round(sc.regime_score, 1),
            "liq_score":    round(sc.liq_score, 1),
            "rr_score":     round(sc.rr_score, 1),
            "delta_score":  round(sc.delta_score, 1),
        }
        d["gated"]       = sc.gated
        d["gate_reason"] = sc.gate_reason
        d["eligibility"] = dec.to_dict()
        ranked.append(d)
        decisions.append(dec)

    top_list = [d for d in ranked if d["gated"]]
    top      = top_list[0] if top_list else None

    if top:
        status  = "ok"
        decision = dict(top["eligibility"])
        decision["structure"] = top["name"]
        decision["execution"] = "PAPER_ONLY"
        message = (
            f"{decision['final']}: {top['name']}  "
            f"credit {top['net_credit']:.0f} pts  "
            f"max_loss {top['max_loss']:.0f} pts  "
            f"lots {top['n_lots']}  "
            f"score {top['score']['composite']:.1f}/100"
        )
        if decision["final"] == "AMBER":
            message += "  — AMBER: " + "; ".join(decision["reasons_against"])
    else:
        # Aggregate the reasons of the best three *by rank* (composite desc),
        # not by the blocked-last sort above.
        by_rank = sorted(decisions, key=lambda d: -(d.ranking.detail.get("composite") or 0))
        decision = no_trade(by_rank, top_n=3)
        status  = "no_trade"
        message = "NO TRADE — " + "; ".join(decision["reasons_against"])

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
        decision=decision,
    )
