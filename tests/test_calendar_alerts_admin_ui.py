"""
tests/test_calendar_alerts_admin_ui.py — Part 12 alerts panel + tab badge and
Part 13 admin pane on the CALENDAR & EVENT RISK page (frontend/index.html).

Static scan:
  * the tab gains only an id (badge via a data attribute + CSS); its label,
    the names array and the one-tab-entry invariants are untouched;
  * the alerts panel (level filter, history toggle, acknowledge) and the
    admin pane (local-only notice, sources, conflicts, manual form, audit)
    live inside page-calendar; every loader has its own fetch + error chip;
    the badge polls on its own; delivery is in-app only (no Notification,
    service worker, mailto or external endpoint).
Node evaluation of the calendar block itself (skipped without node):
  * every external string is escaped (titles, messages, kinds, source names,
    operators, reasons, payload JSON, uids in attributes); only http(s)
    links become <a href>; stamps render IST + UTC, event instants IST +
    origin;
  * acknowledged rows show their stamp and no button; the badge text / title;
  * the source list's toggle / verify buttons by state; conflicts and a
    manual override of an official value side by side;
  * the manual form's prefill (from the latest revision snapshot, verbatim)
    and body / client checks; calPost surfaces the server's refusal detail.
"""
from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess

import pytest

from tests.test_calendar_page_ui import CAL_JS, CAL_PAGE, HTML, JS, PRELUDE, _fn

ADMIN_JS = CAL_JS[CAL_JS.find("// ══ Part 12 ALERTS"):]
INIT = JS[JS.rfind("// ── init"):]

XSS = '<img src=x onerror="alert(1)">'
XSS2 = '"><svg onload=alert(2)>'


# ── static ────────────────────────────────────────────────────────────────────

