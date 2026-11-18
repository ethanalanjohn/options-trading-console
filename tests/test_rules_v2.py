"""
IRON_CONDOR_V1 rule VERSION 2 (2026-11-12): the decision moves from 10:00:00 to
15:00:00 IST on the user's instruction ("can we move it from 10 to 3pm since my
laptop wont be open usual at 10") — an operational reason, not performance.

Pins:
  1. version-2 hashes (own pins); version 1 untouched (its pins live in
     tests/test_rules_v1.py and still pass);
  2. template IC_V1_T2 differs from IC_V1_T1 ONLY in entry.decision_time (and
     its template_id); profiles are the very same; assumptions = version 1's
     + A14 (version-2 only), version 1 does not carry A14;
  3. ablations / NOADX15 / DAILYRESEARCH are derived per primary, so every v2
     variant exists; v2 DAILYRESEARCH differs from v1 DAILYRESEARCH only in the
     template, the version, the A14 assumption and the regime's result note;
  4. loader invariants: `extends` (unknown base, cycle), `version_assumptions`
     (duplicate id, orphan version, required version), [experiment] not hashed;
  5. registration into a DB that already holds version 1 is additive (INSERT
     only; superseded_by links v1 → v2 through the one writable column);
  6. paper: with paper_rule_version = 2 (pinned in the tests that need it:
     the shipped paper version is 3 since 2026-11-12, see test_rules_v3.py)
     only version 2 is evaluated, at 15:00, into fresh ledgers; a version-1
     open paper position keeps being marked with its own version; a late run
     (laptop opens at 15:20) is rejected honestly;
  7. API: /rules/compare defaults to the latest version; ?version=2 reports
     the decision-time template diff vs version 1; ?version=1 still works.
"""
from __future__ import annotations

import copy
import dataclasses
import datetime as dt
import json
import tomllib

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import sessionmaker

from backend.db.models import Base
from backend.rules import registry
from backend.rules.models import RULE_TABLES, RuleVersionRow, ensure_rule_triggers
from backend.rules.registry import load_definitions
from backend.rules.schema import RuleDefinitionError, to_plain
from backend.rules.store import register_all, register_research
from tests.test_rules_v1 import PINNED_HASHES, PINNED_TEMPLATE_HASH, PRIMARY_IDS
from tests.test_s5_experiment import EQUITY, IST, LATEST, ForceApprove, TestPaperJob, _engine, _q, set_experiment_cfg

