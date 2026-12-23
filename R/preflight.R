# The run preflight: every check of the databases before the long work starts, and one gate. Mirror of omop_etl.preflight; both
# languages read each other's terms files, reports, site files and overrides, and give a report the same report_id.

.PF_FORMAT <- 1
.PF_SHARES <- list(
  unmapped_conditions = c("condition_occurrence", "condition_start_date", "condition_source_value", "COALESCE(m.condition_concept_id, 0) = 0"),
  unmapped_measurements = c("measurement", "measurement_date", "measurement_source_value", "COALESCE(m.measurement_concept_id, 0) = 0"),
  unmapped_drugs = c("drug_exposure", "drug_exposure_start_date", "drug_source_value", "COALESCE(m.drug_concept_id, 0) = 0"),
  unmapped_procedures = c("procedure_occurrence", "procedure_date", "procedure_source_value", "COALESCE(m.procedure_concept_id, 0) = 0"),
  discharge_status = c("visit_occurrence", "visit_start_date", "discharged_to_source_value", "COALESCE(m.discharged_to_concept_id, 0) = 0"),
  hba1c_unit = c("measurement", "measurement_date", "unit_source_value", ""))
.PF_TABLES <- c("person", "visit_occurrence", "observation_period", "condition_occurrence", "drug_exposure", "measurement", "procedure_occurrence")
.PF_ARMS <- c("diagnosis", "medication", "hba1c")
.PF_INPATIENT <- "9201, 262"
.PF_CHANGE <- paste0("diabetes_", .PF_ARMS, "_change")
# check -> kind. flag: any count fails. present: a count of 0 fails. share: count / total against the limits.
.PF_CHECKS <- c(package_version = "flag", stats::setNames(rep("present", length(.PF_TABLES)), paste0("table_", .PF_TABLES)),
                vocabulary = "flag", vocabulary_release = "flag", database_build = "flag", study_window = "flag", observation_period_ends = "flag",
                stats::setNames(rep("share", length(.PF_SHARES)), names(.PF_SHARES)),
                stats::setNames(rep("present", 3L), paste0("diabetes_", .PF_ARMS)), stats::setNames(rep("flag", 3L), .PF_CHANGE))
.PF_RUN_CHECKS <- "package_version"
.PF_NEVER_OVERRIDE <- c("vocabulary", paste0("table_", .PF_TABLES))
.PF_BLANK_CODES <- c("", "ni", "un", "ot", "null", "none", "na", "n/a", "nan", "unknown")
.PF_TERMS <- c("format", "study_window", "preset", "package_version", "vocabulary_version", "sites", "diabetes_drug_rule",
               "diabetes_drug_records", "diabetes_rxnorm_cuis", "observation_period_cap", "previous_report", "limits")
.PF_FIELDS <- c("check", "site", "numerator", "denominator", "explained", "warn_low", "warn", "fail", "verdict")
.PF_REPORT <- c("format", "report_id", "created", "package_version", "terms_sha256", "window", "preset", "diabetes_drug_rule",
                "diabetes_drug_records", "observation_period_cap", "previous_report", "databases", "checks")

.pf_stop <- function(...) stop(..., call. = FALSE)

.pf_blocked <- function(message, failures = NULL) {
  stop(structure(class = c("preflight_error", "error", "condition"), list(message = message, call = NULL, failures = failures)))
}

.pf_is_text <- function(x) is.character(x) && length(x) == 1L && !is.na(x) && nzchar(trimws(x))
.pf_is_number <- function(x) is.numeric(x) && length(x) == 1L && is.finite(x)

.pf_min_band <- function(check) if (check == "hba1c_unit") 0.005 else 0.01

.pf_verdict <- function(kind, numerator, denominator, warn_low, warn, fail) {
  if (denominator <= 0) return("not_run")
  if (kind == "present") return(if (numerator > 0) "pass" else "fail")
  if (kind == "flag") return(if (numerator > 0) "fail" else "pass")
  if (is.na(fail) || is.na(warn)) return("not_run")
  share <- numerator / denominator
  if (share >= fail) "fail" else if (share >= warn || (!is.na(warn_low) && share < warn_low)) "warn" else "pass"
}

