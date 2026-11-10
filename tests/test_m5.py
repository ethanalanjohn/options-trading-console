"""
tests/test_m5.py — M5 acceptance tests: scorer, gating, recommender.

All tests run fully offline (no DB, no live feed).
"""
from __future__ import annotations
import math
import types
from typing import Optional

import pytest

from backend.quant.strategies import Leg, StrategyCandidate
from backend.quant.enumerator import EvaluatedCandidate
from backend.quant.scorer import (
    vrp_score, regime_score, rr_score, delta_score,
    score_candidate, CandidateScore, DEFAULT_WEIGHTS,
    _strategy_category,
)
from backend.quant.recommender import build_recommendation, _gate


# ── shared helpers ─────────────────────────────────────────────────────────────

def _make_cand(
    name="iron_fly_6pct",
    net_credit=400.0,
    max_profit=400.0,
    max_loss=1100.0,
    net_delta=0.02,
    premium_type="credit",
) -> StrategyCandidate:
    legs = [
        Leg(24000, "CE", "sell"), Leg(24000, "PE", "sell"),
        Leg(25450, "CE", "buy"),  Leg(22550, "PE", "buy"),
    ]
    return StrategyCandidate(
        name=name, legs=legs,
        net_credit=net_credit, max_profit=max_profit, max_loss=max_loss,
        be_lower=23600.0, be_upper=24400.0,
        net_delta=net_delta, net_gamma=0.0, net_vega=-45.0, net_theta=3.0,
        direction="neutral", premium_type=premium_type,
        leg_prices=[315.0, 289.0, 224.0, 206.0],
    )


def _make_ec(
    name="iron_fly_6pct",
    n_lots=1,
    liquid=True,
    max_profit=400.0,
    max_loss=1100.0,
    net_delta=0.02,
    premium_type="credit",
    net_credit=400.0,
) -> EvaluatedCandidate:
    cand = _make_cand(
        name=name, net_credit=net_credit, max_profit=max_profit,
        max_loss=max_loss, net_delta=net_delta, premium_type=premium_type,
    )
    return EvaluatedCandidate(
        candidate=cand,
        liquid=liquid,
        liquidity_failures=[] if liquid else ["atm_spread"],
        cost=None,
        n_lots=n_lots,
        capital_at_risk=max_loss * 65 * n_lots,
    )


def _make_snap(spot=24000.0):
    return types.SimpleNamespace(
        spot=spot, forward=spot + 100,
        india_vix=14.0, dte_cal=21, dte_eff=0.0833, r=0.065,
        expiry="2026-08-19", ts_ist="2026-07-28T10:05:00+05:30",
        symbol="NIFTY", id=1, status="ok",
    )


def _make_features(vrp=0.025, regime="R1", confidence=0.75):
    return types.SimpleNamespace(
        vrp=vrp, regime=regime, regime_confidence=confidence,
        iv_atm=0.14, rv_20=0.114,
    )


def _make_cfg(capital=5_000_000, risk_per_trade=0.02, lot_size=65, staleness_min=60):
    return types.SimpleNamespace(
        risk=types.SimpleNamespace(
            capital=capital, risk_per_trade=risk_per_trade, lot_size=lot_size,
        ),
        costs=types.SimpleNamespace(
            brokerage_per_order=20.0, stt_rate=0.001,
            exchange_txn_rate=0.0003503, sebi_fee_per_crore=10.0,
            gst_rate=0.18, stamp_duty_rate=0.00003,
        ),
        liquidity=types.SimpleNamespace(
            atm_oi_min=100_000, wing_oi_min=25_000,
            atm_volume_min=10_000, wing_volume_min=2_000,
            atm_spread_max_pct=0.04, wing_spread_max_pct=0.10,
            wing_spread_max_abs=3.0, atm_depth_min_lots=5, wing_depth_min_lots=3,
        ),
        killswitch=types.SimpleNamespace(data_staleness_min=staleness_min),
    )


