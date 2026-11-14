# IronDesk — architecture

As of 2026-11-09 (Phase 0). Section 1–4 describe the tree as it is; section 5 is the
target shape for later phases and names the seams where new modules plug in.

---

## 1. Module map

```
backend/
  main.py            FastAPI app, lifespan (create_all, feed, scheduler), snapshot writer,
                     position marking, OHLC refresh, admin routes      (851 lines)
  settings.py        pydantic models for config.toml; get_settings() lru_cached
  feed/
    base.py          BrokerFeed Protocol; ChainSnapshot / OptionLeg contract (data_ts_ist, mid rule)
    calendar.py      NSE holidays, trading days, expiry resolution, dte_effective, market clock
    nse_scrape.py    the live provider (chain, spot, VIX, expiries, today_ohlc, exchange timestamp)
    ohlc.py          yfinance daily bars + clean_daily_bars
    dhan.py, upstox.py   unverified adapters (see CURRENT_STATE §2)
    ratelimit.py     TokenBucket
    __init__.py      build_feed / get_active_feed / set_active_feed (process-global)
  db/
    models.py        12 tables + 3 history tables (fo_bhavcopy_row, bhavcopy_file_log,
                     india_vix_daily; H1, additive); session.py (SQLite WAL, FK on); migrations/ (stale, unused)
  quant/
    pipeline.py      compute_quant_for_snapshot: forward → iv_own → smile → greeks → features → regime
    pricing.py       THE pricing engine (Phase 1): PricingInputs → PricingResult, price_legs,
                     aggregate_greeks (leg sign applied once), time_to_expiry (two clocks),
                     forward (parity → carry → spot), implied_vol(s), validate_greeks_fd,
                     CONVENTIONS / pricing_meta.  Every other module prices through it.
    black76.py       numerical kernel only (imported by pricing.py and iv_solver.py)
    contracts.py     CONTRACT SPECS (Phase 1, step 2): ContractSpec per symbol read from
                     config.toml [contracts.<SYMBOL>] + dated [[history]] records
                     (lot_size, strike_step, tick_size, expiry_weekday, settlement_time,
                     settlement/exercise style, multiplier, currency).  spec_for(symbol,
                     as_of) → the spec in force on a date; lot_size_for / strike_step_for /
                     … refuse (ContractSpecError) when config does not state a fact.
                     The only strike rounding: nearest_listed_strike (chain builders,
                     features ATM, liquidity) and round_to_strike (backtest, /live
                     no-legs fallback).  [risk].lot_size is a deprecated alias synced
                     from it.  Served by GET /api/contracts.
    iv_solver.py smile.py forward.py realized.py   pricing primitives behind the engine
    features.py      compute_features (pure) ; regime.py classify_regime (pure, soft, 3 layers)
    definitions.py   metric registry + canonical formulas (Phase 0)
    strategies.py    14 builders, _evaluate (fills, payoff, greeks, RiskProfile)
    risk_profile.py  classify_structure: payoff-based defined/undefined risk (Phase 0)
    liquidity.py costs.py   per-leg screen; NSE cost model
    enumerator.py    evaluate_candidate (liquidity + sizing + cost) / enumerate_candidates
    scorer.py        composite 0–100 (vrp, regime affinity, liquidity, reward/risk, delta)
    strategy_scorer.py   fly-vs-condor environment score (separate path)
    eligibility.py   five-layer trade/no-trade decision (Phase 0)
    recommender.py   build_recommendation: enumerate → score → evaluate → decide
    expiry_compare.py  S2: the same tickets/sizer/gate for EVERY fresh expiry, horizon-matched RV,
                     expiry_score ([expiry_compare] weights), recommended / best_ranked
    playbook.py      current value, greeks, exit rules, mark_position (pure)
    backtest.py bhavcopy.py importer.py journal.py timeweight.py rnd.py   (see CURRENT_STATE)
  rules/             IRON_CONDOR_V1 (S1): versioned, immutable trading rules — NOT runtime settings
    definitions/iron_condor_v1.toml   the template, RELAXED/BALANCED/STRICT profiles, assumptions (A*/I*)
    schema.py        frozen StrategyTemplate / EntryProfile / RuleVersion; canonical JSON → sha256
    registry.py      loads + validates the TOML at import; derives _NOEV / _NOFORECAST ablations
    models.py        NEW tables rule_version (triggers: immutable), rule_evaluation (append-only,
                     UNIQUE rule/version/mode/COALESCE(experiment)/session), shadow_position, shadow_mark
    store.py         register (unchanged → no-op, changed same version → RuleVersionConflict), register_all
                     (startup, idempotent), record_evaluation
    evaluate.py      evaluate_session: 14 gates in fixed order → first failing REJECTED_* status;
                     select_expiry (DTE) and size_by_risk_budget are implemented; strike selection,
                     15-min ADX, forecasts, event calendar, dated costs are inputs (UNAVAILABLE until built)
    status.py        APPROVED / REJECTED_* (+ REJECTED_FEATURE_UNAVAILABLE extension)
  api/
    common.py        primary_snapshot, features_for, data_status, snapshot_market_age_s,
                     ticket_payload (THE chain-ticket serialiser: /strategy/score + /expiries/compare)
    routes/          health chain features(+definitions,+strategy/score) candidates recommend
                     positions journal backtest killswitch expiries(/expiries/compare)
                     history(/history/coverage, read-only)
frontend/index.html  single page, 7 tabs
scripts/rebuild_derived.py   recompute iv_own/features/regime for stored snapshots
scripts/ingest_history.py    resumable NSE F&O bhavcopy (NIFTY OPTIDX, legacy+UDiFF) + India VIX
                             ingest (backend/history/); TIER_B_DAILY, EOD only
scripts/history_report.py    read-only per-year coverage report of the history tables
H2 capture (main._build_scheduler): snap_HHMM full passes at regular_times ∪ {v1_decision_time=15:00
                             (config.toml; the paper rule version's decision time wins if they disagree;
                             15:00 for versions 2-4, 10:00 was version 1)};
                             mark_HHMM 15-min grid 09:30–15:15 (_mark_tick; mark_scope auto/full/band,
                             band = 7–21 DTE, chosen when the estimated pass exceeds mark_tick_budget_s);
                             one pass at a time (_PASS_LOCK); history_eod 18:45 Mon–Fri = H1 bhavcopy
                             ingest for today (+7-day resumable backfill) and India VIX refresh
tests/               13 files, 729 tests
```

