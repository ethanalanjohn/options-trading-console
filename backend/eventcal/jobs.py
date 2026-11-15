"""
eventcal/jobs.py — Stage-5 scheduled operation of the event-calendar ingestion
(CALENDAR_EVENT_RISK_SPECIFICATION.md §7 Stage 5; EVENT_SOURCE_REGISTER.md
"Refresh cadence summary").

    eventcal_refresh        daily 07:30 IST: every enabled feed whose source is
                            DUE by its register cadence (daily / weekly /
                            quarterly) since its last LIVE fetch attempt in
                            event_fetch_log_v2 runs through store.ingest —
                            exactly the CLI's code path (eventcal/ingest_run.py),
                            one feed's failure isolated from the next; then
                            every DUE detection channel (RBI_PRESS_RSS, daily)
                            is polled by ingest_run.run_detection — one
                            fetch-log row, never an event — under the same
                            cadence / DISABLED / BLOCKED gating.
    eventcal_horizon_watch  daily 07:35 IST: feed health's horizon checks
                            (gate-type contiguous coverage, the gate's session
                            list end, source schedule horizons — 15 sessions)
                            evaluated and logged; /api/calendar/health computes
                            the same warnings on every read.
    eventcal_verify         weekly Sun 08:00 IST: every enabled feed re-fetched
                            regardless of cadence through the store's verify
                            path (last_verified stamps; detection channels
                            are not verified — they assert no events), provider-conflict
                            records (eventcal/conflicts.py), the head <->
                            revision consistency check (data-quality §3) and
                            the v1 seed-pipeline verification pass
                            (eventcal/seed_verify.py: SOURCES.sha256 -> seed ->
                            event_calendar_v1 / event_schedule_doc_v1 drift,
                            last_verified / seed_batch_id stamps; reports only).

Laptop operation (the app runs under caffeinate on a laptop that is often
asleep or shut in the morning):
  * the cron jobs are registered with main._CHAIN_JOB_OPTS
    (misfire_grace_time=None, coalesce=True, max_instances=1): a 07:30 run the
    machine slept through runs ONCE on wake, never one per missed day;
  * eventcal_startup_catchup runs once after every app start (the scheduler's
    memory job store forgets missed runs across a restart or a --reload):
    refresh is cadence-gated, so it fetches only what is overdue; the
    horizon watch runs if it has not run today; verify runs if no verify ran
    in the last 7 days; the seed verification (no network) runs on its own
    (eventcal_seed_verify) when verify is not due but no seed-verification
    result is younger than 7 days (e.g. the first start after a deploy);
  * one module lock serialises the three jobs (a wake-up firing refresh, the
    watch and the startup catch-up together runs them one after another) and
    the gating is re-read INSIDE the lock, so a second trigger finds nothing
    due — never a double fetch;
  * a cron verify that finds a verify finished in the last 24 h (the startup
    catch-up just ran it) skips — never two verify passes per wake.
Every job runs in the scheduler's thread pool (never on the API's event loop),
logs every outcome, writes one append-only eventcal_job_run_v2 row per run
that did work, and NEVER raises.

Part 12 alerts: every job above (and eventcal_verify_source, the admin pane's
per-source verification trigger) runs the alert generator (eventcal/alerts.py)
once after it finishes — after the job's lock is released, under the
generator's own lock, in the same scheduler thread; the startup catch-up runs
it ONCE at its end, not after each inner job.  A job skipped for the lock or
not due raises no alert run.  The generator dedups on the underlying fact, so
a wake-up firing several jobs never duplicates an alert.

A BLOCKED source (feed health: two consecutive blocked attempts) and a
DISABLED one are never fetched by the scheduler ("a blocked source is marked
BLOCKED in health, never hammered"; manual re-enable after review = a
successful `python -m scripts.eventcal_ingest --source <id>`).
"""
from __future__ import annotations

