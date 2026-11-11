"""
tests/test_adversarial_review.py — edge cases found while trying to break the
risk classifier, the eligibility layers and the recommend / score routes.

  • a 1×2 calendar (sell two near, buy one far at the same strike) is net
    short an option: it must not be reported as defined-risk
  • zero-credit and credit-wider-than-wing structures
  • the kill switch reaches /api/strategy/score's decision and /api/recommend
  • /api/recommend with no feature row at all is no_trade, not ok
  • a GREEN path through both routes once capital allows one lot
  • a serialised ranked[] entry re-evaluates to the same verdict
"""
from __future__ import annotations

import datetime as dt
import math
import types

import pytest

from backend.quant.eligibility import (
    AMBER, GREEN, NO_TRADE, PAPER_ONLY, RED, evaluate,
)
from backend.quant.risk_profile import classify_structure, sizing_max_loss
from backend.quant.enumerator import evaluate_candidate
from backend.quant.strategies import build_iron_fly

from tests.test_m5 import _make_cfg, _make_snap, _standard_rows
from tests.test_eligibility import _feats, _cfg, FRESH, EMPTY_BOOK


def _leg(k, t, a, q=1, exp=None):
    d = {"strike": k, "opt_type": t, "action": a, "qty": q}
    if exp:
        d["expiry"] = exp
    return d


# ── classifier edge cases ──────────────────────────────────────────────────────

class TestClassifierEdges:

    def test_1x2_call_calendar_is_not_defined_risk(self):
        # sell 2 near-dated calls, buy 1 far-dated call, same strike, net debit:
        # one call is naked, so the loss is unlimited on the upside.
        rp = classify_structure(
            [_leg(25000, "CE", "sell", 2, "2026-11-11"),
             _leg(25000, "CE", "buy", 1, "2026-11-25")], -50.0)
        assert rp.category == "calendar"
        assert rp.max_loss_kind == "unlimited_upside"
        assert not rp.is_defined_risk
        assert rp.contractual_max_loss is None
        assert sizing_max_loss(rp) == math.inf

    def test_two_shorts_one_long_same_strike_calendar_not_covered(self):
        rp = classify_structure(
            [_leg(25000, "PE", "sell", 1, "2026-11-11"),
             _leg(25000, "PE", "sell", 1, "2026-11-11"),
             _leg(25000, "PE", "buy", 1, "2026-11-25")], -30.0)
        assert not rp.is_defined_risk
        assert rp.max_loss_kind == "unlimited_downside"

    def test_fully_covered_calendar_still_defined(self):
        rp = classify_structure(
            [_leg(25000, "CE", "sell", 2, "2026-11-11"),
             _leg(25000, "CE", "buy", 2, "2026-11-25")], -80.0)
        assert rp.is_defined_risk and rp.contractual_max_loss == 80.0

    def test_zero_credit_short_straddle_is_unlimited_both(self):
        rp = classify_structure([_leg(25000, "CE", "sell"), _leg(25000, "PE", "sell")], 0.0)
        assert rp.max_loss_kind == "unlimited_both"
        assert rp.breakevens == [25000.0]
        assert rp.max_profit == 0.0

    def test_iron_fly_credit_wider_than_wing_sizes_to_zero_lots(self):
        legs = [_leg(25000, "CE", "sell"), _leg(25000, "PE", "sell"),
                _leg(25500, "CE", "buy"), _leg(24500, "PE", "buy")]
        rp = classify_structure(legs, 600.0)
        assert rp.is_defined_risk and rp.contractual_max_loss == 0.0
        # a zero cap must never size to lots: the sizer treats it as degenerate
        assert sizing_max_loss(rp) == 0.0

    def test_single_naked_put_theoretical_bound_is_strike_minus_credit(self):
        rp = classify_structure([_leg(24000, "PE", "sell")], 150.0, spot=25000)
        assert rp.max_loss_kind == "unlimited_downside"
        assert rp.theoretical_max_loss == 24000 - 150
        assert rp.contractual_max_loss is None
        assert rp.breakevens == [23850.0]


# ── eligibility edge cases ─────────────────────────────────────────────────────

