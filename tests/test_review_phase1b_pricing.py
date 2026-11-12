"""
Review of Phase 1b / Phase 1 part 1 (cdc54dc..5ecbe47), deployed unreviewed.

Pins the defects found and fixed on 2026-11-12:
  * pricing.time_to_expiry: a bare ISO date STRING means the close of that
    day, exactly like a dt.date (it used to be read as 00:00 = one extra
    session of T);
  * pricing.price: σ ≤ 0 with T > 0 returns the DISCOUNTED intrinsic (the
    σ → 0 limit of Black-76), not the undiscounted one; non-finite inputs
    raise instead of returning NaN;
  * pricing.price_many: σ ≤ 0 elements get the same limit (not NaN); T ≤ 0
    d1/d2 are ±inf like price();
  * pricing.price_legs: a NaN σ is a missing leg, not a NaN net;
  * pricing.validate_greeks_fd: the σ bump never crosses zero;
  * contracts.spec_for: before the first dated record, a field some record
    revises (NIFTY expiry_weekday) refuses instead of returning today's value;
  * contracts rounding helpers: no binary-float misrounding of ticks;
  * main._expiry_day_snapshot / _eod_job never raise.
"""
from __future__ import annotations

import datetime as dt
import math

import numpy as np
import pytest

from backend.quant import contracts, pricing
from backend.quant.contracts import (
    ContractSpecError, ceil_to_strike, expiry_weekday_for, floor_to_strike,
    round_to_strike, round_to_tick, spec_for,
)
from backend.quant.pricing import (
    T_CALENDAR, T_TRADING_WEIGHTED, PricingInputs, price, price_legs, price_many,
    time_to_expiry, validate_greeks_fd,
)

R = 0.065


# ── time to expiry ─────────────────────────────────────────────────────────────

class TestBareDateString:

    @pytest.mark.parametrize("conv", [T_TRADING_WEIGHTED, T_CALENDAR])
    def test_bare_date_string_equals_date_object(self, conv):
        exp = dt.date(2026, 11, 17)
        a = time_to_expiry("2026-11-12", exp, convention=conv, weekend_weight=0.45)
        b = time_to_expiry(dt.date(2026, 11, 12), exp, convention=conv, weekend_weight=0.45)
        c = time_to_expiry(dt.datetime(2026, 11, 12, 15, 30), exp, convention=conv, weekend_weight=0.45)
        assert a == pytest.approx(b, abs=1e-15) == pytest.approx(c, abs=1e-15)

    def test_full_timestamp_string_keeps_its_intraday_part(self):
        exp = dt.date(2026, 11, 17)
        t_open = time_to_expiry("2026-11-12T09:15:00+05:30", exp, weekend_weight=0.45)
        t_close = time_to_expiry("2026-11-12", exp, weekend_weight=0.45)
        assert t_open - t_close == pytest.approx(1.0 / 252.0, abs=1e-12)

    def test_expiry_day_after_settlement_is_zero(self):
        exp = dt.date(2026, 11, 17)
        assert time_to_expiry(dt.datetime(2026, 11, 17, 15, 31), exp) == 0.0
        assert time_to_expiry("2026-11-17", exp) == 0.0
        assert time_to_expiry(dt.datetime(2026, 11, 17, 15, 0), exp, weekend_weight=0.45) == \
            pytest.approx((30 * 60) / (375 * 60) / 252.0)


# ── single option edge cases ───────────────────────────────────────────────────

class TestDegenerateVol:

    @pytest.mark.parametrize("ot,F,K", [("CE", 24300.0, 24000.0), ("PE", 23700.0, 24000.0),
                                        ("CE", 23700.0, 24000.0), ("PE", 24300.0, 24000.0)])
    def test_zero_vol_is_the_discounted_intrinsic(self, ot, F, K):
        T = 20 / 252
        res = price(PricingInputs(F, K, T, R, 0.0, ot))
        df = math.exp(-R * T)
        intr = max(F - K, 0.0) if ot == "CE" else max(K - F, 0.0)
        assert res.price == pytest.approx(df * intr, rel=1e-12)
        # continuity with the kernel at a tiny positive σ
        tiny = price(PricingInputs(F, K, T, R, 1e-6, ot))
        assert res.price == pytest.approx(tiny.price, abs=1e-6)
        assert res.delta == pytest.approx(tiny.delta, abs=1e-6)
        assert res.theta_per_year == pytest.approx(tiny.theta_per_year, abs=1e-4)
        assert res.rho == pytest.approx(-T * res.price)
        assert res.gamma == 0.0 and res.vega_per_volpt == 0.0

    def test_expired_is_still_undiscounted_intrinsic(self):
        res = price(PricingInputs(24300.0, 24000.0, 0.0, R, 0.2, "CE"))
        assert res.price == 300.0 and res.delta == 1.0 and res.theta_per_day == 0.0

    @pytest.mark.parametrize("field", ["F", "K", "T_years", "r", "sigma"])
    def test_non_finite_input_raises(self, field):
        base = dict(F=24000.0, K=24000.0, T_years=0.05, r=R, sigma=0.15, opt_type="CE")
        base[field] = float("nan")
        with pytest.raises(ValueError, match="non-finite"):
            price(PricingInputs(**base))

    def test_negative_or_zero_forward_raises(self):
        for F in (0.0, -1.0):
            with pytest.raises(ValueError):
                price(PricingInputs(F, 24000.0, 0.05, R, 0.15, "CE"))


