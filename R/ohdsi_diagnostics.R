#' Prepare a scratch copy of a DuckDB CDM with materialized vocabulary tables
#'
#' HADES (`DatabaseConnector`) and `CDMConnector` open a single DuckDB file and cannot
#' `ATTACH` an external `central_vocab` database. If any vocabulary tables in the copy
#' are `VIEW`s referencing `central_vocab`, this helper attaches the vocabulary database,
#' materializes those views into real tables in the scratch copy, and detaches it.
#' The original `cdm_path` is never modified.
#'
#' @param cdm_path Path to the source DuckDB CDM file.
#' @param vocab_db Optional path to the central vocabulary DuckDB file. If `NULL`,
#'   auto-discovers a sibling vocabulary file or `OMOP_CENTRAL_VOCAB` / `OMOP_VOCAB_DUCKDB`.
#' @return Path to the temporary scratch `.duckdb` file (caller must unlink).
#' @keywords internal
#' @noRd
.prepare_scratch_cdm <- function(cdm_path, vocab_db = NULL) {
  if (!is.character(cdm_path) || length(cdm_path) != 1L || is.na(cdm_path) || !file.exists(cdm_path)) {
    stop("`cdm_path` must be an existing DuckDB file path.", call. = FALSE)
  }
  scratch <- tempfile(fileext = ".duckdb")
  if (!file.copy(cdm_path, scratch, overwrite = TRUE)) {
    stop(sprintf("Failed to copy '%s' to scratch path '%s'.", cdm_path, scratch), call. = FALSE)
  }

  con <- DBI::dbConnect(duckdb::duckdb(), dbdir = scratch, read_only = FALSE)
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE), add = TRUE)

  vocab_tables <- c(
    "concept", "concept_relationship", "concept_ancestor", "concept_synonym",
    "vocabulary", "relationship", "concept_class", "domain", "drug_strength"
  )
  views_df <- DBI::dbGetQuery(
    con,
    "SELECT table_name FROM information_schema.tables
     WHERE table_schema = 'main' AND table_type = 'VIEW'"
  )
  view_names <- intersect(tolower(views_df$table_name), vocab_tables)

  if (length(view_names) > 0L) {
    vpath <- vocab_db
    if (is.null(vpath)) {
      vpath <- discover_sibling_vocab(cdm_path)
    }
    if (is.null(vpath) || !nzchar(vpath)) {
      env_v <- Sys.getenv("OMOP_VOCAB_DUCKDB", unset = "")
      if (nzchar(env_v) && file.exists(env_v)) vpath <- env_v
    }
    if (is.null(vpath) || !file.exists(vpath)) {
      stop(
        "CDM contains vocabulary views into `central_vocab`, but no vocabulary DuckDB was found. ",
        "Pass `vocab_db` or set OMOP_CENTRAL_VOCAB / OMOP_VOCAB_DUCKDB.",
        call. = FALSE
      )
    }
    DBI::dbExecute(con, sprintf("ATTACH '%s' AS central_vocab (READ_ONLY)", gsub("'", "''", normalizePath(vpath, winslash = "/", mustWork = TRUE))))
    on.exit(try(DBI::dbExecute(con, "DETACH central_vocab"), silent = TRUE), add = TRUE)

    for (tbl in view_names) {
      tmp <- paste0(tbl, "__mat")
      DBI::dbExecute(con, sprintf("CREATE OR REPLACE TABLE %s AS SELECT * FROM %s", tmp, tbl))
      DBI::dbExecute(con, sprintf("DROP VIEW IF EXISTS %s", tbl))
      DBI::dbExecute(con, sprintf("ALTER TABLE %s RENAME TO %s", tmp, tbl))
    }
    DBI::dbExecute(con, "DETACH central_vocab")
  }
  DBI::dbExecute(con, "CHECKPOINT")
  scratch
}

.validate_min_cell_count <- function(min_cell_count) {
  if (length(min_cell_count) != 1L || is.na(min_cell_count) || !is.numeric(min_cell_count) ||
      min_cell_count < 0 || min_cell_count != round(min_cell_count)) {
    stop("`min_cell_count` must be a single non-negative whole number.", call. = FALSE)
  }
  as.integer(min_cell_count)
}

