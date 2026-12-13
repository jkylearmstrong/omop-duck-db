# External review of 2026-12-13 (commit a540d24): ETL re-run contract (F1), site_id in SQL text (F5), vocabulary load
# failures (F13), deterministic source de-duplication (F14), Laplace noise helper (F2), googledrive guard (F17).

sample_dir <- function() normalizePath(file.path(testthat::test_path(), "..", "fixtures", "pcornet_sample"))

n_rows <- function(db, table) {
  con <- DBI::dbConnect(duckdb::duckdb(), dbdir = db, read_only = TRUE)
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE))
  DBI::dbGetQuery(con, sprintf("SELECT count(*) AS n FROM %s", table))$n
}

test_that("a second full etl_pcornet run refuses unless overwrite = TRUE, and overwrite empties every ETL table", {
  db <- tempfile(fileext = ".duckdb")
  on.exit(unlink(db), add = TRUE)
  build_schema(db_path = db)
  utils::capture.output(etl_pcornet(sample_dir(), db, key_check = "ignore"))
  first <- vapply(c("person", "visit_occurrence", "device_exposure", "payer_plan_period", "cost"),
                  function(t) as.numeric(n_rows(db, t)), numeric(1))
  expect_gt(first[["person"]], 0)
  expect_error(utils::capture.output(etl_pcornet(sample_dir(), db, key_check = "ignore")),
               "already holds ETL output.*person.*overwrite = TRUE")
  expect_equal(as.numeric(n_rows(db, "person")), first[["person"]])

  con <- DBI::dbConnect(duckdb::duckdb(), dbdir = db)
  DBI::dbExecute(con, paste("INSERT INTO device_exposure (device_exposure_id, person_id, device_concept_id,",
                            "device_exposure_start_date, device_type_concept_id) VALUES (990001, 1, 0, DATE '2020-01-01', 32817)"))
  DBI::dbExecute(con, paste("INSERT INTO cost (cost_id, cost_event_id, cost_domain_id, cost_type_concept_id)",
                            "VALUES (990001, 1, 'Visit', 32817)"))
  DBI::dbDisconnect(con, shutdown = TRUE)
  utils::capture.output(etl_pcornet(sample_dir(), db, key_check = "ignore", overwrite = TRUE))
  again <- vapply(names(first), function(t) as.numeric(n_rows(db, t)), numeric(1))
  expect_equal(again, first)
})

test_that("site_id must be a whole number before it reaches SQL text", {
  sfx <- omopduckdb:::.site_suffix_sql
  expect_equal(sfx(3L), "-3")
  expect_equal(sfx(3), "-3")
  expect_equal(sfx("007"), "-007")
  for (bad in list("1'; DROP TABLE person; --", "x'y", "Site A", "", TRUE, 1.5, NA)) {
    expect_error(sfx(bad), "site_id must be a whole number")
  }
  db <- tempfile(fileext = ".duckdb")
  on.exit(unlink(db), add = TRUE)
  expect_error(etl_pcornet(sample_dir(), db, site_id = "1' OR '1'='1", disambiguate_patids = TRUE),
               "site_id must be a whole number")
})

test_that("a duplicated FACILITYID keeps the same row whatever the input order", {
  picks <- character(0)
  for (ord in list(c("A", "B"), c("B", "A"))) {
    src <- file.path(tempfile(), "src")
    dir.create(src, recursive = TRUE)
    file.copy(list.files(sample_dir(), full.names = TRUE), src)
    rows <- c(A = "F1,Clinic type A", B = "F1,Clinic type B")
    writeLines(c("FACILITYID,FACILITY_TYPE", rows[ord]), file.path(src, "facility.csv"))
    db <- tempfile(fileext = ".duckdb")
    build_schema(db_path = db)
    utils::capture.output(etl_pcornet(src, db, key_check = "ignore"))
    con <- DBI::dbConnect(duckdb::duckdb(), dbdir = db, read_only = TRUE)
    picks <- c(picks, DBI::dbGetQuery(con, "SELECT place_of_service_source_value AS p FROM care_site WHERE care_site_source_value = 'F1'")$p)
    DBI::dbDisconnect(con, shutdown = TRUE)
    unlink(db)
  }
  expect_length(unique(picks), 1L)
})

test_that("a partial vocabulary load warns and returns FALSE", {
  db <- tempfile(fileext = ".duckdb")
  on.exit(unlink(db), add = TRUE)
  build_schema(db_path = db)
  vocab <- tempfile()
  dir.create(vocab)
  writeLines("concept_id\tconcept_name", file.path(vocab, "CONCEPT.csv"))
  res <- NULL
  expect_warning(utils::capture.output(res <- load_vocabulary(vocab, db)), "vocabulary is incomplete")
  expect_false(res)
})

