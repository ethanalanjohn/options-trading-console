"""
tests/test_s7_integration.py — S7 wiring: forecast/registry adapters →
rules/gate_inputs.S7Inputs → experiment providers, 15-min readings on marks,
the paper mark job, the registration script, the /api/rules/models endpoint
and the Models panel.  Synthetic fixtures and temp DBs only.

Pins:
  * a DB WITHOUT a registry row matching a built model evaluates EXACTLY as
    before S7: the provider's stress / touch / EV inputs equal the legacy
    `unbuilt_forecast_input` dataclasses (same reason, model ref, source);
  * a REJECTED row → unavailable with the registry's reason, no value;
  * a CALIBRATED row → the model's value; `calibrated` only with ≥ 250 OOS
    label windows ended before the decision; prerequisites respected
    (touch after strikes, EV after net_credit / an available stress input);
  * readings: unavailable → "emergency check unavailable", never an exit;
    two consecutive calibrated readings above the thresholds → emergency;
  * registration script: copy is append-only and idempotent by config hash;
  * API / UI: statuses, criteria, frozen pre-registration hash, latest
    decision outputs; the panel formats and computes nothing.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import json
import pathlib
import re
import sqlite3
import types

import pytest
import pytz
from sqlalchemy.orm import Session, sessionmaker

from backend.forecast import registry as FR
from backend.forecast import s7_contracts as SC
from backend.rules import exits as X
from backend.rules import experiment as XP
from backend.rules import gate_inputs as GI
from backend.rules import registry
from backend.rules.evaluate import ForecastInput, evaluate_session
from backend.rules.status import Status
from tests.test_s5_experiment import FROM, TO, _bhav, _engine

IST = pytz.timezone("Asia/Kolkata")
ROOT = pathlib.Path(__file__).resolve().parents[1]
# The rule version these S7 gate tests evaluate: the S7 rule version (4).
# Version 5 (A17, 2026-11-18) has no stress / touch / EV gates (absent), so
# the latest version can no longer carry them; v1-v4 behaviour is what is tested.
from backend.forecast.s7_contracts import S7_RULE_VERSION
LATEST = S7_RULE_VERSION


def _ts(d: dt.date, h: int, m: int = 0) -> dt.datetime:
    return IST.localize(dt.datetime.combine(d, dt.time(h, m)))


def _ident_config(tag: str) -> tuple[dict, str]:
    cfg = {"model_id": tag, "prereg_sha256": SC.PREREG_SHA256, "model": {"stub": tag},
           "research_db": {"path": "/somewhere/else.db", "s7_meta": {"built_at": "x"}}}
    return cfg, FR.identity_hash_of(cfg)


def _ends(n: int, before: dt.date) -> list[str]:
    return [(before - dt.timedelta(days=n + 5 - i)).isoformat() for i in range(n)]


def _register(db, model, cfg: dict, status: str, *, n_before: int, before: dt.date, kind="probability",
              criteria=None) -> FR.ForecastModelRow:
    met = {"authorisation": {"target_end_dates": _ends(n_before, before)},
           "criteria": criteria or [{"name": "bss", "required": "> 0", "observed": -0.1, "passed": status == "CALIBRATED"}],
           "overall": {"n": n_before, "bss": 0.1}}
    row = FR.register_model(db, model_id=model.model_id, version=model.version, config_hash=SC.config_hash(cfg),
                            kind=kind, target=model.target, config=cfg, status=status, metrics=met,
                            trained_until=before)
    db.commit()
    return row


class _StressStub:
    """A built stress model that always has complete features and a fit."""

    def __init__(self, ident: str, value: float = 0.05):
        self.identity_hash, self.value = ident, value
        from backend.forecast.stress_labels import StressParams
        self.params = StressParams.from_definition(registry.primary_rules(LATEST)[0].template.stress_event)
        self.builder = self

    def build(self, data, as_of, session_date, **_):
        return SC.FeatureVector(as_of, session_date, session_date - dt.timedelta(days=1), {"f": 1.0}, {}, {})

    def fit(self, data, cut):
        return SC.Artefact("STRESS_TRANSITION_3S_V1", 1, self.identity_hash, SC.PREREG_SHA256,
                           cut - dt.timedelta(days=10), cut, 300, {"lambda": 10.0})

    def predict(self, art, feats, as_of, *, authorisation=None, registry_hash=None, decision_reading=None, **_):
        cal = bool(authorisation and authorisation.authorised)
        return SC.PointInTimeProbability("STRESS_TRANSITION_3S_V1", 1, registry_hash or art.config_hash, self.value, cal,
                                         as_of, feats.features_through, "ok" if cal else authorisation.reason,
                                         {"stub": True, "decision_reading": decision_reading})


class _TouchStub:
    def __init__(self, value: float = 0.2):
        self.value = value
        self.features = self
        self.rv = None

    def build(self, data, as_of, session_date, *, sigma_fc=None, **_):
        return SC.FeatureVector(as_of, session_date, session_date - dt.timedelta(days=1),
                                {"z_vix_vs_fc": 0.1, "z_rv5_rv22": 0.0, "sigma_fc": sigma_fc or 0.0}, {}, {})

    def predict(self, art, feats, as_of, *, spot, short_put, short_call, sigma_fc, time_exit_session=None, sessions=None,
                authorisation=None, **_):
        cal = bool(authorisation and authorisation.authorised)
        return SC.PointInTimeProbability("SHORT_STRIKE_TOUCH_V1", 1, art.config_hash, self.value, cal, as_of,
                                         feats.features_through, "ok" if cal else authorisation.reason,
                                         {"spot": spot, "sigma_fc": sigma_fc, "E": time_exit_session})


class _EVStub:
    def __init__(self, value: float = 1234.5):
        self.value = value
        self.calls = []

    def predict(self, inputs, data, *, calibrated=False, authorisation_reason=""):
        self.calls.append(inputs)
        return SC.EVResult("NET_EV_PATH_V1", 1, "stub", self.value, bool(calibrated), inputs.decision_ts,
                           inputs.session_date - dt.timedelta(days=1), "ok" if calibrated else authorisation_reason,
                           {"stub": True})


def _stub_adapters(db, template, *, stress_ident, touch_ident, ev_ident, stress_value=0.05, touch_value=0.2,
                   ev_value=1234.5):
    st = FR.StressTransitionModel(db, template=template)
    st._built = _StressStub(stress_ident, stress_value)
    tm = FR.TouchProbabilityModel(db)
    tm._built = _TouchStub(touch_value)
    tm.identity_hash = lambda data=None: touch_ident
    art = SC.Artefact("SHORT_STRIKE_TOUCH_V1", 1, touch_ident, SC.PREREG_SHA256, None, dt.date(2026, 1, 1), 300,
                      {"alpha": 0.0, "beta": 1.0, "gamma": [0.0, 0.0], "lambda": 1.0})
    tm.artefact = lambda data, cut: art
    ev = FR.ExpectedValueModel(db)
    ev._built = _EVStub(ev_value)
    ev.identity_hash = lambda data=None: ev_ident
    return st, tm, ev


def _candidate(expiry: dt.date, selected: bool = True):
    leg = lambda role, k, ot, px: types.SimpleNamespace(role=role, strike=float(k), opt_type=ot, price=px, iv=0.15,  # noqa: E731
                                                        side="sell" if role.startswith("short") else "buy")
    legs = {"short_put": leg("short_put", 24000, "PE", 60.0), "long_put": leg("long_put", 23700, "PE", 30.0),
            "short_call": leg("short_call", 26000, "CE", 55.0), "long_call": leg("long_call", 26300, "CE", 28.0)}
    return types.SimpleNamespace(selected=selected, legs=legs if selected else {}, spot=25000.0, expiry=expiry,
                                 lot_size=65, multiplier=1.0, status=None if selected else "REJECTED_NO_VALID_STRIKES")


@pytest.fixture
def daily(tmp_path):
    """The S5 daily fixture with a DailyProvider on the latest rule version."""
    eng = _engine(tmp_path, "s7i.db")
    _bhav(eng)
    FR.ensure_tables(eng)
    db = Session(eng)
    rv = registry.primary_rules(LATEST)[0]
    prov = XP.DailyProvider(eng, db, rv.template)
    plan = next(p for p in prov.sessions(FROM, TO) if p.data_present)
    yield eng, db, rv, prov, plan
    db.close()


# ── 1. no registry rows: byte-identical to the legacy inputs ───────────────────

class TestNoRegistryRowsUnchanged:

    def test_provider_inputs_equal_the_legacy_unbuilt_inputs(self, daily):
        eng, db, rv, prov, plan = daily
        prep = prov.prepare(plan)
        dts = prep.decision_ts
        legacy = {"stress_prob": GI.unbuilt_forecast_input(FR.StressTransitionModel(db, template=rv.template), dts),
                  "touch_prob": GI.unbuilt_forecast_input(FR.TouchProbabilityModel(db), dts),
                  "ev_net_inr": GI.unbuilt_forecast_input(FR.ExpectedValueModel(db), dts)}
        for k, want in legacy.items():
            got = getattr(prep.base, k)
            assert got == want, k                       # same value, calibrated, as_of, model ref, source, reason
            assert got.model_id.endswith("@v1") and "#" not in got.model_id
            assert got.source == "forecast.registry" and got.value is None and got.unavailable_reason
        st = prov.forecaster_versions()["s7_models"]
        assert set(st) == {"STRESS_TRANSITION_3S_V1", "SHORT_STRIKE_TOUCH_V1", "NET_EV_PATH_V1"}
        assert all(v["status"] == "not registered" and v["registry_id"] is None for v in st.values())

    def test_not_built_rows_and_foreign_configs_do_not_match(self, daily):
        """A NOT_BUILT template row (config {}) or a row of another config is
        not the built model: the legacy input stays."""
        eng, db, rv, prov, plan = daily
        for M in FR.UNBUILT_MODELS:
            FR.register_model(db, **M().registry_entry())
        cfg, _ = _ident_config("other")
        FR.register_model(db, model_id="STRESS_TRANSITION_3S_V1", version=1, config_hash=SC.config_hash(cfg),
                          kind="probability", target="t", config=cfg, status="CALIBRATED",
                          metrics={"authorisation": {"target_end_dates": _ends(300, plan.session_date)}})
        db.commit()
        prov2 = XP.DailyProvider(eng, db, rv.template)
        prep = prov2.prepare(plan)
        assert prep.base.stress_prob.model_id == "STRESS_TRANSITION_3S_V1@v1"
        assert "unavailable (CALIBRATED)" in prep.base.stress_prob.unavailable_reason      # legacy text, latest row's status
        assert prep.base.touch_prob.unavailable_reason.startswith("SHORT_STRIKE_TOUCH_V1 v1 unavailable (NOT_BUILT)")

    def test_golden_scenarios_use_their_own_inputs(self):
        """The v1–v4 golden fixtures are built from synthetic ForecastInputs, not
        from the registry: the pins in tests/test_rules_v4.py cover them."""
        from tests import v4_golden_scenarios as G
        gold = json.loads(G.GOLDEN.read_text())
        now = G.evaluate_all()
        assert set(now) == set(gold) and all(gold[k] == now[k] for k in gold)


# ── 2. registry rows decide availability; never a default value ───────────────

class TestRegistryDecides:

    def test_rejected_rows_make_the_gates_unavailable_with_the_registry_reason(self, daily):
        eng, db, rv, prov, plan = daily
        cfg_s, ident_s = _ident_config("s")
        cfg_t, ident_t = _ident_config("t")
        cfg_e, ident_e = _ident_config("e")
        st, tm, ev = _stub_adapters(db, rv.template, stress_ident=ident_s, touch_ident=ident_t, ev_ident=ident_e)
        crit = [{"name": "reliability_bins", "required": "≤ 0.05", "observed": 0.09, "passed": False}]
        rs = _register(db, st, cfg_s, "REJECTED", n_before=648, before=plan.session_date, criteria=crit)
        _register(db, tm, cfg_t, "REJECTED", n_before=790, before=plan.session_date)
        _register(db, ev, cfg_e, "REJECTED", n_before=532, before=plan.session_date, kind="point_forecast")
        prov.unbuilt = (st, tm, ev)
        prov.s7 = GI.S7Inputs(eng, db, rv.template, prov.unbuilt, rv=prov.s7.rv, cost_schedule=prov.sched)
        prep = prov.prepare(plan)
        for f, mid in ((prep.base.stress_prob, "STRESS_TRANSITION_3S_V1"), (prep.base.touch_prob, "SHORT_STRIKE_TOUCH_V1"),
                       (prep.base.ev_net_inr, "NET_EV_PATH_V1")):
            assert f.value is None and not f.calibrated
            assert "registry status REJECTED: not authorised" in f.unavailable_reason
            assert f.model_id.startswith(mid + "@v1#") and f.source == "forecast.registry"
        assert f"registry #{rs.id}" in prep.base.stress_prob.unavailable_reason
        assert "failed pre-registered criteria: reliability_bins" in prep.base.stress_prob.unavailable_reason
        res = evaluate_session(rv, prep.base)
        g = res.gate("stress_probability")
        assert g.state == "unavailable" and g.status_on_fail == Status.REJECTED_FORECAST_UNAVAILABLE.value
        assert "registry status REJECTED" in g.reasons[0]
        assert g.metrics[0].value is None and g.metrics[0].source.endswith(prep.base.stress_prob.model_id)
        assert st._built.value == 0.05                 # the stub would have answered; it was never asked

    def test_calibrated_row_gives_the_value_only_when_authorised(self, daily):
        eng, db, rv, prov, plan = daily
        D, dts = plan.session_date, XP._decision_ts(rv.template, plan.session_date)
        cfg_s, ident_s = _ident_config("s")
        st, tm, ev = _stub_adapters(db, rv.template, stress_ident=ident_s, touch_ident="t", ev_ident="e")
        _register(db, st, cfg_s, "CALIBRATED", n_before=10, before=D)
        s7 = GI.S7Inputs(eng, db, rv.template, (st, tm, ev), rv=prov.s7.rv)
        fi, res = s7.stress_input(D, dts, decision_reading={"spot": 1.0})
        assert fi.value is None and not fi.calibrated and "only 10 OOS forecasts" in fi.unavailable_reason
        assert res.value == 0.05 and not res.available             # computed, not authorised, never a gate value
        # ≥ 250 label windows before D (a later row of the same identity wins)
        row = _register(db, st, cfg_s, "CALIBRATED", n_before=300, before=D)
        s7 = GI.S7Inputs(eng, db, rv.template, (st, tm, ev), rv=prov.s7.rv)
        fi, res = s7.stress_input(D, dts, decision_reading={"spot": 1.0})
        assert fi == ForecastInput(0.05, True, dts, model_id=f"STRESS_TRANSITION_3S_V1@v1#{row.config_hash[:12]}",
                                   source="forecast.registry")
        assert res.detail["decision_reading"] == {"spot": 1.0}
        r = evaluate_session(rv, dataclasses.replace(prov.prepare(plan).base, stress_prob=fi))
        g = r.gate("stress_probability")
        assert g.state == "passed" and g.metrics[0].value == 0.05 and g.metrics[0].threshold == rv.profile.stress_prob_max

    def test_touch_needs_strikes_and_sigma_and_ev_needs_credit_and_stress(self, daily):
        eng, db, rv, prov, plan = daily
        D, dts = plan.session_date, XP._decision_ts(rv.template, plan.session_date)
        cfg_s, ident_s = _ident_config("s")
        cfg_t, ident_t = _ident_config("t")
        cfg_e, ident_e = _ident_config("e")
        st, tm, ev = _stub_adapters(db, rv.template, stress_ident=ident_s, touch_ident=ident_t, ev_ident=ident_e)
        for m, c, k in ((st, cfg_s, "probability"), (tm, cfg_t, "probability"), (ev, cfg_e, "point_forecast")):
            _register(db, m, c, "CALIBRATED", n_before=300, before=D, kind=k)
        s7 = GI.S7Inputs(eng, db, rv.template, (st, tm, ev), rv=prov.s7.rv, cost_schedule=prov.sched)
        expiry = D + dt.timedelta(days=12)
        sessions = [D + dt.timedelta(days=i) for i in range(0, 15) if (D + dt.timedelta(days=i)).weekday() < 5]
        rvf = ForecastInput(14.0, True, dts, model_id="RV_HAR_V1@v1#x", source="rv")
        # touch: prerequisites
        fi, _ = s7.touch_input(D, dts, _candidate(expiry, selected=False), rvf, sessions)
        assert fi.value is None and "no selected structure" in fi.unavailable_reason
        fi, _ = s7.touch_input(D, dts, _candidate(expiry), ForecastInput(None, False, dts, unavailable_reason="no RV"),
                               sessions)
        assert "σ_fc unavailable: no RV" in fi.unavailable_reason
        fi, res = s7.touch_input(D, dts, _candidate(expiry), rvf, sessions)
        assert fi.value == 0.2 and fi.calibrated and res.detail["sigma_fc"] == pytest.approx(0.14)
        assert res.detail["E"] == max(x for x in sessions if x < expiry)
        # EV: needs an AVAILABLE stress input, the touch artefact, the candidate's legs
        s_fi, s_res = s7.stress_input(D, dts)
        assert s_res.available
        fi, _ = s7.ev_input(D, dts, _candidate(expiry, selected=False), rvf, sessions, s_res, lot_size=65)
        assert "no selected structure" in fi.unavailable_reason
        fi, _ = s7.ev_input(D, dts, _candidate(expiry), rvf, sessions, SC.unavailable(SC.MODEL_STRESS, "h", "nope"),
                            lot_size=65)
        assert "stress probability unavailable: nope" in fi.unavailable_reason
        fi, _ = s7.ev_input(D, dts, _candidate(expiry), rvf, sessions, s_res, lot_size=None)
        assert "lot size unknown" in fi.unavailable_reason
        fi, res = s7.ev_input(D, dts, _candidate(expiry), rvf, sessions, s_res, lot_size=65, daily=False)
        assert fi.value == 1234.5 and fi.calibrated and fi.model_id.startswith("NET_EV_PATH_V1@v1#")
        inp = ev._built.calls[-1]
        assert inp.lot_size == 65 and inp.gross_credit_pts == pytest.approx(60 + 55 - 30 - 28)
        assert inp.touch_artefact is not None and inp.stress_prob is s_res and inp.sigma_fc == pytest.approx(0.14)
        assert inp.legs["short_put"] == {"strike": 24000.0, "opt_type": "PE", "entry_price": 60.0, "iv": 0.15}
        # daily tier: the R1 haircut on the closes (pre-registration §3.2)
        fi, _ = s7.ev_input(D, dts, _candidate(expiry), rvf, sessions, s_res, lot_size=65, daily=True)
        assert ev._built.calls[-1].legs["short_put"]["entry_price"] == pytest.approx(57.0)
        r = evaluate_session(rv, dataclasses.replace(prov.prepare(plan).base, ev_net_inr=fi))
        assert r.gate("expected_value").state == "not_evaluated"      # prerequisite net_credit failed on daily data

    def test_a_model_exception_is_an_unavailable_input_never_a_raise(self, daily):
        eng, db, rv, prov, plan = daily
        D, dts = plan.session_date, XP._decision_ts(rv.template, plan.session_date)
        cfg_s, ident_s = _ident_config("s")
        st, tm, ev = _stub_adapters(db, rv.template, stress_ident=ident_s, touch_ident="t", ev_ident="e")
        _register(db, st, cfg_s, "CALIBRATED", n_before=300, before=D)

        def boom(*a, **k):
            raise RuntimeError("series broken")
        st._built.fit = boom
        s7 = GI.S7Inputs(eng, db, rv.template, (st, tm, ev), rv=prov.s7.rv)
        fi, _ = s7.stress_input(D, dts)
        assert fi.value is None and "RuntimeError: series broken" in fi.unavailable_reason

    def test_template_with_other_a6_parameters_is_refused(self, daily):
        eng, db, rv, prov, plan = daily
        D, dts = plan.session_date, XP._decision_ts(rv.template, plan.session_date)
        cfg_s, ident_s = _ident_config("s")
        st, tm, ev = _stub_adapters(db, rv.template, stress_ident=ident_s, touch_ident="t", ev_ident="e")
        _register(db, st, cfg_s, "CALIBRATED", n_before=300, before=D)
        se = dataclasses.replace(rv.template.stress_event, vix_close_to_close_rise_frac=0.20)
        other = dataclasses.replace(rv.template, stress_event=se)
        s7 = GI.S7Inputs(eng, db, other, (st, tm, ev), rv=prov.s7.rv)
        fi, _ = s7.stress_input(D, dts)
        assert fi.value is None and "A6 parameters differ" in fi.unavailable_reason


# ── 3. 15-min readings and the emergency check ────────────────────────────────

class TestReadings:

    def _pos(self, expiry: dt.date, E: dt.date):
        return X.PositionView(50.0, 250.0, expiry, E)

    def _mark(self, t: dt.datetime, stress=None, touch=None):
        # liquidation debit 30 + 30 − 5 − 5 = 50 pts = the credit: neither stop nor target fires
        legs = {r: X.LegMark(r, bid=29.5, ask=30.0) if r in X.SHORTS else X.LegMark(r, bid=5.0, ask=5.5) for r in X.ROLES}
        return X.Mark(ts_ist=t, data_tier="TIER_B_SNAPSHOT", legs=legs, stress_prob=stress, touch_prob=touch)

    def test_no_rows_no_readings_and_rejected_rows_unavailable_readings(self, daily):
        from backend.rules.marks import attach_forecast_readings
        eng, db, rv, prov, plan = daily
        D = plan.session_date
        expiry = D + dt.timedelta(days=12)
        sessions = [D + dt.timedelta(days=i) for i in range(15) if (D + dt.timedelta(days=i)).weekday() < 5]
        legs = {"short_put": (24000.0, "PE"), "long_put": (23700.0, "PE"), "short_call": (26000.0, "CE"),
                "long_call": (26300.0, "CE")}
        t = _ts(D, 15, 15)
        m0 = self._mark(t)
        m = attach_forecast_readings(eng, m0, prov.s7, snapshot_id=None, legs=legs, expiry=expiry, sessions=sessions)
        assert m == m0                                            # legacy: no reading at all
        E = max(x for x in sessions if x < expiry)
        dec = X.decide_exit(self._pos(expiry, E), m, rv.template.exits, X.EmergencyState())
        assert not dec.emergency_available and "emergency check unavailable" in dec.notes[0]
        cfg_s, ident_s = _ident_config("s")
        st, tm, ev = _stub_adapters(db, rv.template, stress_ident=ident_s, touch_ident="t", ev_ident="e")
        _register(db, st, cfg_s, "REJECTED", n_before=648, before=D)
        s7 = GI.S7Inputs(eng, db, rv.template, (st, tm, ev), rv=prov.s7.rv)
        m = attach_forecast_readings(eng, m0, s7, snapshot_id=None, legs=legs, expiry=expiry, sessions=sessions)
        assert m.stress_prob.value is None and not m.stress_prob.calibrated and m.stress_prob.as_of == t
        assert m.stress_prob.model_id.startswith("STRESS_TRANSITION_3S_V1@v1#") and m.touch_prob is None
        dec = X.decide_exit(self._pos(expiry, E), m, rv.template.exits, X.EmergencyState())
        assert not dec.emergency_available and dec.exit_reason is None and "not calibrated" in dec.notes[0]

    def test_calibrated_readings_feed_the_emergency_rule(self, daily):
        from backend.rules.marks import attach_forecast_readings
        eng, db, rv, prov, plan = daily
        D = plan.session_date
        expiry = D + dt.timedelta(days=12)
        sessions = [D + dt.timedelta(days=i) for i in range(15) if (D + dt.timedelta(days=i)).weekday() < 5]
        legs = {"short_put": (24000.0, "PE"), "long_put": (23700.0, "PE"), "short_call": (26000.0, "CE"),
                "long_call": (26300.0, "CE")}
        cfg_s, ident_s = _ident_config("s")
        cfg_t, ident_t = _ident_config("t")
        st, tm, ev = _stub_adapters(db, rv.template, stress_ident=ident_s, touch_ident=ident_t, ev_ident="e",
                                    stress_value=0.10, touch_value=0.55)
        _register(db, st, cfg_s, "CALIBRATED", n_before=300, before=D)
        _register(db, tm, cfg_t, "CALIBRATED", n_before=300, before=D)
        rvctx = types.SimpleNamespace(forecast_input=lambda d, ts, e, ss: ForecastInput(14.0, True, ts, model_id="rv",
                                                                                         source="rv"))
        s7 = GI.S7Inputs(eng, db, rv.template, (st, tm, ev), rv=rvctx)
        # spot comes from the snapshot: without a snapshot id the touch reading is unavailable
        m = attach_forecast_readings(eng, self._mark(_ts(D, 15, 15)), s7, snapshot_id=None, legs=legs, expiry=expiry,
                                     sessions=sessions)
        assert m.stress_prob.value == 0.10 and m.stress_prob.calibrated
        assert m.touch_prob.value is None and not m.touch_prob.calibrated
        # with a spot (patched lookup) both readings are available: 0.55 ≥ 0.50 → emergency on the 2nd reading
        import backend.rules.marks as MK
        orig = MK.snapshot_spot
        MK.snapshot_spot = lambda bind, sid: 25000.0
        try:
            rule = rv.template.exits
            E = max(x for x in sessions if x < expiry)
            pos, state = self._pos(expiry, E), X.EmergencyState()
            reasons = []
            for k in range(2):
                t = _ts(D, 15, 0) + dt.timedelta(minutes=15 * (k + 1))
                m = attach_forecast_readings(eng, self._mark(t), s7, snapshot_id=1, legs=legs, expiry=expiry,
                                             sessions=sessions)
                assert m.touch_prob.value == 0.55 and m.touch_prob.calibrated and m.touch_prob.as_of == t
                dec = X.decide_exit(pos, m, rule, state)
                state = X.EmergencyState(consecutive=dec.emergency_consecutive, last_reading_ts=t)
                reasons.append(dec.exit_reason)
            assert reasons == [None, X.EXIT_EMERGENCY]
        finally:
            MK.snapshot_spot = orig

    def test_paper_mark_job_builder_never_raises(self, daily):
        from backend.rules import paper as P
        eng, db, rv, prov, plan = daily
        cache = {}
        s7 = P._s7_inputs(eng, db, rv, "NIFTY", cache)
        assert isinstance(s7, GI.S7Inputs) and P._s7_inputs(eng, db, rv, "NIFTY", cache) is s7
        broken = types.SimpleNamespace(template=rv.template, template_hash="broken", rule_id="x", version=1)
        orig = GI.S7Inputs.__init__

        def bad(self, *a, **k):
            raise RuntimeError("no engine")
        GI.S7Inputs.__init__ = bad
        try:
            assert P._s7_inputs(eng, db, broken, "NIFTY", cache) is None
        finally:
            GI.S7Inputs.__init__ = orig


# ── 4. registry helpers, toml, script ─────────────────────────────────────────

class TestRegistryHelpersAndScript:

    def test_identity_ignores_the_research_db_block(self, tmp_path):
        eng = _engine(tmp_path, "r.db")
        FR.ensure_tables(eng)
        db = Session(eng)
        cfg, ident = _ident_config("s")
        other = dict(cfg, research_db={"path": "/another/copy.db", "s7_meta": {"built_at": "later"}})
        assert FR.identity_hash_of(cfg) == FR.identity_hash_of(other) == ident
        assert SC.config_hash(cfg) != SC.config_hash(other)
        r1 = FR.register_model(db, model_id="M", version=1, config_hash=SC.config_hash(cfg), kind="probability",
                               target="t", config=cfg, status="REJECTED", metrics={})
        r2 = FR.register_model(db, model_id="M", version=1, config_hash=SC.config_hash(other), kind="probability",
                               target="t", config=other, status="CALIBRATED", metrics={})
        db.commit()
        assert FR.latest_matching(db, "M", 1, ident).id == r2.id > r1.id
        assert FR.latest_matching(db, "M", 1, "nope") is None and FR.latest_matching(None, "M", 1, ident) is None
        assert FR.latest_matching(Session(_engine(tmp_path, "empty.db")), "M", 1, ident) is None

    def test_toml_forecaster_blocks_name_the_models_and_hash_nothing(self):
        cfg = registry.load_model_config()["forecasters"]
        assert cfg["STRESS"]["model_id"] == "STRESS_TRANSITION_3S_V1" and cfg["TOUCH"]["model_id"] == "SHORT_STRIKE_TOUCH_V1"
        assert cfg["EV"]["model_id"] == "NET_EV_PATH_V1" and cfg["EV"]["requires"] == ["STRESS", "TOUCH"]
        for k in ("STRESS", "TOUCH", "EV"):
            assert cfg[k]["min_oos_obs_before_decision"] == SC.MIN_OOS_OBS
            assert cfg[k]["preregistration"] == SC.PREREG_RELPATH
        from tests.test_rules_v4 import PINNED_V4_PRIMARY_HASHES
        for rid, h in PINNED_V4_PRIMARY_HASHES.items():
            assert registry.get_rule(rid, 4).content_hash == h

    def test_copy_from_registry_is_append_only_and_idempotent(self, tmp_path):
        from backend.forecast import s7_data as SD
        from scripts.s7_register_models import copy_from_registry
        src_e, tgt_e = _engine(tmp_path, "src.db"), _engine(tmp_path, "tgt.db")
        FR.ensure_tables(src_e)
        db = Session(src_e)
        for M, kind in ((FR.StressTransitionModel, "probability"), (FR.TouchProbabilityModel, "probability"),
                        (FR.ExpectedValueModel, "point_forecast")):
            cfg, _ = _ident_config(M.model_id)
            _register(db, M(), cfg, "REJECTED", n_before=300, before=dt.date(2026, 11, 6), kind=kind)
        SD.write_cache(tmp_path / "src.db", [], SD.default_rule())
        out = []
        res = copy_from_registry(tmp_path / "tgt.db", tmp_path / "src.db", models=("stress", "touch", "ev"),
                                 dry_run=False, out=out.append)
        assert [r["registered"] for r in res["rows"]] == [True, True, True]
        with Session(tgt_e) as t:
            rows = t.query(FR.ForecastModelRow).order_by(FR.ForecastModelRow.id).all()
            assert [r.model_id for r in rows] == ["STRESS_TRANSITION_3S_V1", "SHORT_STRIKE_TOUCH_V1", "NET_EV_PATH_V1"]
            assert all(r.status == "REJECTED" and "copied by scripts/s7_register_models.py" in r.notes for r in rows)
            assert json.loads(rows[0].config_json)["prereg_sha256"] == SC.PREREG_SHA256
        res2 = copy_from_registry(tmp_path / "tgt.db", tmp_path / "src.db", models=("stress", "touch", "ev"),
                                  dry_run=False, out=out.append)
        assert all(r["registered"] is False and r["note"] == "same config_hash present" for r in res2["rows"])
        with Session(tgt_e) as t:
            assert t.query(FR.ForecastModelRow).count() == 3
        # the cache table exists on the target (additive)
        con = sqlite3.connect(tmp_path / "tgt.db")
        assert con.execute("SELECT name FROM sqlite_master WHERE name = 's7_structure_sample'").fetchone()
        con.close()
        res3 = copy_from_registry(tmp_path / "tgt.db", tmp_path / "src.db", models=("stress",), dry_run=True,
                                  out=out.append)
        assert res3["rows"][0]["registered"] is False and res3["cache"]["written"] is False


# ── 5. API and UI ─────────────────────────────────────────────────────────────

def _client(eng):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from backend.api.routes import rules as rules_routes
    from backend.db.session import get_db
    app = FastAPI()
    app.include_router(rules_routes.router, prefix="/api")
    S = sessionmaker(bind=eng)

    def _db():
        s = S()
        try:
            yield s
        finally:
            s.close()
    app.dependency_overrides[get_db] = _db
    return TestClient(app)


class TestModelsApi:

    def test_empty_db_reports_not_registered_and_the_frozen_prereg(self, tmp_path):
        eng = _engine(tmp_path, "api.db")
        body = _client(eng).get("/api/rules/models").json()
        assert [m["model_id"] for m in body["models"]] == ["STRESS_TRANSITION_3S_V1", "SHORT_STRIKE_TOUCH_V1",
                                                           "NET_EV_PATH_V1"]
        assert all(m["status"] == "not registered" and not m["registered"] for m in body["models"])
        assert "no calibrated stress-transition model (S7)" in body["models"][0]["reason"]
        assert body["preregistration"] == {"path": SC.PREREG_RELPATH, "frozen_sha256": SC.PREREG_SHA256,
                                           "on_disk_sha256": SC.PREREG_SHA256, "frozen": True}
        assert body["gates"] == {"stress_probability": "STRESS_TRANSITION_3S_V1",
                                 "touch_probability": "SHORT_STRIKE_TOUCH_V1", "expected_value": "NET_EV_PATH_V1"}
        assert body["min_oos_obs_before_decision"] == 250 and body["latest_decision"]["variants"] == []
        assert body["docs"] == "docs/S7_MODELS.md"

    def test_registered_rows_and_latest_decision_outputs(self, daily):
        eng, db, rv, prov, plan = daily
        cfg_s, ident_s = _ident_config("s")
        st, tm, ev = _stub_adapters(db, rv.template, stress_ident=ident_s, touch_ident="t", ev_ident="e")
        crit = [{"name": "bss", "required": "> 0", "observed": 0.02, "passed": True},
                {"name": "reliability_bins", "required": "≤ 0.05", "observed": 0.0906, "passed": False}]
        row = _register(db, st, cfg_s, "REJECTED", n_before=648, before=plan.session_date, criteria=crit)
        # a stored paper decision carrying the REJECTED reason on gate 11
        from backend.rules.store import record_evaluation, register_all
        register_all(db)
        prov.unbuilt = (st, tm, ev)
        prov.s7 = GI.S7Inputs(eng, db, rv.template, prov.unbuilt, rv=prov.s7.rv, cost_schedule=prov.sched)
        res = evaluate_session(rv, prov.prepare(plan).base)
        record_evaluation(db, rv, res, mode="paper", experiment_id=None)
        db.commit()
        c = _client(eng)
        orig = FR.StressTransitionModel._build
        FR.StressTransitionModel._build = lambda self: _StressStub(ident_s)
        try:
            body = c.get("/api/rules/models").json()
        finally:
            FR.StressTransitionModel._build = orig
        m = body["models"][0]
        assert m["status"] == "REJECTED" and m["registry_id"] == row.id and m["n_oos"] == 648
        assert m["failed_criteria"] == ["reliability_bins"] and m["prereg_frozen"] is True
        assert m["authorisation"]["authorised"] is False and "REJECTED" in m["authorisation"]["reason"]
        assert [c_["name"] for c_ in m["criteria"]] == ["bss", "reliability_bins"]
        ld = body["latest_decision"]
        v = next(x for x in ld["variants"] if x["rule_id"] == rv.rule_id)
        g = v["gates"]["stress_probability"]
        assert g["state"] == "unavailable" and g["value"] is None and "registry status REJECTED" in g["reason"]
        assert g["source"].endswith(f"#{row.config_hash[:12]}") and g["model_id"] == "STRESS_TRANSITION_3S_V1"
        assert v["gates"]["expected_value"]["state"] == "not_evaluated"


class TestModelsPanel:
    HTML = (ROOT / "frontend" / "index.html").read_text()
    JS = HTML[HTML.find("<script>") + len("<script>"):HTML.rfind("</script>")]

    def _fn(self, name):
        m = re.search(rf"(?:async\s+)?function\s+{re.escape(name)}\s*\(", self.JS)
        assert m, name
        nxt = re.search(r"\n(?:async\s+)?function\s+\w+\s*\(", self.JS[m.end():])
        return self.JS[m.start(): m.end() + nxt.start()] if nxt else self.JS[m.start():]

    def test_panel_markup_and_loader(self):
        page = self.HTML[self.HTML.find('<div class="page" id="page-rules">'):]
        assert 'id="tr-a-models-card"' in page and 'id="tr-a-models"' in page and 'id="tr-a-models-prereg"' in page
        for h in ("model", "gate", "status", "registry", "OOS n", "pre-registered criteria (observed)",
                  "authorised today", "latest paper decision output"):
            assert f"<th>{h}</th>" in page, h
        assert "trLoadModels()" in self._fn("loadTradingRules")
        load = self._fn("trLoadModels")
        assert "api('/api/rules/models')" in load and "Could not load /api/rules/models" in load

    def test_render_reads_api_fields_only(self):
        body = self._fn("trRenderModels")
        for f in ("m.model_id", "m.status", "m.registry_id", "m.config_hash", "m.n_oos", "m.criteria", "c.passed",
                  "c.observed", "c.required", "m.authorisation", "m.trained_until", "m.prereg_frozen",
                  "d.preregistration", "pr.frozen", "d.latest_decision", "v.gates", "g.state", "g.value", "g.reason",
                  "d.gates", "d.note"):
            assert f in body, f
        assert "no evaluation registered" in body and "not registered" in body and "no paper decision stored" in body
        assert ".reduce(" not in body and "Math." not in body
        assert "trModelStatusPill" in body and "CALIBRATED" in self._fn("trModelStatusPill")
