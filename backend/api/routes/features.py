"""
api/routes/features.py — feature snapshot endpoints.

GET /api/features          latest feature snapshot (+ regime badge)
GET /api/features/history  time series for one or more feature columns
"""
from __future__ import annotations
import datetime as dt
from typing import Optional

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from backend.db.session import get_db
from backend.db.models import FeatureSnapshot as FeatSnap, ChainSnapshot as SnapModel

router = APIRouter()


@router.get("/features")
def latest_features(
    symbol: str = Query("NIFTY"),
    expiry: Optional[str] = Query(None, description="ISO date; default = nearest tracked expiry"),
    db: Session = Depends(get_db),
):
    """Return the feature snapshot for the primary (or requested) expiry."""
    from backend.api.common import primary_snapshot, features_for
    psnap = primary_snapshot(db, symbol, expiry)
    row = features_for(db, psnap)
    if row is None:
        return {"status": "no_data", "message": "No feature snapshots yet."}

    snap = db.get(SnapModel, row.snapshot_id)
    return {
        "snapshot_id":       row.snapshot_id,
        "ts_ist":            snap.ts_ist if snap else None,
        "symbol":            snap.symbol if snap else symbol,
        "expiry":            snap.expiry if snap else None,
        "spot":              snap.spot   if snap else None,
        "india_vix":         snap.india_vix if snap else None,
        # vol surface
        "iv_atm":            row.iv_atm,
        "iv_rank":           row.iv_rank,
        "iv_percentile":     row.iv_percentile,
        "rv_20":             row.rv_20,
        "vrp":               row.vrp,
        "vrp_z":             row.vrp_z,
        "ts_slope":          row.ts_slope,
        "rr_25":             row.rr_25,
        "bf_25":             row.bf_25,
        "rr_25_z":           row.rr_25_z,
        # direction
        "ema_align":         row.ema_align,
        "adx_14":            row.adx_14,
        "eff_ratio":         row.eff_ratio,
        "range_score":       row.range_score,
        "ret_z_20":          row.ret_z_20,
        "trend":             row.trend,
        # expected move
        "em":                row.em,
        "em_straddle":       row.em_straddle,
        "em_model":          row.em_model,
        # OI / sentiment
        "oi_call_wall":      row.oi_call_wall,
        "oi_put_wall":       row.oi_put_wall,
        "pcr_oi":            row.pcr_oi,
        "pin_score":         row.pin_score,
        "event_flag":        row.event_flag,
        # regime
        "regime":            row.regime,
        "regime_confidence": row.regime_confidence,
    }


@router.get("/features/regime")
def regime_distribution(
    symbol: str = Query("NIFTY"),
    expiry: Optional[str] = Query(None),
    db: Session = Depends(get_db),
):
    """
    Return the full soft regime probability distribution for the latest snapshot.

    Recomputes the three-layer classifier on-the-fly from the stored feature
    vector so callers always get the current classifier's view (even when
    historical rows were stored under an older classifier version).
    """
    from backend.quant.regime import classify_regime, _vol_state, _pricing_state, _trend_state
    from backend.settings import get_settings

    from backend.api.common import primary_snapshot, features_for
    psnap = primary_snapshot(db, symbol, expiry)
    row = features_for(db, psnap)
    if row is None:
        return {"error": "No feature snapshot found"}

    feats = {
        "iv_atm":       row.iv_atm,       "iv_rank":      row.iv_rank,
        "iv_percentile":row.iv_percentile, "rv_20":        row.rv_20,
        "vrp":          row.vrp,           "vrp_z":        row.vrp_z,
        "ts_slope":     row.ts_slope,      "rr_25":        row.rr_25,
        "rr_25_z":      row.rr_25_z,       "ema_align":    row.ema_align,
        "adx_14":       row.adx_14,        "eff_ratio":    row.eff_ratio,
        "range_score":  row.range_score,   "ret_z_20":     row.ret_z_20,
        "event_flag":   row.event_flag,
    }

    # Rebuild iv_chg_1d exactly as the pipeline does so this view agrees with
    # the stored regime label instead of silently dropping the input.
    iv_chg_1d = None
    fsnap = db.get(SnapModel, row.snapshot_id)
    if row.iv_atm is not None and fsnap is not None:
        from backend.quant.pipeline import _load_past_features_df
        past = _load_past_features_df(db, fsnap)
        if not past.empty:
            last = past.iloc[-1]
            try:
                gap = (dt.date.fromisoformat(str(fsnap.ts_ist)[:10])
                       - dt.date.fromisoformat(last["date"])).days
            except ValueError:
                gap = 99
            if gap <= 5 and last["iv_atm"] and last["iv_atm"] > 1e-10:
                iv_chg_1d = (row.iv_atm / last["iv_atm"] - 1.0) * 100.0

    cfg = get_settings()
    label, conf, dist = classify_regime(feats, cfg.regimes, iv_chg_1d=iv_chg_1d)

    # Also expose the three intermediate layers for transparency
    vol   = _vol_state(feats, iv_chg_1d)
    price = _pricing_state(feats)
    trend = _trend_state(feats)

    return {
        "snapshot_id":     row.snapshot_id,
        "regime":          label,
        "confidence":      round(conf, 4),
        "distribution":    {k: round(v, 4) for k, v in dist.items() if v >= 0.01},
        "vol_state":       {k: round(v, 4) for k, v in vol.items()},
        "pricing_state":   {k: round(v, 4) for k, v in price.items()},
        "trend_state":     {k: round(v, 4) for k, v in trend.items()},
        "inputs": {
            "iv_chg_1d_pct": round(iv_chg_1d, 2) if iv_chg_1d is not None else None,
            "iv_atm_pct":    round((row.iv_atm or 0) * 100, 2),
            "rv_20_pct":     round((row.rv_20 or 0) * 100, 2),
            "vrp_vol_pts":   round((row.vrp or 0) * 100, 2),
            "ts_slope_pct":  round((row.ts_slope or 0) * 100, 2),
            "adx":           round(row.adx_14 or 0, 1),
            "eff_ratio":     round(row.eff_ratio or 0, 3),
            "range_score":   round(row.range_score or 0, 3),
        },
    }


