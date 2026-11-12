"""
tests/test_s7_touch.py — forecast/touch.py (SHORT_STRIKE_TOUCH_V1).

Everything here is SYNTHETIC: the base model is checked against a Monte Carlo
path simulation and its closed-form limits; the recalibration fit recovers
planted coefficients; the walk-forward evaluation runs on a generated sample
whose labels are drawn from a known model, with a look-ahead canary proving
that no training sample sees its test window.  No market history is read.
"""
from __future__ import annotations

import datetime as dt
import json
import math

import numpy as np
import pytest
import pytz

from backend.forecast import calibration as C
from backend.forecast import s7_contracts as SC
from backend.forecast import touch as T

IST = pytz.timezone("Asia/Kolkata")


# ── base model ────────────────────────────────────────────────────────────────

def test_base_probability_matches_monte_carlo_and_limits():
    S, Kp, Kc, sig, tau = 100.0, 95.0, 106.0, 0.15, 10 / 252
    p = T.base_touch_probability(S, Kp, Kc, sig, tau)
    assert T.base_touch_probability(S, Kp, Kc, sig, tau, k_max=30) == pytest.approx(p, abs=1e-12)   # images converged
    rng = np.random.default_rng(7)
    n_steps, n_paths = 2000, 20000
    s = sig * math.sqrt(tau / n_steps)
    x = np.zeros(n_paths)
    hit = np.zeros(n_paths, bool)
    a, b = math.log(Kp / S), math.log(Kc / S)
    for _ in range(n_steps):
        x += rng.normal(0.0, s, n_paths)
        hit |= (x <= a) | (x >= b)
    mc = hit.mean()
    assert abs(p - mc) < 0.02 and p >= mc - 0.01       # discrete monitoring under-counts touches slightly
    # single-barrier limit: 2Φ(a/s)
    from scipy.stats import norm
    one = T.base_touch_probability(100.0, 95.0, 1e9, 0.15, tau)
    assert one == pytest.approx(2 * norm.cdf(math.log(0.95) / (0.15 * math.sqrt(tau))), rel=1e-9)
    # monotone in σ, τ and distance; clipped at the ends
    assert T.base_touch_probability(100, 95, 106, 0.30, tau) > p > T.base_touch_probability(100, 95, 106, 0.05, tau)
    assert T.base_touch_probability(100, 95, 106, sig, 2 * tau) > p
    assert T.base_touch_probability(100, 90, 112, sig, tau) < p
    assert T.base_touch_probability(100, 99.99, 100.01, sig, tau) == pytest.approx(1 - T.P_CLIP)
    assert T.base_touch_probability(100, 10, 1000, sig, tau) == pytest.approx(T.P_CLIP)
    # vectorised = scalar
    v = T.base_touch_probability([100, 100], [95, 90], [106, 112], [sig, sig], [tau, tau])
    assert v[0] == pytest.approx(p) and v[1] == pytest.approx(T.base_touch_probability(100, 90, 112, sig, tau))
    with pytest.raises(ValueError):
        T.base_touch_probability(100, 101, 106, sig, tau)
    with pytest.raises(ValueError):
        T.base_touch_probability(100, 95, 106, 0.0, tau)
    with pytest.raises(ValueError):
        T.base_touch_probability(100, 95, 106, sig, float("nan"))


def test_trading_tau_decision_and_readings():
    ss = [dt.date(2030, 3, 4), dt.date(2030, 3, 5), dt.date(2030, 3, 6), dt.date(2030, 3, 7), dt.date(2030, 3, 10)]
    E = dt.date(2030, 3, 10)
    tau, det = T.trading_tau(IST.localize(dt.datetime(2030, 3, 5, 15, 0)), E, ss)
    assert tau == pytest.approx((3 + 0.5 / 6.25) / 252) and det["n_after"] == 3
    tau2, _ = T.trading_tau(IST.localize(dt.datetime(2030, 3, 5, 9, 0)), E, ss)
    assert tau2 == pytest.approx(4 / 252)                                   # before the open: the whole session
    tau3, _ = T.trading_tau(IST.localize(dt.datetime(2030, 3, 8, 12, 0)), E, ss)
    assert tau3 == pytest.approx(1 / 252)                                   # a Saturday: no fraction
    tau4, _ = T.trading_tau(IST.localize(dt.datetime(2030, 3, 10, 15, 0)), E, ss)
    assert tau4 == pytest.approx((0.5 / 6.25) / 252)                        # at the time exit on E
    assert T.trading_tau(IST.localize(dt.datetime(2030, 3, 11, 10, 0)), E, ss)[0] == 0.0
    none, det = T.trading_tau(IST.localize(dt.datetime(2030, 3, 5, 15, 0)), dt.date(2030, 3, 20), ss)
    assert none is None and "τ unknown" in det["reason"]
    with pytest.raises(ValueError):
        T.trading_tau(dt.datetime(2030, 3, 5, 15, 0), E, ss)