class TestStatic:

    def test_tab_badge_is_an_attribute_not_a_new_tab(self):
        strip = HTML[HTML.find('<div class="tabs">'):HTML.find("TAB: DASHBOARD")]
        assert strip.count('id="tab-calendar"') == 1
        assert "CALENDAR &amp; EVENT RISK</div>" in strip and strip.count("switchTab('calendar')") == 1
        css = HTML[:HTML.find("</style>")]
        assert ".tab[data-badge]::after{content:attr(data-badge)" in css
        body = _fn("calSetBadge")
        assert "el('tab-calendar')" in body and "setAttribute('data-badge'" in body

    def test_badge_polls_on_its_own(self):
        assert "calLoadAlertCount();" in INIT and "setInterval(calLoadAlertCount, 60*1000);" in INIT
        cnt = _fn("calLoadAlertCount")
        assert "api('/api/calendar/alerts/count')" in cnt and "catch(e)" in cnt

    def test_alerts_panel_markup(self):
        for i in ('id="cal-alerts-box"', 'id="cal-alerts"', 'id="cal-alerts-level"', 'id="cal-alerts-ack"',
                  'id="cal-alerts-sum"'):
            assert CAL_PAGE.count(i) == 1, i
        sel = CAL_PAGE[CAL_PAGE.find('id="cal-alerts-level"'):CAL_PAGE.find("</select>", CAL_PAGE.find('id="cal-alerts-level"'))]
        assert [o for o in re.findall(r'<option value="(\w*)"', sel)] == ["", "INFO", "WARN", "CRITICAL"]
        assert "In-app only" in CAL_PAGE and "No e-mail, push or external service" in CAL_PAGE

    def test_admin_pane_markup(self):
        for i in ("cal-admin-box", "cal-adm-op", "cal-adm-reason", "cal-adm-msg", "cal-adm-sources",
                  "cal-adm-conflicts", "cal-adm-audit", "cal-man", "cal-man-cur", "cal-man-result",
                  "cal-man-action", "cal-man-uid", "cal-man-cat", "cal-man-type", "cal-man-date", "cal-man-status",
                  "cal-man-title", "cal-man-ts", "cal-man-dts", "cal-man-tz", "cal-man-ms", "cal-man-me",
                  "cal-man-basis", "cal-man-ann"):
            assert HTML.count(f'id="{i}"') == 1 and f'id="{i}"' in CAL_PAGE, i
        assert "127.0.0.1" in CAL_PAGE and "no login or user accounts" in CAL_PAGE
        assert "refuse any non-loopback client" in CAL_PAGE and "not authenticated" in CAL_PAGE
        assert "ontoggle=\"if(this.open) calLoadAdmin()\"" in CAL_PAGE
        acts = CAL_PAGE[CAL_PAGE.find('id="cal-man-action"'):CAL_PAGE.find("</select>", CAL_PAGE.find('id="cal-man-action"'))]
        assert re.findall(r'<option value="(\w+)"', acts) == ["create", "correct", "confirm", "cancel"]
        ids = {"cal-man-" + x for x in ("action", "uid", "cat", "type", "date", "status", "title", "ts", "dts", "tz",
                                        "ms", "me", "basis", "ann")}
        assert set(re.findall(r"'(cal-man-\w+)'", ADMIN_JS[ADMIN_JS.find("const CAL_MAN_IDS"):
                                                               ADMIN_JS.find("const CAL_MAN_ACTIONS")])) == ids

    @pytest.mark.parametrize("loader,endpoint,err", [
        ("calLoadAlerts", "api('/api/calendar/alerts' + calAlertsQuery())", "CAL.alertsErr = e.message"),
        ("calAdmLoadSources", "api('/api/calendar/admin/sources')", "CAL.adm.sourcesErr = e.message"),
        ("calAdmLoadConflicts", "api('/api/calendar/admin/conflicts')", "CAL.adm.conflictsErr = e.message"),
        ("calAdmLoadAudit", "api('/api/calendar/admin/audit?limit=50')", "CAL.adm.auditErr = e.message"),
    ])
    def test_each_pane_fetches_and_fails_on_its_own(self, loader, endpoint, err):
        body = _fn(loader)
        assert endpoint in body and "catch(e)" in body and err in body

    def test_load_calendar_fires_the_alert_panes_without_a_chain(self):
        body = _fn("loadCalendar")
        assert "calLoadAlerts(); calLoadAlertCount();" in body
        assert "await" not in body and "Promise.all" not in body

    def test_writes_go_to_the_documented_routes(self):
        assert "calPost(`/api/calendar/alerts/${encodeURIComponent(id)}/ack`, {})" in _fn("calAck")
        assert "calPost(`/api/calendar/admin/sources/${encodeURIComponent(sid)}/enabled`" in _fn("calAdmToggle")
        assert "calPost(`/api/calendar/admin/sources/${encodeURIComponent(sid)}/verify`" in _fn("calAdmVerify")
        assert "calPost('/api/calendar/manual', body)" in _fn("calManualSubmit")
        for f in ("calAdmToggle", "calAdmVerify"):
            assert "calAdmNeedWho()" in _fn(f), f

    def test_in_app_only(self):
        for bad in ("new Notification", "Notification.requestPermission", "serviceWorker", "PushManager",
                    "mailto:", "sendBeacon", "WebSocket("):
            assert bad not in HTML, bad
        assert "fetch(" not in ADMIN_JS.replace("await fetch(path,", "")      # one fetch, in calPost, same origin
        assert "http" not in _fn("calPost")

    def test_links_and_stamps_go_through_the_helpers(self):
        assert "calSrcLink(l && l.url" in _fn("calAlertLinks")
        assert "calStamp(a.first_seen)" in _fn("calAlertRow") and "calStamp(a.acknowledged_at)" in _fn("calAlertRow")
        assert "innerHTML" not in _fn("calAlertRow")


# ── node ──────────────────────────────────────────────────────────────────────

