# CALENDAR & EVENT RISK: Operations Runbook

Status (2026-11-15): Stages 1-7 live; calibration measured - SER/SV/COMPOSITE PROVISIONAL (failed pre-registered criteria), CC VALIDATED (definitional).

Original status: written 2026-11-14 against HEAD `c1293a3`. This runbook covers the scheduled
jobs, manual commands, configuration, health states, alerts, backup/restore and annual
maintenance of the calendar module and its data dependencies. All calendar scores are
**PROVISIONAL**. The Stage 6 calibration is **not measured** (true when written; it was
measured later on 2026-11-14, see §4.6). Gate 13 is the only
event-related trade blocker (`CALENDAR_TRADING_RULES_INTEGRATION.md`).

Paths are relative to the repo root (`irondesk/`). The live DB is `data/irondesk.db`.
The server runs as LaunchAgent `com.irondesk.server` (`ops/com.irondesk.server.plist`,
`KeepAlive` true) or by hand with `./run.sh` (uvicorn `--reload`, under `caffeinate`).

---

## 1. Scheduled jobs

All jobs are registered in `backend/main.py: _build_scheduler` (APScheduler, IST).
Times come from `config.toml [schedule]`, with defaults in `backend/settings.py`.

| Job id | When (IST) | Days | Code | What it does | Decision-window guard |
|---|---|---|---|---|---|
| `eventcal_refresh` | 07:30 | daily | `eventcal/jobs.eventcal_refresh_job` | Fetches every enabled source that is **due by its cadence** since its last live attempt (daily 1 d, weekly 7 d, quarterly 92 d). Never fetches BLOCKED or DISABLED sources. The RBI press RSS (`RBI_PRESS_RSS`, daily) is polled here too as a detection channel (`ingest_run.run_detection`): one fetch-log row per poll (`events_seen` = MPC-related items), never an event or revision. | yes |
| `eventcal_horizon_watch` | 07:35 | daily | `eventcal_horizon_watch_job` | Checks gate-type coverage, source horizons and the gate session list end (15 sessions; 60-day lead for the session list). Logs warnings. | yes |
| `eventcal_verify` | 08:00 | Sun | `eventcal_verify_job` | Re-fetches every enabled feed regardless of cadence (not the `RBI_PRESS_RSS` detection channel: it asserts no events); stamps `last_verified`; detects provider conflicts; checks head↔revision consistency; runs the **v1 seed verification pass**. Skips if a verify finished in the last 24 h. | yes |
| `vol_history_verify` | 08:15 | Sun | `history/jobs.vol_history_verify` | Read-only recompute of every `vol_feature_history` row. Records the mismatch count. **Never rewrites.** | yes |
| `history_retry_morning` | 08:30 | Tue–Sat | `main.history_retry_job` | Late-bhavcopy retry: dates still not `ok` (§ trading-rules doc §9) | yes |
| `v1paper_eval` | 15:00 | Mon–Fri | `main.v1_paper_eval_job` | The paper decision (captures quotes, evaluates v4). Afterwards the alert generator runs as `eventcal_alerts_v1paper`. | n/a (it is the decision) |
| `history_eod` | 18:45 | Mon–Fri | `main.history_eod_job` | Bhavcopy ingest for today plus the last 7 days (resumable), India VIX refresh, then the `vol_feature_history` incremental backfill | yes |
| `history_retry_evening` | 21:30 | Mon–Fri | `main.history_retry_job` | Late-bhavcopy retry | yes |
| `eventcal_startup` | once after every app start | — | `eventcal/jobs.eventcal_startup_catchup` | Runs, in order: refresh (cadence-gated); horizon watch if not run today; verify if none in 7 days; standalone `eventcal_seed_verify` if verify is not due and no seed result is younger than 7 days. Then the alert generator, once. | yes |
| `history_startup` | once after every app start | — | `main.history_startup_catchup` | Late-bhavcopy retry (same eligibility) and an overdue vol-history verify | yes |

