# Snapshot R run_dqd on four databases and many options. Args: repo out.rds bad.sql
a <- commandArgs(TRUE); repo <- a[1]; out <- a[2]; bad <- paste(readLines(a[3]), collapse = "\n")
Sys.setenv(RENV_CONFIG_AUTOLOADER_ENABLED = "FALSE")
suppressMessages(pkgload::load_all(repo, quiet = TRUE, export_all = TRUE))
fx <- file.path(repo, "tests", "fixtures", "study_cohort_cdm")
mk <- function(kind) {
  path <- tempfile(fileext = ".duckdb")
  if (kind != "nothing") suppressMessages(capture.output(build_schema(path)))
  con <- DBI::dbConnect(duckdb::duckdb(), dbdir = path)
  if (kind == "fixture") for (t in c("person", "visit_occurrence", "death", "observation_period", "measurement", "condition_occurrence", "drug_exposure"))
    DBI::dbExecute(con, sprintf("INSERT INTO %s BY NAME SELECT * FROM read_csv('%s', header = true)", t, file.path(fx, paste0(t, ".csv"))))
  if (kind == "bad") for (q in strsplit(bad, ";\\s*\n")[[1]]) if (nzchar(trimws(gsub("--[^\n]*", "", q)))) DBI::dbExecute(con, q)
  con
}
opts <- list(list(), list(check_levels = "field"), list(check_levels = "TABLE"), list(check_levels = "CONCEPT"), list(check_levels = "temporal"),
             list(check_levels = c("TABLE", "BOGUS")), list(plausible_date_range = c("1900-01-01", "2025-12-31")),
             list(plausible_date_range = c(NA, "2019-06-01")), list(date_fail_threshold_pct = 30), list(observation_period_min = "1800-01-01"),
             list(cdm_version = "5.3"))
res <- list()
td <- tempfile(); dir.create(td)
for (kind in c("fixture", "bad", "empty", "nothing")) {
  con <- mk(kind)
  oo <- c(opts, list(list(output_json = file.path(td, kind, "sub", "dqd.json"))))
  for (i in seq_along(oo)) {
    w <- character(0)
    r <- withCallingHandlers(tryCatch({
      x <- do.call(run_dqd, c(list(con), oo[[i]])); x$Metadata$execution_timestamp <- "<ts>"; list("ok", x)
    }, error = function(e) list("err", conditionMessage(e))), warning = function(x) { w <<- c(w, conditionMessage(x)); invokeRestart("muffleWarning") })
    if (!is.null(oo[[i]]$output_json)) { j <- jsonlite::read_json(oo[[i]]$output_json); j$Metadata$execution_timestamp <- "<ts>"; r <- c(r, list(j)) }
    res[[paste0(kind, i)]] <- list(r, w)
  }
  DBI::dbDisconnect(con, shutdown = TRUE)
}
saveRDS(res, out)
cat(length(res), "cases;", sum(vapply(res, function(x) identical(x[[1]][[1]], "err"), logical(1))), "errors;",
    sum(vapply(res, function(x) if (identical(x[[1]][[1]], "ok")) x[[1]][[2]]$Overview$count_failed else 0L, integer(1))), "failed checks\n")
