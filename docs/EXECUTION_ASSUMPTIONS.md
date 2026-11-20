# IRON_CONDOR_V1 — Execution Assumptions

**Shadow / paper only.** No code path described here places an order or touches a broker, a feed or the legacy `position` table. Every assumption below was checked against the code named next to it. Rule thresholds are in [STRATEGY_V1_SPECIFICATION.md](STRATEGY_V1_SPECIFICATION.md) and the run procedure is in [BACKTEST_METHODOLOGY.md](BACKTEST_METHODOLOGY.md).

> **2026-11-12 — rule version 2: decision at 15:00:00 IST.** On the user's operational instruction (the laptop is usually not open at 10:00; *not* a performance change) version 2 of every rule decides at 15:00:00 instead of 10:00:00 (template `IC_V1_T2`, assumption A14). Paper trading now runs version 2 only. Everything below holds for both versions with "the decision instant" read as 10:00:00 (version 1) or 15:00:00 (version 2): the fill is still the decision snapshot's bid/ask, I6 still requires quotes stamped at/after the decision and within 60 s, the time exit is still 15:00 on the last session before expiry. Capture side (not a rule): at the decision time the paper job holds the feed lock for the whole decision-capture window (90 s), then runs the decision-time full pass, then evaluates — no other capture job competes in that second (2026-11-12 lock fix). Consequence: the expiries outside the DTE window and open-position expiries (e.g. a position's time-exit expiry on E−1) get their 15:00 fetch only after the capture returns — typically 15:00:25–15:00:45, at most 15:01:30 plus the pass time — so the "≤ 15-min sampling" of the mark grid is per cron tick, with up to the capture window of extra delay at the decision minute. The 15:00 paper mark waits for that snapshot (up to 600 s); none is lost. A decision-time run that fires more than 60 s early (the misfire catch-up of a missed decision run, firing on wake the next morning) skips the capture without taking the feed lock; a paper mark job whose grid time is still in the future on wake marks what is stored, without waiting. If the laptop opens after the window (e.g. 15:20), the late run skips the capture and the evaluation is rejected (no chain in the 15-min window → `REJECTED_DATA_QUALITY` naming the missing decision-window snapshot and the nearest snapshot of the day: at the `data_quality` gate when the day has an exchange listing, at the `dte` gate when there is no listing at all yet, as on a same-day run before the bhavcopy — until 2026-11-12 the same-day case was mislabelled `REJECTED_DTE` "listed DTEs: none"; a chain more than 60 s after 15:00 → `REJECTED_DATA_QUALITY`), never filled at a later quote.

> **2026-11-12 — special sessions.** A Diwali Muhurat session (one hour, hours per the saved NSE circular in `forecast/stress_labels.py` `MUHURAT_SESSIONS`) has no 10:00/15:00 decision instant and does not close at 15:30. It is not a decision session (its evaluation row is `REJECTED_DATA_QUALITY` with reason "special session: …"), not a daily execution session (an approval whose next session is a Muhurat session is refused, never filled at closes stamped 15:30 and never moved to a later day), and gets no mark (daily or live); the paper evaluation and paper mark jobs skip the day with that reason, and its snapshots are never used as marks on a later tick. Its closes stay in the price series (IV, RV, event windows). **Only dates already listed in `MUHURAT_SESSIONS` are recognised** — the list holds past dates with saved circulars; a future Muhurat session is handled as a normal session unless its date and circular are added before the day.

> **2026-11-12 — rule version 3: sizing 25 % per trade, 25 % aggregate, ₹2,00,000 paper equity.** On the user's instruction (surplus capital they accept losing; experienced trader) version 3 (template `IC_V1_T3` = version 2's 15:00 template with only the two sizing fractions changed, assumption A15) caps contractual max loss at 25 % of equity per trade and 25 % in total open risk on the variant's own ledger. A risk preference, not a performance change. Paper runs version 3 on new ledgers starting at ₹2,00,000 (`[experiment].starting_equity_inr`, recorded as the equity source). Fills, costs, exits and I6 are exactly as for version 2. **Margin is not modelled** — about 3 lots of a hedged NIFTY condor fit ₹2,00,000 of typical SPAN + exposure margin, and the rule happens to size ~3 lots of a ₹15–16k-max-loss condor, but no margin check exists.

