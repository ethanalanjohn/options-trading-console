"""
tests/test_eventcal_api.py — Stage-3/4 API acceptance
(CALENDAR_EVENT_RISK_SPECIFICATION.md §7 Stages 3–4, §3 endpoint table).

Covers, all offline (fixtures only, zero network):
  (a) PROPERTY — /api/calendar/coverage equals the GATE's own answer, built by
      the gate's code path independently of service.py: a real
      rules/experiment.LiveProvider on the module DB, its _session_list(D+60)
      (exactly what LiveProvider.prepare passes), its calendar and its
      _decision_ts, through cal.window_input(...).covered_through_offset — over
      50 random gate decision sessions plus fixed edge cases (the module DB
      carries the live DB's v1 rows and NIFTY bhavcopy trade dates,
      tests/fixtures/eventcal_gate_extract.json);
  (b) CONTRACT — the new /api/calendar/upcoming response is a superset of the
      old G-tab shape: every old key present with the same types/values for a
      fixed input (the old handler's assembly is FROZEN into this file);
  (d) an event with event_ts at 18:00 IST maps to the NEXT session exactly as
      the gate's event_session() does;
plus endpoint smoke tests on a temp DB seeded from the Stage-2 fixtures via
the CLI's --offline-fixtures path, and a manual-POST audit-trail test.
The CLI's printed per-feed summary is pinned to the Stage-2 parser goldens
(first run all new, rerun all unchanged, zero revisions), and an event_hits
failure is shown to leave every expiry-ladder key intact (spec §5.3).

Hard rules pinned here: Stage-4 scores live ONLY in /api/calendar/risk and
/api/calendar/risk/range — every risk-shaped field of the other endpoints is
the reference state service.RISK_SCORING_REF, never a number; inside /risk
every score is paired with its state and the PROVISIONAL label; UNKNOWN/absence
is never rendered as LOW/OK.  Stage-4 (c): with all three S7 models REJECTED
the Tail Risk tile — rendered by the page's own code from the real /risk
payload — reads "Research-only — evaluated and rejected" with no number.
"""
from __future__ import annotations

import datetime as dt
import json
import pathlib
import random
from datetime import date
from typing import Optional

import pytest
import pytz
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session, sessionmaker

from backend.db.models import Base, ChainSnapshot
from backend.db.session import get_db
from backend.eventcal import service
from backend.eventcal.models import EventFetchLogV2, EventSourceV2, EventV2, ensure_eventcal_triggers
from backend.feed.calendar import is_trading_day
from backend.feed.expiry_projection import (
    MEASURED_CONSTANTS,
    PROVENANCE,
    build_upcoming_calendar,
    listed_future_expiries,
)
from backend.rules import events as EV
from scripts import eventcal_ingest

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
IST_TZ = pytz.timezone("Asia/Kolkata")

# the exchange's NIFTY list as captured in the live DB's 2026-11-13 tick
LISTED = ["2026-11-17", "2026-11-23", "2026-12-01", "2026-12-08", "2026-12-15", "2026-12-29"]

# read-only extract of the live DB: v1 calendar rows + NIFTY session dates
EXTRACT = json.loads((pathlib.Path(__file__).parent / "fixtures" / "eventcal_gate_extract.json").read_text())


def _seed_gate_extract(eng) -> None:
    """The live DB's real v1 rows, and one listing-only fo_bhavcopy_row per
    NIFTY trade date (dates only — the gate's session list reads DISTINCT
    trade_date; no price is used anywhere here)."""
    with eng.begin() as c:
        for table, rows in (("event_calendar_v1", EXTRACT["event_calendar_v1"]),
                            ("event_schedule_doc_v1", EXTRACT["event_schedule_doc_v1"])):
            cols = list(rows[0])
            c.execute(text(f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join(':' + k for k in cols)})"),
                      rows)
        c.execute(text(
            "INSERT INTO fo_bhavcopy_row (trade_date, symbol, instrument, expiry, strike, opt_type, traded, "
            "source_format, source_file, ingested_at) VALUES (:d, 'NIFTY', 'OPTIDX', :d, 0.0, 'CE', 0, "
            "'udiff', 'eventcal_gate_extract.json', 'x')"),
            [{"d": d} for d in EXTRACT["nifty_bhavcopy_trade_dates"]])


# ── one module DB: v1 gate rows + session dates + chain snapshots + CLI ingest ─

@pytest.fixture(scope="module")
def db_path(tmp_path_factory):
    import backend.rules.models  # noqa: F401  (rule tables, so the gate's LiveProvider can be built on it)
    p = tmp_path_factory.mktemp("eventcal_api") / "api.db"
    eng = create_engine(f"sqlite:///{p}")
    Base.metadata.create_all(eng)                  # v1 calendar + chain_snapshot + event_v2 family
    ensure_eventcal_triggers(eng)
    _seed_gate_extract(eng)
    with Session(bind=eng) as s:
        assert EV.calendar_from_db(s).fingerprint()["sha256"] == EXTRACT["calendar_fingerprint_sha256"]
        for e in LISTED:
            s.add(ChainSnapshot(ts_utc="2026-11-13T09:54:49Z" + e,     # unique per (expiry, tick)
                                ts_ist="2026-11-13T15:24:49+05:30",
                                symbol="NIFTY", expiry=e, spot=26000.0, status="ok"))
        s.commit()
    eng.dispose()
    # the deploy step: Stage-2 fixtures through store.ingest via the CLI
    rc = eventcal_ingest.main(["--db", str(p), "--offline-fixtures"])
    assert rc == 0
    return p


@pytest.fixture(scope="module")
def engine(db_path):
    eng = create_engine(f"sqlite:///{db_path}")
    yield eng
    eng.dispose()


@pytest.fixture()
def db(engine):
    with Session(bind=engine) as s:
        yield s


@pytest.fixture()
def client(engine):
    from backend.api.routes import calendar as calendar_routes
    app = FastAPI()
    app.include_router(calendar_routes.router, prefix="/api")
    SessionLocal = sessionmaker(bind=engine)

    def override_get_db():
        s = SessionLocal()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as c:
        yield c


# ── (a) PROPERTY: /coverage == the GATE's answer, from the gate's code path ──

@pytest.fixture(scope="module")
def gate(engine):
    """The gate itself: a real LiveProvider (latest primary rule version) on
    the module DB.  Its session list, calendar and decision instant are the
    gate's own — nothing here touches backend/eventcal/service.py."""
    from backend.rules import experiment as X
    from backend.rules import registry
    v = max(r.version for r in registry.RULE_VERSIONS if r.kind == "primary")
    rv = registry.get_rule("IRON_CONDOR_V1_BALANCED", v)
    with Session(bind=engine) as s:
        prov = X.LiveProvider(engine, s, rv.template)
    return X, rv, prov


def _gate_answer(gate, D: date):
    """(dts, gate session list, EventWindowInput) exactly as LiveProvider.prepare
    builds the event input for decision session D."""
    X, rv, prov = gate
    dts = X._decision_ts(rv.template, D)
    sessions = prov._session_list(D + dt.timedelta(days=60))
    return dts, sessions, prov.cal.window_input(dts, sessions, prov.max_n)


def _gate_decision_sessions(gate) -> list[date]:
    X, _rv, prov = gate
    return [d for d in prov._session_list(date(2026, 12, 31))
            if d >= date(2021, 2, 15) and X.special_session(d) is None]