def _standard_rows(spot=24000.0):
    """Same chain as test_m4 — keeps tests independent."""
    import math
    atm = round(spot / 50) * 50
    ce_mid = 320.0
    pe_mid = 294.0

    def _row(strike, opt_type, bid, ask, iv_own=0.14, delta=0.5,
             gamma=0.0002, vega=45.0, theta=-3.0,
             oi=500_000, volume=50_000, bid_qty=500, ask_qty=500):
        mid = (bid + ask) / 2
        return types.SimpleNamespace(
            strike=strike, opt_type=opt_type, bid=bid, ask=ask,
            mid=mid, ltp=mid, iv_own=iv_own, delta=delta,
            gamma=gamma, vega=vega, theta=theta,
            oi=oi, volume=volume, bid_qty=bid_qty, ask_qty=ask_qty,
        )

    rows = [
        _row(atm, "CE", bid=315, ask=325, delta=0.52),
        _row(atm, "PE", bid=289, ask=299, delta=-0.48),
    ]
    for pct in [0.01, 0.02, 0.03, 0.04, 0.05, 0.06, 0.09]:
        ce_k = round(spot * (1 + pct) / 50) * 50
        pe_k = round(spot * (1 - pct) / 50) * 50
        cm = max(5, ce_mid * math.exp(-6 * pct))
        pm = max(5, pe_mid * math.exp(-6 * pct))
        rows += [
            _row(ce_k, "CE", bid=cm * 0.995, ask=cm * 1.005,
                 iv_own=0.14 + pct * 0.5, delta=max(0.05, 0.52 - pct * 5),
                 oi=max(50_000, 500_000 - int(pct * 2e6)),
                 volume=max(5_000, 50_000 - int(pct * 1e6))),
            _row(pe_k, "PE", bid=pm * 0.995, ask=pm * 1.005,
                 iv_own=0.14 + pct * 0.8, delta=min(-0.05, -0.48 + pct * 5),
                 oi=max(50_000, 500_000 - int(pct * 2e6)),
                 volume=max(5_000, 50_000 - int(pct * 1e6))),
        ]
    return rows


# ── TestVrpScore ───────────────────────────────────────────────────────────────

class TestVrpScore:

    def test_credit_high_vrp_scores_100(self):
        assert vrp_score(0.04, "credit") == pytest.approx(100.0)

    def test_credit_very_high_vrp_capped_at_100(self):
        assert vrp_score(0.20, "credit") == pytest.approx(100.0)

    def test_credit_negative_vrp_scores_zero(self):
        assert vrp_score(-0.02, "credit") == pytest.approx(0.0)

    def test_credit_zero_vrp_scores_low_but_positive(self):
        s = vrp_score(0.0, "credit")
        assert 0 < s < 50

    def test_credit_typical_vrp_scores_above_50(self):
        # typical VRP ≈ 0.024 = +2.4 vol pts should score comfortably above 50
        s = vrp_score(0.024, "credit")
        assert s > 50

    def test_debit_inverts_direction(self):
        # debit should score higher when VRP is negative
        s_neg = vrp_score(-0.01, "debit")
        s_pos = vrp_score(0.04,  "debit")
        assert s_neg > s_pos

    def test_debit_very_negative_vrp_capped_at_100(self):
        assert vrp_score(-0.20, "debit") == pytest.approx(100.0)

    def test_vrp_none_returns_50_for_credit(self):
        assert vrp_score(None, "credit") == pytest.approx(50.0)

    def test_vrp_none_returns_50_for_debit(self):
        assert vrp_score(None, "debit") == pytest.approx(50.0)

    def test_score_always_in_0_100(self):
        for v in [-0.5, -0.01, 0, 0.024, 0.04, 0.1, 0.5]:
            for pt in ["credit", "debit"]:
                s = vrp_score(v, pt)
                assert 0 <= s <= 100, f"vrp={v} premium={pt} score={s}"


# ── TestRegimeScore ────────────────────────────────────────────────────────────