Also triggered, but not cron jobs:

* `vol_history_backfill` runs after any successful bhavcopy ingest (EOD or retry), or
  whenever stored history lags the input frontier (`main._history_vol_backfill`). It
  inserts only and is capped at the frontier. An **empty or absent table is never
  auto-built**: the initial backfill is manual.
* The alert generator (`eventcal/alerts.run_alerts`) runs after each eventcal job
  above, after `eventcal_verify_source` (the admin "Verify now"), and after the paper
  decision.

### 1.1 Catch-up behaviour (laptop sleep and restarts)

* Every cron job uses `_CHAIN_JOB_OPTS`: `misfire_grace_time=None`, `coalesce=True`,
  `max_instances=1`. A run the laptop slept through runs **once** on wake, never once
  per missed day.
* The job store is in memory, so a restart (including `--reload`) forgets missed runs.
  The `eventcal_startup` / `history_startup` catch-ups cover that.
* One module lock serialises the eventcal jobs (`eventcal/jobs._LOCK`, wait up to
  1800 s). Another serialises the history jobs (`history/jobs.LOCK`). Gating is
  re-read **inside** the lock, so a wake that fires several jobs fetches once.
* Every job writes one append-only `eventcal_job_run_v2` row when it did work, logs
  every outcome, and never raises.

### 1.2 Decision-window guard

`main._decision_quiet`: a guarded job that **starts** within
[15:00 − 20 min, 15:30) = **14:40–15:30 IST** on a trading day is deferred to a single
run at 15:30 (id `<job>_deferred`). Lock waits are capped at 14:40 and re-checked after
the lock is acquired (`backend/quiet_window.py`). The admin per-source Verify returns
**HTTP 409** inside the window. Settings: `[schedule] decision_quiet_before_min = 20`,
`decision_quiet_until = "15:30"`. The window follows the paper rule version's decision
time, not `[schedule].v1_decision_time`, which is overridden with a warning if it
disagrees.

**Operator rule:** do not run any manual write command below between 14:40 and 15:30
IST on a trading day. The CLIs do not take the in-process locks.

## 2. Configuration

### 2.1 `config.toml`

```toml
[schedule]                       # (excerpt; defaults shown)
eventcal_jobs_enabled = true     # settings default
eventcal_refresh_time = "07:30"; eventcal_horizon_watch_time = "07:35"
eventcal_verify_time  = "08:00"; eventcal_verify_day = "sun"
history_eod_time = "18:45"; history_retry_evening_time = "21:30"; history_retry_morning_time = "08:30"
history_retry_lookback_days = 3; history_retry_min_gap_min = 30
vol_history_auto_backfill = true; vol_history_verify_time = "08:15"; vol_history_verify_day = "sun"

[eventcal]
disabled_sources = []            # operator switch per source (admin pane writes it); never deletes data

[eventcal.alerts]
min_level = "WARN"               # INFO | WARN | CRITICAL: the NOTIFICATION level; every alert is stored
```

The alert settings defaults (`settings.EventcalAlertsSettings`) are: `lookback_days =
14`, `gate_watch_sessions = 5`, `cluster_window_sessions = 3`, `cluster_min = 2`.

### 2.2 BLS contact: git-ignored `secrets.toml [eventcal]`

BLS's access policy asks automated clients to identify themselves. Without an
identified client, BLS returned **HTTP 403** (`event_fetch_log_v2`, BLS_SCHEDULE,
2026-11-13T16:22:33Z). With one, every fetch has been `ok` since 2026-11-13T16:35Z.

* Code: `backend/eventcal/sources/base.py: contact_email`, `identified_ua`. Only
  fetchers with `identified_ua = True` send the contact. At HEAD that is BLS only
  (`sources/bls.py`). Every other source gets the generic UA
  `irondesk-eventcal/1.0 (+automated economic-calendar client)`.
