# S8 — Validation Harness (`backend/quant/validation.py`)

**Status: NO VALIDATED STRATEGY YET.** This harness exists to say, with
honest error bars, how little evidence there is. On the only real experiment
to date (5845e4d3, daily tier 2021–2026) every variant has between 0 and 6
completed trades, so every verdict is **insufficient evidence** — that is the
correct output, not a failure of the harness.

Everything here is **read-only**: `validate_experiment(bind, eid)` reads the
stored S5 rows (`experiment_run`, `experiment_session`, `rule_evaluation`,
`shadow_position`) and writes nothing. No rule version, hash or registered
content is touched, and no parameter here was chosen by looking at results.

## The Stat contract

Every number leaves the module as a `Stat`:

```
Stat(value, ci_lo, ci_hi, n, verdict, method)
```

`verdict` is never empty — it is `"ok"` (only with a value AND its CI, or a
value that is itself a probability), `"insufficient evidence (n = … <
30 completed trades)"` (same wording and threshold as
`reports.MIN_TRADES = 30`), `"not computed: …"`, or `"n = … ≥ 30 but … not
computed: …"` — a missing value or CI is never labelled plain `"ok"`,
whatever `n` is. A bare point estimate is therefore impossible by
construction: either the CI is attached or the label says why not.
`to_jsonable()` turns the tree into plain JSON for the API and the CLI.

## Components

### 1. Purged, embargoed walk-forward at the trade level

`trade_walk_forward(trades, sessions, …)` / `walk_forward_report(…)`.

- Folds are over trade **entry dates** on the experiment's session grid:
  a trade is tested in the fold whose window `[a, b)` contains its **entry**
  session — the entry decision is what out-of-sample performance certifies,
  so it must fall inside the test window.
- Training for a fold is every trade whose whole `[entry_date, exit_date]`
  interval resolved strictly before `a − embargo` sessions. Every test
  trade's interval starts at its entry `≥ a` and every training trade's
  interval ends before `a − embargo`, so **no training interval can overlap
  — or come within the embargo of — any test trade's interval**: López de
  Prado's purge (AFML ch. 7), stated against the test trades' own label
  intervals, not merely the window. A trade entered before the window but
  unresolved at `a − embargo` is purged (`n_purged_embargo`; the subset
  straddling the whole window is also counted in `n_spanning_excluded`).
- Implementation: a thin wrapper over
  `forecast.calibration.PurgedWalkForward.split(t0 = entry_idx, t1 = exit_idx)`
  (reuse, not a re-implementation), with `assert_no_leakage` plus an explicit
  assertion against each fold's test-trade intervals re-run on every fold.
- Grid edges (conservative at the boundaries too): an entry before the first
  grid session can never be tested (its decision predates the grid) and
  trains only on its true exit; an exit past the last grid session maps to
  `len(sessions)`, so the trade can never train (unresolved within the grid)
  but is still tested where its entry falls. Both cases are counted
  (`n_entry_before_grid`, `n_exit_after_grid`).
- Defaults (fixed, not tuned): `first_train_sessions = 252`,
  `test_sessions = 63` (≈ one quarter per fold), `embargo_sessions = 5`.
- The report gives per-fold stats and pooled OOS stats (each test trade
  appears in exactly one fold). Trades entering inside the first training
  window, in a fold skipped for having no prior trade, or before the grid,
  are never tested OOS and are counted in `n_never_tested`.

### 2. Stationary block bootstrap (Politis & Romano 1994)

`stationary_bootstrap_mean` / `stationary_bootstrap_sharpe`: geometric block
lengths (mean `L = max(1, n^(1/3))`), wrap-around, restart probability `1/L`,
`B = 10 000`, seed `12345`, 95 % percentile interval, on the per-trade net
P&L sequence in exit order. Labelled **"stationary block bootstrap"** to stay
distinct from `reports.circular_block_bootstrap_mean` (circular, **fixed**
block length), which is unchanged and still feeds `expectancy_ci95`.

### 3. Deflated Sharpe Ratio — exposed, not re-implemented

`reports.deflated_sharpe` already implements Bailey & López de Prado (2014)
with **trials = variants of the experiment with ≥ 2 trades**, exactly as the
S8 spec asks, so `deflated_sharpe_stats` **delegates** to it and only adds
the Stat/verdict contract. Two pure helpers exist for the known-answer test:
`expected_max_sharpe(N, V[SR])` (the SR0 expression) and
`deflated_sharpe_from_moments(sr, sr0, n, γ3, γ4)`. The known-answer test
reproduces the paper's numerical example (annualized SR 2.5, T = 1250,
N = 100, V = 0.5, γ3 = −3, γ4 = 10 → DSR ≈ 0.90; N = 46 → 0.9505; Normal
returns at N = 88 → 0.95).

