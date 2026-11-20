"""
IRON_CONDOR_V1 rule VERSION 3 (2026-11-12): version 2 (15:00:00 decision) with
the user's own risk sizing — at most 25 % of equity in contractual max loss
per trade and 25 % of equity in total open contractual risk per variant
ledger.  The user's instruction of 2026-11-12: an experienced trader with
₹2,00,000 of surplus capital they accept losing; the spec defaults (0.5 % per
trade / 2 % aggregate) could not size one NIFTY lot on any realistic equity.
A risk preference, not a performance-driven change.  Margin is not modelled.

Pins:
  1. version-3 hashes (own pins); versions 1 and 2 untouched (their pins live
     in tests/test_rules_v1.py / tests/test_rules_v2.py and are re-checked here);
  2. template IC_V1_T3 differs from IC_V1_T2 ONLY in template_id and the two
     sizing fractions (deep compare); profiles identical; assumptions =
     version 2's base + A14 (restated for v3) + A15; A15 only on version 3;
  3. paper: with the toml at paper_rule_version = 3 (the shipped value until
     version 4, 2026-11-12) the job runs version 3; paper_equity() == ₹2,00,000
     from the rules toml (named as its source);
  4. sizing on ₹2,00,000 through the evaluator's sizing function and through
     evaluate_session: ₹15,691/lot → 3 lots; ₹4,400 → 11; ₹60,000 → rejected;
     ₹40,000 already open leaves ₹10,000 → a ₹15,691 lot is refused
     (aggregate binds);
  5. registration of version 3 into a DB holding versions 1 + 2 is additive
     (INSERT only; superseded_by links v2 → v3), for the primaries and for the
     DAILY_RESEARCH_V1_1500 research family (register_research default);
  6. API: /api/rules/compare?version=3 has a diff of exactly the two sizing
     fields + template_id; /api/rules top-level assumptions carry A14 + A15;
  7. paper end to end on the shipped config: ledgers record ₹2,00,000 from the
     rules toml and a forced approval opens a multi-lot position within 25 %.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import json
import math

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import sessionmaker

from backend.db.models import Base
from backend.rules import registry
from backend.rules.evaluate import evaluate_session, size_by_risk_budget
from backend.rules.models import RULE_TABLES, RuleVersionRow, ensure_rule_triggers
from backend.rules.schema import to_plain
from backend.rules.status import Status
from backend.rules.store import register_all
from tests.test_rules_v1 import IST, PINNED_HASHES, PINNED_TEMPLATE_HASH, PRIMARY_IDS
from tests.test_rules_v2 import PINNED_V2_HASHES, PINNED_V2_TEMPLATE_HASH, _diff, _v

PINNED_V3_TEMPLATE_HASH = "ed355dec63b889a608b407c6ac2d1829a5c2af84e4628b9364c74eb373a82fed"
PINNED_V3_PRIMARY_HASHES = {
    "IRON_CONDOR_V1_RELAXED": "aa76446306ceb3eefd3462fd3dc12661d18b0762250a8d5099da92f9646bb265",
    "IRON_CONDOR_V1_BALANCED": "b9fba00f041789fafdde1de17400da8c6fa167c6b93d5be75fed87df5412101d",
    "IRON_CONDOR_V1_STRICT": "c9f71cb46f16a67955f41a9a7ddac847b5b0c2c52f52587a7bc7bb91916ab022",
}
SIZING_FIELDS = ["sizing.max_aggregate_open_risk_frac_equity", "sizing.max_loss_per_trade_frac_equity"]
EQUITY_2L = 200_000.0


def _sizing():
    return registry.get_rule("IRON_CONDOR_V1_BALANCED", 3).template.sizing


# ── 1. hashes ─────────────────────────────────────────────────────────────────

class TestHashes:

    def test_pinned_v3_hashes(self):
        got = {k: r.content_hash for k, r in _v(3).items()}
        assert {k: got[k] for k in PINNED_V3_PRIMARY_HASHES} == PINNED_V3_PRIMARY_HASHES
        assert set(got) == set(PINNED_V2_HASHES)                  # the same 12 rule_ids
        assert {r.template_hash for r in list(_v(3).values()) + list(_v(3, research=True).values())} == \
            {PINNED_V3_TEMPLATE_HASH}
        assert not set(got.values()) & (set(PINNED_V2_HASHES.values()) | set(PINNED_HASHES.values()))

    def test_v1_and_v2_unchanged(self):
        v1 = {k: r.content_hash for k, r in _v(1).items()}
        assert {k: v1[k] for k in PINNED_HASHES} == PINNED_HASHES
        assert {r.template_hash for r in _v(1).values()} == {PINNED_TEMPLATE_HASH}
        assert {k: r.content_hash for k, r in _v(2).items()} == PINNED_V2_HASHES
        assert {r.template_hash for r in _v(2).values()} == {PINNED_V2_TEMPLATE_HASH}


# ── 2. what version 3 changes ─────────────────────────────────────────────────

class TestOnlyTheSizingChanges:

    def test_template_differs_from_v2_only_in_sizing(self):
        t2 = registry.get_rule("IRON_CONDOR_V1_BALANCED", 2).template
        t3 = registry.get_rule("IRON_CONDOR_V1_BALANCED", 3).template
        assert _diff(to_plain(t2), to_plain(t3)) == SIZING_FIELDS + ["template_id"]
        assert (t2.template_id, t3.template_id) == ("IC_V1_T2", "IC_V1_T3")
        assert (t2.sizing.max_loss_per_trade_frac_equity, t3.sizing.max_loss_per_trade_frac_equity) == (0.005, 0.25)
        assert (t2.sizing.max_aggregate_open_risk_frac_equity,
                t3.sizing.max_aggregate_open_risk_frac_equity) == (0.02, 0.25)
        # everything else in sizing (whole lots, min 1, the I2 scope) and the 15:00 decision are kept
        assert dataclasses.replace(t3.sizing, max_loss_per_trade_frac_equity=0.005,
                                   max_aggregate_open_risk_frac_equity=0.02) == t2.sizing
        assert t3.entry.decision_time == "15:00:00" and t3.entry == t2.entry
        assert t3.exits == t2.exits and t3.dte == t2.dte and t3.data_quality == t2.data_quality

    @pytest.mark.parametrize("rid", list(PINNED_V2_HASHES))
    def test_everything_but_template_assumptions_description_is_identical(self, rid):
        a, b = registry.get_rule(rid, 2), registry.get_rule(rid, 3)
        assert b.profile == a.profile and b.profile_hash == a.profile_hash
        assert (b.kind, b.ablation_of) == (a.kind, a.ablation_of)
        pa, pb = a.payload(), b.payload()
        assert {k for k in pa if pa[k] != pb[k]} == {"version", "template", "assumptions", "description"}
        # shared assumptions identical; v2's A14 is restated for v3, then A15
        assert pb["assumptions"][:-2] == pa["assumptions"][:-1]
        assert [x["id"] for x in pb["assumptions"][-2:]] == ["A14", "A15"]
        assert "15:00:00" in pb["assumptions"][-2]["decision"]

    def test_a14_a15_on_the_right_versions_only(self):
        for r in registry.RULE_VERSIONS + registry.RESEARCH_VERSIONS:
            ids = {x.id for x in r.assumptions}
            assert ("A14" in ids) == (r.version >= 2), (r.rule_id, r.version)    # v4 restates it (A16 test_rules_v4)
            assert ("A15" in ids) == (r.version >= 3), (r.rule_id, r.version)
        a15 = next(x for x in registry.get_rule("IRON_CONDOR_V1_STRICT", 3).assumptions if x.id == "A15")
        assert "25 %" in a15.decision and "2026-11-12" in a15.decision
        assert "not performance-driven" in a15.decision and "Margin is NOT modelled" in a15.decision
        assert a15.status == "ACCEPTED_DEFAULT"

    def test_primaries_and_derived_variants_exist_for_v3(self):
        assert [p.rule_id for p in registry.primary_rules(3)] == list(PRIMARY_IDS)
        assert len(registry.ablation_rules(3)) == 9
        assert len(registry.research_rules(3)) == 3
        for r in registry.ablation_rules(3) + registry.research_rules(3):
            assert r.template is registry.get_rule(r.ablation_of, 3).template
        assert all(r.research.regime_id == "DAILY_RESEARCH_V1_1500" for r in registry.research_rules(3))


# ── 3. paper ──────────────────────────────────────────────────────────────────

class TestPaperOnVersion3:
    """Version 3 was the paper version until 2026-11-12, when the user moved
    paper to version 4 (A16; pinned in tests/test_rules_v4.py).  With the toml
    pointed at 3 the job still runs exactly version 3."""

    def test_paper_version_and_equity(self, monkeypatch):
        from backend.rules import paper as P
        from tests.test_s5_experiment import set_experiment_cfg
        set_experiment_cfg(monkeypatch, paper_rule_version=3)
        assert P.paper_rule_version() == 3
        assert {r.version for r in P.paper_rules()} == {3} and len(P.paper_rules()) == 12
        assert P.decision_hm() == (15, 0)
        assert P.paper_equity() == (200000.0, "rules toml [experiment].starting_equity_inr")


# ── 4. sizing on ₹2,00,000 ────────────────────────────────────────────────────

class TestSizingOn2Lakh:

    @pytest.mark.parametrize("per_lot, lots", [(15_691.0, 3), (4_400.0, 11)])
    def test_whole_lots_within_25_percent(self, per_lot, lots):
        rb = size_by_risk_budget(EQUITY_2L, per_lot, 0.0, _sizing())
        assert rb.per_trade_budget_inr == pytest.approx(50_000.0)
        assert rb.aggregate_budget_inr == pytest.approx(50_000.0)
        assert lots == math.floor(50_000 / per_lot)
        assert rb.status is None and rb.lots == lots and rb.trade_risk_inr <= 50_000.0

    def test_one_lot_over_25_percent_rejected(self):
        rb = size_by_risk_budget(EQUITY_2L, 60_000.0, 0.0, _sizing())
        assert rb.lots == 0 and rb.status == Status.REJECTED_RISK_BUDGET and "per_trade" in rb.reason

    def test_aggregate_binds(self):
        rb = size_by_risk_budget(EQUITY_2L, 15_691.0, 40_000.0, _sizing())
        assert rb.binding == "aggregate" and rb.aggregate_remaining_inr == pytest.approx(10_000.0)
        assert rb.lots == 0 and rb.status == Status.REJECTED_RISK_BUDGET
        # with ₹20,000 open the remaining ₹30,000 still fits one lot (aggregate binds, below per-trade)
        rb = size_by_risk_budget(EQUITY_2L, 15_691.0, 20_000.0, _sizing())
        assert rb.binding == "aggregate" and rb.lots == 1

    def test_v2_could_not_size_the_same_lot(self):
        v2 = registry.get_rule("IRON_CONDOR_V1_BALANCED", 2).template.sizing
        rb = size_by_risk_budget(EQUITY_2L, 15_691.0, 0.0, v2)
        assert rb.status == Status.REJECTED_RISK_BUDGET and rb.per_trade_budget_inr == pytest.approx(1_000.0)

    def _inputs_1500(self, **over):
        """The v1 evaluator fixture (all gates pass; ₹13,006.50 max loss per
        lot) moved to the 15:00 decision instant."""
        from tests.test_rules_v1 import FeatureInput, _inputs
        day = dt.date(2026, 11, 6)
        base = dict(decision_ts_ist=IST.localize(dt.datetime.combine(day, dt.time(15, 0, 0))),
                    data_ts_ist=IST.localize(dt.datetime.combine(day, dt.time(15, 0, 30))),
                    fetched_ts_ist=IST.localize(dt.datetime.combine(day, dt.time(15, 0, 50))),
                    adx15=FeatureInput(18.0, IST.localize(dt.datetime.combine(day, dt.time(14, 45))),
                                       "test_15m_bars"),
                    equity_inr=EQUITY_2L, open_risk_inr=0.0)
        base.update(over)
        return _inputs(**base)

    def test_evaluate_session_sizes_3_lots_on_2_lakh(self):
        rv = registry.get_rule("IRON_CONDOR_V1_BALANCED", 3)
        r = evaluate_session(rv, self._inputs_1500())
        assert r.gate("risk_budget").state == "passed", r.reasons()
        assert r.status == Status.APPROVED, r.reasons()
        assert r.lots == 3 == math.floor(50_000 / 13_006.5)
        # the same inputs under version 2 (0.5 % = ₹1,000): one lot is over budget
        r2 = evaluate_session(registry.get_rule("IRON_CONDOR_V1_BALANCED", 2), self._inputs_1500())
        assert r2.status == Status.REJECTED_RISK_BUDGET and r2.first_failed_gate == "risk_budget"

    def test_evaluate_session_aggregate_binds_on_the_ledger(self):
        rv = registry.get_rule("IRON_CONDOR_V1_BALANCED", 3)
        r = evaluate_session(rv, self._inputs_1500(open_risk_inr=40_000.0))
        assert r.status == Status.REJECTED_RISK_BUDGET and r.first_failed_gate == "risk_budget"
        assert "aggregate" in " ".join(r.gate("risk_budget").reasons)


# ── 5. registration into a DB holding versions 1 and 2 ────────────────────────

class TestRegistration:

    @pytest.fixture
    def S(self, tmp_path):
        eng = create_engine(f"sqlite:///{tmp_path / 'r3.db'}")
        Base.metadata.create_all(eng, tables=list(RULE_TABLES))
        ensure_rule_triggers(eng)
        return sessionmaker(bind=eng)

    def test_v3_into_a_db_holding_v1_and_v2_is_additive(self, S):
        v12 = [r for r in registry.RULE_VERSIONS if r.version <= 2]
        with S() as s:
            assert register_all(s, v12)["inserted"] == 24
            s.commit()
            before = {(r.rule_id, r.version): (r.content_hash, r.canonical_json, r.registered_at, r.superseded_by)
                      for r in s.query(RuleVersionRow)}
        with S() as s:
            res = register_all(s, [r for r in registry.RULE_VERSIONS if r.version <= 3])   # app startup
            s.commit()
            assert res == {"definitions": 36, "inserted": 12, "superseded_linked": 12}
            rows = {(r.rule_id, r.version): r for r in s.query(RuleVersionRow)}
            assert len(rows) == 36
            for k, (h, cj, reg, sup) in before.items():          # v1 / v2 content untouched
                assert (rows[k].content_hash, rows[k].canonical_json, rows[k].registered_at) == (h, cj, reg)
                if k[1] == 1:
                    assert rows[k].superseded_by == sup == rows[(k[0], 2)].content_hash
                else:
                    assert sup is None and rows[k].superseded_by == rows[(k[0], 3)].content_hash
            for rid, h in PINNED_V3_PRIMARY_HASHES.items():
                assert rows[(rid, 3)].content_hash == h and rows[(rid, 3)].superseded_by is None
                assert json.loads(rows[(rid, 3)].canonical_json)["template"]["template_id"] == "IC_V1_T3"
        with S() as s:
            assert register_all(s, [r for r in registry.RULE_VERSIONS if r.version <= 3])["inserted"] == 0
            with pytest.raises((IntegrityError, OperationalError)):
                s.execute(text("UPDATE rule_version SET canonical_json = '{}' WHERE version = 2"))

    def test_research_v3_registers_after_v1_and_v2(self, S):
        """register_research with its DEFAULT argument (every research version,
        now including v3's DAILY_RESEARCH_V1_1500 rules) into a DB holding the
        v1 + v2 research rows: 3 inserted, v2 → v3 superseded_by links."""
        from backend.rules.store import register_research
        v3_research = {r.rule_id: r.content_hash for r in registry.research_rules(3)}
        assert len(v3_research) == 3
        with S() as s:
            register_all(s)
            assert register_research(s, registry.research_rules(1) + registry.research_rules(2))["inserted"] == 6
            s.commit()
            before = {(r.rule_id, r.version): (r.content_hash, r.canonical_json, r.registered_at)
                      for r in s.query(RuleVersionRow) if r.rule_id in v3_research}
            assert len(before) == 6
        with S() as s:
            # the registry as of version 3 (v4's research rows: tests/test_rules_v4.py)
            res = register_research(s, [r for r in registry.RESEARCH_VERSIONS if r.version <= 3])
            s.commit()
            assert res["inserted"] == 3 and res["superseded_linked"] == 3
            rows = {(r.rule_id, r.version): r for r in s.query(RuleVersionRow) if r.rule_id in v3_research}
            assert len(rows) == 9
            for k, (h, cj, reg) in before.items():                    # v1 / v2 research content untouched
                assert (rows[k].content_hash, rows[k].canonical_json, rows[k].registered_at) == (h, cj, reg)
            for rid, h in v3_research.items():
                assert rows[(rid, 1)].superseded_by == rows[(rid, 2)].content_hash
                assert rows[(rid, 2)].superseded_by == h
                assert rows[(rid, 3)].content_hash == h and rows[(rid, 3)].superseded_by is None
                cj = json.loads(rows[(rid, 3)].canonical_json)
                assert cj["research"]["regime_id"] == "DAILY_RESEARCH_V1_1500"
                assert cj["template"]["template_id"] == "IC_V1_T3"
        with S() as s:
            again = register_research(s, [r for r in registry.RESEARCH_VERSIONS if r.version <= 3])
            assert again["inserted"] == 0 and again["superseded_linked"] == 0


# ── 6. API on the latest version (3) ──────────────────────────────────────────

class TestAPIVersion3:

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
        return TestClient(app)          # no lifespan: no scheduler / background jobs

    def test_compare_v3_has_only_the_sizing_diff(self, c):
        # the default is the latest version (4 since 2026-11-12: tests/test_rules_v4.py)
        body = c.get("/api/rules/compare", params={"version": 3}).json()
        assert body["version"] == 3 and body["previous_version"] == 2
        assert body["template_id"] == "IC_V1_T3" and body["template_hash"] == PINNED_V3_TEMPLATE_HASH
        assert {d["field"] for d in body["template_diff_vs_previous"]} == set(SIZING_FIELDS) | {"template_id"}
        assert body["decision_time"] == "15:00:00"

    def test_rules_list_latest_assumptions_include_a14_a15(self, c):
        lst = c.get("/api/rules").json()
        assert lst["paper_rule_version"] == 6                     # v4 2026-11-12, v5 2026-11-18 (A17), v6 2026-11-20 (A18)
        top = {a["id"] for a in lst["assumptions"]}
        assert {"A14", "A15"} <= top
        assert {a["id"] for a in lst["assumptions_by_version"]["3"]} >= {"A14", "A15"}
        assert "A15" not in {a["id"] for a in lst["assumptions_by_version"]["2"]}


# ── 7. paper end to end on the SHIPPED config (no equity monkeypatch) ─────────

class TestPaperJobShippedConfig:

    def test_paper_ledger_takes_2_lakh_from_the_toml_and_opens_multi_lot(self, tmp_path):
        """run_paper_evaluation with the shipped rules toml: version 3, ₹2,00,000
        from [experiment].starting_equity_inr (named on every ledger), and a
        forced approval (test double; the real gates still run) opens a
        multi-lot shadow position whose total contractual max loss fits 25 %."""
        from backend.rules.paper import run_paper_evaluation
        from tests.test_s5_experiment import ForceApprove, TestPaperJob, _engine, _q
        eng = _engine(tmp_path, "paper_v3.db")
        day = dt.date(2026, 11, 11)
        TestPaperJob()._live_day(eng, day, at=dt.time(15, 0))
        # version 3 named explicitly (the shipped paper version is 4 since 2026-11-12; the
        # equity still comes from the shipped toml — no monkeypatch)
        v3 = [r for r in registry.RULE_VERSIONS if r.version == 3]
        out = run_paper_evaluation(eng, now=IST.localize(dt.datetime(2026, 11, 11, 15, 2)), wait_s=0,
                                   rules=v3, evaluator=ForceApprove({"IRON_CONDOR_V1_BALANCED"}))
        assert out["rule_version"] == 3 and len(out["variants"]) == 12
        assert "SHADOW position" in out["variants"]["IRON_CONDOR_V1_BALANCED"], out
        led = _q(eng, "SELECT DISTINCT version, initial_equity_inr, equity_source FROM shadow_ledger "
                      "WHERE mode = 'paper'")
        assert led == [(3, 200000.0, "rules toml [experiment].starting_equity_inr")]
        assert _q(eng, "SELECT COUNT(*) FROM shadow_ledger WHERE mode = 'paper'")[0][0] == 12
        pos = _q(eng, "SELECT rule_id, version, lots, max_contractual_loss_inr FROM shadow_position "
                      "WHERE mode = 'paper'")
        assert len(pos) == 1
        rid, ver, lots, total = pos[0]
        assert (rid, ver) == ("IRON_CONDOR_V1_BALANCED", 3)
        per_lot = total / lots
        assert lots > 1 and lots == math.floor(50_000 / per_lot) and total <= 50_000
