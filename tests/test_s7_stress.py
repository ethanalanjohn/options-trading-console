"""
tests/test_s7_stress.py — forecast/stress.py (STRESS_TRANSITION_3S_V1, S7 Build).

Every series here is SYNTHETIC (numpy RNG with fixed seeds, a regime-switching
toy with a VIX run-up before each switch); nothing reads market history.  The
DB tests use temp SQLite files holding fixture rows only.  They pin:
  * the 12 pre-registered feature definitions against hand computation,
  * point-in-time features (nothing after L can change them; a planted
    look-ahead canary),
  * the missing-input rule (no default, the reason is named),
  * the logistic fit (analytic gradient, unpenalised intercept, λ shrinkage),
  * nested λ selection that never sees the training set's own future,
  * purged + embargoed OOS folds with no leakage; a fit at a cut session is
    bit-identical when every datum after the cut is changed,
  * the criteria → status rule (CALIBRATED iff nothing failed, REJECTED with
    the numbers otherwise) and the registry row (prereg sha, append-only),
  * authorisation: a value is never `calibrated` without a CALIBRATED row.
"""
from __future__ import annotations

import datetime as dt
import json
import math

import numpy as np
import pytest
import pytz
from sqlalchemy import create_engine, text

from backend.forecast import calibration as CAL
from backend.forecast import s7_contracts as SC
from backend.forecast import stress as ST
from backend.forecast import stress_labels as SL

IST = pytz.timezone("Asia/Kolkata")
A6 = SL.StressParams(3, 0.25, 2.5, 20, "or")


# ── fixtures ──────────────────────────────────────────────────────────────────

def _weekdays(start: dt.date, n: int) -> list[dt.date]:
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += dt.timedelta(days=1)
    return out


def _synthetic(n=680, seed=7, start=dt.date(2021, 6, 1)):
    """Regime-switching toy: calm σ 0.7 % / stressed σ 2.2 %; VIX tracks the
    regime vol and RUNS UP over the 5 sessions before a calm→stress switch
    (a learnable precursor).  Returns (sessions, closes, vix)."""
    rng = np.random.default_rng(seed)
    ss = _weekdays(start, n)
    calm, stressed = 0.007, 0.022
    state = np.zeros(n, dtype=int)
    for i in range(1, n):
        if state[i - 1] == 0:
            state[i] = 1 if rng.random() < 0.025 else 0
        else:
            state[i] = 0 if rng.random() < 0.18 else 1
    sig = np.where(state == 1, stressed, calm)
    r = rng.standard_normal(n) * sig
    r[0] = 0.0
    px = 10000.0 * np.exp(np.cumsum(r))
    vix = 100.0 * sig * math.sqrt(252) * np.exp(0.03 * rng.standard_normal(n))
    switches = [i for i in range(1, n) if state[i] == 1 and state[i - 1] == 0]
    for i in switches:
        for k in range(1, 6):
            if i - k >= 0 and state[i - k] == 0:
                vix[i - k] *= 1.0 + 0.06 * (6 - k)
    closes = {d: float(px[i]) for i, d in enumerate(ss)}
    vx = {d: float(vix[i]) for i, d in enumerate(ss)}
    return ss, closes, vx


def _make_db(path, sessions, closes, vix, *, bhavcopy_through=None):
    eng = create_engine(f"sqlite:///{path}")
    with eng.begin() as cx:
        cx.execute(text("CREATE TABLE fo_bhavcopy_row (trade_date TEXT, symbol TEXT)"))
        cx.execute(text("CREATE TABLE daily_ohlc (symbol TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL)"))
        cx.execute(text("CREATE TABLE india_vix_daily (date TEXT, close REAL)"))
        for d in sessions:
            if bhavcopy_through is None or d <= bhavcopy_through:
                cx.execute(text("INSERT INTO fo_bhavcopy_row VALUES (:d, 'NIFTY')"), {"d": d.isoformat()})
            if d in closes:
                c = closes[d]
                cx.execute(text("INSERT INTO daily_ohlc VALUES ('NIFTY', :d, :o, :h, :l, :c)"),
                           {"d": d.isoformat(), "o": c, "h": c * 1.005, "l": c * 0.995, "c": c})
            if d in vix:
                cx.execute(text("INSERT INTO india_vix_daily VALUES (:d, :v)"), {"d": d.isoformat(), "v": vix[d]})
    return eng


