"""
forecast/stress.py — STRESS_TRANSITION_3S_V1: P(A6 stress event within the next
3 sessions), the probability behind gate 11 and the stress leg of the
emergency exit (S7 Build, stress builder).

Everything here follows docs/S7_PREREGISTRATION.md §0 / §1 (FROZEN; sha256
pinned in s7_contracts.PREREG_SHA256).  Nothing in this module chooses a
feature, a hyper-parameter, a split or a criterion after seeing results:

  target      stress_labels.label_series on the template [stress_event] block
              (A6), tri-state; unknown labels are excluded; label window of
              decision D = [D+1, D+3] → t1 = index(D) + 3  (§1.1)
  features    the 12 fixed features of §1.2, every one from closes ≤ L =
              pit_cut(as_of) (= D−1 for the 15:00 decision).  The SAMPLE for
              decision D therefore takes the feature row at index(D) − 1
              (amendment A1 §1: training/OOS samples and the deployed
              prediction share the same cut and horizon).  A window with
              an undefined return or a missing VIX close makes the sample /
              decision UNAVAILABLE with the reason — never a default.
  model       L2 logistic regression, training-set standardisation, intercept
              unpenalised, J = mean NLL + λ/(2n)‖w‖², scipy L-BFGS-B with the
              analytic gradient (gtol 1e-8, maxiter 500)  (§1.3)
  λ           grid {0.01, 0.1, 1, 10, 100}, chosen by a NESTED purged
              walk-forward inside each training set (first_train_sessions =
              ⌊0.5·n_train_sessions⌋, test_sessions = ⌈0.5·n_train_sessions/3⌉,
              embargo 3), minimising the pooled inner-OOS log loss, ties → the
              larger λ.  The outer test fold is never touched.  (§1.3)
  OOS         s7_contracts.default_splitter(series, embargo=3): first test fold
              at the first session of 2023, 63-session steps, min_train 100;
              calibration.assert_no_leakage on every fold; the reference
              (climatology) of a test sample = its fold's training positive
              rate  (§1.4)
  acceptance  §1.5 via calibration.probability_summary; status by
              s7_contracts.decide_status (CALIBRATED iff nothing failed)
  deployed    at a decision on D the model is refitted on the samples with
              t1 < index(D) − 3 (the splitter's own rule), cached per session.

Session index: the series of s7_contracts.ResearchData.sessions() (bhavcopy
trade dates ∪ daily_ohlc dates) from the first NIFTY close onward (§1.4
"from 2021-02-15").  Labels are computed over the completed sessions only
(stress_labels.load_history's `through` = the last bhavcopy trade date, so a
possibly still-open daily_ohlc row never forms a label); features are built
over the whole series and cut by `pit_cut(as_of)`.

The definitions for `n_train_sessions` of the inner split (not spelled out
in §1.3): the number of sessions the training set may draw on, a − embargo,
where a is the first test session index (deployed: index(D)).

The decision-time spot / VIX reading on D is NOT a model input (§1.2, stated
there); `predict` records it in `detail` when the caller passes it, for the
log only.
"""
from __future__ import annotations

import bisect
import datetime as dt
import json
import math
import weakref
from dataclasses import dataclass
from typing import Any, Optional, Sequence

import numpy as np

from . import calibration as CAL
from . import s7_contracts as SC
from . import stress_labels as SL

MODEL_ID, VERSION = SC.MODEL_STRESS
H = SC.STRESS_HORIZON_SESSIONS                      # 3
EMBARGO = SC.STRESS_HORIZON_SESSIONS                # 3 (§4)
GATE_THRESHOLDS = (0.15, 0.20, 0.25)                # the three profiles' stress_prob_max (calibration points only)
STRESS_FEATURES = ("vix_log", "vix_z60", "vix_chg1", "vix_chg5", "rv5_rv22", "rv22_log", "absret_z1",
                   "max_absret_z5", "vrp22", "since_trigger", "ret5", "ret22")
SIGMA_LOOKBACK_DEFAULT = 20
VIX_Z_WINDOW = 60
TRIGGER_CAP = 60
ANN = 252.0
P_CLIP = 1e-9
OPTIMISER = {"method": "L-BFGS-B", "gtol": 1e-8, "maxiter": 500}
TARGET_TEXT = "P(A6 stress event within the next 3 sessions) — template.stress_event, stress_labels.label_series"


# ── point-in-time series ──────────────────────────────────────────────────────

