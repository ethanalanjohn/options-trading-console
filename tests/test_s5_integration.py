"""
Stage-5 integration: the decision-window guard on the background jobs
(backend/main.py _decision_quiet / _decision_quiet_bounds).

The eventcal_* and history_* jobs are scheduled outside market hours
(07:30 / 07:35 / Sun 08:00 / Sun 08:15 / 08:30 / 18:45 / 21:30 IST), but on a
laptop a run missed during sleep fires on WAKE (misfire_grace_time=None) and a
restart (uvicorn --reload, a deploy) runs the startup catch-ups at once.  A
wake or restart just before 15:00 would then fetch / write / occupy scheduler
threads while the 15:00 decision capture runs.  The guard defers any such run
that starts inside [decision time - decision_quiet_before_min,
decision_quiet_until) on a trading day to ONE one-shot run at
decision_quiet_until (replace_existing: several fires = one deferred run).
The chain / decision / mark jobs are never guarded.
"""
from __future__ import annotations

import datetime as dt
import logging

import pytest
import pytz
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger

import backend.main as main_mod
from backend.settings import get_settings

IST = pytz.timezone("Asia/Kolkata")

GUARDED = {"eventcal_refresh", "eventcal_horizon_watch", "eventcal_verify", "history_eod",
           "history_retry_evening", "history_retry_morning", "vol_history_verify"}
STARTUP_GUARDED = {"eventcal_startup", "history_startup"}


def ist(y, mo, d, h=0, mi=0):
    return IST.localize(dt.datetime(y, mo, d, h, mi))


def _jobs():
    logging.disable(logging.WARNING)
    try:
        return {j.id: j for j in main_mod._build_scheduler(get_settings()).get_jobs()}
    finally:
        logging.disable(logging.NOTSET)


# ── the window ────────────────────────────────────────────────────────────────

def test_bounds_follow_the_paper_rule_decision_time():
    from backend.rules import paper
    h, m = paper.decision_hm()
    start, end = main_mod._decision_quiet_bounds(get_settings())
    assert (h, m) == (15, 0)
    assert start == dt.time(14, 40) and end == dt.time(15, 30)


@pytest.mark.parametrize("now,inside", [
    (ist(2026, 11, 16, 14, 39), False),       # Monday: just before the window
    (ist(2026, 11, 16, 14, 40), True),
    (ist(2026, 11, 16, 15, 0), True),
    (ist(2026, 11, 16, 15, 29), True),
    (ist(2026, 11, 16, 15, 30), False),       # window end is exclusive
    (ist(2026, 11, 16, 9, 40), False),        # a morning wake runs at once
    (ist(2026, 11, 14, 15, 0), False),        # Saturday: no decision
    (ist(2026, 11, 24, 15, 0), False),        # NSE holiday (Gurunanak Jayanti)
])
def test_window_detection(now, inside):
    bounds = (dt.time(14, 40), dt.time(15, 30))
    until = main_mod._decision_window_until(now, bounds)
    if inside:
        assert until == IST.localize(dt.datetime.combine(now.date(), dt.time(15, 30)))
    else:
        assert until is None


# ── registration ──────────────────────────────────────────────────────────────

def test_exactly_the_background_jobs_are_guarded_and_keep_their_options():
    jobs = _jobs()
    assert GUARDED <= set(jobs)
    for jid, j in jobs.items():
        guarded = getattr(j.func, "_decision_quiet_job_id", None)
        if jid in GUARDED:
            assert guarded == jid, jid
            assert j.misfire_grace_time is None and j.coalesce is True and j.max_instances == 1, jid
        else:
            assert guarded is None, jid               # chain / decision / mark / eod / refit: untouched
    assert jobs["v1paper_eval"].func is main_mod.v1_paper_eval_job
    assert jobs["history_eod"].func.__name__ == "history_eod_job"


def test_startup_catchups_are_guarded():
    got = dict(main_mod._startup_catchup_jobs(get_settings()))
    assert set(got) == STARTUP_GUARDED
    for jid, fn in got.items():
        assert fn._decision_quiet_job_id == jid


