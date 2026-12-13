# Snapshot R define_study_cohort outputs for a before/after refactor check. Args: repo, out.rds
a <- commandArgs(TRUE); repo <- a[1]; out <- a[2]
Sys.setenv(RENV_CONFIG_AUTOLOADER_ENABLED = "FALSE")
suppressMessages(pkgload::load_all(repo, quiet = TRUE, export_all = TRUE))
fx <- file.path(repo, "tests", "fixtures")
read_rows <- function(name) utils::read.csv(file.path(fx, name), stringsAsFactors = FALSE, colClasses = "character", na.strings = character(0))
db <- tempfile(fileext = ".duckdb"); suppressMessages(capture.output(build_schema(db)))
con <- DBI::dbConnect(duckdb::duckdb(), dbdir = db)
for (t in c("person", "visit_occurrence", "death", "observation_period", "measurement", "condition_occurrence", "drug_exposure"))
  DBI::dbExecute(con, sprintf("INSERT INTO %s BY NAME SELECT * FROM read_csv('%s', header = true)", t, file.path(fx, "study_cohort_cdm", paste0(t, ".csv"))))
split_bar <- function(v) lapply(strsplit(v, "|", fixed = TRUE)[[1]], function(x) if (grepl("^[0-9]+$", x)) as.numeric(x) else x)
define_args <- function(row) {
  args <- list(
    visit_type = if (row$visit_type == "ANY") NULL else split_bar(row$visit_type),
    outcome_visit_type = split_bar(row$outcome_visit_type),
    study_window = list(if (nzchar(row$study_start)) row$study_start else NULL, if (nzchar(row$study_end)) row$study_end else NULL),
    min_age = if (row$min_age == "none") NULL else as.numeric(row$min_age), age_method = row$age_method,
    min_los_days = if (row$min_los_days == "auto") "auto" else if (row$min_los_days == "none") NULL else as.numeric(row$min_los_days),
    washin_days = as.numeric(row$washin_days),
    followup_days = if (nzchar(row$followup_days)) as.numeric(row$followup_days) else NULL,
    gap_days = as.numeric(row$gap_days),
    exclude_in_hospital_death = if (row$exclude_death == "auto") "auto" else row$exclude_death == "TRUE",
    target_outcome = row$target_outcome, mortality_type = row$mortality_type, sampling_rule = row$rule,
    random_state = as.numeric(row$seed), require_verified_followup = row$verified == "TRUE", materialise = FALSE, attrition = TRUE)
  for (nm in c("visit_type", "min_age", "min_los_days", "followup_days")) if (is.null(args[[nm]])) args[nm] <- list(NULL)
  if (nzchar(row$death_ids)) args$death_discharge_concept_ids <- as.numeric(strsplit(row$death_ids, "|", fixed = TRUE)[[1]])
  if (nzchar(row$death_sources)) args$death_sources <- strsplit(row$death_sources, "|", fixed = TRUE)[[1]]
  if (nzchar(row$evidence)) args$followup_evidence <- strsplit(row$evidence, "|", fixed = TRUE)[[1]]
  args
}
sc <- read_rows("study_cohort_define_scenarios.csv")
cases <- list()
for (i in seq_len(nrow(sc))) cases[[paste0("scen", i)]] <- define_args(sc[i, ])
base <- list(visit_type = "inpatient", study_window = list("2017-01-01", "2020-12-31"), min_age = 18, min_los_days = 1,
             washin_days = 365, followup_days = 30, exclude_in_hospital_death = TRUE, target_outcome = "all_cause_readmission_30d")
extra <- list(list(), list(materialise = TRUE, outcome_cohort_id = 77), list(materialise = "auto"),
  list(one_per_patient = FALSE), list(sample_stay_rule = "all"), list(sample_stay_rule = "random", random_seed = 9),
  list(sample_stay_rule = "earliest"), list(sample_stay_rule = "latest"),
  list(min_admit_date = "2017-01-01", max_admit_date = "2019-12-31", study_window = NULL),
  list(min_admit_date = "2017-01-01", study_window = list("2017-01-01", NULL)),
  list(merge_episodes_days = 0), list(merge_episodes_days = 3), list(still_in_hospital_status = "SH"),
  list(still_in_hospital_status = c("sh", " ", "x")), list(transfer_discharge_concept_ids = 8717),
  list(transfer_discharge_concept_ids = integer(0)), list(require_diabetes = TRUE),
  list(exclude_metformin_only_prediabetes_pcos = TRUE), list(exclude_metformin_only_prediabetes_pcos = "both"),
  list(age_method = "year_difference"), list(target_outcome = "none", followup_days = NULL, require_verified_followup = FALSE),
  list(target_outcome = "mortality", mortality_type = "in_hospital", exclude_in_hospital_death = "auto"),
  list(target_outcome = "readmission_or_death"), list(table_name = "snap_tbl", materialise = TRUE),
  list(cohort_name = "X", cohort_description = "Y", materialise = TRUE), list(visit_type = "inpatient_only"),
  list(death_sources = "death_table"), list(followup_evidence = "visit"),
  list(sample_stay_rule = "bogus"), list(min_admit_date = "2018-01-01"), list(max_admit_date = "2030-01-01"),
  list(one_per_patient = FALSE, persist_keys = "x.csv"), list(sampling_rule = "nope"), list(age_method = "bad"),
  list(schema = "a;b"), list(table_name = "a.b.c.d"),
  list(target_outcome = "mortality", mortality_type = "in_hospital", exclude_in_hospital_death = TRUE),
  list(target_outcome = "mortality", exclude_in_hospital_death = FALSE), list(followup_days = NULL), list(gap_days = 40),
  list(target_outcome = "none", gap_days = 2), list(target_outcome = "none", followup_days = NULL, require_verified_followup = TRUE),
  list(outcome_cohort_id = 1), list(target_outcome = "none", outcome_cohort_id = 5),
  list(exclude_metformin_only_prediabetes_pcos = "zzz"), list(min_los_days = -1), list(merge_episodes_days = -2),
  list(one_per_patient = NA))
for (j in seq_along(extra)) { kw <- base; for (n in names(extra[[j]])) kw[n] <- list(extra[[j]][[n]]); cases[[paste0("extra", j)]] <- kw }
res <- list()
for (nm in names(cases)) {
  w <- character(0)
  r <- withCallingHandlers(tryCatch({
      df <- do.call(define_study_cohort, c(list(con), cases[[nm]])); list("ok", df)
    }, error = function(e) list("err", conditionMessage(e))),
    warning = function(x) { w <<- c(w, paste(class(x)[1], conditionMessage(x))); invokeRestart("muffleWarning") })
  tabs <- lapply(c("cohort", "cohort_definition", "snap_tbl"), function(t) tryCatch(DBI::dbGetQuery(con, paste("SELECT * FROM", t, "ORDER BY ALL")), error = function(e) NULL))
  temps <- DBI::dbGetQuery(con, "SELECT table_name FROM duckdb_tables() WHERE temporary ORDER BY 1")
  res[[nm]] <- list(r, w, tabs, temps)
}
pk <- tempfile(fileext = ".csv")
for (k in 0:1) { df <- do.call(define_study_cohort, c(list(con), modifyList(base, list(persist_keys = pk, random_state = k)))); res[[paste0("persist", k)]] <- list(df, readLines(pk)) }
saveRDS(res, out)
cat(length(res), "cases;", sum(vapply(res, function(x) identical(x[[1]][[1]], "err"), logical(1))), "errors\n")
