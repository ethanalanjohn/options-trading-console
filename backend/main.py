"""
backend/main.py — FastAPI application with APScheduler snapshot writer.

Start with:  uvicorn backend.main:app --port 8420 --reload
Or via:      ./run.sh

The scheduler runs in a BackgroundScheduler (sync thread pool) so it
doesn't fight asyncio.  Every tick calls write_snapshot() which:
  1. Calls the active feed to get the option chain
  2. Persists a chain_snapshot row (status='ok' or 'failed')
  3. Persists chain_row rows only when status='ok'
  4. Never persists fabricated rows — if the feed fails, only the
     'failed' snapshot header is written

Staleness guard: the /recommend endpoint (M5) will refuse to emit a
recommendation if the most recent snapshot is older than
killswitch.data_staleness_min minutes.  /health surfaces this flag.
"""
from __future__ import annotations
import datetime as dt
import logging
import os
import sys
from contextlib import asynccontextmanager

import pytz
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

# Make sure `backend/` is importable when running from the irondesk/ root
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from backend.db.session import create_all_tables, get_session
from backend.db.models import (
    ChainSnapshot as SnapModel,
    ChainRow,
    KillswitchState,
)
from backend.feed import build_feed, set_active_feed, get_active_feed
from backend.feed.calendar import (
    is_trading_day, is_expiry_tuesday,
    nearest_expiry, dte_effective,
)
from backend.feed.base import ChainSnapshot
from backend.settings import get_settings
from backend.api.routes import health as health_routes
from backend.api.routes import chain as chain_routes
from backend.api.routes import features as features_routes
from backend.api.routes import candidates as candidates_routes
from backend.api.routes import recommend as recommend_routes
from backend.api.routes import positions as positions_routes
from backend.api.routes import journal as journal_routes
from backend.api.routes import backtest as backtest_routes
from backend.api.routes import killswitch as killswitch_routes
from backend.quant.pipeline import compute_quant_for_snapshot
from backend.quant.playbook import mark_position
from backend.db.models import DailyOHLC, Position, PositionMark

log = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

IST = pytz.timezone("Asia/Kolkata")


# ---------------------------------------------------------------------------
# Core snapshot writer — called by scheduler on every tick
# ---------------------------------------------------------------------------

def write_snapshot(
    symbol: str | None = None,
    expiry: dt.date | None = None,
    expiry_type: str = "weekly",
    target_dte: int = 5,
) -> None:
    """Fetch the current chain and persist it.  Never raises — all errors
    are caught and recorded as a 'failed' snapshot row."""
    settings = get_settings()
    feed = get_active_feed()
    if feed is None:
        log.warning("write_snapshot called before feed is initialised")
        return

    now_ist = dt.datetime.now(IST)
    sym = symbol or settings.symbols.symbol

    if not is_trading_day(now_ist.date()):
        log.debug("write_snapshot: skipping — %s is not a trading day", now_ist.date())
        return

    # choose expiry
    if expiry is None:
        try:
            expiry = nearest_expiry(now_ist.date(), expiry_type=expiry_type, target_dte=target_dte)
        except Exception as exc:
            log.error("Could not determine expiry: %s", exc)
            return

    log.info("write_snapshot: %s %s via %s", sym, expiry, feed.name)

    # fetch
    snap: ChainSnapshot = feed.chain(sym, expiry)

    # annotate timing fields
    dte_cal = (expiry - now_ist.date()).days
    dte_eff = dte_effective(
        now_ist.date(), expiry, settings.quant.weekend_weight
    )
    snap.dte_cal = dte_cal
    snap.dte_eff = dte_eff
    snap.weekend_weight = settings.quant.weekend_weight
    snap.r = settings.quant.r

    # persist
    _persist_snapshot(snap)


