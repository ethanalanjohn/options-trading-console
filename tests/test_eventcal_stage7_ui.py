"""
tests/test_eventcal_stage7_ui.py — Stage 7 frontend (CALENDAR_EVENT_RISK_SPECIFICATION.md
Stage 7 acceptance (a)) and the Stage 6 calibration criteria table.

1. The event-risk strip beside the Today card (TRADING RULES tab):
   • its own element (#tr-today-risk), its own fetches (/api/calendar/risk and
     /api/calendar/calibration) with their own error chips, started next to
     trLoadToday() and never awaited by it;
   • DISPLAY ONLY: the strip's code never touches #tr-today, and the Today
     card's HTML is byte-identical with and without the strip having loaded
     (node run of the real trLoadToday + trLoadTodayRisk);
   • per profile (RELAXED/BALANCED/STRICT, in that order) the composite chip,
     the gate-13 permission, the RISK ASSESSMENT INCOMPLETE banner and the
     HOLD EXTREME / extreme_component markers; the COMPOSITE label is
     PROVISIONAL with a "failed pre-registered calibration" tooltip when the
     recorded calibration did not pass, plus a link to the calendar page;
   • every API string is escaped.
2. The calendar page's STAGE 6 CALIBRATION table: per indicator the label AND
   every criterion's observed vs required numbers (node render on a fixture
   shaped like the live /api/calendar/calibration response), escaped; a failed
   fetch is its own chip.

Fixtures: tests/fixtures/eventcal_ui_risk_next_session.json and
tests/fixtures/eventcal_ui_calibration.json are API responses computed on a
read-only copy of the live database (see their _provenance).
"""
from __future__ import annotations

import copy
import json
import pathlib
import re
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
HTML = (ROOT / "frontend" / "index.html").read_text()
JS = HTML[HTML.find("<script>") + len("<script>"):HTML.rfind("</script>")]
CAL_JS = JS[JS.find("// ══ CALENDAR & EVENT RISK"):JS.find("// ══ TRADING RULES")]
TR_JS = JS[JS.find("// ══ TRADING RULES"):JS.find("// ── refresh all")]
RULES_PAGE = HTML[HTML.find('<div class="page" id="page-rules">'):HTML.find("JAVASCRIPT")]
CAL_PAGE = HTML[HTML.find('<div class="page" id="page-calendar">'):HTML.find("TAB: TRADING RULES")]
FIX = ROOT / "tests" / "fixtures"
RISK = json.loads((FIX / "eventcal_ui_risk_next_session.json").read_text())["payload"]
CALIB = json.loads((FIX / "eventcal_ui_calibration.json").read_text())["payload"]


def _fn(name: str) -> str:
    m = re.search(rf"(?:async\s+)?function\s+{re.escape(name)}\s*\(", JS)
    assert m, f"function {name} not found"
    nxt = re.search(r"\n(?:async\s+)?function\s+\w+\s*\(", JS[m.end():])
    return JS[m.start(): m.end() + nxt.start()] if nxt else JS[m.start():]


# ── node harness: the calendar block + the trading-rules block, DOM stubbed ──

PRELUDE = r"""
const escHtml = t => String(t ?? '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
function fmt(v, d){ return v==null ? '—' : Number(v).toFixed(d==null ? 2 : d); }
function fmtTs(s){ return s ? String(s) : '—'; }
function switchTab(n){ SWITCHED.push(n); }
const SWITCHED = [];
const window = globalThis;
const ELS = {};
function el(id){ return ELS[id] || (ELS[id] = {innerHTML:'', textContent:'', open:false}); }
let ROUTES = {};
const CALLS = [];
function api(u){
  CALLS.push(u);
  const k = Object.keys(ROUTES).find(p=>u===p);
  if(k===undefined) return new Promise(()=>{});
  const v = ROUTES[k];
  return v && v.__err ? Promise.reject(new Error(v.__err)) : Promise.resolve(JSON.parse(JSON.stringify(v)));
}
const tick = () => new Promise(r=>setTimeout(r, 0));
%CAL%
%TR%
const FX = %FX%;
const out = {};
(async ()=>{
%BODY%
console.log(JSON.stringify(out));
})().catch(e=>{ console.error(e && e.stack || e); process.exit(3); });
"""


