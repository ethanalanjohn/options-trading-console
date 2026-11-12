"""
scripts/s7_register_models.py — run the three S7 out-of-sample evaluations
end-to-end for ONE IronDesk database and append their registry rows (S7
integration).  Additive only: it writes `forecast_model_registry` rows and the
`s7_structure_sample` cache table; nothing else in the target DB changes.

Usage (from the irondesk/ directory):
    python -m scripts.s7_register_models --db <target sqlite>
        [--research-db <sqlite>]        default: <target dir>/s7_research.db (built from --db when absent)
        [--labels-dir <dir>]            A6 label CSVs for the research build (default: <target dir>/research)
        [--rebuild-research]            rebuild the research DB even if it exists
        [--from-registry <sqlite>]      instead of evaluating: copy the three models' registry rows (and the
                                        structure-sample cache) from a DB where the evaluation already ran
        [--models stress,touch,ev]      subset (default all three; EV needs stress and touch in the same run
                                        or already registered in the target)
        [--dry-run] [--json <out>] [--quiet]

What it does (pre-registration docs/S7_PREREGISTRATION.md, frozen; its sha256
is embedded in every row's config by s7_contracts.registry_config):
  1. research DB: scripts/s7_build_research_db.py extracts the compact research
     DB from the target (read-only; never copies the 1.1 GB file) unless one
     exists already;
  2. structure sample: forecast/s7_data.samples_or_build (cached in the
     research DB AND copied into the target's additive `s7_structure_sample`
     table, which the touch adapter needs for its deployed fit);
  3. STRESS_TRANSITION_3S_V1  forecast/stress.StressTransitionV1.oos_evaluate
  4. SHORT_STRIKE_TOUCH_V1    forecast/touch.TouchModel.oos_evaluate
  5. NET_EV_PATH_V1           forecast/ev_path.EVPathModel.oos_evaluate with the
                              stress / touch OOS rows and fold fits of THIS run
  Each report's status is decided ONLY by its pre-registered criteria
  (CALIBRATED iff none failed, else REJECTED with the numbers).  The row is
  appended to the target's forecast_model_registry unless a row with the SAME
  config_hash already exists (idempotent by config hash: the config carries the
  research DB's provenance, so re-running against the same research DB is a
  no-op; a rebuilt research DB makes a new row, never an update).

Never run this against the live --reload app tree's DB from a scratch copy of
the code: it is the deploy step the user runs from the live tree.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
import time
from pathlib import Path
from typing import Optional

import pytz

IST = pytz.timezone("Asia/Kolkata")
MODELS = ("stress", "touch", "ev")


def _engine(path: Path):
    """Plain read-write SQLite engine (a WAL-mode file cannot be opened with
    mode=ro when its -shm is absent; the research / target DBs are opened
    normally and only the registry / cache tables are ever written)."""
    from sqlalchemy import create_engine
    p = Path(path).resolve()
    if not p.exists():
        raise FileNotFoundError(p)
    return create_engine(f"sqlite:///{p}", connect_args={"check_same_thread": False, "timeout": 60})


def _already(db, model_id: str, version: int, config_hash: str):
    from backend.forecast.registry import latest
    return latest(db, model_id, version, config_hash)


def _register(db, rep, *, kind: str, target: str, notes: str, dry_run: bool, out) -> dict:
    from backend.forecast.s7_contracts import register_report
    have = _already(db, rep.model_id, rep.version, rep.config_hash)
    info = {"model_id": rep.model_id, "version": rep.version, "config_hash": rep.config_hash, "status": rep.status,
            "n_oos": len(rep.rows), "trained_until": (rep.trained_until().isoformat() if rep.trained_until() else None),
            "criteria": [c.to_dict() for c in rep.criteria]}
    if have is not None:
        info.update(registered=False, registry_id=have.id, note=f"already registered as row #{have.id} ({have.status})")
        out(f"   {rep.model_id}: already registered as row #{have.id} ({have.status}) — no new row")
        return info
    if dry_run:
        info.update(registered=False, note="dry run: not written")
        out(f"   {rep.model_id}: {rep.status} (dry run, not written)")
        return info
    row = register_report(db, rep, kind=kind, target=target, notes=notes)
    db.commit()
    info.update(registered=True, registry_id=row.id)
    out(f"   {rep.model_id}: registered as row #{row.id} (status {row.status}, trained_until {row.trained_until})")
    return info


def _criteria_table(rep) -> str:
    lines = [f"{'criterion':<20} {'required':<58} {'observed':>10}  result"]
    for c in rep.criteria:
        obs = "—" if c.observed is None else (f"{c.observed:.4f}" if isinstance(c.observed, float) else str(c.observed))
        st = {True: "PASS", False: "FAIL", None: "no evidence"}[c.passed]
        lines.append(f"{c.name:<20} {c.required:<58} {obs:>10}  {st}  {c.note}")
    lines.append(f"STATUS: {rep.status}")
    return "\n".join(lines)


def copy_from_registry(target_path: Path, source_path: Path, *, models, dry_run: bool, out) -> dict:
    """Append the source DB's latest rows of the selected models (same
    config_hash → skipped) and copy its structure-sample cache."""
    from sqlalchemy.orm import sessionmaker
    from backend.forecast import s7_data as SD
    from backend.forecast.registry import ensure_tables, latest, register_model, ForecastModelRow
    from backend.forecast.s7_contracts import MODEL_EV, MODEL_STRESS, MODEL_TOUCH, ResearchData
    ids = {"stress": MODEL_STRESS, "touch": MODEL_TOUCH, "ev": MODEL_EV}
    src, tgt = _engine(source_path), _engine(target_path)
    if not dry_run:
        ensure_tables(tgt)
    res: dict = {"mode": "copy", "source": str(source_path), "rows": [], "cache": None}
    with sessionmaker(bind=src)() as sdb, sessionmaker(bind=tgt)() as tdb:
        for m in models:
            mid, ver = ids[m]
            rows = (sdb.query(ForecastModelRow).filter(ForecastModelRow.model_id == mid, ForecastModelRow.version == ver)
                    .order_by(ForecastModelRow.id.asc()).all())
            if not rows:
                res["rows"].append({"model_id": mid, "note": "no row in the source registry"})
                out(f"   {mid}: no row in {source_path}")
                continue
            for r in rows:
                try:
                    have = latest(tdb, mid, ver, r.config_hash)
                except Exception:                             # registry table absent in a dry run
                    have = None
                if have is not None:
                    res["rows"].append({"model_id": mid, "source_id": r.id, "config_hash": r.config_hash,
                                        "registered": False, "registry_id": have.id, "note": "same config_hash present"})
                    out(f"   {mid} source row #{r.id} ({r.status}): already in the target as row #{have.id}")
                    continue
                if dry_run:
                    res["rows"].append({"model_id": mid, "source_id": r.id, "status": r.status, "registered": False,
                                        "note": "dry run"})
                    out(f"   {mid} source row #{r.id} ({r.status}): would be copied (dry run)")
                    continue
                new = register_model(tdb, model_id=r.model_id, version=r.version, config_hash=r.config_hash,
                                     kind=r.kind, target=r.target, config=json.loads(r.config_json), status=r.status,
                                     metrics=json.loads(r.metrics_json),
                                     trained_until=dt.date.fromisoformat(r.trained_until) if r.trained_until else None,
                                     notes=(r.notes or "") + f" | copied by scripts/s7_register_models.py from "
                                                             f"{source_path} row #{r.id} (registered there {r.registered_at})")
                tdb.commit()
                res["rows"].append({"model_id": mid, "source_id": r.id, "status": r.status, "registered": True,
                                    "registry_id": new.id})
                out(f"   {mid} source row #{r.id} ({r.status}): copied as target row #{new.id}")
    # the structure-sample cache (needed by the touch adapter's deployed fit on the target)
    rv = SD.default_rule()
    samples = SD.read_cache(ResearchData(src), rv)
    if not dry_run:
        n = SD.write_cache(target_path, samples, rv)          # creates the additive table even when empty
        res["cache"] = {"rows": n, "table": SD.TABLE}
        out(f"   structure-sample cache: {n} rows written to {SD.TABLE}")
    else:
        res["cache"] = {"rows": len(samples), "written": False}
        out(f"   structure-sample cache: {len(samples)} rows in the source" + (" (dry run)" if dry_run else ""))
    return res


def run(target_path: Path, *, research_path: Optional[Path], labels_dir: Optional[Path], rebuild: bool, models,
        dry_run: bool, out, quiet: bool = False) -> dict:
    from sqlalchemy.orm import sessionmaker
    from backend.forecast import ev_path as EP
    from backend.forecast import s7_data as SD
    from backend.forecast import stress as ST
    from backend.forecast.registry import ensure_tables
    from backend.forecast.s7_contracts import ResearchData, check_prereg_frozen
    from backend.forecast.touch import TARGET as TOUCH_TARGET, TouchModel
    check_prereg_frozen()
    t0 = time.time()
    target_path = Path(target_path).resolve()
    research_path = Path(research_path).resolve() if research_path else target_path.with_name("s7_research.db")
    labels_dir = Path(labels_dir).resolve() if labels_dir else target_path.parent / "research"
    res: dict = {"mode": "evaluate", "target": str(target_path), "research_db": str(research_path), "models": {}}
    # 1. research DB
    if rebuild or not research_path.exists():
        from scripts.s7_build_research_db import build
        out(f"== building the research DB {research_path} from {target_path} (labels {labels_dir})")
        if dry_run and not research_path.exists():
            out("   dry run: the research DB would be built here; stopping (nothing to evaluate against)")
            res["note"] = "dry run without a research DB"
            return res
        res["research_build"] = build(target_path, research_path, labels_dir, force=rebuild)
    data = ResearchData(_engine(research_path))
    meta = {"path": str(research_path), "s7_meta": data.research_meta()}
    tgt = _engine(target_path)
    if not dry_run:
        ensure_tables(tgt)
    db = sessionmaker(bind=tgt)()
    # 2. structure sample (cached in the research DB; copied into the target)
    rv = SD.default_rule()
    samples, info = SD.samples_or_build(data, rv, cache_path=research_path,
                                        progress=(None if quiet else lambda i, n: (i % 200 == 0) and out(f"   … {i}/{n} sessions")))
    out(f"== structure sample: {len(samples)} samples ({info.get('source')}) [{time.time() - t0:.0f} s]")
    res["structure_sample"] = {"n": len(samples), "source": info.get("source")}
    if not dry_run and samples:
        res["structure_sample"]["target_rows"] = SD.write_cache(target_path, samples, rv)
    reports: dict = {}
    # 3. stress
    if "stress" in models:
        model = ST.StressTransitionV1.from_rules(None)
        out(f"== STRESS_TRANSITION_3S_V1: walk-forward OOS (A6 {model.params}) …")
        rep = model.oos_evaluate(data)
        reports["stress"] = rep
        out(_criteria_table(rep))
        res["models"]["stress"] = _register(db, rep, kind="probability", target=ST.TARGET_TEXT,
                                            notes="scripts/s7_register_models.py: purged + embargoed walk-forward OOS "
                                                  "(forecast/stress.py); status by the pre-registered criteria",
                                            dry_run=dry_run, out=out)
        out(f"   [{time.time() - t0:.0f} s]")
    # 4. touch
    if "touch" in models:
        tm = TouchModel()
        out("== SHORT_STRIKE_TOUCH_V1: walk-forward OOS …")
        rep = tm.oos_evaluate(data, samples=samples)
        reports["touch"] = rep
        out(_criteria_table(rep))
        res["models"]["touch"] = _register(db, rep, kind="probability", target=TOUCH_TARGET,
                                           notes="scripts/s7_register_models.py: purged + embargoed walk-forward OOS "
                                                 "(forecast/touch.py); status by the pre-registered criteria",
                                           dry_run=dry_run, out=out)
        out(f"   [{time.time() - t0:.0f} s]")
    # 5. EV
    if "ev" in models:
        srep, trep = reports.get("stress"), reports.get("touch")
        if srep is None or trep is None:
            # fall back to the target's latest rows of this run's identity
            from scripts.ev_oos_eval import _rows_from_registry, _touch_fold_params
            from backend.forecast.registry import latest
            from backend.forecast.s7_contracts import MODEL_STRESS, MODEL_TOUCH
            srow, trow = latest(db, *MODEL_STRESS), latest(db, *MODEL_TOUCH)
            stress_rows, _ = _rows_from_registry(srow)
            touch_rows, tfolds = _rows_from_registry(trow)
            fold_params = _touch_fold_params(tfolds)
            dep = {"stress": srow.status if srow else "not registered", "touch": trow.status if trow else "not registered"}
        else:
            stress_rows, touch_rows = srep.rows, trep.rows
            fold_params = {f["k"]: {x: f[x] for x in ("alpha", "beta", "gamma", "z_mean", "z_std")}
                           for f in trep.folds if all(x in f for x in ("k", "alpha", "beta", "gamma", "z_mean", "z_std"))}
            dep = {"stress": srep.status, "touch": trep.status}
        ev = EP.EVPathModel(research_db_meta=meta)
        out(f"== NET_EV_PATH_V1: path validation (dependencies {dep}) …")
        rep = ev.oos_evaluate(data, stress_rows, touch_rows, samples, dependency_status=dep, touch_fold_params=fold_params,
                              progress=(None if quiet else lambda s: out(f"   … {s} [{time.time() - t0:.0f} s]")))
        reports["ev"] = rep
        out(_criteria_table(rep))
        res["models"]["ev"] = _register(db, rep, kind="point_forecast", target=ev.target,
                                        notes="scripts/s7_register_models.py: §3.4 validation (forecast/ev_path.py) with "
                                              "p_s and the touch layer from the same run's OOS folds",
                                        dry_run=dry_run, out=out)
        out(f"   [{time.time() - t0:.0f} s]")
    db.close()
    res["seconds"] = round(time.time() - t0, 1)
    return res


def statuses(target_path: Path, out) -> dict:
    """The three adapters' registry status on the target (what the gates will see)."""
    from sqlalchemy.orm import sessionmaker
    from backend.forecast import registry as FR
    from backend.forecast.s7_contracts import ResearchData
    from backend.rules.paper import paper_rules
    eng = _engine(target_path)
    data = ResearchData(eng)
    tpl = paper_rules()[0].template
    today = dt.datetime.now(IST).date()
    outm = {}
    with sessionmaker(bind=eng)() as db:
        for m in (FR.StressTransitionModel(db, template=tpl), FR.TouchProbabilityModel(db), FR.ExpectedValueModel(db)):
            s = m.status_summary(today, data, db)
            outm[m.model_id] = s
            out(f"   {m.model_id}: {s.get('status')}" + (f" (registry #{s['registry_id']}; failed: "
                                                        f"{', '.join(s.get('failed_criteria') or []) or 'none'}; authorised "
                                                        f"today: {s['authorisation']['authorised']})" if s.get("registered") else ""))
    return outm


