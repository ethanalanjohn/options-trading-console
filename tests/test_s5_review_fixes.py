"""
Stage-5 review fixes (decision safety + trigger drift).

  1. The decision-window guard re-checks the window AFTER each module lock is
     acquired (eventcal / history / alerts) and caps every lock wait at the
     next window start; a run stopped either way is deferred once, to the
     window end, coalesced, with no DB work.  The post-decision alert run in
     v1paper_eval runs after the evaluation and can neither delay it nor
     change its outcome.
  3. ensure_eventcal_triggers / ensure_v1_pit_hardening replace a STALE
     trigger (stored sql != current DDL) in one savepoint.
"""
from __future__ import annotations

import datetime as dt
import threading
import time

import pytest
import pytz
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.date import DateTrigger
from sqlalchemy import create_engine, text

import backend.main as main_mod
from backend.eventcal import alerts as AL
from backend.eventcal import ingest_run as IR
from backend.eventcal import jobs
from backend.history import jobs as HJ

IST = pytz.timezone("Asia/Kolkata")
BOUNDS = (dt.time(14, 40), dt.time(15, 30))


def ist(h, mi, s=0.0):
    """Monday 2026-11-16 (a trading day)."""
    return IST.localize(dt.datetime(2026, 11, 16, h, mi)) + dt.timedelta(seconds=s)


@pytest.fixture
def sched(monkeypatch):
    s = BackgroundScheduler(timezone=IST)
    s.start(paused=True)
    monkeypatch.setattr(main_mod, "_scheduler", s)
    yield s
    s.shutdown(wait=False)


def _no_db(calls):
    def factory():
        calls.append("session")
        raise AssertionError("no DB work inside the decision window")
    return factory


def _deferred(sched, jid):
    (j,) = [j for j in sched.get_jobs() if j.id == f"{jid}_deferred"]
    assert isinstance(j.trigger, DateTrigger) and j.trigger.run_date == ist(15, 30)
    return j


# ── 1a: re-check after the lock ──────────────────────────────────────────────

def test_fired_1435_lock_at_1441_defers_and_writes_nothing(sched, monkeypatch):
    clock = {"t": ist(14, 35)}
    monkeypatch.setattr(main_mod, "_now_ist", lambda: clock["t"])
    db_calls: list = []
    monkeypatch.setattr(jobs, "get_session", _no_db(db_calls))
    monkeypatch.setattr(IR, "run_feeds", lambda *a, **k: db_calls.append("fetch") or [])
    monkeypatch.setattr(jobs, "_write_failed_run", lambda *a, **k: db_calls.append("failed_run"))

    jobs._LOCK.acquire()                                   # another eventcal job is running

    def other():
        time.sleep(0.3)
        clock["t"] = ist(14, 41)                           # ... and finishes at 14:41
        jobs._LOCK.release()
    th = threading.Thread(target=other)
    th.start()
    g = main_mod._decision_quiet("eventcal_refresh", jobs.eventcal_refresh_job, BOUNDS)
    out = g(trigger="cron")
    th.join()
    assert out["outcome"] == "deferred" and out["until"] == "2026-11-16T15:30:00+05:30"
    assert "inside the decision window" in out["reason"]
    assert db_calls == []                                  # no session, no fetch, no run row, no alert run
    assert jobs._LOCK.acquire(blocking=False)              # the lock was released
    jobs._LOCK.release()
    j = _deferred(sched, "eventcal_refresh")
    assert j.kwargs == {"trigger": "cron"} and j.coalesce is True and j.max_instances == 1
    assert j.misfire_grace_time is None
    # a second fire stopped the same way is still ONE deferred run
    clock["t"] = ist(14, 35)
    monkeypatch.setattr(jobs, "_LOCK", _SwitchingLock(clock, ist(14, 41)))
    assert g(trigger="cron")["outcome"] == "deferred"
    assert [x.id for x in sched.get_jobs()] == ["eventcal_refresh_deferred"]


