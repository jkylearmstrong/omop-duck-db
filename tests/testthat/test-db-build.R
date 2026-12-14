# Review item 47: the R ETL stamps the database it builds, and define_study_cohort() names an unknown build.
test_that("the R ETL writes a build stamp that check_database_build() reads as current", {
  db_path <- tempfile(fileext = ".duckdb")
  withr::defer(unlink(db_path))
  build_schema(db_path = db_path)
  utils::capture.output(etl_pcornet(source_dir = normalizePath(file.path(testthat::test_path(), "..", "fixtures", "pcornet_sample")),
                                    db_path = db_path))
  con <- DBI::dbConnect(duckdb::duckdb(), dbdir = db_path, read_only = TRUE)
  withr::defer(DBI::dbDisconnect(con, shutdown = TRUE))
  res <- check_database_build(con)
  expect_equal(res$status, "current")
  expect_equal(res$builder, "omop-duck-db")
  expect_length(res$stale_rules, 0)
  h <- read_build_history(con)
  expect_equal(h$event, "build")
  expect_equal(h$language, "R")
  expect_setequal(names(jsonlite::fromJSON(h$rules[[1]])), names(omopduckdb:::.stored_rules))
})

test_that("an unstamped or stale database is reported, and define_study_cohort warns once", {
  db_path <- tempfile(fileext = ".duckdb")
  withr::defer(unlink(db_path))
  build_schema(db_path = db_path)
  con <- DBI::dbConnect(duckdb::duckdb(), dbdir = db_path)
  withr::defer(DBI::dbDisconnect(con, shutdown = TRUE))
  expect_equal(check_database_build(con)$status, "unstamped")
  rm(list = ls(omopduckdb:::.build_warned), envir = omopduckdb:::.build_warned)
  # informational, not a warning (C510 review): a database built outside the package is expected to have no stamp
  expect_message(omopduckdb:::.warn_if_stale(con), "no omop-duck-db build stamp", class = "omopduckdb_build_note")
  rm(list = ls(omopduckdb:::.build_warned), envir = omopduckdb:::.build_warned)
  expect_no_warning(suppressMessages(omopduckdb:::.warn_if_stale(con)))
  expect_no_message(omopduckdb:::.warn_if_stale(con))  # once per database
  omopduckdb:::.record_build(con)
  DBI::dbExecute(con, "UPDATE omop_duck_db_build SET rules = '{\"drug_era_by_ingredient\": \"0.49.0\"}'")
  res <- check_database_build(con)
  expect_equal(res$status, "stale")
  expect_true("drug_era_by_ingredient" %in% res$stale_rules)
})
