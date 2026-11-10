"""
tests/test_pricing.py — the central pricing engine (backend/quant/pricing.py).

  • analytic Greeks == central finite differences on the price function
    across F ∈ [15000, 30000], K/F ∈ [0.8, 1.2], T ∈ [1/365, 1],
    σ ∈ [0.05, 1.0], both option types (hypothesis)
  • put-call parity, monotonicity in K, IV solver round-trip
  • engine ≡ kernel (black76.py) under the documented unit conventions
  • leg sign convention applied once (price_legs / aggregate_greeks)
  • time-to-expiry conventions, forward fallbacks, solver bounds from config
  • consumers: pipeline, strategies, playbook, backtest, positions /live
  • GET /api/definitions documents the pricing_* conventions
"""
from __future__ import annotations

import datetime as dt
import json
import math
import types

import numpy as np
import pytest
from hypothesis import given, assume, settings as h_settings, HealthCheck
from hypothesis import strategies as st

from backend.quant import pricing
from backend.quant import black76 as kernel
from backend.quant.pricing import (
    PricingInputs, price, price_option, price_many, price_legs, aggregate_greeks,
    validate_greeks_fd, time_to_expiry, forward, carry_forward, implied_vol, implied_vols,
    CONVENTIONS, T_TRADING_WEIGHTED, T_CALENDAR, VOL_POINT,
)
from backend.settings import get_settings

R = get_settings().quant.r

_F = dict(allow_nan=False, allow_infinity=False)
F_st   = st.floats(min_value=15000.0, max_value=30000.0, **_F)
kf_st  = st.floats(min_value=0.8, max_value=1.2, **_F)
T_st   = st.floats(min_value=1 / 365, max_value=1.0, **_F)
sig_st = st.floats(min_value=0.05, max_value=1.0, **_F)
ot_st  = st.sampled_from(["CE", "PE"])

_RTOL, _ATOL = 2e-4, 1e-6


def _close(a: float, b: float, rtol=_RTOL, atol=_ATOL) -> bool:
    return abs(a - b) <= atol + rtol * abs(b)


# ── 1. finite-difference validation ───────────────────────────────────────────

class TestFiniteDifference:

    @given(F=F_st, kf=kf_st, T=T_st, sigma=sig_st, ot=ot_st)
    @h_settings(max_examples=400, deadline=None, suppress_health_check=[HealthCheck.too_slow])
    def test_analytic_greeks_match_central_differences(self, F, kf, T, sigma, ot):
        inp = PricingInputs(F, F * kf, T, R, sigma, ot)
        rep = validate_greeks_fd(inp)
        for g in ("delta", "gamma", "vega_per_volpt", "theta_per_day", "rho"):
            an, fd = rep[g]["analytic"], rep[g]["fd"]
            # scale-aware tolerance: relative on the value, absolute on a
            # tiny floor so deep-OTM zeros compare as equal
            assert _close(an, fd, rtol=5e-4, atol=1e-6 * max(1.0, abs(an))), (g, rep[g], inp)

    def test_report_shape_and_calendar_clock(self):
        inp = PricingInputs(24000.0, 24000.0, 20 / 365, R, 0.16, "CE", t_convention=T_CALENDAR)
        rep = validate_greeks_fd(inp)
        assert set(rep) == {"delta", "gamma", "vega_per_volpt", "theta_per_day", "rho", "max"}
        assert rep["max"]["rel_err"] < 5e-4
        res = price(inp)
        assert res.days_per_year == 365.0
        assert res.theta_per_day == pytest.approx(res.theta_per_year / 365.0)

    def test_custom_bump_is_honoured(self):
        inp = PricingInputs(24000.0, 24500.0, 15 / 252, R, 0.17, "PE")
        rep = validate_greeks_fd(inp, bump={"sigma": 1e-3})
        assert rep["vega_per_volpt"]["rel_err"] < 1e-4


