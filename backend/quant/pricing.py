"""
quant/pricing.py — THE option pricing engine for the whole backend.

Exactly one module prices options and computes Greeks.  `black76.py` is the
numerical kernel (pure formulas, no conventions); every other module —
pipeline, strategies, enumerator, positions, backtest, features, rnd — goes
through the typed entry points here so that the conventions below are
applied exactly once and documented exactly once.

CONVENTIONS (also exported as the `CONVENTIONS` dict and mirrored in
`definitions.py` as the `pricing_*` entries served by GET /api/definitions)
──────────────────────────────────────────────────────────────────────────
model            Black-76 on the forward F.  d1 = [ln(F/K) + σ²T/2]/(σ√T),
                 d2 = d1 − σ√T, P = e^{-rT}[F N(d1) − K N(d2)] (call).
underlying       F, the contract forward — never the spot.  Carry is inside F.
forward source   (1) put-call parity, median of the 3 priced ATM pairs
                 (`forward.forward_from_parity`); (2) fallback when < 2 pairs
                 price: carry forward S·e^{(r−q)T} (`forward.forward_from_carry`)
                 when q is known, else the raw spot.  `forward_source` on a
                 result says which.
time to expiry   `T_TRADING_WEIGHTED` ("trading_weighted_252") is the DEFAULT
                 and the clock every stored IV / Greek lives on: trading days
                 count 1.0, weekends and holidays `quant.weekend_weight`
                 (0.45), divided by 252; the as-of day contributes only the
                 fraction of its 09:15–15:30 IST session still to run.
                 `T_CALENDAR` ("calendar_act365") is the variant: seconds from
                 the as-of instant to 15:30 IST on expiry, / (365 × 86400).
                 It is used wherever σ is a calendar-time vol (India VIX:
                 PoP, the positions Black-76 fallback, the backtest).
expiry close     15:30 IST (`feed.calendar.SESSION_CLOSE`).  T = 0 after it.
rate             `settings.quant.r` ([quant].r in config.toml), stamped on
                 chain_snapshot.r at capture time.  No literal anywhere.
IV               decimal, annualised on the same clock as T (0.17 = 17 %).
price            index points per unit.  One lot = lot_size units.
delta            ∂P/∂F per 1 index point of the FORWARD (discounted/forward
                 delta, |Δ| ≤ e^{-rT}).  Not a spot delta: dF/dS = e^{(r−q)T}.
gamma            ∂²P/∂F² per 1 index point.
vega             ∂P/∂σ per 1 VOL POINT (σ → σ + 0.01): kernel vega / 100.
theta            ∂P/∂t per ONE DAY OF THE T CLOCK, negative = decay for a
                 long option.  On the default trading clock that is
                 Θ_year / 252 per trading day (a weekend step decays by
                 0.45 × this); on the calendar clock Θ_year / 365 per
                 calendar day.  `days_per_year` on the result says which.
rho              ∂P/∂r per 1.00 of rate with F held fixed: −T·P.
leg signs        applied ONCE, in `price_legs` / `aggregate_greeks`:
                   net_greek   = Σ  (+1 buy / −1 sell) × qty × greek
                   net_premium = Σ  (+1 sell / −1 buy) × qty × price
                 so a short structure has negative gamma/vega, positive
                 theta and a positive net_premium (= net credit, = the cost
                 to close it later).  Per-leg greeks are long-option values.
scale            everything per unit; multiply by lot_size × n_lots for a
                 position (`aggregate_greeks(scale=...)`).
"""
from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass, field, asdict
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence, Union

import numpy as np

from . import black76 as _kernel
from .forward import forward_from_parity as _forward_from_parity, forward_from_carry as _forward_from_carry
from .iv_solver import iv_from_mid as _iv_from_mid, batch_iv as _batch_iv

# ── constants ─────────────────────────────────────────────────────────────────

MODEL = "black76"
T_TRADING_WEIGHTED = "trading_weighted_252"
T_CALENDAR = "calendar_act365"
T_DEFAULT = T_TRADING_WEIGHTED
DAYS_PER_YEAR = {T_TRADING_WEIGHTED: 252.0, T_CALENDAR: 365.0}
VOL_POINT = 0.01                     # one vol point in decimal vol
# Session bounds come from feed/calendar.py (one definition).  The expiry
# settlement instant itself is a CONTRACT fact — [contracts.<symbol>]
# .settlement_time — read per call by `time_to_expiry` (see `_settlement_time`);
# EXPIRY_CLOSE_IST is only the session close it coincides with for NIFTY.
from backend.feed.calendar import SESSION_CLOSE as EXPIRY_CLOSE_IST, SESSION_OPEN as SESSION_OPEN_IST
_SESSION_SECONDS = (EXPIRY_CLOSE_IST.hour * 3600 + EXPIRY_CLOSE_IST.minute * 60
                    - SESSION_OPEN_IST.hour * 3600 - SESSION_OPEN_IST.minute * 60)


