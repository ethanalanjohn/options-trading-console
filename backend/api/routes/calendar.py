"""
api/routes/calendar.py — the CALENDAR & EVENT RISK module's API (Stages 3–4,
CALENDAR_EVENT_RISK_SPECIFICATION.md §3).  Stage-4 scores (PROVISIONAL) live
ONLY in /api/calendar/risk and /api/calendar/risk/range; the per-event /
per-session `risk` / `risk_scoring` fields of the other endpoints carry a
reference state (service.RISK_SCORING_REF) pointing there, never a number.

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
GET  /api/calendar/risk       Stage 4: the four indicators (SER, SV, Tail Risk
                              state, CC) + per-profile composite + gate-13
                              verdict per profile + horizon outlook, through
                              eventcal/scoring.risk_report (every number paired
                              with its state and the PROVISIONAL label).
GET  /api/calendar/risk/range compact per-day rows for the month grid (<= 62
                              days), the same scoring functions per day.
GET  /api/calendar/calibration Stage 6: the latest eventcal_calibration_v1 row
                              per indicator read through calibration_contracts
                              .label_for (VALIDATED | PROVISIONAL, criteria
                              with observed vs required); no rows -> every
                              label PROVISIONAL; rule 1b always PROVISIONAL.
                              /risk/range rows carry the additive
                              `calibration_scope` (does the day's SER rest on
                              gate-type clusters only, pre-registration §6);
                              the /risk drawer derives it from its own SER
                              clusters (same rule, calSerScope in the page).

Part 12 ALERTS (in-app only — no e-mail / push / external service):
GET  /api/calendar/alerts              alert history (default: levels at/above
                                       [eventcal.alerts].min_level), newest first
GET  /api/calendar/alerts/count        unacknowledged count (the tab badge)
POST /api/calendar/alerts/{id}/ack     the one-time acknowledgement stamp
Part 13 ADMINISTRATION (local-only: 127.0.0.1, no auth system — every POST
refuses a non-loopback client):
GET  /api/calendar/admin/sources       provider list: health, last fetch, cadence,
                                       config-backed enabled switch, last verify
POST /api/calendar/admin/sources/{id}/enabled   toggle (config.toml + audit row)
POST /api/calendar/admin/sources/{id}/verify    queue a verify of one source
GET  /api/calendar/admin/conflicts     open conflicts, both sources side by side
GET  /api/calendar/admin/audit         the admin audit trail
POST /api/calendar/manual gains `action` (create|correct|confirm|cancel; default
auto = the pre-Part-13 behaviour) and returns `manual_override` (the official
value beside a manual correction); /events/{uid}/revisions returns it too.

Bands are display classifications only, never trading permissions.

The gate path is untouched: session mapping and coverage come from
backend/rules/events.py through backend/eventcal/service.py; nothing under
backend/rules/ changes and gate 13 + the v1 event tables remain the sole trade
arbiter.
"""
from __future__ import annotations

