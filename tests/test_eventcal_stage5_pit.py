"""
tests/test_eventcal_stage5_pit.py — Stage 5 PIT hardening of the gate's v1
tables (CALENDAR_EVENT_RISK_SPECIFICATION.md §7 Stage 5 acceptance (c) and (d);
CALENDAR_DATA_QUALITY.md §3) and the seed-pipeline verification pass
(backend/eventcal/seed_verify.py, scripts/eventcal_seed_verify.py).

Pins:
  * the additive migration (rules.events.ensure_v1_pit_hardening) on a DB with
    the LIVE pre-Stage-5 DDL (verbatim from sqlite_master): adds the two
    nullable stamp columns + four triggers, keeps every row, idempotent, a
    missing table is a no-op; a freshly created table gets the same;
  * (c) UPDATE of any mapped column / of id, DELETE, INSERT OR REPLACE abort;
    ONLY the stamp UPDATE passes, last_verified monotone and never cleared,
    seed_batch_id write-once; seed_tables still insert-only, same returns;
  * (d) on the live-DB extract: calendar fingerprint, window() / window_input()
    for 60 decision dates and the exact SQL calendar_from_db issues are
    identical before / after the migration and the stamps; the experiment's
    cal_source string is unchanged;
  * the verification pass: clean -> ok + stamps; field drift that seed_tables
    silently skipped (gate-material and citation-only told apart), DB-only rows,
    duplicate keys, seed rows not deployed, a tampered / unlisted source file
    -> reported, nothing fixed, nothing stamped on pipeline drift;
  * weekly hook + laptop catch-up: eventcal_verify carries the result; the
    startup catch-up runs it standalone once when overdue, never twice; a
    failing pass never breaks the verify job;
  * /api/calendar/health `v1_seed` + data_quality_warnings, C_health untouched;
  * the CLI (read-only by default, --stamp/--record, --fingerprint linkage).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import pathlib
import shutil
from contextlib import contextmanager

import pytest
import pytz
from sqlalchemy import create_engine, event as sa_event, text
from sqlalchemy.orm import Session, sessionmaker

import backend.forecast.registry  # noqa: F401  (tables on the metadata)
import backend.history.vol_features  # noqa: F401
import backend.rules.models  # noqa: F401
from backend.db.models import Base
from backend.eventcal import jobs, seed_verify as SV, service
from backend.eventcal.models import EventcalJobRunV2, ensure_eventcal_triggers, ensure_tables
from backend.rules import events as EV

IST = pytz.timezone("Asia/Kolkata")
UTC = dt.timezone.utc
ROOT = pathlib.Path(__file__).resolve().parent.parent
EXTRACT = json.loads((ROOT / "tests" / "fixtures" / "eventcal_gate_extract.json").read_text())

# verbatim from the live DB's sqlite_master (2026-11-14, before Stage 5)
LIVE_DDL = (
    """CREATE TABLE event_schedule_doc_v1 (
	id INTEGER NOT NULL,
	doc_id VARCHAR(80) NOT NULL,
	event_type VARCHAR(40) NOT NULL,
	source_url TEXT NOT NULL,
	published_at VARCHAR(40) NOT NULL,
	known_at_basis TEXT NOT NULL,
	covers_from VARCHAR(10),
	covers_to VARCHAR(10),
	title TEXT NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT uq_event_schedule_doc_v1_doc UNIQUE (doc_id)
)""",
    """CREATE TABLE event_calendar_v1 (
	id INTEGER NOT NULL,
	event_type VARCHAR(40) NOT NULL,
	event_date VARCHAR(10) NOT NULL,
	event_ts VARCHAR(40),
	time_source TEXT,
	known_at VARCHAR(40),
	doc_id VARCHAR(80),
	source_url TEXT NOT NULL,
	confirm_url TEXT,
	withdrawn_at VARCHAR(40),
	withdrawn_url TEXT,
	title TEXT NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT uq_event_calendar_v1_key UNIQUE (event_type, event_date, doc_id)
)""")
TRIGGERS = {"trg_esdv1_no_update", "trg_esdv1_no_delete", "trg_ecv1_no_update", "trg_ecv1_no_delete"}
T0 = dt.datetime(2026, 11, 15, 2, 30, tzinfo=UTC)          # Sunday 08:00 IST


def _pragma(dbapi_conn, _):                                # the app's connection pragmas
    cur = dbapi_conn.cursor()
    cur.execute("PRAGMA foreign_keys=ON")
    cur.execute("PRAGMA recursive_triggers=ON")
    cur.close()


def _engine(path):
    eng = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})
    sa_event.listen(eng, "connect", _pragma)
    return eng


def _old_schema_db(path, rows=True):
    """A DB exactly as the live one was before Stage 5 (live DDL), with the
    live extract's v1 rows."""
    eng = _engine(path)
    with eng.begin() as c:
        for ddl in LIVE_DDL:
            c.execute(text(ddl))
        if rows:
            for table in ("event_calendar_v1", "event_schedule_doc_v1"):
                rs = EXTRACT[table]
                cols = list(rs[0])
                c.execute(text(f"INSERT INTO {table} ({', '.join(cols)}) VALUES "
                               f"({', '.join(':' + k for k in cols)})"), rs)
    return eng


