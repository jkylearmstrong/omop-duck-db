# Known limitations

**Status: Proposed (skeleton).** What the package does not do, or does only approximately, that a statistical or clinical reviewer
should know. Each entry names where it applies and what would close it. Update this file in the pull request that adds, changes or
removes a limitation.

## Statistical methods

- **CIF intervals are pointwise.** `estimate_cif()` gives Aalen-Johansen standard errors (infinitesimal jackknife, equal to
  `survfit`) and log-scale pointwise intervals; there are no simultaneous bands. Simulated coverage is 95-96% at n = 200
  (`validation/results/survival_simulation.md`); small samples and sparse events are not simulated yet.
- **`fine_gray_estimator()` takes one binary or numeric covariate.** It equals `cmprsk::crr` for that case (sandwich SE with the
  censoring term); there is no multivariable Fine-Gray model, no time-varying covariates, and censoring weights assume censoring
  does not depend on covariates (as `crr` without `cengroup`).
- **Same-time events.** Events of both types and censorings at the same time share one risk set; censored subjects are at risk at
  their censoring time, as in `survfit`. No ordering within a day is applied.
- **Median survival** is the first time with S(t) ≤ 0.5; it is not interpolated, and no interval is given.
- **Federated survival** (`consortium_survival_meta_analysis`) gives 95% intervals only (no `alpha`), one 0/1 exposure without
  covariates, and the first event per patient. Recurrent readmission models, and joint models of readmission and death, are not
  included. An estimate that does not say what it estimated cannot be checked before pooling. Curves hide event counts below the
  limit, not censoring counts. When sites send risk tables at their own event times, the number at risk between those times is
  approximate (send an agreed time grid).
- **Propensity model is a main-effects logistic regression.** It equals `WeightIt::weightit(method = "glm")`; there are no
  splines, interactions, or other estimators (GBM, CBPS, entropy balancing). Missing covariates are set to the median (with a
  warning); there is no multiple imputation or missingness indicator. Separation is warned about, not handled.
- **Post-weighting SMD uses the pre-weighting pooled SD** and weighted means only (no weighted variance); `cobalt` reports the same
  default. A zero pooled SD falls back to the whole-sample SD, as `cobalt::col_w_smd` does (PS-04). Every column is standardised as
  continuous (n - 1 variances); `cobalt`'s default for binary columns is the raw difference in proportions.
- **Matching is greedy nearest neighbour only** (as `MatchIt` `method = "nearest"`, distance logit PS). No optimal, full or
  genetic matching, no exact matching on covariates, no Mahalanobis distance. Dropping unmatched treated units changes the estimand
  to the effect in the matched treated; the count is reported (`n_treated_unmatched`) and a warning is given.
- **Bootstrap units.** `study_report.bootstrap_ci` is a 95% percentile bootstrap over rows, or over patients when `groups` is given
  (cluster bootstrap by weights). Resamples with one outcome class are skipped without notice, and a metric with no valid resample
  shows `(0, 0)`. `model_ablation.ablate_feature_groups` resamples rows and assigns folds by row by default (right for the
  one-stay-per-patient study cohort); pass `cluster` (patient id per row) for repeated stays. `compare_model_runs` requires one row
  per patient. `fine_gray_estimator` and the survival intervals are analytic, not bootstrap.
- **Decision curves** give net benefit and the treat-all / treat-none curves; no interval and no interpolation between thresholds.
- **Pooled AUPRC** across sites is an n-weighted mean of site values, not the AUPRC of the pooled data.

## Cohorts and phenotypes

