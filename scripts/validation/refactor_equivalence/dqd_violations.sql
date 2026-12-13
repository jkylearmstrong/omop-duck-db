-- a small CDM that violates every check run_dqd makes (run after build_schema)
INSERT INTO person (person_id, gender_concept_id, year_of_birth, month_of_birth, day_of_birth, race_concept_id, ethnicity_concept_id) VALUES
 (1, 8507, 1980, 5, 2, 0, 0), (2, 8532, 1700, NULL, NULL, 0, 0), (2, 8532, 1990, 1, 1, 0, 0), (3, 8507, 2999, 1, 1, 0, 0), (4, 8532, 2000, 6, 15, 0, 0);
INSERT INTO observation_period VALUES
 (1, 1, DATE '1840-12-31', DATE '2020-01-01', 32817), (2, 2, DATE '2010-01-01', DATE '2099-12-31', 32817),
 (2, 4, DATE '2015-01-01', DATE '2014-01-01', 32817), (4, 99, DATE '2001-01-01', DATE '2002-01-01', 32817);
INSERT INTO visit_occurrence (visit_occurrence_id, person_id, visit_concept_id, visit_start_date, visit_end_date, visit_type_concept_id) VALUES
 (10, 1, 9201, DATE '2019-01-01', DATE '2019-01-05', 32817), (10, 2, 9201, DATE '2019-02-01', DATE '2019-01-30', 32817),
 (11, 4, 9201, DATE '1999-01-01', DATE '1999-01-02', 32817), (12, 77, 9201, DATE '1940-01-01', DATE '1940-01-02', 32817),
 (13, 3, 262, DATE '2030-01-01', DATE '2030-01-02', 32817);
INSERT INTO condition_occurrence (condition_occurrence_id, person_id, condition_concept_id, condition_start_date, condition_end_date, condition_type_concept_id, visit_occurrence_id) VALUES
 (100, 1, 201826, DATE '2019-01-02', DATE '2019-01-01', 32817, 11), (100, 4, 45, DATE '1999-01-01', NULL, 32817, 11),
 (101, 4, 0, DATE '2000-01-01', NULL, 32817, NULL), (102, 88, 201826, DATE '2019-01-02', NULL, 32817, NULL);
INSERT INTO drug_exposure (drug_exposure_id, person_id, drug_concept_id, drug_exposure_start_date, drug_exposure_end_date, drug_type_concept_id, visit_occurrence_id) VALUES
 (200, 1, 1503297, DATE '2019-01-02', DATE '2019-01-01', 32817, 10), (201, 4, 999, DATE '1990-01-01', DATE '1990-02-01', 32817, 11);
INSERT INTO procedure_occurrence (procedure_occurrence_id, person_id, procedure_concept_id, procedure_date, procedure_type_concept_id) VALUES
 (300, 1, 4, DATE '2019-01-02', 32817), (300, 5, 4, DATE '1930-01-01', 32817);
INSERT INTO measurement (measurement_id, person_id, measurement_concept_id, measurement_date, measurement_type_concept_id, visit_occurrence_id) VALUES
 (400, 1, 3004410, DATE '2019-01-02', 32817, 10), (401, 4, 3004410, DATE '1980-01-01', 32817, 10), (402, 4, 77777, DATE '2100-01-01', 32817, NULL);
INSERT INTO observation (observation_id, person_id, observation_concept_id, observation_date, observation_type_concept_id, visit_occurrence_id) VALUES
 (500, 4, 0, DATE '2019-01-01', 32817, 10);
INSERT INTO death (person_id, death_date, death_type_concept_id) VALUES (1, DATE '1900-01-01', 32817);
INSERT INTO concept (concept_id, concept_name, domain_id, vocabulary_id, concept_class_id, standard_concept, concept_code, valid_start_date, valid_end_date) VALUES
 (201826, 'Type 2 diabetes mellitus', 'Condition', 'SNOMED', 'Clinical Finding', 'S', '44054006', DATE '1970-01-01', DATE '2099-12-31'),
 (45, 'Something', 'Condition', 'ICD10CM', 'ICD10 code', NULL, 'E11', DATE '1970-01-01', DATE '2099-12-31'),
 (1503297, 'metformin', 'Drug', 'RxNorm', 'Ingredient', 'S', '6809', DATE '1970-01-01', DATE '2099-12-31'),
 (3004410, 'HbA1c', 'Measurement', 'LOINC', 'Lab Test', 'S', '4548-4', DATE '1970-01-01', DATE '2099-12-31'),
 (4, 'Procedure x', 'Procedure', 'CPT4', 'CPT4', 'C', 'x', DATE '1970-01-01', DATE '2099-12-31');
INSERT INTO cdm_source (cdm_source_name, cdm_source_abbreviation, cdm_holder, source_release_date, cdm_release_date, cdm_version, vocabulary_version, cdm_version_concept_id) VALUES
 ('bad', 'bad', 'x', DATE '2020-01-01', DATE '2020-01-01', '5.4', 'v5', 756265);
