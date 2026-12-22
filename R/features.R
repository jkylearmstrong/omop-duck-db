#' Extract Machine Learning Feature Matrix from OMOP CDM
#'
#' Builds vectorized patient feature matrices anchored to cohort index date T0 (`cohort_start_date`).
#' Computes baseline demographics and prior observation lookback window event counts (e.g. 30d, 180d, 365d),
#' directly connecting OMOP DuckDB cohorts to predictive modeling workflows.
#'
#' @param con Active DuckDB DBI connection.
#' @param cohort_id Integer cohort definition ID defining the target population.
#' @param outcome_cohort_id Optional integer cohort definition ID defining binary outcome Y.
#' @param lookback_days Integer vector of days for prior observation windows (default `c(30, 180, 365)`).
#' @param include_demographics Logical. Include age at index, gender, race, ethnicity, and index year.
#' @param include_conditions Logical. Include condition occurrence counts across lookback windows.
#' @param include_drugs Logical. Include drug exposure counts across lookback windows.
#' @param include_procedures Logical. Include procedure occurrence counts across lookback windows.
#' @param offset_anchor Milestone date to anchor lookback windows ('visit_start_date' | 'visit_end_date' | 'index_date').
#' @param anchor Alias for offset_anchor ('start' | 'end' | 'index').
#' @param stream_to_parquet Optional file path to stream feature matrix directly to Parquet out-of-core.
#' @param partition_by Optional column(s) to partition streamed Parquet files by (e.g. 'site').
#' @param cohort_table Table name containing cohort entries (default 'cohort').
#' @param measurement_concept_ids Specific measurement concept IDs to extract aggregated features for.
#' @param lookahead_days Days after anchor date to include in measurement extraction (default 0).
#' @param include_measurements Logical. Include measurement counts across lookback windows.
#' @param format Output format: `"df"` (data.frame), `"arrow"`, or `"sparse"`.
#' @param index_key `"person_id"` (default; one row per cohort row, keyed by patient) or `"visit_occurrence_id"`
#'   (rows keyed by stay: the cohort table, e.g. an all-stays `define_study_cohort(one_per_patient = FALSE)` result
#'   saved with `table_name`, must hold a `visit_occurrence_id` column, which is returned and kept distinct, so several
#'   stays of one patient never collapse or fan out).
#' @param ... Additional arguments.
#' @return A `data.frame`, Arrow Table, or sparse covariate data.frame.
#' @examples
#' source(system.file("examples", "small_cdm.R", package = "omopduckdb"))   # small_cdm(): a synthetic database
#' db <- small_cdm()
#' con <- DBI::dbConnect(duckdb::duckdb(), dbdir = db)
#' cohort <- define_study_cohort(con, target_outcome = "all_cause_readmission_30d", table_name = "study_cohort")
#' # Counts of earlier records per look-back window; define_study_cohort() wrote cohort 1
#' features <- extract_patient_features(con, cohort_id = 1, lookback_days = c(30, 365))
#' head(features[, c("person_id", "age_at_index", "condition_count_365d", "drug_count_365d")])
#' DBI::dbDisconnect(con, shutdown = TRUE)
#' unlink(db)
#' @export
extract_patient_features <- function(con,
                                     cohort_id = NULL,
                                     outcome_cohort_id = NULL,
                                     lookback_days = c(30, 180, 365),
                                     include_demographics = TRUE,
                                     include_conditions = TRUE,
                                     include_drugs = TRUE,
                                     include_procedures = TRUE,
                                     include_measurements = TRUE,
                                     format = "df",
                                     offset_anchor = c("visit_start_date", "visit_end_date", "index_date"),
                                     anchor = NULL,
                                     stream_to_parquet = NULL,
                                     partition_by = NULL,
                                     cohort_table = "cohort",
                                     measurement_concept_ids = NULL,
                                     lookahead_days = 0,
                                     index_key = "person_id",
                                     ...) {
  check_observation_period_ends(con)
  fmt <- tolower(trimws(format))
  windows <- sort(as.integer(lookback_days))
  maxw <- max(windows)   # widest window goes into each join so a stay only meets events inside its own window

  cols <- tolower(DBI::dbGetQuery(con, sprintf("DESCRIBE SELECT * FROM %s", cohort_table))$column_name)
  pcol <- if ("person_id" %in% cols) "person_id" else "subject_id"
  scol <- if ("cohort_start_date" %in% cols) "cohort_start_date" else if ("visit_start_date" %in% cols) "visit_start_date" else "index_date"
  ecol <- if ("cohort_end_date" %in% cols) "cohort_end_date" else if ("visit_end_date" %in% cols) "visit_end_date" else scol
  key <- tolower(trimws(as.character(index_key)[1]))
  if (!key %in% c("person_id", "visit_occurrence_id")) {
    stop("index_key must be 'person_id' or 'visit_occurrence_id'; got '", index_key, "'.", call. = FALSE)
  }
  by_stay <- identical(key, "visit_occurrence_id")
  if (by_stay && !"visit_occurrence_id" %in% cols) {
    stop("index_key = 'visit_occurrence_id' needs a visit_occurrence_id column in '", cohort_table,
         "' (persist an all-stays cohort with define_study_cohort(..., table_name = ...)).", call. = FALSE)
  }

  oa <- tolower(if (!is.null(anchor)) anchor else if (!is.null(offset_anchor) && length(offset_anchor) == 1) offset_anchor else "visit_start_date")
  use_end <- oa %in% c("visit_end_date", "end", "discharge", "cohort_end_date")
  anchor_col <- if (use_end) ecol else scol

  existing_tables <- tolower(DBI::dbGetQuery(con, "SHOW TABLES")$name)
  has_person <- "person" %in% existing_tables
  do_demo <- isTRUE(include_demographics) && has_person

  select_items <- c(sprintf("c.%s AS subject_id", pcol), sprintf("c.%s AS person_id", pcol), sprintf("c.%s AS cohort_start_date", scol), sprintf("c.%s AS cohort_end_date", ecol))
  if (by_stay) select_items <- c(select_items, "c.visit_occurrence_id")
  if ("site" %in% cols) {
    select_items <- c(select_items, "c.site")
  }

  if (!is.null(outcome_cohort_id)) {
    select_items <- c(select_items, "COALESCE(oc.outcome_flag, 0) AS y")
    outcome_join <- sprintf("
      LEFT JOIN (
          SELECT DISTINCT %s AS subject_id, 1 AS outcome_flag
          FROM %s
          WHERE cohort_definition_id = %d
      ) oc ON c.%s = oc.subject_id
    ", pcol, cohort_table, as.integer(outcome_cohort_id), pcol)
  } else {
    outcome_join <- ""
  }

  if (do_demo) {
    select_items <- c(select_items,
      sprintf("date_sub('year', make_date(p.year_of_birth, COALESCE(p.month_of_birth, 1), COALESCE(p.day_of_birth, 1)), c.%s) AS age_at_index", anchor_col),
      "p.gender_concept_id",
      "p.race_concept_id",
      "p.ethnicity_concept_id",
      sprintf("YEAR(c.%s) AS index_year", anchor_col)
    )
    demo_join <- sprintf("LEFT JOIN person p ON c.%s = p.person_id", pcol)
  } else {
    demo_join <- ""
  }

  # Each clinical table is aggregated on its own per cohort row and the aggregates are joined back, so the events of
  # one table never multiply with those of another (a stay with many conditions and many drugs used to produce their
  # product before COUNT(DISTINCT)). The widest window goes into each aggregate's join.
  lookback_joins <- character(0)
  gkeys <- c(pcol, scol, ecol, if (by_stay) "visit_occurrence_id", if ("site" %in% cols) "site")
  base_where <- if (!is.null(cohort_id) && "cohort_definition_id" %in% cols) sprintf("WHERE c.cohort_definition_id = %d", as.integer(cohort_id)) else ""
  key_sql <- paste(sprintf("c.%s", gkeys), collapse = ", ")
  add_aggregate <- function(alias, table, tbl, on_cond, inner, is_count) {
    agg_sql <- paste(sprintf("%s AS %s", inner, names(inner)), collapse = ", ")
    lookback_joins <<- c(lookback_joins, sprintf(
      "LEFT JOIN (SELECT %s, %s FROM base c JOIN %s %s ON %s %s GROUP BY %s) %s ON %s",
      key_sql, agg_sql, table, tbl, on_cond, base_where, key_sql, alias,
      paste(sprintf("%s.%s IS NOT DISTINCT FROM c.%s", alias, gkeys, gkeys), collapse = " AND ")))
    sprintf(if (is_count) "COALESCE(%s.%s, 0) AS %s" else "%s.%s AS %s", alias, names(inner), names(inner))
  }
  count_windows <- function(alias, table, tbl, date_col, id_col, label) {
    inner <- sprintf("COUNT(DISTINCT CASE WHEN %s.%s BETWEEN c.%s - %d AND c.%s - 1 THEN %s.%s END)",
                     tbl, date_col, anchor_col, windows, anchor_col, tbl, id_col)
    names(inner) <- sprintf("%s_count_%dd", label, windows)
    on <- sprintf("c.%s = %s.person_id AND %s.%s BETWEEN c.%s - %d AND c.%s - 1", pcol, tbl, tbl, date_col, anchor_col, maxw, anchor_col)
    select_items <<- c(select_items, add_aggregate(alias, table, tbl, on, inner, TRUE))
  }

  if (isTRUE(include_conditions) && "condition_occurrence" %in% existing_tables) {
    count_windows("a_cond", "condition_occurrence", "co", "condition_start_date", "condition_occurrence_id", "condition")
  }
  if (isTRUE(include_drugs) && "drug_exposure" %in% existing_tables) {
    count_windows("a_drug", "drug_exposure", "de", "drug_exposure_start_date", "drug_exposure_id", "drug")
  }
  if (isTRUE(include_procedures) && "procedure_occurrence" %in% existing_tables) {
    count_windows("a_proc", "procedure_occurrence", "po", "procedure_date", "procedure_occurrence_id", "procedure")
  }
  if ("measurement" %in% existing_tables) {
    if (!is.null(measurement_concept_ids) && length(measurement_concept_ids) > 0) {
      inner <- character(0); out_names <- character(0)
      for (cid in measurement_concept_ids) {
        for (w in windows) {
          nm <- sprintf("mm_%d_%d", as.integer(cid), w)
          inner[nm] <- sprintf(
            "AVG(CASE WHEN m.measurement_concept_id = %d AND m.measurement_date BETWEEN c.%s - %d AND c.%s + %d THEN m.value_as_number END)",
            as.integer(cid), anchor_col, w, anchor_col, as.integer(lookahead_days))
          out_names[nm] <- sprintf("mean_measurement_%d", as.integer(cid))
        }
      }
      on <- sprintf("c.%s = m.person_id AND m.measurement_date BETWEEN c.%s - %d AND c.%s + %d", pcol, anchor_col, maxw, anchor_col, as.integer(lookahead_days))
      items <- add_aggregate("a_meas", "measurement", "m", on, inner, FALSE)
      select_items <- c(select_items, mapply(function(it, nm) sub(" AS .*$", paste0(" AS ", out_names[[nm]]), it), items, names(inner), USE.NAMES = FALSE))
    } else if (isTRUE(include_measurements)) {
      count_windows("a_meas", "measurement", "m", "measurement_date", "measurement_id", "measurement")
    }
  }

  select_clause <- paste(select_items, collapse = ",\n        ")
  all_joins <- paste(c(demo_join, outcome_join, lookback_joins)[nchar(c(demo_join, outcome_join, lookback_joins)) > 0], collapse = "\n    ")

  where_clause <- base_where

  # TIMESTAMP date columns (for example from a data.frame POSIXct column) are cast to DATE so the date arithmetic binds
  date_cols <- unique(c(scol, ecol))
  cohort_src <- sprintf("(SELECT * REPLACE (%s) FROM %s)",
                        paste(sprintf("CAST(%s AS DATE) AS %s", date_cols, date_cols), collapse = ", "), cohort_table)

  dense_sql <- sprintf("
    WITH base AS %s
    SELECT DISTINCT
        %s
    FROM base c
    %s
    %s
    ORDER BY c.%s, c.%s%s;
  ", cohort_src, select_clause, all_joins, where_clause, pcol, scol,
  if (by_stay) ", c.visit_occurrence_id" else "")

  if (!is.null(stream_to_parquet) && nzchar(stream_to_parquet)) {
    p_clause <- ""
    if (!is.null(partition_by) && length(partition_by) > 0) {
      p_clause <- sprintf(", PARTITION_BY (%s)", paste(partition_by, collapse = ", "))
    }
    clean_sql <- trimws(dense_sql)
    clean_sql <- sub(";*$", "", clean_sql)
    DBI::dbExecute(con, sprintf("COPY (%s) TO '%s' (FORMAT PARQUET%s)", clean_sql, stream_to_parquet, p_clause))
    if (fmt %in% c("arrow_dataset", "dataset") && requireNamespace("arrow", quietly = TRUE)) {
      return(arrow::open_dataset(stream_to_parquet))
    }
    return(stream_to_parquet)
  }

  df_dense <- DBI::dbGetQuery(con, dense_sql)

  if (fmt == "sparse") {
    feature_cols <- setdiff(names(df_dense), c("person_id", "subject_id", "visit_occurrence_id", "cohort_start_date", "cohort_end_date", "y", "site"))
    sparse_rows <- list()
    for (row_idx in seq_len(nrow(df_dense))) {
      sub_id <- df_dense[[names(df_dense)[1]]][row_idx]
      for (col_idx in seq_along(feature_cols)) {
        col_name <- feature_cols[col_idx]
        val <- df_dense[[col_name]][row_idx]
        if (!is.na(val) && val != 0) {
          sparse_rows[[length(sparse_rows) + 1]] <- list(
            row_id = as.integer(row_idx),
            subject_id = sub_id,
            covariate_id = as.integer(100 + col_idx),
            covariate_name = col_name,
            covariate_value = as.numeric(val)
          )
        }
      }
    }
    if (length(sparse_rows) == 0) {
      return(data.frame(row_id = integer(0), subject_id = integer(0), covariate_id = integer(0), covariate_name = character(0), covariate_value = numeric(0)))
    }
    return(do.call(rbind, lapply(sparse_rows, as.data.frame, stringsAsFactors = FALSE)))
  }

  if (fmt == "arrow" && requireNamespace("arrow", quietly = TRUE)) {
    return(arrow::as_arrow_table(df_dense))
  }

  df_dense
}

#' @rdname extract_patient_features
#' @export
extract_features <- extract_patient_features


#' Extract Temporal Baseline and Prior Utilization Features
#'
#' Extracts baseline historical utilization (lookback encounter counts by category,
#' recency, prior 30-day readmissions), stay characteristics (index LOS, discharge destination),
#' and demographics directly in DuckDB SQL.
#'
#' @param con Active DuckDB DBI connection.
#' @param cohort_table Character string of cohort table or view (default "cohort").
#' @param cohort_id Optional integer cohort definition ID filter.
#' @param lookback_days Integer lookback window in days prior to admission (default 365).
#' @param encounter_categories Named list of integer vectors mapping category names to visit concept IDs.
#' @param include_demographics Logical. Include age, age group, sex, race, ethnicity (default TRUE).
#' @param include_stay_characteristics Logical. Include index LOS and discharge category (default TRUE).
#' @param format Output format: "df" (data.frame) or "arrow".
#' @return A `data.frame` or Arrow Table.
#' @export
extract_temporal_features <- function(con,
                                      cohort_table = "cohort",
                                      cohort_id = NULL,
                                      lookback_days = 365,
                                      encounter_categories = NULL,
                                      include_demographics = TRUE,
                                      include_stay_characteristics = TRUE,
                                      format = "df") {
  fmt <- tolower(trimws(format))
  filter_cohort <- if (!is.null(cohort_id)) sprintf("WHERE c.cohort_definition_id = %d", as.integer(cohort_id)) else ""

  cols_info <- DBI::dbGetQuery(con, sprintf("DESCRIBE SELECT * FROM %s LIMIT 0", cohort_table))
  actual_cols <- stats::setNames(cols_info$column_name, toupper(cols_info$column_name))

  has_outcome <- "OUTCOME_FLAG" %in% names(actual_cols) || "Y" %in% names(actual_cols)
  outcome_col <- if ("OUTCOME_FLAG" %in% names(actual_cols)) actual_cols[["OUTCOME_FLAG"]] else if ("Y" %in% names(actual_cols)) actual_cols[["Y"]] else ""

  has_visit_id <- "VISIT_OCCURRENCE_ID" %in% names(actual_cols)
  visit_id_col <- if (has_visit_id) actual_cols[["VISIT_OCCURRENCE_ID"]] else ""

  if (has_visit_id) {
    visit_join <- sprintf('LEFT JOIN visit_occurrence v ON c."%s" = v.visit_occurrence_id', visit_id_col)
    visit_id_select <- sprintf('c."%s" AS visit_occurrence_id,', visit_id_col)
  } else {
    visit_join <- "LEFT JOIN visit_occurrence v ON c.subject_id = v.person_id AND c.cohort_start_date = v.visit_start_date"
    visit_id_select <- "v.visit_occurrence_id,"
  }

  stay_select <- if (isTRUE(include_stay_characteristics)) {
    "
      date_diff('day', c.cohort_start_date, c.cohort_end_date) AS index_los,
      v.discharged_to_concept_id,
      CASE 
          WHEN COALESCE(v.discharged_to_concept_id, 0) IN (8536, 4132319) THEN 'Home'
          WHEN COALESCE(v.discharged_to_concept_id, 0) IN (581476) THEN 'Home Health'
          WHEN COALESCE(v.discharged_to_concept_id, 0) IN (38004284, 8676, 8863, 8920, 38004285, 32228) THEN 'SNF/Rehab'
          WHEN COALESCE(v.discharged_to_concept_id, 0) = 32216 THEN 'AMA'
          WHEN COALESCE(v.discharged_to_concept_id, 0) = 4216643 THEN 'Expired'
          ELSE 'Other'
      END AS discharge_category,
    "
  } else {
    ""
  }

  demo_select <- if (isTRUE(include_demographics)) {
    "
      date_sub('year', make_date(p.year_of_birth, COALESCE(p.month_of_birth, 1), COALESCE(p.day_of_birth, 1)), c.cohort_start_date) AS age_at_admission,
      CASE 
          WHEN date_sub('year', make_date(p.year_of_birth, COALESCE(p.month_of_birth, 1), COALESCE(p.day_of_birth, 1)), c.cohort_start_date) < 18 THEN '<18'
          WHEN date_sub('year', make_date(p.year_of_birth, COALESCE(p.month_of_birth, 1), COALESCE(p.day_of_birth, 1)), c.cohort_start_date) BETWEEN 18 AND 44 THEN '18-44'
          WHEN date_sub('year', make_date(p.year_of_birth, COALESCE(p.month_of_birth, 1), COALESCE(p.day_of_birth, 1)), c.cohort_start_date) BETWEEN 45 AND 64 THEN '45-64'
          WHEN date_sub('year', make_date(p.year_of_birth, COALESCE(p.month_of_birth, 1), COALESCE(p.day_of_birth, 1)), c.cohort_start_date) BETWEEN 65 AND 74 THEN '65-74'
          ELSE '75+'
      END AS age_group,
      p.gender_concept_id,
      CASE WHEN p.gender_concept_id = 8532 THEN 'Female' WHEN p.gender_concept_id = 8507 THEN 'Male' ELSE 'Other' END AS gender_name,
      p.race_concept_id,
      CASE WHEN p.race_concept_id = 8527 THEN 'White' WHEN p.race_concept_id = 8516 THEN 'Black' ELSE 'Other' END AS race_name,
      p.ethnicity_concept_id,
      CASE WHEN p.ethnicity_concept_id = 38003563 THEN 'Hispanic' WHEN p.ethnicity_concept_id = 38003564 THEN 'Non-Hispanic' ELSE 'Other' END AS ethnicity_name,
    "
  } else {
    ""
  }
  demo_join <- if (isTRUE(include_demographics)) "LEFT JOIN person p ON c.subject_id = p.person_id" else ""

  if (is.null(encounter_categories)) {
    enc_selects <- "
      COUNT(DISTINCT CASE WHEN pv.visit_concept_id IN (9201) THEN pv.visit_occurrence_id END) AS prior_ip_count,
      COUNT(DISTINCT CASE WHEN pv.visit_concept_id IN (9203) THEN pv.visit_occurrence_id END) AS prior_ed_count,
      COUNT(DISTINCT CASE WHEN pv.visit_concept_id IN (9201, 9203) THEN pv.visit_occurrence_id END) AS prior_ip_ed_obs_count,
      COUNT(DISTINCT CASE WHEN pv.visit_concept_id IN (9202) THEN pv.visit_occurrence_id END) AS prior_op_count,
      COUNT(DISTINCT pv.visit_occurrence_id) AS prior_visit_count,
    "
  } else {
    parts <- character(0)
    for (nm in names(encounter_categories)) {
      ids_str <- paste(as.integer(encounter_categories[[nm]]), collapse = ", ")
      parts <- c(parts, sprintf("COUNT(DISTINCT CASE WHEN pv.visit_concept_id IN (%s) THEN pv.visit_occurrence_id END) AS prior_%s_count", ids_str, nm))
    }
    parts <- c(parts, "COUNT(DISTINCT pv.visit_occurrence_id) AS prior_visit_count")
    enc_selects <- paste(paste(parts, collapse = ",\n      "), ",\n")
  }

  outcome_select <- if (has_outcome) sprintf('c."%s" AS outcome_flag,', outcome_col) else ""

  sql <- sprintf("
    SELECT 
        c.subject_id,
        c.cohort_start_date,
        c.cohort_end_date,
        %s
        %s
        %s
        %s
        %s
        MIN(date_diff('day', pv.visit_start_date, c.cohort_start_date)) AS days_since_prior_encounter,
        MIN(CASE WHEN pv.visit_concept_id IN (9201, 9203) THEN date_diff('day', pv.visit_start_date, c.cohort_start_date) END) AS days_since_prior_ip_ed,
        COUNT(DISTINCT CASE 
            WHEN pv.visit_concept_id = 9201 
             AND EXISTS (
                 SELECT 1 FROM visit_occurrence prev_ip
                 WHERE prev_ip.person_id = c.subject_id
                   AND prev_ip.visit_occurrence_id != pv.visit_occurrence_id
                   AND prev_ip.visit_concept_id = 9201
                   AND pv.visit_start_date > prev_ip.visit_end_date
                   AND pv.visit_start_date <= prev_ip.visit_end_date + 30
             )
            THEN pv.visit_occurrence_id END) AS prior_readmissions_30d
    FROM %s c
    %s
    %s
    LEFT JOIN visit_occurrence pv 
      ON c.subject_id = pv.person_id 
     AND pv.visit_start_date >= (c.cohort_start_date - %d)
     AND pv.visit_start_date < c.cohort_start_date
    %s
    GROUP BY 
        c.subject_id, c.cohort_start_date, c.cohort_end_date
        %s
        %s
        %s
        %s
    ORDER BY c.subject_id, c.cohort_start_date;
  ", visit_id_select, outcome_select, stay_select, demo_select, enc_selects,
     cohort_table, visit_join, demo_join, as.integer(lookback_days), filter_cohort,
     if (has_visit_id) sprintf(', c."%s"', visit_id_col) else ", v.visit_occurrence_id",
     if (has_outcome) sprintf(', c."%s"', outcome_col) else "",
     if (isTRUE(include_stay_characteristics)) ", v.discharged_to_concept_id" else "",
     if (isTRUE(include_demographics)) ", p.year_of_birth, p.month_of_birth, p.day_of_birth, p.gender_concept_id, p.race_concept_id, p.ethnicity_concept_id" else "")

  df_res <- DBI::dbGetQuery(con, sql)
  if (fmt == "arrow" && requireNamespace("arrow", quietly = TRUE)) {
    return(arrow::as_arrow_table(df_res))
  }
  df_res
}

#' Aggregate Concept Sets via Athena Ancestor Traversal
#'
#' Maps high-level concept sets to standard descendants and aggregates across cohort observation windows.
#'
#' @param con Active DuckDB DBI connection.
#' @param cohort_table Cohort table or view name (default "cohort").
#' @param cohort_id Optional integer cohort definition ID filter.
#' @param concept_sets Named list of integer vectors of ancestor concept IDs. If NULL and domain="drug",
#'                     defaults to the 8 core chronic medication classes.
#' @param domain Character string: "drug", "condition", "procedure", or "measurement".
#' @param lookback_days Integer lookback window in days (default 365).
#' @param window Window strategy: "lookback", "stay", or "all".
#' @param as_flag Logical. If TRUE, returns 0/1 binary indicator; if FALSE, returns event counts.
#' @param format Output format: "df" or "arrow".
#' @return A `data.frame` or Arrow Table.
#' @export
aggregate_concept_sets <- function(con,
                                   cohort_table = "cohort",
                                   cohort_id = NULL,
                                   concept_sets = NULL,
                                   domain = "drug",
                                   lookback_days = 365,
                                   window = "lookback",
                                   as_flag = TRUE,
                                   format = "df") {
  sets <- concept_sets
  if (is.null(sets) && tolower(domain) == "drug") {
    sets <- DEFAULT_MEDICATION_CONCEPTS
  } else if (is.null(sets)) {
    stop("concept_sets list must be provided when domain is not 'drug'.")
  }

  filter_cohort <- if (!is.null(cohort_id)) sprintf("WHERE c.cohort_definition_id = %d", as.integer(cohort_id)) else ""
  domain_lower <- tolower(trimws(domain))

  if (domain_lower == "drug") {
    event_table <- "drug_exposure"
    concept_col <- "drug_concept_id"
    date_col <- "drug_exposure_start_date"
    id_col <- "drug_exposure_id"
  } else if (domain_lower == "condition") {
    event_table <- "condition_occurrence"
    concept_col <- "condition_concept_id"
    date_col <- "condition_start_date"
    id_col <- "condition_occurrence_id"
  } else if (domain_lower == "procedure") {
    event_table <- "procedure_occurrence"
    concept_col <- "procedure_concept_id"
    date_col <- "procedure_date"
    id_col <- "procedure_occurrence_id"
  } else if (domain_lower == "measurement") {
    event_table <- "measurement"
    concept_col <- "measurement_concept_id"
    date_col <- "measurement_date"
    id_col <- "measurement_id"
  } else {
    stop(sprintf("Unsupported domain '%s'. Use 'drug', 'condition', 'procedure', or 'measurement'.", domain))
  }

  DBI::dbExecute(con, "DROP TABLE IF EXISTS _temp_seed_concepts;")
  DBI::dbExecute(con, "CREATE TEMPORARY TABLE _temp_seed_concepts (set_name VARCHAR, ancestor_concept_id BIGINT);")
  for (s_name in names(sets)) {
    anc_ids <- as.integer(sets[[s_name]])
    for (aid in anc_ids) {
      DBI::dbExecute(con, sprintf("INSERT INTO _temp_seed_concepts VALUES ('%s', %d);", s_name, aid))
    }
  }

  DBI::dbExecute(con, "DROP TABLE IF EXISTS _concept_set_resolved;")
  DBI::dbExecute(con, "
    CREATE TEMPORARY TABLE _concept_set_resolved AS
    SELECT s.set_name, ca.descendant_concept_id AS concept_id
    FROM _temp_seed_concepts s
    JOIN concept_ancestor ca ON s.ancestor_concept_id = ca.ancestor_concept_id
    UNION
    SELECT s.set_name, s.ancestor_concept_id AS concept_id
    FROM _temp_seed_concepts s;
  ")

  date_cond <- if (window == "lookback") {
    sprintf("e.%s >= (c.cohort_start_date - %d) AND e.%s < c.cohort_start_date", date_col, as.integer(lookback_days), date_col)
  } else if (window == "stay") {
    sprintf("e.%s >= c.cohort_start_date AND e.%s <= c.cohort_end_date", date_col, date_col)
  } else if (window == "all") {
    sprintf("e.%s <= c.cohort_end_date", date_col)
  } else {
    stop(sprintf("Unsupported window '%s'. Use 'lookback', 'stay', or 'all'.", window))
  }

  set_names <- names(sets)
  agg_exprs <- if (isTRUE(as_flag)) {
    paste(sprintf("MAX(CASE WHEN e.set_name = '%s' THEN 1 ELSE 0 END) AS %s", set_names, set_names), collapse = ",\n      ")
  } else {
    paste(sprintf("COUNT(DISTINCT CASE WHEN e.set_name = '%s' THEN e.%s END) AS %s", set_names, id_col, set_names), collapse = ",\n      ")
  }


  sql <- sprintf("
    SELECT 
        c.subject_id,
        c.cohort_start_date,
        %s
    FROM %s c
    LEFT JOIN (
        SELECT e.person_id, e.%s, e.%s, r.set_name
        FROM %s e
        JOIN _concept_set_resolved r ON e.%s = r.concept_id
    ) e ON c.subject_id = e.person_id AND %s
    %s
    GROUP BY c.subject_id, c.cohort_start_date
    ORDER BY c.subject_id, c.cohort_start_date;
  ", agg_exprs, cohort_table, date_col, id_col, event_table, concept_col, date_cond, filter_cohort)

  res_df <- DBI::dbGetQuery(con, sql)
  DBI::dbExecute(con, "DROP TABLE IF EXISTS _temp_seed_concepts; DROP TABLE IF EXISTS _concept_set_resolved;")

  fmt <- tolower(trimws(format))
  if (fmt == "arrow" && requireNamespace("arrow", quietly = TRUE)) {
    return(arrow::as_arrow_table(res_df))
  }
  res_df
}

#' Extract Consolidated Measurements and Vitals
#'
#' Extracts laboratory and vital sign measurements with selectable windowing strategies.
#' Supports LOINC consolidation groups (e.g. BUN, WBC, Creatinine) and aggregates numeric
#' measurement values (`value_as_number`) during the index stay or lookback window.
#'
#' @param con Active DuckDB DBI connection.
#' @param cohort_table Cohort table or view name (default "cohort").
#' @param cohort_id Optional integer cohort definition ID filter.
#' @param loinc_map Named list mapping measurement feature name to LOINC codes or concept IDs.
#'                  If NULL, defaults to the 14 consolidated acute labs and vitals.
#' @param strategy Aggregation strategy: 'last_before_discharge', 'first_on_admission', 'mean', 'median', 'min',
#'   'max', or 'worst' (per lab, the max or min according to `worst_direction`).
#' @param window Window scope: 'stay', 'lookback', or 'all'.
#' @param lookback_days Lookback window in days when window='lookback' (default 365).
#' @param format Output format: 'df' or 'arrow'.
#' @param outlier_bounds Optional named list `feature -> c(low, high)` of inclusive bounds (either may be `NA`).
#'   Readings outside them are discarded BEFORE the strategy is applied, so an impossible last value cannot
#'   mask a valid earlier one.
#' @param worst_direction For `strategy = "worst"`: named list/vector `feature -> "max"|"min"`. Defaults to
#'   [WORST_LAB_DIRECTION]; a feature with no entry is an error.
#' @param measurement_table Table/view to read (default `"measurement"`); pass the view made by
#'   [harmonize_measurement_units()] for unit-normalized values.
#' @return A `data.frame` or Arrow Table.
#' @export
extract_measurements <- function(con,
                                 cohort_table = "cohort",
                                 cohort_id = NULL,
                                 loinc_map = NULL,
                                 strategy = "last_before_discharge",
                                 window = "stay",
                                 lookback_days = NULL,
                                 format = "df",
                                 outlier_bounds = NULL,
                                 worst_direction = NULL,
                                 measurement_table = "measurement") {
  active_map <- if (is.null(loinc_map)) c(DEFAULT_LAB_LOINCS, DEFAULT_VITAL_LOINCS) else loinc_map

  strat <- tolower(trimws(strategy))
  strat_allowed <- c("last_before_discharge", "first_on_admission", "mean", "median", "min", "max", "worst")
  if (!strat %in% strat_allowed) {
    stop(sprintf("Unsupported strategy '%s'. Use one of %s.", strategy, paste(strat_allowed, collapse = ", ")))
  }

  filter_cohort <- if (!is.null(cohort_id)) sprintf("WHERE c.cohort_definition_id = %d", as.integer(cohort_id)) else ""

  lit <- function(x) paste0("'", gsub("'", "''", as.character(x), fixed = TRUE), "'")
  bound_conds <- character()
  for (nm in names(outlier_bounds)) {
    if (!nm %in% names(active_map)) stop(sprintf("outlier_bounds names unknown feature '%s'.", nm))
    b <- outlier_bounds[[nm]]
    lo <- b[[1]]
    hi <- if (length(b) > 1) b[[2]] else NA
    bad <- c(if (!is.na(lo)) sprintf("m.value_as_number < %s", format(as.numeric(lo), scientific = FALSE, digits = 15)),
             if (!is.na(hi)) sprintf("m.value_as_number > %s", format(as.numeric(hi), scientific = FALSE, digits = 15)))
    if (length(bad)) bound_conds <- c(bound_conds, sprintf("AND NOT (r.lab_name = %s AND (%s))", lit(nm), paste(bad, collapse = " OR ")))
  }
  bounds_sql <- paste(bound_conds, collapse = " ")

  directions <- WORST_LAB_DIRECTION
  for (nm in names(worst_direction)) directions[[nm]] <- worst_direction[[nm]]
  if (strat == "worst") {
    for (nm in names(active_map)) {
      if (!isTRUE(directions[[nm]] %in% c("max", "min"))) {
        stop(sprintf("strategy='worst' needs worst_direction['%s'] to be 'max' or 'min'.", nm))
      }
    }
  }

  DBI::dbExecute(con, "DROP TABLE IF EXISTS _temp_loinc_seeds;")
  DBI::dbExecute(con, "CREATE TEMPORARY TABLE _temp_loinc_seeds (lab_name VARCHAR, code_or_id VARCHAR, is_concept_id BOOLEAN);")
  for (lab_name in names(active_map)) {
    codes <- active_map[[lab_name]]
    for (cd in codes) {
      is_id <- is.numeric(cd) || grepl("^[0-9]+$", as.character(cd))
      DBI::dbExecute(con, sprintf("INSERT INTO _temp_loinc_seeds VALUES ('%s', '%s', %s);", lab_name, as.character(cd), if (is_id) "TRUE" else "FALSE"))
    }
  }

  DBI::dbExecute(con, "DROP TABLE IF EXISTS _temp_loinc_resolved;")
  DBI::dbExecute(con, "
    CREATE TEMPORARY TABLE _temp_loinc_resolved AS
    SELECT s.lab_name, CAST(s.code_or_id AS BIGINT) AS concept_id, s.code_or_id AS loinc_code
    FROM _temp_loinc_seeds s
    WHERE s.is_concept_id = TRUE
    UNION
    SELECT s.lab_name, c.concept_id, s.code_or_id AS loinc_code
    FROM _temp_loinc_seeds s
    JOIN concept c ON (c.vocabulary_id = 'LOINC' AND c.concept_code = s.code_or_id)
    WHERE s.is_concept_id = FALSE;
  ")

  date_cond <- if (window == "stay") {
    "m.measurement_date >= c.cohort_start_date AND m.measurement_date <= c.cohort_end_date"
  } else if (window == "lookback") {
    sprintf("m.measurement_date >= (c.cohort_start_date - %d) AND m.measurement_date < c.cohort_start_date", as.integer(lookback_days %||% 365))
  } else if (window == "all") {
    "m.measurement_date <= c.cohort_end_date"
  } else {
    stop(sprintf("Unsupported window '%s'. Use 'stay', 'lookback', or 'all'.", window))
  }

  cohort_filter_and <- if (!is.null(cohort_id)) sprintf("AND c.cohort_definition_id = %d", as.integer(cohort_id)) else ""

  DBI::dbExecute(con, "DROP TABLE IF EXISTS _temp_matching_meas;")
  DBI::dbExecute(con, sprintf("
    CREATE TEMPORARY TABLE _temp_matching_meas AS
    SELECT 
        c.subject_id,
        c.cohort_start_date,
        r.lab_name,
        m.measurement_id,
        m.measurement_date,
        m.measurement_datetime,
        m.value_as_number
    FROM %s c
    JOIN %s m ON c.subject_id = m.person_id AND %s
    JOIN (
        SELECT lab_name, concept_id FROM _temp_loinc_resolved
        UNION
        SELECT s.lab_name, m2.measurement_concept_id AS concept_id
        FROM _temp_loinc_seeds s
        JOIN %s m2 ON m2.measurement_source_value = s.code_or_id
    ) r ON m.measurement_concept_id = r.concept_id
    WHERE m.value_as_number IS NOT NULL
      %s %s;
  ", cohort_table, measurement_table, date_cond, measurement_table, cohort_filter_and, bounds_sql))


  lab_names <- sort(names(active_map))

  agg_sql <- if (strat == "last_before_discharge") {
    "
      SELECT subject_id, cohort_start_date, lab_name, value_as_number
      FROM (
          SELECT 
              subject_id, cohort_start_date, lab_name, value_as_number,
              ROW_NUMBER() OVER (
                  PARTITION BY subject_id, cohort_start_date, lab_name 
                  ORDER BY COALESCE(measurement_datetime, CAST(measurement_date AS TIMESTAMP)) DESC, measurement_id DESC
              ) AS rn
          FROM _temp_matching_meas
      ) WHERE rn = 1
    "
  } else if (strat == "first_on_admission") {
    "
      SELECT subject_id, cohort_start_date, lab_name, value_as_number
      FROM (
          SELECT 
              subject_id, cohort_start_date, lab_name, value_as_number,
              ROW_NUMBER() OVER (
                  PARTITION BY subject_id, cohort_start_date, lab_name 
                  ORDER BY COALESCE(measurement_datetime, CAST(measurement_date AS TIMESTAMP)) ASC, measurement_id ASC
              ) AS rn
          FROM _temp_matching_meas
      ) WHERE rn = 1
    "
  } else if (strat == "mean") {
    "
      SELECT subject_id, cohort_start_date, lab_name, AVG(value_as_number) AS value_as_number
      FROM _temp_matching_meas
      GROUP BY subject_id, cohort_start_date, lab_name
    "
  } else if (strat == "median") {
    "
      SELECT subject_id, cohort_start_date, lab_name, MEDIAN(value_as_number) AS value_as_number
      FROM _temp_matching_meas
      GROUP BY subject_id, cohort_start_date, lab_name
    "
  } else if (strat == "min") {
    "
      SELECT subject_id, cohort_start_date, lab_name, MIN(value_as_number) AS value_as_number
      FROM _temp_matching_meas
      GROUP BY subject_id, cohort_start_date, lab_name
    "
  } else if (strat == "max") {
    "
      SELECT subject_id, cohort_start_date, lab_name, MAX(value_as_number) AS value_as_number
      FROM _temp_matching_meas
      GROUP BY subject_id, cohort_start_date, lab_name
    "
  } else if (strat == "worst") {
    min_labs <- names(active_map)[vapply(names(active_map), function(n) identical(directions[[n]], "min"), logical(1))]
    min_in <- if (length(min_labs)) paste(vapply(min_labs, lit, character(1)), collapse = ", ") else "NULL"
    sprintf("
      SELECT subject_id, cohort_start_date, lab_name,
             CASE WHEN lab_name IN (%s) THEN MIN(value_as_number) ELSE MAX(value_as_number) END AS value_as_number
      FROM _temp_matching_meas
      GROUP BY subject_id, cohort_start_date, lab_name
    ", min_in)
  }

  DBI::dbExecute(con, "DROP TABLE IF EXISTS _temp_meas_aggregated;")
  DBI::dbExecute(con, sprintf("CREATE TEMPORARY TABLE _temp_meas_aggregated AS %s;", agg_sql))

  pivots <- paste(sprintf("MAX(CASE WHEN m.lab_name = '%s' THEN m.value_as_number END) AS %s", lab_names, lab_names), collapse = ",\n      ")

  pivot_sql <- sprintf("
    SELECT 
        c.subject_id,
        c.cohort_start_date,
        %s
    FROM %s c
    LEFT JOIN _temp_meas_aggregated m ON c.subject_id = m.subject_id AND c.cohort_start_date = m.cohort_start_date
    %s
    GROUP BY c.subject_id, c.cohort_start_date
    ORDER BY c.subject_id, c.cohort_start_date;
  ", pivots, cohort_table, filter_cohort)

  res_df <- DBI::dbGetQuery(con, pivot_sql)
  DBI::dbExecute(con, "DROP TABLE IF EXISTS _temp_loinc_seeds; DROP TABLE IF EXISTS _temp_loinc_resolved; DROP TABLE IF EXISTS _temp_matching_meas; DROP TABLE IF EXISTS _temp_meas_aggregated;")

  fmt <- tolower(trimws(format))
  if (fmt == "arrow" && requireNamespace("arrow", quietly = TRUE)) {
    return(arrow::as_arrow_table(res_df))
  }
  res_df
}

#' Curated Core 14 Inpatient Lab Panel LOINCs
#' @export
CORE_14_LAB_PANEL <- list(
  bun = c("3094-0", "6299-2"),
  creatinine = c("2160-0", "38483-4"),
  sodium = c("2951-2", "2947-0"),
  potassium = c("2823-3", "6298-4"),
  chloride = "2075-0",
  bicarbonate = c("1963-8", "2028-9"),
  glucose = c("2345-7", "2339-0"),
  calcium = "17861-6",
  albumin = "1751-7",
  bilirubin_total = "1975-2",
  ast = "1920-8",
  alt = "1742-6",
  wbc = c("6690-2", "26464-8"),
  hemoglobin = c("718-7", "59260-0"),
  platelets = c("777-3", "26515-7"),
  hba1c = "4548-4"
)

#' Direction in which each lab is clinically "worse" (used by `strategy = "worst"`)
#' @format A named list of `"max"` / `"min"`.
#' @export
WORST_LAB_DIRECTION <- list(
  bun = "max", creatinine = "max", sodium = "min", potassium = "max", chloride = "min",
  bicarbonate = "min", glucose = "max", calcium = "min", albumin = "min", bilirubin_total = "max",
  ast = "max", alt = "max", wbc = "max", hemoglobin = "min", platelets = "min", hba1c = "max",
  lactate = "max", troponin = "max", po2 = "min", pco2 = "max"
)

#' Acute inpatient lab LOINCs (lactate, troponin I, arterial blood gases)
#'
#' Labs that are only meaningful during the stay; [extract_inpatient_labs()] draws them from the stay window only.
#' @format A named list of LOINC codes.
#' @export
ACUTE_LAB_PANEL <- list(
  lactate = c("2524-7", "32693-4"),
  troponin = c("10839-9", "89579-7"),
  po2 = "2703-7",
  pco2 = "2019-8"
)

.PHYSIOLOGIC_LAB_BOUNDS <- list(
  bun = c(1.0, 250.0),
  creatinine = c(0.1, 30.0),
  sodium = c(100.0, 180.0),
  potassium = c(1.5, 10.0),
  chloride = c(60.0, 150.0),
  bicarbonate = c(5.0, 60.0),
  glucose = c(10.0, 1500.0),
  calcium = c(2.0, 20.0),
  albumin = c(0.5, 7.0),
  bilirubin_total = c(0.1, 40.0),
  ast = c(1.0, 5000.0),
  alt = c(1.0, 5000.0),
  wbc = c(0.1, 200.0),
  hemoglobin = c(1.0, 25.0),
  platelets = c(5.0, 2000.0),
  hba1c = c(3.0, 25.0),
  lactate = c(0.1, 30.0),
  troponin = c(0.0, 100000.0),
  po2 = c(10.0, 700.0),
  pco2 = c(5.0, 200.0)
)

#' Extract Harmonized Inpatient Lab Panels with Outlier Sanitization
#'
#' @param con Active DuckDB connection (DBI::dbConnect).
#' @param cohort_table Name of cohort table (default `"cohort"`).
#' @param cohort_id Optional cohort definition ID filter.
#' @param panel Standard lab panel to extract (default `"core_14"`).
#' @param aggregation Aggregation strategy (`"last_before_discharge"`, `"first_on_admission"`,
#'   `"mean"`, `"median"`, `"min"`, `"max"`).
#' @param window Windowing scope (`"stay"`, `"lookback"`, `"all"`).
#' @param winsorize Logical `TRUE` to clamp to physiologic bounds, numeric vector `c(low_q, high_q)`
#'   for percentile winsorization, or `FALSE` for raw values.
#' @param format Output format (`"df"`, `"arrow"`).
#' @return A `data.frame` or `arrow::Table` of harmonized laboratory values.
#' @export
extract_standard_labs <- function(con,
                                  cohort_table = "cohort",
                                  cohort_id = NULL,
                                  panel = "core_14",
                                  aggregation = "last_before_discharge",
                                  window = "stay",
                                  winsorize = TRUE,
                                  format = "df") {
  if (!tolower(panel) %in% c("core_14", "core14", "default")) {
    stop(sprintf("Unknown panel '%s'. Available: 'core_14'.", panel), call. = FALSE)
  }

  df <- extract_measurements(
    con = con,
    cohort_table = cohort_table,
    cohort_id = cohort_id,
    loinc_map = CORE_14_LAB_PANEL,
    strategy = aggregation,
    window = window,
    format = "df"
  )

  if (isTRUE(winsorize)) {
    for (nm in names(.PHYSIOLOGIC_LAB_BOUNDS)) {
      if (nm %in% names(df) && is.numeric(df[[nm]])) {
        b <- .PHYSIOLOGIC_LAB_BOUNDS[[nm]]
        df[[nm]] <- pmax(b[1], pmin(b[2], df[[nm]]))
      }
    }
  } else if (is.numeric(winsorize) && length(winsorize) == 2) {
    low_q <- winsorize[1]
    high_q <- winsorize[2]
    for (col in names(df)) {
      if (!col %in% c("subject_id", "cohort_start_date") && is.numeric(df[[col]])) {
        v <- df[[col]][!is.na(df[[col]])]
        if (length(v) > 0) {
          qs <- stats::quantile(v, probs = c(low_q, high_q), na.rm = TRUE)
          df[[col]] <- pmax(qs[1], pmin(qs[2], df[[col]]))
        }
      }
    }
  }

  fmt <- tolower(trimws(format))
  if (fmt == "arrow" && requireNamespace("arrow", quietly = TRUE)) {
    return(arrow::as_arrow_table(df))
  }
  df
}

#' Index-stay laboratory values per cohort row, separating acute labs from routine ones
#'
#' Labs named in `acute_lab_subset` (lactate, troponin, blood gases, ...) are only meaningful during the stay, so
#' they are always drawn from `[cohort_start_date, cohort_end_date]`. The remaining labs (HbA1c, creatinine, ...)
#' use `routine_window` so a value measured shortly before admission is not lost. Both blocks use the same
#' `selection_rule` and are returned side by side, one row per `(subject_id, cohort_start_date)`.
#' Mirror of `omop_etl.features.extract_inpatient_labs` in Python.
#'
#' @param con,cohort_table,cohort_id As in [extract_measurements()] (the cohort needs `subject_id`,
#'   `cohort_start_date` and `cohort_end_date`).
#' @param lab_specs Named list `lab_name -> LOINC codes or concept ids`. Default: [CORE_14_LAB_PANEL] plus
#'   [ACUTE_LAB_PANEL].
#' @param selection_rule `"last_in_stay"` (closest to discharge), `"first_in_stay"`, `"mean"`, `"median"`,
#'   `"min"`, `"max"` or `"worst"` (direction per lab in [WORST_LAB_DIRECTION]).
#' @param acute_lab_subset Names in `lab_specs` treated as acute (stay window only). `NULL` (default): the
#'   [ACUTE_LAB_PANEL] names present in `lab_specs`. An explicit vector must be a subset of `lab_specs`.
#' @param routine_window Window for the non-acute labs: `"stay"`, `"lookback"` (the `routine_lookback_days`
#'   before admission, excluding the stay) or `"all"` (everything up to discharge).
#' @param routine_lookback_days Days for the `"lookback"` window.
#' @param outlier_bounds Named list `lab_name -> c(low, high)`; `NULL` uses the physiologic bounds used by
#'   [extract_standard_labs()]. Pass `list()` to disable. Readings outside the bounds are dropped before selection.
#' @param format `"df"` or `"arrow"`.
#' @return A `data.frame` (or Arrow Table).
#' @export
extract_inpatient_labs <- function(con,
                                   cohort_table = "cohort",
                                   cohort_id = NULL,
                                   lab_specs = NULL,
                                   selection_rule = "last_in_stay",
                                   acute_lab_subset = NULL,
                                   routine_window = "lookback",
                                   routine_lookback_days = 365,
                                   outlier_bounds = NULL,
                                   format = "df") {
  rules <- c(last_in_stay = "last_before_discharge", first_in_stay = "first_on_admission", mean = "mean",
             median = "median", min = "min", max = "max", worst = "worst")
  if (!selection_rule %in% names(rules)) {
    stop(sprintf("selection_rule must be one of %s.", paste(names(rules), collapse = ", ")))
  }
  if (!routine_window %in% c("stay", "lookback", "all")) stop("routine_window must be 'stay', 'lookback' or 'all'.")
  specs <- if (is.null(lab_specs)) c(CORE_14_LAB_PANEL, ACUTE_LAB_PANEL) else lab_specs
  if (length(specs) == 0) stop("lab_specs is empty.")
  if (is.null(acute_lab_subset)) {
    acute <- intersect(names(ACUTE_LAB_PANEL), names(specs))
  } else {
    unknown <- setdiff(acute_lab_subset, names(specs))
    if (length(unknown)) stop(sprintf("acute_lab_subset names not in lab_specs: %s.", paste(unknown, collapse = ", ")))
    acute <- acute_lab_subset
  }
  routine <- setdiff(names(specs), acute)
  bounds <- if (is.null(outlier_bounds)) .PHYSIOLOGIC_LAB_BOUNDS else outlier_bounds

  blocks <- list()
  for (blk in list(list(acute, "stay"), list(routine, routine_window))) {
    names_i <- blk[[1]]
    if (length(names_i) == 0) next
    blocks[[length(blocks) + 1L]] <- extract_measurements(
      con, cohort_table = cohort_table, cohort_id = cohort_id, loinc_map = specs[names_i],
      strategy = rules[[selection_rule]], window = blk[[2]], lookback_days = routine_lookback_days,
      outlier_bounds = bounds[intersect(names(bounds), names_i)], format = "df")
  }
  res <- blocks[[1]]
  for (extra in blocks[-1]) {
    res <- merge(res, extra, by = c("subject_id", "cohort_start_date"), all = TRUE)
  }
  res <- res[order(res$subject_id, res$cohort_start_date), , drop = FALSE]
  rownames(res) <- NULL
  fmt <- tolower(trimws(format))
  if (fmt == "arrow" && requireNamespace("arrow", quietly = TRUE)) {
    return(arrow::as_arrow_table(res))
  }
  res
}
