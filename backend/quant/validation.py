"""
quant/validation.py — S8 validation harness over a stored experiment.

READ-ONLY.  This module is the one quant/ module that takes a database bind:
`validate_experiment(bind, eid)` reads the rows the S5 runner stored
(experiment_run / experiment_session / rule_evaluation / shadow_position) and
assembles out-of-sample and robustness diagnostics.  It never writes, never
re-prices, and never touches a rule definition or a registered hash.

Design rules (S8 audit spec, user constraints):
  * Every number is a `Stat` (value, ci_lo, ci_hi, n, verdict), so a bare
    point estimate is impossible by construction.  A verdict is ALWAYS one of
    "ok" (only with a value AND its CI, or a value that is itself a
    probability), "insufficient evidence (…)", "not computed: …", or
    "n = … ≥ 30 but … not computed: …" — a missing value or CI is never
    labelled plain "ok", whatever n is.
  * Fewer than MIN_TRADES (= reports.MIN_TRADES = 30) completed trades →
    the verdict says insufficient evidence, whatever the numbers look like.
  * Nothing here is tuned to the data: block lengths, fold sizes, seeds and
    thresholds are fixed constants documented below.
  * Existing machinery is REUSED, not duplicated:
      - reports.deflated_sharpe       (Bailey & López de Prado 2014; trials =
                                       variants of the experiment with ≥ 2
                                       trades) — exposed through
                                       `deflated_sharpe_stats`, not re-coded.
      - reports.pbo_cscv              (CSCV, 16 blocks) — wrapped by
                                       `cscv_pbo` which adds an explicit
                                       insufficient verdict.
      - reports._regime_for           stored regime label at entry.
      - forecast.calibration.PurgedWalkForward — the fold engine under
                                       `trade_walk_forward`.

WALK-FORWARD SPLITTER (trade level)
  Folds are taken over trade ENTRY dates on the experiment's session grid:
  a trade is TESTED in the fold whose session window [a, b) contains its
  entry session — the entry DECISION is what out-of-sample performance
  certifies, so it must fall inside the test window.  Training for that fold
  is every trade whose whole [entry_date, exit_date] interval is resolved
  strictly before a − embargo sessions.  Every test trade's interval starts
  at its entry ≥ a and every training trade's interval ends before
  a − embargo, so no training interval can overlap, or come within the
  embargo of, any test trade's interval — López de Prado's purge (AFML
  ch. 7), here against the test trades' own label intervals, not merely the
  window.  This is `PurgedWalkForward.split(t0 = entry_idx, t1 = exit_idx)`.
  A trade entered before the window but unresolved at a − embargo is purged
  (counted in `n_purged_embargo`; the subset straddling the whole window is
  also counted in `n_spanning_excluded`).  `assert_no_leakage` plus an
  explicit assertion against the fold's test-trade intervals are run on
  every fold.

STATIONARY BLOCK BOOTSTRAP
  Politis & Romano (1994, JASA 89:1303–1313): blocks of geometric length
  (mean L = max(1, n^(1/3))) with wrap-around, restart probability 1/L,
  seeded (numpy default_rng), B resamples, 95 % percentile interval.
  Labelled "stationary block bootstrap" to keep it distinct from
  reports.circular_block_bootstrap_mean (circular, FIXED block length).

REGIME BREAKDOWN — trailing-only VIX terciles
  Per-trade net P&L is bucketed two ways:
  (a) by the entry-session India VIX tercile.  The VIX value of a trade is
      the india_vix_daily CLOSE of the last session STRICTLY BEFORE the entry
      date (the prior close — known at any intraday decision time; the entry
      day's own close is not known at a 10:00 or 15:00 decision).  The
      tercile boundaries are the 33.3/66.7 percentiles of ALL closes strictly
      before that trade's entry date — trailing data only.  Full-sample
      terciles would let the future shift past buckets (look-ahead), so they
      are never used; a canary test alters future closes and asserts past
      buckets do not move.  Fewer than MIN_TRAILING_VIX_SESSIONS (60)
      trailing closes → bucket "insufficient trailing VIX history".
  (b) by the stored feature_snapshot regime at entry (reports._regime_for),
      or "regime unavailable" (always, on the daily tier).
  Every bucket carries n, a bootstrap CI of the mean, a Wilson CI of the win
  rate, and an insufficient verdict under MIN_TRADES.

PBO THRESHOLD (documented)
  reports.pbo_cscv needs T ≥ 16 monthly rows and ≥ 2 variants with trades
  (16 contiguous blocks, C(16,8) = 12,870 splits).  `cscv_pbo` turns the
  "not computed" case into an explicit insufficient verdict with the counts.
"""
from __future__ import annotations

