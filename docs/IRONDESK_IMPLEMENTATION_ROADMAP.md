# IronDesk — implementation roadmap

As of 2026-11-09. Phases 1–10 map the product plan onto this codebase. Where the plan named
a phase but not its contents, the contents below are derived from the declared-but-empty
surfaces in the code (`recommendation` columns, `[risk]`/`[killswitch]` keys, "M5/M9/M10"
docstrings, `rnd.py`, Alembic) and from the open items in IRONDESK_CURRENT_STATE.md §9.
Sizes are working-day estimates for one developer who knows the tree; they exclude waiting
for data to accumulate. Data tiers T0–T5 are defined in IRONDESK_PRODUCT_SPEC.md.

Ordering principle: nothing that depends on T3 (historical option data) or T4 (broker)
sits before phases that only need T1/T2, because T3/T4 do not exist and acquiring them is
the long pole.

---

## Phase 0 — Integrity, risk classification, definitions, eligibility  ✅ complete 2026-11-09

Delivered (uncommitted in `scratchpad/irondesk_copy`, not yet in the live directory):

- Commit `6369ed5`: holiday calendar reconciled; expiries from the exchange list; NSE feed captures bid/ask, correct prev_oi, exchange timestamp, rejects empty chains; snapshots stamped and de-duplicated by exchange time; daily OHLC from `feed/ohlc.py`, refreshed at startup and 16:00; per-day same-tenor feature history with OHLC as-of snapshot time; IV rank clamped; `em` on /365; `ts_slope` sign and R7-on-missing-VRP; position marking fixed and restricted to matching expiry; market-time staleness via `api/common.py`; one primary snapshot; expired positions valued at settlement; close dialog defaults fixed; frontend no longer invents expiries.
- `quant/risk_profile.py` + wiring (strategies, enumerator, recommender, strategy_scorer, backtest, `/strategy/score`, dashboard badge).
- `quant/definitions.py`, `GET /api/definitions`, `as_of`/`definitions_version` on market-state responses, single conversion functions, frontend labels/tooltips, `docs/VOLATILITY_METHODOLOGY.md`.
- `quant/eligibility.py`, `[eligibility]` config, `enumerator.evaluate_candidate`, decision on `/api/recommend` and `/api/strategy/score`, frontend Decision panel and gated Log buttons.
- Verification fixes: `data_status(snap=)`; 1×2 calendar coverage.
- Tests: 481 → 701 pass / 28 skip.

Definition of done was met except: not committed; not deployed to the live directory; not exercised in a browser.

**Immediate follow-ups before Phase 1 (≈ 0.5 day):** commit Phase 0 on a branch; sync to the live directory outside market hours (uvicorn `--reload` restarts on every save); reload the dashboard tab; confirm the first exchange-stamped in-session rows on Wed 2026-11-11 09:20 land once per tick and that `position_mark` starts filling for #5's expiry (it is expired, so expect 0 — close #5 to clear it); decide on deleting the ~11,000 after-hours rows (CURRENT_STATE §7).

---

## Phase 1 — One ticket, one sizer, closed gate (frontend truthfulness)

**Goal:** what the page shows, sizes and journals is exactly what the backend decided.

