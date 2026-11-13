"""
api/routes/trading_calendar.py — upcoming Trading Calendar (additive).

GET /api/calendar/upcoming?days=45
    One row per upcoming NSE session: the expiries sitting at 11–17 calendar
    DTE that day (listed from the newest chain_snapshot tick; projected weekly
    ladder beyond that, flagged projected=true), the dte gate's candidate via
    the evaluator's own select_expiry, and eligible=true when a candidate
    exists.  Eligibility is NECESSARY, not sufficient — the IV-premium,
    event-window, ADX15 and S7 gates still decide at 15:00 IST.

    `summary` carries the measured entry-frequency constants (source:
    measured 2026-11-13; see backend/feed/expiry_projection.py) and
    `provenance` the full derivation text.  Nothing is cached; nothing is
    written.
"""
from __future__ import annotations

import datetime as dt

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from backend.db.session import get_db
from backend.feed.expiry_projection import (
    DECISION_TIME_IST,
    IST,
    MEASURED_CONSTANTS,
    PROVENANCE,
    build_upcoming_calendar,
    listed_future_expiries,
)

router = APIRouter()


def _config_expiry_weekday(symbol: str):
    """Contract-spec weekday (config.toml) as a last resort when the DB has
    no listed expiries to derive from; None when config does not state it."""
    try:
        from backend.quant.contracts import expiry_weekday_for
        return expiry_weekday_for(symbol)
    except Exception:
        return None


@router.get("/calendar/upcoming")
def upcoming_calendar(
    days: int = Query(45, ge=1, le=120),
    symbol: str = Query("NIFTY"),
    db: Session = Depends(get_db),
):
    now = dt.datetime.now(IST)
    today = now.date()
    # today's 15:00 decision is already past once the clock reaches it;
    # the first session shown is the first one whose decision is still ahead
    start = today if now.time() < DECISION_TIME_IST else today + dt.timedelta(days=1)

    listed = listed_future_expiries(db, symbol, start)
    cal = build_upcoming_calendar(
        start, days, listed, fallback_weekday=_config_expiry_weekday(symbol)
    )

    eligible_n = sum(1 for s in cal["sessions"] if s["eligible"])
    summary = dict(MEASURED_CONSTANTS)
    summary.update({
        "source": "measured 2026-11-13",
        "sessions_in_horizon": len(cal["sessions"]),
        "eligible_sessions_in_horizon": eligible_n,
        "listed_expiries": cal["listed_expiries"],
        "projected_expiries": cal["projected_expiries"],
        "expiry_weekday": cal["expiry_weekday"],
        "dte_window": cal["dte_window"],
        "calendar_verified_through": cal["calendar_verified_through"],
        "primaries_blocked_note": (
            "The primary RELAXED/BALANCED/STRICT variants cannot enter while the three S7 "
            "forecast gates (stress / touch / EV) are REJECTED; the NOFORECAST ablations are "
            "what can trade. Eligible here means only that the hard calendar screen passes — "
            "the gates decide at 15:00 IST."
        ),
    })

    return {
        "symbol": symbol,
        "start": cal["start"],
        "end": cal["end"],
        "days": days,
        "sessions": cal["sessions"],
        "summary": summary,
        "provenance": PROVENANCE,
        "generated_at_ist": now.isoformat(timespec="seconds"),
    }