class TestEligibilityEdges:

    def test_nan_vrp_is_treated_as_missing(self):
        from tests.test_eligibility import _ec
        d = evaluate(_ec(), features=_feats(vrp=float("nan")), data_status=FRESH,
                     portfolio=EMPTY_BOOK, cfg=_cfg())
        assert d.final == RED
        assert any("unavailable" in r for r in d.reasons_against)

    def test_missing_cfg_blocks_on_zero_budget_not_crash(self):
        from tests.test_eligibility import _ec
        d = evaluate(_ec(), features=_feats(), data_status=FRESH, portfolio=EMPTY_BOOK, cfg=None)
        assert d.final == RED
        assert any("per-trade budget" in r for r in d.reasons_against)

    def test_degenerate_zero_max_loss_fly_is_red_via_sizing(self):
        # credit > wing width → contractual cap 0 → evaluate_candidate sizes 0 lots
        snap, rows, cfg = _make_snap(), _standard_rows(), _make_cfg(capital=50_000_000)
        cand = build_iron_fly(snap, rows, cfg) if build_iron_fly.__code__.co_argcount >= 3 \
            else build_iron_fly(snap, rows)
        assert cand is not None
        cand.max_loss = 0.0
        ec = evaluate_candidate(cand, snap, rows, cfg)
        assert ec.n_lots == 0 and ec.capital_at_risk == 0.0
        d = evaluate(ec, features=_feats(), data_status=FRESH, portfolio=EMPTY_BOOK, cfg=_cfg())
        assert d.final == RED
        assert any("n_lots" in r for r in d.reasons_against)


# ── routes ─────────────────────────────────────────────────────────────────────

