"""
quant/playbook.py — position marking and exit-rule evaluation.

Pure functions only (no DB access).  DB persistence is handled in main.py
and the positions API route.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Optional

import pytz

IST = pytz.timezone("Asia/Kolkata")


# ── output types ───────────────────────────────────────────────────────────────

@dataclass
class ExitAlert:
    rule: str       # profit_target | remaining_value | stop_loss | time_stop | time_weighted_profit
    message: str
    severity: str   # info | warn | urgent
    value: float    # the metric that triggered (e.g. pct_captured)


@dataclass
class MarkResult:
    mtm_pts: float          # signed P&L in pts (+= profit, -= loss)
    current_value: float    # current net cost to close in pts
    pct_captured: float     # fraction of entry_credit captured [0..1]
    pct_of_max_loss: float  # abs(loss_pts) / max_loss [0..1]
    net_delta: float
    net_gamma: float
    net_vega: float
    net_theta: float
    alerts: list[ExitAlert] = field(default_factory=list)


# ── row helpers ────────────────────────────────────────────────────────────────

def _index_rows(rows) -> dict:
    """Build {(strike, opt_type) -> row} lookup."""
    return {(float(r.strike), r.opt_type.upper()): r for r in rows}


def _mid_from_row(row) -> Optional[float]:
    mid = getattr(row, "mid", None)
    if mid is not None:
        return float(mid)
    bid = getattr(row, "bid", None)
    ask = getattr(row, "ask", None)
    if bid is not None and ask is not None:
        return (float(bid) + float(ask)) / 2.0
    ltp = getattr(row, "ltp", None)
    return float(ltp) if ltp is not None else None


def _lookup_mid(rows_by_key: dict, strike: float, opt_type: str) -> Optional[float]:
    row = rows_by_key.get((float(strike), opt_type.upper()))
    return _mid_from_row(row) if row is not None else None


# ── current value ──────────────────────────────────────────────────────────────

def compute_current_value(legs: list[dict], rows_by_key: dict) -> tuple[float, bool]:
    """
    Net current cost to re-purchase the position (in pts, +ve = value remains).

    Returns (current_value, all_found) where all_found=False means ≥1 leg
    price was missing and zero was used as a fallback.

    Calculation mirrors entry: shorts contribute positively (they cost money to
    buy back), longs contribute negatively (they return money when sold).
      current_value = sum(mid_shorts) − sum(mid_longs)
    """
    total_short = 0.0
    total_long = 0.0
    missing = 0

    for leg in legs:
        strike = float(leg["strike"])
        opt_type = str(leg["opt_type"]).upper()
        direction = str(leg["direction"]).lower()
        mid = _lookup_mid(rows_by_key, strike, opt_type)
        if mid is None:
            missing += 1
            mid = 0.0
        if direction == "sell":
            total_short += mid
        else:
            total_long += mid

    return total_short - total_long, missing == 0


# ── Greeks ─────────────────────────────────────────────────────────────────────

def compute_current_greeks(
    legs: list[dict],
    rows_by_key: dict,
    n_lots: int,
    lot_size: int,
) -> dict[str, float]:
    """Net signed Greeks for the full position (n_lots × lot_size contracts)."""
    net: dict[str, float] = {"delta": 0.0, "gamma": 0.0, "vega": 0.0, "theta": 0.0}
    for leg in legs:
        strike = float(leg["strike"])
        opt_type = str(leg["opt_type"]).upper()
        direction = str(leg["direction"]).lower()
        row = rows_by_key.get((strike, opt_type))
        if row is None:
            continue
        sign = -1 if direction == "sell" else 1
        for greek in net:
            v = getattr(row, greek, None)
            if v is not None:
                net[greek] += sign * float(v) * n_lots * lot_size
    return net


# ── strategy taxonomy for exit rules ──────────────────────────────────────────

def _target_frac(strategy_name: str, exits) -> float:
    name = strategy_name.lower()
    if "fly" in name:
        return exits.iron_fly_target_frac
    if "condor" in name:
        return exits.iron_condor_target_frac_short
    if any(name.startswith(p) for p in ("bull_put_spread", "bear_call_spread", "jade_lizard")):
        return exits.credit_spread_target_frac
    return exits.debit_spread_target_frac


def _loss_multiple(strategy_name: str, exits) -> float:
    name = strategy_name.lower()
    if "fly" in name or "condor" in name:
        return exits.loss_multiple_fly
    return exits.loss_multiple_spread


# ── exit rules (pure) ──────────────────────────────────────────────────────────

def evaluate_exits(
    current_value: float,
    entry_credit: float,
    max_loss: float,
    entry_dte: float,
    current_dte: float,
    snap_ts_ist: str,
    exits_cfg,
    strategy_name: str = "",
) -> list[ExitAlert]:
    """
    Evaluate all configurable exit rules.  Returns a list of fired alerts.

    Rules:
      1. Profit target  — current_value ≤ entry_credit × (1 − target_frac)
      2. Remaining floor — current_value ≤ entry_credit × remaining_value_floor
      3. Stop loss       — unrealized loss ≥ entry_credit × loss_multiple
      4. Time stop       — DTE ≤ 1 AND snap time ≥ time_stop_hour:time_stop_minute
      5. Time-weighted   — elapsed_frac ≥ time_weighted_time_max
                           AND pct_captured ≥ time_weighted_profit_min
    """
    alerts: list[ExitAlert] = []
    if entry_credit <= 0:
        return alerts

    tf = _target_frac(strategy_name, exits_cfg)
    lm = _loss_multiple(strategy_name, exits_cfg)
    pct_captured = (entry_credit - current_value) / entry_credit

    # 1. Profit target
    profit_threshold = entry_credit * (1.0 - tf)
    if current_value <= profit_threshold:
        alerts.append(ExitAlert(
            rule="profit_target",
            message=(
                f"Profit target hit: {pct_captured:.1%} of credit captured "
                f"(target {tf:.0%}). Consider closing."
            ),
            severity="info",
            value=round(pct_captured, 4),
        ))

    # 2. Remaining value floor (close and lock in near-full premium)
    floor_threshold = entry_credit * exits_cfg.remaining_value_floor
    if current_value <= floor_threshold:
        remaining_frac = current_value / entry_credit
        alerts.append(ExitAlert(
            rule="remaining_value",
            message=(
                f"Remaining value low: {current_value:.1f} pts left "
                f"({remaining_frac:.1%} of credit). "
                "Close to lock in gains and avoid last-day risk."
            ),
            severity="info",
            value=round(remaining_frac, 4),
        ))

    # 3. Stop loss
    loss_pts = max(0.0, current_value - entry_credit)
    stop_threshold = entry_credit * lm
    if loss_pts >= stop_threshold:
        alerts.append(ExitAlert(
            rule="stop_loss",
            message=(
                f"Stop loss: unrealized loss {loss_pts:.1f} pts "
                f"≥ {lm:.1f}× entry credit ({stop_threshold:.1f} pts). "
                "Consider closing to cut losses."
            ),
            severity="urgent",
            value=round(loss_pts / entry_credit, 4),
        ))

    # 4. Time stop (last trading day)
    if current_dte <= 1:
        try:
            ts = dt.datetime.fromisoformat(str(snap_ts_ist))
            if ts.tzinfo is None:
                ts = IST.localize(ts)
            stop_time = ts.replace(
                hour=exits_cfg.time_stop_hour,
                minute=exits_cfg.time_stop_minute,
                second=0,
                microsecond=0,
            )
            if ts >= stop_time:
                alerts.append(ExitAlert(
                    rule="time_stop",
                    message=(
                        f"Time stop: DTE={current_dte:.0f}, "
                        f"time {ts.strftime('%H:%M')} IST ≥ "
                        f"{exits_cfg.time_stop_hour:02d}:{exits_cfg.time_stop_minute:02d}. "
                        "Close before expiry to avoid assignment risk."
                    ),
                    severity="urgent",
                    value=float(current_dte),
                ))
        except Exception:
            pass

    # 5. Time-weighted profit
    if entry_dte > 0:
        elapsed_frac = 1.0 - (current_dte / entry_dte)
        if (elapsed_frac >= exits_cfg.time_weighted_time_max
                and pct_captured >= exits_cfg.time_weighted_profit_min):
            alerts.append(ExitAlert(
                rule="time_weighted_profit",
                message=(
                    f"Time-weighted exit: {pct_captured:.1%} captured "
                    f"with {elapsed_frac:.1%} of DTE elapsed. "
                    "Favourable time-value ratio — consider closing."
                ),
                severity="info",
                value=round(pct_captured, 4),
            ))

    return alerts


# ── main mark function ─────────────────────────────────────────────────────────

def mark_position(
    legs: list[dict],
    entry_credit: float,
    max_loss: float,
    n_lots: int,
    lot_size: int,
    entry_dte: float,
    current_dte: float,
    snap_ts_ist: str,
    rows,
    exits_cfg,
    strategy_name: str = "",
) -> MarkResult:
    """
    Compute MTM and evaluate all exit rules for one open position.

    legs          — list of dicts: {strike, opt_type, direction, entry_price}
    entry_credit  — net pts collected at entry (positive)
    max_loss      — max pts that can be lost (positive); used for pct_of_max_loss
    n_lots        — number of lots traded
    lot_size      — NSE lot size (contracts per lot)
    entry_dte     — DTE (calendar days) at position open
    current_dte   — DTE (calendar days) now
    snap_ts_ist   — IST timestamp string of the current snapshot
    rows          — iterable of ChainRow objects (or compatible)
    exits_cfg     — ExitsSettings object
    strategy_name — used to pick the correct exit fractions
    """
    rows_by_key = _index_rows(rows)

    current_value, _all_found = compute_current_value(legs, rows_by_key)
    greeks = compute_current_greeks(legs, rows_by_key, n_lots, lot_size)

    mtm_pts = entry_credit - current_value
    pct_captured = mtm_pts / entry_credit if entry_credit > 0 else 0.0
    loss_pts = max(0.0, -mtm_pts)
    pct_of_max_loss = loss_pts / max_loss if max_loss > 0 else 0.0

    alerts = evaluate_exits(
        current_value=current_value,
        entry_credit=entry_credit,
        max_loss=max_loss,
        entry_dte=entry_dte,
        current_dte=current_dte,
        snap_ts_ist=snap_ts_ist,
        exits_cfg=exits_cfg,
        strategy_name=strategy_name,
    )

    return MarkResult(
        mtm_pts=mtm_pts,
        current_value=current_value,
        pct_captured=pct_captured,
        pct_of_max_loss=pct_of_max_loss,
        net_delta=greeks["delta"],
        net_gamma=greeks["gamma"],
        net_vega=greeks["vega"],
        net_theta=greeks["theta"],
        alerts=alerts,
    )
