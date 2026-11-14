"""
eventcal/calibration_contracts.py — the Stage 6 calibration contract for the
PROVISIONAL Calendar & Event Risk indicators (SER, SV, Composite, CC).

Pre-registration.  docs/EVENTCAL_PREREGISTRATION.md is FROZEN; its sha256 is
PREREG_SHA256 below (asserted by tests/test_eventcal_calibration_contracts.py)
and must appear on every eventcal_calibration_v1 row.  A calibration that
needs a different sample, target, statistic, criterion or threshold writes a
NEW pre-registration (or a frozen amendment, the S7_PREREGISTRATION_A1
pattern) BEFORE it is run — never an edit of this one after results are seen.

The constants under test are identified by `scoring_config_hash()`: sha256 of
the canonical JSON of every scoring constant of methodology §2–§8 (plus the
HAR forecaster identity and the profile windows the composite reads).  The
pre-registration pins the hash of the constants it was frozen against
(CONSTANTS_HASH_AT_FREEZE); a calibration run refuses to start when the code's
constants differ, and a VALIDATED label is shown only while the live
constants still hash to the value recorded on the calibration row — any
constant change reverts the label to PROVISIONAL automatically.

Verdict rule (differs from s7_contracts.decide_status on purpose): an
indicator is VALIDATED iff it has at least one criterion and EVERY criterion
passed is True.  A criterion with passed None (insufficient evidence) is NOT a
pass — missing evidence can never promote an indicator.

This module is pure (no DB access); nothing under backend/rules/ is changed.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[2]
PREREG_PATH = REPO_ROOT / "docs" / "EVENTCAL_PREREGISTRATION.md"
PREREG_RELPATH = "docs/EVENTCAL_PREREGISTRATION.md"
# sha256 of docs/EVENTCAL_PREREGISTRATION.md at freeze (2026-11-14).  Changing
# the document changes this constant — never silently (tests pin it).
PREREG_SHA256 = "e91d595f30572560e7c4b2b0fc1d4914ee44c4e093921913863120ab96111c42"

# sha256 of scoring_config() at freeze (scratch HEAD 901afa8 = Stage 4 live).
CONSTANTS_HASH_AT_FREEZE = "30b0761d76dc5af91d75d390b6d815b82547f537aa86e6c1381ed57e27ecf968"

TABLE = "eventcal_calibration_v1"
CALIBRATION_ID = "EVENTCAL_CALIBRATION_V1"

# §1 sample
SAMPLE_START = dt.date(2021, 2, 15)
SAMPLE_END = dt.date(2026, 10, 29)
DECISION_TIME_IST = dt.time(15, 0)
SECOND_HALF_FROM = dt.date(2024, 1, 1)        # first half: D <= 2023-12-31
REFIT_PLANNED = False                          # §6: no re-fit under this pre-registration

# §4 inference
N_BOOT = 9_999
MEAN_BLOCK_SESSIONS = 21
SENSITIVITY_BLOCKS = (10, 42)                  # reported only
MIN_VALID_PAIRS = 30                           # per (re)sample; fewer -> the statistic is undefined
CI_LEVELS = (0.025, 0.975)                     # 95 % percentile CI (numpy.quantile, method "linear")
TAIL_FRACTION = 0.10                           # SER top/bottom group size
N_BINS = 10                                    # composite deciles
MIN_NONEMPTY_BINS = 5
MIN_BAND_N = 30

# §4 criteria (methodology §10.3, CRITICAL -> EXTREME)
SER_IC_MIN, SER_IC_P_MAX = 0.15, 0.01
SER_TAIL_RATIO_MIN = 1.8
SER_AUC_MIN = 0.65
SV_SER_MAX = 25.0                              # SV subset: SER < 25 (strict)
SV_IC_MIN, SV_IC_P_MAX = 0.10, 0.05
COMPOSITE_MAX_VIOLATIONS = 1
COMPOSITE_EXTREME_LOW_RATIO = 2.0
CC_THRESHOLD = 70.0                            # CC < 70 on every gate-incomplete (session, profile)
CC_REQUIRED_SHARE = 1.0

INDICATORS = ("SER", "SV", "COMPOSITE", "CC")
PROFILES = ("RELAXED_P1", "BALANCED_P1", "STRICT_P1")
LABEL_VALIDATED, LABEL_PROVISIONAL = "VALIDATED", "PROVISIONAL"

# §0 / §5: phase B measures exactly ONE reconstruction run_key (produced after
# the commit, from a DB copy taken after the commit); every calibration row
# records it in this column.  Any other run needs a frozen amendment.
RECONSTRUCTION_RUN_KEY_COLUMN = "reconstruction_run_key"
# §6: the planned calibration table's unique key (guarded by a BEFORE INSERT trigger)
CALIBRATION_UNIQUE_KEY = ("calibration_id", "run_id", "indicator")

# §2.0: ad-hoc / unscheduled NSE closures 2021-2026 that the realised trade-date
# list reflects (weekday dates with no NIFTY bhavcopy rows that are not on the
# exchange's annual holiday list).  Reported-only sensitivity: sessions whose
# window (previous session, D+10] contains one are excluded (§2.0, §4.0).
ADHOC_CLOSURES: dict[dt.date, str] = {
    dt.date(2023, 6, 29): "Bakri Id holiday moved from Wed 28 Jun 2023 (annual list) to Thu 29 Jun 2023; "
                          "announced late June 2023 (exact circular date not saved in the repo)",
    dt.date(2024, 1, 22): "Ram Mandir pran pratishtha (Maharashtra public holiday); announced Fri 19 Jan 2024",
    dt.date(2024, 5, 20): "Lok Sabha general election polling in Mumbai; announcement date not saved in the repo",
    dt.date(2024, 11, 20): "Maharashtra Legislative Assembly election polling; announcement date not saved in the repo",
    dt.date(2026, 1, 15): "Maharashtra municipal elections (feed.calendar _HOLIDAYS_2026 ad-hoc addition); "
                          "announcement date not saved in the repo",
}
# a weekday the exchange traded (daily_ohlc and india_vix_daily have the date)
# but the NIFTY bhavcopy has no rows: the gate list (D < 2025) omits it.
# Disclosed and counted separately; not part of the ad-hoc sensitivity.
MISSING_FILE_NON_SESSIONS: dict[dt.date, str] = {
    dt.date(2021, 3, 30): "no NIFTY fo_bhavcopy_row rows; daily_ohlc and india_vix_daily have the date",
}
ADHOC_WINDOW_SESSIONS = 10                     # offsets 0..10 (SER horizon H)


# ── pre-registration pinning (the s7_contracts pattern) ──────────────────────

def prereg_sha256(path: Optional[Path] = None) -> str:
    return hashlib.sha256((path or PREREG_PATH).read_bytes()).hexdigest()


def check_prereg_frozen(path: Optional[Path] = None) -> None:
    """Raise if the pre-registration on disk is not the frozen one."""
    p = path or PREREG_PATH
    if not p.exists():
        raise RuntimeError(f"{PREREG_RELPATH} is missing: the frozen pre-registration must be on disk "
                           f"(sha256 {PREREG_SHA256[:12]}…) before any backfill, measurement or recording")
    got = prereg_sha256(p)
    if got != PREREG_SHA256:
        raise RuntimeError(f"{PREREG_RELPATH} sha256 {got} != frozen {PREREG_SHA256}: the pre-registration was "
                           "edited; write a new pre-registration / frozen amendment instead")


def config_hash(cfg: Mapping[str, Any]) -> str:
    return hashlib.sha256(json.dumps(cfg, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def closures_in_window(D: dt.date, sessions: Sequence[dt.date], closures: Mapping[dt.date, Any] = None,
                       horizon: int = ADHOC_WINDOW_SESSIONS) -> Optional[list[dt.date]]:
    """The dates of `closures` (default ADHOC_CLOSURES) lying inside D's
    offset window: after the previous session on `sessions` and before the
    session at offset `horizon` (the last listed session if the list ends
    earlier).  None when D is not on the list."""
    closures = ADHOC_CLOSURES if closures is None else closures
    ss = sorted(set(sessions))
    if D not in ss:
        return None
    i = ss.index(D)
    lo = ss[i - 1] if i > 0 else D
    hi = ss[min(i + horizon, len(ss) - 1)]
    return sorted(c for c in closures if lo < c < hi)


# ── §4.0 inference: seed labels, the stationary bootstrap, p-values, CIs ──────
#
# Label grammar (every label is enumerated by seed_labels(); the frozen
# document lists them all):  "EVENTCAL_CALIBRATION_V1|<scope>|<statistic>|L<L>"
#   scope      ALL (whole sample) | H1 (D <= 2023-12-31) | H2 (D >= 2024-01-01)
#   statistic  IC_STATISTICS at L in (21, 10, 42)  -> two-sided centred p (+ CI at L21)
#              CI_STATISTICS at L = 21 only         -> percentile CI only
#   @LB      SER score_lower_bound sensitivity      (§1.3)
#   @NOADHOC sessions with an ad-hoc closure in the window excluded (§2.0)
#   @UNTIMED every v1 event treated as untimed      (§2.2)
#   @C2C     the close-to-close SV target secondary (§3.3)
#   @AUTH    SV-1 on the HAR-authorised subset      (§3.3)
SCOPES = ("ALL", "H1", "H2")
SER_VARIANTS = ("", "@LB", "@NOADHOC", "@UNTIMED")
IC_STATISTICS = (*(f"SER-1.IC{v}" for v in SER_VARIANTS), "SER.GAP.IC", "SV-1.IC", "SV-1.IC@C2C", "SV-1.IC@AUTH")
CI_STATISTICS = (*(f"SER-2.TAILRATIO{v}" for v in SER_VARIANTS), *(f"SER-3.AUC{v}" for v in SER_VARIANTS),
                 *(f"CMP-2.RATES#{p}" for p in PROFILES), *(f"R1B-I.RATES#{p}" for p in PROFILES),
                 *(f"R1B-II.RATES#{p}" for p in PROFILES))
IC_BLOCKS = (MEAN_BLOCK_SESSIONS, *SENSITIVITY_BLOCKS)


def seed_label(scope: str, statistic: str, L: int) -> str:
    if scope not in SCOPES:
        raise ValueError(f"unknown scope {scope!r}")
    if statistic in IC_STATISTICS:
        if L not in IC_BLOCKS:
            raise ValueError(f"{statistic}: L must be one of {IC_BLOCKS}")
    elif statistic in CI_STATISTICS:
        if L != MEAN_BLOCK_SESSIONS:
            raise ValueError(f"{statistic}: L must be {MEAN_BLOCK_SESSIONS}")
    else:
        raise ValueError(f"unknown statistic {statistic!r} (not pre-registered)")
    return f"{CALIBRATION_ID}|{scope}|{statistic}|L{L}"


def seed_labels() -> list[str]:
    """Every seed label of this pre-registration, in the frozen order."""
    out = []
    for scope in SCOPES:
        for st in IC_STATISTICS:
            out.extend(seed_label(scope, st, L) for L in IC_BLOCKS)
        out.extend(seed_label(scope, st, MEAN_BLOCK_SESSIONS) for st in CI_STATISTICS)
    return out


def seed_for(label: str) -> int:
    """seed = int.from_bytes(sha256(label utf-8)[:8], 'big') (acceptance (c))."""
    return int.from_bytes(hashlib.sha256(label.encode("utf-8")).digest()[:8], "big")


def rng_for(label: str) -> np.random.Generator:
    return np.random.Generator(np.random.PCG64(seed_for(label)))


def stationary_resample(n: int, L: int, rng: np.random.Generator) -> np.ndarray:
    """ONE stationary-bootstrap resample of positions 0..n-1 (Politis-Romano
    1994): repeat {start = rng.integers(0, n); length = rng.geometric(1/L);
    append start, start+1, ... (mod n), length of them} until n positions are
    held; the last block is truncated.  Exactly two generator calls per block,
    in that order."""
    if n < 1 or L < 1:
        raise ValueError("n >= 1 and L >= 1 required")
    p = 1.0 / float(L)
    out = np.empty(n, dtype=np.int64)
    k = 0
    while k < n:
        start = int(rng.integers(0, n))
        length = int(rng.geometric(p))
        take = min(length, n - k)
        out[k:k + take] = (start + np.arange(take, dtype=np.int64)) % n
        k += take
    return out


def stationary_resamples(n: int, L: int, B: int, label: str):
    """The B resamples of `label`, b = 0..B-1 in order, from ONE generator
    numpy.random.Generator(PCG64(seed_for(label)))."""
    rng = rng_for(label)
    for _ in range(B):
        yield stationary_resample(n, L, rng)


def _finite(x) -> bool:
    if x is None:
        return False
    xs = x if isinstance(x, (tuple, list)) else (x,)
    return all(v is not None and math.isfinite(float(v)) for v in xs)


def spearman_ic(x: Sequence[float], y: Sequence[float], min_n: int = MIN_VALID_PAIRS) -> Optional[float]:
    """Pearson correlation of average ranks (scipy.stats.rankdata 'average').
    None (undefined) with fewer than `min_n` pairs or a constant variable."""
    from scipy.stats import rankdata
    if len(x) != len(y):
        raise ValueError("x and y differ in length")
    if len(x) < min_n:
        return None
    rx, ry = rankdata(x, method="average"), rankdata(y, method="average")
    sx, sy = float(np.std(rx)), float(np.std(ry))
    if sx == 0.0 or sy == 0.0:
        return None
    return float(np.corrcoef(rx, ry)[0, 1])


def centred_p_value(observed: Optional[float], draws: Sequence[Optional[float]]) -> Optional[float]:
    """Two-sided centred bootstrap p: (1 + #{b : T*_b undefined or
    |T*_b - T| >= |T|}) / (B + 1).  An undefined resample counts as an
    exceedance (conservative).  None when T itself is undefined."""
    if not _finite(observed):
        return None
    T = float(observed)
    exceed = sum(1 for t in draws if not _finite(t) or abs(float(t) - T) >= abs(T))
    return (1 + exceed) / (len(draws) + 1)


def percentile_ci(draws: Sequence[Optional[float]]) -> Optional[tuple[float, float]]:
    """95 % percentile CI over the DEFINED resamples (numpy.quantile, method
    'linear'); None when no resample is defined."""
    ok = [float(t) for t in draws if _finite(t)]
    if not ok:
        return None
    lo, hi = np.quantile(np.asarray(ok), CI_LEVELS, method="linear")
    return float(lo), float(hi)


@dataclass
class BootstrapResult:
    label: str
    seed: int
    n: int
    L: int
    B: int
    observed: Any
    p_value: Optional[float]
    ci: Any                           # (lo, hi) or a tuple of them for a vector statistic
    n_undefined: int
    detail: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)


def run_bootstrap(stat: Callable[[np.ndarray], Any], n: int, *, scope: str, statistic: str,
                  L: int = MEAN_BLOCK_SESSIONS, B: int = N_BOOT) -> BootstrapResult:
    """§4.0: `stat(positions)` evaluates the statistic on the sessions at
    `positions` of the scope's full chronological index (0..n-1), applying the
    inclusion rules itself, and returns a float, a tuple of floats (vector
    statistic: CI per component, p on component 0) or None (undefined).  The
    observed value is stat(arange(n)).  p only for IC_STATISTICS."""
    label = seed_label(scope, statistic, L)
    observed = stat(np.arange(n, dtype=np.int64))
    draws = [stat(idx) for idx in stationary_resamples(n, L, B, label)]
    n_undef = sum(1 for t in draws if not _finite(t))
    vector = isinstance(observed, (tuple, list)) or any(isinstance(t, (tuple, list)) for t in draws)
    if vector:
        k = len(observed) if isinstance(observed, (tuple, list)) else len(next(t for t in draws
                                                                            if isinstance(t, (tuple, list))))
        ci = tuple(percentile_ci([t[j] if _finite(t) else None for t in draws]) for j in range(k))
        head = observed[0] if isinstance(observed, (tuple, list)) else None
        heads = [t[0] if _finite(t) else None for t in draws]
    else:
        ci = percentile_ci(draws)
        head, heads = observed, draws
    p = centred_p_value(head, heads) if statistic in IC_STATISTICS else None
    return BootstrapResult(label, seed_for(label), n, L, B, observed, p, ci, n_undef)


# ── the constants under test (methodology §2–§8) ─────────────────────────────

def scoring_config() -> dict:
    """Every scoring constant of methodology §2–§8 as the shipped code holds
    it, plus the HAR forecaster identity (SV realised-vol gap, SV target) and
    the per-profile event windows (composite rule 1)."""
    from . import confidence as CF
    from . import dedup
    from . import fragility as FG
    from . import scoring as SC
    from . import service
    from backend.forecast.rv import forecasters_from_rules_toml
    from backend.rules.registry import load_model_config

    har = forecasters_from_rules_toml()["RV_HAR"]
    iv = load_model_config()["forecasters"]["IV_PREMIUM"]
    return {
        "ser": {
            "base_importance": dict(SC.BASE_IMPORTANCE),
            "type_aliases": dict(SC.TYPE_ALIASES),
            "status_factor": dict(SC.STATUS_FACTOR),
            "horizon_sessions": SC.HORIZON_SESSIONS,
            "half_life_sessions": SC.HALF_LIFE_SESSIONS,
            "w_max": SC.W_MAX,
            "untimed_haircut": SC.UNTIMED_HAIRCUT,
            "earnings_step": SC.EARNINGS_STEP,
            "earnings_cap": SC.EARNINGS_CAP,
            "fomc_sep_bonus": SC.FOMC_SEP_BONUS,
            "source_match_days": SC.SOURCE_MATCH_DAYS,
            "time_conflict_minutes": SC.TIME_CONFLICT_MINUTES,
            "related_groups": {k: list(v) for k, v in dedup.RELATED_GROUPS.items()},
        },
        "sv": {
            "window_obs": FG.WINDOW_OBS,
            "min_obs": FG.MIN_OBS,
            "max_unknown_core": FG.MAX_UNKNOWN_CORE,
            "vix_change_sessions": FG.VIX_CHANGE_SESSIONS,
            "feature_lookback_days": FG.FEATURE_LOOKBACK_DAYS,
            "vol_history_rows": FG.VOL_HISTORY_ROWS,
            "vol_method_version": FG.VOL_METHOD_VERSION,
            "z_min_prior": dict(FG.Z_MIN_PRIOR),
            "core": list(FG.CORE),
            "regime_map": {k: v[0] for k, v in FG.REGIME_MAP.items()},
        },
        "cc": {
            "weights": dict(CF.WEIGHTS),
            "cc_min": CF.CC_MIN,
            "green_cc_min": CF.GREEN_CC_MIN,
            "fresh_full_days": CF.FRESH_FULL_DAYS,
            "fresh_zero_days": CF.FRESH_ZERO_DAYS,
            "health_value": dict(CF.HEALTH_VALUE),
            "horizon_warning_penalty": CF.HORIZON_WARNING_PENALTY,
            "confirmed_statuses": list(CF.CONFIRMED_STATUSES),
        },
        "composite": {
            "sv_alpha": SC.SV_ALPHA,
            "extreme_floor": SC.EXTREME_FLOOR,
            "bands": [list(b) for b in SC.BANDS],
            "profile_windows": dict(service.profile_windows()),
        },
        "har": {"model_id": har.model_id, "version": har.version, "config_hash": har.hash,
                "min_oos_obs_before_decision": int(iv["min_oos_obs_before_decision"])},
    }


def scoring_config_hash() -> str:
    return config_hash(scoring_config())


def check_constants_under_test() -> None:
    """Raise if the code's scoring constants are not the ones pre-registered."""
    got = scoring_config_hash()
    if got != CONSTANTS_HASH_AT_FREEZE:
        raise RuntimeError(f"scoring constants hash {got} != pre-registered {CONSTANTS_HASH_AT_FREEZE}: the "
                           "constants under test changed after the freeze; record the change in a frozen "
                           "amendment before any run")


