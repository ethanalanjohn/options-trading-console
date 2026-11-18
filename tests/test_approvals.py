"""
tests/test_approvals.py — user approvals of A6 / R1-R3 (definitions/approvals.toml,
NOT hashed): no rule hash changes, STALE on any text change, read-only API
exposure, and the stress gate stays unavailable.
"""
from __future__ import annotations

import dataclasses
import json
import subprocess
import sys

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.rules import approvals as AP
from backend.rules import registry
from tests.test_rules_v1 import PINNED_HASHES, PINNED_TEMPLATE_HASH, ROOT
from tests.test_rules_v2 import PINNED_V2_HASHES, PINNED_V2_TEMPLATE_HASH
from tests.test_rules_v3 import PINNED_V3_PRIMARY_HASHES, PINNED_V3_TEMPLATE_HASH


def _a(aid, version=3):
    for rv in registry.ALL_RULE_VERSIONS:
        if rv.version == version:
            a = next((x for x in rv.assumptions if x.id == aid), None)
            if a is not None:
                return a, rv
    raise AssertionError(aid)


class TestHashesUnchanged:

    def test_v1_v2_v3_hashes_still_pinned(self):
        got = {r.rule_id: r.content_hash for r in registry.ALL_RULE_VERSIONS if r.version == 1}
        assert {k: got[k] for k in PINNED_HASHES} == PINNED_HASHES
        assert {k: r.content_hash for k, r in ((r.rule_id, r) for r in registry.ALL_RULE_VERSIONS if r.version == 2)
                if k in PINNED_V2_HASHES} == PINNED_V2_HASHES
        v3 = {r.rule_id: r.content_hash for r in registry.ALL_RULE_VERSIONS if r.version == 3}
        assert {k: v3[k] for k in PINNED_V3_PRIMARY_HASHES} == PINNED_V3_PRIMARY_HASHES
        assert {r.template_hash for r in registry.ALL_RULE_VERSIONS if r.version == 1} == {PINNED_TEMPLATE_HASH}
        assert {r.template_hash for r in registry.ALL_RULE_VERSIONS if r.version == 2} == {PINNED_V2_TEMPLATE_HASH}
        assert {r.template_hash for r in registry.ALL_RULE_VERSIONS if r.version == 3} == {PINNED_V3_TEMPLATE_HASH}

    def test_hashed_status_text_is_untouched(self):
        for v in (1, 2, 3):
            a6, rv = _a("A6", v)
            assert a6.status == "DRAFT_PENDING_USER_APPROVAL"
            assert rv.template.stress_event.status == "DRAFT_PENDING_USER_APPROVAL"
        for rid in ("R1", "R2", "R3"):
            assert _a(rid)[0].status == "PROPOSED_RESEARCH_ASSUMPTION_PENDING_USER"

    def test_approvals_file_is_not_read_by_the_rule_loader(self):
        src = (ROOT / "backend" / "rules" / "registry.py").read_text() + (ROOT / "backend" / "rules" / "schema.py").read_text()
        assert "approvals" not in src


class TestApprovalStatus:

    @pytest.mark.parametrize("aid", ["A6", "R1", "R2", "R3"])
    def test_approved_against_current_text(self, aid):
        a, rv = _a(aid)
        info = AP.approval_info(a, rv.template.stress_event)
        assert info["approval_status"] == "APPROVED", info
        assert info["by"] == "user" and info["date"] == "2026-11-12" and info["source"] == "chat: multiple-choice answer"
        assert AP.current_status(aid) == "APPROVED"

    @pytest.mark.parametrize("aid", ["A6", "R1", "R2", "R3"])
    def test_stale_when_the_text_changes(self, aid):
        a, rv = _a(aid)
        for f in ("decision", "title"):
            changed = dataclasses.replace(a, **{f: getattr(a, f) + " (edited)"})
            info = AP.approval_info(changed, rv.template.stress_event)
            assert info["approval_status"] == "STALE" and info["stale_reasons"]

    def test_status_field_alone_does_not_make_it_stale(self):
        a, rv = _a("R1")
        assert AP.approval_status(dataclasses.replace(a, status="ACCEPTED_DEFAULT")) == "APPROVED"

    def test_a6_stale_when_the_stress_parameters_change(self):
        a, rv = _a("A6")
        se = rv.template.stress_event
        for f, v in (("vix_close_to_close_rise_frac", 0.20), ("return_sigma_multiple", 2.0),
                     ("return_sigma_lookback_sessions", 60), ("horizon_sessions", 5), ("combine", "and")):
            assert AP.approval_status(a, dataclasses.replace(se, **{f: v})) == "STALE", f
        assert AP.approval_status(a, None) == "STALE"                  # pinned parameters not supplied
        assert AP.approval_status(a, dataclasses.replace(se, status="X_SOMETHING_ELSE")) == "APPROVED"

    def test_unapproved_assumption_is_none(self):
        a, _ = _a("A1")
        assert AP.approval_status(a) == "NONE"

    def test_loader_is_strict(self, tmp_path):
        p = tmp_path / "a.toml"
        p.write_text('version = 1\n[[approvals]]\nassumption_id = "A6"\ntext_sha256 = "abc"\ndecision = "APPROVED"\n'
                     'by = "user"\ndate = "2026-11-12"\nsource = "x"\n')
        with pytest.raises(AP.ApprovalDefinitionError, match="sha256"):
            AP.load_approvals(p)
        p.write_text('version = 1\n[[approvals]]\nassumption_id = "A6"\ntext_sha256 = "' + "0" * 64 + '"\n'
                     'decision = "REJECTED"\nby = "user"\ndate = "2026-11-12"\nsource = "x"\n')
        with pytest.raises(AP.ApprovalDefinitionError, match="decision"):
            AP.load_approvals(p)
        p.write_text('version = 1\nextra = 1\n')
        with pytest.raises(AP.ApprovalDefinitionError, match="unknown"):
            AP.load_approvals(p)

    def test_hash_is_reproducible_in_a_fresh_process(self):
        a, _ = _a("A6")
        code = ("from backend.rules import approvals as AP, registry;"
                "a=[x for x in registry.primary_rules(3)[0].assumptions if x.id=='A6'][0];print(AP.assumption_text_sha256(a))")
        out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, check=True,
                             env={"PYTHONHASHSEED": "321", "PATH": "/usr/bin:/bin"})
        assert out.stdout.strip() == AP.assumption_text_sha256(a) == AP.approvals()["A6"].text_sha256