* Lookup order: environment variable `IRONDESK_EVENTCAL_CONTACT` first, then
  `[eventcal] contact_email` in `secrets.toml` next to `config.toml`.
* `secrets.toml` is git-ignored (`.gitignore` line 10). The template
  `secrets.example.toml` has no `[eventcal]` section; add one by hand:

```toml
[eventcal]
contact_email = "<operator contact address>"   # never commit; never put it in config.toml
```

* If no contact is set, BLS falls back to the generic UA. That may be refused, which
  shows as STALE, then BLOCKED, in health.

### 2.3 TLS / certifi

`sources/base.tls_context()` verifies certificates against **certifi's** CA bundle.
The python.org macOS framework build used by the LaunchAgent
(`/Library/Frameworks/Python.framework/Versions/3.12`) ships no CA bundle for the
stdlib `ssl` module until "Install Certificates.command" is run. certifi comes in as a
dependency of `requests` (`requirements.txt`: `requests>=2.31.0`; certifi itself is not
pinned). **Verification is never disabled.** If certifi is missing, the code falls back
to the stdlib context, which fails loudly.

Observed on 2026-11-13T16:14Z: every source failed with
`CERTIFICATE_VERIFY_FAILED`. The fetch log files these under outcome `timeout`,
because urllib errors are OSErrors. Most errors were "unable to get local issuer
certificate", which is what certifi fixes. BEA and RBI showed "self-signed certificate
in certificate chain". That pattern usually means TLS interception on the network in
use (e.g. a hotspot or proxy). This is an interpretation, not verified. If it recurs
after certifi is in place, change network. Never bypass verification.

## 3. Feed health: states and actions

The state machine is `eventcal/service._source_state`, also served at
`/api/calendar/health` → `sources[].state`. It is computed from `event_fetch_log_v2`
(live rows only) and `event_source_v2`. Nothing defaults to OK.

| State | Meaning (code) | What to do |
|---|---|---|
| `OK` | latest live attempt succeeded and is within 2 cadence windows | nothing |
| `STALE` | last success older than 2 cadence windows; **or** one blocked attempt (HTTP 402/403/429) after a success; **or** attempted but never succeeded; **or** latest attempt `timeout`/`ingest_failed` | Read `state_reason` and the fetch-log `error`. Fix the cause (network, TLS §2.3, contact §2.2). Run `python -m scripts.eventcal_ingest --db data/irondesk.db --source <ID>`. |
| `BLOCKED` | 2 consecutive blocked attempts (attempts closer than 5 min count as one), or blocked and never succeeded. **The scheduler stops fetching it.** | Review the publisher's policy and the UA. Re-enable manually with one successful `eventcal_ingest --source <ID>`; that is the only exit from BLOCKED. Do not loop retries. |
| `PARSE_FAILED` | layout changed; the fetcher raised (never an empty success) | Fix the parser against a saved fixture and add a test. As a stopgap, enter the events manually with a tier-1 `basis_url` (admin pane / `POST /api/calendar/manual`). Never hand-edit tables. |
| `NEVER_FETCHED` | no live fetch attempted (manual sources stay here by design) | For an automated source, run `eventcal_ingest --source <ID>`, or let the next 07:30 refresh run. At the 2026-11-14 18:22Z watch, `RBI_PRESS_RSS` was NEVER_FETCHED because nothing polled it. It feeds RBI_MPC, so it blocked a green composite (job-run summary `gate_feeds_not_ok`). The refresh job now polls it daily (detection only), so after the first successful live poll it reads OK like any other source. |
| `REPLAY_ONLY` | only `--offline-fixtures` replays are logged | Run a live ingest. |
| `DISABLED` | operator switch (`event_source_v2.enabled` or `[eventcal].disabled_sources`) | Intentional. Re-enable in the admin pane. |
| `UNREGISTERED` | fetch-log rows exist without a register entry | Investigate. `eventcal_ingest` upserts every register entry first. |

