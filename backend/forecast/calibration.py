"""
forecast/calibration.py — scoring, calibration diagnostics and the leakage-free
splitter for the S7 probability / distributional forecasts (Design, S7).

Pure numpy/scipy; nothing here reads a database or a rules definition.  The
pre-registered acceptance criteria (docs/S7_PREREGISTRATION.md) are evaluated
with THESE functions, so a builder never re-implements a metric.

Probability forecasts (y ∈ {0,1}, p ∈ [0,1]):
  brier_score            mean (p − y)²
  log_loss               mean −[y ln p + (1−y) ln(1−p)], p clipped to [eps, 1−eps]
  brier_skill_score      1 − Brier(p) / Brier(reference); the reference is an
                         explicit per-sample climatology (the TRAINING base rate
                         of each sample's fold — never the test sample's own mean,
                         which would leak the test labels into the reference)
  reliability_curve      equal-count bins (sorted by p; ties kept together):
                         per bin n, mean p, observed frequency, bounds
  ece / mce              expected / maximum |obs − mean p| over the curve's bins
                         (ECE weighted by bin count)
  reliability_within     every bin with ≥ min_n observations has |obs − mean p| ≤ tol
  threshold_coverage     for a gate threshold τ: among forecasts with p ≤ τ (the
                         gate's PASS region), the observed event rate; the check
                         is obs ≤ τ + slack (one-sided: a pass region that is
                         riskier than it says is the failure mode that matters)

Distributional forecasts:
  pit_ks_test            Kolmogorov–Smirnov test of PIT values u_i = F_i(x_i)
                         against U(0,1) (scipy.stats.kstest); returns D and p
  interval_coverage      fraction of realisations inside [lo_i, hi_i] with an
                         exact two-sided binomial test against the nominal level

Splitter:
  PurgedWalkForward      expanding-window walk-forward over SESSION INDICES with
                         purging by label-window overlap and an embargo in
                         sessions (López de Prado, Advances in Financial Machine
                         Learning, ch. 7).  Each sample i has a decision index
                         t0[i] and a label-end index t1[i] ≥ t0[i] (the last
                         session its label reads).  For a test fold covering
                         sessions [a, b):
                           test  = { i : a ≤ t0[i] < b }
                           train = { i : t1[i] < a − embargo }
                         so every training label is fully resolved at least
                         `embargo` sessions before the first test decision, and
                         no training sample's label window overlaps, or touches
                         within the embargo of, the test window.  Training never
                         uses samples after the test window (walk-forward), so
                         the "post-test" embargo of a K-fold scheme is moot; the
                         pre-test embargo above is what guards against feature
                         autocorrelation across the boundary.
  authorisation_count    the number of OOS forecasts whose label ended strictly
                         before a decision date (the registry's authorisation
                         rule, forecast/registry.authorise_point_forecast).
"""
from __future__ import annotations

import bisect
import datetime as dt
import math
from dataclasses import dataclass, field
from typing import Iterator, Optional, Sequence

import numpy as np

EPS = 1e-6


def _arr(x, name: str, lo: Optional[float] = None, hi: Optional[float] = None) -> np.ndarray:
    a = np.asarray(x, dtype=float).ravel()
    if a.size == 0:
        raise ValueError(f"{name} is empty")
    if not np.all(np.isfinite(a)):
        raise ValueError(f"{name} contains non-finite values")
    if lo is not None and (a.min() < lo or a.max() > hi):
        raise ValueError(f"{name} must lie in [{lo}, {hi}]")
    return a


def _py(p, y) -> tuple[np.ndarray, np.ndarray]:
    p = _arr(p, "p", 0.0, 1.0)
    y = _arr(y, "y", 0.0, 1.0)
    if p.shape != y.shape:
        raise ValueError(f"p and y differ in length ({p.size} vs {y.size})")
    if not np.all((y == 0) | (y == 1)):
        raise ValueError("y must be 0/1")
    return p, y


# ── probability scores ────────────────────────────────────────────────────────

def brier_score(p, y) -> float:
    p, y = _py(p, y)
    return float(np.mean((p - y) ** 2))


def log_loss(p, y, eps: float = EPS) -> float:
    p, y = _py(p, y)
    q = np.clip(p, eps, 1.0 - eps)
    return float(-np.mean(y * np.log(q) + (1.0 - y) * np.log1p(-q)))