def _settlement_time(symbol: Optional[str]) -> dt.time:
    """[contracts.<symbol>].settlement_time; the session close when the config
    has no contract section at all (then there is nothing else to read)."""
    from .contracts import settlement_time_for, ContractSpecError
    try:
        return settlement_time_for(symbol)
    except ContractSpecError:
        return EXPIRY_CLOSE_IST

CONVENTIONS: dict[str, Any] = {
    "model": MODEL,
    "underlying": "forward F (carry inside F); never the spot",
    "forward": {
        "primary": "put-call parity: median of K + e^{rT}(C_mid − P_mid) over the 3 nearest-ATM "
                   "strikes with both mids > 0 (backend.quant.forward.forward_from_parity)",
        "fallback": "carry forward S·e^{(r−q)T} when q is known "
                    "(backend.quant.forward.forward_from_carry); raw spot otherwise",
        "sources": ["parity", "carry", "spot"],
    },
    "time_to_expiry": {
        "default": T_DEFAULT,
        T_TRADING_WEIGHTED: "Σ over calendar days after the as-of day up to and including expiry of "
                            "(1.0 trading day | quant.weekend_weight non-trading day) / 252, plus the "
                            "fraction of the as-of day's 09:15–15:30 IST session still to run",
        T_CALENDAR: "seconds from the as-of instant to 15:30 IST on the expiry date / (365 × 86400)",
        "expiry_close_ist": EXPIRY_CLOSE_IST.strftime("%H:%M"),
        "days_per_year": DAYS_PER_YEAR,
    },
    "rate": "settings.quant.r ([quant].r in config.toml), stamped as chain_snapshot.r; no literal",
    "dividend_yield": "settings.quant.q ([quant].q); only enters the carry-forward fallback",
    "iv": "decimal annualised vol on the same clock as T (0.17 = 17%)",
    "price": "index points per unit (1 lot = lot_size units)",
    "delta": "∂P/∂F per 1 index point of the forward (discounted delta, |Δ| ≤ e^{-rT}); not spot delta",
    "gamma": "∂²P/∂F² per 1 index point of the forward",
    "vega": "∂P/∂σ per 1 vol point (σ + 0.01); = kernel vega / 100",
    "theta": "∂P/∂t per one day of the T clock (Θ_year/252 per trading day on the default clock, "
             "Θ_year/365 per calendar day on the calendar clock); negative = decay for a long option",
    "rho": "∂P/∂r per 1.00 of rate with F held fixed: −T·P",
    "leg_sign": "net_greek = Σ (+1 buy / −1 sell) × qty × greek;  net_premium = Σ (+1 sell / −1 buy) × qty × price "
                "(= net credit received = cost to close); per-leg greeks are long-option values",
    "scale": "per unit; × lot_size × n_lots for a position",
    "definitions_ref": "GET /api/definitions → metrics.pricing_*",
}

_SIGN_BUY = {"buy": 1.0, "b": 1.0, "long": 1.0, "sell": -1.0, "s": -1.0, "short": -1.0}


# ── rate / dividend from settings (never a literal) ───────────────────────────

def default_rate() -> float:
    """The risk-free rate the engine uses when a caller passes none: [quant].r."""
    from backend.settings import get_settings
    return float(get_settings().quant.r)


def default_dividend_yield() -> float:
    from backend.settings import get_settings
    return float(get_settings().quant.q)


def default_weekend_weight() -> float:
    from backend.settings import get_settings
    return float(get_settings().quant.weekend_weight)


def resolve_rate(r: Optional[float]) -> float:
    return float(r) if r is not None else default_rate()


# ── time to expiry ─────────────────────────────────────────────────────────────

def _as_ist_datetime(as_of: Union[dt.datetime, dt.date, str]) -> dt.datetime:
    """Normalise an as-of value to a naive IST datetime.

    A bare date means the close of that day (15:30 IST), matching how the
    integer-day clocks were read before intraday fractions existed.  That
    holds for a bare ISO date STRING too ("2026-11-12"): fromisoformat would
    otherwise read it as 00:00, i.e. a full session (1/252 yr) longer than the
    same date passed as a dt.date (review 2026-11-12).
    """
    if isinstance(as_of, str):
        s = as_of.strip()
        if len(s) == 10:
            return dt.datetime.combine(dt.date.fromisoformat(s), EXPIRY_CLOSE_IST)
        as_of = dt.datetime.fromisoformat(s)
    if isinstance(as_of, dt.datetime):
        if as_of.tzinfo is not None:
            import pytz
            as_of = as_of.astimezone(pytz.timezone("Asia/Kolkata")).replace(tzinfo=None)
        return as_of
    return dt.datetime.combine(as_of, EXPIRY_CLOSE_IST)


