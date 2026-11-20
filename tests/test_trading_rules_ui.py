"""
tests/test_trading_rules_ui.py — the TRADING RULES tab (step S6) and the
read-only endpoints it reads.

Source scan of frontend/index.html:
  • the tab exists, switchTab knows it, and every other tab is still wired
  • sub-sections A–F and the Today card, each fed by its endpoint
  • numbers come from API fields (the page reads them; it computes no
    statistic: no sum / mean / ratio of API numbers in the tab's code)
  • A6 DRAFT badge, DERIVED-EOD banner, sample-size warning, ablation toggle,
    selection that never promotes, POST with explicit equity + equity_source,
    CSV / XLSX export, reproducibility fields
  • phone width: the tab strip scrolls, the tab's grids collapse
  • `node --check` on the extracted inline script (skipped without node)

API (temp DBs and fixtures only, via tests/test_s5_experiment helpers):
  • /evaluations rows carry gate states, stored signal values and the
    deciding reason (exactly what metrics_json / reasons_json hold)
  • /exits lists the shadow marks of an experiment (and /paper/exits of the
    paper ledgers), /paper/latest the latest 10:00 paper row per variant
"""
from __future__ import annotations

import datetime as dt
import json
import pathlib
import re
import shutil
import subprocess

import pytest

from backend.rules import reports as R

ROOT = pathlib.Path(__file__).resolve().parents[1]
HTML = (ROOT / "frontend" / "index.html").read_text()
JS = HTML[HTML.find("<script>") + len("<script>"):HTML.rfind("</script>")]
PAGE = HTML[HTML.find('<div class="page" id="page-rules">'):HTML.find("JAVASCRIPT")]
TR_JS = JS[JS.find("// ══ TRADING RULES"):JS.find("// ── refresh all")]


def _fn(name: str) -> str:
    m = re.search(rf"(?:async\s+)?function\s+{re.escape(name)}\s*\(", JS)
    assert m, f"function {name} not found"
    nxt = re.search(r"\n(?:async\s+)?function\s+\w+\s*\(", JS[m.end():])
    return JS[m.start(): m.end() + nxt.start()] if nxt else JS[m.start():]


# ── 1. source scan ─────────────────────────────────────────────────────────────

class TestTabWiring:

    def test_tab_and_page_exist(self):
        assert "switchTab('rules')\">Trading Rules</div>" in HTML
        assert PAGE.startswith('<div class="page" id="page-rules">')
        assert TR_JS, "trading-rules script block missing"

    def test_switch_tab_keeps_every_other_tab(self):
        body = _fn("switchTab")
        # Stage 3 (CALENDAR_EVENT_RISK_SPECIFICATION.md §5): exactly one entry appended
        assert "['dashboard','regime','chain','ticket','positions','backtest','risk','rules','calendar']" in body
        for t in ("dashboard", "regime", "chain", "ticket", "positions", "backtest", "risk"):
            assert f"switchTab('{t}')" in HTML and f'id="page-{t}"' in HTML
        assert "if(name==='rules') loadTradingRules();" in body
        # the tab order in the strip matches the names array
        strip = re.findall(r"onclick=\"switchTab\('(\w+)'\)\"", HTML[HTML.find('<div class="tabs">'):])
        assert strip[:8] == ['dashboard', 'regime', 'chain', 'ticket', 'positions', 'backtest', 'risk', 'rules']

    @pytest.mark.parametrize("sub", list("ABCDEF"))
    def test_sub_sections(self, sub):
        assert f'id="tr-sec-{sub}"' in PAGE
        assert f"trSub('{sub}')" in PAGE

    def test_today_card(self):
        assert 'id="tr-today"' in PAGE
        body = _fn("trLoadToday")
        assert "api('/api/paper/latest')" in body
        for f in ("v.status", "v.reason", "v.session_date", "v.decision_ts_ist", "v.first_failed_gate",
                  "open_position", "decision_rule"):
            assert f in body, f
        assert "has not stored a decision yet" in body             # honest empty state


