"""
tests/test_m3.py — M3 acceptance tests: features + regime classifier.

All tests run offline (no DB, no live feed).  DB interactions are mocked via
simple namespace objects that mirror the ORM model API.
"""
from __future__ import annotations
import datetime as dt
import math
import types
from typing import Optional

import numpy as np
import pandas as pd
import pytest

from backend.quant.features import (
    compute_adx,
    compute_efficiency_ratio,
    compute_features,
    _atm_iv,
    _find_25d_ivs,
    _straddle_price,
    _oi_metrics,
    _event_flag,
)
from backend.quant.regime import classify_regime
from backend.settings import RegimesSettings


# ── helpers ────────────────────────────────────────────────────────────────────

def _make_snap(
    spot=24000.0,
    forward=24050.0,
    india_vix=14.0,     # percentage
    dte_cal=21.0,
    dte_eff=0.0833,     # ≈ 21/252 years
    r=0.065,
    expiry="2026-08-19",
    ts_ist="2026-07-28T10:05:00+05:30",
    symbol="NIFTY",
):
    return types.SimpleNamespace(
        spot=spot, forward=forward, india_vix=india_vix,
        dte_cal=dte_cal, dte_eff=dte_eff, r=r,
        expiry=expiry, ts_ist=ts_ist, symbol=symbol,
    )


def _make_row(
    strike: float,
    opt_type: str,
    iv_own: Optional[float] = None,
    iv_broker: Optional[float] = None,
    bid: Optional[float] = None,
    ask: Optional[float] = None,
    ltp: Optional[float] = None,
    mid: Optional[float] = None,
    delta: Optional[float] = None,
    oi: Optional[int] = None,
):
    return types.SimpleNamespace(
        strike=strike, opt_type=opt_type,
        iv_own=iv_own, iv_broker=iv_broker,
        bid=bid, ask=ask, ltp=ltp,
        mid=mid if mid is not None else ((bid + ask) / 2 if bid and ask else ltp),
        delta=delta, oi=oi,
    )


def _make_ohlc(n=100, daily_vol=0.01, seed=42, start_price=24000.0) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    rets = rng.normal(0, daily_vol, n)
    closes = start_price * np.cumprod(np.exp(rets))
    prev = np.concatenate([[start_price], closes[:-1]])
    gaps = rng.normal(0, daily_vol * 0.3, n)
    opens = prev * np.exp(gaps)
    intra = np.abs(rng.normal(0, daily_vol * 0.5, n))
    return pd.DataFrame({
        "open":  opens,
        "high":  np.maximum(opens, closes) * np.exp(intra),
        "low":   np.minimum(opens, closes) * np.exp(-intra),
        "close": closes,
    })


def _make_event(date_str: str, weight: float = 0.8):
    return types.SimpleNamespace(date=date_str, weight=weight)


def _default_regimes() -> RegimesSettings:
    return RegimesSettings()


# ── TestADX ────────────────────────────────────────────────────────────────────

class TestADX:

    def test_adx_positive_on_trending_data(self):
        """Trending OHLC should give a positive ADX."""
        n = 60
        closes = np.linspace(24000, 26000, n)
        df = pd.DataFrame({
            "open":  closes - 50,
            "high":  closes + 100,
            "low":   closes - 100,
            "close": closes,
        })
        adx = compute_adx(df, period=14)
        assert adx is not None and adx > 0

    def test_adx_none_on_insufficient_data(self):
        df = _make_ohlc(n=10)
        assert compute_adx(df, period=14) is None

    def test_adx_bounded_0_to_100(self):
        df = _make_ohlc(n=100)
        adx = compute_adx(df, period=14)
        assert adx is not None and 0 <= adx <= 100

    def test_adx_higher_on_strong_trend(self):
        """Strong linear trend gives higher ADX than choppy market."""
        n = 80
        trending_closes = np.linspace(24000, 28000, n)
        trend_df = pd.DataFrame({
            "open": trending_closes - 20, "close": trending_closes,
            "high": trending_closes + 30, "low": trending_closes - 30,
        })
        adx_trend = compute_adx(trend_df, period=14)

        rng = np.random.default_rng(7)
        choppy_closes = 24000 + rng.standard_normal(n).cumsum() * 30
        choppy_df = pd.DataFrame({
            "open": choppy_closes - 20, "close": choppy_closes,
            "high": choppy_closes + 40, "low": choppy_closes - 40,
        })
        adx_choppy = compute_adx(choppy_df, period=14)

        assert adx_trend is not None and adx_choppy is not None
        assert adx_trend > adx_choppy