@dataclass
class StressSeries:
    """Arrays over the session index (sessions[i]).  NaN = unavailable."""
    sessions: list[dt.date]
    index: dict[dt.date, int]
    close: np.ndarray
    vix: np.ndarray
    ret: np.ndarray                       # r_i = ln(C_i / C_{i−1}); NaN across a missing close
    sigma20: np.ndarray                   # σ20(i) = stdev(r_{i−20..i−1}), ddof 1
    trigger_idx: np.ndarray               # indices of A6 trigger sessions (each knowable at its own close)
    features: np.ndarray                  # (n, 12), NaN where unavailable
    missing: list[dict[str, str]]         # per index: feature → reason
    labels: dict[int, int]                # decision index → 0/1 (known labels only)
    label_end: dict[int, int]             # decision index → t1 (index of the window's last session)
    label_notes: dict
    params: SL.StressParams
    through: dt.date                      # last session whose close may form a label

    @property
    def n(self) -> int:
        return len(self.sessions)

    def index_of(self, d: dt.date) -> int:
        """Position of d in the series, or the position it would take (sessions < d)."""
        return self.index.get(d, bisect.bisect_left(self.sessions, d))

    def sample_arrays(self) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        """(idx, t0, t1, y) of the usable samples: known label AND complete
        features at the decision's feature row index(D) − 1 (A1 §1; the same
        cut the deployed 15:00 prediction uses)."""
        idx = np.array(sorted(i for i in self.labels if i >= 1 and not self.missing[i - 1]), dtype=int)
        t0 = idx.copy()
        t1 = np.array([self.label_end[i] for i in idx], dtype=int)
        y = np.array([self.labels[i] for i in idx], dtype=float)
        return idx, t0, t1, y

    def exclusions(self) -> dict:
        dec = [i for i, s in enumerate(self.sessions) if s <= self.through and s not in SL.MUHURAT_SESSIONS]
        unknown = [i for i in dec if i not in self.labels]
        incomplete = [i for i in self.labels if i == 0 or self.missing[i - 1]]
        reasons: dict[str, int] = {}
        for i in incomplete:
            if i == 0:
                reasons["no_session_before_decision"] = reasons.get("no_session_before_decision", 0) + 1
                continue
            for f, why in self.missing[i - 1].items():
                reasons[f] = reasons.get(f, 0) + 1
        return {"decision_sessions": len(dec), "unknown_label": len(unknown),
                "known_label_incomplete_features": len(incomplete), "incomplete_by_feature": reasons,
                "feature_row": "index(D) − 1 (A1 §1)",
                "usable_samples": len(self.labels) - len(incomplete),
                "positives_usable": int(sum(self.labels[i] for i in self.labels if i >= 1 and not self.missing[i - 1]))}


def _nan(n: int) -> np.ndarray:
    return np.full(n, np.nan)


def features_at(S: "StressSeries", i: int) -> tuple[dict[str, float], dict[str, str]]:
    """The 12 features at series index i (= L), from arrays with index ≤ i only.
    Returns (values, missing-reasons)."""
    v, miss = {}, {}
    C, V, r, sg = S.close, S.vix, S.ret, S.sigma20
    n = S.n
    if i < 0 or i >= n:
        return {}, {f: "index outside the series" for f in STRESS_FEATURES}

    def window_ok(arr, lo, hi, what) -> Optional[str]:
        if lo < 0:
            return f"needs {what} from index {lo} (before the series)"
        w = arr[lo:hi + 1]
        if np.isnan(w).any():
            return f"missing {what} in the window [{S.sessions[lo]}, {S.sessions[hi]}]"
        return None

    # VIX-based
    e = window_ok(V, i, i, "VIX close")
    if e:
        miss["vix_log"] = e
    else:
        v["vix_log"] = math.log(V[i])
    e = window_ok(V, i - VIX_Z_WINDOW + 1, i, "VIX close")
    if e:
        miss["vix_z60"] = e
    else:
        w = V[i - VIX_Z_WINDOW + 1:i + 1]
        sd = float(np.std(w, ddof=1))
        if sd > 0:
            v["vix_z60"] = (V[i] - float(w.mean())) / sd
        else:
            miss["vix_z60"] = "VIX constant over the 60-session window (stdev 0)"
    e = window_ok(V, i - 1, i, "VIX close")
    if e:
        miss["vix_chg1"] = e
    else:
        v["vix_chg1"] = math.log(V[i] / V[i - 1])
    e = window_ok(V, i - 5, i, "VIX close")
    if e:
        miss["vix_chg5"] = e
    else:
        v["vix_chg5"] = math.log(V[i] / V[i - 5])
    # realised vol
    e22 = window_ok(r, i - 21, i, "return")
    e5 = window_ok(r, i - 4, i, "return")
    rv22 = rv5 = None
    if not e22:
        rv22 = math.sqrt(float(np.mean(r[i - 21:i + 1] ** 2)))
    if not e5:
        rv5 = math.sqrt(float(np.mean(r[i - 4:i + 1] ** 2)))
    if e22 or e5:
        miss["rv5_rv22"] = e22 or e5
    elif rv5 > 0 and rv22 > 0:
        v["rv5_rv22"] = math.log(rv5 / rv22)
    else:
        miss["rv5_rv22"] = "realised vol is 0 over the window"
    if e22:
        miss["rv22_log"] = e22
        miss["vrp22"] = e22
    else:
        if rv22 > 0:
            v["rv22_log"] = math.log(math.sqrt(ANN) * rv22)
        else:
            miss["rv22_log"] = "realised vol is 0 over the window"
        if "vix_log" in v:
            v["vrp22"] = V[i] / 100.0 - math.sqrt(ANN) * rv22
        else:
            miss["vrp22"] = miss["vix_log"]
    # standardised moves
    if np.isnan(r[i]) or np.isnan(sg[i]):
        miss["absret_z1"] = f"return or σ20 undefined at {S.sessions[i]}"
    else:
        v["absret_z1"] = abs(r[i]) / sg[i]
    if i - 4 < 0 or np.isnan(r[i - 4:i + 1]).any() or np.isnan(sg[i - 4:i + 1]).any():
        miss["max_absret_z5"] = "return or σ20 undefined inside the last 5 sessions"
    else:
        v["max_absret_z5"] = float(np.max(np.abs(r[i - 4:i + 1]) / sg[i - 4:i + 1]))
    # sessions since the last A6 trigger (triggers known at their own close)
    k = bisect.bisect_right(S.trigger_idx, i)
    if k:
        gap = i - int(S.trigger_idx[k - 1])
        v["since_trigger"] = math.log(1 + min(TRIGGER_CAP, gap))
    else:
        v["since_trigger"] = math.log(1 + TRIGGER_CAP)
    # momentum
    e = window_ok(C, i - 5, i, "close")
    if e:
        miss["ret5"] = e
    else:
        v["ret5"] = math.log(C[i] / C[i - 5])
    e = window_ok(C, i - 22, i, "close")
    if e:
        miss["ret22"] = e
    else:
        v["ret22"] = math.log(C[i] / C[i - 22])
    for f in STRESS_FEATURES:
        if f in v and not math.isfinite(v[f]):
            miss[f] = "non-finite value"
            del v[f]
    return v, miss