def mark_open_positions(snap_id: int, snap_ts_ist: str, snap_dte_cal: float) -> None:
    """Mark all open/paper positions against the freshly-written snapshot."""
    import json as _json
    settings = get_settings()
    lot_size = settings.risk.lot_size

    with get_session() as db:
        positions = (
            db.query(Position)
            .filter(Position.status.in_(["open", "paper"]))
            .all()
        )
        if not positions:
            return

        rows = db.query(ChainRow).filter(ChainRow.snapshot_id == snap_id).all()

        for pos in positions:
            try:
                if not pos.legs_json:
                    continue
                legs = _json.loads(pos.legs_json)
                entry_credit = pos.entry_credit or 0.0
                stop_loss_pts = pos.stop_loss or (entry_credit * settings.exits.loss_multiple_fly)

                entry_snap = db.get(SnapModel, pos.entry_snapshot_id) if pos.entry_snapshot_id else None
                entry_dte = float(entry_snap.dte_cal or 21.0) if entry_snap else 21.0

                result = mark_position(
                    legs=legs,
                    entry_credit=entry_credit,
                    max_loss=stop_loss_pts,
                    n_lots=pos.n_lots or 1,
                    lot_size=lot_size,
                    entry_dte=entry_dte,
                    current_dte=snap_dte_cal,
                    snap_ts_ist=snap_ts_ist,
                    rows=rows,
                    exits_cfg=settings.exits,
                    strategy_name=pos.strategy or "",
                )

                alerts_json = _json.dumps([
                    {
                        "rule": a.rule,
                        "message": a.message,
                        "severity": a.severity,
                        "value": a.value,
                    }
                    for a in result.alerts
                ])
                pct_of_stop = (
                    max(0.0, -result.mtm_pts) / stop_loss_pts
                    if stop_loss_pts > 0 else 0.0
                )

                mark = PositionMark(
                    position_id=pos.id,
                    snapshot_id=snap_id,
                    ts_ist=snap_ts_ist,
                    mtm=result.mtm_pts,
                    pct_of_target=result.pct_captured,
                    pct_of_stop=pct_of_stop,
                    net_delta=result.net_delta,
                    net_gamma=result.net_gamma,
                    net_vega=result.net_vega,
                    net_theta=result.net_theta,
                    alerts_json=alerts_json,
                )
                db.add(mark)
                if result.alerts:
                    log.info(
                        "Position %d alerts: %s",
                        pos.id,
                        [a.rule for a in result.alerts],
                    )
            except Exception as exc:
                log.error("Error marking position %d: %s", pos.id, exc)


def _persist_snapshot(snap: ChainSnapshot) -> None:
    """Write ChainSnapshot + ChainRows to the database."""
    with get_session() as db:
        row = SnapModel(
            ts_utc=snap.ts_utc,
            ts_ist=snap.ts_ist,
            symbol=snap.symbol,
            expiry=snap.expiry.isoformat(),
            spot=snap.spot,
            forward=None,            # computed below by quant pipeline
            india_vix=snap.india_vix,
            r=snap.r,
            dte_cal=snap.dte_cal,
            dte_eff=snap.dte_eff,
            weekend_weight=snap.weekend_weight,
            source=snap.source,
            status=snap.status,
            latency_ms=snap.latency_ms,
        )
        db.add(row)
        db.flush()   # get the auto-increment id

        if snap.status == "ok" and snap.legs:
            for leg in snap.legs:
                mid = (
                    (leg.bid + leg.ask) / 2.0
                    if leg.bid is not None and leg.ask is not None
                    else leg.ltp
                )
                cr = ChainRow(
                    snapshot_id=row.id,
                    strike=leg.strike,
                    opt_type=leg.opt_type,
                    bid=leg.bid,
                    ask=leg.ask,
                    mid=mid,
                    ltp=leg.ltp,
                    bid_qty=leg.bid_qty,
                    ask_qty=leg.ask_qty,
                    oi=leg.oi,
                    prev_oi=leg.prev_oi,
                    volume=leg.volume,
                    iv_broker=leg.iv_broker,
                )
                db.add(cr)

        # Flush so ChainRow inserts are visible to the quant query below
        # (session has autoflush=False so we must flush manually)
        if snap.status == "ok" and snap.legs:
            db.flush()

        # Quant layer: forward, own IV, smile IV, greeks
        if snap.status == "ok" and snap.legs:
            settings = get_settings()
            try:
                compute_quant_for_snapshot(
                    row.id, db,
                    r=settings.quant.r,
                    min_price=settings.quant.min_option_price,
                    max_spread_pct_atm=settings.quant.max_spread_pct_atm,
                    max_spread_pct_wing=settings.quant.max_spread_pct_wing,
                    regimes_cfg=settings.regimes,
                    features_cfg=settings.features,
                )
            except Exception as exc:
                log.error("Quant pipeline failed for snapshot %d: %s", row.id, exc)

    status_str = f"[{snap.status.upper()}]"
    n_legs = len(snap.legs) if snap.status == "ok" else 0
    log.info(
        "Snapshot %s %s %s %s %d legs latency=%sms",
        status_str, snap.symbol, snap.expiry, snap.source,
        n_legs, snap.latency_ms,
    )

    # M6: mark open positions after each successful snapshot
    if snap.status == "ok":
        try:
            mark_open_positions(
                snap_id=row.id,
                snap_ts_ist=str(snap.ts_ist),
                snap_dte_cal=float(snap.dte_cal or 0),
            )
        except Exception as exc:
            log.error("mark_open_positions failed: %s", exc)


