"""
tests/test_trading_calendar.py — upcoming Trading Calendar projection + endpoint.

All tests run offline (SQLite in-memory, no live feed, no network).
Covers: weekday derivation from listed expiries, the NSE holiday shift in the
projected ladder, DTE arithmetic (must mirror the evaluator's select_expiry),
eligible/ineligible classification, the 45-day horizon, the
calendar_unverified flag, and an endpoint smoke test on a seeded DB.
"""
from __future__ import annotations

import datetime as dt
from datetime import date

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from backend.db.models import Base, ChainSnapshot
from backend.db.session import get_db
from backend.feed.calendar import is_trading_day
from backend.feed.expiry_projection import (
    CALENDAR_VERIFIED_THROUGH,
    MEASURED_CONSTANTS,
    PROVENANCE,
    build_upcoming_calendar,
    derive_expiry_weekday,
    dte_rule,
    listed_future_expiries,
    project_weekly_expiries,
)
from backend.rules.evaluate import select_expiry

# The exchange's own NIFTY list as captured in the live DB's 2026-11-13 tick
# (calendar DTEs 4, 10, 18, 25, 32, 46 from that session).
LISTED_2026_11_13 = [
    date(2026, 11, 17),  # Tue
    date(2026, 11, 23),  # Mon — 24 Nov (Tue) is Gurunanak Jayanti
    date(2026, 12, 1),   # Tue
    date(2026, 12, 8),   # Tue
    date(2026, 12, 15),  # Tue
    date(2026, 12, 29),  # Tue
]


# ── weekday derivation ────────────────────────────────────────────────────────

def test_weekday_derived_from_listed_mode_not_hardcoded():
    # 5 Tuesdays + 1 holiday-shifted Monday → Tuesday (1)
    assert derive_expiry_weekday(LISTED_2026_11_13) == 1


def test_weekday_derivation_survives_many_shifts():
    # Even 2 shifted Mondays against 3 Tuesdays → Tuesday
    listed = [date(2026, 11, 23), date(2026, 11, 9),      # Mondays (shifted)
              date(2026, 12, 1), date(2026, 12, 8), date(2026, 12, 15)]
    assert derive_expiry_weekday(listed) == 1


def test_weekday_derivation_follows_a_regime_change():
    # All-Thursday list (the pre-Sep-2025 era) must give Thursday, proving
    # nothing is hardcoded to Tuesday.
    listed = [date(2025, 7, 3), date(2025, 7, 10), date(2025, 7, 17)]
    assert derive_expiry_weekday(listed) == 3


def test_weekday_derivation_empty():
    assert derive_expiry_weekday([]) is None


def test_weekday_tie_goes_to_latest_listed():
    listed = [date(2026, 11, 23), date(2026, 12, 1)]  # one Mon, one Tue
    assert derive_expiry_weekday(listed) == 1          # 12-01 (Tue) is later


# ── projected ladder: holiday shift ───────────────────────────────────────────

def test_projection_shifts_holiday_tuesday_to_previous_trading_day():
    # Nominal Tue 2026-11-10 is Diwali Balipratipada → previous trading day
    # is Mon 2026-11-09.
    out = project_weekly_expiries(1, date(2026, 11, 4), date(2026, 11, 12))
    assert out == [date(2026, 11, 9)]


def test_projection_shifts_2026_11_24_to_11_23():
    out = project_weekly_expiries(1, date(2026, 11, 18), date(2026, 11, 25))
    assert out == [date(2026, 11, 23)]


def test_projection_plain_weeks_land_on_weekday():
    out = project_weekly_expiries(1, date(2026, 12, 2), date(2026, 12, 16))
    assert out == [date(2026, 12, 8), date(2026, 12, 15)]
    assert all(e.weekday() == 1 for e in out)


def test_projection_excludes_known_listed_dates():
    out = project_weekly_expiries(
        1, date(2026, 12, 2), date(2026, 12, 16), known=[date(2026, 12, 8)]
    )
    assert out == [date(2026, 12, 15)]


