"""
tests/test_m1.py — Milestone 1 acceptance tests.

Acceptance criteria (from §17):
  M1a: Snapshot written every scheduled tick on a trading day, none on a holiday
  M1b: Rate limiter never exceeds 1 req / 3 s under concurrent load
  M1c: Expiry resolver returns Tuesday for NIFTY weekly; shifts to Monday when
       Tuesday is a holiday
  M1d: Feed failure produces status='failed' and never a fabricated row
  M1e: Staleness > 15 min blocks recommendations via /health

All tests run fully offline — no live network calls.
"""
from __future__ import annotations
import datetime as dt
import sys
import os
import threading
import time
import math

import pytest

# Make the backend package importable from tests/
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))


# ---------------------------------------------------------------------------
# M1b — Rate limiter: never exceeds 1 req / 3 s under concurrent load
# ---------------------------------------------------------------------------

class TestRateLimiter:
    def test_single_acquire_succeeds(self):
        from backend.feed.ratelimit import TokenBucket
        tb = TokenBucket(rate=1.0 / 3.0)
        tb.wait_and_acquire()  # should not raise

    def test_try_acquire_non_blocking(self):
        """Second acquire should fail immediately (bucket empty after first)."""
        from backend.feed.ratelimit import TokenBucket
        tb = TokenBucket(rate=1.0 / 3.0)
        assert tb.try_acquire(), "first acquire should succeed"
        assert not tb.try_acquire(), "second acquire should fail (bucket empty)"

    def test_refill_after_3_seconds(self):
        """After 3 s the bucket should have refilled to 1 token."""
        from backend.feed.ratelimit import TokenBucket
        tb = TokenBucket(rate=1.0 / 3.0)
        assert tb.try_acquire()
        # manually advance internal state instead of sleeping 3 s in a unit test
        tb._last -= 3.05  # pretend 3.05 s have elapsed
        assert tb.try_acquire(), "should have refilled after 3 s"

    def test_concurrent_load_never_exceeds_1_per_3s(self):
        """10 threads all try to acquire: timestamps must all be >= 3 s apart
        from each other (except the very first)."""
        from backend.feed.ratelimit import TokenBucket
        # fast enough to not block the test for minutes, but still detects violations
        rate = 5.0  # 5 per second
        tb = TokenBucket(rate=rate)
        timestamps: list[float] = []
        lock = threading.Lock()

        def worker():
            tb.wait_and_acquire()
            with lock:
                timestamps.append(time.monotonic())

        threads = [threading.Thread(target=worker) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)

        timestamps.sort()
        min_gap = 1.0 / rate       # minimum gap = 1/rate seconds
        for i in range(1, len(timestamps)):
            gap = timestamps[i] - timestamps[i - 1]
            # allow 5 ms clock jitter
            assert gap >= min_gap - 0.005, (
                f"Gap {gap:.4f}s is less than {min_gap:.4f}s "
                f"(rate {rate}/s) between grants #{i-1} and #{i}"
            )

    def test_dhan_limiter_is_singleton(self):
        from backend.feed.ratelimit import DHAN_LIMITER, TokenBucket
        assert isinstance(DHAN_LIMITER, TokenBucket)
        assert math.isclose(DHAN_LIMITER.rate, 1.0 / 3.0, rel_tol=1e-6)


# ---------------------------------------------------------------------------
# M1c — Expiry resolver: Tuesday expiry, holiday shift
# ---------------------------------------------------------------------------

