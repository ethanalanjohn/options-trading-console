"""
quant/backtest.py — multi-strategy theoretical backtest with intra-month exits.

Two strategies are evaluated each cycle (section 4.1 of the playbook):
  iron_fly   — ATM short straddle + OTM wings at ±wing_frac
  iron_condor— OTM strangle at ±short_frac + wings at ±condor_wing_frac

Per-strategy playbook gates are applied (iv_percentile, vrp, regime, dte).
The highest-scoring strategy that clears all gates is traded each month.

Exit rules simulated (section 7 "The Clock"):
  profit_target   — close when position value ≤ credit × profit_target_frac
  stop_loss       — close when unrealised loss ≥ credit × stop_loss_multiple
  time_weighted   — close when ≥50% elapsed AND ≥60% of credit captured
  expiry          — hold to expiry when none of the above trigger
"""
from __future__ import annotations

import calendar as _cal
import datetime as dt
import math
import json
import logging
from dataclasses import dataclass, field
from typing import Optional

import numpy as np

from . import pricing
from . import contracts
from .definitions import iv_rv_spread, to_vol_points
from .costs import compute_round_trip_cost
from .risk_profile import classify_structure, sizing_max_loss

log = logging.getLogger(__name__)


# ── configuration ──────────────────────────────────────────────────────────────

@dataclass
class BacktestConfig:
    wing_frac:                  float = 0.06
    assumed_vix:                float = 0.167
    use_realized_vol:           bool  = False
    rv_window:                  int   = 20
    rv_multiple:                float = 1.15
    capital:                    float = 500_000.0
    risk_per_trade:             float = 0.10
    # Contract facts: None → the [contracts.<symbol>] spec AS OF THE RUN DATE
    # (resolved in __post_init__ and recorded in the run's config_json).  The
    # backtest is a what-if at today's contract terms; historical lot sizes
    # are not on file, so it never reads a dated lot size per entry date.
    symbol:                     Optional[str]   = None
    lot_size:                   Optional[int]   = None
    strike_step:                Optional[float] = None
    expiry_weekday:             Optional[int]   = None   # Monday = 0; None → spec
    # None → [quant].r / [quant].q from config.toml (resolved in __post_init__)
    r:                          Optional[float] = None
    q:                          Optional[float] = None
    start_date: Optional[str]         = None
    end_date:   Optional[str]         = None
    # Multi-strategy (section 4.1)
    strategies:                 list  = field(default_factory=lambda: ["iron_fly", "iron_condor"])
    short_frac:                 float = 0.02    # iron condor short strikes
    condor_wing_frac:           float = 0.05    # iron condor wing strikes
    apply_gates:                bool  = True    # enforce playbook hard gates
    # Exit simulation (section 7 "The Clock")
    simulate_exits:             bool  = True
    profit_target_frac:         float = 0.25   # exit when remaining value ≤ 25% of credit
    stop_loss_multiple:         float = 2.0    # exit when loss ≥ 2× entry credit
    time_weighted_elapsed_min:  float = 0.50   # 50% of cycle elapsed
    time_weighted_captured_min: float = 0.60   # 60% of credit captured

    def __post_init__(self):
        if self.r is None:
            self.r = pricing.default_rate()
        if self.q is None:
            self.q = pricing.default_dividend_yield()
        if self.symbol is None:
            self.symbol = contracts.primary_symbol()
        # Each raises ContractSpecError when config.toml does not state the
        # fact — the backtest refuses rather than assume a grid or a lot.
        if self.lot_size is None:
            self.lot_size = contracts.lot_size_for(self.symbol)
        if self.strike_step is None:
            self.strike_step = contracts.strike_step_for(self.symbol)
        if self.expiry_weekday is None:
            self.expiry_weekday = contracts.expiry_weekday_for(self.symbol)


# ── result types ───────────────────────────────────────────────────────────────

