"""
api/routes/expiries.py — cross-expiry comparison.

GET /api/expiries/compare?symbol=NIFTY
    One row per unexpired expiry whose newest ok chain is fresh (judged per
    contract with api.common.data_status), each carrying the same iron-fly /
    iron-condor tickets, sizing and eligibility decision /api/strategy/score
    gives for that expiry, plus the common-footing numbers (horizon-matched
    IV−RV spread, expected move, breakeven width vs expected move, theta per
    day, credit/risk) and a transparent expiry_score.  `recommended` is the
    best-scored GREEN/AMBER (expiry, structure) or null, in which case
    `best_ranked` names the top row and the reasons that block it.  Stale
    contracts are listed under `excluded` with the reason.

Nothing is cached: every call recomputes from the snapshots in the DB.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from backend.db.session import get_db

router = APIRouter()


@router.get("/expiries/compare")
def compare(
    symbol: str = Query("NIFTY"),
    db: Session = Depends(get_db),
):
    from backend.api.common import now_ist
    from backend.quant.expiry_compare import compare_expiries
    from backend.settings import get_settings
    return compare_expiries(db, symbol, now_ist(), get_settings())
