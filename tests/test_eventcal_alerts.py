"""
tests/test_eventcal_alerts.py — Part 12 ALERTS (backend/eventcal/alerts.py).

Pins, all offline on temp DBs (no network, never the app DB):
  * the store is append-only: BEFORE UPDATE / DELETE triggers abort every
    change except the one-time acknowledged_at stamp (a re-stamp, or a stamp
    that also touches another column, aborts too); the state memory and the
    admin audit tables are fully append-only; an existing DB gets the
    triggers back from ensure_eventcal_triggers;
  * dedup: one row per underlying fact — a re-run (any trigger, later the
    same day, several jobs on one wake) inserts ZERO rows and writes no state;
  * every alert kind with its own fixture: high-impact approaching (per
    profile window, CRITICAL on the decision session), date revised,
    cancelled, time changed, risk cluster, Surprise Vulnerability crossing
    (against the last KNOWN band), Tail Risk high (wired to the registry: a
    REJECTED model never fires, a CALIBRATED fixture row does), Calendar
    Confidence below 70, open paper position approaching an event, gate-13
    ALLOW -> BLOCK flip for a future session, new high-impact announcement;
    history recorded before the first run is never alerted;
  * config: [eventcal.alerts] defaults when the section is absent, min_level
    validation, min_level filtering of the list and the badge count;
  * operation: a failing check never stops the others, run_alerts never
    raises, a disabled generator writes nothing, every eventcal job runs the
    generator once (the startup catch-up once in total), the paper decision
    runs it after a decision but not after a skip;
  * routes: list / count / acknowledge, 404, 422, and the local-only refusal.
"""
from __future__ import annotations

import datetime as dt
import json
import logging

import pytest
import pytz
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session, sessionmaker

import backend.forecast.registry as FR
import backend.rules.models  # noqa: F401  (shadow_* tables on the metadata)
from backend.db.models import Base, ChainSnapshot
from backend.db.session import get_db
from backend.eventcal import alerts as AL
from backend.eventcal import jobs, store
from backend.eventcal.models import (EventcalAdminAuditV2, EventcalAlertStateV2, EventcalAlertV2,
                                     EventFetchLogV2, EventSourceV2, ensure_eventcal_triggers)
from backend.eventcal.normalize import normalize_event
from backend.rules import events as EV
from backend.settings import EventcalAlertsSettings, EventcalSettings, Settings

IST = pytz.timezone("Asia/Kolkata")
UTC = dt.timezone.utc
D = dt.date

REQUIRED = ("RBI_MPC", "IN_CPI", "UNION_BUDGET", "US_FOMC", "US_CPI", "US_NFP", "IN_ELECTION_RESULT")
PUB = dt.datetime(2026, 8, 1, 6, 0, tzinfo=UTC)
CFG = EventcalAlertsSettings()


def ist(y, mo, d, h=10, mi=0):
    return IST.localize(dt.datetime(y, mo, d, h, mi)).astimezone(UTC)


NOW = ist(2026, 12, 8)                                     # Tue; decision session 2026-12-08 (15:00 not passed)


def _docs(skip=()):
    return [EV.ScheduleDoc(f"DOC_{t}", t, f"https://example.org/{t}", PUB, "test schedule",
                           D(2026, 9, 1), D(2026, 12, 31), f"{t} test schedule")
            for t in REQUIRED if t not in skip]


def _v1(t, day, ts=None, title=None):
    return EV.Event(t, day, ts, PUB, f"DOC_{t}", f"https://example.org/{t}/{day}", title or f"{t} {day}")


ANCHOR = _v1("US_CPI", D(2026, 9, 11), dt.datetime(2026, 9, 11, 12, 30, tzinfo=UTC), "CPI anchor row")
FOMC = _v1("US_FOMC", D(2026, 12, 9), dt.datetime(2026, 12, 9, 19, 0, tzinfo=UTC), "FOMC statement")   # -> 12-10
CPI = _v1("US_CPI", D(2026, 12, 10), dt.datetime(2026, 12, 10, 13, 30, tzinfo=UTC), "US CPI Nov")      # -> 12-11


@pytest.fixture()
def make_db(tmp_path):
    made = []

    def _make(*, skip_docs=(), v1_events=()):
        p = tmp_path / f"al{len(made)}.db"
        eng = create_engine(f"sqlite:///{p}", connect_args={"check_same_thread": False})
        Base.metadata.create_all(eng)
        ensure_eventcal_triggers(eng)
        with eng.begin() as c:                                   # the gate's session list starts here
            c.execute(text("INSERT INTO fo_bhavcopy_row (trade_date, symbol, instrument, expiry, strike, opt_type, "
                           "traded, source_format, source_file, ingested_at) VALUES ('2026-09-01', 'NIFTY', "
                           "'OPTIDX', '2026-09-01', 0.0, 'CE', 0, 'udiff', 't', 'x')"))
        s = Session(bind=eng)
        EV.seed_tables(s, _docs(skip_docs), [ANCHOR, *v1_events])
        s.add(EventSourceV2(source_id="FED_FOMC", name="Fed", tier=1, country="US", url="https://fed",
                            feed_type="html", access_policy="ok", refresh_cadence="weekly"))
        s.add(EventFetchLogV2(source_id="FED_FOMC", fetched_at="2026-12-07T06:00:00+00:00", url="https://fed",
                              http_status=200, outcome="unchanged", events_seen=0, events_new=0, events_revised=0))
        for e in ("2026-12-08", "2026-12-15", "2026-12-22"):
            s.add(ChainSnapshot(ts_utc="2026-12-07T09:54:49Z" + e, ts_ist="2026-12-07T15:24:49+05:30",
                                symbol="NIFTY", expiry=e, spot=26000.0, status="ok"))
        s.commit()
        made.append((eng, s))
        return s

    yield _make
    for eng, s in made:
        s.close()
        eng.dispose()


def sv_band(band, score=None):
    """A Surprise Vulnerability stub returning `band` (None = UNKNOWN)."""
    def fn(db, d):
        if band is None:
            return {"score": None, "band": None, "state": "UNKNOWN", "components": [], "reasons": ["stub"]}
        return {"score": score if score is not None else {"LOW": 10.0, "MODERATE": 30.0, "ELEVATED": 50.0,
                                                          "HIGH": 70.0, "EXTREME": 90.0}[band],
                "band": band, "state": "OK", "components": [], "reasons": ["stub"]}
    return fn


def gen(s, now=NOW, *, sv=None, readings=None, positions=(), cfg=CFG, trigger="test"):
    out = AL.generate(s, now=now, trigger=trigger, settings=cfg, sv_fn=sv or sv_band("LOW"),
                      readings_fn=readings or (lambda db: {}), positions=list(positions))
    s.commit()
    return out


def rows(s, kind=None):
    q = select(EventcalAlertV2).order_by(EventcalAlertV2.id)
    if kind:
        q = q.where(EventcalAlertV2.kind == kind)
    return list(s.execute(q).scalars())


def keys(s, kind=None):
    return [r.dedup_key for r in rows(s, kind)]