def test_projection_results_are_trading_days():
    out = project_weekly_expiries(1, date(2026, 11, 1), date(2027, 1, 31))
    assert out and all(is_trading_day(e) for e in out)


# ── DTE arithmetic mirrors the evaluator's dte gate ───────────────────────────

def test_dte_rule_is_the_registered_band():
    r = dte_rule()
    assert r.window_min_days == 11
    assert r.window_max_days == 17
    assert r.target_calendar_days == 14
    assert r.day_count == "calendar_days_from_decision_date"


def test_candidate_matches_select_expiry_everywhere():
    cal = build_upcoming_calendar(date(2026, 11, 13), 45, LISTED_2026_11_13)
    ladder = sorted(
        set(LISTED_2026_11_13)
        | {date.fromisoformat(e) for e in cal["projected_expiries"]}
    )
    rule = dte_rule()
    for s in cal["sessions"]:
        d = date.fromisoformat(s["date"])
        ch = select_expiry(d, ladder, rule)
        if ch.expiry is None:
            assert s["candidate"] is None and s["eligible"] is False
        else:
            assert s["candidate"] is not None and s["eligible"] is True
            assert s["candidate"]["expiry"] == ch.expiry.isoformat()
            assert s["candidate"]["dte"] == ch.dte == (ch.expiry - d).days


def test_dte_values_are_calendar_days():
    cal = build_upcoming_calendar(date(2026, 11, 13), 45, LISTED_2026_11_13)
    for s in cal["sessions"]:
        d = date.fromisoformat(s["date"])
        for row in s["dtes"]:
            assert row["dte"] == (date.fromisoformat(row["expiry"]) - d).days
            assert 11 <= row["dte"] <= 17


# ── eligible / ineligible classification ──────────────────────────────────────

def test_2026_11_13_is_ineligible_and_11_16_is_eligible():
    cal = build_upcoming_calendar(date(2026, 11, 13), 10, LISTED_2026_11_13)
    by = {s["date"]: s for s in cal["sessions"]}
    # Fri 13 Nov: listed DTEs are 4, 10, 18, … — none in [11, 17] (the live miss)
    assert by["2026-11-13"]["eligible"] is False
    assert by["2026-11-13"]["candidate"] is None
    assert by["2026-11-13"]["dtes"] == []
    # Mon 16 Nov: 2026-11-23 sits at 7? no — (23-16)=7; 2026-12-01 at 15 → eligible
    assert by["2026-11-16"]["eligible"] is True
    assert by["2026-11-16"]["candidate"]["expiry"] == "2026-12-01"
    assert by["2026-11-16"]["candidate"]["dte"] == 15


def test_sessions_skip_weekends_and_holidays():
    cal = build_upcoming_calendar(date(2026, 11, 13), 45, LISTED_2026_11_13)
    dates = [date.fromisoformat(s["date"]) for s in cal["sessions"]]
    assert all(is_trading_day(d) for d in dates)
    assert date(2026, 11, 14) not in dates   # Saturday
    assert date(2026, 11, 15) not in dates   # Sunday
    assert date(2026, 11, 24) not in dates   # Gurunanak Jayanti
    assert date(2026, 12, 25) not in dates   # Christmas


def test_candidate_beyond_listed_horizon_is_projected():
    cal = build_upcoming_calendar(date(2026, 11, 13), 45, LISTED_2026_11_13)
    # Sessions late in the horizon need expiries past 2026-12-29 (the last
    # listed), which must come from the projected ladder and be flagged.
    late = [s for s in cal["sessions"]
            if s["candidate"] and s["candidate"]["expiry"] > "2026-12-29"]
    assert late, "horizon should need projected expiries"
    assert all(s["candidate"]["projected"] is True for s in late)
    # A candidate that IS a listed date is never flagged projected.
    listed_iso = {e.isoformat() for e in LISTED_2026_11_13}
    on_listed = [s for s in cal["sessions"]
                 if s["candidate"] and s["candidate"]["expiry"] in listed_iso]
    assert on_listed and all(s["candidate"]["projected"] is False for s in on_listed)