@dataclass
class BacktestTradeResult:
    entry_date:    str
    expiry_date:   str
    spot_entry:    float
    spot_exit:     float
    vix_entry:     float
    K:             float
    Ku:            float
    Kd:            float
    dte_cal:       int
    credit_pts:    float
    max_loss_pts:  float
    n_lots:        int
    gross_pnl_pts: float
    gross_pnl_inr: float
    cost_inr:      float
    net_pnl_inr:   float
    cum_pnl_inr:   float
    exit_type:     str     # expiry | profit_target | stop_loss | time_weighted | skip_*
    regime:        str   = "R7"
    sigma_source:  str   = "assumed_vix"
    strategy_name: str   = "iron_fly"
    Ksc:           float = 0.0   # short call strike (= K for iron_fly)
    Ksp:           float = 0.0   # short put strike  (= K for iron_fly)


@dataclass
class BacktestMetrics:
    n_trades:              int
    n_wins:                int
    win_rate:              float
    total_pnl_inr:         float
    annualized_return_pct: float
    max_drawdown_pct:      float
    sharpe_ratio:          Optional[float]
    avg_pnl_pts:           float
    best_trade_pts:        float
    worst_trade_pts:       float
    avg_dte:               float


@dataclass
class BacktestResult:
    config:  BacktestConfig
    trades:  list[BacktestTradeResult]
    metrics: BacktestMetrics
    run_ts:  str


# ── calendar helpers ───────────────────────────────────────────────────────────

def _last_expiry_weekday(year: int, month: int, weekday: Optional[int] = None) -> dt.date:
    """Last `weekday` (Monday = 0) of the month — the monthly expiry's natural
    date.  `weekday` None reads the contract spec ([contracts].expiry_weekday).
    No holiday roll-back: the backtest settles on the daily close nearest
    that date (see `_monthly_cycles` callers)."""
    if weekday is None:
        weekday = contracts.expiry_weekday_for()
    last_day = _cal.monthrange(year, month)[1]
    d = dt.date(year, month, last_day)
    offset = (d.weekday() - int(weekday)) % 7
    return d - dt.timedelta(days=offset)


def _last_tuesday(year: int, month: int) -> dt.date:
    """Backwards-compatible name: the last expiry weekday of the month as the
    contract spec defines it (Tuesday for NIFTY since Sep 2025)."""
    return _last_expiry_weekday(year, month)


def _monthly_cycles(
    ohlc_dates: set[dt.date],
    start: Optional[dt.date],
    end: Optional[dt.date],
    expiry_weekday: Optional[int] = None,
) -> list[tuple[dt.date, dt.date]]:
    """
    Generate (entry_date, expiry_date) pairs.

    entry_date  = earliest OHLC date in [month_start, expiry_date - 5d]
    expiry_date = last expiry weekday of the month (contract spec)
    """
    if not ohlc_dates:
        return []

    sorted_dates = sorted(ohlc_dates)
    first_date   = max(start or sorted_dates[0], sorted_dates[0])
    last_date    = min(end   or sorted_dates[-1], sorted_dates[-1])

    cycles = []
    y, m = first_date.year, first_date.month
    while dt.date(y, m, 1) <= last_date:
        expiry = _last_expiry_weekday(y, m, expiry_weekday)
        if expiry < first_date or expiry > last_date:
            m += 1
            if m > 12:
                m = 1
                y += 1
            continue

        min_entry = dt.date(y, m, 1) if m > 1 else expiry - dt.timedelta(days=30)
        max_entry = expiry - dt.timedelta(days=10)
        entry = next(
            (d for d in sorted_dates if min_entry <= d <= max_entry),
            None,
        )
        if entry is not None:
            cycles.append((entry, expiry))

        m += 1
        if m > 12:
            m = 1
            y += 1

    return cycles


# ── pricing helpers ────────────────────────────────────────────────────────────

def _snap(value: float, step: Optional[float]) -> float:
    """Nearest strike on the contract grid (contracts.round_to_strike)."""
    return contracts.round_to_strike(value, step)


def _trailing_rv(closes: list[float], window: int) -> float:
    """Annualised realized vol from the last `window` log-returns."""
    if len(closes) < 2:
        return 0.15
    n = min(window, len(closes) - 1)
    log_rets = [math.log(closes[-i] / closes[-i - 1]) for i in range(1, n + 1)]
    if len(log_rets) < 2:
        return 0.15
    mean = sum(log_rets) / len(log_rets)
    var  = sum((r - mean) ** 2 for r in log_rets) / (len(log_rets) - 1)
    return math.sqrt(var * 252)


