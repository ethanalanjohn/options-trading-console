"""
tests/test_contracts.py — contract specifications are the single source of truth.

  • the spec loads from config.toml [contracts.NIFTY] (+ dated history), no literal
  • dated effective-from selection: a lot-size change is a new record, an older
    as_of keeps the old value, a date before every record refuses clearly
  • strike rounding: one grid helper, one listed-strike selector, both in
    contracts.py; None step refuses
  • [risk].lot_size is a deprecated alias of the spec (synced, warned, overridden)
  • a lot-size change in CONFIG flows through sizing (enumerator / eligibility /
    backtest / portfolio / journal) with no code change
  • /api/contracts, the `contract` block on /api/killswitch/portfolio and
    /api/strategy/score, the calendar's expiry weekday, settlement time
  • no backend module rounds a strike or reads a lot size on its own
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import math
import re
import tomllib
import types
from pathlib import Path

import pytest

import backend.settings as settings_mod
from backend.settings import Settings, RiskSettings, get_settings
from backend.quant import contracts
from backend.quant.contracts import (
    ContractSpecError, spec_for, lot_size_for, strike_step_for, expiry_weekday_for,
    settlement_time_for, settlement_iso, round_to_strike, floor_to_strike, ceil_to_strike,
    nearest_listed_strike, round_to_tick, is_on_strike_grid, listed_strike_step,
)

ROOT = Path(__file__).resolve().parents[1]


def _config_dict() -> dict:
    with open(ROOT / "config.toml", "rb") as f:
        return tomllib.load(f)


def _settings_with_history(history: list[dict], *, risk_lot_size=None, symbol="NIFTY") -> Settings:
    """A Settings whose [contracts.<symbol>] history is `history` and whose
    other sections are the real config's."""
    data = _config_dict()
    data["contracts"] = {symbol: {**{k: v for k, v in data["contracts"]["NIFTY"].items() if k != "history"},
                                  "history": history}}
    data["symbols"] = {"symbol": symbol}
    data.setdefault("risk", {}).pop("lot_size", None)
    if risk_lot_size is not None:
        data["risk"]["lot_size"] = risk_lot_size
    return Settings(**data)


TWO_RECORDS = [
    {"effective_from": dt.date(2026, 1, 1), "lot_size": 65, "strike_step": 50},
    {"effective_from": dt.date(2027, 1, 1), "lot_size": 75},   # strike_step inherited
]


# ── 1. loading from config.toml ───────────────────────────────────────────────

class TestSpecLoading:

    def test_config_has_a_contracts_section_and_no_risk_lot_size(self):
        data = _config_dict()
        assert "NIFTY" in data["contracts"]
        assert data["contracts"]["NIFTY"]["history"], "lot size must be a dated record"
        assert "lot_size" not in data.get("risk", {}), "[risk].lot_size is deprecated; use [contracts]"

    def test_nifty_spec_matches_config_values(self):
        data = _config_dict()["contracts"]["NIFTY"]
        newest = max(data["history"], key=lambda r: r["effective_from"])
        spec = spec_for("NIFTY")
        assert spec.symbol == "NIFTY"
        assert spec.lot_size == newest["lot_size"]
        assert spec.strike_step == float(newest["strike_step"])
        assert spec.effective_from == newest["effective_from"]
        assert spec.covered is True
        assert spec.expiry_weekday == contracts.WEEKDAYS[data["expiry_weekday"].lower()]
        assert spec.settlement_time == dt.time(*map(int, data["settlement_time"].split(":")))
        assert spec.settlement_style == data["settlement_style"]
        assert spec.exercise_style == data["exercise_style"]
        assert spec.currency == data["currency"]
        assert spec.multiplier == float(data["multiplier"])
        # not written in config → unknown, not guessed
        assert spec.tick_size is None
        # history is oldest first; the newest record is the last one
        assert spec.history[-1]["effective_from"] == newest["effective_from"].isoformat()

    def test_symbol_is_case_insensitive_and_unknown_symbol_refuses(self):
        assert spec_for("nifty").symbol == "NIFTY"
        with pytest.raises(ContractSpecError, match=r"no \[contracts\.BANKNIFTY\]"):
            spec_for("BANKNIFTY")

    def test_typed_accessors_read_the_spec(self):
        s = spec_for()
        assert lot_size_for() == s.lot_size
        assert strike_step_for() == s.strike_step
        assert expiry_weekday_for() == s.expiry_weekday
        assert settlement_time_for() == s.settlement_time
        assert settlement_iso("2026-11-17") == "2026-11-17T15:30:00+05:30"

    def test_unset_fact_refuses_clearly(self):
        with pytest.raises(ContractSpecError, match="tick_size is not set in config.toml"):
            contracts.tick_size_for()
        with pytest.raises(ContractSpecError, match="tick_size"):
            round_to_tick(123.456, spec_for().tick_size)

    def test_to_dict_is_json_serialisable(self):
        d = spec_for().to_dict()
        json.dumps(d)
        assert d["expiry_weekday_name"] == "tuesday"
        assert d["settlement_time"] == "15:30"


