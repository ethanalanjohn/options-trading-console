"""
rules/registry.py — the canonical IRON_CONDOR_V1 rule versions.

Loads backend/rules/definitions/iron_condor_v1.toml at import, validates it
strictly (rules/schema.build) and exposes every rule version:

  primary   IRON_CONDOR_V1_RELAXED / _BALANCED / _STRICT (version 1)
  ablation  <primary>_NOEV        expected-value gate off
            <primary>_NOFORECAST  stress, touch and expected-value gates off

Ablations are derived from their primary here, never written by hand: the
template is the same object and the thresholds are copied, only
`enabled_gates` (and `require_positive_ev`, which mirrors the EV gate) change.
Each ablation has its own rule_id and therefore its own content_hash, so its
evaluations can never be mixed with the primary's.

Invariants checked at load (RuleDefinitionError otherwise):
  * every [[rules]] entry names an existing template and profile;
  * (rule_id, version) is unique;
  * all primary rules of one version share ONE template (identical hash);
  * the primary profiles of one version differ only in threshold fields.
"""
from __future__ import annotations

import dataclasses
import tomllib
from functools import lru_cache
from pathlib import Path
from typing import Iterable, Optional

from .schema import (
    Assumption, EntryProfile, RuleDefinitionError, RuleVersion, StrategyTemplate,
    TOGGLEABLE_GATES, build,
)

DEFINITIONS_DIR = Path(__file__).resolve().parent / "definitions"
IRON_CONDOR_V1_FILE = DEFINITIONS_DIR / "iron_condor_v1.toml"
FAMILY = "IRON_CONDOR_V1"


def _derive_ablation(primary: RuleVersion, suffix: str, disabled: tuple[str, ...],
                     description: str) -> RuleVersion:
    bad = [g for g in disabled if g not in TOGGLEABLE_GATES]
    if bad or not disabled:
        raise RuleDefinitionError(f"ablation {suffix}: bad disabled_gates {list(disabled)}")
    p = primary.profile
    prof = dataclasses.replace(
        p,
        profile_id=f"{p.profile_id}_{suffix}",
        name=f"{p.name}_{suffix}",
        enabled_gates=tuple(g for g in p.enabled_gates if g not in disabled),
        require_positive_ev=("expected_value" not in disabled) and p.require_positive_ev,
    )
    return RuleVersion(
        rule_id=f"{primary.rule_id}_{suffix}", version=primary.version, kind="ablation",
        ablation_of=primary.rule_id, description=f"{primary.description} — {description}",
        template=primary.template, profile=prof, assumptions=primary.assumptions,
        created_at=primary.created_at,
    )


