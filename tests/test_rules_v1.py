"""
tests/test_rules_v1.py — IRON_CONDOR_V1 rule store, decision log and evaluator (S1).

  1. definitions: three primaries share one template hash and differ only in
     profile threshold fields; ablations copy their primary's thresholds and
     only switch gates off; strict loading refuses malformed definitions
  2. hashing: pinned version-1 hashes, stable across processes, any change
     changes the hash
  3. store immutability: unchanged re-register is a no-op, a changed
     definition under the same version raises, triggers refuse UPDATE/DELETE,
     superseded_by is set once on a version bump
  4. DTE selector: 11–17 window inclusive, closest, tie → later, calendar days
     from the decision date, none → REJECTED_DTE
  5. risk budget: 0.5 % per trade, 2 % aggregate, whole lots, one lot over →
     REJECTED_RISK_BUDGET
  6. evaluator: fixed gate order, first failing status, every gate recorded;
     unavailable inputs give the right UNAVAILABLE status; ablations
  7. decision log: UNIQUE (rule_id, version, mode, experiment_id, session_date)
     including experiment_id NULL; append-only
  8. additive table creation on an old-schema SQLite file
  9. GET /api/rules, /api/rules/{rule_id}, /api/rules/compare; startup registration
 10. recommendation conflict fix: API + frontend source
"""
from __future__ import annotations

import copy
import dataclasses
import datetime as dt
import json
import pathlib
import re
import subprocess
import sys
import tomllib

import pytest
import pytz
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import sessionmaker

from backend.db.models import Base
from backend.rules import registry
from backend.rules.evaluate import (
    GATE_ORDER, Candidate, EvaluationInputs, EventWindowInput, FeatureInput, ForecastInput, LegQuote,
    condor_max_loss_per_lot, evaluate_session, select_expiry, size_by_risk_budget,
)
from backend.rules.models import RULE_TABLES, RuleEvaluationRow, RuleVersionRow
from backend.rules.schema import EntryProfile, RuleDefinitionError, RuleVersion, TOGGLEABLE_GATES
from backend.rules.status import Status
from backend.rules.store import (
    RuleVersionConflict, record_evaluation, register, register_all,
)

ROOT = pathlib.Path(__file__).resolve().parents[1]
IST = pytz.timezone("Asia/Kolkata")
PRIMARY_IDS = ("IRON_CONDOR_V1_RELAXED", "IRON_CONDOR_V1_BALANCED", "IRON_CONDOR_V1_STRICT")

# Pinned: version-1 definitions must never change.  If one of these fails,
# a registered rule was edited in place — restore it and add version 2.
PINNED_TEMPLATE_HASH = "9fcb0d1e4d0f407b40f3a3bc304754932ea000f8df1dcd6c3d95dd4411ccae7b"
PINNED_HASHES = {
    "IRON_CONDOR_V1_RELAXED": "d284ebbd9984b4647f21b59a977bda1ed8155812c320932311efc1d88f53ffc8",
    "IRON_CONDOR_V1_BALANCED": "a741109c10972edd8e6318fa185c52a30b5048e4f0d5e5da10bf0d1709b1064c",
    "IRON_CONDOR_V1_STRICT": "02908bfe59c08894c8dd24cd96a13c81caa32ba6720155a2f574c9450f376e50",
    "IRON_CONDOR_V1_RELAXED_NOEV": "57754355e7ef93704db95538a601b382a0e8e014d3d4bb97a96858615ca70534",
    "IRON_CONDOR_V1_BALANCED_NOEV": "72a41685c786088150053f49695a6fa7580defcf1c53ca0f632ee721c2bf8ec9",
    "IRON_CONDOR_V1_STRICT_NOEV": "0c8436c0167893563166b4db1f84fd60c040157c5bd6b1335717b7f5d453fcf4",
    "IRON_CONDOR_V1_RELAXED_NOFORECAST": "19b3e6342f7a4ec22da8ce51013675fd9b66a0bbf0a39b73462e4a2cd4d8e688",
    "IRON_CONDOR_V1_BALANCED_NOFORECAST": "2c300aaa253ee0d27d7de656e2eed0448c41d4aa04f44bf33f14771531f1aa2c",
    "IRON_CONDOR_V1_STRICT_NOFORECAST": "2c89f1baca65087fcd8089a77b4357e261d31451987c38b4132a9fd6c8cf68e8",
}


def _raw_defs() -> dict:
    with open(registry.IRON_CONDOR_V1_FILE, "rb") as fh:
        return tomllib.load(fh)


def _rule(rule_id: str) -> RuleVersion:
    rv = registry.get_rule(rule_id, 1)
    assert rv is not None, rule_id
    return rv


@pytest.fixture
def db(tmp_path):
    eng = create_engine(f"sqlite:///{tmp_path / 'rules.db'}")
    from sqlalchemy import event

    @event.listens_for(eng, "connect")
    def _fk(dbapi_conn, _):
        dbapi_conn.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(eng)
    Session = sessionmaker(bind=eng)
    s = Session()
    try:
        yield s
    finally:
        s.close()


# ── 1. definitions ─────────────────────────────────────────────────────────────

