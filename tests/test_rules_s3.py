"""
tests/test_rules_s3.py — step S3: dated costs, exits, shadow ledgers.

  1. cost schedule: values by date, refusal for uncited dates (never back-filled),
     strict loading, per-side components, closing reverses sides
  2. exits: precedence, adverse first on an unresolved bar, incomplete marks,
     time exit with holidays, emergency availability / consecutive readings
  3. ledgers: independence across variants and experiments, one open position,
     approval / risk / cost refusals, net = gross − opening − closing costs

Fixtures and temp DBs only.
"""
from __future__ import annotations

import copy
import datetime as dt
import json
import tomllib

import pytest
import pytz
from sqlalchemy import create_engine, event
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from backend.db.models import Base
from backend.rules import costs_dated as C
from backend.rules import registry
from backend.rules.exits import (EmergencyState, ForecastReading, LegMark, Mark, PositionView, decide_exit,
                                 last_session_before_expiry, liquidation_debit)
from backend.rules.ledger import AGGREGATE_SCOPE, Ledger, LedgerError, LedgerRefusal
from backend.rules.models import RuleEvaluationRow, ShadowMarkRow, ShadowPositionRow
from backend.rules.select import CondorCandidate, SelectedLeg
from backend.rules.status import Status
from backend.rules.store import register_all

IST = pytz.timezone("Asia/Kolkata")
SCHED = C.load_schedule()
RULES = registry.get_rule("IRON_CONDOR_V1_BALANCED", 1).template.exits


def ist(y, m, d, hh=10, mm=0, ss=0):
    return IST.localize(dt.datetime(y, m, d, hh, mm, ss))


# ── 1. dated cost schedule ─────────────────────────────────────────────────────