PINNED_V2_TEMPLATE_HASH = "85e3b20078e06945ae9019dcf271e21ae61c1ed50d5931924e4d350387b10ca4"
PINNED_V2_HASHES = {
    "IRON_CONDOR_V1_RELAXED": "c64e534ad156713e21bf758587e7bd4c472697b4a0dddf72aedabd8fe3753832",
    "IRON_CONDOR_V1_BALANCED": "e079000eb4f3511c7463e45352fc51b7896cfc67bc14647d4473dc2541a189c0",
    "IRON_CONDOR_V1_STRICT": "5667eef65e4121f1a4d520ab88ac95b2da99ad1dc73be4df51df805357b5eabb",
    "IRON_CONDOR_V1_RELAXED_NOEV": "9022c288c7fd1d4114b0a792e84bdc3af85a27178466423d986889a537faf642",
    "IRON_CONDOR_V1_BALANCED_NOEV": "54766a94f1cfc11ff093e1a6e3e21e7560d7b6c521b107d376a37bd4a990ce19",
    "IRON_CONDOR_V1_STRICT_NOEV": "d935dbe5a4a3dae2e0dc8113c08598fd2a0dbdfcd1ee414ab522ff50b5376271",
    "IRON_CONDOR_V1_RELAXED_NOFORECAST": "a7af924421c59cda540a8573a8867ff6774d55323acc67b8b77c50a4c0f02b4d",
    "IRON_CONDOR_V1_BALANCED_NOFORECAST": "caca38bc037cc046eb74158bfedd8bade6632c1f9908a8cc0647d876f42a7050",
    "IRON_CONDOR_V1_STRICT_NOFORECAST": "e8575c7c9b5b53ab715c4566711ff56720fd6101ef38ef3202546dda596e8078",
    "IRON_CONDOR_V1_RELAXED_NOFORECAST_NOADX15": "241aa3ff3208af519efb092e8bf792f6924782575a388259f12294ddf556fa05",
    "IRON_CONDOR_V1_BALANCED_NOFORECAST_NOADX15": "f85c46eacab296213d260cc0d32fffcc68e75c9f625a6afd409fb2d1ebab20ce",
    "IRON_CONDOR_V1_STRICT_NOFORECAST_NOADX15": "6e1a85fc4cb6109907f0a98830faf9883abd5f4e5c77b765616dd163fcf76667",
}
PINNED_V2_RESEARCH_HASHES = {
    "IRON_CONDOR_V1_RELAXED_DAILYRESEARCH": "02fbfacb4964959e88b4255b7f87b158e1a86ee22bc693af7cceac91398fcade",
    "IRON_CONDOR_V1_BALANCED_DAILYRESEARCH": "f4e2e94e02a7b9dbc8ce1f461294c1e833c3313c98a60eda3260070f27566085",
    "IRON_CONDOR_V1_STRICT_DAILYRESEARCH": "29e33a897e8eab2a89a47e63ae2069e57120157441eceea42827690e18ecbbe7",
}
V1_RESEARCH_IDS = tuple(PINNED_V2_RESEARCH_HASHES)
# the other six version-1 hashes (S4 NOADX15 + Review-B DAILYRESEARCH), recorded
# BEFORE version 2 was added: version 2 must not move them either
PINNED_V1_EXTRA_HASHES = {
    "IRON_CONDOR_V1_RELAXED_NOFORECAST_NOADX15": "48206c09c7ed53153adea03055d3f644bfb939bfbd5110b00027c365700851db",
    "IRON_CONDOR_V1_BALANCED_NOFORECAST_NOADX15": "4c6ab2d4741a8756e4e0cac82a2e03216fcd5f0c0e7f9ff22583c276915e8879",
    "IRON_CONDOR_V1_STRICT_NOFORECAST_NOADX15": "388711434908d94dd01d276f114feadc49ec79e74d45db669588efe5b40641c4",
    "IRON_CONDOR_V1_RELAXED_DAILYRESEARCH": "5405041996ef3d43801108a282d69c94f2af7eec561440a1bc4371936d654a33",
    "IRON_CONDOR_V1_BALANCED_DAILYRESEARCH": "250d612a6ac3c1fcad207f985ede1d22a3f08f548336cce8a46337c61b995f84",
    "IRON_CONDOR_V1_STRICT_DAILYRESEARCH": "ecd39e9bfb59ec454c7b7ce6fab120d88d4a14ffb97f29acb76f4ab1626f824c",
}


def _raw() -> dict:
    with open(registry.IRON_CONDOR_V1_FILE, "rb") as fh:
        return tomllib.load(fh)


def _v(version: int, research: bool = False):
    src = registry.RESEARCH_VERSIONS if research else registry.RULE_VERSIONS
    return {r.rule_id: r for r in src if r.version == version}


def _diff(a, b, path=""):
    out = []
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(set(a) | set(b)):
            out += _diff(a.get(k), b.get(k), f"{path}.{k}" if path else k)
    elif a != b:
        out.append(path)
    return out


# ── 1. hashes ─────────────────────────────────────────────────────────────────

