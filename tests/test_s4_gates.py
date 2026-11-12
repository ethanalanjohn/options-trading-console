"""
tests/test_s4_gates.py — step S4: entry gates with honest availability.

  1. RV forecasters: no look-ahead (fit window strictly < decision date), EWMA
     recursion, HAR training window, insufficient history, OOS evaluation
  2. forecast-model registry: authorisation counts only OOS targets ended
     before the decision; append-only
  3. IV-premium input: every unavailable reason, the value, the model ref on
     the evaluation metric
  4. 15-min bars / ADX: gap marking, the consecutive-complete-bars rule, no
     sample at or after the decision, evaluator status
  5. events: seed citations, coverage table, point-in-time completeness,
     withdrawals, session mapping, evaluator statuses
  6. unbuilt stress / touch / EV models and the NOFORECAST_NOADX15 ablation

Fixtures and temp DBs only.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import json
import math

import numpy as np
import pytest
import pytz
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DatabaseError, IntegrityError
from sqlalchemy.orm import sessionmaker

from backend.db.models import Base
from backend.forecast import bars as B
from backend.forecast import registry as FR
from backend.forecast import rv as RV
from backend.rules import events as EV
from backend.rules import gate_inputs as GI
from backend.rules import registry
from backend.rules.evaluate import EventWindowInput, FeatureInput, ForecastInput, evaluate_session
from backend.rules.status import Status
from backend.rules.store import register_all
from tests.test_rules_v1 import DECISION, _inputs

IST = pytz.timezone("Asia/Kolkata")
CFG = registry.load_model_config()


def _rule(rid):
    return registry.get_rule(rid, 1)


def _bars(n=400, start=dt.date(2022, 1, 3), seed=7, vol=0.01):
    rng = np.random.default_rng(seed)
    out, px, d = [], 18_000.0, start
    while len(out) < n:
        if d.weekday() < 5:
            r = rng.normal(0, vol)
            o = px * math.exp(rng.normal(0, vol / 3))
            c = px * math.exp(r)
            h, l = max(o, c) * (1 + abs(rng.normal(0, vol / 4))), min(o, c) * (1 - abs(rng.normal(0, vol / 4)))
            out.append(RV.DailyBar(d, o, h, l, c))
            px = c
        d += dt.timedelta(days=1)
    return out


def _ist(y, m, d, hh=10, mm=0, ss=0):
    return IST.localize(dt.datetime(y, m, d, hh, mm, ss))


# ── 1. RV forecasters ─────────────────────────────────────────────────────────

class TestRVForecasters:

    @pytest.mark.parametrize("kind", ["RV_EWMA", "RV_HAR"])
    def test_no_look_ahead_bars_on_or_after_decision_cannot_move_the_forecast(self, kind):
        f = RV.make_forecaster(kind, CFG["forecasters"][kind])
        bars = _bars()
        D = bars[320].date
        base = f.forecast(bars, D, 10)
        assert base.available, base.reason
        assert base.trained_until == bars[319].date and base.trained_until < D
        wild = [dataclasses.replace(b, close=b.close * (3.0 if i % 2 else 0.3), open=b.close, high=b.close * 3,
                                    low=b.close * 0.3) if b.date >= D else b for i, b in enumerate(bars)]
        assert f.forecast(wild, D, 10).vol_ann == pytest.approx(base.vol_ann, rel=0, abs=0)
        # a change to the last bar BEFORE D does move it (the cut is exactly at D)
        moved = [dataclasses.replace(b, close=b.close * 1.05) if b.date == bars[319].date else b for b in bars]
        assert f.forecast(moved, D, 10).vol_ann != base.vol_ann

    def test_har_training_targets_end_before_the_decision(self):
        f = RV.HARForecaster(CFG["forecasters"]["RV_HAR"])
        bars = _bars()
        D = bars[350].date
        for h in (1, 5, 12):
            fc = f.forecast(bars, D, h)
            assert dt.date.fromisoformat(fc.params["train_last_target_date"]) < D
            assert dt.date.fromisoformat(fc.params["train_last_target_date"]) == bars[349].date

    def test_har_rolling_window_uses_rolling_obs_rows(self):
        cfg = dict(CFG["forecasters"]["RV_HAR"], window="rolling", rolling_obs=100, min_train_obs=50)
        fc = RV.HARForecaster(cfg).forecast(_bars(), _bars()[350].date, 5)
        assert fc.available and fc.n_train == 100 and fc.fit_window.startswith("rolling (100 rows)")

    def test_ewma_matches_the_recursion(self):
        cfg = dict(CFG["forecasters"]["RV_EWMA"], lambda_=0.9, init_obs=3, min_history=5)
        bars = [RV.DailyBar(dt.date(2024, 1, 1) + dt.timedelta(days=i), None, None, None, c)
                for i, c in enumerate([100, 101, 99, 102, 100, 103, 101])]
        r2 = [math.log(b.close / a.close) ** 2 for a, b in zip(bars, bars[1:])]
        s2 = sum(r2[:3]) / 3
        for x in r2[3:]:
            s2 = 0.9 * s2 + 0.1 * x
        fc = RV.EWMAForecaster(cfg).forecast(bars, dt.date(2024, 2, 1), 10)
        assert fc.var_daily == pytest.approx(s2) and fc.vol_ann == pytest.approx(math.sqrt(252 * s2))

    def test_lambda_is_read_from_the_rules_toml_and_validated(self):
        f = RV.forecasters_from_rules_toml()["RV_EWMA"]
        assert f.lam == CFG["forecasters"]["RV_EWMA"]["lambda_"] == 0.94
        with pytest.raises(ValueError):
            RV.EWMAForecaster(dict(CFG["forecasters"]["RV_EWMA"], lambda_=1.0))

    @pytest.mark.parametrize("kind", ["RV_EWMA", "RV_HAR"])
    def test_insufficient_history_is_unavailable_with_a_reason(self, kind):
        f = RV.make_forecaster(kind, CFG["forecasters"][kind])
        bars = _bars(40)
        fc = f.forecast(bars, bars[-1].date, 10)
        assert not fc.available and "insufficient" in fc.reason and fc.vol_ann is None

    def test_model_ref_changes_with_the_config(self):
        a = RV.EWMAForecaster(CFG["forecasters"]["RV_EWMA"])
        b = RV.EWMAForecaster(dict(CFG["forecasters"]["RV_EWMA"], lambda_=0.97))
        assert a.model_id == b.model_id and a.hash != b.hash

    def test_on_rs_measure_uses_overnight_and_rogers_satchell(self):
        a, b = RV.DailyBar(dt.date(2024, 1, 1), 100, 101, 99, 100), RV.DailyBar(dt.date(2024, 1, 2), 101, 104, 100, 102)
        _, v, r2 = RV.daily_series([a, b], "on_rs")
        rs = math.log(104 / 102) * math.log(104 / 101) + math.log(100 / 102) * math.log(100 / 101)
        assert v[0] == pytest.approx(math.log(101 / 100) ** 2 + rs) and r2[0] == pytest.approx(math.log(1.02) ** 2)

    def test_oos_evaluation_reports_by_year_and_never_looks_ahead(self):
        bars = _bars(700)
        fcs = {k: RV.make_forecaster(k, CFG["forecasters"][k]) for k in ("RV_EWMA", "RV_HAR")}
        rep = RV.evaluate_oos(bars, fcs, horizon_for=lambda D: 5, horizon_label="5")
        assert set(rep["by_year"]) == {b.date.year for b in bars[1:-5]}
        assert rep["overall"]["RV_HAR"]["n"] > 0 and rep["overall"]["RV_EWMA"]["qlike"] >= 0
        r = rep["rows"][400]
        # the realised target is Σ r² over the 5 sessions starting AT D
        i = [b.date.isoformat() for b in bars].index(r["decision_date"])
        rr = [math.log(bars[j].close / bars[j - 1].close) ** 2 for j in range(i, i + 5)]
        assert r["realised_vol_ann"] == pytest.approx(math.sqrt(252 * sum(rr) / 5))
        # the row's forecast equals a fresh forecast from bars < D
        D = dt.date.fromisoformat(r["decision_date"])
        assert r["RV_HAR"] == pytest.approx(fcs["RV_HAR"].forecast(bars, D, 5).vol_ann)

    def test_qlike_is_zero_at_a_perfect_forecast(self):
        assert RV.qlike(0.04, 0.04) == 0 and RV.qlike(0.04, 0.02) > 0 and RV.qlike(0.02, 0.04) > 0


# ── 2. registry ───────────────────────────────────────────────────────────────

@pytest.fixture()
def regdb(tmp_path):
    eng = create_engine(f"sqlite:///{tmp_path / 'r.db'}")
    FR.ensure_tables(eng)
    S = sessionmaker(bind=eng)
    with S() as s:
        yield s


def _register_rv(db, ends):
    return FR.register_model(db, model_id="RV_HAR_V1", version=1, config_hash="abc", kind="point_forecast",
                             target="rv", config={}, status="OOS_EVALUATED",
                             metrics={"authorisation": {"target_end_dates": ends}})


class TestRegistry:

    def test_authorisation_counts_only_targets_ended_before_the_decision(self, regdb):
        ends = [(dt.date(2023, 1, 2) + dt.timedelta(days=i)).isoformat() for i in range(300)]
        row = _register_rv(regdb, ends)
        D = dt.date(2023, 1, 2) + dt.timedelta(days=250)
        a = FR.authorise_point_forecast(row, D, 250)
        assert a.authorised and a.n_oos_before == 250
        b = FR.authorise_point_forecast(row, D - dt.timedelta(days=1), 250)
        assert not b.authorised and b.n_oos_before == 249 and "not yet authorised" in b.reason

    def test_unregistered_or_wrong_status_is_not_authorised(self, regdb):
        assert not FR.authorise_point_forecast(None, dt.date(2025, 1, 1), 1).authorised
        row = FR.register_model(regdb, model_id="X", version=1, config_hash="h", kind="point_forecast", target="t",
                                config={}, status="REJECTED", metrics={})
        assert "REJECTED" in FR.authorise_point_forecast(row, dt.date(2025, 1, 1), 0).reason

    def test_latest_row_by_config_hash(self, regdb):
        _register_rv(regdb, [])
        r2 = _register_rv(regdb, ["2020-01-01"])
        assert FR.latest(regdb, "RV_HAR_V1", 1, "abc").id == r2.id
        assert FR.latest(regdb, "RV_HAR_V1", 1, "other") is None

    def test_registry_is_append_only(self, regdb):
        r = _register_rv(regdb, [])
        regdb.commit()
        with pytest.raises(DatabaseError, match="append-only"):
            regdb.execute(text("UPDATE forecast_model_registry SET status = 'CALIBRATED' WHERE id = :i"), {"i": r.id})
        regdb.rollback()
        with pytest.raises(DatabaseError, match="append-only"):
            regdb.execute(text("DELETE FROM forecast_model_registry"))

    def test_unbuilt_models_registry_entries_say_not_built(self, regdb):
        for M in FR.UNBUILT_MODELS:
            e = M().registry_entry()
            row = FR.register_model(regdb, **e)
            assert row.status == "NOT_BUILT" and json.loads(row.metrics_json)["reason"]
            p = M(regdb).predict()
            assert p.value is None and not p.calibrated and "NOT_BUILT" in p.reason and M.model_id in p.reason


# ── 3. IV premium ─────────────────────────────────────────────────────────────

def _rv_ok(vol=0.12, until=dt.date(2026, 11, 5)):
    return RV.RVForecast("RV_HAR_V1", 1, "f" * 64, dt.date(2026, 11, 6), 10, True, "ok", vol_ann=vol,
                         var_daily=vol * vol / 252, trained_until=until)


AUTH_OK = FR.Authorisation(True, "ok", 300, 1)
IV_DAILY = GI.IVObservation(0.135, _ist(2026, 11, 5, 15, 30), GI.IV_SOURCE_DAILY + ", session 2026-11-05", "ok")


class TestIVPremium:

    def test_value_and_model_ref(self):
        f = GI.iv_premium_input(DECISION, IV_DAILY, _rv_ok(), AUTH_OK, horizon_desc="10 sessions")
        assert f.value == pytest.approx(1.5) and f.calibrated and f.unavailable_reason is None
        assert f.model_id == "RV_HAR_V1@v1#ffffffffffff" and f.as_of == DECISION
        r = evaluate_session(_rule("IRON_CONDOR_V1_BALANCED"), _inputs(iv_minus_forecast_rv_volpts=f))
        m = r.gate("iv_premium").metrics[0]
        assert r.gate("iv_premium").state == "passed" and m.source.endswith("RV_HAR_V1@v1#ffffffffffff")

    @pytest.mark.parametrize("iv,rv,auth,why", [
        (GI.IVObservation(None, None, "x", "no OTM put IV bracketing the forward"), _rv_ok(), AUTH_OK, "ATM IV unavailable"),
        (IV_DAILY, dataclasses.replace(_rv_ok(), available=False, reason="insufficient history: 3"), AUTH_OK,
         "RV forecast unavailable: insufficient history"),
        (IV_DAILY, _rv_ok(until=dt.date(2026, 11, 6)), AUTH_OK, "look-ahead"),
        (IV_DAILY, _rv_ok(), FR.Authorisation(False, "only 12 OOS-scored forecasts …"), "only 12 OOS-scored"),
    ])
    def test_unavailable_reasons_reach_the_gate(self, iv, rv, auth, why):
        f = GI.iv_premium_input(DECISION, iv, rv, auth, horizon_desc="h")
        assert f.value is None and why in f.unavailable_reason
        r = evaluate_session(_rule("IRON_CONDOR_V1_BALANCED"), _inputs(iv_minus_forecast_rv_volpts=f))
        assert r.status == Status.REJECTED_FORECAST_UNAVAILABLE and r.first_failed_gate == "iv_premium"
        assert any(why in x for x in r.gate("iv_premium").reasons)
        assert r.gate("iv_premium").metrics[0].source.endswith(f.model_id)

    def test_live_iv_after_more_than_60s_is_look_ahead(self):
        late = GI.IVObservation(0.14, DECISION + dt.timedelta(seconds=61), GI.IV_SOURCE_LIVE + ", snapshot 9", "ok")
        assert "look-ahead" in GI.iv_premium_input(DECISION, late, _rv_ok(), AUTH_OK, horizon_desc="h").unavailable_reason
        ok = dataclasses.replace(late, as_of=DECISION + dt.timedelta(seconds=30))
        assert GI.iv_premium_input(DECISION, ok, _rv_ok(), AUTH_OK, horizon_desc="h").value == pytest.approx(2.0)

    def test_atm_iv_interpolates_between_bracketing_otm_strikes(self):
        from backend.rules.select import ChainQuote
        rows = [ChainQuote(24950.0, "PE", iv=0.14), ChainQuote(25050.0, "CE", iv=0.12),
                ChainQuote(24900.0, "PE", iv=0.15), ChainQuote(25050.0, "PE", iv=0.5)]   # ITM put ignored
        o = GI.atm_iv_from_rows(rows, 25000.0, 25000.0, as_of=None, source="t")
        assert o.iv == pytest.approx(0.13)
        far = GI.atm_iv_from_rows([ChainQuote(24000.0, "PE", iv=0.14), ChainQuote(26000.0, "CE", iv=0.12)],
                                  25000.0, 25000.0, as_of=None, source="t")
        assert far.iv is None and "not near ATM" in far.reason

    def test_holding_horizon_counts_sessions_to_the_time_exit(self):
        ss = [dt.date(2026, 11, d) for d in (6, 9, 10, 11, 12, 13, 16, 17, 18, 19, 20, 23)]
        h, desc = GI.holding_horizon_sessions(dt.date(2026, 11, 6), dt.date(2026, 11, 20), ss)
        assert h == 10 and "2026-11-19" in desc
        h2, why = GI.holding_horizon_sessions(dt.date(2026, 11, 6), dt.date(2026, 11, 20), ss[:5])
        assert h2 is None and "before expiry" in why


# ── 4. 15-min bars and ADX ────────────────────────────────────────────────────

ADX_CFG = CFG["features"]["ADX15"]
SESS = [dt.date(2026, 11, 4), dt.date(2026, 11, 5), dt.date(2026, 11, 6)]   # decision 2026-11-06 = DECISION


def _samples(days, every_min=15, offset_min=7, trend=2.0, skip=()):
    out, px = [], 25_000.0
    for d in days:
        t = _ist(d.year, d.month, d.day, 9, 15) + dt.timedelta(minutes=offset_min)
        end = _ist(d.year, d.month, d.day, 15, 30)
        while t < end:
            px += trend
            if t not in skip:
                out.append((t, px))
                out.append((t, px))            # a second expiry's snapshot at the same instant
            t += dt.timedelta(minutes=every_min)
    return out


class TestBarsADX:

    def test_bars_grid_ohlc_and_gap_marking(self):
        gap_t = _ist(2026, 11, 4, 10, 22)
        bars = B.build_bars(_samples([SESS[0]], skip={gap_t}), [SESS[0]])
        assert len(bars) == 25                                       # 09:15..15:30 in 15-min bars
        g = next(b for b in bars if b.start == _ist(2026, 11, 4, 10, 15))
        assert not g.complete and g.n_samples == 0 and g.close is None
        ok = bars[0]
        assert ok.complete and ok.n_samples == 1 and ok.close == ok.open        # duplicates de-duplicated

    def test_bars_never_use_samples_at_or_after_until(self):
        dts = _ist(2026, 11, 6, 10)
        s = _samples(SESS) + [(dts, 1.0), (dts + dt.timedelta(seconds=1), 99_999.0)]
        bars = B.build_bars(s, SESS, until=dts)
        assert bars[-1].end == dts and all(b.close not in (1.0, 99_999.0) for b in bars)

    def test_adx_available_with_enough_consecutive_complete_bars(self):
        need = B.required_bars(14, ADX_CFG["warmup_bars"])
        assert need == 43
        r = B.adx_at_decision(_samples(SESS), SESS, _ist(2026, 11, 6), ADX_CFG)
        assert r.available, r.reason
        assert 0 <= r.value <= 100 and r.value > 50                # a steady trend has a high ADX
        assert r.as_of < _ist(2026, 11, 6) and r.as_of.date() == dt.date(2026, 11, 6)

    def test_one_gap_in_the_window_makes_adx_unavailable(self):
        s = _samples(SESS, skip={_ist(2026, 11, 5, 14, 7)})
        r = B.adx_at_decision(s, SESS, _ist(2026, 11, 6), ADX_CFG)
        assert not r.available and "gap" in r.reason and r.gaps_in_window == 1
        f = GI.adx15_input(r)
        res = evaluate_session(_rule("IRON_CONDOR_V1_BALANCED"), _inputs(adx15=f))
        assert res.status == Status.REJECTED_FEATURE_UNAVAILABLE and res.first_failed_gate == "adx15"
        assert "gap" in res.gate("adx15").reasons[0] and "never substituted" in res.gate("adx15").reasons[0]

    def test_not_enough_bars(self):
        r = B.adx_at_decision(_samples(SESS[-1:]), SESS[-1:], _ist(2026, 11, 6), ADX_CFG)
        assert not r.available and "needs 43" in r.reason

    def test_available_adx_feeds_the_gate(self):
        r = B.adx_at_decision(_samples(SESS, trend=0.0), SESS, _ist(2026, 11, 6), ADX_CFG)
        assert r.available and r.value == 0.0                     # flat sampled spot: no directional movement
        res = evaluate_session(_rule("IRON_CONDOR_V1_BALANCED"), _inputs(adx15=GI.adx15_input(r)))
        assert res.gate("adx15").state == "passed"

    def test_bhavcopy_reason_is_feature_unavailable(self):
        f = FeatureInput(None, None, source="bhavcopy", unavailable_reason=GI.ADX_BHAVCOPY_REASON)
        res = evaluate_session(_rule("IRON_CONDOR_V1_BALANCED"), _inputs(adx15=f))
        assert res.status == Status.REJECTED_FEATURE_UNAVAILABLE and "bhavcopy era" in res.gate("adx15").reasons[0]


# ── 5. events ─────────────────────────────────────────────────────────────────

TAX = EV.load_taxonomy()
UTC = pytz.utc


def _doc(t, pub, a, b, i=0):
    return EV.ScheduleDoc(f"{t}_{i}", t, "https://example.org/s", pub, "test", a, b, "t")


def _cal(required=("A", "B"), docs=(), events=()):
    tax = {"version": 1, "gate": {"required_types": list(required), "session_close": "15:30:00"},
           "types": {k: {"name": k, "impact": "high"} for k in ("A", "B", "C")}}
    return EV.EventCalendar(docs, events, tax)


PUB = UTC.localize(dt.datetime(2024, 1, 1))
WEEK = [dt.date(2024, 6, d) for d in (7, 10, 11, 12, 13, 14, 17)]          # Fri..Mon sessions
D10 = _ist(2024, 6, 10)


class TestEvents:

    def test_seed_loads_and_every_row_is_cited(self):
        docs, evs = EV.load_seed()
        assert docs and evs
        assert all(d.source_url.startswith("https://") and d.published_at.tzinfo for d in docs)
        assert all(e.source_url.startswith("https://") for e in evs)
        by = {}
        for e in evs:
            by.setdefault((e.event_type, e.event_date.year), []).append(e)
        for y in range(2021, 2027):                              # 8 scheduled FOMC statements a year
            assert len(by[("US_FOMC", y)]) == 8
        assert {e.event_type for e in evs} <= set(TAX["types"])
        # D2: IN_CPI / IN_ELECTION_RESULT are now seeded from cited schedules; every such event has a known_at
        assert all(e.known_at is not None for e in evs if e.event_type in ("IN_CPI", "IN_ELECTION_RESULT"))

    def test_seed_rbi_reschedules_are_point_in_time(self):
        cal = EV.EventCalendar.from_definitions()
        old = next(e for e in cal.events if e.event_type == "RBI_MPC" and e.event_date == dt.date(2025, 8, 7))
        new = next(e for e in cal.events if e.event_type == "RBI_MPC" and e.event_date == dt.date(2025, 8, 6))
        before, after = _ist(2025, 6, 2), _ist(2025, 6, 9)
        assert old.known_by(before) and not new.known_by(before)
        assert not old.known_by(after) and new.known_by(after)
        assert "prid=60612" in new.source_url

    def test_coverage_table_states(self):
        cal = EV.EventCalendar.from_definitions()
        t = {(r["event_type"], r["year"]): r["coverage"] for r in cal.coverage_table(range(2021, 2027))}
        assert all(t[("US_FOMC", y)] == "complete" for y in range(2021, 2027))
        assert all(t[("RBI_MPC", y)] == "complete" for y in range(2021, 2027))
        assert t[("IN_CPI", 2024)] == "complete" and t[("IN_ELECTION_RESULT", 2024)] == "partial"   # D2
        # NO-EVENT-DUE documents (user decision (b), 2026-11-12): see test_d2_indian_events
        assert t[("IN_ELECTION_RESULT", 2023)] == "partial"
        assert t[("UNION_BUDGET", 2026)] == "complete" and t[("UNION_BUDGET", 2024)] == "partial"

    def test_complete_calendar_is_available_and_reports_hits(self):
        docs = [_doc("A", PUB, dt.date(2024, 1, 1), dt.date(2024, 12, 31)),
                _doc("B", PUB, dt.date(2024, 1, 1), dt.date(2024, 12, 31))]
        ev = EV.Event("A", dt.date(2024, 6, 11), None, PUB, "A_0", "https://example.org/e", "a")
        w = _cal(docs=docs, events=[ev]).window(D10, WEEK, 3)
        assert w.covered_through_offset == 3 and w.high_impact_session_offsets == (1,)
        inp = _cal(docs=docs, events=[ev]).window_input(D10, WEEK, 3)
        r1 = evaluate_session(_rule("IRON_CONDOR_V1_RELAXED"), _inputs(events=inp))        # N = 1
        assert r1.status == Status.REJECTED_EVENT_RISK and r1.gate("event_risk").state == "failed"
        r0 = evaluate_session(_rule("IRON_CONDOR_V1_RELAXED"),
                              _inputs(events=dataclasses.replace(inp, high_impact_session_offsets=(2,))))
        assert r0.gate("event_risk").state == "passed"

    def test_missing_required_type_is_incomplete(self):
        docs = [_doc("A", PUB, dt.date(2024, 1, 1), dt.date(2024, 12, 31))]
        inp = _cal(docs=docs).window_input(D10, WEEK, 3)
        assert inp.covered_through_offset == -1 and "event calendar incomplete" in inp.unavailable_reason
        assert "B uncovered 2024-06-07..2024-06-10" in inp.unavailable_reason
        r = evaluate_session(_rule("IRON_CONDOR_V1_BALANCED"), _inputs(events=inp))
        assert r.status == Status.REJECTED_EVENT_RISK and r.gate("event_risk").state == "unavailable"
        assert "event calendar incomplete" in r.gate("event_risk").reasons[0]

    def test_schedule_published_after_the_decision_does_not_count(self):
        late = UTC.localize(dt.datetime(2024, 6, 10, 5))               # 10:30 IST, after the 10:00 decision
        docs = [_doc("A", PUB, dt.date(2024, 1, 1), dt.date(2024, 12, 31)),
                _doc("B", late, dt.date(2024, 1, 1), dt.date(2024, 12, 31))]
        ev = EV.Event("B", dt.date(2024, 6, 10), None, late, "B_0", "https://example.org/e", "b")
        w = _cal(docs=docs, events=[ev]).window(D10, WEEK, 3)
        assert w.covered_through_offset == -1 and w.high_impact_session_offsets == ()
        w2 = _cal(docs=docs, events=[ev]).window(D10 + dt.timedelta(hours=1), WEEK, 3)
        assert w2.covered_through_offset == 3 and w2.high_impact_session_offsets == (0,)

    def test_partial_coverage_depends_on_the_profile_window(self):
        docs = [_doc("A", PUB, dt.date(2024, 1, 1), dt.date(2024, 12, 31)),
                _doc("B", PUB, dt.date(2024, 1, 1), dt.date(2024, 6, 11))]
        inp = _cal(docs=docs).window_input(D10, WEEK, 3)
        assert inp.covered_through_offset == 1
        assert evaluate_session(_rule("IRON_CONDOR_V1_RELAXED"), _inputs(events=inp)).gate("event_risk").state == "passed"
        bal = evaluate_session(_rule("IRON_CONDOR_V1_BALANCED"), _inputs(events=inp))       # N = 2
        assert bal.status == Status.REJECTED_EVENT_RISK and bal.gate("event_risk").state == "unavailable"

    def test_withdrawn_event_is_not_known_after_the_notice(self):
        docs = [_doc("A", PUB, dt.date(2024, 1, 1), dt.date(2024, 12, 31)),
                _doc("B", PUB, dt.date(2024, 1, 1), dt.date(2024, 12, 31))]
        ev = EV.Event("A", dt.date(2024, 6, 11), None, PUB, "A_0", "https://example.org/e", "a",
                      withdrawn_at=UTC.localize(dt.datetime(2024, 6, 10, 6)),     # 11:30 IST notice
                      withdrawn_url="https://example.org/w")
        assert _cal(docs=docs, events=[ev]).window(D10, WEEK, 3).high_impact_session_offsets == (1,)
        assert _cal(docs=docs, events=[ev]).window(_ist(2024, 6, 10, 12), WEEK, 3).high_impact_session_offsets == ()

    def test_session_mapping_us_release_hits_the_next_session(self):
        us = EV.Event("A", dt.date(2024, 6, 12), pytz.timezone("America/New_York").localize(
            dt.datetime(2024, 6, 12, 8, 30)), PUB, None, "https://example.org", "cpi")
        assert EV.event_session(us, WEEK) == dt.date(2024, 6, 13)
        weekend = EV.Event("A", dt.date(2024, 6, 15), None, PUB, None, "https://example.org", "x")
        assert EV.event_session(weekend, WEEK) == dt.date(2024, 6, 17)
        overnight = EV.Event("A", dt.date(2024, 6, 7), UTC.localize(dt.datetime(2024, 6, 7, 18)), PUB, None,
                             "https://example.org", "fomc")
        w = _cal(required=("A",), docs=[_doc("A", PUB, dt.date(2024, 1, 1), dt.date(2024, 12, 31))],
                 events=[overnight]).window(D10, WEEK, 3)
        assert w.high_impact_session_offsets == (0,)                 # overnight before the decision → offset 0

    def test_legacy_unavailable_input_still_says_unavailable(self):
        r = evaluate_session(_rule("IRON_CONDOR_V1_BALANCED"), _inputs(events=EventWindowInput(False)))
        assert r.status == Status.REJECTED_EVENT_RISK and r.gate("event_risk").reasons == ["event calendar unavailable"]

    def test_seed_tables_round_trip_and_idempotent(self, tmp_path):
        eng = create_engine(f"sqlite:///{tmp_path / 'e.db'}")
        Base.metadata.create_all(eng, tables=[EV.EventCalendarV1Row.__table__, EV.EventScheduleDocRow.__table__])
        S = sessionmaker(bind=eng)
        with S() as s:
            n = EV.seed_tables(s)
            s.commit()
            assert n["docs_inserted"] > 0 and n["events_inserted"] > 0
            assert EV.seed_tables(s) == {"docs_inserted": 0, "events_inserted": 0}
            cal = EV.calendar_from_db(s)
        ref = EV.EventCalendar.from_definitions()
        d = _ist(2024, 6, 11)
        ss = [dt.date(2024, 6, x) for x in (7, 10, 11, 12, 13, 14, 17)]
        assert cal.window(d, ss, 3) == ref.window(d, ss, 3)

    def test_strict_seed_loading_refuses_uncited_rows(self, tmp_path):
        p = tmp_path / "s.toml"
        p.write_text('[[events]]\nevent_type = "US_FOMC"\nevent_date = "2024-01-31"\nsource_url = ""\ntitle = "x"\n')
        with pytest.raises(EV.EventDefinitionError, match="source_url"):
            EV.load_seed(p)
        p.write_text('[[events]]\nevent_type = "MADE_UP"\nevent_date = "2024-01-31"\nsource_url = "https://x"\ntitle = "x"\n')
        with pytest.raises(EV.EventDefinitionError, match="unknown event_type"):
            EV.load_seed(p)


# ── 6. unbuilt forecasts and the ablation family ──────────────────────────────

def _unbuilt():
    return dict(stress_prob=GI.unbuilt_forecast_input(FR.StressTransitionModel(), DECISION),
                touch_prob=GI.unbuilt_forecast_input(FR.TouchProbabilityModel(), DECISION),
                ev_net_inr=GI.unbuilt_forecast_input(FR.ExpectedValueModel(), DECISION))


class TestUnbuiltAndAblations:

    def test_primary_rejects_with_the_specific_model_reason(self):
        r = evaluate_session(_rule("IRON_CONDOR_V1_BALANCED"), _inputs(**_unbuilt()))
        assert r.status == Status.REJECTED_FORECAST_UNAVAILABLE and r.first_failed_gate == "stress_probability"
        assert "STRESS_TRANSITION_3S_V1" in r.gate("stress_probability").reasons[0]
        assert "S7" in r.gate("touch_probability").reasons[0] and r.gate("expected_value").state == "unavailable"

    def test_noforecast_skips_them_but_still_needs_adx(self):
        r = evaluate_session(_rule("IRON_CONDOR_V1_BALANCED_NOFORECAST"),
                             _inputs(adx15=FeatureInput(None, None, unavailable_reason=GI.ADX_BHAVCOPY_REASON),
                                     **_unbuilt()))
        assert {g: r.gate(g).state for g in ("stress_probability", "touch_probability", "expected_value")} == \
            dict.fromkeys(("stress_probability", "touch_probability", "expected_value"), "disabled")
        assert r.status == Status.REJECTED_FEATURE_UNAVAILABLE

    @pytest.mark.parametrize("p", ["RELAXED", "BALANCED", "STRICT"])
    def test_noforecast_noadx15_disables_adx_and_forecasts_only(self, p):
        rv = _rule(f"IRON_CONDOR_V1_{p}_NOFORECAST_NOADX15")
        prim = _rule(f"IRON_CONDOR_V1_{p}")
        assert rv.kind == "ablation" and rv.ablation_of == prim.rule_id and rv.template_hash == prim.template_hash
        assert rv.profile.iv_premium_min_volpts == prim.profile.iv_premium_min_volpts
        assert "research ablation: intraday trend filter not testable on daily data" in rv.description
        r = evaluate_session(rv, _inputs(adx15=FeatureInput(None, None, unavailable_reason=GI.ADX_BHAVCOPY_REASON),
                                         **_unbuilt()))
        assert r.gate("adx15").state == "disabled" and r.gate("iv_premium").state == "passed"
        assert r.status == Status.APPROVED

    def test_new_rule_ids_register_via_the_store_without_touching_v1(self, tmp_path):
        from backend.rules.models import RULE_TABLES, RuleVersionRow, ensure_rule_triggers
        from tests.test_rules_v1 import PINNED_HASHES
        eng = create_engine(f"sqlite:///{tmp_path / 'r.db'}")
        Base.metadata.create_all(eng, tables=list(RULE_TABLES))
        ensure_rule_triggers(eng)
        S = sessionmaker(bind=eng)
        v1 = [r for r in registry.RULE_VERSIONS if r.version == 1]      # version 2 (2026-11-12): test_rules_v2
        old = [r for r in v1 if r.rule_id in PINNED_HASHES]
        with S() as s:
            assert register_all(s, old)["inserted"] == 9
            s.commit()
            res = register_all(s, v1)
            s.commit()
            assert res["inserted"] == 3 and res["superseded_linked"] == 0
            rows = {r.rule_id: r for r in s.query(RuleVersionRow)}
            assert {k: rows[k].content_hash for k in PINNED_HASHES} == PINNED_HASHES
            assert rows["IRON_CONDOR_V1_STRICT_NOFORECAST_NOADX15"].kind == "ablation"
