"""
quant/costs.py — NSE options transaction cost model.

Covers all charges applicable to NSE index options:
  Brokerage        flat per executed order
  STT              on sell-side premium (entry costs only; exercise STT at expiry excluded)
  Exchange charges transaction levy
  SEBI fee         per crore of turnover
  GST              on brokerage + exchange charges
  Stamp duty       on buy-side premium

All monetary amounts in ₹.

Usage:
    cost = compute_entry_cost(candidate, spot, lot_size, n_lots, cfg.costs)
    cost = compute_exit_cost(candidate, exit_prices, n_lots, lot_size, cfg.costs)
    cost = compute_round_trip_cost(entry_credit_pts, exit_debit_pts, n_lots,
                                   lot_size, cfg.costs, n_legs=4)
"""
from __future__ import annotations
from dataclasses import dataclass


@dataclass
class CostBreakdown:
    brokerage: float
    stt: float
    exchange: float
    sebi: float
    gst: float
    stamp: float
    total: float


# ── internal helper ────────────────────────────────────────────────────────────

def _compute_cost(
    n_orders: int,
    buy_premium: float,
    sell_premium: float,
    n_lots: int,
    costs_cfg,
) -> CostBreakdown:
    """Core cost model.  buy_premium / sell_premium are ₹ totals (all lots)."""
    total_premium = buy_premium + sell_premium

    brokerage = costs_cfg.brokerage_per_order * n_orders * n_lots
    stt       = costs_cfg.stt_rate * sell_premium
    exchange  = costs_cfg.exchange_txn_rate * total_premium
    sebi      = (costs_cfg.sebi_fee_per_crore / 1e7) * total_premium
    gst       = costs_cfg.gst_rate * (brokerage + exchange)
    stamp     = costs_cfg.stamp_duty_rate * buy_premium
    total     = brokerage + stt + exchange + sebi + gst + stamp

    return CostBreakdown(
        brokerage=round(brokerage, 2),
        stt=round(stt, 2),
        exchange=round(exchange, 2),
        sebi=round(sebi, 4),
        gst=round(gst, 2),
        stamp=round(stamp, 2),
        total=round(total, 2),
    )


# ── public API ─────────────────────────────────────────────────────────────────

def compute_entry_cost(
    candidate,
    spot: float,
    lot_size: int,
    n_lots: int,
    costs_cfg,
) -> CostBreakdown:
    """
    Compute total entry transaction costs for one strategy position (n_lots lots).

    candidate   — StrategyCandidate with .legs and .leg_prices
    spot        — current Nifty spot (reserved; previously used for turnover fallback)
    lot_size    — NSE lot size (e.g. 65)
    n_lots      — number of lots to trade
    costs_cfg   — CostsSettings
    """
    n_orders     = len(candidate.legs)
    buy_premium  = 0.0
    sell_premium = 0.0

    for leg, price in zip(candidate.legs, candidate.leg_prices):
        premium_total = price * lot_size * n_lots
        if leg.action == "sell":
            sell_premium += premium_total
        else:
            buy_premium += premium_total

    return _compute_cost(n_orders, buy_premium, sell_premium, n_lots, costs_cfg)


def compute_exit_cost(
    candidate,
    exit_prices: list[float],
    n_lots: int,
    lot_size: int,
    costs_cfg,
) -> CostBreakdown:
    """
    Compute exit transaction costs when closing (reversing) a position.

    At exit each leg's action is REVERSED (sell→buy, buy→sell), so
    STT now falls on the legs that were originally bought (now being sold),
    and stamp duty falls on the legs that were originally sold (now being bought).

    candidate   — same StrategyCandidate used at entry
    exit_prices — current mid/fill prices for each leg (same order as candidate.legs)
    n_lots      — number of lots
    lot_size    — NSE lot size
    costs_cfg   — CostsSettings
    """
    n_orders     = len(candidate.legs)
    buy_premium  = 0.0
    sell_premium = 0.0

    for leg, price in zip(candidate.legs, exit_prices):
        premium_total = price * lot_size * n_lots
        if leg.action == "sell":
            buy_premium  += premium_total   # buying back what was sold
        else:
            sell_premium += premium_total   # selling what was bought

    return _compute_cost(n_orders, buy_premium, sell_premium, n_lots, costs_cfg)


def compute_round_trip_cost(
    entry_credit_pts: float,
    exit_debit_pts: float,
    n_lots: int,
    lot_size: int,
    costs_cfg,
    n_legs: int = 4,
) -> CostBreakdown:
    """
    Approximate round-trip cost from only the net pts (no per-leg prices).

    Used by the journal and importer where individual leg fills are not stored.

    Approximation:
      • Entry: treats entry_credit as sell-side premium (conservative for short premium)
      • Exit: treats exit_debit as buy-side premium (reversing the position)
      • n_legs × 2 orders total (entry + exit round-trip)
    """
    units          = lot_size * n_lots
    entry_sell_inr = entry_credit_pts * units   # ₹ received at entry (sell side)
    exit_buy_inr   = exit_debit_pts   * units   # ₹ paid at exit (buy side)

    brokerage = costs_cfg.brokerage_per_order * n_legs * n_lots * 2
    stt       = costs_cfg.stt_rate * entry_sell_inr          # STT on sell at entry
    exchange  = costs_cfg.exchange_txn_rate * (entry_sell_inr + exit_buy_inr)
    sebi      = (costs_cfg.sebi_fee_per_crore / 1e7) * (entry_sell_inr + exit_buy_inr)
    gst       = costs_cfg.gst_rate * (brokerage + exchange)
    stamp     = costs_cfg.stamp_duty_rate * exit_buy_inr     # stamp on buy at exit
    total     = brokerage + stt + exchange + sebi + gst + stamp

    return CostBreakdown(
        brokerage=round(brokerage, 2),
        stt=round(stt, 2),
        exchange=round(exchange, 2),
        sebi=round(sebi, 4),
        gst=round(gst, 2),
        stamp=round(stamp, 2),
        total=round(total, 2),
    )


def compute_net_pnl(
    entry_credit_pts: float,
    exit_debit_pts: float,
    n_lots: int,
    lot_size: int,
    costs_cfg,
    n_legs: int = 4,
) -> dict:
    """
    Compute gross P&L, round-trip costs, and net P&L for a closed position.

    Returns a dict with:
      gross_pnl_pts, gross_pnl_inr, cost_inr, net_pnl_inr
    """
    units        = lot_size * n_lots
    gross_pnl_pts = entry_credit_pts - exit_debit_pts
    gross_pnl_inr = gross_pnl_pts * units
    costs         = compute_round_trip_cost(
        entry_credit_pts, exit_debit_pts, n_lots, lot_size, costs_cfg, n_legs
    )
    net_pnl_inr   = gross_pnl_inr - costs.total
    return {
        "gross_pnl_pts": round(gross_pnl_pts, 2),
        "gross_pnl_inr": round(gross_pnl_inr, 2),
        "cost_inr":      round(costs.total, 2),
        "net_pnl_inr":   round(net_pnl_inr, 2),
        "cost_breakdown": costs,
    }
