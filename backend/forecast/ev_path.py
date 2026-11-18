"""
forecast/ev_path.py — NET_EV_PATH_V1: the gate-14 expected-value model (S7 §3).

Pre-registered in docs/S7_PREREGISTRATION.md §3 (frozen; sha256 pinned in
s7_contracts.PREREG_SHA256).  Nothing here is tuned: there is no fitted
parameter in this model.  It is a Monte Carlo of the selected condor from the
decision instant to the exit the frozen rules would take, priced with the one
pricing engine (quant/pricing, Black-76) and costed with the dated schedule
(rules/costs_dated).

  Grid        15-minute bars 09:15–15:30 IST (25 per session) from the decision
              instant (the remaining bars of D) through 15:00 on E (the time-exit
              session); one overnight step per session boundary, evaluated at the
              09:15 open (the paper job's first mark of a session).  τ per bar from
              pricing.time_to_expiry on the trading-weighted clock.
  Diffusion   per-session variance v = σ_fc²/252 (σ_fc = the AUTHORISED RV_HAR
              forecast, an input); overnight share ω = var(ln O/C_prev)/var(r) over
              the 250 series sessions ending at L(as_of), clipped [0.05, 0.60]; no drift.
  Stress      with probability p_s (the CALIBRATED stress probability, an INPUT
              value — this module never imports the stress builder) a path
              resamples one A6 trigger session s* ≤ L from the point-in-time pool
              (stress_labels.trigger_sessions): its signed return is added to the
              overnight step into one of the next 3 sessions, and from that step on
              every diffusion increment and every leg IV is scaled by m = 1 + ρ
              (ρ = the trigger's VIX rise, floored at 0).  Pool < 10 → unavailable.
  Marks       F = S·e^{(r−q)τ}; Black-76 at each leg's ENTRY IV (× m); liquidation
              against us at model ± max(5 %, 0.05 pt) (the R1 haircut convention).
  Exits       rules/exits.decide_exit semantics on every bar, vectorised here and
              PROVEN equal to decide_exit on sampled paths (tests/test_s7_ev.py):
              emergency (touch reading = the §2 model on the bar's spot and τ; the
              stress reading is held at p_s), stop A, stop B, time, profit target,
              with the template's simultaneous_priority.
  Costs       costs_dated.order_costs for the opening fills on D; the closing fills
              at the path's exit prices on its exit date in a vectorised linear form
              (tested equal to order_costs).
  Output      EV = mean net INR per lot, plus the P&L distribution, exit mix, the
              path touch frequency (bar-end crossing + Brownian-bridge intrabar
              crossing) and the terminal log-return distribution.

Validation (§3.4, `EVPathModel.oos_evaluate`): PIT of ln(C_E/S_D) under each
session's simulated terminal distribution (KS vs U(0,1), p ≥ 0.05), 90 %
interval coverage ∈ [0.85, 0.95], touch agreement (|mean f_D − mean y_D| ≤ 0.05,
BSS > 0 vs the §2 fold climatology), both dependencies CALIBRATED, n ≥ 250.
Every metric comes from forecast/calibration.py.  A failed criterion ⇒ REJECTED
with the numbers; nothing is re-tuned.

Interface contract with the touch builder (the only coupling): the emergency
reading on a path uses the §2.4 recalibration layer
    logit p = α + β·logit(p_base) + γ₁·z₁ + γ₂·z₂
whose (α, β, γ, scaler) live in the touch Artefact's `params`.  `touch_layer_from_params`
reads them in either layout
    {"alpha": a, "beta": b, "gamma": [g1, g2], "z_mean": [m1, m2], "z_std": [s1, s2]}
    {"coef": [a, b, g1, g2], "scaler": {"mean": [m1, m2], "std": [s1, s2]}}
The z scaler is REQUIRED (amendment A1 §6): a layer without z_mean/z_std (or
mean/std) is refused — never treated as already standardised — and the EV is
unavailable with that reason.  A layer that cannot be read likewise makes the
EV unavailable with the reason.
"""
from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional, Sequence

import numpy as np
import pytz
from scipy.special import ndtr as _Phi

from . import calibration as CAL
from .s7_contracts import (Artefact, Criterion, EVInputs, EVResult, MIN_OOS_OBS, MODEL_EV, N_PATHS, OOSReport,
                           OOSRow, PointInTimeProbability, ResearchData, STATUS_CALIBRATED, StructureSample,
                           TOUCH_MAX_HORIZON_SESSIONS, config_hash, pit_cut, registry_config, seed_for, unavailable)

IST = pytz.timezone("Asia/Kolkata")
from backend.feed.calendar import SESSION_CLOSE          # the one definition of the 15:30 close
SESSION_OPEN = dt.time(9, 15)
BARS_PER_SESSION = 25                      # 15-minute bars 09:15–15:30
BAR_MINUTES = 15
ROLES = ("short_put", "long_put", "short_call", "long_call")
SHORTS = ("short_put", "short_call")
HAIRCUT_FRAC, HAIRCUT_MIN_PTS = 0.05, 0.05      # §3.3: the R1 convention (DAILY_RESEARCH_V1), the only spread model
OMEGA_WINDOW, OMEGA_MIN_PAIRS, OMEGA_CLIP = 250, 125, (0.05, 0.60)
POOL_MIN = 10
IMAGES_K = 10
EPS = 1e-9
P_CLIP = (1e-6, 1.0 - 1e-6)
PIT_KS_P_MIN, COVERAGE_BAND, TOUCH_GAP_MAX = 0.05, (0.85, 0.95), 0.05


# ── small helpers ─────────────────────────────────────────────────────────────

def _logit(p):
    p = np.clip(np.asarray(p, dtype=float), *P_CLIP)
    return np.log(p) - np.log1p(-p)


def _sigmoid(x):
    return 1.0 / (1.0 + np.exp(-np.asarray(x, dtype=float)))


def haircut(px):
    """R1 per-leg haircut in index points, vectorised: max(5 % of the model price, 0.05)."""
    px = np.asarray(px, dtype=float)
    return np.maximum(HAIRCUT_FRAC * px, HAIRCUT_MIN_PTS)


def liquidation_prices(model_px: Mapping[str, np.ndarray]) -> dict[str, np.ndarray]:
    """Shorts bought back at model + h, longs sold at max(0, model − h)."""
    out = {}
    for role in ROLES:
        p = np.asarray(model_px[role], dtype=float)
        h = haircut(p)
        out[role] = p + h if role in SHORTS else np.maximum(0.0, p - h)
    return out


def liquidation_debit(liq: Mapping[str, np.ndarray]) -> np.ndarray:
    return liq["short_put"] + liq["short_call"] - liq["long_put"] - liq["long_call"]


# ── touch base (§2.4 method of images) and the recalibration layer ────────────

def double_barrier_touch_base(S, K_put: float, K_call: float, sigma: float, tau, kmax: int = IMAGES_K) -> np.ndarray:
    """P(driftless log-BM with variance rate σ² started at S touches K_put or K_call
    within τ years) by the method of images, |k| ≤ kmax (§2.4).  Vectorised over S
    (and τ).  S outside (K_put, K_call) → 1.  Clipped to [1e-6, 1 − 1e-6]."""
    S = np.asarray(S, dtype=float)
    tau = np.broadcast_to(np.asarray(tau, dtype=float), S.shape)
    a = np.log(K_put / S)                       # < 0 inside
    b = np.log(K_call / S)                      # > 0 inside
    s = np.sqrt(np.maximum(sigma, 1e-12) ** 2 * np.maximum(tau, 0.0))
    s = np.maximum(s, 1e-12)
    delta = b - a
    stay = np.zeros_like(S)
    for k in range(-kmax, kmax + 1):
        sh = 2.0 * k * delta
        stay += (_Phi((b - sh) / s) - _Phi((a - sh) / s) - _Phi((b - 2.0 * a - sh) / s) + _Phi((-a - sh) / s))
    stay = np.clip(stay, 0.0, 1.0)
    p = 1.0 - stay
    p = np.where((a >= 0.0) | (b <= 0.0), 1.0, p)
    return np.clip(p, *P_CLIP)


