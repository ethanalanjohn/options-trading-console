"""
scripts/rv_oos_eval.py — out-of-sample evaluation of the RV forecasters (step S4).

Usage (from the irondesk/ directory):
    python -m scripts.rv_oos_eval --db <sqlite> [--json out.json] [--register]

For every daily_ohlc date D, each forecaster in the rules toml
([forecasters.RV_EWMA], [forecasters.RV_HAR]) forecasts from bars < D only;
the realised target is the annualised close-to-close vol over the horizon.
Horizons: the fixed `eval_horizons` of [forecasters.IV_PREMIUM] and the V1
holding horizon (sessions from D through the time-exit session of the expiry
the V1 DTE rule selects from that day's bhavcopy listing).  Reports MAE /
RMSE / bias (vol points) and QLIKE (variance) by year of D, with a trailing
20-session close-to-close RV as a naive benchmark.

Read-only unless --register, which APPENDS one forecast_model_registry row per
forecaster (status OOS_EVALUATED) to the given DB — use a development copy.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys


def v1_horizon_fn(engine):
    from backend.rules import registry
    from backend.rules.evaluate import select_expiry
    from backend.rules.gate_inputs import holding_horizon_sessions
    from backend.rules.select import BhavcopyAdapter
    bh = BhavcopyAdapter(engine)
    sessions = bh.sessions()
    sset = set(sessions)
    tpl = registry.get_rule("IRON_CONDOR_V1_BALANCED", 1).template
    cache = {}

    def f(D: dt.date):
        if D not in sset:
            return None
        if D not in cache:
            ch = select_expiry(D, bh.listed_expiries(D), tpl.dte)
            cache[D] = holding_horizon_sessions(D, ch.expiry, sessions)[0] if ch.expiry else None
        return cache[D]
    return f, sessions


def main(argv=None, out=print) -> int:
    from backend.forecast.rv import evaluate_oos, forecasters_from_rules_toml, load_daily_bars
    from backend.history.store import make_engine
    from backend.rules.registry import load_model_config
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--json")
    ap.add_argument("--register", action="store_true")
    a = ap.parse_args(argv)
    engine = make_engine(a.db, read_only=not a.register)
    bars = load_daily_bars(engine)
    fcs = forecasters_from_rules_toml()
    cfg = load_model_config()["forecasters"]["IV_PREMIUM"]
    v1, sessions = v1_horizon_fn(engine)
    ohlc_dates = {b.date for b in bars}
    gaps = sorted(d for d in sessions if d not in ohlc_dates and bars[0].date <= d <= bars[-1].date)
    report = {"daily_bars": {"n": len(bars), "first": bars[0].date.isoformat(), "last": bars[-1].date.isoformat(),
                             "bhavcopy_sessions_missing_in_daily_ohlc": [d.isoformat() for d in gaps]},
              "evaluations": {}}
    for h in cfg["eval_horizons"]:
        report["evaluations"][f"h{h}"] = evaluate_oos(bars, fcs, horizon_for=lambda D, h=h: h, horizon_label=f"{h} sessions")
    report["evaluations"]["v1"] = evaluate_oos(bars, fcs, horizon_for=v1,
                                               horizon_label="V1 holding horizon (decision → time-exit session)")
    for k, ev in report["evaluations"].items():
        out(f"\n== horizon {ev['horizon']}: {ev['n_rows']} OOS rows (skipped {ev['skipped']}); "
            f"common sample {ev['n_common']}")
        out(f"{'year':>6} {'model':<22} {'n':>5} {'MAE':>7} {'RMSE':>7} {'bias':>7} {'QLIKE':>7}")
        for y, byk in ev["by_year"].items():
            for m, s in byk.items():
                if s["n"]:
                    out(f"{y:>6} {m:<22} {s['n']:>5} {s['mae_volpts']:>7.2f} {s['rmse_volpts']:>7.2f} "
                        f"{s['bias_volpts']:>7.2f} {s['qlike']:>7.4f}")
                else:
                    out(f"{y:>6} {m:<22} {0:>5}       —       —       —       —")
        for m, s in ev["overall"].items():
            if s["n"]:
                out(f"{'ALL':>6} {m:<22} {s['n']:>5} {s['mae_volpts']:>7.2f} {s['rmse_volpts']:>7.2f} "
                    f"{s['bias_volpts']:>7.2f} {s['qlike']:>7.4f}")
        for m, s in ev["overall_common_sample"].items():
            if s["n"]:
                out(f"{'COMMON':>6} {m:<22} {s['n']:>5} {s['mae_volpts']:>7.2f} {s['rmse_volpts']:>7.2f} "
                    f"{s['bias_volpts']:>7.2f} {s['qlike']:>7.4f}")
    if a.register:
        from sqlalchemy.orm import sessionmaker
        from backend.forecast.registry import ensure_tables, register_model
        ensure_tables(engine)
        auth_h = f"h{cfg['eval_horizons'][-1]}"
        with sessionmaker(bind=engine)() as db:
            for k, f in fcs.items():
                metrics = {hk: {"by_year": {str(y): v[k] for y, v in ev["by_year"].items()},
                                "overall": ev["overall"][k], "horizon": ev["horizon"]}
                           for hk, ev in report["evaluations"].items()}
                rows = [r for r in report["evaluations"][auth_h]["rows"] if r.get(k) is not None]
                metrics["authorisation"] = {"horizon": auth_h, "target_end_dates": sorted(r["target_end"] for r in rows)}
                last = max((r["target_end"] for r in rows), default=None)
                row = register_model(db, model_id=f.model_id, version=f.version, config_hash=f.hash,
                                     kind="point_forecast",
                                     target="annualised close-to-close realised vol over the holding horizon",
                                     config=f.cfg, status="OOS_EVALUATED", metrics=metrics,
                                     trained_until=dt.date.fromisoformat(last) if last else None,
                                     notes="expanding OOS evaluation by scripts/rv_oos_eval.py; each forecast fitted "
                                           "only on bars before its decision date")
                out(f"registered {f.model_id} v{f.version} #{f.hash[:12]} as registry row {row.id}")
            db.commit()
    if a.json:
        json.dump(report, open(a.json, "w"), indent=1, default=str)
    return 0


if __name__ == "__main__":
    sys.exit(main())