| Change | Files |
|---|---|
| Render `/api/strategy/score.fly_ticket` / `condor_ticket` (legs with price and qty, `risk_profile.contractual_max_loss`, breakevens, greeks) instead of `buildTicketFromChain`; delete `buildTicketFromChain`, `buildCondorFromBS`, `_bsPrice`, the payoff canvas's one-sided max loss; show `ts_ist` on every card | `frontend/index.html` (ticket cards ~1135–1290, 1570–1700, payoff 1501+) |
| Lot count from the API (`eligibility.{name}.layers.trade_eligibility` reasons carry `n_lots`; expose `n_lots` and `capital_at_risk_inr` explicitly in the ticket dict); remove localStorage capital/risk % as a sizing input (keep as display-only "what-if" if wanted, clearly labelled) | `routes/features.py:_ticket`, `index.html:663–666, 1814–1817, 2377–2408` |
| Fail closed: no decision ⇒ NO TRADE, buttons disabled, `confirmLogAllowed` returns false | `index.html:1283, 1317` |
| Fix "Log condor trade": `quickLogTrade(source)` must journal the condor ticket's legs with `strategy_name:'iron_condor'`; gate on the condor's own decision | `index.html:1261, 1794–1860` |
| Per-expiry decisions: `/api/strategy/score?expiry=` is already per-expiry; call it per captured expiry instead of stamping the primary chain's badge on other cards | `index.html` dashboard cards |
| Gate position entry server-side: `POST /positions/manual` and `/positions` refuse when the kill switch is active or `data_status.blocked`; require `legs` | `routes/positions.py:168–340` |
| Server-side close P&L: PATCH recomputes `realized_pnl`, `costs` (via `costs.compute_round_trip_cost`), `net_pnl`, sets `exit_snapshot_id`; validate `status` ∈ {open, paper, closed}; `closed` requires `exit_debit`; page stops writing P&L | `routes/positions.py:375–409`, `index.html` close dialog |
| Journal tab reads `/api/journal` (net with costs) | `index.html:2258+`, `routes/journal.py` |
| Kill-switch grid reads `/api/health` / a new `GET /api/config/risk` instead of literals; Ticket-tab Greeks from the API ticket | `index.html:639–646, 2440`; `index.html:330` |
| Unify "latest" ordering: `health.py:81/105`, `chain.py:49/67`, `/spot/live` go through `common.primary_snapshot` | `routes/health.py`, `routes/chain.py` |

Prerequisites: Phase 0 synced. Data: T1. Size: **4–5 days**. Risks: the single-file page has no component boundaries — regressions are easy; add source-level tests like `test_definitions.py::TestFrontendUsesApiNumbers` for each removed builder; browser smoke test required (not done in Phase 0).
Done when: `grep -c "buildTicketFromChain\|buildCondorFromBS\|_bsPrice" index.html == 0`; a condor logged from the page has condor legs in `legs_json`; with `/api/strategy/score` returning `{error}` no Log button is enabled; a PATCH with `realized_pnl` in the body is ignored and `net_pnl` ≠ `realized_pnl` when costs > 0; TestClient tests for `/health`, `/chain`, `/positions/{id}/live`, `/killswitch/*` exist (today zero).

---

## Phase 2 — Point-in-time data model and schema discipline

**Goal:** every stored number can say where it came from and when it was known; the schema can evolve.

| Change | Files |
|---|---|
| Additive columns: `chain_snapshot.ingested_at`, `.error`, `.n_legs`, `.n_priced`, `.iv_solve_rate`; `daily_ohlc.source`, `.ingested_at`, `.revised_from` (or an `ohlc_revision` log); `feature_snapshot.computed_at`, `.history_n`, `.ohlc_as_of_date`; UNIQUE on `feature_snapshot.snapshot_id`; FKs on `position_mark.snapshot_id`, `position.entry_snapshot_id/exit_snapshot_id` | `db/models.py`, `main._persist_snapshot`, `refresh_daily_ohlc`, `pipeline._compute_and_persist_features` |
| Make Alembic real: regenerate `001` from models, fix `env.py` `sys.path`, remove `backend/db/{migrations`, stamp the live DB, run `alembic upgrade head` in `lifespan` instead of `create_all` | `db/migrations/*`, `main.py:695` |
| Cleanup script for after-hours replay rows (delete `ok` rows with `ts_ist` time-of-day outside 09:15–15:45 and `ingested_at IS NULL`, cascade, `VACUUM`), with a dry-run and a backup | `scripts/prune_replays.py` (new) |
| Record failed fetches outside hours (as `failed` with error text) so outages are visible, without letting them become primary | `main.py:220–225` |
| `market_age_seconds`: do not clamp negative ages silently — flag `ts_ist > last_market_moment` as `clock_skew` in `data_status` and treat as stale | `calendar.py:320`, `common.py` |
| Tenor series by contract type (weekly/monthly from the exchange list at capture time → `chain_snapshot.tenor`) instead of `dte_cal ≤ 12` | `pipeline.py:155–214`, `main.write_snapshot` |
| `event_calendar` writer (admin endpoint + CSV) and point-in-time `event_flag` (`known_at` column) | `db/models.py:283`, `features.py:185–197`, new route |
| Config reload endpoint (clear `get_settings` cache) and `schedule.timezone` honoured or removed | `settings.py:174`, `main.py:72` |

