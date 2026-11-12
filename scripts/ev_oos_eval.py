"""
scripts/ev_oos_eval.py — NET_EV_PATH_V1 out-of-sample validation (S7 §3.4) and
the candidate EV for a decision (§3.5).

Usage (from the irondesk/ directory):
    python -m scripts.ev_oos_eval --db <research.db> [--registry-db <db>] [--json out.json]
                                  [--register] [--max-sessions N] [--n-paths N]
                                  [--candidate cand.json [--stress-prob P | --stress-prob-grid 0,0.05,...] [--lots 3]]

Inputs, all read from the DB (never defaulted):
  * stress p_s per session   the latest STRESS_TRANSITION_3S_V1 registry row's OOS
                             rows (metrics.rows), whatever its status;
  * touch layer per session  the latest SHORT_STRIKE_TOUCH_V1 registry row's OOS
                             rows (raw z terms, σ_fc) + its per-fold Platt params
                             (metrics.folds); the dependency criterion reads both
                             rows' status;
  * structure samples        forecast/s7_data.read_cache (table s7_structure_sample).
Read-only unless --register, which APPENDS one forecast_model_registry row
(status from the pre-registered criteria: CALIBRATED or REJECTED with the
numbers).  A partial run (--max-sessions) is never registered.

The candidate file holds the decision snapshot's legs (sell bid / buy ask, iv_own):
  {"session_date": "2026-11-12", "decision_ts": "2026-11-12T15:00:00+05:30", "expiry": "2026-11-23",
   "spot": 25254.4, "lot_size": 65, "multiplier": 1.0, "r": 0.065,
   "legs": {"short_put": {"strike": 24550, "opt_type": "PE", "entry_price": 58.95, "iv": 0.1531}, ...},
   "source": "...", "stress_prob": null}
σ_fc is the RV_HAR forecast over the holding horizon from bars < D (authorised
per the registry's RV_HAR_V1 row when present).  THE GATE INPUT follows the
§3.2 path exactly (A1 §5): p_s comes from the stress MODEL's own decision
forecast with its registry authorisation (never a supplied number), and the
touch layer only from a CALIBRATED SHORT_STRIKE_TOUCH_V1 registry row's
deployed fit — anything missing makes the gate input UNAVAILABLE with the
reason.  --stress-prob / --stress-prob-grid / the candidate file's
"stress_prob" give a LABELLED SENSITIVITY (which may fall back to the base
analytical touch layer, stated), never a gate input.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
import time
from typing import Optional

import pytz

IST = pytz.timezone("Asia/Kolkata")


def _rows_from_registry(row):
    """OOSRow objects + fold table from a registry row's metrics_json."""
    from backend.forecast.s7_contracts import OOSRow
    if row is None:
        return [], {}
    met = json.loads(row.metrics_json)
    rows = [OOSRow(dt.date.fromisoformat(r["decision_date"]), dt.date.fromisoformat(r["target_end"]), float(r["forecast"]),
                   r.get("outcome"), r.get("reference"), r.get("fold"), r.get("extra") or {}) for r in met.get("rows", [])]
    folds = {f["k"]: f for f in met.get("folds", []) if "k" in f}
    return rows, folds


def _touch_fold_params(folds: dict) -> dict:
    out = {}
    for k, f in folds.items():
        if all(x in f for x in ("alpha", "beta", "gamma", "z_mean", "z_std")):
            out[k] = {x: f[x] for x in ("alpha", "beta", "gamma", "z_mean", "z_std")}
    return out


def _sessions_through(data, expiry: dt.date) -> list[dt.date]:
    """Known sessions ∪ calendar trading days after the last known one, through expiry."""
    from backend.feed.calendar import is_trading_day
    ss = data.sessions()
    out = set(s for s in ss if s <= expiry)
    d = ss[-1] + dt.timedelta(days=1)
    while d <= expiry:
        if is_trading_day(d):
            out.add(d)
        d += dt.timedelta(days=1)
    return sorted(out)