> **2026-11-12 — rule version 4: IV premium measured at the short strikes.** On the user's instruction ("go with option 1"; measurement correctness for the structure traded, not tuned on any backtest) version 4 (template `IC_V1_T4` = version 3 with only `forecast_quality.iv_premium_measure = "short_strikes_mean"`, assumption A16) gates on mean(IV(short put), IV(short call)) − forecast RV, thresholds unchanged. Point in time: live, the IVs are the selected expiry's decision-snapshot `iv_own` at the two short strikes — the same snapshot the legs are selected and filled from (stamped at/after 15:00:00 and within 60 s, I6); daily (DERIVED-EOD), implied vols of the previous session's traded closes at that session's own 16-delta short wings (template short rule applied to the D−1 chain, as the daily ATM IV uses D−1's own forward; D-selected strikes are not looked up on D−1). Missing short-leg IV → `REJECTED_FORECAST_UNAVAILABLE` (no ATM fallback); strikes not selected → the gate is not evaluated. Paper runs version 4 on new ₹2,00,000 ledgers. Fills, costs, sizing, exits and I6 are exactly as for version 3.

> **2026-11-18 — rule version 5: no stress / touch / EV gates; IV premium on the session-matched clock.** On the user's decision ("drop the stress touch expected value …", A17) version 5 (template `IC_V1_T5`) has no stress, touch or EV gate and compares the short-strike IVs, rescaled by sqrt(T_used·252 / N), with the RV forecast over decision..expiry. Fills, costs, sizing (25 %), exits (incl. the emergency rule, which cannot fire while the S7 models are REJECTED) and I6 are exactly as for version 4. Paper runs version 5 on new ₹2,00,000 ledgers; version-4 rows stay stored.

> **2026-11-20 — rule version 6: I6 decision-lag bound 240 s.** On the user's decisions (A18: 'yea go for it' to a 180 s proposal, then '240 s (Recommended)' to the follow-up question; NSE's first post-15:00 stamp trailed by +25 / +32 / +52 s on 11-16..18 and by more than the whole 90 s capture on 11-20, when every v5 variant was `REJECTED_DATA_QUALITY`) version 6 (template `IC_V1_T6` = `IC_V1_T5` + `data_quality.max_decision_lag_s = 240`) accepts first quotes stamped up to 240 s after 15:00:00; quote age (`fetched_ts − data_ts`, A2) stays ≤ 60 s and quotes before 15:00:00 still fail. The decision capture window is 240 s (was 90 s; 15:00:00 → 15:04:00) and still stops at the first stamp ≥ 15:00:00; the late fetches described above can then come up to 15:04:00 plus the pass time (the 15:05 tick waits for the feed lock; the 15:00 paper mark waits up to 600 s). **Cost:** the fill may be at quotes up to 4 minutes after 15:00, so it can differ from a 15:00 price. Operational, not performance-driven; the daily-tier backtest is unaffected. Fills, costs, sizing, gates and exits are exactly as for version 5. Paper runs version 6 on new ₹2,00,000 ledgers; version-5 rows stay stored.

## 1. Entry fills

