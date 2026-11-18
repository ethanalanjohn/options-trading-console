"""
forecast/s7_contracts.py — the S7 interfaces (Design): what the three model
builders implement and what the integrator wires into rules/gate_inputs.py,
rules/experiment.py, rules/marks.py and rules/paper.py.

Pre-registration.  docs/S7_PREREGISTRATION.md is FROZEN; its sha256 is
PREREG_SHA256 below (asserted by tests/test_s7_contracts.py) and must appear
in the `config` of every registry row an S7 model writes (`registry_config`).
A builder that needs a different feature set, model form, grid, split or
criterion writes a NEW pre-registration and a NEW model version.

Interfaces (Protocols — structural, no inheritance needed):

  FeatureBuilder    build(data, as_of) -> FeatureVector            (explicit as_of)
  ProbabilityModel  fit(data, cut) -> Artefact                      (per-decision refit)
                    predict(artefact, features, as_of) -> PointInTimeProbability
                    oos_evaluate(data, splitter) -> OOSReport
  EVModel           predict(inputs, as_of) -> EVResult
                    oos_evaluate(data, ...) -> OOSReport

Results carry `as_of`, `features_through` and a reason; `to_forecast_input`
maps them to rules/evaluate.ForecastInput and `to_reading` to
rules/exits.ForecastReading.  An unavailable result has value None and the
specific reason — never a default number.

Status is decided ONLY by `decide_status(criteria)`: CALIBRATED iff every
criterion passed (a criterion with `passed is None` — no evidence, e.g. a
threshold region with too few forecasts — is reported and does not fail).

Data access: `ResearchData` reads the tables both DBs share (daily_ohlc,
india_vix_daily, fo_bhavcopy_row [table or view], chain_snapshot/spot_sample)
through plain SQL on a SQLAlchemy engine, read-only.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional, Protocol, Sequence, runtime_checkable

import pytz

from .calibration import PurgedWalkForward, authorisation_count

IST = pytz.timezone("Asia/Kolkata")
REPO_ROOT = Path(__file__).resolve().parents[2]
PREREG_PATH = REPO_ROOT / "docs" / "S7_PREREGISTRATION.md"
PREREG_RELPATH = "docs/S7_PREREGISTRATION.md"
# The rule version the S7 models (STRESS / TOUCH / EV) are built on and bound
# to (registry rows #3-#8; eventcal.calibration.FROZEN_S7_RULES_REF names
# IRON_CONDOR_V1_BALANCED@v4).  Pinned 2026-11-18 when version 5 (A17, which has
# no S7 gates) became the latest / paper version, so registering v5 changes no
# model identity and no v4 reason.  Every "default rule" of the S7 code uses it.
S7_RULE_VERSION = 4
# sha256 of docs/S7_PREREGISTRATION.md at freeze (2026-11-12).  Changing the
# document changes this constant AND the model versions — never silently.
PREREG_SHA256 = "83f8c9a843feab0d58fcf17db88d6dd287ce6c0b792a2c1c4f6de63e3980ed3c"
# Amendment A1 (2026-11-13, frozen BEFORE the re-evaluations it governs):
# clarifications and guard hardenings only — no criterion, feature, form, grid
# or split changed.  docs/S7_PREREGISTRATION_A1.md.
PREREG_A1_PATH = REPO_ROOT / "docs" / "S7_PREREGISTRATION_A1.md"
PREREG_A1_RELPATH = "docs/S7_PREREGISTRATION_A1.md"
PREREG_A1_SHA256 = "6ebbbed3d892cef865cf412e1b3cd0404bbfb3eee7fd82dd2be0b4aa60f9251f"
AUTHORISATION_MATCHING = ("latest registry row of (model_id, version) whose config minus the research_db "
                          "provenance block equals the built model's identity config (amendment A1 §4)")
MIN_OOS_OBS = 250                      # §0 / §4: same as the RV point forecast

MODEL_STRESS = ("STRESS_TRANSITION_3S_V1", 1)
MODEL_TOUCH = ("SHORT_STRIKE_TOUCH_V1", 1)
MODEL_EV = ("NET_EV_PATH_V1", 1)

STATUS_CALIBRATED, STATUS_REJECTED = "CALIBRATED", "REJECTED"

# §4 walk-forward parameters (sessions)
STRESS_HORIZON_SESSIONS = 3
TOUCH_MAX_HORIZON_SESSIONS = 13
WALK_FORWARD_TEST_SESSIONS = 63
WALK_FORWARD_MIN_TRAIN = 100
FIRST_TEST_SESSION_ON_OR_AFTER = dt.date(2023, 1, 1)
LAMBDA_GRID = (0.01, 0.1, 1.0, 10.0, 100.0)
N_PATHS = 2000


def prereg_sha256(path: Optional[Path] = None) -> str:
    return hashlib.sha256((path or PREREG_PATH).read_bytes()).hexdigest()


def check_prereg_frozen(path: Optional[Path] = None) -> None:
    """Raise if the pre-registration on disk is not the frozen one."""
    got = prereg_sha256(path)
    if got != PREREG_SHA256:
        raise RuntimeError(f"{PREREG_RELPATH} sha256 {got} != frozen {PREREG_SHA256}: the pre-registration was "
                           "edited; register a new version instead of fitting against a changed document")
    a1 = PREREG_A1_PATH
    if not a1.exists():
        raise RuntimeError(f"{PREREG_A1_RELPATH} is missing: the frozen amendment A1 must be on disk "
                           f"(sha256 {PREREG_A1_SHA256[:12]}…) before any fit or registration")
    got_a1 = hashlib.sha256(a1.read_bytes()).hexdigest()
    if got_a1 != PREREG_A1_SHA256:
        raise RuntimeError(f"{PREREG_A1_RELPATH} sha256 {got_a1} != frozen {PREREG_A1_SHA256}: the amendment was "
                           "edited; register a new amendment instead of fitting against a changed document")


def config_hash(cfg: Mapping[str, Any]) -> str:
    return hashlib.sha256(json.dumps(cfg, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def seed_for(model_id: str, decision_date: dt.date) -> int:
    """§0 reproducible RNG seed."""
    return int(hashlib.sha256(f"{model_id}{decision_date.isoformat()}".encode()).hexdigest()[:8], 16)


# ── features ──────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class FeatureVector:
    """Features at an explicit instant.  `features_through` is the last session
    whose close was read (L(as_of) in the pre-registration); `missing` names
    the features that could not be built, each with its reason."""
    as_of: dt.datetime
    session_date: dt.date
    features_through: Optional[dt.date]
    values: dict[str, float] = field(default_factory=dict)
    missing: dict[str, str] = field(default_factory=dict)
    sources: dict[str, str] = field(default_factory=dict)

    @property
    def complete(self) -> bool:
        return not self.missing and all(math.isfinite(v) for v in self.values.values())

    def vector(self, names: Sequence[str]) -> list[float]:
        if not self.complete:
            raise ValueError("feature vector incomplete: " + "; ".join(f"{k}: {v}" for k, v in self.missing.items()))
        return [float(self.values[n]) for n in names]


def pit_cut(as_of: dt.datetime, sessions: Sequence[dt.date], close_time: Optional[dt.time] = None) -> Optional[dt.date]:
    """L(as_of): the last session whose close instant (close_time IST, default
    the exchange close feed.calendar.SESSION_CLOSE) is ≤ as_of.  None when no
    session closed before as_of."""
    if as_of.tzinfo is None:
        raise ValueError("as_of must be timezone-aware")
    if close_time is None:
        from backend.feed.calendar import SESSION_CLOSE
        close_time = SESSION_CLOSE
    t = as_of.astimezone(IST)
    best = None
    for s in sessions:
        if IST.localize(dt.datetime.combine(s, close_time)) <= t:
            if best is None or s > best:
                best = s
    return best


@runtime_checkable
class FeatureBuilder(Protocol):
    names: tuple[str, ...]

    def build(self, data: "ResearchData", as_of: dt.datetime, session_date: dt.date, **inputs) -> FeatureVector: ...


# ── results ───────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class PointInTimeProbability:
    model_id: str
    version: int
    config_hash: str
    value: Optional[float]
    calibrated: bool                     # authorised per §0 (registry CALIBRATED + ≥ MIN_OOS_OBS before the date)
    as_of: Optional[dt.datetime]
    features_through: Optional[dt.date]
    reason: str                          # "ok" or why unavailable / not authorised
    detail: dict = field(default_factory=dict)

    @property
    def available(self) -> bool:
        return self.value is not None and self.calibrated

    @property
    def model_ref(self) -> str:
        return f"{self.model_id}@v{self.version}#{self.config_hash[:12]}"

    def to_forecast_input(self, source: str):
        from backend.rules.evaluate import ForecastInput
        why = None if self.available else self.reason
        return ForecastInput(self.value, self.calibrated, self.as_of, model_id=self.model_ref, source=source,
                             unavailable_reason=why)

    def to_reading(self):
        from backend.rules.exits import ForecastReading
        return ForecastReading(self.value, self.calibrated, self.as_of, model_id=self.model_ref)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["as_of"] = self.as_of.isoformat() if self.as_of else None
        d["features_through"] = self.features_through.isoformat() if self.features_through else None
        d["model_ref"] = self.model_ref
        return d


@dataclass(frozen=True)
class EVResult:
    model_id: str
    version: int
    config_hash: str
    value: Optional[float]               # expected net INR per lot after costs
    calibrated: bool
    as_of: Optional[dt.datetime]
    features_through: Optional[dt.date]
    reason: str
    detail: dict = field(default_factory=dict)   # §3.3 report: n_paths, median, p_loss, cvar5, exit_mix, touch_freq…

    available = PointInTimeProbability.available
    model_ref = PointInTimeProbability.model_ref
    to_forecast_input = PointInTimeProbability.to_forecast_input
    to_dict = PointInTimeProbability.to_dict


def unavailable(model: tuple[str, int], cfg_hash: str, reason: str, as_of: Optional[dt.datetime] = None,
                features_through: Optional[dt.date] = None, *, ev: bool = False):
    cls = EVResult if ev else PointInTimeProbability
    return cls(model[0], model[1], cfg_hash, None, False, as_of, features_through, reason)


# ── artefacts (per-decision refits; small, JSON-serialisable) ─────────────────

@dataclass(frozen=True)
class Artefact:
    model_id: str
    version: int
    config_hash: str
    prereg_sha256: str
    trained_through: Optional[dt.date]   # last label END date in the training set
    cut_session: dt.date                 # the decision session the fit is for (a = index(cut))
    n_train: int
    params: dict                         # coefficients, scaler, chosen lambda, ...
    notes: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        d = asdict(self)
        d["trained_through"] = self.trained_through.isoformat() if self.trained_through else None
        d["cut_session"] = self.cut_session.isoformat()
        return d


# ── OOS report, criteria, status ──────────────────────────────────────────────

@dataclass(frozen=True)
class Criterion:
    name: str
    required: str                        # human-readable requirement, e.g. "> 0", "≤ 0.05", "≥ 250"
    observed: Optional[float]
    passed: Optional[bool]               # None = no evidence (reported, not a failure)
    note: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def decide_status(criteria: Sequence[Criterion]) -> str:
    """CALIBRATED iff no criterion failed.  A criterion with passed None does
    not fail the model, but a required-evidence criterion (n_oos) must be a
    real pass: builders encode that by giving it passed False when short."""
    return STATUS_REJECTED if any(c.passed is False for c in criteria) else STATUS_CALIBRATED


@dataclass
class OOSRow:
    decision_date: dt.date
    target_end: dt.date
    forecast: float
    outcome: Optional[float]             # 0/1 for probabilities; realised quantity for EV/PIT rows
    reference: Optional[float] = None    # fold climatology
    fold: Optional[int] = None
    extra: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["decision_date"], d["target_end"] = self.decision_date.isoformat(), self.target_end.isoformat()
        return d


@dataclass
class OOSReport:
    model_id: str
    version: int
    config: dict
    folds: list[dict]
    overall: dict
    criteria: list[Criterion]
    rows: list[OOSRow]
    notes: list[str] = field(default_factory=list)

    @property
    def config_hash(self) -> str:
        return config_hash(self.config)

    @property
    def status(self) -> str:
        return decide_status(self.criteria)

    @property
    def target_end_dates(self) -> list[str]:
        return sorted(r.target_end.isoformat() for r in self.rows)

    def trained_until(self) -> Optional[dt.date]:
        return max((r.target_end for r in self.rows), default=None)

    def registry_metrics(self) -> dict:
        return {"folds": self.folds, "overall": self.overall, "criteria": [c.to_dict() for c in self.criteria],
                "status": self.status, "authorisation": {"target_end_dates": self.target_end_dates},
                "rows": [r.to_dict() for r in self.rows], "notes": self.notes}


def registry_config(model: tuple[str, int], *, model_cfg: dict, features: Sequence[str], walk_forward: dict,
                    acceptance: dict, research_db_meta: Optional[dict] = None) -> dict:
    """The §0 config layout.  prereg_sha256 is the frozen constant, checked
    against the file on disk so a fit against an edited document is refused;
    prereg_amendments records the frozen amendment(s) governing the run and
    authorisation_matching the A1 §4 identity rule."""
    check_prereg_frozen()
    return {"model_id": model[0], "version": model[1], "prereg_sha256": PREREG_SHA256, "prereg_path": PREREG_RELPATH,
            "prereg_amendments": [{"path": PREREG_A1_RELPATH, "sha256": PREREG_A1_SHA256}],
            "authorisation_matching": AUTHORISATION_MATCHING,
            "model": dict(model_cfg), "features": list(features), "walk_forward": dict(walk_forward),
            "acceptance": dict(acceptance), "research_db": dict(research_db_meta or {})}


_FROZEN_EMBARGO = {MODEL_STRESS[0]: STRESS_HORIZON_SESSIONS, MODEL_TOUCH[0]: TOUCH_MAX_HORIZON_SESSIONS,
                   MODEL_EV[0]: TOUCH_MAX_HORIZON_SESSIONS}


def frozen_param_violations(config: Mapping[str, Any]) -> list[str]:
    """Hyper-parameters in `config` that differ from the pre-registered ones
    (A1 §5): any `lambda_grid` must equal §1.3's grid, any `n_paths` §3.3's
    2,000, and any `embargo_sessions` the §4 value for that model.  Research
    overrides are honestly recorded in the config, so they are findable here;
    a registration with any violation is refused."""
    model_id = config.get("model_id")
    expected_embargo = _FROZEN_EMBARGO.get(model_id)
    out: list[str] = []

    def walk(node, path: str) -> None:
        if isinstance(node, Mapping):
            for k, v in node.items():
                p = f"{path}.{k}" if path else str(k)
                if k == "lambda_grid" and list(v) != [float(x) for x in LAMBDA_GRID]:
                    out.append(f"{p} = {list(v)} != pre-registered {list(LAMBDA_GRID)}")
                elif k == "n_paths" and int(v) != N_PATHS:
                    out.append(f"{p} = {v} != pre-registered {N_PATHS}")
                elif k == "embargo_sessions" and expected_embargo is not None and int(v) != expected_embargo:
                    out.append(f"{p} = {v} != pre-registered {expected_embargo} for {model_id}")
                else:
                    walk(v, p)
        elif isinstance(node, (list, tuple)):
            for i, v in enumerate(node):
                walk(v, f"{path}[{i}]")

    walk(config, "")
    return out


def register_report(db, report: OOSReport, *, kind: str, target: str, notes: Optional[str] = None):
    """Append the registry row for an OOS report (status from its criteria).
    Refuses an evaluation run with non-pre-registered hyper-parameters (A1 §5)."""
    from .registry import register_model
    assert report.config.get("prereg_sha256") == PREREG_SHA256, "report config lacks the frozen prereg sha256"
    viol = frozen_param_violations(report.config)
    if viol:
        raise ValueError("registration refused — evaluation used non-pre-registered hyper-parameters (A1 §5): "
                         + "; ".join(viol) + ". Research runs with overrides must not be registered.")
    return register_model(db, model_id=report.model_id, version=report.version, config_hash=report.config_hash,
                          kind=kind, target=target, config=report.config, status=report.status,
                          metrics=report.registry_metrics(), trained_until=report.trained_until(), notes=notes)


# ── authorisation of a CALIBRATED model at a decision ─────────────────────────

@dataclass(frozen=True)
class Authorisation:
    authorised: bool
    reason: str
    n_oos_before: int = 0
    registry_id: Optional[int] = None


def authorise_calibrated(row, decision_date: dt.date, min_oos_obs: int = MIN_OOS_OBS) -> Authorisation:
    """§0 as clarified by amendment A1 §4: `row` is the latest registry row of
    (model_id, version) whose config minus the research_db provenance block
    equals the built model's identity (`registry.latest_matching`); it must be
    CALIBRATED under the frozen pre-registration and hold ≥ min_oos_obs OOS
    forecasts whose label window ended before D."""
    if row is None:
        return Authorisation(False, "no OOS evaluation registered for this model/config (not authorised)")
    if row.status != STATUS_CALIBRATED:
        return Authorisation(False, f"registry status {row.status}: not authorised", registry_id=row.id)
    cfg = json.loads(row.config_json)
    if cfg.get("prereg_sha256") != PREREG_SHA256:
        return Authorisation(False, f"registry row #{row.id} was evaluated under pre-registration "
                                    f"{cfg.get('prereg_sha256')}, not the frozen {PREREG_SHA256[:12]}…", registry_id=row.id)
    ends = json.loads(row.metrics_json).get("authorisation", {}).get("target_end_dates", [])
    n = authorisation_count(ends, decision_date)
    if n < min_oos_obs:
        return Authorisation(False, f"only {n} OOS forecasts with label windows ending before {decision_date} "
                                    f"(need {min_oos_obs}): not yet authorised", n, row.id)
    return Authorisation(True, f"{n} OOS forecasts before {decision_date} (registry #{row.id})", n, row.id)


def default_splitter(sessions: Sequence[dt.date], embargo_sessions: int) -> PurgedWalkForward:
    """§4: first test fold at the first session on/after 2023-01-01, 63-session steps."""
    ss = sorted(sessions)
    first = next((i for i, s in enumerate(ss) if s >= FIRST_TEST_SESSION_ON_OR_AFTER), None)
    if first is None:
        raise ValueError(f"no session on/after {FIRST_TEST_SESSION_ON_OR_AFTER} in the series")
    return PurgedWalkForward(first_train_sessions=first, test_sessions=WALK_FORWARD_TEST_SESSIONS,
                             embargo_sessions=embargo_sessions, min_train=WALK_FORWARD_MIN_TRAIN)


# ── model protocols ───────────────────────────────────────────────────────────

@runtime_checkable
class ProbabilityModel(Protocol):
    model_id: str
    version: int

    def config(self) -> dict: ...
    def fit(self, data: "ResearchData", cut_session: dt.date) -> Artefact: ...
    def predict(self, artefact: Artefact, features: FeatureVector, as_of: dt.datetime, **inputs) -> PointInTimeProbability: ...
    def oos_evaluate(self, data: "ResearchData", splitter: Optional[PurgedWalkForward] = None) -> OOSReport: ...


@dataclass(frozen=True)
class StructureSample:
    """One historical condor structure (§2.2) and its realised outcomes.  Built
    by the touch builder's s7_data module, consumed by touch and EV."""
    session_date: dt.date
    expiry: dt.date
    time_exit_session: dt.date
    spot: float
    spot_source: str
    forward: Optional[float]
    short_put: float
    long_put: float
    short_call: float
    long_call: float
    entry_prices: dict[str, float]       # role -> traded close (daily tier basis, pre-haircut)
    entry_ivs: dict[str, float]          # role -> IV solved from the close
    lot_size: Optional[int]
    strike_step: Optional[float]
    touched: Optional[bool]              # §2.1 label; None if highs/lows through E are incomplete
    first_touch_session: Optional[dt.date]
    terminal_close: Optional[float]      # C_E
    holding_sessions: int                # sessions in [D, E]
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class EVInputs:
    """§3.2 — everything NET_EV_PATH_V1.predict needs, assembled by the provider."""
    session_date: dt.date
    decision_ts: dt.datetime
    expiry: dt.date
    time_exit_session: dt.date
    sessions: tuple[dt.date, ...]        # exchange sessions through the expiry
    spot: float
    legs: dict[str, dict]                # role -> {strike, opt_type, entry_price, iv}
    gross_credit_pts: float
    max_loss_pts: float
    lot_size: int
    multiplier: float
    sigma_fc: float                      # authorised RV_HAR forecast, decimal annualised
    stress_prob: PointInTimeProbability  # must be available (calibrated + authorised)
    touch_artefact: Optional[Artefact]
    cost_schedule: Any                   # rules/costs_dated.CostSchedule
    exit_rules: Any                      # rules/schema.ExitRules of the evaluated version
    r: float
    q: float
    weekend_weight: float


