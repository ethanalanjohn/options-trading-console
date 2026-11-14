# CALENDAR DATA QUALITY & POINT-IN-TIME LIFECYCLE (Stage 1)

Status (2026-11-15): Stages 1-7 live; calibration measured - SER/SV/COMPOSITE PROVISIONAL (failed pre-registered criteria), CC VALIDATED (definitional).

Original status: DESIGN, 2026-11-13. Governs `event_v2` / `event_revision_v2` /
`event_source_v2` / `event_fetch_log_v2` (DDL in `CALENDAR_EVENT_RISK_SPECIFICATION.md`
§6) and the hardening of the existing `event_calendar_v1` / `event_schedule_doc_v1`.

Prime directive, restated from the product spec and enforced mechanically throughout:
**missing data can never render a green/LOW state.** Absence of information is a
distinct, visible condition (UNKNOWN / RISK ASSESSMENT INCOMPLETE / coverage warning),
never an implicit "no risk". This is the same fail-closed philosophy the gate already
implements (missing coverage ⇒ REJECTED, never silent pass) extended to every display.

---

## 1. Event lifecycle states

| State | Meaning | Typical origin |
|---|---|---|
| `TBA` | Event known to exist, date unknown or only a window | "next OPEC ministerial", next-FY RBI schedule not yet published |
| `ESTIMATED` | Date from a convention/rule, not an official document | Budget Feb-1 convention, WPI 14th-of-month rule |
| `PROVISIONAL` | Official source published it but marked tentative / subject to change, or a single unconfirmed intimation | FOMC "tentative until confirmed", MoSPI ARC "subject to change", board-meeting intimation |
| `CONFIRMED` | Firm date (and time where stated) from a tier-1 document | BLS schedule row, RBI FY schedule, BEA JSON |
| `REVISED` | A material field (date/time) changed **after** CONFIRMED; current values are the new confirmed ones, flagged so consumers see churn | MoSPI slippage (Sep CPI 12th → released 14th) |
| `CANCELLED` | Withdrawn, with citation (`withdrawn`-equivalent) | postponed election phase |
| `COMPLETED` | The event occurred; terminal (actuals attach via `event_outcome_v2`) | nightly completion sweep |

Allowed transitions (anything else is rejected by `store.py`):

```
TBA ──► ESTIMATED ──► PROVISIONAL ──► CONFIRMED ──► COMPLETED
 │           │              │             │  ▲
 │           │              │             ▼  │ (re-confirmation after change)
 │           │              │           REVISED ──► COMPLETED
 └───────────┴──────────────┴──► CANCELLED              (CANCELLED, COMPLETED terminal)
```

Skips forward along the chain are allowed (e.g. a BLS row enters directly as
CONFIRMED); moves backward are not — a CONFIRMED event whose source now shows a
different date becomes REVISED (never silently "PROVISIONAL again"), and a vanished
event becomes CANCELLED only with an explicit basis, otherwise it stays and raises a
conflict (§4). Status affects scoring via `s(status)` (methodology §3) and Calendar
Confidence `C_status`.

Unscheduled events discovered after the fact (off-cycle RBI action detected on the RSS)
enter directly as COMPLETED with `backfilled = 1` where applicable — visible in
history, **excluded from historical trade eligibility** unless `known_at` proves PIT
knowledge.

## 2. PIT provenance per event (the four clocks)

Every event carries four distinguishable time concepts; conflating them is the root PIT
bug this module fixes:

1. **`event_ts_utc` / `event_date`** — when the event happens (scheduled instant).
   Multi-day meetings additionally carry `meeting_start`/`meeting_end` vs
   `decision_ts_utc`: the meeting dates are context; only the decision publication
   instant maps to an impact session.
2. **`known_at`** — the citable basis instant (publishing of the schedule doc), the
   gate's existing concept, unchanged.
3. **`first_discovered`** — when **this system** first stored the fact (UTC,
   `recorded_at` of revision 1). Backtest visibility uses
   `max(first_discovered-semantics via recorded_at, known_at)` as described below.
4. **`last_verified`** — when the fact was last re-checked against the live source
   (stamped by `eventcal_verify`; `confirm_url` finally gets its timestamp).

Stage 6+ adds the fifth clock: **`event_outcome_v2.announced_ts_utc`** — when the
outcome actually hit the wire (vs when it was scheduled), the Part-10 requirement.

**Backtest reconstruction rule** (`store.as_of(db, T)`): an event is visible at
decision instant `T` iff its first revision has `recorded_at ≤ T`, taking the latest
revision with `recorded_at ≤ T`; for rows seeded from historical records
(`backfilled = 1`), visibility additionally requires a citable `known_at ≤ T` — i.e.
the existing `known_by()` discipline. Rows failing both are **hindsight-only**: shown
in history views with an explicit HINDSIGHT badge, excluded from historical trade
eligibility and from Stage 6 calibration inputs.

