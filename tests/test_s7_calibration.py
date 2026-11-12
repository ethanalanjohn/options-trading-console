"""
tests/test_s7_calibration.py — forecast/calibration.py (S7 Design).

Every array here is SYNTHETIC (numpy RNG with fixed seeds); nothing reads
market history.  The splitter tests PROVE the no-leakage property on a
planted look-ahead label.
"""
from __future__ import annotations

import datetime as dt
import math

import numpy as np
import pytest

from backend.forecast import calibration as C


# ── scores ────────────────────────────────────────────────────────────────────

def test_brier_and_log_loss_on_known_values():
    p = [0.0, 1.0, 0.5, 0.25]
    y = [0, 1, 1, 0]
    assert C.brier_score(p, y) == pytest.approx((0 + 0 + 0.25 + 0.0625) / 4)
    ll = C.log_loss(p, y)
    expect = -(math.log(1 - C.EPS) + math.log(1 - C.EPS) + math.log(0.5) + math.log(0.75)) / 4
    assert ll == pytest.approx(expect, rel=1e-6)


def test_input_validation():
    with pytest.raises(ValueError):
        C.brier_score([1.2], [1])
    with pytest.raises(ValueError):
        C.brier_score([0.5], [2])
    with pytest.raises(ValueError):
        C.brier_score([0.5, 0.5], [1])
    with pytest.raises(ValueError):
        C.brier_score([float("nan")], [1])
    with pytest.raises(ValueError):
        C.brier_score([], [])


def test_skill_scores_against_explicit_reference():
    rng = np.random.default_rng(1)
    y = (rng.random(2000) < 0.3).astype(float)
    good = np.clip(np.where(y == 1, 0.6, 0.2) + rng.normal(0, 0.05, 2000), 0.01, 0.99)
    assert C.brier_skill_score(good, y, 0.3) > 0
    assert C.log_loss_skill(good, y, 0.3) > 0
    assert C.brier_skill_score(np.full(2000, 0.3), y, 0.3) == pytest.approx(0.0)
    worse = np.clip(np.where(y == 1, 0.1, 0.5), 0, 1)
    assert C.brier_skill_score(worse, y, 0.3) < 0
    # per-sample reference (fold base rates) is accepted
    ref = np.where(np.arange(2000) < 1000, 0.25, 0.35)
    assert isinstance(C.brier_skill_score(good, y, ref), float)
    with pytest.raises(ValueError):
        C.brier_skill_score(good, y, 1.5)


# ── reliability ───────────────────────────────────────────────────────────────

def test_reliability_equal_count_bins_and_calibrated_model():
    rng = np.random.default_rng(2)
    p = rng.random(5000)
    y = (rng.random(5000) < p).astype(float)          # perfectly calibrated by construction
    curve = C.reliability_curve(p, y, 10)
    assert len(curve) == 10
    sizes = [b.n for b in curve]
    assert max(sizes) - min(sizes) <= 1
    assert sum(sizes) == 5000
    for a, b in zip(curve, curve[1:]):
        assert a.hi <= b.lo
    assert C.ece(curve) < 0.03
    assert C.mce(curve) < 0.08
    ok, worst, nbig = C.reliability_within(curve, 0.05, 30)
    assert ok and nbig == 10 and worst < 0.05


def test_reliability_detects_overconfidence():
    rng = np.random.default_rng(3)
    p = rng.random(4000)
    y = (rng.random(4000) < 0.5).astype(float)         # events ignore p: forecasts are uninformative
    curve = C.reliability_curve(p, y, 10)
    assert C.ece(curve) > 0.15
    ok, worst, _ = C.reliability_within(curve, 0.05, 30)
    assert not ok and worst > 0.3


def test_reliability_keeps_ties_together():
    p = [0.1] * 30 + [0.9] * 30
    y = [0] * 30 + [1] * 30
    curve = C.reliability_curve(p, y, 4)
    assert [b.n for b in curve] == [30, 30]
    assert curve[0].mean_p == pytest.approx(0.1) and curve[1].obs_freq == 1.0
    assert C.reliability_within(curve, 0.05, 100) == (True, 0.0, 0)      # vacuous when no bin is big enough


def test_threshold_coverage_pass_region():
    rng = np.random.default_rng(4)
    p = rng.random(3000)
    y = (rng.random(3000) < p).astype(float)
    tc = C.threshold_coverage(p, y, 0.25, slack=0.05, min_n=30)
    assert tc.n > 500 and tc.passed is True and tc.obs_freq < 0.25
    # a pass region that is riskier than it says fails
    y_bad = (rng.random(3000) < 0.5).astype(float)
    assert C.threshold_coverage(p, y_bad, 0.25).passed is False
    assert C.threshold_coverage(p[:10], y[:10], 0.25, min_n=30).passed is None


# ── distributional ────────────────────────────────────────────────────────────

def test_pit_ks_uniform_passes_and_shifted_fails():
    rng = np.random.default_rng(5)
    u = rng.random(1000)
    r = C.pit_ks_test(u)
    assert r.n == 1000 and r.p_value > 0.05
    bad = np.clip(rng.beta(2, 5, 1000), 0, 1)
    assert C.pit_ks_test(bad).p_value < 1e-6
    h = C.pit_histogram(u, 10)
    assert sum(b["n"] for b in h) == 1000


