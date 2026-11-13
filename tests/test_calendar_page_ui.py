"""
tests/test_calendar_page_ui.py — Stage-3 frontend for CALENDAR & EVENT RISK
(CALENDAR_EVENT_RISK_SPECIFICATION.md §4, §5, §7 Stage 3 (c)(d)(e)).

Source scan of frontend/index.html:
  (c) exactly ONE switchTab names-array entry is added (8 → 9, 'calendar'
      appended), one tab div, one page div, one loader call;
  • the G Trading Calendar sub-tab is an alias of the new tab and its ladder
    element IDs live once, inside page-calendar (no duplicated IDs anywhere);
  • every pane fetches on its own with its own catch → error chip (a failed
    endpoint never blanks another pane);
  • risk scores do not exist until Stage 4: no /api/calendar/risk fetch, every
    risk cell is PENDING_STAGE_4, nothing renders LOW.
Static (e): every read of an instant-valued field in the calendar block and
pane (a) goes through an IST+origin helper (calTimes*/calStamp*), never raw.
Node evaluation of the calendar block itself (skipped without node):
  (e) every timestamp helper emits IST AND the origin timezone;
  (d) the NSE session an event hits is the API's impact_session (an 18:00 IST
      release shows the NEXT session), never re-derived client-side;
  • month / week / agenda render a PENDING chip per day/row, and a failed
    /upcoming never dims a weekday as a holiday.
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

    def test_no_scores_before_stage_4(self):
        assert "/api/calendar/risk" not in JS
        assert "const CAL_RISK_STATE = 'PENDING_STAGE_4';" in CAL_JS
        assert "Risk scores arrive in Stage 4." in _fn("calPendingBox")
        assert "calRiskChip()" in _fn("calMonthHtml") and "calRiskChip()" in _fn("calWeekHtml")
        assert "calRiskChip()" in _fn("calAgendaHtml")
        assert re.search(r"\bLOW\b", CAL_JS.replace("never LOW", "").replace("is not LOW", "")
                         .replace("never a number, never LOW", "")) is None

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
            "risk": {"state": "PENDING_STAGE_4", "note": "scoring not yet built (Stage 4)"}}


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

HARNESS = r"""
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
          event_hits:{profile_windows:{RELAXED_P1:1, BALANCED_P1:2, STRICT_P1:3}, risk_scoring:{state:'PENDING_STAGE_4', note:'scoring not yet built (Stage 4)'},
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
console.log(JSON.stringify(out));
"""


@pytest.fixture(scope="module")
def rendered(tmp_path_factory):
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    fx = {"fomc": FOMC,
          "events": [_event("US_FOMC:2026-12", "US_FOMC", "2026-12-09", FOMC, "2026-12-10"),
                     # 18:00 IST release on a session day → the API maps it to the NEXT session
                     _event("IN_CPI:2026-11", "IN_CPI", "2026-11-17", EVE, "2026-11-18", "PROVISIONAL"),
                     _event("BOJ_MPM:2026-12", "BOJ_MPM", "2026-11-19", None, "2026-11-19")],
          "badBasis": "javascript:alert(1)",
          "edge": EDGE_EVENTS,
          "cov": COV}
    f = tmp_path_factory.mktemp("calui") / "h.js"
    f.write_text(HARNESS.replace("%CAL%", CAL_JS).replace("%FX%", json.dumps(fx)))
    rc = subprocess.run([node, str(f)], capture_output=True, text=True)
    assert rc.returncode == 0, rc.stderr
    return json.loads(rc.stdout)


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

    def test_every_day_and_row_is_pending_never_low(self, rendered):
        m = rendered["month"]
        assert m.count(">PENDING</span>") == 42               # 6×7, one per day
        assert rendered["week"].count(">PENDING</span>") >= 7
        assert rendered["agenda"].count(">PENDING</span>") == 3
        for k in ("month", "week", "agenda", "detail"):
            assert re.search(r">\s*LOW\s*<", rendered[k]) is None, k
        assert "Risk scores arrive in Stage 4." in rendered["detail"]

    def test_failed_upcoming_never_marks_holidays(self, rendered):
        m = rendered["monthNoUp"]
        assert ">holiday<" not in m
        assert m.count(">weekend<") == 12                    # weekends still known
        assert m.count(">PENDING</span>") == 42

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
        assert r["calls"] == ["/api/calendar/events?from=2026-10-25&to=2026-12-07",
                              "/api/calendar/events?from=2026-11-12&to=2026-11-20"]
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