def build_series(sessions: Sequence[dt.date], closes: dict, vix: dict, params: SL.StressParams, *,
                 through: Optional[dt.date] = None, label_sessions: Optional[Sequence[dt.date]] = None,
                 notes: Optional[dict] = None) -> StressSeries:
    """Pure function of the inputs.  `sessions`: the full session series (features /
    pit cut); labels are formed on `label_sessions` (default: sessions ≤ through)."""
    ss = sorted(set(sessions))
    first_close = min((d for d in ss if d in closes), default=None)
    if first_close is None:
        raise ValueError("no NIFTY close in the series")
    ss = [d for d in ss if d >= first_close]
    n = len(ss)
    idx = {d: i for i, d in enumerate(ss)}
    C, V = _nan(n), _nan(n)
    for i, d in enumerate(ss):
        c = closes.get(d)
        if c is not None and c > 0:
            C[i] = c
        x = vix.get(d)
        if x is not None and x > 0:
            V[i] = x
    r = _nan(n)
    r[1:] = np.log(C[1:] / C[:-1])
    L = params.sigma_lookback
    sg = _nan(n)
    for i in range(n):
        lo = i - L
        if lo >= 1:
            w = r[lo:i]
            if not np.isnan(w).any():
                sd = float(np.std(w, ddof=1))
                if sd > 0:
                    sg[i] = sd
    if through is None:
        through = max(label_sessions) if label_sessions else ss[-1]
    lab_ss = sorted(set(label_sessions)) if label_sessions is not None else [d for d in ss if d <= through]
    nifty_l = {d: closes[d] for d in lab_ss if d in closes and closes[d] > 0}
    vix_l = {d: vix[d] for d in lab_ss if d in vix and vix[d] > 0}
    rows = SL.label_series(lab_ss, nifty_l, vix_l, params, non_decision=SL.MUHURAT_SESSIONS.keys())
    labels, ends = {}, {}
    for row in rows:
        if row.label is None or row.session not in idx or row.window_end is None or row.window_end not in idx:
            continue
        labels[idx[row.session]] = 1 if row.label else 0
        ends[idx[row.session]] = idx[row.window_end]
    trig = SL.trigger_sessions(ss, {d: closes[d] for d in ss if d in closes}, {d: vix[d] for d in ss if d in vix},
                               params)
    trigger_idx = np.array(sorted(idx[t["session"]] for t in trig), dtype=int)
    S = StressSeries(ss, idx, C, V, r, sg, trigger_idx, np.full((n, len(STRESS_FEATURES)), np.nan), [], labels,
                     ends, dict(notes or {}), params, through)
    for i in range(n):
        vals, miss = features_at(S, i)
        S.missing.append(miss)
        if not miss:
            S.features[i] = [vals[f] for f in STRESS_FEATURES]
    return S