class _SwitchingLock:
    """A free lock whose acquisition moves the clock (the wait 'took' until then)."""

    def __init__(self, clock, to):
        self.clock, self.to, self._l = clock, to, threading.Lock()

    def acquire(self, timeout=-1, blocking=True):
        self.clock["t"] = self.to
        return self._l.acquire(timeout=timeout) if blocking else self._l.acquire(False)

    def release(self):
        self._l.release()


def test_history_job_lock_got_inside_the_window_defers(sched, monkeypatch):
    clock = {"t": ist(14, 30)}
    monkeypatch.setattr(main_mod, "_now_ist", lambda: clock["t"])
    monkeypatch.setattr(HJ, "LOCK", _SwitchingLock(clock, ist(14, 41)))
    work: list = []

    def history_job():
        if not HJ.acquire("history_eod"):
            return {"error": "history lock wait timed out"}
        try:
            work.append("ingest")
            return {"outcome": "ok"}
        finally:
            HJ.release()
    out = main_mod._decision_quiet("history_eod", history_job, BOUNDS)()
    assert out["outcome"] == "deferred" and work == []
    _deferred(sched, "history_eod")


def test_outside_the_window_the_armed_job_runs_normally(sched, monkeypatch):
    monkeypatch.setattr(main_mod, "_now_ist", lambda: ist(10, 0))
    work: list = []

    def job():
        assert jobs._acquire("eventcal_refresh")
        try:
            work.append(1)
        finally:
            jobs._LOCK.release()
        return {"outcome": "ok"}
    assert main_mod._decision_quiet("eventcal_refresh", job, BOUNDS)()["outcome"] == "ok"
    assert work == [1] and sched.get_jobs() == []


# ── 1b: the lock wait is capped at the window start ──────────────────────────

def _live_clock(start):
    t0 = time.monotonic()
    return lambda: start + dt.timedelta(seconds=time.monotonic() - t0)


@pytest.mark.parametrize("which", ["eventcal", "history", "alerts"])
def test_lock_wait_is_capped_at_the_window_start(sched, monkeypatch, which):
    """Fired at 14:39:59.4 with the lock held: the 30-min (10-min for alerts)
    wait gives up at 14:40:00 and defers; it never waits into the window."""
    monkeypatch.setattr(main_mod, "_now_ist", _live_clock(ist(14, 39, 59.4)))
    for mod in (jobs, HJ, AL):                             # any wait longer than the 0.6 s left (bounded here
        monkeypatch.setattr(mod, "LOCK_WAIT_S", 5.0)       # so the unfixed code fails fast instead of hanging)
    work: list = []
    lock = {"eventcal": jobs._LOCK, "history": HJ.LOCK, "alerts": AL._LOCK}[which]

    def job():
        if which == "eventcal":
            got = jobs._acquire("eventcal_refresh")
        elif which == "history":
            got = HJ.acquire("history_eod")
        else:
            return AL.run_alerts("cron", session_factory=_no_db(work))
        if got:
            work.append("work")
        # a second lock in the same run (the catch-ups chain jobs): no second wait
        t = time.monotonic()
        got2 = HJ.acquire("history_retry")
        if got2:
            HJ.release()
        assert not got2 and time.monotonic() - t < 0.05
        return {"outcome": "skipped"}

    lock.acquire()
    try:
        t = time.monotonic()
        out = main_mod._decision_quiet("eventcal_refresh", job, BOUNDS)()
        took = time.monotonic() - t
    finally:
        lock.release()
    assert 0.3 <= took < 3.0                               # ~0.6 s: the time left to 14:40, not the wait
    assert out["outcome"] == "deferred" and "window start" in out["reason"]
    assert work == []
    _deferred(sched, "eventcal_refresh")