def node_run(body: str, fx: dict, tmp_path: pathlib.Path) -> dict:
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    f = tmp_path / "h.js"
    f.write_text(PRELUDE.replace("%CAL%", CAL_JS).replace("%TR%", TR_JS)
                 .replace("%FX%", json.dumps(fx)).replace("%BODY%", body))
    rc = subprocess.run([node, str(f)], capture_output=True, text=True)
    assert rc.returncode == 0, rc.stderr
    return json.loads(rc.stdout)


RISK_URL = "/api/calendar/risk?horizons=none"
CALIB_URL = "/api/calendar/calibration"


def _risk_variant() -> dict:
    """The live payload with BALANCED made RISK_ASSESSMENT_INCOMPLETE carrying an
    extreme_component, STRICT carrying a HOLD EXTREME marker and a BLOCK whose
    reason holds markup (escaping)."""
    r = copy.deepcopy(RISK)
    b = r["composite"]["BALANCED_P1"]
    b.update({"state": "RISK_ASSESSMENT_INCOMPLETE", "score": None, "band": None,
              "display": "RISK ASSESSMENT INCOMPLETE · contains EXTREME SER 91.0", "rule_fired": 1,
              "extreme_component": {"component": "SER", "value": 91.0, "is_lower_bound": False,
                                    "text": "contains EXTREME SER 91.0"},
              "reasons": ["calendar coverage insufficient for BALANCED_P1: <img src=x onerror=alert(1)>"],
              "green_eligible": False})
    s = r["composite"]["STRICT_P1"]
    s["hold_extreme"] = {"tier": "MARKER", "event": "US_FOMC", "date": "2026-11-25",
                         "text": "HOLD EXTREME US_FOMC 2026-11-25", "detail": "FOMC on session 2026-11-26"}
    r["permissions"]["STRICT_P1"].update({"permission": "BLOCK", "gate_state": "failed",
                                          "reasons": ['US_FOMC at offset 2 "<script>x</script>"']})
    return r


# ── 1. source scan ────────────────────────────────────────────────────────────

class TestStripWiring:

    def test_card_sits_beside_the_today_card_with_its_own_element(self):
        i_today = RULES_PAGE.find('id="tr-today"')
        i_strip = RULES_PAGE.find('id="tr-today-risk"')
        i_sub = RULES_PAGE.find('id="tr-subtabs"')
        assert 0 < i_today < i_strip < i_sub                     # right after the Today card
        assert HTML.count('id="tr-today-risk"') == 1 and HTML.count('id="tr-today-risk-ts"') == 1
        assert "display only · gate 13 decides" in RULES_PAGE

    def test_own_fetches_and_error_chips_started_beside_trLoadToday(self):
        load = _fn("loadTradingRules")
        assert "trLoadToday();\n  trLoadTodayRisk();" in load
        assert "await trLoadTodayRisk" not in load and load.count("trLoadTodayRisk()") == 1
        body = _fn("trLoadTodayRisk")
        assert f"api('{RISK_URL}')" in body and f"api('{CALIB_URL}')" in body
        assert "TR.tRiskErr = e.message" in body and "TR.tCalibErr = e.message" in body
        assert "await" not in body                                 # two independent promises
        html = _fn("trTodayRiskHtml")
        assert "event risk unavailable — /api/calendar/risk:" in html
        assert "calibration unavailable — /api/calendar/calibration:" in html

    def test_strip_never_touches_the_today_card(self):
        for f in ("trLoadTodayRisk", "trRenderTodayRisk", "trTodayRiskHtml", "trTodayCompLabel",
                  "trTodayProfiles", "trOpenCalib"):
            src = _fn(f)
            assert "'tr-today'" not in src and '"tr-today"' not in src, f
            assert "/api/paper/latest" not in src and "trLoadToday(" not in src, f
        today = _fn("trLoadToday")
        today = today[:today.find("\n}\n") + 3]                   # the function itself, not the comment after it
        assert "tRisk" not in today and "calendar/risk" not in today and "tr-today-risk" not in today

    def test_inline_script_parses(self, tmp_path):
        node = shutil.which("node")
        if not node:
            pytest.skip("node not installed")
        f = tmp_path / "inline.js"
        f.write_text(JS)
        rc = subprocess.run([node, "--check", str(f)], capture_output=True, text=True)
        assert rc.returncode == 0, rc.stderr


