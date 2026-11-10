"""
Data-integrity regression tests (Nov 2026 audit).

Each test pins one way the live system was found to be producing wrong or
misleading data: a wrong holiday calendar, empty chains saved as "ok",
closed-market re-fetches stamped as fresh, position marks that never got
written, IV rank computed from the oldest rows, stale price history, etc.
"""
from __future__ import annotations

import datetime as dt
import json
from contextlib import contextmanager

import pandas as pd
import pytest
import pytz
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.db.models import (
    Base, ChainRow, ChainSnapshot as SnapM, DailyOHLC, FeatureSnapshot,
    Position, PositionMark,
)
from backend.feed.base import ChainSnapshot as SnapData, OptionLeg
from backend.feed import calendar as cal

IST = pytz.timezone("Asia/Kolkata")


def ist(y, mo, d, h=0, mi=0):
    return IST.localize(dt.datetime(y, mo, d, h, mi))


# ── calendar ──────────────────────────────────────────────────────────────────

class TestCalendarAgainstExchange:
    def test_days_that_actually_traded_are_trading_days(self):
        for d in ("2026-03-17", "2026-04-02", "2026-09-04", "2026-10-23", "2026-11-05"):
            assert cal.is_trading_day(dt.date.fromisoformat(d)), d

    def test_real_2026_holidays_are_closed(self):
        for d in ("2026-01-15", "2026-03-03", "2026-03-26", "2026-03-31", "2026-05-28",
                  "2026-06-26", "2026-09-14", "2026-10-20", "2026-11-10", "2026-11-24"):
            assert not cal.is_trading_day(dt.date.fromisoformat(d)), d

    def test_november_2026_expiries_match_exchange_list(self):
        weeklies = cal.nifty_weekly_expiries_in_month(2026, 11)
        assert dt.date(2026, 11, 9) in weeklies       # Tue 10th is a holiday
        assert dt.date(2026, 11, 10) not in weeklies
        assert cal.nifty_monthly_expiry(2026, 11) == dt.date(2026, 11, 23)

    def test_resolve_expiry_trusts_the_exchange_list(self):
        listed = [dt.date(2026, 11, 9), dt.date(2026, 11, 17), dt.date(2026, 11, 23),
                  dt.date(2026, 12, 1), dt.date(2026, 12, 8), dt.date(2026, 12, 29),
                  dt.date(2027, 1, 25)]
        today = dt.date(2026, 11, 9)
        assert cal.resolve_expiry(today, "weekly", 5, listed) == dt.date(2026, 11, 17)
        monthly = cal.resolve_expiry(today, "monthly", 21, listed)
        assert monthly in listed and monthly == dt.date(2026, 11, 23) or monthly == dt.date(2026, 12, 29)
        # a date the exchange does not list can never be chosen
        for kind, tgt in (("weekly", 5), ("monthly", 21)):
            assert cal.resolve_expiry(today, kind, tgt, listed) in listed

    def test_resolve_expiry_falls_back_to_calendar(self):
        today = dt.date(2026, 7, 27)
        assert cal.resolve_expiry(today, "weekly", 5, []) == cal.nearest_expiry(today, "weekly", 5)

    def test_monthly_is_last_listed_expiry_of_each_month(self):
        listed = [dt.date(2026, 12, 1), dt.date(2026, 12, 8), dt.date(2026, 12, 29), dt.date(2027, 1, 25)]
        assert cal.monthly_expiries_from_listed(listed) == [dt.date(2026, 12, 29), dt.date(2027, 1, 25)]


