"""
tests/test_eventcal_stage5_ops.py — Stage 5 operations
(CALENDAR_EVENT_RISK_SPECIFICATION.md §7 Stage 5; CALENDAR_DATA_QUALITY.md §4/§5;
EVENT_SOURCE_REGISTER.md cadences).  All offline: fake fetchers, simulated clock.

Pins:
  (a) acceptance a — a fixture DB whose US_CPI schedule docs end 2026-12-10
      (built explicitly here; the live DB has since been extended to 2027):
      at a simulated 2026-11-25 the horizon watch flags US_CPI HORIZON_EXPIRING
      (contiguous coverage, 15 sessions), at 2026-11-14 it does not;
  * the gate session-list cliff: the gate's list ends 2026-12-31 (2027 holiday
      list not loaded) -> "NSE 2027 holiday list not loaded: from 2026-12-31
      every profile is blocked by the event gate", STRICT from 2026-12-29 —
      cross-checked against the gate's own window(); fires today (2026-11-14);
  * both feed Calendar Confidence C_health (-0.25 while any is active);
  (b) acceptance b — a source blocked twice in a row goes OK -> STALE ->
      BLOCKED, C_health / CC drop at each step, the scheduler stops fetching
      it, and a manual successful fetch re-enables it;
  * per-source cadence gating (daily / weekly / quarterly since the last LIVE
      attempt), missed-run-on-wake runs ONCE (APScheduler's own run_job with
      the registered options), startup catch-up never double-fetches;
  * per-feed failure isolation (parse / 403 / timeout / unexpected), jobs
      never raise; run_fetch files HTTP 403 as 'blocked';
  * verify-vs-revised accounting (the Fed page's dynamic bytes are 'verified',
      not 'revised'); the weekly verify stamps last_verified via the store's
      verify path; provider-conflict records open and close (never by time);
  * the fast contiguous-coverage merge equals the gate's day-by-day walk.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import random
import re
import shutil
import urllib.error
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
import pytz
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session, sessionmaker

import backend.forecast.registry  # noqa: F401  (tables on the metadata)
import backend.history.vol_features  # noqa: F401
import backend.rules.models  # noqa: F401
from backend.db.models import Base
from backend.eventcal import confidence, conflicts as CF, ingest_run as IR, jobs, service, store
from backend.eventcal.models import (EventConflictV2, EventcalJobRunV2, EventFetchLogV2, EventRevisionV2,
                                     EventV2, ensure_eventcal_triggers)
from backend.eventcal.normalize import normalize_event
from backend.eventcal.sources.base import BaseFetcher, FetchResult, ParseError, run_fetch
from backend.rules import events as EV

IST = pytz.timezone("Asia/Kolkata")
UTC = dt.timezone.utc


def ist(y, mo, d, h=7, mi=30):
    return IST.localize(dt.datetime(y, mo, d, h, mi))


REQUIRED = tuple(EV.load_taxonomy()["gate"]["required_types"])


# ── fixture DB: explicit gate schedule docs (US_CPI ends 2026-12-10) ──────────

def _seed_gate(eng, *, us_cpi_to="2026-12-10", others_to="2027-06-30"):
    docs = []
    for t in REQUIRED:
        docs.append({"doc_id": f"{t}_SCHED_TEST", "event_type": t,
                     "source_url": f"https://example.gov/{t.lower()}-schedule",
                     "published_at": "2025-12-15T00:00:00+00:00",
                     "known_at_basis": "test fixture: schedule document publication time",
                     "covers_from": "2026-01-01", "covers_to": us_cpi_to if t == "US_CPI" else others_to,
                     "title": f"{t} schedule (test fixture)"})
    with eng.begin() as c:
        c.execute(text("INSERT INTO event_schedule_doc_v1 (doc_id, event_type, source_url, published_at, "
                       "known_at_basis, covers_from, covers_to, title) VALUES (:doc_id, :event_type, "
                       ":source_url, :published_at, :known_at_basis, :covers_from, :covers_to, :title)"), docs)
        # one v1 event row: with event_calendar_v1 EMPTY the gate reads the definitions seed instead
        c.execute(text("INSERT INTO event_calendar_v1 (event_type, event_date, event_ts, known_at, doc_id, "
                       "source_url, title) VALUES ('US_CPI', '2026-12-10', '2026-12-10T13:30:00+00:00', "
                       "'2025-12-15T00:00:00+00:00', 'US_CPI_SCHED_TEST', 'https://example.gov/us_cpi-schedule', "
                       "'US CPI (test fixture)')"))
        # the gate's session list starts here (one listing-only bhavcopy date); feed.calendar fills 2026
        c.execute(text("INSERT INTO fo_bhavcopy_row (trade_date, symbol, instrument, expiry, strike, opt_type, "
                       "traded, source_format, source_file, ingested_at) VALUES ('2026-09-01', 'NIFTY', "
                       "'OPTIDX', '2026-09-01', 0.0, 'CE', 0, 'udiff', 't', 'x')"))


@pytest.fixture
def mkdb(tmp_path):
    made = []

    def _make(*, seed_gate=True, **kw):
        p = tmp_path / f"s5_{len(made)}.db"
        eng = create_engine(f"sqlite:///{p}", connect_args={"check_same_thread": False})
        Base.metadata.create_all(eng)
        ensure_eventcal_triggers(eng)
        if seed_gate:
            _seed_gate(eng, **kw)
        with Session(bind=eng) as s:
            IR.register_sources(s)
        made.append(eng)
        return eng
    yield _make
    for e in made:
        e.dispose()
    service._GATE_BASE_CACHE.clear()


@pytest.fixture
def wired(monkeypatch):
    """jobs.* wired to a test engine, a pinned clock and fake feeds."""
    state = {"now": ist(2026, 11, 2)}

    def wire(eng, feeds):
        SL = sessionmaker(bind=eng, autocommit=False, autoflush=False)

        @contextmanager
        def gs():
            s = SL()
            try:
                yield s
                s.commit()
            except Exception:
                s.rollback()
                raise
            finally:
                s.close()
        monkeypatch.setattr(jobs, "get_session", gs)
        monkeypatch.setattr(jobs, "FEEDS", feeds)
        monkeypatch.setattr(jobs, "DETECTIONS", ())       # the real RSS poll is network: never here
        monkeypatch.setattr(jobs, "_now", lambda: state["now"].astimezone(UTC))
        monkeypatch.setattr(store, "utc_now_iso",
                            lambda: state["now"].astimezone(UTC).isoformat(timespec="seconds"))
        return SL
    state["wire"] = wire
    return state


# ── fake fetchers ─────────────────────────────────────────────────────────────

class FakeFetcher(BaseFetcher):
    def __init__(self, ctl, label, source_id, url):
        self.ctl, self.label, self.source_id, self.url = ctl, label, source_id, url
        self.cadence = "weekly"

    def fetch(self) -> FetchResult:
        self.ctl["calls"][self.label] = self.ctl["calls"].get(self.label, 0) + 1
        mode = self.ctl["mode"].get(self.label, "ok")
        if mode == "403":
            raise urllib.error.HTTPError(self.url, 403, "Forbidden", hdrs=None, fp=None)
        if mode == "timeout":
            raise TimeoutError("timed out")
        if mode == "parse":
            raise ParseError(f"{self.source_id}: layout changed")
        if mode == "boom":
            raise RuntimeError("unexpected failure inside the fetcher")
        events = self.ctl["events"][self.label]()
        body = (self.label + "|" + self.ctl["bytes"].get(self.label, "v1")).encode()
        return FetchResult(events=tuple(events), url=self.url, http_status=200,
                           content_sha256=hashlib.sha256(body).hexdigest(), latency_ms=1)


def _events(source_id, etype, dates, *, sha="doc-v1", hour=13, minute=30, status="CONFIRMED", uid=True):
    out = []
    for d in dates:
        out.append(normalize_event(
            event_type=etype, event_date=d, status=status, title=f"{etype} {d} ({source_id})",
            source_id=source_id, source_url=f"https://example.gov/{source_id.lower()}",
            event_ts=dt.datetime.fromisoformat(d).replace(hour=hour, minute=minute, tzinfo=UTC),
            origin_tz="UTC", source_doc_sha256=sha,
            known_at_basis="test", uid_hint=f"{etype}:{d[:7]}:{source_id}" if uid else None))
    return out


def fake_feeds(ctl, spec):
    """spec: [(label, source_id, etype, dates)] -> Feed list + event factories."""
    feeds = []
    for label, sid, etype, dates in spec:
        url = f"https://example.gov/{label.lower()}"
        ctl["events"].setdefault(label, (lambda sid=sid, etype=etype, dates=dates, label=label:
                                         _events(sid, etype, dates, sha=ctl["bytes"].get(label, "v1"))))
        feeds.append(IR.Feed(sid, label, "-", "-", url, None,
                             (lambda label=label, sid=sid, url=url: FakeFetcher(ctl, label, sid, url))))
    return feeds


def new_ctl():
    return {"calls": {}, "mode": {}, "events": {}, "bytes": {}}


STD_SPEC = [
    ("BEA_JSON", "BEA_JSON", "US_GDP", ["2026-11-25", "2026-12-23"]),                 # weekly
    ("MOSPI_ARC", "MOSPI_ARC", "IN_CPI", ["2026-12-12", "2027-01-12"]),               # quarterly
    ("RBI_PRESS_RSS", "RBI_PRESS_RSS", "RBI_MPC", ["2026-12-04"]),                    # daily (register)
]


# ═════════════════════════════════════════════════════════════════════════════
# (a) horizon watch — US_CPI 2026-12-10 at a simulated 2026-11-25
# ═════════════════════════════════════════════════════════════════════════════

def _gh(h):
    return {r["event_type"]: r for r in h["gate_horizons"]}


def test_acceptance_a_us_cpi_horizon_flagged_at_2026_11_25(mkdb):
    eng = mkdb()
    with Session(bind=eng) as s:
        h = service.feed_health(s, now=ist(2026, 11, 25, 10, 0))
        cov = service.coverage(s, on_date=dt.date(2026, 11, 25))
    cpi = _gh(h)["US_CPI"]
    assert cpi["covers_to"] == "2026-12-10"
    assert cpi["contiguous_covered_to"] == "2026-12-10"
    # the same contiguous horizon service.coverage reports
    assert {p["event_type"]: p["contiguous_covered_to"] for p in cov["per_type"]}["US_CPI"] == "2026-12-10"
    assert cpi["warning"] == "HORIZON_EXPIRING"
    assert cpi["sessions_remaining"] == 12 and cpi["sessions_remaining"] <= service.HORIZON_WARN_SESSIONS
    assert "US_CPI" in cpi["message"] and "2026-12-10" in cpi["message"]
    assert any(w["event_type"] == "US_CPI" and w["warning"] == "HORIZON_EXPIRING" for w in h["horizon_warnings"])
    # every other gate type covers to 2027-06-30: no warning
    for t, r in _gh(h).items():
        if t != "US_CPI":
            assert r["warning"] is None, t


def test_us_cpi_not_flagged_while_more_than_15_sessions_remain(mkdb):
    eng = mkdb()
    with Session(bind=eng) as s:
        h = service.feed_health(s, now=ist(2026, 11, 14, 10, 0))
    cpi = _gh(h)["US_CPI"]
    assert cpi["sessions_remaining"] > service.HORIZON_WARN_SESSIONS
    assert cpi["warning"] is None
    assert not any(w["event_type"] == "US_CPI" for w in h["horizon_warnings"])


def test_horizon_uses_contiguous_coverage_not_the_latest_doc(mkdb):
    """A later doc beyond a gap does not extend the horizon: the gate blocks at the gap."""
    eng = mkdb()
    with eng.begin() as c:
        c.execute(text("INSERT INTO event_schedule_doc_v1 (doc_id, event_type, source_url, published_at, "
                       "known_at_basis, covers_from, covers_to, title) VALUES ('US_CPI_2027_TEST', 'US_CPI', "
                       "'https://example.gov/x', '2025-12-15T00:00:00+00:00', 'test', '2027-01-15', '2027-12-31', "
                       "'US_CPI 2027 (gap before it)')"))
    with Session(bind=eng) as s:
        cpi = _gh(service.feed_health(s, now=ist(2026, 11, 25, 10, 0)))["US_CPI"]
    assert cpi["covers_to"] == "2027-12-31"                # the latest doc...
    assert cpi["contiguous_covered_to"] == "2026-12-10"    # ...is not the horizon
    assert cpi["warning"] == "HORIZON_EXPIRING"


def test_horizon_watch_job_logs_and_records_the_us_cpi_warning(mkdb, wired, caplog):
    eng = mkdb()
    wired["wire"](eng, [])
    wired["now"] = ist(2026, 11, 25, 7, 35)
    with caplog.at_level(logging.WARNING, logger="backend.eventcal.jobs"):
        out = jobs.eventcal_horizon_watch_job(trigger="cron")
    assert out["outcome"] == "ok"
    assert any(w["event_type"] == "US_CPI" and w["warning"] == "HORIZON_EXPIRING" for w in out["horizon_warnings"])
    assert "US_CPI HORIZON_EXPIRING" in caplog.text
    assert "NSE 2027 holiday list not loaded" in caplog.text
    with Session(bind=eng) as s:
        runs = list(s.execute(select(EventcalJobRunV2)).scalars())
    assert [(r.job, r.trigger, r.outcome) for r in runs] == [("eventcal_horizon_watch", "cron", "ok")]
    assert "US_CPI" in runs[0].summary


# ── the gate session-list cliff (2027 NSE holiday list not loaded) ────────────

def test_session_list_cliff_warning_fires_today(mkdb):
    eng = mkdb()
    with Session(bind=eng) as s:
        h = service.feed_health(s, now=ist(2026, 11, 14, 10, 0))
    sl = h["gate_session_list"]
    assert sl["session_list_end"] == "2026-12-31"
    assert sl["profile_blocked_from"] == {"BALANCED_P1": "2026-12-30", "RELAXED_P1": "2026-12-31",
                                         "STRICT_P1": "2026-12-29"}
    w = [x for x in h["horizon_warnings"] if x["event_type"] == "GATE_SESSION_LIST"]
    assert len(w) == 1 and w[0]["warning"] == "SESSION_LIST_ENDING"
    assert w[0]["message"].startswith("NSE 2027 holiday list not loaded: from 2026-12-31 every profile is "
                                      "blocked by the event gate")
    assert "STRICT_P1 from 2026-12-29" in w[0]["message"]
    assert "CALENDAR_COMPLETE_YEARS" in w[0]["remedy"]


def test_session_list_cliff_matches_the_gates_own_window(mkdb):
    """window() on the gate's session list: STRICT (3) still evaluable at
    2026-12-28, 'session list ends' from 2026-12-29; RELAXED (1) from 12-31."""
    eng = mkdb(us_cpi_to="2027-06-30")                    # coverage everywhere: only the list end can block
    with Session(bind=eng) as s:
        ss = service.gate_session_list(s, dt.date(2027, 2, 28))
        cal = service.gate_calendar(s)[0]
    assert ss[-1] == dt.date(2026, 12, 31)
    w = cal.window(service.decision_ts(dt.date(2026, 12, 28)), ss, 3)
    assert w.covered_through_offset == 3
    w = cal.window(service.decision_ts(dt.date(2026, 12, 29)), ss, 3)
    assert w.covered_through_offset == 2 and "session list ends" in json.dumps(w.uncovered)
    w = cal.window(service.decision_ts(dt.date(2026, 12, 31)), ss, 1)
    assert w.covered_through_offset == 0


def test_session_list_cliff_quiet_while_far_away(mkdb, monkeypatch):
    eng = mkdb()
    with Session(bind=eng) as s:
        h = service.feed_health(s, now=ist(2026, 10, 15, 10, 0))
    assert h["gate_session_list"]["warning"] is None
    assert not any(x["event_type"] == "GATE_SESSION_LIST" for x in h["horizon_warnings"])


def test_horizon_warnings_feed_c_health(mkdb, monkeypatch):
    """C_health = fraction OK - 0.25 while ANY horizon warning is active."""
    eng = mkdb()
    with Session(bind=eng) as s:
        on = service.feed_health(s, now=ist(2026, 11, 14, 10, 0))      # session-list cliff active
        # a loaded 2027 holiday list (list through 2027-12-31): no cliff; US_CPI not yet within 15 sessions
        far = [d for d in (dt.date(2026, 9, 1) + dt.timedelta(i) for i in range(500))
               if d.weekday() < 5 and d <= dt.date(2027, 12, 31)]
        monkeypatch.setattr(service, "gate_horizon_session_list", lambda db, **k: far)
        off = service.feed_health(s, now=ist(2026, 11, 14, 10, 0))
        cpi = service.feed_health(s, now=ist(2026, 11, 25, 10, 0))     # only US_CPI's warning
    assert off["horizon_warnings"] == []
    assert [w["event_type"] for w in cpi["horizon_warnings"]] == ["US_CPI"]
    v_on, v_off, v_cpi = (confidence.c_health(x)["value"] for x in (on, off, cpi))
    frac = confidence.c_health(off)["fraction_ok"]
    assert v_off == pytest.approx(frac)
    assert v_on == pytest.approx(max(0.0, frac - confidence.HORIZON_WARNING_PENALTY))
    assert v_cpi == pytest.approx(max(0.0, frac - confidence.HORIZON_WARNING_PENALTY))


def test_fast_contiguous_equals_the_gates_day_walk():
    extract = json.loads((__import__("pathlib").Path(__file__).parent / "fixtures"
                          / "eventcal_gate_extract.json").read_text())
    p = lambda v: dt.datetime.fromisoformat(v) if v else None   # noqa: E731
    docs = [EV.ScheduleDoc(r["doc_id"], r["event_type"], r["source_url"], p(r["published_at"]),
                           r["known_at_basis"], dt.date.fromisoformat(r["covers_from"]) if r["covers_from"] else None,
                           dt.date.fromisoformat(r["covers_to"]) if r["covers_to"] else None, r["title"])
            for r in extract["event_schedule_doc_v1"]]
    cal = EV.EventCalendar(docs, [], EV.load_taxonomy())
    rng = random.Random(5)
    for _ in range(120):
        start = dt.date(2020, 1, 1) + dt.timedelta(rng.randrange(0, 2600))
        as_of = dt.datetime(2019, 6, 1, tzinfo=UTC) + dt.timedelta(days=rng.randrange(0, 2800))
        for t in cal.required:
            assert service.contiguous_covered_to(cal, t, start, as_of) == \
                service._contiguous_covered_to(cal, t, start, as_of), (t, start, as_of)


# ═════════════════════════════════════════════════════════════════════════════
# (b) feed-health state machine: OK -> STALE -> BLOCKED, CC drops
# ═════════════════════════════════════════════════════════════════════════════

def _cc(health):
    comp = {"C_cov": {"value": 1.0}, "C_fresh": {"value": 1.0}, "C_status": {"value": 1.0},
            "C_cite": {"value": 1.0}, "C_health": confidence.c_health(health)}
    return confidence.combine(comp)["score_raw"]


ALL_SOURCES_SPEC = [(r["source_id"], r["source_id"], f"T_{r['source_id']}", ["2026-12-15"])
                    for r in IR.REGISTER if r["source_id"] != "BEA_JSON"]


def _no_session_cliff(monkeypatch):
    """A loaded 2027 holiday list: the gate's session list runs through 2027."""
    far = [d for d in (dt.date(2026, 9, 1) + dt.timedelta(i) for i in range(500))
           if d.weekday() < 5 and d <= dt.date(2027, 12, 31)]
    monkeypatch.setattr(service, "gate_horizon_session_list", lambda db, **k: far)