class TestHashes:

    def test_pinned_v2_hashes(self):
        got = {k: r.content_hash for k, r in _v(2).items()}
        assert got == PINNED_V2_HASHES
        assert {k: r.content_hash for k, r in _v(2, research=True).items()} == PINNED_V2_RESEARCH_HASHES
        assert {r.template_hash for r in list(_v(2).values()) + list(_v(2, True).values())} == \
            {PINNED_V2_TEMPLATE_HASH}

    def test_v1_untouched(self):
        got = {k: r.content_hash for k, r in _v(1).items()}
        assert {k: got[k] for k in PINNED_HASHES} == PINNED_HASHES
        assert {r.template_hash for r in _v(1).values()} == {PINNED_TEMPLATE_HASH}
        all_v1 = {**got, **{k: r.content_hash for k, r in _v(1, research=True).items()}}
        assert len(all_v1) == 15
        assert {k: all_v1[k] for k in PINNED_V1_EXTRA_HASHES} == PINNED_V1_EXTRA_HASHES
        assert set(_v(1)) == set(_v(2))                       # the same 12 rule_ids in each version
        assert not set(PINNED_V2_HASHES.values()) & set(PINNED_HASHES.values())

    def test_experiment_block_is_not_hashed(self):
        raw = _raw()
        # the shipped paper version is a registered version (3 since 2026-11-12, pinned in test_rules_v3)
        assert raw["experiment"]["paper_rule_version"] in {r.version for r in registry.RULE_VERSIONS}
        from backend.rules.paper import paper_rule_version
        assert raw["experiment"]["paper_rule_version"] == paper_rule_version()   # == 4: test_rules_v4
        alt = copy.deepcopy(raw)
        alt["experiment"]["paper_rule_version"] = 1
        alt["experiment"]["starting_equity_inr"] = 123.0
        a = {(r.rule_id, r.version): r.content_hash for r in load_definitions(raw)}
        b = {(r.rule_id, r.version): r.content_hash for r in load_definitions(alt)}
        del alt["experiment"]
        c = {(r.rule_id, r.version): r.content_hash for r in load_definitions(alt)}
        assert a == b == c


# ── 2. what version 2 changes ─────────────────────────────────────────────────

class TestOnlyTheDecisionTimeChanges:

    def test_template_differs_only_in_decision_time(self):
        t1, t2 = registry.get_rule("IRON_CONDOR_V1_BALANCED", 1).template, \
            registry.get_rule("IRON_CONDOR_V1_BALANCED", 2).template
        assert _diff(to_plain(t1), to_plain(t2)) == ["entry.decision_time", "template_id"]
        assert (t1.entry.decision_time, t2.entry.decision_time) == ("10:00:00", "15:00:00")
        assert (t1.template_id, t2.template_id) == ("IC_V1_T1", "IC_V1_T2")
        # the time exit, the DTE window and I6's 60 s bound are unchanged
        assert t2.exits.time_exit_time == "15:00:00"
        assert t2.exits.time_exit_session == "last_trading_session_before_expiry"
        assert (t2.dte.window_min_days, t2.dte.window_max_days) == (11, 17)
        assert t2.data_quality.max_quote_age_s == 60

    @pytest.mark.parametrize("rid", list(PINNED_V2_HASHES))
    def test_everything_but_template_assumptions_description_is_identical(self, rid):
        a, b = registry.get_rule(rid, 1), registry.get_rule(rid, 2)
        assert b.profile == a.profile and b.profile_hash == a.profile_hash
        assert (b.kind, b.ablation_of) == (a.kind, a.ablation_of)
        pa, pb = a.payload(), b.payload()
        assert {k for k in pa if pa[k] != pb[k]} == {"version", "template", "assumptions", "description"}
        assert pb["assumptions"][:-1] == pa["assumptions"]
        a14 = pb["assumptions"][-1]
        assert a14["id"] == "A14" and "15:00:00" in a14["decision"]
        assert "NOT a performance-driven change" in a14["decision"] and "2026-11-12" in a14["decision"]
        assert "supersedes" in a14["decision"] and "I6" in a14["decision"]
        assert "A14" not in {x.id for x in a.assumptions}
        assert (a.created_at, b.created_at) == ("2026-11-11", "2026-11-12")      # metadata, not hashed

    def test_primaries_share_one_template_and_profiles_differ_only_in_thresholds(self):
        prims = registry.primary_rules(2)
        assert [p.rule_id for p in prims] == list(PRIMARY_IDS)
        assert len({p.template_hash for p in prims}) == 1
        assert [p.profile.profile_id for p in prims] == ["RELAXED_P1", "BALANCED_P1", "STRICT_P1"]

    def test_ablations_derived_for_version_2(self):
        abl = {r.rule_id: r for r in registry.ablation_rules(2)}
        assert set(abl) == set(PINNED_V2_HASHES) - set(PRIMARY_IDS)
        for rid, r in abl.items():
            prim = registry.get_rule(r.ablation_of, 2)
            assert r.template is prim.template and r.version == 2
            assert r.assumptions == prim.assumptions

    def test_dailyresearch_v2_differs_from_v1_only_as_documented(self):
        for rid in V1_RESEARCH_IDS:
            a = next(r for r in registry.RESEARCH_VERSIONS if r.rule_id == rid and r.version == 1)
            b = next(r for r in registry.RESEARCH_VERSIONS if r.rule_id == rid and r.version == 2)
            assert b.template is registry.get_rule(b.ablation_of, 2).template
            assert b.profile == a.profile
            ra, rb = to_plain(a.research), to_plain(b.research)
            assert _diff(ra, rb) == ["regime_id", "result_note"]
            assert "15:00 intraday rule" in rb["result_note"] and "10:00 intraday rule" in ra["result_note"]
            assert [x.id for x in b.assumptions] == [x.id for x in a.assumptions[:-3]] + ["A14", "R1", "R2", "R3"]
            assert a.research.regime_id == "DAILY_RESEARCH_V1"          # version 1's regime is unchanged
        assert all(r.research is None for r in registry.RULE_VERSIONS)  # never run by default / on paper