class TestMarketTime:
    def test_last_market_moment_during_session_is_now(self):
        now = ist(2026, 11, 9, 11, 0)
        assert cal.last_market_moment(now) == now

    def test_last_market_moment_evening_is_todays_close(self):
        assert cal.last_market_moment(ist(2026, 11, 9, 22, 56)) == ist(2026, 11, 9, 15, 30)

    def test_last_market_moment_skips_holiday_and_weekend(self):
        # Tue 10 Nov 2026 is a holiday -> last session is Mon 9th
        assert cal.last_market_moment(ist(2026, 11, 10, 12, 0)) == ist(2026, 11, 9, 15, 30)
        # Sunday -> Friday
        assert cal.last_market_moment(ist(2026, 11, 8, 12, 0)) == ist(2026, 11, 6, 15, 30)
        # before the open -> previous session
        assert cal.last_market_moment(ist(2026, 11, 9, 8, 0)) == ist(2026, 11, 6, 15, 30)

    def test_closing_snapshot_is_fresh_all_evening(self):
        now = ist(2026, 11, 9, 23, 0)
        assert cal.market_age_seconds("2026-11-09T15:40:00+05:30", now) == 0
        assert cal.market_age_seconds("2026-11-09T15:25:00+05:30", now) == 300

    def test_missed_afternoon_is_stale_even_at_night(self):
        now = ist(2026, 11, 9, 23, 0)
        assert cal.market_age_seconds("2026-11-09T13:00:00+05:30", now) == 150 * 60

    def test_age_is_wall_clock_while_market_is_open(self):
        now = ist(2026, 11, 9, 11, 0)
        assert cal.market_age_seconds("2026-11-09T10:40:00+05:30", now) == 20 * 60

    def test_last_completed_session_date(self):
        assert cal.last_completed_session_date(ist(2026, 11, 9, 15, 45)) == dt.date(2026, 11, 6)
        assert cal.last_completed_session_date(ist(2026, 11, 9, 16, 30)) == dt.date(2026, 11, 9)
        assert cal.last_completed_session_date(ist(2026, 11, 10, 18, 0)) == dt.date(2026, 11, 9)


# ── quotes ────────────────────────────────────────────────────────────────────

def _leg(bid, ask, ltp):
    return OptionLeg(25000.0, "CE", bid, ask, ltp, 65, 65, 1000, 900, 500, 14.0)


class TestMid:
    def test_tight_quote_uses_quote_mid(self):
        assert _leg(252.1, 253.55, 240.0).mid == pytest.approx(252.825)

    def test_no_quote_uses_ltp(self):
        assert _leg(None, None, 12.5).mid == 12.5

    def test_wide_quote_with_trade_inside_uses_ltp(self):
        assert _leg(2.0, 9.0, 4.5).mid == 4.5

    def test_wide_quote_with_stale_trade_outside_uses_quote_mid(self):
        assert _leg(2.0, 9.0, 30.0).mid == 5.5

    def test_crossed_quote_is_ignored(self):
        assert _leg(10.0, 9.0, 9.5).mid == 9.5


def _nse_payload(n_strikes=40, ts="09-Nov-2026 15:40:00", with_prices=True):
    data = []
    for i in range(n_strikes):
        k = 24000 + 50 * i
        side = lambda px: {
            "strikePrice": k, "lastPrice": px if with_prices else 0,
            "buyPrice1": px - 0.5 if with_prices else 0, "sellPrice1": px + 0.5 if with_prices else 0,
            "buyQuantity1": 130, "sellQuantity1": 65,
            "openInterest": 84324, "changeinOpenInterest": 37527,
            "pchangeinOpenInterest": 80.19, "totalTradedVolume": 655218,
            "impliedVolatility": 14.19,
        }
        data.append({"strikePrice": k, "CE": side(100.0 + i), "PE": side(90.0 + i)})
    return {"records": {"timestamp": ts, "underlyingValue": 25044.65, "data": data}}