import datetime as dt
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from backend.db.session import get_db
from backend.eventcal import admin as cal_admin
from backend.eventcal import alerts as cal_alerts
from backend.eventcal import calibration_labels
from backend.eventcal import scoring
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
                             "risk_scoring": dict(service.RISK_SCORING_REF)}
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
    gate's session mapping, and the provisional/confirmed flags.  The `risk`
    field is a reference state (service.RISK_SCORING_REF): an event has no
    score of its own — its weight is part of the Scheduled Event Risk of a
    decision session, served by /api/calendar/risk."""
    try:
        return service.list_events(db, date_from=date_from, date_to=date_to,
                                   types=types, status=status)
    except service.EventQueryError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@router.get("/calendar/events/{event_uid}/revisions")
def calendar_event_revisions(event_uid: str, db: Session = Depends(get_db)):
    """The full append-only revision chain for one event (audit view).
    Additive `manual_override`: when the head is a manual correction of an
    event an official source asserted, both values side by side (else null)."""
    out = service.event_revisions(db, event_uid)
    if out is None:
        raise HTTPException(status_code=404, detail=f"unknown event_uid {event_uid!r}")
    out["manual_override"] = cal_admin.manual_vs_official(db, store.get_head(db, event_uid))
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
    horizon warnings and open cross-source conflicts.

    ADDITIVE keys (not part of service.feed_health, so C_health / scoring and
    gate 13 never see them): `data_quality_warnings` (vol_feature_history:
    the weekly verify's mismatch count — VOL_HISTORY_STALE_ROWS, a failed
    verify, or stored rows behind the input frontier; never auto-rewritten)
    and `vol_history` (its end, the input frontier, the last verify), and
    `v1_seed` (the v1 gate tables' seed-pipeline verification: V1_SEED_DRIFT,
    V1_SEED_PIPELINE_DRIFT, V1_SEED_NOT_DEPLOYED, V1_SEED_VERIFY_FAILED,
    V1_PIT_MIGRATION_MISSING also in data_quality_warnings; never auto-fixed)."""
    out = service.feed_health(db)
    try:
        from backend.history import jobs as history_jobs
        from backend.settings import get_settings
        info, warns = history_jobs.vol_history_health(db.get_bind(), get_settings().symbols.symbol)
    except Exception as exc:                               # never fail the health read
        info, warns = None, [{"warning": "VOL_HISTORY_HEALTH_UNAVAILABLE", "component": "vol_feature_history",
                              "message": f"vol history health could not be read: {type(exc).__name__}: {exc}"}]
    out["data_quality_warnings"] = warns
    out["vol_history"] = info
    # Stage 5: v1 seed-pipeline verification (eventcal/seed_verify.py) —
    # `v1_seed` (state, Stage-5 migration state, latest pass, its warnings);
    # drift / failure / migration-missing / not-deployed items also go into
    # data_quality_warnings ("never verified yet" stays in v1_seed only).
    try:
        from backend.eventcal import seed_verify
        v1_info, _v1_warns, v1_dq = seed_verify.health(db)
    except Exception as exc:                               # never fail the health read
        v1_info = None
        v1_dq = [{"warning": "V1_SEED_HEALTH_UNAVAILABLE", "component": "event_calendar_v1",
                  "message": f"v1 seed verification health could not be read: {type(exc).__name__}: {exc}"}]
    out["data_quality_warnings"] = warns + v1_dq
    out["v1_seed"] = v1_info
    return out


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
    action: str = Field("auto", description="auto (create or correct) | create | correct | confirm | cancel "
                                            "— recorded as the revision's user_action")

    @field_validator("basis_url", "announcement_url")
    @classmethod
    def _http_url_only(cls, v: Optional[str]) -> Optional[str]:
        """Both URLs are rendered as links: only http(s) — never javascript:/data: etc."""
        if v is None:
            return v
        if not v.lower().startswith(("https://", "http://")):
            raise ValueError("must be an http(s) URL (https:// or http://)")
        return v


def local_only(request: Request) -> None:
    """Part 13: no auth system exists, the server binds to 127.0.0.1 — any
    write from a non-loopback client is refused outright."""
    host = request.client.host if request.client else None
    if host not in cal_admin.LOOPBACK_HOSTS:
        raise HTTPException(status_code=403, detail=f"local-only endpoint: refused for client {host!r} "
                                                    "(the server is meant to bind 127.0.0.1)")


@router.post("/calendar/manual", dependencies=[Depends(local_only)])
def calendar_manual(body: ManualEventIn, db: Session = Depends(get_db)):
    """Manual event entry or correction.  Requires entered_by, basis_url and a
    note; writes a revision (first discovery or manual_correction) — never an
    in-place edit.  Returns the head and the revision just appended, plus
    `manual_override` (the official value beside a manual correction)."""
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
            uid_hint=body.uid_hint, backfilled=body.backfilled, action=body.action)
        db.commit()
    except store.TransitionError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc))
    except (manual_src.ManualEntryError, NormalizationError, store.StoreError, ValueError) as exc:
        db.rollback()
        raise HTTPException(status_code=422, detail=str(exc))
    revs = store.revisions_of(db, head.event_uid)
    return {"event": service.event_row(head, sessions=service.sessions_for_events(db, [head])),
            "revision": service.revision_row(revs[-1]),
            "manual_override": cal_admin.manual_vs_official(db, head)}


# ── Part 12: alerts (in-app only) ─────────────────────────────────────────────

def _level_arg(name: str, v: Optional[str]) -> Optional[str]:
    if v is None or not v.strip():
        return None
    try:
        return cal_alerts.normalise_level(v)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"{name}: {exc}")