# One result: a one-row data frame. The verdict is computed from the counts and limits; it cannot be set to anything else.
.pf_check <- function(check, site, numerator = 0, denominator = 0, explained = 0, warn_low = NA_real_, warn = NA_real_, fail = NA_real_, verdict = NULL) {
  if (!.pf_is_text(check) || !check %in% names(.PF_CHECKS)) .pf_stop("unknown preflight check '", paste(check, collapse = " "), "'")
  if (!.pf_is_text(site)) .pf_stop(check, ": a site label is required")
  counts <- list(numerator = numerator, denominator = denominator, explained = explained)
  for (k in names(counts)) {
    v <- counts[[k]]
    if (!.pf_is_number(v) || v < 0 || v != floor(v)) .pf_stop(check, ": ", k, " must be a count")
  }
  for (v in list(warn_low, warn, fail)) {
    if (length(v) != 1L || (!is.na(v) && (!is.numeric(v) || v < 0 || v > 1))) .pf_stop(check, ": a limit must be a share from 0 to 1")
  }
  kind <- .PF_CHECKS[[check]]
  if (kind == "share" && numerator + explained > denominator) .pf_stop(check, ": more rows counted than there are")
  made <- .pf_verdict(kind, numerator, denominator, warn_low, warn, fail)
  if (!is.null(verdict) && !identical(verdict, made)) .pf_stop(check, ": verdict '", verdict, "' does not follow from its counts and limits")
  data.frame(check = check, site = site, numerator = as.numeric(numerator), denominator = as.numeric(denominator), explained = as.numeric(explained),
             warn_low = as.numeric(warn_low), warn = as.numeric(warn), fail = as.numeric(fail), verdict = made, stringsAsFactors = FALSE)
}

.pf_sha <- function(x) digest::digest(enc2utf8(x), algo = "sha256", serialize = FALSE)

.pf_report_id <- function(r) {
  lim <- function(v) ifelse(is.na(v), "", sprintf("%.6f", v))
  k <- r$checks
  rows <- paste(k$check, k$site, sprintf("%.0f", k$numerator), sprintf("%.0f", k$denominator), sprintf("%.0f", k$explained),
                lim(k$warn_low), lim(k$warn), lim(k$fail), k$verdict, sep = "|")
  sites <- sort(names(r$databases), method = "radix")
  lines <- c(paste0("format|", .PF_FORMAT), r$package_version, r$terms_sha256, r$window, r$preset, r$diabetes_drug_rule, r$diabetes_drug_records,
             r$observation_period_cap, r$previous_report, paste0(sites, "|", unlist(r$databases[sites])), sort(rows, method = "radix"))
  paste0("sha256:", .pf_sha(paste(lines, collapse = "\n")))
}

.pf_report <- function(package_version, terms_sha256, window, preset, rule, records, cap, previous_report, databases, checks, created) {
  r <- list(package_version = package_version, terms_sha256 = terms_sha256, window = as.character(unlist(window)), preset = preset,
            diabetes_drug_rule = rule, diabetes_drug_records = records, observation_period_cap = cap, previous_report = previous_report, databases = databases,
            checks = checks, created = created)
  r$report_id <- .pf_report_id(r)
  structure(r, class = "preflight_report")
}

.pf_blocking <- function(r) {
  k <- r$checks
  k[k$verdict == "fail" | (k$verdict == "not_run" & !(k$check %in% .PF_CHANGE & r$previous_report == "none")), , drop = FALSE]
}

# ---- input files ------------------------------------------------------------------------------------

.pf_json <- function(path, what) {
  if (!.pf_is_text(path) || !file.exists(path)) .pf_stop(what, ": file not found")
  d <- jsonlite::fromJSON(sub("^\ufeff", "", paste(readLines(path, warn = FALSE, encoding = "UTF-8"), collapse = "\n")), simplifyVector = FALSE)
  if (!is.list(d) || is.null(names(d))) .pf_stop(what, ": expected a JSON object")
  if (!identical(as.numeric(d$format %||% 0), .PF_FORMAT)) .pf_stop(what, ": format must be ", .PF_FORMAT)
  d
}

.pf_keys <- function(d, keys, what) {
  if (!is.list(d) || is.null(names(d))) .pf_stop(what, ": expected an object")
  missing <- setdiff(keys, names(d))
  extra <- setdiff(names(d), keys)
  if (length(missing) || length(extra) || anyDuplicated(names(d))) {
    .pf_stop(what, ": ", paste(c(if (length(missing)) paste("missing", paste(missing, collapse = ", ")),
                                 if (length(extra)) paste("unknown", paste(extra, collapse = ", "))), collapse = "; "))
  }
}

.pf_date <- function(v, what) {
  d <- if (.pf_is_text(v) && grepl("^[0-9]{4}-[0-9]{2}-[0-9]{2}$", v)) as.Date(v, format = "%Y-%m-%d") else NA
  if (is.na(d)) .pf_stop(what, " must be a date, YYYY-MM-DD")
  d
}

