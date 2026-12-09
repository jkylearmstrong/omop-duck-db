-- Planted fixture for the DQD concept-level checks (plausibleGender, plausibleGenderUseDescendants, plausibleUnitConceptIds).
-- Loaded into an empty CDM 5.4 DuckDB (build_schema) by tests/test_dqd_concept_level.py, tests/testthat/test-dqd-concept-level.R
-- and .github/scripts/dqd_official_concept_level.R, which runs the official DataQualityDashboard 2.9.1 on it to produce the
-- golden counts. Synthetic people only. Concept ids 90000001 / 90000002 are made-up descendants.
--
-- people: 1 male, 2 female, 3 gender unknown (0), 4 female; person 99 has rows but no person row
INSERT INTO cdm_source (cdm_source_name, cdm_source_abbreviation, cdm_holder, source_release_date, cdm_release_date, cdm_version,
                        cdm_version_concept_id, vocabulary_version)
VALUES ('dqd concept-level fixture', 'dqdcl', 'omop-duck-db tests', DATE '2024-01-01', DATE '2024-01-01', '5.4', 756265, 'v5.0 fixture');
INSERT INTO person (person_id, gender_concept_id, year_of_birth, race_concept_id, ethnicity_concept_id) VALUES
  (1, 8507, 1970, 0, 0), (2, 8532, 1970, 0, 0), (3, 0, 1970, 0, 0), (4, 8532, 1970, 0, 0);
INSERT INTO concept_ancestor (ancestor_concept_id, descendant_concept_id, min_levels_of_separation, max_levels_of_separation) VALUES
  (4090861, 4090861, 0, 0), (4025213, 4025213, 0, 0), (4090861, 90000001, 1, 1), (4025213, 90000001, 1, 1),
  (4041261, 4041261, 0, 0), (4041261, 90000002, 1, 1);
INSERT INTO condition_occurrence (condition_occurrence_id, person_id, condition_concept_id, condition_start_date, condition_type_concept_id) VALUES
  -- 26662 Testicular hypofunction (Male): ok, female, unknown gender, no person row -> 2 of 4
  (1, 1, 26662, DATE '2020-01-01', 32817), (2, 2, 26662, DATE '2020-01-01', 32817),
  (3, 3, 26662, DATE '2020-01-01', 32817), (4, 99, 26662, DATE '2020-01-01', 32817),
  -- 192367 Dysplasia of cervix (Female): two plausible rows -> 0 of 2
  (5, 2, 192367, DATE '2020-01-01', 32817), (6, 4, 192367, DATE '2020-01-01', 32817),
  -- descendants of {4090861, 4025213} (Male): 90000001 sits under both, so its row counts twice -> 2 of 3
  (7, 2, 90000001, DATE '2020-01-01', 32817), (8, 1, 4090861, DATE '2020-01-01', 32817);
INSERT INTO procedure_occurrence (procedure_occurrence_id, person_id, procedure_concept_id, procedure_date, procedure_type_concept_id) VALUES
  -- 2003947 prostate biopsy (Male): plausible -> 0 of 1
  (1, 1, 2003947, DATE '2020-01-01', 32817),
  -- descendants of 4041261 Procedure on female genital system (Female): one male row -> 1 of 2
  (2, 1, 90000002, DATE '2020-01-01', 32817), (3, 2, 90000002, DATE '2020-01-01', 32817);
INSERT INTO measurement (measurement_id, person_id, measurement_concept_id, measurement_date, measurement_type_concept_id, value_as_number, unit_concept_id) VALUES
  -- 3004249 Systolic blood pressure (unit 8876): ok, ok, 0 (left out), NULL (denominator only), 8582 (implausible) -> 1 of 4
  (1, 1, 3004249, DATE '2020-01-01', 32817, 120, 8876), (2, 2, 3004249, DATE '2020-01-01', 32817, 118, 8876),
  (3, 1, 3004249, DATE '2020-01-02', 32817, 121, 0), (4, 1, 3004249, DATE '2020-01-03', 32817, 119, NULL),
  (5, 2, 3004249, DATE '2020-01-04', 32817, 122, 8582),
  -- 43055141 Pain severity 0-10 (DQD -1: no unit is the only plausible unit): 0 (left out), 8554 (implausible), NULL -> 1 of 2
  (6, 1, 43055141, DATE '2020-01-01', 32817, 3, 0), (7, 1, 43055141, DATE '2020-01-02', 32817, 4, 8554),
  (8, 1, 43055141, DATE '2020-01-03', 32817, 5, NULL),
  -- 3004410 Hemoglobin A1c (8554 among the plausible units) -> 0 of 1
  (9, 2, 3004410, DATE '2020-01-01', 32817, 6.1, 8554);
