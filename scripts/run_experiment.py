"""
scripts/run_experiment.py — run one IRON_CONDOR_V1 experiment and print its
funnel and performance summary (step S5).

    python -m scripts.run_experiment --db PATH --tier daily|live --from YYYY-MM-DD --to YYYY-MM-DD
                                     [--rules RULE_ID[@N] ...] [--equity N] [--equity-source TEXT] [--json OUT]
                                     [--export-dir DIR]

Every run writes a NEW experiment (uuid) into the given DB: experiment_run,
experiment_session, rule_evaluation (mode 'backtest'), shadow_ledger /
shadow_position / shadow_mark.  Nothing is overwritten and no order is placed.
Starting equity must come from --equity or the rules toml
[experiment].starting_equity_inr; config.toml [risk].capital is never used
silently.  --rules defaults to every primary and ablation of the LATEST rule
version (one template per run); name RULE_ID@1 to run version 1 (10:00).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import sys
from pathlib import Path


def _fmt(v, nd=2):
    if v is None:
        return "—"
    if isinstance(v, float):
        return f"{v:,.{nd}f}"
    return str(v)


def print_funnel(fu: dict) -> None:
    print(f"\nREJECTION FUNNEL  [{fu['data_tier']} / {fu['result_label'] or 'no label'}]  {fu['date_from']}..{fu['date_to']}")
    print(f"  ({fu['stage_order']})")
    vs = fu["variants"]
    names = [v["variant"].replace("IRON_CONDOR_V1_", "").replace("@v1", "") for v in vs]
    stages = [s["stage"] for s in vs[0]["stages"]]
    w = max(len(s) for s in stages)
    print("  " + " " * w + " | " + " | ".join(f"{n[:22]:>22}" for n in names[:6]))
    for i, st in enumerate(stages):
        print("  " + f"{st:<{w}}" + " | " + " | ".join(f"{v['stages'][i]['count']:>22}" for v in vs[:6]))
    if len(vs) > 6:
        print("  " + " " * w + " | " + " | ".join(f"{n[:22]:>22}" for n in names[6:]))
        for i, st in enumerate(stages):
            print("  " + f"{st:<{w}}" + " | " + " | ".join(f"{v['stages'][i]['count']:>22}" for v in vs[6:]))
    print("\n  status counts (first failing gate decides):")
    for v in vs:
        print(f"    {v['variant']:<48} {v['status_counts']}")
    print("\n  per-gate state counts (every gate is recorded, also after the first failure):")
    for v in vs:
        if v["variant"].endswith(("BALANCED@v1", "BALANCED_NOFORECAST_NOADX15@v1")):
            print(f"    {v['variant']}:")
            for g, c in v["gate_state_counts"].items():
                print(f"      {g:<20} {c}")


def print_performance(pf: dict, sel: dict, fr: dict) -> None:
    print(f"\nPERFORMANCE  [{pf['data_tier']} / {pf['result_label'] or 'no label'}]  min sample {pf['min_trades']} trades")
    hdr = ("variant", "trades", "entries", "approved", "net exp ₹", "tot ret", "PF", "win", "Sharpe", "maxDD", "evidence")
    print("  " + f"{hdr[0]:<44} {hdr[1]:>6} {hdr[2]:>7} {hdr[3]:>8} {hdr[4]:>11} {hdr[5]:>8} {hdr[6]:>6} {hdr[7]:>6} "
                 f"{hdr[8]:>7} {hdr[9]:>7}  {hdr[10]}")
    fmap = {v["variant"]: v for v in fr["variants"]}
    for v in pf["variants"]:
        f = fmap[v["variant"]]
        print("  " + f"{v['variant']:<44} {v['completed_trades']:>6} {f['entries']:>7} {f['approved']:>8} "
                     f"{_fmt(v['net_expectancy_inr']):>11} {_fmt(v['total_return'], 4):>8} {_fmt(v['profit_factor']):>6} "
                     f"{_fmt(v['win_rate'], 3):>6} {_fmt(v['sharpe']):>7} {_fmt(v['max_drawdown'], 4):>7}  {v['evidence']}")
    print(f"  PBO: {pf['pbo'].get('pbo', pf['pbo'].get('reason'))}")
    dsr = {v["variant"]: v["deflated_sharpe"] for v in pf["variants"]}
    reasons = {(d.get("reason") if not d.get("computed") else "computed") for d in dsr.values()}
    print(f"  Deflated Sharpe: {sorted(reasons)}")
    print("\nSELECTION (advisory; promoted = False)")
    for k in ("best_risk_adjusted", "capital_preservation", "most_active", "overall"):
        print(f"  {k:<22} {sel[k]}")
    print(f"  insufficient_evidence  {len(sel['insufficient_evidence'])} variant(s)")
    for r in sel["reasons"]:
        print(f"  reason: {r}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", required=True)
    ap.add_argument("--tier", required=True, choices=["daily", "live"])
    ap.add_argument("--from", dest="date_from", required=True, type=dt.date.fromisoformat)
    ap.add_argument("--to", dest="date_to", required=True, type=dt.date.fromisoformat)
    ap.add_argument("--rules", nargs="*", default=None)
    ap.add_argument("--equity", type=float, default=None)
    ap.add_argument("--equity-source", default=None,
                    help="recorded on experiment_run.equity_source (default 'CLI --equity')")
    ap.add_argument("--json", default=None, help="write the full report JSON here")
    ap.add_argument("--export-dir", default=None, help="write CSV (and XLSX) exports here")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.WARNING)

    from backend.history.store import make_engine
    from backend.rules import reports as R
    from backend.rules.experiment import run_experiment

    if not Path(a.db).exists():
        print(f"no such DB: {a.db}", file=sys.stderr)
        return 2
    eng = make_engine(a.db, read_only=False)
    eid = run_experiment(eng, tier=a.tier, date_from=a.date_from, date_to=a.date_to, rules=a.rules,
                         equity=a.equity, equity_source=(a.equity_source or "CLI --equity") if a.equity is not None else None,
                         progress=print)
    exp = R.experiment(eng, eid)
    s = exp["summary"]
    print(f"\nEXPERIMENT {eid}  status {exp['status']}  tier {exp['tier']} ({exp['data_tier']}, "
          f"{exp['result_label'] or 'no label'})  {exp['date_from']}..{exp['date_to']}")
    print(f"  code {exp['code_git_sha']}  costs {exp['cost_schedule_version']}")
    print(f"  equity ₹{exp['starting_equity_inr']:,.2f} [{exp['equity_source']}]")
    print(f"  sessions {s['sessions']} (with data {s['sessions_with_data']}, missing {len(s['sessions_missing_data'])})"
          f"; entry refusals {len(s['entry_refusals'])}; unresolved {len(s['unresolved_positions'])}; "
          f"elapsed {s['elapsed_s']} s")
    for m in s["sessions_missing_data"][:20]:
        print(f"    missing: {m['date']}  {m['reason']}")
    if len(s["sessions_missing_data"]) > 20:
        print(f"    … {len(s['sessions_missing_data']) - 20} more")
    print(f"  data sources: {json.dumps(exp['data_sources'], default=str)}")
    print(f"  forecasters: {json.dumps(exp['forecaster_versions'], default=str)}")
    fu, fr, pf = R.funnel(eng, eid), R.frequency(eng, eid), R.performance(eng, eid)
    sel = R.selection(eng, eid, pf)
    print_funnel(fu)
    print("\nFREQUENCY")
    for v in fr["variants"]:
        print(f"  {v['variant']:<48} sessions {v['sessions']} evals {v['evaluations']} entries {v['entries']} "
              f"trades {v['completed_trades']} %sess {_fmt(v['pct_sessions_with_entries'])} avg/mo "
              f"{_fmt(v['avg_trades_per_month'])} active months {v['active_months']} longest gap "
              f"{v['longest_gap_sessions_without_entry']} already-open {v['rejections_already_open']}")
    print_performance(pf, sel, fr)
    if a.json:
        Path(a.json).write_text(json.dumps({"experiment": exp, "funnel": fu, "frequency": fr, "performance": pf,
                                            "selection": sel, "monthly": R.monthly(eng, eid)},
                                           indent=1, default=str))
        print(f"\nreport JSON: {a.json}")
    if a.export_dir:
        d = Path(a.export_dir)
        d.mkdir(parents=True, exist_ok=True)
        for k in ("performance", "frequency", "funnel", "trades"):
            (d / f"{eid}_{k}.csv").write_text(R.export_csv(eng, eid, k))
        x = R.export_xlsx(eng, eid)
        if x is not None:
            (d / f"{eid}.xlsx").write_bytes(x)
        print(f"exports: {d}")
    print(f"\nexperiment_id {eid}")
    return 0 if exp["status"] == "completed" else 1


if __name__ == "__main__":
    sys.exit(main())
