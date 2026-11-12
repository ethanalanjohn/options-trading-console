"""
tests/test_s8_validation.py — S8 validation harness (quant/validation.py).

KNOWN-ANSWER tests (no number asserted here was produced by the code under
test; each comes from a published source or from construction):

  * Deflated Sharpe Ratio — Bailey, D. H. & López de Prado, M. (2014), "The
    Deflated Sharpe Ratio: Correcting for Selection Bias, Backtest
    Overfitting and Non-Normality", Journal of Portfolio Management 40(5)
    94–107.  "A NUMERICAL EXAMPLE": annualized SR = 2.5 over T = 1250 daily
    observations (250/year), N = 100 independent trials, variance of the
    trials' annualized SRs V = 0.5, skewness γ3 = −3, kurtosis γ4 = 10
    (non-excess).  The paper's stated results: "there is only a 90% chance
    that the true SR associated with this strategy is greater than zero"
    (DSR ≈ 0.90); with N = 46 trials "DSR would have been 0.9505"; with
    Normal returns (γ3 = 0, γ4 = 3) DSR = 0.95 "after N = 88 independent
    trials".  All three anchors are asserted below.
  * PBO on iid random strategies ≈ 0.5 (Bailey, Borwein, López de Prado &
    Zhu 2017: under pure noise the IS-best is OOS-median, so λ ≤ 0 half the
    time in expectation) — seeded, averaged over 30 draws, tolerance band.
  * Stationary-bootstrap CI coverage on a known distribution (N(5, 2²)):
    the 95 % interval must cover the true mean ≈ 95 % of the time.
  * Splitter: a planted leaking trade (interval overlapping a TEST TRADE's
    interval) must never reach a training set, no training interval may
    overlap any test trade's interval in any fold, and assert_no_leakage
    must catch a hand-corrupted fold.
  * Regime terciles are trailing-only: altering FUTURE VIX closes must not
    change a past trade's bucket (look-ahead canary).
  * Fewer than 30 completed trades → every verdict says insufficient.
  * validate_experiment end-to-end on a tiny synthetic DB fixture.
"""
from __future__ import annotations

import datetime as dt
import json
import math

import numpy as np
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.db.models import Base, IndiaVixDaily
from backend.forecast.calibration import Fold, assert_no_leakage
from backend.quant import validation as V
from backend.rules import registry
from backend.rules import reports as R


# ── helpers ───────────────────────────────────────────────────────────────────

def _dates(n: int, start: str = "2025-01-01") -> list[str]:
    """n synthetic consecutive 'session' dates (calendar days are fine: the
    splitter and terciles only use ordering)."""
    d0 = dt.date.fromisoformat(start)
    return [(d0 + dt.timedelta(days=i)).isoformat() for i in range(n)]


def _trades_from_idx(sessions, pairs, nets=None):
    nets = nets or [100.0] * len(pairs)
    return [{"entry_date": sessions[a], "exit_date": sessions[b], "net_pnl_inr": float(x)}
            for (a, b), x in zip(pairs, nets)]


# ── Stat contract ─────────────────────────────────────────────────────────────

class TestStatContract:

    def test_verdict_never_empty(self):
        with pytest.raises(ValueError):
            V.Stat(1.0, 0.0, 2.0, 10, "")

    def test_to_dict_carries_all_fields(self):
        d = V.Stat(1.0, 0.5, 1.5, 40, "ok").to_dict()
        assert set(d) == {"value", "ci_lo", "ci_hi", "n", "verdict", "method"}

    def test_evidence_verdict_matches_reports_wording(self):
        assert V.evidence_verdict(30) == "ok"
        assert V.evidence_verdict(29) == R._evidence(29)
        assert "insufficient evidence" in V.evidence_verdict(5)

    def test_to_jsonable_unwraps_stats_and_numpy(self):
        out = V.to_jsonable({"a": V.Stat(1.0, None, None, 1, "x"), "b": np.float64(2.0), "c": [np.int64(3)]})
        assert out == {"a": {"value": 1.0, "ci_lo": None, "ci_hi": None, "n": 1, "verdict": "x", "method": None},
                       "b": 2.0, "c": [3]}
        json.dumps(out)   # JSON-serialisable


# ── stationary block bootstrap ────────────────────────────────────────────────

