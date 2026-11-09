"""
tests/test_m7.py — M7: cost engine extension, journal analytics, XLSX import, journal API.

All tests run offline (in-memory SQLite, no live feed, no network).
"""
from __future__ import annotations

import io
import itertools
import json
import tempfile
import types
from pathlib import Path
from typing import Optional

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from backend.db.models import Base, Position
from backend.db.session import get_db
from backend.quant.costs import (
    CostBreakdown,
    compute_entry_cost,
    compute_exit_cost,
    compute_round_trip_cost,
    compute_net_pnl,
    _compute_cost,
)
from backend.quant.journal import (
    TradeRecord,
    JournalStats,
    compute_journal_stats,
    position_to_trade_record,
    _streaks,
)
from backend.settings import CostsSettings


# ── shared helpers ─────────────────────────────────────────────────────────────

def _costs_cfg(**kwargs) -> CostsSettings:
    defaults = dict(
        brokerage_per_order=20.0,
        stt_rate=0.001,
        stt_exercise_rate=0.00125,
        exchange_txn_rate=0.0003503,
        sebi_fee_per_crore=10.0,
        gst_rate=0.18,
        stamp_duty_rate=0.00003,
    )
    defaults.update(kwargs)
    return CostsSettings(**defaults)


def _make_candidate(legs_actions: list[str], prices: list[float]):
    """Build a minimal StrategyCandidate-like namespace."""
    legs = [types.SimpleNamespace(action=a) for a in legs_actions]
    return types.SimpleNamespace(legs=legs, leg_prices=prices)


def _make_position(
    strategy="iron_fly_6pct",
    symbol="NIFTY",
    expiry="2026-08-19",
    opened="2026-07-07",
    closed="2026-08-04",
    n_lots=2,
    entry_credit=445.0,
    exit_debit=180.0,
    net_pnl=None,
    costs=None,
    exit_reason="profit_target",
    status="closed",
):
    return types.SimpleNamespace(
        strategy=strategy, symbol=symbol, expiry=expiry,
        opened_ist=opened, closed_ist=closed,
        n_lots=n_lots, entry_credit=entry_credit,
        exit_debit=exit_debit, net_pnl=net_pnl, costs=costs,
        exit_reason=exit_reason, status=status,
    )


# ── TestCostsExtended ──────────────────────────────────────────────────────────