def _session_fraction_remaining(t: dt.time) -> float:
    """Fraction of the 09:15–15:30 session still to run at wall time `t`."""
    secs = t.hour * 3600 + t.minute * 60 + t.second
    open_s = SESSION_OPEN_IST.hour * 3600 + SESSION_OPEN_IST.minute * 60
    close_s = EXPIRY_CLOSE_IST.hour * 3600 + EXPIRY_CLOSE_IST.minute * 60
    if secs <= open_s:
        return 1.0
    if secs >= close_s:
        return 0.0
    return (close_s - secs) / _SESSION_SECONDS


def time_to_expiry(
    as_of: Union[dt.datetime, dt.date, str],
    expiry: Union[dt.date, str],
    *,
    convention: str = T_DEFAULT,
    weekend_weight: Optional[float] = None,
    intraday: bool = True,
    symbol: Optional[str] = None,
) -> float:
    """Years to the contract's settlement instant on expiry (15:30 IST for
    NIFTY, from [contracts.<symbol>].settlement_time) on the requested clock (≥ 0).

    `convention`  T_TRADING_WEIGHTED (default; the clock of every stored IV)
                  or T_CALENDAR (ACT/365 calendar time).
    `intraday`    include the as-of day's remaining session fraction
                  (trading clock) / exact seconds (calendar clock).  False
                  reproduces the integer-day values of `calendar.dte_effective`
                  and `dte_cal/365`.
    `symbol`      whose settlement time to use (None → the primary symbol).
    """
    from backend.feed.calendar import dte_effective, is_trading_day
    exp_d = dt.date.fromisoformat(expiry) if isinstance(expiry, str) else expiry
    now = _as_ist_datetime(as_of)
    settle = _settlement_time(symbol)
    if convention == T_CALENDAR:
        close = dt.datetime.combine(exp_d, settle)
        if not intraday:
            now = dt.datetime.combine(now.date(), settle)
        return max(0.0, (close - now).total_seconds() / (DAYS_PER_YEAR[T_CALENDAR] * 86400.0))
    if convention != T_TRADING_WEIGHTED:
        raise ValueError(f"unknown time convention {convention!r}")
    ww = weekend_weight if weekend_weight is not None else default_weekend_weight()
    d0 = now.date()
    if d0 > exp_d:
        return 0.0
    days = dte_effective(d0, exp_d, ww)              # (as-of day, expiry], no intraday part
    if intraday and is_trading_day(d0):
        days += _session_fraction_remaining(now.time()) / DAYS_PER_YEAR[T_TRADING_WEIGHTED]
    return max(0.0, days)


def days_per_year(convention: str = T_DEFAULT) -> float:
    return DAYS_PER_YEAR[convention]


# ── forward ────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class ForwardResult:
    forward: Optional[float]
    source: str                # parity | carry | spot | none
    n_pairs: int = 0

    def to_dict(self) -> dict:
        return asdict(self)


def forward(
    strikes: Sequence[float],
    ce_mids: Mapping[float, Optional[float]],
    pe_mids: Mapping[float, Optional[float]],
    *,
    T: float,
    r: Optional[float] = None,
    q: Optional[float] = None,
    spot: Optional[float] = None,
    n_strikes: int = 3,
) -> ForwardResult:
    """Forward from put-call parity, carry fallback, spot fallback — in that order."""
    r = resolve_rate(r)
    est, n_pairs = _forward_from_parity(
        list(strikes), dict(ce_mids), dict(pe_mids), r=r, T=T, spot=spot,
        n_strikes=n_strikes, q=q, return_count=True,
    )
    if est is None or est <= 0:
        if spot is not None and spot > 0:
            if q is not None:
                return ForwardResult(float(_forward_from_carry(spot, r, q, T)), "carry", n_pairs)
            return ForwardResult(float(spot), "spot", n_pairs)
        return ForwardResult(None, "none", n_pairs)
    if n_pairs < 2:
        return ForwardResult(float(est), "carry" if q is not None else "spot", n_pairs)
    return ForwardResult(float(est), "parity", n_pairs)


def carry_forward(spot: float, T: float, r: Optional[float] = None,
                  q: Optional[float] = None) -> float:
    """F = S·e^{(r−q)T} — the forward when there is no chain to read parity
    from (backtest, positions model fallback).  r/q default to [quant]."""
    return float(_forward_from_carry(float(spot), resolve_rate(r),
                                     default_dividend_yield() if q is None else float(q), float(T)))