.pf_terms <- function(path) {
  t <- .pf_json(path, "terms file")
  .pf_keys(t, .PF_TERMS, "terms file")
  .pf_keys(t$study_window, c("start", "end"), "terms file, study_window")
  if (.pf_date(t$study_window$start, "terms file: study_window start") >= .pf_date(t$study_window$end, "terms file: study_window end")) {
    .pf_stop("terms file: study_window must start before it ends")
  }
  for (k in c("preset", "package_version", "vocabulary_version", "previous_report", "observation_period_cap")) {
    if (!.pf_is_text(t[[k]])) .pf_stop("terms file: ", k, " is missing")
  }
  if (t$observation_period_cap != "none" && .pf_date(t$observation_period_cap, "terms file: observation_period_cap (or 'none')") < as.Date(t$study_window$end)) {
    .pf_stop("terms file: observation_period_cap is before the end of the study window")
  }
  if (!length(t$sites) || !all(vapply(t$sites, .pf_is_text, logical(1)))) .pf_stop("terms file: sites is missing")
  t$sites <- as.character(unlist(t$sites))
  if (any(t$sites != trimws(t$sites) | t$sites == "all" | grepl("[|\n]", t$sites))) {
    .pf_stop("terms file: a site label cannot be 'all', hold '|' or start or end with a space")
  }
  if (anyDuplicated(t$sites)) .pf_stop("terms file: a site label is listed twice")
  if (!.pf_is_text(t$diabetes_drug_rule) || !t$diabetes_drug_rule %in% .DIABETES_DRUG_RULES ||
        !.pf_is_text(t$diabetes_drug_records) || !t$diabetes_drug_records %in% .DIABETES_DRUG_RECORDS) {
    .pf_stop("terms file: diabetes_drug_rule must be one of ", paste(.DIABETES_DRUG_RULES, collapse = ", "),
             " and diabetes_drug_records one of ", paste(.DIABETES_DRUG_RECORDS, collapse = ", "))
  }
  t$diabetes_rxnorm_cuis <- as.character(unlist(t$diabetes_rxnorm_cuis))
  if ((t$diabetes_drug_rule == "rxnorm_cuis") != (length(t$diabetes_rxnorm_cuis) > 0L)) {
    .pf_stop("terms file: diabetes_rxnorm_cuis goes with diabetes_drug_rule 'rxnorm_cuis', and only with it")
  }
  .pf_keys(t$limits, names(.PF_SHARES), "terms file, limits")
  for (k in names(t$limits)) {
    l <- t$limits[[k]]
    .pf_keys(l, c("warn", "fail"), paste0("terms file, limits, ", k))
    if (!.pf_is_number(l$warn) || !.pf_is_number(l$fail) || l$warn <= 0 || l$warn > l$fail || l$fail > 1) {
      .pf_stop("terms file: limits of ", k, " must satisfy 0 < warn <= fail <= 1")
    }
  }
  t$sha256 <- .file_sha256(path)
  t
}

.pf_signed <- function(e, what, today) {
  for (k in c("reason", "person")) if (!.pf_is_text(e[[k]])) .pf_stop(what, ": ", k, " is missing")
  if (.pf_date(e$date, paste0(what, ": date")) > today) .pf_stop(what, ": date is in the future")
}

# Codes and shares of the entries that still count: an entry past its review date does not.
.pf_site_file <- function(path, label, today) {
  what <- paste("site file of", label)
  d <- .pf_json(path, what)
  .pf_keys(d, c("format", "site", "local_codes", "limits"), what)
  if (!identical(d$site, label)) .pf_stop(what, ": it is signed for another site")
  codes <- list()
  shares <- list()
  seen <- character()
  for (e in d$local_codes) {
    .pf_keys(e, c("check", "code", "reason", "person", "date", "review_by"), paste0(what, ", local_codes"))
    if (!.pf_is_text(e$check) || !e$check %in% setdiff(names(.PF_SHARES), "hba1c_unit")) {
      .pf_stop(what, ": local codes are for the unmapped shares and discharge status only")
    }
    code <- if (is.character(e$code)) trimws(e$code) else ""
    if (tolower(code) %in% .PF_BLANK_CODES || grepl("[%*]", code)) .pf_stop(what, ": a local code must be one exact code, not a blank value or a pattern")
    .pf_signed(e, what, today)
    if (.pf_date(e$review_by, paste0(what, ": review_by")) >= today) codes[[e$check]] <- c(codes[[e$check]], code)
  }
  for (e in d$limits) {
    .pf_keys(e, c("check", "share", "reason", "person", "date", "review_by"), paste0(what, ", limits"))
    if (!.pf_is_text(e$check) || !e$check %in% names(.PF_SHARES)) .pf_stop(what, ": only the share checks can have a limit of their own")
    if (e$check %in% seen) .pf_stop(what, ": two limits for ", e$check)
    if (!.pf_is_number(e$share) || e$share <= 0 || e$share >= 1) .pf_stop(what, ": share must be the site's current share, between 0 and 1")
    .pf_signed(e, what, today)
    if (.pf_date(e$review_by, paste0(what, ": review_by")) >= today) {
      shares[[e$check]] <- e$share
      seen <- c(seen, e$check)
    }
  }
  list(codes = codes, shares = shares)
}