class TestStationaryBootstrap:

    def test_deterministic_for_a_seed(self):
        x = list(np.random.default_rng(1).normal(0, 1, 40))
        a = V.stationary_bootstrap_mean(x, B=500, seed=7)
        b = V.stationary_bootstrap_mean(x, B=500, seed=7)
        c = V.stationary_bootstrap_mean(x, B=500, seed=8)
        assert (a.ci_lo, a.ci_hi) == (b.ci_lo, b.ci_hi)
        assert (a.ci_lo, a.ci_hi) != (c.ci_lo, c.ci_hi)

    def test_labelled_distinctly_from_the_circular_bootstrap(self):
        s = V.stationary_bootstrap_mean([1.0, 2.0, 3.0], B=100)
        assert "stationary" in s.method
        assert "distinct from the circular" in V.METHOD_STATIONARY
        # the reports one stays what it was
        assert R.circular_block_bootstrap_mean([1.0, 2.0, 3.0])["method"].startswith("circular")

    def test_constant_series_ci_collapses(self):
        s = V.stationary_bootstrap_mean([5.0] * 10, B=200)
        assert s.value == s.ci_lo == s.ci_hi == 5.0

    def test_coverage_on_known_distribution(self):
        """KNOWN ANSWER: iid N(5, 2²), n = 60 — the 95 % CI of the mean must
        cover 5.0 about 95 % of the time (seeded; wide tolerance band)."""
        rng = np.random.default_rng(3)
        reps, covered = 150, 0
        for i in range(reps):
            x = rng.normal(5.0, 2.0, 60)
            s = V.stationary_bootstrap_mean(x.tolist(), B=400, seed=1000 + i)
            covered += int(s.ci_lo <= 5.0 <= s.ci_hi)
        assert 0.85 <= covered / reps <= 0.995   # observed 0.907 at these seeds

    def test_small_n_has_no_bare_estimate(self):
        s0 = V.stationary_bootstrap_mean([])
        s1 = V.stationary_bootstrap_mean([42.0])
        assert s0.value is None and "not computed" in s0.verdict
        assert s1.value == 42.0 and s1.ci_lo is None and "CI not computed" in s1.verdict
        assert "insufficient evidence" in s1.verdict

    def test_sharpe_needs_two_trades_and_dispersion(self):
        assert "not computed" in V.stationary_bootstrap_sharpe([1.0]).verdict
        assert "zero dispersion" in V.stationary_bootstrap_sharpe([1.0, 1.0]).verdict
        s = V.stationary_bootstrap_sharpe(list(np.random.default_rng(2).normal(1, 2, 50)), B=300)
        assert s.value is not None and s.ci_lo is not None and s.ci_lo <= s.value <= s.ci_hi

    def test_n_ge_30_not_computed_is_never_ok(self):
        """A missing value or CI must never carry a verdict that reads 'ok',
        even at n ≥ 30 (no point estimate without its CI or a label)."""
        s = V.stationary_bootstrap_sharpe([5.0] * 40)
        assert s.value is None and not s.verdict.startswith("ok")
        assert "not computed: zero dispersion" in s.verdict and "40" in s.verdict
        # degenerate-CI branch: value present, CI absent — still not 'ok'
        s2 = V.stationary_bootstrap_sharpe([1.0] * 39 + [2.0], B=1, seed=2)
        assert s2.value is not None and s2.ci_lo is None
        assert not s2.verdict.startswith("ok") and "CI not computed" in s2.verdict

    def test_wilson_win_rate(self):
        s = V.wilson_win_rate([1.0] * 8 + [-1.0] * 2)
        assert s.value == pytest.approx(0.8)
        # Wilson 95 % for 8/10: known interval ≈ [0.490, 0.943]
        assert s.ci_lo == pytest.approx(0.4902, abs=2e-3)
        assert s.ci_hi == pytest.approx(0.9433, abs=2e-3)
        assert "insufficient evidence" in s.verdict


# ── Deflated Sharpe (known answers + delegation) ─────────────────────────────