class TestNSEChainParsing:
    def _feed(self, monkeypatch, chain_payload):
        from backend.feed.nse_scrape import NSEScrape
        feed = NSEScrape()

        def fake(url, retries=3):
            if "allIndices" in url:
                return {"data": [{"index": "NIFTY 50", "last": 25040.0},
                                 {"index": "INDIA VIX", "last": 17.36}]}
            return chain_payload

        monkeypatch.setattr(feed, "_fetch_json", fake)
        return feed

    def test_quotes_oi_and_exchange_time_are_captured(self, monkeypatch):
        snap = self._feed(monkeypatch, _nse_payload()).chain("NIFTY", dt.date(2026, 11, 17))
        assert snap.status == "ok"
        assert snap.data_ts_ist == "2026-11-09T15:40:00+05:30"
        assert snap.spot == 25044.65            # the chain's own underlying, not allIndices
        assert snap.india_vix == 17.36
        leg = snap.legs[0]
        assert (leg.bid, leg.ask, leg.bid_qty, leg.ask_qty) == (99.5, 100.5, 130, 65)
        assert leg.oi == 84324
        assert leg.prev_oi == 84324 - 37527     # not the % change

    def test_unlisted_expiry_is_failed_not_ok(self, monkeypatch):
        empty = {"records": {"timestamp": "09-Nov-2026 15:40:00", "underlyingValue": 25044.65, "data": []}}
        snap = self._feed(monkeypatch, empty).chain("NIFTY", dt.date(2026, 11, 24))
        assert snap.status == "failed" and snap.legs == []
        assert "not listed" in snap.error

    def test_unpriced_chain_is_failed(self, monkeypatch):
        snap = self._feed(monkeypatch, _nse_payload(with_prices=False)).chain("NIFTY", dt.date(2026, 11, 17))
        assert snap.status == "failed" and snap.legs == []


# ── daily bars ────────────────────────────────────────────────────────────────

class TestCleanDailyBars:
    def _df(self):
        return pd.DataFrame([
            {"date": "2026-11-05", "open": 24378.05, "high": 24600.0, "low": 24300.0, "close": 24536.6},
            {"date": "2026-11-06", "open": 24538.2, "high": 25050.0, "low": 24500.0, "close": 25030.35},
            {"date": "2026-11-08", "open": 25040.0, "high": 25060.0, "low": 25020.0, "close": 25050.0},  # Sunday Muhurat
            {"date": "2026-11-09", "open": 25076.4, "high": 25084.05, "low": 24838.75, "close": 25044.65},
            {"date": "2026-11-04", "open": 24400.0, "high": 24300.0, "low": 24350.0, "close": 24380.0},  # high < low
            {"date": "2026-11-03", "open": 0.0, "high": 24300.0, "low": 24200.0, "close": 24250.0},      # zero
        ])

    def test_partial_bar_for_today_is_dropped_during_session(self):
        from backend.feed.ohlc import clean_daily_bars
        out = clean_daily_bars(self._df(), ist(2026, 11, 9, 14, 54))
        assert list(out["date"]) == ["2026-11-05", "2026-11-06"]

    def test_todays_bar_kept_after_close_and_bad_rows_removed(self):
        from backend.feed.ohlc import clean_daily_bars
        out = clean_daily_bars(self._df(), ist(2026, 11, 9, 16, 0))
        assert list(out["date"]) == ["2026-11-05", "2026-11-06", "2026-11-09"]


# ── snapshot writer ───────────────────────────────────────────────────────────

