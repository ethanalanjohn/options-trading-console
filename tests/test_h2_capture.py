"""
H2 — capture changes so V1-grade history accumulates from today.

Pins:
  * the decision time ([schedule].v1_decision_time = the paper rule version's
    decision time, 15:00 for version 2) is always captured: by the paper eval
    job (decision capture → full pass → evaluation) when the decision capture
    is on — then NO snap_/mark_ job shares that second — and by a regular
    full tick (snap_HHMM) when it is off;
  * a 15-min mark grid 09:30–15:15 (mark_HHMM → _mark_tick), not doubled on
    times that are already full ticks (or the eval job's decision-time full
    pass), so every capture gap is <= 15 min;
  * every chain job keeps misfire_grace_time=None / coalesce / max_instances=1;
  * capture_horizon_days covers V1 (>= 21);
  * band selection (7–21 DTE) and the pass-time estimate behind mark_scope="auto";
  * one refresh pass at a time; a per-tick wall-time budget;
  * chain_snapshot.data_ts_ist / fetched_ts_ist and the idempotent
    ADD COLUMN migration on a DB created by the pre-H2 models;
  * bid / ask / bid_qty / ask_qty from the NSE parser reach chain_row;
  * the evening history job calls the H1 ingest with today's date and the
    VIX refresh (both mocked; no network), and never raises.
"""
from __future__ import annotations

import datetime as dt
import logging
import threading

import pytest
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from backend.db.models import Base, ChainRow, ChainSnapshot as SnapM, IndiaVixDaily, Position
from backend.settings import ScheduleSettings, get_settings

from tests.test_scheduler_catchup import (  # noqa: F401  (main_db is a fixture)
    LISTED, TODAY, MockFeed, _pin_clock, _use_feed, ist, main_db,
)


def _minutes(t: str) -> int:
    return int(t[:2]) * 60 + int(t[3:])


def _jobs(settings=None):
    import backend.main as main_mod
    logging.disable(logging.WARNING)
    try:
        sch = main_mod._build_scheduler(settings or get_settings())
        return {j.id: j for j in sch.get_jobs()}
    finally:
        logging.disable(logging.NOTSET)


def _with_schedule(**kw):
    base = get_settings()
    sched = base.schedule.model_copy(update=kw)
    return base.model_copy(update={"schedule": sched})


# ── 1. job registration ──────────────────────────────────────────────────────