# Every model price in the backtest comes from quant/pricing: Black-76 on the
# carry forward S·e^{(r−q)T} (no chain to read parity from), flat σ, T on
# the calendar ACT/365 clock — the clock the assumed VIX is quoted on.
_T_CONVENTION = pricing.T_CALENDAR


def _model_net_credit(spot: float, legs: list[dict], T: float, r: float, q: float,
                      sigma: float) -> float:
    """Net premium (+ = credit received) of `legs` at flat σ."""
    F = pricing.carry_forward(spot, T, r, q)
    return pricing.price_legs(legs, F=F, T=T, r=r, sigma=sigma,
                              t_convention=_T_CONVENTION).net_premium


def _fly_legs(K: float, Ku: float, Kd: float) -> list[dict]:
    return [
        {"strike": K,  "opt_type": "CE", "action": "sell"},
        {"strike": K,  "opt_type": "PE", "action": "sell"},
        {"strike": Ku, "opt_type": "CE", "action": "buy"},
        {"strike": Kd, "opt_type": "PE", "action": "buy"},
    ]


def _condor_legs(Ksc: float, Ksp: float, Ku: float, Kd: float) -> list[dict]:
    return [
        {"strike": Ksc, "opt_type": "CE", "action": "sell"},
        {"strike": Ksp, "opt_type": "PE", "action": "sell"},
        {"strike": Ku,  "opt_type": "CE", "action": "buy"},
        {"strike": Kd,  "opt_type": "PE", "action": "buy"},
    ]


def _bs_iron_fly_credit(
    spot: float, K: float, Ku: float, Kd: float,
    T: float, r: float, q: float, sigma: float,
) -> float:
    """Net credit for iron fly (positive = credit received)."""
    return _model_net_credit(spot, _fly_legs(K, Ku, Kd), T, r, q, sigma)


def _bs_iron_condor_credit(
    spot: float, Ksc: float, Ksp: float, Ku: float, Kd: float,
    T: float, r: float, q: float, sigma: float,
) -> float:
    """Net credit for iron condor (sell OTM strangle, buy wings)."""
    return _model_net_credit(spot, _condor_legs(Ksc, Ksp, Ku, Kd), T, r, q, sigma)


def _terminal_pnl(spot_exit: float, K: float, Ku: float, Kd: float,
                   credit: float) -> float:
    """Iron-fly P&L at expiry (capped beyond wings)."""
    intrinsic = max(spot_exit - K, 0) + max(K - spot_exit, 0)
    wing_gain  = max(spot_exit - Ku, 0) + max(Kd - spot_exit, 0)
    return credit - intrinsic + wing_gain


def _terminal_pnl_condor(
    spot_exit: float, Ksc: float, Ksp: float, Ku: float, Kd: float,
    credit: float,
) -> float:
    """Iron-condor P&L at expiry (capped beyond wings)."""
    short_loss = max(spot_exit - Ksc, 0) + max(Ksp - spot_exit, 0)
    long_gain  = max(spot_exit - Ku,  0) + max(Kd - spot_exit,  0)
    return credit - short_loss + long_gain


def _terminal_pnl_general(
    spot_exit: float, strategy_name: str,
    K: float, Ksc: float, Ksp: float, Ku: float, Kd: float,
    credit: float,
) -> float:
    if "condor" in strategy_name:
        return _terminal_pnl_condor(spot_exit, Ksc, Ksp, Ku, Kd, credit)
    return _terminal_pnl(spot_exit, K, Ku, Kd, credit)


def _structure_max_loss(Ksc: float, Ksp: float, Ku: float, Kd: float, credit: float) -> float:
    """
    Max loss of the short call-spread + short put-spread structure (iron fly
    when Ksc == Ksp), taken numerically from its expiry payoff rather than
    from one wing's width — so uneven wings after strike snapping are sized
    on the wider side.
    """
    legs = [
        {"strike": Ksc, "opt_type": "CE", "action": "sell"},
        {"strike": Ku,  "opt_type": "CE", "action": "buy"},
        {"strike": Ksp, "opt_type": "PE", "action": "sell"},
        {"strike": Kd,  "opt_type": "PE", "action": "buy"},
    ]
    return sizing_max_loss(classify_structure(legs, credit))


