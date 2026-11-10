"""
api/routes/journal.py — trade journal endpoints.

GET  /api/journal                — list closed positions as journal entries
GET  /api/journal/analytics      — aggregate stats across all closed trades
POST /api/journal/import         — upload an XLSX file and import trades
"""
from __future__ import annotations

import io
import logging
import tempfile
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile, File
from sqlalchemy.orm import Session

from backend.db.session import get_db
from backend.db.models import Position
from backend.settings import get_settings
from backend.quant import contracts
from backend.quant.contracts import ContractSpecError
from backend.quant.journal import (
    position_to_trade_record,
    compute_journal_stats,
)
from backend.quant.costs import compute_net_pnl

router = APIRouter()
log = logging.getLogger(__name__)


def _position_to_journal_entry(pos: Position, lot_size: int, costs_cfg) -> dict:
    """Enrich a closed position with cost/P&L breakdown for journal display."""
    entry_credit = float(pos.entry_credit or 0)
    exit_debit   = float(pos.exit_debit or 0)
    n_lots       = int(pos.n_lots or 1)

    # Use stored values if already computed; otherwise compute on the fly
    if pos.net_pnl is not None and pos.costs is not None:
        pnl_info = {
            "gross_pnl_pts": round(entry_credit - exit_debit, 2),
            "gross_pnl_inr": round((entry_credit - exit_debit) * lot_size * n_lots, 2),
            "cost_inr":      round(float(pos.costs), 2),
            "net_pnl_inr":   round(float(pos.net_pnl), 2),
        }
    else:
        pnl_info = compute_net_pnl(
            entry_credit, exit_debit, n_lots, lot_size, costs_cfg
        )
        # Remove the nested breakdown object — not JSON-serialisable as-is
        pnl_info = {k: v for k, v in pnl_info.items() if k != "cost_breakdown"}

    return {
        "id":            pos.id,
        "strategy":      pos.strategy,
        "symbol":        pos.symbol,
        "expiry":        pos.expiry,
        "status":        pos.status,
        "opened_ist":    pos.opened_ist,
        "closed_ist":    pos.closed_ist,
        "n_lots":        pos.n_lots,
        "entry_credit":  entry_credit,
        "exit_debit":    exit_debit,
        "exit_reason":   pos.exit_reason,
        "notes":         pos.notes,
        **pnl_info,
    }


@router.get("/journal")
def get_journal(
    symbol: str = Query("NIFTY"),
    strategy: Optional[str] = Query(None),
    db: Session = Depends(get_db),
):
    """Return all closed positions as journal entries, newest first."""
    q = (
        db.query(Position)
        .filter(Position.symbol == symbol, Position.status == "closed")
    )
    if strategy:
        q = q.filter(Position.strategy == strategy)
    positions = q.order_by(Position.id.desc()).all()

    cfg = get_settings()
    from backend.api.routes.positions import _lot_size_of
    out = []
    for p in positions:
        try:
            out.append(_position_to_journal_entry(p, _lot_size_of(p, cfg), cfg.costs))
        except ContractSpecError as exc:
            # No lot size on file for this trade's entry date: list it, but
            # with no rupee figures rather than figures from a guessed lot.
            out.append({"id": p.id, "strategy": p.strategy, "symbol": p.symbol,
                        "expiry": p.expiry, "status": p.status, "entry_date": p.entry_date,
                        "spec_error": str(exc)})
    return out


@router.get("/journal/analytics")
def get_analytics(
    symbol: str = Query("NIFTY"),
    strategy: Optional[str] = Query(None),
    db: Session = Depends(get_db),
):
    """Return aggregate trade statistics for closed positions."""
    q = (
        db.query(Position)
        .filter(Position.symbol == symbol, Position.status == "closed")
    )
    if strategy:
        q = q.filter(Position.strategy == strategy)
    positions = q.order_by(Position.opened_ist.asc()).all()

    cfg = get_settings()
    from backend.api.routes.positions import _lot_size_of

    records = []
    skipped: list[dict] = []
    for pos in positions:
        try:
            lot_size = _lot_size_of(pos, cfg)
        except ContractSpecError as exc:
            skipped.append({"id": pos.id, "reason": str(exc)})
            continue
        r = position_to_trade_record(pos, lot_size, cfg.costs)
        if r is not None:
            records.append(r)

    stats = compute_journal_stats(records)
    return {
        "n_trades":        stats.n_trades,
        "n_wins":          stats.n_wins,
        "win_rate":        stats.win_rate,
        "avg_pnl_pts":     stats.avg_pnl_pts,
        "avg_pnl_inr":     stats.avg_pnl_inr,
        "total_pnl_inr":   stats.total_pnl_inr,
        "best_trade_pts":  stats.best_trade_pts,
        "worst_trade_pts": stats.worst_trade_pts,
        "current_streak":  stats.current_streak,
        "max_win_streak":  stats.max_win_streak,
        "max_loss_streak": stats.max_loss_streak,
        "avg_holding_days": stats.avg_holding_days,
        "ir_est":          stats.ir_est,
        # trades left out because no lot size is on file for their entry date
        "skipped":         skipped,
    }


@router.post("/journal/import")
async def import_xlsx(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
):
    """
    Upload an IronDesk trade log XLSX and import trades into the journal.

    Returns the number of rows inserted (duplicates are skipped).
    """
    if not file.filename or not file.filename.lower().endswith(".xlsx"):
        raise HTTPException(status_code=400, detail="Only .xlsx files are accepted.")

    cfg = get_settings()

    # Save upload to a temp file for openpyxl (it needs a seekable file)
    content = await file.read()
    with tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False) as tmp:
        tmp.write(content)
        tmp_path = Path(tmp.name)

    try:
        from backend.quant.importer import parse_xlsx, import_trades
        # Rows without a lot_size column get the primary symbol's lot size as
        # of today (the import file does not say which contract terms applied);
        # import_trades then prefers the dated spec for each row's entry date.
        records = parse_xlsx(tmp_path, default_lot_size=contracts.lot_size_for(None, None, cfg))
        if not records:
            return {"inserted": 0, "message": "No data rows found in the uploaded file."}

        inserted = import_trades(records, db, cfg.costs)
        return {
            "inserted": inserted,
            "skipped":  len(records) - inserted,
            "message":  f"Imported {inserted} trade(s). {len(records) - inserted} duplicate(s) skipped.",
        }
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except Exception as exc:
        log.error("XLSX import failed: %s", exc)
        raise HTTPException(status_code=500, detail=f"Import failed: {exc}")
    finally:
        tmp_path.unlink(missing_ok=True)
