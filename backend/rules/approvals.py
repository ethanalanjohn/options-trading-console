"""
rules/approvals.py — the user's approvals of drafted / proposed assumptions
(definitions/approvals.toml).  Version-controlled and NOT hashed into any rule
version: an approval never changes a registered rule (v1–v3 and their pinned
hashes, including the hashed `status` text inside iron_condor_v1.toml, stay as
they are).

Each record pins the exact approved text by sha256 (see approvals.toml for the
canonical form).  approval_status(assumption) is:

  APPROVED  a record exists and every pinned hash matches the CURRENT text
            (for A6 also the template's stress_event parameters)
  STALE     a record exists but the text (or the A6 parameters) changed since
  NONE      no approval record for this assumption id

Read-only; nothing here evaluates or authorises a model.  In particular an
approved A6 does NOT make the stress_probability gate available: that needs a
calibrated STRESS_TRANSITION_3S_V1 model in the forecast registry (S7).
"""
from __future__ import annotations

import hashlib
import tomllib
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional

from .schema import Assumption, StressEventDefinition, canonical_json, to_plain

APPROVALS_FILE = Path(__file__).resolve().parent / "definitions" / "approvals.toml"
APPROVED, STALE, NONE = "APPROVED", "STALE", "NONE"
_KEYS = {"assumption_id", "text_sha256", "stress_event_sha256", "decision", "by", "date", "source", "note"}


class ApprovalDefinitionError(ValueError):
    pass


@dataclass(frozen=True)
class Approval:
    assumption_id: str
    text_sha256: str
    decision: str
    by: str
    date: str
    source: str
    note: str = ""
    stress_event_sha256: Optional[str] = None


def _sha(obj: Any) -> str:
    return hashlib.sha256(canonical_json(obj).encode("utf-8")).hexdigest()


def assumption_text_sha256(a: Assumption) -> str:
    """sha256 of the canonical approved text: {"id", "title", "decision"} (status excluded)."""
    return _sha({"id": a.id, "title": a.title, "decision": a.decision})


def stress_event_sha256(se: StressEventDefinition) -> str:
    """sha256 of the A6 parameters (template stress_event without its status field)."""
    return _sha({k: v for k, v in to_plain(se).items() if k != "status"})


def load_approvals(path: Path = APPROVALS_FILE) -> dict[str, Approval]:
    with open(path, "rb") as fh:
        d = tomllib.load(fh)
    unknown = sorted(set(d) - {"version", "approvals"})
    if unknown:
        raise ApprovalDefinitionError(f"approvals.toml: unknown key(s) {unknown}")
    out: dict[str, Approval] = {}
    for i, r in enumerate(d.get("approvals") or []):
        extra = sorted(set(r) - _KEYS)
        if extra:
            raise ApprovalDefinitionError(f"approvals[{i}]: unknown key(s) {extra}")
        missing = [k for k in ("assumption_id", "text_sha256", "decision", "by", "date", "source") if not r.get(k)]
        if missing:
            raise ApprovalDefinitionError(f"approvals[{i}]: missing {missing}")
        if r["decision"] != APPROVED:
            raise ApprovalDefinitionError(f"approvals[{i}]: decision must be {APPROVED!r}")
        for k in ("text_sha256", "stress_event_sha256"):
            v = r.get(k)
            if v is not None and (len(v) != 64 or any(c not in "0123456789abcdef" for c in v)):
                raise ApprovalDefinitionError(f"approvals[{i}]: {k} is not a sha256 hex digest")
        if r["assumption_id"] in out:
            raise ApprovalDefinitionError(f"approvals[{i}]: duplicate assumption_id {r['assumption_id']}")
        out[r["assumption_id"]] = Approval(**{k: r[k] for k in r})
    return out


@lru_cache(maxsize=1)
def approvals() -> dict[str, Approval]:
    return load_approvals()


def approval_info(a: Assumption, stress_event: Optional[StressEventDefinition] = None,
                  records: Optional[dict[str, Approval]] = None) -> dict:
    """Approval status of one assumption against its CURRENT text (and, for a
    record that pins them, the stress_event parameters)."""
    recs = approvals() if records is None else records
    rec = recs.get(a.id)
    cur = assumption_text_sha256(a)
    if rec is None:
        return {"assumption_id": a.id, "approval_status": NONE, "text_sha256": cur, "hashed_status": a.status}
    why = []
    if rec.text_sha256 != cur:
        why.append("assumption text changed since it was approved")
    if rec.stress_event_sha256 is not None:
        if stress_event is None:
            why.append("stress_event parameters not supplied for the pinned hash")
        elif stress_event_sha256(stress_event) != rec.stress_event_sha256:
            why.append("stress_event parameters changed since they were approved")
    return {"assumption_id": a.id, "approval_status": STALE if why else APPROVED, "stale_reasons": why,
            "text_sha256": cur, "approved_text_sha256": rec.text_sha256,
            "stress_event_sha256": rec.stress_event_sha256,
            "hashed_status": a.status, "by": rec.by, "date": rec.date, "source": rec.source, "note": rec.note}


