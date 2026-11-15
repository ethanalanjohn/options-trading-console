# EVENT SOURCE REGISTER (Stage 1, verified 2026-11-13)

Status (2026-11-15): Stages 1-7 live; calibration measured - SER/SV/COMPOSITE PROVISIONAL (failed pre-registered criteria), CC VALIDATED (definitional).

As built: the eight fetcher modules (`backend/eventcal/sources/`: BEA, BLS, FOMC, MoSPI,
RBI, ECB, BoE, BoJ) are built (Stage 2) and run by the Stage 5 scheduler
(`backend/eventcal/jobs.py`). Live source health is in `/api/calendar/health`.

Original status: DESIGN — Stage 1 deliverable. All verification claims below are as of
**2026-11-13**; `verified: yes` means the source was fetched live on that date and real
dates were read from it. `verified: no` means access or content could NOT be confirmed in
that pass — no dates from such a source enter the calendar until verified.

Tier definitions (per product brief): 1 = official originating institution;
2 = authorised institutional redistribution; 3 = licensed commercial provider;
4 = financial media / aggregators — **discovery only, never a source of record**.
No tier-2 or tier-3 source was verified in this pass; tier 3 is unnecessary given the
tier-1 feeds below.

General rules binding every fetcher (`backend/eventcal/sources/base.py`):

* Identified, polite client where the publisher's policy asks for it (BLS explicitly);
  generic UA elsewhere; never spoof a browser except through the app's existing NSE
  fetcher, which already implements the exchange's expected session flow. Per the
  privacy rule, the identification contact is a generic client name, not the trader's
  personal details, unless the trader opts in. *As built (`cb83ab7`):* the opt-in exists.
  An operator contact is read from the git-ignored `secrets.toml [eventcal] contact_email`
  or the env `IRONDESK_EVENTCAL_CONTACT` (`sources/base.contact_email`), and only BLS
  (`identified_ua = True`) receives it.
* Rate: at most one fetch per source per scheduled run; no retries more than 3× with
  backoff; a blocked source is marked BLOCKED in health, never hammered.
* Parse failure ⇒ raise + `event_fetch_log_v2.outcome=parse_failed` + health alert.
  **Never silently drop or return empty on a layout change.**
* Every fetched document's sha256 is stored (`content_sha256`, `source_doc_sha256`),
  continuing the `SOURCES.sha256` discipline of `research/event_sources/`.
* All times normalised to UTC at ingest; origin timezone retained (`origin_tz`).

---

## Automated tier-1 sources (ingestion order = recommended Stage 2 order)

### 1. US BEA — Release Schedule JSON
| | |
|---|---|
| Tier / country | 1 / USA |
| Categories | US GDP, Personal Income & Outlays (PCE deflator), trade balance |
| URL | `https://apps.bea.gov/API/signup/release_dates.json` (also ICS + HTML at bea.gov/news/schedule) |
| Feed type | JSON — per-release arrays of ISO-8601 datetimes with timezone (exact 13:30 UTC stamps) |
| Access policy | Permissive robots.txt; unauthenticated endpoint served a generic client; US-gov public domain |
| Verified | **yes, 2026-11-13** — GDP 2026-11-25, 2026-12-23, 2027-01-28 … 2027-12-22; PCE same dates; trade 2026-12-08 … 2027-12-07 |
| Horizon | Full next calendar year (through Dec 2027 today) |
| Refresh cadence | Weekly (cheap, one file); `unchanged` short-circuit on sha256 |
| Failure handling | JSON schema check; unknown release names ignored (filter to GDP / Personal Income and Outlays — the file carries stale satellite-account entries); fetch error ⇒ STALE after 2 missed runs |
| Notes | The best-engineered feed in the register; **it is the normal form the pipeline standardises on.** |

