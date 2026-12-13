# Snapshot R extract_medication_classes on the two fixture databases. Args: repo out.rds fixture_dir
a <- commandArgs(TRUE); repo <- a[1]; out <- a[2]; fdir <- a[3]
Sys.setenv(RENV_CONFIG_AUTOLOADER_ENABLED = "FALSE")
suppressMessages(pkgload::load_all(repo, quiet = TRUE, export_all = TRUE))
B <- list(cohort_table = "v_cohort", medication_specs = list(bb = list(atc_codes = "C07AA", source_values = c("855332", "313299")),
                                                              abx = list(source_values = "308182"), none = integer(0)), on_unresolved = "ignore")
C <- list(cohort_table = "coh", medication_specs = list(ace = 21600001, thiazide = list(ancestor_concept_ids = 21600002, source_values = "HCTZ")),
          person_col = "subject_id")
xw <- data.frame(source_value = c("ZESTORETIC", "LISINOPRIL 10", "X"), drug_class = c("ace", "ace", "unknown_class"), stringsAsFactors = FALSE)
opts <- list(list(), list(strategy = "source"), list(strategy = "standard"), list(window = "pre_admission"), list(window = "inpatient"),
  list(window = "discharge"), list(lookback_days = 200, lookahead_days = 5), list(offset_anchor = "visit_end_date", lookback_days = 10),
  list(anchor = "discharge"), list(route_concept_ids = 4132161), list(drug_type_concept_ids = c(38000177, 32838)), list(by_type = TRUE),
  list(disaggregate_combinations = TRUE), list(is_combination = TRUE, by_type = TRUE), list(exclude_forms = "Ophthalmic"),
  list(exclude_forms = c("ophthalmic", "902"), apply_exclude_to_source = TRUE), list(exclude_dose_form_concept_ids = 1347390),
  list(exclude_dose_form_concept_ids = 1347390, exclude_forms_source = TRUE), list(combination_ingredients = FALSE),
  list(on_unresolved = "warn"), list(on_unresolved = "raise"), list(on_unresolved = "ignore"), list(cohort_definition_id = 1),
  list(site_col = "site"), list(return_audit = TRUE), list(crosswalk = xw), list(strategy = "bogus"),
  list(return_audit = TRUE, strategy = "source"), list(window = "week"), list(person_col = "nope"))
res <- list()
for (db in c("beta", "combo")) {
  for (i in seq_along(opts)) {
    path <- tempfile(fileext = ".duckdb"); file.copy(file.path(fdir, paste0(db, ".duckdb")), path)
    con <- DBI::dbConnect(duckdb::duckdb(), dbdir = path)
    kw <- if (db == "beta") B else C
    for (n in names(opts[[i]])) kw[n] <- list(opts[[i]][[n]])
    if (db == "combo" && !is.null(kw$cohort_definition_id)) { kw$cohort_definition_id <- NULL; kw$window <- "inpatient" }
    w <- character(0)
    r <- withCallingHandlers(tryCatch(list("ok", do.call(extract_medication_classes, c(list(con), kw))),
                                      error = function(e) list("err", conditionMessage(e))),
                             warning = function(x) { w <<- c(w, conditionMessage(x)); invokeRestart("muffleWarning") })
    temps <- DBI::dbGetQuery(con, "SELECT table_name FROM duckdb_tables() WHERE temporary ORDER BY 1")
    res[[paste0(db, i)]] <- list(r, w, temps)
    DBI::dbDisconnect(con, shutdown = TRUE)
  }
}
saveRDS(res, out)
cat(length(res), "cases;", sum(vapply(res, function(x) identical(x[[1]][[1]], "err"), logical(1))), "errors\n")
