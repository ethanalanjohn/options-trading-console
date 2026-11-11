"""
tests/test_eligibility.py — ranking is separate from permission.

Pins quant/eligibility.py:
  • each layer in isolation with synthetic inputs
  • R4 + short gamma → RED; VRP None → RED; stale data → RED
  • a GREEN path; AMBER on low regime confidence
  • NO_TRADE aggregation of the best three by rank
  • build_recommendation / /api/recommend return no_trade when every
    candidate fails, and /api/strategy/score carries eligibility + decision
"""
from __future__ import annotations

import datetime as dt
import json
import types

import pytest

from backend.quant.eligibility import (
    AMBER, GREEN, NO_TRADE, PAPER_ONLY, RED,
    EligibilityDecision, decide, evaluate, no_trade,
    layer_market_suitability, layer_portfolio_approval, layer_trade_eligibility,
    _view,
)
from backend.quant.enumerator import EvaluatedCandidate
from backend.quant.recommender import build_recommendation
from backend.quant.strategies import Leg, StrategyCandidate
from backend.settings import EligibilitySettings, RiskSettings

# Reuse the chain / cfg helpers the recommender tests already use.
from tests.test_m5 import _make_cfg, _make_snap, _standard_rows


# ── synthetic inputs ───────────────────────────────────────────────────────────

def _fly(credit=400.0, max_loss=1100.0, prices=(315.0, 289.0, 224.0, 206.0)):
    legs = [Leg(24000, "CE", "sell"), Leg(24000, "PE", "sell"),
            Leg(25450, "CE", "buy"), Leg(22550, "PE", "buy")]
    return StrategyCandidate(
        name="iron_fly_6pct", legs=legs, net_credit=credit, max_profit=credit,
        max_loss=max_loss, be_lower=23600.0, be_upper=24400.0,
        direction="neutral", premium_type="credit", leg_prices=list(prices),
    )


def _vertical(direction="bullish", debit=False):
    if direction == "bullish" and not debit:          # bull put spread (credit)
        legs = [Leg(23750, "PE", "sell"), Leg(23250, "PE", "buy")]
        credit = 80.0
    elif direction == "bearish" and not debit:        # bear call spread (credit)
        legs = [Leg(24250, "CE", "sell"), Leg(24750, "CE", "buy")]
        credit = 80.0
    elif direction == "bullish":                      # bull call spread (debit)
        legs = [Leg(24250, "CE", "buy"), Leg(24750, "CE", "sell")]
        credit = -120.0
    else:                                             # bear put spread (debit)
        legs = [Leg(23750, "PE", "buy"), Leg(23250, "PE", "sell")]
        credit = -120.0
    return StrategyCandidate(
        name=f"{direction}_vertical", legs=legs, net_credit=credit,
        max_profit=abs(credit), max_loss=500.0 - abs(credit), be_lower=None, be_upper=None,
        direction=direction, premium_type="debit" if debit else "credit",
        leg_prices=[100.0, 20.0],
    )


def _straddle():
    legs = [Leg(24000, "CE", "buy"), Leg(24000, "PE", "buy")]
    return StrategyCandidate(
        name="long_straddle", legs=legs, net_credit=-600.0, max_profit=5000.0,
        max_loss=600.0, be_lower=23400.0, be_upper=24600.0,
        direction="neutral", premium_type="debit", leg_prices=[315.0, 285.0],
    )


def _ec(cand=None, n_lots=1, liquid=True, lot_size=65):
    cand = cand or _fly()
    return EvaluatedCandidate(
        candidate=cand, liquid=liquid,
        liquidity_failures=[] if liquid else ["sell 24000CE: spread_pct 0.08 > 0.04"],
        cost=None, n_lots=n_lots,
        capital_at_risk=cand.max_loss * lot_size * n_lots,
    )


def _feats(vrp=0.02, regime="R1", confidence=0.75, ema_align=1, trend=0.01):
    return types.SimpleNamespace(vrp=vrp, regime=regime, regime_confidence=confidence,
                                 ema_align=ema_align, trend=trend)


