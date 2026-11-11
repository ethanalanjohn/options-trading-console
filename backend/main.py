"""
backend/main.py — FastAPI application with APScheduler snapshot writer.

Start with:  uvicorn backend.main:app --port 8420 --reload
Or via:      ./run.sh

The scheduler runs in a BackgroundScheduler (sync thread pool) so it
doesn't fight asyncio.  Every tick runs refresh_all_chains(): one sequential,
paced pass over the weekly target, the monthly target, every exchange-listed
expiry inside [schedule].capture_horizon_days and every open position's
expiry.  Each contract goes through write_snapshot() which:
  1. Picks the expiry from the exchange's own expiry list (calendar fallback)
  2. Calls the active feed to get the option chain
  3. Stamps the snapshot with the exchange's "data as of" time and skips it
     if we already hold that data — so re-fetching a closed market can never
     manufacture a fresh-looking snapshot
  4. Persists a chain_snapshot row (status='ok' or 'failed'); an empty or
     spot-less chain is always 'failed'
  5. Persists chain_row rows only when status='ok' — never fabricated rows

Staleness guard: the /recommend endpoint (M5) will refuse to emit a
recommendation if the most recent snapshot is older than
killswitch.data_staleness_min minutes.  /health surfaces this flag.

Sleep/wake: every chain job has misfire_grace_time=None + coalesce=True, so a
tick the machine slept through runs exactly once on wake; a `catch_up`
interval job additionally refreshes when the session is open and the newest
ok snapshot is older than [schedule].catch_up_after_s of market time.
"""
from __future__ import annotations
import datetime as dt
import logging
import os
import sys
import time
from contextlib import asynccontextmanager

import pytz
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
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
    is_trading_day, is_expiry_tuesday, is_nse_open_now,
    nearest_expiry, resolve_expiry,
    last_completed_session_date, market_age_seconds,
    SESSION_CLOSE, CLOSING_PRINT_GRACE,
)
from backend.feed.base import ChainSnapshot
from backend.feed.ohlc import clean_daily_bars, fetch_daily_ohlc
from backend.quant import pricing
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
from backend.api.routes import contracts as contracts_routes
from backend.api.routes import expiries as expiries_routes
from backend.quant.pipeline import compute_quant_for_snapshot
from backend.quant.playbook import mark_position
from backend.db.models import DailyOHLC, Position, PositionMark

log = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

IST = pytz.timezone("Asia/Kolkata")

# The exchange keeps publishing for a few minutes after 15:30 (closing print).
_CLOSE_GRACE = CLOSING_PRINT_GRACE
# Never hit the feed for the same contract more often than this.
_FETCH_MIN_INTERVAL_S = 30.0
_EXPIRY_LIST_TTL_S = 3600.0

_last_fetch: dict[tuple[str, str], float] = {}
_expiry_cache: dict[tuple[str, str], tuple[float, list[dt.date]]] = {}

# Indirections so tests can pin the clock and skip the inter-request pause.
_sleep = time.sleep


def _now_ist() -> dt.datetime:
    return dt.datetime.now(IST)


# ---------------------------------------------------------------------------
# Expiry resolution — exchange list first, calendar rules as fallback
# ---------------------------------------------------------------------------

def _listed_expiries(symbol: str) -> list[dt.date]:
    """Expiry dates the exchange currently lists (cached for an hour)."""
    feed = get_active_feed()
    if feed is None:
        return []
    key = (getattr(feed, "name", "?"), symbol)
    now = time.monotonic()
    hit = _expiry_cache.get(key)
    if hit and now - hit[0] < _EXPIRY_LIST_TTL_S:
        return hit[1]
    try:
        listed = sorted(set(feed.expiries(symbol) or []))
    except Exception as exc:
        log.warning("expiry list fetch failed: %s", exc)
        listed = []
    if listed:
        _expiry_cache[key] = (now, listed)
        return listed
    return hit[1] if hit else []          # an old list beats no list


def target_expiry(symbol: str, today: dt.date, expiry_type: str, target_dte: int) -> dt.date:
    """The expiry we track for `expiry_type` ("weekly" | "monthly")."""
    listed = [e for e in _listed_expiries(symbol) if e > today]
    if listed:
        return resolve_expiry(today, expiry_type, target_dte, listed)
    log.warning("No exchange expiry list — falling back to calendar rules for %s", expiry_type)
    return nearest_expiry(today, expiry_type=expiry_type, target_dte=target_dte)


