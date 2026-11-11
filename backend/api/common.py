"""
api/common.py — shared answers to "which snapshot?" and "can we trust it?".

Every endpoint that shows market state goes through these helpers so the
dashboard, the regime view, the strategy score and the recommendation all
describe the same snapshot and apply the same freshness rules.
"""
from __future__ import annotations
import datetime as dt
from typing import Optional

import pytz
from sqlalchemy.orm import Session

from backend.db.models import (
    ChainSnapshot as SnapModel,
    DailyOHLC,
    FeatureSnapshot,
)
from backend.feed.calendar import (
    is_nse_open_now,
    last_completed_session_date,
    last_market_moment,
    market_age_seconds,
    trading_days_between,
)

IST = pytz.timezone("Asia/Kolkata")

# Snapshots written within this long of the newest one count as the same tick.
_TICK_WINDOW = dt.timedelta(minutes=20)
# Realized vol / ADX / trend are refused once daily bars lag by more than this.
OHLC_MAX_SESSIONS_BEHIND = 3


def now_ist() -> dt.datetime:
    return dt.datetime.now(IST)


def primary_snapshot(db: Session, symbol: str, expiry: Optional[str] = None) -> Optional[SnapModel]:
    """The snapshot every "latest" view should describe.

    With `expiry`: the newest ok snapshot of that contract.
    Without: the newest ok snapshot of the *nearest unexpired* contract among
    those captured in the latest tick.  (The scheduler writes several
    expiries per tick; picking "whichever row came last" made the default
    view flip between contracts.)
    """
    base = db.query(SnapModel).filter(SnapModel.symbol == symbol, SnapModel.status == "ok")
    order = (SnapModel.ts_ist.desc(), SnapModel.id.desc())
    if expiry:
        return base.filter(SnapModel.expiry == expiry).order_by(*order).first()

    latest = base.order_by(*order).first()
    if latest is None:
        return None
    try:
        window_start = (dt.datetime.fromisoformat(latest.ts_ist) - _TICK_WINDOW).isoformat(timespec="seconds")
    except (TypeError, ValueError):
        return latest
    data_day = str(latest.ts_ist)[:10]
    recent = (
        base.filter(SnapModel.ts_ist >= window_start, SnapModel.expiry >= data_day)
        .order_by(SnapModel.expiry.asc(), *order)
        .first()
    )
    return recent or latest


def features_for(db: Session, snap: Optional[SnapModel]) -> Optional[FeatureSnapshot]:
    """Features computed from `snap`; failing that, the newest features of the
    same contract.  Never features from a different expiry."""
    if snap is None:
        return None
    row = db.query(FeatureSnapshot).filter(FeatureSnapshot.snapshot_id == snap.id).first()
    if row is not None:
        return row
    return (
        db.query(FeatureSnapshot)
        .join(SnapModel, FeatureSnapshot.snapshot_id == SnapModel.id)
        .filter(SnapModel.symbol == snap.symbol, SnapModel.expiry == snap.expiry,
                SnapModel.status == "ok")
        .order_by(SnapModel.ts_ist.desc(), SnapModel.id.desc())
        .first()
    )


def snapshot_market_age_s(ts_ist: Optional[str], now: Optional[dt.datetime] = None) -> Optional[float]:
    """Market-time age of a snapshot in seconds, or None if unparseable."""
    try:
        return market_age_seconds(str(ts_ist), now or now_ist())
    except (TypeError, ValueError):
        return None


# How every chain-priced ticket is filled (quant/strategies._get_fill).
CHAIN_FILL_PRICE_SOURCE = "chain fills: sell at bid, buy at ask"


def ticket_pricing_block(snap) -> dict:
    """The `pricing` block for a ticket priced off `snap`'s chain rows."""
    from backend.quant.pricing import snapshot_pricing_meta
    return snapshot_pricing_meta(snap) | {"price_source": CHAIN_FILL_PRICE_SOURCE}