@pytest.fixture
def main_db(tmp_path, monkeypatch):
    """backend.main wired to an isolated SQLite file."""
    import backend.main as main_mod

    engine = create_engine(f"sqlite:///{tmp_path / 'integrity.db'}",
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
    main_mod._last_fetch.clear()
    main_mod._expiry_cache.clear()
    return main_mod, Session


def _chain_snap(expiry=dt.date(2026, 11, 17), data_ts="2026-11-09T15:40:00+05:30",
                spot=25044.65, n=6, status="ok"):
    legs = []
    for i in range(n):
        k = 24900.0 + 50 * i
        legs.append(OptionLeg(k, "CE", 100.0 + i, 101.0 + i, 100.5 + i, 65, 65, 5000, 4000, 900, 14.0))
        legs.append(OptionLeg(k, "PE", 90.0 + i, 91.0 + i, 90.5 + i, 65, 65, 5000, 4000, 900, 15.0))
    return SnapData(
        symbol="NIFTY", expiry=expiry, ts_utc="x", ts_ist="2026-11-09T22:56:04+05:30",
        spot=spot, india_vix=17.36, source="mock", status=status, latency_ms=10,
        legs=legs if status == "ok" else [], data_ts_ist=data_ts,
        error=None if status == "ok" else "boom",
    )


class TestSnapshotStamping:
    def test_stamped_with_exchange_time_and_dte_from_data_date(self, main_db):
        main_mod, Session = main_db
        from backend.settings import get_settings
        # fetched just after midnight, but the data is from the 9th's close
        out = main_mod._stamp_and_persist(_chain_snap(), ist(2026, 11, 10, 0, 30), get_settings())
        assert out == "ok"
        with Session() as s:
            row = s.query(SnapM).one()
            assert row.ts_ist == "2026-11-09T15:40:00+05:30"
            assert row.ts_utc == "2026-11-09T10:10:00Z"
            assert row.dte_cal == 8                       # 9th -> 17th, not 10th -> 17th
            assert s.query(ChainRow).count() == 12

    def test_refetching_a_closed_market_stores_nothing_new(self, main_db):
        main_mod, Session = main_db
        from backend.settings import get_settings
        cfg = get_settings()
        assert main_mod._stamp_and_persist(_chain_snap(), ist(2026, 11, 9, 16, 0), cfg) == "ok"
        for hh in (18, 22, 23):
            assert main_mod._stamp_and_persist(_chain_snap(), ist(2026, 11, 9, hh, 0), cfg) == "skipped:no_new_data"
        with Session() as s:
            assert s.query(SnapM).count() == 1

    def test_newer_exchange_data_is_stored(self, main_db):
        main_mod, Session = main_db
        from backend.settings import get_settings
        cfg = get_settings()
        main_mod._stamp_and_persist(_chain_snap(data_ts="2026-11-09T10:05:00+05:30"), ist(2026, 11, 9, 10, 6), cfg)
        assert main_mod._stamp_and_persist(
            _chain_snap(data_ts="2026-11-09T10:35:00+05:30"), ist(2026, 11, 9, 10, 36), cfg) == "ok"
        with Session() as s:
            assert s.query(SnapM).count() == 2

    def test_feed_without_exchange_time_is_not_stored_after_hours(self, main_db):
        main_mod, Session = main_db
        from backend.settings import get_settings
        out = main_mod._stamp_and_persist(_chain_snap(data_ts=None), ist(2026, 11, 9, 22, 0), get_settings())
        assert out == "skipped:market_closed"
        assert main_mod._stamp_and_persist(
            _chain_snap(data_ts=None), ist(2026, 11, 9, 11, 0), get_settings()) == "ok"
        with Session() as s:
            assert s.query(SnapM).count() == 1

    def test_ok_snapshot_with_no_legs_is_recorded_as_failed(self, main_db):
        main_mod, Session = main_db
        from backend.settings import get_settings
        snap = _chain_snap(n=0)
        out = main_mod._stamp_and_persist(snap, ist(2026, 11, 9, 11, 0), get_settings())
        assert out == "failed"
        with Session() as s:
            row = s.query(SnapM).one()
            assert row.status == "failed"
            assert s.query(ChainRow).count() == 0

    def test_failures_outside_market_hours_leave_no_row(self, main_db):
        main_mod, Session = main_db
        from backend.settings import get_settings
        out = main_mod._stamp_and_persist(_chain_snap(status="failed"), ist(2026, 11, 9, 23, 0), get_settings())
        assert out == "skipped:failed_outside_hours"
        with Session() as s:
            assert s.query(SnapM).count() == 0

    def test_future_exchange_timestamp_is_rejected(self, main_db):
        main_mod, Session = main_db
        from backend.settings import get_settings
        out = main_mod._stamp_and_persist(
            _chain_snap(data_ts="2026-11-09T14:00:00+05:30"), ist(2026, 11, 9, 11, 0), get_settings())
        assert out == "failed"

    def test_same_contract_is_not_fetched_twice_within_throttle(self, main_db, monkeypatch):
        main_mod, Session = main_db
        calls = []

        class Feed:
            name = "mock"
            def expiries(self, s): return []
            def chain(self, symbol, expiry):
                calls.append(expiry)
                return _chain_snap(expiry=expiry, data_ts=None, status="failed")

        from backend.feed import set_active_feed
        set_active_feed(Feed())
        exp = dt.date(2026, 11, 17)
        main_mod.write_snapshot(symbol="NIFTY", expiry=exp, force=True)
        assert main_mod.write_snapshot(symbol="NIFTY", expiry=exp, force=True) == "skipped:throttled"
        assert calls == [exp]


class TestTargetExpiry:
    def test_uses_exchange_list_over_calendar(self, main_db, monkeypatch):
        main_mod, _ = main_db

        class Feed:
            name = "mock-exp"
            def expiries(self, s):
                return [dt.date(2026, 11, 9), dt.date(2026, 11, 17), dt.date(2026, 11, 23), dt.date(2026, 12, 29)]

        from backend.feed import set_active_feed
        set_active_feed(Feed())
        monkeypatch.setattr(main_mod, "nearest_expiry",
                            lambda *a, **k: pytest.fail("calendar fallback used despite exchange list"))
        today = dt.date(2026, 11, 9)
        assert main_mod.target_expiry("NIFTY", today, "weekly", 5) == dt.date(2026, 11, 17)
        assert main_mod.target_expiry("NIFTY", today, "monthly", 21) in (dt.date(2026, 11, 23), dt.date(2026, 12, 29))


class TestPositionMarking:
    LEGS = [
        {"strike": 25000.0, "opt_type": "CE", "direction": "sell", "entry_price": 110.0},
        {"strike": 25000.0, "opt_type": "PE", "direction": "sell", "entry_price": 100.0},
        {"strike": 25150.0, "opt_type": "CE", "direction": "buy", "entry_price": 60.0},
        {"strike": 24900.0, "opt_type": "PE", "direction": "buy", "entry_price": 55.0},
    ]

    def _add_position(self, Session, expiry):
        with Session() as s:
            pos = Position(strategy="iron_fly", symbol="NIFTY", expiry=expiry, status="paper",
                           entry_date="2026-11-06", legs_json=json.dumps(self.LEGS), n_lots=1,
                           entry_credit=95.0, max_loss_pts=55.0, stop_loss=190.0)
            s.add(pos)
            s.commit()
            return pos.id

    def test_mark_is_written_for_matching_expiry(self, main_db):
        """Regression: marking used to crash on every snapshot (detached row)."""
        main_mod, Session = main_db
        from backend.settings import get_settings
        pid = self._add_position(Session, "2026-11-17")
        assert main_mod._stamp_and_persist(_chain_snap(), ist(2026, 11, 9, 16, 0), get_settings()) == "ok"
        with Session() as s:
            mark = s.query(PositionMark).one()
            assert mark.position_id == pid
            # shorts 102.5 + 92.5 (mid of 1-wide quotes... tight -> quote mid), longs 105.5 + 90.5
            assert mark.mtm == pytest.approx(95.0 - ((102.5 + 92.5) - (105.5 + 90.5)))

    def test_position_in_another_expiry_is_not_marked(self, main_db):
        main_mod, Session = main_db
        from backend.settings import get_settings
        self._add_position(Session, "2026-11-23")
        main_mod._stamp_and_persist(_chain_snap(), ist(2026, 11, 9, 16, 0), get_settings())
        with Session() as s:
            assert s.query(PositionMark).count() == 0

    def test_open_position_expiries_are_snapshotted(self, main_db, monkeypatch):
        main_mod, Session = main_db
        self._add_position(Session, "2099-01-26")
        seen = []
        monkeypatch.setattr(main_mod, "write_snapshot",
                            lambda **kw: seen.append(kw["expiry"]) or "ok")
        main_mod.snapshot_position_expiries("NIFTY")
        assert seen == [dt.date(2099, 1, 26)]


# ── feature history ───────────────────────────────────────────────────────────

@pytest.fixture
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'feat.db'}")
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as s:
        yield s


