# IRON_CONDOR_V1 Audit

Code: commit 5ecbe47 (scratch copy). DB: read-only copy `dbcopy/irondesk_ro.db`. Live app: GET-only on :8420. Date: 2026-11-11.
Every count below comes from a query I ran or from one of three sub-audits. I re-ran the key counts, and the "Verified" notes say which. Nothing was written to any DB.

**Bottom line:** the engine can be built now. There is not enough data to validate V1. The correct output today is **NO VALIDATED STRATEGY YET (insufficient data)**.

---

## 1. Existing architecture (short)

- **Stack:** FastAPI + uvicorn (:8420), SQLite via SQLAlchemy 2 (`create_all`; Alembic is stale), APScheduler with IST cron triggers, and one vanilla-JS `frontend/index.html` (~2,600 lines, tabs Dashboard/Regime/Chain/Ticket/Positions/Backtest/Risk).
- **Data in:** NSE website scrape (`backend/feed/nse_scrape.py`) into `chain_snapshot` / `chain_row`, and yfinance ^NSEI daily bars into `daily_ohlc`.
- **Quant:** Black-76 + own IV solver (`quant/pricing.py`, `black76.py`, `iv_solver.py`). The pipeline stamps delta/gamma/vega/theta on every chain row (`pipeline.py:101-140`). It also has dated contract specs (`contracts.py`), payoff-based max loss (`risk_profile.py`), a 5-layer eligibility gate (`eligibility.py`), a hand-weighted R1–R8 regime classifier (`regime.py`), flat-rate costs (`costs.py`), alert-only exit rules (`playbook.py`), and a constant-sigma Black-76 backtest (`backtest.py`).
- **Schedule** (`config.toml:14-18`): 09:20, 09:35, then every 30 min from 10:05 to 15:05, plus 15:15 and 15:25. There is **no 10:00 tick and no 15-min grid**.

## 2. R4 / condor recommendation conflict

**Symptom.** Verified live with `GET /api/strategy/score`. It returns `recommendation='iron_condor'`, `eligible=['iron_fly','iron_condor']` and `confidence=42`, while `decision.final='NO_TRADE'` and `regime='R4'`. The dashboard still shows a green "✓ REC" badge and a "Best fit" label for the condor.

**Root cause.** The ranking and the decision are two separate outputs, and the UI presents the ranking as if it were the decision.
- `backend/quant/strategy_scorer.py:224-226` sets `eligible = [n for n in scores if risk_kinds[n] == "defined"]` and `rec = max(eligible, key=scores.get)`.
  - "Eligible" here only means defined risk.
  - The file contains no regime input at all (`grep -c regime` gives 0).
  - It never consults `eligibility.decide`.
- `frontend/index.html:1368-1374` (`scoreBar`) colours the bar green and draws "✓ REC" from `isRec = recommendation===key`, whatever the decision is.
- `index.html:1436-1440` passes `recommendation==='iron_condor'` and draws "Best fit (ranking only)" with a coloured label.
- The NO_TRADE decision panel is drawn below the bars, so the reader sees "REC" before they see "NO_TRADE".
- Logging is gated correctly (`confirmLogAllowed`). The compare-table star uses `cmpData.recommended`, which is null today, so it is correct too.

**Fix** (small, and separate from V1):
1. API (`strategy_scorer.py`, `api/routes/features.py:290-326`):
   - Rename `recommendation` to `ranking_leader` and `eligible` to `defined_risk`.
   - Add `recommendation`, which is set to the leader only when `decision.final ∈ {GREEN, AMBER}` and is null otherwise. Keep a deprecated alias for one release.
2. UI:
   - Derive `isRec` from the decision-gated field.
   - When the decision is NO_TRADE/RED, render the leader in neutral colour as "ranked #1 — BLOCKED (reasons…)".
   - Put the decision panel above the score bars.
3. Test: if the regime is R4 and the decision is NO_TRADE, the response has `recommendation is None` and no green badge.

**Related inconsistency.** The live entry gate uses the stored 20-day VRP (+0.30 vol pts). For the same 2026-11-17 expiry, `/api/expiries/compare` reports `vrp_horizon` = −3.33 vol pts. V1 should replace both with IV − *forecast* RV over the holding horizon (section 5).

## 3. Reuse table

