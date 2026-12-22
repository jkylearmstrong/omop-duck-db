# Statistical and clinical validation readiness checklist

**Status: Proposed.** Nothing in this document says the package is statistically or clinically validated. It lists the evidence that
must exist before an independent statistical or clinical reviewer is asked to sign off, and what the repository already holds toward it.

A passing test suite alone is not statistical or clinical approval.

The question every item serves: **could a clinically meaningful data-definition or transformation error change the study
population, exposure classification, outcome, follow-up, or the interpretation of an estimate?** A technically correct
implementation can still encode a wrong clinical definition, and a clinically appropriate definition can still be implemented
wrongly; the package passes only when both are shown independently. Parity between R and Python does not prove correctness: both
can reproduce the same error, so critical transformations also need an independent reference calculation.

These files live in `validation/` rather than `docs/validation/`: `docs/` is where pkgdown builds the website, and it is git-ignored and cleaned on every build.

## Three levels of claim

| Level | What may be claimed | Who signs |
| --- | --- | --- |
| Software validated | The code passes independent technical and numerical reference tests. | Package maintainer |
| Statistically validated | The methods have been checked independently, including simulations, assumptions and uncertainty. | Independent statistician |
| Clinically validated | The phenotypes and outcomes have clinical review and reference-standard evidence. | Independent clinical reviewer |

No level has been reached for the package as a whole. Individual items below say where evidence exists.

## How this is maintained

This is an ongoing programme, not a one-off review.

1. **Every pull request** that changes statistical, cohort, phenotype, privacy (OMCP, suppression) or ETL code adds or updates its tests
   in [`TEST_REGISTER.md`](TEST_REGISTER.md) and the evidence column of the matching item here. A change that removes or weakens a
   check says so in the PR and in [`KNOWN_LIMITATIONS.md`](KNOWN_LIMITATIONS.md).
2. **Before each release** the maintainer reviews the milestone table below, updates *Last reviewed*, and records open critical or
   high findings with their disposition in the release notes. A release does not claim any level of validation that the table does not support.
3. **Sign-offs** are recorded only by the person who gives them, with date, release and source revision. None are recorded yet.
4. **Every pull request that changes a cohort or ETL definition** (inclusion or exclusion rules, visit or concept definitions, date
   conventions, units, observation periods, drops) includes a before/after reconciliation on a named test database, in the PR
   description and, for a release, in `validation/results/`:

   | Measure | Before change | After change | Difference |
   | --- | --- | --- | --- |
   | Source records | | | |
   | Eligible patients | | | |
   | Included patients | | | |
   | Excluded patients (by rule) | | | |
   | Outcome events | | | |
   | Person-time (days of follow-up) | | | |

   A change to observation periods or follow-up also compares the follow-up distributions (median and quartiles). Counts from site
   data are kept at the site; only synthetic or suppressed aggregate numbers go into the public repository. An unexplained difference
   blocks the PR until it is explained.
5. **Every clinical domain** has a mapping specification ([`MAPPING_SPECIFICATION_TEMPLATE.md`](MAPPING_SPECIFICATION_TEMPLATE.md))
   that the code is checked against; a PR that changes a domain's mapping updates its specification.

### Milestone status

