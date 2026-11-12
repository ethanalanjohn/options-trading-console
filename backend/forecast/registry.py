"""
forecast/registry.py — the forecast-model registry and the S7 model interfaces (step S4).

Table `forecast_model_registry` (NEW, additive, append-only):
  one row per (model_id, version, config_hash, registered_at): kind
  (point_forecast | probability), target, config, trained_until, the
  calibration / OOS metrics, and a status:

    NOT_BUILT       interface only; the gate is unavailable (stress, touch, EV)
    OOS_EVALUATED   a point forecast with a stored out-of-sample evaluation
                    (RV); may authorise the IV-premium gate, see below
    CALIBRATED      a probability model whose calibration passed (S7; none yet)
    REJECTED        evaluated and not fit for use

  Rows are never updated: a re-evaluation appends a new row and the latest row
  of (model_id, version, config_hash) is the current one.

Authorisation of the RV point forecast for decision D (rules/gate_inputs.py):
the latest OOS_EVALUATED row of the exact (model_id, version, config_hash) must
hold ≥ `min_oos_obs_before_decision` OOS forecasts whose target window ENDED
before D.  An evaluation built later than D is used only through those earlier
rows, so a 2022 decision is not authorised by 2026 forecasts (the stored dates
are `metrics.authorisation.target_end_dates`).

Stress-transition (3 sessions), short-strike touch probability and net EV need
calibrated models (S7).  The classes below are the interface; until a model is
built and CALIBRATED in the registry they return an unavailable result with
the specific reason, which rules/gate_inputs.py turns into
REJECTED_FORECAST_UNAVAILABLE.
"""
from __future__ import annotations

import bisect
import datetime as dt
import json
from dataclasses import dataclass
from typing import Optional

import pytz
from sqlalchemy import CheckConstraint, Index, Integer, String, Text, event, text
from sqlalchemy.orm import Mapped, Session, mapped_column

from backend.db.models import Base

IST = pytz.timezone("Asia/Kolkata")
STATUSES = ("NOT_BUILT", "OOS_EVALUATED", "CALIBRATED", "REJECTED")
KINDS = ("point_forecast", "probability")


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


# ── S7 interfaces (unavailable until built and calibrated) ────────────────────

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


class _UnbuiltModel:
    model_id = "UNSET"
    version = 1
    target = ""
    why = ""

    def __init__(self, db: Optional[Session] = None):
        self.db = db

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


class StressTransitionModel(_UnbuiltModel):
    """Still UNAVAILABLE: no calibrated model is registered (S7 not built).  The
    reason names the A6 label's approval state from rules/approvals.py (code,
    not hashed) FOR THE EVALUATED RULE VERSION(S): pass `rule_version` or the
    provider's `template`; with neither, the highest registered version is
    checked and named.  Approval of the label does not make the gate available."""
    model_id = "STRESS_TRANSITION_3S_V1"
    target = "P(stress event within the next 3 sessions) — A6 definition (template.stress_event)"

    def __init__(self, db: Optional[Session] = None, *, rule_version=None, template=None):
        super().__init__(db)
        self.rule_version, self.template = rule_version, template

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


class TouchProbabilityModel(_UnbuiltModel):
    model_id = "SHORT_STRIKE_TOUCH_V1"
    target = "P(spot touches either short strike before the time exit)"
    why = "no calibrated touch-probability model (S7)"


class ExpectedValueModel(_UnbuiltModel):
    model_id = "NET_EV_PATH_V1"
    target = "expected net P&L per lot after costs to the planned exit"
    why = "no path model for the option prices (S7); EV cannot be computed without calibrated stress/touch inputs"


UNBUILT_MODELS = (StressTransitionModel, TouchProbabilityModel, ExpectedValueModel)

__all__ = ["ForecastModelRow", "register_model", "latest", "ensure_tables", "authorise_point_forecast",
           "Authorisation", "ProbabilityResult", "StressTransitionModel", "TouchProbabilityModel",
           "ExpectedValueModel", "UNBUILT_MODELS", "STATUSES"]