test_that("with_laplace_noise draws Laplace noise once, and refuses bad input", {
  con <- DBI::dbConnect(duckdb::duckdb())
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE), add = TRUE)
  DBI::dbExecute(con, "CREATE TABLE agg AS SELECT i AS cell, 1000000 AS n_patients FROM range(20000) t(i)")
  out <- with_laplace_noise(con, "agg", "n_patients", epsilon = 0.1, seed = 0.25)
  x <- DBI::dbGetQuery(con, sprintf("SELECT n_patients FROM %s ORDER BY cell", out))$n_patients - 1e6
  scale <- 10
  expect_lt(abs(mean(x)), 0.5)
  expect_lt(abs(mean(abs(x)) - scale), 0.5)
  expect_lt(abs(mean(x^2) - 2 * scale^2), 20)
  expect_lt(abs(mean(abs(x) > scale * log(20)) - 0.05), 0.01)
  expect_equal(DBI::dbGetQuery(con, sprintf("SELECT n_patients FROM %s ORDER BY cell", out))$n_patients - 1e6, x)
  expect_error(with_laplace_noise(con, "agg", "n_patients", epsilon = 0), "epsilon")
  expect_error(with_laplace_noise(con, "agg", character(0)), "count_columns")
  expect_error(with_laplace_noise(con, "agg", "nope"), "not in agg")
  expect_error(with_laplace_noise(con, "agg; DROP TABLE agg", "n_patients"))
})

test_that("gdrive helpers name the missing googledrive package", {
  src <- paste(deparse(body(gdrive_upload_snapshot)), collapse = "\n")
  expect_match(src, ".require_packages(\"googledrive\"", fixed = TRUE)
  src <- paste(deparse(body(gdrive_download_latest)), collapse = "\n")
  expect_match(src, ".require_packages(\"googledrive\"", fixed = TRUE)
})

# --- Second part: F23 missing discharge, F12 lab units / qualitative results, F6 drug era + observation period, F22 ---

copy_sample <- function() {
  src <- file.path(tempfile(), "src")
  dir.create(src, recursive = TRUE)
  file.copy(list.files(sample_dir(), full.names = TRUE), src)
  src
}

test_that("inpatient stays with no discharge date are counted in the ENCOUNTER audit", {
  src <- copy_sample()
  enc <- readLines(file.path(src, "encounter.csv"))
  header <- strsplit(enc[1], ",")[[1]]
  rows <- strsplit(enc[-1], ",", fixed = TRUE)
  rows <- lapply(rows, function(r) { length(r) <- length(header); r[is.na(r)] <- ""; r })
  i <- which(vapply(rows, function(r) r[match("ENC_TYPE", header)] %in% c("IP", "EI"), logical(1)))[1]
  rows[[i]][match("DISCHARGE_DATE", header)] <- ""
  writeLines(c(enc[1], vapply(rows, paste, character(1), collapse = ",")), file.path(src, "encounter.csv"))
  db <- tempfile(fileext = ".duckdb")
  on.exit(unlink(db), add = TRUE)
  build_schema(db_path = db)
  audit <- NULL
  out <- utils::capture.output(etl_pcornet(src, db, key_check = "ignore", date_audit_callback = function(x) audit <<- x))
  enc_audit <- Filter(function(a) identical(a$source, "ENCOUNTER"), audit)[[1]]
  expect_equal(as.numeric(enc_audit$end_date_from_admit$inpatient), 1)
  expect_true(any(grepl("1 inpatient (IP/EI) stay(s) have no discharge date", out, fixed = TRUE)))
})

