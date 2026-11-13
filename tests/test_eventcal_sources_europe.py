"""
Stage-2 golden tests for the EUROPE source parsers (register source #6):
backend/eventcal/sources/ecb.py, boe.py, boj.py.

All parsing is pure and offline — the tests feed ONLY the saved fixtures in
tests/fixtures/eventcal/ (real pages fetched 2026-11-13, dates listed in
MANIFEST.toml); no network is touched anywhere.

Covers, per the staged map (CALENDAR_EVENT_RISK_SPECIFICATION.md §7):
  (a) each fetcher parses its fixture to the normal form with UTC times
      correct against the fixture — ECB 14:15 CET→13:15 UTC / CEST→12:15 UTC,
      BoE 12:00 London→12:00 UTC (GMT) / 11:00 UTC (BST), BoJ date-only;
  (b) unchanged re-ingest → fetch_log 'unchanged', zero revisions;
  (c) a changed date → one revision change_kind=date_change, head REVISED;
  (f) parse failure raises ParseError and logs parse_failed — never an empty
      success (wrong page, mangled layout, weekday/year pairing breaks).
"""
from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from backend.eventcal import models as M
from backend.eventcal import store as ST
from backend.eventcal.sources import base as SB
from backend.eventcal.sources.boe import BoeMpcFetcher
from backend.eventcal.sources.boj import BojMpmFetcher
from backend.eventcal.sources.ecb import EcbGcFetcher

FIXTURES = Path(__file__).parent / "fixtures" / "eventcal"

T0 = "2026-11-13T11:00:00+00:00"
T1 = "2026-11-20T11:00:00+00:00"
T2 = "2026-11-27T11:00:00+00:00"


