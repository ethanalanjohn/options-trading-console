"""
tests/test_eventcal_gate13_replay.py — Stage 7 acceptance (b): no gate-13
(event_risk) decision changed (scripts/eventcal_gate13_replay.py).

Pinned on the committed live extract tests/fixtures/eventcal_gate_extract.json
(v1 calendar fingerprint 84c4d571995e747e, taken 2026-11-13): the last 60
decision sessions through 2026-11-13 (2026-08-18 .. 2026-11-13) x 48
IRON_CONDOR_V1 primary + ablation variants (versions 1-4), each through
EventCalendar.window_input (max window 3, LiveProvider's session list) and
evaluate_session(...).gate("event_risk").

The two digests below were computed 2026-11-14 with this tree AND with the
Stage-4 code (commit 901afa8 via `git archive`, before Stages 5-7) on the same
extract; both code states gave identical digests.  The same replay on a
read-only copy of the live DB (fingerprint 24bd944a3162020e) also gave
identical digests under both code states.  A change to any gate-13 input or
outcome over these 2,880 evaluations fails this test.

Also pinned: the Stage-5 PIT migration (ensure_v1_pit_hardening) leaves the
digests unchanged; the replay never writes to the DB; the stored-row comparison
and the CLI exit codes.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import pathlib

import pytest
from sqlalchemy import text

from backend.feed.calendar import is_trading_day
from backend.rules import events as EV
from scripts import eventcal_gate13_replay as RP
from tests import test_eventcal_stage5_pit as P

ROOT = pathlib.Path(__file__).resolve().parents[1]
EXTRACT = json.loads((ROOT / "tests" / "fixtures" / "eventcal_gate_extract.json").read_text())
THROUGH = dt.date(2026, 11, 13)

PIN_FINGERPRINT = {"events": 363, "schedule_docs": 203, "sha256": "84c4d571995e747e"}
PIN_WINDOWS_SHA256 = "f9eb00ca9c6fd05f74f9393ab8d99653f6b92901f54733787783e27c8c4ef9c7"
PIN_OUTCOMES_SHA256 = "ea77101077de66d488784985e2605270df73e30f6f7dcde724eaf38a89354c2a"
PIN_STATES = {"failed": 1296, "passed": 1584}


def _sources():
    bh = [dt.date.fromisoformat(d) for d in EXTRACT["nifty_bhavcopy_trade_dates"]]
    live = [d for d in (dt.date.fromisoformat(x) for x in EXTRACT["nifty_ok_snapshot_days"]) if is_trading_day(d)]
    return bh, live


def _sha(p: pathlib.Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


@pytest.fixture(scope="module")
def extract_db(tmp_path_factory):
    p = tmp_path_factory.mktemp("g13") / "extract.db"
    P._old_schema_db(p).dispose()                          # the live pre-Stage-5 DDL + the extract's v1 rows
    return p


@pytest.fixture(scope="module")
def replayed(extract_db):
    bh, live = _sources()
    before = _sha(extract_db)
    # versions <= 4: the digests were pinned before version 5 (A17) existed
    out = RP.run(extract_db, THROUGH, 60, bh_sessions=bh, live_sessions=live, max_version=4)
    assert _sha(extract_db) == before                     # read-only
    return out


def test_pinned_gate13_replay_on_the_live_extract(replayed):
    r = replayed
    assert r["fingerprint"] == PIN_FINGERPRINT
    assert (r["n_sessions"], r["first_session"], r["last_session"]) == (60, "2026-08-18", "2026-11-13")
    assert r["n_variants"] == 48 and r["n_outcomes"] == 60 * 48
    assert r["gate_states"] == PIN_STATES
    assert r["windows_sha256"] == PIN_WINDOWS_SHA256
    assert r["outcomes_sha256"] == PIN_OUTCOMES_SHA256


def test_every_primary_and_ablation_variant_is_replayed(replayed):
    from backend.rules.registry import ablation_rules, primary_rules
    want = {(r.rule_id, r.version) for r in primary_rules() + ablation_rules() if r.version <= 4}
    got = {(o["rule_id"], o["version"]) for o in replayed["outcomes"]}
    assert got == want and len(want) == 48
    # the gate's own window per profile; NOEV ablations still carry the gate-13 outcome
    assert {o["window_sessions"] for o in replayed["outcomes"]} == {1, 2, 3}
    # both branches exercised: events in the window and a clean window
    reasons = [o["gate"]["reasons"] for o in replayed["outcomes"] if o["gate"]["state"] == "failed"]
    assert reasons and all(any("high-impact event" in x for x in rs) for rs in reasons)


def test_stage5_pit_migration_does_not_move_the_digests(tmp_path):
    p = tmp_path / "migrated.db"
    eng = P._old_schema_db(p)
    EV.ensure_v1_pit_hardening(eng)
    eng.dispose()
    bh, live = _sources()
    out = RP.run(p, THROUGH, 60, bh_sessions=bh, live_sessions=live, max_version=4)
    assert out["windows_sha256"] == PIN_WINDOWS_SHA256 and out["outcomes_sha256"] == PIN_OUTCOMES_SHA256


def test_version5_gate13_is_the_v4_gate_on_the_same_windows(extract_db, replayed):
    """Version 5 (A17) keeps the event gate byte-identical: on the same 60
    sessions every v5 primary's gate-13 outcome equals the v4 primary of the
    same profile (same template decision time, same window), and the v5
    NOADX15 ablation equals its primary.  No pinned digest is moved."""
    bh, live = _sources()
    out = RP.run(extract_db, THROUGH, 60, bh_sessions=bh, live_sessions=live)
    v5 = [o for o in out["outcomes"] if o["version"] == 5]
    # + version 6 (A18, 2026-11-20): 6 more variants with the same event gate as v5
    v6 = [o for o in out["outcomes"] if o["version"] == 6]
    assert out["n_variants"] == 60 and len(v5) == 60 * 6 and len(v6) == 60 * 6
    v4 = {(o["session"], o["rule_id"]): o["gate"] for o in replayed["outcomes"] if o["version"] == 4}
    for o in v5 + v6:
        base = o["rule_id"].replace("_NOADX15", "")
        assert o["gate"] == v4[(o["session"], base)], (o["session"], o["rule_id"])


def test_decision_sessions_are_the_last_n_through_the_date():
    ss = [dt.date(2026, 11, d) for d in (9, 10, 11, 12, 13, 16, 17)]
    assert RP.decision_sessions(ss, dt.date(2026, 11, 13), 3) == ss[2:5]
    assert RP.decision_sessions(ss, dt.date(2026, 11, 8), 3) == []


def test_compare_stored_matches_mismatches_and_unreplayed(replayed):
    o = replayed["outcomes"][0]
    ok = {"id": 1, "session_date": o["session"], "rule_id": o["rule_id"], "version": o["version"],
          "decision_ts_ist": o["decision_ts"], "metrics_json": json.dumps({"event_risk": {
              "gate": "event_risk", "order": 13, "status_on_fail": "REJECTED_EVENT_RISK", **o["gate"]}})}
    flipped = dict(ok, id=2, metrics_json=json.dumps({"event_risk": {**o["gate"], "state": "unavailable"}}))
    stray = dict(ok, id=3, rule_id="IRON_CONDOR_V1_NOPE")
    cmp = RP.compare_stored([ok, flipped, stray], replayed["outcomes"])
    assert cmp["matched"] == 1
    assert [m["id"] for m in cmp["mismatched"]] == [2]
    assert [m["id"] for m in cmp["not_replayed"]] == [3]


def _cli_db(path: pathlib.Path, gate: dict, session: str, dts: str) -> None:
    """The extract's v1 tables plus the minimal session sources and one stored
    paper rule_evaluation row (BALANCED v4) carrying `gate` as its event_risk."""
    eng = P._old_schema_db(path)
    bh, live = _sources()
    with eng.begin() as c:
        c.execute(text("CREATE TABLE fo_bhavcopy_row (symbol TEXT, trade_date TEXT)"))
        c.execute(text("INSERT INTO fo_bhavcopy_row VALUES ('NIFTY', :d)"), [{"d": d.isoformat()} for d in bh])
        c.execute(text("CREATE TABLE chain_snapshot (symbol TEXT, ts_ist TEXT, status TEXT)"))
        c.execute(text("INSERT INTO chain_snapshot VALUES ('NIFTY', :t, 'ok')"),
                  [{"t": f"{d.isoformat()}T15:00:00+05:30"} for d in live])
        c.execute(text("CREATE TABLE rule_evaluation (id INTEGER PRIMARY KEY, rule_id TEXT, version INTEGER, "
                       "mode TEXT, session_date TEXT, decision_ts_ist TEXT, metrics_json TEXT)"))
        c.execute(text("INSERT INTO rule_evaluation VALUES (1, 'IRON_CONDOR_V1_BALANCED', 4, 'paper', :s, :t, :m)"),
                  {"s": session, "t": dts, "m": json.dumps({"event_risk": gate})})
    eng.dispose()


def test_cli_reads_the_paper_rows_and_exits_on_a_mismatch(tmp_path, replayed, capsys):
    o = next(x for x in replayed["outcomes"] if x["rule_id"] == "IRON_CONDOR_V1_BALANCED" and x["version"] == 4
             and x["session"] == "2026-11-13")
    good, bad = tmp_path / "good.db", tmp_path / "bad.db"
    _cli_db(good, o["gate"], o["session"], o["decision_ts"])
    _cli_db(bad, {**o["gate"], "reasons": ["something else"]}, o["session"], o["decision_ts"])
    before = _sha(good)
    assert RP.main(["--db", str(good), "--through", "2026-11-13", "--max-version", "4"]) == 0
    s = json.loads(capsys.readouterr().out)
    assert s["stored_rows"] == 1 and s["stored_matched"] == 1 and s["stored_mismatched"] == []
    assert s["windows_sha256"] == PIN_WINDOWS_SHA256 and s["outcomes_sha256"] == PIN_OUTCOMES_SHA256
    assert _sha(good) == before                            # opened mode=ro: nothing written
    assert RP.main(["--db", str(bad), "--through", "2026-11-13", "--max-version", "4"]) == 1
    s = json.loads(capsys.readouterr().out)
    assert [m["id"] for m in s["stored_mismatched"]] == [1]
    assert RP.main(["--db", str(tmp_path / "absent.db"), "--through", "2026-11-13"]) == 2