import datetime as dt
import functools
import json
import logging
import threading
from typing import Optional, Sequence

import pytz
from sqlalchemy import select

from . import ingest_run as IR
from . import seed_verify as SV
from . import service
from .models import EventcalJobRunV2, EventFetchLogV2, EventRevisionV2, EventSourceV2, EventV2

log = logging.getLogger(__name__)

IST = pytz.timezone("Asia/Kolkata")
UTC = dt.timezone.utc

CADENCE_DAYS = {"daily": 1, "weekly": 7, "quarterly": 92}
VERIFY_EVERY_DAYS = 7
VERIFY_CRON_DEDUP = dt.timedelta(hours=24)
LOCK_WAIT_S = 1800.0

JOB_REFRESH = "eventcal_refresh"
JOB_VERIFY = "eventcal_verify"
JOB_HORIZON = "eventcal_horizon_watch"
JOB_SEED_VERIFY = SV.JOB_SEED_VERIFY
JOB_VERIFY_SOURCE = "eventcal_verify_source"

_LOCK = threading.Lock()

# Indirections so tests can pin the DB, the clock and the feeds.
FEEDS: Sequence[IR.Feed] = IR.FEEDS
DETECTIONS: Sequence[IR.Detection] = IR.DETECTIONS


def _detections() -> list:
    """Detection channels the refresh polls (one a test's FEEDS already
    stands in for is left to that feed)."""
    feed_ids = {f.source_id for f in FEEDS}
    return [d for d in DETECTIONS if d.source_id not in feed_ids]


def get_session():
    from backend.db.session import get_session as _gs
    return _gs()


def _now() -> dt.datetime:
    return dt.datetime.now(UTC)


def _iso(t: dt.datetime) -> str:
    return t.astimezone(UTC).isoformat(timespec="seconds")


def _ist_date(t: dt.datetime) -> dt.date:
    return t.astimezone(IST).date()


def _parse(ts: Optional[str]) -> Optional[dt.datetime]:
    if not ts:
        return None
    t = dt.datetime.fromisoformat(ts)
    return t if t.tzinfo is not None else t.replace(tzinfo=UTC)


# ── Part 12: the alert generator after every job ──────────────────────────────

_NO_ALERT_OUTCOMES = ("skipped", "not_due")


def run_job_alerts(job: Optional[str], trigger: Optional[str], now: Optional[dt.datetime] = None) -> dict:
    """The alert generator on this module's session factory (tests pin it)
    and clock.  Never raises (alerts.run_alerts does not)."""
    from . import alerts as AL
    return AL.run_alerts(trigger=trigger or "cron", now=now or _now(), source=job,
                         session_factory=lambda: get_session())


def _alerting(fn):
    """Run the alert generator once after the job (keyword `alerts=False`
    suppresses it — the startup catch-up runs it once at its own end)."""
    @functools.wraps(fn)
    def wrapper(*args, alerts: bool = True, **kw):
        out = fn(*args, **kw)
        if alerts and isinstance(out, dict) and out.get("outcome") not in _NO_ALERT_OUTCOMES:
            out["alerts"] = run_job_alerts(out.get("job"), out.get("trigger"), kw.get("now"))
        return out
    return wrapper


# ── cadence gating ────────────────────────────────────────────────────────────

def _source_logs(db, source_id: str, now: dt.datetime) -> list[EventFetchLogV2]:
    """The source's fetch-log rows at or before `now`, newest first."""
    rows = db.execute(select(EventFetchLogV2).where(EventFetchLogV2.source_id == source_id)
                      .order_by(EventFetchLogV2.id.desc())).scalars()
    out = []
    for r in rows:
        t = _parse(r.fetched_at)
        if t is not None and t <= now:
            out.append(r)
    return out


