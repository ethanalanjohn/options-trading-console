"""
history/store.py — engine helpers and writers for the H1 history tables.

Only `HISTORY_TABLES` are ever created here (Base.metadata.create_all with
tables=…), so pointing the ingest at the live DB cannot alter an existing
table.  Writes are per trade date, in one transaction each, so an interrupted
run leaves every finished day complete and every unfinished day absent.
"""
from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Iterable, Optional

import pytz
from sqlalchemy import create_engine, delete, event, inspect, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from backend.db.models import (
    Base, BhavcopyFileLog, FoBhavcopyRow, HISTORY_TABLES, IndiaVixDaily,
)

IST = pytz.timezone("Asia/Kolkata")

STATUS_OK = "ok"
STATUS_MISSING = "holiday_or_missing"
STATUS_ERROR = "error"


def now_ist_iso() -> str:
    return dt.datetime.now(IST).isoformat(timespec="seconds")


def make_engine(db_path: str | Path, *, read_only: bool = False) -> Engine:
    """SQLite engine for an explicit file.  read_only opens with mode=ro, so
    the report can never write (and fails if the file does not exist)."""
    p = Path(db_path).resolve()
    if read_only:
        if not p.exists():
            raise FileNotFoundError(p)
        return create_engine(f"sqlite:///file:{p}?mode=ro&uri=true",
                             connect_args={"check_same_thread": False})
    eng = create_engine(f"sqlite:///{p}", connect_args={"check_same_thread": False, "timeout": 60})

    @event.listens_for(eng, "connect")
    def _pragma(conn, _):
        cur = conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA busy_timeout=60000")
        cur.close()

    return eng


def ensure_history_tables(engine: Engine) -> None:
    """Create the three H1 tables if missing.  No other table is touched."""
    Base.metadata.create_all(bind=engine, tables=list(HISTORY_TABLES))


def history_tables_present(bind) -> dict[str, bool]:
    names = set(inspect(bind).get_table_names())
    return {t.name: t.name in names for t in HISTORY_TABLES}


# ── bhavcopy ──────────────────────────────────────────────────────────────────

def replace_day(db: Session, trade_date: str, symbol: str, rows: list[dict],
                source_file: str, ingested_at: Optional[str] = None) -> int:
    """Make `rows` the only stored rows for (trade_date, symbol).

    Deleting first means a --force re-ingest (or a switch from legacy to UDiFF
    for an overlap date) can never leave two copies of a contract-day; the
    UNIQUE constraint backs this up.
    """
    stamp = ingested_at or now_ist_iso()
    db.execute(delete(FoBhavcopyRow).where(FoBhavcopyRow.trade_date == trade_date,
                                           FoBhavcopyRow.symbol == symbol))
    db.add_all(FoBhavcopyRow(**r, source_file=source_file, ingested_at=stamp) for r in rows)
    return len(rows)


def log_file(db: Session, *, trade_date: str, fmt: str, url: Optional[str], status: str,
             http_status: Optional[int] = None, rows_kept: Optional[int] = None,
             sha256: Optional[str] = None, detail: Optional[str] = None) -> None:
    """Upsert the (trade_date, format) attempt record."""
    row = db.execute(select(BhavcopyFileLog).where(
        BhavcopyFileLog.trade_date == trade_date, BhavcopyFileLog.format == fmt)).scalar_one_or_none()
    if row is None:
        row = BhavcopyFileLog(trade_date=trade_date, format=fmt)
        db.add(row)
    row.url = url
    row.status = status
    row.http_status = http_status
    row.rows_kept = rows_kept
    row.sha256 = sha256
    row.detail = detail
    row.fetched_at = now_ist_iso()


def log_by_date(db: Session, start: str, end: str) -> dict[str, list[BhavcopyFileLog]]:
    out: dict[str, list[BhavcopyFileLog]] = {}
    for r in db.execute(select(BhavcopyFileLog).where(
            BhavcopyFileLog.trade_date >= start, BhavcopyFileLog.trade_date <= end)).scalars():
        out.setdefault(r.trade_date, []).append(r)
    return out


# ── India VIX ─────────────────────────────────────────────────────────────────

def upsert_vix(db: Session, rows: Iterable[dict], source: str) -> int:
    """Insert or update india_vix_daily by date.  Returns rows written."""
    stamp = now_ist_iso()
    existing = {r.date: r for r in db.execute(select(IndiaVixDaily)).scalars()}
    n = 0
    for r in rows:
        obj = existing.get(r["date"])
        if obj is None:
            obj = IndiaVixDaily(date=r["date"])
            db.add(obj)
            existing[r["date"]] = obj
        obj.open, obj.high, obj.low, obj.close = r.get("open"), r.get("high"), r.get("low"), r["close"]
        obj.prev_close = r.get("prev_close")
        obj.source = source
        obj.ingested_at = stamp
        n += 1
    return n
