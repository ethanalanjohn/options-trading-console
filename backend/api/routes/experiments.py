"""
api/routes/experiments.py — IRON_CONDOR_V1 experiments (step S5).

  GET  /api/experiments                         stored runs, newest first
  GET  /api/experiments/{id}                    one run: provenance + summary
  GET  /api/experiments/{id}/funnel             rejection funnel per variant
  GET  /api/experiments/{id}/frequency          trade-frequency report
  GET  /api/experiments/{id}/monthly            monthly breakdown
  GET  /api/experiments/{id}/performance        performance + selection (advisory)
  GET  /api/experiments/{id}/trades             shadow positions of the run
  GET  /api/experiments/{id}/evaluations        rule_evaluation rows (?page, page_size, rule_id, status)
  GET  /api/experiments/{id}/exits              exit decisions = shadow marks (?page, page_size, rule_id)
  GET  /api/paper/latest                        each variant's latest paper decision, per version (Today card)
  GET  /api/paper/exits                         exit decisions of the paper ledgers
  GET  /api/experiments/{id}/export.csv         ?kind=performance|frequency|funnel|trades
  GET  /api/experiments/{id}/export.xlsx        every table (openpyxl)
  POST /api/experiments                         {tier, from, to, rules?, equity?, equity_source?} → {experiment_id}
                                                starts ONE run in a background thread
                                                (409 while another is running)

Every GET is read-only over stored rows (rules/reports.py).  The POST only
creates a new experiment (rules/experiment.py: a new uuid, never an
overwrite); it never places an order.  Starting equity must be given in the
body (or set in the rules toml [experiment]); config.toml [risk].capital is
not used silently.
"""
from __future__ import annotations

import datetime as dt
import logging
import threading
import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from backend.db.session import get_db
from backend.rules import reports as R

router = APIRouter()
log = logging.getLogger(__name__)

RUN_LOCK = threading.Lock()
RUNS: dict[str, dict] = {}          # in-process status of POSTed runs


def _bind(db: Session):
    return db.get_bind()


def _get(fn, db, eid, **kw):
    try:
        return fn(_bind(db), eid, **kw)
    except R.ReportError as e:
        if eid in RUNS:
            raise HTTPException(status_code=404, detail=f"experiment {eid} is {RUNS[eid]['state']}: "
                                                        f"{RUNS[eid].get('error') or 'no rows yet'}")
        raise HTTPException(status_code=404, detail=str(e))


@router.get("/experiments")
def list_experiments(limit: int = Query(100, ge=1, le=1000), db: Session = Depends(get_db)):
    try:
        rows = R.list_experiments(_bind(db), limit)
    except Exception as exc:                        # table absent on an old DB
        log.warning("experiments: %s", exc)
        rows = []
    return {"experiments": rows, "in_process": RUNS, "running": RUN_LOCK.locked()}


@router.get("/experiments/{eid}")
def get_experiment(eid: str, db: Session = Depends(get_db)):
    return _get(R.experiment, db, eid)


@router.get("/experiments/{eid}/funnel")
def get_funnel(eid: str, db: Session = Depends(get_db)):
    return _get(R.funnel, db, eid)


@router.get("/experiments/{eid}/frequency")
def get_frequency(eid: str, db: Session = Depends(get_db)):
    return _get(R.frequency, db, eid)


@router.get("/experiments/{eid}/monthly")
def get_monthly(eid: str, db: Session = Depends(get_db)):
    return _get(R.monthly, db, eid)


@router.get("/experiments/{eid}/performance")
def get_performance(eid: str, db: Session = Depends(get_db)):
    perf = _get(R.performance, db, eid)
    return {**perf, "selection": R.selection(_bind(db), eid, perf)}


@router.get("/experiments/{eid}/trades")
def get_trades(eid: str, db: Session = Depends(get_db)):
    return _get(R.trades, db, eid)


@router.get("/experiments/{eid}/evaluations")
def get_evaluations(eid: str, page: int = Query(1, ge=1), page_size: int = Query(100, ge=1, le=1000),
                    rule_id: Optional[str] = None, status: Optional[str] = None, db: Session = Depends(get_db)):
    return _get(R.evaluations, db, eid, page=page, page_size=page_size, rule_id=rule_id, status=status)


