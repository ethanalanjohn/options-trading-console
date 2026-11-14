"""
tests/test_eventcal_scoring.py — Stage-4 scoring v0 acceptance
(CALENDAR_EVENT_RISK_SPECIFICATION.md §7 Stage 4; methodology §2–§9 with the
user's display-band amendment: 0–19 LOW · 20–39 MODERATE · 40–59 ELEVATED ·
60–79 HIGH · 80–100 EXTREME; any EXTREME component ⇒ composite EXTREME).

  (a) golden values of the noisy-OR incl. dedup clusters and diminishing
      returns (five minor events never beat one very important event);
  (b) zero events → SER 0 with state OK, but missing coverage → composite
      RISK_ASSESSMENT_INCOMPLETE (never 0/LOW);
  (c) Tail Risk with all three S7 models REJECTED → "Research-only — evaluated
      and rejected", no number (here, test_eventcal_api.py and the UI snapshot
      in test_calendar_page_ui.py);
  (d) deleting feature_snapshot inputs for a date makes SV UNKNOWN, not LOW —
      end to end through risk_report and the composite here (TestStage4AcceptanceD),
      at the fragility level in test_eventcal_fragility.py;
  (e) every composite override rule exercised case by case;
plus time decay, status multiplier, PIT (an event first discovered after the
decision instant is invisible), overnight US event → next session, the v1/v2
source precedence (one FOMC is never counted twice), horizon max-not-average,
holding-period exposure, the gate-13 verdict carried verbatim, and the Tail
Risk registry chip.  All offline, temp DBs only.
"""
from __future__ import annotations

import datetime as dt
import math

import pytest
import pytz
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from backend.db.models import Base, ChainSnapshot
from backend.eventcal import confidence as CF
from backend.eventcal import scoring as S
from backend.eventcal import service, store
from backend.eventcal.models import EventFetchLogV2, EventSourceV2, ensure_eventcal_triggers
from backend.eventcal.normalize import normalize_event
from backend.rules import events as EV

IST = pytz.timezone("Asia/Kolkata")
UTC = dt.timezone.utc
D = dt.date


# ── pure helpers ──────────────────────────────────────────────────────────────

# NSE sessions Nov 26 .. Dec 31 2026 (Dec 25 holiday)
SESSIONS = [d for d in (D(2026, 11, 26) + dt.timedelta(n) for n in range(36))
            if d.weekday() < 5 and d != D(2026, 12, 25)]


def at(k: int, base: D = D(2026, 12, 1)) -> D:
    return SESSIONS[SESSIONS.index(base) + k]


def ev(event_type: str, k: int, *, status: str = "CONFIRMED", timed: bool = True, base: D = D(2026, 12, 1),
       sep: bool = False, title: str = "", **kw) -> S.ScoredEvent:
    s = at(k, base)
    inst = IST.localize(dt.datetime.combine(s, dt.time(15, 10))) if timed else None
    return S.ScoredEvent(event_type=event_type, title=title or event_type, event_date=s, impact_session=s,
                         instant=inst, status=status, sep=sep, **kw)


def ser(events, base: D = D(2026, 12, 1)) -> dict:
    return S.score_session(events, base, SESSIONS)


# ── time decay / status multiplier / haircut ──────────────────────────────────

class TestWeights:
    def test_decay_curve(self):
        assert S.decay(0) == 1.0 and S.decay(1) == 1.0
        assert S.decay(2) == pytest.approx(2 ** (-1 / 3))
        assert S.decay(4) == pytest.approx(0.5)                 # half-life 3 sessions
        assert S.decay(10) == pytest.approx(0.125)
        assert S.decay(11) == 0.0                               # beyond H = 10
        assert S.decay(-1) == 0.0

    def test_decay_drives_ser(self):
        assert ser([ev("US_FOMC", 1)])["score"] == 80.0
        assert ser([ev("US_FOMC", 4)])["score"] == 40.0         # 0.80 x 0.5
        out = ser([ev("US_FOMC", 11)])
        assert out["score"] == 0.0 and out["state"] == "OK"
        assert out["beyond_horizon"][0]["event_type"] == "US_FOMC"   # listed, scores 0

    @pytest.mark.parametrize("status,factor", [("CONFIRMED", 1.0), ("REVISED", 1.0), ("PROVISIONAL", 0.85),
                                               ("ESTIMATED", 0.70), ("TBA", 0.60), ("CANCELLED", 0.0),
                                               ("COMPLETED", 0.0)])
    def test_status_multiplier(self, status, factor):
        out = ser([ev("US_CPI", 0, status=status)])
        assert out["score"] == pytest.approx(round(55.0 * factor, 1))
        assert out["events"][0]["status_factor"] == factor

    def test_untimed_haircut(self):
        out = ser([ev("RBI_MPC", 0, timed=False)])
        assert out["score"] == pytest.approx(round(85 * 0.95, 1))
        assert out["events"][0]["untimed_haircut"] == 0.95
        assert "untimed x0.95" in out["events"][0]["why"]

    def test_sep_bonus(self):
        assert ser([ev("US_FOMC", 0, sep=True)])["score"] == 85.0

    def test_weight_clipped_at_099(self):
        e = ev("UNION_BUDGET", 0)
        w = S.event_weight(e, 0)
        assert w["w"] == 0.95
        assert S.cluster_weight("X:1", [{"w": 1.5, "event_type": "X"}])["w"] == 0.99

    def test_every_contribution_is_explained(self):
        out = ser([ev("US_FOMC", 1, title="FOMC Dec"), ev("US_CPI", 3)])
        for row in out["events"]:
            for key in ("title", "event_type", "offset", "decay", "status", "status_factor", "w", "why",
                        "impact_session", "cluster_key", "sources"):
                assert key in row
        assert out["events"][0]["title"] == "FOMC Dec"
        assert "d(1)=1.000" in out["events"][0]["why"]


# ── (a) golden noisy-OR, dedup clusters, diminishing returns ──────────────────