def _cfg(capital=5_000_000, risk_per_trade=0.02, max_pos=3, **elig):
    return types.SimpleNamespace(
        risk=RiskSettings(capital=capital, risk_per_trade=risk_per_trade,
                          lot_size=65, max_concurrent_positions=max_pos),
        eligibility=EligibilitySettings(**elig),
    )


FRESH = {"blocked": False, "blocked_reason": None}
STALE = {"blocked": True, "blocked_reason": "data stale"}
EMPTY_BOOK = {"open_positions": 0, "expired_unclosed_ids": [],
              "total_capital_at_risk_inr": 0.0, "killswitch_active": False}


# ── layer 2: market suitability ────────────────────────────────────────────────

class TestMarketSuitability:

    def _layer(self, cand, feats, cfg=None):
        return layer_market_suitability(_view(cand), feats, cfg or _cfg())

    def test_short_gamma_green_in_r1_with_positive_vrp(self):
        L = self._layer(_fly(), _feats(vrp=0.02, regime="R1"))
        assert L.verdict == GREEN and L.reasons_against == []
        assert any("R1" in r for r in L.reasons_for)

    def test_short_gamma_green_in_r2_with_positive_vrp(self):
        assert self._layer(_fly(), _feats(vrp=0.005, regime="R2")).verdict == GREEN

    @pytest.mark.parametrize("regime", ["R4", "R5", "R6"])
    def test_short_gamma_red_in_adverse_regimes(self, regime):
        L = self._layer(_fly(), _feats(vrp=0.03, regime=regime))
        assert L.verdict == RED
        assert any(regime in r and "adverse" in r for r in L.reasons_against)

    @pytest.mark.parametrize("regime", ["R3", "R7", "R8"])
    def test_short_gamma_amber_in_marginal_regimes(self, regime):
        L = self._layer(_fly(), _feats(vrp=0.03, regime=regime))
        assert L.verdict == AMBER

    def test_short_gamma_red_when_vrp_none(self):
        L = self._layer(_fly(), _feats(vrp=None, regime="R1"))
        assert L.verdict == RED
        assert any("unavailable" in r for r in L.reasons_against)

    @pytest.mark.parametrize("vrp", [0.0, -0.01])
    def test_short_gamma_red_when_vrp_not_positive(self, vrp):
        L = self._layer(_fly(), _feats(vrp=vrp, regime="R1"))
        assert L.verdict == RED
        assert any("no premium edge" in r for r in L.reasons_against)

    def test_short_gamma_amber_on_low_confidence(self):
        L = self._layer(_fly(), _feats(vrp=0.02, regime="R1", confidence=0.4))
        assert L.verdict == AMBER
        assert any("confidence" in r for r in L.reasons_against)

    def test_regime_unknown_is_amber_not_green(self):
        assert self._layer(_fly(), _feats(vrp=0.02, regime=None)).verdict == AMBER

    def test_thresholds_are_config_driven(self):
        # Move R4 out of the red list and require VRP > 1 vol pt
        cfg = _cfg(short_gamma_red_regimes=["R5"], short_gamma_amber_regimes=["R4"],
                   short_gamma_vrp_min_vol_pts=1.0)
        assert self._layer(_fly(), _feats(vrp=0.02, regime="R4"), cfg).verdict == AMBER
        assert self._layer(_fly(), _feats(vrp=0.005, regime="R1"), cfg).verdict == RED

    def test_directional_red_when_fighting_trend(self):
        L = self._layer(_vertical("bearish", debit=True), _feats(vrp=0.01, ema_align=1))
        assert L.verdict == RED
        assert any("fights the trend" in r for r in L.reasons_against)

    def test_directional_green_when_aligned(self):
        L = self._layer(_vertical("bullish", debit=True), _feats(vrp=0.01, regime="R3", ema_align=1))
        assert L.verdict == GREEN

    def test_directional_amber_in_r7(self):
        L = self._layer(_vertical("bullish", debit=True), _feats(vrp=0.01, regime="R7", ema_align=1))
        assert L.verdict == AMBER

    def test_directional_uses_trend_sign_when_ema_align_missing(self):
        L = self._layer(_vertical("bullish", debit=True), _feats(vrp=0.01, regime="R3", ema_align=None, trend=-0.02))
        assert L.verdict == RED

    def test_directional_red_when_trend_unknown(self):
        L = self._layer(_vertical("bullish", debit=True), _feats(vrp=0.01, regime="R3", ema_align=None, trend=None))
        assert L.verdict == RED

    def test_directional_credit_still_needs_premium_edge(self):
        L = self._layer(_vertical("bullish"), _feats(vrp=-0.01, regime="R3", ema_align=1))
        assert L.verdict == RED
        assert any("no premium edge" in r for r in L.reasons_against)

    def test_long_gamma_red_when_vol_rich(self):
        L = self._layer(_straddle(), _feats(vrp=0.03, regime="R5"))
        assert L.verdict == RED
        assert any("paying rich vol" in r for r in L.reasons_against)

    def test_long_gamma_amber_otherwise(self):
        L = self._layer(_straddle(), _feats(vrp=-0.01, regime="R5"))
        assert L.verdict == AMBER


