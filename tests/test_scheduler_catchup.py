"""
S1 — scheduler catch-up after machine sleep, and multi-expiry capture.

Pins:
  * every chain/snapshot job runs a missed tick on wake exactly once
    (misfire_grace_time=None, coalesce=True, max_instances=1);
  * the catch_up interval job fetches only when the session is open AND the
    newest ok snapshot is stale in market time, and goes through the
    per-contract throttle;
  * _startup_refresh honours the same staleness rule;
  * refresh_all_chains fetches the weekly/monthly targets first and then
    every exchange-listed expiry inside [schedule].capture_horizon_days
    (including a monthly that moved off a holiday), paced per request;
  * /api/chain/expiries lists every captured expiry.
"""
from __future__ import annotations

import datetime as dt
import logging
from contextlib import contextmanager

import pytest
import pytz
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.db.models import Base, ChainSnapshot as SnapM, Position
from backend.feed.base import ChainSnapshot as SnapData, OptionLeg
from backend.settings import ScheduleSettings, get_settings

IST = pytz.timezone("Asia/Kolkata")

# A plausible exchange list as of 2026-11-11: 2026-11-23 is the November
# monthly moved off the 24 Nov holiday; 2026-12-29 is the December monthly.
LISTED = [
    dt.date(2026, 11, 17), dt.date(2026, 11, 23), dt.date(2026, 12, 1),
    dt.date(2026, 12, 8), dt.date(2026, 12, 15), dt.date(2026, 12, 22),
    dt.date(2026, 12, 29), dt.date(2027, 1, 25), dt.date(2027, 2, 23),
    dt.date(2027, 3, 30),
]
TODAY = dt.date(2026, 11, 11)                     # Wednesday, trading day


def ist(y, mo, d, h=0, mi=0):
    return IST.localize(dt.datetime(y, mo, d, h, mi))


def _chain(expiry, data_ts, status="ok", n=6):
    legs = []
    for i in range(n):
        k = 24900.0 + 50 * i
        legs.append(OptionLeg(k, "CE", 100.0 + i, 101.0 + i, 100.5 + i, 65, 65, 5000, 4000, 900, 14.0))
        legs.append(OptionLeg(k, "PE", 90.0 + i, 91.0 + i, 90.5 + i, 65, 65, 5000, 4000, 900, 15.0))
    return SnapData(
        symbol="NIFTY", expiry=expiry, ts_utc="x", ts_ist="x",
        spot=25044.65, india_vix=17.36, source="mock", status=status, latency_ms=5,
        legs=legs if status == "ok" else [], data_ts_ist=data_ts,
        error=None if status == "ok" else "boom",
    )


class MockFeed:
    """Counts chain() calls; answers with a chain stamped at `data_ts`."""
    name = "mock"

    def __init__(self, listed=LISTED, data_ts="2026-11-11T13:59:00+05:30", status="ok"):
        self.listed = list(listed)
        self.data_ts = data_ts
        self.status = status
        self.chain_calls: list[dt.date] = []

    def expiries(self, symbol):
        return list(self.listed)

    def chain(self, symbol, expiry):
        self.chain_calls.append(expiry)
        return _chain(expiry, self.data_ts, status=self.status)