# ── 2. model invariants through the engine ─────────────────────────────────────

class TestInvariants:

    @given(F=F_st, kf=kf_st, T=T_st, sigma=sig_st)
    @h_settings(max_examples=300, deadline=None)
    def test_put_call_parity(self, F, kf, T, sigma):
        K = F * kf
        c = price_option(F, K, T, R, sigma, "CE").price
        p = price_option(F, K, T, R, sigma, "PE").price
        assert abs((c - p) - math.exp(-R * T) * (F - K)) < 1e-7

    @given(F=F_st, T=T_st, sigma=sig_st)
    @h_settings(max_examples=200, deadline=None)
    def test_monotone_in_strike(self, F, T, sigma):
        Ks = np.linspace(0.8 * F, 1.2 * F, 41)
        c = price_many(F, Ks, T, R, sigma, "CE")["price"]
        p = price_many(F, Ks, T, R, sigma, "PE")["price"]
        assert np.all(np.diff(c) <= 0), "call price must fall with K"
        assert np.all(np.diff(p) >= 0), "put price must rise with K"
        # strictly monotone wherever the premium has not underflowed to 0
        live_c = (c[:-1] > 1e-6) & (c[1:] > 1e-6)
        live_p = (p[:-1] > 1e-6) & (p[1:] > 1e-6)
        assert np.all(np.diff(c)[live_c] < 0)
        assert np.all(np.diff(p)[live_p] > 0)
        assert np.all(np.diff(c, 2) >= -1e-9), "convex in K"

    @given(F=F_st, kf=kf_st, T=T_st, sigma=sig_st, ot=ot_st)
    @h_settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow])
    def test_solver_round_trip(self, F, kf, T, sigma, ot):
        K = F * kf
        res = price_option(F, K, T, R, sigma, ot)
        # the solver declines quotes it cannot pin down: tiny premia and deep wings
        assume(res.price > 1.0 and 0.03 < abs(res.delta) < 0.97)
        iv = implied_vol(F, K, T, R, res.price, ot, min_price=0.0)
        assert iv is not None
        assert abs(iv - sigma) < 1e-5, (iv, sigma)

    def test_vectorised_matches_scalar(self):
        Ks = [23000.0, 24000.0, 25000.0]
        sigs = [0.18, 0.16, 0.17]
        v = price_many(24050.0, Ks, 0.05, R, sigs, "PE")
        for i, (K, s) in enumerate(zip(Ks, sigs)):
            one = price_option(24050.0, K, 0.05, R, s, "PE")
            assert v["price"][i] == pytest.approx(one.price)
            assert v["delta"][i] == pytest.approx(one.delta)
            assert v["gamma"][i] == pytest.approx(one.gamma)
            assert v["vega"][i] == pytest.approx(one.vega_per_volpt)
            assert v["theta"][i] == pytest.approx(one.theta_per_day)
            assert v["rho"][i] == pytest.approx(one.rho)

    def test_expired_option_is_intrinsic(self):
        c = price_option(24300.0, 24000.0, 0.0, R, 0.2, "CE")
        p = price_option(24300.0, 24000.0, 0.0, R, 0.2, "PE")
        assert c.price == 300.0 and p.price == 0.0
        assert c.delta == 1.0 and p.delta == 0.0
        assert c.gamma == c.vega_per_volpt == c.theta_per_day == 0.0

    def test_rejects_non_positive_forward_or_strike(self):
        with pytest.raises(ValueError):
            price_option(0.0, 24000.0, 0.1, R, 0.2, "CE")


# ── 3. engine ≡ kernel under the documented units ─────────────────────────────