Process model: one uvicorn worker; APScheduler `BackgroundScheduler` thread pool runs the
fetch jobs **inside the same process** and writes to SQLite with its own sessions; the quant
pipeline runs inline in the writer (`main._persist_snapshot`, main.py:411–424), so a slow
fit delays the next tick but never the API. Feed and scheduler objects are module globals
(`feed/__init__.py`, `main._scheduler`). Tests replace the feed with `set_active_feed` and
the DB with an isolated SQLite file (`tests/test_integrity.py::main_db`).

---

## 2. Data flow

```
 NSE (nseindia.com)                 yfinance ^NSEI
   │ chain JSON + records.timestamp      │ daily bars
   ▼                                     ▼
 feed.nse_scrape.chain()            feed.ohlc.fetch_daily_ohlc → clean_daily_bars
   │ ChainSnapshot(legs, spot, vix,      │
   │   data_ts_ist, expiries)            ▼
   ▼                                 main.refresh_daily_ohlc  ──► daily_ohlc (upsert, corrects in place)
 main.write_snapshot                     (startup, 16:00)
   │ expiry from exchange list; 30 s throttle per (symbol, expiry)
   ▼
 main._stamp_and_persist           ◄── VALIDATION: non-empty chain + spot>0;
   │                                    exchange stamp parseable and ≤ now+5 min;
   │                                    no existing ok row with ts_ist ≥ this one (dedup);
   │                                    unstamped ok data refused outside 09:15–15:45;
   │                                    failed fetches refused outside hours;
   │                                    dte_cal ≥ 0
   ▼
 main._persist_snapshot            ──► chain_snapshot (CANONICAL SNAPSHOT) + chain_row
   │ flush
   ▼
 quant.pipeline.compute_quant_for_snapshot
   │ forward_from_parity → iv_from_mid per leg (T = dte_eff) → fit_smile → greeks
   │ _load_ohlc_df (bars as-of snapshot time) ; _load_past_features_df (one per prior td, same tenor)
   │ features.compute_features → regime.classify_regime
   ▼
 feature_snapshot (1 per ok snapshot)                                   ──► position_mark
   │                                                                          ▲
   │                                              main.mark_open_positions ──┘ (same expiry only)
   ▼
 api.common.primary_snapshot / features_for / data_status      ◄── SINGLE-PRIMARY-SNAPSHOT RULE
   │
   ├─► /api/chain, /api/features, /api/features/regime, /api/health
   │
   ├─► /api/strategy/score   build_iron_fly + build_iron_condor (strategies._evaluate → RiskProfile)
   │        → strategy_scorer.score_strategies (ranking)
   │        → enumerator.evaluate_candidate (liquidity, sizing, cost) per ticket
   │        → eligibility.evaluate (5 layers) → eligibility.decide → {decision, eligibility, tickets}
   │
   └─► /api/recommend         recommender.build_recommendation
            → enumerator.enumerate_candidates (14 builders)
            → scorer.score_candidate (ranking) + eligibility.evaluate per candidate
            → top = best-ranked GREEN/AMBER, else no_trade(decisions)

 frontend/index.html
   Dashboard ── decision + tickets ──► "Log" (gated) ──► POST /api/positions/manual ──► position (paper)
   Positions ── /api/positions/{id}/live (chain mids or B76 estimate; settlement if expired)
             ── PATCH /api/positions/{id} (close) ──► position.closed (client-computed P&L)
```

