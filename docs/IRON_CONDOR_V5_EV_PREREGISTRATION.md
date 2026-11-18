# IRON_CONDOR_V1 v5 — expected-value report: pre-registration (FROZEN 2026-11-18)

**Purpose.** The user's decision of 2026-11-18: "drop the stress touch expected value and just give
me an expected value for each strategy based on all the other rules and simulation". This file fixes,
before any number exists, the ONE simulation that produces it. It is **descriptive only**: no rule, threshold, profile or version may be changed because of its result
(standing constraint: "THE SYSTEM MUST NEVER CHANGE ITS RULES TO MAKE A HISTORICAL BACKTEST LOOK
BETTER"). Nothing is promoted; paper only. `scripts/v5_ev_report.py` pins this file's sha256 and
runs only from a clean tree with this file and the code committed.

**Run (exactly one).** Two experiments, existing runner
(`backend.rules.experiment.run_experiment`, tier `daily`), one `run_key` (sha256 of this file, code,
HEAD, rule hashes, DB facts, end date, accepted pending assumptions), experiment ids `v5ev-<run_key>-v5` / `-v4`. Each run is recorded before it starts in the tracked,
append-only ledger `docs/V5_EV_RUN.json`, committed after it. **The first completed run is binding.**
A later run (crash, data fix) needs `--rerun-reason`, is appended, and is reported next to the
binding run, never instead of it.

| Item | Fixed value |
|---|---|
| Rules | `IRON_CONDOR_V1_{RELAXED,BALANCED,STRICT}_DAILYRESEARCH@5`; comparison: the same three `@4` (same code path) |
| Data tier | TIER_B_DAILY, bhavcopy EOD traded closes (DERIVED-EOD, not execution-grade); IV from the previous session's closes (existing daily convention) |
| Range | **2021-01-01 .. 2026-11-18** (fixed: last NIFTY bhavcopy date at freeze; a DB ending earlier is refused) |
| ADX15 | not computable on daily data: off in DAILYRESEARCH; this is NOT a test of the 15-min trend filter |
| Research assumptions | R1 (traded legs, 5 % / 0.05-pt per-leg haircut against us), R2 (v4: adx15 / stress / touch / EV off), R3 (budget / election coverage): **APPROVED**. **R2_V5 (v5: adx15 off): APPROVED 2026-11-18** in approvals.toml (hashed status stays PROPOSED_RESEARCH_ASSUMPTION_PENDING_USER). If not approved, refused unless `--accept-pending-assumption` (in run_key and header) |
| Costs | the existing dated cost model (`costs_in_fo.toml`); gate 7 is unavailable before its first fully covered date (2023-04-01), so trades start there |
| Sizing | v3+ rule: 25 % of equity max loss per trade and aggregate, on ₹2,00,000 starting equity |
| Exits | template's (50 % target, stops A / B, 15:00 time exit; emergency rule cannot fire, A17) |

**Metrics, per profile and version.** Completed trades (n); **trades per month = entries / months
from 2023-04-01 to the end date** (no entry can open earlier), with entries / all months of the range
also shown, labelled; **EV = mean net P&L per completed trade, INR, after costs**; EV per lot (mean of
net / lots); median; win rate; average win / loss; worst trade; total net P&L; max drawdown (INR, fraction); 95 % CI of EV by stationary bootstrap (`quant/validation.py
stationary_bootstrap_mean`, B = 10 000, seed 12345). Open / unresolved positions at the end are counted, excluded. **n < 30 → labelled "INSUFFICIENT EVIDENCE"**; no p-value, ranking, selection or
deflated statistic.

**Already seen before freezing (disclosed).** Session-matched short-strike premiums on the v4 paper
days, by the earlier draft computation: 2026-11-12 +0.86, 11-16 +0.20, 11-17 +0.49, 11-18 +1.13 vol pts;
by the implemented v5 code: +0.99, +0.24, +0.47, +1.13 (11-18: raw −0.62, ATM −1.04 → +0.66). v5 on
2026-11-18, snapshot 16090 (DB copy): primaries REJECTED_ADX (ADX15 35.35), NOADX15 APPROVED. On the ATM measure over 859 backtest days an
approximate average clock bias of +1.15 vol pts, BALANCED pass rate ≈ 13 % → ≈ 25 % at 0.5. The HAR
OOS over-forecast bias (+1.54 / +1.49 / +1.77 vol pts on the v1 / h10 / h5 horizons, yearly +1.1 to
+2.7). The NSE / VIX cross-checks (short-strike NSE IV 14.72 / 14.08 vs 14.83 / 13.96 recomputed;
India VIX 15.6 vs 15.73 rebuilt). The version-1 runs of `docs/RULE_VARIANT_COMPARISON.md` §5 (E1: 0
trades) and §5.5 (E2, DAILYRESEARCH@1: 6 / 2 / 1 trades), and the 9 completed v1 DAILYRESEARCH
trades of run 5845e4d3 (ATM, 10:00) and their P&L. The R / daily_ohlc date mismatches
2021-03-30, 2025-02-01 (v5 gate unavailable on windows containing them, A17). No v4 or v5 backtest,
P&L, trade count or win rate has been computed.