test_that("lab units map to UCUM concepts and qualitative results to Meas Value concepts", {
  src <- copy_sample()
  writeLines(c(
    "LAB_RESULT_CM_ID,PATID,ENCOUNTERID,LAB_LOINC,RESULT_DATE,RESULT_NUM,RESULT_UNIT,RESULT_QUAL,RAW_LAB_NAME,PROVIDERID",
    "L1,FAKE-P001,FAKE-E001,4548-4,2024-01-05,7.2,%,,HbA1c,FAKE-PR001",
    "L2,FAKE-P002,FAKE-E002,1751-7,2024-02-10,3.9,G/DL,,Albumin,FAKE-PR002",
    "L3,FAKE-P002,FAKE-E002,94500-6,2024-02-10,,,POSITIVE,SARS-CoV-2,FAKE-PR002",
    "L4,FAKE-P002,FAKE-E002,94500-6,2024-02-11,,,NI,SARS-CoV-2,FAKE-PR002",
    "L5,FAKE-P002,FAKE-E002,1751-7,2024-02-12,4.0,furlongs,,Albumin,FAKE-PR002"), file.path(src, "lab_result_cm.csv"))
  db <- tempfile(fileext = ".duckdb")
  on.exit(unlink(db), add = TRUE)
  build_schema(db_path = db)
  con <- DBI::dbConnect(duckdb::duckdb(), dbdir = db)
  DBI::dbExecute(con, "INSERT INTO concept VALUES
    (8554, 'percent', 'Unit', 'UCUM', 'Unit', 'S', '%', DATE '1970-01-01', DATE '2099-12-31', NULL),
    (8713, 'gram per deciliter', 'Unit', 'UCUM', 'Unit', 'S', 'g/dL', DATE '1970-01-01', DATE '2099-12-31', NULL),
    (45884084, 'Positive', 'Meas Value', 'LOINC', 'Answer', 'S', 'LA6576-8', DATE '1970-01-01', DATE '2099-12-31', NULL),
    (9191, 'Positive', 'Meas Value', 'SNOMED', 'Qualifier Value', 'S', '10828004', DATE '1970-01-01', DATE '2099-12-31', NULL)")
  DBI::dbDisconnect(con, shutdown = TRUE)
  utils::capture.output(etl_pcornet(src, db, key_check = "ignore"))
  con <- DBI::dbConnect(duckdb::duckdb(), dbdir = db, read_only = TRUE)
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE), add = TRUE)
  m <- DBI::dbGetQuery(con, "SELECT measurement_source_value || '@' || CAST(measurement_date AS VARCHAR) AS k,
                                    unit_concept_id AS u, value_as_concept_id AS v, value_source_value AS vs FROM measurement")
  rownames(m) <- m$k
  expect_equal(as.numeric(m["4548-4@2024-01-05", c("u", "v")]), c(8554, 0))
  expect_equal(as.numeric(m["1751-7@2024-02-10", c("u", "v")]), c(8713, 0))
  expect_equal(as.numeric(m["94500-6@2024-02-10", c("u", "v")]), c(0, 9191))
  expect_equal(m["94500-6@2024-02-10", "vs"], "POSITIVE")
  expect_equal(as.numeric(m["94500-6@2024-02-11", c("u", "v")]), c(0, 0))
  expect_equal(as.numeric(m["1751-7@2024-02-12", c("u", "v")]), c(0, 0))
})

