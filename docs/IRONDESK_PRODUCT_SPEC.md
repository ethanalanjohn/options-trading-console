# IronDesk — product spec as the codebase commits to it

As of 2026-11-09. This is the product described **by the code**, not an aspiration. Each
bullet has a status against the current working tree and the data tier it needs.
Where a declared surface (a column, a config key, a docstring "added in M9") exists with
nothing behind it, the status is *not started* regardless of the declaration.

Status legend: **done** (works, tested, used in a real workflow) · **partial** (works with
documented gaps, or works but is not consumed) · **not started** (declared only, or absent).

## Data tiers

| Tier | What | Exists? |
|---|---|---|
| T0 | config.toml, static tables (holidays, lot size) | yes; hand-maintained |
| T1 | **Intraday own captures**: NSE option chain per (symbol, expiry) at scheduled ticks, exchange-stamped, with bid/ask/OI/volume/IV, spot and India VIX | yes since 2026-07-28; trustworthy (exchange-stamped, de-duplicated) only since 6369ed5 (2026-11-09). 54 trading days of in-session rows, 2,577 ok snapshots. No row has yet been written by the new writer during a session (first chance: Wed 2026-11-11 09:20). |
| T2 | **Daily index OHLC** history | yes: 1,416 bars 2021-02-15 → 2026-11-09 via yfinance; no provenance column |
| T3 | **Historical option EOD data** (≥ 1 year of per-expiry chains / IV surface / VIX history) for IV rank, calibration, backtests | **no**. Only T1 (8 weeks). The bhavcopy importer targets a discontinued format and nothing reads its output. |
| T4 | **Broker account data**: margins, fills, positions, tokens | **no**. Dhan/Upstox adapters are unverified and would fail; margin stubs return 0. |
| T5 | **Event calendar** (RBI, budget, elections, earnings weeks) | **no**. Table exists, 0 rows, no writer. |

---

## 1. Market data capture (`backend/feed/*`, `backend/main.py`)

| Commitment | Status | Tier |
|---|---|---|
| Fetch the NIFTY option chain for the weekly (target 5 td) and monthly (target 21 td) expiry at 15 scheduled ticks Mon–Fri, plus every 10 min 13:00–14:50 on expiry day, plus a 16:00 closing chain, plus any expiry an open position is in | **done** (main.py:570–653); jobs register for all weekdays and skip non-trading days at run time | T1 |
| Resolve expiries from the exchange's own list, calendar rules only as fallback | **done** (calendar.resolve_expiry, main.target_expiry) | T1 |
| Stamp each snapshot with the exchange's data time, not download time; never store a replay of the close as new data; one row per exchange tick per contract | **done for NSE** (main.py:178–237); **not started for Dhan/Upstox** (no `data_ts_ist`; download-time stamping, no dedup) | T1 |
| Capture bid, ask, ltp, OI, previous OI, volume, broker IV per leg; spot and India VIX per snapshot | **done** (NSE) | T1 |
| Reject empty chains / missing spot as `failed`; keep failed rows for audit | **partial**: rejection done; failed rows store no error text (only logged) and are discarded outside session hours | T1 |
| Daily OHLC history refreshed at startup and 16:00 with sanity filtering | **done** (ohlc.py, main.refresh_daily_ohlc); holiday bars from Yahoo are not dropped | T2 |
| Broker feeds (Dhan, Upstox) as primary with failover | **not started** in any usable sense: both parsers are wrong against the documented payloads, no parser tests, no runtime failover, no token refresh | T4 |
| Margin for a basket | **not started** (`MarginResult(0, "not_implemented")` in all three feeds) | T4 |
| Holiday calendar maintained from the exchange | **partial**: `NSE_HOLIDAYS` is a hand-edited set (calendar.py:73) reconciled on 2026-11-09; `add_holiday`/`remove_holiday` have no route | T0 |

