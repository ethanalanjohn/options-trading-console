"""
api/routes/history.py — GET /api/history/coverage (read-only).

The same report as `python -m scripts.history_report`: per-year sessions,
NIFTY expiries listed, strikes per expiry, % rows traded, IRON_CONDOR_V1
sessions with an 11–17 calendar-DTE expiry, fetch-log status and India VIX
days.  Labelled TIER_B_DAILY: exact contracts, end-of-day only.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from backend.db.session import get_db
from backend.history.report import coverage_report

router = APIRouter()


@router.get("/history/coverage")
def history_coverage(symbol: str = Query("NIFTY"), db: Session = Depends(get_db)) -> dict:
    return coverage_report(db.get_bind(), symbol=symbol)