class TestNoisyOrGolden:
    def test_methodology_worked_examples(self):
        assert ser([ev("US_FOMC", 1)])["score"] == 80.0                              # FOMC alone, k=1
        two = ser([ev("US_FOMC", 1), ev("US_CPI", 3)])
        assert two["score_raw"] == pytest.approx(100 * (1 - 0.20 * (1 - 0.55 * 2 ** (-2 / 3))))
        assert round(two["score"]) == 87                                             # methodology: 87
        assert ser([ev("UNION_BUDGET", 0)])["score"] == 95.0
        three = ser([ev("UNION_BUDGET", 0), ev("RBI_MPC", 0), ev("US_NFP", 0)])
        assert three["score_raw"] == pytest.approx(100 * (1 - 0.05 * 0.15 * 0.55))
        assert three["score"] == 99.6                                                # not 225

    def test_zero_events_is_exactly_zero_ok(self):
        out = ser([])
        assert out["score"] == 0.0 and out["state"] == "OK" and out["band"] == "LOW"
        assert out["clusters"] == [] and "verified absence" in out["reasons"][0]

    def test_same_event_twice_is_one_cluster_max(self):
        a = ev("US_FOMC", 1, sources=("event_calendar_v1 (gate)",))
        b = ev("US_FOMC", 1, sources=("event_v2:FED_FOMC",))
        out = ser([a, b])
        assert out["score"] == 80.0                                                  # not 96
        assert len(out["clusters"]) == 1 and len(out["clusters"][0]["members"]) == 2

    def test_related_family_same_session_is_one_cluster(self):
        out = ser([ev("US_GDP", 0), ev("US_PCE", 0)])                                # BEA same instant
        assert out["score"] == 25.0 and out["clusters"][0]["cluster_key"].startswith("BEA_FAMILY:")
        cpi = ser([ev("IN_CPI", 0), ev("IN_IIP", 0)])
        assert cpi["score"] == 35.0 and len(cpi["clusters"]) == 1

    def test_distinct_families_same_session_are_separate(self):
        out = ser([ev("US_CPI", 0), ev("ECB_GC", 0)])                               # §5 rule 4
        assert out["score_raw"] == pytest.approx(100 * (1 - 0.45 * 0.80))
        assert len(out["clusters"]) == 2

    def test_five_minor_events_never_beat_one_very_important(self):
        minors = [ev(t, 0) for t in ("BOE_MPC", "IN_WPI", "NIFTY_EARNINGS_OTHER", "INDEX_RECONSTITUTION", "ECB_GC")]
        five = ser(minors)
        assert five["score_raw"] == pytest.approx(100 * (1 - 0.90 * 0.92 * 0.90 * 0.85 * 0.80))
        assert five["score"] < ser([ev("US_FOMC", 1)])["score"]
        assert five["score"] < sum(c["w"] for c in five["clusters"]) * 100           # diminishing, not additive

    def test_diminishing_second_equal_event(self):
        one = ser([ev("US_NFP", 0)])["score_raw"]
        two = ser([ev("US_NFP", 0), ev("US_CPI", 1, status="PROVISIONAL")])["score_raw"]
        assert one < two < one + 55 * 0.85

    def test_earnings_stacking_exception(self):
        heavy = [ev("NIFTY_EARNINGS_HEAVY", 1, title=f"H{i}") for i in range(3)]
        out = ser(heavy + [ev("NIFTY_EARNINGS_OTHER", 1)])
        assert len(out["clusters"]) == 1
        assert out["clusters"][0]["w"] == pytest.approx(0.30 + 0.05 * 2)
        assert out["score"] == 40.0
        capped = ser([ev("NIFTY_EARNINGS_HEAVY", 1, title=f"H{i}") for i in range(8)])
        assert capped["clusters"][0]["w"] == pytest.approx(0.45)

    def test_unknown_type_is_unknown_never_zero(self):
        out = ser([ev("MARTIAN_ELECTION", 0), ev("US_CPI", 0)])
        assert out["state"] == "UNKNOWN" and out["score"] is None and out["band"] is None
        assert out["score_lower_bound"] == 55.0
        assert "MARTIAN_ELECTION" in out["reasons"][0]


# ── bands ─────────────────────────────────────────────────────────────────────

class TestBands:
    @pytest.mark.parametrize("x,band", [(0, "LOW"), (19.94, "LOW"), (19.96, "MODERATE"), (39.9, "MODERATE"),
                                        (40, "ELEVATED"), (59.9, "ELEVATED"), (60, "HIGH"), (79.94, "HIGH"),
                                        (79.96, "EXTREME"), (100, "EXTREME")])
    def test_display_bands(self, x, band):
        assert S.band_of(x) == band

    def test_missing_has_no_band(self):
        assert S.band_of(None) is None


# ── v1/v2 precedence ──────────────────────────────────────────────────────────

class TestSourceMerge:
    def _pair(self, v2_date=D(2026, 12, 9), v2_status="CONFIRMED", v1_ts=True):
        s1 = D(2026, 12, 10)
        a = S.ScoredEvent("US_FOMC", "FOMC (gate)", D(2026, 12, 9), s1,
                          dt.datetime(2026, 12, 9, 19, 0, tzinfo=UTC) if v1_ts else None, "CONFIRMED",
                          known_at=dt.datetime(2025, 8, 1, tzinfo=UTC), sources=("event_calendar_v1 (gate)",),
                          gate_required=True)
        s2 = D(2026, 12, 10) if v2_date == D(2026, 12, 9) else SESSIONS[SESSIONS.index(v2_date) + 1]
        b = S.ScoredEvent("US_FOMC", "FOMC meeting December 8-9 2026 (SEP)", v2_date, s2,
                          dt.datetime.combine(v2_date, dt.time(19, 0), tzinfo=UTC), v2_status,
                          sources=("event_v2:FED_FOMC",), event_uid="US_FOMC:2026-12", sep=True,
                          last_checked=dt.datetime(2026, 11, 13, tzinfo=UTC))
        return a, b

    def test_same_fomc_counted_once(self):
        a, b = self._pair()
        merged = S.merge_sources([a], [b])
        assert len(merged) == 1
        m = merged[0]
        assert m.sources == ("event_calendar_v1 (gate)", "event_v2:FED_FOMC")
        assert m.known_at == a.known_at and m.sep and m.status == "CONFIRMED" and m.conflict is None
        out = ser(merged)
        assert len(out["events"]) == 1 and out["score_raw"] == pytest.approx(85 * 2 ** (-6 / 3))   # k=7, +SEP

    def test_date_conflict_scores_once_at_earlier_session_provisional(self):
        a, b = self._pair(v2_date=D(2026, 12, 7))                # v2 says two days earlier
        merged = S.merge_sources([a], [b])
        assert len(merged) == 1
        m = merged[0]
        assert m.impact_session == D(2026, 12, 8) and m.status == "PROVISIONAL"
        assert any("SOURCE_CONFLICT" in f for f in m.flags) and "date" in m.conflict["kinds"][0]

    def test_cancel_vs_scheduled_is_a_conflict_not_a_zero(self):
        a, b = self._pair(v2_status="CANCELLED")
        m = S.merge_sources([a], [b])[0]
        assert m.status == "PROVISIONAL" and "cancel_vs_scheduled" in m.conflict["kinds"][0]

    def test_far_apart_rows_are_not_merged(self):
        a, b = self._pair(v2_date=D(2026, 12, 21))
        assert len(S.merge_sources([a], [b])) == 2

    def test_untimed_gate_row_takes_v2_time(self):
        a, b = self._pair(v1_ts=False)
        m = S.merge_sources([a], [b])[0]
        assert m.instant == b.instant                             # no untimed haircut


