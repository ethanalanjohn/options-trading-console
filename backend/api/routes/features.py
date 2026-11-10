"""
api/routes/features.py — feature snapshot endpoints.

GET /api/features          latest feature snapshot (+ regime badge)
GET /api/features/history  time series for one or more feature columns
GET /api/definitions       the metric registry (formula, window, units …)
"""
from __future__ import annotations
from typing import Optional

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from backend.db.session import get_db
from backend.db.models import FeatureSnapshot as FeatSnap, ChainSnapshot as SnapModel
from backend.quant.definitions import (
    DEFINITIONS_VERSION, all_definitions, get_definition, to_vol_points,
)

router = APIRouter()


@router.get("/definitions")
def definitions():
    """Every metric the app shows: formula, inputs, window, annualisation,
    units, horizon and the module that computes it.  Static — it describes
    the code, not the data."""
    return all_definitions()


@router.get("/definitions/{name}")
def definition(name: str):
    d = get_definition(name)
    if d is None:
        return {"error": f"No definition for '{name}'"}
    return {"definitions_version": DEFINITIONS_VERSION, "metric": d.to_dict()}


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
        # Every number below was computed from the chain captured at `as_of`
        # (the exchange's own data time), under the definitions versioned here.
        "as_of":             snap.ts_ist if snap else None,
        "source":            snap.source if snap else None,
        "definitions_version": DEFINITIONS_VERSION,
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
        # em_model / iv_atm / rr_25 / bf_25 are Black-76 numbers: their conventions
        "pricing":           _snapshot_pricing(snap),
    }


