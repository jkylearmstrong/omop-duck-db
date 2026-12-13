# Validation test register

**Status: Proposed (skeleton).** One row per validation test: what it checks, against what reference, and which checklist item it
supports. Add or update a row in every pull request that changes statistical, cohort, privacy or ETL code (see
[the checklist](STATISTICAL_CLINICAL_VALIDATION_CHECKLIST.md#how-this-is-maintained)).

Reference types: **Independent** (another implementation or package), **Analytical** (hand calculation), **Property** (an invariant
such as row-order invariance), **Adversarial** (an attempt to get around a control), **Regression** (a past defect).

| ID | Checklist item | Test (Python / R) | Reference | Type | Added in |
| --- | --- | --- | --- | --- | --- |
| SV-01 | 1.1 KM, Greenwood, log-log intervals | `tests/test_survival_validation.py::test_km_matches_survfit_with_time_zero_and_ties` / `tests/testthat/test-survival-validation.R` | `survival::survfit` | Independent | Milestone 1 PR |
| SV-02 | 1.1 `alpha` sets the critical value | `test_alpha_sets_the_critical_value`, `test_alpha_out_of_range_is_refused` | `survfit(conf.int = 0.8)` | Independent, Regression | Milestone 1 PR |
| SV-03 | 1.1 time zero, tied censoring, input checks | `test_censoring_tied_with_events_stays_in_the_risk_set`, `test_bad_inputs_are_refused_not_dropped` | `survfit` | Independent, Regression | Milestone 1 PR |
| SV-04 | 1.1 all events, no events | `test_all_events_reach_zero_survival`, `test_no_events_gives_zero_incidence` | Analytical | Analytical | Milestone 1 PR |
| CR-01 | 1.2 Aalen-Johansen CIF; CIFs non-decreasing, sum = 1 − KM | `test_cif_matches_aalen_johansen` | `survfit` multi-state | Independent, Property | Milestone 1 PR |
| CR-02 | 1.2 one event type absent | `test_only_competing_events_are_not_counted_as_primary`, `test_only_primary_events_give_one_minus_km` | Analytical | Regression | Milestone 1 PR |
| CR-03 | 1.2 custom event codes | `test_custom_event_codes_are_honoured` | `survfit` | Regression | Milestone 1 PR |
| CR-04 | 1.2 Fine-Gray coefficient and sandwich SE | `test_fine_gray_matches_cmprsk_crr` / `test-survival-validation.R` (live when `cmprsk` is installed) | `cmprsk::crr` | Independent | M2 PR (M2c) |
| CR-05 | 1.2 CIF standard errors and log intervals | `test_cif_standard_errors_and_intervals_match_survfit` / R live comparison | `survfit` multi-state `std.err` | Independent | M2 PR (M2c) |
| CR-06 | 1.2 Fine-Gray group must be two non-missing values; custom `alpha` labelled in summaries, print and plots | `tests/test_survival_group_and_conf_level.py` / `tests/testthat/test-survival-group-and-conf-level.R` | Analytical | Regression | Review 2026-12-13 (F2, F3) |
| SIM-01 | 1.5 KM, CIF, Fine-Gray coverage, bias, SE ratio | `tests/test_survival_simulation.py` (200 reps); full run `scripts/validation/simulate_survival.py` → `validation/results/survival_simulation.md` | Known truth | Simulation | M2 PR (M2c) |
| PS-01 | 1.3 PS, ATE/ATT/stabilized weights, coefficients | `tests/test_propensity_reference.py::test_propensity_model_matches_glm_and_weightit` / `test-propensity-reference.R` (live when `WeightIt` is installed) | `WeightIt`, `glm` | Independent | M2 PR (M2a) |
| PS-02 | 1.3 effective sample size, weight shares, overlap | `test_effective_sample_size_matches_weightit`, `test_overlap_share_outside_other_range` | `summary(weightit)`, Analytical | Independent, Analytical | M2 PR (M2a) |
| PS-03 | 1.3 truncation counted; missing covariates and separation warn | `test_truncation_is_counted_and_untruncated_scores_kept`, `test_missing_covariates_warn_and_name_the_column`, `test_separation_warns` | — | Regression | M2 PR (M2a) |
| PS-04 | 1.3 SMD with zero pooled SD (separated and constant covariates), pre and post weighting; reconciliation SMD | `tests/test_propensity_input_validation.py` / `tests/testthat/test-propensity-input-validation.R` (live when `cobalt` is installed) | `cobalt::col_w_smd` 5.1.0 | Independent, Regression | Review 2026-12-13 (F1) |
| PS-05 | 1.3 one group, equal ids, `trim` < 0 or ≥ 0.5 refused; boundaries accepted | Same files | Analytical | Regression | Review 2026-12-13 (F6) |
| MT-01 | 1.3 matching 1:1, 1:2, with and without replacement, caliper | `test_matching_weights_match_matchit` / R live comparison | `MatchIt` nearest | Independent | M2 PR (M2b) |
| MT-02 | 1.3 matching does not depend on row order; unmatched treated counted | `test_matching_does_not_depend_on_row_order`, `test_unmatched_treated_are_reported` | — | Property, Regression | M2 PR (M2b) |
| MT-03 | 1.3 unmatched treated give a warning naming the estimand change | `tests/test_cluster_bootstrap_and_matching_warning.py` / `tests/testthat/test-cluster-bootstrap-and-matching-warning.R` | — | Regression | Review 2026-12-13 (item 4) |
| CA-01 | 1.4 calibration slope, intercept, SEs, CITL, Brier | `tests/test_calibration_reference.py` / `tests/testthat/test-calibration-reference.R` | R `glm` | Independent | M2 PR (M2d) |
| CA-02 | 1.4 decision curve net benefit; invalid inputs refused | Same files | Analytical | Analytical, Regression | M2 PR (M2d) |
| PM-01 | 1.4 AUROC and AUPRC helpers, ties, row order | `tests/test_metric_reference.py` / `tests/testthat/test-metric-reference.R` | scikit-learn | Independent, Property | Milestone 1 PR |
| PM-02 | 1.4 `model_ablation` AUPRC ties, weighted bootstrap | `tests/test_auprc_ties.py` / `tests/testthat/test-auprc-ties.R` | scikit-learn, repeated rows | Independent, Regression | PR 175 |
| PM-03 | 1.4 `model_ablation` patient cluster bootstrap and folds (`cluster=`); default unchanged | Same files | Property (repeated rows widen the interval) | Property, Regression | Review 2026-12-13 (item 4) |
| PR-01 | 4 counts as text, arithmetic, casts, CTEs | `tests/test_omcp_cast_suppression.py` | — | Adversarial | PR 175 |
| PR-02 | 4 shares, scalar-subquery and aggregate denominators | `tests/test_omcp_rate_classification.py` | — | Adversarial, Regression | Milestone 1 PR |
| PR-03 | 4 error messages do not quote values or suppressed counts | `tests/test_omcp_error_messages.py` | — | Adversarial, Regression | M5 PR (security) |
| PR-05 | 4 OMCP access: stdio by default, HTTP on loopback unless `allow_remote` with a token, bearer token compared in constant time and never shown, short tokens refused | `tests/test_omcp_access.py` | — | Adversarial, Regression | Technical acceptance 0.50.0 (C-3) |
| MU-01 | 6 mutation testing of survival, metrics, OMCP, propensity | `scripts/validation/mutation_test.py` → `validation/results/mutation_testing.md`; gap tests `tests/test_model_ablation_reference.py`, `tests/test_omcp_set_operations.py` | Mutants | Mutation | M5 PR (M5b) |
| CV-01 | 6 critical-module coverage floors | `scripts/validation/check_critical_coverage.py` (CI step) | Coverage data | Governance | M5 PR (M5a) |
| CO-01 | 2 Circe compiler vs CirceR | `scripts/ohdsi_parity_circe_on_cdm.R`, `scripts/ohdsi_parity_circe_synthetic.R` | CirceR | Independent | 0.49.0 |
| CO-02 | 2 Charlson from the vocabulary | `scripts/ohdsi_parity_charlson.R` | FeatureExtraction | Independent | 0.49.0 |
| CO-03 | 2 expected membership: index stay, age, length of stay, wash-in, in-hospital death, follow-up, outcome window edges, repeated and overlapping stays | `tests/test_cohort_membership_cases.py` / `tests/testthat/test-cohort-membership-cases.R`, cases in `validation/fixtures/cohort_membership_cases.csv` | Documented rules | Analytical | M3 PR (M3a) |
| CO-05 | 2 diabetes phenotype HbA1c on the NGSP % scale: % and mmol/mol equivalents agree, unconvertible units unused, unitless range | `tests/test_hba1c_units.py` / `tests/testthat/test-hba1c-units.R` | IFCC-NGSP master equation | Analytical, Regression | Review 2026-12-13 (F4) |
| CO-06 | 2 readmission estimand: survivors default unchanged; population keeps deaths in the window as competing events | `tests/test_readmission_estimand.py` / `tests/testthat/test-readmission-estimand.R` | Documented rules | Analytical | Review 2026-12-13 (F5) |
| CO-07 | 2 canonical `define_study_cohort` vs portable SQL and Circe: every membership and index-date difference pinned with its reason | `tests/test_canonical_vs_portable_cohort.py` | Reviewer case file | Analytical, Regression | Review 2026-12-13 (F7) |
| CO-08 | 2 live-testing comparison of the canonical cohort with the portable SQL / Circe target and diabetes definitions (LT-04b): each relaxation step attributes exactly the documented case differences; HbA1c raw-only entries attributed to F4; database unchanged | `tests/test_live_testing_scripts.py::test_cohort_path_comparison_attributes_the_documented_differences`; script `scripts/validation/cohort_path_comparison.py` | Reviewer case file (CO-07) | Analytical, Regression | C502 prep (PR 190 stack) |
| ET-03 | 3 source-to-target counts explained (duplicate, missing id, unknown patient, undated) | `tests/test_etl_reconciliation.py` | Analytical | Analytical, Regression | M3 PR (M3b) |
| ET-05 | 3 rows of patients missing from DEMOGRAPHIC are dropped and counted (R and Python) | `test_orphan_rows_are_dropped_and_reported`; `test-etl-pcornet.R` | Analytical | Regression | PR 181 |
| ET-04 | 3 rebuild from the same source gives the same rows | `test_two_builds_from_the_same_source_hold_the_same_rows` | Previous build | Property | M3 PR (M3b) |
| ET-01 | 3 R/Python ETL parity | `tests/test_etl_parity.py`, `tests/cross_language/` | Other language | Cross-language | — |
| ET-02 | 3 keys and data quality | `tests/test_schema_keys_numeric.py`, `tests/test_dqd_concept_level.py` | OHDSI DQD | Independent | — |
| FD-01 | 4 pooling refuses incompatible bundles | `tests/test_run_provenance_0490.py` | — | Regression | 0.49.0 |
| ET-07 | 3 a second full ETL run refuses without `overwrite`; `overwrite` empties every table the ETL fills | `tests/test_review_2026_12_13.py::test_second_full_run_refuses_without_overwrite`, `test_overwrite_empties_device_payer_and_cost_too` / `tests/testthat/test-review-2026-12-13.R` | README contract | Regression | review 2026-12-13 |
| ET-08 | 3 `site_id` must be a whole number before it reaches SQL text | `test_site_suffix_refuses_anything_else`, `test_etl_refuses_a_quoted_site_id_before_writing` / R | — | Adversarial | review 2026-12-13 |
| ET-09 | 3 duplicated source ids keep the same row whatever the input order | `test_duplicate_facility_row_choice_is_order_independent`, `test_source_dedup_has_a_tiebreak_everywhere` / R | — | Property | review 2026-12-13 |
| ET-06 | 3 a partial vocabulary load warns | `test_partial_vocabulary_load_warns` / R | — | Regression | review 2026-12-13 |
| PR-04 | 4 Laplace noise: Laplace(0, b) by Kolmogorov-Smirnov and moments, drawn once, inputs checked | `test_laplace_draw_follows_the_laplace_cdf`, `test_laplace_noise_has_laplace_moments`, `test_laplace_noise_is_drawn_once_and_seedable` / R | Analytical (Laplace CDF; E\|X\| = b, Var = 2b², tail 5%) | Analytical, Regression | review 2026-12-13 |

| ET-10 | 3 drug eras per RxNorm ingredient: inclusive dates, `gap_days` = uncovered calendar days (adjacent, overlapping, same-day, separated, several gaps, 30-day window), missing end = start + days_supply - 1; dispensing ends on its last day of supply | `test_drug_era_counts_uncovered_calendar_days`, `test_drug_era_missing_end_uses_days_supply_inclusively`, `test_dispensing_end_date_is_the_last_day_of_supply` / R | OHDSI THEMIS, Analytical | Analytical, Regression | PR 185 |
| ET-11 | 3 lab units: exact UCUM code, then the reviewed spellings only (G/g, S/s kept apart); qualitative results through the reviewed list; unmapped values counted | `test_lab_units_and_qualitative_results_get_concepts`, `test_unmapped_lab_units_and_results_are_counted`, `test_lab_spelling_tables_never_fold_case_sensitive_units` / R; tables in `inst/extdata/lab_mappings/` | UCUM (case-sensitive), reviewed tables | Regression, Adversarial | PR 185 |
| ET-12 | 3 inpatient stays with no or an unparseable discharge date counted; orphan, unadmitted and duplicate encounters counted as the loader keeps them | `test_missing_discharge_dates_are_counted_and_printed`, `test_unparseable_discharge_date_counts_as_missing`, `test_discharge_audit_ignores_orphans_and_unadmitted_rows`, `test_discharge_audit_counts_a_duplicated_encounter_as_the_loader_keeps_it` / R | Loaded rows | Regression | PR 185 |
| ET-13 | 3 observation periods include observations, devices and death; `legacy` keeps the old five domains | `test_observation_period_reaches_death_and_devices_unless_legacy` / R | Analytical | Regression | PR 185 |
| ET-14 | 3 federated views align columns by name across sites, NULL plus a warning where a site lacks one | `test_federated_views_align_columns_across_sites` | — | Regression | PR 185 |
| ET-15 | 3 live-testing audit of a database from another builder (LT-01): orphan source rows, inpatient stays with no discharge date, enrolment rows left out or clipped, orphan database rows, counted read-only with the package ETL's rules; pooled output has no per-site count | `test_site_etl_audit_counts_what_the_package_etl_would_drop`, `test_site_etl_audit_pool_prints_no_per_site_count`; script `scripts/validation/site_etl_audit.py` | Planted rows | Analytical | C502 prep (PR 190 stack) |
| ET-16 | 3 live-testing DQD on a site database (LT-06): full catalog and concept-level checks read-only, pooled by check name and number of sites with a class | `test_site_dqd_runs_read_only_and_pools_by_check_name`; script `scripts/validation/site_dqd.py` | Planted orphan row | Regression | C502 prep (PR 190 stack) |
| CO-04 | 2 `visit_type = "inpatient"` covers 9201 and 262 (`inpatient_only` = 9201); `visit_type_reconciliation()` counts the change | `test_visit_types_inpatient_emergency_outpatient_custom_and_any`, `test_visit_type_reconciliation_counts_the_262_stays` / R | Analytical | Regression | PR 185 |

The *Added in* column is blank (—) for tests that predate this register. IDs are never reused: a new row takes the next free
number of its prefix.