def test_without_a_guard_the_wait_is_unchanged(monkeypatch):
    """Tests / CLI (no armed context): the plain timed acquire."""
    monkeypatch.setattr(jobs, "LOCK_WAIT_S", 0.2)
    jobs._LOCK.acquire()
    try:
        t = time.monotonic()
        assert jobs._acquire("x") is False
        assert time.monotonic() - t >= 0.19
    finally:
        jobs._LOCK.release()


# ── 1c: the post-decision alert run ──────────────────────────────────────────

@pytest.fixture
def paper(monkeypatch):
    import backend.rules.paper as P
    calls: list = []
    decision = {"date": "2026-11-16", "evaluated": 3, "opened": [{"variant": "A", "position_id": 9}]}
    monkeypatch.setattr(main_mod, "capture_decision_quotes", lambda *a, **k: calls.append("capture") or {"x": 1})
    monkeypatch.setattr(main_mod, "refresh_all_chains", lambda *a, **k: calls.append("full_pass") or [])
    monkeypatch.setattr(P, "run_paper_evaluation", lambda engine: calls.append("evaluate") or dict(decision))
    return calls, decision


def _strip(res):
    return {k: v for k, v in res.items() if k not in ("alerts", "decision_capture")}


def test_alert_run_comes_after_the_evaluation(paper, monkeypatch):
    calls, decision = paper
    monkeypatch.setattr(main_mod, "_scheduler", None)
    monkeypatch.setattr(AL, "run_alerts", lambda **kw: calls.append("alerts") or {"outcome": "ok"})
    res = main_mod.v1_paper_eval_job()
    assert calls == ["capture", "full_pass", "evaluate", "alerts"]
    assert _strip(res) == decision


def test_alert_failure_never_changes_the_decision(paper, monkeypatch):
    calls, decision = paper

    def boom():
        raise RuntimeError("alerts exploded")
    monkeypatch.setattr(main_mod, "_paper_decision_alerts", boom)
    res = main_mod.v1_paper_eval_job()                     # never raises
    assert _strip(res) == decision and calls == ["capture", "full_pass", "evaluate"]
    assert res["alerts"]["outcome"] == "failed" and "alerts exploded" in res["alerts"]["error"]


def test_slow_alert_lock_never_holds_the_decision_job(paper, sched, monkeypatch):
    """Another alert run holds the alerts lock: the decision job returns at
    once with its outcome; the alert run is its own scheduler job."""
    calls, decision = paper
    monkeypatch.setattr(AL, "LOCK_WAIT_S", 2.0)
    AL._LOCK.acquire()
    try:
        t = time.monotonic()
        res = main_mod.v1_paper_eval_job()
        took = time.monotonic() - t
    finally:
        AL._LOCK.release()
    assert took < 1.0
    assert _strip(res) == decision and calls == ["capture", "full_pass", "evaluate"]
    assert res["alerts"]["outcome"] == "queued"
    (j,) = [j for j in sched.get_jobs() if j.id == "eventcal_alerts_v1paper"]
    assert j.func is main_mod._run_paper_decision_alerts and j.max_instances == 1


# ── 3: stale triggers are replaced ───────────────────────────────────────────

def _trigger_sql(eng, name):
    with eng.connect() as c:
        return c.execute(text("SELECT sql FROM sqlite_master WHERE type = 'trigger' AND name = :n"),
                         {"n": name}).scalar()


def _alert_db(tmp_path):
    import backend.forecast.registry  # noqa: F401
    import backend.rules.models  # noqa: F401
    from backend.db.models import Base
    eng = create_engine(f"sqlite:///{tmp_path / 'trg.db'}")
    Base.metadata.create_all(eng)
    with eng.begin() as c:
        c.execute(text("INSERT INTO eventcal_alert_v2 (dedup_key, kind, level, first_seen, title, message, payload, "
                       "run_trigger) VALUES ('k', 'RISK_CLUSTER', 'WARN', 't', 'title', 'm', '{}', 'test')"))
    return eng