## 2. Quant pipeline (`backend/quant/pipeline.py`, `black76.py`, `iv_solver.py`, `smile.py`, `forward.py`)

| Commitment | Status | Tier |
|---|---|---|
| Parity forward from the ≤ 3 nearest strikes, spot fallback | **done** | T1 |
| Own Black-76 IV per leg from the quote mid with spread/min-price filters, Newton + Brent | **done**, property-tested | T1 |
| Spline smile in log-moneyness, flat wings; smile IV where own IV is missing | **done** | T1 |
| Greeks per leg (delta, gamma, vega per 1.00 vol, theta per trading day) | **done**; unit annotation absent from the schema | T1 |
| Weekend-weighted time to expiry (`dte_eff`, weight 0.45) | **done**; the weight is a constant — calibration (`timeweight.calibrate_weekend_weight`, `calibration` table, Sunday refit) is **not started** | T1 |
| Own-vs-broker IV divergence monitoring | **partial**: logged only (pipeline.py:323); not stored, not a kill-switch input | T1 |
| Breeden–Litzenberger risk-neutral density, PoP/EV/CVaR from the smile | **partial**: `rnd.py` implemented and tested, **never called** | T1 |

## 3. Features and regime (`backend/quant/features.py`, `regime.py`, `definitions.py`)

| Commitment | Status | Tier |
|---|---|---|
| One canonical definition per metric, machine-readable, versioned, served (`/api/definitions`), with `as_of` on every market-state response | **done** (Phase 0; 31 metrics, v1.0.0) | T0 |
| ATM IV, IV rank/percentile (252 d), 20-d Yang-Zhang RV, IV−RV spread (+ z), term slope, 25Δ RR/BF (+ z), ADX, efficiency ratio, EMA trend, ret_z, expected move (VIX / straddle / model), OI walls, PCR, pin score | **done** as computed; **limitations documented** in VOLATILITY_METHODOLOGY.md (mixed time bases, VIX as the "far" leg, tenor split by DTE not contract, short history for rank/z) | T1 + T2 |
| True variance risk premium (implied variance − forecast realised variance, horizon-matched) | **not started** (planned Phase 3) | T1 (+T3 to calibrate the forecast) |
| IV rank against ≥ 1 year of history | **partial**: formula done; history is 8 weeks of own captures | needs T3 |
| Point-in-time feature history (one value per prior trading day, same tenor series, OHLC as-of snapshot time) | **done** (6369ed5) | T1 + T2 |
| Soft three-layer regime classifier R1–R8 with confidence; R7 when VRP missing | **done**; `[regimes]` config thresholds are **ignored** (regime.py:286); R6 (event) can never fire without T5 | T1, T5 for R6 |
| Event flag | **not started** (table empty, no writer) | T5 |

## 4. Strategy construction and risk classification (`strategies.py`, `risk_profile.py`, `liquidity.py`, `costs.py`)

| Commitment | Status | Tier |
|---|---|---|
| 14 structures priced from the chain with conservative fills (sell@bid, buy@ask) around the parity forward | **done** | T1 |
| Numeric risk classification from the expiry payoff: defined / unlimited (up/down/both), contractual vs theoretical max loss, breakevens, gamma/vega sign, category; name is never consulted | **done** (Phase 0, 117 tests); known edges: garbage strikes, zero-payoff touch points, partial expiry fields | T0 |
| Per-leg liquidity screen (OI, volume, spread, depth) with reasons | **done**; thresholds untested against live chains; `chain_row.liquid` column never populated | T1 |
| NSE transaction cost model (brokerage, STT, exchange, SEBI, GST, stamp) | **partial**: structure right; brokerage multiplied by lots (costs.py:47), GST missing on SEBI fee, exercise STT never applied | T0 |
| Position sizing = floor(capital × risk_per_trade / (max_loss × lot_size)) | **done** (enumerator.evaluate_candidate); with shipped config it yields 0 lots for every fly/condor | T0 |