Effect on scores: health feeds `C_health` and so Calendar Confidence. A gate-feeding
source that is not OK blocks a green composite (`confidence.SOURCE_EVENT_TYPES`). It
**never** changes gate 13, which reads only the v1 tables.

### 3.1 Other health warnings (`/api/calendar/health`)

* **Horizons** (`horizon_warnings`): `HORIZON_EXPIRING`, `HORIZON_EXPIRED`,
  `COVERAGE_GAP`, `NO_COVERAGE` (gate types); `SESSION_LIST_ENDING`,
  `SESSION_LIST_UNAVAILABLE` (gate session list); source `HORIZON_EXPIRING/EXPIRED`
  (`source_horizon_warnings`).
* **`data_quality_warnings`** (outside `C_health` and the gate):
  * `VOL_HISTORY_STALE_ROWS`: rebuild (§4.2);
  * `VOL_HISTORY_VERIFY_FAILED`: read the logs and re-run `--verify`;
  * `VOL_HISTORY_BEHIND_INPUTS`: the post-ingest backfill did not run or failed. Run
    `backfill_vol_history` (§4.2);
  * `V1_SEED_DRIFT`, `V1_SEED_PIPELINE_DRIFT`, `V1_SEED_NOT_DEPLOYED`,
    `V1_SEED_VERIFY_FAILED`, `V1_PIT_MIGRATION_MISSING`: run `eventcal_seed_verify`
    (§4.3). These are never auto-fixed.

## 4. Manual commands

Run from `irondesk/`. **Back up first** (§6) before any command that writes to the
live DB. Avoid 14:40–15:30 IST on trading days.

### 4.1 `eventcal_ingest`: one-shot event ingest (writes)

```
python -m scripts.eventcal_ingest --db data/irondesk.db                    # all enabled sources
python -m scripts.eventcal_ingest --db data/irondesk.db --source BLS_SCHEDULE   # one (repeatable)
python -m scripts.eventcal_ingest --db data/irondesk.db --verify           # the weekly verify pass by hand
python -m scripts.eventcal_ingest --db /tmp/t.db --offline-fixtures        # zero network, fixtures only
```

This is the same code path as the scheduler (`eventcal/ingest_run.py`). Its summary
reports new / revised / unchanged / verified / FAILED per source. After the feeds it
polls the `RBI_PRESS_RSS` detection channel (`--source RBI_PRESS_RSS` for that alone):
one fetch-log row, `seen` = MPC-related items, no events. `--offline-fixtures` replays
`tests/fixtures/eventcal/rbi_press_rss.xml` (health: REPLAY_ONLY); `--verify` skips it. It is also the
**manual re-enable** for a BLOCKED source. It writes `event_v2` and related tables
only, **never the gate's v1 tables**.
The exit code is 0 only when every row (feeds and the detection poll) succeeded, so
a failed `RBI_PRESS_RSS` poll alone makes a plain run exit 1; check the summary for
which row failed. The admin pane's per-source verify refuses `RBI_PRESS_RSS` (nothing
to verify); a BLOCKED `RBI_PRESS_RSS` is re-enabled only through this command.

### 4.2 `backfill_vol_history`: SV history (writes, except `--dry-run` / `--verify`)

```
python -m scripts.backfill_vol_history --db data/irondesk.db                 # insert missing dates up to the input frontier
python -m scripts.backfill_vol_history --db data/irondesk.db --from 2024-01-01 --to 2024-12-31
python -m scripts.backfill_vol_history --db data/irondesk.db --dry-run       # read-only, computes and reports
python -m scripts.backfill_vol_history --db data/irondesk.db --verify        # read-only; exit 1 if any row is stale
```

