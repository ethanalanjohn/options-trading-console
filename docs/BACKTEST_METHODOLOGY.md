# IRON_CONDOR_V1 — Backtest Methodology

**Status: NO VALIDATED STRATEGY YET.** This describes how an experiment is run and reported. It is not a claim that any variant works. The E1 runs (see [RULE_VARIANT_COMPARISON.md](RULE_VARIANT_COMPARISON.md) §5) produced 0 approvals and 0 trades.

Every statement below was checked against the code named next to it. The rule definition itself is in [STRATEGY_V1_SPECIFICATION.md](STRATEGY_V1_SPECIFICATION.md). Fill and cost assumptions are in [EXECUTION_ASSUMPTIONS.md](EXECUTION_ASSUMPTIONS.md).

## 1. What one run is

`backend/rules/experiment.py::run_experiment`, started by the CLI (`python -m scripts.run_experiment`) or by `POST /api/experiments` (one run at a time, under a lock; a second POST while it runs gets 409).

- **One new `experiment_run` row** with a fresh uuid4 id. SQLite triggers refuse DELETE, and once a run is `completed` or `failed` none of its columns can change (`backend/rules/models.py`, `_EXP_TRIGGERS`).
- **Recorded on the run, for reproducibility:**
  - `code_git_sha`: `.git` HEAD. Uncommitted working-tree changes are **not** captured, and the run's `config_json.code_note` says so.
  - `rule_versions_json`: rule_id, version, content hash, template hash and kind of every variant.
  - `data_tier`, `result_label`, `date_from`, `date_to`.
  - `data_sources_json`: the tables read and their row counts in range.
  - `cost_schedule_version`: the dated cost schedule id plus the sha256 of `costs_in_fo.toml`.
  - `forecaster_versions_json`: the RV forecaster refs and the event-calendar source.
  - `starting_equity_inr` and `equity_source`.
- **Write transactions (Review-B):** the run never holds a write transaction across sessions or across an evaluation: each variant is evaluated with no write pending and its rows are committed at once (milliseconds), on a connection with `PRAGMA busy_timeout` 30 000 ms, so the live app's snapshot writes are not blocked. The failure handler marks only the run row this call created.
- **Starting equity is never implicit.** It must be passed (`--equity`, or `equity` in the POST body, with an optional `equity_source`) or set in the rules toml `[experiment]`. Otherwise the run is refused (`resolve_equity`). `config.toml [risk].capital` is never used silently.
- The Trading Rules tab, section F, shows all of these fields for a selected run and links the CSV/XLSX exports.

## 2. Sessions and evaluations

- **Sessions:**
  - Daily tier: the bhavcopy trade dates, plus `feed.calendar` trading days in the years whose holiday list is complete (2025, 2026).
  - Live tier: days with an ok `chain_snapshot`, plus calendar trading days.
  - A calendar trading day without data is still a session. It is recorded in `experiment_session` with `data_present = 0` and the reason.
- **Variants:** by default every registered primary and ablation (12 in version 1). The DAILYRESEARCH research family (§3.3) runs only when named with `--rules`.
- **One evaluation per variant per session** (`rule_evaluation`, mode `backtest`). Each row is APPROVED or one specific `REJECTED_*`. Every gate's state is stored in `metrics_json`, including the gates after the first failure.
- **Independent ledgers:** one `shadow_ledger` per variant. They all start from the same equity. A trade in one variant never changes another variant's equity, open risk or one-open-position check (`ledger.py`, `AGGREGATE_SCOPE = "per_variant_ledger"`).

## 3. Data tiers

| Tier | Source | Label | What it can say |
|---|---|---|---|
| `daily` → `TIER_B_DAILY` | NSE F&O bhavcopy (`fo_bhavcopy_row`) | **DERIVED-EOD** on every evaluation, position, mark and report | A rejection funnel. It is not execution-grade and not a test of the intraday 10:00 rule |
| `live` → `TIER_B_SNAPSHOT` | stored level-1 chain snapshots (`chain_snapshot`, `chain_row`) | no result label (`result_label` is NULL); reports carry the tier note "level-1 top of book sampled ~15–30 min apart" | The 10:00 snapshot rule, only on days the collector captured the selected expiry |