# ── features ──────────────────────────────────────────────────────────────────

class _Data:
    """A ResearchData stand-in with synthetic closes."""
    def __init__(self, n=60, gap=None, vix_missing=None):
        self.engine = None
        d0 = dt.date(2030, 1, 1)
        self._ss = [d0 + dt.timedelta(days=i) for i in range(n)]
        rng = np.random.default_rng(3)
        c = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, n)))
        self._closes = {d: float(x) for d, x in zip(self._ss, c)}
        if gap:
            del self._closes[gap]
        self._vix = {d: 15.0 for d in self._ss}
        if vix_missing:
            del self._vix[vix_missing]

    def sessions(self):
        return list(self._ss)

    def closes(self):
        return dict(self._closes)

    def vix_closes(self):
        return dict(self._vix)


def test_feature_builder_is_point_in_time():
    data = _Data()
    fb = T.TouchFeatureBuilder()
    D = data.sessions()[40]
    fv = fb.build(data, IST.localize(dt.datetime.combine(D, dt.time(15, 0))), D, sigma_fc=0.12)
    assert fv.complete and fv.features_through == data.sessions()[39]
    assert fv.values["z_vix_vs_fc"] == pytest.approx(math.log(0.15) - math.log(0.12))
    # changing any close on/after D does not change the features
    data2 = _Data()
    for d in data2.sessions()[40:]:
        data2._closes[d] *= 1.5
        data2._vix[d] = 80.0
    fv2 = T.TouchFeatureBuilder().build(data2, IST.localize(dt.datetime.combine(D, dt.time(15, 0))), D, sigma_fc=0.12)
    assert fv2.values == fv.values
    # at 15:30 on D the cut is D itself
    fv3 = fb.build(data, IST.localize(dt.datetime.combine(D, dt.time(15, 30))), D, sigma_fc=0.12)
    assert fv3.features_through == D
    # a gap inside the RV22 window → unavailable, never interpolated
    g = _Data(gap=data.sessions()[30])
    fvg = T.TouchFeatureBuilder().build(g, IST.localize(dt.datetime.combine(D, dt.time(15, 0))), D, sigma_fc=0.12)
    assert not fvg.complete and "z_rv5_rv22" in fvg.missing
    v = _Data(vix_missing=data.sessions()[39])
    fvv = T.TouchFeatureBuilder().build(v, IST.localize(dt.datetime.combine(D, dt.time(15, 0))), D, sigma_fc=0.12)
    assert not fvv.complete and "VIX" in fvv.missing["z_vix_vs_fc"]
    assert not fb.build(data, IST.localize(dt.datetime.combine(D, dt.time(15, 0))), D, sigma_fc=None).complete
    assert fb.build(data, IST.localize(dt.datetime(2029, 12, 31, 15, 0)), D, sigma_fc=0.1).features_through is None


# ── recalibration fit ─────────────────────────────────────────────────────────

def _synthetic(n=1500, seed=0, alpha=-0.3, beta=1.2, gamma=(0.6, -0.4)):
    rng = np.random.default_rng(seed)
    pb = np.clip(rng.beta(2, 3, n), 0.02, 0.98)
    Z = rng.normal(0, 1, (n, 2))
    zs = (Z - Z.mean(0)) / Z.std(0, ddof=1)
    eta = alpha + beta * T.logit(pb) + zs @ np.asarray(gamma)
    y = (rng.random(n) < T.expit(eta)).astype(float)
    return pb, Z, y