@router.get("/strategy/score")
def strategy_score(
    symbol: str = Query("NIFTY"),
    expiry: Optional[str] = Query(None),
    db: Session = Depends(get_db),
):
    """
    Return strategy selection scores (Iron Fly vs Iron Condor vs Short Strangle)
    plus chain-priced tickets for both defined-risk structures.
    """
    from backend.quant.strategy_scorer import score_strategies
    from backend.quant.strategies import build_iron_fly, build_iron_condor
    from backend.db.models import ChainRow

    from backend.api.common import primary_snapshot, features_for
    psnap = primary_snapshot(db, symbol, expiry)
    row = features_for(db, psnap)
    if row is None:
        return {"error": "No feature snapshot found"}

    # Tickets are always priced off the newest chain, even if its features
    # had to be borrowed from an earlier snapshot of the same expiry.
    snap = psnap
    feats = {
        "vrp":       row.vrp,
        "adx_14":    row.adx_14,
        "eff_ratio": row.eff_ratio,
        "pin_score": row.pin_score,
    }
    dte = float(snap.dte_cal or 0)
    result = score_strategies(feats, dte)

    # Build chain-priced tickets for both structures
    chain_rows = db.query(ChainRow).filter(ChainRow.snapshot_id == snap.id).all()

    def _ticket(cand) -> Optional[dict]:
        if cand is None:
            return None
        return {
            "name":       cand.name,
            "legs": [
                {
                    "strike":   leg.strike,
                    "opt_type": leg.opt_type,
                    "action":   leg.action,
                    "price":    round(price, 2),
                }
                for leg, price in zip(cand.legs, cand.leg_prices)
            ],
            "net_credit": round(cand.net_credit, 2),
            "max_profit": round(cand.max_profit, 2),
            "max_loss":   round(cand.max_loss, 2),
            "be_lower":   round(cand.be_lower, 2) if cand.be_lower is not None else None,
            "be_upper":   round(cand.be_upper, 2) if cand.be_upper is not None else None,
            "net_delta":  round(cand.net_delta, 4),
            "net_vega":   round(cand.net_vega, 4),
            "net_theta":  round(cand.net_theta, 4),
        }

    fly    = build_iron_fly(snap, chain_rows)
    condor = build_iron_condor(snap, chain_rows)

    from backend.api.common import data_status
    from backend.settings import get_settings
    ds = data_status(db, symbol, get_settings().killswitch.data_staleness_min)

    return {
        # Scores rank fly vs condor only; they do not ask whether selling
        # vol is appropriate at all — that is what `regime` is for.
        "inputs_ok":      not ds["blocked"],
        "inputs_warning": ds["blocked_reason"],
        "regime":         row.regime,
        "regime_confidence": row.regime_confidence,
        "features_snapshot_id": row.snapshot_id,
        "snapshot_id":   snap.id,
        "ts_ist":        snap.ts_ist,
        "spot":          snap.spot,
        "expiry":        snap.expiry,
        "dte_cal":       snap.dte_cal,
        **result,
        "fly_ticket":    _ticket(fly),
        "condor_ticket": _ticket(condor),
    }


@router.get("/features/history")
def feature_history(
    symbol: str = Query("NIFTY"),
    cols: str = Query("iv_atm,vrp,regime"),
    from_date: Optional[str] = Query(None, alias="from"),
    to_date: Optional[str] = Query(None, alias="to"),
    limit: int = Query(500, le=2000),
    db: Session = Depends(get_db),
):
    """
    Return a time series of selected feature columns.

    cols  — comma-separated list of FeatureSnapshot field names
    from  — ISO date (inclusive)
    to    — ISO date (inclusive)
    """
    requested = [c.strip() for c in cols.split(",") if c.strip()]
    allowed = {
        "iv_atm", "iv_rank", "iv_percentile", "rv_20", "vrp", "vrp_z",
        "ts_slope", "rr_25", "bf_25", "rr_25_z", "ema_align", "adx_14",
        "eff_ratio", "range_score", "ret_z_20", "trend", "em", "em_straddle",
        "em_model", "oi_call_wall", "oi_put_wall", "pcr_oi", "pin_score",
        "event_flag", "regime", "regime_confidence",
    }
    valid_cols = [c for c in requested if c in allowed]
    if not valid_cols:
        return {"error": f"No valid columns in: {cols}"}

    q = (
        db.query(FeatSnap, SnapModel.ts_ist, SnapModel.spot)
        .join(SnapModel, FeatSnap.snapshot_id == SnapModel.id)
        .filter(SnapModel.symbol == symbol)
    )
    if from_date:
        q = q.filter(SnapModel.ts_ist >= from_date)
    if to_date:
        q = q.filter(SnapModel.ts_ist <= to_date + "T99")
    rows = q.order_by(SnapModel.ts_ist.asc()).limit(limit).all()

    records = []
    for feat, ts_ist, spot in rows:
        rec = {"ts_ist": ts_ist, "spot": spot}
        for col in valid_cols:
            rec[col] = getattr(feat, col, None)
        records.append(rec)

    return {"symbol": symbol, "cols": valid_cols, "count": len(records), "rows": records}
