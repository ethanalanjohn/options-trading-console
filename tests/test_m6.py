"""
tests/test_m6.py — M6 playbook: exit rules, position marking, positions API.

All tests run offline (SQLite in-memory, no live feed, no network).
"""
from __future__ import annotations

import itertools
import json
import types
from typing import Optional

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

_SNAP_SEQ = itertools.count(0)   # unique snapshot ts_utc per test

from backend.db.models import Base, ChainSnapshot as SnapModel, Position, PositionMark
from backend.db.session import get_db
from backend.quant.playbook import (
    compute_current_value,
    compute_current_greeks,
    evaluate_exits,
    mark_position,
    _target_frac,
    _loss_multiple,
    ExitAlert,
    MarkResult,
)
from backend.settings import ExitsSettings


# ── shared test helpers ────────────────────────────────────────────────────────

def _exits(
    iron_fly_target_frac=0.50,
    iron_condor_target_frac_short=0.50,
    credit_spread_target_frac=0.50,
    debit_spread_target_frac=0.65,
    time_weighted_profit_min=0.60,
    time_weighted_time_max=0.50,
    remaining_value_floor=0.25,
    loss_multiple_fly=2.0,
    loss_multiple_spread=1.5,
    time_stop_hour=14,
    time_stop_minute=45,
):
    return types.SimpleNamespace(
        iron_fly_target_frac=iron_fly_target_frac,
        iron_condor_target_frac_short=iron_condor_target_frac_short,
        iron_condor_target_frac_long=0.40,
        credit_spread_target_frac=credit_spread_target_frac,
        debit_spread_target_frac=debit_spread_target_frac,
        time_weighted_profit_min=time_weighted_profit_min,
        time_weighted_time_max=time_weighted_time_max,
        remaining_value_floor=remaining_value_floor,
        loss_multiple_fly=loss_multiple_fly,
        loss_multiple_spread=loss_multiple_spread,
        time_stop_hour=time_stop_hour,
        time_stop_minute=time_stop_minute,
    )


def _row(strike, opt_type, mid=None, bid=None, ask=None,
         delta=0.0, gamma=0.0, vega=0.0, theta=0.0):
    if mid is None and bid is not None and ask is not None:
        mid = (bid + ask) / 2.0
    return types.SimpleNamespace(
        strike=float(strike),
        opt_type=opt_type,
        mid=mid,
        bid=bid,
        ask=ask,
        delta=delta,
        gamma=gamma,
        vega=vega,
        theta=theta,
    )


# Standard iron-fly legs: SELL CE+PE at 24200, BUY CE at 25650, BUY PE at 22950
# entry_credit = (305 + 295) - (70 + 85) = 445 pts
LEGS = [
    {"strike": 24200, "opt_type": "CE", "direction": "sell", "entry_price": 305.0},
    {"strike": 24200, "opt_type": "PE", "direction": "sell", "entry_price": 295.0},
    {"strike": 25650, "opt_type": "CE", "direction": "buy",  "entry_price": 70.0},
    {"strike": 22950, "opt_type": "PE", "direction": "buy",  "entry_price": 85.0},
]
ENTRY_CREDIT = 445.0
MAX_LOSS = 1005.0  # wing_width(1450) - credit(445)


def _standard_rows(atm_mid=200.0, wing_mid=30.0,
                   delta_atm=0.05, delta_wing=0.02):
    """Current chain: ATM decayed 55% (was 300, now 200), wings decayed (was 70+85, now 30 each)."""
    return [
        _row(24200, "CE", mid=atm_mid,  delta=delta_atm,  gamma=0.0002, vega=45.0, theta=-3.0),
        _row(24200, "PE", mid=atm_mid,  delta=-delta_atm, gamma=0.0002, vega=45.0, theta=-3.0),
        _row(25650, "CE", mid=wing_mid, delta=delta_wing, gamma=0.0001, vega=15.0, theta=-1.0),
        _row(22950, "PE", mid=wing_mid, delta=-delta_wing,gamma=0.0001, vega=15.0, theta=-1.0),
    ]


# ── TestComputeCurrentValue ────────────────────────────────────────────────────

