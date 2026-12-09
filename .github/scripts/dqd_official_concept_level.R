# Runs the official DataQualityDashboard (2.9.1) concept-level checks on the planted fixture
# (tests/fixtures/dqd_concept_level_fixture.sql) and compares every result with
#   1. the golden counts in tests/fixtures/dqd_concept_level_golden.csv (which the package's own tests also assert), and
#   2. omopduckdb::run_dqd_catalog() on the same file (all 472 concept-level checks, violated rows and denominators).
# Synthetic data only; runs in well under a minute after the packages are installed.
# Usage (repository root): Rscript .github/scripts/dqd_official_concept_level.R [output-folder]
args <- commandArgs(trailingOnly = TRUE)
out_dir <- if (length(args)) args[[1]] else file.path(tempdir(), "dqd-official")
dir.create(out_dir, showWarnings = FALSE, recursive = TRUE)
pkgload::load_all(".", quiet = TRUE)
stopifnot(utils::packageVersion("DataQualityDashboard") == "2.9.1")

db <- file.path(out_dir, "dqd_concept_level_fixture.duckdb")
unlink(db)
build_schema(db)
con <- DBI::dbConnect(duckdb::duckdb(), dbdir = db)
sql <- readLines("tests/fixtures/dqd_concept_level_fixture.sql", warn = FALSE)
sql <- paste(sql[!grepl("^\\s*--", sql)], collapse = "\n")
for (st in strsplit(sql, ";", fixed = TRUE)[[1]]) if (nzchar(trimws(st))) DBI::dbExecute(con, st)
ours <- Filter(function(r) identical(r$check_level, "CONCEPT"), run_dqd_catalog(con, today = as.Date("2024-01-01"))$CheckResults)
DBI::dbDisconnect(con, shutdown = TRUE)

checks <- c("plausibleGender", "plausibleGenderUseDescendants", "plausibleUnitConceptIds")
cd <- DatabaseConnector::createConnectionDetails(dbms = "duckdb", server = db)
res <- DataQualityDashboard::executeDqChecks(
  connectionDetails = cd, cdmDatabaseSchema = "main", resultsDatabaseSchema = "main", vocabDatabaseSchema = "main",
  cdmSourceName = "dqd concept-level fixture", cdmVersion = "5.4", numThreads = 1, outputFolder = out_dir,
  outputFile = "dqd_official_concept_level.json", writeToTable = FALSE, checkLevels = "CONCEPT", checkNames = checks,
  verboseMode = FALSE)
cr <- res$CheckResults
norm <- function(x) vapply(as.character(x), function(s) paste(trimws(strsplit(s, ",", fixed = TRUE)[[1]]), collapse = ","), "", USE.NAMES = FALSE)
key <- function(check, tbl, ids) paste(check, tolower(tbl), norm(ids), sep = "|")

errs <- cr[!is.na(cr$isError) & cr$isError == 1, , drop = FALSE]
if (nrow(errs)) {
  print(errs[, intersect(c("checkName", "cdmTableName", "conceptId", "error"), names(errs))])
  stop(nrow(errs), " official DQD checks errored", call. = FALSE)
}
off <- stats::setNames(Map(function(v, d) c(as.numeric(v), as.numeric(d)), cr$numViolatedRows, cr$numDenominatorRows),
                       key(cr$checkName, cr$cdmTableName, cr$conceptId))
ourk <- stats::setNames(lapply(ours, function(r) c(r$num_violated_rows, r$num_denominator_rows)),
                        vapply(ours, function(r) key(r$check_name, r$cdm_table_name, r$concept_id), ""))
cat(sprintf("official DQD: %d concept-level checks; omopduckdb: %d\n", length(off), length(ourk)))

problems <- character()
if (!setequal(names(off), names(ourk))) {
  problems <- c(problems, sprintf("only in DQD: %s", paste(head(setdiff(names(off), names(ourk)), 10), collapse = "; ")),
                sprintf("only in omopduckdb: %s", paste(head(setdiff(names(ourk), names(off)), 10), collapse = "; ")))
}
for (k in intersect(names(off), names(ourk))) {
  if (!isTRUE(all.equal(unname(off[[k]]), unname(as.numeric(ourk[[k]]))))) {
    problems <- c(problems, sprintf("%s: DQD %s, omopduckdb %s", k, paste(off[[k]], collapse = "/"), paste(ourk[[k]], collapse = "/")))
  }
}
gold <- utils::read.csv("tests/fixtures/dqd_concept_level_golden.csv", colClasses = "character")
for (i in seq_len(nrow(gold))) {
  k <- key(gold$check_name[[i]], gold$cdm_table_name[[i]], gold$concept_id[[i]])
  want <- as.numeric(c(gold$num_violated_rows[[i]], gold$num_denominator_rows[[i]]))
  got <- off[[k]]
  cat(sprintf("%-75s golden %s  DQD %s\n", k, paste(want, collapse = "/"), if (is.null(got)) "missing" else paste(got, collapse = "/")))
  if (is.null(got) || !isTRUE(all.equal(unname(got), want))) problems <- c(problems, sprintf("golden %s differs from DQD", k))
}
if (length(problems)) {
  writeLines(problems)
  stop(length(problems), " difference(s) between the official DQD and omopduckdb", call. = FALSE)
}
cat("official DQD 2.9.1 and omopduckdb agree on every concept-level check\n")