def _bs_current_value(
    strategy_name: str,
    spot: float, K: float, Ksc: float, Ksp: float,
    Ku: float, Kd: float,
    T_rem: float, r: float, q: float, sigma: float,
) -> float:
    """Current net value of the short-premium position (cost to close)."""
    legs = _condor_legs(Ksc, Ksp, Ku, Kd) if "condor" in strategy_name else _fly_legs(K, Ku, Kd)
    return _model_net_credit(spot, legs, T_rem, r, q, sigma)


# ── strategy gates (playbook section 4.1) ─────────────────────────────────────

def _strategy_gates(
    name: str, vrp: float, iv_percentile: float, dte_cal: int, regime: str,
) -> bool:
    """Return True if the strategy passes all playbook hard gates."""
    vrp_pts = to_vol_points(vrp)   # canonical decimal → vol points
    if name == "iron_fly":
        return (
            regime in {"R1", "R7"}
            and vrp_pts > 1.5
            and iv_percentile >= 55
            and 14 <= dte_cal <= 45
        )
    if name == "iron_condor":
        return (
            regime in {"R1", "R3", "R4", "R7"}
            and vrp_pts > 1.0
            and iv_percentile >= 45
            and 14 <= dte_cal <= 63
        )
    return True


def _strategy_score(name: str, vrp: float, iv_percentile: float, regime: str) -> float:
    """Score for strategy ranking (higher = preferred)."""
    vrp_pts = to_vol_points(vrp)
    if name == "iron_fly":
        regime_bonus = 15 if regime == "R1" else 5
        return vrp_pts * 2.0 + regime_bonus
    if name == "iron_condor":
        regime_bonus = 10 if regime == "R1" else 8 if regime in {"R3", "R4"} else 5
        return vrp_pts * 1.5 + regime_bonus
    return 0.0


# ── intra-month exit simulation ────────────────────────────────────────────────

def _simulate_exits(
    strategy_name: str,
    entry_date: dt.date,
    expiry_date: dt.date,
    K: float, Ksc: float, Ksp: float, Ku: float, Kd: float,
    credit: float, dte_cal: int,
    sigma: float, r: float, q: float,
    close_map: dict, sorted_dates: list,
    profit_target_frac: float,
    stop_loss_multiple: float,
    time_weighted_elapsed: float,
    time_weighted_captured: float,
) -> tuple[float, str, float]:
    """
    Walk through intra-month OHLC closes and check playbook exit rules.

    Returns (gross_pnl_pts, exit_type, spot_at_exit).
    """
    intra = [d for d in sorted_dates if entry_date < d <= expiry_date]

    for d in intra:
        spot = close_map.get(d)
        if spot is None:
            continue

        dte_rem = (expiry_date - d).days

        if dte_rem <= 0:
            pnl = _terminal_pnl_general(spot, strategy_name, K, Ksc, Ksp, Ku, Kd, credit)
            return pnl, "expiry", spot

        # calendar time to the expiry close (ACT/365), the clock the VIX-type
        # σ is quoted on — not calendar days over a 252 trading-day year
        T_rem = pricing.time_to_expiry(d, expiry_date, convention=_T_CONVENTION)
        current_val = _bs_current_value(
            strategy_name, spot, K, Ksc, Ksp, Ku, Kd, T_rem, r, q, sigma
        )
        mtm = credit - current_val
        elapsed_frac = 1.0 - dte_rem / dte_cal

        # Profit target: value decayed to profit_target_frac of original
        if current_val <= credit * profit_target_frac:
            return mtm, "profit_target", spot

        # Stop loss: unrealised loss ≥ stop_loss_multiple × entry credit
        loss = max(0.0, current_val - credit)
        if loss >= credit * stop_loss_multiple:
            return -loss, "stop_loss", spot

        # Time-weighted profit: ≥50% elapsed AND ≥60% captured
        pct_captured = mtm / credit if credit > 0 else 0.0
        if elapsed_frac >= time_weighted_elapsed and pct_captured >= time_weighted_captured:
            return mtm, "time_weighted", spot

    # Nothing triggered — use terminal expiry payoff
    spot_exp = close_map.get(expiry_date)
    if spot_exp is None:
        nearest = min(
            (d for d in sorted_dates
             if d <= expiry_date and d >= expiry_date - dt.timedelta(3)),
            key=lambda d: abs((d - expiry_date).days),
            default=None,
        )
        spot_exp = close_map.get(nearest) if nearest else None
    if spot_exp is None:
        return 0.0, "skip_no_data", 0.0

    pnl = _terminal_pnl_general(spot_exp, strategy_name, K, Ksc, Ksp, Ku, Kd, credit)
    return pnl, "expiry", spot_exp