# ── layer 3: trade eligibility ─────────────────────────────────────────────────

class TestTradeEligibility:

    def test_green_path(self):
        L = layer_trade_eligibility(_view(_ec()), FRESH)
        assert L.verdict == GREEN and L.reasons_against == []

    def test_stale_data_red(self):
        L = layer_trade_eligibility(_view(_ec()), STALE)
        assert L.verdict == RED
        assert any("data stale" in r for r in L.reasons_against)

    def test_illiquid_red(self):
        L = layer_trade_eligibility(_view(_ec(liquid=False)), FRESH)
        assert L.verdict == RED
        assert any("illiquid" in r for r in L.reasons_against)

    def test_undefined_risk_red(self):
        naked = StrategyCandidate(name="x", legs=[Leg(24700, "CE", "sell")], net_credit=100.0,
                                  max_profit=100.0, max_loss=float("inf"), be_lower=None,
                                  be_upper=None, leg_prices=[100.0])
        L = layer_trade_eligibility(_view(_ec(naked, n_lots=0)), FRESH)
        assert L.verdict == RED
        assert any("undefined risk" in r for r in L.reasons_against)

    def test_non_positive_credit_red(self):
        L = layer_trade_eligibility(_view(_ec(_fly(credit=0.0))), FRESH)
        assert L.verdict == RED
        assert any("net credit" in r for r in L.reasons_against)

    def test_zero_lots_red(self):
        L = layer_trade_eligibility(_view(_ec(n_lots=0)), FRESH)
        assert L.verdict == RED
        assert any("n_lots" in r for r in L.reasons_against)

    def test_missing_leg_price_red(self):
        L = layer_trade_eligibility(_view(_ec(_fly(prices=(315.0, None, 224.0, 206.0)))), FRESH)
        assert L.verdict == RED
        assert any("leg price missing" in r for r in L.reasons_against)

    def test_none_data_status_means_not_blocked(self):
        assert layer_trade_eligibility(_view(_ec()), None).verdict == GREEN


# ── layer 4: portfolio approval ────────────────────────────────────────────────

class TestPortfolioApproval:

    def test_green_with_empty_book(self):
        L = layer_portfolio_approval(_view(_ec()), EMPTY_BOOK, _cfg())
        assert L.verdict == GREEN

    def test_killswitch_red(self):
        L = layer_portfolio_approval(_view(_ec()), {**EMPTY_BOOK, "killswitch_active": True}, _cfg())
        assert L.verdict == RED
        assert any("kill switch" in r for r in L.reasons_against)

    def test_per_trade_budget_red(self):
        # 1 lot of a 1100-pt fly = ₹71,500 > ₹10,000 budget at ₹5L × 2 %
        L = layer_portfolio_approval(_view(_ec()), EMPTY_BOOK, _cfg(capital=500_000))
        assert L.verdict == RED
        assert any("per-trade budget" in r for r in L.reasons_against)

    def test_portfolio_budget_red(self):
        # budget: 5M × 2 % × 3 = ₹300k; book already carries ₹250k, fly adds ₹71.5k
        book = {**EMPTY_BOOK, "open_positions": 1, "total_capital_at_risk_inr": 250_000.0}
        L = layer_portfolio_approval(_view(_ec()), book, _cfg())
        assert L.verdict == RED
        assert any("portfolio budget" in r for r in L.reasons_against)

    def test_portfolio_budget_frac_config(self):
        book = {**EMPTY_BOOK, "open_positions": 1, "total_capital_at_risk_inr": 250_000.0}
        L = layer_portfolio_approval(_view(_ec()), book, _cfg(portfolio_budget_frac=0.10))
        assert L.verdict == GREEN

    def test_max_concurrent_positions_red(self):
        book = {**EMPTY_BOOK, "open_positions": 3}
        L = layer_portfolio_approval(_view(_ec()), book, _cfg(max_pos=3))
        assert L.verdict == RED
        assert any("max_concurrent_positions" in r for r in L.reasons_against)

    def test_expired_positions_do_not_count(self):
        book = {**EMPTY_BOOK, "open_positions": 3, "expired_unclosed_ids": [5]}
        L = layer_portfolio_approval(_view(_ec()), book, _cfg(max_pos=3))
        assert L.verdict == GREEN
        assert L.detail["open_positions"] == 2