Prerequisites: Phase 1 (so no page code depends on removed fields). Data: T1/T2. Size: **4 days** (+ a maintenance window for the migration and prune on the live DB). Risks: migrating a 340 MB SQLite with a live `--reload` process — must be done with the server stopped and a backup (`data/backups/` exists).
Done when: `alembic current` shows head on the live DB; `create_all` is gone from `lifespan`; `SELECT count(*) FROM chain_snapshot WHERE ingested_at IS NULL` = 0 after prune; `scripts/rebuild_derived.py` reproduces live `feature_snapshot` values for 15:30–15:45 snapshots (the OHLC as-of divergence closed).

---

## Phase 3 — Volatility measurement (true VRP, consistent clocks)

**Goal:** the "edge" number is a variance risk premium, not a trailing IV−RV spread, and every IV-vs-VIX comparison is on one clock.

| Change | Files |
|---|---|
| Model-free implied variance to expiry from the fitted smile (variance-swap replication over the strike grid; fall back to ATM IV² when the smile is arbitrageable — `rnd.py` already flags this) | `quant/smile.py`, new `quant/variance.py` |
| Forward realised-variance forecast to expiry (HAR-RV on daily YZ components, or GARCH(1,1) on log returns), with its own definition entry and a stored forecast per snapshot | `quant/realized.py`, `features.py`, `definitions.py` |
| `vrp_true = iv_var_implied − rv_var_forecast` as a **new** metric; keep `vrp` (spread) for continuity; the eligibility market layer reads `vrp_true` when present, else the spread with an AMBER caveat | `features.py`, `eligibility.py:206+`, `[eligibility]` thresholds |
| Interpolated ATM IV at the forward and interpolated 25Δ RR/BF | `features.py:100–127` |
| Term slope from the app's own far-month ATM IV (the monthly chain is already captured every tick) rather than India VIX; keep `ts_slope` as-is under its current name and add `ts_slope_own` | `features.py:276–281`, `regime.py:76` |
| One time-basis policy for comparisons: convert the VIX leg to weighted-trading time (or the IV leg to calendar) in `definitions.py` before any subtraction; document in VOLATILITY_METHODOLOGY.md | `definitions.py`, `features.py` |
| `iv_rank`/`vrp_z`/`rr_25_z` on one window policy (252 per-day rows, same tenor by contract) | `features.py:239–299` |
| Weekend-weight calibration from own Friday/Monday IV pairs (fix the inverted Monday formula) writing `calibration`, replacing the 0.45 constant | `quant/timeweight.py:27–78`, `main._weekly_refit` |

Prerequisites: Phase 2 (tenor by contract, `computed_at`). Data: T1 suffices to compute; **T3 is needed to validate** the forecast model and to get a meaningful IV rank — until then every rank/z is against ≤ 3 months of own data and must be labelled so. Size: **6–8 days**. Risks: quant choices (HAR vs GARCH, replication grid) need a written validation note; do not switch the gate to `vrp_true` until it has run in parallel for ≥ 20 sessions and `recommendation` rows (Phase 4) can be compared.
Done when: `/api/definitions` has `vrp_true`, `rv_forecast`, `iv_var_implied`, `ts_slope_own`; `tests/test_definitions.py` registry test passes with the new columns; a parity test shows `vrp_true ≈ (iv_atm² − rv_20²)` within tolerance on a flat-smile fixture; the regime vol layer no longer consumes `ts_slope` built from VIX.

---