def _v2(s, t, day, ts_utc, *, recorded, status="CONFIRMED", uid=None, source="BLS_SCHEDULE",
        url="https://www.bls.gov/schedule/news_release/cpi.htm"):
    store.insert_event(s, normalize_event(event_type=t, event_date=day, status=status, title=f"{t} {day}",
                                          source_id=source, source_url=url, origin_tz="UTC",
                                          uid_hint=uid or f"{t}:{day}", event_ts=ts_utc),
                       entered_by=f"fetcher:{source}", recorded_at=recorded)
    s.commit()
    return uid or f"{t}:{day}"


POSITION = {"id": 7, "rule_id": "IRON_CONDOR_V1", "version": 4, "mode": "paper", "expiry": "2026-12-15",
            "entry_ts_ist": "2026-12-01T15:00:00+05:30", "lots": 1, "symbol": "NIFTY"}


# ── the store: append-only except the acknowledgement stamp ───────────────────

class TestAppendOnlyStore:

    def _one(self, make_db):
        s = make_db(v1_events=[FOMC])
        gen(s)
        a = rows(s)[0]
        return s, a

    def test_update_of_any_other_column_aborts(self, make_db):
        s, a = self._one(make_db)
        for col, val in (("title", "x"), ("level", "INFO"), ("payload", "{}"), ("dedup_key", "k"),
                         ("first_seen", "2020-01-01T00:00:00+00:00"), ("kind", "RISK_CLUSTER")):
            with pytest.raises(Exception, match="append-only"):
                s.execute(text(f"UPDATE eventcal_alert_v2 SET {col} = :v WHERE id = :i"), {"v": val, "i": a.id})
            s.rollback()

    def test_delete_aborts(self, make_db):
        s, a = self._one(make_db)
        with pytest.raises(Exception, match="append-only"):
            s.execute(text("DELETE FROM eventcal_alert_v2 WHERE id = :i"), {"i": a.id})
        s.rollback()
        assert len(rows(s)) >= 1

    def test_acknowledge_is_the_one_permitted_stamp(self, make_db):
        s, a = self._one(make_db)
        before = {c: getattr(a, c) for c in ("dedup_key", "kind", "level", "first_seen", "title", "message",
                                             "payload", "event_uid", "run_trigger")}
        out = AL.acknowledge(s, a.id, now=ist(2026, 12, 8, 11))
        s.commit()
        assert out["acknowledged"] is True and out["already_acknowledged"] is False
        assert out["acknowledged_at"] == "2026-12-08T05:30:00+00:00"
        s.expire_all()
        a2 = s.get(EventcalAlertV2, a.id)
        assert {c: getattr(a2, c) for c in before} == before          # nothing else moved
        # idempotent: a second acknowledge keeps the FIRST stamp
        again = AL.acknowledge(s, a.id, now=ist(2026, 12, 9, 11))
        s.commit()
        assert again["already_acknowledged"] is True and again["acknowledged_at"] == "2026-12-08T05:30:00+00:00"

    def test_restamp_or_stamp_plus_other_column_aborts(self, make_db):
        s, a = self._one(make_db)
        with pytest.raises(Exception, match="append-only"):          # stamp + another column
            s.execute(text("UPDATE eventcal_alert_v2 SET acknowledged_at = 'x', title = 'y' WHERE id = :i"),
                      {"i": a.id})
        s.rollback()
        AL.acknowledge(s, a.id, now=NOW)
        s.commit()
        with pytest.raises(Exception, match="append-only"):          # re-stamp
            s.execute(text("UPDATE eventcal_alert_v2 SET acknowledged_at = 'later' WHERE id = :i"), {"i": a.id})
        s.rollback()
        with pytest.raises(Exception, match="append-only"):          # un-acknowledge
            s.execute(text("UPDATE eventcal_alert_v2 SET acknowledged_at = NULL WHERE id = :i"), {"i": a.id})
        s.rollback()

    def test_acknowledge_unknown_id(self, make_db):
        s = make_db()
        with pytest.raises(AL.AlertNotFound):
            AL.acknowledge(s, 999)

    def test_state_and_audit_tables_are_fully_append_only(self, make_db):
        s, _ = self._one(make_db)
        s.add(EventcalAdminAuditV2(recorded_at="2026-12-08T00:00:00+00:00", action="source_verify", target="X",
                                   entered_by="manual:t", previous_value=None, new_value="{}", reason="r"))
        s.commit()
        for tbl in ("eventcal_alert_state_v2", "eventcal_admin_audit_v2"):
            with pytest.raises(Exception, match="append-only"):
                s.execute(text(f"UPDATE {tbl} SET recorded_at = 'x'"))
            s.rollback()
            with pytest.raises(Exception, match="append-only"):
                s.execute(text(f"DELETE FROM {tbl}"))
            s.rollback()

    def test_dedup_key_is_unique_at_the_db_level(self, make_db):
        s, a = self._one(make_db)
        with pytest.raises(Exception, match="UNIQUE"):
            s.execute(text("INSERT INTO eventcal_alert_v2 (dedup_key, kind, level, first_seen, title, message, "
                           "payload, run_trigger) VALUES (:k, 'RISK_CLUSTER', 'WARN', 'x', 't', 'm', '{}', 't')"),
                      {"k": a.dedup_key})
        s.rollback()

    def test_level_check_constraint(self, make_db):
        s = make_db()
        with pytest.raises(Exception, match="CHECK|ck_eal2_level"):
            s.execute(text("INSERT INTO eventcal_alert_v2 (dedup_key, kind, level, first_seen, title, message, "
                           "payload, run_trigger) VALUES ('k', 'RISK_CLUSTER', 'LOUD', 'x', 't', 'm', '{}', 't')"))
        s.rollback()

    def test_existing_db_gets_the_triggers_back(self, make_db):
        s = make_db()
        eng = s.get_bind()
        with eng.begin() as c:
            for t in ("trg_eal2_ack_only", "trg_eal2_no_delete", "trg_eas2_no_update", "trg_eaa2_no_delete"):
                c.execute(text(f"DROP TRIGGER {t}"))
        ensure_eventcal_triggers(eng)
        ensure_eventcal_triggers(eng)                             # idempotent
        names = {r[0] for r in eng.connect().execute(text("SELECT name FROM sqlite_master WHERE type='trigger'"))}
        assert {"trg_eal2_ack_only", "trg_eal2_no_delete", "trg_eas2_no_update", "trg_eas2_no_delete",
                "trg_eaa2_no_update", "trg_eaa2_no_delete"} <= names

    def test_triggers_skip_a_db_without_the_part12_tables(self, tmp_path):
        from backend.eventcal.models import EventRevisionV2, EventFetchLogV2 as FL
        eng = create_engine(f"sqlite:///{tmp_path / 'iso.db'}")
        for t in (EventRevisionV2.__table__, FL.__table__):
            t.create(eng)
        from backend.eventcal.models import EventConflictV2, EventcalJobRunV2
        EventConflictV2.__table__.create(eng)
        EventcalJobRunV2.__table__.create(eng)
        ensure_eventcal_triggers(eng)                             # no alert tables: left alone, no error
        eng.dispose()


