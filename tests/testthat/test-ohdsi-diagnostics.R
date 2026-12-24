test_that("shipped_cohort_definition_set returns all six shipped cohorts", {
  d <- cohort_definitions_dir()
  if (!file.exists(file.path(d, "target_cohort.sql"))) skip("shipped cohort definitions not available")
  cds <- shipped_cohort_definition_set(d)
  expect_equal(nrow(cds), 6L)
  expect_equal(cds$cohortId, 1:6)
  expect_true(all(nzchar(cds$json)))
  expect_true(all(nzchar(cds$sql[1:2])))
})

test_that(".prepare_scratch_cdm materializes vocabulary views without modifying source", {
  vocab_db <- tempfile(fileext = ".duckdb")
  cdm_db <- tempfile(fileext = ".duckdb")
  on.exit(unlink(c(vocab_db, cdm_db)), add = TRUE)

  vcon <- DBI::dbConnect(duckdb::duckdb(), dbdir = vocab_db)
  DBI::dbExecute(vcon, "CREATE TABLE concept (concept_id INTEGER, concept_name VARCHAR, domain_id VARCHAR, vocabulary_id VARCHAR, concept_class_id VARCHAR, standard_concept VARCHAR, concept_code VARCHAR, valid_start_date DATE, valid_end_date DATE, invalid_reason VARCHAR)")
  DBI::dbExecute(vcon, "INSERT INTO concept VALUES (201820, 'Diabetes mellitus', 'Condition', 'SNOMED', 'Clinical Finding', 'S', '73211009', DATE '1970-01-01', DATE '2099-12-31', NULL)")
  DBI::dbDisconnect(vcon, shutdown = TRUE)

  ccon <- DBI::dbConnect(duckdb::duckdb(), dbdir = cdm_db)
  DBI::dbExecute(ccon, sprintf("ATTACH '%s' AS central_vocab (READ_ONLY)", gsub("'", "''", normalizePath(vocab_db, winslash = "/"))))
  DBI::dbExecute(ccon, "CREATE VIEW concept AS SELECT * FROM central_vocab.main.concept")
  DBI::dbExecute(ccon, "DETACH central_vocab")
  DBI::dbExecute(ccon, "CHECKPOINT")
  DBI::dbDisconnect(ccon, shutdown = TRUE)

  before_hash <- unname(tools::md5sum(cdm_db))
  scratch <- omopduckdb:::.prepare_scratch_cdm(cdm_db, vocab_db = vocab_db)
  on.exit(unlink(scratch), add = TRUE)
  after_hash <- unname(tools::md5sum(cdm_db))
  expect_identical(before_hash, after_hash)

  # Scratch DB must be readable standalone (no ATTACH) and have a real BASE TABLE for concept
  scon <- DBI::dbConnect(duckdb::duckdb(), dbdir = scratch, read_only = TRUE)
  on.exit(DBI::dbDisconnect(scon, shutdown = TRUE), add = TRUE)
  tbl_type <- DBI::dbGetQuery(scon, "SELECT table_type FROM information_schema.tables WHERE table_schema = 'main' AND table_name = 'concept'")$table_type
  expect_equal(tbl_type, "BASE TABLE")
  expect_equal(DBI::dbGetQuery(scon, "SELECT COUNT(*) AS n FROM concept")$n, 1L)
})

test_that("validation helpers reject invalid min_cell_count and database_id", {
  expect_error(omopduckdb:::.validate_min_cell_count(-1), "non-negative")
  expect_error(omopduckdb:::.validate_min_cell_count(1.5), "whole number")
  expect_error(omopduckdb:::.validate_database_id(""), "non-empty")
  expect_error(omopduckdb:::.validate_database_id("site/a"), "path separators")
})

test_that(".extract_codelist_from_cohorts expands descendants and subtracts exclusions", {
  con <- DBI::dbConnect(duckdb::duckdb())
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE), add = TRUE)
  DBI::dbExecute(con, "CREATE TABLE concept_ancestor (ancestor_concept_id BIGINT, descendant_concept_id BIGINT)")
  DBI::dbExecute(con, "INSERT INTO concept_ancestor VALUES (10, 10), (10, 11), (10, 12), (11, 11)")
  circe <- jsonlite::toJSON(list(
    ConceptSets = list(list(
      id = 0,
      name = "test_cs",
      expression = list(items = list(
        list(concept = list(CONCEPT_ID = 10L), includeDescendants = TRUE, isExcluded = FALSE),
        list(concept = list(CONCEPT_ID = 11L), includeDescendants = FALSE, isExcluded = TRUE)
      ))
    ))
  ), auto_unbox = TRUE)
  df <- data.frame(cohortId = 1L, cohortName = "c1", json = as.character(circe), stringsAsFactors = FALSE)
  cl <- omopduckdb:::.extract_codelist_from_cohorts(con, df)
  expect_equal(cl$test_cs, c(10L, 12L))
})

