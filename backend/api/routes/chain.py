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
from backend.quant.pricing import snapshot_pricing_meta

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

    from backend.api.common import primary_snapshot, snapshot_market_age_s

    # Prefer the newest *successful* snapshot (for the requested expiry, or
    # the nearest tracked one).  Only if there has never been one do we fall
    # back to the newest row of any status so the caller can see the failure.
    snap = primary_snapshot(db, symbol, expiry)
    if snap is None:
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

    # staleness warning — measured in market time, so the closing chain is
    # not "stale" in the evening but a missed afternoon is.
    stale_warning: Optional[str] = None
    age_s: Optional[float] = None
    market_age_s = snapshot_market_age_s(snap.ts_ist)
    try:
        snap_dt = dt.datetime.fromisoformat(snap.ts_ist)
        if snap_dt.tzinfo is None:
            snap_dt = IST.localize(snap_dt)
        age_s = (dt.datetime.now(IST) - snap_dt).total_seconds()
    except Exception:
        age_s = None
    if snap.status != "ok":
        stale_warning = "Latest fetch for this expiry failed — no usable chain"
    elif market_age_s is None:
        stale_warning = "Could not determine data age"
    elif market_age_s > staleness_limit_min * 60:
        stale_warning = (
            f"Data is {market_age_s/60:.1f} market-minutes behind "
            f"(limit {staleness_limit_min} min) — treat with caution"
        )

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
        # conventions behind legs[].iv_own/delta/gamma/vega/theta
        "pricing": snapshot_pricing_meta(snap),
        "data_age_seconds": age_s,
        "market_age_seconds": market_age_s,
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
    Unexpired expiries that have an 'ok' snapshot from the latest session,
    nearest first.  Each entry carries the newest snapshot for that expiry.
    """
    from backend.api.common import now_ist
    from backend.feed.calendar import last_market_moment

    now = now_ist()
    session_day = last_market_moment(now).date().isoformat()
    today_str = now.date().isoformat()
    rows = (
        db.query(SnapModel)
        .filter(
            SnapModel.symbol == symbol,
            SnapModel.status == "ok",
            SnapModel.ts_ist >= session_day,
            SnapModel.expiry >= today_str,
        )
        .order_by(SnapModel.expiry.asc(), SnapModel.ts_ist.desc(), SnapModel.id.desc())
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