@router.get("/calendar/alerts")
def calendar_alerts(
    min_level: Optional[str] = Query(None, description="INFO|WARN|CRITICAL; default [eventcal.alerts].min_level"),
    acknowledged: bool = Query(True, description="include acknowledged alerts (history)"),
    kinds: Optional[str] = Query(None, description="comma-separated alert kinds"),
    limit: int = Query(200, ge=1, le=1000),
    db: Session = Depends(get_db),
):
    """Alert history, newest first — every alert at/above the level (the
    configured notification level unless `min_level` is given)."""
    lv = _level_arg("min_level", min_level)
    ks = [k.strip() for k in kinds.split(",") if k.strip()] if kinds else None
    try:
        return cal_alerts.list_alerts(db, min_level=lv, include_acknowledged=acknowledged, kinds=ks, limit=limit)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@router.get("/calendar/alerts/count")
def calendar_alerts_count(min_level: Optional[str] = Query(None), db: Session = Depends(get_db)):
    """Unacknowledged alerts at/above the level — the tab badge."""
    return cal_alerts.unacknowledged_count(db, _level_arg("min_level", min_level))


@router.post("/calendar/alerts/{alert_id}/ack", dependencies=[Depends(local_only)])
def calendar_alert_ack(alert_id: int, db: Session = Depends(get_db)):
    """Set the alert's one-time acknowledged_at stamp (the only update the
    append-only alert table permits; a second ack keeps the first stamp)."""
    try:
        out = cal_alerts.acknowledge(db, alert_id)
        db.commit()
        return out
    except cal_alerts.AlertNotFound as exc:
        db.rollback()
        raise HTTPException(status_code=404, detail=str(exc))


# ── Part 13: administration (local-only) ──────────────────────────────────────

class SourceToggleIn(BaseModel):
    enabled: bool
    entered_by: str = Field(min_length=1, description="operator identity; stored manual:<name>")
    reason: str = Field(min_length=1, description="why (audit trail)")


class SourceVerifyIn(BaseModel):
    entered_by: str = Field(min_length=1)
    reason: str = Field(min_length=1)


@router.get("/calendar/admin/sources")
def calendar_admin_sources(db: Session = Depends(get_db)):
    """Provider / source list: health state, last fetch / success, cadence,
    the config-backed enabled switch, feeds, last per-source verify run."""
    return cal_admin.sources_admin(db)


@router.post("/calendar/admin/sources/{source_id}/enabled", dependencies=[Depends(local_only)])
def calendar_admin_toggle(source_id: str, body: SourceToggleIn, db: Session = Depends(get_db)):
    """Enable / disable one source: config.toml [eventcal] disabled_sources
    plus an audit row — never deletes or edits data."""
    try:
        return cal_admin.set_source_enabled(db, source_id, body.enabled, entered_by=body.entered_by,
                                            reason=body.reason)
    except LookupError as exc:
        db.rollback()
        raise HTTPException(status_code=404, detail=str(exc))
    except cal_admin.AdminError as exc:
        db.rollback()
        raise HTTPException(status_code=422, detail=str(exc))


@router.post("/calendar/admin/sources/{source_id}/verify", status_code=202, dependencies=[Depends(local_only)])
def calendar_admin_verify(source_id: str, body: SourceVerifyIn, db: Session = Depends(get_db)):
    """Queue the verify job for one source on the scheduler's thread pool
    (never blocks the API); the run lands in eventcal_job_run_v2."""
    try:
        return cal_admin.queue_verify_source(db, source_id, entered_by=body.entered_by, reason=body.reason)
    except cal_admin.DecisionWindowBusy as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail={"error": str(exc), "deferred_until": exc.until.isoformat()})
    except LookupError as exc:
        db.rollback()
        raise HTTPException(status_code=404, detail=str(exc))
    except cal_admin.AdminError as exc:
        db.rollback()
        raise HTTPException(status_code=422, detail=str(exc))


@router.get("/calendar/admin/conflicts")
def calendar_admin_conflicts(db: Session = Depends(get_db)):
    """Every open provider conflict with both sources' asserting revisions
    side by side."""
    return cal_admin.conflicts_admin(db)


@router.get("/calendar/admin/audit")
def calendar_admin_audit(limit: int = Query(100, ge=1, le=1000), db: Session = Depends(get_db)):
    """The admin audit trail (source toggles, verify requests), newest first.
    Manual event actions are revisions: see /events/{uid}/revisions."""
    return {"audit": cal_admin.audit_log(db, limit), "note": cal_admin.LOCAL_ONLY_NOTE}