## Phase 4 — Probability, edge and one recommender

**Goal:** candidates are ranked by model probability and expected value, persisted, and there is one recommendation path.

| Change | Files |
|---|---|
| Wire `rnd.compute_rnd` + `pop_from_rnd` / `ev_from_rnd` / `cvar_from_rnd` into `_evaluate` (per candidate, from the snapshot's smile): `pop_rn`, `ev_rn`, `cvar_5`; add `pop_rv` (lognormal with the Phase 3 RV forecast) and `edge_gap = pop_rn − pop_rv` | `strategies.py:_evaluate`, `rnd.py`, `enumerator.candidate_to_dict` |
| Replace `rr_score` with an EV/CVaR dimension; one VRP→score curve shared by both scorers; fix the R4 affinity row (and R3 debit) in `_REGIME_AFFINITY` or derive affinity from the eligibility market layer | `scorer.py:37, 92, 105`, `strategy_scorer.py:37–39` |
| Serve `/api/strategy/score` from the enumerator (filter to the fly/condor builders) and delete `strategy_scorer.py`; `/api/candidates` goes through `common.primary_snapshot`/`data_status` and shares names with `/strategy/score` (`iron_fly`, `iron_condor` aliases in `REGISTRY`) | `routes/features.py:172–311`, `routes/candidates.py:21`, `strategies.py:220` |
| Persist one `recommendation` row per evaluated candidate per snapshot (score, decision JSON, pop/ev/cvar, n_lots, gates) — this is the point-in-time record the backtest and the auto kill switch will read | `db/models.py:143–182`, `recommender.py` |
| `decision` is never null on `/api/recommend` (killswitch/stale/no_candidates return NO_TRADE objects); `max_loss <= 0` gate in the trade layer; `/api/recommend` carries `definitions_version`, `features_as_of`, `source` | `recommender.py:115–148`, `eligibility.py:309+`, `routes/recommend.py` |
| Brokerage per order not per lot; GST on SEBI fee; exercise STT on ITM expiry | `costs.py:47, 154` |
| `risk_profile` hardening: reject non-finite/non-positive strikes; touch points not breakevens; mixed partial-expiry input rejected | `risk_profile.py:66–99, 154, 316` |
| Remove dead `_gate` and point its tests at `layer_trade_eligibility` | `recommender.py:53`, `tests/test_m5.py:339–352`, `tests/test_risk_profile.py:421–473` |

Prerequisites: Phase 3 for `pop_rv`; `pop_rn`/EV can start on Phase 0. Data: T1. Size: **5–6 days**. Risks: RND from a spline with flat wings is unstable in the tails — clip and renormalise as `rnd.py` does, and surface the arbitrage flag in the ticket; the enumerator currently gates every credit structure to 0 lots under the shipped config, so the owner must set `[risk]` realistically before the ranking means anything.
Done when: `SELECT count(*) FROM recommendation` grows by the number of candidates per ok snapshot; `/api/recommend.top.pop_rn` present; `strategy_scorer.py` deleted and `/api/strategy/score.decision` identical to `/api/recommend.decision` restricted to {iron_fly, iron_condor} on the same snapshot (a test asserts this).

---

## Phase 5 — Portfolio risk and automatic kill switch

**Goal:** the `[risk]` and `[killswitch]` keys that exist in config do something.

| Change | Files |
|---|---|
| Portfolio greeks aggregation from `position_mark` (scaled by lots × lot_size): net delta/vega per lakh vs `delta_limit_per_lakh`, `vega_budget_per_lakh` → portfolio layer RED/AMBER | `eligibility.py:353–398`, `routes/killswitch.py:_portfolio_summary`, `playbook.compute_current_greeks` |
| `/killswitch/portfolio` budget = `portfolio_budget_frac` (same as eligibility), not `risk_per_trade` | `routes/killswitch.py:152–163` |
| Automatic kill-switch evaluator (scheduled after each marking pass and at 16:00): drawdown from the journal equity curve ≥ `drawdown_trigger_pct`; `loss_streak_n` consecutive net losses; daily loss ≥ `daily_loss_pct`; `iv_solver_fail_rate` from the snapshot's `n_priced/n_legs` ≥ `iv_solver_fail_rate_max`; `model_disagreement` from own-vs-broker IV divergence (currently only logged, pipeline.py:323) ≥ threshold; `weekend_weight` ≥ max. Writes `killswitch_state` with `reason`; manual reset unchanged | new `quant/killswitch_rules.py`, `main.py` scheduler, `db/models.py` (add `trigger` column) |
| Per-strategy stop multiples in marking (`loss_multiple_spread`), one `pct_of_stop` definition (loss / stop_loss_pts) used by `/live`, marks and playbook; `loss_at_stop_inr` fixed; stop never above `max_loss_pts` (clamp + warn) | `main.py:295–337`, `routes/positions.py:855, 920`, `playbook.py:301` |
| Margin: SPAN-like approximation for defined-risk structures (max loss + exposure margin) as `margin_estimate` until T4 exists; `margin_utilization_max` enforced on the estimate, labelled estimate | `quant/costs.py` or new `quant/margin.py`, `eligibility.py` |
| Kelly sizing after `kelly_min_trades` closed trades (informational column, never the sizer) | `journal.py`, `enumerator.py` |

Prerequisites: Phase 1 (server-side P&L), Phase 4 (`recommendation` rows for model disagreement history). Data: T1 + journal history (today 4 closed trades, all suspect — the drawdown/streak triggers will run on nothing until real paper trades accumulate). Size: **4–5 days**.
Done when: each `[killswitch]` key has a test that flips `killswitch_state.active` through the evaluator; `grep -rn drawdown_trigger_pct backend/` hits outside `settings.py`; `/api/health` reports the last evaluator run and its inputs.

---

## Phase 6 — Position lifecycle and journal integrity

**Goal:** every position is reconstructible leg by leg from entry to settlement.

| Change | Files |
|---|---|
| `legs_json` mandatory on every open path; backfill the 5 existing rows from their notes (ATM/wings are in `notes` for the page-logged ones) or mark them `legacy` | `routes/positions.py`, one-off script |
| Generic current value / breakevens / Black-76 fallback by structure (use `risk_profile.breakevens` and the legs, not an iron-fly assumption) | `routes/positions.py:430–470, 781` |
| `/live` never reports `data_ts=now`: use the snapshot's `ts_ist` and the market clock; no hard-coded VIX 16.7 / spot 24000 — return an explicit `unavailable` | `routes/positions.py:713, 750, 753` |
| Expiry auto-settlement proposal: expired positions get a `settlement_pending` state with the computed settlement value; closing is still manual | `routes/positions.py:_is_expired`, `main.mark_open_positions` |
| Importer: explicit 0 kept as 0; open imports require legs/expiry/entry_date; `ir_est` renamed/replaced by a per-trade Sharpe on net INR | `importer.py:178–189`, `journal.py:188` |
| Marks history endpoint used by the Positions tab (chart of MTM vs target/stop) | `routes/positions.py:410`, `index.html` |

Prerequisites: Phase 1, Phase 2 (FKs). Data: T1/T2. Size: **3–4 days**.
Done when: `SELECT count(*) FROM position WHERE legs_json IS NULL AND status != 'legacy'` = 0; `/live` for a credit spread returns breakevens at short strike ± credit; a closed position's `net_pnl` equals `journal.py`'s recomputation.

---

## Phase 7 — Historical option data, calibration, events (T3/T5 acquisition)

**Goal:** a year or more of per-expiry EOD option data in its own table, and the inputs that depend on it stop being short-history approximations.

| Change | Files |
|---|---|
| NSE UDiFF bhavcopy parser (`TradDt, FinInstrmTp='IDO', TckrSymb, XpryDt, StrkPric, OptnTp, ClsPric, SttlmPric, OpnIntrst, …`) → new `eod_chain` / `eod_snapshot` tables (never `chain_snapshot`); batch import of a date range; India VIX daily history (`vix_daily`) | `quant/bhavcopy.py` (rewrite column map), `db/models.py`, `routes/backtest.py:254` → `routes/data.py` |
| Own IV + ATM IV per EOD chain via the existing pipeline primitives (`iv_solver`, `smile`) with `T` from the expiry calendar of that date (Thursday before Sep 2025, Tuesday after; holiday-adjusted) | `quant/pipeline.py` (factor a chain-agnostic `compute_iv_surface(rows, F, T)`), `feed/calendar.py` |
| IV rank/percentile and z-scores read `eod_snapshot` history when own intraday history is shorter than the window; label the source in `definitions` | `features.py:239–270`, `pipeline._load_past_features_df` |
| Event calendar populated (RBI policy dates, Union Budget, index rebalance, known macro) with `known_at`; R6 becomes reachable | `event_calendar`, admin CSV import |
| Weekend-weight calibration run on T3 (Phase 3 code, now with data) | `timeweight.py`, `calibration` |

Prerequisites: Phase 2 schema work; download access to NSE archives (manual, rate-limited; the scraper's session handling may not suffice — expect a one-off bulk download). Data: **creates T3 and T5**. Size: **5–7 days** plus download time. Risks: NSE archive format changes; strike/expiry alignment across the Thursday→Tuesday switch; survivorship (only listed strikes).
Done when: `eod_snapshot` covers ≥ 252 trading days for the monthly series; `iv_rank` on today's snapshot uses ≥ 200 history points and says so in `detail`; `event_flag` non-zero on a known event date in a test.

---

## Phase 8 — Backtest on real data

**Goal:** the Backtest tab reports something that can be mistaken for a track record only if it is one.

| Change | Files |
|---|---|
| σ path per day from `eod_snapshot` (ATM IV of the traded contract) for entry pricing and every mark; skew from the EOD smile for wing pricing; bid/ask or a configurable slippage per leg | `backtest.py:192–262, 303–369, 575–614` |
| `T = dte/365` for calendar-quoted σ or weighted/252 with own IV — one convention, shared with `definitions.py`; expiry dates from the exchange calendar (Thursday/Tuesday, holiday-adjusted) | `backtest.py:121–170, 352, 614` |
| Regime from the app's classifier on point-in-time features (needs Phase 7 EOD features), gates from `playbook`/`eligibility` instead of the hard-coded copy | `backtest.py:267–298, 374–451` |
| Metrics: Sharpe on a monthly series including zero months, compounded return, MDD on peak equity, net-basis best/worst; `theoretical` flag and `sigma_source` on every run; train/test split by date with the split stored in `config_json` | `backtest.py:456–517`, `routes/backtest.py:172`, `index.html` Backtest tiles |
| Request validation bounds; unknown strategy names rejected | `routes/backtest.py:38` |
| Existing 71 constant-σ runs relabelled `theoretical_constant_vol` | one-off migration |

Prerequisites: Phase 7. Data: T3. Size: **5–6 days**. Risks: EOD-only data cannot model intraday stops; say so on the tab.
Done when: a run's `config_json` names the σ source and split; the UI shows a "theoretical / EOD-only" banner; test_m8 extended with a σ-path fixture where an IV spike triggers the stop (impossible today).

---

## Phase 9 — Broker integration (T4)

**Goal:** a second data source that actually works, then account data.

| Change | Files |
|---|---|
| Record real Dhan and Upstox payloads as fixtures; rewrite `_parse_chain` (Dhan `oc` dict, Upstox `underlying_spot_price`), `expiries()` (Dhan POST body; Upstox `/v2/option/contract`), set `data_ts_ist` from the broker's timestamp, `india_vix` from NSE as a secondary call, `continue` on missing sides, `iv_broker` not tied to vega | `feed/dhan.py:81–175`, `feed/upstox.py:56–152`, `tests/test_feeds.py` (new) |
| Runtime failover in `write_snapshot` (primary fails → secondary within the same tick, status recorded), token refresh endpoint + settings reload | `feed/__init__.py`, `main.write_snapshot`, `settings.py:174` |
| Margin for a basket via broker API → replaces the Phase 5 estimate; `margin_for_basket` contract already exists | `feed/base.py:113`, all three feeds |
| Positions/fills read-only sync as a journal cross-check (no execution) | new `feed` methods, `routes/positions.py` |
| NSE scraper: per-thread session or a lock; retry budget per tick | `feed/nse_scrape.py:60–89` |

Prerequisites: credentials; Phase 2 (`ingested_at`, provenance). Data: creates T4. Size: **5–7 days**, dominated by API behaviour discovery. Risks: Upstox daily token; Dhan rate limits; both undocumented drifts.
Done when: a parser test per broker on a recorded payload asserts spot within 0.5% of NSE's for the same minute; `/api/health.feed` reports both providers and the last failover; margin from the broker appears in the portfolio layer detail.

---

## Phase 10 — Operations and hardening

| Change | Files |
|---|---|
| Bind localhost by default and document the phone-access case (reverse proxy / tunnel); minimal auth (static token header) on mutating routes; CORS trimmed to 8420 | `run.sh`, `main.py:738–744`, routes |
| Structured logging with snapshot ids; `/api/health` extended (scheduler job states, last run per job, feed errors, evaluator state); remove the wall-clock `last_snapshot_age_seconds` or rename it | `main.py`, `routes/health.py` |
| Backups: nightly copy of `data/irondesk.db` with WAL checkpoint; retention policy for `chain_row` (e.g. keep every tick for 90 days, then EOD only) | `scripts/backup.py`, `scripts/prune.py`, scheduler |
| CI: pytest + `alembic check` + the frontend source-level tests; a smoke test that boots the app against an empty DB | `.github/` or a `make check` |
| Docs: keep `VOLATILITY_METHODOLOGY.md` and `/api/definitions` in lockstep (test exists); `README` run/restore instructions | `docs/` |

Prerequisites: everything above as it lands. Size: **3–4 days**.
Done when: `./run.sh` is the only documented way to start; `curl -X POST /api/positions/manual` without the token is 401; a restore from backup is rehearsed once.

---

## Summary table

| Phase | Theme | Data | Size (days) | Blocks |
|---|---|---|---|---|
| 0 | Integrity, risk classification, definitions, eligibility | T1/T2 | done (2026-11-09) | — |
| 1 | One ticket / one sizer / closed gate / server P&L | T1 | 4–5 | 2, 5, 6 |
| 2 | Point-in-time schema, Alembic, prune, tenor by contract | T1/T2 | 4 | 3, 6, 7, 9 |
| 3 | True VRP, consistent clocks, calibration code | T1 (+T3 to validate) | 6–8 | 4 |
| 4 | PoP/EV, one recommender, persisted decisions | T1 | 5–6 | 5, 8 |
| 5 | Portfolio risk, automatic kill switch, stops | T1 + journal | 4–5 | — |
| 6 | Position lifecycle and journal | T1/T2 | 3–4 | — |
| 7 | Historical option data, events, calibration run | creates T3/T5 | 5–7 + download | 8 |
| 8 | Backtest on real data | T3 | 5–6 | — |
| 9 | Broker feeds, failover, margin | creates T4 | 5–7 | — |
| 10 | Ops, auth, backups, CI | — | 3–4 | — |

Total ≈ 45–56 developer-days excluding data acquisition. Phases 5/6 and 9/10 can
interleave with the T3-dependent track (7→8).

Two decisions the owner must make before Phase 1 ends, because the code now enforces them:
1. `[risk].capital` / `risk_per_trade` — with ₹5 L × 2% every fly/condor is NO TRADE (one lot ≈ ₹65–80k at risk). Either raise the budget or accept that the app recommends only debit verticals.
2. The four closed journal trades (exit debit 0, ₹141k "profit") — correct them or mark them `legacy`; Phase 5's drawdown/streak triggers and any journal statistic are meaningless while they stand.