@pytest.fixture(scope="module")
def toy():
    return _synthetic()


@pytest.fixture(scope="module")
def series(toy):
    ss, c, v = toy
    return ST.build_series(ss, c, v, A6)


# ── features ──────────────────────────────────────────────────────────────────

def test_feature_definitions_match_hand_computation(toy, series):
    ss, c, v = toy
    S = series
    i = 300
    C = np.array([c[d] for d in ss])
    V = np.array([v[d] for d in ss])
    r = np.concatenate([[np.nan], np.log(C[1:] / C[:-1])])
    sig20 = lambda s: np.std(r[s - 20:s], ddof=1)                          # noqa: E731  r_{s-20..s-1}
    rv = lambda s, n: math.sqrt(np.mean(r[s - n + 1:s + 1] ** 2))          # noqa: E731
    vals, miss = ST.features_at(S, i)
    assert not miss and set(vals) == set(ST.STRESS_FEATURES)
    w = V[i - 59:i + 1]
    exp = {"vix_log": math.log(V[i]), "vix_z60": (V[i] - w.mean()) / np.std(w, ddof=1),
           "vix_chg1": math.log(V[i] / V[i - 1]), "vix_chg5": math.log(V[i] / V[i - 5]),
           "rv5_rv22": math.log(rv(i, 5) / rv(i, 22)), "rv22_log": math.log(math.sqrt(252) * rv(i, 22)),
           "absret_z1": abs(r[i]) / sig20(i), "max_absret_z5": max(abs(r[s]) / sig20(s) for s in range(i - 4, i + 1)),
           "vrp22": V[i] / 100 - math.sqrt(252) * rv(i, 22), "ret5": math.log(C[i] / C[i - 5]),
           "ret22": math.log(C[i] / C[i - 22])}
    for k, e in exp.items():
        assert vals[k] == pytest.approx(e, rel=1e-9), k
    trig = SL.trigger_sessions(ss, c, v, A6)
    past = [t["index"] for t in trig if t["index"] <= i]
    gap = i - past[-1] if past else None
    assert vals["since_trigger"] == pytest.approx(math.log(1 + min(60, gap)) if gap is not None else math.log(61))
    assert S.features[i].tolist() == pytest.approx([vals[f] for f in ST.STRESS_FEATURES])


def test_features_are_point_in_time_planted_canary(toy):
    ss, c, v = toy
    i = 250
    base = ST.build_series(ss, c, v, A6)
    c2, v2 = dict(c), dict(v)
    for d in ss[i + 1:]:                            # rewrite EVERYTHING after L: a crash and a VIX explosion
        c2[d] = c[d] * 0.5
        v2[d] = v[d] * 4.0
    alt = ST.build_series(ss, c2, v2, A6)
    for j in range(0, i + 1):
        assert alt.missing[j] == base.missing[j]
        np.testing.assert_array_equal(alt.features[j], base.features[j])
    assert alt.labels[i] != base.labels[i] or alt.labels[i - 1] != base.labels[i - 1]    # the canary hit the LABEL
    assert not np.array_equal(alt.features[i + 1], base.features[i + 1])


def test_feature_builder_uses_pit_cut(toy, tmp_path):
    ss, c, v = toy
    eng = _make_db(tmp_path / "f.db", ss, c, v)
    data = SC.ResearchData(eng)
    b = ST.StressFeatureBuilder(A6)
    D = ss[400]
    at_1500 = b.build(data, IST.localize(dt.datetime.combine(D, dt.time(15, 0))), D)
    at_1530 = b.build(data, IST.localize(dt.datetime.combine(D, dt.time(15, 30))), D)
    assert at_1500.features_through == ss[399] and at_1530.features_through == D
    S = ST.series_for(data, A6)
    assert at_1500.vector(ST.STRESS_FEATURES) == pytest.approx(S.features[399].tolist())
    assert at_1530.vector(ST.STRESS_FEATURES) == pytest.approx(S.features[400].tolist())
    assert isinstance(b, SC.FeatureBuilder)
    with pytest.raises(ValueError):
        b.build(data, dt.datetime(2022, 1, 1, 15), D)                    # naive as_of refused