| | Live tier / paper (`TIER_B_SNAPSHOT`) | Daily tier (`TIER_B_DAILY`, **DERIVED-EOD**) |
|---|---|---|
| Decision | `entry.decision_time`, once per session: 10:00:00 IST (version 1), 15:00:00 IST (version 2) | Day d's bhavcopy closes, recorded at the decision instant (10:00 v1 / 15:00 v2) |
| Fill instant | The decision snapshot itself, stamped with its `data_ts_ist` (or its captured time if no stamp; gate 3 already refuses a missing stamp) — `LiveProvider.execute` | The next exchange session's 15:30 close — `DailyProvider.execute` |
| Fill prices | Sell the shorts at **bid**, buy the longs at **ask** (`entry.sell_at = "bid"`, `entry.buy_at = "ask"`; the schema refuses mid fills) | Each leg's **traded close** on the next session. This is not a bid/ask and is labelled "not executable" |
| Quote timing | I6: stamped at or after the decision instant (10:00:00 v1 / 15:00:00 v2–v6) and no more than `data_quality.decision_lag_bound_s` after it (60 s = `max_quote_age_s` for v1–v5; 240 s = `max_decision_lag_s` for v6, A18), on the session date; quote age = `fetched_ts − data_ts` ≤ 60 s (A2) — `evaluate.py` gate 3 | No quote stamp exists, so gate 3 always fails under version 1 |
| Refused when | No timestamp for the decision snapshot's quotes | Any leg untraded on the next session, no data that session, the next session is on or after the time-exit session, the exchange-printed lot changed, or the net credit at those closes is not positive. Nothing is substituted and no later day is used |

**DAILYRESEARCH family (R1, daily tier only):** the next-session fill is each leg's traded close with a spread haircut against us, h = max(0.05 × close, 0.05 pts): sell legs at close − h, buy legs at close + h. Every leg must have traded (volume > 0) on the decision session and on the execution session; an untraded leg on the execution session refuses the entry with `REJECTED_LIQUIDITY` (a missing row or close: `REJECTED_DATA_QUALITY`). Rationale and limits: STRATEGY_V1_SPECIFICATION.md §11. Not execution-grade.

## 2. What is **not** modelled

- **Slippage or market impact beyond the quoted touch.** Live fills are exactly at the stored bid/ask; there is no slippage model in `backend/rules/`. The only adjustment is the DAILYRESEARCH family's fixed spread haircut on daily closes (R1), which is a bound on the bid/ask spread, not a market-impact model.
- **Depth.** Depth is checked only as quantity > 0 on the traded side, and only when depth is present (I3). There is no size threshold and no partial fill.
- **Order splitting** above the exchange freeze quantity, and per-order rounding on contract notes (`STRATEGY_V1_SPECIFICATION.md` §7.1).
- **Exercise or assignment at expiry.** The time exit closes the position on the last session before expiry. A position still open on or after its expiry date is marked `unresolved` and is never settled at an assumed price.
- **Intraday paths on the daily tier.** Daily marks are closes only, and per-leg daily highs and lows are not simultaneous, so a daily mark carries no worst/best range.

## 3. Exit fills

`backend/rules/exits.py::decide_exit`, applied one mark at a time by `Ledger.process_mark`.

- **Liquidation debit:**
  - Live: buy back the shorts at **ask**, sell the longs at **bid**.
  - Daily: every leg at its traded close (DERIVED-EOD).
  - Daily, DAILYRESEARCH family: shorts bought back at close + h, longs sold at close − h (the same haircut as entry, floored at 0); closing costs are computed on those prices.
- **Exit price:** the exit fills at the liquidation debit D of the mark that triggered it. For an unresolved bar (a mark with a worst/best debit range that breaches both the stop and the target), the stop wins and fills at the worst debit.
- **Time exit:**
  - Live: the first mark at or after 15:00:00 IST on the last trading session before expiry.
  - Daily: that session's close, which is labelled because the 15:00 instant cannot be observed in daily data.
- **Emergency:** needs calibrated stress or touch readings. Until those models exist (S7), every reading is "emergency check unavailable", which never causes an exit.
- **Incomplete mark** (any leg without an executable price): no exit decision is taken from that mark.

## 4. Costs

`backend/rules/costs_dated.py` with `backend/rules/definitions/costs_in_fo.toml` (schedule `NSE_FO_INDEX_OPTIONS_DATED_V1`). Every value is a dated record with a cited source; the component table and sources are in STRATEGY_V1_SPECIFICATION.md §7.1.

