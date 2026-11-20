# IRON_CONDOR_V1 — Strategy Specification (version 1)

**Status: NO VALIDATED STRATEGY YET.** This is a rule definition for paper and backtest evaluation only. No performance results exist. Live order code is out of scope.

- **Source of truth:** `backend/rules/definitions/iron_condor_v1.toml`. Loaded and strictly validated at import by `backend/rules/registry.py` (schema in `backend/rules/schema.py`).
- **Not in `config.toml`:** the rules are version-controlled definitions, not runtime settings. `tests/test_rules_v1.py::TestDefinitions::test_rules_are_not_in_config_toml` checks this.
- **Frozen:** version 1 is pinned by content hash in `tests/test_rules_v1.py` (`PINNED_HASHES`, `PINNED_TEMPLATE_HASH`). Template `IC_V1_T1` hashes to `9fcb0d1e4d0f407b40f3a3bc304754932ea000f8df1dcd6c3d95dd4411ccae7b`.
- **Read-only API:** `GET /api/rules`, `GET /api/rules/compare`, `GET /api/rules/{rule_id}?version=N`.

## 0. Version 2 — decision at 15:00:00 IST (2026-11-12)

**What changed.** Version 2 of every IRON_CONDOR_V1 rule_id (the 3 primaries, the 9 + 3 ablations and the 3 DAILYRESEARCH rules) uses template `IC_V1_T2`, which is `IC_V1_T1` with **one** change: `entry.decision_time = "15:00:00"` (was `"10:00:00"`). It is written as `extends = "IC_V1_T1"` plus that one override; the loader (`registry._resolve_extends`) materialises the full template before hashing, so the hash covers every field. `IC_V1_T2` hashes to `85e3b20078e06945ae9019dcf271e21ae61c1ed50d5931924e4d350387b10ca4`. Version 2 also carries assumption **A14** (attached to version 2 only via `[[version_assumptions]]`), which supersedes the "10:00:00" wording of I6 for version 2. The version-2 DAILYRESEARCH rules use regime `DAILY_RESEARCH_V1_1500`, identical to `DAILY_RESEARCH_V1` except its `result_note` names the 15:00 rule.

**Why.** The user's instruction of 2026-11-12: *"can we move it from 10 to 3pm since my laptop wont be open usual at 10"*. This is an operational reason (the laptop that runs the paper job is usually closed at 10:00 IST). **It is not a performance change**: no backtest or paper result was consulted, and no threshold moved.

**What is unchanged.** Version 1 stays byte-for-byte as it was: its 15 content hashes and the `IC_V1_T1` hash are still pinned (`tests/test_rules_v1.py`), its `rule_version` rows are only *linked* to version 2 through `superseded_by` (the one column the triggers allow to be set, once), and its paper evaluations and ledgers stay in the database untouched. In version 2 every profile threshold, the DTE window (11–17 calendar days, target 14), strikes, wings, sizing, every exit (incl. the 15:00 time exit on the last session before expiry), the 60 s next-quote bound (I6), data-quality, forecast-quality and the gate order are the same. Version-2 pins: `tests/test_rules_v2.py`.

**Which version runs where.**
- **Paper:** only the version named by the rules toml `[experiment].paper_rule_version` (= 2; not hashed). The `v1paper_eval` job is scheduled at that version's decision time (15:00); `config.toml [schedule].v1_decision_time` is `"15:00"` and the scheduler warns and uses the rule's time if they ever disagree. Version 2 gets fresh ledgers (ledgers are keyed by rule_id + version). Any still-open paper position of version 1 keeps being marked with version 1's exits.
- **Experiments:** the default rule set is the latest version only (one template per session loop); `RULE_ID@1` still runs version 1. Mixing versions in one run is refused with a clear error.
- **API / UI:** `/api/rules` lists both versions; `/api/rules/compare` defaults to the latest version (`?version=1` for version 1) and reports the template diff to the previous version.

**15:00-specific notes.** The time exit is also at 15:00 but on the last session before expiry; with DTE ≥ 11 the entry session is never that session. ADX(14) at 15:00 uses 15-min bars up to [14:45, 15:00). Event offsets are unchanged (offset 0 = the decision session; an event earlier the same day still counts at offset 0). The RV forecaster is unchanged: its horizon still counts sessions D..E with the full close-to-close D move, although at 15:00 only 30 minutes of D remain (see `backend/forecast/rv.py`; a version-of-the-forecaster question, not a rule change). The daily tier (DERIVED-EOD) is unaffected in substance: it decides on day d's closes either way; only the recorded decision instant (15:00) and the event-knowledge cut-off move.

## 0a. Version 3 — risk sizing 25 % per trade, 25 % aggregate (2026-11-12)

**What changed.** Version 3 of every IRON_CONDOR_V1 rule_id uses template `IC_V1_T3` = `extends = "IC_V1_T2"` (so the 15:00:00 decision is kept) with **two** overrides: `sizing.max_loss_per_trade_frac_equity = 0.25` (was 0.005) and `sizing.max_aggregate_open_risk_frac_equity = 0.25` (was 0.02). Nothing else in the template, no profile threshold, no exit and no gate moved (`tests/test_rules_v3.py` deep-compares `IC_V1_T3` with `IC_V1_T2`: the only differing fields are those two and `template_id`). `IC_V1_T3` hashes to `ed355dec63b889a608b407c6ac2d1829a5c2af84e4628b9364c74eb373a82fed`; primary hashes RELAXED `aa764463…`, BALANCED `b9fba00f…`, STRICT `c9f71cb4…` (full values pinned in `tests/test_rules_v3.py`). Version 3 carries A14 (restated: 15:00 decision) and **A15** (the sizing decision), both via `[[version_assumptions]]` with `version = 3`; versions 1 and 2 do not carry A15 and their hashes are unchanged. The version-3 DAILYRESEARCH rules use regime `DAILY_RESEARCH_V1_1500`.

**Why.** The user's instruction of 2026-11-12: they have ₹2,00,000 of **surplus** capital they accept losing in full, are an experienced options trader, and want the per-trade risk set accordingly (not "₹2,500"). Chosen from the offered options: 25 % of equity per trade, aggregate = per trade. This is a **risk preference, not a performance change**: no backtest or paper result was consulted. The spec default (0.5 %) could not size a single NIFTY lot on any realistic equity — one lot of today's condor risked ₹15,691 against a ₹2,500 limit at ₹5,00,000.

**What it means on ₹2,00,000.** Per-trade budget ₹50,000; aggregate open contractual risk on the variant's own ledger (I2, `per_variant_ledger`) also ≤ ₹50,000; whole lots, floored, minimum 1. Examples (pinned): ₹15,691 per lot → 3 lots (₹47,073); ₹4,400 → 11 lots; ₹60,000 → `REJECTED_RISK_BUDGET`; with ₹40,000 already open on the ledger, ₹10,000 remain and a ₹15,691 lot is refused (aggregate binds). With max 1 open position per variant and aggregate = per trade, the aggregate cap is effectively redundant in normal operation (a new entry is only evaluated with no open position on the ledger); it binds only when open risk is already on the ledger, as in the pinned example.

**Margin is not modelled.** The rule checks contractual max loss only, never SPAN + exposure margin. On ₹2,00,000 roughly 3 lots of a hedged NIFTY condor fit typical margin, which is consistent with the 3-lot result above, but nothing in the rule enforces it.

**Paper.** `[experiment].paper_rule_version = 3` and `[experiment].starting_equity_inr = 200000` (both not hashed). New paper ledgers of version 3 start at ₹2,00,000 with `equity_source = "rules toml [experiment].starting_equity_inr"`; ledgers of versions 1 and 2 keep their own starting equity, and their open positions keep their own version's exits. Experiments without `--equity` now default to the same ₹2,00,000 (recorded with the same source); `config.toml [risk].capital` is still never used silently.

## 0b. Version 4 — IV premium measured at the short strikes (2026-11-12)

**What changed.** Version 4 of every IRON_CONDOR_V1 rule_id uses template `IC_V1_T4` = `extends = "IC_V1_T3"` (15:00:00 decision and 25 % sizing kept) with **one** override: `forecast_quality.iv_premium_measure = "short_strikes_mean"`. The iv_premium gate (gate 9) then compares **mean(IV(short put), IV(short call)) − forecast RV** (vol points) with the unchanged thresholds (RELAXED ≥ 0, BALANCED ≥ 0.5, STRICT ≥ 1), instead of ATM IV − forecast RV. `tests/test_rules_v4.py` deep-compares `IC_V1_T4` with `IC_V1_T3`: the only differing fields are `forecast_quality.iv_premium_measure` and `template_id`; profiles (thresholds) are identical. `IC_V1_T4` hashes to `b95eab68fa9227ee258d3019cf48478c69cb6b4214436012c1246184bee667c4`; primary hashes RELAXED `c052056a…`, BALANCED `4e570b76…`, STRICT `15dc6087…` (full values pinned in `tests/test_rules_v4.py`). Version 4 carries A14 and A15 (restated) and **A16** (this decision), via `[[version_assumptions]]` with `version = 4`. Its DAILYRESEARCH rules use regime `DAILY_RESEARCH_V1_1500` (`research_families.versions = [2, 3, 4]`, not hashed).

**Why.** The user's instruction of 2026-11-12, *"go with option 1"*: measure the IV premium at the short strikes, because a condor sells the ~16-delta wings, which carry put skew and are usually richer than ATM. The reason is **measurement correctness for the structure traded** — the premium the condor sells is at its short strikes. It is **not tuned on any backtest**: no backtest or paper result was used to choose the measure, and no threshold moved. (The 2023–2026 pass-rate figures quoted in the chat that led to the decision describe the version-3 ATM gate; they were not used to set anything in version 4.)