# ── OHLC-based regime classification ──────────────────────────────────────────

def _ohlc_regime(
    closes: list[float],
    highs:  list[float],
    lows:   list[float],
    sigma: float,
    rv: float,
) -> str:
    """
    Classify regime from OHLC at entry date.

    Available in historical backtest: vrp, adx_14, eff_ratio, range_score.
    """
    n = len(closes)
    if n < 20:
        return "R7"

    vrp = iv_rv_spread(sigma, rv)   # same definition as the live `vrp` column

    # ADX-14
    try:
        period = 14
        c  = closes[-period * 3:]
        h  = highs[-period * 3:]
        lo = lows[-period * 3:]
        if len(c) < period * 2:
            adx = None
        else:
            def _wilder(arr, p):
                alpha = 1.0 / p
                out = [arr[0]]
                for x in arr[1:]:
                    out.append(alpha * x + (1 - alpha) * out[-1])
                return out
            tr_arr, pdm_arr, ndm_arr = [], [], []
            for i in range(1, len(c)):
                tr_arr.append(max(h[i] - lo[i], abs(h[i] - c[i-1]), abs(lo[i] - c[i-1])))
                up = h[i] - h[i-1]; dn = lo[i-1] - lo[i]
                pdm_arr.append(up if up > dn and up > 0 else 0.0)
                ndm_arr.append(dn if dn > up and dn > 0 else 0.0)
            atr_s = _wilder(tr_arr, period)
            pdm_s = _wilder(pdm_arr, period)
            ndm_s = _wilder(ndm_arr, period)
            pdi   = [100 * p / a if a > 0 else 0 for p, a in zip(pdm_s, atr_s)]
            ndi   = [100 * n / a if a > 0 else 0 for n, a in zip(ndm_s, atr_s)]
            dx    = [100 * abs(p - n) / (p + n) if (p + n) > 0 else 0 for p, n in zip(pdi, ndi)]
            adx_arr = _wilder(dx, period)
            adx = adx_arr[-1]
    except Exception:
        adx = None

    # Efficiency ratio (20-day)
    try:
        w   = 20
        net = abs(closes[-1] - closes[-w])
        path = sum(abs(closes[-w + i] - closes[-w + i - 1]) for i in range(1, w))
        eff_ratio = net / path if path > 0 else 0.0
    except Exception:
        eff_ratio = 0.0

    # Range score
    try:
        daily_ranges = [highs[i] - lows[i] for i in range(-20, 0)]
        atr20 = sum(daily_ranges) / len(daily_ranges) if daily_ranges else 1
        range_score = sum(1 for r in daily_ranges if r <= atr20 * 1.1) / len(daily_ranges)
    except Exception:
        range_score = 0.5

    if adx is not None and adx >= 30 and eff_ratio >= 0.55:
        return "R4"
    if adx is not None and 20 <= adx < 30 and eff_ratio >= 0.40:
        return "R3"
    if vrp >= 0.015 and range_score >= 0.55 and (adx is None or adx <= 25):
        return "R1"
    if vrp >= 0.005 and rv >= 0.14 and (adx is None or adx <= 28):
        return "R8"
    if vrp <= 0.005:
        return "R2"
    return "R7"


# ── performance metrics ────────────────────────────────────────────────────────