### Where the gate sits

`eligibility.evaluate` is the only place that answers "may this be traded". It takes plain
objects: the candidate (with its `RiskProfile`, liquidity failures, `n_lots`, leg prices),
the feature row (regime, confidence, IV−RV spread, trend), `data_status` (blocked +
reason), the portfolio summary (open positions, expired ids, capital at risk, kill switch)
and `cfg`. It never touches the DB and has no knowledge of strategy names. Both
recommenders call it per candidate; `decide()` turns the rank-ordered decisions into the one
answer. Execution approval is a constant `PAPER_ONLY`.

What the gate does **not** cover yet: position entry (`POST /api/positions*` is not gated,
not even by the kill switch) and the page's own client-side ticket/lot computation.

---

## 3. Timestamp conventions

| Field | Meaning | Source |
|---|---|---|
| `chain_snapshot.ts_ist` | **The exchange's own "as of" time** for the chain (`records.timestamp`), ISO-8601 with `+05:30`, seconds precision. For NSE rows written since 6369ed5 this is market time, not fetch time. | main.py:203 |
| `chain_snapshot.ts_utc` | derived from `ts_ist` (`…Z`). DB uniqueness is `(symbol, expiry, ts_utc)`. | main.py:204–207 |
| wall-clock fetch time | `chain_snapshot.fetched_ts_ist` (H2); `chain_snapshot.data_ts_ist` keeps the exchange stamp as reported. Both NULL on rows written before H2. Added to an existing DB by `db/migrate.ensure_additive_columns` at startup (nullable ADD COLUMN, idempotent). | main.py `_stamp_and_persist` / `_persist_snapshot` |
| legacy rows (≤ 2026-11-09 before the fix) | `ts_ist` = download wall-clock. ~11,000 of 14,983 rows are after-hours replays stamped this way; indistinguishable by schema. | CURRENT_STATE §7 |
| Dhan/Upstox rows (none exist) | would be download time (no `data_ts_ist`). | main.py:214 |
| `dte_cal` | `(expiry − as_of_date).days`, as_of_date = date of `ts_ist`. | main.py:228 |
| `dte_eff` | weighted trading days / 252, start day contributes its remaining 09:15–15:30 session fraction, expiry day counted in full. | pricing.time_to_expiry (main.py `_stamp_and_persist`) |
| `feature_snapshot` | no timestamp of its own; inherits `ts_ist` via `snapshot_id`. `as_of` in API responses = that `ts_ist`. | features route |
| `position.opened_ist` / `closed_ist` | wall-clock with microseconds; `entry_date` is a user-supplied ISO date (can predate `opened_ist`). | positions.py |
| `position_mark.ts_ist` | the marking snapshot's `ts_ist`. | main.mark_open_positions |
| `killswitch_state.triggered_ist` | wall-clock with microseconds (only stamp in the system with that precision). | killswitch.py:104 |
| `daily_ohlc.date` | ISO date; today's bar accepted only after 15:35 wall-clock; bars revised in place with no history. | ohlc.py:22, main.py:531 |
| Staleness | **market time**: `market_age_seconds = max(0, last_market_moment(now) − ts_ist)`, where `last_market_moment` is `now` inside 09:15–15:30 on a trading day, else 15:30 of the last completed session. Limit `[killswitch].data_staleness_min` = 15. Negative ages clamp to 0 (so mis-stamped future rows read as fresh). | calendar.py:309–320 |
| `/api/health.last_snapshot_age_seconds` | wall-clock, newest row of any status by `id` — the one place that does not follow the convention. | health.py:105, 135 |