def source_plan(db, now: dt.datetime, feeds: Sequence[IR.Feed], *, verify: bool = False) -> dict[str, dict]:
    """Per source_id of `feeds`: {"run": bool, "reason", "state", "cadence",
    "last_live_attempt"}.  A source runs when it is enabled, not BLOCKED, and
    (verify, or) DUE: no live attempt on record, or its last LIVE attempt's IST
    date is at least one cadence (1 / 7 / 92 days) before today's.  Date-based
    on purpose: a daily source fetched at 07:30:05 yesterday is due at 07:30
    today, and a restart later the same day finds it not due."""
    today = _ist_date(now)
    plan: dict[str, dict] = {}
    for sid in dict.fromkeys(f.source_id for f in feeds):
        src = db.execute(select(EventSourceV2).where(EventSourceV2.source_id == sid)).scalar_one_or_none()
        if src is None:
            plan[sid] = {"run": False, "reason": "not in the source register", "state": "UNREGISTERED",
                         "cadence": None, "last_live_attempt": None}
            continue
        logs = _source_logs(db, sid, now)
        live = [r for r in logs if service._is_live(r)]
        last_live = live[0] if live else None
        last_ok = next((r for r in live if r.outcome in IR.SUCCESS_OUTCOMES), None)
        state, why = service._source_state(src, last_live, last_ok, now, last_replay=logs[0] if logs else None,
                                           attempts=service.live_attempts(logs, sid))
        row = {"state": state, "cadence": src.refresh_cadence,
               "last_live_attempt": last_live.fetched_at if last_live else None}
        if state == "DISABLED":
            plan[sid] = {**row, "run": False, "reason": "disabled by the operator"}
            continue
        if state == "BLOCKED":
            plan[sid] = {**row, "run": False, "reason": f"BLOCKED — not retried by the scheduler: {why}"}
            continue
        if verify:
            plan[sid] = {**row, "run": True, "reason": "weekly verify: re-fetch regardless of cadence"}
            continue
        cad = CADENCE_DAYS.get(src.refresh_cadence)
        if cad is None:
            plan[sid] = {**row, "run": False, "reason": f"cadence {src.refresh_cadence!r}: not scheduled"}
            continue
        if last_live is None:
            plan[sid] = {**row, "run": True, "reason": "no live fetch attempt on record"}
            continue
        age = (today - _ist_date(_parse(last_live.fetched_at))).days
        if age >= cad:
            plan[sid] = {**row, "run": True,
                         "reason": f"due: last live attempt {last_live.fetched_at} is {age} day(s) old "
                                   f"(cadence {src.refresh_cadence} = {cad} day(s))"}
        else:
            plan[sid] = {**row, "run": False,
                         "reason": f"not due: last live attempt {last_live.fetched_at} is {age} day(s) old "
                                   f"(cadence {src.refresh_cadence} = {cad} day(s))"}
    return plan


# ── job-run audit rows ────────────────────────────────────────────────────────

def _write_run(db, *, job: str, trigger: str, started: dt.datetime, finished: dt.datetime,
               outcome: str, summary: dict) -> None:
    db.add(EventcalJobRunV2(job=job, trigger=trigger, started_at=_iso(started), finished_at=_iso(finished),
                            outcome=outcome, summary=json.dumps(summary, sort_keys=True, default=str)))
    db.commit()


def _write_failed_run(job: str, trigger: str, started: dt.datetime, exc: BaseException) -> None:
    try:
        with get_session() as db:
            _write_run(db, job=job, trigger=trigger, started=started, finished=_now(), outcome="failed",
                       summary={"error": f"{type(exc).__name__}: {exc}"})
    except Exception as exc2:                              # the log line is then the only trace
        log.error("%s: could not record the failed run either: %s", job, exc2)


def last_runs(db, job: str, limit: int = 20) -> list[EventcalJobRunV2]:
    return list(db.execute(select(EventcalJobRunV2).where(EventcalJobRunV2.job == job)
                           .order_by(EventcalJobRunV2.id.desc()).limit(limit)).scalars())