def run_node(body: str, fx: dict, tmp: pathlib.Path) -> dict:
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    f = tmp / "a.js"
    f.write_text(PRELUDE.replace("%CAL%", CAL_JS).replace("%FX%", json.dumps(fx))
                 + "\n(async () => {\n" + body + "\n})().then(() => console.log(JSON.stringify(out)),"
                 " e => { console.error(e && e.stack || e); process.exit(3); });\n")
    rc = subprocess.run([node, str(f)], capture_output=True, text=True)
    assert rc.returncode == 0, rc.stderr
    return json.loads(rc.stdout)


FOMC_TS = {"utc": "2026-12-09T19:00:00+00:00", "ist": "2026-12-10T00:30:00+05:30",
           "origin_tz": "America/New_York", "origin_local": "2026-12-09T14:00:00-05:00"}
FOMC_TS2 = {"utc": "2026-12-10T19:00:00+00:00", "ist": "2026-12-11T00:30:00+05:30",
            "origin_tz": "America/New_York", "origin_local": "2026-12-10T14:00:00-05:00"}

ALERTS = {"min_level": "WARN", "configured_min_level": "WARN", "levels": ["INFO", "WARN", "CRITICAL"],
          "include_acknowledged": True, "count": 3, "unacknowledged": 2,
          "delivery": "in-app only (this panel and the tab badge); no e-mail, push or external service",
          "alerts": [
              {"id": 3, "kind": "RISK_CLUSTER", "level": "CRITICAL", "dedup_key": "k3",
               "first_seen": "2026-12-08T04:30:00+00:00", "title": "Cluster " + XSS, "message": "msg <script>x</script>",
               "payload": {"note": "</pre><script>alert(3)</script>", "revisions_endpoint": "/api/x"},
               "links": [{"label": "Fed " + XSS2, "url": "https://www.federalreserve.gov/a?b=1&c=2"},
                         {"label": "evil", "url": "javascript:alert(4)"}],
               "event_uid": 'US_FOMC:2026-12"><b>', "run_trigger": "eventcal_refresh:<u>cron</u>",
               "acknowledged_at": None, "acknowledged": False},
              {"id": 2, "kind": "HIGH_IMPACT_APPROACHING", "level": "WARN", "dedup_key": "k2",
               "first_seen": "2026-12-08T04:31:00+00:00", "title": "FOMC inside BALANCED", "message": "m",
               "payload": {}, "links": [], "event_uid": None, "run_trigger": "cron",
               "acknowledged_at": None, "acknowledged": False},
              {"id": 1, "kind": "<i>KIND</i>", "level": "<b>WARN</b>", "dedup_key": "k1",
               "first_seen": "2026-12-07T04:30:00+00:00", "title": "old", "message": "m", "payload": {},
               "links": [], "event_uid": None, "run_trigger": "cron",
               "acknowledged_at": "2026-12-07T06:00:00+00:00", "acknowledged": True}]}

SOURCES = {"generated_at_utc": "2026-12-08T04:30:00+00:00", "local_only": True, "note": "local",
           "disabled_sources": ["BLS_SCHEDULE"], "config_path": "/x/config.toml",
           "toggle_semantics": "writes config.toml; never deletes data.",
           "sources": [
               {"source_id": "BLS_SCHEDULE", "name": "BLS " + XSS, "tier": 1, "feed_type": "html",
                "refresh_cadence": "weekly", "state": "DISABLED", "state_reason": "operator switch",
                "last_fetch": {"fetched_at": "2026-12-01T06:00:00+00:00", "outcome": "ok", "error": None},
                "last_success": {"fetched_at": "2026-12-01T06:00:00+00:00"}, "config_disabled": True,
                "enabled_origin": "config.toml [eventcal] disabled_sources", "url": "https://www.bls.gov/",
                "feeds": ["BLS_SCHEDULE/cpi"], "verifiable": False, "manual": False,
                "last_verify_run": None, "last_toggle": {"id": 1, "action": "source_disable", "entered_by": "manual:<b>op</b>",
                                                         "recorded_at": "2026-12-08T04:00:00+00:00"}},
               {"source_id": 'FED"><x>', "name": "Fed", "tier": 1, "feed_type": "html", "refresh_cadence": "weekly",
                "state": "OK", "state_reason": None, "last_fetch": None, "last_success": None,
                "config_disabled": False, "enabled_origin": "default", "url": "javascript:alert(5)", "feeds": ["FED"],
                "verifiable": True, "manual": False,
                "last_verify_run": {"started_at": "x", "finished_at": "2026-12-08T03:00:00+00:00", "outcome": "ok",
                                    "trigger": "manual"}, "last_toggle": None},
               {"source_id": "MANUAL_OPEC", "name": "OPEC", "tier": 1, "feed_type": "manual", "refresh_cadence": "manual",
                "state": "NEVER_FETCHED", "state_reason": "manual source", "last_fetch": None, "last_success": None,
                "config_disabled": False, "enabled_origin": "default", "url": None, "feeds": [], "verifiable": False,
                "manual": True, "last_verify_run": None, "last_toggle": None}]}