def _assert_coverage_is_gate(client, gate, D: date, *, query: Optional[date] = None) -> dict:
    r = client.get(f"/api/calendar/coverage?date={(query or D).isoformat()}")
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["decision_session"] == D.isoformat(), (query, D, j["decision_session"])
    dts, ss, gw = _gate_answer(gate, D)
    assert j["decision_ts_ist"] == dts.isoformat(timespec="seconds")
    # the headline number IS the gate's number
    assert j["covered_through_offset"] == gw.covered_through_offset, (D, j["reason"], gw.unavailable_reason)
    assert j["calendar_available"] == gw.calendar_available
    # the offset → session map is the gate's own list, never extended past its end
    i = ss.index(D)
    assert j["sessions"] == {str(k): ss[i + k].isoformat() for k in range(0, service.MAX_OFFSET + 1)
                             if i + k < len(ss)}, D
    cal = gate[2].cal
    per_type = {row["event_type"]: row for row in j["per_type"]}
    assert set(per_type) == set(cal.required)
    for t in cal.required:
        offs = per_type[t]["offsets"]
        assert [o["session"] for o in offs] == [ss[i + k].isoformat() for k in range(len(offs))], (D, t)
        assert len(offs) == min(service.MAX_OFFSET + 1, len(ss) - i)
    # the joint answer is the worst per-type contiguous answer
    assert j["covered_through_offset"] == min(per_type[t]["covered_through_offset"] for t in cal.required)
    return j


def test_coverage_equals_gate_over_50_random_gate_sessions(client, gate):
    pool = _gate_decision_sessions(gate)
    assert len(pool) > 1400                                # 2021-02-15..2026-12-31 on the live extract
    for D in random.Random(20261113).sample(pool, 50):
        _assert_coverage_is_gate(client, gate, D)


@pytest.mark.parametrize("day, expect_session, expect_offset", [
    # RBI_MPC 2021-04-01: the gate's list skips 03-29 / 03-30 (no bhavcopy; 2021
    # has no complete feed.calendar) — feed.calendar extrapolation said 3 for both
    (date(2021, 3, 25), date(2021, 3, 25), 2),
    (date(2021, 3, 26), date(2021, 3, 26), 1),
    # Dussehra 2021-10-15: not a gate session (feed.calendar calls it a trading day)
    (date(2021, 10, 15), date(2021, 10, 18), None),
    (date(2024, 3, 22), date(2024, 3, 22), None),          # Holi 2024-03-25 is not a gate session
    # the gate's list ends 2026-12-31 (2027 is not a CALENDAR_COMPLETE_YEAR)
    (date(2026, 12, 29), date(2026, 12, 29), None),
    (date(2026, 12, 30), date(2026, 12, 30), None),
    (date(2026, 12, 31), date(2026, 12, 31), None),
    # Diwali Muhurat 2024-11-01: a gate session (it sits at offset 1 of the
    # 10-31 decision) but never a decision session itself → rolls to 11-04
    (date(2024, 10, 31), date(2024, 10, 31), None),
    (date(2024, 11, 1), date(2024, 11, 4), None),
])
def test_coverage_fixed_cases_equal_gate(client, gate, day, expect_session, expect_offset):
    j = _assert_coverage_is_gate(client, gate, expect_session, query=day)
    if expect_offset is not None:
        assert j["covered_through_offset"] == expect_offset
    if day >= date(2026, 12, 29):
        assert all(not s.startswith("2027") for s in j["sessions"].values())
        n_left = len(j["sessions"]) - 1
        if j["covered_through_offset"] == n_left:          # coverage itself is fine: the list ends
            assert f"the session list ends before offset {n_left + 1}" in j["reason"]
    if day == date(2024, 10, 31):
        assert j["sessions"]["1"] == "2024-11-01"          # the Muhurat session is in the gate's window
    if day == date(2024, 3, 22):
        assert j["sessions"]["1"] == "2024-03-26"


def test_1800_ist_event_on_2024_03_22_maps_like_the_gate(client, gate):
    """18:00 IST on Fri 2024-03-22: past the close, and Mon 03-25 (Holi) is not
    a gate session — the gate's event_session on its own list says 03-26."""
    r = client.post("/api/calendar/manual", json={
        "category": "TEST_HOLI", "entered_by": "tester", "basis_url": "https://example.org/sched",
        "note": "gate-faithful session mapping across a pre-2025 holiday",
        "event_type": "TEST_HOLI_PRINT", "event_date": "2024-03-22", "status": "CONFIRMED",
        "title": "Evening print 18:00 IST", "event_ts": "2024-03-22T18:00:00", "origin_tz": "Asia/Kolkata",
    })
    assert r.status_code == 200, r.text
    _dts, ss, _gw = _gate_answer(gate, date(2024, 3, 22))
    ev = EV.Event(event_type="TEST_HOLI_PRINT", event_date=date(2024, 3, 22),
                  event_ts=dt.datetime(2024, 3, 22, 18, 0, tzinfo=IST), known_at=None, doc_id=None,
                  source_url="https://example.org/sched", title="x")
    expect = EV.event_session(ev, ss)
    assert expect == date(2024, 3, 26)
    assert r.json()["event"]["impact_session"] == expect.isoformat()
    got = client.get("/api/calendar/events?types=TEST_HOLI_PRINT").json()
    assert got["events"][0]["impact_session"] == "2024-03-26"


def test_live_snapshot_days_are_inside_the_extract_session_list(gate):
    """The extract carries no chain_snapshot rows for the live snapshot days:
    LiveSnapshotAdapter keeps only feed.calendar trading days, and every such
    day is in 2026 (a CALENDAR_COMPLETE_YEAR), so the gate's list already has it."""
    _X, _rv, prov = gate
    ss = set(prov._session_list(date(2026, 12, 31)))
    for d in map(date.fromisoformat, EXTRACT["nifty_ok_snapshot_days"]):
        assert (d in ss) is is_trading_day(d), d


def test_coverage_reports_covers_to_horizons(client):
    j = client.get("/api/calendar/coverage?date=2026-11-13").json()
    per_type = {row["event_type"]: row for row in j["per_type"]}
    # the audit's named horizons: US_CPI coverage ends 2026-12-10 (the silent-expiry case)
    assert per_type["US_CPI"]["covers_to"] == "2026-12-10"
    assert per_type["US_CPI"]["days_until_covers_to"] == (date(2026, 12, 10) - date(2026, 11, 13)).days
    for t, row in per_type.items():
        if row["covers_to"] is not None:
            assert row["days_until_covers_to"] == (date.fromisoformat(row["covers_to"]) - date(2026, 11, 13)).days


# ── (b) CONTRACT: /upcoming is a superset of the old G-tab shape ─────────────

def _old_config_expiry_weekday(symbol: str):
    """FROZEN copy of the retired routes/trading_calendar.py helper."""
    try:
        from backend.quant.contracts import expiry_weekday_for
        return expiry_weekday_for(symbol)
    except Exception:
        return None


def _old_g_tab_response(db, days: int, symbol: str, start: date) -> dict:
    """FROZEN copy of the retired routes/trading_calendar.py handler body
    (generated_at_ist excluded — time-of-call), parameterised on `start` so it
    can be replayed at exactly the instant the live endpoint used."""
    listed = listed_future_expiries(db, symbol, start)
    cal = build_upcoming_calendar(start, days, listed,
                                  fallback_weekday=_old_config_expiry_weekday(symbol))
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
    }


def test_upcoming_is_a_superset_of_the_old_g_tab_shape(client, db):
    r = client.get("/api/calendar/upcoming?days=45")
    assert r.status_code == 200
    new = r.json()
    # replay the frozen old handler at the exact start the endpoint chose
    old = _old_g_tab_response(db, 45, "NIFTY", date.fromisoformat(new["start"]))
    raw = json.loads(r.content)                            # key order as sent on the wire
    for key, val in old.items():                           # every old key, same type and value
        assert key in new, key
        assert new[key] == val, key
        # byte-level: the serialised value is identical (catches 1 vs 1.0 vs true drift)
        assert json.dumps(raw[key], ensure_ascii=False) == json.dumps(
            json.loads(json.dumps(val, ensure_ascii=False)), ensure_ascii=False), key
    # old keys keep their old order at the front of the payload
    assert list(raw)[:len(old) + 1] == list(old) + ["generated_at_ist"]
    # old time-of-call field still present and ISO-parsable
    assert "generated_at_ist" in new
    dt.datetime.fromisoformat(new["generated_at_ist"])
    # the enrichment is purely additive
    assert set(new) - set(old) <= {"generated_at_ist", "event_hits"}


