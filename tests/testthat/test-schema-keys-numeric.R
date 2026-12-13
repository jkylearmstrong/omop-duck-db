# Pre-1.0 schema checks (R side of tests/test_schema_keys_numeric.py): the keys/indexes opt-in on loaded data, and
# the NUMERIC -> DOUBLE rewrite in build_schema(). The CI job `schema-keys-numeric` runs this file on its own.

ddl_file <- function(name) {
  system.file("extdata", "5.4", "duckdb", paste0("OMOPCDM_duckdb_5.4_", name, ".sql"), package = "omopduckdb")
}

active_sql <- function(name) {
  txt <- paste(readLines(ddl_file(name), warn = FALSE), collapse = "\n")
  txt <- gsub("/\\*.*?\\*/", "", txt, perl = TRUE)
  lines <- strsplit(txt, "\n", fixed = TRUE)[[1]]
  lines[!grepl("^\\s*--", lines)]
}

expected_pk <- function() sum(lengths(regmatches(active_sql("primary_keys"), gregexpr("(?i)\\bPRIMARY\\s+KEY\\b", active_sql("primary_keys"), perl = TRUE))))
expected_idx <- function() sum(grepl("(?i)^\\s*CREATE\\s+INDEX\\b", active_sql("indices"), perl = TRUE))

key_counts <- function(db) {
  con <- DBI::dbConnect(duckdb::duckdb(), dbdir = db, read_only = TRUE)
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE))
  c(
    pk = DBI::dbGetQuery(con, "SELECT count(*) AS n FROM duckdb_constraints() WHERE constraint_type = 'PRIMARY KEY'")$n,
    idx = DBI::dbGetQuery(con, "SELECT count(*) AS n FROM duckdb_indexes()")$n
  )
}

fixture_dir <- function() normalizePath(file.path(testthat::test_path(), "..", "fixtures", "pcornet_sample"))

test_that("the CDM DDL files carry 28 primary keys and 70 active indices", {
  expect_equal(expected_pk(), 28)
  expect_equal(expected_idx(), 70)
})

test_that("keys on, before or after the ETL, applies every key and index and loads the same rows", {
  plain <- tempfile(fileext = ".duckdb")
  before <- tempfile(fileext = ".duckdb")
  after <- tempfile(fileext = ".duckdb")
  on.exit(unlink(c(plain, before, after)))

  build_schema(db_path = plain)
  etl_pcornet(source_dir = fixture_dir(), db_path = plain, key_check = "ignore")

  build_schema(db_path = before, keys = TRUE)
  etl_pcornet(source_dir = fixture_dir(), db_path = before, key_check = "ignore")

  build_schema(db_path = after)
  etl_pcornet(source_dir = fixture_dir(), db_path = after, key_check = "ignore")
  build_schema(db_path = after, keys = TRUE)

  expect_equal(unname(key_counts(plain)), c(0, 0))
  expect_equal(unname(key_counts(before)), c(expected_pk(), expected_idx()))
  expect_equal(unname(key_counts(after)), c(expected_pk(), expected_idx()))

  con <- DBI::dbConnect(duckdb::duckdb())
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE), add = TRUE)
  DBI::dbExecute(con, sprintf("ATTACH '%s' AS a (READ_ONLY)", gsub("\\\\", "/", plain)))
  for (other in c(before, after)) {
    DBI::dbExecute(con, sprintf("ATTACH '%s' AS b (READ_ONLY)", gsub("\\\\", "/", other)))
    tables <- DBI::dbGetQuery(con, "SELECT table_name FROM duckdb_tables() WHERE database_name = 'a' ORDER BY table_name")$table_name
    expect_true(all(c("person", "measurement") %in% tables))
    for (t in setdiff(tables, c("cdm_source", "omop_duck_db_build"))) {
      n <- DBI::dbGetQuery(con, sprintf(
        "SELECT (SELECT count(*) FROM (SELECT * FROM a.%1$s EXCEPT ALL SELECT * FROM b.%1$s)) +
                (SELECT count(*) FROM (SELECT * FROM b.%1$s EXCEPT ALL SELECT * FROM a.%1$s)) AS n", t))$n
      expect_equal(n, 0, info = paste(basename(other), t))
    }
    DBI::dbExecute(con, "DETACH b")
  }
  expect_gt(DBI::dbGetQuery(con, "SELECT count(*) AS n FROM a.person")$n, 0)
})