# ── composite override rules, case by case (e) ────────────────────────────────

GATE_PASS = {"verdict": "PASS", "state": "passed", "reasons": []}
GATE_REJ = {"verdict": "REJECTED_EVENT_RISK: high-impact event(s) at session offset(s) [2] within 3",
            "state": "failed", "reasons": ["high-impact event(s) at session offset(s) [2] within 3"]}
TR = {"state": "RESEARCH_ONLY", "display": S.TR_REJECTED_DISPLAY}
HOLD_OK = {"sessions": [], "holding_period": {"state": "OK"}}   # rule 1b evaluable, nothing EXTREME in the hold


def _ser(score=None, state="OK", lb=None):
    return {"score": score, "state": state, "score_lower_bound": lb, "reasons": ["ser reason"]}


def _sv(score=None, state="OK"):
    return {"score": score, "state": state, "reasons": ["sv reason"]}


def _cc(cov=1.0, others=1.0, uncovered=None):
    comps = {"C_cov": CF.c_cov(3 if cov else 1, 3, reason="gate says", uncovered=uncovered or {})}
    for k in ("C_fresh", "C_health", "C_status", "C_cite"):
        comps[k] = {"value": others}
    return CF.combine(comps)


class TestCompositeOverrides:
    def test_rule1_missing_coverage_is_incomplete_never_zero_or_low(self):
        c = S.composite(_ser(0.0), _sv(0.0), _cc(cov=0.0, uncovered={"US_NFP": ["2026-12-02", "2026-12-04"]}),
                        GATE_PASS, TR, profile_id="STRICT_P1")
        assert c["state"] == "RISK_ASSESSMENT_INCOMPLETE" and c["rule_fired"] == 1
        assert c["score"] is None and c["band"] is None and c["display"] == "RISK ASSESSMENT INCOMPLETE"
        assert c["missing"] == [{"event_type": "US_NFP", "days": ["2026-12-02", "2026-12-04"]}]
        assert c["green_eligible"] is False

    def test_rule1_low_cc_is_incomplete(self):
        cc = _cc(cov=1.0, others=0.2)                              # 55 + 45*0.2 = 64 < 70
        assert cc["score"] == pytest.approx(64.0)
        c = S.composite(_ser(10.0), _sv(10.0), cc, GATE_PASS, TR, profile_id="RELAXED_P1")
        assert c["state"] == "RISK_ASSESSMENT_INCOMPLETE" and "64.0 < 70" in c["reasons"][0]

    def test_rule1_beats_rule4(self):
        c = S.composite(_ser(95.0), _sv(90.0), _cc(cov=0.0), GATE_REJ, TR, profile_id="STRICT_P1")
        assert c["state"] == "RISK_ASSESSMENT_INCOMPLETE"

    @pytest.mark.parametrize("ser_,sv_,cov", [(_ser(0.0), _sv(0.0), 0.0), (_ser(5.0), _sv(None, "UNKNOWN"), 1.0),
                                              (_ser(85.0), _sv(10.0), 1.0), (_ser(10.0), _sv(10.0), 1.0)])
    def test_rule2_gate_verdict_rides_along_verbatim(self, ser_, sv_, cov):
        c = S.composite(ser_, sv_, _cc(cov=cov), GATE_REJ, TR, profile_id="STRICT_P1")
        assert c["gate_13"] is GATE_REJ
        assert c["gate_13"]["verdict"] == "REJECTED_EVENT_RISK: high-impact event(s) at session offset(s) [2] within 3"

    def test_rule3_unknown_sv_low_ser_is_unknown_not_low(self):
        c = S.composite(_ser(10.0), _sv(None, "UNKNOWN"), _cc(), GATE_PASS, TR, profile_id="RELAXED_P1")
        assert c["state"] == "UNKNOWN" and c["band"] is None and c["rule_fired"] == 3
        assert c["display"] == "UNKNOWN (component SV unknown)"
        assert "LOW" not in c["display"] and c["green_eligible"] is False

    def test_rule3_floor_from_known_components(self):
        c = S.composite(_ser(50.0), _sv(None, "UNKNOWN"), _cc(), GATE_PASS, TR, profile_id="RELAXED_P1")
        assert c["display"] == "≥ ELEVATED (component SV unknown)" and c["band_floor"] == "ELEVATED"
        u = S.composite(_ser(None, "UNKNOWN", lb=22.6), _sv(30.0), _cc(), GATE_PASS, TR, profile_id="RELAXED_P1")
        assert u["display"] == "≥ MODERATE (component SER unknown)"
        assert u["score_lower_bound"] == pytest.approx(round(100 * (1 - 0.774 * 0.85), 1))

    def test_rule3_beats_rule4_but_keeps_extreme_floor(self):
        c = S.composite(_ser(90.0), _sv(None, "UNKNOWN"), _cc(), GATE_PASS, TR, profile_id="RELAXED_P1")
        assert c["state"] == "UNKNOWN" and c["display"] == "≥ EXTREME (component SV unknown)"
        # user amendment of rule 4: an EXTREME component ⇒ composite band EXTREME regardless of
        # the others (an unknown one included) — the score stays unknown, never green
        assert c["band"] == "EXTREME" and c["band_floor"] == "EXTREME" and c["extreme_components"] == ["SER"]
        assert c["score"] is None and c["green_eligible"] is False and c["unknown_components"] == ["SV"]

    def test_rule3_extreme_sv_with_unknown_ser_is_extreme(self):
        c = S.composite(_ser(None, "UNKNOWN", lb=12.0), _sv(88.0), _cc(), GATE_PASS, TR, profile_id="STRICT_P1")
        assert c["state"] == "UNKNOWN" and c["band"] == "EXTREME" and c["extreme_components"] == ["SV"]
        assert c["score"] is None and c["green_eligible"] is False

    def test_rule3_extreme_ser_lower_bound_is_extreme(self):
        c = S.composite(_ser(None, "UNKNOWN", lb=81.0), _sv(None, "UNKNOWN"), _cc(), GATE_PASS, TR,
                        profile_id="BALANCED_P1")
        assert c["band"] == "EXTREME" and c["extreme_components"] == ["SER (lower bound)"]

    def test_rule3_non_extreme_floor_is_not_a_band(self):
        for ser in (10.0, 50.0, 79.9):
            c = S.composite(_ser(ser), _sv(None, "UNKNOWN"), _cc(), GATE_PASS, TR, profile_id="RELAXED_P1")
            assert c["state"] == "UNKNOWN" and c["band"] is None and c["extreme_components"] == []

    def test_rule1_still_beats_an_extreme_component(self):
        c = S.composite(_ser(95.0), _sv(90.0), _cc(cov=0.0), GATE_PASS, TR, profile_id="RELAXED_P1")
        assert c["state"] == "RISK_ASSESSMENT_INCOMPLETE" and c["band"] is None and c["score"] is None

    def test_rule4_extreme_sv_is_never_averaged_away(self):
        c = S.composite(_ser(5.0), _sv(85.0), _cc(), GATE_PASS, TR, profile_id="RELAXED_P1")
        raw = 100 * (1 - 0.95 * (1 - 0.5 * 0.85))
        assert S.band_of(raw) == "ELEVATED"                       # the formula alone would hide it
        assert c["band"] == "EXTREME" and c["rule_fired"] == 4 and c["extreme_components"] == ["SV"]

    def test_rule4_extreme_ser(self):
        c = S.composite(_ser(80.0), _sv(0.0), _cc(), GATE_PASS, TR, profile_id="RELAXED_P1")
        assert c["band"] == "EXTREME" and c["extreme_components"] == ["SER"]

    def test_rule5_formula_and_bands(self):
        c = S.composite(_ser(30.0), _sv(40.0), _cc(), GATE_PASS, TR, profile_id="BALANCED_P1")
        assert c["score"] == pytest.approx(44.0) and c["band"] == "ELEVATED" and c["rule_fired"] == 5
        assert c["green_eligible"] is False
        low = S.composite(_ser(0.0), _sv(10.0), _cc(), GATE_PASS, TR, profile_id="BALANCED_P1", holding=HOLD_OK)
        assert low["score"] == 5.0 and low["band"] == "LOW" and low["green_eligible"] is True

    def test_composite_is_ser_floor_preserving(self):
        for s_, v_ in ((10, 70), (35, 0), (55, 79)):
            c = S.composite(_ser(float(s_)), _sv(float(v_)), _cc(), GATE_PASS, TR, profile_id="RELAXED_P1")
            assert c["score"] >= s_

    def test_tail_risk_is_a_chip_never_a_factor(self):
        a = S.composite(_ser(30.0), _sv(40.0), _cc(), GATE_PASS, TR, profile_id="RELAXED_P1")
        b = S.composite(_ser(30.0), _sv(40.0), _cc(), GATE_PASS, {"state": "UNAVAILABLE", "display": "x"},
                        profile_id="RELAXED_P1")
        assert a["score"] == b["score"] and a["tail_risk_chip"] == "RESEARCH_ONLY"


