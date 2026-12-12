test_that("omop_connect_lakehouse registers views over mock lakehouse tables", {
  tmp_dir <- tempfile(pattern = "lake_")
  dir.create(tmp_dir)
  person_dir <- file.path(tmp_dir, "person")
  dir.create(person_dir)

  on.exit({
    unlink(tmp_dir, recursive = TRUE)
  }, add = TRUE)

  df1 <- data.frame(
    person_id = c(1L, 2L),
    gender_concept_id = c(8507L, 8532L),
    year_of_birth = c(1980L, 1990L)
  )

  init_con <- DBI::dbConnect(duckdb::duckdb(), dbdir = ":memory:")
  duckdb::duckdb_register(init_con, "df1", df1)
  parquet_path <- file.path(person_dir, "part-0.parquet")
  parquet_path <- gsub("\\\\", "/", parquet_path)
  DBI::dbExecute(init_con, sprintf("COPY df1 TO '%s' (FORMAT PARQUET);", parquet_path))
  DBI::dbDisconnect(init_con, shutdown = TRUE)

  con <- omop_connect_lakehouse(
    lake_uri = tmp_dir,
    format = "delta",
    tables = c("person")
  )
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE), add = TRUE)

  res_v <- DBI::dbGetQuery(con, "SELECT * FROM v_person ORDER BY person_id")
  expect_equal(nrow(res_v), 2L)
  expect_equal(res_v$person_id, c(1L, 2L))

  res_bare <- DBI::dbGetQuery(con, "SELECT count(*) AS n FROM person")
  expect_equal(res_bare$n, 2L)
  # a plain parquet directory must not try to install or load the delta extension: a failed load crashes the R session
  # (intermittent segfault on disconnect, reproduced on Windows), which is what this test used to risk
  ext <- DBI::dbGetQuery(con, "SELECT loaded FROM duckdb_extensions() WHERE extension_name = 'delta'")
  expect_false(isTRUE(ext$loaded))
})

test_that("omop_connect_lakehouse names what it cannot read and never reads a Delta table as plain parquet", {
  root <- withr::local_tempdir()
  dir.create(file.path(root, "person"))
  init <- DBI::dbConnect(duckdb::duckdb())
  DBI::dbExecute(init, sprintf("COPY (SELECT 1 AS person_id) TO '%s/person/part-0.parquet' (FORMAT PARQUET)", gsub("\\\\", "/", root)))
  DBI::dbDisconnect(init, shutdown = TRUE)
  expect_warning(con <- omop_connect_lakehouse(root, "parquet"), "observation_period, visit_occurrence")
  expect_equal(DBI::dbGetQuery(con, "SELECT person_id FROM person")$person_id, 1L)
  DBI::dbDisconnect(con, shutdown = TRUE)
  expect_error(omop_connect_lakehouse(root, "parquet", tables = c("person", "measurement")), "No readable data for measurement")
  expect_error(omop_connect_lakehouse(root, tables = "person", s3_options = list(acces_key = "x")), "Unknown S3 option 'acces_key'")
  # the files of a Delta table include rows it has deleted: without the extension that is an error, not a fallback
  dir.create(file.path(root, "person", "_delta_log"))
  local_mocked_bindings(.lake_load_extension = function(con, name) stop("no network"))
  expect_error(omop_connect_lakehouse(root, "delta", tables = "person"), "extension could not be loaded")
})
