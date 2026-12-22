#' SHA-256 of a file (alias used by run manifests)
#' @param path File path.
#' @return Lower-case hex digest.
#' @keywords internal
#' @noRd
.file_sha256 <- function(path) digest::digest(file = path, algo = "sha256", serialize = FALSE)

#' Start a reproducibility manifest for a pipeline run
#'
#' Records versions, seeds, the SHA-256 of input files and of the feature spec, the git commit, wall time and the
#' cohort size at each attrition step. Mirror of `omop_etl.run_manifest.RunManifest`; the JSON files are interchangeable.
#' Add steps with [run_manifest_add_step()] and finish with [write_run_manifest()].
#'
#' @param entry_point Name of the pipeline step (e.g. `"cohort define"`).
#' @param seeds Named list of random seeds.
#' @param inputs Character vector of input files to hash.
#' @param feature_spec Optional path to the feature spec.
#' @param extra Named list of extra provenance.
#' @param git_dir Directory in which to run `git rev-parse HEAD`.
#' @param con Optional DBI connection to the OMOP DuckDB the run used: its provenance stamp ([run_provenance()]: package,
#'   DuckDB and vocabulary versions, database fingerprint) goes into the manifest.
#' @param options Optional named list of the run options sites must share to be pooled (compared by
#'   [check_pooling_compatibility()]).
#' @return An environment of class `run_manifest` (mutable, so steps can be added in place).
#' @export
run_manifest <- function(entry_point, seeds = list(), inputs = character(), feature_spec = NULL, extra = list(),
                         git_dir = NULL, con = NULL, options = NULL) {
  m <- new.env(parent = emptyenv())
  m$entry_point <- entry_point; m$seeds <- as.list(seeds); m$inputs <- as.character(inputs)
  m$feature_spec <- feature_spec; m$extra <- as.list(extra); m$attrition <- list(); m$git_dir <- git_dir
  m$provenance <- if (is.null(con)) NULL else run_provenance(con)
  m$options <- if (is.null(options)) NULL else as.list(options)
  m$t0 <- Sys.time(); m$started <- format(Sys.time(), "%Y-%m-%dT%H:%M:%S+00:00", tz = "UTC")
  class(m) <- "run_manifest"
  m
}

#' Add an input file or an attrition step to a run manifest
#' @param m A `run_manifest`.
#' @param step Step name.
#' @param n Cohort size (rows) after the step.
#' @param ... Extra named values stored with the step.
#' @return `m`, invisibly.
#' @export
run_manifest_add_step <- function(m, step, n, ...) {
  m$attrition[[length(m$attrition) + 1L]] <- c(list(step = as.character(step), n = as.integer(n)), list(...))
  invisible(m)
}

#' @rdname run_manifest_add_step
#' @param path Input file path to record (hashed when the manifest is written).
#' @export
run_manifest_add_input <- function(m, path) {
  m$inputs <- c(m$inputs, as.character(path))
  invisible(m)
}

.git_commit <- function(dir) {
  git <- Sys.which("git")
  if (!nzchar(git)) return(NULL)
  out <- tryCatch(suppressWarnings(system2(git, c(if (!is.null(dir)) c("-C", shQuote(dir)), "rev-parse", "HEAD"),
                                           stdout = TRUE, stderr = FALSE)), error = function(e) character())
  if (length(out) == 1L && grepl("^[0-9a-f]{40}$", out)) out else NULL
}

#' Write `run_manifest.json`
#' @param m A `run_manifest`.
#' @param path Output path.
#' @return The path, invisibly.
#' @export
write_run_manifest <- function(m, path = "run_manifest.json") {
  pk <- vapply(c("omopduckdb", "duckdb", "DBI", "jsonlite"), function(p) {
    v <- tryCatch(as.character(utils::packageVersion(p)), error = function(e) NA_character_); v
  }, character(1))
  d <- list(manifest_version = 2L, entry_point = m$entry_point, started = m$started,
            wall_time_seconds = round(as.numeric(difftime(Sys.time(), m$t0, units = "secs")), 3),
            r_version = R.version.string, platform = R.version$platform,
            packages = as.list(pk), seeds = m$seeds, git_commit = .git_commit(m$git_dir),
            inputs = stats::setNames(lapply(m$inputs, .file_sha256), m$inputs),
            feature_spec = if (is.null(m$feature_spec)) NULL else list(path = m$feature_spec, sha256 = .file_sha256(m$feature_spec)),
            attrition = m$attrition, extra = m$extra,
            provenance = if (is.null(m$provenance)) run_provenance(NULL) else m$provenance,
            options = m$options)
  dir.create(dirname(path), showWarnings = FALSE, recursive = TRUE)
  jsonlite::write_json(d, path, auto_unbox = TRUE, null = "null", na = "null", pretty = TRUE, digits = NA)
  invisible(path)
}

