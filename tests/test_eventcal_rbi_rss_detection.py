"""
tests/test_eventcal_rbi_rss_detection.py — the RBI_PRESS_RSS detection poll
(ingest_run.run_detection; EVENT_SOURCE_REGISTER.md #5 "RBI RSS filter every
run"; EVENT_RISK_SCORING_METHODOLOGY.md C_health "every enabled source counts").

The channel asserts no forward calendar, so it is never a FEEDS row: each poll
writes exactly ONE event_fetch_log_v2 row (events_seen = MPC-related items,
new/revised 0) and never an event_v2 head or revision.  All offline: the
saved feed tests/fixtures/eventcal/rbi_press_rss.xml, fetch_items patched for
the live path, a simulated clock.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import io
import urllib.error
from contextlib import contextmanager

import pytest
import pytz
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker

import backend.forecast.registry  # noqa: F401  (tables on the metadata)
import backend.history.vol_features  # noqa: F401
import backend.rules.models  # noqa: F401
from backend.db.models import Base
from backend.eventcal import confidence, ingest_run as IR, jobs, service
from backend.eventcal.models import (EventFetchLogV2, EventRevisionV2, EventSourceV2, EventV2,
                                     ensure_eventcal_triggers)
from backend.eventcal.sources import rbi as rbi_mod
from backend.eventcal.sources.base import ParseError

IST = pytz.timezone("Asia/Kolkata")
UTC = dt.timezone.utc
SID = "RBI_PRESS_RSS"
FIXTURE = IR.FIXTURES / "rbi_press_rss.xml"
RAW = FIXTURE.read_bytes()
SHA = hashlib.sha256(RAW).hexdigest()
ITEMS = rbi_mod.parse_rss(RAW)
N_MPC = len(rbi_mod.mpc_related(ITEMS))
# the saved feed (2026-11-13) carries no MPC-related release; this variant adds one
MPC_TITLE = "Resolution of the Monetary Policy Committee (MPC) December 2-4, 2026"
MPC_RAW = RAW.replace(b"<item>", (f"<item><title><![CDATA[{MPC_TITLE}]]></title>"
                                  "<link>https://www.rbi.org.in/Scripts/BS_PressReleaseDisplay.aspx?prid=1</link>"
                                  "<pubDate>Fri, 04 Dec 2026 10:00:00</pubDate></item>").encode() + b"<item>", 1)
MANIFEST_AT = dt.datetime.fromisoformat(IR.manifest()["rbi_press_rss"]["fetched_at_utc"].replace("Z", "+00:00"))


def ist(y, mo, d, h=7, mi=30):
    return IST.localize(dt.datetime(y, mo, d, h, mi))


@pytest.fixture
def eng(tmp_path):
    e = create_engine(f"sqlite:///{tmp_path / 'rss.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(e)
    ensure_eventcal_triggers(e)
    with Session(bind=e) as s:
        IR.register_sources(s)
    yield e
    e.dispose()
    service._GATE_BASE_CACHE.clear()


@pytest.fixture
def live(monkeypatch):
    """RbiPressRss.fetch_items patched: no network; ctl['mode'] picks a failure."""
    ctl = {"calls": 0, "mode": None, "raw": RAW}

    def fetch_items(self):
        ctl["calls"] += 1
        m = ctl["mode"]
        if m == "parse":
            raise ParseError(f"{SID}: zero <item> entries — feed layout changed")
        if m in ("403", "500"):
            raise urllib.error.HTTPError(self.url, int(m), "x", {}, io.BytesIO(b""))
        if m == "urlerror":
            raise urllib.error.URLError("nodename nor servname provided")
        if m == "timeout":
            raise TimeoutError("The read operation timed out")
        if m == "oserror":
            raise OSError("connection reset")
        raw = ctl["raw"]
        return rbi_mod.parse_rss(raw), hashlib.sha256(raw).hexdigest(), 200
    monkeypatch.setattr(rbi_mod.RbiPressRss, "fetch_items", fetch_items)
    return ctl


def _logs(s):
    return list(s.execute(select(EventFetchLogV2).where(EventFetchLogV2.source_id == SID)
                          .order_by(EventFetchLogV2.id)).scalars())


def _no_events(s):
    assert s.execute(select(func.count()).select_from(EventV2)).scalar_one() == 0
    assert s.execute(select(func.count()).select_from(EventRevisionV2)).scalar_one() == 0


def _state(s, now):
    h = service.feed_health(s, now=now)
    return {x["source_id"]: x for x in h["sources"]}[SID], h


# ── offline replay ────────────────────────────────────────────────────────────

def test_fixture_has_mpc_items_and_detection_is_registered_not_a_feed():
    assert len(ITEMS) > 0 and N_MPC == 0
    assert len(rbi_mod.mpc_related(rbi_mod.parse_rss(MPC_RAW))) == 1
    assert SID in IR.DETECTION_SOURCE_IDS and SID in IR.KNOWN_SOURCE_IDS
    assert SID not in {f.source_id for f in IR.FEEDS}       # never through run_fetch / store.ingest


def test_offline_replay_writes_one_log_row_and_zero_events(eng):
    with Session(bind=eng) as s:
        row = IR.run_detection(s, offline_path=FIXTURE)
        logs = _logs(s)
        _no_events(s)
    assert row["outcome"] == "ok" and row["kind"] == "detection"
    assert (row["seen"], row["new"], row["revised"]) == (N_MPC, 0, 0)
    assert row["items"] == len(ITEMS) and len(row["mpc_related"]) == min(N_MPC, IR.MATCHES_KEPT)
    (log,) = logs
    assert log.outcome == "ok" and log.content_sha256 == SHA
    assert (log.events_seen, log.events_new, log.events_revised) == (N_MPC, 0, 0)
    assert log.url.startswith(IR.REPLAY_URL_PREFIX + "rbi_press_rss.xml")
    assert dt.datetime.fromisoformat(log.fetched_at) == MANIFEST_AT
    assert log.id == row["fetch_log_id"]


def test_second_identical_replay_is_unchanged(eng):
    with Session(bind=eng) as s:
        IR.run_detection(s, offline_path=FIXTURE)
        row = IR.run_detection(s, offline_path=FIXTURE)
        logs = _logs(s)
        _no_events(s)
    assert row["outcome"] == "unchanged"
    assert [r.outcome for r in logs] == ["ok", "unchanged"]
    assert logs[1].events_seen == N_MPC and (logs[1].events_new, logs[1].events_revised) == (0, 0)


def test_live_unchanged_compares_with_live_rows_only(eng, live):
    t = ist(2026, 11, 14).astimezone(UTC)
    with Session(bind=eng) as s:
        IR.run_detection(s, offline_path=FIXTURE)                 # a replay of the same bytes ...
        first = IR.run_detection(s, fetched_at=t)                # ... does not make a live poll 'unchanged'
        second = IR.run_detection(s, fetched_at=t + dt.timedelta(hours=1))
        live["raw"] = RAW.replace(b"</channel>", b"<!-- x --></channel>", 1)
        third = IR.run_detection(s, fetched_at=t + dt.timedelta(hours=2))
        logs = _logs(s)
        _no_events(s)
    assert (first["outcome"], second["outcome"], third["outcome"]) == ("ok", "unchanged", "ok")
    assert [r.url == rbi_mod.RSS_URL for r in logs] == [False, True, True, True]
    assert all(r.latency_ms is not None for r in logs[1:])


def test_mpc_item_is_counted_and_recorded_but_no_event_is_written(eng, live):
    live["raw"] = MPC_RAW
    with Session(bind=eng) as s:
        row = IR.run_detection(s, fetched_at=ist(2026, 12, 4, 10, 30).astimezone(UTC))
        (log,) = _logs(s)
        _no_events(s)
    assert row["outcome"] == "ok" and row["seen"] == 1 and (row["new"], row["revised"]) == (0, 0)
    assert [m["title"] for m in row["mpc_related"]] == [MPC_TITLE]
    assert (log.events_seen, log.events_new, log.events_revised) == (1, 0, 0)


def test_malformed_replay_is_parse_failed_and_replay_only(eng, tmp_path):
    bad = tmp_path / "rbi_press_rss.xml"                     # no MANIFEST.toml next to it
    bad.write_bytes(b"<html>not a feed</html>")
    with Session(bind=eng) as s:
        row = IR.run_detection(s, offline_path=bad)
        (log,) = _logs(s)
        st, _ = _state(s, ist(2026, 11, 14))
        _no_events(s)
    assert row["outcome"] == "FAILED" and "ParseError" in row["error"]
    assert log.outcome == "parse_failed" and log.url.startswith(IR.REPLAY_URL_PREFIX)
    assert st["state"] == "REPLAY_ONLY"


# ── live failures: run_fetch's failure contract, never raised ────────────────

@pytest.mark.parametrize("mode,outcome,http,state", [
    ("parse", "parse_failed", None, "PARSE_FAILED"),
    ("403", "blocked", 403, "BLOCKED"),                       # never succeeded: BLOCKED at once
    ("500", "timeout", 500, "STALE"),
    ("urlerror", "timeout", None, "STALE"),
    ("timeout", "timeout", None, "STALE"),
    ("oserror", "timeout", None, "STALE"),
])
def test_live_failure_records_the_failure_state(eng, live, mode, outcome, http, state):
    live["mode"] = mode
    t = ist(2026, 11, 14)
    with Session(bind=eng) as s:
        row = IR.run_detection(s, fetched_at=t.astimezone(UTC))   # must not raise
        s.rollback()                                               # the failure row was COMMITTED
        (log,) = _logs(s)
        st, _ = _state(s, t + dt.timedelta(minutes=5))
        _no_events(s)
    assert row["outcome"] == "FAILED" and row["fetch_log_id"] is None
    assert (log.outcome, log.http_status) == (outcome, http) and log.url == rbi_mod.RSS_URL
    assert st["state"] == state, st


def test_unexpected_error_after_fetch_still_logs_a_failure(eng, live, monkeypatch):
    def boom(items):
        raise RuntimeError("filter exploded")
    monkeypatch.setattr(rbi_mod, "mpc_related", boom)
    with Session(bind=eng) as s:
        row = IR.run_detection(s, fetched_at=ist(2026, 11, 14).astimezone(UTC))
        (log,) = _logs(s)
    assert row["outcome"] == "FAILED" and log.outcome == "parse_failed" and "filter exploded" in log.error


# ── health / confidence read the rows with no special casing ─────────────────

def test_health_transitions_never_fetched_replay_only_ok(eng, live):
    t = ist(2026, 11, 14)
    with Session(bind=eng) as s:
        st, h = _state(s, t)
        assert st["state"] == "NEVER_FETCHED"
        assert any(p["source_id"] == SID and p["state"] == "NEVER_FETCHED"
                   for p in confidence.c_health(h)["sources"])
        IR.run_detection(s, offline_path=FIXTURE)
        st, _ = _state(s, t)
        assert st["state"] == "REPLAY_ONLY" and st["last_success"] is None
        IR.run_detection(s, fetched_at=t.astimezone(UTC))
        st, h = _state(s, t + dt.timedelta(minutes=1))
        assert st["state"] == "OK", st
        assert st["last_success"]["url"] == rbi_mod.RSS_URL
        assert st["last_success"]["events_seen"] == N_MPC
        ch = confidence.c_health(h)
        assert {p["source_id"]: p["state"] for p in ch["sources"]}[SID] == "OK"
        assert SID not in {x["source_id"] for x in confidence.gate_feed_not_ok(ch, ("RBI_MPC",), h)}
        # daily cadence: two missed windows -> STALE (the generic rule)
        st, _ = _state(s, t + dt.timedelta(days=3))
        assert st["state"] == "STALE"


# ── the scheduler: planned daily, run once per IST day, never in verify ──────

@pytest.fixture
def wired(eng, monkeypatch):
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
    monkeypatch.setattr(jobs, "FEEDS", [])                  # only the detection channel
    monkeypatch.setattr(jobs, "run_job_alerts", lambda *a, **k: {})
    return SL


def test_refresh_plans_it_daily_and_runs_it_once_per_ist_day(wired, live):
    out = jobs.eventcal_refresh_job(now=ist(2026, 11, 2))
    assert live["calls"] == 1
    assert out["plan"][SID]["run"] is True and out["plan"][SID]["cadence"] == "daily"
    (row,) = out["feeds"]
    assert row["source_id"] == SID and row["outcome"] == "ok" and row["seen"] == N_MPC
    assert out["totals"]["feeds"] == 1 and out["totals"]["succeeded"] == 1 and out["totals"]["new"] == 0
    assert out["outcome"] == "ok"

    out = jobs.eventcal_refresh_job(now=ist(2026, 11, 2, 18, 0))   # same IST day: not due
    assert live["calls"] == 1 and out["outcome"] == "nothing_due" and out["plan"][SID]["run"] is False

    out = jobs.eventcal_refresh_job(now=ist(2026, 11, 3))          # next IST day: due, unchanged bytes
    assert live["calls"] == 2 and out["feeds"][0]["outcome"] == "unchanged"
    with wired() as s:
        assert [r.outcome for r in _logs(s)] == ["ok", "unchanged"]
        _no_events(s)


def test_refresh_failure_is_isolated_and_never_raises(wired, live):
    live["mode"] = "timeout"
    out = jobs.eventcal_refresh_job(now=ist(2026, 11, 2))
    assert out["outcome"] == "failed" and out["feeds"][0]["outcome"] == "FAILED"
    assert out["totals"]["failed"] == 1
    out = jobs.eventcal_refresh_job(now=ist(2026, 11, 2, 12, 0))   # a failed attempt is an attempt
    assert live["calls"] == 1 and out["outcome"] == "nothing_due"


def test_refresh_respects_disabled_and_blocked(wired, live):
    live["mode"] = "403"
    jobs.eventcal_refresh_job(now=ist(2026, 11, 2))
    out = jobs.eventcal_refresh_job(now=ist(2026, 11, 3))          # BLOCKED: not hammered
    assert live["calls"] == 1 and out["plan"][SID]["state"] == "BLOCKED" and out["plan"][SID]["run"] is False
    with wired() as s:
        s.execute(select(EventSourceV2).where(EventSourceV2.source_id == SID)).scalar_one().enabled = False
        s.commit()
    out = jobs.eventcal_refresh_job(now=ist(2026, 11, 4))
    assert live["calls"] == 1 and out["plan"][SID]["state"] == "DISABLED"


def test_verify_excludes_the_detection_channel(wired, live):
    out = jobs.eventcal_verify_job(trigger="manual", now=ist(2026, 11, 8, 8, 0))
    assert live["calls"] == 0
    assert SID not in (out.get("plan") or {})
    with wired() as s:
        assert _logs(s) == []


def test_refresh_runs_behind_the_decision_window_guard(monkeypatch):
    """The 14:40-15:30 IST guard wraps the whole refresh job (the detection
    poll included): a fire inside the window is deferred, nothing fetched."""
    import backend.main as main_mod
    from apscheduler.schedulers.background import BackgroundScheduler
    sched = BackgroundScheduler(timezone=IST)
    sched.start(paused=True)
    try:
        monkeypatch.setattr(main_mod, "_scheduler", sched)
        monkeypatch.setattr(main_mod, "_now_ist", lambda: ist(2026, 11, 16, 14, 50))
        called = []

        def no_db():
            called.append("session")
            raise AssertionError("no DB work inside the decision window")
        monkeypatch.setattr(jobs, "get_session", no_db)          # never the app's real DB
        monkeypatch.setattr(jobs, "_write_failed_run", lambda *a, **k: called.append("failed_run"))
        monkeypatch.setattr(IR, "run_feeds", lambda *a, **k: called.append("feeds") or [])
        monkeypatch.setattr(IR, "run_detections", lambda *a, **k: called.append("detections") or [])
        g = main_mod._decision_quiet("eventcal_refresh", jobs.eventcal_refresh_job,
                                     (dt.time(14, 40), dt.time(15, 30)))
        out = g(trigger="cron")
        assert out["outcome"] == "deferred" and called == []
    finally:
        sched.shutdown(wait=False)


# ── the manual CLI ────────────────────────────────────────────────────────────

def test_cli_accepts_source_rbi_press_rss(tmp_path, capsys, live):
    from scripts import eventcal_ingest
    dbp = tmp_path / "cli.db"
    assert eventcal_ingest.main(["--db", str(dbp), "--offline-fixtures", "--source", "RBI_PRESS_RSS"]) == 0
    out = capsys.readouterr().out
    assert "RBI_PRESS_RSS" in out and "1 feed(s): 1 succeeded" in out and live["calls"] == 0
    assert eventcal_ingest.main(["--db", str(dbp), "--source", "rbi_press_rss"]) == 0       # live (patched)
    assert live["calls"] == 1
    assert eventcal_ingest.main(["--db", str(dbp), "--verify", "--source", "RBI_PRESS_RSS"]) == 0
    assert "skipped under --verify" in capsys.readouterr().out and live["calls"] == 1
    e = create_engine(f"sqlite:///{dbp}")
    with Session(bind=e) as s:
        logs = _logs(s)
        _no_events(s)
    e.dispose()
    assert [(r.outcome, r.url.startswith(IR.REPLAY_URL_PREFIX)) for r in logs] == [("ok", True), ("ok", False)]


# ── review follow-ups: savepoint, manifest checks, MPC on unchanged, wiring ──

def test_live_unchanged_keeps_the_mpc_count(eng, live):
    live["raw"] = MPC_RAW
    t = ist(2026, 12, 4, 10, 30).astimezone(UTC)
    with Session(bind=eng) as s:
        first = IR.run_detection(s, fetched_at=t)
        second = IR.run_detection(s, fetched_at=t + dt.timedelta(days=1))
        logs = _logs(s)
        _no_events(s)
    assert (first["outcome"], second["outcome"]) == ("ok", "unchanged")
    assert second["seen"] == 1 and [m["title"] for m in second["mpc_related"]] == [MPC_TITLE]
    assert [(r.outcome, r.events_seen, r.events_new, r.events_revised) for r in logs] == [
        ("ok", 1, 0, 0), ("unchanged", 1, 0, 0)]


def _fixture_copy(tmp_path, *, xml: bytes = RAW, http_status: int | None = None):
    d = tmp_path / "fx"
    d.mkdir()
    (d / "rbi_press_rss.xml").write_bytes(xml)
    man = (IR.FIXTURES / "MANIFEST.toml").read_text()
    if http_status is not None:
        head, sep, tail = man.partition("[rbi_press_rss]")
        tail = tail.replace("http_status = 200", f"http_status = {http_status}", 1)
        man = head + sep + tail
    (d / "MANIFEST.toml").write_text(man)
    return d / "rbi_press_rss.xml"


def test_replay_sha_mismatch_with_manifest_is_parse_failed(eng, tmp_path):
    path = _fixture_copy(tmp_path, xml=RAW.replace(b"<item>", b"<item> ", 1))   # one byte changed
    with Session(bind=eng) as s:
        row = IR.run_detection(s, offline_path=path)
        logs = _logs(s)
        _no_events(s)
    assert row["outcome"] == "FAILED" and "sha256 mismatch" in row["error"]
    (log,) = logs
    assert log.outcome == "parse_failed" and "sha256 mismatch" in log.error
    assert log.url.startswith(IR.REPLAY_URL_PREFIX)
    assert not [r for r in logs if r.outcome in ("ok", "unchanged")]


def test_replay_http_status_comes_from_the_manifest(eng, tmp_path):
    path = _fixture_copy(tmp_path, http_status=203)
    with Session(bind=eng) as s:
        row = IR.run_detection(s, offline_path=path)
        (log,) = _logs(s)
    assert row["outcome"] == "ok" and log.http_status == 203


def test_detection_write_is_savepoint_atomic(eng, live):
    """A failed detection insert rolls back only its SAVEPOINT: earlier
    uncommitted work in the session survives, the session stays usable, one
    failure row is committed and no ok/unchanged row remains."""
    with eng.begin() as c:                                     # make the success insert fail at flush
        c.exec_driver_sql(
            "CREATE TRIGGER t_no_rss_success BEFORE INSERT ON event_fetch_log_v2 "
            f"WHEN NEW.source_id = '{SID}' AND NEW.outcome IN ('ok', 'unchanged') "
            "BEGIN SELECT RAISE(ABORT, 'simulated insert failure'); END")
    with Session(bind=eng) as s:
        other = s.execute(select(EventSourceV2).where(EventSourceV2.source_id == "BEA_JSON")).scalar_one()
        other.notes = "pending edit"                           # earlier, uncommitted
        row = IR.run_detection(s, fetched_at=ist(2026, 11, 14).astimezone(UTC))
        assert row["outcome"] == "FAILED" and "simulated insert failure" in row["error"]
    with Session(bind=eng) as s:
        logs = _logs(s)
        assert [r.outcome for r in logs] == ["parse_failed"] and "simulated insert failure" in logs[0].error
        assert s.execute(select(EventSourceV2.notes).where(EventSourceV2.source_id == "BEA_JSON")
                         ).scalar_one() == "pending edit"
        _no_events(s)


def test_run_detection_never_raises_when_the_db_is_unusable(eng, live, monkeypatch):
    def locked(db, source_id):
        raise RuntimeError("database is locked")
    monkeypatch.setattr(IR, "max_log_id", locked)
    with Session(bind=eng) as s:
        row = IR.run_detection(s, fetched_at=ist(2026, 11, 14).astimezone(UTC))   # must not raise
    assert row["outcome"] == "FAILED" and "database is locked" in row["error"]


def test_run_detections_passes_each_channel_through(eng, tmp_path):
    other = IR.Detection("RBI_PRESS_RSS_ALT", "RBI_PRESS_RSS_ALT", "rbi_press_rss.xml", "rbi_press_rss",
                         rbi_mod.RSS_URL)
    with Session(bind=eng) as s:
        rows = IR.run_detections(s, offline=True, detections=[other])
        alt = list(s.execute(select(EventFetchLogV2).where(EventFetchLogV2.source_id == "RBI_PRESS_RSS_ALT")
                             ).scalars())
        assert _logs(s) == []                                  # nothing logged under RBI_PRESS_RSS
    assert [r["source_id"] for r in rows] == ["RBI_PRESS_RSS_ALT"] and len(alt) == 1


def test_admin_verify_refuses_the_detection_channel_truthfully(eng, monkeypatch):
    from backend.eventcal import admin
    monkeypatch.setattr(admin, "QUEUE", lambda fn, job_id: pytest.fail("must not queue"))
    with Session(bind=eng) as s:
        with pytest.raises(admin.AdminError, match="detection channel") as ei:
            admin.queue_verify_source(s, SID, entered_by="op", reason="r")
    assert "manual source" not in str(ei.value) and "--source RBI_PRESS_RSS" in str(ei.value)