def print_report(rep, out=print) -> None:
    ov = rep.overall
    out(f"\n== NET_EV_PATH_V1 OOS validation: n = {ov['n']} sessions; skipped {ov.get('skipped')}")
    if ov.get("pit_ks"):
        out(f"   PIT KS D = {ov['pit_ks']['statistic']:.4f} p = {ov['pit_ks']['p_value']:.4f}; "
            f"90 % coverage = {ov['coverage90']['coverage']:.4f} (binomial p {ov['coverage90']['p_value']:.3f}); "
            f"mean f_D = {ov['mean_touch_freq']:.4f} vs mean y_D = {ov['mean_touched']:.4f}; touch BSS = {ov.get('touch_bss')}")
        out(f"   mean EV per lot = {ov['mean_ev_inr_per_lot']:.1f} INR; mean exit mix = "
            + ", ".join(f"{k} {v:.3f}" for k, v in sorted(ov["exit_mix_mean"].items())))
        out("   PIT histogram: " + " ".join(f"{b['frac']:.2f}" for b in ov["pit_histogram"]))
    out(f"{'criterion':<16} {'required':<44} {'observed':>12}  result")
    for c in rep.criteria:
        obs = "—" if c.observed is None else f"{c.observed:.4f}"
        res = {True: "PASS", False: "FAIL", None: "no evidence"}[c.passed]
        out(f"{c.name:<16} {c.required:<44} {obs:>12}  {res}  {c.note}")
    out(f"STATUS: {rep.status}")
    for f in rep.folds:
        out(f"   fold {f['fold']:>2} {f['first']}..{f['last']} n={f['n']:>3} mean PIT {f['mean_pit']:.3f} cov90 {f['coverage90']:.3f} "
            f"f_D {f['mean_touch_freq']:.3f} y_D {f['mean_touched']:.3f} EV {f['mean_ev_inr_per_lot']:.0f}")


def trade_check(model, data, stress_by, touch_by, fold_params, samples_by, out=print) -> dict:
    """§3.4 DAILYRESEARCH trade-level check (reported, not a criterion)."""
    from backend.forecast import ev_path as EP
    from backend.quant import pricing
    from backend.rules import costs_dated as C
    from backend.rules import registry
    from backend.forecast.s7_contracts import pit_cut
    if not data.has_table("dailyresearch_position"):
        return {"n": 0, "note": "no dailyresearch_position table"}
    pos = data._rows("SELECT p.id, p.version, p.lots, p.net_pnl_inr, p.exit_reason, e.session_date, e.short_put_strike, "
                     "e.short_call_strike, e.long_put_strike, e.long_call_strike, e.selected_expiry "
                     "FROM dailyresearch_position p JOIN dailyresearch_evaluation e ON e.id = p.entry_evaluation_id "
                     "WHERE p.status = 'closed'")
    predicted, detail = {}, []
    sched = C.load_schedule()
    for pid, ver, lots, pnl, why, sd, sp, sc, lp, lc, ex in pos:
        D = dt.date.fromisoformat(sd)
        smp = samples_by.get(D)
        rec = {"position_id": pid, "decision_date": sd, "lots": lots, "realised_net_inr_per_lot": pnl / lots if lots else None,
               "exit_reason": why}
        if smp is None or (smp.short_put, smp.short_call, smp.long_put, smp.long_call) != (sp, sc, lp, lc):
            rec["skipped"] = "no structure sample with the trade's strikes"
            detail.append(rec); continue
        st, tr = stress_by.get(D), touch_by.get(D)
        if st is None or tr is None:
            rec["skipped"] = f"no OOS stress/touch row for {sd}"
            detail.append(rec); continue
        tpl = registry.get_rule("IRON_CONDOR_V1_BALANCED", int(ver)).template
        sig = (tr.extra or {}).get("sigma_fc")
        if not sig:
            rec["skipped"] = "touch row has no sigma_fc"; detail.append(rec); continue
        try:
            inp = EP.ev_inputs_from_sample(smp, decision_time=EP._parse_time(tpl.entry.decision_time), sessions=data.sessions(),
                                           sigma_fc=float(sig), stress_prob=EP._stress_input(st), cost_schedule=sched,
                                           exit_rules=tpl.exits, r=pricing.resolve_rate(None), q=pricing.default_dividend_yield(),
                                           weekend_weight=pricing.default_weekend_weight())
            layer = model._layer_from_row(tr, inp, data, pit_cut(inp.decision_ts, data.sessions()), fold_params)
            sim = model.simulate(inp, data, touch_layer=layer, p_s=float(st.forecast))
        except (ValueError, LookupError) as exc:
            rec["skipped"] = str(exc)[:120]; detail.append(rec); continue
        predicted[pid] = float(sim.net_pnl_inr.mean())
        rec.update({"predicted_ev_inr_per_lot": predicted[pid], "p_s": float(st.forecast), "sigma_fc": float(sig),
                    "exit_mix": sim.summary()["exit_mix"]})
        detail.append(rec)
    res = EP.trade_level_check(data, predicted)
    res["detail"] = detail
    out(f"\n== DAILYRESEARCH trade-level check (NOT a criterion): n = {res['n']} of {res.get('n_closed', 0)} closed trades "
        f"— underpowered by construction (n < 30)")
    for d in detail:
        if "skipped" in d:
            out(f"   #{d['position_id']} {d['decision_date']}: skipped — {d['skipped']}")
        else:
            out(f"   #{d['position_id']} {d['decision_date']}: predicted {d['predicted_ev_inr_per_lot']:>8.0f}  realised "
                f"{d['realised_net_inr_per_lot']:>8.0f} INR/lot  ({d['exit_reason']}; p_s {d['p_s']:.3f})")
    if res.get("n", 0) >= 2:
        out(f"   mean error {res['mean_error_inr_per_lot']:.0f} INR/lot; sign agreement {res['sign_agreement']:.2f}; "
            f"Spearman {res.get('spearman')}")
    return res