class TestEngineMatchesKernel:

    @pytest.mark.parametrize("ot", ["CE", "PE"])
    def test_units(self, ot):
        F, K, T, sig = 24000.0, 24400.0, 20 / 252, 0.14
        res = price_option(F, K, T, R, sig, ot)
        g = kernel.greeks(F, K, T, R, sig, ot)
        assert res.price == pytest.approx(float(kernel.price(F, K, T, R, sig, ot)))
        assert res.delta == pytest.approx(g["delta"])
        assert res.gamma == pytest.approx(g["gamma"])
        assert res.vega_per_volpt == pytest.approx(g["vega"] / 100.0)   # per vol point
        assert res.vega_per_vol == pytest.approx(g["vega"])
        assert res.theta_per_day == pytest.approx(g["theta"])           # kernel: /252
        assert res.rho == pytest.approx(g["rho"])
        assert res.model == "black76"
        assert res.conventions is CONVENTIONS
        assert res.vega == res.vega_per_volpt and res.theta == res.theta_per_day

    def test_theta_sign_and_vega_magnitude(self):
        res = price_option(24000.0, 24000.0, 20 / 252, R, 0.14, "CE")
        assert res.theta_per_day < 0
        # ATM vega per vol point ≈ F √T n(0) / 100 ≈ 27 pts for these inputs
        assert 20 < res.vega_per_volpt < 35

    def test_conventions_document_every_unit(self):
        for k in ("model", "forward", "time_to_expiry", "rate", "iv", "price", "delta",
                  "gamma", "vega", "theta", "rho", "leg_sign", "scale", "definitions_ref"):
            assert k in CONVENTIONS, k
        assert CONVENTIONS["time_to_expiry"]["default"] == T_TRADING_WEIGHTED
        assert "vol point" in CONVENTIONS["vega"]
        assert pricing.days_per_year(T_TRADING_WEIGHTED) == 252.0
        assert pricing.days_per_year(T_CALENDAR) == 365.0


# ── 4. legs: the short-leg sign applied once ──────────────────────────────────

_FLY = [
    {"strike": 24000, "opt_type": "CE", "action": "sell"},
    {"strike": 24000, "opt_type": "PE", "action": "sell"},
    {"strike": 25450, "opt_type": "CE", "action": "buy"},
    {"strike": 22600, "opt_type": "PE", "action": "buy"},
]


class TestPriceLegs:

    def test_iron_fly_signs(self):
        lp = price_legs(_FLY, F=24050.0, T=20 / 252, r=R, sigma=0.15)
        assert lp.all_priced and len(lp.legs) == 4
        assert lp.net_premium > 0            # credit received
        assert lp.net_gamma < 0 and lp.net_vega < 0 and lp.net_theta > 0
        assert abs(lp.net_delta) < 0.2
        # net_premium = Σ(+sell −buy) × price, explicitly
        exp = sum((-pricing.leg_sign(l)) * p.price for l, p in zip(_FLY, lp.legs))
        assert lp.net_premium == pytest.approx(exp)

    def test_leg_key_variants_are_equivalent(self):
        a = price_legs(_FLY, F=24050.0, T=0.05, r=R, sigma=0.15)
        as_direction = [{"strike": l["strike"], "opt_type": l["opt_type"], "direction": l["action"]} for l in _FLY]
        as_side = [{"strike": l["strike"], "opt_type": l["opt_type"], "side": l["action"]} for l in _FLY]
        from backend.quant.strategies import Leg
        as_obj = [Leg(l["strike"], l["opt_type"], l["action"]) for l in _FLY]
        for variant in (as_direction, as_side, as_obj):
            b = price_legs(variant, F=24050.0, T=0.05, r=R, sigma=0.15)
            assert b.net_premium == pytest.approx(a.net_premium)
            assert b.net_vega == pytest.approx(a.net_vega)

    def test_qty_and_scale(self):
        one = price_legs(_FLY, F=24050.0, T=0.05, r=R, sigma=0.15)
        two = price_legs([dict(l, qty=2) for l in _FLY], F=24050.0, T=0.05, r=R, sigma=0.15)
        scaled = price_legs(_FLY, F=24050.0, T=0.05, r=R, sigma=0.15, scale=65 * 2)
        assert two.net_premium == pytest.approx(2 * one.net_premium)
        assert scaled.net_theta == pytest.approx(130 * one.net_theta)

    def test_sigma_map_and_missing_leg(self):
        smap = {(24000.0, "CE"): 0.15, (24000.0, "PE"): 0.16, (25450.0, "CE"): 0.14}  # no 22600 PE
        lp = price_legs(_FLY, F=24050.0, T=0.05, r=R, sigma=smap)
        assert not lp.all_priced
        assert lp.legs[3].missing and lp.legs[3].price is None
        assert lp.legs[1].sigma == 0.16

    def test_unknown_action_raises(self):
        with pytest.raises(ValueError):
            price_legs([{"strike": 24000, "opt_type": "CE", "action": "hold"}],
                       F=24000.0, T=0.05, r=R, sigma=0.15)