def _feed_outcome(rows: Sequence[dict]) -> str:
    if not rows:
        return "nothing_due"
    ok = sum(1 for r in rows if r["outcome"] in IR.SUCCESS_OUTCOMES)
    return "ok" if ok == len(rows) else ("failed" if ok == 0 else "partial")


def _log_rows(job: str, rows: Sequence[dict]) -> None:
    for r in rows:
        if r["outcome"] in IR.SUCCESS_OUTCOMES:
            log.info("%s %s: %s seen %s new %s revised %s verified %s unchanged %s", job, r["label"],
                     r["outcome"], r["seen"], r["new"], r["revised"], r["verified"], r["unchanged"])
        else:
            log.warning("%s %s: FAILED %s", job, r["label"], r.get("error"))


def _acquire(job: str) -> bool:
    from backend import quiet_window as QW
    if QW.acquire(_LOCK, LOCK_WAIT_S, job):
        return True
    if QW.deferred():                                      # decision window: the guard defers the run
        return False
    log.error("%s: another eventcal job held the lock for %.0f s — this run is skipped", job, LOCK_WAIT_S)
    return False


# ── eventcal_refresh ──────────────────────────────────────────────────────────

@_alerting
def eventcal_refresh_job(trigger: str = "cron", now: Optional[dt.datetime] = None) -> dict:
    """Daily 07:30 IST (and the startup catch-up): fetch every DUE source's
    feeds through the shared ingest path.  Never raises."""
    started = now or _now()
    if not _acquire(JOB_REFRESH):
        return {"job": JOB_REFRESH, "outcome": "skipped", "reason": "lock wait timed out"}
    try:
        with get_session() as db:
            IR.register_sources(db)
            dets = _detections()
            plan = source_plan(db, started, [*FEEDS, *dets])
            due = [f for f in FEEDS if plan.get(f.source_id, {}).get("run")]
            due_det = [d.source_id for d in dets if plan.get(d.source_id, {}).get("run")]
            for sid, p in plan.items():
                log.info("%s [%s] %s: %s", JOB_REFRESH, trigger, sid, p["reason"])
            rows = IR.run_feeds(db, due, fetched_at=now) if due else []
            if due_det:                                    # detection poll: fetch-log row only, never events
                rows += IR.run_detections(db, due_det, fetched_at=now, detections=dets)
            _log_rows(JOB_REFRESH, rows)
            outcome = _feed_outcome(rows)
            totals = IR.summary_totals(rows)
            summary = {"plan": plan, "feeds": rows, "totals": totals}
            if rows or trigger != "startup":                # a no-op restart leaves no audit row
                _write_run(db, job=JOB_REFRESH, trigger=trigger, started=started, finished=now or _now(),
                           outcome=outcome, summary=summary)
        log.info("%s [%s]: %s — %d feed(s) run, %s", JOB_REFRESH, trigger, outcome, len(rows), totals)
        return {"job": JOB_REFRESH, "trigger": trigger, "outcome": outcome, "plan": plan, "feeds": rows,
                "totals": totals}
    except Exception as exc:                               # scheduler jobs must not die
        log.exception("%s [%s] failed: %s", JOB_REFRESH, trigger, exc)
        _write_failed_run(JOB_REFRESH, trigger, started, exc)
        return {"job": JOB_REFRESH, "trigger": trigger, "outcome": "failed", "error": f"{type(exc).__name__}: {exc}"}
    finally:
        _LOCK.release()


# ── eventcal_verify ───────────────────────────────────────────────────────────