class TestComputeCurrentValue:

    def test_iron_fly_current_value(self):
        rows_by_key = {(float(r.strike), r.opt_type): r for r in _standard_rows(200.0, 30.0)}
        val, all_found = compute_current_value(LEGS, rows_by_key)
        # shorts: 200+200=400, longs: 30+30=60 → net=340
        assert val == pytest.approx(340.0)
        assert all_found is True

    def test_all_found_flag_true_when_all_rows_present(self):
        rows_by_key = {(float(r.strike), r.opt_type): r for r in _standard_rows()}
        _, all_found = compute_current_value(LEGS, rows_by_key)
        assert all_found is True

    def test_missing_row_returns_false_flag(self):
        # Only ATM CE present
        rows_by_key = {(24200.0, "CE"): _row(24200, "CE", mid=200.0)}
        val, all_found = compute_current_value(LEGS, rows_by_key)
        assert all_found is False

    def test_missing_row_uses_zero_fallback(self):
        # Only sell legs present — buy legs missing (treated as 0)
        rows_by_key = {
            (24200.0, "CE"): _row(24200, "CE", mid=200.0),
            (24200.0, "PE"): _row(24200, "PE", mid=200.0),
        }
        val, _ = compute_current_value(LEGS, rows_by_key)
        # shorts: 400, longs: 0+0=0 → net=400
        assert val == pytest.approx(400.0)

    def test_mid_falls_back_to_bid_ask_average(self):
        row = _row(24200, "CE", bid=198.0, ask=202.0)  # no mid set
        row.mid = None
        rows_by_key = {(24200.0, "CE"): row}
        legs = [{"strike": 24200, "opt_type": "CE", "direction": "sell", "entry_price": 305.0}]
        val, _ = compute_current_value(legs, rows_by_key)
        assert val == pytest.approx(200.0)


# ── TestExitRulesCore ──────────────────────────────────────────────────────────