def test_missing_vix_close_makes_sample_unavailable_with_reason(toy):
    ss, c, v = toy
    v2 = dict(v)
    k = 300
    del v2[ss[k]]
    S = ST.build_series(ss, c, v2, A6)
    assert "vix_log" in S.missing[k] and "VIX" in S.missing[k]["vix_log"]
    for j in range(k, k + 60):                                            # the 60-session z-score window
        assert "vix_z60" in S.missing[j] and np.isnan(S.features[j]).all()
    assert not S.missing[k + 60]
    assert "vix_chg5" in S.missing[k + 5] and "vix_chg5" not in S.missing[k + 6]
    idx = S.sample_arrays()[0]
    # the sample for decision D uses the FEATURE ROW AT D−1 (A1 §1): the blanked
    # feature rows k..k+59 exclude decisions k+1..k+60, while decision k itself
    # (feature row k−1, complete) stays usable
    assert not any(k + 1 <= j <= k + 60 for j in idx)
    assert k not in S.labels                     # V_k is the LABEL's base: deleting it removes the label, not a feature
    assert k + 61 in idx                         # feature row k+60 is complete again → the decision is usable
    ex = S.exclusions()
    assert ex["incomplete_by_feature"]["vix_z60"] >= 60 and ex["usable_samples"] == len(idx)


def test_missing_close_breaks_return_windows(toy):
    ss, c, v = toy
    c2 = dict(c)
    k = 320
    del c2[ss[k]]
    S = ST.build_series(ss, c2, v, A6)
    assert np.isnan(S.ret[k]) and np.isnan(S.ret[k + 1])
    assert "absret_z1" in S.missing[k] and "rv5_rv22" in S.missing[k + 10] and "ret22" in S.missing[k + 20]
    assert "ret22" not in S.missing[k + 23] and "rv5_rv22" not in S.missing[k + 23]


def test_triggers_are_knowable_at_their_own_close(toy):
    ss, c, v = toy
    full = {t["session"] for t in SL.trigger_sessions(ss, c, v, A6)}
    cut = 350
    part = {t["session"] for t in SL.trigger_sessions(ss[:cut + 1], c, v, A6)}
    assert part == {d for d in full if d <= ss[cut]}


def test_label_window_is_three_sessions_and_matches_label_series(toy, series):
    ss, c, v = toy
    S = series
    idx, t0, t1, y = S.sample_arrays()
    assert np.all(t1 - t0 == 3) and len(idx) > 400 and 0 < y.sum() < len(y)
    rows = {r.session: r for r in SL.label_series(ss, c, v, A6, non_decision=SL.MUHURAT_SESSIONS.keys())}
    for i in idx:
        assert S.labels[i] == (1 if rows[ss[i]].label else 0) and ss[t1[list(idx).index(i)]] == rows[ss[i]].window_end


# ── logistic regression ───────────────────────────────────────────────────────

def test_logistic_gradient_matches_finite_differences():
    rng = np.random.default_rng(1)
    Z = rng.standard_normal((40, 4))
    y = (rng.random(40) < 0.4).astype(float)
    th = rng.standard_normal(5)
    J, g = ST._objective(th, Z, y, 2.0)
    for k in range(5):
        e = np.zeros(5)
        e[k] = 1e-6
        num = (ST._objective(th + e, Z, y, 2.0)[0] - ST._objective(th - e, Z, y, 2.0)[0]) / 2e-6
        assert g[k] == pytest.approx(num, abs=1e-6)