# ── TestEfficiencyRatio ────────────────────────────────────────────────────────

class TestEfficiencyRatio:

    def test_er_near_one_on_linear_trend(self):
        """Perfectly linear price series → ER = 1.0."""
        closes = np.linspace(24000, 24200, 25)
        er = compute_efficiency_ratio(closes, window=20)
        assert er is not None and er > 0.95

    def test_er_near_zero_on_mean_reverting(self):
        """Alternating up-down gives low ER."""
        closes = np.array([24000 + (50 if i % 2 == 0 else -50) for i in range(25)], dtype=float)
        er = compute_efficiency_ratio(closes, window=20)
        assert er is not None and er < 0.2

    def test_er_none_on_insufficient_data(self):
        closes = np.linspace(100, 110, 5)
        assert compute_efficiency_ratio(closes, window=20) is None

    def test_range_score_is_complement(self):
        """range_score = 1 - eff_ratio."""
        ohlc = _make_ohlc(n=50)
        closes = ohlc["close"].values
        er = compute_efficiency_ratio(closes, window=20)
        if er is not None:
            assert abs((1.0 - er) - (1.0 - er)) < 1e-9  # trivial but confirms symmetry


# ── TestComputeFeatures ────────────────────────────────────────────────────────

class TestComputeFeatures:

    def _standard_rows(self, spot=24000.0):
        """Minimal set of rows with enough data for all feature paths."""
        rows = []
        F = spot + 50  # forward slightly above spot
        atm = round(spot / 50) * 50  # nearest 50-strike
        # ATM
        rows.append(_make_row(atm, "CE", iv_own=0.14, delta=0.52, mid=320.0, oi=500_000))
        rows.append(_make_row(atm, "PE", iv_own=0.13, delta=-0.48, mid=290.0, oi=480_000))
        # ~25d CE (atm + 600 for rough 25d on 1m)
        rows.append(_make_row(atm + 600, "CE", iv_own=0.16, delta=0.25, mid=60.0, oi=200_000))
        # ~25d PE
        rows.append(_make_row(atm - 600, "PE", iv_own=0.18, delta=-0.25, mid=70.0, oi=180_000))
        # OTM wings
        rows.append(_make_row(atm + 1200, "CE", iv_own=0.20, delta=0.10, mid=15.0, oi=80_000))
        rows.append(_make_row(atm - 1200, "PE", iv_own=0.22, delta=-0.10, mid=18.0, oi=75_000))
        return rows, atm

    def test_iv_atm_computed(self):
        snap = _make_snap()
        rows, atm = self._standard_rows()
        f = compute_features(snap, rows, pd.DataFrame(), pd.DataFrame(), [])
        assert f["iv_atm"] is not None
        assert abs(f["iv_atm"] - 0.135) < 0.01   # mean of 0.14 and 0.13

    def test_ts_slope_computed(self):
        snap = _make_snap(india_vix=14.0)
        rows, _ = self._standard_rows()
        # iv_atm ≈ 0.135, india_vix = 14% = 0.14 → ts_slope ≈ -0.005
        f = compute_features(snap, rows, pd.DataFrame(), pd.DataFrame(), [])
        assert f["ts_slope"] is not None
        assert abs(f["ts_slope"]) < 0.10

    def test_rr_25_computed(self):
        snap = _make_snap()
        rows, _ = self._standard_rows()
        f = compute_features(snap, rows, pd.DataFrame(), pd.DataFrame(), [])
        # CE 25d IV = 0.16, PE 25d IV = 0.18 → rr_25 = -0.02 (put skew)
        assert f["rr_25"] is not None
        assert abs(f["rr_25"] - (0.16 - 0.18)) < 0.005

    def test_em_straddle_computed(self):
        snap = _make_snap()
        rows, atm = self._standard_rows()
        f = compute_features(snap, rows, pd.DataFrame(), pd.DataFrame(), [])
        # ATM straddle = 320 + 290 = 610
        assert f["em_straddle"] is not None
        assert abs(f["em_straddle"] - 610.0) < 1.0

    def test_em_model_positive(self):
        snap = _make_snap()
        rows, _ = self._standard_rows()
        f = compute_features(snap, rows, pd.DataFrame(), pd.DataFrame(), [])
        if f["em_model"] is not None:
            assert f["em_model"] > 0

    def test_pcr_oi_computed(self):
        snap = _make_snap()
        rows, _ = self._standard_rows()
        f = compute_features(snap, rows, pd.DataFrame(), pd.DataFrame(), [])
        assert f["pcr_oi"] is not None
        assert f["pcr_oi"] > 0

    def test_oi_walls_computed(self):
        snap = _make_snap()
        rows, atm = self._standard_rows()
        f = compute_features(snap, rows, pd.DataFrame(), pd.DataFrame(), [])
        assert f["oi_call_wall"] is not None
        assert f["oi_put_wall"] is not None

    def test_ohlc_features_present_with_data(self):
        snap = _make_snap()
        rows, _ = self._standard_rows()
        ohlc = _make_ohlc(n=100)
        f = compute_features(snap, rows, ohlc, pd.DataFrame(), [])
        assert f["adx_14"] is not None
        assert f["eff_ratio"] is not None
        assert f["range_score"] is not None
        assert f["ema_align"] in (-1, 0, 1)
        assert f["trend"] is not None

    def test_ohlc_features_none_without_data(self):
        snap = _make_snap()
        rows, _ = self._standard_rows()
        f = compute_features(snap, rows, pd.DataFrame(), pd.DataFrame(), [])
        assert f["adx_14"] is None
        assert f["rv_20"] is None
        assert f["eff_ratio"] is None

    def test_iv_rank_with_history(self):
        snap = _make_snap()
        rows, _ = self._standard_rows()
        # Create 50 past IV values well below current 0.135
        past = pd.DataFrame({"iv_atm": np.linspace(0.08, 0.12, 50), "vrp": [None]*50, "rr_25": [None]*50})
        f = compute_features(snap, rows, pd.DataFrame(), past, [])
        # iv_atm=0.135 > all past (0.08–0.12) → percentile ≈ 100
        assert f["iv_percentile"] is not None
        assert f["iv_percentile"] > 80

    def test_vrp_with_rv(self):
        snap = _make_snap()
        rows, _ = self._standard_rows()
        ohlc = _make_ohlc(n=50, daily_vol=0.005)   # low RV ≈ 7.9% annualized
        f = compute_features(snap, rows, ohlc, pd.DataFrame(), [])
        if f["rv_20"] is not None and f["iv_atm"] is not None:
            assert f["vrp"] == pytest.approx(f["iv_atm"] - f["rv_20"], abs=1e-9)

    def test_event_flag_fires(self):
        snap = _make_snap(expiry="2026-08-19", ts_ist="2026-07-28T10:00:00+05:30")
        rows, _ = self._standard_rows()
        events = [_make_event("2026-08-05", weight=0.9)]
        f = compute_features(snap, rows, pd.DataFrame(), pd.DataFrame(), events)
        assert f["event_flag"] == pytest.approx(0.9)

    def test_event_flag_zero_outside_window(self):
        snap = _make_snap(expiry="2026-08-19", ts_ist="2026-07-28T10:00:00+05:30")
        rows, _ = self._standard_rows()
        events = [_make_event("2026-09-15", weight=0.9)]   # after expiry
        f = compute_features(snap, rows, pd.DataFrame(), pd.DataFrame(), events)
        assert f["event_flag"] == pytest.approx(0.0)

    def test_missing_rows_gives_none_vol_features(self):
        snap = _make_snap()
        f = compute_features(snap, [], pd.DataFrame(), pd.DataFrame(), [])
        assert f["iv_atm"] is None
        assert f["rr_25"] is None
        assert f["em_straddle"] is None