import bisect
import dataclasses
import datetime as dt
import math
import statistics
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Optional, Sequence

import numpy as np

from backend.forecast.calibration import Fold, PurgedWalkForward, assert_no_leakage
from backend.rules import reports as R

MIN_TRADES = R.MIN_TRADES                      # 30 — single source of truth
B_DEFAULT = R.BOOTSTRAP_B                      # 10 000
SEED = R.BOOTSTRAP_SEED                        # 12345
EULER_GAMMA = R.EULER_GAMMA
PBO_MIN_PERIODS = R.PBO_BLOCKS                 # 16 monthly rows
PBO_MIN_VARIANTS = 2
MIN_TRAILING_VIX_SESSIONS = 60
WF_FIRST_TRAIN_SESSIONS = 252                  # ~1 trading year before the first test fold
WF_TEST_SESSIONS = 63                          # ~1 quarter per fold
WF_EMBARGO_SESSIONS = 5

METHOD_STATIONARY = ("stationary block bootstrap (Politis & Romano 1994), geometric block lengths "
                     "(mean L = max(1, n^(1/3))), wrap-around, 95 % percentile interval "
                     "— distinct from the circular fixed-block bootstrap in rules/reports.py")
METHOD_WILSON = "Wilson 95 % score interval"
METHOD_DSR = ("Deflated Sharpe Ratio, delegated to rules/reports.deflated_sharpe (Bailey & López de "
              "Prado 2014); trials = variants of this experiment with ≥ 2 trades")
METHOD_PBO = ("PBO, delegated to rules/reports.pbo_cscv (CSCV, Bailey, Borwein, López de Prado, Zhu "
              "2017; 16 blocks, C(16,8) splits, mean monthly net P&L); needs ≥ 16 months × ≥ 2 variants; "
              "the Stat's n counts MONTHLY PERIODS in the CSCV matrix, not completed trades")


# ── Stat: the only way a number leaves this module ────────────────────────────

@dataclass(frozen=True)
class Stat:
    """One estimate.  `verdict` is never empty: "ok", "insufficient evidence
    (…)", "not computed: …" or "n = … ≥ 30 but … not computed: …" — so a
    point estimate cannot appear without either a CI or an explicit label,
    and a missing value/CI is never labelled plain "ok"."""
    value: Optional[float]
    ci_lo: Optional[float]
    ci_hi: Optional[float]
    n: int
    verdict: str
    method: Optional[str] = None

    def __post_init__(self):
        if not self.verdict:
            raise ValueError("Stat.verdict must not be empty")

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)


def evidence_verdict(n: int) -> str:
    """Same wording as reports._evidence: the frozen MIN_TRADES rule."""
    return "ok" if n >= MIN_TRADES else f"insufficient evidence (n = {n} < {MIN_TRADES} completed trades)"


def _verdict_with(n: int, extra: Optional[str] = None) -> str:
    v = evidence_verdict(n)
    return f"{v}; {extra}" if extra else v


def _not_computed_verdict(n: int, extra: str) -> str:
    """Verdict for a Stat whose value or CI could NOT be computed.  Never
    prefixed with the bare evidence 'ok': n ≥ MIN_TRADES with a missing
    number or interval is not a clean result and must not read as one."""
    if n >= MIN_TRADES:
        return f"n = {n} ≥ {MIN_TRADES} but {extra}"
    return f"{evidence_verdict(n)}; {extra}"


def to_jsonable(obj: Any) -> Any:
    """Stat → dict, numpy scalars → python, recursively (for JSON / the API)."""
    if isinstance(obj, Stat):
        return to_jsonable(obj.to_dict())
    if isinstance(obj, dict):
        return {k: to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_jsonable(v) for v in obj]
    if isinstance(obj, (np.floating, np.integer)):
        return obj.item()
    if isinstance(obj, np.ndarray):
        return [to_jsonable(v) for v in obj.tolist()]
    return obj