.pf_site_limits <- function(check, terms, signed, band) {
  lim <- terms$limits[[check]]
  fail <- if (is.null(signed)) lim$fail else min(1, signed + 0.05)            # a signed share fails again five points above it
  low <- if (is.null(band)) NA_real_ else band[[1]]
  warn <- if (!is.null(band)) band[[2]] else if (is.null(signed)) lim$warn else signed + .pf_min_band(check)
  # six decimals, as in the report_id, so a value read back from JSON gives the same verdict
  list(warn_low = round(low, 6), warn = round(min(warn, fail), 6), fail = round(fail, 6))
}

# Each site's own warning band: its median quarter plus or minus three scaled median absolute deviations, at least 1 point (0.5 for HbA1c).
.pf_bands <- function(path, sites, min_rows = 1000) {
  if (is.null(path)) return(list())
  b <- utils::read.csv(path, stringsAsFactors = FALSE)
  if (!identical(names(b), c("site", "check", "quarter", "missed", "explained", "denominator"))) .pf_stop("baseline file: not written by measure_preflight_baseline")
  if (!all(b$site %in% sites)) .pf_stop("baseline file: it holds a site that is not in the terms file")
  b <- b[b$denominator >= min_rows, , drop = FALSE]
  out <- list()
  for (g in split(b, list(b$check, b$site), drop = TRUE)) {
    if (nrow(g) < 4L) next
    v <- (g$missed - g$explained) / g$denominator
    mid <- stats::median(v)
    half <- max(3 * 1.4826 * stats::median(abs(v - mid)), .pf_min_band(g$check[[1]]))
    out[[paste(g$check[[1]], g$site[[1]], sep = "|")]] <- c(max(0, mid - half), min(1, mid + half))
  }
  out
}

# ---- measurement ------------------------------------------------------------------------------------

.pf_query <- function(name, ...) {
  txt <- readLines(system.file("sql", "preflight_checks.sql", package = "omopduckdb"), warn = FALSE)
  at <- grep("^-- name: ", txt)
  i <- at[trimws(sub("^-- name: ", "", txt[at])) == name]
  j <- c(at[at > i], length(txt) + 1L)[[1]]
  sql <- txt[seq(i + 1L, j - 1L)]
  sql <- paste(sql[!startsWith(sql, "--")], collapse = "\n")
  values <- list(...)
  for (k in names(values)) sql <- gsub(paste0("@", k, "@"), as.character(values[[k]]), sql, fixed = TRUE)
  sql
}

.pf_open <- function(database, vocabulary) {
  for (p in c(vocabulary, database)) if (!file.exists(p)) .pf_stop("a site database or the vocabulary file was not found")
  con <- DBI::dbConnect(duckdb::duckdb(), dbdir = ":memory:")
  ok <- FALSE
  on.exit(if (!ok) DBI::dbDisconnect(con, shutdown = TRUE))
  attach <- function(p, alias) {
    DBI::dbExecute(con, sprintf("ATTACH '%s' AS %s (READ_ONLY)", gsub("'", "''", normalizePath(p, winslash = "/")), alias))
  }
  if (!is.null(vocabulary)) attach(vocabulary, "central_vocab")
  attach(database, "site_db")
  DBI::dbExecute(con, "USE site_db")
  ok <- TRUE
  con
}

.pf_n <- function(con, table) as.numeric(DBI::dbGetQuery(con, paste("SELECT count(*) AS n FROM", table))$n)

