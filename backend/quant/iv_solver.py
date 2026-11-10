"""
quant/iv_solver.py — solve implied volatility from option mid-price.

Strategy:
  1. Quick sanity checks (min price, spread width).
  2. Newton-Raphson when |Δ| ∈ [0.05, 0.95] — converges in 3-5 iterations.
  3. Brent's method on [lo, hi] as fallback — always converges if a root exists.
  4. Return None (not an exception) when no solution is found — callers must
     handle None gracefully and log the failure for the calibration table.
"""
from __future__ import annotations
import logging
from typing import Optional

import numpy as np
from scipy.optimize import brentq

from .black76 import price as b76_price, vega as b76_vega, call_delta, put_delta

log = logging.getLogger(__name__)

# Defaults only; the engine (quant/pricing.py) passes [quant].solver_iv_lo/hi.
_IV_LO   = 0.01
_IV_HI   = 3.0
_TOL     = 1e-6
_MAX_NEWTON = 50


def _sanitise(mid: Optional[float], min_price: float) -> Optional[float]:
    if mid is None or not np.isfinite(mid) or mid < min_price:
        return None
    return float(mid)


def iv_from_mid(
    F: float,
    K: float,
    T: float,
    r: float,
    mid: Optional[float],
    opt_type: str,
    *,
    lo: float = _IV_LO,
    hi: float = _IV_HI,
    min_price: float = 0.5,
    bid: Optional[float] = None,
    ask: Optional[float] = None,
    max_spread_pct: float = 0.12,
    tol: float = _TOL,
) -> Optional[float]:
    """Return implied vol (decimal) or None if unsolvable/filtered.

    Filters applied before solving:
      - mid < min_price: skip (noise)
      - spread / mid > max_spread_pct: skip (too wide; if bid/ask available)
    """
    mid = _sanitise(mid, min_price)
    if mid is None:
        return None

    # spread filter (only when bid/ask are both present)
    if bid is not None and ask is not None and bid > 0 and ask > 0:
        spread = ask - bid
        if mid > 0 and spread / mid > max_spread_pct:
            return None

    if T <= 0 or F <= 0 or K <= 0:
        return None

    ot = opt_type.upper()
    fn = lambda sig: float(b76_price(F, K, T, r, sig, ot)) - mid

    # --- 1. bounds check ---
    try:
        lo_val = fn(lo)
        hi_val = fn(hi)
    except Exception:
        return None

    if lo_val * hi_val > 0:
        # root not bracketed — mid is outside the [lo, hi] price range
        return None

    # --- 2. Newton-Raphson (fast path) ---
    try:
        sig = _newton(F, K, T, r, mid, ot, tol=tol, lo=lo, hi=hi)
        if sig is not None:
            return sig
    except Exception:
        pass

    # --- 3. Brent fallback ---
    try:
        return float(brentq(fn, lo, hi, xtol=tol, maxiter=200))
    except Exception:
        return None


def _newton(
    F: float, K: float, T: float, r: float,
    mid: float, opt_type: str,
    init_sigma: float = 0.3,
    tol: float = _TOL,
    lo: float = _IV_LO,
    hi: float = _IV_HI,
) -> Optional[float]:
    """Newton-Raphson, clamped to [lo, hi].  Returns None if delta is outside
    [0.02, 0.98] (unstable) so Brent takes over."""
    ot = opt_type.upper()
    sig = min(max(init_sigma, lo), hi)
    for _ in range(_MAX_NEWTON):
        px  = float(b76_price(F, K, T, r, sig, ot))
        v   = float(b76_vega(F, K, T, r, sig))
        if abs(v) < 1e-12:
            return None
        step = (px - mid) / v
        sig -= step
        sig = max(lo, min(hi, sig))
        if abs(step) < tol:
            # verify delta is in a stable region
            d = abs(float(call_delta(F, K, T, r, sig) if ot.startswith("C")
                          else put_delta(F, K, T, r, sig)))
            if d < 0.02 or d > 0.98:
                return None  # let Brent handle deep wing
            return sig
    return None


def batch_iv(
    F: float,
    strikes: list[float],
    T: float,
    r: float,
    mids: dict[tuple[float, str], Optional[float]],
    *,
    bids: dict[tuple[float, str], Optional[float]] | None = None,
    asks: dict[tuple[float, str], Optional[float]] | None = None,
    min_price: float = 0.5,
    max_spread_pct_atm: float = 0.06,
    max_spread_pct_wing: float = 0.12,
    lo: float = _IV_LO,
    hi: float = _IV_HI,
) -> dict[tuple[float, str], Optional[float]]:
    """Solve IV for every (strike, opt_type) pair in one pass.

    Returns {(strike, opt_type): iv_or_None}.
    ATM strikes (within 3% of F) use the tighter spread filter.
    `lo`/`hi` bound the solver ([quant].solver_iv_lo/hi via pricing.implied_vols).
    """
    result: dict[tuple[float, str], Optional[float]] = {}
    for strike in strikes:
        for ot in ("CE", "PE"):
            key = (strike, ot)
            mid = mids.get(key)
            bid = (bids or {}).get(key)
            ask = (asks or {}).get(key)
            near_atm = abs(strike / F - 1.0) < 0.03
            spread_pct = max_spread_pct_atm if near_atm else max_spread_pct_wing
            result[key] = iv_from_mid(
                F, strike, T, r, mid, ot,
                bid=bid, ask=ask,
                max_spread_pct=spread_pct,
                min_price=min_price,
                lo=lo, hi=hi,
            )
    return result