def _row(strike, ot, delta, gamma, vega, theta):
    return types.SimpleNamespace(strike=strike, opt_type=ot, delta=delta, gamma=gamma,
                                 vega=vega, theta=theta)


class TestAggregateGreeks:
    rows = {
        (24000.0, "CE"): _row(24000, "CE", 0.52, 4e-4, 27.0, -9.5),
        (24000.0, "PE"): _row(24000, "PE", -0.48, 4e-4, 27.0, -9.0),
        (25450.0, "CE"): _row(25450, "CE", 0.06, 1e-4, 8.0, -2.0),
        (22600.0, "PE"): _row(22600, "PE", -0.05, 1e-4, 7.0, -1.5),
    }

    def test_matches_hand_sum(self):
        agg = aggregate_greeks(_FLY, self.rows)
        assert agg["delta"] == pytest.approx(-(0.52) - (-0.48) + 0.06 + (-0.05))
        assert agg["vega"] == pytest.approx(-27 - 27 + 8 + 7)
        assert agg["theta"] == pytest.approx(9.5 + 9.0 - 2.0 - 1.5)
        assert agg["leg_vegas"] == [27.0, 27.0, 8.0, 7.0]
        assert agg["missing"] == 0

    def test_position_scale_and_missing_row(self):
        legs = [dict(strike=l["strike"], opt_type=l["opt_type"], direction=l["action"]) for l in _FLY]
        legs.append({"strike": 26000, "opt_type": "CE", "direction": "buy"})   # no row
        agg = aggregate_greeks(legs, self.rows, scale=2 * 65, use_qty=False)
        assert agg["vega"] == pytest.approx((-27 - 27 + 8 + 7) * 130)
        assert agg["missing"] == 1 and agg["leg_gammas"][-1] is None

    def test_strategies_and_playbook_use_it(self):
        from backend.quant.playbook import compute_current_greeks
        legs = [dict(strike=l["strike"], opt_type=l["opt_type"], direction=l["action"]) for l in _FLY]
        g = compute_current_greeks(legs, self.rows, n_lots=3, lot_size=65)
        agg = aggregate_greeks(_FLY, self.rows, scale=195)
        assert g == {k: pytest.approx(agg[k]) for k in ("delta", "gamma", "vega", "theta")}

        from backend.quant.strategies import Leg, _evaluate
        rows = []
        for (K, ot), r in self.rows.items():
            rows.append(types.SimpleNamespace(strike=K, opt_type=ot, bid=10.0, ask=11.0, mid=10.5, ltp=10.5,
                                              delta=r.delta, gamma=r.gamma, vega=r.vega, theta=r.theta))
        snap = types.SimpleNamespace(spot=24000.0, forward=24050.0)
        cand = _evaluate([Leg(l["strike"], l["opt_type"], l["action"]) for l in _FLY], rows, snap, "fly")
        base = aggregate_greeks(_FLY, self.rows)
        assert cand.net_vega == pytest.approx(base["vega"])
        assert cand.net_theta == pytest.approx(base["theta"])
        assert cand.net_credit == pytest.approx(10 + 10 - 11 - 11)