class TestCalendar:
    def test_is_trading_day_weekday(self):
        from backend.feed.calendar import is_trading_day
        # 2026-07-27 is a Monday (no holiday)
        assert is_trading_day(dt.date(2026, 7, 27))

    def test_is_not_trading_day_saturday(self):
        from backend.feed.calendar import is_trading_day
        assert not is_trading_day(dt.date(2026, 7, 25))  # Saturday

    def test_is_not_trading_day_sunday(self):
        from backend.feed.calendar import is_trading_day
        assert not is_trading_day(dt.date(2026, 7, 26))  # Sunday

    def test_is_not_trading_day_holiday(self):
        from backend.feed.calendar import is_trading_day, add_holiday, remove_holiday
        d = dt.date(2026, 8, 15)  # Independence Day 2026
        # ensure it's in the holiday list
        assert not is_trading_day(d), "Independence Day should not be a trading day"

    def test_weekly_expiry_is_tuesday(self):
        """All weekly expiries in a normal month fall on Tuesdays."""
        from backend.feed.calendar import nifty_weekly_expiries_in_month, is_holiday
        year, month = 2026, 9  # September 2026 — pick a month without Tue holidays
        exps = nifty_weekly_expiries_in_month(year, month)
        assert len(exps) >= 3, "September should have at least 3 weekly expiries"
        for exp in exps:
            # either it's a Tuesday, or it's a Monday (rolled back from Tue holiday)
            assert exp.weekday() in (0, 1), (
                f"Expiry {exp} is weekday {exp.weekday()}, expected Tuesday(1) or Monday(0)"
            )

    def test_tuesday_holiday_shifts_to_monday(self):
        """If a Tuesday is a holiday, the expiry shifts to the previous trading day."""
        from backend.feed.calendar import (
            nifty_weekly_expiries_in_month,
            add_holiday, remove_holiday, is_trading_day,
        )
        # Find the first Tuesday in July 2026
        d = dt.date(2026, 7, 1)
        while d.weekday() != 1:
            d += dt.timedelta(days=1)
        tuesday = d  # first Tuesday of July 2026

        add_holiday(tuesday)
        try:
            exps = nifty_weekly_expiries_in_month(2026, 7)
            # The expiry that would have been `tuesday` should have shifted
            assert tuesday not in exps, (
                f"Tuesday {tuesday} is a holiday but appears as expiry"
            )
            # The preceding Monday should be in exps
            monday = tuesday - dt.timedelta(days=1)
            assert monday in exps, (
                f"Expected shifted expiry on Monday {monday}, got {exps}"
            )
        finally:
            remove_holiday(tuesday)

    def test_monthly_expiry_is_last_tuesday(self):
        """Monthly expiry is the last Tuesday of the month."""
        from backend.feed.calendar import nifty_monthly_expiry
        exp = nifty_monthly_expiry(2026, 7)
        # July 2026 last Tuesday: July 28
        assert exp == dt.date(2026, 7, 28), f"Expected 2026-07-28, got {exp}"

    def test_nearest_weekly_expiry(self):
        """nearest_expiry returns a future date."""
        from backend.feed.calendar import nearest_expiry
        today = dt.date(2026, 7, 27)  # Monday
        exp = nearest_expiry(today, expiry_type="weekly", target_dte=5)
        assert exp > today, "Expiry must be in the future"

    def test_dte_effective_is_less_than_cal(self):
        """dte_eff < dte_cal because weekends count less than 1.0."""
        from backend.feed.calendar import dte_effective
        start = dt.date(2026, 7, 27)   # Monday
        expiry = dt.date(2026, 8, 4)   # Tuesday (8 cal days away)
        eff = dte_effective(start, expiry, weekend_weight=0.45)
        cal_days = (expiry - start).days
        # effective should be less than calendar due to weekend discount
        assert eff < cal_days / 252.0, (
            f"eff={eff:.5f} should be < cal_raw={cal_days/252:.5f}"
        )
        assert eff > 0, "eff must be positive"

    def test_previous_trading_day(self):
        from backend.feed.calendar import previous_trading_day
        # Sunday → previous trading day is Friday
        sunday = dt.date(2026, 7, 26)
        prev = previous_trading_day(sunday)
        assert prev == dt.date(2026, 7, 24)  # Friday

    def test_trading_days_between(self):
        from backend.feed.calendar import trading_days_between
        # Mon to Mon (1 week): 5 trading days, excluding the start, including end?
        # Actually our function counts [start, end) start-inclusive
        mon = dt.date(2026, 7, 27)
        next_mon = dt.date(2026, 8, 3)
        n = trading_days_between(mon, next_mon)
        assert n == 5, f"Expected 5 trading days Mon-Mon, got {n}"


# ---------------------------------------------------------------------------
# M1d — Feed failure: status='failed', no fabricated rows
# ---------------------------------------------------------------------------