## 5. Ranking, eligibility and recommendation (`scorer.py`, `strategy_scorer.py`, `eligibility.py`, `recommender.py`, routes `recommend.py`, `features.py:/strategy/score`, `candidates.py`)

| Commitment | Status | Tier |
|---|---|---|
| Ranking is not permission: a five-layer eligibility decision (ranking · market suitability · trade eligibility · portfolio approval · execution=PAPER_ONLY), worst-of → GREEN/AMBER/RED, portfolio NO_TRADE with reasons; thresholds in `[eligibility]` | **done** (Phase 0) on `/api/recommend` and `/api/strategy/score`; shown on the dashboard | T1 |
| Freshness judged on the chain actually being described | **done** (Phase 0 fix, `data_status(snap=)`) | T1 |
| Undefined-risk structures can never be recommended | **done** (trade layer reads `max_loss_kind`) | T0 |
| Kill switch blocks recommendations | **done** for both recommenders (portfolio layer); **not started** for position entry (`POST /positions*`) | T0 |
| One recommender | **not started**: two paths remain (14-structure composite score vs fly/condor environment score), different VRP curves, different candidate sets; they agree on trade/no-trade only | T1 |
| PoP / EV / CVaR in candidate scoring; populated `recommendation` table (`pop_rn`, `pop_rv`, `pop_emp`, `ev_*`, `cvar_5`, `edge_gap`, `margin`) | **not started** (0 rows, rnd.py unused) | T1 |
| Reward/risk dimension that accounts for probability | **not started** (`rr_score` = max_profit/(max_profit+max_loss)) | T1 |
| Candidates persisted per snapshot (enumerator docstring "cached in DB until M5") | **not started** | T1 |
| `/api/candidates` on the same primary snapshot / freshness as the rest | **not started** (own query, no stale flag) | T1 |

## 6. Tickets and the dashboard (`frontend/index.html`)

| Commitment | Status | Tier |
|---|---|---|
| Every market number labelled, with its definition and as-of time | **done** for tiles, feature vector, selector, live panel (Phase 0) | T1 |
| Ticket cards priced by the backend (`fly_ticket`/`condor_ticket` with `risk_profile`) | **not started**: cards are still built in JS (`buildTicketFromChain`, `buildCondorFromBS`), one-sided max loss, no leg timestamp | T1 |
| Lot sizing from one authority | **not started**: page uses localStorage capital/risk % (default 10%), backend uses config.toml (2%) | T0 |
| Log buttons disabled on RED/NO_TRADE, confirm on AMBER | **partial**: done when a decision is present; **fails open** when `/api/strategy/score` errors | T1 |
| "Log condor trade" logs a condor | **not started — bug**: logs an iron fly (index.html:1261, 1841) | — |
| Greeks row on the Ticket tab | **not started** (placeholders) | T1 |
| Kill-switch trigger grid reflects config | **not started** (hard-coded strings) | T0 |

## 7. Positions, marking, journal (`routes/positions.py`, `playbook.py`, `main.mark_open_positions`, `journal.py`, `importer.py`)

| Commitment | Status | Tier |
|---|---|---|
| Paper positions logged with legs, lots, credit, max loss, entry date; marked at every snapshot of the same expiry; exit rules (profit target, stop, time-weighted, time stop) evaluated and stored as alerts | **partial**: route done; marking fixed in 6369ed5 but **0 marks exist yet**; stop multiple is `loss_multiple_fly` for every strategy; three different `pct_of_stop` definitions; existing 5 positions have no `legs_json` | T1 |
| `/live` panel: current value from chain mids (or Black-76 estimate), PoP, breakevens, greeks, risk score, settlement for expired | **partial**: done for iron flies only (breakevens/fallback assume a fly); `loss_at_stop_inr` wrong by 2×; `data_ts=now` after hours; hard-coded VIX/spot fallbacks | T1 |
| Expired positions valued at settlement and flagged | **done** (6369ed5) | T2 |
| Close dialog pre-filled from the live mark; exit debit validated | **done** (6369ed5); P&L still computed client-side without costs and accepted by PATCH without validation | T1 |
| Server-side P&L with costs; journal analytics (win rate, streaks, holding) | **partial**: `/api/journal*` implemented (costs recomputed when NULL) but **not called by the page**; `ir_est` mislabelled | T0 |
| XLSX trade import | **partial**: parser done; explicit `exit_debit=0` stored as NULL; open imports lack legs/dates | T0 |