class TestPriceManyEdges:

    def test_zero_vol_elements_match_price(self):
        F, T = 24000.0, 0.05
        Ks = [23500.0, 24000.0, 24500.0]
        sig = [0.15, 0.0, -0.1]
        with np.errstate(all="raise"):
            out = price_many(F, Ks, T, R, sig, "CE")
        for i, (k, s) in enumerate(zip(Ks, sig)):
            p = price(PricingInputs(F, k, T, R, s, "CE"))
            assert out["price"][i] == pytest.approx(p.price, rel=1e-12, abs=1e-12)
            assert out["delta"][i] == pytest.approx(p.delta, rel=1e-12, abs=1e-12)
            assert out["theta"][i] == pytest.approx(p.theta_per_day, rel=1e-9, abs=1e-12)
            assert np.isfinite(out["price"][i])

    def test_expired_d1_matches_price(self):
        out = price_many(24000.0, [23000.0, 25000.0], 0.0, R, 0.2, "PE")
        assert out["d1"][0] == math.inf and out["d1"][1] == -math.inf
        assert list(out["price"]) == [0.0, 1000.0]

    def test_bad_forward_raises(self):
        with pytest.raises(ValueError):
            price_many(float("nan"), [24000.0], 0.05, R, 0.15, "CE")


class TestLegsAndFD:

    def test_nan_sigma_leg_is_missing_not_nan(self):
        legs = [{"strike": 24000.0, "opt_type": "CE", "action": "sell"},
                {"strike": 24200.0, "opt_type": "CE", "action": "buy"}]
        lp = price_legs(legs, F=24000.0, T=0.05, r=R,
                        sigma=lambda k, ot: float("nan") if k == 24200.0 else 0.15)
        assert lp.all_priced is False and lp.legs[1].missing
        assert math.isfinite(lp.net_premium) and math.isfinite(lp.net_vega)

    def test_fd_sigma_bump_never_crosses_zero(self):
        inp = PricingInputs(24000.0, 24000.0, 0.05, R, 6e-5, "CE")
        rep = validate_greeks_fd(inp)
        assert rep["vega_per_volpt"]["rel_err"] < 1e-3, rep["vega_per_volpt"]

    def test_fd_at_zero_sigma_skips_vega_instead_of_dividing_by_zero(self):
        # integrator review: min(1e-4, σ/2) is 0 at σ = 0 -> ZeroDivisionError
        inp = PricingInputs(24000.0, 23000.0, 0.05, R, 0.0, "CE")
        rep = validate_greeks_fd(inp)
        assert "vega_per_volpt" not in rep
        for g in ("delta", "gamma", "theta_per_day", "rho", "max"):
            assert g in rep
        assert rep["delta"]["abs_err"] < 1e-6

    def test_fd_at_zero_T_skips_theta(self):
        inp = PricingInputs(24000.0, 23000.0, 0.0, R, 0.15, "CE")
        rep = validate_greeks_fd(inp)
        assert "theta_per_day" not in rep and "max" in rep


# ── contracts ─────────────────────────────────────────────────────────────────

class TestContractsPreCoverage:

    def test_revised_field_refuses_before_the_first_record(self):
        # real config: Thursday era starts 2021-01-01, symbol level says tuesday
        spec = spec_for("NIFTY", "2020-06-01")
        assert spec.covered is False
        assert spec.expiry_weekday is None
        with pytest.raises(ContractSpecError, match="not on file for 2020-06-01"):
            expiry_weekday_for("NIFTY", "2020-06-01")
        # never-revised facts still apply to any date
        assert spec.settlement_time == dt.time(15, 30)
        assert spec.multiplier == 1.0

    def test_covered_dates_unchanged(self):
        assert expiry_weekday_for("NIFTY", "2021-06-01") == 3
        assert expiry_weekday_for("NIFTY", "2025-08-29") == 3
        assert expiry_weekday_for("NIFTY", "2025-09-01") == 1
        assert expiry_weekday_for("NIFTY", "2026-11-12") == 1


class TestGridRounding:

    def test_tick_rounding_is_not_fooled_by_binary_floats(self):
        assert round_to_tick(1.025, 0.05) == 1.05            # 1.025/0.05 = 20.4999999…
        assert round_to_tick(0.15, 0.05) == 0.15             # not 0.15000000000000002
        assert round_to_tick(123.456, 0.05) == 123.45
        assert floor_to_strike(0.15, 0.05) == 0.15
        assert ceil_to_strike(0.15, 0.05) == 0.15

    def test_strike_rounding_unchanged(self):
        assert round_to_strike(24025, 50) == 24050.0
        assert round_to_strike(24024.99, 50) == 24000.0
        assert floor_to_strike(24049.99, 50) == 24000.0
        assert ceil_to_strike(24000.01, 50) == 24050.0
        assert ceil_to_strike(24000.0, 50) == 24000.0


# ── scheduler jobs never raise ────────────────────────────────────────────────

class TestJobsNeverRaise:

    def test_expiry_day_snapshot_swallows_spec_errors(self, monkeypatch):
        import backend.main as m

        def boom(*a, **k):
            raise ContractSpecError("expiry_weekday not on file")
        monkeypatch.setattr(m, "_is_expiry_day", boom)
        assert m._expiry_day_snapshot("NIFTY") is None

    def test_eod_job_swallows_ohlc_errors(self, monkeypatch):
        import backend.main as m
        monkeypatch.setattr(m, "refresh_all_chains", lambda *a, **k: [])

        def boom(*a, **k):
            raise RuntimeError("db locked")
        monkeypatch.setattr(m, "refresh_daily_ohlc", boom)
        assert m._eod_job() is None