@pytest.fixture
def main_db(tmp_path, monkeypatch):
    """backend.main wired to an isolated SQLite file, no pacing, clean caches."""
    import backend.main as main_mod

    engine = create_engine(f"sqlite:///{tmp_path / 'catchup.db'}",
                           connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    @contextmanager
    def patched():
        s = Session()
        try:
            yield s
            s.commit()
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()

    monkeypatch.setattr(main_mod, "get_session", patched)
    monkeypatch.setattr(main_mod, "_sleep", lambda s: None)
    main_mod._last_fetch.clear()
    main_mod._expiry_cache.clear()
    return main_mod, Session


def _pin_clock(monkeypatch, main_mod, now):
    monkeypatch.setattr(main_mod, "_now_ist", lambda: now)


def _use_feed(feed):
    from backend.feed import set_active_feed
    set_active_feed(feed)
    return feed


def _add_ok_snapshot(Session, ts_ist, expiry="2026-11-17"):
    with Session() as s:
        s.add(SnapM(ts_utc=ts_ist, ts_ist=ts_ist, symbol="NIFTY", expiry=expiry,
                    spot=25000.0, dte_cal=6, dte_eff=4 / 252, source="t", status="ok"))
        s.commit()


# ── 1. job options ────────────────────────────────────────────────────────────

class TestJobOptions:
    @pytest.fixture
    def jobs(self):
        import backend.main as main_mod
        logging.disable(logging.INFO)
        try:
            sch = main_mod._build_scheduler(get_settings())
            return {j.id: j for j in sch.get_jobs()}
        finally:
            logging.disable(logging.NOTSET)

    def test_every_chain_job_runs_missed_ticks_once_on_wake(self, jobs):
        chain_jobs = [j for jid, j in jobs.items()
                      if jid.startswith(("snap_", "expiry_extra_")) or jid in ("eod", "catch_up")]
        assert chain_jobs
        for j in chain_jobs:
            # misfire_grace_time=None: run however late; coalesce=True: a long
            # sleep yields one catch-up run, not one per missed tick.
            assert j.misfire_grace_time is None, j.id
            assert j.coalesce is True, j.id
            assert j.max_instances == 1, j.id

    def test_one_sequential_job_per_regular_tick(self, jobs):
        cfg = get_settings().schedule
        snap_ids = sorted(jid for jid in jobs if jid.startswith("snap_"))
        assert snap_ids == sorted(f"snap_{t.replace(':', '')}" for t in cfg.regular_times)
        assert not any(jid.startswith(("snap_monthly_", "snap_positions_")) for jid in jobs)
        for jid in snap_ids:
            assert isinstance(jobs[jid].trigger, CronTrigger)
            assert jobs[jid].func.__name__ == "_tick_snapshot"

    def test_catch_up_job_is_an_interval_from_config(self, jobs):
        cfg = get_settings().schedule
        job = jobs["catch_up"]
        assert isinstance(job.trigger, IntervalTrigger)
        assert job.trigger.interval == dt.timedelta(seconds=cfg.catch_up_interval_s)
        assert job.func.__name__ == "catch_up_job"

    def test_weekly_refit_keeps_default_misfire(self, jobs):
        # Not a chain job: a missed Sunday refit need not run on wake.
        assert not hasattr(jobs["weekly_refit"], "misfire_grace_time") \
            or jobs["weekly_refit"].misfire_grace_time is not None


# ── 2. the staleness threshold is derived from regular_times ─────────────────

class TestCatchUpThreshold:
    def test_default_is_twice_the_longest_regular_gap(self):
        cfg = get_settings().schedule
        mins = sorted({int(t[:2]) * 60 + int(t[3:]) for t in cfg.regular_times})
        longest = max(b - a for a, b in zip(mins, mins[1:]))
        assert cfg.catch_up_after_s is None
        assert cfg.catch_up_after_seconds() == 2 * longest * 60

    def test_explicit_setting_wins(self):
        cfg = ScheduleSettings(regular_times=["09:20", "09:35"], catch_up_after_s=1234)
        assert cfg.catch_up_after_seconds() == 1234

    def test_a_normal_tick_gap_never_trips_it(self):
        cfg = get_settings().schedule
        mins = sorted({int(t[:2]) * 60 + int(t[3:]) for t in cfg.regular_times})
        for a, b in zip(mins, mins[1:]):
            assert (b - a) * 60 < cfg.catch_up_after_seconds()

    def test_fallback_without_two_ticks(self):
        cfg = ScheduleSettings(regular_times=["09:20"], catch_up_interval_s=45)
        assert cfg.catch_up_after_seconds() == 90

    def test_config_has_the_new_knobs(self):
        cfg = get_settings().schedule
        assert cfg.catch_up_interval_s > 0
        assert cfg.capture_horizon_days > 0
        assert cfg.fetch_spacing_s >= 0


# ── 3. catch-up triggers only when session open AND stale ────────────────────

class TestCatchUpJob:
    def test_closed_session_never_fetches_even_when_stale(self, main_db, monkeypatch):
        main_mod, Session = main_db
        feed = _use_feed(MockFeed())
        _add_ok_snapshot(Session, "2026-11-09T15:30:00+05:30")      # Monday's close
        for now in (ist(2026, 11, 11, 8, 50),     # before the open
                    ist(2026, 11, 11, 16, 0),     # after the close
                    ist(2026, 11, 14, 11, 0),     # Saturday
                    ist(2026, 11, 10, 11, 0)):    # holiday (Diwali Balipratipada)
            _pin_clock(monkeypatch, main_mod, now)
            assert main_mod.catch_up_job("NIFTY") == "skipped:market_closed"
        assert feed.chain_calls == []

    def test_open_session_with_fresh_data_does_not_fetch(self, main_db, monkeypatch):
        main_mod, Session = main_db
        feed = _use_feed(MockFeed())
        now = ist(2026, 11, 11, 14, 0)
        limit = get_settings().schedule.catch_up_after_seconds()
        fresh_ts = (now - dt.timedelta(seconds=limit - 60)).isoformat(timespec="seconds")
        _add_ok_snapshot(Session, fresh_ts)
        _pin_clock(monkeypatch, main_mod, now)
        assert main_mod.catch_up_job("NIFTY") == "fresh"
        assert feed.chain_calls == []

    def test_open_session_with_stale_data_refreshes_every_tracked_expiry(self, main_db, monkeypatch, caplog):
        main_mod, Session = main_db
        feed = _use_feed(MockFeed())
        _add_ok_snapshot(Session, "2026-11-09T15:30:00+05:30")      # slept through the morning
        _pin_clock(monkeypatch, main_mod, ist(2026, 11, 11, 14, 0))
        with caplog.at_level(logging.WARNING, logger="backend.main"):
            assert main_mod.catch_up_job("NIFTY") == "triggered"
        assert [r for r in caplog.records if "catch_up:" in r.getMessage()], "one log line when it triggers"
        expected = [e for _, e in main_mod.tracked_expiries("NIFTY", TODAY)]
        assert feed.chain_calls == expected
        assert feed.chain_calls[:2] == [dt.date(2026, 11, 17), dt.date(2026, 12, 29)]
        with Session() as s:
            stored = {r.expiry for r in s.query(SnapM).filter(SnapM.status == "ok", SnapM.ts_ist >= "2026-11-11")}
        assert stored == {e.isoformat() for e in expected}

    def test_no_snapshot_at_all_counts_as_stale(self, main_db, monkeypatch):
        main_mod, Session = main_db
        feed = _use_feed(MockFeed())
        _pin_clock(monkeypatch, main_mod, ist(2026, 11, 11, 10, 0))
        assert main_mod.catch_up_job("NIFTY") == "triggered"
        assert feed.chain_calls

    def test_second_trigger_within_throttle_hits_feed_once(self, main_db, monkeypatch):
        """A feed that keeps failing must not be hammered every interval."""
        main_mod, Session = main_db
        feed = _use_feed(MockFeed(status="failed"))
        _pin_clock(monkeypatch, main_mod, ist(2026, 11, 11, 10, 0))
        assert main_mod.catch_up_job("NIFTY") == "triggered"
        n = len(feed.chain_calls)
        assert n == len(main_mod.tracked_expiries("NIFTY", TODAY))
        assert main_mod.catch_up_job("NIFTY") == "triggered"     # still stale ...
        assert len(feed.chain_calls) == n                        # ... but throttled per contract

    def test_job_never_raises(self, main_db, monkeypatch):
        main_mod, _ = main_db
        _pin_clock(monkeypatch, main_mod, ist(2026, 11, 11, 10, 0))
        monkeypatch.setattr(main_mod, "_chain_is_stale", lambda *a, **k: 1 / 0)
        assert main_mod.catch_up_job("NIFTY") == "failed"


class TestStartupRefresh:
    def _run(self, main_mod, monkeypatch, now):
        calls = []
        monkeypatch.setattr(main_mod, "refresh_daily_ohlc", lambda *a, **k: {})
        monkeypatch.setattr(main_mod, "refresh_all_chains",
                            lambda *a, **k: calls.append(k) or [])
        _pin_clock(monkeypatch, main_mod, now)
        main_mod._startup_refresh()
        return calls

    def test_restart_after_captured_close_makes_no_request(self, main_db, monkeypatch):
        main_mod, Session = main_db
        _add_ok_snapshot(Session, "2026-11-11T15:30:00+05:30")
        assert self._run(main_mod, monkeypatch, ist(2026, 11, 11, 22, 0)) == []
        # next morning before the open: still nothing newer could exist
        assert self._run(main_mod, monkeypatch, ist(2026, 11, 12, 8, 30)) == []

    def test_weekend_restart_with_fridays_close_makes_no_request(self, main_db, monkeypatch):
        main_mod, Session = main_db
        _add_ok_snapshot(Session, "2026-11-13T15:30:00+05:30")
        assert self._run(main_mod, monkeypatch, ist(2026, 11, 15, 9, 0)) == []
        # ... but a Wednesday close is two sessions behind by Sunday
        _add_ok_snapshot(Session, "2026-11-11T15:30:00+05:30")
        with Session() as s:
            s.query(SnapM).filter(SnapM.ts_ist >= "2026-11-13").delete()
            s.commit()
        assert self._run(main_mod, monkeypatch, ist(2026, 11, 15, 9, 0)) == [{"force": True}]

    def test_restart_after_missed_close_fetches_with_force(self, main_db, monkeypatch):
        main_mod, Session = main_db
        _add_ok_snapshot(Session, "2026-11-11T13:35:00+05:30")
        calls = self._run(main_mod, monkeypatch, ist(2026, 11, 11, 22, 0))
        assert calls == [{"force": True}]

    def test_restart_mid_session_after_sleep_fetches(self, main_db, monkeypatch):
        main_mod, Session = main_db
        _add_ok_snapshot(Session, "2026-11-09T15:30:00+05:30")
        assert self._run(main_mod, monkeypatch, ist(2026, 11, 11, 14, 0)) == [{"force": True}]

    def test_empty_db_fetches(self, main_db, monkeypatch):
        main_mod, _ = main_db
        assert self._run(main_mod, monkeypatch, ist(2026, 11, 11, 22, 0)) == [{"force": True}]


# ── 4. horizon expiry selection ──────────────────────────────────────────────

class TestHorizonSelection:
    def test_targets_first_then_every_listed_expiry_in_horizon(self, main_db):
        main_mod, _ = main_db
        _use_feed(MockFeed())
        got = main_mod.tracked_expiries("NIFTY", TODAY, horizon_days=45)
        assert got == [
            ("weekly",  dt.date(2026, 11, 17)),
            ("monthly", dt.date(2026, 12, 29)),      # 48 days out: beyond the horizon, kept as target
            ("horizon", dt.date(2026, 11, 23)),      # Nov monthly moved off the 24 Nov holiday
            ("horizon", dt.date(2026, 12, 1)),
            ("horizon", dt.date(2026, 12, 8)),
            ("horizon", dt.date(2026, 12, 15)),
            ("horizon", dt.date(2026, 12, 22)),
        ]
        dates = [e for _, e in got]
        assert len(dates) == len(set(dates)), "no contract listed twice"

    def test_horizon_from_config_when_not_given(self, main_db):
        main_mod, _ = main_db
        _use_feed(MockFeed())
        cfg = get_settings().schedule.capture_horizon_days
        assert main_mod.tracked_expiries("NIFTY", TODAY) == main_mod.tracked_expiries("NIFTY", TODAY, horizon_days=cfg)

    def test_short_horizon_keeps_only_the_targets(self, main_db):
        main_mod, _ = main_db
        _use_feed(MockFeed())
        assert main_mod.tracked_expiries("NIFTY", TODAY, horizon_days=10) == [
            ("weekly", dt.date(2026, 11, 17)), ("monthly", dt.date(2026, 12, 29)),
        ]

    def test_todays_expiry_and_past_dates_are_excluded(self, main_db):
        main_mod, _ = main_db
        _use_feed(MockFeed(listed=[dt.date(2026, 11, 9), dt.date(2026, 11, 11)] + LISTED))
        assert dt.date(2026, 11, 11) not in main_mod.horizon_expiries("NIFTY", TODAY, 45)
        assert dt.date(2026, 11, 9) not in main_mod.horizon_expiries("NIFTY", TODAY, 45)
        assert main_mod.horizon_expiries("NIFTY", TODAY, 45)[0] == dt.date(2026, 11, 17)

    def test_horizon_boundary_is_inclusive(self, main_db):
        main_mod, _ = main_db
        _use_feed(MockFeed())
        assert dt.date(2026, 12, 29) in main_mod.horizon_expiries("NIFTY", TODAY, 48)
        assert dt.date(2026, 12, 29) not in main_mod.horizon_expiries("NIFTY", TODAY, 47)

    def test_refresh_all_chains_fetches_in_that_order_and_reports_each(self, main_db, monkeypatch):
        main_mod, Session = main_db
        feed = _use_feed(MockFeed())
        _pin_clock(monkeypatch, main_mod, ist(2026, 11, 11, 14, 0))
        with Session() as s:                      # an open position in a far contract
            s.add(Position(strategy="iron_fly", symbol="NIFTY", expiry="2027-01-25", status="paper",
                           entry_date="2026-11-06", legs_json="[]", n_lots=1))
            s.commit()
        results = main_mod.refresh_all_chains()
        assert feed.chain_calls == [
            dt.date(2026, 11, 17), dt.date(2026, 12, 29), dt.date(2026, 11, 23),
            dt.date(2026, 12, 1), dt.date(2026, 12, 8), dt.date(2026, 12, 15),
            dt.date(2026, 12, 22), dt.date(2027, 1, 25),
        ]
        assert [r["expiry_type"] for r in results] == (
            ["weekly", "monthly"] + ["horizon"] * 5 + ["position"])
        assert [r["expiry"] for r in results] == [e.isoformat() for e in feed.chain_calls]
        assert all(r["status"] == "ok" for r in results[:7])
        assert results[7]["status"] == "2027-01-25:ok"          # legacy "expiry:status" string kept
        for r in results:
            assert set(r) >= {"expiry_type", "status", "expiry"}

    def test_unresolvable_target_is_reported_not_fatal(self, main_db, monkeypatch):
        main_mod, _ = main_db
        _use_feed(MockFeed(listed=[]))
        monkeypatch.setattr(main_mod, "nearest_expiry", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
        got = main_mod.tracked_expiries("NIFTY", TODAY, horizon_days=45)
        assert got == [("weekly", None), ("monthly", None)]
        _pin_clock(monkeypatch, main_mod, ist(2026, 11, 11, 14, 0))
        statuses = [r["status"] for r in main_mod.refresh_all_chains()]
        assert statuses == ["skipped:no_expiry", "skipped:no_expiry"]


# ── 5. throttle and pacing ───────────────────────────────────────────────────

class TestThrottleAndPacing:
    def test_second_pass_is_throttled_per_contract(self, main_db, monkeypatch):
        main_mod, _ = main_db
        feed = _use_feed(MockFeed())
        _pin_clock(monkeypatch, main_mod, ist(2026, 11, 11, 14, 0))
        first = main_mod.refresh_all_chains()
        n = len(feed.chain_calls)
        second = main_mod.refresh_all_chains()
        assert len(feed.chain_calls) == n
        assert [r["status"] for r in second] == ["skipped:throttled"] * len(first)

    def test_requests_are_paced_by_config(self, main_db, monkeypatch):
        main_mod, Session = main_db
        feed = _use_feed(MockFeed())
        _pin_clock(monkeypatch, main_mod, ist(2026, 11, 11, 14, 0))
        pauses = []
        monkeypatch.setattr(main_mod, "_sleep", lambda s: pauses.append(s))
        with Session() as s:                      # position pass is paced too
            s.add(Position(strategy="iron_fly", symbol="NIFTY", expiry="2027-01-25", status="paper",
                           entry_date="2026-11-06", legs_json="[]", n_lots=1))
            s.commit()
        main_mod.refresh_all_chains()
        spacing = get_settings().schedule.fetch_spacing_s
        assert len(feed.chain_calls) == 8
        # one pause between consecutive requests, none before the first
        assert pauses == [spacing] * (len(feed.chain_calls) - 1)

    def test_pacing_honours_a_slower_feed_limiter(self, main_db, monkeypatch):
        main_mod, _ = main_db
        from backend.feed.ratelimit import TokenBucket

        class Limited(MockFeed):
            limiter = TokenBucket(rate=1.0 / 3.0)
        feed = _use_feed(Limited())
        _pin_clock(monkeypatch, main_mod, ist(2026, 11, 11, 14, 0))
        pauses = []
        monkeypatch.setattr(main_mod, "_sleep", lambda s: pauses.append(s))
        main_mod.refresh_all_chains()
        assert pauses and all(p == pytest.approx(3.0) for p in pauses)
        assert main_mod._request_spacing_s(get_settings(), feed) == pytest.approx(3.0)

    def test_skipped_contracts_do_not_pause(self, main_db, monkeypatch):
        main_mod, _ = main_db
        _use_feed(MockFeed())
        _pin_clock(monkeypatch, main_mod, ist(2026, 11, 11, 14, 0))
        main_mod.refresh_all_chains()
        pauses = []
        monkeypatch.setattr(main_mod, "_sleep", lambda s: pauses.append(s))
        main_mod.refresh_all_chains()                     # everything throttled
        assert pauses == []

    def test_dhan_feed_exposes_its_limiter(self):
        from backend.feed.dhan import DhanFeed
        from backend.feed.ratelimit import DHAN_LIMITER
        assert DhanFeed.limiter is DHAN_LIMITER


# ── 6. /api/chain/expiries lists every captured expiry ───────────────────────

class TestChainExpiriesLists:
    def test_all_horizon_expiries_are_listed(self, main_db, monkeypatch):
        main_mod, Session = main_db
        _use_feed(MockFeed())
        now = ist(2026, 11, 11, 14, 0)
        _pin_clock(monkeypatch, main_mod, now)
        main_mod.refresh_all_chains()

        import backend.api.common as common
        from backend.api.routes.chain import list_chain_expiries
        monkeypatch.setattr(common, "now_ist", lambda: now)
        with Session() as s:
            listed = list_chain_expiries(symbol="NIFTY", db=s)
        assert [e["expiry"] for e in listed] == [
            "2026-11-17", "2026-11-23", "2026-12-01", "2026-12-08",
            "2026-12-15", "2026-12-22", "2026-12-29",
        ]
        assert all(e["ts_ist"] == "2026-11-11T13:59:00+05:30" for e in listed)
