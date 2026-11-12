"""
api/routes/rules.py — read-only view of the registered trading-rule versions.

  GET /api/rules                 every rule version (primary + ablation) with
                                 content/template hashes, assumptions and its
                                 registration state in the rule_version table
  GET /api/rules/compare         side-by-side entry thresholds of the primary
                                 profiles of ONE version (?version=N, default
                                 the latest; and, with include_ablations, the
                                 ablations), asserting template identity, plus
                                 how that version's template differs from the
                                 previous version's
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


def _with_approvals(rv) -> list[dict]:
    """The rule version's assumptions (as hashed) plus each one's approval state
    from definitions/approvals.toml (NOT hashed; read-only — the hashed
    `status` field is reported unchanged)."""
    from backend.rules.approvals import approval_info
    out = []
    for a in rv.assumptions:
        d = to_plain(a)
        try:
            info = approval_info(a, rv.template.stress_event)
        except Exception as exc:                              # pragma: no cover - defensive
            log.warning("rules: cannot read approvals: %s", exc)
            info = {"approval_status": "UNKNOWN"}
        d["approval_status"] = info["approval_status"]
        if info["approval_status"] != "NONE":
            d["approval"] = {k: info.get(k) for k in ("by", "date", "source", "note", "stale_reasons")}
        out.append(d)
    return out


def _approvals_report() -> list[dict]:
    try:
        from backend.rules.approvals import approvals_report
        return approvals_report()
    except Exception as exc:                                  # pragma: no cover - defensive
        log.warning("rules: cannot read approvals: %s", exc)
        return []


def _research_assumptions() -> list[dict]:
    """R* assumptions of the DAILYRESEARCH family (latest version), with approval state."""
    rs = registry.research_rules()
    if not rs:
        return []
    rv = max(rs, key=lambda r: r.version)
    return [a for a in _with_approvals(rv) if a["id"] in set(rv.research.assumption_ids)]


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
    all_versions = sorted({rv.version for rv in registry.RULE_VERSIONS})
    latest = all_versions[-1] if all_versions else None
    by_version = {v: registry.primary_rules(v)[0] for v in all_versions if registry.primary_rules(v)}
    try:
        from backend.rules.paper import paper_rule_version
        paper_v = paper_rule_version()
    except Exception as exc:                                  # pragma: no cover - defensive
        log.warning("rules: cannot resolve the paper rule version: %s", exc)
        paper_v = None
    latest_rv = by_version.get(latest)

    def _uniq(kind):
        out = []
        for v in versions:
            if v["kind"] == kind and v["rule_id"] not in out:
                out.append(v["rule_id"])
        return out

    return {
        "family": registry.FAMILY,
        "source": str(registry.IRON_CONDOR_V1_FILE.relative_to(registry.DEFINITIONS_DIR.parents[2])),
        "execution": "PAPER_ONLY",
        "validation_status": "NO VALIDATED STRATEGY YET",
        "statuses": list(ALL_STATUSES),
        "extension_statuses": sorted(s.value for s in EXTENSION_STATUSES),
        "toggleable_gates": list(TOGGLEABLE_GATES),
        "primary": _uniq("primary"),                          # rule_ids (each may have several versions)
        "ablation": _uniq("ablation"),
        "rule_versions_available": all_versions,
        "latest_version": latest,
        "paper_rule_version": paper_v,
        "decision_time_by_version": {str(v): rv.template.entry.decision_time for v, rv in by_version.items()},
        "template_id_by_version": {str(v): rv.template.template_id for v, rv in by_version.items()},
        "iv_premium_measure_by_version": {str(v): rv.template.forecast_quality.iv_premium_measure
                                          for v, rv in by_version.items()},
        "versions": versions,
        # the LATEST version's assumptions (shared ones + its own, e.g. A14 for v2)
        # each with `approval_status` (APPROVED / STALE / NONE) from definitions/approvals.toml — not hashed
        "assumptions": _with_approvals(latest_rv) if latest_rv else [],
        "assumptions_by_version": {str(v): _with_approvals(rv) for v, rv in by_version.items()},
        "research_assumptions": _research_assumptions(),
        "approvals": _approvals_report(),
        "approvals_note": ("Approvals are recorded in backend/rules/definitions/approvals.toml (not hashed): "
                           "no rule version or hash changes. An approval is STALE when the approved text changed. "
                           "An approved A6 does not make the stress gate available (no calibrated model, S7)."),
        "registry_table_present": reg is not None,
        "startup_registration": dict(STARTUP),
    }


@router.get("/rules/compare")
def compare_rules(version: Optional[int] = Query(None, ge=1), include_ablations: bool = Query(False),
                  db: Session = Depends(get_db)):
    if version is None:                                       # default: the latest version
        version = max((r.version for r in registry.RULE_VERSIONS), default=1)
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
    prev = registry.primary_rules(version - 1) if version > 1 else []
    template_diff = _template_diff(prev[0].template, t) if prev else None
    return {
        "version": version,
        "rule_ids": [r.rule_id for r in rows],
        "template_identical": identical,
        "template_hash": template_hashes[0] if identical else None,
        "template_hashes": template_hashes,
        "template_id": t.template_id,
        "decision_time": t.entry.decision_time,
        # version 4 (A16): what the iv_premium gate measures ("atm" for 1-3)
        "iv_premium_measure": t.forecast_quality.iv_premium_measure,
        "previous_version": version - 1 if prev else None,
        "template_diff_vs_previous": template_diff,
        "comparators": to_plain(t.comparators),
        "thresholds": table,
        "rules": [_with_registration(r.summary(), reg) for r in rows],
        "note": "Profiles differ only in entry thresholds; exits, sizing, execution, DTE, strikes and "
                "wings are the shared template (identical hash). Ablations only switch entry gates off.",
    }


def _template_diff(a, b) -> list[dict]:
    """Leaf fields that differ between two templates (dotted paths).  Fields
    left out of the canonical JSON at their legacy default (e.g. v1-v3's
    forecast_quality.iv_premium_measure = "atm") are compared by their value."""
    out: list[dict] = []

    def walk(x, y, path):
        if isinstance(x, dict) and isinstance(y, dict):
            for k in sorted(set(x) | set(y)):
                walk(x.get(k), y.get(k), f"{path}.{k}" if path else k)
        elif x != y:
            out.append({"field": path, "previous": x, "this": y})

    walk(to_plain(a, include_defaults=True), to_plain(b, include_defaults=True), "")
    return out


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
