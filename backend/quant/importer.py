"""
quant/importer.py — XLSX / CSV trade log import for the IronDesk journal.

Expected XLSX column names (case-insensitive, extra columns ignored):

  Required:
    strategy_name  — e.g. "iron_fly_6pct"
    expiry         — "YYYY-MM-DD" or Excel date
    opened_date    — "YYYY-MM-DD" or Excel date
    n_lots         — integer
    entry_credit   — net pts collected (positive)

  Optional:
    symbol         — default "NIFTY"
    closed_date    — "YYYY-MM-DD" (omit → position stays open after import)
    exit_debit     — net pts paid to close (0 = expired worthless)
    lot_size       — override; omitted → the [contracts.<symbol>] spec as of
                     opened_date (or the default_lot_size the caller passes)
    exit_reason    — e.g. "profit_target"
    notes          — free text

One row = one position/trade.  Existing positions with the same
(symbol, strategy_name, expiry, opened_date) are skipped to avoid duplicates.
"""
from __future__ import annotations

import datetime as dt
import logging
from pathlib import Path
from typing import Optional

log = logging.getLogger(__name__)

REQUIRED_COLS = {"strategy_name", "expiry", "opened_date", "n_lots", "entry_credit"}


# ── XLSX parser ────────────────────────────────────────────────────────────────

def _parse_date(value) -> Optional[str]:
    """Convert various date representations to ISO "YYYY-MM-DD" string."""
    if value is None:
        return None
    if isinstance(value, (dt.date, dt.datetime)):
        return value.strftime("%Y-%m-%d")
    s = str(value).strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%m/%d/%Y"):
        try:
            return dt.datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return s  # return as-is; validation will catch bad formats


def parse_xlsx(path: str | Path, default_lot_size: Optional[int] = None) -> list[dict]:
    """
    Parse an IronDesk trade log XLSX and return a list of row dicts.

    Raises ValueError if required columns are missing.
    Each returned dict has normalised keys; optional missing fields are None.
    """
    try:
        import openpyxl
    except ImportError as exc:
        raise ImportError("openpyxl is required for XLSX import: pip install openpyxl") from exc

    wb = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
    ws = wb.active

    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        return []

    # Header row (first non-empty row)
    header = [str(c).strip().lower() if c is not None else "" for c in rows[0]]

    missing = REQUIRED_COLS - set(header)
    if missing:
        raise ValueError(
            f"XLSX missing required columns: {', '.join(sorted(missing))}. "
            f"Found: {', '.join(c for c in header if c)}"
        )

    def _col(row, name: str):
        try:
            idx = header.index(name)
            return row[idx]
        except (ValueError, IndexError):
            return None

    records = []
    for i, raw in enumerate(rows[1:], start=2):
        if all(v is None for v in raw):
            continue  # skip blank rows

        try:
            entry_credit = float(_col(raw, "entry_credit") or 0)
            n_lots       = int(float(_col(raw, "n_lots") or 1))
            exit_debit_raw = _col(raw, "exit_debit")
            exit_debit   = float(exit_debit_raw) if exit_debit_raw is not None else 0.0
            lot_size_raw = _col(raw, "lot_size")
            # None → resolved per row from the contract spec in import_trades
            lot_size     = int(float(lot_size_raw)) if lot_size_raw is not None else default_lot_size

            records.append({
                "strategy_name": str(_col(raw, "strategy_name") or "").strip(),
                "symbol":        str(_col(raw, "symbol") or "NIFTY").strip() or "NIFTY",
                "expiry":        _parse_date(_col(raw, "expiry")),
                "opened_date":   _parse_date(_col(raw, "opened_date")),
                "closed_date":   _parse_date(_col(raw, "closed_date")),
                "n_lots":        n_lots,
                "lot_size":      lot_size,
                "entry_credit":  entry_credit,
                "exit_debit":    exit_debit,
                "exit_reason":   str(_col(raw, "exit_reason") or "").strip() or None,
                "notes":         str(_col(raw, "notes") or "").strip() or None,
            })
        except Exception as exc:
            log.warning("Row %d skipped — parse error: %s", i, exc)
            continue

    return records


# ── DB import helper ───────────────────────────────────────────────────────────

def import_trades(
    records: list[dict],
    db,
    costs_cfg,
    default_symbol: str = "NIFTY",
) -> int:
    """
    Insert parsed trade records into the Position table.

    Computes round-trip costs and net P&L for each row.
    Skips rows that already exist (same symbol + strategy + expiry + opened_date).
    Returns the number of rows actually inserted.
    """
    from backend.db.models import Position
    from .costs import compute_round_trip_cost
    from .contracts import lot_size_for, ContractSpecError

    inserted = 0
    for rec in records:
        symbol       = rec.get("symbol") or default_symbol
        strategy     = rec.get("strategy_name") or ""
        expiry       = rec.get("expiry") or ""
        opened_date  = rec.get("opened_date") or ""
        entry_credit = float(rec.get("entry_credit") or 0)
        exit_debit   = float(rec.get("exit_debit") or 0)
        n_lots       = int(rec.get("n_lots") or 1)
        closed_date  = rec.get("closed_date")
        # Lot size: the row's own column, else the contract spec in force on
        # the row's entry date.  Never a literal.
        if rec.get("lot_size"):
            lot_size = int(rec["lot_size"])
        else:
            try:
                lot_size = lot_size_for(symbol, opened_date or None)
            except ContractSpecError as exc:
                raise ValueError(f"row {strategy} {expiry} {opened_date}: {exc}") from exc

        # Dedup check
        existing = (
            db.query(Position)
            .filter(
                Position.symbol     == symbol,
                Position.strategy   == strategy,
                Position.expiry     == expiry,
                Position.opened_ist.like(f"{opened_date}%"),
            )
            .first()
        )
        if existing is not None:
            log.debug("Skipping duplicate: %s %s %s %s", symbol, strategy, expiry, opened_date)
            continue

        # Compute costs and P&L
        costs = compute_round_trip_cost(
            entry_credit_pts=entry_credit,
            exit_debit_pts=exit_debit,
            n_lots=n_lots,
            lot_size=lot_size,
            costs_cfg=costs_cfg,
        )
        gross_pnl_inr = (entry_credit - exit_debit) * lot_size * n_lots
        net_pnl_inr   = gross_pnl_inr - costs.total

        status = "closed" if closed_date else "paper"

        pos = Position(
            strategy=strategy,
            symbol=symbol,
            expiry=expiry,
            status=status,
            opened_ist=opened_date,
            closed_ist=closed_date,
            n_lots=n_lots,
            entry_credit=entry_credit,
            exit_debit=exit_debit if exit_debit else None,
            realized_pnl=round(gross_pnl_inr, 2),
            costs=round(costs.total, 2),
            net_pnl=round(net_pnl_inr, 2),
            exit_reason=rec.get("exit_reason"),
            notes=rec.get("notes"),
        )
        db.add(pos)
        inserted += 1

    if inserted:
        db.commit()

    return inserted