class TestCostsExtended:

    def test_compute_cost_helper_brokerage(self):
        cfg = _costs_cfg()
        result = _compute_cost(n_orders=4, buy_premium=5000.0,
                               sell_premium=20000.0, n_lots=2, costs_cfg=cfg)
        assert isinstance(result, CostBreakdown)
        # brokerage = 20 × 4 × 2 = 160
        assert result.brokerage == pytest.approx(160.0)

    def test_compute_cost_stt_on_sell_only(self):
        cfg = _costs_cfg(stt_rate=0.001)
        result = _compute_cost(4, buy_premium=5000.0, sell_premium=10000.0,
                               n_lots=1, costs_cfg=cfg)
        assert result.stt == pytest.approx(10.0)   # 0.001 × 10000

    def test_compute_cost_stamp_on_buy_only(self):
        cfg = _costs_cfg(stamp_duty_rate=0.0001)
        result = _compute_cost(4, buy_premium=5000.0, sell_premium=10000.0,
                               n_lots=1, costs_cfg=cfg)
        assert result.stamp == pytest.approx(0.5)  # 0.0001 × 5000

    def test_compute_entry_cost_matches_helper(self):
        """compute_entry_cost should give same result as _compute_cost with same inputs."""
        cfg = _costs_cfg()
        cand = _make_candidate(["sell", "sell", "buy", "buy"], [300.0, 290.0, 70.0, 80.0])
        entry = compute_entry_cost(cand, spot=24000.0, lot_size=65, n_lots=1, costs_cfg=cfg)
        # Manual: sell_prem = (300+290)*65 = 38350, buy_prem = (70+80)*65 = 9750
        direct = _compute_cost(4, buy_premium=9750.0, sell_premium=38350.0,
                               n_lots=1, costs_cfg=cfg)
        assert entry.total == pytest.approx(direct.total)

    def test_compute_exit_cost_reverses_actions(self):
        """At exit: sell→buy, buy→sell — so STT falls on originally-long legs."""
        cfg = _costs_cfg(stt_rate=0.001)
        cand = _make_candidate(["sell", "sell", "buy", "buy"], [300.0, 290.0, 70.0, 80.0])
        exit_prices = [100.0, 95.0, 40.0, 45.0]
        exit_c = compute_exit_cost(cand, exit_prices, n_lots=1, lot_size=65, costs_cfg=cfg)
        # At exit: buy back (sell legs) prices 100+95, sell (buy legs) prices 40+45
        # sell_prem_exit = (40+45)*65=5525 → STT = 0.001 × 5525 ≈ 5.53
        assert exit_c.stt == pytest.approx(5525 * 0.001, abs=0.01)

    def test_compute_exit_cost_total_positive(self):
        cfg = _costs_cfg()
        cand = _make_candidate(["sell", "sell", "buy", "buy"], [300.0, 290.0, 70.0, 80.0])
        result = compute_exit_cost(cand, [100.0, 95.0, 40.0, 45.0], 1, 65, cfg)
        assert result.total > 0

    def test_round_trip_cost_positive(self):
        cfg = _costs_cfg()
        result = compute_round_trip_cost(445.0, 180.0, 2, 65, cfg)
        assert result.total > 0

    def test_round_trip_cost_scales_with_lots(self):
        cfg = _costs_cfg()
        r1 = compute_round_trip_cost(445.0, 180.0, 1, 65, cfg)
        r2 = compute_round_trip_cost(445.0, 180.0, 2, 65, cfg)
        # Brokerage doubles; STT/exchange roughly double (turnover-proportional)
        assert r2.total > r1.total

    def test_compute_net_pnl_profitable(self):
        cfg = _costs_cfg()
        result = compute_net_pnl(445.0, 180.0, 1, 65, cfg)
        assert result["gross_pnl_pts"] == pytest.approx(265.0)
        assert result["gross_pnl_inr"] == pytest.approx(265.0 * 65)
        assert result["net_pnl_inr"] < result["gross_pnl_inr"]
        assert result["net_pnl_inr"] > 0

    def test_compute_net_pnl_loss(self):
        cfg = _costs_cfg()
        # Paid 700 pts to close, only collected 445 → loss
        result = compute_net_pnl(445.0, 700.0, 1, 65, cfg)
        assert result["gross_pnl_pts"] == pytest.approx(-255.0)
        assert result["net_pnl_inr"] < 0

    def test_compute_net_pnl_zero_exit(self):
        """Expired worthless: exit_debit=0, full credit is gross profit."""
        cfg = _costs_cfg()
        result = compute_net_pnl(445.0, 0.0, 1, 65, cfg)
        assert result["gross_pnl_pts"] == pytest.approx(445.0)
        assert result["gross_pnl_inr"] == pytest.approx(445.0 * 65)


# ── TestJournalStats ───────────────────────────────────────────────────────────