# ── 2. dated effective-from selection ─────────────────────────────────────────

class TestDatedRecords:

    def test_latest_record_on_or_before_as_of_wins(self):
        cfg = _settings_with_history(TWO_RECORDS)
        assert spec_for("NIFTY", "2026-06-01", cfg).lot_size == 65
        assert spec_for("NIFTY", "2026-12-31", cfg).lot_size == 65
        assert spec_for("NIFTY", "2027-01-01", cfg).lot_size == 75      # inclusive
        assert spec_for("NIFTY", dt.date(2027, 6, 1), cfg).lot_size == 75
        assert spec_for("NIFTY", dt.datetime(2027, 6, 1, 10, 5), cfg).lot_size == 75
        assert spec_for("NIFTY", "2027-06-01T10:05:00+05:30", cfg).lot_size == 75

    def test_change_is_a_new_record_not_an_overwrite(self):
        cfg = _settings_with_history(TWO_RECORDS)
        old = spec_for("NIFTY", "2026-06-01", cfg)
        new = spec_for("NIFTY", "2027-06-01", cfg)
        assert old.effective_from == dt.date(2026, 1, 1)
        assert new.effective_from == dt.date(2027, 1, 1)
        assert (old.lot_size, new.lot_size) == (65, 75)
        assert len(new.history) == 2 and new.history[0]["lot_size"] == 65

    def test_fields_absent_from_a_record_are_inherited(self):
        cfg = _settings_with_history(TWO_RECORDS)
        assert spec_for("NIFTY", "2027-06-01", cfg).strike_step == 50.0

    def test_date_before_every_record_refuses_with_the_earliest_date(self):
        cfg = _settings_with_history(TWO_RECORDS)
        spec = spec_for("NIFTY", "2025-06-01", cfg)
        assert spec.covered is False and spec.lot_size is None and spec.effective_from is None
        with pytest.raises(ContractSpecError, match="not on file for 2025-06-01.*2026-01-01"):
            lot_size_for("NIFTY", "2025-06-01", cfg)
        # static symbol-level facts still apply to any date
        assert spec.expiry_weekday == 1 and spec.settlement_time == dt.time(15, 30)

    def test_history_order_in_config_does_not_matter(self):
        cfg = _settings_with_history(list(reversed(TWO_RECORDS)))
        assert spec_for("NIFTY", "2026-06-01", cfg).lot_size == 65
        assert spec_for("NIFTY", "2027-06-01", cfg).lot_size == 75

    def test_dated_record_may_change_the_expiry_weekday(self):
        hist = [{"effective_from": dt.date(2020, 1, 1), "lot_size": 50, "strike_step": 50,
                 "expiry_weekday": "thursday"},
                {"effective_from": dt.date(2025, 9, 1), "expiry_weekday": "tuesday"}]
        cfg = _settings_with_history(hist)
        assert expiry_weekday_for("NIFTY", "2025-08-01", cfg) == 3
        assert expiry_weekday_for("NIFTY", "2025-09-01", cfg) == 1

    def test_bad_as_of_refuses(self):
        with pytest.raises(ContractSpecError, match="not an ISO date"):
            spec_for("NIFTY", "yesterday")