class TestDeflatedSharpeKnownAnswer:
    """Bailey & López de Prado (2014), JPM 40(5), 'A NUMERICAL EXAMPLE':
    SR_ann = 2.5, T = 1250 (250 obs/year), N = 100 trials, V[SR_ann] = 0.5,
    γ3 = −3, γ4 = 10 → DSR ≈ 0.90.  Cross-checks from the same passage:
    N = 46 → 'DSR would have been 0.9505'; Normal returns, N = 88 → 0.95."""

    SR_ANN, T, V_ANN, SKEW, KURT = 2.5, 1250, 0.5, -3.0, 10.0
    PER_YEAR = 250

    def _dsr(self, n_trials, skew, kurt):
        sr = self.SR_ANN / math.sqrt(self.PER_YEAR)
        sr0 = V.expected_max_sharpe(n_trials, self.V_ANN) / math.sqrt(self.PER_YEAR)
        return V.deflated_sharpe_from_moments(sr, sr0, self.T, skew, kurt)

    def test_paper_headline_dsr_is_090(self):
        assert self._dsr(100, self.SKEW, self.KURT) == pytest.approx(0.90, abs=5e-3)

    def test_paper_n46_dsr_is_09505(self):
        assert self._dsr(46, self.SKEW, self.KURT) == pytest.approx(0.9505, abs=1e-3)

    def test_paper_normal_returns_n88_dsr_is_095(self):
        assert self._dsr(88, 0.0, 3.0) == pytest.approx(0.95, abs=5e-3)

    def test_expected_max_sharpe_guards(self):
        with pytest.raises(ValueError):
            V.expected_max_sharpe(1, 0.5)
        with pytest.raises(ValueError):
            V.expected_max_sharpe(10, 0.0)

    def test_delegates_to_reports_not_reimplemented(self):
        rng = np.random.default_rng(11)
        ts = {"a": list(rng.normal(50, 100, 12)), "b": list(rng.normal(-20, 80, 9)), "c": [5.0]}
        raw = R.deflated_sharpe(ts)
        stats = V.deflated_sharpe_stats(ts)
        assert stats["a"].value == pytest.approx(raw["a"]["dsr"])
        assert stats["b"].value == pytest.approx(raw["b"]["dsr"])
        assert stats["c"].value is None and "not computed" in stats["c"].verdict
        for k in ts:
            assert "insufficient evidence" in stats[k].verdict   # all under 30 trades


# ── PBO (CSCV) wrapper ────────────────────────────────────────────────────────

class TestPBO:

    def test_iid_random_strategies_pbo_near_half(self):
        """KNOWN ANSWER: for iid noise the IS-best variant has median OOS
        rank, so E[PBO] = 0.5.  Seeded mean over 30 draws of 16 months × 8
        variants (observed 0.502 at this seed)."""
        rng = np.random.default_rng(20261112)
        vals = [V.cscv_pbo(rng.standard_normal((16, 8)).tolist()).value for _ in range(30)]
        assert all(v is not None for v in vals)
        assert abs(float(np.mean(vals)) - 0.5) < 0.1

    def test_pbo_zero_when_is_best_is_always_best(self):
        m = [[j * 1.0 + (1000.0 if j == 3 else 0.0) for j in range(4)] for _ in range(16)]
        s = V.cscv_pbo(m)
        assert s.value == 0.0 and s.verdict.startswith("ok")

    def test_insufficient_below_16_months(self):
        s = V.cscv_pbo(np.random.default_rng(1).standard_normal((15, 4)).tolist())
        assert s.value is None
        assert "insufficient evidence" in s.verdict and "16" in s.verdict

    def test_insufficient_below_2_variants(self):
        s = V.cscv_pbo([[1.0]] * 20)
        assert s.value is None and "insufficient evidence" in s.verdict

    def test_matches_reports_pbo(self):
        m = np.random.default_rng(5).standard_normal((32, 5)).tolist()
        assert V.cscv_pbo(m).value == pytest.approx(R.pbo_cscv(m)["pbo"])

    def test_stat_n_counts_months_and_says_so(self):
        """pbo.n is the number of MONTHLY rows, not completed trades — both
        the verdict and the method must state it so no consumer compares it
        against min_trades."""
        m = np.random.default_rng(7).standard_normal((20, 3)).tolist()
        s = V.cscv_pbo(m)
        assert s.n == 20
        assert "n counts months, not trades" in s.verdict
        assert "not completed trades" in s.method


# ── trade-level purged walk-forward ──────────────────────────────────────────