# ── Calendar Confidence formula ───────────────────────────────────────────────

class TestCalendarConfidence:
    def test_weights_and_formula(self):
        comps = {"C_cov": {"value": 1.0}, "C_fresh": {"value": 0.5}, "C_health": {"value": 1.0},
                 "C_status": {"value": 0.5}, "C_cite": {"value": 0.0}}
        cc = CF.combine(comps)
        assert cc["score"] == pytest.approx(55 + 7.5 + 15 + 5 + 0)
        assert cc["points"] == {"C_cov": 55.0, "C_fresh": 7.5, "C_health": 15.0, "C_status": 5.0, "C_cite": 0.0}

    def test_c_cov_binary_on_gate_offset(self):
        assert CF.c_cov(3, 3)["value"] == 1.0
        assert CF.c_cov(2, 3)["value"] == 0.0
        assert CF.c_cov(-1, 1)["value"] == 0.0

    def test_c_fresh_linear(self):
        assert CF.fresh_value(7) == 1.0 and CF.fresh_value(35) == 0.0
        assert CF.fresh_value(21) == pytest.approx(0.5)
        assert CF.c_fresh([1.0, 21.0, 30.0])["value"] == pytest.approx(0.5)
        none = CF.c_fresh([])
        assert none["value"] == 0.0 and none["state"] == "UNKNOWN"
        assert CF.c_fresh([], source_ages_days=[2.0])["value"] == 1.0

    def test_c_health_states_and_horizon_penalty(self):
        h = {"sources": [{"source_id": "A", "enabled": True, "feed_type": "html", "state": "OK"},
                         {"source_id": "B", "enabled": True, "feed_type": "html", "state": "STALE"},
                         {"source_id": "C", "enabled": True, "feed_type": "html", "state": "BLOCKED"},
                         {"source_id": "D", "enabled": True, "feed_type": "html", "state": "REPLAY_ONLY"},
                         {"source_id": "M", "enabled": True, "feed_type": "manual", "state": "NEVER_FETCHED"},
                         {"source_id": "X", "enabled": False, "feed_type": "html", "state": "DISABLED"}],
             "horizon_warnings": [], "source_horizon_warnings": []}
        assert CF.c_health(h)["value"] == pytest.approx(1.5 / 4)
        h["horizon_warnings"] = [{"event_type": "US_CPI", "warning": "HORIZON_EXPIRING"}]
        assert CF.c_health(h)["value"] == pytest.approx(1.5 / 4 - 0.25)

    def test_c_status_weighted_and_c_cite(self):
        assert CF.c_status([(0.8, "CONFIRMED"), (0.2, "PROVISIONAL")])["value"] == pytest.approx(0.8)
        assert CF.c_status([])["value"] == 1.0
        assert CF.c_cite(2, 3, 1)["value"] == pytest.approx(0.5)


