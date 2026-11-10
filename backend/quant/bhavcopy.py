"""
quant/bhavcopy.py — NSE bhavcopy (end-of-day option chain) parser.

NSE publishes daily bhavcopies at:
  https://www.nseindia.com/market-data/securities-available-for-trading

The OPTIDX bhavcopy CSV format (as of 2025):

  INSTRUMENT,SYMBOL,EXPIRY_DT,STRIKE_PR,OPTION_TYP,OPEN,HIGH,LOW,CLOSE,
  SETTLE_PR,CONTRACTS,VAL_INLAKH,OPEN_INT,CHG_IN_OI,TIMESTAMP

Date columns:
  EXPIRY_DT  — "28-AUG-2025"   (dd-MON-yyyy)
  TIMESTAMP  — "28-AUG-2025"   (trade date)

Usage:
    df = parse_bhavcopy_csv("fo28AUG2025bhav.csv", symbol="NIFTY")
    rows = bhavcopy_to_chain_rows(df)
    n = import_bhavcopy_rows(rows, db)
"""
from __future__ import annotations

import datetime as dt
import io
import logging
from pathlib import Path
from typing import Optional

import pandas as pd

from backend.feed.calendar import SESSION_CLOSE

log = logging.getLogger(__name__)

# Column aliases: NSE has used slightly different headers across years
_COL_ALIASES: dict[str, list[str]] = {
    "instrument": ["INSTRUMENT", "INSTRUMENT_TYPE"],
    "symbol":     ["SYMBOL"],
    "expiry_dt":  ["EXPIRY_DT", "EXPIRY_DATE"],
    "strike":     ["STRIKE_PR", "STRIKE_PRICE", "STRIKE"],
    "opt_type":   ["OPTION_TYP", "OPTION_TYPE"],
    "open":       ["OPEN"],
    "high":       ["HIGH"],
    "low":        ["LOW"],
    "close":      ["CLOSE"],
    "settle":     ["SETTLE_PR", "SETTLE_PRICE"],
    "contracts":  ["CONTRACTS"],
    "oi":         ["OPEN_INT", "OI"],
    "chg_oi":     ["CHG_IN_OI"],
    "timestamp":  ["TIMESTAMP", "DATE"],
}

_MONTH_MAP = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}


def _parse_nse_date(value) -> Optional[dt.date]:
    """Parse NSE date strings like '28-AUG-2025' or '2025-08-28'."""
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    s = str(value).strip()
    # dd-MON-yyyy
    parts = s.split("-")
    if len(parts) == 3 and parts[1].upper() in _MONTH_MAP:
        try:
            return dt.date(int(parts[2]), _MONTH_MAP[parts[1].upper()], int(parts[0]))
        except ValueError:
            pass
    # ISO
    try:
        return dt.date.fromisoformat(s[:10])
    except Exception:
        return None


def _resolve_col(df_cols: list[str], canonical: str) -> Optional[str]:
    """Return the actual column name in df that matches the canonical alias list."""
    upper_map = {c.upper().strip(): c for c in df_cols}
    for alias in _COL_ALIASES[canonical]:
        if alias.upper() in upper_map:
            return upper_map[alias.upper()]
    return None


