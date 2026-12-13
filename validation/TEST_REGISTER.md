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
| CR-04 | 1.2 Fine-Gray R/Python agreement | `test-survival-validation.R` "Fine-Gray matches the Python estimator" | Python estimator | Cross-language | Milestone 1 PR |
| PM-01 | 1.4 AUROC and AUPRC helpers, ties, row order | `tests/test_metric_reference.py` / `tests/testthat/test-metric-reference.R` | scikit-learn | Independent, Property | Milestone 1 PR |
| PM-02 | 1.4 `model_ablation` AUPRC ties, weighted bootstrap | `tests/test_auprc_ties.py` / `tests/testthat/test-auprc-ties.R` | scikit-learn, repeated rows | Independent, Regression | PR 175 |
| PR-01 | 4 counts as text, arithmetic, casts, CTEs | `tests/test_omcp_cast_suppression.py` | — | Adversarial | PR 175 |
| PR-02 | 4 shares, scalar-subquery and aggregate denominators | `tests/test_omcp_rate_classification.py` | — | Adversarial, Regression | Milestone 1 PR |
| CO-01 | 2 Circe compiler vs CirceR | `scripts/ohdsi_parity_circe_on_cdm.R`, `scripts/ohdsi_parity_circe_synthetic.R` | CirceR | Independent | 0.49.0 |
| CO-02 | 2 Charlson from the vocabulary | `scripts/ohdsi_parity_charlson.R` | FeatureExtraction | Independent | 0.49.0 |
| ET-01 | 3 R/Python ETL parity | `tests/test_etl_parity.py`, `tests/cross_language/` | Other language | Cross-language | — |
| ET-02 | 3 keys and data quality | `tests/test_schema_keys_numeric.py`, `tests/test_dqd_concept_level.py` | OHDSI DQD | Independent | — |
| FD-01 | 4 pooling refuses incompatible bundles | `tests/test_run_provenance_0490.py` | — | Regression | 0.49.0 |
| ET-03 | 3 a second full ETL run refuses without `overwrite`; `overwrite` empties every table the ETL fills | `tests/test_review_2026_12_13.py::test_second_full_run_refuses_without_overwrite`, `test_overwrite_empties_device_payer_and_cost_too` / `tests/testthat/test-review-2026-12-13.R` | README contract | Regression | review 2026-12-13 |
| ET-04 | 3 `site_id` must be a whole number before it reaches SQL text | `test_site_suffix_refuses_anything_else`, `test_etl_refuses_a_quoted_site_id_before_writing` / R | — | Adversarial | review 2026-12-13 |
| ET-05 | 3 duplicated source ids keep the same row whatever the input order | `test_duplicate_facility_row_choice_is_order_independent`, `test_source_dedup_has_a_tiebreak_everywhere` / R | — | Property | review 2026-12-13 |
| ET-06 | 3 a partial vocabulary load warns | `test_partial_vocabulary_load_warns` / R | — | Regression | review 2026-12-13 |
| PR-03 | 4 Laplace noise: moments of Laplace(0, b), drawn once, inputs checked | `test_laplace_noise_has_laplace_moments`, `test_laplace_noise_is_drawn_once_and_seedable` / R | Analytical (E\|X\| = b, Var = 2b², tail 5%) | Analytical, Regression | review 2026-12-13 |

To do: fill the *Added in* column for older tests, and add rows as Milestones 2 to 5 land.