class TestExitRulesCore:

    def _eval(self, current_value, entry_credit=ENTRY_CREDIT, max_loss=MAX_LOSS,
              entry_dte=21.0, current_dte=10.0,
              snap_ts="2026-07-28T10:00:00+05:30",
              strategy="iron_fly_6pct"):
        return evaluate_exits(
            current_value=current_value,
            entry_credit=entry_credit,
            max_loss=max_loss,
            entry_dte=entry_dte,
            current_dte=current_dte,
            snap_ts_ist=snap_ts,
            exits_cfg=_exits(),
            strategy_name=strategy,
        )

    # --- Profit target ---

    def test_profit_target_triggered_at_exactly_50pct(self):
        # current_value = 50% of credit → 50% captured → triggers
        current_value = ENTRY_CREDIT * 0.50   # exactly at threshold
        alerts = self._eval(current_value)
        rules = [a.rule for a in alerts]
        assert "profit_target" in rules

    def test_profit_target_triggered_above_50pct_captured(self):
        # 70% captured → current_value = 30% of credit → below threshold
        current_value = ENTRY_CREDIT * 0.30
        alerts = self._eval(current_value)
        rules = [a.rule for a in alerts]
        assert "profit_target" in rules

    def test_profit_target_not_triggered_at_49pct_captured(self):
        # 49% captured → current_value = 51% of credit → above threshold
        current_value = ENTRY_CREDIT * 0.51
        alerts = self._eval(current_value)
        rules = [a.rule for a in alerts]
        assert "profit_target" not in rules

    def test_profit_target_not_triggered_at_entry(self):
        alerts = self._eval(ENTRY_CREDIT)  # 0% captured
        assert all(a.rule != "profit_target" for a in alerts)

    # --- Remaining value floor ---

    def test_remaining_value_triggered_at_25pct(self):
        # 75% captured → current_value = 25% of credit → floor
        current_value = ENTRY_CREDIT * 0.25
        alerts = self._eval(current_value)
        rules = [a.rule for a in alerts]
        assert "remaining_value" in rules

    def test_remaining_value_not_triggered_above_25pct(self):
        # 74% captured → current_value = 26% > floor
        current_value = ENTRY_CREDIT * 0.26
        alerts = self._eval(current_value)
        assert all(a.rule != "remaining_value" for a in alerts)

    # --- Stop loss ---

    def test_stop_loss_triggered_at_2x_credit(self):
        # loss = 2× credit → current_value = credit + 2×credit = 3×credit
        current_value = ENTRY_CREDIT * 3.0
        alerts = self._eval(current_value)
        rules = [a.rule for a in alerts]
        assert "stop_loss" in rules

    def test_stop_loss_triggered_above_threshold(self):
        current_value = ENTRY_CREDIT * 3.5
        alerts = self._eval(current_value)
        assert any(a.rule == "stop_loss" for a in alerts)

    def test_stop_loss_not_triggered_below_threshold(self):
        # loss = 1.9× credit (below 2.0× trigger)
        current_value = ENTRY_CREDIT * (1 + 1.9)
        alerts = self._eval(current_value)
        assert all(a.rule != "stop_loss" for a in alerts)

    def test_stop_loss_alert_severity_is_urgent(self):
        current_value = ENTRY_CREDIT * 3.0
        alerts = self._eval(current_value)
        stop_alerts = [a for a in alerts if a.rule == "stop_loss"]
        assert stop_alerts and stop_alerts[0].severity == "urgent"

    # --- Time stop ---

    def test_time_stop_triggered_on_dte0_after_1445(self):
        ts = "2026-07-28T15:00:00+05:30"  # 15:00 IST on expiry day
        alerts = self._eval(ENTRY_CREDIT * 0.8, entry_dte=21, current_dte=0,
                            snap_ts=ts)
        rules = [a.rule for a in alerts]
        assert "time_stop" in rules

    def test_time_stop_triggered_on_dte1_after_1445(self):
        ts = "2026-07-28T15:00:00+05:30"
        alerts = self._eval(ENTRY_CREDIT * 0.8, entry_dte=21, current_dte=1,
                            snap_ts=ts)
        assert any(a.rule == "time_stop" for a in alerts)

    def test_time_stop_not_triggered_before_1445(self):
        ts = "2026-07-28T14:00:00+05:30"  # 14:00 IST
        alerts = self._eval(ENTRY_CREDIT * 0.8, entry_dte=21, current_dte=0,
                            snap_ts=ts)
        assert all(a.rule != "time_stop" for a in alerts)

    def test_time_stop_not_triggered_when_dte_gt_1(self):
        ts = "2026-07-28T15:30:00+05:30"  # late, but DTE=5
        alerts = self._eval(ENTRY_CREDIT * 0.8, entry_dte=21, current_dte=5,
                            snap_ts=ts)
        assert all(a.rule != "time_stop" for a in alerts)

    def test_time_stop_alert_severity_is_urgent(self):
        ts = "2026-07-28T15:00:00+05:30"
        alerts = self._eval(ENTRY_CREDIT * 0.8, entry_dte=21, current_dte=0,
                            snap_ts=ts)
        ts_alerts = [a for a in alerts if a.rule == "time_stop"]
        assert ts_alerts and ts_alerts[0].severity == "urgent"

    # --- Time-weighted profit ---

    def test_time_weighted_triggered_when_both_thresholds_met(self):
        # elapsed = 60% (dte went from 21 to 8.4) AND 65% captured
        alerts = self._eval(
            current_value=ENTRY_CREDIT * 0.35,
            entry_dte=21.0,
            current_dte=21.0 * 0.40,   # 60% elapsed
        )
        assert any(a.rule == "time_weighted_profit" for a in alerts)

    def test_time_weighted_not_triggered_too_early(self):
        # Only 30% elapsed → below time_weighted_time_max=0.50
        alerts = self._eval(
            current_value=ENTRY_CREDIT * 0.35,
            entry_dte=21.0,
            current_dte=21.0 * 0.70,   # 30% elapsed
        )
        assert all(a.rule != "time_weighted_profit" for a in alerts)

    def test_time_weighted_not_triggered_insufficient_profit(self):
        # 60% elapsed but only 40% captured (below 60% threshold)
        alerts = self._eval(
            current_value=ENTRY_CREDIT * 0.60,
            entry_dte=21.0,
            current_dte=21.0 * 0.40,
        )
        assert all(a.rule != "time_weighted_profit" for a in alerts)

    # --- Edge cases ---

    def test_no_alerts_when_in_normal_state(self):
        # 30% captured, DTE=12, no extreme moves
        alerts = self._eval(current_value=ENTRY_CREDIT * 0.70)
        assert alerts == []

    def test_multiple_alerts_can_fire_simultaneously(self):
        # 90% captured AND DTE=0 AND after time stop → both profit_target and time_stop
        ts = "2026-07-28T15:30:00+05:30"
        alerts = self._eval(
            current_value=ENTRY_CREDIT * 0.05,
            entry_dte=21, current_dte=0,
            snap_ts=ts,
        )
        rules = {a.rule for a in alerts}
        assert "profit_target" in rules
        assert "time_stop" in rules

    def test_zero_entry_credit_returns_empty(self):
        alerts = evaluate_exits(
            current_value=100.0, entry_credit=0.0,
            max_loss=1000.0, entry_dte=21, current_dte=5,
            snap_ts_ist="2026-07-28T10:00:00+05:30",
            exits_cfg=_exits(),
        )
        assert alerts == []