SIDE_OFF = {"event_uid": "US_FOMC:2026-12", "event_date": "2026-12-09", "source_id": "FED_FOMC", "status": "REVISED",
            "tier": 1, "manual": False, "revision_seq": 3, "recorded_at": "2026-12-03T06:00:00+00:00",
            "entered_by": "fetcher:FED_FOMC", "title": "FOMC", "source_url": "https://www.federalreserve.gov/x",
            "event_ts": None, "decision_ts": FOMC_TS, "change_kind": "date_change"}
SIDE_MAN = {**SIDE_OFF, "event_date": "2026-12-10", "source_id": "MANUAL_FED", "manual": True, "revision_seq": 2,
            "entered_by": "manual:" + XSS, "title": "moved " + XSS2, "decision_ts": FOMC_TS2,
            "source_url": "javascript:alert(6)", "change_kind": "manual_correction"}
CONFLICTS = {"count": 1, "resolution": "never closed by time",
             "conflicts": [{"conflict_key": "k", "event_type": "US_FOMC", "kind": "date_disagreement",
                            "within_head": True, "a": SIDE_OFF, "b": SIDE_MAN, "recorded": False, "opened_at": None,
                            "still_detected": True}]}

OVERRIDE = {"flag": "MANUAL_OVERRIDE_OF_OFFICIAL", "differs": ["event_date", "decision_ts_utc"],
            "manual": {"event_date": "2026-12-10", "status": "REVISED", "title": "t", "event_ts": None,
                       "decision_ts": FOMC_TS2, "source_id": "MANUAL_FED", "source_url": "https://www.federalreserve.gov/n",
                       "revision_seq": 2, "entered_by": "manual:ethan", "recorded_at": "2026-12-02T06:00:00+00:00",
                       "meeting_start": None, "meeting_end": None},
            "official": {"event_date": "2026-12-09", "status": "CONFIRMED", "title": "t", "event_ts": None,
                         "decision_ts": FOMC_TS, "source_id": "FED_FOMC", "source_url": "https://www.federalreserve.gov/x",
                         "revision_seq": 1, "entered_by": "fetcher:FED_FOMC", "recorded_at": "2026-12-01T06:00:00+00:00",
                         "meeting_start": None, "meeting_end": None},
            "precedence": "the official value is kept and shown <never lost>"}

AUDIT = {"note": "local-only", "audit": [
    {"id": 1, "recorded_at": "2026-12-08T04:00:00+00:00", "action": "source_disable", "target": "BLS_SCHEDULE",
     "entered_by": "manual:op", "previous_value": {"enabled": True, "disabled_sources": []},
     "new_value": {"enabled": False, "disabled_sources": ["<BLS>"]}, "reason": "page " + XSS}]}