def load_definitions(data: dict) -> list[RuleVersion]:
    """Build and validate every rule version from a parsed definitions dict."""
    # "forecasters" / "features" (S4) configure the models that PRODUCE gate
    # inputs; they are not part of any rule version (see load_model_config).
    # "experiment" (S5, optional) may hold `starting_equity_inr` for the
    # experiment runner / paper ledgers; like the model config it is not part
    # of any rule hash.  Version 1 ships WITHOUT it (no value was chosen).
    allowed = {"family", "created_at", "assumptions", "templates", "profiles", "rules", "ablations",
               "forecasters", "features", "experiment"}
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise RuleDefinitionError(f"definitions: unknown top-level key(s) {unknown}")
    family = data.get("family")
    created_at = str(data.get("created_at") or "")
    if not family or not created_at:
        raise RuleDefinitionError("definitions: family and created_at are required")

    assumptions = tuple(build(Assumption, a, f"assumptions[{i}]")
                        for i, a in enumerate(data.get("assumptions", [])))
    templates: dict[str, StrategyTemplate] = {}
    for tid, t in (data.get("templates") or {}).items():
        tpl = build(StrategyTemplate, t, f"templates.{tid}")
        if tpl.template_id != tid or tpl.family != family:
            raise RuleDefinitionError(f"templates.{tid}: template_id/family mismatch")
        templates[tid] = tpl
    profiles: dict[str, EntryProfile] = {}
    for pid, p in (data.get("profiles") or {}).items():
        prof = build(EntryProfile, p, f"profiles.{pid}")
        if prof.profile_id != pid:
            raise RuleDefinitionError(f"profiles.{pid}: profile_id mismatch")
        profiles[pid] = prof

    out: list[RuleVersion] = []
    primaries: list[RuleVersion] = []
    for i, r in enumerate(data.get("rules") or []):
        extra = sorted(set(r) - {"rule_id", "version", "template", "profile", "description"})
        if extra:
            raise RuleDefinitionError(f"rules[{i}]: unknown key(s) {extra}")
        try:
            tpl = templates[r["template"]]
            prof = profiles[r["profile"]]
        except KeyError as exc:
            raise RuleDefinitionError(f"rules[{i}]: unknown template/profile {exc}") from exc
        rv = RuleVersion(rule_id=r["rule_id"], version=int(r["version"]), kind="primary",
                         ablation_of=None, description=r["description"], template=tpl,
                         profile=prof, assumptions=assumptions, created_at=created_at)
        primaries.append(rv)
        out.append(rv)
    for j, a in enumerate(data.get("ablations") or []):
        extra = sorted(set(a) - {"suffix", "disabled_gates", "description"})
        if extra:
            raise RuleDefinitionError(f"ablations[{j}]: unknown key(s) {extra}")
        for p in primaries:
            out.append(_derive_ablation(p, a["suffix"], tuple(a["disabled_gates"]), a["description"]))

    keys = [(rv.rule_id, rv.version) for rv in out]
    dupes = sorted({k for k in keys if keys.count(k) > 1})
    if dupes:
        raise RuleDefinitionError(f"duplicate (rule_id, version): {dupes}")

    # primaries of one version: one template, profiles differ only in thresholds
    by_version: dict[int, list[RuleVersion]] = {}
    for p in primaries:
        by_version.setdefault(p.version, []).append(p)
    for v, group in by_version.items():
        if len({p.template_hash for p in group}) != 1:
            raise RuleDefinitionError(f"version {v}: primary rules do not share one template")
        non_threshold = [f.name for f in dataclasses.fields(EntryProfile)
                         if f.name not in EntryProfile.THRESHOLD_FIELDS + ("profile_id", "name")]
        for f in non_threshold:
            if len({getattr(p.profile, f) for p in group}) != 1:
                raise RuleDefinitionError(f"version {v}: primary profiles differ in non-threshold field {f!r}")
    return out


def load_model_config(path: Path = IRON_CONDOR_V1_FILE) -> dict:
    """The S4 `[forecasters.*]` / `[features.*]` blocks (plain dicts).  They are
    NOT hashed into any rule version: each model carries its own model_id,
    version and config hash, recorded on every evaluation that uses it."""
    with open(path, "rb") as fh:
        data = tomllib.load(fh)
    return {"forecasters": dict(data.get("forecasters") or {}), "features": dict(data.get("features") or {}),
            "experiment": dict(data.get("experiment") or {})}


def load_file(path: Path = IRON_CONDOR_V1_FILE) -> list[RuleVersion]:
    with open(path, "rb") as fh:
        return load_definitions(tomllib.load(fh))


@lru_cache(maxsize=1)
def all_rule_versions() -> tuple[RuleVersion, ...]:
    return tuple(load_file())


# validated at import: a malformed definition file fails loudly here
RULE_VERSIONS: tuple[RuleVersion, ...] = all_rule_versions()


def primary_rules(version: Optional[int] = None) -> list[RuleVersion]:
    return [r for r in RULE_VERSIONS if r.kind == "primary" and (version is None or r.version == version)]


def ablation_rules(version: Optional[int] = None) -> list[RuleVersion]:
    return [r for r in RULE_VERSIONS if r.kind == "ablation" and (version is None or r.version == version)]


def versions_of(rule_id: str) -> list[RuleVersion]:
    return sorted((r for r in RULE_VERSIONS if r.rule_id == rule_id), key=lambda r: r.version)


def get_rule(rule_id: str, version: Optional[int] = None) -> Optional[RuleVersion]:
    vs = versions_of(rule_id)
    if not vs:
        return None
    if version is None:
        return vs[-1]
    return next((r for r in vs if r.version == version), None)


def by_hash(content_hash: str) -> Optional[RuleVersion]:
    return next((r for r in RULE_VERSIONS if r.content_hash == content_hash), None)


def rule_ids() -> list[str]:
    seen: list[str] = []
    for r in RULE_VERSIONS:
        if r.rule_id not in seen:
            seen.append(r.rule_id)
    return seen


def iter_all() -> Iterable[RuleVersion]:
    return iter(RULE_VERSIONS)