# ---------------------------------------------------------------------------
# Scheduler setup
# ---------------------------------------------------------------------------

def _ensure_monthly_snapshot(settings) -> None:
    """On startup, write a monthly-expiry snapshot if none exists for today.

    This populates the DB so the frontend can compare DTEs immediately,
    without waiting for the next scheduled tick.
    """
    sym = settings.symbols.symbol
    today = dt.datetime.now(IST).date()
    try:
        monthly_expiry = nearest_expiry(today, expiry_type="monthly", target_dte=21)
    except Exception as exc:
        log.warning("_ensure_monthly_snapshot: could not compute monthly expiry: %s", exc)
        return

    with get_session() as db:
        existing = (
            db.query(SnapModel)
            .filter(
                SnapModel.symbol == sym,
                SnapModel.expiry == monthly_expiry.isoformat(),
                SnapModel.ts_ist >= today.isoformat(),
                SnapModel.status == "ok",
            )
            .first()
        )
        if existing:
            log.debug("_ensure_monthly_snapshot: monthly snap already present for %s", monthly_expiry)
            return

    log.info("_ensure_monthly_snapshot: fetching monthly chain for %s", monthly_expiry)
    write_snapshot(symbol=sym, expiry=monthly_expiry, expiry_type="monthly", target_dte=21)