class TestSectionsReadTheApi:

    def test_a_strategy_configuration(self):
        load, render = _fn("trLoadConfig"), _fn("trRenderConfig")
        assert "api('/api/rules')" in load
        # compare defaults to the latest version (2026-11-12: two versions exist)
        assert "api('/api/rules/compare?include_ablations=true')" in load
        assert "version=1" not in load
        assert "/api/rules/${encodeURIComponent(firstPrimary)}" in load and ".template" in load
        for f in ("content_hash", "template_hash", "profile_hash", "registered_at", "validation_status",
                  "assumptions", "thresholds", "template_identical"):
            assert f in render, f
        badge = _fn("trAssumptionPill")
        assert "/DRAFT/.test(s)" in badge and ">DRAFT</span>" in badge

    def test_b_profile_comparison(self):
        body = _fn("trRenderCompare")
        for ep in ("/performance`", "/frequency`", "/funnel`"):
            assert ep in body, ep
        for f in ("stage==='APPROVED'", "completed_trades", "avg_trades_per_month", "active_months",
                  "months_in_range", "win_rate", "net_expectancy_inr", "expectancy_ci95", "ci95_low", "ci95_high",
                  "profit_factor", "max_drawdown", "max_drawdown_duration_sessions", "es95_trade_inr",
                  "costs_inr", "costs.entry", "costs.exit", "v.evidence", "selection", "promoted", "pbo"):
            assert f in body, f
        assert "el('tr-b-ablations').checked" in body and "v.kind==='primary'" in body
        assert 'id="tr-b-ablations"' in PAGE
        assert "never promotes" in PAGE

    def test_data_tier_banner(self):
        body = _fn("trRenderBanner")
        assert "x.result_label === 'DERIVED-EOD'" in body
        assert "DERIVED-EOD — decision on day d end-of-day data, execution at the next session" in body
        assert "Not execution-grade" in body
        # the decision time comes from the run's stored config (10:00 v1 / 15:00 v2)
        assert "${dt} snapshot rule" in body and "x.config" in body and "decision_time" in body
        assert "10:00" not in body.replace("10:00 (v1)", "")
        assert "x.equity_source" in body and "x.data_tier" in body

    def test_c_entry_log_paginated_per_variant(self):
        body = _fn("trEntryLog")
        assert "/evaluations?${q}" in body
        assert "q.set('rule_id', variant)" in body and "page_size:TR.pageSize" in body
        for f in ("session_date", "decision_ts_ist", "selected_dte", "s.iv_premium_volpts", "s.adx15",
                  "s.stress_prob", "s.touch_prob", "e.event_status", "e.gates", "d.gate_order", "e.status",
                  "e.reason"):
            assert f in body, f
        assert "trPager('tr-c-pager', d.page, d.total, d.page_size, 'trEntryLog')" in body
        for h in ("date", "decision ts", "DTE", "IV premium", "ADX15", "stress", "touch", "event", "gates",
                  "final status", "reason"):
            assert f"<th>{h}</th>" in PAGE, h

    def test_d_exit_log(self):
        body = _fn("trExitLog")
        assert "/api/paper/exits?${q}" in body and "/exits?${q}" in body
        for f in ("liquidation_debit_pts", "mark_pnl_inr", "stress_prob", "touch_prob", "emergency_consecutive",
                  "m.triggers", "mark_exit_reason", "position_status", "exit_reason", "net_pnl_inr", "missing_legs"):
            assert f in body, f
        assert "no shadow marks" in body                           # honest empty state

    def test_e_monthly(self):
        body = _fn("trRenderMonthly")
        assert "/monthly`" in body
        for f in ("m.month", "m.sessions", "sessions_missing_data", "m.evaluations", "m.approved", "m.entries",
                  "m.exits", "m.net_pnl_inr", "exits_with_unknown_net", "status_counts"):
            assert f in body, f

    def test_f_experiment_manager(self):
        start = _fn("trStartRun")
        assert "fetch('/api/experiments', {method:'POST'" in start
        for f in ("tier:", "from:", "to:", "body.equity", "body.equity_source", "body.rules"):
            assert f in start, f
        assert "Starting equity is required" in start             # never silently config capital
        assert 'id="tr-f-equity"' in PAGE and 'id="tr-f-eqsrc"' in PAGE
        assert re.search(r'id="tr-f-equity"[^>]*value=', PAGE) is None, "no pre-filled equity"
        repro = _fn("trRenderRepro")
        for f in ("code_git_sha", "rule_versions", "content_hash", "template_hash", "date_from", "date_to",
                  "cost_schedule_version", "equity_source", "data_sources", "forecaster_versions",
                  "export.csv?kind=${k}", "export.xlsx"):
            assert f in repro, f
        assert "['performance','frequency','funnel','trades']" in repro
        runs = _fn("trRenderRuns")
        assert "TR.inProcess" in runs and "x.status" in runs and "x.equity_source" in runs
        assert "TR.running" in _fn("trPollRuns")