STALE_EAL2 = ("CREATE TRIGGER trg_eal2_ack_only BEFORE UPDATE ON eventcal_alert_v2 "
              "WHEN NOT (NEW.\"id\" IS OLD.\"id\" AND NEW.\"kind\" IS OLD.\"kind\") "
              "BEGIN SELECT RAISE(ABORT, 'stale'); END")


def test_stale_alert_trigger_is_replaced(tmp_path):
    from backend.eventcal import models as EM
    eng = _alert_db(tmp_path)
    current = _trigger_sql(eng, "trg_eal2_ack_only")
    with eng.begin() as c:
        c.execute(text("DROP TRIGGER trg_eal2_ack_only"))
        c.execute(text(STALE_EAL2))                        # an old column list: title not covered
    with eng.begin() as c:                                 # the stale trigger lets a title edit through
        c.execute(text("UPDATE eventcal_alert_v2 SET title = 'edited'"))
    EM.ensure_eventcal_triggers(eng)
    assert _trigger_sql(eng, "trg_eal2_ack_only") == current
    with pytest.raises(Exception, match="append-only"):
        with eng.begin() as c:
            c.execute(text("UPDATE eventcal_alert_v2 SET title = 'again'"))
    EM.ensure_eventcal_triggers(eng)                       # idempotent: an up-to-date trigger is kept
    assert _trigger_sql(eng, "trg_eal2_ack_only") == current
    eng.dispose()


def test_failed_replacement_keeps_the_old_trigger(tmp_path, monkeypatch):
    from backend.eventcal import models as EM
    eng = _alert_db(tmp_path)
    with eng.begin() as c:
        c.execute(text("DROP TRIGGER trg_eal2_ack_only"))
        c.execute(text(STALE_EAL2))
    broken = ("CREATE TRIGGER IF NOT EXISTS trg_eal2_ack_only BEFORE UPDATE ON eventcal_alert_v2 "
              "WHEN NOT (( BEGIN SELECT RAISE(ABORT, 'x'); END")                  # a syntax error
    monkeypatch.setattr(EM, "_PART12_TABLE_TRIGGERS",
                        (("eventcal_alert_v2", (broken,) + EM._ALERT_TRIGGERS[1:]),) + EM._PART12_TABLE_TRIGGERS[1:])
    with pytest.raises(Exception):
        EM.ensure_eventcal_triggers(eng)
    assert _trigger_sql(eng, "trg_eal2_ack_only") == STALE_EAL2   # DROP rolled back with the failed CREATE
    eng.dispose()


def test_stale_v1_append_only_trigger_is_replaced(tmp_path):
    import backend.rules.events as EV
    from backend.db.models import Base
    eng = create_engine(f"sqlite:///{tmp_path / 'v1.db'}")
    Base.metadata.create_all(eng)                          # born hardened (after_create hook)
    current = _trigger_sql(eng, "trg_ecv1_no_update")
    assert current is not None
    with eng.begin() as c:
        c.execute(text("INSERT INTO event_calendar_v1 (event_type, event_date, known_at, doc_id, source_url, title) "
                       "VALUES ('US_CPI', '2026-12-10', '2026-08-01T06:00:00+00:00', 'DOC', 'https://x', 't')"))
        c.execute(text("DROP TRIGGER trg_ecv1_no_update"))
        c.execute(text("CREATE TRIGGER trg_ecv1_no_update BEFORE UPDATE ON event_calendar_v1 "
                       "WHEN NOT (NEW.\"id\" IS OLD.\"id\") BEGIN SELECT RAISE(ABORT, 'stale'); END"))
    with eng.begin() as c:
        c.execute(text("UPDATE event_calendar_v1 SET title = 'edited'"))   # the stale column list allows it
    assert EV.ensure_v1_pit_hardening(eng) == []
    assert _trigger_sql(eng, "trg_ecv1_no_update") == current
    with pytest.raises(Exception, match="append-only"):
        with eng.begin() as c:
            c.execute(text("UPDATE event_calendar_v1 SET title = 'again'"))
    eng.dispose()