* Idempotent. `INSERT OR IGNORE`; never updates. The range end is capped at the
  latest date present in all of `fo_bhavcopy_row`, `india_vix_daily` and `daily_ohlc`
  (`--no-frontier-cap` overrides this; do not use it routinely).
* A WARNING "inserted a date earlier than the latest stored one" means the later rows
  were computed without it and are stale. Rebuild.
* **Rebuild procedure** (after `--verify` reports mismatches, that WARNING, or a
  method/code change you want applied to old rows). The table is derived-only;
  `DROP TABLE` is not blocked by the append-only triggers and drops them with the
  table:

```
sqlite3 data/irondesk.db ".backup data/backups/irondesk-$(date +%F)-pre-vol-rebuild.db"
sqlite3 data/irondesk.db "DROP TABLE vol_feature_history"
python -m scripts.backfill_vol_history --db data/irondesk.db
python -m scripts.backfill_vol_history --db data/irondesk.db --verify      # expect MISMATCH: 0
```

  The re-run, or the app's `create_all_tables`, recreates the table and its triggers.
  While the table is absent, all five SV history components are UNKNOWN and SV is
  UNKNOWN. Do the rebuild outside the decision window. The last full run covered
  1446 sessions; the runtime is not recorded in the repo.

### 4.3 `eventcal_seed_verify`: gate seed chain check (read-only by default)

```
python -m scripts.eventcal_seed_verify                             # app DB, read-only (mode=ro)
python -m scripts.eventcal_seed_verify --db /tmp/copy.db --json
python -m scripts.eventcal_seed_verify --stamp --record            # write last_verified / seed_batch_id + a job-run row
python -m scripts.eventcal_seed_verify --src-tree <full saved-page tree>   # re-run the whole build_seed.py
python -m scripts.eventcal_seed_verify --fingerprint 24bd944a3162020e      # experiment calendar sha -> seed batch
```

Exit codes: 0 no drift; 1 drift, not deployed, or pipeline drift; 2 error. It
**reports and never fixes.** After loading a new seed batch into the v1 tables, run
it with `--stamp --record`.

Loading a new seed batch has no dedicated CLI at HEAD. The steps are: regenerate
`event_calendar_seed.toml` with `research/event_sources/build_seed.py` (`--from-seed`
when only the in-repo `direct_caps` / `nodue` stages change); call
`backend.rules.events.seed_tables(session)` on the live DB and commit (insert-only;
existing keys are skipped, never updated); then run the verify above. The precedent is
commit `51a5480` ("re-run inserts 0").

### 4.4 `ingest_history`: a late bhavcopy by hand (writes)

Use this when the scheduled retries missed a file (§ trading-rules doc §9), e.g.
Friday's file still missing on Monday morning:

```
sqlite3 data/irondesk.db ".backup data/backups/irondesk-$(date +%F)-pre-late-bhavcopy.db"
python -m scripts.ingest_history --db data/irondesk.db --from 2026-11-13 --to 2026-11-13 --vix \
    --archive-dir data/bhavcopy_raw
python -m scripts.backfill_vol_history --db data/irondesk.db          # extend the SV history
```

* The rerun skips dates already ingested. `--force` refetches them. `--dry-run` writes
  nothing.
* `ingest_history` does not extend `vol_feature_history` itself. Run the backfill, or
  let the next history job do it (`vol_behind`).
* If the late date is **earlier** than the latest stored vol row, the backfill warns
  that the later rows are stale. Rebuild (§4.2).

### 4.5 `eventcal_backfill`: Stage 6 PIT reconstruction (research; copies only)

```
sqlite3 data/irondesk.db ".backup /tmp/s6_copy.sqlite"
python -m scripts.eventcal_backfill --db /tmp/s6_copy.sqlite [--from YYYY-MM-DD] [--to YYYY-MM-DD] \
    [--dry-run] [--json out.json] --source-db data/irondesk.db --copy-started <iso> --copy-finished <iso>
python -m scripts.eventcal_backfill --db /tmp/s6_copy.sqlite --audit-only [--run-key <key>]
```

