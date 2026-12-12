#' Delta Lake and Apache Iceberg Lakehouse Connector for OMOP DuckDB
#'
#' @description
#' Connects to a Delta Lake or Apache Iceberg OMOP repository and dynamically
#' registers tables as views (`v_person`, `v_condition_occurrence`, etc.).
#'
#' @param lake_uri Root URI or filesystem path to the lakehouse storage directory.
#' @param format Lakehouse table format: `"delta"`, `"iceberg"`, or `"parquet"`. The DuckDB `delta` / `iceberg` extension is
#'   installed and loaded only when a table directory is a Delta (`_delta_log`) or Iceberg (`metadata`) table or the URI is remote;
#'   a plain parquet directory is read with `read_parquet()` whatever `format` says. Install the extension beforehand
#'   (`INSTALL delta`) on machines without internet access: a failed install or load can crash the R session.
#' @param s3_options Optional named list of S3 configuration options (endpoint, access keys, region).
#' @param tables Optional character vector of CDM tables to register.
#' @param output_con Optional existing DBI connection (creates new in-memory connection if `NULL`).
#' @param create_bare_aliases Logical indicating whether to create views without the `v_` prefix (default `TRUE`).
#'
#' @return Active DBI connection with registered views. A table named in `tables` that has no data is an error; of the default tables, the
#'   absent ones are named in one warning. A Delta or Iceberg table is read only through its DuckDB extension and never as plain parquet
#'   files, which would bring back deleted rows.
#' @export
omop_connect_lakehouse <- function(lake_uri,
                                   format = c("delta", "iceberg", "parquet"),
                                   s3_options = NULL,
                                   tables = NULL,
                                   output_con = NULL,
                                   create_bare_aliases = TRUE) {
  format <- match.arg(format)
  con <- if (!is.null(output_con)) output_con else DBI::dbConnect(duckdb::duckdb(), dbdir = ":memory:")
  done <- FALSE
  on.exit(if (!done && is.null(output_con)) DBI::dbDisconnect(con, shutdown = TRUE), add = TRUE)
  uri_str <- gsub("\\\\", "/", gsub("[/\\\\]+$", "", as.character(lake_uri)))

  default_tables <- c(
    "person", "observation_period", "visit_occurrence", "condition_occurrence",
    "procedure_occurrence", "drug_exposure", "measurement", "observation",
    "death", "care_site", "provider", "location", "cdm_source", "condition_era", "drug_era"
  )
  target_tables <- if (!is.null(tables)) tables else default_tables

  is_remote <- grepl("^(s3|s3a|http|https|azure|abfs|gcs)://", uri_str)
  if (is_remote) .lake_load_extension(con, "httpfs")
  if (length(s3_options) > 0) .lake_configure_s3(con, s3_options)

  # The delta / iceberg extension is loaded only for tables that are one (a `_delta_log` or `metadata` directory, or a remote
  # URI that cannot be inspected). A failed INSTALL / LOAD leaves the DuckDB R connection in a state that segfaults intermittently
  # on disconnect or garbage collection (reproduced on Windows with duckdb 2.0.0), so a plain parquet directory must never try.
  marker <- c(delta = "_delta_log", iceberg = "metadata")[format]
  is_lake_table <- function(tbl) !is.na(marker) && (is_remote || dir.exists(file.path(uri_str, tbl, marker)))
  if (any(vapply(target_tables, is_lake_table, logical(1)))) {
    # reading the parquet files instead would also return the rows and files the table has since deleted or replaced
    tryCatch(.lake_load_extension(con, format), error = function(e) {
      stop(sprintf("The DuckDB '%s' extension could not be loaded, so the %s tables in %s cannot be read. Run INSTALL %s once on a connection with internet access. (%s)",
                   format, format, uri_str, format, conditionMessage(e)), call. = FALSE)
    })
  }

  missing <- character()
  for (tbl in target_tables) {
    table_path <- sprintf("%s/%s", uri_str, tbl)
    scan_expr <- if (is_lake_table(tbl)) {
      sprintf("%s_scan('%s')", format, table_path)
    } else if (is_remote || length(list.files(table_path, pattern = "\\.parquet$", recursive = TRUE)) > 0) {
      sprintf("read_parquet('%s/**/*.parquet')", table_path)
    } else if (file.exists(paste0(table_path, ".parquet"))) {
      sprintf("read_parquet('%s.parquet')", table_path)
    } else {
      missing <- c(missing, tbl)
      next
    }
    failure <- tryCatch({
      DBI::dbExecute(con, sprintf("CREATE OR REPLACE VIEW v_%s AS SELECT * FROM %s;", tbl, scan_expr))
      NULL
    }, error = conditionMessage)
    if (!is.null(failure)) {
      if (!is.null(tables) || !is_remote) stop(sprintf("Cannot read %s table '%s' in %s: %s", format, tbl, uri_str, failure), call. = FALSE)
      missing <- c(missing, tbl)  # a remote store cannot be listed, so a default table that cannot be read may just not be there
      next
    }
    if (create_bare_aliases) DBI::dbExecute(con, sprintf("CREATE OR REPLACE VIEW %s AS SELECT * FROM v_%s;", tbl, tbl))
  }
  if (length(missing) == length(target_tables) || (length(missing) > 0 && !is.null(tables))) {
    stop(sprintf("No readable data for %s in %s", paste(missing, collapse = ", "), uri_str), call. = FALSE)
  }
  if (length(missing) > 0) {
    warning(sprintf("The lakehouse %s has no readable data for %s: no view is made for them", uri_str, paste(missing, collapse = ", ")), call. = FALSE)
  }
  done <- TRUE
  con
}

# Installs the extension when possible; offline, one installed beforehand is enough.
.lake_load_extension <- function(con, name) {
  tryCatch(DBI::dbExecute(con, sprintf("INSTALL %s; LOAD %s;", name, name)),
           error = function(e) DBI::dbExecute(con, sprintf("LOAD %s;", name)))
  invisible(TRUE)
}

.lake_configure_s3 <- function(con, s3_options) {
  known <- c("endpoint", "access_key_id", "secret_access_key", "region", "session_token", "use_ssl", "url_style")
  for (opt in names(s3_options)) {
    key <- sub("^s3_", "", tolower(opt))
    if (!key %in% known) stop(sprintf("Unknown S3 option '%s'; known: %s", opt, paste(known, collapse = ", ")), call. = FALSE)
    val <- s3_options[[opt]]
    val <- if (is.logical(val)) tolower(as.character(val)) else sprintf("'%s'", gsub("'", "''", val, fixed = TRUE))
    ok <- tryCatch({ DBI::dbExecute(con, sprintf("SET s3_%s = %s;", key, val)); TRUE }, error = function(e) FALSE)
    # the DuckDB message can repeat the value, which may be a secret
    if (!ok) stop(sprintf("DuckDB did not accept the S3 option '%s'", opt), call. = FALSE)
  }
}