class TestCostSchedule:

    @pytest.mark.parametrize("date,stt", [
        (dt.date(2024, 10, 12), 0.001), (dt.date(2026, 3, 31), 0.001), (dt.date(2026, 4, 1), 0.0015),
    ])
    def test_stt_sell_by_date(self, date, stt):
        assert SCHED.rates_on(date).value("stt_sell_premium") == stt

    def test_stt_history_records_are_dated(self):
        r = SCHED.records("stt_sell_premium")
        assert [(x.effective_from.isoformat(), x.value) for x in r] == [
            ("2016-06-01", 0.0005), ("2023-04-01", 0.000625), ("2024-10-01", 0.001), ("2026-04-01", 0.0015)]
        assert SCHED.record_on("stt_sell_premium", dt.date(2024, 9, 30)).value == 0.000625

    def test_nse_txn_and_ipft_by_date(self):
        a, b = SCHED.rates_on(dt.date(2026, 2, 27)), SCHED.rates_on(dt.date(2026, 3, 1))
        assert a.value("nse_txn") == 0.0003503 and a.value("nse_ipft") == 0.000005
        assert b.value("nse_txn") == 0.000355299 and b.value("nse_ipft") == 0.000000001
        # total outflow unchanged at Rs 3,553 per crore (NSE/FA/73061)
        assert a.value("nse_txn") + a.value("nse_ipft") == pytest.approx(b.value("nse_txn") + b.value("nse_ipft"))

    def test_sebi_fee_half_rate_window(self):
        assert SCHED.record_on("sebi_fee", dt.date(2021, 3, 31)).value == 0.0000005
        assert SCHED.record_on("sebi_fee", dt.date(2021, 4, 1)).value == 0.000001

    @pytest.mark.parametrize("date,missing", [
        # D1 extended brokerage to 2020-12-02 and nse_txn to 2021-01-01 (cited);
        # nse_ipft has no cited value before 2023-04-01
        (dt.date(2023, 3, 31), {"nse_ipft"}),
        (dt.date(2022, 1, 3), {"nse_ipft"}),
        (dt.date(2020, 12, 31), {"nse_txn", "nse_ipft"}),
        (dt.date(2020, 12, 1), {"brokerage", "nse_txn", "nse_ipft"}),
    ])
    def test_refuses_uncited_dates(self, date, missing):
        with pytest.raises(C.CostsUnavailable, match=f"costs unavailable for {date.isoformat()}") as ei:
            SCHED.rates_on(date)
        assert set(ei.value.missing) == missing

    def test_today_rates_never_back_filled(self):
        """A component with a first record on 2023-04-01 (nse_ipft) has no value on
        2023-03-31, although later records exist."""
        assert SCHED.record_on("nse_ipft", dt.date(2023, 3, 31)) is None
        with pytest.raises(C.CostsUnavailable):
            C.order_costs(SCHED, dt.date(2023, 3, 31), [C.Fill("short_put", "sell", 10.0, 65.0)])

    def test_coverage_split(self):
        ok, bad = SCHED.coverage([dt.date(2023, 3, 31), dt.date(2023, 4, 1)])
        assert ok == [dt.date(2023, 4, 1)] and list(bad) == [dt.date(2023, 3, 31)]
        assert SCHED.first_covered_date() == dt.date(2023, 4, 1)

    def test_d1_nse_txn_slab_history(self):
        """D1: the pre-true-to-label first-slab rates, each from its NSE/FA circular."""
        got = [(x.effective_from.isoformat(), x.value) for x in SCHED.records("nse_txn")]
        assert got[:4] == [("2021-01-01", 0.00053), ("2023-04-01", 0.0005), ("2024-04-01", 0.000495),
                           ("2024-10-01", 0.0003503)]
        assert SCHED.record_on("nse_txn", dt.date(2023, 3, 31)).value == 0.00053
        assert SCHED.record_on("brokerage", dt.date(2021, 1, 1)).value == 20.0
        for r in SCHED.records("nse_txn")[:3]:
            assert r.source_quality == "primary"
            assert any("nsearchives.nseindia.com/content/circulars/FA" in u for _, u in r.sources)

    def test_every_record_is_cited(self):
        for comp in SCHED.components:
            for r in SCHED.records(comp):
                assert r.sources and all(u.startswith("http") for _, u in r.sources)
                assert r.source_quality in ("primary", "secondary")

    def test_per_side_components(self):
        d = dt.date(2025, 1, 1)
        sell = C.order_costs(SCHED, d, [C.Fill("short_put", "sell", 100.0, 75.0)])
        buy = C.order_costs(SCHED, d, [C.Fill("long_put", "buy", 100.0, 75.0)])
        prem = 7500.0
        assert sell.stt == pytest.approx(0.001 * prem) and sell.stamp_duty == 0
        assert buy.stt == 0 and buy.stamp_duty == pytest.approx(0.00003 * prem)
        for cb in (sell, buy):
            assert cb.brokerage == 20.0
            assert cb.nse_txn == pytest.approx(0.0003503 * prem)
            assert cb.nse_ipft == pytest.approx(0.000005 * prem)
            assert cb.sebi_fee == pytest.approx(0.000001 * prem)
            assert cb.gst == pytest.approx(0.18 * (20.0 + cb.nse_txn + cb.nse_ipft + cb.sebi_fee))
            assert cb.total == pytest.approx(cb.brokerage + cb.stt + cb.nse_txn + cb.nse_ipft + cb.sebi_fee
                                             + cb.stamp_duty + cb.gst)

    def test_closing_reverses_sides(self):
        px = {"short_put": 50.0, "long_put": 20.0, "short_call": 45.0, "long_call": 15.0}
        o = C.order_costs(SCHED, dt.date(2025, 1, 1), C.opening_fills(px, lot_size=75, lots=2))
        c = C.order_costs(SCHED, dt.date(2025, 1, 1), C.closing_fills(px, lot_size=75, lots=2))
        assert o.sell_premium_inr == pytest.approx(95.0 * 150) and o.buy_premium_inr == pytest.approx(35.0 * 150)
        assert c.sell_premium_inr == pytest.approx(35.0 * 150) and c.buy_premium_inr == pytest.approx(95.0 * 150)
        assert o.n_orders == c.n_orders == 4 and o.brokerage == c.brokerage == 80.0   # per order, not per lot

    def test_exercise_stt_dated(self):
        v, r = C.exercise_stt(SCHED, dt.date(2026, 3, 31), 1000.0)
        assert v == pytest.approx(1.25) and r.value == 0.00125
        v, r = C.exercise_stt(SCHED, dt.date(2026, 4, 7), 1000.0)
        assert v == pytest.approx(1.5)

    def test_estimate_unavailable_before_coverage(self):
        # D1: costs are cited from 2023-04-01 (nse_ipft is the last missing component before it)
        cand = _candidate(session=dt.date(2023, 3, 1), expiry=dt.date(2023, 3, 16))
        est, why = C.est_round_trip_costs_inr_per_lot(SCHED, cand, dt.date(2023, 3, 1))
        assert est is None and "costs unavailable for 2023-03-01" in why
        est, why = C.est_round_trip_costs_inr_per_lot(SCHED, _candidate(), dt.date(2026, 11, 2))
        assert est > 0

    def _raw(self):
        with open(C.COSTS_FILE, "rb") as fh:
            return tomllib.load(fh)

    @pytest.mark.parametrize("mutate,match", [
        (lambda d: d["records"][0].pop("sources"), "missing 'sources'"),
        (lambda d: d["records"][0].__setitem__("sources", [{"title": "x", "url": "not a url"}]), "source"),
        (lambda d: d["records"][1].__setitem__("value", 1.5), "fraction"),
        (lambda d: d["records"][1].__setitem__("value", -0.1), ">= 0"),
        (lambda d: d["records"][0].__setitem__("bogus", 1), "unknown key"),
        (lambda d: d.__setitem__("extra", 1), "unknown top-level"),
        (lambda d: d["records"].append(copy.deepcopy(d["records"][1])), "share an effective_from"),
        (lambda d: d["records"][0].__setitem__("component", "nope"), "unknown component"),
        (lambda d: d["records"][0].__setitem__("effective_from", "2024-10-12"), "TOML date"),
    ])
    def test_strict_loading(self, mutate, match):
        d = self._raw()
        mutate(d)
        with pytest.raises(C.CostScheduleError, match=match):
            C.build_schedule(d)