# ── single option ─────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class PricingInputs:
    F: float
    K: float
    T_years: float
    r: float
    sigma: float
    opt_type: str                      # CE | PE (C/P accepted)
    t_convention: str = T_DEFAULT

    @property
    def is_call(self) -> bool:
        return str(self.opt_type).upper().startswith("C")

    @property
    def days_per_year(self) -> float:
        return DAYS_PER_YEAR[self.t_convention]


@dataclass(frozen=True)
class PricingResult:
    price: float
    delta: float
    gamma: float
    vega_per_volpt: float
    theta_per_day: float
    rho: float
    d1: float
    d2: float
    theta_per_year: float
    vega_per_vol: float                # kernel vega, per 1.00 of vol (= 100 × vega_per_volpt)
    t_convention: str
    days_per_year: float
    model: str = MODEL
    conventions: dict = field(default_factory=lambda: CONVENTIONS)

    # the names the rest of the app stores: ChainRow.vega / ChainRow.theta
    @property
    def vega(self) -> float:
        return self.vega_per_volpt

    @property
    def theta(self) -> float:
        return self.theta_per_day

    def greeks(self) -> dict[str, float]:
        return {"delta": self.delta, "gamma": self.gamma,
                "vega": self.vega_per_volpt, "theta": self.theta_per_day, "rho": self.rho}

    def to_dict(self) -> dict:
        return {
            "price": self.price, "delta": self.delta, "gamma": self.gamma,
            "vega_per_volpt": self.vega_per_volpt, "theta_per_day": self.theta_per_day,
            "rho": self.rho, "d1": self.d1, "d2": self.d2,
            "theta_per_year": self.theta_per_year, "vega_per_vol": self.vega_per_vol,
            "t_convention": self.t_convention, "days_per_year": self.days_per_year,
            "model": self.model,
        }


def _intrinsic(F: float, K: float, is_call: bool) -> float:
    return max(F - K, 0.0) if is_call else max(K - F, 0.0)


def price(inputs: PricingInputs) -> PricingResult:
    """Price one option and all its Greeks under the module conventions."""
    F, K, T, r, sig = (float(inputs.F), float(inputs.K), float(inputs.T_years),
                       float(inputs.r), float(inputs.sigma))
    dpy = inputs.days_per_year
    is_call = inputs.is_call
    if not all(math.isfinite(x) for x in (F, K, T, r, sig)):
        # NaN used to slip past the `<= 0` checks and come back as a NaN price.
        raise ValueError(f"non-finite pricing input (F={F}, K={K}, T={T}, r={r}, sigma={sig})")
    if F <= 0 or K <= 0:
        raise ValueError(f"F and K must be positive (F={F}, K={K})")
    if T <= 0 or sig <= 0:
        # Expired: intrinsic, no optionality.  Degenerate vol with T > 0: the
        # σ → 0 limit of Black-76, i.e. the DISCOUNTED intrinsic e^{-rT}·max(±(F−K), 0)
        # with delta ±e^{-rT}, theta r·P per year and rho −T·P (review
        # 2026-11-12: this branch used to return the undiscounted intrinsic).
        Tpos = max(T, 0.0)
        df = math.exp(-r * Tpos)
        intr = _intrinsic(F, K, is_call)
        px = df * intr
        d = (df if F > K else 0.0) if is_call else (-df if F < K else 0.0)
        th_yr = r * px if Tpos > 0 else 0.0
        return PricingResult(price=px, delta=d, gamma=0.0, vega_per_volpt=0.0,
                             theta_per_day=th_yr / dpy, rho=-Tpos * px,
                             d1=math.inf if F > K else -math.inf,
                             d2=math.inf if F > K else -math.inf, theta_per_year=th_yr,
                             vega_per_vol=0.0, t_convention=inputs.t_convention, days_per_year=dpy)
    ot = "CE" if is_call else "PE"
    d1, d2 = _kernel._d1d2(F, K, T, sig)
    px = float(_kernel.price(F, K, T, r, sig, ot))
    delta = float(_kernel.delta(F, K, T, r, sig, ot))
    gamma = float(_kernel.gamma(F, K, T, r, sig))
    vega_raw = float(_kernel.vega(F, K, T, r, sig))
    theta_yr = float(_kernel.theta(F, K, T, r, sig, ot))
    rho = float(_kernel.call_rho(F, K, T, r, sig) if is_call else _kernel.put_rho(F, K, T, r, sig))
    return PricingResult(
        price=px, delta=delta, gamma=gamma,
        vega_per_volpt=vega_raw * VOL_POINT,
        theta_per_day=theta_yr / dpy,
        rho=rho, d1=float(d1), d2=float(d2),
        theta_per_year=theta_yr, vega_per_vol=vega_raw,
        t_convention=inputs.t_convention, days_per_year=dpy,
    )