# ── stationary block bootstrap (Politis–Romano) ───────────────────────────────

def stationary_bootstrap_indices(n: int, B: int, mean_block: float, rng: np.random.Generator) -> np.ndarray:
    """(B, n) resample indices: geometric block lengths with mean `mean_block`,
    wrap-around (stationary bootstrap, Politis & Romano 1994)."""
    if n < 1 or B < 1 or mean_block < 1.0:
        raise ValueError("n ≥ 1, B ≥ 1 and mean_block ≥ 1 required")
    p = 1.0 / float(mean_block)
    idx = np.empty((B, n), dtype=np.int64)
    idx[:, 0] = rng.integers(0, n, size=B)
    if n > 1:
        restart = rng.random(size=(B, n - 1)) < p
        fresh = rng.integers(0, n, size=(B, n - 1))
        for t in range(1, n):
            idx[:, t] = np.where(restart[:, t - 1], fresh[:, t - 1], (idx[:, t - 1] + 1) % n)
    return idx


def _default_mean_block(n: int) -> float:
    return max(1.0, float(n) ** (1.0 / 3.0))


def stationary_bootstrap_mean(x: Sequence[float], *, B: int = B_DEFAULT, seed: int = SEED,
                              mean_block: Optional[float] = None) -> Stat:
    """95 % percentile CI of the mean of `x` (exit order) by stationary block
    bootstrap.  n < 2 → no CI, labelled."""
    a = np.asarray(list(x), dtype=float)
    n = int(a.size)
    if n == 0:
        return Stat(None, None, None, 0, _not_computed_verdict(0, "not computed: no completed trades"),
                    METHOD_STATIONARY)
    if n == 1:
        return Stat(float(a[0]), None, None, 1,
                    _not_computed_verdict(1, "CI not computed (n < 2)"), METHOD_STATIONARY)
    L = mean_block if mean_block is not None else _default_mean_block(n)
    rng = np.random.default_rng(seed)
    idx = stationary_bootstrap_indices(n, B, L, rng)
    means = a[idx].mean(axis=1)
    lo, hi = np.percentile(means, [2.5, 97.5])
    return Stat(float(a.mean()), float(lo), float(hi), n, evidence_verdict(n),
                f"{METHOD_STATIONARY}; mean block {L:.3g}, B={B}, seed={seed}")


def stationary_bootstrap_sharpe(x: Sequence[float], *, B: int = B_DEFAULT, seed: int = SEED,
                                mean_block: Optional[float] = None) -> Stat:
    """Per-trade Sharpe (mean/stdev ddof=1 of net P&L; NOT annualized) with a
    stationary-bootstrap 95 % percentile CI."""
    a = np.asarray(list(x), dtype=float)
    n = int(a.size)
    if n < 2:
        return Stat(None, None, None, n,
                    _not_computed_verdict(n, "not computed: per-trade Sharpe needs ≥ 2 trades"),
                    METHOD_STATIONARY)
    sd = float(a.std(ddof=1))
    if sd == 0.0:
        return Stat(None, None, None, n, _not_computed_verdict(n, "not computed: zero dispersion"),
                    METHOD_STATIONARY)
    L = mean_block if mean_block is not None else _default_mean_block(n)
    rng = np.random.default_rng(seed)
    idx = stationary_bootstrap_indices(n, B, L, rng)
    s = a[idx]
    mu = s.mean(axis=1)
    sdv = s.std(axis=1, ddof=1)
    ok = sdv > 0
    if not ok.any():
        return Stat(float(a.mean()) / sd, None, None, n,
                    _not_computed_verdict(n, "CI not computed: every resample degenerate"), METHOD_STATIONARY)
    sr = mu[ok] / sdv[ok]
    lo, hi = np.percentile(sr, [2.5, 97.5])
    return Stat(float(a.mean()) / sd, float(lo), float(hi), n, evidence_verdict(n),
                f"{METHOD_STATIONARY}; per-trade Sharpe; mean block {L:.3g}, B={B}, seed={seed}")