def test_acceptance_b_blocked_twice_ok_stale_blocked_and_cc_drops(mkdb, wired, monkeypatch):
    _no_session_cliff(monkeypatch)                        # isolate C_health from the year-end cliff penalty
    eng = mkdb()
    ctl = new_ctl()
    feeds = fake_feeds(ctl, [("BEA_JSON", "BEA_JSON", "US_GDP", ["2026-11-25", "2026-12-23"])] + ALL_SOURCES_SPEC)
    SL = wired["wire"](eng, feeds)

    def state(now):
        with SL() as s:
            h = service.feed_health(s, now=now)
        row = next(x for x in h["sources"] if x["source_id"] == "BEA_JSON")
        state.n = len(confidence.c_health(h)["sources"])
        return row, confidence.c_health(h)["value"], _cc(h)

    wired["now"] = ist(2026, 11, 2)
    assert jobs.eventcal_refresh_job()["outcome"] == "ok"
    r0, ch0, cc0 = state(wired["now"])
    assert r0["state"] == "OK" and ch0 == pytest.approx(1.0)  # every enabled source live OK, no warning

    ctl["mode"]["BEA_JSON"] = "403"
    wired["now"] = ist(2026, 11, 9)                        # weekly: due again
    out = jobs.eventcal_refresh_job()
    assert out["outcome"] == "partial" and ctl["calls"]["BEA_JSON"] == 2
    r1, ch1, cc1 = state(wired["now"])
    assert r1["state"] == "STALE" and r1["blocked_streak"] == 1
    assert r1["last_fetch"]["outcome"] == "blocked" and r1["last_fetch"]["http_status"] == 403
    assert "second consecutive blocked attempt" in r1["state_reason"]

    wired["now"] = ist(2026, 11, 16)
    jobs.eventcal_refresh_job()
    r2, ch2, cc2 = state(wired["now"])
    assert r2["state"] == "BLOCKED" and r2["blocked_streak"] == 2
    assert "manual re-enable" in r2["state_reason"]

    # Calendar Confidence drops at each step (C_health OK=1 -> STALE=0.5 -> BLOCKED=0 for this source)
    assert ch0 > ch1 > ch2 and cc0 > cc1 > cc2
    n = state.n
    assert ch0 - ch1 == pytest.approx(0.5 / n, abs=1e-3) and ch1 - ch2 == pytest.approx(0.5 / n, abs=1e-3)
    assert cc0 - cc1 == pytest.approx(15 * 0.5 / n, abs=1e-2)

    # a BLOCKED source is never hammered: the scheduler skips it from now on
    wired["now"] = ist(2026, 11, 30)
    out = jobs.eventcal_refresh_job()
    assert ctl["calls"]["BEA_JSON"] == 3
    assert out["plan"]["BEA_JSON"]["run"] is False and "BLOCKED" in out["plan"]["BEA_JSON"]["reason"]
    v = jobs.eventcal_verify_job(trigger="manual")
    assert ctl["calls"]["BEA_JSON"] == 3 and v["plan"]["BEA_JSON"]["run"] is False

    # manual re-enable after review: one successful (CLI-path) fetch -> OK again
    ctl["mode"]["BEA_JSON"] = "ok"
    ctl["bytes"]["BEA_JSON"] = "v2"
    with SL() as s:
        row = IR.run_feed(s, feeds[0])
    assert row["outcome"] in ("ok", "unchanged")
    r3, _, _ = state(wired["now"])
    assert r3["state"] == "OK" and r3["blocked_streak"] == 0