def price_option(F: float, K: float, T: float, r: Optional[float], sigma: float, opt_type: str,
                 *, t_convention: str = T_DEFAULT) -> PricingResult:
    """Keyword-light wrapper around `price`; r=None reads [quant].r."""
    return price(PricingInputs(F, K, T, resolve_rate(r), sigma, opt_type, t_convention))


def value(F: float, K: float, T: float, r: Optional[float], sigma: float, opt_type: str) -> float:
    """Just the model price (index points per unit)."""
    return price_option(F, K, T, r, sigma, opt_type).price


# ── batch / vectorised ─────────────────────────────────────────────────────────

def price_many(
    F: float,
    strikes: Sequence[float],
    T: float,
    r: Optional[float],
    sigmas: Union[float, Sequence[float]],
    opt_type: str,
    *,
    t_convention: str = T_DEFAULT,
) -> dict[str, np.ndarray]:
    """Vectorised over strikes (one opt_type, one T).  Returns arrays keyed
    price/delta/gamma/vega/theta/rho/d1/d2 in the module units."""
    r = resolve_rate(r)
    F = float(F)
    T = float(T)
    if not (math.isfinite(F) and F > 0):
        raise ValueError(f"F must be positive and finite (F={F})")
    K = np.asarray(strikes, dtype=float)
    sig = np.broadcast_to(np.asarray(sigmas, dtype=float), K.shape)
    dpy = DAYS_PER_YEAR[t_convention]
    is_call = opt_type.upper().startswith("C")
    if T <= 0:
        intr = np.maximum(F - K, 0.0) if is_call else np.maximum(K - F, 0.0)
        z = np.zeros_like(K)
        d = ((F > K).astype(float)) if is_call else (-(F < K).astype(float))
        inf = np.where(F > K, np.inf, -np.inf)       # same limits as price()
        return {"price": intr, "delta": d, "gamma": z, "vega": z, "theta": z, "rho": z,
                "d1": inf, "d2": inf.copy()}
    # Elements with σ ≤ 0 (or non-finite) get the σ → 0 limit that price()
    # returns instead of NaN/inf from the kernel's division by σ√T.
    bad = ~(np.isfinite(sig) & (sig > 0))
    sig_safe = np.where(bad, 1.0, sig)
    d1, d2 = _kernel._d1d2(F, K, T, sig_safe)
    ot = "CE" if is_call else "PE"
    out = {
        "price": np.asarray(_kernel.price(F, K, T, r, sig_safe, ot), dtype=float),
        "delta": np.asarray(_kernel.delta(F, K, T, r, sig_safe, ot), dtype=float),
        "gamma": np.asarray(_kernel.gamma(F, K, T, r, sig_safe), dtype=float),
        "vega":  np.asarray(_kernel.vega(F, K, T, r, sig_safe), dtype=float) * VOL_POINT,
        "theta": np.asarray(_kernel.theta(F, K, T, r, sig_safe, ot), dtype=float) / dpy,
        "d1": np.asarray(d1, dtype=float), "d2": np.asarray(d2, dtype=float),
    }
    if bad.any():
        df = math.exp(-r * T)
        intr = np.maximum(F - K, 0.0) if is_call else np.maximum(K - F, 0.0)
        lim_px = df * intr
        lim_d = (df * (F > K)) if is_call else (-df * (F < K))
        inf = np.where(F > K, np.inf, -np.inf)
        out["price"] = np.where(bad, lim_px, out["price"])
        out["delta"] = np.where(bad, lim_d, out["delta"])
        out["gamma"] = np.where(bad, 0.0, out["gamma"])
        out["vega"] = np.where(bad, 0.0, out["vega"])
        out["theta"] = np.where(bad, r * lim_px / dpy, out["theta"])
        out["d1"] = np.where(bad, inf, out["d1"])
        out["d2"] = np.where(bad, inf, out["d2"])
    out["rho"] = -T * out["price"]
    return out


def call_prices(F, strikes, T, r, sigmas) -> np.ndarray:
    """Vectorised call prices (used by the RND integrator)."""
    return price_many(F, strikes, T, r, sigmas, "CE")["price"]


# ── implied vol (delegates to iv_solver; the engine owns the conventions) ──────