# ── 2. exits ───────────────────────────────────────────────────────────────────

EXPIRY = dt.date(2026, 11, 17)          # Tuesday
LAST = dt.date(2026, 11, 16)
CREDIT, MAXLOSS = 40.0, 160.0           # wings 200, credit 40


def pv(credit=CREDIT, max_loss=MAXLOSS, expiry=EXPIRY, last=LAST):
    return PositionView(entry_credit_pts=credit, max_loss_pts=max_loss, expiry=expiry,
                        last_session_before_expiry=last)


def live_mark(ts, debit=None, *, sp=None, sc=None, lp=5.0, lc=5.0, worst=None, best=None, missing=(),
              stress=None, touch=None):
    """Shorts quoted so that the liquidation debit equals `debit` (split evenly)."""
    if debit is not None:
        sp = sc = (debit + lp + lc) / 2.0
    legs = {"short_put": LegMark("short_put", bid=sp - 1 if sp else None, ask=sp),
            "short_call": LegMark("short_call", bid=sc - 1 if sc else None, ask=sc),
            "long_put": LegMark("long_put", bid=lp, ask=lp + 1),
            "long_call": LegMark("long_call", bid=lc, ask=lc + 1)}
    for r in missing:
        legs.pop(r)
    return Mark(ts_ist=ts, data_tier="TIER_B_SNAPSHOT", legs=legs, debit_worst=worst, debit_best=best,
                stress_prob=stress, touch_prob=touch)


def reading(v, ts, calibrated=True):
    return ForecastReading(value=v, calibrated=calibrated, as_of=ts, model_id="test")