def test_upcoming_event_hits_enrichment(client):
    d = client.get("/api/calendar/upcoming?days=45").json()
    eh = d["event_hits"]
    assert eh["profile_windows"] == {"RELAXED_P1": 1, "BALANCED_P1": 2, "STRICT_P1": 3}
    assert eh["risk_scoring"] == service.RISK_SCORING_REF       # scores live at /api/calendar/risk only
    session_dates = [s["date"] for s in d["sessions"]]
    assert sorted(eh["sessions"]) == sorted(session_dates)
    for iso, row in eh["sessions"].items():
        for pid, pr in row["profiles"].items():
            # the gate's trichotomy only — absence of coverage is UNAVAILABLE, never clear/LOW
            assert pr["state"] in ("CLEAR", "BLOCKED", "UNAVAILABLE")
            assert "LOW" not in json.dumps(pr)
            if pr["state"] == "BLOCKED":
                assert pr["hit_offsets"] and all(0 <= o <= pr["window_sessions"] for o in pr["hit_offsets"])
            if pr["state"] == "UNAVAILABLE":
                assert pr["reason"]
        for e in row["events"]:
            assert set(e) == {"event_type", "event_date", "title", "source_url"}


def test_upcoming_days_bounds_unchanged(client):
    assert client.get("/api/calendar/upcoming?days=0").status_code == 422
    assert client.get("/api/calendar/upcoming?days=121").status_code == 422
    assert client.get("/api/calendar/upcoming?days=7").status_code == 200


# ── (d) 18:00 IST maps to the NEXT session, exactly as event_session() ───────

def test_1800_ist_event_maps_to_next_session_like_event_session(client, gate):
    r = client.post("/api/calendar/manual", json={
        "category": "TEST_EVENING", "entered_by": "tester", "basis_url": "https://example.org/sched",
        "note": "Stage-3 acceptance (d): post-close instant must hit the next session",
        "event_type": "TEST_EVENING_PRINT", "event_date": "2026-11-17",
        "status": "CONFIRMED", "title": "Evening print 18:00 IST",
        "event_ts": "2026-11-17T18:00:00", "origin_tz": "Asia/Kolkata",
    })
    assert r.status_code == 200, r.text
    row = r.json()["event"]
    # the gate's own mapping, computed directly
    ts = dt.datetime(2026, 11, 17, 18, 0, tzinfo=IST)
    ev = EV.Event(event_type="TEST_EVENING_PRINT", event_date=date(2026, 11, 17), event_ts=ts,
                  known_at=None, doc_id=None, source_url="https://example.org/sched", title="x")
    sessions = _gate_answer(gate, date(2026, 11, 17))[1]   # the gate's own session list
    expect = EV.event_session(ev, sessions)
    assert expect == date(2026, 11, 18)                    # 18:00 > 15:30 close → NEXT session
    assert row["impact_session"] == expect.isoformat()
    # and the same answer comes back through /events
    got = client.get("/api/calendar/events?types=TEST_EVENING_PRINT").json()
    assert got["count"] == 1
    assert got["events"][0]["impact_session"] == "2026-11-18"


# ── /events smoke: filters, times, provenance, no scores ─────────────────────

def test_events_endpoint_lists_fixture_events(client):
    j = client.get("/api/calendar/events").json()
    assert j["count"] >= 200                               # 9 fixtures' worth of rows
    assert j["risk_scoring"] == service.RISK_SCORING_REF
    for e in j["events"]:
        assert e["risk"] == service.RISK_SCORING_REF            # an event has no score of its own
        assert e["status"] in ("TBA", "ESTIMATED", "PROVISIONAL", "CONFIRMED", "REVISED",
                               "CANCELLED", "COMPLETED")
        assert isinstance(e["provenance"]["revision_count"], int)
        assert e["provenance"]["first_discovered"]
        assert e["is_confirmed"] != e["is_provisional"] or e["status"] == "CANCELLED"


def test_events_filters_and_times(client):
    j = client.get("/api/calendar/events?types=US_FOMC&from=2026-12-01&to=2026-12-31").json()
    assert j["count"] >= 1
    for e in j["events"]:
        assert e["event_type"] == "US_FOMC"
        assert "2026-12-01" <= e["event_date"] <= "2026-12-31"
        # constraint 8: stored UTC, displayed IST + origin tz
        ts = e["decision_ts"] or e["event_ts"]
        assert ts is not None
        assert ts["utc"].endswith("+00:00")
        assert ts["ist"][-6:] == "+05:30"
        assert ts["origin_tz"] == "America/New_York"
        assert ts["origin_local"]
        u = dt.datetime.fromisoformat(ts["utc"])
        assert dt.datetime.fromisoformat(ts["ist"]) == u
        assert dt.datetime.fromisoformat(ts["origin_local"]) == u
        # FOMC decision 14:00 ET is past the IST close → next-session mapping exists
        assert e["impact_session"] is not None
        assert e["impact_session"] > e["event_date"]       # 00:30 IST next day → that day's session
        assert e["meeting_start"] and e["meeting_end"]


def test_events_status_filter_and_validation(client):
    j = client.get("/api/calendar/events?status=PROVISIONAL").json()
    assert j["count"] >= 1 and all(e["status"] == "PROVISIONAL" for e in j["events"])
    assert client.get("/api/calendar/events?status=NOT_A_STATUS").status_code == 422
    assert client.get("/api/calendar/events?from=13-11-2026").status_code == 422


# ── /events/{uid}/revisions ───────────────────────────────────────────────────

def test_revisions_chain_audit_view(client, db):
    uid = db.execute(select(EventV2.event_uid).where(EventV2.event_type == "US_CPI")
                     .order_by(EventV2.event_date)).scalars().first()
    j = client.get(f"/api/calendar/events/{uid}/revisions").json()
    assert j["event_uid"] == uid
    assert j["revision_count"] == len(j["revisions"]) >= 1
    assert [r["revision_seq"] for r in j["revisions"]] == list(range(1, j["revision_count"] + 1))
    assert j["revisions"][0]["change_kind"] == "discovered"
    for r in j["revisions"]:
        assert r["entered_by"]
        assert r["recorded_at"]
        assert r["snapshot"]["source_url"].startswith("https://")
    assert client.get("/api/calendar/events/NOPE:2020-01-01:1/revisions").status_code == 404


# ── /health: honest states ────────────────────────────────────────────────────

def test_health_honest_states_and_never_fetched(client):
    j = client.get("/api/calendar/health").json()
    by_id = {s["source_id"]: s for s in j["sources"]}
    # every register entry is present
    for sid in ["BEA_JSON", "BLS_SCHEDULE", "FED_FOMC", "MOSPI_ARC", "RBI_MPC_SCHEDULE",
                "RBI_PRESS_RSS", "ECB_GC_CALENDAR", "BOE_MPC_DATES", "BOJ_MPM_SCHEDULE"]:
        assert sid in by_id, sid
    # the detection channel is polled too (ingest_run.run_detection): this DB
    # only replayed its saved feed, so it is REPLAY_ONLY like the feeds — one
    # fetch-log row, zero calendar events, never a live success
    rss = by_id["RBI_PRESS_RSS"]
    assert rss["state"] == "REPLAY_ONLY", rss["state"]
    assert rss["last_fetch"]["url"].startswith("fixture:rbi_press_rss.xml")
    assert rss["last_fetch"]["outcome"] in ("ok", "unchanged")
    assert (rss["last_fetch"]["events_new"], rss["last_fetch"]["events_revised"]) == (0, 0)
    assert rss["last_success"] is None
    # this DB was seeded ONLY by offline-fixture replays: never a live success —
    # REPLAY_ONLY, the replay rows labelled as such, no live last_success
    for sid in ["BEA_JSON", "BLS_SCHEDULE", "FED_FOMC", "MOSPI_ARC", "RBI_MPC_SCHEDULE",
                "ECB_GC_CALENDAR", "BOE_MPC_DATES", "BOJ_MPM_SCHEDULE"]:
        s = by_id[sid]
        assert s["state"] == "REPLAY_ONLY", (sid, s["state"])
        assert "offline-fixture replay" in s["state_reason"]
        assert s["last_fetch"]["outcome"] in ("ok", "unchanged")
        assert s["last_fetch"]["url"].startswith("fixture:")
        assert "offline-fixture replay" in s["last_fetch"]["url"]
        assert s["last_success"] is None
    assert "REPLAY_ONLY" in j["states"]
    # a manual source registered by a POST but never fetched is honest too
    for sid, s in by_id.items():
        if s["last_fetch"] is None and s["enabled"]:
            assert s["state"] == "NEVER_FETCHED", sid
    # gate horizon watch: all 7 required types reported, US_CPI's 2026-12-10 horizon visible
    gh = {r["event_type"]: r for r in j["gate_horizons"]}
    assert set(gh) == set(EV.load_taxonomy()["gate"]["required_types"])
    assert gh["US_CPI"]["covers_to"] == "2026-12-10"
    assert isinstance(j["open_conflicts"], list)
    assert "LOW" not in json.dumps(j["sources"])