#' Verify the inputs recorded in a run manifest
#'
#' Re-hashes every recorded input and output (and the feature spec) and optionally compares attrition counts, so a changed input
#' file fails before scoring. Mirror of `omop_etl.run_manifest.verify_manifest`.
#'
#' @param path Path to `run_manifest.json`.
#' @param base_dir Directory against which relative input paths resolve (default: working directory).
#' @param attrition Optional list of `list(step =, n =)` from a re-run, compared with the manifest.
#' @return The manifest (a list), invisibly, when everything matches; otherwise a `manifest_verification_error`.
#' @export
verify_manifest <- function(path, base_dir = getwd(), attrition = NULL) {
  m <- jsonlite::fromJSON(path, simplifyVector = FALSE)
  problems <- character()
  entries <- utils::modifyList(as.list(m$inputs), as.list(m$outputs))  # Python manifests also list the files the run wrote
  if (!is.null(m$feature_spec)) entries[[m$feature_spec$path]] <- m$feature_spec$sha256
  for (nm in names(entries)) {
    f <- if (grepl("^([A-Za-z]:|/|\\\\)", nm)) nm else file.path(base_dir, nm)
    if (!file.exists(f)) problems <- c(problems, sprintf("%s: file not found", nm))
    else if (!identical(.file_sha256(f), entries[[nm]])) problems <- c(problems, sprintf("%s: SHA-256 changed since the manifest was written", nm))
  }
  if (!is.null(attrition)) {
    old <- vapply(m$attrition, function(a) paste0(a$step, "=", a$n), character(1))
    new <- vapply(attrition, function(a) paste0(a$step, "=", as.integer(a$n)), character(1))
    if (!identical(old, new)) problems <- c(problems, sprintf("attrition counts differ: manifest [%s] vs rerun [%s]",
                                                              paste(old, collapse = ", "), paste(new, collapse = ", ")))
  }
  if (length(problems)) {
    stop(structure(class = c("manifest_verification_error", "error", "condition"),
                   list(message = paste0("Manifest verification failed:\n  ", paste(problems, collapse = "\n  ")), call = NULL)))
  }
  invisible(m)
}

#' Identity of an OMOP DuckDB: a fingerprint over its tables, columns, types and row counts
#'
#' A SHA-256 over every table of the connection's current schema, its columns and types, and its row count, so two runs on
#' the same CDM give the same value and a reloaded or changed CDM gives another. It reads no file bytes and holds no path,
#' file name or count (a path can name a site). The same value as Python's `omop_etl.run_manifest.database_fingerprint()`
#' and as the fingerprint in [dqd_provenance()].
#'
#' A view counts by name only: the vocabulary tables of a site database can be views over an attached `central_vocab`, which
#' cannot be read when the file is opened alone, and the fingerprint must be the same with and without the vocabulary file.
#'
#' @param con A DBI connection to a DuckDB database.
#' @return A named list: `database_fingerprint` (`"sha256:..."`) and `database_tables`.
#' @export
database_fingerprint <- function(con) {
  where <- "WHERE table_catalog = current_database() AND table_schema = current_schema()"
  here <- DBI::dbGetQuery(con, "SELECT current_database() AS db, current_schema() AS sch")
  views <- DBI::dbGetQuery(con, paste("SELECT lower(table_name) AS t FROM information_schema.tables", where, "AND table_type = 'VIEW'"))$t
  cols <- DBI::dbGetQuery(con, paste(
    "SELECT lower(table_name) AS t, lower(column_name) AS c, upper(data_type) AS d FROM information_schema.columns",
    where, "ORDER BY 1, ordinal_position"))
  tabs <- sort(unique(c(cols$t, views)), method = "radix")
  lines <- vapply(tabs, function(t) {
    if (t %in% views) return(sprintf("%s|view\n", t))
    # the full name: a temporary view of the same name must not be counted instead
    n <- as.numeric(DBI::dbGetQuery(con, sprintf("SELECT count(*) FROM %s.%s.%s", .dqd_q(here$db), .dqd_q(here$sch), .dqd_q(t)))[[1]][[1]])
    sel <- cols$t == t
    sprintf("%s|%s|%.0f\n", t, paste0(cols$c[sel], ":", cols$d[sel], collapse = ","), n)
  }, character(1))
  list(database_fingerprint = paste0("sha256:", digest::digest(paste(lines, collapse = ""), algo = "sha256", serialize = FALSE)),
       database_tables = length(tabs))
}