def _build_scheduler(settings) -> BackgroundScheduler:
    tz = IST
    scheduler = BackgroundScheduler(timezone=tz)
    sym = settings.symbols.symbol

    # Regular trading-hours snapshots — weekly (near) AND monthly (target ~21 td)
    for time_str in settings.schedule.regular_times:
        h, m = (int(x) for x in time_str.split(":"))
        scheduler.add_job(
            write_snapshot,
            CronTrigger(hour=h, minute=m, timezone=tz, day_of_week="mon-fri"),
            kwargs={"symbol": sym, "expiry_type": "weekly", "target_dte": 5},
            id=f"snap_{h:02d}{m:02d}",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
        )
        scheduler.add_job(
            write_snapshot,
            CronTrigger(hour=h, minute=m, timezone=tz, day_of_week="mon-fri"),
            kwargs={"symbol": sym, "expiry_type": "monthly", "target_dte": 21},
            id=f"snap_monthly_{h:02d}{m:02d}",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
        )

    # Expiry-Tuesday extra: every 10 min from 13:00 to 14:50
    start_h, start_m = (int(x) for x in settings.schedule.expiry_extra_start.split(":"))
    end_h, end_m = (int(x) for x in settings.schedule.expiry_extra_end.split(":"))
    interval = settings.schedule.expiry_extra_interval_min

    # Generate the extra times on expiry Tuesdays (weekday=1)
    t = dt.time(start_h, start_m)
    end_t = dt.time(end_h, end_m)
    extra_idx = 0
    while t <= end_t:
        h, m = t.hour, t.minute
        scheduler.add_job(
            _expiry_tuesday_snapshot,
            CronTrigger(hour=h, minute=m, timezone=tz, day_of_week="tue"),
            kwargs={"symbol": sym},
            id=f"expiry_extra_{extra_idx}",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
        )
        extra_idx += 1
        total_m = h * 60 + m + interval
        t = dt.time(total_m // 60, total_m % 60)

    # Daily EOD (16:00 IST, Mon–Fri)
    eod_h, eod_m = (int(x) for x in settings.schedule.eod_time.split(":"))
    scheduler.add_job(
        _eod_job,
        CronTrigger(hour=eod_h, minute=eod_m, timezone=tz, day_of_week="mon-fri"),
        id="eod",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )

    # Weekly Sunday refit (10:00 IST)
    wkly_h, wkly_m = (int(x) for x in settings.schedule.weekly_refit_time.split(":"))
    scheduler.add_job(
        _weekly_refit,
        CronTrigger(hour=wkly_h, minute=wkly_m, timezone=tz, day_of_week="sun"),
        id="weekly_refit",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
    )

    return scheduler


def _expiry_tuesday_snapshot(symbol: str) -> None:
    """Extra snapshot on expiry Tuesdays — only fires if today is actually one."""
    now_ist = dt.datetime.now(IST)
    if is_expiry_tuesday(now_ist.date()):
        write_snapshot(symbol=symbol)
    # else: CronTrigger fires on all Tuesdays; we guard here at runtime


def _eod_job() -> None:
    """Daily EOD: fetch recent OHLC and upsert into daily_ohlc table."""
    settings = get_settings()
    feed = get_active_feed()
    if feed is None:
        log.warning("_eod_job: no active feed")
        return

    sym = settings.symbols.symbol
    log.info("EOD job: fetching OHLC for %s", sym)

    try:
        df = feed.ohlc_daily(sym, days=300)
    except Exception as exc:
        log.error("EOD OHLC fetch failed: %s", exc)
        return

    if df is None or df.empty:
        log.warning("EOD OHLC fetch returned no data")
        return

    upserted = 0
    with get_session() as db:
        for _, row in df.iterrows():
            date_str = str(row.get("date", ""))[:10]
            if not date_str or date_str < "2015-01-01":
                continue
            existing = db.get(DailyOHLC, (sym, date_str))
            if existing is None:
                db.add(DailyOHLC(
                    symbol=sym, date=date_str,
                    open=row.get("open"), high=row.get("high"),
                    low=row.get("low"),   close=row.get("close"),
                ))
                upserted += 1
            else:
                # Update if data changed (handles late corrections)
                existing.open  = row.get("open")
                existing.high  = row.get("high")
                existing.low   = row.get("low")
                existing.close = row.get("close")

    log.info("EOD OHLC upsert complete: %d new rows for %s", upserted, sym)


def _weekly_refit() -> None:
    """Sunday 10:00: WEEKEND_WEIGHT refit + backtest regeneration — added in M9."""
    log.info("Weekly refit job triggered")


# ---------------------------------------------------------------------------
# App lifecycle
# ---------------------------------------------------------------------------

_scheduler: BackgroundScheduler | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _scheduler
    settings = get_settings()

    # Database
    create_all_tables()
    log.info("Database ready: %s", "data/irondesk.db")

    # Seed killswitch row if absent
    with get_session() as db:
        if db.query(KillswitchState).count() == 0:
            db.add(KillswitchState(active=False, reason=None))

    # Feed
    feed = build_feed(settings)
    set_active_feed(feed)
    log.info("Active feed: %s", feed.name)

    # Scheduler
    _scheduler = _build_scheduler(settings)
    _scheduler.start()
    log.info(
        "Scheduler started (%d jobs registered)",
        len(_scheduler.get_jobs()),
    )

    # Immediately write monthly snapshot if not present for today
    _ensure_monthly_snapshot(settings)

    yield

    if _scheduler:
        _scheduler.shutdown(wait=False)
        log.info("Scheduler stopped")


# ---------------------------------------------------------------------------
# FastAPI app
# ---------------------------------------------------------------------------

app = FastAPI(
    title="IronDesk",
    description="Local NIFTY options strategy engine — read-only, paper mode default",
    version="0.1.0-M1",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173",
                   "http://localhost:8420", "http://127.0.0.1:8420"],
    allow_methods=["GET", "POST", "PATCH"],
    allow_headers=["*"],
)

app.include_router(health_routes.router,     prefix="/api", tags=["health"])
app.include_router(chain_routes.router,      prefix="/api", tags=["chain"])
app.include_router(features_routes.router,   prefix="/api", tags=["features"])
app.include_router(candidates_routes.router, prefix="/api", tags=["candidates"])
app.include_router(recommend_routes.router,  prefix="/api", tags=["recommend"])
app.include_router(positions_routes.router,  prefix="/api", tags=["positions"])
app.include_router(journal_routes.router,    prefix="/api", tags=["journal"])
app.include_router(backtest_routes.router,   prefix="/api", tags=["backtest"])
app.include_router(killswitch_routes.router, prefix="/api", tags=["killswitch"])


_FRONTEND_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "frontend")
if os.path.isdir(_FRONTEND_DIR):
    app.mount("/static", StaticFiles(directory=_FRONTEND_DIR), name="static")

    @app.get("/", include_in_schema=False)
    def root():
        return FileResponse(os.path.join(_FRONTEND_DIR, "index.html"))


@app.post("/api/refresh", tags=["health"])
def manual_refresh():
    """Trigger an immediate snapshot (rate-limited to 1 per 30 s by the feed's own limiter)."""
    settings = get_settings()
    sym = settings.symbols.symbol
    try:
        now_ist = dt.datetime.now(IST)
        expiry = nearest_expiry(now_ist.date(), expiry_type="weekly", target_dte=5)
        write_snapshot(symbol=sym, expiry=expiry)
        return {"status": "ok", "message": f"Snapshot triggered for {sym} {expiry}"}
    except Exception as exc:
        return {"status": "error", "message": str(exc)}