def _snapshot_pricing(snap) -> Optional[dict]:
    if snap is None:
        return None
    from backend.quant.pricing import snapshot_pricing_meta
    return snapshot_pricing_meta(snap)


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
        from backend.quant.pipeline import _load_past_features_df, iv_change_1d_pct
        iv_chg_1d = iv_change_1d_pct(row.iv_atm, _load_past_features_df(db, fsnap),
                                     str(fsnap.ts_ist)[:10])

    cfg = get_settings()
    label, conf, dist = classify_regime(feats, cfg.regimes, iv_chg_1d=iv_chg_1d)

    # Also expose the three intermediate layers for transparency
    vol   = _vol_state(feats, iv_chg_1d)
    price = _pricing_state(feats)
    trend = _trend_state(feats)

    return {
        "snapshot_id":     row.snapshot_id,
        "as_of":           fsnap.ts_ist if fsnap else None,
        "definitions_version": DEFINITIONS_VERSION,
        "regime":          label,
        "confidence":      round(conf, 4),
        "distribution":    {k: round(v, 4) for k, v in dist.items() if v >= 0.01},
        "vol_state":       {k: round(v, 4) for k, v in vol.items()},
        "pricing_state":   {k: round(v, 4) for k, v in price.items()},
        "trend_state":     {k: round(v, 4) for k, v in trend.items()},
        "inputs": {
            "iv_chg_1d_pct": round(iv_chg_1d, 2) if iv_chg_1d is not None else None,
            "iv_atm_pct":    round(to_vol_points(row.iv_atm or 0), 2),
            "rv_20_pct":     round(to_vol_points(row.rv_20 or 0), 2),
            "vrp_vol_pts":   round(to_vol_points(row.vrp or 0), 2),
            "ts_slope_pct":  round(to_vol_points(row.ts_slope or 0), 2),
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
    from backend.quant.strategies import build_iron_fly, build_iron_condor, risk_profile_of
    from backend.db.models import ChainRow

    from backend.api.common import primary_snapshot, features_for
    psnap = primary_snapshot(db, symbol, expiry)
    row = features_for(db, psnap)
    if row is None:
        return {"error": "No feature snapshot found"}

    # Tickets are always priced off the newest chain, even if its features
    # had to be borrowed from an earlier snapshot of the same expiry.
    snap = psnap
    _feat_snap = snap if row.snapshot_id == snap.id else db.get(SnapModel, row.snapshot_id)
    feats = {
        "vrp":       row.vrp,
        "adx_14":    row.adx_14,
        "eff_ratio": row.eff_ratio,
        "pin_score": row.pin_score,
    }
    dte = float(snap.dte_cal or 0)

    # Build chain-priced tickets for both structures
    chain_rows = db.query(ChainRow).filter(ChainRow.snapshot_id == snap.id).all()
    from backend.quant.pricing import snapshot_pricing_meta
    _pricing_block = snapshot_pricing_meta(snap) | {"price_source": "chain fills: sell at bid, buy at ask"}

    def _ticket(cand) -> Optional[dict]:
        if cand is None:
            return None
        rp = risk_profile_of(cand, spot=float(snap.spot or 0) or None)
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
            "max_loss":   round(cand.max_loss, 2) if cand.max_loss < float("inf") else None,
            "be_lower":   round(cand.be_lower, 2) if cand.be_lower is not None else None,
            "be_upper":   round(cand.be_upper, 2) if cand.be_upper is not None else None,
            "net_delta":  round(cand.net_delta, 4),
            "net_gamma":  round(cand.net_gamma, 6),
            "net_vega":   round(cand.net_vega, 4),
            "net_theta":  round(cand.net_theta, 4),
            "risk_profile": rp.to_dict(),
            # legs are chain-filled (bid/ask); the greeks are the chain rows'
            # Black-76 greeks (per unit × qty) under the pipeline conventions
            "pricing":    _pricing_block,
        }

    fly    = build_iron_fly(snap, chain_rows)
    condor = build_iron_condor(snap, chain_rows)

    # Eligibility for the recommendation is decided by the payoff of the
    # actual priced legs (falls back to the canonical shape when unpriced).
    result = score_strategies(feats, dte, risk_profiles={
        "iron_fly":    fly,
        "iron_condor": condor,
    })

    from backend.api.common import data_status
    from backend.settings import get_settings
    cfg = get_settings()
    # Freshness is judged on *this* contract's chain, the same row the
    # tickets are priced from — not on the newest snapshot of any expiry.
    # Otherwise a days-old chain for a non-primary expiry inherits the
    # weekly's freshness and is decided GREEN while /recommend says stale.
    ds = data_status(db, symbol, cfg.killswitch.data_staleness_min, snap=snap)

    # ── permission, separately from the ranking ──────────────────────────
    # Each ticket is liquidity-checked and sized exactly as the recommender
    # does it, then run through the five eligibility layers.  `decision` is
    # the one answer the UI shows: the best-scored structure that is GREEN
    # or AMBER, else NO_TRADE with the reasons.
    from backend.db.models import KillswitchState
    from backend.quant.enumerator import evaluate_candidate
    from backend.quant.eligibility import evaluate as evaluate_eligibility, decide
    from backend.api.routes.killswitch import _portfolio_summary

    ks = db.query(KillswitchState).order_by(KillswitchState.id.desc()).first()
    portfolio = _portfolio_summary(db)
    portfolio["killswitch_active"] = bool(ks and ks.active)

    eligibility: dict[str, Optional[dict]] = {}
    for name, cand in (("iron_fly", fly), ("iron_condor", condor)):
        if cand is None:
            eligibility[name] = None
            continue
        ec = evaluate_candidate(cand, snap, chain_rows, cfg)
        dec = evaluate_eligibility(ec, features=row, data_status=ds,
                                   portfolio=portfolio, cfg=cfg,
                                   composite=result["scores"].get(name))
        d = dec.to_dict()
        d["candidate"] = name          # key by structure, not the builder's label
        eligibility[name] = d
    # rank order for the decision: eligible structures by score, best first
    ordered = sorted(
        (d for d in eligibility.values() if d is not None),
        key=lambda d: -(result["scores"].get(d["candidate"]) or 0),
    )
    decision = decide(ordered, top_n=2)

    # The contract terms every ticket above was sized and rounded with
    # (lot size as of this chain's data date; strike selection is from the
    # listed strikes).  Same source as GET /api/contracts.
    from backend.quant import contracts as _contracts
    try:
        _spec = _contracts.spec_for(snap.symbol, snap.ts_ist, cfg)
        _contract = {"symbol": _spec.symbol, "as_of": _spec.as_of.isoformat(),
                     "effective_from": _spec.effective_from.isoformat() if _spec.effective_from else None,
                     "lot_size": _spec.lot_size, "strike_step": _spec.strike_step,
                     "multiplier": _spec.multiplier, "currency": _spec.currency}
    except _contracts.ContractSpecError as exc:
        _contract = {"error": str(exc)}

    return {
        # Scores rank fly vs condor only; they do not ask whether selling
        # vol is appropriate at all — that is what `decision` answers.
        "contract":       _contract,
        "inputs_ok":      not ds["blocked"],
        "inputs_warning": ds["blocked_reason"],
        "decision":       decision,
        "eligibility":    eligibility,
        "regime":         row.regime,
        "regime_confidence": row.regime_confidence,
        "features_snapshot_id": row.snapshot_id,
        # `metrics.vrp_vp` etc. are the stored feature row's values, so they
        # carry the feature snapshot's data time — the same `as_of` that
        # /api/features reports for this contract.
        "features_as_of": _feat_snap.ts_ist if _feat_snap else snap.ts_ist,
        "definitions_version": DEFINITIONS_VERSION,
        "snapshot_id":   snap.id,
        "ts_ist":        snap.ts_ist,
        "spot":          snap.spot,
        "expiry":        snap.expiry,
        "dte_cal":       snap.dte_cal,
        **result,
        "fly_ticket":    _ticket(fly),
        "condor_ticket": _ticket(condor),
        "pricing":       _pricing_block,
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