def _seeded_db(path, *, docs=None, events=None):
    """A fresh (hardened) v1-only DB filled by seed_tables."""
    eng = _engine(path)
    Base.metadata.create_all(eng, tables=[EV.EventCalendarV1Row.__table__, EV.EventScheduleDocRow.__table__])
    ensure_tables(eng)                                     # event_v2 family (eventcal_job_run_v2 for --record)
    with Session(eng) as s:
        EV.seed_tables(s, docs, events)
        s.commit()
    return eng


def _cols(eng, table):
    with eng.connect() as c:
        return [r[1] for r in c.execute(text(f'PRAGMA table_info("{table}")'))]


def _triggers(eng):
    with eng.connect() as c:
        return {r[0] for r in c.execute(text("SELECT name FROM sqlite_master WHERE type = 'trigger'"))}


def _content(eng):
    """sha256 of every mapped column of both tables (stamps excluded)."""
    h = hashlib.sha256()
    with eng.connect() as c:
        for t, cols in (("event_schedule_doc_v1", ("id",) + SV.DOC_FIELDS),
                        ("event_calendar_v1", ("id",) + SV.EVENT_FIELDS)):
            for r in c.execute(text(f"SELECT {', '.join(cols)} FROM {t} ORDER BY id")):
                h.update(repr(tuple(r)).encode())
    return h.hexdigest()


def _sessions():
    from backend.feed.calendar import is_trading_day
    ss = [dt.date.fromisoformat(d) for d in EXTRACT["nifty_bhavcopy_trade_dates"]]
    d = ss[-1] + dt.timedelta(days=1)
    while d <= dt.date(2026, 12, 31):
        if is_trading_day(d):
            ss.append(d)
        d += dt.timedelta(days=1)
    return sorted(set(ss))