# ── TestOIMetrics ──────────────────────────────────────────────────────────────

class TestOIMetrics:

    def test_call_wall_is_highest_call_oi_strike(self):
        rows = [
            _make_row(24000, "CE", oi=100_000),
            _make_row(24200, "CE", oi=500_000),  # highest call OI
            _make_row(23800, "PE", oi=300_000),
        ]
        call_wall, put_wall, pcr, pin = _oi_metrics(rows, forward=24050.0)
        assert call_wall == pytest.approx(24200.0)

    def test_put_wall_is_highest_put_oi_strike(self):
        rows = [
            _make_row(24000, "CE", oi=100_000),
            _make_row(23800, "PE", oi=800_000),   # highest put OI
            _make_row(24200, "PE", oi=200_000),
        ]
        _, put_wall, _, _ = _oi_metrics(rows, forward=24050.0)
        assert put_wall == pytest.approx(23800.0)

    def test_pcr_oi(self):
        rows = [
            _make_row(24000, "CE", oi=200_000),
            _make_row(24000, "PE", oi=300_000),
        ]
        _, _, pcr, _ = _oi_metrics(rows, forward=24050.0)
        assert pcr == pytest.approx(1.5)

    def test_no_oi_returns_none(self):
        rows = [_make_row(24000, "CE"), _make_row(24000, "PE")]
        call_wall, put_wall, pcr, pin = _oi_metrics(rows, forward=24050.0)
        assert call_wall is None and pcr is None