class TestExits:

    def test_liquidation_buys_shorts_at_ask_sells_longs_at_bid(self):
        m = live_mark(ist(2026, 11, 5, 11), sp=30.0, sc=25.0, lp=6.0, lc=4.0)
        d, prices, missing = liquidation_debit(m)
        assert d == pytest.approx(30 + 25 - 6 - 4) and not missing
        assert prices["short_put"]["side"] == "ask" and prices["long_call"]["side"] == "bid"

    def test_no_trigger_stays_open(self):
        dec = decide_exit(pv(), live_mark(ist(2026, 11, 5, 11), 40.0), RULES)
        assert dec.complete and dec.exit_reason is None
        assert dec.triggers == {"emergency": None, "stop_a": False, "stop_b": False, "time": False,
                                "profit_target": False}

    def test_stop_a_at_exactly_two_times_credit(self):
        assert decide_exit(pv(), live_mark(ist(2026, 11, 5, 11), 79.99), RULES).exit_reason is None
        dec = decide_exit(pv(), live_mark(ist(2026, 11, 5, 11), 80.0), RULES)
        assert dec.exit_reason == "stop_a" and dec.exit_debit_pts == pytest.approx(80.0)

    def test_stop_b_fires_before_stop_a_on_wide_wings(self):
        # credit 40, max loss 60: stop_b at debit >= 40 + 30 = 70, below stop_a at 80
        dec = decide_exit(pv(credit=40.0, max_loss=60.0), live_mark(ist(2026, 11, 5, 11), 70.0), RULES)
        assert dec.exit_reason == "stop_b" and dec.triggers["stop_a"] is False

    def test_profit_target_at_half_credit(self):
        assert decide_exit(pv(), live_mark(ist(2026, 11, 5, 11), 20.01), RULES).exit_reason is None
        assert decide_exit(pv(), live_mark(ist(2026, 11, 5, 11), 20.0), RULES).exit_reason == "profit_target"

    def test_unresolved_bar_adverse_first(self):
        """Within one bar the debit range touches both the target and the stop:
        stop first, filled at the bar's worst debit."""
        m = live_mark(ist(2026, 11, 5, 11, 15), 30.0, worst=85.0, best=15.0)
        dec = decide_exit(pv(), m, RULES)
        assert dec.unresolved_bar and dec.exit_reason == "stop_a"
        assert dec.triggers["profit_target"] is True
        assert dec.exit_debit_pts == pytest.approx(85.0)

    def test_priority_stop_over_time(self):
        dec = decide_exit(pv(), live_mark(ist(2026, 11, 16, 15, 0), 90.0), RULES)
        assert dec.triggers["time"] and dec.exit_reason == "stop_a"

    def test_priority_time_over_profit_target(self):
        """Template v1 simultaneous_priority: emergency > stop > time > profit_target."""
        dec = decide_exit(pv(), live_mark(ist(2026, 11, 16, 15, 5), 10.0), RULES)
        assert dec.triggers["profit_target"] and dec.exit_reason == "time"
        assert list(RULES.simultaneous_priority) == ["emergency", "stop", "time", "profit_target"]

    def test_priority_emergency_first_when_available(self):
        st = EmergencyState(consecutive=1, last_reading_ts=ist(2026, 11, 5, 10, 45))
        t = ist(2026, 11, 5, 11, 0)
        dec = decide_exit(pv(), live_mark(t, 90.0, stress=reading(0.40, t), touch=reading(0.1, t)), RULES, st)
        assert dec.emergency_consecutive == 2 and dec.exit_reason == "emergency"
        assert dec.triggers["stop_a"] is True

    def test_time_exit_at_1500_last_session(self):
        assert decide_exit(pv(), live_mark(ist(2026, 11, 16, 14, 59, 59), 40.0), RULES).exit_reason is None
        assert decide_exit(pv(), live_mark(ist(2026, 11, 16, 15, 0, 0), 40.0), RULES).exit_reason == "time"
        assert decide_exit(pv(), live_mark(ist(2026, 11, 13, 15, 10), 40.0), RULES).exit_reason is None

    def test_time_exit_session_skips_holidays(self):
        # 2025-04-14 (Mon) is an NSE holiday: the last session before Tue 2025-04-15 is Fri 2025-04-11
        d, src = last_session_before_expiry(dt.date(2025, 4, 15))
        assert d == dt.date(2025, 4, 11) and "holiday" in src
        # 2026-11-10 (Tue) holiday: expiry moved to Mon 2026-11-09 → last session Fri 2026-11-06
        assert last_session_before_expiry(dt.date(2026, 11, 9))[0] == dt.date(2026, 11, 6)
        # an exchange session list wins over the calendar
        sess = [dt.date(2025, 4, 9), dt.date(2025, 4, 11)]
        assert last_session_before_expiry(dt.date(2025, 4, 15), sess) == (dt.date(2025, 4, 11),
                                                                        "exchange session list (bhavcopy trade dates)")
        _, src = last_session_before_expiry(dt.date(2021, 1, 7))
        assert "WARNING" in src

    def test_time_exit_with_holiday_position(self):
        p = pv(expiry=dt.date(2025, 4, 15), last=dt.date(2025, 4, 11))
        assert decide_exit(p, live_mark(ist(2025, 4, 11, 15, 0), 40.0), RULES).exit_reason == "time"
        # a later mark (the time exit was missed) still exits, flagged overdue
        dec = decide_exit(p, live_mark(ist(2025, 4, 15, 9, 30), 40.0), RULES)
        assert dec.exit_reason == "time" and any("expiry" in n for n in dec.notes)

    def test_incomplete_mark_missing_quote(self):
        m = live_mark(ist(2026, 11, 5, 11), 90.0)
        legs = dict(m.legs)
        legs["short_call"] = LegMark("short_call", bid=10.0, ask=None)
        m = Mark(ts_ist=m.ts_ist, data_tier=m.data_tier, legs=legs)
        dec = decide_exit(pv(), m, RULES)
        assert not dec.complete and dec.exit_reason is None and dec.liquidation_debit_pts is None
        assert any("short_call" in x and "ask" in x for x in dec.missing_legs)
        assert dec.triggers["stop_a"] is None

    def test_incomplete_mark_leg_absent(self):
        dec = decide_exit(pv(), live_mark(ist(2026, 11, 5, 11), 90.0, missing=("long_put",)), RULES)
        assert not dec.complete and dec.exit_reason is None

    def test_incomplete_mark_at_time_exit_stays_open(self):
        dec = decide_exit(pv(), live_mark(ist(2026, 11, 16, 15, 0), 40.0, missing=("long_call",)), RULES)
        assert dec.time_exit_due and dec.exit_reason is None
        assert any("cannot be priced" in n for n in dec.notes)

    def _daily(self, ts, closes, vols=None, traded=None):
        vols = vols or {}
        traded = traded or {}
        legs = {r: LegMark(r, close=c, volume=vols.get(r, 100), traded=traded.get(r, True))
                for r, c in closes.items()}
        return Mark(ts_ist=ts, data_tier="TIER_B_DAILY", legs=legs, daily=True)

    def test_daily_mark_zero_volume_is_not_a_price(self):
        closes = {"short_put": 30.0, "short_call": 30.0, "long_put": 5.0, "long_call": 5.0}
        dec = decide_exit(pv(), self._daily(ist(2026, 11, 5, 15, 30), closes, vols={"long_put": 0}), RULES)
        assert not dec.complete and dec.result_label == "DERIVED-EOD"
        dec = decide_exit(pv(), self._daily(ist(2026, 11, 5, 15, 30), closes, traded={"short_put": False}), RULES)
        assert not dec.complete

    def test_daily_time_exit_at_close_labelled(self):
        closes = {"short_put": 30.0, "short_call": 30.0, "long_put": 5.0, "long_call": 5.0}
        dec = decide_exit(pv(), self._daily(ist(2026, 11, 16, 15, 30), closes), RULES)
        assert dec.exit_reason == "time" and dec.result_label == "DERIVED-EOD"
        assert any("cannot be observed in daily data" in n for n in dec.notes)

    def test_daily_mark_refuses_a_debit_range(self):
        closes = {"short_put": 30.0, "short_call": 30.0, "long_put": 5.0, "long_call": 5.0}
        m = self._daily(ist(2026, 11, 5, 15, 30), closes)
        m = Mark(ts_ist=m.ts_ist, data_tier=m.data_tier, legs=m.legs, daily=True, debit_worst=90.0)
        with pytest.raises(ValueError, match="not simultaneous"):
            decide_exit(pv(), m, RULES)

    def test_emergency_unavailable_never_exits(self):
        t = ist(2026, 11, 5, 11)
        for stress, touch in [(None, None), (reading(0.9, t, calibrated=False), reading(0.9, t)),
                              (reading(0.9, t - dt.timedelta(hours=2)), reading(0.9, t)),
                              (reading(0.9, t + dt.timedelta(minutes=1)), reading(0.9, t))]:
            dec = decide_exit(pv(), live_mark(t, 40.0, stress=stress, touch=touch), RULES,
                              EmergencyState(consecutive=5, last_reading_ts=t - dt.timedelta(minutes=15)))
            assert dec.exit_reason is None and not dec.emergency_available
            assert dec.emergency_consecutive == 0
            assert any(n.startswith("emergency check unavailable") for n in dec.notes)

    def test_emergency_needs_two_consecutive_readings(self):
        t1, t2, t3 = ist(2026, 11, 5, 11, 0), ist(2026, 11, 5, 11, 15), ist(2026, 11, 5, 12, 0)
        d1 = decide_exit(pv(), live_mark(t1, 40.0, stress=reading(0.1, t1), touch=reading(0.55, t1)), RULES)
        assert d1.emergency_consecutive == 1 and d1.exit_reason is None
        st = EmergencyState(d1.emergency_consecutive, t1)
        d2 = decide_exit(pv(), live_mark(t2, 40.0, stress=reading(0.35, t2), touch=reading(0.1, t2)), RULES, st)
        assert d2.emergency_consecutive == 2 and d2.exit_reason == "emergency"
        # a gap of 60 min is not consecutive: the count restarts
        d3 = decide_exit(pv(), live_mark(t3, 40.0, stress=reading(0.5, t3), touch=reading(0.1, t3)), RULES, st)
        assert d3.emergency_consecutive == 1 and d3.exit_reason is None
        # a reading below both thresholds resets
        d4 = decide_exit(pv(), live_mark(t2, 40.0, stress=reading(0.34, t2), touch=reading(0.49, t2)), RULES, st)
        assert d4.emergency_consecutive == 0

    def test_naive_mark_refused(self):
        m = live_mark(dt.datetime(2026, 11, 5, 11), 40.0)
        with pytest.raises(ValueError, match="timezone-aware"):
            decide_exit(pv(), m, RULES)