class TestRegimeScore:

    def test_r1_scores_high_for_iron_fly(self):
        assert regime_score("R1", "iron_fly_6pct") >= 90

    def test_r1_scores_high_for_iron_condor(self):
        assert regime_score("R1", "iron_condor") >= 80

    def test_r5_scores_high_for_long_straddle(self):
        assert regime_score("R5", "long_straddle") >= 90

    def test_r6_scores_high_for_long_straddle(self):
        assert regime_score("R6", "long_straddle") >= 70

    def test_r8_scores_high_for_condor(self):
        assert regime_score("R8", "iron_condor") >= 70

    def test_r1_scores_low_for_long_vol(self):
        assert regime_score("R1", "long_straddle") < 20

    def test_r5_scores_low_for_iron_fly(self):
        assert regime_score("R5", "iron_fly_6pct") < 15

    def test_none_regime_returns_50(self):
        assert regime_score(None, "iron_fly_6pct") == pytest.approx(50.0)

    def test_unknown_regime_returns_50(self):
        assert regime_score("R99", "iron_fly_6pct") == pytest.approx(50.0)

    def test_all_regimes_in_0_100(self):
        for r in ["R1", "R2", "R3", "R4", "R5", "R6", "R7", "R8"]:
            for strat in ["iron_fly_6pct", "long_straddle", "bull_put_spread"]:
                s = regime_score(r, strat)
                assert 0 <= s <= 100, f"{r}/{strat} → {s}"


# ── TestRRScore ────────────────────────────────────────────────────────────────

class TestRRScore:

    def test_equal_profit_and_loss(self):
        assert rr_score(500, 500) == pytest.approx(50.0)

    def test_all_profit_no_loss(self):
        assert rr_score(1000, 0) == pytest.approx(100.0)

    def test_no_profit(self):
        assert rr_score(0, 1000) == pytest.approx(0.0)

    def test_high_profit_low_loss(self):
        assert rr_score(800, 200) == pytest.approx(80.0)

    def test_zero_both(self):
        assert rr_score(0, 0) == pytest.approx(0.0)


# ── TestDeltaScore ─────────────────────────────────────────────────────────────

class TestDeltaScore:

    def test_zero_delta_scores_100(self):
        assert delta_score(0.0) == pytest.approx(100.0)

    def test_half_delta_scores_zero(self):
        assert delta_score(0.5) == pytest.approx(0.0)

    def test_symmetric_for_negative(self):
        assert delta_score(-0.1) == pytest.approx(delta_score(0.1))

    def test_small_delta_scores_high(self):
        assert delta_score(0.05) > 80

    def test_large_delta_clamped_at_zero(self):
        assert delta_score(1.0) == pytest.approx(0.0)


# ── TestScoreCandidate ─────────────────────────────────────────────────────────

class TestScoreCandidate:

    def test_score_fields_all_present(self):
        ec = _make_ec()
        sc = score_candidate(ec, vrp=0.025, regime="R1")
        for field in ["vrp_score", "regime_score", "liq_score",
                      "rr_score", "delta_score", "composite"]:
            assert hasattr(sc, field), f"missing field: {field}"

    def test_all_scores_in_0_100(self):
        ec = _make_ec()
        sc = score_candidate(ec, vrp=0.025, regime="R1")
        for field in ["vrp_score", "regime_score", "liq_score",
                      "rr_score", "delta_score", "composite"]:
            v = getattr(sc, field)
            assert 0 <= v <= 100, f"{field}={v} out of [0, 100]"

    def test_illiquid_reduces_liq_score_to_zero(self):
        ec = _make_ec(liquid=False)
        sc = score_candidate(ec)
        assert sc.liq_score == pytest.approx(0.0)

    def test_liquid_gives_liq_score_100(self):
        ec = _make_ec(liquid=True)
        sc = score_candidate(ec)
        assert sc.liq_score == pytest.approx(100.0)

    def test_illiquid_composite_lower_than_liquid(self):
        sc_liq   = score_candidate(_make_ec(liquid=True),  vrp=0.025, regime="R1")
        sc_illiq = score_candidate(_make_ec(liquid=False), vrp=0.025, regime="R1")
        assert sc_liq.composite > sc_illiq.composite

    def test_composite_is_weighted_sum(self):
        ec = _make_ec(liquid=True, net_delta=0.0)
        sc = score_candidate(ec, vrp=0.025, regime="R1", weights=DEFAULT_WEIGHTS)
        expected = (
            DEFAULT_WEIGHTS["vrp"]    * sc.vrp_score    +
            DEFAULT_WEIGHTS["regime"] * sc.regime_score +
            DEFAULT_WEIGHTS["liq"]    * sc.liq_score    +
            DEFAULT_WEIGHTS["rr"]     * sc.rr_score     +
            DEFAULT_WEIGHTS["delta"]  * sc.delta_score
        )
        assert sc.composite == pytest.approx(expected, abs=0.01)

    def test_gated_true_by_default(self):
        sc = score_candidate(_make_ec())
        assert sc.gated is True
        assert sc.gate_reason == ""

    def test_r1_iron_fly_composite_higher_than_straddle(self):
        sc_fly = score_candidate(_make_ec("iron_fly_6pct"), vrp=0.025, regime="R1")
        sc_str = score_candidate(_make_ec("long_straddle", premium_type="debit",
                                          net_credit=-600, max_profit=1000), vrp=0.025, regime="R1")
        assert sc_fly.composite > sc_str.composite

    def test_r5_straddle_composite_higher_than_iron_fly(self):
        sc_fly = score_candidate(_make_ec("iron_fly_6pct"), vrp=-0.01, regime="R5")
        sc_str = score_candidate(_make_ec("long_straddle", premium_type="debit",
                                          net_credit=-600, max_profit=1000, net_delta=0.0),
                                 vrp=-0.01, regime="R5")
        assert sc_str.composite > sc_fly.composite


