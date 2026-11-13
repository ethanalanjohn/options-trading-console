"""
Stage-2 CROSS-SOURCE integration pass (CALENDAR_EVENT_RISK_SPECIFICATION.md §7,
Stage 2): every shipped fetcher's saved fixture ingested end-to-end through
store.py into ONE temp DB, manual categories seeded alongside, then re-ingested
unchanged — all fetch-log rows 'unchanged', zero new revisions.

This file is the whole-system complement to the per-region suites
(test_eventcal_sources_us/india/europe.py) and the unit suite
(test_eventcal_store.py, test_eventcal_pit.py): one database, all nine
calendar feeds plus the two seeded manual categories, exercising

  (b) idempotent re-ingest across EVERY source at once — both the sha256
      short-circuit path and the field-comparison path (content_sha256=None);
  (d) the append-only triggers on the fully populated tables;
  (e) as_of() end-to-end: nothing exists before the first ingest instant, and
      the full cross-source view reproduces at any instant at/after it;
plus cross-source uid/dedup hygiene: event_uids are globally unique and
distinct event families never collapse into one head (dedup rule 4).

All offline: fixtures in tests/fixtures/eventcal/ only, zero network.
"""
from __future__ import annotations

import datetime as dt
import hashlib
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import DatabaseError
from sqlalchemy.orm import sessionmaker

from backend.eventcal import models as M
from backend.eventcal import store as ST
from backend.eventcal.sources import bea, bls, fomc
from backend.eventcal.sources import manual as MN
from backend.eventcal.sources.boe import BoeMpcFetcher
from backend.eventcal.sources.boj import BojMpmFetcher
from backend.eventcal.sources.ecb import EcbGcFetcher
from backend.eventcal.sources.mospi import MospiArcFetcher
from backend.eventcal.sources.rbi import RbiMpcScheduleFetcher

FIXTURES = Path(__file__).parent / "fixtures" / "eventcal"

TODAY = dt.date(2026, 11, 13)               # the manifest's fetch date (fixes FOMC statuses)
T_BEFORE = "2026-11-13T10:59:59+00:00"
T0 = "2026-11-13T11:00:00+00:00"            # first ingest of every source
T1 = "2026-11-20T11:00:00+00:00"            # unchanged re-ingest (sha short-circuit)
T2 = "2026-11-27T11:00:00+00:00"            # unchanged re-ingest (field comparison)