def _snap_with_feat(s, ts, expiry, dte, iv, vrp=0.02, rr=-0.01, status="ok"):
    snap = SnapM(ts_utc=ts, ts_ist=ts, symbol="NIFTY", expiry=expiry, spot=25000.0,
                 dte_cal=dte, dte_eff=dte / 252.0, source="t", status=status)
    s.add(snap)
    s.flush()
    if iv is not None:
        s.add(FeatureSnapshot(snapshot_id=snap.id, iv_atm=iv, vrp=vrp, rr_25=rr))
    s.flush()
    return snap


class TestFeatureHistory:
    def test_one_row_per_prior_day_most_recent_last(self, db):
        from backend.quant.pipeline import _load_past_features_df
        # an old burst of intraday rows that used to fill the whole 300-row window
        for i in range(40):
            _snap_with_feat(db, f"2026-07-28T{9 + i // 10:02d}:{10 + i % 10:02d}:00+05:30", "2026-08-04", 7, 0.10)
        _snap_with_feat(db, "2026-11-05T10:05:00+05:30", "2026-11-10", 5, 0.150)
        _snap_with_feat(db, "2026-11-05T15:25:00+05:30", "2026-11-10", 5, 0.155)
        _snap_with_feat(db, "2026-11-05T23:40:00+05:30", "2026-11-10", 5, 0.999)   # after-hours junk
        _snap_with_feat(db, "2026-11-06T15:25:00+05:30", "2026-11-17", 11, 0.160)
        cur = _snap_with_feat(db, "2026-11-09T10:05:00+05:30", "2026-11-17", 8, None)
        _snap_with_feat(db, "2026-11-09T09:20:00+05:30", "2026-11-17", 8, 0.170)   # same day: excluded
        df = _load_past_features_df(db, cur)
        assert list(df["date"]) == ["2026-07-28", "2026-11-05", "2026-11-06"]
        assert list(df["iv_atm"]) == [0.10, 0.155, 0.160]

    def test_near_and_far_tenors_are_not_mixed(self, db):
        from backend.quant.pipeline import _load_past_features_df
        _snap_with_feat(db, "2026-11-06T15:25:00+05:30", "2026-11-17", 11, 0.160)
        _snap_with_feat(db, "2026-11-06T15:25:30+05:30", "2026-12-29", 53, 0.130)
        near = _snap_with_feat(db, "2026-11-09T10:05:00+05:30", "2026-11-17", 8, None)
        far = _snap_with_feat(db, "2026-11-09T10:05:30+05:30", "2026-12-29", 50, None)
        assert list(_load_past_features_df(db, near)["iv_atm"]) == [0.160]
        assert list(_load_past_features_df(db, far)["iv_atm"]) == [0.130]

    def test_ohlc_as_of_excludes_bars_not_yet_closed(self, db):
        from backend.quant.pipeline import _load_ohlc_df
        for d in ("2026-11-05", "2026-11-06", "2026-11-08", "2026-11-09"):   # 8th is a Sunday
            db.add(DailyOHLC(symbol="NIFTY", date=d, open=1, high=2, low=1, close=2))
        db.flush()
        assert list(_load_ohlc_df(db, "NIFTY", "2026-11-09T10:05:00+05:30")["date"]) == ["2026-11-05", "2026-11-06"]
        assert list(_load_ohlc_df(db, "NIFTY", "2026-11-09T15:40:00+05:30")["date"]) == ["2026-11-05", "2026-11-06", "2026-11-09"]