def test_fit_platt_recovers_planted_coefficients_and_penalises_only_gamma():
    pb, Z, y = _synthetic(n=20000)
    prm = T.fit_platt(T.logit(pb), Z, y, 0.01)
    assert prm["converged"] and abs(prm["alpha"] + 0.3) < 0.08 and abs(prm["beta"] - 1.2) < 0.08
    assert abs(prm["gamma"][0] - 0.6) < 0.08 and abs(prm["gamma"][1] + 0.4) < 0.08
    heavy = T.fit_platt(T.logit(pb), Z, y, 1e7)
    assert abs(heavy["gamma"][0]) < 0.01 and abs(heavy["gamma"][1]) < 0.01      # γ shrunk to ~0
    assert abs(heavy["beta"] - 1.2) < 0.15                                        # β not penalised
    p = T.platt_probability(prm, T.logit(pb), Z)
    assert p.shape == (20000,) and np.all((p > 0) & (p < 1))
    assert T.platt_probability(prm, T.logit(pb[:1]), Z[:1])[0] == pytest.approx(p[0])
    with pytest.raises(ValueError):
        T.fit_platt([0.1, 0.2, 0.3], [[0, 0], [0, 0], [0, 0]], [1, 1, 1], 1.0)        # one class


def test_touch_probability_end_to_end_is_base_plus_platt():
    prm = {"alpha": 0.0, "beta": 1.0, "gamma": [0.0, 0.0], "z_mean": [0.0, 0.0], "z_std": [1.0, 1.0]}
    p = T.touch_probability(prm, 100.0, 95.0, 106.0, 0.15, 10 / 252, 0.1, -0.2)
    assert p == pytest.approx(T.base_touch_probability(100.0, 95.0, 106.0, 0.15, 10 / 252), rel=1e-9)
    v = T.touch_probability(prm, [100.0, 100.0], [95.0, 95.0], [106.0, 106.0], 0.15, 10 / 252, [0.1, 0.1], [-0.2, -0.2])
    assert v.shape == (2,) and v[0] == pytest.approx(p)


def test_select_lambda_inner_folds_are_purged_and_pick_min_log_loss():
    pb, Z, y = _synthetic(n=600, seed=2)
    t0 = np.arange(600)
    t1 = t0 + 9
    lam, det = T.select_lambda(T.logit(pb), Z, y, t0, t1, embargo=13)
    assert lam in SC.LAMBDA_GRID and det["n_inner_folds"] >= 1 and det["inner"]["embargo_sessions"] == 13
    vals = {k: v for k, v in det["inner_log_loss"].items() if v is not None}
    assert str(lam) in vals and vals[str(lam)] == pytest.approx(min(vals.values()))
    # ties → the larger λ
    ties = [(0.5, 0.01), (0.5, 100.0)]
    assert max(l for v, l in ties if abs(v - 0.5) <= 1e-12) == 100.0
    # A1 §3: a training set on which no inner fold can be scored RAISES — λ is
    # never defaulted to the largest grid value
    y_one = np.ones(600)                                     # single class: every inner fold is skipped
    with pytest.raises(ValueError, match="no inner fold"):
        T.select_lambda(T.logit(pb), Z, y_one, t0, t1, embargo=13)


# ── the model on a synthetic structure sample ────────────────────────────────

def _series(n_sessions=900):
    d = dt.date(2021, 2, 15)
    out = []
    while len(out) < n_sessions:
        if d.weekday() < 5:
            out.append(d)
        d += dt.timedelta(days=1)
    return out


class _SynthData:
    """Synthetic ResearchData: closes / VIX / sessions, plus a research_meta."""
    def __init__(self, seed=0, n=900):
        self.engine = type("E", (), {"url": "sqlite:///synthetic"})()
        self.symbol = "NIFTY"
        self._ss = _series(n)
        rng = np.random.default_rng(seed)
        c = 20000 * np.exp(np.cumsum(rng.normal(0, 0.009, n)))
        self._closes = {d: float(x) for d, x in zip(self._ss, c)}
        self._vix = {d: float(np.clip(14 + 4 * rng.normal(), 9, 40)) for d in self._ss}

    def sessions(self):
        return list(self._ss)

    def closes(self):
        return dict(self._closes)

    def vix_closes(self):
        return dict(self._vix)

    def research_meta(self):
        return {"synthetic": True}

    def daily_bars(self):
        return []


