"""
api/routes/recommend.py — strategy recommendation endpoint.

GET /api/recommend?symbol=NIFTY
    Returns the top-ranked strategy + all scored candidates.
    Checks killswitch and data staleness before emitting anything.
"""
from __future__ import annotations
import datetime as dt
import logging

import pytz
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from backend.db.session import get_db
from backend.db.models import (
    ChainSnapshot as SnapModel,
    ChainRow,
    KillswitchState,
    FeatureSnapshot,
)
from backend.settings import get_settings
from backend.quant.recommender import build_recommendation

router = APIRouter()
log = logging.getLogger(__name__)
IST = pytz.timezone("Asia/Kolkata")


def _data_age_minutes(ts_ist_str: str) -> float:
    """Minutes of market time a snapshot is behind (inf if unparseable)."""
    from backend.api.common import snapshot_market_age_s
    age = snapshot_market_age_s(ts_ist_str)
    return float("inf") if age is None else age / 60.0


@router.get("/recommend")
def get_recommendation(
    symbol: str = Query("NIFTY"),
    expiry: str | None = Query(None, description="ISO date; default = nearest tracked expiry"),
    db: Session = Depends(get_db),
):
    """
    Return the top-ranked strategy recommendation and the full scored ranking.

    The response always includes a disclaimer.  Credits are estimates only.
    This endpoint never places orders.
    """
    from backend.api.common import primary_snapshot, features_for, data_status

    snap = primary_snapshot(db, symbol, expiry)
    if snap is None:
        return {
            "status":  "no_data",
            "message": "No successful chain snapshot found. "
                       "Run a manual refresh or wait for the scheduler.",
        }

    cfg = get_settings()
    data_age = _data_age_minutes(snap.ts_ist)

    # Realized vol, trend and ADX all come from daily bars; refuse to rank
    # short-vol trades on a VRP computed from out-of-date history.
    ds = data_status(db, symbol, cfg.killswitch.data_staleness_min)
    if ds["ohlc_blocking"]:
        return {
            "status":       "stale_inputs",
            "message":      f"No recommendation: {ds['blocked_reason']}. "
                            "Run Seed Data / wait for the end-of-day job.",
            "snapshot_id":  snap.id,
            "snap_ts":      snap.ts_ist,
            "expiry":       snap.expiry,
            "data_age_min": round(data_age, 1),
            "top":          None,
            "ranked":       [],
        }

    rows = (
        db.query(ChainRow)
        .filter(ChainRow.snapshot_id == snap.id)
        .all()
    )
    features = features_for(db, snap)
    ks = db.query(KillswitchState).order_by(KillswitchState.id.desc()).first()
    killswitch_active = bool(ks and ks.active)

    rec = build_recommendation(
        snap, rows, features, cfg,
        killswitch_active=killswitch_active,
        data_age_minutes=data_age,
    )

    return {
        "status":            rec.status,
        "message":           rec.message,
        "disclaimer":        rec.disclaimer,
        "snapshot_id":       rec.snapshot_id,
        "snap_ts":           rec.snap_ts,
        "expiry":            snap.expiry,
        "data_age_min":      round(data_age, 1),
        "spot":              rec.spot,
        "vrp":               rec.vrp,
        "regime":            rec.regime,
        "regime_confidence": rec.regime_confidence,
        "top":               rec.top,
        "ranked":            rec.ranked,
    }