# ── evaluate(): final verdict and serialisation ────────────────────────────────

class TestEvaluate:

    def test_green_path(self):
        d = evaluate(_ec(), features=_feats(), data_status=FRESH, portfolio=EMPTY_BOOK, cfg=_cfg())
        assert isinstance(d, EligibilityDecision)
        assert d.final == GREEN and d.tradeable
        assert d.reasons_against == []
        assert d.execution_approval.verdict == PAPER_ONLY

    def test_r4_short_gamma_is_red_overall(self):
        d = evaluate(_ec(), features=_feats(regime="R4"), data_status=FRESH, portfolio=EMPTY_BOOK, cfg=_cfg())
        assert d.final == RED
        assert d.market_suitability.verdict == RED
        assert d.trade_eligibility.verdict == GREEN
        assert d.portfolio_approval.verdict == GREEN

    def test_vrp_none_is_red_overall(self):
        d = evaluate(_ec(), features=_feats(vrp=None), data_status=FRESH, portfolio=EMPTY_BOOK, cfg=_cfg())
        assert d.final == RED

    def test_no_features_is_red_overall(self):
        d = evaluate(_ec(), features=None, data_status=FRESH, portfolio=EMPTY_BOOK, cfg=_cfg())
        assert d.final == RED

    def test_stale_data_is_red_overall(self):
        d = evaluate(_ec(), features=_feats(), data_status=STALE, portfolio=EMPTY_BOOK, cfg=_cfg())
        assert d.final == RED and d.trade_eligibility.verdict == RED

    def test_amber_overall_on_low_confidence(self):
        d = evaluate(_ec(), features=_feats(confidence=0.3), data_status=FRESH, portfolio=EMPTY_BOOK, cfg=_cfg())
        assert d.final == AMBER and d.tradeable

    def test_layers_are_independent(self):
        # Everything wrong at once: each layer reports its own failure
        d = evaluate(_ec(n_lots=0, liquid=False), features=_feats(vrp=None, regime="R5"),
                     data_status=STALE, portfolio={**EMPTY_BOOK, "killswitch_active": True}, cfg=_cfg())
        assert d.market_suitability.verdict == RED
        assert d.trade_eligibility.verdict == RED
        assert d.portfolio_approval.verdict == RED
        assert len(d.reasons_against) >= 5

    def test_accepts_serialised_candidate_dict(self):
        from backend.quant.enumerator import candidate_to_dict
        dd = candidate_to_dict(_ec())
        dd["score"] = {"composite": 77.0}
        d = evaluate(dd, features=_feats(), data_status=FRESH, portfolio=EMPTY_BOOK, cfg=_cfg())
        assert d.final == GREEN
        assert d.ranking.detail["composite"] == 77.0

    def test_to_dict_is_json_serialisable_and_complete(self):
        d = evaluate(_ec(), features=_feats(regime="R4"), data_status=FRESH, portfolio=EMPTY_BOOK, cfg=_cfg())
        out = json.loads(json.dumps(d.to_dict()))
        assert out["final"] == RED and out["tradeable"] is False
        assert set(out["layers"]) == {"ranking", "market_suitability", "trade_eligibility",
                                      "portfolio_approval", "execution_approval"}
        for L in out["layers"].values():
            assert {"verdict", "reasons_for", "reasons_against"} <= set(L)
        assert out["layers"]["execution_approval"]["verdict"] == PAPER_ONLY
        assert out["reasons_against"] == out["layers"]["market_suitability"]["reasons_against"]

    def test_partial_cfg_namespace_uses_defaults(self):
        cfg = types.SimpleNamespace(risk=types.SimpleNamespace(capital=5_000_000, risk_per_trade=0.02))
        d = evaluate(_ec(), features=_feats(), data_status=FRESH, portfolio=EMPTY_BOOK, cfg=cfg)
        assert d.final == GREEN