## 3. Revision history storage

* `event_revision_v2` is **append-only** (SQLite `BEFORE UPDATE/DELETE` triggers raising
  ABORT, byte-for-byte the `forecast_model_registry` pattern). Every revision is a full
  field snapshot (not a diff) with `change_kind`, `change_note`, `entered_by`,
  `fetch_log_id` — so any historical view is a single-row read, and provenance chains
  from score → event head → revision → fetch_log row → content sha256 → source register
  entry.
* The `event_v2` head row is a projection of the latest revision, maintained by
  `store.py` in the same transaction; a consistency checker (part of `eventcal_verify`)
  re-derives heads from revisions and alerts on drift.
* Corrections, including manual ones, are **always new revisions**. There is no edit
  path; there is no delete path. A mistaken entry is CANCELLED with a note.
* Existing v1 tables (Stage 5, additive): `first_discovered`/`last_verified` nullable
  columns; append-only triggers with a single whitelisted exception (`UPDATE OF
  last_verified` only); the current hand convention "correction = withdrawal + new row"
  becomes mechanically enforced. Pre-existing rows keep NULL `first_discovered`
  (honest: unknown), displayed as such.
  **As built (Stage 5, 2026-11-14):** `rules.events.ensure_v1_pit_hardening` (run by
  `create_all_tables` on every start; an `after_create` hook does the same for a fresh
  table) adds two nullable columns, `last_verified` and `seed_batch_id`, by
  `ALTER TABLE ADD COLUMN` guarded by `PRAGMA table_info`. The ORM classes do not map
  them, so the gate's SELECTs and `seed_tables`' INSERTs are unchanged byte for byte.
  The triggers `trg_ecv1_*` and `trg_esdv1_*` abort every DELETE (and so
  `INSERT OR REPLACE` too). They abort every UPDATE unless all mapped columns (id
  included) stay the same and only the stamps change: `last_verified` may only move
  forward and is never cleared; `seed_batch_id` is written once
  (`"seed:<event_calendar_seed.toml sha256[:16]>"`, the first seed batch the row was
  verified in). `first_discovered` was **not** added to the v1 tables. Stamping it at
  insert would need either a change to `seed_tables`, which is frozen, or an
  insert-time UPDATE outside the whitelist. Every existing row would be NULL anyway.
  The earliest `seed_batch_id` / `last_verified` stamp is the upper bound the system
  can honestly give.
  The stamps are written by the **seed-pipeline verification pass**
  (`backend/eventcal/seed_verify.py`; weekly inside `eventcal_verify`, standalone from
  the startup catch-up when overdue, CLI `python -m scripts.eventcal_seed_verify`):
  1. Every `SOURCES.sha256` file on disk must match its hash.
  2. The in-repo build stages (NO-EVENT-DUE docs, direct captures, seed writer
     round-trip; with `--src-tree`, the full `build_seed.py`) are re-derived.
  3. The seed rows are compared with the DB rows: DB-only, seed-only (not deployed),
     differing fields that `seed_tables` silently skipped (gate-material ones flagged),
     duplicate keys, both fingerprints.

  The pass reports into `/api/calendar/health` (`v1_seed` key plus
  `data_quality_warnings`: `V1_SEED_DRIFT`, `V1_SEED_PIPELINE_DRIFT`,
  `V1_SEED_NOT_DEPLOYED`, `V1_SEED_VERIFY_FAILED`, `V1_PIT_MIGRATION_MISSING`) and
  **never fixes anything**. Nothing is stamped on pipeline drift. Experiment `cal_source`
  is unchanged: recording the batch there would alter an existing provenance field and
  `rules/experiment.py`. Instead, `seed_verify.batches_for_fingerprint` (CLI
  `--fingerprint`) resolves an experiment's recorded "calendar sha256" to the verified
  seed batch.

## 4. Conflict detection between providers

A **conflict** exists when two enabled sources assert incompatible values for the same
cluster `(event_type, event_date ± 3 calendar days)` — different date, different
decision time (> 30 min apart), or one asserting CANCELLED while another asserts
scheduled.

Resolution policy (automatic, logged):
* Head takes the **highest-tier** source; tie within tier → the source with the later
  `published_at`/known_at basis.
* The head's status is **downgraded to PROVISIONAL** while the conflict is open
  (confidence must drop when sources disagree), and `C_status` in Calendar Confidence
  feels it.
* Tier-4 (media/aggregator) input can **never** override tier-1 — it can only open a
  conflict for human review (observed in verification: conflicting OPEC dates on
  aggregators).