@dataclass(frozen=True)
class TouchLayer:
    """The §2.4 Platt layer with the decision's z-terms folded into `offset`:
    logit p = alpha + beta·logit(p_base) + offset."""
    alpha: float
    beta: float
    offset: float
    source: str

    def apply(self, p_base) -> np.ndarray:
        return np.clip(_sigmoid(self.alpha + self.beta * _logit(p_base) + self.offset), *P_CLIP)

    def to_dict(self) -> dict:
        return {"alpha": self.alpha, "beta": self.beta, "offset": self.offset, "source": self.source}


BASE_ONLY_LAYER = TouchLayer(0.0, 1.0, 0.0, "base analytical touch only (no §2 recalibration layer supplied)")


def touch_layer_from_params(params: Mapping[str, Any], z1: float, z2: float, source: str = "touch artefact") -> TouchLayer:
    """Read the touch artefact's Platt parameters (see the module docstring)."""
    try:
        if "coef" in params:
            a, b, g1, g2 = (float(x) for x in params["coef"][:4])
            sc = params.get("scaler") or {}
            mean, std = sc.get("mean"), sc.get("std")
        else:
            a, b = float(params["alpha"]), float(params["beta"])
            if "gamma" in params:
                g1, g2 = (float(x) for x in params["gamma"][:2])
            else:
                g1, g2 = float(params["gamma1"]), float(params["gamma2"])
            mean, std = params.get("z_mean"), params.get("z_std")
    except (KeyError, TypeError, ValueError, IndexError) as exc:
        raise ValueError(f"touch artefact params not understood ({type(exc).__name__}: {exc}); "
                         f"keys = {sorted(params)}") from exc
    if mean is None or std is None:
        raise ValueError("touch artefact params carry no z_mean/z_std scaler: refused (A1 §6 — raw z terms are "
                         f"never treated as already standardised); keys = {sorted(params)}")
    zs = [float(z1), float(z2)]
    for i in range(2):
        sd = float(std[i])
        if not (sd > 0):
            raise ValueError(f"touch artefact scaler std[{i}] = {sd} is not positive")
        zs[i] = (zs[i] - float(mean[i])) / sd
    for name, v in (("alpha", a), ("beta", b), ("gamma1", g1), ("gamma2", g2), ("z1", zs[0]), ("z2", zs[1])):
        if not math.isfinite(v):
            raise ValueError(f"touch layer {name} is not finite ({v})")
    return TouchLayer(a, b, g1 * zs[0] + g2 * zs[1], source)


def touch_z_terms(vix_L: float, sigma_fc: float, rv5_rv22: float) -> tuple[float, float]:
    """§2.4 z₁ = ln(V_L/100) − ln σ_fc, z₂ = ln(RV5/RV22) — raw (unstandardised)."""
    return math.log(vix_L / 100.0) - math.log(sigma_fc), math.log(rv5_rv22)


# ── grid ──────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Grid:
    instants: tuple                     # tz-aware IST bar-end instants, length n_steps
    session_idx: np.ndarray             # 0 = D, 1 = D+1, ...
    is_overnight: np.ndarray            # the step into the 09:15 open of a later session
    tau: np.ndarray                     # years to expiry at each instant (trading-weighted clock)
    var_frac: np.ndarray                # fraction of the per-session variance v carried by the step
    contiguous: np.ndarray              # instant j is within one reading interval of instant j−1
    time_due: np.ndarray                # the rules' time exit is due at this instant
    sessions: tuple                     # D .. E (mark sessions in the grid)
    omega: float
    notes: tuple = ()

    @property
    def n_steps(self) -> int:
        return len(self.instants)

    @property
    def label_window(self) -> np.ndarray:
        """Steps belonging to sessions after D (the §2.1 touch label window)."""
        return self.session_idx >= 1


def _bar_ends(day: dt.date) -> list[dt.datetime]:
    base = IST.localize(dt.datetime.combine(day, SESSION_OPEN))
    return [base + dt.timedelta(minutes=BAR_MINUTES * k) for k in range(1, BARS_PER_SESSION + 1)]


def build_grid(decision_ts: dt.datetime, sessions: Sequence[dt.date], expiry: dt.date, time_exit_session: dt.date,
               *, omega: float, weekend_weight: Optional[float], time_exit_time: dt.time = dt.time(15, 0),
               reading_interval_min: int = 15, non_mark_sessions: Sequence[dt.date] = ()) -> Grid:
    """The §3.3 bar grid from the decision instant through the time exit."""
    from backend.quant import pricing
    if decision_ts.tzinfo is None:
        raise ValueError("decision_ts must be timezone-aware")
    d0 = decision_ts.astimezone(IST)
    D = d0.date()
    ss = sorted(set(sessions))
    if D not in ss:
        raise ValueError(f"decision session {D} is not in the session list")
    if time_exit_session < D or time_exit_session >= expiry:
        raise ValueError(f"time-exit session {time_exit_session} must lie in [{D}, {expiry})")
    skip = set(non_mark_sessions)
    grid_sessions = [s for s in ss if D <= s <= time_exit_session and (s == D or s not in skip)]
    notes = []
    dropped = [s for s in ss if D < s <= time_exit_session and s in skip]
    if dropped:
        notes.append(f"non-mark (special) sessions dropped from the grid: {', '.join(x.isoformat() for x in dropped)}")
    if not (0.0 < omega < 1.0):
        raise ValueError(f"omega must lie in (0, 1), got {omega}")
    instants, sidx, overnight, vfrac, tdue = [], [], [], [], []
    for i, s in enumerate(grid_sessions):
        ends = _bar_ends(s)
        if i == 0:
            ends = [t for t in ends if t > d0]
        else:
            instants.append(IST.localize(dt.datetime.combine(s, SESSION_OPEN)))
            sidx.append(i); overnight.append(True); vfrac.append(omega); tdue.append(False)
        if s == time_exit_session:
            cut = IST.localize(dt.datetime.combine(s, time_exit_time))
            ends = [t for t in ends if t <= cut]
            if not ends or ends[-1] != cut:
                ends.append(cut)                      # the time-exit instant is always a mark
                ends.sort()
        for t in ends:
            instants.append(t)
            sidx.append(i); overnight.append(False); vfrac.append((1.0 - omega) / BARS_PER_SESSION)
            tdue.append(s == time_exit_session and t.time() >= time_exit_time)
    if not instants:
        raise ValueError("empty grid: the decision instant is at or after the time exit")
    tau = np.array([pricing.time_to_expiry(t, expiry, weekend_weight=weekend_weight) for t in instants], dtype=float)
    contiguous = np.zeros(len(instants), dtype=bool)
    lim = dt.timedelta(minutes=reading_interval_min + 1)
    for j in range(1, len(instants)):
        gap = instants[j] - instants[j - 1]
        contiguous[j] = dt.timedelta(0) < gap <= lim
    return Grid(tuple(instants), np.asarray(sidx, dtype=int), np.asarray(overnight, dtype=bool), tau,
                np.asarray(vfrac, dtype=float), contiguous, np.asarray(tdue, dtype=bool), tuple(grid_sessions),
                float(omega), tuple(notes))


# ── point-in-time inputs from the daily series ────────────────────────────────

