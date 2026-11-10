"""
api/routes/backtest.py — backtest endpoints.

POST /api/backtest/run         — run a theoretical iron-fly backtest
GET  /api/backtest/runs        — list all stored backtest runs
GET  /api/backtest/runs/{id}   — get a specific run (with all trades)
POST /api/backtest/bhavcopy    — upload an NSE OPTIDX bhavcopy CSV
"""
from __future__ import annotations

import datetime as dt
import json
import logging
from dataclasses import asdict
from typing import Optional

import pytz
from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from pydantic import BaseModel
from sqlalchemy.orm import Session

from backend.db.session import get_db
from backend.db.models import (
    DailyOHLC,
    BacktestRun,
    BacktestTradeRow,
)
from backend.settings import get_settings
from backend.quant.backtest import BacktestConfig, run_backtest

router = APIRouter()
log = logging.getLogger(__name__)
IST = pytz.timezone("Asia/Kolkata")


# ── request schema ─────────────────────────────────────────────────────────────

class BacktestRunRequest(BaseModel):
    wing_frac:                  float       = 0.06
    assumed_vix:                float       = 0.167
    use_realized_vol:           bool        = False
    capital:                    float       = 500_000.0
    risk_per_trade:             float       = 0.10
    start_date: Optional[str]               = None
    end_date:   Optional[str]               = None
    strategies:                 list[str]   = ["iron_fly", "iron_condor"]
    short_frac:                 float       = 0.02
    condor_wing_frac:           float       = 0.05
    apply_gates:                bool        = True
    simulate_exits:             bool        = True
    profit_target_frac:         float       = 0.25
    stop_loss_multiple:         float       = 2.0
    time_weighted_elapsed_min:  float       = 0.50
    time_weighted_captured_min: float       = 0.60


# ── helpers ────────────────────────────────────────────────────────────────────

def _run_to_dict(run: BacktestRun) -> dict:
    return {
        "id":                    run.id,
        "ts_ist":                run.ts_ist,
        "start_date":            run.start_date,
        "end_date":              run.end_date,
        "n_trades":              run.n_trades,
        "n_wins":                run.n_wins,
        "win_rate":              run.win_rate,
        "total_pnl_inr":         run.total_pnl_inr,
        "annualized_return_pct": run.annualized_return_pct,
        "max_drawdown_pct":      run.max_drawdown_pct,
        "sharpe_ratio":          run.sharpe_ratio,
        "avg_pnl_pts":           run.avg_pnl_pts,
        "best_trade_pts":        run.best_trade_pts,
        "worst_trade_pts":       run.worst_trade_pts,
    }


def _trade_to_dict(t: BacktestTradeRow) -> dict:
    return {
        "id":            t.id,
        "entry_date":    t.entry_date,
        "expiry_date":   t.expiry_date,
        "spot_entry":    t.spot_entry,
        "spot_exit":     t.spot_exit,
        "vix_entry":     t.vix_entry,
        "K":             t.K,
        "Ku":            t.Ku,
        "Kd":            t.Kd,
        "dte_cal":       t.dte_cal,
        "credit_pts":    t.credit_pts,
        "max_loss_pts":  t.max_loss_pts,
        "n_lots":        t.n_lots,
        "gross_pnl_pts": t.gross_pnl_pts,
        "gross_pnl_inr": t.gross_pnl_inr,
        "cost_inr":      t.cost_inr,
        "net_pnl_inr":   t.net_pnl_inr,
        "cum_pnl_inr":   t.cum_pnl_inr,
        "exit_type":     t.exit_type,
        "regime":        t.regime,
        "sigma_source":  t.sigma_source,
        "strategy_name": t.strategy_name,
        "Ksc":           t.Ksc,
        "Ksp":           t.Ksp,
    }


# ── routes ─────────────────────────────────────────────────────────────────────

