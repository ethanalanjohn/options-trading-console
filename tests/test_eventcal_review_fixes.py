"""
tests/test_eventcal_review_fixes.py — regression tests for the Stage-4
adversarial-review findings (HIGH-1..3, MEDIUM-1..3, LOW-1..4).  Each test
names its finding and failed on the pre-fix code.  All offline, temp DBs only.
"""
from __future__ import annotations

import datetime as dt
import json

import pytest
from sqlalchemy import event as sa_event

from backend.eventcal import confidence as CF
from backend.eventcal import scoring as S
from backend.eventcal import service
from backend.eventcal.models import EventFetchLogV2
from backend.rules import events as EV
from tests.test_calendar_page_ui import node_render
from tests.test_eventcal_api import client, db, db_path, engine  # noqa: F401  (module fixtures)
from tests.test_eventcal_scoring import (FOMC_V1, GATE_PASS, HOLD_OK, PUB, SESSIONS, TR, UTC, _cc, _ser, _sv, _sv10,
                                         _v1, _v2, make_db)  # noqa: F401

D = dt.date
PIDS = ("RELAXED_P1", "BALANCED_P1", "STRICT_P1")
RISK_WORDS = ("LOW", "MODERATE", "ELEVATED", "HIGH", "EXTREME")

# Union Budget at 11:00 IST on 2026-12-14 — the time-exit session of the 2026-12-15 expiry
BUDGET_V1 = _v1("UNION_BUDGET", D(2026, 12, 14), dt.datetime(2026, 12, 14, 5, 30, tzinfo=UTC), "Union Budget")


# ── HIGH-1: never-hide-critical over the holding period ───────────────────────

class TestHigh1HoldingPeriodExtreme:
    def test_budget_on_exit_session_makes_the_composite_extreme(self, make_db):
        s = make_db(v1_events=[BUDGET_V1])
        r = S.risk_report(s, D(2026, 12, 1), sv_fn=_sv10)
        hp = r["horizons"]["holding_period"]
        assert hp["holding_period"]["exit_session"] == "2026-12-14"
        assert hp["exposure_ser"]["band"] == "EXTREME"
        for pid in PIDS:
            c = r["composite"][pid]
            assert c["band"] == "EXTREME", (pid, c["display"])
            assert c["green_eligible"] is False and "LOW" not in c["display"]
            assert "Union Budget on exit session 2026-12-14" in c["display"]
            assert any("Union Budget on exit session 2026-12-14" in x for x in c["reasons"])
            assert c["holding_period_extreme"]["event"]["title"] == "Union Budget"

    def test_range_row_carries_the_holding_period_flag(self, make_db):
        from backend.api.routes import calendar as R
        s = make_db(v1_events=[BUDGET_V1])
        j = R.calendar_risk_range(date_from="2026-12-01", date_to="2026-12-01", profile=None, db=s)
        row = j["rows"][0]
        assert row["holding_period_extreme"] and "Union Budget on exit session 2026-12-14" in \
            row["holding_period_extreme"]["text"]
        for pid in PIDS:
            c = row["composite_by_profile"][pid]
            assert c["band"] == "EXTREME" and c["green_eligible"] is False
            assert c["holding_period_extreme"]["text"] == row["holding_period_extreme"]["text"]


    def test_heatmap_shows_the_holding_period_extreme(self, tmp_path):
        hp = {"text": "Union Budget on exit session 2026-12-14 (held-to-exit exposure 95 EXTREME)"}
        c = {"state": "OK", "score": 19.2, "band": "EXTREME", "band_floor": None, "rule_fired": "1b",
             "display": "EXTREME (holding period: Union Budget on exit session 2026-12-14)",
             "green_eligible": False, "label": "PROVISIONAL", "holding_period_extreme": hp}
        row = {"date": "2026-12-01", "decision_session": "2026-12-01", "label": "PROVISIONAL", "state": "OK",
               "ser": 15.0, "ser_band": "LOW", "ser_state": "OK", "sv": 10.0, "sv_band": "LOW", "sv_state": "OK",
               "cc": {}, "holding_period_extreme": hp, "composite_by_profile": {p: dict(c) for p in PIDS}}
        body = r"""
CAL.riskByDay = {'2026-12-01': FX.row}; CAL.riskProfile = 'BALANCED_P1';
out.heat = calHeatClass(FX.row); out.chip = calRiskChip('2026-12-01', true); out.week = calRiskWeek('2026-12-01');
"""
        o = node_render(body, {"row": row}, tmp_path)
        assert o["heat"] == "hm-EXTREME"
        assert ">EXTREME 19.2 · HP</span>" in o["chip"] and "Union Budget on exit session 2026-12-14" in o["chip"]
        assert "rk-LOW" not in o["week"]                    # the LOW selected-day SER is never green here


# ── HIGH-2: one real-world FOMC is one event, before session mapping ──────────