# ── dedup ─────────────────────────────────────────────────────────────────────

class TestDedup:

    def test_rerun_inserts_zero_rows_and_writes_no_state(self, make_db):
        s = make_db(v1_events=[FOMC, CPI])
        first = gen(s, positions=[POSITION])
        assert first["new"] >= 5 and first["errors"] == []
        n_alerts = len(rows(s))
        n_states = s.execute(text("SELECT COUNT(*) FROM eventcal_alert_state_v2")).scalar()
        for trig, t in (("cron", NOW), ("startup", NOW + dt.timedelta(minutes=5)),
                        ("v1paper_eval:cron", NOW + dt.timedelta(hours=2))):
            again = gen(s, t, positions=[POSITION], trigger=trig)
            assert again["new"] == 0 and again["state_changes"] == 0, again["new_alerts"]
        assert len(rows(s)) == n_alerts
        assert s.execute(text("SELECT COUNT(*) FROM eventcal_alert_state_v2")).scalar() == n_states

    def test_duplicate_candidates_in_one_run_are_one_row(self, make_db):
        s = make_db()
        c = AL.Candidate("dup|1", AL.K_CLUSTER, "WARN", "t", "m", {"links": []})
        new = AL._insert(s, [c, c, AL.Candidate("dup|1", AL.K_CLUSTER, "CRITICAL", "t2", "m2")], now=NOW,
                         trigger="t")
        s.commit()
        assert len(new) == 1 and keys(s) == ["dup|1"]
        assert AL._insert(s, [c], now=NOW, trigger="t") == []

    def test_bad_candidate_is_refused(self, make_db):
        s = make_db()
        with pytest.raises(ValueError):
            AL._insert(s, [AL.Candidate("x", "NOT_A_KIND", "WARN", "t", "m")], now=NOW, trigger="t")


# ── each alert kind ───────────────────────────────────────────────────────────

class TestApproaching:

    def test_per_profile_window(self, make_db):
        s = make_db(v1_events=[FOMC])                            # impact 2026-12-10 = offset 2 from 12-08
        gen(s)
        got = {r.dedup_key: r for r in rows(s, AL.K_APPROACH)}
        assert set(got) == {"approach|BALANCED_P1|US_FOMC:2026-12-09:2026-12-10",
                            "approach|STRICT_P1|US_FOMC:2026-12-09:2026-12-10"}   # RELAXED (1 session): not inside
        r = got["approach|BALANCED_P1|US_FOMC:2026-12-09:2026-12-10"]
        p = json.loads(r.payload)
        assert r.level == "WARN" and p["offset"] == 2 and p["window_sessions"] == 2
        assert p["decision_session"] == "2026-12-08"
        assert p["links"] == [{"label": p["links"][0]["label"], "url": "https://example.org/US_FOMC/2026-12-09"}]
        assert "15:00 IST" in r.message

    def test_the_next_day_brings_relaxed_in_but_never_repeats(self, make_db):
        s = make_db(v1_events=[FOMC])
        gen(s)
        out = gen(s, ist(2026, 12, 9))                           # decision 12-09: offset 1
        assert [a["dedup_key"] for a in out["new_alerts"] if a["kind"] == AL.K_APPROACH] == \
            ["approach|RELAXED_P1|US_FOMC:2026-12-09:2026-12-10"]

    def test_decision_session_itself_is_critical(self, make_db):
        rbi = _v1("RBI_MPC", D(2026, 12, 9), dt.datetime(2026, 12, 9, 4, 30, tzinfo=UTC), "RBI MPC")   # 10:00 IST
        s = make_db(v1_events=[rbi])
        gen(s, ist(2026, 12, 9, 9))
        lv = {r.dedup_key.split("|")[1]: r.level for r in rows(s, AL.K_APPROACH)}
        assert lv == {"RELAXED_P1": "CRITICAL", "BALANCED_P1": "CRITICAL", "STRICT_P1": "CRITICAL"}

    def test_an_event_already_released_is_not_approaching(self, make_db):
        rbi = _v1("RBI_MPC", D(2026, 12, 9), dt.datetime(2026, 12, 9, 4, 30, tzinfo=UTC), "RBI MPC")
        s = make_db(v1_events=[rbi])
        gen(s, ist(2026, 12, 9, 11))                             # 10:00 IST release is past
        assert rows(s, AL.K_APPROACH) == []


class TestCluster:

    def test_two_high_impact_clusters_within_three_sessions(self, make_db):
        s = make_db(v1_events=[FOMC, CPI])                       # impact 12-10 and 12-11
        gen(s)
        (r,) = rows(s, AL.K_CLUSTER)
        p = json.loads(r.payload)
        assert len(p["cluster_keys"]) == 2 and p["window_sessions"] == 3
        assert {e["event_type"] for e in p["events"]} == {"US_FOMC", "US_CPI"}
        assert {ln["url"] for ln in p["links"]} == {"https://example.org/US_FOMC/2026-12-09",
                                                    "https://example.org/US_CPI/2026-12-10"}

    def test_one_event_or_events_too_far_apart_is_no_cluster(self, make_db):
        s = make_db(v1_events=[FOMC])
        gen(s)
        assert rows(s, AL.K_CLUSTER) == []
        far = _v1("US_CPI", D(2026, 12, 18), dt.datetime(2026, 12, 18, 13, 30, tzinfo=UTC))           # -> 12-21
        s2 = make_db(v1_events=[FOMC, far])
        gen(s2)
        assert rows(s2, AL.K_CLUSTER) == []

    def test_cluster_settings_are_read(self, make_db):
        s = make_db(v1_events=[FOMC, CPI])
        gen(s, cfg=EventcalAlertsSettings(cluster_min=3))
        assert rows(s, AL.K_CLUSTER) == []


class TestSurpriseVulnerability:

    def test_crossings_against_the_last_known_band(self, make_db):
        s = make_db()
        seq = [("LOW", 0), ("HIGH", 1), ("HIGH", 0), (None, 0), ("HIGH", 0),     # UNKNOWN blip: no re-alert
               ("EXTREME", 1), ("HIGH", 0), ("LOW", 0), ("ELEVATED", 0), ("HIGH", 1)]
        t = NOW
        levels = []
        for band, expect in seq:
            t += dt.timedelta(minutes=10)
            out = gen(s, t, sv=sv_band(band))
            got = [a for a in out["new_alerts"] if a["kind"] == AL.K_SV]
            assert len(got) == expect, (band, got)
            levels += [a["level"] for a in got]
        assert levels == ["WARN", "CRITICAL", "WARN"]
        r = rows(s, AL.K_SV)[1]
        p = json.loads(r.payload)
        assert p["band"] == "EXTREME" and p["previous"] == "HIGH"
        assert "not the probability of an unforeseen event" in r.message

    def test_first_observation_already_high_alerts_once(self, make_db):
        s = make_db()
        gen(s, sv=sv_band("HIGH"))
        gen(s, NOW + dt.timedelta(hours=1), sv=sv_band("HIGH"))
        assert len(rows(s, AL.K_SV)) == 1


