# Historical Data Recovery Audit

Audit date: 2026-11-11. Status: **read-only research**. No live files, databases or trading rules were changed. No credentials were configured, requested or used, and no authenticated endpoint was called. The only network calls were unauthenticated GETs on NSE's public archive URLs.

Conventions:
- **VERIFIED** means it is stated in the cited official document, or (for NSE archives) observed with an unauthenticated GET on 2026-11-11.
- **UNVERIFIED** means it is not stated in the docs and still needs a credentialed test or written confirmation from the vendor.
- Forum and support replies are cited as such. They are weaker evidence than API docs.

Strategy under test: **IRON_CONDOR_V1**, using the fixed rules exactly as stated.
- NIFTY iron condor, entered at 10:00 IST.
- Expiry with 11–17 calendar DTE (target 14).
- Shorts at the nearest listed ±0.16 delta. Reject the trade if the nearest strike is more than 0.03 delta off.
- Wings 1% of spot, rounded up to the strike interval, beyond each short.
- Held until 15:00 IST on the last session before expiry at the latest.
- Exits: 50% profit, a debit of 2× the credit, or 50% of max loss. Emergency checks every 15 minutes.
- A valid backtest must rebuild **all four exact contracts** (absolute strike plus dated expiry) from entry to exit.

Current local baseline:
- About 3.5 months of NSE scrape snapshots at roughly 30-minute intervals, 2026-07-27 to 2026-11-11.
- Daily NIFTY bars since 2021.

---

## 1. Maximum verified historical coverage