@router.get("/experiments/{eid}/exits")
def get_exits(eid: str, page: int = Query(1, ge=1), page_size: int = Query(100, ge=1, le=1000),
              rule_id: Optional[str] = None, version: Optional[int] = Query(None, ge=1),
              db: Session = Depends(get_db)):
    return _get(R.exit_log, db, eid, page=page, page_size=page_size, rule_id=rule_id, version=version)


@router.get("/paper/latest")
def paper_latest(db: Session = Depends(get_db)):
    """Each (variant, version)'s latest stored paper decision (read-only)."""
    return R.paper_latest(_bind(db))


@router.get("/paper/exits")
def paper_exits(page: int = Query(1, ge=1), page_size: int = Query(100, ge=1, le=1000),
                rule_id: Optional[str] = None, version: Optional[int] = Query(None, ge=1),
                db: Session = Depends(get_db)):
    """Exit decisions (shadow marks) of the paper ledgers (read-only).
    `version` narrows to one rule version (v1 and v2 positions of the same
    rule_id can both be open)."""
    return R.exit_log(_bind(db), None, mode="paper", page=page, page_size=page_size, rule_id=rule_id,
                      version=version)


@router.get("/experiments/{eid}/export.csv")
def export_csv(eid: str, kind: str = Query("performance"), db: Session = Depends(get_db)):
    if kind not in ("performance", "frequency", "funnel", "trades"):
        raise HTTPException(status_code=400, detail="kind must be performance|frequency|funnel|trades")
    body = _get(R.export_csv, db, eid, kind=kind)
    return Response(content=body, media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{eid}_{kind}.csv"'})


@router.get("/experiments/{eid}/export.xlsx")
def export_xlsx(eid: str, db: Session = Depends(get_db)):
    body = _get(R.export_xlsx, db, eid)
    if body is None:
        raise HTTPException(status_code=501, detail="openpyxl is not installed")
    return Response(content=body, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="{eid}.xlsx"'})


class ExperimentRequest(BaseModel):
    tier: str = Field(pattern="^(daily|live)$")
    date_from: dt.date = Field(alias="from")
    date_to: dt.date = Field(alias="to")
    rules: Optional[list[str]] = None
    equity: Optional[float] = None
    equity_source: Optional[str] = Field(default=None, max_length=300)

    model_config = {"populate_by_name": True}


def _engine():
    from backend.db.session import _engine as eng
    return eng


def _run(eid: str, req: ExperimentRequest, engine) -> None:
    from backend.rules.experiment import run_experiment
    try:
        RUNS[eid]["state"] = "running"
        run_experiment(engine, tier=req.tier, date_from=req.date_from, date_to=req.date_to, rules=req.rules,
                       equity=req.equity, equity_source=((req.equity_source or "POST /api/experiments body.equity")
                                      if req.equity is not None else None),
                       experiment_id=eid)
        RUNS[eid]["state"] = "completed"
    except Exception as exc:
        log.exception("experiment %s failed: %s", eid, exc)
        RUNS[eid].update(state="failed", error=f"{type(exc).__name__}: {exc}")
    finally:
        RUN_LOCK.release()


@router.post("/experiments", status_code=202)
def start_experiment(req: ExperimentRequest, engine=Depends(_engine)):
    from backend.rules.experiment import ExperimentError, check_single_template, resolve_equity, resolve_rules
    if req.date_to < req.date_from:
        raise HTTPException(status_code=400, detail="'to' precedes 'from'")
    try:
        resolve_equity(req.equity)
        check_single_template(resolve_rules(req.rules))     # mixed v1+v2 → 400 now, not a failed thread later
    except ExperimentError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not RUN_LOCK.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="another experiment is running in this process")
    eid = str(uuid.uuid4())
    RUNS[eid] = {"state": "starting", "tier": req.tier, "from": req.date_from.isoformat(),
                 "to": req.date_to.isoformat()}
    try:
        threading.Thread(target=_run, args=(eid, req, engine), name=f"experiment-{eid[:8]}", daemon=True).start()
    except Exception:
        RUN_LOCK.release()
        raise
    return {"experiment_id": eid, "state": "starting"}
