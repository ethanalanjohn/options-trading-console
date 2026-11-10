"""
quant/black76.py — Black-76 option pricing and Greeks, vectorised over K.

NUMERICAL KERNEL ONLY.  Application code must not import this module:
`backend/quant/pricing.py` is the one pricing engine, applies the unit
conventions (vega per vol point, theta per clock day, time-to-expiry clock,
rate from settings, leg signs) and is what every consumer calls.  Only
pricing.py and iv_solver.py (its root finder) import black76 — enforced by
tests/test_pricing.py.

Black-76 prices options on a forward F instead of the spot, using:
    d1 = [ln(F/K) + σ²T/2] / (σ√T)
    d2 = d1 − σ√T

All functions accept numpy arrays or scalars. The discount factor e^{-rT}
collapses to 1 as r→0 (no dividend adjustment needed here; carry is already
baked into the forward).

Greeks are returned per-unit (i.e. not multiplied by lot-size or notional).
Vega is per 1.00 of vol (divide by 100 for per 1 vol-point).

Invariants (enforced by property tests in test_m2.py):
  - Put-call parity: C − P == e^{-rT}(F − K) to 1e-8
  - 0 ≤ Δ_call ≤ e^{-rT};  −e^{-rT} ≤ Δ_put ≤ 0
  - Γ_call == Γ_put,  Vega_call == Vega_put,  both > 0
  - C strictly decreasing in K;  P strictly increasing in K
  - ∂²C/∂K² ≥ 0  (no calendar spread arbitrage)
  - round-trip: iv_solve(price(σ)) == σ to 1e-6  (tested in iv_solver.py)
"""
from __future__ import annotations
import numpy as np
from scipy.stats import norm as _norm


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _d1d2(F: np.ndarray, K: np.ndarray, T: float, sigma: np.ndarray):
    """d1, d2 for Black-76.  Inputs may be scalars or arrays."""
    F = np.asarray(F, dtype=float)
    K = np.asarray(K, dtype=float)
    sigma = np.asarray(sigma, dtype=float)
    sqrtT = np.sqrt(T)
    d1 = (np.log(F / K) + 0.5 * sigma**2 * T) / (sigma * sqrtT)
    d2 = d1 - sigma * sqrtT
    return d1, d2


def _df(r: float, T: float) -> float:
    """Discount factor e^{-rT}."""
    return np.exp(-r * T)


# ---------------------------------------------------------------------------
# Prices
# ---------------------------------------------------------------------------

def call_price(F, K, T: float, r: float, sigma) -> np.ndarray:
    """Black-76 call price."""
    F, K, sigma = np.asarray(F, float), np.asarray(K, float), np.asarray(sigma, float)
    d1, d2 = _d1d2(F, K, T, sigma)
    df = _df(r, T)
    return df * (F * _norm.cdf(d1) - K * _norm.cdf(d2))


def put_price(F, K, T: float, r: float, sigma) -> np.ndarray:
    """Black-76 put price."""
    F, K, sigma = np.asarray(F, float), np.asarray(K, float), np.asarray(sigma, float)
    d1, d2 = _d1d2(F, K, T, sigma)
    df = _df(r, T)
    return df * (K * _norm.cdf(-d2) - F * _norm.cdf(-d1))


def price(F, K, T: float, r: float, sigma, opt_type: str) -> np.ndarray:
    """Dispatch to call_price or put_price by opt_type ('CE'/'C' or 'PE'/'P')."""
    if opt_type.upper().startswith("C"):
        return call_price(F, K, T, r, sigma)
    return put_price(F, K, T, r, sigma)


# ---------------------------------------------------------------------------
# Greeks
# ---------------------------------------------------------------------------

def call_delta(F, K, T: float, r: float, sigma) -> np.ndarray:
    """Δ_call = e^{-rT} · N(d1).  Bounded in [0, e^{-rT}]."""
    d1, _ = _d1d2(F, K, T, sigma)
    return _df(r, T) * _norm.cdf(d1)