class TestHigh2OneFomc:
    def test_gate_row_plus_two_v2_rows_is_one_cluster(self, make_db):
        s = make_db(v1_events=[FOMC_V1])
        _v2(s, "US_FOMC", "2026-12-09", None, uid="US_FOMC:2026-12-untimed", title="FOMC meeting (untimed)")
        _v2(s, "US_FOMC", "2026-12-09", "2026-12-09T19:00:00+00:00", decision=True, uid="US_FOMC:2026-12",
            title="FOMC meeting December 8-9 2026")
        ser = S.risk_report(s, D(2026, 12, 1), sv_fn=_sv10)["scheduled_event_risk"]
        fomc = [c for c in ser["clusters"] if c["cluster_key"].startswith("FOMC_FAMILY:")]
        assert len(fomc) == 1, [c["cluster_key"] for c in fomc]
        assert len(fomc[0]["members"]) == 1
        ev = [e for e in ser["events"] if e["event_type"] == "US_FOMC"]
        assert len(ev) == 1
        e = ev[0]
        assert e["impact_session"] == "2026-12-09"                     # the earliest impact session
        assert e["status"] == "PROVISIONAL" and e["conflict"] is not None
        assert any(f.startswith("SOURCE_CONFLICT") for f in e["flags"])
        assert len(e["sources"]) == 3

    def test_merge_sources_groups_every_row_in_the_window(self):
        a = S.ScoredEvent("US_FOMC", "gate", D(2026, 12, 9), D(2026, 12, 10),
                          dt.datetime(2026, 12, 9, 19, 0, tzinfo=UTC), "CONFIRMED",
                          sources=("event_calendar_v1 (gate)",), gate_required=True)
        b = S.ScoredEvent("US_FOMC", "v2 untimed", D(2026, 12, 9), D(2026, 12, 9), None, "CONFIRMED",
                          sources=("event_v2:FED_FOMC",), event_uid="u1")
        c = S.ScoredEvent("US_FOMC", "v2 timed", D(2026, 12, 9), D(2026, 12, 10),
                          dt.datetime(2026, 12, 9, 19, 0, tzinfo=UTC), "CONFIRMED",
                          sources=("event_v2:FED_FOMC",), event_uid="u2")
        m = S.merge_sources([a], [b, c])
        assert len(m) == 1 and m[0].impact_session == D(2026, 12, 9) and m[0].status == "PROVISIONAL"
        # two v2 rows of one meeting without a gate row are one event too
        assert len(S.merge_sources([], [b, c])) == 1


# ── HIGH-3: a look-ahead cut short or uncovered is UNKNOWN, never LOW ─────────

class TestHigh3TruncatedLookahead:
    def test_session_list_end_inside_h_is_unknown(self, make_db):
        s = make_db()                                       # docs and the session list end 2026-12-31
        r = S.risk_report(s, D(2026, 12, 21), sv_fn=_sv10)
        ser = r["scheduled_event_risk"]
        assert ser["state"] == "UNKNOWN" and ser["score"] is None and ser["band"] is None
        assert ser["score_lower_bound"] == 0.0
        assert any("2026-12-31" in x for x in ser["reasons"])
        for c in r["composite"].values():
            assert c["state"] != "OK" and c["band"] != "LOW" and c["green_eligible"] is False
            if c["state"] == "UNKNOWN":
                assert c["rule_fired"] == 3

    def test_uncovered_required_type_inside_h_is_unknown(self, make_db):
        s = make_db(skip_docs=("US_NFP",))
        EV.seed_tables(s, [EV.ScheduleDoc("DOC_US_NFP_SHORT", "US_NFP", "https://example.org/nfp", PUB, "test",
                                          D(2026, 9, 1), D(2026, 12, 8), "NFP to Dec 8")], [])
        s.commit()
        r = S.risk_report(s, D(2026, 12, 1), sv_fn=_sv10)   # gate window (<= 3 sessions) covered
        assert all(cc["components"]["C_cov"]["value"] == 1.0 for cc in r["calendar_confidence"].values())
        ser = r["scheduled_event_risk"]
        assert ser["state"] == "UNKNOWN" and ser["score_lower_bound"] == 0.0
        assert any("US_NFP" in x for x in ser["reasons"])
        for c in r["composite"].values():
            assert c["state"] == "UNKNOWN" and c["rule_fired"] == 3 and c["band"] != "LOW"


# ── MEDIUM-1: green only when every in-horizon gate event is confirmed ────────

def _gate_row(status="CONFIRMED", flags=()):
    return {"event_type": "US_CPI", "gate_required": True, "status": status, "flags": list(flags),
            "conflict": {"kinds": ["date"]} if flags else None, "w": 0.05, "offset": 9}


class TestMedium1GreenEligibility:
    def test_provisional_or_conflicted_gate_event_is_never_green(self):
        for row in (_gate_row("PROVISIONAL"), _gate_row("ESTIMATED"),
                    _gate_row("CONFIRMED", ["SOURCE_CONFLICT: date: gate x vs event_v2 y"])):
            ser = {**_ser(5.0), "events": [row]}
            c = S.composite(ser, _sv(5.0), _cc(), GATE_PASS, TR, profile_id="RELAXED_P1")
            assert c["band"] == "LOW" and c["rule_fired"] == 5
            assert c["green_eligible"] is False and c["green_blockers"]
        ok = S.composite({**_ser(5.0), "events": [_gate_row()]}, _sv(5.0), _cc(), GATE_PASS, TR,
                         profile_id="RELAXED_P1", holding=HOLD_OK)
        assert ok["green_eligible"] is True

    def test_health_warning_is_never_green(self):
        cc = _cc()
        cc["components"]["C_health"] = {"value": 0.75, "horizon_warnings": [{"event_type": "US_CPI"}]}
        c = S.composite({**_ser(5.0), "events": []}, _sv(5.0), cc, GATE_PASS, TR, profile_id="RELAXED_P1")
        assert c["band"] == "LOW" and c["green_eligible"] is False

    def test_low_chips_are_neutral_unless_the_composite_is_green(self, tmp_path):
        def comp(state, band, score, green):
            return {"state": state, "score": score, "band": band, "band_floor": None, "score_lower_bound": None,
                    "display": f"{band} ({score})" if band else "RISK ASSESSMENT INCOMPLETE",
                    "rule_fired": 5 if state == "OK" else 1, "green_eligible": green, "label": "PROVISIONAL"}

        def row(date, c):
            return {"date": date, "decision_session": date, "label": "PROVISIONAL", "state": c["state"],
                    "ser": 8.0, "ser_band": "LOW", "ser_state": "OK", "ser_lower_bound": None,
                    "ser_band_floor": None, "ser_reasons": [], "sv": 8.0, "sv_band": "LOW", "sv_state": "OK",
                    "sv_reason": None, "cc": {}, "composite_by_profile": {p: dict(c) for p in PIDS}}
        fx = {"rows": {"2026-11-02": row("2026-11-02", comp("OK", "LOW", 12.0, True)),
                       "2026-11-03": row("2026-11-03", comp("OK", "LOW", 12.0, False)),
                       "2026-11-04": row("2026-11-04", comp("RISK_ASSESSMENT_INCOMPLETE", None, None, False))}}
        body = r"""
CAL.riskByDay = FX.rows; CAL.riskProfile = 'BALANCED_P1';
for (const d of ['2026-11-02','2026-11-03','2026-11-04']) {
  out['chip'+d] = calRiskChip(d, true); out['week'+d] = calRiskWeek(d); out['heat'+d] = calHeatClass(FX.rows[d]);
}
"""
        o = node_render(body, fx, tmp_path)
        assert 'class="rk rk-LOW"' in o["chip2026-11-02"] and o["heat2026-11-02"] == "hm-LOW"
        for d in ("2026-11-03", "2026-11-04"):
            for k in ("chip", "week"):
                assert "rk-LOW" not in o[k + d], (k, d, o[k + d])
            assert o["heat" + d] != "hm-LOW"
        assert "rk-MUTEDLOW" in o["chip2026-11-03"] and "rk-MUTEDLOW" in o["week2026-11-04"]