def wilson_win_rate(x: Sequence[float]) -> Stat:
    """Win rate (net > 0) with a Wilson 95 % score interval."""
    a = list(x)
    n = len(a)
    if n == 0:
        return Stat(None, None, None, 0, _not_computed_verdict(0, "not computed: no completed trades"),
                    METHOD_WILSON)
    k = sum(1 for v in a if v > 0)
    z = 1.959963984540054
    ph = k / n
    den = 1.0 + z * z / n
    centre = (ph + z * z / (2 * n)) / den
    half = z * math.sqrt(ph * (1 - ph) / n + z * z / (4 * n * n)) / den
    return Stat(ph, max(0.0, centre - half), min(1.0, centre + half), n, evidence_verdict(n), METHOD_WILSON)


# ── Deflated Sharpe (exposed from reports, not re-implemented) ───────────────

def expected_max_sharpe(n_trials: int, var_trial_sr: float) -> float:
    """SR0 = E[max SR among n_trials] under H0 (Bailey & López de Prado 2014):
    √V[SR]·((1−γ)Φ⁻¹(1−1/N) + γΦ⁻¹(1−1/(N·e))), γ = Euler–Mascheroni.  Units
    follow var_trial_sr (same formula as reports.deflated_sharpe's SR0)."""
    from scipy.stats import norm
    if n_trials < 2 or var_trial_sr <= 0:
        raise ValueError("needs n_trials ≥ 2 and var_trial_sr > 0")
    return math.sqrt(var_trial_sr) * ((1 - EULER_GAMMA) * norm.ppf(1 - 1 / n_trials)
                                      + EULER_GAMMA * norm.ppf(1 - 1 / (n_trials * math.e)))


def deflated_sharpe_from_moments(sr: float, sr0: float, n: int, skew: float, kurt: float) -> Optional[float]:
    """DSR = Φ((SR − SR0)·√(n−1) / √(1 − γ3·SR + (γ4−1)/4·SR²)) — the Bailey &
    López de Prado (2014) formula on given moments (kurt is NON-excess).  Same
    expression reports.deflated_sharpe applies to each variant's trade P&L.
    None when the variance term is non-positive."""
    from scipy.stats import norm
    if n < 2:
        return None
    den = 1.0 - skew * sr + (kurt - 1.0) / 4.0 * sr * sr
    if den <= 0:
        return None
    return float(norm.cdf((sr - sr0) * math.sqrt(n - 1) / math.sqrt(den)))


def deflated_sharpe_stats(trade_sets: dict[str, list[float]]) -> dict[str, Stat]:
    """Per-variant DSR as Stats.  DELEGATES to reports.deflated_sharpe (trials
    = variants with ≥ 2 trades and non-zero dispersion, exactly as the S5
    report defines them); this wrapper only adds the Stat/verdict contract.
    DSR is itself a probability: no CI, the verdict carries the evidence."""
    raw = R.deflated_sharpe(trade_sets)
    out = {}
    for k, x in trade_sets.items():
        n = len(x)
        r = raw.get(k) or {"computed": False, "reason": "not computed: variant missing from reports.deflated_sharpe"}
        if r.get("computed"):
            out[k] = Stat(float(r["dsr"]), None, None, n,
                          _verdict_with(n, f"DSR is a probability (no CI); trials N = {r['trials']}"),
                          METHOD_DSR)
        else:
            out[k] = Stat(None, None, None, n, _not_computed_verdict(n, r.get("reason", "not computed")),
                          METHOD_DSR)
    return out


# ── PBO (CSCV) wrapper with an explicit insufficient verdict ─────────────────

def cscv_pbo(matrix: list[list[float]], *, blocks: int = PBO_MIN_PERIODS) -> Stat:
    """PBO over a T×N months-by-variants matrix, DELEGATED to
    reports.pbo_cscv.  Insufficient (documented threshold) when T < 16 monthly
    rows or N < 2 variants with trades: with fewer than 16 periods the CSCV
    16-block partition does not exist, and with one variant there is no
    selection to overfit."""
    T = len(matrix)
    N = len(matrix[0]) if matrix else 0
    raw = R.pbo_cscv(matrix, blocks=blocks)
    if not raw.get("computed"):
        return Stat(None, None, None, T,
                    f"insufficient evidence: {T} months × {N} variants with trades "
                    f"(needs ≥ {blocks} months and ≥ {PBO_MIN_VARIANTS} variants); {raw.get('reason')}",
                    METHOD_PBO)
    return Stat(float(raw["pbo"]), None, None, T,
                f"ok ({raw['splits']} CSCV splits over {T} months × {N} variants; PBO is a "
                f"proportion of splits, no CI; n counts months, not trades)", METHOD_PBO)


