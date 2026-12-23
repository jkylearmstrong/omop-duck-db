# R01 comparison: the study with the extraction's medication rule, against C372

**Status: Draft record, not reviewed.** Totals across the study's sites only: no site names, site letters or per-site counts. Source: the
maintainer's run report of 2026-12-23; per-site outputs stay on the maintainer's machine. R01 is a what-if run. C372 stays the paper of
record: no bundle was built, nothing was uploaded, and no default changed.

## What changed between the two runs

The medication criterion of the diabetes phenotype: C372 searches ten drug names in the source text of any drug record. R01 matches the
SAS extraction's list of RxNorm codes, each code itself, in prescriptions only (`diabetes_drug_rule = "rxnorm_cuis"`,
`diabetes_drug_records = "prescribed"`). Run at commit `00e122e` (package 0.52.0, DuckDB 2.0.1), 98 features, 159 minutes, exit 0.
C520 (0.52.0, drug names) sits between the two and holds the patients of C372.

## Result

"Similar" was defined before the run.

| Result | Similar means | R01 against C372 | Similar |
| --- | --- | --- | --- |
| AUROC, four models | every model within 0.010 | largest change 0.003 | yes |
| 30-day readmission | within 0.5 points | +0.1 points (10.3% to 10.4%) | yes |
| Odds ratios (103) | none reverses; at most 10% change whether the interval includes 1 | 0 reverse, 6 change | yes |
| Top 10 predictors, XGBoost | at least 8 the same | 9 | yes |

| Patients | Count | Readmitted |
| --- | --- | --- |
| C372 and C520 | 225,506 | 10.3% |
| R01 | 249,724 | 10.4% |
| Entered | 24,369 | 10.7% |
| Left | 151 | 7.3% |

AUROC C372 to R01: HistGBM 0.734 to 0.736, XGBoost 0.733 to 0.736, random forest 0.722 to 0.724, logistic regression 0.723 to 0.724. In the
patients who entered, R01's models reach 0.739 to 0.758.

## Open

- One Table 1 row moved by 2 points or more: age 18 to 44 years, 10.4% to 12.4%. Of the patients who entered, 7,397 (30.4%) are that
  young, and half of those have a pregnancy or birth code in the year before admission or during the stay (16.0% of all who entered).
  67.8% of those who entered have insulin as their only listed drug and 14.4% have metformin only (check M07, read-only, totals).
- Two options came out of this, both off by default and not part of R01: `diabetes_drug_records = "prescribed_not_pregnant"` and
  `metformin_only_keep_hba1c = TRUE`. The table below has their counts.
- The choice between this rule and C372's belongs to the maintainer and the clinical co-author.

## The two options, counted (check M08, 2026-12-23)

Read-only, commit `d01cb97`, 54.5 minutes. Every eligible stay in the window, before one stay per patient is drawn. No model was trained.

| Version | Stays | Patients | New patients | Patients leaving |
| --- | --- | --- | --- | --- |
| R01's rule | 583,232 | 249,724 | 0 | 0 |
| and a prescription around a pregnancy does not count on its own | 575,113 | 244,062 | 0 | 5,662 |
| and a high HbA1c keeps metformin-only patients | 583,299 | 249,774 | 50 | 0 |
| both | 575,179 | 244,111 | 49 | 5,662 |

How many of the 5,662 were already in C372 was not counted.
