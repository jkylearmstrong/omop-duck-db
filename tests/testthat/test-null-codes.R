# PCORnet null codes (NI, UN, OT, blank) are never read as real values (null-code audit, 2026-12-14). The same cases as
# tests/test_null_codes.py. Synthetic data only.

nc_sample_dir <- function() normalizePath(file.path(testthat::test_path(), "..", "fixtures", "pcornet_sample"))

nc_concepts_sql <- "INSERT INTO concept VALUES
  (8554, 'percent', 'Unit', 'UCUM', 'Unit', 'S', '%', DATE '1970-01-01', DATE '2099-12-31', NULL),
  (8840, 'milligram per deciliter', 'Unit', 'UCUM', 'Unit', 'S', 'mg/dL', DATE '1970-01-01', DATE '2099-12-31', NULL),
  (9191, 'Positive', 'Meas Value', 'SNOMED', 'Qualifier Value', 'S', '10828004', DATE '1970-01-01', DATE '2099-12-31', NULL),
  (9189, 'Negative', 'Meas Value', 'SNOMED', 'Qualifier Value', 'S', '260385009', DATE '1970-01-01', DATE '2099-12-31', NULL),
  (2514406, 'Initial hospital care', 'Procedure', 'CPT4', 'CPT4', 'S', '99223', DATE '1970-01-01', DATE '2099-12-31', NULL),
  (2514404, 'Office visit', 'Procedure', 'CPT4', 'CPT4', 'S', '99213', DATE '1970-01-01', DATE '2099-12-31', NULL),
  (2718906, 'Injection, insulin', 'Procedure', 'HCPCS', 'HCPCS', 'S', 'J1815', DATE '1970-01-01', DATE '2099-12-31', NULL)"

# Build the sample with some files replaced (name -> lines); returns the db path, the date audits and the printed lines.
nc_build <- function(files) {
  src <- file.path(tempfile(), "src")
  dir.create(src, recursive = TRUE)
  file.copy(list.files(nc_sample_dir(), full.names = TRUE), src)
  for (f in names(files)) writeLines(files[[f]], file.path(src, f))
  db <- tempfile(fileext = ".duckdb")
  build_schema(db_path = db)
  con <- DBI::dbConnect(duckdb::duckdb(), dbdir = db)
  DBI::dbExecute(con, nc_concepts_sql)
  DBI::dbDisconnect(con, shutdown = TRUE)
  audit <- NULL
  out <- utils::capture.output(etl_pcornet(src, db, key_check = "ignore", date_audit_callback = function(x) audit <<- x))
  list(db = db, audit = audit, out = out)
}

nc_query <- function(db, sql) {
  con <- DBI::dbConnect(duckdb::duckdb(), dbdir = db, read_only = TRUE)
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE))
  DBI::dbGetQuery(con, sql)
}

