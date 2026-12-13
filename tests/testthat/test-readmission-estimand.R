# Review 2026-12-13 F5 (Kyle: survivors default, population opt-in). Same cases as tests/test_readmission_estimand.py.

.re_cdm <- function() {
  db_path <- tempfile(fileext = ".duckdb")
  suppressMessages(build_schema(db_path))
  con <- DBI::dbConnect(duckdb::duckdb(), dbdir = db_path)
  for (pid in 1:5) {
    DBI::dbExecute(con, sprintf("INSERT INTO person (person_id, gender_concept_id, year_of_birth, race_concept_id, ethnicity_concept_id) VALUES (%d, 8507, 1960, 0, 0)", pid))
    DBI::dbExecute(con, sprintf("INSERT INTO observation_period (observation_period_id, person_id, observation_period_start_date, observation_period_end_date, period_type_concept_id) VALUES (%d, %d, DATE '2015-01-01', DATE '2020-12-31', 0)", pid, pid))
    DBI::dbExecute(con, sprintf("INSERT INTO visit_occurrence (visit_occurrence_id, person_id, visit_concept_id, visit_start_date, visit_end_date, visit_type_concept_id) VALUES (%d, %d, 9201, DATE '2020-03-01', DATE '2020-03-05', 0)", pid, pid))
  }
  DBI::dbExecute(con, "INSERT INTO death (person_id, death_date, death_type_concept_id) VALUES (1, DATE '2020-03-25', 0), (5, DATE '2020-04-19', 0)")
  DBI::dbExecute(con, "INSERT INTO visit_occurrence (visit_occurrence_id, person_id, visit_concept_id, visit_start_date, visit_end_date, visit_type_concept_id) VALUES (20, 2, 9201, DATE '2020-03-15', DATE '2020-03-18', 0)")
  DBI::dbExecute(con, "INSERT INTO measurement (measurement_id, person_id, measurement_concept_id, measurement_date, measurement_type_concept_id) VALUES (3, 3, 3004249, DATE '2020-04-14', 0)")
  list(con = con, path = db_path)
}

.re_run <- function(con, ...) suppressMessages(define_study_cohort(con, washin_days = 0, sample_stay_rule = "earliest",
                                                                   materialise = FALSE, ...))

test_that("survivors stays the default", {
  db <- .re_cdm()
  on.exit({ DBI::dbDisconnect(db$con, shutdown = TRUE); unlink(db$path) }, add = TRUE)
  df <- .re_run(db$con)
  expect_equal(sort(as.integer(df$subject_id)), c(2L, 3L))
  expect_equal(attr(df, "definition")$readmission_estimand, "survivors")
})

test_that("population keeps deaths in the window as non-readmissions", {
  db <- .re_cdm()
  on.exit({ DBI::dbDisconnect(db$con, shutdown = TRUE); unlink(db$path) }, add = TRUE)
  df <- .re_run(db$con, readmission_estimand = "population")
  expect_equal(sort(as.integer(df$subject_id)), c(1L, 2L, 3L, 5L))
  expect_equal(df$outcome_flag[df$subject_id == 1], 0)
  expect_equal(df$outcome_flag[df$subject_id == 2], 1)
  expect_true("death" %in% attr(df, "definition")$followup_evidence)
})

test_that("population needs a readmission outcome and a valid value", {
  db <- .re_cdm()
  on.exit({ DBI::dbDisconnect(db$con, shutdown = TRUE); unlink(db$path) }, add = TRUE)
  expect_error(.re_run(db$con, target_outcome = "mortality", readmission_estimand = "population"), "readmission_estimand")
  expect_error(.re_run(db$con, readmission_estimand = "everyone"), "readmission_estimand")
})