class TestPageComputesNothing:

    def test_no_statistics_in_the_tab_code(self):
        flat = TR_JS.replace(" ", "")
        assert ".reduce(" not in TR_JS                             # no sums / means
        assert "Math.sqrt(" not in TR_JS and "Math.floor(" not in TR_JS and "Math.log(" not in TR_JS
        assert "costs.entry+costs.exit" not in flat               # fees shown as given (entry / exit)
        assert "wins/" not in flat and "/trades" not in flat
        # the only arithmetic is pagination (page ± 1, number of pages)
        assert TR_JS.count("Math.ceil(") == 1 and "Math.ceil((total||0)/size)" in TR_JS

    def test_no_contract_literals(self):
        assert re.search(r"\b(25|50|65|75)\s*\*|\*\s*(25|50|65|75)\b", TR_JS) is None
        assert re.search(r"/\s*365\b|\b365\s*/", TR_JS) is None


class TestPhoneWidth:

    def test_tab_strip_scrolls_and_grids_collapse(self):
        css = HTML[HTML.find("<style>"):HTML.find("</style>")]
        assert ".tabs{overflow-x:auto" in css and ".tab{white-space:nowrap}" in css
        assert "@media(max-width:700px){.page{padding:12px 16px}" in css
        assert "grid2" in PAGE and "tbl-wrap" in PAGE              # tables scroll inside their card

    def test_inline_script_parses(self, tmp_path):
        node = shutil.which("node")
        if not node:
            pytest.skip("node not installed")
        f = tmp_path / "inline.js"
        f.write_text(JS)
        rc = subprocess.run([node, "--check", str(f)], capture_output=True, text=True)
        assert rc.returncode == 0, rc.stderr


# ── 2. API (fixtures, temp DBs) ────────────────────────────────────────────────

@pytest.fixture
def forced(tmp_path):
    """A daily fixture experiment where a test double forces BALANCED approvals,
    so positions, marks and exits exist (V1 itself cannot approve on daily data)."""
    from tests.test_s5_experiment import ForceApprove, _bhav, _engine, _run
    eng = _engine(tmp_path, "s6.db")
    _bhav(eng)
    eid = _run(eng, evaluator=ForceApprove({"IRON_CONDOR_V1_BALANCED"}))
    return eng, eid


def _client(eng):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from sqlalchemy.orm import sessionmaker
    from backend.api.routes import experiments as E
    from backend.db.session import get_db
    app = FastAPI()
    app.include_router(E.router, prefix="/api")
    S = sessionmaker(bind=eng)

    def _db():
        s = S()
        try:
            yield s
        finally:
            s.close()
    app.dependency_overrides[get_db] = _db
    return TestClient(app)