# ── 3. loader invariants ──────────────────────────────────────────────────────

class TestLoader:

    def test_extends_unknown_base(self):
        raw = _raw()
        raw["templates"]["IC_V1_T2"]["extends"] = "NOPE"
        with pytest.raises(RuleDefinitionError, match="extends unknown 'NOPE'"):
            load_definitions(raw)

    def test_extends_cycle(self):
        raw = _raw()
        raw["templates"]["IC_V1_T1"] = dict(raw["templates"]["IC_V1_T1"], extends="IC_V1_T2")
        with pytest.raises(RuleDefinitionError, match="circular extends"):
            load_definitions(raw)

    def test_extends_strips_the_key_and_materialises(self):
        raw = _raw()
        assert "extends" in raw["templates"]["IC_V1_T2"]
        t2 = registry.get_rule("IRON_CONDOR_V1_STRICT", 2).template
        assert "extends" not in json.dumps(to_plain(t2))
        # an override of a nested table merges key by key (entry keeps its other keys)
        assert t2.entry.sell_at == "bid" and t2.entry.credit_cost_basis == "round_trip_estimate"

    def test_extends_unknown_key_still_refused(self):
        raw = _raw()
        raw["templates"]["IC_V1_T2"]["entry"]["decision_tme"] = "15:00:00"
        with pytest.raises(RuleDefinitionError):
            load_definitions(raw)

    def test_version_assumption_duplicate_id_refused(self):
        raw = _raw()
        raw["version_assumptions"].append(dict(raw["version_assumptions"][0]))
        with pytest.raises(RuleDefinitionError, match="duplicate id A14"):
            load_definitions(raw)
        raw = _raw()
        raw["version_assumptions"][0]["id"] = "I6"                  # clashes with a shared assumption
        with pytest.raises(RuleDefinitionError, match="duplicate id I6"):
            load_definitions(raw)

    def test_version_assumption_needs_an_existing_version(self):
        raw = _raw()
        raw["version_assumptions"][0]["version"] = 7
        with pytest.raises(RuleDefinitionError, match="no primary rule has version"):
            load_definitions(raw)
        raw = _raw()
        del raw["version_assumptions"][0]["version"]
        with pytest.raises(RuleDefinitionError, match="integer `version` is required"):
            load_definitions(raw)

    def test_primaries_of_v2_on_different_templates_refused(self):
        raw = _raw()
        raw["rules"][3]["template"] = "IC_V1_T1"                     # RELAXED v2 back on the 10:00 template
        with pytest.raises(RuleDefinitionError, match="version 2: primary rules do not share one template"):
            load_definitions(raw)

    def test_research_family_versions_key_selects_primaries(self):
        raw = _raw()
        # versions 1-4 only (version 5, A17, has its own regime: deriving a v1-v4
        # regime onto v5 fails the regime/gates check before the duplicate one)
        raw["rules"] = [r for r in raw["rules"] if r["version"] <= 4]
        raw["version_assumptions"] = [a for a in raw["version_assumptions"] if a["version"] <= 4]
        raw["research_families"] = [f for f in raw["research_families"] if 5 not in f.get("versions", [])]
        for fam in raw["research_families"]:
            fam.pop("versions")
        with pytest.raises(RuleDefinitionError, match="duplicate"):   # both families on both versions
            load_definitions(raw)