# ── 3. strike rounding ────────────────────────────────────────────────────────

class TestStrikeRounding:

    def test_round_to_strike_nearest_half_up(self):
        assert round_to_strike(24025, 50) == 24050.0          # half-way up (not banker's)
        assert round_to_strike(24024.99, 50) == 24000.0
        assert round_to_strike(24075, 50) == 24100.0
        assert round_to_strike(24000, 50) == 24000.0
        assert round_to_strike(24130, 100) == 24100.0
        assert round_to_strike(24150, 100) == 24200.0

    def test_floor_ceil_and_grid_check(self):
        assert floor_to_strike(24049, 50) == 24000.0
        assert ceil_to_strike(24001, 50) == 24050.0
        assert is_on_strike_grid(24050, 50) and not is_on_strike_grid(24030, 50)

    def test_none_or_nonpositive_step_refuses(self):
        for bad in (None, 0, -50):
            with pytest.raises(ContractSpecError, match="strike_step is unknown"):
                round_to_strike(24000, bad)

    def test_nearest_listed_strike_picks_from_the_list_ties_to_lower(self):
        ks = [23900, 23950, 24000, 24100, 24200]
        assert nearest_listed_strike(ks, 24049) == 24000.0
        assert nearest_listed_strike(ks, 24050) == 24000.0     # exact tie → lower
        assert nearest_listed_strike(ks, 24051) == 24100.0
        assert nearest_listed_strike(ks, 10) == 23900.0
        with pytest.raises(ContractSpecError):
            nearest_listed_strike([], 24000)

    def test_listed_strike_step_is_the_smallest_gap(self):
        assert listed_strike_step([24000, 24050, 24100, 24200]) == 50.0
        assert listed_strike_step([24000]) is None

    def test_strategies_features_liquidity_backtest_use_the_helpers(self):
        from backend.quant import strategies, features, liquidity, backtest
        ks = [23900, 24000, 24100]
        assert strategies._snap(ks, 24049) == nearest_listed_strike(ks, 24049)
        assert features._atm_strike(ks, 24049) == nearest_listed_strike(ks, 24049)
        assert liquidity._is_atm(24000, 24049, ks) and not liquidity._is_atm(24100, 24049, ks)
        assert backtest._snap(24025, 50) == round_to_strike(24025, 50)
        with pytest.raises(ContractSpecError):
            backtest._snap(24025, None)

    def test_no_backend_module_rounds_a_strike_on_its_own(self):
        offenders = []
        for py in (ROOT / "backend").rglob("*.py"):
            if py.name == "contracts.py":
                continue
            src = py.read_text()
            if re.search(r"round\([^)]*/\s*50\s*\)\s*\*\s*50", src) or re.search(r"/\s*50\)\s*\*\s*50", src):
                offenders.append(str(py.relative_to(ROOT)))
            if re.search(r"min\(\s*\w+\s*,\s*key\s*=\s*lambda\s+k\s*:\s*abs\(k\s*-\s*\w+\)\s*\)", src):
                offenders.append(str(py.relative_to(ROOT)) + " (nearest-strike lambda)")
        assert offenders == []


# ── 4. the deprecated [risk].lot_size alias ────────────────────────────────────