STRESS_ID, TOUCH_ID = "STRESS_TRANSITION_3S_V1", "SHORT_STRIKE_TOUCH_V1"


def _register(s, model_id, status, cfg="cfg-a"):
    FR.register_model(s, model_id=model_id, version=1, config_hash=cfg * 8, kind="probability", target="t",
                      config={}, status=status, metrics={})
    s.commit()


def readings(stress=None, touch=None, ts="2026-12-08T09:30:00+05:30"):
    out = {}
    if stress is not None:
        out["stress_prob"] = {"value": stress, "ts": ts, "position_id": 1}
    if touch is not None:
        out["touch_prob"] = {"value": touch, "ts": ts, "position_id": 1}
    return lambda db: out


class TestTailRisk:

    def test_no_registry_row_or_rejected_never_fires(self, make_db):
        s = make_db()
        gen(s, readings=readings(stress=0.9, touch=0.9))
        assert rows(s, AL.K_TAIL) == []
        _register(s, STRESS_ID, "REJECTED")
        _register(s, TOUCH_ID, "REJECTED")
        st = AL.tail_state(s, D(2026, 12, 8), readings_fn=readings(stress=0.9, touch=0.9), now=NOW)
        assert st["state"] != "HIGH_RISK" and st["high_models"] == []
        assert all(m["calibrated"] is False for m in st["models"])
        gen(s, NOW + dt.timedelta(minutes=5), readings=readings(stress=0.9, touch=0.9))
        assert rows(s, AL.K_TAIL) == []

    def test_calibrated_fixture_fires_once(self, make_db):
        s = make_db()
        _register(s, STRESS_ID, "REJECTED")
        gen(s, readings=readings(stress=0.5))                   # baseline: not calibrated
        _register(s, STRESS_ID, "CALIBRATED", cfg="cfg-b")       # the model passes calibration
        out = gen(s, NOW + dt.timedelta(minutes=5), readings=readings(stress=0.5))
        (a,) = [x for x in out["new_alerts"] if x["kind"] == AL.K_TAIL]
        assert a["level"] == "CRITICAL"
        p = json.loads(rows(s, AL.K_TAIL)[0].payload)
        hi = [m for m in p["models"] if m["high"]]
        assert [m["model_id"] for m in hi] == [STRESS_ID] and hi[0]["threshold"] == 0.35
        assert gen(s, NOW + dt.timedelta(minutes=10), readings=readings(stress=0.6))["new"] == 0

    def test_below_threshold_or_stale_reading_is_not_high(self, make_db):
        s = make_db()
        _register(s, STRESS_ID, "CALIBRATED")
        assert AL.tail_state(s, D(2026, 12, 8), readings_fn=readings(stress=0.2), now=NOW)["state"] == "NORMAL"
        old = readings(stress=0.9, ts="2026-12-01T09:30:00+05:30")
        assert AL.tail_state(s, D(2026, 12, 8), readings_fn=old, now=NOW)["state"] == "NORMAL"
        gen(s, readings=old)
        assert rows(s, AL.K_TAIL) == []

    def test_readings_come_from_the_paper_marks(self, make_db):
        s = make_db()
        assert AL.tail_readings(s) == {}
        _position(s, 1, "open")
        s.execute(text("INSERT INTO shadow_mark (position_id, ts_ist, stress_prob, touch_prob) VALUES "
                       "(1, '2026-12-07T15:00:00+05:30', 0.1, NULL), (1, '2026-12-08T09:30:00+05:30', 0.4, 0.2)"))
        s.commit()
        r = AL.tail_readings(s)
        assert r["stress_prob"]["value"] == 0.4 and r["touch_prob"]["value"] == 0.2
        assert r["stress_prob"]["ts"] == "2026-12-08T09:30:00+05:30"


class TestCalendarConfidence:

    def test_drop_below_70_alerts_once_per_profile(self, make_db):
        s = make_db(skip_docs=("US_NFP",))                       # coverage hole -> C_cov 0 -> CC < 70
        gen(s)
        got = rows(s, AL.K_CC)
        assert sorted(r.dedup_key.split("|")[1] for r in got) == ["BALANCED_P1", "RELAXED_P1", "STRICT_P1"]
        p = json.loads(got[0].payload)
        assert p["threshold"] == 70 and (p["score"] is None or p["score"] < 70)
        assert gen(s, NOW + dt.timedelta(hours=1))["new"] == 0

    def test_healthy_calendar_raises_nothing(self, make_db):
        s = make_db()
        gen(s)
        assert rows(s, AL.K_CC) == []


def _position(s, pid, status, expiry="2026-12-15", mode="paper", experiment_id=None):
    s.execute(text(
        "INSERT INTO shadow_position (id, rule_id, version, content_hash, mode, experiment_id, entry_evaluation_id, "
        "symbol, expiry, legs_json, lots, lot_size, entry_ts_ist, entry_credit_gross_pts, entry_credit_net_inr, "
        "entry_costs_inr, max_contractual_loss_inr, status, created_at) VALUES (:id, 'IRON_CONDOR_V1', 4, 'h', :mode, "
        ":eid, 1, 'NIFTY', :exp, '[]', 1, 65, '2026-12-01T15:00:00+05:30', 50, 3000, 100, 20000, :st, 'x')"),
        {"id": pid, "exp": expiry, "st": status, "mode": mode, "eid": experiment_id})
    s.commit()


