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
  * the primary profiles of one version differ only in threshold fields;
  * `extends` resolves (no unknown base, no cycle); a version assumption names
    an existing version and a fresh id.

Versions (2026-11-12): version 1 decides at 10:00:00 (template IC_V1_T1);
version 2 at 15:00:00 (IC_V1_T2 = IC_V1_T1 + that one override, assumption
A14), on the user's operational instruction; version 3 (IC_V1_T3) sizes at
25 % of equity (A15); version 4 (IC_V1_T4) measures the iv_premium gate at the
short strikes (forecast_quality.iv_premium_measure, A16 — a schema field
omitted from the canonical JSON at its legacy default "atm", so versions 1-3
hash as before).  RULE_VERSIONS holds every version; the
paper job runs only rules toml [experiment].paper_rule_version (paper.py) and
an experiment's default set is the latest version (experiment.default_rules).

Version 5 (2026-11-18, A17; IC_V1_T5): the stress / touch / expected-value
gates are REMOVED from the rule (template `entry_gates`, a schema field
omitted at its legacy default "all six gates", so versions 1-4 hash as before)
and the iv_premium gate is measured on the session-matched clock.  Its
profiles are RELAXED_P1 / BALANCED_P1 / STRICT_P1 reused unchanged (their
stress / touch / EV values are inert: the template has no such gates).  An
`[[ablations]]` entry may carry an optional, unhashed `versions`
list (like `[[research_families]]`): the v1-v4 ablations (NOEV, NOFORECAST,
NOFORECAST_NOADX15) are derived for versions 1-4 only, and v5 has the one
research ablation NOADX15.  An ablation may only switch off gates its primary
has enabled.