test_that("a qualitative result falls back to RAW_RESULT when RESULT_QUAL is blank or a null code", {
  cases <- read.csv(text = "id,d,num,unit,qual,raw,v
Q1,2024-03-01,,,NI,POSITIVE,9191
Q2,2024-03-02,,,,Negative,9189
Q3,2024-03-03,,,UN,neg,9189
Q4,2024-03-04,,,NEGATIVE,POSITIVE,9189
Q5,2024-03-05,,,OT,see comment,0
Q6,2024-03-06,7.2,%,NI,7.2,0
Q7,2024-03-07,,,POSITIVE,,9191", colClasses = "character", na.strings = character(0))
  b <- nc_build(list("lab_result_cm.csv" = c(
    "LAB_RESULT_CM_ID,PATID,ENCOUNTERID,LAB_LOINC,RESULT_DATE,RESULT_NUM,RESULT_UNIT,RESULT_QUAL,RAW_RESULT,RAW_LAB_NAME,PROVIDERID",
    sprintf("%s,FAKE-P002,FAKE-E002,94500-6,%s,%s,%s,%s,%s,Lab,FAKE-PR002", cases$id, cases$d, cases$num, cases$unit, cases$qual,
            cases$raw))))
  m <- nc_query(b$db, "SELECT CAST(measurement_date AS VARCHAR) AS d, value_as_concept_id AS v FROM measurement")
  expect_equal(as.numeric(m$v[match(cases$d, m$d)]), as.numeric(cases$v))
  cm <- Filter(function(a) identical(a$source, "LAB_RESULT_CM"), b$audit)[[1]]$concept_mapping
  expect_equal(cm$result_unmapped_top, list("SEE COMMENT" = 1L))
})

test_that("NI, UN and OT units are no unit, kept as written and counted apart from unmapped units", {
  units <- c("NI", "UN", " ot ", "ni", "mg/dL", "furlongs")
  b <- nc_build(list("lab_result_cm.csv" = c(
    "LAB_RESULT_CM_ID,PATID,ENCOUNTERID,LAB_LOINC,RESULT_DATE,RESULT_NUM,RESULT_UNIT,RESULT_QUAL,RAW_LAB_NAME,PROVIDERID",
    sprintf("U%d,FAKE-P002,FAKE-E002,2345-7,2024-04-%02d,100,%s,NI,Lab,FAKE-PR002", seq_along(units) - 1L, seq_along(units), units))))
  m <- nc_query(b$db, "SELECT unit_source_value AS u, unit_concept_id AS c FROM measurement ORDER BY measurement_date")
  expect_equal(m$u, units)
  expect_equal(as.numeric(m$c), c(0, 0, 0, 0, 8840, 0))
  cm <- Filter(function(a) identical(a$source, "LAB_RESULT_CM"), b$audit)[[1]]$concept_mapping
  expect_equal(cm$unit_unmapped, 1L)
  expect_equal(cm$unit_unmapped_top, list(furlongs = 1L))
  expect_equal(cm$unit_null_code, 4L)
  expect_true(any(grepl("4 row(s) have NI, UN or OT as their unit", b$out, fixed = TRUE)))
})

test_that("PCORnet CH procedures map to CPT4 or HCPCS", {
  b <- nc_build(list("procedures.csv" = c(
    "PROCEDURESID,PATID,ENCOUNTERID,PX,PX_TYPE,PX_DATE,PROVIDERID",
    "X1,FAKE-P001,FAKE-E001,99223,CH,2024-01-05,FAKE-PR001",
    "X2,FAKE-P001,FAKE-E001,J1815,CH,2024-01-06,FAKE-PR001",
    "X3,FAKE-P002,FAKE-E002,99213, ch ,2024-02-10,FAKE-PR002",
    "X4,FAKE-P002,FAKE-E002,99213,01,2024-02-11,FAKE-PR002",
    "X5,FAKE-P002,FAKE-E002,99213,NI,2024-02-12,FAKE-PR002")))
  p <- nc_query(b$db, "SELECT CAST(procedure_date AS VARCHAR) AS d, procedure_concept_id AS c FROM procedure_occurrence ORDER BY 1")
  expect_equal(p$d, c("2024-01-05", "2024-01-06", "2024-02-10", "2024-02-11", "2024-02-12"))
  expect_equal(as.numeric(p$c), c(2514406, 2718906, 2514404, 2514404, 0))
})

test_that("demographic and encounter codes are trimmed, and a race written as a number is zero-padded", {
  b <- nc_build(list(
    "demographic.csv" = c("PATID,SEX,BIRTH_DATE,RACE,HISPANIC,PROVIDERID",
                          "FAKE-P001, M ,1958-03-14,5,N,FAKE-PR001",
                          "FAKE-P002,f,1972-11-02, 03 , y ,FAKE-PR002",
                          "FAKE-P003,NI,1980-01-01,NI,UN,",
                          "FAKE-P004,F,1980-01-01,,N,"),
    "encounter.csv" = c("ENCOUNTERID,PATID,ENC_TYPE,ADMIT_DATE,ADMIT_TIME,DISCHARGE_DATE,DISCHARGE_TIME,PROVIDERID,FACILITYID,DISCHARGE_STATUS",
                        "FAKE-E001,FAKE-P001, ip ,2024-01-05,08:15,2024-01-08,11:00,FAKE-PR001,FAKE-FAC01,HO",
                        "FAKE-E002,FAKE-P002,EI,2024-02-10,09:30,2024-02-12,10:00,FAKE-PR002,FAKE-FAC01,NI",
                        "FAKE-E003,FAKE-P003,OT,2024-02-10,09:30,2024-02-10,10:00,,FAKE-FAC01,UN")))
  p <- nc_query(b$db, "SELECT person_source_value AS k, gender_concept_id AS g, race_concept_id AS r, ethnicity_concept_id AS e
                       FROM person ORDER BY 1")
  expect_equal(p$k, c("FAKE-P001", "FAKE-P002", "FAKE-P003", "FAKE-P004"))
  expect_equal(as.numeric(p$g), c(8507, 8532, 0, 8532))
  expect_equal(as.numeric(p$r), c(8527, 8516, 0, 0))
  expect_equal(as.numeric(p$e), c(38003564, 38003563, 0, 38003564))
  v <- nc_query(b$db, "SELECT visit_source_value AS k, visit_concept_id AS c FROM visit_occurrence ORDER BY 1")
  expect_equal(as.numeric(v$c), c(9201, 262, 0))
})

test_that("unit harmonization reports NI and OT units as no_unit", {
  con <- DBI::dbConnect(duckdb::duckdb())
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE))
  DBI::dbExecute(con, "CREATE TABLE measurement (measurement_id BIGINT, person_id BIGINT, measurement_concept_id INT, value_as_number DOUBLE,
                       unit_source_value VARCHAR, measurement_source_value VARCHAR)")
  DBI::dbExecute(con, "INSERT INTO measurement VALUES (1, 1, 3004501, 100, 'NI', '2345-7'), (2, 1, 3004501, 5.5, 'mmol/L', '2345-7'),
                       (3, 1, 3004501, 90, NULL, '2345-7'), (4, 1, 3004501, 95, 'OT', '2345-7')")
  rep <- harmonize_measurement_units(con, list(glucose = "2345-7"))
  st <- stats::setNames(rep$status, ifelse(is.na(rep$unit) | rep$unit == "", "(none)", rep$unit))  # x[""] never matches in R
  expect_equal(unname(st[c("NI", "OT", "(none)", "mmol/L")]), c("no_unit", "no_unit", "no_unit", "scaled"))
})

test_that("the generic disposition reads concept 0 with NI, UN or no source value as missing, OT as other", {
  con <- DBI::dbConnect(duckdb::duckdb())
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE))
  DBI::dbExecute(con, "CREATE TABLE person (person_id BIGINT, year_of_birth INT, month_of_birth INT, day_of_birth INT, gender_concept_id INT,
                       race_concept_id INT, ethnicity_concept_id INT)")
  DBI::dbExecute(con, "INSERT INTO person SELECT i, 1960, 1, 1, 8532, 0, 0 FROM range(1, 7) t(i)")
  DBI::dbExecute(con, "CREATE TABLE visit_occurrence (visit_occurrence_id BIGINT, discharged_to_concept_id INT, discharged_to_source_value VARCHAR)")
  DBI::dbExecute(con, "INSERT INTO visit_occurrence VALUES (101, 0, 'NI'), (102, 0, ' un '), (103, 0, NULL), (104, 0, 'OT'),
                       (105, 8536, 'HO'), (106, NULL, NULL)")
  DBI::dbExecute(con, "CREATE TABLE cohort_t AS SELECT i AS subject_id, DATE '2020-01-10' AS cohort_start_date,
                       DATE '2020-01-15' AS cohort_end_date, 100 + i AS visit_occurrence_id, 0 AS outcome_flag FROM range(1, 7) t(i)")
  f <- suppressWarnings(extract_benchmark_features(con, "cohort_t", include_labs = FALSE, include_vitals = FALSE,
                                                   include_medications = FALSE, include_elixhauser = FALSE,
                                                   include_utilization = FALSE))
  f <- f[order(f$visit_occurrence_id), ]
  expect_equal(as.integer(f$disp_missing), c(1L, 1L, 1L, 0L, 0L, 1L))
  expect_equal(as.integer(f$disp_other), c(0L, 0L, 0L, 1L, 0L, 0L))
  expect_equal(as.integer(f$disp_home), c(0L, 0L, 0L, 0L, 1L, 0L))
})

# ---- Kyle's answers to the five open questions (2026-12-14): OMOP / PCORnet / data-science standards ----

test_that("unknown sex is its own category, not male, in every profile", {
  con <- DBI::dbConnect(duckdb::duckdb())
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE))
  DBI::dbExecute(con, "CREATE TABLE person (person_id BIGINT, year_of_birth INT, month_of_birth INT, day_of_birth INT, gender_concept_id INT,
                       race_concept_id INT, ethnicity_concept_id INT)")
  DBI::dbExecute(con, "INSERT INTO person VALUES (1, 1960, 1, 1, 8507, 0, 0), (2, 1960, 1, 1, 8532, 0, 0), (3, 1960, 1, 1, 0, 0, 0),
                       (4, 1960, 1, 1, 8551, 0, 0), (5, 1960, 1, 1, 8521, 0, 0)")
  DBI::dbExecute(con, "CREATE TABLE cohort_t AS SELECT i AS subject_id, DATE '2020-01-10' AS cohort_start_date,
                       DATE '2020-01-15' AS cohort_end_date, 100 + i AS visit_occurrence_id, 0 AS outcome_flag FROM range(1, 6) t(i)")
  run <- function(...) {
    f <- suppressWarnings(extract_benchmark_features(con, "cohort_t", include_disposition = FALSE, include_labs = FALSE,
                                                     include_vitals = FALSE, include_medications = FALSE,
                                                     include_elixhauser = FALSE, include_utilization = FALSE,
                                                     include_protocol_history = FALSE, ...))
    f[order(f$visit_occurrence_id), ]
  }
  f <- run()
  expect_equal(as.numeric(f$female), c(0, 1, 0, 0, 0))
  expect_equal(as.integer(f$sex_unknown), c(0L, 0L, 1L, 1L, 1L))
  expect_equal(attr(f, "sex_unknown_n"), 3L)
  expect_equal(sum(run(profile = "ederri")$sex_unknown), 3)  # the paper switched 2026-12-14 (Kyle)
  e <- run(profile = "ederri", unknown_sex = "male")           # the old rule, to reproduce an earlier run
  expect_false("sex_unknown" %in% names(e))
  expect_equal(as.numeric(e$female), c(0, 1, 0, 0, 0))
  expect_error(run(unknown_sex = "drop"), "unknown_sex")
})

test_that("a days supply of 0, below 0 or above 365 is missing: the exposure ends on the dispensing day, and it is counted", {
  b <- nc_build(list("dispensing.csv" = c(
    "DISPENSINGID,PATID,DISPENSING_DATE,RAW_RX_NDC,DISPENSING_SUP,DISPENSING_TYPE",
    "FAKE-D1,FAKE-P001,2024-01-10,00000000001,30,RX",
    "FAKE-D2,FAKE-P001,2024-01-10,00000000001,999,RX",
    "FAKE-D3,FAKE-P001,2024-01-10,00000000001,0,RX",
    "FAKE-D4,FAKE-P001,2024-01-10,00000000001,-5,RX",
    "FAKE-D5,FAKE-P001,2024-01-10,00000000001,365,RX",
    "FAKE-D6,FAKE-P001,2024-01-10,00000000001,NI,RX")))
  d <- nc_query(b$db, "SELECT days_supply AS s, CAST(drug_exposure_end_date AS VARCHAR) AS e FROM drug_exposure
                       WHERE drug_type_concept_id = 38000175 ORDER BY days_supply NULLS LAST")
  expect_equal(as.numeric(d$s), c(30, 365, NA, NA, NA, NA))
  expect_equal(d$e, c("2024-02-08", "2025-01-08", rep("2024-01-10", 4)))
  disp <- Filter(function(a) identical(a$source, "DISPENSING"), b$audit)[[1]]
  expect_equal(disp$days_supply_implausible, 3L)
})

test_that("deaths without a usable date are counted and warned, never given an invented date", {
  expect_warning(
    b <- nc_build(list("death.csv" = c("PATID,DEATH_DATE,DEATH_SOURCE", "FAKE-P001,2024-12-01,L", "FAKE-P002,NI,L",
                                       "FAKE-P003,not a date,L"))),
    "no usable date")
  expect_equal(as.numeric(nc_query(b$db, "SELECT count(*) AS n FROM death")$n), 1)
  d <- Filter(function(a) identical(a$source, "DEATH"), b$audit)[[1]]
  expect_equal(c(d$dropped_undated, d$dropped_null_code_date, d$dropped_unreadable_date), c(2L, 1L, 1L))
})

test_that("a stay with no principal diagnosis gets an indicator in every profile; the count does not move", {
  con <- DBI::dbConnect(duckdb::duckdb())
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE))
  DBI::dbExecute(con, "CREATE TABLE visit_occurrence (visit_occurrence_id BIGINT, person_id BIGINT, visit_concept_id INT,
                       visit_start_date DATE, visit_end_date DATE)")
  DBI::dbExecute(con, "INSERT INTO visit_occurrence VALUES (100, 1, 9201, DATE '2020-01-10', DATE '2020-01-15'),
                       (200, 2, 9201, DATE '2020-01-10', DATE '2020-01-15')")
  DBI::dbExecute(con, "CREATE TABLE condition_occurrence (person_id BIGINT, condition_concept_id INT, condition_start_date DATE,
                       condition_source_value VARCHAR, visit_occurrence_id BIGINT, condition_status_source_value VARCHAR)")
  DBI::dbExecute(con, "INSERT INTO condition_occurrence VALUES
                       (1, 1, DATE '2020-01-10', 'I50.9', 100, 'P'), (1, 2, DATE '2020-01-10', 'E11.9', 100, 'S'),
                       (2, 1, DATE '2020-01-10', 'I50.9', 200, 'UN'), (2, 2, DATE '2020-01-10', 'E11.9', 200, 'NI')")
  DBI::dbExecute(con, "CREATE TABLE observation (person_id BIGINT, observation_concept_id INT, observation_date DATE)")
  cohort <- data.frame(row_id = 0:1, subject_id = 1:2, cohort_start_date = as.Date("2020-01-10"),
                       cohort_end_date = as.Date("2020-01-15"), visit_occurrence_id = c(100, 200))
  old <- extract_protocol_history_features(con, cohort)
  expect_equal(as.numeric(old$n_secondary_dx), c(1, 2))
  expect_false("principal_dx_missing" %in% names(old))
  expect_equal(attr(old, "principal_dx_missing_n"), 1L)
  new <- extract_protocol_history_features(con, cohort, missing_principal_dx = "indicator")
  expect_equal(as.numeric(new$n_secondary_dx), c(1, 2))
  expect_equal(new$principal_dx_missing, c(0L, 1L))
  expect_error(extract_protocol_history_features(con, cohort, missing_principal_dx = "drop"), "missing_principal_dx")

  DBI::dbExecute(con, "CREATE TABLE person (person_id BIGINT, year_of_birth INT, month_of_birth INT, day_of_birth INT,
                       gender_concept_id INT, race_concept_id INT, ethnicity_concept_id INT)")
  DBI::dbExecute(con, "INSERT INTO person VALUES (1, 1960, 1, 1, 8507, 0, 0), (2, 1960, 1, 1, 8532, 0, 0)")
  DBI::dbExecute(con, "CREATE TABLE cohort_t AS SELECT 1 AS subject_id, DATE '2020-01-10' AS cohort_start_date,
                       DATE '2020-01-15' AS cohort_end_date, 100 AS visit_occurrence_id, 0 AS outcome_flag
                       UNION ALL SELECT 2, DATE '2020-01-10', DATE '2020-01-15', 200, 0")
  run <- function(...) {
    f <- suppressWarnings(extract_benchmark_features(con, "cohort_t", include_disposition = FALSE, include_labs = FALSE,
                                                     include_vitals = FALSE, include_medications = FALSE,
                                                     include_elixhauser = FALSE, include_utilization = FALSE,
                                                     include_protocol_history = TRUE, ...))
    f[order(f$visit_occurrence_id), ]
  }
  g <- run()
  expect_equal(as.integer(g$principal_dx_missing), c(0L, 1L))
  expect_equal(as.integer(run(profile = "ederri")$principal_dx_missing), c(0L, 1L))
  p <- run(profile = "ederri", missing_principal_dx = "count_all")
  expect_false("principal_dx_missing" %in% names(p))
  expect_equal(attr(p, "principal_dx_missing_n"), 1L)
  expect_equal(as.numeric(p$n_secondary_dx), c(1, 2))
})

test_that("a principal diagnosis on the index visit counts whatever its date; 'stay_dates' gives the 0.51.0 rule", {
  # C510 review (2026-12-14), as tests/test_null_codes.py::test_principal_diagnosis_on_the_index_visit_counts_whatever_its_date
  con <- DBI::dbConnect(duckdb::duckdb())
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE))
  DBI::dbExecute(con, "CREATE TABLE visit_occurrence (visit_occurrence_id BIGINT, person_id BIGINT, visit_concept_id INT,
                       visit_start_date DATE, visit_end_date DATE)")
  DBI::dbExecute(con, "INSERT INTO visit_occurrence VALUES (100, 1, 9201, DATE '2020-01-10', DATE '2020-01-15'),
                       (200, 2, 9201, DATE '2020-01-10', DATE '2020-01-15'), (300, 3, 9201, DATE '2020-01-10', DATE '2020-01-15'),
                       (400, 4, 9201, DATE '2020-01-10', DATE '2020-01-15'), (301, 3, 9202, DATE '2020-01-12', DATE '2020-01-12')")
  DBI::dbExecute(con, "CREATE TABLE condition_occurrence (person_id BIGINT, condition_concept_id INT, condition_start_date DATE,
                       condition_source_value VARCHAR, visit_occurrence_id BIGINT, condition_status_source_value VARCHAR)")
  DBI::dbExecute(con, "INSERT INTO condition_occurrence VALUES
                       (1, 1, DATE '2020-01-09', 'I50.9', 100, 'P'), (1, 2, DATE '2020-01-10', 'E11.9', 100, 'S'),
                       (2, 1, DATE '2020-01-09', 'I50.9', NULL, 'P'), (2, 2, DATE '2020-01-10', 'E11.9', 200, 'S'),
                       (3, 1, DATE '2020-01-12', 'I50.9', 301, 'P'), (3, 2, DATE '2020-01-10', 'E11.9', 300, 'S'),
                       (4, 1, DATE '2020-01-16', 'I50.9', 400, 'P'), (4, 2, DATE '2020-01-10', 'E11.9', 400, 'S')")
  DBI::dbExecute(con, "CREATE TABLE observation (person_id BIGINT, observation_concept_id INT, observation_date DATE)")
  cohort <- data.frame(row_id = 0:3, subject_id = 1:4, cohort_start_date = as.Date("2020-01-10"),
                       cohort_end_date = as.Date("2020-01-15"), visit_occurrence_id = c(100, 200, 300, 400))
  new <- extract_protocol_history_features(con, cohort, missing_principal_dx = "indicator")
  expect_equal(new$principal_dx_missing, c(0L, 1L, 1L, 0L))
  expect_equal(attr(new, "principal_dx_missing_n"), 2L)
  old <- extract_protocol_history_features(con, cohort, missing_principal_dx = "indicator", principal_dx_rule = "stay_dates")
  expect_equal(old$principal_dx_missing, c(1L, 1L, 1L, 1L))
  expect_equal(as.numeric(new$n_secondary_dx), as.numeric(old$n_secondary_dx))
  expect_error(extract_protocol_history_features(con, cohort, principal_dx_rule = "any_date"), "principal_dx_rule")
  by_date <- extract_protocol_history_features(con, cohort[, 1:4], missing_principal_dx = "indicator")
  expect_equal(by_date$principal_dx_missing, c(1L, 1L, 0L, 1L))
})
