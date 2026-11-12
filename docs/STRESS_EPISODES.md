# A6 stress episodes: label dataset for S7

This is data preparation only. No stress-transition, touch-probability or EV model is built, fitted, calibrated or registered here: `STRESS_TRANSITION_3S_V1`, `SHORT_STRIKE_TOUCH_V1` and `NET_EV_PATH_V1` remain unregistered, and the stress gate stays `REJECTED_FORECAST_UNAVAILABLE`.

## Definition (A6, approved by the user 2026-11-12)

The A6 text in `iron_condor_v1.toml` reads:

> A stress event occurs within the next 3 sessions if India VIX rises >= 25% close-to-close within the window, OR |NIFTY 1-day return| >= 2.5 x the trailing 20-session stdev of daily returns on any session in the window.

The approval record (`definitions/approvals.toml`) pins this text and the template `[stress_event]` block (horizon 3, 0.25, 2.5, lookback 20, `or`). The code (`backend/forecast/stress_labels.py`) reads these parameters from the template at run time.

For a decision session t, the window is W(t) = t+1 .. t+3. The label for t is:
- **VIX leg:** VIX_close(s) / VIX_close(t) − 1 ≥ 0.25 for some s in W(t).
- **Move leg:** |ln(C_s / C_{s−1})| ≥ 2.5 · σ_s for some s in W(t). σ_s is the sample stdev (ddof 1) of the 20 returns r_{s−20} .. r_{s−1}.
- **label** = VIX leg OR move leg, in three-valued logic. A missing VIX close or too little history gives *unknown*, never 0.

### Readings the text leaves open

These are reported here rather than chosen silently. The table compares them on the live copy.

| Id | Open point | Reading used | Alternative |
|---|---|---|---|
| R-a | Base of the VIX "close-to-close" rise | the decision session's close VIX(t) | any rise between two closes inside [t, t+3] |
| R-b | Where the "trailing" 20-session window ends | the session before the tested return (the return is excluded) | ending at the decision session t |
| R-c | Return type, ddof | log returns (as in `forecast/rv.py`), ddof 1 | — |

Sensitivity on the live copy, through 2026-11-11 (counts of label = 1 / 0 / unknown):

| Reading | 1 | 0 | unknown |
|---|---|---|---|
| R-a and R-b as used | 137 | 1211 | 95 |
| R-a alternative | 138 | 1210 | 95 |
| R-b alternative | 138 | 1210 | 95 |
| both alternatives | 139 | 1209 | 95 |

The readings matter very little (at most 2 labels out of 1,348). The user may still want to fix R-a and R-b explicitly; that would be a text change, and the A6 approval would become STALE.

### Muhurat (special) sessions: in the series, no decision row

A Diwali Muhurat session is a one-hour special session with no 15:00 IST decision, so it gets **no row** in the labels CSV. It stays in the session series: its closes form returns and σ, it counts as one of the 3 window sessions of the days before it, and it can be a trigger. This is how the stored data has it and needs no A6 text change. Only dates with a saved NSE circular are listed (`MUHURAT_SESSIONS` in `backend/forecast/stress_labels.py`; circulars under `research/event_sources/muhurat/`, sha256 in `research/event_sources/SOURCES.sha256`):

