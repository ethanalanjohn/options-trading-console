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
| `daily` → `TIER_B_DAILY` | NSE F&O bhavcopy (`fo_bhavcopy_row`) | **DERIVED-EOD** on every evaluation, position, mark and report | A rejection funnel. It is not execution-grade and not a test of the intraday decision-time rule (10:00 in version 1; 15:00 in versions 2–6) |
| `live` → `TIER_B_SNAPSHOT` | stored level-1 chain snapshots (`chain_snapshot`, `chain_row`) | no result label (`result_label` is NULL); reports carry the tier note "level-1 top of book sampled ~15–30 min apart" | The decision-time snapshot rule (10:00 in version 1; 15:00 in versions 2–6), only on days the collector captured the selected expiry |

### 3.1 Daily tier (DERIVED-EOD)

- **Decision on day d** uses d's bhavcopy closes (`select.BhavcopyAdapter`). IV comes from the d−1 closes and the RV forecast from bars dated before d. The evaluator still records the decision instant as the template time (10:00 in version 1; 15:00 in versions 2–6, templates `IC_V1_T2`–`T6`), because it requires it.
- **Execution:** an APPROVED entry fills at the **next session's traded closes** of the same four contracts (`DailyProvider.execute`).
  - The entry is refused, with no substitution and no later day, if any leg has no traded close on that session, if that session has no data, or if that session is on or after the time-exit session.
  - It is also refused if the exchange-printed lot on the execution session differs from the decision's lot, or if the net credit at those closes is not positive.
  - An approval waiting for execution counts as open at the next decision (`REJECTED_ALREADY_OPEN`).
- **Marks:** each later session's closes (`DailyProvider.marks_for`), labelled DERIVED-EOD.
- **Order within a session:** decision → execute the previous session's approval at this close → mark earlier positions at this close.
- **Under version 1 no daily evaluation can be APPROVED.** Gate 3 needs an exchange quote stamp and gate 5 needs bid/ask, and the bhavcopy has neither. The execution path is exercised only in tests, with a test-double evaluator that forces approvals (`tests/test_s5_experiment.py::ForceApprove`).

### 3.2 Live tier (decision-time snapshot rule)

The decision time is the rule version's template `entry.decision_time`: 10:00:00 IST in version 1, 15:00:00 IST in versions 2–6 (`iron_condor_v1.toml`; an operational change, not performance-driven). The bullets below say "the decision time" for that instant.