# ── MEDIUM-2: selected-day exposure holds through the next decision ───────────

class TestMedium2SelectedDayExposure:
    def test_rbi_eve_exposure_is_extreme(self, make_db):
        s = make_db()
        _v2(s, "RBI_MPC", "2026-12-04", "2026-12-04T04:30:00+00:00", decision=True, source="RBI_MPC_SCHEDULE",
            title="RBI MPC decision")
        h = S.risk_report(s, D(2026, 12, 3), sv_fn=_sv10)["horizons"]["selected_day"]
        ex = h["exposure_ser"]
        assert ex["state"] == "OK" and ex["score"] == 85.0 and ex["band"] == "EXTREME"
        assert ex["held_until"] == "2026-12-04T15:00:00+05:30"
        assert "next session" in ex["definition"].lower() and "15:00" in ex["definition"]


# ── MEDIUM-3: /risk/range shares its inputs and equals per-day /risk ──────────

RANGE = ("2026-11-09", "2026-11-28")


def test_medium3_range_rows_equal_individual_risk_calls(client, db):  # noqa: F811
    from backend.api.routes import calendar as R
    j = client.get(f"/api/calendar/risk/range?from={RANGE[0]}&to={RANGE[1]}").json()
    assert j["days"] == 20
    tr = S.tail_risk(db, D.fromisoformat(RANGE[0]))
    pids = S._profile_ids(None)
    n_scored = 0
    for row in j["rows"]:
        day = D.fromisoformat(row["date"])
        solo = R._compact_day(db, day, pids, tr)            # no shared inputs: the per-day path
        assert json.dumps(row, sort_keys=True) == json.dumps(solo, sort_keys=True, default=str), row["date"]
        if row["state"] == "NO_SESSION":
            continue
        n_scored += 1
        full = client.get(f"/api/calendar/risk?date={row['date']}&horizons=holding_period").json()
        ser = full["scheduled_event_risk"]
        assert (row["ser"], row["ser_state"], row["ser_lower_bound"], row["ser_band"]) == \
            (ser["score"], ser["state"], ser["score_lower_bound"], ser["band"])
        assert (row["sv"], row["sv_state"]) == (full["surprise_vulnerability"]["score"],
                                                full["surprise_vulnerability"]["state"])
        for pid in pids:
            for k in ("state", "score", "band", "band_floor", "score_lower_bound", "display", "rule_fired",
                      "green_eligible"):
                assert row["composite_by_profile"][pid][k] == full["composite"][pid][k], (row["date"], pid, k)
            assert row["cc"][pid]["score"] == full["calendar_confidence"][pid]["score"]
            assert row["cc"][pid]["band"] == full["calendar_confidence"][pid]["band"]
    assert n_scored >= 12


def test_medium3_range_reads_calendar_revisions_and_fetch_log_once(client, engine):  # noqa: F811
    seen: dict[str, int] = {}

    def count(conn, cursor, statement, params, context, executemany):
        s = statement.lower()
        for t in ("event_revision_v2", "event_fetch_log_v2", "event_schedule_doc_v1", "event_calendar_v1"):
            if f"from {t}" in s:
                seen[t] = seen.get(t, 0) + 1
    sa_event.listen(engine, "before_cursor_execute", count)
    try:
        r = client.get(f"/api/calendar/risk/range?from={RANGE[0]}&to={RANGE[1]}")
    finally:
        sa_event.remove(engine, "before_cursor_execute", count)
    assert r.status_code == 200
    for t in ("event_revision_v2", "event_fetch_log_v2", "event_schedule_doc_v1", "event_calendar_v1"):
        assert seen.get(t, 0) <= 2, seen


# ── LOW-1: C_health is point-in-time ──────────────────────────────────────────

def test_low1_fetch_logged_after_t_does_not_change_cc(make_db):
    s = make_db()
    before = S.risk_report(s, D(2026, 12, 1), sv_fn=_sv10)["calendar_confidence"]
    T = service.decision_ts(D(2026, 12, 1))
    s.add(EventFetchLogV2(source_id="FED_FOMC", fetched_at=(T + dt.timedelta(hours=1)).astimezone(UTC).isoformat(),
                          url="https://fed", http_status=403, outcome="blocked", events_seen=0, events_new=0,
                          events_revised=0, error="HTTP Error 403"))
    s.commit()
    after = S.risk_report(s, D(2026, 12, 1), sv_fn=_sv10)["calendar_confidence"]
    for pid in PIDS:
        assert after[pid]["score"] == before[pid]["score"]
        assert after[pid]["components"]["C_health"]["value"] == before[pid]["components"]["C_health"]["value"]
    assert S.risk_report(s, D(2026, 12, 2), sv_fn=_sv10)["calendar_confidence"]["RELAXED_P1"]["components"][
        "C_health"]["value"] < before["RELAXED_P1"]["components"]["C_health"]["value"]   # visible after T


# ── LOW-2: INCOMPLETE still names an EXTREME component ────────────────────────

