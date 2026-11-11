# IronDesk — current state

As of 2026-11-09 (Phase 0 complete), describing the working tree of the scratch clone
`scratchpad/irondesk_copy` at commit `6369ed5` plus the uncommitted Phase 0 changes.
Every file:line below was checked against that tree. The live directory
(`~/Downloads/files (1)/irondesk`) is at `6369ed5` and does **not** contain the Phase 0
work (no `backend/quant/eligibility.py`, `risk_profile.py`, `definitions.py`).

Audience: the owner. This is an engineering picture, not a feature list.

---

## 1. Stack

| Layer | What | Notes |
|---|---|---|
| Runtime | Python 3.12 (`/Library/Frameworks/Python.framework/Versions/3.12`) | no venv in repo; `run.sh` pip-installs `requirements.txt` if `fastapi` is missing |
| API | FastAPI + uvicorn, `backend/main.py` (851 lines) | app title "IronDesk", version string still `0.1.0-M1` (main.py:734) |
| DB | SQLite, SQLAlchemy 2 ORM, `data/irondesk.db`, WAL + `foreign_keys=ON` (session.py) | schema from `Base.metadata.create_all` at startup (main.py:695); Alembic present but never applied (see §4) |
| Scheduler | APScheduler `BackgroundScheduler`, IST hard-coded (main.py:75); `schedule.timezone` in config is parsed and ignored (settings.py:34) | since S1 (§10c): one sequential job per regular tick, `misfire_grace_time=None` on every chain job, a `catch_up` interval watchdog, and every listed expiry within `capture_horizon_days` captured |
| Config | `config.toml` → pydantic-settings `Settings` (`backend/settings.py`), `lru_cache`d — a config change needs a process restart | credentials in plaintext in config.toml (gitignored) |
| Numerics | numpy, scipy, pandas; own Black-76 (`quant/black76.py`), own IV solver, spline smile | |
| Market data | `requests` scrape of nseindia.com (`feed/nse_scrape.py`); `yfinance` for daily OHLC (`feed/ohlc.py`) | the only feed that has ever written a row |
| Frontend | one file, `frontend/index.html` (2,500 lines), vanilla JS, served at `/` by FastAPI (main.py:761) | no build step; `[ui].port_frontend=5173` and the 5173 CORS origins (main.py:740) refer to a Vite dev server that does not exist |
| Tests | pytest, hypothesis, httpx `TestClient` | 729 collected: **701 pass, 28 skip** (28.96 s) |

### Run commands

```
./run.sh                       # uvicorn backend.main:app --host 127.0.0.1 --port 8420 --reload --reload-dir backend
                               # (--prod is documented in the header and ignored, run.sh:6)
cd <repo> && /Library/Frameworks/Python.framework/Versions/3.12/bin/python3 -m pytest -q -p no:cacheprovider --tb=short
python3 -m scripts.rebuild_derived   # re-derive iv_own/features/regime for stored snapshots (used after 6369ed5)
```

The process currently serving the owner was not started by `run.sh` (it listens on `0.0.0.0`; nothing in the repo binds that address — run.sh:31 binds 127.0.0.1). Restart via `./run.sh` to bind localhost only. There is no auth anywhere.

### Git state of the scratch clone

```
6369ed5  Data-integrity fixes: calendar, feed, snapshot writer, features, staleness   (2026-11-09)
ce362fc  Baseline: IronDesk as found on 2026-11-09, before data-integrity fixes
```
Uncommitted on top: 17 modified files (+873/−325) and new files `backend/quant/definitions.py` (396 lines), `backend/quant/eligibility.py` (480), `backend/quant/risk_profile.py` (405), `tests/test_definitions.py`, `tests/test_eligibility.py`, `tests/test_risk_profile.py`, `tests/test_adversarial_review.py`, `docs/`. Nothing in Phase 0 was committed.

---

## 2. Data sources

| Source | Module | Status | Provides |
|---|---|---|---|
| **NSE option-chain scrape** | `feed/nse_scrape.py` | the only live provider; `[broker].primary="nse_scrape"`; 14,983 of 14,983 `chain_snapshot` rows have `source='nse_scrape'` | strike ladder with bid/ask/ltp/oi/prev_oi/volume/iv_broker (%), spot (`records.underlyingValue`), India VIX (`allIndices`), the exchange's own `records.timestamp` → `data_ts_ist` (nse_scrape.py:170), `today_ohlc` after a ≥15:30 stamp (nse_scrape.py:240), listed expiries |
| **Daily OHLC** | `feed/ohlc.py` (yfinance `^NSEI`) | live; refreshed at startup and 16:00 (main.py:557, 668); `clean_daily_bars` drops weekends, keeps today's bar only after 15:35 (ohlc.py:22) | 1,416 bars 2021-02-15 → 2026-11-09 in `daily_ohlc`. Caveat: Yahoo prints bars on NSE holidays (e.g. 2026-10-21 Muhurat) and float32 noise (`24250.19921875`); no source/ingested_at column |
| **Dhan** | `feed/dhan.py` | adapter exists, no credentials, **never run against a real response**; would fail on every chain: iterates `data.oc` as a list but it is a dict keyed by strike (dhan.py:140); `expiries()` uses GET with wrong params (dhan.py:81); `spot()`/`india_vix()` raise `NotImplementedError` (dhan.py:98, 101); `india_vix=None` always (dhan.py:165); margin stub (dhan.py:171) | nothing in practice |
| **Upstox** | `feed/upstox.py` | adapter exists, no credentials, unverified; spot taken from the first (lowest-strike, deep-ITM) call's LTP (upstox.py:123) — off by ~20,000 pts; `expiries()` calls `/v2/option/chain` without the required `expiry_date` (upstox.py:56); `iv_broker = vega and iv` evaluates to 0.0 on zero-vega wings (upstox.py:136); `spot()`/`india_vix()` raise (upstox.py:71, 74); token expires daily and `get_settings` is cached, so a new token needs a restart | nothing in practice |
| **Bhavcopy upload** | `quant/bhavcopy.py`, `POST /api/backtest/bhavcopy` | parser targets the legacy pre-July-2024 NSE column names (bhavcopy.py:9, 35–39); no frontend control; imported rows would be stored as `status='ok'` snapshots stamped `T15:30:00` with no tz, no spot, no VIX (bhavcopy.py:228–232) and would outrank live rows in `primary_snapshot`; nothing reads `source='bhavcopy'` | nothing |
| Event calendar | `event_calendar` table | no writer, no endpoint; `event_flag` is always 0 → regime R6 can never fire | — |

Feed selection (`feed/__init__.py:17–46`): `build_feed` picks the configured primary at startup and falls back to NSE only when credentials are blank (init-time `ValueError`). There is no runtime failover; the docstring's "dhan → upstox → nse_scrape" (line 19) is not what the code does.

---

## 3. Database — what is actually populated