.pf_share_by_quarter <- function(con, check, terms, codes) {
  s <- .PF_SHARES[[check]]
  where <- "TRUE"
  bad <- s[[4]]
  if (check == "discharge_status") where <- sprintf("m.visit_concept_id IN (%s)", .PF_INPATIENT)
  if (check == "hba1c_unit") {
    where <- sprintf("m.value_as_number IS NOT NULL AND (%s)", .hba1c_row_sql("m"))
    bad <- sprintf("(%s) IS NULL", .hba1c_percent_sql("m"))
  }
  quoted <- if (length(codes)) paste0("'", gsub("'", "''", codes), "'", collapse = ", ") else "NULL"
  q <- DBI::dbGetQuery(con, .pf_query("share_by_quarter", table = s[[1]], date = s[[2]], source = paste0("m.", s[[3]]), bad = bad, where = where,
                                      start = terms$study_window$start, end = terms$study_window$end, codes = quoted))
  data.frame(quarter = as.character(q$quarter), denominator = as.numeric(q$denominator), missed = as.numeric(q$missed), explained = as.numeric(q$explained))
}

.pf_people <- function(con, arm, terms) {
  if (arm == "diagnosis") {
    a <- c("condition_occurrence", "co", .diabetes_diagnosis_sql(.resolve_concept_ancestor_ref(con)))
  } else if (arm == "medication") {
    r <- .resolve_diabetes_drug_rule(con, terms$diabetes_drug_rule, if (length(terms$diabetes_rxnorm_cuis)) terms$diabetes_rxnorm_cuis else NULL, NULL)
    rec <- .resolve_diabetes_drug_records(con, terms$diabetes_drug_records, NULL)
    a <- c("drug_exposure", "de", .diabetes_drug_sql(terms$diabetes_drug_rule, r$ancestors, r$ca, rec))
  } else {
    a <- c("measurement", "m", sprintf("(%s) >= 6.5 AND (%s)", .hba1c_percent_sql("m"), .hba1c_row_sql("m")))
  }
  as.numeric(DBI::dbGetQuery(con, .pf_query("people", table = a[[1]], alias = a[[2]], criterion = a[[3]]))$people)
}

.pf_site_checks <- function(con, site, terms, signed, bands, previous) {
  out <- list()
  add <- function(...) out[[length(out) + 1L]] <<- .pf_check(...)
  take <- function(check, fn, limits = list()) {
    got <- tryCatch(fn(), error = function(e) {   # never silent: the check is recorded as not run, which blocks
      warning(check, " could not be measured at one site", call. = FALSE)
      c(0, 0, 0)
    })
    do.call(add, c(list(check, site, got[[1]], got[[2]], if (length(got) > 2L) got[[3]] else 0), limits))
  }
  prov <- run_provenance(con)
  # an empty or absent table is a fail, not a check that did not run: the missing table is the finding
  for (t in .PF_TABLES) add(paste0("table_", t), site, as.numeric(tryCatch(.pf_n(con, t), error = function(e) 0) > 0), 1)
  ca <- .resolve_concept_ancestor_ref(con)
  concepts <- if (is.null(ca)) 0 else tryCatch(.pf_n(con, sub("concept_ancestor$", "concept", ca)), error = function(e) 0)
  add("vocabulary", site, as.numeric(concepts == 0), 1)
  add("vocabulary_release", site, as.numeric(!identical(prov$vocabulary_version, terms$vocabulary_version)), 1)
  # a database from another builder has no stamp: expected, so only a stale or newer build fails
  take("database_build", function() c(as.numeric(check_database_build(con)$status %in% c("stale", "newer")), 1))
  take("study_window", function() {
    w <- DBI::dbGetQuery(con, .pf_query("window_cover", slack = 90, inpatient = .PF_INPATIENT, start = terms$study_window$start, end = terms$study_window$end))
    c(as.numeric(w$short), as.numeric(w$stays > 0))
  })
  take("observation_period_ends", function() {
    # a pile on or after the cap is what the cap is for: the run reads those periods as ending at the cap
    got <- check_observation_period_ends(con, warn = FALSE)
    cap <- terms$observation_period_cap
    flagged <- isTRUE(got$flagged) && (cap == "none" || as.Date(got$end_date) < as.Date(cap))
    c(as.numeric(flagged), as.numeric(.pf_n(con, "observation_period") > 0))
  })
  for (k in names(.PF_SHARES)) {
    take(k, function() {
      q <- .pf_share_by_quarter(con, k, terms, signed$codes[[k]])
      c(sum(q$missed) - sum(q$explained), sum(q$denominator), sum(q$explained))
    }, .pf_site_limits(k, terms, signed$shares[[k]], bands[[paste(k, site, sep = "|")]]))
  }
  for (a in .PF_ARMS) {
    name <- paste0("diabetes_", a)
    take(name, function() c(.pf_people(con, a, terms), .pf_n(con, "person")))
    now <- out[[length(out)]]
    before <- if (is.null(previous)) NULL else previous$checks[previous$checks$check == name & previous$checks$site == site & previous$checks$verdict != "not_run", ]
    if (!is.null(before) && nrow(before) == 1L && now$verdict != "not_run") {
      add(paste0(name, "_change"), site, abs(now$numerator - before$numerator), now$denominator)
    } else {
      add(paste0(name, "_change"), site)
    }
  }
  if (is.null(prov$database_fingerprint)) .pf_stop("a site database could not be fingerprinted")
  list(fingerprint = prov$database_fingerprint, checks = do.call(rbind, out))
}