def head_consistency(db) -> list[dict]:
    """Data-quality §3: every event_v2 head must equal its latest revision's
    snapshot (the head is a projection).  Returns the drifted heads."""
    from .normalize import NormalizedEvent
    latest: dict[str, EventRevisionV2] = {}
    for r in db.execute(select(EventRevisionV2).order_by(EventRevisionV2.event_uid,
                                                         EventRevisionV2.revision_seq)).scalars():
        latest[r.event_uid] = r
    drift = []
    for h in db.execute(select(EventV2)).scalars():
        r = latest.get(h.event_uid)
        if r is None:
            drift.append({"event_uid": h.event_uid, "fields": ["<no revision>"]})
            continue
        fields = [f for f in NormalizedEvent.SNAPSHOT_FIELDS if getattr(h, f) != getattr(r, f)]
        if h.revision_seq != r.revision_seq:
            fields.append("revision_seq")
        if fields:
            drift.append({"event_uid": h.event_uid, "fields": fields})
    return drift


def verify_due(db, now: dt.datetime) -> tuple[bool, str]:
    """Startup catch-up rule: due when no verify run started in the last 7
    days, or the last one failed outright on an earlier IST day."""
    runs = [r for r in last_runs(db, JOB_VERIFY) if r.outcome != "skipped"]
    if not runs:
        return True, "no verify run on record"
    last = runs[0]
    t = _parse(last.started_at)
    if now - t >= dt.timedelta(days=VERIFY_EVERY_DAYS):
        return True, f"last verify run {last.started_at} is {(now - t).days} day(s) old"
    if last.outcome == "failed" and _ist_date(t) < _ist_date(now):
        return True, f"last verify run {last.started_at} failed; retrying once today"
    return False, f"last verify run {last.started_at} ({last.outcome}) is within {VERIFY_EVERY_DAYS} days"


@_alerting
def eventcal_verify_job(trigger: str = "cron", now: Optional[dt.datetime] = None) -> dict:
    """Weekly (Sun 08:00 IST): re-fetch every enabled, not-BLOCKED source
    regardless of cadence through the store's verify path, then record
    provider conflicts and check head/revision consistency.  Never raises."""
    from . import conflicts as CF
    started = now or _now()
    if not _acquire(JOB_VERIFY):
        return {"job": JOB_VERIFY, "outcome": "skipped", "reason": "lock wait timed out"}
    try:
        with get_session() as db:
            if trigger == "cron":
                recent = [r for r in last_runs(db, JOB_VERIFY) if r.outcome not in ("skipped", "failed")]
                if recent and started - _parse(recent[0].started_at) < VERIFY_CRON_DEDUP:
                    why = f"a verify run already finished at {recent[0].finished_at} (startup catch-up)"
                    log.info("%s [%s]: skipped — %s", JOB_VERIFY, trigger, why)
                    return {"job": JOB_VERIFY, "trigger": trigger, "outcome": "skipped", "reason": why}
            IR.register_sources(db)
            plan = source_plan(db, started, FEEDS, verify=True)
            for sid, p in plan.items():
                log.info("%s [%s] %s: %s", JOB_VERIFY, trigger, sid, p["reason"])
            feeds = [f for f in FEEDS if plan.get(f.source_id, {}).get("run")]
            rows = IR.run_feeds(db, feeds, verify=True, fetched_at=now)
            _log_rows(JOB_VERIFY, rows)
            conf = CF.record_conflicts(db, now=now)
            db.commit()
            drift = head_consistency(db)
            if drift:
                log.error("%s: %d event_v2 head(s) drifted from their latest revision: %s", JOB_VERIFY,
                          len(drift), drift[:10])
            # v1 seed-pipeline verification (never raises; its own commit / rollback)
            seed = SV.compact(SV.seed_verify_step(db, now=started))
            outcome = _feed_outcome(rows) if rows else "nothing_due"
            totals = IR.summary_totals(rows)
            summary = {"plan": plan, "feeds": rows, "totals": totals, "conflicts": conf,
                       "head_drift": drift, "seed_verify": seed}
            _write_run(db, job=JOB_VERIFY, trigger=trigger, started=started, finished=now or _now(),
                       outcome=outcome, summary=summary)
        log.info("%s [%s]: %s — %d feed(s), %s; conflicts %d open (%d opened, %d closed); head drift %d",
                 JOB_VERIFY, trigger, outcome, len(rows), totals, conf["open"], len(conf["opened"]),
                 len(conf["closed"]), len(drift))
        return {"job": JOB_VERIFY, "trigger": trigger, "outcome": outcome, "plan": plan, "feeds": rows,
                "totals": totals, "conflicts": conf, "head_drift": drift, "seed_verify": seed}
    except Exception as exc:                               # scheduler jobs must not die
        log.exception("%s [%s] failed: %s", JOB_VERIFY, trigger, exc)
        _write_failed_run(JOB_VERIFY, trigger, started, exc)
        return {"job": JOB_VERIFY, "trigger": trigger, "outcome": "failed", "error": f"{type(exc).__name__}: {exc}"}
    finally:
        _LOCK.release()


