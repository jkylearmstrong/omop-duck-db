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

test_that("the build note/warning is once per database file, each in-memory database is named, and it names 0.51.0 (items 56, 57)", {
  db_path <- tempfile(fileext = ".duckdb")
  withr::defer(unlink(db_path))
  build_schema(db_path = db_path)
  rm(list = ls(omopduckdb:::.build_warned), envir = omopduckdb:::.build_warned)
  a <- DBI::dbConnect(duckdb::duckdb(), dbdir = db_path, read_only = TRUE)
  # an unstamped database is a note (message of class omopduckdb_build_note), not a warning (C510 review)
  expect_message(omopduckdb:::.warn_if_stale(a), "package build before 0.51.0", class = "omopduckdb_build_note")
  DBI::dbDisconnect(a, shutdown = TRUE)
  b <- DBI::dbConnect(duckdb::duckdb(), dbdir = db_path, read_only = TRUE)
  expect_no_message(omopduckdb:::.warn_if_stale(b))  # a new connection to the same file: already named
  DBI::dbDisconnect(b, shutdown = TRUE)
  for (i in 1:2) {
    m <- DBI::dbConnect(duckdb::duckdb())
    DBI::dbExecute(m, "CREATE TABLE person (person_id BIGINT)")
    expect_message(omopduckdb:::.warn_if_stale(m), "no omop-duck-db build stamp", class = "omopduckdb_build_note")
    expect_no_message(omopduckdb:::.warn_if_stale(m))
    DBI::dbDisconnect(m, shutdown = TRUE)
  }
})

test_that("the R build stamp records the package's commit when it is known, never another repository's (item 55)", {
  sha <- omopduckdb:::.build_commit()
  expect_true(is.na(sha) || grepl("^[0-9a-f]{40}$", sha))
  src <- system.file(package = "omopduckdb")
  if (file.exists(file.path(src, ".git")) && nzchar(Sys.which("git"))) {
    expect_equal(sha, system2("git", c("-C", shQuote(src), "rev-parse", "HEAD"), stdout = TRUE))
  }
  withr::local_dir(tempdir())  # the working directory is never read
  expect_identical(omopduckdb:::.build_commit(), sha)
  con <- DBI::dbConnect(duckdb::duckdb())
  withr::defer(DBI::dbDisconnect(con, shutdown = TRUE))
  omopduckdb:::.record_build(con)
  expect_identical(read_build_history(con)$git_commit[[1]], sha)
})
