# External review of 2026-12-13 (commit a540d24): ETL re-run contract (F1), site_id in SQL text (F5), vocabulary load
# failures (F13), deterministic source de-duplication (F14), Laplace noise helper (F2), googledrive guard (F17).

sample_dir <- function() normalizePath(file.path(testthat::test_path(), "..", "fixtures", "pcornet_sample"))

n_rows <- function(db, table) {
  con <- DBI::dbConnect(duckdb::duckdb(), dbdir = db, read_only = TRUE)
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE))
  DBI::dbGetQuery(con, sprintf("SELECT count(*) AS n FROM %s", table))$n
}

test_that("a second full etl_pcornet run refuses unless overwrite = TRUE, and overwrite empties every ETL table", {
  db <- tempfile(fileext = ".duckdb")
  on.exit(unlink(db), add = TRUE)
  build_schema(db_path = db)
  utils::capture.output(etl_pcornet(sample_dir(), db, key_check = "ignore"))
  first <- vapply(c("person", "visit_occurrence", "device_exposure", "payer_plan_period", "cost"),
                  function(t) as.numeric(n_rows(db, t)), numeric(1))
  expect_gt(first[["person"]], 0)
  expect_error(utils::capture.output(etl_pcornet(sample_dir(), db, key_check = "ignore")),
               "already holds ETL output.*person.*overwrite = TRUE")
  expect_equal(as.numeric(n_rows(db, "person")), first[["person"]])

  con <- DBI::dbConnect(duckdb::duckdb(), dbdir = db)
  DBI::dbExecute(con, paste("INSERT INTO device_exposure (device_exposure_id, person_id, device_concept_id,",
                            "device_exposure_start_date, device_type_concept_id) VALUES (990001, 1, 0, DATE '2020-01-01', 32817)"))
  DBI::dbExecute(con, paste("INSERT INTO cost (cost_id, cost_event_id, cost_domain_id, cost_type_concept_id)",
                            "VALUES (990001, 1, 'Visit', 32817)"))
  DBI::dbDisconnect(con, shutdown = TRUE)
  utils::capture.output(etl_pcornet(sample_dir(), db, key_check = "ignore", overwrite = TRUE))
  again <- vapply(names(first), function(t) as.numeric(n_rows(db, t)), numeric(1))
  expect_equal(again, first)
})

test_that("site_id must be a whole number before it reaches SQL text", {
  sfx <- omopduckdb:::.site_suffix_sql
  expect_equal(sfx(3L), "-3")
  expect_equal(sfx(3), "-3")
  expect_equal(sfx("007"), "-007")
  for (bad in list("1'; DROP TABLE person; --", "x'y", "Site A", "", TRUE, 1.5, NA)) {
    expect_error(sfx(bad), "site_id must be a whole number")
  }
  db <- tempfile(fileext = ".duckdb")
  on.exit(unlink(db), add = TRUE)
  expect_error(etl_pcornet(sample_dir(), db, site_id = "1' OR '1'='1", disambiguate_patids = TRUE),
               "site_id must be a whole number")
})

test_that("a duplicated FACILITYID keeps the same row whatever the input order", {
  picks <- character(0)
  for (ord in list(c("A", "B"), c("B", "A"))) {
    src <- file.path(tempfile(), "src")
    dir.create(src, recursive = TRUE)
    file.copy(list.files(sample_dir(), full.names = TRUE), src)
    rows <- c(A = "F1,Clinic type A", B = "F1,Clinic type B")
    writeLines(c("FACILITYID,FACILITY_TYPE", rows[ord]), file.path(src, "facility.csv"))
    db <- tempfile(fileext = ".duckdb")
    build_schema(db_path = db)
    utils::capture.output(etl_pcornet(src, db, key_check = "ignore"))
    con <- DBI::dbConnect(duckdb::duckdb(), dbdir = db, read_only = TRUE)
    picks <- c(picks, DBI::dbGetQuery(con, "SELECT place_of_service_source_value AS p FROM care_site WHERE care_site_source_value = 'F1'")$p)
    DBI::dbDisconnect(con, shutdown = TRUE)
    unlink(db)
  }
  expect_length(unique(picks), 1L)
})

test_that("a partial vocabulary load warns and returns FALSE", {
  db <- tempfile(fileext = ".duckdb")
  on.exit(unlink(db), add = TRUE)
  build_schema(db_path = db)
  vocab <- tempfile()
  dir.create(vocab)
  writeLines("concept_id\tconcept_name", file.path(vocab, "CONCEPT.csv"))
  res <- NULL
  expect_warning(utils::capture.output(res <- load_vocabulary(vocab, db)), "vocabulary is incomplete")
  expect_false(res)
})

test_that("with_laplace_noise draws Laplace noise once, and refuses bad input", {
  con <- DBI::dbConnect(duckdb::duckdb())
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE), add = TRUE)
  DBI::dbExecute(con, "CREATE TABLE agg AS SELECT i AS cell, 1000000 AS n_patients FROM range(20000) t(i)")
  out <- with_laplace_noise(con, "agg", "n_patients", epsilon = 0.1, seed = 0.25)
  x <- DBI::dbGetQuery(con, sprintf("SELECT n_patients FROM %s ORDER BY cell", out))$n_patients - 1e6
  scale <- 10
  expect_lt(abs(mean(x)), 0.5)
  expect_lt(abs(mean(abs(x)) - scale), 0.5)
  expect_lt(abs(mean(x^2) - 2 * scale^2), 20)
  expect_lt(abs(mean(abs(x) > scale * log(20)) - 0.05), 0.01)
  expect_equal(DBI::dbGetQuery(con, sprintf("SELECT n_patients FROM %s ORDER BY cell", out))$n_patients - 1e6, x)
  expect_error(with_laplace_noise(con, "agg", "n_patients", epsilon = 0), "epsilon")
  expect_error(with_laplace_noise(con, "agg", character(0)), "count_columns")
  expect_error(with_laplace_noise(con, "agg", "nope"), "not in agg")
  expect_error(with_laplace_noise(con, "agg; DROP TABLE agg", "n_patients"))
})

test_that("gdrive helpers name the missing googledrive package", {
  src <- paste(deparse(body(gdrive_upload_snapshot)), collapse = "\n")
  expect_match(src, ".require_packages(\"googledrive\"", fixed = TRUE)
  src <- paste(deparse(body(gdrive_download_latest)), collapse = "\n")
  expect_match(src, ".require_packages(\"googledrive\"", fixed = TRUE)
})