def overnight_share(ohlc: Mapping[dt.date, tuple], sessions: Sequence[dt.date], L: dt.date,
                    window: int = OMEGA_WINDOW) -> tuple[Optional[float], str]:
    """ω = var(ln O_s/C_{s−1}) / var(r_s) over the `window` series sessions ending
    at L (consecutive sessions with open and both closes), clipped to OMEGA_CLIP."""
    ss = [s for s in sorted(set(sessions)) if s <= L]
    if len(ss) < 2:
        return None, "fewer than 2 sessions through L"
    win = ss[-window:]
    on, cc = [], []
    for prev, cur in zip(win, win[1:]):
        p, c = ohlc.get(prev), ohlc.get(cur)
        if not p or not c or p[3] is None or c[0] is None or c[3] is None or p[3] <= 0 or c[0] <= 0 or c[3] <= 0:
            continue
        on.append(math.log(c[0] / p[3]))
        cc.append(math.log(c[3] / p[3]))
    if len(on) < OMEGA_MIN_PAIRS:
        return None, f"only {len(on)} open/close pairs in the {window}-session window ending {L} (need {OMEGA_MIN_PAIRS})"
    v_on, v_cc = float(np.var(on, ddof=1)), float(np.var(cc, ddof=1))
    if not (v_cc > 0):
        return None, "zero close-to-close variance in the window"
    raw = v_on / v_cc
    return float(min(max(raw, OMEGA_CLIP[0]), OMEGA_CLIP[1])), f"{len(on)} pairs ending {L}; raw {raw:.4f}"


@dataclass(frozen=True)
class StressPool:
    sessions: tuple
    returns: np.ndarray
    rho: np.ndarray
    n_excluded_no_vix: int = 0           # triggers ≤ L dropped for an undefined VIX rise (A1 §6: never ρ = 0 by default)

    @property
    def n(self) -> int:
        return int(self.returns.size)


def stress_pool(triggers: Sequence[dict], L: dt.date) -> StressPool:
    """Point-in-time pool of A6 trigger sessions s* ≤ L (stress_labels.trigger_sessions
    output): signed return r_{s*} and ρ = max(VIX rise, 0).  A trigger whose
    VIX rise is undefined (missing VIX closes around s*) is EXCLUDED and
    counted (A1 §6) — ρ is never defaulted to 0."""
    ss, rs, rh = [], [], []
    no_vix = 0
    for t in triggers:
        if t["session"] <= L and t.get("ret") is not None and math.isfinite(t["ret"]):
            v = t.get("vix_rise")
            if v is None or not math.isfinite(v):
                no_vix += 1
                continue
            ss.append(t["session"]); rs.append(float(t["ret"]))
            rh.append(max(0.0, float(v)))
    return StressPool(tuple(ss), np.asarray(rs, dtype=float), np.asarray(rh, dtype=float), no_vix)


def rv_ratio_5_22(closes: Mapping[dt.date, float], sessions: Sequence[dt.date], L: dt.date) -> Optional[float]:
    """RV5(L)/RV22(L) on consecutive-session log returns (None if any return is undefined)."""
    ss = [s for s in sorted(set(sessions)) if s <= L]
    if len(ss) < 23:
        return None
    r = []
    for prev, cur in zip(ss[-23:], ss[-22:]):
        a, b = closes.get(prev), closes.get(cur)
        if a is None or b is None or a <= 0 or b <= 0:
            return None
        r.append(math.log(b / a))
    r = np.asarray(r)
    rv22 = math.sqrt(float(np.mean(r ** 2)))
    rv5 = math.sqrt(float(np.mean(r[-5:] ** 2)))
    if not (rv22 > 0 and rv5 > 0):
        return None
    return rv5 / rv22


# ── the simulation ────────────────────────────────────────────────────────────

@dataclass
class PathSimulation:
    grid: Grid
    S: np.ndarray                        # (n_paths, n_steps) spot at each instant
    iv_mult: np.ndarray                  # (n_paths, n_steps) IV multiplier m (1 or 1+ρ)
    step_var: np.ndarray                 # (n_paths, n_steps) realised step variance incl. m²
    stress: np.ndarray                   # (n_paths,) bool
    debit: np.ndarray                    # (n_paths, n_steps) liquidation debit (pts)
    liq: dict                            # role -> (n_paths, n_steps) liquidation price
    touch_reading: np.ndarray            # (n_paths, n_steps) emergency touch reading
    exit_step: np.ndarray                # (n_paths,) int
    exit_reason: np.ndarray              # (n_paths,) str
    exit_debit: np.ndarray               # (n_paths,)
    touch_prob_path: np.ndarray          # (n_paths,) P(touch over the label window) per path
    net_pnl_inr: np.ndarray              # (n_paths,) per lot after costs
    cost_open_inr: float
    cost_close_inr: np.ndarray           # (n_paths,)
    terminal_logret: np.ndarray          # (n_paths,) ln(S_end / S_0)

    def summary(self) -> dict:
        pnl = self.net_pnl_inr
        n = pnl.size
        srt = np.sort(pnl)
        k = max(1, int(math.floor(0.05 * n)))
        reasons, counts = np.unique(self.exit_reason, return_counts=True)
        steps_per = self.grid.session_idx
        return {
            "n_paths": int(n), "ev_inr_per_lot": float(pnl.mean()), "median_inr_per_lot": float(np.median(pnl)),
            "std_inr_per_lot": float(pnl.std(ddof=1)) if n > 1 else 0.0,
            "p_loss": float(np.mean(pnl < 0)), "cvar5_inr_per_lot": float(srt[:k].mean()),
            "p5_inr_per_lot": float(np.percentile(pnl, 5)), "p95_inr_per_lot": float(np.percentile(pnl, 95)),
            "exit_mix": {str(r): float(c / n) for r, c in zip(reasons, counts)},
            "mean_exit_session_offset": float(np.mean(steps_per[self.exit_step])),
            "touch_freq": float(self.touch_prob_path.mean()),
            "stress_path_frac": float(self.stress.mean()),
            "terminal_logret": {"mean": float(self.terminal_logret.mean()), "std": float(self.terminal_logret.std(ddof=1)),
                                "p5": float(np.percentile(self.terminal_logret, 5)),
                                "p95": float(np.percentile(self.terminal_logret, 95))},
            "cost_open_inr_per_lot": float(self.cost_open_inr), "mean_cost_close_inr_per_lot": float(self.cost_close_inr.mean()),
            "n_steps": int(self.grid.n_steps), "sessions": [s.isoformat() for s in self.grid.sessions],
            "omega": self.grid.omega,
        }


def simulate_underlying(rng: np.random.Generator, grid: Grid, S0: float, sigma_fc: float, p_s: float,
                        pool: Optional[StressPool], n_paths: int) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """(S, iv_mult, step_var, stress) per §3.3 diffusion + stress mixture."""
    n = grid.n_steps
    v = sigma_fc ** 2 / 252.0
    base_var = grid.var_frac * v
    inc = rng.standard_normal((n_paths, n)) * np.sqrt(base_var)[None, :]
    mult = np.ones((n_paths, n))
    stress = rng.random(n_paths) < p_s if p_s > 0 else np.zeros(n_paths, dtype=bool)
    ns = int(stress.sum())
    if ns:
        if pool is None or pool.n < POOL_MIN:
            raise ValueError("stress pool too small for a stress path")
        pick = rng.integers(0, pool.n, ns)
        jump, rho = pool.returns[pick], pool.rho[pick]
        eligible = np.flatnonzero(grid.is_overnight & (grid.session_idx >= 1) & (grid.session_idx <= 3))
        if eligible.size == 0:
            raise ValueError("no overnight step within the 3 sessions after the decision")
        j = eligible[rng.integers(0, eligible.size, ns)]
        rows = np.flatnonzero(stress)
        for i, jj, r_, m_ in zip(rows, j, jump, 1.0 + rho):
            inc[i, jj:] *= m_
            mult[i, jj:] = m_
            inc[i, jj] += r_
    step_var = base_var[None, :] * mult ** 2
    S = S0 * np.exp(np.cumsum(inc, axis=1))
    return S, mult, step_var, stress


def leg_model_prices(S: np.ndarray, tau: float, iv_mult: np.ndarray, legs: Mapping[str, Mapping], r: float, q: float
                     ) -> dict[str, np.ndarray]:
    """Black-76 through quant/pricing for a vector of spots: F = S·e^{(r−q)τ};
    price(F, K) = F · price(1, K/F) (degree-1 homogeneity), so the engine's
    strike-vectorised entry point prices every path at once."""
    from backend.quant import pricing
    F = S * math.exp((r - q) * tau)
    out = {}
    for role in ROLES:
        leg = legs[role]
        K, iv, ot = float(leg["strike"]), float(leg["iv"]), str(leg["opt_type"])
        px = pricing.price_many(1.0, K / F, tau, r, iv * iv_mult, ot)["price"]
        out[role] = F * px
    return out


