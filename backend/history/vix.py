"""
history/vix.py — India VIX daily history into india_vix_daily.

Default (and only implemented) source: yfinance '^INDIAVIX' daily bars,
labelled source='yfinance'.  Bars go through the same cleaner as NIFTY daily
bars (backend/feed/ohlc.clean_daily_bars): rows with a missing or
non-positive price, inconsistent high/low, weekend sessions, duplicate dates
and today's still-forming bar are dropped, never repaired.  yfinance does not
publish a previous close, so prev_close is stored as NULL rather than derived.

NSE's own VIX history endpoint needs a cookie session (audit 2026-11-11), so
it is not used here.

India VIX is a 30-day index: a Tier D regime / IV-proxy series, not the IV of
a 14-DTE contract.
"""
from __future__ import annotations

import datetime as dt
import logging
from typing import Optional

import pandas as pd

from backend.feed.ohlc import clean_daily_bars

log = logging.getLogger(__name__)

YF_TICKER = "^INDIAVIX"
SOURCE_YF = "yfinance"


def rows_from_history_frame(hist: Optional[pd.DataFrame], start: dt.date, end: dt.date,
                            now_ist: Optional[dt.datetime] = None) -> tuple[list[dict], int]:
    """A yfinance .history() frame → (clean rows within [start, end], n_dropped)."""
    if hist is None or hist.empty:
        return [], 0
    raw = pd.DataFrame({
        "date": [ts.strftime("%Y-%m-%d") for ts in hist.index],
        "open": hist["Open"].values, "high": hist["High"].values,
        "low": hist["Low"].values, "close": hist["Close"].values,
    })
    raw = raw[(raw["date"] >= start.isoformat()) & (raw["date"] <= end.isoformat())]
    clean = clean_daily_bars(raw, now_ist=now_ist)
    rows = [{"date": r.date, "open": float(r.open), "high": float(r.high), "low": float(r.low),
             "close": float(r.close), "prev_close": None} for r in clean.itertuples(index=False)]
    return rows, int(len(raw) - len(rows))


def fetch_vix_yfinance(start: dt.date, end: dt.date, *, yf_module=None,
                       now_ist: Optional[dt.datetime] = None) -> tuple[list[dict], int]:
    """Download ^INDIAVIX daily bars for [start, end].  Raises on a source error
    (the CLI reports it); an empty result is returned as ([], 0)."""
    if yf_module is None:
        import yfinance as yf_module  # noqa: N813
    hist = yf_module.Ticker(YF_TICKER).history(
        start=start.isoformat(), end=(end + dt.timedelta(days=1)).isoformat(),
        interval="1d", auto_adjust=False)
    return rows_from_history_frame(hist, start, end, now_ist=now_ist)