### 2. US BLS — CPI + Employment Situation schedules
| | |
|---|---|
| Tier / country | 1 / USA |
| Categories | US CPI, Non-farm Payrolls (Employment Situation); same system covers PPI |
| URL | `https://www.bls.gov/schedule/news_release/cpi.htm`, `…/empsit.htm`; official ICS `…/bls.ics` |
| Feed type | HTML tables (very stable layout); ICS exists but Akamai 403s anonymous generic clients |
| Access policy | BLS permits conforming automated access (identified User-Agent, modest rate) and blocks non-conforming bots — the fetcher sends a generic identified client string per BLS usage policy |
| Verified | **yes, 2026-11-13** — CPI: Dec 10 2026, Jan 13, Feb 11 2027 … Dec 10 2027; Employment Situation: Dec 4 2026, Jan 8, Feb 5 2027 … Dec 3 2027; all 08:30 ET |
| Horizon | ~13–14 months (through Dec 2027) |
| Refresh cadence | Weekly; annual schedule lands far ahead, low churn |
| Failure handling | Parse both tables; row-count sanity (≥ 10 future rows expected); if ICS route is used it must carry the policy-compliant UA or it will be Access-Denied — on 403 fall back to HTML, log `blocked` |
| Notes | The two highest-vol US prints for NIFTY. 08:30 ET = 19:00 IST (18:00 IST during US DST) ⇒ always next-session via `event_session`. |

### 3. US Federal Reserve — FOMC Meeting Calendar
| | |
|---|---|
| Tier / country | 1 / USA |
| Categories | FOMC rate decisions, SEP meetings, minutes dates |
| URL | `https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm` |
| Feed type | Stable HTML (long-lived URL); no official ICS/JSON for the calendar |
| Access policy | No served robots restrictions; US-gov public domain; no bot wall |
| Verified | **yes, 2026-11-13** — Dec 8-9 2026 (SEP); 2027: Jan 26-27, Mar 16-17, Apr 27-28, Jun 8-9, Jul 27-28, Sep 14-15, Oct 26-27, Nov 16-17; Jan 25-26 2028 |
| Horizon | Current year + full next year + first meeting of year after (through Jan 2028) |
| Refresh cadence | Weekly |
| Failure handling | Dates are "tentative until confirmed at the preceding meeting" ⇒ ingest as PROVISIONAL, flip to CONFIRMED when the prior meeting passes; layout drift ⇒ parse alert |
| Notes | Single most NIFTY-relevant foreign event. Decision 14:00 ET = **00:30 IST next day** (23:30 IST during US DST): store UTC, maps to the NEXT Indian session. **Multi-day meeting: `meeting_start`/`meeting_end` = the two meeting days; `decision_ts_utc` = day-2 14:00 ET — only the decision instant scores/gates.** |

### 4. MoSPI — Advance Release Calendar (PDF)
| | |
|---|---|
| Tier / country | 1 / India |
| Categories | India CPI, IIP, ISP, GDP (quarterly + advance/revised estimates), PLFS, ASUSE |
| URL | `https://www.mospi.gov.in/uploads/documents/releaseCalender/1791356248513-ARC_2026_27_Sept_2026.pdf` — **filename carries a changing timestamp prefix; re-discover via the listing page each revision, never hardcode** |
| Feed type | PDF (8 pages, extractable text table); homepage is a JS SPA that renders empty to simple fetchers but the PDF downloads with a generic UA |
| Access policy | GoI open-data norms; no robots.txt (SPA fallback); direct download unblocked |
| Verified | **yes, 2026-11-13** (Sept-2026 revision read) — CPI 12th monthly (Dec 12 2026, Jan 12, Feb 12 2027); IIP 28th; Q2 FY27 GDP Nov 30 2026; First Advance Estimates Jan 7 2027; Second AE + Q3 GDP Feb 26 2027 |
| Horizon | Full financial year (Apr 2026–Mar 2027); revised periodically (Feb / May / Sep versions seen); next FY's ARC ~Feb–Mar |
| Refresh cadence | Quarterly re-discovery + monthly existence check; confirm each release via PIB press release. *As built:* the `MOSPI_ARC` register cadence is **quarterly** (`ingest_run` source row; `jobs.CADENCE_DAYS` quarterly = 92 days); no monthly check is scheduled |
| Failure handling | Dates are "subject to change" with observed 1–2 day slippage (Sep CPI scheduled 12th, released 14th) ⇒ ingest as **PROVISIONAL always**, CONFIRMED only on the PIB release-day confirmation; PDF parse diff vs prior version ⇒ revisions with `change_kind=date_change` |
| Notes | CPI/IIP release time 16:00 IST (since Nov 2024) ⇒ post-close, next-session impact. |

