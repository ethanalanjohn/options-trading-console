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
    """Return how many minutes ago a snapshot was taken."""
    try:
        ts = dt.datetime.fromisoformat(str(ts_ist_str))
        if ts.tzinfo is None:
            ts = IST.localize(ts)
        now = dt.datetime.now(IST)
        return max(0.0, (now - ts).total_seconds() / 60.0)
    except Exception:
        return float("inf")


@router.get("/recommend")
def get_recommendation(
    symbol: str = Query("NIFTY"),
    db: Session = Depends(get_db),
):
    """
    Return the top-ranked strategy recommendation and the full scored ranking.

    The response always includes a disclaimer.  Credits are estimates only.
    This endpoint never places orders.
    """
    snap = (
        db.query(SnapModel)
        .filter(SnapModel.symbol == symbol, SnapModel.status == "ok")
        .order_by(SnapModel.ts_ist.desc())
        .first()
    )
    if snap is None:
        return {
            "status":  "no_data",
            "message": "No successful chain snapshot found. "
                       "Run a manual refresh or wait for the scheduler.",
        }

    rows = (
        db.query(ChainRow)
        .filter(ChainRow.snapshot_id == snap.id)
        .all()
    )
    features = (
        db.query(FeatureSnapshot)
        .join(SnapModel, FeatureSnapshot.snapshot_id == SnapModel.id)
        .filter(SnapModel.symbol == symbol)
        .order_by(SnapModel.ts_ist.desc())
        .first()
    )
    ks = db.query(KillswitchState).first()
    killswitch_active = bool(ks and ks.active)

    cfg       = get_settings()
    data_age  = _data_age_minutes(snap.ts_ist)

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
        "data_age_min":      round(data_age, 1),
        "spot":              rec.spot,
        "vrp":               rec.vrp,
        "regime":            rec.regime,
        "regime_confidence": rec.regime_confidence,
        "top":               rec.top,
        "ranked":            rec.ranked,
    }