SNAP_OFF = {"event_type": "US_FOMC", "event_date": "2026-12-09", "status": "REVISED", "title": "FOMC statement",
            "source_id": "FED_FOMC", "source_url": "https://www.federalreserve.gov/x", "event_ts": None,
            "decision_ts": FOMC_TS, "event_ts_utc": None, "decision_ts_utc": "2026-12-09T19:00:00+00:00",
            "origin_tz": "America/New_York", "meeting_start": "2026-12-08", "meeting_end": "2026-12-09",
            "revision_seq": 3}

HARNESS = r"""
out.alerts = calAlertsHtml(FX.alerts, null, null);
out.alertsErr = calAlertsHtml(null, '500 /api/calendar/alerts', null);
out.alertsLoading = calAlertsHtml(null, null, null);
out.alertsAckErr = calAlertsHtml(FX.alerts, null, '403 local-only');
out.alertsEmpty = calAlertsHtml({...FX.alerts, alerts:[], include_acknowledged:false}, null, null);
// badge
const T = {attrs:{}, title:'', setAttribute(k, v){ this.attrs[k] = v; }, removeAttribute(k){ delete this.attrs[k]; }};
ELS['tab-calendar'] = T;
calSetBadge(3, 'WARN', null); out.badge3 = {...T.attrs}; out.badgeTitle = T.title;
calSetBadge(0, 'WARN', null); out.badge0 = {...T.attrs};
calSetBadge(150, 'WARN', null); out.badge150 = {...T.attrs};
calSetBadge(null, null, '500 /api/calendar/alerts/count'); out.badgeErr = {...T.attrs}; out.badgeErrTitle = T.title;
out.badgeTexts = [calBadgeText(null), calBadgeText(0), calBadgeText(-1), calBadgeText('7'), calBadgeText(100)];
// the filter query
ELS['cal-alerts-level'] = {value:'CRITICAL'}; ELS['cal-alerts-ack'] = {checked:false};
out.q1 = calAlertsQuery();
ELS['cal-alerts-level'] = {value:''}; ELS['cal-alerts-ack'] = {checked:true};
out.q2 = calAlertsQuery();
// admin panes
out.sources = calAdminSourcesHtml(FX.sources, null);
out.sourcesErr = calAdminSourcesHtml(null, '500 x');
out.conflicts = calConflictsHtml(FX.conflicts, null);
out.conflictsNone = calConflictsHtml({count:0, conflicts:[]}, null);
out.conflictsErr = calConflictsHtml(null, '500 y');
out.override = calManualOverrideHtml(FX.override);
out.overrideNone = calManualOverrideHtml(null);
out.audit = calAuditHtml(FX.audit, null);
out.auditErr = calAuditHtml(null, '500 z');
// the revision drawer carries the override box
CAL.revs['U'] = {open:true, err:null, data:{revision_count:0, revisions:[], manual_override:FX.override}};
out.revs = calRevisionsHtml('U');
// the event drawer's admin shortcuts
out.links = calManualLinks('US_FOMC:"><b>x');
// manual form: prefill + body
out.preConfirm = calManualPrefill(FX.snap, 'US_FOMC:2026-12', 'confirm');
out.preCancel = calManualPrefill(FX.snap, 'US_FOMC:2026-12', 'cancel');
out.preCorrect = calManualPrefill({...FX.snap, source_id:'MANUAL_FED', status:'ESTIMATED'}, 'U2', 'correct');
out.bodyEmpty = calManualBody({action:'confirm', status:'CANCELLED'}, {});
out.bodyJs = calManualBody({...out.preConfirm, basis_url:'javascript:alert(1)'}, {entered_by:'op', reason:'r'});
out.bodyOk = calManualBody({...out.preConfirm, basis_url:' https://www.federalreserve.gov/n '}, {entered_by:'op', reason:'Fed notice'});
out.bodyCreate = calManualBody({...out.preCorrect, action:'create', basis_url:'https://x.org/'}, {entered_by:'op', reason:'r'});
out.current = calManualCurrentHtml(FX.snap, 'US_FOMC:2026-12');
out.result = calManualResultHtml({event:{event_uid:'U'}, revision:{revision_seq:2, change_kind:'manual_correction',
  entered_by:'manual:op', recorded_at:'2026-12-02T06:00:00+00:00', change_note:JSON.stringify({user_action:'correct', reason:'<r>'})},
  manual_override:FX.override}, null);
out.resultErr = calManualResultHtml(null, '422 /api/calendar/manual — action \'confirm\' never moves a date <x>');
// calPost: the server's refusal detail reaches the operator
globalThis.fetch = async (path, opts) => ({ok:false, status:422, json: async () => ({detail:'action must be one of create'})});
try{ await calPost('/api/calendar/manual', {a:1}); out.post = 'no error'; }catch(e){ out.post = e.message; }
globalThis.fetch = async (path, opts) => { out.postSent = {path, method:opts.method, body:JSON.parse(opts.body), ct:opts.headers['Content-Type']};
                                            return {ok:true, status:200, json: async () => ({ok:1})}; };
out.postOk = await calPost('/api/calendar/alerts/3/ack', {});
// the operator / reason gate on admin writes
ELS['cal-adm-op'] = {value:'  '}; ELS['cal-adm-reason'] = {value:'r'};
out.needWho = calAdmNeedWho(); out.needWhoMsg = el('cal-adm-msg').innerHTML;
ELS['cal-adm-op'] = {value:' ethan '}; ELS['cal-adm-reason'] = {value:' outage '};
out.who = calAdmNeedWho();
"""


