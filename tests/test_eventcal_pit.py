"""
Stage-2 acceptance (e): store.as_of() reproduces the point-in-time view.

PIT query contract (CALENDAR_EVENT_RISK_SPECIFICATION.md §6 / data-quality §2):
for each event_uid the revision with the greatest revision_seq where
recorded_at <= T; uids whose first revision is after T do not exist at T;
backfilled heads additionally require a citable known_at <= T (the known_by()
discipline) — rows failing it are hindsight-only and invisible to backtests.
"""
from __future__ import annotations

import datetime as dt

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.eventcal import models as M
from backend.eventcal import store as ST
from backend.eventcal.normalize import normalize_event

T0 = "2026-11-10T06:00:00+00:00"
T1 = "2026-11-11T06:00:00+00:00"
T2 = "2026-11-12T06:00:00+00:00"


@pytest.fixture()
def db(tmp_path):
    eng = create_engine(f"sqlite:///{tmp_path / 'pit.db'}")
    M.ensure_tables(eng)
    S = sessionmaker(bind=eng)
    with S() as s:
        yield s


def _ev(event_type="US_CPI", date="2026-12-10", status="CONFIRMED", uid=None, **kw):
    return normalize_event(event_type=event_type, event_date=date, status=status,
                           title=f"{event_type} release", source_id="BLS_SCHEDULE",
                           source_url="https://www.bls.gov/schedule/news_release/cpi.htm",
                           uid_hint=uid or f"{event_type}:{date}:1", **kw)


class TestAsOf:
    def test_as_of_reproduces_the_pre_change_view(self, db):
        ST.insert_event(db, _ev(uid="US_CPI:2026-12"), entered_by="fetcher:BLS_SCHEDULE", recorded_at=T0)
        ST.revise_event(db, "US_CPI:2026-12", {"event_date": "2026-12-11"},
                        entered_by="fetcher:BLS_SCHEDULE", recorded_at=T2)
        db.commit()
        before = ST.as_of(db, T1)                            # instant BEFORE the revision
        assert before["US_CPI:2026-12"].event_date == "2026-12-10"
        assert before["US_CPI:2026-12"].status == "CONFIRMED" and before["US_CPI:2026-12"].revision_seq == 1
        after = ST.as_of(db, T2)
        assert after["US_CPI:2026-12"].event_date == "2026-12-11"
        assert after["US_CPI:2026-12"].status == "REVISED" and after["US_CPI:2026-12"].revision_seq == 2

    def test_event_does_not_exist_before_its_first_revision(self, db):
        ST.insert_event(db, _ev(), entered_by="fetcher:BLS_SCHEDULE", recorded_at=T1)
        db.commit()
        assert ST.as_of(db, T0) == {}
        assert "US_CPI:2026-12-10:1" in ST.as_of(db, T2)

    def test_boundary_is_inclusive(self, db):
        ST.insert_event(db, _ev(), entered_by="fetcher:BLS_SCHEDULE", recorded_at=T1)
        db.commit()
        assert "US_CPI:2026-12-10:1" in ST.as_of(db, T1)     # recorded_at <= T

    def test_accepts_datetime_and_string_instants(self, db):
        ST.insert_event(db, _ev(), entered_by="fetcher:BLS_SCHEDULE", recorded_at=T0)
        db.commit()
        aware = dt.datetime(2026, 11, 11, 6, 0, tzinfo=dt.timezone.utc)
        assert ST.as_of(db, aware).keys() == ST.as_of(db, T1).keys()
        # an IST-aware instant converts to UTC before comparing
        ist = dt.datetime(2026, 11, 10, 11, 25, tzinfo=dt.timezone(dt.timedelta(hours=5, minutes=30)))
        assert ST.as_of(db, ist) == {}                       # 05:55 UTC < T0 06:00 UTC

    def test_latest_visible_revision_wins_per_uid(self, db):
        ST.insert_event(db, _ev(status="PROVISIONAL"), entered_by="fetcher:BLS_SCHEDULE", recorded_at=T0)
        ST.revise_event(db, "US_CPI:2026-12-10:1", {"status": "CONFIRMED"},
                        entered_by="fetcher:BLS_SCHEDULE", recorded_at=T1)
        ST.revise_event(db, "US_CPI:2026-12-10:1", {"event_date": "2026-12-11"},
                        entered_by="fetcher:BLS_SCHEDULE", recorded_at=T2)
        db.commit()
        assert ST.as_of(db, T0)["US_CPI:2026-12-10:1"].status == "PROVISIONAL"
        assert ST.as_of(db, T1)["US_CPI:2026-12-10:1"].status == "CONFIRMED"
        assert ST.as_of(db, T2)["US_CPI:2026-12-10:1"].status == "REVISED"


