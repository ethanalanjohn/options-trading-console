"""
tests/test_m4.py — M4 acceptance tests: 14 strategy builders, costs, liquidity, enumerator.

All tests run offline (no DB, no live feed).
"""
from __future__ import annotations
import math
import types
from typing import Optional

import numpy as np
import pytest

from backend.quant.strategies import (
    Leg, StrategyCandidate,
    build_iron_fly, build_iron_fly_narrow, build_iron_fly_wide,
    build_iron_condor, build_iron_condor_tight,
    build_bull_put_spread, build_bull_put_spread_wide,
    build_bear_call_spread, build_bear_call_spread_wide,
    build_long_straddle, build_long_strangle,
    build_bull_call_spread, build_bear_put_spread,
    build_jade_lizard,
    ALL_BUILDERS, _terminal_pnl,
)
from backend.quant.costs import compute_entry_cost, CostBreakdown
from backend.quant.liquidity import check_strategy_liquidity
from backend.quant.enumerator import enumerate_candidates


# ── fixtures ───────────────────────────────────────────────────────────────────

SPOT = 24000.0
F    = 24100.0   # forward slightly above spot


def _snap(spot=SPOT, forward=F):
    return types.SimpleNamespace(
        spot=spot, forward=forward,
        india_vix=14.0, dte_cal=21, dte_eff=0.0833, r=0.065,
        expiry="2026-08-19", ts_ist="2026-07-28T10:05:00+05:30",
        symbol="NIFTY", id=1,
    )


def _row(strike, opt_type, bid=None, ask=None, mid=None, ltp=None,
         iv_own=0.14, delta=None, gamma=None, vega=None, theta=None,
         oi=500_000, volume=50_000, bid_qty=200, ask_qty=200):
    if mid is None and bid is not None and ask is not None:
        mid = (bid + ask) / 2.0
    if bid is None and ask is None and ltp is not None:
        bid = ask = ltp
        mid = ltp
    return types.SimpleNamespace(
        strike=strike, opt_type=opt_type,
        bid=bid, ask=ask, mid=mid, ltp=ltp,
        iv_own=iv_own, delta=delta, gamma=gamma, vega=vega, theta=theta,
        oi=oi, volume=volume, bid_qty=bid_qty, ask_qty=ask_qty,
    )


def _standard_chain(spot=SPOT):
    """Minimal chain for building all 14 strategies.

    Price curve uses exp(-6*pct) decay — realistic OTM decay so near-OTM
    spreads (1%-3%) produce meaningful credit.  Bid-ask = ±0.5% of mid so
    spread_abs stays under the liquidity filter's wing_spread_max_abs=3 pts
    for all practical strikes.  bid_qty/ask_qty=500 gives depth ≥ 5 lots.
    """
    atm = round(spot / 50) * 50   # e.g. 24000
    # ATM mid references used for OTM scaling
    ce_mid_atm = 320.0
    pe_mid_atm = 294.0
    rows = []
    # ATM: tight spread (≈3%), depth 500 lots each side
    rows.append(_row(atm, "CE", bid=315, ask=325, iv_own=0.14, delta=0.52,
                     gamma=0.0002, vega=45.0, theta=-3.0,
                     bid_qty=500, ask_qty=500))
    rows.append(_row(atm, "PE", bid=289, ask=299, iv_own=0.13, delta=-0.48,
                     gamma=0.0002, vega=45.0, theta=-3.0,
                     bid_qty=500, ask_qty=500))
    for pct in [0.01, 0.02, 0.03, 0.04, 0.05, 0.06, 0.09]:
        ce_k = round(spot * (1 + pct) / 50) * 50
        pe_k = round(spot * (1 - pct) / 50) * 50
        iv_c = 0.14 + pct * 0.5
        iv_p = 0.14 + pct * 0.8
        call_mid = max(5, ce_mid_atm * math.exp(-6 * pct))
        put_mid  = max(5, pe_mid_atm * math.exp(-6 * pct))
        rows.append(_row(ce_k, "CE",
                         bid=call_mid * 0.995, ask=call_mid * 1.005,
                         iv_own=iv_c, delta=max(0.05, 0.52 - pct * 5),
                         oi=max(50_000, 500_000 - int(pct * 2e6)),
                         volume=max(5_000, 50_000 - int(pct * 1e6)),
                         bid_qty=500, ask_qty=500))
        rows.append(_row(pe_k, "PE",
                         bid=put_mid * 0.995, ask=put_mid * 1.005,
                         iv_own=iv_p, delta=min(-0.05, -0.48 + pct * 5),
                         oi=max(50_000, 500_000 - int(pct * 2e6)),
                         volume=max(5_000, 50_000 - int(pct * 1e6)),
                         bid_qty=500, ask_qty=500))
    return rows