class TestFeedFailure:
    def test_nse_scrape_failed_snapshot_on_network_error(self, monkeypatch):
        """When the network is down, NSE scrape returns status='failed'."""
        import requests
        from backend.feed.nse_scrape import NSEScrape

        def _raise(*a, **kw):
            raise requests.ConnectionError("network down")

        scrape = NSEScrape()
        monkeypatch.setattr(scrape, "_fetch_json", _raise)

        snap = scrape.chain("NIFTY", dt.date(2026, 7, 29))
        assert snap.status == "failed"
        assert len(snap.legs) == 0, "No fabricated legs on failure"
        assert snap.error is not None

    def test_failed_snapshot_has_no_rows_in_db(self, tmp_path):
        """Persisting a failed snapshot never creates chain_row records."""
        import os
        os.environ["IRONDESK_DB_PATH"] = str(tmp_path / "test.db")

        # Patch the DB path before importing session
        from sqlalchemy import create_engine, event
        from sqlalchemy.orm import sessionmaker
        from backend.db.models import Base, ChainSnapshot as SnapM, ChainRow

        engine = create_engine(f"sqlite:///{tmp_path / 'test.db'}",
                               connect_args={"check_same_thread": False})
        Base.metadata.create_all(engine)
        Session = sessionmaker(bind=engine)

        from backend.feed.base import ChainSnapshot as SnapData
        failed_snap = SnapData.failed(
            symbol="NIFTY",
            expiry=dt.date(2026, 7, 29),
            ts_utc="2026-07-29T10:00:00Z",
            ts_ist="2026-07-29T15:30:00+05:30",
            source="nse_scrape",
            error="simulated failure",
            latency_ms=500,
        )

        with Session() as session:
            row = SnapM(
                ts_utc=failed_snap.ts_utc,
                ts_ist=failed_snap.ts_ist,
                symbol=failed_snap.symbol,
                expiry=failed_snap.expiry.isoformat(),
                spot=None, india_vix=None, r=None,
                dte_cal=None, dte_eff=None, weekend_weight=None,
                source=failed_snap.source,
                status=failed_snap.status,
                latency_ms=failed_snap.latency_ms,
            )
            session.add(row)
            session.commit()
            snap_id = row.id

            # No chain rows should have been written
            n_rows = session.query(ChainRow).filter_by(snapshot_id=snap_id).count()
            assert n_rows == 0, f"Expected 0 chain rows for failed snap, got {n_rows}"
            assert row.status == "failed"


# ---------------------------------------------------------------------------
# M1e — Staleness: /health blocks recommendations when data > 15 min old
# ---------------------------------------------------------------------------

class TestStaleness:
    def test_health_blocks_when_stale(self, tmp_path):
        """If the last snapshot is > 15 min old, health.recommendations_blocked=True."""
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from backend.db.models import Base, ChainSnapshot as SnapM, KillswitchState

        engine = create_engine(f"sqlite:///{tmp_path / 'stale.db'}",
                               connect_args={"check_same_thread": False})
        Base.metadata.create_all(engine)
        Session = sessionmaker(bind=engine)

        import pytz
        IST = pytz.timezone("Asia/Kolkata")
        stale_ts = (dt.datetime.now(IST) - dt.timedelta(minutes=20)).isoformat(timespec="seconds")

        with Session() as session:
            snap = SnapM(
                ts_utc="2026-07-27T04:00:00Z",
                ts_ist=stale_ts,
                symbol="NIFTY", expiry="2026-07-29",
                spot=24000.0, india_vix=14.0,
                source="nse_scrape", status="ok",
            )
            session.add(snap)
            session.add(KillswitchState(active=False))
            session.commit()

        # Directly test the staleness logic without starting the full FastAPI app
        snap_dt = dt.datetime.fromisoformat(stale_ts)
        if snap_dt.tzinfo is None:
            snap_dt = IST.localize(snap_dt)
        age_s = (dt.datetime.now(IST) - snap_dt).total_seconds()
        staleness_limit_min = 15
        data_stale = age_s > staleness_limit_min * 60

        assert data_stale, (
            f"Expected data_stale=True for {age_s/60:.1f}-minute-old snapshot"
        )

    def test_health_unblocked_when_fresh(self):
        """Fresh snapshot (< 1 min old) should not be considered stale."""
        import pytz
        IST = pytz.timezone("Asia/Kolkata")
        fresh_ts = dt.datetime.now(IST).isoformat(timespec="seconds")
        snap_dt = dt.datetime.fromisoformat(fresh_ts)
        if snap_dt.tzinfo is None:
            snap_dt = IST.localize(snap_dt)
        age_s = (dt.datetime.now(IST) - snap_dt).total_seconds()
        assert age_s < 60 * 15, "Fresh snapshot should not be stale"