def test_logistic_fit_recovers_signs_and_lambda_shrinks_weights_not_intercept():
    rng = np.random.default_rng(2)
    X = rng.standard_normal((600, 3)) * [1.0, 5.0, 0.2]        # unequal scales: standardisation must handle them
    logit = 1.5 * (X[:, 0]) - 0.6 * (X[:, 1] / 5.0) + 0.0 * X[:, 2] - 1.2
    y = (rng.random(600) < 1 / (1 + np.exp(-logit))).astype(float)
    small = ST.fit_logistic(X, y, 0.01)
    big = ST.fit_logistic(X, y, 1e6)
    assert small["converged"] and small["w"][0] > 0.8 and small["w"][1] < -0.2
    assert np.linalg.norm(big["w"]) < 0.01 < np.linalg.norm(small["w"])
    assert big["b"] == pytest.approx(math.log(y.mean() / (1 - y.mean())), abs=0.02)   # intercept unpenalised
    p = ST.predict_logistic(small, X)
    assert p.shape == (600,) and 0 < p.min() < p.max() < 1
    with pytest.raises(ValueError):
        ST.fit_logistic(X, np.zeros(600), 1.0)                 # single class: no fit, no default


def test_lambda_selection_is_nested_and_blind_to_the_test(monkeypatch):
    rng = np.random.default_rng(3)
    n = 400
    t0 = np.arange(n)
    t1 = t0 + 3
    X = rng.standard_normal((n, 3))
    y = (rng.random(n) < 1 / (1 + np.exp(-(1.2 * X[:, 0] - 0.5)))).astype(float)
    n_ts = 403
    seen = []
    orig = ST.fit_logistic

    def spy(Xtr, ytr, lam):
        seen.append(len(ytr))
        return orig(Xtr, ytr, lam)
    monkeypatch.setattr(ST, "fit_logistic", spy)
    lam, table = ST.select_lambda(X, y, t0, t1, n_ts)
    assert lam in SC.LAMBDA_GRID and len(table) == len(SC.LAMBDA_GRID)
    assert max(seen) < n                                        # no inner fit ever used the whole training set
    sp = ST.inner_splitter(n_ts)
    assert sp.first_train_sessions == 201 and sp.test_sessions == 68 and sp.embargo_sessions == 3
    for f in sp.split(t0, t1, n_sessions=n_ts):
        CAL.assert_no_leakage(f, t0, t1, 3)
        assert t0[f.test_idx].max() < n_ts
    with pytest.raises(ValueError):                             # a label ending at/after the cut would leak
        ST.select_lambda(X, y, t0, t1, 390)
    monkeypatch.setattr(CAL, "log_loss", lambda p, y, eps=CAL.EPS: 0.5)   # all tied → the larger λ
    assert ST.select_lambda(X, y, t0, t1, n_ts)[0] == max(SC.LAMBDA_GRID)


# ── OOS evaluation on a synthetic DB ──────────────────────────────────────────