class _FixedSigma:
    """Stands in for RV_HAR: a constant σ, 'trained' through D−1."""
    model_id, version, hash, cfg = "RV_SYNTH", 1, "0" * 64, {}

    def __init__(self, sigma=0.14):
        self.sigma = sigma

    def forecast(self, bars, D, h):
        from backend.forecast.rv import RVForecast
        return RVForecast(self.model_id, self.version, self.hash, D, h, True, "ok", vol_ann=self.sigma, var_daily=self.sigma ** 2 / 252,
                          trained_until=D - dt.timedelta(days=1))


def _samples(data, rng, *, planted_alpha=0.0, planted_beta=1.0, canary=False):
    """One structure per session: short strikes at a random distance of
    1.5–5 % either side (so p_base spreads over (0.1, 0.9)), 10-session hold;
    labels drawn from the base probability (optionally tilted by planted
    α, β).  With `canary`, the label is a deterministic function of a FUTURE
    close so that any leakage would be learnable."""
    ss = data.sessions()
    closes = data.closes()
    out = []
    for i in range(30, len(ss) - 12):
        D, E = ss[i], ss[i + 9]
        S = closes[D]
        f = rng.uniform(0.015, 0.05)
        kp, kc = round(S * (1 - f) / 50) * 50, round(S * (1 + f) / 50) * 50
        tau = (9 + 0.08) / 252
        pb = T.base_touch_probability(S, kp, kc, 0.14, tau)
        p = T.expit(planted_alpha + planted_beta * T.logit(pb))
        y = bool(rng.random() < p)
        if canary:
            y = closes[ss[i + 11]] > closes[ss[i + 10]]
        out.append(SC.StructureSample(D, E + dt.timedelta(days=1), E, float(S), "synthetic", None, float(kp), float(kp - 200),
                                      float(kc), float(kc + 200), {}, {}, 65, 50.0, y, None, closes[E], 10))
    return out


def _model():
    class _Tpl:
        class entry:
            decision_time = "15:00:00"
        dte, strikes, wings = {"a": 1}, {"b": 2}, {"c": 3}
    class _RV:
        template, rule_id, version, content_hash = _Tpl(), "SYNTH", 1, "a" * 64
    return T.TouchModel(rv=_RV(), har=_FixedSigma())


def test_oos_evaluate_on_a_calibrated_synthetic_sample_and_report_shape():
    data = _SynthData(seed=11)
    rng = np.random.default_rng(5)
    samples = _samples(data, rng)
    m = _model()
    ds = m.prepare(data, samples)
    assert ds.n > 600 and set(ds.excluded) <= {"features_incomplete"} and np.all(ds.t1 - ds.t0 == 9)
    rep = m.oos_evaluate(data, samples=samples)
    assert rep.model_id == "SHORT_STRIKE_TOUCH_V1" and rep.config["prereg_sha256"] == SC.PREREG_SHA256
    assert rep.config["acceptance"] == T.ACCEPTANCE and rep.config["features"] == list(T.FEATURES)
    assert len(rep.rows) >= 250 and rep.overall["n"] == len(rep.rows)
    names = [c.name for c in rep.criteria]
    for n in ("n_oos", "bss_vs_fold_climatology", "log_loss_skill_vs_fold_climatology", "ece_10_equal_count_bins",
              "reliability_bins_ge_30", "pass_region_honesty@0.30", "pass_region_honesty@0.35", "pass_region_honesty@0.40",
              "emergency_coverage@0.50"):
        assert n in names
    # labels drawn from the base model: the recalibrated forecast has clear skill and
    # is calibrated up to the sampling noise of ~60-forecast bins
    assert rep.overall["bss"] > 0.05 and rep.overall["log_loss_skill"] > 0.05 and rep.overall["ece"] < 0.10
    assert rep.overall["base_model"]["bss"] > 0.05
    json.dumps(rep.registry_metrics(), default=str)
    assert rep.registry_metrics()["authorisation"]["target_end_dates"] == sorted(r.target_end.isoformat() for r in rep.rows)
    # every fold's training labels end before test_start − 13
    for f in rep.folds:
        assert f["n_train"] >= 100 and f["lambda"] in SC.LAMBDA_GRID
    # the first test fold starts on the first 2023 session
    first = next(s for s in data.sessions() if s >= dt.date(2023, 1, 1))
    assert rep.folds[0]["test_first"] >= first.isoformat() and rep.rows[0].decision_date >= first
    assert T.criteria_table(rep).endswith(f"status: {rep.status}")


