# DQD concept-level checks from the bundled DQD 2.9.1 table: the same planted fixture and golden counts as
# tests/test_dqd_concept_level.py; .github/workflows/dqd-official.yml checks those counts against the official DataQualityDashboard.
dqdcl_path <- function(name) normalizePath(test_path("..", "fixtures", name), winslash = "/", mustWork = TRUE)
dqdcl_norm <- function(x) vapply(x, function(s) paste(trimws(strsplit(s, ",", fixed = TRUE)[[1]]), collapse = ","), "", USE.NAMES = FALSE)
dqdcl_checks <- c("plausibleGender", "plausibleGenderUseDescendants", "plausibleUnitConceptIds")

dqdcl_cdm <- function(env = parent.frame()) {
  db <- tempfile(fileext = ".duckdb")
  build_schema(db)
  con <- DBI::dbConnect(duckdb::duckdb(), dbdir = db)
  withr::defer({ DBI::dbDisconnect(con, shutdown = TRUE); unlink(db) }, envir = env)
  sql <- readLines(dqdcl_path("dqd_concept_level_fixture.sql"), warn = FALSE)
  sql <- paste(sql[!grepl("^\\s*--", sql)], collapse = "\n")
  for (st in strsplit(sql, ";", fixed = TRUE)[[1]]) if (nzchar(trimws(st))) DBI::dbExecute(con, st)
  con
}

dqdcl_rows <- function(res) Filter(function(r) r$check_name %in% dqdcl_checks, res$CheckResults)
dqdcl_key <- function(r) paste(r$check_name, r$cdm_table_name, dqdcl_norm(r$concept_id), sep = "|")

test_that("the bundled table matches its recorded source and parses into DQD's check counts", {
  dir <- normalizePath(test_path("..", "..", "inst", "extdata", "dqd"), mustWork = FALSE)
  if (!dir.exists(dir)) dir <- system.file("extdata", "dqd", package = "omopduckdb")
  meta <- jsonlite::read_json(file.path(dir, "source.json"))
  expect_equal(meta$version, "2.9.1")
  expect_true(file.exists(file.path(dir, "LICENSE-Apache-2.0.txt")))
  rows <- dqd_concept_level_table()
  expect_equal(as.list(table(vapply(rows, `[[`, "", "check_name"))),
               list(plausibleGender = 287L, plausibleGenderUseDescendants = 4L, plausibleUnitConceptIds = 181L))
  pain <- Filter(function(r) identical(r$concept_ids, 43055141), rows)[[1]]
  expect_length(pain$units, 0)
})

test_that("concept-level counts agree with the official DQD golden values", {
  res <- run_dqd_catalog(dqdcl_cdm(), today = as.Date("2024-01-01"))
  rows <- dqdcl_rows(res)
  expect_length(rows, 472)
  got <- stats::setNames(lapply(rows, function(r) c(r$num_violated_rows, r$num_denominator_rows)), vapply(rows, dqdcl_key, ""))
  gold <- utils::read.csv(dqdcl_path("dqd_concept_level_golden.csv"), colClasses = "character")
  for (i in seq_len(nrow(gold))) {
    k <- paste(gold$check_name[[i]], gold$cdm_table_name[[i]], dqdcl_norm(gold$concept_id[[i]]), sep = "|")
    expect_equal(got[[k]], c(as.integer(gold$num_violated_rows[[i]]), as.integer(gold$num_denominator_rows[[i]])), info = k)
  }
  others <- got[setdiff(names(got), paste(gold$check_name, gold$cdm_table_name, dqdcl_norm(gold$concept_id), sep = "|"))]
  expect_true(all(vapply(others, function(v) v[[2]] == 0, logical(1))))
  male <- Filter(function(r) dqdcl_key(r) == "plausibleGender|condition_occurrence|26662", rows)[[1]]
  expect_true(male$failed)
  expect_equal(male$check_level, "CONCEPT")
  expect_equal(male$check_origin, "DQD")
  expect_equal(male$threshold_value, 5)
  expect_equal(male$check_id, "CAT_PLAUSIBLEGENDER_CONDITION_OCCURRENCE_CONDITION_CONCEPT_ID_26662")
  ids <- vapply(res$CheckResults, `[[`, "", "check_id")
  expect_equal(anyDuplicated(ids), 0L)
})

test_that("concept-level checks can be switched off, restricted and need their prerequisites", {
  expect_length(dqdcl_rows(run_dqd_catalog(dqdcl_cdm(), today = as.Date("2024-01-01"), concept_level = FALSE)), 0)
  only <- dqdcl_rows(run_dqd_catalog(dqdcl_cdm(), today = as.Date("2024-01-01"), tables = "measurement"))
  expect_setequal(unique(vapply(only, `[[`, "", "check_name")), "plausibleUnitConceptIds")
  con <- dqdcl_cdm()
  DBI::dbExecute(con, "DROP TABLE concept_ancestor")
  names <- unique(vapply(dqdcl_rows(run_dqd_catalog(con, today = as.Date("2024-01-01"))), `[[`, "", "check_name"))
  expect_setequal(names, c("plausibleGender", "plausibleUnitConceptIds"))
  loose <- dqdcl_rows(run_dqd_catalog(dqdcl_cdm(), today = as.Date("2024-01-01"), concept_threshold_pct = 60))
  male <- Filter(function(r) dqdcl_key(r) == "plausibleGender|condition_occurrence|26662", loose)[[1]]
  expect_false(male$failed)
})

test_that("a bad reference table is refused", {
  src <- readLines(system.file("extdata", "dqd", "OMOP_CDMv5.4_Concept_Level.csv", package = "omopduckdb"), warn = FALSE)
  if (!length(src)) src <- readLines(file.path("..", "..", "inst", "extdata", "dqd", "OMOP_CDMv5.4_Concept_Level.csv"), warn = FALSE)
  head <- strsplit(src[[1]], ",", fixed = TRUE)[[1]]
  row_with <- function(...) {
    row <- stats::setNames(rep("", length(head)), head)
    row[c("cdmTableName", "cdmFieldName", "conceptId")] <- c("MEASUREMENT", "MEASUREMENT_CONCEPT_ID", "3004249")
    v <- list(...); row[names(v)] <- unlist(v)
    f <- tempfile(fileext = ".csv")
    writeLines(c(src[[1]], paste(row, collapse = ",")), f)
    f
  }
  expect_error(dqd_concept_level_table(row_with(plausibleGender = "Other")), "Male or Female")
  expect_error(dqd_concept_level_table(row_with(plausibleGender = "Male", conceptId = "abc")), "comma-separated")
  expect_error(dqd_concept_level_table(row_with(plausibleUnitConceptIdsThreshold = "5")), "no plausible units")
  expect_error(dqd_concept_level_table(row_with(plausibleGender = "Male", conceptId = "")), "no conceptId")
  short <- tempfile(fileext = ".csv")
  writeLines("cdmTableName,cdmFieldName", short)
  expect_error(dqd_concept_level_table(short), "missing column")
  expect_error(dqd_concept_level_table(tempfile(fileext = ".csv")), "not found")
})