# ── /api/calendar/risk (Stage 4, PROVISIONAL) ─────────────────────────────────
#
# The route only parses, validates and lays out: every number comes from
# backend/eventcal/scoring.py (SER, composite, horizons, Tail Risk state),
# confidence.py (CC) and fragility.py (SV).  Bands are display
# classifications only — gate 13 (rules/evaluate.py, carried verbatim by
# scoring.gate13_verdicts) stays the sole trade arbiter.

RISK_RANGE_MAX_DAYS = 62
HORIZON_NAMES = ("selected_day", "next_session", "next_3_sessions", "next_5_sessions", "next_10_sessions",
                 "next_14_calendar_days", "holding_period")
PERMISSION_NOTE = ("gate 13 (event_risk) only: ALLOW means the event gate passes at this session's 15:00 IST "
                   "decision; the other gates still decide. The composite band never grants or withholds "
                   "permission.")


def _parse_day(name: str, value: str) -> dt.date:
    try:
        d = dt.date.fromisoformat(value)
    except ValueError:
        raise HTTPException(status_code=422, detail=f"{name}: not an ISO date: {value!r}")
    if not COVERAGE_DATE_MIN <= d <= COVERAGE_DATE_MAX:
        raise HTTPException(status_code=422, detail=f"{name}: {value} outside {COVERAGE_DATE_MIN}..{COVERAGE_DATE_MAX}")
    return d


def _profile_arg(profile: Optional[str]) -> Optional[str]:
    """RELAXED|BALANCED|STRICT (any case, or the *_P1 id) | all → scoring's own
    profile resolution; an unknown profile is a 422, never a silent 'all'."""
    if profile is None or profile.strip().lower() in ("", "all"):
        return None
    try:
        scoring._profile_ids(profile)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"profile: {exc}")
    return profile


def _horizons_arg(horizons: Optional[str]) -> Optional[list[str]]:
    """None → every horizon; 'none' → no horizon outlook; else a comma list."""
    if horizons is None or horizons.strip().lower() in ("", "all"):
        return list(HORIZON_NAMES)
    if horizons.strip().lower() == "none":
        return []
    names = [h.strip() for h in horizons.split(",") if h.strip()]
    bad = [h for h in names if h not in HORIZON_NAMES]
    if bad:
        raise HTTPException(status_code=422, detail=f"horizons: unknown {bad}; one of {list(HORIZON_NAMES)}, "
                                                    f"'all' or 'none'")
    return names


def _permission(g13: dict) -> dict:
    """The gate's own outcome state, named for display: passed → ALLOW,
    failed/unavailable → BLOCK (unavailable is REJECTED_EVENT_RISK, A5), any
    other state verbatim (DISABLED, NOT_EVALUATED, or absent → UNAVAILABLE)."""
    st = g13.get("state")
    perm = {"passed": "ALLOW", "failed": "BLOCK", "unavailable": "BLOCK"}.get(st, (st or "UNAVAILABLE").upper())
    return {"permission": perm, "gate_state": st, "gate_status": g13.get("status"),
            "reasons": list(g13.get("reasons") or ([] if st else [g13.get("verdict", "gate 13 not evaluated")])),
            "verdict": g13.get("verdict"), "window_sessions": g13.get("window_sessions"),
            "rule_id": g13.get("rule_id"), "version": g13.get("version")}


