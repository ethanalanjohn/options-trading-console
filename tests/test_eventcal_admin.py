"""
tests/test_eventcal_admin.py — Part 13 ADMINISTRATION (backend/eventcal/admin.py,
the /api/calendar/admin/* routes and POST /api/calendar/manual's actions).

Pins, all offline on temp DBs and a temp COPY of config.toml (the repo's
config.toml is never written):
  * enable/disable is config-backed: it rewrites only the [eventcal]
    disabled_sources line (every other byte kept, parsed before it replaces
    the file), appends an audit row (user action, timestamp, previous value,
    new value, reason), never touches event / revision / fetch-log / source
    rows; a disabled source shows DISABLED and the scheduler does not fetch
    it; feed health in PIT mode is DISABLED only from the toggle's instant on;
    a failed commit puts the config back;
  * the per-source verify trigger queues eventcal_verify_source_job on the
    scheduler's thread pool (coalesced, one instance) with an audit row; the
    job re-fetches that one source through the verify path and records a run;
  * manual create / correct / confirm / cancel each record user_action,
    timestamp (recorded_at), previous value, new value and reason in the
    revision chain; confirm / cancel never move a date;
  * precedence (CALENDAR_DATA_QUALITY.md §4): a manual correction of an
    official event is flagged and shown beside the official value, opens a
    conflict for review at once, and never blocks the next official fetch —
    new official content (and the weekly verify) is applied as usual; a
    manual entry re-confirming the official side closes the conflict;
  * open conflicts list both sources side by side;
  * every write route refuses a non-loopback client (no auth system exists).
"""
from __future__ import annotations

import datetime as dt
import json
import pathlib
import tomllib

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session, sessionmaker

import backend.forecast.registry  # noqa: F401
import backend.rules.models  # noqa: F401
import backend.settings as ST
from backend.db.models import Base
from backend.db.session import get_db
from backend.eventcal import admin, conflicts as CF, ingest_run as IR, jobs, service, store
from backend.eventcal.models import (EventcalAdminAuditV2, EventcalJobRunV2, EventFetchLogV2, EventRevisionV2,
                                     EventSourceV2, EventV2, ensure_eventcal_triggers)
from backend.eventcal.normalize import normalize_event
from backend.eventcal.sources import manual as M
# Stage-5 helpers: fake feeds, a wired jobs module, a gate-seeded fixture DB
from tests.test_eventcal_stage5_ops import fake_feeds, ist, mkdb, new_ctl, wired  # noqa: F401

ROOT = pathlib.Path(__file__).resolve().parents[1]
UTC = dt.timezone.utc
T0 = dt.datetime(2026, 12, 1, 6, 0, tzinfo=UTC)


@pytest.fixture()
def cfg(tmp_path, monkeypatch):
    """settings + admin read/write a temp copy of the repo's config.toml."""
    p = tmp_path / "config.toml"
    p.write_text((ROOT / "config.toml").read_text())
    monkeypatch.setattr(ST, "_find_config", lambda: p)
    ST.get_settings.cache_clear()
    yield p
    ST.get_settings.cache_clear()