def test_health_blocked_source_surfaces(client, engine):
    with Session(bind=engine) as s:
        from backend.eventcal import store as ST
        ST.register_source(s, source_id="TEST_BLOCKED", name="blocked test source", tier=4,
                           country="N/A", url="https://example.org/", feed_type="html",
                           access_policy="n/a", refresh_cadence="weekly")
        ST.record_fetch_failure(s, source_id="TEST_BLOCKED", url="https://example.org/",
                                outcome="blocked", error="HTTP 403 anti-bot")
        s.commit()
    j = client.get("/api/calendar/health").json()
    row = next(x for x in j["sources"] if x["source_id"] == "TEST_BLOCKED")
    assert row["state"] == "BLOCKED"
    assert row["last_fetch"]["outcome"] == "blocked"
    assert row["last_success"] is None


# ── /manual: audit trail ──────────────────────────────────────────────────────

def test_manual_post_requires_basis_and_note(client):
    base = {"category": "X", "entered_by": "op", "basis_url": "https://example.org/", "note": "r",
            "event_type": "T", "event_date": "2027-01-05", "status": "ESTIMATED", "title": "t"}
    assert client.post("/api/calendar/manual", json={**base, "basis_url": ""}).status_code == 422
    assert client.post("/api/calendar/manual", json={**base, "note": ""}).status_code == 422
    assert client.post("/api/calendar/manual", json={**base, "entered_by": ""}).status_code == 422
    # REVISED is the store's own flag, not an assertable status; COMPLETED needs a URL
    assert client.post("/api/calendar/manual", json={**base, "status": "REVISED"}).status_code == 422
    assert client.post("/api/calendar/manual", json={**base, "status": "COMPLETED"}).status_code == 422


def test_manual_post_writes_revisions_never_edits(client):
    create = {
        "category": "BUDGET_TEST", "entered_by": "ethan", "basis_url": "https://www.indiabudget.gov.in/",
        "note": "initial manual entry", "event_type": "TEST_BUDGET_EVENT",
        "event_date": "2027-02-01", "status": "CONFIRMED",
        "title": "Test budget event", "origin_tz": "Asia/Kolkata",
    }
    r1 = client.post("/api/calendar/manual", json=create)
    assert r1.status_code == 200, r1.text
    uid = r1.json()["event"]["event_uid"]
    assert r1.json()["revision"]["change_kind"] == "discovered"
    assert r1.json()["revision"]["entered_by"] == "manual:ethan"
    assert r1.json()["event"]["provenance"]["entered_manually"] is True
    first_discovered = r1.json()["event"]["provenance"]["first_discovered"]

    # correction: a date change on a CONFIRMED event — a NEW revision, head REVISED
    r2 = client.post("/api/calendar/manual", json={
        **create, "event_date": "2027-02-02", "uid_hint": uid,
        "note": "date moved per cited PIB announcement",
    })
    assert r2.status_code == 200, r2.text
    ev2 = r2.json()["event"]
    assert ev2["event_uid"] == uid                         # same event, no duplicate head
    assert ev2["event_date"] == "2027-02-02"
    assert ev2["status"] == "REVISED"                      # never a silent re-confirmation
    assert ev2["provenance"]["first_discovered"] == first_discovered
    assert ev2["provenance"]["revision_count"] == 2

    chain = client.get(f"/api/calendar/events/{uid}/revisions").json()
    assert [r["change_kind"] for r in chain["revisions"]] == ["discovered", "manual_correction"]
    note = json.loads(chain["revisions"][1]["change_note"])
    assert note["user_action"] == "correct"
    assert note["reason"] == "date moved per cited PIB announcement"
    assert note["previous"]["event_date"] == "2027-02-01"
    assert note["new"]["event_date"] == "2027-02-02"
    assert note["basis_url"] == "https://www.indiabudget.gov.in/"
    # the first revision still shows the original assertion (append-only history)
    assert chain["revisions"][0]["snapshot"]["event_date"] == "2027-02-01"


def test_manual_impossible_transition_is_409(client, db):
    # a COMPLETED event is terminal — asserting CONFIRMED over it must 409
    r1 = client.post("/api/calendar/manual", json={
        "category": "TERMTEST", "entered_by": "op", "basis_url": "https://example.org/b",
        "note": "completed event", "event_type": "TEST_TERMINAL", "event_date": "2026-01-05",
        "status": "COMPLETED", "title": "done", "announcement_url": "https://example.org/done",
    })
    assert r1.status_code == 200, r1.text
    uid = r1.json()["event"]["event_uid"]
    r2 = client.post("/api/calendar/manual", json={
        "category": "TERMTEST", "entered_by": "op", "basis_url": "https://example.org/b",
        "note": "try to reopen", "event_type": "TEST_TERMINAL", "event_date": "2026-01-05",
        "status": "CONFIRMED", "title": "done", "uid_hint": uid,
    })
    assert r2.status_code == 409


# ── CLI idempotence through the API-visible log ───────────────────────────────

def test_cli_reingest_is_idempotent(db_path, engine):
    rc = eventcal_ingest.main(["--db", str(db_path), "--offline-fixtures"])
    assert rc == 0
    with Session(bind=engine) as s:
        # the newest log row per ingested source is 'unchanged' — zero new revisions
        for sid in ["BEA_JSON", "FED_FOMC", "MOSPI_ARC", "ECB_GC_CALENDAR"]:
            last = s.execute(select(EventFetchLogV2).where(EventFetchLogV2.source_id == sid)
                             .order_by(EventFetchLogV2.id.desc())).scalars().first()
            assert last.outcome == "unchanged"
            assert (last.events_new, last.events_revised) == (0, 0)


# ── decision instant pinned to the locked rule config ────────────────────────

def test_decision_time_matches_latest_primary_rule():
    from backend.rules.registry import RULE_VERSIONS
    prim = [r for r in RULE_VERSIONS if r.kind == "primary"]
    latest = max(r.version for r in prim)
    times = {r.template.entry.decision_time for r in prim if r.version == latest}
    assert times == {"15:00:00"}
    assert service.DECISION_TIME_IST == dt.time(15, 0)


# ── coverage: honest horizon across a historical v1 gap ──────────────────────

def test_coverage_contiguous_horizon_inside_a_gap(client):
    # UNION_BUDGET v1 coverage has a gap 2024-02-10..2024-07-05 (seed docs);
    # a decision inside it is uncovered at offset 0 whatever covers_to says
    j = client.get("/api/calendar/coverage?date=2024-04-15").json()
    ub = next(r for r in j["per_type"] if r["event_type"] == "UNION_BUDGET")
    assert ub["covered_through_offset"] == -1
    assert ub["contiguous_covered_to"] is None and ub["days_until_contiguous_end"] is None
    assert j["covered_through_offset"] == -1
    assert "UNION_BUDGET" in j["uncovered"]
    # outside a gap the unbroken run never ends past the latest PIT doc horizon
    j2 = client.get("/api/calendar/coverage?date=2026-11-13").json()
    for r in j2["per_type"]:
        if r["contiguous_covered_to"] is not None:
            assert r["contiguous_covered_to"] <= r["covers_to"]