test_that("primary keys are enforced once keys are on", {
  db <- tempfile(fileext = ".duckdb")
  on.exit(unlink(db))
  build_schema(db_path = db, keys = TRUE)
  etl_pcornet(source_dir = fixture_dir(), db_path = db, key_check = "ignore")
  con <- DBI::dbConnect(duckdb::duckdb(), dbdir = db)
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE), add = TRUE)
  expect_error(DBI::dbExecute(con, "INSERT INTO person SELECT * FROM person LIMIT 1"))
})

test_that("every NUMERIC column in the CDM DDL is built as DOUBLE", {
  lines <- active_sql("ddl")
  tbl <- NA_character_
  numeric_cols <- character()
  for (ln in lines) {
    m <- regmatches(ln, regexec("(?i)CREATE\\s+TABLE\\s+(?:@cdmDatabaseSchema\\.)?(\\w+)", ln, perl = TRUE))[[1]]
    if (length(m)) {
      tbl <- tolower(m[2])
      next
    }
    m <- regmatches(ln, regexec("(?i)^\\s*(\\w+)\\s+NUMERIC\\b", ln, perl = TRUE))[[1]]
    if (length(m) && !is.na(tbl)) numeric_cols <- c(numeric_cols, paste(tbl, tolower(m[2]), sep = "."))
  }
  expect_length(numeric_cols, 25)
  expect_true("measurement.value_as_number" %in% numeric_cols)

  db <- tempfile(fileext = ".duckdb")
  on.exit(unlink(db))
  build_schema(db_path = db)
  con <- DBI::dbConnect(duckdb::duckdb(), dbdir = db, read_only = TRUE)
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE), add = TRUE)
  cols <- DBI::dbGetQuery(con, "SELECT table_name || '.' || column_name AS col, data_type FROM information_schema.columns WHERE table_schema = 'main'")
  types <- stats::setNames(cols$data_type, cols$col)
  expect_true(all(types[numeric_cols] == "DOUBLE"))
  expect_false(any(startsWith(cols$data_type, "DECIMAL")))
})

test_that("measurement values round-trip exactly as DOUBLE (a bare NUMERIC would round them)", {
  vals <- c("7.2", "0.1234", "0.000001", "1e-12", "3.141592653589793", "-12.5", "98.6", "140.25", "0.05",
            "123456789.123456", "4.4567", "2.5e300")
  db <- tempfile(fileext = ".duckdb")
  on.exit(unlink(db))
  build_schema(db_path = db)
  con <- DBI::dbConnect(duckdb::duckdb(), dbdir = db)
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE), add = TRUE)
  DBI::dbWriteTable(con, "src_txt", data.frame(i = seq_along(vals), txt = vals), temporary = TRUE)
  DBI::dbExecute(con, "INSERT INTO measurement (measurement_id, person_id, measurement_concept_id, measurement_date,
                         measurement_type_concept_id, value_as_number)
                       SELECT i, 1, 0, DATE '2024-01-01', 0, TRY_CAST(txt AS DOUBLE) FROM src_txt")
  got <- DBI::dbGetQuery(con, "SELECT measurement_id, value_as_number FROM measurement ORDER BY measurement_id")
  # Same double as R parses from the text (tolerance only for R's own strtod; DECIMAL(18,3) would be off by up to 5e-4).
  expect_equal(got$value_as_number, as.numeric(vals), tolerance = 1e-14)
  expect_equal(got$value_as_number[c(2, 3, 11)], c(0.1234, 0.000001, 4.4567), tolerance = 0)

  DBI::dbExecute(con, "CREATE TEMP TABLE bare (x NUMERIC)")
  DBI::dbExecute(con, "INSERT INTO bare VALUES (0.1234)")
  expect_equal(DBI::dbGetQuery(con, "SELECT typeof(x) AS t FROM bare")$t, "DECIMAL(18,3)")
  expect_equal(as.numeric(DBI::dbGetQuery(con, "SELECT x FROM bare")$x), 0.123)
})