class TestJobRegistration:
    def test_config_has_the_v1_decision_time(self):
        cfg = get_settings().schedule
        from backend.rules.paper import decision_hm
        assert cfg.v1_decision_time == "15:00" == "%02d:%02d" % decision_hm()   # rule version 2
        assert cfg.v1_decision_capture is True
        jobs = _jobs()
        # 15:00 is captured by the eval job (capture → full pass → evaluation) …
        assert jobs["v1paper_eval"].func.__name__ == "v1_paper_eval_job"
        # … and by NO competing capture job in the same second
        assert "snap_1500" not in jobs and "mark_1500" not in jobs
        # 10:00 stays a regular tick (it is in regular_times); the old ticks are all still there
        assert jobs["snap_1000"].func.__name__ == "_tick_snapshot"
        for t in ("09:20", "09:35", "10:05", "10:35", "15:05", "15:15", "15:25"):
            assert f"snap_{t.replace(':', '')}" in jobs

    def test_decision_time_is_a_full_tick_when_the_capture_is_off(self):
        s = _with_schedule(regular_times=["09:20", "10:05"], v1_decision_capture=False)
        jobs = _jobs(s)
        assert {"snap_0920", "snap_1500", "snap_1005"} <= set(jobs)
        assert "mark_1500" not in jobs

    def test_decision_time_is_not_a_cron_tick_when_the_capture_is_on(self):
        # even when the decision time is listed in regular_times
        s = _with_schedule(regular_times=["09:20", "10:05", "15:00"], v1_decision_capture=True)
        jobs = _jobs(s)
        assert {"snap_0920", "snap_1005"} <= set(jobs)
        assert "snap_1500" not in jobs and "mark_1500" not in jobs
        assert "v1paper_eval" in jobs

    @pytest.mark.parametrize("capture", [True, False])
    def test_the_decision_time_is_always_captured(self, capture):
        jobs = _jobs(_with_schedule(v1_decision_capture=capture))
        nxt = ist(2026, 11, 11, 14, 59)
        at_1500 = [jid for jid, j in jobs.items() if j.trigger.get_next_fire_time(None, nxt) == ist(2026, 11, 11, 15, 0)]
        capturing = {jid for jid in at_1500 if jid.startswith(("snap_", "mark_")) or jid == "v1paper_eval"}
        if capture:
            assert capturing == {"v1paper_eval"}             # the eval job runs the full pass itself
        else:
            assert capturing == {"snap_1500", "v1paper_eval"}

    def test_disagreeing_v1_decision_time_is_overridden_with_a_warning(self, caplog):
        import backend.main as main_mod
        with caplog.at_level(logging.WARNING):
            sch = main_mod._build_scheduler(_with_schedule(v1_decision_time="10:00"))
        jobs = {j.id: j for j in sch.get_jobs()}
        assert "disagrees with the paper rule version's decision time 15:00" in caplog.text
        assert "snap_1500" not in jobs and "mark_1500" not in jobs and "snap_1000" in jobs
        nxt = jobs["v1paper_eval"].trigger.get_next_fire_time(None, ist(2026, 11, 11, 12, 0))
        assert nxt == ist(2026, 11, 11, 15, 0)

    def test_capture_window_ends_before_the_next_capture_job(self):
        cfg = get_settings().schedule
        jobs = _jobs()
        dec = ist(2026, 11, 11, 15, 0)
        nxt = min(j.trigger.get_next_fire_time(None, dec) for jid, j in jobs.items()
                  if jid.startswith(("snap_", "mark_")))
        assert nxt == ist(2026, 11, 11, 15, 5)
        assert dec + dt.timedelta(seconds=float(cfg.v1_decision_capture_window_s)) < nxt

    def test_mark_grid_jobs(self):
        cfg = get_settings().schedule
        jobs = _jobs()
        grid = cfg.mark_times()
        assert grid[0] == "09:30" and grid[-1] == "15:15" and len(grid) == 24
        assert all(_minutes(b) - _minutes(a) == 15 for a, b in zip(grid, grid[1:]))
        mark_ids = sorted(j for j in jobs if j.startswith("mark_"))
        # 10:00 / 15:15 are regular ticks; 15:00 is the eval job's decision-time full pass
        assert mark_ids == sorted(f"mark_{t.replace(':', '')}" for t in grid
                                  if t not in ("10:00", "15:00", "15:15"))
        assert len(mark_ids) == 21
        for jid in mark_ids:
            j = jobs[jid]
            assert isinstance(j.trigger, CronTrigger)
            assert j.func.__name__ == "_mark_tick"
            assert j.misfire_grace_time is None and j.coalesce is True and j.max_instances == 1

    def test_mark_job_fires_on_weekdays_at_its_time(self):
        j = _jobs()["mark_1015"]
        nxt = j.trigger.get_next_fire_time(None, ist(2026, 11, 14, 0, 0))   # Saturday
        assert nxt == ist(2026, 11, 16, 10, 15)                             # Monday 10:15 IST

    def test_no_two_capture_jobs_share_a_time(self):
        jobs = _jobs()
        times = [jid.split("_", 1)[1] for jid in jobs if jid.startswith(("snap_", "mark_"))]
        assert len(times) == len(set(times))

    @pytest.mark.parametrize("capture", [True, False])
    def test_every_capture_gap_in_the_grid_window_is_at_most_15_min(self, capture):
        jobs = _jobs(_with_schedule(v1_decision_capture=capture))
        mins = sorted({_minutes(jid.split("_", 1)[1][:2] + ":" + jid.split("_", 1)[1][2:])
                       for jid in jobs if jid.startswith(("snap_", "mark_"))}
                      # the eval job's decision-time capture + full pass (capture on)
                      | ({_minutes(get_settings().schedule.v1_decision_time)} if capture else set()))
        window = [m for m in mins if _minutes("09:30") <= m <= _minutes("15:15")]
        assert window[0] == _minutes("09:30") and window[-1] == _minutes("15:15")
        assert max(b - a for a, b in zip(window, window[1:])) <= 15

    def test_horizon_covers_v1(self):
        assert get_settings().schedule.capture_horizon_days >= 21

    def test_catch_up_threshold_is_unchanged_by_the_grid(self):
        # regular gaps are still 30 min at most → 60 min; mark ticks are not counted
        assert get_settings().schedule.catch_up_after_seconds() == 3600

    def test_history_eod_job_registered(self):
        j = _jobs()["history_eod"]
        assert j.func.__name__ == "history_eod_job"
        assert j.misfire_grace_time is None and j.coalesce is True and j.max_instances == 1
        assert j.trigger.get_next_fire_time(None, ist(2026, 11, 11, 12, 0)) == ist(2026, 11, 11, 18, 45)
        assert j.trigger.get_next_fire_time(None, ist(2026, 11, 13, 19, 0)) == ist(2026, 11, 16, 18, 45)

    def test_history_eod_job_can_be_disabled(self):
        assert "history_eod" not in _jobs(_with_schedule(history_eod_enabled=False))

    def test_mark_times_helpers(self):
        s = ScheduleSettings(mark_start="09:30", mark_end="10:00", mark_interval_min=15,
                             regular_times=["09:45"], v1_decision_time="10:00", v1_decision_capture=False)
        assert s.mark_times() == ["09:30", "09:45", "10:00"]
        assert s.mark_only_times() == ["09:30"]
        assert s.full_tick_times() == ["09:45", "10:00"]
        on = s.model_copy(update={"v1_decision_capture": True})
        assert on.full_tick_times() == ["09:45"]                    # the eval job does the 10:00 full pass
        assert on.mark_only_times() == ["09:30"]
        assert ScheduleSettings().v1_decision_time == "15:00"
        assert ScheduleSettings(mark_interval_min=0).mark_times() == []


