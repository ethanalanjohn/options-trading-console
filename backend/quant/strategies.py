"""
quant/strategies.py — 14 strategy builders.

Each builder takes (snap, rows, cfg) and returns a StrategyCandidate or None
if the required strikes / prices are unavailable.  Whether a candidate is
defined-risk is NOT taken from its name: every candidate carries a
`risk_profile` derived numerically from its expiry payoff
(quant/risk_profile.py), and the recommender gates on that.  Thirteen of the
fourteen builders are contractually capped; the jade lizard carries a naked
short put and is classified `unlimited_downside`, so it is scored for context
but never recommended.

Strategy list
─────────────
Short premium (credit, all four-leg or two-leg defined-risk):
  1  iron_fly            ATM short straddle + equal OTM wings at ~6 %
  2  iron_fly_narrow     same, wings at ~3 %
  3  iron_fly_wide       same, wings at ~9 %
  4  iron_condor         OTM strangle at ~2 % + wings at ~5 %
  5  iron_condor_tight   OTM strangle at ~1 % + wings at ~4 %
  6  bull_put_spread     sell ~1 % OTM put, buy ~3 % OTM put
  7  bull_put_spread_wide sell ~2 % OTM put, buy ~5 % OTM put
  8  bear_call_spread    sell ~1 % OTM call, buy ~3 % OTM call
  9  bear_call_spread_wide sell ~2 % OTM call, buy ~5 % OTM call
 14  jade_lizard         sell ~3 % OTM put + bear call spread 3–6 %

Long premium (debit):
 10  long_straddle       buy ATM call + ATM put
 11  long_strangle       buy ~3 % OTM call + ~3 % OTM put
 12  bull_call_spread    buy ~1 % OTM call, sell ~3 % OTM call
 13  bear_put_spread     buy ~1 % OTM put, sell ~3 % OTM put
"""
from __future__ import annotations
import logging
from dataclasses import dataclass, field
from typing import Optional

import numpy as np

from .risk_profile import RiskProfile, classify_structure, sizing_max_loss
from .pricing import aggregate_greeks
from .contracts import nearest_listed_strike

log = logging.getLogger(__name__)


# ── data structures ────────────────────────────────────────────────────────────

@dataclass
class Leg:
    strike: float
    opt_type: str    # CE | PE
    action: str      # buy | sell
    qty: int = 1


@dataclass
class StrategyCandidate:
    name: str
    legs: list[Leg]
    # pricing (in index points)
    net_credit: float        # positive = net credit received; negative = net debit
    max_profit: float        # payoff peak (for unbounded long-vol: peak within ±50 % of spot)
    max_loss: float          # sizing loss: contractual cap, else theoretical bound, else inf
    be_lower: Optional[float]
    be_upper: Optional[float]
    # net greeks (per lot)
    net_delta: float = 0.0
    net_gamma: float = 0.0
    net_vega: float = 0.0
    net_theta: float = 0.0
    # classification
    direction: str = "neutral"    # neutral | bullish | bearish
    premium_type: str = "credit"  # credit | debit
    # per-leg prices (for display / cost model)
    leg_prices: list[float] = field(default_factory=list)
    # numeric payoff classification (None only for hand-built candidates;
    # use `risk_profile_of()` to obtain one lazily)
    risk_profile: Optional[RiskProfile] = None


def risk_profile_of(cand: "StrategyCandidate", spot: Optional[float] = None) -> RiskProfile:
    """Return the candidate's payoff classification, computing it if absent."""
    if cand.risk_profile is None:
        cand.risk_profile = classify_structure(
            cand.legs, cand.net_credit,
            spot=spot or (sum(l.strike for l in cand.legs) / len(cand.legs) if cand.legs else None),
        )
    return cand.risk_profile


# ── helpers ────────────────────────────────────────────────────────────────────

def _snap(strikes: list[float], target: float) -> float:
    """Nearest listed strike to target — the contracts.py selector, kept
    under its old name for the builders below."""
    return nearest_listed_strike(strikes, target)


def _get_fill(row, action: str) -> Optional[float]:
    """Conservative fill: sell at bid, buy at ask; fall back to mid/ltp."""
    if action == "sell":
        p = row.bid
        if p is None:
            p = row.mid
        if p is None:
            p = row.ltp
    else:
        p = row.ask
        if p is None:
            p = row.mid
        if p is None:
            p = row.ltp
    return float(p) if p is not None else None