#' Provenance stamp of a run: package, DuckDB and vocabulary versions and the database fingerprint
#'
#' What every output of a run carries, so results from several sites can be checked before they are pooled
#' ([check_pooling_compatibility()]). `vocabulary_version` is the Athena release row of the `vocabulary` table
#' (`vocabulary_id = 'None'`), else that row in an attached `central_vocab`, else `cdm_source.vocabulary_version` (free text a
#' site wrote, so attach the vocabulary file first when there is one); `cdm_version` is `cdm_source.cdm_version`. Nothing in it
#' names a site, a path or a count. Mirror of
#' Python's `omop_etl.run_manifest.run_provenance()` (same keys; `language` is `"R"` here).
#'
#' @param con Optional DBI connection to an OMOP DuckDB. Without it the database keys are `NULL`.
#' @return A named list: `package`, `package_version`, `language`, `language_version`, `duckdb_version`,
#'   `vocabulary_version`, `cdm_version`, `database_fingerprint`, `database_tables`.
#' @export
run_provenance <- function(con = NULL) {
  ver <- function(p) tryCatch(as.character(utils::packageVersion(p)), error = function(e) NULL)
  out <- list(package = "omop-duck-db", package_version = ver("omopduckdb"), language = "R",
              language_version = paste(R.version$major, R.version$minor, sep = "."), duckdb_version = ver("duckdb"),
              vocabulary_version = NULL, cdm_version = NULL, database_fingerprint = NULL, database_tables = NULL)
  if (is.null(con)) return(out)
  fp <- tryCatch(database_fingerprint(con), error = function(e) {
    warning("the database could not be fingerprinted: a later change to it will not be detected", call. = FALSE)
    NULL
  })
  if (!is.null(fp)) out[names(fp)] <- fp
  one <- function(sql) {
    v <- tryCatch(DBI::dbGetQuery(con, sql)[[1]], error = function(e) NULL)
    if (length(v) && !is.na(v[[1]])) as.character(v[[1]]) else NULL
  }
  vocab <- one("SELECT vocabulary_version FROM vocabulary WHERE vocabulary_id = 'None' AND vocabulary_version IS NOT NULL LIMIT 1")
  if (is.null(vocab)) vocab <- one("SELECT max(vocabulary_version) FROM central_vocab.main.vocabulary WHERE vocabulary_id = 'None'")
  # the ETL writes 'Unknown' there when it found no release row: not a release
  if (is.null(vocab)) vocab <- one("SELECT max(vocabulary_version) FROM cdm_source WHERE lower(trim(vocabulary_version)) NOT IN ('', 'unknown')")
  out["vocabulary_version"] <- list(vocab)
  out["cdm_version"] <- list(one("SELECT max(cdm_version) FROM cdm_source"))
  out
}

.pooling_checks <- c(
  package_version = "omop-duck-db version: cohort, feature and model defaults change between releases",
  duckdb_version = "DuckDB major.minor: a 2.x database cannot be read by 1.x, and aggregate float sums can differ between lines",
  vocabulary_version = "OMOP vocabulary release: concept hierarchies (concept_ancestor) decide which codes a feature counts",
  cdm_version = "OMOP CDM major.minor (cdm_source.cdm_version): tables and columns differ between 5.3 and 5.4",
  options = "the run options the sites were asked to use (window, preset, decisions ...): pooled cells must mean the same thing")

.major_minor <- function(v) if (is.null(v)) NULL else paste(utils::head(strsplit(as.character(v), ".", fixed = TRUE)[[1]], 2), collapse = ".")