def ticket_lot_size(snap, cfg=None) -> Optional[int]:
    """Lot size the ticket's ₹ figures multiply by: the contract spec in
    force on the chain's data date (quant/contracts), or None when the spec
    is missing — the API then shows points only rather than a guess."""
    from backend.quant import contracts
    try:
        return int(contracts.lot_size_for(getattr(snap, "symbol", None),
                                          getattr(snap, "ts_ist", None), cfg))
    except contracts.ContractSpecError:
        return None


# Fraction of the strike span added on each side of the payoff diagram so the
# flat wings beyond the long strikes are visible.  A drawing choice, not a
# market or contract fact.
PAYOFF_PAD_FRAC = 0.25


def ticket_payoff(cand, rp, lot_size: Optional[int]) -> dict:
    """Expiry P&L of one lot of `cand`, evaluated by quant/risk_profile.

    The payoff of vanilla legs is piecewise linear with kinks only at the
    strikes, so the points at {range ends, strikes, breakevens} describe it
    exactly: a page joins them with straight lines and draws nothing else.
    `pnl_pts` is per lot in index points; `pnl_inr` is × lot_size (None
    when the contract spec is unknown).
    """
    from backend.quant.risk_profile import normalise_legs, terminal_payoff
    legs = normalise_legs(cand.legs)
    strikes = sorted({l.strike for l in legs})
    if not strikes:
        return {"lot_size": lot_size, "points": [], "range": None}
    k_min, k_max = strikes[0], strikes[-1]
    span = k_max - k_min
    pad = PAYOFF_PAD_FRAC * span if span > 0 else 0.02 * k_max
    lo, hi = k_min - pad, k_max + pad
    xs = sorted({lo, hi, *strikes, *(b for b in rp.breakevens if lo < b < hi)})
    raw = [(float(x), float(terminal_payoff(x, legs, cand.net_credit))) for x in xs]
    points = [
        {
            "spot":    round(x, 2),
            "pnl_pts": round(pnl, 2),
            "pnl_inr": round(pnl * lot_size, 2) if lot_size else None,
        }
        for x, pnl in raw
    ]
    max_profit_pts = max(pnl for _, pnl in raw)
    max_loss_pts = -min(pnl for _, pnl in raw)
    return {
        "basis": "expiry P&L of ONE lot at settlement spot: pnl_pts in index points, "
                 "pnl_inr = pnl_pts × lot_size; piecewise linear, exact at every point "
                 "(quant/risk_profile.terminal_payoff)",
        "lot_size": lot_size,
        "range": [round(lo, 2), round(hi, 2)],
        "strikes": strikes,
        "breakevens": [round(float(b), 2) for b in rp.breakevens],
        "max_profit_pts": round(max_profit_pts, 2),
        "max_loss_pts": round(max_loss_pts, 2),
        "max_profit_inr": round(max_profit_pts * lot_size, 2) if lot_size else None,
        "max_loss_inr": round(max_loss_pts * lot_size, 2) if lot_size else None,
        "points": points,
    }