class TestDefinitions:

    def test_three_primaries_and_nine_ablations(self):
        assert [r.rule_id for r in registry.primary_rules(1)] == list(PRIMARY_IDS)
        abl = {r.rule_id for r in registry.ablation_rules(1)}
        # S4 added the NOFORECAST_NOADX15 research family (new rule_ids; the original six unchanged)
        assert abl == {f"{p}_{s}" for p in PRIMARY_IDS for s in ("NOEV", "NOFORECAST", "NOFORECAST_NOADX15")}

    def test_primaries_share_identical_template_hash(self):
        prims = [_rule(r) for r in PRIMARY_IDS]
        assert len({p.template_hash for p in prims}) == 1
        assert all(p.template == prims[0].template for p in prims)
        # and the template carries the spec's numbers
        t = prims[0].template
        assert (t.dte.target_calendar_days, t.dte.window_min_days, t.dte.window_max_days, t.dte.tie_break) \
            == (14, 11, 17, "later")
        assert (t.strikes.short_abs_delta_target, t.strikes.short_abs_delta_max_deviation) == (0.16, 0.03)
        assert t.wings.width_frac_of_spot == 0.01 and t.wings.allow_substitution is False
        assert (t.sizing.max_loss_per_trade_frac_equity, t.sizing.max_aggregate_open_risk_frac_equity) \
            == (0.005, 0.02)
        e = t.exits
        assert (e.profit_target_debit_frac_of_credit, e.stop_a_debit_multiple_of_credit,
                e.stop_b_loss_frac_of_max_loss, e.time_exit_time) == (0.5, 2.0, 0.5, "15:00:00")
        assert (e.emergency.stress_prob_threshold, e.emergency.touch_prob_threshold,
                e.emergency.consecutive_readings) == (0.35, 0.50, 2)
        assert e.emergency.extreme_stress_prob_threshold is None      # I7: unset, not invented
        assert e.simultaneous_priority.index("stop") < e.simultaneous_priority.index("profit_target")
        assert (t.entry.decision_time, t.entry.timezone, t.entry.sell_at, t.entry.buy_at) \
            == ("10:00:00", "Asia/Kolkata", "bid", "ask")
        assert t.concurrency.max_open_per_variant == 1
        assert t.data_quality.max_quote_age_s == 60 and t.data_quality.max_spread_frac_of_mid == 0.10
        assert t.strikes.delta_convention == "black76_forward_delta_trading_weighted_252"   # A4

    def test_primaries_differ_only_in_profile_threshold_fields(self):
        prims = [_rule(r) for r in PRIMARY_IDS]
        payloads = [p.payload() for p in prims]
        for key in payloads[0]:
            if key in ("rule_id", "description", "profile"):
                continue
            assert all(pl[key] == payloads[0][key] for pl in payloads), key
        differing = {f.name for f in dataclasses.fields(EntryProfile)
                     if len({repr(getattr(p.profile, f.name)) for p in prims}) > 1}
        assert differing <= set(EntryProfile.THRESHOLD_FIELDS) | {"profile_id", "name"}
        assert {"iv_premium_min_volpts", "adx15_max", "stress_prob_max", "touch_prob_max",
                "event_window_sessions"} <= differing

    @pytest.mark.parametrize("rid,iv,adx,stress,touch,ev_win", [
        ("IRON_CONDOR_V1_RELAXED", 0.0, 30.0, 0.25, 0.40, 1),
        ("IRON_CONDOR_V1_BALANCED", 0.5, 25.0, 0.20, 0.35, 2),
        ("IRON_CONDOR_V1_STRICT", 1.0, 20.0, 0.15, 0.30, 3),
    ])
    def test_profile_thresholds_match_spec(self, rid, iv, adx, stress, touch, ev_win):
        p = _rule(rid).profile
        assert (p.iv_premium_min_volpts, p.adx15_max, p.stress_prob_max, p.touch_prob_max,
                p.event_window_sessions, p.require_positive_ev) == (iv, adx, stress, touch, ev_win, True)
        assert p.enabled_gates == TOGGLEABLE_GATES

    @pytest.mark.parametrize("suffix,off", [("NOEV", {"expected_value"}),
                                            ("NOFORECAST", {"stress_probability", "touch_probability",
                                                            "expected_value"}),
                                            ("NOFORECAST_NOADX15", {"stress_probability", "touch_probability",
                                                                    "expected_value", "adx15"})])
    @pytest.mark.parametrize("rid", PRIMARY_IDS)
    def test_ablation_only_switches_gates_off(self, rid, suffix, off):
        prim, abl = _rule(rid), _rule(f"{rid}_{suffix}")
        assert abl.kind == "ablation" and abl.ablation_of == rid
        assert abl.template_hash == prim.template_hash
        assert abl.content_hash != prim.content_hash          # separately identified
        assert set(abl.disabled_gates) == off
        for f in ("iv_premium_min_volpts", "adx15_max", "stress_prob_max", "touch_prob_max",
                  "event_window_sessions"):
            assert getattr(abl.profile, f) == getattr(prim.profile, f), f
        assert abl.profile.require_positive_ev is False

    def test_every_assumption_has_an_id_and_status(self):
        rv = _rule("IRON_CONDOR_V1_BALANCED")
        ids = {a.id for a in rv.assumptions}
        assert {"A1", "A2", "A3", "A4", "A5", "A6", "A7", "A10", "A11", "A13"} <= ids
        a6 = next(a for a in rv.assumptions if a.id == "A6")
        assert a6.status == "DRAFT_PENDING_USER_APPROVAL"
        assert rv.template.stress_event.status == "DRAFT_PENDING_USER_APPROVAL"
        assert all(a.status == "ACCEPTED_DEFAULT" for a in rv.assumptions
                   if a.id in ("A1", "A2", "A3", "A4", "A5", "A7", "A10", "A11", "A13"))
        assert all(a.status == "PROPOSED_IMPLEMENTATION_CHOICE" for a in rv.assumptions if a.id.startswith("I"))

    def test_rules_are_not_in_config_toml(self):
        cfg = (ROOT / "config.toml").read_text()
        assert "IRON_CONDOR_V1_" not in cfg and "stress_prob_max" not in cfg


class TestStrictLoading:

    def test_unknown_key_refused(self):
        d = _raw_defs()
        d["templates"]["IC_V1_T1"]["dte"]["target_dte"] = 14
        with pytest.raises(RuleDefinitionError, match="unknown key"):
            registry.load_definitions(d)

    def test_missing_key_refused(self):
        d = _raw_defs()
        del d["templates"]["IC_V1_T1"]["wings"]["width_frac_of_spot"]
        with pytest.raises(RuleDefinitionError, match="missing key"):
            registry.load_definitions(d)

    def test_wrong_type_refused(self):
        d = _raw_defs()
        d["profiles"]["STRICT_P1"]["event_window_sessions"] = "3"
        with pytest.raises(RuleDefinitionError, match="integer"):
            registry.load_definitions(d)

    def test_unequal_quantities_refused(self):
        d = _raw_defs()
        d["templates"]["IC_V1_T1"]["quantities"]["long_call"] = 2
        with pytest.raises(RuleDefinitionError, match="1:1"):
            registry.load_definitions(d)

    def test_primary_with_a_disabled_gate_refused(self):
        d = _raw_defs()
        d["profiles"]["BALANCED_P1"]["enabled_gates"].remove("adx15")
        with pytest.raises(RuleDefinitionError, match="primary rule must enable every entry gate"):
            registry.load_definitions(d)

    def test_primaries_on_different_templates_refused(self):
        d = _raw_defs()
        t2 = copy.deepcopy(d["templates"]["IC_V1_T1"])
        t2["template_id"] = "IC_V1_T2"
        t2["exits"]["stop_a_debit_multiple_of_credit"] = 3.0
        d["templates"]["IC_V1_T2"] = t2
        d["rules"][2]["template"] = "IC_V1_T2"
        with pytest.raises(RuleDefinitionError, match="do not share one template"):
            registry.load_definitions(d)

    def test_unknown_status_string_refused(self):
        d = _raw_defs()
        d["templates"]["IC_V1_T1"]["dte"]["no_eligible_status"] = "REJECTED_NO_EXPIRY"
        with pytest.raises(RuleDefinitionError, match="unknown status"):
            registry.load_definitions(d)

    def test_duplicate_rule_version_refused(self):
        d = _raw_defs()
        d["rules"].append(dict(d["rules"][0]))
        with pytest.raises(RuleDefinitionError, match="duplicate"):
            registry.load_definitions(d)


# ── 2. hashing ─────────────────────────────────────────────────────────────────