def test_two_feeds_of_one_source_in_one_run_are_one_attempt(mkdb, wired):
    """BLS's two pages blocked in ONE run are one blocked attempt -> STALE, not BLOCKED."""
    eng = mkdb()
    ctl = new_ctl()
    feeds = fake_feeds(ctl, [("BLS/cpi", "BLS_SCHEDULE", "US_CPI", ["2026-12-10"]),
                             ("BLS/empsit", "BLS_SCHEDULE", "US_NFP", ["2026-12-04"])])
    SL = wired["wire"](eng, feeds)
    wired["now"] = ist(2026, 11, 2)
    jobs.eventcal_refresh_job()
    ctl["mode"].update({"BLS/cpi": "403", "BLS/empsit": "403"})
    wired["now"] = ist(2026, 11, 9)
    jobs.eventcal_refresh_job()
    with SL() as s:
        row = next(x for x in service.feed_health(s, now=wired["now"])["sources"]
                   if x["source_id"] == "BLS_SCHEDULE")
    assert row["state"] == "STALE" and row["blocked_streak"] == 1


def test_never_succeeded_source_blocked_at_once(mkdb, wired):
    eng = mkdb()
    ctl = new_ctl()
    ctl["mode"]["BEA_JSON"] = "403"
    SL = wired["wire"](eng, fake_feeds(ctl, STD_SPEC[:1]))
    jobs.eventcal_refresh_job()
    with SL() as s:
        row = next(x for x in service.feed_health(s, now=wired["now"])["sources"] if x["source_id"] == "BEA_JSON")
    assert row["state"] == "BLOCKED" and "never fetched successfully" in row["state_reason"]


