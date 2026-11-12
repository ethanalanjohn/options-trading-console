"""
tests/test_rules_select.py — step S2: IRON_CONDOR_V1 expiry / strike / wing
selection on stored chains (rules/select.py), its wiring into the evaluator's
strikes / leg_quotes / net_credit gates, and the S1 review fixes.

Fixture chains only (in-memory objects and temp SQLite files); no real DB.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import math
from types import SimpleNamespace

import pytest
import pytz
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from backend.db.models import Base, ChainRow, ChainSnapshot, DailyOHLC, FoBhavcopyRow
from backend.quant import pricing
from backend.rules import registry
from backend.rules.evaluate import (
    Candidate, EvaluationInputs, EventWindowInput, FeatureInput, ForecastInput, LegQuote,
    evaluate_session, forecast_quality, size_by_risk_budget,
)
from backend.rules.models import RULE_TABLES
from backend.rules.select import (
    BhavcopyAdapter, ChainQuote, ExpiryChain, LiveSnapshotAdapter, SessionChain, SOURCE_DAILY,
    SOURCE_LIVE, TIER_DAILY, TIER_LIVE, nearest_otm_short, select_condor, select_for_session,
)
from backend.rules.status import Status
from backend.rules.store import record_evaluation, register

IST = pytz.timezone("Asia/Kolkata")
RV = registry.get_rule("IRON_CONDOR_V1_BALANCED", 1)
T = RV.template
SESSION = dt.date(2026, 11, 6)                     # Friday
DECISION = IST.localize(dt.datetime(2026, 11, 6, 10, 0, 0))
EXPIRY = dt.date(2026, 11, 20)                     # 14 calendar DTE
SPEC = SimpleNamespace(strike_step=50.0, lot_size=65, multiplier=1.0)
SPOT = 25_000.0


# ── fixture builders ──────────────────────────────────────────────────────────

def _live_rows(put_deltas: dict, call_deltas: dict, *, strikes=range(23_500, 26_551, 50),
               bid=lambda k, ot: 20.0, ask=lambda k, ot: 20.8):
    """Rows on a 50-pt grid.  Deltas given explicitly for chosen strikes; the
    rest get a monotone fill far from 0.16 so they never win."""
    rows = []
    for k in strikes:
        k = float(k)
        for ot, given in (("PE", put_deltas), ("CE", call_deltas)):
            if k in given:
                d = given[k]
            elif ot == "PE":
                d = -0.02 if k < SPOT else -0.6
            else:
                d = 0.02 if k > SPOT else 0.6
            rows.append(ChainQuote(k, ot, delta=d, gamma=0.0001, vega=5.0, theta=-3.0,
                                   bid=bid(k, ot), ask=ask(k, ot), bid_qty=650, ask_qty=650))
    return tuple(rows)


STD_PUTS = {24_300.0: -0.140, 24_350.0: -0.158, 24_400.0: -0.185}
STD_CALLS = {25_600.0: 0.180, 25_650.0: 0.162, 25_700.0: 0.137}


def _live_chain(rows=None, *, expiries=(dt.date(2026, 11, 10), EXPIRY, dt.date(2026, 11, 24)),
                chain_expiry=EXPIRY, forward=25_010.0, spot=SPOT, session=SESSION):
    rows = rows if rows is not None else _live_rows(STD_PUTS, STD_CALLS)
    return SessionChain(SOURCE_LIVE, TIER_LIVE, session, tuple(expiries), "test",
                        {chain_expiry: ExpiryChain(chain_expiry, rows, forward=forward, snapshot_id=1,
                                                   captured_ts_ist=DECISION + dt.timedelta(seconds=20),
                                                   data_ts_ist=DECISION + dt.timedelta(seconds=20),
                                                   fetched_ts_ist=DECISION + dt.timedelta(seconds=40))},
                        spot=spot, spot_source="test", as_of=DECISION)


def _sel(chain=None, spec=SPEC, spot=None, decision=DECISION):
    return select_condor(chain or _live_chain(), decision, spot, T, spec)


# ── 1. expiry (11–17 DTE via the S1 select_expiry) ────────────────────────────

class TestExpiry:

    @pytest.mark.parametrize("dtes,want", [
        ((10, 18), None), ((11, 25), 11), ((4, 17), 17), ((13, 15), 15), ((14, 16), 14),
    ])
    def test_dte_window(self, dtes, want):
        exps = tuple(SESSION + dt.timedelta(days=d) for d in dtes)
        target = SESSION + dt.timedelta(days=want) if want else exps[0]
        c = _sel(_live_chain(expiries=exps, chain_expiry=target))
        if want is None:
            assert c.status == Status.REJECTED_DTE and c.expiry is None
        else:
            assert c.selected, c.reason
            assert c.actual_dte == want and c.target_dte == 14

    def test_selected_expiry_not_stored_is_data_quality(self):
        c = _sel(_live_chain(chain_expiry=dt.date(2026, 11, 24)))
        assert c.status == Status.REJECTED_DATA_QUALITY and "no chain" in c.reason
        assert c.expiry == EXPIRY and c.actual_dte == 14


# ── 2. strike interval cross-check (A3) ───────────────────────────────────────

class TestStrikeStep:

    @pytest.mark.parametrize("step", [100.0, 25.0, None])
    def test_spec_vs_listed_mismatch(self, step):
        c = _sel(spec=SimpleNamespace(strike_step=step, lot_size=65, multiplier=1.0))
        assert c.status == Status.REJECTED_DATA_QUALITY and "A3" in c.reason

    def test_off_grid_listed_strike(self):
        rows = _live_rows(STD_PUTS, STD_CALLS) + (ChainQuote(24_975.0, "CE", delta=0.5),)
        # min gap is now 25 → mismatch with the 50 spec
        assert _sel(_live_chain(rows)).status == Status.REJECTED_DATA_QUALITY


# ── 3. shorts: OTM, nearest |Δ| to 0.16, ties, tolerance ──────────────────────

class TestShorts:

    def test_nearest_to_target_and_deltas_reported(self):
        c = _sel()
        assert c.selected, c.reason
        assert c.legs["short_put"].strike == 24_350.0 and c.legs["short_call"].strike == 25_650.0
        assert c.delta_deviation["short_put"] == pytest.approx(0.002)
        assert c.delta_deviation["short_call"] == pytest.approx(0.002)
        assert c.legs["short_put"].delta == -0.158

    def test_delta_tie_takes_further_otm(self):
        c = _sel(_live_chain(_live_rows({24_300.0: -0.14, 24_350.0: -0.15, 24_400.0: -0.17},
                                        {25_600.0: 0.17, 25_650.0: 0.15, 25_700.0: 0.13})))
        assert c.selected, c.reason
        assert c.legs["short_put"].strike == 24_350.0           # |0.15−0.16| == |0.17−0.16| → lower |Δ|
        assert c.legs["short_call"].strike == 25_650.0
        assert sum("delta tie" in n for n in c.notes) == 2

    def test_itm_short_never_selected(self):
        # a put ABOVE spot with |Δ| exactly 0.16 (bad data) must not be chosen
        rows = _live_rows({24_350.0: -0.175, 25_100.0: -0.16}, STD_CALLS)
        c = _sel(_live_chain(rows))
        assert c.selected and c.legs["short_put"].strike == 24_350.0
        # OTM is enforced against BOTH spot and forward: forward 25,300 > call 25,250 → not OTM
        rows = _live_rows(STD_PUTS, {25_250.0: 0.16, 25_650.0: 0.19})
        c = _sel(_live_chain(rows, forward=25_300.0))
        assert c.legs["short_call"].strike == 25_650.0

    def test_only_itm_rows_near_target_rejected(self):
        rows = tuple(r for r in _live_rows(STD_PUTS, STD_CALLS) if not (r.opt_type == "PE" and r.strike < SPOT))
        c = _sel(_live_chain(rows))
        assert c.status == Status.REJECTED_NO_VALID_STRIKES and "no OTM PE" in c.reason

    @pytest.mark.parametrize("d,ok", [(-0.19, True), (-0.1301, True), (-0.1899, True), (-0.1901, False),
                                      (-0.129, False)])
    def test_tolerance(self, d, ok):
        rows = _live_rows({24_350.0: d}, STD_CALLS)
        c = _sel(_live_chain(rows))
        assert c.selected is ok, c.reason
        if not ok:
            assert c.status == Status.REJECTED_NO_VALID_STRIKES

    def test_wrong_sign_delta_not_a_candidate(self):
        best, dev, notes = nearest_otm_short([ChainQuote(24_350.0, "PE", delta=0.16)], "PE", SPOT, None, 0.16)
        assert best is None and "wrong sign" in notes[0]


# ── 4. wings: ceil(1 % × spot) to the step, listed, no substitution ───────────

class TestWings:

    @pytest.mark.parametrize("spot,want", [(25_000.0, 250.0), (25_255.0, 300.0), (25_200.0, 300.0),
                                           (24_999.0, 250.0), (25_050.0, 300.0)])
    def test_wing_rounds_up(self, spot, want):
        c = _sel(spot=spot)
        assert c.wing_target_pts == want
        if c.selected:
            assert c.wing_actual_pts == {"put": want, "call": want}

    def test_missing_wing_strike_rejected(self):
        rows = _live_rows(STD_PUTS, STD_CALLS, strikes=range(24_150, 26_551, 50))   # nothing ≤ 24,100
        c = _sel(_live_chain(rows))
        assert c.status == Status.REJECTED_NO_VALID_STRIKES and "long_put" in c.reason

    def test_wing_gap_takes_nearest_listed_beyond(self):
        # 24,100 not listed: the template rule takes the nearest listed strike AT LEAST W beyond
        rows = tuple(r for r in _live_rows(STD_PUTS, STD_CALLS) if r.strike != 24_100.0)
        c = _sel(_live_chain(rows))
        assert c.selected and c.legs["long_put"].strike == 24_050.0
        assert c.wing_target_pts == 250.0 and c.wing_actual_pts["put"] == 300.0


# ── 5. prices by side, credit, max loss, breakevens, greeks ───────────────────

class TestLivePrices:

    def test_sell_bid_buy_ask(self):
        c = _sel()
        assert c.selected
        assert c.legs["short_put"].price_side == "bid" and c.legs["short_put"].price == 20.0
        assert c.legs["long_call"].price_side == "ask" and c.legs["long_call"].price == 20.8
        assert c.net_credit_pts == pytest.approx(20 + 20 - 20.8 - 20.8)
        assert c.data_tier == TIER_LIVE and c.result_label is None
        assert all(l.data_tier == TIER_LIVE and l.source == SOURCE_LIVE for l in c.legs.values())

    def test_max_loss_and_breakevens_from_risk_profile(self):
        rows = _live_rows(STD_PUTS, STD_CALLS,
                          bid=lambda k, ot: 40.0 if k in (24_350.0, 25_650.0) else 15.0,
                          ask=lambda k, ot: 41.0 if k in (24_350.0, 25_650.0) else 15.5)
        c = _sel(_live_chain(rows))
        assert c.net_credit_pts == pytest.approx(49.0)
        assert c.contractual_max_loss_pts == pytest.approx(250 - 49.0)
        assert c.max_loss_inr_per_lot == pytest.approx((250 - 49.0) * 65)
        assert c.breakevens == pytest.approx([24_350 - 49.0, 25_650 + 49.0])
        assert c.net_greeks is not None and c.net_greeks["gamma"] == pytest.approx(0.0)

    def test_missing_trade_side_quote_is_data_quality_with_legs(self):
        rows = _live_rows(STD_PUTS, STD_CALLS, ask=lambda k, ot: None if k == 25_900.0 else 20.8)
        c = _sel(_live_chain(rows))
        assert c.status == Status.REJECTED_DATA_QUALITY and "no ask" in c.reason
        assert len(c.legs) == 4 and c.net_credit_pts is None      # never filled from ltp / mid


# ── 6. bhavcopy (TIER_B_DAILY, DERIVED-EOD) through the adapter ───────────────

def _engine(tmp_path, name="t.db"):
    eng = create_engine(f"sqlite:///{tmp_path / name}")
    Base.metadata.create_all(eng, tables=[ChainSnapshot.__table__, ChainRow.__table__, DailyOHLC.__table__,
                                          FoBhavcopyRow.__table__])
    return eng


def _bhav_day(eng, day: dt.date, expiries, spot: float, *, sigma=0.14, untraded=(), udiff=True,
              lo=23_000, hi=27_000):
    """Insert NIFTY option rows priced consistently by Black-76 (fixture only)."""
    r = pricing.default_rate()
    q = pricing.default_dividend_yield()
    with eng.begin() as c:
        for e in expiries:
            Tm = pricing.time_to_expiry(dt.datetime.combine(day, dt.time(15, 30)), e)
            F = pricing.carry_forward(spot, Tm, r, q)
            for k in range(lo, hi + 1, 50):
                for ot in ("CE", "PE"):
                    px = round(pricing.value(F, float(k), Tm, r, sigma, ot), 2)
                    tr = (float(k), ot) not in untraded and px >= 0.5
                    c.execute(text(
                        "INSERT INTO fo_bhavcopy_row (trade_date, symbol, instrument, expiry, strike, opt_type, "
                        "close, settle, volume, underlying_price, traded, source_format, source_file, ingested_at) "
                        "VALUES (:d, 'NIFTY', 'OPTIDX', :e, :k, :ot, :c, :c, :v, :u, :tr, :f, 'fixture', 'x')"),
                        {"d": day.isoformat(), "e": e.isoformat(), "k": float(k), "ot": ot, "c": px,
                         "v": 100 if tr else 0, "u": spot if udiff else None, "tr": tr,
                         "f": "udiff" if udiff else "legacy"})


class TestBhavcopy:

    def test_daily_selection_is_labelled_derived_eod(self, tmp_path):
        eng = _engine(tmp_path)
        _bhav_day(eng, SESSION, [dt.date(2026, 11, 10), EXPIRY, dt.date(2026, 11, 27)], SPOT)
        c = select_for_session(BhavcopyAdapter(eng), SESSION, T, SPEC)
        assert c.selected, c.reason
        assert c.source == SOURCE_DAILY and c.data_tier == TIER_DAILY and c.result_label == "DERIVED-EOD"
        assert c.expiry == EXPIRY and c.actual_dte == 14
        for role in ("short_put", "short_call"):
            assert abs(abs(c.legs[role].delta) - 0.16) <= 0.03
            assert "traded close" in c.legs[role].delta_source
        assert all(l.price_side == "close" and "not executable" in l.price_label for l in c.legs.values())
        assert c.spot_source.startswith("bhavcopy UDiFF")
        assert c.forward_source.startswith("parity")
        assert c.net_credit_pts > 0 and c.contractual_max_loss_pts == pytest.approx(
            max(c.wing_actual_pts.values()) - c.net_credit_pts)
        # the delta comes from pricing.py on the traded close: re-derive one independently
        ec = BhavcopyAdapter(eng).expiry_chain(SESSION, EXPIRY, SPOT)
        sp = c.legs["short_put"]
        iv = pricing.implied_vol(ec.forward, sp.strike, ec.T_years, None, sp.close, "PE")
        assert pricing.price_option(ec.forward, sp.strike, ec.T_years, None, iv, "PE").delta == \
            pytest.approx(sp.delta)

    def test_daily_candidate_never_gets_a_bid_or_ask(self, tmp_path):
        eng = _engine(tmp_path)
        _bhav_day(eng, SESSION, [EXPIRY], SPOT)
        c = select_for_session(BhavcopyAdapter(eng), SESSION, T, SPEC)
        cand = c.to_evaluation_candidate(400.0)
        assert all(l.bid is None and l.ask is None for l in cand.legs)

    def test_zero_volume_wing_rejected_no_substitution(self, tmp_path):
        eng = _engine(tmp_path, "a.db")
        _bhav_day(eng, SESSION, [EXPIRY], SPOT)
        good = select_for_session(BhavcopyAdapter(eng), SESSION, T, SPEC)
        assert good.selected, good.reason
        lp = good.legs["long_put"].strike
        eng2 = _engine(tmp_path, "b.db")
        _bhav_day(eng2, SESSION, [EXPIRY], SPOT, untraded={(lp, "PE")})
        c = select_for_session(BhavcopyAdapter(eng2), SESSION, T, SPEC)
        assert c.status == Status.REJECTED_NO_VALID_STRIKES
        assert "zero-volume" in c.reason and "no substitution" in c.reason
        assert "long_put" not in c.legs

    def test_zero_volume_short_not_selectable(self, tmp_path):
        eng = _engine(tmp_path, "a.db")
        _bhav_day(eng, SESSION, [EXPIRY], SPOT)
        good = select_for_session(BhavcopyAdapter(eng), SESSION, T, SPEC)
        sp = good.legs["short_put"].strike
        eng2 = _engine(tmp_path, "b.db")
        _bhav_day(eng2, SESSION, [EXPIRY], SPOT, untraded={(sp, "PE")})
        c = select_for_session(BhavcopyAdapter(eng2), SESSION, T, SPEC)
        assert c.legs["short_put"].strike != sp if c.legs else True
        ec = BhavcopyAdapter(eng2).expiry_chain(SESSION, EXPIRY, SPOT)
        assert ec.row(sp, "PE").delta is None                      # no price → no delta

    def test_underlying_falls_back_to_daily_ohlc_then_none(self, tmp_path):
        eng = _engine(tmp_path)
        _bhav_day(eng, SESSION, [EXPIRY], SPOT, udiff=False)
        c = select_for_session(BhavcopyAdapter(eng), SESSION, T, SPEC)
        assert c.status == Status.REJECTED_DATA_QUALITY and "spot" in c.reason
        with eng.begin() as x:
            x.execute(text("INSERT INTO daily_ohlc (symbol, date, close) VALUES ('NIFTY', :d, :c)"),
                      {"d": SESSION.isoformat(), "c": SPOT})
        c = select_for_session(BhavcopyAdapter(eng), SESSION, T, SPEC)
        assert c.selected and c.spot_source.startswith("daily_ohlc")

    def test_daily_dte_rejection(self, tmp_path):
        eng = _engine(tmp_path)
        _bhav_day(eng, SESSION, [dt.date(2026, 11, 10), dt.date(2026, 11, 27)], SPOT)
        assert select_for_session(BhavcopyAdapter(eng), SESSION, T, SPEC).status == Status.REJECTED_DTE


# ── 7. live adapter on a temp DB ──────────────────────────────────────────────

def _snap(eng, sid, ts_ist: str, expiry: dt.date, rows, spot=SPOT, fwd=25_010.0, status="ok"):
    with eng.begin() as c:
        c.execute(text("INSERT INTO chain_snapshot (id, ts_utc, ts_ist, symbol, expiry, spot, forward, status) "
                       "VALUES (:i, :u, :t, 'NIFTY', :e, :s, :f, :st)"),
                  {"i": sid, "u": f"u{sid}", "t": ts_ist, "e": expiry.isoformat(), "s": spot, "f": fwd,
                   "st": status})
        for r in rows:
            c.execute(text("INSERT INTO chain_row (snapshot_id, strike, opt_type, bid, ask, bid_qty, ask_qty, "
                           "delta, gamma, vega, theta) VALUES (:i, :k, :o, :b, :a, :bq, :aq, :d, :g, :v, :th)"),
                      {"i": sid, "k": r.strike, "o": r.opt_type, "b": r.bid, "a": r.ask, "bq": r.bid_qty,
                       "aq": r.ask_qty, "d": r.delta, "g": r.gamma, "v": r.vega, "th": r.theta})


class TestLiveAdapter:

    def test_picks_first_snapshot_at_or_after_decision(self, tmp_path):
        eng = _engine(tmp_path)
        rows = _live_rows(STD_PUTS, STD_CALLS)
        far = _live_rows({24_350.0: -0.25}, STD_CALLS)            # would be rejected
        _snap(eng, 1, "2026-11-06T09:55:00+05:30", EXPIRY, far)
        _snap(eng, 2, "2026-11-06T10:03:00+05:30", EXPIRY, rows)
        _snap(eng, 3, "2026-11-06T10:08:00+05:30", EXPIRY, far)
        _snap(eng, 4, "2026-11-06T10:20:00+05:30", EXPIRY, far)   # outside ±15 min
        c = select_for_session(LiveSnapshotAdapter(eng), SESSION, T, SPEC)
        assert c.selected and c.snapshot_id == 2, c.reason
        assert c.listed_expiries_source.startswith("captured snapshots")

    def test_before_decision_used_only_when_nothing_after_and_labelled(self, tmp_path):
        eng = _engine(tmp_path)
        _snap(eng, 1, "2026-11-06T09:50:00+05:30", EXPIRY, _live_rows(STD_PUTS, STD_CALLS))
        c = select_for_session(LiveSnapshotAdapter(eng), SESSION, T, SPEC)
        assert c.snapshot_id == 1 and any("before_decision" in n for n in c.notes)

    def test_exchange_listing_reveals_uncaptured_expiry(self, tmp_path):
        eng = _engine(tmp_path)
        _snap(eng, 1, "2026-11-06T10:01:00+05:30", dt.date(2026, 11, 24), _live_rows(STD_PUTS, STD_CALLS))
        _bhav_day(eng, SESSION, [dt.date(2026, 11, 10), EXPIRY, dt.date(2026, 11, 24)], SPOT, lo=24_900, hi=25_100)
        c = select_for_session(LiveSnapshotAdapter(eng, exchange_listing=BhavcopyAdapter(eng)), SESSION, T, SPEC)
        assert c.expiry == EXPIRY and c.status == Status.REJECTED_DATA_QUALITY and "no chain" in c.reason
        # without the exchange listing the captured 18-DTE expiry alone gives REJECTED_DTE
        c = select_for_session(LiveSnapshotAdapter(eng), SESSION, T, SPEC)
        assert c.status == Status.REJECTED_DTE

    def test_holidays_and_failed_snapshots_excluded(self, tmp_path):
        eng = _engine(tmp_path)
        rows = _live_rows(STD_PUTS, STD_CALLS)
        _snap(eng, 1, "2026-11-06T10:01:00+05:30", EXPIRY, rows, status="failed")
        _snap(eng, 2, "2026-11-07T10:01:00+05:30", EXPIRY, rows)            # Saturday
        _snap(eng, 3, "2026-11-09T10:01:00+05:30", EXPIRY, rows)
        assert LiveSnapshotAdapter(eng).sessions() == [dt.date(2026, 11, 9)]


# ── 8. evaluator wiring (strikes / leg_quotes / net_credit) ───────────────────

def _fc(v):
    return ForecastInput(v, True, IST.localize(dt.datetime(2026, 11, 6, 9, 59)), "test", "test")


def _inputs(**over):
    base = dict(
        session_date=SESSION, decision_ts_ist=DECISION, open_positions_this_variant=0, data_tier=TIER_LIVE,
        data_ts_ist=DECISION + dt.timedelta(seconds=20), fetched_ts_ist=DECISION + dt.timedelta(seconds=40),
        listed_expiries=(dt.date(2026, 11, 10), EXPIRY, dt.date(2026, 11, 24)),
        listed_strikes=tuple(float(k) for k in range(23_500, 26_551, 50)), contract_strike_step=50.0,
        lot_size=65, spot_at_decision=SPOT, equity_inr=5_000_000.0, open_risk_inr=0.0,
        chain=_live_chain(_live_rows(STD_PUTS, STD_CALLS,
                                     bid=lambda k, ot: 40.0 if k in (24_350.0, 25_650.0) else 15.0,
                                     ask=lambda k, ot: 40.5 if k in (24_350.0, 25_650.0) else 15.4)),
        est_round_trip_costs_inr_per_lot=400.0,
        iv_minus_forecast_rv_volpts=_fc(1.5),
        adx15=FeatureInput(18.0, IST.localize(dt.datetime(2026, 11, 6, 9, 45)), "t"),
        stress_prob=_fc(0.1), touch_prob=_fc(0.2), ev_net_inr=_fc(100.0),
        events=EventWindowInput(True, (), "t"),
    )
    base.update(over)
    return EvaluationInputs(**base)


class TestEvaluatorWiring:

    def test_chain_only_selects_and_approves(self):
        r = evaluate_session(RV, _inputs())
        assert r.status == Status.APPROVED, r.reasons()
        assert r.strikes == {"short_put": 24_350.0, "long_put": 24_100.0, "short_call": 25_650.0,
                             "long_call": 25_900.0}
        names = {m.name for m in r.gate("strikes").metrics}
        assert {"selector_outcome", "short_put_otm", "short_call_is_nearest_to_delta_target"} <= names
        nc = {m.name: m.value for m in r.gate("net_credit").metrics}
        assert nc["gross_credit_pts"] == pytest.approx(40 + 40 - 15.4 - 15.4)

    def test_selector_rejection_reaches_the_status(self):
        r = evaluate_session(RV, _inputs(chain=_live_chain(_live_rows({24_350.0: -0.25}, STD_CALLS))))
        assert r.status == Status.REJECTED_NO_VALID_STRIKES and r.first_failed_gate == "strikes"

    def test_missing_quote_goes_to_leg_quote_gate(self):
        ch = _live_chain(_live_rows(STD_PUTS, STD_CALLS, bid=lambda k, ot: None if k == 24_350.0 else 20.0))
        r = evaluate_session(RV, _inputs(chain=ch))
        assert r.status == Status.REJECTED_DATA_QUALITY and r.first_failed_gate == "leg_quotes"

    def test_daily_chain_always_fails_leg_quotes(self, tmp_path):
        eng = _engine(tmp_path)
        _bhav_day(eng, SESSION, [dt.date(2026, 11, 10), EXPIRY, dt.date(2026, 11, 24)], SPOT)
        ch = BhavcopyAdapter(eng).load(SESSION, DECISION, template=T)
        ec = ch.chains[EXPIRY]
        r = evaluate_session(RV, _inputs(chain=ch, data_tier=TIER_DAILY, listed_strikes=ec.strikes))
        assert r.status == Status.REJECTED_DATA_QUALITY and r.first_failed_gate == "leg_quotes"
        assert r.gate("strikes").state == "passed"

    def _supplied(self, sp=24_350.0, sp_delta=-0.158):
        return Candidate(EXPIRY, (
            LegQuote("sell", "PE", sp, bid=40.0, ask=40.5, delta=sp_delta),
            LegQuote("buy", "PE", sp - 250.0, bid=15.0, ask=15.4, delta=-0.07),
            LegQuote("sell", "CE", 25_650.0, bid=40.0, ask=40.5, delta=0.162),
            LegQuote("buy", "CE", 25_900.0, bid=15.0, ask=15.4, delta=0.06)), 400.0)

    def test_supplied_candidate_not_nearest_rejected(self):
        # 24,400 is within ±0.03 (|Δ| 0.185) but 24,350 is nearer 0.16: the S1 gap
        r = evaluate_session(RV, _inputs(candidate=self._supplied(24_400.0, -0.185)))
        assert r.status == Status.REJECTED_NO_VALID_STRIKES
        assert any("nearest OTM" in x for x in r.gate("strikes").reasons)
        assert evaluate_session(RV, _inputs(candidate=self._supplied())).status == Status.APPROVED

    def test_supplied_itm_short_rejected(self):
        ch = _live_chain(_live_rows({25_100.0: -0.16}, STD_CALLS))
        r = evaluate_session(RV, _inputs(candidate=self._supplied(25_100.0, -0.16), chain=ch))
        assert r.status == Status.REJECTED_NO_VALID_STRIKES
        assert any("not OTM" in x for x in r.gate("strikes").reasons)

    def test_supplied_candidate_without_chain_unverifiable(self):
        r = evaluate_session(RV, _inputs(candidate=self._supplied(), chain=None))
        assert r.status == Status.REJECTED_NO_VALID_STRIKES and r.gate("strikes").state == "unavailable"


# ── 9. S1 review fixes ────────────────────────────────────────────────────────

class TestS1ReviewFixes:

    @pytest.mark.parametrize("as_of,why", [
        (IST.localize(dt.datetime(2026, 11, 6, 9, 44, 59)), "min old"),            # > 15 min
        (IST.localize(dt.datetime(2026, 11, 5, 15, 15)), "not on the decision session"),
        (dt.datetime(2026, 11, 6, 9, 55), "timezone-naive"),
    ])
    def test_adx_staleness(self, as_of, why):
        r = evaluate_session(RV, _inputs(adx15=FeatureInput(18.0, as_of, "t")))
        assert r.status == Status.REJECTED_FEATURE_UNAVAILABLE and r.first_failed_gate == "adx15"
        assert why in r.gate("adx15").reasons[0]

    def test_adx_at_15_minutes_and_in_utc_ok(self):
        utc = pytz.utc.localize(dt.datetime(2026, 11, 6, 4, 25))      # 09:55 IST
        assert evaluate_session(RV, _inputs(adx15=FeatureInput(18.0, utc, "t"))).status == Status.APPROVED

    def test_forecast_as_of_tz(self):
        kw = dict(decision_ts=DECISION, session_date=SESSION)
        naive = ForecastInput(0.1, True, dt.datetime(2026, 11, 6, 9, 0), "m")
        assert "timezone-naive" in forecast_quality(naive, **kw)
        # 2026-11-05T23:00Z is 2026-11-06 04:30 IST: on the session in IST, though not in UTC
        utc = ForecastInput(0.1, True, pytz.utc.localize(dt.datetime(2026, 11, 5, 23, 0)), "m")
        assert forecast_quality(utc, **kw) is None
        # 2026-11-06T00:00 IST is 2026-11-05T18:30Z: compared in IST, so on the session
        utc2 = ForecastInput(0.1, True, pytz.utc.localize(dt.datetime(2026, 11, 5, 18, 0)), "m")
        assert "stale" in forecast_quality(utc2, **kw)

    @pytest.mark.parametrize("eq", [float("inf"), float("nan"), 0.0, -1.0, None])
    def test_size_by_risk_budget_guards_equity(self, eq):
        rb = size_by_risk_budget(eq, 10_000.0, 0.0, T.sizing)
        assert rb.status == Status.REJECTED_RISK_BUDGET and rb.lots == 0

    @pytest.mark.parametrize("n", [-1, 1.5, True])
    def test_invalid_open_count(self, n):
        r = evaluate_session(RV, _inputs(open_positions_this_variant=n))
        assert r.status == Status.REJECTED_ALREADY_OPEN and r.gate("already_open").state == "unavailable"

    @pytest.mark.parametrize("cost", [-1.0, float("nan"), float("inf")])
    def test_invalid_costs(self, cost):
        r = evaluate_session(RV, _inputs(est_round_trip_costs_inr_per_lot=cost))
        assert r.status == Status.REJECTED_NO_VALID_STRIKES and r.first_failed_gate == "net_credit"
        assert r.gate("net_credit").state == "unavailable"

    def test_record_evaluation_refuses_foreign_result(self, tmp_path):
        eng = create_engine(f"sqlite:///{tmp_path / 'r.db'}")
        Base.metadata.create_all(eng, tables=list(RULE_TABLES))
        db = sessionmaker(bind=eng)()
        strict = registry.get_rule("IRON_CONDOR_V1_STRICT", 1)
        register(db, RV); register(db, strict); db.commit()
        res = evaluate_session(strict, _inputs())
        with pytest.raises(ValueError, match="refusing to log"):
            record_evaluation(db, RV, res, mode="paper")
        forged = dataclasses.replace(res, rule_id=RV.rule_id)      # right id, wrong hash
        with pytest.raises(ValueError, match="refusing to log"):
            record_evaluation(db, RV, forged, mode="paper")
        record_evaluation(db, strict, res, mode="paper")
        db.close()


# ── 10. S2 review fixes: I6 on the selected snapshot's own stamps ─────────────

def _restamp(chain, captured, data=None, fetched=None, keep_data=False):
    ec = chain.chains[EXPIRY]
    ec2 = dataclasses.replace(ec, captured_ts_ist=captured,
                              data_ts_ist=ec.data_ts_ist if keep_data else (captured if data is None else data),
                              fetched_ts_ist=fetched if fetched is not None else
                              ((captured if data is None else data) + dt.timedelta(seconds=20)))
    return dataclasses.replace(chain, chains={EXPIRY: ec2})


class TestChainSnapshotI6:

    @pytest.mark.parametrize("cap,why", [
        (IST.localize(dt.datetime(2026, 11, 6, 9, 46)), "precedes the decision"),       # before_decision
        (IST.localize(dt.datetime(2026, 11, 6, 10, 14)), "not the next executable"),    # 840 s after
    ])
    def test_selected_snapshot_stamps_checked(self, cap, why):
        base = _inputs()                       # inputs.data_ts_ist = 10:00:20 (would pass)
        r = evaluate_session(RV, dataclasses.replace(base, chain=_restamp(base.chain, cap)))
        assert r.status == Status.REJECTED_DATA_QUALITY and r.first_failed_gate == "data_quality"
        assert any(why in x for x in r.gate("data_quality").reasons), r.gate("data_quality").reasons

    def test_previous_session_snapshot_rejected(self):
        base = _inputs()
        prev = IST.localize(dt.datetime(2026, 11, 5, 15, 25))
        r = evaluate_session(RV, dataclasses.replace(base, chain=_restamp(base.chain, prev)))
        assert r.status == Status.REJECTED_DATA_QUALITY
        assert any("not on session date" in x for x in r.gate("data_quality").reasons)
        # the selector alone also refuses another day's snapshot
        c = select_condor(_restamp(base.chain, prev), DECISION, None, T, SPEC)
        assert c.status == Status.REJECTED_DATA_QUALITY and "not on the decision session" in c.reason

    def test_snapshot_without_exchange_stamp_rejected(self):
        base = _inputs()
        ec = dataclasses.replace(base.chain.chains[EXPIRY], data_ts_ist=None)
        ch = dataclasses.replace(base.chain, chains={EXPIRY: ec})
        r = evaluate_session(RV, dataclasses.replace(base, chain=ch))
        assert r.status == Status.REJECTED_DATA_QUALITY
        assert any("no exchange data timestamp" in x for x in r.gate("data_quality").reasons)

    def test_snapshot_within_60s_after_decision_approved(self):
        base = _inputs()
        ok = DECISION + dt.timedelta(seconds=45)
        r = evaluate_session(RV, dataclasses.replace(base, chain=_restamp(base.chain, ok)))
        assert r.status == Status.APPROVED, r.reasons()
        names = {m.name for m in r.gate("data_quality").metrics}
        assert {"chain_captured_ts_at_or_after_decision", "chain_data_ts_lag_after_decision_s"} <= names