# ── DB integration ────────────────────────────────────────────────────────────

REQUIRED = ("RBI_MPC", "IN_CPI", "UNION_BUDGET", "US_FOMC", "US_CPI", "US_NFP", "IN_ELECTION_RESULT")
PUB = dt.datetime(2026, 8, 1, 6, 0, tzinfo=UTC)


def _docs(skip=()):
    return [EV.ScheduleDoc(f"DOC_{t}", t, f"https://example.org/{t}", PUB, "test schedule",
                           D(2026, 9, 1), D(2026, 12, 31), f"{t} test schedule")
            for t in REQUIRED if t not in skip]


def _v1(t, day, ts=None, title=None):
    return EV.Event(t, day, ts, PUB, f"DOC_{t}", f"https://example.org/{t}/{day}", title or f"{t} {day}")


ANCHOR_V1 = _v1("US_CPI", D(2026, 9, 11), dt.datetime(2026, 9, 11, 12, 30, tzinfo=UTC), "CPI anchor row")


@pytest.fixture()
def make_db(tmp_path):
    made = []

    def _make(*, skip_docs=(), v1_events=(), listed=("2026-12-08", "2026-12-15", "2026-12-22")):
        import backend.forecast.registry  # noqa: F401 (registry table on the metadata)
        p = tmp_path / f"s{len(made)}.db"
        eng = create_engine(f"sqlite:///{p}")
        Base.metadata.create_all(eng)
        ensure_eventcal_triggers(eng)
        with eng.begin() as c:                                   # session list starts here; feed.calendar fills 2026
            c.execute(text("INSERT INTO fo_bhavcopy_row (trade_date, symbol, instrument, expiry, strike, opt_type, "
                           "traded, source_format, source_file, ingested_at) VALUES ('2026-09-01', 'NIFTY', "
                           "'OPTIDX', '2026-09-01', 0.0, 'CE', 0, 'udiff', 't', 'x')"))
        s = Session(bind=eng)
        # an event_calendar_v1 row far outside every horizon: with the table
        # EMPTY the gate (and so scoring) would read the definitions seed instead
        EV.seed_tables(s, _docs(skip_docs), [ANCHOR_V1, *v1_events])
        s.add(EventSourceV2(source_id="FED_FOMC", name="Fed", tier=1, country="US", url="https://fed",
                            feed_type="html", access_policy="ok", refresh_cadence="weekly"))
        s.add(EventFetchLogV2(source_id="FED_FOMC", fetched_at="2026-11-28T06:00:00+00:00", url="https://fed",
                              http_status=200, outcome="unchanged", events_seen=0, events_new=0, events_revised=0))
        for e in listed:
            s.add(ChainSnapshot(ts_utc="2026-11-30T09:54:49Z" + e, ts_ist="2026-11-30T15:24:49+05:30",
                                symbol="NIFTY", expiry=e, spot=26000.0, status="ok"))
        s.commit()
        made.append((eng, s))
        return s

    yield _make
    for eng, s in made:
        s.close()
        eng.dispose()


def _v2(s, t, day, ts_utc, *, recorded="2026-11-20T06:00:00+00:00", status="CONFIRMED", uid=None,
        title=None, source="FED_FOMC", decision=False):
    kw = {"decision_ts": ts_utc} if decision else {"event_ts": ts_utc}
    store.insert_event(s, normalize_event(event_type=t, event_date=day, status=status, title=title or f"{t} {day}",
                                          source_id=source, source_url="https://example.org/v2", origin_tz="UTC",
                                          uid_hint=uid or f"{t}:{day}", **kw),
                       entered_by=f"fetcher:{source}", recorded_at=recorded)
    s.commit()


def _sv10(db, d):
    return {"score": 10.0, "band": "LOW", "state": "OK", "components": [], "reasons": ["stub"]}


FOMC_V1 = _v1("US_FOMC", D(2026, 12, 9), dt.datetime(2026, 12, 9, 19, 0, tzinfo=UTC), "FOMC statement")


class TestStage4AcceptanceB:
    def test_zero_events_ser_zero_ok_and_numeric_composite_when_covered(self, make_db):
        s = make_db()
        r = S.risk_report(s, D(2026, 12, 1), sv_fn=_sv10)
        ser_ = r["scheduled_event_risk"]
        assert ser_["score"] == 0.0 and ser_["state"] == "OK" and ser_["label"] == "PROVISIONAL"
        for pid in ("RELAXED_P1", "BALANCED_P1", "STRICT_P1"):
            cc = r["calendar_confidence"][pid]
            assert cc["components"]["C_cov"]["value"] == 1.0 and cc["score"] >= 70
            c = r["composite"][pid]
            assert c["rule_fired"] == 5 and c["score"] == 5.0 and c["band"] == "LOW"
            assert c["gate_13"]["verdict"] == "PASS"

    def test_missing_coverage_is_incomplete_never_zero_or_low(self, make_db):
        s = make_db(skip_docs=("US_NFP",))
        r = S.risk_report(s, D(2026, 12, 1), sv_fn=_sv10)
        # the look-ahead itself has uncovered US_NFP days: SER is UNKNOWN with lower bound 0, never 0/OK
        ser_ = r["scheduled_event_risk"]
        assert ser_["score"] is None and ser_["state"] == "UNKNOWN" and ser_["score_lower_bound"] == 0.0
        for pid, c in r["composite"].items():
            assert c["state"] == "RISK_ASSESSMENT_INCOMPLETE" and c["score"] is None and c["band"] is None
            assert c["display"] == "RISK ASSESSMENT INCOMPLETE"
            assert any(m.get("event_type") == "US_NFP" for m in c["missing"])
            assert "event calendar incomplete" in c["gate_13"]["verdict"]          # gate rejects independently
            assert r["calendar_confidence"][pid]["components"]["C_cov"]["value"] == 0.0


