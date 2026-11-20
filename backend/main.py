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

H2 (V1-grade forward capture): a full pass at [schedule].v1_decision_time
(15:00 for rule version 2; run by the paper eval job right after the decision
capture, or as a regular tick when the capture is off), a 15-min mark grid (`mark_HHMM` → _mark_tick, 09:30–15:15), the
exchange "as of" stamp and our fetch time on every chain_snapshot, and an
evening `history_eod` job (H1 bhavcopy ingest + India VIX refresh).

Sleep/wake: every chain job has misfire_grace_time=None + coalesce=True, so a
tick the machine slept through runs exactly once on wake; a `catch_up`
interval job additionally refreshes when the session is open and the newest
ok snapshot is older than [schedule].catch_up_after_s of market time.

Stage 5 event calendar (backend/eventcal/jobs.py): `eventcal_refresh` daily
07:30 IST (per-source register cadence), `eventcal_horizon_watch` daily 07:35,
`eventcal_verify` Sun 08:00 — same misfire/coalesce options — plus an
`eventcal_startup` catch-up after every start.

Evening history (backend/history/jobs.py): `history_eod` 18:45 Mon–Fri, late-
bhavcopy retries `history_retry_evening` 21:30 Mon–Fri and
`history_retry_morning` 08:30 Tue–Sat (only trade dates still not ok in
bhavcopy_file_log), each followed by the incremental vol_feature_history
backfill; `vol_history_verify` Sun 08:15 (read-only, mismatches surface in
/api/calendar/health); `history_startup` catch-up after every start.

Decision-window guard: none of those eventcal_* / history_* jobs is scheduled
in market hours, and one that a wake or restart fires inside [decision time -
20 min, 15:30) on a trading day is deferred to one run at 15:30
(_decision_quiet), so it never contends with the 15:00 decision capture.
"""
from __future__ import annotations
import datetime as dt
import functools
import logging
import os
import sys
import threading
import time
from contextlib import asynccontextmanager

import pytz
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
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
from backend.api.routes import history as history_routes
from backend.api.routes import rules as rules_routes
from backend.api.routes import experiments as experiments_routes
from backend.api.routes import calendar as calendar_routes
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
    min_interval_s: float | None = None,
    not_before: dt.datetime | None = None,
) -> str:
    """Fetch the current chain and persist it.  Never raises.

    Returns what happened: "ok", "failed", or "skipped:<reason>".

    `force` only bypasses the non-trading-day shortcut (used at startup and
    for manual refreshes so a missed closing snapshot can still be picked
    up).  It never bypasses the freshness checks in _stamp_and_persist.

    `min_interval_s` overrides the per-contract throttle
    (_FETCH_MIN_INTERVAL_S) for one call; `not_before` (the V1 decision
    capture) refuses to store a chain whose exchange stamp is earlier than
    that instant ("skipped:before_not_before") — see capture_decision_quotes.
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
        min_gap = _FETCH_MIN_INTERVAL_S if min_interval_s is None else max(0.0, float(min_interval_s))
        if last is not None and mono - last < min_gap:
            return "skipped:throttled"
        _last_fetch[key] = mono

        log.info("write_snapshot: %s %s via %s", sym, expiry, feed.name)
        snap: ChainSnapshot = feed.chain(sym, expiry)
        return _stamp_and_persist(snap, now_ist, settings, not_before=not_before)
    except Exception as exc:                       # scheduler jobs must not die
        log.exception("write_snapshot failed: %s", exc)
        return "failed"


def _stamp_and_persist(snap: ChainSnapshot, now_ist: dt.datetime, settings,
                       *, not_before: dt.datetime | None = None) -> str:
    """Validate, time-stamp and store one fetched snapshot.

    `not_before`: an ok chain whose as-of time (exchange stamp, else the
    fetch time) is earlier than this instant is not stored
    ("skipped:before_not_before").  Used only by the V1 decision capture,
    whose polls would otherwise store a run of pre-decision chains."""
    # When we asked; kept even when ts_ist is re-stamped to the exchange time.
    snap.fetched_ts_ist = now_ist.isoformat(timespec="seconds")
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
        elif not_before is not None and as_of < not_before:
            log.info("Snapshot skipped: %s %s — exchange data as of %s is before %s",
                     snap.symbol, snap.expiry, as_of.isoformat(timespec="seconds"),
                     not_before.isoformat(timespec="seconds"))
            return "skipped:before_not_before"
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
    elif snap.status == "ok" and not_before is not None and now_ist < not_before:
        # No exchange stamp: the fetch time is the as-of time.
        return "skipped:before_not_before"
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
            data_ts_ist=snap.data_ts_ist,
            fetched_ts_ist=getattr(snap, "fetched_ts_ist", None),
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


# Only one refresh pass at a time.  Regular ticks, 15-min mark ticks,
# expiry-day extras (13:00/13:30/14:00/14:30 coincide with the mark grid),
# catch-up and manual refreshes all go through refresh_all_chains; the lock
# keeps the feed's single requests.Session on one thread and the pacing
# intact.  A pass that has to wait runs after the current one (its contracts
# fetched < _FETCH_MIN_INTERVAL_S ago are then throttled, costing nothing).
_PASS_LOCK = threading.Lock()
_PASS_LOCK_TIMEOUT_S = 900.0
_monotonic = time.monotonic


def refresh_all_chains(
    symbol: str | None = None, *, force: bool = False,
    entries: list[tuple[str, dt.date | None]] | None = None,
    budget_s: float | None = None,
) -> list[dict]:
    """One sequential pass over every tracked contract.

    Order: weekly target, monthly target, every other listed expiry inside
    [schedule].capture_horizon_days (nearest first), then every open
    position's expiry.  Requests are paced by [schedule].fetch_spacing_s (or
    the feed's limiter, whichever is slower); a contract fetched within the
    last _FETCH_MIN_INTERVAL_S is skipped by write_snapshot's throttle, so
    calling this repeatedly is cheap.  Each result carries `expiry_type`,
    `status` and (new) `expiry`.

    `entries` (H2 mark ticks) replaces the tracked list; open positions'
    expiries are always fetched.  `budget_s` stops the tracked loop once that
    much wall time has passed (remaining entries report
    "skipped:tick_budget"), so a feed outage with retries cannot make one
    tick run into the next.
    """
    if not _PASS_LOCK.acquire(timeout=_PASS_LOCK_TIMEOUT_S):
        log.error("refresh pass skipped: another pass held the lock for %.0f s", _PASS_LOCK_TIMEOUT_S)
        return []
    try:
        return _refresh_all_chains_locked(symbol, force=force, entries=entries, budget_s=budget_s)
    finally:
        _PASS_LOCK.release()


def _refresh_all_chains_locked(symbol, *, force, entries, budget_s) -> list[dict]:
    settings = get_settings()
    sym = symbol or settings.symbols.symbol
    today = _now_ist().date()
    pacer = _Pacer(_request_spacing_s(settings, get_active_feed()))
    results: list[dict] = []
    t0 = _monotonic()

    for label, expiry in (tracked_expiries(sym, today) if entries is None else entries):
        if budget_s is not None and _monotonic() - t0 > budget_s:
            results.append({"expiry_type": label,
                            "expiry": expiry.isoformat() if expiry else None,
                            "status": "skipped:tick_budget"})
            continue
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
    skipped_budget = sum(1 for r in results if r["status"] == "skipped:tick_budget")
    if skipped_budget:
        log.warning("refresh pass hit its %.0f s budget: %d contract(s) not fetched",
                    budget_s, skipped_budget)
    return results