.pf_databases <- function(terms, databases) {
  if (is.null(names(databases)) || anyDuplicated(names(databases)) || !setequal(names(databases), terms$sites)) {
    .pf_stop("the databases must be given for exactly the sites of the terms file, by label")
  }
}

# The medication rule as the report names it: a drug list is part of the rule, so it is named by its hash.
.pf_rule_id <- function(rule, cuis) {
  if (rule != "rxnorm_cuis") return(rule)
  paste0("rxnorm_cuis sha256:", .pf_sha(paste(sort(.read_cuis(cuis), method = "radix"), collapse = ",")))
}

#' Run preflight: check every site database against a terms file before a run
#'
#' `run_preflight()` opens the databases read-only and runs every check; it decides nothing. [clear_run()] is the only gate.
#' `measure_preflight_baseline()` writes each site's share per quarter, from which `run_preflight(baseline = )` takes that site's
#' own warning limits. `write_preflight_templates()` writes blank terms, site and overrides files.
#'
#' The **terms file** (JSON) states the window, preset, package version, vocabulary release, sites by anonymous label, the diabetes
#' medication rule, the observation period cap of the run (or `"none"`) and the limits. A missing term stops everything before a database is opened. The checks: package version,
#' required tables, vocabulary and its release, database build, study window, observation period ends, the share of unmapped rows per
#' domain, discharge status, HbA1c values not used because of their unit, that each criterion of the diabetes rule finds someone at every
#' site, and any change in how many people meet it since the previous report.
#'
#' A result holds a check name, a site label, counts, limits and a verdict (`"pass"`, `"warn"`, `"fail"` or `"not_run"`), and no patient
#' row. The report and the baseline still hold counts per site: keep them private. `summary(report)` gives the shareable text, with
#' the worst verdict per check and no count or site. Python's `omop_etl.preflight` reads and writes the same files.
#'
#' @param terms Path of the terms file.
#' @param databases Named vector or list: site label -> DuckDB file, for exactly the sites of the terms file.
#' @param vocabulary Optional path of a separate vocabulary database.
#' @param site_files Named list: site label -> that site's signed file of local codes and limits. An entry past its review date does not count.
#' @param baseline Optional path of a file written by `measure_preflight_baseline()`.
#' @param previous Optional path of the report of the last cleared run. The terms file names it by its `report_id`, or says `"none"`.
#' @param today The date signatures and review dates are compared with.
#' @param out Path of the baseline CSV.
#' @param directory Folder for the blank files. An existing file is never replaced.
#' @return `run_preflight()`: a `preflight_report`. The other two: the path(s) written, invisibly.
#' @seealso [clear_run()], [vocabulary_preflight()], [check_database_build()]
#' @export
run_preflight <- function(terms, databases, vocabulary = NULL, site_files = NULL, baseline = NULL, previous = NULL, today = Sys.Date()) {
  t <- .pf_terms(terms)
  .pf_databases(t, databases)
  if (length(setdiff(names(site_files), t$sites))) .pf_stop("site_files names a site that is not in the terms file")
  prev <- if (is.null(previous)) NULL else read_preflight_report(previous)
  if (!identical(if (is.null(prev)) "none" else prev$report_id, t$previous_report)) {
    .pf_stop("terms file: previous_report must be the report_id of the previous report given, or 'none' without one")
  }
  rule <- .pf_rule_id(t$diabetes_drug_rule, t$diabetes_rxnorm_cuis)
  if (!is.null(prev) && !identical(c(prev$diabetes_drug_rule, prev$diabetes_drug_records), c(rule, t$diabetes_drug_records))) {
    warning("the previous report used another diabetes medication rule, so a change in who meets it is expected", call. = FALSE)
  }
  signed <- lapply(stats::setNames(names(site_files), names(site_files)), function(s) .pf_site_file(site_files[[s]], s, today))
  bands <- .pf_bands(baseline, t$sites)
  version <- as.character(utils::packageVersion("omopduckdb"))
  checks <- list(.pf_check("package_version", "all", as.numeric(version != t$package_version), 1))
  fingerprints <- list()
  for (s in t$sites) {
    got <- local({
      con <- .pf_open(databases[[s]], vocabulary)
      on.exit(DBI::dbDisconnect(con, shutdown = TRUE))
      .pf_site_checks(con, s, t, signed[[s]], bands, prev)
    })
    fingerprints[[s]] <- got$fingerprint
    checks[[length(checks) + 1L]] <- got$checks
  }
  .pf_report(version, t$sha256, c(t$study_window$start, t$study_window$end), t$preset, rule, t$diabetes_drug_records, t$observation_period_cap,
             t$previous_report, fingerprints, do.call(rbind, checks), format(today))
}