def _q(eng, sql, **p):
    from sqlalchemy import text
    with eng.connect() as c:
        return [dict(r._mapping) for r in c.execute(text(sql), p)]


class TestDecisionLogApi:

    def test_evaluation_rows_mirror_stored_json(self, forced):
        eng, eid = forced
        ev = R.evaluations(eng, eid, page=1, page_size=1000, rule_id="IRON_CONDOR_V1_STRICT")
        assert ev["gate_order"] == list(R.GATE_ORDER) and ev["total"] == len(ev["evaluations"]) > 0
        stored = {r["id"]: r for r in _q(eng, "SELECT id, metrics_json, reasons_json FROM rule_evaluation "
                                              "WHERE experiment_id = :e", e=eid)}
        for row in ev["evaluations"]:
            m = json.loads(stored[row["id"]]["metrics_json"])
            # version 5 (A17): gates the rule does not have are not stored → "absent"
            from backend.rules import registry
            absent = set(registry.get_rule("IRON_CONDOR_V1_STRICT").absent_gates)      # the run's (latest) version
            assert row["gates"] == {g: (m[g]["state"] if g in m else "absent") for g in R.GATE_ORDER}
            assert {g for g in R.GATE_ORDER if g not in m} == absent
            iv = next((x for x in m["iv_premium"]["metrics"] if x["name"] == "iv_minus_forecast_rv"), {})
            assert row["signals"]["iv_premium_volpts"]["value"] == iv.get("value")
            assert row["signals"]["iv_premium_volpts"]["threshold"] == iv.get("threshold")
            assert row["signals"]["iv_premium_volpts"]["state"] == m["iv_premium"]["state"]
            assert row["signals"]["adx15"]["state"] == m["adx15"]["state"]
            assert row["event_status"]["state"] == m["event_risk"]["state"]
            reasons = json.loads(stored[row["id"]]["reasons_json"])
            first = next(x for x in reasons if x["gate"] == row["first_failed_gate"])
            assert row["reason"] == f"{first['gate']}: {first['reasons'][0]}"

    def test_approved_row_has_no_reason(self, forced):
        eng, eid = forced
        rows = R.evaluations(eng, eid, page=1, page_size=1000, rule_id="IRON_CONDOR_V1_BALANCED",
                             status="APPROVED")["evaluations"]
        assert rows and all(r["reason"] is None for r in rows)

    def test_first_reason_helper(self):
        assert R._first_reason([], None) is None
        assert R._first_reason([{"gate": "dte", "reasons": ["x"]}], None) is None
        assert R._first_reason([{"gate": "dte", "reasons": ["x"]}, {"gate": "adx15", "reasons": ["y"]}],
                               "adx15") == "adx15: y"

    def test_exit_log_lists_every_mark_of_the_experiment(self, forced):
        eng, eid = forced
        out = R.exit_log(eng, eid, page=1, page_size=1000)
        n = _q(eng, "SELECT COUNT(*) AS n FROM shadow_mark sm JOIN shadow_position sp ON sp.id = sm.position_id "
                    "WHERE sp.experiment_id = :e", e=eid)[0]["n"]
        assert out["total"] == n == len(out["marks"]) > 0
        assert out["result_label"] == "DERIVED-EOD"
        assert [m["ts_ist"] for m in out["marks"]] == sorted(m["ts_ist"] for m in out["marks"])
        closed = {p["id"]: p for p in _q(eng, "SELECT id, exit_reason FROM shadow_position WHERE experiment_id = :e "
                                              "AND status = 'closed'", e=eid)}
        exits = [m for m in out["marks"] if m["mark_exit_reason"]]
        assert exits and all(closed[m["position_id"]]["exit_reason"] == m["mark_exit_reason"] for m in exits)
        assert set(exits[0]["triggers"]) >= {"stop_a", "stop_b", "time", "profit_target", "emergency"}
        assert R.exit_log(eng, eid, rule_id="IRON_CONDOR_V1_STRICT")["total"] == 0
        p2 = R.exit_log(eng, eid, page=2, page_size=1)
        assert p2["marks"][0]["mark_id"] == out["marks"][1]["mark_id"]

    def test_unknown_experiment_is_a_report_error(self, forced):
        eng, _ = forced
        with pytest.raises(R.ReportError):
            R.exit_log(eng, "nope")

    def test_routes(self, forced):
        eng, eid = forced
        c = _client(eng)
        assert c.get(f"/api/experiments/{eid}/exits?page_size=5").json()["page_size"] == 5
        assert c.get("/api/experiments/nope/exits").status_code == 404
        ev = c.get(f"/api/experiments/{eid}/evaluations?rule_id=IRON_CONDOR_V1_BALANCED&page_size=3").json()
        assert len(ev["evaluations"]) == 3 and "gates" in ev["evaluations"][0] and "signals" in ev["evaluations"][0]
        lat = c.get("/api/paper/latest")
        assert lat.status_code == 200 and lat.json()["variants"] == [] and lat.json()["latest_session"] is None
        assert c.get("/api/paper/exits").json()["total"] == 0      # experiment marks are not paper marks