@pytest.fixture(scope="module")
def r(tmp_path_factory):
    fx = {"alerts": ALERTS, "sources": SOURCES, "conflicts": CONFLICTS, "override": OVERRIDE, "audit": AUDIT,
          "snap": SNAP_OFF}
    return run_node(HARNESS, fx, tmp_path_factory.mktemp("aaui"))


RAW_BAD = ("<img", "<script", "<svg", "onerror=\"", "<b>op</b>", "<i>KIND</i>", "<u>cron</u>", 'href="javascript:',
           "<x>", "<BLS>", "<never lost>")


def _clean(html: str):
    for bad in RAW_BAD:
        assert bad not in html, bad


class TestRenderedAlerts:

    def test_escaped_and_linked_safely(self, r):
        h = r["alerts"]
        _clean(h)
        assert "&lt;img src=x onerror=&quot;alert(1)&quot;&gt;" in h
        assert "&lt;/pre&gt;&lt;script&gt;alert(3)&lt;/script&gt;" in h                 # payload JSON escaped
        assert 'href="https://www.federalreserve.gov/a?b=1&amp;c=2"' in h
        assert "Fed &quot;&gt;&lt;svg onload=alert(2)&gt;" in h
        assert "javascript:alert(4)" in h and 'href="javascript' not in h                 # shown, never linked
        assert 'data-uid="US_FOMC:2026-12&quot;&gt;&lt;b&gt;"' in h

    def test_levels_ack_and_stamps(self, r):
        h = r["alerts"]
        assert 'class="cal-al cal-al-CRITICAL">CRITICAL' in h and 'class="cal-al cal-al-WARN">WARN' in h
        assert 'class="cal-al cal-al-INFO">&lt;b&gt;WARN&lt;/b&gt;' in h                 # unknown level: neutral style
        assert h.count(">Acknowledge</button>") == 2 and 'data-id="3"' in h and 'data-id="2"' in h
        assert 'data-id="1"' not in h and "acknowledged " in h
        assert "2026-12-07 11:30 IST" in h and "2026-12-07 06:00 UTC" in h                # the ack stamp, IST + UTC
        assert "2026-12-08 10:00 IST" in h and "2026-12-08 04:30 UTC" in h                # first seen
        assert "3 shown · 2 unacknowledged at or above WARN" in h and "in-app only" in h

    def test_error_loading_empty(self, r):
        assert 'class="cal-err">alerts unavailable — /api/calendar/alerts: 500 /api/calendar/alerts' in r["alertsErr"]
        assert "loading /api/calendar/alerts" in r["alertsLoading"]
        assert "acknowledge failed — 403 local-only" in r["alertsAckErr"] and "Acknowledge" in r["alertsAckErr"]
        assert "No alerts at or above WARN left unacknowledged" in r["alertsEmpty"]

    def test_badge(self, r):
        assert r["badge3"] == {"data-badge": "3"} and "3 unacknowledged alert(s) at or above WARN" in r["badgeTitle"]
        assert r["badge0"] == {} and r["badge150"] == {"data-badge": "99+"}
        assert r["badgeErr"] == {"data-badge": "?"} and "alert count unavailable" in r["badgeErrTitle"]
        assert r["badgeTexts"] == ["", "", "", "7", "99+"]

    def test_filter_query(self, r):
        assert r["q1"] == "?min_level=CRITICAL&acknowledged=false" and r["q2"] == ""