class TestAlias:

    def test_loaded_settings_alias_equals_the_spec(self):
        cfg = get_settings()
        assert cfg.risk.lot_size == spec_for(cfg=cfg).lot_size == lot_size_for(cfg=cfg)

    def test_alias_is_filled_from_the_spec_when_absent_in_risk(self):
        cfg = _settings_with_history(TWO_RECORDS)
        today = contracts._to_date(None)
        expect = 75 if today >= dt.date(2027, 1, 1) else 65
        assert cfg.risk.lot_size == expect

    def test_risk_lot_size_in_config_is_ignored_with_a_warning(self, caplog):
        with caplog.at_level(logging.WARNING, logger="backend.settings"):
            cfg = _settings_with_history([{"effective_from": dt.date(2026, 1, 1), "lot_size": 65}],
                                         risk_lot_size=75)
        assert cfg.risk.lot_size == 65
        assert any("deprecated" in r.message for r in caplog.records)

    def test_alias_still_serves_a_config_without_contracts(self, caplog):
        contracts._alias_warned = False
        cfg = types.SimpleNamespace(risk=types.SimpleNamespace(lot_size=65))
        with caplog.at_level(logging.WARNING, logger="backend.quant.contracts"):
            assert lot_size_for("NIFTY", cfg=cfg) == 65
        assert any("deprecated" in r.message for r in caplog.records)

    def test_neither_spec_nor_alias_refuses(self):
        cfg = Settings(**{k: v for k, v in _config_dict().items() if k not in ("contracts", "risk")})
        assert cfg.risk.lot_size is None
        with pytest.raises(ContractSpecError, match="no \\[contracts\\.NIFTY\\] section and no \\[risk\\]"):
            lot_size_for("NIFTY", cfg=cfg)

    def test_no_backend_module_reads_the_alias(self):
        hits = []
        for py in (ROOT / "backend").rglob("*.py"):
            if py.name == "settings.py" or py == ROOT / "backend" / "api" / "routes" / "contracts.py":
                continue   # settings syncs the alias; /api/contracts reports it under "deprecated"
            if "risk.lot_size" in py.read_text():
                hits.append(str(py.relative_to(ROOT)))
        assert hits == []
        assert "lot_size" not in (ROOT / "scripts" / "rebuild_derived.py").read_text()


# ── 5. a lot-size change in CONFIG flows through sizing ───────────────────────

def _cfg_with_lot(lot_size: int) -> Settings:
    """Real config with the NIFTY lot size rewritten to `lot_size` in a dated
    record, and enough capital that sizing is non-degenerate."""
    data = _config_dict()
    data["contracts"]["NIFTY"]["history"] = [
        {"effective_from": dt.date(2026, 1, 1), "lot_size": lot_size, "strike_step": 50}]
    data["risk"].pop("lot_size", None)
    data["risk"]["capital"] = 50_000_000
    return Settings(**data)


