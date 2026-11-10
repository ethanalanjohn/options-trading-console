"""
quant/enumerator.py — run all 14 strategy builders on a chain snapshot,
apply the liquidity filter, attach cost estimates, and return the list of
valid candidates.

Called by the /api/candidates endpoint (real-time, not cached in DB until M5).
"""
from __future__ import annotations
import logging
from dataclasses import asdict, dataclass
from typing import Optional

from .strategies import ALL_BUILDERS, StrategyCandidate, risk_profile_of
from .liquidity import check_strategy_liquidity
from .costs import compute_entry_cost, CostBreakdown
from .contracts import lot_size_for

log = logging.getLogger(__name__)


@dataclass
class EvaluatedCandidate:
    candidate: StrategyCandidate
    liquid: bool
    liquidity_failures: list[str]
    cost: Optional[CostBreakdown]
    n_lots: int          # sized to risk_per_trade × capital
    capital_at_risk: float
    lot_size: Optional[int] = None   # the contract-spec lot size the sizing used


def evaluate_candidate(
    cand: StrategyCandidate,
    snap,
    rows: list,
    cfg,
    *,
    n_lots_override: Optional[int] = None,
) -> EvaluatedCandidate:
    """Liquidity-check, size and cost one built candidate against the chain.

    Shared by the full enumeration and by /api/strategy/score, so a ticket
    shown on the dashboard is sized exactly as the recommender sizes it.
    """
    forward = float(snap.forward or snap.spot)
    # Lot size from the contract spec of this chain's symbol as of its data
    # date (a dated [contracts] record), never from a literal.
    lot_size = lot_size_for(getattr(snap, "symbol", None), getattr(snap, "ts_ist", None), cfg)
    capital  = cfg.risk.capital
    risk_frac = cfg.risk.risk_per_trade

    # Liquidity check
    liq = check_strategy_liquidity(cand, rows, forward, lot_size, cfg.liquidity)

    # Sizing: max_loss × n_lots × lot_size ≤ risk_budget.  cand.max_loss
    # is the contractual cap, or the theoretical bound for an uncapped
    # structure (inf when the loss is unlimited → 0 lots).
    risk_budget = capital * risk_frac
    if 0 < cand.max_loss < float("inf"):
        n_lots = int(risk_budget / (cand.max_loss * lot_size))
    else:
        n_lots = 0

    if n_lots_override is not None:
        n_lots = n_lots_override

    n_lots = max(n_lots, 0)
    capital_at_risk = cand.max_loss * lot_size * n_lots if n_lots > 0 else 0.0

    # Cost estimate (use n_lots=1 if zero lots for display)
    display_lots = max(n_lots, 1)
    try:
        cost = compute_entry_cost(
            cand, float(snap.spot or 0), lot_size, display_lots, cfg.costs
        )
    except Exception as exc:
        log.debug("Cost computation failed for %s: %s", cand.name, exc)
        cost = None

    return EvaluatedCandidate(
        candidate=cand,
        liquid=liq.liquid,
        liquidity_failures=liq.failed_legs,
        cost=cost,
        n_lots=n_lots,
        capital_at_risk=capital_at_risk,
        lot_size=int(lot_size),
    )


def enumerate_candidates(
    snap,
    rows: list,
    cfg,
    *,
    n_lots_override: Optional[int] = None,
) -> list[EvaluatedCandidate]:
    """
    Build, filter, and evaluate all 14 strategies against the live chain.

    snap  — ORM ChainSnapshot row (spot, forward, …)
    rows  — ORM ChainRow list with iv_own, delta, bid/ask, oi, volume
    cfg   — Settings object (risk, costs, liquidity sub-objects)
    """
    evaluated: list[EvaluatedCandidate] = []

    for builder in ALL_BUILDERS:
        try:
            cand = builder(snap, rows, cfg)
        except Exception as exc:
            log.warning("Builder %s raised: %s", builder.__name__, exc)
            continue
        if cand is None:
            continue
        evaluated.append(evaluate_candidate(cand, snap, rows, cfg, n_lots_override=n_lots_override))

    log.info(
        "Enumerated %d candidates (%d liquid) for snap %s",
        len(evaluated),
        sum(1 for e in evaluated if e.liquid),
        getattr(snap, "id", "?"),
    )
    return evaluated


def candidate_to_dict(ec: EvaluatedCandidate) -> dict:
    """Serialise an EvaluatedCandidate to a plain dict for the API response."""
    c = ec.candidate
    rp = risk_profile_of(c)
    return {
        "name":             c.name,
        "direction":        c.direction,
        "premium_type":     c.premium_type,
        "net_credit":       round(c.net_credit, 2),
        "max_profit":       round(c.max_profit, 2),
        "max_loss":         round(c.max_loss, 2) if c.max_loss < float("inf") else None,
        "risk_profile":     rp.to_dict(),
        "be_lower":         round(c.be_lower, 2) if c.be_lower else None,
        "be_upper":         round(c.be_upper, 2) if c.be_upper else None,
        "net_delta":        round(c.net_delta, 4),
        "net_gamma":        round(c.net_gamma, 6),
        "net_vega":         round(c.net_vega, 2),
        "net_theta":        round(c.net_theta, 2),
        "legs": [
            {
                "strike":   leg.strike,
                "opt_type": leg.opt_type,
                "action":   leg.action,
                "qty":      leg.qty,
                "price":    round(price, 2),
            }
            for leg, price in zip(c.legs, c.leg_prices)
        ],
        "liquid":               ec.liquid,
        "liquidity_failures":   ec.liquidity_failures,
        "n_lots":               ec.n_lots,
        "lot_size":             ec.lot_size,
        "capital_at_risk":      round(ec.capital_at_risk, 2),
        "cost_total":           round(ec.cost.total, 2) if ec.cost else None,
        "cost_breakdown": {
            "brokerage": ec.cost.brokerage,
            "stt":       ec.cost.stt,
            "exchange":  ec.cost.exchange,
            "sebi":      ec.cost.sebi,
            "gst":       ec.cost.gst,
            "stamp":     ec.cost.stamp,
        } if ec.cost else None,
    }
