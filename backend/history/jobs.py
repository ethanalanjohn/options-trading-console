"""
history/jobs.py — scheduler helpers for the evening history data (H1
bhavcopy + India VIX) and the derived vol_feature_history (Stage 4 SV).

Two freshness gaps found in live operation (2026-11-13/14):

1. LATE BHAVCOPY.  history_eod_job (backend/main.py, 18:45 IST Mon-Fri) got
   HTTP 404 for 2026-11-13 at 18:50: NSE published later that evening.  The
   next run was Monday's, so Monday's 15:00 decision would have lacked
   Friday's options data.  main.history_retry_job re-runs the SAME ingest
   (backend/history/fetch.ingest_range, one call per date, one shared
   HttpFetcher so the 1 s spacing holds) at 21:30 IST the same day and at
   08:30 IST the next CALENDAR day (Tue-Sat, so Friday's file is retried on
   Saturday morning) — only for trade dates that are still not `ok` in
   bhavcopy_file_log.  retry_plan() decides which dates:
     * weekdays in [latest due date - history_retry_lookback_days, latest due
       date], where the latest due date is main._history_target_date (today
       once history_eod_time has passed, else yesterday);
     * known NSE holidays are never retried (ingest_range logs them without
       a request anyway);
     * a date is eligible only once its own evening retry time
       (history_retry_evening_time, 21:30) has passed — so an app restart at
       19:00 does not re-request a file NSE has not published yet;
     * an `ok` date is NEVER refetched (and ingest_range's resumable
       _is_done check is still applied on top);
     * stale-run guard: a date whose newest bhavcopy_file_log attempt is less
       than history_retry_min_gap_min old is skipped — the EOD job or the
       other retry slot (both fire together on wake after a sleep) just tried
       it.
2. VOL HISTORY REFRESH.  vol_feature_history was backfilled once by hand.
   vol_history_incremental() runs the backfill script's code path
   (vol_features.backfill with the script's defaults: frontier cap on, INSERT
   OR IGNORE only) from the day after the newest stored row, after every
   successful bhavcopy ingest (EOD job and retries) and whenever the stored
   history lags the input frontier.  The initial backfill stays manual: an
   empty / absent table is reported, never auto-built.
   vol_history_verify() (weekly, Sun 08:15 IST) runs the script's --verify
   (vol_features.verify) on a READ-ONLY engine and records the mismatch count
   in eventcal_job_run_v2 (append-only).  It NEVER rewrites a row: the
   documented rebuild (scripts/backfill_vol_history.py docstring) is manual.
   /api/calendar/health surfaces the count as a data-quality warning
   (vol_history_health()).

Sleep / restart: the cron jobs use main._CHAIN_JOB_OPTS (misfire_grace_time=
None, coalesce=True, max_instances=1) — a run the laptop slept through runs
once on wake.  main.history_startup_catchup runs the retry (eligibility as
above) and a verify that is overdue (none in 7 days) after every app start.
One module lock (LOCK) serialises the EOD job, both retry slots and the
verify; every plan is re-read INSIDE the lock, so a second trigger finds
nothing to do.  Everything here logs its outcome and never raises.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import threading
from typing import Optional

import pytz
from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from backend.feed.calendar import is_holiday
from backend.history import store

log = logging.getLogger(__name__)

IST = pytz.timezone("Asia/Kolkata")
UTC = dt.timezone.utc

LOCK = threading.Lock()
LOCK_WAIT_S = 1800.0

JOB_VOL_BACKFILL = "vol_history_backfill"
JOB_VOL_VERIFY = "vol_history_verify"
VERIFY_EVERY_DAYS = 7
VERIFY_CRON_DEDUP = dt.timedelta(hours=24)
MISMATCH_DATES_KEPT = 50

REBUILD_HINT = ("rebuild is MANUAL (never automatic): sqlite3 data/irondesk.db \"DROP TABLE "
                "vol_feature_history\" then python -m scripts.backfill_vol_history --db data/irondesk.db "
                "(scripts/backfill_vol_history.py docstring)")


def acquire(job: str) -> bool:
    from backend import quiet_window as QW
    if QW.acquire(LOCK, LOCK_WAIT_S, job):
        return True
    if QW.deferred():                                      # decision window: the guard defers the run
        return False
    log.error("%s: another history job held the lock for %.0f s — this run is skipped", job, LOCK_WAIT_S)
    return False


def release() -> None:
    try:
        LOCK.release()
    except RuntimeError:                                   # not held: nothing to do
        pass


def _hm(s: str) -> dt.time:
    h, m = (int(x) for x in s.split(":"))
    return dt.time(h, m)


def _parse_ts(ts: Optional[str]) -> Optional[dt.datetime]:
    if not ts:
        return None
    try:
        t = dt.datetime.fromisoformat(ts)
    except ValueError:
        return None
    return t if t.tzinfo is not None else IST.localize(t)


def _tables(bind) -> set[str]:
    try:
        return set(inspect(bind).get_table_names())
    except Exception:
        return set()


# ── 1. bhavcopy retry plan ────────────────────────────────────────────────────

def date_status(engine: Engine, start: dt.date, end: dt.date) -> dict[str, dict]:
    """Per trade date in [start, end] with a bhavcopy_file_log row:
    {"ok": bool, "statuses": [(format, status, http_status)], "last_attempt": iso}."""
    if not all(store.history_tables_present(engine).values()):
        return {}
    with Session(engine) as db:
        rows = store.log_by_date(db, start.isoformat(), end.isoformat())
    out = {}
    for iso, rs in rows.items():
        stamps = [r.fetched_at for r in rs if r.fetched_at]
        out[iso] = {"ok": any(r.status == store.STATUS_OK for r in rs),
                    "statuses": [(r.format, r.status, r.http_status) for r in rs],
                    "last_attempt": max(stamps) if stamps else None}
    return out


def retry_plan(engine: Engine, now: dt.datetime, latest_due: dt.date, *, lookback_days: int,
               eligible_after: str, min_gap_min: float) -> dict:
    """Which trade dates the retry job fetches now.  `now` is IST-aware;
    `latest_due` is main._history_target_date(now, history_eod_time).
    Returns {"due": [date], "skipped": [{"date", "reason"}], "latest_due"}."""
    start = latest_due - dt.timedelta(days=max(0, int(lookback_days)))
    status = date_status(engine, start, latest_due)
    after = _hm(eligible_after)
    gap = dt.timedelta(minutes=float(min_gap_min))
    due, skipped = [], []
    d = start
    while d <= latest_due:
        iso = d.isoformat()
        st = status.get(iso)
        if d.weekday() >= 5:
            pass                                           # ingest_range never iterates weekends
        elif is_holiday(d):
            skipped.append({"date": iso, "reason": "known NSE holiday (backend/feed/calendar.py): not retried"})
        elif st is not None and st["ok"]:
            skipped.append({"date": iso, "reason": "already ok in bhavcopy_file_log: never refetched"})
        elif now < IST.localize(dt.datetime.combine(d, after)):
            skipped.append({"date": iso, "reason": f"not eligible before {d} {eligible_after} IST "
                                                   f"(the evening job's own attempt stands until then)"})
        else:
            last = _parse_ts(st["last_attempt"]) if st else None
            if last is not None and dt.timedelta(0) <= now - last < gap:
                skipped.append({"date": iso, "reason": f"last attempt {st['last_attempt']} is less than "
                                                       f"{min_gap_min:g} min old (another run just tried it)"})
            else:
                due.append(d)
        d += dt.timedelta(days=1)
    return {"due": due, "skipped": skipped, "latest_due": latest_due.isoformat(),
            "status": {k: v["statuses"] for k, v in status.items()}}


# ── input / derived frontiers (cheap MAX queries) ─────────────────────────────

def frontiers(bind, symbol: str = "NIFTY") -> dict[str, Optional[str]]:
    """Latest date in each input table and in vol_feature_history (None when
    the table is absent or empty)."""
    names = _tables(bind)
    q = {"fo_bhavcopy_row": ("SELECT MAX(trade_date) FROM fo_bhavcopy_row WHERE symbol = :s", True),
         "india_vix_daily": ("SELECT MAX(date) FROM india_vix_daily", False),
         "daily_ohlc": ("SELECT MAX(date) FROM daily_ohlc WHERE symbol = :s", True),
         "vol_feature_history": ("SELECT MAX(date) FROM vol_feature_history WHERE symbol = :s", True)}
    out: dict[str, Optional[str]] = {}
    with bind.connect() as c:
        for t, (sql, sym) in q.items():
            out[t] = (c.execute(text(sql), {"s": symbol} if sym else {}).scalar() if t in names else None)
    inputs = [out["fo_bhavcopy_row"], out["india_vix_daily"], out["daily_ohlc"]]
    out["input_frontier"] = min(inputs) if all(inputs) else None
    return out


def vix_behind(bind, symbol: str = "NIFTY") -> bool:
    f = frontiers(bind, symbol)
    return bool(f["fo_bhavcopy_row"]) and (f["india_vix_daily"] or "") < f["fo_bhavcopy_row"]


def vol_behind(bind, symbol: str = "NIFTY") -> bool:
    """True when stored vol history exists and ends before the input frontier."""
    f = frontiers(bind, symbol)
    return bool(f["vol_feature_history"] and f["input_frontier"] and f["vol_feature_history"] < f["input_frontier"])


# ── job-run audit rows (eventcal_job_run_v2, append-only) ─────────────────────

def _now_utc() -> dt.datetime:
    return dt.datetime.now(UTC)


def _iso(t: dt.datetime) -> str:
    return t.astimezone(UTC).isoformat(timespec="seconds")


def write_run(bind, *, job: str, trigger: str, started: dt.datetime, finished: dt.datetime,
              outcome: str, summary: dict) -> bool:
    """Append one eventcal_job_run_v2 row.  False (logged) when the table is
    absent or the write fails — the log line is then the only trace."""
    if "eventcal_job_run_v2" not in _tables(bind):
        log.info("%s: eventcal_job_run_v2 not present on this DB; run not recorded", job)
        return False
    try:
        from backend.eventcal.models import EventcalJobRunV2
        with Session(bind) as db, db.begin():
            db.add(EventcalJobRunV2(job=job, trigger=trigger[:20], started_at=_iso(started),
                                    finished_at=_iso(finished), outcome=outcome,
                                    summary=json.dumps(summary, sort_keys=True, default=str)))
        return True
    except Exception as exc:
        log.error("%s: could not record the run: %s", job, exc)
        return False


def last_runs(bind, job: str, limit: int = 20) -> list[dict]:
    if "eventcal_job_run_v2" not in _tables(bind):
        return []
    with bind.connect() as c:
        rows = c.execute(text("SELECT id, job, trigger, started_at, finished_at, outcome, summary "
                              "FROM eventcal_job_run_v2 WHERE job = :j ORDER BY id DESC LIMIT :n"),
                         {"j": job, "n": int(limit)}).mappings().all()
    return [dict(r) for r in rows]


# ── 2a. incremental vol_feature_history backfill ─────────────────────────────

def vol_history_incremental(bind, symbol: str = "NIFTY", *, trigger: str = "history",
                            features_cfg=None) -> dict:
    """Insert the vol_feature_history rows for sessions after the newest
    stored one, up to the input frontier — scripts/backfill_vol_history.py's
    code path (vol_features.backfill, frontier cap on, INSERT OR IGNORE; an
    existing row is never updated).  Never raises."""
    started = _now_utc()
    try:
        from backend.history import vol_features as VF
        names = _tables(bind)
        if "fo_bhavcopy_row" not in names:
            log.info("vol history backfill [%s]: no fo_bhavcopy_row table — skipped", trigger)
            return {"outcome": "skipped", "reason": "no fo_bhavcopy_row table"}
        f = frontiers(bind, symbol)
        latest = f["vol_feature_history"]
        if latest is None:
            why = ("vol_feature_history is absent or empty: the initial backfill is manual "
                   "(python -m scripts.backfill_vol_history --db data/irondesk.db)")
            log.warning("vol history backfill [%s]: skipped — %s", trigger, why)
            return {"outcome": "skipped", "reason": why, "frontier": f}
        start = dt.date.fromisoformat(latest) + dt.timedelta(days=1)
        rep = VF.backfill(bind, symbol=symbol, start=start, end=None, dry_run=False,
                          cap_at_frontier=True, features_cfg=features_cfg)
        res = {"outcome": "ok" if rep.inserted else "nothing_new", "from": start.isoformat(),
               "latest_before": latest, "inserted": len(rep.inserted),
               "first": rep.inserted[0] if rep.inserted else None,
               "last": rep.inserted[-1] if rep.inserted else None,
               "frontier": rep.frontier, "notes": rep.notes, "warnings": rep.warnings,
               "null_counts": {k: v for k, v in rep.null_counts.items() if v}}
        for w in rep.warnings:
            log.warning("vol history backfill [%s]: %s", trigger, w)
        log.info("vol history backfill [%s]: %s — inserted %d row(s)%s (stored through %s before; "
                 "input frontier %s)%s", trigger, res["outcome"], res["inserted"],
                 f" {res['first']} .. {res['last']}" if rep.inserted else "", latest,
                 f.get("input_frontier"), f"; NULLs {res['null_counts']}" if res["null_counts"] else "")
        if rep.inserted or rep.warnings:
            write_run(bind, job=JOB_VOL_BACKFILL, trigger=trigger, started=started, finished=_now_utc(),
                      outcome="ok", summary=res)
        return res
    except Exception as exc:                               # scheduler jobs must not die
        log.exception("vol history backfill [%s] failed: %s", trigger, exc)
        res = {"outcome": "failed", "error": f"{type(exc).__name__}: {exc}"}
        write_run(bind, job=JOB_VOL_BACKFILL, trigger=trigger, started=started, finished=_now_utc(),
                  outcome="failed", summary=res)
        return res


# ── 2b. weekly verify (read-only) ─────────────────────────────────────────────

def verify_due(bind, now: dt.datetime) -> tuple[bool, str]:
    """Startup rule: due when no verify ran in the last 7 days, or the last
    one failed on an earlier IST day."""
    runs = [r for r in last_runs(bind, JOB_VOL_VERIFY) if r["outcome"] != "skipped"]
    if not runs:
        return True, "no vol history verify on record"
    t = _parse_ts(runs[0]["started_at"])
    if t is None or now - t >= dt.timedelta(days=VERIFY_EVERY_DAYS):
        return True, f"last vol history verify {runs[0]['started_at']} is {VERIFY_EVERY_DAYS}+ days old"
    if runs[0]["outcome"] == "failed" and t.astimezone(IST).date() < now.astimezone(IST).date():
        return True, f"last vol history verify {runs[0]['started_at']} failed; retrying once today"
    return False, f"last vol history verify {runs[0]['started_at']} ({runs[0]['outcome']}) is within 7 days"


def vol_history_verify(ro_bind, rw_bind, symbol: str = "NIFTY", *, trigger: str = "cron",
                       now: Optional[dt.datetime] = None, features_cfg=None) -> dict:
    """Run scripts/backfill_vol_history.py --verify's code path
    (vol_features.verify) on the READ-ONLY engine `ro_bind`, record the
    result in eventcal_job_run_v2 through `rw_bind`.  Never rewrites a row.
    A cron run within 24 h of a finished verify (the startup catch-up just ran
    it) is skipped.  Never raises."""
    started = now or _now_utc()
    try:
        if trigger == "cron":
            recent = [r for r in last_runs(rw_bind, JOB_VOL_VERIFY) if r["outcome"] not in ("skipped", "failed")]
            t = _parse_ts(recent[0]["started_at"]) if recent else None
            if t is not None and started - t < VERIFY_CRON_DEDUP:
                why = f"a vol history verify already ran at {recent[0]['finished_at']}"
                log.info("%s [%s]: skipped — %s", JOB_VOL_VERIFY, trigger, why)
                return {"job": JOB_VOL_VERIFY, "outcome": "skipped", "reason": why}
        from backend.history import vol_features as VF
        if not VF.table_present(ro_bind):
            res = {"job": JOB_VOL_VERIFY, "outcome": "nothing_due", "checked": 0, "mismatches": 0,
                   "notes": ["vol_feature_history absent: nothing to verify"]}
            log.info("%s [%s]: vol_feature_history absent — nothing to verify", JOB_VOL_VERIFY, trigger)
            write_run(rw_bind, job=JOB_VOL_VERIFY, trigger=trigger, started=started, finished=now or _now_utc(),
                      outcome="nothing_due", summary=res)
            return res
        vr = VF.verify(ro_bind, symbol=symbol, features_cfg=features_cfg)
        n = len(vr.mismatches)
        res = {"job": JOB_VOL_VERIFY, "outcome": "ok" if n == 0 else "partial", "checked": vr.checked,
               "matched": vr.matched, "mismatches": n, "code_sha_changed": vr.code_sha_changed,
               "range_from": vr.range_from, "range_to": vr.range_to, "notes": vr.notes[:20],
               "mismatch_dates": [m["date"] for m in vr.mismatches][:MISMATCH_DATES_KEPT],
               "mismatch_causes": sorted({m["cause"].split(":", 1)[0] for m in vr.mismatches})}
        if n:
            log.warning("%s [%s]: %d of %d stored vol_feature_history row(s) are STALE (first %s); nothing "
                        "rewritten — %s", JOB_VOL_VERIFY, trigger, n, vr.checked, res["mismatch_dates"][:5],
                        REBUILD_HINT)
        else:
            log.info("%s [%s]: %d row(s) checked (%s .. %s), all inputs_sha256 match", JOB_VOL_VERIFY, trigger,
                     vr.checked, vr.range_from, vr.range_to)
        write_run(rw_bind, job=JOB_VOL_VERIFY, trigger=trigger, started=started, finished=now or _now_utc(),
                  outcome=res["outcome"], summary=res)
        return res
    except Exception as exc:                               # scheduler jobs must not die
        log.exception("%s [%s] failed: %s", JOB_VOL_VERIFY, trigger, exc)
        res = {"job": JOB_VOL_VERIFY, "outcome": "failed", "error": f"{type(exc).__name__}: {exc}"}
        write_run(rw_bind, job=JOB_VOL_VERIFY, trigger=trigger, started=started, finished=now or _now_utc(),
                  outcome="failed", summary=res)
        return res


# ── 2c. /api/calendar/health data-quality section ─────────────────────────────

def vol_history_health(bind, symbol: str = "NIFTY") -> tuple[dict, list[dict]]:
    """(info, warnings) for /api/calendar/health: the stored vol history's
    end vs the input frontier, and the latest weekly verify's mismatch count.
    Read-only.  Warnings:
      VOL_HISTORY_STALE_ROWS     latest verify found N mismatched rows (manual rebuild)
      VOL_HISTORY_VERIFY_FAILED  latest verify run failed
      VOL_HISTORY_BEHIND_INPUTS  stored rows end before the input frontier"""
    f = frontiers(bind, symbol)
    runs = [r for r in last_runs(bind, JOB_VOL_VERIFY) if r["outcome"] != "skipped"]
    last = runs[0] if runs else None
    summ = {}
    if last is not None:
        try:
            summ = json.loads(last["summary"] or "{}")
        except ValueError:
            summ = {}
    info = {"latest_row": f["vol_feature_history"], "input_frontier": f["input_frontier"],
            "inputs": {k: f[k] for k in ("fo_bhavcopy_row", "india_vix_daily", "daily_ohlc")},
            "last_verify": None if last is None else {
                "started_at": last["started_at"], "finished_at": last["finished_at"], "trigger": last["trigger"],
                "outcome": last["outcome"], "checked": summ.get("checked"), "mismatches": summ.get("mismatches")},
            "note": "derived, append-only; extended after every bhavcopy ingest, verified weekly (Sun 08:15 IST); "
                    "a mismatch is never auto-rewritten — " + REBUILD_HINT}
    warns: list[dict] = []
    if last is not None and last["outcome"] == "failed":
        warns.append({"warning": "VOL_HISTORY_VERIFY_FAILED", "component": "vol_feature_history",
                      "verified_at": last["finished_at"],
                      "message": f"the latest vol history verify ({last['finished_at']}) failed: {summ.get('error')}"})
    elif last is not None and int(summ.get("mismatches") or 0) > 0:
        n = int(summ["mismatches"])
        warns.append({"warning": "VOL_HISTORY_STALE_ROWS", "component": "vol_feature_history",
                      "mismatches": n, "checked": summ.get("checked"), "verified_at": last["finished_at"],
                      "first_dates": (summ.get("mismatch_dates") or [])[:10],
                      "message": f"{n} of {summ.get('checked')} stored vol_feature_history row(s) no longer match "
                                 f"their inputs (verify {last['finished_at']}); Surprise Vulnerability reads stale "
                                 f"history — {REBUILD_HINT}"})
    if f["vol_feature_history"] and f["input_frontier"] and f["vol_feature_history"] < f["input_frontier"]:
        warns.append({"warning": "VOL_HISTORY_BEHIND_INPUTS", "component": "vol_feature_history",
                      "latest_row": f["vol_feature_history"], "input_frontier": f["input_frontier"],
                      "message": f"vol_feature_history ends {f['vol_feature_history']} but every input reaches "
                                 f"{f['input_frontier']}: the post-ingest backfill has not run or failed (see logs)"})
    return info, warns


__all__ = ["LOCK", "acquire", "release", "date_status", "retry_plan", "frontiers", "vix_behind", "vol_behind",
           "write_run", "last_runs", "vol_history_incremental", "verify_due", "vol_history_verify",
           "vol_history_health", "JOB_VOL_BACKFILL", "JOB_VOL_VERIFY", "REBUILD_HINT"]