.cdm_major_minor <- function(v) {
  if (is.null(v) || !nzchar(trimws(as.character(v)))) return(NULL)
  m <- regmatches(as.character(v), regexpr("[0-9]+(\\.[0-9]+)?", as.character(v)))
  if (length(m)) m else trimws(as.character(v))
}

# Version 2 provenance first, then version 1 keys (packages, vocabulary), then a top-level or extra value (hand-made or
# federated manifests). Same order as Python's run_manifest._stamp().
.manifest_stamp <- function(man) {
  # the ETL writes "Unknown" when it found no release row: not a release two sites can share
  release <- function(v) if (is.null(v) || tolower(trimws(as.character(v))) %in% c("", "unknown")) NULL else v
  # [[ ]] (exact names), not $: `man$vocabulary` would partially match a top-level `vocabulary_version`
  g <- function(x, k) if (is.list(x)) x[[k, exact = TRUE]] else NULL
  prov <- g(man, "provenance"); pk <- g(man, "packages"); voc <- g(man, "vocabulary"); ext <- g(man, "extra")
  first <- function(...) { for (v in list(...)) if (!is.null(v) && length(v) && !identical(v, "")) return(v); NULL }
  list(package_version = first(g(prov, "package_version"), g(pk, "omop-duck-db"), g(pk, "omopduckdb"), g(man, "package_version"),
                               g(ext, "package_version")),
       duckdb_version = .major_minor(first(g(prov, "duckdb_version"), g(pk, "duckdb"), g(man, "duckdb_version"), g(ext, "duckdb_version"))),
       vocabulary_version = first(release(g(prov, "vocabulary_version")), release(g(voc, "vocabulary_version")),
                                  release(g(man, "vocabulary_version")), release(g(ext, "vocabulary_version"))),
       cdm_version = .cdm_major_minor(first(g(prov, "cdm_version"), g(man, "cdm_version"), g(ext, "cdm_version"))),
       options = g(man, "options"))
}

.canon_json <- function(x) {
  srt <- function(v) if (is.list(v) && !is.null(names(v))) lapply(v[order(names(v))], srt) else if (is.list(v)) lapply(v, srt) else v
  as.character(jsonlite::toJSON(srt(x), auto_unbox = TRUE, null = "null", digits = NA))
}