# ── 5. time to expiry ──────────────────────────────────────────────────────────

class TestTimeToExpiry:

    def test_close_of_day_equals_legacy_dte_effective(self):
        from backend.feed.calendar import dte_effective
        ww = get_settings().quant.weekend_weight
        legacy = dte_effective(dt.date(2026, 11, 9), dt.date(2026, 11, 17), ww)
        assert time_to_expiry("2026-11-09T15:30:00+05:30", "2026-11-17") == pytest.approx(legacy)
        assert time_to_expiry("2026-11-09T15:40:00+05:30", "2026-11-17") == pytest.approx(legacy)
        assert time_to_expiry(dt.date(2026, 11, 9), "2026-11-17") == pytest.approx(legacy)
        assert time_to_expiry("2026-11-09T09:20:00+05:30", "2026-11-17", intraday=False) == pytest.approx(legacy)

    def test_morning_snapshot_counts_the_remaining_session(self):
        close = time_to_expiry("2026-11-16T15:30:00+05:30", "2026-11-17")   # Mon close, Tue expiry
        morning = time_to_expiry("2026-11-16T09:20:00+05:30", "2026-11-17")
        assert close == pytest.approx(1 / 252)
        # 09:20 → 370 of 375 session minutes left
        assert morning == pytest.approx((1 + 370 / 375) / 252)
        assert time_to_expiry("2026-11-16T09:00:00+05:30", "2026-11-17") == pytest.approx(2 / 252)

    def test_expiry_day_is_positive_until_the_close(self):
        assert time_to_expiry("2026-11-17T09:20:00+05:30", "2026-11-17") > 0
        assert time_to_expiry("2026-11-17T15:30:00+05:30", "2026-11-17") == 0.0
        assert time_to_expiry("2026-11-18T10:00:00+05:30", "2026-11-17") == 0.0

    def test_calendar_convention(self):
        assert time_to_expiry(dt.date(2026, 11, 9), dt.date(2026, 11, 29),
                              convention=T_CALENDAR) == pytest.approx(20 / 365)
        t = time_to_expiry("2026-11-09T13:55:00+05:30", "2026-11-17", convention=T_CALENDAR)
        assert t == pytest.approx((8 * 86400 + 95 * 60) / (365 * 86400))
        with pytest.raises(ValueError):
            time_to_expiry(dt.date(2026, 11, 9), dt.date(2026, 11, 29), convention="act360")

    def test_main_stamps_dte_eff_with_the_engine(self):
        import inspect
        from backend import main
        src = inspect.getsource(main._stamp_and_persist)
        assert "pricing.time_to_expiry(" in src
        assert "dte_effective(" not in src


# ── 6. forward and solver bounds ───────────────────────────────────────────────