def _build_api(tmp_path, monkeypatch, *, features: dict | None, killswitch: bool = False):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    import pytz
    from backend.db.models import (Base, ChainSnapshot, ChainRow, FeatureSnapshot,
                                   DailyOHLC, KillswitchState)
    from backend.db.session import get_db
    from backend.api.routes import features as features_routes
    from backend.api.routes import recommend as recommend_routes
    import backend.api.common as common

    engine = create_engine(f"sqlite:///{tmp_path / 'adv.db'}",
                           connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    now = pytz.timezone("Asia/Kolkata").localize(dt.datetime(2026, 11, 9, 14, 0, 0))
    monkeypatch.setattr(common, "now_ist", lambda: now)

    with Session() as s:
        snap = ChainSnapshot(
            ts_utc="2026-11-09T08:25:00", ts_ist="2026-11-09T13:55:00+05:30",
            symbol="NIFTY", expiry="2026-11-17", spot=24000.0, forward=24100.0,
            india_vix=17.4, r=0.065, dte_cal=8.0, dte_eff=0.02, source="test", status="ok",
        )
        s.add(snap); s.flush()
        for r in _standard_rows(24000.0):
            s.add(ChainRow(
                snapshot_id=snap.id, strike=r.strike, opt_type=r.opt_type,
                bid=r.bid, ask=r.ask, mid=r.mid, ltp=r.ltp, bid_qty=r.bid_qty, ask_qty=r.ask_qty,
                oi=r.oi, volume=r.volume, iv_own=r.iv_own,
                delta=r.delta, gamma=r.gamma, vega=r.vega, theta=r.theta,
            ))
        if features is not None:
            s.add(FeatureSnapshot(snapshot_id=snap.id, **features))
        if killswitch:
            s.add(KillswitchState(active=True, reason="test"))
        d = dt.date(2026, 10, 1)
        while d <= dt.date(2026, 11, 6):
            if d.weekday() < 5:
                s.add(DailyOHLC(symbol="NIFTY", date=d.isoformat(), open=24000, high=24100,
                                low=23900, close=24000))
            d += dt.timedelta(days=1)
        s.commit()

    app = FastAPI()
    app.include_router(features_routes.router, prefix="/api")
    app.include_router(recommend_routes.router, prefix="/api")

    def override_get_db():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = override_get_db
    return TestClient(app)


R1_FEATS = dict(iv_atm=0.19, rv_20=0.17, vrp=0.02, adx_14=15.0, eff_ratio=0.3, pin_score=0.6,
                ema_align=1, trend=0.01, regime="R1", regime_confidence=0.8)
R4_FEATS = dict(iv_atm=0.17, rv_20=0.17, vrp=0.0, adx_14=32.0, eff_ratio=0.7, pin_score=0.3,
                ema_align=1, trend=0.02, regime="R4", regime_confidence=0.7)


def _rich_settings(monkeypatch, capital=5_000_000):
    """config.toml's ₹5L × 2% cannot fund one lot; raise capital for the GREEN path."""
    import backend.settings as settings_mod
    from backend.api.routes import recommend as recommend_routes
    # The lot size is a contract fact ([contracts.NIFTY]), not a [risk] number:
    # carry the real config's contract specs so sizing can resolve it.
    cfg = settings_mod.Settings(risk=settings_mod.RiskSettings(capital=capital),
                                contracts=settings_mod.get_settings().contracts)
    monkeypatch.setattr(settings_mod, "get_settings", lambda *a, **k: cfg)
    monkeypatch.setattr(recommend_routes, "get_settings", lambda *a, **k: cfg)
    return cfg


class TestRoutesAdversarial:

    def test_killswitch_reaches_strategy_score_decision(self, tmp_path, monkeypatch):
        _rich_settings(monkeypatch)
        with _build_api(tmp_path, monkeypatch, features=R1_FEATS, killswitch=True) as api:
            body = api.get("/api/strategy/score", params={"symbol": "NIFTY"}).json()
            assert "error" not in body, body
            assert body["decision"]["final"] == NO_TRADE
            assert any("kill switch" in r for r in body["decision"]["reasons_against"])
            for e in body["eligibility"].values():
                assert e["layers"]["portfolio_approval"]["verdict"] == RED

            rec = api.get("/api/recommend", params={"symbol": "NIFTY"}).json()
            assert rec["status"] == "killswitch"
            assert rec["top"] is None and rec["ranked"] == []

    def test_recommend_without_any_feature_row_is_no_trade(self, tmp_path, monkeypatch):
        _rich_settings(monkeypatch)
        with _build_api(tmp_path, monkeypatch, features=None) as api:
            rec = api.get("/api/recommend", params={"symbol": "NIFTY"}).json()
            assert rec["status"] == "no_trade", rec.get("message")
            assert rec["top"] is None
            assert any("unavailable" in r for r in rec["decision"]["reasons_against"])
            assert rec["ranked"] and all(not d["gated"] for d in rec["ranked"])
            score = api.get("/api/strategy/score", params={"symbol": "NIFTY"}).json()
            assert "error" in score

    def test_green_path_through_both_routes(self, tmp_path, monkeypatch):
        _rich_settings(monkeypatch)
        with _build_api(tmp_path, monkeypatch, features=R1_FEATS) as api:
            rec = api.get("/api/recommend", params={"symbol": "NIFTY"}).json()
            assert rec["status"] == "ok", rec.get("message")
            assert rec["decision"]["final"] in (GREEN, AMBER)
            assert rec["decision"]["structure"] == rec["top"]["name"]
            assert rec["decision"]["execution"] == PAPER_ONLY
            assert rec["top"]["risk_profile"]["max_loss_kind"] == "defined"
            assert rec["top"]["max_loss"] is not None and rec["top"]["n_lots"] >= 1
            # every ranked entry's gated flag agrees with its decision
            for d in rec["ranked"]:
                assert d["gated"] == d["eligibility"]["tradeable"]
                if d["risk_profile"]["max_loss_kind"] != "defined":
                    # never tradeable; max_loss is the theoretical bound or null
                    assert not d["gated"]
                    assert d["risk_profile"]["contractual_max_loss"] is None
                    tml = d["risk_profile"]["theoretical_max_loss"]
                    assert d["max_loss"] is None or abs(d["max_loss"] - tml) < 0.01

            score = api.get("/api/strategy/score", params={"symbol": "NIFTY"}).json()
            assert "error" not in score, score
            dec = score["decision"]
            assert dec["final"] in (GREEN, AMBER), dec
            assert dec["structure"] in ("iron_fly", "iron_condor")
            assert score["eligibility"][dec["structure"]]["tradeable"] is True
            for name, t in (("iron_fly", score["fly_ticket"]), ("iron_condor", score["condor_ticket"])):
                if t:
                    assert t["risk_profile"]["max_loss_kind"] == "defined"
                    assert abs(t["max_loss"] - t["risk_profile"]["contractual_max_loss"]) < 0.01

    def test_r4_route_decision_has_structure_none_and_reasons(self, tmp_path, monkeypatch):
        _rich_settings(monkeypatch)
        with _build_api(tmp_path, monkeypatch, features=R4_FEATS) as api:
            score = api.get("/api/strategy/score", params={"symbol": "NIFTY"}).json()
            assert score["decision"]["final"] == NO_TRADE
            assert score["decision"]["structure"] is None
            assert any("R4" in r for r in score["decision"]["reasons_against"])
            # the relative ranking still names a winner — ranking is not permission
            assert score["ranking_leader"] in ("iron_fly", "iron_condor")
            assert score["ranking_leader_blocked"] is True
            assert score["recommendation"] is None

    def test_serialised_ranked_entry_reevaluates_to_same_verdict(self, tmp_path, monkeypatch):
        cfg = _rich_settings(monkeypatch)
        with _build_api(tmp_path, monkeypatch, features=R1_FEATS) as api:
            rec = api.get("/api/recommend", params={"symbol": "NIFTY"}).json()
            feats = types.SimpleNamespace(**R1_FEATS)
            for d in rec["ranked"]:
                again = evaluate(d, features=feats, data_status=FRESH, portfolio=EMPTY_BOOK, cfg=cfg)
                assert again.final == d["eligibility"]["final"], d["name"]