def test_run_fetch_files_http_403_as_blocked(mkdb):
    eng = mkdb(seed_gate=False)
    ctl = new_ctl()
    ctl["mode"]["X"] = "403"
    f = FakeFetcher(ctl, "X", "BEA_JSON", "https://example.gov/x")
    with Session(bind=eng) as s:
        with pytest.raises(urllib.error.HTTPError):
            run_fetch(s, f)
        s.commit()
        row = s.execute(select(EventFetchLogV2)).scalar_one()
    assert (row.outcome, row.http_status) == ("blocked", 403) and "403" in row.error


# ═════════════════════════════════════════════════════════════════════════════
# cadence gating, missed runs on wake, startup catch-up
# ═════════════════════════════════════════════════════════════════════════════

def test_cadence_gating_daily_weekly_quarterly(mkdb, wired):
    eng = mkdb()
    ctl = new_ctl()
    wired["wire"](eng, fake_feeds(ctl, STD_SPEC))
    calls = lambda: dict(ctl["calls"])                   # noqa: E731

    wired["now"] = ist(2026, 11, 2)                       # never fetched live: everything due
    out = jobs.eventcal_refresh_job()
    assert calls() == {"BEA_JSON": 1, "MOSPI_ARC": 1, "RBI_PRESS_RSS": 1}
    assert out["outcome"] == "ok"

    wired["now"] = ist(2026, 11, 2, 18, 0)                # same day, later: nothing due
    out = jobs.eventcal_refresh_job()
    assert calls() == {"BEA_JSON": 1, "MOSPI_ARC": 1, "RBI_PRESS_RSS": 1}
    assert out["outcome"] == "nothing_due" and out["feeds"] == []

    # (BEA weekly, MoSPI quarterly, RSS daily) cumulative fetches; the job runs only on these days
    for day, expect in ((3, (1, 1, 2)), (8, (1, 1, 3)), (9, (2, 1, 4)), (10, (2, 1, 5))):
        wired["now"] = ist(2026, 11, day)
        jobs.eventcal_refresh_job()
        assert (ctl["calls"]["BEA_JSON"], ctl["calls"]["MOSPI_ARC"], ctl["calls"]["RBI_PRESS_RSS"]) == expect, day

    wired["now"] = ist(2027, 2, 1)                        # 91 days after 2026-11-02: quarterly not yet due
    out = jobs.eventcal_refresh_job()
    assert ctl["calls"]["MOSPI_ARC"] == 1 and out["plan"]["MOSPI_ARC"]["run"] is False
    wired["now"] = ist(2027, 2, 2)                        # 92 days: due
    jobs.eventcal_refresh_job()
    assert ctl["calls"]["MOSPI_ARC"] == 2


