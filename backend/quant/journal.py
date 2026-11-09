"""
quant/journal.py — trade journal analytics (pure functions, no DB access).

Input: a list of TradeRecord objects extracted from closed Position rows.
Output: JournalStats aggregate.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Optional


@dataclass
class TradeRecord:
    """Scalar summary of one closed trade, extracted from a Position row."""
    strategy: str
    symbol: str
    expiry: str
    opened_date: str          # ISO date string
    closed_date: Optional[str]
    n_lots: int
    lot_size: int
    entry_credit_pts: float
    exit_debit_pts: float     # 0 if expired worthless
    gross_pnl_pts: float      # entry_credit - exit_debit
    gross_pnl_inr: float
    cost_inr: float
    net_pnl_inr: float
    holding_days: int
    win: bool                 # net_pnl_inr > 0


@dataclass
class JournalStats:
    n_trades: int
    n_wins: int
    win_rate: float           # 0.0–1.0
    avg_pnl_pts: float
    avg_pnl_inr: float
    total_pnl_inr: float
    best_trade_pts: float
    worst_trade_pts: float
    current_streak: int       # +N = consecutive wins, -N = consecutive losses
    max_win_streak: int
    max_loss_streak: int
    avg_holding_days: float
    ir_est: Optional[float]   # information ratio: mean/std of trade P&L pts (None if < 4 trades)


# ── extractors ─────────────────────────────────────────────────────────────────

def _holding_days(opened: Optional[str], closed: Optional[str]) -> int:
    if not opened or not closed:
        return 0
    try:
        import datetime as dt
        o = dt.date.fromisoformat(str(opened)[:10])
        c = dt.date.fromisoformat(str(closed)[:10])
        return max(0, (c - o).days)
    except Exception:
        return 0


def position_to_trade_record(pos, lot_size: int, costs_cfg) -> Optional[TradeRecord]:
    """
    Convert a closed Position ORM row to a TradeRecord.

    Returns None if the position is not closed or lacks required P&L data.
    """
    if getattr(pos, "status", None) not in ("closed",):
        return None
    entry_credit = float(getattr(pos, "entry_credit", 0) or 0)
    exit_debit   = float(getattr(pos, "exit_debit", 0) or 0)
    n_lots       = int(getattr(pos, "n_lots", 1) or 1)

    # Use stored net_pnl if available; otherwise recompute
    net_pnl_inr = getattr(pos, "net_pnl", None)
    costs_inr   = getattr(pos, "costs", None)
    if net_pnl_inr is None or costs_inr is None:
        from .costs import compute_round_trip_cost
        c = compute_round_trip_cost(
            entry_credit, exit_debit, n_lots, lot_size, costs_cfg
        )
        gross_inr   = (entry_credit - exit_debit) * lot_size * n_lots
        costs_inr   = c.total
        net_pnl_inr = gross_inr - costs_inr
    else:
        gross_inr = (entry_credit - exit_debit) * lot_size * n_lots

    gross_pts = entry_credit - exit_debit
    return TradeRecord(
        strategy=str(getattr(pos, "strategy", "") or ""),
        symbol=str(getattr(pos, "symbol", "NIFTY") or "NIFTY"),
        expiry=str(getattr(pos, "expiry", "") or ""),
        opened_date=str(getattr(pos, "opened_ist", "") or "")[:10],
        closed_date=str(getattr(pos, "closed_ist", "") or "")[:10] or None,
        n_lots=n_lots,
        lot_size=lot_size,
        entry_credit_pts=entry_credit,
        exit_debit_pts=exit_debit,
        gross_pnl_pts=round(gross_pts, 2),
        gross_pnl_inr=round(gross_inr, 2),
        cost_inr=round(float(costs_inr), 2),
        net_pnl_inr=round(float(net_pnl_inr), 2),
        holding_days=_holding_days(
            getattr(pos, "opened_ist", None),
            getattr(pos, "closed_ist", None),
        ),
        win=float(net_pnl_inr) > 0,
    )


# ── streak helpers ─────────────────────────────────────────────────────────────

def _streaks(wins: list[bool]) -> tuple[int, int, int]:
    """Return (current_streak, max_win_streak, max_loss_streak).

    current_streak: positive = ongoing win streak, negative = ongoing loss streak.
    """
    if not wins:
        return 0, 0, 0

    cur_streak = 0
    max_win = 0
    max_loss = 0

    prev = wins[0]
    run = 1
    for w in wins[1:]:
        if w == prev:
            run += 1
        else:
            if prev:
                max_win = max(max_win, run)
            else:
                max_loss = max(max_loss, run)
            run = 1
            prev = w

    # Close the final run
    if prev:
        max_win = max(max_win, run)
    else:
        max_loss = max(max_loss, run)

    # Current streak
    last = wins[-1]
    n = 0
    for w in reversed(wins):
        if w == last:
            n += 1
        else:
            break
    cur_streak = n if last else -n

    return cur_streak, max_win, max_loss


# ── main aggregation ───────────────────────────────────────────────────────────

def compute_journal_stats(records: list[TradeRecord]) -> JournalStats:
    """Compute aggregate statistics from a list of TradeRecord objects."""
    n = len(records)
    if n == 0:
        return JournalStats(
            n_trades=0, n_wins=0, win_rate=0.0,
            avg_pnl_pts=0.0, avg_pnl_inr=0.0, total_pnl_inr=0.0,
            best_trade_pts=0.0, worst_trade_pts=0.0,
            current_streak=0, max_win_streak=0, max_loss_streak=0,
            avg_holding_days=0.0, ir_est=None,
        )

    n_wins          = sum(1 for r in records if r.win)
    win_rate        = n_wins / n
    pnl_pts         = [r.gross_pnl_pts for r in records]
    pnl_inr         = [r.net_pnl_inr   for r in records]
    avg_pnl_pts     = sum(pnl_pts) / n
    avg_pnl_inr     = sum(pnl_inr) / n
    total_pnl_inr   = sum(pnl_inr)
    best_trade_pts  = max(pnl_pts)
    worst_trade_pts = min(pnl_pts)
    avg_holding     = sum(r.holding_days for r in records) / n

    wins_list = [r.win for r in records]
    cur_streak, max_win, max_loss = _streaks(wins_list)

    ir_est: Optional[float] = None
    if n >= 4:
        mean = avg_pnl_pts
        var  = sum((x - mean) ** 2 for x in pnl_pts) / (n - 1)
        std  = math.sqrt(var)
        if std > 0:
            ir_est = round(mean / std, 3)

    return JournalStats(
        n_trades=n,
        n_wins=n_wins,
        win_rate=round(win_rate, 4),
        avg_pnl_pts=round(avg_pnl_pts, 2),
        avg_pnl_inr=round(avg_pnl_inr, 2),
        total_pnl_inr=round(total_pnl_inr, 2),
        best_trade_pts=round(best_trade_pts, 2),
        worst_trade_pts=round(worst_trade_pts, 2),
        current_streak=cur_streak,
        max_win_streak=max_win,
        max_loss_streak=max_loss,
        avg_holding_days=round(avg_holding, 1),
        ir_est=ir_est,
    )