### 5. RBI — MPC schedule page + Press Releases RSS
| | |
|---|---|
| Tier / country | 1 / India |
| Categories | RBI MPC rate decisions (schedule page); RSS = detection/confirmation channel for MPC outcomes and unscheduled RBI actions, not a forward calendar |
| URL | `https://www.rbi.org.in/Scripts/Annualpolicy.aspx`; RSS `https://www.rbi.org.in/pressreleases_rss.xml` |
| Feed type | HTML (free-form dated announcement text, layout changes yearly); RSS 2.0 (valid; minor entity-encoding glitches) |
| Access policy | robots.txt unreadable (WAF "Unauthorised Access" page) but pages served normally to a generic fetch; RBI explicitly publishes RSS for syndication. The new portal website.rbi.org.in 301s back — the old Scripts/ URLs are canonical |
| Verified | **yes, 2026-11-13** — MPC Dec 2-4 2026; Feb 3-5 2027 (last of FY 2026-27 schedule); RSS live and same-day fresh (items dated Nov 13 2026) |
| Horizon | One financial year at a time; FY 2027-28 schedule expected ~Mar–Apr 2027 ⇒ **structural gap each Jan–Mar** (see coverage gaps) |
| Refresh cadence | Schedule page: weekly (cheap) + daily during Feb–Apr when the next FY schedule is due; RSS: each refresh run, filtered by title keywords ("Monetary Policy", "MPC", "Repo Rate") — it is a high-volume firehose |
| Failure handling | Free-form text ⇒ defensive regex on month-day lists; **parse failure alerts rather than silently dropping**; RSS confirms the MPC outcome publication within minutes (feeds `event_outcome_v2.announced_ts_utc` in Stage 6) |
| Notes | Multi-day meeting: 3 meeting days, decision published ~10:00 IST on the final day — **intraday IST**; `decision_ts_utc` = final-day 10:00 IST per the resolution release, meeting days stored separately. |

### 6. ECB / BoE / BoJ — monetary policy meeting pages
| | ECB | BoE | BoJ |
|---|---|---|---|
| Tier / country | 1 / Eurozone | 1 / UK | 1 / Japan |
| URL | `https://www.ecb.europa.eu/press/calendars/mgcgc/html/index.en.html` | `https://www.bankofengland.co.uk/monetary-policy/upcoming-mpc-dates` | `https://www.boj.or.jp/en/mopo/mpmsche_minu/index.htm` (the `mpmsche_minutes` path in the brief is stale and 404s) |
| Feed type | Stable HTML table (flags which meetings are MP + presser) | HTML list | HTML table (meetings + Outlook/Opinions/Minutes dates) |
| Access policy | robots.txt permissive (calendar crawlable) | robots.txt permissive for MPC pages | no robots.txt served (404); no bot wall; attribution terms |
| Verified | **yes, 2026-11-13** — Dec 17 2026; 2027: Feb 4, Mar 18, Apr 29, Jun 10, Jul 22, Sep 9, Oct 28, Dec 16 | **yes** — Dec 17 2026; 2027: Feb 4, Mar 18, Apr 29, Jun 17, Jul 29, Sep 16, Nov 4, Dec 16 (Thursdays 12:00 London) | **yes** — Dec 17-18 2026; 2027: Jan 21-22, Mar 17-18, Apr 27-28, Jun 10-11, Jul 21-22, Sep 21-22, Oct 28-29, Dec 16-17 |
| Horizon | Through Dec 7 2028 (longest of all) | Current + full next year | Full next calendar year |
| Refresh cadence | Weekly at most, all three | | |
| Failure handling | Layout drift ⇒ parse alert; no silent drop | same | same |
| Notes | ECB 14:15 CET = 18:45 IST ⇒ next session | BoE 12:00 London ⇒ next session; lowest NIFTY weight | **BoJ decision at an UNFIXED time ~midday JST ≈ 08:30–09:30 IST — the one G3 decision that hits INTRADAY during the NIFTY morning**; store date-only + expected window, status note "time unfixed" |

