"""
quant/liquidity.py — per-leg and per-strategy liquidity checks.

Criteria (all configurable in config.toml [liquidity]):
  ATM legs   : OI ≥ atm_oi_min, volume ≥ atm_volume_min,
               spread% ≤ atm_spread_max_pct
  Wing/OTM   : OI ≥ wing_oi_min, volume ≥ wing_volume_min,
               spread% ≤ wing_spread_max_pct, spread_abs ≤ wing_spread_max_abs
  ATM depth  : (bid_qty + ask_qty)/2 ≥ atm_depth_min_lots × lot_size
  Wing depth : same but wing_depth_min_lots

A leg is "ATM" if its strike is within one strike interval of the forward.
"""
from __future__ import annotations
import logging
from dataclasses import dataclass
from typing import Optional

from .contracts import nearest_listed_strike

log = logging.getLogger(__name__)


@dataclass
class LiquidityResult:
    liquid: bool
    failed_legs: list[str]   # human-readable reason per failing leg


def _spread_pct(row) -> Optional[float]:
    """Relative bid-ask spread as a fraction of mid."""
    if row.bid is None or row.ask is None:
        return None
    mid = (row.bid + row.ask) / 2.0
    if mid <= 0:
        return None
    return (row.ask - row.bid) / mid


def _spread_abs(row) -> Optional[float]:
    if row.bid is None or row.ask is None:
        return None
    return row.ask - row.bid


def _is_atm(strike: float, forward: float, strikes: list[float]) -> bool:
    """True if this strike is the nearest one to forward."""
    if not strikes:
        return False
    return nearest_listed_strike(strikes, forward) == float(strike)


def check_strategy_liquidity(
    candidate,
    rows: list,
    forward: float,
    lot_size: int,
    liq_cfg,
) -> LiquidityResult:
    """
    Check whether every leg of `candidate` meets the liquidity thresholds.

    Returns LiquidityResult(liquid=True) if all pass.
    """
    row_map = {(r.strike, r.opt_type): r for r in rows}
    all_strikes = sorted({r.strike for r in rows})
    failed: list[str] = []

    for leg in candidate.legs:
        row = row_map.get((leg.strike, leg.opt_type))
        label = f"{leg.action} {leg.strike}{leg.opt_type}"

        if row is None:
            failed.append(f"{label}: row missing")
            continue

        is_atm = _is_atm(leg.strike, forward, all_strikes)

        # ── OI check ──────────────────────────────────────────────────────────
        if row.oi is not None:
            oi_min = liq_cfg.atm_oi_min if is_atm else liq_cfg.wing_oi_min
            if row.oi < oi_min:
                failed.append(f"{label}: OI {row.oi:,} < {oi_min:,}")

        # ── volume check ──────────────────────────────────────────────────────
        if row.volume is not None:
            vol_min = liq_cfg.atm_volume_min if is_atm else liq_cfg.wing_volume_min
            if row.volume < vol_min:
                failed.append(f"{label}: volume {row.volume:,} < {vol_min:,}")

        # ── spread checks (skip for NSE scrape which has no bid/ask) ──────────
        sp_pct = _spread_pct(row)
        if sp_pct is not None:
            max_pct = liq_cfg.atm_spread_max_pct if is_atm else liq_cfg.wing_spread_max_pct
            if sp_pct > max_pct:
                failed.append(f"{label}: spread% {sp_pct:.1%} > {max_pct:.1%}")

        sp_abs = _spread_abs(row)
        if sp_abs is not None and not is_atm:
            if sp_abs > liq_cfg.wing_spread_max_abs:
                failed.append(f"{label}: spread_abs {sp_abs:.1f} > {liq_cfg.wing_spread_max_abs:.1f}")

        # ── depth check (optional: only if qty fields present) ────────────────
        if row.bid_qty is not None and row.ask_qty is not None:
            depth_lots = (row.bid_qty + row.ask_qty) / 2.0 / lot_size
            min_lots = liq_cfg.atm_depth_min_lots if is_atm else liq_cfg.wing_depth_min_lots
            if depth_lots < min_lots:
                failed.append(f"{label}: depth {depth_lots:.1f} lots < {min_lots}")

    return LiquidityResult(liquid=len(failed) == 0, failed_legs=failed)
