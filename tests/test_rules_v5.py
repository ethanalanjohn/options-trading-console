"""
Rule version 5 (A17, 2026-11-18): the stress / touch / expected-value gates
are REMOVED from the rule and the iv_premium gate is measured on the
session-matched clock (IV × sqrt(T_used·252 / N), RV over decision..expiry).

  1. registration: counts, v1-v4 hashes / evaluations unchanged, v5 pins
  2. template / profile: T5 = T4 + entry_gates + two clock fields; P1 reused
  3. evaluation: no stress / touch / EV gate in any v5 result; no fallback
  4. the session-matched clock: cases A / B / C, Muhurat, look-ahead canary
  5. known answer: live snapshot 16090 (2026-11-18 15:00:52, expiry 2026-12-01)
  6. paper job on v5; S7 identities stay on v4
  7. the pre-registered EV report script (synthetic data only)
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import json
import math
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytz
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from backend.rules import gate_inputs as GI
from backend.rules import registry
from backend.rules.evaluate import (
    EvaluationInputs, EventWindowInput, FeatureInput, evaluate_session,
)
from backend.rules.models import RULE_TABLES, RuleVersionRow, ensure_rule_triggers
from backend.rules.schema import TOGGLEABLE_GATES, to_plain
from backend.rules.store import register_all, register_research
from tests import v4_golden_scenarios as G4
from tests import v5_golden_scenarios as G5

IST = pytz.timezone("Asia/Kolkata")
FIX = Path(__file__).resolve().parent / "fixtures"
PROFILES = ("RELAXED", "BALANCED", "STRICT")
ABSENT = ("stress_probability", "touch_probability", "expected_value")

# pinned once computed (2026-11-18); a change here is a NEW version, never an edit
PINNED_V5_TEMPLATE_HASH = "501954d4ff0540d68620303f3ec3bebeab439c6abf40074b7d6045bbe5c7d648"
PINNED_V5_HASHES = {
    "IRON_CONDOR_V1_RELAXED": "2f0c4e9f9339de9525e2c276645863cbb685ff996113d8bfa5385cd737956e95",
    "IRON_CONDOR_V1_BALANCED": "3f4cde253662575a1eb98e6a26d636df7212aec84e0f149da3ee0bf7a18aefeb",
    "IRON_CONDOR_V1_STRICT": "9b24ae50659f0cc1b709706b4fa803aab94fba3d11fd6713838c199f94a3335a",
}
USER_WORDS = ("drop the stress touch expected value and just give me an expected value for each strategy "
              "based on all the other rules and simulation")


def _rv(rid="IRON_CONDOR_V1_BALANCED", v=5):
    return registry.get_rule(rid, v)


# ── 1. registration ───────────────────────────────────────────────────────────

class TestRegistration:

    def test_counts(self):
        # + version 6 (A18, 2026-11-20): 3 primaries + 3 NOADX15, no DAILYRESEARCH (tests/test_rules_v6.py)
        assert len(registry.RULE_VERSIONS) == 60 and len(registry.ALL_RULE_VERSIONS) == 75
        v5 = [r for r in registry.ALL_RULE_VERSIONS if r.version == 5]
        assert sorted(r.rule_id for r in v5 if r.kind == "primary") == sorted(
            f"IRON_CONDOR_V1_{p}" for p in PROFILES)
        assert sorted(r.rule_id for r in v5 if r.kind == "ablation" and r.research is None) == sorted(
            f"IRON_CONDOR_V1_{p}_NOADX15" for p in PROFILES)
        assert sorted(r.rule_id for r in registry.research_rules(5)) == sorted(
            f"IRON_CONDOR_V1_{p}_DAILYRESEARCH" for p in PROFILES)
        # NOEV / NOFORECAST / NOFORECAST_NOADX15 exist for versions 1-4 only
        for suf in ("NOEV", "NOFORECAST", "NOFORECAST_NOADX15"):
            assert sorted({r.version for r in registry.ALL_RULE_VERSIONS if r.rule_id.endswith("_" + suf)}) == [1, 2, 3, 4]
        assert {r.version for r in registry.ALL_RULE_VERSIONS if r.rule_id.endswith("_NOADX15")
                and "NOFORECAST" not in r.rule_id} == {5, 6}

    def test_v1_v4_hashes_unchanged(self):
        pinned = json.loads((FIX / "rules_v1_v4_hashes.json").read_text())
        cur = {f"{r.rule_id}@{r.version}": {"content_hash": r.content_hash, "template_hash": r.template_hash,
                                             "profile_hash": r.profile_hash}
               for r in registry.ALL_RULE_VERSIONS if r.version <= 4}
        assert len(pinned) == 60 and cur == pinned

    def test_v1_v4_evaluations_unchanged(self):
        assert G5.evaluate_all() == json.loads(G5.GOLDEN.read_text())
        assert G4.evaluate_all() == json.loads(G4.GOLDEN.read_text())

    def test_legacy_fields_omitted_for_v1_v4(self):
        for r in registry.ALL_RULE_VERSIONS:
            cj = r.canonical_json
            if r.version <= 4:
                assert "iv_premium_clock" not in cj and "iv_premium_rv_horizon" not in cj and "entry_gates" not in cj
            else:
                assert '"iv_premium_clock":"session_matched"' in cj and '"entry_gates"' in cj

    def test_v5_pins(self):
        assert _rv().template_hash == PINNED_V5_TEMPLATE_HASH
        assert {p: _rv(p).content_hash for p in PINNED_V5_HASHES} == PINNED_V5_HASHES

    @pytest.fixture
    def S(self, tmp_path):
        eng = create_engine(f"sqlite:///{tmp_path / 'r5.db'}")
        from backend.db.models import Base
        Base.metadata.create_all(eng, tables=list(RULE_TABLES))
        ensure_rule_triggers(eng)
        return sessionmaker(bind=eng)

    def test_register_v5_into_a_db_holding_v1_v4(self, S):
        with S() as s:
            assert register_all(s, [r for r in registry.RULE_VERSIONS if r.version <= 4])["inserted"] == 48
            s.commit()
            before = {(r.rule_id, r.version): (r.content_hash, r.canonical_json) for r in s.query(RuleVersionRow)}
        with S() as s:
            res = register_all(s, [r for r in registry.RULE_VERSIONS if r.version <= 5])
            s.commit()
            # only the 3 primaries link v4 → v5 (NOEV / NOFORECAST / NOFORECAST_NOADX15 have no v5)
            assert res == {"definitions": 54, "inserted": 6, "superseded_linked": 3}
            rows = {(r.rule_id, r.version): r for r in s.query(RuleVersionRow)}
            for k, (h, cj) in before.items():
                assert (rows[k].content_hash, rows[k].canonical_json) == (h, cj)
            for p in PROFILES:
                rid = f"IRON_CONDOR_V1_{p}"
                assert rows[(rid, 4)].superseded_by == rows[(rid, 5)].content_hash
                assert rows[(rid + "_NOFORECAST_NOADX15", 4)].superseded_by is None
            res = register_research(s, registry.research_rules(5))
            s.commit()
            assert res["inserted"] == 3
            assert register_all(s, [r for r in registry.RULE_VERSIONS if r.version <= 5])["inserted"] == 0


# ── 2. template and profiles ─────────────────────────────────────────────────

class TestTemplateAndProfiles:

    def test_t5_differs_from_t4_only_in_the_gates_and_the_clock(self):
        t4, t5 = to_plain(_rv(v=4).template, include_defaults=True), to_plain(_rv().template, include_defaults=True)
        diff = {k for k in set(t4) | set(t5) if t4.get(k) != t5.get(k)}
        assert diff == {"template_id", "entry_gates", "forecast_quality"}
        fq = {k for k in t4["forecast_quality"] if t4["forecast_quality"][k] != t5["forecast_quality"][k]}
        assert fq == {"iv_premium_clock", "iv_premium_rv_horizon"}
        assert t5["forecast_quality"]["iv_premium_clock"] == "session_matched"
        assert t5["forecast_quality"]["iv_premium_rv_horizon"] == "decision_to_expiry"
        assert t5["forecast_quality"]["iv_premium_measure"] == "short_strikes_mean"
        assert t5["entry_gates"] == ["iv_premium", "adx15", "event_risk"] and t5["template_id"] == "IC_V1_T5"
        # DTE, strikes, wings, quality, liquidity, credit, sizing, exits (incl. emergency), decision time
        for part in ("dte", "strikes", "wings", "data_quality", "sizing", "exits", "entry", "concurrency",
                     "quantities", "comparators", "stress_event", "holding_horizon", "cost_model_id"):
            assert t4[part] == t5[part], part

    def test_profiles_reused_unchanged_thresholds_not_refit(self):
        for p in PROFILES:
            rid = f"IRON_CONDOR_V1_{p}"
            assert _rv(rid).profile == _rv(rid, 4).profile and _rv(rid).profile_hash == _rv(rid, 4).profile_hash
        assert {r.profile.name: (r.profile.iv_premium_min_volpts, r.profile.adx15_max, r.profile.event_window_sessions)
                for r in registry.primary_rules(5)} == {"RELAXED": (0.0, 30.0, 1), "BALANCED": (0.5, 25.0, 2),
                                                        "STRICT": (1.0, 20.0, 3)}

    def test_gates_absent_not_disabled(self):
        for r in registry.ALL_RULE_VERSIONS:
            if r.version >= 5:                          # version 6 (A18) keeps v5's gates
                assert set(r.absent_gates) == set(ABSENT)
                assert not set(r.gates) & set(ABSENT) and not set(r.disabled_gates) & set(ABSENT)
            else:
                assert r.absent_gates == () and set(r.gates) | set(r.disabled_gates) == set(TOGGLEABLE_GATES)
        assert _rv("IRON_CONDOR_V1_BALANCED_NOADX15").disabled_gates == ("adx15",)
        assert _rv("IRON_CONDOR_V1_BALANCED_DAILYRESEARCH").disabled_gates == ("adx15",)
        assert _rv("IRON_CONDOR_V1_BALANCED_DAILYRESEARCH").research.regime_id == "DAILY_RESEARCH_V5"
        assert _rv("IRON_CONDOR_V1_BALANCED_DAILYRESEARCH").version == 5

    def test_ablation_may_not_disable_an_absent_gate(self):
        import copy
        import tomllib
        from backend.rules.schema import RuleDefinitionError
        raw = tomllib.loads(registry.IRON_CONDOR_V1_FILE.read_text())
        raw = copy.deepcopy(raw)
        next(a for a in raw["ablations"] if a["suffix"] == "NOEV")["versions"] = [1, 2, 3, 4, 5]
        with pytest.raises(RuleDefinitionError, match="does not have"):
            registry.load_definitions(raw)

    def test_a17_on_version_5_only_with_the_required_statements(self):
        for r in registry.ALL_RULE_VERSIONS:
            # version 6 (A18, 2026-11-20) restates A17 (tests/test_rules_v6.py)
            assert ("A17" in {a.id for a in r.assumptions}) == (r.version in (5, 6)), (r.rule_id, r.version)
        a17 = next(a for a in _rv().assumptions if a.id == "A17")
        assert a17.status == "ACCEPTED_DEFAULT"
        for s in (USER_WORDS, "fix the IV-premium clock mismatch", "NOT re-fit", "tuned on any backtest",
                  "0 / 0.5 / 1", "T_used", "sqrt(T_used x 252 / N)", "MUHURAT_SESSIONS", "case A", "Case B",
                  "Case C", "no fallback", "composition residual", "cannot fire", "S7_RULE_VERSION = 4",
                  "+0.86", "+0.20", "+0.49", "+1.13", "+1.15", "13 %", "25 %", "5845e4d3"):
            assert s in a17.decision, s
        r2 = {a.id: a for a in _rv("IRON_CONDOR_V1_BALANCED_DAILYRESEARCH").assumptions}
        assert "R2_V5" in r2 and "R2" not in r2 and r2["R2_V5"].status == "PROPOSED_RESEARCH_ASSUMPTION_PENDING_USER"
        assert "R2" in {a.id for a in _rv("IRON_CONDOR_V1_BALANCED_DAILYRESEARCH", 4).assumptions}

    def test_forecaster_config_unchanged(self):
        from backend.forecast.rv import forecasters_from_rules_toml
        har = forecasters_from_rules_toml()["RV_HAR"]
        assert f"{har.model_id}@v{har.version}#{har.hash}".startswith("RV_HAR_V1@v1#912908cf5eae")


# ── 3. evaluation ─────────────────────────────────────────────────────────────

class TestEvaluation:

    def test_no_stress_touch_ev_gate_in_any_v5_result(self):
        for rv in [r for r in registry.ALL_RULE_VERSIONS if r.version == 5]:
            for name, inp in G5.scenarios(G4._decision(rv)).items():
                res = evaluate_session(rv, inp)
                gates = [g.gate for g in res.gates]
                assert not set(gates) & set(ABSENT), (rv.rule_id, name)
                assert res.first_failed_gate not in ABSENT
                if "event_risk" in gates:
                    assert res.gate("event_risk").order == 13
                assert len(gates) <= 11

    def test_v5_without_clock_inputs_is_unavailable_never_the_raw_premium(self):
        rv = _rv("IRON_CONDOR_V1_RELAXED")              # threshold 0: the raw premium would pass
        dts = G4._decision(rv)
        inp = G5.scenarios(dts)["chain_selected_all_pass+strike_iv"]
        res = evaluate_session(rv, inp)
        g = res.gate("iv_premium")
        assert g.state == "unavailable" and res.status.value == "REJECTED_FORECAST_UNAVAILABLE"
        assert any("T_used" in x for x in g.reasons) and any("no fallback" in x for x in g.reasons)
        m = {x.name: x.value for x in g.metrics}
        assert m["iv_minus_forecast_rv"] is None and m["iv_premium_raw_volpts"] is None
        # with T_used and N supplied, the same input is measured on the matched clock
        s = dataclasses.replace(inp.iv_premium_short_strikes, t_used_years=10.0 / 252, clock_n=8.0,
                                clock_desc="test", clock_as_of=dts)
        g2 = evaluate_session(rv, dataclasses.replace(inp, iv_premium_short_strikes=s)).gate("iv_premium")
        m2 = {x.name: x.value for x in g2.metrics}
        f = math.sqrt(10.0 / 8.0)
        assert m2["iv_clock_factor"] == pytest.approx(f)
        assert m2["iv_minus_forecast_rv"] == pytest.approx(m2["short_strikes_mean_iv"] * f * 100 - 12.0)
        bad = dataclasses.replace(s, clock_n=None, clock_desc="expiry 2026-11-24 is not a session")
        g3 = evaluate_session(rv, dataclasses.replace(inp, iv_premium_short_strikes=bad)).gate("iv_premium")
        assert g3.state == "unavailable" and any("not a session" in x for x in g3.reasons)


# ── 4. the session-matched clock ─────────────────────────────────────────────

def _d(s):
    return dt.date.fromisoformat(s)


R_NOV = [_d(x) for x in ("2026-11-17", "2026-11-18", "2026-11-19", "2026-11-20", "2026-11-23", "2026-11-25",
                         "2026-11-26", "2026-11-27", "2026-11-30", "2026-12-01", "2026-12-02")]


class TestSessionClock:

    def test_case_a_live_and_daily(self):
        X = _d("2026-12-01")
        n, desc = GI.session_units_to_settlement(IST.localize(dt.datetime(2026, 11, 18, 15, 0, 52)), X, R_NOV)
        assert n == pytest.approx(8.0776889, abs=1e-7) and "case A" in desc
        n, _ = GI.session_units_to_settlement(IST.localize(dt.datetime(2026, 11, 17, 15, 30)), X, R_NOV)
        assert n == pytest.approx(9.0)                       # daily: f = 0 at the previous 15:30 close
        assert GI.expiry_horizon_sessions(_d("2026-11-18"), X, R_NOV) == (9, pytest.approx(
            GI.expiry_horizon_sessions(_d("2026-11-18"), X, R_NOV)[1]))

    def test_case_b_and_c(self):
        X = _d("2026-12-01")
        n, desc = GI.session_units_to_settlement(IST.localize(dt.datetime(2026, 12, 1, 15, 0)), X, R_NOV)
        assert n == pytest.approx(30 / 375) and "case B" in desc
        assert GI.session_units_to_settlement(IST.localize(dt.datetime(2026, 12, 1, 15, 30)), X, R_NOV)[0] is None
        assert GI.session_units_to_settlement(IST.localize(dt.datetime(2026, 12, 2, 10, 0)), X, R_NOV)[0] is None

    def test_unavailable_cases(self):
        at = IST.localize(dt.datetime(2026, 11, 18, 15, 0))
        assert GI.session_units_to_settlement(at, _d("2026-11-24"), R_NOV)[0] is None       # holiday expiry
        assert GI.session_units_to_settlement(at, _d("2026-12-08"), R_NOV)[0] is None       # R ends before X
        assert GI.session_units_to_settlement(at, _d("2026-12-01"),
                                              [r for r in R_NOV if r != _d("2026-11-18")])[0] is None
        assert GI.session_units_to_settlement(None, _d("2026-12-01"), R_NOV)[0] is None
        sat = IST.localize(dt.datetime(2026, 11, 21, 15, 0))
        assert GI.session_units_to_settlement(sat, _d("2026-12-01"), R_NOV + [_d("2026-11-21")])[0] is None
        assert GI.expiry_horizon_sessions(_d("2026-11-18"), _d("2026-12-08"), R_NOV)[0] is None

    def test_muhurat_counts_as_a_return_on_both_sides(self):
        """2025-10-21 has a daily_ohlc close but no bhavcopy rows: R adds it."""
        S = [_d(x) for x in ("2025-10-16", "2025-10-17", "2025-10-20", "2025-10-23", "2025-10-24", "2025-10-27",
                             "2025-10-28")]
        R = GI.return_date_index(S)
        assert _d("2025-10-21") in R and _d("2025-10-21") not in S
        X = _d("2025-10-28")
        n, _ = GI.session_units_to_settlement(IST.localize(dt.datetime(2025, 10, 17, 15, 30)), X, R)
        assert n == pytest.approx(6.0)                       # 20, 21 (Muhurat), 23, 24, 27, + 28
        assert GI.expiry_horizon_sessions(_d("2025-10-20"), X, R)[0] == 6
        bars = [b for b in R if b != _d("2025-10-21")]
        assert GI.return_index_consistency(R, R, _d("2025-10-17"), X) is None
        assert "disagree" in GI.return_index_consistency(R, bars, _d("2025-10-17"), X)

    def test_look_ahead_canary_future_sessions_move_n_only_through_r(self):
        at = IST.localize(dt.datetime(2026, 11, 18, 15, 0, 52))
        X = _d("2026-12-01")
        n0, _ = GI.session_units_to_settlement(at, X, R_NOV)
        n1, _ = GI.session_units_to_settlement(at, X, sorted(R_NOV + [_d("2026-11-24")]))
        assert n1 - n0 == pytest.approx(1.0)                 # one more return date in the window, nothing else
        n2, _ = GI.session_units_to_settlement(at, X, R_NOV + [_d("2026-12-03")])
        assert n2 == n0                                      # after the expiry: no effect


# ── 5. known answer: snapshot 16090 ──────────────────────────────────────────

def _fixture():
    return json.loads((FIX / "v5_snapshot_16090.json").read_text())


def _fixture_provider_inputs(no_atm_obs: bool = False):
    """The live provider's own v5 code path (_GateInputsMixin._session_matched)
    on the read-only extract of snapshot 16090.  no_atm_obs: the session had no
    ATM IV observation, so _iv_inputs gave version 4 no RV input (rvf None)."""
    from backend.forecast.rv import DailyBar, forecasters_from_rules_toml
    from backend.quant.contracts import spec_for
    from backend.rules.experiment import _GateInputsMixin, _calendar_trading_days, _t_used_conformance
    from backend.rules.select import ChainQuote, ExpiryChain, SessionChain, SOURCE_LIVE, TIER_LIVE
    fx = _fixture()
    sn = fx["snapshot"]
    D, X = _d("2026-11-18"), _d(sn["expiry"])
    dts = IST.localize(dt.datetime(2026, 11, 18, 15, 0, 0))
    ts = dt.datetime.fromisoformat(sn["data_ts_ist"])
    rows = tuple(ChainQuote(strike=float(r["strike"]), opt_type=r["opt_type"], bid=r["bid"], ask=r["ask"],
                            bid_qty=r["bid_qty"], ask_qty=r["ask_qty"], ltp=r["ltp"], volume=r["volume"],
                            iv=r["iv_own"], delta=r["delta"], gamma=r["gamma"], vega=r["vega"], theta=r["theta"],
                            delta_source="stored chain_row.delta" if r["delta"] is not None else "")
                 for r in fx["chain_rows"])
    ec = ExpiryChain(expiry=X, rows=rows, forward=sn["forward"], forward_source="chain_snapshot.forward",
                     snapshot_id=sn["id"], captured_ts_ist=dt.datetime.fromisoformat(sn["ts_ist"]), data_ts_ist=ts,
                     fetched_ts_ist=dt.datetime.fromisoformat(sn["fetched_ts_ist"]), T_years=sn["dte_eff"],
                     weekend_weight=sn["weekend_weight"])
    listed = tuple(_d(x) for x in fx["listed_expiries_2026_11_18"])
    chain = SessionChain(SOURCE_LIVE, TIER_LIVE, D, listed, "fixture", {X: ec}, spot=sn["spot"],
                         spot_source="fixture", as_of=dts)
    # the LiveProvider session rule: bhavcopy dates ∪ live day ∪ feed.calendar days
    bh = [_d(x) for x in fx["bhavcopy_sessions_from_2026_10_01"]]
    sessions = sorted(set(bh) | {D} | set(_calendar_trading_days(bh[0], D + dt.timedelta(days=60))))
    bars = [DailyBar(_d(b["date"]), b["open"], b["high"], b["low"], b["close"])
            for b in fx["daily_ohlc_nifty_before_2026_11_18"]]

    class P(_GateInputsMixin):
        pass
    p = P()
    p.T = _rv("IRON_CONDOR_V1_BALANCED").template
    p.prim = forecasters_from_rules_toml()["RV_HAR"]
    p.bars = bars
    p.auth_row, p.min_oos = None, 250
    p.FR = SimpleNamespace(authorise_point_forecast=lambda row, d, n: SimpleNamespace(authorised=True, reason="ok"))
    h4, h4d = GI.holding_horizon_sessions(D, X, sessions)
    rvf_v4 = p._rv_input(D, dts, h4, h4d)
    s = GI.live_strike_ivs(chain, X, dts, rvf_v4)
    atm = GI.live_atm_iv(chain, X)
    if no_atm_obs:
        s = GI.live_strike_ivs(chain, X, dts, None)          # what v4 gets: no RV input
        rvf_v4, atm = None, SimpleNamespace(iv=None)
    s = p._session_matched(s, D, dts, X, sessions, rvf_v4, atm_iv=atm.iv,
                           t_used_source="chain_snapshot.dte_eff", conformance=_t_used_conformance(ec))
    spec = spec_for("NIFTY", D)
    inp = EvaluationInputs(session_date=D, decision_ts_ist=dts, open_positions_this_variant=0, data_tier=TIER_LIVE,
                           data_ts_ist=ts, fetched_ts_ist=ec.fetched_ts_ist, listed_expiries=listed,
                           listed_strikes=ec.strikes, contract_strike_step=spec.strike_step, lot_size=spec.lot_size,
                           spot_at_decision=sn["spot"], equity_inr=200_000.0, open_risk_inr=0.0, chain=chain,
                           est_round_trip_costs_inr_per_lot=400.0, iv_premium_short_strikes=s,
                           adx15=FeatureInput(None, None, "fixture", unavailable_reason="not in the fixture"),
                           events=EventWindowInput(True, (), "fixture"))
    return s, h4, inp


class TestKnownAnswer16090:

    def test_inputs(self):
        s, h4, _ = _fixture_provider_inputs()
        assert h4 == 8 and dict(s.clock_info)["h"] == 9 and dict(s.clock_info)["h_v4"] == 8
        assert s.t_used_years == pytest.approx(0.04098289241622575, abs=0)
        assert s.t_used_years * 252 == pytest.approx(10.3276889, abs=1e-7)
        assert s.clock_n == pytest.approx(8.0776889, abs=1e-7)
        assert dict(s.clock_info)["closed_days_to_expiry"] == 5
        assert dict(s.clock_info)["t_used_conformance"] == "ok"
        assert s.rv_forecast.value == pytest.approx(14.056881, abs=5e-6)            # HAR at h = 9
        assert s.rv_forecast_v4_horizon.value == pytest.approx(14.056652, abs=5e-6)  # v4's h = 8

    def test_gate_value(self):
        _, _, inp = _fixture_provider_inputs()
        res = evaluate_session(_rv("IRON_CONDOR_V1_BALANCED_NOADX15"), inp)
        g = res.gate("iv_premium")
        m = {x.name: x.value for x in g.metrics}
        assert g.state == "passed"
        assert m["short_put_iv"] == 0.13839516809933156 and m["short_call_iv"] == 0.13029408937247638
        assert m["iv_clock_factor"] == pytest.approx(1.1307276, abs=1e-7)
        assert m["short_strikes_mean_iv_matched"] * 100 == pytest.approx(15.190719, abs=1e-6)
        assert m["iv_minus_forecast_rv"] == pytest.approx(1.133838, abs=1e-6)        # ≈ +1.134
        assert m["iv_premium_raw_volpts"] == pytest.approx(-0.622, abs=1e-3)         # v4's logged value
        assert m["atm_iv_minus_forecast_rv_matched"] == pytest.approx(0.659, abs=1e-3)
        assert res.status.value == "APPROVED" or res.first_failed_gate not in ("iv_premium",) + ABSENT
        # v4 on the same input is the raw premium (unchanged definition)
        v4 = evaluate_session(_rv("IRON_CONDOR_V1_BALANCED_NOFORECAST_NOADX15", 4),
                              dataclasses.replace(inp, iv_premium_short_strikes=dataclasses.replace(
                                  inp.iv_premium_short_strikes,
                                  rv_forecast=inp.iv_premium_short_strikes.rv_forecast_v4_horizon)))
        assert {x.name: x.value for x in v4.gate("iv_premium").metrics}["iv_minus_forecast_rv"] == \
            pytest.approx(-0.622, abs=1e-3)


    def test_no_atm_observation_is_unavailable_as_in_v4(self):
        """A17 (8): without the ATM IV observation v4's short-strike gate has no
        RV input and is unavailable; v5's is unavailable too (no own D..X RV)."""
        s, _, inp = _fixture_provider_inputs(no_atm_obs=True)
        assert s.rv_forecast is not None and s.rv_forecast.unavailable_reason
        assert "exactly as in version 4" in s.rv_forecast.unavailable_reason
        for rid, v in (("IRON_CONDOR_V1_BALANCED_NOADX15", 5), ("IRON_CONDOR_V1_BALANCED_NOFORECAST_NOADX15", 4)):
            res = evaluate_session(_rv(rid, v), dataclasses.replace(inp, iv_premium_short_strikes=s))
            assert res.gate("iv_premium").state == "unavailable", (rid, v)
            assert res.status.value == "REJECTED_FORECAST_UNAVAILABLE"
        m = {x.name: x.value for x in evaluate_session(_rv("IRON_CONDOR_V1_BALANCED_NOADX15"), dataclasses.replace(
            inp, iv_premium_short_strikes=s)).gate("iv_premium").metrics}
        assert m["iv_minus_forecast_rv"] is None

    def test_matched_atm_signal_exposed(self):
        from backend.rules import reports as R
        assert R.SIGNAL_METRICS["iv_premium_atm_matched_volpts"] == ("iv_premium", "atm_iv_minus_forecast_rv_matched")
        assert R.SIGNAL_METRICS["iv_premium_atm_volpts"] == ("iv_premium", "atm_iv_minus_forecast_rv")
        html = (Path(__file__).resolve().parents[1] / "frontend" / "index.html").read_text()
        assert "iv_premium_atm_matched_volpts" in html and "ATM matched" in html