**How the measure is computed (A16).**
- The short strikes are the ones gate 4 (strikes) selected and validated. Gate 9 therefore now **depends on gate 4** for version 4 (`evaluate.IV_PREMIUM_PREREQUISITES["short_strikes_mean"] = ("dte", "strikes")`): if the strikes gate did not pass, iv_premium is `not_evaluated` (as touch_probability). Versions 1–3 keep `("dte",)`.
- **Live (TIER_B_SNAPSHOT):** `chain_row.iv_own` (Black-76, `pricing.py`) of the two short strikes in the selected expiry's **decision snapshot** — the same `ExpiryChain` the legs are selected from (the evaluator checks the snapshot id) and the one the ATM IV reads; a snapshot captured more than 60 s after 15:00:00 is look-ahead and unavailable (I6).
- **Daily (TIER_B_DAILY, DERIVED-EOD):** `pricing.implied_vol` on the **previous session's** traded closes — the daily tier's existing convention for IV (the decision day's closes would be look-ahead) — measured at **that session's own short wings**: the template's short rule (traded OTM, |delta| nearest 0.16, within 0.03) applied to the previous session's chain of the selected expiry, just as the daily ATM IV is taken at the previous session's own forward. The strikes selected on D's closes are *not* looked up on D−1: after a large overnight move their D−1 delta can be far from 0.16 (2025-04-07: the D-selected 20650 PE was a ~2-delta put on 2025-04-04), so the measure would no longer be a 16-delta wing IV. No qualifying wing on D−1 → `unavailable`, never ATM. (2026-11-12 review correction, before version 4 was registered.)
- **RV forecast:** unchanged — the same forecaster (`RV_HAR_V1`), the same holding horizon (D → time-exit session), the same authorisation; one forecast feeds both measures (`gate_inputs.rv_forecast_input`). `[forecasters.IV_PREMIUM]` (not hashed) is NOT changed: the measure is hashed rule content.
- **Missing / invalid short-leg IV** (absent, ≤ 0, > 500 %, non-finite) → gate `unavailable` → `REJECTED_FORECAST_UNAVAILABLE`. **Never an ATM fallback.**
- **Informational ATM premium:** the gate also records `atm_iv_minus_forecast_rv` (passed = null, not gating), plus `short_put_iv`, `short_call_iv`, `short_strikes_mean_iv`, `forecast_rv` and `iv_premium_measure`. The gating metric keeps its name `iv_minus_forecast_rv`, so the decision log's IV-premium column shows the value that decided; the UI marks version-4 rows "K" with the ATM value beside it.

**Schema / hash mechanics.** `ForecastQualityRule.iv_premium_measure` is a NEW field with default `"atm"` and the `OMIT_IF_LEGACY_DEFAULT` marker: `schema.to_plain` leaves it out of the canonical JSON while it equals `"atm"`, so the 45 version-1–3 rule versions keep byte-identical canonical JSON and hashes (pinned in `tests/test_rules_v1/v2/v3.py`, re-checked in v4). Versions 1–3 also evaluate exactly as before: 540 evaluations made with the pre-version-4 code are stored in `tests/fixtures/rules_v1_v3_eval_golden.json` and re-checked.

**2026-11-12 15:00 (verified on a copy of the live DB).** Selected 2026-11-23 expiry, shorts 24,550 PE / 26,000 CE (snapshot 15204). IV(short put) 15.309 %, IV(short call) 15.205 %, mean 15.257 %; forecast RV 16.223 vol pts; **short-strike premium −0.966 vol pts** (ATM premium −1.563, informational). All three version-4 profiles: `REJECTED_IV_PREMIUM`. On this day the wings were only ~0.6 vol pts richer than ATM, not enough to clear 0.

**Paper.** `[experiment].paper_rule_version = 4` (not hashed). Version 4 gets fresh paper ledgers at ₹2,00,000; version-1–3 ledgers, evaluations and open positions stay as stored and keep their own version's exits.

## 0c. Version 5 — no stress / touch / EV gates; IV premium on the session-matched clock (2026-11-18)

**What changed.** Template `IC_V1_T5` = `extends = "IC_V1_T4"` with (a) `entry_gates = ["iv_premium", "adx15", "event_risk"]`: the stress_probability, touch_probability and expected_value gates are **removed** from the rule (never evaluated, not in the result's gate list — state "absent" in the decision log; event_risk stays gate 13); (b) `forecast_quality.iv_premium_clock = "session_matched"` and `iv_premium_rv_horizon = "decision_to_expiry"`. Profiles `RELAXED_P1 / BALANCED_P1 / STRICT_P1` are reused unchanged (same profile hashes; their stress / touch / EV values are inert). Everything else — DTE, strikes, wings, quality, liquidity, credit, sizing, every exit including the emergency rule (which cannot fire: the S7 models are REJECTED), the 15:00 decision, the event gate, ADX15 30 / 25 / 20, thresholds 0 / 0.5 / 1 — is version 4 byte for byte (`tests/test_rules_v5.py`). Version 5 has 3 primaries, the 3 `*_NOADX15` research ablations (paper only; `[[ablations]].versions`, not hashed) and 3 `*_DAILYRESEARCH@5` (regime `DAILY_RESEARCH_V5`: adx15 off only, assumption R2_V5, pending the user). Assumption **A17** documents it; A14–A16 are restated. `IC_V1_T5` hashes to `501954d4ff0540d68620303f3ec3bebeab439c6abf40074b7d6045bbe5c7d648`; primaries RELAXED `2f0c4e9f…`, BALANCED `3f4cde25…`, STRICT `9b24ae50…` (full values pinned in `tests/test_rules_v5.py`). The 60 version-1–4 definitions keep byte-identical hashes (`tests/fixtures/rules_v1_v4_hashes.json`) and evaluations (`tests/fixtures/rules_v1_v4_eval_golden.json`, 1,380 stored before the change).

**Why.** The user's decision of 2026-11-18: *"drop the stress touch expected value and just give me an expected value for each strategy based on all the other rules and simulation"*, and the earlier approval to fix the IV-premium clock mismatch. Not tuned on any backtest; thresholds not re-fit.

**The matched premium (A17).** `premium = 100 · mean(iv_k · sqrt(T_used·252 / N)) − RV_HAR_V1(h)`, k = short put, short call. `T_used` = the T the IV was solved with (live `chain_snapshot.dte_eff`, carried as `ExpiryChain.T_years`; daily the IV session's `T_years`). `N` = close-to-close return units from the IV's as_of (live `data_ts_ist`, daily the previous 15:30 close) to the 15:30 settlement on R = the gate's session list ∪ `MUHURAT_SESSIONS` (`gate_inputs.session_units_to_settlement`, cases A / B / C). `h` = return dates D..X (`gate_inputs.expiry_horizon_sessions`); v4's D..E forecast is recorded as `iv_premium_raw_volpts`'s RV. Missing T_used / N, X or the as_of date not in R, or R disagreeing with the daily_ohlc dates → `REJECTED_FORECAST_UNAVAILABLE`, **never a fallback**. 2026-11-18 15:00:52 (snapshot 16090, X = 2026-12-01): T_used·252 = 10.3277, N = 8.0777, factor 1.13073, matched mean 15.1907 %, RV(h = 9) 14.0569 → **+1.134** (raw −0.622; ATM matched +0.659).

**Paper.** `[experiment].paper_rule_version = 5`: the 6 version-5 variants get fresh ₹2,00,000 ledgers; version-4 rows and ledgers stay stored (UI: "earlier versions" toggle) and its open positions keep their own exits. The S7 model identities stay bound to `IRON_CONDOR_V1_BALANCED@v4` (`s7_contracts.S7_RULE_VERSION = 4`). The expected value the user asked for is produced by the ONE pre-registered simulation in `docs/IRON_CONDOR_V5_EV_PREREGISTRATION.md` (`scripts/v5_ev_report.py`), descriptive only.

## 0d. Version 6 — I6 decision-lag bound 240 s (2026-11-20)

**What changed.** Template `IC_V1_T6` = `extends = "IC_V1_T5"` with **one** override: `data_quality.max_decision_lag_s = 240`. Up to version 5 the single field `max_quote_age_s = 60` bounded both the **staleness** of a quote (`fetched_ts − data_ts`, A2) and the **decision lag** of I6 (the first quotes at/after the decision must be stamped no later than decision + 60 s). Version 6 splits them: `DataQualityRule.decision_lag_bound_s` = `max_decision_lag_s` when set, else `max_quote_age_s`. It bounds every decision-lag / look-ahead check — the inputs' `data_ts − decision`, the selected snapshot's captured and data stamps − decision, the short-strike IV `as_of`, the live ATM IV and per-strike IV snapshot lag (`gate_inputs.iv_premium_input` / `live_strike_ivs`, passed by `experiment.LiveProvider`). The staleness checks (`quote_age_s`, `chain_quote_age_s`) keep 60 s; quotes stamped before 15:00:00 or on another date still fail. `max_decision_lag_s` is omitted from the canonical JSON at its legacy default `None`, so every v1–v5 hash is unchanged. Profiles P1 reused unchanged; 3 primaries + 3 `*_NOADX15` ablations; no `DAILYRESEARCH@6` (the daily tier has no quote stamps, R1, so it would be `DAILYRESEARCH@5` under a new hash). A14–A17 are restated for version 6 and **A18** documents the change. `IC_V1_T6` hashes to `7d10de3baa7ab1842720d5a642e7f04031528d0b572c018ea005c4f68ad513d5` (primaries pinned in `tests/test_rules_v6.py`; v5 hashes in `tests/fixtures/rules_v5_hashes.json`, v5 evaluations in `tests/fixtures/rules_v5_eval_golden.json`, stored before the change).

**Why.** NSE's first stamp at/after 15:00 for the selected expiry trailed by +25 s (2026-11-16), +32 s (11-17), +52 s (11-18); on 11-20 the 2026-12-01 chain stayed stamped 14:59:31 / 14:59:55 through the whole 90 s capture, so every v5 variant was `REJECTED_DATA_QUALITY`. The user's decisions of 2026-11-20: "yea go for it" to a v6 changing only that limit, to 180 s; then, to the follow-up question "how late after 15:00 may NSE's quotes be stamped and still count? You approved 180 s; I then suggested 240 s", the answer "240 s (Recommended)" (NSE's stamp was stuck for at least 95 s on 11-20 and the next stored stamp is 15:04:31, so 180 s might not have been enough). Whether 240 s would have accepted 11-20 is unknown: capture stopped at 15:01:30, and 15:04:31 (+271 s, from the regular 15:05 tick) is not necessarily that day's first post-15:00 stamp. Operational data timing, not performance-driven; no backtest consulted; the daily-tier backtest is unaffected. **Cost:** quotes up to 4 minutes after 15:00 may be used, so fills may differ slightly from a 15:00 price.

**Capture.** `[schedule].v1_decision_capture_window_s = 240` (was 90; not hashed; 15:00:00 → 15:04:00). It must not exceed the paper rule's decision-lag bound (`main._check_capture_window` logs an error at scheduler build) and ends before the 15:05 tick (the full pass that follows may overrun 15:05; that tick then waits for the pass lock); it still stops at the first stamp ≥ 15:00:00.

**Paper.** `[experiment].paper_rule_version = 6`: the 6 version-6 variants get fresh ₹2,00,000 ledgers; version-5 rows are linked by `superseded_by` and stay stored.

## 1. Rule versions

| rule_id (version 1) | kind | profile |
|---|---|---|
| `IRON_CONDOR_V1_RELAXED` | primary | `RELAXED_P1` |
| `IRON_CONDOR_V1_BALANCED` | primary | `BALANCED_P1` |
| `IRON_CONDOR_V1_STRICT` | primary | `STRICT_P1` |
| `<primary>_NOEV` ×3 | ablation | primary's thresholds; `expected_value` gate off |
| `<primary>_NOFORECAST` ×3 | ablation | primary's thresholds; `stress_probability`, `touch_probability`, `expected_value` gates off |
| `<primary>_NOFORECAST_NOADX15` ×3 (S4) | ablation | as NOFORECAST and also `adx15` off. **Research ablation: intraday trend filter not testable on daily data.** New rule_ids; the 9 above are unchanged |
| `<primary>_DAILYRESEARCH` ×3 (Review-B) | stored as `ablation`, `research` regime set | **separate daily-tier research family** (§11): primary's thresholds and template; R1 traded-leg data quality with a spread haircut, R2 `adx15`/stress/touch/EV off, R3 year-complete event coverage for UNION_BUDGET and IN_ELECTION_RESULT. Not in `registry.RULE_VERSIONS`: never run by default or by the paper job |

All 12 versions (and the 3 DAILYRESEARCH versions) use the one template `IC_V1_T1`. Profile thresholds are listed in [RULE_VARIANT_COMPARISON.md](RULE_VARIANT_COMPARISON.md).

## 2. Template `IC_V1_T1` (shared by every variant)

TOML paths are relative to `[templates.IC_V1_T1]`.

### Identity
| Parameter | Value | TOML key |
|---|---|---|
| Family / instrument / structure | `IRON_CONDOR_V1` / `NIFTY` / `iron_condor` | `family`, `instrument`, `structure` |
| Holding horizon | `entry_to_time_exit` | `holding_horizon` |
| Cost model id | `NSE_COSTS_CONFIG_TOML_UNDATED_V0` (today's `backend/quant/costs.py`; the dated model is step S3) | `cost_model_id` |
| Execution assumptions id | `EXEC_NEXT_QUOTE_BID_ASK_V1` | `execution_assumptions_id` |

### Expiry (DTE)
| Parameter | Value | TOML key |
|---|---|---|
| Target | 14 calendar days | `dte.target_calendar_days` |
| Window | 11–17, inclusive | `dte.window_min_days`, `dte.window_max_days` |
| Selection / tie-break | closest to target / later expiry | `dte.selection`, `dte.tie_break` |
| Day count | calendar days from the decision date | `dte.day_count` |
| No eligible expiry | `REJECTED_DTE` | `dte.no_eligible_status` |

### Strikes and wings
| Parameter | Value | TOML key |
|---|---|---|
| Short selection | nearest listed OTM strike by \|delta\| | `strikes.short_selection` |
| Short \|delta\| target / max deviation | 0.16 / 0.03 | `strikes.short_abs_delta_target`, `strikes.short_abs_delta_max_deviation` |
| No valid strikes | `REJECTED_NO_VALID_STRIKES` | `strikes.no_valid_status` |
| Delta convention (A4) | `black76_forward_delta_trading_weighted_252` | `strikes.delta_convention` |
| Strike interval (A3) | dated contract spec cross-checked with listed strikes; mismatch → `REJECTED_DATA_QUALITY` | `strikes.strike_interval_source`, `strikes.strike_interval_mismatch_status` |
| Wing width | 1.0% × spot at decision, rounded **up** to the strike interval | `wings.width_frac_of_spot = 0.01`, `wings.spot_reference`, `wings.rounding` |
| Long leg | nearest listed strike at least the wing width beyond the short; no substitution | `wings.long_leg_rule`, `wings.allow_substitution = false` |
| Quantities | 1:1:1:1 (the schema refuses unequal quantities) | `quantities.*` |

### Entry and execution
| Parameter | Value | TOML key |
|---|---|---|
| Decision time | 10:00:00 Asia/Kolkata, once per trading session | `entry.decision_time`, `entry.timezone`, `entry.frequency` |
| Execution | next executable quotes after the decision; sell at bid, buy at ask (the schema refuses mid fills) | `entry.execution_timing`, `entry.sell_at`, `entry.buy_at` |
| Net credit | must be positive after estimated costs; round-trip cost basis (I4) | `entry.require_positive_net_credit_after_costs`, `entry.credit_cost_basis` |

### Concurrency and sizing
| Parameter | Value | TOML key |
|---|---|---|
| Open positions per variant | max 1, else `REJECTED_ALREADY_OPEN` | `concurrency.max_open_per_variant`, `concurrency.already_open_status` |
| Averaging / pyramiding / rolling / adjusting | all false | `concurrency.allow_*` |
| Risk measure | contractual max loss | `sizing.risk_measure` |
| Per-trade limit | 0.5% of equity at entry (version 3: 25 %, §0a) | `sizing.max_loss_per_trade_frac_equity = 0.005`, `sizing.equity_reference` |
| Aggregate open risk | 2.0% of equity (version 3: 25 %, §0a), scoped across all V1 variants in the same mode and experiment (I2) | `sizing.max_aggregate_open_risk_frac_equity = 0.02`, `sizing.aggregate_scope` |
| Lots | floor to whole lots, minimum 1; one lot over budget → `REJECTED_RISK_BUDGET` | `sizing.lot_rounding`, `sizing.min_lots`, `sizing.over_budget_status` |

Max loss per lot is `(wider wing − gross credit) × lot_size × multiplier` (`evaluate.condor_max_loss_per_lot`).

### Exits (identical for all variants; first trigger wins)
| Exit | Rule | TOML key |
|---|---|---|
| Profit target | liquidation debit ≤ 0.50 × initial net credit | `exits.profit_target_debit_frac_of_credit` |
| Stop A (A1) | liquidation debit ≥ 2.0 × initial gross net credit | `exits.stop_a_debit_multiple_of_credit` |
| Stop B | mark-to-liquidation loss ≥ 0.50 × max contractual loss | `exits.stop_b_loss_frac_of_max_loss` |
| Liquidation pricing | buy shorts at ask, sell longs at bid | `exits.liquidation_pricing` |
| Time exit | 15:00:00 IST on the last trading session before expiry | `exits.time_exit_time`, `exits.time_exit_session` |
| Emergency | stress-transition prob (3 sessions) ≥ 0.35 **or** touch prob ≥ 0.50, on 2 consecutive 15-min readings | `exits.emergency.*` |
| Extreme emergency (immediate action) | **not set**, so the rule is inactive (I7) | `exits.emergency.extreme_*_threshold` (absent) |
| Unresolved bar | adverse first (the stop is assumed to fire before the target) | `exits.unresolved_bar_rule = "adverse_first"` |
| Same-bar priority | emergency > stop > time > profit_target | `exits.simultaneous_priority` |

**Implementation state (S3):** `backend/rules/exits.py` evaluates these exits on one mark at a time, and `backend/rules/ledger.py` writes `shadow_position` / `shadow_mark`. See §7.

### Data quality and liquidity
| Parameter | Value | TOML key |
|---|---|---|
| Max quote age | 60 s, measured as snapshot `fetched_ts − data_ts` (A2) | `data_quality.max_quote_age_s`, `data_quality.quote_age_source` |
| Max decision lag (I6 upper bound) | v1–v5: = max quote age (60 s); v6: 240 s (A18) | `data_quality.max_decision_lag_s` (omitted at its legacy default `None`) |
| Exchange stamp required; quotes at or after the decision (I6) | true / true | `data_quality.require_exchange_stamp`, `data_quality.require_quotes_at_or_after_decision` |
| bid > 0, ask ≥ bid, valid mid | all required → `REJECTED_DATA_QUALITY` | `data_quality.require_*`, `data_quality.data_quality_status` |
| Spread | ≤ 10% of mid → else `REJECTED_LIQUIDITY` | `data_quality.max_spread_frac_of_mid = 0.10`, `data_quality.liquidity_status` |
| Depth | quantity > 0 on the traded side, only if depth is present (I3) | `data_quality.depth_check` |
| Stale after-hours snapshots (A13) | excluded by a filter, never deleted | `data_quality.stale_snapshot_handling` |

### Forecast quality, comparators, stress event
| Parameter | Value | TOML key |
|---|---|---|
| Forecast must be | calibrated, no look-ahead, `as_of` on the decision session (I8), in range | `forecast_quality.*` |
| Unavailable forecast / feature | `REJECTED_FORECAST_UNAVAILABLE` / `REJECTED_FEATURE_UNAVAILABLE` | `forecast_quality.unavailable_status`, `forecast_quality.feature_unavailable_status` |
| Comparators | IV premium `≥`, ADX `<`, stress `<`, touch `≤`, EV `>` 0 | `comparators.*` |
| Stress event (A6, **DRAFT**) | India VIX close-to-close +25% within 3 sessions OR \|NIFTY 1-day return\| ≥ 2.5 × trailing 20-session stdev within 3 sessions | `stress_event.*` |

## 3. Assumptions

Each assumption is listed under `[[assumptions]]` with an id and status, and is part of every version's content hash.

| Id | Topic | Status |
|---|---|---|
| A1 | Stop A = liquidation debit ≥ 2× credit (a loss of about 1× credit) | ACCEPTED_DEFAULT |
| A2 | Quote age = snapshot `fetched_ts_ist − data_ts_ist` (there are no per-quote timestamps); labelled `snapshot_data_ts_vs_fetched_ts` | ACCEPTED_DEFAULT |
| A3 | Strike interval = dated contract spec, cross-checked with that day's listed step; a mismatch or a missing value → `REJECTED_DATA_QUALITY` | ACCEPTED_DEFAULT |
| A4 | Delta = pricing.py default (Black-76 forward delta, trading-weighted T), pinned | ACCEPTED_DEFAULT |
| A5 | No event calendar → `REJECTED_EVENT_RISK`, reason `event calendar unavailable` (chosen over FORECAST_UNAVAILABLE because a calendar is not a forecast) | ACCEPTED_DEFAULT |
| A6 | Stress event definition (above) | **DRAFT_PENDING_USER_APPROVAL** |
| A7 | Primaries reject when the stress forecast is unavailable; the separate NOFORECAST ablation omits forecast gates | ACCEPTED_DEFAULT |
| A8 | Tier C bhavcopy backtest acceptability (audit decision 8) | **not recorded**: not in the definition file; open, and outside the rule |
| A9 | Scraper changes (audit decision 9) | **not recorded**: an operational decision, not in the definition file |
| A10 | ADX(14) only on 15-min bars; missing → `REJECTED_FEATURE_UNAVAILABLE`; daily ADX never substituted | ACCEPTED_DEFAULT |
| A11 | Shadow ledgers in new tables (`shadow_position`, `shadow_mark`) | ACCEPTED_DEFAULT |
| A12 | Historical cost-rate sourcing (audit decision 12) | **not recorded** in the hashed definition. S3 adds the cited, dated schedule `NSE_FO_INDEX_OPTIONS_DATED_V1` (§7.1); v1's `cost_model_id` still names `..._UNDATED_V0` because changing it would change the hash |
| A13 | Stale after-hours snapshots filtered, never deleted | ACCEPTED_DEFAULT |

Gaps that the spec leaves open were filled and flagged as **PROPOSED_IMPLEMENTATION_CHOICE**. The user should confirm them:

- **I1:** a non-positive net credit after costs, or a missing cost estimate → `REJECTED_NO_VALID_STRIKES`. This check is structural and is never ablated.
- **I2:** the 2% aggregate limit spans all V1 variants in the same mode and experiment. **Superseded in behaviour by the user's decision (S3):** each variant is an independent portfolio. The ledger checks the limit against the variant's own equity and open risk. The hashed v1 text is unchanged; see §7.2.
- **I3:** the depth check means quantity > 0 on the traded side, with no size threshold.
- **I4:** the credit check uses estimated round-trip costs.
- **I5:** the event window covers session offsets 0..N.
- **I6:** execution quotes must be stamped at or after 10:00:00. The evaluator also bounds them from above: they must be on the session date and stamped no more than `max_quote_age_s` (60 s) after the decision instant, so later quotes (look-ahead) fail `REJECTED_DATA_QUALITY`. This is how the evaluator reads the existing flag; the hashed version-1 config is unchanged. A different window needs a new version with its own field — version 6 is that version (`max_decision_lag_s = 240`, A18, §0d).
- **I2 (input contract):** `open_risk_inr` has no default. If it is missing, non-finite or negative, the `risk_budget` gate is unavailable and the session is `REJECTED_RISK_BUDGET`. It is never clamped to zero.
- **I7:** the extreme emergency threshold is unset.
- **I8:** a forecast must be dated on the decision session and not after the decision instant.

The DAILYRESEARCH family (§11) adds **R1, R2, R3** with status **PROPOSED_RESEARCH_ASSUMPTION_PENDING_USER**. They are attached (and hashed) only to the three `_DAILYRESEARCH` rule versions, never to a primary or an earlier ablation.

## 4. Status codes

Defined in `backend/rules/status.py`. There is exactly one status per (rule version, mode, experiment, session).

`APPROVED`, `REJECTED_IV_PREMIUM`, `REJECTED_ADX`, `REJECTED_STRESS_PROBABILITY`, `REJECTED_TOUCH_PROBABILITY`, `REJECTED_EVENT_RISK`, `REJECTED_EXPECTED_VALUE`, `REJECTED_LIQUIDITY`, `REJECTED_DATA_QUALITY`, `REJECTED_RISK_BUDGET`, `REJECTED_DTE`, `REJECTED_ALREADY_OPEN`, `REJECTED_NO_VALID_STRIKES`, `REJECTED_FORECAST_UNAVAILABLE`.

**Extension:** `REJECTED_FEATURE_UNAVAILABLE` is not in the user's list. It is used when a feature input (not a forecast) cannot be computed, for example 15-min ADX.

## 5. Gate order

`backend/rules/evaluate.py` (`GATE_ORDER`). Every gate records its state: `passed`, `failed`, `unavailable`, `disabled` or `not_evaluated`. The result is the status of the **first** gate that is failed or unavailable.

| # | Gate | Status when failed or unavailable | Prerequisites |
|---|---|---|---|
| 1 | already_open | REJECTED_ALREADY_OPEN | — |
| 2 | dte | REJECTED_DTE | — |
| 3 | data_quality (stamp, age, quotes after decision, lot size, strike interval) | REJECTED_DATA_QUALITY | — |
| 4 | strikes (selects from `inputs.chain` when no candidate is supplied, then validates: OTM vs spot **and** forward, nearest OTM listed strike to \|Δ\| 0.16, ±0.03, wings) | REJECTED_NO_VALID_STRIKES (REJECTED_DATA_QUALITY when the selector finds a step mismatch or no stored chain for the expiry) | 2, 3 |
| 5 | leg_quotes (bid > 0, ask ≥ bid, mid) | REJECTED_DATA_QUALITY | 4 |
| 6 | liquidity (spread, depth) | REJECTED_LIQUIDITY | 5 |
| 7 | net_credit (I1) | REJECTED_NO_VALID_STRIKES | 5 |
| 8 | risk_budget | REJECTED_RISK_BUDGET | 7 |
| 9 | iv_premium (ATM v1–v3; short strikes v4, §0b) | REJECTED_IV_PREMIUM / _FORECAST_UNAVAILABLE | 2 (v1–v3); 2, 4 (v4) |
| 10 | adx15 | REJECTED_ADX / _FEATURE_UNAVAILABLE | — |
| 11 | stress_probability | REJECTED_STRESS_PROBABILITY / _FORECAST_UNAVAILABLE | — |
| 12 | touch_probability | REJECTED_TOUCH_PROBABILITY / _FORECAST_UNAVAILABLE | 4 |
| 13 | event_risk | REJECTED_EVENT_RISK | — |
| 14 | expected_value | REJECTED_EXPECTED_VALUE / _FORECAST_UNAVAILABLE | 7 |

- Gates 1–8 are always on.
- Gates 9–14 can be switched off by a profile, which is how ablations work. A disabled gate never decides the status.
- The kill switch is **not** a V1 gate.
- The evaluator raises an error unless `decision_ts_ist` is timezone-aware, falls on `session_date` and is exactly 10:00:00.

## 6. What a session evaluates to today

The following was checked by running `evaluate_session` in the scratch copy:

- **Strike selection (step S2) is `backend/rules/select.py`.** `select_condor(chain, decision_ts, spot, template, spec)` runs on a `SessionChain` from either adapter: `LiveSnapshotAdapter` (chain_snapshot/chain_row, `TIER_B_SNAPSHOT`) or `BhavcopyAdapter` (fo_bhavcopy_row, `TIER_B_DAILY`, every result labelled **DERIVED-EOD**). Rules applied:
  - Expiry: S1 `select_expiry` over that day's listed expiries. Live sessions use the exchange listing from the same day's bhavcopy; if the selected expiry was not captured, the result is `REJECTED_DATA_QUALITY`.
  - Strike interval (A3): the dated spec step must equal the listed grid of the selected expiry, and every listed strike must lie on that grid.
  - Shorts: the nearest OTM strike (OTM vs both spot and forward) to \|Δ\| 0.16. **Tie → the further-OTM strike** (smaller \|Δ\|), recorded in `notes`. A deviation above 0.03 is rejected.
  - Wings: `ceil_to_strike(1% × spot, step)`; the long leg is the nearest listed strike at least that far out.
  - Daily rows: an untraded long leg is `REJECTED_NO_VALID_STRIKES`, with no substitution. Daily deltas come from `pricing.py` on the traded close only.
  - Prices: live legs are priced sell at bid, buy at ask. A missing trade-side quote is `REJECTED_DATA_QUALITY`, and the candidate is kept for diagnosis. Daily legs carry close prices labelled "not executable", and `bid`/`ask` stay `None`, so the evaluator's leg-quote gate always rejects a daily candidate.
- **Gate 4 with a supplied candidate** now also checks that each short is OTM and is the chain's nearest strike to the delta target. With no chain to verify against, the gate is `unavailable` (`REJECTED_NO_VALID_STRIKES`).
- **S1 review fixes (evaluator interpretation; version-1 hashes unchanged):**
  - ADX `as_of` must be tz-aware, on the decision session (IST) and at most 15 min old at 10:00.
  - Forecast `as_of` must be tz-aware and is compared in IST.
  - A negative or non-integer open-position count makes `already_open` unavailable.
  - A negative or non-finite cost estimate makes `net_credit` unavailable.
  - `size_by_risk_budget` refuses non-finite or non-positive equity.
  - `record_evaluation` refuses a result whose rule_id, version or hash differs from the rule version it is logged under.
  - `rule_version.superseded_by` must name an existing newer version of the same rule_id. A SQLite trigger enforces this, and `ensure_rule_triggers` adds it to existing databases.
- **Costs (S3):** `costs_dated.est_round_trip_costs_inr_per_lot(schedule, candidate, date)` produces the gate-7 input from the dated schedule. It returns `None` with the reason `costs unavailable for <date>` before 2024-10-12. The evaluator itself is unchanged and still takes the value from its caller.
- **With a supplied candidate and good quotes,** but no forecasts, ADX or calendar, primaries return `REJECTED_FORECAST_UNAVAILABLE` from gate 9 (`TestUnavailable::test_nothing_built_yet_rejects_forecast_unavailable`).
- **Historically,** gate 3 or gate 5 fails on almost every stored session, because bid/ask exist only from 2026-11-09 15:40 onward (`docs/IRON_CONDOR_V1_AUDIT.md` §4).

## 7. Shadow ledgers, exits and dated costs (step S3)

### 7.1 Dated cost schedule

- **Files:** `backend/rules/definitions/costs_in_fo.toml`, loaded strictly by `backend/rules/costs_dated.py`.
- **Records:** each value is a dated record with `effective_from`, a value, a basis and at least one cited source URL. `source_quality` is `primary` (the issuer's own document) or `secondary` (a broker page quoting it).
- **Refusal:** a date before a component's first record raises `CostsUnavailable("costs unavailable for <date>: …")`. Today's rate is never back-filled.
- **First fully covered date: 2023-04-01** (was 2024-10-12 before step D1). Brokerage is cited from the 2020-12-02 archived tariff and the NSE transaction charge from 2021-01-01 (the first incremental slab of each NSE/FA circular, which the broker tariff passed to clients at every archived snapshot opened). The NSE IPFT contribution has no cited value before 2023-04-01, so 2021-01-01 to 2023-03-31 is still "costs unavailable" (only `nse_ipft` is missing).

| Component | Values (effective from) | Source |
|---|---|---|
| Brokerage (assumption: flat-fee broker) | ₹20 per executed order, per leg, per side (2020-12-02; 2024-10-12) | Zerodha tariff (Wayback snapshots 2020-12-02 … 2024-10-12; live page 2026-11-11), secondary |
| STT, sale of option (premium) | 0.05% (2016-06-01), 0.0625% (2023-04-01), 0.10% (2024-10-01), 0.15% (2026-04-01) | NSE/FATAX/32385, /56235, /63809, /73524 |
| STT, exercised option (intrinsic) | 0.125% (in force 2016-06-01), 0.15% (2026-04-01) | NSE/FATAX/32385, /73524 |
| NSE transaction charge (premium, each side) | first slab ₹53/lakh (2021-01-01), ₹50/lakh (2023-04-01), ₹49.50/lakh (2024-04-01); flat ₹3,503/crore (2024-10-01), ₹3,552.99/crore (2026-03-01) | NSE/FA/46730, /56129, /61137, /64232, /73061 |
| NSE IPFT contribution (premium, each side) | ₹50/crore (2023-04-01), ₹0.01/crore (2026-03-01) | NSE/FA/56129, NSE/FA/73061 |
| SEBI fee (premium, each side) | ₹10/crore (2019-04-01), ₹5/crore (2020-06-01), ₹10/crore (2021-04-01) | NSE/FA/40632, NSE/FA/44514 |
| Stamp duty (buy premium) | 0.003% (2020-07-01) | Zerodha bulletin citing the e-Gazette, secondary |
| GST | 18% on brokerage + transaction charge + IPFT + SEBI fee (2017-07-01) | Notification 11/2017-CT(Rate) heading 9971(v) (CGST 9%) |

- **Closing:** a close reverses every leg. A short bought back pays stamp duty and no STT; a long sold pays STT.
- **Gate-7 estimate:** reverses the legs at their entry prices on the entry date's rates. Actual closing costs use the actual exit prices on the exit date.
- **Not modelled:** order splitting above the exchange freeze quantity, and per-order rounding on contract notes.

### 7.2 Ledgers (`backend/rules/ledger.py`)

- **One independent ledger per key:** (rule_id, version, mode, experiment_id), one row in the new `shadow_ledger` table. It stores the starting equity and where that number came from.
- **Equity:** starting equity plus the realised **net** P&L of the ledger's closed positions. If a closed position has an unknown net P&L, the equity is unknown and is never counted as zero.
- **I2 decision, applied as ledger behaviour:** every variant is an independent portfolio (`aggregate_scope = per_variant_ledger`, recorded on each ledger row and each position).
  - The 2% aggregate limit and the one-open-position rule use only the variant's own ledger.
  - The hashed v1 template still says `all_v1_variants_same_mode_and_experiment`. Changing it would change every v1 hash, so v1 is unchanged and a version 2 should pin the new scope.
- **Entry:** refused (`LedgerRefusal` with a status) in any of these cases:
  - the evaluation row belongs to another variant, mode or experiment;
  - the evaluation is not `APPROVED` (unless `allow_unapproved` gives a recorded reason, which is meant only for hand-picked engineering runs);
  - a position is already open (`REJECTED_ALREADY_OPEN`);
  - whole-lot sizing fails against the ledger's equity and open risk (`REJECTED_RISK_BUDGET`);
  - costs are unavailable for the entry date, or the credit minus the estimated round-trip costs is not positive (`REJECTED_NO_VALID_STRIKES`, I1/I4).
- **Stored values:**
  - `shadow_position`: gross credit, opening costs (all components and citations in `costs_json`), contractual max loss, sizing and the time-exit session.
  - Each mark writes a `shadow_mark` row: liquidation debit, gross MTM, emergency count and the full decision in `detail_json`.
  - At exit the ledger stores `gross_pnl_inr`, `exit_costs_inr` and `net_pnl_inr = gross − opening costs − closing costs`. If costs are unavailable on the exit date, `exit_costs_inr` and `net_pnl_inr` stay NULL and the reason is recorded.
- **New columns:** `gross_pnl_inr`, `data_tier`, `result_label` and `costs_json` are nullable columns on `shadow_position`. An existing table gains them through `db/migrate.py` (`ALTER TABLE ADD COLUMN`).

### 7.3 Exits (`backend/rules/exits.py`)

- **Liquidation debit:**
  - Live: buy the shorts at ask, sell the longs at bid.
  - Daily: every leg at its traded close, labelled DERIVED-EOD.
- **Triggers** (C = gross entry credit, L = contractual max loss):
  - Stop A: debit ≥ 2C.
  - Stop B: debit − C ≥ 0.5L.
  - Target: debit ≤ 0.5C.
  - Time: at or after 15:00 IST on the last trading session before expiry. In daily data this is the close of that session, labelled. The session comes from the exchange session list when one is given, otherwise from the `feed.calendar` holiday list, which covers only 2025–2027.
  - Emergency: a calibrated stress probability ≥ 0.35 or touch probability ≥ 0.50 on 2 consecutive readings 15 min apart.
- **Unavailable emergency forecasts:** a missing, uncalibrated, stale or look-ahead forecast is recorded as `emergency check unavailable`. It never causes an exit and it resets the consecutive count.
- **Same-mark priority:** the template's `simultaneous_priority`. In v1 that is emergency > stop > time > profit_target. Note that the S3 task text listed the order as stop, profit target, time, emergency. The hashed template was followed. The two orders agree on stop before target.
- **Unresolved bar:** a mark that carries a worst/best debit range breaching both the stop and the target exits as a stop, filled at the worst debit. A daily mark may not carry a range, because per-leg daily highs and lows are not simultaneous.
- **Incomplete mark:** if any leg lacks an executable price, the ledger makes no exit decision from that mark and records the missing legs. That includes a missing quote, a non-positive price, a zero-volume or untraded row, or a contract absent from the file. Nothing is interpolated. A position that cannot be priced to an exit is marked `unresolved`, never closed at a made-up price.

## 8. Entry-gate inputs with honest availability (step S4)

Gate inputs are built by `backend/rules/gate_inputs.py`. Each one is either a usable value or **unavailable with a specific reason**, and that reason reaches the evaluator unchanged (`ForecastInput.unavailable_reason`, `FeatureInput.unavailable_reason`, `EventWindowInput.unavailable_reason` / `covered_through_offset`; all optional, so older callers are unaffected).

### 8.1 IV premium (gate 9)

- **Value:** (ATM IV of the selected expiry − forecast RV over the holding horizon) × 100, in vol points (versions 1–3). **Version 4 (2026-11-12, A16, §0b):** (mean IV of the selected short put and short call − the same forecast RV) × 100, from the same snapshot / previous-session closes as below; the ATM value is kept as an informational metric.
- **ATM IV, live:** the snapshot `iv_own` of the selected expiry, linear in strike between the nearest OTM put below and the nearest OTM call above the forward. Both strikes must be within 1 % of the forward (`ATM_MAX_DIST_FRAC`). An IV observed more than the decision-lag bound (`data_quality.decision_lag_bound_s`: `max_quote_age_s` = 60 s for v1–v5, `max_decision_lag_s` = 240 s for v6) after the decision is look-ahead and unavailable.
- **ATM IV, daily (bhavcopy):** `pricing.implied_vol` on the **previous session's** traded closes for the same expiry, with the same bracketing rule. The decision day's own closes would be look-ahead at 10:00. The input is labelled TIER_B_DAILY / DERIVED-EOD, one overnight stale.
- **Holding horizon:** h = sessions in [D, E], where E is the time-exit session (last session before expiry). The realised target Σ r² over D..E spans C(D−1)→C(E), which approximates 10:00 D → 15:00 E on daily bars.
- **Forecasters (`backend/forecast/rv.py`):**
  - EWMA, with λ from `[forecasters.RV_EWMA].lambda_` (0.94).
  - HAR-RV (Corsi lags 1/5/22), fitted as a direct h-step regression by OLS, on an expanding window (or rolling, by config).
  - Both use daily close-to-close variances (`rv_measure = "c2c"`; `"on_rs"` = overnight² + Rogers–Satchell is available).
  - Both are fitted **only on bars dated before the decision date**. HAR trains only on origins whose whole target window ends before D. Tests pin this by perturbing every bar ≥ D.
- **Model identity:** `<model_id>@v<version>#<config-hash>` is recorded on the gate metric of every evaluation. The forecaster config lives in `[forecasters.*]` of `iron_condor_v1.toml` and is **not** part of any rule hash.
- **Authorisation:** the RV forecast is a point forecast, not a probability. `calibrated = True` on its ForecastInput means *authorised*. That requires the latest `OOS_EVALUATED` registry row of the exact model/config to hold ≥ `min_oos_obs_before_decision` (250) OOS forecasts whose target ended **before** D. The primary model is `RV_HAR`; it was chosen in the config before the OOS numbers existed, and has not been changed since.
- **OOS evaluation:** `python -m scripts.rv_oos_eval --db <db> [--register]` reports MAE / RMSE / bias in vol points and QLIKE, by year, at h = 5, h = 10 and the V1 horizon, against a trailing 20-session RV benchmark.

### 8.2 ADX(14) on 15-minute bars (gate 10)

`backend/forecast/bars.py` builds the bars and computes ADX:

- **Bars:** built from live `chain_snapshot.spot` samples (status ok; duplicate samples at one instant are de-duplicated), on the session grid 09:15–15:30 IST. Close = last sample; H/L = sample extremes (not traded extremes, labelled). A bar with no sample is a **gap**.
- **ADX:** Wilder's. It is available only when the last 2×14 + 14 warm-up + 1 = **43** grid bars ending at the decision are all complete. The overnight boundary counts as consecutive. Samples at or after 10:00 are never used.
- **Otherwise:** `REJECTED_FEATURE_UNAVAILABLE` with the gap reason. In the bhavcopy era the gate is always unavailable. Daily ADX is never substituted.

### 8.3 Event calendar (gate 13)

- **Taxonomy:** `definitions/events.toml` lists RBI_MPC, IN_CPI, UNION_BUDGET, US_FOMC, US_CPI, US_NFP and IN_ELECTION_RESULT. All seven are `gate.required_types`.
- **Seed:** `definitions/event_calendar_seed.toml`, generated by a scratch builder from saved official pages. Every row cites its URL. It loads into the NEW tables `event_calendar_v1` and `event_schedule_doc_v1`; the old `event_calendar` is untouched.
  - **FOMC:** the Fed's "tentative meeting schedule" press releases (known_at = their release time). Cross-checked against fomccalendars.htm.
  - **RBI MPC:** the RBI schedule press releases and the 2022-02-06, 2022-07-21 and 2025-06-06 reschedule notices (each withdraws the old final day). Cross-checked against every MPC resolution date on the RBI monetary-policy page.
  - **US CPI / NFP:** the BLS schedule pages as captured by the Wayback Machine. known_at = the capture time, which is an upper bound on the real publication time and so conservative. A scheduled date that later disappears is withdrawn at the capture that drops it.
  - **India CPI (step D2):** MoSPI Advance Release Calendars, read from the PDFs' text layer:
    - the 12-month rolling tables (SDDS/NAD calendar of 2020-11-02, 2021-10-01, 2022-07-01; Price Statistics Division calendar of 2023-05-01, 2023-08-01, 2024-01-01, 2024-06-01, 2024-07-01). known_at = the printed "Last updated on" date, end of that IST day. Each covers the 12 months it lists.
    - the annual ARCs for 2024-25 (two versions), 2025-26 and 2026-27 (two versions). Each covers its financial year. known_at = a Wayback capture whose bytes match the fetched file (2024-25, 2025-26), or the date in the MoSPI file name (2026-27), end of IST day.
    - The annual ARCs print the nominal 12th with the footnote "next working day if 12th is a holiday". Weekend dates are rolled to Monday. Weekday holidays are **not** applied, since no holiday list was cited.
    - A later calendar that lists a different date for a month withdraws the earlier event at its own known_at. There is one case: May 2025, 12th → 13th.
    - Release time comes from PIB release 2070932: 17:30 IST, then 16:00 IST from the 12 Nov 2024 release. Both are after the 15:30 close, so a release hits the next session.
    - Ex-post check against the calendars' "Latest Release" / "Released on" columns: 17 months, 1 mismatch. April 2025 was scheduled for the 14th, a weekday holiday, and released on the 15th. The seed keeps the scheduled date, which is what was known.
  - **Union Budget (D2):** PIB releases with their "Posted On" IST time: the Finance Ministry's Halwa-ceremony notes (2021, 2022, 2023, Jul 2024, 2026) and the Parliamentary Affairs Budget Session announcements (2021, 2022, Jan 2024 ×2, Jul 2024, 2025, 2026), plus the existing 2026 AIR item.
    - A release covers from its publication through the budget date, or through the announced session end if it states one.
    - No document covers the rest of any year, so UNION_BUDGET is **partial in every year**. The 2025 ex-post row without a known_at is kept, unused.
  - **General election (D2):** the ECI Press Note of 16 Mar 2024 as released on PIB (PRID 2015237, 19:07 IST). It covers 16 Mar – 06 Jun 2024, with counting on 04 Jun 2024. Every other year is **missing**.
    - **State assembly elections and by-elections are not in the taxonomy** (see events.toml). Adding a type is a rule-level decision.
  - **Consequence (dev DB, D2):** IN_CPI is complete for 2021–2026, but the gate is still available on 0 sessions in every year, because UNION_BUDGET and IN_ELECTION_RESULT cannot be complete from schedule documents.
    - Diagnostic only, nothing changed: without those two types the N=3 window would be complete on 243/246, 246/248, 245/245, 244/246, 246/247 and 187/211 sessions in 2021–2026.
    - Whether to accept a rule-based "no budget / no general-election counting outside announced spans" coverage is a **user decision**. One example is a statutory minimum lead time from an election notification to the poll; it has not been sourced. It is not implemented.
- **Point in time:** at decision T, an event is known iff known_at ≤ T and it was not withdrawn by T. A type is complete for a day iff a schedule document of that type, published by T, covers that day.
- **Availability:** the gate is available for window N only if every required type is complete for every calendar day from the previous session's date through session D+N. Otherwise the result is `REJECTED_EVENT_RISK`, "event calendar incomplete: …", naming the uncovered types and days.
- **Session mapping:**
  - A timed event hits the first session whose 15:30 close is at or after it, so US releases hit the next NSE session.
  - An untimed event (RBI) hits its own date's session, or the next one.
- **Coverage table:** `EventCalendar.coverage_table(years)` gives complete / partial / missing per (type, year).

### 8.4 Stress, touch, EV (gates 11, 12, 14) — S7 models

`backend/forecast/registry.py` defines `StressTransitionModel`, `TouchProbabilityModel` and `ExpectedValueModel` as adapters over the built models (`backend/forecast/stress.py`, `touch.py`, `ev_path.py`; what they are and how they were evaluated: `docs/S7_MODELS.md`, pre-registration `docs/S7_PREREGISTRATION.md` + frozen amendment A1 `docs/S7_PREREGISTRATION_A1.md`) and the append-only `forecast_model_registry` table (model_id, version, config_hash, kind, target, config, trained_until, metrics, status ∈ NOT_BUILT / OOS_EVALUATED / CALIBRATED / REJECTED).

Availability is decided by the registry, never by a default:

- no row matching the built model's identity (its config without the research-DB provenance block) → the input is unavailable with the model's own legacy reason, exactly as before S7 (the stored golden evaluations are unchanged);
- the latest matching row is REJECTED (a pre-registered criterion failed) → unavailable with "registry status REJECTED: not authorised (registry #id; failed pre-registered criteria: …)"; no value is computed;
- CALIBRATED → the model's value at the decision instant; `calibrated` on the gate input means AUTHORISED: ≥ 250 out-of-sample label windows that ended before the decision (the RV rule of §8.1).

Inputs at the decision (`rules/gate_inputs.S7Inputs`, built by both providers of §9.1): stress from closes ≤ D−1 (the decision-time spot is recorded, not used); touch from the selected short strikes and spot, τ on the trading clock to the time-exit session and σ_fc = the authorised RV forecast of the iv_premium gate (prerequisite: strikes); EV from the selected candidate's four legs at their executable prices (daily tier: closes less the R1 haircut), the gross credit, lots = 1 (unit INR per lot), the dated cost schedule, the AVAILABLE stress probability and the CALIBRATED touch model's deployed fit (prerequisite: net_credit). The registry status is checked before any prerequisite. 15-minute readings for the emergency exit (§7.3) are attached to every live mark (`rules/marks.attach_forecast_readings`): stress at daily resolution, touch at the mark's spot and instant; an unavailable reading is "emergency check unavailable" and never an exit.

State on 2026-11-13 (after the amendment-A1 re-evaluations, which corrected the stress sample's feature cut to the frozen D−1 text and re-ran stress and EV honestly — new rows appended, old rows kept as evidence): all three models are REJECTED by their pre-registered criteria (stress: reliability bins out of tolerance; touch: no skill over the climatology; EV: PIT and touch-frequency failures plus the dependency), so gates 11, 12 and 14 remain `REJECTED_FORECAST_UNAVAILABLE` with those reasons on the gate metric. The rules were not changed and the models were not retuned. `GET /api/rules/models` and the TRADING RULES tab show the statuses, criteria and the latest decision's outputs; `scripts/s7_register_models.py --db <db>` re-runs the evaluations and appends rows. The NOFORECAST and NOFORECAST_NOADX15 ablations disable these gates.

## 9. Experiments, reports and the daily paper job (step S5)

### 9.1 Runner (`backend/rules/experiment.py`, CLI `python -m scripts.run_experiment`)

```
python -m scripts.run_experiment --db PATH --tier daily|live --from YYYY-MM-DD --to YYYY-MM-DD \
       [--rules RULE_ID[@N] ...] [--equity N] [--json OUT] [--export-dir DIR]
```

- **One run = one new `experiment_run` row** (uuid4 `experiment_id`). Triggers refuse DELETE, and once a run is `completed` or `failed` no column may change. Reusing an id raises. It records:
  - the rule versions with their content and template hashes;
  - the code git sha (`.git` HEAD; uncommitted changes are not captured, which the config says);
  - the data tier and result label, and the date range;
  - the data sources with row counts in range;
  - the cost schedule id and file hash;
  - the forecaster model refs, the authorisation registry row and the event-calendar source;
  - the starting equity and its source;
  - the config JSON, the status and a summary JSON.
- **`experiment_session`** (append-only) holds one row per exchange session iterated, with `data_present` and the reason when data is missing.
- **Rules:** the default is every registered primary and ablation (12 in version 1).
  - Each variant gets an **independent** `shadow_ledger`. All ledgers start from the same equity, with the same recorded source.
  - Each variant gets exactly one `rule_evaluation` per session (mode `backtest`, `experiment_id` = the run id), including on sessions with missing data.
- **Starting equity:** `--equity N`, or `[experiment].starting_equity_inr` in the rules toml (version 1 ships without one). Otherwise the run is refused. `config.toml [risk].capital` is never used silently.
- **Sessions:**
  - Daily tier: the bhavcopy trade dates, plus `feed.calendar` trading days in years with a complete holiday list (2025, 2026).
  - Live tier: days with ok snapshots, plus calendar trading days.
  - A calendar trading day with no data is evaluated. Gate 2 records "listed expiries unavailable: <reason>" and the result is **`REJECTED_DATA_QUALITY`**. This is an evaluator interpretation: missing listings are a data problem, not a DTE verdict, and the hashed config is unchanged.
  - Before 2025 a missing file cannot be told apart from a holiday, and the session source says so.
- **Daily tier (TIER_B_DAILY, every result DERIVED-EOD):**
  - The decision for session d uses d's bhavcopy closes (S2 `BhavcopyAdapter`). IV comes from d−1 closes and RV from bars dated before d (S4).
  - An APPROVED entry executes at the **next session's traded closes of the same four contracts**. This is the daily analogue of "next executable quote", so a decision is never filled on the bar it was made from.
  - If a leg has no traded close that session, the entry is refused (`EXECUTION_UNAVAILABLE`, no substitution, no later day). The entry is also refused if the next session is the time-exit session or later.
  - The approved-but-unfilled entry counts as open at the next decision.
  - Marks are each later session's closes.
  - **Under version 1 no daily evaluation can be APPROVED:** gate 3 needs an exchange quote stamp and gate 5 needs bid/ask. The daily tier is therefore a rejection-funnel study. The execution path is tested with a test-double evaluator.
- **Live tier (TIER_B_SNAPSHOT):**
  - The 10:00 snapshot rule. An APPROVED entry fills at that snapshot's quotes (sell bid, buy ask), stamped with the snapshot's `data_ts_ist`.
  - Marks are every later ok snapshot of the position's expiry: before the decision, then after it.
- **Entry timing (Review-A, enforced in `Ledger.open` by `check_entry_timing`):** the entry is never before the candidate's decision instant (which must equal the evaluation row's `decision_ts_ist`). TIER_B_SNAPSHOT entries must be on the decision session; TIER_B_DAILY (DERIVED-EOD) entries must be on the next exchange session after it (the supplied session list, else `feed.calendar.next_trading_day`). Any other tier is refused.
- **Live marks (Review-A):** `live_mark_from_snapshot` requires the position's expiry (and checks the symbol) and raises `SnapshotMismatch` for a snapshot of another expiry; each leg is read only at its own strike/type, and a strike the snapshot does not list leaves the mark incomplete (named in the mark source).
- **Order within a session:**
  - Daily: decision → execute the previous session's approval at the close → mark earlier positions at the close.
  - Live: pre-decision marks → decision → fill → post-decision marks.
  - A position still open on or after its expiry date is marked `unresolved`, never closed at a made-up price.
  - Ledger refusals (risk budget, costs) are listed in the summary.
- **Write transactions (Review-B):** the live app writes snapshots into the same SQLite file, so the runner never holds one write transaction across sessions or across any computation. Per session it first does the read-only work (chain load, selection, IV, events), then for each variant reads the ledger state and evaluates with **no write pending**, writes that variant's rows (evaluation, execution, marks, exits) and commits at once; the session row goes with the last commit of the session. A write transaction therefore spans one variant's inserts/updates (milliseconds; the summary records `write_commits` and `max_write_transaction_s`). The runner uses its own connection with `PRAGMA busy_timeout` = 30 000 ms (restored before the connection returns to the pool), so it waits for the app's lock instead of failing. `tests/test_review_b_dailyresearch.py::TestRunnerTransactions` runs a concurrent writer thread on a WAL temp DB with a slow (1.2 s per session) evaluator and requires every app write to get the lock in < 1 s.
- **Failure handler (Review-B):** on an exception the runner marks `failed` only the `experiment_run` row it inserted itself (by primary key). A refused duplicate id never touches the existing run.
- **No look-ahead:**
  - The decision for d reads no bhavcopy row dated after d. A spy test checks every query, and a perturbation test changes every row after a cut-off and checks that nothing up to the cut-off changes.
  - The only rows after d that are read are the next session's closes of an approved entry's contracts.
  - The exchange **session list** (dates only, used for the holding horizon and the event window) is treated as known in advance, because NSE publishes its holiday calendar ahead of the year.

### 9.2 Reports (`backend/rules/reports.py`, read-only)

- **Funnel:** sessions → evaluations → sessions with data → gates 1–14 in evaluator order (a session survives while every gate so far is `passed` or `disabled`) → APPROVED → entered. It also gives status counts, first-failed-gate counts and per-gate state counts. Every gate is recorded, including gates after the first failure.
- **Frequency:**
  - sessions, evaluations, approvals, entries, completed trades, unresolved and open-at-end positions;
  - % of sessions with an entry;
  - average and median trades per month over every month of the range (zero months included);
  - active months, the longest gap (in sessions) and the average holding time (in sessions and calendar days);
  - the `REJECTED_ALREADY_OPEN` count.
- **Monthly** breakdown and **trades** list. **Evaluations** are paginated.
- **Performance:**
  - total return, net expectancy, profit factor, win rate, average win and loss;
  - Sharpe, Sortino, CAGR and Calmar on the realised-equity session curve;
  - maximum drawdown and its duration;
  - historical 95 % VaR and ES per trade, the worst trade and the longest losing streak;
  - cost totals and return on allocated risk;
  - a circular block bootstrap 95 % CI of expectancy (block length ⌈n^(1/3)⌉, B = 10 000, seed 12345);
  - a regime breakdown from the `feature_snapshot.regime` label at entry, or "regime unavailable";
  - Deflated Sharpe (Bailey & López de Prado 2014; trials = variants with ≥ 2 trades) and PBO (CSCV, 16 blocks, months × variants). Each says explicitly when it was not computed.
  - The formulas are in the module docstring.
- **Evidence:** fewer than 30 completed trades gives **insufficient evidence**.
- **Selection** (advisory, `promoted: false` always): best risk-adjusted (highest Sharpe), capital preservation (smallest drawdown with positive expectancy) and most active, all drawn from variants with at least 30 trades. It also lists the variants with insufficient evidence.
  - **Overall:** a variant is a "CANDIDATE FOR REVIEW" only if it is eligible, its bootstrap CI lower bound is above 0, its DSR is at least 0.95, its PBO is below 0.5 (when computed) and the result is not DERIVED-EOD. Otherwise the overall result is **NO VALIDATED STRATEGY YET**. These criteria are a PROPOSED_IMPLEMENTATION_CHOICE.
- **Export:** CSV (performance, frequency, funnel, trades) and XLSX (openpyxl).

### 9.3 API (`backend/api/routes/experiments.py`)

- `GET /api/experiments` lists runs.
- `GET /api/experiments/{id}` returns one run, with `/funnel`, `/frequency`, `/monthly`, `/performance` (which includes the selection), `/trades`, `/evaluations?page&page_size&rule_id&status`, `/export.csv?kind=` and `/export.xlsx`.
- `POST /api/experiments` takes `{tier, from, to, rules?, equity?, equity_source?}` (the CLI has `--equity-source`; both are recorded on `experiment_run.equity_source` and every `shadow_ledger` row) and returns `202 {experiment_id}`. The run happens in a background thread under one in-process run lock; a second POST while it is running gets 409. A body with no equity gets 400.

### 9.4 Daily paper job (`backend/rules/paper.py`; scheduler ids `v1paper_eval`, `v1paper_mark_HHMM`)

- **`v1paper_eval`** runs at the template decision time (10:00 IST, Mon–Fri) and skips exchange holidays.
  - It waits up to 10 min for the 10:00 capture pass to settle (90 s with no new snapshot).
  - It then evaluates every registered primary and ablation on today's 10:00 snapshot through the same `LiveProvider` as the live tier, in mode `paper`, with one ledger per variant (`experiment_id` NULL).
  - An approval opens a **shadow** position. No order is placed; no feed, broker or legacy `position` table is touched.
  - It logs one line per variant.
  - A rerun on the same day is a no-op, because the variant already has today's row and the UNIQUE key refuses a second one.
- **`v1paper_mark_HHMM`** runs at every 15-minute grid time (09:30–15:15). It applies the S3 exits to open paper positions from the snapshots of their expiry captured since the last mark. It waits for the tick's snapshots **at most once per tick** (Review-B): one shared deadline of `WAIT_FOR_CAPTURE_S` from the start of the tick for all open positions, not `WAIT_FOR_CAPTURE_S` per position.
- **New paper ledgers** take their starting equity from `[experiment].starting_equity_inr`, or else from `config.toml [risk].capital`. The source is recorded on `shadow_ledger.equity_source`. At ₹5,00,000, 0.5 % (₹2,500) cannot carry one lot of a 1 %-of-spot-wing condor (about ₹12,000 max loss per lot), so an approval would be `REJECTED_RISK_BUDGET` at entry. This is a test; the user decides the paper equity. **2026-11-12:** the user chose ₹2,00,000 (`[experiment].starting_equity_inr = 200000`) and version 3's 25 % sizing (§0a); the ₹5,00,000 config-capital fallback is still exercised by that test with a toml that has no `starting_equity_inr`.

### 9.5 First runs (dev DB copy, daily tier, all 12 rule versions, equity ₹5,00,000 passed with `--equity`)

| Run | Sessions | Evaluations | Status (each of the 12 variants) | Approved / entered |
|---|---|---|---|---|
| 2025-11-01 → 2026-10-31 (`6930641c-…`) | 245 (0 missing) | 2,940 | REJECTED_DATA_QUALITY 241, REJECTED_DTE 4 | 0 / 0 |
| 2021-01-01 → 2026-11-10 (`e22d5950-…`) | 1,443 (0 missing) | 17,316 | REJECTED_DATA_QUALITY 1,438, REJECTED_DTE 5 | 0 / 0 |

- **Every DTE-valid session stops at gate 3.**
  - All of them fail because the bhavcopy has no exchange quote stamp.
  - On sessions before 2026-01-01 the gate also fails because config.toml has no dated lot size or strike step (41 of the 245 sessions; 1,233 of the 1,443).
- **The primaries are not REJECTED_FORECAST_UNAVAILABLE on daily data,** because gate 3 comes first.
- **Gates after the first failure are still recorded.** For BALANCED over the full range:
  - iv_premium: passed 111, failed 748, unavailable 579, not evaluated 5;
  - stress_probability: unavailable on 1,443;
  - event_risk: unavailable on 1,443.
- **Selection:** NO VALIDATED STRATEGY YET (DERIVED-EOD; no variant has 30 trades). PBO and DSR were not computed (no trades).

### 9.6 S5-finish runs (dev DB copy, all 12 rule versions, after the Review-A fixes)

Research equity runs record `equity_source = "research equity — config capital ₹5,00,000 cannot size one V1 lot at 0.5% risk; user decision pending"`; the ₹5,00,000 runs record `"config.toml [risk].capital ₹5,00,000 (honest config outcome), passed explicitly via --equity"`.

| Run | Equity | Sessions | Status totals (12 variants) | Approved / entered |
|---|---|---|---|---|
| daily 2021-01-01 → 2026-11-10 (`517b2712-…`) | ₹30,00,000 | 1,443 (0 missing) | REJECTED_DATA_QUALITY 17,256, REJECTED_DTE 60 | 0 / 0 |
| daily 2021-01-01 → 2026-11-10 (`53ac5ecb-…`) | ₹5,00,000 | 1,443 (0 missing) | REJECTED_DATA_QUALITY 17,256, REJECTED_DTE 60 | 0 / 0 |
| live 2026-07-27 → 2026-11-10 (`5e41a638-…`) | ₹30,00,000 | 73 (16 missing) | REJECTED_DATA_QUALITY 876 | 0 / 0 |
| live 2026-07-27 → 2026-11-10 (`17e9bb75-…`) | ₹5,00,000 | 73 (16 missing) | REJECTED_DATA_QUALITY 876 | 0 / 0 |

- Equity makes no difference to these results: every session stops at gate 3 (data quality), before gate 8 (risk budget), which is `not_evaluated` on every evaluation in all four runs.
- Live tier: on the 57 days with snapshots, gate 3 fails because the stored quotes have no exchange `data_ts_ist` and the listed strike interval is unavailable (`strike interval: dated spec 50.0 vs listed None`). The 16 other days have no ok snapshot.
- Selection for all four runs: **NO VALIDATED STRATEGY YET** (`promoted: false`). PBO and DSR were not computed because there were no trades.

## 10. Dated contract-spec history (step D1)

`config.toml` now carries `[[contracts.NIFTY.history]]` records from 2021-01-01 (appended; the 2026-01-01 record is unchanged). Each record has a `note` and `sources` (NSE circular URLs); every value was cross-checked with the stored bhavcopy.

| From | Lot | Strike step | Expiry weekday | Circular(s) |
|---|---|---|---|---|
| 2021-01-01 | 75 | 50 | Thursday | NSE/FAOP/30449, 30450, 34531, 39012, 47854; consolidated 44482 (strike interval, expiry day) |
| 2021-04-30 | per contract: expiries ≤ 2021-07-22 → 75, later → 50 | 50 | Thursday | NSE/FAOP/47854 |
| 2021-07-23 | 50 | 50 | Thursday | NSE/FAOP/47854, 56233, 61415 |
| 2024-04-26 | 25 (all contracts) | 50 | Thursday | NSE/FAOP/61415 |
| 2024-11-20 | per contract (exchange-printed lot only) | 50 | Thursday | NSE/FAOP/64625 |
| 2025-01-31 | 75 | 50 | Thursday | NSE/FAOP/64625 |
| 2025-09-01 | 75 | 50 | Tuesday (expiries on/after 2025-09-01) | NSE/FAOP/68589, 68747 |
| 2025-10-29 | per contract: expiries ≤ 2025-12-30 → 75, later → 65 | 50 | Tuesday | NSE/FAOP/70616 |
| 2025-12-31 | 65 | 50 | Tuesday | NSE/FAOP/70616; consolidated 67775 (strike interval) |

- **Lot-size transitions.** NSE re-lots new contracts first, so during a transition the date does not determine the lot. Those records set `lot_size_mixed = true` and `spec.lot_size` is None. `contracts.contract_lot_size(spec, expiry, printed)` resolves the lot of one expiry: the exchange-printed lot (UDiFF `NewBrdLotQty`) if present, else the record's old/new rule (weekly and near-month expiries only, ≤ 60 days out), else unknown. Outside a transition the dated spec decides and a printed lot is a cross-check.
- **Selector.** After the A3 strike check, the selector resolves the lot of the selected expiry. A printed lot that disagrees with the dated spec → `REJECTED_DATA_QUALITY`. The candidate records `lot_size` and `lot_size_source`. The experiment passes this per-contract lot to gate 3, the cost estimate and the ledger.
- **Execution.** A daily approval is refused if the exchange-printed lot of its contracts on the execution session differs from the decision's lot (e.g. the 2024-04-26 re-lot).
- **S2 strict E2E, dev DB copy, bhavcopy 2021-01-01 → 2026-11-11 (1,444 sessions, no A3 bypass):** before D1, REJECTED_DATA_QUALITY 1,232 (1,202 of them "strike interval: dated contract spec None"), SELECTED 185, REJECTED_NO_VALID_STRIKES 22, REJECTED_DTE 5. After D1, SELECTED 1,185, REJECTED_NO_VALID_STRIKES 224, REJECTED_DATA_QUALITY 30 (spot unavailable), REJECTED_DTE 5. No lot mismatch and no selected session with an unknown lot.

## 11. DAILYRESEARCH research family (Review-B)

**A research study, not a V1 result. Every result is DERIVED-EOD and not execution-grade.** The three PRIMARY versions and all nine earlier ablations are unchanged and strict (pinned hashes; `tests/test_review_b_dailyresearch.py::TestPrimariesUnaffected`).

- **Rule versions:** `IRON_CONDOR_V1_RELAXED_DAILYRESEARCH`, `IRON_CONDOR_V1_BALANCED_DAILYRESEARCH`, `IRON_CONDOR_V1_STRICT_DAILYRESEARCH`, version 1, derived by `registry._derive_research` from `[[research_families]]`, `[research_regimes.DAILY_RESEARCH_V1]` and `[[research_assumptions]]` in `iron_condor_v1.toml`.
  - Same template **object** as the primaries (template hash `9fcb0d1e…ccae7b`), same entry thresholds as their profile.
  - The payload differs from the primary's only in `rule_id`, `kind`/`ablation_of`, `description`, the profile's id/name/`enabled_gates`/`require_positive_ev`, the appended assumptions R1–R3, and the added `research` block (`schema.DailyResearchRegime`). The `research` key exists only on these versions, so no earlier hash changed.
  - Stored as `kind = "ablation"` with `ablation_of = <primary>` because the existing `rule_version` CHECK allows only `primary|ablation`; the `research` block in `canonical_json` is what marks the family.
  - Registered as new versions through the immutable store (`store.register_research`, called by `run_experiment` when a research version is named). Not in `registry.RULE_VERSIONS`, so app startup, `default_rules()` and the paper job do not include them. Lookups (`get_rule`, `by_hash`) see them via `registry.ALL_RULE_VERSIONS`.
  - Daily tier only: `run_experiment` refuses them on the live tier, and the evaluator rejects them at gate 3 on any tier other than `TIER_B_DAILY`.

| Id | Difference (this family only) | Where |
|---|---|---|
| **R1** | **Data quality on TIER_B_DAILY.** Gate 3 drops the exchange-stamp / quote-age / I6 checks (lot size and A3 strike interval still apply). Gate 5 requires a bhavcopy row with a positive close for every leg (else `REJECTED_DATA_QUALITY`). Gate 6 requires every leg to have **traded** on the decision session (traded flag and volume > 0, else `REJECTED_LIQUIDITY`). When the rule's long strike did not trade, the selector cannot form the structure; the strikes gate reports that as `REJECTED_LIQUIDITY` for this family (primaries keep `REJECTED_NO_VALID_STRIKES`). On the **execution session** every leg must also have traded: otherwise the entry is refused with status `REJECTED_LIQUIDITY` in the run's `entry_refusals` (a missing row / close: `REJECTED_DATA_QUALITY`); the decision's evaluation row stays APPROVED because it is immutable and the decision may not read the next session. **Prices** are traded closes with a per-leg **spread haircut against us**, h = max(0.05 × close, 0.05 pts): entry sells at close − h and buys at close + h (gate 7 and the execution fill); exit buys shorts back at close + h and sells longs at close − h (`exits.liquidation_debit(mark, research)`, applied by `Ledger.process_mark` on daily marks), floored at 0. | `evaluate.py` gates 3–7, `DailyProvider.execute`, `exits.py`, `ledger.py` |
| **R2** | `adx15`, `stress_probability`, `touch_probability`, `expected_value` gates disabled (not testable on daily data / models not built); `require_positive_ev = false`. `iv_premium`, `event_risk` and gates 1–8 stay on. | profile `enabled_gates` |
| **R3** | For **UNION_BUDGET** and **IN_ELECTION_RESULT** only, a year counts as complete (no event of that type on any other day of it) once a non-withdrawn event of that type dated in that year is seeded from a cited source, point in time from that event's earliest `known_at`. Otherwise coverage is the schedule documents' spans, as for the primaries. RBI_MPC, IN_CPI, US_FOMC, US_CPI, US_NFP are unchanged. | `events.EventCalendar.covered(…, year_complete_types)`, `DailyProvider.research_events` |

- **Haircut value and rationale (R1).** 5 % of the price is half of the widest spread the primary admits (`max_spread_frac_of_mid = 0.10`): a primary fill at bid/ask is at most 5 % of mid away from mid, so the haircut equals the worst per-leg execution cost any primary trade could incur. 0.05 pts is one NSE index-option tick. The close is treated as the mid although it is a last trade. On the dev DB copy's live snapshots (TIER_B_SNAPSHOT, DTE 5–30, 09:45–15:00 IST) the median half-spread was 0.14 % of mid for |Δ| 0.12–0.20 (n = 18 quotes) and 0.31 % for |Δ| 0.02–0.12 (n = 72), so the haircut is much wider than the typical observed half-spread. That sample is too small to calibrate on, which is why the value is derived from the primary's rule, not from the data.
- **R3 coverage with the current seed:** UNION_BUDGET complete in 2021–2026, IN_ELECTION_RESULT complete in **2024 only** (no other general-election year is seeded; none is invented). Outside 2024 the IN_ELECTION_RESULT type is still uncovered except within cited spans, so the event gate stays unavailable (`REJECTED_EVENT_RISK`, "event calendar incomplete") for this family too. Caveat: in 2024 the year became "complete" on the interim-budget announcement (2024-01-29), before the July 2024 budget was announced (2024-07-06); no window of ≤ 3 sessions decided between those dates reaches 2024-07-23, and events still count only once known.
- **Labels:** the run's `config_json.research_family`, the summary's `research_note`, every research position's `provenance` (`research_family`, `research_regime`, `research_note`) and every leg's `price_label` carry "DERIVED-EOD … not execution-grade". The run's `result_label` column stays `DERIVED-EOD`.
- **Tests:** `tests/test_review_b_dailyresearch.py` (primaries unaffected by hash and behaviour, family differs only in R1–R3, store registration, haircut on entry and exit, non-traded leg → `REJECTED_LIQUIDITY`, missing row → `REJECTED_DATA_QUALITY`, R3 only for this family).
- **Validation run (dev DB copy, daily 2021-01-01 → 2026-11-10, ₹30,00,000 research equity, `e7fc9e0e-ecdd-493f-9c19-98e704bc903e`):** completed in 405 s; 5,776 commits, longest write transaction 0.28 s. Approved / entered: RELAXED 6 / 6, BALANCED 2 / 2, STRICT 1 / 1. Every entry is in 2024, the only year where the event gate is available under R3 (IN_ELECTION_RESULT is seeded only for 2024); the event gate is unavailable on about 1,250 of the 1,443 sessions per variant. Other leading rejections per variant: REJECTED_NO_VALID_STRIKES 449, REJECTED_IV_PREMIUM 391–442, REJECTED_RISK_BUDGET 247, REJECTED_LIQUIDITY 206–212. **9 trades in total: far below the 30-trade minimum. Research only, DERIVED-EOD, not execution-grade; NO VALIDATED STRATEGY YET.**