# ---------------------------------------------------------------------------
# H2 — 15-minute mark ticks: which expiries, and how long a pass takes
# ---------------------------------------------------------------------------

def band_entries(
    entries: list[tuple[str, dt.date | None]], today: dt.date, dte_min: int, dte_max: int,
) -> list[tuple[str, dt.date | None]]:
    """Keep only entries whose calendar DTE is in [dte_min, dte_max].
    An unresolved target (expiry None) is dropped: the regular ticks report it."""
    return [
        (label, e) for label, e in entries
        if e is not None and int(dte_min) <= (e - today).days <= int(dte_max)
    ]


def estimate_pass_seconds(n_contracts: int, spacing_s: float, per_fetch_s: float) -> float:
    """Wall time of one sequential pass: every fetch plus the pause before
    every fetch but the first (see _Pacer)."""
    n = max(0, int(n_contracts))
    return n * max(0.0, per_fetch_s) + max(0, n - 1) * max(0.0, spacing_s)


def _recent_fetch_seconds(symbol: str, n: int = 40) -> float | None:
    """Median measured fetch time (latency_ms) of the newest `n` snapshots,
    failed ones included (a failure's latency includes its retries).  None
    when nothing has been measured yet."""
    with get_session() as db:
        vals = [
            v for (v,) in db.query(SnapModel.latency_ms)
            .filter(SnapModel.symbol == symbol, SnapModel.latency_ms.isnot(None))
            .order_by(SnapModel.id.desc())
            .limit(int(n))
        ]
    if not vals:
        return None
    vals.sort()
    mid = len(vals) // 2
    med = vals[mid] if len(vals) % 2 else (vals[mid - 1] + vals[mid]) / 2.0
    return float(med) / 1000.0


def plan_mark_tick(symbol: str, today: dt.date, settings) -> dict:
    """Decide what one 15-min mark tick fetches.

    Returns {"scope", "entries", "n_full", "estimate_full_s", "per_fetch_s",
    "spacing_s", "budget_s"}.  scope "full" re-uses the regular tick's list;
    "band" keeps calendar DTE in [mark_band_dte_min, mark_band_dte_max].
    With mark_scope="auto" the band is used only when the full pass is
    estimated to exceed mark_tick_budget_s.
    """
    cfg = settings.schedule
    full = tracked_expiries(symbol, today)
    spacing = _request_spacing_s(settings, get_active_feed())
    measured = _recent_fetch_seconds(symbol)
    per_fetch = measured if measured is not None else float(cfg.est_chain_fetch_s)
    est_full = estimate_pass_seconds(len(full), spacing, per_fetch)
    budget = float(cfg.mark_tick_budget_s)
    mode = str(cfg.mark_scope).lower()
    if mode not in ("auto", "full", "band"):
        log.warning("unknown [schedule].mark_scope %r — using 'auto'", cfg.mark_scope)
        mode = "auto"
    if mode == "auto":
        mode = "band" if est_full > budget else "full"
    entries = full if mode == "full" else band_entries(
        full, today, cfg.mark_band_dte_min, cfg.mark_band_dte_max)
    return {
        "scope": mode, "entries": entries, "n_full": len(full),
        "estimate_full_s": est_full, "per_fetch_s": per_fetch,
        "per_fetch_measured": measured is not None,
        "spacing_s": spacing, "budget_s": budget,
    }


def _mark_tick(symbol: str) -> list[dict]:
    """15-min mark tick: a chain capture of every horizon expiry (or, when a
    full pass would not fit mark_tick_budget_s, of the DTE band), plus every
    open position's expiry.  Never raises."""
    try:
        now = _now_ist()
        if not is_trading_day(now.date()):
            return []
        settings = get_settings()
        plan = plan_mark_tick(symbol, now.date(), settings)
        log.info(
            "mark tick %s: scope=%s, %d of %d tracked expiries; full pass est. %.0f s "
            "(%.2f s/fetch %s + %.1f s spacing), budget %.0f s",
            now.strftime("%H:%M"), plan["scope"], len(plan["entries"]), plan["n_full"],
            plan["estimate_full_s"], plan["per_fetch_s"],
            "measured" if plan["per_fetch_measured"] else "assumed",
            plan["spacing_s"], plan["budget_s"],
        )
        return refresh_all_chains(symbol, entries=plan["entries"], budget_s=plan["budget_s"])
    except Exception as exc:                       # scheduler jobs must not die
        log.exception("mark tick failed: %s", exc)
        return []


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