---

## Not yet verified / deferred automated sources

### 7. NSE India — trading holidays + corporate board meetings (DEFERRED to Stage 7)
Tier 1 / India. `https://www.nseindia.com/api/holiday-master?type=trading`,
`…/api/corporate-board-meetings?index=equities`; holidays page
`…/resources/exchange-communication-holidays`. robots.txt VERIFIED permissive
(`Allow: /`, only /market-data-test disallowed) but Akamai bot management blocks
non-browser clients — automated fetch timed out / was denied in the verification
session, so **verified: no — no live dates were read and none are asserted**. Holiday
list publishes for the full calendar year ~December prior (2027 list expected
~Dec 2026). Plan: reuse the app's existing cookie-handshake fetcher
(`backend/feed/nse_scrape.py` session flow) at low rate; NSE ToS restrict
redistribution — personal analytical use only. Board-meeting (earnings) horizon is
structurally short (SEBI LODR ≥ 2 working days' intimation, in practice 5–14 days);
poll daily filtered to the NIFTY 50 symbols with purpose containing "Results".
BSE equivalents 403 generic clients — do not automate.

### 8. DPIIT OEA — WPI/PPI (`https://eaindustry.nic.in/`)
Tier 1 / India. **verified: no** (access + latest releases confirmed, but the site
publishes no forward dates). No ARC — WPI is NOT in the MoSPI calendar. Convention:
released the 14th of each month (or next working day) at noon IST. Plan: generate
ESTIMATED events from the 14th-of-month rule; confirm monthly by checking existence of
`press_release/press_release_YYYYMM.pdf` (predictable pattern; incomplete TLS chain —
fetcher must tolerate the NIC hosting quirk). Low base weight; never CONFIRMED from
convention alone.

### 9. OPEC / OPEC+ (`https://www.opec.org/press-releases.html`)
Tier 1 / International. **verified: no — opec.org returns HTTP 402 to automated
fetchers; treat as not permitted for automation.** Next meeting date appears only inside
each post-meeting press release (~6 months ahead for ministerials; no annual calendar).
Secondary reports put the 42nd Ministerial at Nov 29 2026 — requires manual
confirmation before entry. **Manual-entry category** (below); tier-4 media for
discovery only.

### 10. Union Budget / Economic Survey (indiabudget.gov.in + PIB)
Tier 1 / India. **verified: no** (not fetched in this pass). No standing
machine-readable calendar exists; the date is set by the Cabinet Committee ~2–4 weeks
ahead via the Budget-session announcement (PIB). Convention since 2017: Budget Feb 1
(weekends included — NSE held a special live session Sun Feb 1 2026), Economic Survey
the prior working day. Plan: pre-seed Feb 1 annually as **ESTIMATED**, flip to
CONFIRMED on the PIB session-calendar announcement; also confirm whether NSE runs a
special session when Feb 1 is a weekend. Already a gate-required type — the existing
cited no-event-due docs (PIB budget-day releases covering to 31 January) remain the
gate's coverage mechanism.

### 11. Financial media / aggregators (Trading Economics, investing.com, …)
Tier 4. `https://tradingeconomics.com/calendar`. Commercial terms prohibit scraping
without a licence; paid API exists. **Discovery only, never ingested as a source of
record** — observed conflicting OPEC dates in this verification pass. Any date found
here must be confirmed against the tier-1 source before entering the calendar, as a
manual entry citing the tier-1 basis.

---

## Manual-entry categories (coverage gaps, supported from day one)

The schema supports these via `source_id = MANUAL_*`, lifecycle states
TBA/ESTIMATED/PROVISIONAL, and the manual audit trail (`entered_by`, `basis_url`,
revision log — see `CALENDAR_DATA_QUALITY.md` §6):

| Gap | Handling |
|---|---|
| Union Budget / Economic Survey exact dates | Pre-seed Feb 1 convention as ESTIMATED; CONFIRMED via PIB ~2–4 weeks ahead |
| OPEC+ ministerial / JMMC | Manual per meeting, seeded from the previous meeting's press release; TBA when only existence is known |
| NIFTY 50 earnings beyond ~2 weeks | No official forward quarter calendar exists anywhere; board-meeting intimations are the legal maximum horizon; manual confirmation for heavyweights (Reliance, HDFC Bank, Infosys, ICICI, TCS) |
| WPI forward dates | 14th-of-month ESTIMATED rule + monthly PDF-existence confirmation |
| GST Council meetings | Ad hoc, days/weeks ahead — manual |
| Indian election schedules (general / state assembly) | ECI announces polling phases only weeks ahead; manual; Lok Sabha results remain the gate's IN_ELECTION_RESULT type under the existing D2 decision |
| NSE F&O expiry-day rule changes, special sessions (Budget-day weekend, Muhurat timing) | NSE circulars, no structured feed — manual monitoring |
| RBI MPC beyond current FY | Known annual gap Jan–Mar until the next FY schedule publishes — surfaces as a coverage-horizon warning, not silence |
| Index reconstitution effective dates | NSE Indices press releases, ~4 weeks notice — manual |
| Unscheduled policy actions (off-cycle RBI/Fed, SEBI F&O changes) | Uncalendarable by nature; RBI RSS is the detection channel; such events enter COMPLETED-at-discovery and are flagged hindsight-only for backtests |

---

## Refresh cadence summary (Stage 5 scheduler)

| Job | When | Sources |
|---|---|---|
| `eventcal_refresh` | daily 07:30 IST (before the 15:00 IST decision) | RBI RSS filter every run; BEA/BLS/Fed/ECB/BoE/BoJ weekly slots; MoSPI monthly existence check. *As built:* each feed runs when due by its register cadence (RBI MPC page, BEA, BLS, Fed, ECB, BoE, BoJ weekly; MoSPI quarterly). The RBI press RSS (`RBI_PRESS_RSS`, daily) is polled by the same job as a *detection channel*, not a feed: `ingest_run.run_detection` fetches it (`sources/rbi.RbiPressRss`), applies the MPC title-keyword filter and writes exactly one `event_fetch_log_v2` row per poll (`ok`, or `unchanged` when the content sha matches the last live success; `events_seen` = MPC-related items, new/revised 0). It never writes `event_v2` or revisions: a matched release is only recorded in the run summary. Failures are logged as for feeds (`parse_failed` / `blocked` / `timeout`), so feed health and C_health read it like any source. Cadence / DISABLED / BLOCKED gating and the 14:40–15:30 IST guard apply; `eventcal_verify` skips it (nothing to verify) |
| `eventcal_verify` | weekly (Sun, alongside `weekly_refit`) | re-fetch + field-compare all enabled sources; stamps `last_verified`; emits conflicts. *As built:* Sun 08:00 IST; `weekly_refit` is a separate job at Sun 10:00 IST |
| `eventcal_horizon_watch` | daily | any source horizon or gate-type `covers_to` within 15 sessions ⇒ health warning (fixes the silent US_CPI 2026-12-10 / US_FOMC 2026-12-31 expiry). *As built:* daily 07:35 IST. Those two horizons were since extended to 2027-12-10 / 2027-12-31 (`51a5480`); the live horizon warning is now the gate session list, which ends 2026-12-31 (`eventcal_alert_v2` #1, 2026-11-14) |