The script refuses a file named `irondesk.db`, and refuses to run unless the prereg
and the scoring constants are frozen (`calibration_contracts.check_prereg_frozen`,
`check_constants_under_test`). It prints no outcome. The default sample is
2021-02-15..2026-10-29. Under prereg §5, **exactly one** reconstruction `run_key`,
produced after the prereg commit from a fresh copy, may be measured.

### 4.6 `eventcal_calibrate`: Stage 6 measurement

*Update:* this section was a placeholder at `c1293a3`. The script was added in
`057fc97` (with amendment A1) and has run once. Prereg §5 steps 5–6 specify what it
does: measure the one `run_key` only and refuse any other; compute §3 targets and §4
statistics in one pass; with `--register`, append one `eventcal_calibration_v1` row per
indicator.

```
python -m scripts.eventcal_calibrate --db <copy> --run-key <key> --repo <git repo> \
    [--register] [--json out.json] [--quiet]
```

It refuses a file named `irondesk.db`. Exit 0 = measured (and registered with
`--register`), 2 = refused, 3 = that `run_key` is already registered. The single
registered run (`ECAL-c461229d8c87b1107462976b`, rows 1-4, 2026-11-14) gave SER, SV and
COMPOSITE PROVISIONAL and CC VALIDATED (coverage consistency only); see
`HISTORICAL_EVENT_VALIDATION.md`. Measuring another run for the record needs a new
frozen amendment first (prereg §5).

## 5. Alerts

Code: `backend/eventcal/alerts.py`. Store: `eventcal_alert_v2`, append-only, with the
only permitted UPDATE being the one-time `acknowledged_at`. State memory:
`eventcal_alert_state_v2`. Delivery is **in-app only**: `GET /api/calendar/alerts`,
`/alerts/count`, the Calendar page panel and the tab badge. Acknowledge with
`POST /api/calendar/alerts/{id}/ack`, which is local-only (loopback clients only).
There is no e-mail or push. Each alert is keyed on the underlying fact (`dedup_key`
UNIQUE), so re-runs insert nothing. A state that is already in its alerting band at
the first run alerts exactly once.

| Kind | Fires when | Level |
|---|---|---|
| `HIGH_IMPACT_APPROACHING` | a high-impact event's impact session is inside a profile's window from the next decision session | **CRITICAL** at offset 0, else WARN |
| `EVENT_DATE_REVISED` | a revision moved an event's date | WARN (high-impact type) / INFO |
| `EVENT_CANCELLED` | a revision set CANCELLED | WARN / INFO |
| `EVENT_TIME_CHANGED` | a revision moved the instant (same date) | WARN / INFO |
| `RISK_CLUSTER` | ≥ 2 distinct high-impact clusters within 3 sessions inside the 10-session look-ahead | WARN |
| `SURPRISE_VULNERABILITY_HIGH` | SV crosses into HIGH or EXTREME (vs the last **known** band) | **CRITICAL** for EXTREME, WARN for HIGH |
| `TAIL_RISK_HIGH` | a CALIBRATED model's reading ≥ the emergency threshold. **Cannot fire today**: all S7 models are REJECTED | CRITICAL |
| `CALENDAR_CONFIDENCE_LOW` | a profile's CC drops below 70 (unknown counts as below) | WARN |
| `POSITION_EVENT_APPROACHING` | an open paper-mode `shadow_position` holds through a high-impact event | **CRITICAL** if offset ≤ 1, else WARN |
| `ENTRY_BECAME_INELIGIBLE` | gate 13 for one of the next 5 decision sessions flips ALLOW → BLOCK | **CRITICAL** if the session is the current decision session, else WARN |
| `ANNOUNCEMENT_DISCOVERED` | a new high-impact `event_v2` head | WARN |
| `CALENDAR_HORIZON_WARNING` | a health horizon warning becomes active | WARN |