Counts from a copy of the live `data/irondesk.db` taken 2026-11-09 (342 MB + 6.7 MB WAL):

| Table | Rows | Reality |
|---|---|---|
| `chain_snapshot` | 14,983 (10,662 `ok`, 4,321 `failed`) | 2026-07-27 → 2026-11-09. See §7 for the after-hours problem. 16 distinct expiries. |
| `chain_row` | 2,481,810 | per-strike legs; `liquid` column is NULL in every row (0 non-null) |
| `feature_snapshot` | 10,662 | one per ok snapshot (1:1 enforced in code only; no UNIQUE on `snapshot_id`, models.py:104) |
| `daily_ohlc` | 1,416 | 2021-02-15 → 2026-11-09 |
| `position` | 5 | all `iron_fly`; see §8 |
| `position_mark` | **0** | marking crashed until 6369ed5; no in-session tick has happened since, so still empty |
| `backtest_run` / `backtest_trade` | 71 / 3,855 | last run 2026-07-30; all constant-sigma Black-76 runs (see §6) |
| `killswitch_state` | 1 (`active=0`) | manual only |
| `recommendation` | 0 | declared (models.py:143–182, incl. `pop_rn/pop_rv/pop_emp/ev_*/cvar_5`) and never written |
| `calibration` | 0 | `_weekly_refit` is a log line (main.py:677–679) |
| `event_calendar` | 0 | no writer |
| `alembic_version` | absent | migrations never applied |

Of the 10,662 ok snapshots only **2,577** carry an in-session timestamp (09:15–15:45), across 54 trading days starting 2026-07-28 15:12:57. That is the usable intraday history: ~8 weeks × ~15 ticks/day × ≤3 expiries.

---

## 4. Schema and migration state

- 12 tables in `backend/db/models.py` (chain_snapshot, chain_row, feature_snapshot, recommendation, position, position_mark, calibration, daily_ohlc, event_calendar, backtest_run, backtest_trade, killswitch_state).
- `backend/db/migrations/versions/001_initial_schema.py` is stale (missing `position.max_loss_pts`, `position.entry_date`, both backtest tables); `env.py:11` inserts `parents[4]` (one level above the repo) on `sys.path`; a stray empty dir `backend/db/{migrations` exists. The schema has only ever come from `create_all`, which cannot add columns to existing tables — the next column added to an existing table will fail at runtime on the live DB.
- Point-in-time gaps: no `ingested_at` on `chain_snapshot` (so the ~11,000 wall-clock-stamped legacy rows are indistinguishable from exchange-stamped ones by schema), no error text on failed rows, no coverage/quality counts per snapshot, no `source`/`ingested_at` on `daily_ohlc`, no `computed_at`/`history_n`/`ohlc_as_of_date` on `feature_snapshot`.
- `position_mark.snapshot_id`, `position.entry_snapshot_id`/`exit_snapshot_id` are plain integers with no FK (models.py:199–200, 237).

---

## 5. What each tab shows (frontend/index.html)

All tabs are one page; `refreshAll()` runs every 5 min (index.html:2493) and `loadLiveSpot()` every 30 s (index.html:2496). API calls made by the page: `/api/health`, `/api/spot/live`, `/api/chain`, `/api/chain/expiries`, `/api/features`, `/api/features/regime`, `/api/definitions`, `/api/strategy/score`, `/api/killswitch`, `/api/killswitch/portfolio`, `/api/killswitch/activate|reset`, `/api/positions` (+`/manual`, PATCH, `/live`), `/api/backtest/run`, `/api/admin/seed`, `/api/admin/refresh`. **Never called by the page:** `/api/recommend`, `/api/candidates`, `/api/journal*`, `/api/features/history`, `/api/chain/history`, `/api/positions/{id}/marks`, `/api/backtest/bhavcopy`.