# ── trade-level purged, embargoed walk-forward ───────────────────────────────

def _session_index(sessions: list[str], d: str, *, side: str) -> int:
    """Index of ISO date `d` on the sorted session grid.  Off-grid dates are
    mapped CONSERVATIVELY, including at the grid edges: an entry snaps to the
    PREVIOUS session — or to the sentinel −1 when `d` precedes the whole grid
    — so the interval starts no later than reality; an exit snaps to the NEXT
    session — or to the sentinel len(sessions) when `d` is past the whole
    grid — so the interval ends no earlier.  Callers must handle the two
    sentinels: −1 = entry before the grid (never a testable decision);
    len(sessions) = exit after the grid (unresolved within the grid, never
    trainable)."""
    i = bisect.bisect_left(sessions, d)
    if i < len(sessions) and sessions[i] == d:
        return i
    return i - 1 if side == "entry" else i


def trade_walk_forward(trades: list[dict], sessions: list[str], *,
                       first_train_sessions: int = WF_FIRST_TRAIN_SESSIONS,
                       test_sessions: int = WF_TEST_SESSIONS,
                       embargo_sessions: int = WF_EMBARGO_SESSIONS,
                       min_train: int = 1) -> list[dict]:
    """Purged, embargoed walk-forward folds at the TRADE level (see module
    docstring).  `trades`: dicts with entry_date, exit_date (ISO).  A trade
    is TESTED in the fold whose window [a, b) contains its ENTRY session
    (the entry decision is what OOS performance certifies); TRAINING is every
    trade whose whole [entry, exit] interval resolved strictly before
    a − embargo, so no training interval can overlap — or come within the
    embargo of — any test trade's interval (López de Prado's purge).  Wraps
    forecast.calibration.PurgedWalkForward with t0 = entry index, t1 = exit
    index; the property is re-asserted per fold against the test trades'
    actual intervals.  Grid edges: an entry before the first session is
    clamped to 0 for the split (it can never be tested, 0 < first_train, and
    trains only on its true exit); an exit past the last session maps to
    len(sessions), so the trade can never train (unresolved within the grid)
    but is still tested in the fold where its entry falls.
    Returns [{fold, test_start/end (session dates), train, test (trade row
    indices), n_purged_embargo, n_spanning_excluded}] — spanning trades are a
    subset of the purged count."""
    if not sessions:
        return []
    ent = np.array([_session_index(sessions, t["entry_date"], side="entry") for t in trades], dtype=int)
    exi = np.array([_session_index(sessions, t["exit_date"], side="exit") for t in trades], dtype=int)
    if ent.size and np.any(exi < ent):
        raise ValueError("a trade exits before it enters")
    ent_c = np.maximum(ent, 0)                 # pre-grid entry: never testable (0 < first_train)
    pwf = PurgedWalkForward(first_train_sessions=first_train_sessions, test_sessions=test_sessions,
                            embargo_sessions=embargo_sessions, min_train=min_train)
    out = []
    for f in pwf.split(ent_c, exi, n_sessions=len(sessions)):
        assert_no_leakage(f, ent_c, exi, embargo_sessions)
        a, b = f.test_start, f.test_end
        if f.train_idx.size:                       # textbook purge re-asserted explicitly
            worst = int(exi[f.train_idx].max())
            if worst >= a - embargo_sessions:
                raise AssertionError(f"fold {f.k}: a training trade exits at {worst} ≥ "
                                     f"{a - embargo_sessions} (test start − embargo)")
            if f.test_idx.size and worst >= int(ent_c[f.test_idx].min()):
                raise AssertionError(f"fold {f.k}: a training interval overlaps a test trade's "
                                     f"interval (training exit {worst} ≥ first test entry "
                                     f"{int(ent_c[f.test_idx].min())})")
        spanning = int(np.sum((ent_c < a) & (exi >= b)))   # straddles the whole window (⊂ purged)
        out.append({"fold": f.k, "test_start": sessions[a], "test_end": sessions[b - 1],
                    "train": [int(i) for i in f.train_idx], "test": [int(i) for i in f.test_idx],
                    "n_purged_embargo": int(f.n_purged), "n_spanning_excluded": spanning})
    return out


