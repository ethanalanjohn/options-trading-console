"""
tests/test_calendar_page_ui.py — Stage-3/4 frontend for CALENDAR & EVENT RISK
(CALENDAR_EVENT_RISK_SPECIFICATION.md §4, §5, §7 Stage 3 (c)(d)(e), Stage 4).

Source scan of frontend/index.html:
  (c) exactly ONE switchTab names-array entry is added (8 → 9, 'calendar'
      appended), one tab div, one page div, one loader call;
  • the G Trading Calendar sub-tab is an alias of the new tab and its ladder
    element IDs live once, inside page-calendar (no duplicated IDs anywhere);
  • every pane fetches on its own with its own catch → error chip (a failed
    endpoint never blanks another pane);
  • Stage 4: the views read /api/calendar/risk/range and the drawer
    /api/calendar/risk, each with its own catch → error chip; no PENDING state
    is left; the only quoted 'LOW' is the band list and floor comparisons.
Static (e): every read of an instant-valued field in the calendar block and
pane (a) goes through an IST+origin helper (calTimes*/calStamp*), never raw.
Node evaluation of the calendar block itself (skipped without node):
  (e) every timestamp helper emits IST AND the origin timezone;
  (d) the NSE session an event hits is the API's impact_session (an 18:00 IST
      release shows the NEXT session), never re-derived client-side;
  • month / week / agenda render a risk chip per day/row, and a failed
    /upcoming never dims a weekday as a holiday;
  • the 5 display bands, UNKNOWN (hatched, never LOW/green, even with a LOW
    floor), RISK_ASSESSMENT_INCOMPLETE (no number) and NO_SESSION each render
    their own style; a failed /risk/range chips the risk cells only;
  • the drawer's four-indicator panel: SER explanation, SV disclaimer, Tail
    Risk registry states with no number (acceptance (c), snapshot), the
    per-profile gate-13 permission table and the horizon outlook.
"""
from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess
from collections import Counter

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
HTML = (ROOT / "frontend" / "index.html").read_text()
JS = HTML[HTML.find("<script>") + len("<script>"):HTML.rfind("</script>")]
CAL_JS = JS[JS.find("// ══ CALENDAR & EVENT RISK"):JS.find("// ══ TRADING RULES")]
CAL_PAGE = HTML[HTML.find('<div class="page" id="page-calendar">'):HTML.find("TAB: TRADING RULES")]
RULES_PAGE = HTML[HTML.find('<div class="page" id="page-rules">'):HTML.find("JAVASCRIPT")]

OLD_TABS = ['dashboard', 'regime', 'chain', 'ticket', 'positions', 'backtest', 'risk', 'rules']


def _fn(name: str) -> str:
    m = re.search(rf"(?:async\s+)?function\s+{re.escape(name)}\s*\(", JS)
    assert m, f"function {name} not found"
    nxt = re.search(r"\n(?:async\s+)?function\s+\w+\s*\(", JS[m.end():])
    return JS[m.start(): m.end() + nxt.start()] if nxt else JS[m.start():]


def _names_array() -> list[str]:
    m = re.search(r"const names=\[([^\]]*)\]", _fn("switchTab"))
    assert m
    return re.findall(r"'(\w+)'", m.group(1))


# ── (c) one and only one tab entry ────────────────────────────────────────────

class TestOneTabEntry:

    def test_names_array_gains_exactly_one_entry(self):
        names = _names_array()
        assert len(names) == len(OLD_TABS) + 1
        assert names[:len(OLD_TABS)] == OLD_TABS and names[-1] == "calendar"

    def test_one_tab_div_one_page_one_loader(self):
        strip = HTML[HTML.find('<div class="tabs">'):HTML.find("TAB: DASHBOARD")]
        tabs = re.findall(r"onclick=\"switchTab\('(\w+)'\)\"", strip)
        assert tabs == _names_array()                          # index-coupled strip order
        assert strip.count("switchTab('calendar')") == 1
        assert "CALENDAR &amp; EVENT RISK</div>" in strip
        assert HTML.count('id="page-calendar"') == 1
        assert "if(name==='calendar') loadCalendar();" in _fn("switchTab")
        assert CAL_PAGE and CAL_JS

    def test_g_subtab_is_an_alias(self):
        assert "trSub('G')" in RULES_PAGE                      # the pill stays
        assert 'id="tr-sec-G"' not in HTML                     # its pane moved, not copied
        assert "if(name==='G'){ switchTab('calendar'); return; }" in _fn("trSub")
        for i in ("tr-g-rows", "tr-g-relaxed", "tr-g-balanced", "tr-g-strict", "tr-g-dte",
                  "tr-g-horizon", "tr-g-gen", "tr-g-note", "tr-g-prov"):
            assert HTML.count(f'id="{i}"') == 1, i
            assert f'id="{i}"' in CAL_PAGE, i
        assert "trLoadCalendar();" in _fn("loadCalendar")      # pane (a) keeps its own loader

    def test_no_duplicate_static_ids(self):
        ids = Counter(re.findall(r'\sid="([^"$]+)"', HTML))
        assert [k for k, n in ids.items() if n > 1] == []


# ── independence, honesty ─────────────────────────────────────────────────────