| Source | Verified coverage | Unverified / caveats |
|---|---|---|
| **DhanHQ** `POST /v2/charts/rollingoption` | "you can fetch last 5 years of strike wise data based on ATM and upto 10 strikes above and below" ([docs](https://dhanhq.co/docs/v2/expired-options-data/)). As of today that would be about Nov-2021 onward. | No fixed start date is published. Actual depth for NIFTY WEEK codes 2/3 is undocumented. Users report some NIFTY WEEK pulls coming back blank ([forum](https://madefortrade.in/t/expired-options-data-using-dhan-tradehull/59521)). |
| **Upstox** expired-instrument APIs | Get Expiries returns "up to six months of historical expiries" ([docs](https://upstox.com/developer/api-documentation/get-expiries/)). As of today that would be expiries from about mid-May 2026. | We did not test whether a hand-built key for an older contract would work, and nothing in the docs suggests it would. Users report whole expiries returning empty candles ([community](https://community.upstox.com/t/how-to-get-historical-data-for-expired-option-contract-with-upstox-plus/9058)). |
| **Upstox** Historical Candle V3 (underlying only, active instruments) | Intraday data "Available from January, 2022" and daily from January 2000 ([docs](https://upstox.com/developer/api-documentation/v3/get-historical-candle-data/)). | This endpoint cannot return expired option contracts. |
| **NSE free F&O bhavcopy, legacy CSV** | GET returned 200 for every date tested from **2000-06-12 to 2024-07-05**. 2024-07-08 returned 404. Example: [fo01NOV2021bhav.csv.zip](https://nsearchives.nseindia.com/content/historical/DERIVATIVES/2021/NOV/fo01NOV2021bhav.csv.zip). | Not every date was tested. The date NIFTY weekly expiries begin in these files was not checked. |
| **NSE free F&O bhavcopy, UDiFF** | GET returned 200 from **2024-01-02 to 2026-11-09**. Dates in 2022–2023 returned 404. Example: [20261109](https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_20261109_F_0000.csv.zip). | The 2026-11-10 file was not yet published when tested. |
| **NSE paid Historical Trade Data (F&O)** | The spec's directory listing starts at 200301 ([spec](https://nsearchives.nseindia.com/content/press/Data_Details_F_n_O.pdf)). | It is unverified whether current deliveries match that legacy spec. |
| **NSE paid Historical Order & Trade Data (F&O)** | The product exists for F&O ([page](https://www.nseindia.com/static/market-data/eod-historical-data-subscription)). "Full Orders Data is made available after 90 calendar days … Full Trades Data … after 30 calendar days" ([spec v1.19](https://nsearchives.nseindia.com//web/mediaattachment/2026-09/NSE_Hist_Order_Trade_Data_1.19_20260902144045.pdf)). | **The earliest available date is not published.** It must be confirmed with marketdata@nse.co.in. |
| **NSE India VIX / index history** | The report menu entries exist ([page](https://www.nseindia.com/static/market-data/eod-historical-data-subscription)). | Depth and format were not retrieved, because the cookie-gated API call was blocked in this session. |

**Bottom line:** the longest exact-contract history that is both verified and affordable is the NSE free bhavcopy. It is **daily (EOD) only**, and covers more than 5 years for V1 and about 25 years overall. The longest intraday options history is Dhan's 5 years, but it is **ATM-relative, not exact-contract**.

---

## 2. Data availability by field

Key: Y = available, N = not available, P = partial, ? = unverified.

| Provider / product | OHLC | IV | Volume | OI | Spot | Bid | Ask | Depth | Trades | Timestamps | Interval |
|---|---|---|---|---|---|---|---|---|---|---|---|
| Dhan rollingoption | Y | Y (Dhan-computed; model ?) | Y | Y | Y (per candle) | N | N | N | N | epoch seconds | 1/5/15/25/60 min |
| Dhan live `/v2/optionchain` | — | Y | Y | Y | Y | Y (live only) | Y (live only) | top of book | N | snapshot | live, 1 unique request every 3 s |
| Upstox expired historical candles | Y | N | Y | Y | N (use V3 index candles) | N | N | N | N | Y | 1/3/5/15/30 min, day |
| Upstox live option chain | — | Y | Y | Y | Y | Y (live only) | Y (live only) | N | N | snapshot | live |
| NSE UDiFF bhavcopy (2024-01-02+) | Y (daily) | N | Y | Y | Y (`UndrlygPric`, daily) | N | N | N | trade count only | trade date | EOD |
| NSE legacy bhavcopy (to 2024-07-05) | Y (daily) | N | Y (`CONTRACTS`) | Y | N | N | N | N | N | trade date | EOD |
| NSE paid Historical Trade Data | derivable | N | Y | ? | N | snapshots only (?) | snapshots only (?) | snapshots only (?) | Y (every trade) | hh:mm:ss (legacy) / jiffies | tick |
| NSE paid Historical Order & Trade | derivable | N | Y | ? | N | derivable (inferred) | derivable (inferred) | derivable (inferred) | Y | jiffies (1/65536 s) | event |

Sources by row:
- Dhan rollingoption: [Dhan expired options docs](https://dhanhq.co/docs/v2/expired-options-data/).
- Dhan live option chain: [Dhan option chain docs](https://dhanhq.co/docs/v2/option-chain/).
- Upstox expired candles: [Upstox expired candles docs](https://upstox.com/developer/api-documentation/get-expired-historical-candle-data/).
- Upstox live option chain: [Upstox option chain docs](https://upstox.com/developer/api-documentation/get-pc-option-chain/).
- NSE paid products: [NSE order/trade spec](https://nsearchives.nseindia.com//web/mediaattachment/2026-09/NSE_Hist_Order_Trade_Data_1.19_20260902144045.pdf) and the [F&O data details spec](https://nsearchives.nseindia.com/content/press/Data_Details_F_n_O.pdf).

Notes:
- The Dhan rollingoption response has **no expiry-date field** (see the response sample in the docs).
- In NSE bhavcopy, an untraded contract (volume 0) still shows a carried-forward `ClsPric` and an exchange-computed `SttlmPric`. These are **not trade prices**. Observed example on 2026-11-09: NIFTY 23-Nov-2026 21750 CE had volume 0, `ClsPric` 2172.65 (equal to `PrvsClsgPric`) and `SttlmPric` 3342.57.

---

## 3. Exact-contract coverage

| Provider | Exact strike over a multi-day hold? |
|---|---|
| **Upstox** | **Yes, but only within the rolling ~6-month expiry window.** Each expired contract has its own `expired_instrument_key` (for example `NSE_FO|53806|24-04-2025`) and `strike_price` ([backtesting guide](https://upstox.com/developer/api-documentation/backtesting/), [contracts](https://upstox.com/developer/api-documentation/get-expired-option-contracts/)). Older contracts cannot be discovered: the instruments file "will not include delisted stocks or expired contracts" ([instruments](https://upstox.com/developer/api-documentation/instruments/)). |
| **NSE bhavcopy, free** | **Yes, daily.** Every row is keyed by symbol, expiry, absolute strike and CE/PE. |
| **NSE paid trade / order data** | **Yes, intraday.** Every trade and order event carries symbol, instrument, expiry, strike and option type ([spec](https://nsearchives.nseindia.com//web/mediaattachment/2026-09/NSE_Hist_Order_Trade_Data_1.19_20260902144045.pdf)). |
| **Dhan rollingoption** | **No.** Dhan support: "the Rolling Option Data API does not provide OHLC data for one fixed strike throughout the entire trading session when a moneyness-based request is used. Instead, the strike automatically changes…" ([support](https://dhan.co/support/platforms/dhanhq-api/can-i-fetch-ohlc-data-for-a-fixed-option-strike-throughout-the-entire-trading-session-using-the-rolling-option-data-api/)). Expired contracts cannot be requested by security ID ([support](https://dhan.co/support/platforms/dhanhq-api/do-dhan-provides-expired-options-data-via-the-api-s/)). Dhan staff have logged fixed-contract history only as a future request ([forum](https://madefortrade.in/t/only-rolling-atm-3-strikes-optstk-cannot-backtest-fixed-strike-positional-trades/60413)). |

### The ATM-relative offset problem

A series such as `ATM+5 CALL` holds strike K₁ while spot is at S₁, and a different strike K₂ once spot moves. If one offset series is read as one contract, the P&L silently mixes different contracts. That fabricates a position that never existed.

**Rule: never assume an ATM-relative offset is the same absolute strike at any two timestamps of a trade.** Always key on the `strike` value returned with each candle.

### Can stitching across offsets recover exact strikes?

Only partly. For a target contract (expiry E, strike K, side), the process would be:

1. Map Dhan's relative `expiryCode` to the real dated expiry for each candle date, using an external NSE expiry calendar. That calendar must include holiday shifts and the Sep-2025 change of weekly expiry from Thursday to Tuesday. When the near weekly expires, the contract's code changes, for example from 2 to 1.
2. At each timestamp t, take the candle from whichever offset series has `strike == K`.
3. Treat K as observable only while |K − ATM_t| is within the offset band (N steps × step size).
   - N is ±10 for "Index Options near expiry" and ±3 for "all other contracts".
   - The step size is **UNVERIFIED**.
4. Outside the band the contract is **missing**. Mark those intervals as missing. Never fill them.

There are also two conflicting statements about `expiryCode`:
- For this endpoint, a Dhan staff reply says codes run 1/2/3, and code 0 is rejected with `DH-905` ([forum](https://madefortrade.in/t/v2-charts-rollingoption-expirycode-0-gives-dh-905-expirycode-is-required-mapping-changed/60509)).
- The general annexure says 0/1/2 ([annexure](https://dhanhq.co/docs/v2/annexure/)).

---

## 4. Strike coverage vs V1 needs

How far out the V1 legs sit (approximation, using the per-strike interval observed on NSE in 2026):
- A 16-delta short at 14 DTE sits about z₀.₈₄ × σ × √(14/365) ≈ 0.99 × σ × 0.196 from spot.
- At σ = 11% that is about 2.2% of spot; at σ = 15% it is about 2.9%. It was higher in 2021–22.
- At spot ≈ 25,000 that is about **550–750 points, or roughly 11–15 strikes of 50**.
- Each wing adds 1% of spot, rounded up: about **+250–300 points, or 5–6 more strikes**. The long legs are therefore about **17–21 strikes from ATM**.
- Spot drift during the hold moves the legs further from the current ATM.

The 14-DTE expiry is never the nearest NIFTY weekly. The nearest weekly is at most about 7 DTE outside holiday weeks. So the V1 expiry is the **2nd or 3rd weekly** (Dhan WEEK expiryCode 2 or 3), or on some dates the current monthly (MONTH code 1).

| Source | Offset / strike range | Reaches V1 shorts? | Reaches V1 wings? |
|---|---|---|---|
| Dhan, WEEK code 2/3 ("all other contracts", ±3) | about ±150 pts if step is 50 (UNVERIFIED) | No | No |
| Dhan, ±10 band (only if the 14-DTE expiry counts as "near expiry", UNVERIFIED) | about ±500 pts if step is 50 | Rarely or partly | No |
| Upstox expired contracts | all listed strikes (absolute) | Yes (within 6 months, if candles exist) | Yes (if candles exist) |
| NSE bhavcopy | all listed strikes (absolute) | Yes (daily) | Yes (daily) |

Observed NSE strike grid on 2026-11-09:
- The 14-DTE expiry (2026-11-23) listed **147 strikes from 20050 to 27350 at 50-point steps**, with spot at 25044.65.
- Within ±6% of spot, all 60 calls traded. The only untraded puts were 4 deep-ITM strikes.
- On 2021-11-01, the 17-DTE weekly (18-Nov-2021) listed 83 strikes, but **only 63 of its 166 rows traded**.
- So liquidity at V1 strikes in older weeklies has to be checked per leg per day.

---

## 5. Data-quality classification and permitted claims

### Forbidden in every tier
- Using Black-Scholes (or any model) prices as historical fills or marks.
- Fabricating or interpolating bid/ask.
- Replacing a missing strike with a neighbouring strike or a different offset.
- Treating an ATM-relative series as one contract.
- Using a stale bhavcopy `ClsPric` or a theoretical `SttlmPric` on a zero-volume day as a price.
- Inventing a 10:00 price from daily data.

A trade with any leg missing at a required timestamp is logged as `INCOMPLETE_CONTRACT` or `REJECTED_DATA_UNAVAILABLE`. It is never repaired.

| Tier | Definition | Candidate sources | Permitted calculations | Permitted backtest claims |
|---|---|---|---|---|
| **A** | Exact historical bid/ask, depth and trades | NSE paid Historical Order & Trade Data (book rebuilt from events, which is inferred, not stated by NSE); forward capture from our own live chain snapshots | Fills at the bid/ask actually observed at 10:00 and every 15 min; slippage and spread studies; liquidity filters | "Execution-grade" V1 backtest with exact legs and quoted fills. Must state the book-rebuild method and any gaps. |
| **B** | Exact-contract OHLC, volume and OI | Upstox expired candles (1-min, about 6 months); NSE bhavcopy (daily, multi-year); NSE paid Historical Trade (every trade) | Leg marks from traded bars only, with a **conservative spread haircut** (a documented assumed half-spread per leg, applied against us); IV and delta **computed** from traded prices plus spot, labelled `COMPUTED`; OI and volume liquidity checks | Exact-leg V1 P&L, labelled **"bar-based, not execution-grade"**. On daily (bhavcopy) data, entry and exits are **EOD-proxy**: no 10:00 entry, no 15-min checks, no 15:00 time exit. The result must be labelled `DERIVED-EOD`, and must not be presented as a test of the V1 intraday rules. |
| **C** | Rolling ATM-relative OHLC, with actual IV and spot | Dhan rollingoption | IV level, skew and term-structure history near ATM; VRP (IV vs realised); near-ATM premium decay; spot alignment; exact-strike fragments only where stitched by the returned `strike` while inside the band | Volatility and VRP research and approximate premium levels. **No exact-leg V1 P&L**, unless all four legs are stitched exactly over the whole hold. That is not expected to happen (Section 4). |
| **D** | Underlying and India VIX | Existing daily NIFTY bars; Upstox V3 index candles (intraday from 2022); NSE VIX and index history (UNVERIFIED depth) | Regime and volatility models; realised volatility; ADX (daily ADX labelled as such, never substituted for an intraday feature); stress-event labels; event filters | Regime and filter research only. **No option P&L of any kind.** |

---

## 6. API subscription requirements and costs

**DhanHQ**
- Requires a Dhan trading account plus the paid Data API subscription.
- Cost: "₹499 plus applicable taxes per month and renews every 30 days" ([support](https://dhan.co/support/platforms/dhanhq-api/how-does-the-dhanhq-data-api-subscription-work/)). The yearly price is UNVERIFIED.
- The access token lasts 24 hours ([auth](https://dhanhq.co/docs/v2/authentication/)).
- Data API limits are 5 requests/s and 100,000 requests/day ([docs](https://dhanhq.co/docs/v2/)). Per-minute and per-hour caps were removed ([forum](https://madefortrade.in/t/enhanced-dhanhq-data-apis-with-more-data-and-higher-rate-limits/50328)).
- rollingoption returns at most 30 days per call.

**Upstox**
- Requires an Upstox account, the **Upstox Plus** plan and an API app.
- The expired endpoints say: "This API is available exclusively with an Upstox Plus plan subscription" (error UDAPI1149) ([docs](https://upstox.com/developer/api-documentation/get-expired-historical-candle-data/)).
- Plus cost: per community staff posts from 2025, Plus is free to subscribe but brokerage becomes ₹30 per order instead of ₹20 ([community](https://community.upstox.com/t/upstox-plus-pricing-plan/8988)). **UNVERIFIED as of 2026-11-11.**
- The OAuth token must be re-issued every day.
- Rate limits are 50/s, 500/min and 2,000 per 30 min, per API per user ([rate limits](https://upstox.com/developer/api-documentation/rate-limiting/)).

**NSE (NDAL)**
- Subscribe by emailing marketdata@nse.co.in or calling +91-22-2659 8385. A signed undertaking and NDAL approval are required.
- Delivery is by SFTP (SSH key), the NDAL downloader client, or an AWS S3 bucket in Mumbai ([spec](https://nsearchives.nseindia.com//web/mediaattachment/2026-09/NSE_Hist_Order_Trade_Data_1.19_20260902144045.pdf)).

NSE domestic tariff, F&O, per year, excluding taxes ([tariff, Apr 2026](https://nsearchives.nseindia.com//web/mediaattachment/2026-04/Download_Pricing_file_-_Domestic_clients_20260424122229.pdf)). Each additional delivery channel adds 50%.

| Product | Single site | Global | Student / researcher |
|---|---|---|---|
| Historical Order & Trade | ₹12,50,000 | ₹31,30,000 | ₹6,25,000 |
| EOD Order & Trade | ₹12,50,000 | ₹31,30,000 | ₹6,25,000 |
| Historical Trade | ₹1,10,000 | — | ₹22,000 |
| EOD (binary bhavcopy) | ₹1,00,000 | — | — |
| Snapshot 1-min / 5-min / 1-min with 15-min delay | ₹16,00,000 / ₹4,20,000 / ₹1,20,000 | — | — |

- Historical backfill for the snapshot products is UNVERIFIED.
- The free public bhavcopy archives need no subscription.

---

## 7. Expected integration complexity

### Existing adapters
These observations are from reading the scratch copy only. Nothing was run or changed.

`backend/feed/dhan.py`:
- Covers the live chain only. There is no rollingoption or charts client.
- The request shapes do not match the current docs:
  - `chain()` sends `{UnderlyingScrip, UnderlyingIndex, ExpiryDate}`, but the docs specify `{UnderlyingScrip, UnderlyingSeg, Expiry}`.
  - `expiries()` uses GET, but the docs show POST with a JSON body.
- `_parse_chain` iterates `data.oc` as a list, but the docs show a dict keyed by strike strings.

`backend/feed/upstox.py`:
- Implements only `/v2/option/chain`. It has no expired-instrument endpoints.
- Spot is taken from the first leg's LTP instead of `underlying_spot_price`.
- IV is dropped whenever vega is falsy.

These should become new modules, not edits to the live files.

### New tables needed
Proposed tables. Shadow and research tables stay separate from real positions.
- `hist_contract_bar(source, tier, expiry_date, strike, side, ts, interval, o, h, l, c, volume, oi, iv_provider, spot, traded_flag)`, with a unique key on (source, expiry, strike, side, ts, interval).
- `hist_rolling_bar(source, expiry_flag, expiry_code, offset, side, ts, strike_returned, spot, iv, ohlc, volume, oi)`. This holds raw Dhan data, which is never treated as a contract.
- `hist_expiry_calendar(underlying, expiry_date, kind, listed_from)`. Needed for mapping Dhan expiryCode values.
- `hist_coverage_audit(source, expiry, strike, side, date, required_ts, status)`, where status is `OK`, `MISSING_BAR`, `MISSING_TRADE_PRICE`, `OUT_OF_BAND` or `EMPTY_EXPIRY`.
- `hist_ingest_log(source, request, window, http_status, rows, ts)`. Used to make downloads resumable.

### Effort and request estimates
These estimates are derived from documented limits.

| Work item | Effort | Load |
|---|---|---|
| NSE bhavcopy ingest (two schemas, NIFTY filter, zero-volume flag) | Low | About 1,300 files, about 1 GB. One GET per trading day. |
| Upstox expired pull | Low–Medium | About 26 weeklies × 100–200 strikes × 2 sides ≈ 5k–10k contract pulls. About 1.5–3 h at 2,000 per 30 min. Plus V3 index 1-min candles at 1 month per call. |
| Dhan rollingoption (Tier C) | Medium | Up to about 140 series × 61 windows of 30 days ≈ **8.5k requests**. That is under 10% of the daily quota and about 30 min at 5/s. About 70M 1-min rows. Also needs the expiry calendar and the stitching and gap audit. |
| NSE paid Order & Trade | High | Fixed-width jiffy files of hundreds of MB to GB per day, and a per-contract book rebuild. Procurement takes weeks, and data lags 90 days. |

---

## 8. Recommended provider combination

1. **NSE free bhavcopy, now (Tier B-daily, 2021 to today).**
   - Exact four-leg contract existence, daily OHLC, OI and volume over the full V1 period, at zero cost.
   - Use it for the clearly labelled `DERIVED-EOD` approximate backtest and for leg-liquidity statistics.
   - Report zero-volume leg-days as missing.
2. **Upstox Plus, next (Tier B intraday, about the last 6 months).**
   - The only affordable source of exact-contract **1-minute** bars. It gives a real 10:00 bar and 15-minute checks for all four legs.
   - It adds about 2.5 months before the local DB starts (2026-07-27) and upgrades the overlap.
   - Download promptly and on a rolling schedule, because expiries older than 6 months become undiscoverable.
3. **Continue forward capture (Tier A-forward)** from the live chain at 10:00 and every 15 minutes, with bid/ask. This is the only route to execution-grade V1 evidence at retail cost.
4. **Dhan Data API, optional (Tier C, 5 years, ₹499/month).**
   - For IV, VRP and near-ATM term-structure research only.
   - One month of subscription is enough for the full pull.
   - Not for V1 leg P&L.
5. **Tier D:** use the existing daily NIFTY bars, plus Upstox V3 intraday index data (from 2022) and NSE India VIX history.
6. **NSE paid Historical Order & Trade: defer.**
   - Ask NDAL for the start date, the researcher-licence terms and whether 10:00 top-of-book can be rebuilt.
   - Buy only if a multi-year Tier A V1 test is worth ₹6.25–12.5 lakh per year.
   - As a cheaper middle step, the Historical Trade product (₹22k for researchers) gives last-trade marks at 10:00 and every 15 minutes.

---

## 9. Remaining limitations

- **No affordable source provides multi-year historical bid/ask or depth for NIFTY options.** Only NSE's ₹6.25–31.3 lakh per year order and trade product does, and its history depth is UNVERIFIED.
  - Treatment: all multi-year results are Tier B or Tier C and labelled non-execution-grade, with spread haircuts disclosed.
  - Execution-grade evidence comes only from forward capture.
- No source provides historical greeks. Delta for strike selection must be computed from traded prices and labelled `COMPUTED`. On daily data it is labelled `DERIVED-EOD`.
- Minutes or days with no trades leave gaps for illiquid wings, especially in pre-2023 weeklies. Report these as `INCOMPLETE_CONTRACT`.
- Upstox history is a rolling 6 months, so data older than that is lost unless it is archived continuously.
- Dhan IV methodology, offset step, ATM recompute frequency and near-expiry definition are all UNVERIFIED.
- The cost of Upstox Plus as of 2026 is UNVERIFIED.

---

## Could not verify without credentials

- Dhan: the NIFTY ATM+N step size (50 or 100) and ATM recompute frequency.
- Dhan: whether WEEK expiryCode 2/3 is served for NIFTY and gets ±10 or ±3.
- Dhan: the actual earliest date, and gap rates.
- Dhan: the IV model.
- Upstox: the actual earliest expiry returned, and per-request range limits for expired candles.
- Upstox: 1-minute completeness for wing strikes, and whether strikes listed mid-life appear.
- Upstox: whether keys for contracts older than 6 months are accepted.
- NSE NDAL: the order-data start date, snapshot availability and times, contents of "Level 1 Bid/Ask Consolidated", and licence terms for a personal research app.
- India VIX and index history depth via nseindia.com (needs a cookie session; no credentials are required).

## Exact next test per provider (once a token is supplied)

- **Dhan:** `POST https://api.dhan.co/v2/charts/rollingoption` with this body:
  `{"exchangeSegment":"NSE_FNO","interval":"1","securityId":13,"instrument":"OPTIDX","expiryFlag":"WEEK","expiryCode":2,"strike":"ATM+10","drvOptionType":"PUT","requiredData":["open","high","low","close","iv","volume","oi","strike","spot"],"fromDate":"2022-03-01","toDate":"2022-03-08"}`
  - This tests whether code 2 accepts ±10, the step size (from the returned `strike` minus `spot`), 2022 depth, and gaps.
  - Field names should be checked against the docs page before sending.
- **Upstox:** `GET https://api.upstox.com/v2/expired-instruments/expiries?instrument_key=NSE_INDEX|Nifty%2050`. Then call Get Expired Option Contracts for the **oldest** returned expiry. Then pull `/v2/expired-instruments/historical-candle/{key}/1minute/{expiry}/{expiry−14d}` for a wing strike about 4% OTM. This tests the earliest expiry, the presence of a 10:00 bar and completeness for an illiquid leg.
- **NSE (no token needed; email):** ask marketdata@nse.co.in for:
  - the earliest F&O Historical Order & Trade date;
  - whether a start-of-day order book is included, so a 10:00 top-of-book can be rebuilt;
  - the times of Historical Trade snapshots;
  - researcher-licence terms.

  Separately, GET the India VIX history page with a browser session to confirm its depth.