# ── 2. band selection and the pass-time estimate ─────────────────────────────

class TestBandSelection:
    def test_band_keeps_only_7_to_21_dte(self, main_db):
        main_mod, _ = main_db
        _use_feed(MockFeed())
        full = main_mod.tracked_expiries("NIFTY", TODAY, horizon_days=45)
        band = main_mod.band_entries(full, TODAY, 7, 21)
        assert [e for _, e in band] == [dt.date(2026, 11, 23), dt.date(2026, 12, 1)]   # DTE 12, 20

    def test_band_edges_inclusive_and_none_dropped(self):
        import backend.main as main_mod
        t = dt.date(2026, 11, 2)
        entries = [("weekly", None)] + [("horizon", t + dt.timedelta(days=d)) for d in (6, 7, 21, 22)]
        got = main_mod.band_entries(entries, t, 7, 21)
        assert [(e - t).days for _, e in got] == [7, 21]

    def test_estimate(self):
        import backend.main as main_mod
        assert main_mod.estimate_pass_seconds(7, 1.0, 0.5) == pytest.approx(9.5)
        assert main_mod.estimate_pass_seconds(1, 1.0, 2.0) == pytest.approx(2.0)
        assert main_mod.estimate_pass_seconds(0, 1.0, 2.0) == 0.0

    def test_auto_uses_full_when_it_fits(self, main_db):
        main_mod, _ = main_db
        _use_feed(MockFeed())
        plan = main_mod.plan_mark_tick("NIFTY", TODAY, get_settings())
        assert plan["scope"] == "full"
        assert plan["n_full"] == 7 and len(plan["entries"]) == 7
        assert plan["per_fetch_measured"] is False
        # 7 × 2.0 s assumed + 6 × 1.0 s spacing
        assert plan["estimate_full_s"] == pytest.approx(20.0)

    def test_auto_falls_back_to_band_over_budget(self, main_db):
        main_mod, _ = main_db
        _use_feed(MockFeed())
        plan = main_mod.plan_mark_tick("NIFTY", TODAY, _with_schedule(mark_tick_budget_s=10))
        assert plan["scope"] == "band"
        assert [e for _, e in plan["entries"]] == [dt.date(2026, 11, 23), dt.date(2026, 12, 1)]

    def test_explicit_scopes_win(self, main_db):
        main_mod, _ = main_db
        _use_feed(MockFeed())
        assert main_mod.plan_mark_tick("NIFTY", TODAY, _with_schedule(
            mark_scope="full", mark_tick_budget_s=1))["scope"] == "full"
        assert main_mod.plan_mark_tick("NIFTY", TODAY, _with_schedule(
            mark_scope="band"))["scope"] == "band"

    def test_measured_latency_drives_the_estimate(self, main_db):
        main_mod, Session = main_db
        _use_feed(MockFeed())
        with Session() as s:
            for i, ms in enumerate((400, 500, 90000)):          # median 500 ms
                s.add(SnapM(ts_utc=f"t{i}", ts_ist=f"t{i}", symbol="NIFTY", expiry="2026-11-17",
                            status="ok", latency_ms=ms))
            s.commit()
        plan = main_mod.plan_mark_tick("NIFTY", TODAY, get_settings())
        assert plan["per_fetch_measured"] is True
        assert plan["per_fetch_s"] == pytest.approx(0.5)
        assert plan["estimate_full_s"] == pytest.approx(7 * 0.5 + 6 * 1.0)