#' @rdname run_preflight
#' @export
measure_preflight_baseline <- function(terms, databases, out, vocabulary = NULL, site_files = NULL, today = Sys.Date()) {
  t <- .pf_terms(terms)
  .pf_databases(t, databases)
  rows <- list()
  for (s in t$sites) {
    codes <- if (s %in% names(site_files)) .pf_site_file(site_files[[s]], s, today)$codes else list()
    local({
      con <- .pf_open(databases[[s]], vocabulary)
      on.exit(DBI::dbDisconnect(con, shutdown = TRUE))
      for (k in names(.PF_SHARES)) {
        q <- .pf_share_by_quarter(con, k, t, codes[[k]])
        if (nrow(q)) rows[[length(rows) + 1L]] <<- data.frame(site = s, check = k, q[c("quarter", "missed", "explained", "denominator")])
      }
    })
  }
  dir.create(dirname(out), recursive = TRUE, showWarnings = FALSE)
  utils::write.csv(do.call(rbind, rows), out, row.names = FALSE, quote = FALSE)
  invisible(out)
}

#' @rdname run_preflight
#' @export
write_preflight_templates <- function(directory) {
  dir.create(directory, recursive = TRUE, showWarnings = FALSE)
  to <- file.path(directory, paste0(c("terms", "site", "overrides"), ".json"))
  if (any(file.exists(to))) .pf_stop(basename(to[file.exists(to)][[1]]), " already exists")
  file.copy(system.file("extdata", "preflight", paste0(c("terms", "site", "overrides"), ".template.json"), package = "omopduckdb"), to)
  invisible(to)
}

#' Clear a run: the one gate after the preflight
#'
#' Returns a `cleared_run`, or stops with a `preflight_error` that names every check in the way. A check blocks when it fails or did
#' not run. Each one needs its own signed override: one check at one site, with a reason, a person and a date, in a file that
#' names the report it was signed for, so it lapses when the databases, the terms or a result change. The vocabulary and the required
#' tables cannot be overridden. A report that was edited, or that lacks a check, is refused.
#'
#' @param report A `preflight_report`, or the path of one (written by R or Python).
#' @param overrides Optional path of the signed overrides file.
#' @param today The date signatures are compared with.
#' @param path File to read or write. The report holds counts per site: keep it private.
#' @param object,x A `preflight_report`.
#' @param ... Unused.
#' @return `clear_run()`: a `cleared_run` (`report_id`, `terms_sha256`, `n_warnings`, `n_overrides`). `read_preflight_report()`: a
#'   `preflight_report`. `write_preflight_report()`: `path`, invisibly. `summary()`: the shareable text.
#' @seealso [run_preflight()]
#' @export
clear_run <- function(report, overrides = NULL, today = Sys.Date()) {
  r <- if (inherits(report, "preflight_report")) report else read_preflight_report(report)
  k <- r$checks
  if (!is.data.frame(k) || !identical(names(k), .PF_FIELDS) || !identical(.pf_report_id(r), r$report_id)) {
    .pf_blocked("the report was changed after it was made; run the preflight again")
  }
  for (i in seq_len(nrow(k))) do.call(.pf_check, as.list(k[i, ]))              # the verdict must follow from the counts
  sites <- names(r$databases)
  want <- unlist(lapply(names(.PF_CHECKS), function(x) paste(x, if (x %in% .PF_RUN_CHECKS) "all" else sites, sep = "|")))
  have <- paste(k$check, k$site, sep = "|")
  if (!length(sites) || !identical(sort(want), sort(have))) .pf_blocked("the report does not hold every check exactly once for every site")
  b <- .pf_blocking(r)
  id <- paste(b$check, b$site, sep = "|")
  done <- if (is.null(overrides)) character() else .pf_overrides(overrides, r, id, today)
  left <- b[!id %in% done, , drop = FALSE]
  if (nrow(left)) {
    .pf_blocked(paste0("the run may not start:\n", paste0("  ", left$check, " at ", left$site, ": ", gsub("_", " ", left$verdict), collapse = "\n")),
                left[c("check", "site", "verdict")])
  }
  structure(list(report_id = r$report_id, terms_sha256 = r$terms_sha256, n_warnings = sum(k$verdict == "warn"), n_overrides = length(done)), class = "cleared_run")
}

