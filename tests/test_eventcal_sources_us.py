"""
Stage-2 golden tests for the US source parsers (backend/eventcal/sources/
bea.py, bls.py, fomc.py) against the REAL fixture pages fetched 2026-11-13
(tests/fixtures/eventcal/, see MANIFEST.toml).

Covers Stage-2 acceptance (CALENDAR_EVENT_RISK_SPECIFICATION.md §7):
  (a) each fetcher parses a saved sample fixture to the normal form with the
      UTC conversion correct against the fixture — FOMC 14:00 ET → 19:00 UTC
      (EST) / 18:00 UTC (EDT); BLS 08:30 ET → 13:30 UTC (EST) / 12:30 UTC
      (EDT) — DST computed per date via America/New_York, never a fixed
      offset.  (The BEA feed's own 12:30-UTC summer stamps corroborate the
      EDT values.)
  (f) parse failure raises ParseError (and run_fetch logs parse_failed —
      exercised in test_eventcal_store.py), never an empty success.

All tests are offline: fixtures only, zero network.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.eventcal import models as M
from backend.eventcal import store as ST
from backend.eventcal.sources import bea, bls, fomc
from backend.eventcal.sources.base import Fetcher, ParseError

FIXTURES = Path(__file__).parent / "fixtures" / "eventcal"

TODAY = dt.date(2026, 11, 13)               # the manifest's fetch date — fixes FOMC statuses


def _read(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


@pytest.fixture(scope="module")
def bea_events():
    return bea.parse(_read("bea_release_dates.json"))


@pytest.fixture(scope="module")
def cpi_events():
    return bls.parse(_read("bls_cpi_schedule.html"), "cpi")


@pytest.fixture(scope="module")
def nfp_events():
    return bls.parse(_read("bls_empsit_schedule.html"), "empsit")


@pytest.fixture(scope="module")
def fomc_events():
    return fomc.parse(_read("fomc_calendar.html"), today=TODAY)


def _by_uid(events):
    out = {}
    for ev in events:
        assert ev.uid_hint not in out, f"duplicate uid_hint {ev.uid_hint}"
        out[ev.uid_hint] = ev
    return out


# ── BEA release-dates JSON (register source #1) ───────────────────────────────

class TestBEA:
    def test_filters_to_gdp_and_pce_only(self, bea_events):
        # the file carries ~30 stale satellite-account releases — all ignored
        assert {ev.event_type for ev in bea_events} == {"US_GDP", "US_PCE"}
        assert len([e for e in bea_events if e.event_type == "US_GDP"]) == 35
        assert len([e for e in bea_events if e.event_type == "US_PCE"]) == 35

    def test_golden_gdp_nov_2026_winter_stamp(self, bea_events):
        ev = _by_uid(bea_events)["US_GDP:2026-11"]
        assert ev.event_date == "2026-11-25"
        assert ev.event_ts_utc == "2026-11-25T13:30:00+00:00"   # 08:30 EST
        assert ev.status == "CONFIRMED"
        assert ev.origin_tz == "America/New_York"
        assert ev.source_url == bea.BEA_URL
        assert ev.source_id == "BEA_JSON"

    def test_golden_pce_nov_2026(self, bea_events):
        ev = _by_uid(bea_events)["US_PCE:2026-11"]
        assert ev.event_date == "2026-11-25"
        assert ev.event_ts_utc == "2026-11-25T13:30:00+00:00"

    def test_golden_dst_stamp_taken_verbatim(self, bea_events):
        # 2027-03-31 is EDT (US DST starts 2027-03-14): the feed says 12:30 UTC
        ev = _by_uid(bea_events)["US_GDP:2027-03"]
        assert ev.event_ts_utc == "2027-03-31T12:30:00+00:00"   # 08:30 EDT
        assert ev.event_date == "2027-03-31"

    def test_two_releases_in_one_month_get_distinct_uids(self, bea_events):
        # the live feed has two GDP releases in April 2026 (04-09 and 04-30)
        uids = _by_uid(bea_events)
        assert uids["US_GDP:2026-04"].event_date == "2026-04-09"
        assert uids["US_GDP:2026-04:2"].event_date == "2026-04-30"

    def test_sha256_and_citation_retained(self, bea_events):
        content = _read("bea_release_dates.json")
        sha = hashlib.sha256(content).hexdigest()
        assert sha == "5774525c10ec63520b36b7647a11fad4d192f5d1d609074109f692acd29ce721"  # manifest
        assert all(ev.source_doc_sha256 == sha for ev in bea_events)
        assert all(ev.source_url for ev in bea_events)

    def test_parse_failure_not_json(self):
        with pytest.raises(ParseError):
            bea.parse(b"<html>not json</html>")

    def test_parse_failure_missing_release(self):
        doc = json.loads(_read("bea_release_dates.json"))
        del doc["Gross Domestic Product"]
        with pytest.raises(ParseError, match="missing"):
            bea.parse(json.dumps(doc).encode())

    def test_parse_failure_naive_timestamp(self):
        # a tz-less stamp must raise, never be guessed into a timezone
        doc = {"Gross Domestic Product": {"release_dates": ["2027-01-28T13:30:00"]},
               "Personal Income and Outlays": {"release_dates": ["2027-01-28T13:30:00+00:00"]}}
        with pytest.raises(ParseError, match="naive"):
            bea.parse(json.dumps(doc).encode())

    def test_fetcher_satisfies_protocol(self):
        f = bea.BEAReleaseDatesFetcher()
        assert isinstance(f, Fetcher)
        assert f.cadence == "weekly"
        assert f.identified_ua is False


# ── BLS CPI + Employment Situation schedules (register source #2) ─────────────

class TestBLSCPI:
    def test_row_count_full_schedule(self, cpi_events):
        assert len(cpi_events) == 14            # Nov 2026 row + 13 through Dec 2027
        assert all(ev.event_type == "US_CPI" for ev in cpi_events)
        assert all(ev.status == "CONFIRMED" for ev in cpi_events)

    def test_golden_dec_2026_winter_1330_utc(self, cpi_events):
        ev = _by_uid(cpi_events)["US_CPI:2026-11"]  # November 2026 reference month
        assert ev.event_date == "2026-12-10"
        assert ev.event_ts_utc == "2026-12-10T13:30:00+00:00"   # 08:30 EST
        assert ev.origin_tz == "America/New_York"
        assert ev.source_url == bls.CPI_URL
        assert "November 2026" in ev.title

    def test_golden_may_2027_dst_1230_utc(self, cpi_events):
        # May 12 2027 is inside US DST: 08:30 EDT = 12:30 UTC, not 13:30
        ev = _by_uid(cpi_events)["US_CPI:2027-04"]  # April 2027 reference month
        assert ev.event_date == "2027-05-12"
        assert ev.event_ts_utc == "2027-05-12T12:30:00+00:00"

    def test_golden_dst_boundaries_per_date(self, cpi_events):
        uids = _by_uid(cpi_events)
        # Mar 10 2027 is BEFORE the 2027 DST start (Mar 14) → still EST / 13:30 UTC
        assert uids["US_CPI:2027-02"].event_ts_utc == "2027-03-10T13:30:00+00:00"
        # Apr 13 2027 is inside DST → 12:30 UTC
        assert uids["US_CPI:2027-03"].event_ts_utc == "2027-04-13T12:30:00+00:00"
        # Nov 10 2027 is AFTER the 2027 DST end (Nov 7) → back to 13:30 UTC
        assert uids["US_CPI:2027-10"].event_ts_utc == "2027-11-10T13:30:00+00:00"

    def test_sha256_matches_manifest(self, cpi_events):
        sha = hashlib.sha256(_read("bls_cpi_schedule.html")).hexdigest()
        assert sha == "cece37b1f964eed1cd51215764a55fb26e310da31b441ab9c65758989c9afc17"
        assert all(ev.source_doc_sha256 == sha for ev in cpi_events)

    def test_wrong_page_raises(self):
        # the CPI parser fed the Employment Situation page must fail loudly,
        # never mislabel NFP dates as CPI
        with pytest.raises(ParseError, match="marker"):
            bls.parse(_read("bls_empsit_schedule.html"), "cpi")

    def test_garbage_raises(self):
        with pytest.raises(ParseError):
            bls.parse(b"<html><body>nothing here</body></html>", "cpi")

    def test_mutilated_table_raises_not_empty(self):
        # fewer than MIN_ROWS rows = layout change, not an empty calendar
        html = _read("bls_cpi_schedule.html").decode("utf-8", errors="replace")
        start = html.index('<table class="release-list">')
        end = html.index("</table>", start)
        rows_gone = html[:start] + '<table class="release-list"><tbody></tbody></table>' + html[end + 8:]
        with pytest.raises(ParseError, match="rows"):
            bls.parse(rows_gone.encode(), "cpi")

    def test_identified_ua_policy(self):
        f = bls.BLSCPIFetcher()
        assert isinstance(f, Fetcher)
        assert f.identified_ua is True          # BLS asks for an identified client
        ua = f.user_agent()
        assert "irondesk" in ua                 # generic client name, no personal details


class TestBLSEmploymentSituation:
    def test_row_count_full_schedule(self, nfp_events):
        assert len(nfp_events) == 14            # passed Nov 06 2026 row + 13 through Dec 2027
        assert all(ev.event_type == "US_NFP" for ev in nfp_events)
        assert all(ev.status == "CONFIRMED" for ev in nfp_events)

    def test_golden_dec_2026(self, nfp_events):
        ev = _by_uid(nfp_events)["US_NFP:2026-11"]  # November 2026 reference month
        assert ev.event_date == "2026-12-04"
        assert ev.event_ts_utc == "2026-12-04T13:30:00+00:00"   # 08:30 EST
        assert ev.source_url == bls.EMPSIT_URL

    def test_golden_jul_2027_dst(self, nfp_events):
        ev = _by_uid(nfp_events)["US_NFP:2027-06"]  # June 2027 reference month
        assert ev.event_date == "2027-07-02"
        assert ev.event_ts_utc == "2027-07-02T12:30:00+00:00"   # 08:30 EDT

    def test_passed_row_still_parsed(self, nfp_events):
        # the table's first row (Nov. 06, 2026) has already passed at fetch
        # time; the parser is pure and still emits it as a schedule assertion
        ev = _by_uid(nfp_events)["US_NFP:2026-10"]
        assert ev.event_date == "2026-11-06"


# ── Fed FOMC meeting calendar (register source #3) ────────────────────────────

class TestFOMC:
    def test_all_panels_parsed(self, fomc_events):
        # 2021-2026 panels have 8,8,8,8,9,8 meetings; the 2027 panel has 8
        assert len(fomc_events) == 57
        assert all(ev.event_type == "US_FOMC" for ev in fomc_events)

    def test_golden_dec_2026_sep_meeting_est(self, fomc_events):
        ev = _by_uid(fomc_events)["US_FOMC:2026-12"]
        assert ev.meeting_start == "2026-12-08"
        assert ev.meeting_end == "2026-12-09"
        assert ev.event_date == "2026-12-09"                     # decision's local (ET) date
        # 14:00 ET on the final day; Dec 9 2026 is EST → 19:00 UTC (= 00:30 IST next day)
        assert ev.decision_ts_utc == "2026-12-09T19:00:00+00:00"
        assert ev.event_ts_utc == ev.decision_ts_utc             # decision instant IS the scheduled instant
        assert "(SEP)" in ev.title                               # starred on the page
        # preceding meeting (Oct 27-28 2026) has passed at TODAY → CONFIRMED
        assert ev.status == "CONFIRMED"
        assert ev.source_url == fomc.FOMC_URL

    def test_golden_jun_2027_dst_1800_utc(self, fomc_events):
        # Jun 8-9 2027 is inside US DST: 14:00 EDT = 18:00 UTC (= 23:30 IST),
        # NOT 19:00 — the DST-side golden value of acceptance (a)
        ev = _by_uid(fomc_events)["US_FOMC:2027-06"]
        assert ev.meeting_start == "2027-06-08"
        assert ev.meeting_end == "2027-06-09"
        assert ev.decision_ts_utc == "2027-06-09T18:00:00+00:00"
        assert ev.status == "PROVISIONAL"       # its preceding meeting has not passed yet

    def test_tentative_until_confirmed_rule(self, fomc_events):
        uids = _by_uid(fomc_events)
        # Jan 26-27 2027: preceding meeting is Dec 8-9 2026, still ahead of
        # TODAY → PROVISIONAL (register: tentative until confirmed)
        jan = uids["US_FOMC:2027-01"]
        assert jan.status == "PROVISIONAL"
        assert jan.decision_ts_utc == "2027-01-27T19:00:00+00:00"   # EST winter value
        # a past meeting is CONFIRMED (its preceding meeting passed long ago)
        assert uids["US_FOMC:2026-01"].status == "CONFIRMED"

    def test_cross_month_meeting_apr_may_2024(self, fomc_events):
        ev = _by_uid(fomc_events)["US_FOMC:2024-05"]
        assert ev.meeting_start == "2024-04-30"
        assert ev.meeting_end == "2024-05-01"
        assert ev.event_date == "2024-05-01"
        assert ev.decision_ts_utc == "2024-05-01T18:00:00+00:00"    # EDT

    def test_single_day_notation_vote_aug_2025(self, fomc_events):
        ev = _by_uid(fomc_events)["US_FOMC:2025-08"]
        assert ev.meeting_start == "2025-08-22"
        assert ev.meeting_end == "2025-08-22"
        assert "notation vote" in ev.title

    def test_meeting_days_distinct_from_decision(self, fomc_events):
        # spec constraint 8: multi-day meetings distinguish meeting dates from
        # decision publication — every event carries both, and the decision
        # falls on the final meeting day
        for ev in fomc_events:
            assert ev.meeting_start is not None and ev.meeting_end is not None
            assert ev.decision_ts_utc is not None
            assert ev.decision_ts_utc[:10] == ev.meeting_end

    def test_parse_failure_garbage(self):
        with pytest.raises(ParseError):
            fomc.parse(b"<html><body>no panels at all</body></html>", today=TODAY)

    @pytest.mark.parametrize("frac", (0.5, 0.9))
    def test_truncated_page_raises_never_partially_ingests(self, frac):
        # MEDIUM-4 proof: a cut-off download parses fewer meetings but used to
        # sail past the global MIN_MEETINGS floor — structural completeness
        # (closing </html> marker + per-year-panel minimum) must raise instead
        raw = _read("fomc_calendar.html")
        cut = raw[: int(len(raw) * frac)]
        with pytest.raises(ParseError):
            fomc.parse(cut, today=TODAY)

    def test_partial_year_panel_raises_even_with_end_marker(self):
        # the per-panel floor on its own: a page that still carries the end
        # marker but lost most of one year panel must raise too
        raw = _read("fomc_calendar.html").decode("utf-8")
        start_2027 = raw.index("2027 FOMC Meetings")
        # keep the 2027 heading plus only a sliver of its panel body, then
        # close the document "cleanly"
        cut = raw[: start_2027 + 2000] + "</div></body></html>"
        with pytest.raises(ParseError, match="panel"):
            fomc.parse(cut.encode("utf-8"), today=TODAY)

    def test_parse_failure_panels_without_meetings(self):
        html = b"<p>2026 FOMC Meetings</p><p>nothing</p><p>2027 FOMC Meetings</p>"
        with pytest.raises(ParseError):
            fomc.parse(html, today=TODAY)

    def test_fetcher_satisfies_protocol(self):
        f = fomc.FOMCCalendarFetcher()
        assert isinstance(f, Fetcher)
        assert f.cadence == "weekly"


# ── end-to-end: parsed fixtures ingest idempotently through the store ─────────

class TestIngestRoundTrip:
    @pytest.fixture()
    def db(self, tmp_path):
        eng = create_engine(f"sqlite:///{tmp_path / 'ec.db'}")
        M.ensure_tables(eng)
        S = sessionmaker(bind=eng)
        with S() as s:
            yield s

    def test_bea_fixture_ingests_then_short_circuits_unchanged(self, db):
        content = _read("bea_release_dates.json")
        sha = hashlib.sha256(content).hexdigest()
        events = bea.parse(content)
        log1 = ST.ingest(db, source_id="BEA_JSON", url=bea.BEA_URL, events=events,
                         fetched_at="2026-11-13T10:55:00+00:00", content_sha256=sha)
        assert log1.outcome == "ok"
        assert log1.events_new == 70
        # unchanged content → 'unchanged' log row, zero revisions (acceptance b)
        log2 = ST.ingest(db, source_id="BEA_JSON", url=bea.BEA_URL, events=events,
                         fetched_at="2026-11-14T10:55:00+00:00", content_sha256=sha)
        assert log2.outcome == "unchanged"
        assert (log2.events_new, log2.events_revised) == (0, 0)

    def test_fomc_status_flip_is_one_status_change_revision(self, db):
        content = _read("fomc_calendar.html")
        ST.ingest(db, source_id="FED_FOMC", url=fomc.FOMC_URL,
                  events=fomc.parse(content, today=TODAY),
                  fetched_at="2026-11-13T10:55:03+00:00",
                  content_sha256=hashlib.sha256(content).hexdigest())
        jan = ST.get_head(db, "US_FOMC:2027-01")
        assert jan is not None and jan.status == "PROVISIONAL"
        # re-parse after the Dec 2026 meeting has passed: Jan 2027 flips to
        # CONFIRMED — same uid, exactly one status_change revision.  (In
        # production the page's bytes change at that point too — the Fed adds
        # the passed meeting's Statement links — so the sha short-circuit does
        # not mask the flip; content_sha256=None exercises the field pass.)
        later = fomc.parse(content, today=dt.date(2026, 12, 15))
        ST.ingest(db, source_id="FED_FOMC", url=fomc.FOMC_URL, events=later,
                  fetched_at="2026-12-15T10:55:03+00:00", content_sha256=None)
        jan = ST.get_head(db, "US_FOMC:2027-01")
        assert jan.status == "CONFIRMED"
        revs = ST.revisions_of(db, "US_FOMC:2027-01")
        assert [r.change_kind for r in revs] == ["discovered", "status_change"]