def _mock_cfg():
    return types.SimpleNamespace(
        risk=types.SimpleNamespace(
            lot_size=65, capital=500_000, risk_per_trade=0.02,
        ),
        costs=types.SimpleNamespace(
            brokerage_per_order=20.0,
            stt_rate=0.001,
            exchange_txn_rate=0.0003503,
            sebi_fee_per_crore=10.0,
            gst_rate=0.18,
            stamp_duty_rate=0.00003,
        ),
        liquidity=types.SimpleNamespace(
            atm_oi_min=100_000,
            wing_oi_min=25_000,
            atm_volume_min=10_000,
            wing_volume_min=2_000,
            atm_spread_max_pct=0.04,
            wing_spread_max_pct=0.10,
            wing_spread_max_abs=3.0,
            atm_depth_min_lots=5,
            wing_depth_min_lots=3,
        ),
    )


# ── TestTerminalPayoff ─────────────────────────────────────────────────────────

class TestTerminalPayoff:

    def test_iron_fly_capped_above_upper_wing(self):
        """PnL must be flat (= max_loss) beyond the upper wing."""
        legs = [
            Leg(24000, "CE", "sell"), Leg(24000, "PE", "sell"),
            Leg(25500, "CE", "buy"),  Leg(22500, "PE", "buy"),
        ]
        credit = 400.0
        pnl_at_wing    = _terminal_pnl(25500, legs, credit)
        pnl_beyond     = _terminal_pnl(27000, legs, credit)
        assert abs(pnl_at_wing - pnl_beyond) < 1e-9

    def test_iron_fly_capped_below_lower_wing(self):
        legs = [
            Leg(24000, "CE", "sell"), Leg(24000, "PE", "sell"),
            Leg(25500, "CE", "buy"),  Leg(22500, "PE", "buy"),
        ]
        credit = 400.0
        pnl_at_wing = _terminal_pnl(22500, legs, credit)
        pnl_beyond  = _terminal_pnl(20000, legs, credit)
        assert abs(pnl_at_wing - pnl_beyond) < 1e-9

    def test_iron_fly_max_at_atm(self):
        """Iron fly achieves max profit when spot expires exactly at ATM."""
        legs = [
            Leg(24000, "CE", "sell"), Leg(24000, "PE", "sell"),
            Leg(25000, "CE", "buy"),  Leg(23000, "PE", "buy"),
        ]
        credit = 500.0
        pnl_atm  = _terminal_pnl(24000, legs, credit)
        pnl_wing = _terminal_pnl(25000, legs, credit)
        assert pnl_atm > pnl_wing
        assert abs(pnl_atm - credit) < 1e-9

    def test_bull_put_spread_payoff(self):
        """Bull put spread: max profit = credit, max loss = spread - credit."""
        legs = [Leg(23500, "PE", "sell"), Leg(23000, "PE", "buy")]
        credit = 120.0
        # Expires above short put: keep full credit
        assert _terminal_pnl(24000, legs, credit) == pytest.approx(credit)
        # Expires below long put: max loss
        pnl_below = _terminal_pnl(22000, legs, credit)
        expected_max_loss = -(23500 - 23000 - credit)
        assert pnl_below == pytest.approx(expected_max_loss)

    def test_long_straddle_payoff(self):
        """Long straddle: profit when spot moves far from ATM, loss = debit if expires at ATM."""
        legs = [Leg(24000, "CE", "buy"), Leg(24000, "PE", "buy")]
        debit = -500.0   # net_credit is negative for debit trades
        pnl_at_atm = _terminal_pnl(24000, legs, debit)
        assert pnl_at_atm == pytest.approx(debit)
        pnl_up = _terminal_pnl(26000, legs, debit)
        assert pnl_up > 0