def _read(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


@pytest.fixture(scope="module")
def feeds():
    """(source_id, url, fixture bytes, parsed events) for every Stage-2 fetcher,
    parsed once per module.  BLS CPI and Employment Situation share the
    BLS_SCHEDULE source_id (two URLs of one register entry), which also makes
    the re-ingest exercise the field-comparison path for them."""
    out = []
    raw = _read("bea_release_dates.json")
    out.append(("BEA_JSON", bea.BEA_URL, raw, bea.parse(raw)))
    raw = _read("bls_cpi_schedule.html")
    out.append(("BLS_SCHEDULE", bls.CPI_URL, raw, bls.parse(raw, "cpi")))
    raw = _read("bls_empsit_schedule.html")
    out.append(("BLS_SCHEDULE", bls.EMPSIT_URL, raw, bls.parse(raw, "empsit")))
    raw = _read("fomc_calendar.html")
    out.append(("FED_FOMC", fomc.FOMC_URL, raw, fomc.parse(raw, today=TODAY)))
    for fetcher, name in ((MospiArcFetcher(), "mospi_arc.pdf"),
                          (RbiMpcScheduleFetcher(), "rbi_mpc_schedule.html"),
                          (EcbGcFetcher(), "ecb_gc_calendar.html"),
                          (BoeMpcFetcher(), "boe_calendar.html"),
                          (BojMpmFetcher(), "boj_calendar.html")):
        raw = _read(name)
        out.append((fetcher.source_id, fetcher.url, raw, fetcher.parse(raw)))
    return out


@pytest.fixture()
def db(tmp_path):
    eng = create_engine(f"sqlite:///{tmp_path / 'ec.db'}")
    M.ensure_tables(eng)
    S = sessionmaker(bind=eng)
    with S() as s:
        yield s


def _ingest_all(db, feeds, at, *, with_sha=True):
    logs = []
    for source_id, url, raw, events in feeds:
        logs.append(ST.ingest(
            db, source_id=source_id, url=url, events=events, fetched_at=at,
            content_sha256=hashlib.sha256(raw).hexdigest() if with_sha else None))
    db.commit()
    return logs


def _revision_rows(db):
    return db.execute(select(M.EventRevisionV2)).scalars().all()


class TestCrossSourceEndToEnd:
    def test_all_fixtures_ingest_then_reingest_unchanged(self, db, feeds):
        total = sum(len(events) for _, _, _, events in feeds)

        # ── first pass: every fixture through store.ingest into one DB ──────
        logs = _ingest_all(db, feeds, T0)
        assert [l.outcome for l in logs] == ["ok"] * len(feeds)
        assert [l.events_new for l in logs] == [len(ev) for _, _, _, ev in feeds]
        assert all(l.events_revised == 0 for l in logs)

        # manual categories seeded alongside (spec: Budget Feb-1 ESTIMATED, OPEC TBA)
        seeded = MN.seed_manual_categories(db, today=TODAY)
        db.commit()
        assert seeded == {"budget_seeded": True, "opec_seeded": True}
        total += 2

        heads = db.execute(select(M.EventV2)).scalars().all()
        assert len(heads) == total                       # no cross-source collapse
        assert len({h.event_uid for h in heads}) == total
        # every source contributed and every head is exactly one 'discovered' revision
        assert {h.source_id for h in heads} >= {"BEA_JSON", "BLS_SCHEDULE", "FED_FOMC",
                                                "MOSPI_ARC", "RBI_MPC_SCHEDULE",
                                                "ECB_GC_CALENDAR", "BOE_MPC_DATES",
                                                "BOJ_MPM_SCHEDULE"}
        assert all(h.revision_seq == 1 for h in heads)
        revs = _revision_rows(db)
        assert len(revs) == total
        assert {r.change_kind for r in revs} == {"discovered"}
        # distinct event families never share a head (dedup rule 4): one date
        # may carry several families, but (type, date) pairs stay distinct per uid
        assert len({(h.event_type, h.event_date, h.event_uid) for h in heads}) == total

        # ── second pass: unchanged content, sha short-circuit (acceptance b) ─
        logs2 = _ingest_all(db, feeds, T1)
        assert [l.outcome for l in logs2] == ["unchanged"] * len(feeds)
        assert all((l.events_new, l.events_revised) == (0, 0) for l in logs2)
        assert len(_revision_rows(db)) == total          # ZERO new revisions
        # manual re-seed is idempotent too
        assert MN.seed_manual_categories(db, today=TODAY) == \
            {"budget_seeded": False, "opec_seeded": False}
        db.commit()
        assert len(db.execute(select(M.EventV2)).scalars().all()) == total

        # ── third pass: no sha supplied → field-by-field comparison path ────
        logs3 = _ingest_all(db, feeds, T2, with_sha=False)
        assert [l.outcome for l in logs3] == ["unchanged"] * len(feeds)
        assert all((l.events_new, l.events_revised) == (0, 0) for l in logs3)
        assert len(_revision_rows(db)) == total

        # fetch log is the complete, append-only history: 3 rows per feed call
        flogs = db.execute(select(M.EventFetchLogV2)).scalars().all()
        assert len(flogs) == 3 * len(feeds)

        # ── as_of() across all sources (acceptance e, end-to-end) ───────────
        assert ST.as_of(db, T_BEFORE) == {}              # nothing exists yet
        view = ST.as_of(db, T2)
        assert set(view) == {h.event_uid for h in heads}
        assert all(r.change_kind == "discovered" for r in view.values())

        # ── append-only triggers on the fully populated DB (acceptance d) ───
        with pytest.raises(DatabaseError, match="append-only"):
            db.execute(text("UPDATE event_revision_v2 SET event_date='1999-01-01'"))
        db.rollback()
        with pytest.raises(DatabaseError, match="append-only"):
            db.execute(text("DELETE FROM event_fetch_log_v2"))
        db.rollback()
        assert len(_revision_rows(db)) == total          # nothing slipped through

    def test_uid_hints_are_globally_unique_across_sources(self, feeds):
        seen: dict[str, str] = {}
        for source_id, _, _, events in feeds:
            for ev in events:
                assert ev.uid_hint, f"{source_id}: fetcher emitted an event without a uid_hint"
                assert ev.uid_hint not in seen, \
                    f"uid_hint {ev.uid_hint!r} emitted by both {seen[ev.uid_hint]} and {source_id}"
                seen[ev.uid_hint] = source_id