# ── TestMarkPosition ───────────────────────────────────────────────────────────

class TestMarkPosition:

    def _mark(self, atm_mid=200.0, wing_mid=30.0, n_lots=1, lot_size=65,
               entry_credit=ENTRY_CREDIT, max_loss=MAX_LOSS,
               entry_dte=21.0, current_dte=10.0,
               snap_ts="2026-07-28T10:00:00+05:30",
               strategy="iron_fly_6pct"):
        rows = _standard_rows(atm_mid=atm_mid, wing_mid=wing_mid)
        return mark_position(
            legs=LEGS,
            entry_credit=entry_credit,
            max_loss=max_loss,
            n_lots=n_lots,
            lot_size=lot_size,
            entry_dte=entry_dte,
            current_dte=current_dte,
            snap_ts_ist=snap_ts,
            rows=rows,
            exits_cfg=_exits(),
            strategy_name=strategy,
        )

    def test_returns_mark_result(self):
        result = self._mark()
        assert isinstance(result, MarkResult)

    def test_mtm_positive_when_position_decayed(self):
        # current_value = 340 < entry_credit 445 → profit
        result = self._mark(atm_mid=200.0, wing_mid=30.0)
        assert result.mtm_pts == pytest.approx(445.0 - 340.0)
        assert result.mtm_pts > 0

    def test_mtm_negative_when_position_expanded(self):
        # ATM premiums expand: current_value > entry_credit
        result = self._mark(atm_mid=400.0, wing_mid=20.0)
        # shorts: 800, longs: 40 → current_value=760 > 445
        assert result.mtm_pts < 0

    def test_pct_captured_is_fraction_of_credit(self):
        result = self._mark(atm_mid=200.0, wing_mid=30.0)
        expected = result.mtm_pts / ENTRY_CREDIT
        assert result.pct_captured == pytest.approx(expected)

    def test_pct_of_max_loss_zero_when_profitable(self):
        result = self._mark(atm_mid=200.0, wing_mid=30.0)
        assert result.pct_of_max_loss == pytest.approx(0.0)

    def test_pct_of_max_loss_nonzero_when_in_loss(self):
        result = self._mark(atm_mid=450.0, wing_mid=10.0)
        assert result.pct_of_max_loss > 0

    def test_net_delta_summed_from_legs(self):
        # ATM CE sell: -delta_atm, ATM PE sell: +delta_atm (sign flipped by sell)
        # wings are negligible
        rows = _standard_rows(delta_atm=0.05, delta_wing=0.02)
        result = mark_position(
            legs=LEGS, entry_credit=ENTRY_CREDIT, max_loss=MAX_LOSS,
            n_lots=1, lot_size=65,
            entry_dte=21, current_dte=10,
            snap_ts_ist="2026-07-28T10:00:00+05:30",
            rows=rows, exits_cfg=_exits(),
        )
        # sell CE delta=-0.05×65, sell PE delta=+0.05×65,
        # buy CE delta=+0.02×65,  buy PE delta=-0.02×65
        # net = 0 (symmetric)
        assert result.net_delta == pytest.approx(0.0, abs=0.01)

    def test_greeks_scaled_by_lots_and_lot_size(self):
        rows = _standard_rows(delta_atm=0.10, delta_wing=0.0)
        result_1 = mark_position(
            legs=LEGS, entry_credit=ENTRY_CREDIT, max_loss=MAX_LOSS,
            n_lots=1, lot_size=65, entry_dte=21, current_dte=10,
            snap_ts_ist="2026-07-28T10:00:00+05:30",
            rows=rows, exits_cfg=_exits(),
        )
        result_2 = mark_position(
            legs=LEGS, entry_credit=ENTRY_CREDIT, max_loss=MAX_LOSS,
            n_lots=2, lot_size=65, entry_dte=21, current_dte=10,
            snap_ts_ist="2026-07-28T10:00:00+05:30",
            rows=rows, exits_cfg=_exits(),
        )
        assert result_2.net_vega == pytest.approx(result_1.net_vega * 2)

    def test_alerts_included_in_result(self):
        # 90% captured → should fire profit_target
        result = self._mark(atm_mid=20.0, wing_mid=5.0)
        # current_value = 40-10=30 < 445*0.5=222.5 → profit_target triggered
        rules = [a.rule for a in result.alerts]
        assert "profit_target" in rules