def brier_skill_score(p, y, reference) -> float:
    """1 − BS(p) / BS(reference).  `reference` is a scalar or per-sample array of
    climatological probabilities that were known when each forecast was made
    (e.g. the training-fold base rate); it is NOT computed from `y` here."""
    p, y = _py(p, y)
    ref = np.broadcast_to(np.asarray(reference, dtype=float), p.shape)
    if not np.all(np.isfinite(ref)) or ref.min() < 0 or ref.max() > 1:
        raise ValueError("reference must be finite probabilities")
    bs_ref = float(np.mean((ref - y) ** 2))
    if bs_ref <= 0:
        raise ValueError("reference Brier score is 0: skill is undefined")
    return 1.0 - brier_score(p, y) / bs_ref


def log_loss_skill(p, y, reference, eps: float = EPS) -> float:
    """1 − LL(p) / LL(reference) (positive = better than the climatology)."""
    p, y = _py(p, y)
    ref = np.broadcast_to(np.asarray(reference, dtype=float), p.shape)
    ll_ref = log_loss(ref, y, eps)
    if ll_ref <= 0:
        raise ValueError("reference log loss is 0: skill is undefined")
    return 1.0 - log_loss(p, y, eps) / ll_ref


# ── reliability ───────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class ReliabilityBin:
    lo: float            # smallest p in the bin
    hi: float            # largest p in the bin
    n: int
    mean_p: float
    obs_freq: float

    @property
    def gap(self) -> float:
        return self.obs_freq - self.mean_p

    def to_dict(self) -> dict:
        return {"lo": self.lo, "hi": self.hi, "n": self.n, "mean_p": self.mean_p, "obs_freq": self.obs_freq,
                "gap": self.gap}


def reliability_curve(p, y, n_bins: int = 10) -> list[ReliabilityBin]:
    """Equal-COUNT bins: forecasts sorted by p and cut into `n_bins` groups of
    (nearly) equal size.  Forecasts with identical p never straddle two bins
    (the cut moves to the next distinct value), so a bin is a set of whole
    probability values.  Fewer than n_bins distinct values → fewer bins."""
    p, y = _py(p, y)
    if n_bins < 1:
        raise ValueError("n_bins must be ≥ 1")
    order = np.argsort(p, kind="stable")
    ps, ys = p[order], y[order]
    n = ps.size
    edges = [0]
    for k in range(1, n_bins):
        cut = int(round(k * n / n_bins))
        if cut <= edges[-1] or cut >= n:
            continue
        # move the cut forward past ties so equal p values stay together
        while cut < n and ps[cut] == ps[cut - 1]:
            cut += 1
        if cut >= n or cut <= edges[-1]:
            continue
        edges.append(cut)
    edges.append(n)
    out = []
    for a, b in zip(edges, edges[1:]):
        if b <= a:
            continue
        out.append(ReliabilityBin(float(ps[a]), float(ps[b - 1]), int(b - a), float(ps[a:b].mean()),
                                  float(ys[a:b].mean())))
    return out


def ece(curve: Sequence[ReliabilityBin]) -> float:
    n = sum(b.n for b in curve)
    if n == 0:
        raise ValueError("empty reliability curve")
    return float(sum(b.n * abs(b.gap) for b in curve) / n)


def mce(curve: Sequence[ReliabilityBin]) -> float:
    if not curve:
        raise ValueError("empty reliability curve")
    return float(max(abs(b.gap) for b in curve))


def reliability_within(curve: Sequence[ReliabilityBin], tol: float, min_n: int) -> tuple[bool, float, int]:
    """(passed, worst |gap| among bins with n ≥ min_n, number of such bins).
    With no bin large enough the check is vacuous: (True, 0.0, 0) — callers
    that need evidence must also require n_oos."""
    big = [b for b in curve if b.n >= min_n]
    if not big:
        return True, 0.0, 0
    worst = max(abs(b.gap) for b in big)
    return bool(worst <= tol + 1e-12), float(worst), len(big)


@dataclass(frozen=True)
class ThresholdCoverage:
    threshold: float
    n: int                    # forecasts with p ≤ threshold (the gate's pass region)
    obs_freq: Optional[float]
    slack: float
    passed: Optional[bool]    # None when n < min_n (no evidence; not a failure by itself)

    def to_dict(self) -> dict:
        return {"threshold": self.threshold, "n": self.n, "obs_freq": self.obs_freq, "slack": self.slack,
                "passed": self.passed}


