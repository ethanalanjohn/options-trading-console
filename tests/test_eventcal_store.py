"""
Stage-2 acceptance tests for backend/eventcal — store, triggers, normal form,
dedup, manual-entry audit trail, parse-failure contract.

Covers the staged-delivery acceptance items (CALENDAR_EVENT_RISK_SPECIFICATION.md §7):
  (b) idempotent re-ingest → fetch_log 'unchanged', zero revisions;
  (c) changed date → exactly one revision change_kind=date_change, head REVISED;
  (d) UPDATE/DELETE on event_revision_v2 raises (and on event_fetch_log_v2);
  (f) parse failure raises and logs parse_failed — never an empty success;
plus lifecycle-transition enforcement and the data-quality §6 manual audit trail.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import json
import logging

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import DatabaseError
from sqlalchemy.orm import sessionmaker

from backend.eventcal import dedup as DD
from backend.eventcal import models as M
from backend.eventcal import store as ST
from backend.eventcal.normalize import (NormalizationError, map_status, normalize_event, to_utc_iso)
from backend.eventcal.sources import base as SB
from backend.eventcal.sources import manual as MN

T0 = "2026-11-10T06:00:00+00:00"
T1 = "2026-11-11T06:00:00+00:00"
T2 = "2026-11-12T06:00:00+00:00"


@pytest.fixture()
def db(tmp_path):
    eng = create_engine(f"sqlite:///{tmp_path / 'ec.db'}")
    M.ensure_tables(eng)
    S = sessionmaker(bind=eng)
    with S() as s:
        yield s


def _cpi(date="2026-12-12", status="CONFIRMED", **kw):
    kw.setdefault("uid_hint", "IN_CPI:2026-12")
    return normalize_event(event_type="IN_CPI", event_date=date, status=status,
                           title="India CPI (MoSPI)", source_id="MOSPI_ARC",
                           source_url="https://www.mospi.gov.in/arc.pdf",
                           event_ts=dt.datetime.fromisoformat(f"{date}T16:00:00"),
                           origin_tz="Asia/Kolkata", **kw)


def _revision_count(db, uid=None):
    rows = db.execute(select(M.EventRevisionV2)).scalars().all()
    return len([r for r in rows if uid is None or r.event_uid == uid])


# ── insert / head-revision invariants ─────────────────────────────────────────

class TestInsert:
    def test_insert_creates_head_plus_revision_one_in_one_transaction(self, db):
        head = ST.insert_event(db, _cpi(), entered_by="fetcher:MOSPI_ARC", recorded_at=T0)
        db.commit()
        assert head.event_uid == "IN_CPI:2026-12" and head.revision_seq == 1
        assert head.first_discovered == T0 and head.status == "CONFIRMED"
        revs = ST.revisions_of(db, head.event_uid)
        assert len(revs) == 1 and revs[0].change_kind == "discovered" and revs[0].recorded_at == T0
        # the head is a projection of the revision — field-identical snapshot
        for f in ("event_type", "event_date", "event_ts_utc", "status", "title", "source_url"):
            assert getattr(head, f) == getattr(revs[0], f)

    def test_uid_convention_and_seq_without_hint(self, db):
        ev = normalize_event(event_type="GST_COUNCIL", event_date="2026-12-20", status="PROVISIONAL",
                             title="GST Council", source_id="MANUAL_GST", source_url="https://x")
        h1 = ST.insert_event(db, ev, entered_by="manual:op")
        h2 = ST.insert_event(db, ev, entered_by="manual:op")
        assert h1.event_uid == "GST_COUNCIL:2026-12-20:1" and h2.event_uid == "GST_COUNCIL:2026-12-20:2"

    def test_first_discovery_cannot_assert_revised(self, db):
        with pytest.raises(ST.StoreError, match="REVISED"):
            ST.insert_event(db, _cpi(status="REVISED"), entered_by="fetcher:MOSPI_ARC")


# ── (b) idempotent re-ingest ──────────────────────────────────────────────────

class TestIdempotence:
    def test_unchanged_reingest_logs_unchanged_and_writes_zero_revisions(self, db):
        log1 = ST.ingest(db, source_id="MOSPI_ARC", url="https://mospi/arc.pdf",
                         events=[_cpi()], fetched_at=T0)
        db.commit()
        assert log1.outcome == "ok" and log1.events_new == 1 and log1.events_revised == 0
        n = _revision_count(db)
        log2 = ST.ingest(db, source_id="MOSPI_ARC", url="https://mospi/arc.pdf",
                         events=[_cpi()], fetched_at=T1)
        db.commit()
        assert log2.outcome == "unchanged"
        assert log2.events_new == 0 and log2.events_revised == 0
        assert _revision_count(db) == n                      # ZERO new revisions
        logs = db.execute(select(M.EventFetchLogV2).order_by(M.EventFetchLogV2.id)).scalars().all()
        assert [l.outcome for l in logs] == ["ok", "unchanged"]

    def test_content_sha_short_circuit(self, db):
        sha = "ab" * 32
        ST.ingest(db, source_id="BEA_JSON", url="https://bea/x.json",
                  events=[_cpi(uid_hint="US_GDP:2026-Q3")], content_sha256=sha, fetched_at=T0)
        n = _revision_count(db)
        log2 = ST.ingest(db, source_id="BEA_JSON", url="https://bea/x.json",
                         events=[_cpi(uid_hint="US_GDP:2026-Q3")], content_sha256=sha, fetched_at=T1)
        assert log2.outcome == "unchanged" and _revision_count(db) == n


# ── (c) a changed date ────────────────────────────────────────────────────────

class TestDateChange:
    def test_changed_date_writes_one_date_change_revision_and_head_revised(self, db):
        ST.ingest(db, source_id="MOSPI_ARC", url="https://mospi/arc.pdf", events=[_cpi()], fetched_at=T0)
        db.commit()
        slipped = _cpi(date="2026-12-14")                    # MoSPI slippage, source still says CONFIRMED
        log = ST.ingest(db, source_id="MOSPI_ARC", url="https://mospi/arc.pdf",
                        events=[slipped], fetched_at=T1)
        db.commit()
        assert log.events_revised == 1 and log.events_new == 0
        head = ST.get_head(db, "IN_CPI:2026-12")
        assert head.status == "REVISED" and head.event_date == "2026-12-14" and head.revision_seq == 2
        revs = ST.revisions_of(db, "IN_CPI:2026-12")
        assert len(revs) == 2                                # exactly one new revision
        assert revs[1].change_kind == "date_change" and revs[1].status == "REVISED"
        assert revs[1].fetch_log_id == log.id                # provenance chain
        # re-ingesting the SAME slipped content again is idempotent (REVISED head
        # re-asserted as CONFIRMED with identical fields ⇒ unchanged)
        log3 = ST.ingest(db, source_id="MOSPI_ARC", url="https://mospi/arc.pdf",
                         events=[_cpi(date="2026-12-14")], fetched_at=T2)
        assert log3.outcome == "unchanged" and len(ST.revisions_of(db, "IN_CPI:2026-12")) == 2

    def test_manual_date_correction_on_confirmed_head_forces_revised(self, db):
        # MEDIUM-1 proof: the REVISED forcing keys on the ACTUAL field diff,
        # so a manual correction (manual.py always passes its own
        # change_kind='manual_correction') that moves a confirmed date can
        # never leave the head silently CONFIRMED
        ST.insert_event(db, _cpi(status="CONFIRMED"), entered_by="fetcher:MOSPI_ARC", recorded_at=T0)
        db.commit()
        MN.manual_entry(db, category="PIB", entered_by="op",
                        basis_url="https://pib.gov.in/release", reason="date corrected per PIB",
                        event_type="IN_CPI", event_date="2026-12-14", status="CONFIRMED",
                        title="India CPI (MoSPI)", uid_hint="IN_CPI:2026-12", recorded_at=T1)
        db.commit()
        head = ST.get_head(db, "IN_CPI:2026-12")
        assert head.event_date == "2026-12-14"
        assert head.status == "REVISED"                      # never a silent re-confirmation
        revs = ST.revisions_of(db, "IN_CPI:2026-12")
        assert len(revs) == 2 and revs[1].change_kind == "manual_correction"
        assert revs[1].status == "REVISED"

    def test_direct_revise_with_explicit_kind_also_forces_revised(self, db):
        # same forcing for ANY change source passing its own change_kind
        ST.insert_event(db, _cpi(status="CONFIRMED"), entered_by="fetcher:MOSPI_ARC", recorded_at=T0)
        ST.revise_event(db, "IN_CPI:2026-12", {"event_date": "2026-12-15"},
                        entered_by="manual:op", change_kind="manual_correction")
        assert ST.get_head(db, "IN_CPI:2026-12").status == "REVISED"


# ── confirmed head vs lower-confidence re-assertion (MEDIUM-2) ────────────────

class TestLowerConfidenceReassertion:
    def _confirm_by_hand(self, db):
        ST.ingest(db, source_id="MOSPI_ARC", url="https://mospi/arc.pdf",
                  events=[_cpi(status="PROVISIONAL")], fetched_at=T0)
        db.commit()
        # the register's PIB workflow confirms the date by hand
        MN.manual_entry(db, category="PIB", entered_by="op", basis_url="https://pib.gov.in/x",
                        reason="PIB release-day confirmation", event_type="IN_CPI",
                        event_date="2026-12-12", status="CONFIRMED", title="India CPI (MoSPI)",
                        event_ts=dt.datetime.fromisoformat("2026-12-12T16:00:00"),
                        origin_tz="Asia/Kolkata", uid_hint="IN_CPI:2026-12", recorded_at=T1)
        db.commit()
        assert ST.get_head(db, "IN_CPI:2026-12").status == "CONFIRMED"

    def test_lower_confidence_reassertion_with_same_dates_is_unchanged(self, db):
        # MEDIUM-2 proof (a): after a manual CONFIRMED, a changed-content
        # fetch from the original lower-confidence source re-asserting
        # PROVISIONAL with IDENTICAL material fields is the same knowledge —
        # 'unchanged', zero revisions, no TransitionError, head untouched
        self._confirm_by_hand(db)
        n = _revision_count(db)
        log = ST.ingest(db, source_id="MOSPI_ARC", url="https://mospi/arc-rev2.pdf",
                        events=[_cpi(status="PROVISIONAL")], fetched_at=T2)
        db.commit()
        assert log.outcome == "unchanged"
        assert log.events_new == 0 and log.events_revised == 0
        assert _revision_count(db) == n
        assert ST.get_head(db, "IN_CPI:2026-12").status == "CONFIRMED"

    def test_transition_anomaly_is_per_event_not_a_batch_abort(self, db):
        # MEDIUM-2 proof (b): a genuinely impossible per-event transition is
        # recorded as an anomaly on the fetch-log row (not counted as a
        # success) and the REST of the batch still lands
        ST.insert_event(db, _cpi(status="CONFIRMED"), entered_by="fetcher:MOSPI_ARC", recorded_at=T0)
        ST.revise_event(db, "IN_CPI:2026-12", {"status": "CANCELLED"}, entered_by="manual:op",
                        change_note="postponed, basis cited")
        db.commit()
        bad = _cpi(date="2026-12-14")                        # CONFIRMED again on a terminal head
        other = _cpi(date="2027-01-12", uid_hint="IN_CPI:2027-01")
        log = ST.ingest(db, source_id="MOSPI_ARC", url="https://mospi/arc.pdf",
                        events=[bad, other], fetched_at=T1)
        db.commit()
        assert log.outcome == "ok"
        assert log.events_new == 1 and log.events_revised == 0   # anomaly NOT counted a success
        assert "IN_CPI:2026-12" in (log.error or "")             # honest per-event note
        assert ST.get_head(db, "IN_CPI:2026-12").status == "CANCELLED"   # untouched
        assert ST.get_head(db, "IN_CPI:2027-01") is not None             # batch continued


# ── ingest atomicity (MEDIUM-3) ───────────────────────────────────────────────

class TestIngestAtomicity:
    def test_mid_batch_failure_rolls_back_everything_even_if_caller_commits(self, db):
        # MEDIUM-3 proof: a non-transition failure mid-batch (here: a first
        # discovery asserting REVISED) aborts the WHOLE batch under the
        # SAVEPOINT — no heads, no revisions and no 'ok' log row survive even
        # a sloppy caller's commit; one honest 'ingest_failed' row remains
        good = _cpi()
        bad = dataclasses.replace(_cpi(date="2027-01-12", uid_hint="IN_CPI:2027-01"),
                                  status="REVISED")
        with pytest.raises(ST.StoreError):
            ST.ingest(db, source_id="MOSPI_ARC", url="https://mospi/arc.pdf",
                      events=[good, bad], fetched_at=T0)
        db.commit()                                          # sloppy caller commits anyway
        assert ST.get_head(db, "IN_CPI:2026-12") is None     # earlier write rolled back too
        assert _revision_count(db) == 0
        logs = db.execute(select(M.EventFetchLogV2)).scalars().all()
        assert len(logs) == 1 and logs[0].outcome == "ingest_failed"
        assert logs[0].events_new == 0 and logs[0].events_revised == 0
        assert "REVISED" in logs[0].error


# ── (d) append-only triggers ──────────────────────────────────────────────────

class TestAppendOnlyTriggers:
    def test_update_on_event_revision_v2_raises(self, db):
        ST.insert_event(db, _cpi(), entered_by="fetcher:MOSPI_ARC", recorded_at=T0)
        db.commit()
        with pytest.raises(DatabaseError, match="append-only"):
            db.execute(text("UPDATE event_revision_v2 SET event_date='1999-01-01'"))
        db.rollback()

    def test_delete_on_event_revision_v2_raises(self, db):
        ST.insert_event(db, _cpi(), entered_by="fetcher:MOSPI_ARC", recorded_at=T0)
        db.commit()
        with pytest.raises(DatabaseError, match="append-only"):
            db.execute(text("DELETE FROM event_revision_v2"))
        db.rollback()

    def test_orm_update_of_a_revision_raises_too(self, db):
        ST.insert_event(db, _cpi(), entered_by="fetcher:MOSPI_ARC", recorded_at=T0)
        db.commit()
        rev = db.execute(select(M.EventRevisionV2)).scalars().first()
        rev.title = "tampered"
        with pytest.raises(DatabaseError, match="append-only"):
            db.commit()
        db.rollback()

    def test_insert_or_replace_cannot_bypass_append_only(self, tmp_path):
        # LOW-1 proof: REPLACE's implicit DELETE bypasses trg_erv2_no_delete
        # while recursive_triggers is OFF (the SQLite default) — the app
        # engine's connect hook (backend/db/session._set_sqlite_pragma) turns
        # it ON per connection
        from sqlalchemy import event as sa_event

        from backend.db import session as app_session
        eng = create_engine(f"sqlite:///{tmp_path / 'rt.db'}")
        sa_event.listen(eng, "connect", app_session._set_sqlite_pragma)
        M.ensure_tables(eng)
        S = sessionmaker(bind=eng)
        with S() as s:
            ST.insert_event(s, _cpi(), entered_by="fetcher:MOSPI_ARC", recorded_at=T0)
            s.commit()
            with pytest.raises(DatabaseError, match="append-only"):
                s.execute(text(
                    "INSERT OR REPLACE INTO event_revision_v2 "
                    "(id, event_uid, revision_seq, recorded_at, event_type, event_date, "
                    " status, title, source_id, source_url, change_kind, entered_by) "
                    "SELECT id, event_uid, revision_seq, recorded_at, event_type, '1999-01-01', "
                    " status, title, source_id, source_url, change_kind, entered_by "
                    "FROM event_revision_v2"))
            s.rollback()
        # and the hook is wired on the app engine itself
        assert sa_event.contains(app_session._engine, "connect", app_session._set_sqlite_pragma)

    def test_fetch_log_is_append_only_as_well(self, db):
        ST.record_fetch_failure(db, source_id="BLS_SCHEDULE", url="https://bls/cpi.htm",
                                outcome="blocked", error="403")
        db.commit()
        with pytest.raises(DatabaseError, match="append-only"):
            db.execute(text("UPDATE event_fetch_log_v2 SET outcome='ok'"))
        db.rollback()
        with pytest.raises(DatabaseError, match="append-only"):
            db.execute(text("DELETE FROM event_fetch_log_v2"))
        db.rollback()


# ── lifecycle transitions (data-quality §1) ───────────────────────────────────

class TestTransitions:
    def test_backward_moves_are_rejected(self, db):
        ST.insert_event(db, _cpi(status="CONFIRMED"), entered_by="fetcher:MOSPI_ARC")
        with pytest.raises(ST.TransitionError):
            ST.revise_event(db, "IN_CPI:2026-12", {"status": "PROVISIONAL"}, entered_by="fetcher:MOSPI_ARC")

    def test_forward_skips_are_allowed(self, db):
        ST.insert_event(db, _cpi(status="TBA"), entered_by="manual:op")
        ST.revise_event(db, "IN_CPI:2026-12", {"status": "CONFIRMED"}, entered_by="manual:op")
        assert ST.get_head(db, "IN_CPI:2026-12").status == "CONFIRMED"

    def test_cancelled_and_completed_are_terminal(self, db):
        ST.insert_event(db, _cpi(status="CONFIRMED"), entered_by="fetcher:MOSPI_ARC")
        ST.revise_event(db, "IN_CPI:2026-12", {"status": "CANCELLED"}, entered_by="manual:op",
                        change_note="postponed, basis cited")
        with pytest.raises(ST.TransitionError):
            ST.revise_event(db, "IN_CPI:2026-12", {"status": "CONFIRMED"}, entered_by="manual:op")

    def test_revised_can_reconfirm_and_complete(self, db):
        ST.insert_event(db, _cpi(status="CONFIRMED"), entered_by="fetcher:MOSPI_ARC")
        ST.revise_event(db, "IN_CPI:2026-12", {"event_date": "2026-12-14"}, entered_by="fetcher:MOSPI_ARC")
        assert ST.get_head(db, "IN_CPI:2026-12").status == "REVISED"
        ST.revise_event(db, "IN_CPI:2026-12", {"status": "CONFIRMED"}, entered_by="manual:op")
        assert ST.get_head(db, "IN_CPI:2026-12").status == "CONFIRMED"


# ── (f) parse-failure contract on a dummy fetcher ─────────────────────────────

class _FailingFetcher(SB.BaseFetcher):
    source_id, url, cadence = "DUMMY_SRC", "https://dummy/schedule", "weekly"

    def fetch(self):
        raise SB.ParseError("layout changed: expected table not found")


class _EmptyFetcher(SB.BaseFetcher):
    source_id, url, cadence = "DUMMY_EMPTY", "https://dummy/empty", "weekly"

    def fetch(self):
        return SB.FetchResult(events=(), url=self.url)       # an empty "success"


class _OkFetcher(SB.BaseFetcher):
    source_id, url, cadence = "DUMMY_OK", "https://dummy/ok", "weekly"

    def fetch(self):
        return SB.FetchResult(events=(_cpi(uid_hint="DUMMY:2026-12"),), url=self.url,
                              content_sha256="cd" * 32)


class TestParseFailureContract:
    def test_parse_failure_raises_and_logs_parse_failed(self, db):
        with pytest.raises(SB.ParseError, match="layout changed"):
            SB.run_fetch(db, _FailingFetcher(), fetched_at=T0)
        db.commit()
        logs = db.execute(select(M.EventFetchLogV2)).scalars().all()
        assert len(logs) == 1 and logs[0].outcome == "parse_failed"
        assert logs[0].source_id == "DUMMY_SRC" and "layout changed" in logs[0].error
        assert _revision_count(db) == 0                      # never a partial write

    def test_zero_events_is_never_an_empty_success(self, db):
        with pytest.raises(SB.ParseError, match="zero events"):
            SB.run_fetch(db, _EmptyFetcher(), fetched_at=T0)
        log = db.execute(select(M.EventFetchLogV2)).scalars().one()
        assert log.outcome == "parse_failed"

    def test_success_path_ingests_through_the_store(self, db):
        log = SB.run_fetch(db, _OkFetcher(), fetched_at=T0)
        assert log.outcome == "ok" and log.events_new == 1
        assert ST.get_head(db, "DUMMY:2026-12") is not None
        log2 = SB.run_fetch(db, _OkFetcher(), fetched_at=T1)
        assert log2.outcome == "unchanged"                   # sha short-circuit

    def test_undeclared_cadence_is_refused(self, db):
        f = _OkFetcher()
        f.cadence = "whenever"
        with pytest.raises(ValueError, match="cadence"):
            SB.run_fetch(db, f)

    def test_generic_ua_identifies_no_person(self):
        ua = _OkFetcher().user_agent()
        assert ua == SB.GENERIC_UA and "@" not in ua


# ── manual entry: audit trail (data-quality §6) ───────────────────────────────

class TestManualEntry:
    def test_basis_url_is_mandatory(self, db):
        with pytest.raises(MN.ManualEntryError, match="basis"):
            MN.manual_entry(db, category="OPEC", entered_by="op", basis_url="  ", reason="r",
                            event_type="OPEC_MINISTERIAL", event_date="2026-11-29",
                            status="TBA", title="OPEC")

    def test_reason_is_mandatory(self, db):
        with pytest.raises(MN.ManualEntryError, match="reason"):
            MN.manual_entry(db, category="OPEC", entered_by="op", basis_url="https://opec.org",
                            reason="", event_type="OPEC_MINISTERIAL", event_date="2026-11-29",
                            status="TBA", title="OPEC")

    def test_completed_requires_announcement_url(self, db):
        with pytest.raises(MN.ManualEntryError, match="announcement"):
            MN.manual_entry(db, category="OPEC", entered_by="op", basis_url="https://opec.org",
                            reason="done", event_type="OPEC_MINISTERIAL", event_date="2026-11-29",
                            status="COMPLETED", title="OPEC")

    def test_audit_trail_records_who_what_when_basis_and_previous_values(self, db):
        head = MN.manual_entry(db, category="UNION_BUDGET", entered_by="rakhy",
                               basis_url="https://pib.gov.in/budget-session",
                               reason="Feb-1 convention", event_type="UNION_BUDGET",
                               event_date="2027-02-01", status="ESTIMATED",
                               title="Union Budget 2027", uid_hint="UNION_BUDGET:2027-02-01:1",
                               recorded_at=T0)
        db.commit()
        rev1 = ST.revisions_of(db, head.event_uid)[0]
        assert rev1.entered_by == "manual:rakhy" and rev1.fetch_log_id is None
        assert rev1.source_id == "MANUAL_UNION_BUDGET" and rev1.recorded_at == T0
        note1 = json.loads(rev1.change_note)
        assert note1["user_action"] == "create" and note1["reason"] == "Feb-1 convention"
        assert note1["basis_url"] == "https://pib.gov.in/budget-session"
        # correction: new revision, never an edit — previous + new values recorded
        MN.manual_entry(db, category="UNION_BUDGET", entered_by="rakhy",
                        basis_url="https://pib.gov.in/budget-session-2027",
                        reason="PIB confirmed the session calendar", event_type="UNION_BUDGET",
                        event_date="2027-02-01", status="CONFIRMED", title="Union Budget 2027",
                        uid_hint="UNION_BUDGET:2027-02-01:1", recorded_at=T1)
        db.commit()
        revs = ST.revisions_of(db, head.event_uid)
        assert len(revs) == 2 and revs[1].change_kind == "manual_correction"
        note2 = json.loads(revs[1].change_note)
        assert note2["user_action"] == "correct"
        assert note2["previous"]["status"] == "ESTIMATED" and note2["new"]["status"] == "CONFIRMED"
        assert ST.get_head(db, head.event_uid).status == "CONFIRMED"
        assert revs[0].status == "ESTIMATED"                 # first assertion intact, append-only

    def test_seed_manual_categories_budget_estimated_and_opec_tba(self, db):
        out = MN.seed_manual_categories(db, today=dt.date(2026, 11, 13))
        db.commit()
        assert out == {"budget_seeded": True, "opec_seeded": True}
        budget = ST.get_head(db, "UNION_BUDGET:2027-02-01:1")
        assert budget is not None and budget.status == "ESTIMATED"
        assert budget.source_id == "MANUAL_UNION_BUDGET"
        opec = ST.get_head(db, "OPEC_MINISTERIAL:2026-11-29:1")
        assert opec is not None and opec.status == "TBA" and opec.source_id == "MANUAL_OPEC"
        # the manual sources are register rows like any other (tier of the basis)
        srcs = {s.source_id: s for s in db.execute(select(M.EventSourceV2)).scalars()}
        assert srcs["MANUAL_UNION_BUDGET"].feed_type == "manual" and srcs["MANUAL_UNION_BUDGET"].tier == 1
        assert srcs["MANUAL_OPEC"].feed_type == "manual" and srcs["MANUAL_OPEC"].tier == 1
        # idempotent
        assert MN.seed_manual_categories(db, today=dt.date(2026, 11, 13)) == \
            {"budget_seeded": False, "opec_seeded": False}


    def test_seed_skips_past_default_opec_window(self, db, caplog):
        # LOW-3 proof: seeding a fresh DB after the hard-coded default window
        # date must not insert a TBA event already in the past — skipped with
        # a logged notice, never an invented future date
        with caplog.at_level(logging.INFO, logger="backend.eventcal.sources.manual"):
            out = MN.seed_manual_categories(db, today=dt.date(2026, 12, 15))
        db.commit()
        assert out["budget_seeded"] is True and out["opec_seeded"] is False
        assert ST.get_head(db, "OPEC_MINISTERIAL:2026-11-29:1") is None
        assert any("OPEC" in r.getMessage() and "skipping" in r.getMessage()
                   for r in caplog.records)

    def test_seed_supplied_window_still_seeds_after_default_passed(self, db):
        # the other branch: an explicitly supplied window seeds as before
        out = MN.seed_manual_categories(db, today=dt.date(2026, 12, 15),
                                        opec_window_date="2027-06-01")
        db.commit()
        assert out["opec_seeded"] is True
        head = ST.get_head(db, "OPEC_MINISTERIAL:2027-06-01:1")
        assert head is not None and head.status == "TBA"


# ── normal form ───────────────────────────────────────────────────────────────

class TestNormalize:
    def test_fomc_14_et_maps_to_utc_winter_and_dst(self):
        assert to_utc_iso(dt.datetime(2026, 12, 9, 14, 0), "America/New_York") == "2026-12-09T19:00:00+00:00"
        assert to_utc_iso(dt.datetime(2027, 7, 28, 14, 0), "America/New_York") == "2027-07-28T18:00:00+00:00"

    def test_bls_0830_et_and_mospi_1600_ist(self):
        assert to_utc_iso(dt.datetime(2026, 12, 10, 8, 30), "America/New_York") == "2026-12-10T13:30:00+00:00"
        assert to_utc_iso(dt.datetime(2026, 12, 12, 16, 0), "Asia/Kolkata") == "2026-12-12T10:30:00+00:00"

    def test_naive_datetime_without_tz_is_refused(self):
        with pytest.raises(NormalizationError, match="timezone"):
            to_utc_iso(dt.datetime(2026, 12, 9, 14, 0))

    def test_status_mapping(self):
        assert map_status("tentative until confirmed") == "PROVISIONAL"
        assert map_status("Subject to Change") == "PROVISIONAL"
        assert map_status("scheduled") == "CONFIRMED"
        assert map_status("convention") == "ESTIMATED"
        assert map_status(None) == "TBA" and map_status("") == "TBA"
        assert map_status("postponed") == "CANCELLED"
        assert map_status("CONFIRMED") == "CONFIRMED"        # canonical passes through
        with pytest.raises(NormalizationError):
            map_status("vibes")

    def test_multiday_meeting_distinguishes_meeting_dates_from_decision(self):
        ev = normalize_event(event_type="US_FOMC", event_date="2026-12-09", status="tentative",
                             title="FOMC meeting (SEP)", source_id="FED_FOMC",
                             source_url="https://federalreserve.gov/fomccalendars.htm",
                             meeting_start="2026-12-08", meeting_end="2026-12-09",
                             decision_ts=dt.datetime(2026, 12, 9, 14, 0), origin_tz="America/New_York")
        assert ev.meeting_start == "2026-12-08" and ev.meeting_end == "2026-12-09"
        assert ev.decision_ts_utc == "2026-12-09T19:00:00+00:00"
        assert ev.event_ts_utc == ev.decision_ts_utc         # the decision IS the scheduled instant
        assert ev.status == "PROVISIONAL"

    def test_meeting_dates_must_come_together_and_ordered(self):
        with pytest.raises(NormalizationError, match="together"):
            normalize_event(event_type="US_FOMC", event_date="2026-12-09", status="CONFIRMED",
                            title="x", source_id="FED_FOMC", source_url="https://x",
                            meeting_start="2026-12-08")
        with pytest.raises(NormalizationError, match="before"):
            normalize_event(event_type="US_FOMC", event_date="2026-12-09", status="CONFIRMED",
                            title="x", source_id="FED_FOMC", source_url="https://x",
                            meeting_start="2026-12-09", meeting_end="2026-12-08")

    def test_uncited_rows_are_refused(self):
        with pytest.raises(NormalizationError, match="source_url"):
            normalize_event(event_type="IN_CPI", event_date="2026-12-12", status="CONFIRMED",
                            title="x", source_id="MOSPI_ARC", source_url=" ")


# ── dedup cluster keys (scoring doc §5) ───────────────────────────────────────

class TestDedup:
    def test_rule1_same_type_and_date_is_one_cluster(self):
        assert DD.cluster_key("US_CPI", "2026-12-10") == DD.cluster_key("US_CPI", dt.date(2026, 12, 10))

    def test_rule2_related_families_share_a_cluster(self):
        assert DD.same_cluster("UNION_BUDGET", "2027-02-01", "ECONOMIC_SURVEY", "2027-02-01")
        assert DD.same_cluster("US_FOMC_DECISION", "2026-12-09", "US_FOMC_SEP", "2026-12-09")
        assert DD.same_cluster("IN_CPI", "2026-12-12", "IN_IIP", "2026-12-12")
        assert DD.same_cluster("US_GDP", "2026-11-25", "US_PCE", "2026-11-25")
        assert DD.same_cluster("RBI_MPC_DECISION", "2026-12-04", "RBI_MPC_MINUTES", "2026-12-04")
        # same family on different sessions = different clusters
        assert not DD.same_cluster("IN_CPI", "2026-12-12", "IN_IIP", "2026-12-28")

    def test_rule3_earnings_cluster_per_session(self):
        assert DD.same_cluster("NIFTY_EARNINGS_HEAVY", "2027-01-20", "NIFTY_EARNINGS_OTHER", "2027-01-20")
        assert not DD.same_cluster("NIFTY_EARNINGS_HEAVY", "2027-01-20", "NIFTY_EARNINGS_HEAVY", "2027-01-21")

    def test_rule4_distinct_families_same_session_stay_separate(self):
        assert not DD.same_cluster("US_CPI", "2026-12-17", "ECB_GC", "2026-12-17")

    def test_cluster_key_is_stored_on_the_head(self, db):
        head = ST.insert_event(db, _cpi(), entered_by="fetcher:MOSPI_ARC")
        assert head.cluster_key == DD.cluster_key("IN_CPI", "2026-12-12")
        ST.revise_event(db, head.event_uid, {"event_date": "2026-12-14"}, entered_by="fetcher:MOSPI_ARC")
        assert head.cluster_key == DD.cluster_key("IN_CPI", "2026-12-14")


# ── TLS: certificates are always verified (live ingest 2026-11-13 failed
#    CERTIFICATE_VERIFY_FAILED on all 9 feeds: python.org macOS build has no
#    stdlib CA bundle) ─────────────────────────────────────────────────────────

def test_tls_context_verifies_certificates_and_hostnames():
    import ssl
    from backend.eventcal.sources.base import tls_context
    ctx = tls_context()
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True
    assert ctx.cert_store_stats()["x509_ca"] > 50      # a real CA bundle is loaded


def test_every_fetcher_urlopen_passes_the_tls_context():
    import pathlib, re
    src = pathlib.Path(__file__).resolve().parents[1] / "backend/eventcal/sources"
    bare = []
    for f in src.glob("*.py"):
        for line in f.read_text().splitlines():
            if "urllib.request.urlopen(" in line and "context=tls_context()" not in line:
                bare.append(f"{f.name}: {line.strip()}")
    assert bare == []


# ── Operator contact in the User-Agent (BLS access policy) ───────────────────

def test_contact_is_sent_only_to_identified_publishers(monkeypatch):
    from backend.eventcal.sources import base
    from backend.eventcal.sources.bls import BLSScheduleFetcher
    monkeypatch.setenv("IRONDESK_EVENTCAL_CONTACT", "ops@example.org")
    bls = [c for c in vars(__import__("backend.eventcal.sources.bls", fromlist=["x"])).values()
           if isinstance(c, type) and getattr(c, "identified_ua", False)]
    assert bls, "BLS fetcher must declare identified_ua"
    assert "contact: ops@example.org" in base.identified_ua()
    assert BLSScheduleFetcher.__dict__.get("identified_ua", True) is True
    # every non-identified fetcher keeps the generic, contact-free UA
    from backend.eventcal.sources import bea, ecb, boe, boj, mospi, rbi, fomc
    for mod in (bea, ecb, boe, boj, mospi, rbi, fomc):
        for c in vars(mod).values():
            if isinstance(c, type) and issubclass(c, base.BaseFetcher) and c is not base.BaseFetcher:
                if not c.identified_ua:
                    assert c.user_agent(object.__new__(c)) == base.GENERIC_UA


def test_contact_unset_falls_back_to_generic(monkeypatch):
    from backend.eventcal.sources import base
    monkeypatch.delenv("IRONDESK_EVENTCAL_CONTACT", raising=False)
    monkeypatch.setattr(base, "contact_email", lambda: None)
    assert base.identified_ua() == base.GENERIC_UA


def test_no_email_address_is_committed_in_source():
    import pathlib, re
    root = pathlib.Path(__file__).resolve().parents[1] / "backend"
    hits = [f"{f}" for f in root.rglob("*.py")
            if re.search(r"[A-Za-z0-9._%+-]+@(gmail|yahoo|outlook|hotmail)\.com", f.read_text())]
    assert hits == []
