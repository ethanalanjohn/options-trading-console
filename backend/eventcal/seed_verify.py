"""
eventcal/seed_verify.py — Stage-5 seed-pipeline verification pass for the
gate's v1 tables (CALENDAR_EVENT_RISK_SPECIFICATION.md §7 Stage 5 "seed-pipeline
verification pass; cal_source seed-batch linkage"; CALENDAR_DATA_QUALITY.md §3).

event_calendar_v1 / event_schedule_doc_v1 are filled by rules.events.seed_tables
from backend/rules/definitions/event_calendar_seed.toml, which is the OUTPUT of
research/event_sources/build_seed.py run over saved official pages listed (with
their sha256) in research/event_sources/SOURCES.sha256.  seed_tables is
insert-only and SILENTLY SKIPS an existing key whose fields changed, so the DB
can drift from the seed without anything failing.  This pass checks the chain
end to end and REPORTS; it never fixes anything:

  1. sources   every SOURCES.sha256 entry that is on disk matches its sha256;
               the in-repo directories (nodue/, muhurat/, bls/direct/,
               fomc/direct/) hold exactly their listed files.  Entries of the
               large saved-page tree that is not kept in the repo are counted
               as `not_on_disk` (a limitation, not drift).
  2. rederive  the build stages whose sources ARE in the repo are re-run and
               must reproduce the committed seed's rows exactly: the
               NO-EVENT-DUE documents (nodue_docs.build) and the direct-capture
               stage (direct_caps.strip + build — build_seed.py --from-seed's
               code); the seed is also checked to be untouched writer output
               (seed_io render(load(seed)) == seed).  With `src_tree` (CLI
               --src-tree: the full saved-page tree) the WHOLE build_seed.py is
               re-run in a subprocess and its output compared line for line.
               Rows of stages whose sources are not on disk are `carried`:
               checked against the committed seed only.
  3. db        the seed rows, converted exactly as seed_tables converts them,
               are compared with the DB rows by the tables' unique keys
               (docs: doc_id; events: (event_type, event_date, doc_id)):
               rows only in the DB, rows only in the seed (not deployed),
               rows whose fields differ (gate-material fields — the ones
               EventCalendar.fingerprint() hashes — flagged), duplicate keys,
               and both calendar fingerprints.

Stamps (the ONLY writes; the v1 tables' triggers allow nothing else): every DB
row identical to the seed gets `last_verified` = the pass's instant, and
`seed_batch_id` = "seed:<event_calendar_seed.toml sha256[:16]>" if it has none
(write-once: the first seed batch the row was verified in).  Nothing is stamped
when the source/rederive checks found pipeline drift (the seed itself is then
suspect) or when the Stage-5 columns are absent (migration not applied).

Calendar provenance linkage (`cal_source`): experiment provenance records the
gate calendar's fingerprint (rules/experiment.py, "calendar sha256 <16 hex>").
Recording the seed batch there too would change an existing provenance field
(the cal_source string is stored verbatim in data_sources_json and
forecaster_versions_json of append-only experiment_run rows) and needs a change
to backend/rules/experiment.py — so it is NOT done.  The link runs the other way
instead: every pass records the DB's and the seed's fingerprints next to the
seed batch id, and batches_for_fingerprint() resolves an experiment's recorded
"calendar sha256" to the seed batch(es) that produced that exact calendar.

Weekly hook: eventcal.jobs.eventcal_verify_job runs this pass (result in its
job-run summary under "seed_verify"); the startup catch-up runs it standalone
when no result is younger than 7 days.  CLI: scripts/eventcal_seed_verify.py.
/api/calendar/health: `v1_seed` (+ drift/failure items in data_quality_warnings).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import importlib.util
import json
import logging
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Optional

from sqlalchemy import text

from backend.rules import events as EV

log = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "research" / "event_sources"
IN_REPO_DIRS = ("nodue/", "muhurat/", "bls/direct/", "fomc/direct/")
JOB_SEED_VERIFY = "eventcal_seed_verify"
SEED_VERIFY_EVERY_DAYS = 7
NOT_VERIFIED_AFTER_DAYS = 14
KEEP = 20                                                  # list items kept in a recorded summary

DOC_TABLE, EVENT_TABLE = "event_schedule_doc_v1", "event_calendar_v1"
DOC_FIELDS = ("doc_id", "event_type", "source_url", "published_at", "known_at_basis", "covers_from", "covers_to",
              "title")
EVENT_FIELDS = ("event_type", "event_date", "event_ts", "time_source", "known_at", "doc_id", "source_url",
                "confirm_url", "withdrawn_at", "withdrawn_url", "title")
# the fields EventCalendar.fingerprint() hashes (everything else is citation text)
DOC_GATE_FIELDS = frozenset({"doc_id", "event_type", "published_at", "covers_from", "covers_to"})
EVENT_GATE_FIELDS = frozenset({"event_type", "event_date", "event_ts", "known_at", "doc_id", "withdrawn_at"})
STAMP_COLUMNS = tuple(c for c, _ in EV.V1_STAMP_COLUMNS)
TRIGGERS = {DOC_TABLE: ("trg_esdv1_no_update", "trg_esdv1_no_delete"),
            EVENT_TABLE: ("trg_ecv1_no_update", "trg_ecv1_no_delete")}

_FP_RE = re.compile(r"calendar sha256 ([0-9a-f]{16})")


def _iso(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).isoformat(timespec="seconds")


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def seed_batch_id(seed_path: Path = EV.SEED_FILE) -> str:
    """The seed batch = one committed event_calendar_seed.toml (the same sha256
    the experiment's toml-fallback cal_source records)."""
    return f"seed:{EV.seed_file_sha256(seed_path)}"


# ── 1. SOURCES.sha256 ─────────────────────────────────────────────────────────

def read_manifest(src_dir: Path = SRC_DIR) -> dict[str, str]:
    out = {}
    for line in (Path(src_dir) / "SOURCES.sha256").read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#"):
            h, p = line.split("  ", 1)
            out[p] = h
    return out


def manifest_check(src_dir: Path = SRC_DIR) -> dict:
    src = Path(src_dir)
    man = read_manifest(src)
    on_disk, mismatched, missing_in_repo = [], [], []
    for p, h in sorted(man.items()):
        f = src / p
        if f.is_file():
            on_disk.append(p)
            if hashlib.sha256(f.read_bytes()).hexdigest() != h:
                mismatched.append(p)
        elif p.startswith(IN_REPO_DIRS):
            missing_in_repo.append(p)
    have = sorted(str(f.relative_to(src)) for d in IN_REPO_DIRS if (src / d).is_dir()
                  for f in (src / d).rglob("*") if f.is_file() and f.name != ".DS_Store")
    unlisted = [p for p in have if p not in man]
    return {"listed": len(man), "on_disk": len(on_disk), "matched": len(on_disk) - len(mismatched),
            "not_on_disk": len(man) - len(on_disk) - len(missing_in_repo),
            "mismatched": mismatched, "missing_in_repo": missing_in_repo, "unlisted": unlisted,
            "manifest_sha256": hashlib.sha256((src / "SOURCES.sha256").read_bytes()).hexdigest()[:16],
            "ok": not (mismatched or missing_in_repo or unlisted)}


# ── 2. re-derive the in-repo build stages ─────────────────────────────────────

def _research_module(name: str, src_dir: Path):
    spec = importlib.util.spec_from_file_location(f"_seed_verify_{name}", Path(src_dir) / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _stage(fn) -> dict:
    try:
        return fn()
    except SystemExit as exc:                              # the research scripts abort with SystemExit
        return {"ok": False, "error": f"build aborted: {exc}"}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def _diff_rows(built: list[dict], seeded: list[dict], key) -> dict:
    b = {key(r): r for r in built}
    s = {key(r): r for r in seeded}
    differ = sorted(str(k) for k in set(b) & set(s) if b[k] != s[k])
    return {"built": len(built), "seeded": len(seeded), "only_built": sorted(str(k) for k in set(b) - set(s)),
            "only_seeded": sorted(str(k) for k in set(s) - set(b)), "differ": differ,
            "ok": len(b) == len(built) and len(s) == len(seeded) and set(b) == set(s) and not differ}


def rederive(src_dir: Path = SRC_DIR, seed_path: Path = EV.SEED_FILE, src_tree: Optional[Path] = None) -> dict:
    src = Path(src_dir)
    io = _research_module("seed_io", src)
    g, docs, events = io.load(seed_path)
    stages: dict[str, dict] = {}
    stages["writer_roundtrip"] = _stage(lambda: {
        "ok": io.render(docs, events, g) == Path(seed_path).read_text(encoding="utf-8")})

    def nodue():
        nd = _research_module("nodue_docs", src)
        built = nd.build(str(src / "nodue"), log=lambda *a: None)
        seeded = [d for d in docs if str(d.get("title", "")).startswith("NO-EVENT-DUE")]
        return _diff_rows(built, seeded, key=lambda d: d["doc_id"])
    stages["nodue_docs"] = _stage(nodue)

    def direct():
        dc = _research_module("direct_caps", src)
        prior_d, prior_e = dc.strip(docs, events)
        bd, be = dc.build(str(src), prior_d, prior_e, log=lambda *a: None)
        sd = [d for d in docs if "_DIRECT_" in d["doc_id"]]
        se = [e for e in events if "_DIRECT_" in (e.get("doc_id") or "")]
        rd = _diff_rows(bd, sd, key=lambda d: d["doc_id"])
        re_ = _diff_rows(be, se, key=lambda e: (e["event_type"], e["event_date"], e.get("doc_id")))
        return {"docs": rd, "events": re_, "ok": rd["ok"] and re_["ok"] and bd == sd}
    stages["direct_caps"] = _stage(direct)

    if src_tree is not None:
        def full():
            with tempfile.TemporaryDirectory() as td:
                out = Path(td) / "seed.toml"
                r = subprocess.run([sys.executable, "-I", str(src / "build_seed.py"), str(src_tree), str(out)],
                                   capture_output=True, text=True, timeout=900)
                if r.returncode != 0:
                    return {"ok": False, "error": f"build_seed.py exit {r.returncode}: {r.stderr[-500:]}"}
                body = lambda s: [ln for ln in s.split("\n") if not ln.startswith("generated_at = ")]  # noqa: E731
                a, b = body(out.read_text(encoding="utf-8")), body(Path(seed_path).read_text(encoding="utf-8"))
                return {"ok": a == b, "lines_built": len(a), "lines_seed": len(b),
                        "first_difference": next((i for i, (x, y) in enumerate(zip(a, b)) if x != y),
                                                 None if len(a) == len(b) else min(len(a), len(b)))}
        stages["full_build"] = _stage(full)

    n_nd = sum(1 for d in docs if str(d.get("title", "")).startswith("NO-EVENT-DUE"))
    n_dd = sum(1 for d in docs if "_DIRECT_" in d["doc_id"])
    n_de = sum(1 for e in events if "_DIRECT_" in (e.get("doc_id") or ""))
    full_ok = stages.get("full_build", {}).get("ok", False)
    rederived = {"docs": len(docs) if full_ok else n_nd + n_dd, "events": len(events) if full_ok else n_de}
    return {"stages": stages, "ok": all(s.get("ok") for s in stages.values()),
            "rows": {"docs": len(docs), "events": len(events)}, "rederived_from_sources": rederived,
            "carried_from_seed": {k: {"docs": len(docs), "events": len(events)}[k] - v for k, v in rederived.items()},
            "full_tree": str(src_tree) if src_tree is not None else None}


# ── 3. seed vs DB ─────────────────────────────────────────────────────────────

def seed_rows(seed_path: Path = EV.SEED_FILE) -> tuple[list[dict], list[dict], dict]:
    """The rows seed_tables would insert for this seed (its exact conversion),
    plus the seed calendar's fingerprint."""
    tax = EV.load_taxonomy()
    docs, events = EV.load_seed(seed_path, taxonomy=tax)
    iso = lambda t: t.astimezone(EV.UTC).isoformat() if t is not None else None   # noqa: E731  (= seed_tables)
    d_rows = [{"doc_id": d.doc_id, "event_type": d.event_type, "source_url": d.source_url,
               "published_at": iso(d.published_at), "known_at_basis": d.known_at_basis,
               "covers_from": d.covers_from.isoformat() if d.covers_from else None,
               "covers_to": d.covers_to.isoformat() if d.covers_to else None, "title": d.title} for d in docs]
    e_rows = [{"event_type": e.event_type, "event_date": e.event_date.isoformat(), "event_ts": iso(e.event_ts),
               "time_source": e.time_source, "known_at": iso(e.known_at), "doc_id": e.doc_id,
               "source_url": e.source_url, "confirm_url": e.confirm_url, "withdrawn_at": iso(e.withdrawn_at),
               "withdrawn_url": e.withdrawn_url, "title": e.title} for e in events]
    return d_rows, e_rows, EV.EventCalendar(docs, events, tax).fingerprint()


def pit_state(conn) -> dict:
    """Stage-5 migration state of both v1 tables (read-only introspection)."""
    trg = {r[0] for r in conn.execute(text("SELECT name FROM sqlite_master WHERE type = 'trigger'"))}
    out = {}
    for t in (DOC_TABLE, EVENT_TABLE):
        cols = {r[1] for r in conn.execute(text(f'PRAGMA table_info("{t}")'))}
        out[t] = {"present": bool(cols), "stamp_columns": [c for c in STAMP_COLUMNS if c in cols],
                  "triggers": [x for x in TRIGGERS[t] if x in trg]}
        out[t]["hardened"] = bool(cols) and len(out[t]["stamp_columns"]) == len(STAMP_COLUMNS) \
            and len(out[t]["triggers"]) == len(TRIGGERS[t])
    return out


def _db_rows(conn, table: str, fields, stamps: bool) -> list[dict]:
    cols = ["id", *fields] + (list(STAMP_COLUMNS) if stamps else [])
    q = f"SELECT {', '.join(cols)} FROM {table} ORDER BY id"
    return [dict(zip(cols, r)) for r in conn.execute(text(q))]


def _compare(db_rows: list[dict], seed: list[dict], fields, key, gate_fields) -> dict:
    by_key: dict = {}
    dups = []
    for r in db_rows:
        k = key(r)
        if k in by_key:
            dups.append(k)
        by_key.setdefault(k, []).append(r)
    s_by = {key(r): r for r in seed}
    db_only = sorted((k for k in by_key if k not in s_by), key=str)
    seed_only = sorted((k for k in s_by if k not in by_key), key=str)
    differ, matched_ids = [], []
    for k, s in s_by.items():
        for r in by_key.get(k, []):
            fd = {f: [r[f], s[f]] for f in fields if r[f] != s[f]}
            if fd:
                differ.append({"key": list(k) if isinstance(k, tuple) else k, "fields": fd,
                               "gate_material": any(f in gate_fields for f in fd)})
            else:
                matched_ids.append(r["id"])
    return {"db": len(db_rows), "seed": len(seed), "matched": len(matched_ids),
            "db_only": [list(k) if isinstance(k, tuple) else k for k in db_only],
            "seed_only": [list(k) if isinstance(k, tuple) else k for k in seed_only],
            "differ": differ, "duplicate_keys": sorted({str(k) for k in dups}),
            "_matched_ids": matched_ids}


def compare_db(db, seed_path: Path = EV.SEED_FILE) -> dict:
    conn = db.connection()
    state = pit_state(conn)
    d_seed, e_seed, seed_fp = seed_rows(seed_path)
    if not (state[DOC_TABLE]["present"] and state[EVENT_TABLE]["present"]):
        return {"tables_present": False, "pit_state": state, "seed_fingerprint": seed_fp, "db_fingerprint": None,
                "docs": None, "events": None, "drift": False, "not_deployed": False,
                "gate_reads": "definitions seed (event_calendar_v1 absent)"}
    stamps = {t: len(state[t]["stamp_columns"]) == len(STAMP_COLUMNS) for t in (DOC_TABLE, EVENT_TABLE)}
    docs = _compare(_db_rows(conn, DOC_TABLE, DOC_FIELDS, stamps[DOC_TABLE]), d_seed, DOC_FIELDS,
                    lambda r: r["doc_id"], DOC_GATE_FIELDS)
    evs = _compare(_db_rows(conn, EVENT_TABLE, EVENT_FIELDS, stamps[EVENT_TABLE]), e_seed, EVENT_FIELDS,
                   lambda r: (r["event_type"], r["event_date"], r["doc_id"]), EVENT_GATE_FIELDS)
    db_fp = EV.calendar_from_db(db).fingerprint()
    drift = any(x["db_only"] or x["differ"] or x["duplicate_keys"] for x in (docs, evs))
    return {"tables_present": True, "pit_state": state, "seed_fingerprint": seed_fp, "db_fingerprint": db_fp,
            "fingerprints_equal": db_fp == seed_fp, "docs": docs, "events": evs, "drift": drift,
            "not_deployed": bool(docs["seed_only"] or evs["seed_only"]),
            "gate_reads": ("event_calendar_v1 table" if evs["db"] else
                           "definitions seed (event_calendar_v1 empty)")}


# ── stamps (the whitelisted UPDATE) ───────────────────────────────────────────

def _stamp_table(conn, table: str, ids: list[int], at: str, batch: str) -> dict:
    n_v = n_b = 0
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        ph = ", ".join(f":i{j}" for j in range(len(chunk)))
        p = {f"i{j}": v for j, v in enumerate(chunk)}
        n_v += conn.execute(text(f"UPDATE {table} SET last_verified = :t WHERE id IN ({ph}) AND "
                                 f"(last_verified IS NULL OR last_verified < :t)"), {**p, "t": at}).rowcount
        n_b += conn.execute(text(f"UPDATE {table} SET seed_batch_id = :b WHERE id IN ({ph}) AND "
                                 f"seed_batch_id IS NULL"), {**p, "b": batch}).rowcount
    return {"last_verified": n_v, "seed_batch_id": n_b}


def stamp(db, cmp: dict, pipeline_ok: bool, at: dt.datetime, batch: str) -> dict:
    if not cmp.get("tables_present"):
        return {"stamped": False, "reason": "v1 tables absent"}
    if not pipeline_ok:
        return {"stamped": False, "reason": "pipeline drift: the seed does not reproduce from its sources"}
    st = cmp["pit_state"]
    if not (st[DOC_TABLE]["hardened"] and st[EVENT_TABLE]["hardened"]):
        return {"stamped": False, "reason": "Stage-5 migration not applied (rules.events.ensure_v1_pit_hardening)"}
    conn = db.connection()
    out = {"stamped": True, "at": _iso(at), "seed_batch_id": batch,
           DOC_TABLE: _stamp_table(conn, DOC_TABLE, cmp["docs"]["_matched_ids"], _iso(at), batch),
           EVENT_TABLE: _stamp_table(conn, EVENT_TABLE, cmp["events"]["_matched_ids"], _iso(at), batch)}
    db.flush()
    return out


# ── the pass ──────────────────────────────────────────────────────────────────

def verify(db, *, now: Optional[dt.datetime] = None, do_stamp: bool = True, src_dir: Path = SRC_DIR,
           seed_path: Path = EV.SEED_FILE, src_tree: Optional[Path] = None) -> dict:
    """The full pass (sources, rederive, db compare, stamps).  Does NOT commit
    and does not catch — callers decide (seed_verify_step catches)."""
    at = now or _now()
    man = manifest_check(src_dir)
    red = rederive(src_dir, seed_path, src_tree)
    cmp = compare_db(db, seed_path)
    pipeline_ok = man["ok"] and red["ok"]
    batch = seed_batch_id(seed_path)
    st = stamp(db, cmp, pipeline_ok, at, batch) if do_stamp else {"stamped": False, "reason": "read-only run"}
    drift = cmp["drift"] or not pipeline_ok
    return {"at": _iso(at), "seed_batch_id": batch, "outcome": "partial" if drift or cmp["not_deployed"] else "ok",
            "pipeline_ok": pipeline_ok, "sources": man, "rederive": red, "db": cmp, "stamps": st}


def _clip(x):
    return x[:KEEP] if isinstance(x, list) else x


def compact(res: dict) -> dict:
    """The recorded / health form: counts and the first KEEP items of each list."""
    if res.get("outcome") == "failed":
        return {k: res[k] for k in ("at", "outcome", "error") if k in res}
    cmp = res["db"]
    side = lambda x: None if x is None else {                                   # noqa: E731
        "db": x["db"], "seed": x["seed"], "matched": x["matched"], "n_db_only": len(x["db_only"]),
        "n_seed_only": len(x["seed_only"]), "n_differ": len(x["differ"]),
        "n_gate_material": sum(1 for d in x["differ"] if d["gate_material"]),
        "n_duplicate_keys": len(x["duplicate_keys"]), "db_only": _clip(x["db_only"]),
        "seed_only": _clip(x["seed_only"]), "differ": _clip(x["differ"]), "duplicate_keys": _clip(x["duplicate_keys"])}
    man = res["sources"]
    red = res["rederive"]
    return {"at": res["at"], "outcome": res["outcome"], "seed_batch_id": res["seed_batch_id"],
            "pipeline_ok": res["pipeline_ok"],
            "sources": {**{k: man[k] for k in ("listed", "on_disk", "matched", "not_on_disk", "manifest_sha256",
                                               "ok")},
                        "mismatched": _clip(man["mismatched"]), "missing_in_repo": _clip(man["missing_in_repo"]),
                        "unlisted": _clip(man["unlisted"])},
            "rederive": {"ok": red["ok"], "stages": {k: {"ok": v.get("ok"), **({"error": v["error"]} if "error" in v
                                                                                 else {})}
                                                     for k, v in red["stages"].items()},
                         "rederived_from_sources": red["rederived_from_sources"],
                         "carried_from_seed": red["carried_from_seed"]},
            "db": {"tables_present": cmp["tables_present"], "gate_reads": cmp["gate_reads"],
                   "drift": cmp["drift"], "not_deployed": cmp["not_deployed"],
                   "fingerprints_equal": cmp.get("fingerprints_equal"),
                   "db_fingerprint": cmp["db_fingerprint"], "seed_fingerprint": cmp["seed_fingerprint"],
                   "docs": side(cmp["docs"]), "events": side(cmp["events"]),
                   "pit_hardened": all(v["hardened"] for v in cmp["pit_state"].values())},
            "stamps": res["stamps"]}


def log_result(res: dict, prefix: str = JOB_SEED_VERIFY) -> None:
    if res.get("outcome") == "failed":
        log.error("%s: FAILED %s", prefix, res.get("error"))
        return
    c = compact(res)
    d, e = c["db"]["docs"], c["db"]["events"]
    if not c["pipeline_ok"]:
        log.error("%s: PIPELINE DRIFT — sources ok=%s, rederive %s; nothing stamped", prefix, c["sources"]["ok"],
                  {k: v["ok"] for k, v in c["rederive"]["stages"].items()})
    if c["db"]["drift"]:
        log.error("%s: v1 DB DRIFT vs the seed — docs db_only %s differ %s dup %s; events db_only %s differ %s "
                  "(gate-material %s) dup %s; never auto-fixed", prefix, d["n_db_only"], d["n_differ"],
                  d["n_duplicate_keys"], e["n_db_only"], e["n_differ"], e["n_gate_material"], e["n_duplicate_keys"])
    if c["db"]["not_deployed"]:
        log.warning("%s: %d seed doc(s) / %d seed event(s) not in the DB (seed_tables not run since the seed "
                    "changed)", prefix, d["n_seed_only"], e["n_seed_only"])
    if c["outcome"] == "ok":
        log.info("%s: ok — %d docs / %d events identical to seed batch %s (calendar %s); stamps %s", prefix,
                 d["matched"] if d else 0, e["matched"] if e else 0, c["seed_batch_id"],
                 (c["db"]["db_fingerprint"] or {}).get("sha256"), c["stamps"])


def seed_verify_step(db, *, now: Optional[dt.datetime] = None, do_stamp: bool = True, **kw) -> dict:
    """verify() + commit of the stamps, logged; NEVER raises (the result is
    {"outcome": "failed", "error"} instead, the session rolled back)."""
    at = now or _now()
    try:
        res = verify(db, now=at, do_stamp=do_stamp, **kw)
        db.commit()
    except Exception as exc:
        try:
            db.rollback()
        except Exception:
            pass
        res = {"at": _iso(at), "outcome": "failed", "error": f"{type(exc).__name__}: {exc}"}
    log_result(res)
    return res


# ── history (eventcal_job_run_v2) / due / health / linkage ────────────────────

def _runs(db, limit: int = 50) -> list[tuple[str, dict, object]]:
    """(started_at, seed-verify result, run row) newest first, from both the
    weekly eventcal_verify runs (summary["seed_verify"]) and standalone
    eventcal_seed_verify runs."""
    from sqlalchemy import select
    from .models import EventcalJobRunV2
    rows = db.execute(select(EventcalJobRunV2).where(EventcalJobRunV2.job.in_(("eventcal_verify", JOB_SEED_VERIFY)))
                      .order_by(EventcalJobRunV2.id.desc()).limit(limit)).scalars()
    out = []
    for r in rows:
        try:
            s = json.loads(r.summary or "{}")
        except ValueError:
            continue
        res = s.get("seed_verify") if r.job == "eventcal_verify" else s
        if isinstance(res, dict) and res.get("outcome"):
            out.append((r.started_at, res, r))
    return out


def latest(db) -> Optional[dict]:
    rs = _runs(db)
    if not rs:
        return None
    started, res, row = rs[0]
    return {**res, "job": row.job, "trigger": row.trigger, "recorded_at": row.finished_at}


def seed_verify_due(db, now: dt.datetime) -> tuple[bool, str]:
    rs = _runs(db)
    if not rs:
        return True, "no seed verification on record"
    t = dt.datetime.fromisoformat(rs[0][0])
    t = t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)
    if now - t >= dt.timedelta(days=SEED_VERIFY_EVERY_DAYS):
        return True, f"last seed verification {rs[0][0]} is {(now - t).days} day(s) old"
    if rs[0][1].get("outcome") == "failed" and t.astimezone(EV.IST).date() < now.astimezone(EV.IST).date():
        return True, f"last seed verification {rs[0][0]} failed; retrying once today"
    return False, f"last seed verification {rs[0][0]} ({rs[0][1].get('outcome')}) is within " \
                  f"{SEED_VERIFY_EVERY_DAYS} days"


def batches_for_fingerprint(db, fingerprint: str) -> list[dict]:
    """cal_source linkage: the seed batch(es) whose verified calendar has this
    16-hex fingerprint (an experiment's recorded "calendar sha256 …"; a full
    cal_source string is accepted too).  Newest first."""
    m = _FP_RE.search(fingerprint)
    fp = m.group(1) if m else fingerprint.strip()
    out, seen = [], set()
    for started, res, row in _runs(db, limit=1000):
        d = res.get("db") or {}
        for side in ("db_fingerprint", "seed_fingerprint"):
            f = d.get(side) or {}
            if f.get("sha256") == fp and (res.get("seed_batch_id"), side) not in seen:
                seen.add((res.get("seed_batch_id"), side))
                out.append({"seed_batch_id": res.get("seed_batch_id"), "matched": side, "verified_at": res.get("at"),
                            "outcome": res.get("outcome"), "fingerprint": f})
    return out


def health(db, now: Optional[dt.datetime] = None) -> tuple[dict, list[dict], list[dict]]:
    """(v1_seed info, v1_seed warnings, the subset that also goes into
    data_quality_warnings) for /api/calendar/health.  Read-only; never part of
    feed_health / C_health / gate 13."""
    now = now or _now()
    state = pit_state(db.connection())
    last = latest(db)
    warns: list[dict] = []
    present = all(v["present"] for v in state.values())
    if present and not all(v["hardened"] for v in state.values()):
        warns.append({"warning": "V1_PIT_MIGRATION_MISSING", "component": "event_calendar_v1",
                      "pit_state": state, "message": "the Stage-5 stamp columns / append-only triggers are missing "
                      "on the v1 gate tables: restart the app (create_all_tables runs "
                      "rules.events.ensure_v1_pit_hardening)"})
    if last is None:
        warns.append({"warning": "V1_SEED_NOT_VERIFIED", "component": "event_calendar_v1",
                      "message": "no seed-pipeline verification on record (runs with the weekly eventcal_verify; "
                                 "by hand: python -m scripts.eventcal_seed_verify)"})
    else:
        t = dt.datetime.fromisoformat(last["at"])
        if now - t >= dt.timedelta(days=NOT_VERIFIED_AFTER_DAYS):
            warns.append({"warning": "V1_SEED_NOT_VERIFIED", "component": "event_calendar_v1",
                          "verified_at": last["at"],
                          "message": f"the latest seed-pipeline verification ({last['at']}) is older than "
                                     f"{NOT_VERIFIED_AFTER_DAYS} days"})
        if last["outcome"] == "failed":
            warns.append({"warning": "V1_SEED_VERIFY_FAILED", "component": "event_calendar_v1",
                          "verified_at": last["at"],
                          "message": f"the latest seed-pipeline verification ({last['at']}) failed: {last.get('error')}"})
        else:
            if not last.get("pipeline_ok", True):
                s = last.get("sources") or {}
                warns.append({"warning": "V1_SEED_PIPELINE_DRIFT", "component": "research/event_sources",
                              "verified_at": last["at"], "sources_ok": s.get("ok"),
                              "mismatched": s.get("mismatched"), "missing_in_repo": s.get("missing_in_repo"),
                              "unlisted": s.get("unlisted"),
                              "stages": (last.get("rederive") or {}).get("stages"),
                              "message": "the committed seed does not reproduce from its SOURCES.sha256-listed files "
                                         "(nothing stamped; never auto-fixed)"})
            d = last.get("db") or {}
            if d.get("drift"):
                n = {k: {x: (d.get(k) or {}).get(x) for x in ("n_db_only", "n_differ", "n_gate_material",
                                                                "n_duplicate_keys")} for k in ("docs", "events")}
                warns.append({"warning": "V1_SEED_DRIFT", "component": "event_calendar_v1",
                              "verified_at": last["at"], "counts": n,
                              "gate_material": bool(n["docs"]["n_gate_material"] or n["events"]["n_gate_material"]
                                                    or n["docs"]["n_db_only"] or n["events"]["n_db_only"]),
                              "fingerprints_equal": d.get("fingerprints_equal"),
                              "db_only": {k: (d.get(k) or {}).get("db_only") for k in ("docs", "events")},
                              "differ": {k: (d.get(k) or {}).get("differ") for k in ("docs", "events")},
                              "message": "the v1 gate tables differ from the seed build output (rows only in the DB, "
                                         "or fields seed_tables silently skipped); never auto-fixed — correct by "
                                         "withdrawal + new row through the seed"})
            if d.get("not_deployed"):
                warns.append({"warning": "V1_SEED_NOT_DEPLOYED", "component": "event_calendar_v1",
                              "verified_at": last["at"],
                              "seed_only": {k: (d.get(k) or {}).get("seed_only") for k in ("docs", "events")},
                              "message": "seed rows missing from the v1 tables: the gate reads an older calendar "
                                         "than the committed seed (run rules.events.seed_tables)"})
    info = {"state": ("NOT_VERIFIED" if last is None else
                      "FAILED" if last["outcome"] == "failed" else
                      "DRIFT" if any(w["warning"] in ("V1_SEED_DRIFT", "V1_SEED_PIPELINE_DRIFT") for w in warns) else
                      "NOT_DEPLOYED" if any(w["warning"] == "V1_SEED_NOT_DEPLOYED" for w in warns) else "OK"),
            "pit_state": state, "seed_batch_id": seed_batch_id(), "last": last, "warnings": warns,
            "note": "seed-pipeline verification of event_calendar_v1 / event_schedule_doc_v1 (weekly with "
                    "eventcal_verify); reports only, never auto-fixes; stamps last_verified / seed_batch_id"}
    dq = [w for w in warns if w["warning"] != "V1_SEED_NOT_VERIFIED"]
    return info, warns, dq


__all__ = ["JOB_SEED_VERIFY", "SRC_DIR", "seed_batch_id", "read_manifest", "manifest_check", "rederive",
           "seed_rows", "pit_state", "compare_db", "stamp", "verify", "compact", "seed_verify_step", "latest",
           "seed_verify_due", "batches_for_fingerprint", "health", "log_result"]