def test_oos_folds_have_no_leakage_and_future_data_cannot_change_a_fit(toy, tmp_path):
    ss, c, v = toy
    eng = _make_db(tmp_path / "a.db", ss, c, v)
    data = SC.ResearchData(eng)
    m = ST.StressTransitionV1(A6)
    rep = m.oos_evaluate(data)
    assert rep.model_id == "STRESS_TRANSITION_3S_V1" and rep.version == 1
    assert rep.config["prereg_sha256"] == SC.PREREG_SHA256 and rep.config["features"] == list(ST.STRESS_FEATURES)
    assert len(rep.folds) >= 3 and len(rep.rows) >= 150
    S = ST.series_for(data, A6)
    pos = {d: i for i, d in enumerate(S.sessions)}
    first_test = dt.date.fromisoformat(rep.folds[0]["test_first"])
    assert first_test >= dt.date(2023, 1, 1) and S.sessions[pos[first_test] - 1] < dt.date(2023, 1, 1)
    by_fold = {}
    for r in rep.rows:
        assert pos[r.target_end] == pos[r.decision_date] + 3 and r.outcome in (0.0, 1.0) and 0 < r.forecast < 1
        by_fold.setdefault(r.fold, []).append(r)
    for f in rep.folds:
        a = pos[dt.date.fromisoformat(f["test_first"])]
        assert pos[dt.date.fromisoformat(f["trained_through"])] < a - 3           # purge + embargo
        assert f["lambda"] in SC.LAMBDA_GRID and f["converged"]
        rows = by_fold[f["k"]]
        assert all(r.reference == f["train_pos_rate"] for r in rows) and len(rows) == f["n_test"]
        assert all(a <= pos[r.decision_date] < pos[dt.date.fromisoformat(f["test_last"])] + 1 for r in rows)
    assert rep.status == SC.decide_status(rep.criteria)
    assert {c.name for c in rep.criteria} >= {"n_oos", "bss", "log_loss_skill", "ece", "reliability_bins",
                                              "pass_region@0.15", "pass_region@0.20", "pass_region@0.25"}
    # a deployed fit at a cut is bit-identical when every datum after the cut changes
    k = 520
    c2, v2 = dict(c), dict(v)
    for d in ss[k:]:
        c2[d], v2[d] = c[d] * (0.6 if pos[d] % 2 else 1.4), v[d] * 3.0
    eng2 = _make_db(tmp_path / "b.db", ss, c2, v2)
    data2 = SC.ResearchData(eng2)
    art1 = m.fit(data, ss[k])
    art2 = ST.StressTransitionV1(A6).fit(data2, ss[k])
    assert art1.params["w"] == art2.params["w"] and art1.params["b"] == art2.params["b"]
    assert art1.params["lambda"] == art2.params["lambda"] and art1.n_train == art2.n_train
    assert pos[art1.trained_through] < k - 3 and art1.cut_session == ss[k]
    assert art1.config_hash == m.identity_hash and art1.prereg_sha256 == SC.PREREG_SHA256
    with pytest.raises(ValueError):                              # too few resolved labels: no fit, no default
        m.fit(data, ss[80])


def test_registry_row_carries_prereg_sha_status_and_is_append_only(toy, tmp_path):
    from sqlalchemy.orm import sessionmaker
    from backend.forecast.registry import ensure_tables, ForecastModelRow
    ss, c, v = toy
    eng = _make_db(tmp_path / "r.db", ss, c, v)
    data = SC.ResearchData(eng)
    m = ST.StressTransitionV1(A6)
    rep = m.oos_evaluate(data)
    ensure_tables(eng)
    with sessionmaker(bind=eng)() as db:
        row = ST.register(db, rep)
        db.commit()
        cfg, met = json.loads(row.config_json), json.loads(row.metrics_json)
        assert row.status == rep.status in (SC.STATUS_CALIBRATED, SC.STATUS_REJECTED) and row.kind == "probability"
        assert cfg["prereg_sha256"] == SC.PREREG_SHA256 and cfg["model_id"] == "STRESS_TRANSITION_3S_V1"
        assert met["criteria"] and all("observed" in x and "passed" in x for x in met["criteria"])
        assert met["authorisation"]["target_end_dates"] == sorted(r.target_end.isoformat() for r in rep.rows)
        assert row.trained_until == max(r.target_end for r in rep.rows).isoformat()
        assert m.registry_row(db).id == row.id
        row2 = ST.register(db, rep)
        db.commit()
        assert row2.id > row.id and m.registry_row(db).id == row2.id          # append, latest wins
        with pytest.raises(Exception):
            db.execute(text("UPDATE forecast_model_registry SET status = 'CALIBRATED' WHERE id = :i"), {"i": row.id})
        db.rollback()
        assert db.query(ForecastModelRow).count() == 2