era_con <- function() {
  db <- tempfile(fileext = ".duckdb")
  build_schema(db_path = db)
  con <- DBI::dbConnect(duckdb::duckdb(), dbdir = db)
  DBI::dbExecute(con, "INSERT INTO concept VALUES
    (1112807, 'aspirin', 'Drug', 'RxNorm', 'Ingredient', 'S', '1191', DATE '1970-01-01', DATE '2099-12-31', NULL),
    (19059056, 'aspirin 81 MG Oral Tablet', 'Drug', 'RxNorm', 'Clinical Drug', 'S', '243670', DATE '1970-01-01', DATE '2099-12-31', NULL),
    (19073183, 'aspirin 325 MG Oral Tablet', 'Drug', 'RxNorm', 'Clinical Drug', 'S', '198466', DATE '1970-01-01', DATE '2099-12-31', NULL),
    (99999001, 'no ingredient drug', 'Drug', 'RxNorm', 'Clinical Drug', 'S', 'x', DATE '1970-01-01', DATE '2099-12-31', NULL)")
  DBI::dbExecute(con, "INSERT INTO concept_ancestor VALUES (1112807, 1112807, 0, 0), (1112807, 19059056, 1, 1),
                       (1112807, 19073183, 1, 1)")
  DBI::dbExecute(con, "INSERT INTO drug_exposure (drug_exposure_id, person_id, drug_concept_id, drug_exposure_start_date,
                                                  drug_exposure_end_date, days_supply, drug_type_concept_id) VALUES
    (1, 1, 19059056, DATE '2020-01-01', DATE '2020-01-10', NULL, 32817),
    (2, 1, 19073183, DATE '2020-01-05', DATE '2020-01-20', NULL, 32817),
    (3, 1, 19059056, DATE '2020-02-01', DATE '2020-03-02', 30, 32817),
    (4, 1, 19059056, DATE '2020-07-01', DATE '2020-07-01', 30, 32817),
    (5, 1, 99999001, DATE '2020-01-01', DATE '2020-01-02', NULL, 32817)")
  con
}

test_that("drug eras roll up to the RxNorm ingredient with gap_days, and legacy keeps eras per drug concept", {
  con <- era_con()
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE), add = TRUE)
  out <- utils::capture.output(build_drug_era(con))
  e <- DBI::dbGetQuery(con, "SELECT drug_concept_id AS c, CAST(drug_era_start_date AS VARCHAR) AS s,
                                    CAST(drug_era_end_date AS VARCHAR) AS e, drug_exposure_count AS n, gap_days AS g
                             FROM drug_era ORDER BY drug_era_start_date")
  expect_equal(as.numeric(e$c), c(1112807, 1112807))
  expect_equal(e$s, c("2020-01-01", "2020-07-01"))
  expect_equal(e$e, c("2020-03-02", "2020-07-01"))
  expect_equal(as.numeric(e$n), c(3, 1))
  expect_equal(as.numeric(e$g), c(12, 0))
  expect_true(any(grepl("1 mapped drug exposure(s) have no RxNorm ingredient", out, fixed = TRUE)))
  utils::capture.output(build_drug_era(con, by = "legacy"))
  ids <- DBI::dbGetQuery(con, "SELECT DISTINCT drug_concept_id AS c FROM drug_era")$c
  expect_setequal(as.numeric(ids), c(19059056, 19073183, 99999001))
  expect_error(build_drug_era(con, by = "drug"))
})

test_that("observation periods reach death, devices and observations unless event_domains = 'legacy'", {
  db <- tempfile(fileext = ".duckdb")
  on.exit(unlink(db), add = TRUE)
  build_schema(db_path = db)
  con <- DBI::dbConnect(duckdb::duckdb(), dbdir = db)
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE), add = TRUE)
  DBI::dbExecute(con, "INSERT INTO visit_occurrence (visit_occurrence_id, person_id, visit_concept_id, visit_start_date,
                 visit_end_date, visit_type_concept_id) VALUES (1, 1, 9201, DATE '2020-01-01', DATE '2020-01-03', 32817),
                 (2, 2, 9201, DATE '2020-01-01', DATE '2020-01-03', 32817)")
  DBI::dbExecute(con, "INSERT INTO death (person_id, death_date, death_type_concept_id) VALUES (1, DATE '2020-06-01', 32817)")
  DBI::dbExecute(con, "INSERT INTO device_exposure (device_exposure_id, person_id, device_concept_id,
                 device_exposure_start_date, device_type_concept_id) VALUES (1, 2, 0, DATE '2019-12-01', 32817)")
  DBI::dbExecute(con, "INSERT INTO observation (observation_id, person_id, observation_concept_id, observation_date,
                 observation_type_concept_id) VALUES (1, 2, 0, DATE '2020-04-01', 32817)")
  spans <- function() DBI::dbGetQuery(con, "SELECT person_id AS p, CAST(observation_period_start_date AS VARCHAR) AS s,
                                                   CAST(observation_period_end_date AS VARCHAR) AS e
                                            FROM observation_period ORDER BY person_id")
  utils::capture.output(build_observation_period(con, max_date = "2021-01-01"))
  expect_equal(spans()$s, c("2020-01-01", "2019-12-01"))
  expect_equal(spans()$e, c("2020-06-01", "2020-04-01"))
  utils::capture.output(build_observation_period(con, max_date = "2021-01-01", event_domains = "legacy"))
  expect_equal(spans()$s, c("2020-01-01", "2020-01-01"))
  expect_equal(spans()$e, c("2020-01-03", "2020-01-03"))
})

test_that("visit_type 'inpatient' covers 262 and 9201, 'inpatient_only' keeps 9201", {
  vt <- omopduckdb:::.STUDY_VISIT_TYPES
  expect_setequal(vt$inpatient, c(262, 9201))
  expect_equal(vt$inpatient_only, 9201)
})

test_that("load_cdm_source takes the ETL and documentation references", {
  db <- tempfile(fileext = ".duckdb")
  on.exit(unlink(db), add = TRUE)
  build_schema(db_path = db)
  con <- DBI::dbConnect(duckdb::duckdb(), dbdir = db)
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE), add = TRUE)
  utils::capture.output(load_cdm_source(con))
  expect_equal(DBI::dbGetQuery(con, "SELECT cdm_etl_reference AS r FROM cdm_source")$r,
               "https://github.com/jkylearmstrong/omop-duck-db")
  utils::capture.output(load_cdm_source(con, cdm_etl_reference = "https://example.org/site-etl",
                                        source_documentation_reference = "local docs"))
  r <- DBI::dbGetQuery(con, "SELECT cdm_etl_reference AS e, source_documentation_reference AS d FROM cdm_source")
  expect_equal(c(r$e, r$d), c("https://example.org/site-etl", "local docs"))
})