def _is_expiry_day(symbol: str, today: dt.date) -> bool:
    return today in _listed_expiries(symbol) or is_expiry_tuesday(today)


# The two target contracts, in the order they are fetched on every pass.
TARGETS: tuple[tuple[str, int], ...] = (("weekly", 5), ("monthly", 21))


def horizon_expiries(symbol: str, today: dt.date, horizon_days: int) -> list[dt.date]:
    """Every exchange-listed expiry with 0 < calendar DTE <= horizon_days."""
    return sorted(
        e for e in set(_listed_expiries(symbol))
        if 0 < (e - today).days <= int(horizon_days)
    )


def tracked_expiries(
    symbol: str, today: dt.date, horizon_days: int | None = None,
) -> list[tuple[str, dt.date | None]]:
    """Ordered (label, expiry) pairs one refresh pass fetches.

    The weekly and monthly targets come first — so a failure part-way through
    the pass still leaves the primary chain fresh — followed by every other
    listed expiry inside the capture horizon, nearest first.  A target that
    cannot be resolved is kept as (label, None) so write_snapshot reports it.
    The targets are always included even when they lie beyond the horizon
    (e.g. a 45-day horizon on 2026-11-11 excludes the 2026-12-29 monthly).
    Both target entries are always present (when the weekly and the monthly
    resolve to the same date the second fetch is simply throttled, as before).
    """
    if horizon_days is None:
        horizon_days = get_settings().schedule.capture_horizon_days
    out: list[tuple[str, dt.date | None]] = []
    seen: set[dt.date] = set()
    for expiry_type, target_dte in TARGETS:
        try:
            e = target_expiry(symbol, today, expiry_type, target_dte)
        except Exception as exc:
            log.error("Could not determine %s expiry: %s", expiry_type, exc)
            out.append((expiry_type, None))
            continue
        seen.add(e)
        out.append((expiry_type, e))
    for e in horizon_expiries(symbol, today, horizon_days):
        if e not in seen:
            seen.add(e)
            out.append(("horizon", e))
    return out


# ---------------------------------------------------------------------------
# Core snapshot writer — called by scheduler on every tick
# ---------------------------------------------------------------------------

def write_snapshot(
    symbol: str | None = None,
    expiry: dt.date | None = None,
    expiry_type: str = "weekly",
    target_dte: int = 5,
    *,
    force: bool = False,
) -> str:
    """Fetch the current chain and persist it.  Never raises.

    Returns what happened: "ok", "failed", or "skipped:<reason>".

    `force` only bypasses the non-trading-day shortcut (used at startup and
    for manual refreshes so a missed closing snapshot can still be picked
    up).  It never bypasses the freshness checks in _stamp_and_persist.
    """
    try:
        settings = get_settings()
        feed = get_active_feed()
        if feed is None:
            log.warning("write_snapshot called before feed is initialised")
            return "skipped:no_feed"

        now_ist = _now_ist()
        sym = symbol or settings.symbols.symbol

        if not force and not is_trading_day(now_ist.date()):
            log.debug("write_snapshot: skipping — %s is not a trading day", now_ist.date())
            return "skipped:non_trading_day"

        if expiry is None:
            try:
                expiry = target_expiry(sym, now_ist.date(), expiry_type, target_dte)
            except Exception as exc:
                log.error("Could not determine expiry: %s", exc)
                return "skipped:no_expiry"

        key = (sym, expiry.isoformat())
        mono = time.monotonic()
        last = _last_fetch.get(key)
        if last is not None and mono - last < _FETCH_MIN_INTERVAL_S:
            return "skipped:throttled"
        _last_fetch[key] = mono

        log.info("write_snapshot: %s %s via %s", sym, expiry, feed.name)
        snap: ChainSnapshot = feed.chain(sym, expiry)
        return _stamp_and_persist(snap, now_ist, settings)
    except Exception as exc:                       # scheduler jobs must not die
        log.exception("write_snapshot failed: %s", exc)
        return "failed"


