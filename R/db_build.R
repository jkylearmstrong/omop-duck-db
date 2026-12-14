#' Which package build made a database, and migrating one built by an earlier release
#'
#' Some package changes live in stored tables, so a database built by an earlier release keeps the old rule until
#' something rewrites it. Every package build writes a row to the table `omop_duck_db_build` (builder, language,
#' package version, time, and the version of each stored rule it applied; no path, count or site name).
#'
#' `check_database_build()` compares that stamp with the running package: `status` is `"current"`, `"stale"` (see
#' `stale_rules`), `"unstamped"` (another builder, or a package build made before stamps) or `"newer"`.
#' [define_study_cohort()] warns once per database file (once per connection for an in-memory database) when the status
#' is not `"current"`. The stamp's `git_commit` is the commit the package was installed from (`RemoteSha`) or the git
#' checkout it is loaded from, and `NA` otherwise.
#'
#' `migrate_database()` rewrites the stale stored rules of a package-built database in place: rows of patients
#' missing from DEMOGRAPHIC, dispensing end dates, lab unit and qualitative-result concepts, observation periods
#' (enrolment spans kept) and drug and condition eras, in the order a fresh build applies them. It delegates to
#' Python `omop_etl.migrate_database()` through `reticulate`, like the backfills. `dry_run = TRUE` (default) runs every
#' step in one transaction, reports the counts and rolls back. A database with no stamp is refused unless
#' `assume_builder = "omop-duck-db"`; one stamped by another builder is refused.
#'
#' @param con A DBI connection to an OMOP CDM DuckDB database.
#' @param db_path Path to the database file (disconnect any R connection to it first).
#' @param dry_run Logical; `TRUE` (default) changes nothing.
#' @param assume_builder `"omop-duck-db"` to migrate a package build made before stamps existed.
#' @param data_cutoff `"auto"` (as the ETL) or the ISO date the database was built with; caps the rebuilt periods.
#' @param central_vocab Optional path to the central vocabulary file (needed for the lab concepts when the database
#'   uses vocabulary views).
#' @param force Logical; run every step even when the stamp says current.
#' @return `check_database_build()`: a list (`status`, `builder`, `built_with`, `rules`, `stale_rules`, `events`,
#'   `running`). `read_build_history()`: a data frame, one row per stamp. `migrate_database()`: a list (`status`,
#'   `dry_run`, `stale_rules`, `steps`).
#' @seealso `vignette("sister_site_guide")`, section "Upgrading a database built by an earlier release".
#' @name check_database_build
#' @export
check_database_build <- function(con) {
  hist <- read_build_history(con)
  running <- tryCatch(as.character(utils::packageVersion("omopduckdb")), error = function(e) NA_character_)
  if (nrow(hist) == 0L) {
    return(list(status = "unstamped", builder = NULL, built_with = NULL, rules = list(),
                stale_rules = names(.stored_rules), events = 0L, running = running))
  }
  rules <- list()
  built_with <- NULL
  builder <- NULL
  for (i in seq_len(nrow(hist))) {
    r <- tryCatch(jsonlite::fromJSON(hist$rules[[i]], simplifyVector = FALSE), error = function(e) list())
    if (identical(hist$event[[i]], "build")) {
      rules <- r
      built_with <- hist$package_version[[i]]
      builder <- hist$builder[[i]]
    } else if (identical(hist$event[[i]], "migrate")) {
      rules[names(r)] <- r
      if (is.null(builder)) builder <- hist$builder[[i]]
    }
  }
  stale <- names(.stored_rules)[vapply(names(.stored_rules), function(k) {
    is.null(rules[[k]]) || .version_lt(rules[[k]], .stored_rules[[k]])
  }, logical(1))]
  newest <- Reduce(function(a, b) if (.version_lt(a, b)) b else a, hist$package_version)
  status <- if (length(stale)) "stale" else if (!is.na(running) && .version_lt(running, newest)) "newer" else "current"
  list(status = status, builder = builder, built_with = built_with, rules = rules, stale_rules = stale,
       events = nrow(hist), running = running)
}