| Component | Decision | File(s) | Note |
|---|---|---|---|
| FastAPI / SQLite / APScheduler stack | Reuse | `backend/main.py:804-879` | Add a 10:00 eval job and a 15-min mark job |
| Schema migrations | Change | `backend/db/models.py`, Alembic | `create_all` cannot alter tables; new V1 tables only |
| Black-76 pricing, IV solver, stamped deltas | Reuse | `quant/pricing.py:342-450`, `pipeline.py:101-140` | Pin the delta convention (forward Black-76, weighted-trading T) in config |
| Nearest-delta lookup | Reuse pattern | `quant/features.py:112-131` (`_find_25d_ivs`) | New `select_by_delta(target=±0.16, max_dev=0.03)` |
| Contract specs / `ceil_to_strike` | Change | `quant/contracts.py:205-264, 351, 377-383`; `config.toml:173-176` | Only one dated record (2026-01-01, lot 65, step 50); add historical records |
| Iron condor builder | Build new | `quant/strategies.py:260-284` today | Today: fixed ±2% shorts, ±5% wings. New: delta shorts, wing = ceil(1%·spot) |
| Fill function | Build new (strict) | `quant/strategies.py:100-114` | Today's `_get_fill` falls back to mid/ltp, which the spec forbids |
| Contractual max loss | Reuse | `quant/risk_profile.py:119-146, 398-407` | For sizing and the 50%-max-loss stop |
| Sizing | Change | `quant/enumerator.py:32-88` | Today: `risk_per_trade` 0.02. V1: 0.5%/trade, 2% aggregate |
| Expiry selection | Change | `quant/expiry_compare.py:189-205` | Add `select_expiry(14, 11–17, closest, tie→later)` |
| Eligibility layers | Change | `quant/eligibility.py:206-468` | Keep the worst-of pattern; add machine-readable `REJECTED_*` codes and a profile |
| Regime R1–R8 | Do not use as a probability | `quant/regime.py:233-351` | "Confidence" is a mixing score, not calibrated |
| ADX | Reuse function | `quant/features.py:48-82` | Fed daily bars today; needs a 15-min bar source |
| Realised vol | Reuse as input | `quant/realized.py:24-91` | Trailing only; forecast model is new |
| RV forecast, stress-transition, touch-prob, EV path sim | Build new | — | None exist (grep forecast/garch/har/hmm/touch/barrier: no hits) |
| Calibration store | Build new | `models.py:254-263` (`calibration`, 0 rows, wrong columns) | New `forecast_calibration` table |
| Costs | Change | `quant/costs.py:37-170`; `config.toml:123-130` | Undated flat rates; 3 known bugs (see S3) |
| Exit rules | Build new (reuse dataclass) | `quant/playbook.py:48-236` | Values at mid; stop fires at a 3×credit debit; alerts only |
| Kill switch | Reuse | `api/routes/killswitch.py:107-195` | Global override, forces `REJECTED_KILLSWITCH` |
| Position / journal | Do not mix in | `models.py:188-246`, `quant/journal.py` | New shadow tables; journal stats adaptable for reports |
| Backtest engine | Do not reuse for V1 | `quant/backtest.py` | Constant sigma, daily closes, never reads option prices |
| `backtest_run` config_json | Change | `models.py:296-313` | No hash, code sha, data fingerprint or immutability |
| Event calendar | Build new | `models.py:283-290` | 0 rows, no writer, no `known_at` |
| Bhavcopy parser | Change | `quant/bhavcopy.py` | Reads the legacy format only, not UDiFF; writes into `chain_snapshot` (wrong) |
| Frontend TRADING RULES tab | Build new | `frontend/index.html:207-214` | Read-only GET endpoints |
| Validation stats | Build new | `quant/backtest.py:527-590` (only Sharpe/MDD) | New `quant/validation.py` |

## 4. Historical data inventory

**Verified** with Python sqlite3 in read-only mode, using `GROUP BY status`, `count/sum` over `chain_row`, and a per-day DTE scan.

