# Stage 6 pre-registration — Amendment A1

**Status: FROZEN 2026-11-14, BEFORE the measurement it governs was run.** The
operator made every decision below before any target, statistic or criterion
of phase B had been computed on real data. No outcome of the study had been
seen. The original pre-registration `docs/EVENTCAL_PREREGISTRATION.md` is
unchanged (sha256
`e91d595f30572560e7c4b2b0fc1d4914ee44c4e093921913863120ab96111c42`, first
committed in `7912140b8585c6d787795d7d5bcd68bf70ae1f52`). The sha256 of this
file is pinned in `backend/eventcal/calibration.py` (`AMENDMENTS`). The
measurement refuses to start when this file's sha256 differs
(`check_amendments`), and the path and sha256 are written to `amendments_json`
on every `eventcal_calibration_v1` row.

**What this amendment does NOT do.** It does not change any acceptance
criterion, threshold, statistic, seed label, bootstrap parameter (B = 9,999,
L = 21), sample range, half split, constant in `CONSTANTS_HASH_AT_FREEZE`, or
the verdict rule (section 4.5). It does not change the pinned constants in
`calibration_contracts.py`. Each section below does one of three things. It
(a) records a reading of a point the frozen text left open, (b) narrows a
join, or (c) hardens a refusal guard.

**None of these readings can change a criterion verdict,** with two
exceptions: (d) and (e). Both are conservative or narrowing. (d) can only turn
a SER-2 pass into "undefined, does not pass", never the reverse. (e) can only
remove structures from the composite sample, never add one. Guards (section
9) can only refuse a run. They can never pass a result. All of these readings
were decided outcome-blind.

## 1. (a) Rule 1b(i) group — reported only

Section 4.3 reports "the touch rate of the rule 1b(i) structures against
LOW-band structures with no marker". **Reading:** the rule 1b(i) structures
are the composites whose `rule_fired` is `'1b'`, that is, whose composite was
decided by the rule 1b(i) override. A composite in state
`RISK_ASSESSMENT_INCOMPLETE` under rule 1 that carries a
`holding_period_extreme` record is **not** counted: rule 1 decided it, not
rule 1b(i). The comparison group is state OK, band LOW, and no rule 1b(ii)
marker. Statistic label: `R1B-I.RATES`. Reported only. Rule 1b has no
criterion (section 4.3).

## 2. (b) Rule 1b(ii) group — reported only

Section 4.3 reports "the rate of rule 1b(ii)-marked structures against
unmarked structures of the same band". **Reading:** the marked group is every
composite carrying the rule 1b(ii) marker that has a band, in any state. The
comparison is the unmarked touch rate **per band**, weighted by the marked
rows' band mix (direct standardisation). When a band that occurs among the
marked rows has no unmarked structure, the statistic is **undefined** for that
sample or resample. Statistic label: `R1B-II.RATES`. Reported only.

## 3. (c) Scope of exclusion §1.2(b)

Section 1.2(b), "for the return targets only: a D whose next session is a
special session", applies to the return targets **y1 and g only**. The SV
target ρ5 (and the reported ρ5_c2c) follows the unavailability list of
section 3.3: any of the six bars s_0..s_5 missing, `yang_zhang` returning NaN,
or HAR unavailable. A special next session does not by itself make ρ5
unavailable.

## 4. (d) SER-2 when the bottom mean is zero or n < 30 (conservative)

Section 4.0 lists "mean(y1 | B) = 0" as an undefined case for the tail ratio.
**Reading:** SER-2 on the whole sample with observed mean(y1 | B) = 0, or with
fewer than 30 valid pairs, is **undefined and does not pass**. The SER
indicator then stays PROVISIONAL. This is the conservative reading: an
infinite ratio is never treated as "≥ 1.8".

## 5. (e) Touch join requires the frozen IRON_CONDOR_V1 rules fingerprint (narrowing)

Section 3.4 joins `s7_structure_sample` on `session_date = D`. **Addition:**
the joined row must also carry the frozen IRON_CONDOR_V1 selection-rules
fingerprint, `rules_fingerprint =
b8e32e44c7b00b64eb45d23cdb4b4a402d80906b26ad9daeb396601c6bd8572f`. This is
`s7_data.rules_fingerprint` of `IRON_CONDOR_V1_BALANCED@v4#4e570b76b7a3`
(section 1.1). Its inputs, `backend/forecast/s7_data.py` and
`backend/rules/definitions/iron_condor_v1.toml`, are byte-identical at
`7912140` and at `c1293a3`. The value is pinned in `calibration.py`
(`FROZEN_S7_RULES_FINGERPRINT`). The measurement refuses when the code's
fingerprint differs from it.

A session whose structure row carries another fingerprint is excluded from
both composite criteria. It is counted under its **own exclusion reason**,
`s7_row_other_rules_fingerprint`. It is not counted under `no_s7_row`. This
only narrows the composite sample.