class TestTradeSplitter:
    S = _dates(100)

    def _folds(self, pairs, **kw):
        kw.setdefault("first_train_sessions", 50)
        kw.setdefault("test_sessions", 10)
        kw.setdefault("embargo_sessions", 2)
        return V.trade_walk_forward(_trades_from_idx(self.S, pairs), self.S, **kw)

    def test_planted_leaking_trade_never_trains(self):
        """Trade 0 enters before the first test window and exits inside it,
        overlapping the test trade's [52, 55] interval at session 52: it must
        be PURGED — never training, and not a test decision either (its entry
        predates the window)."""
        pairs = [(45, 52),            # the leaker: overlaps test trade (52, 55)
                 (40, 48),            # exits in the embargo (48 ≥ 50 − 2): purged
                 (30, 47),            # resolved before start − embargo: trainable
                 (52, 55),            # the fold's test trade (entry inside [50, 60))
                 (62, 65)]
        folds = self._folds(pairs)
        f0 = folds[0]
        assert f0["test_start"] == self.S[50]
        assert f0["test"] == [3]                       # OOS = entry decisions in the window
        assert 0 not in f0["train"] and 0 not in f0["test"]
        assert 1 not in f0["train"]
        assert f0["n_purged_embargo"] == 2             # the leaker + the embargoed trade
        assert f0["train"] == [2]

    def test_spanning_trade_is_excluded_both_sides_and_counted(self):
        pairs = [(30, 47), (45, 65), (52, 55)]       # (45, 65) spans all of [50, 60)
        folds = self._folds(pairs)
        f0 = folds[0]
        assert 1 not in f0["train"] and 1 not in f0["test"]
        assert f0["n_spanning_excluded"] == 1
        assert f0["n_purged_embargo"] >= 1           # spanning trades are a subset of the purged
        # its entry (45) predates every test window: it is never an OOS decision
        assert all(1 not in f["test"] for f in folds)

    def test_folds_are_over_entry_dates(self):
        """A trade is OOS-tested where its ENTRY decision falls; an entry in
        the training era is never OOS even when the exit lands in a test
        window (and, unresolved at test start − embargo, it cannot train)."""
        pairs = [(30, 40), (48, 53), (52, 55)]
        folds = self._folds(pairs)
        f0 = folds[0]
        assert f0["test"] == [2]
        assert all(1 not in f["test"] for f in folds)
        assert 1 not in f0["train"] and f0["n_purged_embargo"] >= 1
        assert f0["train"] == [0]

    def test_no_overlap_property_every_fold(self):
        rng = np.random.default_rng(9)
        pairs = []
        for _ in range(40):
            a = int(rng.integers(0, 95))
            pairs.append((a, min(99, a + int(rng.integers(0, 8)))))
        folds = self._folds(pairs, embargo_sessions=3)
        assert folds
        sidx = {d: i for i, d in enumerate(self.S)}
        tr = _trades_from_idx(self.S, pairs)
        iv = [(sidx[t["entry_date"]], sidx[t["exit_date"]]) for t in tr]
        for f in folds:
            a = sidx[f["test_start"]]
            b = sidx[f["test_end"]] + 1
            for i in f["train"]:
                assert iv[i][1] < a - 3                      # resolved before the embargo
                for j in f["test"]:                          # textbook purge: no training interval
                    assert iv[i][1] < iv[j][0] - 3 or iv[i][0] > iv[j][1], (
                        f"train {iv[i]} overlaps test trade {iv[j]}")
            for j in f["test"]:
                assert a <= iv[j][0] < b                     # the OOS decision lies in the window
            assert not set(f["train"]) & set(f["test"])

    def test_session_index_edge_sentinels(self):
        """Grid edges map to sentinels, not clamped indices: an entry before
        the grid is −1 (never testable), an exit past the grid is
        len(sessions) (never trainable) — the conservative mapping holds at
        the boundaries too."""
        assert V._session_index(self.S, "2024-12-15", side="entry") == -1
        assert V._session_index(self.S, "2026-01-01", side="exit") == len(self.S)
        # mid-grid off-dates still snap conservatively (previous / next session)
        g = ["2025-01-01", "2025-01-03", "2025-01-06"]
        assert V._session_index(g, "2025-01-02", side="entry") == 0
        assert V._session_index(g, "2025-01-02", side="exit") == 1
        assert V._session_index(g, "2025-01-03", side="entry") == 1

    def test_entry_before_grid_never_tested_but_may_train(self):
        trades = [{"entry_date": "2024-12-15", "exit_date": self.S[10], "net_pnl_inr": 1.0},
                  {"entry_date": self.S[52], "exit_date": self.S[55], "net_pnl_inr": 2.0}]
        folds = V.trade_walk_forward(trades, self.S, first_train_sessions=50, test_sessions=10,
                                     embargo_sessions=2)
        assert folds and folds[0]["test"] == [1]
        assert all(0 not in f["test"] for f in folds)   # a pre-grid decision is never OOS
        assert 0 in folds[0]["train"]                   # but it resolved long before the window
        rep = V.walk_forward_report(trades, self.S, first_train_sessions=50, test_sessions=10,
                                    embargo_sessions=2, B=100)
        assert rep["scheme"]["n_entry_before_grid"] == 1

    def test_exit_after_grid_never_trains_but_is_tested_at_entry(self):
        trades = [{"entry_date": self.S[30], "exit_date": self.S[40], "net_pnl_inr": 1.0},
                  {"entry_date": self.S[52], "exit_date": "2026-01-05", "net_pnl_inr": 2.0},
                  {"entry_date": self.S[63], "exit_date": self.S[66], "net_pnl_inr": 3.0}]
        folds = V.trade_walk_forward(trades, self.S, first_train_sessions=50, test_sessions=10,
                                     embargo_sessions=2)
        assert 1 in folds[0]["test"]                    # tested where the decision was made
        assert all(1 not in f["train"] for f in folds)  # unresolved within the grid: never training
        rep = V.walk_forward_report(trades, self.S, first_train_sessions=50, test_sessions=10,
                                    embargo_sessions=2, B=100)
        assert rep["scheme"]["n_exit_after_grid"] == 1

    def test_assert_no_leakage_catches_a_corrupted_fold(self):
        t0 = t1 = np.array([10, 55, 70])
        bad = Fold(k=0, test_start=50, test_end=60, train_idx=np.array([0, 1]),  # 1 leaks
                   test_idx=np.array([2]), n_purged=0)
        with pytest.raises(AssertionError):
            assert_no_leakage(bad, t0, t1, 2)

    def test_exit_before_entry_refused(self):
        with pytest.raises(ValueError):
            V.trade_walk_forward([{"entry_date": self.S[5], "exit_date": self.S[3], "net_pnl_inr": 1.0}], self.S)

    def test_walk_forward_report_pooled_counts(self):
        pairs = [(30, 40), (52, 55), (63, 66), (75, 78)]
        rep = V.walk_forward_report(_trades_from_idx(self.S, pairs, [100.0, 200.0, -50.0, 80.0]), self.S,
                                    first_train_sessions=50, test_sessions=10, embargo_sessions=2, B=200)
        assert rep["pooled_oos"]["n"] == 3                    # (30, 40) enters in the training window
        assert rep["scheme"]["n_never_tested"] == 1
        po = rep["pooled_oos"]["mean_net_inr"]
        assert isinstance(po, V.Stat)
        assert po.value == pytest.approx((200.0 - 50.0 + 80.0) / 3)
        assert "insufficient evidence" in po.verdict