def candidate_ev(model, data, cand: dict, *, stress_prob: Optional[float], grid, lots: int, registry_db, out=print) -> dict:
    from backend.forecast import ev_path as EP
    from backend.forecast.registry import authorise_point_forecast
    from backend.forecast.s7_contracts import EVInputs, MODEL_STRESS, PointInTimeProbability, unavailable
    from backend.quant import pricing
    from backend.rules import costs_dated as C
    from backend.rules.exits import last_session_before_expiry
    from backend.rules.gate_inputs import holding_horizon_sessions
    D = dt.date.fromisoformat(cand["session_date"])
    ts = dt.datetime.fromisoformat(cand["decision_ts"])
    ts = IST.localize(ts) if ts.tzinfo is None else ts.astimezone(IST)
    expiry = dt.date.fromisoformat(cand["expiry"])
    sessions = _sessions_through(data, expiry)
    E, esrc = last_session_before_expiry(expiry, sessions)
    h, hdesc = holding_horizon_sessions(D, expiry, sessions)
    res: dict = {"session_date": D.isoformat(), "decision_ts": ts.isoformat(), "expiry": expiry.isoformat(),
                 "time_exit_session": E.isoformat(), "holding_sessions": h, "horizon": hdesc, "session_list_source":
                 "known sessions ∪ feed.calendar trading days through expiry"}
    sig_fn = EP.har_sigma_fn(data)
    sig = sig_fn(D, h)
    fc = sig_fn.forecaster
    res["sigma_fc"] = sig
    res["rv_model"] = f"{fc.model_id}@v{fc.version}#{fc.hash[:12]}"
    # RV authorisation from the registry (research DB: forecast_model_registry_src copy; live: forecast_model_registry)
    auth_note = "no RV_HAR registry row found"
    for table in ("forecast_model_registry", "forecast_model_registry_src"):
        if data.has_table(table):
            rows = data._rows(f"SELECT id, status, metrics_json FROM {table} WHERE model_id = :m AND version = :v AND config_hash = :h "
                              f"ORDER BY id DESC LIMIT 1", {"m": fc.model_id, "v": fc.version, "h": fc.hash})
            if rows:
                class _R:            # minimal row view for authorise_point_forecast
                    id, status, metrics_json = rows[0]
                a = authorise_point_forecast(_R, D, 250)
                auth_note = f"{table}: {a.reason}"
                res["rv_authorised"] = a.authorised
                break
    res["rv_authorisation"] = auth_note
    entry = {r: float(cand["legs"][r]["entry_price"]) for r in EP.ROLES}
    strikes = {r: float(cand["legs"][r]["strike"]) for r in EP.ROLES}
    credit, max_loss = EP.condor_credit_and_max_loss(entry, strikes)
    res.update({"gross_credit_pts": credit, "max_loss_pts": max_loss, "lot_size": cand["lot_size"]})
    legs = {r: {"strike": strikes[r], "opt_type": cand["legs"][r]["opt_type"], "entry_price": entry[r],
                "iv": float(cand["legs"][r]["iv"])} for r in EP.ROLES}
    # the stress input for the GATE PATH (A1 §5): the stress MODEL's own decision
    # forecast with its registry authorisation — never a number typed by the
    # operator.  cand["stress_prob"] is treated as a sensitivity value only.
    try:
        from backend.forecast.stress import StressTransitionV1
        sp = StressTransitionV1.from_rules(None).decision(data, D, ts, db=registry_db)
        if not sp.calibrated:            # §3.2: p_s must be calibrated + authorised, else the EV gate input is unavailable
            sp = unavailable(MODEL_STRESS, sp.config_hash, f"stress probability not calibrated/authorised: {sp.reason}",
                             ts, sp.features_through)
    except Exception as exc:
        sp = unavailable(MODEL_STRESS, "none", f"stress model unavailable ({type(exc).__name__}: {str(exc)[:120]})", ts)
    res["stress_input"] = sp.to_dict()
    if sig is None:
        res["ev"] = {"value": None, "reason": "RV_HAR forecast unavailable for the holding horizon"}
        out(f"\n== candidate {D}: EV UNAVAILABLE — RV_HAR forecast unavailable")
        return res
    # the touch layer for the GATE PATH (A1 §5): only a CALIBRATED touch registry
    # row's deployed fit; anything else makes the gate input unavailable with the
    # reason (the base-only layer is allowed ONLY in the labelled sensitivity).
    from backend.forecast.registry import latest as _latest
    from backend.forecast.s7_contracts import MODEL_TOUCH, pit_cut
    gate_layer, gate_layer_reason = None, None
    trow = _latest(registry_db, *MODEL_TOUCH) if registry_db is not None else None
    if trow is None:
        gate_layer_reason = "no SHORT_STRIKE_TOUCH_V1 registry row"
    elif trow.status != "CALIBRATED":
        gate_layer_reason = f"SHORT_STRIKE_TOUCH_V1 registry status {trow.status}: touch layer not authorised"
    sens_layer, sens_layer_note = EP.BASE_ONLY_LAYER, "base analytical touch (touch model fit unavailable)"
    try:
        from backend.forecast.touch import TouchModel
        art = TouchModel().fit(data, D)
        L = pit_cut(ts, data.sessions())
        vix = data.vix_closes().get(L)
        ratio = EP.rv_ratio_5_22(data.closes(), data.sessions(), L)
        if vix is None or ratio is None:
            raise ValueError(f"z terms unavailable at {L}")
        z1, z2 = EP.touch_z_terms(vix, sig, ratio)
        fitted = EP.touch_layer_from_params(art.params, z1, z2, f"touch deployed fit at {D} (n_train {art.n_train})")
        sens_layer, sens_layer_note = fitted, fitted.source
        if gate_layer_reason is None:
            gate_layer = fitted
    except Exception as exc:                             # the fit is the touch builder's; report, never default silently
        sens_layer_note = f"base analytical touch only: touch deployed fit unavailable ({type(exc).__name__}: {str(exc)[:100]})"
        if gate_layer_reason is None:
            gate_layer_reason = f"touch deployed fit unavailable ({type(exc).__name__}: {str(exc)[:100]})"
    res["touch_layer_gate"] = ({**gate_layer.to_dict()} if gate_layer is not None
                               else {"unavailable_reason": gate_layer_reason})
    res["touch_layer_sensitivity"] = {**sens_layer.to_dict(), "note": sens_layer_note}
    inputs = EVInputs(D, ts, expiry, E, tuple(sessions), float(cand["spot"]), legs, credit, max_loss, int(cand["lot_size"]),
                      float(cand.get("multiplier", 1.0)), float(sig), sp, None, C.load_schedule(), EP.paper_template().exits,
                      float(cand.get("r", pricing.resolve_rate(None))), float(cand.get("q", pricing.default_dividend_yield())),
                      float(cand.get("weekend_weight", pricing.default_weekend_weight())))
    if gate_layer is None:
        from backend.forecast.s7_contracts import MODEL_EV
        gate = unavailable(MODEL_EV, model.config_hash, f"touch recalibration layer unavailable: {gate_layer_reason}",
                           ts, pit_cut(ts, data.sessions()), ev=True)
    else:
        gate = model.predict(inputs, data, touch_layer=gate_layer)
    res["gate_input"] = gate.to_dict()
    out(f"\n== candidate {D} {ts.time()} → expiry {expiry} (time exit {E}, {hdesc})")
    out(f"   credit {credit:.2f} pts, max loss {max_loss:.2f} pts/unit, lot {cand['lot_size']}; σ_fc = {sig:.4f} ({res['rv_model']}; {auth_note})")
    out(f"   gate touch layer: " + (gate_layer.source if gate_layer is not None else f"UNAVAILABLE — {gate_layer_reason}"))
    if gate.value is None:
        out(f"   GATE INPUT (expected_value): UNAVAILABLE — {gate.reason}")
    else:
        out(f"   GATE INPUT (expected_value): {gate.value:.1f} INR/lot, calibrated={gate.calibrated} ({gate.reason})")
    vals = []
    if grid:
        vals = list(grid)
    elif stress_prob is not None:
        vals = [stress_prob]
    elif cand.get("stress_prob") is not None:
        vals = [float(cand["stress_prob"])]              # operator value from the candidate file: sensitivity ONLY
    sens = []
    layer = sens_layer                                   # sensitivity runs use the labelled sensitivity layer
    for p in vals:
        sim = model.simulate(inputs, data, touch_layer=layer, p_s=float(p))
        s = sim.summary()
        multi = EP.pnl_for_lots(sim, inputs, lots)
        sens.append({"p_s": p, "per_lot": s, f"lots_{lots}": multi})
        out(f"   sensitivity p_s = {p:.2f}: EV {s['ev_inr_per_lot']:>8.1f} INR/lot (median {s['median_inr_per_lot']:.0f}, "
            f"P(loss) {s['p_loss']:.3f}, CVaR5 {s['cvar5_inr_per_lot']:.0f}); {lots} lots EV {multi['ev_inr']:.0f} INR "
            f"(max loss {multi['max_loss_inr']:.0f}); exits " + ", ".join(f"{k} {v:.2f}" for k, v in sorted(s["exit_mix"].items()))
            + f"; touch f_D {s['touch_freq']:.3f}; ω {s['omega']:.3f}")
    res["sensitivity"] = sens
    res["sensitivity_note"] = ("p_s values are a LABELLED SENSITIVITY supplied by the operator (command line or the "
                               "candidate file's stress_prob), run with the sensitivity touch layer "
                               f"({sens_layer_note}); they NEVER enter the gate input above, which is what the rules "
                               "would see (A1 §5)")
    return res