# ── health: BLOCKED derived from a 403 filed as 'timeout'; schedule horizons ─

def test_health_http_403_filed_as_timeout_is_blocked(client, engine):
    with Session(bind=engine) as s:
        from backend.eventcal import store as ST
        ST.register_source(s, source_id="TEST_403", name="403 test source", tier=4,
                           country="N/A", url="https://example.org/", feed_type="html",
                           access_policy="n/a", refresh_cadence="weekly")
        # exactly what Stage-2 run_fetch writes for urllib's HTTPError (an OSError)
        ST.record_fetch_failure(s, source_id="TEST_403", url="https://example.org/",
                                outcome="timeout", error="HTTPError: HTTP Error 403: Forbidden")
        s.commit()
    j = client.get("/api/calendar/health").json()
    row = next(x for x in j["sources"] if x["source_id"] == "TEST_403")
    assert row["state"] == "BLOCKED"


def test_health_source_schedule_horizons(client):
    j = client.get("/api/calendar/health").json()
    by_id = {s["source_id"]: s for s in j["sources"]}
    assert by_id["RBI_PRESS_RSS"]["horizon_flag"] == "NO_EVENTS"
    assert by_id["RBI_PRESS_RSS"]["schedule_horizon"] is None
    bea = by_id["BEA_JSON"]
    assert bea["schedule_horizon"] >= "2027-12-01"        # fixture runs to 2027-12-22
    assert bea["horizon_flag"] in (None, "HORIZON_EXPIRING", "HORIZON_EXPIRED")
    for w in j["source_horizon_warnings"]:
        assert w["flag"] in ("HORIZON_EXPIRING", "HORIZON_EXPIRED")
        assert by_id[w["source_id"]]["horizon_flag"] == w["flag"]


# ── CLI: a parse failure is logged and surfaced, never rolled back ───────────

def test_cli_parse_failure_is_persisted_and_surfaced(tmp_path, capsys):
    import hashlib
    import re
    import shutil
    fx = tmp_path / "fixtures"
    shutil.copytree(eventcal_ingest.FIXTURES, fx)
    bad = b'{"not_a_release": {"release_dates": []}}'
    (fx / "bea_release_dates.json").write_bytes(bad)
    man = (fx / "MANIFEST.toml").read_text()
    man, n = re.subn(r'(\[bea_release_dates\][^\[]*?sha256 = ")[0-9a-f]+(")',
                     lambda m: m.group(1) + hashlib.sha256(bad).hexdigest() + m.group(2), man, count=1)
    assert n == 1                                          # the PARSER fails, not the manifest check
    (fx / "MANIFEST.toml").write_text(man)
    dbp = tmp_path / "fail.db"
    rc = eventcal_ingest.main(["--db", str(dbp), "--offline-fixtures", "--fixtures-dir", str(fx),
                               "--source", "BEA_JSON", "--source", "FED_FOMC"])
    assert rc == 1                                         # honest non-zero exit
    out = capsys.readouterr().out
    assert re.search(r"BEA_JSON\s+FAILED", out)
    assert re.search(r"FED_FOMC\s+ok", out)
    assert "1 FAILED" in out
    eng = create_engine(f"sqlite:///{dbp}")
    with Session(bind=eng) as s:
        rows = list(s.execute(select(EventFetchLogV2).where(EventFetchLogV2.source_id == "BEA_JSON")).scalars())
        assert [r.outcome for r in rows] == ["parse_failed"]   # the failure row survived
        assert "sha256 mismatch" not in rows[0].error and "BEA_JSON" in rows[0].error
        assert s.execute(select(EventV2).where(EventV2.source_id == "BEA_JSON")).first() is None
        health = service.feed_health(s)
    eng.dispose()
    by_id = {x["source_id"]: x for x in health["sources"]}
    # a replayed parse failure: not NEVER_FETCHED, not OK — and not a live result either
    assert by_id["BEA_JSON"]["state"] == "REPLAY_ONLY"
    assert "outcome parse_failed" in by_id["BEA_JSON"]["state_reason"]
    assert by_id["BEA_JSON"]["last_fetch"]["url"].startswith("fixture:")
    assert by_id["BLS_SCHEDULE"]["state"] == "NEVER_FETCHED"   # registered, not run this time


# ── CLI summary is honest: per-feed counts == the Stage-2 parser goldens ─────

# from the Stage-2 golden parser tests (test_eventcal_sources_{us,india,europe}.py)
FIXTURE_GOLDENS = {
    "BEA_JSON": 70,               # 35 US_GDP + 35 US_PCE
    "BLS_SCHEDULE/cpi": 14,
    "BLS_SCHEDULE/empsit": 14,
    "FED_FOMC": 57,
    "MOSPI_ARC": 29,
    "RBI_MPC_SCHEDULE": 6,
    "ECB_GC_CALENDAR": 17,
    "BOE_MPC_DATES": 16,
    "BOJ_MPM_SCHEDULE": 16,
}


def _summary_rows(out: str) -> dict:
    import re
    rows = {}
    for line in out.splitlines():
        m = re.match(r"^(\S+)\s+(\S+)\s+(\S+)\s+(\S+)\s+(\S+)\s+(\S+)\s*", line)
        if m and m.group(1) in FIXTURE_GOLDENS:
            rows[m.group(1)] = (m.group(2),) + tuple(int(x) for x in m.groups()[2:])
    return rows


def test_cli_summary_matches_fixture_goldens_then_all_unchanged(tmp_path, capsys):
    dbp = tmp_path / "golden.db"
    total = sum(FIXTURE_GOLDENS.values())
    assert eventcal_ingest.main(["--db", str(dbp), "--offline-fixtures"]) == 0
    out1 = capsys.readouterr().out
    rows = _summary_rows(out1)
    assert set(rows) == set(FIXTURE_GOLDENS)               # every feed reported, none dropped
    for label, n in FIXTURE_GOLDENS.items():
        assert rows[label] == ("ok", n, n, 0, 0), label    # outcome, seen, new, revised, unchanged
    # 9 feeds + the RBI_PRESS_RSS detection poll (one row, zero events)
    assert f"10 feed(s): 10 succeeded, 0 FAILED; events new {total}, revised 0, unchanged 0" in out1

    assert eventcal_ingest.main(["--db", str(dbp), "--offline-fixtures"]) == 0
    out2 = capsys.readouterr().out
    rows = _summary_rows(out2)
    for label, n in FIXTURE_GOLDENS.items():
        assert rows[label] == ("unchanged", n, 0, 0, n), label
    assert f"10 feed(s): 10 succeeded, 0 FAILED; events new 0, revised 0, unchanged {total}" in out2

    # the printed numbers are the DB's numbers
    from backend.eventcal.models import EventRevisionV2
    eng = create_engine(f"sqlite:///{dbp}")
    with Session(bind=eng) as s:
        assert len(s.execute(select(EventV2)).all()) == total
        assert len(s.execute(select(EventRevisionV2)).all()) == total   # rerun: zero revisions
        outcomes = [r.outcome for r in s.execute(select(EventFetchLogV2)
                                                 .order_by(EventFetchLogV2.id)).scalars()]
    eng.dispose()
    n = len(FIXTURE_GOLDENS) + 1                           # + the detection poll's row
    assert outcomes == ["ok"] * n + ["unchanged"] * n


# ── §5.3: an enrichment failure never blanks the expiry ladder ───────────────