def implied_vol(
    F: float, K: float, T: float, r: Optional[float], mid: Optional[float], opt_type: str,
    *, lo: Optional[float] = None, hi: Optional[float] = None, min_price: Optional[float] = None,
    bid: Optional[float] = None, ask: Optional[float] = None, max_spread_pct: float = 0.12,
) -> Optional[float]:
    """Black-76 implied vol (decimal, on the clock of T) or None."""
    from backend.settings import get_settings
    qs = get_settings().quant
    return _iv_from_mid(
        F, K, T, resolve_rate(r), mid, opt_type,
        lo=qs.solver_iv_lo if lo is None else lo,
        hi=qs.solver_iv_hi if hi is None else hi,
        min_price=qs.min_option_price if min_price is None else min_price,
        bid=bid, ask=ask, max_spread_pct=max_spread_pct,
    )


def implied_vols(F, strikes, T, r, mids, *, bids=None, asks=None, min_price=None,
                 max_spread_pct_atm=None, max_spread_pct_wing=None,
                 lo=None, hi=None) -> dict[tuple[float, str], Optional[float]]:
    """Batch IV for every (strike, CE/PE); the lo/hi bounds come from
    [quant].solver_iv_lo/hi unless given."""
    from backend.settings import get_settings
    qs = get_settings().quant
    return _batch_iv(
        F, list(strikes), T, resolve_rate(r), mids, bids=bids, asks=asks,
        min_price=qs.min_option_price if min_price is None else min_price,
        max_spread_pct_atm=qs.max_spread_pct_atm if max_spread_pct_atm is None else max_spread_pct_atm,
        max_spread_pct_wing=qs.max_spread_pct_wing if max_spread_pct_wing is None else max_spread_pct_wing,
        lo=qs.solver_iv_lo if lo is None else lo,
        hi=qs.solver_iv_hi if hi is None else hi,
    )


# ── legs ──────────────────────────────────────────────────────────────────────

def _leg_fields(leg: Any) -> tuple[float, str, float, float]:
    """(strike, opt_type, buy_sign, qty) from a Leg dataclass, a strategies
    Leg, a positions legs_json dict ({direction}), or a risk_profile dict
    ({action}|{side}).  buy_sign is +1 for buy, −1 for sell."""
    if isinstance(leg, Mapping):
        get = leg.get
    else:
        get = lambda k, d=None: getattr(leg, k, d)   # noqa: E731
    strike = float(get("strike"))
    opt_type = str(get("opt_type") or get("type") or "").upper()
    if not opt_type:
        raise ValueError(f"leg has no opt_type: {leg!r}")
    opt_type = "CE" if opt_type.startswith("C") else "PE"
    act = get("action")
    if act is None:
        act = get("direction")
    if act is None:
        act = get("side")
    if act is None:
        raise ValueError(f"leg has no action/direction/side: {leg!r}")
    sign = _SIGN_BUY.get(str(act).lower())
    if sign is None:
        raise ValueError(f"unknown leg action {act!r}")
    qty = get("qty")
    qty = float(qty) if qty is not None else 1.0
    return strike, opt_type, sign, qty


def leg_sign(leg: Any) -> float:
    """+1 for a bought leg, −1 for a sold leg (the one place this is decided)."""
    return _leg_fields(leg)[2]


@dataclass
class LegPricing:
    strike: float
    opt_type: str
    action: str                 # buy | sell
    qty: float
    sigma: Optional[float]
    price: Optional[float]      # per unit, long-option value
    delta: Optional[float]
    gamma: Optional[float]
    vega: Optional[float]       # per vol point
    theta: Optional[float]      # per day of the T clock
    rho: Optional[float]
    missing: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class LegsPricing:
    legs: list[LegPricing]
    net_premium: float          # Σ (+sell / −buy) × qty × price  (= net credit, = cost to close)
    net_delta: float
    net_gamma: float
    net_vega: float
    net_theta: float
    net_rho: float
    all_priced: bool
    T_years: float
    t_convention: str
    model: str = MODEL

    def net_greeks(self) -> dict[str, float]:
        return {"delta": self.net_delta, "gamma": self.net_gamma,
                "vega": self.net_vega, "theta": self.net_theta}

    def to_dict(self) -> dict:
        return {
            "legs": [l.to_dict() for l in self.legs],
            "net_premium": self.net_premium, "net_delta": self.net_delta,
            "net_gamma": self.net_gamma, "net_vega": self.net_vega,
            "net_theta": self.net_theta, "net_rho": self.net_rho,
            "all_priced": self.all_priced, "T_years": self.T_years,
            "t_convention": self.t_convention, "model": self.model,
        }


SigmaSpec = Union[float, Mapping[tuple[float, str], Optional[float]], Callable[[float, str], Optional[float]]]


def _sigma_for(sigma: SigmaSpec, K: float, ot: str) -> Optional[float]:
    if callable(sigma):
        return sigma(K, ot)
    if isinstance(sigma, Mapping):
        v = sigma.get((K, ot))
        if v is None:
            v = sigma.get((float(K), ot))
        return v
    return float(sigma)