def main(argv=None, out=print) -> int:
    from backend.forecast import ev_path as EP
    from backend.forecast import s7_data as SD
    from backend.forecast.registry import ensure_tables, latest
    from backend.forecast.s7_contracts import MODEL_STRESS, MODEL_TOUCH, ResearchData, register_report
    from backend.history.store import make_engine
    from sqlalchemy import inspect
    from sqlalchemy.orm import sessionmaker
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--registry-db", default=None, help="where stress/touch rows are read and the EV row appended (default: --db)")
    ap.add_argument("--json")
    ap.add_argument("--register", action="store_true")
    ap.add_argument("--max-sessions", type=int, default=None, help="partial run (never registered)")
    ap.add_argument("--n-paths", type=int, default=None)
    ap.add_argument("--no-eval", action="store_true", help="skip the walk-forward (candidate only)")
    ap.add_argument("--no-trade-check", action="store_true")
    ap.add_argument("--candidate", default=None, help="JSON file with the decision snapshot's legs")
    ap.add_argument("--stress-prob", type=float, default=None)
    ap.add_argument("--stress-prob-grid", default=None, help="comma-separated p_s values for a labelled sensitivity")
    ap.add_argument("--lots", type=int, default=3)
    a = ap.parse_args(argv)
    t0 = time.time()
    engine = make_engine(a.db, read_only=not a.register)
    data = ResearchData(engine)
    reg_engine = make_engine(a.registry_db, read_only=not a.register) if a.registry_db else engine
    db = sessionmaker(bind=reg_engine)() if inspect(reg_engine).has_table("forecast_model_registry") else None
    model = EP.EVPathModel(n_paths=a.n_paths or EP.N_PATHS, research_db_meta={"path": a.db, "s7_meta": data.research_meta()})
    out(f"NET_EV_PATH_V1 v1 config #{model.config_hash[:12]} (prereg {model.config()['prereg_sha256'][:12]}…)")
    srow = latest(db, *MODEL_STRESS) if db is not None else None
    trow = latest(db, *MODEL_TOUCH) if db is not None else None
    stress_rows, _ = _rows_from_registry(srow)
    touch_rows, tfolds = _rows_from_registry(trow)
    fold_params = _touch_fold_params(tfolds)
    dep = {"stress": srow.status if srow else "not registered", "touch": trow.status if trow else "not registered"}
    out(f"dependencies: stress {dep['stress']} ({len(stress_rows)} OOS rows, registry #{srow.id if srow else '-'}); "
        f"touch {dep['touch']} ({len(touch_rows)} OOS rows, {len(fold_params)} folds with params, registry #{trow.id if trow else '-'})")
    samples = SD.read_cache(data)
    out(f"structure samples: {len(samples)} ({SD.cache_meta(data).get('rows', 0)} cached rows)")
    if not samples:
        out("no s7_structure_sample rows: run scripts/s7_structure_sample.py first")
    report = {"model": model.config(), "dependencies": dep, "n_samples": len(samples)}
    rep = None
    if not a.no_eval:
        rep = model.oos_evaluate(data, stress_rows, touch_rows, samples, dependency_status=dep, touch_fold_params=fold_params,
                                 max_sessions=a.max_sessions, progress=lambda s: out(f"   … {s} ({time.time() - t0:.0f} s)"))
        print_report(rep, out)
        report["evaluation"] = {"overall": rep.overall, "criteria": [c.to_dict() for c in rep.criteria], "status": rep.status,
                                "folds": rep.folds, "notes": rep.notes, "n_rows": len(rep.rows),
                                "rows": [r.to_dict() for r in rep.rows]}
        if not a.no_trade_check and samples:
            report["trade_check"] = trade_check(model, data, {r.decision_date: r for r in stress_rows},
                                                {r.decision_date: r for r in touch_rows}, fold_params,
                                                {s.session_date: s for s in samples}, out)
    if a.register:
        if rep is None or a.max_sessions is not None or not rep.rows:
            out("\nNOT registered: a partial or empty evaluation is not a registrable result")
        else:
            ensure_tables(reg_engine)
            with sessionmaker(bind=reg_engine)() as wdb:
                row = register_report(wdb, rep, kind="point_forecast", target=model.target,
                                      notes="scripts/ev_oos_eval.py §3.4 validation; p_s and touch layer from their own OOS folds")
                wdb.commit()
                report["registered"] = {"id": row.id, "status": row.status, "config_hash": row.config_hash}
                out(f"\nregistered {rep.model_id} v{rep.version} #{row.config_hash[:12]} as registry row {row.id} (status {row.status})")
    if a.candidate:
        cand = json.load(open(a.candidate))
        grid = [float(x) for x in a.stress_prob_grid.split(",")] if a.stress_prob_grid else None
        report["candidate"] = candidate_ev(model, data, cand, stress_prob=a.stress_prob, grid=grid, lots=a.lots, registry_db=db, out=out)
    if a.json:
        json.dump(report, open(a.json, "w"), indent=1, default=str)
    out(f"\ndone in {time.time() - t0:.0f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