def vectorised_exits(debit: np.ndarray, touch_reading: np.ndarray, stress_value: float, grid: Grid,
                     credit: float, max_loss: float, rule) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """rules/exits.decide_exit on every bar of every path, first trigger wins,
    within a bar the template's simultaneous_priority.  Returns
    (exit_step, exit_reason, exit_debit); a path with no trigger exits at the
    last step as 'time' only if time is due there (always true for a grid
    that ends at the time exit)."""
    em = rule.emergency
    n_paths, n = debit.shape
    hit = touch_reading >= em.touch_prob_threshold - EPS
    if stress_value >= em.stress_prob_threshold - EPS:
        hit = np.ones_like(hit)
    count = np.zeros((n_paths, n), dtype=int)
    for j in range(n):
        prev = count[:, j - 1] if (j > 0 and grid.contiguous[j]) else 0
        count[:, j] = np.where(hit[:, j], prev + 1, 0)
    emergency = hit & (count >= em.consecutive_readings)
    stop_a = debit >= rule.stop_a_debit_multiple_of_credit * credit - EPS
    stop_b = (debit - credit) >= rule.stop_b_loss_frac_of_max_loss * max_loss - EPS
    stop = stop_a | stop_b
    time_due = np.broadcast_to(grid.time_due[None, :], debit.shape)
    target = debit <= rule.profit_target_debit_frac_of_credit * credit + EPS
    fired = {"emergency": emergency, "stop": stop, "time": time_due, "profit_target": target}
    any_fire = emergency | stop | time_due | target
    has = any_fire.any(axis=1)
    first = np.where(has, np.argmax(any_fire, axis=1), n - 1)
    rows = np.arange(n_paths)
    reason = np.full(n_paths, "open", dtype=object)
    for name in rule.simultaneous_priority:
        f = fired[name][rows, first] & has & (reason == "open")
        if name == "stop":
            reason[f & stop_a[rows, first]] = "stop_a"
            reason[f & ~stop_a[rows, first]] = "stop_b"
        else:
            reason[f] = name
    return first, reason.astype(str), debit[rows, first]


def closing_cost_rates(schedule, date: dt.date) -> tuple[float, float, float]:
    """(fixed INR for the four closing orders, rate on BUY premium, rate on SELL premium)
    — the linear form of costs_dated.order_costs for closing fills on `date`."""
    rates = schedule.rates_on(date)
    v = rates.value
    gst_base = set(rates.gst_base)
    adval = {"nse_txn": v("nse_txn"), "nse_ipft": v("nse_ipft"), "sebi_fee": v("sebi_fee")}
    gst_on_adval = sum(x for c, x in adval.items() if c in gst_base)
    common = sum(adval.values()) + v("gst") * gst_on_adval
    rate_buy = common + v("stamp_duty_buy")
    rate_sell = common + v("stt_sell_premium")
    brk = v("brokerage")
    fixed = 4 * (brk + (v("gst") * brk if "brokerage" in gst_base else 0.0))
    return fixed, rate_buy, rate_sell


def closing_costs_vectorised(schedule, exit_dates: Sequence[dt.date], liq_at_exit: Mapping[str, np.ndarray],
                             units: float) -> np.ndarray:
    """Closing costs per path: shorts are bought back, longs sold, at the path's
    exit prices on its exit date."""
    exit_dates = list(exit_dates)
    out = np.zeros(len(exit_dates))
    buy_prem = (liq_at_exit["short_put"] + liq_at_exit["short_call"]) * units
    sell_prem = (liq_at_exit["long_put"] + liq_at_exit["long_call"]) * units
    cache = {}
    for i, d in enumerate(exit_dates):
        if d not in cache:
            cache[d] = closing_cost_rates(schedule, d)
        fixed, rb, rs = cache[d]
        out[i] = fixed + rb * buy_prem[i] + rs * sell_prem[i]
    return out


def path_touch_probability(S: np.ndarray, step_var: np.ndarray, grid: Grid, K_put: float, K_call: float,
                           S0: float) -> np.ndarray:
    """Per path: 1 − Π over label-window steps of (1 − p_cross), p_cross = 1 when a
    step END is at/beyond a short strike, else the Brownian-bridge crossing
    probability for an intraday bar (an overnight step is a gap: end check only)."""
    n_paths, n = S.shape
    prev = np.concatenate([np.full((n_paths, 1), S0), S[:, :-1]], axis=1)
    end_cross = (S <= K_put) | (S >= K_call)
    with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
        x0p, x1p = np.log(prev / K_put), np.log(S / K_put)
        x0c, x1c = np.log(K_call / prev), np.log(K_call / S)
        var = np.maximum(step_var, 1e-18)
        bp = np.exp(-2.0 * x0p * x1p / var)
        bc = np.exp(-2.0 * x0c * x1c / var)
    inside_prev = (prev > K_put) & (prev < K_call)
    bridge = 1.0 - (1.0 - np.clip(bp, 0, 1)) * (1.0 - np.clip(bc, 0, 1))
    bridge = np.where(inside_prev & ~end_cross & ~grid.is_overnight[None, :], bridge, 0.0)
    p_cross = np.where(end_cross, 1.0, bridge)
    win = grid.label_window[None, :]
    stay = np.prod(np.where(win, 1.0 - p_cross, 1.0), axis=1)
    return 1.0 - stay


# ── the model ─────────────────────────────────────────────────────────────────

def paper_template():
    """The S7 rule version's template (frozen toml; exits + stress_event):
    s7_contracts.S7_RULE_VERSION = 4, the paper version when the EV model was
    registered (pinned 2026-11-18; version 5's exits are byte-identical)."""
    from backend.rules import registry
    from .s7_contracts import S7_RULE_VERSION
    v = int(S7_RULE_VERSION)
    rv = registry.get_rule("IRON_CONDOR_V1_BALANCED", v)
    if rv is None:
        raise RuntimeError(f"IRON_CONDOR_V1_BALANCED v{v} not registered")
    return rv.template


def default_stress_params(template=None):
    from .stress_labels import StressParams
    return StressParams.from_definition((template or paper_template()).stress_event)