@pytest.fixture()
def db(tmp_path, cfg):
    eng = create_engine(f"sqlite:///{tmp_path / 'adm.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(eng)
    ensure_eventcal_triggers(eng)
    s = Session(bind=eng)
    IR.register_sources(s)
    s.add(EventFetchLogV2(source_id="BLS_SCHEDULE", fetched_at="2026-11-30T06:00:00+00:00",
                          url="https://www.bls.gov/schedule/news_release/cpi.htm", http_status=200, outcome="ok",
                          events_seen=1, events_new=1, events_revised=0))
    s.commit()
    store.insert_event(s, normalize_event(event_type="US_CPI", event_date="2026-12-10", status="CONFIRMED",
                                          title="US CPI", source_id="BLS_SCHEDULE",
                                          source_url="https://www.bls.gov/schedule/news_release/cpi.htm",
                                          event_ts="2026-12-10T13:30:00+00:00", origin_tz="UTC",
                                          uid_hint="US_CPI:2026-12"),
                       entered_by="fetcher:BLS_SCHEDULE", recorded_at="2026-11-30T06:00:00+00:00")
    s.commit()
    yield s
    s.close()
    eng.dispose()
    service._GATE_BASE_CACHE.clear()


@pytest.fixture()
def client(db):
    from backend.api.routes import calendar as R
    app = FastAPI()
    app.include_router(R.router, prefix="/api")
    SL = sessionmaker(bind=db.get_bind())

    def override():
        x = SL()
        try:
            yield x
        finally:
            x.close()
    app.dependency_overrides[get_db] = override
    with TestClient(app) as c:
        c.app_ = app
        yield c


def _counts(s):
    return tuple(s.execute(text(f"SELECT COUNT(*) FROM {t}")).scalar()
                 for t in ("event_v2", "event_revision_v2", "event_fetch_log_v2", "event_source_v2"))


def _audits(s):
    return list(s.execute(select(EventcalAdminAuditV2).order_by(EventcalAdminAuditV2.id)).scalars())


# ── config rewrite ────────────────────────────────────────────────────────────

class TestConfigRewrite:

    def test_replaces_only_the_line(self):
        src = "# top\n[ui]\nport_api = 1\n\n[eventcal]\n# note\ndisabled_sources = []   # c\n\n[eventcal.alerts]\nmin_level = \"WARN\"\n"
        out = admin.rewrite_disabled_sources(src, ["BLS_SCHEDULE", "FED_FOMC"])
        a, b = src.splitlines(), out.splitlines()
        assert len(a) == len(b)
        assert [i for i, (x, y) in enumerate(zip(a, b)) if x != y] == [6]
        assert b[6] == 'disabled_sources = ["BLS_SCHEDULE", "FED_FOMC"]'
        assert tomllib.loads(out)["eventcal"]["alerts"]["min_level"] == "WARN"

    def test_adds_the_key_or_the_section(self):
        out = admin.rewrite_disabled_sources("[eventcal]\n\n[eventcal.alerts]\nmin_level = \"INFO\"\n", ["X"])
        assert tomllib.loads(out)["eventcal"] == {"disabled_sources": ["X"], "alerts": {"min_level": "INFO"}}
        out = admin.rewrite_disabled_sources("[ui]\nport_api = 1", ["X"])
        assert tomllib.loads(out) == {"ui": {"port_api": 1}, "eventcal": {"disabled_sources": ["X"]}}

    def test_a_multiline_list_is_refused(self):
        with pytest.raises(admin.AdminError, match="several lines"):
            admin.rewrite_disabled_sources('[eventcal]\ndisabled_sources = [\n  "A",\n]\n', ["B"])

    def test_the_repo_config_section_parses(self):
        cfg = tomllib.loads((ROOT / "config.toml").read_text())
        assert cfg["eventcal"]["disabled_sources"] == []
        assert ST.Settings(eventcal=cfg["eventcal"]).eventcal.disabled_sources == []


# ── enable / disable ──────────────────────────────────────────────────────────

class TestToggle:

    def test_disable_is_config_plus_audit_and_never_touches_data(self, db, cfg):
        before_text, before_counts = cfg.read_text(), _counts(db)
        out = admin.set_source_enabled(db, "BLS_SCHEDULE", False, entered_by="ethan",
                                       reason="BLS page under maintenance", now=T0)
        assert out["changed"] is True and out["enabled"] is False and out["register_enabled"] is True
        # config: exactly one line differs
        a, b = before_text.splitlines(), cfg.read_text().splitlines()
        assert len(a) == len(b) and [y for x, y in zip(a, b) if x != y] == ['disabled_sources = ["BLS_SCHEDULE"]']
        assert service.config_disabled_sources() == {"BLS_SCHEDULE"}
        assert not list(cfg.parent.glob(".config.*"))                       # no temp file left behind
        # audit row: user action, timestamp, previous, new, reason
        (row,) = _audits(db)
        assert (row.action, row.target, row.entered_by, row.reason) == \
            ("source_disable", "BLS_SCHEDULE", "manual:ethan", "BLS page under maintenance")
        assert row.recorded_at == "2026-12-01T06:00:00+00:00"
        assert json.loads(row.previous_value) == {"enabled": True, "disabled_sources": []}
        assert json.loads(row.new_value) == {"enabled": False, "disabled_sources": ["BLS_SCHEDULE"]}
        # data untouched; the register's own enabled column unchanged
        assert _counts(db) == before_counts
        assert db.execute(select(EventSourceV2.enabled).where(EventSourceV2.source_id == "BLS_SCHEDULE")).scalar()
        assert store.get_head(db, "US_CPI:2026-12").status == "CONFIRMED"
        # health DISABLED; the scheduler does not fetch it
        h = {r["source_id"]: r for r in service.feed_health(db)["sources"]}
        assert h["BLS_SCHEDULE"]["state"] == "DISABLED"
        assert h["BLS_SCHEDULE"]["state_reason"] == service.CONFIG_SWITCH_REASON
        plan = jobs.source_plan(db, T0, [f for f in IR.FEEDS if f.source_id == "BLS_SCHEDULE"])
        assert plan["BLS_SCHEDULE"]["run"] is False and plan["BLS_SCHEDULE"]["reason"] == "disabled by the operator"

    def test_no_change_no_write_no_audit(self, db, cfg):
        admin.set_source_enabled(db, "BLS_SCHEDULE", False, entered_by="op", reason="r", now=T0)
        txt = cfg.read_text()
        out = admin.set_source_enabled(db, "BLS_SCHEDULE", False, entered_by="op", reason="again")
        assert out["changed"] is False and out["audit"] is None
        assert len(_audits(db)) == 1 and cfg.read_text() == txt

    def test_enable_restores_and_is_audited(self, db, cfg):
        admin.set_source_enabled(db, "BLS_SCHEDULE", False, entered_by="op", reason="off", now=T0)
        admin.set_source_enabled(db, "FED_FOMC", False, entered_by="op", reason="off", now=T0)
        out = admin.set_source_enabled(db, "BLS_SCHEDULE", True, entered_by="op", reason="page back",
                                       now=T0 + dt.timedelta(hours=1))
        assert out["changed"] and service.config_disabled_sources() == {"FED_FOMC"}
        row = _audits(db)[-1]
        assert row.action == "source_enable"
        assert json.loads(row.previous_value) == {"enabled": False, "disabled_sources": ["BLS_SCHEDULE", "FED_FOMC"]}
        assert json.loads(row.new_value) == {"enabled": True, "disabled_sources": ["FED_FOMC"]}
        assert tomllib.loads(cfg.read_text())["eventcal"]["disabled_sources"] == ["FED_FOMC"]

    def test_reason_operator_and_source_are_required(self, db, cfg):
        txt = cfg.read_text()
        with pytest.raises(admin.AdminError, match="reason"):
            admin.set_source_enabled(db, "BLS_SCHEDULE", False, entered_by="op", reason="  ")
        with pytest.raises(admin.AdminError, match="entered_by"):
            admin.set_source_enabled(db, "BLS_SCHEDULE", False, entered_by="", reason="r")
        with pytest.raises(LookupError):
            admin.set_source_enabled(db, "NOPE", False, entered_by="op", reason="r")
        db.rollback()
        assert _audits(db) == [] and cfg.read_text() == txt

    def test_failed_commit_puts_the_config_back(self, db, cfg, monkeypatch):
        txt = cfg.read_text()

        def boom():
            raise RuntimeError("disk full")
        monkeypatch.setattr(db, "commit", boom)
        with pytest.raises(RuntimeError):
            admin.set_source_enabled(db, "BLS_SCHEDULE", False, entered_by="op", reason="r")
        monkeypatch.undo()
        assert tomllib.loads(cfg.read_text())["eventcal"]["disabled_sources"] == []
        assert cfg.read_text() == txt.replace("disabled_sources = []", "disabled_sources = []")
        assert _audits(db) == []

    def test_pit_health_is_disabled_only_from_the_toggle_on(self, db, cfg):
        admin.set_source_enabled(db, "BLS_SCHEDULE", False, entered_by="op", reason="r", now=T0)
        state = lambda t: {r["source_id"]: r for r in service.feed_health(db, now=t, pit=True)["sources"]}[
            "BLS_SCHEDULE"]["state"]
        assert state(T0 - dt.timedelta(hours=12)) != "DISABLED"   # yesterday's health is not rewritten
        assert state(T0 + dt.timedelta(minutes=1)) == "DISABLED"

    def test_routes(self, client, db, cfg):
        r = client.post("/api/calendar/admin/sources/BLS_SCHEDULE/enabled",
                        json={"enabled": False, "entered_by": "op", "reason": "maintenance"})
        assert r.status_code == 200 and r.json()["changed"] is True
        assert r.json()["audit"]["previous_value"] == {"enabled": True, "disabled_sources": []}
        assert client.post("/api/calendar/admin/sources/NOPE/enabled",
                           json={"enabled": False, "entered_by": "op", "reason": "x"}).status_code == 404
        assert client.post("/api/calendar/admin/sources/BLS_SCHEDULE/enabled",
                           json={"enabled": True, "entered_by": "op", "reason": ""}).status_code == 422
        aud = client.get("/api/calendar/admin/audit").json()
        assert [a["action"] for a in aud["audit"]] == ["source_disable"] and "127.0.0.1" in aud["note"]
        src = {x["source_id"]: x for x in client.get("/api/calendar/admin/sources").json()["sources"]}
        assert src["BLS_SCHEDULE"]["state"] == "DISABLED" and src["BLS_SCHEDULE"]["config_disabled"] is True
        assert src["BLS_SCHEDULE"]["last_toggle"]["action"] == "source_disable"


# ── the source list ───────────────────────────────────────────────────────────

class TestSourcesAdmin:

    def test_every_source_with_health_cadence_switch(self, db, cfg):
        M.ensure_manual_source(db, category="OPEC", name="OPEC manual", basis_tier=1, country="International",
                               url="https://www.opec.org/")
        db.commit()
        out = admin.sources_admin(db)
        assert out["local_only"] is True and "127.0.0.1" in out["note"] and "not authenticated" in out["note"]
        rows = {r["source_id"]: r for r in out["sources"]}
        regs = {s.source_id for s in db.execute(select(EventSourceV2)).scalars()}
        assert set(rows) == regs
        b = rows["BLS_SCHEDULE"]
        assert b["state"] in ("OK", "STALE") and b["refresh_cadence"]
        assert b["last_fetch"]["fetched_at"] == "2026-11-30T06:00:00+00:00"
        assert b["feeds"] == ["BLS_SCHEDULE/cpi", "BLS_SCHEDULE/empsit"]
        assert b["verifiable"] is True and b["manual"] is False and b["config_disabled"] is False
        assert b["enabled_origin"] == "default"
        m = rows["MANUAL_OPEC"]
        assert m["manual"] is True and m["verifiable"] is False and m["feeds"] == []


# ── per-source verification trigger ───────────────────────────────────────────

class TestVerifyTrigger:

    def test_queue_records_audit_and_runs_the_job(self, db, cfg, monkeypatch):
        queued, ran = [], []
        monkeypatch.setattr(admin, "QUEUE", lambda fn, job_id: queued.append((fn, job_id)) or "scheduler")
        monkeypatch.setattr(jobs, "eventcal_verify_source_job",
                            lambda sid, trigger="manual", entered_by=None: ran.append((sid, trigger, entered_by)))
        out = admin.queue_verify_source(db, "BLS_SCHEDULE", entered_by="op", reason="BLS says CPI moved", now=T0)
        assert out["queued"] and out["runs_in"] == "scheduler" and out["job_id"] == "eventcal_verify_source_BLS_SCHEDULE"
        assert out["feeds"] == ["BLS_SCHEDULE/cpi", "BLS_SCHEDULE/empsit"]
        (row,) = _audits(db)
        assert (row.action, row.target, row.entered_by, row.reason) == \
            ("source_verify", "BLS_SCHEDULE", "manual:op", "BLS says CPI moved")
        assert json.loads(row.new_value)["job"] == "eventcal_verify_source"
        (fn, jid), = queued
        fn()
        assert ran == [("BLS_SCHEDULE", "manual", "manual:op")]

    def test_refusals(self, db, cfg, monkeypatch):
        monkeypatch.setattr(admin, "QUEUE", lambda fn, job_id: pytest.fail("must not queue"))
        M.ensure_manual_source(db, category="OPEC", name="OPEC", basis_tier=1, country="X", url="https://o")
        db.commit()
        with pytest.raises(admin.AdminError, match="no automated feed"):
            admin.queue_verify_source(db, "MANUAL_OPEC", entered_by="op", reason="r")
        with pytest.raises(LookupError):
            admin.queue_verify_source(db, "NOPE", entered_by="op", reason="r")
        admin.set_source_enabled(db, "FED_FOMC", False, entered_by="op", reason="off")
        with pytest.raises(admin.AdminError, match="disabled"):
            admin.queue_verify_source(db, "FED_FOMC", entered_by="op", reason="r")
        with pytest.raises(admin.AdminError, match="reason"):
            admin.queue_verify_source(db, "BLS_SCHEDULE", entered_by="op", reason="")

    def test_default_queue_uses_the_scheduler_thread_pool(self, monkeypatch):
        import backend.main as main_mod
        added = []

        class FakeSched:
            running = True

            def add_job(self, fn, **kw):
                added.append(kw)
        monkeypatch.setattr(main_mod, "_scheduler", FakeSched(), raising=False)
        assert admin._default_queue(lambda: None, "eventcal_verify_source_X") == "scheduler"
        (kw,) = added
        assert kw["id"] == "eventcal_verify_source_X" and kw["coalesce"] is True and kw["max_instances"] == 1
        assert kw["replace_existing"] is True
        monkeypatch.setattr(main_mod, "_scheduler", None, raising=False)
        done = []
        import threading
        ev = threading.Event()
        assert admin._default_queue(lambda: done.append(1) or ev.set(), "x") == "thread"
        assert ev.wait(5) and done == [1]

    def test_inside_the_decision_window_is_refused_with_the_deferral_time(self, client, db, cfg, monkeypatch):
        """Review finding 2: 'Verify now' at 14:50 IST on a trading day -> 409
        + the window end; nothing queued, nothing audited."""
        import backend.main as main_mod
        import pytz
        IST_ = pytz.timezone("Asia/Kolkata")
        monkeypatch.setattr(admin, "QUEUE", lambda fn, job_id: pytest.fail("must not queue inside the window"))
        at = IST_.localize(dt.datetime(2026, 11, 16, 14, 50))           # Monday
        with pytest.raises(admin.DecisionWindowBusy) as ei:
            admin.queue_verify_source(db, "BLS_SCHEDULE", entered_by="op", reason="r", now=at)
        assert ei.value.until.isoformat() == "2026-11-16T15:30:00+05:30"
        monkeypatch.setattr(main_mod, "_now_ist", lambda: at)
        r = client.post("/api/calendar/admin/sources/BLS_SCHEDULE/verify", json={"entered_by": "op", "reason": "r"})
        assert r.status_code == 409
        assert r.json()["detail"]["deferred_until"] == "2026-11-16T15:30:00+05:30"
        assert "decision window" in r.json()["detail"]["error"]
        assert _audits(db) == []

    def test_outside_the_window_the_queued_run_carries_the_guard(self, db, cfg, monkeypatch):
        import backend.main as main_mod
        import pytz
        from apscheduler.schedulers.background import BackgroundScheduler
        IST_ = pytz.timezone("Asia/Kolkata")
        queued, ran = [], []
        monkeypatch.setattr(admin, "QUEUE", lambda fn, job_id: queued.append((fn, job_id)) or "scheduler")
        monkeypatch.setattr(jobs, "eventcal_verify_source_job",
                            lambda sid, trigger="manual", entered_by=None: ran.append(sid) or {"outcome": "ok"})
        out = admin.queue_verify_source(db, "BLS_SCHEDULE", entered_by="op", reason="r",
                                        now=IST_.localize(dt.datetime(2026, 11, 16, 11, 0)))
        assert out["queued"] is True
        (fn, jid), = queued
        assert fn._decision_quiet_job_id == jid == "eventcal_verify_source_BLS_SCHEDULE"
        # the queued run only starts inside the window (a busy pool, a wake): deferred, not run
        sch = BackgroundScheduler(timezone=IST_)
        sch.start(paused=True)
        try:
            monkeypatch.setattr(main_mod, "_scheduler", sch)
            monkeypatch.setattr(main_mod, "_now_ist", lambda: IST_.localize(dt.datetime(2026, 11, 16, 14, 45)))
            assert fn()["outcome"] == "deferred" and ran == []
            assert [j.id for j in sch.get_jobs()] == ["eventcal_verify_source_BLS_SCHEDULE_deferred"]
            monkeypatch.setattr(main_mod, "_now_ist", lambda: IST_.localize(dt.datetime(2026, 11, 16, 15, 30)))
            assert fn()["outcome"] == "ok" and ran == ["BLS_SCHEDULE"]
        finally:
            sch.shutdown(wait=False)

    def test_route(self, client, db, cfg, monkeypatch):
        monkeypatch.setattr(admin, "QUEUE", lambda fn, job_id: "scheduler")
        r = client.post("/api/calendar/admin/sources/BLS_SCHEDULE/verify", json={"entered_by": "op", "reason": "r"})
        assert r.status_code == 202 and r.json()["queued"] is True
        assert client.post("/api/calendar/admin/sources/NOPE/verify",
                           json={"entered_by": "op", "reason": "r"}).status_code == 404
        M.ensure_manual_source(db, category="OPEC", name="OPEC", basis_tier=1, country="X", url="https://o")
        db.commit()
        assert client.post("/api/calendar/admin/sources/MANUAL_OPEC/verify",
                           json={"entered_by": "op", "reason": "r"}).status_code == 422


class TestVerifySourceJob:

    SPEC = [("BEA_JSON", "BEA_JSON", "US_GDP", ["2026-11-25", "2026-12-23"]),
            ("FED_FOMC", "FED_FOMC", "US_FOMC", ["2026-12-09"])]

    def test_one_source_through_the_verify_path(self, mkdb, wired, cfg):
        eng = mkdb()
        ctl = new_ctl()
        feeds = fake_feeds(ctl, self.SPEC)
        SL = wired["wire"](eng, feeds)
        wired["now"] = ist(2026, 11, 2)
        first = jobs.eventcal_verify_source_job("BEA_JSON", trigger="manual", entered_by="manual:op", alerts=False)
        assert first["outcome"] == "ok" and ctl["calls"] == {"BEA_JSON": 1}       # FED_FOMC not fetched
        wired["now"] = ist(2026, 11, 3)
        again = jobs.eventcal_verify_source_job("BEA_JSON", trigger="manual", entered_by="manual:op", alerts=False)
        assert again["outcome"] == "ok" and ctl["calls"] == {"BEA_JSON": 2}
        with SL() as s:
            runs = list(s.execute(select(EventcalJobRunV2).where(EventcalJobRunV2.job == "eventcal_verify_source")
                                  .order_by(EventcalJobRunV2.id)).scalars())
            assert [r.trigger for r in runs] == ["manual", "manual"]
            summ = json.loads(runs[-1].summary)
            assert summ["source_id"] == "BEA_JSON" and summ["entered_by"] == "manual:op"
            # the verify path stamps last_verified on unchanged heads
            heads = list(s.execute(select(EventV2).where(EventV2.source_id == "BEA_JSON")).scalars())
            assert heads and all(h.last_verified for h in heads)
            kinds = [r.change_kind for r in s.execute(select(EventRevisionV2)
                                                      .where(EventRevisionV2.entered_by == "fetcher:BEA_JSON"))
                     .scalars()]
            assert "verify" in kinds
            last = admin.sources_admin(s)
            row = next(r for r in last["sources"] if r["source_id"] == "BEA_JSON")
            assert row["last_verify_run"]["trigger"] == "manual" and row["last_verify_run"]["outcome"] == "ok"

    def test_disabled_or_unknown_source_is_not_fetched_and_never_raises(self, mkdb, wired, cfg):
        eng = mkdb()
        ctl = new_ctl()
        wired["wire"](eng, fake_feeds(ctl, self.SPEC))
        with sessionmaker(bind=eng)() as s:
            admin.set_source_enabled(s, "BEA_JSON", False, entered_by="op", reason="off")
        out = jobs.eventcal_verify_source_job("BEA_JSON", alerts=False)
        assert out["outcome"] == "nothing_due" and ctl["calls"] == {}
        out = jobs.eventcal_verify_source_job("NOPE", alerts=False)
        assert out["outcome"] == "nothing_due"
        ctl["mode"]["FED_FOMC"] = "boom"
        out = jobs.eventcal_verify_source_job("FED_FOMC", alerts=False)
        assert out["outcome"] in ("failed", "partial") and ctl["calls"] == {"FED_FOMC": 1}

    def test_runs_the_alert_generator_once(self, mkdb, wired, cfg, monkeypatch):
        eng = mkdb()
        ctl = new_ctl()
        wired["wire"](eng, fake_feeds(ctl, self.SPEC))
        calls = []
        monkeypatch.setattr(jobs, "run_job_alerts", lambda job, trig, now=None: calls.append((job, trig)) or {})
        jobs.eventcal_verify_source_job("BEA_JSON", trigger="manual")
        assert calls == [("eventcal_verify_source", "manual")]


# ── manual create / correct / confirm / cancel ────────────────────────────────

BASE = {"category": "RBI", "entered_by": "ethan", "basis_url": "https://www.rbi.org.in/notice",
        "event_type": "RBI_MPC", "event_date": "2026-12-04", "title": "RBI MPC decision",
        "event_ts": "2026-12-04T04:30:00+00:00", "origin_tz": "Asia/Kolkata"}


def _chain(client, uid):
    return client.get(f"/api/calendar/events/{uid}/revisions").json()


class TestManualActions:

    def test_create_confirm_cancel_audit_trail(self, client):
        r = client.post("/api/calendar/manual", json={**BASE, "status": "ESTIMATED", "note": "from schedule",
                                                      "action": "create"})
        assert r.status_code == 200, r.text
        uid = r.json()["event"]["event_uid"]
        assert r.json()["manual_override"] is None                 # no official source on this event
        dup = client.post("/api/calendar/manual", json={**BASE, "status": "ESTIMATED", "note": "x", "action": "create"})
        assert dup.status_code == 422 and "already exists" in dup.json()["detail"]
        c = client.post("/api/calendar/manual", json={**BASE, "status": "CONFIRMED", "note": "RBI press release",
                                                      "uid_hint": uid, "action": "confirm"})
        assert c.status_code == 200, c.text
        x = client.post("/api/calendar/manual", json={**BASE, "status": "CANCELLED", "note": "meeting called off",
                                                      "uid_hint": uid, "action": "cancel"})
        assert x.status_code == 200, x.text
        revs = _chain(client, uid)["revisions"]
        notes = [json.loads(v["change_note"]) for v in revs]
        assert [n["user_action"] for n in notes] == ["create", "confirm", "cancel"]
        assert [n["reason"] for n in notes] == ["from schedule", "RBI press release", "meeting called off"]
        assert (notes[1]["previous"], notes[1]["new"]) == ({"status": "ESTIMATED"}, {"status": "CONFIRMED"})
        assert (notes[2]["previous"], notes[2]["new"]) == ({"status": "CONFIRMED"}, {"status": "CANCELLED"})
        assert all(v["entered_by"] == "manual:ethan" and v["recorded_at"] for v in revs)
        assert all(n["basis_url"] == "https://www.rbi.org.in/notice" for n in notes)
        assert revs[-1]["snapshot"]["status"] == "CANCELLED"

    def test_action_refusals(self, client):
        uid = client.post("/api/calendar/manual", json={**BASE, "status": "ESTIMATED", "note": "n"}).json()["event"][
            "event_uid"]
        bad = [({**BASE, "status": "CONFIRMED", "note": "n", "action": "correct", "uid_hint": "NOPE:1"}, "no existing"),
               ({**BASE, "status": "CANCELLED", "note": "n", "action": "confirm", "uid_hint": uid}, "asserts status"),
               ({**BASE, "status": "CONFIRMED", "note": "n", "action": "confirm", "uid_hint": uid,
                 "event_date": "2026-12-05", "event_ts": "2026-12-05T04:30:00+00:00"}, "never moves"),
               ({**BASE, "status": "CONFIRMED", "note": "n", "action": "delete", "uid_hint": uid}, "action must be")]
        for body, msg in bad:
            r = client.post("/api/calendar/manual", json=body)
            assert r.status_code == 422 and msg in r.json()["detail"], (body, r.text)
        assert len(_chain(client, uid)["revisions"]) == 1          # nothing written by a refusal

    def test_default_action_keeps_the_pre_part13_behaviour(self, client):
        r1 = client.post("/api/calendar/manual", json={**BASE, "status": "ESTIMATED", "note": "a"})
        r2 = client.post("/api/calendar/manual", json={**BASE, "status": "CONFIRMED", "note": "b"})
        assert r1.json()["event"]["event_uid"] == r2.json()["event"]["event_uid"]
        notes = [json.loads(v["change_note"]) for v in _chain(client, r1.json()["event"]["event_uid"])["revisions"]]
        assert [n["user_action"] for n in notes] == ["create", "correct"]

    def test_write_routes_refuse_non_loopback_clients(self, client, db, cfg):
        app = client.app_
        with TestClient(app, client=("10.1.2.3", 4444)) as remote:
            for path, body in (("/api/calendar/manual", {**BASE, "status": "ESTIMATED", "note": "n"}),
                               ("/api/calendar/admin/sources/BLS_SCHEDULE/enabled",
                                {"enabled": False, "entered_by": "op", "reason": "r"}),
                               ("/api/calendar/admin/sources/BLS_SCHEDULE/verify", {"entered_by": "op", "reason": "r"})):
                r = remote.post(path, json=body)
                assert r.status_code == 403 and "local-only" in r.json()["detail"], path
            assert remote.get("/api/calendar/admin/sources").status_code == 200
        assert _audits(db) == [] and service.config_disabled_sources() == set()


# ── precedence: manual vs official ────────────────────────────────────────────

FED_URL = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"


def _official(s, sha, *, date="2026-12-09", at="2026-12-01T06:00:00+00:00", verify=False, status="CONFIRMED"):
    row = store.ingest(s, source_id="FED_FOMC", url=FED_URL, content_sha256=sha, fetched_at=at, verify=verify,
                       events=[normalize_event(event_type="US_FOMC", event_date=date, status=status,
                                               title="FOMC statement", source_id="FED_FOMC", source_url=FED_URL,
                                               decision_ts=f"{date}T19:00:00+00:00", origin_tz="America/New_York",
                                               uid_hint="US_FOMC:2026-12")])
    s.commit()
    return row


MANUAL_FOMC = {"category": "FED", "entered_by": "ethan", "basis_url": "https://www.federalreserve.gov/newsevents/x",
               "event_type": "US_FOMC", "title": "FOMC statement (moved)", "origin_tz": "America/New_York",
               "uid_hint": "US_FOMC:2026-12", "status": "CONFIRMED"}


class TestPrecedence:

    def _override(self, client):
        r = client.post("/api/calendar/manual", json={**MANUAL_FOMC, "event_date": "2026-12-10",
                                                      "decision_ts": "2026-12-10T19:00:00+00:00",
                                                      "note": "Fed press release moved the meeting",
                                                      "action": "correct"})
        assert r.status_code == 200, r.text
        return r.json()

    def test_manual_correction_is_flagged_and_shown_beside_the_official(self, client, db):
        _official(db, "a")
        out = self._override(client)
        mo = out["manual_override"]
        assert mo["flag"] == "MANUAL_OVERRIDE_OF_OFFICIAL"
        assert "event_date" in mo["differs"] and "decision_ts_utc" in mo["differs"]
        assert (mo["official"]["event_date"], mo["official"]["source_id"]) == ("2026-12-09", "FED_FOMC")
        assert (mo["manual"]["event_date"], mo["manual"]["source_id"]) == ("2026-12-10", "MANUAL_FED")
        assert mo["official"]["source_url"] == FED_URL and mo["manual"]["entered_by"] == "manual:ethan"
        note = json.loads(out["revision"]["change_note"])
        assert note["overrides_official"]["source_id"] == "FED_FOMC"
        assert note["overrides_official"]["values"]["event_date"] == "2026-12-09"
        chain = _chain(client, "US_FOMC:2026-12")
        assert [v["snapshot"]["source_id"] for v in chain["revisions"]] == ["FED_FOMC", "MANUAL_FED"]
        assert chain["manual_override"]["official"]["event_date"] == "2026-12-09"
        # a manual entry WITH basis is itself the human's resolution (§4): no
        # conflict yet — visibility comes from the flag and the side-by-side
        # values; the official source re-asserting afterwards opens one
        assert CF.health_open_conflicts(db) == []

    def test_next_official_fetch_is_not_blocked(self, client, db):
        _official(db, "a")
        self._override(client)
        db.expire_all()
        # same bytes: the source asserts nothing new — the manual head stands, official shown beside it
        same = _official(db, "a", at="2026-12-02T06:00:00+00:00")
        assert same.outcome == "unchanged"
        assert store.get_head(db, "US_FOMC:2026-12").source_id == "MANUAL_FED"
        # new official content: applied as usual (head back to the official value)
        new = _official(db, "b", at="2026-12-03T06:00:00+00:00")
        assert new.outcome == "ok" and new.events_revised == 1
        db.expire_all()
        h = store.get_head(db, "US_FOMC:2026-12")
        assert (h.source_id, h.event_date) == ("FED_FOMC", "2026-12-09")
        assert admin.manual_vs_official(db, h) is None
        chain = _chain(client, "US_FOMC:2026-12")
        assert [v["snapshot"]["source_id"] for v in chain["revisions"]] == ["FED_FOMC", "MANUAL_FED", "FED_FOMC"]
        assert chain["manual_override"] is None
        # the human's value is kept and the disagreement stays open (never closed by time)
        assert len(CF.health_open_conflicts(db)) == 1

    def test_weekly_verify_reapplies_the_official_value(self, client, db):
        _official(db, "a")
        self._override(client)
        db.expire_all()
        v = _official(db, "a", at="2026-12-06T02:30:00+00:00", verify=True)
        assert v.outcome == "ok"
        db.expire_all()
        assert store.get_head(db, "US_FOMC:2026-12").source_id == "FED_FOMC"

    def test_manual_entry_reconfirming_the_official_side_closes_the_conflict(self, client, db):
        _official(db, "a")
        self._override(client)
        _official(db, "b", at="2026-12-03T06:00:00+00:00")         # the source re-asserts: conflict open
        assert len(CF.health_open_conflicts(db)) == 1
        r = client.post("/api/calendar/manual", json={**MANUAL_FOMC, "event_date": "2026-12-09",
                                                      "decision_ts": "2026-12-09T19:00:00+00:00",
                                                      "title": "FOMC statement",
                                                      "note": "Fed confirmed the original date", "action": "correct"})
        assert r.status_code == 200, r.text
        db.expire_all()
        assert CF.health_open_conflicts(db) == []

    def test_conflicts_side_by_side(self, client, db):
        _official(db, "a")
        self._override(client)
        _official(db, "b", at="2026-12-03T06:00:00+00:00")
        out = client.get("/api/calendar/admin/conflicts").json()
        assert out["count"] == 1 and "never closed by time" in out["resolution"]
        c = out["conflicts"][0]
        sides = {c["a"]["source_id"]: c["a"], c["b"]["source_id"]: c["b"]}
        off, man = sides["FED_FOMC"], sides["MANUAL_FED"]
        assert (off["event_date"], man["event_date"]) == ("2026-12-09", "2026-12-10")
        assert off["tier"] == 1 and off["manual"] is False and man["manual"] is True
        assert off["source_url"] == FED_URL and man["entered_by"] == "manual:ethan"
        assert off["revision_seq"] == 3 and man["revision_seq"] == 2 and man["change_kind"] == "manual_correction"
        assert off["entered_by"] == "fetcher:FED_FOMC"
        assert off["decision_ts"]["utc"] == "2026-12-09T19:00:00+00:00"

    def test_cross_head_conflict_side_by_side(self, db):
        store.insert_event(db, normalize_event(event_type="US_CPI", event_date="2026-12-11", status="CONFIRMED",
                                               title="US CPI (other)", source_id="BEA_JSON",
                                               source_url="https://apps.bea.gov/x",
                                               event_ts="2026-12-11T13:30:00+00:00", origin_tz="UTC",
                                               uid_hint="US_CPI:2026-12:BEA"),
                           entered_by="fetcher:BEA_JSON", recorded_at="2026-12-01T00:00:00+00:00")
        db.commit()
        out = admin.conflicts_admin(db)
        assert out["count"] == 1
        c = out["conflicts"][0]
        assert {c["a"]["source_id"], c["b"]["source_id"]} == {"BLS_SCHEDULE", "BEA_JSON"}
        assert all(side["revision_seq"] == 1 and side["source_url"].startswith("https://") for side in (c["a"], c["b"]))

    def test_correcting_a_manual_only_event_has_no_override_flag(self, client):
        r1 = client.post("/api/calendar/manual", json={**BASE, "status": "ESTIMATED", "note": "a"})
        r2 = client.post("/api/calendar/manual", json={**BASE, "status": "ESTIMATED", "note": "b",
                                                       "event_date": "2026-12-05",
                                                       "event_ts": "2026-12-05T04:30:00+00:00",
                                                       "uid_hint": r1.json()["event"]["event_uid"],
                                                       "action": "correct"})
        assert r2.status_code == 200 and r2.json()["manual_override"] is None
        assert "overrides_official" not in json.loads(r2.json()["revision"]["change_note"])


class TestManualCancelPrecedence:
    """A manual CANCELLED is terminal for humans, but must never block the
    official feed: the official source's next assertion re-opens it (and the
    disagreement is a cancel_vs_scheduled conflict); an official cancellation
    stays terminal."""

    def _cancel(self, client):
        r = client.post("/api/calendar/manual", json={**MANUAL_FOMC, "title": "FOMC statement", "status": "CANCELLED",
                                                      "event_date": "2026-12-09",
                                                      "decision_ts": "2026-12-09T19:00:00+00:00",
                                                      "note": "reported cancelled", "action": "cancel"})
        assert r.status_code == 200, r.text
        assert r.json()["manual_override"]["flag"] == "MANUAL_OVERRIDE_OF_OFFICIAL"
        assert json.loads(r.json()["revision"]["change_note"])["user_action"] == "cancel"
        return r.json()

    def test_official_fetch_reopens_a_manual_cancel(self, client, db):
        _official(db, "a")
        self._cancel(client)
        db.expire_all()
        assert store.get_head(db, "US_FOMC:2026-12").status == "CANCELLED"
        row = _official(db, "b", at="2026-12-03T06:00:00+00:00")
        assert row.outcome == "ok" and row.events_revised == 1 and row.error is None
        db.expire_all()
        h = store.get_head(db, "US_FOMC:2026-12")
        assert (h.status, h.source_id) == ("CONFIRMED", "FED_FOMC")
        revs = store.revisions_of(db, "US_FOMC:2026-12")
        assert [r.status for r in revs] == ["CONFIRMED", "CANCELLED", "CONFIRMED"]
        assert revs[-1].change_note == store.REOPEN_NOTE and revs[-1].entered_by == "fetcher:FED_FOMC"
        (c,) = CF.health_open_conflicts(db)
        assert c["kind"] == "cancel_vs_scheduled"

    def test_an_official_cancellation_stays_terminal(self, db):
        _official(db, "a")
        _official(db, "b", at="2026-12-02T06:00:00+00:00", status="CANCELLED")
        row = _official(db, "c", at="2026-12-03T06:00:00+00:00")
        assert row.events_revised == 0 and "not allowed" in (row.error or "")
        db.expire_all()
        assert store.get_head(db, "US_FOMC:2026-12").status == "CANCELLED"

    def test_a_manual_entry_never_reopens_a_cancel(self, client, db):
        _official(db, "a")
        self._cancel(client)
        r = client.post("/api/calendar/manual", json={**MANUAL_FOMC, "title": "FOMC statement", "event_date": "2026-12-09",
                                                      "decision_ts": "2026-12-09T19:00:00+00:00", "note": "undo",
                                                      "action": "confirm"})
        assert r.status_code == 409

    def test_the_helper(self, db):
        _official(db, "a")
        h = store.get_head(db, "US_FOMC:2026-12")
        assert store.reopens_manual_cancel(h, "FED_FOMC") is False          # not cancelled