def test_replays_and_failures_count_for_cadence_as_live_attempts_only(mkdb, wired):
    """An offline-fixture replay is not a live attempt (still due); a failed
    live attempt IS an attempt (no hammering until the next cadence slot)."""
    eng = mkdb()
    ctl = new_ctl()
    SL = wired["wire"](eng, fake_feeds(ctl, STD_SPEC[:1]))
    with SL() as s:
        store.ingest(s, source_id="BEA_JSON", url="fixture:bea_release_dates.json (replay)",
                     events=_events("BEA_JSON", "US_GDP", ["2026-11-25"]), fetched_at=ist(2026, 11, 1))
        s.commit()
        assert jobs.source_plan(s, ist(2026, 11, 2), jobs.FEEDS)["BEA_JSON"]["run"] is True
    ctl["mode"]["BEA_JSON"] = "timeout"
    wired["now"] = ist(2026, 11, 2)
    jobs.eventcal_refresh_job()
    wired["now"] = ist(2026, 11, 5)
    jobs.eventcal_refresh_job()
    assert ctl["calls"]["BEA_JSON"] == 1


def test_scheduler_registers_eventcal_jobs_with_wake_safe_options():
    import backend.main as main_mod
    from apscheduler.triggers.cron import CronTrigger
    from backend.settings import get_settings
    logging.disable(logging.INFO)
    try:
        sch = main_mod._build_scheduler(get_settings())
        jobs_ = {j.id: j for j in sch.get_jobs()}
    finally:
        logging.disable(logging.NOTSET)
    expect = {"eventcal_refresh": ("7", "30", "mon-sun"), "eventcal_horizon_watch": ("7", "35", "mon-sun"),
              "eventcal_verify": ("8", "0", "sun")}
    for jid, (h, m, dow) in expect.items():
        j = jobs_[jid]
        assert isinstance(j.trigger, CronTrigger)
        f = {x.name: str(x) for x in j.trigger.fields}
        assert (f["hour"], f["minute"], f["day_of_week"]) == (h, m, dow), jid
        assert j.misfire_grace_time is None and j.coalesce is True and j.max_instances == 1, jid
        assert j.kwargs == {"trigger": "cron"}
        assert str(j.trigger.timezone) == "Asia/Kolkata"


def test_missed_runs_during_sleep_run_once_on_wake(mkdb, wired):
    """APScheduler's own machinery with the registered options: the laptop
    slept through 4 daily 07:30 runs -> coalesce folds them into ONE run on
    wake (misfire_grace_time=None: not dropped); that run fetches each due
    source once; the startup catch-up and a second trigger fetch nothing."""
    import backend.main as main_mod
    from apscheduler.events import EVENT_JOB_MISSED
    from apscheduler.executors.base import run_job
    from backend.settings import get_settings
    eng = mkdb()
    ctl = new_ctl()
    SL = wired["wire"](eng, fake_feeds(ctl, STD_SPEC))
    with SL() as s:                                       # a verify pass already ran this week
        s.add(EventcalJobRunV2(job="eventcal_verify", trigger="cron", started_at="2026-11-15T02:30:00+00:00",
                               finished_at="2026-11-15T02:31:00+00:00", outcome="ok", summary="{}"))
        s.commit()

    logging.disable(logging.INFO)
    try:
        sch = main_mod._build_scheduler(get_settings())
        job = {j.id: j for j in sch.get_jobs()}["eventcal_refresh"]
    finally:
        logging.disable(logging.NOTSET)
    slept_from, wake = ist(2026, 11, 16, 7, 0), ist(2026, 11, 19, 9, 10)
    run_times, t = [], job.trigger.get_next_fire_time(None, slept_from)
    while t is not None and t <= wake:
        run_times.append(t)
        t = job.trigger.get_next_fire_time(t, wake)
    assert len(run_times) == 4                           # 16th, 17th, 18th, 19th 07:30
    if job.coalesce:                                     # the scheduler's own _process_jobs rule
        run_times = run_times[-1:]
    wired["now"] = wake
    events = run_job(job, "default", run_times, "apscheduler.test")
    assert not any(e.code == EVENT_JOB_MISSED for e in events)
    assert ctl["calls"] == {"BEA_JSON": 1, "MOSPI_ARC": 1, "RBI_PRESS_RSS": 1}

    out = jobs.eventcal_startup_catchup()                # the same wake also restarted the app
    assert ctl["calls"] == {"BEA_JSON": 1, "MOSPI_ARC": 1, "RBI_PRESS_RSS": 1}
    assert out["refresh"]["outcome"] == "nothing_due" and out["verify"]["outcome"] == "not_due"
    run_job(job, "default", [wake], "apscheduler.test")  # a second trigger: still nothing due
    assert ctl["calls"] == {"BEA_JSON": 1, "MOSPI_ARC": 1, "RBI_PRESS_RSS": 1}

    # with APScheduler's DEFAULT 1 s grace the run would have been dropped
    dropped = SimpleNamespace(id="x", misfire_grace_time=1, func=job.func, args=(), kwargs={"trigger": "cron"})
    ev = run_job(dropped, "default", [IST.localize(dt.datetime(2026, 11, 1, 7, 30))], "apscheduler.test")
    assert [e.code for e in ev] == [EVENT_JOB_MISSED]


