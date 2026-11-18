"""
scripts/label_stress_episodes.py — the A6 stress-event label on stored history
(S7 data preparation only: NO model is built, fitted, calibrated or registered).

Usage (from the irondesk/ directory):
    python -m scripts.label_stress_episodes --db <sqlite> [--through YYYY-MM-DD] [--out-dir data/research]
                                            [--rule-version N] [--json out.json]

Reads (read-only) fo_bhavcopy_row trade dates, daily_ohlc NIFTY closes and
india_vix_daily closes; takes the A6 parameters from the rule version's
template [stress_event] block (default: S7_RULE_VERSION, 4) and checks the
A6 approval record (definitions/approvals.toml).  Writes two NEW dated CSV
files (never overwrites: a file that exists is refused):

  <out-dir>/stress_labels_A6_<through>.csv     one row per DECISION session t (Muhurat
        special sessions stay in the series but get no row): closes,
        r_t, sigma, |r|/sigma, the next-H-session VIX rise / move z, legs, label
  <out-dir>/stress_episodes_A6_<through>.csv   trigger sessions clustered into episodes

and prints the episode list, counts per year and a sensitivity table for the
readings the A6 text leaves open (forecast/stress_labels.py, R-a / R-b).
"""
from __future__ import annotations

import argparse
import collections
import csv
import datetime as dt
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _f(x, nd=6):
    return "" if x is None else (f"{x:.{nd}f}" if isinstance(x, float) else str(x))


def _b(x):
    return "" if x is None else ("1" if x else "0")


def run(engine, *, through=None, rule_version=None):
    from backend.forecast import stress_labels as SL
    from backend.rules import approvals as AP
    from backend.rules import registry
    if rule_version is None:
        # the S7 stress labels are frozen on S7_RULE_VERSION (4), not on the paper version
        from backend.forecast.s7_contracts import S7_RULE_VERSION
        rule_version = S7_RULE_VERSION
    rv = registry.primary_rules(rule_version)[0]
    se = rv.template.stress_event
    a6 = next(a for a in rv.assumptions if a.id == "A6")
    approval = AP.approval_info(a6, se)
    p = SL.StressParams.from_definition(se)
    sessions, nifty, vix, notes = SL.load_history(engine, through=through)
    skip = SL.MUHURAT_SESSIONS.keys()       # in the series, but no 15:00 decision: no label row
    rows = SL.label_series(sessions, nifty, vix, p, non_decision=skip)
    trig = SL.trigger_sessions(sessions, nifty, vix, p)
    eps = SL.episodes(trig, p.horizon_sessions)
    sens = {}
    for name, kw in (("primary (R-a decision close, R-b session before)", {}),
                     ("R-a: any VIX close-to-close rise inside [t, t+H]", {"vix_base": SL.VIX_BASE_ANY_IN_WINDOW}),
                     ("R-b: sigma ending at the decision session t", {"sigma_end": SL.SIGMA_END_DECISION}),
                     ("both alternatives", {"vix_base": SL.VIX_BASE_ANY_IN_WINDOW, "sigma_end": SL.SIGMA_END_DECISION})):
        rr = SL.label_series(sessions, nifty, vix, SL.StressParams.from_definition(se, **kw), non_decision=skip)
        sens[name] = {"label_1": sum(1 for r in rr if r.label is True), "label_0": sum(1 for r in rr if r.label is False),
                      "label_unknown": sum(1 for r in rr if r.label is None)}
    return dict(rule_version=rule_version, rule_id=rv.rule_id, params=p, approval=approval, notes=notes,
                rows=rows, triggers=trig, episodes=eps, sensitivity=sens, stress_event_text=se.text,
                a6_decision=a6.decision)


def write_csvs(res, out_dir: Path) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    tag = res["notes"]["through"]
    lab_p = out_dir / f"stress_labels_A6_{tag}.csv"
    ep_p = out_dir / f"stress_episodes_A6_{tag}.csv"
    for p_ in (lab_p, ep_p):
        if p_.exists():
            raise SystemExit(f"refusing to overwrite {p_} (dated output already exists)")
    H = res["params"].horizon_sessions
    with open(lab_p, "x", newline="") as fh:
        # label(t) uses data through t+H: a LABEL, never a feature (docs/STRESS_EPISODES.md)
        w = csv.writer(fh)
        w.writerow(["session", "nifty_close", "vix_close", "ret_log", "sigma_prev20", "move_z",
                    f"vix_max_rise_next{H}", f"max_move_z_next{H}", "vix_leg", "move_leg", "label", "window_end"])
        for r in res["rows"]:
            w.writerow([r.session.isoformat(), _f(r.nifty_close, 2), _f(r.vix_close, 4), _f(r.ret), _f(r.sigma_prev),
                        _f(r.move_z, 3), _f(r.vix_max_rise_next, 4), _f(r.max_move_z_next, 3), _b(r.vix_leg),
                        _b(r.move_leg), _b(r.label), r.window_end.isoformat() if r.window_end else ""])
    with open(ep_p, "x", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["episode", "start", "end", "trigger_sessions", "trigger", "max_vix_rise", "max_move_z",
                    "max_abs_log_move"])
        for k, e in enumerate(res["episodes"], 1):
            w.writerow([k, e.start.isoformat(), e.end.isoformat(), " ".join(s.isoformat() for s in e.sessions),
                        e.trigger, _f(e.max_vix_rise, 4), _f(e.max_move_z, 2), _f(e.max_abs_move, 4)])
    return lab_p, ep_p