class EVPathModel:
    """NET_EV_PATH_V1 (s7_contracts.EVModel)."""
    model_id, version = MODEL_EV
    kind = "point_forecast"
    target = "expected net P&L in INR per lot after dated costs from the decision to the rules' exit (gate 14)"

    def __init__(self, *, n_paths: int = N_PATHS, stress_params=None, exit_rules=None, research_db_meta: Optional[dict] = None):
        self.n_paths = int(n_paths)
        self._stress_params = stress_params
        self._exit_rules = exit_rules
        self.research_db_meta = research_db_meta or {}
        self._triggers_cache: dict = {}

    # ── config / registry ────────────────────────────────────────────────────
    def model_cfg(self) -> dict:
        return {"form": "monte_carlo_path_simulation", "n_paths": self.n_paths, "bars_per_session": BARS_PER_SESSION,
                "bar_minutes": BAR_MINUTES, "clock": "trading_weighted_252", "diffusion": "gaussian_no_drift",
                "overnight_share": {"window": OMEGA_WINDOW, "clip": list(OMEGA_CLIP)},
                "stress_mixture": {"pool": "A6 trigger sessions ≤ L", "pool_min": POOL_MIN,
                                   "jump": "signed trigger return at the overnight step into one of the next 3 sessions",
                                   "post_jump_scale": "diffusion and every leg IV × (1 + ρ)"},
                "pricing": "black76 sticky-strike at entry IVs", "liquidation": {"haircut_frac": HAIRCUT_FRAC,
                                                                                 "haircut_min_pts": HAIRCUT_MIN_PTS},
                "exits": "rules/exits.decide_exit semantics, vectorised (tested equal)",
                "costs": "rules/costs_dated opening + closing fills", "images_k": IMAGES_K,
                "seed": "sha256(model_id + decision date)[:8]",
                "daily_tier_sample_instant": "validation samples stamp the decision at the template decision_time on D "
                                             "while the entry state is D's EOD close; the grid keeps D's remaining "
                                             "bars — stated approximation (A1 §2), not corrected after results"}

    def config(self) -> dict:
        return registry_config(MODEL_EV, model_cfg=self.model_cfg(),
                               features=["sigma_fc (authorised RV_HAR)", "p_s (calibrated STRESS_TRANSITION_3S_V1)",
                                         "touch layer (SHORT_STRIKE_TOUCH_V1 artefact)", "omega", "A6 trigger pool",
                                         "entry prices", "entry IVs", "dated costs"],
                               walk_forward={"first_test": "first session of 2023", "step_sessions": 63,
                                             "embargo_sessions": TOUCH_MAX_HORIZON_SESSIONS, "fit": "none (no parameter)",
                                             "inputs": "stress p_s and touch layer from their own OOS fold fits"},
                               acceptance={"n_oos_min": MIN_OOS_OBS, "pit_ks_p_min": PIT_KS_P_MIN,
                                           "coverage90_band": list(COVERAGE_BAND), "touch_abs_gap_max": TOUCH_GAP_MAX,
                                           "touch_bss_min": 0.0, "dependency": "stress and touch CALIBRATED"},
                               research_db_meta=self.research_db_meta)

    @property
    def config_hash(self) -> str:
        return config_hash(self.config())

    def exit_rules(self, inputs: Optional[EVInputs] = None):
        if inputs is not None and inputs.exit_rules is not None:
            return inputs.exit_rules
        if self._exit_rules is None:
            self._exit_rules = paper_template().exits
        return self._exit_rules

    def stress_params(self):
        if self._stress_params is None:
            self._stress_params = default_stress_params()
        return self._stress_params

    def triggers(self, data: ResearchData) -> list[dict]:
        key = id(data)
        if key not in self._triggers_cache:
            from .stress_labels import trigger_sessions
            self._triggers_cache[key] = trigger_sessions(data.sessions(), data.closes(), data.vix_closes(), self.stress_params())
        return self._triggers_cache[key]

    # ── core simulation ──────────────────────────────────────────────────────
    def simulate(self, inputs: EVInputs, data: ResearchData, *, touch_layer: TouchLayer, p_s: float,
                 seed: Optional[int] = None, n_paths: Optional[int] = None) -> PathSimulation:
        """Run the §3.3 simulation (raises ValueError with the specific reason when
        an input is missing).  `p_s` and `touch_layer` are passed explicitly so a
        validation can feed its own OOS fold values."""
        from backend.rules import costs_dated as C
        from .stress_labels import MUHURAT_SESSIONS
        n_paths = int(n_paths or self.n_paths)
        if not (0.0 <= p_s <= 1.0):
            raise ValueError(f"stress probability {p_s} is not a probability")
        if not (inputs.sigma_fc and math.isfinite(inputs.sigma_fc) and inputs.sigma_fc > 0):
            raise ValueError(f"sigma_fc {inputs.sigma_fc!r} is not a positive vol")
        if not (inputs.spot and inputs.spot > 0):
            raise ValueError(f"spot {inputs.spot!r} is not positive")
        for role in ROLES:
            leg = inputs.legs.get(role)
            if leg is None:
                raise ValueError(f"leg {role} missing")
            for k in ("strike", "opt_type", "entry_price", "iv"):
                if leg.get(k) is None:
                    raise ValueError(f"leg {role}: {k} missing")
            if not (float(leg["iv"]) > 0 and math.isfinite(float(leg["iv"]))):
                raise ValueError(f"leg {role}: entry IV {leg['iv']!r} is not a positive vol")
            if float(leg["entry_price"]) < 0:
                raise ValueError(f"leg {role}: entry price {leg['entry_price']!r} negative")
        if not (isinstance(inputs.lot_size, int) and inputs.lot_size > 0):
            raise ValueError(f"lot_size {inputs.lot_size!r} unknown")
        sessions = sorted(set(inputs.sessions))
        if not sessions or sessions[-1] < inputs.expiry:
            raise ValueError(f"session list does not reach the expiry {inputs.expiry}")
        L = pit_cut(inputs.decision_ts, data.sessions())
        if L is None:
            raise ValueError("no session closed before the decision instant")
        omega, omega_note = overnight_share(data.ohlc(), data.sessions(), L)
        if omega is None:
            raise ValueError(f"overnight share unavailable: {omega_note}")
        pool = stress_pool(self.triggers(data), L)
        if pool.n < POOL_MIN:
            raise ValueError(f"only {pool.n} usable A6 trigger sessions through {L} (need {POOL_MIN}; "
                             f"{pool.n_excluded_no_vix} excluded for an undefined VIX rise, A1 §6)")
        rule = self.exit_rules(inputs)
        grid = build_grid(inputs.decision_ts, sessions, inputs.expiry, inputs.time_exit_session, omega=omega,
                          weekend_weight=inputs.weekend_weight, non_mark_sessions=MUHURAT_SESSIONS.keys(),
                          time_exit_time=_parse_time(rule.time_exit_time),
                          reading_interval_min=rule.emergency.reading_interval_min)
        sched = inputs.cost_schedule
        for s in grid.sessions:                           # CostsUnavailable → unavailable (every possible exit date)
            sched.rates_on(s)
        units = float(inputs.lot_size) * float(inputs.multiplier or 1.0)
        entry = {r: float(inputs.legs[r]["entry_price"]) for r in ROLES}
        cost_open = C.order_costs(sched, inputs.session_date,
                                  C.opening_fills(entry, lot_size=inputs.lot_size, lots=1,
                                                  multiplier=float(inputs.multiplier or 1.0))).total
        rng = np.random.default_rng(seed_for(self.model_id, inputs.session_date) if seed is None else seed)
        S, mult, step_var, stress = simulate_underlying(rng, grid, inputs.spot, inputs.sigma_fc, p_s, pool, n_paths)
        K_put, K_call = float(inputs.legs["short_put"]["strike"]), float(inputs.legs["short_call"]["strike"])
        if not (K_put < inputs.spot < K_call):
            raise ValueError(f"spot {inputs.spot} is not between the short strikes {K_put}/{K_call}")
        n = grid.n_steps
        liq = {r: np.empty((n_paths, n)) for r in ROLES}
        touch_rd = np.empty((n_paths, n))
        for j in range(n):
            px = leg_model_prices(S[:, j], float(grid.tau[j]), mult[:, j], inputs.legs, inputs.r, inputs.q)
            lp = liquidation_prices(px)
            for r in ROLES:
                liq[r][:, j] = lp[r]
            touch_rd[:, j] = touch_layer.apply(double_barrier_touch_base(S[:, j], K_put, K_call, inputs.sigma_fc, grid.tau[j]))
        debit = liquidation_debit(liq)
        step, reason, exit_debit = vectorised_exits(debit, touch_rd, p_s, grid, inputs.gross_credit_pts,
                                                    inputs.max_loss_pts, rule)
        rows = np.arange(n_paths)
        liq_exit = {r: liq[r][rows, step] for r in ROLES}
        exit_dates = [grid.sessions[grid.session_idx[s]] for s in step]
        cost_close = closing_costs_vectorised(sched, exit_dates, liq_exit, units)
        pnl = (inputs.gross_credit_pts - exit_debit) * units - cost_open - cost_close
        touch_pp = path_touch_probability(S, step_var, grid, K_put, K_call, inputs.spot)
        return PathSimulation(grid, S, mult, step_var, stress, debit, liq, touch_rd, step, reason, exit_debit,
                              touch_pp, pnl, float(cost_open), cost_close, np.log(S[:, -1] / inputs.spot))

    # ── runtime ──────────────────────────────────────────────────────────────
    def predict(self, inputs: EVInputs, data: ResearchData, *, touch_layer: Optional[TouchLayer] = None,
                calibrated: bool = False, authorisation_reason: str = "") -> EVResult:
        """The §3.5 output.  `calibrated` is the registry authorisation decided by
        the caller (s7_contracts.authorise_calibrated on the EV row); the stress
        input must itself be available (calibrated + authorised) or the EV is
        unavailable.  `touch_layer` overrides the layer read from inputs.touch_artefact."""
        cfg_hash = self.config_hash
        ts, D = inputs.decision_ts, inputs.session_date
        ft = pit_cut(ts, data.sessions()) if ts is not None else None

        def un(reason: str) -> EVResult:
            return unavailable(MODEL_EV, cfg_hash, reason, ts, ft, ev=True)

        sp = inputs.stress_prob
        if sp is None or not sp.available:
            return un("stress probability unavailable: " + (sp.reason if sp is not None else "no stress input"))
        if sp.as_of is not None and sp.as_of > ts:
            return un(f"stress probability as_of {sp.as_of.isoformat()} is after the decision instant (look-ahead)")
        if touch_layer is None:
            if inputs.touch_artefact is None:
                return un("touch recalibration layer unavailable: no SHORT_STRIKE_TOUCH_V1 artefact")
            try:
                z1, z2 = self._z_terms(inputs, data, ft)
                touch_layer = touch_layer_from_params(inputs.touch_artefact.params, z1, z2,
                                                      f"touch artefact (cut {inputs.touch_artefact.cut_session})")
            except ValueError as exc:
                return un(f"touch recalibration layer unavailable: {exc}")
        try:
            sim = self.simulate(inputs, data, touch_layer=touch_layer, p_s=float(sp.value))
        except ValueError as exc:
            return un(str(exc))
        except LookupError as exc:                      # CostsUnavailable
            return un(f"costs unavailable: {exc}")
        detail = sim.summary()
        detail.update({"p_s": float(sp.value), "stress_model": sp.model_ref, "sigma_fc": inputs.sigma_fc,
                       "touch_layer": touch_layer.to_dict(), "credit_pts": inputs.gross_credit_pts,
                       "max_loss_pts": inputs.max_loss_pts, "lot_size": inputs.lot_size, "multiplier": inputs.multiplier,
                       "grid_notes": list(sim.grid.notes), "authorisation": authorisation_reason,
                       "label": "EV per lot = mean over paths of (C − debit_exit)·units − opening − closing costs"})
        reason = "ok" if calibrated else (authorisation_reason or "not authorised (no CALIBRATED registry row with ≥ 250 OOS sessions before the decision)")
        return EVResult(self.model_id, self.version, cfg_hash, float(sim.net_pnl_inr.mean()), bool(calibrated), ts, ft,
                        reason, detail)

    def _z_terms(self, inputs: EVInputs, data: ResearchData, L: Optional[dt.date]) -> tuple[float, float]:
        if L is None:
            raise ValueError("no point-in-time cut for the z terms")
        vix = data.vix_closes().get(L)
        if vix is None:
            raise ValueError(f"no India VIX close on {L}")
        ratio = rv_ratio_5_22(data.closes(), data.sessions(), L)
        if ratio is None:
            raise ValueError(f"RV5/RV22 through {L} unavailable")
        return touch_z_terms(vix, inputs.sigma_fc, ratio)

    # ── OOS validation (§3.4) ────────────────────────────────────────────────
    def oos_evaluate(self, data: ResearchData, stress_rows: Sequence[OOSRow], touch_rows: Sequence[OOSRow],
                     samples: Sequence[StructureSample], *, sigma_fn: Optional[Callable] = None,
                     dependency_status: Optional[Mapping[str, str]] = None, cost_schedule=None, template=None,
                     r: Optional[float] = None, q: Optional[float] = None, weekend_weight: Optional[float] = None,
                     decision_time: Optional[dt.time] = None, max_sessions: Optional[int] = None,
                     progress: Optional[Callable[[str], None]] = None, n_paths: Optional[int] = None,
                     touch_fold_params: Optional[Mapping[int, Mapping]] = None) -> OOSReport:
        """Every §2.5 OOS session (the touch rows) from the first 2023 session, with
        p_s from the stress OOS row of that session and the touch layer from that
        session's OOS fold fit (`touch_fold_params[fold]`, the touch report's
        `folds` table, or params carried in the row's `extra`; see
        `_layer_from_row`).  σ_fc = the touch row's `extra["sigma_fc"]` (the same
        authorised RV_HAR forecast the touch model used) when present, else
        `sigma_fn(D, h)`.  Sessions missing any input are listed, never defaulted."""
        from backend.quant import pricing
        from backend.rules import costs_dated as C
        from .s7_contracts import FIRST_TEST_SESSION_ON_OR_AFTER
        tpl = template or paper_template()
        rule = tpl.exits
        sched = cost_schedule or C.load_schedule()
        r = pricing.resolve_rate(r)
        q = pricing.default_dividend_yield() if q is None else q
        ww = pricing.default_weekend_weight() if weekend_weight is None else weekend_weight
        dtime = decision_time or _parse_time(tpl.entry.decision_time)
        sigma_fn = sigma_fn or har_sigma_fn(data)
        stress_by = {row.decision_date: row for row in stress_rows}
        touch_by = {row.decision_date: row for row in touch_rows}
        sample_by = {s.session_date: s for s in samples}
        sessions_all = data.sessions()
        ohlc = data.ohlc()
        skipped: dict[str, list[str]] = {}
        rows: list[OOSRow] = []
        u_pit, lo90, hi90, realised, f_D, y_D, ref_D = [], [], [], [], [], [], []
        exit_mix_acc: dict[str, float] = {}
        n_done = 0
        dates = sorted(d for d in touch_by if d >= FIRST_TEST_SESSION_ON_OR_AFTER)
        for D in dates:
            if max_sessions is not None and n_done >= max_sessions:
                break
            smp, st, tr = sample_by.get(D), stress_by.get(D), touch_by[D]

            def skip(why: str):
                skipped.setdefault(why, []).append(D.isoformat())
            if smp is None:
                skip("no structure sample"); continue
            if st is None:
                skip("no stress OOS forecast"); continue
            if smp.touched is None or smp.terminal_close is None:
                skip("touch label or terminal close incomplete"); continue
            if smp.lot_size is None:
                skip("lot size unknown"); continue
            h = sum(1 for s in sessions_all if D <= s <= smp.time_exit_session)
            sig = (tr.extra or {}).get("sigma_fc")
            sig = float(sig) if sig is not None and math.isfinite(float(sig)) and float(sig) > 0 else sigma_fn(D, h)
            if sig is None:
                skip("RV_HAR forecast unavailable"); continue
            try:
                inputs = ev_inputs_from_sample(smp, decision_time=dtime, sessions=sessions_all, sigma_fc=sig,
                                               stress_prob=_stress_input(st), cost_schedule=sched, exit_rules=rule,
                                               r=r, q=q, weekend_weight=ww)
            except ValueError as exc:
                skip(f"inputs: {exc}"); continue
            L = pit_cut(inputs.decision_ts, sessions_all)
            try:
                layer = self._layer_from_row(tr, inputs, data, L, touch_fold_params)
            except ValueError as exc:
                skip(f"touch layer: {exc}"); continue
            try:
                sim = self.simulate(inputs, data, touch_layer=layer, p_s=float(st.forecast), n_paths=n_paths)
            except (ValueError, LookupError) as exc:
                skip(f"simulate: {str(exc)[:80]}"); continue
            n_done += 1
            x = math.log(smp.terminal_close / smp.spot)
            t = sim.terminal_logret
            u = (np.sum(t < x) + 0.5 * np.sum(t == x)) / t.size
            lo, hi = float(np.percentile(t, 5)), float(np.percentile(t, 95))
            u_pit.append(float(u)); lo90.append(lo); hi90.append(hi); realised.append(x)
            f_D.append(float(sim.touch_prob_path.mean())); y_D.append(1.0 if smp.touched else 0.0)
            ref_D.append(float(tr.reference) if tr.reference is not None else float("nan"))
            summ = sim.summary()
            for k_, v_ in summ["exit_mix"].items():
                exit_mix_acc[k_] = exit_mix_acc.get(k_, 0.0) + v_
            rows.append(OOSRow(D, smp.time_exit_session, float(sim.net_pnl_inr.mean()), None,
                               reference=tr.reference, fold=tr.fold,
                               extra={"pit": float(u), "logret_realised": x, "lo90": lo, "hi90": hi,
                                      "touch_freq": f_D[-1], "touched": bool(smp.touched), "p_s": float(st.forecast),
                                      "sigma_fc": sig, "omega": summ["omega"], "p_loss": summ["p_loss"],
                                      "cvar5": summ["cvar5_inr_per_lot"], "exit_mix": summ["exit_mix"],
                                      "credit_pts": inputs.gross_credit_pts, "touch_layer": layer.source[:40]}))
            if progress and n_done % 25 == 0:
                progress(f"{n_done} sessions through {D}")
        n = len(rows)
        overall: dict[str, Any] = {"n": n, "skipped": {k: len(v) for k, v in skipped.items()},
                                   "skipped_dates": {k: v[:20] for k, v in skipped.items()},
                                   "mean_ev_inr_per_lot": float(np.mean([r_.forecast for r_ in rows])) if n else None,
                                   "exit_mix_mean": {k: v / n for k, v in exit_mix_acc.items()} if n else {}}
        crit: list[Criterion] = [Criterion("n_oos", f"≥ {MIN_OOS_OBS}", float(n), n >= MIN_OOS_OBS)]
        if n:
            ks = CAL.pit_ks_test(u_pit)
            cov = CAL.interval_coverage(lo90, hi90, realised, 0.90)
            overall.update({"pit_ks": ks.to_dict(), "pit_histogram": CAL.pit_histogram(u_pit), "coverage90": cov.to_dict(),
                            "mean_touch_freq": float(np.mean(f_D)), "mean_touched": float(np.mean(y_D))})
            crit.append(Criterion("pit_ks_p", f"≥ {PIT_KS_P_MIN}", ks.p_value, ks.p_value >= PIT_KS_P_MIN))
            crit.append(Criterion("coverage90", f"∈ [{COVERAGE_BAND[0]}, {COVERAGE_BAND[1]}]", cov.coverage,
                                  COVERAGE_BAND[0] <= cov.coverage <= COVERAGE_BAND[1]))
            gap = abs(float(np.mean(f_D)) - float(np.mean(y_D)))
            crit.append(Criterion("touch_abs_gap", f"≤ {TOUCH_GAP_MAX}", gap, gap <= TOUCH_GAP_MAX))
            ref = np.asarray(ref_D)
            ok = np.isfinite(ref)
            if ok.sum() >= 2 and len(set(np.asarray(y_D)[ok])) > 1:
                bss = CAL.brier_skill_score(np.asarray(f_D)[ok], np.asarray(y_D)[ok], ref[ok])
                overall["touch_bss"] = bss
                crit.append(Criterion("touch_bss", "> 0", bss, bss > 0, f"{int(ok.sum())} sessions with a §2 climatology"))
            else:
                crit.append(Criterion("touch_bss", "> 0", None, False, "no §2 fold climatology on the touch rows"))
        else:
            for name, req in (("pit_ks_p", f"≥ {PIT_KS_P_MIN}"), ("coverage90", "∈ [0.85, 0.95]"),
                              ("touch_abs_gap", f"≤ {TOUCH_GAP_MAX}"), ("touch_bss", "> 0")):
                crit.append(Criterion(name, req, None, False, "no OOS session evaluated"))
        dep = dict(dependency_status or {})
        dep_ok = dep.get("stress") == STATUS_CALIBRATED and dep.get("touch") == STATUS_CALIBRATED
        crit.append(Criterion("dependency", "STRESS_TRANSITION_3S_V1 and SHORT_STRIKE_TOUCH_V1 CALIBRATED",
                              None, dep_ok, f"stress={dep.get('stress', 'not supplied')}, touch={dep.get('touch', 'not supplied')}"))
        folds = _fold_table(rows)
        notes = ["no fitted parameter: p_s and the touch layer come from their own OOS fold fits for each session",
                 "PIT realised value = ln(C_E / S_D) with C_E the 15:30 close, 30 min after the simulated 15:00 end (stated)",
                 "touch statistic: bar-end crossing + Brownian-bridge intrabar crossing on intraday bars; overnight steps are gaps"]
        if max_sessions is not None:
            notes.append(f"PARTIAL RUN: max_sessions={max_sessions} (not a registrable evaluation)")
        return OOSReport(self.model_id, self.version, self.config(), folds, overall, crit, rows, notes)

    def _layer_from_row(self, row: OOSRow, inputs: EVInputs, data: ResearchData, L: Optional[dt.date],
                        fold_params: Optional[Mapping[int, Mapping]] = None) -> TouchLayer:
        """The §2 layer the touch model fitted for this session's OOS fold: the
        params from the row's `extra` ("artefact"/"params"/"touch_layer") or from
        `fold_params[row.fold]` (the touch report's `folds` table: alpha, beta,
        gamma, z_mean, z_std); the raw z terms from the row's extra
        (z_vix_vs_fc / z_rv5_rv22, as forecast/touch.py stores them, or z1 / z2)
        or recomputed point in time."""
        ex = row.extra or {}
        params = None
        if isinstance(ex.get("artefact"), dict):
            params = ex["artefact"].get("params", ex["artefact"])
        elif isinstance(ex.get("params"), dict):
            params = ex["params"]
        elif isinstance(ex.get("touch_layer"), dict):
            params = ex["touch_layer"]
        elif fold_params is not None and row.fold is not None and row.fold in fold_params:
            params = fold_params[row.fold]
        if params is None:
            raise ValueError(f"no §2 fold params for fold {row.fold} (touch OOS row carries none and no fold table given)")
        if ex.get("z_vix_vs_fc") is not None and ex.get("z_rv5_rv22") is not None:
            z1, z2 = float(ex["z_vix_vs_fc"]), float(ex["z_rv5_rv22"])
        elif ex.get("z1") is not None and ex.get("z2") is not None:
            z1, z2 = float(ex["z1"]), float(ex["z2"])
        else:
            z1, z2 = self._z_terms(inputs, data, L)
        return touch_layer_from_params(params, z1, z2, f"touch OOS fold {row.fold} params")


