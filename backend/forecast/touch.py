"""
forecast/touch.py — SHORT_STRIKE_TOUCH_V1: P(spot touches either short strike
before the time exit) for gate 12 and the 15-minute emergency touch reading
(docs/S7_PREREGISTRATION.md §2, FROZEN; sha256 pinned in s7_contracts).

Target (§2.1)   y(D) = 1 iff daily low ≤ K_put or daily high ≥ K_call on some
                session in [D+1, E], E = the time-exit session; label built by
                forecast/s7_data.py from the structure sample (§2.2).  The
                daily-H/L label over-counts touches relative to the live
                15-minute sampler, so p is biased UPWARD vs the 15-min reading
                (conservative; stated on every result, never corrected).
Base (§2.4)     driftless Brownian motion in log-spot with variance rate σ_fc²
                (the AUTHORISED RV_HAR forecast over the holding horizon),
                barriers a = ln(K_p/S) < 0 < b = ln(K_c/S), s = σ_fc √τ, τ on
                the trading clock (§2.3).  Method of images, |k| ≤ 10:
                P_stay = Σ_k [Φ((b−2kΔ)/s) − Φ((a−2kΔ)/s) − Φ((b−2a−2kΔ)/s) + Φ((−a−2kΔ)/s)],
                p_base = 1 − P_stay, clipped to [1e-6, 1−1e-6].  No fitted
                parameter (tested against Monte Carlo in tests/test_s7_touch.py).
Recalibration   extended Platt: logit p = α + β·logit p_base + γ₁ z₁ + γ₂ z₂,
(§2.4)          z₁ = ln(V_L/100) − ln σ_fc, z₂ = ln(RV5(L)/RV22(L)), L = D−1
                for the 15:00 decision (s7_contracts.pit_cut).  α, β free; L2
                λ/(2n)·(γ₁²+γ₂²); λ ∈ {0.01, 0.1, 1, 10, 100} by a NESTED purged
                inner walk-forward on the training set (embargo 13; min pooled
                inner-OOS log loss, ties → larger λ).  z standardised with the
                training mean / stdev.  L-BFGS-B, analytic gradient, gtol 1e-8,
                maxiter 500.  Isotonic is not used.
Walk-forward    s7_contracts.default_splitter(sessions, embargo = 13): first
(§2.5)          test fold = first session of 2023, 63-session steps, purge by
                label-window overlap, min_train 100; climatology = the fold's
                training touch rate; calibration.assert_no_leakage on every fold.
Acceptance      §2.6, every metric via forecast/calibration.py; status by
                s7_contracts.decide_status; a failure ⇒ REJECTED with the numbers.
Deployment      refit at every decision on D from samples whose label window
                ended before index(D) − 13 (the splitter's training rule);
                `calibrated` on a result means AUTHORISED per §0 (registry
                CALIBRATED + ≥ 250 OOS label windows ended before D), which the
                caller establishes with s7_contracts.authorise_calibrated and
                passes in.  A missing input makes the result unavailable with
                the reason — no default value is ever substituted.
"""
from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass, field
from typing import Any, Optional, Sequence

import numpy as np
import pytz

from . import calibration as C
from .s7_contracts import (LAMBDA_GRID, MIN_OOS_OBS, MODEL_TOUCH, TOUCH_MAX_HORIZON_SESSIONS,
                           WALK_FORWARD_MIN_TRAIN, Artefact, Authorisation, Criterion, FeatureVector, OOSReport,
                           OOSRow, PointInTimeProbability, PurgedWalkForward, ResearchData, StructureSample,
                           config_hash, default_splitter, pit_cut, registry_config)

IST = pytz.timezone("Asia/Kolkata")
MODEL_ID, VERSION = MODEL_TOUCH
TARGET = "P(spot touches either short strike before the time exit) — daily H/L label over [D+1, E] (§2.1)"
FEATURES = ("logit_p_base", "z_vix_vs_fc", "z_rv5_rv22")
Z_NAMES = ("z_vix_vs_fc", "z_rv5_rv22")
K_IMAGES = 10
P_CLIP = 1e-6
EMBARGO = TOUCH_MAX_HORIZON_SESSIONS                 # 13 sessions
RV_SHORT, RV_LONG = 5, 22
PASS_THRESHOLDS = (0.30, 0.35, 0.40)                # gate touch_prob_max of the three profiles (checked, not used)
EMERGENCY_THRESHOLD, EMERGENCY_MIN_OBS = 0.50, 0.40  # §2.6 last row
ACCEPTANCE = {"n_oos_min": MIN_OOS_OBS, "bss_min": 0.0, "log_loss_skill_min": 0.0, "ece_max": 0.05,
              "reliability_tol": 0.05, "reliability_min_bin_n": 30, "n_bins": 10,
              "pass_region_thresholds": list(PASS_THRESHOLDS), "pass_region_slack": 0.05, "pass_region_min_n": 30,
              "emergency_threshold": EMERGENCY_THRESHOLD, "emergency_min_observed_rate": EMERGENCY_MIN_OBS,
              "emergency_min_n": 30}
BIAS_NOTE = ("daily-H/L touch label ≥ 15-min-sampled touch: p is biased upward relative to the live 15-minute "
             "reading (conservative for gate 12 and the emergency exit); stated, not corrected")
TAU_NOTE = ("τ on the trading clock: sessions after now through the time-exit session E plus the fraction of the "
            "current session remaining to 15:30, / 252 (15:00 on D → sessions D+1..E + 0.5 h / 6.25 h)")


# ── base model: double-barrier touch probability (method of images) ──────────