# ── API helpers ───────────────────────────────────────────────────────────────

class TestPrimarySnapshotAndStatus:
    def test_primary_is_nearest_expiry_of_latest_tick(self, db):
        from backend.api.common import primary_snapshot, features_for
        near = _snap_with_feat(db, "2026-11-09T15:40:00+05:30", "2026-11-17", 8, 0.15)
        far = _snap_with_feat(db, "2026-11-09T15:40:00+05:30", "2026-11-23", 14, 0.14)   # written last
        _snap_with_feat(db, "2026-11-09T15:41:00+05:30", "2026-11-30", 21, None, status="failed")
        assert primary_snapshot(db, "NIFTY").id == near.id
        assert primary_snapshot(db, "NIFTY", "2026-11-23").id == far.id
        assert features_for(db, far).iv_atm == 0.14      # never another expiry's features

    def test_data_status_blocks_on_stale_price_history(self, db):
        from backend.api.common import data_status
        _snap_with_feat(db, "2026-11-09T15:40:00+05:30", "2026-11-17", 8, 0.15)
        db.add(DailyOHLC(symbol="NIFTY", date="2026-09-02", open=1, high=2, low=1, close=2))
        db.flush()
        now = ist(2026, 11, 9, 22, 0)
        ds = data_status(db, "NIFTY", 15, now)
        assert ds["chain_stale"] is False               # closing chain, market shut
        assert ds["ohlc_blocking"] is True and ds["blocked"] is True
        assert ds["ohlc_sessions_behind"] > 40
        db.add(DailyOHLC(symbol="NIFTY", date="2026-11-09", open=1, high=2, low=1, close=2))
        db.flush()
        ds = data_status(db, "NIFTY", 15, now)
        assert ds["ohlc_sessions_behind"] == 0 and ds["blocked"] is False

    def test_failed_fetch_does_not_count_as_fresh_data(self, db):
        from backend.api.common import data_status
        _snap_with_feat(db, "2026-11-09T11:00:00+05:30", "2026-11-17", 8, 0.15)
        _snap_with_feat(db, "2026-11-09T13:00:00+05:30", "2026-11-17", 8, None, status="failed")
        ds = data_status(db, "NIFTY", 15, ist(2026, 11, 9, 13, 1))
        assert ds["chain_stale"] is True

    def test_data_status_judges_the_snapshot_it_is_given(self, db):
        """Per-expiry views pass their own snapshot: a days-old monthly chain
        must not inherit the weekly's freshness."""
        from backend.api.common import data_status, primary_snapshot
        _snap_with_feat(db, "2026-11-09T13:55:00+05:30", "2026-11-17", 8, 0.15)
        old = _snap_with_feat(db, "2026-11-04T13:55:00+05:30", "2026-11-24", 20, 0.14)
        db.add(DailyOHLC(symbol="NIFTY", date="2026-11-06", open=1, high=2, low=1, close=2))
        db.flush()
        now = ist(2026, 11, 9, 14, 0)
        assert data_status(db, "NIFTY", 15, now)["chain_stale"] is False        # feed-level: fresh
        ds = data_status(db, "NIFTY", 15, now, snap=primary_snapshot(db, "NIFTY", "2026-11-24"))
        assert ds["last_ok_snapshot"].id == old.id
        assert ds["chain_stale"] is True and ds["blocked"] is True
        assert ds["chain_market_age_s"] > 3 * 375 * 60                          # > 3 sessions
        assert ds["blocked_reason"].startswith("data stale") and "2026-11-24" in ds["blocked_reason"]


class TestExpiredPosition:
    def test_intrinsic_value_of_iron_fly(self):
        from backend.api.routes.positions import _intrinsic_value
        legs = [
            {"strike": 23900, "opt_type": "CE", "direction": "sell"},
            {"strike": 23900, "opt_type": "PE", "direction": "sell"},
            {"strike": 25050, "opt_type": "CE", "direction": "buy"},
            {"strike": 22750, "opt_type": "PE", "direction": "buy"},
        ]
        assert _intrinsic_value(legs, 24400.0) == 500.0
        assert _intrinsic_value(legs, 23900.0) == 0.0
        assert _intrinsic_value(legs, 26000.0) == 1150.0     # capped by the wing
        assert _intrinsic_value(legs, 22000.0) == 1150.0

    def test_is_expired_only_after_the_close_on_expiry_day(self):
        from backend.api.routes.positions import _is_expired
        assert not _is_expired("2026-11-09", ist(2026, 11, 9, 14, 0))
        assert _is_expired("2026-11-09", ist(2026, 11, 9, 15, 31))
        assert _is_expired("2026-09-29", ist(2026, 11, 9, 10, 0))
        assert not _is_expired("2026-11-17", ist(2026, 11, 9, 16, 0))