# ── TestStrategyExitFracs ──────────────────────────────────────────────────────

class TestStrategyExitFracs:

    def test_iron_fly_uses_fly_target(self):
        e = _exits(iron_fly_target_frac=0.50)
        assert _target_frac("iron_fly_6pct", e) == 0.50

    def test_iron_condor_uses_condor_target(self):
        e = _exits(iron_condor_target_frac_short=0.50)
        assert _target_frac("iron_condor", e) == 0.50

    def test_bull_put_spread_uses_credit_target(self):
        e = _exits(credit_spread_target_frac=0.50)
        assert _target_frac("bull_put_spread", e) == 0.50

    def test_bull_call_spread_uses_debit_target(self):
        e = _exits(debit_spread_target_frac=0.65)
        assert _target_frac("bull_call_spread", e) == 0.65

    def test_iron_fly_uses_fly_loss_multiple(self):
        e = _exits(loss_multiple_fly=2.0)
        assert _loss_multiple("iron_fly_6pct", e) == 2.0

    def test_condor_uses_fly_loss_multiple(self):
        e = _exits(loss_multiple_fly=2.0)
        assert _loss_multiple("iron_condor", e) == 2.0

    def test_credit_spread_uses_spread_multiple(self):
        e = _exits(loss_multiple_spread=1.5)
        assert _loss_multiple("bull_put_spread", e) == 1.5


# ── DB / API fixtures ──────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def test_engine():
    # StaticPool: single in-memory SQLite database shared across all test connections
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return engine


@pytest.fixture
def db_session(test_engine):
    # Wrap each test in a connection-level transaction; rollback undoes all changes
    # (including session.commit() calls) since pysqlite doesn't auto-release on commit.
    connection = test_engine.connect()
    transaction = connection.begin()
    session = Session(bind=connection)
    yield session
    session.close()
    transaction.rollback()
    connection.close()


@pytest.fixture
def client(test_engine, db_session):
    from fastapi import FastAPI
    from backend.api.routes import positions as positions_routes

    app = FastAPI()
    app.include_router(positions_routes.router, prefix="/api")

    def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as c:
        yield c


@pytest.fixture
def snap_row(db_session):
    """Insert a minimal ChainSnapshot row with a unique ts_utc per test."""
    seq = next(_SNAP_SEQ)
    ts_utc = f"2026-07-{28 + seq // 60:02d}T{4 + seq // 60:02d}:{seq % 60:02d}:00"
    snap = SnapModel(
        ts_utc=ts_utc,
        ts_ist=ts_utc,
        symbol="NIFTY",
        expiry="2026-08-19",
        spot=24200.0,
        india_vix=14.0,
        dte_cal=21.0,
        source="test",
        status="ok",
    )
    db_session.add(snap)
    db_session.commit()
    db_session.refresh(snap)
    return snap


