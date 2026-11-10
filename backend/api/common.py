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