def compute_metrics(
    trades: list[BacktestTradeResult],
    capital: float,
) -> BacktestMetrics:
    """Aggregate metrics from executed (non-skip) trades."""
    if not trades:
        return BacktestMetrics(
            n_trades=0, n_wins=0, win_rate=0.0,
            total_pnl_inr=0.0, annualized_return_pct=0.0,
            max_drawdown_pct=0.0, sharpe_ratio=None,
            avg_pnl_pts=0.0, best_trade_pts=0.0, worst_trade_pts=0.0,
            avg_dte=0.0,
        )

    n        = len(trades)
    wins     = [t for t in trades if t.net_pnl_inr > 0]
    pnl_pts  = [t.gross_pnl_pts for t in trades]
    pnl_inr  = [t.net_pnl_inr   for t in trades]

    total_pnl   = sum(pnl_inr)
    avg_pnl_pts = sum(pnl_pts) / n
    avg_dte     = sum(t.dte_cal for t in trades) / n

    try:
        d0    = dt.date.fromisoformat(trades[0].entry_date)
        d1    = dt.date.fromisoformat(trades[-1].expiry_date)
        years = max((d1 - d0).days / 365.25, 1 / 12)
    except Exception:
        years = n / 12
    ann_return_pct = (total_pnl / capital) / years * 100

    equity = [0.0] + [t.cum_pnl_inr for t in trades]
    peak   = equity[0]
    max_dd = 0.0
    for e in equity:
        if e > peak:
            peak = e
        dd = (peak - e) / max(capital, 1)
        max_dd = max(max_dd, dd)

    sharpe: Optional[float] = None
    if n >= 4:
        monthly_rets = [p / capital for p in pnl_inr]
        mean_r = sum(monthly_rets) / n
        var_r  = sum((r - mean_r) ** 2 for r in monthly_rets) / (n - 1)
        std_r  = math.sqrt(var_r)
        if std_r > 0:
            sharpe = round(mean_r / std_r * math.sqrt(12), 3)

    return BacktestMetrics(
        n_trades=n,
        n_wins=len(wins),
        win_rate=round(len(wins) / n, 4),
        total_pnl_inr=round(total_pnl, 2),
        annualized_return_pct=round(ann_return_pct, 2),
        max_drawdown_pct=round(max_dd * 100, 2),
        sharpe_ratio=sharpe,
        avg_pnl_pts=round(avg_pnl_pts, 2),
        best_trade_pts=round(max(pnl_pts), 2),
        worst_trade_pts=round(min(pnl_pts), 2),
        avg_dte=round(avg_dte, 1),
    )


# ── main engine ────────────────────────────────────────────────────────────────

