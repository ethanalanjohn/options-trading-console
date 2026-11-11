"""
rules/models.py — the V1 rule store and decision-log tables (all NEW tables).

Additive only.  These tables are declared on the app's `Base`, so
`create_all_tables()` (db/session.py, which imports this module) creates them
on an existing live SQLite file without touching any existing table:
`create_all` only issues CREATE TABLE for tables that are missing.  No column
is added to an old table and nothing is dropped.

  rule_version     one row per registered rule version.  Immutable: SQLite
                   triggers refuse DELETE and any UPDATE except setting
                   `superseded_by` once (NULL → hash).
  rule_evaluation  the decision log: one row per (rule_id, version, mode,
                   experiment_id, session_date).  Append-only (triggers refuse
                   UPDATE / DELETE).  The UNIQUE key is an expression index on
                   COALESCE(experiment_id, '') because SQLite treats NULLs as
                   distinct in a plain UNIQUE constraint, which would let two
                   paper-mode rows (experiment_id NULL) exist for one session.
  shadow_position  the per-variant paper ledger (A11), separate from the
                   legacy `position` table.  A partial unique index allows at
                   most ONE open position per (rule_id, version, mode,
                   experiment).
  shadow_mark      path marks of a shadow position (15-min liquidation marks).
"""
from __future__ import annotations

from typing import Optional

from sqlalchemy import (
    CheckConstraint, DDL, Float, ForeignKey, Index, Integer, String, Text,
    UniqueConstraint, event, func, text,
)
from sqlalchemy.orm import Mapped, mapped_column

from backend.db.models import Base
from .status import MODES

_MODE_CHECK = "mode IN (" + ", ".join(f"'{m}'" for m in MODES) + ")"