# ── 4. registration into an existing database ─────────────────────────────────

class TestRegistration:

    @pytest.fixture
    def S(self, tmp_path):
        eng = create_engine(f"sqlite:///{tmp_path / 'r.db'}")
        Base.metadata.create_all(eng, tables=list(RULE_TABLES))
        ensure_rule_triggers(eng)
        return sessionmaker(bind=eng)

    def test_v2_into_a_db_holding_v1_is_additive(self, S):
        v1 = [r for r in registry.RULE_VERSIONS if r.version == 1]
        v1_v2 = [r for r in registry.RULE_VERSIONS if r.version <= 2]   # the registry as of version 2
        with S() as s:
            assert register_all(s, v1)["inserted"] == 12
            s.commit()
            before = {(r.rule_id, r.version): (r.content_hash, r.canonical_json, r.registered_at)
                      for r in s.query(RuleVersionRow)}
        with S() as s:
            res = register_all(s, v1_v2)                           # startup registration when v2 shipped
            s.commit()
            assert res == {"definitions": 24, "inserted": 12, "superseded_linked": 12}
            rows = {(r.rule_id, r.version): r for r in s.query(RuleVersionRow)}
            assert len(rows) == 24
            for k, (h, cj, reg) in before.items():                # version-1 rows: content untouched
                assert (rows[k].content_hash, rows[k].canonical_json, rows[k].registered_at) == (h, cj, reg)
                assert rows[k].superseded_by == rows[(k[0], 2)].content_hash
            for rid, h in PINNED_V2_HASHES.items():
                assert rows[(rid, 2)].content_hash == h and rows[(rid, 2)].superseded_by is None
                assert rows[(rid, 2)].created_at == "2026-11-12"
        with S() as s:
            assert register_all(s, v1_v2) == {"definitions": 24, "inserted": 0, "superseded_linked": 0}
            with pytest.raises((IntegrityError, OperationalError)):
                s.execute(text("UPDATE rule_version SET canonical_json = '{}' WHERE version = 1"))

    def test_research_v2_registers_after_v1(self, S):
        with S() as s:
            register_all(s)
            assert register_research(s, registry.research_rules(1))["inserted"] == 3
            s.commit()
            res = register_research(s, registry.research_rules(1) + registry.research_rules(2))
            s.commit()
            assert res["inserted"] == 3 and res["superseded_linked"] == 3
            rows = {(r.rule_id, r.version): r for r in s.query(RuleVersionRow)
                    if r.rule_id.endswith("_DAILYRESEARCH")}
            for rid, h in PINNED_V2_RESEARCH_HASHES.items():
                assert rows[(rid, 2)].content_hash == h
                assert rows[(rid, 1)].superseded_by == h
                assert json.loads(rows[(rid, 1)].canonical_json)["research"]["regime_id"] == "DAILY_RESEARCH_V1"