class TestPITAndMapping:
    def test_event_first_discovered_after_decision_is_invisible(self, make_db):
        s = make_db()
        T = service.decision_ts(D(2026, 12, 1))                   # 2026-12-01 09:30 UTC
        _v2(s, "US_CPI", "2026-12-02", "2026-12-02T13:30:00+00:00", source="BLS_SCHEDULE",
            recorded=(T + dt.timedelta(minutes=1)).astimezone(UTC).isoformat())
        r = S.risk_report(s, D(2026, 12, 1), sv_fn=_sv10)
        assert r["scheduled_event_risk"]["events"] == [] and r["scheduled_event_risk"]["score"] == 0.0
        later = S.risk_report(s, D(2026, 12, 2), sv_fn=_sv10)     # visible at the next decision instant
        assert [e["event_type"] for e in later["scheduled_event_risk"]["events"]] == ["US_CPI"]

    def test_backfilled_without_known_at_is_hindsight_only(self, make_db):
        s = make_db()
        store.insert_event(s, normalize_event(event_type="ECB_GC", event_date="2026-12-03", status="CONFIRMED",
                                              title="ECB", source_id="ECB_GC_CALENDAR", source_url="https://ecb",
                                              event_ts="2026-12-03T13:15:00+00:00", backfilled=True,
                                              uid_hint="ECB:2026-12"),
                           entered_by="fetcher:ECB_GC_CALENDAR", recorded_at="2026-11-01T00:00:00+00:00")
        s.commit()
        assert S.risk_report(s, D(2026, 12, 1), sv_fn=_sv10)["scheduled_event_risk"]["events"] == []

    def test_overnight_us_release_maps_to_next_session(self, make_db):
        s = make_db()
        _v2(s, "US_CPI", "2026-12-10", "2026-12-10T13:30:00+00:00", source="BLS_SCHEDULE")   # 19:00 IST
        row = S.risk_report(s, D(2026, 12, 8), sv_fn=_sv10)["scheduled_event_risk"]["events"][0]
        assert row["impact_session"] == "2026-12-11" and row["offset"] == 3
        # the gate's own mapping says the same
        cal, _ = service.gate_calendar(s)
        ss = service.gate_session_list(s, D(2027, 2, 1))
        assert service.impact_session("2026-12-10", "2026-12-10T13:30:00+00:00", sessions=ss) == "2026-12-11"

    def test_v1_and_v2_fomc_counted_once(self, make_db):
        s = make_db(v1_events=[FOMC_V1])
        only_v1 = S.risk_report(s, D(2026, 12, 8), sv_fn=_sv10)["scheduled_event_risk"]
        _v2(s, "US_FOMC", "2026-12-09", "2026-12-09T19:00:00+00:00", decision=True, title="FOMC meeting")
        both = S.risk_report(s, D(2026, 12, 8), sv_fn=_sv10)["scheduled_event_risk"]
        assert only_v1["score"] == both["score"] == round(80 * 2 ** (-1 / 3), 1)
        assert len(both["events"]) == 1
        assert both["events"][0]["sources"] == ["event_calendar_v1 (gate)", "event_v2:FED_FOMC"]


class TestGateVerdictVerbatim:
    def test_gate13_strings_match_the_evaluator(self, make_db):
        s = make_db(v1_events=[FOMC_V1])                         # impact 2026-12-10 = offset 2 from Dec 8
        r = S.risk_report(s, D(2026, 12, 8), sv_fn=_sv10)
        g = {pid: c["gate_13"] for pid, c in r["composite"].items()}
        assert g["RELAXED_P1"]["verdict"] == "PASS"
        assert g["BALANCED_P1"]["verdict"] == ("REJECTED_EVENT_RISK: high-impact event(s) at session offset(s) "
                                               "[2] within 2")
        assert g["STRICT_P1"]["reasons"] == ["high-impact event(s) at session offset(s) [2] within 3"]
        # display never blocks or allows: one composite for every profile while the gate verdicts differ
        # (the FOMC mid-way through the Dec 8 -> Dec 21 holding period is the rule 1b(ii)
        # marker, not the override: the composite keeps its own band, never green)
        assert {(c["rule_fired"], c["band"]) for c in r["composite"].values()} == {(5, "HIGH")}
        assert {c["hold_extreme"]["text"] for c in r["composite"].values()} == {"HOLD EXTREME FOMC 2026-12-09"}