| Milestone | Scope | Owner | Status | Evidence | Last reviewed |
| --- | --- | --- | --- | --- | --- |
| 1. Immediate correctness | OMCP share classification; survival `alpha`; competing risks with one event type absent; survival inputs and event-time edge cases; AUPRC and weighted-metric reference tests | Package maintainer | In review | Survival, metric and OMCP reference tests in the Milestone 1 PR; AUPRC ties and OMCP casts in PR 175 | 2026-12-12 |
| 2. Statistical validation | Propensity scores, weights and overlap, matching, survival and competing-risk simulations, calibration and decision curves | Package maintainer, then independent statistician | In review | Reference tests against `survfit`, `cmprsk::crr`, `WeightIt`, `MatchIt` and `glm`; survival simulation (`validation/results/survival_simulation.md`); register rows CR-04/05, SIM-01, PS-01..03, MT-01/02, CA-01/02. No independent statistician has reviewed it | 2026-12-13 |
| 3. Cohort and ETL validation | Cohort membership fixtures, phenotype concept sets, index dates and outcome windows, OMOP integrity and reconciliation, vocabulary mapping review | Package maintainer | Partly evidenced | Circe parity, DQD, key checks, cross-language parity; membership case table (CO-03); source-to-target reconciliation and rebuild check (ET-03, ET-04); rows of patients missing from DEMOGRAPHIC dropped and counted (ET-05); mapping review template (no review recorded) | 2026-12-13 |
| 4. Clinical validation | Phenotype specifications, independent clinical review, reference-standard validation, sensitivity and PPV, subgroup and external validation | Clinical reviewer (to be named) | Not started | Templates only (specification, review record); a draft specification of the study cohort with the clinical sections open. No clinical reviewer named, no review recorded | 2026-12-13 |
| 5. Release governance | Enforced CI and coverage thresholds, mutation testing, validation dossier, statistical and clinical approval | Package maintainer | Partly evidenced | CI, overall coverage floors (Python 88%, R 82%), Python floors for 9 critical modules, mutation testing of survival, metrics, OMCP and propensity (`validation/results/mutation_testing.md`), API freeze, environment pins (section 6). No validation dossier or approvals | 2026-12-13 |

Status values: Not started, Partly evidenced, In review, Evidence complete (awaiting sign-off), Signed off.

## Acceptance gates

Proposed formal gates, all four required before statistical or clinical approval (section 8). None is met for the package as a whole.