class TestLow2IncompleteMarksExtreme:
    def test_incomplete_carries_the_extreme_component(self):
        c = S.composite({**_ser(95.0), "events": []}, _sv(10.0), _cc(cov=0.0), GATE_PASS, TR,
                        profile_id="STRICT_P1")
        assert c["state"] == "RISK_ASSESSMENT_INCOMPLETE" and c["rule_fired"] == 1 and c["band"] is None
        assert c["extreme_component"]["component"] == "SER" and c["extreme_component"]["value"] == 95.0
        assert "contains EXTREME SER 95" in c["display"]
        plain = S.composite({**_ser(10.0), "events": []}, _sv(10.0), _cc(cov=0.0), GATE_PASS, TR,
                            profile_id="STRICT_P1")
        assert plain["extreme_component"] is None and plain["display"] == "RISK ASSESSMENT INCOMPLETE"

    def test_incomplete_chip_shows_the_marker(self, tmp_path):
        c = {"state": "RISK_ASSESSMENT_INCOMPLETE", "score": None, "band": None, "display": "x",
             "label": "PROVISIONAL", "extreme_component": {"component": "SER", "value": 95.0,
                                                           "text": "contains EXTREME SER 95"}}
        o = node_render("out.chip = calCompChip(FX.c, 'x');", {"c": c}, tmp_path)
        assert ">INCOMPLETE · contains EXTREME SER 95</span>" in o["chip"]


# ── LOW-3: the holding-period max stops at the exit ───────────────────────────

def test_low3_holding_period_max_is_truncated_at_the_exit(make_db):
    s = make_db(listed=("2026-12-01", "2026-12-08", "2026-12-15"))
    _v2(s, "RBI_MPC", "2026-12-04", "2026-12-04T04:30:00+00:00", decision=True, source="RBI_MPC_SCHEDULE",
        title="RBI MPC decision", recorded="2026-11-01T06:00:00+00:00")       # visible at Nov 16
    hp = S.risk_report(s, D(2026, 11, 16), sv_fn=_sv10)["horizons"]["holding_period"]
    assert hp["holding_period"]["expiry"] == "2026-12-01" and hp["holding_period"]["exit_session"] == "2026-11-30"
    m = hp["max_daily_ser"]
    assert m["value"] == 0.0 and m["band"] == "LOW", m          # RBI Dec 4 is after the Nov 30 exit
    assert all(d["score"] == 0.0 for d in hp["daily"])
    la = hp["max_daily_ser_lookahead"]
    assert la["value"] == 42.5 and la["session"] == "2026-11-30" and "past the exit" in la["note"]


# ── LOW-4: Calendar Confidence speaks confidence, not risk bands ──────────────

def test_low4_cc_uses_confidence_wording(make_db):
    assert [S.confidence_level(x) for x in (100, 85, 84.9, 70, 69.9, 0)] == \
        ["HIGH CONFIDENCE", "HIGH CONFIDENCE", "ADEQUATE", "ADEQUATE", "INSUFFICIENT", "INSUFFICIENT"]
    s = make_db()
    r = S.risk_report(s, D(2026, 12, 1), sv_fn=_sv10)
    for cc in r["calendar_confidence"].values():
        assert cc["band"] not in RISK_WORDS and cc["band"] == S.confidence_level(cc["score"])


# ── rule 1b narrowed (PROVISIONAL operator decision, Stage 6 tests it) ────────

def _sv0(db, d):
    return {"score": 0.0, "band": "LOW", "state": "OK", "components": [], "reasons": ["stub"]}


def _grade(day, pos, j, *, value=80.0, title="FOMC statement", t="US_FOMC", ev_date=None):
    return {"event_type": t, "title": title, "event_date": ev_date or day, "impact_session": day,
            "session_offset": j, "position": pos, "own_contribution": value, "session_ser": value,
            "session_ser_is_lower_bound": False, "value": value, "is_lower_bound": False,
            "basis": "own contribution"}


HOLD_SPAN = ["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04", "2026-12-07"]


def _holding(grade=(), exposure=None, mx=None):
    return {"sessions": HOLD_SPAN, "from": HOLD_SPAN[0], "to": HOLD_SPAN[-1],
            "holding_period": {"entry_session": HOLD_SPAN[0], "exit_session": HOLD_SPAN[-1], "expiry": "2026-12-08"},
            "extreme_grade_events": list(grade), "exposure_ser": exposure or {"state": "OK", "score": 10.0},
            "max_daily_ser": mx or {"value": 10.0, "is_lower_bound": False}, "highest_risk_event": None}


