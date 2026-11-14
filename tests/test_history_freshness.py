"""
tests/test_history_freshness.py — the two data-freshness gaps found in live
operation (builder 2/4; backend/history/jobs.py, main.history_retry_job,
main.vol_history_verify_job, main.history_startup_catchup).

Pins, all offline (fake NSE session keyed by URL, stubbed yfinance, a temp DB,
a pinned clock):
  * LATE BHAVCOPY: the retry slots are registered (21:30 Mon-Fri, 08:30 Tue-Sat,
    _CHAIN_JOB_OPTS); a Friday 18:50 404 is retried at 21:30 (still 404) and
    picked up at Saturday 08:30 through the real fetch.ingest_range; an ok
    date is never refetched (its log row is untouched); a retry fires only
    for dates still missing; known holidays and dates before their 21:30
    eligibility are never requested; the two slots firing together on wake
    (APScheduler's own run_job, coalesced) request once; the startup
    catch-up requests nothing more;
  * VOL HISTORY: an ingest (retry or EOD job) extends vol_feature_history by
    the newly available session(s) through vol_features.backfill, never
    touching an existing row; an empty table is reported, never auto-built;
  * VERIFY: the weekly verify runs read-only, records its mismatch count in
    eventcal_job_run_v2 and /api/calendar/health surfaces it as a
    data-quality warning (VOL_HISTORY_STALE_ROWS); no row is rewritten; a
    failed verify and stored rows behind the input frontier are warnings
    too; startup runs an overdue verify once and a cron verify within 24 h of
    it is skipped;
  * every job returns an outcome and never raises.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import io
import json
import logging
import shutil
import zipfile
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

import backend.rules.models  # noqa: F401  (register every app table on Base)
import backend.rules.events  # noqa: F401
import backend.forecast.registry  # noqa: F401
import backend.eventcal.models  # noqa: F401
from backend.db.models import Base
from backend.history import bhavcopy_nse as bc
from backend.history import jobs as HJ
from backend.history import store
from backend.history import vol_features as VF
from backend.history.fetch import HttpFetcher as RealHttpFetcher
from backend.settings import get_settings

from tests.test_vol_history_backfill import SESSIONS, _seed

IST = store.IST
FIX = Path(__file__).parent / "fixtures" / "history"
FRI, SAT = dt.date(2026, 11, 13), dt.date(2026, 11, 14)


def ist(y, mo, d, h=0, mi=0):
    return IST.localize(dt.datetime(y, mo, d, h, mi))


def _udiff_zip_for(d: dt.date) -> bytes:
    """The real 2026-11-09 UDiFF fixture re-dated to `d` (TradDt / BizDt)."""
    src = (FIX / "BhavCopy_NSE_FO_0_0_0_20261109_F_0000.csv").read_text()
    lines = src.splitlines(keepends=True)
    out = [lines[0]] + [ln.replace("2026-11-09,2026-11-09,", f"{d.isoformat()},{d.isoformat()},", 1)
                        for ln in lines[1:]]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(bc.file_name(bc.url_for(d, bc.UDIFF))[:-len(".zip")], "".join(out))
    return buf.getvalue()


class _Resp:
    def __init__(self, status, content=b""):
        self.status_code, self.content = status, content


class FakeNSE:
    """URL -> bytes (200) or status; anything unlisted is a 404."""

    def __init__(self):
        self.routes: dict[str, object] = {}
        self.calls: list[str] = []

    def get(self, url, headers=None, timeout=None):
        self.calls.append(url)
        r = self.routes.get(url, 404)
        return _Resp(200, r) if isinstance(r, bytes) else _Resp(r)


def _settings(**kw):
    base = get_settings()
    sched = base.schedule.model_copy(update={"history_archive_dir": "", **kw})
    return base.model_copy(update={"schedule": sched})


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """A temp app DB (every table on Base), the app's db_path pointed at it,
    a pinned clock that also stamps bhavcopy_file_log, a fake NSE, stubbed
    VIX.  Yields a control namespace."""
    import backend.main as main_mod
    import backend.db.session as session_mod
    import backend.history.fetch as fetch_mod
    import backend.history.vix as vix_mod

    path = tmp_path / "app.db"
    eng = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(eng)
    from backend.eventcal.models import ensure_eventcal_triggers
    ensure_eventcal_triggers(eng)
    eng.dispose()

    ctl = {"now": ist(2026, 11, 13, 18, 50), "path": path, "nse": FakeNSE(), "vix": []}
    monkeypatch.setattr(session_mod, "db_path", lambda: path)
    monkeypatch.setattr(main_mod, "_now_ist", lambda: ctl["now"])
    monkeypatch.setattr(store, "now_ist_iso", lambda: ctl["now"].isoformat(timespec="seconds"))
    monkeypatch.setattr(HJ, "_now_utc", lambda: ctl["now"].astimezone(dt.timezone.utc))
    monkeypatch.setattr(main_mod, "get_settings", lambda: _settings())
    monkeypatch.setattr(fetch_mod, "HttpFetcher",
                        lambda *a, **k: RealHttpFetcher(ctl["nse"], spacing_s=0.0, sleep=lambda s: None))

    def fake_vix(start, end, **kw):
        ctl["vix"].append((start, end))
        return [{"date": end.isoformat(), "open": 13.0, "high": 13.5, "low": 12.9, "close": 13.2,
                 "prev_close": None}], 0

    monkeypatch.setattr(vix_mod, "fetch_vix_yfinance", fake_vix)
    ctl["main"] = main_mod
    ctl["eng"] = lambda: create_engine(f"sqlite:///{path}")
    return ctl


def _log_ok(eng, *dates: dt.date, fetched_at="2026-11-12T19:00:00+05:30"):
    with eng.begin() as c:
        for d in dates:
            c.execute(text("INSERT INTO bhavcopy_file_log (trade_date, format, url, status, http_status, rows_kept, "
                           "sha256, detail, fetched_at) VALUES (:d, 'udiff', :u, 'ok', 200, 10, :sha, NULL, :f)"),
                      {"d": d.isoformat(), "u": bc.url_for(d, bc.UDIFF), "sha": "a" * 64, "f": fetched_at})


def _log_rows(eng):
    with eng.connect() as c:
        return {(r.trade_date, r.format): dict(r._mapping) for r in
                c.execute(text("SELECT * FROM bhavcopy_file_log ORDER BY trade_date"))}


def _url(d):
    return bc.url_for(d, bc.UDIFF)


# ── 1. registration ───────────────────────────────────────────────────────────

def _jobs(settings=None):
    import backend.main as main_mod
    logging.disable(logging.WARNING)
    try:
        return {j.id: j for j in main_mod._build_scheduler(settings or get_settings()).get_jobs()}
    finally:
        logging.disable(logging.NOTSET)


def test_retry_and_verify_jobs_registered_with_sleep_wake_options():
    from apscheduler.triggers.cron import CronTrigger
    jobs = _jobs()
    expect = {"history_retry_evening": ("21", "30", "mon-fri", {"slot": "evening", "trigger": "cron"}),
              "history_retry_morning": ("8", "30", "tue-sat", {"slot": "morning", "trigger": "cron"}),
              "vol_history_verify": ("8", "15", "sun", {"trigger": "cron"})}
    for jid, (h, m, dow, kw) in expect.items():
        j = jobs[jid]
        assert isinstance(j.trigger, CronTrigger)
        f = {x.name: str(x) for x in j.trigger.fields}
        assert (f["hour"], f["minute"], f["day_of_week"]) == (h, m, dow), jid
        assert j.misfire_grace_time is None and j.coalesce is True and j.max_instances == 1, jid
        assert j.kwargs == kw and str(j.trigger.timezone) == "Asia/Kolkata"
    assert jobs["history_eod"].func.__name__ == "history_eod_job"     # unchanged


def test_retry_jobs_can_be_disabled():
    jobs = _jobs(_settings(history_retry_enabled=False, vol_history_verify_enabled=False))
    assert "history_retry_evening" not in jobs and "history_retry_morning" not in jobs
    assert "vol_history_verify" not in jobs and "history_eod" in jobs


# ── 2. late bhavcopy ──────────────────────────────────────────────────────────

def test_friday_404_is_retried_at_2130_and_picked_up_saturday_0830(env):
    main_mod, nse = env["main"], env["nse"]
    eng = env["eng"]()
    _log_ok(eng, dt.date(2026, 11, 6), dt.date(2026, 11, 9), dt.date(2026, 11, 11), dt.date(2026, 11, 12))
    before = _log_rows(eng)

    env["now"] = ist(2026, 11, 13, 18, 50)                   # the EOD job: NSE has not published yet
    out = main_mod.history_eod_job()
    assert out["bhavcopy"]["missing"] >= 1 and out["bhavcopy"]["ok"] == 0
    assert nse.calls == [_url(FRI)]                          # ok dates and the 10th (holiday) not requested
    assert _log_rows(eng)[(FRI.isoformat(), "udiff")]["http_status"] == 404

    env["now"] = ist(2026, 11, 13, 21, 30)                   # evening retry: still 404
    r1 = main_mod.history_retry_job(slot="evening")
    assert r1["outcome"] == "still_missing" and r1["plan"]["due"] == [FRI.isoformat()]
    assert nse.calls == [_url(FRI)] * 2

    nse.routes[_url(FRI)] = _udiff_zip_for(FRI)              # NSE publishes later that night
    env["now"] = ist(2026, 11, 14, 8, 30)                    # Saturday 08:30 — the next calendar day
    r2 = main_mod.history_retry_job(slot="morning")
    assert r2["outcome"] == "ok" and r2["plan"]["latest_due"] == FRI.isoformat()
    assert r2["bhavcopy"][0]["ok"] == 1 and r2["bhavcopy"][0]["rows_kept"] > 0
    assert nse.calls == [_url(FRI)] * 3
    rows = _log_rows(eng)
    assert rows[(FRI.isoformat(), "udiff")]["status"] == "ok"
    with eng.connect() as c:
        assert c.execute(text("SELECT COUNT(*) FROM fo_bhavcopy_row WHERE trade_date = :d"),
                         {"d": FRI.isoformat()}).scalar() == r2["bhavcopy"][0]["rows_kept"]
    assert env["vix"][-1][1] == FRI                          # VIX refreshed through the new date
    for k, v in before.items():                              # ok dates: rows untouched (never refetched)
        assert rows[k] == v

    # a later trigger the same morning (startup, or the other slot): nothing to do, no request
    env["now"] = ist(2026, 11, 14, 9, 45)
    r3 = main_mod.history_retry_job(slot="startup", trigger="startup")
    assert r3["outcome"] == "nothing_due" and nse.calls == [_url(FRI)] * 3
    eng.dispose()


def test_retry_fires_only_for_missing_dates(env):
    main_mod, nse = env["main"], env["nse"]
    eng = env["eng"]()
    _log_ok(eng, dt.date(2026, 11, 11), dt.date(2026, 11, 13))          # Thu 12th missing: no log row
    env["now"] = ist(2026, 11, 13, 21, 30)
    out = main_mod.history_retry_job(slot="evening")
    assert out["plan"]["due"] == ["2026-11-12"]
    assert nse.calls == [_url(dt.date(2026, 11, 12))]
    reasons = {s["date"]: s["reason"] for s in out["plan"]["skipped"]}
    assert "never refetched" in reasons["2026-11-11"] and "never refetched" in reasons["2026-11-13"]
    assert "holiday" in reasons["2026-11-10"]

    nse.calls.clear()
    with eng.begin() as c:                                   # NSE file ingested by hand: now ok
        c.execute(text("DELETE FROM bhavcopy_file_log WHERE trade_date = '2026-11-12'"))
    _log_ok(eng, dt.date(2026, 11, 12))
    env["now"] = ist(2026, 11, 14, 8, 30)
    out = main_mod.history_retry_job(slot="morning")
    assert out["outcome"] == "nothing_due" and nse.calls == []
    assert out["vol_history"]["outcome"] in ("not_needed", "skipped")
    eng.dispose()


def test_known_holiday_and_pre_2130_dates_are_never_requested(env):
    main_mod, nse = env["main"], env["nse"]
    eng = env["eng"]()
    _log_ok(eng, dt.date(2026, 11, 9))
    env["now"] = ist(2026, 11, 11, 8, 30)                    # Wed 08:30: latest due = Tue 10th (holiday)
    out = main_mod.history_retry_job(slot="morning")
    assert out["outcome"] == "nothing_due" and nse.calls == []
    assert any(s["date"] == "2026-11-10" and "holiday" in s["reason"] for s in out["plan"]["skipped"])

    _log_ok(eng, dt.date(2026, 11, 11), dt.date(2026, 11, 12))
    env["now"] = ist(2026, 11, 13, 18, 50)
    main_mod.history_eod_job()                               # Friday 404 at 18:50
    nse.calls.clear()
    env["now"] = ist(2026, 11, 13, 19, 40)                   # an app restart before 21:30
    out = main_mod.history_startup_catchup()
    assert out["retry"]["outcome"] == "nothing_due" and nse.calls == []
    assert any(s["date"] == FRI.isoformat() and "not eligible before" in s["reason"]
               for s in out["retry"]["plan"]["skipped"])
    eng.dispose()


def test_min_gap_guard_skips_a_date_just_tried(env):
    main_mod, nse = env["main"], env["nse"]
    eng = env["eng"]()
    _log_ok(eng, dt.date(2026, 11, 6), dt.date(2026, 11, 9), dt.date(2026, 11, 11), dt.date(2026, 11, 12))
    env["now"] = ist(2026, 11, 13, 22, 0)
    main_mod.history_eod_job()                               # a late (woken) EOD run tried Friday at 22:00
    assert nse.calls == [_url(FRI)]
    env["now"] = ist(2026, 11, 13, 22, 5)
    out = main_mod.history_retry_job(slot="evening")         # the 21:30 slot firing on the same wake
    assert out["outcome"] == "nothing_due" and nse.calls == [_url(FRI)]
    assert any("min old" in s["reason"] for s in out["plan"]["skipped"])
    eng.dispose()


def test_sleep_through_both_slots_runs_once_on_wake(env):
    """Laptop asleep from Friday 20:00 to Monday 07:00 after the 18:50 404:
    APScheduler (the registered options, its own run_job) runs each missed
    slot ONCE on wake; together they request Friday's file once; the startup
    catch-up of the same wake requests nothing more."""
    from apscheduler.events import EVENT_JOB_MISSED
    from apscheduler.executors.base import run_job
    main_mod, nse = env["main"], env["nse"]
    eng = env["eng"]()
    _log_ok(eng, dt.date(2026, 11, 11), dt.date(2026, 11, 12))
    env["now"] = ist(2026, 11, 13, 18, 50)
    main_mod.history_eod_job()
    nse.calls.clear()
    nse.routes[_url(FRI)] = _udiff_zip_for(FRI)

    jobs = _jobs()
    slept_from, wake = ist(2026, 11, 13, 20, 0), ist(2026, 11, 16, 7, 0)
    env["now"] = wake
    for jid in ("history_retry_evening", "history_retry_morning"):
        job = jobs[jid]
        run_times, t = [], job.trigger.get_next_fire_time(None, slept_from)
        while t is not None and t <= wake:
            run_times.append(t)
            t = job.trigger.get_next_fire_time(t, wake)
        assert len(run_times) == 1, jid                      # Fri 21:30 / Sat 08:30
        events = run_job(job, "default", run_times[-1:] if job.coalesce else run_times, "apscheduler.test")
        assert not any(e.code == EVENT_JOB_MISSED for e in events)
    assert nse.calls == [_url(FRI)]                          # once, by the first slot to run
    assert _log_rows(eng)[(FRI.isoformat(), "udiff")]["status"] == "ok"
    out = main_mod.history_startup_catchup()
    assert out["retry"]["outcome"] == "nothing_due" and nse.calls == [_url(FRI)]
    eng.dispose()


def test_sleep_through_both_slots_with_file_still_missing_requests_once(env):
    from apscheduler.executors.base import run_job
    main_mod, nse = env["main"], env["nse"]
    eng = env["eng"]()
    _log_ok(eng, dt.date(2026, 11, 11), dt.date(2026, 11, 12))
    env["now"] = ist(2026, 11, 13, 18, 50)
    main_mod.history_eod_job()
    nse.calls.clear()
    jobs = _jobs()
    env["now"] = ist(2026, 11, 16, 7, 0)
    for jid in ("history_retry_evening", "history_retry_morning"):
        run_job(jobs[jid], "default", [ist(2026, 11, 13, 21, 30)], "apscheduler.test")
    assert nse.calls == [_url(FRI)]                          # the second slot: min-gap guard
    eng.dispose()


def test_retry_never_raises(env, monkeypatch):
    import backend.history.fetch as fetch_mod
    main_mod = env["main"]
    env["now"] = ist(2026, 11, 13, 21, 30)
    monkeypatch.setattr(fetch_mod, "ingest_range", lambda *a, **k: 1 / 0)
    out = main_mod.history_retry_job(slot="evening")
    assert out["outcome"] == "failed" and out["bhavcopy"][0]["error"].startswith("ZeroDivisionError")
    monkeypatch.setattr(store, "make_engine", lambda *a, **k: 1 / 0)
    out = main_mod.history_retry_job(slot="evening")
    assert out["outcome"] == "failed" and "ZeroDivisionError" in out["error"]
    assert HJ.LOCK.acquire(blocking=False)                   # the lock was released
    HJ.LOCK.release()


# ── 3. vol_feature_history refresh ────────────────────────────────────────────

LAST = SESSIONS[-1]                                          # 2025-07-31 (Thursday)


@pytest.fixture(scope="module")
def vol_seed(tmp_path_factory) -> Path:
    """The vol-history fixture DB with the LAST session's bhavcopy held back
    (saved in a side table) and the history backfilled through the day
    before; every other session logged ok in bhavcopy_file_log."""
    p = _seed(tmp_path_factory.mktemp("hf") / "seed.db")
    eng = create_engine(f"sqlite:///{p}")
    Base.metadata.create_all(eng)                            # remaining app tables (job runs etc.)
    from backend.eventcal.models import ensure_eventcal_triggers
    ensure_eventcal_triggers(eng)
    with eng.begin() as c:
        c.execute(text("CREATE TABLE held_back AS SELECT * FROM fo_bhavcopy_row WHERE trade_date = :d"),
                  {"d": LAST.isoformat()})
        c.execute(text("DELETE FROM fo_bhavcopy_row WHERE trade_date = :d"), {"d": LAST.isoformat()})
    _log_ok(eng, *SESSIONS[:-1], fetched_at="2025-07-30T19:00:00+05:30")
    rep = VF.backfill(eng)
    assert rep.inserted[-1] == SESSIONS[-2].isoformat()
    eng.dispose()
    return p


@pytest.fixture()
def venv(vol_seed, env, monkeypatch, tmp_path):
    """env, but on a copy of vol_seed, with ingest_range faking NSE for the
    held-back session (ok on request)."""
    import backend.db.session as session_mod
    import backend.history.fetch as fetch_mod
    from backend.history.fetch import IngestSummary
    p = tmp_path / "vol.db"
    shutil.copy(vol_seed, p)
    monkeypatch.setattr(session_mod, "db_path", lambda: p)
    env["path"], env["eng"] = p, (lambda: create_engine(f"sqlite:///{p}"))
    env["ingested"] = []

    def fake_ingest(engine, start, end, **kw):
        s = IngestSummary(start.isoformat(), end.isoformat(), False)
        env["ingested"].append((start, end))
        d = start
        while d <= end:
            if d == LAST:
                with engine.begin() as c:
                    n = c.execute(text("INSERT INTO fo_bhavcopy_row SELECT * FROM held_back")).rowcount
                with Session(engine) as db, db.begin():
                    store.log_file(db, trade_date=d.isoformat(), fmt="udiff", url=_url(d), status="ok",
                                   http_status=200, rows_kept=n)
                s.ok += 1
                s.rows_kept += n
                s.last_ok = d.isoformat()
            d += dt.timedelta(days=1)
        return s

    monkeypatch.setattr(fetch_mod, "ingest_range", fake_ingest)
    env["now"] = ist(2025, 8, 1, 8, 30)                      # Friday 08:30: the morning retry for Thursday
    return env


def _vol_rows(eng) -> dict:
    return VF.existing_rows(eng)


def test_vol_history_extends_after_a_retry_ingest(venv):
    main_mod = venv["main"]
    eng = venv["eng"]()
    before = _vol_rows(eng)
    assert max(before) == SESSIONS[-2].isoformat()
    out = main_mod.history_retry_job(slot="morning")
    assert out["outcome"] == "ok" and venv["ingested"] == [(LAST, LAST)]   # ok dates were not re-ingested
    vh = out["vol_history"]
    assert vh["outcome"] == "ok" and vh["inserted"] == 1 and vh["first"] == vh["last"] == LAST.isoformat()
    after = _vol_rows(eng)
    assert set(after) == set(before) | {LAST.isoformat()}
    for k, row in before.items():                            # append-only: no existing row changed
        assert after[k] == row
    assert after[LAST.isoformat()]["iv_atm"] is not None
    with eng.connect() as c:                                 # the extension is on the audit trail
        runs = c.execute(text("SELECT job, trigger, outcome, summary FROM eventcal_job_run_v2 "
                              "WHERE job = 'vol_history_backfill'")).fetchall()
    assert len(runs) == 1 and runs[0].trigger == "history_retry" and json.loads(runs[0].summary)["inserted"] == 1

    # the new row equals what the manual script would store (same code path)
    ref = venv["path"].parent / "ref.db"
    shutil.copy(venv["path"], ref)
    reng = create_engine(f"sqlite:///{ref}")
    vr = VF.verify(reng)
    assert vr.mismatches == [] and vr.checked == len(after)
    reng.dispose()

    again = main_mod.history_retry_job(slot="morning")        # nothing new: nothing inserted
    assert again["outcome"] == "nothing_due" and again["vol_history"]["outcome"] == "not_needed"
    assert _vol_rows(eng) == after
    eng.dispose()


def test_vol_history_extends_after_the_eod_job(venv):
    main_mod = venv["main"]
    venv["now"] = ist(2025, 7, 31, 18, 45)
    out = main_mod.history_eod_job()
    assert out["bhavcopy"]["ok"] == 1
    assert out["vol_history"]["outcome"] == "ok" and out["vol_history"]["last"] == LAST.isoformat()
    eng = venv["eng"]()
    assert max(_vol_rows(eng)) == LAST.isoformat()
    eng.dispose()


def test_vol_backfill_stops_at_the_input_frontier_and_catches_up_later(venv):
    """VIX for the new session not in yet: the backfill is capped (no NULL
    frozen in); the next retry, once VIX lands, inserts the row."""
    main_mod = venv["main"]
    eng = venv["eng"]()
    with eng.begin() as c:
        c.execute(text("CREATE TABLE vix_held AS SELECT * FROM india_vix_daily WHERE date = :d"),
                  {"d": LAST.isoformat()})
        c.execute(text("DELETE FROM india_vix_daily WHERE date = :d"), {"d": LAST.isoformat()})
    import backend.history.vix as vix_mod
    venv_vix = {"rows": []}
    real_vix = vix_mod.fetch_vix_yfinance
    vix_mod.fetch_vix_yfinance = lambda s, e, **k: (venv_vix["rows"], 0)
    try:
        out = main_mod.history_retry_job(slot="morning")
        assert out["vol_history"]["outcome"] == "nothing_new"
        assert max(_vol_rows(eng)) == SESSIONS[-2].isoformat()
        info, warns = HJ.vol_history_health(eng)
        assert info["input_frontier"] == SESSIONS[-2].isoformat() and warns == []
        with eng.connect() as c:
            r = c.execute(text("SELECT * FROM vix_held")).mappings().one()
        venv_vix["rows"] = [{"date": r["date"], "open": r["open"], "high": r["high"], "low": r["low"],
                             "close": r["close"], "prev_close": r["prev_close"]}]
        venv["now"] = ist(2025, 8, 1, 9, 30)
        out = main_mod.history_startup_catchup()               # bhavcopy ok now; VIX lags -> refresh, extend
        assert out["retry"]["outcome"] == "nothing_due"
        assert out["retry"]["vix"]["stored"] == 1
        assert out["retry"]["vol_history"]["inserted"] == 1
        assert max(_vol_rows(eng)) == LAST.isoformat()
    finally:
        vix_mod.fetch_vix_yfinance = real_vix
    eng.dispose()


def test_empty_vol_history_is_reported_never_auto_built(env):
    eng = env["eng"]()
    with eng.begin() as c:
        c.execute(text("INSERT INTO fo_bhavcopy_row (trade_date, symbol, instrument, expiry, strike, opt_type, "
                       "close, settle, volume, underlying_price, traded, source_format, source_file, ingested_at) "
                       "VALUES ('2026-11-12', 'NIFTY', 'OPTIDX', '2026-11-17', 25000, 'CE', 100, 100, 1, 25000, 1, "
                       "'udiff', 'x', 'x')"))
    out = HJ.vol_history_incremental(eng, "NIFTY", trigger="test")
    assert out["outcome"] == "skipped" and "initial backfill is manual" in out["reason"]
    with eng.connect() as c:
        assert c.execute(text("SELECT COUNT(*) FROM vol_feature_history")).scalar() == 0
    eng.dispose()


# ── 4. weekly verify + /api/calendar/health ───────────────────────────────────

def _health(path: Path) -> dict:
    from backend.api.routes import calendar as calendar_routes
    from backend.db.session import get_db
    app = FastAPI()
    app.include_router(calendar_routes.router, prefix="/api")
    SL = sessionmaker(bind=create_engine(f"sqlite:///{path}"))

    def override():
        s = SL()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = override
    with TestClient(app) as c:
        r = c.get("/api/calendar/health")
    assert r.status_code == 200
    return r.json()


def _fingerprint(eng) -> str:
    with eng.connect() as c:
        rows = c.execute(text("SELECT * FROM vol_feature_history ORDER BY symbol, date")).fetchall()
    return hashlib.sha256(repr([tuple(r) for r in rows]).encode()).hexdigest()


def test_clean_verify_records_zero_and_health_has_no_warning(venv):
    main_mod = venv["main"]
    venv["now"] = ist(2025, 8, 3, 8, 15)                     # Sunday 08:15
    out = main_mod.vol_history_verify_job()
    assert out["outcome"] == "ok" and out["mismatches"] == 0 and out["checked"] == len(SESSIONS) - 1
    h = _health(venv["path"])
    assert h["data_quality_warnings"] == []
    assert h["vol_history"]["last_verify"]["mismatches"] == 0
    assert h["vol_history"]["latest_row"] == SESSIONS[-2].isoformat()
    assert "vol_history_verify" in h["scheduler"]["jobs"]
    assert "sources" in h and "horizon_warnings" in h            # the feed_health payload is intact


def test_verify_mismatch_surfaces_in_health_and_nothing_is_rewritten(venv):
    main_mod = venv["main"]
    eng = venv["eng"]()
    fp = _fingerprint(eng)
    bad = SESSIONS[20].isoformat()
    with eng.begin() as c:                                   # a revised India VIX close for one session
        c.execute(text("UPDATE india_vix_daily SET close = close + 1.5 WHERE date = :d"), {"d": bad})
    venv["now"] = ist(2025, 8, 3, 8, 15)
    out = main_mod.vol_history_verify_job()
    assert out["outcome"] == "partial" and out["mismatches"] >= 1 and bad in out["mismatch_dates"]
    assert _fingerprint(eng) == fp                           # read-only: never auto-rewritten
    h = _health(venv["path"])
    (w,) = [x for x in h["data_quality_warnings"] if x["warning"] == "VOL_HISTORY_STALE_ROWS"]
    assert w["mismatches"] == out["mismatches"] and w["checked"] == out["checked"]
    assert bad in w["first_dates"] and "MANUAL" in w["message"]
    assert h["vol_history"]["last_verify"]["mismatches"] == out["mismatches"]
    # the gate-facing health computation is unchanged by the warning
    from backend.eventcal import confidence, service
    with Session(eng) as s:
        assert confidence.c_health(service.feed_health(s)) == confidence.c_health(
            {k: v for k, v in h.items() if k not in ("data_quality_warnings", "vol_history")})
    eng.dispose()


def test_failed_verify_and_behind_frontier_are_warnings(venv, monkeypatch):
    main_mod = venv["main"]
    monkeypatch.setattr(VF, "verify", lambda *a, **k: 1 / 0)
    venv["now"] = ist(2025, 8, 3, 8, 15)
    out = main_mod.vol_history_verify_job()
    assert out["outcome"] == "failed"
    eng = venv["eng"]()
    with eng.begin() as c:                                   # inputs reach LAST; history stops before it
        c.execute(text("INSERT INTO fo_bhavcopy_row SELECT * FROM held_back"))
    h = _health(venv["path"])
    kinds = {w["warning"] for w in h["data_quality_warnings"]}
    assert kinds == {"VOL_HISTORY_VERIFY_FAILED", "VOL_HISTORY_BEHIND_INPUTS"}
    eng.dispose()


def test_startup_runs_an_overdue_verify_once_and_cron_dedups(venv, monkeypatch):
    main_mod = venv["main"]
    calls = []
    real = VF.verify
    monkeypatch.setattr(VF, "verify", lambda *a, **k: calls.append(1) or real(*a, **k))
    venv["now"] = ist(2025, 8, 3, 7, 0)
    out = main_mod.history_startup_catchup()
    assert out["vol_verify"]["outcome"] == "ok" and calls == [1]
    out = main_mod.history_startup_catchup()                 # a --reload restart: not due again
    assert out["vol_verify"]["outcome"] == "not_due" and calls == [1]
    venv["now"] = ist(2025, 8, 3, 8, 15)                     # the Sunday cron on the same wake
    out = main_mod.vol_history_verify_job(trigger="cron")
    assert out["outcome"] == "skipped" and calls == [1]
    venv["now"] = ist(2025, 8, 10, 8, 15)                    # next Sunday: runs
    assert main_mod.vol_history_verify_job(trigger="cron")["outcome"] == "ok" and calls == [1, 1]


def test_health_never_fails_on_a_db_without_history_tables(tmp_path):
    p = tmp_path / "bare.db"
    eng = create_engine(f"sqlite:///{p}")
    from backend.eventcal.models import ensure_tables
    ensure_tables(eng)
    eng.dispose()
    h = _health(p)
    assert h["data_quality_warnings"] == [] and h["vol_history"]["latest_row"] is None