# ── 3. ledgers ─────────────────────────────────────────────────────────────────

def _candidate(session=dt.date(2026, 11, 2), expiry=dt.date(2026, 11, 17), *, sp=60.0, sc=55.0, lp=20.0, lc=18.0,
               wing=200.0, lot=65):
    K_sp, K_sc = 25000.0, 26500.0
    def leg(role, side, ot, k, px, pside):
        return SelectedLeg(role=role, side=side, opt_type=ot, strike=k, delta=None, delta_source="", price=px,
                           price_side=pside, price_label=pside, source="live_snapshot", data_tier="TIER_B_SNAPSHOT",
                           bid=px if pside == "bid" else px - 1, ask=px if pside == "ask" else px + 1)
    legs = {"short_put": leg("short_put", "sell", "PE", K_sp, sp, "bid"),
            "long_put": leg("long_put", "buy", "PE", K_sp - wing, lp, "ask"),
            "short_call": leg("short_call", "sell", "CE", K_sc, sc, "bid"),
            "long_call": leg("long_call", "buy", "CE", K_sc + wing, lc, "ask")}
    credit = sp + sc - lp - lc
    return CondorCandidate(source="live_snapshot", data_tier="TIER_B_SNAPSHOT", result_label=None,
                           session_date=session, decision_ts_ist=IST.localize(dt.datetime.combine(session, dt.time(10))),
                           status=None, reason="fixture", expiry=expiry, actual_dte=(expiry - session).days,
                           spot=25750.0, wing_target_pts=wing, wing_actual_pts={"put": wing, "call": wing},
                           legs=legs, net_credit_pts=credit, contractual_max_loss_pts=wing - credit,
                           lot_size=lot, multiplier=1.0)


@pytest.fixture
def db(tmp_path):
    eng = create_engine(f"sqlite:///{tmp_path / 's3.db'}")

    @event.listens_for(eng, "connect")
    def _fk(dbapi_conn, _):
        dbapi_conn.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(eng)
    s = sessionmaker(bind=eng)()
    register_all(s)
    s.commit()
    try:
        yield s
    finally:
        s.close()