def threshold_coverage(p, y, threshold: float, *, slack: float = 0.05, min_n: int = 30) -> ThresholdCoverage:
    """Observed event rate among forecasts the gate would PASS (p ≤ τ).  The
    region is honest when obs ≤ τ + slack."""
    p, y = _py(p, y)
    m = p <= threshold + 1e-12
    n = int(m.sum())
    if n < min_n:
        return ThresholdCoverage(threshold, n, float(y[m].mean()) if n else None, slack, None)
    obs = float(y[m].mean())
    return ThresholdCoverage(threshold, n, obs, slack, bool(obs <= threshold + slack + 1e-12))


# ── distributional forecasts ──────────────────────────────────────────────────

@dataclass(frozen=True)
class KSResult:
    n: int
    statistic: float
    p_value: float

    def to_dict(self) -> dict:
        return {"n": self.n, "statistic": self.statistic, "p_value": self.p_value}


def pit_ks_test(u) -> KSResult:
    """KS test of PIT values against U(0,1).  u_i = F_i(x_i) must be computed
    from each forecast's OWN predictive CDF at its realised value."""
    from scipy import stats
    u = _arr(u, "u", 0.0, 1.0)
    res = stats.kstest(u, "uniform")
    return KSResult(int(u.size), float(res.statistic), float(res.pvalue))


def pit_histogram(u, n_bins: int = 10) -> list[dict]:
    u = _arr(u, "u", 0.0, 1.0)
    counts, edges = np.histogram(u, bins=n_bins, range=(0.0, 1.0))
    return [{"lo": float(edges[i]), "hi": float(edges[i + 1]), "n": int(counts[i]),
             "frac": float(counts[i] / u.size)} for i in range(n_bins)]


@dataclass(frozen=True)
class CoverageResult:
    nominal: float
    n: int
    covered: int
    coverage: float
    p_value: float            # two-sided exact binomial test of coverage == nominal

    def to_dict(self) -> dict:
        return {"nominal": self.nominal, "n": self.n, "covered": self.covered, "coverage": self.coverage,
                "p_value": self.p_value}


def interval_coverage(lo, hi, x, nominal: float) -> CoverageResult:
    from scipy import stats
    lo, hi, x = (_arr(v, k) for v, k in ((lo, "lo"), (hi, "hi"), (x, "x")))
    if not (lo.shape == hi.shape == x.shape):
        raise ValueError("lo, hi, x differ in length")
    if np.any(hi < lo):
        raise ValueError("hi < lo for some interval")
    if not (0.0 < nominal < 1.0):
        raise ValueError("nominal must be in (0, 1)")
    inside = (x >= lo) & (x <= hi)
    k, n = int(inside.sum()), int(x.size)
    pv = float(stats.binomtest(k, n, nominal).pvalue)
    return CoverageResult(nominal, n, k, k / n, pv)


# ── purged, embargoed walk-forward ────────────────────────────────────────────

@dataclass(frozen=True)
class Fold:
    k: int
    test_start: int           # session index a (inclusive)
    test_end: int             # session index b (exclusive)
    train_idx: np.ndarray     # sample indices
    test_idx: np.ndarray
    n_purged: int             # samples with t0 < a that were dropped (purge or embargo)

    def to_dict(self) -> dict:
        return {"k": self.k, "test_start": self.test_start, "test_end": self.test_end,
                "n_train": int(self.train_idx.size), "n_test": int(self.test_idx.size), "n_purged": self.n_purged}