def test_score_criteria_decide_status_without_retuning():
    m = ST.StressTransitionV1(A6)
    rng = np.random.default_rng(5)

    def rows(p, y, ref=0.1):
        return [SC.OOSRow(dt.date(2023, 1, 1) + dt.timedelta(days=i), dt.date(2023, 1, 4) + dt.timedelta(days=i),
                          float(pi), float(yi), ref, 0) for i, (pi, yi) in enumerate(zip(p, y))]
    p = rng.uniform(0.01, 0.3, 2000)
    y = (rng.random(2000) < p).astype(float)                    # perfectly calibrated draws
    summ, crit = m.score(rows(p, y))
    assert SC.decide_status(crit) == SC.STATUS_CALIBRATED and summ["bss"] > 0 and summ["ece"] <= 0.05
    bad = y.copy()
    bad[p < 0.05] = (rng.random((p < 0.05).sum()) < 0.3)        # one pass-region bin lies: obs 0.30 at p ≈ 0.03
    summ, crit = m.score(rows(p, bad))
    by = {c.name: c for c in crit}
    assert by["reliability_bins"].passed is False and by["reliability_bins"].observed > 0.05
    assert SC.decide_status(crit) == SC.STATUS_REJECTED
    summ, crit = m.score(rows(p[:100], y[:100]))
    by = {c.name: c for c in crit}
    assert by["n_oos"].passed is False and by["n_oos"].observed == 100
    assert SC.decide_status(crit) == SC.STATUS_REJECTED
    assert ST.StressTransitionV1(A6).score([])[1][0].passed is False


def test_prediction_is_never_calibrated_without_a_calibrated_registry_row(toy, tmp_path):
    from sqlalchemy.orm import sessionmaker
    from backend.forecast.registry import ensure_tables
    ss, c, v = toy
    eng = _make_db(tmp_path / "p.db", ss, c, v)
    data = SC.ResearchData(eng)
    m = ST.StressTransitionV1(A6)
    D = ss[600]
    ts = IST.localize(dt.datetime.combine(D, dt.time(15, 0)))
    res = m.decision(data, D, ts, decision_reading={"spot": 1.0, "india_vix": 2.0})
    assert res.value is not None and 0 < res.value < 1 and res.calibrated is False
    assert res.features_through == ss[599] and "not authorised" in res.reason
    assert res.detail["decision_reading_not_a_model_input"] == {"spot": 1.0, "india_vix": 2.0}
    fi = res.to_forecast_input("stress")
    assert fi.value == res.value and not fi.calibrated and fi.unavailable_reason == res.reason
    rd = res.to_reading()
    assert rd.value == res.value and not rd.calibrated and rd.as_of == ts
    # registry: a REJECTED row never authorises; a CALIBRATED row authorises only with ≥ 250 label windows before D
    rep = m.oos_evaluate(data)
    ensure_tables(eng)
    with sessionmaker(bind=eng)() as db:
        ST.register(db, rep)
        db.commit()
        auth, rh = m.authorise(db, D)
        if rep.status == SC.STATUS_REJECTED:
            assert not auth.authorised and "REJECTED" in auth.reason
        else:
            n_before = CAL.authorisation_count(rep.target_end_dates, D)
            assert auth.authorised == (n_before >= SC.MIN_OOS_OBS)
        res2 = m.decision(data, D, ts, db=db)
        assert res2.calibrated == auth.authorised and res2.config_hash == rh
        early = m.decision(data, ss[470], IST.localize(dt.datetime.combine(ss[470], dt.time(15, 0))), db=db)
        assert early.calibrated is False                        # no OOS label window ended before an early D
    # an artefact fitted after the feature cut is refused (look-ahead guard)
    art = m.fit(data, ss[650])
    feats = m.builder.build(data, IST.localize(dt.datetime.combine(ss[500], dt.time(15, 0))), ss[500])
    bad = m.predict(art, feats, feats.as_of)
    assert bad.value is None and "look-ahead" in bad.reason
    incomplete = SC.FeatureVector(ts, D, ss[599], {}, {"vix_z60": "missing VIX close"})
    u = m.predict(art, incomplete, ts)
    assert u.value is None and "vix_z60" in u.reason