class TestRenderedAdmin:

    def test_source_list(self, r):
        h = r["sources"]
        _clean(h)
        assert "BLS &lt;img src=x" in h and 'data-sid="FED&quot;&gt;&lt;x&gt;"' in h
        # disabled source: Enable (data-en=1), no verify; enabled verifiable source: Disable + Verify now
        bls = h[h.find("<b>BLS_SCHEDULE</b>"):h.find("<b>FED")]
        assert 'data-en="1"' in bls and ">Enable</button>" in bls and "Verify now" not in bls
        assert "config.toml [eventcal] disabled_sources" in bls and "source_disable by manual:&lt;b&gt;op&lt;/b&gt;" in bls
        fed = h[h.find("<b>FED"):h.find("<b>MANUAL_OPEC</b>")]
        assert 'data-en="0"' in fed and ">Disable</button>" in fed and ">Verify now</button>" in fed
        assert "last manual verify: ok" in fed and "2026-12-08 08:30 IST" in fed
        assert 'href="javascript' not in fed and "javascript:alert(5)" in fed
        man = h[h.find("<b>MANUAL_OPEC</b>"):]
        assert "manual source" in man and "Disable" not in man and "Verify now" not in man
        assert "2026-12-01 11:30 IST" in bls and "2026-12-01 06:00 UTC" in bls           # last fetch, IST + UTC
        assert "weekly" in bls and "DISABLED" in bls
        assert "sources unavailable — /api/calendar/admin/sources: 500 x" in r["sourcesErr"]

    def test_conflicts_side_by_side(self, r):
        h = r["conflicts"]
        _clean(h)
        side = h[h.find('<div class="cal-side">'):]
        assert side.count('<div class="off">') == 2
        a, b = side.find("FED_FOMC"), side.find("MANUAL_FED")
        assert 0 < a < b
        assert "2026-12-10 00:30 IST" in side and "2026-12-09 14:00 ET (America/New_York" in side
        assert "2026-12-11 00:30 IST" in side and "2026-12-10 14:00 ET" in side
        assert '<span class="cal-st MANUAL">MANUAL</span>' in side[b:]
        assert "revision #3" in side and "revision #2" in side and "manual:&lt;img" in side
        assert "javascript:alert(6)" in side and 'href="javascript' not in side
        assert "No open conflicts." in r["conflictsNone"]
        assert "conflicts unavailable — /api/calendar/admin/conflicts: 500 y" in r["conflictsErr"]

    def test_manual_override_beside_official(self, r):
        for h in (r["override"], r["revs"]):
            _clean(h)
            assert "MANUAL OVERRIDE OF OFFICIAL" in h and "differs: event_date, decision_ts_utc" in h
            man, off = h.find("manual (current head)"), h.find("official (kept)")
            assert 0 < man < off
            assert "2026-12-10" in h[man:off] and "2026-12-09" in h[off:]
            assert "FED_FOMC · revision #1 · fetcher:FED_FOMC" in h[off:]
            assert "&lt;never lost&gt;" in h
        assert r["overrideNone"] == ""
        assert r["revs"].find("MANUAL OVERRIDE") < r["revs"].find("revision chain")

    def test_audit(self, r):
        h = r["audit"]
        _clean(h)
        assert "source_disable" in h and "page &lt;img" in h and "&lt;BLS&gt;" in h
        assert "{&quot;enabled&quot;:true,&quot;disabled_sources&quot;:[]}" in h
        assert "2026-12-08 09:30 IST" in h
        assert "audit trail unavailable — /api/calendar/admin/audit: 500 z" in r["auditErr"]

    def test_event_drawer_shortcuts(self, r):
        h = r["links"]
        assert h.count("calManualFromEvent(this.dataset.uid, this.dataset.act)") == 3
        assert [m for m in re.findall(r'data-act="(\w+)"', h)] == ["correct", "confirm", "cancel"]
        assert 'data-uid="US_FOMC:&quot;&gt;&lt;b&gt;x"' in h and "<b>x" not in h


