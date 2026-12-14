test_that("load_vocabulary loads a small vocab bundle", {
  db_path <- tempfile(fileext = ".duckdb")
  on.exit(unlink(db_path))
  vocab_dir <- file.path(testthat::test_path(), "testdata", "tiny_vocab")

  build_schema(db_path = db_path)
  ok <- load_vocabulary(vocab_dir = vocab_dir, db_path = db_path)
  expect_true(ok)

  con <- DBI::dbConnect(duckdb::duckdb(), dbdir = db_path, read_only = TRUE)
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE), add = TRUE)
  concepts <- DBI::dbGetQuery(con, "SELECT concept_code FROM concept ORDER BY concept_code")
  expect_equal(concepts$concept_code, c("FAKE001", "FAKE002"))
})

test_that("load_vocabulary rolls back a table with a NOT NULL violation, leaving prior data intact", {
  db_path <- tempfile(fileext = ".duckdb")
  on.exit(unlink(db_path))

  build_schema(db_path = db_path)
  load_vocabulary(vocab_dir = file.path(testthat::test_path(), "testdata", "tiny_vocab"), db_path = db_path)

  ok <- suppressWarnings(load_vocabulary(
    vocab_dir = file.path(testthat::test_path(), "testdata", "tiny_vocab_bad"),
    db_path = db_path
  ))
  expect_false(ok)

  # DuckDB's Windows file lock can briefly outlive dbDisconnect(shutdown=TRUE)
  # until the R-level connection object is garbage collected.
  gc()
  con <- DBI::dbConnect(duckdb::duckdb(), dbdir = db_path, read_only = TRUE)
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE), add = TRUE)
  # The failed reload should have rolled back -- original 2 rows still present,
  # not the bad row and not an empty table.
  concepts <- DBI::dbGetQuery(con, "SELECT concept_code FROM concept ORDER BY concept_code")
  expect_equal(concepts$concept_code, c("FAKE001", "FAKE002"))
})

test_that("unnamed CPT4 concepts, also from a separate CONCEPT_CPT4.csv, are kept and named by code", {
  # README 'Vocabulary' (review item 41): the separate CPT4 file used INSERT OR REPLACE, which fails without keys (the default)
  for (keys in c(FALSE, TRUE)) {
    db_path <- tempfile(fileext = ".duckdb")
    vocab_dir <- tempfile("vocab")
    dir.create(vocab_dir)
    head <- paste("concept_id", "concept_name", "domain_id", "vocabulary_id", "concept_class_id", "standard_concept",
                  "concept_code", "valid_start_date", "valid_end_date", "invalid_reason", sep = "\t")
    writeLines(c(head, "2414397\t\tProcedure\tCPT4\tCPT4\tS\t99223\t19700101\t20991231\t"), file.path(vocab_dir, "CONCEPT.csv"))
    writeLines(c(head, "2414398\t\tProcedure\tCPT4\tCPT4\tS\t99232\t19700101\t20991231\t"), file.path(vocab_dir, "CONCEPT_CPT4.csv"))
    build_schema(db_path = db_path, keys = keys)
    utils::capture.output(ok <- load_vocabulary(vocab_dir = vocab_dir, db_path = db_path))
    expect_true(ok)
    gc()
    con <- DBI::dbConnect(duckdb::duckdb(), dbdir = db_path, read_only = TRUE)
    got <- DBI::dbGetQuery(con, "SELECT concept_code, concept_name FROM concept WHERE vocabulary_id = 'CPT4' ORDER BY 1")
    DBI::dbDisconnect(con, shutdown = TRUE)
    expect_equal(got$concept_code, c("99223", "99232"))
    expect_equal(got$concept_name, c("CPT4 99223", "CPT4 99232"))
    unlink(c(db_path, vocab_dir), recursive = TRUE)
  }
})

test_that("a CONCEPT_CPT4.csv row given twice loads once (review item 53)", {
  # without keys the concept loaded twice (doubling every join on it); with keys the whole file failed
  for (keys in c(FALSE, TRUE)) {
    db_path <- tempfile(fileext = ".duckdb")
    vocab_dir <- tempfile("vocab")
    dir.create(vocab_dir)
    head <- paste("concept_id", "concept_name", "domain_id", "vocabulary_id", "concept_class_id", "standard_concept",
                  "concept_code", "valid_start_date", "valid_end_date", "invalid_reason", sep = "\t")
    writeLines(c(head, "2414397\t\tProcedure\tCPT4\tCPT4\tS\t99223\t19700101\t20991231\t"), file.path(vocab_dir, "CONCEPT.csv"))
    writeLines(c(head,
                 "2414398\t\tProcedure\tCPT4\tCPT4\tS\t99232\t19700101\t20991231\t",
                 "2414398\t\tProcedure\tCPT4\tCPT4\tS\t99232\t19700101\t20991231\t",
                 "2414399\t\tProcedure\tCPT4\tCPT4\tS\t99233\t19700101\t20991231\t",
                 "2414399\tSubsequent hospital care\tProcedure\tCPT4\tCPT4\tS\t99233\t19700101\t20991231\t",
                 "2414397\t\tProcedure\tCPT4\tCPT4\tS\t99223\t19700101\t20991231\t"),
               file.path(vocab_dir, "CONCEPT_CPT4.csv"))
    build_schema(db_path = db_path, keys = keys)
    out <- utils::capture.output(ok <- load_vocabulary(vocab_dir = vocab_dir, db_path = db_path))
    expect_true(ok)
    expect_true(any(grepl("repeats 2 concept_id row", out)))
    gc()
    con <- DBI::dbConnect(duckdb::duckdb(), dbdir = db_path, read_only = TRUE)
    got <- DBI::dbGetQuery(con, "SELECT concept_id, concept_name FROM concept WHERE vocabulary_id = 'CPT4' ORDER BY 1")
    DBI::dbDisconnect(con, shutdown = TRUE)
    expect_equal(got$concept_id, c(2414397L, 2414398L, 2414399L))
    expect_equal(got$concept_name, c("CPT4 99223", "CPT4 99232", "Subsequent hospital care"))
    unlink(c(db_path, vocab_dir), recursive = TRUE)
  }
})