# ── 5. paper on version 2 ─────────────────────────────────────────────────────

class TestPaperOnVersion2:

    def test_paper_rules_are_version_2_only(self, monkeypatch):
        from backend.rules import paper as P
        set_experiment_cfg(monkeypatch, paper_rule_version=2)
        assert P.paper_rule_version() == 2
        rvs = P.paper_rules()
        assert len(rvs) == 12 and {r.version for r in rvs} == {2}
        assert len({r.template_hash for r in rvs}) == 1
        assert P.decision_hm() == (15, 0)

    def test_capture_entries_use_the_paper_template(self):
        import backend.main as main_mod
        from backend.rules.paper import paper_rules
        w = paper_rules()[0].template.dte
        assert (w.window_min_days, w.window_max_days) == (11, 17)
        assert "paper_rules" in main_mod.decision_capture_entries.__code__.co_names

    @pytest.mark.parametrize("bad, why", [(9, "has no primary rule"), ("x", "is not an integer")])
    def test_bad_paper_rule_version_falls_back_to_latest(self, monkeypatch, caplog, bad, why):
        from backend.rules import paper as P
        monkeypatch.setattr(registry, "load_model_config", lambda *a, **k: {"experiment": {"paper_rule_version": bad}})
        assert P.paper_rule_version() == LATEST and why in caplog.text

    def test_unset_paper_rule_version_is_the_latest(self, monkeypatch):
        from backend.rules import paper as P
        monkeypatch.setattr(registry, "load_model_config", lambda *a, **k: {"experiment": {}})
        assert P.paper_rule_version() == LATEST

    def test_explicit_version_1_still_selectable(self, monkeypatch):
        from backend.rules import paper as P
        monkeypatch.setattr(registry, "load_model_config", lambda *a, **k: {"experiment": {"paper_rule_version": 1}})
        assert {r.version for r in P.paper_rules()} == {1} and P.decision_hm() == (10, 0)

    def test_mixed_template_rules_refused(self, tmp_path):
        from backend.rules.paper import run_paper_evaluation
        eng = _engine(tmp_path, "mix.db")
        out = run_paper_evaluation(eng, now=IST.localize(dt.datetime(2026, 11, 2, 15, 3)), wait_s=0,
                                   rules=[registry.get_rule("IRON_CONDOR_V1_BALANCED", 1),
                                          registry.get_rule("IRON_CONDOR_V1_BALANCED", 2)])
        assert out["skipped"] == "rule versions on different templates"
        assert _q(eng, "SELECT COUNT(*) FROM rule_evaluation")[0][0] == 0

    def test_v1_position_keeps_being_marked_while_v2_is_on_paper(self, tmp_path, monkeypatch):
        """A version-1 paper position (opened at 10:00) is marked with version
        1's exits; the 15:00 version-2 evaluation writes FRESH ledgers and
        leaves the version-1 ledgers and evaluations untouched."""
        from backend.rules import paper as P
        monkeypatch.setattr(P, "paper_equity", lambda: (EQUITY, "test fixture"))
        set_experiment_cfg(monkeypatch, paper_rule_version=2)        # version 2 on paper
        eng = _engine(tmp_path, "both.db")
        day = dt.date(2026, 11, 2)
        job = TestPaperJob()
        job._live_day(eng, day, at=dt.time(10, 0))
        v1 = registry.get_rule("IRON_CONDOR_V1_BALANCED", 1)
        out1 = P.run_paper_evaluation(eng, now=IST.localize(dt.datetime(2026, 11, 2, 10, 3)), wait_s=0,
                                      rules=[v1], evaluator=ForceApprove({"IRON_CONDOR_V1_BALANCED"}))
        assert out1["rule_version"] == 1 and "SHADOW position" in out1["variants"]["IRON_CONDOR_V1_BALANCED"]
        snap_v1 = _q(eng, "SELECT * FROM rule_evaluation ORDER BY id")
        led_v1 = _q(eng, "SELECT * FROM shadow_ledger ORDER BY id")
        # version 2 at 15:00 (default paper rules), fresh ledgers per (rule_id, version)
        job._live_day(eng, day, sid0=300, at=dt.time(15, 0))
        out2 = P.run_paper_evaluation(eng, now=IST.localize(dt.datetime(2026, 11, 2, 15, 3)), wait_s=0)
        assert out2["rule_version"] == 2 and len(out2["variants"]) == 12
        assert _q(eng, "SELECT * FROM rule_evaluation WHERE version = 1 ORDER BY id") == snap_v1
        assert _q(eng, "SELECT * FROM shadow_ledger WHERE version = 1 ORDER BY id") == led_v1
        assert _q(eng, "SELECT COUNT(*) FROM shadow_ledger WHERE version = 2")[0][0] == 12
        assert {r[0] for r in _q(eng, "SELECT decision_ts_ist FROM rule_evaluation WHERE version = 2")} == \
            {"2026-11-02T15:00:00+05:30"}
        # the open version-1 position is still marked (its own rule version via content_hash)
        pid, expiry, legs_json = _q(eng, "SELECT id, expiry, legs_json FROM shadow_position WHERE version = 1")[0]
        legs = json.loads(legs_json)["legs"]
        with eng.begin() as c:
            ts = IST.localize(dt.datetime(2026, 11, 2, 15, 15, 3))
            c.execute(text("INSERT INTO chain_snapshot (id, ts_utc, ts_ist, symbol, expiry, spot, status) VALUES "
                           "(990, 'u990', :t, 'NIFTY', :e, 25000.0, 'ok')"), {"t": ts.isoformat(), "e": expiry})
            for l in legs:
                c.execute(text("INSERT INTO chain_row (snapshot_id, strike, opt_type, bid, ask) VALUES "
                               "(990, :k, :o, 0.05, 0.1)"), {"k": l["strike"], "o": l["opt_type"]})
        m = P.run_paper_marks(eng, now=IST.localize(dt.datetime(2026, 11, 2, 15, 16)), wait_s=0)
        assert m["positions"][pid]["rule_id"] == "IRON_CONDOR_V1_BALANCED"
        assert m["positions"][pid]["status"] == "closed" and m["positions"][pid]["exit_reason"] == "profit_target"
        assert _q(eng, "SELECT version FROM shadow_position WHERE id = :p", p=pid)[0][0] == 1
        # the Today card shows both versions, the paper one flagged
        from backend.rules import reports as R
        lat = R.paper_latest(eng)
        assert lat["paper_rule_version"] == 2 and lat["decision_rule"].startswith("15:00 IST")
        flags = {(v["rule_id"], v["version"]): v["paper_active"] for v in lat["variants"]}
        assert flags[("IRON_CONDOR_V1_BALANCED", 1)] is False and flags[("IRON_CONDOR_V1_BALANCED", 2)] is True

    @pytest.mark.parametrize("snap_at, status, why", [
        # 15:19 (laptop opened 15:20, the late full pass): outside the live
        # picker's 15-min window → no chain at all: a data-quality rejection
        # naming the missing decision-window snapshot (was REJECTED_DTE
        # "listed DTEs: none" — the wrong cause)
        (dt.time(15, 19), "REJECTED_DATA_QUALITY", "inside the decision window 14:45"),
        # 15:10 (opened ~15:10): a chain exists but is ~600 s after the decision → I6
        (dt.time(15, 10), "REJECTED_DATA_QUALITY", "after the decision"),
    ])
    def test_laptop_opens_late_evaluation_is_rejected_honestly(self, tmp_path, snap_at, status, why):
        """Startup catch-up: the eval job fires late (misfire_grace_time=None);
        the capture is skipped (past its window) and the only chain is the late
        full pass's.  Every variant is REJECTED (no position, no fill), with
        the decision instant still recorded as 15:00:00."""
        from backend.rules.paper import run_paper_evaluation
        eng = _engine(tmp_path, "late.db")
        TestPaperJob()._live_day(eng, dt.date(2026, 11, 2), at=snap_at)
        out = run_paper_evaluation(eng, now=IST.localize(dt.datetime(2026, 11, 2, 15, 21)), wait_s=0)
        st = _q(eng, "SELECT status, first_failed_gate, decision_ts_ist, reasons_json FROM rule_evaluation "
                     "WHERE mode = 'paper'")
        from backend.rules.paper import paper_rules
        assert len(st) == len(paper_rules()) and {s[0] for s in st} == {status}
        assert all(why in s[3] for s in st), st[0][3][:400]
        assert {s[2] for s in st} == {"2026-11-02T15:00:00+05:30"}            # never re-timed to 15:21
        assert _q(eng, "SELECT COUNT(*) FROM shadow_position")[0][0] == 0
        assert all("SHADOW position" not in v for v in out["variants"].values())

    def test_entry_is_never_on_the_time_exit_session(self):
        """Time exit = 15:00 on the last session before expiry — the same clock
        time as the v2 entry.  With calendar DTE >= 11 the entry session is
        never the time-exit session: over every weekday of 2026 and every DTE in
        the window, the holding horizon has >= 2 sessions (D < E)."""
        from backend.feed.calendar import is_trading_day
        from backend.rules.gate_inputs import holding_horizon_sessions
        t = registry.get_rule("IRON_CONDOR_V1_STRICT", 2).template
        assert t.exits.time_exit_time == t.entry.decision_time == "15:00:00"
        days = [dt.date(2026, 1, 1) + dt.timedelta(n) for n in range(400)]
        sessions = [d for d in days if is_trading_day(d)]
        hs = []
        for D in sessions[:250]:
            for dte in range(t.dte.window_min_days, t.dte.window_max_days + 1):
                h, why = holding_horizon_sessions(D, D + dt.timedelta(dte), sessions)
                assert h is not None, why
                hs.append(h)
        assert min(hs) >= 2