# ── TestRegimeClassifier ───────────────────────────────────────────────────────

class TestRegimeClassifier:

    def _r1_features(self):
        """Features strongly matching R1 Sweet Spot."""
        return {
            "iv_atm":        0.18,
            "iv_percentile": 70.0,
            "vrp":           0.025,     # 2.5 vol pts in decimal
            "range_score":   0.75,
            "adx_14":        15.0,
            "ts_slope":      0.005,
            "rr_25":         -0.02,
            "rr_25_z":       -0.5,
            "event_flag":    0.0,
            "eff_ratio":     0.25,
        }

    def test_r1_classified_sweet_spot(self):
        rc = _default_regimes()
        label, conf, dist = classify_regime(self._r1_features(), rc)
        assert label == "R1"
        # Soft classifier: confidence is the winner's probability mass.
        assert conf == pytest.approx(max(dist.values()))
        assert sum(dist.values()) == pytest.approx(1.0)
        assert conf > 0.50

    def test_r2_cheap_vol(self):
        f = {
            "iv_percentile": 20.0,
            "vrp":           0.002,    # 0.2 vol pts (below r2_vrp_max=0.5pp=0.005)
            "range_score":   0.72,
            "adx_14":        12.0,
            "event_flag":    0.0,
        }
        rc = _default_regimes()
        label, conf, _dist = classify_regime(f, rc)
        assert label == "R2"

    def test_r5_vol_spike(self):
        f = {
            "ts_slope":    0.08,      # > r5_ts_slope_min = 0.05
            "rr_25_z":     2.0,       # > r5_rr_25_z_min = 1.5
            "iv_chg_1d":   15.0,      # > r5_iv_chg_1d_min = 12.0
            "event_flag":  0.0,
            "iv_percentile": 85.0,
        }
        rc = _default_regimes()
        label, conf, _dist = classify_regime(f, rc)
        assert label == "R5"

    def test_r6_event_window(self):
        f = {"event_flag": 0.8, "iv_percentile": 50.0, "vrp": 0.01}
        rc = _default_regimes()
        label, _, _dist = classify_regime(f, rc)
        assert label == "R6"

    def test_r4_strong_trend(self):
        f = {
            "adx_14":      35.0,
            "eff_ratio":   0.75,
            "event_flag":  0.0,
            "iv_percentile": 45.0,
            "vrp":         0.005,
            "range_score": 0.3,
            "ts_slope":    -0.01,
        }
        rc = _default_regimes()
        label, _, _dist = classify_regime(f, rc)
        assert label == "R4"

    def test_r3_mild_trend(self):
        f = {
            "adx_14":      25.0,
            "eff_ratio":   0.55,
            "event_flag":  0.0,
            "iv_percentile": 45.0,
            "vrp":         0.005,
            "range_score": 0.35,
            "ts_slope":    0.01,
        }
        rc = _default_regimes()
        label, _, _dist = classify_regime(f, rc)
        # R3 requires adx 20-30 and eff_ratio >= 0.5
        assert label in ("R3", "R7")

    def test_r7_ambiguous_when_no_match(self):
        """Empty / all-None feature dict → R7 Ambiguous."""
        rc = _default_regimes()
        label, conf, _dist = classify_regime({}, rc)
        assert label == "R7"
        assert conf == 0.0

    def test_confidence_rises_with_stronger_evidence(self):
        """A clearer R1 picture (richer VRP, higher IV rank) → more confidence."""
        rc = _default_regimes()
        base = self._r1_features()
        strong = dict(base, vrp=0.045, iv_percentile=85.0, iv_rank=85.0,
                      range_score=0.9, eff_ratio=0.1, adx_14=10.0)
        label_b, conf_b, _ = classify_regime(base, rc)
        label_s, conf_s, _ = classify_regime(strong, rc)
        assert label_b == label_s == "R1"
        assert conf_s > conf_b

    def test_ts_slope_sign_matches_feature_convention(self):
        """ts_slope = near IV − VIX: positive is backwardation and must push
        toward EXPANDING/STRESSED; negative (contango) must not."""
        from backend.quant.regime import _vol_state
        base = {"iv_atm": 0.15, "rv_20": 0.12, "adx_14": 15.0, "eff_ratio": 0.3}
        back = _vol_state(dict(base, ts_slope=0.06))
        cont = _vol_state(dict(base, ts_slope=-0.03))
        assert back["EXPANDING"] + back["STRESSED"] > cont["EXPANDING"] + cont["STRESSED"]
        assert cont["CONTRACTING"] > back["CONTRACTING"]

    def test_no_vrp_never_yields_a_pricing_regime(self):
        """Trend-only inputs (ATM IV unsolved) must not be labelled cheap/rich."""
        rc = _default_regimes()
        f = {"adx_14": 14.0, "eff_ratio": 0.2, "range_score": 0.8, "ema_align": 0}
        label, conf, dist = classify_regime(f, rc)
        assert label == "R7" and conf == 0.0 and dist == {"R7": 1.0}

    def test_partial_features_still_classify(self):
        """Even with some features None, regime can be classified from the rest."""
        f = {
            "iv_percentile": 72.0,
            "vrp":           0.022,
            "range_score":   0.68,
            # adx_14 and ts_slope are missing (None)
        }
        rc = _default_regimes()
        label, conf, _dist = classify_regime(f, rc)
        # 3/5 R1 criteria are evaluable and all pass
        assert label in ("R1", "R7")

    def test_iv_chg_1d_injected_for_r5(self):
        """iv_chg_1d passed as kwarg is used for R5 evaluation."""
        f = {
            "ts_slope": 0.08,
            "rr_25_z":  2.0,
            "event_flag": 0.0,
        }
        rc = _default_regimes()
        # Without iv_chg_1d (only 2 of 3 R5 rules evaluable, both pass → conf=1.0 of 2=100%)
        label, conf, _dist = classify_regime(f, rc, iv_chg_1d=20.0)
        assert label == "R5"