## 6. (f) Row counts

`data_json.row_counts` reports the row count of **every table the measurement
reads**. The list is `calibration.MEASUREMENT_TABLES_READ`:

- the three reconstruction tables;
- `daily_ohlc`;
- `s7_structure_sample`;
- `fo_bhavcopy_row` and `chain_snapshot` (the gate session list);
- `event_calendar_v1`, `event_schedule_doc_v1`, `event_v2`,
  `event_revision_v2` and `event_fetch_log_v2` (the section 2.6 SQL leakage
  audit);
- `eventcal_calibration_v1` (the registration check).

An absent table is reported as `null`. The counts are also computed by the
precondition check, before any target is built. The run-filtered counts
already in the report are kept.

## 7. (g) The single measured run

Phase B measures exactly one reconstruction run:

`run_key = ceaa1fe42e6d1144eef46b717ad313162ddedc288f2945f2d1e7e8e22b1a01b7`

- It was produced by `scripts/eventcal_backfill.py` from git HEAD
  `7912140b8585c6d787795d7d5bcd68bf70ae1f52` (the pre-registration commit).
- Its range is 2021-02-15..2026-10-29.
- It ran on a `sqlite3 .backup` copy of the live DB, taken 2026-11-14 after
  that commit.

**The measurement is executed from the tree at the commit that adds this
amendment.** That tree contains Calendar & Event Risk Stage 5 (`c1293a3`).
Relative to `7912140`, Stage 5 changed these files of
`reconstruction.CODE_FILES`:

- `backend/eventcal/models.py`;
- `backend/eventcal/service.py`;
- `backend/eventcal/store.py`;
- `backend/rules/events.py`.

The `rules/events.py` change is additive: v1 stamp columns and append-only
triggers, applied by `ensure_v1_pit_hardening`, which the measurement does not
call. Stage 6 phase B also adds the `eventcal_calibration_v1` model to
`backend/eventcal/models.py`.

These files are inputs to the reconstruction's run identity. They are not
inputs to the measured run. The run's identity is checked against git at its
own recorded head (section 9). The measurement reports the files that differ
between the run's recorded `code_json` and the measuring tree as
`code.files_changed_since_reconstruction`.

No constant in the `CONSTANTS_HASH_AT_FREEZE` set changed. The measuring tree
still hashes to
`30b0761d76dc5af91d75d390b6d815b82547f537aa86e6c1381ed57e27ecf968`
(`check_constants_under_test` passes). So section 0 requires no constant to be
listed here.

## 8. (h) Disclosure: Stage 5 and the gate session list

The measurement rebuilds the gate session list on the copy with
`service.gate_session_list`. It builds the section 3 targets on that list,
and the y1 and touch-offset definitions depend on it. Stage 5 changed
`backend/eventcal/service.py`, so it **could** alter `gate_session_list`.

At `c1293a3`, `gate_session_list`, `_gate_base_sessions` and
`gate_decision_session` are textually identical to `7912140`. So are
`rules/experiment.py` (`LiveProvider._session_list`) and `rules/select.py`.
Stage 5 only added `gate_horizon_session_list` beside them.

Whatever the code, the existing guard stands. The measurement recomputes the
session-list digest through the reconstruction's `end` date and **refuses**
unless it equals the digest the run recorded (`data_json.session_list.digest`).
A Stage 5 change that altered the list would therefore stop the run. It could
not alter a result.

## 9. Guards added to the precondition check (they can only refuse)

`calibration.load_run_checked` additionally refuses unless every one of these
holds:

1. The run's recorded sample range (`sample_json.range`) equals
   `[SAMPLE_START, SAMPLE_END]` = `["2021-02-15", "2026-10-29"]` exactly.
2. `code_json.git_head` is recorded.
3. That head is `7912140b8585c6d787795d7d5bcd68bf70ae1f52` or a descendant of
   it (`git merge-base --is-ancestor`).
4. `code_json.files` lists exactly `reconstruction.CODE_FILES`, and every
   recorded sha256 equals the sha256 of the git blob at the recorded head
   (`git cat-file blob <head>:<path>`).

The git checks run **read-only** against the repository passed to the
measurement (`--repo`; by default the measuring tree). If git or the
repository is unavailable, the run is refused. It is never skipped. The git
checks of the pre-registration commit itself are no longer optional: the
blob at `7912140` must hash to the frozen sha256, and the commit time must
equal the pinned time.

## Measurement under this amendment

After this file is frozen and committed, run
`python -m scripts.eventcal_calibrate --db <the copy> --run-key
ceaa1fe42e6d1144eef46b717ad313162ddedc288f2945f2d1e7e8e22b1a01b7 --repo <the
live repository> --json <report> --register` once, from the tree at the
amendment commit. The frozen criteria alone decide the verdicts. A
PROVISIONAL outcome is registered with every number (section 7 of the
pre-registration).