# ── eventcal_seed_verify (standalone: startup catch-up / manual) ─────────────

@_alerting
def eventcal_seed_verify_job(trigger: str = "startup", now: Optional[dt.datetime] = None) -> dict:
    """The v1 seed-pipeline verification pass on its own (no network): the
    startup catch-up runs it when no result is younger than 7 days and the
    weekly verify (which includes it) is not due.  Re-checks due-ness inside
    the lock (a second trigger on the same wake finds it not due).  One
    eventcal_job_run_v2 row (job eventcal_seed_verify).  Never raises."""
    started = now or _now()
    if not _acquire(JOB_SEED_VERIFY):
        return {"job": JOB_SEED_VERIFY, "outcome": "skipped", "reason": "lock wait timed out"}
    try:
        with get_session() as db:
            due, why = SV.seed_verify_due(db, started)
            if not due:
                log.info("%s [%s]: not due — %s", JOB_SEED_VERIFY, trigger, why)
                return {"job": JOB_SEED_VERIFY, "trigger": trigger, "outcome": "not_due", "reason": why}
            res = SV.compact(SV.seed_verify_step(db, now=started))
            _write_run(db, job=JOB_SEED_VERIFY, trigger=trigger, started=started, finished=now or _now(),
                       outcome=res["outcome"], summary=res)
        return {"job": JOB_SEED_VERIFY, "trigger": trigger, **res}
    except Exception as exc:                               # scheduler jobs must not die
        log.exception("%s [%s] failed: %s", JOB_SEED_VERIFY, trigger, exc)
        _write_failed_run(JOB_SEED_VERIFY, trigger, started, exc)
        return {"job": JOB_SEED_VERIFY, "trigger": trigger, "outcome": "failed",
                "error": f"{type(exc).__name__}: {exc}"}
    finally:
        _LOCK.release()


# ── eventcal_horizon_watch ────────────────────────────────────────────────────

def horizon_report(db, now: dt.datetime) -> dict:
    """The horizon checks exactly as /api/calendar/health computes them, plus
    the gate-feeding sources that are not OK."""
    from .confidence import c_health, gate_feed_not_ok
    h = service.feed_health(db, now=now)
    cal = service.gate_calendar(db)[0]
    not_ok = gate_feed_not_ok(c_health(h), cal.required, h)
    return {"horizon_warnings": h["horizon_warnings"], "source_horizon_warnings": h["source_horizon_warnings"],
            "gate_session_list": h["gate_session_list"], "gate_feeds_not_ok": not_ok,
            "c_health": c_health(h)["value"]}


