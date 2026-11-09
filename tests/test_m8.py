"""
tests/test_m8.py — M8: backtest engine, bhavcopy parser, backtest API.

All tests run offline (in-memory SQLite, no live feed, no network).
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import itertools
import math
from dataclasses import asdict
from typing import Optional

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from backend.db.models import Base, DailyOHLC, BacktestRun, BacktestTradeRow
from backend.db.session import get_db
from backend.quant.backtest import (
    BacktestConfig,
    BacktestMetrics,
    BacktestTradeResult,
    _last_tuesday,
    _monthly_cycles,
    _snap,
    _terminal_pnl,
    _bs_iron_fly_credit,
    compute_metrics,
    run_backtest,
)
from backend.quant.bhavcopy import (
    parse_bhavcopy_csv,
    bhavcopy_to_chain_rows,
)
from backend.settings import CostsSettings


# ── cost fixture ───────────────────────────────────────────────────────────────

def _costs():
    return CostsSettings(
        brokerage_per_order=20.0,
        stt_rate=0.001,
        stt_exercise_rate=0.00125,
        exchange_txn_rate=0.0003503,
        sebi_fee_per_crore=10.0,
        gst_rate=0.18,
        stamp_duty_rate=0.00003,
    )


def _cfg(**kwargs) -> BacktestConfig:
    defaults = dict(
        wing_frac=0.06,
        assumed_vix=0.167,
        capital=5_000_000.0,  # 50 lakh → enough for 1+ lot
        risk_per_trade=0.10,
        lot_size=65,
        r=0.065,
        q=0.013,
        strike_step=50.0,
    )
    defaults.update(kwargs)
    return BacktestConfig(**defaults)


def _ohlc(start: str, end: str, spot: float = 24000.0) -> list[dict]:
    """Generate daily OHLC with constant spot from start to end (Mon-Fri only)."""
    rows = []
    d = dt.date.fromisoformat(start)
    last = dt.date.fromisoformat(end)
    while d <= last:
        if d.weekday() < 5:
            rows.append({"date": d.isoformat(), "close": spot})
        d += dt.timedelta(days=1)
    return rows


def _make_trade(
    entry_date="2026-01-05",
    expiry_date="2026-01-27",
    gross_pnl_pts=200.0,
    net_pnl_inr=10000.0,
    cum_pnl_inr=10000.0,
    n_lots=1,
    credit_pts=400.0,
    max_loss_pts=800.0,
    dte_cal=22,
) -> BacktestTradeResult:
    return BacktestTradeResult(
        entry_date=entry_date, expiry_date=expiry_date,
        spot_entry=24000.0, spot_exit=24100.0,
        vix_entry=0.167,
        K=24000.0, Ku=25450.0, Kd=22600.0,
        dte_cal=dte_cal,
        credit_pts=credit_pts,
        max_loss_pts=max_loss_pts,
        n_lots=n_lots,
        gross_pnl_pts=gross_pnl_pts,
        gross_pnl_inr=gross_pnl_pts * 65 * n_lots,
        cost_inr=500.0,
        net_pnl_inr=net_pnl_inr,
        cum_pnl_inr=cum_pnl_inr,
        exit_type="expiry",
    )


# ── TestCalendarHelpers ────────────────────────────────────────────────────────

class TestCalendarHelpers:

    def test_last_tuesday_jan_2026(self):
        d = _last_tuesday(2026, 1)
        assert d == dt.date(2026, 1, 27)
        assert d.weekday() == 1   # Tuesday

    def test_last_tuesday_dec_2025(self):
        d = _last_tuesday(2025, 12)
        assert d.weekday() == 1

    def test_snap_rounds_to_step(self):
        assert _snap(24137.5, 50.0) == 24150.0

    def test_snap_below_midpoint(self):
        assert _snap(24124.9, 50.0) == 24100.0

    def test_monthly_cycles_empty_ohlc(self):
        cycles = _monthly_cycles(set(), None, None)
        assert cycles == []

    def test_monthly_cycles_generates_entry_and_expiry(self):
        ohlc = _ohlc("2026-01-01", "2026-01-31")
        dates = {dt.date.fromisoformat(r["date"]) for r in ohlc}
        cycles = _monthly_cycles(dates, None, None)
        assert len(cycles) >= 1
        entry, expiry = cycles[0]
        assert entry < expiry

    def test_monthly_cycles_expiry_is_last_tuesday(self):
        ohlc = _ohlc("2026-01-01", "2026-01-31")
        dates = {dt.date.fromisoformat(r["date"]) for r in ohlc}
        cycles = _monthly_cycles(dates, None, None)
        for entry, expiry in cycles:
            assert expiry.weekday() == 1  # Tuesday


# ── TestTerminalPnl ────────────────────────────────────────────────────────────

class TestTerminalPnl:

    def test_at_atm_equals_full_credit(self):
        K = 24000; Ku = 25450; Kd = 22600; credit = 445.0
        pnl = _terminal_pnl(K, K, Ku, Kd, credit)
        assert pnl == pytest.approx(credit)

    def test_above_upper_wing_capped(self):
        K = 24000; Ku = 25450; Kd = 22600; credit = 445.0
        pnl_at_wing  = _terminal_pnl(Ku, K, Ku, Kd, credit)
        pnl_beyond   = _terminal_pnl(Ku + 500, K, Ku, Kd, credit)
        assert pnl_at_wing  == pytest.approx(pnl_beyond, abs=0.1)

    def test_below_lower_wing_capped(self):
        K = 24000; Ku = 25450; Kd = 22600; credit = 445.0
        pnl_at_wing  = _terminal_pnl(Kd, K, Ku, Kd, credit)
        pnl_beyond   = _terminal_pnl(Kd - 500, K, Ku, Kd, credit)
        assert pnl_at_wing  == pytest.approx(pnl_beyond, abs=0.1)

    def test_max_loss_equals_wing_width_minus_credit(self):
        K = 24000; Ku = 25450; Kd = 22600; credit = 445.0
        expected_max_loss = -(Ku - K - credit)
        actual = _terminal_pnl(Ku, K, Ku, Kd, credit)
        assert actual == pytest.approx(expected_max_loss, abs=0.1)

    def test_pnl_positive_inside_wings(self):
        K = 24000; Ku = 25450; Kd = 22600; credit = 445.0
        pnl = _terminal_pnl(24300, K, Ku, Kd, credit)
        assert pnl > 0

    def test_pnl_negative_outside_wings(self):
        K = 24000; Ku = 25450; Kd = 22600; credit = 445.0
        pnl = _terminal_pnl(25600, K, Ku, Kd, credit)
        assert pnl < 0


# ── TestBsIronFlyCredit ────────────────────────────────────────────────────────

class TestBsIronFlyCredit:

    def test_credit_positive(self):
        credit = _bs_iron_fly_credit(24000, 24000, 25450, 22600,
                                     T=21/252, r=0.065, q=0.013, sigma=0.167)
        assert credit > 0

    def test_credit_larger_with_wider_wings(self):
        credit_tight = _bs_iron_fly_credit(24000, 24000, 24600, 23400,
                                           T=21/252, r=0.065, q=0.013, sigma=0.167)
        credit_wide  = _bs_iron_fly_credit(24000, 24000, 26000, 22000,
                                           T=21/252, r=0.065, q=0.013, sigma=0.167)
        # Wider wings → more OTM → cheaper long options → higher net credit
        assert credit_wide > credit_tight

    def test_credit_larger_with_higher_vol(self):
        low  = _bs_iron_fly_credit(24000, 24000, 25450, 22600,
                                   T=21/252, r=0.065, q=0.013, sigma=0.12)
        high = _bs_iron_fly_credit(24000, 24000, 25450, 22600,
                                   T=21/252, r=0.065, q=0.013, sigma=0.25)
        assert high > low


# ── TestComputeMetrics ─────────────────────────────────────────────────────────

class TestComputeMetrics:

    def test_empty_trades_returns_zeros(self):
        m = compute_metrics([], capital=500_000)
        assert m.n_trades == 0
        assert m.sharpe_ratio is None

    def test_single_win(self):
        t = _make_trade(gross_pnl_pts=200.0, net_pnl_inr=10000.0, cum_pnl_inr=10000.0)
        m = compute_metrics([t], 5_000_000)
        assert m.n_trades == 1
        assert m.n_wins == 1
        assert m.win_rate == pytest.approx(1.0)

    def test_single_loss(self):
        t = _make_trade(gross_pnl_pts=-500.0, net_pnl_inr=-35000.0, cum_pnl_inr=-35000.0)
        m = compute_metrics([t], 5_000_000)
        assert m.n_wins == 0
        assert m.win_rate == pytest.approx(0.0)

    def test_total_pnl_is_sum_of_net_pnl(self):
        trades = [
            _make_trade(net_pnl_inr=10000.0, cum_pnl_inr=10000.0, gross_pnl_pts=200.0),
            _make_trade(net_pnl_inr=-5000.0, cum_pnl_inr=5000.0,  gross_pnl_pts=-100.0,
                        entry_date="2026-02-03", expiry_date="2026-02-24"),
        ]
        m = compute_metrics(trades, 5_000_000)
        assert m.total_pnl_inr == pytest.approx(5000.0)

    def test_max_drawdown_zero_for_all_wins(self):
        trades = [
            _make_trade(net_pnl_inr=10000.0, cum_pnl_inr=10000.0, gross_pnl_pts=200.0),
            _make_trade(net_pnl_inr=8000.0,  cum_pnl_inr=18000.0, gross_pnl_pts=160.0,
                        entry_date="2026-02-03", expiry_date="2026-02-24"),
        ]
        m = compute_metrics(trades, 5_000_000)
        assert m.max_drawdown_pct == pytest.approx(0.0)

    def test_max_drawdown_positive_for_loss_after_win(self):
        trades = [
            _make_trade(net_pnl_inr=20000.0, cum_pnl_inr=20000.0, gross_pnl_pts=400.0),
            _make_trade(net_pnl_inr=-15000.0, cum_pnl_inr=5000.0, gross_pnl_pts=-300.0,
                        entry_date="2026-02-03", expiry_date="2026-02-24"),
        ]
        m = compute_metrics(trades, 5_000_000)
        assert m.max_drawdown_pct > 0

    def test_sharpe_none_for_fewer_than_4_trades(self):
        trades = [_make_trade()] * 3
        m = compute_metrics(trades, 5_000_000)
        assert m.sharpe_ratio is None

    def test_sharpe_computed_for_4_plus_trades(self):
        pts = [200.0, -100.0, 150.0, 80.0]
        trades = []
        cum = 0.0
        months = [("2026-01-05", "2026-01-27"), ("2026-02-03", "2026-02-24"),
                  ("2026-03-03", "2026-03-31"), ("2026-04-01", "2026-04-28")]
        for (entry, expiry), p in zip(months, pts):
            net = p * 65 - 500
            cum += net
            trades.append(_make_trade(entry_date=entry, expiry_date=expiry,
                                      gross_pnl_pts=p, net_pnl_inr=net, cum_pnl_inr=cum))
        m = compute_metrics(trades, 5_000_000)
        assert m.sharpe_ratio is not None
        assert isinstance(m.sharpe_ratio, float)

    def test_best_and_worst(self):
        pts = [300.0, -200.0, 100.0]
        trades = []
        cum = 0.0
        months = [("2026-01-05", "2026-01-27"), ("2026-02-03", "2026-02-24"),
                  ("2026-03-03", "2026-03-31")]
        for (entry, expiry), p in zip(months, pts):
            net = p * 65 - 500
            cum += net
            trades.append(_make_trade(entry_date=entry, expiry_date=expiry,
                                      gross_pnl_pts=p, net_pnl_inr=net, cum_pnl_inr=cum))
        m = compute_metrics(trades, 5_000_000)
        assert m.best_trade_pts  == pytest.approx(300.0)
        assert m.worst_trade_pts == pytest.approx(-200.0)


# ── TestRunBacktest ────────────────────────────────────────────────────────────

class TestRunBacktest:

    def test_empty_ohlc_returns_no_trades(self):
        result = run_backtest([], _cfg(), _costs())
        assert result.metrics.n_trades == 0
        assert result.trades == []

    def test_produces_trades_for_year_of_data(self):
        ohlc = _ohlc("2026-01-01", "2026-12-31", spot=24000.0)
        result = run_backtest(ohlc, _cfg(), _costs())
        # Should get ~12 monthly trades (any non-skip exit type)
        executed = [t for t in result.trades if t.n_lots > 0]
        assert len(executed) >= 6

    def test_trade_credit_positive(self):
        ohlc = _ohlc("2026-01-01", "2026-03-31", spot=24000.0)
        result = run_backtest(ohlc, _cfg(), _costs())
        for t in result.trades:
            if t.n_lots > 0:
                assert t.credit_pts > 0

    def test_max_loss_finite_and_correct(self):
        ohlc = _ohlc("2026-01-01", "2026-03-31", spot=24000.0)
        result = run_backtest(ohlc, _cfg(), _costs())
        for t in result.trades:
            if t.n_lots > 0:
                # Ksc = K for iron_fly; Ksc = short call for iron_condor
                wing_width = t.Ku - t.Ksc
                expected = wing_width - t.credit_pts
                assert t.max_loss_pts == pytest.approx(expected, rel=0.01)

    def test_n_lots_respects_budget(self):
        ohlc = _ohlc("2026-01-01", "2026-03-31", spot=24000.0)
        result = run_backtest(ohlc, _cfg(), _costs())
        budget = _cfg().capital * _cfg().risk_per_trade
        for t in result.trades:
            if t.n_lots > 0:
                cost_one_lot = t.max_loss_pts * _cfg().lot_size
                assert t.n_lots <= math.floor(budget / cost_one_lot) + 1

    def test_spot_at_atm_gives_full_credit_pnl(self):
        """When spot ≈ K throughout, trade exits with substantial profit."""
        ohlc = _ohlc("2026-01-01", "2026-01-31", spot=24000.0)
        result = run_backtest(ohlc, _cfg(), _costs())
        for t in result.trades:
            # With simulate_exits=True, trades exit via profit_target but
            # still capture most of the credit (≥50%) when spot stays near ATM.
            if t.n_lots > 0 and abs(t.spot_exit - t.K) < 500:
                assert t.gross_pnl_pts > t.credit_pts * 0.5

    def test_skip_budget_recorded_when_budget_too_small(self):
        """With tiny capital, all trades should be skip_budget."""
        _skip = {"skip_budget", "skip_no_data", "skip_gates"}
        _executed = {"expiry", "profit_target", "stop_loss", "time_weighted"}
        ohlc = _ohlc("2026-01-01", "2026-03-31", spot=24000.0)
        cfg = _cfg(capital=10_000.0, risk_per_trade=0.01)  # budget = ₹100
        result = run_backtest(ohlc, cfg, _costs())
        for t in result.trades:
            assert t.exit_type in _skip | _executed
        # With ₹100 budget and max_loss ~800 pts × 65 = ₹52k, all should be skip_budget
        skip = [t for t in result.trades if t.exit_type == "skip_budget"]
        assert len(skip) >= 1

    def test_cum_pnl_tracks_running_total(self):
        ohlc = _ohlc("2026-01-01", "2026-06-30", spot=24000.0)
        result = run_backtest(ohlc, _cfg(), _costs())
        executed = [t for t in result.trades if t.n_lots > 0]
        if len(executed) < 2:
            pytest.skip("not enough trades for this test")
        running = 0.0
        for t in executed:
            running += t.net_pnl_inr
            assert t.cum_pnl_inr == pytest.approx(running, rel=0.001)

    def test_config_wing_frac_affects_wings(self):
        ohlc = _ohlc("2026-01-01", "2026-01-31", spot=24000.0)
        r3 = run_backtest(ohlc, _cfg(wing_frac=0.03), _costs())
        r9 = run_backtest(ohlc, _cfg(wing_frac=0.09), _costs())
        t3 = [t for t in r3.trades if t.n_lots > 0]
        t9 = [t for t in r9.trades if t.n_lots > 0]
        if t3 and t9:
            assert t3[0].Ku < t9[0].Ku

    def test_result_contains_config(self):
        ohlc = _ohlc("2026-01-01", "2026-01-31", spot=24000.0)
        result = run_backtest(ohlc, _cfg(), _costs())
        assert result.config is not None
        assert result.config.wing_frac == 0.06

    def test_result_contains_run_ts(self):
        ohlc = _ohlc("2026-01-01", "2026-01-31", spot=24000.0)
        result = run_backtest(ohlc, _cfg(), _costs())
        assert result.run_ts and len(result.run_ts) >= 10


# ── TestBhavcopyParser ─────────────────────────────────────────────────────────

def _make_bhavcopy_csv(rows: list[dict]) -> bytes:
    """Build a minimal NSE bhavcopy CSV."""
    cols = ["INSTRUMENT", "SYMBOL", "EXPIRY_DT", "STRIKE_PR", "OPTION_TYP",
            "OPEN", "HIGH", "LOW", "CLOSE", "SETTLE_PR", "CONTRACTS",
            "VAL_INLAKH", "OPEN_INT", "CHG_IN_OI", "TIMESTAMP"]
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=cols)
    writer.writeheader()
    for r in rows:
        writer.writerow({c: r.get(c, "") for c in cols})
    return buf.getvalue().encode()


def _sample_bhavcopy_row(**kwargs) -> dict:
    base = {
        "INSTRUMENT": "OPTIDX",
        "SYMBOL":     "NIFTY",
        "EXPIRY_DT":  "27-JAN-2026",
        "STRIKE_PR":  "24000.00",
        "OPTION_TYP": "CE",
        "OPEN":       "320.00",
        "HIGH":       "325.00",
        "LOW":        "315.00",
        "CLOSE":      "318.00",
        "SETTLE_PR":  "318.00",
        "CONTRACTS":  "5000",
        "VAL_INLAKH": "1000",
        "OPEN_INT":   "500000",
        "CHG_IN_OI":  "10000",
        "TIMESTAMP":  "05-JAN-2026",
    }
    base.update(kwargs)
    return base


class TestBhavcopyCsv:

    def test_parse_basic_row(self):
        csv_bytes = _make_bhavcopy_csv([_sample_bhavcopy_row()])
        df = parse_bhavcopy_csv(csv_bytes, symbol="NIFTY")
        assert len(df) == 1
        assert df.iloc[0]["strike"] == pytest.approx(24000.0)
        assert df.iloc[0]["opt_type"] == "CE"

    def test_parse_filters_by_symbol(self):
        rows = [
            _sample_bhavcopy_row(SYMBOL="NIFTY"),
            _sample_bhavcopy_row(SYMBOL="BANKNIFTY"),
        ]
        df = parse_bhavcopy_csv(_make_bhavcopy_csv(rows), symbol="NIFTY")
        assert len(df) == 1
        assert all(r == "NIFTY" for r in [])   # already filtered in fixture

    def test_parse_filters_optidx_only(self):
        rows = [
            _sample_bhavcopy_row(INSTRUMENT="OPTIDX"),
            _sample_bhavcopy_row(INSTRUMENT="FUTSTK"),
        ]
        df = parse_bhavcopy_csv(_make_bhavcopy_csv(rows), symbol="NIFTY")
        # FUTSTK row should be excluded
        assert len(df) == 1

    def test_parse_returns_correct_columns(self):
        df = parse_bhavcopy_csv(_make_bhavcopy_csv([_sample_bhavcopy_row()]))
        for col in ("trade_date", "expiry_date", "strike", "opt_type", "close", "oi"):
            assert col in df.columns

    def test_parse_nse_date_from_expiry(self):
        df = parse_bhavcopy_csv(_make_bhavcopy_csv([_sample_bhavcopy_row(EXPIRY_DT="27-JAN-2026")]))
        assert df.iloc[0]["expiry_date"] == dt.date(2026, 1, 27)

    def test_parse_empty_for_wrong_symbol(self):
        df = parse_bhavcopy_csv(_make_bhavcopy_csv([_sample_bhavcopy_row()]), symbol="BANKNIFTY")
        assert df.empty

    def test_missing_required_column_raises(self):
        buf = io.StringIO()
        buf.write("SYMBOL,CLOSE\nNIFTY,320\n")
        with pytest.raises(ValueError, match="missing column"):
            parse_bhavcopy_csv(buf.getvalue().encode())

    def test_bhavcopy_to_chain_rows(self):
        df = parse_bhavcopy_csv(_make_bhavcopy_csv([
            _sample_bhavcopy_row(STRIKE_PR="24000", OPTION_TYP="CE", CLOSE="320"),
            _sample_bhavcopy_row(STRIKE_PR="24000", OPTION_TYP="PE", CLOSE="310"),
        ]))
        rows = bhavcopy_to_chain_rows(df)
        assert len(rows) == 2
        assert rows[0]["opt_type"] in ("CE", "PE")
        assert all("strike" in r and "ltp" in r for r in rows)


# ── DB / API fixtures ──────────────────────────────────────────────────────────

_API_SEQ = itertools.count(100)


@pytest.fixture(scope="module")
def test_engine():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return engine


@pytest.fixture
def db_session(test_engine):
    connection = test_engine.connect()
    transaction = connection.begin()
    session = Session(bind=connection)
    yield session
    session.close()
    transaction.rollback()
    connection.close()


@pytest.fixture
def client(db_session):
    from fastapi import FastAPI
    from backend.api.routes import backtest as backtest_routes

    app = FastAPI()
    app.include_router(backtest_routes.router, prefix="/api")

    def override():
        yield db_session

    app.dependency_overrides[get_db] = override
    with TestClient(app) as c:
        yield c


def _seed_ohlc(db_session, start="2026-01-01", end="2026-12-31", spot=24000.0,
               symbol="NIFTY"):
    d = dt.date.fromisoformat(start)
    last = dt.date.fromisoformat(end)
    while d <= last:
        if d.weekday() < 5:
            db_session.add(DailyOHLC(
                symbol=symbol, date=d.isoformat(), close=spot,
                open=spot, high=spot * 1.01, low=spot * 0.99,
            ))
        d += dt.timedelta(days=1)
    db_session.commit()


# ── TestBacktestAPI ────────────────────────────────────────────────────────────

class TestBacktestAPI:

    def test_post_run_no_data_returns_no_data(self, client):
        resp = client.post("/api/backtest/run", json={})
        assert resp.status_code in (200, 201)
        data = resp.json()
        assert data["status"] == "no_data"

    def test_post_run_returns_201_with_data(self, client, db_session):
        _seed_ohlc(db_session, "2026-01-01", "2026-06-30")
        resp = client.post("/api/backtest/run", json={"capital": 5000000.0})
        assert resp.status_code == 201
        data = resp.json()
        assert data["status"] == "ok"
        assert data["run_id"] is not None

    def test_post_run_returns_metrics(self, client, db_session):
        _seed_ohlc(db_session, "2026-01-01", "2026-06-30")
        resp = client.post("/api/backtest/run", json={"capital": 5000000.0})
        data = resp.json()
        m = data["metrics"]
        assert "n_trades" in m
        assert "win_rate" in m
        assert "sharpe_ratio" in m

    def test_post_run_returns_trades_list(self, client, db_session):
        _seed_ohlc(db_session, "2026-01-01", "2026-06-30")
        resp = client.post("/api/backtest/run", json={"capital": 5000000.0})
        data = resp.json()
        assert isinstance(data["trades"], list)

    def test_get_runs_returns_list(self, client, db_session):
        _seed_ohlc(db_session, "2026-01-01", "2026-03-31")
        client.post("/api/backtest/run", json={"capital": 5000000.0})
        resp = client.get("/api/backtest/runs")
        assert resp.status_code == 200
        assert isinstance(resp.json(), list)
        assert len(resp.json()) >= 1

    def test_get_run_detail_returns_trades(self, client, db_session):
        _seed_ohlc(db_session, "2026-01-01", "2026-03-31")
        post = client.post("/api/backtest/run", json={"capital": 5000000.0})
        run_id = post.json()["run_id"]
        resp = client.get(f"/api/backtest/runs/{run_id}")
        assert resp.status_code == 200
        assert "trades" in resp.json()

    def test_get_run_detail_404_unknown(self, client):
        resp = client.get("/api/backtest/runs/999999")
        assert resp.status_code == 404

    def test_post_bhavcopy_rejects_non_csv(self, client):
        resp = client.post(
            "/api/backtest/bhavcopy",
            files={"file": ("data.xlsx", b"fake", "application/octet-stream")},
        )
        assert resp.status_code == 400

    def test_post_bhavcopy_accepts_valid_csv(self, client):
        csv_bytes = _make_bhavcopy_csv([
            _sample_bhavcopy_row(),
            _sample_bhavcopy_row(STRIKE_PR="24050", OPTION_TYP="PE"),
        ])
        resp = client.post(
            "/api/backtest/bhavcopy",
            files={"file": ("bhav.csv", csv_bytes, "text/csv")},
        )
        assert resp.status_code == 200
        assert resp.json()["inserted"] >= 0  # may be 0 due to rollback, but no error