# ── 3. the mark tick end to end ──────────────────────────────────────────────

class TestMarkTick:
    def test_full_scope_fetches_every_tracked_expiry(self, main_db, monkeypatch):
        main_mod, _ = main_db
        feed = _use_feed(MockFeed(data_ts="2026-11-11T10:14:00+05:30"))
        _pin_clock(monkeypatch, main_mod, ist(2026, 11, 11, 10, 15))
        res = main_mod._mark_tick("NIFTY")
        assert feed.chain_calls == [e for _, e in main_mod.tracked_expiries("NIFTY", TODAY)]
        assert all(r["status"] == "ok" for r in res)

    def test_band_scope_still_marks_open_positions(self, main_db, monkeypatch):
        main_mod, Session = main_db
        feed = _use_feed(MockFeed(data_ts="2026-11-11T10:14:00+05:30"))
        _pin_clock(monkeypatch, main_mod, ist(2026, 11, 11, 10, 15))
        monkeypatch.setattr(main_mod, "get_settings", lambda: _with_schedule(mark_scope="band"))
        with Session() as s:
            s.add(Position(strategy="iron_condor", symbol="NIFTY", expiry="2026-11-17", status="paper",
                           entry_date="2026-11-03", legs_json="[]", n_lots=1))
            s.commit()
        main_mod._mark_tick("NIFTY")
        assert feed.chain_calls == [dt.date(2026, 11, 23), dt.date(2026, 12, 1), dt.date(2026, 11, 17)]

    def test_non_trading_day_makes_no_request(self, main_db, monkeypatch):
        main_mod, _ = main_db
        feed = _use_feed(MockFeed())
        _pin_clock(monkeypatch, main_mod, ist(2026, 11, 14, 10, 15))      # Saturday
        assert main_mod._mark_tick("NIFTY") == []
        assert feed.chain_calls == []

    def test_never_raises(self, main_db, monkeypatch):
        main_mod, _ = main_db
        _use_feed(MockFeed())
        _pin_clock(monkeypatch, main_mod, ist(2026, 11, 11, 10, 15))
        monkeypatch.setattr(main_mod, "plan_mark_tick", lambda *a: 1 / 0)
        assert main_mod._mark_tick("NIFTY") == []

    def test_budget_stops_the_pass(self, main_db, monkeypatch):
        main_mod, _ = main_db
        feed = _use_feed(MockFeed())
        _pin_clock(monkeypatch, main_mod, ist(2026, 11, 11, 14, 0))
        clock = iter(range(0, 10_000, 100))                     # +100 s per reading
        monkeypatch.setattr(main_mod, "_monotonic", lambda: next(clock))
        res = main_mod.refresh_all_chains(budget_s=250)
        statuses = [r["status"] for r in res]
        assert "skipped:tick_budget" in statuses
        assert len(feed.chain_calls) == statuses.index("skipped:tick_budget")
        assert len(feed.chain_calls) < 7

    def test_one_pass_at_a_time(self, main_db, monkeypatch):
        main_mod, _ = main_db
        feed = _use_feed(MockFeed())
        _pin_clock(monkeypatch, main_mod, ist(2026, 11, 11, 14, 0))
        monkeypatch.setattr(main_mod, "_PASS_LOCK_TIMEOUT_S", 0.05)
        assert main_mod._PASS_LOCK.acquire(timeout=1)
        try:
            assert main_mod.refresh_all_chains() == []
            assert feed.chain_calls == []
        finally:
            main_mod._PASS_LOCK.release()
        assert main_mod.refresh_all_chains()                     # free again

    def test_waiting_pass_runs_after_the_current_one(self, main_db, monkeypatch):
        main_mod, _ = main_db
        feed = _use_feed(MockFeed())
        _pin_clock(monkeypatch, main_mod, ist(2026, 11, 11, 14, 0))
        main_mod._PASS_LOCK.acquire()
        out = {}
        t = threading.Thread(target=lambda: out.setdefault("r", main_mod.refresh_all_chains()))
        t.start()
        t.join(0.2)
        assert t.is_alive() and feed.chain_calls == []
        main_mod._PASS_LOCK.release()
        t.join(5)
        assert not t.is_alive() and len(feed.chain_calls) == 7