### 4. PBO wrapper with an explicit insufficient verdict

`cscv_pbo` delegates to `reports.pbo_cscv` (CSCV, 16 contiguous blocks,
C(16,8) = 12 870 splits, mean monthly net P&L). **Threshold (documented):**
it needs **≥ 16 monthly rows and ≥ 2 variants with trades** — with fewer
than 16 periods the 16-block partition does not exist, and with one variant
there is no selection to overfit. Below the threshold the Stat's verdict is
an explicit `insufficient evidence: T months × N variants …`. The PBO Stat's
`n` counts **monthly periods** in the CSCV matrix, not completed trades (the
verdict and `method` both say so; do not compare it against `min_trades`).
Additionally, `validate_experiment` downgrades the PBO verdict to
`insufficient evidence` whenever **any** variant inside the selection matrix
has fewer than 30 completed trades — the frozen `< 30 → insufficient` rule
applies to the cross-variant verdict too, because the thin variant's
mostly-empty column sits inside the very selection the PBO measures.

### 5. Regime breakdown — trailing-only VIX terciles

Per-trade net P&L is bucketed by

- **entry-session India VIX tercile.** Convention (stated to rule out
  look-ahead): the VIX value of a trade is the `india_vix_daily` **close of
  the last session strictly before the entry date** (the prior close — known
  at any intraday decision time; the entry day's own close is not known at a
  10:00 or 15:00 decision). Tercile boundaries are the 33.3/66.7 percentiles
  of **all closes strictly before that trade's entry date** — trailing data
  only. Full-sample terciles would let future data move past buckets and are
  never used; a canary test multiplies all future closes by 10 and asserts
  past buckets do not move. Fewer than 60 trailing closes →
  `insufficient trailing VIX history`; no prior close → `VIX unavailable`.
- **the stored regime** at entry (`feature_snapshot.regime` via
  `reports._regime_for`), or `regime unavailable` — which is always the case
  on the daily tier, and the report says so rather than inventing a label.

Each bucket carries `n`, a stationary-bootstrap CI of the mean, a Wilson
95 % CI of the win rate, and the insufficient verdict under 30 trades.

### 6. `validate_experiment(bind, eid)`

One dict per experiment: labels and tier note, the fixed parameters, the
conventions (so the output is self-describing), per-variant
`expectancy_inr` / `sharpe_per_trade` / `win_rate` / `deflated_sharpe` /
`walk_forward` / `regimes`, the cross-variant `pbo`, and `overall_evidence`,
which is **insufficient unless some variant clears 30 completed trades**.

## Wiring

- `reports.performance(bind, eid)` gains one additive key, `"validation"`
  (the JSON form of `validate_experiment`); every pre-existing key is
  untouched. `reports.selection` gains the additive advisory key
  `"validation_evidence"`. A validation failure is reported as data
  (`{"error": …}`) and can never break the existing report.
- CLI: `python -m scripts.validation_report --db PATH --eid ID [--json OUT]`
  — opens the database with SQLite `mode=ro`, so it cannot write even by
  accident.

## Tests

`tests/test_s8_validation.py` (43 tests): the DSR paper known answers cited
above; PBO ≈ 0.5 on seeded iid noise (mean over 30 draws, observed 0.502);
stationary-bootstrap CI coverage ≈ 95 % on N(5, 2²) (observed 0.907);
planted leaking trade never reaches training and `assert_no_leakage` catches
a hand-corrupted fold; trailing-tercile look-ahead canary; under-30 trades →
insufficient everywhere (walked over every verdict in the output); end-to-end
on a tiny synthetic experiment DB, including that `performance()` kept its
keys and `validate_experiment` writes no rows.

## The real result (experiment 5845e4d3, re-run 2026-11-13 under the corrected entry-date fold scheme)

Daily tier 2021-01-01..2026-11-11, DERIVED-EOD (not a test of the intraday
rule). Completed trades: RELAXED_DAILYRESEARCH 6, BALANCED_DAILYRESEARCH 2,
STRICT_DAILYRESEARCH 1, all three primaries 0. Every variant verdict is
insufficient evidence; pooled OOS n ≤ 2; the cross-variant PBO computes
(71 months × 3 ablations) at ≈ 0.73 but its verdict is itself downgraded to
insufficient because no variant clears 30 trades; overall:
**insufficient evidence: no variant has ≥ 30 completed trades (max n = 6)**.
That is the honest summary of five years of EOD shadow history under these
gates. (The 2026-11-13 re-run under the corrected walk-forward — folds over
entry dates, purge against test-trade intervals — reproduces the same fold
and pooled OOS numbers, because every completed trade here enters and exits
one session apart, so entry- and exit-fold membership coincide.)