class TestPanesAndStates:

    @pytest.mark.parametrize("loader,endpoint,err", [
        ("calLoadHealth", "api('/api/calendar/health')", "CAL.healthErr = e.message"),
        ("calLoadCoverage", "api('/api/calendar/coverage')", "CAL.covErr = e.message"),
        ("calLoadUpcoming", "api(`/api/calendar/upcoming?days=${CAL_HORIZON_DAYS}`)", "CAL.upErr = e.message"),
        ("calFetchEvents", "api(`/api/calendar/events?from=${qFrom}&to=${qTo}`)", "slot.err = e.message"),
    ])
    def test_each_pane_fetches_and_fails_on_its_own(self, loader, endpoint, err):
        body = _fn(loader)
        assert endpoint in body and "catch(e)" in body and err in body

    def test_load_calendar_fires_every_pane_without_awaiting_a_chain(self):
        body = _fn("loadCalendar")
        for c in ("calLoadHealth();", "calLoadCoverage();", "calLoadUpcoming();", "trLoadCalendar();", "calShow();"):
            assert c in body, c
        assert "await" not in body and "Promise.all" not in body

    def test_detail_fetches(self):
        assert "api(`/api/calendar/coverage?date=${iso}`)" in _fn("calOpenDay")
        assert "api(`/api/calendar/events/${encodeURIComponent(uid)}/revisions`)" in _fn("calLoadRevisions")
        assert 'target="_blank" rel="noopener noreferrer"' in _fn("calSrcLink")

    def test_stage4_risk_is_wired_with_its_own_fetches(self):
        assert "PENDING" not in HTML                           # no Stage-3 placeholder is left anywhere
        chunk = _fn("calFetchRiskChunk")
        assert "api(`/api/calendar/risk/range?from=${a}&to=${b}`)" in chunk
        assert "catch(e)" in chunk and "slot.err = e.message" in chunk
        day = _fn("calEnsureDayRisk")
        assert "api(`/api/calendar/risk?date=${iso}`)" in day and "e=>{ slot.err = e.message; }" in day
        assert "calFetchRisk(f, t)" in _fn("calShow")         # its own promise, not chained to /events
        assert "calRiskChip(iso, true)" in _fn("calMonthHtml") and "calHeatClass(" in _fn("calMonthHtml")
        assert "calRiskWeek(iso)" in _fn("calWeekHtml")
        assert "calRiskChip(e.impact_session)" in _fn("calAgendaHtml")
        assert "calRiskPanel(iso)" in _fn("calDayDetail") and "calEventRiskBox(e)" in _fn("calEventDetail")
        assert "calEnsureDayRisk(iso, true)" in _fn("calOpenDay")
        assert "const CAL_RISK_RANGE_MAX_DAYS = 62;" in CAL_JS

    def test_no_low_outside_the_band_list(self):
        """The only quoted 'LOW' in the calendar block is the band list and
        the "floor is not LOW" comparisons — no code path assigns LOW."""
        rest = (CAL_JS.replace("const CAL_BANDS = ['LOW',", "")
                .replace("!=='LOW'", ""))
        assert "'LOW'" not in rest and '"LOW"' not in rest and "rk-LOW" not in rest and "hm-LOW" not in rest

    def test_risk_legend_and_profile_selector(self):
        for b in ("LOW", "MODERATE", "ELEVATED", "HIGH", "EXTREME", "UNKNOWN", "INCOMPLETE"):
            assert f'class="rk rk-{b}"' in CAL_PAGE, b
        assert "PROVISIONAL" in CAL_PAGE and 'id="cal-risk-prof"' in CAL_PAGE
        assert "calSetRiskProfile(this.value)" in CAL_PAGE
        css = HTML[:HTML.find("</style>")]
        assert ".rk-UNKNOWN{" in css and "repeating-linear-gradient" in css[css.find(".rk-UNKNOWN{"):][:200]
        assert ".cal-cell.hm-UNKNOWN{" in css and ".cal-cell.hm-INCOMPLETE{" in css
        unk = css[css.find(".rk-UNKNOWN{"):css.find("}", css.find(".rk-UNKNOWN{"))]
        assert "--green" not in unk and "63,185,80" not in unk   # UNKNOWN is never green

    def test_coverage_banner(self):
        body = _fn("calRenderCoverage")
        assert "CALENDAR COVERAGE INCOMPLETE" in body and "CALENDAR COVERAGE UNKNOWN" in body
        assert "c.calendar_available && c.covered_through_offset >= c.max_offset" in body

    def test_three_views_and_health_states(self):
        for v in ("MONTHLY", "WEEKLY", "AGENDA"):
            assert f">{v}</button>" in CAL_PAGE
        h = _fn("calHealthDot")
        for s in ("'OK'", "'STALE'", "'NEVER_FETCHED'", "'BLOCKED'", "'PARSE_FAILED'"):
            assert s in h

    def test_no_client_side_session_mapping_or_contract_math(self):
        assert "Math." not in CAL_JS
        assert re.search(r"/\s*365\b|\b365\s*/", CAL_JS) is None
        assert "15:30" not in CAL_JS.replace("15:30 IST close", "").replace("15:30-close", "")


# ── (e) static: every rendered timestamp goes through an IST+origin helper ───

# instant-valued API fields the calendar page can show (Times objects and
# recorded UTC stamps); dates (event_date, covers_to, meeting_*) are not instants
_TS_FIELDS = ("event_ts", "decision_ts", "decision_ts_utc", "first_discovered", "last_verified",
              "known_at", "recorded_at", "fetched_at", "generated_at_utc", "generated_at_ist")
_TS_HELPERS = ("calTimes", "calTimesText", "calTimesShort", "calTimesParts", "calStamp", "calStampText")
# sort / bucketing keys read event_ts.ist without rendering it
_TS_KEY_FNS = ("calEvDay", "calEvSortKey")


class TestTimestampHelpersStatic:

    def test_e_helpers_emit_ist_and_origin(self):
        parts = _fn("calTimesParts")
        assert "IST`" in parts and "t.origin_tz" in parts and "UTC${calOffset(loc)}" in parts
        assert "(origin tz not recorded)" in parts            # no origin → says so, shows UTC
        stamp = _fn("calStampText")
        assert "IST · ${u.slice(0,10)} ${u.slice(11,16)} UTC" in stamp
        short = _fn("calTimesShort")
        assert " IST</b>" in short and "calTzShort(t.origin_tz)" in short

    def test_e_every_timestamp_reference_is_wrapped(self):
        """Every read of an instant-valued field in the calendar block — and in
        pane (a)'s loader/renderer — is either an argument to an IST+origin helper, a
        truthiness guard right before one, or a sort/bucket key."""
        key_spans = [(m.start(), m.end()) for f in _TS_KEY_FNS
                     for m in [re.search(re.escape(_fn(f)), CAL_JS)] if m]
        src = CAL_JS + "\n" + _fn("trLoadCalendar") + "\n" + _fn("trRenderCalendar")
        offenders = []
        for m in re.finditer(r"\b[\w.]+\.(%s)\b(?!_)" % "|".join(_TS_FIELDS), src):
            if any(a <= m.start() < b for a, b in key_spans):
                continue
            before = src[max(0, m.start() - 16):m.start()]
            after = src[m.end():m.end() + 6]
            wrapped = any(before.endswith(h + "(") for h in _TS_HELPERS)
            guard = re.match(r"\s*(\?|&&)", after) is not None
            cache_key = "slice(0,10) === istToday()" in src[m.end():m.end() + 40]
            if not (wrapped or guard or cache_key):
                offenders.append(src[max(0, m.start() - 40):m.end() + 20])
        assert offenders == []

    def test_e_pane_a_stamp_uses_the_same_helper(self):
        assert "generated ${calStampText(d.generated_at_ist)}" in _fn("trRenderCalendar")
        for f in ("trLoadCalendar", "trRenderCalendar"):
            assert "fmtTs(" not in _fn(f), f
        assert "fmtTs(" not in CAL_JS

    def test_g_alias_has_no_unreachable_branch(self):
        body = _fn("trSub")
        assert "if(name==='G'){ switchTab('calendar'); return; }" in body
        assert "trLoadCalendar" not in body                   # dead after the early return


# ── node: run the calendar block itself ──────────────────────────────────────

FOMC = {"utc": "2026-12-09T19:00:00+00:00", "ist": "2026-12-10T00:30:00+05:30",
        "origin_tz": "America/New_York", "origin_local": "2026-12-09T14:00:00-05:00"}
EVE = {"utc": "2026-11-17T12:30:00+00:00", "ist": "2026-11-17T18:00:00+05:30",
       "origin_tz": "Asia/Kolkata", "origin_local": "2026-11-17T18:00:00+05:30"}