## 8. Risk and kill switch (`routes/killswitch.py`, `settings.py [risk] [killswitch]`)

| Commitment | Status | Tier |
|---|---|---|
| Manual kill switch with confirmation string, persisted | **done** | T0 |
| Automatic triggers: drawdown %, loss streak, daily loss %, model disagreement, weekend-weight bound, IV-solver fail rate | **not started** (config keys only; 0 references) | T1 + journal |
| Portfolio capital at risk, position count, expired-position exclusion | **done** (`_portfolio_summary`) | T0 |
| Portfolio budget semantics | **partial**: eligibility uses `portfolio_budget_frac` (default risk_per_trade × max_concurrent); `/killswitch/portfolio` still compares total risk to the per-trade budget | T0 |
| Vega budget per lakh, delta limit per lakh, margin utilisation max, Kelly after N trades | **not started** (config keys only) | T1 + T4 |
| Data staleness as a hard block (chains in market time; daily bars ≤ 3 sessions behind) | **done** (common.data_status) | T1 + T2 |

## 9. Backtest (`backtest.py`, `bhavcopy.py`, `routes/backtest.py`)

| Commitment | Status | Tier |
|---|---|---|
| Monthly iron-fly / iron-condor walk-forward with playbook gates and exits, persisted runs | **partial**: runs; but constant σ, flat vol, `T=dte/252`, Tuesday expiry applied to all history, close-only fills, entry-σ marks, second regime classifier, optimistic metrics; no "theoretical" label | T2 only |
| Backtest on real option prices / IV paths | **not started** (needs T3; bhavcopy path broken and unread) | T3 |
| Out-of-sample discipline | **not started** | T3 |
| Weekly refit (weekend weight, backtest regeneration) | **not started** (log line) | T1 + T3 |

## 10. Operations

| Commitment | Status | Tier |
|---|---|---|
| Localhost-only binding | **partial**: `run.sh` binds 127.0.0.1; the running process does not | — |
| Authentication | **not started** | — |
| Schema migrations | **not started** (Alembic stale, never applied; `create_all` only) | — |
| Config reload without restart; broker token rotation | **not started** (`get_settings` cached) | T4 |
| Data retention / cleanup of after-hours replay rows | **not started** (~11,000 rows, ~200 MB, left in place) | T1 |
| Health endpoint consistent with the market-time staleness model | **partial**: `data_stale` is market-time; `last_snapshot_age_seconds` is wall-clock and id-ordered | T1 |
| Tests green, each fix pinned | **done** (701 pass / 28 skip) | — |

---

## What the product is today, in one paragraph

A localhost FastAPI + SQLite + single-page app that captures the NIFTY option chain from NSE at ~15 ticks a day for two or three expiries, computes its own IVs, a feature vector and a soft regime label per snapshot, and — on the dashboard — shows an IV−RV spread, regime, expected move, two chain-priced tickets (iron fly, iron condor) and a GREEN/AMBER/RED/NO-TRADE eligibility decision with reasons. The owner can journal paper trades, see a live mark on open flies, and run a theoretical constant-vol backtest on index closes. There is no broker connectivity, no margin, no historical option data, no probability-of-profit in candidate ranking, no automatic kill-switch trigger, and the two recommendation engines are still separate. With the shipped risk config the decision is NO TRADE on every short-premium structure because one lot exceeds the per-trade budget.
