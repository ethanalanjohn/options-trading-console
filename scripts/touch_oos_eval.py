"""
scripts/touch_oos_eval.py — purged, embargoed walk-forward OOS evaluation of
SHORT_STRIKE_TOUCH_V1 (docs/S7_PREREGISTRATION.md §2; forecast/touch.py).

Usage (from the irondesk/ directory):
    python -m scripts.touch_oos_eval --db <sqlite> [--json out.json] [--register] [--registry-db <sqlite>]
                                     [--predict YYYY-MM-DD --spot S --short-put K --short-call K --expiry YYYY-MM-DD
                                      [--decision-time HH:MM:SS]]

Reads the structure sample cache (`s7_structure_sample`, built by
scripts/s7_structure_sample.py; built on the fly when absent, slowly), fits
the recalibration layer fold by fold (nested λ), scores the pooled OOS rows
against every pre-registered criterion and prints the table and the status.
Read-only unless --register, which APPENDS one forecast_model_registry row
(status CALIBRATED or REJECTED from the criteria, config carrying the frozen
pre-registration sha256) to --registry-db (default: --db).  The registry write
uses a plain SQLite engine (no journal-mode change).

--predict reports the model's probability for a candidate decision (spot,
short strikes, expiry at the template decision time on that session), fitted
on the samples whose label windows ended before index(D) − 13, with the
authorisation state read from the registry of --registry-db / --db.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
import time


def _writable_engine(path: str):
    from pathlib import Path
    from sqlalchemy import create_engine
    p = Path(path).resolve()
    if not p.exists():
        raise FileNotFoundError(p)
    return create_engine(f"sqlite:///{p}", connect_args={"check_same_thread": False, "timeout": 60})


def _sessions_through(data, expiry: dt.date) -> list[dt.date]:
    """Stored series ∪ feed.calendar trading days through the expiry (the
    LiveProvider convention for a decision whose expiry lies in the future)."""
    from backend.feed.calendar import is_trading_day
    ss = set(data.sessions())
    d = max(ss) + dt.timedelta(days=1) if ss else expiry
    while d <= expiry:
        if is_trading_day(d):
            ss.add(d)
        d += dt.timedelta(days=1)
    return sorted(ss)


def predict_candidate(model, data, *, session: dt.date, spot: float, short_put: float, short_call: float, expiry: dt.date,
                      decision_time: str | None, registry_db=None) -> dict:
    from backend.forecast import registry as FR
    from backend.forecast.s7_contracts import authorise_calibrated
    from backend.forecast.s7_data import time_exit_session
    from backend.forecast.touch import trading_tau
    from backend.rules.gate_inputs import holding_horizon_sessions
    tpl = model.rv.template
    h, m, s = (int(x) for x in (decision_time or tpl.entry.decision_time).split(":"))
    import pytz
    dts = pytz.timezone("Asia/Kolkata").localize(dt.datetime.combine(session, dt.time(h, m, s)))
    sessions = _sessions_through(data, expiry)
    E, esrc = time_exit_session(expiry, sessions)
    out = {"session": session.isoformat(), "decision_ts": dts.isoformat(), "expiry": expiry.isoformat(),
           "time_exit_session": E.isoformat() if E else None, "time_exit_source": esrc, "spot": spot,
           "short_put": short_put, "short_call": short_call}
    if E is None:
        out["result"] = {"value": None, "reason": esrc}
        return out
    hs, hdesc = holding_horizon_sessions(session, expiry, sessions)
    fc = model.sigma_forecast(data, session, hs) if hs else None
    out["rv_har"] = {"h": hs, "desc": hdesc, "available": bool(fc and fc.available),
                     "vol_ann": fc.vol_ann if fc and fc.available else None, "reason": fc.reason if fc else "no horizon",
                     "trained_until": fc.trained_until.isoformat() if fc and fc.trained_until else None, "model_ref": fc.model_ref if fc else None}
    sigma = fc.vol_ann if fc and fc.available else None
    fv = model.features.build(data, dts, session, sigma_fc=sigma)
    out["features"] = {"features_through": fv.features_through.isoformat() if fv.features_through else None,
                       "values": fv.values, "missing": fv.missing}
    tau, tdet = trading_tau(dts, E, sessions)
    out["tau"] = {"years": tau, **{k: (v.isoformat() if isinstance(v, dt.date) else v) for k, v in tdet.items()}}
    try:
        art = model.fit(data, session)
        out["artefact"] = art.to_dict()
    except ValueError as exc:
        art = None
        out["artefact"] = {"error": str(exc)}
    auth = None
    if registry_db is not None:
        from sqlalchemy.orm import sessionmaker
        with sessionmaker(bind=registry_db)() as db:
            row = FR.latest(db, model.model_id, model.version, model.config_hash(data))
            auth = authorise_calibrated(row, session)
            out["authorisation"] = {"authorised": auth.authorised, "reason": auth.reason, "n_oos_before": auth.n_oos_before,
                                    "registry_id": auth.registry_id, "status": row.status if row else None}
    res = model.predict(art, fv, dts, spot=spot, short_put=short_put, short_call=short_call, sigma_fc=sigma, tau=tau,
                        time_exit_session=E, sessions=sessions, authorisation=auth)
    out["result"] = res.to_dict()
    return out


def main(argv=None, out=print) -> int:
    from backend.forecast.s7_contracts import ResearchData, register_report
    from backend.forecast.touch import TARGET, TouchModel, criteria_table
    from backend.history.store import make_engine
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--json")
    ap.add_argument("--register", action="store_true")
    ap.add_argument("--registry-db", default=None, help="where the registry row is appended / read (default: --db)")
    ap.add_argument("--no-eval", action="store_true", help="skip the walk-forward (with --predict only)")
    ap.add_argument("--predict", default=None, help="decision session YYYY-MM-DD for a candidate probability")
    ap.add_argument("--spot", type=float)
    ap.add_argument("--short-put", type=float)
    ap.add_argument("--short-call", type=float)
    ap.add_argument("--expiry", default=None)
    ap.add_argument("--decision-time", default=None)
    a = ap.parse_args(argv)
    t0 = time.time()
    data = ResearchData(make_engine(a.db, read_only=True))
    model = TouchModel()
    report_json: dict = {"db": a.db, "model": f"{model.model_id}@v{model.version}", "config_hash": model.config_hash(data)}
    rep = None
    if not a.no_eval:
        ds = model.prepare(data)
        out(f"dataset: {json.dumps(ds.summary(), default=str)}")
        rep = model.oos_evaluate(data)
        ov = rep.overall
        out(f"\n== {model.model_id} v{model.version} #{rep.config_hash[:12]}: {len(rep.rows)} OOS rows over "
            f"{ov.get('n_folds')} folds ({time.time() - t0:.0f}s)")
        out(f"{'fold':>4} {'test':<23} {'n_tr':>5} {'n_te':>5} {'purged':>6} {'clim':>6} {'obs':>6} {'λ':>6} "
            f"{'brier':>7} {'base':>7} {'logloss':>8}")
        for f in rep.folds:
            if "skipped" in f:
                out(f"{f['k']:>4} skipped: {f['skipped']}")
                continue
            out(f"{f['k']:>4} {f['test_first']}..{f['test_last'][5:]} {f['n_train']:>5} {f['n_test']:>5} {f['n_purged']:>6} "
                f"{f['climatology']:>6.3f} {f['test_touch_rate']:>6.3f} {f['lambda']:>6g} {f['brier']:>7.4f} {f['brier_base']:>7.4f} "
                f"{f['log_loss']:>8.4f}")
        out(f"\npooled: n {ov['n']}  base rate {ov['base_rate']:.4f}  brier {ov['brier']:.4f}  log loss {ov['log_loss']:.4f}  "
            f"BSS {ov['bss']:.4f}  LL skill {ov['log_loss_skill']:.4f}  ECE {ov['ece']:.4f}  MCE {ov['mce']:.4f}")
        b = ov["base_model"]
        out(f"base model (informational): brier {b['brier']:.4f}  BSS {b['bss']:.4f}  LL skill {b['log_loss_skill']:.4f}  "
            f"ECE {b['ece']:.4f}")
        out("reliability (equal-count bins): " + "; ".join(f"[{x['lo']:.2f},{x['hi']:.2f}] n{x['n']} p̄{x['mean_p']:.3f} obs{x['obs_freq']:.3f}"
                                                            for x in ov["reliability"]))
        out("\n" + criteria_table(rep))
        report_json.update({"status": rep.status, "config": rep.config, "metrics": rep.registry_metrics(),
                            "seconds": round(time.time() - t0, 1)})
        if a.register:
            from sqlalchemy.orm import sessionmaker
            from backend.forecast.registry import ensure_tables
            eng = _writable_engine(a.registry_db or a.db)
            ensure_tables(eng)
            with sessionmaker(bind=eng)() as db:
                row = register_report(db, rep, kind="probability", target=TARGET,
                                      notes="purged + embargoed walk-forward OOS evaluation by scripts/touch_oos_eval.py; "
                                            "status decided by the pre-registered criteria (never retuned)")
                db.commit()
                out(f"registered {rep.model_id} v{rep.version} #{rep.config_hash[:12]} as registry row {row.id} ({row.status})")
                report_json["registry_row"] = row.id
    if a.predict:
        missing = [k for k in ("spot", "short_put", "short_call", "expiry") if getattr(a, k) is None]
        if missing:
            out(f"--predict needs --{', --'.join(m.replace('_', '-') for m in missing)}")
            return 2
        reg = None
        try:
            reg = make_engine(a.registry_db or a.db, read_only=True)
        except FileNotFoundError:
            pass
        pr = predict_candidate(model, data, session=dt.date.fromisoformat(a.predict), spot=a.spot, short_put=a.short_put,
                               short_call=a.short_call, expiry=dt.date.fromisoformat(a.expiry), decision_time=a.decision_time,
                               registry_db=reg)
        out("\ncandidate prediction:\n" + json.dumps(pr, indent=1, default=str))
        report_json["prediction"] = pr
    if a.json:
        json.dump(report_json, open(a.json, "w"), indent=1, default=str)
    return 0


if __name__ == "__main__":
    sys.exit(main())