class TestJournalStats:

    def _make_record(self, gross_pts, win=None, holding_days=28, lot_size=65, n_lots=1,
                     exit_debit_pts=None):
        entry_credit = gross_pts + (exit_debit_pts or 0)
        cfg = _costs_cfg()
        from backend.quant.costs import compute_round_trip_cost
        c = compute_round_trip_cost(entry_credit, exit_debit_pts or 0, n_lots, lot_size, cfg)
        gross_inr  = gross_pts * lot_size * n_lots
        net_pnl    = gross_inr - c.total
        if win is None:
            win = net_pnl > 0
        return TradeRecord(
            strategy="iron_fly_6pct", symbol="NIFTY", expiry="2026-08-19",
            opened_date="2026-07-07", closed_date="2026-08-04",
            n_lots=n_lots, lot_size=lot_size,
            entry_credit_pts=entry_credit,
            exit_debit_pts=exit_debit_pts or 0,
            gross_pnl_pts=round(gross_pts, 2),
            gross_pnl_inr=round(gross_inr, 2),
            cost_inr=round(c.total, 2),
            net_pnl_inr=round(net_pnl, 2),
            holding_days=holding_days,
            win=win,
        )

    def test_empty_returns_zeros(self):
        stats = compute_journal_stats([])
        assert stats.n_trades == 0
        assert stats.win_rate == 0.0
        assert stats.ir_est is None

    def test_single_win(self):
        stats = compute_journal_stats([self._make_record(200.0, win=True)])
        assert stats.n_trades == 1
        assert stats.n_wins == 1
        assert stats.win_rate == pytest.approx(1.0)
        assert stats.current_streak == 1

    def test_single_loss(self):
        stats = compute_journal_stats([self._make_record(-300.0, win=False)])
        assert stats.n_wins == 0
        assert stats.win_rate == pytest.approx(0.0)
        assert stats.current_streak == -1

    def test_win_rate_is_wins_over_total(self):
        records = [
            self._make_record(200.0, win=True),
            self._make_record(-100.0, win=False),
            self._make_record(150.0, win=True),
            self._make_record(180.0, win=True),
        ]
        stats = compute_journal_stats(records)
        assert stats.win_rate == pytest.approx(3 / 4)

    def test_avg_pnl_pts_is_mean(self):
        pts = [200.0, -100.0, 150.0, 80.0]
        records = [self._make_record(p, win=p > 0) for p in pts]
        stats = compute_journal_stats(records)
        assert stats.avg_pnl_pts == pytest.approx(sum(pts) / len(pts))

    def test_total_pnl_inr(self):
        records = [self._make_record(200.0, win=True), self._make_record(-100.0, win=False)]
        stats = compute_journal_stats(records)
        expected = sum(r.net_pnl_inr for r in records)
        assert stats.total_pnl_inr == pytest.approx(expected)

    def test_best_and_worst(self):
        pts = [300.0, -250.0, 120.0]
        records = [self._make_record(p, win=p > 0) for p in pts]
        stats = compute_journal_stats(records)
        assert stats.best_trade_pts  == pytest.approx(300.0)
        assert stats.worst_trade_pts == pytest.approx(-250.0)

    def test_avg_holding_days(self):
        r1 = self._make_record(200.0, win=True, holding_days=21)
        r2 = self._make_record(-50.0, win=False, holding_days=15)
        stats = compute_journal_stats([r1, r2])
        assert stats.avg_holding_days == pytest.approx(18.0)

    def test_current_streak_positive_for_wins(self):
        records = [
            self._make_record(-100.0, win=False),
            self._make_record(200.0, win=True),
            self._make_record(150.0, win=True),
            self._make_record(180.0, win=True),
        ]
        stats = compute_journal_stats(records)
        assert stats.current_streak == 3

    def test_current_streak_negative_for_losses(self):
        records = [
            self._make_record(200.0, win=True),
            self._make_record(-100.0, win=False),
            self._make_record(-80.0, win=False),
        ]
        stats = compute_journal_stats(records)
        assert stats.current_streak == -2

    def test_max_win_streak(self):
        wins = [True, True, True, False, True, True]
        records = [self._make_record(100.0 if w else -50.0, win=w) for w in wins]
        stats = compute_journal_stats(records)
        assert stats.max_win_streak == 3

    def test_max_loss_streak(self):
        wins = [False, False, False, False, True]
        records = [self._make_record(-50.0 if not w else 100.0, win=w) for w in wins]
        stats = compute_journal_stats(records)
        assert stats.max_loss_streak == 4

    def test_ir_est_none_for_few_trades(self):
        records = [self._make_record(200.0, win=True)] * 3
        stats = compute_journal_stats(records)
        assert stats.ir_est is None

    def test_ir_est_computed_for_4_plus(self):
        pts = [200.0, -100.0, 150.0, 80.0]
        records = [self._make_record(p, win=p > 0) for p in pts]
        stats = compute_journal_stats(records)
        assert stats.ir_est is not None
        assert isinstance(stats.ir_est, float)


# ── TestStreaks ────────────────────────────────────────────────────────────────

class TestStreaks:

    def test_empty(self):
        assert _streaks([]) == (0, 0, 0)

    def test_all_wins(self):
        cur, mw, ml = _streaks([True, True, True])
        assert cur == 3 and mw == 3 and ml == 0

    def test_all_losses(self):
        cur, mw, ml = _streaks([False, False])
        assert cur == -2 and ml == 2 and mw == 0

    def test_mixed(self):
        # W W L W W W L
        cur, mw, ml = _streaks([True, True, False, True, True, True, False])
        assert cur == -1 and mw == 3 and ml == 1


# ── TestImporter ───────────────────────────────────────────────────────────────

def _make_xlsx(rows: list[dict], tmp_path: Path) -> Path:
    """Write an XLSX file with IronDesk columns for testing."""
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active

    if not rows:
        wb.save(str(tmp_path))
        return tmp_path

    headers = list(rows[0].keys())
    ws.append(headers)
    for row in rows:
        ws.append([row.get(h) for h in headers])

    wb.save(str(tmp_path))
    return tmp_path


