"""
rules/store.py — the immutable rule-version store and the decision-log writer.

register(db, rv)
    * (rule_id, version) not stored yet  → INSERT, returns the row;
    * stored with the SAME content_hash  → no-op, returns the existing row;
    * stored with a DIFFERENT hash       → RuleVersionConflict.  A changed
      definition must bump the version; the stored row is never touched.
register_all(db)
    registers every version in rules/registry.py, then links each older
    version of a rule_id to the next one through `superseded_by` (the only
    column that may ever be written after insert; triggers enforce it).
record_evaluation(db, rv, result, mode=…, experiment_id=…)
    appends one rule_evaluation row from an evaluate.EvaluationResult.  The
    rule version must be registered (FK on content_hash).  A second row for
    the same (rule_id, version, mode, experiment_id, session_date) raises
    IntegrityError from the unique index.
"""
from __future__ import annotations

import datetime as dt
import json
from typing import Iterable, Optional

import pytz
from sqlalchemy import inspect
from sqlalchemy.orm import Session

from .models import RuleEvaluationRow, RuleVersionRow
from .schema import RuleVersion
from .status import MODES, is_valid_status

IST = pytz.timezone("Asia/Kolkata")


class RuleVersionConflict(RuntimeError):
    """A definition changed without a version bump."""


def _now_iso() -> str:
    return dt.datetime.now(IST).isoformat(timespec="seconds")


def get_row(db: Session, rule_id: str, version: int) -> Optional[RuleVersionRow]:
    return (db.query(RuleVersionRow)
            .filter(RuleVersionRow.rule_id == rule_id, RuleVersionRow.version == version)
            .one_or_none())


def register(db: Session, rv: RuleVersion) -> RuleVersionRow:
    existing = get_row(db, rv.rule_id, rv.version)
    h = rv.content_hash
    if existing is not None:
        if existing.content_hash == h:
            return existing                               # unchanged: no-op
        raise RuleVersionConflict(
            f"{rv.rule_id} v{rv.version} is already registered with hash "
            f"{existing.content_hash[:12]}…; the definition now hashes to {h[:12]}…. "
            f"Registered versions are immutable — add version {rv.version + 1} instead.")
    row = RuleVersionRow(
        rule_id=rv.rule_id, version=rv.version, content_hash=h, canonical_json=rv.canonical_json,
        kind=rv.kind, ablation_of=rv.ablation_of, template_hash=rv.template_hash,
        created_at=rv.created_at, registered_at=_now_iso(), superseded_by=None,
    )
    db.add(row)
    db.flush()
    return row


def _link_supersession(db: Session, rule_ids: Iterable[str]) -> int:
    n = 0
    for rid in set(rule_ids):
        rows = (db.query(RuleVersionRow).filter(RuleVersionRow.rule_id == rid)
                .order_by(RuleVersionRow.version.asc()).all())
        for older, newer in zip(rows, rows[1:]):
            if older.superseded_by is None:
                older.superseded_by = newer.content_hash
                n += 1
    db.flush()
    return n


def register_all(db: Session, versions: Optional[Iterable[RuleVersion]] = None) -> dict:
    """Register every rule version (idempotent).  Returns counts."""
    from .registry import RULE_VERSIONS
    versions = list(RULE_VERSIONS if versions is None else versions)
    before = db.query(RuleVersionRow).count()
    for rv in versions:
        register(db, rv)
    linked = _link_supersession(db, (rv.rule_id for rv in versions))
    after = db.query(RuleVersionRow).count()
    return {"definitions": len(versions), "inserted": after - before, "superseded_linked": linked}


def register_research(db: Session, versions: Optional[Iterable[RuleVersion]] = None) -> dict:
    """Register the DAILYRESEARCH family (NEW rule_ids, version 1) through the
    same immutable store path.  Not part of register_all()'s default set, so
    the app's startup registration and the primaries are unaffected."""
    from .registry import RESEARCH_VERSIONS
    vs = list(RESEARCH_VERSIONS if versions is None else versions)
    bad = [v.rule_id for v in vs if v.research is None]
    if bad:
        raise ValueError(f"register_research: not research versions: {bad}")
    return register_all(db, vs)


def tables_present(db: Session) -> bool:
    names = set(inspect(db.get_bind()).get_table_names())
    return {"rule_version", "rule_evaluation"} <= names


def registered_rows(db: Session) -> dict[str, RuleVersionRow]:
    return {r.content_hash: r for r in db.query(RuleVersionRow).all()}


def record_evaluation(db: Session, rv: RuleVersion, result, *, mode: str,
                      experiment_id: Optional[str] = None) -> RuleEvaluationRow:
    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}, got {mode!r}")
    status = str(result.status)
    if not is_valid_status(status):
        raise ValueError(f"unknown status {status!r}")
    if get_row(db, rv.rule_id, rv.version) is None:
        raise RuleVersionConflict(f"{rv.rule_id} v{rv.version} is not registered")
    got = (getattr(result, "rule_id", None), getattr(result, "version", None),
           getattr(result, "content_hash", None))
    if got != (rv.rule_id, rv.version, rv.content_hash):
        raise ValueError(f"evaluation result belongs to {got[0]} v{got[1]} ({str(got[2])[:12]}…), "
                         f"not {rv.rule_id} v{rv.version} ({rv.content_hash[:12]}…): refusing to log it")
    d = result.to_record()
    row = RuleEvaluationRow(
        rule_id=rv.rule_id, version=rv.version, content_hash=rv.content_hash,
        mode=mode, experiment_id=experiment_id, created_at=_now_iso(), **d,
    )
    db.add(row)
    db.flush()
    return row


def evaluation_payload(row: RuleEvaluationRow) -> dict:
    return {
        "id": row.id, "rule_id": row.rule_id, "version": row.version,
        "content_hash": row.content_hash, "mode": row.mode, "experiment_id": row.experiment_id,
        "session_date": row.session_date, "decision_ts_ist": row.decision_ts_ist,
        "data_ts_ist": row.data_ts_ist, "data_tier": row.data_tier, "status": row.status,
        "first_failed_gate": row.first_failed_gate,
        "reasons": json.loads(row.reasons_json), "metrics": json.loads(row.metrics_json),
    }