def walk_forward_report(trades: list[dict], sessions: list[str], *,
                        first_train_sessions: int = WF_FIRST_TRAIN_SESSIONS,
                        test_sessions: int = WF_TEST_SESSIONS,
                        embargo_sessions: int = WF_EMBARGO_SESSIONS,
                        B: int = B_DEFAULT, seed: int = SEED) -> dict:
    """Per-fold and pooled OUT-OF-SAMPLE stats.  A trade is tested in the one
    fold whose test window contains its ENTRY session, so the pooled OOS set
    is every trade whose entry decision falls inside a realised test fold.
    All stats are Stats (CI or labelled)."""
    folds = trade_walk_forward(trades, sessions, first_train_sessions=first_train_sessions,
                               test_sessions=test_sessions, embargo_sessions=embargo_sessions)
    nets = [float(t["net_pnl_inr"]) for t in trades]
    per_fold = []
    pooled_idx: list[int] = []
    for f in folds:
        xs = [nets[i] for i in f["test"]]
        pooled_idx.extend(f["test"])
        per_fold.append({"fold": f["fold"], "test_start": f["test_start"], "test_end": f["test_end"],
                         "n_train": len(f["train"]), "n_test": len(f["test"]),
                         "n_purged_embargo": f["n_purged_embargo"],
                         "n_spanning_excluded": f["n_spanning_excluded"],
                         "mean_net_inr": stationary_bootstrap_mean(xs, B=B, seed=seed),
                         "win_rate": wilson_win_rate(xs)})
    pooled_idx.sort(key=lambda i: (trades[i]["exit_date"], i))     # exit order for the bootstrap
    px = [nets[i] for i in pooled_idx]
    n_pre = len(trades) - len(pooled_idx)
    n_entry_pre_grid = sum(1 for t in trades
                           if _session_index(sessions, t["entry_date"], side="entry") < 0) if sessions else 0
    n_exit_post_grid = sum(1 for t in trades
                           if _session_index(sessions, t["exit_date"], side="exit") >= len(sessions)) if sessions else 0
    return {
        "scheme": {"description": "expanding walk-forward over trade ENTRY dates (OOS = entry decisions "
                                  "inside the test windows), purged so that no training trade's "
                                  "[entry, exit] interval overlaps — or comes within the embargo of — any "
                                  f"test trade's interval, embargoed ({embargo_sessions} sessions); wraps "
                                  "forecast.calibration.PurgedWalkForward",
                   "first_train_sessions": first_train_sessions, "test_sessions": test_sessions,
                   "embargo_sessions": embargo_sessions, "n_sessions": len(sessions),
                   "n_trades": len(trades), "n_never_tested": n_pre,
                   "n_entry_before_grid": n_entry_pre_grid, "n_exit_after_grid": n_exit_post_grid,
                   "note": "trades entering inside the first training window, in a fold skipped for "
                           "having no prior (training) trade, or before the session grid, are never "
                           "tested OOS; n_never_tested counts them. Trades whose exit falls past the "
                           "grid (n_exit_after_grid) are tested where they enter but never train "
                           "(unresolved within the grid)"},
        "folds": per_fold,
        "pooled_oos": {"n": len(px),
                       "mean_net_inr": stationary_bootstrap_mean(px, B=B, seed=seed),
                       "sharpe_per_trade": stationary_bootstrap_sharpe(px, B=B, seed=seed),
                       "win_rate": wilson_win_rate(px),
                       "evidence": evidence_verdict(len(px))},
    }


# ── regime breakdown (trailing-only VIX terciles + stored regime) ────────────

VIX_CONVENTION = ("VIX value of a trade = india_vix_daily close of the last session STRICTLY BEFORE "
                  "the entry date (prior close, known at any intraday decision time); tercile "
                  "boundaries = 33.3/66.7 percentiles of ALL closes strictly before that entry date "
                  "(TRAILING data only — full-sample terciles would be look-ahead); "
                  f"fewer than {MIN_TRAILING_VIX_SESSIONS} trailing closes → 'insufficient trailing "
                  "VIX history'")


