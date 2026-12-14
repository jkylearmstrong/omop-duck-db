# C500 evidence reconciliation (0.50.0 rerun and the checks that followed)

**Status: Draft record, not reviewed.** Totals across the study's sites only: no site names, site letters or per-site counts. The
per-site outputs and the run directories stay on the maintainer's machine. Nothing here was reproduced in the repository's CI; the
numbers are the maintainer's run reports, consolidated so a reviewer can find them in one place
([external review 2026-12-14](../reviews/live_testing_evidence_review_2026-12-14.md), section 12).

**Paper of record:** C372 (0.37.2), N = 225,506, 30-day readmission 10.3%. C500 is **not** a baseline: it carries the HbA1c defect
below. The paper's numbers were not replaced by any run recorded here.

## 1. C500: 0.50.0 start-to-finish rerun against C372 (2026-12-13)

Tag `v0.50.0` (`44f4d27`), the C372 command unchanged, DuckDB 2.0.1, run time 2 h 30 min, exit 0, privacy scan 0 hits.

| Check | Result |
| --- | --- |
| Cohort N | 225,501: fewer than 11 patients lost against C372, 0 gained |
| Readmission rate | 10.3% (unchanged) |
| Shared patients: index stay, outcome, every feature | Identical to C372 |
| Control: 0.50.0 model code on the C372 cohort | Reproduced the C372 tables exactly, so the model-table shifts come from the lost patients only |
| Table 2, odds ratios | Unchanged |
| Other printed values | Top cross-site AUROC printed 0.73 (C372: 0.74); tuned logistic regression C = 0.01 (C372: 0.1); 3rd and 4th SHAP predictors swapped |
| Release gate / maintainer's checker | 52 of 52 / 0 fails |
| Unexplained differences | 0 |

Pre-run counts over all inpatient stays (people, not the study cohort; an upper bound):

| Rule | People |
| --- | --- |
| HbA1c >= 6.5: old rule only | 244 |
| New NGSP-scale rule only | 0 |
| Both | 134,277 |
| Stays of visit types 9201 + 262 before / after the 262 change | 438,160 / 438,160 (the site databases hold no 262 visits) |

## 2. Defect found by C500 and its fix (LF-01)

About 270,500 HbA1c rows carry a PCORnet null code (`NI`, `UN`, `OT`) as unit text. The 0.50.0 rule read these as untrusted units
and dropped the value; every patient lost in C500 had such a row with a value between 6.5 and 20, as did 243 of the 244
old-rule-only people. Fix: PR 197 (merged `02a3325`, released in 0.51.0): `NI` and `UN` count as no unit, `OT` only for values up
to 20 (the `OT` choice awaits clinical review, G1-02).

**Cohort recheck at `02a3325` (2026-12-14):** 0 patients lost, 0 gained against C372; N = 225,506; every index stay, outcome and
cohort column matches. Features and models were not rerun at that commit, so the C500 bundle stays defective and unused.

## 3. Null-code release check (read-only, 2026-12-14)

Run on current main after PRs 197, 198 and 200, 9 minutes, nothing written. Counts rounded to the nearest 100. Four raw files had
malformed lines that were skipped, so their counts may be slightly low. These are the aggregates also quoted in PR 201.

| Question | Affected | Share |
| --- | --- | --- |
| Sex not male or female (people with an inpatient visit) | about 100 of 610,400 | < 0.1% |
| Days supply over 365 (rows with a days supply) | about 5,700 of 43.1 million | < 0.1% |
| Deaths without a usable date | 2,700 of 210,400 | 1.3% (all blank in the source) |
| Inpatient stays with no principal diagnosis | 72,500 of 1,959,300 | 3.7%, at every site |
| Inpatient discharge status `OT` | 12,200 of 2,023,900 | 0.6% |

| Column | `NI` | `UN` | `OT` |
| --- | --- | --- | --- |
| Diagnosis type (`PDX`), inpatient | 1.8% | 12.0% | 0.3% |
| Discharge status, inpatient | 37.4% | < 0.1% | 0.6% |
| Race | 4.6% | 0.6% | 1.9% |
| Ethnicity | 2.6% | 2.1% | 0.1% |
| Lab and vital units | 2.3% | < 0.1% | 0.8% |

Also: no one-digit race codes and no padded or lower-case codes in the raw fields checked; no null-code unit mapped to a real unit;
the payer table is empty at every site. Decisions taken on these counts (maintainer, 2026-12-14): unknown sex and a missing
principal diagnosis become indicators in the paper profile at its next rerun (PR 201); discharge `OT` stays a recorded "other"
category; days supply outside 1-365 is read as missing (ET-31); deaths without a usable date stay out, counted (ET-32).

## What this record does not cover

- LT-01, LT-04(b), LT-06: C500 does not run them (site databases from another builder; no DQD; one cohort path). See
  [C502](C502_RESULTS.md).
- The 0.51.0 rerun with the two indicators: [C510](C510_COMPARISON.md).
- Independent reproduction: none. A reviewer without site access can check the code paths and tests named above, not the counts.