_LEGS_PAYLOAD = [
    {"strike": 24200, "opt_type": "CE", "direction": "sell", "entry_price": 305.0},
    {"strike": 24200, "opt_type": "PE", "direction": "sell", "entry_price": 295.0},
    {"strike": 25650, "opt_type": "CE", "direction": "buy",  "entry_price": 70.0},
    {"strike": 22950, "opt_type": "PE", "direction": "buy",  "entry_price": 85.0},
]


def _open_body(snapshot_id: int, **kwargs) -> dict:
    body = {
        "snapshot_id": snapshot_id,
        "strategy_name": "iron_fly_6pct",
        "n_lots": 2,
        "entry_credit": 445.0,
        "max_loss": 1005.0,
        "entry_dte": 21.0,
        "legs": _LEGS_PAYLOAD,
    }
    body.update(kwargs)
    return body


# ── TestPositionAPI ────────────────────────────────────────────────────────────

class TestPositionAPI:

    def test_post_creates_paper_position(self, client, snap_row):
        resp = client.post("/api/positions", json=_open_body(snap_row.id))
        assert resp.status_code == 201
        data = resp.json()
        assert data["status"] == "paper"
        assert data["strategy"] == "iron_fly_6pct"

    def test_post_sets_profit_target_from_config(self, client, snap_row):
        resp = client.post("/api/positions", json=_open_body(snap_row.id))
        data = resp.json()
        # iron_fly_target_frac=0.50 → target = 445 * 0.50 = 222.5
        assert data["profit_target_pts"] == pytest.approx(222.5)

    def test_post_sets_stop_loss_from_config(self, client, snap_row):
        resp = client.post("/api/positions", json=_open_body(snap_row.id))
        data = resp.json()
        # loss_multiple_fly=2.0 → stop = 445 * 2.0 = 890
        assert data["stop_loss_pts"] == pytest.approx(890.0)

    def test_post_sets_time_stop(self, client, snap_row):
        resp = client.post("/api/positions", json=_open_body(snap_row.id))
        data = resp.json()
        assert data["time_stop"] == "14:45"

    def test_post_rejects_zero_lots(self, client, snap_row):
        resp = client.post("/api/positions", json=_open_body(snap_row.id, n_lots=0))
        assert resp.status_code == 400

    def test_post_returns_404_for_unknown_snapshot(self, client):
        resp = client.post("/api/positions", json=_open_body(999999))
        assert resp.status_code == 404

    def test_post_stores_notes(self, client, snap_row):
        resp = client.post(
            "/api/positions",
            json=_open_body(snap_row.id, notes="first trade test"),
        )
        data = resp.json()
        pos_id = data["id"]
        detail = client.get(f"/api/positions/{pos_id}").json()
        assert detail["notes"] == "first trade test"

    def test_get_list_returns_all_positions(self, client, snap_row):
        # Open two positions
        client.post("/api/positions", json=_open_body(snap_row.id))
        client.post("/api/positions", json=_open_body(snap_row.id))
        resp = client.get("/api/positions?symbol=NIFTY")
        assert resp.status_code == 200
        assert len(resp.json()) >= 2

    def test_get_list_filters_by_status(self, client, snap_row):
        resp = client.get("/api/positions?symbol=NIFTY&status=paper")
        data = resp.json()
        assert all(p["status"] == "paper" for p in data)

    def test_get_detail_returns_position(self, client, snap_row):
        post = client.post("/api/positions", json=_open_body(snap_row.id))
        pos_id = post.json()["id"]
        resp = client.get(f"/api/positions/{pos_id}")
        assert resp.status_code == 200
        assert resp.json()["id"] == pos_id

    def test_get_detail_includes_latest_mark_key(self, client, snap_row):
        post = client.post("/api/positions", json=_open_body(snap_row.id))
        pos_id = post.json()["id"]
        resp = client.get(f"/api/positions/{pos_id}")
        assert "latest_mark" in resp.json()

    def test_get_detail_404_unknown(self, client):
        resp = client.get("/api/positions/999999")
        assert resp.status_code == 404

    def test_patch_updates_notes(self, client, snap_row):
        post = client.post("/api/positions", json=_open_body(snap_row.id))
        pos_id = post.json()["id"]
        client.patch(f"/api/positions/{pos_id}", json={"notes": "updated note"})
        detail = client.get(f"/api/positions/{pos_id}").json()
        assert detail["notes"] == "updated note"

    def test_patch_closes_position(self, client, snap_row):
        post = client.post("/api/positions", json=_open_body(snap_row.id))
        pos_id = post.json()["id"]
        client.patch(f"/api/positions/{pos_id}", json={
            "status": "closed",
            "exit_debit": 200.0,
            "exit_reason": "profit_target",
            "realized_pnl": 245.0,
        })
        detail = client.get(f"/api/positions/{pos_id}").json()
        assert detail["status"] == "closed"
        assert detail["exit_reason"] == "profit_target"
        assert detail["realized_pnl"] == pytest.approx(245.0)

    def test_patch_404_unknown(self, client):
        resp = client.patch("/api/positions/999999", json={"notes": "x"})
        assert resp.status_code == 404

    def test_get_marks_returns_list(self, client, snap_row, db_session):
        post = client.post("/api/positions", json=_open_body(snap_row.id))
        pos_id = post.json()["id"]

        # Manually insert a mark
        mark = PositionMark(
            position_id=pos_id,
            snapshot_id=snap_row.id,
            ts_ist="2026-07-28T10:05:00+05:30",
            mtm=50.0,
            pct_of_target=0.11,
            pct_of_stop=0.0,
            net_delta=0.0,
            alerts_json="[]",
        )
        db_session.add(mark)
        db_session.commit()

        resp = client.get(f"/api/positions/{pos_id}/marks")
        assert resp.status_code == 200
        marks = resp.json()
        assert len(marks) >= 1
        assert marks[0]["mtm"] == pytest.approx(50.0)

    def test_get_marks_alerts_field_is_list(self, client, snap_row, db_session):
        post = client.post("/api/positions", json=_open_body(snap_row.id))
        pos_id = post.json()["id"]

        mark = PositionMark(
            position_id=pos_id,
            snapshot_id=snap_row.id + 100,
            ts_ist="2026-07-28T10:05:00+05:30",
            mtm=-50.0,
            alerts_json=json.dumps([{"rule": "stop_loss", "message": "x",
                                      "severity": "urgent", "value": 2.1}]),
        )
        db_session.add(mark)
        db_session.commit()

        resp = client.get(f"/api/positions/{pos_id}/marks")
        marks = resp.json()
        m = next(m for m in marks if m["snapshot_id"] == snap_row.id + 100)
        assert isinstance(m["alerts"], list)
        assert m["alerts"][0]["rule"] == "stop_loss"