def base_touch_probability(spot, short_put, short_call, sigma, tau, k_max: int = K_IMAGES):
    """p_base for scalars or broadcastable arrays.  Inputs must satisfy
    K_put < S < K_call, σ > 0, τ > 0 (ValueError otherwise)."""
    from scipy.stats import norm
    S, Kp, Kc, sg, t = (np.asarray(x, dtype=float) for x in (spot, short_put, short_call, sigma, tau))
    S, Kp, Kc, sg, t = np.broadcast_arrays(S, Kp, Kc, sg, t)
    if S.size == 0:
        return np.asarray([], dtype=float)
    for name, arr in (("spot", S), ("short_put", Kp), ("short_call", Kc), ("sigma", sg), ("tau", t)):
        if not np.all(np.isfinite(arr)):
            raise ValueError(f"{name} is not finite")
    if np.any(Kp <= 0) or np.any(S <= 0) or np.any(Kp >= S) or np.any(Kc <= S):
        raise ValueError("strikes must satisfy 0 < short_put < spot < short_call")
    if np.any(sg <= 0) or np.any(t <= 0):
        raise ValueError("sigma and tau must be > 0")
    a = np.log(Kp / S)
    b = np.log(Kc / S)
    s = sg * np.sqrt(t)
    delta = b - a
    stay = np.zeros_like(a)
    for k in range(-k_max, k_max + 1):
        sh = 2.0 * k * delta
        stay += (norm.cdf((b - sh) / s) - norm.cdf((a - sh) / s)
                 - norm.cdf((b - 2.0 * a - sh) / s) + norm.cdf((-a - sh) / s))
    p = np.clip(1.0 - stay, P_CLIP, 1.0 - P_CLIP)
    return float(p) if p.ndim == 0 else p


def logit(p):
    p = np.clip(np.asarray(p, dtype=float), P_CLIP, 1.0 - P_CLIP)
    out = np.log(p) - np.log1p(-p)
    return float(out) if out.ndim == 0 else out


def expit(z):
    z = np.asarray(z, dtype=float)
    out = 1.0 / (1.0 + np.exp(-z))
    return float(out) if out.ndim == 0 else out


# ── trading-clock τ (§2.3) ────────────────────────────────────────────────────

def trading_tau(as_of: dt.datetime, time_exit_session: dt.date, sessions: Sequence[dt.date]) -> tuple[Optional[float], dict]:
    """(τ in years, detail).  Sessions strictly after as_of's date through E count
    1 each, plus the fraction of the current session still to run (09:15–15:30
    IST; 1.0 before the open, 0 after the close or on a non-session day).
    None when the session list does not reach E (the caller must supply the
    exchange sessions through the expiry)."""
    from backend.quant.pricing import _session_fraction_remaining
    if as_of.tzinfo is None:
        raise ValueError("as_of must be timezone-aware")
    t = as_of.astimezone(IST)
    d0 = t.date()
    ss = sorted(set(sessions))
    if not ss or ss[-1] < time_exit_session:
        return None, {"reason": f"session list ends at {ss[-1] if ss else None}, before the time-exit session "
                                f"{time_exit_session}: τ unknown"}
    if d0 > time_exit_session:
        return 0.0, {"n_after": 0, "fraction": 0.0, "reason": "as_of is after the time-exit session"}
    n_after = sum(1 for s in ss if d0 < s <= time_exit_session)
    frac = _session_fraction_remaining(t.time()) if d0 in ss else 0.0
    return (n_after + frac) / 252.0, {"n_after": n_after, "fraction": float(frac), "time_exit_session": time_exit_session,
                                      "note": TAU_NOTE}


# ── point-in-time features (§2.3 / §2.4) ──────────────────────────────────────

def _rv(rets: Sequence[Optional[float]], end_idx: int, n: int) -> Optional[float]:
    """sqrt(mean r² over the n returns ending at end_idx); None on any gap."""
    lo = end_idx - n + 1
    if lo < 1:
        return None
    w = rets[lo:end_idx + 1]
    if len(w) != n or any(x is None for x in w):
        return None
    return math.sqrt(sum(x * x for x in w) / n)


class TouchFeatureBuilder:
    """z₁ = ln(V_L/100) − ln σ_fc and z₂ = ln(RV5(L)/RV22(L)) at L = pit_cut(as_of)."""
    names = Z_NAMES

    def __init__(self):
        self._ctx: tuple[Any, tuple] = (None, ())

    def _series(self, data: ResearchData):
        from .stress_labels import returns
        if self._ctx[0] is not data:
            ss = data.sessions()
            self._ctx = (data, (ss, {s: i for i, s in enumerate(ss)}, returns(ss, data.closes()), data.vix_closes()))
        return self._ctx[1]

    def build(self, data: ResearchData, as_of: dt.datetime, session_date: dt.date, *, sigma_fc: Optional[float] = None,
              **_) -> FeatureVector:
        ss, pos, rets, vix = self._series(data)
        L = pit_cut(as_of, ss)
        values: dict[str, float] = {}
        missing: dict[str, str] = {}
        sources = {"vix": "india_vix_daily close at L", "rv": f"daily_ohlc c2c log returns, RV{RV_SHORT}/RV{RV_LONG} at L",
                   "sigma_fc": "authorised RV_HAR forecast over the holding horizon", "L": "pit_cut(as_of) = last close ≤ as_of"}
        if L is None:
            missing["L"] = f"no session closed at or before {as_of.isoformat()}"
            return FeatureVector(as_of, session_date, None, values, missing, sources)
        i = pos[L]
        v = vix.get(L)
        if v is None or not (v > 0):
            missing["z_vix_vs_fc"] = f"no India VIX close on {L}"
        else:
            values["vix_L"] = float(v)
        rv_s, rv_l = _rv(rets, i, RV_SHORT), _rv(rets, i, RV_LONG)
        if rv_s is None or rv_l is None or rv_s <= 0 or rv_l <= 0:
            missing["z_rv5_rv22"] = f"RV{RV_SHORT}/RV{RV_LONG} undefined at {L} (a return window contains a gap or too little history)"
        else:
            values["rv5"], values["rv22"] = rv_s, rv_l
            values["z_rv5_rv22"] = math.log(rv_s / rv_l)
        if sigma_fc is None or not (sigma_fc > 0) or not math.isfinite(sigma_fc):
            missing["z_vix_vs_fc"] = missing.get("z_vix_vs_fc", "") or f"σ_fc unavailable ({sigma_fc!r})"
        elif "vix_L" in values:
            values["sigma_fc"] = float(sigma_fc)
            values["z_vix_vs_fc"] = math.log(values["vix_L"] / 100.0) - math.log(sigma_fc)
        return FeatureVector(as_of, session_date, L, values, missing, sources)


