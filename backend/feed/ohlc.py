"""
feed/ohlc.py — daily index OHLC history (feed-independent).

Realized vol, ADX, trend and expiry settlement all read the daily_ohlc table,
so a silent gap there corrupts every downstream number.  This module is the
single place that fetches and validates those bars.
"""
from __future__ import annotations
import datetime as dt
import logging

import pandas as pd
import pytz

log = logging.getLogger(__name__)
IST = pytz.timezone("Asia/Kolkata")

_YAHOO_TICKER = {"NIFTY": "^NSEI", "BANKNIFTY": "^NSEBANK"}
_COLS = ["date", "open", "high", "low", "close"]
# Yahoo can show today's bar while the session is still running; only accept
# it once the close has had a few minutes to settle.
_BAR_FINAL_AFTER = dt.time(15, 35)


def clean_daily_bars(df: pd.DataFrame, now_ist: dt.datetime | None = None) -> pd.DataFrame:
    """Keep only complete, internally consistent weekday bars, sorted by date.

    Drops: rows with a missing/non-positive price, rows where high/low do not
    bracket open/close, weekend rows (Muhurat one-hour sessions), duplicate
    dates, and today's bar while it may still be forming.
    """
    if df is None or df.empty:
        return pd.DataFrame(columns=_COLS)
    now_ist = now_ist or dt.datetime.now(IST)
    out = df[_COLS].copy()
    out["date"] = out["date"].astype(str).str[:10]
    for c in ("open", "high", "low", "close"):
        out[c] = pd.to_numeric(out[c], errors="coerce")
    out = out.dropna()
    out = out[(out[["open", "high", "low", "close"]] > 0).all(axis=1)]
    eps = 1e-6
    out = out[
        (out["high"] + eps >= out[["open", "close", "low"]].max(axis=1))
        & (out["low"] - eps <= out[["open", "close", "high"]].min(axis=1))
    ]
    dates = pd.to_datetime(out["date"], errors="coerce")
    out = out[dates.notna() & (dates.dt.weekday < 5)]
    today = now_ist.date().isoformat()
    if now_ist.time() < _BAR_FINAL_AFTER:
        out = out[out["date"] < today]
    else:
        out = out[out["date"] <= today]
    out = out.drop_duplicates(subset="date", keep="last").sort_values("date")
    for c in ("open", "high", "low", "close"):
        out[c] = out[c].round(2)
    return out.reset_index(drop=True)


def fetch_daily_ohlc(symbol: str = "NIFTY", days: int = 300) -> pd.DataFrame:
    """Cleaned daily bars covering at least `days` trading days.

    Returns an empty frame (never raises) when the source is unavailable.
    """
    ticker = _YAHOO_TICKER.get(symbol.upper())
    if ticker is None:
        log.warning("fetch_daily_ohlc: no price-history ticker for %s", symbol)
        return pd.DataFrame(columns=_COLS)
    try:
        import yfinance as yf
        start = dt.datetime.now(IST).date() - dt.timedelta(days=int(days * 1.6) + 15)
        hist = yf.Ticker(ticker).history(start=start.isoformat(), interval="1d", auto_adjust=False)
    except Exception as exc:
        log.warning("fetch_daily_ohlc: %s history fetch failed: %s", ticker, exc)
        return pd.DataFrame(columns=_COLS)
    if hist is None or hist.empty:
        return pd.DataFrame(columns=_COLS)
    raw = pd.DataFrame({
        "date": [ts.strftime("%Y-%m-%d") for ts in hist.index],
        "open": hist["Open"].values, "high": hist["High"].values,
        "low": hist["Low"].values, "close": hist["Close"].values,
    })
    return clean_daily_bars(raw)