# ── 6. API ────────────────────────────────────────────────────────────────────

class TestAPI:

    def test_compare_defaults_to_latest_and_reports_the_template_diff(self, monkeypatch):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from backend.api.routes import rules as rules_routes
        from backend.db.session import get_db

        app = FastAPI()
        app.include_router(rules_routes.router, prefix="/api")
        eng = create_engine("sqlite://")
        app.dependency_overrides[get_db] = lambda: iter([sessionmaker(bind=eng)()])
        c = TestClient(app)
        latest = c.get("/api/rules/compare").json()                   # default: the latest version
        assert latest["version"] == LATEST and latest["previous_version"] == LATEST - 1
        assert latest["template_hash"] == registry.primary_rules(LATEST)[0].template_hash
        body = c.get("/api/rules/compare", params={"version": 2}).json()
        assert body["version"] == 2 and body["decision_time"] == "15:00:00" and body["template_id"] == "IC_V1_T2"
        assert body["template_hash"] == PINNED_V2_TEMPLATE_HASH and body["previous_version"] == 1
        assert {d["field"] for d in body["template_diff_vs_previous"]} == {"entry.decision_time", "template_id"}
        v1 = c.get("/api/rules/compare", params={"version": 1}).json()
        assert v1["version"] == 1 and v1["template_hash"] == PINNED_TEMPLATE_HASH
        assert v1["template_diff_vs_previous"] is None
        lst = c.get("/api/rules").json()
        from backend.rules.paper import paper_rule_version
        assert lst["paper_rule_version"] == paper_rule_version()
        assert {a["id"] for a in lst["assumptions_by_version"]["2"]} >= {"A14", "I6"}
        assert "A14" not in {a["id"] for a in lst["assumptions_by_version"]["1"]}