def _event(uid, etype, date, ts, impact, status="CONFIRMED"):
    return {"event_uid": uid, "event_type": etype, "event_date": date, "status": status,
            "is_confirmed": status in ("CONFIRMED", "REVISED", "COMPLETED"),
            "is_provisional": status in ("TBA", "ESTIMATED", "PROVISIONAL"),
            "title": f"{etype} test", "source_id": "SRC", "source_url": "https://example.invalid/x",
            "event_ts": ts, "decision_ts": ts, "meeting_start": None, "meeting_end": None,
            "impact_session": impact,
            "provenance": {"first_discovered": "2026-11-13T10:55:30+00:00", "last_verified": None,
                           "revision_count": 1, "known_at": None, "known_at_basis": None,
                           "backfilled": False, "gate_exported": False, "source_doc_sha256": None,
                           "entered_manually": False},
            "risk": {"state": "SEE_RISK_ENDPOINT", "endpoint": "/api/calendar/risk"}}


# month 2026-11's grid is Mon 2026-10-26 .. Sun 2026-12-06; the agenda runs from 2026-11-13
_ET_EVE = {"utc": "2026-10-26T01:00:00+00:00", "ist": "2026-10-26T06:30:00+05:30",
           "origin_tz": "America/New_York", "origin_local": "2026-10-25T21:00:00-04:00"}
_ET_EVE2 = {"utc": "2026-11-13T01:00:00+00:00", "ist": "2026-11-13T06:30:00+05:30",
            "origin_tz": "America/New_York", "origin_local": "2026-11-12T20:00:00-05:00"}
EDGE_EVENTS = [
    _event("EDGE_IN:2026-10-25", "US_CPI", "2026-10-25", _ET_EVE, "2026-10-26"),     # event_date before the grid
    _event("EDGE_OUT:2026-10-25", "US_GDP", "2026-10-25", None, "2026-10-26"),       # IST date before the grid
    _event("EDGE_AG_IN:2026-11-12", "US_PCE", "2026-11-12", _ET_EVE2, "2026-11-13"),  # agenda: IST 11-13
    _event("EDGE_AG_OUT:2026-11-12", "US_FOMC", "2026-11-12", None, "2026-11-12"),   # agenda: IST 11-12
]
COV = {"decision_date": "2026-11-13", "decision_session": "2026-11-13",
       "decision_ts_utc": "2026-11-13T09:30:00+00:00", "max_offset": 3, "calendar_available": True,
       "covered_through_offset": 3, "reason": "ok", "uncovered": {}, "required_types": ["UNION_BUDGET", "US_CPI"],
       "per_type": [
           {"event_type": "UNION_BUDGET", "covered_through_offset": 3, "offsets": [],
            "covers_to": "2027-03-31", "days_until_covers_to": 138,
            "contiguous_covered_to": "2026-11-20", "days_until_contiguous_end": 7},
           {"event_type": "US_CPI", "covered_through_offset": 3, "offsets": [],
            "covers_to": "2026-12-10", "days_until_covers_to": 27,
            "contiguous_covered_to": "2026-12-10", "days_until_contiguous_end": 27},
           # a doc horizon sits beyond a gap: covers_to says 2026-12-31, nothing covers today
           {"event_type": "US_GDP", "covered_through_offset": -1, "offsets": [],
            "covers_to": "2026-12-31", "days_until_covers_to": 48,
            "contiguous_covered_to": None, "days_until_contiguous_end": None}]}

PRELUDE = r"""
const escHtml = t => String(t ?? '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
function trDash(v){ return v==null || v==='' ? '—' : escHtml(v); }
function trShortHash(h){ return h ? String(h).slice(0,12) : '—'; }
function istToday(){ return '2026-11-13'; }
const TR = {};
const CALLS = [];
function api(u){ CALLS.push(u); return new Promise(()=>{}); }      // never resolves: URL capture only
const ELS = {};
function el(id){ return ELS[id] || (ELS[id] = {innerHTML:''}); }
%CAL%
const FX = %FX%;
const out = {};
"""


def node_render(body: str, fx: dict, tmp_dir: pathlib.Path) -> dict:
    """Run the calendar block itself under node: PRELUDE + `body` (which
    fills `out`), printing `out` as JSON.  Skips without node."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    f = tmp_dir / "h.js"
    f.write_text(PRELUDE.replace("%CAL%", CAL_JS).replace("%FX%", json.dumps(fx)) + body
                 + "\nconsole.log(JSON.stringify(out));\n")
    rc = subprocess.run([node, str(f)], capture_output=True, text=True)
    assert rc.returncode == 0, rc.stderr
    return json.loads(rc.stdout)


HARNESS = r"""
out.fomc = calTimesText(FX.fomc);
out.fomcHtml = calTimes(FX.fomc);
out.fomcShort = calTimesShort(FX.fomc);
out.stamp = calStampText('2026-11-13T10:55:30+00:00');
out.stampHtml = calStamp('2026-11-13T10:55:30+00:00');
out.nullTs = calTimesText(null);
CAL.month = '2026-11'; CAL.view = 'month';
// /upcoming failed: weekdays must not be marked as holidays
CAL.up = null; CAL.upErr = '500 /api/calendar/upcoming';
out.monthNoUp = calMonthHtml({done:true, data:{events:[]}});
CAL.upErr = null;
CAL.up = {start:'2026-11-14', end:'2026-12-28', sessions:[{date:'2026-11-16', weekday:'Mon', dtes:[], candidate:null, eligible:false, calendar_unverified:false},
                                                         {date:'2026-11-18', weekday:'Wed', dtes:[], candidate:null, eligible:false, calendar_unverified:false}],
          summary:{listed_expiries:['2026-11-17'], projected_expiries:['2026-12-22']},
          event_hits:{profile_windows:{RELAXED_P1:1, BALANCED_P1:2, STRICT_P1:3}, risk_scoring:{state:'SEE_RISK_ENDPOINT', endpoint:'/api/calendar/risk'},
                      sessions:{'2026-11-16':{events:[], profiles:{RELAXED_P1:{window_sessions:1,state:'CLEAR',hit_offsets:[]},BALANCED_P1:{window_sessions:2,state:'BLOCKED',hit_offsets:[2]},STRICT_P1:{window_sessions:3,state:'UNAVAILABLE',hit_offsets:[],reason:'incomplete'}}}}}};