.validate_database_id <- function(database_id) {
  if (!is.character(database_id) || length(database_id) != 1L || is.na(database_id) ||
      !nzchar(database_id) || grepl("[/\\\\]", database_id)) {
    stop("`database_id` must be a non-empty site label without path separators.", call. = FALSE)
  }
  database_id
}

.require_packages <- function(pkgs, fn_name) {
  missing <- pkgs[!vapply(pkgs, requireNamespace, logical(1L), quietly = TRUE)]
  if (length(missing) > 0L) {
    stop(
      sprintf("%s requires optional package(s): %s.", fn_name, paste(missing, collapse = ", ")),
      call. = FALSE
    )
  }
}

.ensure_cohort_sql <- function(cohorts) {
  if (!is.data.frame(cohorts) || !all(c("cohortId", "cohortName") %in% names(cohorts))) {
    stop("`cohorts` must be a data.frame with at least `cohortId` and `cohortName`.", call. = FALSE)
  }
  if (!"sql" %in% names(cohorts)) {
    cohorts$sql <- NA_character_
  }
  need_sql <- is.na(cohorts$sql) | !nzchar(trimws(cohorts$sql))
  if (any(need_sql)) {
    if (!"json" %in% names(cohorts) || any(is.na(cohorts$json[need_sql]) | !nzchar(trimws(cohorts$json[need_sql])))) {
      stop("Rows without `sql` must provide Circe `json`.", call. = FALSE)
    }
    .require_packages("CirceR", "Compiling Circe JSON to SQL")
    for (i in which(need_sql)) {
      expr <- CirceR::cohortExpressionFromJson(cohorts$json[[i]])
      opts <- CirceR::createGenerateOptions(generateStats = TRUE)
      cohorts$sql[[i]] <- CirceR::buildCohortQuery(expr, opts)
    }
  }
  cohorts
}

.extract_codelist_from_cohorts <- function(con, cohorts) {
  if (!"json" %in% names(cohorts) || all(is.na(cohorts$json) | !nzchar(trimws(cohorts$json)))) {
    stop("`cohorts` must include a `json` column with Circe concept sets.", call. = FALSE)
  }
  has_ca <- DBI::dbExistsTable(con, "concept_ancestor")
  codelist <- list()
  for (i in seq_len(nrow(cohorts))) {
    j <- cohorts$json[[i]]
    if (is.na(j) || !nzchar(trimws(j))) next
    parsed <- jsonlite::fromJSON(j, simplifyVector = FALSE)
    csets <- parsed$ConceptSets
    if (is.null(csets) || length(csets) == 0L) next
    for (cs in csets) {
      cs_name <- cs$name
      if (is.null(cs_name) || !nzchar(cs_name)) {
        cs_name <- sprintf("cohort_%s_cs_%s", cohorts$cohortId[[i]], cs$id)
      }
      # Disambiguate duplicate names across cohorts
      key <- make.names(cs_name)
      if (key %in% names(codelist)) {
        key <- sprintf("%s_c%s", key, cohorts$cohortId[[i]])
      }
      items <- cs$expression$items
      if (is.null(items) || length(items) == 0L) next
      inc_ids <- integer(0)
      exc_ids <- integer(0)
      for (it in items) {
        cid <- as.integer(it$concept$CONCEPT_ID)
        if (is.na(cid)) next
        desc <- isTRUE(it$includeDescendants)
        ids <- cid
        if (desc && has_ca) {
          d_rows <- DBI::dbGetQuery(
            con,
            sprintf("SELECT descendant_concept_id FROM concept_ancestor WHERE ancestor_concept_id = %d", cid)
          )
          if (nrow(d_rows) > 0L) {
            ids <- unique(c(cid, as.integer(d_rows$descendant_concept_id)))
          }
        }
        if (isTRUE(it$isExcluded)) {
          exc_ids <- unique(c(exc_ids, ids))
        } else {
          inc_ids <- unique(c(inc_ids, ids))
        }
      }
      final_ids <- sort(unique(setdiff(inc_ids, exc_ids)))
      if (length(final_ids) > 0L) {
        codelist[[key]] <- final_ids
      }
    }
  }
  if (length(codelist) == 0L) {
    stop("No concept sets found in `cohorts$json`.", call. = FALSE)
  }
  codelist
}

