"""
api/routes/calendar.py — the CALENDAR & EVENT RISK module's API (Stage 3,
CALENDAR_EVENT_RISK_SPECIFICATION.md §3).  All §3 endpoints EXCEPT
/api/calendar/risk, which is Stage 4: risk scores do not exist yet, and any
risk-shaped field carries state PENDING_STAGE_4, never a number.

GET  /api/calendar/upcoming   the G Trading Calendar tab's endpoint, absorbed
                              VERBATIM from the former routes/trading_calendar.py
                              (same shape, contract-tested), enriched with the
                              ADDITIVE optional `event_hits` key.
GET  /api/calendar/events     event_v2 head rows (lifecycle, provenance, UTC+IST
                              +origin-tz times, gate session mapping).
GET  /api/calendar/events/{event_uid}/revisions   full append-only chain (audit).
GET  /api/calendar/coverage   PIT coverage 0..3 at the 15:00 IST decision —
                              EXACTLY the gate's covered() math.
GET  /api/calendar/health     per-source feed health — honest states
                              (NEVER_FETCHED, STALE, BLOCKED, ...), horizon
                              warnings, open conflicts.
POST /api/calendar/manual     manual entry/correction via eventcal/sources/manual.py:
                              requires entered_by + basis_url + note; writes a
                              revision, never edits in place.

The gate path is untouched: session mapping and coverage come from
backend/rules/events.py through backend/eventcal/service.py; nothing under
backend/rules/ changes and gate 13 + the v1 event tables remain the sole trade
arbiter.
"""
from __future__ import annotations

import datetime as dt
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from backend.db.session import get_db
from backend.eventcal import service
from backend.eventcal import store
from backend.eventcal.normalize import NormalizationError
from backend.eventcal.sources import manual as manual_src
from backend.feed.expiry_projection import (
    DECISION_TIME_IST,
    IST,
    MEASURED_CONSTANTS,
    PROVENANCE,
    build_upcoming_calendar,
    listed_future_expiries,
)

router = APIRouter()

# /coverage?date= bounds: outside them date arithmetic overflows (9999-12-30 + 60 days)
# and no exchange session list exists anyway.
COVERAGE_DATE_MIN = dt.date(2000, 1, 1)
COVERAGE_DATE_MAX = dt.date(2100, 12, 31)


# ── /api/calendar/upcoming — moved VERBATIM from routes/trading_calendar.py ───
# (docstring and helper included; the response dict below is byte-identical in
# every pre-existing key, then extended with the additive `event_hits` key.)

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
    """GET /api/calendar/upcoming?days=45 — one row per upcoming NSE session:
    the expiries sitting at 11–17 calendar DTE that day, the dte gate's
    candidate via the evaluator's own select_expiry, and eligible=true when a
    candidate exists.  Eligibility is NECESSARY, not sufficient — the
    IV-premium, event-window, ADX15 and S7 gates still decide at 15:00 IST.

    Stage 3 addition: the optional `event_hits` key — per upcoming session,
    the known events mapping to it via the gate's own EventCalendar mapping
    plus per-profile exclusion-window flags (1/2/3 sessions).  Additive: every
    pre-existing key keeps its exact shape (contract-tested), and an
    enrichment failure degrades to an UNAVAILABLE state without touching the
    expiry ladder."""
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

    out = {
        "symbol": symbol,
        "start": cal["start"],
        "end": cal["end"],
        "days": days,
        "sessions": cal["sessions"],
        "summary": summary,
        "provenance": PROVENANCE,
        "generated_at_ist": now.isoformat(timespec="seconds"),
    }
    # ADDITIVE enrichment — never allowed to blank the expiry ladder (spec §5)
    try:
        out["event_hits"] = service.upcoming_event_hits(
            db, [s["date"] for s in cal["sessions"]], now=now)
    except Exception as exc:                               # honest degradation, never a silent omission
        out["event_hits"] = {"state": "UNAVAILABLE",
                             "reason": f"{type(exc).__name__}: {exc}",
                             "risk_scoring": dict(service.PENDING_STAGE_4)}
    return out


# ── /api/calendar/events ──────────────────────────────────────────────────────

@router.get("/calendar/events")
def calendar_events(
    date_from: Optional[str] = Query(None, alias="from", description="ISO date, inclusive, on event_date"),
    date_to: Optional[str] = Query(None, alias="to", description="ISO date, inclusive, on event_date"),
    types: Optional[str] = Query(None, description="comma-separated event types"),
    status: Optional[str] = Query(None, description="comma-separated lifecycle statuses"),
    db: Session = Depends(get_db),
):
    """event_v2 head rows: lifecycle status, provenance (first_discovered /
    last_verified / revision count), times in UTC + IST + origin tz, the
    gate's session mapping, and the provisional/confirmed flags.  Risk is a
    PENDING_STAGE_4 state — scoring does not exist yet."""
    try:
        return service.list_events(db, date_from=date_from, date_to=date_to,
                                   types=types, status=status)
    except service.EventQueryError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@router.get("/calendar/events/{event_uid}/revisions")
def calendar_event_revisions(event_uid: str, db: Session = Depends(get_db)):
    """The full append-only revision chain for one event (audit view)."""
    out = service.event_revisions(db, event_uid)
    if out is None:
        raise HTTPException(status_code=404, detail=f"unknown event_uid {event_uid!r}")
    return out