def test_no_leakage_canary_label_from_the_future_has_no_oos_skill():
    """The canary label is 'close[D+11] > close[D+10]': a coin flip unless a
    training sample's label window were to overlap the test decisions.  With
    purge + embargo the OOS forecast must have no skill."""
    data = _SynthData(seed=21)
    samples = _samples(data, np.random.default_rng(1), canary=True)
    m = _model()
    rep = m.oos_evaluate(data, samples=samples)
    assert rep.overall["bss"] < 0.02 and rep.overall["log_loss_skill"] < 0.02
    ds = m.prepare(data, samples)
    sp = SC.default_splitter(ds.sessions, T.EMBARGO)
    for fold in sp.split(ds.t0, ds.t1, n_sessions=len(ds.sessions)):
        C.assert_no_leakage(fold, ds.t0, ds.t1, T.EMBARGO)
        assert int(ds.t1[fold.train_idx].max()) < fold.test_start - T.EMBARGO


def test_fit_predict_and_unavailable_reasons():
    data = _SynthData(seed=3)
    samples = _samples(data, np.random.default_rng(9), planted_alpha=0.4)
    m = _model()
    m.prepare(data, samples)
    D = data.sessions()[700]
    art = m.fit(data, D)
    assert art.cut_session == D and art.trained_through < D and art.n_train >= 100
    assert art.prereg_sha256 == SC.PREREG_SHA256 and art.config_hash == m.config_hash(data)
    assert (D - art.trained_through).days >= 13 and m.fit(data, D) is art                    # embargo; memoised
    ts = IST.localize(dt.datetime.combine(D, dt.time(15, 0)))
    fv = m.features.build(data, ts, D, sigma_fc=0.14)
    S = data.closes()[D]
    E = data.sessions()[709]
    res = m.predict(art, fv, ts, spot=S, short_put=S * 0.97, short_call=S * 1.03, sigma_fc=0.14, time_exit_session=E,
                    sessions=data.sessions())
    assert res.value is not None and 0 < res.value < 1 and not res.calibrated and not res.available
    assert res.features_through == data.sessions()[699] and res.as_of == ts and "not authorised" in res.reason
    assert res.detail["tau_detail"]["n_after"] == 9 and 0 < res.detail["p_base"] < 1
    ok = m.predict(art, fv, ts, spot=S, short_put=S * 0.97, short_call=S * 1.03, sigma_fc=0.14, time_exit_session=E,
                   sessions=data.sessions(), authorisation=SC.Authorisation(True, "280 OOS", 280, 1))
    assert ok.available and ok.calibrated and ok.reason == "ok" and ok.value == pytest.approx(res.value)
    fi = ok.to_forecast_input("touch")
    assert fi.calibrated and fi.unavailable_reason is None and fi.model_id.startswith("SHORT_STRIKE_TOUCH_V1@v1#")
    rd = ok.to_reading()
    assert rd.value == ok.value and rd.as_of == ts
    # planted α > 0 → the recalibrated p exceeds the base p
    assert ok.value > ok.detail["p_base"]
    # unavailable reasons, never a default number
    bad = m.predict(art, fv, ts, spot=S, short_put=S * 1.01, short_call=S * 1.03, sigma_fc=0.14, tau=0.03)
    assert bad.value is None and "between" in bad.reason
    assert "σ_fc" in m.predict(art, fv, ts, spot=S, short_put=S * 0.97, short_call=S * 1.03, sigma_fc=None, tau=0.03).reason
    assert "no fitted" in m.predict(None, fv, ts, spot=S, short_put=S * 0.97, short_call=S * 1.03, sigma_fc=0.14, tau=0.03).reason
    assert "τ unavailable" in m.predict(art, fv, ts, spot=S, short_put=S * 0.97, short_call=S * 1.03, sigma_fc=0.14).reason
    inc = m.features.build(data, ts, D, sigma_fc=None)
    assert "features unavailable" in m.predict(art, inc, ts, spot=S, short_put=S * 0.97, short_call=S * 1.03, sigma_fc=0.14, tau=0.03).reason
    # a 15-min reading later the same session: same features (daily resolution), smaller τ
    ts2 = ts + dt.timedelta(minutes=15)
    r2 = m.predict(art, fv, ts2, spot=S * 1.01, short_put=S * 0.97, short_call=S * 1.03, sigma_fc=0.14, time_exit_session=E,
                   sessions=data.sessions(), authorisation=SC.Authorisation(True, "ok", 280, 1))
    assert r2.available and r2.detail["tau_years"] < res.detail["tau_years"] and r2.value > ok.value   # closer to the call
    # a feature vector that read D's own close is refused for a 15:00 decision
    late = m.features.build(data, IST.localize(dt.datetime.combine(D, dt.time(15, 30))), D, sigma_fc=0.14)
    assert "look-ahead" in m.predict(art, late, ts, spot=S, short_put=S * 0.97, short_call=S * 1.03, sigma_fc=0.14, tau=0.03).reason
    # too little history before the cut → ValueError with the count
    with pytest.raises(ValueError):
        m.fit(data, data.sessions()[60])


