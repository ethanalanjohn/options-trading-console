"""
api/routes/health.py — GET /health

Returns:
  - active feed source and status
  - last snapshot timestamp and age in seconds
  - whether data is stale: the last *successful* snapshot is more than
    killswitch.data_staleness_min minutes of market time behind
  - whether daily price history (realized vol input) is up to date
  - killswitch state
  - whether recommendations are currently blocked
"""
from __future__ import annotations
import datetime as dt
import logging

import pytz
from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from backend.db.session import get_db
from backend.db.models import ChainSnapshot, KillswitchState
from backend.feed import get_active_source
from backend.settings import get_settings

router = APIRouter()
log = logging.getLogger(__name__)

IST = pytz.timezone("Asia/Kolkata")


@router.get("/spot/live")
def spot_live():
    """
    Fetch current Nifty spot and India VIX directly from the active feed,
    bypassing the DB cache and the trading-day guard.  Returns stale DB
    value as fallback when the feed call fails.
    """
    from backend.feed import get_active_feed
    from backend.db.session import get_session

    from backend.feed.calendar import (
        is_nse_open_now, is_trading_day, SESSION_CLOSE, CLOSING_PRINT_GRACE as _CLOSE_GRACE,
    )

    now = dt.datetime.now(IST)
    ts = now.isoformat(timespec="seconds")
    feed = get_active_feed()

    # Once the session (plus the closing print) is over, the index cannot
    # move: answer from the closing snapshot instead of polling the exchange
    # every 30 seconds all night.
    in_session = is_nse_open_now(now) or (
        is_trading_day(now.date()) and SESSION_CLOSE < now.time() <= _CLOSE_GRACE
    )
    if not in_session:
        with get_session() as db:
            from backend.db.models import ChainSnapshot as Snap
            row = (
                db.query(Snap)
                .filter(Snap.status == "ok", Snap.spot.isnot(None))
                .order_by(Snap.ts_ist.desc(), Snap.id.desc())
                .first()
            )
            if row:
                return {"spot": row.spot, "india_vix": row.india_vix,
                        "source": "close", "ts_ist": row.ts_ist}

    if feed is not None:
        try:
            spot = feed.spot("NIFTY")
            vix  = feed.india_vix()
            return {"spot": spot, "india_vix": vix, "source": "live", "ts_ist": ts}
        except Exception as exc:
            log.warning("spot_live: feed.spot() failed: %s", exc)

    # Fallback: most recent ok snapshot from DB
    with get_session() as db:
        from backend.db.models import ChainSnapshot as Snap
        row = (
            db.query(Snap)
            .filter(Snap.status == "ok", Snap.spot.isnot(None))
            .order_by(Snap.id.desc())
            .first()
        )
        if row:
            return {
                "spot":       row.spot,
                "india_vix":  row.india_vix,
                "source":     "db_cache",
                "ts_ist":     row.ts_ist,
            }

    return {"spot": None, "india_vix": None, "source": "unavailable", "ts_ist": ts}


@router.get("/health")
def health(db: Session = Depends(get_db)):
    from backend.api.common import data_status, now_ist

    settings = get_settings()
    staleness_limit_min = settings.killswitch.data_staleness_min
    now = now_ist()
    ds = data_status(db, settings.symbols.symbol, staleness_limit_min, now)

    # --- last snapshot of any status (shows a feed that is currently failing) ---
    last_snap = db.query(ChainSnapshot).order_by(ChainSnapshot.id.desc()).first()
    last_snap_age_s: float | None = None
    if last_snap:
        try:
            snap_dt = dt.datetime.fromisoformat(last_snap.ts_ist)
            if snap_dt.tzinfo is None:
                snap_dt = IST.localize(snap_dt)
            last_snap_age_s = (now - snap_dt).total_seconds()
        except Exception:
            last_snap_age_s = None

    # Staleness is judged on the last *successful* snapshot, in market time:
    # a failed fetch is not data, and a closed market is not a stale one.
    data_stale = ds["chain_stale"]
    last_ok_snap = ds["last_ok_snapshot"]

    # --- killswitch ---
    ks = db.query(KillswitchState).order_by(KillswitchState.id.desc()).first()
    killswitch_active = bool(ks and ks.active)
    killswitch_reason = (ks.reason if ks and ks.active else None)

    recs_blocked = ds["blocked"] or killswitch_active

    return {
        "status": "ok",
        "feed": {
            "active_source": get_active_source(),
            "market_open": ds["market_open"],
            "last_market_moment_ist": ds["last_market_moment_ist"],
            "last_snapshot_ts_ist": last_snap.ts_ist if last_snap else None,
            "last_snapshot_age_seconds": last_snap_age_s,
            "last_snapshot_status": last_snap.status if last_snap else None,
            "last_snapshot_source": last_snap.source if last_snap else None,
            "last_ok_market_age_seconds": ds["chain_market_age_s"],
            "data_stale": data_stale,
            "staleness_limit_minutes": staleness_limit_min,
        },
        "price_history": {
            "last_date": ds["ohlc_last_date"],
            "expected_date": ds["ohlc_expected_date"],
            "sessions_behind": ds["ohlc_sessions_behind"],
            "stale": ds["ohlc_stale"],
        },
        "last_ok_spot":     last_ok_snap.spot      if last_ok_snap else None,
        "last_ok_vix":      last_ok_snap.india_vix if last_ok_snap else None,
        "last_ok_ts_ist":   last_ok_snap.ts_ist    if last_ok_snap else None,
        "killswitch": {
            "active": killswitch_active,
            "reason": killswitch_reason,
        },
        "recommendations_blocked": recs_blocked,
        "recommendations_blocked_reason": (
            "killswitch active" if killswitch_active else ds["blocked_reason"]
        ),
        "paper_mode": settings.ui.paper_mode,
        "server_time_ist": now.isoformat(timespec="seconds"),
    }