# ── extended Platt fit ────────────────────────────────────────────────────────

def _design(logit_pb, Z, z_mean, z_std) -> np.ndarray:
    lp = np.asarray(logit_pb, dtype=float).reshape(-1)
    Zs = (np.asarray(Z, dtype=float).reshape(lp.size, -1) - z_mean) / z_std
    return np.column_stack([np.ones(lp.size), lp, Zs])


def _objective(w, X, y, lam, pen):
    z = X @ w
    nll = np.mean(y * np.logaddexp(0.0, -z) + (1.0 - y) * np.logaddexp(0.0, z))
    n = y.size
    obj = nll + lam / (2.0 * n) * float(np.sum((w * pen) ** 2))
    p = 1.0 / (1.0 + np.exp(-z))
    grad = X.T @ (p - y) / n + lam / n * (w * pen)
    return float(obj), grad


def fit_platt(logit_pb, Z, y, lam: float, *, gtol: float = 1e-8, maxiter: int = 500) -> dict:
    """α, β unpenalised; L2 on the γ (feature) coefficients.  Returns the
    parameter dict a prediction needs (z standardisation included)."""
    from scipy.optimize import minimize
    lp = np.asarray(logit_pb, dtype=float).reshape(-1)
    y = np.asarray(y, dtype=float).reshape(-1)
    Z = np.asarray(Z, dtype=float).reshape(lp.size, -1)
    if lp.size != y.size:
        raise ValueError("logit_pb and y differ in length")
    if not (np.all((y == 0) | (y == 1))):
        raise ValueError("y must be 0/1")
    if y.sum() < 2 or (y.size - y.sum()) < 2:
        raise ValueError(f"training set needs ≥ 2 of each class (has {int(y.sum())} touches of {y.size})")
    z_mean = Z.mean(axis=0)
    z_std = Z.std(axis=0, ddof=1) if Z.shape[0] > 1 else np.ones(Z.shape[1])
    notes = []
    if np.any(z_std <= 1e-12):
        notes.append("a feature is constant in training: its standardised value is 0 (coefficient inert)")
        z_std = np.where(z_std <= 1e-12, 1.0, z_std)
    X = _design(lp, Z, z_mean, z_std)
    pen = np.array([0.0, 0.0] + [1.0] * Z.shape[1])
    w0 = np.array([0.0, 1.0] + [0.0] * Z.shape[1])
    res = minimize(_objective, w0, args=(X, y, float(lam), pen), jac=True, method="L-BFGS-B",
                   options={"gtol": gtol, "maxiter": maxiter})
    w = res.x
    return {"alpha": float(w[0]), "beta": float(w[1]), "gamma": [float(g) for g in w[2:]],
            "lambda": float(lam), "z_mean": [float(m) for m in z_mean], "z_std": [float(s) for s in z_std],
            "z_names": list(Z_NAMES), "objective": float(res.fun), "converged": bool(res.success), "n_iter": int(res.nit),
            "n_train": int(y.size), "train_touch_rate": float(y.mean()), "notes": notes}


def platt_probability(params: dict, logit_pb, Z):
    """Recalibrated p from a parameter dict (vectorised)."""
    X = _design(logit_pb, Z, np.asarray(params["z_mean"], float), np.asarray(params["z_std"], float))
    w = np.array([params["alpha"], params["beta"], *params["gamma"]], dtype=float)
    p = np.clip(expit(X @ w), P_CLIP, 1.0 - P_CLIP)
    return float(p[0]) if np.ndim(logit_pb) == 0 else p


def touch_probability(params: dict, spot, short_put, short_call, sigma, tau, z_vix_vs_fc, z_rv5_rv22):
    """Base + recalibration in one call (for readings on simulated paths)."""
    pb = base_touch_probability(spot, short_put, short_call, sigma, tau)
    Z = np.column_stack([np.asarray(z_vix_vs_fc, float).reshape(-1), np.asarray(z_rv5_rv22, float).reshape(-1)])
    lp = logit(pb)
    out = platt_probability(params, np.asarray(lp).reshape(-1), np.broadcast_to(Z, (np.asarray(lp).reshape(-1).size, 2)))
    return float(out[0]) if np.ndim(pb) == 0 else out