# ── regime terciles: trailing-only, prior close ──────────────────────────────

class TestRegimeTerciles:

    def test_prior_close_convention(self):
        """The entry day's own close is never used: only the close STRICTLY
        before the entry date."""
        d = _dates(70)
        closes = [15.0] * 69 + [99.0]                 # huge close ON the entry day
        bucket, v = V.trailing_vix_bucket(d[:70], closes, d[69], min_trailing=60)
        assert v == 15.0                              # prior close, not 99.0
        bucket2, v2 = V.trailing_vix_bucket(d[:70], closes, d[68], min_trailing=60)
        assert v2 == 15.0

    def test_tercile_boundaries(self):
        d = _dates(61)
        closes = [float(i + 1) for i in range(60)] + [0.0]    # trailing 1..60 before d[60]
        b_hi, v = V.trailing_vix_bucket(d, closes, d[60], min_trailing=60)
        assert v == 60.0 and b_hi == "VIX high tercile"
        # plant a low prior close
        closes2 = [float(i + 1) for i in range(59)] + [1.0, 0.0]
        b_lo, v2 = V.trailing_vix_bucket(d, closes2, d[60], min_trailing=60)
        assert v2 == 1.0 and b_lo == "VIX low tercile"

    def test_insufficient_trailing_history_and_unavailable(self):
        d = _dates(30)
        closes = [15.0] * 30
        b, v = V.trailing_vix_bucket(d, closes, d[29], min_trailing=60)
        assert b == "insufficient trailing VIX history" and v == 15.0
        b0, v0 = V.trailing_vix_bucket(d, closes, d[0], min_trailing=60)
        assert b0 == "VIX unavailable" and v0 is None
        bempty, _ = V.trailing_vix_bucket([], [], "2025-01-01")
        assert bempty == "VIX unavailable"

    def test_canary_altering_future_data_never_moves_past_buckets(self):
        """LOOK-AHEAD CANARY: the bucket of a trade entered at date t may
        depend only on closes dated < t.  Multiplying every LATER close by 10
        must leave it unchanged (full-sample terciles would fail this)."""
        d = _dates(120)
        rng = np.random.default_rng(4)
        closes = list(15.0 + 5.0 * rng.random(120))
        entry = d[80]
        before = V.trailing_vix_bucket(d, closes, entry)
        altered = closes[:80] + [c * 10.0 for c in closes[80:]]
        after = V.trailing_vix_bucket(d, altered, entry)
        assert before == after
        # while a LATER trade's bucket is allowed to (and here does) move
        b_later_1 = V.trailing_vix_bucket(d, closes, d[119])
        b_later_2 = V.trailing_vix_bucket(d, altered, d[119])
        assert b_later_1 != b_later_2