#' @rdname check_database_build
#' @export
read_build_history <- function(con) {
  have <- tolower(DBI::dbListTables(con))
  if (!(.build_table %in% have)) {
    return(data.frame(build_event_id = integer(), event = character(), builder = character(), language = character(),
                      package_version = character(), git_commit = character(), made_utc = character(),
                      rules = character(), detail = character(), stringsAsFactors = FALSE))
  }
  DBI::dbGetQuery(con, sprintf("SELECT * FROM %s ORDER BY build_event_id", .build_table))
}

#' @rdname check_database_build
#' @export
migrate_database <- function(db_path, dry_run = TRUE, assume_builder = NULL, data_cutoff = "auto",
                             central_vocab = NULL, force = FALSE) {
  if (!is.character(db_path) || length(db_path) != 1L || !nzchar(db_path)) {
    stop("`migrate_database()` expects `db_path` as a single file path string (disconnect any R connection to that file first).",
         call. = FALSE)
  }
  omop_etl <- .require_py_omop_etl("migrate_database")
  res <- omop_etl$migrate_database(as.character(db_path), dry_run = isTRUE(dry_run), assume_builder = assume_builder,
                                   data_cutoff = data_cutoff,
                                   central_vocab = if (is.null(central_vocab)) NULL else as.character(central_vocab),
                                   force = isTRUE(force))
  as.list(res)
}

.build_table <- "omop_duck_db_build"

# stored rule -> the package release that last changed it (same as Python omop_etl.db_build.STORED_RULES)
.stored_rules <- list(
  dispensing_end_date = "0.51.0",
  drug_era_by_ingredient = "0.50.0",
  lab_unit_and_result_concepts = "0.51.0",
  observation_period_domains = "0.50.0",
  orphan_rows_dropped = "0.50.0"
)

.stored_rule_text <- c(
  orphan_rows_dropped = "rows of patients missing from DEMOGRAPHIC dropped",
  dispensing_end_date = "dispensing end date = start + days_supply - 1",
  lab_unit_and_result_concepts = "lab unit and qualitative-result concepts",
  observation_period_domains = "observation periods include observations, devices and death",
  drug_era_by_ingredient = "drug eras per RxNorm ingredient with gap_days"
)

.version_lt <- function(a, b) {
  pv <- function(v) {
    v <- sub("[-+].*$", "", as.character(v %||% "0"))
    p <- suppressWarnings(as.integer(gsub("[^0-9]", "", strsplit(v, ".", fixed = TRUE)[[1]])))
    p[is.na(p)] <- 0L
    c(p, rep(0L, 3L))[1:3]
  }
  x <- pv(a)
  y <- pv(b)
  for (i in 1:3) if (x[i] != y[i]) return(x[i] < y[i])
  FALSE
}

# Write one stamp row (R ETL). Same table and columns as Python omop_etl.db_build.record_build().
.record_build <- function(con, event = "build", detail = list()) {
  DBI::dbExecute(con, sprintf("CREATE TABLE IF NOT EXISTS %s (build_event_id INTEGER, event VARCHAR, builder VARCHAR,
    language VARCHAR, package_version VARCHAR, git_commit VARCHAR, made_utc VARCHAR, rules VARCHAR, detail VARCHAR)",
    .build_table))
  nid <- DBI::dbGetQuery(con, sprintf("SELECT COALESCE(MAX(build_event_id), 0) + 1 AS n FROM %s", .build_table))$n[[1]]
  rules <- .stored_rules[order(names(.stored_rules))]
  DBI::dbExecute(con, sprintf("INSERT INTO %s VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", .build_table),
                 params = list(as.integer(nid), event, "omop-duck-db", "R",
                               tryCatch(as.character(utils::packageVersion("omopduckdb")), error = function(e) NA_character_),
                               .build_commit(), format(Sys.time(), "%Y-%m-%dT%H:%M:%S+00:00", tz = "UTC"),
                               as.character(jsonlite::toJSON(rules, auto_unbox = TRUE)),
                               as.character(jsonlite::toJSON(detail, auto_unbox = TRUE, null = "null"))))
  invisible(nid)
}

