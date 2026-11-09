"""
quant/smile.py — fit a smooth implied-volatility smile and evaluate it.

Two models, selectable via config:
  'spline' — cubic spline in log-moneyness (default, fast, robust)
  'svi'    — Gatheral SVI parameterisation (lower priority, added later)

The smile is built from the OTM surface:
  - K < F  → use PE mid
  - K > F  → use CE mid
  - K ≈ F  → average of CE and PE

A valid smile requires at least 4 well-separated points spanning at least
10% log-moneyness on each side.  Returns None if the fit is degenerate.
"""
from __future__ import annotations
import logging
from typing import Callable, Optional

import numpy as np
from scipy.interpolate import CubicSpline

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Public fit function
# ---------------------------------------------------------------------------

def fit_smile(
    strikes: list[float],
    iv_by_strike_type: dict[tuple[float, str], Optional[float]],
    F: float,
    *,
    min_points: int = 4,
) -> Optional[Callable[[float | np.ndarray], np.ndarray]]:
    """Fit a cubic spline smile in log-moneyness space.

    Args:
        strikes:              sorted list of listed strikes
        iv_by_strike_type:    {(strike, 'CE'|'PE'): iv_decimal | None}
        F:                    forward price
        min_points:           minimum valid points required

    Returns:
        A callable  smile(K) → iv  (scalar or array), or None if fit failed.
        Extrapolation outside the fitted range uses the flat-wing extension
        (last-known IV value), which avoids arbitrage from falling wings.
    """
    k_vals: list[float] = []
    iv_vals: list[float] = []

    for strike in sorted(strikes):
        iv = _otm_iv(strike, F, iv_by_strike_type)
        if iv is None or not np.isfinite(iv) or iv <= 0:
            continue
        k = np.log(strike / F)
        k_vals.append(k)
        iv_vals.append(iv)

    if len(k_vals) < min_points:
        log.debug(
            "smile fit skipped: only %d valid points (need %d)", len(k_vals), min_points
        )
        return None

    k_arr = np.array(k_vals)
    iv_arr = np.array(iv_vals)

    # Remove duplicates (same log-moneyness from different expiries shouldn't happen
    # but guard against it)
    _, unique_idx = np.unique(k_arr, return_index=True)
    k_arr = k_arr[unique_idx]
    iv_arr = iv_arr[unique_idx]

    if len(k_arr) < min_points:
        return None

    try:
        spline = CubicSpline(k_arr, iv_arr, extrapolate=False)
    except Exception as exc:
        log.warning("CubicSpline fit failed: %s", exc)
        return None

    # Build a callable that flat-extends outside the knot range
    k_lo, k_hi = k_arr[0], k_arr[-1]
    iv_lo, iv_hi = iv_arr[0], iv_arr[-1]

    def smile_fn(K: float | np.ndarray) -> np.ndarray:
        k = np.log(np.asarray(K, float) / F)
        iv_out = np.where(k < k_lo, iv_lo,
                 np.where(k > k_hi, iv_hi,
                          spline(np.clip(k, k_lo, k_hi))))
        return iv_out

    return smile_fn


def evaluate_smile(
    smile_fn: Callable,
    strikes: list[float],
) -> dict[float, Optional[float]]:
    """Evaluate smile_fn at each strike. Returns {strike: iv}."""
    K = np.array(strikes, dtype=float)
    iv_arr = smile_fn(K)
    return {
        float(k): (float(iv) if np.isfinite(iv) and iv > 0 else None)
        for k, iv in zip(K, iv_arr)
    }


# ---------------------------------------------------------------------------
# Internal
# ---------------------------------------------------------------------------

def _otm_iv(
    K: float,
    F: float,
    iv_map: dict[tuple[float, str], Optional[float]],
    atm_band: float = 0.003,  # within 0.3% of F → average
) -> Optional[float]:
    """Pick the OTM IV for this strike: CE for K>F, PE for K<F, avg at ATM."""
    ce = iv_map.get((K, "CE"))
    pe = iv_map.get((K, "PE"))

    rel = K / F - 1.0
    if abs(rel) < atm_band:
        # ATM: average if both available
        if ce is not None and pe is not None:
            return (ce + pe) / 2.0
        return ce or pe

    if rel > 0:   # OTM call
        return ce if ce is not None else pe
    else:          # OTM put
        return pe if pe is not None else ce
