# C510 comparison: 0.51.0 study rerun against C372

**Status: Draft record, not reviewed.** Totals across the study's sites only: no site names, site letters or per-site counts. Source:
the maintainer's run report of 2026-12-14; per-site outputs stay on the maintainer's machine. C372 stays the paper of record: no
bundle was built from C510, nothing was uploaded, and no manuscript number was replaced.

## What changed between the two runs

C510 is a **new analytical specification**, not a reproduction. 0.51.0's paper profile (`profile = "ederri"`) adds two
missing-data indicators (maintainer's decision, 2026-12-14, PR 201):

- `sex_unknown`: sex not recorded as male or female is its own category instead of being read as male;
- `principal_dx_missing`: an index stay with no diagnosis marked principal is flagged; `n_secondary_dx` is unchanged.

`unknown_sex = "male"` and `missing_principal_dx = "count_all"` reproduce C372. Everything else (cohort rules, other features,
model grid, seeds) is the C372 command unchanged, run at tag `v0.51.0` (`d697198`) on DuckDB 2.0.1: 154 minutes, exit 0.

## Result

| Item | C372 | C510 | Cause |
| --- | --- | --- | --- |
| Patients (cohort N) | 225,506 | 225,506 | Identical rows, index stays and outcomes |
| 30-day readmission | 10.3% | 10.3% | No change |
| Table 1, "Sex: Unknown" | not shown | < 11 (0.0%) | `sex_unknown` |
| Table 1, "No Principal Diagnosis Recorded" | not shown | 27,404 (12.2%) | `principal_dx_missing` (see the flag below) |
| eGFR not measured | 4.8% | 4.8% (fewer than 11 more stays) | eGFR is not computed without a male/female sex |
| All other Table 1 rows | | identical | |
| AUROC, HistGBM and XGBoost | 0.73 (0.73-0.74) | same | Models refit |
| AUROC, random forest and logistic regression | 0.72 (0.72-0.73) | same | Models refit |
| Existing odds ratios (103) | | 20 moved, by at most 0.03 | Models refit |
| p < 0.05 verdicts | | 3 of 103 changed: AST not measured became significant; hemoglobin not measured and complicated diabetes no longer are | Models refit |
| Top 10 predictors | | same 10, different order | Models refit |
| Sensitivity-analysis AUROCs | | moved by at most 0.0006 | Models refit |
| Unexplained differences | | 0 | |

New odds ratios: No Principal Diagnosis Recorded 1.13 (1.07-1.19). Sex: Unknown 10.33 (0.90-118.30), resting on fewer than 11 stays:
not interpretable, and a reason to consider pooling it or leaving it out of the odds-ratio table.

## Flagged issues

1. **The principal-diagnosis flag over-counts (LF-02).** Of the 27,404 flagged stays, 7,232 have a principal diagnosis on the
   index visit dated before admission (an ED arrival or a pre-admission order), which the 0.51.0 rule ignored; 11,046 have no
   diagnosis linked to the stay; 9,126 have diagnoses but none marked principal. The rate also differs considerably between
   sites, so its odds ratio may partly reflect site. Fix in review: PR 205 (`principal_dx_rule = "index_visit"`, default), expected
   to bring the flag to about 20,172 stays (8.9%) if the three groups are exhaustive. That figure is a projection, not a run.
   It stays above the 3.7% of the null-code check, which counted every inpatient stay with no principal code, not cohort index
   stays.
2. **Release gate 51 of 52, maintainer's checker 1 failure, same cause (LF-03).** The site databases have no omop-duck-db build
   stamp (another builder), and `run_study()` counted its own stamp warning as an unexpected data finding. Not a data problem.
   Fix in review: PR 205 (an unstamped database is an expected note).
3. **Methods text.** The v0.37.1 manuscript template does not describe either indicator. Draft wording: PR 203 (awaiting the
   maintainer and the clinical co-author).

Also measured in this run (step 1a): 2,700 of 210,400 death records (1.3%) have no usable date, all blank in the source, so better
date parsing would not recover them. Handling stays the maintainer's decision.

## Before any manuscript number is replaced

- PR 205 merged, then a C510-style rerun that records the new flag rate and a release gate of 52 of 52 (expected; not yet run).
- The maintainer's decision to move the paper from C372, with the Methods text (PR 203) agreed with the clinical co-author.
- This record reviewed (acceptance matrix row G2-09).