Live (read-only query, 2026-11-14): one alert, #1 `CALENDAR_HORIZON_WARNING` WARN, the
2027 session-list cliff (`CALENDAR_TRADING_RULES_INTEGRATION.md` §8). It is not yet
acknowledged. An alert never grants or withholds permission.

## 6. Backup and restore

No automated backup job exists at HEAD. A nightly backup is still a roadmap item
(`docs/IRONDESK_IMPLEMENTATION_ROADMAP.md`). Backups are manual, named by date and
purpose, in `data/backups/` (e.g. `irondesk-2026-11-14-pre-stage5.db`).

**Backup.** Safe while the server runs; the online backup API handles WAL:

```
sqlite3 data/irondesk.db ".backup data/backups/irondesk-$(date +%F)-<purpose>.db"
```

Take one before every write command in §4, every seed load, every rebuild and every
deploy. The DB is about 1.15 GB (`ls -la`, 2026-11-14), so check free disk space.

**Restore:**

1. Stop the server. With the LaunchAgent, use
   `launchctl bootout gui/$(id -u)/com.irondesk.server`. `pkill` alone is not enough:
   `KeepAlive` restarts it. For a hand-started server, use
   `pkill -f "uvicorn backend.main:app"`.
2. Move the current files **aside**; do not delete them:
   `data/irondesk.db`, `data/irondesk.db-wal`, `data/irondesk.db-shm`. A stale WAL left
   next to a restored file must not be replayed onto it.
3. `cp data/backups/<file>.db data/irondesk.db`
4. Start the server: `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.irondesk.server.plist`
   or `./run.sh`.
5. Check: `/api/calendar/health` (feed states, `v1_seed`, vol history),
   `eventcal_seed_verify` (read-only), `backfill_vol_history --verify`.

What a restore loses: every append-only row written after the backup. That includes
paper `rule_evaluation` rows, shadow ledger rows, event revisions, fetch logs, alerts,
job runs and admin audit. These cannot be re-created as they were. Snapshots and
bhavcopy can be re-fetched only where the source still serves them. Prefer a targeted
fix, such as the vol-history rebuild, over a full restore.

## 7. Monitoring checklist (daily, ~2 minutes)

* `/api/calendar/health`: every gate-feeding source OK; no new `horizon_warnings`; no
  `data_quality_warnings`.
* Alerts badge: acknowledge after reading. CRITICAL items concern the current decision
  session or a held position.
* After a weekend or a long sleep, confirm that the startup catch-ups ran
  (`eventcal_job_run_v2`, latest per job) and that the latest bhavcopy is `ok`
  (`bhavcopy_file_log`).

## 8. Current snapshot (read-only queries, 2026-11-14)

| Item | Value |
|---|---|
| Sources registered | 9 (BEA_JSON, BLS_SCHEDULE, FED_FOMC, MOSPI_ARC, RBI_MPC_SCHEDULE, RBI_PRESS_RSS, ECB_GC_CALENDAR, BOE_MPC_DATES, BOJ_MPM_SCHEDULE), all enabled |
| Latest verify (startup, 2026-11-14T18:22Z) | all fetched sources `ok`; 0 conflicts |
| C_health at that watch | 0.639 (job-run summary) |
| Gate seed in DB | 205 docs, 383 events, all stamped |
| vol_feature_history | 1446 rows to 2026-11-13; verify 1446/1446 matched |
| Alerts | 1 (`CALENDAR_HORIZON_WARNING`, WARN) |
| Open paper positions | 0 |

## 9. Annual maintenance checklist

Each item is a cited, reviewed data change. Nothing is typed from memory (the
`build_seed.py` discipline). The horizon watch warns about 15 sessions before each
gate-type horizon (60 days for the session list), but **acting is manual**.