class TestManualForm:

    def test_prefill_from_the_latest_snapshot(self, r):
        c = r["preConfirm"]
        assert (c["action"], c["status"], c["uid_hint"], c["category"]) == ("confirm", "CONFIRMED", "US_FOMC:2026-12",
                                                                             "FED_FOMC")
        assert c["decision_ts"] == "2026-12-09T19:00:00+00:00" and c["event_ts"] == ""
        assert (c["event_type"], c["event_date"], c["origin_tz"]) == ("US_FOMC", "2026-12-09", "America/New_York")
        assert (c["meeting_start"], c["meeting_end"]) == ("2026-12-08", "2026-12-09")
        assert c["basis_url"] == "" and c["title"] == "FOMC statement"
        assert r["preCancel"]["status"] == "CANCELLED"
        m = r["preCorrect"]
        assert m["category"] == "FED" and m["status"] == "ESTIMATED" and m["action"] == "correct"

    def test_body_and_client_checks(self, r):
        errs = r["bodyEmpty"]["errors"]
        for e in ("operator is required", "reason is required", "basis URL is required", "confirm needs the event uid",
                  "confirm asserts CONFIRMED", "event_type is required"):
            assert any(e in x for x in errs), e
        assert "basis URL must be an http(s) URL" in r["bodyJs"]["errors"]
        ok = r["bodyOk"]
        assert ok["errors"] == []
        b = ok["body"]
        assert b["action"] == "confirm" and b["entered_by"] == "op" and b["note"] == "Fed notice"
        assert b["basis_url"] == "https://www.federalreserve.gov/n" and b["uid_hint"] == "US_FOMC:2026-12"
        assert b["decision_ts"] == "2026-12-09T19:00:00+00:00" and "event_ts" not in b
        assert b["status"] == "CONFIRMED" and b["category"] == "FED_FOMC"
        cr = r["bodyCreate"]
        assert cr["errors"] == [] and "uid_hint" not in cr["body"] and cr["body"]["action"] == "create"

    def test_current_and_result(self, r):
        assert "revision #3 (FED_FOMC)" in r["current"] and "2026-12-10 00:30 IST" in r["current"]
        res = r["result"]
        _clean(res)
        assert "recorded: U revision #2 (manual_correction) by manual:op" in res
        assert "user_action: correct" in res and "reason: &lt;r&gt;" in res and "MANUAL OVERRIDE OF OFFICIAL" in res
        assert "manual entry refused — 422 /api/calendar/manual — action 'confirm' never moves a date &lt;x&gt;" \
            in r["resultErr"]

    def test_post_surfaces_the_refusal(self, r):
        assert r["post"] == "422 /api/calendar/manual — action must be one of create"
        assert r["postOk"] == {"ok": 1}
        assert r["postSent"] == {"path": "/api/calendar/alerts/3/ack", "method": "POST", "body": {},
                                 "ct": "application/json"}

    def test_operator_and_reason_gate(self, r):
        assert r["needWho"] is None and "operator and reason are required" in r["needWhoMsg"]
        assert r["who"] == {"entered_by": "ethan", "reason": "outage"}