# ── 1. node render of the strip ───────────────────────────────────────────────

STRIP_BODY = r"""
ROUTES = {'/api/calendar/risk?horizons=none': FX.risk, '/api/calendar/calibration': FX.calib};
trLoadTodayRisk();
out.loading = el('tr-today-risk').innerHTML;
await tick(); await tick(); await tick();
out.live = el('tr-today-risk').innerHTML;
out.ts = el('tr-today-risk-ts').textContent;
out.calls = CALLS.slice();
ROUTES = {'/api/calendar/risk?horizons=none': FX.variant, '/api/calendar/calibration': FX.calib};
trLoadTodayRisk(); await tick(); await tick(); await tick();
out.variant = el('tr-today-risk').innerHTML;
ROUTES = {'/api/calendar/risk?horizons=none': {__err:'500 /api/calendar/risk?horizons=none'}, '/api/calendar/calibration': FX.calib};
trLoadTodayRisk(); await tick(); await tick(); await tick();
out.riskErr = el('tr-today-risk').innerHTML;
out.riskErrTs = el('tr-today-risk-ts').textContent;
ROUTES = {'/api/calendar/risk?horizons=none': FX.risk, '/api/calendar/calibration': {__err:'503 /api/calendar/calibration'}};
trLoadTodayRisk(); await tick(); await tick(); await tick();
out.calibErr = el('tr-today-risk').innerHTML;
// no calibration row recorded -> PROVISIONAL, but not "failed"
out.noRows = trTodayRiskHtml(FX.risk, null, {rows_present:false, indicators:{}}, null);
// a VALIDATED COMPOSITE row (synthetic) still needs a gate-types-only SER day (§6)
const v = JSON.parse(JSON.stringify(FX.calib));
['SER','COMPOSITE'].forEach(k=>{ v.indicators[k].label='VALIDATED'; v.indicators[k].verdict='VALIDATED'; v.indicators[k].reason=k+' VALIDATED'; });
out.labValidatedGate = trTodayCompLabel(v, null, {ser_gate_types_only:true});
out.labValidatedMixed = trTodayCompLabel(v, null, {ser_gate_types_only:false, non_gate_types:['ECB_GC']});
trOpenCalib();
out.switched = SWITCHED.slice(); out.calibOpen = el('cal-calib-box').open;
"""


@pytest.fixture(scope="module")
def strip(tmp_path_factory):
    return node_run(STRIP_BODY, {"risk": RISK, "calib": CALIB, "variant": _risk_variant()},
                    tmp_path_factory.mktemp("strip"))