| Gate | Required evidence | Status | Where |
| --- | --- | --- | --- |
| 1. Clinical definition approval | Phenotypes and concept mappings documented (one mapping specification per domain); units, thresholds and date conventions reviewed; cohort inclusion and exclusion criteria approved; outcome and competing-risk definitions (estimand) approved | Not met: templates and one draft phenotype specification; no mapping specification filled in; no reviewer named | Sections 2, 5, [Temporal definitions](#temporal-definitions), [Clinical data integrity](#clinical-data-integrity) |
| 2. Data integrity verification | Source-to-target record reconciliation; duplicate and missing-record assessments; exposure and observation-period validation; cohort counts and follow-up distributions reconciled; no unexplained change in patient or event counts | Partly evidenced: ET-03..14, CO-03..06, key checks, DQD; exposure dates and eras tested (ET-10), no observation-period follow-up comparison; before/after reconciliation rule new (rule 4 above) | Section 3 |
| 3. Statistical implementation verification | Mathematical definitions documented; independent reference calculations; edge cases and invalid inputs tested; outputs independently checked; Python/R parity | Partly evidenced: reference tests for survival, competing risks, propensity, matching, metrics, calibration (section 1); not every function has a written definition and estimand | Section 1 |
| 4. Independent review | Statistical reviewer approves estimands and calculations; clinical reviewer approves phenotype and clinical definitions; deviations and limitations documented; outstanding risks accepted or resolved | Not met: no reviewer named, no sign-off | Sections 7, 8 |

## Temporal definitions

Dates decide who is eligible, exposed, at risk and observed. Each definition below must be written down once, used the same way in R
and Python, and tested at its boundaries. Dates are inclusive calendar days unless stated: an interval `[a, b]` holds `b - a + 1` days.

| Definition | Required convention or question | Where defined now | Status |
| --- | --- | --- | --- |
| Index date | Which event and which date of it (admission or discharge) | Study cohort: admission `s` of the drawn stay; Circe target cohort: discharge date ([`phenotypes/readmission_study_cohort.md`](phenotypes/readmission_study_cohort.md)) | Documented for the study cohort; not reviewed |
| Exposure start and end | Drug exposure end = `start + days_supply - 1` (inclusive); rule when days supply is missing or zero | `build_omop_cdm` / `etl_pcornet.R`: a dispensing ends on its last day of supply; missing end = start + days_supply - 1 (PR 185) | Implemented and tested (ET-10); not reviewed |
| Drug-era gaps and boundaries | Uncovered days between exposures counted inclusively; persistence window (30 days); tests for one-day supply, adjacent, overlapping, separated exposures and several gaps | `build_drug_era` (R and Python), per RxNorm ingredient (PR 185) | Implemented and tested (ET-10); not reviewed |
| Washout and lookback | Length and whether the boundary day counts | Study cohort: observation period starting on or before `s - 365` (case C02 tests the boundary) | Documented and tested (CO-03); not reviewed |
| Follow-up start and end | First and last day at risk; evidence that the patient was observed | Readmission window `(e, e + 30]`; follow-up evidence = any record on or after `e + 30` | Documented and tested (CO-03); not reviewed |
| Outcome occurrence date | Which date of the outcome event counts | Readmission: start of the next 9201/262 visit | Documented and tested; not reviewed |
| Death and censoring | Death date source precedence; whether death ends follow-up, censors or competes | `define_study_cohort(readmission_estimand = )`: `"survivors"` (default) or `"population"` with death as a competing event | Both estimands implemented and tested (CO-06); which one the study reports is not yet reviewed; death source precedence not documented |
| Observation periods | Source precedence (enrolment, events); end-date cap; extensions | `build_observation_period`, `data_cutoff`; observations, devices and death now extend periods, `legacy` keeps the old five domains (PR 185) | Tested (ET-13); needs a before/after follow-up comparison on a test database |

## Clinical data integrity

| Area | Required evidence | Failure condition | Repository evidence |
| --- | --- | --- | --- |
| Drug exposure | Drug concept, ingredient mapping, exposure dates, days supply, era construction | Exposure duration or treatment periods wrongly represented | Concept sets from vocabulary hierarchies; inclusive exposure ends and eras per ingredient with uncovered-day counts (ET-10); no mapping specification |
| Diagnoses | Valid concept sets, source-code mappings, inclusion and exclusion logic | Patients classified by inappropriate or overly broad definitions | Circe parity; Charlson vs FeatureExtraction; no mapping specification |
| Laboratory results | Value, unit, reference interpretation, qualitative-result mapping | Different units or result categories treated as equivalent without justification | Exact UCUM code first, then only the reviewed spellings in `inst/extdata/lab_mappings/ucum_unit_variants.csv` (`G`/`g`, `S`/`s` kept apart), qualitative results through a reviewed list, unmapped values counted (ET-11); HbA1c converted to NGSP % before the 6.5 threshold (CO-05). The mapping lists still need clinical review; no mapping specification |
| Procedures | Procedure concepts and date attribution | Procedures omitted, duplicated or wrongly assigned | Reconciliation (ET-03); no mapping specification |
| Visits | Inpatient, outpatient, emergency and observation encounter definitions | Encounters misclassified or fragmented | `visit_type = "inpatient"` covers 9201 and 262 with `visit_type_reconciliation()` counting the change (CO-04); missing discharge dates counted (ET-12); no before/after reconciliation on a test database yet |
| Death | Valid death date and source precedence | Death omitted, misdated or used inconsistently in follow-up | Death loader date audit; no mapping specification |
| Observation periods | Valid start and end dates, documented source rules | Follow-up extended beyond defensible evidence of observation | `data_cutoff`, enrolment spans, extension by observations, devices and death (ET-13); no comparison of follow-up distributions |
| Missingness | Missing labs, discharge dates and death dates kept apart from negative findings and from absence of follow-up | Missing data read as normal or as no event | Date audit and undated-row drops (ET-03); missing-lab handling documented per feature only |
| Competing risks | The readmission estimand is stated: readmission among survivors, or cumulative incidence of readmission with death as a competing event | A different scientific question is answered than the one reported | `readmission_estimand` = `"survivors"` (default) or `"population"` (CO-06); estimators reference-tested (CR-04/05). The choice for the study needs statistical review |
| Standardized mean difference | Different behaviour for equal constant groups, different constant groups, zero pooled SD and non-finite values | SMD reported as 0 for completely separated groups | Zero pooled SD falls back to the whole-sample SD as `cobalt::col_w_smd()` does, in the balance table, Table 1, parity and reconciliation SMDs (PS-04) |

## Evidence key

The **Repository evidence** column names what exists today. "None" means no evidence yet. Evidence is not approval.

## 1. Statistical methods and numerical correctness

### 1.1 Survival (Kaplan-Meier)

| Requirement | Repository evidence |
| --- | --- |
| KM estimates against an independent reference | `tests/test_survival_validation.py`, `tests/testthat/test-survival-validation.R`: values from `survival::survfit`; R test also compares live when `survival` is installed |
| Greenwood standard errors and intervals (log-log, plain) | Same tests, to 1e-6 |
| Requested `alpha` sets the critical value | Same tests (80% and 90% intervals); fixed in the Milestone 1 PR (Python ignored `alpha`) |
| Median survival and survival at given times | Median = first time S ≤ 0.5; `predict_at_time()` exists. No reference test yet |
| Events and censoring at the same time | Same tests (censored subjects stay in the risk set at that time) |
| Events at time zero; negative times refused | Same tests; fixed in the Milestone 1 PR (time-0 rows were dropped) |
| Status codes validated, unsupported codes refused | Same tests; fixed in the Milestone 1 PR |
| All-censored, all-event, single-event data | All-censored and all-event tested; single-event not yet |
| Sparse events, small risk sets, survival reaching 0 | Survival reaching 0 tested; KM interval coverage simulated at n = 200 (SIM-01); sparse-event and small-sample simulation not yet |
| Numbers at risk and events correct | Same tests |
| Federated survival (`consortium_survival_meta_analysis`) | Fixed 95% intervals, no `alpha`; Cox, Fine-Gray and curves have reference tests (SV-05 to SV-08, CR-07; see KNOWN_LIMITATIONS) |

### 1.2 Competing risks

| Requirement | Repository evidence |
| --- | --- |
| Aalen-Johansen CIF against an independent implementation | Same tests, against `survfit` multi-state `pstate` |
| Primary and competing event classification, custom codes | Same tests; fixed in the Milestone 1 PR (`event_code` / `competing_code` were ignored) |
| Only primary events / only competing events / no events | Same tests; fixed in the Milestone 1 PR (competing-only data were counted as primary) |
| Simultaneous primary and competing events | Covered by the reference data (time 2) |
| Tie rule for same-day events documented | Events at the same time share one risk set; no ordering is applied (KNOWN_LIMITATIONS) |
| CIFs non-decreasing; sum ≤ 1 | Same tests (sum equals 1 − all-cause KM) |
| Cause-specific hazard vs Fine-Gray distinguished | `fine_gray_estimator()` fits the Fine-Gray model with censoring weights and equals `cmprsk::crr` (coefficient and sandwich SE) for one covariate (CR-04); single covariate only (KNOWN_LIMITATIONS) |
| CIF intervals | Aalen-Johansen SE equal to `survfit` (CR-05); log-scale intervals with 95-96% simulated coverage (SIM-01) |
| Fine-Gray group input; custom confidence level labelled | A group column must hold exactly two non-missing values (multilevel, one-level, missing and unknown columns refused; they were silently pooled before). `conf_level` carried in KM, CIF and Fine-Gray results, summary keys, print output and plots (CR-06, review 2026-12-13 F2/F3) |

### 1.3 Propensity scores and matching

| Requirement | Repository evidence |
| --- | --- |
| PS estimation, ATE/ATT/stabilised weights, SMD, matching | Scores, weights and coefficients equal `WeightIt` / `glm` (PS-01). Pre- and post-weighting SMD equal `cobalt::col_w_smd` (continuous columns, pooled SD) including a zero pooled SD, which now falls back to the whole-sample SD as cobalt does; a perfectly separated covariate reported SMD 0 before (PS-04, review 2026-12-13 F1). cobalt's default for binary columns (raw difference) is not used. AIPW (R `estimate_ate_aipw`, stratified) and `scripts/ohdsi_parity_cohortmethod.R` |
| Missing covariates, separation, poor overlap, extreme weights | Missing covariates and separation warn (PS-03); one group only, equal target and comparator ids, and `trim` outside [0, 0.5) are refused (PS-05, review 2026-12-13 F6); overlap share and largest-weight share in `weight_diagnostics()` (PS-02) |
| Weight distributions, effective sample size, trimming, estimand changes | `weight_diagnostics()` ESS equals `summary(weightit)` (PS-02); truncation counted, untruncated score kept (PS-03); estimand changes documented in KNOWN_LIMITATIONS |
| Matching with/without replacement, caliper, ratio, row-order invariance | Equals `MatchIt` nearest for 1:1 and 1:2, with and without replacement, caliper 0.2 SD; row-order free; unmatched treated counted and warned about, naming the estimand change (MT-01, MT-02, MT-03). Fixed in the M2 PR (matched in row order before) |

### 1.4 Prediction and model performance

| Requirement | Repository evidence |
| --- | --- |
| ROC-AUC against an independent reference | `tests/test_metric_reference.py`, `tests/testthat/test-metric-reference.R`: every package AUROC helper against scikit-learn, ties, any row order |
| AUPRC including ties | Same tests; `model_ablation` fixed in PR 175 (`tests/test_auprc_ties.py`) |
| Row-order invariance | Same tests |
| Weighted metrics | `model_ablation` weighted bootstrap equals repeated rows (PR 175); study report uses scikit-learn `sample_weight`; pooled `auprc_weighted` is an n-weighted mean, not exact (documented in `telemetry`) |
| Bootstrap intervals and resampling unit | Documented in KNOWN_LIMITATIONS (rows or patients in `study_report`; rows by default in `model_ablation`, patients with `cluster=`, which also keeps a patient's rows in one fold (PM-03); `compare_model_runs` requires one row per patient; single-class resamples skipped). No coverage simulation yet |
| Calibration-in-the-large, slope, Brier | `telemetry.calibration_fit` equals R `glm` (CA-01) |
| Decision curves / net benefit | Hand-calculated reference, row-order free; non-0/1 outcomes and bad probabilities refused (CA-02) |
| Empty, single-class, imbalanced outcomes; non-finite predictions | Single-class tested for `transport`; others not yet |
| Threshold selection and intended use documented | Not yet |

### 1.5 Simulation

`scripts/validation/simulate_survival.py` (seeded) checks bias, SE ratio and interval coverage for KM, CIF and Fine-Gray under the
null and a known effect; results in `validation/results/survival_simulation.md`, a 200-replicate version runs in CI (SIM-01).
Still needed: type I error and power, sparse outcomes, confounding and poor overlap for the propensity estimators, missing data and
misspecification, and bootstrap coverage.

## 2. Cohort and phenotype validity

| Requirement | Repository evidence |
| --- | --- |
| Cohort definitions run the same as the OHDSI reference | Native Circe compiler vs CirceR: 896 accepted definitions give the same people and dates on samples of real CDMs (`scripts/ohdsi_parity_circe_on_cdm.R`, `scripts/ohdsi_parity_circe_synthetic.R`) |
| Inclusion/exclusion, index date, washout, observation period | Study decisions tested (`tests/test_study_decisions.py`); `define_study_cohort` golden and oracle tests (`tests/test_define_study_cohort.py`); a reviewer-readable case table, one person per rule edge, with its test in R and Python (CO-03, `validation/fixtures/cohort_membership_cases.csv`). The Circe and SQL target cohort has its own fixture (`tests/test_target_cohort_circe.py`) |
| Features from vocabulary hierarchies, not hand lists | Project rule; Charlson from `concept_ancestor` checked against FeatureExtraction (`scripts/ohdsi_parity_charlson.R`) |
| Versioned phenotype specifications and concept sets | Concept sets in `inst/`; [`PHENOTYPE_SPECIFICATION_TEMPLATE.md`](PHENOTYPE_SPECIFICATION_TEMPLATE.md); a draft for the study cohort and outcome with the definition filled from the code and the clinical sections open (`phenotypes/readmission_study_cohort.md`) |
| Diabetes phenotype HbA1c threshold and units | Values put on the NGSP % scale before `>= 6.5`: mmol/mol (LOINC 59261-8, unit 9579) converted with the IFCC-NGSP master equation, other recorded units not used, unitless values read as % only up to 20 (CO-05, review 2026-12-13 F4); PCORnet `NI`/`UN` unit text read as no unit, `OT` as no unit only up to 20 (CO-05, C500 follow-up; `OT` needs clinical review). Was unit-blind (40 mmol/mol counted). The Circe/SQL portable diabetes definitions are still unit-blind. Rules need clinical review |
| Outcome ascertainment (readmission, death, transfers) | Documented in the study vignettes; no reviewer-approved classification rules. Estimand decided (Kyle, 2026-12-13): survivors by default, `readmission_estimand = "population"` keeps post-discharge deaths as competing events (CO-06) |
| Canonical cohort vs portable versions | `define_study_cohort()` is canonical (Kyle, 2026-12-13); the SQL / Circe differences are pinned with reasons (CO-07) |
| Clinical review of phenotypes | None. Record template: [`CLINICAL_REVIEW_RECORD_TEMPLATE.md`](CLINICAL_REVIEW_RECORD_TEMPLATE.md) |

## 3. OMOP CDM and ETL integrity

| Requirement | Repository evidence |
| --- | --- |
| Supported CDM version | CDM 5.4 DDL shipped |
| Keys and referential integrity | Key checks (`tests/test_schema_keys_numeric.py`, `test_v064b_integrity.py`) |
| Data quality | DQD official workflow (`dqd-official.yml`) and concept-level checks (`tests/test_dqd_concept_level.py`) |
| R and Python give the same results | `tests/cross_language`, `cross-language.yml`, `test_etl_parity.py`, `test_backend_parity.py` |
| Source-to-target counts, idempotence, interrupted loads | `omop_etl.etl_reconciliation` and `scripts/validation/etl_reconciliation.py` explain every target count by documented drops (ET-03); a rebuild gives the same rows (ET-04); rows of patients missing from DEMOGRAPHIC are dropped and counted (ET-05). Interrupted loads not tested |
| Vocabulary mapping review, custom mappings justified | Template only: [`VOCABULARY_MAPPING_REVIEW_TEMPLATE.md`](VOCABULARY_MAPPING_REVIEW_TEMPLATE.md). No review recorded |
| Mechanical parity kept apart from clinical mapping accuracy | Parity tests are mechanical only; no clinical mapping review |

## 4. Privacy and federated analysis

| Requirement | Repository evidence |
| --- | --- |
| OMCP threat model | [`OMCP_THREAT_MODEL.md`](OMCP_THREAT_MODEL.md): assets, actors, controls with their tests, residual risks. No independent security review |
| Minimum-cell policy | OMCP 5 for exploration; exported tables 11 |
| Direct and aliased counts, casts, text, arithmetic, CTEs, subqueries | `tests/test_omcp_cast_suppression.py` (PR 175) |
| Scalar subqueries and other aggregates as denominators; shares | `tests/test_omcp_rate_classification.py` (Milestone 1 PR) |
| HAVING probes, differencing across queries | Not prevented; documented as residual risk |
| Errors do not show protected values | Run-time errors show only their kind (PR-03); before this, `HAVING CAST(CAST(COUNT(*) AS VARCHAR) \|\| 'x' AS INTEGER) > 0` showed a suppressed count in the error |
| Pooling refuses incompatible site bundles | `check_pooling_compatibility()` and run provenance (`tests/test_run_provenance_0490.py`) |
| DataSHIELD path | dsOMOP local pilot (`scripts/dsomop/`) compares released numbers with plain SQL |

Small-cell suppression is not differential privacy and must not be described as such.

## 5. Clinical validation

None of the following exists yet. Each needs a named clinical reviewer, and the results live where governance allows (aggregate
summaries in the repository, patient-level adjudication at the site).

- A clinical owner and a written specification for each phenotype and outcome intended for clinical use.
- Independent review of inclusion and exclusion criteria, concept sets, index events, outcomes, windows and washout, with
  disagreements and their resolution recorded.
- A reference standard (chart review or equivalent) with sampling of algorithm-positive and algorithm-negative patients,
  independent adjudicators and agreement measured.
- Sensitivity and PPV with confidence intervals (specificity and NPV when the sampling supports them), by subgroup and over time,
  with performance criteria agreed with clinicians before results are seen.

## 6. Reproducibility and software quality

| Requirement | Repository evidence |
| --- | --- |
| Coverage thresholds | CI fails below 88% (Python) and 82% (R) overall, just under main (about 90% and 84% on 2026-12-12), and below a per-module floor for 9 critical Python modules (survival, propensity, metrics, telemetry, OMCP, disclosure, federated survival, cohort, ETL reconciliation; `scripts/validation/check_critical_coverage.py`, floors 80-95%). Goal 90% on each; R per-file floors not yet set |
| Mutation testing | `scripts/validation/mutation_test.py` (seeded, run by hand before a release); results in `validation/results/mutation_testing.md`: metrics 99%, OMCP 92%, survival 71%, propensity 64% of sampled mutants killed, survivors listed with notes. Not run in CI |
| Required CI checks | CI on every PR; branch rulesets proposed |
| OS and architectures | CI on Linux; arm64 image build (`dgx-build.yml`); Windows by hand only |
| Pinned dependencies, versions recorded | `constraints/`, `renv.lock`, run manifests record package, DuckDB, CDM and vocabulary versions |
| Examples run in CI | `vignette-code.yml` |
| Public API stable | API freeze snapshot (`tests/test_api_freeze.py`) |
| Known limitations published | [`KNOWN_LIMITATIONS.md`](KNOWN_LIMITATIONS.md) |
| Versioned validation report | None yet |

## 7. Sign-off artifacts

Present: this checklist, [`TEST_REGISTER.md`](TEST_REGISTER.md), [`KNOWN_LIMITATIONS.md`](KNOWN_LIMITATIONS.md), the survival
simulation script and its results.

Also present: [`LIVE_TESTING_ACCEPTANCE.md`](LIVE_TESTING_ACCEPTANCE.md), the to-do list for external acceptance on real data
(LT-01..LT-11, pre-registered expectations for 0.50.0 live testing, each with the evidence that closes it and its surprise
condition). None is closed.

Also present: the phenotype specification and clinical review record templates, a draft specification of the study cohort,
the vocabulary mapping review template, and the per-domain mapping specification template.

Still to write: `VALIDATION_PLAN.md`, `STATISTICAL_VALIDATION_REPORT.md`, `CLINICAL_VALIDATION_REPORT.md`,
specifications of the other shipped phenotypes, one mapping specification per clinical domain (`validation/mappings/`),
propensity simulations, ETL reconciliation reports, before/after cohort reconciliations, and
clinical review and adjudication records (kept where governance requires).

## 8. Approval criteria

**Statistical approval.** Critical statistical defects resolved or formally accepted; independent reference comparisons and
simulations reviewed; intervals validated; assumptions and estimands documented; independent statistician's approval recorded.

**Clinical approval.** Intended use documented; phenotype and outcome definitions reviewed and approved; reference-standard
validation done where required; performance criteria met or limitations accepted; independent clinical reviewer's approval recorded.

**Release approval.** Both approvals available; required CI passed; known limitations published; evidence tied to a release and
source revision; no open critical or high finding without a recorded disposition.

## Next work, in reviewable pieces

Each item is meant to be one pull request.

- ~~**M2a**~~ (implemented, PS-01..03) Propensity scores against an independent package (WeightIt / MatchIt or `CohortMethod`), with weight distributions,
  effective sample size and extreme-overlap tests.
- ~~**M2b**~~ (implemented, MT-01/02) Matching: with and without replacement, caliper, ratio, row-order invariance.
- ~~**M2c**~~ (implemented, CR-04/05, SIM-01) Survival and competing-risk simulations (coverage of KM and CIF intervals); replace the CIF variance with the
  Aalen-Johansen (delta-method) variance; compare `fine_gray_estimator()` with `cmprsk::crr` or rename it.
- ~~**M2d**~~ (implemented, CA-01/02; bootstrap units in KNOWN_LIMITATIONS) Calibration, Brier and decision-curve reference tests; document bootstrap units.
- ~~**M3a**~~ (implemented, CO-03) Expected-membership fixtures for each shipped cohort (index date, washout, repeated events, overlapping episodes).
- ~~**M3b**~~ (implemented, ET-03/04; mapping review is a template) ETL reconciliation report (source-to-target counts, idempotence) and a vocabulary-mapping review template.
- ~~**M4**~~ (templates and one draft specification; the review itself needs a named clinical reviewer) Phenotype specification template and clinical review record template (needs a named clinical reviewer; no records invented).
- ~~**M5a**~~ (implemented for Python; R per-file floors and required checks still open) Critical-module coverage targets and required checks (overall floors are in place); ~~**M5b**~~ (implemented: script and first results) mutation testing on survival, metrics and OMCP.
- ~~**Security**~~ (implemented, PR-03) `validation/OMCP_THREAT_MODEL.md` and a test that error messages carry no protected values.

Next, from the proposed review standard (2026-12-13), in this order:

- ~~**D1**~~ (done in PR 185: ET-10, ET-11) Drug exposure end dates, drug-era gap days, exact UCUM matching.
- **D2** One mapping specification per clinical domain (`validation/mappings/`), starting with drug exposure, laboratory results and visits.
- ~~**D3**~~ (implemented, CO-06; the study's choice still needs statistical review) State the readmission estimand.
- ~~**D4**~~ (implemented, PS-04) Standardized mean difference with zero pooled SD, one rule in R and Python.
- **D5** Exposure and observation-period validation with before/after follow-up distributions (gate 2).
- **D6** A versioned validation report: cohort reconciliation, mapping decisions, test evidence, open limitations, reviewer approvals.

From live testing of 0.50.0 ([`LIVE_TESTING_ACCEPTANCE.md`](LIVE_TESTING_ACCEPTANCE.md)); the C500 rerun covers parts of LT-03,
LT-04 and LT-11 only, and not LT-01; C502 covers LT-01 (equivalent counts), LT-04b and LT-06. Items without a script have a record
template in [`live_testing/`](live_testing/README.md):

- **LT-01** Package PCORnet ETL drop-and-count audit on real site extracts.
- **LT-02** Vocabulary stamping and the pooling stop across sister sites.
- **LT-04b** Canonical cohort vs Circe/SQL diabetes definitions on the same site data.
- **LT-05** Charlson hierarchy vs Quan ICD lists on real data, by category.
- **LT-06** DQD, including the concept-level checks, on each site database.
- **LT-07** Clinical review of the phenotypes used in live testing (Milestone 4).
- **LT-08** Drug eras vs the OHDSI era scripts on the same exposures (`gap_days` 11 vs 12).
- **LT-09** Site-scale ETL runtime, memory, file size and operational friction.
- **LT-10** OMCP and `read_only_query` on real exploratory sessions.
- **LT-11** Keep the [live-found defect log](live_testing/LT-11_defect_log.md) from the first live run on (owner: Kyle, to confirm;
  deadline set by the owner).

Follow-ups with an owner, date and closure criterion: [`FOLLOW_UPS.md`](FOLLOW_UPS.md).
