"""
scripts/eventcal_gate13_replay.py — Stage 7 acceptance (b): replay gate 13
(event_risk) to show that no gate-13 decision changed.  READ-ONLY.

For the last N decision sessions (default 60) up to --through, it runs the
gate's own code path for every IRON_CONDOR_V1 primary and ablation variant
(every version):

    rules.events.calendar_from_db                     (the v1 tables)
    EventCalendar.window_input(T, sessions, 3)        (as LiveProvider builds it:
                                                       max event window 3, the
                                                       LiveProvider._session_list)
    rules.evaluate.evaluate_session(...).gate("event_risk")

It prints the calendar fingerprint, a sha256 over every window_input and a
sha256 over every gate-13 outcome.  It also compares every stored
rule_evaluation row of the chosen mode (default paper) inside the window with
the recomputed outcome (state, status, reasons, metrics).

--code-root runs the same procedure on another checkout's backend/ (for
example `git archive 901afa8`, the Stage-4 commit).  Two runs on the same DB
copy that print the same digests show that the code changes since then did not
change any gate-13 input or outcome.

    python -m scripts.eventcal_gate13_replay --db /path/copy.db --through 2026-11-13
    python scripts/eventcal_gate13_replay.py --db copy.db --code-root /tmp/stage4 --json

The DB is opened with mode=ro and nothing is written.  Exit status: 0 when every
stored row matches (or none exists), 1 on any mismatch, 2 on an error.
"""
from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterable, Optional, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent
MAX_EVENT_WINDOW = 3                                      # LiveProvider(max_event_window=3), the paper job's value
SYMBOL = "NIFTY"