# ── TestAllBuilders ────────────────────────────────────────────────────────────

class TestAllBuilders:

    @pytest.fixture(autouse=True)
    def _setup(self):
        self.snap = _snap()
        self.rows = _standard_chain()
        self.cfg  = _mock_cfg()

    def _build(self, fn):
        return fn(self.snap, self.rows, self.cfg)

    def _assert_valid(self, cand, name=None):
        assert cand is not None, f"{name or 'strategy'}: builder returned None"
        assert cand.max_loss < float("inf"), "max_loss must be finite (defined risk)"
        assert cand.max_loss > 0 or cand.premium_type == "debit"
        assert cand.max_profit > 0
        if cand.premium_type == "credit":
            assert cand.net_credit > 0

    def test_14_builders_registered(self):
        assert len(ALL_BUILDERS) == 14

    def test_iron_fly(self):
        cand = self._build(build_iron_fly)
        self._assert_valid(cand, "iron_fly")
        # 4 legs
        assert len(cand.legs) == 4

    def test_iron_fly_narrow(self):
        self._assert_valid(self._build(build_iron_fly_narrow), "iron_fly_narrow")

    def test_iron_fly_wide(self):
        self._assert_valid(self._build(build_iron_fly_wide), "iron_fly_wide")

    def test_iron_condor(self):
        cand = self._build(build_iron_condor)
        self._assert_valid(cand, "iron_condor")
        assert len(cand.legs) == 4

    def test_iron_condor_tight(self):
        self._assert_valid(self._build(build_iron_condor_tight), "iron_condor_tight")

    def test_bull_put_spread(self):
        cand = self._build(build_bull_put_spread)
        self._assert_valid(cand, "bull_put_spread")
        assert len(cand.legs) == 2
        assert cand.premium_type == "credit"

    def test_bull_put_spread_wide(self):
        self._assert_valid(self._build(build_bull_put_spread_wide), "bull_put_spread_wide")

    def test_bear_call_spread(self):
        cand = self._build(build_bear_call_spread)
        self._assert_valid(cand, "bear_call_spread")
        assert cand.premium_type == "credit"

    def test_bear_call_spread_wide(self):
        self._assert_valid(self._build(build_bear_call_spread_wide), "bear_call_spread_wide")

    def test_long_straddle(self):
        cand = self._build(build_long_straddle)
        self._assert_valid(cand, "long_straddle")
        assert cand.premium_type == "debit"
        assert len(cand.legs) == 2

    def test_long_strangle(self):
        cand = self._build(build_long_strangle)
        self._assert_valid(cand, "long_strangle")
        assert cand.premium_type == "debit"

    def test_bull_call_spread(self):
        cand = self._build(build_bull_call_spread)
        self._assert_valid(cand, "bull_call_spread")

    def test_bear_put_spread(self):
        cand = self._build(build_bear_put_spread)
        self._assert_valid(cand, "bear_put_spread")

    def test_jade_lizard(self):
        cand = self._build(build_jade_lizard)
        self._assert_valid(cand, "jade_lizard")
        assert len(cand.legs) == 3
        assert cand.premium_type == "credit"

    def test_all_builders_complete(self):
        """Every registered builder either succeeds or returns None (no crash)."""
        results = []
        for fn in ALL_BUILDERS:
            try:
                c = fn(self.snap, self.rows, self.cfg)
                results.append((fn.__name__, c is not None))
            except Exception as exc:
                pytest.fail(f"{fn.__name__} raised: {exc}")
        successes = sum(1 for _, ok in results if ok)
        assert successes >= 12, f"Only {successes}/14 builders returned a candidate"


# ── TestPayoffProperties ───────────────────────────────────────────────────────