def test_upcoming_enrichment_failure_degrades_without_touching_the_ladder(client, monkeypatch):
    good = client.get("/api/calendar/upcoming?days=30").json()

    def boom(*a, **k):
        raise RuntimeError("event store unreadable")
    monkeypatch.setattr(service, "upcoming_event_hits", boom)
    r = client.get("/api/calendar/upcoming?days=30")
    assert r.status_code == 200
    bad = r.json()
    eh = bad["event_hits"]
    assert eh["state"] == "UNAVAILABLE" and "event store unreadable" in eh["reason"]
    assert eh["risk_scoring"] == service.RISK_SCORING_REF
    assert "sessions" not in eh and "LOW" not in json.dumps(eh)
    if bad["start"] != good["start"]:                       # the two calls straddled 15:00 IST
        pytest.skip("decision-time rollover between the two calls")
    for k in good:                                          # the ladder is intact, key for key
        if k not in ("event_hits", "generated_at_ist"):
            assert bad[k] == good[k], k


def test_cli_rejects_unknown_source(tmp_path):
    with pytest.raises(SystemExit):
        eventcal_ingest.main(["--db", str(tmp_path / "x.db"), "--offline-fixtures", "--source", "NOPE"])


# ── no score exists outside the /risk endpoints ──────────────────────────────

def _walk(o):
    if isinstance(o, dict):
        yield o
        for v in o.values():
            yield from _walk(v)
    elif isinstance(o, list):
        for v in o:
            yield from _walk(v)


def test_no_risk_number_outside_the_risk_endpoints(client):
    payloads = [client.get(u).json() for u in (
        "/api/calendar/upcoming?days=20", "/api/calendar/events", "/api/calendar/coverage",
        "/api/calendar/health")]
    n_risk = 0
    for p in payloads:
        for d in _walk(p):
            for k in ("risk", "risk_scoring"):
                if k in d:
                    n_risk += 1
                    assert d[k] == service.RISK_SCORING_REF, d[k]
            assert "score" not in d and "composite" not in d
    assert n_risk > 0
    assert service.RISK_SCORING_REF["state"] == "SEE_RISK_ENDPOINT"
    assert "PENDING" not in json.dumps(payloads)
    assert client.get("/api/calendar/risk").status_code == 200     # Stage 4 — wired


# ── adversarial-review follow-ups ────────────────────────────────────────────

@pytest.mark.parametrize("clock, expect", [
    (dt.datetime(2026, 11, 13, 14, 59, 59), "2026-11-13"),   # today's 15:00 decision still ahead
    (dt.datetime(2026, 11, 13, 15, 0, 0), "2026-11-16"),     # it has fired: next decision session (Mon)
    (dt.datetime(2026, 11, 13, 21, 30, 0), "2026-11-16"),
    (dt.datetime(2026, 11, 14, 10, 0, 0), "2026-11-16"),     # Saturday
])
def test_coverage_without_date_rolls_past_a_fired_decision(db, clock, expect):
    from backend.api.routes.calendar import DECISION_TIME_IST as UP_DECISION
    now = IST_TZ.localize(clock)
    j = service.coverage(db, now=now)
    assert j["decision_session"] == expect
    # the same rule /api/calendar/upcoming uses for its first session
    start = now.date() if now.time() < UP_DECISION else now.date() + dt.timedelta(days=1)
    assert build_upcoming_calendar(start, 7, [])["sessions"][0]["date"] == expect
    # an explicit date is never rolled by the clock
    assert service.coverage(db, on_date=date(2026, 11, 13), now=now)["decision_session"] == "2026-11-13"


@pytest.mark.parametrize("q, code", [("9999-12-30", 422), ("1999-12-31", 422), ("2101-01-01", 422),
                                     ("2000-01-01", 200), ("2100-12-31", 200)])
def test_coverage_date_is_bounded(client, q, code):
    assert client.get(f"/api/calendar/coverage?date={q}").status_code == code


@pytest.mark.parametrize("field, value, code", [
    ("basis_url", "javascript:alert(document.cookie)", 422),
    ("basis_url", "JavaScript:alert(1)", 422),
    ("basis_url", " https://example.org/", 422),
    ("basis_url", "data:text/html,<script>alert(1)</script>", 422),
    ("announcement_url", "javascript:alert(1)", 422),
    ("basis_url", "http://example.org/plain", 200),
    ("announcement_url", "HTTPS://example.org/done", 200),
])
def test_manual_urls_must_be_http(client, field, value, code):
    body = {"category": "URLTEST", "entered_by": "op", "basis_url": "https://example.org/b",
            "note": "url scheme check", "event_type": f"TEST_URL_{abs(hash((field, value))) % 10**8}",
            "event_date": "2026-06-05", "status": "COMPLETED" if field == "announcement_url" else "ESTIMATED",
            "title": "t", "announcement_url": "https://example.org/a", field: value}
    r = client.post("/api/calendar/manual", json=body)
    assert r.status_code == code, r.text
    if code == 422:
        assert "http(s) URL" in r.text


def test_health_replay_rows_never_count_as_live(client, engine):
    from backend.eventcal import store as ST
    with Session(bind=engine) as s:
        for sid in ("TEST_REPLAY_ONLY", "TEST_LIVE_THEN_REPLAY"):
            ST.register_source(s, source_id=sid, name=sid, tier=4, country="N/A", url="https://example.org/",
                               feed_type="html", access_policy="n/a", refresh_cadence="weekly")
        ST.record_fetch_failure(s, source_id="TEST_LIVE_THEN_REPLAY", url="https://example.org/",
                                outcome="timeout", error="URLError: timed out")
        for sid in ("TEST_REPLAY_ONLY", "TEST_LIVE_THEN_REPLAY"):
            ST.record_fetch_failure(s, source_id=sid, url="fixture:x.html (offline-fixture replay of https://x)",
                                    outcome="parse_failed", error="ParseError: x")
        s.commit()
    by_id = {x["source_id"]: x for x in client.get("/api/calendar/health").json()["sources"]}
    assert by_id["TEST_REPLAY_ONLY"]["state"] == "REPLAY_ONLY"
    # the live attempt decides the state; the newer replay row does not
    live = by_id["TEST_LIVE_THEN_REPLAY"]
    assert live["state"] == "STALE" and "never succeeded" in live["state_reason"]
    assert live["last_fetch"]["url"].startswith("fixture:")      # still shown, labelled


def test_cli_sha_mismatch_has_its_own_error_at_manifest_time(tmp_path, capsys):
    import shutil
    fx = tmp_path / "fixtures"
    shutil.copytree(eventcal_ingest.FIXTURES, fx)
    (fx / "bea_release_dates.json").write_bytes(b'{"tampered": true}')   # manifest row NOT updated
    dbp = tmp_path / "sha.db"
    rc = eventcal_ingest.main(["--db", str(dbp), "--offline-fixtures", "--fixtures-dir", str(fx),
                               "--source", "BEA_JSON"])
    assert rc == 1
    assert "fixture sha256 mismatch" in capsys.readouterr().out
    manifest_at = eventcal_ingest._manifest(fx)["bea_release_dates"]["fetched_at_utc"]
    eng = create_engine(f"sqlite:///{dbp}")
    with Session(bind=eng) as s:
        rows = list(s.execute(select(EventFetchLogV2).where(EventFetchLogV2.source_id == "BEA_JSON")).scalars())
        health = service.feed_health(s)
    eng.dispose()
    assert len(rows) == 1
    row = rows[0]
    assert row.error.startswith("fixture sha256 mismatch: bea_release_dates.json")
    assert "MANIFEST.toml [bea_release_dates]" in row.error
    assert dt.datetime.fromisoformat(row.fetched_at) == dt.datetime.fromisoformat(manifest_at.replace("Z", "+00:00"))
    assert row.url.startswith("fixture:bea_release_dates.json")
    bea = next(x for x in health["sources"] if x["source_id"] == "BEA_JSON")
    assert bea["state"] == "REPLAY_ONLY"


# ── Stage 4: /api/calendar/risk and /api/calendar/risk/range ─────────────────