def price_legs(
    legs: Iterable[Any],
    *,
    F: float,
    T: float,
    r: Optional[float] = None,
    sigma: SigmaSpec,
    scale: float = 1.0,
    t_convention: str = T_DEFAULT,
) -> LegsPricing:
    """Model-price a leg set and aggregate with the SHORT-LEG SIGN applied once.

    `sigma`  a flat decimal vol, a {(strike, 'CE'|'PE'): σ} map, or a
             callable(strike, opt_type) → σ.  A leg whose σ is None is
             reported `missing` (its greeks None, contributing 0).
    `scale`  multiplier for the net values (lot_size × n_lots for a position).
    """
    r = resolve_rate(r)
    out: list[LegPricing] = []
    net_prem = nd = ng = nv = nt = nr = 0.0
    all_ok = True
    for leg in legs:
        K, ot, sign, qty = _leg_fields(leg)
        sig = _sigma_for(sigma, K, ot)
        if sig is None or not math.isfinite(float(sig)) or sig <= 0:
            all_ok = False
            out.append(LegPricing(K, ot, "buy" if sign > 0 else "sell", qty, None,
                                  None, None, None, None, None, None, missing=True))
            continue
        res = price(PricingInputs(F, K, T, r, float(sig), ot, t_convention))
        out.append(LegPricing(K, ot, "buy" if sign > 0 else "sell", qty, float(sig),
                              res.price, res.delta, res.gamma, res.vega_per_volpt,
                              res.theta_per_day, res.rho))
        net_prem += -sign * qty * res.price
        nd += sign * qty * res.delta
        ng += sign * qty * res.gamma
        nv += sign * qty * res.vega_per_volpt
        nt += sign * qty * res.theta_per_day
        nr += sign * qty * res.rho
    return LegsPricing(out, net_prem * scale, nd * scale, ng * scale, nv * scale,
                       nt * scale, nr * scale, all_ok, float(T), t_convention)


def aggregate_greeks(
    legs: Iterable[Any],
    rows_by_key: Mapping[tuple[float, str], Any],
    *,
    scale: float = 1.0,
    use_qty: bool = True,
) -> dict[str, Any]:
    """Net Greeks of a leg set from STORED chain-row greeks (ChainRow.delta…).

    The one aggregation used by strategies._evaluate and
    playbook.compute_current_greeks.  Sign convention: +1 buy / −1 sell,
    applied here and nowhere else.  Returns
      {delta, gamma, vega, theta, leg_gammas, leg_vegas, missing}
    where leg_* are the raw (long-option) per-unit row values, None when the
    row lacks them, and `missing` counts legs with no row at all.
    """
    net = {"delta": 0.0, "gamma": 0.0, "vega": 0.0, "theta": 0.0}
    leg_gammas: list[Optional[float]] = []
    leg_vegas: list[Optional[float]] = []
    missing = 0
    for leg in legs:
        K, ot, sign, qty = _leg_fields(leg)
        row = rows_by_key.get((K, ot))
        if row is None:
            row = rows_by_key.get((float(K), ot))
        if row is None:
            missing += 1
            leg_gammas.append(None)
            leg_vegas.append(None)
            continue
        mult = sign * (qty if use_qty else 1.0) * scale
        for g in net:
            v = getattr(row, g, None)
            if v is not None:
                net[g] += mult * float(v)
        gm = getattr(row, "gamma", None)
        vg = getattr(row, "vega", None)
        leg_gammas.append(float(gm) if gm is not None else None)
        leg_vegas.append(float(vg) if vg is not None else None)
    net["leg_gammas"] = leg_gammas
    net["leg_vegas"] = leg_vegas
    net["missing"] = missing
    return net


# ── API metadata stamp ─────────────────────────────────────────────────────────

def pricing_meta(
    *,
    as_of: Optional[str],
    iv_source: str,
    t_convention: str = T_DEFAULT,
    forward_source: Optional[str] = None,
    T_years: Optional[float] = None,
    r: Optional[float] = None,
) -> dict:
    """The block every API response carrying a model price / Greek includes."""
    return {
        "model": MODEL,
        "conventions_ref": CONVENTIONS["definitions_ref"],
        "as_of": as_of,
        "iv_source": iv_source,
        "t_convention": t_convention,
        "days_per_year": DAYS_PER_YEAR[t_convention],
        "forward_source": forward_source,
        "T_years": T_years,
        "r": r,
        "vega_unit": "per vol point", "theta_unit": "per day of t_convention",
        "delta_unit": "per index point of F (forward delta)",
    }