# Decision-window guard (Stage 5 integration).  The eventcal_* and history_*
# background jobs are scheduled outside market hours, but on a laptop a run
# missed during sleep fires on WAKE (misfire_grace_time=None above) and a
# restart (uvicorn --reload, a deploy) runs the startup catch-ups at once.  A
# wake or restart just before the decision time would then fetch, write and
# occupy scheduler threads (eventcal / history locks wait up to 30 min) while
# v1_paper_eval_job captures the decision quotes under _PASS_LOCK.  So such a
# run that STARTS inside [decision time - decision_quiet_before_min,
# decision_quiet_until) on a trading day is deferred to ONE one-shot run at
# decision_quiet_until (id "<job>_deferred", replace_existing: any number of
# fires during the window = one deferred run; same wake-safe options, so a
# deferred run the laptop sleeps through runs once on the next wake).  The job
# re-reads its own gating when it finally runs, so nothing is double-run.
# Without a running scheduler (tests, CLI) the job runs at once: a deferral
# that could not be scheduled would lose the run.  The chain / decision /
# mark / eod / refit jobs are never wrapped.
def _decision_quiet_bounds(settings) -> tuple[dt.time, dt.time]:
    """[start, end) of the quiet window, IST.  The decision time comes from
    the PAPER rule version (rules are authoritative, as in _build_scheduler)."""
    try:
        from backend.rules import paper as _paper
        dh, dm = _paper.decision_hm()
    except Exception:                              # pragma: no cover - rules load at start
        dh, dm = (int(x) for x in settings.schedule.v1_decision_time.split(":"))
    before = max(0, int(getattr(settings.schedule, "decision_quiet_before_min", 20)))
    start_min = max(0, dh * 60 + dm - before)
    eh, em = (int(x) for x in str(getattr(settings.schedule, "decision_quiet_until", "15:30")).split(":"))
    return dt.time(start_min // 60, start_min % 60), dt.time(eh, em)


def _decision_window_until(now_ist: dt.datetime, bounds: tuple[dt.time, dt.time]) -> dt.datetime | None:
    """The window end (IST) when `now_ist` is inside the quiet window of a
    trading day, else None."""
    start, end = bounds
    if not (start <= now_ist.time() < end) or not is_trading_day(now_ist.date()):
        return None
    return IST.localize(dt.datetime.combine(now_ist.date(), end))


def _seconds_to_window_start(now_ist: dt.datetime, bounds: tuple[dt.time, dt.time]) -> float | None:
    """Seconds from `now_ist` to TODAY's window start when that is still
    ahead on a trading day, else None (the next start is then on a later
    trading day, ~23 h or more away: beyond any module lock wait)."""
    if now_ist.time() >= bounds[0] or not is_trading_day(now_ist.date()):
        return None
    return (IST.localize(dt.datetime.combine(now_ist.date(), bounds[0])) - now_ist).total_seconds()


def _decision_quiet(job_id: str, func, bounds: tuple[dt.time, dt.time]):
    """`func` wrapped with the decision-window guard (see above).  Keeps the
    job's name, args and kwargs; never raises on its own account (a failing
    guard logs and runs the job).  While the job runs, its module lock waits
    (eventcal / history / alerts) are capped at the window start and
    re-checked once the lock is held (backend/quiet_window.py); a run stopped
    by either is deferred exactly like a fire inside the window."""
    from backend import quiet_window as QW

    def defer(sched, now, until, args, kwargs, why):
        sched.add_job(guarded, DateTrigger(run_date=until, timezone=IST), args=args, kwargs=kwargs,
                      id=f"{job_id}_deferred", **_CHAIN_JOB_OPTS)
        log.info("%s %s at %s IST inside the decision window %s-%s: deferred to %s IST "
                 "(one run; the decision capture is not contended)", job_id, why, now.strftime("%H:%M:%S"),
                 bounds[0].strftime("%H:%M"), bounds[1].strftime("%H:%M"), until.strftime("%H:%M"))
        return {"job": job_id, "outcome": "deferred", "until": until.isoformat()}

    @functools.wraps(func)
    def guarded(*args, **kwargs):
        sched = None
        try:
            sched = _scheduler
            now = _now_ist()
            until = _decision_window_until(now, bounds)
            if until is not None and sched is not None and sched.running:
                return defer(sched, now, until, args, kwargs, "fired")
        except Exception as exc:                   # the guard must never cost the run
            log.exception("decision-window guard for %s failed (%s): running the job now", job_id, exc)
            sched = None
        if sched is None or not sched.running:     # a deferral could not be scheduled: run as is
            return func(*args, **kwargs)
        with QW.armed(job_id, lambda: _seconds_to_window_start(_now_ist(), bounds),
                      lambda: _decision_window_until(_now_ist(), bounds) is not None) as ctx:
            out = func(*args, **kwargs)
        if not ctx.deferred:
            return out
        try:
            now = _now_ist()
            until = (_decision_window_until(now, bounds)
                     or IST.localize(dt.datetime.combine(now.date(), bounds[1])))
            res = defer(sched, now, until, args, kwargs, f"stopped ({ctx.deferred})")
            res["reason"] = ctx.deferred
            return res
        except Exception as exc:                   # never raises; the run did no work (lock not taken)
            log.exception("decision-window deferral of %s failed (%s): run skipped", job_id, exc)
            return out

    guarded._decision_quiet_job_id = job_id
    return guarded


def _startup_catchup_jobs(settings) -> list[tuple[str, object]]:
    """The post-start catch-ups (the in-memory job store forgets runs missed
    while the app was down), each behind the decision-window guard."""
    bounds = _decision_quiet_bounds(settings)
    out: list[tuple[str, object]] = []
    # Stage 5: event-calendar catch-up: cadence-gated refresh, the horizon
    # watch if not run today, verify if none in the last 7 days.
    if getattr(settings.schedule, "eventcal_jobs_enabled", True):
        from backend.eventcal import jobs as _ecj
        out.append(("eventcal_startup", _decision_quiet("eventcal_startup", _ecj.eventcal_startup_catchup, bounds)))
    # Late-bhavcopy retry + overdue vol history verify (backend/history/jobs.py;
    # same eligibility rules as the cron slots).
    if settings.schedule.history_eod_enabled:
        out.append(("history_startup", _decision_quiet("history_startup", history_startup_catchup, bounds)))
    return out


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
    # The decision time comes from the PAPER rule version's template (rules
    # are authoritative); [schedule].v1_decision_time must agree, and is
    # overridden with a warning when it does not.
    from backend.rules import paper as _paper
    ph, pm = _paper.decision_hm()
    rule_hm = f"{ph:02d}:{pm:02d}"
    if settings.schedule.v1_decision_time != rule_hm:
        log.warning("[schedule].v1_decision_time %s disagrees with the paper rule version's decision time %s "
                    "(rules toml [experiment].paper_rule_version): scheduling at %s",
                    settings.schedule.v1_decision_time, rule_hm, rule_hm)
        settings = settings.model_copy(update={
            "schedule": settings.schedule.model_copy(update={"v1_decision_time": rule_hm})})
    # eventcal_* / history_* background jobs: deferred out of the decision
    # window when a wake fires them inside it (_decision_quiet)
    quiet = _decision_quiet_bounds(settings)
    # full_tick_times(): regular_times, plus the decision time when the
    # decision capture is OFF; with the capture ON the decision time's full
    # pass runs inside v1_paper_eval_job, right after the capture (never as a
    # competing job in the same second).
    for time_str in settings.schedule.full_tick_times():
        h, m = (int(x) for x in time_str.split(":"))
        scheduler.add_job(
            _tick_snapshot,
            CronTrigger(hour=h, minute=m, timezone=tz, day_of_week="mon-fri"),
            kwargs={"symbol": sym},
            id=f"snap_{h:02d}{m:02d}",
            **_CHAIN_JOB_OPTS,
        )

    # H2: 15-minute marking grid (09:30 → 15:15).  Times already covered by a
    # full tick above (or by the eval job's full pass at the decision time)
    # are not registered again; the rest run _mark_tick.
    for time_str in settings.schedule.mark_only_times():
        h, m = (int(x) for x in time_str.split(":"))
        scheduler.add_job(
            _mark_tick,
            CronTrigger(hour=h, minute=m, timezone=tz, day_of_week="mon-fri"),
            kwargs={"symbol": sym},
            id=f"mark_{h:02d}{m:02d}",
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

    # H2: evening history job (bhavcopy ingest + India VIX), Mon–Fri.
    if settings.schedule.history_eod_enabled:
        he_h, he_m = (int(x) for x in settings.schedule.history_eod_time.split(":"))
        if (he_h, he_m) < (18, 30):
            log.warning("[schedule].history_eod_time %s is before 18:30 IST; NSE may not "
                        "have published today's bhavcopy yet", settings.schedule.history_eod_time)
        scheduler.add_job(
            _decision_quiet("history_eod", history_eod_job, quiet),
            CronTrigger(hour=he_h, minute=he_m, timezone=tz, day_of_week="mon-fri"),
            id="history_eod",
            **_CHAIN_JOB_OPTS,
        )
        # Late-bhavcopy retries (backend/history/jobs.py): the same ingest for
        # trade dates still not ok in bhavcopy_file_log — 21:30 the same
        # evening and 08:30 the next calendar day (Tue–Sat: Friday's file is
        # retried on Saturday).  Same sleep/wake options; the shared history
        # lock + re-read plan + min-gap guard make two slots firing together on
        # wake fetch once.
        if getattr(settings.schedule, "history_retry_enabled", True):
            for job_id, hm, dow, slot in (
                ("history_retry_evening", settings.schedule.history_retry_evening_time, "mon-fri", "evening"),
                ("history_retry_morning", settings.schedule.history_retry_morning_time, "tue-sat", "morning"),
            ):
                h, m = (int(x) for x in hm.split(":"))
                scheduler.add_job(
                    _decision_quiet(job_id, history_retry_job, quiet),
                    CronTrigger(hour=h, minute=m, timezone=tz, day_of_week=dow),
                    kwargs={"slot": slot, "trigger": "cron"},
                    id=job_id,
                    **_CHAIN_JOB_OPTS,
                )
    # Weekly read-only vol_feature_history verify (mismatches surface in
    # /api/calendar/health; never auto-rewritten).
    if getattr(settings.schedule, "vol_history_verify_enabled", True):
        h, m = (int(x) for x in settings.schedule.vol_history_verify_time.split(":"))
        scheduler.add_job(
            _decision_quiet("vol_history_verify", vol_history_verify_job, quiet),
            CronTrigger(hour=h, minute=m, timezone=tz, day_of_week=settings.schedule.vol_history_verify_day),
            kwargs={"trigger": "cron"},
            id="vol_history_verify",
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

    # S5: IRON_CONDOR_V1 PAPER evaluation at the paper rule version's decision
    # time (15:00 IST for version 2, Mon–Fri; the job captures the decision
    # quotes, runs the decision-time full pass, skips exchange holidays and
    # waits for the capture), and a paper MARK job on every 15-min grid time
    # (v1paper_mark_1500 reads the DB only — it never takes the feed lock, so
    # it cannot delay the capture; it waits for the capture / full pass to
    # store its position's expiry).  Paper only: shadow tables, never an
    # order.  Ids avoid the snap_/mark_ prefixes of the capture jobs.
    log.info("V1 paper evaluation scheduled at %s IST (rule version %d)", rule_hm, _paper.paper_rule_version())
    _check_capture_window(settings)
    scheduler.add_job(
        v1_paper_eval_job,
        CronTrigger(hour=ph, minute=pm, timezone=tz, day_of_week="mon-fri"),
        id="v1paper_eval",
        **_CHAIN_JOB_OPTS,
    )
    for time_str in settings.schedule.mark_times():
        h, m = (int(x) for x in time_str.split(":"))
        scheduler.add_job(
            v1_paper_mark_job,
            CronTrigger(hour=h, minute=m, timezone=tz, day_of_week="mon-fri"),
            kwargs={"grid_time": time_str},
            id=f"v1paper_mark_{h:02d}{m:02d}",
            **_CHAIN_JOB_OPTS,
        )

    # Stage 5: event-calendar operations (backend/eventcal/jobs.py).  Same
    # sleep/wake options as the chain jobs (misfire_grace_time=None,
    # coalesce=True, max_instances=1): a 07:30 refresh the laptop slept
    # through runs once on wake, never one per missed day; the jobs share one
    # lock and re-read their gating inside it, so a wake that fires several
    # of them (plus the startup catch-up) never double-fetches.
    if getattr(settings.schedule, "eventcal_jobs_enabled", True):
        from backend.eventcal import jobs as _ecj
        for job_id, func, hm, dow in (
            ("eventcal_refresh", _ecj.eventcal_refresh_job, settings.schedule.eventcal_refresh_time, "mon-sun"),
            ("eventcal_horizon_watch", _ecj.eventcal_horizon_watch_job,
             settings.schedule.eventcal_horizon_watch_time, "mon-sun"),
            ("eventcal_verify", _ecj.eventcal_verify_job, settings.schedule.eventcal_verify_time,
             settings.schedule.eventcal_verify_day),
        ):
            h, m = (int(x) for x in hm.split(":"))
            scheduler.add_job(
                _decision_quiet(job_id, func, quiet),
                CronTrigger(hour=h, minute=m, timezone=tz, day_of_week=dow),
                kwargs={"trigger": "cron"},
                id=job_id,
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
    contract is fetched only when an open position holds it, as before.)
    Never raises: is_expiry_tuesday() reads the contract spec and raises
    ContractSpecError when config does not state the expiry weekday."""
    try:
        today = _now_ist().date()
        if _is_expiry_day(symbol, today):
            _tick_snapshot(symbol)
    except Exception as exc:                       # scheduler jobs must not die
        log.exception("expiry-day snapshot failed: %s", exc)


# Backwards-compatible name
_expiry_tuesday_snapshot = _expiry_day_snapshot


def _eod_job() -> None:
    """Daily EOD: capture the closing chain, then update daily OHLC."""
    try:
        refresh_all_chains()
    except Exception as exc:
        log.error("EOD chain refresh failed: %s", exc)
    try:
        refresh_daily_ohlc()
    except Exception as exc:                       # scheduler jobs must not die
        log.exception("EOD OHLC refresh failed: %s", exc)


def _history_target_date(now: dt.datetime, eod_time: str) -> dt.date:
    """The trade date the evening job is for: today once the configured time
    has passed, else yesterday (a run delayed past midnight by sleep still
    asks for the evening it was scheduled on)."""
    h, m = (int(x) for x in eod_time.split(":"))
    return now.date() if now.time() >= dt.time(h, m) else now.date() - dt.timedelta(days=1)


def _history_archive_dir(settings):
    raw = settings.schedule.history_archive_dir
    if not raw:
        return None
    from pathlib import Path
    p = Path(raw)
    return p if p.is_absolute() else Path(os.path.dirname(os.path.dirname(__file__))) / p


def _history_vix_refresh(engine, target: dt.date, cfg) -> dict:
    """India VIX refresh over [target - history_vix_lookback_days, target]
    (the evening job's step 2; also run by the retries).  Never raises."""
    from backend.history import store
    from backend.history.vix import SOURCE_YF, fetch_vix_yfinance
    from sqlalchemy.orm import Session as _Session
    try:
        vstart = target - dt.timedelta(days=max(1, int(cfg.history_vix_lookback_days)))
        rows, dropped = fetch_vix_yfinance(vstart, target)
        store.ensure_history_tables(engine)
        with _Session(engine) as db, db.begin():
            n = store.upsert_vix(db, rows, SOURCE_YF)
        out = {"stored": n, "dropped": dropped, "last": rows[-1]["date"] if rows else None}
        log.info("history India VIX %s→%s: %d day(s) stored, %d dropped, last %s",
                 vstart, target, n, dropped, out["last"])
        return out
    except Exception as exc:
        log.exception("history EOD India VIX refresh failed: %s", exc)
        return {"error": f"{type(exc).__name__}: {exc}"}


def _history_vol_backfill(engine, settings, trigger: str, *, ingest_ok: bool) -> dict:
    """After a bhavcopy ingest: extend vol_feature_history through the
    backfill script's code path (backend/history/jobs.vol_history_incremental)
    when a date was ingested or the stored history lags the input frontier.
    Never raises."""
    from backend.history import jobs as HJ
    try:
        sym = settings.symbols.symbol
        if not getattr(settings.schedule, "vol_history_auto_backfill", True):
            return {"outcome": "disabled"}
        if not ingest_ok and not HJ.vol_behind(engine, sym):
            log.info("vol history backfill [%s]: nothing new ingested and history is at the input frontier",
                     trigger)
            return {"outcome": "not_needed"}
        return HJ.vol_history_incremental(engine, sym, trigger=trigger)
    except Exception as exc:                       # scheduler jobs must not die
        log.exception("vol history backfill [%s] failed: %s", trigger, exc)
        return {"outcome": "failed", "error": f"{type(exc).__name__}: {exc}"}


def history_eod_job() -> dict:
    """Evening job: H1 bhavcopy ingest for today's trade date (plus a
    resumable retry of the last history_eod_backfill_days), an India VIX
    refresh, then the incremental vol_feature_history backfill.  Runs in the
    scheduler's thread pool, never on the API; logs every outcome and never
    raises.  Only the three H1 history tables and vol_feature_history
    (INSERT only) are written.  Shares the history lock with the retries and
    the vol history verify (backend/history/jobs.py)."""
    from backend.db.session import db_path
    from backend.history import jobs as HJ
    from backend.history import store
    from backend.history.fetch import HttpFetcher, ingest_range

    out: dict = {"bhavcopy": None, "vix": None}
    try:
        settings = get_settings()
        cfg = settings.schedule
        now = _now_ist()
        target = _history_target_date(now, cfg.history_eod_time)
        start = target - dt.timedelta(days=max(0, int(cfg.history_eod_backfill_days)))
        out["date"] = target.isoformat()
        engine = store.make_engine(db_path())
    except Exception as exc:
        log.exception("history EOD job could not start: %s", exc)
        out["error"] = f"{type(exc).__name__}: {exc}"
        return out

    if not HJ.acquire("history_eod"):
        out["error"] = "history lock wait timed out"
        try:
            engine.dispose()
        except Exception:
            pass
        return out
    ingest_ok = ingest_ran = False
    try:
        try:
            s = ingest_range(
                engine, start, target, fetcher=HttpFetcher(), symbol=settings.symbols.symbol,
                archive_dir=_history_archive_dir(settings), today=target,
            )
            out["bhavcopy"] = {
                "ok": s.ok, "missing": s.missing, "error": s.error, "skipped_done": s.skipped_done,
                "rows_kept": s.rows_kept, "requests": s.requests, "last_ok": s.last_ok,
                "errors": s.errors[:5],
            }
            ingest_ok, ingest_ran = s.ok > 0, True
            log.log(
                logging.ERROR if s.error else logging.INFO,
                "history EOD bhavcopy %s→%s: ok %d, missing %d, error %d, already done %d, "
                "rows %d, requests %d%s",
                start, target, s.ok, s.missing, s.error, s.skipped_done, s.rows_kept, s.requests,
                f", errors {s.errors[:3]}" if s.errors else "",
            )
            if s.missing and not ingest_ok:
                log.info("history EOD: %s not published yet? retries at %s IST today and %s IST tomorrow "
                         "(history_retry_job)", target, cfg.history_retry_evening_time,
                         cfg.history_retry_morning_time)
        except Exception as exc:
            log.exception("history EOD bhavcopy ingest failed: %s", exc)
            out["bhavcopy"] = {"error": f"{type(exc).__name__}: {exc}"}

        out["vix"] = _history_vix_refresh(engine, target, cfg)
        if ingest_ran:
            out["vol_history"] = _history_vol_backfill(engine, settings, "history_eod", ingest_ok=ingest_ok)
        else:
            out["vol_history"] = {"outcome": "skipped", "reason": "bhavcopy ingest failed"}
    finally:
        HJ.release()
        try:
            engine.dispose()
        except Exception:
            pass
    return out


def history_retry_job(slot: str = "evening", trigger: str = "cron") -> dict:
    """Late-bhavcopy retry (21:30 IST Mon-Fri = slot "evening"; 08:30 IST
    Tue-Sat = slot "morning", the next calendar day, so Friday's file is
    retried on Saturday; trigger "startup" from history_startup_catchup).

    Re-runs the evening job's ingest (fetch.ingest_range, one call per date,
    one shared HttpFetcher: 1 s spacing, resumable _is_done) for the trade
    dates history.jobs.retry_plan says are still not ok in bhavcopy_file_log
    — never an ok date, never a known holiday, never a date tried in the last
    history_retry_min_gap_min.  When a date comes in (or VIX / vol history
    lag), refreshes India VIX and extends vol_feature_history.  Takes the
    history lock and re-reads the plan inside it, so the two slots firing
    together on wake (misfire_grace_time=None, coalesce=True) fetch once.
    Logs every outcome; never raises."""
    from backend.db.session import db_path
    from backend.history import jobs as HJ
    from backend.history import store
    from backend.history.fetch import HttpFetcher, ingest_range

    job = f"history_retry[{slot}/{trigger}]"
    out: dict = {"job": "history_retry", "slot": slot, "trigger": trigger, "outcome": None,
                 "bhavcopy": [], "vix": None, "vol_history": None}
    try:
        settings = get_settings()
        cfg = settings.schedule
        sym = settings.symbols.symbol
        engine = store.make_engine(db_path())
    except Exception as exc:
        log.exception("%s could not start: %s", job, exc)
        out.update(outcome="failed", error=f"{type(exc).__name__}: {exc}")
        return out
    if not HJ.acquire(job):
        out.update(outcome="skipped", reason="history lock wait timed out")
        try:
            engine.dispose()
        except Exception:
            pass
        return out
    try:
        now = _now_ist()                           # read inside the lock: the plan is current
        latest_due = _history_target_date(now, cfg.history_eod_time)
        plan = HJ.retry_plan(engine, now, latest_due, lookback_days=cfg.history_retry_lookback_days,
                             eligible_after=cfg.history_retry_evening_time,
                             min_gap_min=cfg.history_retry_min_gap_min)
        out["plan"] = {"due": [d.isoformat() for d in plan["due"]], "skipped": plan["skipped"],
                       "latest_due": plan["latest_due"]}
        for sk in plan["skipped"]:
            log.info("%s %s: %s", job, sk["date"], sk["reason"])
        fetcher = HttpFetcher() if plan["due"] else None
        ok_dates: list[str] = []
        for d in plan["due"]:
            try:
                s = ingest_range(engine, d, d, fetcher=fetcher, symbol=sym,
                                 archive_dir=_history_archive_dir(settings), today=now.date())
                row = {"date": d.isoformat(), "ok": s.ok, "missing": s.missing, "error": s.error,
                       "skipped_done": s.skipped_done, "rows_kept": s.rows_kept, "requests": s.requests,
                       "errors": s.errors[:3]}
                if s.ok:
                    ok_dates.append(d.isoformat())
                    log.info("%s %s: bhavcopy now published — ok, %d row(s) stored", job, d, s.rows_kept)
                elif s.error:
                    log.error("%s %s: bhavcopy fetch error %s", job, d, s.errors[:3])
                else:
                    log.warning("%s %s: bhavcopy still missing (404); next retry %s", job, d,
                                "tomorrow " + cfg.history_retry_morning_time + " IST" if slot == "evening"
                                else "with the next evening job")
            except Exception as exc:
                log.exception("%s %s: bhavcopy ingest failed: %s", job, d, exc)
                row = {"date": d.isoformat(), "error": f"{type(exc).__name__}: {exc}"}
            out["bhavcopy"].append(row)

        if ok_dates or HJ.vix_behind(engine, sym):
            out["vix"] = _history_vix_refresh(engine, max([latest_due] + [dt.date.fromisoformat(x)
                                                                          for x in ok_dates]), cfg)
        out["vol_history"] = _history_vol_backfill(engine, settings, "history_retry", ingest_ok=bool(ok_dates))

        if not plan["due"]:
            out["outcome"] = "nothing_due"
        elif len(ok_dates) == len(plan["due"]):
            out["outcome"] = "ok"
        elif any(r.get("error") for r in out["bhavcopy"]):
            out["outcome"] = "failed" if not ok_dates else "partial"
        else:
            out["outcome"] = "still_missing" if not ok_dates else "partial"
        log.info("%s: %s — due %s, now ok %s, vol history %s", job, out["outcome"],
                 out["plan"]["due"] or "none", ok_dates or "none", (out["vol_history"] or {}).get("outcome"))
    except Exception as exc:                       # scheduler jobs must not die
        log.exception("%s failed: %s", job, exc)
        out.update(outcome="failed", error=f"{type(exc).__name__}: {exc}")
    finally:
        HJ.release()
        try:
            engine.dispose()
        except Exception:
            pass
    return out


def vol_history_verify_job(trigger: str = "cron") -> dict:
    """Weekly (Sun 08:15 IST): scripts/backfill_vol_history.py --verify's
    code path on a READ-ONLY engine; the mismatch count is recorded in
    eventcal_job_run_v2 and surfaced by /api/calendar/health.  Never rewrites
    a row (the rebuild is manual).  Never raises."""
    from backend.db.session import db_path
    from backend.history import jobs as HJ
    from backend.history import store
    out: dict = {"job": HJ.JOB_VOL_VERIFY, "trigger": trigger}
    try:
        settings = get_settings()
        ro = store.make_engine(db_path(), read_only=True)
        rw = store.make_engine(db_path())
    except Exception as exc:
        log.exception("vol history verify could not start: %s", exc)
        return {**out, "outcome": "failed", "error": f"{type(exc).__name__}: {exc}"}
    if not HJ.acquire(HJ.JOB_VOL_VERIFY):
        for e in (ro, rw):
            e.dispose()
        return {**out, "outcome": "skipped", "reason": "history lock wait timed out"}
    try:
        return HJ.vol_history_verify(ro, rw, settings.symbols.symbol, trigger=trigger)
    finally:
        HJ.release()
        for e in (ro, rw):
            try:
                e.dispose()
            except Exception:
                pass


def history_startup_catchup() -> dict:
    """After every app start (the in-memory job store forgets runs missed
    while the app was down or reloading): the late-bhavcopy retry (same
    eligibility as the cron slots: only dates still not ok, only after their
    21:30 retry time, not within the min gap), then the vol history verify
    when none ran in the last 7 days.  Never raises."""
    out: dict = {}
    try:
        settings = get_settings()
        cfg = settings.schedule
        if getattr(cfg, "history_retry_enabled", True):
            out["retry"] = history_retry_job(slot="startup", trigger="startup")
        if getattr(cfg, "vol_history_verify_enabled", True):
            from backend.db.session import db_path
            from backend.history import jobs as HJ
            from backend.history import store
            eng = store.make_engine(db_path())
            try:
                due, why = HJ.verify_due(eng, HJ._now_utc())
            finally:
                eng.dispose()
            log.info("history startup: vol history verify %s (%s)", "due" if due else "not due", why)
            out["vol_verify"] = vol_history_verify_job(trigger="startup") if due else {"outcome": "not_due",
                                                                                       "reason": why}
    except Exception as exc:                       # scheduler jobs must not die
        log.exception("history startup catch-up failed: %s", exc)
        out["error"] = f"{type(exc).__name__}: {exc}"
    return out


# ---------------------------------------------------------------------------
# V1 decision capture — the first quotes stamped at/after the decision instant
# (the paper rule version's entry.decision_time: 15:00:00 for version 2;
# the history below is from version 1's 10:00:00)
# ---------------------------------------------------------------------------
#
# The V1 data-quality gate (I6) takes the FIRST snapshot of the selected
# expiry whose exchange stamp is at/after the decision instant (10:00:00) and
# rejects it unless that stamp is within 60 s of the decision.  NSE's option
# chain is stamped ~20–40 s before we fetch it (median ~30 s on the
# 2026-11-05..12 captures), so the 10:00:00 regular tick always stores data
# as of ~09:59:30 (pre-decision, refused) and the next tick's 10:04:39 quotes
# are 279 s late: every V1 evaluation was REJECTED_DATA_QUALITY by
# construction (2026-11-12).  This capture polls the expiries in the
# template's DTE window from the decision instant onward, every
# [schedule].v1_decision_poll_s, bypassing the 30 s throttle and storing
# only chains stamped at/after the decision, until each has one or
# [schedule].v1_decision_capture_window_s has passed.  The first stored chain
# is then stamped within ~one poll of the decision.  The rules (I6, its 60 s
# bound, the snapshot-selection rule) are unchanged: only WHEN data is
# captured changes.
#
# Version 6 (A18, 2026-11-20): NSE's first post-15:00 stamp trailed by +25 /
# +32 / +52 s (11-16..18) and by more than the whole 90 s window on 11-20, so
# rule version 6 bounds the I6 DECISION LAG by data_quality.max_decision_lag_s
# = 240 s (staleness, fetched - data_ts, stays 60 s) and the capture window is
# 240 s (15:00:00 -> 15:04:00).  The window must not exceed the paper rule's
# decision-lag bound (_check_capture_window warns at scheduler build) and must
# end before the next capture tick (15:05); the decision-time full pass that
# follows may run past 15:05 — the 15:05 tick then waits for the pass lock
# (_PASS_LOCK_TIMEOUT_S).  The capture still stops at the first stamp
# >= the decision instant.

def decision_capture_entries(symbol: str, today: dt.date) -> tuple[list[tuple[str, dt.date | None]], tuple[int, int]]:
    """Tracked expiries whose calendar DTE lies in the PAPER rule version's
    template DTE window (the only expiries the decision can select), plus
    that window."""
    from backend.rules.paper import paper_rules
    w = paper_rules()[0].template.dte
    lo, hi = int(w.window_min_days), int(w.window_max_days)
    return band_entries(tracked_expiries(symbol, today), today, lo, hi), (lo, hi)


def _first_snapshot_at_or_after(symbol: str, expiry_iso: str, ts_iso: str):
    with get_session() as db:
        row = (
            db.query(SnapModel.id, SnapModel.ts_ist, SnapModel.fetched_ts_ist)
            .filter(SnapModel.symbol == symbol, SnapModel.expiry == expiry_iso,
                    SnapModel.status == "ok", SnapModel.ts_ist >= ts_iso,
                    SnapModel.ts_ist < ts_iso[:10] + "T99")
            .order_by(SnapModel.ts_ist.asc(), SnapModel.id.asc())
            .first()
        )
    return None if row is None else {"id": row[0], "ts_ist": row[1], "fetched_ts_ist": row[2]}


# A decision-capture run that starts more than this before the decision
# instant is a stale misfire catch-up (see capture_decision_quotes) and is
# skipped.  Within it, the run waits for the instant while holding the feed
# lock, so the lock is held at most this + the capture window.
DECISION_CAPTURE_MAX_EARLY_S = 60.0

# A paper mark job whose grid instant is more than this in the future is a
# misfire catch-up of a missed earlier tick (v1_paper_mark_job).
MARK_GRID_FUTURE_TOLERANCE_S = 60.0


def _check_capture_window(settings=None) -> str | None:
    """The decision capture window ([schedule].v1_decision_capture_window_s,
    operational, not hashed) must not exceed the paper rule version's I6
    decision-lag bound (data_quality.decision_lag_bound_s: 60 s for v1-v5,
    240 s for v6, A18): a quote first stamped later than the bound would be
    rejected anyway.  Returns the problem (logged as an error) or None."""
    try:
        from backend.rules.paper import paper_rules
        cfg = (settings or get_settings()).schedule
        win = float(cfg.v1_decision_capture_window_s)
        bound = float(paper_rules()[0].template.data_quality.decision_lag_bound_s)
    except Exception as exc:                       # never block scheduler start
        log.error("V1 decision capture window check failed: %s", exc)
        return f"check failed: {exc}"
    if win > bound:
        msg = (f"[schedule].v1_decision_capture_window_s = {win:.0f} s exceeds the paper rule version's "
               f"I6 decision-lag bound {bound:.0f} s: quotes first stamped after the bound are rejected")
        log.error("V1 decision capture: %s", msg)
        return msg
    return None


def capture_decision_quotes(symbol: str | None = None, *, decision_ts: dt.datetime | None = None) -> dict:
    """Poll the V1 DTE-window expiries until each has an ok chain stamped
    at/after the decision instant (see the block comment above).  Never
    raises; never places an order.  Returns a report dict."""
    out: dict = {"expiries": {}, "polls": 0}
    try:
        settings = get_settings()
        cfg = settings.schedule
        sym = symbol or settings.symbols.symbol
        now = _now_ist()
        today = now.date()
        out["date"] = today.isoformat()
        if not getattr(cfg, "v1_decision_capture", True):
            out["skipped"] = "disabled ([schedule].v1_decision_capture = false)"
            return out
        if not is_trading_day(today):
            out["skipped"] = "not a trading day"
            return out
        if decision_ts is None:
            from backend.rules.paper import decision_hm
            h, m = decision_hm()
            decision_ts = now.replace(hour=h, minute=m, second=0, microsecond=0)
        poll_s = max(0.5, float(cfg.v1_decision_poll_s))
        deadline = decision_ts + dt.timedelta(seconds=float(cfg.v1_decision_capture_window_s))
        out["decision_ts_ist"] = decision_ts.isoformat(timespec="seconds")
        out["deadline_ist"] = deadline.isoformat(timespec="seconds")
        if now > deadline:
            out["skipped"] = "started after the capture window (late catch-up run)"
            log.info("V1 decision capture %s: %s", today, out["skipped"])
            return out
        if now < decision_ts - dt.timedelta(seconds=DECISION_CAPTURE_MAX_EARLY_S):
            # A run this early is not today's decision run: it is the misfire
            # catch-up of a MISSED earlier decision run (laptop asleep at the
            # decision time; misfire_grace_time=None, coalesce=True) firing on
            # wake.  Waiting here would hold the feed lock for hours and starve
            # every other pass (review finding 2026-11-12), so do not wait, do
            # not take the lock, do not fetch.  Today's own run fires normally.
            out["skipped"] = ("fired more than %.0f s before the decision instant "
                              "(stale catch-up of a missed decision run)" % DECISION_CAPTURE_MAX_EARLY_S)
            out["stale_early"] = True
            log.info("V1 decision capture %s: %s", today, out["skipped"])
            return out
        entries, window = decision_capture_entries(sym, today)
        out["dte_window"] = list(window)
        dec_iso = decision_ts.isoformat(timespec="seconds")
        pending = [e for _, e in entries]
        if not pending:
            out["skipped"] = f"no tracked expiry with calendar DTE in {window}"
            log.warning("V1 decision capture %s: %s", today, out["skipped"])
            return out
        attempts = {e: [] for e in pending}
        pending = [e for e in pending if not _have_snapshot_at_or_after(sym, e.isoformat(), dec_iso)]
        spacing = _request_spacing_s(settings, get_active_feed())
        # The feed lock is held for the WHOLE polling window (sleeps included,
        # bounded by the deadline), so no other pass — a regular tick, a mark
        # tick, catch-up — can take the feed between two polls and push the
        # first post-decision stamp past I6's decision-lag bound.  Review finding
        # 2026-11-12: releasing it during the poll sleep let a competing
        # full pass (15 s typical, 80–90 s with NSE retries) run first.
        if pending:
            remaining = max(0.0, (deadline - _now_ist()).total_seconds())
            if not _PASS_LOCK.acquire(timeout=remaining):
                log.warning("V1 decision capture %s: feed busy until the window closed", today)
                pending = []
            else:
                try:
                    while pending:
                        now = _now_ist()
                        if now > deadline:
                            break
                        if now < decision_ts:               # fired early: never store pre-decision quotes
                            _sleep(min(poll_s, (decision_ts - now).total_seconds()))
                            continue
                        out["polls"] += 1
                        for i, e in enumerate(list(pending)):
                            if i and spacing > 0:
                                _sleep(spacing)       # every poll hits the feed (a refused early chain too)
                            st = write_snapshot(symbol=sym, expiry=e, min_interval_s=0.0, not_before=decision_ts)
                            attempts[e].append(st)
                            if _have_snapshot_at_or_after(sym, e.isoformat(), dec_iso):
                                pending.remove(e)
                        if pending:
                            _sleep(min(poll_s, max(0.0, (deadline - _now_ist()).total_seconds()) + 1e-3))
                finally:
                    _PASS_LOCK.release()
        for e, sts in attempts.items():
            first = _first_snapshot_at_or_after(sym, e.isoformat(), dec_iso)
            rec = {"fetch_statuses": sts, "first_at_or_after_decision": first}
            if first:
                t = dt.datetime.fromisoformat(first["ts_ist"])
                rec["lag_after_decision_s"] = round((t - decision_ts).total_seconds(), 1)
            out["expiries"][e.isoformat()] = rec
            if first:
                log.info("V1 decision capture %s: %s first quotes at/after %s stamped %s (+%.0f s, %d fetch(es))",
                         today, e, decision_ts.time(), first["ts_ist"], rec["lag_after_decision_s"], len(sts))
            else:
                log.warning("V1 decision capture %s: %s has NO quotes stamped at/after %s by %s "
                            "(%d fetch(es): %s) — the data-quality gate will reject",
                            today, e, decision_ts.time(), deadline.time(), len(sts), sts[-3:])
        return out
    except Exception as exc:                       # scheduler jobs must not die
        log.exception("V1 decision capture failed: %s", exc)
        out["error"] = f"{type(exc).__name__}: {exc}"
        return out


def v1_paper_eval_job() -> dict:
    """S5: at the paper rule version's decision time (15:00 IST for version 2):

      1. capture the decision quotes (capture_decision_quotes; holds the feed
         lock for its whole polling window);
      2. when the capture is enabled, the decision time's FULL refresh pass
         (every other tracked expiry) — run here, after the capture, instead
         of as a separate snap_/mark_ cron job firing in the same second and
         competing for the feed (see ScheduleSettings.full_tick_times);
      3. evaluate the paper rule version on today's decision snapshot (paper
         mode, one shadow ledger per variant);
      4. Part 12: the event-calendar alert generator (eventcal/alerts.py) —
         after each paper decision, e.g. an open position now holding through
         a high-impact event, or a gate-13 verdict that flipped ALLOW→BLOCK.

    Never places an order; never raises."""
    cap = capture_decision_quotes()
    full = None
    stale = isinstance(cap, dict) and bool(cap.get("stale_early"))
    try:
        # A stale catch-up run (fired hours before today's decision instant)
        # does no decision-time full pass: the catch-up / regular ticks own
        # the feed then, and the evaluation below reports "before the
        # decision time" without opening anything.
        if not stale and getattr(get_settings().schedule, "v1_decision_capture", True):
            full = refresh_all_chains()
            if isinstance(cap, dict):
                cap["full_pass_contracts"] = len(full)
    except Exception as exc:                       # scheduler jobs must not die
        log.exception("V1 decision-time full pass failed: %s", exc)
        if isinstance(cap, dict):
            cap["full_pass_error"] = f"{type(exc).__name__}: {exc}"
    try:
        from backend.db.session import _engine
        from backend.rules.paper import run_paper_evaluation
        res = run_paper_evaluation(_engine)
        if isinstance(res, dict):
            res["decision_capture"] = cap
    except Exception as exc:                       # scheduler jobs must not die
        log.exception("V1 paper evaluation failed: %s", exc)
        res = {"error": f"{type(exc).__name__}: {exc}", "decision_capture": cap}
    # a decision was taken (not skipped: before the decision time, not a
    # trading day, ...; not failed) -> one alert run.  Strictly AFTER the
    # evaluation has committed its rows; it can neither change them nor
    # make this job raise.
    if isinstance(res, dict) and "skipped" not in res and "error" not in res:
        try:
            res["alerts"] = _paper_decision_alerts()
        except Exception as exc:                   # scheduler jobs must not die
            log.exception("eventcal alerts after the paper decision failed: %s", exc)
            res["alerts"] = {"outcome": "failed", "error": f"{type(exc).__name__}: {exc}"}
    return res


def _run_paper_decision_alerts() -> dict:
    try:
        from backend.eventcal import alerts as _alerts
        return _alerts.run_alerts(trigger="cron", source="v1paper_eval", session_factory=lambda: get_session())
    except Exception as exc:                       # scheduler jobs must not die
        log.exception("eventcal alerts after the paper decision failed: %s", exc)
        return {"outcome": "failed", "error": f"{type(exc).__name__}: {exc}"}


def _paper_decision_alerts() -> dict:
    """Part 12: one alert-generator run after a paper decision (its own
    lock; this module's session factory, so a test that redirects
    main.get_session redirects the alerts too; never raises).  With a
    running scheduler it is handed to its own one-shot job, so its lock
    wait (alerts.LOCK_WAIT_S) and its DB work never hold the decision job's
    thread; without one (tests, CLI) it runs inline."""
    sched = _scheduler
    if sched is not None and getattr(sched, "running", False):
        try:
            sched.add_job(_run_paper_decision_alerts, id="eventcal_alerts_v1paper", **_CHAIN_JOB_OPTS)
            return {"outcome": "queued", "job_id": "eventcal_alerts_v1paper"}
        except Exception as exc:
            log.exception("could not queue the post-decision alert run (%s): running it inline", exc)
    return _run_paper_decision_alerts()


def v1_paper_mark_job(grid_time: str | None = None) -> dict:
    """S5: apply the V1 exits to open paper shadow positions from the snapshots
    captured on this 15-min grid tick.  Never places an order; never raises."""
    try:
        from backend.db.session import _engine
        from backend.rules.paper import run_paper_marks
        g = None
        if grid_time:
            h, m = (int(x) for x in grid_time.split(":"))
            now = _now_ist()
            g = now.replace(hour=h, minute=m, second=0, microsecond=0)
            if g > now + dt.timedelta(seconds=MARK_GRID_FUTURE_TOLERANCE_S):
                # Misfire catch-up of a tick missed on an earlier day (laptop
                # asleep; misfire_grace_time=None): today's grid instant is
                # still hours away, so no snapshot can satisfy a wait for it.
                # Mark what is already stored, up to now, without waiting —
                # never block a worker thread for the full wait budget.
                res = run_paper_marks(_engine, grid_ts=None, wait_s=0.0)
                if isinstance(res, dict):
                    res["catch_up_note"] = (f"grid {grid_time} is in the future at {now.strftime('%H:%M')} "
                                            "(missed earlier tick): marked stored snapshots up to now, no wait")
                log.info("V1 paper mark %s fired at %s (misfire catch-up): no wait", grid_time,
                         now.strftime("%H:%M"))
                return res
        return run_paper_marks(_engine, grid_ts=g)          # live clock: marks up to when the wait ends
    except Exception as exc:                       # scheduler jobs must not die
        log.exception("V1 paper mark failed: %s", exc)
        return {"error": f"{type(exc).__name__}: {exc}"}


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
    added = create_all_tables()
    if added:
        log.info("Database migrated: added nullable column(s) %s", ", ".join(added))
    log.info("Database ready: %s", "data/irondesk.db")

    # Seed killswitch row if absent
    with get_session() as db:
        if db.query(KillswitchState).count() == 0:
            db.add(KillswitchState(active=False, reason=None))

    # IRON_CONDOR_V1 rule versions (idempotent; a changed definition under an
    # existing version is refused and reported on GET /api/rules, never written)
    rules_routes.register_at_startup(get_session)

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
    # Stage 5 event-calendar + late-bhavcopy / vol-history catch-ups after a
    # start, each deferred out of the decision window when the start (a
    # reload, a deploy, a wake) lands inside it (_startup_catchup_jobs).
    for job_id, fn in _startup_catchup_jobs(settings):
        _scheduler.add_job(fn, id=job_id, replace_existing=True)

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
app.include_router(history_routes.router,    prefix="/api", tags=["history"])
app.include_router(rules_routes.router,      prefix="/api", tags=["rules"])
app.include_router(experiments_routes.router, prefix="/api", tags=["experiments"])
app.include_router(calendar_routes.router,   prefix="/api", tags=["calendar"])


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