def test_startup_catchup_runs_each_job_at_most_as_due(mkdb, wired):
    eng = mkdb()
    ctl = new_ctl()
    SL = wired["wire"](eng, fake_feeds(ctl, STD_SPEC[:1]))
    wired["now"] = ist(2026, 11, 2, 9, 0)
    out = jobs.eventcal_startup_catchup()
    assert out["refresh"]["outcome"] == "ok"
    assert out["horizon_watch"]["outcome"] == "ok"
    assert out["verify"]["outcome"] == "ok"               # no verify on record
    assert ctl["calls"]["BEA_JSON"] == 2                  # refresh + verify re-fetch

    wired["now"] = ist(2026, 11, 2, 11, 0)                # a --reload restart the same morning
    out = jobs.eventcal_startup_catchup()
    assert out["refresh"]["outcome"] == "nothing_due"
    assert out["horizon_watch"]["outcome"] == "not_due"
    assert out["verify"]["outcome"] == "not_due"
    assert ctl["calls"]["BEA_JSON"] == 2

    with SL() as s:
        runs = [(r.job, r.trigger) for r in s.execute(select(EventcalJobRunV2).order_by(EventcalJobRunV2.id)).scalars()]
    # the no-op startup refresh leaves no audit row
    assert runs == [("eventcal_refresh", "startup"), ("eventcal_horizon_watch", "startup"),
                    ("eventcal_verify", "startup")]

    wired["now"] = ist(2026, 11, 8, 8, 0)                 # Sunday cron verify < 7 days later: runs (cron)
    assert jobs.eventcal_verify_job(trigger="cron")["outcome"] == "ok"
    wired["now"] = ist(2026, 11, 8, 9, 0)                 # same wake: startup + cron double -> skip
    assert jobs.eventcal_verify_job(trigger="cron")["outcome"] == "skipped"
    wired["now"] = ist(2026, 11, 3, 9, 0)
    with SL() as s:
        assert jobs.horizon_watch_due(s, wired["now"])[0] is True


# ═════════════════════════════════════════════════════════════════════════════
# failure isolation; jobs never raise
# ═════════════════════════════════════════════════════════════════════════════

def test_per_feed_failure_isolation(mkdb, wired, caplog):
    eng = mkdb()
    ctl = new_ctl()
    spec = [("BEA_JSON", "BEA_JSON", "US_GDP", ["2026-11-25"]),
            ("BLS/cpi", "BLS_SCHEDULE", "US_CPI", ["2026-12-10"]),
            ("FED_FOMC", "FED_FOMC", "US_FOMC", ["2026-12-09"]),
            ("ECB_GC_CALENDAR", "ECB_GC_CALENDAR", "ECB_GC", ["2026-12-17"]),
            ("BOE_MPC_DATES", "BOE_MPC_DATES", "BOE_MPC", ["2026-12-17"])]
    ctl["mode"].update({"BEA_JSON": "parse", "BLS/cpi": "403", "FED_FOMC": "timeout", "ECB_GC_CALENDAR": "boom"})
    SL = wired["wire"](eng, fake_feeds(ctl, spec))
    with caplog.at_level(logging.INFO, logger="backend.eventcal.jobs"):
        out = jobs.eventcal_refresh_job()
    assert out["outcome"] == "partial"
    by = {r["label"]: r for r in out["feeds"]}
    assert by["BOE_MPC_DATES"]["outcome"] == "ok" and by["BOE_MPC_DATES"]["new"] == 1
    for lbl in ("BEA_JSON", "BLS/cpi", "FED_FOMC", "ECB_GC_CALENDAR"):
        assert by[lbl]["outcome"] == "FAILED"
        assert re.search(rf"{re.escape(lbl)}: FAILED", caplog.text)
    with SL() as s:
        logs = {r.source_id: r.outcome for r in s.execute(select(EventFetchLogV2)).scalars()}
        heads = [h.source_id for h in s.execute(select(EventV2)).scalars()]
        run = s.execute(select(EventcalJobRunV2)).scalar_one()
    assert logs == {"BEA_JSON": "parse_failed", "BLS_SCHEDULE": "blocked", "FED_FOMC": "timeout",
                    "ECB_GC_CALENDAR": "parse_failed", "BOE_MPC_DATES": "ok"}
    assert heads == ["BOE_MPC_DATES"]                    # the failures wrote no events
    assert run.outcome == "partial"


def test_jobs_never_raise(mkdb, wired, monkeypatch):
    eng = mkdb()
    wired["wire"](eng, [])

    @contextmanager
    def broken():
        raise RuntimeError("database is locked")
        yield  # pragma: no cover
    monkeypatch.setattr(jobs, "get_session", broken)
    for fn in (jobs.eventcal_refresh_job, jobs.eventcal_verify_job, jobs.eventcal_horizon_watch_job):
        out = fn(trigger="cron")
        assert out["outcome"] == "failed" and "database is locked" in out["error"]
    out = jobs.eventcal_startup_catchup()                # never raises either
    assert out["refresh"]["outcome"] == "failed"
    assert jobs._LOCK.acquire(blocking=False)             # the lock was released every time
    jobs._LOCK.release()


# ═════════════════════════════════════════════════════════════════════════════
# verify vs revised accounting; the weekly verify pass; conflicts
# ═════════════════════════════════════════════════════════════════════════════