class TestLotSizeFlowsThroughSizing:

    def _candidate(self, cfg):
        from tests.test_m5 import _make_snap, _standard_rows
        from backend.quant.strategies import build_iron_fly
        snap, rows = _make_snap(), _standard_rows()
        cand = build_iron_fly(snap, rows, cfg)
        assert cand is not None
        return snap, rows, cand

    @pytest.mark.parametrize("lot", [65, 75, 25])
    def test_enumerator_sizes_with_the_configured_lot(self, lot):
        from backend.quant.enumerator import evaluate_candidate
        cfg = _cfg_with_lot(lot)
        snap, rows, cand = self._candidate(cfg)
        ec = evaluate_candidate(cand, snap, rows, cfg)
        budget = cfg.risk.capital * cfg.risk.risk_per_trade
        assert ec.lot_size == lot
        assert ec.n_lots == int(budget / (cand.max_loss * lot))
        assert ec.capital_at_risk == pytest.approx(cand.max_loss * lot * ec.n_lots)

    def test_bigger_lot_means_fewer_lots_same_code(self):
        from backend.quant.enumerator import evaluate_candidate
        snap, rows, cand = self._candidate(_cfg_with_lot(65))
        n65 = evaluate_candidate(cand, snap, rows, _cfg_with_lot(65)).n_lots
        n130 = evaluate_candidate(cand, snap, rows, _cfg_with_lot(130)).n_lots
        assert n65 >= 2 and n130 == n65 // 2

    def test_eligibility_portfolio_layer_sees_the_configured_lot(self):
        from backend.quant.enumerator import evaluate_candidate, candidate_to_dict
        from backend.quant.eligibility import evaluate
        from tests.test_eligibility import _feats, FRESH, EMPTY_BOOK
        for lot in (65, 75):
            cfg = _cfg_with_lot(lot)
            snap, rows, cand = self._candidate(cfg)
            ec = evaluate_candidate(cand, snap, rows, cfg)
            dec = evaluate(ec, features=_feats(), data_status=FRESH, portfolio=EMPTY_BOOK, cfg=cfg)
            detail = dec.to_dict()["layers"]["portfolio_approval"]["detail"]
            assert detail["candidate_capital_at_risk_inr"] == pytest.approx(cand.max_loss * lot * ec.n_lots)
            assert candidate_to_dict(ec)["lot_size"] == lot

    def test_backtest_config_reads_the_spec(self, monkeypatch):
        from backend.quant.backtest import BacktestConfig
        base = BacktestConfig()
        assert base.lot_size == lot_size_for() and base.strike_step == strike_step_for()
        assert base.expiry_weekday == expiry_weekday_for() and base.symbol == "NIFTY"
        cfg75 = _cfg_with_lot(75)
        monkeypatch.setattr(settings_mod, "get_settings", lambda *a, **k: cfg75)
        assert BacktestConfig().lot_size == 75
        # an explicit value is still honoured (tests pass their own)
        assert BacktestConfig(lot_size=65).lot_size == 65

    def test_backtest_refuses_without_a_strike_step(self, monkeypatch):
        from backend.quant.backtest import BacktestConfig
        data = _config_dict()
        data["contracts"]["NIFTY"]["history"] = [{"effective_from": dt.date(2026, 1, 1), "lot_size": 65}]
        data["risk"].pop("lot_size", None)
        monkeypatch.setattr(settings_mod, "get_settings", lambda *a, **k: Settings(**data))
        with pytest.raises(ContractSpecError, match="strike_step"):
            BacktestConfig()

    def test_recommender_gate_uses_the_configured_lot(self):
        from backend.quant.recommender import build_recommendation
        from tests.test_m5 import _make_features
        snap, rows, _ = self._candidate(_cfg_with_lot(65))
        for lot in (65, 75):
            cfg = _cfg_with_lot(lot)
            rec = build_recommendation(snap, rows, _make_features(), cfg)
            assert rec.status == "ok" and rec.top is not None
            assert rec.top["capital_at_risk"] == pytest.approx(
                rec.top["max_loss"] * lot * rec.top["n_lots"], rel=1e-3)


# ── 6. positions / journal / importer use the lot size of the entry date ──────