class TestHorizons:
    def test_horizon_reports_max_not_average(self, make_db):
        s = make_db(v1_events=[FOMC_V1])
        h = S.risk_report(s, D(2026, 12, 1), sv_fn=_sv10)["horizons"]["next_10_sessions"]
        daily = [d["score"] for d in h["daily"]]
        assert h["max_daily_ser"]["value"] == max(daily) and max(daily) != pytest.approx(sum(daily) / len(daily))
        assert h["max_daily_ser"]["value"] == 80.0 and h["highest_risk_day"] == "2026-12-09"
        assert h["sessions"][0] == "2026-12-02" and len(h["sessions"]) == 10
        assert h["counts"] == {"events": 1, "confirmed": 1, "provisional_or_estimated": 0, "inactive": 0}
        assert [e["event_type"] for e in h["high_impact_events"]] == ["US_FOMC"]

    def test_holding_period_exposure(self, make_db):
        s = make_db(v1_events=[FOMC_V1])
        _v2(s, "ECB_GC", "2026-12-17", "2026-12-17T13:15:00+00:00", decision=True, source="ECB_GC_CALENDAR")
        _v2(s, "US_GDP", "2026-12-03", "2026-12-03T13:30:00+00:00", source="BEA_JSON", status="PROVISIONAL")
        hp = S.risk_report(s, D(2026, 12, 1), sv_fn=_sv10)["horizons"]["holding_period"]
        meta = hp["holding_period"]
        assert meta["expiry"] == "2026-12-15" and meta["exit_session"] == "2026-12-14"
        assert hp["from"] == "2026-12-01" and hp["to"] == "2026-12-14"
        inside = {e["event_type"] for e in hp["events"]}
        assert inside == {"US_FOMC", "US_GDP"}                    # ECB (Dec 18 impact) is after the exit
        assert hp["exposure_ser"]["score"] == pytest.approx(round(100 * (1 - 0.20 * (1 - 0.25 * 0.85)), 1))
        assert hp["counts"]["confirmed"] == 1 and hp["counts"]["provisional_or_estimated"] == 1
        assert hp["entry_ser"]["session"] == "2026-12-01" and hp["exit_ser"]["session"] == "2026-12-14"
        assert hp["max_daily_ser"]["value"] == max(d["score"] for d in hp["daily"])

    def test_session_list_end_is_a_data_gap_and_unmapped_events_unknown(self, make_db):
        s = make_db()
        _v2(s, "US_NFP", "2027-01-08", "2027-01-08T13:30:00+00:00", source="BLS_SCHEDULE")
        r = S.risk_report(s, D(2026, 12, 29), sv_fn=_sv10)
        ser_ = r["scheduled_event_risk"]
        assert ser_["state"] == "UNKNOWN" and ser_["score"] is None and ser_["score_lower_bound"] == 0.0
        assert "cannot be session-mapped" in ser_["reasons"][0]
        h = r["horizons"]["next_10_sessions"]
        assert any(g["kind"] == "session_list_ends" for g in h["data_gaps"])
        relaxed = r["composite"]["RELAXED_P1"]
        assert relaxed["state"] == "UNKNOWN" and "LOW" not in relaxed["display"]


    def test_next_n_exposure_is_entered_at_the_selected_session(self, make_db):
        # FOMC 14:00 ET Dec 9 = 00:30 IST Dec 10 hits the NEXT session: entering at
        # the Dec 9 15:00 IST decision and holding through Dec 10 is exposed to it,
        # so "next session" never reads a held exposure of 0/LOW on FOMC night.
        s = make_db(v1_events=[FOMC_V1])
        h = S.risk_report(s, D(2026, 12, 9), sv_fn=_sv10)["horizons"]
        nxt = h["next_session"]
        assert nxt["sessions"] == ["2026-12-10"] and nxt["entry_ser"]["score"] == 80.0
        ex = nxt["exposure_ser"]
        assert ex["entry_session"] == "2026-12-09" and ex["state"] == "OK"
        assert ex["score"] == 80.0 and ex["band"] == "EXTREME" and ex["excluded"] == []
        assert h["next_3_sessions"]["exposure_ser"]["score"] == 80.0
        # entering ON Dec 10 (15:00 IST) the statement is already out: excluded, as before
        sel = S.risk_report(s, D(2026, 12, 10), sv_fn=_sv10)["horizons"]["selected_day"]["exposure_ser"]
        assert sel["score"] == 0.0 and [e["event_type"] for e in sel["excluded"]] == ["US_FOMC"]

    def test_truncated_span_is_unknown_never_low(self, make_db):
        # the gate session list ends 2026-12-31: from Dec 29 the 10-session span holds
        # only Dec 30-31, so neither its max daily SER nor its exposure is a band
        s = make_db()
        _v2(s, "US_NFP", "2027-01-08", "2027-01-08T13:30:00+00:00", source="BLS_SCHEDULE")
        h = S.risk_report(s, D(2026, 12, 29), sv_fn=_sv10)["horizons"]
        for name in ("next_3_sessions", "next_10_sessions", "next_14_calendar_days"):
            hz = h[name]
            assert hz["sessions"] == ["2026-12-30", "2026-12-31"] and hz["state"] == "UNKNOWN"
            assert hz["truncated"] and "2026-12-31" in hz["truncated"]
            m = hz["max_daily_ser"]
            assert m["band"] is None and m["is_lower_bound"] is True
            ex = hz["exposure_ser"]
            assert ex["state"] == "UNKNOWN" and ex["score"] is None and ex["band"] is None
            assert ex["score_lower_bound"] == 0.0 and "truncated" in ex["reasons"][0]
        # a span the list fully contains keeps its band
        assert h["next_session"]["truncated"] is None
        assert h["next_session"]["exposure_ser"]["band"] == "LOW"

    def test_span_with_an_uncovered_required_type_is_unknown_never_low(self, make_db):
        s = make_db(skip_docs=("US_NFP",))                        # US_NFP never covered
        h = S.risk_report(s, D(2026, 12, 1), sv_fn=_sv10)["horizons"]
        for name in ("next_session", "next_10_sessions", "holding_period"):
            hz = h[name]
            assert hz["state"] == "UNKNOWN" and "US_NFP not covered" in hz["truncated"]
            assert hz["max_daily_ser"]["band"] is None and hz["max_daily_ser"]["is_lower_bound"] is True
            ex = hz["exposure_ser"]
            assert ex["state"] == "UNKNOWN" and ex["band"] is None and ex["score"] is None
            assert any(g["kind"] == "uncovered_required_type" for g in hz["data_gaps"])


# ── Stage-4 acceptance (d), end to end: real fragility.py, no SV stub ─────────