| Session | Hours (IST) | Circular |
|---|---|---|
| 2021-11-04 (Thu) | 18:15–19:15 | [NSE/FAOP/50049](https://archives.nseindia.com/content/circulars/FAOP50049.pdf), 21 Oct 2021 |
| 2022-10-24 (Mon) | 18:15–19:15 | [NSE/FAOP/54024](https://archives.nseindia.com/content/circulars/FAOP54024.pdf), 11 Oct 2022 |
| 2024-11-01 (Fri) | 18:00–19:00 | [NSE/DS/64799](https://nsearchives.nseindia.com/content/circulars/DS64799.pdf) (RFQ) and [NCL/CMPT/64632](https://nsearchives.nseindia.com/content/circulars/CMPT64632.pdf) (SLBS); no F&O circular saved |
| 2025-10-21 (Tue) | 13:45–14:45 | [NSE/FAOP/70320](https://nsearchives.nseindia.com/content/circulars/FAOP70320.pdf), 22 Sep 2025 |

The 2023 session (Sun 12 Nov 2023) is in neither bhavcopy nor daily_ohlc, so it is not listed. Dropping the four rows changes no other label, trigger or episode (episodes CSV byte-identical; label 0 count 1,215 → 1,211).

## Point in time

- label(t) uses data through t+3. This is the label's definition, not a leak, but it must never be used as a feature.
- A feature for label(t) may use only data available at the decision instant. For the 15:00 IST decision, that means closes through t−1 plus intraday data of t before 15:00. It excludes the close of t, which is 15:30.
- The label's VIX base, VIX(t), is a close that comes after the decision. That is part of the label, so it cannot be a feature.

## Dataset

Run:

```
python -m scripts.label_stress_episodes --db <sqlite> [--through YYYY-MM-DD]
```

The DB is opened read-only. The script writes two new dated CSVs under `data/research/` and refuses to overwrite them:
- `stress_labels_A6_<through>.csv`: one row per session, with closes, r, σ, |r|/σ, the next-3 max VIX rise and move z, the legs, the label and the window end.
- `stress_episodes_A6_<through>.csv`.

Sessions are fo_bhavcopy_row NIFTY trade dates ∪ daily_ohlc dates, through the last bhavcopy date. A daily_ohlc row for a later, possibly still-open session is excluded. Sources are daily_ohlc NIFTY closes (from 2021-02-15) and india_vix_daily closes (from 2021-01-04).

Run on the read-only live copy (2026-11-12 12:17 IST backup; through 2026-11-11):
- 1,447 sessions from 2021-01-01. VIX is missing on 16 sessions and NIFTY on 30 (all before 2021-02-15).
- Labels: 137 = 1, 1,211 = 0, 95 unknown (1,443 decision rows: the 1,447 sessions minus the 4 Muhurat sessions below). The base rate is 10.2 % of known labels.
- Trigger sessions: 61 (VIX 26, move 43). They form 45 episodes; a new episode starts when the next trigger is more than 3 sessions after the previous one.

| # | start | end | trigger | max VIX rise (vs t) | max \|r\|/σ | max \|r\| |
|---|---|---|---|---|---|---|
| 1 | 2021-04-12 | 2021-04-12 | MOVE | +16.2% | 3.14 | 3.60% |
| 2 | 2021-08-03 | 2021-08-03 | MOVE | +7.4% | 2.55 | 1.53% |
| 3 | 2021-08-30 | 2021-08-30 | MOVE | −0.7% | 2.62 | 1.34% |
| 4 | 2021-09-20 | 2021-09-23 | MOVE+VIX | +27.4% | 2.69 | 1.56% |
| 5 | 2021-10-28 | 2021-10-28 | MOVE | +6.9% | 3.02 | 1.96% |
| 6 | 2021-11-26 | 2021-11-30 | MOVE+VIX | +27.1% | 3.23 | 2.95% |
| 7 | 2022-01-24 | 2022-01-24 | MOVE+VIX | +28.3% | 3.39 | 2.69% |
| 8 | 2022-02-14 | 2022-02-14 | MOVE+VIX | +29.8% | 2.72 | 3.11% |
| 9 | 2022-02-24 | 2022-02-24 | MOVE+VIX | +39.7% | 3.68 | 4.90% |
| 10 | 2022-08-30 | 2022-08-30 | MOVE | +2.6% | 3.37 | 2.55% |
| 11 | 2022-11-11 | 2022-11-11 | MOVE | −7.5% | 3.05 | 1.77% |
| 12 | 2022-12-15 | 2022-12-15 | MOVE | +6.6% | 2.65 | 1.32% |
| 13 | 2022-12-23 | 2022-12-23 | MOVE | +17.3% | 3.05 | 1.78% |
| 14 | 2023-01-27 | 2023-01-30 | VIX | +29.6% | – | – |
| 15 | 2023-03-13 | 2023-03-14 | VIX | +30.3% | – | – |
| 16 | 2023-06-30 | 2023-06-30 | MOVE | +0.2% | 2.51 | 1.14% |
| 17 | 2023-09-20 | 2023-09-20 | MOVE | +2.7% | 2.84 | 1.16% |
| 18 | 2023-10-23 | 2023-10-23 | MOVE | +0.8% | 2.55 | 1.34% |
| 19 | 2023-12-04 | 2023-12-04 | MOVE | +4.9% | 4.84 | 2.05% |
| 20 | 2024-01-17 | 2024-01-17 | MOVE | +15.1% | 3.27 | 2.11% |
| 21 | 2024-03-01 | 2024-03-01 | MOVE | −2.1% | 2.75 | 1.61% |
| 22 | 2024-03-13 | 2024-03-13 | MOVE | +6.0% | 2.56 | 1.52% |
| 23 | 2024-05-06 | 2024-05-07 | VIX | +29.0% | – | – |
| 24 | 2024-05-23 | 2024-05-23 | MOVE | +8.0% | 2.66 | 1.62% |
| 25 | 2024-06-03 | 2024-06-04 | MOVE+VIX | +27.7% | 6.21 | 6.11% |
| 26 | 2024-07-19 | 2024-07-19 | MOVE | +4.5% | 2.88 | 1.09% |
| 27 | 2024-07-26 | 2024-07-26 | MOVE | +4.2% | 3.76 | 1.74% |
| 28 | 2024-08-05 | 2024-08-06 | MOVE+VIX | +57.5% | 4.32 | 2.72% |
| 29 | 2024-09-12 | 2024-09-12 | MOVE | −1.3% | 3.48 | 1.87% |
| 30 | 2024-09-20 | 2024-09-20 | MOVE | +2.6% | 2.56 | 1.47% |
| 31 | 2024-10-03 | 2024-10-07 | MOVE+VIX | +25.8% | 2.86 | 2.14% |
| 32 | 2024-11-22 | 2024-11-22 | MOVE | +6.1% | 3.24 | 2.36% |
| 33 | 2025-01-02 | 2025-01-02 | MOVE | −1.6% | 2.78 | 1.86% |
| 34 | 2025-02-28 | 2025-02-28 | MOVE | +4.5% | 2.93 | 1.88% |
| 35 | 2025-04-07 | 2025-04-09 | MOVE+VIX | +67.6% | 3.98 | 3.30% |
| 36 | 2025-05-12 | 2025-05-12 | MOVE | −3.5% | 3.90 | 3.75% |
| 37 | 2025-11-26 | 2025-11-26 | MOVE | −2.2% | 2.74 | 1.23% |
| 38 | 2026-01-20 | 2026-01-20 | MOVE | +12.5% | 2.85 | 1.39% |
| 39 | 2026-02-03 | 2026-02-03 | MOVE | −3.5% | 4.18 | 2.52% |
| 40 | 2026-03-02 | 2026-03-09 | VIX | +61.9% | – | – |
| 41 | 2026-03-19 | 2026-03-23 | MOVE+VIX | +42.8% | 2.96 | 3.32% |
| 42 | 2026-06-12 | 2026-06-12 | MOVE | −5.5% | 3.04 | 1.97% |
| 43 | 2026-07-08 | 2026-07-08 | MOVE+VIX | +26.0% | 3.16 | 2.14% |
| 44 | 2026-09-15 | 2026-09-15 | MOVE | +13.8% | 3.00 | 1.20% |
| 45 | 2026-09-24 | 2026-09-28 | MOVE+VIX | +31.8% | 3.48 | 1.65% |

Episodes per year (label-1 sessions in brackets): 2021: 6 (19), 2022: 7 (21), 2023: 6 (16), 2024: 13 (41), 2025: 5 (13), 2026 to 11 Nov: 8 (27).

## Reconciliation with the audit's "18 days / 11 episodes"

`IRON_CONDOR_V1_AUDIT.md` §5 quoted "a rough label gives 18 days / 11 episodes in 5.7 yrs". The script behind that figure is not in the repository or the scratch directories, so it cannot be reproduced. Under the approved OR definition the counts are much higher: 61 trigger days, 45 episodes and 137 positive labels. The move leg drives most of it (43 trigger days / 41 episodes), because a 2.5σ move against a 20-session σ is common in calm regimes.

Variants that come close to the audit's figures:
- **AND of the two legs:** 17 label-1 sessions. This is the closest to "18 days" and suggests the rough label used both legs together.
- **VIX leg only:** 26 trigger days, 16 episodes.
- **Both legs on the same day:** 8 days, 8 episodes.

So "too few episodes to calibrate" no longer describes the approved definition. Whether 137 positives in 45 clustered episodes over 5.9 years are enough to calibrate at the 15–25 % thresholds is the S7 question, and it is not answered here.

## S7 hand-off

- The labels are the targets, at session level. Use them with **episode-aware** (blocked) cross-validation: one episode produces up to about 6 consecutive positive labels, so they are not independent.
- Features must respect the point-in-time rule above. The stored history starts in 2021 (VIX 2021-01-04, NIFTY daily 2021-02-15). The audit's item 4 (longer history, about 2007 onward) would raise the episode count.
- The gate stays unavailable until a calibrated model is registered `CALIBRATED` in `forecast_model_registry` under the rules in `forecast/registry.py`. The user said this modelling is **not** to be done on this model.