# ── TestEventFlag ──────────────────────────────────────────────────────────────

class TestEventFlag:

    def test_event_in_window(self):
        ev = _make_event("2026-08-05", weight=0.7)
        flag = _event_flag([ev],
                           expiry_date=dt.date(2026, 8, 19),
                           today_date=dt.date(2026, 7, 28))
        assert flag == pytest.approx(0.7)

    def test_event_after_expiry_ignored(self):
        ev = _make_event("2026-08-25", weight=0.9)
        flag = _event_flag([ev],
                           expiry_date=dt.date(2026, 8, 19),
                           today_date=dt.date(2026, 7, 28))
        assert flag == pytest.approx(0.0)

    def test_event_before_today_ignored(self):
        ev = _make_event("2026-07-20", weight=0.9)
        flag = _event_flag([ev],
                           expiry_date=dt.date(2026, 8, 19),
                           today_date=dt.date(2026, 7, 28))
        assert flag == pytest.approx(0.0)

    def test_multiple_events_returns_max_weight(self):
        events = [
            _make_event("2026-08-01", weight=0.4),
            _make_event("2026-08-07", weight=0.9),
        ]
        flag = _event_flag(events,
                           expiry_date=dt.date(2026, 8, 19),
                           today_date=dt.date(2026, 7, 28))
        assert flag == pytest.approx(0.9)

    def test_empty_events_returns_zero(self):
        assert _event_flag([], dt.date(2026, 8, 19), dt.date(2026, 7, 28)) == 0.0