def trailing_vix_bucket(vix_dates: list[str], vix_closes: list[float], entry_date: str,
                        *, min_trailing: int = MIN_TRAILING_VIX_SESSIONS) -> tuple[str, Optional[float]]:
    """(bucket, prior close) for one entry date.  Uses ONLY rows with
    date < entry_date; see VIX_CONVENTION."""
    i = bisect.bisect_left(vix_dates, entry_date)       # rows strictly before entry_date
    if i == 0:
        return "VIX unavailable", None
    v = float(vix_closes[i - 1])
    if i < min_trailing:
        return "insufficient trailing VIX history", v
    trailing = np.asarray(vix_closes[:i], dtype=float)
    q1, q2 = np.percentile(trailing, [100.0 / 3.0, 200.0 / 3.0])
    if v <= q1:
        return "VIX low tercile", v
    if v <= q2:
        return "VIX mid tercile", v
    return "VIX high tercile", v


def _bucket_stats(groups: dict[str, list[float]], *, B: int, seed: int) -> dict[str, dict]:
    out = {}
    for name in sorted(groups):
        xs = groups[name]
        out[name] = {"n": len(xs),
                     "mean_net_inr": stationary_bootstrap_mean(xs, B=B, seed=seed),
                     "win_rate": wilson_win_rate(xs),
                     "evidence": evidence_verdict(len(xs))}
    return out


def regime_breakdown(bind, completed: list[dict], *, B: int = B_DEFAULT, seed: int = SEED,
                     min_trailing: int = MIN_TRAILING_VIX_SESSIONS) -> dict:
    """Per-trade net P&L bucketed by (a) trailing-only entry VIX tercile and
    (b) the stored regime at entry (reports._regime_for).  `completed` are
    shadow_position dicts in exit order."""
    try:
        rows = R._rows(bind, "SELECT date, close FROM india_vix_daily WHERE close IS NOT NULL "
                             "AND close > 0 ORDER BY date")
        vd = [r["date"] for r in rows]
        vc = [float(r["close"]) for r in rows]
    except Exception:
        vd, vc = [], []
    by_vix: dict[str, list[float]] = defaultdict(list)
    by_reg: dict[str, list[float]] = defaultdict(list)
    for p in completed:
        entry_date = p["entry_ts_ist"][:10]
        bucket, _ = trailing_vix_bucket(vd, vc, entry_date, min_trailing=min_trailing)
        by_vix[bucket].append(float(p["net_pnl_inr"]))
        by_reg[R._regime_for(bind, p["entry_ts_ist"]) or "regime unavailable"].append(float(p["net_pnl_inr"]))
    return {"convention": VIX_CONVENTION,
            "vix_terciles": _bucket_stats(by_vix, B=B, seed=seed),
            "stored_regime": _bucket_stats(by_reg, B=B, seed=seed)}


# ── the one-call experiment validation ───────────────────────────────────────