def test_unlisted_weekly_inside_listed_horizon_is_projected():
    # NSE lists only ~4 weeklies ahead: on 2026-11-13 the ladder jumps
    # 2026-12-15 -> 2026-12-29, so the 2026-12-22 weekly is missing although
    # it lies INSIDE [min(listed), max(listed)].  The projection must fill it
    # (flagged projected) or sessions around 2026-12-05..11 would wrongly
    # show as ineligible (review finding HIGH, 2026-11-13).
    cal = build_upcoming_calendar(date(2026, 11, 13), 45, LISTED_2026_11_13)
    assert "2026-12-22" in cal["projected_expiries"]
    gap = [s for s in cal["sessions"] if "2026-12-05" <= s["date"] <= "2026-12-11"]
    assert gap and all(s["eligible"] for s in gap)
    assert all(s["candidate"]["expiry"] == "2026-12-22" and
               s["candidate"]["projected"] is True for s in gap)


def test_projection_never_duplicates_a_listed_week():
    # 2026-11-23 (Monday, holiday-shifted from Tue 2026-11-24) is listed; the
    # projection must not add a phantom expiry in that ISO week.
    cal = build_upcoming_calendar(date(2026, 11, 13), 45, LISTED_2026_11_13)
    wk = date(2026, 11, 23).isocalendar()[:2]
    dup = [e for e in cal["projected_expiries"]
           if date.fromisoformat(e).isocalendar()[:2] == wk]
    assert dup == []


# ── 45-day horizon ────────────────────────────────────────────────────────────

def test_horizon_is_45_calendar_days_inclusive():
    start = date(2026, 11, 13)
    cal = build_upcoming_calendar(start, 45, LISTED_2026_11_13)
    assert cal["start"] == "2026-11-13"
    assert cal["end"] == (start + dt.timedelta(days=44)).isoformat() == "2026-12-27"
    dates = [date.fromisoformat(s["date"]) for s in cal["sessions"]]
    assert min(dates) >= start
    assert max(dates) <= start + dt.timedelta(days=44)
    # every trading day inside the window appears exactly once
    expect = [start + dt.timedelta(days=i) for i in range(45)]
    expect = [d for d in expect if is_trading_day(d)]
    assert dates == expect


def test_last_session_still_sees_full_dte_window():
    # The ladder must extend window_max past the horizon end, so the final
    # session is not spuriously ineligible.
    cal = build_upcoming_calendar(date(2026, 11, 13), 45, LISTED_2026_11_13)
    last = cal["sessions"][-1]
    assert last["eligible"] is True


# ── calendar_unverified beyond the reconciled holiday list ────────────────────

def test_calendar_unverified_flag():
    start = date(2026, 12, 20)
    cal = build_upcoming_calendar(start, 30, [])  # fallback weekday unused is fine
    for s in cal["sessions"]:
        d = date.fromisoformat(s["date"])
        assert s["calendar_unverified"] is (d > CALENDAR_VERIFIED_THROUGH)
    flagged = [s for s in cal["sessions"] if s["calendar_unverified"]]
    assert flagged, "sessions in 2027 must be flagged"


def test_no_listed_and_no_fallback_projects_nothing():
    cal = build_upcoming_calendar(date(2026, 11, 13), 45, [], fallback_weekday=None)
    assert cal["projected_expiries"] == []
    assert cal["expiry_weekday"] is None
    assert all(not s["eligible"] for s in cal["sessions"])


# ── listed_future_expiries: latest tick only, DISTINCT, future only ──────────

@pytest.fixture()
def db_session():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    with Session(bind=engine) as s:
        yield s