PIDS = ["RELAXED_P1", "BALANCED_P1", "STRICT_P1"]
S7_MODELS = ("STRESS_TRANSITION_3S_V1", "SHORT_STRIKE_TOUCH_V1", "NET_EV_PATH_V1")
RISK_KEYS = {"decision_date", "decision_session", "decision_ts_ist", "decision_ts_utc", "knowledge_instant_utc",
             "as_of_policy", "label", "bands", "band_note", "states", "calendar_source", "profiles",
             "scheduled_event_risk", "surprise_vulnerability", "tail_risk", "calendar_confidence", "composite",
             "horizons", "coverage", "permissions", "horizons_requested"}
HORIZONS = ["selected_day", "next_session", "next_3_sessions", "next_5_sessions", "next_10_sessions",
            "next_14_calendar_days", "holding_period"]
BANDS = ("LOW", "MODERATE", "ELEVATED", "HIGH", "EXTREME")


def _numbers_have_states(o, path="$"):
    """Every dict carrying a `score` also carries its `state` (never a bare number)."""
    bad = []
    if isinstance(o, dict):
        if "score" in o and isinstance(o["score"], (int, float)) and not isinstance(o["score"], bool):
            if "state" not in o:
                bad.append(path)
        for k, v in o.items():
            bad += _numbers_have_states(v, f"{path}.{k}")
    elif isinstance(o, list):
        for i, v in enumerate(o):
            bad += _numbers_have_states(v, f"{path}[{i}]")
    return bad


@pytest.fixture(scope="module")
def rejected_s7(engine):
    """All three S7 models REJECTED in forecast_model_registry (acceptance (c))."""
    from backend.forecast import registry as FR
    FR.ForecastModelRow.__table__.create(engine, checkfirst=True)
    with Session(bind=engine) as s:
        for mid in S7_MODELS:
            FR.register_model(s, model_id=mid, version=1, config_hash=mid[:8].ljust(16, "0"), kind="probability",
                              target="t", config={}, status="REJECTED",
                              metrics={"criteria": [{"name": "brier", "passed": False}]})
        s.commit()
    return S7_MODELS


def test_risk_shape_contract(client, rejected_s7):
    r = client.get("/api/calendar/risk?date=2026-11-16")
    assert r.status_code == 200, r.text
    j = r.json()
    assert set(j) == RISK_KEYS
    assert j["label"] == "PROVISIONAL" and j["decision_session"] == "2026-11-16"
    assert j["decision_ts_ist"] == "2026-11-16T15:00:00+05:30"
    assert [b["band"] for b in j["bands"]] == list(BANDS)
    assert [(b["from"], b["to"]) for b in j["bands"]] == [(0, 19), (20, 39), (40, 59), (60, 79), (80, 100)]
    assert "never trading permissions" in j["band_note"]
    assert set(j["profiles"]) == set(PIDS) and set(j["composite"]) == set(PIDS) == set(j["permissions"])
    ser, sv, tr = j["scheduled_event_risk"], j["surprise_vulnerability"], j["tail_risk"]
    assert ser["label"] == sv["label"] == "PROVISIONAL" and ser["state"] in ("OK", "UNKNOWN")
    if ser["state"] == "OK":
        assert ser["band"] in BANDS and ser["score"] is not None
    else:
        assert ser["score"] is None and ser["band"] is None and ser["reasons"]
    # the module DB has no feature_snapshot rows: SV is UNKNOWN with a reason, never 0 / LOW
    assert sv["state"] == "UNKNOWN" and sv["score"] is None and sv["band"] is None and sv["reasons"]
    assert sv["disclaimer"] == "Measures fragility if a shock occurs; not the probability of an unforeseen event"
    assert tr["value"] is None and tr["is_composite_factor"] is False
    for pid in PIDS:
        c, cc, p = j["composite"][pid], j["calendar_confidence"][pid], j["permissions"][pid]
        assert c["label"] == "PROVISIONAL" and c["state"] in ("OK", "UNKNOWN", "RISK_ASSESSMENT_INCOMPLETE")
        assert c["rule_fired"] in (1, 3, 4, 5) and c["reasons"]
        if c["state"] != "OK":                               # never a number/green while not OK; the only
            assert c["score"] is None and c["green_eligible"] is False     # band is a known EXTREME floor
            assert c["band"] is None or (c["state"] == "UNKNOWN" and c["band"] == c["band_floor"] == "EXTREME")
            assert not c["display"].startswith("LOW") and "≥ LOW" not in c["display"]
        assert cc["profile_id"] == pid and "components" in cc
        assert p["permission"] in ("ALLOW", "BLOCK") and p["profile_id"] == pid
        assert p["window_sessions"] == {"RELAXED_P1": 1, "BALANCED_P1": 2, "STRICT_P1": 3}[pid]
        assert p["verdict"] == c["gate_13"]["verdict"]         # the gate's own verdict, verbatim
        assert (p["permission"] == "ALLOW") == (c["gate_13"]["state"] == "passed")
        if p["permission"] == "BLOCK":
            assert p["reasons"] and p["gate_status"] == "REJECTED_EVENT_RISK"
        assert "the other gates still decide" in p["note"]
    assert list(j["horizons"]) == HORIZONS and j["horizons_requested"] == HORIZONS
    assert _numbers_have_states(j) == []
    assert "PENDING" not in json.dumps(j)


def test_risk_gate_verdict_matches_coverage_math(client):
    """The permission rides on the gate's own outcome: a profile whose window
    exceeds the covered offsets is BLOCKed as UNAVAILABLE, never ALLOWed."""
    blocked = 0
    for d in ("2026-11-16", "2026-12-28", "2026-12-31"):
        j = client.get(f"/api/calendar/risk?date={d}&horizons=none").json()
        cov = client.get(f"/api/calendar/coverage?date={d}").json()
        for pid, n in j["profiles"].items():
            p = j["permissions"][pid]
            if not cov["calendar_available"] or cov["covered_through_offset"] < n:
                assert p["permission"] == "BLOCK" and p["gate_state"] == "unavailable", (d, pid, p)
                assert j["composite"][pid]["state"] == "RISK_ASSESSMENT_INCOMPLETE", (d, pid)
                blocked += 1
    assert blocked > 0                                        # the year-end coverage gap is exercised


@pytest.mark.parametrize("q, code", [
    ("profile=strict", 200), ("profile=BALANCED", 200), ("profile=RELAXED_P1", 200), ("profile=all", 200),
    ("profile=yolo", 422), ("date=2026-13-01", 422), ("date=1999-12-31", 422), ("date=2101-01-01", 422),
    ("horizons=none", 200), ("horizons=next_session,holding_period", 200), ("horizons=bogus", 422),
])
def test_risk_query_validation(client, q, code):
    r = client.get(f"/api/calendar/risk?date=2026-11-16&{q}" if not q.startswith("date=") else f"/api/calendar/risk?{q}")
    assert r.status_code == code, r.text
    if code == 200 and q.startswith("profile=") and q != "profile=all":
        assert len(r.json()["composite"]) == 1
    if q == "horizons=none":
        assert r.json()["horizons"] == {}
    if q == "horizons=next_session,holding_period":
        assert list(r.json()["horizons"]) == ["next_session", "holding_period"]


def test_risk_default_date_is_the_next_decision_session(client):
    j = client.get("/api/calendar/risk?horizons=none").json()
    assert j["decision_session"] == client.get("/api/calendar/coverage").json()["decision_session"]


def test_risk_weekend_rolls_to_the_next_session(client):
    j = client.get("/api/calendar/risk?date=2026-11-14&horizons=none").json()
    assert j["decision_date"] == "2026-11-14" and j["decision_session"] == "2026-11-16"