# ── append-only DDL (§6; also used by reconstruction.py) ─────────────────────

def append_only_triggers(table: str, short: str, unique_key: Sequence[str]) -> tuple[str, str, str]:
    """BEFORE UPDATE / BEFORE DELETE abort, plus a BEFORE INSERT guard that
    aborts when a row with the same unique key (or the same explicit id)
    already exists, so INSERT OR REPLACE cannot overwrite a row even on a raw
    connection without PRAGMA recursive_triggers=ON."""
    msg = f"{table} is append-only"
    same = " AND ".join(f"t.{c} = NEW.{c}" for c in unique_key)
    return (f"CREATE TRIGGER IF NOT EXISTS trg_{short}_no_update BEFORE UPDATE ON {table} "
            f"BEGIN SELECT RAISE(ABORT, '{msg}'); END",
            f"CREATE TRIGGER IF NOT EXISTS trg_{short}_no_delete BEFORE DELETE ON {table} "
            f"BEGIN SELECT RAISE(ABORT, '{msg}'); END",
            f"CREATE TRIGGER IF NOT EXISTS trg_{short}_no_replace BEFORE INSERT ON {table} "
            f"WHEN EXISTS (SELECT 1 FROM {table} t WHERE {same}) "
            f"OR (NEW.id IS NOT NULL AND EXISTS (SELECT 1 FROM {table} t WHERE t.id = NEW.id)) "
            f"BEGIN SELECT RAISE(ABORT, '{msg} (a row with this key exists)'); END")