@app.post("/api/admin/seed", tags=["health"])
def admin_seed():
    """
    One-shot setup: fetch 300d OHLC then re-run the quant pipeline on all
    existing snapshots that have no feature_snapshot yet.
    """
    settings = get_settings()
    sym = settings.symbols.symbol

    # 1. OHLC via yfinance (reliable, no cookie dance)
    ohlc_inserted = 0
    try:
        import yfinance as yf
        ticker = yf.Ticker("^NSEI")
        df = ticker.history(period="5y", interval="1d")
        if not df.empty:
            with get_session() as db:
                for idx_ts, row in df.iterrows():
                    date_str = idx_ts.strftime("%Y-%m-%d")
                    if date_str < "2015-01-01":
                        continue
                    existing = db.get(DailyOHLC, (sym, date_str))
                    if existing is None:
                        db.add(DailyOHLC(
                            symbol=sym, date=date_str,
                            open=float(row.get("Open", 0) or 0),
                            high=float(row.get("High", 0) or 0),
                            low=float(row.get("Low",  0) or 0),
                            close=float(row.get("Close",0) or 0),
                        ))
                        ohlc_inserted += 1
                log.info("Seed: inserted %d OHLC rows via yfinance", ohlc_inserted)
        else:
            log.warning("yfinance returned empty dataframe, trying NSE scrape")
            _eod_job()
    except ImportError:
        log.warning("yfinance not installed, falling back to NSE scrape")
        _eod_job()
    except Exception as exc:
        log.error("Seed OHLC error: %s", exc)
        try:
            _eod_job()
        except Exception:
            pass

    # 2. Re-run quant pipeline on all snapshots missing features
    from backend.db.models import FeatureSnapshot as FeatSnap
    pipeline_ran = 0
    with get_session() as db:
        existing_feat_snap_ids = {
            r.snapshot_id for r in db.query(FeatSnap.snapshot_id).all()
        }
        snaps = (
            db.query(SnapModel)
            .filter(SnapModel.symbol == sym, SnapModel.status == "ok")
            .order_by(SnapModel.ts_ist.desc())
            .limit(10)
            .all()
        )
        for snap_row in snaps:
            if snap_row.id in existing_feat_snap_ids:
                continue
            try:
                compute_quant_for_snapshot(
                    snap_row.id, db,
                    r=settings.quant.r,
                    min_price=settings.quant.min_option_price,
                    max_spread_pct_atm=settings.quant.max_spread_pct_atm,
                    max_spread_pct_wing=settings.quant.max_spread_pct_wing,
                    regimes_cfg=settings.regimes,
                    features_cfg=settings.features,
                )
                pipeline_ran += 1
                log.info("Seed: ran pipeline for snapshot %d", snap_row.id)
            except Exception as exc:
                log.error("Seed pipeline error snap %d: %s", snap_row.id, exc)

    with get_session() as db:
        ohlc_total = db.query(DailyOHLC).filter(DailyOHLC.symbol == sym).count()
        feat_total = (
            db.query(FeatSnap)
            .join(SnapModel, FeatSnap.snapshot_id == SnapModel.id)
            .filter(SnapModel.symbol == sym)
            .count()
        )

    return {
        "status": "ok",
        "ohlc_inserted": ohlc_inserted,
        "ohlc_total": ohlc_total,
        "pipeline_ran_on": pipeline_ran,
        "feature_snapshots_total": feat_total,
    }


@app.post("/api/admin/refresh-chains", tags=["health"])
def admin_refresh_chains():
    """
    Immediately fetch chain snapshots for all relevant expiries:
      - nearest weekly  (target ~5 trading days)
      - nearest monthly (target ~21 trading days)

    Use this to populate multi-DTE data without waiting for the scheduler.
    """
    settings = get_settings()
    sym = settings.symbols.symbol
    results = []
    for expiry_type, target_dte in [("weekly", 5), ("monthly", 21)]:
        try:
            write_snapshot(symbol=sym, expiry_type=expiry_type, target_dte=target_dte)
            results.append({"expiry_type": expiry_type, "status": "ok"})
        except Exception as exc:
            results.append({"expiry_type": expiry_type, "status": "error", "detail": str(exc)})
    return {"status": "ok", "results": results}