# ── NO_TRADE aggregation ───────────────────────────────────────────────────────

class TestNoTrade:

    def _reds(self):
        a = evaluate(_ec(), features=_feats(regime="R4"), data_status=FRESH, portfolio=EMPTY_BOOK, cfg=_cfg(), composite=80)
        b = evaluate(_ec(liquid=False), features=_feats(regime="R4"), data_status=FRESH, portfolio=EMPTY_BOOK, cfg=_cfg(), composite=70)
        c = evaluate(_ec(n_lots=0), features=_feats(regime="R4"), data_status=FRESH, portfolio=EMPTY_BOOK, cfg=_cfg(), composite=60)
        d = evaluate(_ec(), features=_feats(regime="R4"), data_status=STALE, portfolio=EMPTY_BOOK, cfg=_cfg(), composite=50)
        return [a, b, c, d]

    def test_no_trade_aggregates_best_three_deduplicated(self):
        out = no_trade(self._reds(), top_n=3)
        assert out["final"] == NO_TRADE and out["tradeable"] is False
        assert out["structure"] is None
        assert len(out["considered"]) == 3
        # the R4 reason appears once, the 4th candidate's stale-data reason not at all
        assert sum("R4" in r for r in out["reasons_against"]) == 1
        assert any("illiquid" in r for r in out["reasons_against"])
        assert any("n_lots" in r for r in out["reasons_against"])
        assert not any("data stale" in r for r in out["reasons_against"])
        assert out["execution"] == PAPER_ONLY

    def test_decide_returns_first_tradeable(self):
        reds = self._reds()
        amber = evaluate(_ec(), features=_feats(confidence=0.3), data_status=FRESH, portfolio=EMPTY_BOOK, cfg=_cfg())
        out = decide(reds[:1] + [amber] + reds[1:])
        assert out["final"] == AMBER and out["structure"] == "iron_fly_6pct"

    def test_decide_is_no_trade_when_nothing_passes(self):
        out = decide(self._reds())
        assert out["final"] == NO_TRADE

    def test_no_trade_on_empty_set(self):
        out = no_trade([])
        assert out["final"] == NO_TRADE and out["reasons_against"]


# ── build_recommendation ───────────────────────────────────────────────────────