def test_summary_splits_verified_from_revised(mkdb, wired):
    eng = mkdb(seed_gate=False)
    ctl = new_ctl()
    dates = ["2026-12-09", "2027-01-27", "2027-03-17"]
    feeds = fake_feeds(ctl, [("FED_FOMC", "FED_FOMC", "US_FOMC", dates)])
    SL = wired["wire"](eng, feeds)
    with SL() as s:
        r1 = IR.run_feed(s, feeds[0])
        ctl["bytes"]["FED_FOMC"] = "v2-dynamic-bytes"      # page bytes changed, every material field identical
        r2 = IR.run_feed(s, feeds[0])
        ctl["bytes"]["FED_FOMC"] = "v3"
        moved = dates[:2] + ["2027-03-18"]
        ctl["events"]["FED_FOMC"] = lambda: _events("FED_FOMC", "US_FOMC", moved, sha="v3")
        r3 = IR.run_feed(s, feeds[0])
    assert (r1["new"], r1["revised"], r1["verified"], r1["unchanged"]) == (3, 0, 0, 0)
    assert (r2["new"], r2["revised"], r2["verified"], r2["unchanged"]) == (0, 0, 3, 0)
    assert (r3["new"], r3["revised"], r3["verified"], r3["unchanged"]) == (0, 1, 2, 0)
    assert r3["revised_by_kind"] == {"date_change": 1}
    text_ = IR.format_summary([r2, r3])
    assert re.search(r"FED_FOMC\s+ok\s+3\s+0\s+0\s+0\s+3", text_)
    assert "revised 1, unchanged 0, verified 5" in text_


def test_cli_fomc_dynamic_bytes_print_as_verified_not_revised(tmp_path, capsys):
    """The live symptom: the Fed page's dynamic bytes gave 57 'revised' that
    were verify revisions.  Replayed through the CLI with only the bytes
    changed: 0 revised, 57 verified."""
    from scripts import eventcal_ingest
    fx = tmp_path / "fixtures"
    shutil.copytree(eventcal_ingest.FIXTURES, fx)
    dbp = tmp_path / "fomc.db"
    assert eventcal_ingest.main(["--db", str(dbp), "--offline-fixtures", "--fixtures-dir", str(fx),
                                 "--source", "FED_FOMC"]) == 0
    capsys.readouterr()
    raw = (fx / "fomc_calendar.html").read_bytes() + b"\n<!-- dynamic token 8f3a -->\n"
    (fx / "fomc_calendar.html").write_bytes(raw)
    man = (fx / "MANIFEST.toml").read_text()
    man, n = re.subn(r'(\[fomc_calendar\][^\[]*?sha256 = ")[0-9a-f]+(")',
                     lambda m: m.group(1) + hashlib.sha256(raw).hexdigest() + m.group(2), man, count=1)
    assert n == 1
    (fx / "MANIFEST.toml").write_text(man)
    assert eventcal_ingest.main(["--db", str(dbp), "--offline-fixtures", "--fixtures-dir", str(fx),
                                 "--source", "FED_FOMC"]) == 0
    out = capsys.readouterr().out
    assert re.search(r"FED_FOMC\s+ok\s+57\s+0\s+0\s+0\s+57", out), out
    assert "events new 0, revised 0, unchanged 0, verified 57" in out


def test_weekly_verify_stamps_last_verified_via_the_store_verify_path(mkdb, wired):
    eng = mkdb()
    ctl = new_ctl()
    SL = wired["wire"](eng, fake_feeds(ctl, STD_SPEC[:1]))
    wired["now"] = ist(2026, 11, 2)
    jobs.eventcal_refresh_job()
    with SL() as s:
        assert all(h.last_verified is None for h in s.execute(select(EventV2)).scalars())
    wired["now"] = ist(2026, 11, 8, 8, 0)
    out = jobs.eventcal_verify_job(trigger="cron")       # content byte-identical: the sha short-circuit is skipped
    assert out["outcome"] == "ok" and out["head_drift"] == []
    row = out["feeds"][0]
    assert (row["new"], row["revised"], row["verified"], row["unchanged"]) == (0, 0, 2, 0)
    stamp = wired["now"].astimezone(UTC).isoformat(timespec="seconds")
    with SL() as s:
        heads = list(s.execute(select(EventV2)).scalars())
        assert {h.last_verified for h in heads} == {stamp}
        assert {h.status for h in heads} == {"CONFIRMED"}
        revs = list(s.execute(select(EventRevisionV2).where(EventRevisionV2.change_kind == "verify")).scalars())
        assert len(revs) == 2 and all(r.change_note == store.VERIFY_NOTE for r in revs)
    # a normal refresh of identical content is still 'unchanged' with zero revisions (Stage-2 b)
    wired["now"] = ist(2026, 11, 16)
    out = jobs.eventcal_refresh_job()
    assert out["feeds"][0]["outcome"] == "unchanged" and out["feeds"][0]["verified"] == 0


def test_verify_keeps_a_revised_flag_and_never_downgrades(mkdb):
    eng = mkdb(seed_gate=False)
    with Session(bind=eng) as s:
        store.ingest(s, source_id="BEA_JSON", url="u", events=_events("BEA_JSON", "US_GDP", ["2026-11-25"]),
                     fetched_at=ist(2026, 11, 1))
        moved = _events("BEA_JSON", "US_GDP", ["2026-11-26"])     # same uid_hint (month), date moved
        store.ingest(s, source_id="BEA_JSON", url="u", events=moved, fetched_at=ist(2026, 11, 2))
        h = s.execute(select(EventV2)).scalar_one()
        assert h.status == "REVISED"
        log = store.ingest(s, source_id="BEA_JSON", url="u", events=moved, fetched_at=ist(2026, 11, 8), verify=True)
        assert store.revision_kind_counts(s, log.id) == {"verify": 1}
        assert h.status == "REVISED" and h.last_verified is not None


def _manual(s, *, date, ts_hour=13, minute=30, uid=None, note="test", status="CONFIRMED", etype="US_CPI"):
    from backend.eventcal.sources import manual as M
    M.ensure_manual_source(s, category="TEST", name="manual test", basis_tier=1, country="US",
                           url="https://example.gov/basis")
    return M.manual_entry(s, category="TEST", entered_by="tester", basis_url="https://example.gov/basis",
                          reason=note, event_type=etype, event_date=date, status=status, title="manual",
                          event_ts=dt.datetime.fromisoformat(date).replace(hour=ts_hour, minute=minute, tzinfo=UTC),
                          origin_tz="UTC", uid_hint=uid)