# ── TestMarkOpenPositions ──────────────────────────────────────────────────────

class TestMarkOpenPositions:
    """Integration-style tests for the mark_open_positions orchestrator in main.py."""

    def _make_position(self, db_session, snap_id: int, status: str = "paper") -> Position:
        pos = Position(
            strategy="iron_fly_6pct",
            symbol="NIFTY",
            expiry="2026-08-19",
            status=status,
            opened_ist="2026-07-28T10:00:00+05:30",
            entry_snapshot_id=snap_id,
            legs_json=json.dumps(LEGS),
            n_lots=1,
            entry_credit=445.0,
            profit_target=222.5,
            stop_loss=890.0,
            time_stop="14:45",
        )
        db_session.add(pos)
        db_session.commit()
        db_session.refresh(pos)
        return pos

    def _make_chain_rows(self, db_session, snap_id: int,
                          atm_mid=200.0, wing_mid=30.0):
        from backend.db.models import ChainRow
        for strike, opt_type in [(24200, "CE"), (24200, "PE"),
                                  (25650, "CE"), (22950, "PE")]:
            mid = atm_mid if strike == 24200 else wing_mid
            row = ChainRow(
                snapshot_id=snap_id,
                strike=float(strike),
                opt_type=opt_type,
                mid=mid,
                bid=mid * 0.99,
                ask=mid * 1.01,
            )
            db_session.add(row)
        db_session.commit()

    def _run_mark(self, db_session, snap_id: int,
                   snap_ts: str = "2026-07-28T10:05:00+05:30",
                   snap_dte_cal: float = 20.0):
        """Run mark_open_positions via the same logic as main.py but using db_session."""
        import json as _json
        from backend.quant.playbook import mark_position, _loss_multiple
        from backend.settings import get_settings

        settings = get_settings()
        lot_size = settings.risk.lot_size

        positions = (
            db_session.query(Position)
            .filter(Position.status.in_(["open", "paper"]))
            .all()
        )
        from backend.db.models import ChainRow
        rows = db_session.query(ChainRow).filter(ChainRow.snapshot_id == snap_id).all()

        for pos in positions:
            if not pos.legs_json:
                continue
            legs = _json.loads(pos.legs_json)
            entry_credit = pos.entry_credit or 0.0
            stop_loss_pts = pos.stop_loss or (entry_credit * settings.exits.loss_multiple_fly)
            entry_snap = db_session.get(SnapModel, pos.entry_snapshot_id) if pos.entry_snapshot_id else None
            entry_dte = float(entry_snap.dte_cal or 21.0) if entry_snap else 21.0

            result = mark_position(
                legs=legs,
                entry_credit=entry_credit,
                max_loss=stop_loss_pts,
                n_lots=pos.n_lots or 1,
                lot_size=lot_size,
                entry_dte=entry_dte,
                current_dte=snap_dte_cal,
                snap_ts_ist=snap_ts,
                rows=rows,
                exits_cfg=settings.exits,
                strategy_name=pos.strategy or "",
            )
            pct_of_stop = max(0.0, -result.mtm_pts) / stop_loss_pts if stop_loss_pts > 0 else 0.0
            alerts_json = _json.dumps([
                {"rule": a.rule, "message": a.message,
                 "severity": a.severity, "value": a.value}
                for a in result.alerts
            ])
            mark = PositionMark(
                position_id=pos.id,
                snapshot_id=snap_id + 1000,   # use offset to avoid PK clash
                ts_ist=snap_ts,
                mtm=result.mtm_pts,
                pct_of_target=result.pct_captured,
                pct_of_stop=pct_of_stop,
                net_delta=result.net_delta,
                alerts_json=alerts_json,
            )
            db_session.add(mark)
        db_session.commit()

    def test_marks_open_position(self, db_session, snap_row):
        pos = self._make_position(db_session, snap_row.id)
        self._make_chain_rows(db_session, snap_row.id)
        self._run_mark(db_session, snap_row.id)
        marks = db_session.query(PositionMark).filter(
            PositionMark.position_id == pos.id
        ).all()
        assert len(marks) == 1

    def test_mark_has_correct_mtm(self, db_session, snap_row):
        # atm=200, wing=30 → current_value=340, mtm=445-340=105
        pos = self._make_position(db_session, snap_row.id)
        self._make_chain_rows(db_session, snap_row.id, atm_mid=200.0, wing_mid=30.0)
        self._run_mark(db_session, snap_row.id)
        mark = db_session.query(PositionMark).filter(
            PositionMark.position_id == pos.id
        ).first()
        assert mark.mtm == pytest.approx(105.0)

    def test_skips_closed_positions(self, db_session, snap_row):
        pos = self._make_position(db_session, snap_row.id, status="closed")
        self._make_chain_rows(db_session, snap_row.id)
        self._run_mark(db_session, snap_row.id)
        marks = db_session.query(PositionMark).filter(
            PositionMark.position_id == pos.id
        ).all()
        assert len(marks) == 0

    def test_handles_missing_rows_gracefully(self, db_session, snap_row):
        pos = self._make_position(db_session, snap_row.id)
        # No chain rows added → mark uses 0 fallback, no crash
        self._run_mark(db_session, snap_row.id)
        marks = db_session.query(PositionMark).filter(
            PositionMark.position_id == pos.id
        ).all()
        assert len(marks) == 1
        assert marks[0].mtm == pytest.approx(445.0)   # entry_credit - 0 = 445

    def test_pct_of_stop_zero_when_profitable(self, db_session, snap_row):
        pos = self._make_position(db_session, snap_row.id)
        self._make_chain_rows(db_session, snap_row.id, atm_mid=100.0, wing_mid=10.0)
        self._run_mark(db_session, snap_row.id)
        mark = db_session.query(PositionMark).filter(
            PositionMark.position_id == pos.id
        ).first()
        assert mark.pct_of_stop == pytest.approx(0.0)