### 3.1 Daily tier (DERIVED-EOD)

- **Decision on day d** uses d's bhavcopy closes (`select.BhavcopyAdapter`). IV comes from the d−1 closes and the RV forecast from bars dated before d. The evaluator still records the decision instant as 10:00, because it requires the template time.
- **Execution:** an APPROVED entry fills at the **next session's traded closes** of the same four contracts (`DailyProvider.execute`).
  - The entry is refused, with no substitution and no later day, if any leg has no traded close on that session, if that session has no data, or if that session is on or after the time-exit session.
  - It is also refused if the exchange-printed lot on the execution session differs from the decision's lot, or if the net credit at those closes is not positive.
  - An approval waiting for execution counts as open at the next decision (`REJECTED_ALREADY_OPEN`).
- **Marks:** each later session's closes (`DailyProvider.marks_for`), labelled DERIVED-EOD.
- **Order within a session:** decision → execute the previous session's approval at this close → mark earlier positions at this close.
- **Under version 1 no daily evaluation can be APPROVED.** Gate 3 needs an exchange quote stamp and gate 5 needs bid/ask, and the bhavcopy has neither. The execution path is exercised only in tests, with a test-double evaluator that forces approvals (`tests/test_s5_experiment.py::ForceApprove`).

### 3.2 Live tier (10:00 snapshot rule)

- **Decision:** at 10:00:00 IST on the snapshot chain (`select.LiveSnapshotAdapter`).
- **Fill:** an APPROVED entry fills at the decision snapshot's quotes: sell at bid, buy at ask (`LiveProvider.execute`). Gate 3 (I6) has already required those quotes to be stamped at or after 10:00 and no more than 60 s later.
- **Marks:** every later ok snapshot of the position's expiry. Marks stamped before 10:00 are applied before the decision and the rest after it.
- **Paper job:** `backend/rules/paper.py` applies the same rule every trading day in mode `paper` (scheduler ids `v1paper_eval` at 10:00 IST and `v1paper_mark_HHMM` on the 15-minute grid). The latest paper decision per variant is on the Trading Rules tab's "Today" card (`GET /api/paper/latest`).

### 3.3 DAILYRESEARCH research family (daily tier only)

`IRON_CONDOR_V1_<P>_DAILYRESEARCH` replaces, on TIER_B_DAILY only, the quote-based data-quality and liquidity checks with the traded-leg rule (R1), prices legs at traded closes with a per-leg spread haircut against us on entry and exit, switches off the adx15/stress/touch/EV gates (R2) and uses the year-complete coverage rule for UNION_BUDGET and IN_ELECTION_RESULT (R3). Everything else (DTE, strikes, wings, sizing, costs, exits, next-session execution, no look-ahead) is the primaries'. Results are DERIVED-EOD and **not execution-grade**; the selection criteria in §6 already exclude DERIVED-EOD runs from "CANDIDATE FOR REVIEW". Details: STRATEGY_V1_SPECIFICATION.md §11.

## 4. No look-ahead

- The decision for d reads no bhavcopy row dated after d. The only later rows that are read are the next session's closes of an approved entry's four contracts, which are its execution price.
- The RV forecasters are fitted only on bars dated before d. HAR trains only on origins whose whole target window ends before d.
- Events count only if `known_at` ≤ the decision instant and they had not been withdrawn by then.
- The exchange **session list** (dates only, used for the holding horizon and the event window) is treated as known in advance, because NSE publishes its holiday calendar before the year starts.
- Tests: a spy that records every bhavcopy query, and a perturbation test that changes every row after a cut-off and checks that nothing up to the cut-off changes (`tests/test_s5_experiment.py::TestNoLookAhead`).

## 5. Exits and unresolved positions