@_alerting
def eventcal_horizon_watch_job(trigger: str = "cron", now: Optional[dt.datetime] = None) -> dict:
    """Daily 07:35 IST: evaluate and LOG every horizon warning (gate-type
    contiguous coverage within 15 sessions, the gate's session-list cliff,
    source schedule horizons) and every gate-feeding source not OK.  Never
    raises."""
    started = now or _now()
    if not _acquire(JOB_HORIZON):
        return {"job": JOB_HORIZON, "outcome": "skipped", "reason": "lock wait timed out"}
    try:
        with get_session() as db:
            rep = horizon_report(db, started)
            for w in rep["horizon_warnings"]:
                log.warning("%s: %s %s — %s", JOB_HORIZON, w.get("event_type"), w.get("warning"),
                            w.get("message") or f"covers to {w.get('covers_to')}")
            for w in rep["source_horizon_warnings"]:
                log.warning("%s: source %s %s (schedule horizon %s, %s session(s) left)", JOB_HORIZON,
                            w["source_id"], w["flag"], w["schedule_horizon"], w["horizon_sessions_remaining"])
            for s in rep["gate_feeds_not_ok"]:
                log.warning("%s: gate-feeding source %s is %s (%s)", JOB_HORIZON, s["source_id"], s["state"],
                            s.get("why"))
            n = len(rep["horizon_warnings"]) + len(rep["source_horizon_warnings"])
            outcome = "ok"
            if n == 0 and not rep["gate_feeds_not_ok"]:
                log.info("%s: no horizon warning active", JOB_HORIZON)
            _write_run(db, job=JOB_HORIZON, trigger=trigger, started=started, finished=now or _now(),
                       outcome=outcome, summary={**rep, "n_warnings": n})
        return {"job": JOB_HORIZON, "trigger": trigger, "outcome": outcome, **rep, "n_warnings": n}
    except Exception as exc:                               # scheduler jobs must not die
        log.exception("%s [%s] failed: %s", JOB_HORIZON, trigger, exc)
        _write_failed_run(JOB_HORIZON, trigger, started, exc)
        return {"job": JOB_HORIZON, "trigger": trigger, "outcome": "failed", "error": f"{type(exc).__name__}: {exc}"}
    finally:
        _LOCK.release()


def horizon_watch_due(db, now: dt.datetime) -> tuple[bool, str]:
    runs = [r for r in last_runs(db, JOB_HORIZON) if r.outcome == "ok"]
    if not runs:
        return True, "no horizon-watch run on record"
    t = _parse(runs[0].started_at)
    if _ist_date(t) < _ist_date(now):
        return True, f"last horizon watch {runs[0].started_at} was before today"
    return False, f"horizon watch already ran today ({runs[0].started_at})"


# ── startup catch-up (the laptop was off) ─────────────────────────────────────

def eventcal_startup_catchup(now: Optional[dt.datetime] = None) -> dict:
    """After every app start: refresh (cadence-gated: fetches only what is
    overdue), the horizon watch when it has not run today, verify when none
    ran in the last 7 days.  Sequential, in the scheduler's thread pool.
    Never raises."""
    out: dict = {}
    try:
        out["refresh"] = eventcal_refresh_job(trigger="startup", now=now, alerts=False)
        t = now or _now()
        with get_session() as db:
            hw_due, hw_why = horizon_watch_due(db, t)
            v_due, v_why = verify_due(db, t)
        log.info("eventcal startup: horizon watch %s (%s); verify %s (%s)",
                 "due" if hw_due else "not due", hw_why, "due" if v_due else "not due", v_why)
        out["horizon_watch"] = (eventcal_horizon_watch_job(trigger="startup", now=now, alerts=False) if hw_due
                                else {"outcome": "not_due", "reason": hw_why})
        out["verify"] = (eventcal_verify_job(trigger="startup", now=now, alerts=False) if v_due
                         else {"outcome": "not_due", "reason": v_why})
        if v_due:
            out["seed_verify"] = {"outcome": "with_verify",
                                  "result": (out["verify"].get("seed_verify") or {}).get("outcome")}
        else:
            out["seed_verify"] = eventcal_seed_verify_job(trigger="startup", now=now, alerts=False)
    except Exception as exc:                               # scheduler jobs must not die
        log.exception("eventcal startup catch-up failed: %s", exc)
        out["error"] = f"{type(exc).__name__}: {exc}"
    # Part 12: ONE alert run per start (after whatever the catch-up did)
    out["alerts"] = run_job_alerts("eventcal_startup", "startup", now)
    return out