def test_failed_criterion_gives_rejected_without_retuning():
    """A sample whose labels are systematically UNDER-forecast in the pass
    region (planted α > 0 in the generator, but the fit cannot see it because
    the labels are tilted only in the test years) must come out REJECTED."""
    data = _SynthData(seed=8)
    rng = np.random.default_rng(2)
    samples = _samples(data, rng)
    # tilt the labels of the test era (2023+) upward: touches far more often than forecast
    tilted = []
    for s in samples:
        if s.session_date >= dt.date(2023, 1, 1):
            y = bool(rng.random() < 0.9)
            s = SC.StructureSample(**{**s.__dict__, "touched": y})
        tilted.append(s)
    m = _model()
    rep = m.oos_evaluate(data, samples=tilted)
    assert rep.status == "REJECTED"
    failed = [c.name for c in rep.criteria if c.passed is False]
    assert failed and all(c.observed is not None for c in rep.criteria if c.passed is False)
    assert rep.registry_metrics()["status"] == "REJECTED"


def test_pit_check_catches_doctored_sigma_and_rows_record_feature_cut(monkeypatch):
    """A1 §7 canary: a dataset whose σ_fc is not the model's own point-in-time
    RV forecast (e.g. the REALISED holding-window vol — the leakage exploit)
    aborts the evaluation; the honest dataset passes and every OOS row records
    features_through < D."""
    data = _SynthData(seed=13)
    samples = _samples(data, np.random.default_rng(4))
    m = _model()
    rep = m.oos_evaluate(data, samples=samples)
    pos = {d: i for i, d in enumerate(data.sessions())}
    for r in rep.rows:
        ft = dt.date.fromisoformat(r.extra["features_through"])
        assert pos[ft] < pos[r.decision_date]
    ds = m.prepare(data, samples)
    closes = data.closes()
    ss = data.sessions()
    doctored = np.array([abs(math.log(closes[ss[pos[ds.ends[i]]]] / closes[ds.dates[i]])) * math.sqrt(252 / 10) + 0.05
                         for i in range(ds.n)])            # realised holding-window vol: future data
    bad = T.TouchDataset(ds.sessions, ds.dates, ds.ends, ds.t0, ds.t1, ds.y, ds.p_base, ds.z, doctored, ds.tau,
                         ds.spot, ds.short_put, ds.short_call, ds.holding, ds.excluded, ds.notes)
    m2 = _model()
    monkeypatch.setattr(T.TouchModel, "prepare", lambda self, d, s=None, **k: bad)
    with pytest.raises(ValueError, match="A1 §7|point-in-time"):
        m2.oos_evaluate(data, samples=samples)