@runtime_checkable
class EVModel(Protocol):
    model_id: str
    version: int

    def config(self) -> dict: ...
    def predict(self, inputs: EVInputs, data: "ResearchData") -> EVResult: ...
    def oos_evaluate(self, data: "ResearchData", stress_rows: Sequence[OOSRow], touch_rows: Sequence[OOSRow],
                     samples: Sequence[StructureSample]) -> OOSReport: ...


# ── data access (research DB or live DB, read-only) ───────────────────────────

class ResearchData:
    """Read-only access to the daily series both DBs share.  `engine` is a
    SQLAlchemy engine (history.store.make_engine(path, read_only=True))."""

    def __init__(self, engine, symbol: str = "NIFTY"):
        self.engine, self.symbol = engine, symbol
        self._cache: dict[str, Any] = {}

    def _rows(self, sql: str, params: Optional[dict] = None) -> list:
        from sqlalchemy import text
        with self.engine.connect() as c:
            return list(c.execute(text(sql), params or {}).fetchall())

    def has_table(self, name: str) -> bool:
        return bool(self._rows("SELECT 1 FROM sqlite_master WHERE name = :n AND type IN ('table', 'view')", {"n": name}))

    def sessions(self) -> list[dt.date]:
        """fo_bhavcopy_row trade dates ∪ daily_ohlc dates (stress_labels.load_history convention)."""
        if "sessions" not in self._cache:
            bh = {dt.date.fromisoformat(r[0]) for r in self._rows(
                "SELECT DISTINCT trade_date FROM fo_bhavcopy_row WHERE symbol = :s", {"s": self.symbol})} \
                if self.has_table("fo_bhavcopy_row") else set()
            oh = {dt.date.fromisoformat(r[0]) for r in self._rows(
                "SELECT date FROM daily_ohlc WHERE symbol = :s", {"s": self.symbol})}
            self._cache["sessions"] = sorted(bh | oh)
        return list(self._cache["sessions"])

    def ohlc(self) -> dict[dt.date, tuple[Optional[float], Optional[float], Optional[float], Optional[float]]]:
        if "ohlc" not in self._cache:
            self._cache["ohlc"] = {dt.date.fromisoformat(d): (o, h, l, c) for d, o, h, l, c in self._rows(
                "SELECT date, open, high, low, close FROM daily_ohlc WHERE symbol = :s ORDER BY date", {"s": self.symbol})}
        return self._cache["ohlc"]

    def closes(self) -> dict[dt.date, float]:
        return {d: v[3] for d, v in self.ohlc().items() if v[3] is not None and v[3] > 0}

    def vix_closes(self) -> dict[dt.date, float]:
        if "vix" not in self._cache:
            self._cache["vix"] = {dt.date.fromisoformat(d): float(c) for d, c in self._rows(
                "SELECT date, close FROM india_vix_daily WHERE close IS NOT NULL AND close > 0 ORDER BY date")}
        return self._cache["vix"]

    def daily_bars(self):
        from .rv import DailyBar, clean_bars
        return clean_bars(DailyBar(d, o, h, l, c) for d, (o, h, l, c) in self.ohlc().items())

    def stress_labels_cached(self) -> Optional[list[tuple[dt.date, Optional[int]]]]:
        """The research DB's cached A6 labels (None on the live DB).  A cross-check
        only: labels are always recomputed by stress_labels.label_series."""
        if not self.has_table("stress_labels_a6"):
            return None
        return [(dt.date.fromisoformat(s), l) for s, l in self._rows(
            "SELECT session, label FROM stress_labels_a6 ORDER BY session")]

    def research_meta(self) -> dict:
        if not self.has_table("s7_meta"):
            return {}
        out = {}
        for k, v in self._rows("SELECT key, value FROM s7_meta"):
            try:
                out[k] = json.loads(v)
            except (TypeError, ValueError):
                out[k] = v
        return out

    def spot_samples(self) -> list[tuple[dt.datetime, float]]:
        """(instant, spot) of ok chain snapshots (research: spot_sample; live: chain_snapshot)."""
        if self.has_table("spot_sample"):
            rows = self._rows("SELECT ts_ist, spot FROM spot_sample ORDER BY ts_ist")
        elif self.has_table("chain_snapshot"):
            rows = self._rows("SELECT ts_ist, spot FROM chain_snapshot WHERE symbol = :s AND status = 'ok' AND "
                              "spot IS NOT NULL ORDER BY ts_ist", {"s": self.symbol})
        else:
            return []
        out = []
        for ts, sp in rows:
            t = dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
            out.append(((IST.localize(t) if t.tzinfo is None else t.astimezone(IST)), float(sp)))
        return out


