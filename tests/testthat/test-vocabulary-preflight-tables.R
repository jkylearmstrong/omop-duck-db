# vocabulary_preflight() must not pass when a clinical table is missing, empty or unreadable (it returned passed = TRUE).
tables <- c(drug_exposure = "drug_concept_id", condition_occurrence = "condition_concept_id", measurement = "measurement_concept_id")

preflight_con <- function(skip = character(), empty = character(), unreadable = character()) {
  con <- DBI::dbConnect(duckdb::duckdb())
  DBI::dbExecute(con, "CREATE TABLE concept (concept_id INTEGER, vocabulary_id VARCHAR)")
  DBI::dbExecute(con, "INSERT INTO concept VALUES (1, 'LOINC')")
  DBI::dbExecute(con, "CREATE TABLE concept_ancestor (ancestor_concept_id INTEGER, descendant_concept_id INTEGER)")
  for (t in setdiff(names(tables), skip)) {
    DBI::dbExecute(con, sprintf("CREATE TABLE %s (%s INTEGER, drug_type_concept_id INTEGER)", t,
                                if (t %in% unreadable) "other_column" else tables[[t]]))
    if (!t %in% empty) DBI::dbExecute(con, sprintf("INSERT INTO %s VALUES (1, 38000177)", t))
  }
  con
}

run_preflight_on <- function(..., required_tables = names(tables)) {
  con <- preflight_con(...)
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE))
  vocabulary_preflight(con, required = "LOINC", fail_fast = FALSE, required_tables = required_tables)
}

test_that("a complete database passes", {
  expect_true(run_preflight_on()$passed)
})

test_that("a table that was not checked fails, unless the site says it is not needed", {
  text <- c(skip = "is missing", empty = "is empty", unreadable = "could not be read")
  for (t in names(tables)) for (how in names(text)) {
    arg <- stats::setNames(list(t), how)
    r <- do.call(run_preflight_on, arg)
    expect_false(r$passed, info = paste(t, how))
    expect_length(r$issues, 1L)
    expect_match(r$issues, paste0(t, ".*", text[[how]]))
    expect_true(do.call(run_preflight_on, c(arg, list(required_tables = setdiff(names(tables), t))))$passed, info = paste(t, how))
  }
})

test_that("fail_fast stops, and an unknown table name is refused", {
  con <- preflight_con(skip = names(tables))
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE))
  expect_error(vocabulary_preflight(con, required = "LOINC"), "drug_exposure.*is missing")
  expect_error(vocabulary_preflight(con, required = "LOINC", required_tables = "mesurement"), "unknown table")
})
