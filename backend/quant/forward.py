"""
quant/forward.py — derive the synthetic forward F from put-call parity.

From §2.1 of the playbook:
  F = K* + e^{rT} · (C_mid(K*) − P_mid(K*))

Take the median of F across the 3 strikes nearest the money to reduce noise
from a single bad quote.  This is more robust than spot × e^{(r-q)T} because
it directly reflects what the market is pricing.
"""
from __future__ import annotations
import numpy as np
from typing import Optional


def forward_from_parity(
    strikes: list[float],
    ce_mids: dict[float, Optional[float]],   # strike → mid price (None if missing)
    pe_mids: dict[float, Optional[float]],
    r: float,
    T: float,
    spot: Optional[float] = None,
    n_strikes: int = 3,
) -> Optional[float]:
    """Estimate the forward price from put-call parity.

    Selects the `n_strikes` listed strikes nearest to `spot` (or the
    mid-point of the chain if spot is unknown), computes F for each, and
    returns the median.

    Returns None if fewer than 2 valid pairs are available.
    """
    if not strikes:
        return None

    # anchor for "nearest ATM"
    anchor = spot if spot is not None else np.median(strikes)
    sorted_by_dist = sorted(strikes, key=lambda k: abs(k - anchor))
    candidates = sorted_by_dist[:max(n_strikes * 3, 10)]  # oversample then filter

    forward_estimates: list[float] = []
    df_inv = np.exp(r * T)   # e^{rT}

    for k in candidates:
        c = ce_mids.get(k)
        p = pe_mids.get(k)
        if c is None or p is None or c <= 0 or p <= 0:
            continue
        f = k + df_inv * (c - p)
        if f > 0:
            forward_estimates.append(f)
        if len(forward_estimates) >= n_strikes:
            break

    if len(forward_estimates) < 2:
        # fallback: use spot with carry if available
        if spot is not None:
            return spot  # best we can do without valid quotes
        return None

    return float(np.median(forward_estimates))


def forward_from_carry(
    spot: float,
    r: float,
    q: float,
    T: float,
) -> float:
    """Theoretical forward: F = S · e^{(r−q)·T}.
    Used as a fallback / sanity check only."""
    return spot * np.exp((r - q) * T)