class TestOpenPositions:

    def test_open_position_holding_through_a_high_impact_event(self, make_db):
        s = make_db(v1_events=[FOMC])
        _position(s, 1, "open")                                  # time exit 2026-12-14 >= impact 12-10
        _position(s, 2, "closed")
        assert [p["id"] for p in AL.open_positions(s)] == [1]
        AL.generate(s, now=NOW, settings=CFG, sv_fn=sv_band("LOW"), readings_fn=lambda db: {})   # reads the ledger
        s.commit()
        (r,) = rows(s, AL.K_POSITION)
        p = json.loads(r.payload)
        assert r.dedup_key == "position|1|US_FOMC:2026-12-09:2026-12-10"
        assert p["exit_session"] == "2026-12-14" and p["position"]["mode"] == "paper"
        assert r.level == "WARN"                                 # offset 2
        out = gen(s, ist(2026, 12, 9), positions=AL.open_positions(s))
        assert [a for a in out["new_alerts"] if a["kind"] == AL.K_POSITION] == []   # same fact, no repeat

    def test_only_paper_mode_positions_are_read(self, make_db):
        """shadow_position also holds backtest and live_shadow rows: an OPEN
        backtest / live_shadow position (same rule, same window) never raises
        the paper-position alert; only mode = 'paper' does."""
        from backend.rules.status import MODES
        assert AL.PAPER_MODE in MODES and {"backtest", "live_shadow"} <= set(MODES)
        s = make_db(v1_events=[FOMC])
        _position(s, 1, "open", mode="backtest", experiment_id="EXP-1")
        _position(s, 2, "open", mode="live_shadow")
        assert AL.open_positions(s) == []
        AL.generate(s, now=NOW, settings=CFG, sv_fn=sv_band("LOW"), readings_fn=lambda db: {})
        s.commit()
        assert rows(s, AL.K_POSITION) == []
        _position(s, 3, "open", mode="paper")
        assert [(p["id"], p["mode"]) for p in AL.open_positions(s)] == [(3, "paper")]
        AL.generate(s, now=NOW + dt.timedelta(minutes=5), settings=CFG, sv_fn=sv_band("LOW"),
                    readings_fn=lambda db: {})
        s.commit()
        assert [r.dedup_key.split("|")[1] for r in rows(s, AL.K_POSITION)] == ["3"]

    def test_position_exiting_before_the_event_is_quiet(self, make_db):
        s = make_db(v1_events=[FOMC])
        gen(s, positions=[{**POSITION, "expiry": "2026-12-09"}])  # exit 12-08 < impact 12-10
        assert rows(s, AL.K_POSITION) == []

    def test_next_session_event_is_critical(self, make_db):
        s = make_db(v1_events=[FOMC])
        gen(s, ist(2026, 12, 9), positions=[POSITION])           # offset 1
        assert [r.level for r in rows(s, AL.K_POSITION)] == ["CRITICAL"]

    def test_no_paper_tables_is_no_positions(self, tmp_path):
        eng = create_engine(f"sqlite:///{tmp_path / 'np.db'}")
        with Session(bind=eng) as s:
            assert AL.open_positions(s) == [] and AL.tail_readings(s) == {}
        eng.dispose()


class TestGateFlip:

    def _add_v1(self, s, ev):
        s.execute(text("INSERT INTO event_calendar_v1 (event_type, event_date, event_ts, known_at, doc_id, "
                       "source_url, title) VALUES (:t, :d, :ts, :k, :doc, :u, :title)"),
                  {"t": ev.event_type, "d": ev.event_date.isoformat(), "ts": ev.event_ts.isoformat(),
                   "k": PUB.isoformat(), "doc": ev.doc_id, "u": ev.source_url, "title": ev.title})
        s.commit()

    def test_allow_to_block_between_two_evaluations(self, make_db):
        s = make_db()
        first = gen(s)
        # all ALLOW: baseline states only (the fixture's genuine horizon warnings alert on their own kind)
        assert [a for a in first["new_alerts"] if a["kind"] != AL.K_HORIZON] == []
        self._add_v1(s, FOMC)                                    # the gate's v1 table learns of the FOMC
        out = gen(s, NOW + dt.timedelta(minutes=30))
        flips = {r.dedup_key.split("|after:")[0]: r for r in rows(s, AL.K_GATE)}
        assert "gate_flip|BALANCED_P1|2026-12-08" in flips and "gate_flip|STRICT_P1|2026-12-08" in flips
        assert "gate_flip|RELAXED_P1|2026-12-09" in flips and "gate_flip|RELAXED_P1|2026-12-08" not in flips
        assert flips["gate_flip|BALANCED_P1|2026-12-08"].level == "CRITICAL"       # the decision session itself
        assert flips["gate_flip|RELAXED_P1|2026-12-09"].level == "WARN"
        p = json.loads(flips["gate_flip|BALANCED_P1|2026-12-08"].payload)
        assert p["previous"] == "ALLOW" and p["now"] == "BLOCK"
        assert p["verdict"].startswith("REJECTED_EVENT_RISK")
        assert p["endpoint"] == "/api/calendar/risk?date=2026-12-08"
        assert out["new"] >= 3
        assert gen(s, NOW + dt.timedelta(minutes=45))["new"] == 0

    def test_block_to_allow_is_not_an_alert(self, make_db):
        s = make_db(v1_events=[FOMC])
        gen(s)
        # the FOMC moves away (a later v1 row is not how the gate learns, so use the state book directly)
        sb = AL.StateBook(s)
        prev, _, changed = sb.observe("gate13|BALANCED_P1|2026-12-08", "ALLOW")
        assert prev == "BLOCK" and changed
        sb.flush(NOW)
        s.commit()
        assert rows(s, AL.K_GATE) == []