#' Build a `cohortDefinitionSet` for all shipped cohorts in `inst/cohorts/`
#'
#' Includes the eDERRI target and outcome cohorts from [cohort_definition_set()] plus
#' the diabetes phenotype and the three metformin-only prediabetes/PCOS variants.
#'
#' @param cohorts_dir Directory holding the shipped cohort files (default [cohort_definitions_dir()]).
#' @return A data frame with columns `cohortId`, `cohortName`, `sql`, `json`.
#' @export
shipped_cohort_definition_set <- function(cohorts_dir = cohort_definitions_dir()) {
  base_cds <- cohort_definition_set(cohorts_dir = cohorts_dir)
  extra_files <- list(
    list(id = 3L, name = "Diabetes mellitus phenotype", file = "diabetes_phenotype.circe.json"),
    list(id = 4L, name = "Metformin-only prediabetes/PCOS (both)", file = "metformin_only_prediabetes_pcos_both.circe.json"),
    list(id = 5L, name = "Metformin-only prediabetes/PCOS (ICD-10)", file = "metformin_only_prediabetes_pcos_icd10.circe.json"),
    list(id = 6L, name = "Metformin-only prediabetes/PCOS (SNOMED)", file = "metformin_only_prediabetes_pcos_snomed.circe.json")
  )
  extra_rows <- lapply(extra_files, function(x) {
    path <- file.path(cohorts_dir, x$file)
    if (!file.exists(path)) stop(sprintf("Cohort file not found: %s", path), call. = FALSE)
    j <- paste(readLines(path, warn = FALSE, encoding = "UTF-8"), collapse = "\n")
    sql_val <- NA_character_
    if (requireNamespace("CirceR", quietly = TRUE)) {
      expr <- CirceR::cohortExpressionFromJson(j)
      sql_val <- CirceR::buildCohortQuery(expr, CirceR::createGenerateOptions(generateStats = TRUE))
    }
    data.frame(
      cohortId = x$id,
      cohortName = x$name,
      sql = sql_val,
      json = j,
      stringsAsFactors = FALSE
    )
  })
  rbind(base_cds, do.call(rbind, extra_rows))
}