# ── 4. persisted quote fields and timestamps ─────────────────────────────────

class TestPersistedFields:
    def test_snapshot_keeps_exchange_and_fetch_times_and_quotes(self, main_db, monkeypatch):
        main_mod, Session = main_db
        _use_feed(MockFeed(data_ts="2026-11-11T13:59:00+05:30"))
        _pin_clock(monkeypatch, main_mod, ist(2026, 11, 11, 14, 0))
        assert main_mod.write_snapshot("NIFTY", expiry=dt.date(2026, 11, 17)) == "ok"
        with Session() as s:
            snap = s.query(SnapM).one()
            assert snap.data_ts_ist == "2026-11-11T13:59:00+05:30"
            assert snap.fetched_ts_ist == "2026-11-11T14:00:00+05:30"
            assert snap.ts_ist == snap.data_ts_ist
            row = s.query(ChainRow).filter_by(snapshot_id=snap.id, strike=24900.0, opt_type="CE").one()
            assert (row.bid, row.ask, row.bid_qty, row.ask_qty) == (100.0, 101.0, 65, 65)

    def test_nse_parser_carries_quotes_and_exchange_stamp(self, monkeypatch):
        from backend.feed.nse_scrape import NSEScrape
        rows = []
        for i in range(12):
            k = 25000 + 50 * i
            rows.append({"strikePrice": k,
                         "CE": {"lastPrice": 100 + i, "buyPrice1": 99.5 + i, "sellPrice1": 100.5 + i,
                                "buyQuantity1": 650, "sellQuantity1": 1300, "openInterest": 10,
                                "changeinOpenInterest": 2, "totalTradedVolume": 5,
                                "impliedVolatility": 12.5},
                         "PE": {"lastPrice": 80 + i, "buyPrice1": 0, "sellPrice1": 81 + i,   # one-sided
                                "buyQuantity1": 0, "sellQuantity1": 975, "openInterest": 7,
                                "changeinOpenInterest": 1, "totalTradedVolume": 3}})
        chain_json = {"records": {"underlyingValue": 25300.5, "timestamp": "11-Nov-2026 10:00:12",
                                  "data": rows}}
        idx_json = {"data": [{"index": "NIFTY 50", "last": 25300.0}, {"index": "INDIA VIX", "last": 13.2}]}
        f = NSEScrape()
        monkeypatch.setattr(f, "_fetch_json",
                            lambda url, retries=3: idx_json if "allIndices" in url else chain_json)
        snap = f.chain("NIFTY", dt.date(2026, 11, 23))
        assert snap.status == "ok"
        assert snap.data_ts_ist == "2026-11-11T10:00:12+05:30"
        ce = next(l for l in snap.legs if l.strike == 25000 and l.opt_type == "CE")
        assert (ce.bid, ce.ask, ce.bid_qty, ce.ask_qty) == (99.5, 100.5, 650, 1300)
        pe = next(l for l in snap.legs if l.strike == 25000 and l.opt_type == "PE")
        # A one-sided quote is not a usable quote: both sides and sizes are dropped
        # (V1's quote gate needs bid>0 and ask>=bid anyway); LTP is kept.
        assert (pe.bid, pe.ask, pe.bid_qty, pe.ask_qty, pe.ltp) == (None, None, None, None, 80.0)