@router.get("/calendar/risk")
def calendar_risk(
    date: Optional[str] = Query(None, description="decision date (ISO); default: the next decision session "
                                                  "(the /upcoming and /coverage rule)"),
    profile: Optional[str] = Query(None, description="RELAXED|BALANCED|STRICT|all (default all)"),
    horizons: Optional[str] = Query(None, description="comma list of horizon names, 'all' (default) or 'none'"),
    db: Session = Depends(get_db),
):
    """Stage 4 (PROVISIONAL): Scheduled Event Risk, Surprise Vulnerability,
    Tail Risk (registry state only, never a number), Calendar Confidence per
    profile, the composite per profile (methodology §8 override order with
    the display-band amendment), the gate-13 verdict per profile, and the
    horizon outlook — every number paired with its state and the PROVISIONAL
    label.  Calendar Confidence too low → composite RISK_ASSESSMENT_INCOMPLETE
    (HTTP 200, spec §3)."""
    on_date = _parse_day("date", date) if date is not None else None
    prof = _profile_arg(profile)
    want = _horizons_arg(horizons)
    out = scoring.risk_report(db, on_date, profile=prof)
    out["permissions"] = {pid: {"profile_id": pid, **_permission(c.get("gate_13") or {}),
                                "composite_state": c.get("state"), "composite_display": c.get("display"),
                                "note": PERMISSION_NOTE}
                          for pid, c in out["composite"].items()}
    hz = out.get("horizons") or {}
    if "state" in hz and hz.get("state") != "OK" and "selected_day" not in hz:
        out["horizons"] = hz                               # UNAVAILABLE as a whole: keep the reason
    else:
        out["horizons"] = {k: v for k, v in hz.items() if k in want}
    out["horizons_requested"] = want
    return out


@router.get("/calendar/calibration")
def calendar_calibration(db: Session = Depends(get_db)):
    """Stage 6 (docs/EVENTCAL_PREREGISTRATION.md §6-§7): per indicator (SER,
    SV, COMPOSITE, CC) the label of its latest eventcal_calibration_v1 row via
    calibration_contracts.label_for — VALIDATED only while the row's
    pre-registration and constants hashes match the live ones — with every
    criterion's observed vs required numbers.  No table / no rows → every
    label PROVISIONAL.  Rule 1b (both tiers) is always PROVISIONAL."""
    return calibration_labels.calibration_status(db)


def _day_state(comps: dict) -> str:
    """Worst display state over the requested profiles (never OK when any
    profile is incomplete or unknown)."""
    states = [c.get("state") for c in comps.values()]
    for s in ("RISK_ASSESSMENT_INCOMPLETE", "UNKNOWN"):
        if s in states:
            return s
    return "OK" if states and all(s == "OK" for s in states) else "UNKNOWN"


def _compact_day(db: Session, day: dt.date, pids: list[str], tr: dict,
                 inputs: Optional[scoring.Inputs] = None, sv_fn=None) -> dict:
    """One /risk/range row through the same scoring functions /risk uses
    (scoring.build_context → daily_ser, surprise_vulnerability_component,
    calendar_confidence, holding_summary, composite).  `inputs` is the
    request's shared reads (calendar, sessions, revisions, fetch log, feed
    health — read once per range); None reads them for this day alone, with
    identical results.  The gate-13 verdict and the other horizons are
    /risk-only; the holding period rides along because the composite's
    never-hide-critical rule 1b needs it."""
    inputs = inputs if inputs is not None else scoring.Inputs(db)
    ss = inputs.sessions(day + dt.timedelta(days=service.GATE_SESSION_HORIZON_DAYS))
    D = service.gate_decision_session(day, ss) or service.decision_session_for(day)   # = service.coverage's rule
    if D != day:
        return {"date": day.isoformat(), "state": "NO_SESSION", "decision_session": D.isoformat(),
                "label": scoring.LABEL, "ser": None, "ser_band": None, "sv": None, "sv_band": None,
                "cc": {}, "composite_by_profile": {},
                "reason": f"not a decision session: the next decision session is {D.isoformat()}"}
    ctx = scoring.build_context(db, day, inputs=inputs)
    ser = scoring.daily_ser(ctx, ctx.decision_session)
    sv = scoring.surprise_vulnerability_component(db, ctx.decision_session, sv_fn)
    cc_all = scoring.calendar_confidence(db, ctx)
    hold = scoring.holding_summary(db, ctx)
    not_eval = {"state": None, "verdict": "not evaluated in /risk/range — see /api/calendar/risk?date="
                                          + day.isoformat()}
    comps = {pid: scoring.composite(ser, sv, cc_all[pid], not_eval, tr, profile_id=pid, coverage=ctx.coverage,
                                    holding=hold)
             for pid in pids}
    top = ser.get("events") or []
    return {
        "date": day.isoformat(), "decision_session": ctx.decision_session.isoformat(), "label": scoring.LABEL,
        "calibration_scope": calibration_labels.ser_day_scope(ser),
        "state": _day_state(comps),
        "ser": ser.get("score"), "ser_band": ser.get("band"), "ser_state": ser.get("state"),
        "ser_lower_bound": ser.get("score_lower_bound"), "ser_band_floor": ser.get("band_floor"),
        "ser_top_event": ({"event_type": top[0]["event_type"], "title": top[0]["title"],
                           "impact_session": top[0]["impact_session"], "offset": top[0]["offset"],
                           "w": top[0]["w"]} if top else None),
        "ser_reasons": list(ser.get("reasons") or []),
        "sv": sv.get("score"), "sv_band": sv.get("band"), "sv_state": sv.get("state"),
        "sv_reason": (sv.get("reasons") or [None])[0],
        "cc": {pid: {"score": cc_all[pid].get("score"), "band": cc_all[pid].get("band"),
                     "state": "OK" if cc_all[pid].get("score") is not None else "UNKNOWN"} for pid in pids},
        "holding_period_extreme": scoring.holding_extreme(hold),
        "hold_extreme": scoring.hold_extreme_marker(hold),     # rule 1b(ii): the heatmap's corner marker
        "composite_by_profile": {pid: {k: c.get(k) for k in ("state", "score", "band", "band_floor",
                                                               "score_lower_bound", "display", "rule_fired",
                                                               "green_eligible", "green_blockers",
                                                               "extreme_component", "holding_period_extreme",
                                                               "hold_extreme", "label")}
                                 for pid, c in comps.items()},
    }


