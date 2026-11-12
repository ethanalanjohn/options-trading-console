"""
tests/test_expiry_compare.py — cross-expiry comparison (S2).

Pins quant/expiry_compare.py + GET /api/expiries/compare + the new
`expiry_rank` on GET /api/strategy/score:
  • one row per fresh unexpired expiry (3 expiries: 6 / 12 / 48 dte)
  • the horizon-matched Yang-Zhang window = max(min window, sessions left)
  • every ticket and eligibility dict is byte-for-byte the one
    /strategy/score?expiry= returns for the same snapshot (one builder)
  • the expiry_score formula and the ranking order under the default weights
  • recommended = null (with the best-ranked row's blocking reasons) when
    every structure is RED; kill switch → NO_TRADE on every row
  • a stale expiry is excluded with its reason, and /strategy/score for it
    reports expiry_rank = null
"""
from __future__ import annotations

import datetime as dt
import math
import types

import pytest

from backend.quant.eligibility import GREEN, AMBER, RED, NO_TRADE
from backend.quant.expiry_compare import (
    SCORE_COMPONENTS, expiry_score, horizon_rv, horizon_rv_window, tenor_label,
)
from backend.settings import ExpiryCompareSettings

IST_NOW = dt.datetime(2026, 11, 11, 14, 0, 0)          # Wednesday, in session
DATA_TS = "2026-11-11T13:55:00+05:30"
EXPIRIES = {"2026-11-17": 6, "2026-11-23": 12, "2026-12-29": 48}
LISTED = [dt.date(2026, 11, 17), dt.date(2026, 11, 23), dt.date(2026, 12, 1), dt.date(2026, 12, 8),
          dt.date(2026, 12, 15), dt.date(2026, 12, 22), dt.date(2026, 12, 29), dt.date(2027, 1, 25)]
IV_BY_EXPIRY = {"2026-11-17": 0.19, "2026-11-23": 0.18, "2026-12-29": 0.165}

R1_FEATS = dict(rv_20=0.15, adx_14=15.0, eff_ratio=0.3, pin_score=0.6,
                ema_align=1, trend=0.01, regime="R1", regime_confidence=0.8)
R4_FEATS = dict(rv_20=0.17, adx_14=32.0, eff_ratio=0.7, pin_score=0.3,
                ema_align=1, trend=0.02, regime="R4", regime_confidence=0.7)

# The real config.toml, read once at collection time (before any test can
# monkeypatch get_settings away).
from backend.settings import get_settings as _real_get_settings
_REAL_SETTINGS = _real_get_settings()


# ── synthetic chain ────────────────────────────────────────────────────────────

def _rows(spot: float, dte_cal: int, iv_atm: float):
    """A liquid chain whose premiums scale with sqrt(dte) and whose theta is
    larger for the nearer expiry (so net theta is non-zero and differs)."""
    scale = math.sqrt(max(dte_cal, 1) / 21.0)
    atm = round(spot / 50) * 50
    ce_mid, pe_mid = 320.0 * scale, 294.0 * scale

    def _row(strike, opt_type, mid, *, atm_leg, iv, delta, oi, volume):
        half = mid * 0.015 if atm_leg else 1.0           # 3 % ATM spread; 2-pt wing spread
        theta = -(0.5 * mid / max(dte_cal, 1))            # decays faster near expiry
        return types.SimpleNamespace(
            strike=strike, opt_type=opt_type, bid=mid - half, ask=mid + half,
            mid=mid, ltp=mid, iv_own=iv, delta=delta, gamma=0.0002 / scale,
            vega=45.0 * scale, theta=theta, oi=oi, volume=volume, bid_qty=500, ask_qty=500,
        )

    out = [
        _row(atm, "CE", ce_mid, atm_leg=True, iv=iv_atm, delta=0.52, oi=500_000, volume=50_000),
        _row(atm, "PE", pe_mid, atm_leg=True, iv=iv_atm, delta=-0.48, oi=500_000, volume=50_000),
    ]
    for pct in [0.01, 0.02, 0.03, 0.04, 0.05, 0.06, 0.09]:
        ce_k = round(spot * (1 + pct) / 50) * 50
        pe_k = round(spot * (1 - pct) / 50) * 50
        cm = max(5.0, ce_mid * math.exp(-6 * pct))
        pm = max(5.0, pe_mid * math.exp(-6 * pct))
        oi = max(50_000, 500_000 - int(pct * 2e6))
        vol = max(5_000, 50_000 - int(pct * 1e6))
        out.append(_row(ce_k, "CE", cm, atm_leg=False, iv=iv_atm + pct * 0.5,
                        delta=max(0.05, 0.52 - pct * 5), oi=oi, volume=vol))
        out.append(_row(pe_k, "PE", pm, atm_leg=False, iv=iv_atm + pct * 0.8,
                        delta=min(-0.05, -0.48 + pct * 5), oi=oi, volume=vol))
    return out


