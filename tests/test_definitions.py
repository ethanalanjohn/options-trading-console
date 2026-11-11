"""
tests/test_definitions.py — one canonical definition per volatility metric.

Pins:
  * the registry in quant/definitions.py covers every FeatureSnapshot column
    (a new column without a definition fails here),
  * the `vrp` column is labelled as an IV−RV spread, never as a variance risk
    premium, and ts_slope documents its sign convention,
  * GET /api/definitions has the documented shape,
  * GET /api/features reports as_of == the snapshot's exchange time,
  * every consumer of VRP / expected move / PoP goes through the same
    function, so the numbers cannot drift between routes,
  * the frontend no longer invents its own numbers (no hardcoded lot size,
    no client-side expected move, one VRP formatter).
"""
from __future__ import annotations

import math
import re
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.db.models import Base, ChainSnapshot as SnapM, FeatureSnapshot
from backend.db.session import get_db
from backend.quant import definitions as D
from backend.quant.definitions import (
    DEFINITIONS_VERSION, REGISTRY, MetricDefinition, all_definitions,
    expected_move_model, expected_move_vix, iv_rv_spread, pop_lognormal,
    to_vol_points,
)

ROOT = Path(__file__).resolve().parent.parent


# ── registry ──────────────────────────────────────────────────────────────────

REQUIRED_FIELDS = ("name", "label", "formula", "inputs", "window",
                   "annualisation", "units", "horizon", "source_module", "version")

# What the spec asked for by name, on top of the stored columns.
SPEC_METRICS = {
    "iv_atm", "rv_20", "vrp", "iv_rank", "iv_percentile", "ts_slope", "rr_25",
    "bf_25", "em", "em_straddle", "em_model", "pop", "adx_14", "eff_ratio",
    "range_score", "dte_eff",
}


class TestRegistry:
    def test_every_feature_snapshot_column_is_defined(self):
        cols = {c.key for c in inspect(FeatureSnapshot).mapper.column_attrs}
        cols -= {"id", "snapshot_id"}
        missing = cols - set(REGISTRY)
        assert not missing, f"FeatureSnapshot columns without a definition: {sorted(missing)}"

    def test_spec_metrics_are_defined(self):
        missing = SPEC_METRICS - set(REGISTRY)
        assert not missing, sorted(missing)

    def test_every_definition_is_complete(self):
        for name, d in REGISTRY.items():
            assert isinstance(d, MetricDefinition)
            assert d.name == name
            for f in REQUIRED_FIELDS:
                v = getattr(d, f)
                assert v not in (None, "", ()), f"{name}.{f} is empty"
            assert d.version == DEFINITIONS_VERSION
            mod = d.source_module.rsplit(".", 1)[0]
            assert mod.startswith("backend."), f"{name}: source_module {d.source_module}"

    def test_vrp_is_labelled_as_a_spread_not_a_variance_premium(self):
        d = REGISTRY["vrp"]
        assert "IV−RV spread" in d.label
        assert "variance risk premium" not in d.label.lower()
        assert d.formula.replace(" ", "") == "iv_atm−rv_20"
        assert "not a variance risk premium" in d.notes.lower()
        assert "decimal" in d.units

    def test_ts_slope_sign_convention_is_stated(self):
        d = REGISTRY["ts_slope"]
        assert "positive = backwardation" in d.notes.lower()
        assert d.formula.replace(" ", "") == "iv_atm−india_vix/100"

    def test_time_bases_are_explicit(self):
        assert "365" in REGISTRY["em"].formula
        assert "365" in REGISTRY["pop"].formula
        assert "252" in REGISTRY["rv_20"].annualisation
        assert "252" in REGISTRY["dte_eff"].annualisation
        assert "0.45" in REGISTRY["dte_eff"].formula

    def test_payload_shape(self):
        p = all_definitions()
        assert p["definitions_version"] == DEFINITIONS_VERSION
        assert p["count"] == len(REGISTRY) == len(p["metrics"])
        for name, d in p["metrics"].items():
            assert set(REQUIRED_FIELDS) <= set(d), name
            assert isinstance(d["inputs"], list)


# ── canonical formulas ────────────────────────────────────────────────────────