def validate_experiment(bind, eid: str, *, B: int = B_DEFAULT, seed: int = SEED,
                        first_train_sessions: int = WF_FIRST_TRAIN_SESSIONS,
                        test_sessions: int = WF_TEST_SESSIONS,
                        embargo_sessions: int = WF_EMBARGO_SESSIONS,
                        min_trailing_vix: int = MIN_TRAILING_VIX_SESSIONS) -> dict:
    """Everything above for every variant of experiment `eid`, read-only.
    Every numeric leaf is a Stat; `overall_evidence` is insufficient unless
    some variant clears MIN_TRADES completed trades."""
    exp = R.experiment(bind, eid)
    sessions = [s["session_date"] for s in R._sessions(bind, eid)]
    allpos = R._positions(bind, eid)
    months = R._months(dt.date.fromisoformat(exp["date_from"]), dt.date.fromisoformat(exp["date_to"]))
    variants_out, trade_sets, monthly_mat = [], {}, {}
    for v in R._variants(exp):
        k = R._vkey(v)
        pos = [p for p in allpos if p["rule_id"] == v["rule_id"] and p["version"] == v["version"]]
        done = R._completed(pos)                           # exit order, known net P&L only
        nets = [float(p["net_pnl_inr"]) for p in done]
        trade_sets[k] = nets
        mm: dict[str, float] = defaultdict(float)
        for p in done:
            mm[p["exit_ts_ist"][:7]] += float(p["net_pnl_inr"])
        monthly_mat[k] = [mm.get(m, 0.0) for m in months]
        trades = [{"entry_date": p["entry_ts_ist"][:10], "exit_date": p["exit_ts_ist"][:10],
                   "net_pnl_inr": float(p["net_pnl_inr"])} for p in done]
        variants_out.append({
            "variant": k, "kind": v["kind"], "completed_trades": len(done),
            "evidence": evidence_verdict(len(done)),
            "expectancy_inr": stationary_bootstrap_mean(nets, B=B, seed=seed),
            "sharpe_per_trade": stationary_bootstrap_sharpe(nets, B=B, seed=seed),
            "win_rate": wilson_win_rate(nets),
            "walk_forward": walk_forward_report(trades, sessions, first_train_sessions=first_train_sessions,
                                                test_sessions=test_sessions, embargo_sessions=embargo_sessions,
                                                B=B, seed=seed),
            "regimes": regime_breakdown(bind, done, B=B, seed=seed, min_trailing=min_trailing_vix),
        })
    dsr = deflated_sharpe_stats(trade_sets)
    for vo in variants_out:
        vo["deflated_sharpe"] = dsr[vo["variant"]]
    active = [k for k in trade_sets if trade_sets[k]]
    pbo = cscv_pbo([[monthly_mat[k][i] for k in active] for i in range(len(months))] if active else [])
    best_n = max((vo["completed_trades"] for vo in variants_out), default=0)
    cleared = sorted(vo["variant"] for vo in variants_out if vo["completed_trades"] >= MIN_TRADES)
    under = sorted(k for k in active if len(trade_sets[k]) < MIN_TRADES)
    if under and pbo.value is not None:
        # the CSCV partition may exist, but the frozen rule (< MIN_TRADES
        # completed trades → every verdict says insufficient) applies to the
        # cross-variant PBO whenever ANY variant inside the months × variants
        # selection matrix is under MIN_TRADES — its mostly-empty column sits
        # in the very selection the PBO measures, not only when all variants
        # are under the bar.
        detail = (f"no variant has ≥ {MIN_TRADES} completed trades; max n = {best_n}" if not cleared else
                  f"{len(under)} of {len(active)} variants in the CSCV selection matrix have "
                  f"< {MIN_TRADES} completed trades")
        pbo = dataclasses.replace(pbo, verdict=f"insufficient evidence ({detail}); "
                                               + pbo.verdict.replace("ok (", "computed (", 1))
    overall = (f"ok: variant(s) {cleared} have ≥ {MIN_TRADES} completed trades" if cleared else
               f"insufficient evidence: no variant has ≥ {MIN_TRADES} completed trades "
               f"(max n = {best_n}); every figure above is advisory only")
    return {**R._labels(exp), "min_trades": MIN_TRADES,
            "parameters": {"B": B, "seed": seed, "first_train_sessions": first_train_sessions,
                           "test_sessions": test_sessions, "embargo_sessions": embargo_sessions,
                           "min_trailing_vix_sessions": min_trailing_vix},
            "conventions": {"bootstrap": METHOD_STATIONARY, "vix_terciles": VIX_CONVENTION,
                            "dsr": METHOD_DSR, "pbo": METHOD_PBO,
                            "walk_forward": "folds over trade ENTRY dates (OOS = entry decisions in the "
                                            "test window); training only from trades whose [entry, exit] "
                                            "interval resolved before test start − embargo, so no training "
                                            "interval overlaps any test trade's interval; "
                                            f"{embargo_sessions}-session embargo (see quant/validation.py)"},
            "pbo": pbo, "variants": variants_out, "overall_evidence": overall}


__all__ = ["Stat", "evidence_verdict", "to_jsonable",
           "stationary_bootstrap_indices", "stationary_bootstrap_mean", "stationary_bootstrap_sharpe",
           "wilson_win_rate", "expected_max_sharpe", "deflated_sharpe_from_moments", "deflated_sharpe_stats",
           "cscv_pbo", "trade_walk_forward", "walk_forward_report", "trailing_vix_bucket", "regime_breakdown",
           "validate_experiment", "MIN_TRADES", "MIN_TRAILING_VIX_SESSIONS", "VIX_CONVENTION",
           "WF_FIRST_TRAIN_SESSIONS", "WF_TEST_SESSIONS", "WF_EMBARGO_SESSIONS"]