Version 6 (2026-11-20, A18; IC_V1_T6): IC_V1_T5 with ONE change,
data_quality.max_decision_lag_s = 240 (the I6 decision-lag bound; staleness
max_quote_age_s stays 60).  The field is omitted from the canonical JSON at
its legacy default None, so versions 1-5 hash as before.  Same profiles; the
NOADX15 ablation extends to version 6; no DAILYRESEARCH@6 (the daily tier has
no quote stamps, R1).
"""
from __future__ import annotations

import copy
import dataclasses
import tomllib
from functools import lru_cache
from pathlib import Path
from typing import Iterable, Optional

from .schema import (
    Assumption, DailyResearchRegime, EntryProfile, RuleDefinitionError, RuleVersion, StrategyTemplate,
    TOGGLEABLE_GATES, build,
)

DEFINITIONS_DIR = Path(__file__).resolve().parent / "definitions"
IRON_CONDOR_V1_FILE = DEFINITIONS_DIR / "iron_condor_v1.toml"
FAMILY = "IRON_CONDOR_V1"


def _deep_merge(base: dict, override: dict) -> dict:
    """`base` with `override` merged in: nested tables merge key by key, any
    other value (scalar, array) in `override` replaces the base value."""
    out = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def _resolve_extends(tables: dict, what: str) -> dict:
    """Materialise `extends = "<OTHER_ID>"` tables (templates, research regimes).

    A table that extends another is the other table, deep-merged with its own
    keys (`extends` itself is stripped before schema.build, so the built
    object — and therefore its hash — is the fully materialised definition:
    the hash covers every field, inherited or not).  Chains resolve in order;
    a cycle or an unknown base is a RuleDefinitionError."""
    done: dict[str, dict] = {}

    def resolve(tid: str, seen: tuple[str, ...]) -> dict:
        if tid in done:
            return done[tid]
        if tid in seen:
            raise RuleDefinitionError(f"{what}.{tid}: circular extends {list(seen) + [tid]}")
        if tid not in tables:
            raise RuleDefinitionError(f"{what}: extends unknown {tid!r}")
        raw = dict(tables[tid])
        base_id = raw.pop("extends", None)
        if base_id is not None:
            if not isinstance(base_id, str):
                raise RuleDefinitionError(f"{what}.{tid}: extends must be a string")
            raw = _deep_merge(resolve(base_id, seen + (tid,)), raw)
        done[tid] = raw
        return raw

    return {tid: resolve(tid, ()) for tid in tables}


def _derive_ablation(primary: RuleVersion, suffix: str, disabled: tuple[str, ...],
                     description: str) -> RuleVersion:
    bad = [g for g in disabled if g not in TOGGLEABLE_GATES]
    if bad or not disabled:
        raise RuleDefinitionError(f"ablation {suffix}: bad disabled_gates {list(disabled)}")
    p = primary.profile
    absent = [g for g in disabled if g not in primary.gates]
    if absent:
        raise RuleDefinitionError(f"ablation {suffix} of {primary.rule_id} v{primary.version}: disables gate(s) "
                                  f"{absent} the primary does not have (gates {list(primary.gates)})")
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


def _derive_research(primary: RuleVersion, fam: dict, regimes: dict, research_assumptions: dict,
                     default_created_at: str) -> RuleVersion:
    """A DAILYRESEARCH rule version from its primary: same template object
    (same template hash), same thresholds, gates switched off per the regime
    (R2), plus the regime (R1/R3) and its R* assumptions.  Nothing else differs."""
    extra = sorted(set(fam) - {"suffix", "regime", "description", "created_at"})
    if extra:
        raise RuleDefinitionError(f"research_families: unknown key(s) {extra}")
    try:
        regime = regimes[fam["regime"]]
    except KeyError as exc:
        raise RuleDefinitionError(f"research_families: unknown regime {exc}") from exc
    if regime.family_suffix != fam["suffix"]:
        raise RuleDefinitionError(f"research_families: suffix {fam['suffix']} != regime family_suffix "
                                  f"{regime.family_suffix}")
    missing = [a for a in regime.assumption_ids if a not in research_assumptions]
    if missing:
        raise RuleDefinitionError(f"research regime {regime.regime_id}: assumptions {missing} not defined")
    p = primary.profile
    prof = dataclasses.replace(
        p,
        profile_id=f"{p.profile_id}_{fam['suffix']}",
        name=f"{p.name}_{fam['suffix']}",
        enabled_gates=tuple(g for g in p.enabled_gates if g not in regime.disabled_gates),
        require_positive_ev=("expected_value" not in regime.disabled_gates) and p.require_positive_ev,
    )
    return RuleVersion(
        rule_id=f"{primary.rule_id}_{fam['suffix']}", version=primary.version, kind="ablation",
        ablation_of=primary.rule_id, description=f"{primary.description} — {fam['description']}",
        template=primary.template, profile=prof,
        assumptions=primary.assumptions + tuple(research_assumptions[a] for a in regime.assumption_ids),
        created_at=str(fam.get("created_at") or default_created_at), research=regime,
    )


def load_definitions(data: dict) -> list[RuleVersion]:
    """Build and validate every rule version from a parsed definitions dict."""
    # "forecasters" / "features" (S4) configure the models that PRODUCE gate
    # inputs; they are not part of any rule version (see load_model_config).
    # "experiment" (S5, optional) may hold `starting_equity_inr` for the
    # experiment runner / paper ledgers; like the model config it is not part
    # of any rule hash.  Version 1 ships WITHOUT it (no value was chosen).
    # "research_regimes" / "research_assumptions" / "research_families" define
    # the separate DAILYRESEARCH family (new rule_ids; the primaries and every
    # earlier ablation are untouched — their hashes do not include these keys).
    # "version_assumptions" (2026-11-12) are assumptions that belong to ONE
    # rule version (key `version`): they are appended to that version's
    # primaries (and so to its derived ablations / research rules) only, so an
    # earlier version's assumption tuple — and hash — is unchanged.
    allowed = {"family", "created_at", "assumptions", "templates", "profiles", "rules", "ablations",
               "forecasters", "features", "experiment",
               "research_regimes", "research_assumptions", "research_families",
               "version_assumptions"}
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise RuleDefinitionError(f"definitions: unknown top-level key(s) {unknown}")
    family = data.get("family")
    created_at = str(data.get("created_at") or "")
    if not family or not created_at:
        raise RuleDefinitionError("definitions: family and created_at are required")

    assumptions = tuple(build(Assumption, a, f"assumptions[{i}]")
                        for i, a in enumerate(data.get("assumptions", [])))
    v_assumptions: dict[int, tuple[Assumption, ...]] = {}
    global_ids = {a.id for a in assumptions}
    for i, a in enumerate(data.get("version_assumptions") or []):
        a = dict(a)
        try:
            ver = int(a.pop("version"))
        except (KeyError, TypeError, ValueError) as exc:
            raise RuleDefinitionError(f"version_assumptions[{i}]: an integer `version` is required") from exc
        asm = build(Assumption, a, f"version_assumptions[{i}]")
        if asm.id in global_ids or asm.id in {x.id for x in v_assumptions.get(ver, ())}:
            raise RuleDefinitionError(f"version_assumptions[{i}]: duplicate id {asm.id}")
        v_assumptions[ver] = v_assumptions.get(ver, ()) + (asm,)
    templates: dict[str, StrategyTemplate] = {}
    for tid, t in _resolve_extends(dict(data.get("templates") or {}), "templates").items():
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
        # created_at (optional, metadata, not hashed): the definition date of
        # this rule version; defaults to the file's top-level created_at.
        extra = sorted(set(r) - {"rule_id", "version", "template", "profile", "description", "created_at"})
        if extra:
            raise RuleDefinitionError(f"rules[{i}]: unknown key(s) {extra}")
        try:
            tpl = templates[r["template"]]
            prof = profiles[r["profile"]]
        except KeyError as exc:
            raise RuleDefinitionError(f"rules[{i}]: unknown template/profile {exc}") from exc
        ver = int(r["version"])
        rv = RuleVersion(rule_id=r["rule_id"], version=ver, kind="primary",
                         ablation_of=None, description=r["description"], template=tpl,
                         profile=prof, assumptions=assumptions + v_assumptions.get(ver, ()),
                         created_at=str(r.get("created_at") or created_at))
        primaries.append(rv)
        out.append(rv)
    orphan = sorted(set(v_assumptions) - {p.version for p in primaries})
    if orphan:
        raise RuleDefinitionError(f"version_assumptions: no primary rule has version(s) {orphan}")
    for j, a in enumerate(data.get("ablations") or []):
        # `versions` (optional; not hashed — it only selects which primaries an
        # ablation entry derives from, as for research_families): default every version.
        extra = sorted(set(a) - {"suffix", "disabled_gates", "description", "versions"})
        if extra:
            raise RuleDefinitionError(f"ablations[{j}]: unknown key(s) {extra}")
        vers = a.get("versions")
        if vers is not None and (not isinstance(vers, list) or not vers
                                 or any(isinstance(v, bool) or not isinstance(v, int) for v in vers)):
            raise RuleDefinitionError(f"ablations[{j}]: versions must be a non-empty list of integers")
        for p in primaries:
            if vers is None or p.version in set(vers):
                out.append(_derive_ablation(p, a["suffix"], tuple(a["disabled_gates"]), a["description"]))

    regimes: dict[str, DailyResearchRegime] = {}
    for rid, r in _resolve_extends(dict(data.get("research_regimes") or {}), "research_regimes").items():
        reg = build(DailyResearchRegime, r, f"research_regimes.{rid}")
        if reg.regime_id != rid:
            raise RuleDefinitionError(f"research_regimes.{rid}: regime_id mismatch")
        regimes[rid] = reg
    r_assumptions: dict[str, Assumption] = {}
    for i, a in enumerate(data.get("research_assumptions") or []):
        asm = build(Assumption, a, f"research_assumptions[{i}]")
        if asm.status != "PROPOSED_RESEARCH_ASSUMPTION_PENDING_USER":
            raise RuleDefinitionError(f"research_assumptions[{i}] ({asm.id}): status must be "
                                      f"PROPOSED_RESEARCH_ASSUMPTION_PENDING_USER")
        if (asm.id in global_ids or asm.id in r_assumptions
                or any(asm.id in {x.id for x in t} for t in v_assumptions.values())):
            raise RuleDefinitionError(f"research_assumptions[{i}]: duplicate id {asm.id}")
        r_assumptions[asm.id] = asm
    for fam in data.get("research_families") or []:
        # `versions` (optional; not hashed — it only selects which primaries a
        # family entry derives from): default every version.
        fam = dict(fam)
        vers = fam.pop("versions", None)
        for p in primaries:
            if vers is None or p.version in {int(v) for v in vers}:
                out.append(_derive_research(p, fam, regimes, r_assumptions, p.created_at))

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
ALL_RULE_VERSIONS: tuple[RuleVersion, ...] = all_rule_versions()
# The V1 primaries and ablations (what the app registers at startup, the paper
# job runs and an experiment runs by default).  The DAILYRESEARCH family is
# kept OUT of this tuple on purpose: it is a separate research family that is
# run only when named explicitly, and registered through the store when it is.
RULE_VERSIONS: tuple[RuleVersion, ...] = tuple(r for r in ALL_RULE_VERSIONS if r.research is None)
RESEARCH_VERSIONS: tuple[RuleVersion, ...] = tuple(r for r in ALL_RULE_VERSIONS if r.research is not None)


def primary_rules(version: Optional[int] = None) -> list[RuleVersion]:
    return [r for r in RULE_VERSIONS if r.kind == "primary" and (version is None or r.version == version)]


def ablation_rules(version: Optional[int] = None) -> list[RuleVersion]:
    return [r for r in RULE_VERSIONS if r.kind == "ablation" and (version is None or r.version == version)]


def research_rules(version: Optional[int] = None) -> list[RuleVersion]:
    """The DAILYRESEARCH family (stored kind 'ablation', `research` set)."""
    return [r for r in RESEARCH_VERSIONS if version is None or r.version == version]


def versions_of(rule_id: str) -> list[RuleVersion]:
    return sorted((r for r in ALL_RULE_VERSIONS if r.rule_id == rule_id), key=lambda r: r.version)


def get_rule(rule_id: str, version: Optional[int] = None) -> Optional[RuleVersion]:
    vs = versions_of(rule_id)
    if not vs:
        return None
    if version is None:
        return vs[-1]
    return next((r for r in vs if r.version == version), None)


def by_hash(content_hash: str) -> Optional[RuleVersion]:
    return next((r for r in ALL_RULE_VERSIONS if r.content_hash == content_hash), None)


def rule_ids() -> list[str]:
    seen: list[str] = []
    for r in RULE_VERSIONS:
        if r.rule_id not in seen:
            seen.append(r.rule_id)
    return seen


def iter_all() -> Iterable[RuleVersion]:
    return iter(RULE_VERSIONS)