class TestRevisionsAndDiscoveries:

    def test_history_before_the_first_run_is_not_news(self, make_db):
        s = make_db()
        uid = _v2(s, "US_CPI", "2026-12-10", "2026-12-10T13:30:00+00:00", recorded="2026-12-07T06:00:00+00:00")
        store.revise_event(s, uid, {"event_date": "2026-12-11"}, entered_by="fetcher:BLS_SCHEDULE",
                           recorded_at="2026-12-07T07:00:00+00:00")
        s.commit()
        gen(s)
        assert rows(s, AL.K_DATE) == [] and rows(s, AL.K_DISCOVERED) == []
        assert AL.baseline_of(s) == "2026-12-08T04:30:00+00:00"

    def test_discovery_date_time_and_cancel(self, make_db):
        s = make_db()
        gen(s)                                                   # baseline
        t = NOW + dt.timedelta(minutes=1)
        uid = _v2(s, "US_CPI", "2026-12-10", "2026-12-10T13:30:00+00:00", recorded=t.isoformat())
        out = gen(s, t + dt.timedelta(minutes=1))
        (d,) = [a for a in out["new_alerts"] if a["kind"] == AL.K_DISCOVERED]
        assert d["level"] == "WARN" and d["dedup_key"] == f"discovered|{uid}"
        dp = json.loads(rows(s, AL.K_DISCOVERED)[0].payload)
        assert dp["links"] == [{"label": "BLS_SCHEDULE", "url": "https://www.bls.gov/schedule/news_release/cpi.htm"}]
        assert dp["revisions_endpoint"] == f"/api/calendar/events/{uid}/revisions"

        t2 = t + dt.timedelta(minutes=5)
        store.revise_event(s, uid, {"event_ts_utc": "2026-12-10T15:30:00+00:00"}, entered_by="fetcher:BLS_SCHEDULE",
                           recorded_at=t2.isoformat())
        t3 = t2 + dt.timedelta(minutes=1)
        store.revise_event(s, uid, {"event_date": "2026-12-11", "event_ts_utc": "2026-12-11T13:30:00+00:00"},
                           entered_by="fetcher:BLS_SCHEDULE", recorded_at=t3.isoformat())
        t4 = t3 + dt.timedelta(minutes=1)
        store.revise_event(s, uid, {"status": "CANCELLED"}, entered_by="fetcher:BLS_SCHEDULE",
                           recorded_at=t4.isoformat())
        s.commit()
        out = gen(s, t4 + dt.timedelta(minutes=1))
        kinds = sorted(a["kind"] for a in out["new_alerts"] if a["kind"] in (AL.K_TIME, AL.K_DATE, AL.K_CANCEL))
        assert kinds == sorted([AL.K_TIME, AL.K_DATE, AL.K_CANCEL])
        tp = json.loads(rows(s, AL.K_TIME)[0].payload)
        assert tp["previous"]["event_ts_utc"] == "2026-12-10T13:30:00+00:00"
        assert tp["new"]["event_ts_utc"] == "2026-12-10T15:30:00+00:00"
        dp = json.loads(rows(s, AL.K_DATE)[0].payload)
        assert (dp["previous"]["event_date"], dp["new"]["event_date"]) == ("2026-12-10", "2026-12-11")
        assert rows(s, AL.K_CANCEL)[0].dedup_key == f"event_cancelled|{uid}|4"
        assert all(r.level == "WARN" for r in rows(s, AL.K_DATE) + rows(s, AL.K_CANCEL) + rows(s, AL.K_TIME))
        assert gen(s, t4 + dt.timedelta(hours=1))["new"] == 0

    def test_low_impact_revisions_are_info_and_not_announcements(self, make_db):
        s = make_db()
        gen(s)
        t = NOW + dt.timedelta(minutes=1)
        uid = _v2(s, "ECB_GC", "2026-12-17", "2026-12-17T13:15:00+00:00", recorded=t.isoformat(),
                  source="ECB_GC_CALENDAR", url="https://www.ecb.europa.eu/")
        store.revise_event(s, uid, {"event_date": "2026-12-18"}, entered_by="fetcher:ECB_GC_CALENDAR",
                           recorded_at=(t + dt.timedelta(minutes=1)).isoformat())
        s.commit()
        gen(s, t + dt.timedelta(minutes=2))
        assert rows(s, AL.K_DISCOVERED) == []
        assert [r.level for r in rows(s, AL.K_DATE)] == ["INFO"]

    def test_manual_override_of_official_is_flagged(self, make_db):
        from backend.eventcal.sources import manual as M
        s = make_db()
        gen(s)
        t = NOW + dt.timedelta(minutes=1)
        uid = _v2(s, "US_CPI", "2026-12-10", "2026-12-10T13:30:00+00:00", recorded=t.isoformat())
        M.ensure_manual_source(s, category="USDATA", name="manual", basis_tier=1, country="US",
                               url="https://www.bls.gov/")
        M.manual_entry(s, category="USDATA", entered_by="op", basis_url="https://www.bls.gov/x",
                       reason="BLS notice", event_type="US_CPI", event_date="2026-12-11", status="CONFIRMED",
                       title="US CPI", event_ts="2026-12-11T13:30:00+00:00", origin_tz="UTC", uid_hint=uid,
                       action="correct", recorded_at=(t + dt.timedelta(minutes=1)).isoformat())
        s.commit()
        gen(s, t + dt.timedelta(minutes=3))
        (r,) = rows(s, AL.K_DATE)
        p = json.loads(r.payload)
        assert p["manual"] is True and p["overrides_official"] is True and "(manual)" in r.title
        assert "official value stays in the revision chain" in r.message

    def test_long_past_revisions_are_history(self, make_db):
        s = make_db()
        gen(s)
        t = NOW + dt.timedelta(minutes=1)
        uid = _v2(s, "US_CPI", "2026-11-01", "2026-11-01T13:30:00+00:00", recorded=t.isoformat())
        store.revise_event(s, uid, {"event_date": "2026-11-02"}, entered_by="fetcher:BLS_SCHEDULE",
                           recorded_at=(t + dt.timedelta(minutes=1)).isoformat())
        s.commit()
        gen(s, t + dt.timedelta(minutes=2))
        assert rows(s, AL.K_DATE) == [] and rows(s, AL.K_DISCOVERED) == []


# ── config + level filter ─────────────────────────────────────────────────────

class TestConfig:

    def test_defaults_and_absent_section(self):
        a = EventcalAlertsSettings()
        assert (a.enabled, a.min_level, a.lookback_days, a.gate_watch_sessions, a.cluster_window_sessions,
                a.cluster_min) == (True, "WARN", 14, 5, 3, 2)
        assert Settings().eventcal.alerts.min_level == "WARN"          # no [eventcal] at all
        assert Settings(eventcal={}).eventcal.alerts.min_level == "WARN"
        assert EventcalSettings(alerts={"min_level": "info"}).alerts.min_level == "INFO"
        with pytest.raises(Exception, match="min_level"):
            EventcalAlertsSettings(min_level="LOUD")

    def test_repo_config_has_the_section(self):
        import pathlib
        import tomllib
        cfg = tomllib.loads((pathlib.Path(__file__).resolve().parents[1] / "config.toml").read_text())
        assert cfg["eventcal"]["alerts"]["min_level"] == "WARN"
        assert Settings(**{k: v for k, v in cfg.items() if k == "eventcal"}).eventcal.alerts.min_level == "WARN"

    def test_config_file_without_the_section_loads(self, tmp_path):
        from backend.settings import get_settings
        p = tmp_path / "config.toml"
        p.write_text('[ui]\nport_api = 8420\n')
        get_settings.cache_clear()
        try:
            st = get_settings(str(p))
            assert st.eventcal.alerts.min_level == "WARN" and st.eventcal.disabled_sources == []
        finally:
            get_settings.cache_clear()

    def test_min_level_filters_list_and_badge(self, make_db, monkeypatch):
        s = make_db()
        for k, lv in (("a", "INFO"), ("b", "WARN"), ("c", "CRITICAL")):
            AL._insert(s, [AL.Candidate(f"t|{k}", AL.K_CLUSTER, lv, k, "m", {"links": []})], now=NOW, trigger="t")
        s.commit()
        monkeypatch.setattr(AL, "alert_settings", lambda: EventcalAlertsSettings(min_level="WARN"))
        lst = AL.list_alerts(s)
        assert [a["level"] for a in lst["alerts"]] == ["CRITICAL", "WARN"] and lst["configured_min_level"] == "WARN"
        assert AL.unacknowledged_count(s)["count"] == 2
        assert AL.unacknowledged_count(s)["by_level"] == {"INFO": 1, "WARN": 1, "CRITICAL": 1}
        assert [a["level"] for a in AL.list_alerts(s, min_level="INFO")["alerts"]] == ["CRITICAL", "WARN", "INFO"]
        monkeypatch.setattr(AL, "alert_settings", lambda: EventcalAlertsSettings(min_level="CRITICAL"))
        assert [a["level"] for a in AL.list_alerts(s)["alerts"]] == ["CRITICAL"]
        assert AL.unacknowledged_count(s)["count"] == 1
        crit = next(a for a in AL.list_alerts(s)["alerts"])
        AL.acknowledge(s, crit["id"])
        s.commit()
        assert AL.unacknowledged_count(s)["count"] == 0
        assert len(AL.list_alerts(s)["alerts"]) == 1                    # history keeps it
        assert AL.list_alerts(s, include_acknowledged=False)["alerts"] == []
        with pytest.raises(ValueError):
            AL.list_alerts(s, kinds=["NOPE"])

    def test_generate_reports_notified_at_or_above_min_level(self, make_db):
        s = make_db(v1_events=[FOMC])
        out = gen(s, cfg=EventcalAlertsSettings(min_level="CRITICAL"))
        assert out["new"] >= 2 and out["notified"] == 0 and out["min_level"] == "CRITICAL"
        assert len(rows(s)) == out["new"]                       # every alert is STORED whatever its level