| Dataset | Count | Range | Tier |
|---|---|---|---|
| `chain_snapshot` ok | 10,672 (plus 4,321 failed) | 2026-07-27T21:39 → 2026-11-11T15:40, all `nse_scrape` | — |
| ok snapshots in session (09:15–15:45) | 2,587 over 55 dates; 2 dates (2026-09-14, 2026-10-20) are NSE holidays with stale rows, leaving **53 real sessions** | 2026-07-28 → 2026-11-11 | weak B |
| `chain_row` | 2,484,746 | same | — |
| rows with bid>0 / ask>0 | **2,886** (0.1%), in 11 snapshots (ids 14983–14993) | 2026-11-09 15:40 → 2026-11-11 | A-minus (level-1 only, no depth, no per-quote timestamp) |
| rows with delta | 2,239,122 (90.1%); iv_own 62.9%; ltp=0 on 19.5% (audit 2) | | |
| distinct expiries | 19 | | |
| `daily_ohlc` (yfinance ^NSEI) | 1,417 bars; last 12 months 247 | 2021-02-15 → 2026-11-11 | C |
| intraday underlying bars | 0 (no table) | — | — |
| India VIX | one value per snapshot only (no history table) | 60 days | — |
| event_calendar / calibration / recommendation / position_mark | 0 / 0 / 0 / 0 | | |
| position | 5 (legacy iron_fly, data issues) | | |
| backtest_run / backtest_trade | 75 / 4,020, all constant-sigma synthetic | entries 2021-06-01 → 2026-10-01 | not evidence |
| EOD option chains (bhavcopy) | 0 | | |

**Honest tiers.**
- Nothing in the DB is true Tier A. The 11 snapshots have level-1 bid/ask, but no depth and no quote timestamp.
- The in-session chains (Jul 28 – Nov 11) are a weak Tier B: LTP/IV/OI point samples about every 5 min (median gap 5.0 min, max 207), with no OHLC, no bid/ask and many missing sessions.
- `daily_ohlc` is Tier C.

**Evaluable 10:00 sessions with an 11–17 DTE chain.** This excludes holidays, uses DTE = calendar days from the session date, and is verified.

| Condition | Sessions |
|---|---|
| 11–17 DTE expiry in session, any time | 15 |
| 11–17 DTE snapshot 09:55–10:15 (≈"next quote after 10:00") | **4**: 2026-10-01, 2026-10-16, 2026-10-22, 2026-11-06 |
| Widened to 10:00–10:40 | 5 (adds 2026-08-07) |
| Strictly evaluable under V1 (bid/ask + calibrated forecasts + point-in-time events) | **0** |
| Exit paths fully markable from entry to expiry | **0** |

On the 4 sessions, short strikes within 0.03 of ±0.16 delta and 250-pt wings with LTP>0 exist (audit 2). Every one of them fails the quote gate, and every one has whole missing sessions before expiry. The cause is that the scraper usually saved only the nearest weekly and the monthly expiry. Capture of all expiries started 2026-11-11.

## 5. Per-gate computability today

| Gate | Historical (≤2026-11-08) | Forward from today | Status / blocker |
|---|---|---|---|
| IV − forecast RV (holding horizon) | No IV before 2026-07-28; no RV forecast model | Computable once the HAR/GARCH model is built and OOS-scored on daily_ohlc | **needs build** (data for RV exists; IV only from chains) |
| ADX(14) on 15-min bars | Unavailable (no intraday bars; yfinance 15m reaches back only 60 days) | Needs a 15-min bar source (1-min spot sampler or broker feed), about 3 sessions of warm-up | **needs data** |
| 3-session stress-transition prob | Unavailable: no model, and a rough label gives 18 days / 11 episodes in 5.7 yrs, too few to calibrate at 15–25% | Same | **unavailable** → `REJECTED_FORECAST_UNAVAILABLE` |
| Touch-prob of short strikes | Model calibratable on daily H/L (biased: misses intraday touches); strikes need chains | Computable after build | **needs build** |
| No high-impact event within N sessions | No point-in-time calendar | Unavailable until a calendar with `known_at` is loaded | **unavailable** |
| Net EV after costs | No option prices / IV path | Computable after the path simulator is built, labelled "model-assumed IV path" | **needs build** |
| Data quality (age ≤60s, bid>0, ask≥bid, spread ≤10% mid) | Fails on every day before 2026-11-09 15:40 | Computable, but quote age is only snapshot-level (no per-quote timestamp) | **computable from today** (with the age caveat) |
| Liquidity / strike availability | Strikes exist (79–177 per snapshot, 50-pt step) | Computable | **computable** |

Because the stress gate is mandatory and unavailable, **all three variants reject every day today** (`REJECTED_FORECAST_UNAVAILABLE`). The EV-off ablation does not change this.

## 6. What a backtest can honestly produce

**Today:**
- The engine runs.
- Per-day evaluation logs for the 53 sessions show reject codes, giving a rejection funnel that is almost entirely `REJECTED_DATA_QUALITY` / `REJECTED_FORECAST_UNAVAILABLE` / `REJECTED_NO_EXPIRY_IN_WINDOW`.
- The trade count is 0, and expectancy, DSR and PBO are reported as "insufficient".
- Forecast models (RV, touch) can be fitted and OOS-scored on 1,417 daily bars as standalone research.