def _ohlc_bars(start=dt.date(2026, 5, 1), end=dt.date(2026, 11, 10)):
    """Deterministic, non-degenerate daily bars (weekdays only)."""
    bars, d, i = [], start, 0
    while d <= end:
        if d.weekday() < 5:
            o = 24000 + 60 * math.sin(i / 3.0)
            c = o + 25 * math.cos(i / 2.0)
            bars.append({"date": d.isoformat(), "open": o, "high": max(o, c) + 90,
                         "low": min(o, c) - 80, "close": c})
            i += 1
        d += dt.timedelta(days=1)
    return bars


def _rich_settings(monkeypatch, capital=5_000_000, **expiry_compare):
    """config.toml's ₹5L × 2 % cannot fund one lot; raise capital so the
    GREEN path exists.  Contract specs come from the real config."""
    import backend.settings as settings_mod
    base = _REAL_SETTINGS
    cfg = settings_mod.Settings(
        risk=settings_mod.RiskSettings(capital=capital),
        contracts=base.contracts, schedule=base.schedule, features=base.features,
        expiry_compare=settings_mod.ExpiryCompareSettings(**expiry_compare),
    )
    monkeypatch.setattr(settings_mod, "get_settings", lambda *a, **k: cfg)
    return cfg


def _build_api(tmp_path, monkeypatch, *, features: dict = R1_FEATS, killswitch: bool = False,
               extra_snapshots: list[dict] | None = None, db_name: str = "cmp.db"):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    import pytz
    from backend.db.models import (Base, ChainSnapshot, ChainRow, FeatureSnapshot,
                                   DailyOHLC, KillswitchState)
    from backend.db.session import get_db
    from backend.api.routes import features as features_routes
    from backend.api.routes import expiries as expiries_routes
    import backend.api.common as common
    import backend.quant.expiry_compare as ec_mod
    from backend.quant import pricing

    engine = create_engine(f"sqlite:///{tmp_path / db_name}",
                           connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    now = pytz.timezone("Asia/Kolkata").localize(IST_NOW)
    monkeypatch.setattr(common, "now_ist", lambda: now)
    monkeypatch.setattr(ec_mod, "exchange_listed_expiries", lambda symbol: list(LISTED))

    def _add_snapshot(s, expiry: str, ts_ist: str, iv_atm: float, feats: dict | None):
        dte_cal = (dt.date.fromisoformat(expiry) - dt.date.fromisoformat(ts_ist[:10])).days
        snap = ChainSnapshot(
            ts_utc=ts_ist, ts_ist=ts_ist, symbol="NIFTY", expiry=expiry,
            spot=24000.0, forward=24100.0, india_vix=17.4, r=0.065,
            dte_cal=float(dte_cal),
            dte_eff=pricing.time_to_expiry(ts_ist, expiry, convention=pricing.T_TRADING_WEIGHTED,
                                           weekend_weight=0.45),
            source="test", status="ok",
        )
        s.add(snap); s.flush()
        for r in _rows(24000.0, dte_cal, iv_atm):
            s.add(ChainRow(
                snapshot_id=snap.id, strike=r.strike, opt_type=r.opt_type,
                bid=r.bid, ask=r.ask, mid=r.mid, ltp=r.ltp, bid_qty=r.bid_qty, ask_qty=r.ask_qty,
                oi=r.oi, volume=r.volume, iv_own=r.iv_own,
                delta=r.delta, gamma=r.gamma, vega=r.vega, theta=r.theta,
            ))
        if feats is not None:
            s.add(FeatureSnapshot(snapshot_id=snap.id, iv_atm=iv_atm, vrp=iv_atm - feats["rv_20"],
                                  **feats))
        return snap.id

    with Session() as s:
        for expiry in EXPIRIES:
            _add_snapshot(s, expiry, DATA_TS, IV_BY_EXPIRY[expiry], features)
        for extra in extra_snapshots or []:
            _add_snapshot(s, extra["expiry"], extra["ts_ist"], extra.get("iv_atm", 0.17),
                          extra.get("features", features))
        if killswitch:
            s.add(KillswitchState(active=True, reason="test"))
        for b in _ohlc_bars():
            s.add(DailyOHLC(symbol="NIFTY", **b))
        s.commit()

    app = FastAPI()
    app.include_router(features_routes.router, prefix="/api")
    app.include_router(expiries_routes.router, prefix="/api")

    def override_get_db():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = override_get_db
    client = TestClient(app)
    client.sessionmaker = Session
    return client


@pytest.fixture
def api(tmp_path, monkeypatch):
    _rich_settings(monkeypatch)
    with _build_api(tmp_path, monkeypatch) as c:
        yield c


# ── 1. rows ────────────────────────────────────────────────────────────────────

class TestRows:

    def test_one_row_per_fresh_expiry_nearest_first(self, api):
        body = api.get("/api/expiries/compare", params={"symbol": "NIFTY"}).json()
        assert body["symbol"] == "NIFTY"
        assert body["as_of"].startswith("2026-11-11T14:00:00")
        assert body["horizon_days"] == 45                  # [schedule].capture_horizon_days
        assert [r["expiry"] for r in body["rows"]] == list(EXPIRIES)
        assert [r["dte_cal"] for r in body["rows"]] == list(EXPIRIES.values())
        assert body["excluded"] == []
        assert body["definitions_version"]
        assert body["pricing"]["price_source"].startswith("chain fills")
        for r in body["rows"]:
            assert r["ts_ist"] == DATA_TS
            assert r["spot"] == 24000.0
            assert set(r["structures"]) == {"iron_fly", "iron_condor"}
            assert r["data"]["chain_stale"] is False
            assert r["atm_iv"] == pytest.approx(IV_BY_EXPIRY[r["expiry"]])
            assert r["atm_iv_source"] == "chain"
            assert r["em"] is not None and r["em"] > 0
            assert r["regime"] == "R1"
            assert r["features_as_of"] == DATA_TS
            assert r["decision"]["final"] in (GREEN, AMBER, NO_TRADE)

    def test_tenor_labels_come_from_the_exchange_list(self, api):
        body = api.get("/api/expiries/compare").json()
        tenor = {r["expiry"]: r["tenor"] for r in body["rows"]}
        assert tenor == {"2026-11-17": "weekly", "2026-11-23": "monthly", "2026-12-29": "monthly"}

    def test_tenor_label_fallback_is_the_calendar_rule(self):
        # not in the list (or no list at all) → last Tuesday rule, holiday-adjusted
        assert tenor_label(dt.date(2026, 11, 23), []) == "monthly"     # 24 Nov is a holiday
        assert tenor_label(dt.date(2026, 11, 17), []) == "weekly"
        assert tenor_label(dt.date(2026, 12, 29), LISTED) == "monthly"
        assert tenor_label(dt.date(2026, 12, 22), LISTED) == "weekly"

    def test_term_structure_is_relative_to_the_nearest_expiry(self, api):
        body = api.get("/api/expiries/compare").json()
        rows = body["rows"]
        assert rows[0]["term_structure"]["iv_vs_near_vol_pts"] == pytest.approx(0.0)
        assert rows[0]["term_structure"]["shape"] == "flat"
        for r in rows[1:]:
            ts = r["term_structure"]
            assert ts["near_expiry"] == "2026-11-17"
            assert ts["iv_vs_near_vol_pts"] == pytest.approx(
                (IV_BY_EXPIRY[r["expiry"]] - IV_BY_EXPIRY["2026-11-17"]) * 100, abs=0.01)
            assert ts["shape"].startswith("below near")
            # later expiry below the near one = near IV > far IV = backwardation
            assert ts["shape"] == "below near (backwardation)"

    def test_expected_move_is_the_model_straddle_at_the_rows_own_iv(self, api):
        from backend.quant.definitions import expected_move_model
        body = api.get("/api/expiries/compare").json()
        with api.sessionmaker() as s:
            from backend.db.models import ChainSnapshot
            for r in body["rows"]:
                snap = s.get(ChainSnapshot, r["snapshot_id"])
                em = expected_move_model(snap.forward, snap.dte_eff, snap.r, IV_BY_EXPIRY[r["expiry"]])
                assert r["em"] == pytest.approx(em, abs=0.01)
        # a longer-dated contract has the larger expected move
        ems = [r["em"] for r in body["rows"]]
        assert ems == sorted(ems)


# ── 2. horizon-matched realised vol ────────────────────────────────────────────

class TestHorizonRV:

    def test_window_is_sessions_left_floored_at_the_config_minimum(self, api):
        from backend.feed.calendar import trading_days_between
        from backend.settings import get_settings
        min_w = get_settings().features.rv_horizon_min_window
        assert min_w == 5                                   # config.toml [features]
        body = api.get("/api/expiries/compare").json()
        data_date = dt.date(2026, 11, 11)
        for r in body["rows"]:
            exp = dt.date.fromisoformat(r["expiry"])
            sessions = trading_days_between(data_date + dt.timedelta(days=1), exp + dt.timedelta(days=1))
            assert r["rv_sessions_left"] == sessions
            assert r["rv_window"] == max(min_w, sessions)
            assert f"over {r['rv_window']} daily bars" in r["rv_window_basis"]
        by = {r["expiry"]: r for r in body["rows"]}
        assert by["2026-11-17"]["rv_sessions_left"] == 4       # 12, 13, 16, 17 Nov
        assert by["2026-11-17"]["rv_window"] == 5              # floored
        assert by["2026-11-23"]["rv_window"] == 8              # 12,13,16,17,18,19,20,23
        assert by["2026-12-29"]["rv_window"] > 30

    def test_rv_horizon_is_yang_zhang_over_that_window_on_bars_known_at_the_snapshot(self, api):
        import pandas as pd
        from backend.quant.realized import yang_zhang
        body = api.get("/api/expiries/compare").json()
        bars = pd.DataFrame([b for b in _ohlc_bars() if b["date"] < "2026-11-11"])
        for r in body["rows"]:
            expected = yang_zhang(bars, window=r["rv_window"])
            assert r["rv_horizon"] == pytest.approx(expected, abs=1e-6)   # rounded to 6 dp
            assert r["vrp_horizon"] == pytest.approx((IV_BY_EXPIRY[r["expiry"]] - expected) * 100, abs=0.01)
            # the stored 20-day spread is still reported (that is what the gate uses)
            assert r["vrp_20"] == pytest.approx((IV_BY_EXPIRY[r["expiry"]] - 0.15) * 100, abs=0.01)
        # the three windows differ, so the three realised vols are not one number
        assert len({r["rv_window"] for r in body["rows"]}) == 3

    def test_window_helper(self):
        assert horizon_rv_window(dt.date(2026, 11, 11), dt.date(2026, 11, 17), 5) == (5, 4)
        assert horizon_rv_window(dt.date(2026, 11, 11), dt.date(2026, 11, 23), 5) == (8, 8)
        assert horizon_rv_window(dt.date(2026, 11, 11), dt.date(2026, 11, 23), 10) == (10, 8)

    def test_rv_none_when_history_is_short(self):
        import pandas as pd
        bars = pd.DataFrame(_ohlc_bars(start=dt.date(2026, 11, 2), end=dt.date(2026, 11, 6)))
        assert horizon_rv(bars, 10) is None
        assert horizon_rv(pd.DataFrame(), 5) is None


# ── 3. one ticket builder, one sizer, one gate ────────────────────────────────

class TestSameNumbersAsStrategyScore:

    def test_tickets_and_eligibility_match_strategy_score_per_expiry(self, api):
        body = api.get("/api/expiries/compare").json()
        for r in body["rows"]:
            single = api.get("/api/strategy/score", params={"symbol": "NIFTY", "expiry": r["expiry"]}).json()
            assert "error" not in single, single
            assert single["snapshot_id"] == r["snapshot_id"]
            assert r["structures"]["iron_fly"]["ticket"] == single["fly_ticket"]
            assert r["structures"]["iron_condor"]["ticket"] == single["condor_ticket"]
            for name in ("iron_fly", "iron_condor"):
                assert r["structures"][name]["eligibility"] == single["eligibility"][name]
                assert r["structures"][name]["composite"] == pytest.approx(single["scores"][name], abs=0.05)
            assert r["decision"] == single["decision"]
            assert r["regime"] == single["regime"]
            assert r["features_as_of"] == single["features_as_of"]

    def test_sizing_comes_from_the_same_sizer(self, api):
        from backend.quant.contracts import lot_size_for
        from backend.settings import get_settings
        cfg = get_settings()
        budget = cfg.risk.capital * cfg.risk.risk_per_trade
        lot = lot_size_for("NIFTY", DATA_TS, cfg)
        body = api.get("/api/expiries/compare").json()
        for r in body["rows"]:
            for name, s in r["structures"].items():
                max_loss = s["ticket"]["max_loss"]
                assert s["lot_size"] == lot
                assert s["n_lots"] == int(budget / (max_loss * lot))
                assert s["capital_at_risk"] == pytest.approx(max_loss * lot * s["n_lots"], abs=1.0)
                assert s["n_lots"] >= 1
                assert f"sized to {s['n_lots']} lot" in " ".join(
                    s["eligibility"]["layers"]["trade_eligibility"]["reasons_for"])

    def test_common_footing_metrics(self, api):
        body = api.get("/api/expiries/compare").json()
        for r in body["rows"]:
            for s in r["structures"].values():
                t = s["ticket"]
                assert s["credit_to_risk"] == pytest.approx(t["net_credit"] / t["max_loss"], abs=1e-3)
                assert s["theta_per_day_per_lot"] == pytest.approx(t["net_theta"] * s["lot_size"], abs=0.05)
                assert s["theta_to_risk"] == pytest.approx(t["net_theta"] / t["max_loss"], abs=1e-5)
                assert s["be_width"] == pytest.approx(t["be_upper"] - t["be_lower"], abs=0.02)
                assert s["be_width_ratio"] == pytest.approx(s["be_width"] / r["em"], abs=1e-3)
                assert s["theta_per_day_per_lot"] > 0          # a short structure earns decay
        # nearer expiry decays faster per unit of risk
        by = {r["expiry"]: r["structures"]["iron_fly"]["theta_to_risk"] for r in body["rows"]}
        assert by["2026-11-17"] > by["2026-11-23"] > by["2026-12-29"]


# ── 4. score + ranking ─────────────────────────────────────────────────────────

class TestScore:

    def test_formula_is_the_documented_weighted_clip(self):
        cfg = ExpiryCompareSettings()
        w, full = cfg.weights(), cfg.full_values()
        vals = {"vrp_horizon": 1.5, "credit_to_risk": 0.3, "be_width_ratio": 2.5, "theta_to_risk": 0.01}
        out = expiry_score(vals, cfg)
        expect = 100 * sum(w[k] * min(1.0, max(0.0, vals[k] / full[k])) for k in SCORE_COMPONENTS) / sum(w.values())
        assert out["score"] == pytest.approx(expect, abs=0.05)
        assert out["components"]["be_width_ratio"] == 1.0           # clipped
        assert out["missing"] == []
        assert set(out["components"]) == set(SCORE_COMPONENTS)

    def test_missing_and_negative_components_score_zero(self):
        cfg = ExpiryCompareSettings()
        out = expiry_score({"vrp_horizon": -2.0, "credit_to_risk": None, "be_width_ratio": 2.0,
                            "theta_to_risk": 0.05}, cfg)
        assert out["components"]["vrp_horizon"] == 0.0
        assert out["components"]["credit_to_risk"] is None
        assert out["missing"] == ["credit_to_risk"]
        w = cfg.weights()
        assert out["score"] == pytest.approx(100 * (w["be_width_ratio"] + w["theta_to_risk"]) / sum(w.values()), abs=0.05)

    def test_ranking_order_under_the_default_weights(self):
        """Three synthetic expiries: the weekly has the fattest theta and VRP
        but tight breakevens; the monthly the widest breakevens and best
        credit/risk but little edge; the mid expiry is balanced and wins."""
        cfg = ExpiryCompareSettings()
        weekly  = {"vrp_horizon": 3.0, "credit_to_risk": 0.20, "be_width_ratio": 0.6, "theta_to_risk": 0.05}
        mid     = {"vrp_horizon": 2.1, "credit_to_risk": 0.35, "be_width_ratio": 1.6, "theta_to_risk": 0.02}
        monthly = {"vrp_horizon": 0.3, "credit_to_risk": 0.45, "be_width_ratio": 2.0, "theta_to_risk": 0.005}
        scores = {k: expiry_score(v, cfg)["score"] for k, v in
                  (("weekly", weekly), ("mid", mid), ("monthly", monthly))}
        # hand computation with the shipped weights (0.35 / 0.20 / 0.25 / 0.20)
        assert scores["weekly"] == pytest.approx(100 * (0.35 * 1.0 + 0.20 * 0.4 + 0.25 * 0.3 + 0.20 * 1.0), abs=0.05)
        assert scores["mid"] == pytest.approx(100 * (0.35 * 0.7 + 0.20 * 0.7 + 0.25 * 0.8 + 0.20 * 0.4), abs=0.05)
        assert scores["monthly"] == pytest.approx(100 * (0.35 * 0.1 + 0.20 * 0.9 + 0.25 * 1.0 + 0.20 * 0.1), abs=0.05)
        assert sorted(scores, key=scores.get, reverse=True) == ["weekly", "mid", "monthly"]
        # the weights are config, not literals: tilt towards breakeven width and the order flips
        wide = ExpiryCompareSettings(w_vrp_horizon=0.1, w_theta_to_risk=0.05, w_be_width_ratio=0.6,
                                     w_credit_to_risk=0.25)
        scores2 = {k: expiry_score(v, wide)["score"] for k, v in
                   (("weekly", weekly), ("mid", mid), ("monthly", monthly))}
        assert sorted(scores2, key=scores2.get, reverse=True) == ["monthly", "mid", "weekly"]

    def test_route_scores_follow_the_config_weights_and_ranking_is_sorted(self, api):
        from backend.settings import get_settings
        cfg = get_settings().expiry_compare
        body = api.get("/api/expiries/compare").json()
        assert body["score_config"]["weights"] == cfg.weights()
        assert body["score_config"]["full"] == cfg.full_values()
        w = cfg.weights()
        for r in body["rows"]:
            for s in r["structures"].values():
                comps = s["score_detail"]["components"]
                expect = 100 * sum(w[k] * (comps[k] or 0.0) for k in SCORE_COMPONENTS) / sum(w.values())
                assert s["score"] == pytest.approx(expect, abs=0.06)
        ranking = body["ranking"]
        assert len(ranking) == 6                                  # 3 expiries × 2 structures
        assert [e["rank"] for e in ranking] == list(range(1, 7))
        assert [e["score"] for e in ranking] == sorted((e["score"] for e in ranking), reverse=True)
        for e in ranking:
            s = next(r for r in body["rows"] if r["expiry"] == e["expiry"])["structures"][e["structure"]]
            assert s["rank"] == e["rank"] and s["score"] == e["score"]
        # expiry-level ranking: by each expiry's best structure
        er = body["expiry_ranking"]
        assert [e["rank"] for e in er] == [1, 2, 3]
        assert [e["score"] for e in er] == sorted((e["score"] for e in er), reverse=True)
        for e in er:
            row = next(r for r in body["rows"] if r["expiry"] == e["expiry"])
            assert e["structure"] == row["best_structure"]

    def test_weights_change_the_route_ranking(self, tmp_path, monkeypatch):
        """Same chains, different [expiry_compare] weights → a different order."""
        _rich_settings(monkeypatch)
        with _build_api(tmp_path, monkeypatch) as c:
            base = c.get("/api/expiries/compare").json()["expiry_ranking"]
        _rich_settings(monkeypatch, w_vrp_horizon=0.0, w_theta_to_risk=0.0,
                       w_credit_to_risk=1.0, w_be_width_ratio=0.0)
        with _build_api(tmp_path, monkeypatch, db_name="cr.db") as c:
            cr = c.get("/api/expiries/compare").json()["expiry_ranking"]
        # with the shipped weights the near expiry's theta and breakeven
        # cushion carry it; on credit/risk alone the far expiry (fatter
        # premiums for the same wings) wins
        assert base[0]["expiry"] == "2026-11-17"
        assert cr[0]["expiry"] == "2026-12-29"

    def test_recommended_is_the_best_tradeable_pair(self, api):
        body = api.get("/api/expiries/compare").json()
        rec = body["recommended"]
        assert rec is not None
        first_ok = next(e for e in body["ranking"] if e["tradeable"])
        assert (rec["expiry"], rec["structure"], rec["score"]) == (
            first_ok["expiry"], first_ok["structure"], first_ok["score"])
        assert rec["final"] in (GREEN, AMBER)
        assert rec["execution"] == "PAPER_ONLY"
        assert rec["reasons"][0].startswith("expiry_score")
        assert any("IV−RV (horizon)" in x for x in rec["reasons"])
        assert body["best_ranked"]["rank"] == 1
        assert body["best_ranked"]["blocking_reasons"] == []


# ── 5. permission ──────────────────────────────────────────────────────────────

class TestPermission:

    def test_recommended_null_when_everything_is_red(self, tmp_path, monkeypatch):
        _rich_settings(monkeypatch)
        with _build_api(tmp_path, monkeypatch, features=R4_FEATS) as c:
            body = c.get("/api/expiries/compare").json()
        assert len(body["rows"]) == 3
        assert body["recommended"] is None
        best = body["best_ranked"]
        assert best is not None and best["rank"] == 1 and best["tradeable"] is False
        assert best["final"] == RED
        assert any("R4" in x for x in best["blocking_reasons"])
        assert best["expiry"] == body["ranking"][0]["expiry"]
        for r in body["rows"]:
            assert r["decision"]["final"] == NO_TRADE
            for s in r["structures"].values():
                assert s["final"] == RED
                assert s["score"] is not None           # still ranked, just not permitted

    def test_kill_switch_is_no_trade_on_every_expiry(self, tmp_path, monkeypatch):
        _rich_settings(monkeypatch)
        with _build_api(tmp_path, monkeypatch, killswitch=True) as c:
            body = c.get("/api/expiries/compare").json()
            single = c.get("/api/strategy/score").json()
        assert body["recommended"] is None
        assert all(not e["tradeable"] for e in body["ranking"])
        for r in body["rows"]:
            assert r["decision"]["final"] == NO_TRADE
            assert any("kill switch" in x for x in r["decision"]["reasons_against"])
            for s in r["structures"].values():
                assert s["eligibility"]["layers"]["portfolio_approval"]["verdict"] == RED
                assert "kill switch is active" in s["eligibility"]["reasons_against"]
        assert "kill switch is active" in body["best_ranked"]["blocking_reasons"]
        assert single["expiry_rank_detail"]["recommended"] is None

    def test_stale_expiry_is_excluded_with_its_reason(self, tmp_path, monkeypatch):
        _rich_settings(monkeypatch)
        stale = {"expiry": "2026-12-22", "ts_ist": "2026-11-04T13:55:00+05:30"}
        with _build_api(tmp_path, monkeypatch, extra_snapshots=[stale]) as c:
            body = c.get("/api/expiries/compare").json()
            single = c.get("/api/strategy/score", params={"expiry": "2026-12-22"}).json()
        assert [r["expiry"] for r in body["rows"]] == list(EXPIRIES)
        assert len(body["excluded"]) == 1
        ex = body["excluded"][0]
        assert ex["expiry"] == "2026-12-22"
        assert ex["ts_ist"].startswith("2026-11-04")
        assert "data stale" in ex["reason"] and "2026-12-22" in ex["reason"]
        assert ex["chain_market_age_s"] > 15 * 60
        assert not any(e["expiry"] == "2026-12-22" for e in body["ranking"])
        # the single-expiry view agrees it is stale and reports no rank
        assert single["inputs_ok"] is False
        assert single["expiry_rank"] is None
        assert "data stale" in single["expiry_rank_detail"]["excluded_reason"]
        assert single["expiry_rank_detail"]["of"] == 3

    def test_expired_contract_is_not_compared(self, tmp_path, monkeypatch):
        _rich_settings(monkeypatch)
        old = {"expiry": "2026-11-09", "ts_ist": "2026-11-09T15:25:00+05:30"}
        with _build_api(tmp_path, monkeypatch, extra_snapshots=[old]) as c:
            body = c.get("/api/expiries/compare").json()
        assert "2026-11-09" not in {r["expiry"] for r in body["rows"]}
        assert "2026-11-09" not in {x["expiry"] for x in body["excluded"]}


# ── 6. /strategy/score gains expiry_rank ──────────────────────────────────────

class TestStrategyScoreRank:

    def test_expiry_rank_is_additive_and_consistent(self, api):
        cmp = api.get("/api/expiries/compare").json()
        order = {e["expiry"]: e for e in cmp["expiry_ranking"]}
        single = api.get("/api/strategy/score", params={"symbol": "NIFTY"}).json()
        # every pre-existing field is still there
        for k in ("contract", "inputs_ok", "inputs_warning", "decision", "eligibility", "regime",
                  "features_as_of", "definitions_version", "snapshot_id", "ts_ist", "spot", "expiry",
                  "dte_cal", "scores", "recommendation", "fly_ticket", "condor_ticket", "pricing"):
            assert k in single, k
        assert single["expiry"] == "2026-11-17"                  # the primary = nearest
        assert single["expiry_rank"] == order["2026-11-17"]["rank"]
        d = single["expiry_rank_detail"]
        assert d["of"] == 3 and d["compared"] == list(EXPIRIES)
        assert d["score"] == order["2026-11-17"]["score"]
        assert d["structure"] == order["2026-11-17"]["structure"]
        assert d["recommended"] == {"expiry": cmp["recommended"]["expiry"],
                                    "structure": cmp["recommended"]["structure"],
                                    "score": cmp["recommended"]["score"]}
        for expiry in EXPIRIES:
            s = api.get("/api/strategy/score", params={"expiry": expiry}).json()
            assert s["expiry_rank"] == order[expiry]["rank"]
        assert sorted(order[e]["rank"] for e in EXPIRIES) == [1, 2, 3]


# ── 7. registry + config ───────────────────────────────────────────────────────

class TestDefinitionsAndConfig:

    def test_new_metrics_are_registered(self):
        from backend.quant.definitions import REGISTRY
        for name in ("expiry_score", "vrp_horizon", "rv_horizon", "be_width_ratio",
                     "theta_per_day_per_lot", "credit_to_risk"):
            d = REGISTRY[name]
            assert d.source_module.startswith("backend.quant.expiry_compare"), name
        assert "[expiry_compare]" in REGISTRY["expiry_score"].formula
        assert "rv_horizon_min_window" in REGISTRY["rv_horizon"].formula

    def test_config_carries_the_section_and_no_literal_weights_in_code(self):
        import re
        from pathlib import Path
        import backend.quant.expiry_compare as m
        cfg = _REAL_SETTINGS
        assert cfg.expiry_compare.weights() == {"vrp_horizon": 0.35, "credit_to_risk": 0.20,
                                                "be_width_ratio": 0.25, "theta_to_risk": 0.20}
        assert cfg.features.rv_horizon_min_window == 5
        toml = Path(cfg.__class__.__module__.replace(".", "/")).parent.parent / "config.toml"
        text = toml.read_text()
        assert "[expiry_compare]" in text and "w_vrp_horizon" in text
        src = Path(m.__file__).read_text()
        # the scoring function reads weights/full values from the settings object only
        body = src[src.index("def expiry_score"):src.index("# ── the comparison")]
        assert "ec_cfg.weights()" in body and "ec_cfg.full_values()" in body
        assert re.search(r"\b0\.(35|20|25)\b", body) is None