def _load(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


@pytest.fixture(scope="module")
def ecb_events():
    return EcbGcFetcher().parse(_load("ecb_gc_calendar.html"))


@pytest.fixture(scope="module")
def boe_events():
    return BoeMpcFetcher().parse(_load("boe_calendar.html"))


@pytest.fixture(scope="module")
def boj_events():
    return BojMpmFetcher().parse(_load("boj_calendar.html"))


@pytest.fixture()
def db(tmp_path):
    eng = create_engine(f"sqlite:///{tmp_path / 'ec.db'}")
    M.ensure_tables(eng)
    S = sessionmaker(bind=eng)
    with S() as s:
        yield s


def _by_date(events):
    return {e.event_date: e for e in events}


# ── ECB Governing Council ─────────────────────────────────────────────────────

class TestEcb:
    def test_golden_meetings_match_the_fixture(self, ecb_events):
        # MANIFEST: 17 monetary-policy meetings (34 day-rows), 16-17/12/2026
        # through 06-07/12/2028 — decision-day dates below are the real page's
        assert len(ecb_events) == 17
        dates_2027 = [e.event_date for e in ecb_events if e.event_date.startswith("2027")]
        assert dates_2027 == ["2027-02-04", "2027-03-18", "2027-04-29", "2027-06-10",
                              "2027-07-22", "2027-09-09", "2027-10-28", "2027-12-16"]
        assert ecb_events[0].event_date == "2026-12-17"
        assert ecb_events[-1].event_date == "2028-12-07"

    def test_meeting_days_vs_decision_day(self, ecb_events):
        ev = _by_date(ecb_events)["2026-12-17"]
        assert ev.meeting_start == "2026-12-16" and ev.meeting_end == "2026-12-17"
        assert ev.event_date == ev.meeting_end          # decision on Day 2
        # the one 2028 row the page prints WITHOUT a "(Day 1)" marker still pairs
        ev28 = _by_date(ecb_events)["2028-10-12"]
        assert ev28.meeting_start == "2028-10-11" and ev28.meeting_end == "2028-10-12"

    def test_utc_conversion_cet_winter_and_cest_summer(self, ecb_events):
        by = _by_date(ecb_events)
        # 14:15 CET (UTC+1) winter
        assert by["2026-12-17"].decision_ts_utc == "2026-12-17T13:15:00+00:00"
        # 14:15 CEST (UTC+2) summer
        assert by["2027-06-10"].decision_ts_utc == "2027-06-10T12:15:00+00:00"
        # the decision instant IS the scheduled instant (normalize.py rule)
        assert by["2026-12-17"].event_ts_utc == by["2026-12-17"].decision_ts_utc

    def test_normal_form_status_citation_taxonomy(self, ecb_events):
        for ev in ecb_events:
            assert ev.event_type == "ECB_GC"            # scoring doc §2 taxonomy
            assert ev.status == "CONFIRMED"             # firm schedule-page dates
            assert ev.source_id == "ECB_GC_CALENDAR"
            assert ev.source_url == EcbGcFetcher.url    # citation retained per event
            assert ev.origin_tz == "Europe/Berlin"
            assert "press conference" in ev.title       # every Day-2 row shows the presser
        assert _by_date(ecb_events)["2026-12-17"].uid_hint == "ECB_GC:2026-12"

    def test_non_monetary_policy_rows_are_excluded(self, ecb_events):
        # the page interleaves non-MP (25/11/2026) and General Council
        # (26/11/2026) rows — only monetary-policy meetings are in scope
        assert "2026-11-25" not in _by_date(ecb_events)
        assert "2026-11-26" not in _by_date(ecb_events)


# ── Bank of England MPC ───────────────────────────────────────────────────────

class TestBoe:
    def test_golden_dates_match_the_fixture(self, boe_events):
        # 8 rows per 'confirmed dates' table, 2026 + 2027
        assert len(boe_events) == 16
        assert [e.event_date for e in boe_events] == [
            "2026-02-05", "2026-03-19", "2026-04-30", "2026-06-18",
            "2026-07-30", "2026-09-17", "2026-11-05", "2026-12-17",
            "2027-02-04", "2027-03-18", "2027-04-29", "2027-06-17",
            "2027-07-29", "2027-09-16", "2027-11-04", "2027-12-16"]

    def test_year_comes_from_the_heading_not_the_cell(self, boe_events):
        # parser gotcha captured in the fixture: cells say only 'Thursday D
        # Month' — the year is the <h2> heading's.  Dec 17 lands in 2026 and
        # Dec 16 in 2027, matching 'Next due: 17 December 2026' on the page.
        by = _by_date(boe_events)
        assert "2026-12-17" in by and "2027-12-16" in by

    def test_utc_conversion_gmt_winter_and_bst_summer(self, boe_events):
        by = _by_date(boe_events)
        # 12:00 London, winter = GMT = UTC
        assert by["2026-12-17"].event_ts_utc == "2026-12-17T12:00:00+00:00"
        # 12:00 London, summer = BST = UTC+1 → 11:00 UTC
        assert by["2027-06-17"].event_ts_utc == "2027-06-17T11:00:00+00:00"

    def test_normal_form_status_citation_taxonomy(self, boe_events):
        for ev in boe_events:
            assert ev.event_type == "BOE_MPC"           # scoring doc §2 taxonomy
            assert ev.status == "CONFIRMED"             # '<year> confirmed dates'
            assert ev.source_id == "BOE_MPC_DATES"
            assert ev.source_url == BoeMpcFetcher.url
            assert ev.origin_tz == "Europe/London"
            assert ev.meeting_start is None             # single-day announcement
        feb27 = _by_date(boe_events)["2027-02-04"]
        assert feb27.uid_hint == "BOE_MPC:2027-02"
        assert "Monetary Policy Report" in feb27.title  # what publishes that day


# ── Bank of Japan MPM ─────────────────────────────────────────────────────────

class TestBoj:
    def test_golden_meetings_match_the_fixture(self, boj_events):
        assert len(boj_events) == 16                    # 8 per year table, 2026 + 2027
        starts_ends = [(e.meeting_start, e.meeting_end) for e in boj_events
                       if e.event_date.startswith("2027")]
        assert starts_ends == [
            ("2027-01-21", "2027-01-22"), ("2027-03-17", "2027-03-18"),
            ("2027-04-27", "2027-04-28"), ("2027-06-10", "2027-06-11"),
            ("2027-07-21", "2027-07-22"), ("2027-09-21", "2027-09-22"),
            ("2027-10-28", "2027-10-29"), ("2027-12-16", "2027-12-17")]
        dec26 = _by_date(boj_events)["2026-12-18"]
        assert dec26.meeting_start == "2026-12-17" and dec26.meeting_end == "2026-12-18"

    def test_statement_day_is_the_final_day_and_time_stays_unfixed(self, boj_events):
        for ev in boj_events:
            assert ev.event_date == ev.meeting_end      # statement on the final day
            # register: BoJ decision time is UNFIXED — date-only, nothing invented
            assert ev.event_ts_utc is None and ev.decision_ts_utc is None
            assert ev.origin_tz == "Asia/Tokyo"
            assert "time unfixed" in ev.title

    def test_normal_form_status_citation_taxonomy(self, boj_events):
        for ev in boj_events:
            assert ev.event_type == "BOJ_MPM"           # scoring doc §2 taxonomy
            assert ev.status == "CONFIRMED"
            assert ev.source_id == "BOJ_MPM_SCHEDULE"
            assert ev.source_url == BojMpmFetcher.url
        assert _by_date(boj_events)["2026-12-18"].uid_hint == "BOJ_MPM:2026-12"

    def test_year_only_in_caption_and_linked_past_rows_both_parse(self, boj_events):
        # past 2026 rows wrap the date cell in a PDF <a>; the year appears only
        # in 'Table : 2026' — both quirks must not lose rows
        by = _by_date(boj_events)
        assert by["2026-01-23"].meeting_start == "2026-01-22"   # linked row
        assert by["2026-06-16"].meeting_start == "2026-06-15"


# ── (f) parse failures raise — never an empty success ─────────────────────────

class TestParseFailures:
    @pytest.mark.parametrize("frac", (0.5, 0.9))
    def test_boj_truncated_page_raises_never_partially_ingests(self, frac):
        # MEDIUM-4 proof (BoJ side): a truncated download silently drops whole
        # year tables (the table regex needs the closing tag) and used to
        # ingest the remainder as a full success — it must raise instead
        raw = _load("boj_calendar.html")
        cut = raw[: int(len(raw) * frac)]
        with pytest.raises(SB.ParseError):
            BojMpmFetcher().parse(cut)

    def test_wrong_page_raises_for_each_parser(self):
        boe_raw, ecb_raw = _load("boe_calendar.html"), _load("ecb_gc_calendar.html")
        with pytest.raises(SB.ParseError):
            EcbGcFetcher().parse(boe_raw)               # no Governing Council marker
        with pytest.raises(SB.ParseError):
            BoeMpcFetcher().parse(ecb_raw)              # no 'confirmed dates' section
        with pytest.raises(SB.ParseError):
            BojMpmFetcher().parse(boe_raw)              # no 'Table : <year>' caption
        with pytest.raises(SB.ParseError):
            EcbGcFetcher().parse(b"<html>not a calendar</html>")

    def test_ecb_unpaired_day2_raises(self):
        raw = _load("ecb_gc_calendar.html")
        # demote the first Day-1 row: its Day-2 partner is then unpaired
        mangled = raw.replace(
            b"monetary policy meeting in Frankfurt (Day 1)",
            b"non-monetary policy meeting (in Frankfurt)", 1)
        with pytest.raises(SB.ParseError, match="no preceding Day-1"):
            EcbGcFetcher().parse(mangled)

    def test_boe_weekday_contradiction_raises(self):
        raw = _load("boe_calendar.html")
        # 2027-02-05 is a Friday — a 'Thursday 5 February' row in the 2027
        # table means the year/row pairing broke, which must raise
        mangled = raw.replace(b"Thursday&nbsp;4 February", b"Thursday&nbsp;5 February")
        assert mangled != raw
        with pytest.raises(SB.ParseError, match="pairing broke"):
            BoeMpcFetcher().parse(mangled)

    def test_boj_weekday_contradiction_raises(self):
        raw = _load("boj_calendar.html")
        # 2026-12-16 is a Wednesday, not a Thursday
        mangled = raw.replace(b"Dec. 17 (Thurs.), 18 (Fri.)", b"Dec. 16 (Thurs.), 18 (Fri.)")
        assert mangled != raw
        with pytest.raises(SB.ParseError, match="pairing broke"):
            BojMpmFetcher().parse(mangled)

    def test_run_fetch_logs_parse_failed_and_reraises(self, db):
        class _Broken(EcbGcFetcher):
            def fetch(self):
                events = self.parse(b"<html>layout changed overnight</html>")
                self._no_silent_empty(events)
                return SB.FetchResult(events=events, url=self.url)

        with pytest.raises(SB.ParseError):
            SB.run_fetch(db, _Broken(), fetched_at=T0)
        db.commit()
        logs = db.execute(select(M.EventFetchLogV2)).scalars().all()
        assert len(logs) == 1 and logs[0].outcome == "parse_failed"
        assert logs[0].source_id == "ECB_GC_CALENDAR"
        assert db.execute(select(M.EventRevisionV2)).scalars().all() == []   # no partial write


# ── offline ingest through the store (acceptance a + b + c end-to-end) ────────

def _fixture_fetcher(cls, name: str, mutate=None):
    raw = _load(name)
    if mutate is not None:
        raw = mutate(raw)
        assert raw != _load(name), "mutation did not apply"

    class _FixtureFetcher(cls):
        _raw = raw

        def fetch(self):
            events = self.parse(self._raw)
            self._no_silent_empty(events)
            return SB.FetchResult(events=tuple(events), url=self.url,
                                  content_sha256=hashlib.sha256(self._raw).hexdigest())

    return _FixtureFetcher()


class TestIngestThroughStore:
    def test_each_fetcher_ingests_its_fixture(self, db):
        for cls, name, n in ((EcbGcFetcher, "ecb_gc_calendar.html", 17),
                             (BoeMpcFetcher, "boe_calendar.html", 16),
                             (BojMpmFetcher, "boj_calendar.html", 16)):
            log = SB.run_fetch(db, _fixture_fetcher(cls, name), fetched_at=T0)
            assert log.outcome == "ok" and log.events_new == n and log.events_revised == 0
        db.commit()
        head = ST.get_head(db, "ECB_GC:2026-12")
        assert head is not None and head.decision_ts_utc == "2026-12-17T13:15:00+00:00"
        assert head.first_discovered == T0 and head.status == "CONFIRMED"
        assert ST.get_head(db, "BOE_MPC:2026-12").event_ts_utc == "2026-12-17T12:00:00+00:00"
        boj = ST.get_head(db, "BOJ_MPM:2026-12")
        assert boj.event_date == "2026-12-18" and boj.event_ts_utc is None

    def test_unchanged_refetch_is_idempotent(self, db):
        SB.run_fetch(db, _fixture_fetcher(EcbGcFetcher, "ecb_gc_calendar.html"), fetched_at=T0)
        db.commit()
        n = len(db.execute(select(M.EventRevisionV2)).scalars().all())
        log2 = SB.run_fetch(db, _fixture_fetcher(EcbGcFetcher, "ecb_gc_calendar.html"), fetched_at=T1)
        db.commit()
        assert log2.outcome == "unchanged"              # sha short-circuit
        assert len(db.execute(select(M.EventRevisionV2)).scalars().all()) == n
        # the document sha is on the fetch-log row; revisions reach it via
        # fetch_log_id (data-quality §3 provenance chain)
        sha = hashlib.sha256(_load("ecb_gc_calendar.html")).hexdigest()
        logs = db.execute(select(M.EventFetchLogV2).order_by(M.EventFetchLogV2.id)).scalars().all()
        assert [l.content_sha256 for l in logs] == [sha, sha]
        rev = db.execute(select(M.EventRevisionV2)).scalars().first()
        assert rev.fetch_log_id == logs[0].id

    def test_changed_date_writes_one_date_change_revision_head_revised(self, db):
        SB.run_fetch(db, _fixture_fetcher(EcbGcFetcher, "ecb_gc_calendar.html"), fetched_at=T0)
        db.commit()
        # the ECB moves the Dec-2027 meeting a week earlier (same uid: ECB_GC:2027-12)
        moved = _fixture_fetcher(EcbGcFetcher, "ecb_gc_calendar.html",
                                 mutate=lambda raw: raw.replace(b"15/12/2027", b"08/12/2027")
                                                       .replace(b"16/12/2027", b"09/12/2027"))
        log = SB.run_fetch(db, moved, fetched_at=T2)
        db.commit()
        assert log.outcome == "ok" and log.events_revised == 1 and log.events_new == 0
        head = ST.get_head(db, "ECB_GC:2027-12")
        assert head.status == "REVISED"                 # never a silent re-confirmation
        assert head.event_date == "2027-12-09" and head.meeting_start == "2027-12-08"
        assert head.decision_ts_utc == "2027-12-09T13:15:00+00:00"
        revs = ST.revisions_of(db, "ECB_GC:2027-12")
        assert len(revs) == 2 and revs[1].change_kind == "date_change"
        assert revs[1].fetch_log_id == log.id           # provenance chain

    def test_generic_ua_identifies_no_person(self):
        for cls in (EcbGcFetcher, BoeMpcFetcher, BojMpmFetcher):
            f = cls()
            assert f.user_agent() == SB.GENERIC_UA and "@" not in f.user_agent()
            assert f.cadence == "weekly" and isinstance(f, SB.Fetcher)
