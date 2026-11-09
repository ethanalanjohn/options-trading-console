"""
quant/rnd.py — Breeden-Litzenberger risk-neutral density.

f(K) = e^{rT} · ∂²C/∂K²

evaluated numerically on a dense K-grid from the fitted smile.
The density should be non-negative everywhere and integrate to 1 ± 1e-4.
If convexity is violated at any strike, that region is flagged as
arbitrageable and the caller should not trust model-derived probabilities there.
"""
from __future__ import annotations
import logging
from typing import Callable, Optional

import numpy as np

# _trapz was added in NumPy 2.0; np.trapz was removed in 2.0
_trapz = getattr(np, "trapezoid", getattr(np, "trapz", None))

from .black76 import call_price

log = logging.getLogger(__name__)


def compute_rnd(
    smile_fn: Callable,
    F: float,
    T: float,
    r: float,
    *,
    n_points: int = 500,
    k_range: float = 0.5,       # ± 50% log-moneyness coverage
) -> dict:
    """Compute the risk-neutral density from the fitted smile.

    Returns a dict:
        K_grid:     array of strike values
        density:    array of f(K) values (risk-neutral density)
        integral:   ∫ f(K) dK  (should be ≈ 1)
        arbitrage:  True if any density value is negative (smile arbitrageable)
        mean:       first moment of density (should ≈ F·e^{-rT})
    """
    # Build a dense grid in log-moneyness space
    k_lo = np.log(F) - k_range
    k_hi = np.log(F) + k_range
    K_grid = np.exp(np.linspace(k_lo, k_hi, n_points))

    # Call prices from smile
    ivs = smile_fn(K_grid)
    # Clip to avoid solver blowup on degenerate IVs
    ivs = np.clip(ivs, 0.01, 3.0)

    C_grid = np.array([
        float(call_price(F, k, T, r, iv))
        for k, iv in zip(K_grid, ivs)
    ])

    # Numerical second derivative (Breeden-Litzenberger)
    dC2 = np.gradient(np.gradient(C_grid, K_grid), K_grid)
    density = np.exp(r * T) * dC2

    # Clip to non-negative (numerical noise can create tiny negatives at endpoints)
    density_clipped = np.maximum(density, 0.0)

    # Integrate using trapezoidal rule
    integral = float(_trapz(density_clipped, K_grid))

    # Renormalise for downstream probability calculations
    if integral > 1e-10:
        density_norm = density_clipped / integral
    else:
        density_norm = density_clipped

    arbitrage = bool(np.any(density < -1e-4))

    if arbitrage:
        log.warning(
            "RND: smile arbitrage detected (density < 0 at some strikes). "
            "POPs from this density may be unreliable."
        )

    if abs(integral - 1.0) > 1e-3:
        log.debug("RND integral = %.6f (expected ≈ 1)", integral)

    return {
        "K_grid":    K_grid,
        "density":   density_norm,
        "density_raw": density,
        "integral":  integral,
        "arbitrage": arbitrage,
        "mean":      float(_trapz(K_grid * density_norm, K_grid)),
    }


def pop_from_rnd(
    rnd: dict,
    lower: float,
    upper: float,
) -> float:
    """Probability that expiry spot ∈ (lower, upper) under the RND."""
    K = rnd["K_grid"]
    f = rnd["density"]
    mask = (K >= lower) & (K <= upper)
    if mask.sum() < 2:
        return 0.0
    return float(_trapz(f[mask], K[mask]))


def ev_from_rnd(
    rnd: dict,
    payoff_fn: Callable[[np.ndarray], np.ndarray],
) -> float:
    """Expected value of payoff_fn(S_T) under the RND."""
    K = rnd["K_grid"]
    f = rnd["density"]
    pnl = payoff_fn(K)
    return float(_trapz(pnl * f, K))


def cvar_from_rnd(
    rnd: dict,
    payoff_fn: Callable[[np.ndarray], np.ndarray],
    pct: float = 0.05,
) -> float:
    """CVaR at `pct` (e.g. 0.05 → worst 5%) of the payoff distribution."""
    K = rnd["K_grid"]
    f = rnd["density"]
    pnl = payoff_fn(K)

    # Sort by payoff ascending; cumulative density = bad-tail probability
    order = np.argsort(pnl)
    pnl_s = pnl[order]
    f_s   = f[order]
    K_s   = K[order]
    cum   = np.cumsum(f_s * np.gradient(K_s))
    # clamp to pct
    in_tail = cum <= pct
    if in_tail.sum() < 2:
        return float(pnl_s[0])
    return float(_trapz(pnl_s[in_tail] * f_s[in_tail], K_s[in_tail]) / max(cum[in_tail][-1], 1e-12))