class TestRecommenderIntegration:

    def _feats(self, **kw):
        base = dict(vrp=0.025, regime="R1", confidence=0.75, ema_align=1, trend=0.01)
        base.update(kw)
        return _feats(**base)

    def test_green_top_in_r1(self):
        rec = build_recommendation(_make_snap(), _standard_rows(), self._feats(),
                                   _make_cfg(capital=5_000_000), killswitch_active=False,
                                   data_age_minutes=0)
        assert rec.status == "ok"
        assert rec.top["eligibility"]["final"] in (GREEN, AMBER)
        assert rec.decision["structure"] == rec.top["name"]
        assert rec.decision["execution"] == PAPER_ONLY
        for d in rec.ranked:
            assert "eligibility" in d
            assert d["gated"] == d["eligibility"]["tradeable"]
            if not d["gated"]:
                assert d["gate_reason"]

    def test_r4_zero_vrp_long_gamma_is_the_only_survivor(self):
        # Today's market: strong trend, IV ≈ RV.  Every short-gamma candidate is
        # RED (R4 + no edge), directional ones have no trend evidence, and the
        # long-gamma structures are AMBER (vol is not rich, but no edge either).
        rec = build_recommendation(_make_snap(), _standard_rows(),
                                   self._feats(vrp=0.0, regime="R4", ema_align=None, trend=None),
                                   _make_cfg(capital=5_000_000), killswitch_active=False,
                                   data_age_minutes=0)
        assert rec.status == "ok"
        assert rec.top["risk_profile"]["category"] == "long_gamma"
        assert rec.decision["final"] == AMBER
        for d in rec.ranked:
            if d["risk_profile"]["category"] == "short_gamma":
                assert d["eligibility"]["final"] == RED
                assert any("R4" in r for r in d["eligibility"]["reasons_against"])

    def _all_red_feats(self):
        # R4 kills short gamma, rich vol (+3 vp) kills long gamma, unknown trend
        # kills directional structures → nothing survives.
        return self._feats(vrp=0.03, regime="R4", ema_align=None, trend=None)

    def test_r4_rich_vol_no_trend_is_no_trade(self):
        rec = build_recommendation(_make_snap(), _standard_rows(), self._all_red_feats(),
                                   _make_cfg(capital=5_000_000), killswitch_active=False,
                                   data_age_minutes=0)
        assert rec.status == "no_trade"
        assert rec.top is None
        assert rec.decision["final"] == NO_TRADE
        assert len(rec.decision["considered"]) == 3
        assert any("R4" in r for r in rec.decision["reasons_against"])
        assert rec.ranked and all(not d["gated"] for d in rec.ranked)

    def test_no_trade_considers_best_by_rank_not_blocked_order(self):
        rec = build_recommendation(_make_snap(), _standard_rows(), self._all_red_feats(),
                                   _make_cfg(capital=5_000_000), killswitch_active=False,
                                   data_age_minutes=0)
        top3 = sorted(rec.ranked, key=lambda d: -d["score"]["composite"])[:3]
        assert rec.decision["considered"] == [d["name"] for d in top3]

    def test_stale_data_status_blocks_everything(self):
        rec = build_recommendation(_make_snap(), _standard_rows(), self._feats(),
                                   _make_cfg(capital=5_000_000), killswitch_active=False,
                                   data_age_minutes=0, data_status=STALE)
        assert rec.status == "no_trade"
        assert any("data stale" in r for r in rec.decision["reasons_against"])

    def test_full_book_blocks_everything(self):
        book = {"open_positions": 3, "expired_unclosed_ids": [], "total_capital_at_risk_inr": 0.0}
        cfg = _make_cfg(capital=5_000_000)
        cfg.risk.max_concurrent_positions = 3
        rec = build_recommendation(_make_snap(), _standard_rows(), self._feats(), cfg,
                                   killswitch_active=False, data_age_minutes=0, portfolio=book)
        assert rec.status == "no_trade"
        assert any("max_concurrent_positions" in r for r in rec.decision["reasons_against"])


# ── routes ─────────────────────────────────────────────────────────────────────