# ── 5. column migration on a pre-H2 DB ───────────────────────────────────────

# chain_snapshot exactly as the pre-H2 models (commit 31604f7) created it.
OLD_CHAIN_SNAPSHOT_DDL = """
CREATE TABLE chain_snapshot (
	id INTEGER NOT NULL,
	ts_utc VARCHAR(30) NOT NULL,
	ts_ist VARCHAR(30) NOT NULL,
	symbol VARCHAR(20) NOT NULL,
	expiry VARCHAR(20) NOT NULL,
	spot FLOAT,
	forward FLOAT,
	india_vix FLOAT,
	r FLOAT,
	dte_cal FLOAT,
	dte_eff FLOAT,
	weekend_weight FLOAT,
	source VARCHAR(30),
	status VARCHAR(20),
	latency_ms INTEGER,
	PRIMARY KEY (id),
	CONSTRAINT uq_snapshot UNIQUE (symbol, expiry, ts_utc)
)"""


@pytest.fixture
def old_db(tmp_path):
    path = tmp_path / "old.db"
    eng = create_engine(f"sqlite:///{path}")
    with eng.begin() as c:
        c.execute(text(OLD_CHAIN_SNAPSHOT_DDL))
        c.execute(text("CREATE INDEX ix_snapshot_symbol_expiry_ts ON chain_snapshot (symbol, expiry, ts_utc)"))
    Base.metadata.create_all(eng)            # what the old app's startup did: other tables only
    with eng.begin() as c:
        c.execute(text("INSERT INTO chain_snapshot (id, ts_utc, ts_ist, symbol, expiry, spot, status, latency_ms) "
                       "VALUES (1, '2026-11-09T10:05:00Z', '2026-11-09T15:35:00+05:30', 'NIFTY', "
                       "'2026-11-17', 25500.0, 'ok', 420)"))
        c.execute(text("INSERT INTO chain_row (snapshot_id, strike, opt_type, bid, ask, bid_qty, ask_qty) "
                       "VALUES (1, 25500, 'CE', 100, 101, 65, 130)"))
    return eng, path