class TestStressGateStillUnavailable:

    def test_reason_no_longer_says_draft_and_gate_stays_unavailable(self):
        from backend.forecast import registry as FR
        from backend.rules import gate_inputs as GI
        import datetime as dt
        import pytz
        m = FR.StressTransitionModel()
        r = m.predict()
        assert r.value is None and not r.calibrated
        assert "still DRAFT" not in r.reason and "APPROVED" in r.reason and "no calibrated" in r.reason
        fi = GI.unbuilt_forecast_input(m, pytz.timezone("Asia/Kolkata").localize(dt.datetime(2026, 11, 13, 15)))
        assert fi.value is None and fi.unavailable_reason and "STRESS_TRANSITION_3S_V1" in fi.unavailable_reason

    def test_reason_says_stale_or_draft_without_a_valid_approval(self, monkeypatch):
        from backend.forecast import registry as FR
        monkeypatch.setattr(AP, "resolve_info", lambda aid, **kw: {"approval_status": "STALE", "checked_in": ["X v9"],
                                                                   "stale_reasons": ["because"]})
        assert "STALE for X v9 (because)" in FR.StressTransitionModel().why
        monkeypatch.setattr(AP, "resolve_info", lambda aid, **kw: {"approval_status": "NONE", "checked_in": [],
                                                                   "stale_reasons": []})
        assert "DRAFT_PENDING_USER_APPROVAL" in FR.StressTransitionModel().why


def _v3():
    return next(r for r in registry.ALL_RULE_VERSIONS if r.version == 3 and r.kind == "primary")