class TestRule1bNarrowed:
    def test_budget_on_exit_session_is_still_the_full_override(self, make_db):
        s = make_db(v1_events=[BUDGET_V1])
        r = S.risk_report(s, D(2026, 12, 1), sv_fn=_sv10)
        for pid in PIDS:
            c = r["composite"][pid]
            assert c["rule_fired"] == "1b" and c["band"] == "EXTREME" and c["green_eligible"] is False
            assert c["holding_period_extreme"]["tier"] == "OVERRIDE"
            assert c["holding_period_extreme"]["event"]["position"] == "exit"
            assert c["hold_extreme"] is None
            assert any(x.startswith("rule 1b(i)") for x in c["reasons"])

    def test_fomc_mid_hold_gives_the_marker_not_the_override(self, make_db):
        s = make_db(v1_events=[FOMC_V1])                      # FOMC hits session 2026-12-10
        r = S.risk_report(s, D(2026, 11, 30), sv_fn=_sv0)     # hold 2026-11-30 .. exit 2026-12-14
        hp = r["horizons"]["holding_period"]
        assert hp["exposure_ser"]["band"] == "EXTREME"         # the old rule 1b would have fired
        assert [g["position"] for g in hp["extreme_grade_events"]] == ["mid"]
        for pid in PIDS:
            c = r["composite"][pid]
            assert c["rule_fired"] == 5 and c["band"] == "LOW" and c["score"] == 15.9
            assert c["holding_period_extreme"] is None
            m = c["hold_extreme"]
            assert {k: m[k] for k in ("event", "date", "session_offset", "value")} == \
                {"event": "FOMC", "date": "2026-12-09", "session_offset": 8, "value": 80.0}
            assert m["tier"] == "MARKER" and m["impact_session"] == "2026-12-10"
            assert c["display"] == "LOW (15.9) · HOLD EXTREME FOMC 2026-12-09"
            assert c["green_eligible"] is False
            assert any("HOLD EXTREME FOMC" in b for b in c["green_blockers"])
            assert any(x.startswith("rule 1b(ii)") for x in c["reasons"])

    def test_untimed_budget_on_the_entry_session_gives_the_override(self, make_db):
        s = make_db(v1_events=[_v1("UNION_BUDGET", D(2026, 12, 10), None, "Union Budget")])
        r = S.risk_report(s, D(2026, 12, 10), sv_fn=_sv10)    # hold 2026-12-10 .. exit 2026-12-21
        assert r["horizons"]["holding_period"]["holding_period"]["exit_session"] == "2026-12-21"
        for pid in PIDS:
            c = r["composite"][pid]
            assert c["rule_fired"] == "1b" and c["band"] == "EXTREME" and c["green_eligible"] is False
            assert "Union Budget on entry session 2026-12-10" in c["display"]
            assert c["holding_period_extreme"]["event"]["position"] == "entry" and c["hold_extreme"] is None

    def test_fomc_published_before_the_entry_instant_is_not_the_override(self, make_db):
        # FOMC 00:30 IST on 2026-12-10: already out at the 15:00 IST entry (as _exposure excludes it)
        s = make_db(v1_events=[FOMC_V1])
        r = S.risk_report(s, D(2026, 12, 10), sv_fn=_sv10)
        assert r["horizons"]["holding_period"]["extreme_grade_events"] == []
        for pid in PIDS:
            assert r["composite"][pid]["holding_period_extreme"] is None
            assert r["composite"][pid]["rule_fired"] == 4         # the selected-day SER itself (gate counts it)

    def test_extreme_grade_positions(self):
        span = [D.fromisoformat(x) for x in HOLD_SPAN]

        def row(day, w, ser, w2=None):
            ev = [{"event_type": "US_CPI", "title": "CPI", "event_date": day, "impact_session": day,
                   "w": w}] if w else []
            if w2:
                ev.append({"event_type": "US_NFP", "title": "NFP", "event_date": day, "impact_session": day, "w": w2})
            return {"state": "OK", "score": ser, "score_lower_bound": None, "events": ev}
        daily = {span[0]: row(HOLD_SPAN[0], 0.30, 30.0),
                 span[1]: row(HOLD_SPAN[1], 0.60, 85.0, 0.60),   # own events' noisy-OR 84 >= 80 -> EXTREME-grade
                 span[2]: row(HOLD_SPAN[2], 0.85, 85.0),         # own contribution >= 80
                 span[3]: row(HOLD_SPAN[3], 0.10, 10.0), span[4]: row(HOLD_SPAN[4], None, 0.0)}
        g = S.extreme_grade_events(span, daily)
        assert [(x["impact_session"], x["position"], x["basis"]) for x in g] == [
            ("2026-12-03", "mid", "own contribution"), ("2026-12-02", "mid", "noisy-OR of the session's own events")]
        # the session before the exit is inside the override tail
        daily[span[3]] = row(HOLD_SPAN[3], 0.95, 95.0)
        g = S.extreme_grade_events(span, daily)
        assert g[0]["position"] == "pre_exit"
        ov = S.holding_extreme({**_holding(g)})
        assert ov["tier"] == "OVERRIDE" and "session before exit 2026-12-04" in ov["text"]
        # the mid-hold EXTREME-grade sessions keep their marker alongside the override
        m = S.hold_extreme_marker(_holding(g))
        assert m["impact_session"] == "2026-12-03" and len(m["mid_hold_events"]) == 2

    def test_marker_from_exposure_alone_and_none_without_extreme(self):
        assert S.holding_extreme(_holding()) is None and S.hold_extreme_marker(_holding()) is None
        h = _holding(exposure={"state": "UNKNOWN", "score": None, "score_lower_bound": 86.0,
                               "top_event": {"event_type": "RBI_MPC", "title": "RBI MPC decision",
                                             "impact_session": "2026-12-03", "w": 0.6}})
        assert S.holding_extreme(h) is None
        m = S.hold_extreme_marker(h)
        assert m["text"] == "HOLD EXTREME RBI MPC 2026-12-03" and m["session_offset"] == 2
        assert m["source"] == "held-to-exit exposure" and m["is_lower_bound"] is True

    def test_marker_rides_on_every_composite_path(self):
        h = _holding([_grade("2026-12-03", "mid", 2)])
        five = S.composite(_ser(5.0), _sv(5.0), _cc(), GATE_PASS, TR, profile_id="RELAXED_P1", holding=h)
        assert five["band"] == "LOW" and five["green_eligible"] is False and five["hold_extreme"]
        three = S.composite(_ser(5.0), _sv(None, "UNKNOWN"), _cc(), GATE_PASS, TR, profile_id="RELAXED_P1",
                            holding=h)
        assert three["rule_fired"] == 3 and three["display"].endswith("· HOLD EXTREME FOMC 2026-12-03")
        four = S.composite(_ser(85.0), _sv(5.0), _cc(), GATE_PASS, TR, profile_id="RELAXED_P1", holding=h)
        assert four["rule_fired"] == 4 and four["hold_extreme"]["event"] == "FOMC"
        one = S.composite(_ser(5.0), _sv(5.0), _cc(cov=0.0), GATE_PASS, TR, profile_id="RELAXED_P1", holding=h)
        assert one["rule_fired"] == 1 and one["extreme_component"]["component"] == "holding_period_marker"
        assert one["display"] == "RISK ASSESSMENT INCOMPLETE · contains HOLD EXTREME FOMC 2026-12-03"
        tail = S.composite(_ser(5.0), _sv(5.0), _cc(), GATE_PASS, TR, profile_id="RELAXED_P1",
                           holding=_holding([_grade("2026-12-07", "exit", 4)]))
        assert tail["rule_fired"] == "1b" and tail["band"] == "EXTREME" and tail["hold_extreme"] is None

    def test_range_row_carries_the_marker(self, make_db):
        from backend.api.routes import calendar as R
        s = make_db(v1_events=[FOMC_V1])
        j = R.calendar_risk_range(date_from="2026-11-30", date_to="2026-11-30", profile=None, db=s)
        row = j["rows"][0]
        assert row["holding_period_extreme"] is None and row["hold_extreme"]["text"] == "HOLD EXTREME FOMC 2026-12-09"
        for pid in PIDS:
            c = row["composite_by_profile"][pid]
            assert c["hold_extreme"] == row["hold_extreme"] and c["green_eligible"] is False

    def test_chip_and_heatmap_render_the_marker(self, tmp_path):
        hx = {"tier": "MARKER", "event": "FOMC", "date": "2026-12-09", "session_offset": 7, "value": 80.0,
              "text": "HOLD EXTREME FOMC 2026-12-09", "detail": "FOMC statement on session 2026-12-10"}
        c = {"state": "OK", "score": 19.2, "band": "LOW", "band_floor": None, "rule_fired": 5,
             "display": "LOW (19.2) · HOLD EXTREME FOMC 2026-12-09", "green_eligible": True,   # defensive
             "label": "PROVISIONAL", "holding_period_extreme": None, "hold_extreme": hx}
        row = {"date": "2026-11-16", "decision_session": "2026-11-16", "label": "PROVISIONAL", "state": "OK",
               "ser": 15.0, "ser_band": "LOW", "ser_state": "OK", "sv": 10.0, "sv_band": "LOW", "sv_state": "OK",
               "cc": {}, "holding_period_extreme": None, "hold_extreme": hx,
               "composite_by_profile": {p: dict(c) for p in PIDS}}
        body = r"""
CAL.riskByDay = {'2026-11-16': FX.row}; CAL.riskProfile = 'BALANCED_P1';
out.heat = calHeatClass(FX.row); out.chip = calRiskChip('2026-11-16', true); out.week = calRiskWeek('2026-11-16');
CAL.month = '2026-11'; CAL.view = 'month'; CAL.up = null; CAL.upErr = null;
out.month = calMonthHtml({done:true, data:{events:[]}});
"""
        o = node_render(body, {"row": row}, tmp_path)
        assert ">LOW 19.2 · HOLD EXTREME FOMC 2026-12-09</span>" in o["chip"]
        assert "rk-MUTEDLOW rk-hx" in o["chip"] and "rk rk-LOW" not in o["chip"]
        assert o["heat"] == "hm-MUTEDLOW" and "rk rk-LOW" not in o["week"]
        cell = o["month"][o["month"].index('data-day="2026-11-16"'):]
        assert cell.split("</div>")[0].count('class="cal-hx"') == 1
        assert o["month"].count('class="cal-hx"') == 1