def test_identity_hash_ignores_research_db_provenance():
    m = ST.StressTransitionV1(A6)
    c1 = m.config({"path": "/a.db", "s7_meta": {"x": 1}})
    c2 = m.config({"path": "/b.db", "s7_meta": {"x": 2}})
    assert SC.config_hash(c1) != SC.config_hash(c2)
    for cfg in (c1, c2):
        cfg["research_db"] = {}
        assert SC.config_hash(cfg) == m.identity_hash
    assert m.model_cfg()["lambda_grid"] == list(SC.LAMBDA_GRID) and m.acceptance_cfg()["n_oos_min"] == 250
    assert m.walk_forward_cfg()["embargo_sessions"] == 3 and m.walk_forward_cfg()["test_sessions"] == 63
    assert isinstance(m, SC.ProbabilityModel)


def test_sample_feature_row_is_the_previous_session(toy, tmp_path):
    """A1 §1: the sample matrix row for decision D equals the features at
    index(D) − 1 — the exact information set of the deployed 15:00 decision —
    and the deployed builder at 15:00 on D reproduces it."""
    ss, c, v = toy
    eng = _make_db(tmp_path / "sfr.db", ss, c, v)
    data = SC.ResearchData(eng)
    m = ST.StressTransitionV1(A6)
    S, idx, t0, t1, y, X = m.samples(data)
    assert idx.min() >= 1 and np.all(t0 == idx) and np.all(t1 - t0 == 3)
    for j in (0, len(idx) // 2, len(idx) - 1):
        i = int(idx[j])
        np.testing.assert_array_equal(X[j], S.features[i - 1])
        vals, miss = ST.features_at(S, i - 1)
        assert not miss
        np.testing.assert_array_equal(X[j], [vals[f] for f in ST.STRESS_FEATURES])
        feats = m.builder.build(data, IST.localize(dt.datetime.combine(ss[i], dt.time(15, 0))), ss[i])
        assert feats.features_through == ss[i - 1]
        assert feats.vector(ST.STRESS_FEATURES) == pytest.approx(list(X[j]))
    ST.assert_sample_features_pit(S, idx, X)                                  # the honest matrix passes


def test_pit_feature_check_catches_shifted_sample_matrix(toy, tmp_path, monkeypatch):
    """A1 §7 canary: a sample matrix built from the close of D (the old defect)
    or from inside the label window is caught by the feature-level
    point-in-time check and the evaluation aborts — it cannot be registered."""
    ss, c, v = toy
    eng = _make_db(tmp_path / "pitc.db", ss, c, v)
    data = SC.ResearchData(eng)
    m = ST.StressTransitionV1(A6)
    S, idx, t0, t1, y, X = m.samples(data)
    for shift in (0, 1):                                  # feature row at D (old defect) and at D+1 (label window)
        fi = idx + shift
        ok = (fi < S.n) & ~np.isnan(S.features[np.minimum(fi, S.n - 1)]).any(axis=1)
        with pytest.raises(ValueError, match="point-in-time|look-ahead"):
            ST.assert_sample_features_pit(S, idx[ok], S.features[fi[ok]])
        shifted = (S, idx[ok], t0[ok], t1[ok], y[ok], S.features[fi[ok]])
        monkeypatch.setattr(ST.StressTransitionV1, "samples", lambda self, d, _s=shifted: _s)
        with pytest.raises(ValueError, match="point-in-time|look-ahead"):
            ST.StressTransitionV1(A6).oos_evaluate(data)
        monkeypatch.undo()


def test_oos_rows_record_their_feature_cut(toy, tmp_path):
    ss, c, v = toy
    eng = _make_db(tmp_path / "ftc.db", ss, c, v)
    data = SC.ResearchData(eng)
    rep = ST.StressTransitionV1(A6).oos_evaluate(data)
    pos = {d: i for i, d in enumerate(ss)}
    for r in rep.rows:
        ft = dt.date.fromisoformat(r.extra["features_through"])
        assert pos[ft] == pos[r.decision_date] - 1                            # features through D−1, always


def test_from_rules_reads_the_template_block():
    m = ST.StressTransitionV1.from_rules()
    assert (m.params.horizon_sessions, m.params.vix_rise_frac, m.params.sigma_multiple, m.params.sigma_lookback,
            m.params.combine) == (3, 0.25, 2.5, 20, "or")
    assert m.rule_version is not None and m.model_cfg()["rule_version"] == m.rule_version