- **Decision:** at the decision time on the snapshot chain (`select.LiveSnapshotAdapter`).
- **Fill:** an APPROVED entry fills at the decision snapshot's quotes: sell at bid, buy at ask (`LiveProvider.execute`). Gate 3 (I6) has already required those quotes to be stamped at or after the decision time and no more than 60 s later (240 s for rule version 6, A18; staleness stays 60 s).
- **Marks:** every later ok snapshot of the position's expiry. Marks stamped before the decision time are applied before the decision and the rest after it.
- **Paper job:** `backend/rules/paper.py` applies the same rule every trading day in mode `paper` (scheduler ids `v1paper_eval` at the paper rule version's decision time, 15:00 IST for the current `paper_rule_version = 6` (`paper.decision_hm`; 10:00 under version 1), and `v1paper_mark_HHMM` on the 15-minute grid). The latest paper decision per variant is on the Trading Rules tab's "Today" card (`GET /api/paper/latest`).

### 3.3 DAILYRESEARCH research family (daily tier only)

`IRON_CONDOR_V1_<P>_DAILYRESEARCH` replaces, on TIER_B_DAILY only, the quote-based data-quality and liquidity checks with the traded-leg rule (R1), prices legs at traded closes with a per-leg spread haircut against us on entry and exit, switches off the adx15/stress/touch/EV gates (R2) and uses the year-complete coverage rule for UNION_BUDGET and IN_ELECTION_RESULT (R3). Everything else (DTE, strikes, wings, sizing, costs, exits, next-session execution, no look-ahead) is the primaries'. Results are DERIVED-EOD and **not execution-grade**; the selection criteria in §6 already exclude DERIVED-EOD runs from "CANDIDATE FOR REVIEW". Details: STRATEGY_V1_SPECIFICATION.md §11.

## 4. No look-ahead

- The decision for d reads no bhavcopy row dated after d. The only later rows that are read are the next session's closes of an approved entry's four contracts, which are its execution price.
- The RV forecasters are fitted only on bars dated before d. HAR trains only on origins whose whole target window ends before d.
- Events count only if `known_at` ≤ the decision instant and they had not been withdrawn by then.
- The exchange **session list** (dates only, used for the holding horizon and the event window) is treated as known in advance, because NSE publishes its holiday calendar before the year starts.
- Schedule documents, including the NO-EVENT-DUE ones in §4.1, give coverage only from their `published_at`. A backtest decision earlier than that instant sees the day as uncovered.

### 4.1 Event-calendar coverage: NO-EVENT-DUE documents (2026-11-12)

The user's decision (b) of 2026-11-12: *a period counts as covered for an event type when a cited source shows no such event was due. A surprise or announced date is still added when known.* This is calendar data in `event_calendar_seed.toml`, not a rule change: no rule hash changes. Each document is an ordinary `[[schedule_docs]]` row whose title starts with `NO-EVENT-DUE:`. It is generated by `research/event_sources/build_seed.py` (NO-EVENT-DUE part: `research/event_sources/nodue_docs.py`) from the pages saved in the repo under `research/event_sources/nodue/`, and the build aborts if a quoted phrase is missing. `tests/test_event_sources.py` re-derives the 9 rows from those pages and checks each saved file against `research/event_sources/SOURCES.sha256` (which also lists, by sha256, the larger source trees for the other event types that are not kept in the repo). It adds coverage only, never an event. Its `known_at` is the PIB *Posted On* time of the page that made the period determinable.

| Type | Document (source_url) | known_at (IST) | Covers | Basis |
|---|---|---|---|---|
| IN_ELECTION_RESULT | [PIB 1573018](https://www.pib.gov.in/PressReleaseIframePage.aspx?PRID=1573018&reg=3&lang=1): Cabinet summons the 17th Lok Sabha for 17 Jun 2019 | 2019-05-31 20:39 | 2019-05-31 .. 2023-12-15 | duration to 2024-06-16 (art. 83(2)); no notification before 2023-12-16 (RP Act s. 14(2)) |
| IN_ELECTION_RESULT | [PIB 2024630](https://www.pib.gov.in/PressReleaseIframePage.aspx?PRID=2024630&reg=3&lang=1): first session of the 18th Lok Sabha from 24 Jun 2024 | 2024-06-12 13:42 | 2024-06-07 .. 2028-12-22 | duration to 2029-06-23; no notification before 2028-12-23 |
| UNION_BUDGET | [PIB 1601475](https://www.pib.gov.in/PressReleaseIframePage.aspx?PRID=1601475&reg=3&lang=1) Budget 2020-21 | 2020-02-01 14:52 | 2020-02-02 .. 2021-01-31 | 1-Feb convention (art. 112(1) only requires a statement for every year) |
| UNION_BUDGET | [PIB 1693907](https://www.pib.gov.in/PressReleaseIframePage.aspx?PRID=1693907&reg=3&lang=1) Budget 2021-22 | 2021-02-01 14:07 | 2021-02-02 .. 2022-01-31 | 〃 |
| UNION_BUDGET | [PIB 1794167](https://www.pib.gov.in/PressReleaseIframePage.aspx?PRID=1794167&reg=3&lang=1) Budget 2022-23 | 2022-02-01 13:19 | 2022-02-02 .. 2023-01-31 | 〃 |
| UNION_BUDGET | [PIB 1895315](https://www.pib.gov.in/PressReleaseIframePage.aspx?PRID=1895315&reg=3&lang=1) Budget 2023-24 | 2023-02-01 13:35 | 2023-02-02 .. 2024-01-31 | 〃 (the 2024 interim budget was also 1 Feb) |
| UNION_BUDGET | [PIB 2035563](https://www.pib.gov.in/PressReleaseIframePage.aspx?PRID=2035563&reg=3&lang=1) full Budget 2024-25 (23 Jul 2024) | 2024-07-23 12:44 | 2024-07-24 .. 2025-01-31 | 〃 |
| UNION_BUDGET | [PIB 2098352](https://www.pib.gov.in/PressReleaseIframePage.aspx?PRID=2098352&reg=3&lang=1) Budget 2025-26 | 2025-02-01 13:31 | 2025-02-02 .. 2026-01-31 | 〃 |
| UNION_BUDGET | [PIB 2221458](https://www.pib.gov.in/PressReleaseIframePage.aspx?PRID=2221458&reg=3&lang=1) Budget 2026-27 | 2026-02-01 13:14 | 2026-02-02 .. 2027-01-31 | 〃 |

Supporting texts (saved and phrase-checked):
- Constitution of India, Legislative Department edition as on 9 Sep 2020, [PDF](https://cdnbbsr.s3waas.gov.in/s3978d76676f5e7918f81d28e7d092ca0d/uploads/2021/09/2021092040.pdf): art. 83(2) (the House "shall continue for five years from the date appointed for its first meeting and no longer"), art. 85(2)(b) (dissolution) and art. 112(1) (an annual financial statement "in respect of every financial year"). Art. 112(1) neither limits the number of statements (FY2024-25 had an interim and a full one) nor fixes a date: the "no budget before the next 1 February" coverage rests on the 1-February convention below, not on art. 112(1).
- Representation of the People Act 1951 s. 14(2) proviso, [PDF](https://www.ceo.kerala.gov.in/ceokerala/backend/public/uploads/pdfs/representation-of-the-people-acti-1951.pdf): no notification "earlier than six months prior to the date on which the duration of that House would expire".
- Expiry convention (five years from the first meeting ends the day before the anniversary): ECI Press Note [ECI/PN/23/2019](https://www.eci.gov.in/eci-backend/public/uploads/monthly_2019_03/PN-23_pdf.978cf90278cfd05f7119ca0ec6810f34), "The five-year term of the 16th Lok Sabha is due to expire on 03rd June, 2019". The 16th Lok Sabha first met on 4 Jun 2014. The ECI host refuses direct download; the PDF was read through a fetch service and is cited but not saved.
- The 1-February convention: Cabinet decision of 21 Sep 2016, [PIB relid 150987](https://www.pib.gov.in/newsite/PrintRelease.aspx?relid=150987), which advanced the budget "from the last day of February". [PIB *Budgetary Reforms*](https://static.pib.gov.in/WriteReadData/specificdocs/documents/2021/sep/Budgetaryenglish%20.pdf) (2021): "On February 1, 2017, when India's budget for the new financial year was presented …". In the seeded years every budget was presented on 1 February: 2020–2023, 2025, 2026 and the 2024 interim budget, each with a cited PIB page. The exception is the post-election full budget of 23 Jul 2024. (Background, not seeded: 2017–2019 were also 1 February, and the 2019 post-election full budget was 5 Jul 2019 per [PIB 1598118](https://www.pib.gov.in/PressReleasePage.aspx?PRID=1598118).) The 2016 release itself says only "a suitable date". "1 February" is the user-approved convention, not a statutory date.

Provenance in run records: `experiment_run` (data_sources / forecaster_versions) and shadow rows record the calendar as `event_calendar_v1 table (<n> events, <m> schedule docs, calendar sha256 <16 hex>)`, or for the toml fallback the seed file's sha256 plus the same counts and digest. The digest covers every field that changes coverage or event outcomes (doc id, type, published_at, covers_from/to; event type, date, time, known_at, doc, withdrawn_at). Seeding the 9 NO-EVENT-DUE documents adds 0 events but changes the doc count and the digest, so runs before and after seeding can be told apart. Runs recorded before this change carry only `(<n> events)`.

Deliberately left uncovered:
- **UNION_BUDGET 2024-02-10 .. 2024-07-05.** After the interim budget, the full budget's date was not determinable until PIB 2031304.
- **IN_ELECTION_RESULT 2023-12-16 .. 2024-03-15.** The general election was due but not yet scheduled.
- Both stay `REJECTED_EVENT_RISK` (calendar incomplete) for the primaries.

Not covered by these documents:
- A premature Lok Sabha dissolution (art. 85(2)(b)), or a Union Budget moved away from 1 February. These are the "surprise" cases of decision (b); the ECI schedule or the budget announcement must be seeded as an event when it is published. Until then the gate would treat the period as covered.
- State assembly elections. They are not in the taxonomy (D2 scope note in `events.toml`), so nothing is claimed for them.

Static coverage (`coverage_table`) after the addition:
- UNION_BUDGET is complete in 2021, 2022, 2023, 2025 and 2026, and partial in 2024.
- IN_ELECTION_RESULT is complete in 2021, 2022, 2025 and 2026, and partial in 2023 and 2024.
- R3 (DAILYRESEARCH year-complete) is unchanged; it simply finds most spans already covered.
- **Consequence for backtests:** primary-family backtests over 2021–2026 now pass the coverage check on many more sessions, so earlier rejection funnels (which showed calendar-incomplete everywhere outside 2024) are not comparable with runs made after the seeding.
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

## 9. S8 — Validation harness (additive)

`backend/quant/validation.py` adds an out-of-sample and robustness layer on
top of the §6 reports. It is read-only, reuses the existing machinery
(`reports.deflated_sharpe`, `reports.pbo_cscv`,
`forecast.calibration.PurgedWalkForward`) rather than re-implementing it, and
returns **every number as a `Stat` (value, ci_lo, ci_hi, n, verdict)** so a
point estimate can never appear without its CI or an insufficient label. Full
specification and conventions: [S8_VALIDATION.md](S8_VALIDATION.md).

- **Purged, embargoed walk-forward at the trade level:** folds over trade
  entry dates on the session grid (OOS = entry decisions inside the test
  window); training only from trades whose `[entry, exit]` interval resolved
  before test start − embargo, so no training interval overlaps — or comes
  within the embargo of — any test trade's interval (López de Prado's
  purge); 5-session embargo; defaults 252 training sessions, 63-session
  folds. Per-fold and pooled OOS stats.
- **Stationary block bootstrap** (Politis & Romano 1994; geometric blocks,
  mean length `n^(1/3)`, B = 10 000, seed 12345) for expectancy and per-trade
  Sharpe CIs — labelled distinctly from the §6 circular fixed-block
  bootstrap, which is unchanged.
- **Deflated Sharpe / PBO:** delegated to the §6 implementations (trials =
  variants with ≥ 2 trades; CSCV 16 blocks). The PBO wrapper states its
  threshold explicitly: under 16 months × 2 variants the verdict is
  insufficient, not a number. The PBO Stat's `n` counts monthly periods, not
  trades (stated in its verdict and method), and the verdict is downgraded
  to insufficient whenever any variant inside the CSCV selection matrix has
  fewer than 30 completed trades.
- **Regime breakdown without look-ahead:** per-trade P&L by entry-session
  India VIX tercile, where the VIX value is the prior session's close and the
  tercile boundaries come from **trailing closes only** (full-sample terciles
  would be look-ahead); plus the stored `feature_snapshot` regime, which on
  the daily tier is always "regime unavailable" and is reported as such.
- **Minimum sample, everywhere:** fewer than 30 completed trades →
  "insufficient evidence" on every stat, every bucket, every fold and the
  overall verdict.
- **Wiring:** `performance()` gains the additive `validation` sub-dict and
  `selection()` the additive advisory `validation_evidence`; no existing key
  changed. CLI: `python -m scripts.validation_report --db PATH --eid ID`
  (opens the DB read-only).
- **Known-answer tests** (`tests/test_s8_validation.py`): the Bailey &
  López de Prado (2014) numerical example (DSR 0.90 / 0.9505 / 0.95), PBO
  ≈ 0.5 on iid noise, bootstrap CI coverage on a known distribution, a
  planted leaking trade, and a look-ahead canary on the terciles.
- **Real output to date:** on the 2021–2026 daily experiment every variant
  has ≤ 6 completed trades, so the harness's honest answer is insufficient
  evidence across the board (§8 still stands: no performance statistic has
  validated anything).
