"""
eventcal/admin.py — Part 13 ADMINISTRATION for the CALENDAR & EVENT RISK page.

Local-only: the server binds to 127.0.0.1 (run.sh) and there is no
authentication system; the admin routes additionally refuse any non-loopback
client.  Nothing here deletes or edits data in place:

  * source list   — every registered source with its feed health (state,
                    last fetch, last success, cadence), the effective
                    enabled switch and its origin, the feeds the scheduler
                    runs for it, the last per-source verification run and the
                    last toggle (sources_admin).
  * enable/disable — CONFIG-BACKED: the toggle rewrites the one
                    `disabled_sources = [...]` line of config.toml's
                    [eventcal] section (atomically, re-parsed before it
                    replaces the file) and appends an eventcal_admin_audit_v2
                    row (user action, timestamp, previous value, new value,
                    reason).  A disabled source shows DISABLED and is not
                    fetched by the scheduler; its rows stay untouched.
  * verify one source — eventcal/jobs.eventcal_verify_source_job queued on the
                    app's scheduler (its thread pool — never the API's event
                    loop); an audit row records who asked and why.
  * manual entries — POST /api/calendar/manual through sources/manual.py (a
                    revision each: create / correct / confirm / cancel).  A
                    correction of an official source's event is flagged
                    (`overrides_official`) and shown beside the official value
                    (manual_vs_official); the next official fetch is applied
                    as usual and any disagreement is a provider conflict
                    (CALENDAR_DATA_QUALITY.md §4 precedence: tier-1 official
                    data is never silently replaced, the human resolves).
  * conflicts     — every open provider conflict with BOTH sides' asserting
                    revisions side by side (conflicts_admin).
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import re
import tempfile
import threading
import tomllib
from pathlib import Path
from typing import Callable, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import service, store
from .models import EventcalAdminAuditV2, EventcalJobRunV2, EventRevisionV2, EventSourceV2

log = logging.getLogger(__name__)
UTC = dt.timezone.utc

LOCAL_ONLY_NOTE = ("Local-only administration: the server binds to 127.0.0.1 and has no login or user accounts; "
                   "these routes refuse any non-loopback client. The operator name you type is recorded on every "
                   "action but is not authenticated.")
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", "testclient"})

CONFIG_PATH: Optional[Path] = None          # tests point this at a copy; None = settings._find_config()
_CONFIG_LOCK = threading.Lock()


class AdminError(ValueError):
    pass


class DecisionWindowBusy(RuntimeError):
    """A per-source verify requested inside the decision window (route: 409)."""

    def __init__(self, until: dt.datetime):
        self.until = until
        super().__init__(f"inside the paper decision window: verify refused; retry from "
                         f"{until.strftime('%Y-%m-%d %H:%M')} IST ({until.isoformat()})")


def _now() -> dt.datetime:
    return dt.datetime.now(UTC)


def _iso(t: dt.datetime) -> str:
    return t.astimezone(UTC).isoformat(timespec="seconds")


def operator(entered_by: str) -> str:
    name = (entered_by or "").strip()
    if not name:
        raise AdminError("entered_by (operator identity) is required")
    return (name if name.startswith("manual:") else f"manual:{name}")[:60]


def _need_reason(reason: str) -> str:
    r = (reason or "").strip()
    if not r:
        raise AdminError("a reason is required on every admin action (audit trail)")
    return r


def audit(db: Session, *, action: str, target: str, entered_by: str, previous, new, reason: str,
          now: Optional[dt.datetime] = None) -> EventcalAdminAuditV2:
    row = EventcalAdminAuditV2(recorded_at=_iso(now or _now()), action=action, target=target,
                               entered_by=operator(entered_by),
                               previous_value=None if previous is None else json.dumps(previous, sort_keys=True),
                               new_value=None if new is None else json.dumps(new, sort_keys=True),
                               reason=_need_reason(reason))
    db.add(row)
    db.flush()
    return row


def audit_row(r: EventcalAdminAuditV2) -> dict:
    def _j(x):
        if x is None:
            return None
        try:
            return json.loads(x)
        except ValueError:
            return x
    return {"id": r.id, "recorded_at": r.recorded_at, "action": r.action, "target": r.target,
            "entered_by": r.entered_by, "previous_value": _j(r.previous_value), "new_value": _j(r.new_value),
            "reason": r.reason}


# ── config-backed enable / disable ────────────────────────────────────────────

def config_path() -> Path:
    if CONFIG_PATH is not None:
        return Path(CONFIG_PATH)
    from backend.settings import _find_config
    return _find_config()


_SECTION_RE = re.compile(r"^\s*\[\s*eventcal\s*\]\s*(#.*)?$")
_ANY_SECTION_RE = re.compile(r"^\s*\[")
_KEY_RE = re.compile(r"^\s*disabled_sources\s*=")


def _render_list(ids) -> str:
    return "disabled_sources = [" + ", ".join(json.dumps(i) for i in ids) + "]"


def rewrite_disabled_sources(text: str, ids: list[str]) -> str:
    """config.toml text with ONLY [eventcal] disabled_sources replaced (or
    added: the key into an existing [eventcal] section, else a new section
    at the end).  Every other byte is kept.  A multi-line array value is not
    supported (refused) — the toggle writes the single-line form."""
    lines = text.splitlines(keepends=True)
    new_line = _render_list(ids) + "\n"
    sec = next((i for i, ln in enumerate(lines) if _SECTION_RE.match(ln)), None)
    if sec is None:
        tail = "" if text.endswith("\n") or not text else "\n"
        return text + tail + "\n[eventcal]\n" + new_line
    end = next((i for i in range(sec + 1, len(lines)) if _ANY_SECTION_RE.match(lines[i])), len(lines))
    for i in range(sec + 1, end):
        if _KEY_RE.match(lines[i]):
            if "[" in lines[i] and "]" not in lines[i]:
                raise AdminError("config.toml [eventcal] disabled_sources spans several lines: edit it by hand "
                                 "(the toggle writes a single-line list)")
            lines[i] = new_line
            return "".join(lines)
    lines.insert(sec + 1, new_line)
    return "".join(lines)


def write_disabled_sources(ids: list[str]) -> Path:
    """Atomically rewrite config.toml's disabled_sources and reload settings.
    The new text is parsed (tomllib) and checked before it replaces the file."""
    path = config_path()
    ids = sorted(dict.fromkeys(i for i in ids if i))
    with _CONFIG_LOCK:
        old = path.read_text()
        new = rewrite_disabled_sources(old, ids)
        parsed = tomllib.loads(new)
        got = ((parsed.get("eventcal") or {}).get("disabled_sources"))
        if sorted(got or []) != ids:
            raise AdminError(f"config.toml rewrite check failed: parsed {got!r}, expected {ids!r}")
        if tomllib.loads(old).keys() - parsed.keys():
            raise AdminError("config.toml rewrite check failed: a section disappeared")
        fd, tmp = tempfile.mkstemp(prefix=".config.", suffix=".toml", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w") as f:
                f.write(new)
            os.replace(tmp, path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    reload_settings()
    return path


def reload_settings() -> None:
    from backend.settings import get_settings
    get_settings.cache_clear()


def set_source_enabled(db: Session, source_id: str, enabled: bool, *, entered_by: str, reason: str,
                       now: Optional[dt.datetime] = None) -> dict:
    """The admin toggle.  Writes config.toml (never the DB's source rows, never
    any data) and one audit row.  No change -> no write, no audit row."""
    who = operator(entered_by)
    why = _need_reason(reason)
    src = db.execute(select(EventSourceV2).where(EventSourceV2.source_id == source_id)).scalar_one_or_none()
    if src is None:
        raise LookupError(f"unknown source {source_id!r} (not in event_source_v2)")
    disabled = sorted(service.config_disabled_sources())
    was_enabled = source_id not in disabled
    if bool(enabled) == was_enabled:
        return {"source_id": source_id, "changed": False, "enabled": was_enabled,
                "register_enabled": bool(src.enabled), "audit": None}
    new_list = [s for s in disabled if s != source_id] if enabled else disabled + [source_id]
    row = audit(db, action="source_enable" if enabled else "source_disable", target=source_id, entered_by=who,
                previous={"enabled": was_enabled, "disabled_sources": disabled},
                new={"enabled": bool(enabled), "disabled_sources": sorted(new_list)}, reason=why, now=now)
    path = write_disabled_sources(new_list)               # config first: a failed write leaves no audit row
    try:
        db.commit()
    except Exception:
        db.rollback()
        write_disabled_sources(disabled)                  # undo the config change: never an unaudited switch
        raise
    log.warning("eventcal admin: source %s %s by %s (%s) — config %s", source_id,
                "ENABLED" if enabled else "DISABLED", who, why, path)
    return {"source_id": source_id, "changed": True, "enabled": bool(enabled),
            "register_enabled": bool(src.enabled), "config_path": str(path), "audit": audit_row(row)}


# ── per-source verification trigger ───────────────────────────────────────────

def _default_queue(fn: Callable[[], dict], job_id: str) -> str:
    """Run `fn` in the app scheduler's thread pool (never on the API's event
    loop); without a running scheduler, in a daemon thread."""
    try:
        from backend import main as _main
        sch = getattr(_main, "_scheduler", None)
    except Exception:                                      # pragma: no cover
        sch = None
    if sch is not None and getattr(sch, "running", False):
        sch.add_job(fn, id=job_id, replace_existing=True, coalesce=True, max_instances=1, misfire_grace_time=None)
        return "scheduler"
    threading.Thread(target=fn, name=job_id, daemon=True).start()
    return "thread"


QUEUE: Callable[[Callable[[], dict], str], str] = _default_queue


def queue_verify_source(db: Session, source_id: str, *, entered_by: str, reason: str,
                        now: Optional[dt.datetime] = None) -> dict:
    from . import ingest_run as IR
    from . import jobs
    who = operator(entered_by)
    why = _need_reason(reason)
    if db.execute(select(EventSourceV2).where(EventSourceV2.source_id == source_id)).scalar_one_or_none() is None:
        raise LookupError(f"unknown source {source_id!r} (not in event_source_v2)")
    feeds = [f.label for f in IR.FEEDS if f.source_id == source_id]
    if not feeds and source_id in IR.DETECTION_SOURCE_IDS:
        raise AdminError(f"{source_id} is a detection channel (no calendar events): nothing to verify; "
                         f"re-poll it with `python -m scripts.eventcal_ingest --db <db> --source {source_id}`")
    if not feeds:
        raise AdminError(f"{source_id} has no automated feed (a manual source): nothing to verify")
    if source_id in service.config_disabled_sources():
        raise AdminError(f"{source_id} is disabled: enable it before verifying")
    # the 15:00 decision capture owns the DB inside its window: refuse there
    # (409); outside it, the queued run carries the same guard as the cron
    # jobs (a run that only starts, or gets the eventcal lock, inside the
    # window is deferred to its end)
    from backend import main as _main
    bounds = _main._decision_quiet_bounds(_main.get_settings())
    until = _main._decision_window_until(now.astimezone(_main.IST) if now else _main._now_ist(), bounds)
    if until is not None:
        raise DecisionWindowBusy(until)
    row = audit(db, action="source_verify", target=source_id, entered_by=who, previous=None,
                new={"feeds": feeds, "job": jobs.JOB_VERIFY_SOURCE}, reason=why, now=now)
    db.commit()
    job_id = f"{jobs.JOB_VERIFY_SOURCE}_{source_id}"
    where = QUEUE(_main._decision_quiet(
        job_id, lambda: jobs.eventcal_verify_source_job(source_id, trigger="manual", entered_by=who), bounds), job_id)
    log.info("eventcal admin: verify of %s queued (%s) by %s (%s)", source_id, where, who, why)
    return {"source_id": source_id, "queued": True, "runs_in": where, "job_id": job_id, "feeds": feeds,
            "audit": audit_row(row),
            "result": "see GET /api/calendar/admin/sources (last_verify_run) or /api/calendar/health"}


# ── read models ───────────────────────────────────────────────────────────────

def _last_verify_runs(db: Session) -> dict:
    out: dict = {}
    from . import jobs
    for r in db.execute(select(EventcalJobRunV2).where(EventcalJobRunV2.job == jobs.JOB_VERIFY_SOURCE)
                        .order_by(EventcalJobRunV2.id.desc()).limit(500)).scalars():
        try:
            sid = json.loads(r.summary).get("source_id")
        except (ValueError, AttributeError):
            sid = None
        if sid and sid not in out:
            out[sid] = {"started_at": r.started_at, "finished_at": r.finished_at, "outcome": r.outcome,
                        "trigger": r.trigger}
    return out


def _last_audits(db: Session) -> dict:
    out: dict = {}
    for r in db.execute(select(EventcalAdminAuditV2).order_by(EventcalAdminAuditV2.id.desc()).limit(1000)).scalars():
        out.setdefault(r.target, {}).setdefault(r.action, audit_row(r))
    return out


def sources_admin(db: Session, now: Optional[dt.datetime] = None) -> dict:
    from . import ingest_run as IR
    h = service.feed_health(db, now=now)
    cfg_off = service.config_disabled_sources()
    feeds: dict = {}
    for f in IR.FEEDS:
        feeds.setdefault(f.source_id, []).append(f.label)
    runs = _last_verify_runs(db)
    audits = _last_audits(db)
    reg = {s.source_id: s for s in db.execute(select(EventSourceV2)).scalars()}
    rows = []
    for s in h["sources"]:
        sid = s["source_id"]
        r = reg.get(sid)
        a = audits.get(sid, {})
        rows.append({**s,
                     "register_enabled": bool(r.enabled) if r is not None else None,
                     "config_disabled": sid in cfg_off,
                     "enabled_origin": ("config.toml [eventcal] disabled_sources" if sid in cfg_off else
                                        "event_source_v2.enabled" if r is not None and not r.enabled else "default"),
                     "url": r.url if r is not None else None,
                     "access_policy": r.access_policy if r is not None else None,
                     "feeds": feeds.get(sid, []),
                     "verifiable": bool(feeds.get(sid)) and sid not in cfg_off,
                     "manual": (s.get("feed_type") == "manual") or store.is_manual_source(sid),
                     "last_verify_run": runs.get(sid),
                     "last_toggle": a.get("source_disable") if (a.get("source_disable") or {}).get("id", 0) >
                                    (a.get("source_enable") or {}).get("id", 0) else a.get("source_enable"),
                     "last_verify_request": a.get("source_verify")})
    return {"generated_at_utc": h["generated_at_utc"], "local_only": True, "note": LOCAL_ONLY_NOTE,
            "disabled_sources": sorted(cfg_off), "config_path": str(config_path()),
            "toggle_semantics": ("enable/disable writes config.toml [eventcal] disabled_sources and an audit row; "
                                 "it never deletes or edits data. A disabled source shows DISABLED and is not "
                                 "fetched by the scheduler."),
            "sources": rows, "scheduler": h.get("scheduler")}


def manual_vs_official(db: Session, head) -> Optional[dict]:
    """For a head whose latest assertion is a MANUAL one over an event an
    official source asserted: both values side by side (the official one is
    never lost — it stays in the revision chain and is shown here)."""
    if head is None or not store.is_manual_source(head.source_id):
        return None
    off = store.latest_official_revision(db, head.event_uid)
    if off is None:
        return None
    last_manual = db.execute(select(EventRevisionV2).where(EventRevisionV2.event_uid == head.event_uid)
                             .order_by(EventRevisionV2.revision_seq.desc())).scalars().first()

    def vals(x) -> dict:
        return {"event_date": x.event_date, "status": x.status, "title": x.title,
                "event_ts": service.render_times(x.event_ts_utc, x.origin_tz),
                "decision_ts": service.render_times(x.decision_ts_utc, x.origin_tz),
                "meeting_start": x.meeting_start, "meeting_end": x.meeting_end,
                "source_id": x.source_id, "source_url": x.source_url}
    differs = [f for f in store.OVERRIDE_FIELDS if getattr(off, f) != getattr(head, f)]
    return {"flag": "MANUAL_OVERRIDE_OF_OFFICIAL", "differs": differs,
            "manual": {**vals(head), "revision_seq": head.revision_seq,
                       "entered_by": last_manual.entered_by if last_manual else None,
                       "recorded_at": last_manual.recorded_at if last_manual else None},
            "official": {**vals(off), "revision_seq": off.revision_seq, "entered_by": off.entered_by,
                         "recorded_at": off.recorded_at},
            "precedence": ("the manual value is the current head; the official value is kept and shown. The next "
                           "official fetch is applied as usual — a disagreement then opens a provider conflict for "
                           "review (CALENDAR_DATA_QUALITY.md §4); a later manual entry with basis resolves it.")}


def _side_detail(db: Session, side: Optional[dict]) -> Optional[dict]:
    if not side:
        return side
    uid, sid = side.get("event_uid"), side.get("source_id")
    rev = db.execute(select(EventRevisionV2).where(EventRevisionV2.event_uid == uid,
                                                   EventRevisionV2.source_id == sid)
                     .order_by(EventRevisionV2.revision_seq.desc())).scalars().first()
    head = store.get_head(db, uid) if uid else None
    src = db.execute(select(EventSourceV2).where(EventSourceV2.source_id == sid)).scalar_one_or_none() if sid else None
    out = dict(side)
    out["tier"] = src.tier if src is not None else None
    out["manual"] = store.is_manual_source(sid)
    out["head_title"] = head.title if head is not None else None
    if rev is not None:
        out.update({"revision_seq": rev.revision_seq, "recorded_at": rev.recorded_at, "entered_by": rev.entered_by,
                    "title": rev.title, "source_url": rev.source_url,
                    "event_ts": service.render_times(rev.event_ts_utc, rev.origin_tz),
                    "decision_ts": service.render_times(rev.decision_ts_utc, rev.origin_tz),
                    "change_kind": rev.change_kind})
    return out


def conflicts_admin(db: Session) -> dict:
    from .conflicts import health_open_conflicts
    rows = []
    for c in health_open_conflicts(db):
        rows.append({**c, "a": _side_detail(db, c.get("a")), "b": _side_detail(db, c.get("b"))})
    return {"count": len(rows), "conflicts": rows,
            "resolution": ("conflicts are never closed by time: a source re-fetch or a manual entry with basis that "
                           "re-confirms one side closes it at the next verify (CALENDAR_DATA_QUALITY.md §4)")}


def audit_log(db: Session, limit: int = 100) -> list[dict]:
    return [audit_row(r) for r in db.execute(select(EventcalAdminAuditV2).order_by(EventcalAdminAuditV2.id.desc())
                                             .limit(max(1, min(int(limit), 1000)))).scalars()]


__all__ = ["LOCAL_ONLY_NOTE", "LOOPBACK_HOSTS", "AdminError", "set_source_enabled", "queue_verify_source",
           "sources_admin", "conflicts_admin", "manual_vs_official", "audit_log", "rewrite_disabled_sources",
           "write_disabled_sources", "config_path", "QUEUE"]