def approval_status(a: Assumption, stress_event: Optional[StressEventDefinition] = None,
                    records: Optional[dict[str, Approval]] = None) -> str:
    return approval_info(a, stress_event, records)["approval_status"]


def _defining_versions(assumption_id: str, rule_version=None, template=None) -> list:
    """Rule versions whose text is checked for `assumption_id`.

    rule_version given  -> that version only (when it defines the id);
    template given      -> every registered version built on that template
                           (the variants that share one evaluation provider);
    neither             -> every registered version.
    Ordered highest version first, then rule_id, so the choice is deterministic."""
    from . import registry
    if rule_version is not None:
        pool = [rule_version]
    elif template is not None:
        pool = [rv for rv in registry.ALL_RULE_VERSIONS if rv.template is template or rv.template == template]
    else:
        pool = list(registry.ALL_RULE_VERSIONS)
    pool = [rv for rv in pool if any(x.id == assumption_id for x in rv.assumptions)]
    return sorted(pool, key=lambda r: (-r.version, r.rule_id))


def resolve_info(assumption_id: str, *, rule_version=None, template=None) -> dict:
    """approval_info() of `assumption_id` as defined in a SPECIFIC rule version:
    `rule_version`, else the versions on `template` (the evaluated variants),
    else the highest registered version.  Adds `checked_in` (the version(s)
    whose text was compared) so a reason never silently uses another
    version's text.  When several versions are checked and their states
    differ, the result is STALE and `stale_reasons` names each version's state.
    approval_status NONE (checked_in = []) when no version in scope defines the id."""
    rvs = _defining_versions(assumption_id, rule_version, template)
    if not rvs:
        return {"assumption_id": assumption_id, "approval_status": NONE, "stale_reasons": [], "checked_in": []}
    if rule_version is None and template is None:
        rvs = rvs[:1]                                  # default scope: the highest registered version
    infos = []
    for rv in rvs:
        a = next(x for x in rv.assumptions if x.id == assumption_id)
        infos.append((f"{rv.rule_id} v{rv.version}", approval_info(a, rv.template.stress_event)))
    states = {i["approval_status"] for _, i in infos}
    first = dict(infos[0][1])
    first["checked_in"] = [n for n, _ in infos]
    first.setdefault("stale_reasons", [])
    if len(states) > 1:
        first["approval_status"] = STALE
        first["stale_reasons"] = [f"{n}: {i['approval_status']}"
                                  + (f" ({'; '.join(i.get('stale_reasons') or [])})" if i.get("stale_reasons") else "")
                                  for n, i in infos]
    return first


def current_status(assumption_id: str, *, rule_version=None, template=None) -> str:
    """Status of an assumption id in a given rule version / template (see
    resolve_info); with neither, against the highest registered version that
    defines it.  NONE when the id is not defined in scope."""
    return resolve_info(assumption_id, rule_version=rule_version, template=template)["approval_status"]


def approvals_report() -> list[dict]:
    """Every approval record against the current definitions (for /api/rules)."""
    from . import registry
    out = []
    for aid, rec in approvals().items():
        found = None
        for rv in sorted(registry.ALL_RULE_VERSIONS, key=lambda r: -r.version):
            a = next((x for x in rv.assumptions if x.id == aid), None)
            if a is not None:
                found = (a, rv)
                break
        if found is None:
            out.append({"assumption_id": aid, "approval_status": STALE,
                        "stale_reasons": ["assumption id not in the current definitions"]})
            continue
        a, rv = found
        info = approval_info(a, rv.template.stress_event)
        info["title"] = a.title
        info["scope"] = "DAILYRESEARCH family only" if rv.research is not None else "primary assumption"
        out.append(info)
    return out


__all__ = ["Approval", "load_approvals", "approvals", "approval_info", "approval_status", "current_status",
           "approvals_report", "resolve_info", "assumption_text_sha256", "stress_event_sha256", "APPROVED", "STALE", "NONE",
           "ApprovalDefinitionError"]