* Each conflict is a revision pair + an open item in `/api/calendar/health`; it closes
  when a source re-fetch or a manual entry (with basis) re-confirms one side, writing a
  `change_kind=status_change` revision back to CONFIRMED/REVISED.
* Conflicts are never auto-closed by time.

## 5. Feed-health states (per source, `health.py`)

```
OK ──missed 2 cadence windows──► STALE ──► (recovers on success)
OK/STALE ──HTTP 402/403/anti-bot──► BLOCKED        (manual re-enable after review)
OK/STALE ──parse error──► PARSE_FAILED             (alert; fetcher raised, no silent empty)
any ──covers_to / schedule horizon within 15 sessions──► + HORIZON_EXPIRING flag (orthogonal)
operator switch ──► DISABLED
```

* Health state and last success/failure per source are returned by
  `/api/calendar/health` and shown in the Calendar tab.
* Health feeds `C_health` in Calendar Confidence; any BLOCKED/PARSE_FAILED source whose
  categories include a gate-required type forces a visible warning banner even if
  coverage is still formally intact (the docs may still cover today, but renewal is at
  risk — the exact failure mode of today's silent US_CPI 2026-12-10 horizon).
* `HORIZON_EXPIRING` fires from `eventcal_horizon_watch` for both source schedule
  horizons (e.g. RBI FY gap each Jan–Mar) and gate `covers_to` limits — the alarm the
  audit found missing.
* Every state transition is a row in `event_fetch_log_v2` (outcome column) — the health
  state is derivable, not stored mutable-only.
* **Derived-input data quality (`data_quality_warnings`, additive key of
  `/api/calendar/health`, outside `C_health` and gate 13).** Surprise Vulnerability reads
  `vol_feature_history` (derived, append-only). It is extended after every successful
  bhavcopy ingest (the 18:45 `history_eod` job and the late-bhavcopy retries at 21:30 the
  same day / 08:30 the next calendar day, which fetch only trade dates still not `ok` in
  `bhavcopy_file_log`) through `scripts/backfill_vol_history.py`'s code path, up to the
  input frontier. `vol_history_verify` (Sun 08:15 IST, read-only) recomputes every stored
  row; its mismatch count is recorded in `eventcal_job_run_v2` and surfaced as
  `VOL_HISTORY_STALE_ROWS` (also `VOL_HISTORY_VERIFY_FAILED`, and
  `VOL_HISTORY_BEHIND_INPUTS` when stored rows end before the input frontier). A
  mismatch is never auto-rewritten: the rebuild (drop the table, re-run the script) is
  manual (`backend/history/jobs.py`).

## 6. Manual-entry audit trail

Manual entries (admin route `/api/calendar/manual` or CLI `sources/manual.py`) are
first-class revisions, not a side channel:

* Required fields: `entered_by` (operator identity, stored as `manual:<name>`),
  `basis_url` (the tier-1 page/document the human read — a manual entry with no basis is
  rejected; "heard it somewhere" is not enterable), `change_note`, and the lifecycle
  status being asserted (a human may assert ESTIMATED/PROVISIONAL/CONFIRMED/CANCELLED;
  COMPLETED only with an announcement URL).
* Manual entries land in `event_revision_v2` with `source_id = MANUAL_<category>` and
  `fetch_log_id` NULL; the revision log therefore shows exactly who asserted what, when,
  on what basis — and corrections of manual entries are again revisions.
* Manual sources appear in `event_source_v2` like any other (tier recorded as the tier
  of the *basis*, i.e. a manual Budget entry citing PIB is tier 1 with
  `feed_type=manual`).
* The UI provenance drawer renders the full chain for manual rows identically to
  fetched rows; manual events additionally carry a small "M" marker so a reviewer can
  audit the human-entered subset in one filter.

## 7. The missing-data rule, mechanically

Enumerated enforcement points (each is an acceptance test in the staged map):

1. **Gate (already correct, untouched):** missing coverage ⇒ REJECTED_EVENT_RISK
   "event calendar incomplete", never a pass.
2. **Composite:** `C_cov = 0` or `CC < 70` ⇒ `RISK_ASSESSMENT_INCOMPLETE` banner — rule 1
   of the override order, nothing outranks it.
3. **Indicators:** any indicator whose inputs are missing returns state `UNKNOWN` with a
   reason; the API schema makes the state enum mandatory and the number optional, so a
   client cannot even deserialize a bare number.
4. **UI tokens:** UNKNOWN is grey and labelled; green/LOW is a reachable style only on
   `state == OK/VALIDATED|PROVISIONAL` **and** value in the LOW band **and** no active
   coverage/health banner. There is no default style — a renderer that receives an
   unrecognised state shows UNKNOWN.
5. **Empty calendar ≠ calm calendar:** "no events in the next 10 sessions" renders LOW
   only when Calendar Confidence passes; with CC failing, the same empty list renders
   RISK ASSESSMENT INCOMPLETE. (SER = 0 is a claim about verified absence — exactly the
   no-event-due cited-doc philosophy of commit 2425dd3.)
6. **Scores never silently substitute:** no component ever defaults to 0, the median, or
   "last known" — a stale component past its window is UNKNOWN.
7. **known_at-NULL rows** (46/363 today — a Stage 1 figure whose basis is not stated;
   the live `event_calendar_v1` has 383 rows, 1 with `known_at` NULL, read-only query
   2026-11-14): remain PIT-invisible to the gate as now, but
   become *visible as a flagged gap* — counted in `C_cite`, listed in the health view —
   instead of silently absent.

## 8. Manual actions, overrides of official data, alerts and administration (Parts 12–13)

**Manual actions (extends §6).** `POST /api/calendar/manual` takes `action`:
`create` (refuses an existing event), `correct`, `confirm` (asserts CONFIRMED),
`cancel` (asserts CANCELLED), or `auto` (the default; create-or-correct, the
pre-Part-13 behaviour). Confirm and cancel never move a date or time (a refusal
says "use correct"). Every action is one `event_revision_v2` row whose
`change_note` carries `user_action`, `reason`, `basis_url`, `previous` and `new`
values; the timestamp is the revision's `recorded_at` and the identity its
`entered_by` (`manual:<name>`).

**Manual vs official (precedence, §4).** A manual correction of an event an
official (non-`MANUAL_*`) source asserted is recorded with `overrides_official`
in its change note (that source's latest values) and is shown beside the
official value: `manual_override` in the POST response and in
`/events/{uid}/revisions`, and the "MANUAL OVERRIDE OF OFFICIAL" box in the
event's revision list. The official assertion is never deleted. The manual
entry with basis is the human's resolution, so it opens no conflict on its own.
It never blocks the official feed:
* a fetch whose bytes did not change asserts nothing new (content-sha
  short-circuit), so the manual head stands;
* a fetch with new content, and the weekly verify, are applied as usual. The
  head returns to the official value, the manual revision stays in the chain,
  and the disagreement is an open provider conflict until a source re-fetch or
  a later manual entry with basis re-confirms one side. It is never closed by
  time.
* a manual CANCELLED is terminal for humans, but it does not block the official
  source either. That source's next assertion re-opens the event (the revision
  carries `store.REOPEN_NOTE`) and the disagreement becomes a
  `cancel_vs_scheduled` conflict. An official cancellation stays terminal.

**Alerts (Part 12, `eventcal/alerts.py`).** The `eventcal_alert_v2` table is
append-only: BEFORE UPDATE/DELETE triggers abort everything except setting the
one-time `acknowledged_at` stamp. Its `dedup_key` is UNIQUE (one row per
underlying fact). The generator remembers state in `eventcal_alert_state_v2`
(append-only; a row is written only when an observed value changes). It runs
after every eventcal job and after each paper decision, in the scheduler's
thread pool, under its own lock, and never raises. A wake-up that fires several
jobs, or any re-run, inserts zero rows. Alert kinds: high-impact event inside a
profile's window, event date revised / cancelled / time changed, risk cluster
(≥ 2 high-impact clusters within 3 sessions), Surprise Vulnerability crossing
into HIGH/EXTREME (measured against the last known band), Tail Risk high
(only for a model whose registry row is CALIBRATED; none is today), Calendar
Confidence below 70, open paper position holding through a high-impact event,
gate-13 ALLOW → BLOCK for a future session, and a new high-impact announcement.
History recorded before the first run is not alerted. Every alert is stored;
`[eventcal.alerts] min_level` (default WARN; an absent section uses the
defaults) is the notification level for the panel and the tab badge. Delivery
is in-app only.

**Administration (Part 13, `eventcal/admin.py`).** Local-only: the server binds
127.0.0.1 and has no auth system, and every write route refuses a non-loopback
client. Enable/disable rewrites only `config.toml [eventcal] disabled_sources`
(atomic, parsed before replacing) and appends an `eventcal_admin_audit_v2` row
(append-only: action, timestamp, operator, previous value, new value, reason).
It never touches data. A disabled source shows DISABLED (in PIT feed health
only from the toggle's instant on) and is not fetched by the scheduler. The
per-source verify trigger queues `eventcal_verify_source` on the scheduler
(coalesced, one instance) with an audit row. Open conflicts are listed with
both sources' asserting revisions side by side.
