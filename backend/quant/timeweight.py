"""
quant/timeweight.py — WEEKEND_WEIGHT calibration.

Calibrate the weekend_weight by minimising the sum-of-squared errors between
Friday-close and Monday-open ATM IV, under the assumption that all of the
IV change is attributable to the different time-weight of the weekend.

Rationale (§1.7): a weekend counts as `weekend_weight` weighted days in the
pricing formula.  If we price correctly, ATM IV should be the same on Friday
close and Monday open *after* adjusting for the changed effective DTE.  The
best weekend_weight is the one that makes the re-priced Friday-close IV equal
to Monday-open IV on average.

Requires at least `min_pairs` (default 8) Friday/Monday pairs.
Returns the default if underdetermined (< min_pairs), with a warning.
"""
from __future__ import annotations
import logging
from typing import Optional

import numpy as np
from scipy.optimize import minimize_scalar

log = logging.getLogger(__name__)


def calibrate_weekend_weight(
    fri_dte_cal: list[float],      # calendar DTE on each Friday close
    fri_iv_atm: list[float],       # ATM IV on each Friday close (decimal)
    mon_iv_atm: list[float],       # ATM IV on corresponding Monday open (decimal)
    *,
    default: float = 0.45,
    min_pairs: int = 8,
    weight_lo: float = 0.10,
    weight_hi: float = 1.00,
) -> dict:
    """Minimise SSE between re-scaled Friday IV and Monday IV.

    For each Fri/Mon pair with effective DTE T_fri and T_mon:
        The smile IV scales roughly as σ ∝ 1/√T_eff, so
        IV_fri_adjusted = IV_fri * √(T_fri_eff / T_mon_eff)
    where T_fri_eff uses the candidate weekend_weight for the Sat+Sun days.

    The best weight minimises Σ (IV_fri_adjusted - IV_mon)².

    Returns:
        {weekend_weight, sse, n_pairs, underdetermined}
    """
    n = min(len(fri_dte_cal), len(fri_iv_atm), len(mon_iv_atm))
    if n < min_pairs:
        log.warning(
            "calibrate_weekend_weight: only %d pairs (need %d); "
            "returning default %.2f", n, min_pairs, default
        )
        return {
            "weekend_weight": default,
            "sse": float("nan"),
            "n_pairs": n,
            "underdetermined": True,
        }

    fri_dte = np.array(fri_dte_cal[:n], dtype=float)
    fri_iv  = np.array(fri_iv_atm[:n], dtype=float)
    mon_iv  = np.array(mon_iv_atm[:n], dtype=float)

    # T_eff for Friday close: (dte_cal - 2*weekend_weight) / 252
    # (subtract the 2 weekend days Sat+Sun, replaced by weighted equivalents)
    # T_eff for Monday open: (dte_cal - 3 + 3*weekend_weight) / 252
    # This is approximate; the exact computation uses dte_effective() from calendar.py

    def sse(w: float) -> float:
        T_fri_eff = np.maximum((fri_dte - 2.0 * (1.0 - w)) / 252.0, 1e-6)
        T_mon_eff = np.maximum((fri_dte - 3.0 + 3.0 * w) / 252.0, 1e-6)
        iv_adj = fri_iv * np.sqrt(T_fri_eff / T_mon_eff)
        return float(np.sum((iv_adj - mon_iv) ** 2))

    result = minimize_scalar(sse, bounds=(weight_lo, weight_hi), method="bounded")
    best_w = float(np.clip(result.x, weight_lo, weight_hi))
    best_sse = float(result.fun)

    log.info(
        "Weekend weight calibrated: %.3f  (SSE=%.6f, n=%d pairs)",
        best_w, best_sse, n
    )
    return {
        "weekend_weight": best_w,
        "sse": best_sse,
        "n_pairs": n,
        "underdetermined": False,
    }