**Not possible without more data:** any spec-compliant P&L, walk-forward, block-bootstrap CI, DSR, PBO or regime breakdown. These need roughly ≥30 trades per variant.

**Data-acquisition options:**
1. **Forward Tier A/B capture (free, starts now):**
   - add a 10:00 tick plus the next tick;
   - add 15-min marks;
   - save all expiries ≤21 DTE;
   - store bid/ask with a capture timestamp;
   - add a 1-min spot sampler aggregated into 15-min bars.

   At about 1 entry per variant per 14 days, about 30 trades takes more than a year.
2. **NSE F&O bhavcopy:**
   - UDiFF format from 2024-07-08; legacy format before that.
   - Tier C: close/settle/OI per strike, with no bid/ask and no intraday data.
   - Needs a parser rewrite and a separate `eod_chain` table.
   - Supports only a labelled approximation: EOD entry, daily exits, modelled spreads.
3. **India VIX daily** (NSE download or yfinance ^INDIAVIX): an IV proxy (30-day, not 14-DTE) that must carry a label.
4. **Longer daily NIFTY/VIX history** (about 2007 onward) to get enough stress episodes for calibration.
5. **Point-in-time event calendar:**
   - Scheduled events (RBI MPC, Budget, FOMC/CPI, election results) can be backfilled by hand, with `known_at` = publication date.
   - Unscheduled events cannot be made point-in-time.
6. **Paid minute or tick option history** (vendor or broker) is the only route to historical Tier A/B. Not explored; this needs user approval.

## 7. Build plan (one step per turn)

**S1: V1 config, immutable rule store, decision-log schema.**
- **Files:** `backend/quant/ic_v1/config.py` (frozen dataclasses: common rules + RELAXED/BALANCED/STRICT profiles + EV-off ablation; canonical JSON → sha256); `backend/db/models_ic_v1.py` (`rule_config`, `experiment`, `daily_evaluation`); a migration script that creates only new tables and adds SQLite triggers blocking UPDATE/DELETE on `rule_config`.
- **Tests:** a hash is stable across processes; changing any threshold changes the hash; an UPDATE raises; the profiles differ only in the six entry thresholds.
- **Done when:** the configs load, are stored, and can be fetched by hash, and the existing test suite still passes.

**S2: DTE, strike and wing selector on stored chains.**
- **Files:** `quant/ic_v1/selector.py` containing:
  - `select_expiry`, which returns `REJECTED_NO_EXPIRY_IN_WINDOW`;
  - `select_by_delta`, which returns `REJECTED_DELTA_DEVIATION`;
  - `wing_width` via `ceil_to_strike`;
  - a strict fill (bid/ask only).
  Also add dated contract records in `config.toml`.
- **Tests:** tie goes to the later expiry; the window edges 11 and 17; deviation 0.031 is rejected; 1% of 25,255 → 300 (ceil to 50); a missing bid gives `REJECTED_DATA_QUALITY`; a fixture from snapshot 14990.
- **Done when:** the selector runs over the 53 sessions and writes reject codes to an in-memory log.

**S3: Shadow ledgers, exits, date-effective costs.**
- **Files:**
  - `quant/ic_v1/ledger.py` (`shadow_position` / `shadow_fill` / `shadow_mark` per variant, independent equity, max 1 open, 0.5% / 2% sizing via `risk_profile`);
  - `quant/ic_v1/exits.py` (liquidation debit at ask/bid, 50% profit, stop, 15:00 IST last-session time exit, adverse-first ordering, `UNRESOLVED` on missing sessions, never filled in);
  - `quant/costs_dated.py` (`[[costs.history]]` with `effective_from`; per leg and per side; GST on brokerage+txn+SEBI; exercise STT; per-order brokerage).
- **Tests:** the stop boundary as defined by decision 1; a gap leads to `UNRESOLVED`; a known worked cost example for one date; aggregate 2% blocks a second variant position.
- **Done when:** replaying a hand fixture gives deterministic P&L, and fixing the cost bugs is covered by tests.

**S4: Gates with explicit UNAVAILABLE states.**
- **Files:** `quant/ic_v1/gates.py` with `evaluate_ic_v1(candidate, features, forecasts, events, profile)` returning an ordered list of `REJECTED_*` codes or `APPROVED`. Covered codes: `FORECAST_UNAVAILABLE`, `FEATURE_UNAVAILABLE`, `EVENT_FILTER_UNAVAILABLE`, `DATA_QUALITY`, `KILLSWITCH`. Also add an `event_calendar_v2` table (type, impact, `event_ts`, `known_at`, source) and an `intraday_bar` table.
- **Tests:** each gate at its threshold for each profile; an uncalibrated model gives `FORECAST_UNAVAILABLE`; the EV-off ablation skips only the EV gate.
- **Done when:** every one of the 53 sessions has a status per variant.