# ── synthetic experiment fixture ─────────────────────────────────────────────

def _mini_experiment(tmp_path, nets, *, entry_days=None, with_vix=True, name="s8.db",
                     n_sessions=None, extra_variant=None):
    """A tiny stored experiment: len(nets) completed BALANCED@v1 trades, one
    per (entry day, exit next day), on a daily session grid, plus (optionally)
    an india_vix_daily history that ends before the first entry.
    `extra_variant` = {"rule": rule_id, "nets": [...], "entry_days": [...]}
    adds a second registered variant with its own trades."""
    from backend.rules.evaluate import GATE_ORDER
    from backend.rules.models import (ExperimentRunRow, ExperimentSessionRow, RuleEvaluationRow,
                                      ShadowPositionRow)
    from backend.rules.store import register_all

    eng = create_engine(f"sqlite:///{tmp_path / name}")
    import backend.rules.models  # noqa: F401
    Base.metadata.create_all(eng)
    db = Session(eng)
    register_all(db)
    rv = registry.get_rule("IRON_CONDOR_V1_BALANCED", 1)
    rvs = [rv]
    if extra_variant:
        rvs.append(registry.get_rule(extra_variant["rule"], 1))
    eid = "S8MINI"
    n = len(nets)
    sessions = _dates(n_sessions or max(2 * n + 2, 8), "2026-01-05")
    db.add(ExperimentRunRow(experiment_id=eid, created_at="t", mode="backtest", tier="daily",
                            data_tier="TIER_B_DAILY", result_label="DERIVED-EOD",
                            date_from=sessions[0], date_to=sessions[-1],
                            rule_versions_json=json.dumps([{"rule_id": r.rule_id, "version": 1,
                                                            "content_hash": r.content_hash, "kind": r.kind}
                                                           for r in rvs]),
                            data_sources_json="{}", forecaster_versions_json="{}",
                            starting_equity_inr=100_000.0, equity_source="fixture", config_json="{}",
                            status="completed", summary_json="{}"))
    db.flush()
    for d in sessions:
        db.add(ExperimentSessionRow(experiment_id=eid, session_date=d, data_present=1, session_source="fixture"))
    gates_ok = {g: {"state": "passed"} for g in GATE_ORDER}

    def _add_trades(r, nets_, entry_days_):
        ev = RuleEvaluationRow(rule_id=r.rule_id, version=1, content_hash=r.content_hash, mode="backtest",
                               experiment_id=eid, session_date=sessions[0],
                               decision_ts_ist=sessions[0] + "T15:00:00+05:30", status="APPROVED",
                               first_failed_gate=None, reasons_json="[]", metrics_json=json.dumps(gates_ok),
                               created_at="t")
        db.add(ev)
        db.flush()
        for day, net in zip(entry_days_, nets_):
            a, b = sessions[day], sessions[day + 1]
            db.add(ShadowPositionRow(rule_id=r.rule_id, version=1, content_hash=r.content_hash, mode="backtest",
                                     experiment_id=eid, entry_evaluation_id=ev.id, symbol="NIFTY",
                                     expiry=sessions[-1], legs_json=json.dumps({"legs": [], "provenance": {}}),
                                     lots=1, lot_size=65, entry_ts_ist=a + "T15:30:00+05:30",
                                     entry_credit_gross_pts=50.0, entry_credit_net_inr=0.0, entry_costs_inr=100.0,
                                     max_contractual_loss_inr=10_000.0, status="closed",
                                     exit_ts_ist=b + "T15:30:00+05:30", exit_reason="time", exit_debit_pts=0.0,
                                     exit_costs_inr=90.0, net_pnl_inr=float(net), gross_pnl_inr=float(net) + 190.0,
                                     created_at="t"))

    _add_trades(rv, nets, entry_days or [2 * i for i in range(n)])
    if extra_variant:
        _add_trades(rvs[1], extra_variant["nets"], extra_variant["entry_days"])
    if with_vix:
        rng = np.random.default_rng(6)
        vdates = _dates(80, "2025-10-01")             # all strictly before 2026-01-05
        for d, c in zip(vdates, 12.0 + 6.0 * rng.random(80)):
            db.add(IndiaVixDaily(date=d, open=c, high=c, low=c, close=float(c), prev_close=float(c),
                                 source="fixture", ingested_at="t"))
    db.commit()
    db.close()
    return eng, eid


