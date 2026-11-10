"""
api/routes/candidates.py — strategy candidate endpoints.

GET /api/candidates          enumerate all 14 builders on the latest snapshot
GET /api/candidates/{name}   single strategy from the latest snapshot
"""
from __future__ import annotations
from typing import Optional

from fastapi import APIRouter, Depends, Query, HTTPException
from sqlalchemy.orm import Session

from backend.db.session import get_db
from backend.db.models import ChainSnapshot as SnapModel, ChainRow
from backend.settings import get_settings
from backend.quant.enumerator import enumerate_candidates, candidate_to_dict

router = APIRouter()


def _latest_snap_and_rows(symbol: str, db: Session):
    snap = (
        db.query(SnapModel)
        .filter(SnapModel.symbol == symbol, SnapModel.status == "ok")
        .order_by(SnapModel.ts_ist.desc())
        .first()
    )
    if snap is None:
        return None, []
    rows = (
        db.query(ChainRow)
        .filter(ChainRow.snapshot_id == snap.id)
        .all()
    )
    return snap, rows


@router.get("/candidates")
def get_candidates(
    symbol: str = Query("NIFTY"),
    liquid_only: bool = Query(False),
    db: Session = Depends(get_db),
):
    """
    Enumerate all 14 strategy builders against the most recent chain snapshot.
    Returns every candidate with payoff, greeks, liquidity flag, and cost estimate.
    """
    snap, rows = _latest_snap_and_rows(symbol, db)
    if snap is None:
        return {"status": "no_data", "message": "No successful chain snapshot found."}

    cfg = get_settings()
    evaluated = enumerate_candidates(snap, rows, cfg)

    if liquid_only:
        evaluated = [e for e in evaluated if e.liquid]

    return {
        "snapshot_id": snap.id,
        "ts_ist":      snap.ts_ist,
        "spot":        snap.spot,
        "forward":     snap.forward,
        "expiry":      snap.expiry,
        "dte_cal":     snap.dte_cal,
        "total":       len(evaluated),
        "liquid":      sum(1 for e in evaluated if e.liquid),
        "candidates":  [candidate_to_dict(e) for e in evaluated],
        "pricing":     _pricing_block(snap),
    }


@router.get("/candidates/{strategy_name}")
def get_candidate(
    strategy_name: str,
    symbol: str = Query("NIFTY"),
    db: Session = Depends(get_db),
):
    """Return a single named strategy evaluated against the latest snapshot."""
    snap, rows = _latest_snap_and_rows(symbol, db)
    if snap is None:
        raise HTTPException(status_code=404, detail="No chain snapshot found.")

    cfg = get_settings()
    evaluated = enumerate_candidates(snap, rows, cfg)
    match = next((e for e in evaluated if e.candidate.name == strategy_name), None)
    if match is None:
        raise HTTPException(
            status_code=404,
            detail=f"Strategy '{strategy_name}' could not be built from current chain."
        )
    return candidate_to_dict(match) | {"pricing": _pricing_block(snap)}


def _pricing_block(snap) -> dict:
    """Conventions behind the candidates' net greeks (chain-row Black-76)."""
    from backend.quant.pricing import snapshot_pricing_meta
    return snapshot_pricing_meta(snap) | {"price_source": "chain fills: sell at bid, buy at ask"}