- **Deaths after discharge leave the readmission cohort by default.** With the readmission defaults
  (`readmission_estimand = "survivors"`, Kyle's decision 2026-12-13), a death is not follow-up evidence, so a patient who dies
  within 30 days of discharge without a readmission or another record is dropped as not followed up (case C16 in
  `validation/fixtures/cohort_membership_cases.csv`). The estimand is readmission among 30-day survivors, and the cohort holds no
  competing deaths: CIF and Fine-Gray on it describe survivors only. `readmission_estimand = "population"` keeps those patients
  (a death after discharge completes follow-up) for population-level risk with death as a competing event. Adding `"death"` to
  `followup_evidence` alone does not do this: it only counts deaths on or after day 30.
- **A stay starting on the discharge day is not a readmission** (transfers and overlapping records, case C05);
  `merge_episodes_days` is the sensitivity analysis.

- **HbA1c units in the diabetes phenotype** (`define_study_cohort(require_diabetes = TRUE)`): values are put on the NGSP % scale
  before `>= 6.5` (mmol/mol converted, other recorded units not used, unitless values read as % only up to 20). The unitless rule
  keeps the legacy reading of the SAS extraction's codes and needs clinical review. The PCORnet null codes `NI` (no information)
  and `UN` (unknown) in `unit_source_value` are read as no unit; `OT` (other) is read as no unit only for values up to 20, and a
  larger `OT` value is not used. **The `OT` choice needs clinical review**: `OT` says a unit was recorded but not coded, and the
  rule relies on no mmol/mol HbA1c being 20 or less. The portable Circe/SQL diabetes definitions
  still compare the raw value with 6.5.

- **Bedside scores** (`calculate_bedside_scores`) are approximations from CDM data. HOSPITAL uses the lowest hemoglobin and
  sodium of the stay (the published score uses the value at discharge) and counts every index stay as urgent. SOFA covers four of
  six organ systems, without vasopressors or urine output. CHA2DS2-VASc counts no systemic embolism other than stroke or TIA.
  Values are taken to be in conventional units. Without `concept_ancestor`, only the listed ancestor concepts and source codes count.
- **Diabetes diagnosis in the study phenotype** follows the vocabulary hierarchy, so its members depend on the vocabulary release.
  Diabetes coded only in pregnancy does not count, gestational or not, so a patient with pre-existing diabetes whose record holds
  only O24.0-O24.3 or 648.0 is missed. Neonatal diabetes (P70.2) is below "Diabetes mellitus" and counts, although its code is not
  in the source-code list; so do a few conditions of the newborn of a diabetic mother. The study takes adults only. Without `concept_ancestor`, only
  the listed ids and source codes count.
- **`get_phenotype_concept_set()` bundles** are starting points without clinical review. `standard_concept_ids` are ancestors: use the
  `concept_set` with descendants. A bundle does not hold every concept its ICD codes map to: codes that map to a broad
  concept (such as "Disorder of vein of lower extremity") are left out on purpose, and the ICD-9 prefix lists are not complete. The aortic
  stenosis bundle does not grade severity.

- No phenotype has had independent clinical review or reference-standard validation. Circe parity shows the compiler matches
  CirceR; it does not show that a definition captures the intended patients.

## ETL

- **Rows of patients missing from DEMOGRAPHIC are dropped** by the package PCORnet ETL (0.50.0, Kyle's decision 2026-12-13):
  they cannot enter a cohort (no birth date, sex or observation period). The build prints the count per table and the CLI
  writes it to the run manifest (`orphan_rows_dropped`). The site databases of the study are built by a separate builder and
  may still hold such rows; `etl_reconciliation_report` shows them there as `orphans`.
- Interrupted or partial loads are not tested; rerun a full build (`--build-schema`).
- Lab units: `RESULT_UNIT` maps to a UCUM concept by exact (case-sensitive) code, then only through the reviewed
  spellings in `inst/extdata/lab_mappings/ucum_unit_variants.csv`. A source that writes a case-sensitive code in the
  wrong case (`G` for grams, `S` for seconds) gets the concept that code means in UCUM (gauss, siemens), not what the
  source meant; spellings not in the table stay 0. The ETL prints the unmapped units; the table is reviewed by hand.
- Qualitative lab results map only through the reviewed list `result_qual_values.csv` and only to SNOMED Meas Value
  concepts of those exact names; other values (and NI, UN, OT) stay 0. The list has not been checked against every
  site's `RESULT_QUAL` values; the counts the ETL prints show what is left.
- A drug era's `gap_days` counts calendar days with no exposure, end dates included (Jan 1-20 then Feb 1-Mar 2 gives 11).
  OHDSI's era scripts compute `gap_days` from date differences, which gives 12 for the same exposures; the two differ
  by one day per gap.

## Privacy (OMCP)

- Small-cell suppression is not differential privacy.
- `with_laplace_noise()` (formerly `with_differential_privacy()`) is the Laplace mechanism only. It keeps no privacy budget
  and does not bound each person's contribution; the caller must do both before calling a release differentially private.
- It does not stop differencing (two allowed queries subtracted) or probing with `HAVING COUNT(*) = k`.
- A mean of a 0/1 indicator (`AVG(CASE WHEN ... THEN 1 ELSE 0 END)`) is not recognised as a share and is returned as it is.
- A share is allowed only in the outermost `SELECT`; queries that compute one in a CTE or subquery are refused rather than checked.
- Results may be individual-level; governance is the site's job (see the disclosure vignette).
- Free-text columns other than notes and `value_as_string` (for example `drug_exposure.sig`, `stop_reason`) are not blocked
  (`validation/OMCP_THREAT_MODEL.md`, R5).

## Software

- Coverage floors: overall Python 88% and R 82%, and per-module floors for 9 critical Python modules; R has no per-file floors.
- Mutation testing is run by hand, not in CI; its surviving mutants are listed in `validation/results/mutation_testing.md`, and
  survival (71%) and propensity (64%) still have open gaps beyond the equivalent mutants.
- CI runs R and Python suites on Linux and Windows; macOS is checked by hand only.