NETS = [1000.0, -500.0, 2000.0, -1500.0, 700.0]


@pytest.fixture(scope="module")
def rep(tmp_path_factory):
    eng, eid = _mini_experiment(tmp_path_factory.mktemp("s8a"), NETS)
    return V.to_jsonable(V.validate_experiment(eng, eid, B=300, first_train_sessions=2,
                                               test_sessions=2, embargo_sessions=0))


@pytest.fixture(scope="module")
def ctx(tmp_path_factory):
    eng, eid = _mini_experiment(tmp_path_factory.mktemp("s8b"), NETS)
    out = V.validate_experiment(eng, eid, B=300, first_train_sessions=2, test_sessions=2,
                                embargo_sessions=0)
    return eng, eid, out


class TestInsufficientEverywhere:
    """Under 30 completed trades EVERY verdict must say insufficient (or not
    computed); nothing anywhere may claim 'ok' evidence."""

    def test_overall_evidence_insufficient(self, rep):
        assert rep["overall_evidence"].startswith("insufficient evidence")
        assert "no variant has ≥ 30" in rep["overall_evidence"]

    def test_every_stat_verdict_is_insufficient(self, rep):
        def walk(o):
            if isinstance(o, dict):
                if "verdict" in o:
                    yield o["verdict"]
                for v in o.values():
                    yield from walk(v)
            elif isinstance(o, list):
                for v in o:
                    yield from walk(v)
        verdicts = list(walk(rep))
        assert verdicts
        for v in verdicts:
            assert ("insufficient evidence" in v) or ("not computed" in v), v
            assert not v.startswith("ok"), v

    def test_pbo_insufficient_with_one_variant(self, rep):
        assert rep["pbo"]["value"] is None
        assert "insufficient evidence" in rep["pbo"]["verdict"]

    def test_pbo_verdict_downgraded_when_any_matrix_variant_under_30(self, tmp_path):
        """FROZEN RULE: a cross-variant PBO whose CSCV selection matrix
        includes a variant with < 30 completed trades must not read 'ok',
        even when another variant clears the bar — the thin variant's
        mostly-empty column sits inside the very selection the PBO measures."""
        big_days = [10 + 15 * i for i in range(32)]        # 32 trades over ~17 months
        small_days = [12 + 90 * i for i in range(5)]       # 5 trades: under the bar
        eng, eid = _mini_experiment(tmp_path, [100.0 * ((-1) ** i) + 50.0 for i in range(32)],
                                    entry_days=big_days, n_sessions=540, name="mixed.db",
                                    extra_variant={"rule": "IRON_CONDOR_V1_RELAXED",
                                                   "nets": [500.0, -200.0, 300.0, 100.0, -50.0],
                                                   "entry_days": small_days})
        rep = V.validate_experiment(eng, eid, B=100, first_train_sessions=30, test_sessions=30,
                                    embargo_sessions=2)
        ns = {v["variant"]: v["completed_trades"] for v in rep["variants"]}
        assert max(ns.values()) >= 30 and min(ns.values()) < 30
        assert rep["pbo"].value is not None                # the CSCV partition exists (≥ 16 mo × 2)
        assert rep["pbo"].verdict.startswith("insufficient evidence")
        assert "selection matrix" in rep["pbo"].verdict and "computed (" in rep["pbo"].verdict
        assert rep["overall_evidence"].startswith("ok")    # one variant genuinely clears 30