- **Charged per leg and per side:** brokerage (a flat-fee broker assumption: ₹20 per executed order), STT on sold premium, NSE transaction charge, IPFT, SEBI fee, stamp duty on bought premium, and GST on brokerage plus the exchange and regulatory fees.
- **Entry gate (I1/I4):** the net credit must stay positive after **estimated round-trip** costs. The closing leg is estimated by reversing the legs at their entry prices on the entry date's rates (`est_round_trip_costs_inr_per_lot`).
- **Realised P&L:** net = gross − opening costs − closing costs. Closing costs use the actual exit prices on the exit date's rates.
- **Unavailable costs:**
  - A date before the first cited record refuses the entry.
  - At exit, it leaves `exit_costs_inr` and `net_pnl_inr` NULL and records the reason. The ledger equity then becomes unknown; it is never counted as zero.
- **First fully covered date: 2023-04-01.** From 2021-01-01 to 2023-03-31 costs are unavailable, because `nse_ipft` has no cited value before 2023-04-01.

## 5. Sizing

`evaluate.size_by_risk_budget`, applied by `Ledger.open` against the variant's own ledger.

- **Risk measure:** contractual max loss = (wider wing − gross credit) × lot size × multiplier, per lot.
- **Budget:** min(0.5 % × equity at entry, 2 % × equity − open risk) for versions 1–2; **version 3 (2026-11-12): min(25 % × equity, 25 % × equity − open risk)** — on ₹2,00,000 that is ₹50,000, e.g. 3 lots at ₹15,691 max loss per lot, 11 lots at ₹4,400. The lot count is the floor of budget ÷ max loss per lot. Fewer than 1 lot gives `REJECTED_RISK_BUDGET`.
- **Scope (decision I2):** each variant is an independent portfolio (`per_variant_ledger`).
- **Starting equity:** always explicit and recorded with its source.
  - E1 ran every experiment twice: at research equity ₹30,00,000 (`equity_source = "research equity — config capital ₹5,00,000 cannot size one V1 lot at 0.5% risk; user decision pending"`) and at ₹5,00,000 (the config capital).
  - At ₹5,00,000 the per-trade budget is ₹2,500. The paper-job test (`tests/test_s5_experiment.py::TestPaperJob::test_paper_ledger_at_config_capital_refuses_one_lot`) shows that this refuses one lot with `REJECTED_RISK_BUDGET` when an approval is forced.
  - In E1, gate 8 was never reached, so the two equities gave identical results.
  - **2026-11-12:** the rules toml now sets `[experiment].starting_equity_inr = 200000` (the user's ₹2,00,000). It is the default for new paper ledgers and for experiments run without `--equity`, always recorded as `rules toml [experiment].starting_equity_inr`. The config-capital refusal test above now sets up its own toml without that key.

## 6. Lot size and strike step

- **Dated contract history:** `config.toml [[contracts.NIFTY.history]]`, each record citing NSE circulars (STRATEGY_V1_SPECIFICATION.md §10).
- **Transitions:** during a lot-size transition the lot is resolved per contract, from the exchange-printed `NewBrdLotQty`.
- **Daily execution:** a daily execution is refused if the printed lot changed between the decision and the execution session.
- **Strike step (A3):** the dated spec step must equal the listed grid of the selected expiry. A mismatch, or either value missing, gives `REJECTED_DATA_QUALITY`.

## 7. Labels the UI must keep

- **DERIVED-EOD:** every daily-tier result. The Trading Rules tab shows a banner on it: "decision on day d end-of-day data, execution at the next session's close. Not execution-grade; not a test of the 10:00 rule."
- **Live tier:** labelled as the 10:00 snapshot rule (sell bid / buy ask).
- **Selection:** `promoted: false` always. The overall result stays "NO VALIDATED STRATEGY YET" unless the criteria in BACKTEST_METHODOLOGY.md §6 are met on a non-DERIVED-EOD run.