def run_backtest(
    ohlc: list[dict],
    cfg: BacktestConfig,
    costs_cfg,
) -> BacktestResult:
    """
    Run a multi-strategy theoretical backtest.

    ohlc      — list of dicts with 'date', 'close' (and optionally 'high', 'low')
    cfg       — BacktestConfig
    costs_cfg — CostsSettings

    Returns BacktestResult with all monthly trades and aggregate metrics.
    """
    run_ts = dt.datetime.now().isoformat()[:19]

    close_map: dict[dt.date, float] = {}
    high_map:  dict[dt.date, float] = {}
    low_map:   dict[dt.date, float] = {}
    for row in ohlc:
        try:
            d = dt.date.fromisoformat(str(row["date"])[:10])
            c = float(row["close"])
            close_map[d] = c
            high_map[d]  = float(row.get("high") or c)
            low_map[d]   = float(row.get("low")  or c)
        except Exception:
            continue

    start = dt.date.fromisoformat(cfg.start_date) if cfg.start_date else None
    end   = dt.date.fromisoformat(cfg.end_date)   if cfg.end_date   else None

    cycles       = _monthly_cycles(set(close_map.keys()), start, end, cfg.expiry_weekday)
    sorted_dates = sorted(close_map.keys())
    budget       = cfg.capital * cfg.risk_per_trade

    trades:       list[BacktestTradeResult] = []
    cum_pnl       = 0.0
    sigma_history: list[float] = []   # rolling IV history for percentile gate

    for entry_date, expiry_date in cycles:
        spot_entry = close_map.get(entry_date)
        if spot_entry is None:
            continue

        # IV estimate
        idx = sorted_dates.index(entry_date) if entry_date in sorted_dates else len(sorted_dates) - 1
        window_dates = sorted_dates[max(0, idx - 40): idx + 1]
        prev_closes  = [close_map[d] for d in window_dates]
        prev_highs   = [high_map[d]  for d in window_dates]
        prev_lows    = [low_map[d]   for d in window_dates]
        rv = _trailing_rv(prev_closes, cfg.rv_window)

        if cfg.use_realized_vol:
            sigma        = max(rv * cfg.rv_multiple, 0.05)
            sigma_source = f"rv×{cfg.rv_multiple}"
        else:
            sigma        = cfg.assumed_vix
            sigma_source = f"VIX {cfg.assumed_vix * 100:.1f}%"

        regime = _ohlc_regime(prev_closes, prev_highs, prev_lows, sigma, rv)
        vrp    = iv_rv_spread(sigma, rv)

        # Rolling iv_percentile (walk-forward, no lookahead)
        if len(sigma_history) >= 6:
            iv_pct = sum(1 for s in sigma_history if s <= sigma) / len(sigma_history) * 100
        else:
            iv_pct = 100.0   # insufficient history — assume IV is rich
        sigma_history.append(sigma)

        # ATM strike (used as reference regardless of strategy)
        K_atm = _snap(spot_entry, cfg.strike_step)

        dte_cal = (expiry_date - entry_date).days
        T       = pricing.time_to_expiry(entry_date, expiry_date, convention=_T_CONVENTION)

        # Enumerate candidate strategies, apply gates, pick best
        best: Optional[dict] = None
        for strat_name in cfg.strategies:
            if strat_name == "iron_fly":
                Ku_s  = _snap(spot_entry * (1 + cfg.wing_frac),  cfg.strike_step)
                Kd_s  = _snap(spot_entry * (1 - cfg.wing_frac),  cfg.strike_step)
                Ksc_s = Ksp_s = K_atm
                if Ku_s <= K_atm or Kd_s >= K_atm:
                    continue
                credit_s  = _bs_iron_fly_credit(spot_entry, K_atm, Ku_s, Kd_s, T, cfg.r, cfg.q, sigma)
                max_loss_s = _structure_max_loss(K_atm, K_atm, Ku_s, Kd_s, credit_s)

            elif strat_name == "iron_condor":
                Ksc_s = _snap(spot_entry * (1 + cfg.short_frac),       cfg.strike_step)
                Ksp_s = _snap(spot_entry * (1 - cfg.short_frac),       cfg.strike_step)
                Ku_s  = _snap(spot_entry * (1 + cfg.condor_wing_frac), cfg.strike_step)
                Kd_s  = _snap(spot_entry * (1 - cfg.condor_wing_frac), cfg.strike_step)
                if Ksc_s >= Ku_s or Ksp_s <= Kd_s or Ksc_s == K_atm or Ksp_s == K_atm:
                    continue
                credit_s   = _bs_iron_condor_credit(
                    spot_entry, Ksc_s, Ksp_s, Ku_s, Kd_s, T, cfg.r, cfg.q, sigma
                )
                max_loss_s = _structure_max_loss(Ksc_s, Ksp_s, Ku_s, Kd_s, credit_s)
            else:
                continue

            if credit_s <= 0 or max_loss_s <= 0:
                continue

            if cfg.apply_gates and not _strategy_gates(strat_name, vrp, iv_pct, dte_cal, regime):
                continue

            score = _strategy_score(strat_name, vrp, iv_pct, regime)
            if best is None or score > best["score"]:
                best = {
                    "name":     strat_name,
                    "credit":   credit_s,
                    "max_loss": max_loss_s,
                    "Ksc":      Ksc_s,
                    "Ksp":      Ksp_s,
                    "Ku":       Ku_s,
                    "Kd":       Kd_s,
                    "score":    score,
                }

        if best is None:
            # No strategy cleared gates — skip cycle silently
            continue

        strategy_name = best["name"]
        credit        = best["credit"]
        max_loss      = best["max_loss"]
        Ksc           = best["Ksc"]
        Ksp           = best["Ksp"]
        Ku            = best["Ku"]
        Kd            = best["Kd"]

        # Sizing
        n_lots = int(budget // (max_loss * cfg.lot_size))
        if n_lots < 1:
            trades.append(BacktestTradeResult(
                entry_date=entry_date.isoformat(),
                expiry_date=expiry_date.isoformat(),
                spot_entry=round(spot_entry, 2),
                spot_exit=round(close_map.get(expiry_date, spot_entry), 2),
                vix_entry=round(sigma, 4),
                K=K_atm, Ku=Ku, Kd=Kd, dte_cal=dte_cal,
                credit_pts=round(credit, 2),
                max_loss_pts=round(max_loss, 2),
                n_lots=0, gross_pnl_pts=0.0, gross_pnl_inr=0.0,
                cost_inr=0.0, net_pnl_inr=0.0, cum_pnl_inr=cum_pnl,
                exit_type="skip_budget",
                regime=regime, sigma_source=sigma_source,
                strategy_name=strategy_name, Ksc=Ksc, Ksp=Ksp,
            ))
            continue

        # Exit: simulate intra-month or settle at expiry
        if cfg.simulate_exits:
            gross_pnl_pts, exit_type, spot_exit = _simulate_exits(
                strategy_name=strategy_name,
                entry_date=entry_date, expiry_date=expiry_date,
                K=K_atm, Ksc=Ksc, Ksp=Ksp, Ku=Ku, Kd=Kd,
                credit=credit, dte_cal=dte_cal,
                sigma=sigma, r=cfg.r, q=cfg.q,
                close_map=close_map, sorted_dates=sorted_dates,
                profit_target_frac=cfg.profit_target_frac,
                stop_loss_multiple=cfg.stop_loss_multiple,
                time_weighted_elapsed=cfg.time_weighted_elapsed_min,
                time_weighted_captured=cfg.time_weighted_captured_min,
            )
        else:
            spot_exit = close_map.get(expiry_date)
            if spot_exit is None:
                nearest = min(
                    (d for d in sorted_dates
                     if d <= expiry_date and d >= expiry_date - dt.timedelta(3)),
                    key=lambda d: abs((d - expiry_date).days),
                    default=None,
                )
                spot_exit = close_map.get(nearest) if nearest else None
            if spot_exit is None:
                continue
            gross_pnl_pts = _terminal_pnl_general(
                spot_exit, strategy_name, K_atm, Ksc, Ksp, Ku, Kd, credit
            )
            exit_type = "expiry"

        gross_pnl_inr = gross_pnl_pts * cfg.lot_size * n_lots
        exit_debit    = max(0.0, credit - gross_pnl_pts)
        cost = compute_round_trip_cost(
            entry_credit_pts=credit,
            exit_debit_pts=exit_debit,
            n_lots=n_lots,
            lot_size=cfg.lot_size,
            costs_cfg=costs_cfg,
        )
        net_pnl_inr = gross_pnl_inr - cost.total
        cum_pnl    += net_pnl_inr

        trades.append(BacktestTradeResult(
            entry_date=entry_date.isoformat(),
            expiry_date=expiry_date.isoformat(),
            spot_entry=round(spot_entry, 2),
            spot_exit=round(spot_exit, 2),
            vix_entry=round(sigma, 4),
            K=K_atm, Ku=Ku, Kd=Kd, dte_cal=dte_cal,
            credit_pts=round(credit, 2),
            max_loss_pts=round(max_loss, 2),
            n_lots=n_lots,
            gross_pnl_pts=round(gross_pnl_pts, 2),
            gross_pnl_inr=round(gross_pnl_inr, 2),
            cost_inr=round(cost.total, 2),
            net_pnl_inr=round(net_pnl_inr, 2),
            cum_pnl_inr=round(cum_pnl, 2),
            exit_type=exit_type,
            regime=regime, sigma_source=sigma_source,
            strategy_name=strategy_name, Ksc=Ksc, Ksp=Ksp,
        ))
        log.debug("Trade %s→%s %s K=%g/%g/%g credit=%.1f pnl=%.1f [%s]",
                  entry_date, expiry_date, strategy_name,
                  Ksc, K_atm, Ksp, credit, net_pnl_inr, exit_type)

    # Metrics on executed trades only (exclude all skip_* types)
    _skip = {"skip_budget", "skip_no_data", "skip_gates"}
    executed = [t for t in trades if t.exit_type not in _skip]
    metrics  = compute_metrics(executed, cfg.capital)

    return BacktestResult(config=cfg, trades=trades, metrics=metrics, run_ts=run_ts)
