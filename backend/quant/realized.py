"""
quant/realized.py — Yang-Zhang realized volatility estimator.

Yang-Zhang (2000) uses the full OHLC bar and handles overnight gaps correctly,
making it the best single-estimator choice for a gapping index like Nifty.

Formula (§1.6 of the playbook):
    σ²_overnight  = (1/(n-1)) Σ (ln(O_i/C_{i-1}) - mean)²
    σ²_open_close = (1/(n-1)) Σ (ln(C_i/O_i)     - mean)²
    σ²_RS         = (1/n)     Σ [ ln(H_i/C_i)·ln(H_i/O_i)
                                  + ln(L_i/C_i)·ln(L_i/O_i) ]
    k             = 0.34 / (1.34 + (n+1)/(n-1))
    σ²_YZ         = σ²_overnight + k·σ²_open_close + (1-k)·σ²_RS
    rv            = √(σ²_YZ × 252)

Returns NaN if there are fewer than window+1 rows (or OHLC data is missing).
"""
from __future__ import annotations

import numpy as np
import pandas as pd


def yang_zhang(ohlc: pd.DataFrame, window: int = 20, annualize: int = 252) -> float:
    """Compute Yang-Zhang realized volatility (annualised, decimal).

    Args:
        ohlc:    DataFrame with columns [open, high, low, close] sorted ascending.
                 Must have at least window+1 rows.
        window:  look-back period in trading days.
        annualize: trading days per year for annualization.

    Returns:
        Annualised realized vol as a decimal (e.g. 0.142 = 14.2%).
        Returns np.nan if inputs are insufficient or degenerate.
    """
    required_cols = {"open", "high", "low", "close"}
    if not required_cols.issubset(ohlc.columns):
        return float("nan")

    df = ohlc[["open", "high", "low", "close"]].dropna().tail(window + 1)
    n = len(df) - 1  # number of complete bars (need prev close)
    if n < max(window, 3):
        return float("nan")

    o = df["open"].values.astype(float)
    h = df["high"].values.astype(float)
    lo = df["low"].values.astype(float)
    c = df["close"].values.astype(float)

    if np.any(o <= 0) or np.any(h <= 0) or np.any(lo <= 0) or np.any(c <= 0):
        return float("nan")

    # Align: bars 1..n with preceding close bars 0..n-1
    o_t   = o[1:]
    h_t   = h[1:]
    l_t   = lo[1:]
    c_t   = c[1:]
    c_tm1 = c[:-1]   # previous close

    # Overnight return: ln(O_t / C_{t-1})
    u = np.log(o_t / c_tm1)
    # Open-to-close return: ln(C_t / O_t)
    d = np.log(c_t / o_t)

    # Garman-Klass component (Rogers-Satchell within the bar)
    rs = (np.log(h_t / c_t) * np.log(h_t / o_t)
          + np.log(l_t / c_t) * np.log(l_t / o_t))

    k = 0.34 / (1.34 + (n + 1) / (n - 1))

    var_overnight  = np.var(u, ddof=1)
    var_open_close = np.var(d, ddof=1)
    var_rs         = np.mean(rs)

    var_yz = var_overnight + k * var_open_close + (1.0 - k) * var_rs

    if var_yz <= 0:
        return float("nan")

    return float(np.sqrt(var_yz * annualize))


def close_to_close_rv(closes: np.ndarray, window: int = 20, annualize: int = 252) -> float:
    """Simple close-to-close realized vol (fallback when OHLC is unavailable)."""
    c = np.asarray(closes, dtype=float)
    c = c[~np.isnan(c)]
    if len(c) < window + 1:
        return float("nan")
    lr = np.diff(np.log(c))[-window:]
    return float(np.std(lr, ddof=1) * np.sqrt(annualize))