def assert_sample_features_pit(S: StressSeries, idx: np.ndarray, X: np.ndarray, *, rebuild_every: int = 50) -> None:
    """A1 §7 feature-level point-in-time check: every sample row of X must equal
    features_at(S, index(D) − 1), and a sampled subset must equal the features
    re-derived from a series REBUILT on data truncated at the feature cut
    (nothing at or after D can enter a feature).  Raises ValueError on any
    mismatch; an evaluation that fails here produces no registrable result."""
    idx = np.asarray(idx, int)
    for j, i in enumerate(idx):
        i = int(i)
        if i < 1:
            raise ValueError(f"sample {j}: decision index {i} has no prior session for its feature row")
        vals, miss = features_at(S, i - 1)
        if miss:
            raise ValueError(f"sample {j} ({S.sessions[i]}): feature row {S.sessions[i - 1]} incomplete: {miss}")
        vec = np.array([vals[f] for f in STRESS_FEATURES], dtype=float)
        if not np.array_equal(vec, np.asarray(X[j], dtype=float)):
            raise ValueError(f"sample {j} ({S.sessions[i]}): matrix row differs from the point-in-time features at "
                             f"{S.sessions[i - 1]} (A1 §7 check failed — possible feature look-ahead)")
        if rebuild_every and j % rebuild_every == 0:
            ss_t = S.sessions[:i]                              # sessions ≤ D−1: all a 15:00 decision may read
            closes_t = {d: float(S.close[k]) for k, d in enumerate(ss_t) if math.isfinite(S.close[k])}
            vix_t = {d: float(S.vix[k]) for k, d in enumerate(ss_t) if math.isfinite(S.vix[k])}
            alt = build_series(ss_t, closes_t, vix_t, S.params)
            v2, m2 = features_at(alt, len(alt.sessions) - 1)
            if m2 or not np.array_equal(np.array([v2[f] for f in STRESS_FEATURES]), vec):
                raise ValueError(f"sample {j} ({S.sessions[i]}): features change when the series is truncated at "
                                 f"{S.sessions[i - 1]} (A1 §7 truncation check failed — feature look-ahead)")


_SERIES_CACHE: "weakref.WeakKeyDictionary[Any, dict]" = weakref.WeakKeyDictionary()


def series_for(data: SC.ResearchData, params: SL.StressParams, through: Optional[dt.date] = None) -> StressSeries:
    """The StressSeries of a ResearchData (built once per data object and
    parameter set).  Labels use completed sessions only: `through` defaults to
    the last bhavcopy trade date (stress_labels.load_history)."""
    key = (params, through)
    per_data = _SERIES_CACHE.setdefault(data, {})
    if key not in per_data:
        lab_ss, nifty, vix, notes = SL.load_history(data.engine, data.symbol, through=through)
        per_data[key] = build_series(data.sessions(), data.closes(), data.vix_closes(), params,
                                     through=dt.date.fromisoformat(notes["through"]), label_sessions=lab_ss,
                                     notes=notes)
    return per_data[key]


# ── L2 logistic regression ────────────────────────────────────────────────────