- The exits are the template's, identical for every variant (`backend/rules/exits.py`): stop A, stop B, profit target, time exit and emergency. Within one mark the order of precedence is emergency > stop > time > profit target.
- **Incomplete mark:** if any leg lacks an executable price, that mark gives no exit decision and the missing legs are recorded. Nothing is interpolated.
- **Unresolved:** a position still open on or after its expiry date is marked `unresolved`. It is never closed at a made-up price, and the reports exclude it from completed trades and count it separately.
- Every mark is stored in `shadow_mark` with its full decision in `detail_json`. The Trading Rules tab, section D, lists them (`GET /api/experiments/{id}/exits`, `GET /api/paper/exits`).

## 6. Reports (`backend/rules/reports.py`, read-only)

All of them are computed from stored rows and carry the run's data tier, result label and tier note.

- **Funnel:** sessions → evaluations → sessions with data → gates 1–14 in evaluator order → APPROVED → entered. A session survives a gate only while every gate so far is `passed` or `disabled`. The funnel also gives status counts, first-failed-gate counts and per-gate state counts.
- **Frequency:** approvals, entries and completed trades. Trades per month are averaged over every month of the range, with zero months included. It also gives active months, the longest gap in sessions, the holding time and the `REJECTED_ALREADY_OPEN` count.
- **Monthly:** per variant per calendar month.
- **Performance:** a completed trade is a closed position with a known net P&L.
  - Total return, net expectancy, profit factor and win rate.
  - Sharpe, Sortino, CAGR and Calmar on the realised-equity session curve (252 sessions per year).
  - Maximum drawdown and its duration.
  - Historical 95 % VaR and ES per trade, the worst trade, the longest losing streak, cost totals (entry and exit) and return on allocated risk (Σ net / Σ contractual max loss).
  - **Bootstrap CI** of expectancy: circular block bootstrap, block length ⌈n^(1/3)⌉, B = 10 000, seed 12345, 95 % percentile interval. Not computed when n < 2.
  - **Regime breakdown** from the `feature_snapshot.regime` label at entry, or "regime unavailable". The daily tier has no `feature_snapshot`, so it always shows "regime unavailable".
  - **Deflated Sharpe** (Bailey & López de Prado 2014; trials = variants with at least 2 trades) and **PBO** (CSCV, 16 blocks, months × variants). Each states explicitly when it was not computed.
  - The formulas are in the module docstring.
- **Minimum sample:** fewer than 30 completed trades gives "insufficient evidence (n = … < 30 completed trades)". This appears on the variant's card in section B.
- **Selection (Part 10):** advisory only, and `promoted` is always `false`.
  - Best risk-adjusted, capital preservation and most active are picked only among variants with at least 30 trades.
  - **Overall** is "CANDIDATE FOR REVIEW" only if a variant is eligible, the lower bound of its bootstrap CI is above 0, its DSR is at least 0.95, its PBO is below 0.5 (when computed) and the result is not DERIVED-EOD. Otherwise the overall result is **NO VALIDATED STRATEGY YET**, with the reasons listed. These criteria are a proposed implementation choice.
  - Nothing is ever enabled or traded from this output.
- **Export:** CSV (performance, frequency, funnel, trades) and XLSX when openpyxl is installed.

## 7. What the UI shows and does not do

The Trading Rules tab (`frontend/index.html`, `page-rules`) only reads these endpoints. It formats numbers and lays them out; it computes no statistic. The fees on each card are shown as entry and exit separately, exactly as the API returns them. Its one write is `POST /api/experiments`, which needs an explicit starting equity and creates a new run. `tests/test_trading_rules_ui.py` checks this at source level.

## 8. Known limits

- Under version 1 both tiers stop at gate 3 on the stored data (E1, §5 of RULE_VARIANT_COMPARISON.md). No performance statistic has been computed on real data. The reports, bootstrap, DSR/PBO and selection are exercised only on fixtures.
- `code_git_sha` does not capture uncommitted changes.
- Reports recompute from all of a run's stored rows on every request. On the 2021–2026 daily runs (17,316 evaluations) the performance endpoint is the slowest page to load.
