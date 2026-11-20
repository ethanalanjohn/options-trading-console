"""
IRON_CONDOR_V1 rule VERSION 4 (2026-11-12): version 3 (15:00:00 decision,
25 % sizing) with the iv_premium gate measured at the SHORT STRIKES —
mean(IV(short put), IV(short call)) − the same RV forecast — instead of ATM
IV − RV forecast (assumption A16).  The user's instruction of 2026-11-12 ("go
with option 1"): a condor sells the ~16-delta wings, which carry put skew, so
the premium it sells is measured there.  Measurement correctness for the
structure traded; NOT tuned on any backtest, thresholds unchanged.

Pins:
  1. version-4 hashes (own pins); versions 1-3 byte-identical (their pins in
     test_rules_v1/v2/v3 re-checked; the new schema field is omitted from
     their canonical JSON at its legacy default);
  2. template IC_V1_T4 differs from IC_V1_T3 ONLY in template_id and
     forecast_quality.iv_premium_measure; profiles identical; assumptions =
     version 3's + A16; A16 only on version 4;
  3. versions 1-3 evaluate exactly as before (stored golden of 540
     evaluations made with the pre-version-4 code);
  4. gate behaviour on synthetic chains: skewed wings pass where ATM fails;
     a missing short-leg IV is unavailable (never ATM); strikes failed →
     not_evaluated; RV / look-ahead / snapshot / expiry checks; the ATM premium
     is recorded as an informational metric and shown by the decision view;
  5. inputs: live = the decision snapshot's iv_own at the selected shorts;
     daily = the PREVIOUS session's closes (no look-ahead into D's closes);
     providers build them only for a short-strike template;
  6. paper: paper_rule_version() == 4, end to end on a live fixture day;
  7. registration of version 4 into a DB holding versions 1-3 is additive
     (superseded_by v3 → v4), primaries and DAILY_RESEARCH_V1_1500 research;
  8. API: compare defaults to v4 with exactly the measure + template_id diff.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import sessionmaker

from backend.db.models import Base
from backend.forecast import registry as FR
from backend.rules import gate_inputs as GI
from backend.rules import registry
from backend.rules import reports as R
from backend.rules.evaluate import (
    ForecastInput, IV_PREMIUM_PREREQUISITES, PREREQUISITES, StrikeIVInput, evaluate_session,
)
from backend.rules.models import RULE_TABLES, RuleVersionRow, ensure_rule_triggers
from backend.rules.schema import (
    ForecastQualityRule, IV_MEASURE_ATM, IV_MEASURE_SHORT_STRIKES_MEAN, RuleDefinitionError, build, to_plain,
)
from backend.rules.status import Status
from backend.rules.store import register_all, register_research
from tests import v4_golden_scenarios as G
from tests.test_rules_v1 import IST, PINNED_HASHES, PINNED_TEMPLATE_HASH, PRIMARY_IDS
from tests.test_rules_v2 import PINNED_V2_HASHES, PINNED_V2_TEMPLATE_HASH, _diff, _v
from tests.test_rules_v3 import PINNED_V3_PRIMARY_HASHES, PINNED_V3_TEMPLATE_HASH

PINNED_V4_TEMPLATE_HASH = "b95eab68fa9227ee258d3019cf48478c69cb6b4214436012c1246184bee667c4"
PINNED_V4_PRIMARY_HASHES = {
    "IRON_CONDOR_V1_RELAXED": "c052056a6efa9055c208138cf0430ae11162edc256d1c46ed2aea3b1e8aa4dc8",
    "IRON_CONDOR_V1_BALANCED": "4e570b76b7a3d6a400874280d4836c3120ca46f5c1804801948d93d2600f1b42",
    "IRON_CONDOR_V1_STRICT": "15dc6087377559887925a8decea686b7807481b2c3ec4645b341ce130a619bf3",
}
MEASURE_FIELD = "forecast_quality.iv_premium_measure"
DTS = IST.localize(dt.datetime(2026, 11, 6, 15, 0, 0))          # the v4 decision instant of the fixtures


def _rv(rid="IRON_CONDOR_V1_RELAXED", v=4):
    return registry.get_rule(rid, v)


# ── 1. hashes ─────────────────────────────────────────────────────────────────

class TestHashes:

    def test_pinned_v4_hashes(self):
        got = {k: r.content_hash for k, r in _v(4).items()}
        assert {k: got[k] for k in PINNED_V4_PRIMARY_HASHES} == PINNED_V4_PRIMARY_HASHES
        assert set(got) == set(PINNED_V2_HASHES)                  # the same 12 rule_ids
        assert {r.template_hash for r in list(_v(4).values()) + list(_v(4, research=True).values())} == \
            {PINNED_V4_TEMPLATE_HASH}
        earlier = set()
        for v in (1, 2, 3):
            earlier |= {r.content_hash for r in _v(v).values()} | {r.content_hash for r in _v(v, research=True).values()}
        assert not set(got.values()) & earlier

    def test_v1_v2_v3_unchanged(self):
        v1 = {k: r.content_hash for k, r in _v(1).items()}
        assert {k: v1[k] for k in PINNED_HASHES} == PINNED_HASHES
        assert {r.template_hash for r in _v(1).values()} == {PINNED_TEMPLATE_HASH}
        assert {k: r.content_hash for k, r in _v(2).items()} == PINNED_V2_HASHES
        assert {r.template_hash for r in _v(2).values()} == {PINNED_V2_TEMPLATE_HASH}
        v3 = {k: r.content_hash for k, r in _v(3).items()}
        assert {k: v3[k] for k in PINNED_V3_PRIMARY_HASHES} == PINNED_V3_PRIMARY_HASHES
        assert {r.template_hash for r in _v(3).values()} == {PINNED_V3_TEMPLATE_HASH}

    def test_legacy_default_is_omitted_from_v1_v3_canonical_json(self):
        for r in registry.ALL_RULE_VERSIONS:
            fq = json.loads(r.canonical_json)["template"]["forecast_quality"]
            if r.version <= 3:
                assert r.template.forecast_quality.iv_premium_measure == IV_MEASURE_ATM
                assert "iv_premium_measure" not in fq and "iv_premium_measure" not in r.canonical_json
            else:
                assert fq["iv_premium_measure"] == IV_MEASURE_SHORT_STRIKES_MEAN

    def test_omission_rule(self):
        base = dict(require_calibrated=True, reject_look_ahead=True, staleness="as_of_on_decision_session",
                    range_check=True, unavailable_status="REJECTED_FORECAST_UNAVAILABLE",
                    feature_unavailable_status="REJECTED_FEATURE_UNAVAILABLE")
        legacy = build(ForecastQualityRule, base)
        explicit_atm = build(ForecastQualityRule, {**base, "iv_premium_measure": "atm"})
        short = build(ForecastQualityRule, {**base, "iv_premium_measure": "short_strikes_mean"})
        assert to_plain(legacy) == to_plain(explicit_atm) == base           # omitted at the legacy default
        assert to_plain(short) == {**base, "iv_premium_measure": "short_strikes_mean"}
        assert to_plain(legacy, include_defaults=True)["iv_premium_measure"] == "atm"   # display only
        with pytest.raises(RuleDefinitionError, match="iv_premium_measure"):
            build(ForecastQualityRule, {**base, "iv_premium_measure": "otm_wings"})


# ── 2. what version 4 changes ─────────────────────────────────────────────────

class TestOnlyTheMeasureChanges:

    def test_template_differs_from_v3_only_in_the_measure(self):
        t3, t4 = _rv("IRON_CONDOR_V1_BALANCED", 3).template, _rv("IRON_CONDOR_V1_BALANCED").template
        assert _diff(to_plain(t3), to_plain(t4)) == [MEASURE_FIELD, "template_id"]
        assert _diff(to_plain(t3, include_defaults=True), to_plain(t4, include_defaults=True)) == \
            [MEASURE_FIELD, "template_id"]
        assert (t3.template_id, t4.template_id) == ("IC_V1_T3", "IC_V1_T4")
        assert (t3.forecast_quality.iv_premium_measure, t4.forecast_quality.iv_premium_measure) == \
            ("atm", "short_strikes_mean")
        assert dataclasses.replace(t4.forecast_quality, iv_premium_measure="atm") == t3.forecast_quality
        assert t4.entry.decision_time == "15:00:00" and t4.sizing == t3.sizing and t4.comparators == t3.comparators
        assert t4.exits == t3.exits and t4.dte == t3.dte and t4.strikes == t3.strikes

    @pytest.mark.parametrize("rid", list(PINNED_V2_HASHES))
    def test_everything_but_template_assumptions_description_is_identical(self, rid):
        a, b = registry.get_rule(rid, 3), registry.get_rule(rid, 4)
        assert b.profile == a.profile and b.profile_hash == a.profile_hash       # thresholds unchanged
        assert (b.kind, b.ablation_of) == (a.kind, a.ablation_of)
        pa, pb = a.payload(), b.payload()
        assert {k for k in pa if pa[k] != pb[k]} == {"version", "template", "assumptions", "description"}
        # shared assumptions identical; A14 + A15 restated for v4, then A16
        assert pb["assumptions"][:-3] == pa["assumptions"][:-2]
        assert [x["id"] for x in pb["assumptions"][-3:]] == ["A14", "A15", "A16"]

    def test_thresholds_unchanged(self):
        assert {r.profile.name: r.profile.iv_premium_min_volpts for r in registry.primary_rules(4)} == \
            {"RELAXED": 0.0, "BALANCED": 0.5, "STRICT": 1.0}

    def test_a16_on_version_4_only(self):
        for r in registry.RULE_VERSIONS + registry.RESEARCH_VERSIONS:
            # versions 5 (A17, 2026-11-18) and 6 (A18, 2026-11-20) restate A16 (they keep the short-strike measure)
            assert ("A16" in {x.id for x in r.assumptions}) == (r.version in (4, 5, 6)), (r.rule_id, r.version)
        a16 = next(x for x in _rv("IRON_CONDOR_V1_STRICT").assumptions if x.id == "A16")
        assert a16.status == "ACCEPTED_DEFAULT"
        for s in ("2026-11-12", "go with option 1", "short_strikes_mean", "NOT tuned on any backtest",
                  "measurement correctness", "never falls back to ATM", "not_evaluated",
                  "REJECTED_FORECAST_UNAVAILABLE", "PREVIOUS session", "RV_HAR_V1", "informational"):
            assert s in a16.decision, s

    def test_primaries_and_derived_variants_exist_for_v4(self):
        assert [p.rule_id for p in registry.primary_rules(4)] == list(PRIMARY_IDS)
        assert len(registry.ablation_rules(4)) == 9 and len(registry.research_rules(4)) == 3
        for r in registry.ablation_rules(4) + registry.research_rules(4):
            assert r.template is registry.get_rule(r.ablation_of, 4).template
            assert "iv_premium" in r.profile.enabled_gates          # every variant keeps the gate on
        assert all(r.research.regime_id == "DAILY_RESEARCH_V1_1500" for r in registry.research_rules(4))

    def test_prerequisites_are_explicit(self):
        assert PREREQUISITES["iv_premium"] == ("dte",) == IV_PREMIUM_PREREQUISITES["atm"]
        assert IV_PREMIUM_PREREQUISITES["short_strikes_mean"] == ("dte", "strikes")

    def test_forecaster_config_not_switched(self):
        """The measure is hashed rule content, NOT the unhashed [forecasters.IV_PREMIUM] config."""
        cfg = registry.load_model_config()["forecasters"]["IV_PREMIUM"]
        assert cfg["primary_model"] == "RV_HAR" and "measure" not in json.dumps(cfg)


# ── 3. versions 1-3 evaluate exactly as before ───────────────────────────────

class TestV1V3EvaluationsUnchanged:

    def test_golden_v1_v3_evaluations(self):
        gold = json.loads(G.GOLDEN.read_text())
        now = G.evaluate_all()
        assert len(gold) == 540 and set(now) == set(gold)
        bad = [k for k in gold if gold[k] != now[k]]
        assert not bad, bad[:5]

    def test_v1_v3_ignore_the_short_strike_input(self):
        """Supplying the version-4 input (passing or failing) changes nothing for v1-v3."""
        for rv in G.rules():
            dts = G._decision(rv)
            for name in ("chain_selected_all_pass", "iv_premium_negative", "strikes_fail"):
                inp = G.scenarios(dts)[name]
                for extra in (_strike_input(inp.chain, dts, rv_vol=1.0), _strike_input(inp.chain, dts, rv_vol=90.0),
                              StrikeIVInput(None, unavailable_reason="x")):
                    a = G.digest(evaluate_session(rv, inp))
                    b = G.digest(evaluate_session(rv, dataclasses.replace(inp, iv_premium_short_strikes=extra)))
                    assert a == b, (rv.rule_id, rv.version, name)


# ── 4. gate behaviour on synthetic chains ─────────────────────────────────────

AUTH_OK = FR.Authorisation(True, "ok", 300, 1)


def _rv_fc(vol_pts: float):
    return SimpleNamespace(available=True, reason="ok", trained_until=dt.date(2026, 11, 5), vol_ann=vol_pts / 100.0,
                           model_ref="RV_HAR_V1@v1#test")


def _strike_input(chain, dts, rv_vol=13.0, **kw):
    rvf = GI.rv_forecast_input(dts, _rv_fc(rv_vol), AUTH_OK, horizon_desc="test horizon")
    return GI.live_strike_ivs(chain, G.EXPIRY, dts, rvf, **kw)


def _v4_inputs(scenario="chain_selected_all_pass", rv_vol=13.0, chain=None, **over):
    """A v4 decision with the ATM premium built from the SAME chain and RV
    forecast as the short-strike premium (coherent fixture)."""
    inp = G.scenarios(DTS)[scenario]
    ch = chain if chain is not None else inp.chain
    atm = GI.iv_premium_input(DTS, GI.live_atm_iv(ch, G.EXPIRY), _rv_fc(rv_vol), AUTH_OK, horizon_desc="test horizon")
    base = dict(chain=ch, iv_minus_forecast_rv_volpts=atm, iv_premium_short_strikes=_strike_input(ch, DTS, rv_vol))
    base.update(over)
    return dataclasses.replace(inp, **base)


def _metrics(res, gate="iv_premium"):
    return {m.name: m for m in res.gate(gate).metrics}


def _without_iv(chain, strike, ot):
    ec = chain.chains[G.EXPIRY]
    rows = tuple(dataclasses.replace(r, iv=None) if (r.strike == strike and r.opt_type == ot) else r for r in ec.rows)
    return dataclasses.replace(chain, chains={G.EXPIRY: dataclasses.replace(ec, rows=rows)})


class TestShortStrikeGate:

    def test_fixture_numbers(self):
        # skewed fixture: put IV 0.13 + 0.8 × moneyness, call IV 0.125 + 0.2 × moneyness
        m = _metrics(evaluate_session(_rv(), _v4_inputs()))
        assert m["short_put_iv"].value == pytest.approx(0.13 + 650 / 25_000 * 0.8)      # 24,350 PE
        assert m["short_call_iv"].value == pytest.approx(0.125 + 650 / 25_000 * 0.2)    # 25,650 CE
        mean = (m["short_put_iv"].value + m["short_call_iv"].value) / 2
        assert m["short_strikes_mean_iv"].value == pytest.approx(mean)
        assert m["forecast_rv"].value == pytest.approx(13.0)
        assert m["iv_minus_forecast_rv"].value == pytest.approx(mean * 100 - 13.0) == pytest.approx(1.05)
        atm = GI.live_atm_iv(_v4_inputs().chain, G.EXPIRY).iv
        assert m["atm_iv_minus_forecast_rv"].value == pytest.approx(atm * 100 - 13.0)
        assert m["atm_iv_minus_forecast_rv"].value < 0                                 # ATM fails RELAXED
        assert m["atm_iv_minus_forecast_rv"].passed is None and "informational" in m["atm_iv_minus_forecast_rv"].source
        assert m["iv_premium_measure"].value == "short_strikes_mean"

    @pytest.mark.parametrize("rid", PRIMARY_IDS)
    def test_skewed_wings_pass_where_atm_fails(self, rid):
        inp = _v4_inputs()
        r4 = evaluate_session(_rv(rid), inp)
        assert r4.gate("iv_premium").state == "passed", r4.gate("iv_premium").reasons
        assert r4.status == Status.APPROVED, r4.reasons()
        # the same session under version 3 (ATM measure): rejected on the IV premium
        r3 = evaluate_session(_rv(rid, 3), inp)
        assert r3.gate("iv_premium").state == "failed" and r3.status == Status.REJECTED_IV_PREMIUM

    def test_thresholds_apply_to_the_short_strike_value(self):
        # premium 1.05 - 0.6 = 0.45 vol pts: RELAXED (>= 0) passes, BALANCED (>= 0.5) and STRICT (>= 1) fail
        inp = _v4_inputs(rv_vol=13.6)
        got = {rid: evaluate_session(_rv(rid), inp).gate("iv_premium").state for rid in PRIMARY_IDS}
        assert got == {"IRON_CONDOR_V1_RELAXED": "passed", "IRON_CONDOR_V1_BALANCED": "failed",
                       "IRON_CONDOR_V1_STRICT": "failed"}
        r = evaluate_session(_rv("IRON_CONDOR_V1_STRICT"), inp)
        assert r.status == Status.REJECTED_IV_PREMIUM and r.first_failed_gate == "iv_premium"
        assert _metrics(r)["iv_minus_forecast_rv"].value == pytest.approx(0.45)

    @pytest.mark.parametrize("strike, ot", [(24_350.0, "PE"), (25_650.0, "CE")])
    def test_missing_short_leg_iv_is_unavailable_never_atm(self, strike, ot):
        ch = _without_iv(G.scenarios(DTS)["chain_selected_all_pass"].chain, strike, ot)
        r = evaluate_session(_rv(), _v4_inputs(chain=ch))
        g = r.gate("iv_premium")
        assert g.state == "unavailable" and r.status == Status.REJECTED_FORECAST_UNAVAILABLE
        assert r.first_failed_gate == "iv_premium"
        assert any("missing or invalid (no ATM fallback" in x for x in g.reasons)
        assert _metrics(r)["iv_minus_forecast_rv"].value is None          # nothing gated on
        assert _metrics(r)["atm_iv_minus_forecast_rv"].value is not None  # ATM still recorded (informational)

    @pytest.mark.parametrize("bad", [0.0, -0.1, float("nan"), float("inf"), 7.5])
    def test_invalid_short_leg_iv_is_unavailable(self, bad):
        s = _strike_input(G.scenarios(DTS)["chain_selected_all_pass"].chain, DTS)
        ivs = tuple((k, ot, bad if (k == 24_350.0 and ot == "PE") else v) for k, ot, v in s.ivs)
        r = evaluate_session(_rv(), _v4_inputs(iv_premium_short_strikes=dataclasses.replace(s, ivs=ivs)))
        assert r.gate("iv_premium").state == "unavailable" and r.status == Status.REJECTED_FORECAST_UNAVAILABLE

    def test_strikes_failed_is_not_evaluated(self):
        inp = _v4_inputs("strikes_fail")
        r4 = evaluate_session(_rv(), inp)
        assert r4.gate("strikes").state == "failed" and r4.status == Status.REJECTED_NO_VALID_STRIKES
        g = r4.gate("iv_premium")
        assert g.state == "not_evaluated" and "strikes" in g.reasons[0]
        # no gating value, but the measure and the informational ATM premium are
        # still recorded, so the decision log shows them (review finding 2)
        m = {x.name: x for x in g.metrics}
        assert set(m) == {"iv_premium_measure", "atm_iv_minus_forecast_rv"}
        assert m["iv_premium_measure"].value == "short_strikes_mean"
        assert m["atm_iv_minus_forecast_rv"].value == pytest.approx(inp.iv_minus_forecast_rv_volpts.value)
        assert m["atm_iv_minus_forecast_rv"].passed is None
        sig = R._decision_view(r4.to_record()["metrics_json"])["signals"]
        assert sig["iv_premium_volpts"]["value"] is None and sig["iv_premium_volpts"]["state"] == "not_evaluated"
        assert sig["iv_premium_atm_volpts"]["value"] == pytest.approx(inp.iv_minus_forecast_rv_volpts.value)
        assert sig["iv_premium_measure"]["value"] == "short_strikes_mean"
        # touch_probability has the same prerequisite and behaves the same way
        assert r4.gate("touch_probability").state == "not_evaluated"
        # version 3 still evaluates its ATM premium on the same session (no strikes needed)
        r3 = evaluate_session(_rv(rid="IRON_CONDOR_V1_RELAXED", v=3), inp)
        assert r3.gate("iv_premium").state in ("passed", "failed")

    def test_disabled_gate_still_records_the_informational_metrics(self):
        rv = _rv()
        prof = dataclasses.replace(rv.profile, enabled_gates=tuple(g for g in rv.profile.enabled_gates
                                                                   if g != "iv_premium"))
        # no registered v4 rule disables iv_premium today (a primary must enable
        # every gate); a test-only copy with the gate off exercises that path
        import copy
        off = copy.copy(rv)
        object.__setattr__(off, "profile", prof)
        r = evaluate_session(off, _v4_inputs())
        g = r.gate("iv_premium")
        assert g.state == "disabled"
        m = {x.name: x for x in g.metrics}
        assert m["iv_premium_measure"].value == "short_strikes_mean" and m["atm_iv_minus_forecast_rv"].value < 0
        assert "iv_minus_forecast_rv" not in m                            # nothing gated on

    def test_iv_session_wings_basis_reads_the_measured_strikes_not_the_traded_ones(self):
        # daily basis: the IVs of the IV session's own 16-delta wings.  The
        # traded shorts (24,350 PE / 25,650 CE) carry absurd IVs here: if the
        # evaluator looked them up it would gate on them.
        from backend.rules.evaluate import STRIKE_BASIS_IV_SESSION_WINGS
        s = _strike_input(G.scenarios(DTS)["chain_selected_all_pass"].chain, DTS)
        ivs = ((24_350.0, "PE", 4.0), (25_650.0, "CE", 4.0), (24_900.0, "PE", 0.150), (26_100.0, "CE", 0.130))
        wing = dataclasses.replace(s, ivs=ivs, strike_basis=STRIKE_BASIS_IV_SESSION_WINGS,
                                   measured_strikes=(("short_put", 24_900.0, "PE"), ("short_call", 26_100.0, "CE")))
        r = evaluate_session(_rv(), _v4_inputs(iv_premium_short_strikes=wing))
        m = _metrics(r)
        assert m["short_put_iv"].value == pytest.approx(0.150) and m["short_call_iv"].value == pytest.approx(0.130)
        assert "24900PE" in m["short_put_iv"].source and "traded short 24350PE" in m["short_put_iv"].source
        assert m["iv_minus_forecast_rv"].value == pytest.approx(14.0 - 13.0)
        # a role with no IV-session wing: unavailable, never the traded strike, never ATM
        part = dataclasses.replace(wing, measured_strikes=(("short_call", 26_100.0, "CE"),))
        r = evaluate_session(_rv(), _v4_inputs(iv_premium_short_strikes=part))
        assert r.gate("iv_premium").state == "unavailable" and r.status == Status.REJECTED_FORECAST_UNAVAILABLE
        assert _metrics(r)["short_put_iv"].value is None
        # an unknown basis is never silently treated as either
        bad = dataclasses.replace(s, strike_basis="whatever")
        assert evaluate_session(_rv(), _v4_inputs(iv_premium_short_strikes=bad)).gate("iv_premium").state == \
            "unavailable"

    def test_dte_failed_is_not_evaluated(self):
        r = evaluate_session(_rv(), _v4_inputs("dte_fail"))
        assert r.gate("iv_premium").state == "not_evaluated" and r.status == Status.REJECTED_DTE

    def test_input_missing_or_rv_unavailable(self):
        r = evaluate_session(_rv(), _v4_inputs(iv_premium_short_strikes=None))
        assert r.gate("iv_premium").state == "unavailable" and r.status == Status.REJECTED_FORECAST_UNAVAILABLE
        ch = G.scenarios(DTS)["chain_selected_all_pass"].chain
        un = GI.rv_forecast_input(DTS, SimpleNamespace(available=False, reason="too short", trained_until=None,
                                                       vol_ann=None, model_ref="m"), AUTH_OK, horizon_desc="h")
        r = evaluate_session(_rv(), _v4_inputs(iv_premium_short_strikes=GI.live_strike_ivs(ch, G.EXPIRY, DTS, un)))
        assert r.status == Status.REJECTED_FORECAST_UNAVAILABLE
        assert any("RV forecast" in x and "too short" in x for x in r.gate("iv_premium").reasons)
        noauth = GI.rv_forecast_input(DTS, _rv_fc(13.0), FR.Authorisation(False, "not authorised: 10 OOS", 10, None),
                                      horizon_desc="h")
        r = evaluate_session(_rv(), _v4_inputs(iv_premium_short_strikes=GI.live_strike_ivs(ch, G.EXPIRY, DTS, noauth)))
        assert r.status == Status.REJECTED_FORECAST_UNAVAILABLE
        # an RV forecast trained through the decision date is look-ahead
        la = GI.rv_forecast_input(DTS, SimpleNamespace(**{**vars(_rv_fc(13.0)), "trained_until": DTS.date()}),
                                  AUTH_OK, horizon_desc="h")
        assert la.value is None and "look-ahead" in la.unavailable_reason

    def test_look_ahead_snapshot_is_unavailable(self):
        ch = G.scenarios(DTS)["chain_selected_all_pass"].chain
        late = dataclasses.replace(ch.chains[G.EXPIRY], captured_ts_ist=DTS + dt.timedelta(seconds=120))
        s = _strike_input(dataclasses.replace(ch, chains={G.EXPIRY: late}), DTS)
        assert "look-ahead" in s.unavailable_reason
        # the evaluator re-checks the as_of itself (a builder that forgot to)
        s_ok = _strike_input(ch, DTS)
        r = evaluate_session(_rv(), _v4_inputs(iv_premium_short_strikes=dataclasses.replace(
            s_ok, as_of=DTS + dt.timedelta(seconds=61))))
        assert r.gate("iv_premium").state == "unavailable"
        assert any("look-ahead" in x for x in r.gate("iv_premium").reasons)
        r = evaluate_session(_rv(), _v4_inputs(iv_premium_short_strikes=dataclasses.replace(s_ok, as_of=None)))
        assert r.gate("iv_premium").state == "unavailable"

    def test_ivs_must_come_from_the_selection_snapshot_and_expiry(self):
        s = _strike_input(G.scenarios(DTS)["chain_selected_all_pass"].chain, DTS)
        assert s.snapshot_id == 7
        r = evaluate_session(_rv(), _v4_inputs(iv_premium_short_strikes=dataclasses.replace(s, snapshot_id=8)))
        assert r.gate("iv_premium").state == "unavailable"
        assert any("snapshot 8" in x and "snapshot 7" in x for x in r.gate("iv_premium").reasons)
        r = evaluate_session(_rv(), _v4_inputs(iv_premium_short_strikes=dataclasses.replace(
            s, expiry=dt.date(2026, 11, 24))))
        assert r.gate("iv_premium").state == "unavailable"

    def test_decision_view_shows_both_premiums(self):
        res = evaluate_session(_rv(), _v4_inputs())
        view = R._decision_view(res.to_record()["metrics_json"])
        sig = view["signals"]
        assert sig["iv_premium_volpts"]["value"] == pytest.approx(1.05) and sig["iv_premium_volpts"]["state"] == "passed"
        assert sig["iv_premium_atm_volpts"]["value"] < 0
        assert sig["iv_premium_measure"]["value"] == "short_strikes_mean"
        # a v3 row: the gating value is the ATM premium; no measure / informational metric stored
        v3 = R._decision_view(evaluate_session(_rv(v=3), _v4_inputs()).to_record()["metrics_json"])["signals"]
        assert v3["iv_premium_volpts"]["value"] == pytest.approx(sig["iv_premium_atm_volpts"]["value"])
        assert v3["iv_premium_measure"]["value"] is None and v3["iv_premium_atm_volpts"]["value"] is None

    def test_ablations_and_research_use_the_short_strike_measure(self):
        inp = _v4_inputs()
        for r in registry.ablation_rules(4):
            assert _metrics(evaluate_session(r, inp))["iv_minus_forecast_rv"].value == pytest.approx(1.05)


# ── 5. inputs: live snapshot / previous-session closes ───────────────────────

DELTA_RULE = dict(target_abs_delta=0.16, max_abs_delta_deviation=0.03)       # template IC_V1_T4 short rule


class TestInputs:

    def test_live_strike_ivs_are_the_snapshot_rows(self):
        ch = G.scenarios(DTS)["chain_selected_all_pass"].chain
        s = _strike_input(ch, DTS)
        ec = ch.chains[G.EXPIRY]
        assert s.as_of == ec.captured_ts_ist and s.snapshot_id == ec.snapshot_id and s.expiry == G.EXPIRY
        assert s.iv(24_350.0, "PE") == ec.row(24_350.0, "PE").iv and s.iv(25_650.0, "CE") == ec.row(25_650.0, "CE").iv
        assert s.rv_forecast.value == pytest.approx(13.0) and s.rv_forecast.calibrated
        assert GI.live_strike_ivs(ch, dt.date(2026, 11, 24), DTS, s.rv_forecast).unavailable_reason

    def test_daily_strike_ivs_use_the_previous_session_only(self, tmp_path):
        from backend.quant import pricing
        from backend.rules.select import BhavcopyAdapter
        from tests.test_rules_select import _bhav_day, _engine
        eng = _engine(tmp_path)
        d0, d1 = dt.date(2026, 11, 5), dt.date(2026, 11, 6)
        _bhav_day(eng, d0, list(G.LISTED), 25_000.0, sigma=0.14)
        _bhav_day(eng, d1, list(G.LISTED), 25_000.0, sigma=0.30)            # D's closes: very different vol
        bh = BhavcopyAdapter(eng)
        rvf = ForecastInput(13.0, True, DTS, model_id="m", source="s")
        s = GI.daily_strike_ivs(bh, d1, G.EXPIRY, bh.sessions(), rvf, **DELTA_RULE)
        assert s.unavailable_reason is None and dict(s.detail)["iv_session"] == "2026-11-05"
        assert s.as_of.date() == d0 and s.as_of < DTS
        ms = {role: (k, ot) for role, k, ot in s.measured_strikes}
        ec0 = bh.expiry_chain(d0, G.EXPIRY, 25_000.0)
        for role in ("short_put", "short_call"):
            row = ec0.row(*ms[role])
            assert abs(abs(row.delta) - 0.16) <= 0.03                            # D−1's own 16-delta wing
            assert s.iv(*ms[role]) == pytest.approx(0.14, abs=2e-3) == row.iv     # D−1, not D's 0.30
        assert GI.daily_strike_ivs(bh, d0, G.EXPIRY, bh.sessions(), rvf, **DELTA_RULE).unavailable_reason == \
            "no previous session in the bhavcopy"

    def test_daily_large_overnight_move_measures_the_iv_session_wings(self, tmp_path):
        """Review finding 1 (2025-04-07 pattern): after a large down move, the
        put selected on D's closes is a far-OTM, low-delta put on D−1.  The
        measure must be D−1's own 16-delta wings, not D's strikes on D−1."""
        from backend.quant.contracts import spec_for
        from backend.rules.select import BhavcopyAdapter, select_condor
        from tests.test_rules_select import _bhav_day, _engine
        eng = _engine(tmp_path)
        d0, d1 = dt.date(2026, 11, 5), dt.date(2026, 11, 6)
        _bhav_day(eng, d0, list(G.LISTED), 26_200.0, sigma=0.14, lo=22_000, hi=28_000)   # D−1: 26,200
        _bhav_day(eng, d1, list(G.LISTED), 25_000.0, sigma=0.20, lo=22_000, hi=28_000)   # D: −4.6 %
        bh = BhavcopyAdapter(eng)
        T = _rv().template
        dts = IST.localize(dt.datetime.combine(d1, dt.time(15, 0)))
        sel = select_condor(bh.load(d1, dts, template=T), dts, None, T, spec_for("NIFTY", d1))
        assert sel.selected, sel.reason
        e = sel.expiry
        ec0 = bh.expiry_chain(d0, e, 26_200.0)
        d_put = sel.legs["short_put"].strike
        stale = ec0.row(d_put, "PE")
        assert stale is None or stale.delta is None or abs(stale.delta) < 0.10    # the D-put is far OTM on D−1
        rvf = ForecastInput(13.0, True, dts, model_id="m", source="s")
        s = GI.daily_strike_ivs(bh, d1, e, bh.sessions(), rvf, **DELTA_RULE)
        assert s.unavailable_reason is None, s.unavailable_reason
        ms = {role: (k, ot) for role, k, ot in s.measured_strikes}
        assert ms["short_put"][0] != d_put
        for role in ("short_put", "short_call"):
            assert abs(abs(ec0.row(*ms[role]).delta) - 0.16) <= 0.03
        # the D-selected put is not among the measured strikes at all
        assert (d_put, "PE") not in set(ms.values())

    def test_daily_no_iv_session_wing_within_tolerance_is_unavailable(self, tmp_path):
        from backend.rules.select import BhavcopyAdapter
        from tests.test_rules_select import _bhav_day, _engine
        eng = _engine(tmp_path)
        d0, d1 = dt.date(2026, 11, 5), dt.date(2026, 11, 6)
        # D−1 strikes only near the money: no OTM row within 0.16 ± 0.03
        _bhav_day(eng, d0, list(G.LISTED), 25_000.0, sigma=0.14, lo=24_900, hi=25_100)
        _bhav_day(eng, d1, list(G.LISTED), 25_000.0, sigma=0.14)
        bh = BhavcopyAdapter(eng)
        rvf = ForecastInput(13.0, True, DTS, model_id="m", source="s")
        s = GI.daily_strike_ivs(bh, d1, G.EXPIRY, bh.sessions(), rvf, **DELTA_RULE)
        assert s.unavailable_reason and "IV session 2026-11-05" in s.unavailable_reason
        assert s.measured_strikes == ()

    def test_daily_provider_builds_it_for_v4_only(self, tmp_path):
        from backend.rules.experiment import DailyProvider
        from tests.test_s5_experiment import _bhav, _engine, BHAV_DAYS
        eng = _engine(tmp_path, "dp4.db")
        _bhav(eng)
        d = BHAV_DAYS[5]
        with sessionmaker(bind=eng)() as db:
            for v, want in ((3, False), (4, True)):
                prov = DailyProvider(eng, db, _rv(v=v).template)
                plan = next(p for p in prov.sessions(d, d) if p.session_date == d)
                prep = prov.prepare(plan)
                s = prep.base.iv_premium_short_strikes
                assert (s is not None) == want, v
                if want:
                    assert s.as_of.date() < d and dict(s.detail)["iv_session"] < d.isoformat()
                    assert s.expiry == prep.candidate.expiry
                    # D−1's own target-|delta| wings, from the template's short rule
                    ms = {role: (k, ot) for role, k, ot in s.measured_strikes}
                    assert set(ms) == {"short_put", "short_call"}, s.unavailable_reason
                    assert s.iv(*ms["short_put"]) is not None and s.iv(*ms["short_call"]) is not None

    def test_live_provider_builds_it_for_v4_only(self, tmp_path):
        from backend.rules.experiment import LiveProvider, SessionPlan
        from tests.test_s5_experiment import SIGMA, TestPaperJob, _engine
        eng = _engine(tmp_path, "lp4.db")
        day = dt.date(2026, 11, 11)
        TestPaperJob()._live_day(eng, day, at=dt.time(15, 0))
        with sessionmaker(bind=eng)() as db:
            for v, want in ((3, False), (4, True)):
                prov = LiveProvider(eng, db, _rv(v=v).template)
                prep = prov.prepare(SessionPlan(day, True, None, "test"))
                s = prep.base.iv_premium_short_strikes
                assert (s is not None) == want
                if want:
                    ec = prep.chain.chains[prep.candidate.expiry]
                    assert s.snapshot_id == ec.snapshot_id and s.as_of == ec.captured_ts_ist
                    assert s.iv(prep.candidate.legs["short_put"].strike, "PE") == pytest.approx(SIGMA)


# ── 6. paper on version 4 ─────────────────────────────────────────────────────

class TestPaperOnVersion4:
    """Version 4 ran on paper 2026-11-12..18; since 2026-11-18 the toml names
    version 5 (A17, tests/test_rules_v5.py).  These tests pin the config to
    version 4 (monkeypatched [experiment].paper_rule_version) so they keep
    checking that version 4 still runs on paper exactly as it did."""

    @pytest.fixture(autouse=True)
    def _paper_v4(self, monkeypatch):
        from tests.test_s5_experiment import set_experiment_cfg
        set_experiment_cfg(monkeypatch, paper_rule_version=4)

    def test_paper_version_and_equity(self):
        from backend.rules import paper as P
        assert P.paper_rule_version() == 4
        assert {r.version for r in P.paper_rules()} == {4} and len(P.paper_rules()) == 12
        assert P.decision_hm() == (15, 0)
        assert P.paper_equity() == (200000.0, "rules toml [experiment].starting_equity_inr")

    def test_default_experiment_rules_are_v4_and_mixing_v3_refused(self):
        from backend.rules.experiment import ExperimentError, check_single_template, default_rules, resolve_rules
        # the default is the LATEST version (5 since 2026-11-18); version 4 by name
        assert {r.version for r in default_rules()} == {max(r.version for r in registry.RULE_VERSIONS)}
        assert resolve_rules(["IRON_CONDOR_V1_RELAXED@4"])[0] == _rv(v=4)
        with pytest.raises(ExperimentError):
            check_single_template([_rv(v=3), _rv(v=4)])

    def test_paper_job_end_to_end(self, tmp_path):
        """The shipped paper job on a live fixture day: 12 version-4 evaluations
        whose iv_premium gate measured the selected short strikes' snapshot IV
        (flat SIGMA in the fixture) and recorded the ATM premium as information."""
        from backend.rules.paper import run_paper_evaluation
        from tests.test_s5_experiment import SIGMA, TestPaperJob, _engine, _q
        eng = _engine(tmp_path, "paper_v4.db")
        day = dt.date(2026, 11, 11)
        TestPaperJob()._live_day(eng, day, at=dt.time(15, 0))
        out = run_paper_evaluation(eng, now=IST.localize(dt.datetime(2026, 11, 11, 15, 2)), wait_s=0)
        assert out["rule_version"] == 4 and len(out["variants"]) == 12
        rows = _q(eng, "SELECT rule_id, version, content_hash, short_put_strike, short_call_strike, metrics_json "
                       "FROM rule_evaluation WHERE mode = 'paper'")
        assert len(rows) == 12 and {r[1] for r in rows} == {4}
        for rid, ver, h, sp, sc, mj in rows:
            assert h == registry.get_rule(rid, 4).content_hash
            g = json.loads(mj)["iv_premium"]
            assert g["state"] in ("passed", "failed", "unavailable"), g
            m = {x["name"]: x for x in g["metrics"]}
            assert m["iv_premium_measure"]["value"] == "short_strikes_mean"
            assert "atm_iv_minus_forecast_rv" in m
            if sp is not None:
                assert m["short_put_iv"]["value"] == pytest.approx(SIGMA)
                assert m["short_call_iv"]["value"] == pytest.approx(SIGMA)
                assert f"@ {sp:g}PE" in m["short_put_iv"]["source"] and f"@ {sc:g}CE" in m["short_call_iv"]["source"]
        lat = R.paper_latest(eng)
        assert lat["paper_rule_version"] == 4 and all(v["paper_active"] for v in lat["variants"])
        assert all(v["signals"]["iv_premium_measure"]["value"] == "short_strikes_mean" for v in lat["variants"])


# ── 7. registration into a DB holding versions 1-3 ────────────────────────────

class TestRegistration:

    @pytest.fixture
    def S(self, tmp_path):
        eng = create_engine(f"sqlite:///{tmp_path / 'r4.db'}")
        Base.metadata.create_all(eng, tables=list(RULE_TABLES))
        ensure_rule_triggers(eng)
        return sessionmaker(bind=eng)

    def test_v4_into_a_db_holding_v1_v3_is_additive(self, S):
        with S() as s:
            assert register_all(s, [r for r in registry.RULE_VERSIONS if r.version <= 3])["inserted"] == 36
            s.commit()
            before = {(r.rule_id, r.version): (r.content_hash, r.canonical_json, r.registered_at)
                      for r in s.query(RuleVersionRow)}
        with S() as s:
            # app startup as of version 4 (version 5's registration: tests/test_rules_v5.py)
            res = register_all(s, [r for r in registry.RULE_VERSIONS if r.version <= 4])
            s.commit()
            assert res == {"definitions": 48, "inserted": 12, "superseded_linked": 12}
            rows = {(r.rule_id, r.version): r for r in s.query(RuleVersionRow)}
            assert len(rows) == 48
            for k, (h, cj, reg) in before.items():                       # v1-v3 content untouched
                assert (rows[k].content_hash, rows[k].canonical_json, rows[k].registered_at) == (h, cj, reg)
                assert "iv_premium_measure" not in rows[k].canonical_json
            for rid in PINNED_V2_HASHES:
                assert rows[(rid, 3)].superseded_by == rows[(rid, 4)].content_hash
                assert rows[(rid, 4)].superseded_by is None
            for rid, h in PINNED_V4_PRIMARY_HASHES.items():
                cj = json.loads(rows[(rid, 4)].canonical_json)
                assert rows[(rid, 4)].content_hash == h
                assert cj["template"]["template_id"] == "IC_V1_T4"
                assert cj["template"]["forecast_quality"]["iv_premium_measure"] == "short_strikes_mean"
        with S() as s:
            assert register_all(s, [r for r in registry.RULE_VERSIONS if r.version <= 4])["inserted"] == 0
            with pytest.raises((IntegrityError, OperationalError)):
                s.execute(text("UPDATE rule_version SET canonical_json = '{}' WHERE version = 3"))

    def test_research_v4_registers_after_v1_v3(self, S):
        v4r = {r.rule_id: r.content_hash for r in registry.research_rules(4)}
        assert len(v4r) == 3
        with S() as s:
            register_all(s, [r for r in registry.RULE_VERSIONS if r.version <= 4])
            assert register_research(s, [r for r in registry.RESEARCH_VERSIONS if r.version <= 3])["inserted"] == 9
            s.commit()
        with S() as s:
            res = register_research(s, [r for r in registry.RESEARCH_VERSIONS if r.version <= 4])
            s.commit()
            assert res["inserted"] == 3 and res["superseded_linked"] == 3
            rows = {(r.rule_id, r.version): r for r in s.query(RuleVersionRow) if r.rule_id in v4r}
            for rid, h in v4r.items():
                assert rows[(rid, 3)].superseded_by == h and rows[(rid, 4)].superseded_by is None
                cj = json.loads(rows[(rid, 4)].canonical_json)
                assert cj["research"]["regime_id"] == "DAILY_RESEARCH_V1_1500"
                assert cj["template"]["forecast_quality"]["iv_premium_measure"] == "short_strikes_mean"


# ── 8. API ────────────────────────────────────────────────────────────────────

class TestAPIVersion4:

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

    def test_compare_default_is_v4_with_only_the_measure_diff(self, c):
        body = c.get("/api/rules/compare", params={"version": 4}).json()      # default: v5 since 2026-11-18
        assert body["version"] == 4 and body["previous_version"] == 3
        assert body["template_id"] == "IC_V1_T4" and body["template_hash"] == PINNED_V4_TEMPLATE_HASH
        assert body["iv_premium_measure"] == "short_strikes_mean"
        diff = {d["field"]: (d["previous"], d["this"]) for d in body["template_diff_vs_previous"]}
        assert diff == {MEASURE_FIELD: ("atm", "short_strikes_mean"), "template_id": ("IC_V1_T3", "IC_V1_T4")}
        assert c.get("/api/rules/compare", params={"version": 3}).json()["iv_premium_measure"] == "atm"

    def test_rules_list(self, c):
        lst = c.get("/api/rules").json()
        assert lst["latest_version"] == 6 and lst["paper_rule_version"] == 6     # v6 since 2026-11-20 (A18)
        assert lst["iv_premium_measure_by_version"] == {"1": "atm", "2": "atm", "3": "atm",
                                                         "4": "short_strikes_mean", "5": "short_strikes_mean",
                                                         "6": "short_strikes_mean"}
        assert {"A14", "A15", "A16"} <= {a["id"] for a in lst["assumptions"]}
        assert "A16" not in {a["id"] for a in lst["assumptions_by_version"]["3"]}