**S5: Experiment runner, funnel and monthly reports.**
- **Files:** `quant/ic_v1/runner.py` (experiment = rule hash + code sha + data-manifest hash + seed + n_trials; reproducible rerun); `quant/ic_v1/reports.py` (rejection funnel, monthly frequency); a 10:00 IST cron job and a 15-min mark job in `main.py` (shadow only).
- **Tests:** two runs with the same inputs give identical output hashes; the funnel counts sum to the number of evaluations.
- **Done when:** a historical replay experiment is recorded and the report shows "0 trades, NO VALIDATED STRATEGY YET".

**S6: TRADING RULES UI.**
- **Files:** GET-only `api/routes/ic_v1.py`; a new tab in `frontend/index.html` (config viewer, profile comparison, entry log, exit log, monthly report, experiment manager); a "NO VALIDATED STRATEGY YET" banner; a caveat label on the legacy Backtest tab. Also includes the section 2 fix.
- **Tests:** API schema tests; the R4/NO_TRADE case shows no REC badge.
- **Done when:** all six panels render from real rows with no placeholder numbers.

**S7: Forecasting models and calibration.**
- **Files:** `quant/forecast/rv.py` (HAR-RV, GARCH(1,1) via scipy, EWMA; QLIKE); `quant/forecast/touch.py` (barrier/MC); `quant/forecast/stress.py` (once the label is defined); `quant/forecast/calibration.py` (Brier, log loss, reliability, ECE); a `forecast_calibration` table. Uses numpy/scipy only, because arch, statsmodels and sklearn are not installed.
- **Tests:** synthetic recovery of known parameters; no look-ahead in walk-forward fits.
- **Done when:** each model either has a passing OOS calibration row or the gate stays UNAVAILABLE, with the reason recorded.

**S8: Validation statistics.**
- **Files:** `quant/validation.py` (purged/embargoed walk-forward splitter, stationary block bootstrap, Deflated Sharpe with n_trials from the registry, CSCV PBO, regime breakdown).
- **Tests:** known-answer cases (DSR against a published example, PBO on random strategies ≈ 0.5); fewer than 30 trades returns "insufficient".
- **Done when:** reports carry CIs or "insufficient", and never a point estimate on its own.

Steps S0+ (optional, data): add scraper changes (all expiries ≤21 DTE, 10:00 tick, bid/ask capture timestamp, 1-min spot sampler); a UDiFF/legacy bhavcopy parser writing to `eod_chain`; a `vix_daily` loader.

## 8. Decisions needed from the user

1. Stop rule: does "2×credit debit" mean a liquidation debit ≥2×credit (a loss of 1×credit), or a loss of 2×credit? Today's code fires at a 3×credit debit.
2. Quote age: with no per-quote timestamp, is the snapshot exchange timestamp acceptable as quote time?
3. Strike interval: dated config record, or `listed_strike_step` from that day's chain?
4. Delta convention: the stored forward Black-76 delta on weighted-trading T, or calendar ACT/365?
5. Should an unavailable event filter reject the entry, or be logged as unavailable and skipped?
6. Stress-event label definition (VIX jump, RV regime or drawdown). This decides whether 5.7 years is enough, or whether 15–20+ years of NIFTY/VIX must be acquired.
7. Should an unavailable stress gate reject everything, or do you want a documented ablation without it?
8. Should a Tier C bhavcopy backtest (EOD entry, daily exits, modelled spreads) be accepted as a labelled approximation, or should V1 run forward paper only?
9. Should the scraper change now (all expiries ≤21 DTE, 10:00 tick, 15-min marks, bid/ask timestamps, 1-min spot)? Note that this raises NSE scrape load.
10. ADX for history: use daily ADX as a documented substitute, or log `REJECTED_FEATURE_UNAVAILABLE`?
11. Confirm that V1 shadow ledgers go in new tables, separate from the 5-row `position` table.
12. Where should the historical cost rates (STT, NSE txn, SEBI, stamp) be sourced? The pre-Oct-2024 values are not verified.
13. Should after-hours and holiday stale snapshots be excluded by a view (recommended) or deleted from the live DB?
14. Is paid minute or tick option history in scope?