Three clocks are in use for time-to-expiry (252 trading days for RV; weighted/252 **with the
as-of day's remaining session fraction** for every Black-76 call on chain data; calendar/365 to the
15:30 expiry close for VIX-based `em`, PoP, the positions model fallback and the backtest). Both
option clocks are `backend.quant.pricing.time_to_expiry` conventions. See VOLATILITY_METHODOLOGY.md.

---

## 4. The single-primary-snapshot rule

`api/common.primary_snapshot(db, symbol, expiry=None)`:

- with `expiry`: newest `ok` snapshot of that contract (`ts_ist desc, id desc`);
- without: take the newest `ok` snapshot of any contract, then within a 20-minute window
  back from it pick the **nearest unexpired** expiry. This stops the default view flipping
  between the weekly and the monthly when the scheduler writes several contracts in one tick.

`features_for(db, snap)`: the feature row of that snapshot, else the newest feature row of the
**same contract** (never another expiry). The response carries `features_snapshot_id` and
`features_as_of` so a borrowed row is visible.

`data_status(db, symbol, limit_min, now, snap=None)`: chain freshness measured on `snap`
when given (Phase 0 fix) — every per-expiry endpoint passes its primary snapshot — else on
the newest ok snapshot of any contract (feed-level view, used by `/api/health`). It also
reports whether daily bars are ≤ 3 sessions behind (`ohlc_blocking`), and `blocked` =
`chain_stale or ohlc_blocking` with a reason string.

Consumers: `/api/chain`, `/api/features`, `/api/features/regime`, `/api/strategy/score`,
`/api/recommend`, `/api/health`. **Not** consumers: `/api/candidates` (own query),
`/api/spot/live` (newest ok row of any symbol/expiry), `/api/chain/history`,
`/api/features/history`, `health.py:81/105` (`id.desc()`), `chain.py:49/67` (`id.desc()`).
Since exchange-time stamping, `id` order ≠ time order, so those paths can describe a
different row than `common.py` (today: id 14983 vs id 14982).

---

## 5. Target architecture (later phases) and seams

The target keeps the stack (FastAPI, SQLAlchemy/SQLite, one HTML file) and adds layers
along the flow in §2 without changing its shape:

```
market data ─► validation ─► canonical snapshot ─► quant ─► features/regime
           ─► candidates ─► eligibility gate ─► trade / no-trade ─► paper journal
                  ▲              ▲                   ▲                   ▲
          PoP/EV/CVaR      portfolio risk        execution          server-side P&L,
          (rnd.py)         (greeks budgets,      adapter            marks, settlement
                            margin, auto-        (PAPER_ONLY
                            kill-switch)          today)
```

