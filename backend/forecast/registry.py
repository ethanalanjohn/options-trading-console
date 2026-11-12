"""
forecast/registry.py — the forecast-model registry and the S7 model adapters
(step S4 interfaces, S7 wiring).

Table `forecast_model_registry` (NEW, additive, append-only):
  one row per (model_id, version, config_hash, registered_at): kind
  (point_forecast | probability), target, config, trained_until, the
  calibration / OOS metrics, and a status:

    NOT_BUILT       interface only; the gate is unavailable (stress, touch, EV)
    OOS_EVALUATED   a point forecast with a stored out-of-sample evaluation
                    (RV); may authorise the IV-premium gate, see below
    CALIBRATED      a probability model (or the EV path model) whose
                    pre-registered OOS criteria ALL passed (S7)
    REJECTED        evaluated and not fit for use (one or more pre-registered
                    criteria failed; the numbers are in metrics_json)

  Rows are never updated: a re-evaluation appends a new row and the latest row
  of (model_id, version, config_hash) is the current one.

Authorisation of the RV point forecast for decision D (rules/gate_inputs.py):
the latest OOS_EVALUATED row of the exact (model_id, version, config_hash) must
hold ≥ `min_oos_obs_before_decision` OOS forecasts whose target window ENDED
before D.  An evaluation built later than D is used only through those earlier
rows, so a 2022 decision is not authorised by 2026 forecasts (the stored dates
are `metrics.authorisation.target_end_dates`).

S7 adapters (StressTransitionModel, TouchProbabilityModel, ExpectedValueModel)
----------------------------------------------------------------------------
Each adapter fronts one built model (forecast/stress.py, forecast/touch.py,
forecast/ev_path.py) and the registry:

  * `matching_row(db)`  the latest registry row whose config — minus the
    `research_db` provenance block (path, build time) — equals the built
    model's identity config, so a row registered from a research extraction
    of the live DB authorises the same model on the live DB.
  * `forecast(data, session_date, as_of, ...)` → s7_contracts
    PointInTimeProbability / EVResult, as_of = the decision instant or the
    15-min reading, with the reason:
      - no matching row          → unavailable with the legacy S4 reason
                                   (`predict()` below; byte-identical to the
                                   pre-S7 behaviour, which the golden fixtures pin)
      - row not CALIBRATED       → unavailable: "registry status REJECTED: not
                                   authorised" (s7_contracts.authorise_calibrated);
                                   NO value is computed — never a default
      - CALIBRATED               → the model's value; `calibrated` = authorised
                                   (≥ MIN_OOS_OBS OOS label windows ended before D)
    Any exception inside a built model → unavailable with the exception named.
  * `predict()` with no arguments is the legacy S4 path (ProbabilityResult
    with the legacy reason) and `registry_entry()` the NOT_BUILT template row;
    both are kept for the callers that pin them.
"""
from __future__ import annotations

import bisect
import datetime as dt
import json
import logging
from dataclasses import dataclass
from typing import Any, Optional

import pytz
from sqlalchemy import CheckConstraint, Index, Integer, String, Text, event, text
from sqlalchemy.orm import Mapped, Session, mapped_column

from backend.db.models import Base

IST = pytz.timezone("Asia/Kolkata")
STATUSES = ("NOT_BUILT", "OOS_EVALUATED", "CALIBRATED", "REJECTED")
KINDS = ("point_forecast", "probability")
log = logging.getLogger(__name__)


