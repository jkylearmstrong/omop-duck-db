# Review 2026-12-13 (second review), finding 4: HbA1c values are put on the NGSP % scale before the 6.5 threshold of the
# diabetes phenotype. Same cases as tests/test_hba1c_units.py (see its docstring for the rules).

.hba1c_cohort <- function(rows) {
  db_path <- tempfile(fileext = ".duckdb")
  suppressMessages(build_schema(db_path))
  con <- DBI::dbConnect(duckdb::duckdb(), dbdir = db_path)
  on.exit({ DBI::dbDisconnect(con, shutdown = TRUE); unlink(db_path) }, add = TRUE)
  q <- function(x) if (is.na(x)) "NULL" else if (is.character(x)) sprintf("'%s'", x) else as.character(x)
  for (r in rows) {
    pid <- r[[1]]
    DBI::dbExecute(con, sprintf("INSERT INTO person (person_id, gender_concept_id, year_of_birth, race_concept_id, ethnicity_concept_id) VALUES (%d, 8507, 1960, 0, 0)", pid))
    DBI::dbExecute(con, sprintf("INSERT INTO observation_period (observation_period_id, person_id, observation_period_start_date, observation_period_end_date, period_type_concept_id) VALUES (%d, %d, DATE '2015-01-01', DATE '2022-01-01', 0)", pid, pid))
    DBI::dbExecute(con, sprintf("INSERT INTO visit_occurrence (visit_occurrence_id, person_id, visit_concept_id, visit_start_date, visit_end_date, visit_type_concept_id) VALUES (%d, %d, 9201, DATE '2020-03-01', DATE '2020-03-05', 0)", pid, pid))
    DBI::dbExecute(con, sprintf(paste0(
      "INSERT INTO measurement (measurement_id, person_id, measurement_concept_id, measurement_date, value_as_number, ",
      "measurement_type_concept_id, unit_concept_id, unit_source_value, measurement_source_value) ",
      "VALUES (%d, %d, %s, DATE '2020-01-01', %s, 0, %s, %s, %s)"),
      pid, pid, q(r[[2]]), q(r[[3]]), q(r[[4]]), q(r[[5]]), q(r[[6]])))
  }
  out <- suppressWarnings(suppressMessages(build_ederri_diabetes_cohort(con, materialise = FALSE)))
  sort(as.integer(out$subject_id))
}

IFCC <- 40762352L; NGSP <- 3004410L; MASS_VOL <- 3034639L; PCT <- 8554L; MMOL_MOL <- 9579L; G_DL <- 8713L

test_that("equivalent % and mmol/mol results classify the same", {
  rows <- list(list(1L, NGSP, 6.5, PCT, "%", NA), list(2L, IFCC, 48, MMOL_MOL, "mmol/mol", NA),
               list(3L, NGSP, 6.0, PCT, "%", NA), list(4L, IFCC, 42, MMOL_MOL, "mmol/mol", NA),
               list(5L, IFCC, 40, MMOL_MOL, "mmol/mol", NA))
  expect_equal(.hba1c_cohort(rows), c(1L, 2L))
})

test_that("mmol/mol is read from unit text or from LOINC 59261-8 alone", {
  rows <- list(list(1L, IFCC, 40, 0L, "mmol/mol", NA), list(2L, IFCC, 40, NA, NA, NA),
               list(3L, 0L, 40, NA, NA, "59261-8"), list(4L, IFCC, 53, NA, NA, NA),
               list(5L, NGSP, 40, MMOL_MOL, NA, NA))
  expect_equal(.hba1c_cohort(rows), 4L)
})

test_that("unconvertible units are not used", {
  rows <- list(list(1L, MASS_VOL, 7, G_DL, "g/dL", NA), list(2L, NGSP, 7, 0L, "mg/g", NA), list(3L, NGSP, 7, PCT, "%", NA))
  expect_equal(.hba1c_cohort(rows), 3L)
})

test_that("unitless values keep the legacy % reading only up to 20", {
  rows <- list(list(1L, NGSP, 7, NA, NA, NA), list(2L, NGSP, 48, 0L, "", NA),
               list(3L, MASS_VOL, 7, NA, NA, NA), list(4L, 0L, 7.2, NA, NA, "HbA1c"))
  expect_equal(.hba1c_cohort(rows), c(1L, 3L, 4L))
})

test_that("percent unit text variants", {
  rows <- list(list(1L, NGSP, 6.6, 0L, "% of total Hgb", NA), list(2L, NGSP, 6.6, 0L, "PERCENT", NA),
               list(3L, NGSP, 6.4, 0L, "%", NA))
  expect_equal(.hba1c_cohort(rows), c(1L, 2L))
})

# PCORnet null codes in unit_source_value (C500 follow-up to F4): NI and UN read as no unit; OT read as no unit only up to 20.
test_that("NI and UN units are read as no unit", {
  for (code in c("NI", "UN", "ni", " UN ")) {
    rows <- list(list(1L, NGSP, 7, 0L, code, NA), list(2L, NGSP, 19.5, NA, code, NA), list(3L, NGSP, 6.4, 0L, code, NA),
                 list(4L, NGSP, 48, 0L, code, NA), list(5L, IFCC, 53, 0L, code, NA))
    expect_equal(.hba1c_cohort(rows), c(1L, 2L, 5L), info = code)
  }
})

test_that("OT unit is read as no unit only up to 20", {
  rows <- list(list(1L, NGSP, 6.5, 0L, "OT", NA), list(2L, NGSP, 20, 0L, "OT", NA), list(3L, NGSP, 20.5, 0L, "OT", NA),
               list(4L, IFCC, 53, 0L, "OT", NA), list(5L, NGSP, 6.4, 0L, "OT", NA))
  expect_equal(.hba1c_cohort(rows), c(1L, 2L))
})

test_that("null codes do not override a recorded % or mmol/mol unit", {
  rows <- list(list(1L, NGSP, 7, PCT, "NI", NA), list(2L, IFCC, 53, MMOL_MOL, "OT", NA), list(3L, NGSP, 7, 0L, "NIL", NA))
  expect_equal(.hba1c_cohort(rows), c(1L, 2L))
})