class TestForwardAndSolver:

    def _chain(self, F, T, sig=0.15, strikes=None):
        strikes = strikes or [F - 200, F - 100, F, F + 100, F + 200]
        ce = {K: float(kernel.call_price(F, K, T, R, sig)) for K in strikes}
        pe = {K: float(kernel.put_price(F, K, T, R, sig)) for K in strikes}
        return strikes, ce, pe

    def test_parity_recovers_forward(self):
        F, T = 24103.4, 20 / 252
        strikes, ce, pe = self._chain(F, T)
        res = forward(strikes, ce, pe, T=T, r=R, q=0.013, spot=24000.0)
        assert res.source == "parity" and res.n_pairs >= 2
        assert res.forward == pytest.approx(F, rel=1e-6)

    def test_single_pair_falls_back_to_carry_not_spot(self):
        T, spot = 20 / 252, 24000.0
        strikes, ce, pe = self._chain(24100.0, T)
        ce = {k: (v if k == 24100.0 else None) for k, v in ce.items()}
        res = forward(strikes, ce, pe, T=T, r=R, q=0.013, spot=spot)
        assert res.source == "carry" and res.n_pairs == 1
        assert res.forward == pytest.approx(carry_forward(spot, T, R, 0.013))
        assert res.forward != spot
        # without q the legacy raw-spot fallback remains
        res2 = forward(strikes, ce, pe, T=T, r=R, spot=spot)
        assert res2.source == "spot" and res2.forward == spot

    def test_no_quotes_no_spot(self):
        assert forward([], {}, {}, T=0.05, r=R).forward is None

    def test_solver_bounds_from_config_are_live(self):
        F, K, T = 24000.0, 24000.0, 20 / 252
        mid = float(kernel.call_price(F, K, T, R, 0.20))
        assert implied_vol(F, K, T, R, mid, "CE") == pytest.approx(0.20, abs=1e-5)
        assert implied_vol(F, K, T, R, mid, "CE", hi=0.10) is None      # root outside [lo, hi]
        ivs = implied_vols(F, [K], T, R, {(K, "CE"): mid, (K, "PE"): None}, hi=0.10)
        assert ivs[(K, "CE")] is None
        ivs = implied_vols(F, [K], T, R, {(K, "CE"): mid, (K, "PE"): None})
        assert ivs[(K, "CE")] == pytest.approx(0.20, abs=1e-5)

    def test_rate_comes_from_settings(self):
        assert pricing.default_rate() == get_settings().quant.r
        assert pricing.resolve_rate(None) == get_settings().quant.r
        assert pricing.resolve_rate(0.07) == 0.07


# ── 7. consumers ───────────────────────────────────────────────────────────────

class TestPipeline:

    def test_pipeline_stores_engine_units(self):
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from backend.db.models import Base, ChainSnapshot, ChainRow
        from backend.quant.pipeline import compute_quant_for_snapshot

        eng = create_engine("sqlite://")
        Base.metadata.create_all(eng)
        S = sessionmaker(bind=eng)
        spot, T = 24000.0, 0.0486
        F_true = carry_forward(spot, T, R, 0.013)
        strikes = [spot + 50 * i for i in range(-20, 21)]
        with S() as s:
            snap = ChainSnapshot(ts_utc="2026-11-09T08:25:00", ts_ist="2026-11-09T13:55:00+05:30",
                                 symbol="NIFTY", expiry="2026-11-25", spot=spot, india_vix=16.0,
                                 r=R, dte_cal=16.0, dte_eff=T, source="t", status="ok")
            s.add(snap); s.flush()
            for K in strikes:
                for ot in ("CE", "PE"):
                    px = max(float(kernel.price(F_true, K, T, R, 0.16, ot)), 0.05)
                    s.add(ChainRow(snapshot_id=snap.id, strike=K, opt_type=ot,
                                   bid=px * 0.99, ask=px * 1.01, mid=px, ltp=px))
            s.flush()
            compute_quant_for_snapshot(snap.id, s)        # r / q / bounds from config
            assert snap.forward == pytest.approx(F_true, rel=1e-5)
            row = s.query(ChainRow).filter(ChainRow.snapshot_id == snap.id,
                                           ChainRow.strike == spot, ChainRow.opt_type == "CE").one()
            assert row.iv_own == pytest.approx(0.16, abs=1e-4)
            ref = price_option(snap.forward, spot, T, R, row.iv_own, "CE")
            assert row.delta == pytest.approx(ref.delta)
            assert row.gamma == pytest.approx(ref.gamma)
            assert row.vega == pytest.approx(ref.vega_per_volpt)     # per vol point
            assert row.theta == pytest.approx(ref.theta_per_day)     # per trading day
            assert 15 < row.vega < 40