@router.get("/calendar/risk/range")
def calendar_risk_range(
    date_from: str = Query(..., alias="from", description="ISO date, inclusive"),
    date_to: str = Query(..., alias="to", description=f"ISO date, inclusive; at most {RISK_RANGE_MAX_DAYS} days"),
    profile: Optional[str] = Query(None, description="RELAXED|BALANCED|STRICT|all (default all)"),
    db: Session = Depends(get_db),
):
    """Compact per-day rows for the month grid: {date, ser, ser_band, sv,
    sv_band, cc, composite_by_profile, state}.  A day that is not a decision
    session is state NO_SESSION (no score, no band).  A day whose evaluation
    fails is state UNAVAILABLE with the reason — the other days still render."""
    a, b = _parse_day("from", date_from), _parse_day("to", date_to)
    if b < a:
        raise HTTPException(status_code=422, detail=f"to ({b}) is before from ({a})")
    n = (b - a).days + 1
    if n > RISK_RANGE_MAX_DAYS:
        raise HTTPException(status_code=422, detail=f"range of {n} days exceeds the {RISK_RANGE_MAX_DAYS}-day maximum")
    pids = scoring._profile_ids(_profile_arg(profile))
    tr = scoring.tail_risk(db, a)
    # MEDIUM-3: calendar, sessions, revisions, fetch log and feed health are read
    # ONCE for the whole range (a weekend day rolls at most a few days forward)
    inputs = scoring.Inputs(db, through=b + dt.timedelta(days=service.GATE_SESSION_HORIZON_DAYS + 10))
    sv_fn = inputs.sv_fn(b)                                # feature / VIX series + RV context read once
    rows = []
    for i in range(n):
        day = a + dt.timedelta(days=i)
        try:
            rows.append(_compact_day(db, day, pids, tr, inputs, sv_fn))
        except Exception as exc:                           # one bad day never blanks the grid
            db.rollback()
            rows.append({"date": day.isoformat(), "state": "UNAVAILABLE", "label": scoring.LABEL,
                         "ser": None, "ser_band": None, "sv": None, "sv_band": None, "cc": {},
                         "composite_by_profile": {}, "reason": f"{type(exc).__name__}: {exc}"})
    return {
        "from": a.isoformat(), "to": b.isoformat(), "days": n, "max_days": RISK_RANGE_MAX_DAYS,
        "label": scoring.LABEL, "bands": scoring.band_table(), "band_note": scoring.BAND_NOTE,
        "states": list(scoring.DISPLAY_STATES) + ["NO_SESSION"],
        "profiles": {pid: service.profile_windows()[pid] for pid in pids},
        "tail_risk": {"state": tr.get("state"), "display": tr.get("display"), "value": None},
        "rows": rows,
        "detail_endpoint": "/api/calendar/risk?date=<date>",
        "note": ("compact rows for the grid; the component breakdown, explanations, gate-13 verdicts and the "
                 "horizon outlook are per decision at /api/calendar/risk"),
    }