# ── operation ─────────────────────────────────────────────────────────────────

def _factory(s):
    class _Ctx:
        def __enter__(self):
            return s

        def __exit__(self, *a):
            return False
    return lambda: _Ctx()


class TestRunner:

    def test_failing_check_never_stops_the_others(self, make_db, caplog, monkeypatch):
        s = make_db(v1_events=[FOMC, CPI])

        def boom(*a, **k):
            raise RuntimeError("cluster check exploded")
        monkeypatch.setattr(AL, "check_cluster", boom)
        with caplog.at_level(logging.WARNING, logger="backend.eventcal.alerts"):
            out = AL.generate(s, now=NOW, settings=CFG, sv_fn=sv_band("LOW"), readings_fn=lambda db: {},
                              positions=[])
        s.commit()
        assert [e["check"] for e in out["errors"]] == ["cluster"]
        assert "approaching" in out["checks"] and "discovered" in out["checks"] and out["new"] >= 2
        assert rows(s, AL.K_CLUSTER) == []
        assert "cluster check exploded" in caplog.text

    def test_sv_module_failure_is_unknown_not_a_crossing(self, make_db):
        s = make_db()

        def boom(db, d):
            raise RuntimeError("sv module exploded")
        out = AL.generate(s, now=NOW, settings=CFG, sv_fn=boom, readings_fn=lambda db: {}, positions=[])
        s.commit()
        assert out["errors"] == [] and rows(s, AL.K_SV) == []
        assert AL.latest_state(s, "sv_band").value == "UNKNOWN"

    def test_run_alerts_never_raises_and_logs(self, caplog, monkeypatch):
        monkeypatch.setattr(AL, "alert_settings", lambda: CFG)

        def bad():
            raise RuntimeError("db gone")
        with caplog.at_level(logging.ERROR, logger="backend.eventcal.alerts"):
            out = AL.run_alerts("cron", NOW, session_factory=bad, source="eventcal_refresh")
        assert out["outcome"] == "failed" and "db gone" in out["error"]
        assert "db gone" in caplog.text
        assert AL._LOCK.acquire(timeout=0.1)                     # the lock was released
        AL._LOCK.release()

    def test_run_alerts_commits_and_summarises(self, make_db, monkeypatch, caplog):
        s = make_db(v1_events=[FOMC])
        monkeypatch.setattr(AL, "alert_settings", lambda: CFG)
        with caplog.at_level(logging.INFO, logger="backend.eventcal.alerts"):
            out = AL.run_alerts("cron", NOW, session_factory=_factory(s), source="eventcal_refresh",
                                sv_fn=sv_band("LOW"), readings_fn=lambda db: {}, positions=[])
        assert out["outcome"] == "ok" and out["new"] >= 2 and out["source"] == "eventcal_refresh"
        assert all(r.run_trigger == "eventcal_refresh:cron" for r in rows(s))
        assert "NEW WARN HIGH_IMPACT_APPROACHING" in caplog.text and "new alert(s)" in caplog.text

    def test_disabled_generator_writes_nothing(self, make_db, monkeypatch):
        s = make_db(v1_events=[FOMC])
        monkeypatch.setattr(AL, "alert_settings", lambda: EventcalAlertsSettings(enabled=False))
        out = AL.run_alerts("cron", NOW, session_factory=_factory(s))
        assert out["outcome"] == "disabled" and rows(s) == []

    def test_lock_held_skips(self, monkeypatch):
        monkeypatch.setattr(AL, "alert_settings", lambda: CFG)
        monkeypatch.setattr(AL, "LOCK_WAIT_S", 0.05)
        AL._LOCK.acquire()
        try:
            out = AL.run_alerts("cron", NOW, session_factory=lambda: 1 / 0)
        finally:
            AL._LOCK.release()
        assert out["outcome"] == "skipped"


class TestJobWiring:

    def test_every_scheduled_job_runs_the_generator(self):
        for fn in (jobs.eventcal_refresh_job, jobs.eventcal_verify_job, jobs.eventcal_horizon_watch_job,
                   jobs.eventcal_seed_verify_job, jobs.eventcal_verify_source_job):
            assert hasattr(fn, "__wrapped__"), fn.__name__

    def test_alerting_wrapper(self, monkeypatch):
        calls = []
        monkeypatch.setattr(jobs, "run_job_alerts", lambda job, trig, now=None: calls.append((job, trig)) or {"n": 1})

        @jobs._alerting
        def job(outcome, trigger="cron", now=None):
            return {"job": "eventcal_x", "trigger": trigger, "outcome": outcome}
        assert job("ok")["alerts"] == {"n": 1}
        job("partial")
        job("failed")
        assert "alerts" not in job("skipped") and "alerts" not in job("not_due")
        assert "alerts" not in job("ok", alerts=False)
        assert calls == [("eventcal_x", "cron")] * 3

    def test_startup_catchup_runs_the_generator_once(self, monkeypatch):
        from contextlib import contextmanager
        calls = []
        monkeypatch.setattr(jobs, "run_job_alerts", lambda job, trig, now=None: calls.append((job, trig)) or {})
        seen = []

        def fake(name):
            def f(trigger="cron", now=None, alerts=True):
                seen.append((name, alerts))
                return {"job": name, "trigger": trigger, "outcome": "ok"}
            return f
        for n in ("eventcal_refresh_job", "eventcal_horizon_watch_job", "eventcal_verify_job",
                  "eventcal_seed_verify_job"):
            monkeypatch.setattr(jobs, n, fake(n))

        @contextmanager
        def gs():
            yield None
        monkeypatch.setattr(jobs, "get_session", gs)
        monkeypatch.setattr(jobs, "horizon_watch_due", lambda db, t: (True, "x"))
        monkeypatch.setattr(jobs, "verify_due", lambda db, t: (False, "y"))
        out = jobs.eventcal_startup_catchup(now=NOW)
        assert calls == [("eventcal_startup", "startup")]
        assert all(a is False for _, a in seen) and len(seen) == 3
        assert "alerts" in out

    def test_paper_decision_runs_the_generator_after_a_decision_only(self, monkeypatch):
        import backend.main as main_mod
        import backend.rules.paper as paper
        got = []
        monkeypatch.setattr(main_mod, "capture_decision_quotes", lambda *a, **k: {"x": 1})
        monkeypatch.setattr(main_mod, "refresh_all_chains", lambda *a, **k: [])
        monkeypatch.setattr(AL, "run_alerts", lambda **kw: got.append(kw) or {"outcome": "ok", "new": 0})
        monkeypatch.setattr(paper, "run_paper_evaluation", lambda engine: {"date": "2026-12-08", "evaluated": 3})
        out = main_mod.v1_paper_eval_job()
        assert out["alerts"] == {"outcome": "ok", "new": 0}
        (kw,) = got
        assert kw["source"] == "v1paper_eval" and callable(kw["session_factory"])
        monkeypatch.setattr(paper, "run_paper_evaluation", lambda engine: {"skipped": "not a trading day"})
        out = main_mod.v1_paper_eval_job()
        assert "alerts" not in out and len(got) == 1
        monkeypatch.setattr(paper, "run_paper_evaluation", lambda engine: 1 / 0)
        assert "alerts" not in main_mod.v1_paper_eval_job() and len(got) == 1

    def test_paper_decision_alert_failure_never_raises(self, monkeypatch):
        import backend.main as main_mod
        monkeypatch.setattr(AL, "run_alerts", lambda **kw: 1 / 0)
        assert main_mod._paper_decision_alerts()["outcome"] == "failed"