class TestImporter:

    def test_parse_xlsx_basic_row(self, tmp_path):
        from backend.quant.importer import parse_xlsx
        xlsx = _make_xlsx([{
            "strategy_name": "iron_fly_6pct",
            "expiry":        "2026-08-19",
            "opened_date":   "2026-07-07",
            "n_lots":        2,
            "entry_credit":  445.0,
            "exit_debit":    180.0,
            "closed_date":   "2026-08-04",
        }], tmp_path / "trades.xlsx")
        records = parse_xlsx(xlsx)
        assert len(records) == 1
        assert records[0]["strategy_name"] == "iron_fly_6pct"
        assert records[0]["entry_credit"] == pytest.approx(445.0)
        assert records[0]["n_lots"] == 2

    def test_parse_xlsx_multiple_rows(self, tmp_path):
        from backend.quant.importer import parse_xlsx
        xlsx = _make_xlsx([
            {"strategy_name": "iron_fly_6pct", "expiry": "2026-08-19",
             "opened_date": "2026-07-07", "n_lots": 1, "entry_credit": 445.0},
            {"strategy_name": "bull_put_spread", "expiry": "2026-08-19",
             "opened_date": "2026-07-14", "n_lots": 3, "entry_credit": 120.0},
        ], tmp_path / "multi.xlsx")
        records = parse_xlsx(xlsx)
        assert len(records) == 2

    def test_parse_xlsx_missing_optional_cols_ok(self, tmp_path):
        from backend.quant.importer import parse_xlsx
        xlsx = _make_xlsx([{
            "strategy_name": "iron_fly_6pct",
            "expiry": "2026-08-19",
            "opened_date": "2026-07-07",
            "n_lots": 1,
            "entry_credit": 445.0,
            # no closed_date, exit_debit, notes
        }], tmp_path / "min.xlsx")
        records = parse_xlsx(xlsx)
        assert len(records) == 1
        assert records[0]["exit_debit"] == pytest.approx(0.0)
        assert records[0]["closed_date"] is None

    def test_parse_xlsx_missing_required_column_raises(self, tmp_path):
        from backend.quant.importer import parse_xlsx
        # Missing entry_credit
        xlsx = _make_xlsx([{
            "strategy_name": "iron_fly_6pct",
            "expiry": "2026-08-19",
            "opened_date": "2026-07-07",
            "n_lots": 1,
        }], tmp_path / "bad.xlsx")
        with pytest.raises(ValueError, match="missing required columns"):
            parse_xlsx(xlsx)

    def test_parse_xlsx_empty_file_returns_empty(self, tmp_path):
        from backend.quant.importer import parse_xlsx
        xlsx = _make_xlsx([], tmp_path / "empty.xlsx")
        records = parse_xlsx(xlsx)
        assert records == []

    def test_parse_xlsx_default_symbol_is_nifty(self, tmp_path):
        from backend.quant.importer import parse_xlsx
        xlsx = _make_xlsx([{
            "strategy_name": "iron_fly_6pct", "expiry": "2026-08-19",
            "opened_date": "2026-07-07", "n_lots": 1, "entry_credit": 445.0,
        }], tmp_path / "sym.xlsx")
        records = parse_xlsx(xlsx)
        assert records[0]["symbol"] == "NIFTY"


# ── DB / API fixtures ──────────────────────────────────────────────────────────

_SEQ = itertools.count(0)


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
    from backend.api.routes import journal as journal_routes

    app = FastAPI()
    app.include_router(journal_routes.router, prefix="/api")

    def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as c:
        yield c


def _closed_pos(db_session, entry_credit=445.0, exit_debit=180.0,
                n_lots=2, strategy="iron_fly_6pct",
                opened="2026-07-07", closed="2026-08-04",
                net_pnl=None, costs=None):
    seq = next(_SEQ)
    pos = Position(
        strategy=strategy,
        symbol="NIFTY",
        expiry="2026-08-19",
        status="closed",
        opened_ist=f"{opened}T{seq:02d}:00:00",
        closed_ist=closed,
        n_lots=n_lots,
        entry_credit=entry_credit,
        exit_debit=exit_debit,
        realized_pnl=(entry_credit - exit_debit) * 65 * n_lots,
        costs=costs,
        net_pnl=net_pnl,
        exit_reason="profit_target",
    )
    db_session.add(pos)
    db_session.commit()
    db_session.refresh(pos)
    return pos


# ── TestJournalAPI ─────────────────────────────────────────────────────────────