def _terminal_pnl(spot_T: float, legs: list[Leg], net_credit: float) -> float:
    """Iron-fly / spread payoff at expiry."""
    pnl = net_credit
    for leg in legs:
        if leg.opt_type == "CE":
            intrinsic = max(spot_T - leg.strike, 0.0)
        else:
            intrinsic = max(leg.strike - spot_T, 0.0)
        sign = -1.0 if leg.action == "sell" else 1.0
        pnl += sign * intrinsic * leg.qty
    return pnl


def _evaluate(
    legs: list[Leg],
    rows: list,
    snap,
    name: str,
) -> Optional[StrategyCandidate]:
    """
    Price each leg from chain rows, compute payoff envelope,
    breakevens, net greeks, and return a StrategyCandidate.
    """
    row_map = {(r.strike, r.opt_type): r for r in rows}

    net_credit = 0.0
    leg_prices: list[float] = []

    for leg in legs:
        row = row_map.get((leg.strike, leg.opt_type))
        if row is None:
            log.debug("%s: missing row for %s %s", name, leg.strike, leg.opt_type)
            return None
        price = _get_fill(row, leg.action)
        if price is None or price <= 0:
            log.debug("%s: no price for %s %s %s", name, leg.action, leg.strike, leg.opt_type)
            return None

        leg_prices.append(price)
        sign = 1.0 if leg.action == "sell" else -1.0
        net_credit += sign * price * leg.qty

    # Net greeks from the stored chain-row greeks (per unit, qty-weighted;
    # buy = +1, sell = −1 applied once, in quant/pricing.aggregate_greeks).
    agg = aggregate_greeks(legs, row_map, scale=1.0, use_qty=True)
    net_delta, net_gamma = agg["delta"], agg["gamma"]
    net_vega, net_theta  = agg["vega"],  agg["theta"]
    leg_gammas: list[Optional[float]] = agg["leg_gammas"]
    leg_vegas:  list[Optional[float]] = agg["leg_vegas"]

    # Reference spot for the payoff classification: the snapshot's spot, else
    # its forward, else the centre of the structure — never a literal.
    spot_ref = snap.spot or getattr(snap, "forward", None)
    spot = float(spot_ref) if spot_ref else float(sum(l.strike for l in legs) / len(legs))

    # Numeric payoff classification: max loss, breakevens, defined-risk flag.
    rp = classify_structure(
        legs, net_credit, spot=spot,
        leg_gammas=leg_gammas, leg_vegas=leg_vegas,
    )
    max_loss = sizing_max_loss(rp)

    if rp.max_profit is not None:
        max_profit = float(rp.max_profit)
    else:
        # Unbounded upside (long straddle / strangle): report the peak within
        # ±50 % of spot, as before, so the reward/risk score has a number.
        scan_base = np.linspace(spot * 0.50, spot * 1.50, 500)
        key_spots = np.array(sorted({l.strike for l in legs}), dtype=float)
        scan = np.unique(np.concatenate([scan_base, key_spots]))
        max_profit = float(max(_terminal_pnl(s, legs, net_credit) for s in scan))

    # Nearest breakeven on each side of spot
    below = [b for b in rp.breakevens if b <= spot]
    above = [b for b in rp.breakevens if b > spot]
    be_lower = max(below) if below else None
    be_upper = min(above) if above else None

    # Direction from net delta
    if net_delta > 0.05:
        direction = "bullish"
    elif net_delta < -0.05:
        direction = "bearish"
    else:
        direction = "neutral"

    premium_type = "credit" if net_credit > 0 else "debit"

    return StrategyCandidate(
        name=name,
        legs=legs,
        net_credit=net_credit,
        max_profit=max_profit,
        max_loss=max_loss,
        be_lower=be_lower,
        be_upper=be_upper,
        net_delta=net_delta,
        net_gamma=net_gamma,
        net_vega=net_vega,
        net_theta=net_theta,
        direction=direction,
        premium_type=premium_type,
        leg_prices=leg_prices,
        risk_profile=rp,
    )


def _strikes_for(rows: list, opt_type: str) -> list[float]:
    return sorted({r.strike for r in rows if r.opt_type == opt_type})


# ── 14 strategy builders ───────────────────────────────────────────────────────