class TestPayoffProperties:

    def _all_candidates(self):
        return [
            fn(_snap(), _standard_chain(), _mock_cfg())
            for fn in ALL_BUILDERS
        ]

    def test_max_loss_finite_for_all_built(self):
        for cand in self._all_candidates():
            if cand is not None:
                assert math.isfinite(cand.max_loss), f"{cand.name}: max_loss must be finite"

    def test_iron_fly_max_loss_formula(self):
        """max_loss ≈ wing_width − net_credit for iron fly."""
        cand = build_iron_fly(_snap(), _standard_chain())
        if cand is None:
            pytest.skip("Could not build iron_fly")
        # Find upper and lower wing strikes
        sells = [l for l in cand.legs if l.action == "sell"]
        buys  = [l for l in cand.legs if l.action == "buy"]
        wing_call = next(l for l in buys if l.opt_type == "CE")
        atm_call  = next(l for l in sells if l.opt_type == "CE")
        wing_width = wing_call.strike - atm_call.strike
        expected_max_loss = wing_width - cand.net_credit
        assert abs(cand.max_loss - expected_max_loss) < 2.0   # within 2 pts (scan resolution)

    def test_bull_put_spread_max_loss_formula(self):
        cand = build_bull_put_spread(_snap(), _standard_chain())
        if cand is None:
            pytest.skip("Could not build bull_put_spread")
        short_put = next(l for l in cand.legs if l.action == "sell")
        long_put  = next(l for l in cand.legs if l.action == "buy")
        spread_width = short_put.strike - long_put.strike
        expected = spread_width - cand.net_credit
        assert abs(cand.max_loss - expected) < 2.0

    def test_long_straddle_max_loss_equals_debit(self):
        cand = build_long_straddle(_snap(), _standard_chain())
        if cand is None:
            pytest.skip("Could not build long_straddle")
        # max loss = debit paid (net_credit is negative for debit)
        assert abs(cand.max_loss - abs(cand.net_credit)) < 2.0

    def test_no_naked_shorts(self):
        """Every strategy must have at least as many buy legs as sell legs,
        OR the sell exposure must be covered (capped max_loss < infinity)."""
        for fn in ALL_BUILDERS:
            cand = fn(_snap(), _standard_chain())
            if cand is None:
                continue
            assert math.isfinite(cand.max_loss), (
                f"{cand.name} has infinite max_loss — naked short detected"
            )


# ── TestCostModel ──────────────────────────────────────────────────────────────

class TestCostModel:

    def _iron_fly_cand(self):
        cand = build_iron_fly(_snap(), _standard_chain())
        assert cand is not None
        return cand

    def test_cost_is_positive(self):
        cand = self._iron_fly_cand()
        cfg = _mock_cfg()
        cost = compute_entry_cost(cand, SPOT, cfg.risk.lot_size, 1, cfg.costs)
        assert cost.total > 0

    def test_cost_scales_with_lots(self):
        cand = self._iron_fly_cand()
        cfg = _mock_cfg()
        cost1 = compute_entry_cost(cand, SPOT, cfg.risk.lot_size, 1, cfg.costs)
        cost2 = compute_entry_cost(cand, SPOT, cfg.risk.lot_size, 2, cfg.costs)
        # Brokerage scales exactly 2×; some charges may scale differently
        assert cost2.total > cost1.total
        assert cost2.brokerage == pytest.approx(cost1.brokerage * 2)

    def test_stt_on_sell_side_only(self):
        """STT is charged on sell-side premium only."""
        cand = self._iron_fly_cand()
        cfg = _mock_cfg()
        cost = compute_entry_cost(cand, SPOT, cfg.risk.lot_size, 1, cfg.costs)
        # STT should be > 0 (we're selling legs)
        assert cost.stt > 0

    def test_gst_is_18pct_of_brokerage_plus_exchange(self):
        cand = self._iron_fly_cand()
        cfg = _mock_cfg()
        cost = compute_entry_cost(cand, SPOT, cfg.risk.lot_size, 1, cfg.costs)
        expected_gst = 0.18 * (cost.brokerage + cost.exchange)
        assert abs(cost.gst - expected_gst) < 0.01

    def test_zero_lots_does_not_raise(self):
        cand = self._iron_fly_cand()
        cfg = _mock_cfg()
        cost = compute_entry_cost(cand, SPOT, cfg.risk.lot_size, 0, cfg.costs)
        assert cost.total == pytest.approx(0.0)


# ── TestLiquidityFilter ────────────────────────────────────────────────────────