.pf_overrides <- function(path, r, blocking, today) {
  what <- "overrides file"
  d <- .pf_json(path, what)
  .pf_keys(d, c("format", "report_id", "overrides"), what)
  if (!identical(d$report_id, r$report_id)) {
    .pf_stop(what, ": it was signed for another report; an override lapses when the databases, the terms or a result change")
  }
  done <- character()
  for (e in d$overrides) {
    .pf_keys(e, c("check", "site", "reason", "person", "date"), what)
    key <- paste(e$check, e$site, sep = "|")
    if (e$check %in% .PF_NEVER_OVERRIDE) .pf_stop(what, ": ", e$check, " cannot be overridden")
    if (!key %in% blocking) .pf_stop(what, ": ", e$check, " at ", e$site, " is not a failed check of this report")
    if (key %in% done) .pf_stop(what, ": ", e$check, " at ", e$site, " is listed twice")
    .pf_signed(e, what, today)
    done <- c(done, key)
  }
  done
}

#' @rdname clear_run
#' @export
read_preflight_report <- function(path) {
  d <- .pf_json(path, "preflight report")
  .pf_keys(d, .PF_REPORT, "preflight report")
  rows <- lapply(d$checks, function(k) {
    .pf_keys(k, .PF_FIELDS, "a check in the preflight report")
    k[vapply(k, is.null, logical(1))] <- NA_real_
    do.call(.pf_check, k[.PF_FIELDS])
  })
  r <- .pf_report(d$package_version, d$terms_sha256, d$window, d$preset, d$diabetes_drug_rule, d$diabetes_drug_records, d$observation_period_cap,
                  d$previous_report, d$databases, do.call(rbind, rows), d$created)
  if (!identical(r$report_id, d$report_id)) {
    .pf_stop("the preflight report was changed after it was written (its report_id does not match); run the preflight again")
  }
  r
}

#' @rdname clear_run
#' @export
write_preflight_report <- function(report, path) {
  stopifnot(inherits(report, "preflight_report"))
  rows <- lapply(seq_len(nrow(report$checks)), function(i) lapply(as.list(report$checks[i, ]), function(v) if (is.na(v)) NULL else v))
  rec <- c(list(format = .PF_FORMAT), unclass(report)[setdiff(.PF_REPORT, c("format", "checks", "window"))],
           list(window = as.list(report$window), checks = rows))[.PF_REPORT]
  dir.create(dirname(path), recursive = TRUE, showWarnings = FALSE)
  writeLines(jsonlite::toJSON(rec, auto_unbox = TRUE, null = "null", digits = NA, pretty = TRUE), path, useBytes = TRUE)
  invisible(path)
}

#' @rdname clear_run
#' @export
summary.preflight_report <- function(object, ...) {
  worst <- vapply(names(.PF_CHECKS), function(x) {
    v <- object$checks$verdict[object$checks$check == x]
    if (length(v)) c("pass", "not_run", "warn", "fail")[[max(match(v, c("pass", "not_run", "warn", "fail")))]] else "not_run"
  }, character(1))
  paste0("# Run preflight\n\nPackage ", object$package_version, ". ", length(object$databases), " site(s).\n\n| Check | Worst verdict |\n| --- | --- |\n",
         paste0("| ", gsub("_", " ", names(worst)), " | ", gsub("_", " ", worst), " |", collapse = "\n"), "\n")
}

#' @rdname clear_run
#' @export
print.preflight_report <- function(x, ...) {
  cat(summary(x), "\nreport_id: ", x$report_id, "\nChecks that block the run: ", nrow(.pf_blocking(x)), "\n", sep = "")
  invisible(x)
}