@pytest.fixture
def api(tmp_path, monkeypatch):
    """Isolated SQLite + FastAPI app: fresh chain, R4 / VRP 0 features, no positions."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    import pytz
    from backend.db.models import Base, ChainSnapshot, ChainRow, FeatureSnapshot, DailyOHLC
    from backend.db.session import get_db
    from backend.api.routes import features as features_routes
    from backend.api.routes import recommend as recommend_routes
    import backend.api.common as common

    engine = create_engine(f"sqlite:///{tmp_path / 'elig.db'}",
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
        s.add(FeatureSnapshot(snapshot_id=snap.id, iv_atm=0.17, rv_20=0.17, vrp=0.0,
                              adx_14=32.0, eff_ratio=0.7, pin_score=0.3, ema_align=1, trend=0.02,
                              regime="R4", regime_confidence=0.7))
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
    with TestClient(app) as c:
        c.sessionmaker = Session      # lets a test add rows to the same DB
        yield c


class TestRoutes:

    def test_recommend_is_no_trade_when_all_candidates_fail(self, api):
        r = api.get("/api/recommend", params={"symbol": "NIFTY"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["status"] == "no_trade", body.get("message")
        assert body["top"] is None
        assert body["decision"]["final"] == NO_TRADE
        assert body["decision"]["reasons_against"]
        assert body["decision"]["execution"] == PAPER_ONLY
        assert body["ranked"]
        for d in body["ranked"]:
            e = d["eligibility"]
            assert e["final"] in (GREEN, AMBER, RED)
            assert d["gated"] == e["tradeable"]
            assert set(e["layers"]) == {"ranking", "market_suitability", "trade_eligibility",
                                        "portfolio_approval", "execution_approval"}
        fly = next(d for d in body["ranked"] if d["name"] == "iron_fly_6pct")
        assert fly["eligibility"]["layers"]["market_suitability"]["verdict"] == RED
        assert any("R4" in x for x in fly["eligibility"]["reasons_against"])

    def test_strategy_score_carries_eligibility_and_decision(self, api):
        r = api.get("/api/strategy/score", params={"symbol": "NIFTY"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert "error" not in body, body
        # the relative ranking still has a winner …
        assert body["ranking_leader"] in ("iron_fly", "iron_condor")
        assert body["ranking_leader_blocked"] is True
        # … which is NOT a recommendation while the decision is NO_TRADE
        assert body["recommendation"] is None
        # … but the decision says NO TRADE, with reasons
        assert body["decision"]["final"] == NO_TRADE
        assert body["decision"]["structure"] is None
        assert body["decision"]["reasons_against"]
        assert set(body["eligibility"]) == {"iron_fly", "iron_condor"}
        for name, e in body["eligibility"].items():
            assert e["candidate"] == name
            assert e["final"] == RED
            assert e["layers"]["market_suitability"]["verdict"] == RED
            assert e["layers"]["execution_approval"]["verdict"] == PAPER_ONLY

    def test_stale_chain_of_another_expiry_is_not_judged_by_the_weeklys_freshness(self, api):
        """A days-old monthly chain must not pass the trade layer as fresh
        just because the weekly was captured minutes ago.  Both recommenders
        must call the same chain stale."""
        from backend.db.models import ChainSnapshot, ChainRow, FeatureSnapshot
        with api.sessionmaker() as s:
            old = ChainSnapshot(
                ts_utc="2026-11-04T08:25:00", ts_ist="2026-11-04T13:55:00+05:30",
                symbol="NIFTY", expiry="2026-11-24", spot=24000.0, forward=24100.0,
                india_vix=17.4, r=0.065, dte_cal=20.0, dte_eff=0.055, source="test", status="ok",
            )
            s.add(old); s.flush()
            for r in _standard_rows(24000.0):
                s.add(ChainRow(
                    snapshot_id=old.id, strike=r.strike, opt_type=r.opt_type,
                    bid=r.bid, ask=r.ask, mid=r.mid, ltp=r.ltp, bid_qty=r.bid_qty, ask_qty=r.ask_qty,
                    oi=r.oi, volume=r.volume, iv_own=r.iv_own,
                    delta=r.delta, gamma=r.gamma, vega=r.vega, theta=r.theta,
                ))
            # R1 features: market suitability would be GREEN, so only the
            # trade layer stands between this stale chain and a GREEN decision.
            s.add(FeatureSnapshot(snapshot_id=old.id, iv_atm=0.17, rv_20=0.15, vrp=0.02,
                                  adx_14=12.0, eff_ratio=0.2, pin_score=0.3, ema_align=0,
                                  trend=0.0, regime="R1", regime_confidence=0.8))
            s.commit()

        r = api.get("/api/strategy/score", params={"symbol": "NIFTY", "expiry": "2026-11-24"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["ts_ist"].startswith("2026-11-04")          # it is the old chain
        assert body["inputs_ok"] is False
        assert body["inputs_warning"].startswith("data stale")
        assert "2026-11-24" in body["inputs_warning"]
        assert body["decision"]["final"] == NO_TRADE
        for e in body["eligibility"].values():
            L = e["layers"]["trade_eligibility"]
            assert L["verdict"] == RED
            assert any("data stale" in x for x in L["reasons_against"])
            assert not any("fresh" in x for x in L["reasons_for"])

        rec = api.get("/api/recommend", params={"symbol": "NIFTY", "expiry": "2026-11-24"}).json()
        assert rec["status"] == "stale"

        # the weekly, captured 5 minutes ago, is still judged fresh on its own
        fresh = api.get("/api/strategy/score", params={"symbol": "NIFTY"}).json()
        assert fresh["inputs_ok"] is True