# ── green blocking by feed health: gate-feeding sources only ──────────────────

def _cc_health(sources, gate_not_ok=(), warns=(), others=1.0):
    cc = _cc(others=others)
    per = [{"source_id": sid, "state": st, "value": CF.HEALTH_VALUE.get(st, 0.0)} for sid, st in sources]
    v = sum(p["value"] for p in per) / len(per)
    cc["components"]["C_health"] = {"value": v, "state": "OK", "sources": per, "horizon_warnings": list(warns),
                                    "gate_feed_not_ok": CF.gate_feed_not_ok({"sources": per}, REQ_TYPES)}
    return CF.combine(cc["components"])


REQ_TYPES = ("RBI_MPC", "IN_CPI", "UNION_BUDGET", "US_FOMC", "US_CPI", "US_NFP", "IN_ELECTION_RESULT")


def _health(**states):
    return {"sources": [{"source_id": sid, "enabled": True, "registered": True, "feed_type": "html", "state": st}
                        for sid, st in states.items()], "horizon_warnings": [], "source_horizon_warnings": []}


class TestGreenBlockingByHealth:
    def test_non_gate_source_not_ok_lowers_cc_but_does_not_block_green(self):
        cc = _cc_health([("FED_FOMC", "OK"), ("BOE_MPC_DATES", "BLOCKED"), ("ECB_GC_CALENDAR", "STALE")])
        assert cc["components"]["C_health"]["value"] < 1.0 and cc["score"] >= CF.GREEN_CC_MIN
        assert cc["components"]["C_health"]["gate_feed_not_ok"] == []
        c = S.composite({**_ser(5.0), "events": []}, _sv(5.0), cc, GATE_PASS, TR, profile_id="RELAXED_P1",
                        holding=HOLD_OK)
        assert c["band"] == "LOW" and c["green_eligible"] is True and c["green_blockers"] == []

    def test_gate_feeding_source_not_ok_blocks_green(self):
        for sid in ("FED_FOMC", "BLS_SCHEDULE", "MOSPI_ARC", "RBI_MPC_SCHEDULE", "UNMAPPED_SRC"):
            cc = _cc_health([(sid, "STALE"), ("BOE_MPC_DATES", "OK")])
            assert cc["score"] >= CF.GREEN_CC_MIN
            c = S.composite({**_ser(5.0), "events": []}, _sv(5.0), cc, GATE_PASS, TR, profile_id="RELAXED_P1")
            assert c["band"] == "LOW" and c["green_eligible"] is False, sid
            assert any(b.startswith(f"source {sid} STALE feeds gate-required") for b in c["green_blockers"])

    def test_cc_below_85_blocks_green(self):
        cc = _cc(others=0.6)                                    # 55 + 45 x 0.6 = 82
        assert CF.CC_MIN <= cc["score"] < CF.GREEN_CC_MIN
        c = S.composite({**_ser(5.0), "events": []}, _sv(5.0), cc, GATE_PASS, TR, profile_id="RELAXED_P1",
                        holding=HOLD_OK)
        assert c["rule_fired"] == 5 and c["band"] == "LOW" and c["green_eligible"] is False
        assert c["green_blockers"] == ["Calendar Confidence 82.0 < 85 (not HIGH CONFIDENCE)"]

    def test_end_to_end_through_calendar_confidence(self, make_db):
        s = make_db()
        ok = S.risk_report(s, D(2026, 12, 1), sv_fn=_sv10, health=_health(FED_FOMC="OK", BOE_MPC_DATES="BLOCKED"))
        bad = S.risk_report(s, D(2026, 12, 1), sv_fn=_sv10, health=_health(FED_FOMC="BLOCKED", BOE_MPC_DATES="OK"))
        for pid in PIDS:
            assert ok["calendar_confidence"][pid]["components"]["C_health"]["value"] == 0.5
            a, b = ok["composite"][pid], bad["composite"][pid]
            assert a["band"] == b["band"] == "LOW" and a["score"] == b["score"]
            assert a["green_eligible"] is True, a["green_blockers"]
            assert b["green_eligible"] is False
            assert bad["calendar_confidence"][pid]["components"]["C_health"]["gate_feed_not_ok"][0] == {
                "source_id": "FED_FOMC", "state": "BLOCKED", "event_types": ["US_FOMC"],
                "why": "feeds a gate-required event type"}

    def test_source_event_types_match_the_fetchers(self):
        from backend.eventcal.sources import bea, bls, boe, boj, ecb, fomc, mospi, rbi
        m = CF.SOURCE_EVENT_TYPES
        assert set(m[bea.BEAReleaseDatesFetcher.source_id]) == {t for t, _ in bea.RELEASES.values()}
        assert set(m[bls.BLSScheduleFetcher.source_id]) == {"US_CPI", "US_NFP"}
        assert m[fomc.FOMCCalendarFetcher.source_id] == ("US_FOMC",)
        assert set(m[mospi.SOURCE_ID]) == {"IN_CPI", "IN_IIP", "IN_GDP"}
        assert m[rbi.SOURCE_ID] == m[rbi.RSS_SOURCE_ID] == (rbi.EVENT_TYPE,)
        for mod in (boe, boj, ecb):
            assert m[mod.SOURCE_ID] == (mod.EVENT_TYPE,)
            assert not set(m[mod.SOURCE_ID]) & set(REQ_TYPES)