#' Check that site outputs were made with the same versions and options before pooling them
#'
#' Compares the sites' manifests (from [write_run_manifest()], or Python's `RunManifest` / site summary packages):
#' `package_version` exactly, `duckdb_version` by major.minor, `vocabulary_version` exactly, `cdm_version` by major.minor, and
#' `options` key by key. A value known at some sites but unknown at others is a difference too, and so is a version, or
#' the `options`, that no site recorded, since nothing shows that the sites agree; it is also listed under `unrecorded`. Version 1 manifests (before the provenance stamp) are
#' read from their `packages` and `vocabulary` entries, then from top-level or `extra` values. This is the package's one pooling
#' check: every entry point that pools site outputs calls it. Mirror of Python's
#' `omop_etl.run_manifest.check_pooling_compatibility()`.
#'
#' @param manifests Named list: anonymous site label -> a manifest (a list) or the path of its JSON file.
#' @param allow Checks whose differences are accepted (recorded in the report), or `"all"`.
#' @param checks Which of `package_version`, `duckdb_version`, `vocabulary_version`, `cdm_version`, `options` to compare.
#' @return The report, invisibly, when nothing fails: `sites`, `values` (per check: value -> labels), `differences`,
#'   `allowed`, `unrecorded`. Otherwise an error of class `pooling_compatibility_error` whose `report` element holds the same.
#' @examples
#' source(system.file("examples", "small_cdm.R", package = "omopduckdb"))   # small_cdm(): a synthetic database
#' db <- small_cdm()
#' con <- omop_connect(db, read_only = TRUE)
#' manifest <- function(followup_days) {
#'   path <- tempfile(fileext = ".json")
#'   write_run_manifest(run_manifest("example", con = con, options = list(followup_days = followup_days)), path)
#'   path
#' }
#' # Same versions and options: passes
#' report <- check_pooling_compatibility(list("Site A" = manifest(30), "Site B" = manifest(30)))
#' report$sites
#' # Another follow-up window at one site: refused, with the reason
#' try(check_pooling_compatibility(list("Site A" = manifest(30), "Site B" = manifest(90))))
#' DBI::dbDisconnect(con, shutdown = TRUE)
#' unlink(db)
#' @export
check_pooling_compatibility <- function(manifests, allow = character(), checks = names(.pooling_checks)) {
  if (is.null(names(manifests)) || any(!nzchar(names(manifests)))) stop("manifests must be a named list (site label -> manifest).")
  bad <- setdiff(checks, names(.pooling_checks))
  if (length(bad)) stop(sprintf("unknown pooling check(s) %s; choose from %s", paste(bad, collapse = ", "), paste(names(.pooling_checks), collapse = ", ")))
  unknown <- setdiff(allow, c(names(.pooling_checks), "all"))
  if (length(unknown)) stop(sprintf("allow: unknown name(s) %s; give %s or 'all'", paste(unknown, collapse = ", "), paste(names(.pooling_checks), collapse = ", ")))
  stamps <- lapply(manifests, function(m) .manifest_stamp(if (is.character(m)) jsonlite::fromJSON(m, simplifyVector = FALSE) else m))
  labs <- names(stamps)
  values <- list(); differences <- list()
  for (ck in checks) {
    if (ck == "options" && length(stamps) > 1L && all(vapply(stamps, function(s) is.null(s$options), logical(1)))) {
      values[[ck]] <- list(unknown = labs)
      differences[[length(differences) + 1L]] <- list(check = ck, values = values[[ck]])
      next
    }
    if (ck == "options") {
      opts <- lapply(stamps, function(s) s$options)
      keys <- sort(unique(unlist(lapply(opts, names))))
      diff_keys <- Filter(function(k) length(unique(vapply(opts, function(o) .canon_json(o[[k]]), character(1)))) > 1, keys)
      known <- !vapply(opts, is.null, logical(1))
      if (any(known) && !all(known)) diff_keys <- c("(options not recorded at some sites)", diff_keys)
      key <- vapply(opts, .canon_json, character(1))
      by <- split(labs, key)
      values[[ck]] <- by
      if (length(diff_keys)) differences[[length(differences) + 1L]] <- list(check = ck, keys = diff_keys, values = by)
      next
    }
    key <- vapply(stamps, function(s) if (is.null(s[[ck]])) "unknown" else as.character(s[[ck]]), character(1))
    by <- split(labs, key)
    values[[ck]] <- by
    if (length(by) > 1L || (length(stamps) > 1L && "unknown" %in% names(by))) differences[[length(differences) + 1L]] <- list(check = ck, values = by)
  }
  is_allowed <- vapply(differences, function(d) "all" %in% allow || d$check %in% allow, logical(1))
  unrecorded <- Filter(function(ck) ck != "options" && identical(names(values[[ck]]), "unknown"), checks)
  if ("options" %in% checks && length(stamps) && all(vapply(stamps, function(s) is.null(s$options), logical(1))))
    unrecorded <- c(unrecorded, "options")
  report <- list(sites = sort(labs), values = values, differences = differences,
                 allowed = vapply(differences[is_allowed], function(d) d$check, character(1)),
                 unrecorded = as.character(unrecorded))
  failing <- differences[!is_allowed]
  if (length(failing)) {
    lines <- vapply(failing, function(d) {
      vals <- paste(vapply(sort(names(d$values)), function(v) paste0(v, ": ", paste(sort(d$values[[v]]), collapse = ", ")), character(1)), collapse = "; ")
      sprintf("  %s%s %s -> %s\n    why it matters: %s", d$check,
              if (!is.null(d$keys)) paste0(" (keys: ", paste(d$keys, collapse = ", "), ")") else "",
              if (identical(names(d$values), "unknown")) "was not recorded by any site" else "differs across sites", vals, .pooling_checks[[d$check]])
    }, character(1))
    stop(structure(class = c("pooling_compatibility_error", "error", "condition"),
                   list(message = paste0("the site outputs cannot be pooled as they are:\n", paste(lines, collapse = "\n"),
                                         "\nRe-run the sites on the same release, DuckDB line, vocabulary, CDM version and options, or name the check(s) in ",
                                         "allow = (allow_mismatch = in the pooling functions) to pool anyway (the difference is then recorded)."),
                        call = NULL, report = report)))
  }
  invisible(report)
}