@router.post("/backtest/run", status_code=201)
def run_backtest_route(
    req: BacktestRunRequest,
    symbol: str = Query("NIFTY"),
    db: Session = Depends(get_db),
):
    """
    Run a theoretical iron-fly backtest over stored OHLC history.

    Uses Black-76 pricing at entry; settles at the terminal payoff at expiry.
    Persists the run summary and all trades to the DB.
    """
    cfg_settings = get_settings()

    ohlc_rows = (
        db.query(DailyOHLC)
        .filter(DailyOHLC.symbol == symbol)
        .order_by(DailyOHLC.date.asc())
        .all()
    )

    ohlc = [
        {"date": r.date, "close": r.close,
         "high": r.high or r.close, "low": r.low or r.close}
        for r in ohlc_rows if r.close is not None
    ]

    if not ohlc:
        return {
            "status":  "no_data",
            "message": f"No OHLC data for {symbol}. Run the EOD job or import OHLC data first.",
            "run_id":  None,
            "metrics": None,
            "trades":  [],
        }

    bt_cfg = BacktestConfig(
        wing_frac=req.wing_frac,
        assumed_vix=req.assumed_vix,
        use_realized_vol=req.use_realized_vol,
        capital=req.capital,
        risk_per_trade=req.risk_per_trade,
        # lot_size / strike_step / expiry_weekday: left None so BacktestConfig
        # reads the [contracts.<symbol>] spec and records the values it used.
        symbol=symbol,
        r=cfg_settings.quant.r,
        q=cfg_settings.quant.q,
        start_date=req.start_date,
        end_date=req.end_date,
        strategies=req.strategies,
        short_frac=req.short_frac,
        condor_wing_frac=req.condor_wing_frac,
        apply_gates=req.apply_gates,
        simulate_exits=req.simulate_exits,
        profit_target_frac=req.profit_target_frac,
        stop_loss_multiple=req.stop_loss_multiple,
        time_weighted_elapsed_min=req.time_weighted_elapsed_min,
        time_weighted_captured_min=req.time_weighted_captured_min,
    )

    result = run_backtest(ohlc, bt_cfg, cfg_settings.costs)
    m      = result.metrics

    # Persist run header
    now_ist = dt.datetime.now(IST).isoformat()
    db_run = BacktestRun(
        ts_ist=now_ist,
        config_json=json.dumps(asdict(bt_cfg) if hasattr(bt_cfg, "__dataclass_fields__") else {}),
        start_date=req.start_date or (ohlc[0]["date"] if ohlc else None),
        end_date=req.end_date or (ohlc[-1]["date"] if ohlc else None),
        n_trades=m.n_trades,
        n_wins=m.n_wins,
        win_rate=m.win_rate,
        total_pnl_inr=m.total_pnl_inr,
        annualized_return_pct=m.annualized_return_pct,
        max_drawdown_pct=m.max_drawdown_pct,
        sharpe_ratio=m.sharpe_ratio,
        avg_pnl_pts=m.avg_pnl_pts,
        best_trade_pts=m.best_trade_pts,
        worst_trade_pts=m.worst_trade_pts,
    )
    db.add(db_run)
    db.flush()

    # Persist trades
    for t in result.trades:
        db.add(BacktestTradeRow(
            run_id=db_run.id,
            entry_date=t.entry_date,
            expiry_date=t.expiry_date,
            spot_entry=t.spot_entry,
            spot_exit=t.spot_exit,
            vix_entry=t.vix_entry,
            K=t.K, Ku=t.Ku, Kd=t.Kd,
            dte_cal=t.dte_cal,
            credit_pts=t.credit_pts,
            max_loss_pts=t.max_loss_pts,
            n_lots=t.n_lots,
            gross_pnl_pts=t.gross_pnl_pts,
            gross_pnl_inr=t.gross_pnl_inr,
            cost_inr=t.cost_inr,
            net_pnl_inr=t.net_pnl_inr,
            cum_pnl_inr=t.cum_pnl_inr,
            exit_type=t.exit_type,
            regime=t.regime,
            sigma_source=t.sigma_source,
            strategy_name=t.strategy_name,
            Ksc=t.Ksc,
            Ksp=t.Ksp,
        ))

    db.commit()
    db.refresh(db_run)

    return {
        "status":  "ok",
        "run_id":  db_run.id,
        "metrics": asdict(m),
        "trades":  [asdict(t) for t in result.trades],
    }


@router.get("/backtest/runs")
def list_runs(db: Session = Depends(get_db)):
    """List all backtest runs (summary only, no trades)."""
    runs = db.query(BacktestRun).order_by(BacktestRun.id.desc()).all()
    return [_run_to_dict(r) for r in runs]


@router.get("/backtest/runs/{run_id}")
def get_run(run_id: int, db: Session = Depends(get_db)):
    """Get a specific backtest run with all its trades."""
    run = db.get(BacktestRun, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Backtest run not found")

    trades = (
        db.query(BacktestTradeRow)
        .filter(BacktestTradeRow.run_id == run_id)
        .order_by(BacktestTradeRow.id.asc())
        .all()
    )
    d = _run_to_dict(run)
    d["trades"] = [_trade_to_dict(t) for t in trades]
    return d


@router.post("/backtest/bhavcopy")
async def upload_bhavcopy(
    file: UploadFile = File(...),
    symbol: str = Query("NIFTY"),
    db: Session = Depends(get_db),
):
    """
    Upload an NSE OPTIDX bhavcopy CSV and import the chain rows.

    Returns the number of ChainRow rows inserted.
    """
    if not file.filename or not file.filename.lower().endswith(".csv"):
        raise HTTPException(status_code=400, detail="Only .csv bhavcopy files are accepted.")

    content = await file.read()
    try:
        from backend.quant.bhavcopy import parse_bhavcopy_csv, import_bhavcopy_rows
        df = parse_bhavcopy_csv(content, symbol=symbol)
        if df.empty:
            return {"inserted": 0, "message": f"No {symbol} OPTIDX rows found in the CSV."}

        from backend.quant.bhavcopy import bhavcopy_to_chain_rows
        rows = bhavcopy_to_chain_rows(df)
        inserted = import_bhavcopy_rows(rows, db, symbol=symbol)
        return {
            "inserted": inserted,
            "message":  f"Imported {inserted} chain row(s) from bhavcopy.",
        }
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except Exception as exc:
        log.error("Bhavcopy import failed: %s", exc)
        raise HTTPException(status_code=500, detail=f"Import failed: {exc}")
