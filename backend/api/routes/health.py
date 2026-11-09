"""
api/routes/health.py — GET /health

Returns:
  - active feed source and status
  - last snapshot timestamp and age in seconds
  - whether data is stale (> killswitch.data_staleness_min minutes old)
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

    ts = dt.datetime.now(IST).isoformat(timespec="seconds")
    feed = get_active_feed()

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
    settings = get_settings()
    staleness_limit_min = settings.killswitch.data_staleness_min

    # --- last snapshot ---
    last_snap = (
        db.query(ChainSnapshot)
        .order_by(ChainSnapshot.id.desc())
        .first()
    )

    last_snap_ts: str | None = None
    last_snap_age_s: float | None = None
    last_snap_status: str | None = None
    last_snap_source: str | None = None
    data_stale = True

    if last_snap:
        last_snap_ts = last_snap.ts_ist
        last_snap_status = last_snap.status
        last_snap_source = last_snap.source
        try:
            snap_dt = dt.datetime.fromisoformat(last_snap_ts)
            if snap_dt.tzinfo is None:
                snap_dt = IST.localize(snap_dt)
            now_ist = dt.datetime.now(IST)
            last_snap_age_s = (now_ist - snap_dt).total_seconds()
            data_stale = last_snap_age_s > staleness_limit_min * 60
        except Exception:
            data_stale = True

    # --- killswitch ---
    ks = db.query(KillswitchState).order_by(KillswitchState.id.desc()).first()
    killswitch_active = bool(ks and ks.active)
    killswitch_reason = (ks.reason if ks and ks.active else None)

    # --- recommendation block ---
    recs_blocked = data_stale or killswitch_active

    # --- last ok snapshot for a meaningful spot reading ---
    last_ok_snap = (
        db.query(ChainSnapshot)
        .filter(ChainSnapshot.status == "ok")
        .order_by(ChainSnapshot.id.desc())
        .first()
    )

    return {
        "status": "ok",
        "feed": {
            "active_source": get_active_source(),
            "last_snapshot_ts_ist": last_snap_ts,
            "last_snapshot_age_seconds": last_snap_age_s,
            "last_snapshot_status": last_snap_status,
            "last_snapshot_source": last_snap_source,
            "data_stale": data_stale,
            "staleness_limit_minutes": staleness_limit_min,
        },
        "last_ok_spot":     last_ok_snap.spot     if last_ok_snap else None,
        "last_ok_vix":      last_ok_snap.india_vix if last_ok_snap else None,
        "last_ok_ts_ist":   last_ok_snap.ts_ist    if last_ok_snap else None,
        "killswitch": {
            "active": killswitch_active,
            "reason": killswitch_reason,
        },
        "recommendations_blocked": recs_blocked,
        "recommendations_blocked_reason": (
            "killswitch active" if killswitch_active
            else "data stale" if data_stale
            else None
        ),
        "paper_mode": settings.ui.paper_mode,
        "server_time_ist": dt.datetime.now(IST).isoformat(timespec="seconds"),
    }