def main(argv=None, out=print) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--db", required=True, help="target IronDesk SQLite (registry rows and the cache table are appended)")
    ap.add_argument("--research-db", default=None)
    ap.add_argument("--labels-dir", default=None)
    ap.add_argument("--rebuild-research", action="store_true")
    ap.add_argument("--from-registry", default=None, help="copy rows + cache from this DB instead of evaluating")
    ap.add_argument("--models", default="stress,touch,ev")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--json", default=None)
    ap.add_argument("--quiet", action="store_true")
    a = ap.parse_args(argv)
    models = tuple(m.strip() for m in a.models.split(",") if m.strip())
    bad = [m for m in models if m not in MODELS]
    if bad:
        out(f"unknown model(s) {bad}; choose from {MODELS}")
        return 2
    target = Path(a.db)
    if not target.exists():
        out(f"no such DB: {target}")
        return 2
    if a.from_registry:
        res = copy_from_registry(target, Path(a.from_registry), models=models, dry_run=a.dry_run, out=out)
    else:
        res = run(target, research_path=Path(a.research_db) if a.research_db else None,
                  labels_dir=Path(a.labels_dir) if a.labels_dir else None, rebuild=a.rebuild_research, models=models,
                  dry_run=a.dry_run, out=out, quiet=a.quiet)
    out("== registry status on the target (what gates 11/12/14 will see):")
    try:
        res["statuses"] = statuses(target, out)
    except Exception as exc:                                  # the report must still be written
        res["statuses_error"] = f"{type(exc).__name__}: {exc}"
        out(f"   status lookup failed: {exc}")
    if a.json:
        json.dump(res, open(a.json, "w"), indent=1, default=str)
        out(f"wrote {a.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