# ── ownership (who may create / edit what in Build) ──────────────────────────

OWNERSHIP = {
    "design (done)": ["backend/forecast/calibration.py", "backend/forecast/s7_contracts.py",
                      "docs/S7_PREREGISTRATION.md", "scripts/s7_build_research_db.py",
                      "tests/test_s7_calibration.py", "tests/test_s7_contracts.py"],
    "stress builder": ["backend/forecast/stress.py", "scripts/stress_oos_eval.py", "tests/test_s7_stress.py"],
    "touch builder": ["backend/forecast/touch.py", "backend/forecast/s7_data.py", "scripts/touch_oos_eval.py",
                      "scripts/s7_structure_sample.py", "tests/test_s7_touch.py", "tests/test_s7_data.py"],
    "ev builder": ["backend/forecast/ev_path.py", "scripts/ev_oos_eval.py", "tests/test_s7_ev.py"],
    "integrator": ["backend/forecast/registry.py", "backend/rules/gate_inputs.py", "backend/rules/experiment.py",
                   "backend/rules/marks.py", "backend/rules/paper.py", "backend/scheduler.py (if it exists)",
                   "backend/rules/definitions/iron_condor_v1.toml ([forecasters.STRESS|TOUCH|EV] blocks only; "
                   "never hashed content)", "tests/test_s7_integration.py", "docs/S7_RESULTS.md"],
}