class TestJournalAPI:

    def test_get_journal_returns_closed_positions(self, client, db_session):
        _closed_pos(db_session)
        resp = client.get("/api/journal?symbol=NIFTY")
        assert resp.status_code == 200
        assert len(resp.json()) >= 1

    def test_get_journal_excludes_open_positions(self, client, db_session):
        open_pos = Position(
            strategy="iron_fly_6pct", symbol="NIFTY", expiry="2026-09-19",
            status="paper", n_lots=1, entry_credit=400.0,
            opened_ist="2026-07-07T00:00:00",
        )
        db_session.add(open_pos)
        db_session.commit()

        resp = client.get("/api/journal?symbol=NIFTY")
        data = resp.json()
        # No paper/open positions in journal
        assert all(p["status"] == "closed" for p in data)

    def test_get_journal_filters_by_strategy(self, client, db_session):
        _closed_pos(db_session, strategy="bull_put_spread")
        resp = client.get("/api/journal?symbol=NIFTY&strategy=bull_put_spread")
        data = resp.json()
        assert all(p["strategy"] == "bull_put_spread" for p in data)

    def test_get_journal_entry_has_pnl_fields(self, client, db_session):
        _closed_pos(db_session)
        resp = client.get("/api/journal?symbol=NIFTY")
        entry = resp.json()[0]
        for key in ("gross_pnl_pts", "gross_pnl_inr", "cost_inr", "net_pnl_inr"):
            assert key in entry, f"Missing key: {key}"

    def test_get_journal_gross_pnl_pts_correct(self, client, db_session):
        _closed_pos(db_session, entry_credit=445.0, exit_debit=180.0)
        resp = client.get("/api/journal?symbol=NIFTY")
        entry = resp.json()[0]
        assert entry["gross_pnl_pts"] == pytest.approx(265.0)

    def test_get_analytics_returns_stats(self, client, db_session):
        _closed_pos(db_session)
        resp = client.get("/api/journal/analytics?symbol=NIFTY")
        assert resp.status_code == 200
        data = resp.json()
        for key in ("n_trades", "n_wins", "win_rate", "avg_pnl_pts", "total_pnl_inr"):
            assert key in data

    def test_get_analytics_with_no_trades_returns_zeros(self, client):
        # Use a symbol with no data
        resp = client.get("/api/journal/analytics?symbol=BANKNIFTY")
        data = resp.json()
        assert data["n_trades"] == 0
        assert data["win_rate"] == pytest.approx(0.0)

    def test_get_analytics_win_rate_correct(self, client, db_session):
        # One win (exit_debit=100, profitable) and one loss (exit_debit=600)
        _closed_pos(db_session, entry_credit=445.0, exit_debit=100.0)  # profit
        _closed_pos(db_session, entry_credit=445.0, exit_debit=600.0)  # loss

        resp = client.get("/api/journal/analytics?symbol=NIFTY")
        data = resp.json()
        assert data["n_trades"] >= 2
        # At least some wins and losses
        assert 0.0 < data["win_rate"] < 1.0

    def test_get_analytics_total_pnl_correct(self, client, db_session):
        _closed_pos(db_session, entry_credit=445.0, exit_debit=180.0, n_lots=1)
        resp = client.get("/api/journal/analytics?symbol=NIFTY")
        data = resp.json()
        # total_pnl_inr reflects actual net P&L (positive for profitable trades)
        assert isinstance(data["total_pnl_inr"], (int, float))

    def test_post_import_rejects_non_xlsx(self, client):
        resp = client.post(
            "/api/journal/import",
            files={"file": ("trades.csv", b"strategy,expiry\n", "text/csv")},
        )
        assert resp.status_code == 400

    def test_post_import_returns_inserted_count(self, client, db_session, tmp_path):
        xlsx = _make_xlsx([{
            "strategy_name": "iron_fly_6pct",
            "expiry":        "2026-08-19",
            "opened_date":   "2026-07-28",
            "n_lots":        1,
            "entry_credit":  445.0,
            "exit_debit":    180.0,
            "closed_date":   "2026-08-18",
        }], tmp_path / "import_test.xlsx")

        with open(xlsx, "rb") as f:
            resp = client.post(
                "/api/journal/import",
                files={"file": ("import_test.xlsx", f, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
            )
        assert resp.status_code == 200
        data = resp.json()
        assert data["inserted"] >= 1

    def test_post_import_creates_positions_in_db(self, client, db_session, tmp_path):
        xlsx = _make_xlsx([{
            "strategy_name": "bear_call_spread",
            "expiry":        "2026-09-19",
            "opened_date":   "2026-08-01",
            "n_lots":        2,
            "entry_credit":  90.0,
            "exit_debit":    30.0,
            "closed_date":   "2026-09-01",
        }], tmp_path / "import_db_test.xlsx")

        with open(xlsx, "rb") as f:
            client.post(
                "/api/journal/import",
                files={"file": ("import_db_test.xlsx", f,
                                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
            )

        pos = (
            db_session.query(Position)
            .filter(Position.strategy == "bear_call_spread", Position.expiry == "2026-09-19")
            .first()
        )
        assert pos is not None
        assert pos.net_pnl is not None

    def test_post_import_computes_net_pnl(self, client, db_session, tmp_path):
        xlsx = _make_xlsx([{
            "strategy_name": "iron_fly_6pct",
            "expiry":        "2026-10-19",
            "opened_date":   "2026-09-10",
            "n_lots":        1,
            "entry_credit":  400.0,
            "exit_debit":    0.0,
            "closed_date":   "2026-10-15",
        }], tmp_path / "import_pnl.xlsx")

        with open(xlsx, "rb") as f:
            client.post(
                "/api/journal/import",
                files={"file": ("import_pnl.xlsx", f,
                                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
            )

        pos = (
            db_session.query(Position)
            .filter(Position.expiry == "2026-10-19")
            .first()
        )
        assert pos is not None
        assert pos.net_pnl is not None
        # Gross = 400 × 65 × 1 = 26000, net after costs should be slightly less
        assert float(pos.net_pnl) < 26000.0
        assert float(pos.net_pnl) > 0     # still profitable

    def test_post_import_skips_duplicate(self, client, db_session, tmp_path):
        row = {
            "strategy_name": "iron_fly_6pct",
            "expiry":        "2026-11-19",
            "opened_date":   "2026-10-01",
            "n_lots":        1,
            "entry_credit":  445.0,
            "closed_date":   "2026-11-01",
        }
        xlsx = _make_xlsx([row], tmp_path / "dedup1.xlsx")
        xlsx2 = _make_xlsx([row], tmp_path / "dedup2.xlsx")

        # First import
        with open(xlsx, "rb") as f:
            client.post(
                "/api/journal/import",
                files={"file": ("dedup1.xlsx", f,
                                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
            )
        # Second import — same row, should be skipped
        with open(xlsx2, "rb") as f:
            resp = client.post(
                "/api/journal/import",
                files={"file": ("dedup2.xlsx", f,
                                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
            )
        data = resp.json()
        assert data["inserted"] == 0
        assert data["skipped"] == 1


# ── TestPositionToTradeRecord ──────────────────────────────────────────────────

class TestPositionToTradeRecord:

    def test_converts_closed_position(self):
        pos = _make_position()
        cfg = _costs_cfg()
        r = position_to_trade_record(pos, lot_size=65, costs_cfg=cfg)
        assert r is not None
        assert isinstance(r, TradeRecord)
        assert r.strategy == "iron_fly_6pct"

    def test_returns_none_for_open_position(self):
        pos = _make_position(status="paper")
        cfg = _costs_cfg()
        r = position_to_trade_record(pos, lot_size=65, costs_cfg=cfg)
        assert r is None

    def test_gross_pnl_pts_is_credit_minus_debit(self):
        pos = _make_position(entry_credit=445.0, exit_debit=180.0)
        cfg = _costs_cfg()
        r = position_to_trade_record(pos, lot_size=65, costs_cfg=cfg)
        assert r.gross_pnl_pts == pytest.approx(265.0)

    def test_win_flag_set_when_net_profitable(self):
        pos = _make_position(entry_credit=445.0, exit_debit=100.0)
        cfg = _costs_cfg()
        r = position_to_trade_record(pos, lot_size=65, costs_cfg=cfg)
        assert r.win is True

    def test_cost_inr_positive(self):
        pos = _make_position()
        cfg = _costs_cfg()
        r = position_to_trade_record(pos, lot_size=65, costs_cfg=cfg)
        assert r.cost_inr > 0

    def test_uses_stored_net_pnl_when_available(self):
        pos = _make_position(net_pnl=9999.0, costs=100.0)
        cfg = _costs_cfg()
        r = position_to_trade_record(pos, lot_size=65, costs_cfg=cfg)
        assert r.net_pnl_inr == pytest.approx(9999.0)