def build_iron_fly(snap, rows: list, _cfg=None, *, wing_frac: float = 0.06) -> Optional[StrategyCandidate]:
    F = float(snap.forward or snap.spot)
    ce = _strikes_for(rows, "CE")
    pe = _strikes_for(rows, "PE")
    if len(ce) < 2 or len(pe) < 2:
        return None

    atm   = _snap(ce, F)
    wu    = _snap(ce, F * (1.0 + wing_frac))
    wd    = _snap(pe, F * (1.0 - wing_frac))
    if wu == atm or wd == atm:
        return None

    legs = [
        Leg(atm, "CE", "sell"),
        Leg(atm, "PE", "sell"),
        Leg(wu,  "CE", "buy"),
        Leg(wd,  "PE", "buy"),
    ]
    return _evaluate(legs, rows, snap, f"iron_fly_{int(wing_frac * 100)}pct")


def build_iron_fly_narrow(snap, rows: list, cfg=None) -> Optional[StrategyCandidate]:
    return build_iron_fly(snap, rows, cfg, wing_frac=0.03)


def build_iron_fly_wide(snap, rows: list, cfg=None) -> Optional[StrategyCandidate]:
    return build_iron_fly(snap, rows, cfg, wing_frac=0.09)


def build_iron_condor(
    snap, rows: list, _cfg=None,
    *, strangle_frac: float = 0.02, wing_frac: float = 0.05,
) -> Optional[StrategyCandidate]:
    F = float(snap.forward or snap.spot)
    ce = _strikes_for(rows, "CE")
    pe = _strikes_for(rows, "PE")
    if len(ce) < 2 or len(pe) < 2:
        return None

    sc = _snap(ce, F * (1.0 + strangle_frac))   # short call
    lc = _snap(ce, F * (1.0 + wing_frac))        # long call (wing)
    sp = _snap(pe, F * (1.0 - strangle_frac))    # short put
    lp = _snap(pe, F * (1.0 - wing_frac))        # long put (wing)

    if sc == lc or sp == lp or sc == F or sp == F:
        return None

    legs = [
        Leg(sc, "CE", "sell"),
        Leg(lc, "CE", "buy"),
        Leg(sp, "PE", "sell"),
        Leg(lp, "PE", "buy"),
    ]
    return _evaluate(legs, rows, snap, "iron_condor")


def build_iron_condor_tight(snap, rows: list, cfg=None) -> Optional[StrategyCandidate]:
    cand = build_iron_condor(snap, rows, cfg, strangle_frac=0.01, wing_frac=0.04)
    if cand:
        cand.name = "iron_condor_tight"
    return cand


def build_bull_put_spread(
    snap, rows: list, _cfg=None,
    *, short_frac: float = 0.01, long_frac: float = 0.03,
) -> Optional[StrategyCandidate]:
    F = float(snap.forward or snap.spot)
    pe = _strikes_for(rows, "PE")
    if len(pe) < 2:
        return None

    sp = _snap(pe, F * (1.0 - short_frac))   # short put (near ATM)
    lp = _snap(pe, F * (1.0 - long_frac))    # long put (OTM protection)
    if sp == lp:
        return None

    legs = [Leg(sp, "PE", "sell"), Leg(lp, "PE", "buy")]
    return _evaluate(legs, rows, snap, "bull_put_spread")


def build_bull_put_spread_wide(snap, rows: list, cfg=None) -> Optional[StrategyCandidate]:
    cand = build_bull_put_spread(snap, rows, cfg, short_frac=0.02, long_frac=0.05)
    if cand:
        cand.name = "bull_put_spread_wide"
    return cand


def build_bear_call_spread(
    snap, rows: list, _cfg=None,
    *, short_frac: float = 0.01, long_frac: float = 0.03,
) -> Optional[StrategyCandidate]:
    F = float(snap.forward or snap.spot)
    ce = _strikes_for(rows, "CE")
    if len(ce) < 2:
        return None

    sc = _snap(ce, F * (1.0 + short_frac))   # short call
    lc = _snap(ce, F * (1.0 + long_frac))    # long call protection
    if sc == lc:
        return None

    legs = [Leg(sc, "CE", "sell"), Leg(lc, "CE", "buy")]
    return _evaluate(legs, rows, snap, "bear_call_spread")