__all__ = ["PREREG_PATH", "PREREG_RELPATH", "PREREG_SHA256", "PREREG_A1_PATH", "PREREG_A1_RELPATH", "PREREG_A1_SHA256",
           "AUTHORISATION_MATCHING", "frozen_param_violations",
           "MIN_OOS_OBS", "MODEL_STRESS", "MODEL_TOUCH", "MODEL_EV",
           "STATUS_CALIBRATED", "STATUS_REJECTED", "STRESS_HORIZON_SESSIONS", "TOUCH_MAX_HORIZON_SESSIONS",
           "WALK_FORWARD_TEST_SESSIONS", "WALK_FORWARD_MIN_TRAIN", "FIRST_TEST_SESSION_ON_OR_AFTER", "LAMBDA_GRID",
           "N_PATHS", "prereg_sha256", "check_prereg_frozen", "config_hash", "seed_for", "FeatureVector", "pit_cut",
           "FeatureBuilder", "PointInTimeProbability", "EVResult", "unavailable", "Artefact", "Criterion",
           "decide_status", "OOSRow", "OOSReport", "registry_config", "register_report", "Authorisation",
           "authorise_calibrated", "default_splitter", "ProbabilityModel", "StructureSample", "EVInputs", "EVModel",
           "ResearchData", "OWNERSHIP"]