# ── eventcal_verify_source (the admin pane's per-source verification trigger) ─

@_alerting
def eventcal_verify_source_job(source_id: str, trigger: str = "manual", now: Optional[dt.datetime] = None,
                               entered_by: Optional[str] = None) -> dict:
    """Re-fetch ONE source through the store's verify path (last_verified
    stamps; material changes handled as in any ingest), then the
    provider-conflict scan — exactly the weekly verify's per-feed step, for a
    single source, on demand.  A DISABLED source is not fetched (enable it
    first); a BLOCKED one IS (this is the operator's manual re-enable after
    review — a success clears BLOCKED).  Same lock as the other eventcal jobs;
    one eventcal_job_run_v2 row; never raises."""
    from . import conflicts as CF
    started = now or _now()
    if not _acquire(JOB_VERIFY_SOURCE):
        return {"job": JOB_VERIFY_SOURCE, "outcome": "skipped", "reason": "lock wait timed out",
                "source_id": source_id}
    try:
        with get_session() as db:
            IR.register_sources(db)
            feeds = [f for f in FEEDS if f.source_id == source_id]
            rows: list[dict] = []
            conf = None
            if not feeds:
                plan = {"run": False, "reason": f"{source_id}: no automated feed (unknown or manual source)"}
            else:
                plan = source_plan(db, started, feeds, verify=True)[source_id]
                if plan["state"] == "BLOCKED":
                    plan = {**plan, "run": True,
                            "reason": "operator verify of a BLOCKED source (manual re-enable after review)"}
            log.info("%s [%s] %s: %s", JOB_VERIFY_SOURCE, trigger, source_id, plan["reason"])
            if plan.get("run"):
                rows = IR.run_feeds(db, feeds, verify=True, fetched_at=now)
                _log_rows(JOB_VERIFY_SOURCE, rows)
                conf = CF.record_conflicts(db, now=now)
                db.commit()
            outcome = _feed_outcome(rows) if rows else "nothing_due"
            summary = {"source_id": source_id, "plan": plan, "feeds": rows, "totals": IR.summary_totals(rows),
                       "conflicts": conf, "entered_by": entered_by}
            _write_run(db, job=JOB_VERIFY_SOURCE, trigger=trigger, started=started, finished=now or _now(),
                       outcome=outcome, summary=summary)
        log.info("%s [%s] %s: %s — %d feed(s)", JOB_VERIFY_SOURCE, trigger, source_id, outcome, len(rows))
        return {"job": JOB_VERIFY_SOURCE, "trigger": trigger, "outcome": outcome, **summary}
    except Exception as exc:                               # scheduler jobs must not die
        log.exception("%s [%s] %s failed: %s", JOB_VERIFY_SOURCE, trigger, source_id, exc)
        _write_failed_run(JOB_VERIFY_SOURCE, trigger, started, exc)
        return {"job": JOB_VERIFY_SOURCE, "trigger": trigger, "outcome": "failed", "source_id": source_id,
                "error": f"{type(exc).__name__}: {exc}"}
    finally:
        _LOCK.release()


__all__ = ["DETECTIONS", "CADENCE_DAYS", "VERIFY_EVERY_DAYS", "JOB_REFRESH", "JOB_VERIFY", "JOB_HORIZON", "JOB_VERIFY_SOURCE",
           "eventcal_verify_source_job", "run_job_alerts",
           "source_plan", "eventcal_refresh_job", "eventcal_verify_job", "eventcal_horizon_watch_job",
           "eventcal_startup_catchup", "eventcal_seed_verify_job", "JOB_SEED_VERIFY", "verify_due", "horizon_watch_due", "head_consistency",
           "horizon_report", "last_runs"]