def _sv_history(s, decision: D):
    """Feature/VIX/OHLC/vol_feature_history/registry history through the
    session before `decision` (the fragility test's builders), written into a
    make_db scoring DB."""
    import random
    from backend.feed.calendar import is_trading_day
    from tests.test_eventcal_fragility import _insert_feature, _insert_hist, _register
    rng = random.Random(11)
    days, d = [], D(2023, 1, 2)
    while d < decision:
        if is_trading_day(d):
            days.append(d)
        d += dt.timedelta(days=1)
    eng = s.get_bind()
    from backend.history import vol_features as VF
    VF.ensure_tables(eng)
    with eng.begin() as c:
        px, rows = 18000.0, []
        for d in days:
            o, px = px, px * math.exp(rng.gauss(0, 0.01))
            rows.append({"s": "NIFTY", "d": d.isoformat(), "o": o, "h": max(o, px) * 1.003,
                         "l": min(o, px) * 0.997, "c": px})
        c.execute(text("INSERT INTO daily_ohlc (symbol, date, open, high, low, close) "
                       "VALUES (:s, :d, :o, :h, :l, :c)"), rows)
        c.execute(text("INSERT INTO india_vix_daily (date, close, source, ingested_at) "
                       "VALUES (:d, :c, 'test', 'x')"),
                  [{"d": d.isoformat(), "c": 12.0 + 6.0 * rng.random()} for d in days[-400:]])
        for i, d in enumerate(days[-300:]):
            _insert_feature(c, d, rng, sid=10_000 + i)
            _insert_hist(c, d, rng)
    _register(eng, days[-300:])
    return days[-1]


class TestStage4AcceptanceD:
    def test_deleting_sv_inputs_makes_sv_and_composite_unknown_not_low(self, make_db):
        s = make_db()
        prev = _sv_history(s, D(2026, 12, 1))
        assert prev == D(2026, 11, 30)
        before = S.risk_report(s, D(2026, 12, 1))                     # real fragility.surprise_vulnerability
        sv0 = before["surprise_vulnerability"]
        assert sv0["state"] == "OK" and sv0["score"] is not None and sv0["band"] == S.band_of(sv0["score"])
        for c in before["composite"].values():
            assert c["state"] == "OK" and c["rule_fired"] in (4, 5) and c["score"] is not None
        # the SV percentile inputs are the backfilled vol_feature_history rows
        # (test only: its append-only triggers are dropped to delete one)
        s.execute(text("DROP TRIGGER IF EXISTS trg_vfh_no_delete"))
        s.execute(text("DELETE FROM vol_feature_history WHERE date = :d"), {"d": prev.isoformat()})
        s.commit()
        after = S.risk_report(s, D(2026, 12, 1))
        sv1 = after["surprise_vulnerability"]
        assert sv1["state"] == "UNKNOWN" and sv1["score"] is None and sv1["band"] is None
        assert any("no vol_feature_history row for the previous session 2026-11-30" in (c.get("reason") or "")
                   for c in sv1["components"])
        assert after["scheduled_event_risk"] == before["scheduled_event_risk"]   # SER untouched
        for pid, c in after["composite"].items():
            assert c["state"] == "UNKNOWN" and c["score"] is None and c["rule_fired"] == 3
            assert c["band"] != "LOW" and c["band_floor"] in (None, "LOW") and c["green_eligible"] is False
            assert c["display"] == "UNKNOWN (component SV unknown)" and "LOW" not in c["display"]
            assert c["unknown_components"] == ["SV"]


class TestIndicatorsFromDB:
    def test_sv_module_missing_is_unknown_never_low(self, make_db):
        s = make_db()

        def missing(db, d):
            raise ImportError("No module named 'backend.eventcal.fragility'")
        r = S.risk_report(s, D(2026, 12, 1), sv_fn=missing)
        assert r["surprise_vulnerability"]["state"] == "UNKNOWN" and r["surprise_vulnerability"]["score"] is None
        for c in r["composite"].values():
            assert c["state"] == "UNKNOWN" and c["band"] is None and "LOW" not in c["display"]

    def test_tail_risk_rejected_models_render_research_only_no_number(self, make_db):
        from backend.forecast import registry as FR
        s = make_db()
        for mid in ("STRESS_TRANSITION_3S_V1", "SHORT_STRIKE_TOUCH_V1", "NET_EV_PATH_V1"):
            FR.register_model(s, model_id=mid, version=1, config_hash=mid[:8].ljust(16, "0"), kind="probability",
                              target="t", config={}, status="REJECTED",
                              metrics={"criteria": [{"name": "brier", "passed": False}]})
        s.commit()
        tr = S.risk_report(s, D(2026, 12, 1), sv_fn=_sv10)["tail_risk"]
        assert tr["state"] == "RESEARCH_ONLY" and tr["display"] == "Research-only — evaluated and rejected"
        assert tr["value"] is None and tr["is_composite_factor"] is False
        assert all(m["value"] is None and m["registry_rows"][0]["criteria_failed"] == ["brier"] for m in tr["models"])

    def test_tail_risk_without_rows_is_unavailable(self, make_db):
        tr = S.tail_risk(make_db(), D(2026, 12, 1))
        assert tr["state"] == "UNAVAILABLE" and tr["value"] is None

    def test_profile_filter_and_labels(self, make_db):
        s = make_db()
        r = S.risk_report(s, D(2026, 12, 1), profile="strict", sv_fn=_sv10)
        assert list(r["composite"]) == ["STRICT_P1"] and r["label"] == "PROVISIONAL"
        assert r["decision_ts_ist"] == "2026-12-01T15:00:00+05:30"
        with pytest.raises(ValueError):
            S.risk_report(s, D(2026, 12, 1), profile="YOLO", sv_fn=_sv10)

    def test_cc_freshness_uses_pit_clock(self, make_db):
        s = make_db()
        _v2(s, "US_CPI", "2026-12-02", "2026-12-02T13:30:00+00:00", source="BLS_SCHEDULE",
            recorded="2026-11-01T06:00:00+00:00")
        cc = S.risk_report(s, D(2026, 12, 1), sv_fn=_sv10)["calendar_confidence"]["RELAXED_P1"]
        age = cc["components"]["C_fresh"]["median_age_days"]
        assert age == pytest.approx((service.decision_ts(D(2026, 12, 1)) -
                                     dt.datetime(2026, 11, 1, 6, tzinfo=UTC)).total_seconds() / 86400, abs=1e-3)
        assert cc["components"]["C_fresh"]["value"] == pytest.approx(CF.fresh_value(age), abs=1e-4)
        assert cc["components"]["C_cite"]["value"] == 0.0            # v2-only row: known_at NULL
