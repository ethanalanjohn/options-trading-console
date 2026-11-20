"""
Rule version 6 (A18, 2026-11-20): the I6 DECISION-LAG bound is split from
the STALENESS bound.  data_quality.max_decision_lag_s = 240 (v1-v5: None =
the same 60 s as max_quote_age_s); staleness (fetched - data_ts, A2) stays
60 s.  Everything else is version 5 unchanged.

  1. registration: counts, v1-v5 hashes / evaluations unchanged, v6 pins
  2. template / schema: T6 = T5 + max_decision_lag_s; legacy default omitted
  3. assumptions: A14-A17 restated, A18 on version 6 only
  4. evaluation: decision lag 61-240 s passes v6 / fails v5; 241 s fails;
     staleness > 60 s and pre-decision quotes still fail; strike-IV as_of
  5. gate inputs: the live provider passes the decision-lag bound
  6. capture window: 240 s, <= the paper rule's bound, before the next tick
  7. paper job on v6 (6 variants); S7 stays on v4
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import json
import tomllib
from pathlib import Path

import pytest
import pytz
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.rules import gate_inputs as GI
from backend.rules import registry
from backend.rules.evaluate import evaluate_session
from backend.rules.models import RULE_TABLES, RuleVersionRow, ensure_rule_triggers
from backend.rules.schema import DataQualityRule, RuleDefinitionError, build, to_plain
from backend.rules.store import register_all
from tests import v4_golden_scenarios as G
from tests import v5_golden_scenarios as G5
from tests import v6_golden_scenarios as G6

IST = pytz.timezone("Asia/Kolkata")
FIX = Path(__file__).resolve().parent / "fixtures"
ROOT = Path(__file__).resolve().parents[1]
PROFILES = ("RELAXED", "BALANCED", "STRICT")

# pinned once computed (2026-11-20); a change here is a NEW version, never an edit
PINNED_V6_TEMPLATE_HASH = "7d10de3baa7ab1842720d5a642e7f04031528d0b572c018ea005c4f68ad513d5"
PINNED_V6_HASHES = {
    "IRON_CONDOR_V1_RELAXED": "e86481bf91d28d98fe89c75018a39fc5c39caef02628ebef67848bd69912cfc9",
    "IRON_CONDOR_V1_BALANCED": "d32dd388d60fd705c7ba259a33c1fe964653bd459a629ab84da8ce326e4f4c12",
    "IRON_CONDOR_V1_STRICT": "d071fcc39e4ff145dd8669d4ad907bd40e9e7e5a157cec7fb4268ed19b3b6962",
    "IRON_CONDOR_V1_RELAXED_NOADX15": "bb946dc6f59aa5a8e7a53e0c494f25670ae6e6800bbcb1933a2249dac972d41c",
    "IRON_CONDOR_V1_BALANCED_NOADX15": "2a0bc7f833cd3c89b1eaec7139e89ab557a1e6323896844bc5c1157938be8b08",
    "IRON_CONDOR_V1_STRICT_NOADX15": "4ba2d6146abb0d6c5fc7ec4c5519304801d5ed22e3418ab01b9748d73a58d4a9",
}
BOUND_V6 = 240


def _rv(rid="IRON_CONDOR_V1_BALANCED", v=6):
    return registry.get_rule(rid, v)


def _eval(v, name, rid="IRON_CONDOR_V1_BALANCED"):
    rv = _rv(rid, v)
    return evaluate_session(rv, G6.scenarios(G._decision(rv))[name])


def _eval_lag(v, lag, rid="IRON_CONDOR_V1_BALANCED"):
    """The all-pass scenario with first quotes stamped decision + lag s (lags
    outside G6.LAGS_S are built here, so the stored v5 golden is untouched)."""
    rv = _rv(rid, v)
    return evaluate_session(rv, G6.timed_inputs(G._decision(rv), lag))


def _dq(res):
    return res.gate("data_quality")


def _metric(gate, name):
    return next(m for m in gate.metrics if m.name == name)


# ── 1. registration ───────────────────────────────────────────────────────────

class TestRegistration:

    def test_counts(self):
        assert len(registry.RULE_VERSIONS) == 60 and len(registry.ALL_RULE_VERSIONS) == 75
        v6 = [r for r in registry.ALL_RULE_VERSIONS if r.version == 6]
        assert sorted(r.rule_id for r in v6 if r.kind == "primary") == sorted(
            f"IRON_CONDOR_V1_{p}" for p in PROFILES)
        assert sorted(r.rule_id for r in v6 if r.kind == "ablation") == sorted(
            f"IRON_CONDOR_V1_{p}_NOADX15" for p in PROFILES)
        # no DAILYRESEARCH@6: the daily tier has no quote stamps (R1), so it would be @5 under a new hash
        assert registry.research_rules(6) == [] and len(registry.research_rules(5)) == 3

    def test_v6_pins(self):
        assert _rv().template_hash == PINNED_V6_TEMPLATE_HASH
        assert {rid: _rv(rid).content_hash for rid in PINNED_V6_HASHES} == PINNED_V6_HASHES

    def test_v1_v4_hashes_unchanged(self):
        pinned = json.loads((FIX / "rules_v1_v4_hashes.json").read_text())
        cur = {f"{r.rule_id}@{r.version}": {"content_hash": r.content_hash, "template_hash": r.template_hash,
                                             "profile_hash": r.profile_hash}
               for r in registry.ALL_RULE_VERSIONS if r.version <= 4}
        assert len(pinned) == 60 and cur == pinned

    def test_v5_hashes_unchanged(self):
        """Stored with the pre-version-6 code (tests/fixtures/rules_v5_hashes.json)."""
        pinned = json.loads((FIX / "rules_v5_hashes.json").read_text())
        cur = {f"{r.rule_id}@{r.version}": {"content_hash": r.content_hash, "template_hash": r.template_hash,
                                             "profile_hash": r.profile_hash}
               for r in registry.ALL_RULE_VERSIONS if r.version == 5}
        assert len(pinned) == 9 and cur == pinned

    def test_v1_v5_evaluations_unchanged(self):
        """v5: every scenario of tests/v6_golden_scenarios.py (incl. the timing
        variants) for every v5 rule, stored before version 6 was added."""
        golden = json.loads(G6.GOLDEN.read_text())
        assert len(golden) == 306 and G6.evaluate_all() == golden
        assert G5.evaluate_all() == json.loads(G5.GOLDEN.read_text())

    def test_legacy_field_omitted_for_v1_v5(self):
        for r in registry.ALL_RULE_VERSIONS:
            cj = r.canonical_json
            if r.version <= 5:
                assert "max_decision_lag_s" not in cj, (r.rule_id, r.version)
                assert r.template.data_quality.max_decision_lag_s is None
            else:
                assert '"max_decision_lag_s":240' in cj

    @pytest.fixture
    def S(self, tmp_path):
        eng = create_engine(f"sqlite:///{tmp_path / 'r6.db'}")
        from backend.db.models import Base
        Base.metadata.create_all(eng, tables=list(RULE_TABLES))
        ensure_rule_triggers(eng)
        return sessionmaker(bind=eng)

    def test_register_v6_into_a_db_holding_v1_v5(self, S):
        with S() as s:
            assert register_all(s, [r for r in registry.RULE_VERSIONS if r.version <= 5])["inserted"] == 54
            s.commit()
            before = {(r.rule_id, r.version): (r.content_hash, r.canonical_json, r.superseded_by)
                      for r in s.query(RuleVersionRow)}
        with S() as s:
            res = register_all(s)
            s.commit()
            # the 3 primaries and the 3 NOADX15 ablations link v5 → v6
            assert res == {"definitions": 60, "inserted": 6, "superseded_linked": 6}
            rows = {(r.rule_id, r.version): r for r in s.query(RuleVersionRow)}
            for k, (h, cj, sup) in before.items():
                assert (rows[k].content_hash, rows[k].canonical_json) == (h, cj)
                if k[1] != 5:
                    assert rows[k].superseded_by == sup
            for rid in PINNED_V6_HASHES:
                assert rows[(rid, 5)].superseded_by == rows[(rid, 6)].content_hash == PINNED_V6_HASHES[rid]
                assert rows[(rid, 6)].superseded_by is None
            assert register_all(s)["inserted"] == 0


# ── 2. template and schema ───────────────────────────────────────────────────

class TestTemplateAndSchema:

    def test_t6_differs_from_t5_only_in_the_decision_lag_bound(self):
        t5, t6 = to_plain(_rv(v=5).template, include_defaults=True), to_plain(_rv().template, include_defaults=True)
        assert {k for k in set(t5) | set(t6) if t5.get(k) != t6.get(k)} == {"template_id", "data_quality"}
        dq = {k for k in t5["data_quality"] if t5["data_quality"][k] != t6["data_quality"][k]}
        assert dq == {"max_decision_lag_s"}
        assert t5["data_quality"]["max_decision_lag_s"] is None and t6["data_quality"]["max_decision_lag_s"] == 240
        assert t6["template_id"] == "IC_V1_T6" and t6["data_quality"]["max_quote_age_s"] == 60

    def test_bounds_by_version(self):
        for r in registry.ALL_RULE_VERSIONS:
            dq = r.template.data_quality
            assert dq.max_quote_age_s == 60                                     # staleness, every version
            assert dq.decision_lag_bound_s == (BOUND_V6 if r.version == 6 else 60), (r.rule_id, r.version)

    def test_profiles_reused_from_v5(self):
        for p in PROFILES:
            rid = f"IRON_CONDOR_V1_{p}"
            assert _rv(rid).profile == _rv(rid, 5).profile and _rv(rid).profile_hash == _rv(rid, 5).profile_hash
            nox = rid + "_NOADX15"
            assert _rv(nox).profile_hash == _rv(nox, 5).profile_hash and _rv(nox).disabled_gates == ("adx15",)
            assert _rv(rid).gates == _rv(rid, 5).gates and _rv(rid).absent_gates == _rv(rid, 5).absent_gates

    def test_schema_field_validation(self):
        base = to_plain(_rv(v=5).template.data_quality)
        assert "max_decision_lag_s" not in base                              # omitted at the legacy default
        assert build(DataQualityRule, base).decision_lag_bound_s == 60
        assert build(DataQualityRule, {**base, "max_decision_lag_s": 300}).decision_lag_bound_s == 300
        for bad in (0, -1):
            with pytest.raises(RuleDefinitionError, match="max_decision_lag_s must be > 0"):
                build(DataQualityRule, {**base, "max_decision_lag_s": bad})
        with pytest.raises(RuleDefinitionError, match="expected an integer"):
            build(DataQualityRule, {**base, "max_decision_lag_s": 180.5})


# ── 3. assumptions ───────────────────────────────────────────────────────────

class TestAssumptions:

    def test_a14_a17_restated_a18_on_version_6_only(self):
        for r in registry.ALL_RULE_VERSIONS:
            ids = {a.id for a in r.assumptions}
            assert ("A18" in ids) == (r.version == 6), (r.rule_id, r.version)
            if r.version == 6:
                assert {"A14", "A15", "A16", "A17", "A18"} <= ids
        v5_a17 = next(a for a in _rv(v=5).assumptions if a.id == "A17")
        assert "version 6" not in v5_a17.decision                         # v5's text is untouched

    def test_a18_statements(self):
        a18 = next(a for a in _rv().assumptions if a.id == "A18")
        assert a18.status == "ACCEPTED_DEFAULT"
        assert a18.title == "I6 decision-lag bound 240 s, staleness bound 60 s (version 6)"
        for s in ("2026-11-20", "yea go for it",
                  # decision (1): the 180 s proposal, verbatim
                  "'a rule v6 that changes only that limit, to 180 s, and lets the capture wait up to 180 s. "
                  "Everything else stays exactly as v5. The reason is purely about data timing, not performance'",
                  # decision (2): the follow-up question, the chosen answer and its description, verbatim
                  "'how late after 15:00 may NSE's quotes be stamped and still count? You approved 180 s; "
                  "I then suggested 240 s'",
                  "'240 s (Recommended)'",
                  "'On Friday NSE's stamp was stuck for at least 95 s, and the next stamp I can see is 15:04:31, "
                  "so 180 s might not have been enough. The cost is that quotes up to 4 minutes after 15:00 can "
                  "be used, instead of 3.'",
                  "+25 s", "+32 s", "+52 s", "14:59:31", "14:59:55",
                  "15:04:31", "+271 s", "not necessarily the first post-15:00 stamp", "is unknown",
                  "REJECTED_DATA_QUALITY", "max_decision_lag_s = 240", "max_quote_age_s = 60 s",
                  "STALENESS", "DECISION LAG", "240 s", "operational data-timing change, not performance-driven",
                  "no backtest or paper P&L was consulted", "daily-tier backtest is unaffected",
                  "up to 4 minutes after 15:00:00", "differ slightly from a 15:00:00 price",
                  "FIRST ones stamped at/after the decision", "accepted by the user's decisions of 2026-11-20 (1) and (2)"):
            assert s in a18.decision, s


# ── 4. evaluation ────────────────────────────────────────────────────────────

class TestDecisionLag:

    @pytest.mark.parametrize("lag", [61, 120, 180, 181, 239, 240])
    def test_lag_61_to_240_passes_v6_fails_v5(self, lag):
        r6, r5 = _eval_lag(6, lag), _eval_lag(5, lag)
        assert _dq(r6).state == "passed" and r6.status.value != "REJECTED_DATA_QUALITY"
        assert _dq(r5).state == "failed" and r5.status.value == "REJECTED_DATA_QUALITY"
        assert any(f"exceed {60}s" in x or f"exceeds {60}s" in x for x in _dq(r5).reasons)
        for name in ("data_ts_lag_after_decision_s", "chain_captured_ts_lag_after_decision_s",
                     "chain_data_ts_lag_after_decision_s"):
            m6, m5 = _metric(_dq(r6), name), _metric(_dq(r5), name)
            assert (m6.value, m6.threshold, m6.passed) == (lag, BOUND_V6, True)
            assert (m5.value, m5.threshold, m5.passed) == (lag, 60, False)

    @pytest.mark.parametrize("lag", [241, 300])
    def test_lag_beyond_240_fails_v6(self, lag):
        for rid in ("IRON_CONDOR_V1_BALANCED", "IRON_CONDOR_V1_STRICT_NOADX15"):
            r = _eval_lag(6, lag, rid)
            assert r.status.value == "REJECTED_DATA_QUALITY" and _dq(r).state == "failed"
            assert f"quotes stamped {lag}s after the decision exceed {BOUND_V6}s: not the next executable " \
                   f"quotes (I6, look-ahead)" in _dq(r).reasons
            assert f"chain snapshot captured {lag}s after the decision exceeds {BOUND_V6}s: not the next " \
                   f"executable quotes (I6, look-ahead)" in _dq(r).reasons

    def test_within_60_passes_both(self):
        for v in (5, 6):
            assert _dq(_eval(v, "lag_+20s")).state == "passed" and _dq(_eval(v, "lag_+60s")).state == "passed"

    def test_pre_decision_quotes_still_fail_v6(self):
        r = _eval(6, "lag_-5s")
        assert r.status.value == "REJECTED_DATA_QUALITY"
        assert any("precede the decision instant (I6)" in x for x in _dq(r).reasons)

    @pytest.mark.parametrize("name,lag", [("lag_+20s_stale_61s", 20), ("lag_+120s_stale_61s", 120)])
    def test_staleness_over_60_still_fails_v6(self, name, lag):
        r = _eval(6, name)
        assert r.status.value == "REJECTED_DATA_QUALITY"
        reasons = _dq(r).reasons
        assert "quote age 61s outside [0, 60]s (snapshot_data_ts_vs_fetched_ts)" in reasons
        assert "chain_snapshot 7: quote age 61s outside [0, 60]s (snapshot_data_ts_vs_fetched_ts)" in reasons
        assert not any("after the decision exceed" in x for x in reasons)      # the lag itself is inside 240 s
        for nm in ("quote_age_s", "chain_quote_age_s"):
            m = _metric(_dq(r), nm)
            assert (m.value, m.threshold, m.passed) == (61, 60, False)

    def test_strike_iv_as_of_bound(self):
        """The short-strike IV look-ahead check uses the decision-lag bound."""
        def lookahead(v, siv_lag):
            rv = _rv(v=v)
            inp = G6.timed_inputs(G._decision(rv), 20, strike_iv_lag_s=siv_lag)
            return [x for x in evaluate_session(rv, inp).gate("iv_premium").reasons if "look-ahead" in x]
        assert lookahead(5, 120) and "(> 60s): look-ahead" in lookahead(5, 120)[0]
        assert lookahead(6, 120) == [] and lookahead(6, 180) == [] and lookahead(6, 240) == []
        assert lookahead(6, 241) and "241s after the decision (> 240s): look-ahead" in lookahead(6, 241)[0]


# ── 5. gate inputs on the live path ──────────────────────────────────────────

class TestGateInputs:

    def test_atm_iv_and_strike_iv_helpers_take_the_bound(self):
        dts = IST.localize(dt.datetime(2026, 11, 20, 15, 0))
        ch = G._chain(dts)
        ec = dataclasses.replace(ch.chains[G.EXPIRY], captured_ts_ist=dts + dt.timedelta(seconds=150))
        ch = dataclasses.replace(ch, chains={G.EXPIRY: ec})
        rvf = G._fc(12.0, dts)
        assert "look-ahead" in GI.live_strike_ivs(ch, G.EXPIRY, dts, rvf, max_quote_age_s=60).unavailable_reason
        assert GI.live_strike_ivs(ch, G.EXPIRY, dts, rvf, max_quote_age_s=BOUND_V6).unavailable_reason is None
        iv = GI.IVObservation(0.13, dts + dt.timedelta(seconds=150), GI.IV_SOURCE_LIVE, None)
        fc = type("F", (), {"model_ref": "m", "available": True, "trained_until": None, "vol_ann": 0.12,
                            "reason": None})()
        auth = type("A", (), {"authorised": True, "reason": None})()
        a60 = GI.iv_premium_input(dts, iv, fc, auth, horizon_desc="h", max_quote_age_s=60)
        a_v6 = GI.iv_premium_input(dts, iv, fc, auth, horizon_desc="h", max_quote_age_s=BOUND_V6)
        assert a60.value is None and "observed 150s after the decision (> 60s): look-ahead" in a60.unavailable_reason
        assert a_v6.unavailable_reason is None and a_v6.value == pytest.approx(1.0)

    @pytest.mark.parametrize("v,bound", [(5, 60), (6, BOUND_V6)])
    def test_live_provider_passes_the_decision_lag_bound(self, tmp_path, monkeypatch, v, bound):
        from sqlalchemy.orm import Session
        from backend.rules.experiment import LiveProvider
        from tests.test_s5_experiment import TestPaperJob, _engine
        eng = _engine(tmp_path, f"live_v{v}.db")
        day = dt.date(2026, 11, 11)
        TestPaperJob()._live_day(eng, day, at=dt.time(15, 0))
        seen = {}
        real_s, real_a = GI.live_strike_ivs, GI.iv_premium_input
        monkeypatch.setattr(GI, "live_strike_ivs",
                            lambda *a, **k: seen.setdefault("strike", k["max_quote_age_s"]) and real_s(*a, **k))
        monkeypatch.setattr(GI, "iv_premium_input",
                            lambda *a, **k: seen.setdefault("atm", k["max_quote_age_s"]) and real_a(*a, **k))
        with Session(eng) as db:
            P = LiveProvider(eng, db, _rv(v=v).template)
            assert P._decision_lag_bound_s() == bound
            P.prepare(P.sessions(day, day)[0])
        assert seen.get("strike") == bound
        assert seen.get("atm", bound) == bound          # only when an RV forecast exists (none in this fixture)


# ── 6. capture window ────────────────────────────────────────────────────────

class TestCaptureWindow:

    def test_config_and_default_are_240(self):
        from backend.settings import ScheduleSettings, get_settings
        assert ScheduleSettings().v1_decision_capture_window_s == 240.0
        assert get_settings().schedule.v1_decision_capture_window_s == 240.0
        raw = tomllib.loads((ROOT / "config.toml").read_text())
        assert raw["schedule"]["v1_decision_capture_window_s"] == 240

    def test_window_within_the_paper_rule_bound_and_before_the_next_tick(self):
        from backend.rules.paper import paper_rules
        from backend.settings import get_settings
        win = float(get_settings().schedule.v1_decision_capture_window_s)
        assert win <= paper_rules()[0].template.data_quality.decision_lag_bound_s == BOUND_V6
        dec = IST.localize(dt.datetime(2026, 11, 20, 15, 0))
        assert dec + dt.timedelta(seconds=win) == IST.localize(dt.datetime(2026, 11, 20, 15, 4))     # 15:04:00
        assert dec + dt.timedelta(seconds=win) < IST.localize(dt.datetime(2026, 11, 20, 15, 5))

    def test_check_capture_window(self, monkeypatch):
        import backend.main as main_mod
        from backend.settings import get_settings
        from tests.test_s5_experiment import set_experiment_cfg
        s = get_settings()
        assert main_mod._check_capture_window(s) is None
        wide = s.model_copy(update={"schedule": s.schedule.model_copy(update={"v1_decision_capture_window_s": 241.0})})
        assert "exceeds the paper rule version's I6 decision-lag bound 240 s" in main_mod._check_capture_window(wide)
        set_experiment_cfg(monkeypatch, paper_rule_version=5)        # v5's bound is 60 s
        assert "decision-lag bound 60 s" in main_mod._check_capture_window(s)


# ── 7. paper job ─────────────────────────────────────────────────────────────

class TestPaper:

    def test_paper_runs_v6(self):
        from backend.rules import paper as P
        assert P.paper_rule_version() == 6
        rs = P.paper_rules()
        assert len(rs) == 6 and {r.version for r in rs} == {6} and {r.template.template_id for r in rs} == {"IC_V1_T6"}
        assert P.decision_hm() == (15, 0)

    @pytest.mark.parametrize("v", [5, 6])
    def test_paper_job_with_quotes_stamped_125s_late(self, tmp_path, monkeypatch, v):
        """First post-decision stamp 15:02:05 (+125 s): v6 passes data quality,
        v5 rejects it.  Paper only."""
        from backend.rules.paper import run_paper_evaluation
        from tests.test_s5_experiment import TestPaperJob, _engine, _q, set_experiment_cfg
        if v == 5:
            set_experiment_cfg(monkeypatch, paper_rule_version=5)
        eng = _engine(tmp_path, f"paper_v{v}.db")
        TestPaperJob()._live_day(eng, dt.date(2026, 11, 11), at=dt.time(15, 2))
        out = run_paper_evaluation(eng, now=IST.localize(dt.datetime(2026, 11, 11, 15, 5)), wait_s=0)
        assert out["rule_version"] == v and len(out["variants"]) == 6
        rows = _q(eng, "SELECT rule_id, version, status, metrics_json FROM rule_evaluation WHERE mode = 'paper'")
        assert len(rows) == 6 and {r[1] for r in rows} == {v}
        for rid, ver, status, mj in rows:
            dq = json.loads(mj)["data_quality"]
            lag = next(m for m in dq["metrics"] if m["name"] == "data_ts_lag_after_decision_s")
            assert lag["value"] == 125 and lag["threshold"] == (BOUND_V6 if v == 6 else 60)
            if v == 6:
                assert dq["state"] == "passed" and status != "REJECTED_DATA_QUALITY", rid
            else:
                assert dq["state"] == "failed" and status == "REJECTED_DATA_QUALITY", rid

    def test_s7_and_frozen_references_stay_pinned(self):
        from backend.forecast.s7_contracts import S7_RULE_VERSION
        assert S7_RULE_VERSION == 4
        import scripts.v5_ev_report as EV
        assert EV.V5_RULES == tuple(f"IRON_CONDOR_V1_{p}_DAILYRESEARCH@5" for p in PROFILES)
        assert EV.prereg_sha256() == EV.PREREG_SHA256