def ticket_payload(cand, snap, pricing_block: Optional[dict] = None,
                   lot_size: Optional[int] = None) -> Optional[dict]:
    """Serialise one chain-priced StrategyCandidate the way the API shows it.

    THE ticket builder: /api/strategy/score (fly_ticket / condor_ticket) and
    the cross-expiry comparison (/api/expiries/compare) both go through it,
    so the same structure on the same snapshot always prints the same
    numbers.  Legs carry their chain fills; the greeks are the chain rows'
    Black-76 greeks (per unit × qty) under the pipeline conventions.

    `lot_size` (contract spec on the chain's data date) scales the ₹ figures
    and the payoff block; resolved from the spec when not given.
    """
    if cand is None:
        return None
    from backend.quant.strategies import risk_profile_of
    rp = risk_profile_of(cand, spot=float(snap.spot or 0) or None)
    if lot_size is None:
        lot_size = ticket_lot_size(snap)
    max_loss = round(cand.max_loss, 2) if cand.max_loss < float("inf") else None
    return {
        "name":       cand.name,
        "legs": [
            {
                "strike":   leg.strike,
                "opt_type": leg.opt_type,
                "action":   leg.action,
                "qty":      leg.qty,
                "price":    round(price, 2),
            }
            for leg, price in zip(cand.legs, cand.leg_prices)
        ],
        "net_credit": round(cand.net_credit, 2),
        "max_profit": round(cand.max_profit, 2),
        "max_loss":   max_loss,
        "be_lower":   round(cand.be_lower, 2) if cand.be_lower is not None else None,
        "be_upper":   round(cand.be_upper, 2) if cand.be_upper is not None else None,
        "net_delta":  round(cand.net_delta, 4),
        "net_gamma":  round(cand.net_gamma, 6),
        "net_vega":   round(cand.net_vega, 4),
        "net_theta":  round(cand.net_theta, 4),
        "risk_profile": rp.to_dict(),
        # ₹ per lot (× lot size of the contract spec on the data date)
        "lot_size":   lot_size,
        "net_credit_inr_per_lot": round(cand.net_credit * lot_size, 2) if lot_size else None,
        "max_loss_inr_per_lot":   round(max_loss * lot_size, 2) if (lot_size and max_loss is not None) else None,
        "payoff":     ticket_payoff(cand, rp, lot_size),
        "pricing":    pricing_block if pricing_block is not None else ticket_pricing_block(snap),
    }


def data_status(db: Session, symbol: str, staleness_limit_min: float,
                now: Optional[dt.datetime] = None,
                snap: Optional[SnapModel] = None) -> dict:
    """Freshness of the two inputs every number depends on: chains and daily bars.

    `snap` is the chain the caller is actually describing (the primary
    snapshot of the requested expiry).  When given, chain freshness is
    measured from *that* row.  Without it the newest ok snapshot of any
    contract is used, which is right for the feed-level health view but
    wrong for a per-expiry view: a days-old chain for a far expiry must
    not inherit the weekly's freshness and be passed to the trade layer
    as live.
    """
    now = now or now_ist()

    last_ok = snap
    if last_ok is None:
        last_ok = (
            db.query(SnapModel)
            .filter(SnapModel.symbol == symbol, SnapModel.status == "ok")
            .order_by(SnapModel.ts_ist.desc(), SnapModel.id.desc())
            .first()
        )
    chain_age = snapshot_market_age_s(last_ok.ts_ist, now) if last_ok else None
    chain_stale = chain_age is None or chain_age > staleness_limit_min * 60

    last_bar = (
        db.query(DailyOHLC.date).filter(DailyOHLC.symbol == symbol)
        .order_by(DailyOHLC.date.desc()).first()
    )
    last_bar_date = last_bar[0] if last_bar else None
    expected = last_completed_session_date(now)
    behind: Optional[int] = None
    if last_bar_date:
        try:
            have = dt.date.fromisoformat(last_bar_date)
            behind = trading_days_between(have + dt.timedelta(days=1), expected + dt.timedelta(days=1))
        except ValueError:
            behind = None
    ohlc_blocking = behind is None or behind > OHLC_MAX_SESSIONS_BEHIND

    reason = None
    if chain_stale:
        if last_ok is None:
            reason = "no chain data"
        elif chain_age is None:
            reason = "data stale"
        else:
            reason = (f"data stale ({last_ok.expiry} chain from {last_ok.ts_ist} "
                      f"is {chain_age / 60:.0f} min of market time old)")
    elif ohlc_blocking:
        reason = (
            "no daily price history" if behind is None
            else f"daily price history is {behind} sessions behind (last bar {last_bar_date})"
        )

    return {
        "market_open": is_nse_open_now(now),
        "last_market_moment_ist": last_market_moment(now).isoformat(timespec="seconds"),
        "last_ok_snapshot": last_ok,
        "chain_market_age_s": chain_age,
        "chain_stale": chain_stale,
        "ohlc_last_date": last_bar_date,
        "ohlc_expected_date": expected.isoformat(),
        "ohlc_sessions_behind": behind,
        "ohlc_stale": behind is None or behind > 0,
        "ohlc_blocking": ohlc_blocking,
        "blocked": chain_stale or ohlc_blocking,
        "blocked_reason": reason,
    }