def _stamp_and_persist(snap: ChainSnapshot, now_ist: dt.datetime, settings) -> str:
    """Validate, time-stamp and store one fetched snapshot."""
    in_session = is_nse_open_now(now_ist) or (
        is_trading_day(now_ist.date()) and SESSION_CLOSE < now_ist.time() <= _CLOSE_GRACE
    )

    # An "ok" snapshot must actually contain a priced chain and a spot.
    if snap.status == "ok" and (not snap.legs or not snap.spot or snap.spot <= 0):
        snap.status, snap.legs = "failed", []
        snap.error = snap.error or "empty chain or missing spot"

    as_of = now_ist
    if snap.status == "ok" and snap.data_ts_ist:
        try:
            as_of = dt.datetime.fromisoformat(snap.data_ts_ist)
            if as_of.tzinfo is None:
                as_of = IST.localize(as_of)
        except ValueError:
            as_of = None
        if as_of is None or as_of > now_ist + dt.timedelta(minutes=5):
            snap.status, snap.legs = "failed", []
            snap.error = f"unusable exchange timestamp {snap.data_ts_ist!r}"
            as_of = now_ist
        else:
            # Stamp by when the data is from, not when we downloaded it.
            snap.ts_ist = as_of.isoformat(timespec="seconds")
            snap.ts_utc = (
                as_of.astimezone(dt.timezone.utc)
                .isoformat(timespec="seconds").replace("+00:00", "Z")
            )
            if _have_snapshot_at_or_after(snap.symbol, snap.expiry.isoformat(), snap.ts_ist):
                log.info(
                    "Snapshot skipped: %s %s — exchange data still as of %s",
                    snap.symbol, snap.expiry, snap.ts_ist,
                )
                return "skipped:no_new_data"
    elif snap.status == "ok" and not in_session:
        # Feed has no "as of" time, so outside the session we cannot tell a
        # live quote from a replay of the close.  Do not store it.
        log.info("Snapshot skipped: %s %s — market closed", snap.symbol, snap.expiry)
        return "skipped:market_closed"

    if snap.status != "ok" and not in_session:
        log.warning(
            "Feed fetch failed outside market hours (%s %s): %s",
            snap.symbol, snap.expiry, snap.error,
        )
        return "skipped:failed_outside_hours"

    as_of_date = as_of.date()
    dte_cal = (snap.expiry - as_of_date).days
    if dte_cal < 0:
        return "skipped:expired"
    snap.dte_cal = dte_cal
    # Weighted trading time to the 15:30 expiry close, including the part of
    # today's session still to run (so a 09:20 chain is not priced "as of the
    # close", and an expiry-day chain keeps a positive T until 15:30).
    snap.dte_eff = pricing.time_to_expiry(
        as_of, snap.expiry,
        convention=pricing.T_TRADING_WEIGHTED,
        weekend_weight=settings.quant.weekend_weight,
    )
    snap.weekend_weight = settings.quant.weekend_weight
    snap.r = settings.quant.r

    _persist_snapshot(snap)
    return snap.status


def _have_snapshot_at_or_after(symbol: str, expiry_iso: str, ts_ist: str) -> bool:
    with get_session() as db:
        return (
            db.query(SnapModel.id)
            .filter(
                SnapModel.symbol == symbol,
                SnapModel.expiry == expiry_iso,
                SnapModel.status == "ok",
                SnapModel.ts_ist >= ts_ist,
            )
            .first()
            is not None
        )