.build_diagnostics_fixture <- function(cdm_db) {
  build_schema(cdm_db)
  con <- DBI::dbConnect(duckdb::duckdb(), dbdir = cdm_db)
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE), add = TRUE)
  DBI::dbExecute(con, "INSERT INTO cdm_source (cdm_source_name, cdm_source_abbreviation, cdm_holder, source_description, cdm_etl_reference, source_release_date, cdm_release_date, cdm_version, cdm_version_concept_id, vocabulary_version) VALUES ('synthetic', 'syn', 'x', 'x', 'x', DATE '2024-01-01', DATE '2024-01-01', 'v5.4', 756265, 'v5.0')")
  DBI::dbExecute(con, "INSERT INTO vocabulary (vocabulary_id, vocabulary_name, vocabulary_concept_id) VALUES ('None', 'None', 0), ('SNOMED', 'SNOMED', 0), ('Visit', 'Visit', 0)")
  DBI::dbExecute(con, "INSERT INTO concept (concept_id, concept_name, domain_id, vocabulary_id, concept_class_id, standard_concept, concept_code, valid_start_date, valid_end_date) VALUES
    (8507, 'MALE', 'Gender', 'Gender', 'Gender', 'S', 'M', DATE '1970-01-01', DATE '2099-12-31'),
    (9201, 'Inpatient Visit', 'Visit', 'Visit', 'Visit', 'S', 'IP', DATE '1970-01-01', DATE '2099-12-31'),
    (201820, 'Diabetes mellitus', 'Condition', 'SNOMED', 'Clinical Finding', 'S', '73211009', DATE '1970-01-01', DATE '2099-12-31'),
    (4024659, 'Gestational diabetes mellitus', 'Condition', 'SNOMED', 'Clinical Finding', 'S', '11687002', DATE '1970-01-01', DATE '2099-12-31')")
  DBI::dbExecute(con, "INSERT INTO concept_ancestor VALUES (201820, 201820, 0, 0), (201820, 4024659, 1, 1), (4024659, 4024659, 0, 0)")

  # 10 persons: 7 with concept 201820 (>= 5), 2 with concept 4024659 (< 5, should be suppressed at min_cell_count = 5)
  for (pid in 1:10) {
    DBI::dbExecute(con, sprintf("INSERT INTO person (person_id, gender_concept_id, year_of_birth, race_concept_id, ethnicity_concept_id) VALUES (%d, 8507, 1975, 0, 0)", pid))
    DBI::dbExecute(con, sprintf("INSERT INTO observation_period (observation_period_id, person_id, observation_period_start_date, observation_period_end_date, period_type_concept_id) VALUES (%d, %d, DATE '2015-01-01', DATE '2022-12-31', 32817)", pid, pid))
  }
  for (pid in 1:7) {
    DBI::dbExecute(con, sprintf("INSERT INTO condition_occurrence (condition_occurrence_id, person_id, condition_concept_id, condition_start_date, condition_start_datetime, condition_type_concept_id) VALUES (%d, %d, 201820, DATE '2020-03-01', TIMESTAMP '2020-03-01 00:00:00', 32817)", pid, pid))
  }
  for (pid in 8:9) {
    DBI::dbExecute(con, sprintf("INSERT INTO condition_occurrence (condition_occurrence_id, person_id, condition_concept_id, condition_start_date, condition_start_datetime, condition_type_concept_id) VALUES (%d, %d, 4024659, DATE '2020-03-01', TIMESTAMP '2020-03-01 00:00:00', 32817)", pid + 10L, pid))
  }
  DBI::dbExecute(con, "CHECKPOINT")
}

.diabetes_circe_subset <- function() {
  circe <- list(
    ConceptSets = list(list(
      id = 0,
      name = "diabetes_test",
      expression = list(items = list(list(
        concept = list(
          CONCEPT_ID = 201820L, CONCEPT_NAME = "Diabetes mellitus", DOMAIN_ID = "Condition",
          VOCABULARY_ID = "SNOMED", CONCEPT_CLASS_ID = "Clinical Finding", STANDARD_CONCEPT = "S",
          CONCEPT_CODE = "73211009"
        ),
        isExcluded = FALSE, includeDescendants = TRUE, includeMapped = FALSE
      )))
    )),
    PrimaryCriteria = list(
      CriteriaList = list(list(ConditionOccurrence = list(CodesetId = 0))),
      ObservationWindow = list(PriorDays = 0, PostDays = 0),
      PrimaryCriteriaLimit = list(Type = "All")
    ),
    QualifiedLimit = list(Type = "All"),
    ExpressionLimit = list(Type = "All"),
    InclusionRules = list(),
    EndStrategy = list(DateOffset = list(DateField = "StartDate", Offset = 0)),
    CensoringCriteria = list(),
    CollapseSettings = list(CollapseType = "ERA", EraPad = 0),
    CensorWindow = structure(list(), names = character(0))
  )
  data.frame(
    cohortId = 1L,
    cohortName = "diabetes_test",
    json = as.character(jsonlite::toJSON(circe, auto_unbox = TRUE, null = "null")),
    stringsAsFactors = FALSE
  )
}

