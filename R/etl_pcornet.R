#' Run the PCORnet -> OMOP CDM v5.4 ETL (R implementation)
#'
#' Mirrors `python/omop_etl/build_omop_cdm.py` table-for-table. Both read the
#' same PCORnet-format source directory, share the same schema and concept-resolution
#' logic, and generate 100% deterministic surrogate keys and OHDSI v5.4 tables.
#'
#' @param source_dir Directory containing PCORnet-format CSVs (`demographic.csv`,
#'   `encounter.csv`, `diagnosis.csv`, `procedures.csv`, `lab_result_cm.csv`,
#'   `prescribing.csv`, `provider.csv`, optionally `vital.csv`, `facility.csv`,
#'   and optionally `death.csv`), matched case-insensitively. Any table whose
#'   source file isn't found is skipped.
#' @param db_path Path to the DuckDB database file (schema + vocabulary must
#'   already exist).
#' @param central_vocab Optional path to an existing central vocabulary DuckDB database
#'   to attach in read-only mode with zero-copy views.
#' @param site_id Optional numeric site identifier (e.g. 1 to 5).
#' @param site_anon Optional publication pseudonym (e.g. "Site A").
#' @param site_name Optional institutional name or internal descriptor (e.g. "Hospital System A").
#' @param disambiguate_patids Logical. If `TRUE`, formats `person_source_value` as
#'   `src.PATID || '-' || site_id` and derives surrogate keys via `pcornet_id(src.PATID || '-' || site_id)`.
#' @param auto_resources Logical. If `TRUE`, size DuckDB to the host with [configure_resources()]
#'   (75% of available RAM, best spill volume, cores - 1) before loading; `memory_limit`, `threads` and
#'   `temp_dir` still win over the detected values.
#' @param memory_limit Optional DuckDB `memory_limit`, e.g. `"16GB"`.
#' @param threads Optional DuckDB worker thread count.
#' @param temp_dir Optional DuckDB disk-spill directory.
#' @param source_format `"csv"`, `"parquet"` or `NULL` (either); restricts which source files are read when checking the
#'   source contract (see [check_source()]). Only used when `strict_source = TRUE`.
#' @param strict_source Logical. If `TRUE`, run [check_source()] first and stop with a `source_contract_error` when a
#'   required source table or column is missing.
#' @param mode `"full"` (default) or `"append"`: add only newly arrived rows to an existing database. Patients, providers and
#'   encounters already present are skipped (matched on source values), events dated before `since` are skipped, surrogate keys
#'   continue from the current maximum, care sites / locations are left alone, and `observation_period` and the eras are rebuilt.
#'   Encounters are selected by admit date. Mirror of Python `etl_pcornet(mode = "append")`.
#' @param since With `mode = "append"`: ISO date; only events on/after it are loaded.
#' @param overwrite Logical, default `FALSE`. A full run stops with an error when the database already holds ETL output
#'   (rows in any table it fills), naming those tables. `TRUE` empties them (clinical events, eras, observation periods,
#'   person, location, provider, care_site, device_exposure, payer_plan_period, cost, cdm_source; never the vocabulary) and
#'   loads afresh. Ignored with `mode = "append"`.
#' @param key_check `"warn"` (default), `"raise"` or `"ignore"`: at the end of the build, compare distinct source ids
#'   with distinct surrogate keys via [check_etl_keys()] and report any encounters/patients that would be merged.
#' @param key_check_callback Optional function called with the list returned by [check_etl_keys()].
#' @param date_audit_callback Optional function called with the list of per-source-table date-fallback and undated-drop counts.
#' @param orphan_callback Optional function called with a named integer vector: rows dropped per table because their
#'   patient is missing from DEMOGRAPHIC (no `person` row). Such rows are always dropped after the clinical tables load.
#' @param use_enrollment `"auto"` (default), `TRUE` or `FALSE`. Build `observation_period` from the PCORnet ENROLLMENT
#'   file when the source has one ([load_enrollment_spans()]); people without an enrolment record keep the
#'   event-span period. `TRUE` fails if no usable ENROLLMENT file exists.
#' @param enrollment_type_concept_id `period_type_concept_id` for enrolment-derived periods (default 0).
#' @param data_cutoff `"auto"` (default), an ISO date or `NULL` (today): caps `observation_period` ends. `"auto"` uses the
#'   latest event dated before today, so events filled with the build date do not set period ends.
#' @return Invisibly, `db_path`, with attributes `date_audit` and `orphans_dropped` (rows dropped per table because
#'   their patient is missing from DEMOGRAPHIC).
#' @examples
#' # Two patients in PCORnet's CSV layout
#' raw <- tempfile("pcornet")
#' dir.create(raw)
#' writeLines(c("PATID,BIRTH_DATE,SEX,RACE,HISPANIC", "P1,1960-06-15,F,05,N", "P2,1975-02-01,M,03,N"),
#'            file.path(raw, "demographic.csv"))
#' writeLines(c("ENCOUNTERID,PATID,ENC_TYPE,ADMIT_DATE,DISCHARGE_DATE,DISCHARGE_STATUS",
#'              "E1,P1,IP,2019-03-01,2019-03-05,HO", "E2,P2,AV,2019-04-02,2019-04-02,HO"), file.path(raw, "encounter.csv"))
#' writeLines(c("DIAGNOSISID,PATID,ENCOUNTERID,DX_TYPE,DX,DX_DATE,PDX", "D1,P1,E1,10,E11.9,2019-03-01,P"),
#'            file.path(raw, "diagnosis.csv"))
#'
#' db <- tempfile(fileext = ".duckdb")
#' build_schema(db_path = db)      # then load_vocabulary(), so that codes reach standard concepts
#' res <- etl_pcornet(raw, db, site_id = 1, site_anon = "Site A")
#' attr(res, "orphans_dropped")    # rows dropped because their patient is missing from DEMOGRAPHIC
#' con <- omop_connect(db, read_only = TRUE, auto_attach_vocab = FALSE)
#' DBI::dbGetQuery(con, "SELECT visit_occurrence_id, person_id, visit_concept_id, visit_start_date FROM visit_occurrence")
#' DBI::dbDisconnect(con, shutdown = TRUE)
#'
#' # A second full run refuses unless overwrite = TRUE
#' try(etl_pcornet(raw, db, site_id = 1))
#' unlink(c(db, raw), recursive = TRUE)
#' @export
etl_pcornet <- function(
    source_dir,
    db_path = "omop_cdm.duckdb",
    central_vocab = NULL,
    site_id = NULL,
    site_anon = NULL,
    site_name = NULL,
    disambiguate_patids = FALSE,
    auto_resources = FALSE,
    memory_limit = NULL,
    threads = NULL,
    temp_dir = NULL,
    source_format = NULL,
    strict_source = FALSE,
    key_check = c("warn", "raise", "ignore"),
    key_check_callback = NULL,
    date_audit_callback = NULL,
    orphan_callback = NULL,
    use_enrollment = "auto",
    enrollment_type_concept_id = 0L,
    data_cutoff = "auto",
    mode = c("full", "append"),
    since = NULL,
    overwrite = FALSE
) {
  key_check <- match.arg(key_check)
  mode <- match.arg(mode)
  append <- identical(mode, "append")
  if (append) {
    if (is.null(since)) stop("mode = 'append' requires since = 'YYYY-MM-DD'.", call. = FALSE)
    since <- .iso_date(since, "since")
    if (!file.exists(db_path)) stop("mode = 'append' needs an existing database: ", db_path, call. = FALSE)
  }
  if (!(isTRUE(use_enrollment) || isFALSE(use_enrollment) || identical(use_enrollment, "auto"))) {
    stop("use_enrollment must be \"auto\", TRUE or FALSE.")
  }
  if (!dir.exists(source_dir)) {
    stop("Source directory not found: ", source_dir)
  }
  if (isTRUE(strict_source)) check_source(source_dir, source_format, raise_on_error = TRUE)
  if (isTRUE(disambiguate_patids) && is.null(site_id)) {
    stop("disambiguate_patids requires site_id to be specified.")
  }
  if (!is.null(site_id)) .site_suffix_sql(site_id)  # refuses a site_id that is not a whole number before anything is written

  con <- DBI::dbConnect(duckdb::duckdb(), dbdir = db_path)
  on.exit({
    try(DBI::dbDisconnect(con, shutdown = TRUE), silent = TRUE)
    gc()
  })

  if (isTRUE(auto_resources)) {
    cfg <- configure_resources(con, temp_directory = temp_dir, threads = threads)
    cat(sprintf("Auto resources: memory_limit=%s, threads=%d, temp=%s
", cfg$memory_limit, cfg$threads, cfg$temp_directory))
  }
  if (!is.null(memory_limit)) DBI::dbExecute(con, sprintf("SET memory_limit = '%s'", memory_limit))
  if (!is.null(threads)) DBI::dbExecute(con, sprintf("SET threads = %d", as.integer(threads)))
  if (!is.null(temp_dir)) {
    dir.create(temp_dir, recursive = TRUE, showWarnings = FALSE)
    DBI::dbExecute(con, sprintf("SET temp_directory = '%s'", sanitize_sql_path(temp_dir)))
  }

  if (!is.null(central_vocab)) {
    attach_central_vocabulary(con, central_vocab, temporary = TRUE)
  }

  load_mapping_macros(con)

  rm(list = ls(.append_state), envir = .append_state)
  on.exit(rm(list = ls(.append_state), envir = .append_state), add = TRUE)
  if (append) {
    .append_state$active <- TRUE
    .append_state$since <- since
    if (isTRUE(disambiguate_patids)) .append_state$patid_suffix <- .site_suffix_sql(site_id)
    cat(sprintf("Append mode: new patients/providers/encounters and events dated >= %s.\n", since))
  } else {
    loaded <- .etl_output_tables(con)
    if (length(loaded) && !isTRUE(overwrite)) {
      stop(sprintf(paste0("%s already holds ETL output (rows in: %s). A full run would replace it: pass overwrite = TRUE ",
                          "(CLI: --overwrite) to empty these tables and load again, or use mode = \"append\" to add new rows."),
                   db_path, paste(loaded, collapse = ", ")), call. = FALSE)
    }
    if (length(loaded)) cat(sprintf("overwrite = TRUE: emptying %d table(s) before loading: %s\n", length(loaded), paste(loaded, collapse = ", ")))
    .reset_clinical_tables(con)
    load_care_site(con, source_dir, site_id = site_id, site_anon = site_anon, site_name = site_name)
  }
  .load_provider(con, source_dir)
  .load_person(con, source_dir, site_id = site_id, disambiguate_patids = disambiguate_patids)
  if (!append) load_location(con, source_dir, site_id = site_id, disambiguate_patids = disambiguate_patids)
  date_report <- list()
  for (rec in list(
    .load_visit_occurrence(con, source_dir, site_id = site_id, disambiguate_patids = disambiguate_patids),
    .load_condition_occurrence(con, source_dir, site_id = site_id, disambiguate_patids = disambiguate_patids),
    .load_procedure_occurrence(con, source_dir, site_id = site_id, disambiguate_patids = disambiguate_patids),
    .load_measurement(con, source_dir, site_id = site_id, disambiguate_patids = disambiguate_patids)
  )) {
    if (!is.null(rec)) date_report[[length(date_report) + 1L]] <- rec
  }
  vit_res <- load_vital(con, source_dir, site_id = site_id, disambiguate_patids = disambiguate_patids)
  if (!is.null(vit_res$date_audit)) date_report[[length(date_report) + 1L]] <- vit_res$date_audit
  drug_audits <- .load_drug_exposure(con, source_dir, site_id = site_id, disambiguate_patids = disambiguate_patids)
  if (length(drug_audits) > 0L) date_report <- c(date_report, drug_audits)
  dth_rec <- .load_death(con, source_dir, site_id = site_id, disambiguate_patids = disambiguate_patids)
  if (!is.null(dth_rec)) date_report[[length(date_report) + 1L]] <- dth_rec
  orphans <- DBI::dbWithTransaction(con, .drop_orphan_person_rows(con))
  if (!is.null(orphan_callback)) orphan_callback(orphans)

  rm(list = ls(.append_state), envir = .append_state)
  # the era and observation-period builders each clear their own table, so append mode needs no up-front delete
  cutoff <- .resolve_max_date(con, data_cutoff)
  enrolled <- FALSE
  if (!isFALSE(use_enrollment)) {
    # an inferred cutoff only replaces the build-date fill of open-ended spans; recorded end dates are kept
    inferred <- identical(tolower(as.character(data_cutoff)), "auto")
    enrolled <- load_enrollment_spans(con, source_dir, site_id = site_id, disambiguate_patids = disambiguate_patids,
                                      max_date = if (inferred) NULL else cutoff,
                                      open_end = if (inferred) cutoff else NULL) > 0
    if (isTRUE(use_enrollment) && !enrolled) {
      stop("use_enrollment = TRUE but ", source_dir, " has no ENROLLMENT file with usable rows.")
    }
  }
  # each rebuild deletes then inserts: one transaction apiece so a failure cannot leave the table empty (M-23)
  DBI::dbWithTransaction(con, build_observation_period(con, max_date = cutoff, use_enrollment = enrolled,
                                                       enrollment_type_concept_id = enrollment_type_concept_id))
  DBI::dbWithTransaction(con, build_drug_era(con))
  DBI::dbWithTransaction(con, build_condition_era(con))
  if (!append) DBI::dbWithTransaction(con, .load_cdm_source(con, site_id = site_id, site_anon = site_anon, site_name = site_name))

  if (key_check != "ignore" && !append) {
    report <- check_etl_keys(con, source_dir, site_id = site_id, disambiguate_patids = disambiguate_patids,
                             on_collision = key_check)
    for (r in report) {
      cat(sprintf("Key check %s.%s: %.0f ids -> %.0f keys (%s); %s rows = %.0f\n", r$table, r$id_column,
                  r$distinct_ids, r$distinct_keys, if (r$ok) "ok" else paste(r$lost, "lost"), r$cdm_table, r$cdm_rows))
    }
    if (!is.null(key_check_callback)) key_check_callback(report)
  }

  tot_fb <- sum(vapply(date_report, function(r) as.integer(r$dated_by_fallback), integer(1)))
  tot_drop <- sum(vapply(date_report, function(r) as.integer(r$dropped_undated), integer(1)))
  cat(sprintf("Date audit summary: %d row(s) dated by fallback, %d undated row(s) dropped across %d clinical source table(s).\n",
              tot_fb, tot_drop, length(date_report)))
  if (!is.null(date_audit_callback)) date_audit_callback(date_report)
  # which package and stored rules built this database (review item 47): read by check_database_build()
  .record_build(con, if (append) "append" else "build",
                detail = list(source = "pcornet", data_cutoff = as.character(cutoff %||% NA_character_),
                              use_enrollment = isTRUE(enrolled)))
  out_res <- db_path
  attr(out_res, "date_audit") <- date_report
  attr(out_res, "orphans_dropped") <- orphans

  cat("PCORnet ETL complete.\n")
  invisible(out_res)
}

# Tables a full-mode ETL fills (mirror of Python _FULL_RELOAD_TABLES): device_exposure gets drug records routed to the
# Device domain, payer_plan_period and cost the encounter fields.
.full_reload_tables <- c("drug_era", "condition_era", "observation_period", "death", "drug_exposure", "device_exposure",
                         "observation", "measurement", "procedure_occurrence", "condition_occurrence", "payer_plan_period",
                         "cost", "visit_occurrence", "person_address_history", "person", "location", "provider",
                         "care_site", "cdm_source")

# The tables a full-mode ETL fills that already hold rows (empty for a fresh database).
.etl_output_tables <- function(con) {
  have <- tolower(DBI::dbListTables(con))
  t <- intersect(.full_reload_tables, have)
  t[vapply(t, function(x) nrow(DBI::dbGetQuery(con, paste("SELECT 1 FROM", x, "LIMIT 1"))) > 0, logical(1))]
}

# The '-<site_id>' text appended to PATID when disambiguate_patids is on. site_id is the numeric site identifier
# (care_site_id of the root record), so anything that is not a whole number is refused before it reaches SQL text.
.site_suffix_sql <- function(site_id) {
  txt <- if (length(site_id) == 1L && !is.logical(site_id) && !is.na(site_id)) trimws(format(site_id, scientific = FALSE)) else ""
  if (!grepl("^-?[0-9]{1,18}$", txt)) {
    stop(sprintf("site_id must be a whole number (the site's numeric identifier), got %s.", deparse(site_id)), call. = FALSE)
  }
  paste0("-", txt)
}

.patid_with_site <- function(site_id, disambiguate_patids) {
  if (isTRUE(disambiguate_patids) && !is.null(site_id)) sprintf("src.PATID || '%s'", .site_suffix_sql(site_id)) else "src.PATID"
}

# Delete clinical rows whose person_id has no person row (patients missing from DEMOGRAPHIC, or no PATID) and
# return the count per table (0.50.0). Mirror of Python drop_orphan_person_rows(): every base table of the current
# schema with a person_id column except person itself.
.drop_orphan_person_rows <- function(con) {
  tables <- DBI::dbGetQuery(con, paste(
    "SELECT c.table_name FROM duckdb_columns() c JOIN duckdb_tables() t",
    "ON t.database_name = c.database_name AND t.schema_name = c.schema_name AND t.table_name = c.table_name",
    "WHERE c.database_name = current_database() AND c.schema_name = current_schema()",
    "AND lower(c.column_name) = 'person_id' AND lower(c.table_name) <> 'person' ORDER BY c.table_name"))$table_name
  dropped <- integer(0)
  for (t in tables) {
    n <- as.integer(DBI::dbGetQuery(con, sprintf(
      'SELECT COUNT(*) AS n FROM "%s" x WHERE NOT EXISTS (SELECT 1 FROM person p WHERE p.person_id = x.person_id)', t))$n)
    if (n > 0L) {
      DBI::dbExecute(con, sprintf(
        'DELETE FROM "%s" WHERE NOT EXISTS (SELECT 1 FROM person p WHERE p.person_id = "%s".person_id)', t, t))
      dropped[[t]] <- n
    }
  }
  detail <- if (length(dropped)) sprintf(" (%s)", paste(names(dropped), trimws(format(dropped, big.mark = ",")), collapse = ", ")) else ""
  cat(sprintf("Rows of patients missing from DEMOGRAPHIC dropped: %s%s\n", format(sum(dropped), big.mark = ","), detail))
  dropped
}

# Empty the tables a full-mode ETL populates so a re-run replaces rather than doubles them (C-02).
.reset_clinical_tables <- function(con) {
  tables <- .full_reload_tables
  have <- tolower(DBI::dbListTables(con))
  DBI::dbWithTransaction(con, {
    for (t in intersect(tables, have)) DBI::dbExecute(con, paste("DELETE FROM", t))
  })
  invisible(NULL)
}

#' Attach a Central Vocabulary Database via DuckDB Zero-Copy Views
#'
#' Attaches an existing DuckDB database containing Athena vocabulary tables in
#' read-only mode and registers zero-copy views, avoiding copying 10-15 GB of
#' vocabulary tables into each site CDM database.
#'
#' @param con Active DuckDB DBI connection.
#' @param vocab_db_path Path to the existing DuckDB database containing vocabulary tables.
#' @param temporary Logical. If `TRUE` (default), creates temporary views for the current
#'   session. If `FALSE`, creates persistent views in the database.
#' @return Invisibly, `con`.
#' @export
attach_central_vocabulary <- function(con, vocab_db_path, temporary = TRUE) {
  if (!file.exists(vocab_db_path)) {
    stop("Central vocabulary database not found: ", vocab_db_path)
  }
  DBI::dbExecute(con, sprintf("ATTACH %s AS central_vocab (READ_ONLY);", sql_path_literal(vocab_db_path)))
  vocab_tables <- c(
    "concept", "concept_relationship", "concept_ancestor", "concept_synonym",
    "vocabulary", "relationship", "concept_class", "domain", "drug_strength"
  )
  for (tbl in vocab_tables) {
    has_tbl <- DBI::dbGetQuery(
      con,
      sprintf("SELECT 1 FROM information_schema.tables WHERE table_catalog = 'central_vocab' AND table_name = '%s'", tbl)
    )
    if (nrow(has_tbl) > 0) {
      if (temporary) {
        DBI::dbExecute(con, sprintf("CREATE OR REPLACE TEMPORARY VIEW %s AS SELECT * FROM central_vocab.%s;", tbl, tbl))
      } else {
        try(DBI::dbExecute(con, sprintf("DROP TABLE IF EXISTS %s CASCADE;", tbl)), silent = TRUE)
        DBI::dbExecute(con, sprintf("CREATE OR REPLACE VIEW %s AS SELECT * FROM central_vocab.%s;", tbl, tbl))
      }
    }
  }
  cat("Attached central vocabulary from ", vocab_db_path, " with zero-copy views.\n", sep = "")
  invisible(con)
}

# EHR-derived record, per the OMOP Type Concept vocabulary.
.TYPE_CONCEPT_EHR_ENCOUNTER <- 32827
.TYPE_CONCEPT_EHR_CONDITION <- 32020
.TYPE_CONCEPT_EHR_PROCEDURE <- 32817
.TYPE_CONCEPT_EHR_MEASUREMENT <- 32817
.TYPE_CONCEPT_EHR_DRUG <- 32838
.TYPE_CONCEPT_MED_ADMIN <- 38000180
.TYPE_CONCEPT_DISPENSING <- 38000175
.TYPE_CONCEPT_EHR_DEATH <- 32815
.TYPE_CONCEPT_PRIMARY_DX <- 44786627 # "Primary admission diagnosis"

.today_iso <- function() format(Sys.Date(), "%Y-%m-%d")

#' Ingest PCORnet facility.csv and/or Seed Primary Institutional Care Site
#'
#' Maps `facility.csv` into the OMOP CDM `care_site` table if present and/or seeds
#' a root care site for the institution if `site_id` is supplied.
#'
#' @param con Active DuckDB DBI connection.
#' @param source_dir Directory containing PCORnet source CSVs.
#' @param site_id Optional numeric site identifier.
#' @param site_anon Optional publication pseudonym (e.g. "Site A").
#' @param site_name Optional institutional name or internal descriptor.
#' @return Invisibly, `con`.
#' @export
load_care_site <- function(con, source_dir, site_id = NULL, site_anon = NULL, site_name = NULL) {
  path <- find_source_file(source_dir, "facility")
  loaded_facility <- FALSE

  if (!is.null(path)) {
    prepare_source_view(
      con, "_temp_facility", path,
      c("FACILITYID", "FACILITY_TYPE", "FACILITY_LOCATION")
    )
    run_insert(con, "CARE_SITE (from FACILITY)", "
      INSERT INTO care_site (
          care_site_id,
          care_site_name,
          place_of_service_concept_id,
          location_id,
          care_site_source_value,
          place_of_service_source_value
      )
      SELECT
          pcornet_id(src.FACILITYID) AS care_site_id,
          COALESCE(src.FACILITY_TYPE, 'Facility ' || src.FACILITYID) AS care_site_name,
          0 AS place_of_service_concept_id,
          NULL AS location_id,
          src.FACILITYID AS care_site_source_value,
          src.FACILITY_TYPE AS place_of_service_source_value
      FROM _temp_facility src
      WHERE src.FACILITYID IS NOT NULL
      QUALIFY ROW_NUMBER() OVER (PARTITION BY src.FACILITYID ORDER BY CAST(src AS VARCHAR)) = 1;
    ")
    DBI::dbExecute(con, "DROP VIEW IF EXISTS _temp_facility;")
    loaded_facility <- TRUE
  }

  if (!is.null(site_id)) {
    root_name <- if (!is.null(site_anon)) site_anon else paste0("Site ", site_id)
    root_source <- if (!is.null(site_name)) site_name else root_name
    root_name_esc <- gsub("'", "''", root_name)
    root_source_esc <- gsub("'", "''", root_source)

    run_insert(con, "CARE_SITE (root institutional record)", sprintf("
      INSERT INTO care_site (
          care_site_id,
          care_site_name,
          place_of_service_concept_id,
          location_id,
          care_site_source_value,
          place_of_service_source_value
      )
      SELECT
          %d AS care_site_id,
          '%s' AS care_site_name,
          0 AS place_of_service_concept_id,
          NULL AS location_id,
          '%s' AS care_site_source_value,
          NULL AS place_of_service_source_value
      WHERE NOT EXISTS (
          SELECT 1 FROM care_site WHERE care_site_id = %d
      );
    ", as.integer(site_id), root_name_esc, root_source_esc, as.integer(site_id)))
  } else if (!loaded_facility) {
    cat("Skipping CARE_SITE - no facility.csv found and no site_id provided\n")
  }

  invisible(con)
}
.load_care_site <- load_care_site

.load_provider <- function(con, source_dir) {
  path <- find_source_file(source_dir, "provider")
  if (is.null(path)) {
    cat("Skipping PROVIDER - no provider.csv found\n")
    return(invisible(NULL))
  }
  prepare_source_view(
    con, "_temp_provider", path,
    c("PROVIDERID", "PROVIDER_NPI", "PROVIDER_SPECIALTY_PRIMARY", "PROVIDER_SEX", "RAW_PROVIDER_SPECIALTY_PRIMARY")
  )
  run_insert(con, "PROVIDER", sprintf("
    INSERT INTO provider
    SELECT
        ROW_NUMBER() OVER (ORDER BY src.PROVIDERID) + (SELECT COALESCE(MAX(provider_id), 0) FROM provider) AS provider_id,
        NULL AS provider_name,
        src.PROVIDER_NPI AS npi,
        NULL AS dea,
        COALESCE(
            stcm.target_concept_id,
            cr.concept_id_2,
            CASE WHEN c.standard_concept = 'S' THEN c.concept_id ELSE 0 END,
            0
        ) AS specialty_concept_id,
        NULL AS care_site_id,
        NULL AS year_of_birth,
        CASE UPPER(src.PROVIDER_SEX) WHEN 'M' THEN 8507 WHEN 'F' THEN 8532 ELSE 0 END AS gender_concept_id,
        src.PROVIDERID AS provider_source_value,
        src.RAW_PROVIDER_SPECIALTY_PRIMARY AS specialty_source_value,
        COALESCE(c.concept_id, 0) AS specialty_source_concept_id,
        src.PROVIDER_SEX AS gender_source_value,
        0 AS gender_source_concept_id
    FROM _temp_provider src
    LEFT JOIN concept c
      ON c.vocabulary_id = 'NUCC'
     AND c.concept_code = src.PROVIDER_SPECIALTY_PRIMARY
    LEFT JOIN @MAPS_TO@ cr
      ON cr.concept_id_1 = c.concept_id
    LEFT JOIN (
        SELECT source_code, MIN(target_concept_id) AS target_concept_id
        FROM source_to_concept_map
        WHERE source_vocabulary_id = 'NUCC'
          AND (invalid_reason IS NULL OR invalid_reason = '')
          AND (valid_end_date IS NULL OR valid_end_date >= DATE '%s')
        GROUP BY source_code
    ) stcm
      ON stcm.source_code = src.PROVIDER_SPECIALTY_PRIMARY
    WHERE src.PROVIDERID IS NOT NULL
    QUALIFY ROW_NUMBER() OVER (PARTITION BY src.PROVIDERID ORDER BY CAST(src AS VARCHAR)) = 1;
  ", .today_iso()))
  DBI::dbExecute(con, "DROP VIEW IF EXISTS _temp_provider;")
}

# Counts the DEMOGRAPHIC patients that cannot be loaded, or load with a value worth a look, and warns about them.
.audit_person <- function(con) {
  n <- as.integer(unlist(DBI::dbGetQuery(con, sprintf("
        SELECT count(*) FILTER (WHERE bd IS NULL),
               count(*) FILTER (WHERE bd > %s),
               count(*) FILTER (WHERE bad_sex), count(*) FILTER (WHERE bad_race), count(*) FILTER (WHERE bad_hisp)
        FROM (SELECT min(parse_omop_date(BIRTH_DATE)) AS bd,
                     bool_or(upper(trim(SEX)) NOT IN ('M', 'F', 'A', 'OT', 'UN', 'NI', '')) AS bad_sex,
                     bool_or(CASE WHEN trim(RACE) = '' THEN '' ELSE lpad(upper(trim(RACE)), 2, '0') END NOT IN ('01', '02', '03', '04', '05', '06', '07', 'OT', 'UN', 'NI', '')) AS bad_race,
                     bool_or(upper(trim(HISPANIC)) NOT IN ('Y', 'N', 'R', 'OT', 'UN', 'NI', '')) AS bad_hisp
              FROM _temp_demographic WHERE PATID IS NOT NULL GROUP BY PATID)
  ", .today_sql()))[1, ]))
  notes <- character()
  if (n[[1]] > 0L) notes <- c(notes, sprintf("%d patient(s) without a usable BIRTH_DATE not loaded (person.year_of_birth is required)", n[[1]]))
  if (n[[2]] > 0L) notes <- c(notes, sprintf("%d patient(s) with a BIRTH_DATE in the future", n[[2]]))
  bad <- stats::setNames(n[3:5], c("SEX", "RACE", "HISPANIC"))
  bad <- bad[bad > 0L]
  if (length(bad)) {
    notes <- c(notes, paste0("patients with a code outside the PCORnet value set, loaded as concept 0: ",
                             paste(sprintf("%s=%d", names(bad), bad), collapse = ", ")))
  }
  for (note in notes) cat(sprintf("  -> [DEMOGRAPHIC] audit: %s\n", note))
  if (length(notes)) warning("DEMOGRAPHIC: ", paste(notes, collapse = "; "), call. = FALSE)
  invisible(n)
}

# A patient without a usable birth date is skipped and counted, like an undated event.
.load_person <- function(con, source_dir, site_id = NULL, disambiguate_patids = FALSE) {
  path <- find_source_file(source_dir, "demographic")
  if (is.null(path)) {
    cat("Skipping PERSON - no demographic.csv found\n")
    return(invisible(NULL))
  }
  prepare_source_view(
    con, "_temp_demographic", path,
    c("PATID", "SEX", "BIRTH_DATE", "RACE", "HISPANIC", "PROVIDERID")
  )

  if (isTRUE(disambiguate_patids)) {
    if (is.null(site_id)) {
      stop("disambiguate_patids requires site_id to be specified.")
    }
    person_src_expr <- .patid_with_site(site_id, TRUE)
    person_id_expr <- sprintf("pcornet_id(%s)", person_src_expr)
  } else {
    person_id_expr <- "ROW_NUMBER() OVER (ORDER BY src.PATID) + (SELECT COALESCE(MAX(person_id), 0) FROM person)"
    person_src_expr <- "src.PATID"
  }

  care_site_id_expr <- if (!is.null(site_id)) as.character(as.integer(site_id)) else "NULL"

  run_insert(con, "PERSON (from DEMOGRAPHIC)", sprintf("
    INSERT INTO person
    SELECT
        %s AS person_id,
        CASE UPPER(TRIM(src.SEX))
            WHEN 'M' THEN 8507  -- Male
            WHEN 'F' THEN 8532  -- Female
            -- A (ambiguous), OT, UN, NI and anything else: 0. OMOP convention (THEMIS): an unknown or other sex is concept 0 with the
            -- source value kept; 8551 UNKNOWN and 8521 OTHER are not standard concepts (null-code audit, 2026-12-14)
            ELSE 0
        END AS gender_concept_id,
        YEAR(parse_omop_date(src.BIRTH_DATE)) AS year_of_birth,
        MONTH(parse_omop_date(src.BIRTH_DATE)) AS month_of_birth,
        DAY(parse_omop_date(src.BIRTH_DATE)) AS day_of_birth,
        parse_omop_datetime(src.BIRTH_DATE, NULL) AS birth_datetime,
        CASE LPAD(TRIM(src.RACE), 2, '0') -- '5' as well as '05' (a code read as a number loses its zero)
            WHEN '05' THEN 8527 -- White
            WHEN '03' THEN 8516 -- Black or African American
            WHEN '02' THEN 8515 -- Asian
            WHEN '01' THEN 8657 -- American Indian or Alaska Native
            WHEN '04' THEN 8557 -- Native Hawaiian or Other Pacific Islander
            ELSE 0
        END AS race_concept_id,
        CASE UPPER(TRIM(src.HISPANIC)) WHEN 'Y' THEN 38003563 WHEN 'N' THEN 38003564 ELSE 0 END AS ethnicity_concept_id,
        NULL AS location_id,
        COALESCE(pr.provider_id, pcornet_id(src.PROVIDERID)) AS provider_id,
        %s AS care_site_id,
        %s AS person_source_value,
        src.SEX AS gender_source_value,
        0 AS gender_source_concept_id,
        src.RACE AS race_source_value,
        0 AS race_source_concept_id,
        src.HISPANIC AS ethnicity_source_value,
        0 AS ethnicity_source_concept_id
    FROM _temp_demographic src
    LEFT JOIN provider pr
      ON pr.provider_source_value = src.PROVIDERID
    WHERE src.PATID IS NOT NULL AND parse_omop_date(src.BIRTH_DATE) IS NOT NULL
    QUALIFY ROW_NUMBER() OVER (PARTITION BY src.PATID ORDER BY parse_omop_date(src.BIRTH_DATE)) = 1;
  ", person_id_expr, care_site_id_expr, person_src_expr))
  .audit_person(con)
  DBI::dbExecute(con, "DROP VIEW IF EXISTS _temp_demographic;")
}

# PCORnet address extracts often leave a comma in ADDRESS_CITY unquoted ("St. Louis, MO"), which shifts every later
# column with no error from the CSV reader. Returns `path`, or a repaired temp copy with surplus fields folded into the city.
.repair_address_csv <- function(path) {
  if (grepl("[.](parquet|pq)$", path, ignore.case = TRUE)) return(path)   # columnar sources have no delimiters to misread
  header <- strsplit(readLines(path, n = 1L, warn = FALSE), ",", fixed = TRUE)[[1]]
  header <- trimws(sub("^\ufeff", "", header))
  city <- match("ADDRESS_CITY", toupper(header))
  nf <- utils::count.fields(path, sep = ",", quote = "\"", skip = 1L, blank.lines.skip = FALSE)
  bad <- which(!is.na(nf) & nf > length(header))
  if (is.na(city) || !length(bad)) return(path)
  lines <- readLines(path, warn = FALSE)
  for (i in bad) {
    f <- scan(text = lines[i + 1L], what = "", sep = ",", quote = "\"", quiet = TRUE, na.strings = character())
    extra <- length(f) - length(header)
    f <- c(f[seq_len(city - 1L)], paste(f[city:(city + extra)], collapse = ","), f[-seq_len(city + extra)])
    lines[i + 1L] <- paste(ifelse(grepl("[\",]", f), paste0("\"", gsub("\"", "\"\"", f), "\""), f), collapse = ",")
  }
  out <- tempfile(fileext = "_address_history.csv")
  writeLines(lines, out)
  cat(sprintf("  [%s] repaired %d row(s) with unquoted commas in ADDRESS_CITY\n", basename(path), length(bad)))
  out
}

#' Maps `lds_address_history.csv` into OMOP CDM `location` table and updates `person.location_id`
#'
#' @param con Active DuckDB DBI connection.
#' @param source_dir Directory containing PCORnet CSV extracts.
#' @param site_id Optional site ID.
#' @param disambiguate_patids Logical.
#' @return Invisibly NULL.
#' @export
load_location <- function(con, source_dir, site_id = NULL, disambiguate_patids = FALSE) {
  path <- find_source_file(source_dir, "lds_address_history")
  if (is.null(path)) {
    path <- find_source_file(source_dir, "address_history")
  }
  if (is.null(path)) {
    cat("Skipping LOCATION - no lds_address_history.csv found (optional table)\n")
    return(invisible(NULL))
  }
  path <- .repair_address_csv(path)

  prepare_source_view(
    con, "_temp_address_history", path,
    c("ADDRESSID", "PATID", "ADDRESS_USE", "ADDRESS_TYPE", "ADDRESS_PREFERRED",
      "ADDRESS_CITY", "ADDRESS_STATE", "ADDRESS_ZIP5", "ADDRESS_ZIP9",
      "ADDRESS_PERIOD_START", "ADDRESS_PERIOD_END")
  )

  patid_expr <- .patid_with_site(site_id, disambiguate_patids)

  run_insert(con, "LOCATION (from LDS_ADDRESS_HISTORY)", "
    INSERT INTO location (
        location_id,
        address_1,
        address_2,
        city,
        state,
        zip,
        county,
        location_source_value,
        country_concept_id,
        country_source_value,
        latitude,
        longitude
    )
    SELECT
        pcornet_id(COALESCE(UPPER(ADDRESS_STATE), '') || '_' || COALESCE(ADDRESS_ZIP5, '') || '_' || COALESCE(UPPER(ADDRESS_CITY), '')) AS location_id,
        NULL AS address_1,
        NULL AS address_2,
        ADDRESS_CITY AS city,
        UPPER(ADDRESS_STATE) AS state,
        CASE WHEN regexp_matches(NULLIF(TRIM(CAST(ADDRESS_ZIP5 AS VARCHAR)), ''), '^[0-9]{5}') THEN substr(NULLIF(TRIM(CAST(ADDRESS_ZIP5 AS VARCHAR)), ''), 1, 5) WHEN regexp_matches(NULLIF(TRIM(CAST(ADDRESS_ZIP5 AS VARCHAR)), ''), '^[0-9]{3,4}$') THEN lpad(NULLIF(TRIM(CAST(ADDRESS_ZIP5 AS VARCHAR)), ''), 5, '0') WHEN regexp_matches(NULLIF(TRIM(CAST(ADDRESS_ZIP9 AS VARCHAR)), ''), '^[0-9]{5}([^0-9]|$)') OR regexp_matches(NULLIF(TRIM(CAST(ADDRESS_ZIP9 AS VARCHAR)), ''), '^[0-9]{9}$') THEN substr(NULLIF(TRIM(CAST(ADDRESS_ZIP9 AS VARCHAR)), ''), 1, 5) WHEN regexp_matches(NULLIF(TRIM(CAST(ADDRESS_ZIP9 AS VARCHAR)), ''), '^[0-9]{8}$') THEN substr(lpad(NULLIF(TRIM(CAST(ADDRESS_ZIP9 AS VARCHAR)), ''), 9, '0'), 1, 5) END AS zip,  -- 5 digits, leading zeros restored (0.34.2)
        NULL AS county,
        COALESCE(ADDRESS_ZIP5, '') || ', ' || COALESCE(ADDRESS_STATE, '') AS location_source_value,
        4330426 AS country_concept_id,
        'US' AS country_source_value,
        NULL AS latitude,
        NULL AS longitude
    FROM _temp_address_history
    WHERE (ADDRESS_STATE IS NOT NULL OR ADDRESS_ZIP5 IS NOT NULL OR ADDRESS_CITY IS NOT NULL)
      AND pcornet_id(COALESCE(UPPER(ADDRESS_STATE), '') || '_' || COALESCE(ADDRESS_ZIP5, '') || '_' || COALESCE(UPPER(ADDRESS_CITY), '')) NOT IN (
          SELECT location_id FROM location
      )
    GROUP BY ADDRESS_CITY, ADDRESS_STATE, ADDRESS_ZIP5, ADDRESS_ZIP9;
  ")

  DBI::dbExecute(con, sprintf("
    UPDATE person
    SET location_id = loc.location_id
    FROM (
        SELECT 
            %s AS patid_key,
            pcornet_id(COALESCE(UPPER(src.ADDRESS_STATE), '') || '_' || COALESCE(src.ADDRESS_ZIP5, '') || '_' || COALESCE(UPPER(src.ADDRESS_CITY), '')) AS location_id
        FROM _temp_address_history src
        WHERE src.PATID IS NOT NULL
          AND (src.ADDRESS_STATE IS NOT NULL OR src.ADDRESS_ZIP5 IS NOT NULL OR src.ADDRESS_CITY IS NOT NULL)
        QUALIFY ROW_NUMBER() OVER (
            PARTITION BY src.PATID 
            ORDER BY 
                CASE UPPER(COALESCE(src.ADDRESS_PREFERRED, 'N')) WHEN 'Y' THEN 1 ELSE 2 END,
                src.ADDRESS_PERIOD_END DESC NULLS LAST,
                src.ADDRESS_PERIOD_START DESC NULLS LAST,
                src.ADDRESSID DESC
        ) = 1
    ) loc
    WHERE person.person_source_value = loc.patid_key;
  ", patid_expr))

  # person.location_id keeps one address per person; the dated history lets a model pick the address in effect at an
  # index admission (see derive_geography_features()). Additive, not part of the CDM DDL; rebuilt per person on each call.
  DBI::dbExecute(con, "
    CREATE TABLE IF NOT EXISTS person_address_history (
        person_id BIGINT, location_id BIGINT, zip5 VARCHAR, address_start DATE, address_end DATE, preferred VARCHAR
    );")
  DBI::dbExecute(con, sprintf("
    CREATE OR REPLACE TEMPORARY TABLE _new_address_history AS
    SELECT p.person_id,
           pcornet_id(COALESCE(UPPER(src.ADDRESS_STATE), '') || '_' || COALESCE(src.ADDRESS_ZIP5, '') || '_' || COALESCE(UPPER(src.ADDRESS_CITY), '')) AS location_id,
           CASE WHEN regexp_matches(NULLIF(TRIM(CAST(src.ADDRESS_ZIP5 AS VARCHAR)), ''), '^[0-9]{5}') THEN substr(NULLIF(TRIM(CAST(src.ADDRESS_ZIP5 AS VARCHAR)), ''), 1, 5) WHEN regexp_matches(NULLIF(TRIM(CAST(src.ADDRESS_ZIP5 AS VARCHAR)), ''), '^[0-9]{3,4}$') THEN lpad(NULLIF(TRIM(CAST(src.ADDRESS_ZIP5 AS VARCHAR)), ''), 5, '0') WHEN regexp_matches(NULLIF(TRIM(CAST(src.ADDRESS_ZIP9 AS VARCHAR)), ''), '^[0-9]{5}([^0-9]|$)') OR regexp_matches(NULLIF(TRIM(CAST(src.ADDRESS_ZIP9 AS VARCHAR)), ''), '^[0-9]{9}$') THEN substr(NULLIF(TRIM(CAST(src.ADDRESS_ZIP9 AS VARCHAR)), ''), 1, 5) WHEN regexp_matches(NULLIF(TRIM(CAST(src.ADDRESS_ZIP9 AS VARCHAR)), ''), '^[0-9]{8}$') THEN substr(lpad(NULLIF(TRIM(CAST(src.ADDRESS_ZIP9 AS VARCHAR)), ''), 9, '0'), 1, 5) END AS zip5,
           parse_omop_date(src.ADDRESS_PERIOD_START) AS address_start,
           parse_omop_date(src.ADDRESS_PERIOD_END) AS address_end,
           UPPER(src.ADDRESS_PREFERRED) AS preferred
    FROM _temp_address_history src
    JOIN person p ON p.person_source_value = %s
    WHERE src.PATID IS NOT NULL
      AND (src.ADDRESS_STATE IS NOT NULL OR src.ADDRESS_ZIP5 IS NOT NULL OR src.ADDRESS_ZIP9 IS NOT NULL OR src.ADDRESS_CITY IS NOT NULL);
  ", patid_expr))
  DBI::dbExecute(con, "DELETE FROM person_address_history WHERE person_id IN (SELECT person_id FROM _new_address_history);")
  DBI::dbExecute(con, "INSERT INTO person_address_history
    SELECT person_id, location_id, nullif(zip5, ''), address_start, address_end, preferred FROM _new_address_history;")
  DBI::dbExecute(con, "DROP TABLE IF EXISTS _new_address_history;")

  DBI::dbExecute(con, "DROP VIEW IF EXISTS _temp_address_history;")
  invisible(NULL)
}
.load_location <- load_location

.audit_source_dates <- function(con, source_name, cdm_table, view_name, id_col, primary_expr,
                                fallbacks = list(), join_visit = FALSE, vo_sdt = "CAST(NULL AS DATE)") {
  dedup <- sprintf("(SELECT d.* FROM %s d WHERE %s IS NOT NULL QUALIFY ROW_NUMBER() OVER (PARTITION BY %s ORDER BY CAST(d AS VARCHAR)) = 1) src",
                   view_name, id_col, id_col)
  rel <- if (isTRUE(join_visit) && !identical(vo_sdt, "CAST(NULL AS DATE)")) {
    sprintf("%s LEFT JOIN (SELECT visit_source_value, MIN(visit_start_date) AS visit_start_date FROM visit_occurrence GROUP BY 1) vo ON vo.visit_source_value = src.ENCOUNTERID", dedup)
  } else {
    dedup
  }
  prior_nulls <- sprintf("(%s) IS NULL", primary_expr)
  select_parts <- character(0)
  fb_names <- names(fallbacks)
  all_exprs <- primary_expr
  if (length(fallbacks) > 0L) {
    for (i in seq_along(fallbacks)) {
      fb_expr <- fallbacks[[i]]
      cond <- paste(c(prior_nulls, sprintf("(%s) IS NOT NULL", fb_expr)), collapse = " AND ")
      select_parts <- c(select_parts, sprintf("COUNT(*) FILTER (WHERE %s) AS fb_%d", cond, i))
      prior_nulls <- c(prior_nulls, sprintf("(%s) IS NULL", fb_expr))
      all_exprs <- c(all_exprs, fb_expr)
    }
  }
  undated_cond <- if (length(all_exprs) > 1L) sprintf("COALESCE(%s) IS NULL", paste(all_exprs, collapse = ", ")) else sprintf("(%s) IS NULL", primary_expr)
  select_parts <- c(select_parts, sprintf("COUNT(*) FILTER (WHERE %s) AS n_drop", undated_cond))
  row <- DBI::dbGetQuery(con, sprintf("SELECT %s FROM %s", paste(select_parts, collapse = ", "), rel))
  fb_map <- list()
  if (length(fallbacks) > 0L) {
    for (i in seq_along(fallbacks)) {
      fb_map[[fb_names[[i]]]] <- as.integer(row[[sprintf("fb_%d", i)]][[1]])
    }
  }
  n_fb <- if (length(fb_map) > 0L) sum(unlist(fb_map)) else 0L
  n_drop <- as.integer(row$n_drop[[1]])
  if (n_fb > 0L || n_drop > 0L) {
    nz <- fb_map[vapply(fb_map, function(v) v > 0L, logical(1))]
    fb_str <- if (length(nz) > 0L) {
      sprintf("%d dated by fallback (%s)", n_fb, paste(sprintf("%s=%d", names(nz), unlist(nz)), collapse = ", "))
    } else {
      sprintf("%d dated by fallback", n_fb)
    }
    cat(sprintf("  -> [%s] date audit: %s, %d dropped (no date)\n", source_name, fb_str, n_drop))
  }
  list(
    source = source_name,
    cdm_table = cdm_table,
    dated_by_fallback = as.integer(n_fb),
    fallback_by_column = fb_map,
    dropped_undated = as.integer(n_drop)
  )
}

# Encounters loaded with no parseable DISCHARGE_DATE (mirror of Python _audit_missing_discharge): visit_end_date is
# required, so it is the admit date and the stay reads as 0 days; counted (inpatient = IP/EI) and printed, never silent.
.audit_missing_discharge <- function(con, patid_expr = "src.PATID") {
  # the rows the loader keeps (parseable ADMIT_DATE, one row per ENCOUNTERID chosen as the loader chooses it) whose patient
  # is in person: encounters of patients missing from DEMOGRAPHIC are dropped after the load and are not counted
  r <- DBI::dbGetQuery(con, sprintf("
    WITH kept AS (
        SELECT src.ENC_TYPE, src.DISCHARGE_DATE, %s AS patid_key FROM _temp_encounter src
        WHERE src.ENCOUNTERID IS NOT NULL AND parse_omop_date(src.ADMIT_DATE) IS NOT NULL
        QUALIFY ROW_NUMBER() OVER (PARTITION BY src.ENCOUNTERID ORDER BY CAST(src AS VARCHAR)) = 1
    )
    SELECT COUNT(*) FILTER (WHERE UPPER(TRIM(k.ENC_TYPE)) IN ('IP', 'EI')) AS inpatient,
           COUNT(*) FILTER (WHERE UPPER(TRIM(k.ENC_TYPE)) NOT IN ('IP', 'EI') OR k.ENC_TYPE IS NULL) AS other
    FROM kept k
    WHERE parse_omop_date(k.DISCHARGE_DATE) IS NULL
      AND EXISTS (SELECT 1 FROM person p WHERE p.person_source_value = k.patid_key)", patid_expr))
  out <- list(inpatient = as.integer(r$inpatient[[1]]), other = as.integer(r$other[[1]]))
  if (out$inpatient > 0L) {
    cat(sprintf(paste0("  -> [ENCOUNTER] %d inpatient (IP/EI) stay(s) have no discharge date: visit_end_date = admit date ",
                       "(a 0-day stay); a cohort with min_los_days >= 1 leaves them out\n"), out$inpatient))
  }
  out
}

.load_visit_occurrence <- function(con, source_dir, site_id = NULL, disambiguate_patids = FALSE) {
  path <- find_source_file(source_dir, "encounter")
  if (is.null(path)) {
    cat("Skipping VISIT_OCCURRENCE - no encounter.csv found\n")
    return(invisible(NULL))
  }
  prepare_source_view(
    con, "_temp_encounter", path,
    c("ENCOUNTERID", "PATID", "ENC_TYPE", "ADMIT_DATE", "ADMIT_TIME",
      "DISCHARGE_DATE", "DISCHARGE_TIME", "PROVIDERID", "FACILITYID", "DISCHARGE_STATUS")
  )
  patid_expr <- .patid_with_site(site_id, disambiguate_patids)
  care_site_id_expr <- if (!is.null(site_id)) as.character(as.integer(site_id)) else "NULL"

  run_insert(con, "VISIT_OCCURRENCE (from ENCOUNTER)", sprintf("
    INSERT INTO visit_occurrence
    SELECT
        ROW_NUMBER() OVER (ORDER BY src.ENCOUNTERID) + (SELECT COALESCE(MAX(visit_occurrence_id), 0) FROM visit_occurrence) AS visit_occurrence_id,
        COALESCE(p.person_id, pcornet_id(%s)) AS person_id,
        CASE UPPER(TRIM(src.ENC_TYPE))
            WHEN 'IP' THEN 9201 -- Inpatient
            WHEN 'EI' THEN 262 -- Emergency Room and Inpatient Visit (PCORnet emergency-to-inpatient; an index stay with 9201)
            WHEN 'OS' THEN 581385 -- Observation Room (never an index inpatient stay; still counts as prior utilization)
            WHEN 'ED' THEN 9203 -- Emergency
            WHEN 'AV' THEN 9202 -- Outpatient
            WHEN 'OA' THEN 9202 -- Outpatient
            -- OT (other) and NI / UN fall through to 0: an encounter of unknown type is not an outpatient visit (0.34.0)
            WHEN 'TH' THEN 5083 -- Telehealth
            ELSE 0
        END AS visit_concept_id,
        parse_omop_date(src.ADMIT_DATE) AS visit_start_date,
        parse_omop_datetime(src.ADMIT_DATE, src.ADMIT_TIME) AS visit_start_datetime,
        COALESCE(parse_omop_date(src.DISCHARGE_DATE), parse_omop_date(src.ADMIT_DATE)) AS visit_end_date,
        parse_omop_datetime(COALESCE(src.DISCHARGE_DATE, src.ADMIT_DATE), src.DISCHARGE_TIME) AS visit_end_datetime,
        %d AS visit_type_concept_id,
        COALESCE(pr.provider_id, pcornet_id(src.PROVIDERID)) AS provider_id,
        COALESCE(cs.care_site_id, %s, pcornet_id(src.FACILITYID)) AS care_site_id,
        src.ENCOUNTERID AS visit_source_value,
        0 AS visit_source_concept_id,
        0 AS admitted_from_concept_id,
        NULL AS admitted_from_source_value,
        CASE 
            WHEN UPPER(TRIM(src.DISCHARGE_STATUS)) IN ('E', 'EX', 'EXPIRED', 'DIED', 'DECEASED') THEN 4216643 -- Expired
            WHEN UPPER(TRIM(src.DISCHARGE_STATUS)) IN ('AM', 'AMA') THEN 32216 -- Left against medical advice or discontinued care (UB04 Pt dis status 07)
            WHEN UPPER(TRIM(src.DISCHARGE_STATUS)) IN ('HS', 'HOSPICE') THEN 8546 -- Hospice (PCORnet HS)
            WHEN UPPER(TRIM(src.DISCHARGE_STATUS)) IN ('SN', 'SNF') THEN 8863 -- Skilled Nursing Facility
            WHEN UPPER(TRIM(src.DISCHARGE_STATUS)) IN ('NH') THEN 8676 -- Nursing Facility
            WHEN UPPER(TRIM(src.DISCHARGE_STATUS)) IN ('HH') THEN 32215 -- UB04 06: home care of organized home health service
            WHEN UPPER(TRIM(src.DISCHARGE_STATUS)) IN ('RH') THEN 32228 -- UB04 62: inpatient rehabilitation facility
            WHEN UPPER(TRIM(src.DISCHARGE_STATUS)) IN ('IP') THEN 8717 -- Other acute inpatient hospital (transfer)
            WHEN UPPER(TRIM(src.DISCHARGE_STATUS)) IN ('HO', 'HOME', 'ROUTINE') THEN 8536 -- Home / self care (PCORnet HO)
            WHEN UPPER(TRIM(src.DISCHARGE_STATUS)) IN ('A') THEN 4161979 -- Discharged alive (PCORnet A: disposition unspecified, not home)
            ELSE 0
        END AS discharged_to_concept_id,
        src.DISCHARGE_STATUS AS discharged_to_source_value,
        NULL AS preceding_visit_occurrence_id
    FROM _temp_encounter src
    LEFT JOIN person p
      ON p.person_source_value = %s
    LEFT JOIN provider pr
      ON pr.provider_source_value = src.PROVIDERID
    LEFT JOIN care_site cs
      ON cs.care_site_source_value = src.FACILITYID
    WHERE src.ENCOUNTERID IS NOT NULL
      AND parse_omop_date(src.ADMIT_DATE) IS NOT NULL
    QUALIFY ROW_NUMBER() OVER (PARTITION BY src.ENCOUNTERID ORDER BY CAST(src AS VARCHAR)) = 1;
  ", patid_expr, .TYPE_CONCEPT_EHR_ENCOUNTER, care_site_id_expr, patid_expr))
  audit <- .audit_source_dates(con, "ENCOUNTER", "visit_occurrence", "_temp_encounter", "ENCOUNTERID", "parse_omop_date(src.ADMIT_DATE)")
  audit$end_date_from_admit <- .audit_missing_discharge(con, patid_expr)
  DBI::dbExecute(con, "DROP VIEW IF EXISTS _temp_encounter;")

  # Proactive validation check for unmapped discharge statuses
  unmapped_disch <- tryCatch(
    DBI::dbGetQuery(con, "
      SELECT discharged_to_source_value, COUNT(*) AS count
      FROM visit_occurrence
      WHERE discharged_to_concept_id = 0
        AND discharged_to_source_value IS NOT NULL
        AND TRIM(discharged_to_source_value) != ''
      GROUP BY discharged_to_source_value
      ORDER BY count DESC
      LIMIT 10;
    "),
    error = function(e) data.frame()
  )
  if (nrow(unmapped_disch) > 0) {
    unmapped_codes <- paste(sprintf("'%s' (n=%d)", unmapped_disch$discharged_to_source_value, unmapped_disch$count), collapse = ", ")
    message("Notice: Visit occurrence contains unmapped discharge statuses (concept_id = 0): ", unmapped_codes)
  }
  invisible(audit)
}

.load_condition_occurrence <- function(con, source_dir, site_id = NULL, disambiguate_patids = FALSE) {
  path <- find_source_file(source_dir, "diagnosis")
  if (is.null(path)) {
    cat("Skipping CONDITION_OCCURRENCE - no diagnosis.csv found\n")
    return(invisible(NULL))
  }
  prepare_source_view(
    con, "_temp_diagnosis", path,
    c("DIAGNOSISID", "PATID", "DX_TYPE", "DX", "DX_DATE", "ADMIT_DATE", "PDX", "PROVIDERID", "ENCOUNTERID")
  )
  patid_expr <- .patid_with_site(site_id, disambiguate_patids)
  vo_sdt <- if ("visit_start_date" %in% tolower(DBI::dbGetQuery(con, "DESCRIBE visit_occurrence")$column_name)) "vo.visit_start_date" else "CAST(NULL AS DATE)"

  DBI::dbExecute(con, "CREATE OR REPLACE TEMP TABLE _dx_codes AS
    SELECT vocabulary_id, k, concept_id, standard_concept FROM (
        SELECT vocabulary_id, replace(upper(concept_code), '.', '') AS k, concept_id, standard_concept,
               -- one concept per code without dots: a valid one before a deprecated one, then the lowest id
               row_number() OVER (PARTITION BY vocabulary_id, replace(upper(concept_code), '.', '')
                                  ORDER BY (invalid_reason IS NULL) DESC, concept_id) AS rn
        FROM concept WHERE vocabulary_id IN ('ICD9CM', 'ICD10CM', 'SNOMED')) WHERE rn = 1")
  sprintf("
    INSERT INTO condition_occurrence
    SELECT
        ROW_NUMBER() OVER (ORDER BY src.DIAGNOSISID) + (SELECT COALESCE(MAX(condition_occurrence_id), 0) FROM condition_occurrence) AS condition_occurrence_id,
        COALESCE(p.person_id, pcornet_id(%s)) AS person_id,
        COALESCE(
            stcm.target_concept_id,
            cr.concept_id_2,
            CASE WHEN COALESCE(c1.standard_concept, c2.standard_concept) = 'S' THEN COALESCE(c1.concept_id, c2.concept_id) ELSE 0 END,
            0
        ) AS condition_concept_id,
        COALESCE(parse_omop_date(COALESCE(src.DX_DATE, src.ADMIT_DATE)), __VOSDT__) AS condition_start_date,
        COALESCE(parse_omop_datetime(COALESCE(src.DX_DATE, src.ADMIT_DATE), NULL), CAST(__VOSDT__ AS TIMESTAMP)) AS condition_start_datetime,
        NULL AS condition_end_date,
        NULL AS condition_end_datetime,
        CASE UPPER(src.PDX) WHEN 'P' THEN %d ELSE 0 END AS condition_type_concept_id,
        0 AS condition_status_concept_id,
        NULL AS stop_reason,
        COALESCE(pr.provider_id, pcornet_id(src.PROVIDERID)) AS provider_id,
        COALESCE(vo.visit_occurrence_id, pcornet_id(src.ENCOUNTERID)) AS visit_occurrence_id,
        NULL AS visit_detail_id,
        src.DX AS condition_source_value,
        COALESCE(c1.concept_id, c2.concept_id, 0) AS condition_source_concept_id,
        src.PDX AS condition_status_source_value
    FROM (
        SELECT *,
            -- an unknown DX_TYPE (missing, NI, UN, OT): the ICD revision in use on the diagnosis date (ICD-10-CM from 2015-10-01), then the other
            CASE UPPER(trim(coalesce(DX_TYPE, ''))) WHEN '09' THEN 'ICD9CM' WHEN '10' THEN 'ICD10CM' WHEN 'SM' THEN 'SNOMED'
                 ELSE CASE WHEN parse_omop_date(COALESCE(DX_DATE, ADMIT_DATE)) < DATE '2015-10-01' THEN 'ICD9CM' ELSE 'ICD10CM' END END AS dx_vocabulary_id,
            replace(upper(trim(DX)), '.', '') AS dx_key,
            CASE UPPER(trim(coalesce(DX_TYPE, ''))) WHEN '09' THEN 'ICD10CM' WHEN '10' THEN 'ICD9CM' WHEN 'SM' THEN NULL
                 ELSE CASE WHEN parse_omop_date(COALESCE(DX_DATE, ADMIT_DATE)) < DATE '2015-10-01' THEN 'ICD10CM' ELSE 'ICD9CM' END END AS dx_other_vocabulary_id
        FROM _temp_diagnosis
    ) src
    LEFT JOIN person p
      ON p.person_source_value = %s
    LEFT JOIN provider pr
      ON pr.provider_source_value = src.PROVIDERID
    LEFT JOIN visit_occurrence vo
      ON vo.visit_source_value = src.ENCOUNTERID
    -- the code is looked up without its dots, and under the other ICD revision when DX_TYPE names the wrong one (a site's
    -- DX_TYPE was found unreliable, 0.34.1)
    LEFT JOIN _dx_codes c1
      ON c1.vocabulary_id = src.dx_vocabulary_id
     AND c1.k = src.dx_key
    LEFT JOIN _dx_codes c2
      ON c2.vocabulary_id = src.dx_other_vocabulary_id
     AND c2.k = src.dx_key
    LEFT JOIN @MAPS_TO@ cr
      ON cr.concept_id_1 = COALESCE(c1.concept_id, c2.concept_id)
    LEFT JOIN (
        SELECT source_vocabulary_id, source_code, MIN(target_concept_id) AS target_concept_id
        FROM source_to_concept_map
        WHERE (invalid_reason IS NULL OR invalid_reason = '')
          AND (valid_end_date IS NULL OR valid_end_date >= DATE '%s')
        GROUP BY source_vocabulary_id, source_code
    ) stcm
      ON stcm.source_vocabulary_id = src.dx_vocabulary_id
     AND stcm.source_code = src.DX
    WHERE src.DIAGNOSISID IS NOT NULL
      AND COALESCE(parse_omop_date(COALESCE(src.DX_DATE, src.ADMIT_DATE)), __VOSDT__) IS NOT NULL
    QUALIFY ROW_NUMBER() OVER (PARTITION BY src.DIAGNOSISID ORDER BY CAST(src AS VARCHAR)) = 1;
  ", patid_expr, .TYPE_CONCEPT_PRIMARY_DX, patid_expr, .today_iso()) -> dx_sql
  run_insert(con, "CONDITION_OCCURRENCE (from DIAGNOSIS)", gsub("__VOSDT__", vo_sdt, dx_sql, fixed = TRUE))
  audit <- .audit_source_dates(
    con, "DIAGNOSIS", "condition_occurrence", "_temp_diagnosis", "DIAGNOSISID",
    "parse_omop_date(src.DX_DATE)",
    list(ADMIT_DATE = "parse_omop_date(src.ADMIT_DATE)", visit_start_date = vo_sdt),
    join_visit = TRUE, vo_sdt = vo_sdt
  )
  DBI::dbExecute(con, "DROP VIEW IF EXISTS _temp_diagnosis;")
  DBI::dbExecute(con, "DROP TABLE IF EXISTS _dx_codes;")
  invisible(audit)
}

.load_procedure_occurrence <- function(con, source_dir, site_id = NULL, disambiguate_patids = FALSE) {
  path <- find_source_file(source_dir, "procedures")
  if (is.null(path)) {
    cat("Skipping PROCEDURE_OCCURRENCE - no procedures.csv found\n")
    return(invisible(NULL))
  }
  prepare_source_view(
    con, "_temp_procedures", path,
    c("PROCEDURESID", "PATID", "PX_TYPE", "PX", "PX_DATE", "ADMIT_DATE", "PROVIDERID", "ENCOUNTERID")
  )
  patid_expr <- .patid_with_site(site_id, disambiguate_patids)
  vo_sdt <- if ("visit_start_date" %in% tolower(DBI::dbGetQuery(con, "DESCRIBE visit_occurrence")$column_name)) "vo.visit_start_date" else "CAST(NULL AS DATE)"

  px_sql <- sprintf("
    INSERT INTO procedure_occurrence
    SELECT
        ROW_NUMBER() OVER (ORDER BY src.PROCEDURESID) + (SELECT COALESCE(MAX(procedure_occurrence_id), 0) FROM procedure_occurrence) AS procedure_occurrence_id,
        COALESCE(p.person_id, pcornet_id(%s)) AS person_id,
        COALESCE(
            stcm.target_concept_id,
            cr.concept_id_2,
            CASE WHEN c.standard_concept = 'S' THEN c.concept_id ELSE 0 END,
            0
        ) AS procedure_concept_id,
        COALESCE(parse_omop_date(COALESCE(src.PX_DATE, src.ADMIT_DATE)), __VOSDT__) AS procedure_date,
        COALESCE(parse_omop_datetime(COALESCE(src.PX_DATE, src.ADMIT_DATE), NULL), CAST(__VOSDT__ AS TIMESTAMP)) AS procedure_datetime,
        NULL AS procedure_end_date,
        NULL AS procedure_end_datetime,
        %d AS procedure_type_concept_id,
        0 AS modifier_concept_id,
        NULL AS quantity,
        COALESCE(pr.provider_id, pcornet_id(src.PROVIDERID)) AS provider_id,
        COALESCE(vo.visit_occurrence_id, pcornet_id(src.ENCOUNTERID)) AS visit_occurrence_id,
        NULL AS visit_detail_id,
        src.PX AS procedure_source_value,
        COALESCE(c.concept_id, 0) AS procedure_source_concept_id,
        NULL AS modifier_source_value
    FROM (
        SELECT *,
            -- PCORnet CH = CPT or HCPCS: a code starting with a digit is CPT4, a letter HCPCS (null-code audit, 2026-12-14)
            CASE lpad(upper(trim(PX_TYPE)), 2, '0')
                WHEN '01' THEN 'CPT4'
                WHEN '02' THEN 'HCPCS'
                WHEN '09' THEN 'ICD9Proc'
                WHEN '10' THEN 'ICD10PCS'
                WHEN 'CH' THEN CASE WHEN regexp_matches(trim(PX), '^[0-9]') THEN 'CPT4' ELSE 'HCPCS' END
                ELSE PX_TYPE
            END AS px_vocabulary_id
        FROM _temp_procedures
    ) src
    LEFT JOIN person p
      ON p.person_source_value = %s
    LEFT JOIN provider pr
      ON pr.provider_source_value = src.PROVIDERID
    LEFT JOIN visit_occurrence vo
      ON vo.visit_source_value = src.ENCOUNTERID
    LEFT JOIN concept c
      ON c.vocabulary_id = src.px_vocabulary_id
     AND c.concept_code = src.PX
    LEFT JOIN @MAPS_TO@ cr
      ON cr.concept_id_1 = c.concept_id
    LEFT JOIN (
        SELECT source_vocabulary_id, source_code, MIN(target_concept_id) AS target_concept_id
        FROM source_to_concept_map
        WHERE (invalid_reason IS NULL OR invalid_reason = '')
          AND (valid_end_date IS NULL OR valid_end_date >= DATE '%s')
        GROUP BY source_vocabulary_id, source_code
    ) stcm
      ON stcm.source_vocabulary_id = src.px_vocabulary_id
     AND stcm.source_code = src.PX
    WHERE src.PROCEDURESID IS NOT NULL
      AND COALESCE(parse_omop_date(COALESCE(src.PX_DATE, src.ADMIT_DATE)), __VOSDT__) IS NOT NULL
    QUALIFY ROW_NUMBER() OVER (PARTITION BY src.PROCEDURESID ORDER BY CAST(src AS VARCHAR)) = 1;
  ", patid_expr, .TYPE_CONCEPT_EHR_PROCEDURE, patid_expr, .today_iso())
  run_insert(con, "PROCEDURE_OCCURRENCE (from PROCEDURES)", gsub("__VOSDT__", vo_sdt, px_sql, fixed = TRUE))
  audit <- .audit_source_dates(
    con, "PROCEDURES", "procedure_occurrence", "_temp_procedures", "PROCEDURESID",
    "parse_omop_date(src.PX_DATE)",
    list(ADMIT_DATE = "parse_omop_date(src.ADMIT_DATE)", visit_start_date = vo_sdt),
    join_visit = TRUE, vo_sdt = vo_sdt
  )
  DBI::dbExecute(con, "DROP VIEW IF EXISTS _temp_procedures;")
  invisible(audit)
}

# Reviewed lab spelling tables (inst/extdata/lab_mappings, shared with Python since 0.50.0). RESULT_UNIT is matched to a UCUM
# concept_code exactly (UCUM is case-sensitive: g gram / G gauss, s second / S siemens); only when that fails is the
# upper-cased unit looked up in ucum_unit_variants.csv. RESULT_QUAL goes through result_qual_values.csv to a SNOMED Meas
# Value concept by exact name. Nothing else is case-folded.
.lab_mapping_file <- function(name) {
  f <- system.file("extdata", "lab_mappings", name, package = "omopduckdb")
  if (!nzchar(f)) f <- file.path("inst", "extdata", "lab_mappings", name)
  if (!file.exists(f)) stop(sprintf("the bundled lab mapping table %s was not found", name), call. = FALSE)
  normalizePath(f, winslash = "/")
}

.load_lab_mapping_tables <- function(con) {
  for (x in list(c("_lab_ucum_variants", "ucum_unit_variants.csv"), c("_lab_qual_values", "result_qual_values.csv"))) {
    path <- gsub("'", "''", .lab_mapping_file(x[[2]]))
    DBI::dbExecute(con, sprintf(paste0("CREATE OR REPLACE TEMP TABLE %s AS SELECT * FROM read_csv('%s', header = true, ",
                                       "all_varchar = true, delim = ',', quote = '\"')"), x[[1]], path))
  }
  invisible(NULL)
}

# Lab rows (measurement_id > first_id) whose unit or non-numeric result mapped to no concept, with the most common source
# values (unit strings and result words only). Printed, and returned in the LAB_RESULT_CM date audit.
.audit_lab_mapping <- function(con, first_id) {
  fid <- as.numeric(first_id)
  # a unit written as a PCORnet null code (NI, UN, OT) is no unit: counted apart, not as an unmapped spelling (null-code audit)
  unit_where <- sprintf(paste0("measurement_id > %.0f AND unit_concept_id = 0 AND NULLIF(trim(unit_source_value), '') IS NOT NULL ",
                               "AND upper(trim(unit_source_value)) NOT IN ('NI', 'UN', 'OT')"), fid)
  null_unit_where <- sprintf("measurement_id > %.0f AND upper(trim(unit_source_value)) IN ('NI', 'UN', 'OT')", fid)
  qual_where <- sprintf(paste0("measurement_id > %.0f AND value_as_concept_id = 0 AND value_as_number IS NULL ",
                               "AND NULLIF(trim(value_source_value), '') IS NOT NULL ",
                               "AND upper(trim(value_source_value)) NOT IN ('NI', 'UN', 'OT')"), fid)
  top <- function(expr, where) {
    d <- DBI::dbGetQuery(con, sprintf("SELECT %s AS k, COUNT(*) AS n FROM measurement WHERE %s GROUP BY 1 ORDER BY n DESC, 1 LIMIT 10",
                                      expr, where))
    stats::setNames(as.list(as.integer(d$n)), as.character(d$k))
  }
  cnt <- function(where) as.integer(DBI::dbGetQuery(con, sprintf("SELECT COUNT(*) AS n FROM measurement WHERE %s", where))$n[[1]])
  out <- list(unit_unmapped = cnt(unit_where), unit_unmapped_top = top("unit_source_value", unit_where),
              unit_null_code = cnt(null_unit_where),
              result_unmapped = cnt(qual_where), result_unmapped_top = top("upper(trim(value_source_value))", qual_where))
  fmt <- function(x) paste(sprintf("%s=%d", names(x), unlist(x)), collapse = ", ")
  if (out$unit_unmapped > 0L) {
    cat(sprintf("  -> [LAB_RESULT_CM] %d row(s) have a unit with no UCUM concept (most common: %s)\n",
                out$unit_unmapped, fmt(out$unit_unmapped_top)))
  }
  if (out$unit_null_code > 0L) {
    cat(sprintf("  -> [LAB_RESULT_CM] %d row(s) have NI, UN or OT as their unit (read as no unit)\n", out$unit_null_code))
  }
  if (out$result_unmapped > 0L) {
    cat(sprintf("  -> [LAB_RESULT_CM] %d row(s) have a non-numeric result with no Meas Value concept (most common: %s)\n",
                out$result_unmapped, fmt(out$result_unmapped_top)))
  }
  out
}

.load_measurement <- function(con, source_dir, site_id = NULL, disambiguate_patids = FALSE) {
  path <- find_source_file(source_dir, "lab_result_cm")
  if (is.null(path)) {
    cat("Skipping MEASUREMENT - no lab_result_cm.csv found\n")
    return(invisible(NULL))
  }
  prepare_source_view(
    con, "_temp_lab_result", path,
    c("LAB_RESULT_CM_ID", "PATID", "LAB_LOINC", "RESULT_DATE", "RESULT_TIME",
      "RESULT_NUM", "RESULT_UNIT", "PROVIDERID", "ENCOUNTERID", "RAW_LAB_NAME", "RAW_LAB_CODE",
      "SPECIMEN_DATE", "SPECIMEN_TIME", "LAB_ORDER_DATE", "RAW_RESULT", "RESULT_QUAL")
  )
  patid_expr <- .patid_with_site(site_id, disambiguate_patids)
  .load_lab_mapping_tables(con)
  first_id <- DBI::dbGetQuery(con, "SELECT COALESCE(MAX(measurement_id), 0) AS m FROM measurement")$m[[1]]

  run_insert(con, "MEASUREMENT (from LAB_RESULT_CM)", sprintf("
    INSERT INTO measurement
    SELECT
        ROW_NUMBER() OVER (ORDER BY src.LAB_RESULT_CM_ID) + (SELECT COALESCE(MAX(measurement_id), 0) FROM measurement) AS measurement_id,
        COALESCE(p.person_id, pcornet_id(%s)) AS person_id,
        COALESCE(
            stcm.target_concept_id,
            cr.concept_id_2,
            CASE WHEN c.standard_concept = 'S' THEN c.concept_id ELSE 0 END,
            0
        ) AS measurement_concept_id,
        COALESCE(parse_omop_date(src.RESULT_DATE), parse_omop_date(src.SPECIMEN_DATE),
                 parse_omop_date(src.LAB_ORDER_DATE)) AS measurement_date,
        COALESCE(parse_omop_datetime(src.RESULT_DATE, src.RESULT_TIME),
                 parse_omop_datetime(src.SPECIMEN_DATE, src.SPECIMEN_TIME),
                 parse_omop_datetime(src.LAB_ORDER_DATE, NULL)) AS measurement_datetime,
        src.RESULT_TIME AS measurement_time,
        %d AS measurement_type_concept_id,
        CASE regexp_extract(COALESCE(NULLIF(trim(src.RESULT_NUM), ''), trim(src.RAW_RESULT)), '^(<=|>=|=<|=>|<|>|=)', 1)
            WHEN '<' THEN 4171756 WHEN '<=' THEN 4171754 WHEN '=<' THEN 4171754 WHEN '>' THEN 4172704 WHEN '>=' THEN 4171755
            WHEN '=>' THEN 4171755 WHEN '=' THEN 4172703 ELSE 0 END AS operator_concept_id,
        COALESCE(
            TRY_CAST(src.RESULT_NUM AS DOUBLE),
            TRY_CAST(regexp_replace(trim(src.RESULT_NUM), '^[<>= ]+|,', '', 'g') AS DOUBLE),
            TRY_CAST(regexp_replace(trim(src.RAW_RESULT), '^[<>= ]+|,', '', 'g') AS DOUBLE)) AS value_as_number,
        COALESCE(qv.concept_id, 0) AS value_as_concept_id,
        COALESCE(uc_exact.concept_id, uc_var.concept_id, 0) AS unit_concept_id,
        NULL AS range_low,
        NULL AS range_high,
        COALESCE(pr.provider_id, pcornet_id(src.PROVIDERID)) AS provider_id,
        COALESCE(vo.visit_occurrence_id, pcornet_id(src.ENCOUNTERID)) AS visit_occurrence_id,
        NULL AS visit_detail_id,
        COALESCE(src.LAB_LOINC, src.RAW_LAB_NAME, src.RAW_LAB_CODE) AS measurement_source_value,
        COALESCE(c.concept_id, 0) AS measurement_source_concept_id,
        src.RESULT_UNIT AS unit_source_value,
        COALESCE(uc_exact.concept_id, uc_var.concept_id, 0) AS unit_source_concept_id,
        COALESCE(src.RESULT_NUM, src.RAW_RESULT, src.RESULT_QUAL) AS value_source_value,
        NULL AS measurement_event_id,
        0 AS meas_event_field_concept_id
    FROM _temp_lab_result src
    LEFT JOIN person p
      ON p.person_source_value = %s
    LEFT JOIN provider pr
      ON pr.provider_source_value = src.PROVIDERID
    LEFT JOIN visit_occurrence vo
      ON vo.visit_source_value = src.ENCOUNTERID
    LEFT JOIN concept c
      ON c.vocabulary_id = 'LOINC'
     AND c.concept_code = src.LAB_LOINC
    LEFT JOIN @MAPS_TO@ cr
      ON cr.concept_id_1 = c.concept_id
    LEFT JOIN (
        SELECT source_code, MIN(target_concept_id) AS target_concept_id
        FROM source_to_concept_map
        WHERE source_vocabulary_id = 'LOINC'
          AND (invalid_reason IS NULL OR invalid_reason = '')
          AND (valid_end_date IS NULL OR valid_end_date >= DATE '%s')
        GROUP BY source_code
    ) stcm
      ON stcm.source_code = src.LAB_LOINC
    LEFT JOIN (
        SELECT concept_code AS k, MIN(concept_id) AS concept_id FROM concept
        WHERE vocabulary_id = 'UCUM' AND invalid_reason IS NULL GROUP BY concept_code
    ) uc_exact ON uc_exact.k = trim(src.RESULT_UNIT)
    LEFT JOIN _lab_ucum_variants uv ON uv.source_unit = upper(trim(src.RESULT_UNIT))
    LEFT JOIN (
        SELECT concept_code AS k, MIN(concept_id) AS concept_id FROM concept
        WHERE vocabulary_id = 'UCUM' AND invalid_reason IS NULL GROUP BY concept_code
    ) uc_var ON uc_var.k = uv.ucum_code
    -- RESULT_QUAL, or RAW_RESULT when RESULT_QUAL is blank or a PCORnet null code (null-code audit, 2026-12-14)
    LEFT JOIN _lab_qual_values qmap ON qmap.source_value = CASE WHEN upper(trim(coalesce(src.RESULT_QUAL, ''))) IN ('', 'NI', 'UN', 'OT')
                                                                THEN upper(trim(src.RAW_RESULT)) ELSE upper(trim(src.RESULT_QUAL)) END
    LEFT JOIN (
        SELECT concept_name AS k, MIN(concept_id) AS concept_id FROM concept
        WHERE domain_id = 'Meas Value' AND vocabulary_id = 'SNOMED' AND standard_concept = 'S' AND invalid_reason IS NULL
        GROUP BY concept_name
    ) qv ON qv.k = qmap.meas_value_name
    WHERE src.LAB_RESULT_CM_ID IS NOT NULL
      AND COALESCE(parse_omop_date(src.RESULT_DATE), parse_omop_date(src.SPECIMEN_DATE),
                   parse_omop_date(src.LAB_ORDER_DATE)) IS NOT NULL
    QUALIFY ROW_NUMBER() OVER (PARTITION BY src.LAB_RESULT_CM_ID ORDER BY CAST(src AS VARCHAR)) = 1;
  ", patid_expr, .TYPE_CONCEPT_EHR_MEASUREMENT, patid_expr, .today_iso()))
  audit <- .audit_source_dates(
    con, "LAB_RESULT_CM", "measurement", "_temp_lab_result", "LAB_RESULT_CM_ID",
    "parse_omop_date(src.RESULT_DATE)",
    list(SPECIMEN_DATE = "parse_omop_date(src.SPECIMEN_DATE)", LAB_ORDER_DATE = "parse_omop_date(src.LAB_ORDER_DATE)")
  )
  audit$concept_mapping <- .audit_lab_mapping(con, first_id)
  DBI::dbExecute(con, "DROP VIEW IF EXISTS _temp_lab_result;")
  DBI::dbExecute(con, "DROP TABLE IF EXISTS _lab_ucum_variants;")
  DBI::dbExecute(con, "DROP TABLE IF EXISTS _lab_qual_values;")
  invisible(audit)
}

#' Load PCORnet VITAL into measurement and observation
#'
#' Loads `vital.csv` into `measurement` (height, weight, BMI, systolic and diastolic BP) and `observation` (smoking).
#' Mirror of Python `load_vital()`. Each analyte takes the vocabulary-resolved standard LOINC concept and falls back to
#' a fixed OMOP concept (3036277 height, 3025315 weight, 3038553 BMI, 3004249 systolic, 3012888 diastolic), never 0.
#'
#' @param con A DuckDB connection with the CDM tables and mapping macros loaded.
#' @param source_dir Directory holding the PCORnet CSVs.
#' @param site_id,disambiguate_patids As in [etl_pcornet()].
#' @param derive_bmi Add a BMI row (703 x lb / in^2) where height and weight exist but BMI does not.
#' @param plausible_ranges `NULL` (default), `TRUE` for the package defaults (HT 10-100 in, WT 1-1500 lb, BMI 5-200,
#'   SYSTOLIC 40-300, DIASTOLIC 20-200), or a named list such as `list(SYSTOLIC = c(40, 300))`. Values outside are dropped.
#'   Zero and negative values are always dropped.
#' @return Invisibly, `list(rows_loaded = <named integer>, rows_dropped_implausible = <named integer>)`.
#' @export
load_vital <- function(con, source_dir, site_id = NULL, disambiguate_patids = FALSE,
                       derive_bmi = TRUE, plausible_ranges = NULL) {
  summary <- list(rows_loaded = integer(0), rows_dropped_implausible = integer(0), dropped_undated = 0L, date_audit = NULL)
  path <- find_source_file(source_dir, "vital")
  if (is.null(path)) {
    cat("Skipping VITAL - no vital.csv found (optional table)
")
    return(invisible(summary))
  }
  default_ranges <- list(HT = c(10, 100), WT = c(1, 1500), BMI = c(5, 200), SYSTOLIC = c(40, 300), DIASTOLIC = c(20, 200))
  ranges <- if (isTRUE(plausible_ranges)) default_ranges else as.list(plausible_ranges)
  prepare_source_view(
    con, "_temp_vital", path,
    c("VITALID", "PATID", "ENCOUNTERID", "MEASURE_DATE", "MEASURE_TIME",
      "VITAL_SOURCE", "HT", "WT", "ORIGINAL_BMI", "BMI", "SYSTOLIC", "DIASTOLIC", "SMOKING", "TOBACCO")
  )
  patid_expr <- .patid_with_site(site_id, disambiguate_patids)

  # Staged, single-analyte inserts (FR-C5) avoid DuckDB memory access violations
  # analyte -> LOINC, fallback standard concept, UCUM unit, unit concept (same table as Python VITAL_ANALYTES)
  meta <- list(
    HT = list("8302-2", 3036277L, "[in_us]", 9326L), WT = list("29463-7", 3025315L, "[lb_av]", 8739L),
    BMI = list("39156-5", 3038553L, "kg/m2", 9531L), SYSTOLIC = list("8480-6", 3004249L, "mm[Hg]", 8876L),
    DIASTOLIC = list("8462-4", 3012888L, "mm[Hg]", 8876L)
  )
  bmi_col <- "TRY_CAST(COALESCE(ORIGINAL_BMI, BMI) AS DOUBLE)"
  ht_col <- "TRY_CAST(HT AS DOUBLE)"
  wt_col <- "TRY_CAST(WT AS DOUBLE)"
  stages <- list(
    list(tag = "HT", analyte = "HT", val = ht_col), list(tag = "WT", analyte = "WT", val = wt_col),
    list(tag = "BMI", analyte = "BMI", val = bmi_col),
    list(tag = "SYSTOLIC", analyte = "SYSTOLIC", val = "TRY_CAST(SYSTOLIC AS DOUBLE)"),
    list(tag = "DIASTOLIC", analyte = "DIASTOLIC", val = "TRY_CAST(DIASTOLIC AS DOUBLE)")
  )
  if (isTRUE(derive_bmi)) {
    stages[[length(stages) + 1]] <- list(tag = "BMI_DERIVED", analyte = "BMI",
                                         val = sprintf("ROUND(703.0 * %s / (%s * %s), 2)", wt_col, ht_col, ht_col))
  }
  today <- .today_iso()
  for (a in stages) {
    m <- meta[[a$analyte]]
    cond <- if (a$tag == "BMI_DERIVED") sprintf("%s IS NULL AND %s > 0 AND %s > 0", bmi_col, ht_col, wt_col)
            else sprintf("%s IS NOT NULL AND %s > 0", a$val, a$val)
    if (!is.null(ranges[[a$analyte]])) {
      lo <- as.numeric(ranges[[a$analyte]][1]); hi <- as.numeric(ranges[[a$analyte]][2])
      bad <- DBI::dbGetQuery(con, sprintf("SELECT COUNT(*) AS n FROM _temp_vital WHERE %s AND NOT (%s BETWEEN %s AND %s)",
                                          cond, a$val, format(lo, scientific = FALSE), format(hi, scientific = FALSE)))$n
      summary$rows_dropped_implausible[a$tag] <- as.integer(bad)
      cond <- sprintf("%s AND %s BETWEEN %s AND %s", cond, a$val, format(lo, scientific = FALSE), format(hi, scientific = FALSE))
    }
    before <- DBI::dbGetQuery(con, "SELECT COUNT(*) AS n FROM measurement")$n
    run_insert(con, sprintf("MEASUREMENT (from VITAL - %s)", a$tag), sprintf("
      INSERT INTO measurement
      SELECT
          ROW_NUMBER() OVER () + (SELECT COALESCE(MAX(measurement_id), 0) FROM measurement) AS measurement_id,
          COALESCE(p.person_id, pcornet_id(%s)) AS person_id,
          COALESCE(
              NULLIF(COALESCE(
                  stcm.target_concept_id,
                  cr.concept_id_2,
                  CASE WHEN c.standard_concept = 'S' THEN c.concept_id ELSE 0 END
              ), 0),
              %d
          ) AS measurement_concept_id,
          parse_omop_date(src.MEASURE_DATE) AS measurement_date,
          parse_omop_datetime(src.MEASURE_DATE, src.MEASURE_TIME) AS measurement_datetime,
          src.MEASURE_TIME AS measurement_time,
          %d AS measurement_type_concept_id,
          0 AS operator_concept_id,
          %s AS value_as_number,
          0 AS value_as_concept_id,
          %d AS unit_concept_id,
          NULL AS range_low,
          NULL AS range_high,
          NULL AS provider_id,
          COALESCE(vo.visit_occurrence_id, pcornet_id(src.ENCOUNTERID)) AS visit_occurrence_id,
          NULL AS visit_detail_id,
          '%s' AS measurement_source_value,
          COALESCE(c.concept_id, 0) AS measurement_source_concept_id,
          '%s' AS unit_source_value,
          %d AS unit_source_concept_id,
          CAST(%s AS VARCHAR) AS value_source_value,
          NULL AS measurement_event_id,
          0 AS meas_event_field_concept_id
      FROM _temp_vital src
      LEFT JOIN person p
        ON p.person_source_value = %s
      LEFT JOIN visit_occurrence vo
        ON vo.visit_source_value = src.ENCOUNTERID
      LEFT JOIN concept c
        ON c.vocabulary_id = 'LOINC'
       AND c.concept_code = '%s'
      LEFT JOIN @MAPS_TO@ cr
        ON cr.concept_id_1 = c.concept_id
      LEFT JOIN (
          SELECT source_code, MIN(target_concept_id) AS target_concept_id
          FROM source_to_concept_map
          WHERE source_vocabulary_id = 'LOINC'
            AND (invalid_reason IS NULL OR invalid_reason = '')
            AND (valid_end_date IS NULL OR valid_end_date >= DATE '%s')
          GROUP BY source_code
      ) stcm
        ON stcm.source_code = '%s'
      WHERE %s
        AND parse_omop_date(src.MEASURE_DATE) IS NOT NULL
      QUALIFY ROW_NUMBER() OVER (PARTITION BY src.VITALID, '%s' ORDER BY CAST(src AS VARCHAR)) = 1;
    ", patid_expr, m[[2]], .TYPE_CONCEPT_EHR_MEASUREMENT, a$val, m[[4]], m[[1]], m[[3]], m[[4]], a$val,
       patid_expr, m[[1]], today, m[[1]], cond, a$tag))
    after <- DBI::dbGetQuery(con, "SELECT COUNT(*) AS n FROM measurement")$n
    summary$rows_loaded[a$tag] <- as.integer(after - before)
  }
  # PCORnet VITAL.SMOKING -> OBSERVATION "Tobacco smoking status" (LOINC 72166-2, concept 43054909) with the
  # matching LOINC answer concept in value_as_concept_id. NI/UN/OT and unrecognized codes carry no status.
  run_insert(con, "OBSERVATION (smoking status from VITAL)", gsub("__PATID__", patid_expr, "
    INSERT INTO observation
    SELECT
        ROW_NUMBER() OVER (ORDER BY src.VITALID) + (SELECT COALESCE(MAX(observation_id), 0) FROM observation) AS observation_id,
        COALESCE(p.person_id, pcornet_id(__PATID__)) AS person_id,
        43054909 AS observation_concept_id,
        parse_omop_date(src.MEASURE_DATE) AS observation_date,
        parse_omop_datetime(src.MEASURE_DATE, src.MEASURE_TIME) AS observation_datetime,
        32817 AS observation_type_concept_id,
        NULL AS value_as_number,
        NULL AS value_as_string,
        sm.value_concept_id AS value_as_concept_id,
        NULL AS qualifier_concept_id,
        NULL AS unit_concept_id,
        NULL AS provider_id,
        COALESCE(vo.visit_occurrence_id, pcornet_id(src.ENCOUNTERID)) AS visit_occurrence_id,
        NULL AS visit_detail_id,
        '72166-2' AS observation_source_value,
        0 AS observation_source_concept_id,
        NULL AS unit_source_value,
        NULL AS qualifier_source_value,
        CASE WHEN LPAD(TRIM(src.SMOKING), 2, '0') IN ('01', '02', '03', '04', '05', '06', '07', '08') THEN src.SMOKING ELSE 'TOBACCO ' || TRIM(src.TOBACCO) END AS value_source_value,
        NULL AS observation_event_id,
        0 AS obs_event_field_concept_id
    FROM _temp_vital src
    JOIN (VALUES ('01', 45881517), ('02', 45884037), ('03', 45883458), ('04', 45879404), ('05', 45881518), ('06', 45885135), ('07', 45884038), ('08', 45878118)) sm(code, value_concept_id)
      ON sm.code = CASE WHEN LPAD(TRIM(src.SMOKING), 2, '0') IN ('01', '02', '03', '04', '05', '06', '07', '08') THEN LPAD(TRIM(src.SMOKING), 2, '0') ELSE CASE LPAD(TRIM(src.TOBACCO), 2, '0') WHEN '01' THEN '05' WHEN '02' THEN '04' WHEN '03' THEN '03' END END
    LEFT JOIN person p
      ON p.person_source_value = __PATID__
    LEFT JOIN visit_occurrence vo
      ON vo.visit_source_value = src.ENCOUNTERID
    WHERE src.VITALID IS NOT NULL
      AND parse_omop_date(src.MEASURE_DATE) IS NOT NULL
    QUALIFY ROW_NUMBER() OVER (PARTITION BY src.VITALID ORDER BY CAST(src AS VARCHAR)) = 1;
  "))
  v_audit <- .audit_source_dates(con, "VITAL", "measurement", "_temp_vital", "VITALID", "parse_omop_date(src.MEASURE_DATE)")
  summary$dropped_undated <- v_audit$dropped_undated
  summary$date_audit <- v_audit
  DBI::dbExecute(con, "DROP VIEW IF EXISTS _temp_vital;")
  invisible(summary)
}

.load_drug_exposure <- function(con, source_dir, site_id = NULL, disambiguate_patids = FALSE) {
  patid_expr <- .patid_with_site(site_id, disambiguate_patids)
  tables_lower <- tolower(DBI::dbGetQuery(con, "SELECT table_name FROM duckdb_tables()")$table_name)
  vo_sdt <- if ("visit_occurrence" %in% tables_lower && "visit_start_date" %in% tolower(DBI::dbGetQuery(con, "DESCRIBE visit_occurrence")$column_name)) "vo.visit_start_date" else "CAST(NULL AS DATE)"
  loaded_any <- FALSE
  audits <- list()

  # 1. PRESCRIBING
  path_rx <- find_source_file(source_dir, "prescribing")
  if (!is.null(path_rx)) {
    loaded_any <- TRUE
    prepare_source_view(
      con, "_temp_prescribing", path_rx,
      c("PRESCRIBINGID", "PATID", "RXNORM_CUI", "RX_START_DATE", "RX_ORDER_DATE", "RX_END_DATE",
        "RAW_RX_MED_NAME", "RAW_RX_NDC", "PROVIDERID", "ENCOUNTERID")
    )
    rx_sql <- sprintf("
      INSERT INTO drug_exposure
      SELECT
          ROW_NUMBER() OVER (ORDER BY src.PRESCRIBINGID) + (SELECT COALESCE(MAX(drug_exposure_id), 0) FROM drug_exposure) AS drug_exposure_id,
          COALESCE(p.person_id, pcornet_id(%s)) AS person_id,
          COALESCE(
              stcm.target_concept_id,
              cr.concept_id_2,
              CASE WHEN c.standard_concept = 'S' THEN c.concept_id ELSE 0 END,
              0
          ) AS drug_concept_id,
          COALESCE(parse_omop_date(src.RX_START_DATE), parse_omop_date(src.RX_ORDER_DATE), __VOSDT__) AS drug_exposure_start_date,
          COALESCE(parse_omop_datetime(COALESCE(src.RX_START_DATE, src.RX_ORDER_DATE), NULL), CAST(__VOSDT__ AS TIMESTAMP)) AS drug_exposure_start_datetime,
          COALESCE(parse_omop_date(src.RX_END_DATE), parse_omop_date(src.RX_START_DATE), parse_omop_date(src.RX_ORDER_DATE), __VOSDT__) AS drug_exposure_end_date,
          parse_omop_datetime(src.RX_END_DATE, NULL) AS drug_exposure_end_datetime,
          NULL AS verbatim_end_date,
          %d AS drug_type_concept_id,
          NULL AS stop_reason,
          NULL AS refills,
          NULL AS quantity,
          NULL AS days_supply,
          NULL AS sig,
          0 AS route_concept_id,
          NULL AS lot_number,
          COALESCE(pr.provider_id, pcornet_id(src.PROVIDERID)) AS provider_id,
          COALESCE(vo.visit_occurrence_id, pcornet_id(src.ENCOUNTERID)) AS visit_occurrence_id,
          NULL AS visit_detail_id,
          COALESCE(src.RXNORM_CUI, src.RAW_RX_NDC, src.RAW_RX_MED_NAME) AS drug_source_value,
          COALESCE(c.concept_id, 0) AS drug_source_concept_id,
          NULL AS route_source_value,
          NULL AS dose_unit_source_value
      FROM _temp_prescribing src
      LEFT JOIN person p
        ON p.person_source_value = %s
      LEFT JOIN provider pr
        ON pr.provider_source_value = src.PROVIDERID
      LEFT JOIN visit_occurrence vo
        ON vo.visit_source_value = src.ENCOUNTERID
      LEFT JOIN concept c
        ON c.vocabulary_id = 'RxNorm'
       AND c.concept_code = src.RXNORM_CUI
      LEFT JOIN @MAPS_TO@ cr
        ON cr.concept_id_1 = c.concept_id
      LEFT JOIN (
          SELECT source_code, MIN(target_concept_id) AS target_concept_id
          FROM source_to_concept_map
          WHERE source_vocabulary_id = 'RxNorm'
            AND (invalid_reason IS NULL OR invalid_reason = '')
            AND (valid_end_date IS NULL OR valid_end_date >= DATE '%s')
          GROUP BY source_code
      ) stcm
        ON stcm.source_code = src.RXNORM_CUI
      WHERE src.PRESCRIBINGID IS NOT NULL
        AND COALESCE(parse_omop_date(src.RX_START_DATE), parse_omop_date(src.RX_ORDER_DATE), __VOSDT__) IS NOT NULL
      QUALIFY ROW_NUMBER() OVER (PARTITION BY src.PRESCRIBINGID ORDER BY CAST(src AS VARCHAR)) = 1;
    ", patid_expr, .TYPE_CONCEPT_EHR_DRUG, patid_expr, .today_iso())
    run_insert(con, "DRUG_EXPOSURE (from PRESCRIBING)", gsub("__VOSDT__", vo_sdt, rx_sql, fixed = TRUE))
    audits[[length(audits) + 1L]] <- .audit_source_dates(
      con, "PRESCRIBING", "drug_exposure", "_temp_prescribing", "PRESCRIBINGID",
      "parse_omop_date(src.RX_START_DATE)",
      list(RX_ORDER_DATE = "parse_omop_date(src.RX_ORDER_DATE)", visit_start_date = vo_sdt),
      join_visit = TRUE, vo_sdt = vo_sdt
    )
    DBI::dbExecute(con, "DROP VIEW IF EXISTS _temp_prescribing;")
  }

  # 2. MED_ADMIN
  path_admin <- find_source_file(source_dir, "med_admin")
  if (!is.null(path_admin)) {
    loaded_any <- TRUE
    prepare_source_view(
      con, "_temp_med_admin", path_admin,
      c("MEDADMINID", "PATID", "ENCOUNTERID", "MEDADMIN_CODE", "MEDADMIN_TYPE", "MEDADMIN_START_DATE",
        "MEDADMIN_START_TIME", "MEDADMIN_STOP_DATE", "RAW_MEDADMIN_MED_NAME",
        "RAW_RX_NDC", "PROVIDERID", "MEDADMIN_DOSE_ADMIN", "MEDADMIN_DOSE_ADMIN_UNIT", "MEDADMIN_ROUTE")
    )
    ma_sql <- sprintf("
      INSERT INTO drug_exposure
      SELECT
          ROW_NUMBER() OVER (ORDER BY src.MEDADMINID) + (SELECT COALESCE(MAX(drug_exposure_id), 0) FROM drug_exposure) AS drug_exposure_id,
          COALESCE(p.person_id, pcornet_id(%s)) AS person_id,
          COALESCE(
              stcm.target_concept_id,
              cr.concept_id_2,
              CASE WHEN c.standard_concept = 'S' THEN c.concept_id ELSE 0 END,
              0
          ) AS drug_concept_id,
          COALESCE(parse_omop_date(src.MEDADMIN_START_DATE), __VOSDT__) AS drug_exposure_start_date,
          COALESCE(parse_omop_datetime(src.MEDADMIN_START_DATE, src.MEDADMIN_START_TIME), CAST(__VOSDT__ AS TIMESTAMP)) AS drug_exposure_start_datetime,
          COALESCE(parse_omop_date(src.MEDADMIN_STOP_DATE), parse_omop_date(src.MEDADMIN_START_DATE), __VOSDT__) AS drug_exposure_end_date,
          parse_omop_datetime(COALESCE(src.MEDADMIN_STOP_DATE, src.MEDADMIN_START_DATE), NULL) AS drug_exposure_end_datetime,
          NULL AS verbatim_end_date,
          %d AS drug_type_concept_id,
          NULL AS stop_reason,
          NULL AS refills,
          TRY_CAST(src.MEDADMIN_DOSE_ADMIN AS DOUBLE) AS quantity,
          NULL AS days_supply,
          NULL AS sig,
          0 AS route_concept_id,
          NULL AS lot_number,
          COALESCE(pr.provider_id, pcornet_id(src.PROVIDERID)) AS provider_id,
          COALESCE(vo.visit_occurrence_id, pcornet_id(src.ENCOUNTERID)) AS visit_occurrence_id,
          NULL AS visit_detail_id,
          COALESCE(src.MEDADMIN_CODE, src.RAW_RX_NDC, src.RAW_MEDADMIN_MED_NAME) AS drug_source_value,
          COALESCE(c.concept_id, 0) AS drug_source_concept_id,
          src.MEDADMIN_ROUTE AS route_source_value,
          src.MEDADMIN_DOSE_ADMIN_UNIT AS dose_unit_source_value
      FROM _temp_med_admin src
      LEFT JOIN person p
        ON p.person_source_value = %s
      LEFT JOIN provider pr
        ON pr.provider_source_value = src.PROVIDERID
      LEFT JOIN visit_occurrence vo
        ON vo.visit_source_value = src.ENCOUNTERID
      LEFT JOIN concept c
        ON c.vocabulary_id = CASE
             WHEN UPPER(TRIM(COALESCE(src.MEDADMIN_TYPE, ''))) = 'ND' THEN 'NDC'
             WHEN UPPER(TRIM(COALESCE(src.MEDADMIN_TYPE, ''))) IN ('CH', 'CP') THEN 'HCPCS'
             WHEN UPPER(TRIM(COALESCE(src.MEDADMIN_TYPE, ''))) = 'RX' THEN 'RxNorm'
             WHEN src.MEDADMIN_CODE IS NULL AND src.RAW_RX_NDC IS NOT NULL THEN 'NDC'
             ELSE 'RxNorm'
           END
       AND c.concept_code = COALESCE(src.MEDADMIN_CODE, src.RAW_RX_NDC)
      LEFT JOIN @MAPS_TO@ cr
        ON cr.concept_id_1 = c.concept_id
      LEFT JOIN (
          SELECT source_code, source_vocabulary_id, MIN(target_concept_id) AS target_concept_id
          FROM source_to_concept_map
          WHERE (invalid_reason IS NULL OR invalid_reason = '')
            AND (valid_end_date IS NULL OR valid_end_date >= DATE '%s')
          GROUP BY source_code, source_vocabulary_id
      ) stcm
        ON stcm.source_code = COALESCE(src.MEDADMIN_CODE, src.RAW_RX_NDC)
       AND stcm.source_vocabulary_id = CASE
             WHEN UPPER(TRIM(COALESCE(src.MEDADMIN_TYPE, ''))) = 'ND' THEN 'NDC'
             WHEN UPPER(TRIM(COALESCE(src.MEDADMIN_TYPE, ''))) IN ('CH', 'CP') THEN 'HCPCS'
             WHEN UPPER(TRIM(COALESCE(src.MEDADMIN_TYPE, ''))) = 'RX' THEN 'RxNorm'
             WHEN src.MEDADMIN_CODE IS NULL AND src.RAW_RX_NDC IS NOT NULL THEN 'NDC'
             ELSE 'RxNorm'
           END
      WHERE src.MEDADMINID IS NOT NULL
        AND COALESCE(parse_omop_date(src.MEDADMIN_START_DATE), __VOSDT__) IS NOT NULL
      QUALIFY ROW_NUMBER() OVER (PARTITION BY src.MEDADMINID ORDER BY CAST(src AS VARCHAR)) = 1;
    ", patid_expr, .TYPE_CONCEPT_MED_ADMIN, patid_expr, .today_iso())
    run_insert(con, "DRUG_EXPOSURE (from MED_ADMIN)", gsub("__VOSDT__", vo_sdt, ma_sql, fixed = TRUE))
    audits[[length(audits) + 1L]] <- .audit_source_dates(
      con, "MED_ADMIN", "drug_exposure", "_temp_med_admin", "MEDADMINID",
      "parse_omop_date(src.MEDADMIN_START_DATE)",
      list(visit_start_date = vo_sdt),
      join_visit = TRUE, vo_sdt = vo_sdt
    )
    DBI::dbExecute(con, "DROP VIEW IF EXISTS _temp_med_admin;")
  }

  # 3. DISPENSING
  path_disp <- find_source_file(source_dir, "dispensing")
  if (!is.null(path_disp)) {
    loaded_any <- TRUE
    prepare_source_view(
      con, "_temp_dispensing", path_disp,
      c("DISPENSINGID", "PATID", "PRESCRIBINGID", "DISPENSING_DATE",
        "RAW_RX_NDC", "DISPENSING_SUP", "DISPENSING_AMT", "DISPENSING_TYPE")
    )
    run_insert(con, "DRUG_EXPOSURE (from DISPENSING)", sprintf("
      INSERT INTO drug_exposure
      SELECT
          ROW_NUMBER() OVER (ORDER BY src.DISPENSINGID) + (SELECT COALESCE(MAX(drug_exposure_id), 0) FROM drug_exposure) AS drug_exposure_id,
          COALESCE(p.person_id, pcornet_id(%s)) AS person_id,
          COALESCE(
              stcm.target_concept_id,
              cr.concept_id_2,
              CASE WHEN c.standard_concept = 'S' THEN c.concept_id ELSE 0 END,
              0
          ) AS drug_concept_id,
          parse_omop_date(src.DISPENSING_DATE) AS drug_exposure_start_date,
          parse_omop_datetime(src.DISPENSING_DATE, NULL) AS drug_exposure_start_datetime,
          -- a supply outside 1..365 (OHDSI DQD plausible range; 999 / 9999 are placeholders) is missing: end = dispensing day
          CASE WHEN TRY_CAST(src.DISPENSING_SUP AS INTEGER) BETWEEN 1 AND 365
               THEN CAST(parse_omop_date(src.DISPENSING_DATE) AS DATE) + (TRY_CAST(src.DISPENSING_SUP AS INTEGER) - 1)
               ELSE CAST(parse_omop_date(src.DISPENSING_DATE) AS DATE) END AS drug_exposure_end_date,
          NULL AS drug_exposure_end_datetime,
          NULL AS verbatim_end_date,
          %d AS drug_type_concept_id,
          NULL AS stop_reason,
          NULL AS refills,
          TRY_CAST(src.DISPENSING_AMT AS DOUBLE) AS quantity,
          CASE WHEN TRY_CAST(src.DISPENSING_SUP AS INTEGER) BETWEEN 1 AND 365 THEN TRY_CAST(src.DISPENSING_SUP AS INTEGER) END AS days_supply,
          NULL AS sig,
          0 AS route_concept_id,
          NULL AS lot_number,
          NULL AS provider_id,
          NULL AS visit_occurrence_id,
          NULL AS visit_detail_id,
          src.RAW_RX_NDC AS drug_source_value,
          COALESCE(c.concept_id, 0) AS drug_source_concept_id,
          NULL AS route_source_value,
          NULL AS dose_unit_source_value
      FROM _temp_dispensing src
      LEFT JOIN person p
        ON p.person_source_value = %s
      LEFT JOIN concept c
        ON c.vocabulary_id = CASE
             WHEN UPPER(TRIM(COALESCE(src.DISPENSING_TYPE, ''))) = 'RX' THEN 'RxNorm'
             WHEN UPPER(TRIM(COALESCE(src.DISPENSING_TYPE, ''))) IN ('CH', 'CP') THEN 'HCPCS'
             WHEN UPPER(TRIM(COALESCE(src.DISPENSING_TYPE, ''))) = 'ND' THEN 'NDC'
             ELSE 'NDC'
           END
       AND c.concept_code = src.RAW_RX_NDC
      LEFT JOIN @MAPS_TO@ cr
        ON cr.concept_id_1 = c.concept_id
      LEFT JOIN (
          SELECT source_code, source_vocabulary_id, MIN(target_concept_id) AS target_concept_id
          FROM source_to_concept_map
          WHERE (invalid_reason IS NULL OR invalid_reason = '')
            AND (valid_end_date IS NULL OR valid_end_date >= DATE '%s')
          GROUP BY source_code, source_vocabulary_id
      ) stcm
        ON stcm.source_code = src.RAW_RX_NDC
       AND stcm.source_vocabulary_id = CASE
             WHEN UPPER(TRIM(COALESCE(src.DISPENSING_TYPE, ''))) = 'RX' THEN 'RxNorm'
             WHEN UPPER(TRIM(COALESCE(src.DISPENSING_TYPE, ''))) IN ('CH', 'CP') THEN 'HCPCS'
             WHEN UPPER(TRIM(COALESCE(src.DISPENSING_TYPE, ''))) = 'ND' THEN 'NDC'
             ELSE 'NDC'
           END
      WHERE src.DISPENSINGID IS NOT NULL
        AND parse_omop_date(src.DISPENSING_DATE) IS NOT NULL
      QUALIFY ROW_NUMBER() OVER (PARTITION BY src.DISPENSINGID ORDER BY CAST(src AS VARCHAR)) = 1;
    ", patid_expr, .TYPE_CONCEPT_DISPENSING, patid_expr, .today_iso()))
    disp_audit <- .audit_source_dates(
      con, "DISPENSING", "drug_exposure", "_temp_dispensing", "DISPENSINGID",
      "parse_omop_date(src.DISPENSING_DATE)"
    )
    # a recorded supply outside 1..365 is read as missing (null-code audit): counted, never silent
    n_bad <- as.integer(DBI::dbGetQuery(con, "SELECT count(*) AS n FROM _temp_dispensing src
      WHERE TRY_CAST(src.DISPENSING_SUP AS INTEGER) IS NOT NULL
        AND NOT TRY_CAST(src.DISPENSING_SUP AS INTEGER) BETWEEN 1 AND 365")$n[[1]])
    disp_audit$days_supply_implausible <- n_bad
    if (n_bad > 0L) {
      cat(sprintf(paste0("  -> [DISPENSING] %d row(s) have a days supply outside 1-365: read as missing ",
                         "(days_supply empty, exposure ends on the dispensing day)\n"), n_bad))
    }
    audits[[length(audits) + 1L]] <- disp_audit
    DBI::dbExecute(con, "DROP VIEW IF EXISTS _temp_dispensing;")
  }

  if (!loaded_any) {
    cat("Skipping DRUG_EXPOSURE - no prescribing.csv, med_admin.csv, or dispensing.csv found\n")
  } else {
    routed <- route_drug_domains(con)
    if (routed$total_routed > 0L) {
      cat(sprintf("  -> routed %d non-Drug exposure row(s) to OMOP v5.4 domain tables\n", routed$total_routed))
    }
  }
  invisible(audits)
}

.insert_mapped_cols <- function(con, table_name, col_exprs, from_where_sql) {
  desc <- DBI::dbGetQuery(con, sprintf("DESCRIBE %s", table_name))
  lower_map <- stats::setNames(as.character(col_exprs), tolower(names(col_exprs)))
  col_names <- character(nrow(desc))
  select_exprs <- character(nrow(desc))
  for (i in seq_len(nrow(desc))) {
    cname <- as.character(desc$column_name[[i]])
    ctype <- toupper(as.character(desc$column_type[[i]]))
    nullable <- toupper(as.character(desc$null[[i]]))
    col_names[[i]] <- sprintf('"%s"', cname)
    cl <- tolower(cname)
    if (cl %in% names(lower_map)) {
      select_exprs[[i]] <- lower_map[[cl]]
    } else if (identical(nullable, "NO") && grepl("INT|DOUBLE|FLOAT|DECIMAL", ctype)) {
      select_exprs[[i]] <- "0"
    } else {
      select_exprs[[i]] <- "NULL"
    }
  }
  before <- as.integer(DBI::dbGetQuery(con, sprintf("SELECT count(*) AS n FROM %s", table_name))$n[[1]])
  DBI::dbExecute(con, sprintf(
    "INSERT INTO %s (%s) SELECT %s %s",
    table_name, paste(col_names, collapse = ", "), paste(select_exprs, collapse = ", "), from_where_sql
  ))
  as.integer(DBI::dbGetQuery(con, sprintf("SELECT count(*) AS n FROM %s", table_name))$n[[1]]) - before
}

#' Route non-Drug standard concepts out of drug_exposure into OMOP v5.4 domain tables
#'
#' Moves rows in `drug_exposure` whose standard `drug_concept_id` belongs to another OMOP v5.4
#' clinical event domain (`Device`, `Procedure`, `Observation`, `Measurement`) into the matching
#' domain table and removes them from `drug_exposure` (0.36.0, M1/M2). When routing to
#' `observation` or `measurement`, `value_as_number` is set to `NULL` (so an administered dose is
#' never read as a lab or vital measurement result) and the dose text and unit are preserved in
#' `value_source_value` and `unit_source_value`.
#'
#' @param con Active DuckDB connection.
#' @param dry_run Logical; if `TRUE`, return counts without modifying tables.
#' @return Named list of counts (`device_exposure`, `procedure_occurrence`, `observation`,
#'   `measurement`, `total_routed`).
#' @export
route_drug_domains <- function(con, dry_run = FALSE) {
  tables_lower <- tolower(DBI::dbGetQuery(con, "SELECT table_name FROM duckdb_tables()")$table_name)
  out <- list(device_exposure = 0L, procedure_occurrence = 0L, observation = 0L, measurement = 0L, total_routed = 0L)
  dcols <- tolower(DBI::dbGetQuery(con, "DESCRIBE drug_exposure")$column_name)
  qty_expr <- if ("quantity" %in% dcols) "TRY_CAST(round(x.quantity) AS INTEGER)" else "NULL"
  qty_flt <- if ("quantity" %in% dcols) "TRY_CAST(x.quantity AS DOUBLE)" else "NULL"
  prov_expr <- if ("provider_id" %in% dcols) "x.provider_id" else "NULL"
  vid_expr <- if ("visit_occurrence_id" %in% dcols) "x.visit_occurrence_id" else "NULL"
  vd_expr <- if ("visit_detail_id" %in% dcols) "x.visit_detail_id" else "NULL"
  sv_expr <- if ("drug_source_value" %in% dcols) "x.drug_source_value" else "NULL"
  scid_expr <- if ("drug_source_concept_id" %in% dcols) "coalesce(x.drug_source_concept_id, 0)" else "0"
  usv_expr <- if ("dose_unit_source_value" %in% dcols) "x.dose_unit_source_value" else "NULL"
  edt_expr <- if ("drug_exposure_end_date" %in% dcols) "x.drug_exposure_end_date" else "x.drug_exposure_start_date"
  edts_expr <- if ("drug_exposure_end_datetime" %in% dcols) "x.drug_exposure_end_datetime" else "NULL"
  sdts_expr <- if ("drug_exposure_start_datetime" %in% dcols) "x.drug_exposure_start_datetime" else "CAST(x.drug_exposure_start_date AS TIMESTAMP)"
  vsv_expr <- "CASE WHEN qty_f IS NOT NULL THEN regexp_replace(CAST(qty_f AS VARCHAR), '\\.0$', '') END"

  on.exit(try(DBI::dbExecute(con, "DROP TABLE IF EXISTS _rdd_src"), silent = TRUE), add = TRUE)
  DBI::dbExecute(con, sprintf("
    CREATE OR REPLACE TEMP TABLE _rdd_src AS
    SELECT x.rowid AS rid, c.domain_id AS dom, x.person_id AS pid, x.drug_concept_id AS cid,
           x.drug_exposure_start_date AS sdt, %s AS sdts, %s AS edt, %s AS edts,
           x.drug_type_concept_id AS tcid, %s AS qty_i, %s AS qty_f,
           %s AS prov, %s AS vid, %s AS vd,
           %s AS sv, %s AS scid, %s AS usv
    FROM drug_exposure x JOIN concept c ON c.concept_id = x.drug_concept_id
    WHERE coalesce(x.drug_concept_id, 0) <> 0
      AND c.domain_id IN ('Device', 'Procedure', 'Observation', 'Measurement')
  ", sdts_expr, edt_expr, edts_expr, qty_expr, qty_flt, prov_expr, vid_expr, vd_expr, sv_expr, scid_expr, usv_expr))

  cnt_df <- DBI::dbGetQuery(con, "SELECT dom, count(*) AS n FROM _rdd_src GROUP BY 1")
  counts <- stats::setNames(as.integer(cnt_df$n), as.character(cnt_df$dom))
  domain_tables <- list(
    list(dom = "Device", tbl = "device_exposure"),
    list(dom = "Procedure", tbl = "procedure_occurrence"),
    list(dom = "Observation", tbl = "observation"),
    list(dom = "Measurement", tbl = "measurement")
  )
  routed_domains <- character(0)
  for (dt in domain_tables) {
    n <- if (dt$dom %in% names(counts)) counts[[dt$dom]] else 0L
    if (n <= 0L || !(dt$tbl %in% tables_lower)) next
    out[[dt$tbl]] <- n
    routed_domains <- c(routed_domains, dt$dom)
    if (isTRUE(dry_run)) next
    if (identical(dt$tbl, "device_exposure")) {
      .insert_mapped_cols(con, dt$tbl, list(
        device_exposure_id = "(SELECT coalesce(max(device_exposure_id), 0) FROM device_exposure) + row_number() OVER (ORDER BY rid)",
        person_id = "pid", device_concept_id = "cid",
        device_exposure_start_date = "sdt", device_exposure_start_datetime = "sdts",
        device_exposure_end_date = "edt", device_exposure_end_datetime = "edts",
        device_type_concept_id = "tcid", quantity = "qty_i", provider_id = "prov",
        visit_occurrence_id = "vid", visit_detail_id = "vd",
        device_source_value = "sv", device_source_concept_id = "scid",
        unit_concept_id = "0", unit_source_value = "usv", unit_source_concept_id = "0"
      ), "FROM _rdd_src WHERE dom = 'Device'")
    } else if (identical(dt$tbl, "procedure_occurrence")) {
      .insert_mapped_cols(con, dt$tbl, list(
        procedure_occurrence_id = "(SELECT coalesce(max(procedure_occurrence_id), 0) FROM procedure_occurrence) + row_number() OVER (ORDER BY rid)",
        person_id = "pid", procedure_concept_id = "cid",
        procedure_date = "sdt", procedure_datetime = "sdts",
        procedure_end_date = "edt", procedure_end_datetime = "edts",
        procedure_type_concept_id = "tcid", modifier_concept_id = "0", quantity = "qty_i",
        provider_id = "prov", visit_occurrence_id = "vid", visit_detail_id = "vd",
        procedure_source_value = "sv", procedure_source_concept_id = "scid"
      ), "FROM _rdd_src WHERE dom = 'Procedure'")
    } else if (identical(dt$tbl, "observation")) {
      .insert_mapped_cols(con, dt$tbl, list(
        observation_id = "(SELECT coalesce(max(observation_id), 0) FROM observation) + row_number() OVER (ORDER BY rid)",
        person_id = "pid", observation_concept_id = "cid",
        observation_date = "sdt", observation_datetime = "sdts",
        observation_type_concept_id = "tcid", value_as_number = "CAST(NULL AS DOUBLE)", value_as_concept_id = "0",
        provider_id = "prov", visit_occurrence_id = "vid", visit_detail_id = "vd",
        observation_source_value = "sv", observation_source_concept_id = "scid",
        unit_source_value = "usv", value_source_value = vsv_expr, obs_event_field_concept_id = "0"
      ), "FROM _rdd_src WHERE dom = 'Observation'")
    } else if (identical(dt$tbl, "measurement")) {
      .insert_mapped_cols(con, dt$tbl, list(
        measurement_id = "(SELECT coalesce(max(measurement_id), 0) FROM measurement) + row_number() OVER (ORDER BY rid)",
        person_id = "pid", measurement_concept_id = "cid",
        measurement_date = "sdt", measurement_datetime = "sdts",
        measurement_type_concept_id = "tcid", operator_concept_id = "0",
        value_as_number = "CAST(NULL AS DOUBLE)", value_as_concept_id = "0", unit_concept_id = "0",
        provider_id = "prov", visit_occurrence_id = "vid", visit_detail_id = "vd",
        measurement_source_value = "sv", measurement_source_concept_id = "scid",
        unit_source_value = "usv", unit_source_concept_id = "0", value_source_value = vsv_expr, meas_event_field_concept_id = "0"
      ), "FROM _rdd_src WHERE dom = 'Measurement'")
    }
  }
  out$total_routed <- as.integer(out$device_exposure + out$procedure_occurrence + out$observation + out$measurement)
  if (length(routed_domains) > 0L && !isTRUE(dry_run)) {
    dom_in <- paste(sprintf("'%s'", routed_domains), collapse = ", ")
    DBI::dbExecute(con, sprintf("DELETE FROM drug_exposure WHERE rowid IN (SELECT rid FROM _rdd_src WHERE dom IN (%s))", dom_in))
  }
  out
}

#' Load Drug Exposure Records from PCORnet Extract
#'
#' @param con Active DuckDB connection.
#' @param source_dir Directory containing PCORnet CSV files.
#' @param site_id Optional site ID.
#' @param disambiguate_patids Logical, whether to disambiguate patient IDs with site ID suffix.
#' @return Invisibly, a list with one source-date audit per PCORnet table read. Called for its side effect: rows are
#'   added to `drug_exposure`.
#' @export
load_drug_exposure <- function(con, source_dir, site_id = NULL, disambiguate_patids = FALSE) {
  .load_drug_exposure(con, source_dir, site_id = site_id, disambiguate_patids = disambiguate_patids)
}

.load_death <- function(con, source_dir, site_id = NULL, disambiguate_patids = FALSE) {
  path <- find_source_file(source_dir, "death")
  if (is.null(path)) {
    cat("Skipping DEATH - no death.csv found (optional table)\n")
    return(invisible(NULL))
  }
  prepare_source_view(
    con, "_temp_death", path,
    c("PATID", "DEATH_DATE", "DEATH_DATE_IMPUTE", "DEATH_SOURCE", "DEATH_MATCH_CONFIDENCE")
  )
  patid_expr <- .patid_with_site(site_id, disambiguate_patids)

  run_insert(con, "DEATH", sprintf("
    INSERT INTO death (
        person_id,
        death_date,
        death_datetime,
        death_type_concept_id,
        cause_concept_id,
        cause_source_value,
        cause_source_concept_id
    )
    SELECT
        COALESCE(p.person_id, pcornet_id(%s)) AS person_id,
        parse_omop_date(src.DEATH_DATE) AS death_date,
        parse_omop_datetime(src.DEATH_DATE, NULL) AS death_datetime,
        %d AS death_type_concept_id,
        0 AS cause_concept_id,
        src.DEATH_SOURCE AS cause_source_value,
        0 AS cause_source_concept_id
    FROM _temp_death src
    LEFT JOIN person p
      ON p.person_source_value = %s
    WHERE src.PATID IS NOT NULL 
      AND parse_omop_date(src.DEATH_DATE) IS NOT NULL
    QUALIFY ROW_NUMBER() OVER (PARTITION BY src.PATID ORDER BY parse_omop_date(src.DEATH_DATE) DESC) = 1;
  ", patid_expr, .TYPE_CONCEPT_EHR_DEATH, patid_expr))
  # A death record needs a date in OMOP: a person whose every DEATH_DATE is blank,
  # a PCORnet null code or unreadable is left out, no date is invented, and the
  # count is reported so these deaths are visible rather than read as alive.
  dd <- DBI::dbGetQuery(con, sprintf("
    SELECT COUNT(*) FILTER (WHERE max_d IS NULL) AS n,
           COUNT(*) FILTER (WHERE max_d IS NULL AND n_text = 0) AS n_null,
           COUNT(*) FILTER (WHERE max_d IS NULL AND n_text > 0) AS n_bad
    FROM (
      SELECT MAX(parse_omop_date(src.DEATH_DATE)) AS max_d,
             COUNT(*) FILTER (WHERE NULLIF(upper(trim(CAST(src.DEATH_DATE AS VARCHAR))), '')
                              NOT IN ('NI', 'UN', 'OT')) AS n_text
      FROM _temp_death src WHERE src.PATID IS NOT NULL GROUP BY %s
    )
  ", patid_expr))
  d_drop <- as.integer(dd$n[[1]])
  d_null <- as.integer(dd$n_null[[1]])
  d_bad <- as.integer(dd$n_bad[[1]])
  if (d_drop > 0L) {
    warning(sprintf(paste0(
      "[DEATH] %d person(s) with a death record but no usable date were left out of the death table ",
      "(%d blank/NI/UN/OT, %d unreadable); no date was invented"), d_drop, d_null, d_bad), call. = FALSE)
  }
  DBI::dbExecute(con, "DROP VIEW IF EXISTS _temp_death;")
  invisible(list(source = "DEATH", cdm_table = "death", dated_by_fallback = 0L, fallback_by_column = list(),
                 dropped_undated = d_drop, dropped_null_code_date = d_null, dropped_unreadable_date = d_bad))
}

# Today's date as a SQL literal, taken from R. DuckDB's CURRENT_DATE lives in the icu extension, which the R duckdb
# 1.x binaries do not bundle and cannot always autoinstall (offline sites, some CI runners); this keeps the ETL free of
# extension downloads. Same value as CURRENT_DATE in the session's local time zone.
.today_sql <- function() sprintf("DATE '%s'", format(Sys.Date(), "%Y-%m-%d"))

# Resolves the data cutoff for observation periods (N2): NULL keeps today; "auto" is the latest clinical event dated
# before today (so build-date placeholders do not extend periods); otherwise an ISO date. Returns an ISO string or NULL.
.resolve_max_date <- function(con, max_date = NULL, min_date = "1900-01-02") {
  if (is.null(max_date)) return(NULL)
  if (identical(tolower(as.character(max_date)), "auto")) {
    lo <- format(as.Date(min_date), "%Y-%m-%d")
    cols <- list(visit_occurrence = c("visit_start_date", "visit_end_date"), condition_occurrence = "condition_start_date",
                 procedure_occurrence = "procedure_date", drug_exposure = "drug_exposure_start_date",
                 measurement = "measurement_date")
    parts <- unlist(lapply(names(cols), function(t) sprintf(
      "SELECT MAX(%1$s) AS d FROM %2$s WHERE %1$s < %4$s AND %1$s >= DATE '%3$s'", cols[[t]], t, lo, .today_sql())))
    d <- DBI::dbGetQuery(con, sprintf("SELECT MAX(d) AS d FROM (%s)", paste(parts, collapse = " UNION ALL ")))$d
    return(if (is.na(d)) NULL else format(as.Date(d), "%Y-%m-%d"))
  }
  d <- tryCatch(as.Date(max_date), error = function(e) NA)
  if (length(d) != 1L || is.na(d)) stop("`max_date` must be a date like '2024-12-31' or \"auto\".", call. = FALSE)
  format(d, "%Y-%m-%d")
}

#' Cap observation periods of an already-built database at a data cutoff
#'
#' For databases built before `max_date = "auto"` was used, whose periods end on the build date. Periods ending after
#' `cutoff` are shortened to it; periods starting after it are deleted.
#'
#' @param con Active DuckDB connection.
#' @param cutoff Data cutoff, a date like `"2026-09-30"`.
#' Unlike `max_date = "auto"` at build time, which caps only open-ended enrollment spans and keeps recorded end dates,
#' this shortens every period ending after `cutoff`, recorded ends included; `"auto"` also picks its cutoff
#' heuristically (latest event before today), while here the cutoff is the one you pass.
#'
#' @param dry_run If `TRUE`, only count what would change.
#' @param by_end_date If `TRUE` with `dry_run = TRUE`, also return `by_end_date`, a data frame of the end dates (at most
#'   20, most common first) of the periods that would be shortened, for planning a cap. Empty after a real run.
#' @return A list with `shortened` and `deleted` counts (and `by_end_date` when requested).
#' @export
cap_observation_period <- function(con, cutoff, dry_run = FALSE, by_end_date = FALSE) {
  d <- tryCatch(as.Date(cutoff), error = function(e) NA)
  if (length(d) != 1L || is.na(d)) stop("`cutoff` must be a date like '2026-09-30'.", call. = FALSE)
  hi <- format(d, "%Y-%m-%d")
  n <- function(cond) as.integer(DBI::dbGetQuery(con, sprintf(
    "SELECT COUNT(*) AS n FROM observation_period WHERE %s", cond))$n[1])
  shortened <- n(sprintf("observation_period_start_date <= DATE '%s' AND observation_period_end_date > DATE '%s'", hi, hi))
  deleted <- n(sprintf("observation_period_start_date > DATE '%s'", hi))
  if (!isTRUE(dry_run)) {
    DBI::dbExecute(con, sprintf("DELETE FROM observation_period WHERE observation_period_start_date > DATE '%s'", hi))
    DBI::dbExecute(con, sprintf("UPDATE observation_period SET observation_period_end_date = DATE '%s' WHERE observation_period_end_date > DATE '%s'", hi, hi))
  }
  out <- list(shortened = shortened, deleted = deleted)
  if (isTRUE(by_end_date)) {
    out$by_end_date <- if (isTRUE(dry_run)) DBI::dbGetQuery(con, sprintf(
      "SELECT observation_period_end_date AS end_date, COUNT(*) AS periods FROM observation_period
       WHERE observation_period_start_date <= DATE '%s' AND observation_period_end_date > DATE '%s'
       GROUP BY 1 ORDER BY periods DESC, 1 LIMIT 20", hi, hi)) else data.frame(end_date = as.Date(character()), periods = integer())
  }
  out
}

#' Synthesize Observation Period envelopes
#'
#' The period is the span from a person's first to last *plausible* event, not a real enrolment window. Events dated
#' before `min_date` (SAS/Excel zero dates such as 1840-12-31 and 1899-12-30, `1900-01-01` placeholders) or after
#' `max_date` are ignored; a person with no plausible event gets no observation period (FR-C10).
#'
#' @param con Active DuckDB connection
#' @param min_date Earliest plausible event date (default `"1900-01-02"`).
#' @param max_date Latest plausible event date; default `"auto"` is the latest event dated before today, so events
#'   filled with the build date do not set period ends. Pass the source's data cutoff as an ISO date, or `NULL` for today
#'   (the extraction date).
#' @param use_enrollment Logical. If `TRUE` (needs `_enrollment_spans` from [load_enrollment_spans()]), write each
#'   person's real enrolment spans with `period_type_concept_id = enrollment_type_concept_id` and keep the event-span
#'   rule only for people with no enrolment record.
#' @param enrollment_type_concept_id `period_type_concept_id` for enrolment-derived periods (default 0: set your
#'   site's concept).
#' @param event_domains `"all"` (default since 0.50.0) takes event dates from visits, conditions, procedures, drugs,
#'   measurements, observations, devices and death, so a period never ends before a recorded death. `"legacy"` uses only
#'   the first five, as before 0.50.0 (the shallow-models paper's site databases were built that way).
#' @return `NULL`, invisibly. Called for its side effect: `observation_period` is emptied and rebuilt.
#' @export
build_observation_period <- function(con, min_date = "1900-01-02", max_date = "auto", use_enrollment = FALSE,
                                      enrollment_type_concept_id = 0L, event_domains = c("all", "legacy")) {
  event_domains <- match.arg(event_domains)
  as_iso <- function(x, nm) {
    d <- tryCatch(as.Date(x), error = function(e) NA)
    if (length(d) != 1L || is.na(d)) stop(sprintf("`%s` must be a date like '1900-01-02'.", nm), call. = FALSE)
    format(d, "%Y-%m-%d")
  }
  lo <- as_iso(min_date, "min_date")
  cutoff <- .resolve_max_date(con, max_date, min_date)
  hi <- if (is.null(cutoff)) .today_sql() else sprintf("DATE '%s'", cutoff)
  DBI::dbExecute(con, "DELETE FROM observation_period;")
  if (isTRUE(use_enrollment)) {
    run_insert(con, "OBSERVATION_PERIOD (enrolment spans)", sprintf("
      INSERT INTO observation_period (observation_period_id, person_id, observation_period_start_date,
                                      observation_period_end_date, period_type_concept_id)
      SELECT ROW_NUMBER() OVER (ORDER BY person_id, start_date), person_id, start_date, end_date, %d
      FROM _enrollment_spans;
    ", as.integer(enrollment_type_concept_id)))
  }
  extra <- list(
    observation = "SELECT person_id, observation_date AS event_date FROM observation WHERE observation_date IS NOT NULL",
    device_exposure = c(
      "SELECT person_id, device_exposure_start_date AS event_date FROM device_exposure WHERE device_exposure_start_date IS NOT NULL",
      "SELECT person_id, COALESCE(device_exposure_end_date, device_exposure_start_date) AS event_date FROM device_exposure WHERE device_exposure_start_date IS NOT NULL"),
    death = "SELECT person_id, death_date AS event_date FROM death WHERE death_date IS NOT NULL")
  extra_events <- ""
  if (identical(event_domains, "all")) {
    have <- tolower(DBI::dbListTables(con))
    sqls <- unlist(extra[intersect(names(extra), have)], use.names = FALSE)
    if (length(sqls)) extra_events <- paste0("\n        UNION ALL\n        ", sqls, collapse = "")
  }
  run_insert(con, "OBSERVATION_PERIOD (synthesized)", sprintf("
    INSERT INTO observation_period (
        observation_period_id,
        person_id,
        observation_period_start_date,
        observation_period_end_date,
        period_type_concept_id
    )
    WITH clinical_events AS (
        SELECT person_id, visit_start_date AS event_date FROM visit_occurrence WHERE visit_start_date IS NOT NULL
        UNION ALL
        SELECT person_id, visit_end_date AS event_date FROM visit_occurrence WHERE visit_end_date IS NOT NULL
        UNION ALL
        SELECT person_id, condition_start_date AS event_date FROM condition_occurrence WHERE condition_start_date IS NOT NULL
        UNION ALL
        SELECT person_id, COALESCE(condition_end_date, condition_start_date) AS event_date FROM condition_occurrence WHERE condition_start_date IS NOT NULL
        UNION ALL
        SELECT person_id, procedure_date AS event_date FROM procedure_occurrence WHERE procedure_date IS NOT NULL
        UNION ALL
        SELECT person_id, drug_exposure_start_date AS event_date FROM drug_exposure WHERE drug_exposure_start_date IS NOT NULL
        UNION ALL
        SELECT person_id, COALESCE(drug_exposure_end_date, drug_exposure_start_date) AS event_date FROM drug_exposure WHERE drug_exposure_start_date IS NOT NULL
        UNION ALL
        SELECT person_id, measurement_date AS event_date FROM measurement WHERE measurement_date IS NOT NULL%s
    ),
    envelopes AS (
        SELECT
            person_id,
            MIN(event_date) AS obs_start_date,
            MAX(event_date) AS obs_end_date
        FROM clinical_events
        WHERE event_date >= DATE '%s' AND event_date <= %s
        GROUP BY person_id
    )
    SELECT
        ROW_NUMBER() OVER (ORDER BY person_id) +
            (SELECT COALESCE(MAX(observation_period_id), 0) FROM observation_period) AS observation_period_id,
        person_id,
        obs_start_date AS observation_period_start_date,
        obs_end_date AS observation_period_end_date,
        32827 AS period_type_concept_id
    FROM envelopes
    %s;
  ", extra_events, lo, hi, if (isTRUE(use_enrollment)) "WHERE person_id NOT IN (SELECT person_id FROM _enrollment_spans)" else ""))
  if (is.null(cutoff)) {
    chk <- DBI::dbGetQuery(con, paste0("SELECT COUNT(*) AS total, COUNT(*) FILTER (WHERE observation_period_end_date = ", .today_sql(), ") AS at_build FROM observation_period"))
    if (chk$at_build > 0 && chk$at_build >= max(1, 0.01 * chk$total)) {
      warning(chk$at_build, " of ", chk$total, " observation periods end on the build date, which usually means source ",
              "events were filled with the extraction date. Pass data_cutoff = 'auto' (or an ISO date) to cap period ends ",
              "at the real data cutoff.", call. = FALSE)
    }
  }
  invisible(NULL)
}

#' Build enrolment spans from the PCORnet ENROLLMENT file
#'
#' Creates the temporary table `_enrollment_spans(person_id, start_date, end_date)`. Spans are clipped to
#' `[min_date, max_date]` (default: today), dropped when empty, and merged when they overlap or touch, so each row is
#' one continuous enrolment. Persons are matched on `person_source_value`.
#'
#' @param con Active DuckDB connection (mapping macros loaded, `person` populated).
#' @param source_dir Directory of PCORnet source files.
#' @param site_id,disambiguate_patids As in [etl_pcornet()].
#' @param min_date,max_date Clip bounds; see [build_observation_period()].
#' @param open_end Optional date given to spans with no end date instead of `max_date`; [etl_pcornet()] passes the data
#'   cutoff here under `data_cutoff = "auto"`, so an ongoing enrolment is not extended to the build date while recorded end
#'   dates are kept.
#' @return The number of merged spans (0, and no table, when the source has no ENROLLMENT file), invisibly.
#' @export
load_enrollment_spans <- function(con, source_dir, site_id = NULL, disambiguate_patids = FALSE,
                                  min_date = "1900-01-02", max_date = NULL, open_end = NULL) {
  path <- find_source_file(source_dir, "enrollment")
  if (is.null(path)) return(invisible(0L))
  as_iso <- function(x, nm) {
    d <- tryCatch(as.Date(x), error = function(e) NA)
    if (length(d) != 1L || is.na(d)) stop(sprintf("`%s` must be a date like '1900-01-02'.", nm), call. = FALSE)
    format(d, "%Y-%m-%d")
  }
  lo <- as_iso(min_date, "min_date")
  hi <- if (is.null(max_date)) .today_sql() else sprintf("DATE '%s'", as_iso(max_date, "max_date"))
  open_hi <- if (is.null(open_end)) hi else sprintf("DATE '%s'", as_iso(open_end, "open_end"))
  prepare_source_view(con, "_temp_enrollment", path, c("PATID", "ENR_START_DATE", "ENR_END_DATE"))
  patid_expr <- .patid_with_site(site_id, disambiguate_patids)
  DBI::dbExecute(con, "DROP TABLE IF EXISTS _enrollment_spans;")
  DBI::dbExecute(con, sprintf("
    CREATE TEMPORARY TABLE _enrollment_spans AS
    WITH raw AS (
        SELECT p.person_id,
               GREATEST(CAST(parse_omop_date(src.ENR_START_DATE) AS DATE), DATE '%s') AS s,
               LEAST(COALESCE(CAST(parse_omop_date(src.ENR_END_DATE) AS DATE), %s), %s) AS e
        FROM _temp_enrollment src
        JOIN person p ON p.person_source_value = %s
        WHERE parse_omop_date(src.ENR_START_DATE) IS NOT NULL
    ),
    valid AS (SELECT * FROM raw WHERE s <= e),
    marked AS (
        SELECT *, CASE WHEN s <= MAX(e) OVER (PARTITION BY person_id ORDER BY s, e
                                              ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) + INTERVAL 1 DAY
                       THEN 0 ELSE 1 END AS new_span
        FROM valid
    ),
    grouped AS (SELECT *, SUM(new_span) OVER (PARTITION BY person_id ORDER BY s, e) AS span_id FROM marked)
    SELECT person_id, MIN(s) AS start_date, MAX(e) AS end_date
    FROM grouped GROUP BY person_id, span_id;
  ", lo, open_hi, hi, patid_expr))
  n <- as.integer(DBI::dbGetQuery(con, "SELECT COUNT(*) AS n FROM _enrollment_spans")$n)
  cat(sprintf("  -> %d enrolment spans from %s\n", n, basename(path)))
  .audit_enrollment_rows(con, patid_expr, lo, hi, open_hi)
  invisible(n)
}

# ENROLLMENT rows that give no span, by reason, printed when any (running list item 29): the patient is not in person,
# the start date is missing or unparseable, or the span is empty after clipping. Mirror of Python _audit_enrollment_rows.
.audit_enrollment_rows <- function(con, patid_expr, lo, hi, open_hi) {
  known <- sprintf("EXISTS (SELECT 1 FROM person p WHERE p.person_source_value = %s)", patid_expr)
  r <- DBI::dbGetQuery(con, sprintf("
    SELECT COUNT(*) FILTER (WHERE NOT %s) AS unknown_patient,
           COUNT(*) FILTER (WHERE %s AND parse_omop_date(src.ENR_START_DATE) IS NULL) AS no_start_date,
           COUNT(*) FILTER (WHERE %s AND parse_omop_date(src.ENR_START_DATE) IS NOT NULL
                              AND GREATEST(CAST(parse_omop_date(src.ENR_START_DATE) AS DATE), DATE '%s')
                                  > LEAST(COALESCE(CAST(parse_omop_date(src.ENR_END_DATE) AS DATE), %s), %s)) AS empty_after_clipping
    FROM _temp_enrollment src", known, known, known, lo, open_hi, hi))
  out <- lapply(as.list(r[1, ]), as.integer)
  nz <- out[unlist(out) > 0L]
  if (length(nz) > 0L) cat(sprintf("  -> [ENROLLMENT] rows left out: %s\n", paste(sprintf("%s=%d", names(nz), unlist(nz)), collapse = ", ")))
  invisible(out)
}

# OHDSI drug era (mirror of Python DRUG_ERA_INGREDIENT_SQL): ingredient via concept_ancestor, inclusive dates, a missing
# end date = start + days_supply - 1 (else the start date), overlapping exposures merged, 30-day persistence,
# gap_days = calendar days in the era that no exposure covers.
.DRUG_ERA_INGREDIENT_SQL <- "
    INSERT INTO drug_era (drug_era_id, person_id, drug_concept_id, drug_era_start_date, drug_era_end_date,
                          drug_exposure_count, gap_days)
    WITH src AS (
        SELECT de.person_id, ca.ancestor_concept_id AS drug_concept_id, de.drug_exposure_start_date AS s,
               COALESCE(de.drug_exposure_end_date,
                        CASE WHEN de.days_supply BETWEEN 1 AND 365 THEN de.drug_exposure_start_date + (CAST(de.days_supply AS INTEGER) - 1) END,
                        de.drug_exposure_start_date) AS e
        FROM drug_exposure de
        JOIN concept_ancestor ca ON ca.descendant_concept_id = de.drug_concept_id
        JOIN concept c ON c.concept_id = ca.ancestor_concept_id
         AND c.vocabulary_id IN ('RxNorm', 'RxNorm Extension') AND c.concept_class_id = 'Ingredient'
        WHERE de.drug_concept_id != 0 AND de.drug_exposure_start_date IS NOT NULL
    ),
    clean AS (SELECT person_id, drug_concept_id, s, GREATEST(e, s) AS e FROM src),
    sub_mark AS (
        SELECT *, CASE WHEN s <= MAX(e) OVER (PARTITION BY person_id, drug_concept_id ORDER BY s, e
                                              ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) THEN 0 ELSE 1 END AS new_sub
        FROM clean
    ),
    sub_grp AS (SELECT *, SUM(new_sub) OVER (PARTITION BY person_id, drug_concept_id ORDER BY s, e
                                            ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS sub_id FROM sub_mark),
    subs AS (SELECT person_id, drug_concept_id, MIN(s) AS s, MAX(e) AS e, COUNT(*) AS n
             FROM sub_grp GROUP BY person_id, drug_concept_id, sub_id),
    era_mark AS (
        SELECT *, CASE WHEN s <= MAX(e) OVER (PARTITION BY person_id, drug_concept_id ORDER BY s, e
                                              ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) + INTERVAL 30 DAY
                       THEN 0 ELSE 1 END AS new_era
        FROM subs
    ),
    era_grp AS (SELECT *, SUM(new_era) OVER (PARTITION BY person_id, drug_concept_id ORDER BY s, e
                                            ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS era_id FROM era_mark)
    SELECT ROW_NUMBER() OVER (ORDER BY person_id, drug_concept_id, MIN(s)) AS drug_era_id, person_id, drug_concept_id,
           MIN(s) AS drug_era_start_date, MAX(e) AS drug_era_end_date, CAST(SUM(n) AS INTEGER) AS drug_exposure_count,
           CAST(date_diff('day', MIN(s), MAX(e)) + 1 - SUM(date_diff('day', s, e) + 1) AS INTEGER) AS gap_days
    FROM era_grp
    GROUP BY person_id, drug_concept_id, era_id
"

#' Synthesize Drug Eras
#'
#' `by = "ingredient"` (default since 0.50.0) follows the OHDSI drug-era conventions: eras per RxNorm / RxNorm Extension
#' ingredient through `concept_ancestor`, inclusive dates, a missing end date = start + `days_supply` - 1 (else the start
#' date), overlapping exposures merged, the 30-day persistence window, and `gap_days` = the era's calendar days that no
#' exposure covers. Exposures whose concept has no ingredient
#' ancestor get no era, and the number is printed. `by = "legacy"` is the pre-0.50.0 rule: eras per `drug_concept_id`,
#' a missing end date = start date, `gap_days` NULL.
#' @param con Active DuckDB connection
#' @param by `"ingredient"` (default) or `"legacy"`.
#' @return The number of `drug_era` rows written. The table is emptied and rebuilt.
#' @export
build_drug_era <- function(con, by = c("ingredient", "legacy")) {
  by <- match.arg(by)
  DBI::dbExecute(con, "DELETE FROM drug_era;")
  if (identical(by, "ingredient")) {
    n <- run_insert(con, "DRUG_ERA (by ingredient)", .DRUG_ERA_INGREDIENT_SQL)
    no_ing <- DBI::dbGetQuery(con, "
      SELECT COUNT(*) AS n FROM drug_exposure de
      WHERE de.drug_concept_id != 0 AND de.drug_exposure_start_date IS NOT NULL AND NOT EXISTS (
          SELECT 1 FROM concept_ancestor ca JOIN concept c ON c.concept_id = ca.ancestor_concept_id
          WHERE ca.descendant_concept_id = de.drug_concept_id
            AND c.vocabulary_id IN ('RxNorm', 'RxNorm Extension') AND c.concept_class_id = 'Ingredient')")$n
    if (no_ing > 0) {
      cat(sprintf(paste0("  -> DRUG_ERA: %d mapped drug exposure(s) have no RxNorm ingredient in concept_ancestor and get ",
                         "no era (attach the vocabulary, or build_drug_era(con, by = 'legacy') for eras per drug concept)\n"),
                  as.integer(no_ing)))
    }
    return(invisible(n))
  }
  run_insert(con, "DRUG_ERA (legacy, by drug concept)", "
    INSERT INTO drug_era (
        drug_era_id,
        person_id,
        drug_concept_id,
        drug_era_start_date,
        drug_era_end_date,
        drug_exposure_count,
        gap_days
    )
    WITH exposures AS (
        SELECT
            person_id,
            drug_concept_id,
            drug_exposure_start_date AS start_date,
            COALESCE(drug_exposure_end_date, drug_exposure_start_date) AS end_date
        FROM drug_exposure
        WHERE drug_concept_id != 0 AND drug_exposure_start_date IS NOT NULL
    ),
    lagged AS (
        SELECT
            person_id,
            drug_concept_id,
            start_date,
            end_date,
            MAX(end_date) OVER (
                PARTITION BY person_id, drug_concept_id
                ORDER BY start_date, end_date
                ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
            ) AS prev_max_end_date
        FROM exposures
    ),
    era_starts AS (
        SELECT
            person_id,
            drug_concept_id,
            start_date,
            end_date,
            CASE
                WHEN prev_max_end_date IS NULL THEN 1
                WHEN start_date > prev_max_end_date + INTERVAL 30 DAY THEN 1
                ELSE 0
            END AS is_new_era
        FROM lagged
    ),
    era_groups AS (
        SELECT
            person_id,
            drug_concept_id,
            start_date,
            end_date,
            SUM(is_new_era) OVER (
                PARTITION BY person_id, drug_concept_id
                ORDER BY start_date, end_date
                ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
            ) AS era_group
        FROM era_starts
    )
    SELECT
        ROW_NUMBER() OVER (ORDER BY person_id, drug_concept_id, MIN(start_date)) AS drug_era_id,
        person_id,
        drug_concept_id,
        MIN(start_date) AS drug_era_start_date,
        MAX(end_date) AS drug_era_end_date,
        COUNT(*) AS drug_exposure_count,
        NULL AS gap_days
    FROM era_groups
    GROUP BY person_id, drug_concept_id, era_group;
  ")
}

#' Synthesize Condition Eras
#' @param con Active DuckDB connection
#' @return The number of `condition_era` rows written. The table is emptied and rebuilt.
#' @export
build_condition_era <- function(con) {
  DBI::dbExecute(con, "DELETE FROM condition_era;")
  run_insert(con, "CONDITION_ERA (synthesized)", "
    INSERT INTO condition_era (
        condition_era_id,
        person_id,
        condition_concept_id,
        condition_era_start_date,
        condition_era_end_date,
        condition_occurrence_count
    )
    WITH conditions AS (
        SELECT
            person_id,
            condition_concept_id,
            condition_start_date AS start_date,
            COALESCE(condition_end_date, condition_start_date) AS end_date
        FROM condition_occurrence
        WHERE condition_concept_id != 0 AND condition_start_date IS NOT NULL
    ),
    lagged AS (
        SELECT
            person_id,
            condition_concept_id,
            start_date,
            end_date,
            MAX(end_date) OVER (
                PARTITION BY person_id, condition_concept_id
                ORDER BY start_date, end_date
                ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
            ) AS prev_max_end_date
        FROM conditions
    ),
    era_starts AS (
        SELECT
            person_id,
            condition_concept_id,
            start_date,
            end_date,
            CASE
                WHEN prev_max_end_date IS NULL THEN 1
                WHEN start_date > prev_max_end_date + INTERVAL 30 DAY THEN 1
                ELSE 0
            END AS is_new_era
        FROM lagged
    ),
    era_groups AS (
        SELECT
            person_id,
            condition_concept_id,
            start_date,
            end_date,
            SUM(is_new_era) OVER (
                PARTITION BY person_id, condition_concept_id
                ORDER BY start_date, end_date
                ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
            ) AS era_group
        FROM era_starts
    )
    SELECT
        ROW_NUMBER() OVER (ORDER BY person_id, condition_concept_id, MIN(start_date)) AS condition_era_id,
        person_id,
        condition_concept_id,
        MIN(start_date) AS condition_era_start_date,
        MAX(end_date) AS condition_era_end_date,
        COUNT(*) AS condition_occurrence_count
    FROM era_groups
    GROUP BY person_id, condition_concept_id, era_group;
  ")
}

#' Populate CDM_SOURCE metadata table
#'
#' @param con Active DuckDB connection
#' @param cdm_source_name Optional CDM source name
#' @param cdm_holder Optional CDM data holder
#' @param site_id Optional numeric site identifier
#' @param site_anon Optional publication pseudonym (e.g. "Site A")
#' @param site_name Optional institutional name
#' @param cdm_etl_reference Where the ETL code is documented; defaults to this package's URL. A site whose database was
#'   built by its own code (a fork, a private builder) should name that code or its documentation instead.
#' @param source_documentation_reference Where the source data are documented; defaults to this package's URL.
#' @return The number of `cdm_source` rows written (1). Any earlier row is replaced.
#' @export
load_cdm_source <- function(con, cdm_source_name = NULL, cdm_holder = NULL, site_id = NULL, site_anon = NULL, site_name = NULL,
                            cdm_etl_reference = "https://github.com/jkylearmstrong/omop-duck-db",
                            source_documentation_reference = "https://github.com/jkylearmstrong/omop-duck-db") {
  DBI::dbExecute(con, "DELETE FROM cdm_source;")
  if (is.null(cdm_source_name)) {
    if (!is.null(site_anon)) {
      cdm_source_name <- site_anon
    } else if (!is.null(site_name)) {
      cdm_source_name <- site_name
    } else {
      cdm_source_name <- "PCORnet -> DuckDB OMOP CDM"
    }
  }

  cdm_source_abbreviation <- if (!is.null(site_anon)) site_anon else "PCORNET"

  if (is.null(cdm_holder)) {
    cdm_holder <- if (!is.null(site_name)) site_name else if (!is.null(site_anon)) site_anon else "omop-duck-db"
  }

  src_name_esc <- gsub("'", "''", as.character(cdm_source_name))
  src_abbr_esc <- gsub("'", "''", as.character(cdm_source_abbreviation))
  holder_esc <- gsub("'", "''", as.character(cdm_holder))
  etl_ref_esc <- gsub("'", "''", as.character(cdm_etl_reference))
  doc_ref_esc <- gsub("'", "''", as.character(source_documentation_reference))
  today_str <- .today_iso()

  run_insert(con, "CDM_SOURCE", sprintf("
    INSERT INTO cdm_source
    SELECT
        '%s' AS cdm_source_name,
        '%s' AS cdm_source_abbreviation,
        '%s' AS cdm_holder,
        'PCORnet extract mapped to OMOP CDM v5.4 in DuckDB' AS source_description,
        '%s' AS source_documentation_reference,
        '%s' AS cdm_etl_reference,
        DATE '%s' AS source_release_date,
        DATE '%s' AS cdm_release_date,
        'v5.4' AS cdm_version,
        756265 AS cdm_version_concept_id,
        COALESCE((SELECT vocabulary_version FROM vocabulary WHERE vocabulary_id = 'None' LIMIT 1), 'Unknown') AS vocabulary_version;
  ", src_name_esc, src_abbr_esc, holder_esc, doc_ref_esc, etl_ref_esc, today_str, today_str))
}

.load_cdm_source <- load_cdm_source

