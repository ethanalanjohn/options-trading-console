"""
rules/paper.py — the daily IRON_CONDOR_V1 PAPER job and its 15-min mark job (step S5).

    run_paper_evaluation(engine)   at the PAPER rule version's template decision
                                   time (rules toml [experiment].paper_rule_version;
                                   version 2 = 15:00:00 IST since 2026-11-12,
                                   version 1 was 10:00:00; version 4 since
                                   2026-11-12, 15:00:00), trading days only:
                                   evaluates that version's primaries + ablations
                                   on today's decision-time live snapshot
                                   (rules.experiment.LiveProvider, the same
                                   snapshot rule as the live-tier experiment) in
                                   mode 'paper', one ledger per (rule_id, version)
                                   (experiment_id NULL).  An APPROVED
                                   variant opens a SHADOW position at that
                                   snapshot's quotes (sell bid / buy ask).
    run_paper_marks(engine)        on the 15-min capture grid: applies the S3
                                   exits to every open paper shadow position from
                                   the snapshots of its expiry captured since its
                                   last mark.  It marks EVERY open paper position,
                                   whatever its version (a version-1 position keeps
                                   its own version's exits: the rule version is
                                   looked up by the position's content_hash).

Never places an order: nothing here touches a feed, a broker or the legacy
`position` table.  Logs one line per variant.

Idempotent: a second run on the same day is a no-op for every variant that
already has today's paper evaluation — the rule_evaluation UNIQUE key
(rule_id, version, mode, COALESCE(experiment_id, ''), session_date) refuses a
second row; an IntegrityError from a concurrent run is treated the same way.

Starting equity of a NEW paper ledger: the rules toml
[experiment].starting_equity_inr if set, else config.toml [risk].capital —
recorded as such on shadow_ledger.equity_source and logged (never silent).
An existing ledger keeps its own starting equity.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import time
from typing import Callable, Optional

import pytz
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import registry
from .evaluate import evaluate_session
from .experiment import (LiveProvider, SessionPlan, _decision_ts, ensure_experiment_tables, resolve_equity,
                         ExperimentError, special_session)
from .ledger import Ledger, LedgerError, LedgerRefusal
from .models import RuleEvaluationRow, ShadowLedgerRow, ShadowMarkRow, ShadowPositionRow
from .store import record_evaluation, register_all

log = logging.getLogger(__name__)
IST = pytz.timezone("Asia/Kolkata")
PAPER_MODE = "paper"
PAPER_EXPERIMENT_ID = None
WAIT_FOR_CAPTURE_S = 600          # how long a job waits for its tick's snapshots
POLL_S = 15


def paper_rule_version() -> int:
    """The rule version the paper job evaluates: the rules toml
    [experiment].paper_rule_version (not hashed: choosing which registered
    version runs on paper changes no rule), else the latest version.  A value
    naming no registered primary falls back to the latest, with an error log."""
    latest = max(r.version for r in registry.RULE_VERSIONS)
    v = registry.load_model_config().get("experiment", {}).get("paper_rule_version")
    if v is None:
        return latest
    try:
        v = int(v)
    except (TypeError, ValueError):
        log.error("[experiment].paper_rule_version %r is not an integer: using version %d", v, latest)
        return latest
    if not registry.primary_rules(v):
        log.error("[experiment].paper_rule_version %d has no primary rule: using version %d", v, latest)
        return latest
    return v


def paper_rules():
    """The primaries + ablations of the paper rule version (one template)."""
    v = paper_rule_version()
    return [r for r in registry.RULE_VERSIONS if r.version == v]


def decision_hm() -> tuple[int, int]:
    """(hour, minute) of the paper rule version's template decision time
    (15:00 for version 2; version 1 was 10:00)."""
    t = paper_rules()[0].template.entry.decision_time
    h, m, _ = (int(x) for x in t.split(":"))
    return h, m


def paper_equity() -> tuple[float, str]:
    try:
        return resolve_equity(None)
    except ExperimentError:
        from backend.settings import get_settings
        cap = float(get_settings().risk.capital)
        return cap, ("config.toml [risk].capital (paper-ledger default: the rules toml has no "
                     "[experiment].starting_equity_inr)")


def _now() -> dt.datetime:
    return dt.datetime.now(IST)


def _snapshot_since(engine, symbol: str, since: dt.datetime, expiry: Optional[str] = None) -> bool:
    q = ("SELECT 1 FROM chain_snapshot WHERE symbol = :s AND status = 'ok' AND substr(ts_ist, 1, 10) = :d "
         "AND ts_ist >= :t" + (" AND expiry = :e" if expiry else "") + " LIMIT 1")
    p = {"s": symbol, "d": since.date().isoformat(), "t": since.isoformat(timespec="seconds")}
    if expiry:
        p["e"] = expiry
    with engine.connect() as c:
        return c.execute(text(q), p).first() is not None


def _capture_settled(engine, symbol: str, since: dt.datetime, quiet_s: float = 90.0) -> bool:
    """True once at least one ok snapshot is stamped at/after `since` today and
    none has arrived in the last `quiet_s` seconds (the tick's sequential
    multi-expiry pass is over)."""
    with engine.connect() as c:
        r = c.execute(text("SELECT MAX(ts_ist) FROM chain_snapshot WHERE symbol = :s AND status = 'ok' AND "
                           "substr(ts_ist, 1, 10) = :d AND ts_ist >= :t"),
                      {"s": symbol, "d": since.date().isoformat(), "t": since.isoformat(timespec="seconds")}).scalar()
    if not r:
        return False
    from .select import _parse_ts
    return (_now() - _parse_ts(r)).total_seconds() >= quiet_s


def _wait(cond: Callable[[], bool], wait_s: float, poll_s: float, sleep: Callable[[float], None],
          clock: Callable[[], float] = time.monotonic) -> bool:
    return _wait_until(cond, clock() + max(0.0, wait_s), poll_s, sleep, clock)


def _wait_until(cond: Callable[[], bool], deadline: float, poll_s: float, sleep: Callable[[float], None],
                clock: Callable[[], float] = time.monotonic) -> bool:
    """Poll `cond` until it holds or the absolute `deadline` (on `clock`) passes."""
    while True:
        if cond():
            return True
        now = clock()
        if now >= deadline:
            return False
        sleep(min(poll_s, max(0.0, deadline - now)))


def _evaluated(db: Session, rv, day: dt.date) -> bool:
    return db.query(RuleEvaluationRow).filter(
        RuleEvaluationRow.rule_id == rv.rule_id, RuleEvaluationRow.version == rv.version,
        RuleEvaluationRow.mode == PAPER_MODE, RuleEvaluationRow.experiment_id.is_(None),
        RuleEvaluationRow.session_date == day.isoformat()).count() > 0


def run_paper_evaluation(engine, *, now: Optional[dt.datetime] = None, symbol: str = "NIFTY",
                         rules=None, evaluator: Optional[Callable] = None, provider=None,
                         wait_s: float = WAIT_FOR_CAPTURE_S, poll_s: float = POLL_S,
                         sleep: Callable[[float], None] = time.sleep) -> dict:
    """Evaluate every rule version once for today's session (paper mode)."""
    from backend.feed.calendar import is_trading_day
    now = (now or _now()).astimezone(IST)
    day = now.date()
    why = special_session(day)
    if why is not None:
        log.info("V1 paper evaluation %s: %s — skipped", day, why)
        return {"date": day.isoformat(), "skipped": why}
    if not is_trading_day(day):
        log.info("V1 paper evaluation %s: not a trading day — skipped", day)
        return {"date": day.isoformat(), "skipped": "not a trading day"}
    rvs = list(rules or paper_rules())
    T = rvs[0].template
    if any(r.template_hash != rvs[0].template_hash for r in rvs):
        log.error("V1 paper evaluation %s: rule versions on different templates — refused", day)
        return {"date": day.isoformat(), "skipped": "rule versions on different templates"}
    dts = _decision_ts(T, day)
    if now < dts:
        log.info("V1 paper evaluation %s: before the decision time %s — skipped", day, T.entry.decision_time)
        return {"date": day.isoformat(), "skipped": "before the decision time"}
    ensure_experiment_tables(engine)
    db = Session(engine)
    out = {"date": day.isoformat(), "rule_version": rvs[0].version,
           "decision_time": T.entry.decision_time, "variants": {}}
    try:
        register_all(db)
        db.commit()
        todo = [rv for rv in rvs if not _evaluated(db, rv, day)]
        for rv in rvs:
            if rv not in todo:
                out["variants"][rv.rule_id] = "no-op: already evaluated today"
                log.info("V1 paper %s %s v%d: already evaluated today (no-op)", day, rv.rule_id, rv.version)
        if not todo:
            return out
        captured = _wait(lambda: _capture_settled(engine, symbol, dts), wait_s, poll_s, sleep) if wait_s > 0 \
            else _snapshot_since(engine, symbol, dts)
        if not captured:
            log.warning("V1 paper evaluation %s: no ok snapshot at/after %s within %.0f s; evaluating anyway "
                        "(the data-quality gate will say so)", day, dts.time(), wait_s)
        prov = provider or LiveProvider(engine, db, T, symbol=symbol,
                                        max_event_window=max(r.profile.event_window_sessions for r in rvs))
        has = day in set(getattr(prov, "live_sessions", []) or [])
        plan = SessionPlan(day, has, None if has else f"no ok chain_snapshot for {symbol} on {day}",
                           "live chain_snapshot days (paper job)")
        prep = prov.prepare(plan)
        evaluate = evaluator or evaluate_session
        eq0, eq_src = paper_equity()
        import dataclasses
        for rv in todo:
            led = Ledger(db, rv, PAPER_MODE, PAPER_EXPERIMENT_ID,
                         **({} if _ledger_exists(db, rv) else {"initial_equity_inr": eq0, "equity_source": eq_src}))
            try:
                eq = led.equity_inr()
            except LedgerError:
                eq = None
            inp = dataclasses.replace(prep.base, open_positions_this_variant=len(led.open_positions()),
                                      equity_inr=eq, open_risk_inr=led.open_risk_inr())
            res = evaluate(rv, inp)
            try:
                with db.begin_nested():
                    row = record_evaluation(db, rv, res, mode=PAPER_MODE, experiment_id=PAPER_EXPERIMENT_ID)
            except IntegrityError:
                out["variants"][rv.rule_id] = "no-op: already evaluated today (concurrent run)"
                log.info("V1 paper %s %s v%d: already evaluated (UNIQUE) — no-op", day, rv.rule_id, rv.version)
                continue
            msg = f"{res.status.value}" + (f" at {res.first_failed_gate}: "
                                           f"{(res.gate(res.first_failed_gate).reasons or [''])[0][:140]}"
                                           if res.first_failed_gate else "")
            if res.approved:
                cand = prep.candidate
                ex = prov.execute(cand, day, chain=prep.chain) if cand is not None and cand.selected else None
                if ex is None or ex.refusal:
                    msg += f"; NOT opened: {ex.refusal if ex else 'no selected candidate'}"
                else:
                    try:
                        pos = led.open(row, ex.candidate, entry_ts_ist=ex.entry_ts,
                                       sessions=prov.sessions_through(ex.candidate.expiry),
                                       provenance={"mode": PAPER_MODE, "job": "v1_paper_eval"})
                        msg += f"; SHADOW position {pos.id} opened ({pos.lots} lot(s), paper only — no order)"
                    except LedgerRefusal as e:
                        msg += f"; NOT opened: {e}"
            out["variants"][rv.rule_id] = msg
            log.info("V1 paper %s %s v%d: %s", day, rv.rule_id, rv.version, msg)
        db.commit()
        return out
    finally:
        db.close()