def test_interval_coverage_binomial():
    rng = np.random.default_rng(6)
    x = rng.normal(0, 1, 2000)
    q = 1.6448536                                       # 90 % central interval of N(0,1)
    r = C.interval_coverage(np.full(2000, -q), np.full(2000, q), x, 0.90)
    assert 0.87 < r.coverage < 0.93 and r.p_value > 0.01
    r2 = C.interval_coverage(np.full(2000, -1.0), np.full(2000, 1.0), x, 0.90)     # too narrow
    assert r2.coverage < 0.75 and r2.p_value < 1e-6
    with pytest.raises(ValueError):
        C.interval_coverage([1.0], [0.0], [0.5], 0.9)


# ── splitter ──────────────────────────────────────────────────────────────────

def _samples(n_sessions: int, horizon: int):
    t0 = np.arange(n_sessions - horizon)
    t1 = t0 + horizon
    return t0, t1


def test_walk_forward_folds_are_expanding_purged_and_embargoed():
    n, H = 400, 3
    t0, t1 = _samples(n, H)
    sp = C.PurgedWalkForward(first_train_sessions=100, test_sessions=50, embargo_sessions=H)
    folds = list(sp.split(t0, t1, n))
    assert len(folds) == 6
    prev_train = -1
    for f in folds:
        C.assert_no_leakage(f, t0, t1, H)
        assert f.test_start == 100 + 50 * f.k
        # every training label ends before the test start minus the embargo
        assert t1[f.train_idx].max() < f.test_start - H
        # the purge dropped exactly the samples whose label window reaches the embargo zone
        assert f.n_purged == 2 * H
        assert f.train_idx.size > prev_train                 # expanding
        prev_train = f.train_idx.size
        assert set(f.test_idx) == set(np.flatnonzero((t0 >= f.test_start) & (t0 < f.test_end)))
    # test folds partition the sessions after the first train window
    seen = np.concatenate([f.test_idx for f in folds])
    assert np.array_equal(np.sort(seen), np.flatnonzero(t0 >= 100))


def test_no_leakage_canary_with_planted_look_ahead_label():
    """Label y_i = x[t1_i] (pure look-ahead).  With a correct purge no training
    sample's label reads a value at or after the test window, so a memorising
    model cannot find any test feature among the training labels."""
    rng = np.random.default_rng(7)
    n, H = 300, 5
    x = rng.random(n)
    t0, t1 = _samples(n, H)
    y = x[t1]
    sp = C.PurgedWalkForward(first_train_sessions=60, test_sessions=30, embargo_sessions=H)
    for f in sp.split(t0, t1, n):
        train_label_sources = set(t1[f.train_idx].tolist())
        test_feature_sessions = set(t0[f.test_idx].tolist())
        assert not (train_label_sources & test_feature_sessions)
        # and no training label value equals any test feature value (the memoriser finds nothing)
        assert not (set(y[f.train_idx].tolist()) & set(x[t0[f.test_idx]].tolist()))
        # whereas WITHOUT purging there would be overlap
        naive_train = np.flatnonzero(t0 < f.test_start)
        assert set(t1[naive_train].tolist()) & test_feature_sessions


def test_splitter_with_unpurged_version_is_detected_by_assert():
    n, H = 100, 4
    t0, t1 = _samples(n, H)
    leaky = C.Fold(0, 50, 80, np.flatnonzero(t0 < 50), np.flatnonzero((t0 >= 50) & (t0 < 80)), 0)
    with pytest.raises(AssertionError):
        C.assert_no_leakage(leaky, t0, t1, H)


def test_splitter_handles_variable_label_lengths_and_min_train():
    rng = np.random.default_rng(8)
    t0 = np.arange(200)
    t1 = t0 + rng.integers(1, 13, 200)                  # label ends 1..12 sessions later (touch-like)
    sp = C.PurgedWalkForward(first_train_sessions=50, test_sessions=25, embargo_sessions=12, min_train=10)
    folds = list(sp.split(t0, t1, 212))
    assert folds
    for f in folds:
        C.assert_no_leakage(f, t0, t1, 12)
        assert f.train_idx.size >= 10
    with pytest.raises(ValueError):
        C.PurgedWalkForward(0, 10, 1)
    with pytest.raises(ValueError):
        list(C.PurgedWalkForward(10, 10, 1).split([0, 1], [0, 0]))     # t1 < t0


def test_skipped_folds_when_training_is_too_small():
    t0, t1 = _samples(60, 3)
    sp = C.PurgedWalkForward(first_train_sessions=5, test_sessions=10, embargo_sessions=3, min_train=20)
    folds = list(sp.split(t0, t1, 60))
    assert all(f.train_idx.size >= 20 for f in folds)
    assert folds[0].test_start >= 25


# ── authorisation and summary ─────────────────────────────────────────────────

def test_authorisation_count_strictly_before():
    ends = ["2024-01-05", "2024-01-03", "2024-01-10"]
    assert C.authorisation_count(ends, dt.date(2024, 1, 10)) == 2
    assert C.authorisation_count(ends, dt.date(2024, 1, 11)) == 3
    assert C.authorisation_count([], dt.date(2024, 1, 11)) == 0


def test_probability_summary_is_json_serialisable_and_complete():
    import json
    rng = np.random.default_rng(9)
    p = rng.random(600)
    y = (rng.random(600) < p).astype(float)
    s = C.probability_summary(p, y, 0.5, thresholds=(0.15, 0.20, 0.25))
    json.dumps(s)
    for k in ("n", "base_rate", "brier", "log_loss", "bss", "log_loss_skill", "ece", "mce", "reliability",
              "reliability_within", "threshold_coverage"):
        assert k in s
    assert len(s["threshold_coverage"]) == 3 and s["n"] == 600