def mark_open_positions(snap_id: int) -> int:
    """Mark open/paper positions *in this snapshot's expiry* against it.

    Returns the number of marks written.  A position is only ever marked
    against a chain for its own contract month.
    """
    import json as _json
    from backend.quant.contracts import lot_size_for, ContractSpecError
    settings = get_settings()
    written = 0

    with get_session() as db:
        snap = db.get(SnapModel, snap_id)
        if snap is None or snap.status != "ok":
            return 0

        positions = (
            db.query(Position)
            .filter(
                Position.status.in_(["open", "paper"]),
                Position.symbol == snap.symbol,
                Position.expiry == snap.expiry,
            )
            .all()
        )
        if not positions:
            return 0

        rows = db.query(ChainRow).filter(ChainRow.snapshot_id == snap_id).all()

        for pos in positions:
            try:
                if not pos.legs_json:
                    continue
                if db.get(PositionMark, (pos.id, snap_id)) is not None:
                    continue
                legs = _json.loads(pos.legs_json)
                if not legs:
                    continue
                entry_credit = pos.entry_credit or 0.0
                stop_loss_pts = pos.stop_loss or (entry_credit * settings.exits.loss_multiple_fly)
                # The lot size this position carries: its contract spec as of
                # its entry date.  No record → no mark (never a guessed lot).
                try:
                    lot_size = lot_size_for(pos.symbol, pos.entry_date or (pos.opened_ist or "")[:10] or None, settings)
                except ContractSpecError as exc:
                    log.warning("position %d not marked: %s", pos.id, exc)
                    continue

                entry_dte = None
                if pos.entry_snapshot_id:
                    entry_snap = db.get(SnapModel, pos.entry_snapshot_id)
                    if entry_snap is not None and entry_snap.dte_cal:
                        entry_dte = float(entry_snap.dte_cal)
                if entry_dte is None:
                    try:
                        opened = (pos.entry_date or (pos.opened_ist or "")[:10])
                        entry_dte = float(
                            (dt.date.fromisoformat(pos.expiry) - dt.date.fromisoformat(opened)).days
                        )
                    except Exception:
                        entry_dte = 21.0

                result = mark_position(
                    legs=legs,
                    entry_credit=entry_credit,
                    max_loss=pos.max_loss_pts or stop_loss_pts,
                    n_lots=pos.n_lots or 1,
                    lot_size=lot_size,
                    entry_dte=entry_dte,
                    current_dte=float(snap.dte_cal or 0),
                    snap_ts_ist=str(snap.ts_ist),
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

                db.add(PositionMark(
                    position_id=pos.id,
                    snapshot_id=snap_id,
                    ts_ist=str(snap.ts_ist),
                    mtm=result.mtm_pts,
                    pct_of_target=result.pct_captured,
                    pct_of_stop=pct_of_stop,
                    net_delta=result.net_delta,
                    net_gamma=result.net_gamma,
                    net_vega=result.net_vega,
                    net_theta=result.net_theta,
                    alerts_json=alerts_json,
                ))
                written += 1
                if result.alerts:
                    log.info(
                        "Position %d alerts: %s",
                        pos.id,
                        [a.rule for a in result.alerts],
                    )
            except Exception as exc:
                log.error("Error marking position %d: %s", pos.id, exc)
    return written


def _persist_snapshot(snap: ChainSnapshot) -> int:
    """Write ChainSnapshot + ChainRows to the database.  Returns the row id."""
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
        # Read the id while the session is still open: after commit the ORM
        # object is expired and detached, and touching it raises.
        snap_id: int = row.id

        if snap.status == "ok" and snap.legs:
            for leg in snap.legs:
                db.add(ChainRow(
                    snapshot_id=snap_id,
                    strike=leg.strike,
                    opt_type=leg.opt_type,
                    bid=leg.bid,
                    ask=leg.ask,
                    mid=leg.mid,
                    ltp=leg.ltp,
                    bid_qty=leg.bid_qty,
                    ask_qty=leg.ask_qty,
                    oi=leg.oi,
                    prev_oi=leg.prev_oi,
                    volume=leg.volume,
                    iv_broker=leg.iv_broker,
                ))

            # Flush so ChainRow inserts are visible to the quant query below
            # (session has autoflush=False so we must flush manually)
            db.flush()

            # Quant layer: forward, own IV, smile IV, greeks
            settings = get_settings()
            try:
                compute_quant_for_snapshot(
                    snap_id, db,
                    r=settings.quant.r,
                    q=settings.quant.q,
                    min_price=settings.quant.min_option_price,
                    max_spread_pct_atm=settings.quant.max_spread_pct_atm,
                    max_spread_pct_wing=settings.quant.max_spread_pct_wing,
                    solver_iv_lo=settings.quant.solver_iv_lo,
                    solver_iv_hi=settings.quant.solver_iv_hi,
                    regimes_cfg=settings.regimes,
                    features_cfg=settings.features,
                )
            except Exception as exc:
                log.error("Quant pipeline failed for snapshot %d: %s", snap_id, exc)

    status_str = f"[{snap.status.upper()}]"
    n_legs = len(snap.legs) if snap.status == "ok" else 0
    log.info(
        "Snapshot %s %s %s %s %d legs latency=%sms%s",
        status_str, snap.symbol, snap.expiry, snap.source,
        n_legs, snap.latency_ms,
        f" error={snap.error}" if snap.status != "ok" and snap.error else "",
    )

    # M6: mark open positions after each successful snapshot
    if snap.status == "ok":
        try:
            n = mark_open_positions(snap_id)
            if n:
                log.info("Marked %d open position(s) against snapshot %d", n, snap_id)
        except Exception as exc:
            log.error("mark_open_positions failed: %s", exc)

    return snap_id


class _Pacer:
    """Keeps consecutive feed requests in one pass at least `spacing` s apart.

    `before()` pauses only when an earlier request in this pass actually hit
    the feed (a throttled or otherwise skipped contract costs nothing).
    """

    def __init__(self, spacing: float) -> None:
        self.spacing = max(0.0, float(spacing))
        self.requests = 0

    def before(self) -> None:
        if self.requests and self.spacing > 0:
            _sleep(self.spacing)

    def after(self, outcome: str) -> None:
        if not outcome.startswith("skipped:"):
            self.requests += 1


def snapshot_position_expiries(
    symbol: str | None = None, *, force: bool = False, pacer: _Pacer | None = None,
) -> list[str]:
    """Snapshot the contract month of every open position.

    The two tracked targets (weekly, monthly) roll forward over time; without
    this an open position would silently lose its chain and stop being marked.
    `pacer` (from refresh_all_chains) spaces these requests like the rest of
    the pass.
    """
    sym = symbol or get_settings().symbols.symbol
    today = _now_ist().date()
    with get_session() as db:
        raw = {
            e for (e,) in db.query(Position.expiry)
            .filter(Position.status.in_(["open", "paper"]), Position.symbol == sym)
            .distinct()
        }
    outcomes = []
    for e in sorted(x for x in raw if x):
        try:
            exp = dt.date.fromisoformat(e)
        except ValueError:
            continue
        if exp >= today:
            if pacer is not None:
                pacer.before()
            outcome = write_snapshot(symbol=sym, expiry=exp, force=force)
            if pacer is not None:
                pacer.after(outcome)
            outcomes.append(f"{e}:{outcome}")
    return outcomes


def _request_spacing_s(settings, feed) -> float:
    """Pause between consecutive feed requests in one pass: the configured
    spacing, or the feed's own token-bucket interval if that is longer."""
    spacing = float(settings.schedule.fetch_spacing_s)
    limiter = getattr(feed, "limiter", None)
    rate = getattr(limiter, "rate", None)
    if rate:
        spacing = max(spacing, 1.0 / float(rate))
    return max(0.0, spacing)


def refresh_all_chains(symbol: str | None = None, *, force: bool = False) -> list[dict]:
    """One sequential pass over every tracked contract.

    Order: weekly target, monthly target, every other listed expiry inside
    [schedule].capture_horizon_days (nearest first), then every open
    position's expiry.  Requests are paced by [schedule].fetch_spacing_s (or
    the feed's limiter, whichever is slower); a contract fetched within the
    last _FETCH_MIN_INTERVAL_S is skipped by write_snapshot's throttle, so
    calling this repeatedly is cheap.  Each result carries `expiry_type`,
    `status` and (new) `expiry`.
    """
    settings = get_settings()
    sym = symbol or settings.symbols.symbol
    today = _now_ist().date()
    pacer = _Pacer(_request_spacing_s(settings, get_active_feed()))
    results: list[dict] = []

    for label, expiry in tracked_expiries(sym, today):
        pacer.before()
        if expiry is None:
            # Target unresolved: let write_snapshot resolve/report it itself.
            target_dte = dict(TARGETS)[label]
            outcome = write_snapshot(symbol=sym, expiry_type=label, target_dte=target_dte, force=force)
        else:
            outcome = write_snapshot(symbol=sym, expiry=expiry, force=force)
        pacer.after(outcome)
        results.append({
            "expiry_type": label,
            "expiry": expiry.isoformat() if expiry else None,
            "status": outcome,
        })
    for item in snapshot_position_expiries(sym, force=force, pacer=pacer):
        results.append({"expiry_type": "position", "expiry": item.split(":", 1)[0], "status": item})
    return results


def _newest_ok_market_age_s(symbol: str, now: dt.datetime) -> float | None:
    """Market-time age of the newest ok snapshot of any contract, or None
    when there is no snapshot at all (treated as infinitely stale)."""
    with get_session() as db:
        row = (
            db.query(SnapModel.ts_ist)
            .filter(SnapModel.symbol == symbol, SnapModel.status == "ok")
            .order_by(SnapModel.ts_ist.desc(), SnapModel.id.desc())
            .first()
        )
    if row is None or not row[0]:
        return None
    try:
        return market_age_seconds(str(row[0]), now)
    except (TypeError, ValueError):
        return None


def _chain_is_stale(symbol: str, now: dt.datetime, settings) -> tuple[bool, float | None, int]:
    """(stale?, age_s, limit_s) under the catch-up rule."""
    limit = settings.schedule.catch_up_after_seconds()
    age = _newest_ok_market_age_s(symbol, now)
    return (age is None or age > limit), age, limit


def catch_up_job(symbol: str | None = None) -> str:
    """Interval job: fetch once when the session is open and the newest ok
    snapshot is older (market time) than [schedule].catch_up_after_s.

    Covers a machine that slept through its cron ticks (the ticks are also
    given misfire_grace_time=None, but a laptop can wake after the last tick
    of the day) and a feed outage.  Never fetches outside session hours and
    goes through write_snapshot's per-contract throttle.  Never raises.
    """
    try:
        settings = get_settings()
        sym = symbol or settings.symbols.symbol
        now = _now_ist()
        if not is_nse_open_now(now):
            return "skipped:market_closed"
        stale, age, limit = _chain_is_stale(sym, now, settings)
        if not stale:
            return "fresh"
        log.warning(
            "catch_up: newest ok snapshot is %s of market time old (limit %d s) — refreshing all chains",
            "absent" if age is None else f"{age:.0f} s", limit,
        )
        refresh_all_chains(sym, force=False)
        return "triggered"
    except Exception as exc:                       # scheduler jobs must not die
        log.exception("catch_up job failed: %s", exc)
        return "failed"


# ---------------------------------------------------------------------------
# Daily OHLC
# ---------------------------------------------------------------------------

def refresh_daily_ohlc(symbol: str | None = None, days: int = 400) -> dict:
    """Fetch, validate and upsert daily bars.  Never raises.

    Existing rows are corrected when the source disagrees (a bar captured
    mid-session is replaced by the final one).
    """
    import pandas as pd

    sym = symbol or get_settings().symbols.symbol
    feed = get_active_feed()
    now_ist = dt.datetime.now(IST)
    out = {"inserted": 0, "updated": 0, "last_date": None, "stale": None}

    df = pd.DataFrame()
    if feed is not None:
        try:
            df = clean_daily_bars(feed.ohlc_daily(sym, days=days), now_ist)
        except Exception as exc:
            log.warning("OHLC refresh: feed.ohlc_daily failed: %s", exc)
    if df.empty:
        df = fetch_daily_ohlc(sym, days=days)

    # Today's bar straight from the exchange if history does not have it yet.
    today_iso = now_ist.date().isoformat()
    today_fn = getattr(feed, "today_ohlc", None)
    if callable(today_fn) and (df.empty or df["date"].iloc[-1] < today_iso):
        try:
            bar = today_fn(sym)
            if bar:
                df = clean_daily_bars(pd.concat([df, pd.DataFrame([bar])], ignore_index=True), now_ist)
        except Exception as exc:
            log.warning("OHLC refresh: today_ohlc failed: %s", exc)

    if df.empty:
        log.error("OHLC refresh: no data from any source for %s", sym)
    else:
        with get_session() as db:
            for rec in df.to_dict("records"):
                existing = db.get(DailyOHLC, (sym, rec["date"]))
                if existing is None:
                    db.add(DailyOHLC(symbol=sym, date=rec["date"], open=rec["open"],
                                     high=rec["high"], low=rec["low"], close=rec["close"]))
                    out["inserted"] += 1
                elif any(abs((getattr(existing, k) or 0.0) - rec[k]) > 0.011
                         for k in ("open", "high", "low", "close")):
                    existing.open, existing.high = rec["open"], rec["high"]
                    existing.low, existing.close = rec["low"], rec["close"]
                    out["updated"] += 1

    with get_session() as db:
        last = (
            db.query(DailyOHLC.date).filter(DailyOHLC.symbol == sym)
            .order_by(DailyOHLC.date.desc()).first()
        )
    out["last_date"] = last[0] if last else None
    expected = last_completed_session_date(now_ist).isoformat()
    out["stale"] = out["last_date"] is None or out["last_date"] < expected
    log.log(
        logging.ERROR if out["stale"] else logging.INFO,
        "OHLC refresh %s: +%d new, %d corrected, last bar %s (expected ≥ %s)",
        sym, out["inserted"], out["updated"], out["last_date"], expected,
    )
    return out


# ---------------------------------------------------------------------------
# Scheduler setup
# ---------------------------------------------------------------------------

def _startup_refresh() -> None:
    """Runs once after startup, off the event loop: bring price history up to
    date first (features depend on it), then pick up any chain data we lack.

    The chain refresh follows the catch-up rule: it only fetches when the
    newest ok snapshot is older, in market time, than
    [schedule].catch_up_after_s (or there is none).  A restart in the evening
    after the close was captured therefore makes no feed request; a restart
    after a missed close still does (force=True keeps the non-trading-day
    shortcut out of the way, and the exchange-time stamping in
    _stamp_and_persist decides whether anything is actually stored).
    """
    try:
        refresh_daily_ohlc()
    except Exception as exc:
        log.error("startup OHLC refresh failed: %s", exc)
    try:
        settings = get_settings()
        sym = settings.symbols.symbol
        stale, age, limit = _chain_is_stale(sym, _now_ist(), settings)
        if not stale:
            log.info(
                "startup chain refresh skipped: newest ok snapshot is %.0f s of market time old (limit %d s)",
                age, limit,
            )
            return
        log.info("startup chain refresh: %s", refresh_all_chains(sym, force=True))
    except Exception as exc:
        log.error("startup chain refresh failed: %s", exc)


# Options shared by every chain/snapshot job.  misfire_grace_time=None: a tick
# the process could not fire on time (machine asleep, long GC, feed hang) is
# still run as soon as the scheduler wakes instead of being logged as missed —
# APScheduler's default grace is 1 s, which silently dropped every 09:20–13:50
# IST tick on 2026-11-11 after an overnight sleep.  coalesce=True folds all
# missed runs of a job into exactly one catch-up run; max_instances=1 stops
# that run from overlapping the next scheduled one.
_CHAIN_JOB_OPTS = dict(
    replace_existing=True,
    coalesce=True,
    max_instances=1,
    misfire_grace_time=None,
)


def _build_scheduler(settings) -> BackgroundScheduler:
    tz = IST
    scheduler = BackgroundScheduler(timezone=tz)
    sym = settings.symbols.symbol

    # Regular trading-hours snapshots: one sequential pass per tick over the
    # weekly target, the monthly target, every listed expiry inside the
    # capture horizon and every open position's expiry (refresh_all_chains).
    # One job per tick (not three firing in the same second) so the feed's
    # single requests.Session is never used from two threads at once and the
    # inter-request pacing holds.
    for time_str in settings.schedule.regular_times:
        h, m = (int(x) for x in time_str.split(":"))
        scheduler.add_job(
            _tick_snapshot,
            CronTrigger(hour=h, minute=m, timezone=tz, day_of_week="mon-fri"),
            kwargs={"symbol": sym},
            id=f"snap_{h:02d}{m:02d}",
            **_CHAIN_JOB_OPTS,
        )

    # Expiry-day extra: every 10 min from 13:00 to 14:50
    start_h, start_m = (int(x) for x in settings.schedule.expiry_extra_start.split(":"))
    end_h, end_m = (int(x) for x in settings.schedule.expiry_extra_end.split(":"))
    interval = settings.schedule.expiry_extra_interval_min

    # Registered for every weekday (a holiday moves expiry off Tuesday);
    # _expiry_day_snapshot checks at run time whether today is an expiry.
    t = dt.time(start_h, start_m)
    end_t = dt.time(end_h, end_m)
    extra_idx = 0
    while t <= end_t:
        h, m = t.hour, t.minute
        scheduler.add_job(
            _expiry_day_snapshot,
            CronTrigger(hour=h, minute=m, timezone=tz, day_of_week="mon-fri"),
            kwargs={"symbol": sym},
            id=f"expiry_extra_{extra_idx}",
            **_CHAIN_JOB_OPTS,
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
        **_CHAIN_JOB_OPTS,
    )

    # Sleep/wake + outage watchdog: cheap DB check every catch_up_interval_s,
    # fetches only when the session is open and the data is stale (see
    # catch_up_job).  Also a chain job, so the same misfire handling applies.
    scheduler.add_job(
        catch_up_job,
        IntervalTrigger(seconds=int(settings.schedule.catch_up_interval_s), timezone=tz),
        kwargs={"symbol": sym},
        id="catch_up",
        **_CHAIN_JOB_OPTS,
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


def _tick_snapshot(symbol: str) -> list[dict]:
    """Regular tick: one sequential pass over every tracked expiry."""
    try:
        return refresh_all_chains(symbol)
    except Exception as exc:                       # scheduler jobs must not die
        log.exception("tick snapshot failed: %s", exc)
        return []


def _expiry_day_snapshot(symbol: str) -> None:
    """Extra snapshots on expiry day — only fires if today is actually one.
    Refreshes every tracked expiry, not only the weekly target, so the
    monthly is also current on expiry afternoons.  (Today's own expiring
    contract is fetched only when an open position holds it, as before.)"""
    today = _now_ist().date()
    if _is_expiry_day(symbol, today):
        _tick_snapshot(symbol)


# Backwards-compatible name
_expiry_tuesday_snapshot = _expiry_day_snapshot


def _eod_job() -> None:
    """Daily EOD: capture the closing chain, then update daily OHLC."""
    try:
        refresh_all_chains()
    except Exception as exc:
        log.error("EOD chain refresh failed: %s", exc)
    refresh_daily_ohlc()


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

    # Catch up on price history and chains in the scheduler's thread pool so
    # a slow or unreachable feed cannot hold up the API coming online.
    _scheduler.add_job(_startup_refresh, id="startup_refresh", replace_existing=True)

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
app.include_router(contracts_routes.router,  prefix="/api", tags=["contracts"])
app.include_router(expiries_routes.router,   prefix="/api", tags=["expiries"])


_FRONTEND_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "frontend")
if os.path.isdir(_FRONTEND_DIR):
    app.mount("/static", StaticFiles(directory=_FRONTEND_DIR), name="static")

    @app.get("/", include_in_schema=False)
    def root():
        return FileResponse(os.path.join(_FRONTEND_DIR, "index.html"))


@app.post("/api/refresh", tags=["health"])
def manual_refresh():
    """Fetch the tracked chains now.  Each contract is fetched at most once
    per 30 s, and nothing is stored unless the exchange has newer data."""
    results = refresh_all_chains(force=True)
    return {"status": "ok", "results": results}


@app.post("/api/admin/seed", tags=["health"])
def admin_seed():
    """
    One-shot setup: load ~5 years of daily OHLC, then run the quant pipeline
    on recent snapshots that have no feature_snapshot yet.
    """
    settings = get_settings()
    sym = settings.symbols.symbol

    # 1. Daily OHLC (validated; existing rows are corrected, not skipped)
    ohlc = refresh_daily_ohlc(sym, days=1300)
    ohlc_inserted = ohlc["inserted"]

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
                    q=settings.quant.q,
                    min_price=settings.quant.min_option_price,
                    max_spread_pct_atm=settings.quant.max_spread_pct_atm,
                    max_spread_pct_wing=settings.quant.max_spread_pct_wing,
                    solver_iv_lo=settings.quant.solver_iv_lo,
                    solver_iv_hi=settings.quant.solver_iv_hi,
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
        "ohlc_corrected": ohlc["updated"],
        "ohlc_last_date": ohlc["last_date"],
        "ohlc_stale": ohlc["stale"],
        "ohlc_total": ohlc_total,
        "pipeline_ran_on": pipeline_ran,
        "feature_snapshots_total": feat_total,
    }


@app.post("/api/admin/refresh-chains", tags=["health"])
def admin_refresh_chains():
    """
    Fetch chain snapshots for all tracked expiries now:
      - nearest weekly  (target ~5 trading days)
      - nearest monthly (target ~21 trading days)
      - every other listed expiry within [schedule].capture_horizon_days
      - the expiry of every open position

    Safe to call repeatedly: fetches are throttled and a snapshot is only
    stored when the exchange has data newer than what is already held.
    """
    return {"status": "ok", "results": refresh_all_chains(force=True)}