def _ledger_exists(db: Session, rv) -> bool:
    return db.query(ShadowLedgerRow).filter(
        ShadowLedgerRow.rule_id == rv.rule_id, ShadowLedgerRow.version == rv.version,
        ShadowLedgerRow.mode == PAPER_MODE, ShadowLedgerRow.experiment_id.is_(None)).count() > 0


def run_paper_marks(engine, *, now: Optional[dt.datetime] = None, symbol: str = "NIFTY",
                    grid_ts: Optional[dt.datetime] = None, wait_s: float = WAIT_FOR_CAPTURE_S,
                    poll_s: float = POLL_S, sleep: Callable[[float], None] = time.sleep,
                    clock: Callable[[], float] = time.monotonic) -> dict:
    """Apply exits to every open paper shadow position from the snapshots of
    its expiry captured after its last mark (or entry) and up to `now`.

    Review-B: the job waits for the tick's snapshots at most ONCE per tick —
    one shared deadline (`wait_s` from the start of the tick) for all open
    positions, not `wait_s` per position."""
    from backend.feed.calendar import is_trading_day
    from .marks import attach_forecast_readings, live_mark_from_snapshot, sessions_through
    from .select import _parse_ts
    live_clock = now is None
    now = (now or _now()).astimezone(IST)
    out = {"ts": now.isoformat(), "positions": {}}
    why = special_session(now.date())
    if why is not None:
        # same handling as the experiment LiveProvider (special session: no
        # marks, no exits that day); listed MUHURAT_SESSIONS dates only
        log.info("V1 paper mark %s: %s — skipped", now.date(), why)
        return {**out, "skipped": why}
    if not is_trading_day(now.date()):
        return {**out, "skipped": "not a trading day"}
    ensure_experiment_tables(engine)
    db = Session(engine)
    try:
        open_pos = db.query(ShadowPositionRow).filter(ShadowPositionRow.mode == PAPER_MODE,
                                                      ShadowPositionRow.experiment_id.is_(None),
                                                      ShadowPositionRow.status == "open").all()
        if not open_pos:
            return {**out, "note": "no open paper shadow positions"}
        g = (grid_ts or now).astimezone(IST)
        deadline = clock() + max(0.0, wait_s)          # ONE wait budget for the whole tick
        s7_by_template: dict = {}                       # S7 readings builder per rule template (lazy, never raises)
        for pos in open_pos:
            rv = registry.by_hash(pos.content_hash)
            if rv is None:
                out["positions"][pos.id] = "rule version not in the registry: skipped"
                continue
            led = Ledger(db, rv, PAPER_MODE, PAPER_EXPERIMENT_ID)
            s7 = _s7_inputs(engine, db, rv, symbol, s7_by_template)
            expiry_d = dt.date.fromisoformat(pos.expiry)
            try:
                sessions = sessions_through(engine, symbol, expiry_d) if s7 is not None else []
            except Exception as exc:                        # readings only; the mark itself is unaffected
                log.warning("V1 paper mark: session list through %s unavailable: %s", pos.expiry, exc)
                sessions = []
            _wait_until(lambda: _snapshot_since(engine, symbol, g, pos.expiry), deadline, poll_s, sleep, clock)
            hi = _now() if live_clock else now          # include what arrived while waiting
            last = (db.query(ShadowMarkRow).filter(ShadowMarkRow.position_id == pos.id)
                    .order_by(ShadowMarkRow.ts_ist.desc()).first())
            since = dt.datetime.fromisoformat(last.ts_ist if last else pos.entry_ts_ist)
            with engine.connect() as c:
                snaps = c.execute(text("SELECT id, ts_ist FROM chain_snapshot WHERE symbol = :s AND status = 'ok' "
                                       "AND expiry = :e ORDER BY ts_ist, id"),
                                  {"s": symbol, "e": pos.expiry}).fetchall()
            legs = {l["role"]: (l["strike"], l["opt_type"]) for l in json.loads(pos.legs_json)["legs"]}
            done, seen = [], set()
            for sid, ts in snaps:
                t = _parse_ts(ts)
                if t is None or t <= since or t > hi or t in seen:
                    continue
                if special_session(t.astimezone(IST).date()) is not None:
                    continue                            # never marked on a special session, even on a later tick
                seen.add(t)
                mark = live_mark_from_snapshot(engine, sid, legs, expiry=pos.expiry, symbol=symbol)
                # S7: stress / touch readings at the mark (unavailable → "emergency check unavailable")
                mark = attach_forecast_readings(engine, mark, s7, snapshot_id=sid, legs=legs, expiry=expiry_d,
                                                sessions=sessions)
                dec = led.process_mark(pos, mark)
                done.append(dec.exit_reason or ("hold" if dec.complete else "incomplete"))
                if dec.exit_reason:
                    break
            if pos.status == "open" and now.date() >= dt.date.fromisoformat(pos.expiry):
                led.mark_unresolved(pos, f"reached expiry {pos.expiry} without a complete exit mark")
            out["positions"][pos.id] = {"rule_id": pos.rule_id, "marks": done, "status": pos.status,
                                        "exit_reason": pos.exit_reason}
            log.info("V1 paper mark %s position %d (%s): %d mark(s) %s → %s", now.strftime("%H:%M"), pos.id,
                     pos.rule_id, len(done), done[-3:], pos.status)
        db.commit()
        return out
    finally:
        db.close()


def _s7_inputs(engine, db: Session, rv, symbol: str, cache: dict):
    """The S7 readings builder (rules/gate_inputs.S7Inputs) for a rule version's
    template, built once per template per tick; None when it cannot be built
    (the marks then carry no readings, exactly as before S7)."""
    key = rv.template_hash
    if key not in cache:
        try:
            from backend.forecast import registry as FR
            from . import gate_inputs as GI
            models = (FR.StressTransitionModel(db, template=rv.template), FR.TouchProbabilityModel(db),
                      FR.ExpectedValueModel(db))
            cache[key] = GI.S7Inputs(engine, db, rv.template, models, symbol=symbol,
                                     rv=GI.RVContext(engine, db, symbol=symbol))
        except Exception as exc:                            # scheduler jobs never raise
            log.warning("V1 paper mark: S7 readings unavailable for %s v%d: %s", rv.rule_id, rv.version, exc)
            cache[key] = None
    return cache[key]


__all__ = ["run_paper_evaluation", "run_paper_marks", "decision_hm", "paper_rules", "paper_rule_version",
           "paper_equity",
           "PAPER_MODE", "WAIT_FOR_CAPTURE_S"]