def _eval(db, rv, session, *, mode="backtest", exp="E1", status="APPROVED", lots=None):
    row = RuleEvaluationRow(rule_id=rv.rule_id, version=rv.version, content_hash=rv.content_hash, mode=mode,
                            experiment_id=exp, session_date=session.isoformat(),
                            decision_ts_ist=IST.localize(dt.datetime.combine(session, dt.time(10))).isoformat(),
                            status=status, reasons_json="[]", metrics_json="{}", lots=lots,
                            created_at="2026-11-11T00:00:00+05:30")
    db.add(row)
    db.flush()
    return row


def _rv(name):
    return registry.get_rule(f"IRON_CONDOR_V1_{name}", 1)


EQ = 2_000_000.0        # 0.5 % = ₹10,000 per trade; one lot risks (200 − 77) × 65 = ₹7,995


def _open(db, name="BALANCED", exp="E1", session=dt.date(2026, 11, 2), equity=EQ, **kw):
    rv = _rv(name)
    led = Ledger(db, rv, "backtest", exp, initial_equity_inr=equity, equity_source="test fixture")
    cand = _candidate(session=session, **kw)
    ev = _eval(db, rv, session, exp=exp)
    pos = led.open(ev, cand, entry_ts_ist=ist(session.year, session.month, session.day, 10, 0, 30))
    return led, pos