class TestStripRendered:

    def test_live_shape_three_profiles_in_order(self, strip):
        h = strip["live"]
        assert strip["calls"] == [RISK_URL, CALIB_URL]
        i = [h.find(f"<b>{p}</b>") for p in ("RELAXED", "BALANCED", "STRICT")]
        assert all(x > 0 for x in i) and i == sorted(i)
        assert h.count("MODERATE 35.6") == 3                       # the API's composite, per profile
        assert h.count('<span class="tr-st ok">ALLOW</span>') == 3   # gate 13 per profile
        assert strip["ts"] == "session 2026-11-16"
        assert "RISK ASSESSMENT INCOMPLETE" not in h and "HOLD EXTREME" not in h
        assert "display only" in strip["loading"] or "/api/calendar/risk…" in strip["loading"]

    def test_failed_calibration_label_and_link(self, strip):
        h = strip["live"]
        m = re.search(r'<span class="rk-prov" title="([^"]*)">PROVISIONAL</span>', h)
        assert m and m.group(1).startswith("failed pre-registered calibration (Stage 6): COMPOSITE PROVISIONAL")
        assert "CMP-1#RELAXED_P1" in m.group(1) and "insufficient evidence" in m.group(1)
        assert "failed pre-registered calibration</span>" in h
        assert 'onclick="trOpenCalib();return false"' in h and "calibration on the calendar page" in h
        assert 'class="rk-val"' not in h                            # never VALIDATED
        assert strip["switched"] == ["calendar"] and strip["calibOpen"] is True

    def test_incomplete_banner_markers_and_block(self, strip):
        h = strip["variant"]
        assert '<div class="alert warn"><span><b>RISK ASSESSMENT INCOMPLETE</b> — BALANCED:' in h
        assert "rk-INCOMPLETE" in h and "INCOMPLETE · contains EXTREME SER 91.0" in h
        assert "extreme component: contains EXTREME SER 91.0" in h
        assert "HOLD EXTREME US_FOMC 2026-11-25" in h and "rk-hx" in h
        assert h.count('<span class="tr-st rej">BLOCK</span>') == 1 and h.count('tr-st ok">ALLOW') == 2

    def test_every_api_string_is_escaped(self, strip):
        h = strip["variant"]
        assert "<script>" not in h and "<img" not in h
        assert "&lt;script&gt;x&lt;/script&gt;" in h and "&lt;img src=x onerror=alert(1)&gt;" in h
        assert "&quot;&lt;script&gt;" in h

    def test_error_chips_are_its_own(self, strip):
        assert strip["riskErr"].startswith('<span class="cal-err">event risk unavailable — /api/calendar/risk: 500')
        assert "the Today card and every decision are unaffected" in strip["riskErr"]
        assert strip["riskErrTs"] == "unavailable"
        c = strip["calibErr"]
        assert "calibration unavailable — /api/calendar/calibration: 503" in c
        assert "MODERATE 35.6" in c and "PROVISIONAL" in c and "rk-val" not in c   # strip still renders

    def test_no_rows_is_provisional_not_failed(self, strip):
        h = strip["noRows"]
        assert ">PROVISIONAL</span>" in h and "failed pre-registered calibration" not in h

    def test_validated_label_follows_the_display_scope(self, strip):
        assert strip["labValidatedGate"]["label"] == "VALIDATED"
        assert strip["labValidatedMixed"]["label"] == "PROVISIONAL"
        assert strip["labValidatedMixed"]["failed"] is False


TODAY_BODY = r"""
ROUTES = {'/api/paper/latest': FX.latest};
await trLoadToday(); await tick();
out.alone = el('tr-today').innerHTML;
ROUTES = {'/api/paper/latest': FX.latest, '/api/calendar/risk?horizons=none': FX.variant, '/api/calendar/calibration': FX.calib};
el('tr-today').innerHTML = '';
trLoadTodayRisk();
await trLoadToday(); await tick(); await tick(); await tick();
out.withStrip = el('tr-today').innerHTML;
out.strip = el('tr-today-risk').innerHTML;
"""

LATEST = {"latest_session": "2026-11-13", "decision_rule": "15:00 IST paper decision", "decision_time": "15:00:00",
          "paper_rule_version": 4,
          "variants": [
              {"rule_id": "IRON_CONDOR_V1_STRICT", "version": 4, "paper_active": True, "session_date": "2026-11-13",
               "decision_ts_ist": "2026-11-13T15:00:00+05:30", "status": "REJECTED_EVENT_RISK",
               "first_failed_gate": "event_risk", "reason": "FOMC in window", "signals": {}, "open_position": None},
              {"rule_id": "IRON_CONDOR_V1_RELAXED", "version": 4, "paper_active": True, "session_date": "2026-11-13",
               "decision_ts_ist": "2026-11-13T15:00:00+05:30", "status": "APPROVED", "first_failed_gate": None,
               "reason": None, "signals": {}, "open_position": None},
              {"rule_id": "IRON_CONDOR_V1_BALANCED", "version": 3, "paper_active": False,
               "session_date": "2026-11-12", "decision_ts_ist": "2026-11-12T10:00:00+05:30",
               "status": "REJECTED_IV", "first_failed_gate": "iv_premium", "reason": "low", "signals": {},
               "open_position": None}]}


def test_today_card_is_byte_identical_with_the_strip_loaded(tmp_path):
    """Display only: the Today card renders the same rows in the same order
    whether or not the strip (with a BLOCK / INCOMPLETE variant) has loaded."""
    _fn("trSignal")                                              # helpers live in the TR block
    r = node_run(TODAY_BODY, {"latest": LATEST, "variant": _risk_variant(), "calib": CALIB}, tmp_path)
    assert "<table" in r["alone"] and "Could not load" not in r["alone"]
    assert r["alone"] == r["withStrip"]
    assert r["alone"].find("IRON_CONDOR_V1_STRICT") < r["alone"].find("IRON_CONDOR_V1_RELAXED")   # API order kept
    assert "RISK ASSESSMENT INCOMPLETE" in r["strip"] and "RISK ASSESSMENT" not in r["alone"]