# ── 6. paper job and S7 identities ───────────────────────────────────────────

class TestPaperAndS7:

    def test_paper_runs_v5_only(self, monkeypatch):
        from backend.rules import paper as P
        from tests.test_s5_experiment import set_experiment_cfg
        set_experiment_cfg(monkeypatch, paper_rule_version=5)     # shipped: 6 since 2026-11-20 (test_rules_v6)
        assert P.paper_rule_version() == 5
        rs = P.paper_rules()
        assert len(rs) == 6 and {r.version for r in rs} == {5} and {r.template.template_id for r in rs} == {"IC_V1_T5"}
        assert P.decision_hm() == (15, 0)

    def test_paper_job_end_to_end(self, tmp_path, monkeypatch):
        from backend.rules import reports as R
        from backend.rules.paper import run_paper_evaluation
        from tests.test_s5_experiment import TestPaperJob, _engine, _q, set_experiment_cfg
        set_experiment_cfg(monkeypatch, paper_rule_version=5)     # shipped: 6 since 2026-11-20 (test_rules_v6)
        eng = _engine(tmp_path, "paper_v5.db")
        TestPaperJob()._live_day(eng, dt.date(2026, 11, 11), at=dt.time(15, 0))
        out = run_paper_evaluation(eng, now=IST.localize(dt.datetime(2026, 11, 11, 15, 2)), wait_s=0)
        assert out["rule_version"] == 5 and len(out["variants"]) == 6
        rows = _q(eng, "SELECT rule_id, version, metrics_json FROM rule_evaluation WHERE mode = 'paper'")
        assert len(rows) == 6 and {r[1] for r in rows} == {5}
        for rid, ver, mj in rows:
            m = json.loads(mj)
            assert not set(m) & set(ABSENT), rid
            g = m["iv_premium"]
            names = {x["name"]: x for x in g["metrics"]}
            assert names["iv_premium_clock"]["value"] == "session_matched"
            # the fixture has no daily bars (no RV forecast) and no dte_eff (no T_used):
            # unavailable, and never a raw-premium value in its place
            if g["state"] != "not_evaluated":
                assert g["state"] == "unavailable" and names["iv_minus_forecast_rv"]["value"] is None
        lat = R.paper_latest(eng)
        assert lat["paper_rule_version"] == 5 and all(v["paper_active"] for v in lat["variants"])
        sig = lat["variants"][0]["signals"]
        assert sig["stress_prob"]["state"] == "absent" and sig["touch_prob"]["state"] == "absent"

    def test_live_provider_carries_dte_eff_as_t_used(self, tmp_path):
        """LiveProvider.prepare (the paper job's provider) on v5: T_used is the
        snapshot's stored dte_eff, the clock is computed from data_ts_ist, and
        a holiday expiry (the fixture's 2026-11-24) makes N unavailable."""
        from sqlalchemy.orm import Session
        from backend.quant import pricing
        from backend.rules.experiment import LiveProvider
        from tests.test_s5_experiment import TestPaperJob, _engine
        eng = _engine(tmp_path, "live_v5.db")
        day = dt.date(2026, 11, 11)
        TestPaperJob()._live_day(eng, day, at=dt.time(15, 0))
        with eng.begin() as c:
            for sid, ts, e in c.execute(text("SELECT id, data_ts_ist, expiry FROM chain_snapshot")).fetchall():
                c.execute(text("UPDATE chain_snapshot SET dte_eff = :t, weekend_weight = 0.45 WHERE id = :i"),
                          {"t": pricing.time_to_expiry(ts, e, weekend_weight=0.45), "i": sid})
        with Session(eng) as db:
            P = LiveProvider(eng, db, _rv().template)
            prep = P.prepare(P.sessions(day, day)[0])
        s = prep.base.iv_premium_short_strikes
        assert s is not None and s.expiry == dt.date(2026, 11, 24)
        exp_t = pricing.time_to_expiry(s.clock_as_of, s.expiry, weekend_weight=0.45)
        assert s.t_used_years == exp_t and dict(s.clock_info)["t_used_conformance"] == "ok"
        assert s.clock_n is None and "2026-11-24 is not a session" in s.clock_desc
        assert prep.base.stress_prob is None and prep.base.touch_prob is None and prep.base.ev_net_inr is None

    def test_s7_identities_stay_on_v4(self):
        from backend.eventcal.calibration import FROZEN_S7_RULES_FINGERPRINT, FROZEN_S7_RULES_REF
        from backend.forecast import ev_path as EP
        from backend.forecast.s7_contracts import S7_RULE_VERSION
        from backend.forecast.s7_data import default_rule, rules_fingerprint, rules_ref
        from backend.forecast.stress import StressTransitionV1
        assert S7_RULE_VERSION == 4
        assert rules_ref(default_rule()) == FROZEN_S7_RULES_REF
        assert rules_fingerprint(default_rule().template) == FROZEN_S7_RULES_FINGERPRINT
        m = StressTransitionV1.from_rules()
        assert m.rule_version == 4 and m.identity_hash == StressTransitionV1.from_rules(4).identity_hash
        assert EP.paper_template() == _rv(v=4).template
        # v5's exits / stress_event are byte-identical, so the S7 code sees the same rules
        assert _rv().template.exits == _rv(v=4).template.exits
        assert _rv().template.stress_event == _rv(v=4).template.stress_event


    def test_s7_scripts_default_to_s7_rule_version(self, tmp_path, monkeypatch):
        """label_stress_episodes and s7_structure_sample default to the S7
        version (4), not the paper / latest version (5)."""
        from sqlalchemy import create_engine
        from backend.forecast.s7_contracts import S7_RULE_VERSION
        from scripts import label_stress_episodes as L
        from scripts import s7_structure_sample as S
        assert S7_RULE_VERSION == 4
        eng = create_engine(f"sqlite:///{tmp_path / 'lab.db'}")
        with eng.begin() as cx:
            cx.execute(text("CREATE TABLE fo_bhavcopy_row (trade_date TEXT, symbol TEXT)"))
            cx.execute(text("CREATE TABLE daily_ohlc (symbol TEXT, date TEXT, close REAL)"))
            cx.execute(text("CREATE TABLE india_vix_daily (date TEXT, close REAL)"))
            for i, d in enumerate(("2025-10-20", "2025-10-23")):
                cx.execute(text("INSERT INTO fo_bhavcopy_row VALUES (:d, 'NIFTY')"), {"d": d})
                cx.execute(text("INSERT INTO daily_ohlc VALUES ('NIFTY', :d, :c)"), {"d": d, "c": 100 + i})
                cx.execute(text("INSERT INTO india_vix_daily VALUES (:d, 15)"), {"d": d})
        assert L.run(eng)["rule_version"] == S7_RULE_VERSION
        seen = {}

        def stop(rid, ver):
            seen["v"] = ver
            return None                                            # makes main() return before any work
        monkeypatch.setattr(registry, "get_rule", stop)
        assert S.main(["--db", str(tmp_path / "lab.db"), "--dry-run", "--quiet"], out=lambda *a: None) == 2
        assert seen["v"] == S7_RULE_VERSION


