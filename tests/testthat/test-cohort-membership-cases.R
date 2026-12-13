# Expected cohort membership, one person per rule edge (validation checklist M3a). Same case file and settings as
# tests/test_cohort_membership_cases.py. validation/ is not in the built package, so R CMD check skips this file;
# it runs from a source checkout.

.membership_cases_path <- function() testthat::test_path("..", "..", "validation", "fixtures", "cohort_membership_cases.csv")

test_that("define_study_cohort gives the expected membership for every case", {
  path <- .membership_cases_path()
  skip_if_not(file.exists(path), "validation/ case file not available (built package)")
  skip_if_not_installed("duckdb")
  cases <- utils::read.csv(path, colClasses = "character")
  db <- tempfile(fileext = ".duckdb")
  suppressMessages(capture.output(build_schema(db)))
  con <- DBI::dbConnect(duckdb::duckdb(), dbdir = db)
  on.exit({
    DBI::dbDisconnect(con, shutdown = TRUE)
    unlink(db)
  }, add = TRUE)
  vid <- 0
  for (pid in seq_len(nrow(cases))) {
    cs <- cases[pid, ]
    b <- as.integer(strsplit(cs$birth_date, "-")[[1]])
    DBI::dbExecute(con, sprintf("INSERT INTO person (person_id, gender_concept_id, year_of_birth, month_of_birth, day_of_birth, race_concept_id, ethnicity_concept_id) VALUES (%d, 8507, %d, %d, %d, 8527, 38003564)", pid, b[1], b[2], b[3]))
    DBI::dbExecute(con, sprintf("INSERT INTO observation_period (observation_period_id, person_id, observation_period_start_date, observation_period_end_date, period_type_concept_id) VALUES (%d, %d, DATE '%s', DATE '2020-12-31', 32817)", pid, pid, cs$obs_start))
    for (v in strsplit(cs$visits, ";")[[1]]) {
      p <- strsplit(v, ":")[[1]]
      vid <- vid + 1
      disch <- if (length(p) > 3) p[4] else "NULL"
      disch_src <- if (length(p) > 4) sprintf("'%s'", p[5]) else "NULL"
      DBI::dbExecute(con, sprintf("INSERT INTO visit_occurrence (visit_occurrence_id, person_id, visit_concept_id, visit_start_date, visit_end_date, visit_type_concept_id, discharged_to_concept_id, discharged_to_source_value) VALUES (%d, %d, %s, DATE '%s', DATE '%s', 32827, %s, %s)", vid, pid, p[1], p[2], p[3], disch, disch_src))
    }
    if (nzchar(cs$death_date)) {
      DBI::dbExecute(con, sprintf("INSERT INTO death (person_id, death_date, death_type_concept_id) VALUES (%d, DATE '%s', 32817)", pid, cs$death_date))
    }
    if (nzchar(cs$evidence_date)) {
      DBI::dbExecute(con, sprintf("INSERT INTO measurement (measurement_id, person_id, measurement_concept_id, measurement_date, measurement_type_concept_id) VALUES (%d, %d, 3004249, DATE '%s', 32817)", pid, pid, cs$evidence_date))
    }
  }
  # the study protocol's cohort (Python omop_etl.study_run.PROTOCOL_COHORT_PARAMS) without the diabetes rules, earliest stay
  res <- suppressWarnings(define_study_cohort(con, visit_type = c(9201, 262), min_age = 18, min_los_days = 1, washin_days = 365,
                                              followup_days = 30, require_verified_followup = TRUE,
                                              target_outcome = "all_cause_readmission", outcome_visit_type = c(9201, 262),
                                              transfer_discharge_concept_ids = 8717, still_in_hospital_status = "SH",
                                              sample_stay_rule = "earliest", materialise = FALSE))
  for (pid in seq_len(nrow(cases))) {
    cs <- cases[pid, ]
    row <- res[res$subject_id == pid, , drop = FALSE]
    if (cs$expected_included == "0") {
      expect_equal(nrow(row), 0L, info = paste(cs$case_id, cs$what_it_checks))
      next
    }
    expect_equal(nrow(row), 1L, info = paste(cs$case_id, cs$what_it_checks))
    if (nrow(row) != 1L) next
    expect_equal(format(as.Date(row$cohort_start_date)), cs$expected_index_start, info = cs$case_id)
    expect_equal(as.integer(row$outcome_flag), as.integer(cs$expected_outcome), info = cs$case_id)
    got <- if (is.na(row$outcome_date)) "" else format(as.Date(row$outcome_date))
    expect_equal(got, cs$expected_outcome_date, info = cs$case_id)
  }
})