def put_delta(F, K, T: float, r: float, sigma) -> np.ndarray:
    """Δ_put = −e^{-rT} · N(−d1).  Bounded in [−e^{-rT}, 0]."""
    d1, _ = _d1d2(F, K, T, sigma)
    return -_df(r, T) * _norm.cdf(-d1)


def delta(F, K, T: float, r: float, sigma, opt_type: str) -> np.ndarray:
    if opt_type.upper().startswith("C"):
        return call_delta(F, K, T, r, sigma)
    return put_delta(F, K, T, r, sigma)


def gamma(F, K, T: float, r: float, sigma) -> np.ndarray:
    """Γ = e^{-rT} · n(d1) / (F · σ · √T).  Identical for calls and puts."""
    F, K, sigma = np.asarray(F, float), np.asarray(K, float), np.asarray(sigma, float)
    d1, _ = _d1d2(F, K, T, sigma)
    df = _df(r, T)
    return df * _norm.pdf(d1) / (F * sigma * np.sqrt(T))


def vega(F, K, T: float, r: float, sigma) -> np.ndarray:
    """Vega = e^{-rT} · F · n(d1) · √T  (per 1.00 vol unit).
    Identical for calls and puts.  Divide by 100 for per 1 vol-point."""
    F, K, sigma = np.asarray(F, float), np.asarray(K, float), np.asarray(sigma, float)
    d1, _ = _d1d2(F, K, T, sigma)
    df = _df(r, T)
    return df * F * _norm.pdf(d1) * np.sqrt(T)


def call_theta(F, K, T: float, r: float, sigma) -> np.ndarray:
    """Θ_call per year (∂C/∂t, negative for long options).
    Divide by 252 for per trading-day theta."""
    F, K, sigma = np.asarray(F, float), np.asarray(K, float), np.asarray(sigma, float)
    d1, d2 = _d1d2(F, K, T, sigma)
    df = _df(r, T)
    decay = df * F * _norm.pdf(d1) * sigma / (2.0 * np.sqrt(T))
    return r * call_price(F, K, T, r, sigma) - decay


def put_theta(F, K, T: float, r: float, sigma) -> np.ndarray:
    """Θ_put per year."""
    F, K, sigma = np.asarray(F, float), np.asarray(K, float), np.asarray(sigma, float)
    d1, _ = _d1d2(F, K, T, sigma)
    df = _df(r, T)
    decay = df * F * _norm.pdf(d1) * sigma / (2.0 * np.sqrt(T))
    return r * put_price(F, K, T, r, sigma) - decay


def theta(F, K, T: float, r: float, sigma, opt_type: str) -> np.ndarray:
    if opt_type.upper().startswith("C"):
        return call_theta(F, K, T, r, sigma)
    return put_theta(F, K, T, r, sigma)


# ---------------------------------------------------------------------------
# Rho (for completeness; less critical for equity index options)
# ---------------------------------------------------------------------------

def call_rho(F, K, T: float, r: float, sigma) -> np.ndarray:
    """ρ_call = −T · Call  (per 1.00 rate unit)."""
    return -T * call_price(F, K, T, r, sigma)


def put_rho(F, K, T: float, r: float, sigma) -> np.ndarray:
    return -T * put_price(F, K, T, r, sigma)


# ---------------------------------------------------------------------------
# Convenience: all greeks at once
# ---------------------------------------------------------------------------

def greeks(F, K, T: float, r: float, sigma, opt_type: str) -> dict:
    """Return {delta, gamma, vega, theta, rho} for one strike / opt_type."""
    ot = opt_type.upper()
    d = float(delta(F, K, T, r, sigma, ot))
    g = float(gamma(F, K, T, r, sigma))
    v = float(vega(F, K, T, r, sigma))
    th = float(theta(F, K, T, r, sigma, ot))
    rh = float(call_rho(F, K, T, r, sigma) if ot.startswith("C") else put_rho(F, K, T, r, sigma))
    return {"delta": d, "gamma": g, "vega": v, "theta": th / 252.0, "rho": rh}