def report(res, out=print):
    p, n = res["params"], res["notes"]
    out(f"A6 stress label — rule {res['rule_id']} v{res['rule_version']} template stress_event: H={p.horizon_sessions}, "
        f"VIX rise >= {p.vix_rise_frac:.0%}, |r| >= {p.sigma_multiple} x sigma({p.sigma_lookback}), combine {p.combine}")
    out(f"A6 approval: {res['approval']['approval_status']} ({res['approval'].get('by', '-')}, "
        f"{res['approval'].get('date', '-')}); hashed status in the rule: {res['approval']['hashed_status']}")
    out(f"history: {n['sessions']} sessions {n['first_session']} .. {n['through']}; "
        f"no VIX close on {len(n['sessions_without_vix_close'])}, no NIFTY close on "
        f"{len(n['sessions_without_nifty_close'])}; excluded after 'through': {n['excluded_after_through']}")
    out(f"non-decision sessions (in the series, no label row): "
        f"{', '.join(f'{d} {why}' for d, why in n['non_decision_sessions'].items()) or 'none'}")
    rows = res["rows"]
    lab = collections.Counter("1" if r.label else ("0" if r.label is False else "?") for r in rows)
    out(f"labels: 1 = {lab['1']}, 0 = {lab['0']}, unknown = {lab['?']}  (base rate "
        f"{lab['1'] / max(1, lab['1'] + lab['0']):.2%} of known)")
    out(f"trigger sessions: {len(res['triggers'])} "
        f"(VIX {sum(1 for t in res['triggers'] if 'VIX' in t['triggers'])}, "
        f"MOVE {sum(1 for t in res['triggers'] if 'MOVE' in t['triggers'])}); episodes: {len(res['episodes'])}")
    out(f"{'#':>3} {'start':10} {'end':10} {'n':>2} {'trigger':9} {'max VIX rise':>12} {'max |r|/σ':>9} {'max |r|':>8}")
    for k, e in enumerate(res["episodes"], 1):
        out(f"{k:>3} {e.start} {e.end} {len(e.sessions):>2} {e.trigger:9} "
            f"{(f'{e.max_vix_rise:+.1%}' if e.max_vix_rise is not None else '-'):>12} "
            f"{(f'{e.max_move_z:.2f}' if e.max_move_z is not None else '-'):>9} "
            f"{(f'{e.max_abs_move:.2%}' if e.max_abs_move is not None else '-'):>8}")
    per_year = collections.Counter(e.start.year for e in res["episodes"])
    lab_year = collections.Counter(r.session.year for r in rows if r.label)
    out("per year: " + ", ".join(f"{y}: {per_year.get(y, 0)} episodes / {lab_year.get(y, 0)} label-1 sessions"
                                 for y in sorted({r.session.year for r in rows})))
    out("sensitivity (readings the A6 text leaves open):")
    for k, v in res["sensitivity"].items():
        out(f"   {k}: label 1 = {v['label_1']}, 0 = {v['label_0']}, unknown = {v['label_unknown']}")


def main(argv=None, out=print) -> int:
    from backend.history.store import make_engine
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--through")
    ap.add_argument("--rule-version", type=int)
    ap.add_argument("--out-dir", default=str(ROOT / "data" / "research"))
    ap.add_argument("--json")
    ap.add_argument("--no-write", action="store_true")
    a = ap.parse_args(argv)
    engine = make_engine(a.db, read_only=True)
    res = run(engine, through=dt.date.fromisoformat(a.through) if a.through else None, rule_version=a.rule_version)
    report(res, out)
    if not a.no_write:
        lab_p, ep_p = write_csvs(res, Path(a.out_dir))
        out(f"wrote {lab_p}\nwrote {ep_p}")
    if a.json:
        if os.path.exists(a.json):
            raise SystemExit(f"refusing to overwrite {a.json}")
        with open(a.json, "x") as fh:
            json.dump({"notes": res["notes"], "approval": res["approval"], "sensitivity": res["sensitivity"],
                       "episodes": [{"start": e.start.isoformat(), "end": e.end.isoformat(), "trigger": e.trigger,
                                     "sessions": [s.isoformat() for s in e.sessions], "max_vix_rise": e.max_vix_rise,
                                     "max_move_z": e.max_move_z, "max_abs_move": e.max_abs_move}
                                    for e in res["episodes"]]}, fh, indent=1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