class TestLedger:

    def test_open_writes_shadow_position(self, db):
        led, pos = _open(db)
        assert pos.status == "open" and pos.lots == 1 and pos.lot_size == 65
        assert pos.entry_credit_gross_pts == pytest.approx(77.0)
        assert pos.max_contractual_loss_inr == pytest.approx((200 - 77) * 65)
        costs = json.loads(pos.costs_json)
        assert costs["schedule_id"] == SCHED.schedule_id
        assert pos.entry_costs_inr == pytest.approx(costs["entry"]["total"], abs=1e-3)
        assert pos.entry_credit_net_inr == pytest.approx(77.0 * 65 - pos.entry_costs_inr)
        legs = json.loads(pos.legs_json)
        assert legs["time_exit_session"] == "2026-11-16"
        assert legs["sizing"]["aggregate_scope"] == AGGREGATE_SCOPE == "per_variant_ledger"
        assert led.row.aggregate_scope == AGGREGATE_SCOPE

    def test_one_open_position_per_ledger(self, db):
        led, pos = _open(db)
        ev2 = _eval(db, led.rv, dt.date(2026, 11, 3))
        with pytest.raises(LedgerRefusal) as ei:
            led.open(ev2, _candidate(session=dt.date(2026, 11, 3)), entry_ts_ist=ist(2026, 11, 3, 10, 0, 30))
        assert ei.value.status == Status.REJECTED_ALREADY_OPEN.value
        # the DB index enforces it too
        dup = ShadowPositionRow(**{c.name: getattr(pos, c.name) for c in ShadowPositionRow.__table__.columns
                                   if c.name != "id"})
        db.add(dup)
        with pytest.raises(IntegrityError):
            db.flush()
        db.rollback()

    def test_variants_are_independent(self, db):
        """A trade in RELAXED never affects STRICT."""
        relaxed, rpos = _open(db, "RELAXED")
        strict = Ledger(db, _rv("STRICT"), "backtest", "E1", initial_equity_inr=EQ, equity_source="test fixture")
        assert relaxed.open_risk_inr() > 0 and strict.open_risk_inr() == 0
        assert strict.open_positions() == [] and strict.equity_inr() == EQ
        # STRICT can open on the same session although RELAXED is open (no cross-variant ALREADY_OPEN)
        ev = _eval(db, strict.rv, dt.date(2026, 11, 2))
        spos = strict.open(ev, _candidate(), entry_ts_ist=ist(2026, 11, 2, 10, 0, 30))
        # close RELAXED at a loss: STRICT's equity and open risk do not move
        relaxed.process_mark(rpos, live_mark(ist(2026, 11, 3, 11), 160.0))
        assert rpos.status == "closed" and rpos.net_pnl_inr < 0
        assert relaxed.equity_inr() == pytest.approx(EQ + rpos.net_pnl_inr)
        assert strict.equity_inr() == EQ
        assert strict.open_risk_inr() == pytest.approx(spos.max_contractual_loss_inr)
        assert [p.id for p in strict.positions()] == [spos.id]

    def test_experiments_and_modes_are_independent(self, db):
        a, _ = _open(db, exp="A")
        b = Ledger(db, _rv("BALANCED"), "backtest", "B", initial_equity_inr=EQ, equity_source="t")
        p = Ledger(db, _rv("BALANCED"), "paper", "A", initial_equity_inr=EQ, equity_source="t")
        assert len(a.open_positions()) == 1 and b.open_positions() == [] and p.open_positions() == []

    def test_ledger_persists_and_cannot_restart(self, db):
        led, _ = _open(db)
        again = Ledger(db, _rv("BALANCED"), "backtest", "E1")
        assert again.row.id == led.row.id and again.open_risk_inr() == led.open_risk_inr()
        with pytest.raises(LedgerError, match="cannot be restarted"):
            Ledger(db, _rv("BALANCED"), "backtest", "E1", initial_equity_inr=1.0, equity_source="x")
        with pytest.raises(LedgerError, match="does not exist"):
            Ledger(db, _rv("BALANCED"), "backtest", "NEW")

    def test_unapproved_evaluation_refused(self, db):
        rv = _rv("BALANCED")
        led = Ledger(db, rv, "backtest", "E1", initial_equity_inr=EQ, equity_source="t")
        ev = _eval(db, rv, dt.date(2026, 11, 2), status="REJECTED_FORECAST_UNAVAILABLE")
        with pytest.raises(LedgerRefusal, match="not APPROVED"):
            led.open(ev, _candidate(), entry_ts_ist=ist(2026, 11, 2, 10, 0, 30))
        pos = led.open(ev, _candidate(), entry_ts_ist=ist(2026, 11, 2, 10, 0, 30), allow_unapproved="hand-picked test")
        assert json.loads(pos.legs_json)["allow_unapproved"] == "hand-picked test"

    def test_evaluation_of_another_variant_refused(self, db):
        led = Ledger(db, _rv("BALANCED"), "backtest", "E1", initial_equity_inr=EQ, equity_source="t")
        ev = _eval(db, _rv("STRICT"), dt.date(2026, 11, 2))
        with pytest.raises(LedgerError, match="belongs to"):
            led.open(ev, _candidate(), entry_ts_ist=ist(2026, 11, 2, 10, 0, 30))

    def test_risk_budget_refusal(self, db):
        with pytest.raises(LedgerRefusal) as ei:
            _open(db, equity=500_000.0)      # 0.5 % = ₹2,500 < ₹7,995 per lot
        assert ei.value.status == Status.REJECTED_RISK_BUDGET.value

    def test_whole_lots(self, db):
        led, pos = _open(db, equity=3_300_000.0)    # ₹16,500 / ₹7,995 → 2 lots
        assert pos.lots == 2

    def test_costs_unavailable_refuses_entry(self, db):
        with pytest.raises(LedgerRefusal, match="costs unavailable for 2023-03-01"):
            _open(db, session=dt.date(2023, 3, 1), expiry=dt.date(2023, 3, 16))

    def test_net_pnl_components(self, db):
        led, pos = _open(db)
        dec = led.process_mark(pos, live_mark(ist(2026, 11, 4, 11), 45.0))
        assert dec.exit_reason is None and pos.status == "open"
        dec = led.process_mark(pos, live_mark(ist(2026, 11, 6, 11), 38.0))     # target 38.5
        assert dec.exit_reason == "profit_target" and pos.status == "closed"
        gross = (77.0 - 38.0) * 65
        assert pos.gross_pnl_inr == pytest.approx(gross)
        assert pos.net_pnl_inr == pytest.approx(gross - pos.entry_costs_inr - pos.exit_costs_inr)
        c = json.loads(pos.costs_json)
        assert c["exit"]["date"] == "2026-11-06" and c["pnl"]["net_inr"] == pytest.approx(pos.net_pnl_inr)
        assert led.equity_inr() == pytest.approx(EQ + pos.net_pnl_inr)
        marks = db.query(ShadowMarkRow).filter_by(position_id=pos.id).order_by(ShadowMarkRow.ts_ist).all()
        assert [m.liquidation_debit_pts for m in marks] == [pytest.approx(45.0), pytest.approx(38.0)]
        assert marks[0].mark_pnl_inr == pytest.approx((77 - 45) * 65)
        with pytest.raises(LedgerError, match="no further marks"):
            led.process_mark(pos, live_mark(ist(2026, 11, 9, 11), 30.0))

    def test_incomplete_mark_recorded_not_exited(self, db):
        led, pos = _open(db)
        dec = led.process_mark(pos, live_mark(ist(2026, 11, 4, 11), 200.0, missing=("long_call",)))
        assert dec.exit_reason is None and pos.status == "open"
        m = db.query(ShadowMarkRow).filter_by(position_id=pos.id).one()
        assert m.liquidation_debit_pts is None and m.mark_pnl_inr is None
        assert "incomplete mark" in m.detail_json

    def test_marks_must_move_forward(self, db):
        led, pos = _open(db)
        led.process_mark(pos, live_mark(ist(2026, 11, 4, 11), 50.0))
        with pytest.raises(LedgerError, match="not after the previous mark"):
            led.process_mark(pos, live_mark(ist(2026, 11, 4, 11), 50.0))
        with pytest.raises(LedgerError, match="not after the entry"):
            led.process_mark(pos, live_mark(ist(2026, 11, 2, 10, 0, 0), 50.0))

    def test_emergency_state_carries_across_marks(self, db):
        led, pos = _open(db)
        t1, t2 = ist(2026, 11, 4, 11, 0), ist(2026, 11, 4, 11, 15)
        d1 = led.process_mark(pos, live_mark(t1, 50.0, stress=reading(0.4, t1), touch=reading(0.1, t1)))
        assert d1.exit_reason is None and d1.emergency_consecutive == 1
        d2 = led.process_mark(pos, live_mark(t2, 50.0, stress=reading(0.4, t2), touch=reading(0.1, t2)))
        assert d2.exit_reason == "emergency" and pos.exit_reason == "emergency"

    def test_exit_costs_unavailable_makes_equity_unknown(self, db, monkeypatch):
        led, pos = _open(db)
        real = C.order_costs

        def fail_after_entry(schedule, date, fills):
            if date > dt.date(2026, 11, 2):
                raise C.CostsUnavailable(date, ("brokerage",))
            return real(schedule, date, fills)
        monkeypatch.setattr(C, "order_costs", fail_after_entry)
        led.process_mark(pos, live_mark(ist(2026, 11, 4, 11), 160.0))     # stop_a at 2 × 77 = 154
        assert pos.status == "closed" and pos.exit_reason == "stop_a"
        assert pos.exit_costs_inr is None and pos.net_pnl_inr is None and pos.gross_pnl_inr is not None
        assert "costs unavailable for 2026-11-04" in json.loads(pos.costs_json)["exit_unavailable"]
        with pytest.raises(LedgerError, match="equity is unknown"):
            led.equity_inr()

    def test_entry_must_follow_earlier_positions_exit(self, db):
        """Review fix: no overlapping positions, no sizing on P&L realised after the entry."""
        led, a = _open(db, session=dt.date(2026, 11, 2))
        led.process_mark(a, live_mark(ist(2026, 11, 10, 11), 20.0))          # profit target on 11-10
        assert a.status == "closed" and a.net_pnl_inr is not None
        # B entered 11-05 while A was still open (A exits 11-10): refused
        ev_b = _eval(db, led.rv, dt.date(2026, 11, 5))
        with pytest.raises(LedgerError, match="look-ahead"):
            led.open(ev_b, _candidate(session=dt.date(2026, 11, 5)), entry_ts_ist=ist(2026, 11, 5, 10, 0, 30))
        # an entry before A's own entry is refused too
        ev_0 = _eval(db, led.rv, dt.date(2026, 10, 30))
        with pytest.raises(LedgerError, match="time order"):
            led.open(ev_0, _candidate(session=dt.date(2026, 10, 30), expiry=dt.date(2026, 11, 10)),
                     entry_ts_ist=ist(2026, 10, 30, 10, 0, 30))
        assert len(led.positions()) == 1
        # after A's exit: accepted, sized on equity that includes A's realised P&L
        ev_c = _eval(db, led.rv, dt.date(2026, 11, 11))
        c = led.open(ev_c, _candidate(session=dt.date(2026, 11, 11), expiry=dt.date(2026, 11, 24)),
                     entry_ts_ist=ist(2026, 11, 11, 10, 0, 30))
        assert json.loads(c.legs_json)["sizing"]["equity_at_entry_inr"] == pytest.approx(EQ + a.net_pnl_inr)

    def test_unresolved_position(self, db):
        led, pos = _open(db)
        led.mark_unresolved(pos, "reached expiry with no complete mark")
        assert pos.status == "unresolved"
        assert led.open_positions() == []
        with pytest.raises(LedgerError):
            led.equity_inr()