class ForecastModelRow(Base):
    __tablename__ = "forecast_model_registry"
    __table_args__ = (
        Index("ix_forecast_model_key", "model_id", "version", "config_hash"),
        CheckConstraint("status IN (" + ", ".join(f"'{s}'" for s in STATUSES) + ")", name="ck_fmr_status"),
        CheckConstraint("kind IN (" + ", ".join(f"'{k}'" for k in KINDS) + ")", name="ck_fmr_kind"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    model_id: Mapped[str] = mapped_column(String(80), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    config_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    target: Mapped[str] = mapped_column(Text, nullable=False)
    config_json: Mapped[str] = mapped_column(Text, nullable=False)
    trained_until: Mapped[Optional[str]] = mapped_column(String(10))
    metrics_json: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    notes: Mapped[Optional[str]] = mapped_column(Text)
    registered_at: Mapped[str] = mapped_column(String(40), nullable=False)


_TRIGGERS = (
    "CREATE TRIGGER IF NOT EXISTS trg_fmr_no_update BEFORE UPDATE ON forecast_model_registry "
    "BEGIN SELECT RAISE(ABORT, 'forecast_model_registry is append-only'); END",
    "CREATE TRIGGER IF NOT EXISTS trg_fmr_no_delete BEFORE DELETE ON forecast_model_registry "
    "BEGIN SELECT RAISE(ABORT, 'forecast_model_registry is append-only'); END",
)


@event.listens_for(ForecastModelRow.__table__, "after_create")
def _after_create(target, connection, **kw):
    for ddl in _TRIGGERS:
        connection.execute(text(ddl))


def ensure_tables(bind) -> None:
    ForecastModelRow.__table__.create(bind=bind, checkfirst=True)
    with bind.begin() as c:
        for ddl in _TRIGGERS:
            c.execute(text(ddl))


def _now() -> str:
    return dt.datetime.now(IST).isoformat(timespec="seconds")


def register_model(db: Session, *, model_id: str, version: int, config_hash: str, kind: str, target: str,
                   config: dict, status: str, metrics: dict, trained_until: Optional[dt.date] = None,
                   notes: Optional[str] = None) -> ForecastModelRow:
    if status not in STATUSES:
        raise ValueError(f"status must be one of {STATUSES}")
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}")
    row = ForecastModelRow(model_id=model_id, version=version, config_hash=config_hash, kind=kind, target=target,
                           config_json=json.dumps(config, sort_keys=True), status=status,
                           trained_until=trained_until.isoformat() if trained_until else None,
                           metrics_json=json.dumps(metrics, sort_keys=True, default=str), notes=notes,
                           registered_at=_now())
    db.add(row)
    db.flush()
    return row


def latest(db: Session, model_id: str, version: int, config_hash: Optional[str] = None) -> Optional[ForecastModelRow]:
    q = db.query(ForecastModelRow).filter(ForecastModelRow.model_id == model_id, ForecastModelRow.version == version)
    if config_hash is not None:
        q = q.filter(ForecastModelRow.config_hash == config_hash)
    return q.order_by(ForecastModelRow.id.desc()).first()


def identity_hash_of(config: dict) -> str:
    """The config hash WITHOUT the research_db provenance block (path, build
    time, row counts of the DB the evaluation ran on): the model's identity.
    This is the pre-registered authorisation matching rule (amendment A1 §4,
    recorded in every config as `authorisation_matching`); the provenance
    stays in the row, it just does not decide the match."""
    from .s7_contracts import config_hash
    c = dict(config)
    c["research_db"] = {}
    return config_hash(c)


def latest_matching(db: Optional[Session], model_id: str, version: int, identity_hash: str) -> Optional[ForecastModelRow]:
    """The latest row of (model_id, version) whose identity (config minus
    research_db) equals `identity_hash`; None without a db / table / match."""
    if db is None:
        return None
    try:
        rows = (db.query(ForecastModelRow).filter(ForecastModelRow.model_id == model_id,
                                                  ForecastModelRow.version == version)
                .order_by(ForecastModelRow.id.desc()).all())
    except Exception as exc:                                  # table absent on an old DB
        log.debug("forecast_model_registry unreadable: %s", exc)
        try:
            db.rollback()
        except Exception:                                     # pragma: no cover - defensive
            pass
        return None
    for row in rows:
        try:
            cfg = json.loads(row.config_json)
        except (TypeError, ValueError):
            continue
        if isinstance(cfg, dict) and identity_hash_of(cfg) == identity_hash:
            return row
    return None


# ── authorisation of a point forecast ─────────────────────────────────────────

@dataclass(frozen=True)
class Authorisation:
    authorised: bool
    reason: str
    n_oos_before: int = 0
    registry_id: Optional[int] = None


def authorise_point_forecast(row: Optional[ForecastModelRow], decision_date: dt.date,
                             min_oos_obs: int) -> Authorisation:
    if row is None:
        return Authorisation(False, "no OOS evaluation registered for this model/config (forecast not authorised)")
    if row.status != "OOS_EVALUATED":
        return Authorisation(False, f"registry status {row.status}: not authorised", registry_id=row.id)
    ends = sorted(json.loads(row.metrics_json).get("authorisation", {}).get("target_end_dates", []))
    n = bisect.bisect_left(ends, decision_date.isoformat())        # strictly before D
    if n < min_oos_obs:
        return Authorisation(False, f"only {n} OOS-scored forecasts with targets ending before {decision_date} "
                                    f"(need {min_oos_obs}): RV forecast not yet authorised", n, row.id)
    return Authorisation(True, f"{n} OOS-scored forecasts before {decision_date} (registry #{row.id})", n, row.id)


# ── S7 interfaces ─────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class ProbabilityResult:
    model_id: str
    version: int
    value: Optional[float]
    calibrated: bool
    as_of: Optional[dt.datetime]
    reason: str

    @property
    def model_ref(self) -> str:
        return f"{self.model_id}@v{self.version}"


def _criteria_failed(row: ForecastModelRow) -> list[str]:
    try:
        return [c["name"] for c in json.loads(row.metrics_json).get("criteria", []) if c.get("passed") is False]
    except (TypeError, ValueError, AttributeError):
        return []


class _UnbuiltModel:
    """Base adapter.  Without a CALIBRATED registry row every method that the
    gates read returns "unavailable" with a specific reason."""
    model_id = "UNSET"
    version = 1
    target = ""
    why = ""
    kind = "probability"
    contract = None                     # (model_id, version) tuple of s7_contracts

    def __init__(self, db: Optional[Session] = None):
        self.db = db
        self._built = None
        self._built_error: Optional[str] = None

    # legacy S4 surface ---------------------------------------------------------
    def registry_row(self) -> Optional[ForecastModelRow]:
        return latest(self.db, self.model_id, self.version) if self.db is not None else None

    def predict(self, *args, **kwargs) -> ProbabilityResult:
        row = self.registry_row()
        st = row.status if row is not None else "not registered"
        return ProbabilityResult(self.model_id, self.version, None, False, None,
                                 f"{self.model_id} v{self.version} unavailable ({st}): {self.why}")

    def registry_entry(self) -> dict:
        return dict(model_id=self.model_id, version=self.version, config_hash="none", kind="probability",
                    target=self.target, config={}, status="NOT_BUILT",
                    metrics={"calibration": None, "reason": self.why})

    # S7 surface ----------------------------------------------------------------
    def _build(self):                                        # subclass: construct the built model
        raise NotImplementedError

    def built(self):
        """The built model (lazily constructed; a construction failure is
        remembered and reported as the unavailable reason)."""
        if self._built is None and self._built_error is None:
            try:
                self._built = self._build()
            except Exception as exc:                          # never raise into a gate / job
                self._built_error = f"{type(exc).__name__}: {exc}"
                log.warning("%s: built model unavailable: %s", self.model_id, self._built_error)
        return self._built

    def identity_hash(self, data=None) -> Optional[str]:
        """Identity (config hash minus research_db) of the built model; None
        when the model cannot be constructed."""
        raise NotImplementedError

    def matching_row(self, data=None, db: Optional[Session] = None) -> Optional[ForecastModelRow]:
        ident = self.identity_hash(data)
        if ident is None:
            return None
        return latest_matching(db if db is not None else self.db, self.model_id, self.version, ident)

    def authorisation(self, decision_date: dt.date, data=None, db: Optional[Session] = None):
        """(matching row or None, s7_contracts.Authorisation)."""
        from .s7_contracts import authorise_calibrated
        row = self.matching_row(data, db)
        return row, authorise_calibrated(row, decision_date)

    def _legacy_unavailable(self, as_of: Optional[dt.datetime] = None):
        from .s7_contracts import unavailable
        r = self.predict()
        return unavailable(self.contract, "none", r.reason, as_of, ev=(self.kind == "point_forecast"))

    def _not_calibrated(self, row: ForecastModelRow, auth, as_of: Optional[dt.datetime], features_through=None):
        from .s7_contracts import unavailable
        failed = _criteria_failed(row)
        why = auth.reason
        if row.status == "REJECTED" and failed:
            why += f" (registry #{row.id}; failed pre-registered criteria: {', '.join(failed)})"
        elif auth.registry_id is None:
            why += f" (registry #{row.id})"
        return unavailable(self.contract, row.config_hash, f"{self.model_id} v{self.version}: {why}", as_of,
                           features_through, ev=(self.kind == "point_forecast"))

    def status_summary(self, decision_date: Optional[dt.date] = None, data=None, db: Optional[Session] = None) -> dict:
        """Registry status, key metrics and today's authorisation (for /api/rules/models)."""
        from .s7_contracts import AUTHORISATION_MATCHING, PREREG_SHA256
        out: dict[str, Any] = {"model_id": self.model_id, "version": self.version, "kind": self.kind,
                               "target": self.target, "built_model_error": self._built_error,
                               "identity_rule": AUTHORISATION_MATCHING}
        try:
            row = self.matching_row(data, db)
        except Exception as exc:                              # pragma: no cover - defensive
            row = None
            out["lookup_error"] = f"{type(exc).__name__}: {exc}"
        out["built_model_error"] = self._built_error
        if row is None:
            legacy = self.registry_row() if (db or self.db) is not None else None
            out.update(registered=False, status=(legacy.status if legacy is not None else "not registered"),
                       reason=self.predict().reason, model_ref=f"{self.model_id}@v{self.version}")
            return out
        cfg = json.loads(row.config_json)
        met = json.loads(row.metrics_json)
        ov = met.get("overall") or {}
        keys = ("n", "base_rate", "brier", "reference_brier", "bss", "log_loss", "log_loss_skill", "ece", "mce",
                "mean_ev_inr_per_lot", "mean_touch_freq", "mean_touched", "touch_bss", "skipped")
        summary = {k: ov.get(k) for k in keys if k in ov}
        for k in ("pit_ks", "coverage90"):
            if isinstance(ov.get(k), dict):
                summary[k] = ov[k]
        auth = None
        if decision_date is not None:
            from .s7_contracts import authorise_calibrated
            a = authorise_calibrated(row, decision_date)
            auth = {"decision_date": decision_date.isoformat(), "authorised": a.authorised, "reason": a.reason,
                    "n_oos_before": a.n_oos_before}
        out.update(registered=True, registry_id=row.id, status=row.status, config_hash=row.config_hash,
                   model_ref=f"{self.model_id}@v{self.version}#{row.config_hash[:12]}",
                   prereg_sha256=cfg.get("prereg_sha256"), prereg_frozen=(cfg.get("prereg_sha256") == PREREG_SHA256),
                   prereg_path=cfg.get("prereg_path"), trained_until=row.trained_until,
                   registered_at=row.registered_at, kind=row.kind, target=row.target, notes=row.notes,
                   criteria=met.get("criteria", []), failed_criteria=_criteria_failed(row),
                   n_oos=len(met.get("authorisation", {}).get("target_end_dates", [])),
                   metrics=summary, research_db=cfg.get("research_db", {}).get("path"),
                   authorisation=auth)
        return out


class StressTransitionModel(_UnbuiltModel):
    """STRESS_TRANSITION_3S_V1 adapter.  The legacy reason (`why`) names the A6
    label's approval state from rules/approvals.py (code, not hashed) FOR THE
    EVALUATED RULE VERSION(S): pass `rule_version` or the provider's `template`;
    with neither, the highest registered version is checked and named.
    Approval of the label does not make the gate available: only a CALIBRATED
    registry row of the built model (forecast/stress.py) does."""
    model_id = "STRESS_TRANSITION_3S_V1"
    target = "P(stress event within the next 3 sessions) — A6 definition (template.stress_event)"

    def __init__(self, db: Optional[Session] = None, *, rule_version=None, template=None):
        super().__init__(db)
        self.rule_version, self.template = rule_version, template

    @property
    def contract(self):                                       # type: ignore[override]
        from .s7_contracts import MODEL_STRESS
        return MODEL_STRESS

    @property
    def why(self) -> str:                                     # type: ignore[override]
        try:
            from backend.rules import approvals as AP
            info = AP.resolve_info("A6", rule_version=self.rule_version, template=self.template)
        except Exception as exc:                              # pragma: no cover - defensive
            info = {"approval_status": f"unknown ({type(exc).__name__})", "checked_in": [], "stale_reasons": []}
        st = info["approval_status"]
        where = ", ".join(info.get("checked_in") or []) or "no registered rule version"
        if st == "APPROVED":
            label = (f"the A6 stress label (as defined in {where}) is APPROVED by the user (2026-11-12, "
                     "rules/definitions/approvals.toml) and labelled on stored history "
                     "(scripts/label_stress_episodes.py, docs/STRESS_EPISODES.md), but no model has been built or "
                     "calibrated on it")
        elif st == "STALE":
            reasons = "; ".join(info.get("stale_reasons") or []) or "approval record does not match"
            label = f"the A6 approval is STALE for {where} ({reasons})"
        else:
            label = (f"the A6 stress label (as defined in {where}) is not approved "
                     "(DRAFT_PENDING_USER_APPROVAL)")
        return f"no calibrated stress-transition model (S7); {label}"

    def _build(self):
        from .stress import StressTransitionV1
        # The built model's A6 parameters are the PAPER rule version's
        # template.stress_event (identical in every version so far); a template
        # with other parameters is refused in forecast() (never silently used).
        return StressTransitionV1.from_rules(None)

    def identity_hash(self, data=None) -> Optional[str]:
        m = self.built()
        return m.identity_hash if m is not None else None

    def forecast(self, data, session_date: dt.date, as_of: dt.datetime, *, template=None, decision_reading=None,
                 db: Optional[Session] = None):
        """P(A6 stress within 3 sessions) at `as_of` (decision instant or 15-min
        reading; features through pit_cut(as_of) = D−1 for a 15:00 decision,
        D for a mark after the close), deployed refit at `session_date`."""
        from .s7_contracts import unavailable
        from .stress_labels import StressParams
        row = self.matching_row(data, db)
        if row is None:
            return self._legacy_unavailable(as_of)
        from .s7_contracts import authorise_calibrated
        auth = authorise_calibrated(row, session_date)
        if row.status != "CALIBRATED":
            return self._not_calibrated(row, auth, as_of)
        m = self.built()
        tpl = template if template is not None else self.template
        try:
            if tpl is not None and StressParams.from_definition(tpl.stress_event) != m.params:
                return unavailable(self.contract, row.config_hash,
                                   f"{self.model_id}: the evaluated template's A6 parameters differ from the "
                                   f"registered model's ({m.params}); not used", as_of)
            feats = m.builder.build(data, as_of, session_date)
            art = m.fit(data, session_date)
            return m.predict(art, feats, as_of, authorisation=auth, registry_hash=row.config_hash,
                             decision_reading=decision_reading)
        except Exception as exc:
            log.warning("%s forecast failed at %s: %s", self.model_id, as_of, exc)
            return unavailable(self.contract, row.config_hash, f"{self.model_id}: {type(exc).__name__}: {exc}", as_of)


class TouchProbabilityModel(_UnbuiltModel):
    model_id = "SHORT_STRIKE_TOUCH_V1"
    target = "P(spot touches either short strike before the time exit)"
    why = "no calibrated touch-probability model (S7)"

    @property
    def contract(self):                                       # type: ignore[override]
        from .s7_contracts import MODEL_TOUCH
        return MODEL_TOUCH

    def _build(self):
        from .touch import TouchModel
        return TouchModel()

    def identity_hash(self, data=None) -> Optional[str]:
        m = self.built()
        if m is None or data is None:
            return None
        try:
            return identity_hash_of(m.registry_config(data))
        except Exception as exc:                              # e.g. no session on/after 2023 in the series
            self._built_error = f"{type(exc).__name__}: {exc}"
            return None

    def artefact(self, data, cut_session: dt.date):
        """The deployed recalibration fit at `cut_session` (memoised by the built
        model); raises when the structure-sample cache is absent (never built on
        the fly inside a gate / job: scripts/s7_structure_sample.py builds it)."""
        from .s7_data import read_cache
        m = self.built()
        if m is None:
            raise RuntimeError(self._built_error or "touch model unavailable")
        if not read_cache(data, m.rv):
            raise LookupError("structure-sample cache (table s7_structure_sample) absent or empty for the current "
                              "selection rules: run `python -m scripts.s7_structure_sample --db <db>` "
                              "(scripts/s7_register_models.py writes it)")
        return m.fit(data, cut_session)

    def forecast(self, data, session_date: dt.date, as_of: dt.datetime, *, spot, short_put, short_call, sigma_fc,
                 expiry: Optional[dt.date] = None, sessions=None, time_exit_session: Optional[dt.date] = None,
                 db: Optional[Session] = None):
        """P(touch of either short strike before the time exit) at `as_of`."""
        from .s7_contracts import authorise_calibrated, unavailable
        from .s7_data import time_exit_session as _E
        row = self.matching_row(data, db)
        if row is None:
            return self._legacy_unavailable(as_of)
        auth = authorise_calibrated(row, session_date)
        if row.status != "CALIBRATED":
            return self._not_calibrated(row, auth, as_of)
        m = self.built()
        try:
            E = time_exit_session
            if E is None:
                if expiry is None or sessions is None:
                    return unavailable(self.contract, row.config_hash,
                                       f"{self.model_id}: no expiry / session list for the time-exit session", as_of)
                E, why = _E(expiry, sessions)
                if E is None:
                    return unavailable(self.contract, row.config_hash, f"{self.model_id}: {why}", as_of)
            feats = m.features.build(data, as_of, session_date, sigma_fc=sigma_fc)
            art = self.artefact(data, session_date)
            return m.predict(art, feats, as_of, spot=spot, short_put=short_put, short_call=short_call,
                             sigma_fc=sigma_fc, time_exit_session=E, sessions=sessions, authorisation=auth)
        except Exception as exc:
            log.warning("%s forecast failed at %s: %s", self.model_id, as_of, exc)
            return unavailable(self.contract, row.config_hash, f"{self.model_id}: {type(exc).__name__}: {exc}", as_of)


class ExpectedValueModel(_UnbuiltModel):
    model_id = "NET_EV_PATH_V1"
    target = "expected net P&L per lot after costs to the planned exit"
    why = "no path model for the option prices (S7); EV cannot be computed without calibrated stress/touch inputs"
    kind = "point_forecast"

    @property
    def contract(self):                                       # type: ignore[override]
        from .s7_contracts import MODEL_EV
        return MODEL_EV

    def _build(self):
        from .ev_path import EVPathModel
        return EVPathModel()

    def identity_hash(self, data=None) -> Optional[str]:
        m = self.built()
        if m is None:
            return None
        try:
            return identity_hash_of(m.config())
        except Exception as exc:                              # pragma: no cover - defensive
            self._built_error = f"{type(exc).__name__}: {exc}"
            return None

    def forecast(self, data, inputs, *, touch_artefact=None, db: Optional[Session] = None):
        """Net EV per lot after costs for `inputs` (s7_contracts.EVInputs: the
        selected candidate's legs, gross credit, lots = 1, dated costs, the
        AVAILABLE stress probability).  The touch recalibration layer comes
        from `touch_artefact` (the CALIBRATED touch model's deployed fit at D)."""
        from .s7_contracts import authorise_calibrated, unavailable
        import dataclasses
        as_of = getattr(inputs, "decision_ts", None)
        row = self.matching_row(data, db)
        if row is None:
            return self._legacy_unavailable(as_of)
        auth = authorise_calibrated(row, inputs.session_date)
        if row.status != "CALIBRATED":
            return self._not_calibrated(row, auth, as_of)
        m = self.built()
        try:
            if touch_artefact is not None and inputs.touch_artefact is None:
                inputs = dataclasses.replace(inputs, touch_artefact=touch_artefact)
            res = m.predict(inputs, data, calibrated=auth.authorised, authorisation_reason=auth.reason)
            # the row's hash (with its provenance) is the reference recorded on the gate metric
            return dataclasses.replace(res, config_hash=row.config_hash)
        except Exception as exc:
            log.warning("%s forecast failed at %s: %s", self.model_id, as_of, exc)
            return unavailable(self.contract, row.config_hash, f"{self.model_id}: {type(exc).__name__}: {exc}", as_of,
                               ev=True)


UNBUILT_MODELS = (StressTransitionModel, TouchProbabilityModel, ExpectedValueModel)
S7_MODELS = UNBUILT_MODELS

__all__ = ["ForecastModelRow", "register_model", "latest", "latest_matching", "identity_hash_of", "ensure_tables",
           "authorise_point_forecast", "Authorisation", "ProbabilityResult", "StressTransitionModel",
           "TouchProbabilityModel", "ExpectedValueModel", "UNBUILT_MODELS", "S7_MODELS", "STATUSES"]