const slot = {done:true, data:{events:FX.events}};
out.month = calMonthHtml(slot);
out.info17 = calDayInfo('2026-11-17');
out.info16 = calDayInfo('2026-11-16');
CAL.view = 'week';
out.week = calWeekHtml(slot);
CAL.view = 'agenda';
out.agenda = calAgendaHtml(slot);
out.card = calEvCard(FX.events[1]);
CAL.byUid = {}; FX.events.forEach(e=>{ CAL.byUid[e.event_uid] = e; });
out.detail = calEventDetail(FX.events[1].event_uid);
// source links: only http(s) becomes an <a href>
out.srcJs = calSrcLink('javascript:alert(document.cookie)', 'source');
out.srcJsMixed = calSrcLink('JaVaScRiPt:alert(1)');
out.srcSpace = calSrcLink(' javascript:alert(1)');
out.srcData = calSrcLink('data:text/html,<script>alert(1)</script>', 'src');
out.srcHttps = calSrcLink('HTTPS://example.org/a?b=1&c="2"', 'src');
out.srcHttp = calSrcLink('http://example.org/');
out.revBasis = calSrcLink(FX.badBasis);
// /events fetch: one day wider each side than the view, still keyed by the view range
CAL.view = 'month'; CAL.month = '2026-11'; CAL.ev = {};
out.monthRange = calRange();
calFetchEvents(...calRange());
CAL.view = 'week'; calFetchEvents(...calRange());
out.calls = CALLS.slice(); out.evKeys = Object.keys(CAL.ev);
// edge-of-grid events placed by IST date
CAL.view = 'month';
const edge = {done:true, data:{events:FX.edge}};
out.monthEdge = calMonthHtml(edge);
CAL.view = 'agenda';
out.agendaEdge = calAgendaHtml(edge);
// coverage: the honest (contiguous) horizon is primary, covers_to secondary
out.covBlock = calCoverageBlock(FX.cov);
CAL.cov = FX.cov; CAL.covErr = null;
calRenderCoverage();
out.covChips = el('cal-cov').innerHTML;
out.replayDot = calHealthDot('REPLAY_ONLY');
// ── Stage 4: risk cells per band / state (the views' /risk/range rows) ──
CAL.view = 'month'; CAL.month = '2026-11'; CAL.sel = null;
CAL.risk = {'2026-10-26|2026-12-06': {from:'2026-10-26', to:'2026-12-06', done:true, err:null, data:{rows:[]}}};
CAL.riskByDay = FX.risk; CAL.riskProfile = 'BALANCED_P1';
out.riskMonth = calMonthHtml(slot);
out.riskChips = calChips(slot);
CAL.riskProfile = 'STRICT_P1';
out.riskMonthStrict = calMonthHtml(slot);
CAL.riskProfile = 'BALANCED_P1';
CAL.view = 'week';
out.riskWeek = calWeekHtml(slot);
CAL.view = 'agenda';
out.riskAgenda = calAgendaHtml(slot);
// a failed /risk/range: the risk cells chip, the events still render
CAL.view = 'month'; CAL.riskByDay = {};
CAL.risk = {'2026-10-26|2026-12-06': {from:'2026-10-26', to:'2026-12-06', done:true, err:'500 /api/calendar/risk/range', data:null}};
out.riskFailMonth = calMonthHtml(slot);
out.riskFailChips = calChips(slot);
// range chunking: 121 agenda days → 62 + 59
out.chunks = calChunks('2026-11-13', '2027-03-13');
// the drawer (GET /api/calendar/risk?date=)
CAL.dayRisk = {'2026-11-16': {data: FX.riskDay, err:null},
               '2026-11-17': {data:null, err:'500 /api/calendar/risk?date=2026-11-17'}};