class TestCanonicalFormulas:
    def test_iv_rv_spread(self):
        assert iv_rv_spread(0.17, 0.15) == pytest.approx(0.02)
        assert iv_rv_spread(None, 0.15) is None
        assert iv_rv_spread(0.17, None) is None

    def test_to_vol_points(self):
        assert to_vol_points(0.0213) == pytest.approx(2.13)
        assert to_vol_points(None) is None

    def test_expected_move_uses_calendar_days_over_365(self):
        em = expected_move_vix(25000.0, 17.4, 21)
        assert em == pytest.approx(25000 * 0.174 * math.sqrt(21 / 365))
        assert expected_move_vix(25000.0, 17.4, 0) is None
        assert expected_move_vix(None, 17.4, 21) is None

    def test_expected_move_model_is_a_b76_straddle(self):
        from backend.quant.black76 import call_price, put_price
        F, T, r, iv = 25000.0, 21 / 252, 0.065, 0.17
        assert expected_move_model(F, T, r, iv) == pytest.approx(
            call_price(F, F, T, r, iv) + put_price(F, F, T, r, iv))
        assert expected_move_model(F, 0.0, r, iv) is None
        assert expected_move_model(F, T, r, None) is None

    def test_pop_matches_scipy_reference(self):
        from scipy.stats import norm
        spot, lo, hi, dte, vix = 25045.0, 24700.0, 25400.0, 15.0, 17.4
        sig = vix / 100 * math.sqrt(dte / 365)
        ref = norm.cdf(math.log(hi / spot) / sig) - norm.cdf(math.log(lo / spot) / sig)
        assert pop_lognormal(spot, lo, hi, dte, vix) == pytest.approx(ref, abs=1e-9)

    def test_pop_guards(self):
        assert pop_lognormal(25000, 24700, 25400, 0, 17.4) is None
        assert pop_lognormal(25000, 24700, 25400, 10, 0) is None
        assert pop_lognormal(None, 24700, 25400, 10, 17.4) is None
        p = pop_lognormal(25000, 24700, 25400, 10, 17.4)
        assert 0 < p < 1


# ── consumers all use the canonical functions ────────────────────────────────

class TestNoDuplicateConventions:
    def test_features_route_vol_points_match_definitions(self):
        from backend.api.routes import features as fr
        src = Path(fr.__file__).read_text()
        assert "to_vol_points(" in src
        assert "* 100" not in src.replace("to_vol_points", "")

    def test_positions_pop_goes_through_definitions(self):
        from backend.api.routes import positions as pr
        src = Path(pr.__file__).read_text()
        assert "pop_lognormal(" in src
        assert "_norm.cdf" not in src and "scipy" not in src

    def test_features_module_uses_canonical_em_and_spread(self):
        from backend.quant import features as fm
        src = Path(fm.__file__).read_text()
        assert "expected_move_vix(" in src and "expected_move_model(" in src
        assert "iv_rv_spread(" in src
        assert "np.sqrt(dte_cal" not in src

    def test_regime_and_strategy_scorer_convert_through_definitions(self):
        from backend.quant import regime, strategy_scorer, backtest
        for mod in (regime, strategy_scorer, backtest):
            src = Path(mod.__file__).read_text()
            assert "to_vol_points(" in src, mod.__name__
            assert re.search(r"vrp[^\n]*\*\s*100", src) is None, mod.__name__

    def test_iv_change_1d_has_one_implementation(self):
        from backend.quant.pipeline import iv_change_1d_pct
        import pandas as pd
        past = pd.DataFrame({"date": ["2026-11-05", "2026-11-06"], "iv_atm": [0.16, 0.20]})
        assert iv_change_1d_pct(0.21, past, "2026-11-09") == pytest.approx(5.0)
        assert iv_change_1d_pct(0.21, past, "2026-11-20") is None     # > 5 days
        assert iv_change_1d_pct(None, past, "2026-11-09") is None
        assert iv_change_1d_pct(0.21, pd.DataFrame(), "2026-11-09") is None
        from backend.api.routes import features as fr
        assert "iv_change_1d_pct(" in Path(fr.__file__).read_text()


# ── API ───────────────────────────────────────────────────────────────────────

@pytest.fixture
def client():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    from backend.api.routes import features as features_routes
    app = FastAPI()
    app.include_router(features_routes.router, prefix="/api")

    def override():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = override
    with TestClient(app) as c:
        c.Session = Session
        yield c