#' Run OHDSI CohortDiagnostics on a DuckDB CDM
#'
#' Copies `cdm_path` to a scratch file (so the source database is never modified),
#' materializes any vocabulary views into real tables, generates the cohorts with
#' `CohortGenerator`, runs `CohortDiagnostics::executeDiagnostics()`, and writes
#' a zipped OHDSI review bundle in `out_dir`.
#'
#' @param cdm_path Path to the source DuckDB CDM file.
#' @param out_dir Directory where the diagnostics output and zip bundle are written.
#' @param cohorts A `cohortDefinitionSet` data frame (default [cohort_definition_set()]).
#'   Pass [shipped_cohort_definition_set()] to include all six shipped cohorts.
#' @param min_cell_count Minimum cell count for small-cell suppression (default `5L`).
#' @param database_id Site label used in output file names and metadata (default `"site"`).
#' @param vocab_db Optional path to the central vocabulary DuckDB file.
#' @param run_inclusion_statistics,run_included_source_concepts,run_orphan_concepts,run_time_series,run_visit_context,run_breakdown_index_events,run_incidence_rate,run_cohort_relationship,run_temporal_cohort_characterization
#'   Logical flags forwarded to `CohortDiagnostics::executeDiagnostics()`.
#' @return Invisibly, the path to the generated zip archive in `out_dir`.
#' @export
run_cohort_diagnostics <- function(cdm_path,
                                   out_dir,
                                   cohorts = cohort_definition_set(),
                                   min_cell_count = 5L,
                                   database_id = "site",
                                   vocab_db = NULL,
                                   run_inclusion_statistics = FALSE,
                                   run_included_source_concepts = FALSE,
                                   run_orphan_concepts = FALSE,
                                   run_time_series = FALSE,
                                   run_visit_context = FALSE,
                                   run_breakdown_index_events = FALSE,
                                   run_incidence_rate = FALSE,
                                   run_cohort_relationship = FALSE,
                                   run_temporal_cohort_characterization = FALSE) {
  .require_packages(c("CohortDiagnostics", "CohortGenerator", "DatabaseConnector"), "run_cohort_diagnostics")
  min_cell_count <- .validate_min_cell_count(min_cell_count)
  database_id <- .validate_database_id(database_id)
  cohorts <- .ensure_cohort_sql(cohorts)

  dir.create(out_dir, recursive = TRUE, showWarnings = FALSE)
  scratch <- .prepare_scratch_cdm(cdm_path, vocab_db = vocab_db)
  on.exit(unlink(scratch), add = TRUE)

  cd <- DatabaseConnector::createConnectionDetails(dbms = "duckdb", server = scratch)
  tables <- CohortGenerator::getCohortTableNames("cohort")
  conn <- DatabaseConnector::connect(cd)
  CohortGenerator::createCohortTables(connection = conn, cohortDatabaseSchema = "main", cohortTableNames = tables)
  DatabaseConnector::disconnect(conn)

  CohortGenerator::generateCohortSet(
    connectionDetails = cd,
    cdmDatabaseSchema = "main",
    cohortDatabaseSchema = "main",
    cohortTableNames = tables,
    cohortDefinitionSet = cohorts,
    stopOnError = TRUE,
    incremental = FALSE
  )

  export_dir <- file.path(out_dir, paste0("cohort_diagnostics_", database_id))
  dir.create(export_dir, recursive = TRUE, showWarnings = FALSE)

  # CohortDiagnostics is not on CRAN, so it is not in DESCRIPTION; look the function up at run time.
  execute_diagnostics <- getExportedValue("CohortDiagnostics", "executeDiagnostics")
  execute_diagnostics(
    cohortDefinitionSet = cohorts[, c("cohortId", "cohortName", "json", "sql"), drop = FALSE],
    exportFolder = export_dir,
    databaseId = database_id,
    connectionDetails = cd,
    cdmDatabaseSchema = "main",
    cohortDatabaseSchema = "main",
    cohortTableNames = tables,
    vocabularyDatabaseSchema = "main",
    minCellCount = min_cell_count,
    runInclusionStatistics = isTRUE(run_inclusion_statistics),
    runIncludedSourceConcepts = isTRUE(run_included_source_concepts),
    runOrphanConcepts = isTRUE(run_orphan_concepts),
    runTimeSeries = isTRUE(run_time_series),
    runVisitContext = isTRUE(run_visit_context),
    runBreakdownIndexEvents = isTRUE(run_breakdown_index_events),
    runIncidenceRate = isTRUE(run_incidence_rate),
    runCohortRelationship = isTRUE(run_cohort_relationship),
    runTemporalCohortCharacterization = isTRUE(run_temporal_cohort_characterization),
    incremental = FALSE
  )

  zips <- list.files(export_dir, pattern = "\\.zip$", full.names = TRUE)
  if (length(zips) > 0L) {
    return(invisible(zips[[1L]]))
  }
  zip_path <- file.path(out_dir, sprintf("cohort_diagnostics_%s.zip", database_id))
  files_to_zip <- list.files(export_dir, full.names = TRUE)
  if (length(files_to_zip) > 0L) {
    utils::zip(zipfile = zip_path, files = files_to_zip, flags = "-j")
  }
  invisible(zip_path)
}