# ── input assembly helpers ────────────────────────────────────────────────────

def _parse_time(s: str) -> dt.time:
    h, m, sec = (int(x) for x in str(s).split(":"))
    return dt.time(h, m, sec)


def _stress_input(row: OOSRow) -> PointInTimeProbability:
    """The stress OOS fold forecast as a p_s input.  features_through comes
    from the row's own recorded feature cut (A1 §7) and must lie before the
    decision date — a row without that guarantee is refused."""
    ts = IST.localize(dt.datetime.combine(row.decision_date, dt.time(15, 0)))
    ft_s = (row.extra or {}).get("features_through")
    ft = dt.date.fromisoformat(ft_s) if ft_s else row.decision_date - dt.timedelta(days=1)
    if ft >= row.decision_date:
        raise ValueError(f"stress OOS row {row.decision_date}: features_through {ft} is not before the decision "
                         "(A1 §7) — refused as a p_s input")
    return PointInTimeProbability("STRESS_TRANSITION_3S_V1", 1, "oos-fold", float(row.forecast), True, ts,
                                  ft, "ok (OOS fold forecast)")


def entry_prices_daily(closes: Mapping[str, float]) -> dict[str, float]:
    """R1 entry fills from traded closes: sells at close − h, buys at close + h (≥ 0)."""
    out = {}
    for role in ROLES:
        c = float(closes[role])
        h = max(HAIRCUT_FRAC * c, HAIRCUT_MIN_PTS)
        out[role] = max(0.0, c - h) if role in SHORTS else c + h
    return out


