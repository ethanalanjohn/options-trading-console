"""
api/routes/chain.py — chain endpoints for Milestone 1.

GET /chain?symbol=NIFTY&expiry=YYYY-MM-DD  (expiry optional; returns latest)
GET /chain/history?strike=24200&type=CE&from=YYYY-MM-DD&to=YYYY-MM-DD

The chain endpoint returns the most recent snapshot for the symbol+expiry.
If data is stale (> staleness_limit_min minutes), a warning is included but
data is still returned (the /health endpoint is where blocking lives for
non-recommendation calls).
"""
from __future__ import annotations
import datetime as dt
import logging
from typing import Optional

import pytz
from fastapi import APIRouter, Depends, Query, HTTPException
from sqlalchemy.orm import Session

from backend.db.session import get_db
from backend.db.models import ChainSnapshot as SnapModel, ChainRow
from backend.settings import get_settings

router = APIRouter()
log = logging.getLogger(__name__)
IST = pytz.timezone("Asia/Kolkata")


@router.get("/chain")
def get_chain(
    symbol: str = Query("NIFTY"),
    expiry: Optional[str] = Query(None, description="ISO date YYYY-MM-DD"),
    db: Session = Depends(get_db),
):
    settings = get_settings()
    staleness_limit_min = settings.killswitch.data_staleness_min

    q = db.query(SnapModel).filter(SnapModel.symbol == symbol)
    if expiry:
        q = q.filter(SnapModel.expiry == expiry)

    snap = q.order_by(SnapModel.id.desc()).first()
    if snap is None:
        raise HTTPException(
            status_code=404,
            detail=f"No snapshot found for symbol={symbol}" +
                   (f" expiry={expiry}" if expiry else ""),
        )

    # When the latest snapshot has no spot (e.g. chain fetch failed but
    # allIndices also failed), borrow spot/vix from the most recent ok snapshot.
    spot_source = snap
    if snap.spot is None:
        fallback = (
            db.query(SnapModel)
            .filter(
                SnapModel.symbol == symbol,
                SnapModel.spot.isnot(None),
            )
            .order_by(SnapModel.id.desc())
            .first()
        )
        if fallback:
            spot_source = fallback

    rows = (
        db.query(ChainRow)
        .filter(ChainRow.snapshot_id == snap.id)
        .order_by(ChainRow.strike, ChainRow.opt_type)
        .all()
    )

    # staleness warning
    stale_warning: Optional[str] = None
    age_s: Optional[float] = None
    try:
        snap_dt = dt.datetime.fromisoformat(snap.ts_ist)
        if snap_dt.tzinfo is None:
            snap_dt = IST.localize(snap_dt)
        age_s = (dt.datetime.now(IST) - snap_dt).total_seconds()
        if age_s > staleness_limit_min * 60:
            stale_warning = (
                f"Data is {age_s/60:.1f} minutes old "
                f"(limit {staleness_limit_min} min) — treat with caution"
            )
    except Exception:
        stale_warning = "Could not determine data age"

    legs = [
        {
            "strike": r.strike,
            "opt_type": r.opt_type,
            "bid": r.bid,
            "ask": r.ask,
            "mid": r.mid,
            "ltp": r.ltp,
            "bid_qty": r.bid_qty,
            "ask_qty": r.ask_qty,
            "oi": r.oi,
            "prev_oi": r.prev_oi,
            "volume": r.volume,
            "iv_broker": r.iv_broker,
            "iv_own": r.iv_own,
            "iv_smile": r.iv_smile,
            "delta": r.delta,
            "gamma": r.gamma,
            "vega": r.vega,
            "theta": r.theta,
            "liquid": r.liquid,
        }
        for r in rows
    ]

    return {
        "snapshot_id": snap.id,
        "symbol": snap.symbol,
        "expiry": snap.expiry,
        "ts_ist": snap.ts_ist,
        "ts_utc": snap.ts_utc,
        "spot":       spot_source.spot,
        "forward":    snap.forward,
        "india_vix":  spot_source.india_vix,
        "spot_ts_ist": spot_source.ts_ist if spot_source is not snap else None,
        "dte_cal": snap.dte_cal,
        "dte_eff": snap.dte_eff,
        "source": snap.source,
        "status": snap.status,
        "latency_ms": snap.latency_ms,
        "data_age_seconds": age_s,
        "stale_warning": stale_warning,
        "n_rows": len(legs),
        "legs": legs,
    }


@router.get("/chain/expiries")
def list_chain_expiries(
    symbol: str = Query("NIFTY"),
    db: Session = Depends(get_db),
):
    """
    Return all distinct expiry dates that have at least one 'ok' snapshot today.
    Each entry includes the expiry date, DTE (calendar days), and the snapshot id.
    """
    import datetime as _dt
    today_str = _dt.date.today().isoformat()
    rows = (
        db.query(SnapModel)
        .filter(
            SnapModel.symbol == symbol,
            SnapModel.status == "ok",
            SnapModel.ts_ist >= today_str,
        )
        .order_by(SnapModel.expiry.asc(), SnapModel.id.desc())
        .all()
    )
    seen: dict[str, SnapModel] = {}
    for r in rows:
        if r.expiry not in seen:
            seen[r.expiry] = r
    result = []
    for expiry, snap in sorted(seen.items()):
        result.append({
            "expiry":      expiry,
            "snapshot_id": snap.id,
            "dte_cal":     snap.dte_cal,
            "dte_eff":     snap.dte_eff,
            "spot":        snap.spot,
            "india_vix":   snap.india_vix,
            "ts_ist":      snap.ts_ist,
        })
    return result


@router.get("/chain/history")
def get_chain_history(
    strike: float = Query(...),
    opt_type: str = Query(..., alias="type"),
    from_date: Optional[str] = Query(None, alias="from"),
    to_date: Optional[str] = Query(None, alias="to"),
    db: Session = Depends(get_db),
):
    """Time series of IV and OI for a single contract (strike + type)."""
    q = (
        db.query(ChainRow, SnapModel)
        .join(SnapModel, ChainRow.snapshot_id == SnapModel.id)
        .filter(ChainRow.strike == strike)
        .filter(ChainRow.opt_type == opt_type.upper())
    )
    if from_date:
        q = q.filter(SnapModel.ts_ist >= from_date)
    if to_date:
        q = q.filter(SnapModel.ts_ist <= to_date + "Z")

    results = q.order_by(SnapModel.ts_ist).all()

    return {
        "strike": strike,
        "opt_type": opt_type.upper(),
        "count": len(results),
        "series": [
            {
                "ts_ist": snap.ts_ist,
                "snapshot_id": snap.id,
                "bid": row.bid,
                "ask": row.ask,
                "mid": row.mid,
                "ltp": row.ltp,
                "iv_broker": row.iv_broker,
                "iv_own": row.iv_own,
                "oi": row.oi,
                "volume": row.volume,
            }
            for row, snap in results
        ],
    }