| Due | Item | Why | How |
|---|---|---|---|
| **Before 2026-12-29** (STRICT blocks) | **NSE 2027 trading-holiday circular** | Gate session list ends 2026-12-31 → all profiles blocked from 2026-12-31 | Full list into `_HOLIDAYS_2027` in `backend/feed/calendar.py`; add 2027 to `CALENDAR_COMPLETE_YEARS` (`backend/rules/experiment.py`) and to `HOLIDAY_LIST_COMPLETE_YEARS` (`backend/history/vol_features.py`). Then `backfill_vol_history --verify` (rebuild if needed). Confirm `SESSION_LIST_ENDING` clears. Details: integration doc §8. Also add any 2027 Diwali Muhurat session with its circular to `MUHURAT_SESSIONS` (`backend/forecast/stress_labels.py`); only listed dates are recognised (`docs/EXECUTION_ASSUMPTIONS.md`). |
| **Before 2027-01-31** | **Union Budget coverage** | UNION_BUDGET is covered only to 2027-01-31 (no-event-due doc `UNION_BUDGET_2026_DONE_PIB2221458`). Any window reaching 2027-02-01 is rejected | Save the PIB Budget Session announcement (or the Finance Ministry release) naming the 2027 budget date. Add it through `build_seed.py` as a schedule doc covering its publication through the budget date, plus the event. Seed load and `eventcal_seed_verify --stamp --record` (§4.3). After budget day, add the budget-day PIB release as the next no-event-due doc (`nodue_docs.py`), covering to 2028-01-31. Check whether NSE holds a special session if the date is a weekend. |
| **~Feb 2027** (FY2026-27 docs were published 2026-02-03/05) | **MoSPI ARC FY2027-28 PDF** | IN_CPI covered only to 2027-03-31 | Gate: add the new ARC as an IN_CPI schedule doc via the seed pipeline (in_cpi stage). Display: `MOSPI_ARC` re-discovers the PDF from the listing page (filename prefix churns; fallback `PDF_URL` in `sources/mospi.py`). If the new revision's layout breaks the stdlib CID decoder, health shows PARSE_FAILED; fix the parser and add a fixture. |
| **~late Mar 2027** (FY2026-27 doc `known_at` 2026-03-23) | **RBI MPC schedule for FY2027-28** | RBI_MPC covered only to 2027-03-31. The register calls Jan–Mar a known annual gap. If the schedule arrives late, STRICT blocks first | Save the RBI press release "Meeting Schedule of the MPC for 2027-28". Add it via the seed pipeline, then seed load and verify. `RBI_MPC_SCHEDULE` picks it up for display. `RBI_PRESS_RSS` does not: it only counts MPC-related titles in its fetch-log row and run summary (detection), so the schedule must still go through the seed pipeline. |
| **Late 2027** (before 2027-12-03) | **BLS / Fed (and BEA) next-year schedules** | US_NFP to 2027-12-03, US_CPI to 2027-12-10, US_FOMC to 2027-12-31 | US_CPI and US_FOMC: save fresh direct captures (`research/event_sources/bls/direct/cpi_<UTCstamp>.html`, `fomc/direct/fomccalendars_<UTCstamp>.html`), list their sha256 in `SOURCES.sha256`, then `build_seed.py --from-seed` (`direct_caps.py` cross-checks and aborts on mismatch), seed load and verify. **US_NFP is not handled by `direct_caps.py`**: it comes from a Wayback capture stage that needs the full saved-page tree, which is not in the repo. Extending `direct_caps` to the BLS Employment Situation page is a code change with its own review. BEA (GDP/PCE) is display-only (`BEA_JSON`); no gate action. |
| Each new FY / year | Re-check hard-coded fallbacks | `sources/mospi.PDF_URL`; RBI page layout | Health PARSE_FAILED or BLOCKED will show breakage. |

`known_at` for every new document is its publication or capture instant. Decisions
before that instant must not see it (`direct_caps.py` rule). Never backdate.