def _decision_dates(ss, n=60):
    """60 decision dates spread over the whole session list (deterministic),
    plus the newest ones where coverage edges live."""
    pick = ss[1::max(1, (len(ss) - 1) // (n - 10))][: n - 10] + ss[-10:]
    assert len(set(pick)) == n
    return pick


def _ist(d, h=15, m=0):
    return IST.localize(dt.datetime.combine(d, dt.time(h, m)))


# ═════════════════════════════════════════════════════════════════════════════
# migration
# ═════════════════════════════════════════════════════════════════════════════

def test_migration_on_the_live_schema_is_additive_and_idempotent(tmp_path):
    eng = _old_schema_db(tmp_path / "old.db")
    before = {t: _cols(eng, t) for t in ("event_calendar_v1", "event_schedule_doc_v1")}
    content = _content(eng)
    assert not (_triggers(eng) & TRIGGERS)
    added = EV.ensure_v1_pit_hardening(eng)
    assert sorted(added) == ["event_calendar_v1.last_verified", "event_calendar_v1.seed_batch_id",
                             "event_schedule_doc_v1.last_verified", "event_schedule_doc_v1.seed_batch_id"]
    for t, cols in before.items():
        assert _cols(eng, t) == cols + ["last_verified", "seed_batch_id"]       # appended, nothing else
    assert TRIGGERS <= _triggers(eng)
    assert _content(eng) == content                                            # every row intact
    with eng.connect() as c:
        assert c.execute(text("SELECT COUNT(*) FROM event_calendar_v1 WHERE last_verified IS NOT NULL OR "
                              "seed_batch_id IS NOT NULL")).scalar() == 0      # pre-existing rows: NULL (honest)
    assert EV.ensure_v1_pit_hardening(eng) == []                              # idempotent
    assert _cols(eng, "event_calendar_v1") == before["event_calendar_v1"] + ["last_verified", "seed_batch_id"]


def test_missing_tables_are_a_noop_and_fresh_tables_are_born_hardened(tmp_path):
    bare = _engine(tmp_path / "bare.db")
    assert EV.ensure_v1_pit_hardening(bare) == []
    with bare.connect() as c:
        assert c.execute(text("SELECT COUNT(*) FROM sqlite_master")).scalar() == 0
    fresh = _engine(tmp_path / "fresh.db")
    Base.metadata.create_all(fresh, tables=[EV.EventCalendarV1Row.__table__, EV.EventScheduleDocRow.__table__])
    assert _cols(fresh, "event_calendar_v1")[-2:] == ["last_verified", "seed_batch_id"]
    assert TRIGGERS <= _triggers(fresh)
    assert EV.ensure_v1_pit_hardening(fresh) == []


def test_create_all_tables_migrates_an_existing_live_schema_db(tmp_path, monkeypatch):
    import backend.db.session as session_mod
    path = tmp_path / "live_like.db"
    eng = _old_schema_db(path)
    content = _content(eng)
    monkeypatch.setattr(session_mod, "_engine", eng)
    monkeypatch.setattr(session_mod, "_DB_PATH", path)
    added = session_mod.create_all_tables()
    assert {"event_calendar_v1.last_verified", "event_schedule_doc_v1.seed_batch_id"} <= set(added)
    assert TRIGGERS <= _triggers(eng)
    assert _content(eng) == content
    assert not any(a.startswith("event_") for a in session_mod.create_all_tables())   # second start: no-op


def test_orm_classes_do_not_map_the_stamp_columns():
    """The gate's SELECTs / seed_tables' INSERTs are unchanged because the
    stamps are not on the ORM classes."""
    for cls in (EV.EventCalendarV1Row, EV.EventScheduleDocRow):
        assert not {"last_verified", "seed_batch_id"} & {c.name for c in cls.__table__.columns}


# ═════════════════════════════════════════════════════════════════════════════
# acceptance (c): append-only except the whitelisted stamp
# ═════════════════════════════════════════════════════════════════════════════

@pytest.fixture
def hard(tmp_path):
    eng = _old_schema_db(tmp_path / "c.db")
    EV.ensure_v1_pit_hardening(eng)
    yield eng
    eng.dispose()


def _raises(eng, sql, params=None):
    with pytest.raises(Exception, match="append-only"):
        with eng.begin() as c:
            c.execute(text(sql), params or {})


_ALTERED = {"event_type": "'US_GDP'", "event_date": "'2030-01-01'", "event_ts": "'2030-01-01T00:00:00+00:00'",
            "time_source": "'x'", "known_at": "NULL", "doc_id": "'OTHER'", "source_url": "'https://x'",
            "confirm_url": "'https://y'", "withdrawn_at": "'2026-01-01T00:00:00+00:00'", "withdrawn_url": "'https://z'",
            "title": "'retitled'", "id": "id + 100000",
            "published_at": "'2020-01-01T00:00:00+00:00'", "known_at_basis": "'x'", "covers_from": "'2020-01-01'",
            "covers_to": "'2030-12-31'"}


@pytest.mark.parametrize("col", ("id",) + SV.EVENT_FIELDS)
def test_update_of_any_event_column_aborts(hard, col):
    _raises(hard, f"UPDATE event_calendar_v1 SET {col} = {_ALTERED[col]} WHERE id = (SELECT MIN(id) FROM "
                  f"event_calendar_v1)")


@pytest.mark.parametrize("col", ("id",) + SV.DOC_FIELDS)
def test_update_of_any_doc_column_aborts(hard, col):
    _raises(hard, f"UPDATE event_schedule_doc_v1 SET {col} = {_ALTERED.get(col, repr('changed'))} WHERE id = "
                  f"(SELECT MIN(id) FROM event_schedule_doc_v1)")


def test_delete_and_replace_abort_and_a_stamp_plus_data_change_aborts(hard):
    content = _content(hard)
    for t in ("event_calendar_v1", "event_schedule_doc_v1"):
        _raises(hard, f"DELETE FROM {t}")
        _raises(hard, f"DELETE FROM {t} WHERE id = (SELECT MIN(id) FROM {t})")
    # INSERT OR REPLACE's implicit delete fires the trigger (recursive_triggers=ON, as the app sets it)
    _raises(hard, "INSERT OR REPLACE INTO event_schedule_doc_v1 (id, doc_id, event_type, source_url, published_at, "
                  "known_at_basis, title) SELECT id, doc_id, event_type, source_url, published_at, 'x', title "
                  "FROM event_schedule_doc_v1 LIMIT 1")
    # a stamp may not smuggle a data change
    _raises(hard, "UPDATE event_calendar_v1 SET last_verified = '2026-11-15T02:30:00+00:00', title = 'x'")
    assert _content(hard) == content


def test_only_the_whitelisted_stamp_passes(hard):
    content = _content(hard)
    with hard.begin() as c:
        n = c.execute(text("UPDATE event_calendar_v1 SET last_verified = '2026-11-15T02:30:00+00:00', "
                           "seed_batch_id = 'seed:aaaa'")).rowcount
        c.execute(text("UPDATE event_schedule_doc_v1 SET last_verified = '2026-11-15T02:30:00+00:00'"))
        c.execute(text("UPDATE event_calendar_v1 SET last_verified = '2026-11-22T02:30:00+00:00'"))   # forward
        c.execute(text("UPDATE event_calendar_v1 SET title = title"))                 # a no-op write changes nothing
    assert n == len(EXTRACT["event_calendar_v1"])
    assert _content(hard) == content
    _raises(hard, "UPDATE event_calendar_v1 SET last_verified = '2026-11-01T00:00:00+00:00'")   # backwards
    _raises(hard, "UPDATE event_calendar_v1 SET last_verified = NULL")                          # cleared
    _raises(hard, "UPDATE event_calendar_v1 SET seed_batch_id = 'seed:bbbb'")                   # write-once
    _raises(hard, "UPDATE event_calendar_v1 SET seed_batch_id = NULL")
    with hard.begin() as c:                                    # first stamp of a NULL seed_batch_id is allowed
        c.execute(text("UPDATE event_schedule_doc_v1 SET seed_batch_id = 'seed:aaaa'"))
        assert c.execute(text("SELECT COUNT(DISTINCT seed_batch_id) FROM event_schedule_doc_v1")).scalar() == 1


def test_seed_tables_stays_insert_only_with_unchanged_returns(tmp_path):
    docs, events = EV.load_seed()
    old_d = [d for d in docs if "_DIRECT_" not in d.doc_id]
    old_e = [e for e in events if "_DIRECT_" not in (e.doc_id or "")]
    eng = _seeded_db(tmp_path / "s.db", docs=old_d, events=old_e)
    assert TRIGGERS <= _triggers(eng)
    with Session(eng) as s:
        assert EV.seed_tables(s) == {"docs_inserted": 2, "events_inserted": 20}
        s.commit()
        assert EV.seed_tables(s) == {"docs_inserted": 0, "events_inserted": 0}
        assert EV.calendar_from_db(s).fingerprint() == EV.EventCalendar.from_definitions().fingerprint()


# ═════════════════════════════════════════════════════════════════════════════
# acceptance (d): the gate is bit-identical before / after
# ═════════════════════════════════════════════════════════════════════════════

def _gate_snapshot(eng, ss, days):
    stmts = []

    def grab(conn, cursor, statement, params, context, executemany):
        stmts.append(statement)
    sa_event.listen(eng, "before_cursor_execute", grab)
    try:
        with Session(eng) as s:
            cal = EV.calendar_from_db(s)
    finally:
        sa_event.remove(eng, "before_cursor_execute", grab)
    out = {"fingerprint": cal.fingerprint(), "sql": stmts, "docs": cal.docs, "events": cal.events}
    for d in days:                                            # the list through D+60 (same input both sides)
        sl = ss[:ss.index(d) + 61]
        out[d] = (cal.window_input(_ist(d), sl, 3), cal.window(_ist(d), sl, 3), cal.window(_ist(d), sl, 8),
                  cal.window_input(_ist(d, 9, 15), sl, 3))
    return out


def test_gate_bit_identical_on_the_live_extract(tmp_path):
    ss = _sessions()
    days = _decision_dates(ss)
    eng = _old_schema_db(tmp_path / "d.db")
    before = _gate_snapshot(eng, ss, days)
    assert before["fingerprint"]["sha256"] == EXTRACT["calendar_fingerprint_sha256"]
    EV.ensure_v1_pit_hardening(eng)
    mid = _gate_snapshot(eng, ss, days)
    with Session(eng) as s:                                   # stamps written by a verification pass
        res = SV.verify(s, now=T0)
        s.commit()
    assert res["stamps"]["stamped"] is True
    after = _gate_snapshot(eng, ss, days)
    for snap in (mid, after):
        assert snap == before                                 # fingerprint, SQL text, rows, 60 x 4 windows
    assert sum(1 for d in days if before[d][0].covered_through_offset == 3) > 0
    assert sum(1 for d in days if before[d][0].covered_through_offset < 3) > 0   # both branches exercised


def test_experiment_cal_source_is_unchanged_by_the_migration(tmp_path):
    from backend.forecast.registry import ForecastModelRow
    from backend.rules import experiment as X

    class P(X._GateInputsMixin):
        symbol = "NIFTY"

    eng = _old_schema_db(tmp_path / "x.db")
    ForecastModelRow.__table__.create(eng)
    with eng.begin() as c:
        c.execute(text("CREATE TABLE daily_ohlc (symbol TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL)"))

    def src():
        with Session(eng) as s:
            p = P()
            p._init_gate_inputs(eng, s)
            return p.cal_source, p.forecaster_versions()["event_calendar"]
    before = src()
    EV.ensure_v1_pit_hardening(eng)
    with Session(eng) as s:
        SV.verify(s, now=T0)
        s.commit()
    assert src() == before
    # linkage the other way: the recorded fingerprint resolves to a verified calendar
    assert EXTRACT["calendar_fingerprint_sha256"] in before[0]


# ═════════════════════════════════════════════════════════════════════════════
# the seed-pipeline verification pass
# ═════════════════════════════════════════════════════════════════════════════

def test_clean_pass_reports_ok_and_stamps(tmp_path):
    eng = _seeded_db(tmp_path / "ok.db")
    with Session(eng) as s:
        r = SV.verify(s, now=T0)
        s.commit()
    c = SV.compact(r)
    assert c["outcome"] == "ok" and c["pipeline_ok"] and not c["db"]["drift"] and c["db"]["fingerprints_equal"]
    assert c["sources"]["ok"] and c["sources"]["mismatched"] == [] and c["sources"]["not_on_disk"] > 0
    assert set(c["rederive"]["stages"]) == {"writer_roundtrip", "nodue_docs", "direct_caps"}
    assert c["rederive"]["rederived_from_sources"] == {"docs": 11, "events": 20}
    batch = SV.seed_batch_id()
    assert batch == f"seed:{EV.seed_file_sha256()}"
    st = c["stamps"]
    assert st["event_calendar_v1"] == {"last_verified": c["db"]["events"]["db"],
                                       "seed_batch_id": c["db"]["events"]["db"]}
    with eng.connect() as cx:
        assert cx.execute(text("SELECT DISTINCT last_verified, seed_batch_id FROM event_calendar_v1")).all() == \
            [("2026-11-15T02:30:00+00:00", batch)]
    later = T0 + dt.timedelta(days=7)
    with Session(eng) as s:
        r2 = SV.verify(s, now=later)
        s.commit()
    assert r2["stamps"]["event_schedule_doc_v1"]["seed_batch_id"] == 0          # write-once: already linked
    with eng.connect() as cx:
        assert cx.execute(text("SELECT DISTINCT last_verified FROM event_schedule_doc_v1")).scalar() == \
            later.isoformat(timespec="seconds")
    with Session(eng) as s:                                                       # an earlier clock: no regress
        assert SV.verify(s, now=T0)["stamps"]["event_calendar_v1"]["last_verified"] == 0


def test_silently_skipped_field_changes_db_only_and_not_deployed_are_reported(tmp_path):
    import dataclasses
    docs, events = EV.load_seed()
    # the DB holds an OLDER version of two rows (seed_tables later skips them silently)
    d0 = next(d for d in docs if d.covers_to is not None)
    e0 = next(e for e in events if e.event_ts is not None)
    old_docs = [dataclasses.replace(d0, covers_to=d0.covers_to - dt.timedelta(days=30)) if d is d0 else d
                for d in docs]
    old_events = [dataclasses.replace(e0, title=e0.title + " (old title)") if e is e0 else e for e in events]
    # plus a DB-only event and a seed event that never reached the DB
    stray = dataclasses.replace(e0, event_date=dt.date(2031, 1, 1), title="stray")
    missing = events[-1]
    eng = _seeded_db(tmp_path / "drift.db", docs=old_docs,
                     events=[e for e in old_events if e is not missing] + [stray])
    with Session(eng) as s:
        assert EV.seed_tables(s, docs, [e for e in events if e is not missing]) == \
            {"docs_inserted": 0, "events_inserted": 0}                           # the silent skip
        s.commit()
    content = _content(eng)
    with Session(eng) as s:
        r = SV.verify(s, now=T0)
        s.commit()
    c = SV.compact(r)
    assert c["outcome"] == "partial" and c["db"]["drift"] and c["db"]["not_deployed"]
    assert c["pipeline_ok"]                                   # the seed itself is fine
    assert not c["db"]["fingerprints_equal"]
    dd = {x["key"]: x for x in c["db"]["docs"]["differ"]}
    assert set(dd) == {d0.doc_id} and dd[d0.doc_id]["gate_material"] is True
    assert set(dd[d0.doc_id]["fields"]) == {"covers_to"}
    (ed,) = c["db"]["events"]["differ"]
    assert ed["gate_material"] is False and set(ed["fields"]) == {"title"}
    assert c["db"]["events"]["db_only"] == [[stray.event_type, "2031-01-01", stray.doc_id]]
    assert c["db"]["events"]["seed_only"] == [[missing.event_type, missing.event_date.isoformat(), missing.doc_id]]
    assert _content(eng) == content                           # never auto-fixed
    with eng.connect() as cx:                                 # drifted rows are not stamped; identical ones are
        assert cx.execute(text("SELECT last_verified FROM event_schedule_doc_v1 WHERE doc_id = :d"),
                          {"d": d0.doc_id}).scalar() is None
        assert cx.execute(text("SELECT COUNT(*) FROM event_schedule_doc_v1 WHERE last_verified IS NOT NULL"
                               )).scalar() == len(docs) - 1


def test_duplicate_null_doc_keys_are_reported(tmp_path):
    eng = _seeded_db(tmp_path / "dup.db")
    with eng.begin() as c:                                    # UNIQUE lets NULL doc_id keys repeat
        c.execute(text("INSERT INTO event_calendar_v1 (event_type, event_date, source_url, title) VALUES "
                       "('US_CPI', '2031-02-02', 'https://x', 'a'), ('US_CPI', '2031-02-02', 'https://x', 'a')"))
    with Session(eng) as s:
        c = SV.compact(SV.verify(s, now=T0, do_stamp=False))
    assert c["db"]["events"]["n_duplicate_keys"] == 1 and c["db"]["drift"]
    assert c["stamps"] == {"stamped": False, "reason": "read-only run"}


@pytest.fixture
def src_copy(tmp_path):
    dst = tmp_path / "event_sources"
    shutil.copytree(SV.SRC_DIR, dst, ignore=shutil.ignore_patterns("__pycache__"))
    return dst


def test_tampered_nodue_source_is_pipeline_drift_and_nothing_is_stamped(tmp_path, src_copy):
    p = src_copy / "nodue" / "coi_2020_legis.txt"
    p.write_text(p.read_text().replace("in respect of every financial year", "in respect of a financial year"))
    eng = _seeded_db(tmp_path / "t.db")
    with Session(eng) as s:
        c = SV.compact(SV.verify(s, now=T0, src_dir=src_copy))
        s.commit()
    assert c["outcome"] == "partial" and not c["pipeline_ok"] and not c["db"]["drift"]
    assert c["sources"]["mismatched"] == ["nodue/coi_2020_legis.txt"]
    assert c["rederive"]["stages"]["nodue_docs"]["ok"] is False
    assert "art. 112" in c["rederive"]["stages"]["nodue_docs"]["error"]
    assert c["stamps"]["stamped"] is False and "pipeline drift" in c["stamps"]["reason"]
    with eng.connect() as cx:
        assert cx.execute(text("SELECT COUNT(*) FROM event_calendar_v1 WHERE last_verified IS NOT NULL")).scalar() == 0


def test_tampered_direct_capture_and_unlisted_file(tmp_path, src_copy):
    p = src_copy / "bls" / "direct" / "cpi_20261113105459.html"
    p.write_bytes(p.read_bytes().replace(b"Jan. 13, 2027", b"Jan. 14, 2027"))
    (src_copy / "muhurat" / "extra.txt").write_text("not in the manifest")
    m = SV.manifest_check(src_copy)
    assert m["mismatched"] == ["bls/direct/cpi_20261113105459.html"] and m["unlisted"] == ["muhurat/extra.txt"]
    red = SV.rederive(src_copy)
    assert red["stages"]["direct_caps"]["ok"] is False and "sha256" in red["stages"]["direct_caps"]["error"]
    (src_copy / "muhurat" / "extra.txt").unlink()
    (src_copy / "nodue" / "coi_2020_legis.txt").unlink()
    assert SV.manifest_check(src_copy)["missing_in_repo"] == ["nodue/coi_2020_legis.txt"]


def test_an_edited_seed_file_fails_the_writer_roundtrip(tmp_path):
    seed = tmp_path / "seed.toml"
    seed.write_text(EV.SEED_FILE.read_text(encoding="utf-8").replace("\n[[events]]", "\n\n[[events]]", 1),
                    encoding="utf-8")
    red = SV.rederive(seed_path=seed)
    assert red["stages"]["writer_roundtrip"]["ok"] is False and not red["ok"]


def test_empty_or_absent_tables(tmp_path):
    eng = _engine(tmp_path / "none.db")
    ensure_tables(eng)
    with Session(eng) as s:
        c = SV.compact(SV.verify(s, now=T0))
    assert c["db"]["tables_present"] is False and c["stamps"]["stamped"] is False
    eng2 = _seeded_db(tmp_path / "empty.db", docs=[], events=[])
    with Session(eng2) as s:
        c = SV.compact(SV.verify(s, now=T0))
    assert c["db"]["not_deployed"] and c["db"]["gate_reads"].startswith("definitions seed")


def test_unmigrated_db_is_compared_but_not_stamped(tmp_path):
    eng = _old_schema_db(tmp_path / "u.db")
    with Session(eng) as s:
        c = SV.compact(SV.verify(s, now=T0))
    assert c["db"]["pit_hardened"] is False
    assert c["stamps"]["stamped"] is False and "migration not applied" in c["stamps"]["reason"]


# ═════════════════════════════════════════════════════════════════════════════
# weekly hook, laptop catch-up, failure isolation
# ═════════════════════════════════════════════════════════════════════════════

@pytest.fixture
def wired(tmp_path, monkeypatch):
    eng = _engine(tmp_path / "jobs.db")
    Base.metadata.create_all(eng)
    ensure_eventcal_triggers(eng)
    with Session(eng) as s:
        EV.seed_tables(s)
        s.commit()
    SL = sessionmaker(bind=eng, autocommit=False, autoflush=False)
    state = {"now": T0, "eng": eng, "SL": SL}

    @contextmanager
    def gs():
        s = SL()
        try:
            yield s
            s.commit()
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()
    monkeypatch.setattr(jobs, "get_session", gs)
    monkeypatch.setattr(jobs, "FEEDS", [])
    monkeypatch.setattr(jobs, "DETECTIONS", ())           # the real RSS poll is network: never here
    monkeypatch.setattr(jobs, "_now", lambda: state["now"])
    monkeypatch.setattr(SV, "_now", lambda: state["now"])
    yield state
    eng.dispose()
    service._GATE_BASE_CACHE.clear()


def _runs(SL):
    with SL() as s:
        return [(r.job, r.trigger, r.outcome) for r in
                s.query(EventcalJobRunV2).order_by(EventcalJobRunV2.id)]


def test_weekly_verify_carries_the_seed_verification(wired):
    out = jobs.eventcal_verify_job(trigger="cron")
    assert out["seed_verify"]["outcome"] == "ok" and out["seed_verify"]["stamps"]["stamped"] is True
    with wired["SL"]() as s:
        run = s.query(EventcalJobRunV2).one()
        assert json.loads(run.summary)["seed_verify"]["outcome"] == "ok"
        assert SV.latest(s)["job"] == "eventcal_verify"
        assert SV.seed_verify_due(s, T0 + dt.timedelta(hours=1))[0] is False


def test_startup_runs_an_overdue_seed_verification_once(wired):
    with wired["SL"]() as s:                                  # a feed verify ran this week, before Stage 5
        s.add(EventcalJobRunV2(job="eventcal_verify", trigger="cron", started_at=(T0 - dt.timedelta(days=1))
                               .isoformat(timespec="seconds"), finished_at=T0.isoformat(timespec="seconds"),
                               outcome="ok", summary="{}"))
        s.commit()
    out = jobs.eventcal_startup_catchup()
    assert out["verify"]["outcome"] == "not_due"
    assert out["seed_verify"]["outcome"] == "ok"
    wired["now"] = T0 + dt.timedelta(hours=2)                 # a --reload restart on the same wake
    out = jobs.eventcal_startup_catchup()
    assert out["seed_verify"]["outcome"] == "not_due"
    assert [r for r in _runs(wired["SL"]) if r[0] == SV.JOB_SEED_VERIFY] == [(SV.JOB_SEED_VERIFY, "startup", "ok")]
    wired["now"] = T0 + dt.timedelta(days=8)                  # a week later the feed verify is due: one pass
    out = jobs.eventcal_startup_catchup()
    assert out["verify"]["seed_verify"]["outcome"] == "ok" and out["seed_verify"]["outcome"] == "with_verify"
    assert [r[0] for r in _runs(wired["SL"])].count(SV.JOB_SEED_VERIFY) == 1


def test_a_failing_pass_never_breaks_the_verify_job(wired, monkeypatch):
    monkeypatch.setattr(SV, "verify", lambda *a, **k: 1 / 0)
    out = jobs.eventcal_verify_job(trigger="cron")
    assert out["outcome"] == "nothing_due"                    # the feed part is unaffected
    assert out["seed_verify"]["outcome"] == "failed" and "ZeroDivisionError" in out["seed_verify"]["error"]
    with wired["SL"]() as s:
        info, warns, dq = SV.health(s, now=wired["now"])
    assert info["state"] == "FAILED" and [w["warning"] for w in dq] == ["V1_SEED_VERIFY_FAILED"]
    wired["now"] = T0 + dt.timedelta(days=1)                  # next IST day: the catch-up retries once
    with wired["SL"]() as s:
        assert SV.seed_verify_due(s, wired["now"])[0] is True
    out = jobs.eventcal_seed_verify_job()
    assert out["outcome"] == "failed"                         # still failing: recorded, never raised


# ═════════════════════════════════════════════════════════════════════════════
# /api/calendar/health
# ═════════════════════════════════════════════════════════════════════════════

def _health(eng):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from backend.api.routes import calendar as cal_routes
    from backend.db.session import get_db
    app = FastAPI()
    app.include_router(cal_routes.router, prefix="/api")
    SL = sessionmaker(bind=eng)

    def override():
        s = SL()
        try:
            yield s
        finally:
            s.close()
    app.dependency_overrides[get_db] = override
    with TestClient(app) as c:
        r = c.get("/api/calendar/health")
    assert r.status_code == 200
    return r.json()


def test_health_reports_state_and_drift_without_touching_c_health(wired):
    from backend.eventcal import confidence
    h = _health(wired["eng"])
    assert h["v1_seed"]["state"] == "NOT_VERIFIED"
    assert [w["warning"] for w in h["v1_seed"]["warnings"]] == ["V1_SEED_NOT_VERIFIED"]
    assert not any(w["warning"].startswith("V1_") for w in h["data_quality_warnings"])   # absence: v1_seed only
    assert h["v1_seed"]["pit_state"]["event_calendar_v1"]["hardened"] is True
    jobs.eventcal_verify_job(trigger="cron")
    h = _health(wired["eng"])
    assert h["v1_seed"]["state"] == "OK" and h["v1_seed"]["warnings"] == []
    assert h["v1_seed"]["last"]["db"]["db_fingerprint"] == EV.EventCalendar.from_definitions().fingerprint()
    with wired["eng"].begin() as c:                           # a row the seed never had
        c.execute(text("INSERT INTO event_calendar_v1 (event_type, event_date, doc_id, source_url, title) VALUES "
                       "('US_CPI', '2031-03-03', 'NOPE', 'https://x', 'stray')"))
    wired["now"] = T0 + dt.timedelta(days=7)
    jobs.eventcal_verify_job(trigger="cron")
    h = _health(wired["eng"])
    assert h["v1_seed"]["state"] == "DRIFT"
    (w,) = [x for x in h["data_quality_warnings"] if x["warning"] == "V1_SEED_DRIFT"]
    assert w["counts"]["events"]["n_db_only"] == 1 and w["gate_material"] is True
    assert w["db_only"]["events"] == [["US_CPI", "2031-03-03", "NOPE"]]
    with Session(wired["eng"]) as s:
        fh = service.feed_health(s)
    assert confidence.c_health(fh) == confidence.c_health(
        {k: v for k, v in h.items() if k not in ("data_quality_warnings", "vol_history", "v1_seed")})


def test_health_flags_an_unmigrated_db(tmp_path):
    eng = _old_schema_db(tmp_path / "h.db")
    Base.metadata.create_all(eng)                             # every other table; the v1 ones keep the old DDL
    ensure_eventcal_triggers(eng)
    h = _health(eng)
    assert "V1_PIT_MIGRATION_MISSING" in {w["warning"] for w in h["data_quality_warnings"]}
    eng.dispose()


# ═════════════════════════════════════════════════════════════════════════════
# CLI + cal_source linkage
# ═════════════════════════════════════════════════════════════════════════════

def test_cli_is_read_only_by_default_and_stamps_on_request(tmp_path, capsys):
    from scripts import eventcal_seed_verify as CLI
    path = tmp_path / "cli.db"
    _seeded_db(path).dispose()
    raw = path.read_bytes()
    assert CLI.main(["--db", str(path)]) == 0
    assert path.read_bytes() == raw                           # read-only: not a byte written
    out = capsys.readouterr().out
    assert "outcome OK" in out and "identical" in out and SV.seed_batch_id() in out
    assert CLI.main(["--db", str(path), "--stamp", "--record", "--json"]) == 0
    res = json.loads(capsys.readouterr().out)
    assert res["stamps"]["stamped"] is True
    eng = _engine(path)
    with Session(eng) as s:
        assert [(r.job, r.trigger, r.outcome) for r in s.query(EventcalJobRunV2)] == \
            [(SV.JOB_SEED_VERIFY, "manual", "ok")]
        fp = res["db"]["db_fingerprint"]["sha256"]
        cal_source = f"event_calendar_v1 table (383 events, 205 schedule docs, calendar sha256 {fp})"
        hits = SV.batches_for_fingerprint(s, cal_source)
    assert {h["seed_batch_id"] for h in hits} == {SV.seed_batch_id()}
    assert CLI.main(["--db", str(path), "--fingerprint", fp]) == 0
    assert SV.seed_batch_id() in capsys.readouterr().out
    assert CLI.main(["--db", str(path), "--fingerprint", "0000000000000000"]) == 1
    with eng.begin() as c:
        c.execute(text("INSERT INTO event_calendar_v1 (event_type, event_date, doc_id, source_url, title) VALUES "
                       "('US_CPI', '2031-03-03', 'NOPE', 'https://x', 'stray')"))
    eng.dispose()
    assert CLI.main(["--db", str(path)]) == 1
    assert "db only: ['US_CPI', '2031-03-03', 'NOPE']" in capsys.readouterr().out
    assert CLI.main(["--db", str(tmp_path / "missing.db")]) == 2