class RuleVersionRow(Base):
    __tablename__ = "rule_version"
    __table_args__ = (
        UniqueConstraint("rule_id", "version", name="uq_rule_version_id_version"),
        UniqueConstraint("content_hash", name="uq_rule_version_hash"),
        CheckConstraint("kind IN ('primary', 'ablation')", name="ck_rule_version_kind"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    rule_id: Mapped[str] = mapped_column(String(80), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    canonical_json: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(String(10), nullable=False)
    ablation_of: Mapped[Optional[str]] = mapped_column(String(80))
    template_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[str] = mapped_column(String(30), nullable=False)      # definition date
    registered_at: Mapped[str] = mapped_column(String(40), nullable=False)   # wall-clock IST
    superseded_by: Mapped[Optional[str]] = mapped_column(String(64))         # content_hash of the next version


class RuleEvaluationRow(Base):
    __tablename__ = "rule_evaluation"
    __table_args__ = (
        Index("uq_rule_evaluation_key", "rule_id", "version", "mode",
              func.coalesce(text("experiment_id"), ""), "session_date", unique=True),
        Index("ix_rule_evaluation_session", "session_date"),
        CheckConstraint(_MODE_CHECK, name="ck_rule_evaluation_mode"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    rule_id: Mapped[str] = mapped_column(String(80), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    content_hash: Mapped[str] = mapped_column(
        String(64), ForeignKey("rule_version.content_hash"), nullable=False)
    mode: Mapped[str] = mapped_column(String(12), nullable=False)
    experiment_id: Mapped[Optional[str]] = mapped_column(String(80))
    session_date: Mapped[str] = mapped_column(String(10), nullable=False)
    decision_ts_ist: Mapped[str] = mapped_column(String(40), nullable=False)
    data_ts_ist: Mapped[Optional[str]] = mapped_column(String(40))
    data_tier: Mapped[Optional[str]] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(40), nullable=False)
    first_failed_gate: Mapped[Optional[str]] = mapped_column(String(40))
    reasons_json: Mapped[str] = mapped_column(Text, nullable=False)
    metrics_json: Mapped[str] = mapped_column(Text, nullable=False)
    selected_expiry: Mapped[Optional[str]] = mapped_column(String(10))
    selected_dte: Mapped[Optional[int]] = mapped_column(Integer)
    short_put_strike: Mapped[Optional[float]] = mapped_column(Float)
    short_call_strike: Mapped[Optional[float]] = mapped_column(Float)
    long_put_strike: Mapped[Optional[float]] = mapped_column(Float)
    long_call_strike: Mapped[Optional[float]] = mapped_column(Float)
    wing_target_pts: Mapped[Optional[float]] = mapped_column(Float)
    wing_put_actual_pts: Mapped[Optional[float]] = mapped_column(Float)
    wing_call_actual_pts: Mapped[Optional[float]] = mapped_column(Float)
    lots: Mapped[Optional[int]] = mapped_column(Integer)
    candidate_legs_json: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False)


class ShadowPositionRow(Base):
    __tablename__ = "shadow_position"
    __table_args__ = (
        Index("uq_shadow_position_one_open", "rule_id", "version", "mode",
              func.coalesce(text("experiment_id"), ""), unique=True,
              sqlite_where=text("status = 'open'")),
        Index("ix_shadow_position_rule", "rule_id", "version", "mode"),
        CheckConstraint(_MODE_CHECK, name="ck_shadow_position_mode"),
        CheckConstraint("status IN ('open', 'closed', 'unresolved')", name="ck_shadow_position_status"),
        CheckConstraint("lots >= 1", name="ck_shadow_position_lots"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    rule_id: Mapped[str] = mapped_column(String(80), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    content_hash: Mapped[str] = mapped_column(
        String(64), ForeignKey("rule_version.content_hash"), nullable=False)
    mode: Mapped[str] = mapped_column(String(12), nullable=False)
    experiment_id: Mapped[Optional[str]] = mapped_column(String(80))
    entry_evaluation_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("rule_evaluation.id"), nullable=False)
    symbol: Mapped[str] = mapped_column(String(20), nullable=False)
    expiry: Mapped[str] = mapped_column(String(10), nullable=False)
    legs_json: Mapped[str] = mapped_column(Text, nullable=False)
    lots: Mapped[int] = mapped_column(Integer, nullable=False)
    lot_size: Mapped[int] = mapped_column(Integer, nullable=False)
    entry_ts_ist: Mapped[str] = mapped_column(String(40), nullable=False)
    entry_credit_gross_pts: Mapped[float] = mapped_column(Float, nullable=False)   # per unit
    entry_credit_net_inr: Mapped[float] = mapped_column(Float, nullable=False)     # after entry costs
    entry_costs_inr: Mapped[float] = mapped_column(Float, nullable=False)
    max_contractual_loss_inr: Mapped[float] = mapped_column(Float, nullable=False)
    status: Mapped[str] = mapped_column(String(12), nullable=False)
    exit_ts_ist: Mapped[Optional[str]] = mapped_column(String(40))
    exit_reason: Mapped[Optional[str]] = mapped_column(String(40))
    exit_debit_pts: Mapped[Optional[float]] = mapped_column(Float)
    exit_costs_inr: Mapped[Optional[float]] = mapped_column(Float)
    net_pnl_inr: Mapped[Optional[float]] = mapped_column(Float)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False)


class ShadowMarkRow(Base):
    __tablename__ = "shadow_mark"
    __table_args__ = (
        UniqueConstraint("position_id", "ts_ist", name="uq_shadow_mark"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    position_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("shadow_position.id"), nullable=False)
    ts_ist: Mapped[str] = mapped_column(String(40), nullable=False)
    data_tier: Mapped[Optional[str]] = mapped_column(String(20))
    liquidation_debit_pts: Mapped[Optional[float]] = mapped_column(Float)
    mark_pnl_inr: Mapped[Optional[float]] = mapped_column(Float)
    stress_prob: Mapped[Optional[float]] = mapped_column(Float)
    touch_prob: Mapped[Optional[float]] = mapped_column(Float)
    emergency_consecutive: Mapped[Optional[int]] = mapped_column(Integer)
    detail_json: Mapped[Optional[str]] = mapped_column(Text)


RULE_TABLES = (RuleVersionRow.__table__, RuleEvaluationRow.__table__,
               ShadowPositionRow.__table__, ShadowMarkRow.__table__)


# ── immutability triggers (created together with the table, SQLite only) ─────
_RV_IMMUTABLE_COLS = ("id", "rule_id", "version", "content_hash", "canonical_json", "kind",
                      "ablation_of", "template_hash", "created_at", "registered_at")
_RV_TRIGGERS = [
    "CREATE TRIGGER IF NOT EXISTS trg_rule_version_no_delete BEFORE DELETE ON rule_version "
    "BEGIN SELECT RAISE(ABORT, 'rule_version rows are immutable (no DELETE)'); END",
    "CREATE TRIGGER IF NOT EXISTS trg_rule_version_no_update BEFORE UPDATE ON rule_version "
    "WHEN " + " OR ".join(f"NEW.{c} IS NOT OLD.{c}" for c in _RV_IMMUTABLE_COLS) +
    " OR (OLD.superseded_by IS NOT NULL AND NEW.superseded_by IS NOT OLD.superseded_by) "
    "BEGIN SELECT RAISE(ABORT, 'rule_version rows are immutable (only superseded_by may be set, once)'); END",
]
_EVAL_TRIGGERS = [
    "CREATE TRIGGER IF NOT EXISTS trg_rule_evaluation_no_delete BEFORE DELETE ON rule_evaluation "
    "BEGIN SELECT RAISE(ABORT, 'rule_evaluation is append-only (no DELETE)'); END",
    "CREATE TRIGGER IF NOT EXISTS trg_rule_evaluation_no_update BEFORE UPDATE ON rule_evaluation "
    "BEGIN SELECT RAISE(ABORT, 'rule_evaluation is append-only (no UPDATE)'); END",
]

for _sql in _RV_TRIGGERS:
    event.listen(RuleVersionRow.__table__, "after_create", DDL(_sql).execute_if(dialect="sqlite"))
for _sql in _EVAL_TRIGGERS:
    event.listen(RuleEvaluationRow.__table__, "after_create", DDL(_sql).execute_if(dialect="sqlite"))