class TestColumnMigration:
    def test_old_db_lacks_the_columns_and_the_orm_fails(self, old_db):
        eng, _ = old_db
        cols = {c["name"] for c in inspect(eng).get_columns("chain_snapshot")}
        assert "data_ts_ist" not in cols and "fetched_ts_ist" not in cols
        with pytest.raises(OperationalError):
            with sessionmaker(bind=eng)() as s:
                s.query(SnapM).all()

    def test_adds_missing_columns_keeps_data_and_is_idempotent(self, old_db):
        from backend.db.migrate import ensure_additive_columns
        eng, _ = old_db
        assert ensure_additive_columns(eng) == ["chain_snapshot.data_ts_ist", "chain_snapshot.fetched_ts_ist"]
        assert ensure_additive_columns(eng) == []
        with sessionmaker(bind=eng)() as s:
            old = s.get(SnapM, 1)
            assert (old.spot, old.latency_ms, old.data_ts_ist, old.fetched_ts_ist) == (25500.0, 420, None, None)
            assert s.query(ChainRow).one().ask_qty == 130
            s.add(SnapM(ts_utc="b", ts_ist="2026-11-11T10:00:12+05:30", symbol="NIFTY", expiry="2026-11-23",
                        status="ok", data_ts_ist="2026-11-11T10:00:12+05:30",
                        fetched_ts_ist="2026-11-11T10:00:15+05:30"))
            s.commit()
            assert s.query(SnapM).filter_by(expiry="2026-11-23").one().fetched_ts_ist.endswith("10:00:15+05:30")
        # the unique constraint and index of the old table survive
        names = {i["name"] for i in inspect(eng).get_indexes("chain_snapshot")}
        assert "ix_snapshot_symbol_expiry_ts" in names

    def test_scheduler_persists_into_a_migrated_old_db(self, old_db, monkeypatch):
        from contextlib import contextmanager
        import backend.main as main_mod
        from backend.db.migrate import ensure_additive_columns
        eng, _ = old_db
        ensure_additive_columns(eng)
        Session = sessionmaker(bind=eng)

        @contextmanager
        def patched():
            s = Session()
            try:
                yield s
                s.commit()
            finally:
                s.close()
        monkeypatch.setattr(main_mod, "get_session", patched)
        monkeypatch.setattr(main_mod, "_sleep", lambda s: None)
        main_mod._last_fetch.clear()
        main_mod._expiry_cache.clear()
        _use_feed(MockFeed(data_ts="2026-11-11T13:59:00+05:30"))
        _pin_clock(monkeypatch, main_mod, ist(2026, 11, 11, 14, 0))
        assert main_mod.write_snapshot("NIFTY", expiry=dt.date(2026, 11, 17)) == "ok"
        with Session() as s:
            new = s.query(SnapM).filter(SnapM.id != 1).one()
            assert new.data_ts_ist == "2026-11-11T13:59:00+05:30"

    def test_missing_table_is_left_alone(self, tmp_path):
        from backend.db.migrate import ensure_additive_columns
        eng = create_engine(f"sqlite:///{tmp_path / 'empty.db'}")
        assert ensure_additive_columns(eng) == []
        assert inspect(eng).get_table_names() == []

    def test_create_all_tables_runs_the_migration(self, old_db, monkeypatch):
        import backend.db.session as session_mod
        eng, path = old_db
        monkeypatch.setattr(session_mod, "_engine", eng)
        monkeypatch.setattr(session_mod, "_DB_PATH", path)
        assert session_mod.create_all_tables() == ["chain_snapshot.data_ts_ist", "chain_snapshot.fetched_ts_ist"]
        assert session_mod.create_all_tables() == []

    def test_spec_matches_the_models(self):
        from backend.db.migrate import ADDITIVE_COLUMNS
        from sqlalchemy.dialects import sqlite
        for table, column, sqltype in ADDITIVE_COLUMNS:
            col = Base.metadata.tables[table].c[column]
            assert col.nullable and col.server_default is None and col.default is None
            assert col.type.compile(dialect=sqlite.dialect()) == sqltype

    def test_unsafe_spec_refused(self, old_db):
        from backend.db.migrate import ensure_additive_columns
        eng, _ = old_db
        with pytest.raises(ValueError):
            ensure_additive_columns(eng, (("chain_snapshot", "x; DROP TABLE chain_row", "TEXT"),))


# ── 6. evening history job ───────────────────────────────────────────────────