def snapshot_pricing_meta(snap: Any) -> dict:
    """`pricing_meta` for anything derived from a chain snapshot's stored
    greeks (ChainRow.delta/gamma/vega/theta): pipeline conventions."""
    return pricing_meta(
        as_of=getattr(snap, "ts_ist", None),
        iv_source="chain_row.iv_own (Black-76 implied from quote mid; iv_smile when own IV fails)",
        t_convention=T_TRADING_WEIGHTED,
        forward_source="parity (carry fallback when < 2 priced pairs)",
        T_years=getattr(snap, "dte_eff", None),
        r=getattr(snap, "r", None),
    ) | {"forward": getattr(snap, "forward", None)}


# ── finite-difference validation ──────────────────────────────────────────────

def validate_greeks_fd(
    inputs: PricingInputs,
    *,
    bump: Optional[dict[str, float]] = None,
) -> dict[str, dict[str, float]]:
    """Recompute every Greek by central finite differences on the PRICE
    function and compare with the analytic value.

    Bumps default to scale-aware steps: F by 1 % of the one-σ move F·σ√T
    (gamma 5 %), σ by min(1e-4, σ/2), T by 0.1 % of T, r by 1e-4.  Returns
      {greek: {analytic, fd, abs_err, rel_err}}  plus  {"max": {abs_err, rel_err}}.
    `rel_err` is abs_err / max(|analytic|, 1e-12).

    A Greek whose bump step is zero has no central difference and is left
    out of the report (and of "max") rather than dividing by zero: vega when
    σ ≤ 0 (the price is not differentiable in σ at the σ→0 limit), theta when
    T ≤ 0 (expired / at settlement).
    """
    F, K, T, r, sig = inputs.F, inputs.K, inputs.T_years, inputs.r, inputs.sigma
    ot, conv = inputs.opt_type, inputs.t_convention
    # floor relative to F: at σ√T → 0 an absolute 1e-6 step drowns the
    # gamma difference in round-off (only degenerate inputs reach the floor)
    width = max(F * sig * math.sqrt(max(T, 1e-12)), F * 1e-6)
    # σ − h must stay > 0 or the lower bump prices on the σ ≤ 0 branch
    # (intrinsic) and the vega FD is garbage; cap the step at σ/2.
    h = {"F": 0.01 * width, "F2": 0.05 * width, "sigma": min(1e-4, 0.5 * sig),
         "T": 1e-3 * T, "r": 1e-4}
    if bump:
        h.update(bump)

    def P(F_=F, T_=T, r_=r, s_=sig) -> float:
        return price(PricingInputs(F_, K, T_, r_, s_, ot, conv)).price

    res = price(inputs)
    fd: dict[str, float] = {
        "delta": (P(F_=F + h["F"]) - P(F_=F - h["F"])) / (2 * h["F"]),
        "gamma": (P(F_=F + h["F2"]) - 2 * P() + P(F_=F - h["F2"])) / (h["F2"] ** 2),
    }
    if h["sigma"] > 0:
        fd["vega_per_volpt"] = (P(s_=sig + h["sigma"]) - P(s_=sig - h["sigma"])) / (2 * h["sigma"]) * VOL_POINT
    if h["T"] > 0:
        # theta is ∂P/∂t = −∂P/∂T, per one day of the clock
        fd["theta_per_day"] = -(P(T_=T + h["T"]) - P(T_=T - h["T"])) / (2 * h["T"]) / res.days_per_year
    fd["rho"] = (P(r_=r + h["r"]) - P(r_=r - h["r"])) / (2 * h["r"])
    out: dict[str, dict[str, float]] = {}
    max_abs = max_rel = 0.0
    for g, fd_val in fd.items():
        an = getattr(res, g)
        abs_err = abs(an - fd_val)
        rel_err = abs_err / max(abs(an), 1e-12)
        out[g] = {"analytic": float(an), "fd": float(fd_val), "abs_err": float(abs_err), "rel_err": float(rel_err)}
        max_abs = max(max_abs, abs_err)
        max_rel = max(max_rel, rel_err)
    out["max"] = {"abs_err": max_abs, "rel_err": max_rel}
    return out


__all__ = [
    "MODEL", "CONVENTIONS", "T_TRADING_WEIGHTED", "T_CALENDAR", "T_DEFAULT", "DAYS_PER_YEAR",
    "VOL_POINT", "EXPIRY_CLOSE_IST",
    "PricingInputs", "PricingResult", "ForwardResult", "LegPricing", "LegsPricing",
    "price", "price_option", "value", "price_many", "call_prices",
    "price_legs", "aggregate_greeks", "leg_sign",
    "forward", "carry_forward", "time_to_expiry", "days_per_year",
    "implied_vol", "implied_vols",
    "default_rate", "default_dividend_yield", "default_weekend_weight", "resolve_rate",
    "pricing_meta", "snapshot_pricing_meta", "validate_greeks_fd",
]