test_that("run_cohort_diagnostics matches execute_circe_cohort and leaves source CDM unchanged", {
  skip_on_cran()
  if (!identical(Sys.getenv("OMOP_RUN_HADES_TESTS"), "true")) skip("set OMOP_RUN_HADES_TESTS=true")
  skip_if_not_installed("CohortDiagnostics")
  skip_if_not_installed("CohortGenerator")
  skip_if_not_installed("DatabaseConnector")
  skip_if_not_installed("CirceR")

  cdm_db <- tempfile(fileext = ".duckdb")
  out_dir <- tempfile("cd_out_")
  on.exit(unlink(c(cdm_db, out_dir), recursive = TRUE), add = TRUE)
  .build_diagnostics_fixture(cdm_db)
  before_hash <- unname(tools::md5sum(cdm_db))

  cds <- .diabetes_circe_subset()
  zip_path <- run_cohort_diagnostics(cdm_db, out_dir, cohorts = cds, min_cell_count = 5L, database_id = "syn")
  expect_true(file.exists(zip_path))
  expect_identical(unname(tools::md5sum(cdm_db)), before_hash)

  cc_csv <- file.path(out_dir, "cohort_diagnostics_syn", "cohort_count.csv")
  expect_true(file.exists(cc_csv))
  cc <- utils::read.csv(cc_csv)
  names(cc) <- tolower(names(cc))

  # execute_circe_cohort() writes its cohort table, so compare on a writable copy of the fixture.
  native_db <- tempfile(fileext = ".duckdb")
  stopifnot(file.copy(cdm_db, native_db))
  on.exit(unlink(native_db), add = TRUE)
  con <- DBI::dbConnect(duckdb::duckdb(), dbdir = native_db)
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE), add = TRUE)
  native <- execute_circe_cohort(con, cds$json[[1L]], target_cohort_id = 1L, cohort_table = "native_cohort")
  expect_equal(cc$cohort_subjects[cc$cohort_id == 1L], length(unique(native$subject_id)))
})

test_that("run_codelist_diagnostics matches SQL counts and suppresses cells under min_cell_count", {
  skip_on_cran()
  if (!identical(Sys.getenv("OMOP_RUN_HADES_TESTS"), "true")) skip("set OMOP_RUN_HADES_TESTS=true")
  skip_if_not_installed("CodelistGenerator")
  skip_if_not_installed("CDMConnector")
  skip_if_not_installed("omopgenerics")

  cdm_db <- tempfile(fileext = ".duckdb")
  out_dir <- tempfile("cl_out_")
  on.exit(unlink(c(cdm_db, out_dir), recursive = TRUE), add = TRUE)
  .build_diagnostics_fixture(cdm_db)
  before_hash <- unname(tools::md5sum(cdm_db))

  cds <- .diabetes_circe_subset()
  csv_path <- run_codelist_diagnostics(cdm_db, out_dir, cohorts = cds, min_cell_count = 5L, database_id = "syn")
  expect_true(file.exists(csv_path))
  expect_identical(unname(tools::md5sum(cdm_db)), before_hash)

  res <- omopgenerics::importSummarisedResult(csv_path)
  # CodelistGenerator 4 puts the concept id in variable_level.
  # Concept 201820 has 7 people (>= 5), concept 4024659 has 2 people (< 5 -> suppressed as NA / "-")
  sub_201820 <- res[res$variable_level %in% "201820" & res$estimate_name == "person_count", ]
  expect_true(nrow(sub_201820) >= 1L)
  expect_equal(as.integer(sub_201820$estimate_value[[1L]]), 7L)

  sub_4024659 <- res[res$variable_level %in% "4024659" & res$estimate_name == "person_count", ]
  if (nrow(sub_4024659) >= 1L) {   # a suppressed row may be dropped altogether
    expect_true(is.na(sub_4024659$estimate_value[[1L]]) || sub_4024659$estimate_value[[1L]] %in% c("-", "<5"))
  }
})
