# C502 results: LT-01, LT-04(b) and LT-06 on the site databases

**Status: NOT RUN.** This is an empty template. The three read-only scripts exist and are tested on synthetic data only
(`tests/test_live_testing_scripts.py`, register CO-08, CO-10, ET-15, ET-16, ET-22, FD-04); none has been run on real site data.
Until the tables below are filled from a recorded run, C502 is a validation capability, not validation evidence.

Fill only with the scripts' `--pool` output: totals across sites, yes/no answers and numbers of sites, totals under 11 as `<11`. No
site names, site letters or per-site counts. Per-site JSON stays at the site.

## Run

| Field | Value |
| --- | --- |
| Date | |
| Package version and commit | |
| DuckDB version | |
| Vocabulary release (attached yes/no) | |
| Sites pooled | |
| `--allow-mixed` used (and the problems it printed) | |
| Run time against the stated limit | |

## LT-01: ETL drop-and-count rules on the raw extracts (`site_etl_audit.py --pool`)

Equivalent counts, not a package ETL build: this can confirm or contradict the prediction, but LT-01 closes only on a package
build at a site.

| Count | Total | Zero at every site (yes/no) | Nonzero at every site (yes/no) | Largest share of its table (%) |
| --- | --- | --- | --- | --- |
| Rows of patients missing from DEMOGRAPHIC (all source files) | | | | |
| Patients with no usable birth date | | | | |
| IP/EI stays with no discharge date | | | | |
| Enrolment rows left out / clipped / open-ended | | | | |
| Orphan rows in the database | | | | |
| 0-day or null-end inpatient stays | | | | |

## LT-04(b): canonical cohort against the portable SQL and Circe definitions (`cohort_path_comparison.py --pool`)

Patient membership over the whole history. Same patients does not mean same index stays, dates or outcomes (see the limit in the
script's docstring); no outcome equivalence is claimed.

| Step (relaxation, cumulative) | Patients differing vs SQL | Part attributed | Patients differing vs Circe | Part attributed |
| --- | --- | --- | --- | --- |
| Canonical | | | | |
| Diabetes rule | | | | |
| Length of stay | | | | |
| Wash-in | | | | |
| Transfer and SH exclusions | | | | |
| Age (year difference) | | | | |
| Follow-up (observation period or death) | | | | |
| Residual | | | | |

| Diabetes definition | Total |
| --- | --- |
| Difference, medication arm (names vs ATC A10) | |
| Difference, HbA1c raw value vs NGSP % (F4) | |
| Difference, other | |
| Sites with `define_study_cohort` warnings / unexposed tables | |

## LT-06: DQD on the site databases (`site_dqd.py --pool --classes`)

| Check name | Sites failing | Class (data problem, check problem, undecided) |
| --- | --- | --- |
| | | |

Headline "clean at every site": only if the vocabulary was attached, the concept-level checks ran and every table was exposed
at every site.

## Age with a partial birth date (CO-11, optional, same session)

`scripts/validation/age_birth_date_boundary.sql` on each database, totals summed across sites.

| Count | Total |
| --- | --- |
| Persons with no birth month / no birth day only | |
| Eligible-type stays with a partial birth date | |
| Stays whose age-18 verdict depends on the convention | |

## Scoring

After the run, add the result lines for LT-01, LT-04(b) and LT-06 in
[`LIVE_TESTING_ACCEPTANCE.md`](../LIVE_TESTING_ACCEPTANCE.md#scoring) and any defect found in the
[LT-11 log](../live_testing/LT-11_defect_log.md).