# ── Stage-4 integration: the gate base-session cache is split per table ───────

def test_gate_base_sessions_new_capture_does_not_rescan_the_bhavcopy(make_db, monkeypatch):
    """A new chain_snapshot capture (every 15 min intraday) re-reads only the
    live-day list; the seconds-long fo_bhavcopy_row scan is redone only when
    fo_bhavcopy_row itself grows.  Both lists always equal the gate adapters'
    own uncached answer."""
    from sqlalchemy import text
    from backend.rules.select import BhavcopyAdapter, LiveSnapshotAdapter
    s = make_db()
    bind = s.get_bind()
    calls = {"bh": 0, "live": 0}
    bh_orig, live_orig = BhavcopyAdapter.sessions, LiveSnapshotAdapter.sessions

    def bh_count(self, *a, **k):
        calls["bh"] += 1
        return bh_orig(self, *a, **k)

    def live_count(self, *a, **k):
        calls["live"] += 1
        return live_orig(self, *a, **k)

    monkeypatch.setattr(BhavcopyAdapter, "sessions", bh_count)
    monkeypatch.setattr(LiveSnapshotAdapter, "sessions", live_count)
    monkeypatch.setattr(service, "_GATE_BASE_CACHE", {})

    def truth():
        bh = bh_orig(BhavcopyAdapter(bind, "NIFTY"))
        return bh, live_orig(LiveSnapshotAdapter(bind, "NIFTY", exchange_listing=BhavcopyAdapter(bind, "NIFTY")))

    assert service._gate_base_sessions(s, "NIFTY") == truth() and calls == {"bh": 1, "live": 1}
    assert service._gate_base_sessions(s, "NIFTY") == truth() and calls == {"bh": 1, "live": 1}   # warm
    with bind.begin() as c:                                    # a new capture on a new trading day
        c.execute(text("INSERT INTO chain_snapshot (ts_utc, ts_ist, symbol, expiry, spot, status) VALUES "
                       "('2026-12-01T09:30:00Z', '2026-12-01T15:00:00+05:30', 'NIFTY', '2026-12-08', 1.0, 'ok')"))
    got = service._gate_base_sessions(s, "NIFTY")
    assert got == truth() and D(2026, 12, 1) in got[1]
    assert calls == {"bh": 1, "live": 2}                       # bhavcopy NOT rescanned
    with bind.begin() as c:                                    # a new bhavcopy day
        c.execute(text("INSERT INTO fo_bhavcopy_row (trade_date, symbol, instrument, expiry, strike, opt_type, "
                       "traded, source_format, source_file, ingested_at) VALUES ('2026-09-02', 'NIFTY', "
                       "'OPTIDX', '2026-09-29', 0.0, 'CE', 0, 'udiff', 't', 'x')"))
    got = service._gate_base_sessions(s, "NIFTY")
    assert got == truth() and D(2026, 9, 2) in got[0]
    assert calls["bh"] == 2


# ── rule 1b review: session-own basis, pre-entry exclusion, fail-closed green ─

def _own_row(day, score, events):
    """A daily SER row: `events` = (event_type, title, impact_session, w)."""
    return {"state": "OK", "score": score, "score_lower_bound": None,
            "events": [{"event_type": t, "title": ti, "event_date": d, "impact_session": d, "w": w,
                        "cluster_key": f"{t}:{d}"} for t, ti, d, w in events]}


HOLD_SPAN6 = HOLD_SPAN + ["2026-12-08"]