def parse_bhavcopy_csv(
    source,
    symbol: str = "NIFTY",
) -> pd.DataFrame:
    """
    Parse one NSE OPTIDX bhavcopy CSV file.

    source  — file path (str / Path) or bytes-like object
    symbol  — filter to this underlying (e.g. "NIFTY")

    Returns a DataFrame with standardised columns:
      trade_date, expiry_date, strike, opt_type, open, high, low, close,
      settle, contracts, oi, chg_oi
    or raises ValueError if required columns are absent.
    """
    if isinstance(source, (str, Path)):
        raw = pd.read_csv(str(source), skipinitialspace=True)
    else:
        raw = pd.read_csv(io.BytesIO(source) if isinstance(source, bytes) else source,
                          skipinitialspace=True)

    raw.columns = [c.strip() for c in raw.columns]

    # Resolve each required column
    def _get(name: str) -> str:
        col = _resolve_col(list(raw.columns), name)
        if col is None:
            raise ValueError(
                f"Bhavcopy missing column '{name}' "
                f"(expected one of {_COL_ALIASES[name]}). "
                f"Found columns: {list(raw.columns)}"
            )
        return col

    instrument_col = _get("instrument")
    symbol_col     = _get("symbol")
    expiry_col     = _get("expiry_dt")
    strike_col     = _get("strike")
    opttype_col    = _get("opt_type")
    close_col      = _get("close")
    timestamp_col  = _get("timestamp")

    # Optional columns
    oi_col       = _resolve_col(list(raw.columns), "oi")
    chg_oi_col   = _resolve_col(list(raw.columns), "chg_oi")
    open_col     = _resolve_col(list(raw.columns), "open")
    settle_col   = _resolve_col(list(raw.columns), "settle")
    contracts_col= _resolve_col(list(raw.columns), "contracts")

    # Filter: OPTIDX instrument only, target symbol
    mask = (
        raw[instrument_col].str.strip().str.upper() == "OPTIDX"
    ) & (
        raw[symbol_col].str.strip().str.upper() == symbol.upper()
    )
    df = raw[mask].copy()

    if df.empty:
        return pd.DataFrame(columns=[
            "trade_date", "expiry_date", "strike", "opt_type",
            "open", "close", "settle", "contracts", "oi", "chg_oi",
        ])

    # Normalise
    df["trade_date"]  = df[timestamp_col].apply(_parse_nse_date)
    df["expiry_date"] = df[expiry_col].apply(_parse_nse_date)
    df["strike"]      = pd.to_numeric(df[strike_col], errors="coerce")
    df["opt_type"]    = df[opttype_col].str.strip().str.upper()
    df["close"]       = pd.to_numeric(df[close_col], errors="coerce")
    df["open"]        = pd.to_numeric(df[open_col], errors="coerce") if open_col else float("nan")
    df["settle"]      = pd.to_numeric(df[settle_col], errors="coerce") if settle_col else float("nan")
    df["contracts"]   = pd.to_numeric(df[contracts_col], errors="coerce") if contracts_col else 0
    df["oi"]          = pd.to_numeric(df[oi_col], errors="coerce") if oi_col else 0
    df["chg_oi"]      = pd.to_numeric(df[chg_oi_col], errors="coerce") if chg_oi_col else 0

    return df[["trade_date", "expiry_date", "strike", "opt_type",
               "open", "close", "settle", "contracts", "oi", "chg_oi"]].reset_index(drop=True)


def bhavcopy_to_chain_rows(df: pd.DataFrame) -> list[dict]:
    """
    Convert a parsed bhavcopy DataFrame to a list of ChainRow-compatible dicts.

    Each dict has: strike, opt_type, ltp, oi, trade_date, expiry_date.
    Use for building synthetic ChainSnapshot + ChainRow DB rows.
    """
    rows = []
    for _, row in df.iterrows():
        trade_date  = row["trade_date"]
        expiry_date = row["expiry_date"]
        if trade_date is None or expiry_date is None:
            continue
        strike = row.get("strike")
        if strike is None or (isinstance(strike, float) and pd.isna(strike)):
            continue
        rows.append({
            "trade_date":  trade_date.isoformat() if hasattr(trade_date, "isoformat") else str(trade_date),
            "expiry_date": expiry_date.isoformat() if hasattr(expiry_date, "isoformat") else str(expiry_date),
            "strike":      float(strike),
            "opt_type":    str(row.get("opt_type", "")).upper(),
            "ltp":         float(row.get("close", 0) or 0),
            "oi":          int(row.get("oi", 0) or 0),
        })
    return rows


def import_bhavcopy_rows(rows: list[dict], db, symbol: str = "NIFTY") -> int:
    """
    Persist bhavcopy chain rows as ChainSnapshot + ChainRow entries in the DB.

    Groups rows by (trade_date, expiry_date) and creates one snapshot per group.
    Skips dates that already have a snapshot for the same (symbol, expiry, ts_utc).
    Returns the number of ChainRow rows inserted.
    """
    from backend.db.models import ChainSnapshot as SnapModel, ChainRow

    if not rows:
        return 0

    # Group by (trade_date, expiry_date)
    groups: dict[tuple, list[dict]] = {}
    for row in rows:
        key = (row["trade_date"], row["expiry_date"])
        groups.setdefault(key, []).append(row)

    inserted = 0
    for (trade_date, expiry_date), group_rows in groups.items():
        ts_utc = f"{trade_date}T00:00:00"
        # Skip if snapshot already exists
        existing = (
            db.query(SnapModel)
            .filter(
                SnapModel.symbol  == symbol,
                SnapModel.expiry  == expiry_date,
                SnapModel.ts_utc  == ts_utc,
            )
            .first()
        )
        if existing is not None:
            continue

        snap = SnapModel(
            ts_utc=ts_utc,
            ts_ist=f"{trade_date}T{SESSION_CLOSE.strftime('%H:%M')}:00",
            symbol=symbol,
            expiry=expiry_date,
            source="bhavcopy",
            status="ok",
        )
        db.add(snap)
        db.flush()

        for cr in group_rows:
            row = ChainRow(
                snapshot_id=snap.id,
                strike=cr["strike"],
                opt_type=cr["opt_type"],
                ltp=cr["ltp"],
                mid=cr["ltp"],
                oi=cr["oi"],
            )
            db.add(row)
            inserted += 1

    if inserted:
        db.commit()

    return inserted