def test_no_background_job_is_scheduled_inside_market_hours():
    """Nominal fire times over four weeks: none in 09:15-15:30 IST."""
    jobs = _jobs()
    t0, t1 = ist(2026, 11, 16), ist(2026, 12, 14)
    for jid in GUARDED:
        trig = jobs[jid].trigger
        assert isinstance(trig, CronTrigger)
        t, n = trig.get_next_fire_time(None, t0), 0
        while t is not None and t < t1:
            assert not (dt.time(9, 15) <= t.astimezone(IST).time() < dt.time(15, 30)), (jid, t)
            t, n = trig.get_next_fire_time(t, t + dt.timedelta(seconds=1)), n + 1
        assert n >= 4, jid


# ── deferral ──────────────────────────────────────────────────────────────────

@pytest.fixture
def sched(monkeypatch):
    s = BackgroundScheduler(timezone=IST)
    s.start(paused=True)                                  # running, but never fires during the test
    monkeypatch.setattr(main_mod, "_scheduler", s)
    yield s
    s.shutdown(wait=False)


def _guarded(calls, jid="eventcal_refresh"):
    def job(trigger="cron"):
        calls.append(trigger)
        return {"job": jid, "outcome": "ok", "trigger": trigger}
    return main_mod._decision_quiet(jid, job, (dt.time(14, 40), dt.time(15, 30)))


def test_wake_inside_the_window_defers_once_to_the_window_end(sched, monkeypatch, caplog):
    calls: list = []
    g = _guarded(calls)
    monkeypatch.setattr(main_mod, "_now_ist", lambda: ist(2026, 11, 16, 14, 52))
    with caplog.at_level(logging.INFO, logger="backend.main"):
        out1 = g(trigger="cron")                          # the 07:30 run missed during sleep, on wake
        out2 = g(trigger="cron")                          # a second fire on the same wake
    assert calls == []
    assert out1["outcome"] == out2["outcome"] == "deferred"
    assert out1["until"] == "2026-11-16T15:30:00+05:30"
    deferred = [j for j in sched.get_jobs() if j.id.startswith("eventcal_refresh")]
    assert [j.id for j in deferred] == ["eventcal_refresh_deferred"]           # never piles up
    j = deferred[0]
    assert isinstance(j.trigger, DateTrigger) and j.trigger.run_date == ist(2026, 11, 16, 15, 30)
    assert j.misfire_grace_time is None and j.coalesce is True and j.max_instances == 1
    assert j.kwargs == {"trigger": "cron"}
    assert "deferred" in caplog.text and "15:30" in caplog.text

    # at the window end the deferred run executes the job exactly once
    monkeypatch.setattr(main_mod, "_now_ist", lambda: ist(2026, 11, 16, 15, 30))
    out = j.func(*j.args, **j.kwargs)
    assert calls == ["cron"] and out["outcome"] == "ok"


def test_outside_the_window_runs_now_and_schedules_nothing(sched, monkeypatch):
    calls: list = []
    g = _guarded(calls)
    for now in (ist(2026, 11, 16, 9, 40), ist(2026, 11, 16, 15, 45), ist(2026, 11, 14, 15, 0)):
        monkeypatch.setattr(main_mod, "_now_ist", lambda now=now: now)
        assert g(trigger="startup")["outcome"] == "ok"
    assert calls == ["startup"] * 3 and sched.get_jobs() == []


def test_without_a_running_scheduler_the_run_is_never_lost(monkeypatch):
    calls: list = []
    g = _guarded(calls)
    monkeypatch.setattr(main_mod, "_scheduler", None)
    monkeypatch.setattr(main_mod, "_now_ist", lambda: ist(2026, 11, 16, 15, 0))
    assert g()["outcome"] == "ok" and calls == ["cron"]


def test_a_failing_guard_runs_the_job_and_never_raises(sched, monkeypatch, caplog):
    calls: list = []
    g = _guarded(calls)

    def boom():
        raise RuntimeError("clock")
    monkeypatch.setattr(main_mod, "_now_ist", boom)
    with caplog.at_level(logging.ERROR, logger="backend.main"):
        assert g()["outcome"] == "ok"
    assert calls == ["cron"] and "decision-window guard" in caplog.text


def test_guard_wraps_preserve_name_and_job_identity():
    def history_eod_job():
        return {}
    g = main_mod._decision_quiet("history_eod", history_eod_job, (dt.time(14, 40), dt.time(15, 30)))
    assert g.__name__ == "history_eod_job" and g.__wrapped__ is history_eod_job