class TestBacktest:

    def test_backtest_prices_on_the_calendar_clock(self):
        from backend.quant import backtest as BT
        cfg = BT.BacktestConfig()
        assert cfg.r == get_settings().quant.r and cfg.q == get_settings().quant.q
        assert BT._T_CONVENTION == T_CALENDAR
        d0, d1 = dt.date(2026, 1, 6), dt.date(2026, 1, 27)
        assert time_to_expiry(d0, d1, convention=T_CALENDAR) == pytest.approx(21 / 365)

    def test_backtest_helpers_are_engine_prices(self):
        from backend.quant import backtest as BT
        T = 21 / 365
        credit = BT._bs_iron_fly_credit(24000, 24000, 25450, 22600, T, R, 0.013, 0.167)
        F = carry_forward(24000.0, T, R, 0.013)
        ref = price_legs(_FLY[:0] + [
            {"strike": 24000, "opt_type": "CE", "action": "sell"},
            {"strike": 24000, "opt_type": "PE", "action": "sell"},
            {"strike": 25450, "opt_type": "CE", "action": "buy"},
            {"strike": 22600, "opt_type": "PE", "action": "buy"},
        ], F=F, T=T, r=R, sigma=0.167, t_convention=T_CALENDAR).net_premium
        assert credit == pytest.approx(ref)
        condor = BT._bs_iron_condor_credit(24000, 24500, 23500, 25000, 23000, T, R, 0.013, 0.167)
        assert 0 < condor < credit
        assert BT._bs_current_value("iron_condor", 24000, 0, 24500, 23500, 25000, 23000,
                                    T, R, 0.013, 0.167) == pytest.approx(condor)


class TestPositionsLive:
    """The /live model fallback prices the ACTUAL legs (audit bug: an iron
    condor was valued as an iron fly at one short strike)."""

    _CONDOR = [
        {"strike": 24500, "opt_type": "CE", "direction": "sell", "entry_price": 40.0},
        {"strike": 23500, "opt_type": "PE", "direction": "sell", "entry_price": 45.0},
        {"strike": 25000, "opt_type": "CE", "direction": "buy",  "entry_price": 12.0},
        {"strike": 23000, "opt_type": "PE", "direction": "buy",  "entry_price": 13.0},
    ]

    def test_model_value_legs_is_the_condor_not_a_fly(self):
        from backend.api.routes.positions import _model_value_legs, _bs_iron_fly_value
        T, sig = 10 / 365, 0.167
        condor = _model_value_legs(self._CONDOR, 24000.0, T, R, 0.013, sig)
        fly = _bs_iron_fly_value(24000.0, 24000, 25000, 23000, T, R, 0.013, sig)
        F = carry_forward(24000.0, T, R, 0.013)
        ref = price_legs(self._CONDOR, F=F, T=T, r=R, sigma=sig, t_convention=T_CALENDAR).net_premium
        assert condor == pytest.approx(ref)
        assert condor < 0.5 * fly          # 134.7 vs 490.6 at the audit's inputs
        assert fly == pytest.approx(price_legs(
            [{"strike": 24000, "opt_type": "CE", "direction": "sell"},
             {"strike": 24000, "opt_type": "PE", "direction": "sell"},
             {"strike": 25000, "opt_type": "CE", "direction": "buy"},
             {"strike": 23000, "opt_type": "PE", "direction": "buy"}],
            F=F, T=T, r=R, sigma=sig, t_convention=T_CALENDAR).net_premium)
        # expired → intrinsic only
        assert _model_value_legs(self._CONDOR, 24000.0, 0.0, R, 0.013, sig) == 0.0
        assert _model_value_legs(self._CONDOR, 24800.0, 0.0, R, 0.013, sig) == 300.0

    def test_live_route_carries_pricing_block_and_condor_breakevens(self, tmp_path, monkeypatch):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from backend.db.models import Base, Position
        from backend.db.session import get_db
        from backend.api.routes import positions as positions_routes
        import backend.feed as feed_mod

        monkeypatch.setattr(feed_mod, "get_active_feed", lambda: None)
        eng = create_engine(f"sqlite:///{tmp_path / 'live.db'}", connect_args={"check_same_thread": False})
        Base.metadata.create_all(eng)
        S = sessionmaker(bind=eng)
        expiry = (dt.date.today() + dt.timedelta(days=10)).isoformat()
        with S() as s:
            pos = Position(strategy="iron_condor", symbol="NIFTY", expiry=expiry, status="paper",
                           opened_ist=dt.datetime.now().isoformat(), legs_json=json.dumps(self._CONDOR),
                           n_lots=1, entry_credit=60.0, entry_spot=24000.0, max_loss_pts=440.0,
                           entry_date=dt.date.today().isoformat())
            s.add(pos); s.commit(); pid = pos.id

        app = FastAPI()
        app.include_router(positions_routes.router, prefix="/api")

        def override():
            with S() as s:
                yield s
        app.dependency_overrides[get_db] = override
        with TestClient(app) as c:
            body = c.get(f"/api/positions/{pid}/live").json()
        assert body["mark_source"].startswith("bs_estimate")
        assert body["pricing"]["model"] == "black76"
        assert body["pricing"]["t_convention"] == T_CALENDAR
        assert body["pricing"]["iv_source"].startswith("india_vix")
        assert body["pricing"]["conventions_ref"] == CONVENTIONS["definitions_ref"]
        assert "as_of" in body["pricing"]
        # breakevens are the condor's (short strikes ± credit), not atm ± credit
        assert body["be_upper"] == pytest.approx(24560.0)
        assert body["be_lower"] == pytest.approx(23440.0)
        # and the value is a condor's, far below a fly's at the same inputs
        assert 0 < body["current_value"] < 300