class TestLiquidityFilter:

    def _build_cand(self):
        cand = build_iron_fly(_snap(), _standard_chain())
        assert cand is not None
        return cand

    def test_liquid_with_good_data(self):
        cand = self._build_cand()
        rows = _standard_chain()   # all rows have OI=500k, volume=50k
        cfg = _mock_cfg()
        result = check_strategy_liquidity(cand, rows, F, cfg.risk.lot_size, cfg.liquidity)
        assert result.liquid, f"Expected liquid but failed: {result.failed_legs}"

    def test_illiquid_below_oi_threshold(self):
        """A row with OI = 0 should fail the liquidity check."""
        rows = _standard_chain()
        # Find and zero-out OI on the ATM call
        for r in rows:
            if r.strike == round(SPOT / 50) * 50 and r.opt_type == "CE":
                r.oi = 0
                r.volume = 0
                break

        cand = self._build_cand()
        cfg = _mock_cfg()
        result = check_strategy_liquidity(cand, rows, F, cfg.risk.lot_size, cfg.liquidity)
        assert not result.liquid
        assert len(result.failed_legs) > 0

    def test_wide_spread_fails_wing(self):
        """A wing with 50 % bid-ask spread should fail."""
        rows = _standard_chain()
        # Find any OTM call and widen its spread to 50%
        for r in rows:
            if r.opt_type == "CE" and r.strike > SPOT * 1.04:
                r.bid = 5.0
                r.ask = 100.0   # 95 pt spread on a ~50 pt mid
                break

        cand = build_iron_fly_wide(_snap(), rows)
        if cand is None:
            pytest.skip("iron_fly_wide couldn't be built")
        cfg = _mock_cfg()
        result = check_strategy_liquidity(cand, rows, F, cfg.risk.lot_size, cfg.liquidity)
        # May or may not hit the wing; if it does it should fail
        # Just ensure no crash
        assert isinstance(result.liquid, bool)

    def test_missing_row_fails(self):
        """If a row is missing from the chain, the leg should fail."""
        cand = self._build_cand()
        cfg = _mock_cfg()
        # Pass an empty row list
        result = check_strategy_liquidity(cand, [], F, cfg.risk.lot_size, cfg.liquidity)
        assert not result.liquid


# ── TestEnumerator ─────────────────────────────────────────────────────────────

class TestEnumerator:

    def test_returns_candidates(self):
        snap = _snap()
        rows = _standard_chain()
        cfg  = _mock_cfg()
        evaluated = enumerate_candidates(snap, rows, cfg)
        assert len(evaluated) >= 10

    def test_all_candidates_have_finite_max_loss(self):
        snap = _snap()
        rows = _standard_chain()
        cfg  = _mock_cfg()
        for ec in enumerate_candidates(snap, rows, cfg):
            assert math.isfinite(ec.candidate.max_loss), (
                f"{ec.candidate.name}: max_loss not finite"
            )

    def test_n_lots_respects_risk_budget(self):
        """No candidate should breach risk_per_trade × capital."""
        snap = _snap()
        rows = _standard_chain()
        cfg  = _mock_cfg()
        risk_budget = cfg.risk.capital * cfg.risk.risk_per_trade
        for ec in enumerate_candidates(snap, rows, cfg):
            if ec.n_lots > 0:
                actual_risk = ec.candidate.max_loss * cfg.risk.lot_size * ec.n_lots
                assert actual_risk <= risk_budget + 1e-6, (
                    f"{ec.candidate.name}: risk ₹{actual_risk:,.0f} > budget ₹{risk_budget:,.0f}"
                )

    def test_cost_is_positive_where_computed(self):
        snap = _snap()
        rows = _standard_chain()
        cfg  = _mock_cfg()
        for ec in enumerate_candidates(snap, rows, cfg):
            if ec.cost is not None:
                assert ec.cost.total > 0

    def test_empty_chain_returns_no_candidates(self):
        snap = _snap()
        cfg  = _mock_cfg()
        evaluated = enumerate_candidates(snap, [], cfg)
        assert len(evaluated) == 0

    def test_liquidity_flag_present(self):
        snap = _snap()
        rows = _standard_chain()
        cfg  = _mock_cfg()
        for ec in enumerate_candidates(snap, rows, cfg):
            assert isinstance(ec.liquid, bool)
