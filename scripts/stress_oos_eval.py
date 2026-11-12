"""
scripts/stress_oos_eval.py — STRESS_TRANSITION_3S_V1: purged + embargoed
walk-forward OOS evaluation against the FROZEN pre-registration
(docs/S7_PREREGISTRATION.md §1), optional registry row, optional decision
forecast (S7 Build, stress builder).  `scripts/s7_fit_stress.py` is an alias.

Usage (from the irondesk/ directory):
    python -m scripts.stress_oos_eval --db <sqlite> [--json out.json] [--register]
                                      [--predict 2026-11-12T15:00] [--rule-version N]

--db        the research DB (scratchpad/review_scratch/s7_research.db) or any DB
            with daily_ohlc / india_vix_daily / fo_bhavcopy_row.  Opened
            read-only unless --register.
--register  APPENDS one forecast_model_registry row (status CALIBRATED or
            REJECTED exactly as the pre-registered criteria decide; the
            frozen pre-registration sha256 is embedded in its config).
--predict   the decision instant (IST); features from closes ≤ pit_cut(as_of)
            (D−1 for a 15:00 decision), the deployed fit on labels resolved
            before index(D) − 3, authorisation from the registry row of the
            same DB (if any).  The decision-time spot / VIX reading found in
            spot_sample / chain_snapshot at or before as_of is printed for the
            log only: it is NOT a model input (pre-registration §1.2).

Nothing here chooses a feature, λ, fold or criterion after seeing results.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys

import pytz

IST = pytz.timezone("Asia/Kolkata")


def _reading_at(engine, as_of: dt.datetime, symbol: str = "NIFTY"):
    """Last (ts, spot, india_vix) at or before as_of from spot_sample (research DB)
    or chain_snapshot (live DB).  Informational only."""
    from sqlalchemy import text
    iso = as_of.astimezone(IST).isoformat()
    with engine.connect() as c:
        names = {r[0] for r in c.execute(text("SELECT name FROM sqlite_master WHERE type IN ('table','view')"))}
        if "spot_sample" in names:
            row = c.execute(text("SELECT ts_ist, spot, india_vix FROM spot_sample WHERE ts_ist <= :t "
                                 "ORDER BY ts_ist DESC LIMIT 1"), {"t": iso}).fetchone()
        elif "chain_snapshot" in names:
            row = c.execute(text("SELECT ts_ist, spot, india_vix FROM chain_snapshot WHERE symbol = :s AND status = 'ok' "
                                 "AND ts_ist <= :t ORDER BY ts_ist DESC LIMIT 1"), {"s": symbol, "t": iso}).fetchone()
        else:
            row = None
    if row is None:
        return None
    return {"ts_ist": row[0], "spot": row[1], "india_vix": row[2]}


def print_report(rep, out=print) -> None:
    ov = rep.overall
    out(f"\n== {rep.model_id} v{rep.version}  config #{rep.config_hash[:12]}  prereg "
        f"{rep.config['prereg_sha256'][:12]}…")
    s = ov.get("series", {})
    out(f"series {s.get('first_session')} .. {s.get('last_session')} ({s.get('n_sessions')} sessions); labels through "
        f"{s.get('labels_through')}; sessions without VIX close: {len(s.get('sessions_without_vix_close') or [])}")
    ex = ov.get("samples", {})
    out(f"samples: {ex.get('decision_sessions')} decision sessions, {ex.get('unknown_label')} unknown label, "
        f"{ex.get('known_label_incomplete_features')} known-label sessions with incomplete features "
        f"{ex.get('incomplete_by_feature')}, usable {ex.get('usable_samples')} ({ex.get('positives_usable')} positives)")
    out(f"\n{'fold':>4} {'test first':>10} {'test last':>10} {'n_tr':>5} {'pos':>4} {'n_te':>5} {'pos':>4} "
        f"{'purged':>6} {'lambda':>7} {'brier':>7} {'logloss':>8}")
    for f in rep.folds:
        out(f"{f['k']:>4} {f['test_first']:>10} {f['test_last']:>10} {f['n_train']:>5} {f['n_train_pos']:>4} "
            f"{f['n_test']:>5} {f['n_test_pos']:>4} {f['n_purged']:>6} {f['lambda']:>7g} {f['brier']:>7.4f} "
            f"{f['log_loss']:>8.4f}")
    for n in rep.notes:
        out(f"  note: {n}")
    if ov.get("n"):
        out(f"\npooled OOS: n = {ov['n']}, base rate {ov['base_rate']:.4f}, Brier {ov['brier']:.4f} "
            f"(reference {ov['reference_brier']:.4f}), log loss {ov['log_loss']:.4f} (reference "
            f"{ov['reference_log_loss']:.4f}), BSS {ov['bss']:.4f}, LL skill {ov['log_loss_skill']:.4f}, "
            f"ECE {ov['ece']:.4f}, MCE {ov['mce']:.4f}")
        out(f"\nreliability ({len(ov['reliability'])} equal-count bins):")
        out(f"{'bin':>3} {'p lo':>7} {'p hi':>7} {'n':>4} {'mean p':>7} {'obs':>7} {'gap':>8}")
        for i, b in enumerate(ov["reliability"]):
            out(f"{i:>3} {b['lo']:>7.4f} {b['hi']:>7.4f} {b['n']:>4} {b['mean_p']:>7.4f} {b['obs_freq']:>7.4f} "
                f"{b['gap']:>+8.4f}")
    out("\ncriteria (pre-registered §1.5):")
    for c in rep.criteria:
        obs = "—" if c.observed is None else (f"{c.observed:.4f}" if isinstance(c.observed, float) else str(c.observed))
        st = {True: "PASS", False: "FAIL", None: "no evidence"}[c.passed]
        out(f"  {c.name:<20} required {c.required:<52} observed {obs:>8}  {st}  {c.note}")
    out(f"\nSTATUS: {rep.status}")


def main(argv=None, out=print) -> int:
    from backend.forecast import stress as ST
    from backend.forecast.s7_contracts import ResearchData
    from backend.history.store import make_engine
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--json")
    ap.add_argument("--register", action="store_true")
    ap.add_argument("--predict", help="decision instant, ISO (IST assumed when naive), e.g. 2026-11-12T15:00")
    ap.add_argument("--rule-version", type=int, default=None)
    a = ap.parse_args(argv)
    engine = make_engine(a.db, read_only=not a.register)
    data = ResearchData(engine)
    model = ST.StressTransitionV1.from_rules(a.rule_version)
    out(f"A6 parameters from rule version {model.rule_version}: {model.params}")
    rep = model.oos_evaluate(data)
    print_report(rep, out)
    db = None
    registered = None
    if a.register:
        from sqlalchemy.orm import sessionmaker
        from backend.forecast.registry import ensure_tables
        ensure_tables(engine)
        db = sessionmaker(bind=engine)()
        row = ST.register(db, rep)
        db.commit()
        registered = {"id": row.id, "status": row.status, "config_hash": row.config_hash,
                      "trained_until": row.trained_until}
        out(f"\nregistered {rep.model_id} v{rep.version} #{row.config_hash[:12]} as registry row {row.id} "
            f"(status {row.status}, trained_until {row.trained_until})")
    prediction = None
    if a.predict:
        ts = dt.datetime.fromisoformat(a.predict)
        ts = IST.localize(ts) if ts.tzinfo is None else ts.astimezone(IST)
        D = ts.date()
        if db is None:
            from sqlalchemy.orm import sessionmaker
            from sqlalchemy import inspect
            db = sessionmaker(bind=engine)() if inspect(engine).has_table("forecast_model_registry") else None
        reading = _reading_at(engine, ts)
        res = model.decision(data, D, ts, db=db, decision_reading=reading)
        prediction = res.to_dict()
        out(f"\n== decision {D} as_of {ts.isoformat()}  (features through {res.features_through})")
        if res.value is None:
            out(f"  UNAVAILABLE: {res.reason}")
        else:
            out(f"  P(A6 stress within 3 sessions) = {res.value:.4f}   calibrated/authorised: {res.calibrated} "
                f"({res.reason})")
            d = res.detail
            out(f"  fit: lambda {d['lambda']}, n_train {d['n_train']} ({d['n_pos_train']} positives), labels resolved "
                f"through {d['trained_through']}; model_ref {res.model_ref}")
            for k, v in d["features"].items():
                out(f"    {k:<14} {v:+.5f}")
        if reading:
            out(f"  decision-time reading at/before as_of (NOT a model input, §1.2): {reading}")
        else:
            out("  no decision-time spot/VIX reading stored at/before as_of (not a model input anyway)")
    if a.json:
        json.dump({"config": rep.config, "metrics": rep.registry_metrics(), "registered": registered,
                   "prediction": prediction}, open(a.json, "w"), indent=1, default=str)
        out(f"\nwrote {a.json}")
    if db is not None:
        db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