# ── 7. the pre-registered EV report (synthetic data only) ────────────────────

class TestEVReportScript:

    def test_prereg_sha_pinned(self):
        from scripts import v5_ev_report as E
        assert E.prereg_sha256() == E.PREREG_SHA256
        assert hashlib.sha256(E.PREREG_PATH.read_bytes()).hexdigest() == E.PREREG_SHA256
        txt = E.PREREG_PATH.read_text()
        assert len(txt.split()) < 700                         # ≤ 1 page
        for s in ("descriptive only", "INSUFFICIENT EVIDENCE", "seed 12345", "B = 10 000", "+0.86", "5845e4d3",
                  "DAILYRESEARCH@5", "@4", "one `run_key`", "2026-11-18", "first completed run is binding",
                  "docs/V5_EV_RUN.json", "R2_V5", "PROPOSED_RESEARCH_ASSUMPTION_PENDING_USER", "not approved",
                  "from 2023-04-01", "+0.99", "+1.54", "14.72", "§5.5", "REJECTED_ADX"):
            assert s.lower() in txt.lower(), s
        assert E.DATE_TO == dt.date(2026, 11, 18) and E.DATE_TO.isoformat() in txt

    def test_metrics_hand_computed(self):
        from scripts import v5_ev_report as E
        m = E.ev_metrics([1000.0, -500.0, 2000.0, -1500.0], [2, 1, 2, 3], starting_equity=10_000.0,
                         months_in_range=2, entries=5, months_full_range=10)
        assert m["completed_trades"] == 4 and m["label"] == "INSUFFICIENT EVIDENCE"
        assert m["ev_inr_per_trade"] == pytest.approx(250.0)
        assert m["ev_inr_per_lot"] == pytest.approx((500 - 500 + 1000 - 500) / 4)
        assert m["median_inr"] == pytest.approx(250.0) and m["win_rate"] == 0.5
        assert m["avg_win_inr"] == 1500.0 and m["avg_loss_inr"] == -1000.0 and m["worst_trade_inr"] == -1500.0
        assert m["total_net_inr"] == 1000.0 and m["trades_per_month"] == 2.5
        assert m["trades_per_month_full_range"] == 0.5 and m["months_tradeable"] == 2
        # curve 10000, 11000, 10500, 12500, 11000 → max DD 1500 from 12500
        assert m["max_drawdown_inr"] == 1500.0 and m["max_drawdown_frac"] == pytest.approx(1500 / 12500)
        ci = m["ev_ci95"]
        assert ci["low"] <= 250.0 <= ci["high"] and "seed=12345" in ci["method"] and "B=10000" in ci["method"]
        big = E.ev_metrics([10.0] * 30, [1] * 30, starting_equity=1.0)
        assert big["label"] == "n >= 30" and big["ev_ci95"]["low"] == pytest.approx(10.0)
        empty = E.ev_metrics([], [], starting_equity=1.0)
        assert empty["ev_inr_per_trade"] is None and empty["label"] == "INSUFFICIENT EVIDENCE"

    def test_run_on_synthetic_data_once_only(self, tmp_path):
        from scripts import v5_ev_report as E
        from tests.test_s5_experiment import FROM, TO, ForceApprove, _bhav, _engine
        eng = _engine(tmp_path, "ev.db")
        _bhav(eng)
        ids = {f"IRON_CONDOR_V1_{p}_DAILYRESEARCH" for p in PROFILES}
        rep = E.run(eng, date_from=FROM, date_to=TO, run_key="synthetic0000001",
                    provenance={"prereg_sha256": E.PREREG_SHA256, "synthetic": True}, evaluator=ForceApprove(ids))
        assert set(rep["variants"]) == {f"{r}@v{v}" for r in ids for v in (4, 5)}
        assert rep["experiments"] == {"v5": "v5ev-synthetic0000001-v5", "v4": "v5ev-synthetic0000001-v4"}
        for k, m in rep["variants"].items():
            assert m["completed_trades"] >= 1 and m["label"] == "INSUFFICIENT EVIDENCE"
            assert m["ev_inr_per_trade"] is not None and m["content_hash"] is not None
        with eng.connect() as c:
            cfg = c.execute(text("SELECT config_json FROM experiment_run WHERE experiment_id = :e"),
                            {"e": rep["experiments"]["v5"]}).scalar()
        assert "synthetic0000001" in cfg and E.PREREG_SHA256 in cfg
        from backend.rules import reports as R
        for v in R.funnel(eng, rep["experiments"]["v5"])["variants"]:      # absent gates pass rows through
            st = v["stages"]
            for i, x in enumerate(st):
                if x.get("gate") in ABSENT:
                    assert x["count"] == st[i - 1]["count"] and "not part of this rule version" in x["note"]
        for k, m in rep["variants"].items():          # the synthetic range lies after 2023-04-01: same months
            assert m["tradeable_from"] == FROM.isoformat() and m["months_tradeable"] == m["months_full_range"] == 2
        j, md = E.write_outputs(rep, tmp_path / "out" / "ev")
        assert json.loads(j.read_text())["run_key"] == "synthetic0000001" and "INSUFFICIENT EVIDENCE" in md.read_text()
        with pytest.raises(E.EVReportError, match="never overwritten"):
            E.write_outputs(rep, tmp_path / "out" / "ev")
        with pytest.raises(E.EVReportError, match="already ran"):
            E.run(eng, date_from=FROM, date_to=TO, run_key="synthetic0000001", provenance={})

    def test_main_refuses_the_live_repo_and_a_wrong_prereg(self, tmp_path, monkeypatch, capsys):
        from scripts import v5_ev_report as E
        assert E.main(["--db", str(E.LIVE_REPO / "data" / "irondesk.db"), "--out", str(tmp_path / "x")]) == 2
        assert "live repo" in capsys.readouterr().err
        db = tmp_path / "copy.db"
        db.write_bytes(b"")
        monkeypatch.setattr(E, "PREREG_SHA256", "0" * 64)
        assert E.main(["--db", str(db), "--out", str(tmp_path / "x")]) == 2
        assert "sha256" in capsys.readouterr().err

    def test_tradeable_months_start_at_cost_coverage(self):
        from scripts import v5_ev_report as E
        assert E.tradeable_from(E.DATE_FROM) == dt.date(2023, 4, 1)
        assert E.tradeable_from(dt.date(2024, 1, 1)) == dt.date(2024, 1, 1)

    def test_ledger_one_binding_run(self, tmp_path):
        from scripts import v5_ev_report as E
        led = tmp_path / "V5_EV_RUN.json"
        assert E.read_ledger(led) == []
        E.ledger_check([], None)                                   # first run: allowed
        runs = [{"run_key": "k1", "status": "failed"}]
        E.write_ledger(runs, led)
        assert E.read_ledger(led) == runs and "first completed run is binding" in led.read_text().lower()
        with pytest.raises(E.EVReportError, match="happens once"):
            E.ledger_check(runs, None)
        with pytest.raises(E.EVReportError):
            E.ledger_check(runs, "   ")
        E.ledger_check(runs, "crash at 40 %")                     # explicit re-run reason: allowed, appended
        assert E.binding_run(runs) is None
        runs += [{"run_key": "k2", "status": "completed"}, {"run_key": "k3", "status": "completed"}]
        assert E.binding_run(runs)["run_key"] == "k2"            # the FIRST completed run
        md = E.to_markdown({"run_key": "k3", "prereg": "p", "provenance": {}, "date_from": "a", "date_to": "b",
                            "starting_equity_inr": 1.0, "note": "n", "variants": {}, "experiments": {},
                            "runtime_s": {}, "rerun_of": "k2", "rerun_reason": "data fix",
                            "accepted_pending_assumptions": ["R2_V5"],
                            "research_assumptions": {"R2_V5": {"approval_status": "NONE"}}})
        assert "NOT the binding run" in md and "`k2`" in md and "NOT approved by the user: R2_V5" in md
        assert "R2_V5 NONE" in md

    def test_research_assumptions_r2_v5_approved(self):
        from scripts import v5_ev_report as E
        ra = E.research_assumption_status()
        assert set(ra) == {"R1", "R2", "R2_V5", "R3"}
        # R2_V5 approved by the user on 2026-11-18 (approvals.toml)
        assert all(ra[k]["approval_status"] == "APPROVED" for k in ("R1", "R2", "R2_V5", "R3"))
        assert E.unapproved(ra, []) == []
        pending = {**ra, "R2_V5": {**ra["R2_V5"], "approval_status": "NONE"}}
        assert E.unapproved(pending, []) == ["R2_V5"] and E.unapproved(pending, ["R2_V5"]) == []

    def test_main_refuses_pending_assumption_ledger_outputs_and_short_db(self, tmp_path, monkeypatch, capsys):
        from scripts import v5_ev_report as E
        monkeypatch.setattr(E, "RUN_LEDGER", tmp_path / "led.json")
        monkeypatch.setattr(E, "git_head", lambda *a, **k: ("f" * 40, True))
        _real = E.research_assumption_status()
        monkeypatch.setattr(E, "research_assumption_status",       # simulate a missing approval
                            lambda: {**_real, "R2_V5": {**_real["R2_V5"], "approval_status": "NONE"}})
        db = tmp_path / "copy.db"
        eng = create_engine(f"sqlite:///{db}")
        with eng.begin() as c:
            c.execute(text("CREATE TABLE fo_bhavcopy_row (trade_date TEXT, symbol TEXT)"))
            c.execute(text("INSERT INTO fo_bhavcopy_row VALUES ('2026-11-17', 'NIFTY')"))
        out = tmp_path / "o" / "ev"
        assert E.main(["--db", str(db), "--out", str(out)]) == 2
        assert "R2_V5" in capsys.readouterr().err and not (tmp_path / "led.json").exists()
        assert E.main(["--db", str(db), "--out", str(out), "--accept-pending-assumption", "R2_V5"]) == 2
        assert "before the frozen DATE_TO" in capsys.readouterr().err and not (tmp_path / "led.json").exists()
        E.write_ledger([{"run_key": "k1", "status": "completed"}], tmp_path / "led.json")
        assert E.main(["--db", str(db), "--out", str(out), "--accept-pending-assumption", "R2_V5"]) == 2
        assert "happens once" in capsys.readouterr().err
        out.parent.mkdir(parents=True)
        out.with_suffix(".md").write_text("x")
        assert E.main(["--db", str(db), "--out", str(out)]) == 2
        assert "already exists" in capsys.readouterr().err

    def test_git_head_requires_committed_tracked_files(self, tmp_path):
        import subprocess
        from scripts import v5_ev_report as E

        def git(*a):
            subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t", *a],
                           check=True, capture_output=True)
        git("init", "-q")
        (tmp_path / "a.py").write_text("1")
        (tmp_path / ".gitignore").write_text("data/\n")
        git("add", "a.py", ".gitignore")
        git("commit", "-q", "-m", "x")
        head, clean = E.git_head(tmp_path, must_track=("a.py",))
        assert head and clean
        (tmp_path / "data").mkdir()
        (tmp_path / "data" / "db").write_text("ignored")
        assert E.git_head(tmp_path, must_track=("a.py",))[1]            # gitignored files do not count
        (tmp_path / "new.py").write_text("untracked")
        assert not E.git_head(tmp_path, must_track=("a.py",))[1]        # untracked files do
        (tmp_path / "new.py").unlink()
        assert not E.git_head(tmp_path, must_track=("a.py", "missing.py"))[1]
        (tmp_path / "a.py").write_text("2")
        assert not E.git_head(tmp_path, must_track=("a.py",))[1]

    def test_run_key_binds_every_input(self):
        from scripts import v5_ev_report as E
        base = ("a", {"f": "1"}, "h", {"r": "x"}, {"max": "2026-11-17"})
        k = E.compute_run_key(*base)
        assert len(k) == 16
        for i in range(5):
            alt = list(base)
            alt[i] = ("b" if isinstance(alt[i], str) else {**alt[i], "z": 1})
            assert E.compute_run_key(*alt) != k
        assert E.compute_run_key(*base, ["R2_V5"]) != k
        assert E.compute_run_key(*base, (), dt.date(2026, 11, 17)) != k
        assert E.compute_run_key(*base, (), E.DATE_TO) == k