def select_lambda(logit_pb, Z, y, t0, t1, *, grid: Sequence[float] = LAMBDA_GRID, embargo: int = EMBARGO) -> tuple[float, dict]:
    """§1.3 / §2.4 nested rule on the TRAINING samples only: inner
    PurgedWalkForward(⌊0.5·n_sess⌋, ⌈0.5·n_sess/3⌉, embargo); λ minimising the
    pooled inner-OOS log loss; ties → the larger λ."""
    t0 = np.asarray(t0, int)
    t1 = np.asarray(t1, int)
    base = int(t0.min())
    t0r, t1r = t0 - base, t1 - base
    n_sess = int(t1r.max()) + 1
    inner = PurgedWalkForward(first_train_sessions=max(1, n_sess // 2), test_sessions=max(1, math.ceil(0.5 * n_sess / 3)),
                              embargo_sessions=embargo, min_train=1)
    folds = list(inner.split(t0r, t1r, n_sess))
    for f in folds:
        C.assert_no_leakage(f, t0r, t1r, embargo)
    lp, Z, y = np.asarray(logit_pb, float), np.asarray(Z, float), np.asarray(y, float)
    table: dict[str, Optional[float]] = {}
    for lam in grid:
        preds, ys = [], []
        for f in folds:
            tr, te = f.train_idx, f.test_idx
            if y[tr].sum() < 2 or (tr.size - y[tr].sum()) < 2:
                continue
            prm = fit_platt(lp[tr], Z[tr], y[tr], lam)
            preds.append(platt_probability(prm, lp[te], Z[te]))
            ys.append(y[te])
        table[str(lam)] = C.log_loss(np.concatenate(preds), np.concatenate(ys)) if preds else None
    scored = [(v, lam) for lam in grid if (v := table[str(lam)]) is not None]
    detail = {"inner": inner.describe(), "n_inner_folds": len(folds), "inner_log_loss": table, "rule": "min pooled inner-OOS "
              "log loss; ties → larger λ",
              "n_train_sessions": "span of the training samples: t1.max − t0.min + 1 (A1 §3)"}
    if not scored:
        raise ValueError("no inner fold could be scored: λ cannot be selected on this training set "
                         "(A1 §3: never a default λ)")
    best = min(v for v, _ in scored)
    lam = max(l for v, l in scored if abs(v - best) <= 1e-12)
    return float(lam), detail


# ── dataset (structure sample → model inputs, point in time) ──────────────────

@dataclass
class TouchDataset:
    sessions: list[dt.date]
    dates: list[dt.date]
    ends: list[dt.date]
    t0: np.ndarray
    t1: np.ndarray
    y: np.ndarray
    p_base: np.ndarray
    z: np.ndarray                       # (n, 2): z_vix_vs_fc, z_rv5_rv22 (raw)
    sigma: np.ndarray
    tau: np.ndarray
    spot: np.ndarray
    short_put: np.ndarray
    short_call: np.ndarray
    holding: np.ndarray
    excluded: dict = field(default_factory=dict)
    notes: list = field(default_factory=list)

    @property
    def n(self) -> int:
        return int(self.y.size)

    @property
    def logit_pb(self) -> np.ndarray:
        return logit(self.p_base)

    def summary(self) -> dict:
        return {"n": self.n, "first": self.dates[0].isoformat() if self.n else None,
                "last": self.dates[-1].isoformat() if self.n else None, "touch_rate": float(self.y.mean()) if self.n else None,
                "excluded": dict(self.excluded), "mean_p_base": float(self.p_base.mean()) if self.n else None,
                "mean_sigma_fc": float(self.sigma.mean()) if self.n else None, "mean_tau_years": float(self.tau.mean()) if self.n else None}


# ── the model ─────────────────────────────────────────────────────────────────

class TouchModel:
    model_id, version = MODEL_ID, VERSION

    def __init__(self, rv=None, har=None, *, lambda_grid: Sequence[float] = LAMBDA_GRID, embargo: int = EMBARGO):
        from .s7_data import default_rule
        self.rv = rv or default_rule()
        self.har = har or self._har_from_toml()
        self.lambda_grid, self.embargo = tuple(float(x) for x in lambda_grid), int(embargo)
        self.features = TouchFeatureBuilder()
        self._ds: Optional[TouchDataset] = None
        self._ds_data = None
        self._cfg: Optional[dict] = None
        self._fits: dict[dt.date, Artefact] = {}

    @staticmethod
    def _har_from_toml():
        from .rv import forecasters_from_rules_toml
        return forecasters_from_rules_toml()["RV_HAR"]

    # config -------------------------------------------------------------------
    def config(self) -> dict:
        from .s7_data import rules_fingerprint, rules_ref
        return {"base": {"form": "driftless BM in log-spot, double barrier, method of images", "k_images": K_IMAGES,
                         "p_clip": P_CLIP, "sigma": "RV_HAR vol_ann over the holding horizon (bars < D)",
                         "tau": "trading clock (sessions after now through E + fraction of current session) / 252"},
                "recalibration": {"form": "logit p = alpha + beta*logit(p_base) + gamma1*z_vix_vs_fc + gamma2*z_rv5_rv22",
                                  "penalty": "lambda/(2n) * (gamma1^2 + gamma2^2); alpha, beta unpenalised",
                                  "standardise": "z with training mean/stdev (ddof 1)", "lambda_grid": list(self.lambda_grid),
                                  "lambda_rule": "nested purged inner walk-forward (first ⌊0.5 n_sess⌋, test ⌈0.5 n_sess/3⌉, "
                                                 f"embargo {self.embargo}); min pooled inner-OOS log loss; ties → larger λ",
                                  "n_train_sessions": "span of the training samples: t1.max − t0.min + 1 (A1 §3)",
                                  "no_inner_fold": "error — λ is never defaulted (A1 §3)",
                                  "optimiser": "L-BFGS-B, analytic gradient, gtol 1e-8, maxiter 500"},
                "features_through": "L = pit_cut(as_of): D−1 for the 15:00 decision; spot/strikes from the decision snapshot",
                "label": {"definition": "daily low ≤ K_put or daily high ≥ K_call on some session in [D+1, E]",
                          "bias": BIAS_NOTE},
                "structure_sample": {"rules_ref": rules_ref(self.rv), "rules_fingerprint": rules_fingerprint(self.rv.template),
                                     "decision_time": self.rv.template.entry.decision_time,
                                     "sample_instant_note": "daily tier: the decision is stamped at decision_time on D "
                                                            "while spot/closes/IVs are D's EOD values, so τ (and the EV "
                                                            "grid) includes D's post-decision slice, which the (D, E] "
                                                            "label excludes — stated approximation (A1 §2), not "
                                                            "corrected after results were seen"},
                "sigma_model": {"model_ref": f"{self.har.model_id}@v{self.har.version}#{self.har.hash[:12]}", "config": self.har.cfg},
                "embargo_sessions": self.embargo, "rv_windows": [RV_SHORT, RV_LONG]}

    def walk_forward_config(self, data: ResearchData) -> dict:
        sp = default_splitter(data.sessions(), self.embargo)
        ss = data.sessions()
        return {**sp.describe(), "first_test_session": ss[sp.first_train_sessions].isoformat(),
                "purge": f"label window [D+1, E] must end before a − {self.embargo}", "climatology": "fold training touch rate",
                "session_series": "fo_bhavcopy_row trade dates ∪ daily_ohlc dates"}

    def registry_config(self, data: ResearchData) -> dict:
        if self._cfg is None or self._ds_data is not data:
            self._cfg = registry_config(MODEL_TOUCH, model_cfg=self.config(), features=FEATURES,
                                        walk_forward=self.walk_forward_config(data), acceptance=ACCEPTANCE,
                                        research_db_meta={"path": str(getattr(data.engine, "url", "")), "s7_meta": data.research_meta()})
        return self._cfg

    def config_hash(self, data: ResearchData) -> str:
        return config_hash(self.registry_config(data))

    # dataset ------------------------------------------------------------------
    def sigma_forecast(self, data: ResearchData, decision_date: dt.date, holding_sessions: int):
        """RV_HAR forecast from bars strictly before D over h = sessions in [D, E]."""
        return self.har.forecast(data.daily_bars(), decision_date, holding_sessions)

    def prepare(self, data: ResearchData, samples: Optional[Sequence[StructureSample]] = None, *,
                cache_path=None, progress=None) -> TouchDataset:
        """Model inputs for every labelled structure sample with a σ_fc, complete
        features and τ > 0.  Memoised per `data`."""
        from .s7_data import decision_ts_on, samples_or_build
        if self._ds is not None and self._ds_data is data and samples is None:
            return self._ds
        if samples is None:
            samples, _info = samples_or_build(data, self.rv, cache_path=cache_path, progress=progress)
        ss = data.sessions()
        pos = {s: i for i, s in enumerate(ss)}
        excl: dict[str, int] = {}
        keep = []
        for smp in sorted(samples, key=lambda s: s.session_date):
            if smp.touched is None:
                excl["label_unknown"] = excl.get("label_unknown", 0) + 1
                continue
            if smp.session_date not in pos or smp.time_exit_session not in pos:
                excl["not_in_series"] = excl.get("not_in_series", 0) + 1
                continue
            fc = self.sigma_forecast(data, smp.session_date, smp.holding_sessions)
            if not fc.available:
                excl["sigma_unavailable"] = excl.get("sigma_unavailable", 0) + 1
                continue
            assert fc.trained_until is None or fc.trained_until < smp.session_date
            dts = decision_ts_on(self.rv.template, smp.session_date)
            fv = self.features.build(data, dts, smp.session_date, sigma_fc=fc.vol_ann)
            if not fv.complete:
                excl["features_incomplete"] = excl.get("features_incomplete", 0) + 1
                continue
            assert fv.features_through is not None and fv.features_through < smp.session_date
            tau, _ = trading_tau(dts, smp.time_exit_session, ss)
            if tau is None or tau <= 0:
                excl["tau_unavailable"] = excl.get("tau_unavailable", 0) + 1
                continue
            if not (smp.short_put < smp.spot < smp.short_call):
                excl["spot_outside_shorts"] = excl.get("spot_outside_shorts", 0) + 1
                continue
            keep.append((smp, fc.vol_ann, fv, tau))
        n = len(keep)
        spot = np.array([k[0].spot for k in keep], float)
        kp = np.array([k[0].short_put for k in keep], float)
        kc = np.array([k[0].short_call for k in keep], float)
        sg = np.array([k[1] for k in keep], float)
        tau = np.array([k[3] for k in keep], float)
        ds = TouchDataset(
            sessions=ss, dates=[k[0].session_date for k in keep], ends=[k[0].time_exit_session for k in keep],
            t0=np.array([pos[k[0].session_date] for k in keep], int), t1=np.array([pos[k[0].time_exit_session] for k in keep], int),
            y=np.array([float(k[0].touched) for k in keep], float),
            p_base=base_touch_probability(spot, kp, kc, sg, tau) if n else np.asarray([], float),
            z=np.array([k[2].vector(Z_NAMES) for k in keep], float).reshape(n, 2), sigma=sg, tau=tau, spot=spot,
            short_put=kp, short_call=kc, holding=np.array([k[0].holding_sessions for k in keep], int), excluded=excl,
            notes=[BIAS_NOTE, TAU_NOTE, f"σ_fc: {self.har.model_id}@v{self.har.version} from bars < D over h = sessions in [D, E]"])
        if samples is None or self._ds is None:
            self._ds, self._ds_data = ds, data
        return ds

    # fitting ------------------------------------------------------------------
    def fit_on(self, ds: TouchDataset, idx: np.ndarray, cut_session: dt.date, cfg_hash: str) -> Artefact:
        idx = np.asarray(idx, int)
        if idx.size < WALK_FORWARD_MIN_TRAIN:
            raise ValueError(f"{idx.size} training samples before {cut_session} (need {WALK_FORWARD_MIN_TRAIN})")
        lp, Z, y = ds.logit_pb[idx], ds.z[idx], ds.y[idx]
        lam, sel = select_lambda(lp, Z, y, ds.t0[idx], ds.t1[idx], grid=self.lambda_grid, embargo=self.embargo)
        prm = fit_platt(lp, Z, y, lam)
        prm["lambda_selection"] = sel
        prm["train_first_decision"] = ds.dates[int(idx[0])].isoformat()
        prm["train_last_label_end"] = ds.ends[int(idx[-1])].isoformat()
        from .s7_contracts import PREREG_SHA256
        return Artefact(MODEL_ID, VERSION, cfg_hash, PREREG_SHA256, max(ds.ends[int(i)] for i in idx), cut_session,
                        int(idx.size), prm, tuple(prm.get("notes", ())))

    def fit(self, data: ResearchData, cut_session: dt.date) -> Artefact:
        """Deployed fit for a decision on `cut_session`: samples whose label
        window ended before index(cut) − embargo (§0 training rule)."""
        if cut_session in self._fits:
            return self._fits[cut_session]
        ds = self.prepare(data)
        ss = ds.sessions
        if cut_session in ss:
            a = ss.index(cut_session)
        else:
            a = sum(1 for s in ss if s < cut_session)         # a future decision: index it would have
        idx = np.flatnonzero(ds.t1 < a - self.embargo)
        art = self.fit_on(ds, idx, cut_session, self.config_hash(data))
        self._fits[cut_session] = art
        return art

    # prediction ---------------------------------------------------------------
    def predict(self, artefact: Optional[Artefact], features: FeatureVector, as_of: dt.datetime, *, spot: float,
                short_put: float, short_call: float, sigma_fc: Optional[float], tau: Optional[float] = None,
                time_exit_session: Optional[dt.date] = None, sessions: Optional[Sequence[dt.date]] = None,
                authorisation: Optional[Authorisation] = None, **_) -> PointInTimeProbability:
        """The §2.7 result.  `calibrated` is True only with an Authorisation that
        passed (registry CALIBRATED + ≥ 250 OOS before D); the value is still
        computed without one (research use) but then `available` is False."""
        cfg_hash = artefact.config_hash if artefact is not None else "none"
        ft = features.features_through if features is not None else None

        def un(reason: str, **detail):
            return PointInTimeProbability(MODEL_ID, VERSION, cfg_hash, None, False, as_of, ft, reason, detail)

        if artefact is None:
            return un("no fitted recalibration artefact for this decision")
        if as_of.tzinfo is None:
            return un("as_of is timezone-naive")
        if features is None or not features.complete:
            why = "; ".join(f"{k}: {v}" for k, v in (features.missing.items() if features else {})) or "no features"
            return un(f"features unavailable: {why}")
        from backend.feed.calendar import SESSION_CLOSE
        if ft is not None and ft >= as_of.astimezone(IST).date() and as_of.astimezone(IST).time() < SESSION_CLOSE:
            return un(f"features read a close on {ft}, not before the instant {as_of.isoformat()} (look-ahead)")
        if sigma_fc is None or not (sigma_fc > 0) or not math.isfinite(sigma_fc):
            return un(f"σ_fc unavailable ({sigma_fc!r})")
        if not all(x is not None and math.isfinite(x) and x > 0 for x in (spot, short_put, short_call)):
            return un("no selected strikes / spot")
        if not (short_put < spot < short_call):
            return un(f"spot {spot:g} is not strictly between the short strikes {short_put:g}/{short_call:g}")
        detail: dict[str, Any] = {}
        if tau is None:
            if time_exit_session is None or sessions is None:
                return un("τ unavailable: no time-exit session / session list")
            tau, tdet = trading_tau(as_of, time_exit_session, sessions)
            detail["tau_detail"] = tdet
            if tau is None:
                return un(f"τ unavailable: {tdet.get('reason')}")
        if tau <= 0:
            return un("τ ≤ 0: the time exit has passed")
        pb = base_touch_probability(spot, short_put, short_call, sigma_fc, tau)
        Z = np.array([features.vector(Z_NAMES)], float)
        p = platt_probability(artefact.params, np.array([logit(pb)]), Z)
        p = float(p[0]) if np.ndim(p) else float(p)
        prm = artefact.params
        detail.update({"p_base": float(pb), "tau_years": float(tau), "sigma_fc": float(sigma_fc), "spot": float(spot),
                       "short_put": float(short_put), "short_call": float(short_call),
                       "z": dict(zip(Z_NAMES, features.vector(Z_NAMES))), "features_through": ft.isoformat() if ft else None,
                       "artefact": {"cut_session": artefact.cut_session.isoformat(), "n_train": artefact.n_train,
                                    "trained_through": artefact.trained_through.isoformat() if artefact.trained_through else None,
                                    "alpha": prm["alpha"], "beta": prm["beta"], "gamma": prm["gamma"], "lambda": prm["lambda"]},
                       "bias_note": BIAS_NOTE, "authorisation": (authorisation.reason if authorisation else "none supplied")})
        cal = bool(authorisation is not None and authorisation.authorised)
        reason = "ok" if cal else (authorisation.reason if authorisation else "not authorised: no registry authorisation supplied")
        return PointInTimeProbability(MODEL_ID, VERSION, cfg_hash, p, cal, as_of, ft, reason, detail)

    # feature-level point-in-time check (A1 §7) --------------------------------
    def pit_check(self, data: ResearchData, ds: TouchDataset) -> dict[int, dt.date]:
        """Recompute every sample's σ_fc, z features, τ and p_base through the
        model's own forecaster/builder at the decision instant and assert they
        equal the dataset (so a doctored input — e.g. a realised-vol σ — cannot
        pass silently).  Returns {sample index: features_through}.  Raises
        ValueError on any mismatch; the evaluation then produces no result."""
        from .s7_data import decision_ts_on
        out: dict[int, dt.date] = {}
        for i in range(ds.n):
            D = ds.dates[i]
            fc = self.sigma_forecast(data, D, int(ds.holding[i]))
            if not fc.available or not math.isclose(float(fc.vol_ann), float(ds.sigma[i]), rel_tol=1e-9, abs_tol=0.0):
                raise ValueError(f"sample {D}: σ_fc {ds.sigma[i]!r} differs from the model's own point-in-time "
                                 f"RV forecast ({getattr(fc, 'vol_ann', None)!r}) — A1 §7 check failed")
            if fc.trained_until is not None and fc.trained_until >= D:
                raise ValueError(f"sample {D}: σ_fc trained through {fc.trained_until}, not before D — look-ahead")
            dts = decision_ts_on(self.rv.template, D)
            fv = self.features.build(data, dts, D, sigma_fc=fc.vol_ann)
            if not fv.complete or fv.features_through is None or fv.features_through >= D:
                raise ValueError(f"sample {D}: point-in-time features incomplete or cut not before D "
                                 f"({fv.features_through}; missing {fv.missing}) — A1 §7 check failed")
            if not np.allclose(np.asarray(fv.vector(Z_NAMES), float), ds.z[i], rtol=0.0, atol=1e-12):
                raise ValueError(f"sample {D}: z features differ from the point-in-time builder's — A1 §7 check failed")
            tau, _ = trading_tau(dts, ds.ends[i], ds.sessions)
            if tau is None or not math.isclose(float(tau), float(ds.tau[i]), rel_tol=0.0, abs_tol=1e-12):
                raise ValueError(f"sample {D}: τ {ds.tau[i]!r} differs from trading_tau at the decision instant "
                                 f"({tau!r}) — A1 §7 check failed")
            pb = base_touch_probability(float(ds.spot[i]), float(ds.short_put[i]), float(ds.short_call[i]),
                                        float(ds.sigma[i]), float(tau))
            if not math.isclose(float(pb), float(ds.p_base[i]), rel_tol=0.0, abs_tol=1e-12):
                raise ValueError(f"sample {D}: p_base differs from the base model at the decision inputs — A1 §7")
            out[i] = fv.features_through
        return out

    # out-of-sample evaluation -------------------------------------------------
    def oos_evaluate(self, data: ResearchData, splitter: Optional[PurgedWalkForward] = None, *,
                     samples: Optional[Sequence[StructureSample]] = None) -> OOSReport:
        ds = self.prepare(data, samples)
        ft_map = self.pit_check(data, ds)                      # A1 §7: abort on any feature look-ahead
        cfg = self.registry_config(data)
        ch = config_hash(cfg)
        sp = splitter or default_splitter(ds.sessions, self.embargo)
        rows: list[OOSRow] = []
        folds: list[dict] = []
        skipped = 0
        for fold in sp.split(ds.t0, ds.t1, n_sessions=len(ds.sessions)):
            C.assert_no_leakage(fold, ds.t0, ds.t1, sp.embargo_sessions)
            tr, te = fold.train_idx, fold.test_idx
            try:
                art = self.fit_on(ds, tr, ds.sessions[fold.test_start], ch)
            except ValueError as exc:
                folds.append({**fold.to_dict(), "skipped": str(exc)})
                skipped += 1
                continue
            clim = float(ds.y[tr].mean())
            p = platt_probability(art.params, ds.logit_pb[te], ds.z[te])
            for j, i in enumerate(te):
                rows.append(OOSRow(ds.dates[i], ds.ends[i], float(p[j]), float(ds.y[i]), clim, fold.k,
                                   {"p_base": float(ds.p_base[i]), "sigma_fc": float(ds.sigma[i]), "tau_years": float(ds.tau[i]),
                                    "spot": float(ds.spot[i]), "short_put": float(ds.short_put[i]),
                                    "short_call": float(ds.short_call[i]), "z_vix_vs_fc": float(ds.z[i, 0]),
                                    "z_rv5_rv22": float(ds.z[i, 1]), "holding_sessions": int(ds.holding[i]),
                                    "features_through": ft_map[int(i)].isoformat()}))
            prm = art.params
            folds.append({**fold.to_dict(), "test_first": ds.dates[int(te[0])].isoformat(), "test_last": ds.dates[int(te[-1])].isoformat(),
                          "train_last_label_end": art.trained_through.isoformat(), "climatology": clim,
                          "test_touch_rate": float(ds.y[te].mean()), "lambda": prm["lambda"],
                          "inner_log_loss": prm["lambda_selection"]["inner_log_loss"], "alpha": prm["alpha"], "beta": prm["beta"],
                          "gamma": prm["gamma"], "z_mean": prm["z_mean"], "z_std": prm["z_std"], "converged": prm["converged"],
                          "brier": C.brier_score(p, ds.y[te]), "log_loss": C.log_loss(p, ds.y[te]),
                          "brier_base": C.brier_score(ds.p_base[te], ds.y[te])})
        criteria, overall = self._criteria(rows)
        overall["dataset"] = ds.summary()
        overall["folds_skipped"] = skipped
        notes = [*ds.notes, "metrics via forecast/calibration.py; status via s7_contracts.decide_status; every fold passed "
                 "calibration.assert_no_leakage", "base-model metrics are informational (not a criterion)"]
        return OOSReport(MODEL_ID, VERSION, cfg, folds, overall, criteria, rows, notes)

    @staticmethod
    def _criteria(rows: Sequence[OOSRow]) -> tuple[list[Criterion], dict]:
        A = ACCEPTANCE
        n = len(rows)
        crit = [Criterion("n_oos", f"≥ {A['n_oos_min']}", float(n), n >= A["n_oos_min"])]
        if n == 0:
            return crit, {"n": 0}
        p = np.array([r.forecast for r in rows])
        y = np.array([r.outcome for r in rows])
        ref = np.array([r.reference for r in rows])
        pb = np.array([r.extra["p_base"] for r in rows])
        summ = C.probability_summary(p, y, ref, n_bins=A["n_bins"], tol=A["reliability_tol"], min_bin_n=A["reliability_min_bin_n"],
                                     thresholds=A["pass_region_thresholds"], slack=A["pass_region_slack"])
        base = C.probability_summary(pb, y, ref, n_bins=A["n_bins"], tol=A["reliability_tol"], min_bin_n=A["reliability_min_bin_n"],
                                     thresholds=A["pass_region_thresholds"], slack=A["pass_region_slack"])
        # emergency region p ≥ 0.50: observed rate ≥ 0.40.  Mirror of the pass-region
        # check: among (1−p) ≤ 0.5 the observed non-touch rate must be ≤ 0.5 + 0.10.
        em = C.threshold_coverage(1.0 - p, 1.0 - y, 1.0 - A["emergency_threshold"],
                                  slack=A["emergency_threshold"] - A["emergency_min_observed_rate"], min_n=A["emergency_min_n"])
        em_obs = None if em.obs_freq is None else 1.0 - em.obs_freq
        summ["emergency_coverage"] = {"threshold": A["emergency_threshold"], "n": em.n, "obs_freq": em_obs,
                                      "min_obs": A["emergency_min_observed_rate"], "passed": em.passed}
        crit += [Criterion("bss_vs_fold_climatology", "> 0", summ["bss"], summ["bss"] > A["bss_min"]),
                 Criterion("log_loss_skill_vs_fold_climatology", "> 0", summ["log_loss_skill"], summ["log_loss_skill"] > A["log_loss_skill_min"]),
                 Criterion("ece_10_equal_count_bins", f"≤ {A['ece_max']}", summ["ece"], summ["ece"] <= A["ece_max"] + 1e-12),
                 Criterion("reliability_bins_ge_30", f"|obs − mean p| ≤ {A['reliability_tol']}", summ["reliability_within"]["worst_gap"],
                           summ["reliability_within"]["passed"], f"{summ['reliability_within']['n_bins_checked']} bins with ≥ 30 obs")]
        for tc in summ["threshold_coverage"]:
            crit.append(Criterion(f"pass_region_honesty@{tc['threshold']:.2f}", f"obs ≤ {tc['threshold'] + A['pass_region_slack']:.2f}",
                                  tc["obs_freq"], tc["passed"], f"n = {tc['n']} forecasts with p ≤ τ" + ("" if tc["passed"] is not None else " (< 30: reported, not failed)")))
        crit.append(Criterion(f"emergency_coverage@{A['emergency_threshold']:.2f}", f"obs ≥ {A['emergency_min_observed_rate']:.2f}", em_obs, em.passed,
                              f"n = {em.n} forecasts with p ≥ 0.50" + ("" if em.passed is not None else " (< 30: reported, not failed)")))
        return crit, {**summ, "base_model": base, "n_folds": len({r.fold for r in rows})}


def criteria_table(report: OOSReport) -> str:
    lines = [f"{'criterion':<40} {'required':<22} {'observed':>10}  result"]
    for c in report.criteria:
        obs = "—" if c.observed is None else f"{c.observed:.4f}"
        res = "PASS" if c.passed else ("FAIL" if c.passed is False else "no evidence")
        lines.append(f"{c.name:<40} {c.required:<22} {obs:>10}  {res}" + (f"  ({c.note})" if c.note else ""))
    lines.append(f"status: {report.status}")
    return "\n".join(lines)


__all__ = ["MODEL_ID", "VERSION", "TARGET", "FEATURES", "Z_NAMES", "K_IMAGES", "EMBARGO", "ACCEPTANCE", "BIAS_NOTE",
           "TAU_NOTE", "PASS_THRESHOLDS", "EMERGENCY_THRESHOLD", "EMERGENCY_MIN_OBS", "base_touch_probability", "logit",
           "expit", "trading_tau", "TouchFeatureBuilder", "fit_platt", "platt_probability", "touch_probability",
           "select_lambda", "TouchDataset", "TouchModel", "criteria_table"]