def _standardise(X: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    mu = X.mean(axis=0)
    sd = X.std(axis=0, ddof=1) if X.shape[0] > 1 else np.ones(X.shape[1])
    sd = np.where(sd > 0, sd, 1.0)                 # a constant feature is left centred (absorbed by the intercept)
    return mu, sd


def _objective(theta: np.ndarray, Z: np.ndarray, y: np.ndarray, lam: float) -> tuple[float, np.ndarray]:
    n, d = Z.shape
    w, b = theta[:d], theta[d]
    z = Z @ w + b
    # mean NLL with stable log-sigmoid: −y·logσ(z) − (1−y)·logσ(−z); logσ(z) = −logaddexp(0, −z)
    nll = np.mean(y * np.logaddexp(0.0, -z) + (1.0 - y) * np.logaddexp(0.0, z))
    J = nll + lam / (2.0 * n) * float(w @ w)
    p = 1.0 / (1.0 + np.exp(-z))
    g = p - y
    grad = np.empty(d + 1)
    grad[:d] = Z.T @ g / n + lam * w / n
    grad[d] = g.mean()
    return float(J), grad


def fit_logistic(X: np.ndarray, y: np.ndarray, lam: float) -> dict:
    """§1.3 fit.  Returns {"w", "b", "mu", "sd", "lambda", "n", "n_pos", "converged", "nit", "objective"}."""
    from scipy.optimize import minimize
    X = np.asarray(X, float)
    y = np.asarray(y, float)
    if X.ndim != 2 or X.shape[0] != y.shape[0]:
        raise ValueError("X must be (n, d) with one label per row")
    if not np.all(np.isfinite(X)):
        raise ValueError("X contains non-finite values (features must be complete)")
    n_pos = int(y.sum())
    if n_pos == 0 or n_pos == len(y):
        raise ValueError(f"training set has a single class ({n_pos} positives of {len(y)}): no fit")
    mu, sd = _standardise(X)
    Z = (X - mu) / sd
    theta0 = np.zeros(X.shape[1] + 1)
    res = minimize(_objective, theta0, args=(Z, y, float(lam)), jac=True, method=OPTIMISER["method"],
                   options={"gtol": OPTIMISER["gtol"], "maxiter": OPTIMISER["maxiter"]})
    d = X.shape[1]
    return {"w": [float(x) for x in res.x[:d]], "b": float(res.x[d]), "mu": [float(x) for x in mu],
            "sd": [float(x) for x in sd], "lambda": float(lam), "n": int(len(y)), "n_pos": n_pos,
            "converged": bool(res.success), "nit": int(res.nit), "objective": float(res.fun)}


def predict_logistic(params: dict, X: np.ndarray) -> np.ndarray:
    X = np.atleast_2d(np.asarray(X, float))
    Z = (X - np.asarray(params["mu"])) / np.asarray(params["sd"])
    z = Z @ np.asarray(params["w"]) + params["b"]
    return np.clip(1.0 / (1.0 + np.exp(-z)), P_CLIP, 1.0 - P_CLIP)


def inner_splitter(n_train_sessions: int) -> CAL.PurgedWalkForward:
    """§1.3 nested rule."""
    first = int(math.floor(0.5 * n_train_sessions))
    test = int(math.ceil(0.5 * n_train_sessions / 3.0))
    return CAL.PurgedWalkForward(first_train_sessions=max(1, first), test_sessions=max(1, test),
                                 embargo_sessions=EMBARGO, min_train=1)


def select_lambda(X: np.ndarray, y: np.ndarray, t0: np.ndarray, t1: np.ndarray, n_train_sessions: int,
                  grid: Sequence[float] = SC.LAMBDA_GRID) -> tuple[float, list[dict]]:
    """Nested purged walk-forward INSIDE the training set (t0/t1 are session
    indices < n_train_sessions).  λ minimising the pooled inner-OOS log loss;
    ties → the larger λ.  Never sees anything at or after n_train_sessions."""
    t0 = np.asarray(t0, int)
    t1 = np.asarray(t1, int)
    if t1.size and int(t1.max()) >= n_train_sessions:
        raise ValueError("a training label ends at/after n_train_sessions: the inner split would leak")
    sp = inner_splitter(n_train_sessions)
    folds = list(sp.split(t0, t1, n_sessions=n_train_sessions))
    table = []
    best, best_ll = None, None
    for lam in grid:
        ps, ys, used, skipped = [], [], 0, 0
        for f in folds:
            CAL.assert_no_leakage(f, t0, t1, EMBARGO)
            ytr = y[f.train_idx]
            if ytr.sum() == 0 or ytr.sum() == ytr.size:
                skipped += 1
                continue
            prm = fit_logistic(X[f.train_idx], ytr, lam)
            ps.append(predict_logistic(prm, X[f.test_idx]))
            ys.append(y[f.test_idx])
            used += 1
        if not ps:
            table.append({"lambda": lam, "inner_folds": 0, "skipped_single_class": skipped, "n": 0, "log_loss": None})
            continue
        p, yy = np.concatenate(ps), np.concatenate(ys)
        ll = CAL.log_loss(p, yy)
        table.append({"lambda": lam, "inner_folds": used, "skipped_single_class": skipped, "n": int(p.size),
                      "log_loss": ll})
        if best_ll is None or ll < best_ll - 1e-12 or (abs(ll - best_ll) <= 1e-12 and lam > best):
            best, best_ll = lam, ll
    if best is None:
        raise ValueError("no inner fold could be scored: λ cannot be selected on this training set")
    return float(best), table


# ── the model ─────────────────────────────────────────────────────────────────

class StressFeatureBuilder:
    names = STRESS_FEATURES

    def __init__(self, params: SL.StressParams):
        self.params = params

    def build(self, data: SC.ResearchData, as_of: dt.datetime, session_date: dt.date, **inputs) -> SC.FeatureVector:
        S = series_for(data, self.params)
        L = SC.pit_cut(as_of, S.sessions)
        if L is None:
            return SC.FeatureVector(as_of, session_date, None, {}, {f: "no session closed before as_of" for f in self.names})
        vals, miss = features_at(S, S.index[L])
        src = {f: f"daily_ohlc/india_vix_daily closes ≤ {L}" for f in self.names}
        return SC.FeatureVector(as_of, session_date, L, vals, miss, src)


class StressTransitionV1:
    """ProbabilityModel (s7_contracts) for STRESS_TRANSITION_3S_V1."""
    model_id, version = MODEL_ID, VERSION

    def __init__(self, params: SL.StressParams, *, rule_version: Optional[int] = None, grid=SC.LAMBDA_GRID):
        self.params = params
        self.rule_version = rule_version
        self.grid = tuple(float(x) for x in grid)
        self.builder = StressFeatureBuilder(params)
        self._fits: dict[tuple, SC.Artefact] = {}

    @classmethod
    def from_rules(cls, rule_version: Optional[int] = None) -> "StressTransitionV1":
        """Parameters from the rule version's template [stress_event] block
        (default: s7_contracts.S7_RULE_VERSION = 4, the version the model is
        registered on; it was the paper version until version 5, 2026-11-18)."""
        from backend.rules import registry as RR
        if rule_version is None:
            from .s7_contracts import S7_RULE_VERSION
            rule_version = S7_RULE_VERSION
        rv = RR.primary_rules(rule_version)[0]
        return cls(SL.StressParams.from_definition(rv.template.stress_event), rule_version=rule_version)

    # ── config / identity ────────────────────────────────────────────────────
    def model_cfg(self) -> dict:
        p = self.params
        return {"form": "L2 logistic regression, training-set standardisation, intercept unpenalised",
                "objective": "mean NLL + lambda/(2n)·||w||²", "optimiser": OPTIMISER,
                "lambda_grid": list(self.grid),
                "lambda_selection": {"scheme": "nested purged walk-forward inside the training set",
                                     "first_train_sessions": "floor(0.5·n_train_sessions)",
                                     "test_sessions": "ceil(0.5·n_train_sessions/3)", "embargo_sessions": EMBARGO,
                                     "n_train_sessions": "a − embargo (sessions before the test/decision gap)",
                                     "criterion": "pooled inner-OOS log loss, ties → larger lambda"},
                "label": {"source": "stress_labels.label_series", "horizon_sessions": p.horizon_sessions,
                          "vix_rise_frac": p.vix_rise_frac, "sigma_multiple": p.sigma_multiple,
                          "sigma_lookback": p.sigma_lookback, "combine": p.combine, "vix_base": p.vix_base,
                          "sigma_end": p.sigma_end, "unknown_labels": "excluded"},
                "features_through": "pit_cut(as_of): closes ≤ L (= D−1 for the 15:00 decision)",
                "sample_feature_row": "index(D) − 1 = pit_cut(decision_ts on D): training/OOS samples use the same "
                                      "cut and horizon as the deployed prediction (amendment A1 §1)",
                "deployed_fit": "refit at each decision on samples with t1 < index(D) − 3",
                "rule_version": self.rule_version}

    @staticmethod
    def walk_forward_cfg() -> dict:
        return {"scheme": "expanding walk-forward, purged by label-window overlap, embargoed",
                "first_test_session_on_or_after": SC.FIRST_TEST_SESSION_ON_OR_AFTER.isoformat(),
                "test_sessions": SC.WALK_FORWARD_TEST_SESSIONS, "embargo_sessions": EMBARGO,
                "min_train": SC.WALK_FORWARD_MIN_TRAIN, "label_window": "[D+1, D+3]",
                "reference": "positive rate of the fold's training set"}

    @staticmethod
    def acceptance_cfg() -> dict:
        return {"n_oos_min": SC.MIN_OOS_OBS, "bss_min_exclusive": 0.0, "log_loss_skill_min_exclusive": 0.0,
                "ece_max": 0.05, "ece_bins": 10, "reliability_tol": 0.05, "reliability_min_bin_n": 30,
                "pass_region_thresholds": list(GATE_THRESHOLDS), "pass_region_slack": 0.05, "pass_region_min_n": 30}

    def config(self, research_db_meta: Optional[dict] = None) -> dict:
        return SC.registry_config(SC.MODEL_STRESS, model_cfg=self.model_cfg(), features=STRESS_FEATURES,
                                  walk_forward=self.walk_forward_cfg(), acceptance=self.acceptance_cfg(),
                                  research_db_meta=research_db_meta)

    @property
    def identity_hash(self) -> str:
        """Hash of the config WITHOUT the research_db provenance block: the
        same model evaluated on another DB copy has the same identity."""
        return SC.config_hash(self.config())

    # ── samples ──────────────────────────────────────────────────────────────
    def samples(self, data: SC.ResearchData):
        """Sample matrix with the feature row at index(D) − 1 (A1 §1): the
        decision's point-in-time cut, identical to the deployed prediction's."""
        S = series_for(data, self.params)
        idx, t0, t1, y = S.sample_arrays()
        X = S.features[idx - 1]
        return S, idx, t0, t1, y, X

    # ── per-decision fit (§1.6 deployed) ─────────────────────────────────────
    def fit(self, data: SC.ResearchData, cut_session: dt.date) -> SC.Artefact:
        S = series_for(data, self.params)
        key = (cut_session, S.through, S.n)
        if key in self._fits:
            return self._fits[key]
        a = S.index_of(cut_session)
        idx, t0, t1, y, X = self.samples(data)[1:]
        keep = t1 < a - EMBARGO
        n_ts = a - EMBARGO
        if keep.sum() < SC.WALK_FORWARD_MIN_TRAIN:
            raise ValueError(f"only {int(keep.sum())} training samples with labels resolved before "
                             f"{cut_session} − {EMBARGO} sessions (need {SC.WALK_FORWARD_MIN_TRAIN})")
        art = self._fit_on(S, X[keep], y[keep], t0[keep], t1[keep], n_ts, cut_session)
        self._fits[key] = art
        return art

    def _fit_on(self, S: StressSeries, X, y, t0, t1, n_train_sessions: int, cut_session: dt.date) -> SC.Artefact:
        lam, table = select_lambda(X, y, t0, t1, n_train_sessions, self.grid)
        prm = fit_logistic(X, y, lam)
        prm["lambda_table"] = table
        prm["features"] = list(STRESS_FEATURES)
        trained_through = S.sessions[int(t1.max())] if len(t1) else None
        return SC.Artefact(MODEL_ID, VERSION, self.identity_hash, SC.PREREG_SHA256, trained_through, cut_session,
                           int(len(y)), prm, ("L2 logistic; lambda by nested purged walk-forward",))

    # ── prediction ───────────────────────────────────────────────────────────
    def predict(self, artefact: SC.Artefact, features: SC.FeatureVector, as_of: dt.datetime, *,
                authorisation: Optional[SC.Authorisation] = None, registry_hash: Optional[str] = None,
                decision_reading: Optional[dict] = None, **inputs) -> SC.PointInTimeProbability:
        h = registry_hash or artefact.config_hash
        if not features.complete:
            why = "; ".join(f"{k}: {v}" for k, v in features.missing.items()) or "non-finite feature"
            return SC.unavailable(SC.MODEL_STRESS, h, f"features unavailable: {why}", as_of, features.features_through)
        if features.features_through is not None and artefact.trained_through is not None \
                and artefact.trained_through > features.features_through:
            return SC.unavailable(SC.MODEL_STRESS, h, f"artefact trained through {artefact.trained_through} is after "
                                  f"the feature cut {features.features_through}: look-ahead refused", as_of,
                                  features.features_through)
        p = float(predict_logistic(artefact.params, [features.vector(STRESS_FEATURES)])[0])
        calibrated = bool(authorisation and authorisation.authorised)
        reason = "ok" if calibrated else (authorisation.reason if authorisation else
                                          "not authorised: no registry authorisation supplied")
        detail = {"features": dict(features.values), "features_through": features.features_through.isoformat()
                  if features.features_through else None, "lambda": artefact.params.get("lambda"),
                  "n_train": artefact.n_train, "n_pos_train": artefact.params.get("n_pos"),
                  "trained_through": artefact.trained_through.isoformat() if artefact.trained_through else None,
                  "cut_session": artefact.cut_session.isoformat(),
                  "coefficients_standardised": dict(zip(STRESS_FEATURES, artefact.params["w"])),
                  "intercept": artefact.params["b"],
                  "registry_id": authorisation.registry_id if authorisation else None,
                  "resolution": "daily: constant within a session (pre-registration §1.6)"}
        if decision_reading:
            detail["decision_reading_not_a_model_input"] = dict(decision_reading)
        return SC.PointInTimeProbability(MODEL_ID, VERSION, h, p, calibrated, as_of, features.features_through,
                                         reason, detail)

    # ── registry lookup / authorisation ──────────────────────────────────────
    def registry_row(self, db):
        """Latest registry row of this model whose config (minus the research_db
        provenance) equals this model's config."""
        from .registry import ForecastModelRow
        rows = (db.query(ForecastModelRow).filter(ForecastModelRow.model_id == MODEL_ID,
                                                  ForecastModelRow.version == VERSION)
                .order_by(ForecastModelRow.id.desc()).all())
        for row in rows:
            cfg = json.loads(row.config_json)
            cfg["research_db"] = {}
            if SC.config_hash(cfg) == self.identity_hash:
                return row
        return None

    def authorise(self, db, decision_date: dt.date) -> tuple[SC.Authorisation, Optional[str]]:
        row = self.registry_row(db) if db is not None else None
        return SC.authorise_calibrated(row, decision_date), (row.config_hash if row is not None else None)

    def decision(self, data: SC.ResearchData, session_date: dt.date, as_of: dt.datetime, *, db=None,
                 decision_reading: Optional[dict] = None) -> SC.PointInTimeProbability:
        """Convenience for providers: features at pit_cut(as_of), deployed fit at
        session_date, authorisation from the registry (db) if given."""
        feats = self.builder.build(data, as_of, session_date)
        auth, rh = self.authorise(db, session_date) if db is not None else (None, None)
        try:
            art = self.fit(data, session_date)
        except ValueError as exc:
            return SC.unavailable(SC.MODEL_STRESS, rh or self.identity_hash, f"fit unavailable: {exc}", as_of,
                                  feats.features_through)
        return self.predict(art, feats, as_of, authorisation=auth, registry_hash=rh, decision_reading=decision_reading)

    # ── OOS evaluation (§1.4 / §1.5) ──────────────────────────────────────────
    def oos_evaluate(self, data: SC.ResearchData, splitter: Optional[CAL.PurgedWalkForward] = None) -> SC.OOSReport:
        S, idx, t0, t1, y, X = self.samples(data)
        assert_sample_features_pit(S, idx, X)                  # A1 §7: abort on any feature look-ahead
        sp = splitter or SC.default_splitter(S.sessions, EMBARGO)
        folds, rows, notes = [], [], []
        for f in sp.split(t0, t1, n_sessions=S.n):
            CAL.assert_no_leakage(f, t0, t1, EMBARGO)
            ytr = y[f.train_idx]
            if ytr.sum() == 0 or ytr.sum() == ytr.size:
                notes.append(f"fold {f.k}: training set single-class, skipped")
                continue
            n_ts = f.test_start - EMBARGO
            try:
                art = self._fit_on(S, X[f.train_idx], ytr, t0[f.train_idx], t1[f.train_idx], n_ts,
                                   S.sessions[f.test_start])
            except ValueError as exc:
                notes.append(f"fold {f.k}: {exc}")
                continue
            p = predict_logistic(art.params, X[f.test_idx])
            ref = float(ytr.mean())
            yt = y[f.test_idx]
            for j, i in enumerate(f.test_idx):
                rows.append(SC.OOSRow(S.sessions[int(t0[i])], S.sessions[int(t1[i])], float(p[j]), float(yt[j]), ref,
                                      f.k, {"lambda": art.params["lambda"],
                                            "features_through": S.sessions[int(t0[i]) - 1].isoformat()}))
            folds.append({**f.to_dict(), "test_first": S.sessions[f.test_start].isoformat(),
                          "test_last": S.sessions[min(f.test_end, S.n) - 1].isoformat(),
                          "trained_through": art.trained_through.isoformat() if art.trained_through else None,
                          "train_pos_rate": ref, "n_train_pos": int(ytr.sum()), "lambda": art.params["lambda"],
                          "lambda_table": art.params["lambda_table"], "n_test_pos": int(yt.sum()),
                          "brier": CAL.brier_score(p, yt), "log_loss": CAL.log_loss(p, yt),
                          "converged": art.params["converged"]})
        cfg = self.config({"path": getattr(data.engine, "url", None) and str(data.engine.url),
                           "s7_meta": data.research_meta()})
        overall, criteria = self.score(rows)
        overall["samples"] = S.exclusions()
        overall["series"] = {"first_session": S.sessions[0].isoformat(), "last_session": S.sessions[-1].isoformat(),
                             "n_sessions": S.n, "labels_through": S.through.isoformat(),
                             "sessions_without_vix_close": S.label_notes.get("sessions_without_vix_close"),
                             "sessions_without_nifty_close": len(S.label_notes.get("sessions_without_nifty_close") or [])}
        overall["splitter"] = sp.describe()
        return SC.OOSReport(MODEL_ID, VERSION, cfg, folds, overall, criteria, rows, notes)

    def score(self, rows: Sequence[SC.OOSRow]) -> tuple[dict, list[SC.Criterion]]:
        """§1.5 criteria on the pooled OOS rows, metrics via calibration.py only."""
        acc = self.acceptance_cfg()
        n = len(rows)
        if n == 0:
            return {"n": 0}, [SC.Criterion("n_oos", f"≥ {acc['n_oos_min']}", 0, False, "no OOS forecasts")]
        p = np.array([r.forecast for r in rows])
        y = np.array([r.outcome for r in rows])
        ref = np.array([r.reference for r in rows])
        summ = CAL.probability_summary(p, y, ref, n_bins=acc["ece_bins"], tol=acc["reliability_tol"],
                                       min_bin_n=acc["reliability_min_bin_n"], thresholds=acc["pass_region_thresholds"],
                                       slack=acc["pass_region_slack"])
        summ["reference_brier"] = CAL.brier_score(ref, y)
        summ["reference_log_loss"] = CAL.log_loss(ref, y)
        crit = [
            SC.Criterion("n_oos", f"≥ {acc['n_oos_min']}", n, n >= acc["n_oos_min"]),
            SC.Criterion("bss", "> 0", summ["bss"], summ["bss"] > 0, "vs the fold training positive rate"),
            SC.Criterion("log_loss_skill", "> 0", summ["log_loss_skill"], summ["log_loss_skill"] > 0,
                         "vs the fold training positive rate"),
            SC.Criterion("ece", f"≤ {acc['ece_max']}", summ["ece"], summ["ece"] <= acc["ece_max"] + 1e-12,
                         f"{acc['ece_bins']} equal-count bins"),
            SC.Criterion("reliability_bins", f"|obs − mean p| ≤ {acc['reliability_tol']} in every bin with ≥ "
                         f"{acc['reliability_min_bin_n']} obs", summ["reliability_within"]["worst_gap"],
                         summ["reliability_within"]["passed"],
                         f"{summ['reliability_within']['n_bins_checked']} bins checked"),
        ]
        for tc in summ["threshold_coverage"]:
            tau = tc["threshold"]
            crit.append(SC.Criterion(f"pass_region@{tau:.2f}", f"obs ≤ {tau + acc['pass_region_slack']:.2f} among "
                                     f"p ≤ {tau:.2f} (≥ {acc['pass_region_min_n']})", tc["obs_freq"], tc["passed"],
                                     f"n = {tc['n']}" + ("" if tc["passed"] is not None else " (< 30: reported, not failed)")))
        return summ, crit


# ── registration ──────────────────────────────────────────────────────────────

def register(db, report: SC.OOSReport, notes: Optional[str] = None):
    """Append the registry row (status from the criteria; never edited)."""
    return SC.register_report(db, report, kind="probability", target=TARGET_TEXT,
                              notes=notes or "purged + embargoed walk-forward OOS by scripts/stress_oos_eval.py; "
                                             "every fold fitted only on labels resolved ≥ 3 sessions before its "
                                             "first test decision; lambda by nested inner walk-forward")


__all__ = ["MODEL_ID", "VERSION", "H", "EMBARGO", "GATE_THRESHOLDS", "STRESS_FEATURES", "TARGET_TEXT", "StressSeries",
           "features_at", "build_series", "series_for", "assert_sample_features_pit", "fit_logistic",
           "predict_logistic", "inner_splitter", "select_lambda", "StressFeatureBuilder", "StressTransitionV1",
           "register"]