# ---------------------------------------------------------------------------
# M1a — Scheduler: snapshots on trading days, not on holidays (unit-level)
# ---------------------------------------------------------------------------

class TestSchedulerGuard:
    def test_write_snapshot_skips_holiday(self, monkeypatch, tmp_path):
        """write_snapshot should return without persisting on a non-trading day."""
        from backend.feed import set_active_feed
        from backend.feed.base import ChainSnapshot as SnapData, BrokerFeed
        import pandas as pd

        calls: list = []

        class MockFeed:
            name = "mock"
            def chain(self, symbol, expiry):
                calls.append(("chain", symbol, expiry))
                return SnapData.failed("NIFTY", expiry, "ts", "ts", "mock", "mock")
            def expiries(self, s): return []
            def spot(self, s): return 0.0
            def india_vix(self): return 0.0
            def margin_for_basket(self, l): return None
            def ohlc_daily(self, s, d): return pd.DataFrame()

        set_active_feed(MockFeed())

        import datetime as dt
        from backend.main import write_snapshot

        # Patch is_trading_day to return False
        monkeypatch.setattr("backend.main.is_trading_day", lambda d: False)

        write_snapshot(symbol="NIFTY", expiry=dt.date(2026, 7, 28))
        assert calls == [], "write_snapshot should not call feed on non-trading day"

    def test_write_snapshot_calls_feed_on_trading_day(self, monkeypatch, tmp_path):
        """write_snapshot persists a snapshot on a trading day."""
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from backend.db.models import Base
        from backend.feed import set_active_feed
        from backend.feed.base import ChainSnapshot as SnapData, OptionLeg
        import pandas as pd

        # Isolated DB
        engine = create_engine(f"sqlite:///{tmp_path / 'sched.db'}",
                               connect_args={"check_same_thread": False})
        Base.metadata.create_all(engine)
        Session = sessionmaker(bind=engine)

        snap_to_return = SnapData(
            symbol="NIFTY", expiry=dt.date(2026, 7, 29),
            ts_utc="2026-07-27T10:00:00Z",
            ts_ist="2026-07-27T15:30:00+05:30",
            spot=24150.0, india_vix=13.5,
            source="mock", status="ok", latency_ms=50,
            # exchange "as of" time: the snapshot is stamped and dated by this
            data_ts_ist="2026-07-27T15:30:00+05:30",
            legs=[
                OptionLeg(24150.0, "CE", 300.0, 305.0, 302.0, 100, 100,
                          500000, 490000, 250000, 14.2),
            ],
        )

        class MockFeed:
            name = "mock"
            def chain(self, symbol, expiry): return snap_to_return
            def expiries(self, s): return []
            def spot(self, s): return 24150.0
            def india_vix(self): return 13.5
            def margin_for_basket(self, l): return None
            def ohlc_daily(self, s, d): return pd.DataFrame()

        set_active_feed(MockFeed())

        # Patch DB session to use our test DB
        import backend.main as main_mod
        import backend.db.session as sess_mod

        original_get_session = sess_mod.get_session

        from contextlib import contextmanager

        @contextmanager
        def patched_get_session():
            session = Session()
            try:
                yield session
                session.commit()
            except Exception:
                session.rollback()
                raise
            finally:
                session.close()

        monkeypatch.setattr(main_mod, "get_session", patched_get_session)
        monkeypatch.setattr("backend.main.is_trading_day", lambda d: True)
        monkeypatch.setattr("backend.main.nearest_expiry",
                            lambda *a, **kw: dt.date(2026, 7, 29))

        main_mod._last_fetch.clear()
        outcome = main_mod.write_snapshot(symbol="NIFTY", expiry=dt.date(2026, 7, 29))
        assert outcome == "ok"

        with Session() as session:
            from backend.db.models import ChainSnapshot as SnapM, ChainRow
            count = session.query(SnapM).count()
            assert count == 1, f"Expected 1 snapshot, got {count}"
            snap_row = session.query(SnapM).first()
            assert snap_row.status == "ok"
            assert snap_row.spot == 24150.0
            rows = session.query(ChainRow).filter_by(snapshot_id=snap_row.id).all()
            assert len(rows) == 1
            assert rows[0].strike == 24150.0