class TestHashing:

    def test_pinned_hashes(self):
        # the nine S1 versions are frozen; S4 only ADDED the NOFORECAST_NOADX15 rule_ids
        # (2026-11-12: version 2 exists; these pins are about version 1 only —
        # version 2 has its own pins in tests/test_rules_v2.py)
        got = {r.rule_id: r.content_hash for r in registry.RULE_VERSIONS if r.version == 1}
        assert {k: got[k] for k in PINNED_HASHES} == PINNED_HASHES
        assert set(got) - set(PINNED_HASHES) == {f"{p}_NOFORECAST_NOADX15" for p in PRIMARY_IDS}
        assert _rule("IRON_CONDOR_V1_RELAXED").template_hash == PINNED_TEMPLATE_HASH

    def test_hash_stable_across_processes(self):
        code = ("import json; from backend.rules import registry; "
                "print(json.dumps({r.rule_id: r.content_hash for r in registry.RULE_VERSIONS}))")
        out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True,
                             check=True, env={"PYTHONHASHSEED": "123", "PATH": "/usr/bin:/bin"})
        assert json.loads(out.stdout) == {r.rule_id: r.content_hash for r in registry.RULE_VERSIONS}

    def test_canonical_json_round_trips_and_is_sorted(self):
        rv = _rule("IRON_CONDOR_V1_STRICT")
        cj = rv.canonical_json
        assert json.loads(cj) == rv.payload()
        assert cj == json.dumps(json.loads(cj), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        assert "created_at" not in json.loads(cj)            # metadata is not hashed

    @pytest.mark.parametrize("change", [
        lambda rv: dataclasses.replace(rv, profile=dataclasses.replace(rv.profile, adx15_max=24.0)),
        lambda rv: dataclasses.replace(rv, profile=dataclasses.replace(rv.profile, touch_prob_max=0.36)),
        lambda rv: dataclasses.replace(rv, template=dataclasses.replace(
            rv.template, dte=dataclasses.replace(rv.template.dte, window_max_days=18))),
        lambda rv: dataclasses.replace(rv, template=dataclasses.replace(
            rv.template, wings=dataclasses.replace(rv.template.wings, width_frac_of_spot=0.012))),
        lambda rv: dataclasses.replace(rv, template=dataclasses.replace(
            rv.template, exits=dataclasses.replace(rv.template.exits, stop_a_debit_multiple_of_credit=3.0))),
        lambda rv: dataclasses.replace(rv, template=dataclasses.replace(
            rv.template, sizing=dataclasses.replace(rv.template.sizing, max_loss_per_trade_frac_equity=0.006))),
        lambda rv: dataclasses.replace(rv, template=dataclasses.replace(
            rv.template, entry=dataclasses.replace(rv.template.entry, decision_time="10:15:00"))),
        lambda rv: dataclasses.replace(rv, version=2),
    ])
    def test_any_change_changes_the_hash(self, change):
        rv = _rule("IRON_CONDOR_V1_BALANCED")
        assert change(rv).content_hash != rv.content_hash

    def test_created_at_does_not_change_the_hash(self):
        rv = _rule("IRON_CONDOR_V1_BALANCED")
        assert dataclasses.replace(rv, created_at="2030-01-01").content_hash == rv.content_hash

    def test_frozen(self):
        rv = _rule("IRON_CONDOR_V1_BALANCED")
        with pytest.raises(dataclasses.FrozenInstanceError):
            rv.profile.adx15_max = 99.0        # type: ignore[misc]


# ── 3. store immutability ──────────────────────────────────────────────────────

class TestStore:

    def test_register_all_then_rerun_is_noop(self, db):
        res = register_all(db)
        # per version: 9 (S1) + 3 NOFORECAST_NOADX15 (S4); versions 1, 2, 3 ... (2026-11-12)
        n_versions = len({r.version for r in registry.RULE_VERSIONS})
        assert n_versions >= 3
        # 12 variants in versions 1-4; version 5 (A17, 2026-11-18): 3 primaries + 3 NOADX15
        per = {v: (12 if v <= 4 else 6) for v in range(1, n_versions + 1)}
        assert res["inserted"] == len(registry.RULE_VERSIONS) == sum(per.values())
        for v in range(1, n_versions + 1):
            assert len([r for r in registry.RULE_VERSIONS if r.version == v]) == per[v]
        db.commit()
        again = register_all(db)
        assert again["inserted"] == 0 and again["superseded_linked"] == 0
        rows = db.query(RuleVersionRow).all()
        assert {r.content_hash for r in rows} == {rv.content_hash for rv in registry.RULE_VERSIONS}
        row = next(r for r in rows if r.rule_id == "IRON_CONDOR_V1_STRICT" and r.version == 1)
        assert json.loads(row.canonical_json) == _rule("IRON_CONDOR_V1_STRICT").payload()

    def test_changed_definition_same_version_raises(self, db):
        rv = _rule("IRON_CONDOR_V1_BALANCED")
        register(db, rv); db.commit()
        changed = dataclasses.replace(rv, profile=dataclasses.replace(rv.profile, adx15_max=24.0))
        with pytest.raises(RuleVersionConflict, match="add version 2"):
            register(db, changed)
        db.rollback()
        row = db.query(RuleVersionRow).filter_by(rule_id=rv.rule_id).one()
        assert row.content_hash == rv.content_hash             # untouched

    def test_version_bump_inserts_and_links_superseded_by(self, db):
        rv = _rule("IRON_CONDOR_V1_BALANCED")
        v2 = dataclasses.replace(rv, version=2, profile=dataclasses.replace(rv.profile, adx15_max=24.0))
        register_all(db, [rv, v2]); db.commit()
        rows = db.query(RuleVersionRow).filter_by(rule_id=rv.rule_id).order_by(RuleVersionRow.version).all()
        assert [r.version for r in rows] == [1, 2]
        assert rows[0].superseded_by == v2.content_hash and rows[1].superseded_by is None

    def test_triggers_refuse_update_and_delete(self, db):
        register(db, _rule("IRON_CONDOR_V1_STRICT")); db.commit()
        for sql in ("UPDATE rule_version SET canonical_json = '{}'",
                    "UPDATE rule_version SET version = 7",
                    "UPDATE rule_version SET content_hash = 'x'",
                    "DELETE FROM rule_version"):
            with pytest.raises((IntegrityError, OperationalError), match="immutable"):
                db.execute(text(sql))
            db.rollback()

    def test_superseded_by_can_be_set_only_once(self, db):
        rv = _rule("IRON_CONDOR_V1_STRICT")
        v2 = dataclasses.replace(rv, version=2, profile=dataclasses.replace(rv.profile, adx15_max=19.0))
        v3 = dataclasses.replace(rv, version=3, profile=dataclasses.replace(rv.profile, adx15_max=18.0))
        for x in (rv, v2, v3):
            register(db, x)
        db.commit()
        db.execute(text("UPDATE rule_version SET superseded_by = :h WHERE version = 1"),
                   {"h": v2.content_hash}); db.commit()
        with pytest.raises((IntegrityError, OperationalError), match="immutable"):
            db.execute(text("UPDATE rule_version SET superseded_by = :h WHERE version = 1"),
                       {"h": v3.content_hash})
        db.rollback()

    @pytest.mark.parametrize("target", ["abc", "self", "older", "other_rule"])
    def test_superseded_by_must_reference_an_existing_newer_version(self, db, target):
        rv = _rule("IRON_CONDOR_V1_STRICT")
        v2 = dataclasses.replace(rv, version=2, profile=dataclasses.replace(rv.profile, adx15_max=19.0))
        other = _rule("IRON_CONDOR_V1_RELAXED")
        for x in (rv, v2, other):
            register(db, x)
        db.commit()
        h, ver = {"abc": ("abc", 1), "self": (rv.content_hash, 1), "older": (rv.content_hash, 2),
                  "other_rule": (other.content_hash, 1)}[target]
        with pytest.raises((IntegrityError, OperationalError), match="existing newer version"):
            db.execute(text("UPDATE rule_version SET superseded_by = :h WHERE rule_id = :r AND version = :v"),
                       {"h": h, "r": rv.rule_id, "v": ver})
        db.rollback()

    def test_superseded_by_trigger_added_to_existing_db(self, tmp_path):
        """A DB whose rule_version table predates the S2 trigger gains it via
        ensure_rule_triggers (create_all alone would not add it)."""
        from backend.rules.models import ensure_rule_triggers
        eng = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
        Base.metadata.create_all(eng, tables=list(RULE_TABLES))
        with eng.begin() as c:
            c.execute(text("DROP TRIGGER trg_rule_version_superseded_by_ref"))
        assert ensure_rule_triggers(eng) > 0
        assert ensure_rule_triggers(eng) > 0           # idempotent (IF NOT EXISTS)
        with eng.connect() as c:
            names = {r[0] for r in c.execute(text("SELECT name FROM sqlite_master WHERE type='trigger'"))}
        assert "trg_rule_version_superseded_by_ref" in names


# ── 4. DTE selector ────────────────────────────────────────────────────────────

DTE_RULE = registry.primary_rules(1)[0].template.dte
D0 = dt.date(2026, 11, 6)          # a Friday


def _exp(*days: int) -> list[dt.date]:
    return [D0 + dt.timedelta(days=d) for d in days]


class TestDTESelector:

    @pytest.mark.parametrize("days,want", [
        ((4, 11, 18), 11),          # lower edge inclusive
        ((4, 17, 25), 17),          # upper edge inclusive
        ((10, 18), None),           # just outside both edges
        ((14,), 14),
        ((12, 19), 12),
        ((13, 15), 15),             # tie (1 day each side) → later
        ((12, 16), 16),             # tie (2 days) → later
        ((11, 15, 17), 15),         # closest wins
        ((), None),
    ])
    def test_select(self, days, want):
        ch = select_expiry(D0, _exp(*days), DTE_RULE)
        if want is None:
            assert ch.expiry is None and ch.status == Status.REJECTED_DTE and "no listed expiry" in ch.reason
        else:
            assert ch.status is None and ch.dte == want and ch.expiry == D0 + dt.timedelta(days=want)

    def test_tie_earlier_variant(self):
        early = dataclasses.replace(DTE_RULE, tie_break="earlier")
        assert select_expiry(D0, _exp(13, 15), early).dte == 13

    def test_calendar_days_from_decision_date_not_trading_days(self):
        # Fri 2026-11-06 → Tue 2026-11-17 is 11 calendar days (only 7 trading days)
        ch = select_expiry(D0, [dt.date(2026, 11, 17)], DTE_RULE)
        assert ch.dte == 11 and ch.expiry == dt.date(2026, 11, 17)
        # one day later the same expiry is 10 calendar days → out of window
        assert select_expiry(D0 + dt.timedelta(days=1), [dt.date(2026, 11, 17)], DTE_RULE).expiry is None

    def test_past_expiries_and_duplicates_ignored(self):
        ch = select_expiry(D0, _exp(-3, 14, 14), DTE_RULE)
        assert ch.dte == 14 and len(ch.in_window) == 1


# ── 5. risk budget ─────────────────────────────────────────────────────────────

SIZING = registry.primary_rules(1)[0].template.sizing


class TestRiskBudget:

    def test_condor_max_loss_arithmetic(self):
        # wider wing 300, credit 60 → 240 pts × 65 units
        assert condor_max_loss_per_lot(300, 250, 60, 65) == pytest.approx(15_600.0)
        assert condor_max_loss_per_lot(250, 300, 60, 65, multiplier=1.0) == pytest.approx(15_600.0)

    @pytest.mark.parametrize("per_lot,lots", [(2_400, 2), (2_500, 2), (5_000, 1), (1_000, 5), (1_250, 4)])
    def test_whole_lots_within_half_percent(self, per_lot, lots):
        rb = size_by_risk_budget(1_000_000, per_lot, 0.0, SIZING)
        assert rb.per_trade_budget_inr == pytest.approx(5_000)
        assert rb.status is None and rb.lots == lots and rb.trade_risk_inr <= 5_000 + 1e-6

    def test_one_lot_over_budget_rejected(self):
        rb = size_by_risk_budget(1_000_000, 5_000.01, 0.0, SIZING)
        assert rb.lots == 0 and rb.status == Status.REJECTED_RISK_BUDGET and "per_trade" in rb.reason

    def test_aggregate_limit_binds(self):
        # 2 % of 1,000,000 = 20,000; 17,000 already open → 3,000 left
        rb = size_by_risk_budget(1_000_000, 2_400, 17_000, SIZING)
        assert rb.binding == "aggregate" and rb.aggregate_remaining_inr == pytest.approx(3_000)
        assert rb.lots == 1
        rb = size_by_risk_budget(1_000_000, 2_400, 18_000, SIZING)
        assert rb.status == Status.REJECTED_RISK_BUDGET and rb.binding == "aggregate"
        rb = size_by_risk_budget(1_000_000, 2_400, 25_000, SIZING)    # already over: nothing left
        assert rb.aggregate_remaining_inr == 0 and rb.status == Status.REJECTED_RISK_BUDGET

    def test_non_positive_max_loss_rejected(self):
        assert size_by_risk_budget(1_000_000, 0.0, 0, SIZING).status == Status.REJECTED_RISK_BUDGET

    @pytest.mark.parametrize("open_risk", [None, float("nan"), float("inf"), -1e9, -0.01])
    def test_missing_or_invalid_open_risk_rejected_not_clamped(self, open_risk):
        # regression: open risk used to be clamped with max(0, x), so NaN / negative
        # values counted as a flat book and the 2 % aggregate check passed
        rb = size_by_risk_budget(1_000_000, 2_400, open_risk, SIZING)
        assert rb.lots == 0 and rb.status == Status.REJECTED_RISK_BUDGET


# ── 6. evaluator ───────────────────────────────────────────────────────────────

SESSION = dt.date(2026, 11, 6)
DECISION = IST.localize(dt.datetime(2026, 11, 6, 10, 0, 0))
DATA_TS = IST.localize(dt.datetime(2026, 11, 6, 10, 0, 30))
FETCHED = IST.localize(dt.datetime(2026, 11, 6, 10, 0, 50))
EXPIRY = dt.date(2026, 11, 20)                              # 14 calendar DTE
STRIKES = tuple(float(k) for k in range(23_000, 27_001, 50))
SPOT = 25_000.0                                            # wing = ceil(250 / 50) × 50 = 250


def _fc(v, **kw):
    return ForecastInput(value=v, calibrated=kw.get("calibrated", True),
                         as_of=kw.get("as_of", IST.localize(dt.datetime(2026, 11, 6, 9, 59, 0))),
                         model_id="test", source="test")


def _candidate(**over):
    legs = dict(
        short_put=LegQuote("sell", "PE", 24_350.0, bid=40.0, ask=41.0, delta=-0.16, bid_qty=650, ask_qty=650),
        long_put=LegQuote("buy", "PE", 24_100.0, bid=15.0, ask=15.6, delta=-0.07, bid_qty=650, ask_qty=650),
        short_call=LegQuote("sell", "CE", 25_650.0, bid=38.0, ask=39.0, delta=0.155, bid_qty=650, ask_qty=650),
        long_call=LegQuote("buy", "CE", 25_900.0, bid=12.0, ask=12.5, delta=0.06, bid_qty=650, ask_qty=650),
    )
    for k, v in over.items():
        legs[k] = dataclasses.replace(legs[k], **v) if isinstance(v, dict) else v
    return Candidate(expiry=EXPIRY, legs=tuple(legs.values()), est_round_trip_costs_inr_per_lot=400.0)


def _fixture_chain():
    """S2: the stored chain the strikes gate verifies the candidate against
    (the candidate's shorts are the nearest OTM strikes to |Δ| 0.16)."""
    from backend.rules.select import ChainQuote, ExpiryChain, SessionChain, SOURCE_LIVE, TIER_LIVE
    rows = (ChainQuote(24_300.0, "PE", delta=-0.140), ChainQuote(24_350.0, "PE", delta=-0.160),
            ChainQuote(24_400.0, "PE", delta=-0.185), ChainQuote(24_100.0, "PE", delta=-0.07),
            ChainQuote(25_600.0, "CE", delta=0.180), ChainQuote(25_650.0, "CE", delta=0.155),
            ChainQuote(25_700.0, "CE", delta=0.135), ChainQuote(25_900.0, "CE", delta=0.06))
    return SessionChain(SOURCE_LIVE, TIER_LIVE, SESSION, (dt.date(2026, 11, 10), EXPIRY, dt.date(2026, 11, 24)),
                        "test", {EXPIRY: ExpiryChain(EXPIRY, rows, forward=25_010.0)}, spot=SPOT)


def _inputs(**over) -> EvaluationInputs:
    base = dict(
        session_date=SESSION, decision_ts_ist=DECISION, open_positions_this_variant=0,
        data_tier="A_minus", data_ts_ist=DATA_TS, fetched_ts_ist=FETCHED,
        listed_expiries=(dt.date(2026, 11, 10), EXPIRY, dt.date(2026, 11, 24)),
        listed_strikes=STRIKES, contract_strike_step=50.0, lot_size=65, spot_at_decision=SPOT,
        equity_inr=5_000_000.0, open_risk_inr=0.0, candidate=_candidate(),
        iv_minus_forecast_rv_volpts=_fc(1.5),
        adx15=FeatureInput(18.0, IST.localize(dt.datetime(2026, 11, 6, 9, 45)), "test_15m_bars"),
        stress_prob=_fc(0.10), touch_prob=_fc(0.25), ev_net_inr=_fc(120.0),
        events=EventWindowInput(True, (), "test_calendar"),
        chain=_fixture_chain(),
    )
    base.update(over)
    return EvaluationInputs(**base)


def _ev(rule_id="IRON_CONDOR_V1_BALANCED", **over):
    return evaluate_session(_rule(rule_id), _inputs(**over))


class TestEvaluator:

    @pytest.mark.parametrize("rid", PRIMARY_IDS)
    def test_all_good_inputs_approve(self, rid):
        r = _ev(rid)
        assert r.status == Status.APPROVED, r.reasons()
        assert r.first_failed_gate is None and r.reasons() == []
        assert [g.gate for g in r.gates] == list(GATE_ORDER)
        assert all(g.state == "passed" for g in r.gates)
        assert r.selected_expiry == EXPIRY and r.selected_dte == 14
        assert r.wing_target_pts == 250.0 and r.wing_actual_pts == {"put": 250.0, "call": 250.0}
        # credit 40+38−15.6−12.5 = 49.9; max loss (250−49.9)×65 = 13,006.5; 0.5 % × 5e6 = 25,000 → 1 lot
        assert r.lots == 1
        assert r.strikes == {"short_put": 24_350.0, "long_put": 24_100.0,
                             "short_call": 25_650.0, "long_call": 25_900.0}

    def test_every_gate_recorded_with_metrics(self):
        r = _ev()
        m = r.metrics()
        assert list(m) == list(GATE_ORDER)
        q = next(x for x in m["data_quality"]["metrics"] if x["name"] == "quote_age_s")
        assert q["value"] == 20 and q["threshold"] == 60 and q["passed"] is True
        assert q["source"] == "snapshot_data_ts_vs_fetched_ts"
        for gate in m.values():
            for x in gate["metrics"]:
                assert set(x) == {"name", "value", "threshold", "comparator", "passed", "unit", "source", "as_of"}

    @pytest.mark.parametrize("over,status,gate", [
        (dict(open_positions_this_variant=1), Status.REJECTED_ALREADY_OPEN, "already_open"),
        (dict(listed_expiries=(dt.date(2026, 11, 10), dt.date(2026, 11, 27))), Status.REJECTED_DTE, "dte"),
        (dict(fetched_ts_ist=DATA_TS + dt.timedelta(seconds=61)), Status.REJECTED_DATA_QUALITY, "data_quality"),
        (dict(data_ts_ist=None), Status.REJECTED_DATA_QUALITY, "data_quality"),
        (dict(data_ts_ist=DECISION - dt.timedelta(seconds=5)), Status.REJECTED_DATA_QUALITY, "data_quality"),
        (dict(contract_strike_step=100.0), Status.REJECTED_DATA_QUALITY, "data_quality"),     # A3 mismatch
        (dict(candidate=None, chain=None), Status.REJECTED_NO_VALID_STRIKES, "strikes"),
        (dict(candidate=_candidate(short_put={"delta": -0.191})), Status.REJECTED_NO_VALID_STRIKES, "strikes"),
        (dict(candidate=_candidate(long_call={"strike": 25_850.0})), Status.REJECTED_NO_VALID_STRIKES, "strikes"),
        (dict(candidate=_candidate(long_put={"strike": 24_050.0})), Status.REJECTED_NO_VALID_STRIKES, "strikes"),
        (dict(candidate=_candidate(short_call={"bid": 0.0})), Status.REJECTED_DATA_QUALITY, "leg_quotes"),
        (dict(candidate=_candidate(short_call={"ask": 37.0})), Status.REJECTED_DATA_QUALITY, "leg_quotes"),
        (dict(candidate=_candidate(long_call={"ask": 14.0})), Status.REJECTED_LIQUIDITY, "liquidity"),
        (dict(candidate=_candidate(short_put={"bid_qty": 0})), Status.REJECTED_LIQUIDITY, "liquidity"),
        (dict(equity_inr=1_000_000.0), Status.REJECTED_RISK_BUDGET, "risk_budget"),          # 5,000 < 13,006.5
        (dict(open_risk_inr=90_000.0), Status.REJECTED_RISK_BUDGET, "risk_budget"),          # 100k − 90k < 13k
        (dict(iv_minus_forecast_rv_volpts=_fc(0.4)), Status.REJECTED_IV_PREMIUM, "iv_premium"),
        (dict(adx15=FeatureInput(25.0, DECISION, "t")), Status.REJECTED_ADX, "adx15"),
        (dict(stress_prob=_fc(0.20)), Status.REJECTED_STRESS_PROBABILITY, "stress_probability"),
        (dict(touch_prob=_fc(0.351)), Status.REJECTED_TOUCH_PROBABILITY, "touch_probability"),
        (dict(events=EventWindowInput(True, (2,), "t")), Status.REJECTED_EVENT_RISK, "event_risk"),
        (dict(ev_net_inr=_fc(0.0)), Status.REJECTED_EXPECTED_VALUE, "expected_value"),
    ])
    def test_single_failure_status(self, over, status, gate):
        r = _ev(**over)
        assert r.status == status, r.reasons()
        assert r.first_failed_gate == gate
        assert r.reasons()[0]["gate"] == gate

    @pytest.mark.parametrize("data_ts,fetched_ts", [
        # a day after the 2026-11-06 decision (look-ahead regression)
        (IST.localize(dt.datetime(2026, 11, 7, 14, 0, 0)), IST.localize(dt.datetime(2026, 11, 7, 14, 0, 20))),
        # same day, hours later
        (IST.localize(dt.datetime(2026, 11, 6, 14, 59, 0)), IST.localize(dt.datetime(2026, 11, 6, 14, 59, 20))),
        # just past the 60 s bound
        (DECISION + dt.timedelta(seconds=61), DECISION + dt.timedelta(seconds=70)),
    ])
    def test_quotes_long_after_decision_rejected(self, data_ts, fetched_ts):
        r = _ev(data_ts_ist=data_ts, fetched_ts_ist=fetched_ts)
        assert r.status == Status.REJECTED_DATA_QUALITY, r.reasons()
        assert r.first_failed_gate == "data_quality"
        assert any("I6" in x for x in r.gate("data_quality").reasons)

    def test_quotes_at_lag_bound_still_approve(self):
        r = _ev(data_ts_ist=DECISION + dt.timedelta(seconds=60),
                fetched_ts_ist=DECISION + dt.timedelta(seconds=70))
        assert r.status == Status.APPROVED, r.reasons()

    @pytest.mark.parametrize("open_risk", [None, float("nan"), -1e9])
    def test_missing_or_invalid_open_risk_is_risk_budget_unavailable(self, open_risk):
        r = _ev(open_risk_inr=open_risk)
        assert r.status == Status.REJECTED_RISK_BUDGET, r.reasons()
        assert r.first_failed_gate == "risk_budget"
        assert r.gate("risk_budget").state == "unavailable"

    def test_open_risk_has_no_approving_default(self):
        inp =dataclasses.replace(_inputs(), open_risk_inr=None)
        assert EvaluationInputs.__dataclass_fields__["open_risk_inr"].default is None
        assert evaluate_session(_rule("IRON_CONDOR_V1_BALANCED"), inp).status == Status.REJECTED_RISK_BUDGET

    def test_non_positive_net_credit_is_no_valid_strikes(self):
        c = dataclasses.replace(_candidate(), est_round_trip_costs_inr_per_lot=49.9 * 65)
        r = _ev(candidate=c)
        assert r.status == Status.REJECTED_NO_VALID_STRIKES and r.first_failed_gate == "net_credit"
        c = dataclasses.replace(_candidate(), est_round_trip_costs_inr_per_lot=None)
        r = _ev(candidate=c)
        assert r.first_failed_gate == "net_credit" and r.gate("net_credit").state == "unavailable"

    def test_first_failure_wins_and_all_failures_recorded(self):
        r = _ev(open_positions_this_variant=1, stress_prob=_fc(0.9), events=None,
                iv_minus_forecast_rv_volpts=_fc(-2.0))
        assert r.status == Status.REJECTED_ALREADY_OPEN
        assert [x["gate"] for x in r.reasons()] == ["already_open", "iv_premium", "stress_probability",
                                                    "event_risk"]
        # gate order beats severity: DTE before data quality before forecasts
        r = _ev(listed_expiries=(), fetched_ts_ist=FETCHED + dt.timedelta(minutes=5), stress_prob=None)
        assert r.status == Status.REJECTED_DTE
        assert r.gate("data_quality").state == "failed"
        assert r.gate("strikes").state == "not_evaluated"
        assert r.gate("stress_probability").status == "REJECTED_FORECAST_UNAVAILABLE"

    def test_dependent_gates_not_evaluated(self):
        r = _ev(candidate=None, chain=None)
        for g in ("leg_quotes", "liquidity", "net_credit", "risk_budget", "touch_probability", "expected_value"):
            assert r.gate(g).state == "not_evaluated", g
        # independent gates still evaluated
        assert r.gate("stress_probability").state == "passed"

    @pytest.mark.parametrize("rid,adx,touch,iv,stress,ok", [
        ("IRON_CONDOR_V1_BALANCED", 25.0, 0.35, 0.5, 0.199, False),   # ADX at max: strict <
        ("IRON_CONDOR_V1_BALANCED", 24.99, 0.35, 0.5, 0.199, True),   # touch at max: ≤ passes; iv at min passes
        ("IRON_CONDOR_V1_BALANCED", 24.99, 0.35, 0.5, 0.20, False),   # stress at max: strict <
        ("IRON_CONDOR_V1_RELAXED", 29.9, 0.40, 0.0, 0.249, True),
        ("IRON_CONDOR_V1_STRICT", 19.9, 0.30, 1.0, 0.149, True),
        ("IRON_CONDOR_V1_STRICT", 19.9, 0.30, 0.99, 0.149, False),
    ])
    def test_threshold_boundaries(self, rid, adx, touch, iv, stress, ok):
        r = _ev(rid, adx15=FeatureInput(adx, DECISION, "t"), touch_prob=_fc(touch),
                iv_minus_forecast_rv_volpts=_fc(iv), stress_prob=_fc(stress))
        assert (r.status == Status.APPROVED) is ok, r.reasons()

    @pytest.mark.parametrize("offset,rid,ok", [
        (0, "IRON_CONDOR_V1_RELAXED", False), (1, "IRON_CONDOR_V1_RELAXED", False),
        (2, "IRON_CONDOR_V1_RELAXED", True), (2, "IRON_CONDOR_V1_BALANCED", False),
        (3, "IRON_CONDOR_V1_BALANCED", True), (3, "IRON_CONDOR_V1_STRICT", False),
        (4, "IRON_CONDOR_V1_STRICT", True),
    ])
    def test_event_window_sessions(self, offset, rid, ok):
        r = _ev(rid, events=EventWindowInput(True, (offset,), "t"))
        assert (r.status == Status.APPROVED) is ok


class TestUnavailable:

    def test_nothing_built_yet_rejects_forecast_unavailable(self):
        """Today's reality: a candidate and quotes, but no forecast, ADX or calendar."""
        r = _ev(iv_minus_forecast_rv_volpts=None, adx15=None, stress_prob=None, touch_prob=None,
                ev_net_inr=None, events=None)
        assert r.status == Status.REJECTED_FORECAST_UNAVAILABLE and r.first_failed_gate == "iv_premium"
        assert r.gate("adx15").status == "REJECTED_FEATURE_UNAVAILABLE"
        assert r.gate("event_risk").status == "REJECTED_EVENT_RISK"
        assert r.gate("event_risk").reasons == ["event calendar unavailable"]
        for g in ("iv_premium", "stress_probability", "touch_probability", "expected_value"):
            assert r.gate(g).state == "unavailable" and r.gate(g).status == "REJECTED_FORECAST_UNAVAILABLE"

    def test_adx15_missing_is_feature_unavailable_never_daily(self):
        r = _ev(adx15=None)
        assert r.status == Status.REJECTED_FEATURE_UNAVAILABLE
        assert "daily ADX is never substituted" in r.gate("adx15").reasons[0]

    def test_event_calendar_unavailable(self):
        for ev in (None, EventWindowInput(False)):
            r = _ev(events=ev)
            assert r.status == Status.REJECTED_EVENT_RISK
            assert r.gate("event_risk").state == "unavailable"
            assert r.gate("event_risk").reasons == ["event calendar unavailable"]

    @pytest.mark.parametrize("bad,why", [
        (None, "missing"),
        (ForecastInput(0.1, False, DECISION, "m"), "not calibrated"),
        (ForecastInput(0.1, True, DECISION + dt.timedelta(seconds=1), "m"), "look-ahead"),
        (ForecastInput(0.1, True, DECISION - dt.timedelta(days=1), "m"), "stale"),
        (ForecastInput(1.2, True, DECISION, "m"), "outside its valid range"),
        (ForecastInput(-0.01, True, DECISION, "m"), "outside its valid range"),
        (ForecastInput(float("nan"), True, DECISION, "m"), "not finite"),
        (ForecastInput(0.1, True, None, "m"), "no as_of"),
    ])
    def test_bad_stress_forecast_is_forecast_unavailable(self, bad, why):
        r = _ev(stress_prob=bad)
        assert r.status == Status.REJECTED_FORECAST_UNAVAILABLE
        assert r.first_failed_gate == "stress_probability"
        assert why in r.gate("stress_probability").reasons[0]

    def test_noforecast_ablation_skips_only_stress_touch_ev(self):
        over = dict(stress_prob=None, touch_prob=None, ev_net_inr=None)
        assert _ev("IRON_CONDOR_V1_BALANCED", **over).status == Status.REJECTED_FORECAST_UNAVAILABLE
        r = _ev("IRON_CONDOR_V1_BALANCED_NOFORECAST", **over)
        assert r.status == Status.APPROVED, r.reasons()
        assert {g.gate for g in r.gates if g.state == "disabled"} == \
            {"stress_probability", "touch_probability", "expected_value"}
        # the IV-premium gate still needs its RV forecast
        r = _ev("IRON_CONDOR_V1_BALANCED_NOFORECAST", iv_minus_forecast_rv_volpts=None, **over)
        assert r.status == Status.REJECTED_FORECAST_UNAVAILABLE and r.first_failed_gate == "iv_premium"

    def test_noev_ablation_skips_only_ev(self):
        assert _ev("IRON_CONDOR_V1_STRICT", ev_net_inr=_fc(-50.0)).status == Status.REJECTED_EXPECTED_VALUE
        r = _ev("IRON_CONDOR_V1_STRICT_NOEV", ev_net_inr=_fc(-50.0))
        assert r.status == Status.APPROVED
        assert [g.gate for g in r.gates if g.state == "disabled"] == ["expected_value"]
        # every other gate unchanged
        assert _ev("IRON_CONDOR_V1_STRICT_NOEV", stress_prob=None).status == Status.REJECTED_FORECAST_UNAVAILABLE

    def test_decision_time_must_be_template_time(self):
        with pytest.raises(ValueError, match="decision time"):
            _ev(decision_ts_ist=DECISION + dt.timedelta(minutes=5))
        with pytest.raises(ValueError, match="timezone-aware"):
            _ev(decision_ts_ist=dt.datetime(2026, 11, 6, 10, 0))
        with pytest.raises(ValueError, match="session_date"):
            _ev(session_date=dt.date(2026, 11, 5))


# ── 7. decision log ────────────────────────────────────────────────────────────

class TestDecisionLog:

    def test_record_and_unique_key(self, db):
        rv = _rule("IRON_CONDOR_V1_BALANCED")
        register(db, rv); db.commit()
        res = evaluate_session(rv, _inputs(stress_prob=None))
        row = record_evaluation(db, rv, res, mode="backtest", experiment_id="exp-1"); db.commit()
        assert row.status == "REJECTED_FORECAST_UNAVAILABLE" and row.first_failed_gate == "stress_probability"
        assert row.selected_expiry == "2026-11-20" and row.selected_dte == 14
        assert row.short_put_strike == 24_350.0 and row.wing_target_pts == 250.0
        metrics = json.loads(row.metrics_json)
        assert list(metrics) == list(GATE_ORDER)
        assert json.loads(row.reasons_json)[0]["status"] == "REJECTED_FORECAST_UNAVAILABLE"
        with pytest.raises(IntegrityError):
            record_evaluation(db, rv, res, mode="backtest", experiment_id="exp-1")
        db.rollback()
        # other experiment / other mode: allowed
        record_evaluation(db, rv, res, mode="backtest", experiment_id="exp-2")
        record_evaluation(db, rv, res, mode="paper")
        db.commit()
        # experiment_id NULL is part of the key too (COALESCE index; SQLite NULLs are distinct)
        with pytest.raises(IntegrityError):
            record_evaluation(db, rv, res, mode="paper")
        db.rollback()
        assert db.query(RuleEvaluationRow).count() == 3

    def test_append_only(self, db):
        rv = _rule("IRON_CONDOR_V1_BALANCED")
        register(db, rv)
        record_evaluation(db, rv, evaluate_session(rv, _inputs()), mode="paper"); db.commit()
        for sql in ("UPDATE rule_evaluation SET status = 'APPROVED'", "DELETE FROM rule_evaluation"):
            with pytest.raises((IntegrityError, OperationalError), match="append-only"):
                db.execute(text(sql))
            db.rollback()

    def test_unregistered_version_and_bad_mode_refused(self, db):
        rv = _rule("IRON_CONDOR_V1_BALANCED")
        res = evaluate_session(rv, _inputs())
        with pytest.raises(RuleVersionConflict, match="not registered"):
            record_evaluation(db, rv, res, mode="paper")
        register(db, rv)
        with pytest.raises(ValueError, match="mode"):
            record_evaluation(db, rv, res, mode="live")

    def test_shadow_position_one_open_per_variant(self, db):
        from backend.rules.models import ShadowPositionRow
        rv = _rule("IRON_CONDOR_V1_BALANCED")
        register(db, rv)
        ev = record_evaluation(db, rv, evaluate_session(rv, _inputs()), mode="paper")
        db.commit()

        def pos(status="open"):
            return ShadowPositionRow(
                rule_id=rv.rule_id, version=1, content_hash=rv.content_hash, mode="paper", experiment_id=None,
                entry_evaluation_id=ev.id, symbol="NIFTY", expiry="2026-11-20", legs_json="[]", lots=1,
                lot_size=65, entry_ts_ist=DATA_TS.isoformat(), entry_credit_gross_pts=49.9,
                entry_credit_net_inr=3000.0, entry_costs_inr=200.0, max_contractual_loss_inr=13006.5,
                status=status, created_at=DATA_TS.isoformat())
        db.add(pos()); db.commit()
        db.add(pos())
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()
        db.add(pos("closed")); db.commit()                       # closed rows do not count


# ── 8. additive table creation on an old-schema SQLite file ────────────────────

RULE_TABLE_NAMES = {t.name for t in RULE_TABLES}
# S4: the event calendar and the forecast-model registry (NEW tables, also additive)
S4_TABLE_NAMES = {"event_calendar_v1", "event_schedule_doc_v1", "forecast_model_registry"}
# Stage 2 (CALENDAR_EVENT_RISK_SPECIFICATION.md §7): the event_v2 ingestion
# family — NEW tables created additively by the same create_all_tables path
from backend.eventcal.models import EVENTCAL_TABLES  # noqa: E402
EVENTCAL_TABLE_NAMES = {t.name for t in EVENTCAL_TABLES}


class TestAdditiveCreation:

    def test_create_all_tables_adds_only_new_tables(self, tmp_path, monkeypatch):
        import backend.db.session as session_mod
        path = tmp_path / "old_live.db"
        eng = create_engine(f"sqlite:///{path}")
        legacy = [t for t in Base.metadata.sorted_tables
                  if t.name not in RULE_TABLE_NAMES | EVENTCAL_TABLE_NAMES]
        Base.metadata.create_all(eng, tables=legacy)            # what an older build created
        with eng.begin() as c:
            c.execute(text("INSERT INTO chain_snapshot (id, ts_utc, ts_ist, symbol, expiry, spot, status) "
                           "VALUES (1, '2026-11-09T10:05:00Z', '2026-11-09T15:35:00+05:30', 'NIFTY', "
                           "'2026-11-17', 25500.0, 'ok')"))
            c.execute(text("INSERT INTO position (id, strategy, status) VALUES (1, 'iron_fly', 'open')"))
        insp = inspect(eng)
        before_tables = set(insp.get_table_names())
        assert not (before_tables & RULE_TABLE_NAMES)
        before_cols = {t: [c["name"] for c in insp.get_columns(t)] for t in before_tables}

        monkeypatch.setattr(session_mod, "_engine", eng)
        monkeypatch.setattr(session_mod, "_DB_PATH", path)
        session_mod.create_all_tables()
        session_mod.create_all_tables()                         # idempotent

        insp = inspect(eng)
        after = set(insp.get_table_names())
        assert after == before_tables | RULE_TABLE_NAMES | S4_TABLE_NAMES | EVENTCAL_TABLE_NAMES
        assert {t: [c["name"] for c in insp.get_columns(t)] for t in before_tables} == before_cols
        with eng.connect() as c:
            assert c.execute(text("SELECT spot FROM chain_snapshot WHERE id = 1")).scalar() == 25500.0
            assert c.execute(text("SELECT strategy FROM position WHERE id = 1")).scalar() == "iron_fly"
            trg = {r[0] for r in c.execute(text("SELECT name FROM sqlite_master WHERE type = 'trigger'"))}
        assert {"trg_rule_version_no_update", "trg_rule_version_no_delete",
                "trg_rule_evaluation_no_update", "trg_rule_evaluation_no_delete"} <= trg

        S = sessionmaker(bind=eng)
        with S() as s:
            assert register_all(s)["inserted"] == len(registry.RULE_VERSIONS)   # 12 per version 1-4, 6 in v5
            assert len(registry.RULE_VERSIONS) == sum(12 if v <= 4 else 6
                                                      for v in {r.version for r in registry.RULE_VERSIONS})
            s.commit()
        with S() as s:
            assert register_all(s)["inserted"] == 0


# ── 9. API + startup registration ──────────────────────────────────────────────

@pytest.fixture
def rules_api(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from backend.api.routes import rules as rules_routes
    from backend.db.session import get_db

    eng = create_engine(f"sqlite:///{tmp_path / 'api.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(eng)
    S = sessionmaker(bind=eng)
    from contextlib import contextmanager

    @contextmanager
    def factory():
        s = S()
        try:
            yield s
            s.commit()
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()

    res = rules_routes.register_at_startup(factory)
    assert res["ok"] is True, res
    app = FastAPI()
    app.include_router(rules_routes.router, prefix="/api")

    def override():
        s = S()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = override
    client = TestClient(app)
    client.factory = factory
    return client


class TestRulesAPI:

    def test_list(self, rules_api):
        body = rules_api.get("/api/rules").json()
        assert body["family"] == "IRON_CONDOR_V1" and body["execution"] == "PAPER_ONLY"
        # 9 v1-v4 ablation ids + the 3 NOADX15 of version 5 (A17)
        assert body["primary"] == list(PRIMARY_IDS) and len(body["ablation"]) == 12
        assert body["source"] == "backend/rules/definitions/iron_condor_v1.toml"
        assert body["registry_table_present"] is True
        versions = sorted({r.version for r in registry.RULE_VERSIONS})
        assert versions[:3] == [1, 2, 3]
        assert body["rule_versions_available"] == versions and body["latest_version"] == versions[-1]
        assert {k: body["decision_time_by_version"][k] for k in ("1", "2", "3")} == \
            {"1": "10:00:00", "2": "15:00:00", "3": "15:00:00"}
        assert set(body["decision_time_by_version"]) == {str(v) for v in versions}
        assert len(body["versions"]) == len(registry.RULE_VERSIONS) == sum(12 if v <= 4 else 6 for v in versions)
        for v in body["versions"]:
            rv = registry.get_rule(v["rule_id"], v["version"])
            assert v["content_hash"] == rv.content_hash and v["registered"] is True
            assert "A6" in v["assumption_ids"]
            # version N is superseded by version N+1 of the same rule_id; the latest is current
            nxt = registry.get_rule(v["rule_id"], v["version"] + 1)
            assert v["superseded_by"] == (nxt.content_hash if nxt else None)
            assert ("A14" in v["assumption_ids"]) == (v["version"] >= 2)        # 15:00 decision (v2+)
            assert ("A15" in v["assumption_ids"]) == (v["version"] >= 3)        # 25 % sizing (v3+)
            assert ("A16" in v["assumption_ids"]) == (v["version"] >= 4)        # short-strike IV (v4+)
        assert "REJECTED_FEATURE_UNAVAILABLE" in body["extension_statuses"]
        assert {a["id"] for a in body["assumptions"]} >= {"A1", "A13"}

    def test_get_one(self, rules_api):
        body = rules_api.get("/api/rules/IRON_CONDOR_V1_STRICT_NOEV").json()
        assert body["kind"] == "ablation" and body["ablation_of"] == "IRON_CONDOR_V1_STRICT"
        assert body["profile"]["adx15_max"] == 20.0 and body["disabled_gates"] == ["expected_value"]
        assert body["template"]["dte"]["target_calendar_days"] == 14
        versions = sorted({r.version for r in registry.RULE_VERSIONS})
        # NOEV exists in versions 1-4 only (version 5 has no EV gate, A17)
        noev = [v for v in versions if v <= 4]
        assert body["versions"] == noev and body["version"] == noev[-1]   # default: its latest
        assert json.loads(body["canonical_json"])["rule_id"] == "IRON_CONDOR_V1_STRICT_NOEV"
        v1 = rules_api.get("/api/rules/IRON_CONDOR_V1_STRICT_NOEV", params={"version": 1}).json()
        assert v1["version"] == 1 and v1["content_hash"] == PINNED_HASHES["IRON_CONDOR_V1_STRICT_NOEV"]
        assert rules_api.get("/api/rules/NOPE").status_code == 404
        assert rules_api.get("/api/rules/IRON_CONDOR_V1_STRICT", params={"version": 9}).status_code == 404

    def test_compare(self, rules_api):
        body = rules_api.get("/api/rules/compare", params={"version": 1}).json()
        assert body["version"] == 1 and body["previous_version"] is None
        assert body["template_identical"] is True
        assert body["template_hash"] == _rule("IRON_CONDOR_V1_RELAXED").template_hash
        assert body["rule_ids"] == list(PRIMARY_IDS)
        rows = {r["field"]: r for r in body["thresholds"]}
        assert rows["adx15_max"]["values"] == {"IRON_CONDOR_V1_RELAXED": 30.0, "IRON_CONDOR_V1_BALANCED": 25.0,
                                               "IRON_CONDOR_V1_STRICT": 20.0}
        assert rows["adx15_max"]["differs"] is True and rows["require_positive_ev"]["differs"] is False
        full = rules_api.get("/api/rules/compare", params={"include_ablations": True, "version": 1}).json()
        assert len(full["rule_ids"]) == 12 and full["template_identical"] is True
        assert {r["field"]: r for r in full["thresholds"]}["enabled_gates"]["differs"] is True

    def test_conflict_at_startup_is_reported_not_written(self, rules_api, monkeypatch):
        from backend.api.routes import rules as rules_routes
        rv = _rule("IRON_CONDOR_V1_BALANCED")
        changed = dataclasses.replace(rv, profile=dataclasses.replace(rv.profile, adx15_max=24.0))
        monkeypatch.setattr(registry, "RULE_VERSIONS", tuple(
            changed if (r.rule_id, r.version) == (rv.rule_id, rv.version) else r for r in registry.RULE_VERSIONS))
        res = rules_routes.register_at_startup(rules_api.factory)
        assert res["ok"] is False and "RuleVersionConflict" in res["error"]
        with rules_api.factory() as s:
            assert s.query(RuleVersionRow).filter_by(rule_id=rv.rule_id, version=1).one().content_hash \
                == rv.content_hash

    def test_main_app_mounts_rules_router(self):
        from backend.main import app
        paths = set(app.openapi()["paths"])
        assert {"/api/rules", "/api/rules/compare", "/api/rules/{rule_id}"} <= paths


# ── 10. recommendation conflict fix ────────────────────────────────────────────

class TestRecommendationGate:

    def test_gate_recommendation_unit(self):
        from backend.quant.strategy_scorer import gate_recommendation
        res = {"recommendation": "iron_condor"}
        out = gate_recommendation(res, {"final": "NO_TRADE", "structure": None,
                                        "reasons_against": ["regime R4 (trend) — short gamma is RED"]})
        assert out == {"recommendation": None, "ranking_leader": "iron_condor", "ranking_leader_blocked": True,
                       "ranking_leader_block_reasons": ["regime R4 (trend) — short gamma is RED"]}
        out = gate_recommendation(res, {"final": "GREEN", "structure": "iron_condor"})
        assert out["recommendation"] == "iron_condor" and out["ranking_leader_blocked"] is False
        out = gate_recommendation(res, {"final": "AMBER", "structure": "iron_fly", "reasons_against": []})
        assert out["recommendation"] == "iron_fly" and out["ranking_leader_blocked"] is True
        assert "approves iron_fly" in out["ranking_leader_block_reasons"][0]
        out = gate_recommendation(res, None)
        assert out["recommendation"] is None and out["ranking_leader_blocked"] is True
        assert gate_recommendation({"recommendation": None}, {"final": "RED"})["ranking_leader_blocked"] is False

    def test_api_r4_no_trade_has_null_recommendation(self, tmp_path, monkeypatch):
        from tests.test_expiry_compare import _build_api, _rich_settings, R4_FEATS
        _rich_settings(monkeypatch)
        with _build_api(tmp_path, monkeypatch, features=R4_FEATS) as api:
            body = api.get("/api/strategy/score", params={"symbol": "NIFTY"}).json()
        assert body["decision"]["final"] == "NO_TRADE"
        assert body["recommendation"] is None
        assert body["ranking_leader"] in ("iron_fly", "iron_condor")
        assert body["ranking_leader_blocked"] is True
        assert body["ranking_leader_block_reasons"] == body["decision"]["reasons_against"]

    def test_api_approved_decision_keeps_recommendation(self, tmp_path, monkeypatch):
        from tests.test_expiry_compare import _build_api, _rich_settings, R1_FEATS
        _rich_settings(monkeypatch)
        with _build_api(tmp_path, monkeypatch, features=R1_FEATS) as api:
            body = api.get("/api/strategy/score", params={"symbol": "NIFTY"}).json()
        assert body["decision"]["final"] in ("GREEN", "AMBER")
        assert body["recommendation"] == body["decision"]["structure"]
        assert body["ranking_leader_blocked"] is (body["ranking_leader"] != body["recommendation"])


class TestFrontendRecommendationBadge:
    HTML = (ROOT / "frontend" / "index.html").read_text()
    JS = HTML[HTML.find("<script>") + len("<script>"):HTML.rfind("</script>")]

    def _fn(self, name):
        m = re.search(rf"function\s+{re.escape(name)}\s*\(", self.JS)
        assert m, name
        nxt = re.search(r"\n(?:async\s+)?function\s+\w+\s*\(", self.JS[m.end():])
        return self.JS[m.start(): m.end() + nxt.start()] if nxt else self.JS[m.start():]

    def test_approved_recommendation_requires_green_or_amber(self):
        body = self._fn("approvedRecommendation")
        assert "d.final==='GREEN' || d.final==='AMBER'" in body
        assert "rec===d.structure" in body

    def test_rec_badge_only_for_approved(self):
        body = self._fn("renderStrategySelector")
        assert "const isRec = approvedRec!=null && approvedRec===stratKey;" in body
        # the old ranking-driven flags are gone
        assert "recommendation==='iron_condor'" not in body
        assert "recommendation==='short_strangle'" not in body
        assert "recIsfly,  false" not in body
        # "✓ REC" is drawn only on the isRec branch
        rec_idx = body.index("✓ REC</span>")
        assert body.rfind("isRec?", 0, rec_idx) > body.rfind("isBlockedLeader", 0, rec_idx)
        # "Best fit" only inside the approvedRec branch; blocked text otherwise
        bf = body.index(">Best fit<")
        assert body.rfind("approvedRec ?", 0, bf) != -1
        assert "Ranked #1 — BLOCKED: " in body and "#1 BLOCKED" in body
        assert "Best fit (ranking only)" not in self.HTML

    def test_decision_panel_rendered_before_score_bars(self):
        body = self._fn("renderStrategySelector")
        assert body.index("${decisionHtml}") < body.index("${scoreBar('iron_fly'")

    def test_inline_script_parses(self):
        import shutil
        node = shutil.which("node")
        if not node:
            pytest.skip("node not installed")
        tmp = ROOT / "tests" / "__pycache__"
        tmp.mkdir(exist_ok=True)
        f = tmp / "_rules_v1_inline.js"
        f.write_text(self.JS)
        try:
            subprocess.run([node, "--check", str(f)], check=True, capture_output=True)
        finally:
            f.unlink(missing_ok=True)
