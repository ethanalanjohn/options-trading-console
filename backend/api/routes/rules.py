"""
api/routes/rules.py — read-only view of the registered trading-rule versions.

  GET /api/rules                 every rule version (primary + ablation) with
                                 content/template hashes, assumptions and its
                                 registration state in the rule_version table
  GET /api/rules/compare         side-by-side entry thresholds of the primary
                                 profiles (and, with include_ablations, the
                                 ablations), asserting template identity
  GET /api/rules/{rule_id}       the full definition (?version=N, default latest)

GET only.  Nothing here evaluates, sizes or trades; the definitions come from
backend/rules/definitions/*.toml via backend/rules/registry.py.
"""
from __future__ import annotations

import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from backend.db.session import get_db
from backend.rules import registry
from backend.rules.schema import EntryProfile, TOGGLEABLE_GATES, to_plain
from backend.rules.status import ALL_STATUSES, EXTENSION_STATUSES

router = APIRouter()
log = logging.getLogger(__name__)

# outcome of the startup registration (main.lifespan → register_at_startup)
STARTUP: dict = {"ran": False, "ok": None, "error": None, "result": None}


def register_at_startup(session_factory) -> dict:
    """Register every rule version; never raises (the error is reported on
    GET /api/rules instead — a conflicting definition is never written)."""
    from backend.rules.store import register_all
    STARTUP.update(ran=True)
    try:
        with session_factory() as db:
            res = register_all(db)
        STARTUP.update(ok=True, error=None, result=res)
        log.info("Rule versions registered: %s", res)
    except Exception as exc:                                  # conflict or DB problem
        STARTUP.update(ok=False, error=f"{type(exc).__name__}: {exc}", result=None)
        log.error("Rule version registration FAILED: %s", exc)
    return dict(STARTUP)


def _registered(db: Session) -> Optional[dict]:
    """content_hash → registration row fields; None if the table is absent."""
    try:
        from backend.rules.store import registered_rows, tables_present
        if not tables_present(db):
            return None
        return {h: {"registered_at": r.registered_at, "superseded_by": r.superseded_by,
                    "rule_id": r.rule_id, "version": r.version}
                for h, r in registered_rows(db).items()}
    except Exception as exc:                                  # pragma: no cover - defensive
        log.warning("rules: cannot read rule_version: %s", exc)
        return None


def _with_registration(summary: dict, reg: Optional[dict]) -> dict:
    row = (reg or {}).get(summary["content_hash"])
    summary["registered"] = row is not None
    summary["registered_at"] = row["registered_at"] if row else None
    summary["superseded_by"] = row["superseded_by"] if row else None
    return summary


@router.get("/rules")
def list_rules(db: Session = Depends(get_db)):
    reg = _registered(db)
    versions = []
    for rv in registry.RULE_VERSIONS:
        s = _with_registration(rv.summary(), reg)
        s["assumption_ids"] = [a.id for a in rv.assumptions]
        versions.append(s)
    first = registry.RULE_VERSIONS[0] if registry.RULE_VERSIONS else None
    return {
        "family": registry.FAMILY,
        "source": str(registry.IRON_CONDOR_V1_FILE.relative_to(registry.DEFINITIONS_DIR.parents[2])),
        "execution": "PAPER_ONLY",
        "validation_status": "NO VALIDATED STRATEGY YET",
        "statuses": list(ALL_STATUSES),
        "extension_statuses": sorted(s.value for s in EXTENSION_STATUSES),
        "toggleable_gates": list(TOGGLEABLE_GATES),
        "primary": [v["rule_id"] for v in versions if v["kind"] == "primary"],
        "ablation": [v["rule_id"] for v in versions if v["kind"] == "ablation"],
        "versions": versions,
        "assumptions": to_plain(first.assumptions) if first else [],
        "registry_table_present": reg is not None,
        "startup_registration": dict(STARTUP),
    }


@router.get("/rules/compare")
def compare_rules(version: int = Query(1, ge=1), include_ablations: bool = Query(False),
                  db: Session = Depends(get_db)):
    rows = registry.primary_rules(version) + (registry.ablation_rules(version) if include_ablations else [])
    if not rows:
        raise HTTPException(status_code=404, detail=f"no rule versions with version={version}")
    primaries = [r for r in rows if r.kind == "primary"]
    template_hashes = sorted({r.template_hash for r in rows})
    identical = len(template_hashes) == 1
    if not identical:                                         # registry load refuses this; defensive
        log.error("rules/compare: template hashes differ: %s", template_hashes)
    fields = list(EntryProfile.THRESHOLD_FIELDS) + ["enabled_gates"]
    table = []
    for f in fields:
        vals = {r.rule_id: to_plain(getattr(r.profile, f)) for r in rows}
        table.append({"field": f, "values": vals,
                      "differs": len({repr(v) for v in vals.values()}) > 1})
    reg = _registered(db)
    t = primaries[0].template if primaries else rows[0].template
    return {
        "version": version,
        "rule_ids": [r.rule_id for r in rows],
        "template_identical": identical,
        "template_hash": template_hashes[0] if identical else None,
        "template_hashes": template_hashes,
        "template_id": t.template_id,
        "comparators": to_plain(t.comparators),
        "thresholds": table,
        "rules": [_with_registration(r.summary(), reg) for r in rows],
        "note": "Profiles differ only in entry thresholds; exits, sizing, execution, DTE, strikes and "
                "wings are the shared template (identical hash). Ablations only switch entry gates off.",
    }


@router.get("/rules/{rule_id}")
def get_rule(rule_id: str, version: Optional[int] = Query(None, ge=1), db: Session = Depends(get_db)):
    rv = registry.get_rule(rule_id, version)
    if rv is None:
        raise HTTPException(status_code=404, detail=f"unknown rule {rule_id!r}"
                            + (f" version {version}" if version else ""))
    out = _with_registration(rv.full(), _registered(db))
    out["versions"] = [v.version for v in registry.versions_of(rule_id)]
    out["canonical_json"] = rv.canonical_json
    return out