@pytest.fixture
def history_job(tmp_path, monkeypatch):
    """history_eod_job with the ingest, the VIX download and the engine mocked."""
    import backend.main as main_mod
    import backend.history.fetch as fetch_mod
    import backend.history.store as store_mod
    import backend.history.vix as vix_mod
    from backend.history.fetch import IngestSummary

    eng = create_engine(f"sqlite:///{tmp_path / 'hist.db'}")
    calls = {"ingest": [], "vix": []}

    def fake_ingest(engine, start, end, **kw):
        calls["ingest"].append({"engine": engine, "start": start, "end": end, **kw})
        s = IngestSummary(start.isoformat(), end.isoformat(), False)
        s.ok, s.rows_kept, s.requests, s.last_ok = 1, 2218, 1, end.isoformat()
        return s

    def fake_vix(start, end, **kw):
        calls["vix"].append((start, end))
        return [{"date": end.isoformat(), "open": 13.0, "high": 13.9, "low": 12.8,
                 "close": 13.4, "prev_close": None}], 0

    class NoNetFetcher:
        def __init__(self, *a, **k):
            pass

    monkeypatch.setattr(fetch_mod, "ingest_range", fake_ingest)
    monkeypatch.setattr(fetch_mod, "HttpFetcher", NoNetFetcher)
    monkeypatch.setattr(vix_mod, "fetch_vix_yfinance", fake_vix)
    monkeypatch.setattr(store_mod, "make_engine", lambda p, **k: eng)
    return main_mod, calls, eng


class TestHistoryEodJob:
    def test_calls_ingest_with_todays_date_and_refreshes_vix(self, history_job, monkeypatch):
        main_mod, calls, eng = history_job
        _pin_clock(monkeypatch, main_mod, ist(2026, 11, 11, 18, 45))
        out = main_mod.history_eod_job()
        (c,) = calls["ingest"]
        assert c["end"] == dt.date(2026, 11, 11) and c["today"] == dt.date(2026, 11, 11)
        assert c["start"] == dt.date(2026, 11, 4)                          # 7-day resumable backfill
        assert c["engine"] is eng and c["symbol"] == "NIFTY"
        assert str(c["archive_dir"]).endswith("data/bhavcopy_raw")
        assert calls["vix"] == [(dt.date(2026, 11, 1), dt.date(2026, 11, 11))]
        assert out["date"] == "2026-11-11"
        assert out["bhavcopy"]["ok"] == 1 and out["bhavcopy"]["rows_kept"] == 2218
        assert out["vix"] == {"stored": 1, "dropped": 0, "last": "2026-11-11"}
        with sessionmaker(bind=eng)() as s:
            assert s.query(IndiaVixDaily).one().close == 13.4

    def test_run_delayed_past_midnight_is_for_the_scheduled_evening(self, history_job, monkeypatch):
        main_mod, calls, _ = history_job
        _pin_clock(monkeypatch, main_mod, ist(2026, 11, 12, 0, 30))
        main_mod.history_eod_job()
        assert calls["ingest"][0]["end"] == dt.date(2026, 11, 11)

    def test_ingest_failure_is_logged_and_vix_still_runs(self, history_job, monkeypatch, caplog):
        import backend.history.fetch as fetch_mod
        main_mod, calls, _ = history_job
        _pin_clock(monkeypatch, main_mod, ist(2026, 11, 11, 19, 0))
        monkeypatch.setattr(fetch_mod, "ingest_range", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("nse down")))
        with caplog.at_level(logging.ERROR, logger="backend.main"):
            out = main_mod.history_eod_job()
        assert out["bhavcopy"] == {"error": "RuntimeError: nse down"}
        assert out["vix"]["stored"] == 1
        assert any("bhavcopy ingest failed" in r.getMessage() for r in caplog.records)

    def test_vix_failure_never_raises(self, history_job, monkeypatch):
        import backend.history.vix as vix_mod
        main_mod, _, _ = history_job
        _pin_clock(monkeypatch, main_mod, ist(2026, 11, 11, 19, 0))
        monkeypatch.setattr(vix_mod, "fetch_vix_yfinance", lambda *a, **k: 1 / 0)
        out = main_mod.history_eod_job()
        assert out["vix"]["error"].startswith("ZeroDivisionError")
        assert out["bhavcopy"]["ok"] == 1