class TestPaperLatest:

    def test_latest_paper_decision_per_variant(self, tmp_path):
        from tests.test_s5_experiment import IST, TestPaperJob, _engine
        from backend.rules.paper import paper_rule_version, paper_rules, run_paper_evaluation
        eng = _engine(tmp_path, "paper_s6.db")
        job = TestPaperJob()
        # the configured paper rule version (15:00 decision since version 2, 2026-11-12)
        pv = paper_rule_version()
        assert pv == 6                       # the shipped value (v4 2026-11-12, v5 2026-11-18, v6 2026-11-20); pinned in test_rules_v6
        hh, mm, _ = (int(x) for x in paper_rules()[0].template.entry.decision_time.split(":"))
        at = dt.time(hh, mm)
        assert at == dt.time(15, 0)
        job._live_day(eng, dt.date(2026, 11, 2), at=at)
        run_paper_evaluation(eng, now=IST.localize(dt.datetime(2026, 11, 2, 15, 3)), wait_s=0)
        job._live_day(eng, dt.date(2026, 11, 3), sid0=500, at=at)
        run_paper_evaluation(eng, now=IST.localize(dt.datetime(2026, 11, 3, 15, 3)), wait_s=0)
        out = R.paper_latest(eng)
        assert out["paper_rule_version"] == pv and out["decision_time"] == "15:00:00"
        assert out["decision_rule"].startswith("15:00 IST")
        assert {v["version"] for v in out["variants"]} == {pv} and all(v["paper_active"] for v in out["variants"])
        assert out["latest_session"] == "2026-11-03"
        assert len(out["variants"]) == len(paper_rules()) and {v["session_date"] for v in out["variants"]} == {"2026-11-03"}
        stored = {r["rule_id"]: r for r in _q(eng, "SELECT rule_id, status, first_failed_gate, decision_ts_ist "
                                                    "FROM rule_evaluation WHERE mode = 'paper' AND "
                                                    "session_date = '2026-11-03'")}
        for v in out["variants"]:
            s = stored[v["rule_id"]]
            assert (v["status"], v["first_failed_gate"], v["decision_ts_ist"]) == \
                   (s["status"], s["first_failed_gate"], s["decision_ts_ist"])
            assert v["decision_ts_ist"].endswith("T15:00:00+05:30")
            assert v["open_position"] is None
            assert v["reason"] is None or v["reason"].startswith(f"{v['first_failed_gate']}: ")

    def test_old_database_without_tables(self, tmp_path):
        from sqlalchemy import create_engine
        eng = create_engine(f"sqlite:///{tmp_path / 'empty.db'}")
        assert R.paper_latest(eng)["variants"] == []
        assert R.exit_log(eng, None, mode="paper")["marks"] == []