| Seam | Where it already exists | What plugs in |
|---|---|---|
| **Feed contract** | `feed/base.py` `BrokerFeed` Protocol; `ChainSnapshot.data_ts_ist` | any new provider must set `data_ts_ist` and `india_vix`; `_stamp_and_persist` then handles stamping/dedup unchanged. A recorded-fixture test per provider (`_parse_chain` on a saved payload) is the entry ticket. |
| **Validation** | `main._stamp_and_persist` (main.py:178–237) | per-snapshot coverage/quality fields (n_legs, n_priced, iv solve rate), error text on failed rows, `ingested_at` — all additive columns. |
| **Canonical snapshot** | `chain_snapshot` + `api/common.py` | provenance (`source`, `ingested_at`) and a separate `eod_chain` table for T3 history so EOD imports can never become the primary intraday snapshot. |
| **Historical option data** | `quant/bhavcopy.py` scaffolding (`_resolve_col`, `_parse_nse_date`) | UDiFF parser → `eod_chain`; readers: IV rank history, weekend-weight calibration, backtest σ path. |
| **Metric definitions** | `quant/definitions.py` registry, `tests/test_definitions.py` guards | every new metric is a `MetricDefinition` first; the version string bumps on any formula change; true VRP joins as a new entry, `vrp` keeps its name. |
| **Features** | `features.compute_features` (pure, dict in → dict out) | forward RV forecast, model-free implied variance, interpolated ATM/25Δ, own far-month term slope — new keys, same function signature, new columns. |
| **Regime** | `regime.classify_regime` layer functions | event layer (T5), config thresholds actually read. |
| **Candidates** | `strategies.REGISTRY` builders + `_evaluate` → `StrategyCandidate(risk_profile=…)` | new structures are builders only; classification is automatic. |
| **Scoring** | `scorer.score_candidate` dimension functions (pure) and `strategy_scorer` | `pop_score`/`ev_score` dimension from `rnd.py`; one shared VRP curve; retire `strategy_scorer` once `/strategy/score` is served from the enumerator with a fly/condor filter. |
| **Eligibility** | `eligibility.evaluate` layers, `[eligibility]` config | portfolio layer gains greeks budgets and margin; a `max_loss <= 0` check; auto kill-switch inputs (drawdown, streak, daily loss, solver fail rate, model disagreement) feed `portfolio.killswitch_active` from a scheduled evaluator rather than only the manual row. |
| **Execution** | `layer_execution_approval()` returns `PAPER_ONLY` | a broker execution adapter would replace this layer's verdict; nothing else needs to know. |
| **Persistence of decisions** | `recommendation` table (declared, empty) | write one row per evaluated candidate per snapshot with the decision JSON; gives a point-in-time record and an OOS test set for the recommender. |
| **Positions** | `playbook.mark_position` (pure), `positions.py` routes | `legs_json` mandatory; server-side P&L via `journal.py`; one `pct_of_stop`; per-strategy stop multiples; generic breakevens/fallback by structure. |
| **Frontend tickets** | `/api/expiries/compare` rows (`structures.iron_fly/iron_condor.ticket` with `payoff`, `n_lots`, `capital_at_risk`, `eligibility`, per-row `decision`) | **done (S3)**: `frontend/index.html` renders these (`_structureCard`, `renderExpiryTable`, `renderPayoff`); the page prices, sizes and gates nothing itself and fails closed (no ticket → no number, Log disabled). |
| **Schema evolution** | Alembic skeleton | regenerate `001` from models, add `alembic_version`, run `upgrade head` in lifespan instead of `create_all`. |
| **Backtest** | `backtest._simulate_exits` (walk-forward, correct), `_terminal_pnl*`, `compute_metrics` | replace the constant σ with a per-day σ path from `eod_chain`; expiry calendar from the exchange list; label runs theoretical; OOS split. |

Invariants the target must keep (all pinned by tests today):

1. One row per exchange tick per contract; nothing stored as `ok` without an exchange stamp outside the session.
2. Every market-state endpoint describes the same primary snapshot and judges freshness on it.
3. Risk classification is numeric; no path reads a strategy name to decide risk.
4. Ranking never implies permission; `decision` is the only thing the UI may enable a trade on.
5. One definition per metric; conversions go through `definitions.py`.
6. Execution is `PAPER_ONLY` until a later phase replaces that layer deliberately.
