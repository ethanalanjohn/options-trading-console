"""
Stage-2 golden tests for the INDIA source parsers (register sources #4 and #5):
backend/eventcal/sources/mospi.py and rbi.py.

All parsing is pure and offline — the tests feed ONLY the saved fixtures in
tests/fixtures/eventcal/ (real pages/documents fetched 2026-11-13, dates listed
in MANIFEST.toml); no network is touched anywhere.

Covers, per the staged map (CALENDAR_EVENT_RISK_SPECIFICATION.md §7):
  (a) each fetcher parses its fixture to the normal form with UTC times
      correct against the fixture — MoSPI releases 16:00 IST → 10:30 UTC
      (the spec's named golden case), RBI MPC decision ~10:00 IST on the
      final meeting day → 04:30 UTC (intraday, same NIFTY session);
  (b) unchanged re-ingest → fetch_log 'unchanged', zero revisions;
  (c) a changed date → one revision change_kind=date_change, head REVISED
      (RBI CONFIRMED path) / PROVISIONAL retained (MoSPI slippage path);
  (f) parse failure raises ParseError and logs parse_failed — never an empty
      success (not-a-PDF, undecodable table, missing FY heading, mangled
      schedule cell, broken RSS).

Register-specific semantics pinned here:
  * MoSPI ARC dates are PROVISIONAL always (observed 1-2 day slippage;
    CONFIRMED only via PIB release-day confirmation) — never CONFIRMED from
    the calendar PDF alone.
  * RBI RSS is a detection channel: items, not calendar events; its matches
    are never silently promoted to CONFIRMED.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import tomllib
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from backend.eventcal import models as M
from backend.eventcal import store as ST
from backend.eventcal.normalize import NormalizedEvent
from backend.eventcal.sources import base as SB
from backend.eventcal.sources import rbi as RBI
from backend.eventcal.sources.mospi import PDF_URL as MOSPI_PDF_URL
from backend.eventcal.sources.mospi import MospiArcFetcher
from backend.eventcal.sources.rbi import (RbiMpcScheduleFetcher, RbiPressRss, RssItem,
                                          match_decision_release, mpc_related, parse_rss)

FIXTURES = Path(__file__).parent / "fixtures" / "eventcal"

T0 = "2026-11-13T11:00:00+00:00"
T1 = "2026-11-20T11:00:00+00:00"
T2 = "2026-11-27T11:00:00+00:00"


def _load(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def _manifest(key: str) -> dict:
    with open(FIXTURES / "MANIFEST.toml", "rb") as fh:
        return tomllib.load(fh)[key]


@pytest.fixture(scope="module")
def mospi_events():
    return MospiArcFetcher().parse(_load("mospi_arc.pdf"))


@pytest.fixture(scope="module")
def rbi_events():
    return RbiMpcScheduleFetcher().parse(_load("rbi_mpc_schedule.html"))


@pytest.fixture(scope="module")
def rss_items():
    return parse_rss(_load("rbi_press_rss.xml"))


@pytest.fixture()
def db(tmp_path):
    eng = create_engine(f"sqlite:///{tmp_path / 'ec.db'}")
    M.ensure_tables(eng)
    S = sessionmaker(bind=eng)
    with S() as s:
        yield s


def _dates(events, etype):
    return [e.event_date for e in events if e.event_type == etype]


def _by_uid(events):
    return {e.uid_hint: e for e in events}


# ── MoSPI Advance Release Calendar (register #4) ──────────────────────────────

class TestMospiGolden:
    def test_fixture_bytes_match_the_manifest(self):
        meta = _manifest("mospi_arc")
        assert hashlib.sha256(_load("mospi_arc.pdf")).hexdigest() == meta["sha256"]

    def test_taxonomy_row_counts(self, mospi_events):
        # the full FY table: 12 monthly CPI rows, 12 IIP rows (June carries
        # two: 1st for April, 28th for May), 5 GDP estimate rows
        assert len(mospi_events) == 29
        assert len(_dates(mospi_events, "IN_CPI")) == 12
        assert len(_dates(mospi_events, "IN_IIP")) == 12
        assert len(_dates(mospi_events, "IN_GDP")) == 5
        assert {e.event_type for e in mospi_events} == {"IN_CPI", "IN_IIP", "IN_GDP"}

    def test_cpi_12th_convention_real_dates(self, mospi_events):
        # MANIFEST upcoming_dates_seen: CPI 12th Nov/Dec 2026, Jan/Feb/Mar 2027
        cpi = _dates(mospi_events, "IN_CPI")
        for d in ("2026-11-12", "2026-12-12", "2027-01-12", "2027-02-12", "2027-03-12"):
            assert d in cpi
        assert all(d.endswith("-12") for d in cpi)        # the 12th, every month
        assert cpi[0] == "2026-04-12" and cpi[-1] == "2027-03-12"   # full FY Apr..Mar

    def test_iip_28th_convention_real_dates(self, mospi_events):
        iip = _dates(mospi_events, "IN_IIP")
        for d in ("2026-11-28", "2026-12-28", "2027-01-28", "2027-02-28"):
            assert d in iip
        assert "2026-06-01" in iip                        # the one off-convention row (April data)

    def test_gdp_quarterlies_and_estimates(self, mospi_events):
        by = _by_uid(mospi_events)
        q2 = by["IN_GDP:2026-27:Q2"]
        assert q2.event_date == "2026-11-30" and "Q2" in q2.title
        fae = by["IN_GDP:2026-27:FAE"]
        assert fae.event_date == "2027-01-07" and "First Advance Estimates" in fae.title
        sae = by["IN_GDP:2026-27:SAE"]                    # the combined 26-Feb release
        assert sae.event_date == "2027-02-26"
        assert "Second Advance Estimates" in sae.title
        assert "Q3" in sae.title and "First Revised Estimates" in sae.title

    def test_16_00_ist_utc_conversion(self, mospi_events):
        # the spec's named Stage-2 golden case: MoSPI 16:00 IST = 10:30 UTC
        by = _by_uid(mospi_events)
        assert by["IN_CPI:2026-12"].event_ts_utc == "2026-12-12T10:30:00+00:00"
        assert by["IN_GDP:2026-27:Q2"].event_ts_utc == "2026-11-30T10:30:00+00:00"
        for ev in mospi_events:                           # every release is 16:00 IST
            assert ev.event_ts_utc == f"{ev.event_date}T10:30:00+00:00"
            assert ev.origin_tz == "Asia/Kolkata"

    def test_normal_form_status_citation(self, mospi_events):
        for ev in mospi_events:
            assert isinstance(ev, NormalizedEvent)
            # register #4: ARC dates are subject to change (1-2 day slippage
            # observed) ⇒ PROVISIONAL always, never CONFIRMED from the PDF alone
            assert ev.status == "PROVISIONAL"
            assert ev.source_id == "MOSPI_ARC"
            assert ev.source_url == MOSPI_PDF_URL         # citation retained per event
            assert "PIB" in (ev.known_at_basis or "")
        assert _by_uid(mospi_events)["IN_CPI:2026-12"].event_date == "2026-12-12"

    def test_non_taxonomy_rows_are_not_events(self, mospi_events):
        # PLFS (10th/15th), ASUSE (21st), Flash Report (25th), ISP (29th) carry
        # no scoring-doc taxonomy type and must not become events
        dates = {e.event_date for e in mospi_events}
        for d in ("2026-11-10", "2026-11-15", "2026-11-21", "2026-11-25", "2026-11-29"):
            assert d not in dates


class TestMospiParseFailure:
    def test_not_a_pdf_raises(self):
        with pytest.raises(SB.ParseError, match="not a"):
            MospiArcFetcher().parse(b"<html>this is not a PDF</html>")

    def test_truncated_pdf_raises(self):
        raw = _load("mospi_arc.pdf")
        with pytest.raises(SB.ParseError):
            MospiArcFetcher().parse(raw[: len(raw) // 4])

    def test_pdf_shaped_garbage_raises(self):
        with pytest.raises(SB.ParseError):
            MospiArcFetcher().parse(b"%PDF-1.7\nno objects here\n%%EOF")

    def test_run_fetch_logs_parse_failed_and_reraises(self, db):
        class _Broken(MospiArcFetcher):
            def fetch(self):
                events = self.parse(b"%PDF-1.7\nlayout changed\n%%EOF")
                self._no_silent_empty(events)
                return SB.FetchResult(events=events, url=self.url)

        with pytest.raises(SB.ParseError):
            SB.run_fetch(db, _Broken(), fetched_at=T0)
        db.commit()
        logs = db.execute(select(M.EventFetchLogV2)).scalars().all()
        assert len(logs) == 1 and logs[0].outcome == "parse_failed"
        assert logs[0].source_id == "MOSPI_ARC"
        assert db.execute(select(M.EventRevisionV2)).scalars().all() == []   # no partial write


# ── RBI MPC schedule page (register #5, forward calendar) ─────────────────────

class TestRbiScheduleGolden:
    def test_fixture_bytes_match_the_manifest(self):
        meta = _manifest("rbi_mpc_schedule")
        assert hashlib.sha256(_load("rbi_mpc_schedule.html")).hexdigest() == meta["sha256"]

    def test_six_meetings_of_fy_2026_27(self, rbi_events):
        assert len(rbi_events) == 6
        assert [e.event_date for e in rbi_events] == [
            "2026-04-08", "2026-06-05", "2026-08-05",
            "2026-10-07", "2026-12-04", "2027-02-05"]
        # LOW-2: month-keyed uids (the MPC meets at most once per calendar
        # month) — a positional Nth-cell uid would shift on an inserted row
        assert [e.uid_hint for e in rbi_events] == [
            "RBI_MPC:2026-04", "RBI_MPC:2026-06", "RBI_MPC:2026-08",
            "RBI_MPC:2026-10", "RBI_MPC:2026-12", "RBI_MPC:2027-02"]

    def test_multi_day_meeting_window_vs_decision(self, rbi_events):
        # MANIFEST: "December 2, 3 and 4, 2026" — 3 meeting days, decision on
        # the final day; meeting dates are context, only the decision scores
        dec = _by_uid(rbi_events)["RBI_MPC:2026-12"]
        assert dec.meeting_start == "2026-12-02" and dec.meeting_end == "2026-12-04"
        assert dec.event_date == "2026-12-04"
        feb = _by_uid(rbi_events)["RBI_MPC:2027-02"]
        assert feb.meeting_start == "2027-02-03" and feb.meeting_end == "2027-02-05"

    def test_decision_10_00_ist_utc_conversion_intraday(self, rbi_events):
        dec = _by_uid(rbi_events)["RBI_MPC:2026-12"]
        assert dec.decision_ts_utc == "2026-12-04T04:30:00+00:00"   # 10:00 IST
        assert dec.event_ts_utc == dec.decision_ts_utc    # the decision IS the instant
        feb = _by_uid(rbi_events)["RBI_MPC:2027-02"]
        assert feb.decision_ts_utc == "2027-02-05T04:30:00+00:00"
        # 04:30 UTC is before the 15:30 IST close (10:00 UTC) — intraday,
        # same-session impact, unlike every other register source
        assert all(e.decision_ts_utc[11:] == "04:30:00+00:00" for e in rbi_events)

    def test_normal_form_status_citation_taxonomy(self, rbi_events):
        for ev in rbi_events:
            assert ev.event_type == "RBI_MPC"             # gate-required name, exact
            assert ev.status == "CONFIRMED"               # firm tier-1 FY-schedule dates
            assert ev.source_id == "RBI_MPC_SCHEDULE"
            assert ev.source_url == RBI.URL               # citation retained per event
            assert ev.origin_tz == "Asia/Kolkata"
            assert "Meeting Schedule of the Monetary Policy Committee" in ev.known_at_basis

    def test_fy_gap_is_not_papered_over(self, rbi_events):
        # FY 2027-28 is unpublished (register: structural Jan-Mar gap, surfaces
        # via horizon watch) — the parser must not invent later meetings
        assert max(e.event_date for e in rbi_events) == "2027-02-05"


class TestRbiScheduleParseFailure:
    def test_page_without_schedule_heading_raises(self):
        with pytest.raises(SB.ParseError, match="heading"):
            RbiMpcScheduleFetcher().parse(b"<html><body>Press Releases</body></html>")

    def test_mangled_schedule_cell_raises_not_drops(self):
        raw = _load("rbi_mpc_schedule.html")
        mangled = raw.replace(b"December 2, 3 and 4, 2026", b"December (dates to follow)")
        assert mangled != raw
        # defensive-regex contract: parse failure alerts rather than silently
        # dropping the December meeting
        with pytest.raises(SB.ParseError):
            RbiMpcScheduleFetcher().parse(mangled)


# ── RBI press-release RSS (register #5, detection channel) ────────────────────

class TestRbiRss:
    def test_fixture_bytes_match_the_manifest(self):
        meta = _manifest("rbi_press_rss")
        assert hashlib.sha256(_load("rbi_press_rss.xml")).hexdigest() == meta["sha256"]

    def test_items_parse_with_ist_implied_pubdates(self, rss_items):
        assert len(rss_items) == 10
        # newest item: 'Fri, 13 Nov 2026 14:55:00' — no TZ suffix, IST implied
        assert rss_items[0].pub_ts_utc == "2026-11-13T09:25:00+00:00"
        assert rss_items[0].pub_raw == "Fri, 13 Nov 2026 14:55:00"
        for it in rss_items:
            assert it.title and it.link.startswith("https://www.rbi.org.in/")
            assert it.pub_ts_utc.endswith("+00:00")

    def test_cdata_entity_quirk_decodes(self, rss_items):
        # '&#8377;' arrives entity-encoded INSIDE CDATA (register quirk)
        underwriting = [it for it in rss_items if "Underwriting Auction for sale" in it.title]
        assert underwriting and "₹" in underwriting[0].title      # ₹34,000 crore

    def test_items_are_detection_tier_not_events(self, rss_items):
        # by design: no forward dates, no NormalizedEvents from the firehose
        assert all(isinstance(it, RssItem) for it in rss_items)
        assert not any(isinstance(it, NormalizedEvent) for it in rss_items)
        assert not isinstance(RbiPressRss(), SB.Fetcher)   # never driven by run_fetch

    def test_keyword_filter_has_no_false_positives(self, rss_items):
        # today's feed is VRRR/auction noise — 'Reverse Repo' must NOT match
        # the register's 'Repo Rate' keyword, and no item is MPC-related
        assert mpc_related(rss_items) == ()
        assert match_decision_release(rss_items, dt.date(2026, 12, 4)) is None

    def test_decision_release_matches_only_on_keywords_and_date(self, rss_items):
        mpc = RssItem(title="Monetary Policy Statement, 2026-27: Resolution of the "
                            "Monetary Policy Committee (MPC) December 2-4, 2026",
                      link="https://www.rbi.org.in/scripts/BS_PressReleaseDisplay.aspx?prid=99999",
                      pub_ts_utc="2026-12-04T04:35:00+00:00",
                      pub_raw="Fri, 04 Dec 2026 10:05:00")
        items = (*rss_items, mpc)
        assert mpc_related(items) == (mpc,)
        assert match_decision_release(items, dt.date(2026, 12, 4)) is mpc
        assert match_decision_release(items, dt.date(2027, 2, 5)) is None
        # confirmation stays a RETURNED FACT for the store's cited revision
        # path — nothing here mutated any event status (pure functions)

    def test_garbage_feed_raises(self):
        with pytest.raises(SB.ParseError):
            parse_rss(b"\xef\xbb\xbfnot xml at all")
        with pytest.raises(SB.ParseError, match="zero <item>"):
            parse_rss(b"<rss version='2.0'><channel><title>empty</title></channel></rss>")


# ── offline ingest through the store (acceptance a + b + c end-to-end) ────────

def _fixture_fetcher(cls, name: str, mutate=None, patch_events=None):
    raw = _load(name)
    if mutate is not None:
        raw = mutate(raw)
        assert raw != _load(name), "mutation did not apply"

    class _FixtureFetcher(cls):
        _raw = raw
        _patch = staticmethod(patch_events) if patch_events else None

        def fetch(self):
            events = self.parse(self._raw)
            if self._patch is not None:
                events = self._patch(events)
            self._no_silent_empty(events)
            return SB.FetchResult(events=tuple(events), url=self.url,
                                  content_sha256=hashlib.sha256(self._raw).hexdigest())

    return _FixtureFetcher()


class TestIngestThroughStore:
    def test_each_fetcher_ingests_its_fixture(self, db):
        for cls, name, n in ((MospiArcFetcher, "mospi_arc.pdf", 29),
                             (RbiMpcScheduleFetcher, "rbi_mpc_schedule.html", 6)):
            log = SB.run_fetch(db, _fixture_fetcher(cls, name), fetched_at=T0)
            assert log.outcome == "ok" and log.events_new == n and log.events_revised == 0
        db.commit()
        cpi = ST.get_head(db, "IN_CPI:2026-12")
        assert cpi is not None and cpi.event_ts_utc == "2026-12-12T10:30:00+00:00"
        assert cpi.first_discovered == T0 and cpi.status == "PROVISIONAL"
        mpc = ST.get_head(db, "RBI_MPC:2026-12")
        assert mpc.decision_ts_utc == "2026-12-04T04:30:00+00:00"
        assert mpc.status == "CONFIRMED"
        assert mpc.meeting_start == "2026-12-02" and mpc.meeting_end == "2026-12-04"

    def test_unchanged_refetch_is_idempotent(self, db):
        SB.run_fetch(db, _fixture_fetcher(MospiArcFetcher, "mospi_arc.pdf"), fetched_at=T0)
        db.commit()
        n = len(db.execute(select(M.EventRevisionV2)).scalars().all())
        log2 = SB.run_fetch(db, _fixture_fetcher(MospiArcFetcher, "mospi_arc.pdf"), fetched_at=T1)
        db.commit()
        assert log2.outcome == "unchanged"              # sha short-circuit
        assert len(db.execute(select(M.EventRevisionV2)).scalars().all()) == n
        sha = hashlib.sha256(_load("mospi_arc.pdf")).hexdigest()
        logs = db.execute(select(M.EventFetchLogV2).order_by(M.EventFetchLogV2.id)).scalars().all()
        assert [l.content_sha256 for l in logs] == [sha, sha]

    def test_rbi_changed_date_one_revision_head_revised(self, db):
        SB.run_fetch(db, _fixture_fetcher(RbiMpcScheduleFetcher, "rbi_mpc_schedule.html"),
                     fetched_at=T0)
        db.commit()
        # RBI moves the December meeting a week later (same month ⇒ same uid)
        moved = _fixture_fetcher(RbiMpcScheduleFetcher, "rbi_mpc_schedule.html",
                                 mutate=lambda raw: raw.replace(b"December 2, 3 and 4, 2026",
                                                                b"December 9, 10 and 11, 2026"))
        log = SB.run_fetch(db, moved, fetched_at=T2)
        db.commit()
        assert log.outcome == "ok" and log.events_revised == 1 and log.events_new == 0
        head = ST.get_head(db, "RBI_MPC:2026-12")
        assert head.status == "REVISED"                 # never a silent re-confirmation
        assert head.event_date == "2026-12-11" and head.meeting_start == "2026-12-09"
        assert head.decision_ts_utc == "2026-12-11T04:30:00+00:00"
        revs = ST.revisions_of(db, "RBI_MPC:2026-12")
        assert len(revs) == 2 and revs[1].change_kind == "date_change"
        assert revs[1].fetch_log_id == log.id           # provenance chain

    def test_rbi_inserted_off_cycle_meeting_does_not_shift_uids(self, db):
        # LOW-2 proof: an off-cycle meeting row inserted mid-table adds ONE
        # new event; with positional uids every later meeting's uid would
        # shift and spray spurious date_change revisions
        SB.run_fetch(db, _fixture_fetcher(RbiMpcScheduleFetcher, "rbi_mpc_schedule.html"),
                     fetched_at=T0)
        db.commit()
        inserted = _fixture_fetcher(
            RbiMpcScheduleFetcher, "rbi_mpc_schedule.html",
            mutate=lambda raw: raw.replace(
                b"<td>December 2, 3 and 4, 2026</td>",
                b"<td>November 17 and 18, 2026</td></tr><tr>"
                b"<td>December 2, 3 and 4, 2026</td>"))
        log = SB.run_fetch(db, inserted, fetched_at=T1)
        db.commit()
        assert log.outcome == "ok"
        assert log.events_new == 1 and log.events_revised == 0   # no spurious date_changes
        off = ST.get_head(db, "RBI_MPC:2026-11")
        assert off is not None and off.event_date == "2026-11-18"
        for uid, date in (("RBI_MPC:2026-12", "2026-12-04"), ("RBI_MPC:2027-02", "2027-02-05")):
            head = ST.get_head(db, uid)
            assert head.event_date == date and head.status == "CONFIRMED"
            assert len(ST.revisions_of(db, uid)) == 1            # untouched

    def test_iip_slippage_is_a_date_change_not_a_new_event(self, db):
        # MEDIUM-5 proof: IN_IIP uses the monthly slot exactly as IN_CPI, so a
        # slipped release date revises the existing event instead of creating
        # a duplicate under a date-embedding uid
        SB.run_fetch(db, _fixture_fetcher(MospiArcFetcher, "mospi_arc.pdf"), fetched_at=T0)
        db.commit()
        assert ST.get_head(db, "IN_IIP:2026-11").event_date == "2026-11-28"

        def slip(events):
            out = []
            for ev in events:
                if ev.uid_hint == "IN_IIP:2026-11":
                    ev = dataclasses.replace(ev, event_date="2026-11-30",
                                             event_ts_utc="2026-11-30T10:30:00+00:00")
                out.append(ev)
            return tuple(out)

        slipped = _fixture_fetcher(MospiArcFetcher, "mospi_arc.pdf",
                                   mutate=lambda raw: raw + b"\n% revised",
                                   patch_events=slip)
        log = SB.run_fetch(db, slipped, fetched_at=T2)
        db.commit()
        assert log.outcome == "ok" and log.events_revised == 1 and log.events_new == 0
        head = ST.get_head(db, "IN_IIP:2026-11")
        assert head.event_date == "2026-11-30" and head.status == "PROVISIONAL"
        revs = ST.revisions_of(db, "IN_IIP:2026-11")
        assert len(revs) == 2 and revs[1].change_kind == "date_change"
        # the June double (April + May data released in one month) still
        # yields two distinct events via the :2 collision suffix
        assert ST.get_head(db, "IN_IIP:2026-06").event_date == "2026-06-01"
        assert ST.get_head(db, "IN_IIP:2026-06:2").event_date == "2026-06-28"

    def test_mospi_slippage_stays_provisional_with_date_change(self, db):
        SB.run_fetch(db, _fixture_fetcher(MospiArcFetcher, "mospi_arc.pdf"), fetched_at=T0)
        db.commit()

        # a revised ARC slips Dec CPI 12th → 14th (the register's observed
        # failure mode); the monthly-slot uid keeps the event identity
        def slip(events):
            out = []
            for ev in events:
                if ev.uid_hint == "IN_CPI:2026-12":
                    ev = dataclasses.replace(ev, event_date="2026-12-14",
                                             event_ts_utc="2026-12-14T10:30:00+00:00")
                out.append(ev)
            return tuple(out)

        slipped = _fixture_fetcher(MospiArcFetcher, "mospi_arc.pdf",
                                   mutate=lambda raw: raw + b"\n% revised",
                                   patch_events=slip)
        log = SB.run_fetch(db, slipped, fetched_at=T2)
        db.commit()
        assert log.outcome == "ok" and log.events_revised == 1 and log.events_new == 0
        head = ST.get_head(db, "IN_CPI:2026-12")
        assert head.event_date == "2026-12-14"
        assert head.status == "PROVISIONAL"             # still awaiting PIB confirmation
        revs = ST.revisions_of(db, "IN_CPI:2026-12")
        assert len(revs) == 2 and revs[1].change_kind == "date_change"

    def test_generic_ua_identifies_no_person(self):
        for f in (MospiArcFetcher(), RbiMpcScheduleFetcher()):
            assert f.user_agent() == SB.GENERIC_UA and "@" not in f.user_agent()
            assert f.cadence in SB.CADENCES and isinstance(f, SB.Fetcher)
        assert RbiPressRss().user_agent() == SB.GENERIC_UA