| Tab | Shows | Source of the numbers |
|---|---|---|
| Dashboard | spot / VIX / IV−RV spread / regime tiles (each with as-of time and ⓘ definition tooltip since Phase 0); expected move (API `em`); strategy selector with "Best fit (ranking only)" + Decision panel + an "Across expiries" line (`expiry_rank_detail`); iron-fly and iron-condor ticket cards for the selected expiry (pills for every compared expiry, excluded ones disabled with the reason), each card with its OWN decision badge, chain/pricing as-of, API sizing and Log button; an **Expiries — side by side** table (dte, ATM IV, RV horizon, VRP, EM, fly/condor credit÷risk, θ/day, BE/EM, decision, score, rank; recommended row highlighted; reasons on hover and on click) | tiles and the selector from `/api/features`, `/api/strategy/score`; **every card, pill and table row from `GET /api/expiries/compare`** (S3). The page prices, sizes and gates nothing: a row without a ticket says so and its Log button is disabled |
| Regime | regime distribution bars, Vol/Pricing/Trend layer grid, feature vector, action line derived from the eligibility decision, static regime note | `/api/features/regime`, `/api/features` |
| Chain | 25 strikes around ATM: ltp/bid/ask/iv_broker/oi | `/api/chain` |
| Ticket | one card per compared expiry (Fly/Condor toggle, default = the API's structure for that row), excluded expiries listed with the reason; "Log RECOMMENDED" row for the API's recommended (expiry, structure) — or the best-ranked one shown blocked; Greeks row from that ticket's chain Black-76 greeks; Sizing panel from `/api/expiries/compare.sizing` (config.toml [risk]) and the row's `n_lots` / `capital_at_risk` / `capital_at_risk_pct`; payoff canvas drawn from `ticket.payoff.points` (per lot, pts and ₹) | localStorage capital / risk % survive only as a labelled **what-if** line that never feeds a logged lot count (`_WHATIF_CAPITAL` / `_WHATIF_RISK_PCT`) |
| Positions | open/closed table, manual-log form, close dialog (pre-filled from `/live` settlement/current value), `/live` panel (PoP, breakevens, MTM, Greeks, risk score) | `/api/positions*` |
| Backtest | form → `/api/backtest/run`; summary tiles Win Rate / Ann. Return / Max Drawdown / Sharpe; trade log | backend; no "theoretical / constant-vol" caveat on the tiles |
| Risk | capital and risk % (localStorage), portfolio capital-at-risk, kill switch toggle, "Killswitch Triggers (config)" grid | grid is six hard-coded strings (index.html:2440 `'8% drawdown'` …), not config; none of those triggers exist in the backend |

---

## 6. Test coverage by module

| Test file | Tests | Covers | Does not cover |
|---|---|---|---|
| test_m1.py | 22 | feed protocol with a MockFeed, DHAN_LIMITER token bucket, calendar basics, staleness arithmetic re-implemented locally | `health.py` itself (0 HTTP coverage), `DhanFeed._parse_chain`, `UpstoxFeed._parse_chain` (no parser test for either) |
| test_m2.py | 129 (28 skipped: IV round-trips with |Δ| outside [0.02, 0.98]) | Black-76 put-call parity/convexity (hypothesis), IV solver round-trip, smile, forward, timeweight | — |
| test_m3.py | 43 | Yang-Zhang, ADX/ER, `compute_features`, regime layers | |
| test_m4.py | 41 | strategy builders, `_evaluate` payoff, liquidity, costs; `test_no_naked_shorts` only asserts `isfinite` (cannot fail) | |
| test_m5.py | 59 | enumerator, scorer dimensions, `recommender._gate` (now dead code, see §9), `build_recommendation` statuses | |
| test_m6.py | 64 | playbook exit rules, `mark_position`, positions CRUD routes | `/positions/{id}/live` pricing path |
| test_m7.py | 55 | journal stats, XLSX importer | |
| test_m8.py | 53 | backtest payoff helpers, metrics, bhavcopy parser on a hand-built legacy CSV | real NSE UDiFF format |
| test_integrity.py | 44 | pins every 6369ed5 fix: holiday calendar, expiry resolution, exchange stamping + dedup, marking, per-day tenor history, `primary_snapshot`, `data_status` (incl. the Phase 0 `snap=` argument), expiry valuation | |
| test_risk_profile.py | 117 | `classify_structure` over 18 structures vs brute-force scan, greeks signs, calendars, all 14 builders at 3 spots bit-identical to the old scan for defined-risk structures, enumerator/gate wiring, strategy-scorer eligibility, backtest `_structure_max_loss`, `/strategy/score` and `/recommend` over TestClient | |
| test_definitions.py | 28 | registry completeness, canonical formulas (PoP vs scipy 1e-9), "no duplicate convention" source greps, `/api/definitions`, `/api/features` as_of/source, frontend source-level checks (no hard-coded 65, no client EM) | |
| test_eligibility.py | 60 | all five layers, `no_trade`/`decide`, recommender integration, both routes incl. the stale-non-primary-expiry regression | |
| test_adversarial_review.py | 14 | 1×2 calendar not defined-risk, zero-credit edge, kill switch reaches both routes' decisions, no-features → no_trade, GREEN path with enough capital, serialised ranked entry re-evaluates identically | |

**Zero HTTP coverage:** `/health`, `/chain*`, `/features/history`, `/killswitch*`, `/positions/{id}/live`, `/candidates*`, `/journal*`, `/backtest/run` (unit level only). `set_active_feed(MockFeed())` in test_m1 (:347, :396) and test_integrity mutates process-global state without restoring it.

---

## 7. After-hours duplicate snapshots (left in place)

Before `6369ed5` the scheduler wrote whatever NSE returned, stamped with download wall-clock time, so the closed market's chain was re-saved every tick all evening with fresh timestamps. In the live DB:

- **8,085** `ok` rows and **2,952** `failed` rows are stamped outside 09:15–15:45 (≈11,000 rows, ~200 MB of `chain_row`). 0 are on weekends.
- The newest `ok` rows are ids **14975–14982**, stamped 2026-11-09 **23:10:39 → 23:20:41** (+05:30), expiries 2026-11-17 and 2026-11-23, spot 25044.65 (= the close). The one genuinely exchange-stamped row from the new writer is id **14983** at 15:40:00, expiry 2026-12-29.
- Consequence today: `primary_snapshot` orders by `ts_ist desc` (common.py:50) and `market_age_seconds` clamps negative ages to 0 (calendar.py:320), so these 23:20 rows are selected as primary and reported **fresh** (`chain_stale=false`) until the first real tick on Wed 2026-11-11 09:20. Their prices are the 15:30 close, so numbers are not wrong, only mis-stamped. After Wednesday's first exchange-stamped row they are outranked naturally.
- Endpoints that order by `id.desc()` (health.py:81, 105; chain.py:49, 67) describe id 14983 while `common.py` describes id 14982 — two different "latest" snapshots at the moment.
- Nothing deletes them. `scripts/rebuild_derived.py` recomputed features over them. A cleanup would be: delete `chain_snapshot` rows with `status='ok'` whose `ts_ist` time-of-day is outside 09:15–15:45 (cascade removes `chain_row`/`feature_snapshot`), then `VACUUM`. Not done, by instruction.

---

## 8. Journal / position data-quality caveats

`position` table (all five `iron_fly`, none has `legs_json`, `entry_snapshot_id`, `exit_snapshot_id`, `costs` or `entry_iv`):

| id | expiry | status | opened | closed | entry_date | lots | credit | exit_debit | realized = net | reason | note |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 | 2026-07-29 | closed | 07-28 18:55 | 07-29 15:30 | **2026-07-07** | 1 | 445.0 | 0.0 | 28,925 | manual | entry_date 3 weeks before opened_ist; logged after hours |
| 2 | 2026-08-25 | closed | 07-29 09:41 | 08-14 15:30 | 07-29 | 1 | 569.14 | 0.0 | 36,994.1 | expiry | "expiry" 11 days before expiry |
| 3 | 2026-09-29 | closed | 08-25 12:42 | **08-25** 15:30 | 08-25 | 1 | 560.9 | 0.0 | 36,458.5 | expiry | closed same day as opened, 35 days before expiry |
| 4 | 2026-09-29 | closed | 08-25 12:51 | 08-28 15:30 | 08-24 | 2 | 300.0 | 0.0 | 39,000 | expiry | entry_date before opened_ist |
| 5 | 2026-09-29 | **paper (open)** | 09-02 14:54 | — | 09-02 | 1 | 512.6 | NULL | NULL | — | expired 2026-09-29 at close **22,716.2** (daily_ohlc), below the lower wing: max loss 637 pts × 65 = **−₹41,405**; the app now flags it EXPIRED with settlement pre-filled; still open in the DB |

- The four closed trades book the full credit as profit (total ₹141,377.6). `exit_debit=0` was the old close-dialog default (fixed in 6369ed5); the PATCH route still accepts any client-supplied `realized_pnl`/`net_pnl`/`exit_debit` with no server-side recomputation (positions.py:375–394).
- `realized_pnl == net_pnl` for all closed rows: the page writes gross into both fields (index.html close dialog); `costs` is NULL. The journal "Net P&L" column is therefore gross.
- Stops: `stop_loss` = 2 × credit (890, 1110, 1121.8, 370, 1025.2) exceeds `max_loss_pts` for #1, #2, #3, #5 — the stop can never fire before max loss (see §9, positions).
- `position_mark` is empty: no position has ever been marked.
- The owner's records were deliberately left untouched.

---

## 9. Known bugs and limitations remaining (exhaustive, by subsystem)

Items fixed in Phase 0 are listed separately in §10. Severity is the auditor's.

### 9.1 Strategies / recommender (`backend/quant/*`, routes `candidates.py`, `recommend.py`, `features.py`)

| Sev | Where | Issue |
|---|---|---|
| high | `recommender.py:53` | `_gate` is **dead code** — `build_recommendation` no longer calls it (eligibility layers replaced it) but `tests/test_m5.py:339–352` and `tests/test_risk_profile.py:421–473` still assert on it, so those tests do not pin production behaviour. |
| high | config + `eligibility.py:336` | With `capital=500000`, `risk_per_trade=0.02` (₹10k) and lot 65, one lot of any 6% fly/condor (~₹65–80k) sizes to 0 lots → every short-premium structure is RED on `n_lots < 1`; `/api/recommend` can only pass debit verticals and `/strategy/score` shows NO TRADE until config is changed. Intended by spec, but a visible change. |
| medium | `eligibility.py:309–348` | No `max_loss <= 0` gate in the trade layer (the old `_gate` had one); a degenerate zero-cap structure with `n_lots>=1` passed via `n_lots_override` would be GREEN. Unreachable through the routes today. |
| medium | `recommender.py:115–132` | `Recommendation.decision` is `None` on the `killswitch` / `stale` / `no_candidates` early returns, so `/api/recommend` has three shapes for "no trade": `decision: null`, `decision: NO_TRADE` (stale_inputs branch, recommend.py:78), and `status: no_trade`. |
| medium | `scorer.py:37` | `_REGIME_AFFINITY["R4"]` gives short_fly 70 / short_condor 65 — a breakout regime scores as the third-best for an ATM fly. The eligibility layer now overrides this (R4 is RED for short gamma), but the ranking dimension is still wrong. |
| medium | `scorer.py:92` vs `strategy_scorer.py:37–39` | Two unrelated VRP→score curves (clamp((vrp+0.01)/0.05) vs lerp(vrp_vp, thr−1, thr+3)); two recommenders still enumerate different candidate sets (14 structures vs fly/condor) and can still disagree on the *ranked* answer. Phase 0 made them agree on freshness and on trade/no-trade only. |
| medium | `scorer.py:105` | `rr_score = max_profit/(max_profit+max_loss)` with no PoP; long-vol `max_profit` is still the ±50% scan edge (kept deliberately for unbounded structures) so rr_score ≈ 95 for long straddles. |
| medium | `candidates.py:21` | `/api/candidates` uses its own `_latest_snap_and_rows` (newest ok snapshot by ts_ist, any expiry, no freshness check) instead of `common.primary_snapshot`/`data_status`; no stale flag in the response. |
| medium | `costs.py:47`, `:154` | Brokerage = ₹20 × orders × **n_lots** (per-order brokerage charged per lot); GST not applied to the SEBI fee; `stt_exercise_rate` defined, never applied. |
| medium | `strategy_scorer.py:107` | Missing vrp/adx/eff_ratio/pin/dte are silently defaulted (0.0 / 20 / 0.5 / 0.0 / 0 → fly DTE score 1.0) and echoed back in `metrics` as if measured. The eligibility layer refuses on missing VRP, but `scores`/`recommendation` still print. |
| low | `strategy_scorer.py:220` | When a live ticket cannot be built, the canonical template is scored instead, so `recommendation`/`eligible` can name a structure whose `fly_ticket` is `null`. The `decision` field is correct. |
| low | `strategies.py:168` | `spot = float(snap.spot or 24000.0)` silent fallback. |
| low | `strategies.py:220` | Builder names (`iron_fly_6pct`, …) differ from the names used by `/strategy/score` (`iron_fly`) and `/api/candidates/{name}`; `GET /api/candidates/iron_fly` 404s. |
| low | `strategy_scorer.py:149` | `confidence` is the winner's own score, not the margin. |
| low | `recommend.py:117–121` | `/api/recommend` emits `vrp` as a raw decimal with no `definitions_version`, `features_as_of` or `source`. |
| low | `liquidity.py` | `_is_atm` treats only the single nearest strike as ATM; `wing_spread_max_abs=3.0` pts is strict. Liquidity is now a hard RED in the trade layer, so this will flag many candidates. Untested against live chains. |
| low | `rnd.py` | `compute_rnd`/`pop_from_rnd`/`ev_from_rnd`/`cvar_from_rnd` implemented and tested, **never called** by any route or module. No model PoP/EV anywhere in candidate scoring. |
| low | `risk_profile.py:184`, `:154`, `:316` | garbage strikes (0 → ZeroDivisionError via `_structural_greek_sign`; NaN/negative accepted, `to_dict()` emits NaN); a payoff touching exactly 0 is listed as a breakeven; a leg set with some legs carrying `expiry` and others not is treated as single-expiry. |
| low | `eligibility.py:292–298` | Long-gamma structures are AMBER whenever VRP ≤ 2 vol pts, so in today's R4/VRP≈0 market `/api/recommend` may answer "AMBER: long_strangle" while `/strategy/score` says NO TRADE. |

### 9.2 Feeds / scheduler / kill switch

| Sev | Where | Issue |
|---|---|---|
| critical | `dhan.py:140`, `:81`, `:98–101`, `:165` | Dhan adapter cannot parse a real response (see §2); never tested. |
| critical | `upstox.py:123`, `:56`, `:136`, `:117` | Upstox spot is a deep-ITM call premium; expiries call is malformed; zero-vega wings store `iv_broker=0.0`; a missing side appends an all-None leg. |
| high | `main.py:214` | Only NSE sets `data_ts_ist`. For Dhan/Upstox the writer stamps download time, performs no `_have_snapshot_at_or_after` dedup, and drops every ok snapshot outside 09:15–15:45 (including the 16:00 EOD chain). |
| high | `feed/__init__.py:32–46` | No runtime failover; init-time only. A token that expires mid-day → endless `failed` rows. |
| high | `settings.py:148–153` | Six `[killswitch]` auto-triggers (`drawdown_trigger_pct`, `loss_streak_n`, `daily_loss_pct`, `model_disagreement_threshold`, `weekend_weight_max`, `iv_solver_fail_rate_max`) referenced nowhere. Kill switch is manual. Since Phase 0 the manual switch **does** reach `/strategy/score` and `/recommend` via the portfolio layer; it still does not gate `POST /api/positions` or `/positions/manual`. |
| medium | `main.py:295`, `:309` | Marking uses `loss_multiple_fly` for every strategy; `entry_dte` falls back to 21.0. |
| medium | `killswitch.py:152–163` | `/killswitch/portfolio` compares **total** open risk against the **per-trade** budget (`risk_per_trade`), so `over_budget` trips after one ordinary position. (The eligibility layer uses its own `portfolio_budget_frac` = 6% default and is consistent.) |
| ~~medium~~ | `nse_scrape.py:60–89` | ~~One `requests.Session` shared across scheduler threads with no lock; weekly and monthly jobs fire in the same second.~~ Resolved in S1: one sequential job per tick (§10c). |
| medium | `ohlc.py:47` | Keeps weekday bars that fall on NSE holidays (`calendar.is_trading_day` says closed, `daily_ohlc` says traded). |
| medium | `main.py:72`, `settings.py:30` | `schedule.timezone` ignored. |
| low | `health.py:81`, `:105`, `:135` | `last_snapshot_age_seconds` is wall-clock and reads the newest row of any status by id; `data_stale` is market-time. The UI can show "6.5 h old" next to `data_stale=false`. |
| low | `main.py:88–106` | `_listed_expiries` serves a stale cached list forever after a feed outage. |
| low | `run.sh:6` | `--prod` ignored. |
| low | `margin_for_basket` (dhan.py:171, upstox.py:147, nse_scrape.py:231) | returns 0 / `not_implemented`; `margin_utilization_max` operates on 0. |
| low | `calendar.py:76–82` | `add_holiday`/`remove_holiday` exist, no route calls them; `NSE_HOLIDAYS` is a hand-maintained set (calendar.py:73). |

### 9.3 Data layer / features / positions

| Sev | Where | Issue |
|---|---|---|
| medium | `positions.py:375–394` | PATCH accepts any `status` and client-supplied P&L/exit_debit; `status='closed'` allowed with `exit_debit=None`; `exit_snapshot_id`/`exit_iv` never set. This is the path that produced §8. |
| medium | `positions.py:920` | `loss_at_stop_inr = (stop_loss_pts − entry_credit) × lots × lot_size` treats the stored stop (a loss amount) as a value threshold — displays half the true stop. |
| medium | `positions.py:855` vs `main.py:334` vs `playbook.py:301` | Three `pct_of_stop` definitions (loss/max_loss_pts, loss/(2×credit), loss/max_loss). With `loss_multiple_fly=2.0` the stop exceeds max loss for flies whose wing width < 3 × credit (4 of 5 journal positions). |
| ~~medium~~ fixed (Phase 1) | `positions.py` /live | The model fallback now prices the position's actual legs via `quant/pricing.price_legs` and takes breakevens from the payoff (`risk_profile.classify_structure`, which now accepts the `direction` leg key); the iron-fly reconstruction remains only for positions without `legs_json`. |
| medium | `positions.py:210` | `POST /positions` drops `max_loss`/`entry_dte`, never sets `entry_date`/`max_loss_pts` → 0 capital at risk. Not called by the page. |
| medium | `features.py` (route) `:349` | `/features/history` orders ASC then limits → returns the **oldest** rows; tenors interleaved; `to_date + "T99"` hack. Unused by the page. |
| medium | `chain.py:207–212` | `/chain/history` filters only strike/opt_type (no symbol/expiry/status). Unused. |
| medium | `pipeline.py:155`, `:201–214` | Tenor series split by `dte_cal ≤ 12` at each snapshot, not by contract: a contract migrates from "far" to "near" as it ages; iv_rank/vrp_z compare against a shifting mixture. |
| medium | `quant/features.py` (`ts_slope`) | `iv_atm − VIX/100` mixes weighted-trading-time IV with calendar-time VIX (~−1 vol-pt bias); for a monthly primary snapshot (dte > 30) the sign semantics invert. Documented in VOLATILITY_METHODOLOGY.md, not fixed. |
| medium | `001_initial_schema.py`, `env.py:11` | Alembic stale and unusable (§4). |
| low | `positions.py:713`, `:750`, `:848` | Hard-coded fallbacks VIX 16.7, spot 24000, `entry_dte` 21.0 (Position has no `entry_dte` column; `getattr` always misses). |
| low | `positions.py:745–755` | `/live` overrides spot/VIX from a live feed call after hours and reports `data_ts = now`. |
| low | `regime.py:286` | `regimes_cfg` accepted and ignored; every `[regimes]` value in config.toml is dead. |
| low | `features.py` (quant) `:47` | ADX Wilder smoothing seeded with the first value, last 43 bars only; `eff_ratio` window hard-coded 20. |
| low | `features.py` (quant) `:264` | `vrp_z`/`rr_25_z` use the whole 600-day lookback with ddof=0 while `iv_rank` uses 252. |
| low | `pipeline.py:287` | `compute_features` exceptions are swallowed; `features_for` then silently serves older features of the same contract (surfaced only via `features_snapshot_id` / `features_as_of`). |
| low | `pipeline.py:160–185` + rebuild | `_load_ohlc_df` includes the snapshot day's bar for ≥15:30 snapshots, but live operation writes that bar at 16:00 → rebuilt history for 15:30–15:45 snapshots differs from what the live system computed. |
| low | `quant/features.py:185–197` | `event_flag` reads the current `event_calendar` table for every historical recomputation (moot while empty). |

### 9.4 Backtest / journal

| Sev | Where | Issue |
|---|---|---|
| high | `backtest.py` | Only mode the UI exposes: one constant σ (`assumed_vix`, default 0.167 = today's VIX) for all history; positions re-marked every day with the **entry** σ, so an IV spike can never hurt a short-premium position. Results are optimistic by construction. **Phase 1:** T is now calendar ACT/365 to the expiry close (`pricing.T_CALENDAR`, was `dte_cal/252`); all pricing goes through `quant/pricing`; stored `backtest_trade` rows predate the change. |
| high | `backtest.py:121`, `:150` | `_last_tuesday` applied to every historical month; NIFTY monthly expiry was Thursday before Sep 2025. No holiday adjustment of the expiry date. |
| high | `bhavcopy.py:9`, `:35–39`, `:228–232` | Legacy format; imported rows would hijack `primary_snapshot` (§2). |
| medium | `backtest.py:374–451` | Second, independent hard-threshold regime classifier; labels in the trade log are not the app's regimes. |
| medium | `backtest.py:456–517` | Sharpe over executed trades only × √12, MDD over initial capital, annualised return simple; `iv_percentile` gate vacuous under constant σ. |
| medium | `routes/backtest.py:172`, index.html Backtest tiles | Runs persisted and displayed with no "theoretical / constant-vol / close-only" marker; every parameter combination is persisted → in-sample cherry-picking. |
| medium | `importer.py:189` | `exit_debit if exit_debit else None` — an explicit 0 is stored as NULL. |
| low | `backtest.py:156` | Fixed first-trading-day entry per month; `max_entry = expiry−10d` vs docstring −5d. |
| low | `backtest.py:707–715` | 8 orders of brokerage charged even on expiry exits; no exercise STT. |
| low | `timeweight.py:27` | `calibrate_weekend_weight` only referenced by tests; Monday `T_eff` formula inverted. |
| low | `journal.py:48`, `:188` | `ir_est` = mean/std of gross pts, mislabelled information ratio. `/api/journal*` unused by the page. |
| low | `routes/backtest.py:38` | `BacktestRunRequest` has no bounds; unknown strategy names silently skipped. |

### 9.5 Frontend

| Sev | Where | Issue |
|---|---|---|
| ~~critical~~ fixed (S3) | `index.html` `quickLogTrade(structure, expiry, source)` | **"Log condor trade" used to log an iron fly.** The button now posts the API condor ticket's legs with `strategy_name:'iron_condor'`, the sizer's `n_lots`, and is gated by that row's own condor decision (tests/test_frontend_canonical.py). |
| medium | `index.html:1283`, `:1317` | **Gate fails open**: if `/api/strategy/score` returns `{error}` or the request fails, `overallDecision()` is null, Log buttons stay enabled and `confirmLogAllowed()` passes behind a `confirm()`. |
| medium | `index.html:1135–1162`, `:1814–1817` | Ticket cards and lot count are still computed client-side (strike rule ±4.8%, one-sided max loss, localStorage budget default **10%**) and labelled "live chain data"; the API's `fly_ticket`/`condor_ticket` (with `risk_profile`) and the eligibility layer's `n_lots` are not what gets journaled (`lots = Math.max(1, sugLots)`). The badge and the card can contradict each other on the same screen. |
| medium | `index.html` ticket cards | Cards show no leg timestamp and ignore `/api/chain` `stale_warning`; the dashboard auto-selects the expiry nearest 21 DTE (often the monthly whose newest chain may be days old) and places the primary chain's badge next to those prices. |
| medium | `index.html:2440` | Kill-switch trigger grid hard-coded. |
| medium | `index.html:665–666`, `:2407–2408` | Capital/risk % from localStorage override backend config for sizing; backend eligibility uses config.toml. Two sizing authorities. |
| low | `index.html:1579` | Condor BS fallback uses `dte_cal||30` and fixed r=6.5%/q=1.3%. |
| low | `index.html:330` | Ticket-tab Greeks never populated. |
| low | `index.html:208` | "Long-run avg 16.7%" VIX subtitle is a literal. |
| low | close dialog / `loadJournal` (index.html:2258) | P&L computed client-side without costs and written to both `realized_pnl` and `net_pnl`; `net_pnl \|\| realized_pnl` falls through on a legitimate 0. |
| low | `index.html` tab switching | tabs addressed by index in places; `h.server_time_ist?.slice(…) + ' IST' \|\| ''` precedence bug renders "undefined IST". |

---

## 10a. What Phase 1 (pricing engine, 2026-11-10) changed — summary

* `backend/quant/pricing.py` is the single pricing engine; `black76.py` is its kernel and no other backend module imports it (enforced by `tests/test_pricing.py`). Consumers rewired: `pipeline.py`, `strategies._evaluate` and `playbook.compute_current_greeks` (both via `pricing.aggregate_greeks`), `backtest.py`, `routes/positions.py` (/live), `definitions.expected_move_model`, `rnd.py`, `features.py` (rate), `main.py` / `scripts/rebuild_derived.py` (`dte_eff` stamp).
* Conventions fixed and documented (`pricing.CONVENTIONS`, `GET /api/definitions` `pricing_*`, definitions v1.1.0): Black-76 on the forward; parity → carry → spot forward; two T clocks (weighted trading /252 with intraday fraction = default for chain data; calendar ACT/365 to 15:30 IST for VIX-σ paths); rate from `[quant].r` only; IV decimal; **vega per vol point**; theta per day of the T clock; gamma per index point; leg sign applied once.
* Finite-difference validation: `pricing.validate_greeks_fd`; 40 new tests in `tests/test_pricing.py` (hypothesis across F ∈ [15k, 30k], K/F ∈ [0.8, 1.2], T ∈ [1/365, 1], σ ∈ [0.05, 1.0], both types; parity; monotonicity; solver round-trip). Suite: 741 passed, 28 skipped.
* Numeric changes (all deliberate, see VOLATILITY_METHODOLOGY.md "Phase 1 changes"): vega ÷ 100 everywhere; intraday `dte_eff`; backtest T basis; carry-forward fallback; `[quant].solver_iv_lo/hi` live; /live prices actual legs; no literal 24000 spot in `strategies._evaluate`.
* Still open from the audit (not in this step): `[risk].vega_budget_per_lakh` / `delta_limit_per_lakh` unread; `entry_dte` not persisted (positions.py `/live` uses 21.0); 0.75 / 2× fallback thresholds in `/live`; ~~`strike_step` not in config~~ (done in step 2, §10b); mixed vega units in `chain_row` rows written before 2026-11-10 until `rebuild_derived.py` is run; `position_mark` history keeps the old unit.

## 10b. What Phase 1 step 2 (contract specifications, 2026-11-10) changed — summary

* `backend/quant/contracts.py` is the single source of truth for contract facts, all READ from `config.toml`: a new `[contracts.NIFTY]` section (currency, cash/european settlement, `settlement_time = "15:30"`, `expiry_weekday = "tuesday"`, `multiplier = 1.0`; `tick_size` deliberately unset) plus dated `[[contracts.NIFTY.history]]` records (`effective_from = 2026-01-01`, `lot_size = 65`, `strike_step = 50` — the values the code previously hardcoded). A lot-size change is appended as a new record; `spec_for(symbol, as_of)` resolves the record in force on a date (a position uses its entry date, a chain its data date, the backtest the run date). A fact config does not state is `None` and the accessor raises `ContractSpecError` — the dependent route answers 422 (manual position, `/live` without legs) or lists the row under `spec_errors`/`skipped` (portfolio summary, journal, analytics) instead of guessing.
* `[risk].lot_size` is removed from config and is now a deprecated alias: `Settings.model_post_init` fills `risk.lot_size` from the primary symbol's spec as of today (a value written under `[risk]` is ignored with a warning). No backend module reads `cfg.risk.lot_size` any more (enforced by `tests/test_contracts.py`); `lot_size_for()` still honours the alias for a config with no `[contracts]` section.
* Literals replaced: lot size 65 (`importer.py`, `backtest.py` default), strike step 50 (`positions.py` ×4, `BacktestConfig.strike_step`), Tuesday weekday (`feed/calendar.py`, `backtest._last_tuesday` → `_last_expiry_weekday`), `15:30` (`positions._is_expired`, settlement `data_ts`, `pipeline`, `health.py`, `nse_scrape.py`, `bhavcopy.py` — all through `calendar.SESSION_CLOSE` / `CLOSING_PRINT_GRACE` or `contracts.settlement_*`), `pricing.time_to_expiry` ends at the contract's settlement time. Strike selection: `strategies._snap`, `features._atm_strike`, `liquidity._is_atm` → `contracts.nearest_listed_strike`; `backtest._snap` → `contracts.round_to_strike` (half-way rounds up, not banker's rounding).
* API: new `GET /api/contracts` (+ `/api/contracts/{symbol}?as_of=`), `contract` block on `GET /api/killswitch/portfolio` (`lot_size` kept) and on `GET /api/strategy/score`, `lot_size` on every `/api/candidates` / `/api/recommend` candidate, `spec_errors` on the portfolio summary, `skipped` on `/api/journal/analytics`; `/api/definitions` gains `contract_lot_size`, `contract_strike_step`, `contract_tick_size`, `contract_settlement` (v1.2.0).
* Frontend: `_CONTRACT` loaded from `/api/contracts` (`loadContracts`); the client-side condor estimate takes strike step, day-count and r/q from it and returns null until loaded; the `365` annualisation and PoP caption read the calendar clock from the API; `step="50"` input hints are set from the spec. `_LOT_SIZE` unchanged (API only).
* Tests: `tests/test_contracts.py` (50): loading, dated selection (65 → 75 at a future `effective_from`, inheritance, pre-record refusal), strike rounding, alias sync/warning/fallback, lot-size change flowing through enumerator / eligibility / recommender / backtest / portfolio / journal / importer with no code change, routes, calendar weekday, settlement time, frontend literal scan. Suite: 791 passed, 28 skipped.
* Not done / caveats: no historical lot-size records before 2026-01-01 are on file (a trade or import dated earlier is refused, not sized); the backtest sizes every cycle at today's spec; `tick_size` stays unset (nothing rounds to tick); the Thursday-expiry era before 1 Sep 2025 has no dated record, so `_monthly_cycles` still applies Tuesday to older months; `ohlc.py` keeps its 15:35 bar-finalisation time (a feed setting, not a contract fact).

## 10c. What S1 (scheduler catch-up + multi-expiry capture, 2026-11-11) changed — summary

* Why: the Mac slept 23:00→09:26 CET on 2026-11-11; APScheduler's default `misfire_grace_time` (1 s) logged every 09:20–13:50 IST tick as *missed* and fetched nothing until 14:05, so the dashboard showed Monday's data until a manual `POST /api/refresh`. The feed also captured only two expiries (weekly 2026-11-17, monthly 2026-12-29) while the exchange listed 2026-11-23 (Nov monthly moved off the 24 Nov holiday) and further weeklies.
* Scheduler (`main._build_scheduler`): every chain job (`snap_HHMM`, `expiry_extra_N`, `eod`, `catch_up`) now has `misfire_grace_time=None`, `coalesce=True`, `max_instances=1` (`_CHAIN_JOB_OPTS`) — a slept-through tick runs exactly once on wake. The three same-second jobs per tick (`snap_`, `snap_monthly_`, `snap_positions_`) are replaced by **one** `snap_HHMM` job → `_tick_snapshot` → `refresh_all_chains()`, so fetches are sequential (the shared `requests.Session` race in §9.2 is gone). Job count 59 → 30. `weekly_refit` keeps the default grace.
* New `catch_up` interval job (`[schedule].catch_up_interval_s`, default 60): when `is_nse_open_now` and the newest ok snapshot is older in **market time** than `[schedule].catch_up_after_s` (unset = `ScheduleSettings.catch_up_after_seconds()` = twice the longest gap between `regular_times`, 60 min with the shipped list) it logs one WARNING line and runs `refresh_all_chains(force=False)`. Never fetches outside the session; goes through the 30 s per-contract throttle and the exchange-time dedupe. `_startup_refresh` applies the same staleness rule (a restart after a captured close makes no feed request; one after a missed close still does, with `force=True`).
* Multi-expiry capture: `[schedule].capture_horizon_days` (45). `main.tracked_expiries(symbol, today)` = weekly target, monthly target, then every exchange-listed expiry with 0 < calendar DTE ≤ horizon (nearest first; the targets are kept even beyond the horizon — 2026-12-29 is 48 days out on 11 Nov). `refresh_all_chains` iterates that list, then open-position expiries (`snapshot_position_expiries`, unchanged, now paced), one `write_snapshot` per contract. Requests inside a pass are spaced by `[schedule].fetch_spacing_s` (1.0 s) or the feed's `limiter` rate if slower (`DhanFeed.limiter` exposed; `_Pacer`). Each result entry gains an `expiry` field (`expiry_type` ∈ weekly / monthly / horizon / position; existing fields unchanged). `/api/chain/expiries` therefore lists every captured expiry (no route change needed); `_expiry_day_snapshot` and `_eod_job` run the same pass.
* `run.sh`: uvicorn is wrapped in `caffeinate -i -s` when the binary exists (macOS idle-sleep guard; no-op elsewhere; lid-close / manual sleep still need `pmset`, outside the repo). Port, bind and flags unchanged.
* Tests: `tests/test_scheduler_catchup.py` (33): job options, one job per tick, catch-up threshold derivation, closed/fresh/stale/empty-DB catch-up cases, startup rule, horizon selection with the holiday-moved monthly, order and result shape, throttle on a second pass, pacing (config and limiter), `/chain/expiries` listing. Suite: **824 passed, 28 skipped**.
* Not done / caveats: `_FETCH_MIN_INTERVAL_S` (30 s) and `_EXPIRY_LIST_TTL_S` (1 h) remain module literals in `main.py`; `time.monotonic()` does not advance during sleep on macOS, so both are effectively extended by the sleep length (harmless for the throttle; the expiry list can be served longer than an hour after a long sleep); the frontend's `loadAllExpiries()` still GETs `/api/chain?expiry=` serially, so ~7 cards load one after another; today's own expiring contract is still fetched only when an open position holds it (as before); `nse_scrape.chain()` still re-downloads `allIndices` per expiry.

## 10d. What S2 (cross-expiry comparison backend, 2026-11-11) changed — summary

* Why: every captured expiry had its own features and chain but nothing read them side by side; the page's "recommended expiry" was a DTE heuristic, every ticket card carried the primary chain's decision, and the stored `vrp` compares a 6-day weekly and a 48-day monthly against the same trailing 20-session realised vol.
* `backend/quant/expiry_compare.py`: `compare_expiries(db, symbol, now, cfg)` builds one row per unexpired expiry whose newest ok chain is fresh (`common.primary_snapshot(expiry=…)` + `data_status(snap=…)` per contract; a stale chain goes under `excluded` with the reason). Per row: tenor (weekly/monthly from the exchange list, calendar rule as fallback), dte_cal/dte_eff/ts_ist/spot, `atm_iv` from the chain's own IVs (`features._atm_iv`), **`rv_horizon`** = Yang-Zhang over `max([features].rv_horizon_min_window, trading sessions in (data date, expiry])` with the window reported (`rv_window`, `rv_window_basis`), `vrp_horizon` = atm_iv − rv_horizon in vol pts, the stored `vrp_20`/`vrp_z`, `em` = `definitions.expected_move_model` at the row's own IV and T, term structure vs the nearest compared expiry, and for iron_fly / iron_condor: the ticket from **the same builder** `/strategy/score` uses (`api.common.ticket_payload`, refactored out of `routes/features.py`), `n_lots`/`capital_at_risk`/`lot_size` from `enumerator.evaluate_candidate`, `credit_to_risk`, `theta_per_day_per_lot`, `theta_to_risk`, `be_width_ratio`, the five-layer `eligibility` and the per-expiry `decision`.
* Ranking: `expiry_score` per (expiry, structure) = 100 × Σ w·clip(value/full, 0, 1) / Σ w over vrp_horizon, credit_to_risk, be_width_ratio, theta_to_risk; weights and saturation values from the new `[expiry_compare]` section (settings `ExpiryCompareSettings`, no literals in code). `recommended` = best-scored GREEN/AMBER pair; when none passes, `recommended = null` and `best_ranked` names the top row with `blocking_reasons`. definitions.py v1.3.0 adds `rv_horizon`, `vrp_horizon`, `credit_to_risk`, `theta_per_day_per_lot`, `be_width_ratio`, `expiry_score`.
* Routes: new `GET /api/expiries/compare` (`routes/expiries.py`) → `{symbol, as_of, horizon_days, rows, excluded, ranking, expiry_ranking, recommended, best_ranked, score_config, pricing, definitions_version}`; nothing cached. `GET /api/strategy/score` gains `expiry_rank` (int or null) and `expiry_rank_detail`; every existing field is unchanged.
* Tests: `tests/test_expiry_compare.py` (25): 3-expiry fixture (6/12/48 dte), window choice, RV equality with `yang_zhang` on the bars known at the snapshot, byte-identical tickets/eligibility vs `/strategy/score?expiry=`, sizer parity, score formula and ordering under the default weights (and a weight tilt flipping it), recommended = null when all RED, kill switch → NO_TRADE everywhere, stale expiry excluded with reason and `expiry_rank = null`, expired contract ignored, registry/config checks. Suite: **849 passed, 28 skipped**.
* Not done / caveats: frontend untouched (the page still builds its own ticket cards and does not call `/api/expiries/compare`); `vrp_z` on a row is the stored 20-day spread's z-score (no history exists for the horizon-matched spread); the eligibility gate still judges on the stored `vrp`, `vrp_horizon` only ranks; `/strategy/score` now runs the comparison on every call (a few ms per expiry, ~7 expiries).

## 10e. What S3 (dashboard consumes the central calculations, 2026-11-11) changed — summary

* Why: the page re-priced tickets in the browser (`buildTicketFromChain`, `buildCondorFromChain`, a flat-VIX Black-Scholes fallback), sized them from localStorage, showed the primary chain's decision on every expiry's card and logged a fly from the condor button.
* `frontend/index.html`: deleted `_bsPrice`, `_normCDF`, `buildCondorFromBS`, `buildTicketFromChain`, `buildCondorFromChain`, `allChainSnaps`, `_annualised`; new `loadCompare()` → `GET /api/expiries/compare` feeds `_structureCard(row, structure, source)` (dashboard fly+condor for the selected expiry; Ticket tab one card per expiry with a Fly/Condor toggle), `renderExpiryTable()` (the side-by-side table, `#cmp-table`, scrolls at phone width), `renderTicketGreeks()`/`renderPayoff()`/`renderSizingPanel()` (the focused = recommended or best-ranked pair), `structureDecision(row, name)` (each card's own gate). `quickLogTrade(structure, expiry, source)` posts the API ticket's legs / `net_credit` / `max_loss` / `n_lots` with `strategy_name = structure`. The Risk tab's capital / risk % are a labelled what-if (`_WHATIF_*`), the Live Portfolio card reads `/api/killswitch/portfolio` only. The strategy selector shows the primary's `expiry_rank_detail`.
* Backend (additive): `api.common.ticket_payload` gains `lot_size`, `net_credit_inr_per_lot`, `max_loss_inr_per_lot` and a `payoff` block (`ticket_payoff`: expiry P&L per lot at {range ends, strikes, breakevens} via `quant/risk_profile.terminal_payoff`, pts and ₹, with `max_profit_*`/`max_loss_*`/`breakevens`/`strikes`/`range`); `/api/expiries/compare` gains `sizing` {capital, risk_per_trade, risk_budget_inr, rule, source} from config.toml [risk] and `structures[*].capital_at_risk_pct`. `/api/strategy/score` tickets carry the same fields (same builder).
* Tests: `tests/test_frontend_canonical.py` (74): deleted names absent, no lot-size / strike-step / 365 literals, every field the page reads exists, quickLogTrade body, what-if isolation, `node --check` of the extracted script, payoff block equals `terminal_payoff` at every point, ₹ = pts × lot size, sizing block = config, /strategy/score payoff == compare payoff. Two older tests that pinned the BS fallback were inverted (test_definitions, test_contracts).
* Not done / caveats: the Market Snapshot KV (expiry, DTE, EM, IV percentile…) still describes the primary chain from `/api/chain` + `/api/features`, not the selected pill; the Chain tab shows the primary chain only; `/api/chain/expiries` is no longer called by the page (still served); the page was exercised with a node stub-DOM harness against TestClient JSON, not in a browser.

## 10. What Phase 0 changed (summary; details in IRONDESK_ARCHITECTURE.md and VOLATILITY_METHODOLOGY.md)

1. **Numeric risk classification** (`quant/risk_profile.py`): every candidate carries a `RiskProfile` from its expiry payoff (kink-node evaluation + tail slopes), never from its name. `max_loss` = contractual cap, else theoretical bound, else ∞. Jade lizard is now `unlimited_downside` (was "defined" with a scan-edge max loss). Backtest sizes on the wider wing. Calendar coverage is per (opt_type, strike) by quantity.
2. **Canonical definitions** (`quant/definitions.py`, `GET /api/definitions`): one registry (31 metrics, version 1.0.0) and one implementation each of `iv_rv_spread`, `to_vol_points`, `expected_move_vix`, `expected_move_model`, `pop_lognormal`, `pipeline.iv_change_1d_pct`. The "VRP" column is labelled IV−RV spread everywhere and documented as not a variance risk premium. `/api/features`, `/features/regime`, `/strategy/score`, `/positions/{id}/live` carry `as_of`/`features_as_of` and `definitions_version`. Frontend: one `fmtVolPts()`, no client-side expected move, lot size only from `/api/killswitch/portfolio`, dead BS fly builder removed, tooltips from the registry.
3. **Eligibility gate** (`quant/eligibility.py`, `[eligibility]` in config.toml): ranking ≠ permission. Five layers (ranking, market_suitability, trade_eligibility, portfolio_approval, execution_approval=PAPER_ONLY), worst-of → GREEN/AMBER/RED, portfolio-level NO_TRADE with reasons. Wired into `/api/recommend` (`decision`, per-entry `eligibility`, status `no_trade`) and `/api/strategy/score` (`decision`, `eligibility.{iron_fly,iron_condor}`); frontend Decision panel, disabled Log buttons on RED/NO_TRADE, Regime-tab action line derived from the same decision.
4. **Verification fixes**: `data_status(..., snap=)` judges the chain actually being described (a stale non-primary expiry no longer inherits the weekly's freshness); 1×2 calendar no longer "defined".
5. Tests 481 → **701 pass, 28 skip**.