def _db(tmp_path, name="c.db"):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from backend.db.models import Base
    eng = create_engine(f"sqlite:///{tmp_path / name}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(eng)
    return sessionmaker(bind=eng)


class TestPositionsAndJournal:

    def test_lot_size_of_position_is_as_of_its_entry_date(self):
        from backend.api.routes.positions import _lot_size_of
        cfg = _settings_with_history(TWO_RECORDS)
        p = types.SimpleNamespace(symbol="NIFTY", entry_date="2026-06-01", opened_ist=None)
        assert _lot_size_of(p, cfg) == 65
        p.entry_date = "2027-06-01"
        assert _lot_size_of(p, cfg) == 75
        p.entry_date = "2025-06-01"
        with pytest.raises(ContractSpecError):
            _lot_size_of(p, cfg)

    def test_is_expired_uses_the_settlement_time(self):
        from backend.api.routes.positions import _is_expired
        import pytz
        ist = pytz.timezone("Asia/Kolkata")
        d = dt.date(2026, 11, 17)
        assert not _is_expired(d.isoformat(), ist.localize(dt.datetime(2026, 11, 17, 15, 29)))
        assert _is_expired(d.isoformat(), ist.localize(dt.datetime(2026, 11, 17, 15, 31)))

    def test_portfolio_summary_scales_each_position_by_its_own_lot(self, tmp_path, monkeypatch):
        from backend.db.models import Position
        from backend.api.routes.killswitch import _portfolio_summary
        cfg = _settings_with_history(TWO_RECORDS)
        monkeypatch.setattr(settings_mod, "get_settings", lambda *a, **k: cfg)
        S = _db(tmp_path)
        far = (dt.date.today() + dt.timedelta(days=400)).isoformat()
        with S() as s:
            s.add(Position(strategy="iron_fly", symbol="NIFTY", expiry=far, status="paper",
                           n_lots=2, max_loss_pts=100.0, entry_date="2026-06-01"))
            s.add(Position(strategy="iron_fly", symbol="NIFTY", expiry=far, status="paper",
                           n_lots=1, max_loss_pts=100.0, entry_date="2027-06-01"))
            s.add(Position(strategy="iron_fly", symbol="NIFTY", expiry=far, status="paper",
                           n_lots=1, max_loss_pts=100.0, entry_date="2025-06-01"))
            s.commit()
            out = _portfolio_summary(s)
        lots = {p["n_lots"]: p for p in out["positions"]}
        assert lots[2]["lot_size"] == 65 and lots[2]["capital_at_risk_inr"] == 100.0 * 2 * 65
        by_lot = sorted(p["lot_size"] for p in out["positions"] if p["lot_size"])
        assert by_lot == [65, 75]
        assert out["total_capital_at_risk_inr"] == pytest.approx(100.0 * 2 * 65 + 100.0 * 1 * 75)
        # the 2025 trade has no lot size on file: reported, not guessed
        assert len(out["spec_errors"]) == 1
        assert any(p["capital_at_risk_inr"] is None for p in out["positions"])

    def test_manual_position_refuses_an_entry_date_with_no_lot_size(self, tmp_path, monkeypatch):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from backend.db.session import get_db
        from backend.api.routes import positions as positions_routes
        cfg = _settings_with_history(TWO_RECORDS)
        monkeypatch.setattr(positions_routes, "get_settings", lambda *a, **k: cfg)
        S = _db(tmp_path)
        app = FastAPI(); app.include_router(positions_routes.router, prefix="/api")

        def override():
            with S() as s:
                yield s
        app.dependency_overrides[get_db] = override
        body = {"strategy_name": "iron_fly", "expiry_date": "2025-07-29", "n_lots": 1,
                "entry_credit": 300.0, "max_loss_pts": 900.0, "entry_date": "2025-07-01"}
        with TestClient(app) as c:
            r = c.post("/api/positions/manual", json=body)
            assert r.status_code == 422 and "not on file for 2025-07-01" in r.json()["detail"]
            body.update(expiry_date="2026-07-28", entry_date="2026-07-01")
            r = c.post("/api/positions/manual", json=body)
            assert r.status_code == 201 or r.status_code == 200
            assert r.json()["capital_at_risk_inr"] == pytest.approx(900.0 * 65)

    def test_importer_uses_the_dated_spec_when_the_row_has_no_lot_size(self, tmp_path, monkeypatch):
        from backend.quant.importer import import_trades
        from backend.db.models import Position
        cfg = _settings_with_history(TWO_RECORDS)
        monkeypatch.setattr(settings_mod, "get_settings", lambda *a, **k: cfg)
        S = _db(tmp_path, "imp.db")
        rec = {"strategy_name": "iron_fly", "expiry": "2027-02-23", "opened_date": "2027-02-01",
               "n_lots": 1, "entry_credit": 100.0, "exit_debit": 40.0, "closed_date": "2027-02-10",
               "lot_size": None}
        with S() as s:
            assert import_trades([rec], s, cfg.costs) == 1
            pos = s.query(Position).first()
            assert pos.realized_pnl == pytest.approx(60.0 * 75)
        rec2 = {**rec, "opened_date": "2025-02-01", "expiry": "2025-02-25", "closed_date": None}
        with S() as s, pytest.raises(ValueError, match="not on file for 2025-02-01"):
            import_trades([rec2], s, cfg.costs)


# ── 7. API ────────────────────────────────────────────────────────────────────

@pytest.fixture
def client(tmp_path):
    from fastapi.testclient import TestClient
    from backend.main import app
    from backend.db.session import get_db
    S = _db(tmp_path, "api.db")

    def override():
        with S() as s:
            yield s
    app.dependency_overrides[get_db] = override
    # NOT `with TestClient(app)`: that runs the production lifespan — it starts
    # the APScheduler, queues `_startup_refresh` (network OHLC refresh, then
    # refresh_all_chains) and stops with shutdown(wait=False), so the job kept
    # running in a pool thread after the test, against whatever feed / clock /
    # session later tests installed (it caused the order-dependent fetch-count
    # flake in tests/test_decision_capture.py::TestPolling).  These tests only
    # need the routes, with get_db overridden.
    import backend.main as main_mod
    sched_before = main_mod._scheduler
    c = TestClient(app)
    try:
        yield c
    finally:
        app.dependency_overrides.pop(get_db, None)
    assert main_mod._scheduler is sched_before, "the API client must not start the app's scheduler"


class TestApi:

    def test_get_contracts(self, client):
        body = client.get("/api/contracts").json()
        spec = spec_for()
        assert body["primary_symbol"] == "NIFTY"
        assert body["symbols"]["NIFTY"]["lot_size"] == spec.lot_size
        assert body["symbols"]["NIFTY"]["strike_step"] == spec.strike_step
        assert body["symbols"]["NIFTY"]["settlement_time"] == "15:30"
        assert body["symbols"]["NIFTY"]["history"]
        assert body["clocks"] == {"trading_weighted_252": 252.0, "calendar_act365": 365.0}
        assert body["pricing_inputs"]["r"] == get_settings().quant.r
        assert body["session_ist"]["close"] == "15:30"
        assert body["deprecated"]["risk.lot_size"] == spec.lot_size

    def test_get_contract_dated_and_unknown(self, client):
        assert client.get("/api/contracts/BANKNIFTY").status_code == 404
        # a date before the earliest dated record (2021-01-01 since D1) is not covered
        r = client.get("/api/contracts/NIFTY?as_of=2020-06-01")
        assert r.status_code == 200 and r.json()["spec"]["lot_size"] is None
        assert r.json()["spec"]["covered"] is False
        assert client.get("/api/contracts?as_of=nope").status_code == 422

    def test_killswitch_portfolio_keeps_lot_size_and_adds_contract(self, client):
        body = client.get("/api/killswitch/portfolio").json()
        assert body["lot_size"] == spec_for().lot_size
        assert body["contract"]["lot_size"] == body["lot_size"]
        assert body["contract"]["strike_step"] == spec_for().strike_step
        assert "capital" in body and "risk_budget_pct" in body

    def test_definitions_carry_contract_entries(self, client):
        from backend.quant.definitions import DEFINITIONS_VERSION
        body = client.get("/api/definitions").json()
        for name in ("contract_lot_size", "contract_strike_step", "contract_tick_size", "contract_settlement"):
            assert name in body["metrics"]
        assert body["definitions_version"] == DEFINITIONS_VERSION == "1.3.0"


# ── 8. calendar / pricing read the spec ───────────────────────────────────────

class TestCalendarAndPricing:

    def test_monthly_expiry_follows_the_configured_weekday(self, monkeypatch):
        from backend.feed import calendar as cal
        # February 2026 has no NSE holiday, so no roll-back muddies the rule
        assert cal.nifty_monthly_expiry(2026, 2) == dt.date(2026, 2, 24)             # last Tuesday
        assert cal.nifty_monthly_expiry(2026, 2, weekday=3) == dt.date(2026, 2, 26)  # last Thursday
        # March 2026: 31 Mar (Tue) is a holiday → rolls back to Mon 30 Mar
        assert cal.nifty_monthly_expiry(2026, 3) == dt.date(2026, 3, 30)
        thu = _settings_with_history([{"effective_from": dt.date(2020, 1, 1), "lot_size": 65,
                                       "strike_step": 50, "expiry_weekday": "thursday"}])
        monkeypatch.setattr(settings_mod, "get_settings", lambda *a, **k: thu)
        assert cal.expiry_weekday() == 3
        assert all(d.weekday() == 3 or not cal.is_trading_day(d + dt.timedelta(days=1))
                   for d in cal.nifty_weekly_expiries_in_month(2026, 2))

    def test_backtest_last_expiry_weekday_matches_calendar_rule(self):
        from backend.quant.backtest import _last_tuesday, _last_expiry_weekday
        from backend.feed.calendar import _last_weekday_of_month
        assert _last_tuesday(2026, 2) == _last_weekday_of_month(2026, 2, expiry_weekday_for()) == dt.date(2026, 2, 24)
        assert _last_expiry_weekday(2026, 2, 3) == dt.date(2026, 2, 26)

    def test_time_to_expiry_ends_at_the_settlement_time(self):
        from backend.quant import pricing
        settle = settlement_time_for()
        at = dt.datetime.combine(dt.date(2026, 11, 17), settle)
        assert pricing.time_to_expiry(at, "2026-11-17", convention=pricing.T_CALENDAR) == 0.0
        before = at - dt.timedelta(minutes=5)
        assert pricing.time_to_expiry(before, "2026-11-17", convention=pricing.T_CALENDAR) == pytest.approx(300 / (365 * 86400))

    def test_session_close_has_one_definition(self):
        from backend.feed.calendar import SESSION_CLOSE, CLOSING_PRINT_GRACE
        from backend.quant import pipeline, pricing
        from backend import main as main_mod
        assert pipeline._SESSION_CLOSE_HHMM == SESSION_CLOSE.strftime("%H:%M")
        assert pipeline._LAST_INTRADAY_HHMM == CLOSING_PRINT_GRACE.strftime("%H:%M")
        assert pricing.EXPIRY_CLOSE_IST == SESSION_CLOSE
        assert main_mod._CLOSE_GRACE == CLOSING_PRINT_GRACE
        for py in (ROOT / "backend").rglob("*.py"):
            if py.name in ("calendar.py", "ohlc.py"):
                continue
            assert "dt.time(15, 30)" not in py.read_text(), py
            assert "T15:30:00" not in py.read_text(), py


# ── 9. frontend ───────────────────────────────────────────────────────────────

class TestFrontend:
    @pytest.fixture(autouse=True)
    def _page(self):
        self.html = (ROOT / "frontend" / "index.html").read_text()

    def test_contract_facts_come_from_the_api(self):
        assert "let _LOT_SIZE = null" in self.html
        assert "let _CONTRACT = null" in self.html
        assert "api('/api/contracts')" in self.html
        assert "loadContracts()" in self.html

    def test_no_contract_literals_in_js(self):
        js = self.html[self.html.find("<script>"):]
        assert re.search(r"/\s*50\)\s*\*\s*50", js) is None, "strike step 50 literal"
        assert re.search(r"\b365\b\s*/", js) is None and re.search(r"/\s*365\b", js) is None, "365 day-count literal"
        assert "r=0.065" not in js and "q=0.013" not in js
        assert 'step="50"' not in self.html
        assert re.search(r"_LOT_SIZE\s*\|\|\s*65", js) is None

    def test_no_bs_fallback_remains(self):
        # S3 removed the client-side Black-Scholes condor fallback outright;
        # a row without a ticket is rendered as such (tests/test_frontend_canonical.py).
        js = self.html[self.html.find("<script>"):]
        assert "function buildCondorFromBS" not in js
        assert "_bsPrice" not in js and "_normCDF" not in js
        assert "dteCal||30" not in js