# ── 2. the calendar page's Stage 6 calibration table ─────────────────────────

class TestCalibrationTable:

    def test_wiring(self):
        assert 'id="cal-calib-box"' in CAL_PAGE and 'id="cal-calib"' in CAL_PAGE and 'id="cal-calib-sum"' in CAL_PAGE
        body = _fn("calLoadCalib")
        assert "api('/api/calendar/calibration')" in body and "CAL.calibErr = e.message" in body
        assert "calRenderCalib();" in body
        assert "calLoadCalib();" in _fn("loadCalendar")
        assert "uncalibrated until Stage 6" not in HTML                # stale Stage-4 wording gone

    def test_rendered_on_the_live_shape(self, tmp_path):
        body = r"""
CAL.calib = FX.calib; CAL.calibErr = null;
calRenderCalib();
out.table = el('cal-calib').innerHTML; out.sum = el('cal-calib-sum').textContent;
CAL.calib = null; CAL.calibErr = '500 /api/calendar/calibration';
calRenderCalib();
out.err = el('cal-calib').innerHTML; out.errSum = el('cal-calib-sum').textContent;
const bad = JSON.parse(JSON.stringify(FX.calib));
bad.indicators.SV.criteria[0].required = '<b>x</b>"';
bad.indicators.SV.criteria[0].detail = '<script>alert(1)</script>';
bad.indicators.SV.reason = '"><img src=x>';
out.bad = calCalibHtml(bad, null);
out.none = calCalibHtml({rows_present:false, indicators:{SER:{indicator:'SER', label:'PROVISIONAL', criteria:[], reason:'no Stage 6 calibration row recorded: uncalibrated (PROVISIONAL)', scope_note:'gate-type events only'}}}, null);
"""
        r = node_run(body, {"calib": CALIB}, tmp_path)
        t = r["table"]
        assert r["sum"] == "SER PROVISIONAL · SV PROVISIONAL · COMPOSITE PROVISIONAL · CC VALIDATED (coverage consistency only)"
        # every criterion: name, result, observed AND required numbers
        for ind in ("SER", "SV", "COMPOSITE", "CC"):
            for c in CALIB["indicators"][ind]["criteria"]:
                assert c["name"] in t, c["name"]
        assert "IC 0.035237 (required &gt;= 0.15), p 0.290500 (required &lt; 0.01), n 1157" in t
        assert "IC &gt;= 0.15 and two-sided bootstrap p &lt; 0.01" in t
        assert "ratio 1.097910 (required &gt;= 1.8)" in t and "AUC 0.537756" in t
        assert "IC -0.183101" in t and "p 0.180700" in t and "n 178" in t
        assert t.count("3 violation(s) over 10 non-empty bins, n 556") == 3
        assert t.count("NOT PASSED · insufficient evidence") == 3 and "LOW n 8 (each needs &gt;= 30)" in t
        assert t.count('<span class="tr-st rej">FAIL</span>') == 7
        assert t.count('<span class="tr-st ok">PASS</span>') == 1 and "491/491 gate-incomplete pairs" in t
        # labels: CC VALIDATED with its scope beside it, the rest PROVISIONAL; rule 1b / Tail Risk named
        assert t.count(">VALIDATED</span>") == 1 and "coverage consistency only" in t
        assert "<b>rule 1b</b> <span class=\"rk-prov\">PROVISIONAL</span>" in t and "<b>TAIL RISK</b>" in t
        assert "rowspan=\"6\"" in t                                  # COMPOSITE's six criteria under one label
        assert r["err"].startswith('<span class="cal-err">calibration status unavailable — /api/calendar/calibration: 500')
        assert r["errSum"] == "unavailable — labels PROVISIONAL"
        b = r["bad"]
        assert "<script>" not in b and "<img" not in b and "<b>x</b>" not in b
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in b and "&lt;b&gt;x&lt;/b&gt;&quot;" in b
        assert "&quot;&gt;&lt;img src=x&gt;" in b
        assert "No Stage 6 calibration row recorded" in r["none"] and ">VALIDATED</span>" not in r["none"]
