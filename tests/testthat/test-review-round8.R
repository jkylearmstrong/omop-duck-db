# Regression tests for the round-8 review (2026-12-08) of 0.47.0: F1 single-column 12-hour datetimes, F4 backend_parity
# identifiers. Mirrors tests/test_review_round8.py.

round8_macro_con <- function(env = parent.frame()) {
  con <- DBI::dbConnect(duckdb::duckdb(), ":memory:")
  withr::defer(DBI::dbDisconnect(con, shutdown = TRUE), envir = env)
  ddl <- readLines(system.file("extdata", "5.4", "duckdb", "OMOPCDM_duckdb_5.4_ddl.sql", package = "omopduckdb"))
  DBI::dbExecute(con, gsub(" NUMERIC ", " DOUBLE ", gsub("@cdmDatabaseSchema.", "", paste(ddl, collapse = "\n"), fixed = TRUE)))
  load_mapping_macros(con)
  con
}

round8_single_column <- c(
  "2020-03-01 4:15 PM" = "2020-03-01 16:15:00",
  "2020-03-01 12:05 AM" = "2020-03-01 00:05:00",
  "2020-03-01 12:15 PM" = "2020-03-01 12:15:00",
  "2020-03-01 4:15:09 pm" = "2020-03-01 16:15:09",
  "03/01/2020 4:15 PM" = "2020-03-01 16:15:00",
  "03/01/2020 11:59:59 PM" = "2020-03-01 23:59:59",
  "01JAN2020 4:15 PM" = "2020-01-01 16:15:00",
  "01JAN2020 4:15PM" = "2020-01-01 16:15:00"
)

round8_ts <- function(con, sql) format(DBI::dbGetQuery(con, sql)$x, "%Y-%m-%d %H:%M:%S")

test_that("F1: vectorized_strptime reads a single-column 12-hour datetime", {
  con <- DBI::dbConnect(duckdb::duckdb(), ":memory:")
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE))
  for (v in names(round8_single_column)) {
    lit <- paste0("'", v, "'")
    expect_equal(round8_ts(con, paste("SELECT", vectorized_strptime(lit), "AS x")), round8_single_column[[v]], info = v)
    expect_equal(round8_ts(con, paste("SELECT", vectorized_strptime(lit, "NULL"), "AS x")), round8_single_column[[v]], info = v)
  }
  install_vectorized_strptime(con)
  expect_equal(round8_ts(con, "SELECT vectorized_strptime('2020-03-01 4:15 PM', NULL) AS x"), "2020-03-01 16:15:00")
  # unchanged: split form and garbage
  expect_equal(round8_ts(con, paste("SELECT", vectorized_strptime("'2020-03-01'", "'4:15 PM'"), "AS x")), "2020-03-01 16:15:00")
  expect_true(is.na(DBI::dbGetQuery(con, paste("SELECT", vectorized_strptime("'garbage'"), "AS x"))$x))
})

test_that("F1: parse_omop_datetime keeps the time of a single-column datetime", {
  con <- round8_macro_con()
  q <- function(d, t = "NULL") round8_ts(con, sprintf("SELECT parse_omop_datetime(%s, %s) AS x", d, t))
  for (v in names(round8_single_column)) expect_equal(q(paste0("'", v, "'")), round8_single_column[[v]], info = v)
  expect_equal(q("'01JAN2020 16:15'"), "2020-01-01 16:15:00")
  # values that parsed before are unchanged
  expect_equal(q("'2020-03-01'", "'4:15 PM'"), "2020-03-01 16:15:00")
  expect_equal(q("'2020-03-01'"), "2020-03-01 00:00:00")
  expect_equal(q("'01JAN2020'"), "2020-01-01 00:00:00")
  expect_equal(q("'2020-03-01 16:15:00'"), "2020-03-01 16:15:00")
  expect_true(is.na(DBI::dbGetQuery(con, "SELECT parse_omop_datetime('garbage', NULL) AS x")$x))
})

test_that("F1: R and Python default datetime formats are the same list", {
  py <- file.path(testthat::test_path(), "..", "..", "python", "omop_etl", "datetime_utils.py")
  skip_if_not(file.exists(py), "Python sources not beside the R tests")
  src <- paste(readLines(py, warn = FALSE), collapse = "\n")
  block <- sub("\n\\).*", "", sub(".*DEFAULT_DATETIME_FORMATS: tuple\\[str, \\.\\.\\.\\] = \\(", "", src))
  py_fmts <- regmatches(block, gregexpr('"[^"]+"', block))[[1]]
  expect_equal(gsub('"', "", py_fmts), DEFAULT_DATETIME_FORMATS)
  for (shape in c("%Y-%m-%d", "%m/%d/%Y", "%d%b%Y")) {
    expect_true(all(paste(shape, c("%I:%M %p", "%I:%M:%S %p")) %in% DEFAULT_DATETIME_FORMATS), info = shape)
  }
})

test_that("F4: backend_parity refuses a dataset or table name that is not a plain identifier", {
  expect_error(omopduckdb:::.demo_sample_sql("p.d` WHERE 1=1; --", 10L, 0L), "project.dataset")
  expect_error(omopduckdb:::.demo_sample_sql("p.d.e", 10L, 0L), "project.dataset")
  expect_error(omopduckdb:::.demo_sample_sql("p`x.d", 10L, 0L), "project.dataset")
  expect_error(copy_demo_sample_from_bigquery("proj", dataset = "a.b; DROP TABLE x", db_path = tempfile(),
                                              runner = list(fetch = function(q) stop("must not run"))), "project.dataset")
  con <- DBI::dbConnect(duckdb::duckdb(), ":memory:")
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE))
  expect_error(omopduckdb:::.write_bq_frame(con, "person; DROP TABLE x", data.frame(a = 1L)), "Invalid table")
  expect_error(omopduckdb:::.write_bq_frame(con, "main.person", data.frame(a = 1L)), "Invalid table")
})

test_that("F2: the DQD catalog JSON carries package version and database identity, and no path", {
  dir <- tempfile("Some Named Site "); dir.create(dir); on.exit(unlink(dir, recursive = TRUE), add = TRUE)
  db <- file.path(dir, "Some Named Site.duckdb")
  utils::capture.output(build_schema(db_path = db))
  con <- DBI::dbConnect(duckdb::duckdb(), dbdir = db)
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE), add = TRUE, after = FALSE)
  out <- file.path(dir, "dqd.json")
  meta <- run_dqd_catalog(con, output_json = out)$Metadata
  expect_equal(meta$package_version, as.character(utils::packageVersion("omopduckdb")))
  expect_equal(meta$duckdb_version, as.character(utils::packageVersion("duckdb")))
  expect_match(meta$database_fingerprint, "^sha256:[0-9a-f]{64}$")
  expect_false(grepl("Some Named Site", paste(unlist(meta), collapse = " "), fixed = TRUE))
  expect_true(grepl("database_fingerprint", paste(readLines(out), collapse = "\n"), fixed = TRUE))
  expect_equal(run_dqd_full(con)$Metadata$database_fingerprint, meta$database_fingerprint)
  DBI::dbExecute(con, "INSERT INTO person (person_id, gender_concept_id, year_of_birth, race_concept_id, ethnicity_concept_id) VALUES (1, 8507, 1970, 8527, 38003564)")
  expect_false(identical(dqd_provenance(con)$database_fingerprint, meta$database_fingerprint))
})