def _span_daily(names, entry_score, entry_events, rbi_at):
    span = [D.fromisoformat(x) for x in names]
    rbi = ("RBI_MPC", "RBI MPC decision", names[rbi_at], 0.85)
    daily = {s: _own_row(names[j], 0.0, []) for j, s in enumerate(span)}
    # the entry row's daily SER carries look-ahead weight from the later RBI
    daily[span[0]] = _own_row(names[0], entry_score, entry_events)
    daily[span[0]]["events"].append({**_own_row(names[rbi_at], 0, [rbi])["events"][0], "w": 0.5})
    daily[span[rbi_at]] = _own_row(names[rbi_at], 85.0, [rbi])
    return span, daily


class TestRule1bReview:
    def test_minor_entry_event_is_not_promoted_by_lookahead(self):
        # IN_GDP (own 20) on the entry session; RBI MPC 3 sessions later lifts the
        # entry's look-ahead daily SER to 85 — never a 1b(i) credited to IN_GDP
        span, daily = _span_daily(HOLD_SPAN6, 85.0, [("IN_GDP", "GDP", HOLD_SPAN6[0], 0.20)], rbi_at=3)
        g = S.extreme_grade_events(span, daily)
        assert [(x["event_type"], x["position"]) for x in g] == [("RBI_MPC", "mid")]
        h = {**_holding(g), "sessions": HOLD_SPAN6, "to": HOLD_SPAN6[-1],
             "holding_period": {**_holding()["holding_period"], "state": "OK"}}
        assert S.holding_extreme(h) is None
        m = S.hold_extreme_marker(h)
        assert m["event"] == "RBI MPC" and m["impact_session"] == HOLD_SPAN6[3] and m["session_offset"] == 3
        c = S.composite(_ser(5.0), _sv(5.0), _cc(), GATE_PASS, TR, profile_id="RELAXED_P1", holding=h)
        assert c["rule_fired"] == 5 and c["hold_extreme"]["event"] == "RBI MPC" and c["green_eligible"] is False

    def test_rbi_before_exit_is_the_override_credited_to_rbi(self):
        span, daily = _span_daily(HOLD_SPAN, 90.0, [("IN_GDP", "GDP", HOLD_SPAN[0], 0.20)], rbi_at=3)   # pre-exit
        g = S.extreme_grade_events(span, daily)
        h = {**_holding(g), "holding_period": {**_holding()["holding_period"], "state": "OK"}}
        ov = S.holding_extreme(h)
        assert ov["event"]["event_type"] == "RBI_MPC" and ov["event"]["position"] == "pre_exit"
        c = S.composite(_ser(5.0), _sv(5.0), _cc(), GATE_PASS, TR, profile_id="RELAXED_P1", holding=h)
        assert c["rule_fired"] == "1b" and "RBI MPC decision on session before exit" in c["display"]

    def test_mid_hold_marker_survives_the_override(self):
        g = [_grade("2026-12-07", "exit", 4, value=95.0, t="UNION_BUDGET", title="Union Budget"),
             _grade("2026-12-03", "mid", 2)]
        c = S.composite(_ser(5.0), _sv(5.0), _cc(), GATE_PASS, TR, profile_id="RELAXED_P1", holding=_holding(g))
        assert c["rule_fired"] == "1b" and c["hold_extreme"]["text"] == "HOLD EXTREME FOMC 2026-12-03"

    def test_rbi_released_before_the_entry_instant_is_not_the_override(self, make_db):
        s = make_db()
        _v2(s, "RBI_MPC", "2026-12-04", "2026-12-04T04:30:00+00:00", decision=True, source="RBI_MPC_SCHEDULE",
            title="RBI MPC decision", recorded="2026-11-01T06:00:00+00:00")       # 10:00 IST, entry Dec 4
        r = S.risk_report(s, D(2026, 12, 4), sv_fn=_sv10)
        hp = r["horizons"]["holding_period"]
        assert hp["holding_period"]["state"] == "OK"
        assert any(x["why"].startswith("published before the 15:00 IST entry") for x in hp["exposure_ser"]["excluded"])
        assert hp["extreme_grade_events"] == []
        for pid in PIDS:
            assert r["composite"][pid]["holding_period_extreme"] is None
            assert r["composite"][pid]["rule_fired"] != "1b"

    def test_holding_period_unavailable_blocks_green(self):
        for h in (None, {"sessions": [], "holding_period": {"state": "UNAVAILABLE", "reason": "no DTE candidate"}}):
            c = S.composite({**_ser(5.0), "events": []}, _sv(5.0), _cc(), GATE_PASS, TR, profile_id="RELAXED_P1",
                            holding=h)
            assert c["band"] == "LOW" and c["green_eligible"] is False
            assert "holding period unavailable: rule 1b not evaluable" in c["green_blockers"]
        ok = S.composite({**_ser(5.0), "events": []}, _sv(5.0), _cc(), GATE_PASS, TR, profile_id="RELAXED_P1",
                         holding=HOLD_OK)
        assert ok["green_eligible"] is True

    def test_disabled_or_unregistered_gate_feeding_source_blocks_green(self, make_db):
        s = make_db()
        for extra in ({"source_id": "RBI_PRESS_RSS", "enabled": False, "registered": True, "feed_type": "rss",
                       "state": "NEVER_FETCHED"},
                      {"source_id": "BLS_SCHEDULE", "enabled": None, "registered": False, "feed_type": None,
                       "state": "UNREGISTERED"}):
            h = _health(FED_FOMC="OK")
            h["sources"].append(extra)
            r = S.risk_report(s, D(2026, 12, 1), sv_fn=_sv10, health=h)
            for pid in PIDS:
                c = r["composite"][pid]
                assert c["band"] == "LOW" and c["green_eligible"] is False, extra
                assert any(b.startswith(f"source {extra['source_id']} ") for b in c["green_blockers"])
        # a disabled NON-gate source still never blocks green
        h = _health(FED_FOMC="OK")
        h["sources"].append({"source_id": "BOE_MPC_DATES", "enabled": False, "registered": True,
                             "feed_type": "html", "state": "NEVER_FETCHED"})
        r = S.risk_report(s, D(2026, 12, 1), sv_fn=_sv10, health=h)
        assert all(c["green_eligible"] is True for c in r["composite"].values())
