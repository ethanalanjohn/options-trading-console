"""
scripts/validation_report.py — S8: print the quant/validation.py report of one
stored experiment, READ-ONLY (the database is opened with SQLite mode=ro, so
the script cannot write even by accident).

    python -m scripts.validation_report --db PATH --eid EXPERIMENT_ID [--json OUT.json]
                                        [--B N] [--first-train N] [--test-sessions N] [--embargo N]

Every number is printed with its CI or its insufficient / not-computed label;
there is no flag to hide a verdict.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def _fmt_stat(s: dict, nd: int = 2) -> str:
    if not isinstance(s, dict) or "verdict" not in s:
        return str(s)
    v = s.get("value")
    if v is None:
        return f"— [{s['verdict']}]"
    ci = (f" CI95 [{s['ci_lo']:,.{nd}f}, {s['ci_hi']:,.{nd}f}]"
          if s.get("ci_lo") is not None and s.get("ci_hi") is not None else "")
    return f"{v:,.{nd}f}{ci} (n={s['n']}) [{s['verdict']}]"


def print_report(rep: dict) -> None:
    print(f"S8 VALIDATION  experiment {rep['experiment_id']}  "
          f"[{rep['data_tier']} / {rep.get('result_label') or 'no label'}]  "
          f"{rep['date_from']}..{rep['date_to']}  status {rep['status']}")
    print(f"  {rep['tier_note']}")
    print(f"  parameters: {rep['parameters']}")
    print(f"\n  PBO: {_fmt_stat(rep['pbo'], 4)}")
    for v in rep["variants"]:
        print(f"\n  {v['variant']}  ({v['kind']})  completed trades: {v['completed_trades']}")
        print(f"    evidence         {v['evidence']}")
        print(f"    expectancy ₹     {_fmt_stat(v['expectancy_inr'])}")
        print(f"    sharpe/trade     {_fmt_stat(v['sharpe_per_trade'], 4)}")
        print(f"    win rate         {_fmt_stat(v['win_rate'], 4)}")
        print(f"    deflated sharpe  {_fmt_stat(v['deflated_sharpe'], 4)}")
        wf = v["walk_forward"]
        sch = wf["scheme"]
        print(f"    walk-forward     folds: {len(wf['folds'])}, trades: {sch['n_trades']}, "
              f"never tested OOS: {sch['n_never_tested']}")
        for f in wf["folds"]:
            print(f"      fold {f['fold']}  {f['test_start']}..{f['test_end']}  "
                  f"train {f['n_train']}  test {f['n_test']}  "
                  f"mean ₹ {_fmt_stat(f['mean_net_inr'])}")
        po = wf["pooled_oos"]
        print(f"      pooled OOS (n={po['n']})  mean ₹ {_fmt_stat(po['mean_net_inr'])}  "
              f"sharpe/trade {_fmt_stat(po['sharpe_per_trade'], 4)}")
        print(f"      {po['evidence'] if po['evidence'] != 'ok' else 'pooled evidence: ok'}")
        for family in ("vix_terciles", "stored_regime"):
            print(f"    {family}:")
            for name, b in v["regimes"][family].items():
                print(f"      {name:<36} n={b['n']:<3} mean ₹ {_fmt_stat(b['mean_net_inr'])}")
    print(f"\n  OVERALL: {rep['overall_evidence']}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="S8 validation report (read-only)")
    ap.add_argument("--db", required=True, help="path to the SQLite database (opened read-only)")
    ap.add_argument("--eid", required=True, help="experiment_id")
    ap.add_argument("--json", help="also write the full report as JSON to this path ('-' for stdout)")
    ap.add_argument("--B", type=int, default=None, help="bootstrap resamples (default 10000)")
    ap.add_argument("--first-train", type=int, default=None)
    ap.add_argument("--test-sessions", type=int, default=None)
    ap.add_argument("--embargo", type=int, default=None)
    args = ap.parse_args(argv)

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from sqlalchemy import create_engine

    from backend.quant.validation import to_jsonable, validate_experiment

    db = Path(args.db).resolve()
    if not db.exists():
        print(f"database not found: {db}", file=sys.stderr)
        return 2
    eng = create_engine(f"sqlite:///file:{db}?mode=ro&uri=true")
    kw = {}
    if args.B is not None:
        kw["B"] = args.B
    if args.first_train is not None:
        kw["first_train_sessions"] = args.first_train
    if args.test_sessions is not None:
        kw["test_sessions"] = args.test_sessions
    if args.embargo is not None:
        kw["embargo_sessions"] = args.embargo
    rep = to_jsonable(validate_experiment(eng, args.eid, **kw))
    print_report(rep)
    if args.json:
        payload = json.dumps(rep, indent=2, ensure_ascii=False)
        if args.json == "-":
            print(payload)
        else:
            Path(args.json).write_text(payload, encoding="utf-8")
            print(f"\nJSON written to {args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