def _jsonable(o: Any) -> Any:
    if dataclasses.is_dataclass(o) and not isinstance(o, type):
        return {f.name: _jsonable(getattr(o, f.name)) for f in dataclasses.fields(o)}
    if isinstance(o, dict):
        return {str(k): _jsonable(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_jsonable(v) for v in o]
    if isinstance(o, (dt.datetime, dt.date)):
        return o.isoformat()
    return o


def digest(obj: Any) -> str:
    return hashlib.sha256(json.dumps(_jsonable(obj), sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def session_list(bh_sessions: Iterable[dt.date], live_sessions: Iterable[dt.date], through: dt.date) -> list[dt.date]:
    """LiveProvider's own exchange-session rule (bhavcopy dates ∪ live-snapshot
    days ∪ feed.calendar trading days of complete years) through `through`."""
    from backend.rules.experiment import LiveProvider
    return LiveProvider._session_list(SimpleNamespace(bh_sessions=sorted(set(bh_sessions)),
                                                      live_sessions=sorted(set(live_sessions))), through)


def decision_sessions(sessions: Sequence[dt.date], through: dt.date, n: int = 60) -> list[dt.date]:
    past = [d for d in sorted(set(sessions)) if d <= through]
    return past[-n:]


def variants(max_version: Optional[int] = None) -> list:
    """Every V1 primary and ablation variant of every version (what the paper
    job runs), or of versions <= `max_version` (the pinned pre-v5 replay uses 4)."""
    from backend.rules.registry import ablation_rules, primary_rules
    return sorted((r for r in primary_rules() + ablation_rules() if max_version is None or r.version <= max_version),
                  key=lambda r: (r.version, r.rule_id))


def gate_dict(g) -> dict:
    return {"state": g.state, "status": g.status, "reasons": list(g.reasons),
            "metrics": _jsonable(list(g.metrics))}


def replay(cal, sessions_through: dict, days: Sequence[dt.date], rvs: Optional[list] = None) -> dict:
    """window_input + gate-13 outcome per (session, variant).  `sessions_through`
    maps each decision session to the session list the gate sees for it."""
    from backend.rules.evaluate import EvaluationInputs, evaluate_session
    from backend.rules.experiment import _decision_ts
    rvs = rvs if rvs is not None else variants()
    windows: dict = {}
    rows = []
    for d in days:
        ss = sessions_through[d]
        for rv in rvs:
            dts = _decision_ts(rv, d)
            key = (d, dts)
            if key not in windows:
                windows[key] = cal.window_input(dts, ss, MAX_EVENT_WINDOW)
            ev = windows[key]
            res = evaluate_session(rv, EvaluationInputs(session_date=d, decision_ts_ist=dts,
                                                        open_positions_this_variant=0, events=ev))
            rows.append({"session": d.isoformat(), "rule_id": rv.rule_id, "version": rv.version,
                         "window_sessions": rv.profile.event_window_sessions,
                         "decision_ts": dts.isoformat(), "gate": gate_dict(res.gate("event_risk"))})
    win = [{"session": d.isoformat(), "decision_ts": t.isoformat(), "window_input": _jsonable(w)}
           for (d, t), w in sorted(windows.items())]
    states: dict = {}
    for r in rows:
        states[r["gate"]["state"]] = states.get(r["gate"]["state"], 0) + 1
    return {"fingerprint": cal.fingerprint(), "n_sessions": len(days),
            "first_session": days[0].isoformat() if days else None,
            "last_session": days[-1].isoformat() if days else None,
            "n_variants": len(rvs), "n_outcomes": len(rows), "gate_states": states,
            "windows_sha256": digest(win), "outcomes_sha256": digest(rows),
            "windows": win, "outcomes": rows}


def compare_stored(stored: Iterable[dict], outcomes: Sequence[dict]) -> dict:
    """Stored rule_evaluation event_risk gate vs the recomputed one, keyed by
    (session, rule_id, version, decision_ts)."""
    by_key = {(o["session"], o["rule_id"], o["version"], o["decision_ts"]): o["gate"] for o in outcomes}
    matched, mismatched, missing = 0, [], []
    for s in stored:
        k = (s["session_date"], s["rule_id"], s["version"], s["decision_ts_ist"])
        g = by_key.get(k)
        if g is None:
            missing.append({"id": s["id"], "key": list(k)})
            continue
        st = json.loads(s["metrics_json"]).get("event_risk") or {}
        mine = {"state": st.get("state"), "status": st.get("status"), "reasons": st.get("reasons"),
                "metrics": st.get("metrics")}
        if json.loads(json.dumps(mine)) == json.loads(json.dumps(g)):
            matched += 1
        else:
            mismatched.append({"id": s["id"], "key": list(k), "stored": mine, "recomputed": g})
    return {"matched": matched, "mismatched": mismatched, "not_replayed": missing}


def run(db_path: Path, through: dt.date, n: int = 60, mode: str = "paper", *,
        bh_sessions: Optional[Sequence[dt.date]] = None, live_sessions: Optional[Sequence[dt.date]] = None,
        max_version: Optional[int] = None) -> dict:
    """The replay on one DB (opened read-only).  The session sources are the
    paper job's adapters (fo_bhavcopy_row, ok chain_snapshot days) unless
    given (an extract without those tables)."""
    from sqlalchemy import create_engine, inspect, text
    from sqlalchemy.orm import Session
    from backend.rules import events as EV
    from backend.rules.select import BhavcopyAdapter, LiveSnapshotAdapter
    eng = create_engine(f"sqlite:///file:{db_path}?mode=ro&uri=true")
    try:
        if bh_sessions is None or live_sessions is None:
            bh = BhavcopyAdapter(eng, SYMBOL)
            bh_s = bh.sessions()
            live_s = LiveSnapshotAdapter(eng, SYMBOL, window_min=15, exchange_listing=bh if bh_s else None).sessions()
        else:
            bh_s, live_s = list(bh_sessions), list(live_sessions)
        everything = session_list(bh_s, live_s, through + dt.timedelta(days=60))
        days = decision_sessions(everything, through, n)
        through_map = {d: session_list(bh_s, live_s, d + dt.timedelta(days=60)) for d in days}
        with Session(eng) as s:
            cal = EV.calendar_from_db(s)
            out = replay(cal, through_map, days, variants(max_version))
            stored = [] if not inspect(eng).has_table("rule_evaluation") else [dict(r) for r in s.execute(text(
                "SELECT id, rule_id, version, session_date, decision_ts_ist, metrics_json FROM rule_evaluation "
                "WHERE mode = :m AND session_date >= :a AND session_date <= :b ORDER BY id"),
                {"m": mode, "a": days[0].isoformat(), "b": days[-1].isoformat()}).mappings()]
        out["stored_mode"] = mode
        out["stored_rows"] = len(stored)
        out["stored_vs_recomputed"] = compare_stored(stored, out["outcomes"])
        return out
    finally:
        eng.dispose()


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--db", required=True, type=Path, help="SQLite DB (opened read-only)")
    ap.add_argument("--through", required=True, type=dt.date.fromisoformat, help="last decision session (ISO)")
    ap.add_argument("--n", type=int, default=60, help="number of decision sessions (default 60)")
    ap.add_argument("--mode", default="paper", help="stored rule_evaluation mode to compare (default paper)")
    ap.add_argument("--code-root", type=Path, default=None,
                    help="import backend/ from this checkout instead of this repo (e.g. a git archive)")
    ap.add_argument("--max-version", type=int, default=None,
                    help="replay only rule versions <= N (the digests pinned before version 5 use 4)")
    ap.add_argument("--json", action="store_true", help="print the full report (windows and outcomes)")
    a = ap.parse_args(argv)
    root = (a.code_root or REPO_ROOT).resolve()
    sys.path.insert(0, str(root))
    try:
        out = run(a.db.resolve(), a.through, a.n, a.mode, max_version=a.max_version)
    except Exception as exc:                               # noqa: BLE001
        print(f"error: {exc}", file=sys.stderr)
        return 2
    out["code_root"] = str(root)
    cmp = out["stored_vs_recomputed"]
    if a.json:
        print(json.dumps(_jsonable(out), indent=1, sort_keys=True))
    else:
        summary = {k: out[k] for k in ("code_root", "fingerprint", "n_sessions", "first_session", "last_session",
                                       "n_variants", "n_outcomes", "gate_states", "windows_sha256",
                                       "outcomes_sha256", "stored_mode", "stored_rows")}
        summary["stored_matched"] = cmp["matched"]
        summary["stored_mismatched"] = cmp["mismatched"]
        summary["stored_not_replayed"] = cmp["not_replayed"]
        print(json.dumps(_jsonable(summary), indent=1, sort_keys=True))
    return 1 if cmp["mismatched"] else 0


if __name__ == "__main__":
    sys.exit(main())