# ── /api/calendar/coverage ────────────────────────────────────────────────────

@router.get("/calendar/coverage")
def calendar_coverage(
    date: Optional[str] = Query(None, description="decision date (ISO); default: today IST"),
    db: Session = Depends(get_db),
):
    """Per gate-required type: PIT coverage through session offsets 0..3 for
    the 15:00 IST decision instant, covers_to horizons and days until each
    expires — EXACTLY the gate's covered() math (property-tested against
    EventCalendar.window().covered_through_offset)."""
    on_date = None
    if date is not None:
        try:
            on_date = dt.date.fromisoformat(date)
        except ValueError:
            raise HTTPException(status_code=422, detail=f"date: not an ISO date: {date!r}")
        if not COVERAGE_DATE_MIN <= on_date <= COVERAGE_DATE_MAX:
            raise HTTPException(status_code=422, detail=f"date: {date} outside {COVERAGE_DATE_MIN}.."
                                                        f"{COVERAGE_DATE_MAX}")
    return service.coverage(db, on_date=on_date)


# ── /api/calendar/health ──────────────────────────────────────────────────────

@router.get("/calendar/health")
def calendar_health(db: Session = Depends(get_db)):
    """Per-source feed health (event_fetch_log_v2 × event_source_v2): last
    fetch, last success, honest state (a never-fetched source is
    NEVER_FETCHED — absence of information is never OK/green), gate coverage
    horizon warnings and open cross-source conflicts."""
    return service.feed_health(db)


# ── /api/calendar/manual (POST) ───────────────────────────────────────────────

class ManualEventIn(BaseModel):
    """Manual event entry/correction (CALENDAR_DATA_QUALITY.md §6): operator
    identity, cited basis and a reason are mandatory; the write is a
    first-class revision — there is no edit path."""
    category: str = Field(min_length=1, description="manual category; stored as source MANUAL_<CATEGORY>")
    entered_by: str = Field(min_length=1, description="operator identity; stored manual:<name>")
    basis_url: str = Field(min_length=1, description="the tier-1 page the human read — no basis, no entry")
    note: str = Field(min_length=1, description="reason for the entry/correction (audit trail)")
    event_type: str = Field(min_length=1)
    event_date: str = Field(min_length=10, description="ISO local date of impact")
    status: str = Field(min_length=1, description="TBA|ESTIMATED|PROVISIONAL|CONFIRMED|CANCELLED, "
                                                  "or COMPLETED with announcement_url")
    title: str = Field(min_length=1)
    event_ts: Optional[str] = Field(None, description="scheduled instant, ISO; naive requires origin_tz")
    origin_tz: Optional[str] = None
    meeting_start: Optional[str] = None
    meeting_end: Optional[str] = None
    decision_ts: Optional[str] = Field(None, description="decision publication instant (multi-day meetings)")
    announcement_url: Optional[str] = None
    known_at: Optional[str] = None
    known_at_basis: Optional[str] = None
    uid_hint: Optional[str] = None
    backfilled: bool = False
    basis_tier: int = Field(1, ge=1, le=4, description="tier of the cited basis (register convention)")
    country: str = Field("UNSPECIFIED", max_length=20)

    @field_validator("basis_url", "announcement_url")
    @classmethod
    def _http_url_only(cls, v: Optional[str]) -> Optional[str]:
        """Both URLs are rendered as links: only http(s) — never javascript:/data: etc."""
        if v is None:
            return v
        if not v.lower().startswith(("https://", "http://")):
            raise ValueError("must be an http(s) URL (https:// or http://)")
        return v


@router.post("/calendar/manual")
def calendar_manual(body: ManualEventIn, db: Session = Depends(get_db)):
    """Manual event entry or correction.  Requires entered_by, basis_url and a
    note; writes a revision (first discovery or manual_correction) — never an
    in-place edit.  Returns the head and the revision just appended."""
    try:
        manual_src.ensure_manual_source(
            db, category=body.category,
            name=f"Manual entry ({body.category.strip().upper()}; human-cited basis)",
            basis_tier=body.basis_tier, country=body.country, url=body.basis_url)
        head = manual_src.manual_entry(
            db, category=body.category, entered_by=body.entered_by,
            basis_url=body.basis_url, reason=body.note,
            event_type=body.event_type, event_date=body.event_date,
            status=body.status, title=body.title,
            event_ts=body.event_ts, origin_tz=body.origin_tz,
            meeting_start=body.meeting_start, meeting_end=body.meeting_end,
            decision_ts=body.decision_ts, announcement_url=body.announcement_url,
            known_at=body.known_at, known_at_basis=body.known_at_basis,
            uid_hint=body.uid_hint, backfilled=body.backfilled)
        db.commit()
    except store.TransitionError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc))
    except (manual_src.ManualEntryError, NormalizationError, store.StoreError, ValueError) as exc:
        db.rollback()
        raise HTTPException(status_code=422, detail=str(exc))
    revs = store.revisions_of(db, head.event_uid)
    return {"event": service.event_row(head, sessions=service.sessions_for_events(db, [head])),
            "revision": service.revision_row(revs[-1])}