def condor_credit_and_max_loss(entry: Mapping[str, float], strikes: Mapping[str, float]) -> tuple[float, float]:
    credit = entry["short_put"] + entry["short_call"] - entry["long_put"] - entry["long_call"]
    width = max(strikes["short_put"] - strikes["long_put"], strikes["long_call"] - strikes["short_call"])
    return float(credit), float(width - credit)


def ev_inputs_from_sample(smp: StructureSample, *, decision_time: dt.time, sessions: Sequence[dt.date], sigma_fc: float,
                          stress_prob: PointInTimeProbability, cost_schedule, exit_rules, r: float, q: float,
                          weekend_weight: float, touch_artefact: Optional[Artefact] = None, multiplier: float = 1.0
                          ) -> EVInputs:
    """EVInputs for a daily-tier structure sample (entry at closes ∓ the R1 haircut)."""
    strikes = {"short_put": smp.short_put, "long_put": smp.long_put, "short_call": smp.short_call, "long_call": smp.long_call}
    ots = {"short_put": "PE", "long_put": "PE", "short_call": "CE", "long_call": "CE"}
    for role in ROLES:
        if smp.entry_prices.get(role) is None or smp.entry_ivs.get(role) is None:
            raise ValueError(f"sample {smp.session_date}: {role} has no close/IV")
    entry = entry_prices_daily(smp.entry_prices)
    credit, max_loss = condor_credit_and_max_loss(entry, strikes)
    if credit <= 0:
        raise ValueError(f"sample {smp.session_date}: non-positive credit {credit:.3f}")
    legs = {role: {"strike": strikes[role], "opt_type": ots[role], "entry_price": entry[role],
                   "iv": float(smp.entry_ivs[role]), "close": float(smp.entry_prices[role])} for role in ROLES}
    ts = IST.localize(dt.datetime.combine(smp.session_date, decision_time))
    through = tuple(s for s in sorted(set(sessions)) if s <= smp.expiry)
    if smp.lot_size is None:
        raise ValueError(f"sample {smp.session_date}: lot size unknown")
    return EVInputs(smp.session_date, ts, smp.expiry, smp.time_exit_session, through, float(smp.spot), legs, credit,
                    max_loss, int(smp.lot_size), float(multiplier), float(sigma_fc), stress_prob, touch_artefact,
                    cost_schedule, exit_rules, float(r), float(q), float(weekend_weight))