# The commit the running package was built from, or NA: the `RemoteSha` an install from GitHub records (pak, remotes), or
# the checkout's HEAD when the package is loaded from its own git checkout (pkgload::load_all). Never a guess: the commit of
# another repository, or of a checkout the installed package may not match, would be a wrong stamp. Python follows the
# same rule (omop_etl.db_build._build_commit: its checkout, else the commit a pip install from git recorded).
.build_commit <- function() {
  sha <- tryCatch(utils::packageDescription("omopduckdb")[["RemoteSha"]], error = function(e) NULL)
  if (is.character(sha) && length(sha) == 1L && grepl("^[0-9a-f]{40}$", sha)) return(sha)
  dir <- tryCatch(system.file(package = "omopduckdb"), error = function(e) "")
  if (nzchar(dir) && file.exists(file.path(dir, ".git")) && file.exists(file.path(dir, "DESCRIPTION"))) {
    out <- .git_commit(dir)
    if (!is.null(out)) return(out)
  }
  NA_character_
}

.build_warned <- new.env(parent = emptyenv())

# What "once" is counted by: the file of the database behind `con` (normalised, so two connections to one file share it),
# or NULL for an in-memory database, which is marked on its connection instead (.warned_here / .mark_warned_here): a
# pointer address can be reused by the next connection, so it cannot be the key.
.warn_key <- function(con) {
  path <- tryCatch(DBI::dbGetQuery(con, "SELECT path FROM duckdb_databases() WHERE database_name = current_database()")$path[[1]],
                   error = function(e) NA_character_)
  if (length(path) == 1L && !is.na(path) && nzchar(path) && path != ":memory:") {
    return(paste0("file:", normalizePath(path, winslash = "/", mustWork = FALSE)))
  }
  NULL
}

.warned_here <- function(con) {
  isTRUE(tryCatch(DBI::dbGetQuery(con, "SELECT getvariable('omopduckdb_build_warned') AS w")$w[[1]], error = function(e) FALSE))
}

.mark_warned_here <- function(con) {
  tryCatch(DBI::dbExecute(con, "SET VARIABLE omopduckdb_build_warned = true"), error = function(e) NULL)
  invisible(NULL)
}

# Warn once per database file (once per connection for an in-memory database) when its build is stale, unknown or newer.
# Never stops a study.
.warn_if_stale <- function(con) {
  key <- .warn_key(con)
  if (if (is.null(key)) .warned_here(con) else exists(key, envir = .build_warned, inherits = FALSE)) return(invisible(NULL))
  res <- tryCatch(check_database_build(con), error = function(e) NULL)
  if (is.null(res)) return(invisible(NULL))
  guide <- 'vignette("sister_site_guide"), section "Upgrading a database built by an earlier release"'
  msg <- switch(res$status,
    stale = sprintf("this database was built by %s %s under older stored rules: %s. migrate_database(db_path, dry_run = TRUE) shows what it would change; or rebuild. See %s.",
                    res$builder %||% "omop-duck-db", res$built_with %||% "?",
                    paste(.stored_rule_text[res$stale_rules], collapse = "; "), guide),
    unstamped = sprintf("this database has no omop-duck-db build stamp (another builder, or a package build before 0.51.0), so the package cannot tell which stored rules it holds (observation periods, drug eras, dispensing end dates, lab unit concepts, orphan rows). See %s.", guide),
    newer = sprintf("this database was built by a newer omop-duck-db than the one running (%s); its stored rules may be ones this version does not know.", res$running),
    NULL)
  if (!is.null(msg)) {
    if (is.null(key)) .mark_warned_here(con) else assign(key, TRUE, envir = .build_warned)
    if (identical(res$status, "unstamped")) {
      # informational (C510 review, 2026-12-14): a database built outside the package carries no stamp, which is expected; a
      # message of class "omopduckdb_build_note", as Python's DatabaseBuildNote, not a warning. Stale or newer stay warnings.
      message(structure(class = c("omopduckdb_build_note", "message", "condition"),
                        list(message = paste0(msg, "\n"), call = NULL)))
    } else {
      warning(msg, call. = FALSE)
    }
  }
  invisible(res)
}
