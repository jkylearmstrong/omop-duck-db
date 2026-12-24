# R02 comparison: the study with the full proposed diabetes rule, against C372

**Status: Draft record, not reviewed.** Totals across the study's sites only: no site names, site letters or per-site counts. Source: the
maintainer's run report of 2026-12-23; per-site outputs stay on the maintainer's machine. R02 is a what-if run. C372 stays the paper of
record: no bundle was built, nothing was uploaded, and no default changed.

## What changed between the two runs

R01's medication rule (the SAS extraction's list of RxNorm codes, prescriptions only; see `R01_COMPARISON.md`) plus two options:
a prescription within 280 days of a pregnancy or birth code does not count on its own (`diabetes_drug_records = "prescribed_not_pregnant"`),
and metformin-only prediabetes / PCOS patients with an HbA1c of 6.5 % or more stay in (`metformin_only_keep_hba1c = TRUE`).
Run at commit `fb86a08` (package 0.52.0, DuckDB 2.0.1), 98 features, 166 minutes, exit 0, 575,179 qualifying stays. The patient count
is the one check M08 gave beforehand (244,111).

## Result

The limits are those of R01, set before either run.

| Result | Similar means | R02 against C372 | Similar |
| --- | --- | --- | --- |
| AUROC, four models | every model within 0.010 | largest change 0.001 | yes |
| 30-day readmission | within 0.5 points | +0.2 points (10.3% to 10.5%) | yes |
| Odds ratios (103) | none reverses; at most 10% change whether the interval includes 1 | 0 reverse, 6 change | yes |
| Top 10 predictors, XGBoost | at least 8 the same | 9 (white cell count in, age out) | yes |

| Patients | Count | Readmitted |
| --- | --- | --- |
| C372 and C520 | 225,506 | 10.3% |
| R02 | 244,111 | 10.5% |
| In both | 223,205 | 10.4% |
| Entered | 20,906 | 11.7% |
| Left | 2,301 | 4.3% |

AUROC C372, R01, R02: HistGBM 0.734, 0.736, 0.735; XGBoost 0.733, 0.736, 0.734; random forest 0.722, 0.724, 0.723; logistic regression
0.723, 0.724, 0.724. Tested on a site left out of training: 0.71 to 0.74 in all three. In the patients who entered, R02's models reach
0.735 to 0.751.

One of 65 Table 1 rows moved by 2 points or more: systemic corticosteroids, 32.4% to 34.4%. The shift of R01 in age 18 to 44 years
is below that limit in R02.

## Open

The choice between this rule and C372's belongs to the maintainer and the clinical co-author, as do the parts of the rule itself:
the pregnancy window, metformin only, insulin only, and doses given in hospital without a prescription.