def _snap(db, expiry: str, ts_ist: str, status: str = "ok", symbol: str = "NIFTY"):
    db.add(ChainSnapshot(
        ts_utc=ts_ist.replace("+05:30", "") + "Z" + expiry,  # unique per (expiry, ts)
        ts_ist=ts_ist, symbol=symbol, expiry=expiry, spot=26000.0, status=status,
    ))
    db.commit()


def test_listed_future_expiries_latest_tick_only(db_session):
    # stale tick carries an expiry the exchange later corrected (2026-11-10)
    _snap(db_session, "2026-11-10", "2026-11-01T15:24:00+05:30")
    for e in ["2026-11-17", "2026-11-23", "2026-12-01"]:
        _snap(db_session, e, "2026-11-13T15:24:49+05:30")
    _snap(db_session, "2026-12-29", "2026-11-13T15:24:59+05:30")   # same tick
    _snap(db_session, "2026-12-01", "2026-11-13T15:10:00+05:30")   # duplicate, same tick
    _snap(db_session, "2026-11-03", "2026-11-13T15:24:49+05:30")   # already expired
    _snap(db_session, "2027-01-05", "2026-11-13T15:24:50+05:30", status="failed")
    out = listed_future_expiries(db_session, "NIFTY", date(2026, 11, 13))
    assert out == [date(2026, 11, 17), date(2026, 11, 23),
                   date(2026, 12, 1), date(2026, 12, 29)]


def test_listed_future_expiries_empty_db(db_session):
    assert listed_future_expiries(db_session, "NIFTY", date(2026, 11, 13)) == []


# ── endpoint smoke test ───────────────────────────────────────────────────────

@pytest.fixture()
def client(db_session):
    from fastapi import FastAPI
    # Stage 3: the handler moved verbatim into routes/calendar.py (G-tab
    # absorption, spec §5); same path, same shape — this suite pins it.
    from backend.api.routes import calendar as trading_calendar_routes

    app = FastAPI()
    app.include_router(trading_calendar_routes.router, prefix="/api")

    def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as c:
        yield c


def test_endpoint_smoke(client, db_session):
    for e in ["2026-11-17", "2026-11-23", "2026-12-01", "2026-12-08",
              "2026-12-15", "2026-12-29"]:
        _snap(db_session, e, "2026-11-13T15:24:49+05:30")
    r = client.get("/api/calendar/upcoming?days=45")
    assert r.status_code == 200
    d = r.json()
    assert d["symbol"] == "NIFTY"
    assert d["days"] == 45
    assert d["provenance"] == PROVENANCE
    assert "generated_at_ist" in d
    s = d["summary"]
    assert s["dte_eligible_days_per_month"] == MEASURED_CONSTANTS["dte_eligible_days_per_month"] == 20.9
    assert s["iv_pass_given_dte"] == {"relaxed": 0.21, "balanced": 0.161, "strict": 0.12}
    assert set(s["expected_entries_per_month"]) == {"relaxed", "balanced", "strict"}
    assert s["source"] == "measured 2026-11-13"
    assert isinstance(d["sessions"], list) and d["sessions"]
    row = d["sessions"][0]
    assert set(row) >= {"date", "weekday", "dtes", "candidate", "eligible",
                        "calendar_unverified"}
    # the endpoint starts at/after today, never in the past
    today = dt.datetime.now(dt.timezone(dt.timedelta(hours=5, minutes=30))).date()
    assert date.fromisoformat(d["start"]) >= today
    assert len(d["sessions"]) == s["sessions_in_horizon"]
    assert s["eligible_sessions_in_horizon"] == sum(
        1 for x in d["sessions"] if x["eligible"])


def test_endpoint_days_bounds(client):
    assert client.get("/api/calendar/upcoming?days=0").status_code == 422
    assert client.get("/api/calendar/upcoming?days=121").status_code == 422
    assert client.get("/api/calendar/upcoming?days=7").status_code == 200