class TestBackfilledVisibility:
    def test_backfilled_requires_known_at_at_or_before_T(self, db):
        # seeded from historical records: recorded_at set to the reconstruction
        # write instant, known_at = the citable doc's publication instant
        ev = _ev(event_type="RBI_MPC", date="2024-06-07", status="CONFIRMED",
                 uid="RBI_MPC:2024-06-07:1", backfilled=True,
                 known_at="2024-04-05T05:00:00+00:00",
                 known_at_basis="RBI FY24-25 MPC schedule press release")
        ST.insert_event(db, ev, entered_by="manual:backfill", recorded_at="2024-04-05T05:00:00+00:00")
        db.commit()
        assert "RBI_MPC:2024-06-07:1" in ST.as_of(db, "2024-05-01T00:00:00+00:00")
        # recorded, but the citable basis did not exist yet ⇒ invisible
        assert ST.as_of(db, "2024-04-04T00:00:00+00:00") == {}

    def test_backfilled_without_known_at_is_hindsight_only(self, db):
        ev = _ev(event_type="RBI_MPC", date="2022-05-04", status="COMPLETED",
                 uid="RBI_MPC:2022-05-04:1", backfilled=True)   # off-cycle action, no PIT basis
        ST.insert_event(db, ev, entered_by="manual:backfill", recorded_at="2022-05-04T05:00:00+00:00")
        db.commit()
        # present in full history ...
        assert len(ST.revisions_of(db, "RBI_MPC:2022-05-04:1")) == 1
        # ... but NEVER visible to as_of (excluded from historical eligibility)
        assert ST.as_of(db, "2026-01-01T00:00:00+00:00") == {}

    def test_non_backfilled_rows_need_only_recorded_at(self, db):
        ev = _ev(uid="US_CPI:2026-12")                        # known_at NULL, live-discovered
        ST.insert_event(db, ev, entered_by="fetcher:BLS_SCHEDULE", recorded_at=T0)
        db.commit()
        assert "US_CPI:2026-12" in ST.as_of(db, T1)           # visible by recorded_at alone

    def test_mixed_view(self, db):
        ST.insert_event(db, _ev(uid="US_CPI:2026-12"), entered_by="fetcher:BLS_SCHEDULE", recorded_at=T0)
        ST.insert_event(db, _ev(event_type="US_NFP", date="2026-12-04", uid="US_NFP:2026-12"),
                        entered_by="fetcher:BLS_SCHEDULE", recorded_at=T2)
        hind = _ev(event_type="RBI_MPC", date="2022-05-04", status="COMPLETED",
                   uid="RBI_MPC:2022-05-04:1", backfilled=True)
        ST.insert_event(db, hind, entered_by="manual:backfill", recorded_at=T0)
        db.commit()
        view = ST.as_of(db, T1)
        assert set(view) == {"US_CPI:2026-12"}                # NFP not yet recorded; hindsight excluded


class TestHeadConsistency:
    def test_head_is_the_projection_of_the_latest_revision(self, db):
        ST.insert_event(db, _ev(status="PROVISIONAL"), entered_by="fetcher:BLS_SCHEDULE", recorded_at=T0)
        ST.revise_event(db, "US_CPI:2026-12-10:1", {"status": "CONFIRMED"},
                        entered_by="fetcher:BLS_SCHEDULE", recorded_at=T1)
        db.commit()
        head = ST.get_head(db, "US_CPI:2026-12-10:1")
        last = ST.revisions_of(db, "US_CPI:2026-12-10:1")[-1]
        for f in ("event_type", "event_date", "event_ts_utc", "origin_tz", "meeting_start",
                  "meeting_end", "decision_ts_utc", "status", "title", "source_id",
                  "source_url", "source_doc_sha256", "known_at", "known_at_basis"):
            assert getattr(head, f) == getattr(last, f), f
        assert head.revision_seq == last.revision_seq == 2
        assert head.first_discovered == T0                   # never moves after discovery