class TestBaselineStates:
    """Review finding 4: a state ALREADY in its alerting band when alerts
    start raises exactly one alert on the first run (never zero, never a
    duplicate); revisions / discoveries keep the history-only baseline."""

    def test_live_session_list_ending_alerts_once_on_the_first_run(self, make_db):
        # the fixture reproduces the live condition: the gate's session list
        # ends 2026-12-31 (NSE 2027 holidays not loaded) -> SESSION_LIST_ENDING
        # -> C_health penalised, CC itself still >= 70
        s = make_db()
        h = AL.View(s, NOW)
        from backend.eventcal import service
        from backend.eventcal.confidence import c_health
        health = service.feed_health(s, now=NOW)
        assert [w["warning"] for w in health["horizon_warnings"]] == ["SESSION_LIST_ENDING"]
        assert c_health(health)["horizon_warnings"]
        assert h.D == D(2026, 12, 8)
        first = gen(s)
        warn = [a for a in first["new_alerts"] if a["kind"] in (AL.K_HORIZON, AL.K_CC) and a["level"] == "WARN"]
        assert len(warn) == 1 and warn[0]["kind"] == AL.K_HORIZON
        assert warn[0]["dedup_key"] == "horizon|GATE_SESSION_LIST|SESSION_LIST_ENDING|after:0"
        (r,) = rows(s, AL.K_HORIZON)
        assert "NSE 2027 holiday list not loaded" in r.message and "Remedy:" in r.message
        # re-runs (later the same day, the next day with one session fewer left) add nothing
        assert gen(s, NOW + dt.timedelta(hours=1))["new"] == 0
        assert gen(s, NOW + dt.timedelta(days=1))["new"] == 0
        assert len(rows(s, AL.K_HORIZON)) == 1

    def test_horizon_warning_clears_and_returns_as_a_new_episode(self, make_db, monkeypatch):
        from backend.eventcal import service
        s = make_db()
        real = service.feed_health
        gen(s)
        monkeypatch.setattr(service, "feed_health", lambda db, now=None, **kw: {**real(db, now=now, **kw),
                                                                                "horizon_warnings": []})
        assert gen(s, NOW + dt.timedelta(hours=1))["new"] == 0          # cleared: no alert
        monkeypatch.setattr(service, "feed_health", real)
        out = gen(s, NOW + dt.timedelta(hours=2))                      # active again: one new alert
        assert [a["kind"] for a in out["new_alerts"]] == [AL.K_HORIZON]
        assert len(rows(s, AL.K_HORIZON)) == 2

    def test_every_state_kind_already_in_band_alerts_once_at_baseline(self, make_db):
        s = make_db(skip_docs=("US_NFP",))                        # CC < 70 for every profile
        _register(s, STRESS_ID, "CALIBRATED")                     # tail risk HIGH from the start
        hot = readings(stress=0.5)
        first = gen(s, sv=sv_band("HIGH"), readings=hot)
        kinds = [a["kind"] for a in first["new_alerts"]]
        assert kinds.count(AL.K_SV) == 1 and kinds.count(AL.K_TAIL) == 1 and kinds.count(AL.K_CC) == 3
        again = gen(s, NOW + dt.timedelta(hours=1), sv=sv_band("HIGH"), readings=hot)
        assert again["new"] == 0

    def test_revisions_and_discoveries_stay_history_only(self, make_db):
        s = make_db()
        for i in range(5):
            _v2(s, "US_CPI", f"2026-12-{10 + i}", f"2026-12-{10 + i}T13:30:00+00:00",
                recorded="2026-12-07T06:00:00+00:00", uid=f"cpi{i}")
        first = gen(s)
        assert [a for a in first["new_alerts"] if a["kind"] in (AL.K_DISCOVERED, AL.K_DATE, AL.K_CANCEL,
                                                                 AL.K_TIME)] == []


# ── routes ────────────────────────────────────────────────────────────────────

@pytest.fixture()
def api(make_db, monkeypatch):
    s = make_db(v1_events=[FOMC])
    gen(s)
    monkeypatch.setattr(AL, "alert_settings", lambda: CFG)
    from backend.api.routes import calendar as R
    app = FastAPI()
    app.include_router(R.router, prefix="/api")
    SL = sessionmaker(bind=s.get_bind())

    def override():
        x = SL()
        try:
            yield x
        finally:
            x.close()
    app.dependency_overrides[get_db] = override
    return app, s


class TestRoutes:

    def test_list_count_ack(self, api):
        app, s = api
        with TestClient(app) as c:
            r = c.get("/api/calendar/alerts").json()
            assert r["min_level"] == "WARN" and r["count"] == len(r["alerts"]) >= 2
            assert "in-app only" in r["delivery"]
            a = r["alerts"][0]
            assert {"kind", "level", "dedup_key", "first_seen", "payload", "links", "acknowledged_at"} <= set(a)
            n = c.get("/api/calendar/alerts/count").json()["count"]
            ack = c.post(f"/api/calendar/alerts/{a['id']}/ack")
            assert ack.status_code == 200 and ack.json()["acknowledged"] is True
            assert c.get("/api/calendar/alerts/count").json()["count"] == n - 1
            assert c.post("/api/calendar/alerts/99999/ack").status_code == 404
            assert c.get("/api/calendar/alerts?min_level=LOUD").status_code == 422
            assert c.get("/api/calendar/alerts?kinds=NOPE").status_code == 422
            only = c.get(f"/api/calendar/alerts?kinds={AL.K_APPROACH}&acknowledged=false").json()
            assert {x["kind"] for x in only["alerts"]} == {AL.K_APPROACH}
            assert all(x["acknowledged_at"] is None for x in only["alerts"])

    def test_ack_refuses_a_non_loopback_client(self, api):
        app, s = api
        aid = rows(s)[0].id
        with TestClient(app, client=("192.168.1.20", 5555)) as c:
            r = c.post(f"/api/calendar/alerts/{aid}/ack")
            assert r.status_code == 403 and "local-only" in r.json()["detail"]
            assert c.get("/api/calendar/alerts").status_code == 200        # reads stay available
        s.expire_all()
        assert s.get(EventcalAlertV2, aid).acknowledged_at is None