CALIBRATION_TRIGGERS = append_only_triggers(TABLE, "ecal", CALIBRATION_UNIQUE_KEY)


# ── criteria and verdicts ────────────────────────────────────────────────────

@dataclass(frozen=True)
class Criterion:
    indicator: str
    name: str
    required: str
    observed: Any
    passed: Optional[bool]          # None = insufficient evidence (NOT a pass)
    detail: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def decide_verdict(criteria: Sequence[Criterion]) -> str:
    """VALIDATED iff there is at least one criterion and every one passed."""
    if criteria and all(c.passed is True for c in criteria):
        return LABEL_VALIDATED
    return LABEL_PROVISIONAL


def label_for(row: Optional[Mapping[str, Any]], live_config_hash: str) -> str:
    """The display label of one indicator from its latest calibration row:
    VALIDATED only when that row says VALIDATED, was run under THIS
    pre-registration, and the live constants still hash to the row's."""
    if not row:
        return LABEL_PROVISIONAL
    if (row.get("verdict") == LABEL_VALIDATED and row.get("prereg_sha256") == PREREG_SHA256
            and row.get("config_hash") == live_config_hash):
        return LABEL_VALIDATED
    return LABEL_PROVISIONAL


__all__ = ["PREREG_PATH", "PREREG_RELPATH", "PREREG_SHA256", "CONSTANTS_HASH_AT_FREEZE", "TABLE",
           "CALIBRATION_ID", "SAMPLE_START", "SAMPLE_END", "SECOND_HALF_FROM", "REFIT_PLANNED", "N_BOOT",
           "MEAN_BLOCK_SESSIONS", "INDICATORS", "Criterion", "decide_verdict", "label_for", "prereg_sha256",
           "check_prereg_frozen", "config_hash", "seed_for", "scoring_config", "scoring_config_hash",
           "check_constants_under_test", "PROFILES", "ADHOC_CLOSURES", "MISSING_FILE_NON_SESSIONS",
           "closures_in_window", "SCOPES", "IC_STATISTICS", "CI_STATISTICS", "seed_label", "seed_labels", "rng_for",
           "stationary_resample", "stationary_resamples", "spearman_ic", "centred_p_value", "percentile_ci",
           "BootstrapResult", "run_bootstrap", "append_only_triggers", "CALIBRATION_TRIGGERS",
           "RECONSTRUCTION_RUN_KEY_COLUMN", "CALIBRATION_UNIQUE_KEY"]