def test_c_tail_risk_all_rejected_renders_research_only_no_number(client, rejected_s7, tmp_path):
    """Stage-4 acceptance (c), end to end: registry rows → /api/calendar/risk →
    the page's own calTrTile / calRiskPanel under node."""
    from tests.test_calendar_page_ui import TR_DISPLAY, assert_tr_tile_has_no_number, node_render
    j = client.get("/api/calendar/risk?date=2026-11-16").json()
    tr = j["tail_risk"]
    assert tr["state"] == "RESEARCH_ONLY" and tr["display"] == TR_DISPLAY and tr["value"] is None
    assert [m["model_id"] for m in tr["models"]] == list(S7_MODELS)
    assert all(m["display"] == TR_DISPLAY and m["value"] is None for m in tr["models"])
    for pid in PIDS:
        assert j["composite"][pid]["tail_risk_chip"] == "RESEARCH_ONLY"
        assert j["composite"][pid]["tail_risk_display"] == TR_DISPLAY
    out = node_render("""
CAL.dayRisk = {'2026-11-16': {data: FX.risk, err: null}};
out.tile = calTrTile(FX.risk.tail_risk);
out.panel = calRiskPanel('2026-11-16');
""", {"risk": j}, tmp_path)
    assert_tr_tile_has_no_number(out["tile"])
    assert out["tile"] in out["panel"]
    for mid in S7_MODELS:
        assert f"{mid} v1</span> {TR_DISPLAY}" in out["tile"]
    assert "Measures fragility if a shock occurs; not the probability of an unforeseen event" in out["panel"]
    assert out["panel"].count("tr-st ok") + out["panel"].count("tr-st rej") == 3     # one verdict per profile
    assert "rk-LOW" not in out["panel"].split("SURPRISE VULNERABILITY")[1].split("TAIL RISK")[0]


def test_risk_range_compact_rows(client):
    r = client.get("/api/calendar/risk/range?from=2026-11-13&to=2026-11-17")
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["days"] == 5 and j["max_days"] == 62 and j["label"] == "PROVISIONAL"
    assert [x["date"] for x in j["rows"]] == ["2026-11-13", "2026-11-14", "2026-11-15", "2026-11-16", "2026-11-17"]
    assert j["tail_risk"]["value"] is None
    by = {x["date"]: x for x in j["rows"]}
    for d in ("2026-11-14", "2026-11-15"):                    # weekend: a state, no number, no band
        x = by[d]
        assert x["state"] == "NO_SESSION" and x["decision_session"] == "2026-11-16"
        assert x["ser"] is None and x["sv"] is None and x["composite_by_profile"] == {}
    for d in ("2026-11-13", "2026-11-16", "2026-11-17"):
        x = by[d]
        assert {"date", "ser", "ser_band", "sv", "sv_band", "cc", "composite_by_profile", "state"} <= set(x)
        assert x["state"] in ("OK", "UNKNOWN", "RISK_ASSESSMENT_INCOMPLETE") and x["label"] == "PROVISIONAL"
        assert set(x["composite_by_profile"]) == set(PIDS) and set(x["cc"]) == set(PIDS)
        assert (x["ser"] is None) == (x["ser_state"] != "OK") and (x["sv"] is None) == (x["sv_state"] != "OK")
        assert x["sv_state"] == "UNKNOWN" and x["sv_band"] is None and x["sv_reason"]
        for c in x["composite_by_profile"].values():
            assert c["label"] == "PROVISIONAL"
            if c["state"] != "OK":
                assert c["score"] is None and c["green_eligible"] is False
                assert c["band"] is None or (c["state"] == "UNKNOWN" and c["band"] == c["band_floor"] == "EXTREME")
                assert "LOW" not in (c["display"] or "").replace("UNKNOWN", "")
        assert _numbers_have_states(x["composite_by_profile"]) == []
    # the range row agrees with /risk for the same day (same scoring functions)
    full = client.get("/api/calendar/risk?date=2026-11-16&horizons=none").json()
    x = by["2026-11-16"]
    assert x["ser"] == full["scheduled_event_risk"]["score"] and x["ser_state"] == full["scheduled_event_risk"]["state"]
    for pid in PIDS:
        for k in ("state", "score", "band", "band_floor", "display", "rule_fired"):
            assert x["composite_by_profile"][pid][k] == full["composite"][pid][k], (pid, k)
        assert x["cc"][pid]["score"] == full["calendar_confidence"][pid]["score"]


@pytest.mark.parametrize("q, code", [
    ("from=2026-11-01&to=2027-01-01", 200),            # 62 days: the bound
    ("from=2026-11-01&to=2027-01-02", 422),            # 63 days
    ("from=2026-11-05&to=2026-11-01", 422),            # inverted
    ("from=2026-11-05", 422), ("to=2026-11-05", 422),  # both required
    ("from=x&to=2026-11-05", 422), ("from=1999-12-31&to=2000-01-01", 422),
    ("from=2026-11-05&to=2026-11-05&profile=yolo", 422),
])
def test_risk_range_bounds(client, monkeypatch, q, code):
    from backend.api.routes import calendar as R
    seen = []
    monkeypatch.setattr(R, "_compact_day", lambda db, day, pids, tr, *a: seen.append(day) or {
        "date": day.isoformat(), "state": "NO_SESSION"})
    r = client.get(f"/api/calendar/risk/range?{q}")
    assert r.status_code == code, r.text
    if code == 200:
        assert r.json()["days"] == len(seen) == 62


def test_risk_range_one_bad_day_never_blanks_the_grid(client, monkeypatch):
    from backend.eventcal import scoring
    real = scoring.build_context

    def flaky(db, on_date=None, **kw):
        if on_date == date(2026, 11, 16):
            raise RuntimeError("store unreadable")
        return real(db, on_date, **kw)
    monkeypatch.setattr(scoring, "build_context", flaky)
    j = client.get("/api/calendar/risk/range?from=2026-11-13&to=2026-11-17&profile=strict").json()
    by = {x["date"]: x for x in j["rows"]}
    assert by["2026-11-16"]["state"] == "UNAVAILABLE" and "store unreadable" in by["2026-11-16"]["reason"]
    assert by["2026-11-16"]["ser"] is None and by["2026-11-16"]["composite_by_profile"] == {}
    assert by["2026-11-17"]["state"] != "UNAVAILABLE" and list(by["2026-11-17"]["composite_by_profile"]) == ["STRICT_P1"]


def test_extreme_ser_with_unknown_sv_is_an_extreme_composite_in_range_and_risk(client, monkeypatch):
    """User amendment of methodology §8 rule 4: an EXTREME component makes the composite
    band EXTREME regardless of the others — with SV UNKNOWN (the module DB has no
    feature_snapshot, as live today) a SER of 85 must not come out as a band-less grey
    UNKNOWN.  The score stays None, the state UNKNOWN, never green; INCOMPLETE (rule 1)
    still wins where the calendar coverage is missing."""
    from backend.eventcal import scoring
    real = scoring.score_session

    def hot(events, session, sessions, **kw):
        out = dict(real(events, session, sessions, **kw))
        out.update(state="OK", score=85.0, score_raw=85.0, band="EXTREME", score_lower_bound=85.0)
        return out
    monkeypatch.setattr(scoring, "score_session", hot)
    j = client.get("/api/calendar/risk/range?from=2026-11-16&to=2026-11-17").json()
    seen = 0
    for x in j["rows"]:
        assert x["sv_state"] == "UNKNOWN" and x["ser_band"] == "EXTREME"
        for c in x["composite_by_profile"].values():
            if c["state"] == "RISK_ASSESSMENT_INCOMPLETE":
                assert c["band"] is None and c["score"] is None
                continue
            seen += 1
            assert c["state"] == "UNKNOWN" and c["band"] == c["band_floor"] == "EXTREME"
            assert c["score"] is None and c["green_eligible"] is False and "EXTREME" in c["display"]
    assert seen, "no profile reached rule 3 in the fixture"
    r = client.get("/api/calendar/risk?date=2026-11-16&horizons=none").json()
    for c in r["composite"].values():
        if c["state"] == "UNKNOWN":
            assert c["band"] == "EXTREME" and "SER" in c["extreme_components"] and c["score"] is None
