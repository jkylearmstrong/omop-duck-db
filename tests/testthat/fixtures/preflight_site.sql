-- One made-up site for the preflight tests (Python and R): 400 people, one inpatient stay each.
CREATE TABLE person AS SELECT i AS person_id FROM range(1, 401) t(i);
CREATE TABLE visit_occurrence AS SELECT i AS visit_occurrence_id, i AS person_id, 9201 AS visit_concept_id, DATE '2018-01-01' + CAST(i * 2 AS INTEGER) AS visit_start_date,
       CASE WHEN i % 50 = 0 THEN 0 ELSE 8536 END AS discharged_to_concept_id, CASE WHEN i % 50 = 0 THEN NULL ELSE 'HO' END AS discharged_to_source_value FROM range(1, 401) t(i);
CREATE TABLE observation_period AS SELECT i AS person_id, DATE '2017-01-01' AS observation_period_start_date, DATE '2021-01-01' + CAST(i % 200 AS INTEGER) AS observation_period_end_date FROM range(1, 401) t(i);
CREATE TABLE condition_occurrence AS SELECT i AS person_id, 4000000 AS condition_concept_id, CASE WHEN i <= 100 THEN 'E11.9' ELSE 'I10' END AS condition_source_value,
       DATE '2018-01-01' + CAST(i * 2 AS INTEGER) AS condition_start_date FROM range(1, 401) t(i);
CREATE TABLE drug_exposure AS SELECT i AS person_id, CASE WHEN i % 8 = 0 THEN 0 ELSE 1503297 END AS drug_concept_id, 32838 AS drug_type_concept_id,
       CASE WHEN i <= 60 THEN 'Metformin 500 mg' ELSE 'aspirin' END AS drug_source_value, DATE '2018-01-01' + CAST(i * 2 AS INTEGER) AS drug_exposure_start_date FROM range(1, 401) t(i);
CREATE TABLE measurement AS SELECT i AS person_id, 3004410 AS measurement_concept_id, '4548-4' AS measurement_source_value, CASE WHEN i <= 40 THEN 7.5 ELSE 5.5 END AS value_as_number,
       8554 AS unit_concept_id, '%' AS unit_source_value, DATE '2018-01-01' + CAST(i * 2 AS INTEGER) AS measurement_date FROM range(1, 401) t(i);
CREATE TABLE procedure_occurrence AS SELECT i AS person_id, CASE WHEN i % 5 = 0 THEN 0 ELSE 2000000 END AS procedure_concept_id, CASE WHEN i % 5 = 0 THEN 'LOC1' ELSE '99213' END AS procedure_source_value,
       DATE '2018-01-01' + CAST(i * 2 AS INTEGER) AS procedure_date FROM range(1, 401) t(i);
CREATE TABLE concept AS SELECT 201820 AS concept_id, 'SNOMED' AS vocabulary_id, '73211009' AS concept_code;
CREATE TABLE concept_ancestor AS SELECT 201820 AS ancestor_concept_id, 201820 AS descendant_concept_id;
CREATE TABLE vocabulary AS SELECT 'None' AS vocabulary_id, 'v5.0 TEST' AS vocabulary_version;