class TestReasonNamesTheEvaluatedVersion:
    """The stress-model reason reads A6 from the EVALUATED rule version (or the
    provider's template), names it, and says which part changed when STALE."""

    def test_default_names_the_version_checked(self):
        from backend.forecast import registry as FR
        why = FR.StressTransitionModel().why
        latest = max(r.version for r in registry.ALL_RULE_VERSIONS)            # 4 since 2026-11-12
        assert "APPROVED" in why and f" v{latest}" in why

    def test_template_scope_names_every_variant_on_the_template(self):
        from backend.forecast import registry as FR
        rv = _v3()
        info = AP.resolve_info("A6", template=rv.template)
        on_t = sorted(f"{r.rule_id} v{r.version}" for r in registry.ALL_RULE_VERSIONS
                      if r.template == rv.template and any(a.id == "A6" for a in r.assumptions))
        assert info["approval_status"] == "APPROVED" and sorted(info["checked_in"]) == on_t
        assert all(n.endswith(" v3") for n in info["checked_in"])
        assert "APPROVED" in FR.StressTransitionModel(template=rv.template).why

    def test_a_later_version_with_edited_a6_does_not_change_the_v3_reason(self, monkeypatch):
        """A hypothetical later version (latest + 1; v4 is real since 2026-11-12)
        whose A6 text differs: v3 runs still read APPROVED, it reads STALE."""
        from backend.forecast import registry as FR
        rv3 = _v3()
        a6 = next(a for a in rv3.assumptions if a.id == "A6")
        edited = tuple(dataclasses.replace(a, decision=a.decision + " (edited)") if a.id == "A6" else a
                       for a in rv3.assumptions)
        nxt = max(r.version for r in registry.ALL_RULE_VERSIONS) + 1
        v4 = dataclasses.replace(rv3, version=nxt, assumptions=edited)
        monkeypatch.setattr(registry, "ALL_RULE_VERSIONS", tuple(registry.ALL_RULE_VERSIONS) + (v4,))
        assert AP.current_status("A6") == "STALE"                               # highest version: the edited one
        assert AP.current_status("A6", rule_version=rv3) == "APPROVED"
        assert "APPROVED" in FR.StressTransitionModel(rule_version=rv3).why
        why4 = FR.StressTransitionModel(rule_version=v4).why
        assert f"STALE for {rv3.rule_id} v{nxt}" in why4 and "assumption text changed" in why4
        assert not a6.decision.endswith("(edited)")                            # the registered v3 is untouched

    def test_parameter_only_change_is_reported_as_a_parameter_change(self):
        from backend.forecast import registry as FR
        rv = _v3()
        se = dataclasses.replace(rv.template.stress_event, vix_close_to_close_rise_frac=0.20)
        changed = dataclasses.replace(rv, template=dataclasses.replace(rv.template, stress_event=se))
        why = FR.StressTransitionModel(rule_version=changed).why
        assert "STALE" in why and "stress_event parameters changed" in why
        assert "text changed" not in why

    def test_mixed_states_across_variants_are_stale_and_itemised(self, monkeypatch):
        rv = _v3()
        edited = tuple(dataclasses.replace(a, title=a.title + " (edited)") if a.id == "A6" else a
                       for a in rv.assumptions)
        other = dataclasses.replace(rv, rule_id=rv.rule_id + "_EDITED", assumptions=edited)
        monkeypatch.setattr(registry, "ALL_RULE_VERSIONS", tuple(registry.ALL_RULE_VERSIONS) + (other,))
        info = AP.resolve_info("A6", template=rv.template)
        assert info["approval_status"] == "STALE"
        assert any(r.startswith(f"{other.rule_id} v3: STALE") for r in info["stale_reasons"])
        assert any(r == f"{rv.rule_id} v3: APPROVED" for r in info["stale_reasons"])

    def test_providers_pass_their_template(self):
        src = (ROOT / "backend" / "rules" / "experiment.py").read_text()
        assert 'StressTransitionModel(db, template=getattr(self, "T", None))' in src


class TestAPI:

    @pytest.fixture
    def c(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from backend.api.routes import rules as rules_routes
        from backend.db.session import get_db
        app = FastAPI()
        app.include_router(rules_routes.router, prefix="/api")
        eng = create_engine("sqlite://")
        app.dependency_overrides[get_db] = lambda: iter([sessionmaker(bind=eng)()])
        return TestClient(app)

    def test_rules_list_exposes_per_assumption_approval(self, c):
        body = c.get("/api/rules").json()
        a6 = next(a for a in body["assumptions"] if a["id"] == "A6")
        assert a6["approval_status"] == "APPROVED" and a6["status"] == "DRAFT_PENDING_USER_APPROVAL"
        assert a6["approval"]["date"] == "2026-11-12"
        a1 = next(a for a in body["assumptions"] if a["id"] == "A1")
        assert a1["approval_status"] == "NONE" and "approval" not in a1
        for v in ("1", "2", "3"):
            assert next(a for a in body["assumptions_by_version"][v] if a["id"] == "A6")["approval_status"] == "APPROVED"
        rs = {a["id"]: a for a in body["research_assumptions"]}
        # the LATEST research family is version 5's (A17): R1, R2_V5, R3.  R2_V5
        # (adx15 off only; v5 has no stress / touch / EV gates) was approved by
        # the user on 2026-11-18 (chat: "yes"); its hashed status text is unchanged
        assert set(rs) == {"R1", "R2_V5", "R3"}
        assert rs["R1"]["approval_status"] == "APPROVED" and rs["R3"]["approval_status"] == "APPROVED"
        assert rs["R2_V5"]["approval_status"] == "APPROVED"
        assert rs["R2_V5"]["approval"]["date"] == "2026-11-18"
        assert rs["R2_V5"]["status"] == "PROPOSED_RESEARCH_ASSUMPTION_PENDING_USER"
        rep = {r["assumption_id"]: r for r in body["approvals"]}
        assert set(rep) == {"A6", "R1", "R2", "R2_V5", "R3"}
        assert rep["R1"]["scope"] == "DAILYRESEARCH family only" and rep["A6"]["scope"] == "primary assumption"
        assert "not hashed" in body["approvals_note"]

    def test_rule_detail_hash_unchanged_by_the_api(self, c):
        d = c.get("/api/rules/IRON_CONDOR_V1_BALANCED?version=3").json()
        assert d["content_hash"] == PINNED_V3_PRIMARY_HASHES["IRON_CONDOR_V1_BALANCED"]
        assert "approval_status" not in json.dumps(d["canonical_json"])

    def test_frontend_shows_the_approval_column(self):
        html = (ROOT / "frontend" / "index.html").read_text()
        assert "<th>approval</th>" in html and "function trApprovalPill(a)" in html
        assert "trApprovalPill(a)" in html and "r.research_assumptions" in html and "tr-a-approvals-note" in html