# ── 8. definitions / API ──────────────────────────────────────────────────────

class TestDefinitions:

    def test_registry_has_pricing_entries(self):
        from backend.quant.definitions import REGISTRY
        for n in ("pricing_model", "pricing_price", "pricing_delta", "pricing_gamma", "pricing_vega",
                  "pricing_theta", "pricing_rho", "pricing_T", "pricing_forward", "pricing_rate",
                  "pricing_iv"):
            assert n in REGISTRY, n
        assert "vol point" in REGISTRY["pricing_vega"].units
        assert "252" in REGISTRY["pricing_theta"].notes and "365" in REGISTRY["pricing_theta"].notes
        assert "pricing.time_to_expiry" in REGISTRY["dte_eff"].source_module

    def test_api_definitions_serves_them(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from backend.api.routes import features as features_routes
        app = FastAPI()
        app.include_router(features_routes.router, prefix="/api")
        with TestClient(app) as c:
            body = c.get("/api/definitions").json()
        assert "pricing_vega" in body["metrics"]
        assert body["metrics"]["pricing_T"]["source_module"] == "backend.quant.pricing.time_to_expiry"

    def test_pricing_meta_block(self):
        snap = types.SimpleNamespace(ts_ist="2026-11-09T13:55:00+05:30", dte_eff=0.026, r=R, forward=24100.0)
        m = pricing.snapshot_pricing_meta(snap)
        assert m["model"] == "black76" and m["as_of"] == snap.ts_ist
        assert m["t_convention"] == T_TRADING_WEIGHTED and m["T_years"] == 0.026
        assert m["forward"] == 24100.0 and m["r"] == R
        assert m["iv_source"].startswith("chain_row.iv_own")

    def test_no_other_module_calls_the_kernel(self):
        """Exactly one implementation: only pricing.py and iv_solver.py (the
        root-finder inside the engine) import black76."""
        import pathlib, re
        root = pathlib.Path(__file__).resolve().parent.parent / "backend"
        offenders = []
        for p in root.rglob("*.py"):
            if p.name in ("black76.py", "pricing.py", "iv_solver.py"):
                continue
            if re.search(r"^\s*(from|import)\s+.*black76|call_price\(|put_price\(", p.read_text(), re.M):
                offenders.append(str(p.relative_to(root)))
        assert offenders == [], offenders