#' Run OHDSI CodelistGenerator diagnostics on a DuckDB CDM
#'
#' Copies `cdm_path` to a scratch file, materializes any vocabulary views, generates
#' cohorts, opens the copy with `CDMConnector::cdmFromCon()`, runs
#' `CodelistGenerator::summariseCohortCodeUse()` (and orphan-code diagnostics when
#' available), and exports a `summarised_result` CSV with `minCellCount` suppression.
#'
#' @param cdm_path Path to the source DuckDB CDM file.
#' @param out_dir Directory where the `summarised_result` CSV is written.
#' @param cohorts A `cohortDefinitionSet` data frame (default [cohort_definition_set()]).
#' @param min_cell_count Minimum cell count for small-cell suppression (default `5L`).
#' @param database_id Site label used in output file names and metadata (default `"site"`).
#' @param vocab_db Optional path to the central vocabulary DuckDB file.
#' @param run_orphan_codes Logical; whether to also run `CodelistGenerator::summariseOrphanCodes()`
#'   when available (default `TRUE`).
#' @return Invisibly, the path to the exported `summarised_result` CSV file.
#' @export
run_codelist_diagnostics <- function(cdm_path,
                                     out_dir,
                                     cohorts = cohort_definition_set(),
                                     min_cell_count = 5L,
                                     database_id = "site",
                                     vocab_db = NULL,
                                     run_orphan_codes = TRUE) {
  .require_packages(c("CodelistGenerator", "CDMConnector", "omopgenerics"), "run_codelist_diagnostics")
  min_cell_count <- .validate_min_cell_count(min_cell_count)
  database_id <- .validate_database_id(database_id)

  dir.create(out_dir, recursive = TRUE, showWarnings = FALSE)
  scratch <- .prepare_scratch_cdm(cdm_path, vocab_db = vocab_db)
  on.exit(unlink(scratch), add = TRUE)

  # Generate cohorts in the scratch DB
  has_cg <- requireNamespace("CohortGenerator", quietly = TRUE) &&
    requireNamespace("DatabaseConnector", quietly = TRUE)
  if (has_cg && "sql" %in% names(cohorts) && any(!is.na(cohorts$sql) & nzchar(trimws(cohorts$sql)))) {
    cohorts_sql <- .ensure_cohort_sql(cohorts)
    cd <- DatabaseConnector::createConnectionDetails(dbms = "duckdb", server = scratch)
    tables <- CohortGenerator::getCohortTableNames("cohort")
    conn <- DatabaseConnector::connect(cd)
    CohortGenerator::createCohortTables(connection = conn, cohortDatabaseSchema = "main", cohortTableNames = tables)
    DatabaseConnector::disconnect(conn)
    CohortGenerator::generateCohortSet(
      connectionDetails = cd,
      cdmDatabaseSchema = "main",
      cohortDatabaseSchema = "main",
      cohortTableNames = tables,
      cohortDefinitionSet = cohorts_sql,
      stopOnError = TRUE,
      incremental = FALSE
    )
  } else {
    con_gen <- DBI::dbConnect(duckdb::duckdb(), dbdir = scratch, read_only = FALSE)
    on.exit(try(DBI::dbDisconnect(con_gen, shutdown = TRUE), silent = TRUE), add = TRUE)
    ensure_cohort_tables(con_gen)
    for (i in seq_len(nrow(cohorts))) {
      execute_circe_cohort(
        con_gen,
        cohorts$json[[i]],
        target_cohort_id = cohorts$cohortId[[i]],
        cohort_table = "cohort"
      )
    }
    DBI::dbExecute(con_gen, "CHECKPOINT")
    DBI::dbDisconnect(con_gen, shutdown = TRUE)
  }

  con <- DBI::dbConnect(duckdb::duckdb(), dbdir = scratch, read_only = FALSE)
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE), add = TRUE)

  codelist <- omopgenerics::newCodelist(.extract_codelist_from_cohorts(con, cohorts))   # CodelistGenerator refuses a plain list
  cdm <- CDMConnector::cdmFromCon(
    con = con,
    cdmSchema = "main",
    writeSchema = "main",
    cohortTables = "cohort",
    cdmName = database_id
  )

  res_list <- list()
  res_list[[1L]] <- CodelistGenerator::summariseCohortCodeUse(
    x = codelist,
    cdm = cdm,
    cohortTable = "cohort"
  )

  if (isTRUE(run_orphan_codes) && exists("summariseOrphanCodes", where = asNamespace("CodelistGenerator"), inherits = FALSE)) {
    orphan_res <- tryCatch(
      CodelistGenerator::summariseOrphanCodes(x = codelist, cdm = cdm),
      error = function(e) NULL
    )
    if (!is.null(orphan_res)) {
      res_list[[length(res_list) + 1L]] <- orphan_res
    }
  }

  combined <- if (length(res_list) > 1L) {
    omopgenerics::bind(res_list)
  } else {
    res_list[[1L]]
  }

  out_file <- file.path(out_dir, sprintf("codelist_diagnostics_%s.csv", database_id))
  omopgenerics::exportSummarisedResult(
    combined,
    minCellCount = min_cell_count,
    fileName = basename(out_file),
    path = out_dir
  )
  invisible(out_file)
}