def har_sigma_fn(data: ResearchData) -> Callable[[dt.date, int], Optional[float]]:
    """σ_fc(D, h) from the toml's RV_HAR forecaster on bars strictly before D (cached)."""
    from .rv import forecasters_from_rules_toml
    fc = forecasters_from_rules_toml()["RV_HAR"]
    bars = data.daily_bars()
    cache: dict = {}

    def f(D: dt.date, h: int) -> Optional[float]:
        key = (D, h)
        if key not in cache:
            res = fc.forecast(bars, D, h) if h and h > 0 else None
            cache[key] = float(res.vol_ann) if res is not None and res.available else None
        return cache[key]
    f.forecaster = fc           # type: ignore[attr-defined]
    return f


def _fold_table(rows: Sequence[OOSRow]) -> list[dict]:
    by: dict = {}
    for r_ in rows:
        k = r_.fold if r_.fold is not None else -1
        by.setdefault(k, []).append(r_)
    out = []
    for k in sorted(by):
        rs = by[k]
        u = [x.extra["pit"] for x in rs]
        out.append({"fold": k, "n": len(rs), "first": rs[0].decision_date.isoformat(), "last": rs[-1].decision_date.isoformat(),
                    "mean_ev_inr_per_lot": float(np.mean([x.forecast for x in rs])), "mean_pit": float(np.mean(u)),
                    "coverage90": float(np.mean([x.extra["lo90"] <= x.extra["logret_realised"] <= x.extra["hi90"] for x in rs])),
                    "mean_touch_freq": float(np.mean([x.extra["touch_freq"] for x in rs])),
                    "mean_touched": float(np.mean([x.extra["touched"] for x in rs]))})
    return out


def pnl_for_lots(sim: PathSimulation, inputs: EVInputs, lots: int) -> dict:
    """Net P&L distribution of the SAME paths at `lots` lots (brokerage is per
    order, so the total is not exactly lots × the per-lot figure)."""
    from backend.rules import costs_dated as C
    mult = float(inputs.multiplier or 1.0)
    units = float(inputs.lot_size) * mult * lots
    entry = {r: float(inputs.legs[r]["entry_price"]) for r in ROLES}
    open_cost = C.order_costs(inputs.cost_schedule, inputs.session_date,
                              C.opening_fills(entry, lot_size=inputs.lot_size, lots=lots, multiplier=mult)).total
    rows = np.arange(sim.S.shape[0])
    liq_exit = {r: sim.liq[r][rows, sim.exit_step] for r in ROLES}
    exit_dates = [sim.grid.sessions[sim.grid.session_idx[s]] for s in sim.exit_step]
    close_cost = closing_costs_vectorised(inputs.cost_schedule, exit_dates, liq_exit, units)
    pnl = (inputs.gross_credit_pts - sim.exit_debit) * units - open_cost - close_cost
    srt = np.sort(pnl)
    k = max(1, int(math.floor(0.05 * pnl.size)))
    return {"lots": int(lots), "ev_inr": float(pnl.mean()), "median_inr": float(np.median(pnl)),
            "p_loss": float(np.mean(pnl < 0)), "cvar5_inr": float(srt[:k].mean()), "p5_inr": float(np.percentile(pnl, 5)),
            "p95_inr": float(np.percentile(pnl, 95)), "cost_open_inr": float(open_cost),
            "mean_cost_close_inr": float(close_cost.mean()), "max_loss_inr": float(inputs.max_loss_pts * units)}


# ── DAILYRESEARCH trade-level check (§3.4: reported, NOT a criterion) ─────────

def trade_level_check(data: ResearchData, predicted: Mapping[int, float]) -> dict:
    """Compare predicted EV per lot (keyed by dailyresearch_position.id) with the
    realised net P&L per lot of the closed DAILYRESEARCH trades.  n < 30 ⇒
    underpowered by construction; it cannot pass or fail the model."""
    if not data.has_table("dailyresearch_position"):
        return {"n": 0, "note": "no dailyresearch_position table"}
    rows = data._rows("SELECT id, lots, net_pnl_inr, exit_reason, status FROM dailyresearch_position WHERE status = 'closed'")
    pairs = [(float(predicted[i]), float(pnl) / float(lots)) for i, lots, pnl, _, _ in rows
             if i in predicted and pnl is not None and lots]
    out: dict[str, Any] = {"n": len(pairs), "n_closed": len(rows), "underpowered": len(pairs) < 30,
                           "note": "trade-level check with n < 30 is underpowered by construction (not a criterion)"}
    if len(pairs) >= 2:
        p = np.asarray([a for a, _ in pairs]); y = np.asarray([b for _, b in pairs])
        from scipy import stats
        out.update({"mean_error_inr_per_lot": float(np.mean(p - y)), "sign_agreement": float(np.mean(np.sign(p) == np.sign(y))),
                    "spearman": float(stats.spearmanr(p, y).statistic) if len(pairs) > 2 else None,
                    "pairs": [{"predicted": float(a), "realised": float(b)} for a, b in pairs]})
    return out


__all__ = ["EVPathModel", "PathSimulation", "Grid", "build_grid", "simulate_underlying", "leg_model_prices",
           "vectorised_exits", "closing_cost_rates", "closing_costs_vectorised", "path_touch_probability",
           "double_barrier_touch_base", "TouchLayer", "BASE_ONLY_LAYER", "touch_layer_from_params", "touch_z_terms",
           "overnight_share", "StressPool", "stress_pool", "rv_ratio_5_22", "haircut", "liquidation_prices",
           "liquidation_debit", "entry_prices_daily", "condor_credit_and_max_loss", "ev_inputs_from_sample",
           "har_sigma_fn", "trade_level_check", "paper_template", "default_stress_params", "HAIRCUT_FRAC",
           "HAIRCUT_MIN_PTS", "BARS_PER_SESSION", "POOL_MIN", "OMEGA_CLIP"]