class TestDefinitionsApi:
    def test_all(self, client):
        r = client.get("/api/definitions")
        assert r.status_code == 200
        body = r.json()
        assert body["definitions_version"] == DEFINITIONS_VERSION
        assert body["count"] == len(REGISTRY)
        assert set(body["metrics"]) == set(REGISTRY)
        vrp = body["metrics"]["vrp"]
        assert vrp["label"] == "IV−RV spread"
        assert vrp["units"].startswith("decimal vol")
        for f in REQUIRED_FIELDS:
            assert f in vrp

    def test_one(self, client):
        r = client.get("/api/definitions/pop")
        assert r.status_code == 200
        assert r.json()["metric"]["name"] == "pop"
        assert "error" in client.get("/api/definitions/nope").json()


class TestFeaturesRoute:
    def _seed(self, Session):
        with Session() as s:
            snap = SnapM(ts_utc="2026-11-09T10:10:00Z", ts_ist="2026-11-09T15:40:00+05:30",
                         symbol="NIFTY", expiry="2026-11-25", spot=25045.0, forward=25100.0,
                         india_vix=17.4, r=0.065, dte_cal=16, dte_eff=16 / 252,
                         source="nse_scrape", status="ok")
            s.add(snap)
            s.flush()
            s.add(FeatureSnapshot(snapshot_id=snap.id, iv_atm=0.1712, rv_20=0.1698,
                                  vrp=0.0014, ts_slope=-0.0028, adx_14=33.0,
                                  eff_ratio=0.6, range_score=0.4, pin_score=0.2,
                                  em=25045 * 0.174 * math.sqrt(16 / 365),
                                  regime="R4", regime_confidence=0.6))
            s.commit()
            return snap.ts_ist, snap.source

    def test_as_of_is_the_snapshot_exchange_time(self, client):
        ts, source = self._seed(client.Session)
        body = client.get("/api/features").json()
        assert body["as_of"] == ts == body["ts_ist"]
        assert body["source"] == source
        assert body["definitions_version"] == DEFINITIONS_VERSION
        assert body["vrp"] == pytest.approx(0.0014)

    def test_no_data(self, client):
        assert client.get("/api/features").json()["status"] == "no_data"

    def test_regime_view_reports_same_vrp_in_vol_points_and_same_as_of(self, client):
        ts, _ = self._seed(client.Session)
        body = client.get("/api/features/regime").json()
        assert body["as_of"] == ts
        assert body["definitions_version"] == DEFINITIONS_VERSION
        assert body["inputs"]["vrp_vol_pts"] == pytest.approx(round(to_vol_points(0.0014), 2))

    def test_strategy_score_reports_same_vrp_and_features_as_of(self, client):
        ts, _ = self._seed(client.Session)
        r = client.get("/api/strategy/score")
        assert r.status_code == 200
        body = r.json()
        assert "error" not in body
        assert body["features_as_of"] == ts
        assert body["definitions_version"] == DEFINITIONS_VERSION
        assert body["metrics"]["vrp_vp"] == pytest.approx(round(to_vol_points(0.0014), 2))


# ── frontend ──────────────────────────────────────────────────────────────────

class TestFrontendUsesApiNumbers:
    @pytest.fixture(autouse=True)
    def _page(self):
        self.html = (ROOT / "frontend" / "index.html").read_text()

    def test_lot_size_is_never_assumed(self):
        assert "let _LOT_SIZE = null" in self.html
        assert re.search(r"_LOT_SIZE\s*\|\|\s*65", self.html) is None
        assert 'id="r-lotsize-display">65' not in self.html

    def test_expected_move_is_not_computed_client_side(self):
        assert "Math.sqrt(d.dte_cal/252)" not in self.html
        assert "Math.sqrt(d.dte_cal / 252)" not in self.html

    def test_single_vrp_formatter_and_label(self):
        # one formatter, used by dashboard, regime, strategy and the live panel
        assert self.html.count("const fmtVolPts") == 1
        assert self.html.count("fmtVolPts(") >= 5
        # the old "VIX − RV" tile override is gone
        assert "vix-rv*100" not in self.html.replace(" ", "")
        # the ⓘ tooltips come from /api/definitions
        assert "/api/definitions" in self.html
        assert "setTip('t-vrp', 'vrp'" in self.html

    def test_no_client_side_black_scholes(self):
        # S3: the page prices nothing itself — tickets come from /api/expiries/compare
        assert "buildTicketFromBS" not in self.html
        assert "buildCondorFromBS" not in self.html
        assert "_bsPrice" not in self.html
        assert "estimate (client-side BS" not in self.html
        assert "api('/api/expiries/compare')" in self.html