# ── TestGating ─────────────────────────────────────────────────────────────────

class TestGating:

    def test_n_lots_one_passes(self):
        assert _gate(_make_ec(n_lots=1), 65) == ""

    def test_n_lots_zero_fails(self):
        assert _gate(_make_ec(n_lots=0), 65) != ""

    def test_max_loss_zero_fails(self):
        assert _gate(_make_ec(n_lots=1, max_loss=0), 65) != ""

    def test_gate_reason_mentions_rupees(self):
        reason = _gate(_make_ec(n_lots=0, max_loss=1200), 65)
        assert "₹" in reason

    def test_gate_reason_mentions_lot_size(self):
        reason = _gate(_make_ec(n_lots=0, max_loss=1200), 65)
        assert "65" in reason


# ── TestRecommender ────────────────────────────────────────────────────────────

class TestRecommender:

    def test_killswitch_status(self):
        rec = build_recommendation(
            _make_snap(), [], None, _make_cfg(),
            killswitch_active=True, data_age_minutes=0,
        )
        assert rec.status == "killswitch"
        assert rec.top is None
        assert rec.ranked == []

    def test_stale_data_status(self):
        rec = build_recommendation(
            _make_snap(), [], None, _make_cfg(staleness_min=15),
            killswitch_active=False, data_age_minutes=20,
        )
        assert rec.status == "stale"
        assert rec.top is None

    def test_empty_chain_no_candidates(self):
        rec = build_recommendation(
            _make_snap(), [], None, _make_cfg(),
            killswitch_active=False, data_age_minutes=0,
        )
        assert rec.status == "no_candidates"

    def test_valid_chain_without_features_is_no_trade(self):
        # No feature snapshot → no IV−RV evidence → every candidate is RED:
        # the chain is still ranked, but nothing is tradeable.
        rec = build_recommendation(
            _make_snap(), _standard_rows(), None, _make_cfg(),
            killswitch_active=False, data_age_minutes=0,
        )
        assert rec.status == "no_trade"
        assert rec.top is None
        assert rec.decision["final"] == "NO_TRADE"
        assert isinstance(rec.ranked, list)
        assert len(rec.ranked) > 0

    def test_large_capital_gets_ok_status(self):
        # ₹5M capital, 2% risk → ₹100k budget → iron_fly_6pct n_lots=1
        rec = build_recommendation(
            _make_snap(), _standard_rows(),
            _make_features(vrp=0.025, regime="R1", confidence=0.75),
            _make_cfg(capital=5_000_000, risk_per_trade=0.02),
            killswitch_active=False, data_age_minutes=0,
        )
        assert rec.status == "ok"
        assert rec.top is not None
        assert rec.decision["final"] in ("GREEN", "AMBER")

    def test_features_vrp_and_regime_propagate(self):
        rec = build_recommendation(
            _make_snap(), _standard_rows(),
            _make_features(vrp=0.030, regime="R1", confidence=0.80),
            _make_cfg(),
            killswitch_active=False, data_age_minutes=0,
        )
        assert rec.vrp  == pytest.approx(0.030)
        assert rec.regime == "R1"
        assert rec.regime_confidence == pytest.approx(0.80)

    def test_no_features_gives_none(self):
        rec = build_recommendation(
            _make_snap(), _standard_rows(), None, _make_cfg(),
            killswitch_active=False, data_age_minutes=0,
        )
        assert rec.vrp    is None
        assert rec.regime is None

    def test_disclaimer_is_non_empty_string(self):
        rec = build_recommendation(
            _make_snap(), [], None, _make_cfg(),
            killswitch_active=False, data_age_minutes=0,
        )
        assert isinstance(rec.disclaimer, str)
        assert len(rec.disclaimer) > 40

    def test_each_ranked_entry_has_score_dict(self):
        rec = build_recommendation(
            _make_snap(), _standard_rows(), None, _make_cfg(),
            killswitch_active=False, data_age_minutes=0,
        )
        for d in rec.ranked:
            assert "score" in d, f"missing 'score' in {d['name']}"
            assert "composite" in d["score"]

    def test_gated_pass_before_gated_fail(self):
        rec = build_recommendation(
            _make_snap(), _standard_rows(), None,
            _make_cfg(capital=500_000, risk_per_trade=0.02),
            killswitch_active=False, data_age_minutes=0,
        )
        found_fail = False
        for d in rec.ranked:
            if not d["gated"]:
                found_fail = True
            elif found_fail:
                pytest.fail(f"gated=True entry '{d['name']}' appeared after gated=False")

    def test_top_is_highest_scored_gated_pass(self):
        rec = build_recommendation(
            _make_snap(), _standard_rows(),
            _make_features(vrp=0.025, regime="R1"),
            _make_cfg(),
            killswitch_active=False, data_age_minutes=0,
        )
        if rec.top is None:
            pytest.skip("No gated-pass candidates with current config")
        gated_pass = [d for d in rec.ranked if d["gated"]]
        assert rec.top["name"] == gated_pass[0]["name"]
        max_score = max(d["score"]["composite"] for d in gated_pass)
        assert rec.top["score"]["composite"] == pytest.approx(max_score, abs=0.5)

    def test_rejected_candidates_have_gate_reason(self):
        rec = build_recommendation(
            _make_snap(), _standard_rows(), None,
            _make_cfg(capital=500_000, risk_per_trade=0.02),
            killswitch_active=False, data_age_minutes=0,
        )
        for d in rec.ranked:
            if not d["gated"]:
                assert d["gate_reason"] != "", f"{d['name']} has empty gate_reason"

    def test_spot_propagates_to_output(self):
        rec = build_recommendation(
            _make_snap(spot=25000.0), [], None, _make_cfg(),
            killswitch_active=False, data_age_minutes=0,
        )
        assert rec.spot == pytest.approx(25000.0)

    def test_killswitch_overrides_stale(self):
        # killswitch check should come before staleness check
        rec = build_recommendation(
            _make_snap(), [], None, _make_cfg(staleness_min=5),
            killswitch_active=True, data_age_minutes=100,
        )
        assert rec.status == "killswitch"

    def test_r1_regime_ranks_iron_fly_above_straddle(self):
        rec = build_recommendation(
            _make_snap(), _standard_rows(),
            _make_features(vrp=0.030, regime="R1"),
            _make_cfg(),
            killswitch_active=False, data_age_minutes=0,
        )
        names = [d["name"] for d in rec.ranked]
        fly_idx      = next((i for i, n in enumerate(names) if "iron_fly" in n), None)
        straddle_idx = next((i for i, n in enumerate(names) if "straddle" in n), None)
        if fly_idx is not None and straddle_idx is not None:
            assert fly_idx < straddle_idx, (
                f"iron_fly (rank {fly_idx}) should rank above straddle (rank {straddle_idx}) in R1"
            )