class TestValidateExperimentEndToEnd:

    def test_every_numeric_leaf_is_a_stat(self, ctx):
        _, _, rep = ctx
        assert isinstance(rep["pbo"], V.Stat)
        v = rep["variants"][0]
        for key in ("expectancy_inr", "sharpe_per_trade", "win_rate", "deflated_sharpe"):
            assert isinstance(v[key], V.Stat), key
        for f in v["walk_forward"]["folds"]:
            assert isinstance(f["mean_net_inr"], V.Stat) and isinstance(f["win_rate"], V.Stat)
        for fam in ("vix_terciles", "stored_regime"):
            for b in v["regimes"][fam].values():
                assert isinstance(b["mean_net_inr"], V.Stat) and isinstance(b["win_rate"], V.Stat)

    def test_no_bare_point_estimate_in_json(self, ctx):
        """Every dict carrying a 'value' must carry ci_lo/ci_hi/n/verdict."""
        _, _, rep = ctx
        j = V.to_jsonable(rep)
        json.dumps(j)

        def walk(o):
            if isinstance(o, dict):
                if "value" in o:
                    assert {"value", "ci_lo", "ci_hi", "n", "verdict"} <= set(o), o
                for v in o.values():
                    walk(v)
            elif isinstance(o, list):
                for v in o:
                    walk(v)
        walk(j)

    def test_headline_numbers(self, ctx):
        _, _, rep = ctx
        v = rep["variants"][0]
        assert v["completed_trades"] == 5
        assert v["expectancy_inr"].value == pytest.approx(sum(NETS) / 5)
        assert v["expectancy_inr"].ci_lo <= v["expectancy_inr"].value <= v["expectancy_inr"].ci_hi
        assert v["win_rate"].value == pytest.approx(3 / 5)

    def test_walk_forward_ran_with_folds(self, ctx):
        _, _, rep = ctx
        wf = rep["variants"][0]["walk_forward"]
        assert wf["folds"], "expected at least one fold at these parameters"
        assert wf["pooled_oos"]["n"] + wf["scheme"]["n_never_tested"] == 5

    def test_vix_buckets_present_with_trailing_history(self, ctx):
        _, _, rep = ctx
        buckets = rep["variants"][0]["regimes"]["vix_terciles"]
        assert sum(b["n"] for b in buckets.values()) == 5
        assert set(buckets) <= {"VIX low tercile", "VIX mid tercile", "VIX high tercile",
                                "insufficient trailing VIX history", "VIX unavailable"}
        assert any(k.endswith("tercile") for k in buckets)       # 80 trailing closes ≥ 60
        assert "trailing" in rep["variants"][0]["regimes"]["convention"].lower()

    def test_no_vix_table_rows_degrades_honestly(self, tmp_path):
        eng, eid = _mini_experiment(tmp_path, NETS[:3], with_vix=False, name="novix.db")
        rep = V.validate_experiment(eng, eid, B=200)
        assert set(rep["variants"][0]["regimes"]["vix_terciles"]) == {"VIX unavailable"}

    def test_performance_gains_additive_validation_subdict(self, ctx):
        eng, eid, rep = ctx
        perf = R.performance(eng, eid, bootstrap_B=300)
        # existing keys untouched
        v0 = perf["variants"][0]
        for key in ("sharpe", "expectancy_ci95", "deflated_sharpe", "regimes", "evidence"):
            assert key in v0
        assert "pbo" in perf and "min_trades" in perf
        # the new sub-dict
        val = perf["validation"]
        assert val["overall_evidence"].startswith("insufficient evidence")
        assert val["variants"][0]["expectancy_inr"]["verdict"]
        json.dumps(perf["validation"])
        # selection still works and carries the advisory verdict
        sel = R.selection(eng, eid, perf)
        assert sel["promoted"] is False
        assert sel["validation_evidence"] == val["overall_evidence"]

    def test_read_only_no_rows_written(self, ctx):
        eng, eid, _ = ctx
        counts = {}
        from sqlalchemy import text as sqltext
        with eng.connect() as c:
            for t in ("rule_evaluation", "shadow_position", "experiment_run", "experiment_session"):
                counts[t] = c.execute(sqltext(f"SELECT COUNT(*) FROM {t}")).scalar()
        V.validate_experiment(eng, eid, B=100)
        with eng.connect() as c:
            for t, n in counts.items():
                assert c.execute(sqltext(f"SELECT COUNT(*) FROM {t}")).scalar() == n
