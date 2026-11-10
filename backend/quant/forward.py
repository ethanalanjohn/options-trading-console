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
    q: Optional[float] = None,
    return_count: bool = False,
):
    """Estimate the forward price from put-call parity.

    Selects the `n_strikes` listed strikes nearest to `spot` (or the
    mid-point of the chain if spot is unknown), computes F for each, and
    returns the median.

    Fewer than 2 valid pairs: the carry forward S·e^{(r−q)T} when `q` is
    given (the engine always passes it), else the raw spot (legacy), else
    None.  With `return_count=True` returns (forward, n_valid_pairs).

    Callers should go through `backend.quant.pricing.forward`, which also
    reports which source was used.
    """
    def _ret(f, n):
        return (f, n) if return_count else f

    if not strikes:
        return _ret(None, 0)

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

    n_valid = len(forward_estimates)
    if n_valid < 2:
        # fallback: carry forward when the dividend yield is known, else spot
        if spot is not None:
            if q is not None:
                return _ret(float(forward_from_carry(spot, r, q, T)), n_valid)
            return _ret(float(spot), n_valid)  # legacy: best we can do without q
        return _ret(None, n_valid)

    return _ret(float(np.median(forward_estimates)), n_valid)


def forward_from_carry(
    spot: float,
    r: float,
    q: float,
    T: float,
) -> float:
    """Theoretical forward: F = S · e^{(r−q)·T}.
    The parity fallback (and the backtest / positions model paths, which
    have no chain to read parity from)."""
    return float(spot * np.exp((r - q) * T))