@dataclass(frozen=True)
class PurgedWalkForward:
    """Expanding-window walk-forward over session indices 0..n_sessions−1.

    first_train_sessions  the first test fold starts at this session index
    test_sessions         sessions per test fold (the step)
    embargo_sessions      gap: training labels must end before a − embargo
    min_train             a fold with fewer training samples is skipped (reported)
    """
    first_train_sessions: int
    test_sessions: int
    embargo_sessions: int
    min_train: int = 1

    def __post_init__(self):
        if self.first_train_sessions < 1 or self.test_sessions < 1 or self.embargo_sessions < 0 or self.min_train < 1:
            raise ValueError("first_train_sessions, test_sessions, min_train ≥ 1 and embargo_sessions ≥ 0")

    def split(self, t0, t1, n_sessions: Optional[int] = None) -> Iterator[Fold]:
        t0 = np.asarray(t0, dtype=int).ravel()
        t1 = np.asarray(t1, dtype=int).ravel()
        if t0.shape != t1.shape:
            raise ValueError("t0 and t1 differ in length")
        if t0.size and np.any(t1 < t0):
            raise ValueError("t1 must be ≥ t0 for every sample")
        if t0.size and t0.min() < 0:
            raise ValueError("t0 must be ≥ 0")
        n = int(n_sessions) if n_sessions is not None else (int(t1.max()) + 1 if t1.size else 0)
        k = 0
        a = self.first_train_sessions
        while a < n:
            b = min(a + self.test_sessions, n)
            test = np.flatnonzero((t0 >= a) & (t0 < b))
            past = t0 < a
            train = np.flatnonzero(past & (t1 < a - self.embargo_sessions))
            purged = int(past.sum() - train.size)
            if test.size and train.size >= self.min_train:
                yield Fold(k, a, b, train, test, purged)
                k += 1
            a = b

    def describe(self) -> dict:
        return {"scheme": "expanding walk-forward, purged by label-window overlap, embargoed",
                "first_train_sessions": self.first_train_sessions, "test_sessions": self.test_sessions,
                "embargo_sessions": self.embargo_sessions, "min_train": self.min_train}


def assert_no_leakage(fold: Fold, t0, t1, embargo: int) -> None:
    """Raise if any training sample of `fold` could see the test window:
    every training label must end before test_start − embargo, and every test
    decision must lie inside [test_start, test_end)."""
    t0 = np.asarray(t0, dtype=int)
    t1 = np.asarray(t1, dtype=int)
    tr, te = fold.train_idx, fold.test_idx
    if tr.size and int(t1[tr].max()) >= fold.test_start - embargo:
        raise AssertionError(f"fold {fold.k}: a training label ends at {int(t1[tr].max())} ≥ "
                             f"{fold.test_start - embargo} (test start − embargo)")
    if te.size and (int(t0[te].min()) < fold.test_start or int(t0[te].max()) >= fold.test_end):
        raise AssertionError(f"fold {fold.k}: a test decision lies outside [{fold.test_start}, {fold.test_end})")
    if np.intersect1d(tr, te).size:
        raise AssertionError(f"fold {fold.k}: train and test overlap")


# ── authorisation count (registry pattern) ────────────────────────────────────

def authorisation_count(target_end_dates: Sequence[str], decision_date: dt.date) -> int:
    """OOS forecasts whose label window ended STRICTLY before `decision_date`
    (ISO date strings, any order) — forecast/registry.authorise_point_forecast."""
    ends = sorted(str(x) for x in target_end_dates)
    return bisect.bisect_left(ends, decision_date.isoformat())


# ── one-call summary for a probability model's OOS rows ───────────────────────

def probability_summary(p, y, reference, *, n_bins: int = 10, tol: float = 0.05, min_bin_n: int = 30,
                        thresholds: Sequence[float] = (), slack: float = 0.05) -> dict:
    """All the probability diagnostics the pre-registration cites, as one
    JSON-serialisable dict (the registry's metrics_json)."""
    p, y = _py(p, y)
    curve = reliability_curve(p, y, n_bins)
    ok, worst, nbig = reliability_within(curve, tol, min_bin_n)
    return {
        "n": int(p.size), "base_rate": float(y.mean()),
        "brier": brier_score(p, y), "log_loss": log_loss(p, y),
        "bss": brier_skill_score(p, y, reference), "log_loss_skill": log_loss_skill(p, y, reference),
        "ece": ece(curve), "mce": mce(curve),
        "reliability": [b.to_dict() for b in curve],
        "reliability_within": {"tol": tol, "min_n": min_bin_n, "passed": ok, "worst_gap": worst, "n_bins_checked": nbig},
        "threshold_coverage": [threshold_coverage(p, y, t, slack=slack, min_n=min_bin_n).to_dict() for t in thresholds],
    }


__all__ = ["brier_score", "log_loss", "brier_skill_score", "log_loss_skill", "ReliabilityBin", "reliability_curve",
           "ece", "mce", "reliability_within", "ThresholdCoverage", "threshold_coverage", "KSResult", "pit_ks_test",
           "pit_histogram", "CoverageResult", "interval_coverage", "Fold", "PurgedWalkForward", "assert_no_leakage",
           "authorisation_count", "probability_summary", "EPS"]