class TestModels:

    def test_additive_columns_registered(self):
        from backend.db.migrate import ADDITIVE_COLUMNS
        cols = {(t, c) for t, c, _ in ADDITIVE_COLUMNS}
        assert {("shadow_position", "gross_pnl_inr"), ("shadow_position", "data_tier"),
                ("shadow_position", "result_label"), ("shadow_position", "costs_json")} <= cols

    def test_existing_shadow_position_table_gains_columns(self, tmp_path):
        from sqlalchemy import inspect, text
        from backend.db.migrate import ensure_additive_columns
        eng = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
        with eng.begin() as c:     # the S1 shape of shadow_position (no S3 columns)
            c.execute(text("CREATE TABLE shadow_position (id INTEGER PRIMARY KEY, rule_id VARCHAR(80))"))
            c.execute(text("INSERT INTO shadow_position (id, rule_id) VALUES (1, 'X')"))
        added = ensure_additive_columns(eng)
        assert set(added) == {"shadow_position.gross_pnl_inr", "shadow_position.data_tier",
                              "shadow_position.result_label", "shadow_position.costs_json"}
        assert ensure_additive_columns(eng) == []
        names = {c["name"] for c in inspect(eng).get_columns("shadow_position")}
        assert {"gross_pnl_inr", "costs_json"} <= names

    def test_v1_hashes_unchanged(self):
        """S3 changes no rule definition (I2 is applied as ledger behaviour)."""
        import tests.test_rules_v1 as v1
        got = {rv.rule_id: rv.content_hash for rv in registry.RULE_VERSIONS if rv.version == 1}
        assert {k: got[k] for k in v1.PINNED_HASHES} == v1.PINNED_HASHES   # S4 only added rule_ids
        assert registry.get_rule("IRON_CONDOR_V1_BALANCED", 1).template.sizing.aggregate_scope == \
            "all_v1_variants_same_mode_and_experiment"