out.panel = calRiskPanel('2026-11-16');
out.panelErrDay = calDayDetail('2026-11-17');
out.trTile = calTrTile(FX.riskDay.tail_risk);
out.svNoModule = calSvTile({state:'UNKNOWN', score:null, band:null, reasons:['Surprise Vulnerability module unavailable: x']});
"""


@pytest.fixture(scope="module")
def rendered(tmp_path_factory):
    fx = {"fomc": FOMC,
          "events": [_event("US_FOMC:2026-12", "US_FOMC", "2026-12-09", FOMC, "2026-12-10"),
                     # 18:00 IST release on a session day → the API maps it to the NEXT session
                     _event("IN_CPI:2026-11", "IN_CPI", "2026-11-17", EVE, "2026-11-18", "PROVISIONAL"),
                     _event("BOJ_MPM:2026-12", "BOJ_MPM", "2026-11-19", None, "2026-11-19")],
          "badBasis": "javascript:alert(1)",
          "edge": EDGE_EVENTS,
          "cov": COV,
          "risk": RISK_ROWS,
          "riskDay": RISK_DAY}
    return node_render(HARNESS, fx, tmp_path_factory.mktemp("calui"))


class TestRenderedByNode:

    def test_e_every_timestamp_has_ist_and_origin(self, rendered):
        r = rendered
        assert r["fomc"] == "2026-12-10 00:30 IST · 2026-12-09 14:00 ET (America/New_York, UTC-05:00)"
        assert "00:30 IST" in r["fomcHtml"] and "14:00 ET" in r["fomcHtml"]
        assert "00:30 IST" in r["fomcShort"] and "12-09 14:00 ET" in r["fomcShort"]
        # recorded instants (first_discovered, recorded_at, fetched_at): IST + their UTC clock
        assert r["stamp"] == "2026-11-13 16:25 IST · 2026-11-13 10:55 UTC"
        assert "16:25 IST" in r["stampHtml"] and "10:55 UTC" in r["stampHtml"]
        assert "date only" in r["nullTs"]                    # no fabricated time

    def test_e_agenda_and_detail_rows_show_both_zones(self, rendered):
        a = rendered["agenda"]
        assert "2026-12-10 00:30 IST" in a and "2026-12-09 14:00 ET (America/New_York" in a
        assert "2026-11-17 18:00 IST" in a and "(Asia/Kolkata, UTC+05:30)" in a
        d = rendered["detail"]
        assert "18:00 IST" in d and "Asia/Kolkata" in d and "16:25 IST" in d and "10:55 UTC" in d

    def test_d_impact_session_is_the_apis_next_session(self, rendered):
        assert "→ hits NSE session 2026-11-18" in rendered["card"]
        assert "2026-11-18 (Wed)" in rendered["detail"]
        assert "2026-11-18 <span class=\"tr-hash\">Wed</span>" in rendered["agenda"]

    def test_every_day_and_row_has_a_risk_chip_never_low_without_data(self, rendered):
        m = rendered["month"]
        assert m.count('class="cal-risk"') == 42              # 6×7, one per day
        assert m.count(">not loaded</span>") == 42            # no /risk/range yet: a state, not a band
        assert rendered["week"].count('class="cal-risk"') >= 7
        assert rendered["agenda"].count('class="cal-risk"') == 3
        for k in ("month", "week", "agenda", "detail"):
            assert re.search(r">\s*LOW\b", rendered[k]) is None, k
            assert "rk-LOW" not in rendered[k] and "hm-LOW" not in rendered[k], k
        assert "PENDING" not in json.dumps(rendered)

    def test_failed_upcoming_never_marks_holidays(self, rendered):
        m = rendered["monthNoUp"]
        assert ">holiday<" not in m
        assert m.count(">weekend<") == 12                    # weekends still known
        assert m.count('class="cal-risk"') == 42

    def test_sessions_expiries_and_gate_flags(self, rendered):
        i16, i17 = rendered["info16"], rendered["info17"]
        assert i16["session"] and not i16["closed"]
        assert i17["listed"] and i17["closed"]               # 17th absent from sessions → holiday in this fixture
        m = rendered["month"]
        assert ">holiday<" in m and 'class="cal-exp"' in m
        assert "blk B" in m                                   # BALANCED blocked on the 16th
        w = rendered["week"]
        assert 'class="cal-gate BLOCKED"' in w and 'class="cal-gate UNAVAILABLE"' in w and "@+2" in w


class TestAdversarialFollowUps:

    def test_src_link_only_links_http_urls(self, rendered):
        r = rendered
        for k in ("srcJs", "srcJsMixed", "srcSpace", "srcData", "revBasis"):
            assert "<a " not in r[k] and "href" not in r[k], (k, r[k])
            assert "not linked" in r[k], k
        assert "javascript:alert(document.cookie)" in r["srcJs"]          # shown as escaped text
        assert "&lt;script&gt;" in r["srcData"] and "<script>" not in r["srcData"]
        assert r["srcHttps"].startswith('<a href="HTTPS://example.org/a?b=1&amp;c=&quot;2&quot;"')
        assert r["srcHttp"].startswith('<a href="http://example.org/"')

    def test_events_fetch_is_one_day_wider_each_side(self, rendered):
        r = rendered
        f, t = r["monthRange"]
        assert [f, t] == ["2026-10-26", "2026-12-06"]
        assert [c for c in r["calls"] if "/events?" in c] == ["/api/calendar/events?from=2026-10-25&to=2026-12-07",
                                                             "/api/calendar/events?from=2026-11-12&to=2026-11-20"]
        # the event drawer asked once for its impact session's /risk (a slot, never a re-render loop)
        assert [c for c in r["calls"] if "/risk" in c] == ["/api/calendar/risk?date=2026-11-18"]
        assert r["evKeys"] == ["2026-10-26|2026-12-06", "2026-11-13|2026-11-19"]   # cache keyed by view range

    def test_edge_events_are_placed_by_ist_date(self, rendered):
        m, a = rendered["monthEdge"], rendered["agendaEdge"]
        cell = m[m.find('data-day="2026-10-26"'):m.find('data-day="2026-10-27"')]
        assert 'data-uid="EDGE_IN:2026-10-25"' in cell                      # ET 10-25 evening = IST 10-26
        assert 'data-uid="EDGE_OUT:2026-10-25"' not in m                    # IST 10-25: off the grid
        assert 'data-uid="EDGE_AG_IN:2026-11-12"' in a                      # IST 11-13: inside the agenda
        assert 'data-uid="EDGE_AG_OUT:2026-11-12"' not in a                 # IST 11-12: before it

    def test_coverage_shows_contiguous_horizon_first(self, rendered):
        b, c = rendered["covBlock"], rendered["covChips"]
        assert "covered to 2026-11-20 <b>7d</b>" in b
        assert 'latest doc to 2027-03-31' in b
        assert b.find("2026-11-20") < b.find("2027-03-31")
        assert "138d" not in b                                              # covers_to's day count is not primary
        assert "covered to (unbroken)" in b
        # US_CPI: both horizons agree → no secondary text
        cpi = b[b.find("US_CPI"):b.find("US_GDP")]
        assert "covered to 2026-12-10 <b>27d</b>" in cpi and "latest doc" not in cpi
        # header chips: only the short type, with the honest state first
        assert "UNION_BUDGET" not in c and "US_CPI" not in c
        assert "US_GDP not covered now <span class=\"tr-hash\">latest doc to 2026-12-31</span>" in c
        assert "covers to 2026-12-31" not in c

    def test_replay_only_is_not_green(self, rendered):
        assert rendered["replayDot"] == "never"


# ── Stage 4: fixtures in the exact /risk/range and /risk shapes ──────────────

PIDS = ("RELAXED_P1", "BALANCED_P1", "STRICT_P1")
TR_DISPLAY = "Research-only — evaluated and rejected"


def _comp(state, band=None, score=None, floor=None, lb=None):
    disp = {"OK": f"{band} ({score})", "UNKNOWN": (f"≥ {floor} (component SV unknown)" if floor and floor != "LOW"
                                                     else "UNKNOWN (component SV unknown)"),
            "RISK_ASSESSMENT_INCOMPLETE": "RISK ASSESSMENT INCOMPLETE"}[state]
    return {"state": state, "score": score, "band": band, "band_floor": floor, "score_lower_bound": lb,
            "display": disp, "rule_fired": {"OK": 5, "UNKNOWN": 3, "RISK_ASSESSMENT_INCOMPLETE": 1}[state],
            "green_eligible": state == "OK" and band == "LOW", "label": "PROVISIONAL"}


def _rrow(date, comp, *, ser=30.0, ser_state="OK", ser_band="MODERATE", sv=20.0, sv_state="OK", sv_band="MODERATE",
          strict=None):
    cps = {p: dict(comp) for p in PIDS}
    if strict is not None:
        cps["STRICT_P1"] = strict
    return {"date": date, "decision_session": date, "label": "PROVISIONAL",
            "state": comp["state"] if strict is None else "RISK_ASSESSMENT_INCOMPLETE",
            "ser": ser if ser_state == "OK" else None, "ser_band": ser_band if ser_state == "OK" else None,
            "ser_state": ser_state, "ser_lower_bound": None if ser_state == "OK" else ser, "ser_band_floor": None,
            "ser_top_event": None, "ser_reasons": [],
            "sv": sv if sv_state == "OK" else None, "sv_band": sv_band if sv_state == "OK" else None,
            "sv_state": sv_state, "sv_reason": None if sv_state == "OK" else "6 of 9 core components UNKNOWN",
            "cc": {p: {"score": 91.0, "band": "HIGH CONFIDENCE", "state": "OK"} for p in PIDS},
            "composite_by_profile": cps}


RISK_ROWS = {
    "2026-11-02": _rrow("2026-11-02", _comp("OK", "LOW", 12.0), ser=8.0, ser_band="LOW", sv=8.0, sv_band="LOW"),
    "2026-11-03": _rrow("2026-11-03", _comp("OK", "MODERATE", 25.0)),
    "2026-11-04": _rrow("2026-11-04", _comp("OK", "ELEVATED", 45.0)),
    "2026-11-05": _rrow("2026-11-05", _comp("OK", "HIGH", 65.0), strict=_comp("RISK_ASSESSMENT_INCOMPLETE")),
    "2026-11-06": _rrow("2026-11-06", _comp("OK", "EXTREME", 85.0), ser=83.0, ser_band="EXTREME"),
    "2026-11-09": _rrow("2026-11-09", _comp("UNKNOWN", floor="MODERATE", lb=30.0), sv_state="UNKNOWN"),
    # SV unknown, the known floor is the LOWEST band: still UNKNOWN, never LOW / green
    "2026-11-10": _rrow("2026-11-10", _comp("UNKNOWN", floor="LOW", lb=9.2), ser=9.2, ser_band="LOW",
                        sv_state="UNKNOWN"),
    "2026-11-11": _rrow("2026-11-11", _comp("RISK_ASSESSMENT_INCOMPLETE"), ser_state="UNKNOWN", ser=4.0,
                        sv_state="UNKNOWN"),
    "2026-11-12": {"date": "2026-11-12", "state": "UNAVAILABLE", "label": "PROVISIONAL", "ser": None,
                   "ser_band": None, "sv": None, "sv_band": None, "cc": {}, "composite_by_profile": {},
                   "reason": "RuntimeError: db locked"},
    "2026-11-13": _rrow("2026-11-13", _comp("OK", "HIGH", 66.0), ser=62.0, ser_band="HIGH"),
    "2026-11-14": {"date": "2026-11-14", "state": "NO_SESSION", "decision_session": "2026-11-16",
                   "label": "PROVISIONAL", "ser": None, "ser_band": None, "sv": None, "sv_band": None, "cc": {},
                   "composite_by_profile": {}, "reason": "not a decision session: the next decision session is "
                                                         "2026-11-16"},
    "2026-11-16": _rrow("2026-11-16", _comp("UNKNOWN", floor="LOW", lb=9.2), ser=9.2, ser_band="LOW",
                        sv_state="UNKNOWN"),
    "2026-11-17": _rrow("2026-11-17", _comp("RISK_ASSESSMENT_INCOMPLETE"), sv_state="UNKNOWN"),
    # SER EXTREME, SV unknown: the composite band is EXTREME regardless of the others (user
    # amendment of methodology §8 rule 4) — the score stays unknown, the cell is never greyed
    "2026-11-18": _rrow("2026-11-18", {**_comp("UNKNOWN", floor="EXTREME", lb=85.0), "band": "EXTREME",
                                       "extreme_components": ["SER"]},
                        ser=85.0, ser_band="EXTREME", sv_state="UNKNOWN"),
}

TR_REJECTED = {
    "state": "RESEARCH_ONLY", "value": None, "display": TR_DISPLAY, "is_composite_factor": False,
    "models": [{"model_id": mid, "version": 1, "state": "RESEARCH_ONLY", "display": TR_DISPLAY, "value": None,
                "registry_rows": [{"id": i + 1, "config_hash": "ab12cd34ef56", "status": "REJECTED",
                                   "trained_until": "2026-10-29", "criteria_failed": ["brier"]}]}
               for i, mid in enumerate(("STRESS_TRANSITION_3S_V1", "SHORT_STRIKE_TOUCH_V1", "NET_EV_PATH_V1"))],
    "rv_point_forecasts": [{"model_id": "RV_HAR_V1", "version": 1, "registry_status": None,
                            "authorised_for_display": False, "reason": "no registry row"}],
    "note": "Tail Risk is a state chip, never a composite factor: no CALIBRATED probability model "
            "(forecast_model_registry is the only source).",
}


def _hz(name, frm, to, n, *, mx=66.2, band="HIGH", lb=False):
    b = {"session": frm, "score": None if lb else mx, "score_lower_bound": mx if lb else None,
         "band": None if lb else band, "state": "UNKNOWN" if lb else "OK", "label": "PROVISIONAL"}
    return {"horizon": name, "definition": name, "label": "PROVISIONAL", "state": "UNKNOWN" if lb else "OK",
            "sessions": [frm] * n, "from": frm, "to": to,
            "max_daily_ser": {"value": mx, "band": None if lb else band, "is_lower_bound": lb, "session": frm,
                              "aggregation": "max of the daily SER over the span (never an average)"},
            "entry_ser": b, "exit_ser": b, "highest_risk_day": frm, "daily": [b],
            "high_impact_events": [{"event_type": "RBI_MPC", "event_date": "2026-11-17"}],
            "events": [], "clusters": [{"cluster_key": "RBI_MPC|2026-11-17", "impact_session": "2026-11-17",
                                        "members": ["RBI_MPC"]}],
            "counts": {"events": 2, "confirmed": 1, "provisional_or_estimated": 1, "inactive": 0},
            "exposure_ser": {"score": 89.4, "score_lower_bound": None, "band": "EXTREME", "state": "OK"},
            "data_gaps": [{"kind": "untimed_event", "event_type": "US_CPI", "event_date": "2026-11-19",
                           "detail": "time not stated: x0.95 haircut"}] if lb else []}


_G_NOTE = ("gate 13 (event_risk) only: ALLOW means the event gate passes at this session's 15:00 IST decision; "
           "the other gates still decide. The composite band never grants or withholds permission.")
RISK_DAY = {
    "decision_date": "2026-11-16", "decision_session": "2026-11-16",
    "decision_ts_ist": "2026-11-16T15:00:00+05:30", "decision_ts_utc": "2026-11-16T09:30:00+00:00",
    "label": "PROVISIONAL", "calendar_source": "event_calendar_v1",
    "band_note": "Bands are display classifications only, never trading permissions: gate 13 (event_risk) is "
                 "the sole trade arbiter.",
    "profiles": {"RELAXED_P1": 1, "BALANCED_P1": 2, "STRICT_P1": 3},
    "scheduled_event_risk": {
        "session": "2026-11-16", "label": "PROVISIONAL", "horizon_sessions": 10, "state": "OK", "score": 66.2,
        "score_raw": 66.2, "score_lower_bound": None, "band": "HIGH", "band_floor": None,
        "events": [
            {"event_type": "RBI_MPC", "title": "RBI MPC decision", "event_date": "2026-11-17",
             "impact_session": "2026-11-17", "offset": 1, "status": "CONFIRMED", "w": 0.85, "sources": ["v1", "v2"],
             "event_uid": "RBI_MPC:2026-11", "why": "B 0.85 x d(1) 1.000 x s 1.00", "flags": [],
             "base_importance": 0.85, "status_factor": 1.0, "decay": 1.0, "untimed_haircut": 1.0,
             "cluster_key": "RBI_MPC|2026-11-17"},
            {"event_type": "US_CPI", "title": "US CPI", "event_date": "2026-11-19", "impact_session": "2026-11-20",
             "offset": 4, "status": "PROVISIONAL", "w": 0.296, "sources": ["v2"], "event_uid": "US_CPI:2026-11",
             "why": "B 0.55 x d(4) 0.500 x s 0.85 x untimed 0.95", "flags": [], "base_importance": 0.55,
             "status_factor": 0.85, "decay": 0.5, "untimed_haircut": 0.95, "cluster_key": "US_CPI|2026-11-20"}],
        "clusters": [{"cluster_key": "RBI_MPC|2026-11-17", "w": 0.85}, {"cluster_key": "US_CPI|2026-11-20", "w": 0.296}],
        "reasons": [], "formula": "SER = 100 x (1 - prod_c (1 - w_c)); w_c = max member w (earnings exception)"},
    "surprise_vulnerability": {
        "indicator": "SURPRISE_VULNERABILITY", "state": "UNKNOWN", "score": None, "band": None,
        "label": "PROVISIONAL", "components": [], "drivers": [], "data_through": "2026-11-13",
        "unknown_components": [{"name": "vrp_z", "label": "VRP z-score",
                                "reason": "only 47 prior sessions of feature_snapshot.vrp_z (need 120)"}],
        "disclaimer": "Measures fragility if a shock occurs; not the probability of an unforeseen event",
        "reasons": ["6 of 9 core components UNKNOWN (more than 2 allowed, methodology §6). SV is UNKNOWN, never LOW."]},
    "tail_risk": TR_REJECTED,
    "calendar_confidence": {p: {"score": 91.0, "band": "HIGH CONFIDENCE", "profile_id": p,
                                "band_meaning": "confidence in the calendar, not a risk band: HIGH CONFIDENCE "
                                                ">= 85 · ADEQUATE 70-84 · INSUFFICIENT < 70",
                                "components": {"C_cov": {"value": 1.0, "why": "covered"},
                                               "C_fresh": {"value": 0.8, "why": "oldest check 12.6 days"}}}
                            for p in PIDS},
    "composite": {p: {**_comp("UNKNOWN", floor="HIGH", lb=66.2), "profile_id": p,
                      "reasons": ["component SV unknown: 6 of 9 core components UNKNOWN"]} for p in PIDS},
    "permissions": {
        "RELAXED_P1": {"profile_id": "RELAXED_P1", "permission": "ALLOW", "gate_state": "passed", "gate_status": None,
                       "reasons": [], "verdict": "PASS", "window_sessions": 1, "note": _G_NOTE},
        "BALANCED_P1": {"profile_id": "BALANCED_P1", "permission": "BLOCK", "gate_state": "failed",
                        "gate_status": "REJECTED_EVENT_RISK", "window_sessions": 2, "note": _G_NOTE,
                        "reasons": ["high-impact event(s) at session offset(s) [1] within 2"],
                        "verdict": "REJECTED_EVENT_RISK: high-impact event(s) at session offset(s) [1] within 2"},
        "STRICT_P1": {"profile_id": "STRICT_P1", "permission": "BLOCK", "gate_state": "unavailable",
                      "gate_status": "REJECTED_EVENT_RISK", "window_sessions": 3, "note": _G_NOTE,
                      "reasons": ["event calendar incomplete: complete through offset 2 only"],
                      "verdict": "REJECTED_EVENT_RISK: event calendar incomplete: complete through offset 2 only"}},
    "horizons": {
        "selected_day": _hz("selected_day", "2026-11-16", "2026-11-16", 1),
        "next_session": _hz("next_session", "2026-11-17", "2026-11-17", 1, mx=70.1),
        "next_3_sessions": _hz("next_3_sessions", "2026-11-17", "2026-11-19", 3, mx=70.1),
        "next_5_sessions": _hz("next_5_sessions", "2026-11-17", "2026-11-23", 5, mx=70.1),
        "next_10_sessions": _hz("next_10_sessions", "2026-11-17", "2026-11-30", 10, mx=70.1, lb=True),
        "next_14_calendar_days": _hz("next_14_calendar_days", "2026-11-17", "2026-11-30", 10, mx=70.1),
        "holding_period": {"horizon": "holding_period", "state": "UNAVAILABLE", "sessions": [], "max_daily_ser": None,
                           "data_gaps": [{"kind": "holding_period_unavailable",
                                          "detail": "no expiry at 11-17 calendar DTE on the /upcoming ladder"}],
                           "holding_period": {"state": "UNAVAILABLE",
                                              "reason": "no expiry at 11-17 calendar DTE on the /upcoming ladder"}}},
}

# acceptance (c) snapshot: the TR tile for three REJECTED S7 models (version numbers and the
# registry hash are identifiers, not values; no number is presented as a forecast)
TR_TILE_SNAPSHOT = (
    '<div class="rk-tile"><div class="rk-h">TAIL RISK <span class="rk rk-NA">RESEARCH_ONLY</span></div>\n'
    '    <div class="cal-tr-display">Research-only — evaluated and rejected</div>\n'
    '    <div class="cal-sub">S7 forecast models (registry)</div>'
    + "".join(f'<div>• <span class="tr-hash">{m} v1</span> Research-only — evaluated and rejected '
              '<span class="tr-hash">[REJECTED · failed: brier]</span></div>'
              for m in ("STRESS_TRANSITION_3S_V1", "SHORT_STRIKE_TOUCH_V1", "NET_EV_PATH_V1"))
    + '\n    <div class="cal-sub">RV point forecasts</div><div>• <span class="tr-hash">RV_HAR_V1</span> '
      'no registry row — not authorised: no registry row</div>\n'
      '    <div class="rk-why">Tail Risk is a state chip, never a composite factor: no CALIBRATED probability '
      'model (forecast_model_registry is the only source).</div></div>')


def _cell(month_html: str, iso: str) -> str:
    i = month_html.find(f'data-day="{iso}"')
    assert i >= 0, iso
    start = month_html.rfind("<div", 0, i)
    nxt = month_html.find('<div class="cal-cell', i)
    return month_html[start: nxt if nxt >= 0 else len(month_html)]


def assert_tr_tile_has_no_number(tile: str) -> None:
    """Acceptance (c): the display line is exactly the rejected text, and no
    decimal / percentage / probability number appears anywhere in the tile."""
    m = re.search(r'<div class="cal-tr-display">([^<]*)</div>', tile)
    assert m and m.group(1) == TR_DISPLAY
    assert re.search(r"\d+\.\d+|\d+\s*%|\b0\.\d|\bp\s*=", tile) is None, tile


class TestStage4RiskRender:

    @pytest.mark.parametrize("iso, band", [("2026-11-02", "LOW"), ("2026-11-03", "MODERATE"),
                                           ("2026-11-04", "ELEVATED"), ("2026-11-05", "HIGH"),
                                           ("2026-11-06", "EXTREME")])
    def test_five_bands_heat_and_chip(self, rendered, iso, band):
        c = _cell(rendered["riskMonth"], iso)
        assert f"cal-cell" in c and f" hm-{band}" in c
        assert f'class="rk rk-{band}"' in c and f">{band} " in c
        assert ">P</span>" in c and "PROVISIONAL" in c         # every score is PROVISIONAL-tagged
        assert "SER " in c and "SV " in c                      # mini values on every scored day

    def test_unknown_is_hatched_never_low_even_with_a_low_floor(self, rendered):
        m = rendered["riskMonth"]
        c9 = _cell(m, "2026-11-09")
        assert " hm-UNKNOWN" in c9 and "rk-UNKNOWN fl-MODERATE" in c9 and "≥ MODERATE" in c9
        c10 = _cell(m, "2026-11-10")
        assert " hm-UNKNOWN" in c10 and 'class="rk rk-UNKNOWN"' in c10 and ">UNKNOWN</span>" in c10
        for c in (c9, c10):
            assert "hm-LOW" not in c and "rk-LOW" not in c and re.search(r">\s*LOW\b", c) is None
            assert "SV ?" in c                                  # a missing SV is '?', never 0

    def test_incomplete_has_its_own_style_and_no_number(self, rendered):
        c = _cell(rendered["riskMonth"], "2026-11-11")
        assert " hm-INCOMPLETE" in c and 'class="rk rk-INCOMPLETE"' in c and ">INCOMPLETE</span>" in c
        assert "hm-LOW" not in c and "rk-LOW" not in c
        chip = c[c.find('class="rk rk-INCOMPLETE"'):]
        assert re.match(r'class="rk rk-INCOMPLETE"[^>]*>INCOMPLETE</span>', chip)

    def test_no_session_and_unavailable_days(self, rendered):
        m = rendered["riskMonth"]
        c14 = _cell(m, "2026-11-14")
        assert ">no session</span>" in c14 and "hm-" not in c14 and "2026-11-16" in c14
        c12 = _cell(m, "2026-11-12")
        assert 'class="rk rk-ERR"' in c12 and ">UNAVAILABLE</span>" in c12 and "hm-" not in c12

    def test_extreme_component_with_unknown_sv_is_extreme_never_grey(self, rendered):
        c = _cell(rendered["riskMonth"], "2026-11-18")
        assert " hm-EXTREME" in c and "hm-UNKNOWN" not in c
        assert 'class="rk rk-EXTREME rk-part"' in c and ">EXTREME ?</span>" in c   # band shown, score unknown
        assert "SER 85.0 · SV ?" in c and "rk-LOW" not in c and "hm-LOW" not in c
        w = rendered["riskWeek"]
        col = w[w.find("Wed 18 Nov"):w.find("Thu 19 Nov")]
        assert col.count('class="rk rk-EXTREME rk-part"') == 3 and "rk-UNKNOWN\" title=\"≥" not in col

    def test_profile_selector_drives_the_heat(self, rendered):
        b, s = _cell(rendered["riskMonth"], "2026-11-05"), _cell(rendered["riskMonthStrict"], "2026-11-05")
        assert " hm-HIGH" in b and " hm-INCOMPLETE" in s

    def test_week_shows_ser_sv_and_every_profile(self, rendered):
        w = rendered["riskWeek"]
        assert '<span class="rk rk-HIGH">SER 62.0 HIGH</span>' in w           # 2026-11-13
        assert "SV ≥" not in w and ">SV UNKNOWN</span>" in w                     # SV missing: UNKNOWN, no number
        for name in ("RELAXED", "BALANCED", "STRICT"):
            assert f">{name}</span>" in w
        assert 'class="rk rk-INCOMPLETE"' in w
        # 2026-11-16: a KNOWN SER of 9.2 is LOW, but its composite (SV unknown) is UNKNOWN on every
        # profile — so the LOW chip is neutral, never green (MEDIUM-1)
        col = w[w.find("Mon 16 Nov"):w.find("Tue 17 Nov")]
        assert col.count("rk-LOW") == 0 and '<span class="rk rk-MUTEDLOW">SER 9.2 LOW</span>' in col
        assert col.count('rk rk-UNKNOWN" title="UNKNOWN (component SV unknown)') == 3

    def test_agenda_rows_show_their_session_risk(self, rendered):
        a = rendered["riskAgenda"]
        assert a.count('class="cal-risk"') == 3 and "session risk" in a

    def test_failed_range_chips_the_risk_cells_only(self, rendered):
        m, chips = rendered["riskFailMonth"], rendered["riskFailChips"]
        assert m.count(">risk n/a</span>") == 42 and "hm-" not in m
        assert 'class="cal-ev-dot' in m                                         # events still render
        assert "event risk unavailable — /api/calendar/risk/range: 500" in chips
        assert "events unavailable" not in chips

    def test_range_chunks_are_bounded(self, rendered):
        assert rendered["chunks"] == [["2026-11-13", "2027-01-13"], ["2027-01-14", "2027-03-13"]]


class TestStage4Drawer:

    def test_ser_explanation(self, rendered):
        p = rendered["panel"]
        assert ("SCHEDULED EVENT RISK: HIGH — RBI MPC decision next session; US CPI in 4 sessions (PROVISIONAL)"
                in p)
        assert '<span class="rk rk-HIGH">SER 66.2 HIGH</span>' in p and "PROVISIONAL" in p

    def test_sv_tile_shows_the_disclaimer(self, rendered):
        p = rendered["panel"]
        assert "SURPRISE VULNERABILITY: UNKNOWN" in p and ">SV UNKNOWN</span>" in p
        assert '<div class="rk-disc">Measures fragility if a shock occurs; not the probability of an unforeseen ' \
               'event</div>' in p
        assert "only 47 prior sessions" in p
        # SV module missing: the disclaimer is still shown, the value is UNKNOWN
        n = rendered["svNoModule"]
        assert "Measures fragility if a shock occurs; not the probability of an unforeseen event" in n
        assert ">SV UNKNOWN</span>" in n and "rk-LOW" not in n

    def test_c_tail_risk_tile_snapshot_no_number(self, rendered):
        tile = rendered["trTile"]
        assert tile == TR_TILE_SNAPSHOT
        assert_tr_tile_has_no_number(tile)
        assert tile in rendered["panel"]

    def test_permission_table_per_profile_with_every_reason(self, rendered):
        p = rendered["panel"]
        t = p[p.find("per-profile permission"):p.find("horizon outlook")]
        assert t.count('<span class="tr-st ok">ALLOW</span>') == 1
        assert t.count('<span class="tr-st rej">BLOCK</span>') == 2
        assert "high-impact event(s) at session offset(s) [1] within 2" in t
        assert "event calendar incomplete: complete through offset 2 only" in t
        assert "≥ HIGH" in t and "rk-UNKNOWN fl-HIGH" in t and "rk-LOW" not in t
        assert "never grants or withholds permission" in t

    def test_cc_tile_uses_confidence_wording(self, rendered):
        p = rendered["panel"]
        t = p[p.find("CALENDAR CONFIDENCE"):]
        assert ">91.0 HIGH CONFIDENCE</span>" in t
        assert not re.search(r"91\.0 (LOW|MODERATE|ELEVATED|HIGH|EXTREME)</span>", t)

    def test_horizon_outlook_table(self, rendered):
        p = rendered["panel"]
        h = p[p.find("horizon outlook"):]
        for lab in ("selected day", "next session", "next 3 sessions", "next 5 sessions", "next 10 sessions",
                    "next 14 calendar days", "holding period"):
            assert f"<b>{lab}</b>" in h, lab
        assert "never an average" in h
        assert "rk-UNKNOWN" in h and "≥70.1 UNKNOWN" in h                      # a lower bound is labelled
        assert "1 gap(s)" in h and "no expiry at 11-17 calendar DTE" in h
        assert '<span class="rk rk-EXTREME"> 89.4 EXTREME</span>' in h                # held-to-exit exposure

    def test_risk_failure_is_isolated_to_the_risk_pane(self, rendered):
        d = rendered["panelErrDay"]
        assert "event risk unavailable — /api/calendar/risk: 500" in d
        assert "gate event window at this session" in d and "calendar coverage for this decision date" in d