def test_verify_records_and_closes_provider_conflicts(mkdb, wired):
    eng = mkdb()
    ctl = new_ctl()
    SL = wired["wire"](eng, fake_feeds(ctl, [("BLS/cpi", "BLS_SCHEDULE", "US_CPI", ["2026-12-10"])]))
    wired["now"] = ist(2026, 11, 2)
    jobs.eventcal_refresh_job()
    with SL() as s:                                      # a manual entry asserting the print two days later
        _manual(s, date="2026-12-12", uid="US_CPI:manual-1")
        s.commit()
        h = service.feed_health(s, now=wired["now"])
    oc = h["open_conflicts"]
    assert len(oc) == 1 and oc[0]["kind"] == "date_disagreement" and oc[0]["recorded"] is False

    wired["now"] = ist(2026, 11, 8, 8, 0)
    out = jobs.eventcal_verify_job(trigger="cron")
    assert len(out["conflicts"]["opened"]) == 1 and out["conflicts"]["open"] == 1
    with SL() as s:
        oc = service.feed_health(s, now=wired["now"])["open_conflicts"]
        assert len(oc) == 1 and oc[0]["recorded"] is True and oc[0]["opened_at"]
        # time alone never closes it
    wired["now"] = ist(2026, 11, 15, 8, 0)
    out = jobs.eventcal_verify_job(trigger="cron")
    assert out["conflicts"]["opened"] == [] and out["conflicts"]["closed"] == [] and out["conflicts"]["open"] == 1

    with SL() as s:                                      # the operator re-confirms the BLS date, with basis
        _manual(s, date="2026-12-10", uid="US_CPI:manual-1", note="BLS schedule re-read: Dec 10")
        s.commit()
    wired["now"] = ist(2026, 11, 22, 8, 0)
    out = jobs.eventcal_verify_job(trigger="cron")
    assert len(out["conflicts"]["closed"]) == 1 and out["conflicts"]["open"] == 0
    with SL() as s:
        acts = [(r.action, r.entered_by) for r in s.execute(select(EventConflictV2).order_by(EventConflictV2.id)).scalars()]
        assert acts == [("opened", "job:eventcal_verify"), ("closed", "job:eventcal_verify")]
        assert service.feed_health(s, now=wired["now"])["open_conflicts"] == []
        with pytest.raises(Exception, match="append-only"):
            s.execute(text("UPDATE event_conflict_v2 SET action = 'closed'"))
        s.rollback()
        with pytest.raises(Exception, match="append-only"):
            s.execute(text("DELETE FROM eventcal_job_run_v2"))


def test_conflict_kinds_time_cancel_and_within_head(mkdb):
    eng = mkdb(seed_gate=False)
    with Session(bind=eng) as s:
        # cross-head time disagreement (> 30 min), same date
        store.ingest(s, source_id="FED_FOMC", url="u", events=_events("FED_FOMC", "US_FOMC", ["2026-12-09"], hour=19, minute=0))
        _manual(s, date="2026-12-09", ts_hour=20, minute=0, uid="US_FOMC:manual", etype="US_FOMC")
        # within 30 min: no conflict
        store.ingest(s, source_id="ECB_GC_CALENDAR", url="u",
                     events=_events("ECB_GC_CALENDAR", "ECB_GC", ["2026-12-17"], hour=13, minute=15))
        _manual(s, date="2026-12-17", ts_hour=13, minute=40, uid="ECB_GC:manual", etype="ECB_GC")
        # cancel vs scheduled (same date)
        store.ingest(s, source_id="BOE_MPC_DATES", url="u", events=_events("BOE_MPC_DATES", "BOE_MPC", ["2026-12-17"]))
        _manual(s, date="2026-12-17", uid="BOE_MPC:manual", etype="BOE_MPC", status="CANCELLED")
        # within-head: a second source WITHOUT uid hint matches the (type, date) head, different time
        store.ingest(s, source_id="BOJ_MPM_SCHEDULE", url="u",
                     events=_events("BOJ_MPM_SCHEDULE", "BOJ_MPM", ["2026-12-18"], hour=3, uid=False))
        store.ingest(s, source_id="OTHER_SRC", url="u",
                     events=_events("OTHER_SRC", "BOJ_MPM", ["2026-12-18"], hour=5, uid=False))
        s.commit()
        found = {(c["event_type"], c["kind"], c["within_head"]) for c in CF.detect_conflicts(s)}
    assert found == {("US_FOMC", "time_disagreement", False), ("BOE_MPC", "cancel_vs_scheduled", False),
                     ("BOJ_MPM", "time_disagreement", True)}


def test_later_manual_correction_resolves_a_within_head_disagreement(mkdb):
    eng = mkdb(seed_gate=False)
    with Session(bind=eng) as s:
        store.ingest(s, source_id="FED_FOMC", url="u",
                     events=_events("FED_FOMC", "US_FOMC", ["2026-12-09"], hour=19, minute=0, uid=False))
        uid = s.execute(select(EventV2.event_uid)).scalar_one()
        _manual(s, date="2026-12-09", ts_hour=20, minute=0, uid=uid, etype="US_FOMC")  # correction of that head
        s.commit()
        assert CF.detect_conflicts(s) == []
        # the fetcher re-asserts its old time AFTER the correction: now it is a conflict
        store.ingest(s, source_id="FED_FOMC", url="u2",
                     events=_events("FED_FOMC", "US_FOMC", ["2026-12-09"], hour=19, minute=0, uid=False, sha="v2"))
        s.commit()
        assert [c["kind"] for c in CF.detect_conflicts(s)] == ["time_disagreement"]


def test_head_consistency_detects_drift(mkdb):
    eng = mkdb(seed_gate=False)
    with Session(bind=eng) as s:
        store.ingest(s, source_id="BEA_JSON", url="u", events=_events("BEA_JSON", "US_GDP", ["2026-11-25"]))
        s.commit()
        assert jobs.head_consistency(s) == []
        s.execute(text("UPDATE event_v2 SET event_date = '2026-11-27'"))   # heads are not trigger-protected
        drift = jobs.head_consistency(s)
    assert drift and drift[0]["fields"] == ["event_date"]


def test_shared_ingest_path_is_the_clis(mkdb):
    """The scheduler and the CLI run the same objects: one feed table, one register."""
    from scripts import eventcal_ingest
    assert eventcal_ingest.FEEDS is IR.FEEDS and eventcal_ingest.REGISTER is IR.REGISTER
    assert jobs.FEEDS is IR.FEEDS
    assert {f.source_id for f in IR.FEEDS} <= {r["source_id"] for r in IR.REGISTER}