def build_bear_call_spread_wide(snap, rows: list, cfg=None) -> Optional[StrategyCandidate]:
    cand = build_bear_call_spread(snap, rows, cfg, short_frac=0.02, long_frac=0.05)
    if cand:
        cand.name = "bear_call_spread_wide"
    return cand


def build_long_straddle(snap, rows: list, _cfg=None) -> Optional[StrategyCandidate]:
    F = float(snap.forward or snap.spot)
    ce = _strikes_for(rows, "CE")
    pe = _strikes_for(rows, "PE")
    if not ce or not pe:
        return None

    atm_c = _snap(ce, F)
    atm_p = _snap(pe, F)
    legs = [Leg(atm_c, "CE", "buy"), Leg(atm_p, "PE", "buy")]
    return _evaluate(legs, rows, snap, "long_straddle")


def build_long_strangle(
    snap, rows: list, _cfg=None,
    *, otm_frac: float = 0.03,
) -> Optional[StrategyCandidate]:
    F = float(snap.forward or snap.spot)
    ce = _strikes_for(rows, "CE")
    pe = _strikes_for(rows, "PE")
    if not ce or not pe:
        return None

    lc = _snap(ce, F * (1.0 + otm_frac))
    lp = _snap(pe, F * (1.0 - otm_frac))
    legs = [Leg(lc, "CE", "buy"), Leg(lp, "PE", "buy")]
    return _evaluate(legs, rows, snap, "long_strangle")


def build_bull_call_spread(
    snap, rows: list, _cfg=None,
    *, long_frac: float = 0.01, short_frac: float = 0.03,
) -> Optional[StrategyCandidate]:
    F = float(snap.forward or snap.spot)
    ce = _strikes_for(rows, "CE")
    if len(ce) < 2:
        return None

    lc = _snap(ce, F * (1.0 + long_frac))
    sc = _snap(ce, F * (1.0 + short_frac))
    if lc == sc:
        return None

    legs = [Leg(lc, "CE", "buy"), Leg(sc, "CE", "sell")]
    return _evaluate(legs, rows, snap, "bull_call_spread")


def build_bear_put_spread(
    snap, rows: list, _cfg=None,
    *, long_frac: float = 0.01, short_frac: float = 0.03,
) -> Optional[StrategyCandidate]:
    F = float(snap.forward or snap.spot)
    pe = _strikes_for(rows, "PE")
    if len(pe) < 2:
        return None

    lp = _snap(pe, F * (1.0 - long_frac))
    sp = _snap(pe, F * (1.0 - short_frac))
    if lp == sp:
        return None

    legs = [Leg(lp, "PE", "buy"), Leg(sp, "PE", "sell")]
    return _evaluate(legs, rows, snap, "bear_put_spread")


def build_jade_lizard(
    snap, rows: list, _cfg=None,
    *, put_frac: float = 0.03, call_short_frac: float = 0.03, call_long_frac: float = 0.06,
) -> Optional[StrategyCandidate]:
    """
    Sell OTM put + sell OTM call + buy further OTM call.
    Net credit; upside risk = 0 if credit ≥ call-spread width.
    Downside risk = put_strike - (credit - call_spread_cost) [if credit < call width].
    """
    F = float(snap.forward or snap.spot)
    ce = _strikes_for(rows, "CE")
    pe = _strikes_for(rows, "PE")
    if len(ce) < 2 or not pe:
        return None

    sp  = _snap(pe, F * (1.0 - put_frac))
    sc  = _snap(ce, F * (1.0 + call_short_frac))
    lc  = _snap(ce, F * (1.0 + call_long_frac))
    if sc == lc:
        return None

    legs = [
        Leg(sp, "PE", "sell"),
        Leg(sc, "CE", "sell"),
        Leg(lc, "CE", "buy"),
    ]
    return _evaluate(legs, rows, snap, "jade_lizard")


# ── registry ───────────────────────────────────────────────────────────────────

ALL_BUILDERS = [
    build_iron_fly,
    build_iron_fly_narrow,
    build_iron_fly_wide,
    build_iron_condor,
    build_iron_condor_tight,
    build_bull_put_spread,
    build_bull_put_spread_wide,
    build_bear_call_spread,
    build_bear_call_spread_wide,
    build_long_straddle,
    build_long_strangle,
    build_bull_call_spread,
    build_bear_put_spread,
    build_jade_lizard,
]
