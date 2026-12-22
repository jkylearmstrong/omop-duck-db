#' Table 1 Descriptive Statistics Generator and Validation Harness
#'
#' Emits standardized epidemiological baseline tables with whole cohort,
#' strata-specific summaries (Mean +/- SD, Median [IQR], N (%)), Standardized
#' Mean Differences (SMD), and p-values, alongside Table 1b completeness audits.

#' Default Consolidated Acute Lab LOINC Mappings
#'
#' Read from the bundled OHDSI concept sets (`inst/extdata/concept_sets/labs`; see [concept_sets]), the same files the
#' benchmark features use.
#' @export
DEFAULT_LAB_LOINCS <- lapply(stats::setNames(c("albumin", "alt", "anion_gap", "ast", "bicarbonate", "bun", "creatinine", "egfr", "glucose",
                                               "hba1c", "hematocrit", "hemoglobin", "ldl", "wbc", "sodium"),
                                             c("albumin", "alt", "anion_gap", "ast", "bicarbonate", "bun", "creatinine", "egfr", "glucose",
                                               "hba1c", "hematocrit", "hemoglobin", "ldl", "wbc", "sodium")),
                             function(n) concept_set_codes(load_concept_set(paste0("labs/", n))$expression))

#' Default Vital Sign LOINC Mappings
#'
#' Read from `inst/extdata/concept_sets/vitals`.
#' @export
DEFAULT_VITAL_LOINCS <- lapply(stats::setNames(c("bmi", "systolic_bp", "diastolic_bp"), c("bmi", "systolic_bp", "diastolic_bp")),
                               function(n) concept_set_codes(load_concept_set(paste0("vitals/", n))$expression))

#' Default Core Chronic Medication Classes (ATC / RxNorm Ancestors)
#'
#' Read from `inst/extdata/concept_sets/medications`; each concept includes its descendants.
#' @export
DEFAULT_MEDICATION_CONCEPTS <- lapply(load_concept_sets("medications"), function(e) as.integer(concept_set_ids(e)))

#' @keywords internal
#' @noRd
.calc_smd_cont <- function(s1, s0) {
  s1 <- s1[!is.na(s1)]
  s0 <- s0[!is.na(s0)]
  if (length(s1) < 2 || length(s0) < 2) return(NA_real_)
  # A pooled SD of 0 falls back to the SD of both groups together, as cobalt::col_w_smd (R/smd.R).
  abs(.smd_continuous(mean(s1), stats::sd(s1), length(s1), mean(s0), stats::sd(s0), length(s0)))
}

#' @keywords internal
#' @noRd
.calc_smd_bin <- function(p1, p0, n1 = 1, n0 = 1) {
  # Both proportions 0 or 1: sqrt(p(1 - p)) of the combined proportion, as cobalt::col_w_smd (R/smd.R).
  abs(.smd_binary(p1, n1, p0, n0))
}

#' @keywords internal
#' @noRd
.fmt_pval <- function(p) {
  if (is.null(p) || is.na(p)) return("-")
  if (p < 0.001) "<0.001" else sprintf("%.3f", p)
}

#' Generate Table 1 and Completeness Matrix
#'
#' Generates standard epidemiological Table 1 descriptive statistics and Table 1b completeness audit.
#'
#' @param data A `data.frame` or active DuckDB DBI connection.
#' @param strata_col Column name defining stratification (default "outcome_flag").
#' @param continuous_vars Character vector of continuous column names.
#' @param categorical_vars Character vector of categorical column names.
#' @param table_name Character string of table name if `data` is a DuckDB connection.
#' @param strata_labels Named list mapping strata values to display names.
#' @param compute_smd Logical. Compute Standardized Mean Differences between strata (default TRUE).
#' @param compute_pvalues Logical. Compute p-values between strata (default TRUE).
#' @param decimal_places Decimal places for numeric outputs: one integer for every variable, or a named vector / list
#'   `c(lab_creatinine = 2, age = 1)` per variable. Variables not named use the `default` entry, else 1. Percentages of a
#'   categorical variable follow that variable's setting; the header row uses the default.
#' @param groups Optional named list `list("Demographics" = c("age", "female"), ...)`. Variables are ordered by section,
#'   each preceded by a header row (`Variable` = the title, other cells blank); variables not listed follow under "Other".
#'   Unknown names are ignored and a variable listed twice stays in its first section.
#' @return A list containing:
#'   - `table1`: Formatted Table 1 descriptive statistics.
#'   - `table1b`: Table 1b completeness / missingness matrix.
#' @examples
#' source(system.file("examples", "small_cdm.R", package = "omopduckdb"))   # small_cdm(): a synthetic database
#' db <- small_cdm()
#' con <- DBI::dbConnect(duckdb::duckdb(), dbdir = db)
#' cohort <- define_study_cohort(con, target_outcome = "all_cause_readmission_30d", table_name = "study_cohort")
#' features <- extract_benchmark_features(con, "study_cohort")
#' tables <- generate_table1(features, strata_col = "y", continuous_vars = c("age_at_index", "lab_creatinine"),
#'                           categorical_vars = c("female", "elix_chf"),
#'                           strata_labels = list("0" = "Not readmitted", "1" = "Readmitted"))
#' tables$table1
#' tables$table1b    # completeness of the same variables
#' DBI::dbDisconnect(con, shutdown = TRUE)
#' unlink(db)
#' @export
generate_table1 <- function(data,
                            strata_col = "outcome_flag",
                            continuous_vars = NULL,
                            categorical_vars = NULL,
                            table_name = NULL,
                            strata_labels = NULL,
                            compute_smd = TRUE,
                            compute_pvalues = TRUE,
                            decimal_places = 1,
                            groups = NULL) {
  dp_map <- if (length(decimal_places) > 1L || !is.null(names(decimal_places))) as.list(decimal_places) else list()
  default_dp <- if (length(dp_map)) as.integer(if (is.null(dp_map[["default"]])) 1L else dp_map[["default"]]) else as.integer(decimal_places)
  dp_of <- function(v) as.integer(if (is.null(dp_map[[v]])) default_dp else dp_map[[v]])
  decimal_places <- default_dp  # header row and anything not tied to one variable
  df <- if (inherits(data, "DBIConnection")) {
    if (is.null(table_name)) stop("table_name is required when data is a DBIConnection.")
    DBI::dbGetQuery(data, sprintf("SELECT * FROM %s", table_name))
  } else if (is.data.frame(data)) {
    data
  } else {
    stop("data must be a data.frame or DBIConnection.")
  }

  has_strata <- !is.null(strata_col) && (strata_col %in% names(df))
  strata_values <- if (has_strata) sort(unique(df[[strata_col]][!is.na(df[[strata_col]])])) else character(0)
  if (length(strata_values) < 2) has_strata <- FALSE

  strata_map <- strata_labels %||% list()
  total_n <- nrow(df)
  strata_dfs <- list()
  strata_ns <- list()

  if (has_strata) {
    for (v in strata_values) {
      sdf <- df[df[[strata_col]] == v, , drop = FALSE]
      strata_dfs[[as.character(v)]] <- sdf
      strata_ns[[as.character(v)]] <- nrow(sdf)
    }
  }

  skip_cols <- c(strata_col, "subject_id", "person_id", "visit_occurrence_id", "cohort_definition_id", "cohort_start_date", "cohort_end_date")
  avail_cols <- setdiff(names(df), skip_cols)

  if (is.null(continuous_vars) && is.null(categorical_vars)) {
    cont_vars <- character(0)
    cat_vars <- character(0)
    for (col in avail_cols) {
      if (is.numeric(df[[col]])) {
        unq <- unique(df[[col]][!is.na(df[[col]])])
        if (length(unq) <= 5 && all(unq %in% c(0, 1))) {
          cat_vars <- c(cat_vars, col)
        } else if (length(unq) <= 4) {
          cat_vars <- c(cat_vars, col)
        } else {
          cont_vars <- c(cont_vars, col)
        }
      } else {
        cat_vars <- c(cat_vars, col)
      }
    }
  } else {
    cont_vars <- continuous_vars %||% character(0)
    cat_vars <- categorical_vars %||% character(0)
  }

  table1_rows <- list()
  var_blocks <- list()
  table1b_rows <- list()

  # When a patient has several rows they are stays, and the patients get a row of their own
  id_col <- intersect(c("subject_id", "person_id"), names(df))[1]
  repeated <- !is.na(id_col) && anyDuplicated(stats::na.omit(df[[id_col]])) > 0
  overall_header <- sprintf("Overall (N=%s)", format(total_n, big.mark = ","))
  header_row <- list(
    Variable = if (repeated) "Total Stays" else "Total Patients",
    Category = "Count"
  )
  header_row[[overall_header]] <- sprintf("%s (100.0%%)", format(total_n, big.mark = ","))

  if (has_strata) {
    for (v in strata_values) {
      v_char <- as.character(v)
      lbl <- if (!is.null(strata_map[[v_char]])) strata_map[[v_char]] else sprintf("Stratum %s", v_char)
      n_v <- strata_ns[[v_char]]
      col_lbl <- sprintf("%s (N=%s)", lbl, format(n_v, big.mark = ","))
      header_row[[col_lbl]] <- sprintf("%s (%.*f%%)", format(n_v, big.mark = ","), decimal_places, n_v / total_n * 100.0)
    }
    if (compute_smd) header_row$SMD <- "-"
    if (compute_pvalues) header_row$p_value <- "-"
  }
  table1_rows[[length(table1_rows) + 1]] <- header_row
  if (repeated) {
    patients <- function(d) format(length(unique(d[[id_col]])), big.mark = ",")
    patient_row <- header_row
    patient_row$Variable <- "Distinct Patients"
    patient_row[[overall_header]] <- patients(df)
    if (has_strata) for (v in strata_values) {
      v_char <- as.character(v)
      lbl <- if (!is.null(strata_map[[v_char]])) strata_map[[v_char]] else sprintf("Stratum %s", v_char)
      patient_row[[sprintf("%s (N=%s)", lbl, format(strata_ns[[v_char]], big.mark = ","))]] <- patients(strata_dfs[[v_char]])
    }
    table1_rows[[length(table1_rows) + 1]] <- patient_row
  }

  # 1. Continuous Variables
  for (var in cont_vars) {
    if (!var %in% names(df)) next
    dp <- dp_of(var)
    s_all <- as.numeric(df[[var]])
    all_clean <- s_all[!is.na(s_all)]

    mean_all <- if (length(all_clean) > 0) mean(all_clean) else NA_real_
    std_all <- if (length(all_clean) > 1) stats::sd(all_clean) else NA_real_
    med_all <- if (length(all_clean) > 0) stats::median(all_clean) else NA_real_
    q25_all <- if (length(all_clean) > 0) stats::quantile(all_clean, 0.25) else NA_real_
    q75_all <- if (length(all_clean) > 0) stats::quantile(all_clean, 0.75) else NA_real_

    miss_n_all <- sum(is.na(s_all))
    miss_pct_all <- if (total_n > 0) miss_n_all / total_n * 100.0 else 0.0

    mean_sd_row <- list(
      Variable = var,
      Category = "Mean (SD)"
    )
    mean_sd_row[[overall_header]] <- if (!is.na(mean_all)) sprintf("%.*f (%.*f)", dp, mean_all, dp, std_all) else "-"

    med_iqr_row <- list(
      Variable = var,
      Category = "Median [IQR]"
    )
    med_iqr_row[[overall_header]] <- if (!is.na(med_all)) sprintf("%.*f [%.*f, %.*f]", dp, med_all, dp, q25_all, dp, q75_all) else "-"

    t1b_row <- list(
      Variable = var,
      overall_missing_n = as.integer(miss_n_all),
      overall_missing_pct = round(miss_pct_all, 1)
    )

    if (has_strata) {
      s_strata <- list()
      for (v in strata_values) {
        v_char <- as.character(v)
        s_str <- as.numeric(strata_dfs[[v_char]][[var]])
        s_clean <- s_str[!is.na(s_str)]
        s_strata[[v_char]] <- s_clean

        m_v <- if (length(s_clean) > 0) mean(s_clean) else NA_real_
        std_v <- if (length(s_clean) > 1) stats::sd(s_clean) else NA_real_
        med_v <- if (length(s_clean) > 0) stats::median(s_clean) else NA_real_
        q25_v <- if (length(s_clean) > 0) stats::quantile(s_clean, 0.25) else NA_real_
        q75_v <- if (length(s_clean) > 0) stats::quantile(s_clean, 0.75) else NA_real_

        lbl <- if (!is.null(strata_map[[v_char]])) strata_map[[v_char]] else sprintf("Stratum %s", v_char)
        col_lbl <- sprintf("%s (N=%s)", lbl, format(strata_ns[[v_char]], big.mark = ","))

        mean_sd_row[[col_lbl]] <- if (!is.na(m_v)) sprintf("%.*f (%.*f)", dp, m_v, dp, std_v) else "-"
        med_iqr_row[[col_lbl]] <- if (!is.na(med_v)) sprintf("%.*f [%.*f, %.*f]", dp, med_v, dp, q25_v, dp, q75_v) else "-"

        m_miss <- sum(is.na(s_str))
        m_pct <- if (strata_ns[[v_char]] > 0) m_miss / strata_ns[[v_char]] * 100.0 else 0.0
        t1b_row[[sprintf("stratum_%s_missing_n", v_char)]] <- as.integer(m_miss)
        t1b_row[[sprintf("stratum_%s_missing_pct", v_char)]] <- round(m_pct, 1)
      }

      if (compute_smd && length(strata_values) == 2) {
        smd_val <- .calc_smd_cont(s_strata[[as.character(strata_values[2])]], s_strata[[as.character(strata_values[1])]])
        mean_sd_row$SMD <- if (!is.na(smd_val)) sprintf("%.3f", smd_val) else "-"
        med_iqr_row$SMD <- "-"
      } else if (compute_smd) {
        mean_sd_row$SMD <- "-"
        med_iqr_row$SMD <- "-"
      }

      if (compute_pvalues && length(strata_values) == 2) {
        pval <- tryCatch({
          s1 <- s_strata[[as.character(strata_values[2])]]
          s0 <- s_strata[[as.character(strata_values[1])]]
          if (length(s1) >= 2 && length(s0) >= 2) stats::t.test(s1, s0)$p.value else NA_real_
        }, error = function(e) NA_real_)
        mean_sd_row$p_value <- .fmt_pval(pval)
        med_iqr_row$p_value <- "-"
      } else if (compute_pvalues) {
        mean_sd_row$p_value <- "-"
        med_iqr_row$p_value <- "-"
      }
    }

    var_blocks[[var]] <- c(var_blocks[[var]], list(mean_sd_row))
    var_blocks[[var]] <- c(var_blocks[[var]], list(med_iqr_row))
    table1b_rows[[length(table1b_rows) + 1]] <- t1b_row
  }

  # 2. Categorical Variables
  for (var in cat_vars) {
    if (!var %in% names(df)) next
    dp <- dp_of(var)
    raw_s <- df[[var]]
    miss_n_all <- sum(is.na(raw_s))
    miss_pct_all <- if (total_n > 0) miss_n_all / total_n * 100.0 else 0.0

    t1b_row <- list(
      Variable = var,
      overall_missing_n = as.integer(miss_n_all),
      overall_missing_pct = round(miss_pct_all, 1)
    )

    cats <- sort(unique(raw_s[!is.na(raw_s)]))
    if (length(cats) == 0) cats <- "Unknown"

    pval_cat <- if (has_strata && length(strata_values) == 2 && compute_pvalues) {
      tryCatch({
        tab <- table(df[[var]], df[[strata_col]])
        if (nrow(tab) >= 2 && ncol(tab) >= 2) suppressWarnings(stats::chisq.test(tab)$p.value) else NA_real_
      }, error = function(e) NA_real_)
    } else {
      NA_real_
    }


    first_cat <- TRUE
    for (cat in cats) {
      n_cat_all <- sum(raw_s == cat, na.rm = TRUE)
      pct_cat_all <- if (total_n > 0) n_cat_all / total_n * 100.0 else 0.0

      cat_row <- list(
        Variable = if (first_cat) var else "",
        Category = as.character(cat)
      )
      cat_row[[overall_header]] <- sprintf("%s (%.*f%%)", format(n_cat_all, big.mark = ","), dp, pct_cat_all)

      if (has_strata) {
        prop_strata <- list()
        for (v in strata_values) {
          v_char <- as.character(v)
          sdf <- strata_dfs[[v_char]]
          n_v <- sum(sdf[[var]] == cat, na.rm = TRUE)
          pct_v <- if (strata_ns[[v_char]] > 0) n_v / strata_ns[[v_char]] * 100.0 else 0.0
          prop_strata[[v_char]] <- pct_v / 100.0

          lbl <- if (!is.null(strata_map[[v_char]])) strata_map[[v_char]] else sprintf("Stratum %s", v_char)
          col_lbl <- sprintf("%s (N=%s)", lbl, format(strata_ns[[v_char]], big.mark = ","))
          cat_row[[col_lbl]] <- sprintf("%s (%.*f%%)", format(n_v, big.mark = ","), dp, pct_v)

          if (first_cat) {
            m_miss <- sum(is.na(sdf[[var]]))
            m_pct <- if (strata_ns[[v_char]] > 0) m_miss / strata_ns[[v_char]] * 100.0 else 0.0
            t1b_row[[sprintf("stratum_%s_missing_n", v_char)]] <- as.integer(m_miss)
            t1b_row[[sprintf("stratum_%s_missing_pct", v_char)]] <- round(m_pct, 1)
          }
        }

        if (compute_smd && length(strata_values) == 2) {
          p1 <- prop_strata[[as.character(strata_values[2])]]
          p0 <- prop_strata[[as.character(strata_values[1])]]
          smd_cat <- .calc_smd_bin(p1, p0, strata_ns[[as.character(strata_values[2])]], strata_ns[[as.character(strata_values[1])]])
          cat_row$SMD <- if (!is.na(smd_cat)) sprintf("%.3f", smd_cat) else "-"
        } else if (compute_smd) {
          cat_row$SMD <- "-"
        }

        if (compute_pvalues) {
          cat_row$p_value <- if (first_cat) .fmt_pval(pval_cat) else ""
        }
      }

      var_blocks[[var]] <- c(var_blocks[[var]], list(cat_row))
      first_cat <- FALSE
    }
    table1b_rows[[length(table1b_rows) + 1]] <- t1b_row
  }

  if (length(groups)) {
    placed <- character(0)
    sections <- list()
    for (title in names(groups)) {
      keep <- setdiff(intersect(as.character(groups[[title]]), names(var_blocks)), placed)
      placed <- c(placed, keep)
      sections[[title]] <- keep
    }
    rest <- setdiff(names(var_blocks), placed)
    if (length(rest)) sections[["Other"]] <- rest
    for (title in names(sections)) {
      if (!length(sections[[title]])) next
      hdr <- stats::setNames(rep(list(""), length(header_row)), names(header_row))
      hdr$Variable <- title
      table1_rows[[length(table1_rows) + 1]] <- hdr
      for (v in sections[[title]]) table1_rows <- c(table1_rows, var_blocks[[v]])
    }
  } else {
    for (v in names(var_blocks)) table1_rows <- c(table1_rows, var_blocks[[v]])
  }

  df_t1 <- as.data.frame(do.call(rbind, lapply(table1_rows, as.data.frame, stringsAsFactors = FALSE, check.names = FALSE)))
  df_t1b <- as.data.frame(do.call(rbind, lapply(table1b_rows, as.data.frame, stringsAsFactors = FALSE, check.names = FALSE)))

  list(
    table1 = df_t1,
    table1b = df_t1b
  )
}

#' @keywords internal
#' @noRd
.norm_vname <- function(x) {
  tolower(gsub("[^a-zA-Z0-9]", "", as.character(x)))
}

#' @keywords internal
#' @noRd
.extract_num <- function(x) {
  if (is.null(x) || is.na(x)) return(NA_real_)
  if (is.numeric(x)) return(as.numeric(x))
  m <- regexpr("[-+]?[0-9]*\\.?[0-9]+", as.character(x))
  if (m > 0) {
    as.numeric(regmatches(as.character(x), m))
  } else {
    NA_real_
  }
}

#' Validate Table 1 Reconciliation against Published Baseline
#'
#' Reconciles prospective OMOP-derived Table 1 distributions and counts against an existing source Table 1.
#'
#' @param omop_table1 Prospective Table 1 (data.frame, list from `generate_table1`, or CSV path).
#' @param source_table1 Baseline Table 1 (data.frame, list, or CSV path).
#' @param tolerance Relative drift threshold for feature distributions (default 0.05 = 5%).
#' @param count_tolerance Relative discrepancy threshold for patient counts (default 0.01 = 1%).
#' @return A list with reconciliation status, concordance summary, feature comparison data.frame, and missing features.
#' @export
validate_table1_reconciliation <- function(omop_table1,
                                           source_table1,
                                           tolerance = 0.05,
                                           count_tolerance = 0.01) {
  df_omop <- if (is.character(omop_table1) && file.exists(omop_table1)) {
    utils::read.csv(omop_table1, stringsAsFactors = FALSE, check.names = FALSE)
  } else if (is.list(omop_table1) && !is.data.frame(omop_table1) && !is.null(omop_table1$table1)) {
    omop_table1$table1
  } else if (is.data.frame(omop_table1)) {
    omop_table1
  } else {
    stop("omop_table1 must be a data.frame, list, or file path.")
  }

  df_source <- if (is.character(source_table1) && file.exists(source_table1)) {
    utils::read.csv(source_table1, stringsAsFactors = FALSE, check.names = FALSE)
  } else if (is.list(source_table1) && !is.data.frame(source_table1) && !is.null(source_table1$table1)) {
    source_table1$table1
  } else if (is.data.frame(source_table1)) {
    source_table1
  } else {
    stop("source_table1 must be a data.frame, list, or file path.")
  }

  omop_var_col <- names(df_omop)[grep("(?i)variable|characteristic|feature|name", names(df_omop))[1] %||% 1]
  source_var_col <- names(df_source)[grep("(?i)variable|characteristic|feature|name", names(df_source))[1] %||% 1]

  omop_val_cols <- setdiff(names(df_omop), c(omop_var_col, "Category", "SMD", "p_value"))
  source_val_cols <- setdiff(names(df_source), c(source_var_col, "Category", "SMD", "p_value"))

  omop_map <- list()
  for (i in seq_len(nrow(df_omop))) {
    vname <- trimws(as.character(df_omop[i, omop_var_col]))
    cat <- if ("Category" %in% names(df_omop)) trimws(as.character(df_omop[i, "Category"])) else ""
    key <- paste0(.norm_vname(vname), if (nzchar(cat) && cat != "Count") paste0("_", .norm_vname(cat)) else "")
    if (nzchar(key)) omop_map[[key]] <- df_omop[i, , drop = FALSE]
  }

  source_map <- list()
  for (i in seq_len(nrow(df_source))) {
    vname <- trimws(as.character(df_source[i, source_var_col]))
    cat <- if ("Category" %in% names(df_source)) trimws(as.character(df_source[i, "Category"])) else ""
    key <- paste0(.norm_vname(vname), if (nzchar(cat) && cat != "Count") paste0("_", .norm_vname(cat)) else "")
    if (nzchar(key)) source_map[[key]] <- df_source[i, , drop = FALSE]
  }

  comparisons <- list()
  drift_count <- 0
  concordant_count <- 0
  missing_features <- character(0)

  for (src_key in names(source_map)) {
    src_row <- source_map[[src_key]]
    omop_row <- omop_map[[src_key]]
    if (is.null(omop_row)) {
      # Try prefix match
      m_key <- NULL
      for (ok in names(omop_map)) {
        if (startsWith(src_key, ok) || startsWith(ok, src_key)) {
          m_key <- ok
          break
        }
      }
      if (!is.null(m_key)) {
        omop_row <- omop_map[[m_key]]
      } else {
        missing_features <- c(missing_features, as.character(src_row[[source_var_col]]))
        next
      }
    }

    src_val_raw <- if (length(source_val_cols) > 0) src_row[[source_val_cols[1]]] else NULL
    omop_val_raw <- if (length(omop_val_cols) > 0) omop_row[[omop_val_cols[1]]] else NULL

    num_src <- .extract_num(src_val_raw)
    num_omop <- .extract_num(omop_val_raw)

    if (!is.na(num_src) && !is.na(num_omop)) {
      diff <- abs(num_omop - num_src)
      rel_diff <- diff / max(abs(num_src), 1e-9)
      is_drift <- rel_diff > tolerance
      if (is_drift) {
        drift_count <- drift_count + 1
        status <- "DRIFT"
      } else {
        concordant_count <- concordant_count + 1
        status <- "CONCORDANT"
      }
      comparisons[[length(comparisons) + 1]] <- list(
        feature = as.character(src_row[[source_var_col]]),
        omop_value = num_omop,
        source_value = num_src,
        abs_diff = round(diff, 4),
        rel_diff = round(rel_diff, 4),
        status = status
      )
    }
  }

  df_comp <- if (length(comparisons) > 0) {
    as.data.frame(do.call(rbind, lapply(comparisons, as.data.frame, stringsAsFactors = FALSE)))
  } else {
    data.frame(feature = character(0), omop_value = numeric(0), source_value = numeric(0), abs_diff = numeric(0), rel_diff = numeric(0), status = character(0))
  }

  is_concordant <- (drift_count == 0) && (length(missing_features) == 0)
  overall_status <- if (is_concordant) "PASS" else if (drift_count > 0) "DRIFT_DETECTED" else "MISSING_FEATURES"

  list(
    is_concordant = is_concordant,
    status = overall_status,
    overall_summary = list(
      total_features_evaluated = length(comparisons),
      concordant_features = concordant_count,
      drift_features = drift_count,
      missing_features_count = length(missing_features),
      tolerance = tolerance
    ),
    feature_comparisons = df_comp,
    missing_features = missing_features
  )
}

#' Export Table 1 or Table 1b to Markdown, LaTeX, Quarto, Typst, or CSV
#'
#' @param table1_result Result list from `generate_table1()` or a `data.frame`.
#' @param output_path Optional file path to write output.
#' @param format Output format (`"markdown"`, `"latex"`, `"quarto"`, `"typst"`, `"csv"`).
#' @param which_table Name of table to export (`"table1"` or `"table1b"`).
#' @param ... Additional arguments passed to `table1_to_quarto` or `table1_to_typst` (e.g. caption, label, loinc_footnotes).
#' @return Formatted character string.
#' @export
export_table1 <- function(table1_result,
                          output_path = NULL,
                          format = "markdown",
                          which_table = "table1",
                          ...) {
  df <- if (is.list(table1_result) && !is.data.frame(table1_result)) {
    if (!is.null(table1_result[[which_table]])) table1_result[[which_table]] else table1_result[[1]]
  } else {
    table1_result
  }

  fmt <- tolower(trimws(format))
  content <- if (fmt %in% c("md", "markdown")) {
    to_markdown(df)
  } else if (fmt %in% c("tex", "latex")) {
    to_latex(df)
  } else if (fmt %in% c("qmd", "quarto")) {
    table1_to_quarto(df, ...)
  } else if (fmt %in% c("typ", "typst")) {
    table1_to_typst(df, ...)
  } else if (fmt == "csv") {
    raw_conn <- textConnection(NULL, "w")
    utils::write.csv(df, raw_conn, row.names = FALSE)
    txt <- textConnectionValue(raw_conn)
    close(raw_conn)
    paste(txt, collapse = "\n")
  } else {
    stop(sprintf("Unsupported format '%s'. Use 'markdown', 'latex', 'quarto', 'typst', or 'csv'.", format), call. = FALSE)
  }

  if (!is.null(output_path)) {
    writeLines(content, output_path)
  }
  content
}

#' Format Table 1 into Publication-Grade Quarto Manuscript Syntax
#'
#' @description
#' Formats Table 1 with KaTeX/LaTeX bracketed confidence intervals, superscript
#' footnote references for LOINC lab codes, and multi-level header spans ready for direct manuscript inclusion.
#'
#' @param table1_data Result list from `generate_table1()` or a `data.frame`.
#' @param output_path Optional file path to write output (.qmd / .md).
#' @param which_table Name of table to export (`"table1"` or `"table1b"`).
#' @param caption Table caption (default: `"Baseline Demographic and Clinical Characteristics"`).
#' @param label Quarto cross-reference label (default: `"tbl-table1"`).
#' @param include_loinc_footnotes Logical; whether to generate superscript LOINC code footnotes (default `TRUE`).
#' @param loinc_map Optional named list of LOINC codes by variable name.
#' @param loinc_footnotes Optional named list or vector of LOINC codes or footnotes.
#' @param provenance_notes Optional named list mapping variable names to provenance metadata dictionaries.
#' @param include_provenance_footnotes Logical; whether to generate superscript provenance footnotes (default \code{TRUE}).
#' @param ... Additional arguments.
#' @return Formatted Quarto manuscript character string.
#' @export
table1_to_quarto <- function(table1_data,
                            output_path = NULL,
                            which_table = "table1",
                            caption = NULL,
                            label = NULL,
                            include_loinc_footnotes = TRUE,
                            loinc_map = NULL,
                            loinc_footnotes = NULL,
                            provenance_notes = NULL,
                            include_provenance_footnotes = TRUE,
                            ...) {
  df <- if (is.list(table1_data) && !is.data.frame(table1_data)) {
    if (!is.null(table1_data[[which_table]])) table1_data[[which_table]] else table1_data[[1]]
  } else {
    table1_data
  }
  df <- as.data.frame(df, stringsAsFactors = FALSE)

  cap <- if (!is.null(caption)) as.character(caption) else "Baseline Demographic and Clinical Characteristics"
  lbl <- if (!is.null(label)) as.character(label) else "tbl-table1"

  active_loincs <- list(
    albumin = c("1751-7", "2862-1"),
    alt = c("1742-6", "1743-4", "1744-2"),
    anion_gap = c("1863-0", "33037-3"),
    ast = c("1920-8", "30239-8"),
    bicarbonate = c("1963-8", "2028-9", "2026-3"),
    bun = c("3094-0", "6299-2"),
    creatinine = c("2160-0", "38483-4"),
    egfr = c("33914-3", "48642-3", "48643-1", "62238-1", "69405-9", "77147-7", "88293-6", "88294-4"),
    glucose = c("2345-7", "2339-0", "41653-7"),
    hba1c = c("4548-4", "17856-6", "17855-8", "59261-8"),
    hematocrit = c("20570-8", "4544-3", "4545-0"),
    hemoglobin = c("718-7", "59260-0"),
    ldl = c("13457-7", "2089-1", "18262-6"),
    wbc = c("26464-8", "6690-2"),
    sodium = c("2951-2", "2947-0")
  )
  if (!is.null(loinc_map)) {
    for (nm in names(loinc_map)) active_loincs[[nm]] <- loinc_map[[nm]]
  }
  if (!is.null(loinc_footnotes)) {
    for (nm in names(loinc_footnotes)) active_loincs[[nm]] <- loinc_footnotes[[nm]]
  }

  var_col <- names(df)[1]
  letters_vec <- letters
  rendered_footnotes_list <- list()
  prov <- if (is.null(provenance_notes)) list() else provenance_notes

  for (c_name in names(df)) {
    vals <- as.character(df[[c_name]])
    for (r_idx in seq_along(vals)) {
      v <- trimws(vals[r_idx])
      if (is.na(v) || v == "") next

      v <- gsub("\\s*\\+/-\\s*", " $\\\\pm$ ", v)
      v <- gsub("\\[\\s*([0-9.-]+)\\s*,\\s*([0-9.-]+)\\s*\\]", "[IQR: \\1, \\2]", v)

      if (c_name == var_col && v != "") {
        norm_v <- gsub("[^a-z0-9_]", "", tolower(v))
        matched_key <- NULL
        for (lk in names(active_loincs)) {
          norm_k <- gsub("[^a-z0-9_]", "", tolower(lk))
          if (nchar(norm_k) > 0 && (norm_v == norm_k || grepl(norm_k, norm_v, fixed = TRUE) || grepl(norm_v, norm_k, fixed = TRUE))) {
            matched_key <- lk
            break
          }
        }

        prov_meta <- NULL
        for (pk in names(prov)) {
          norm_p <- gsub("[^a-z0-9_]", "", tolower(pk))
          if (nchar(norm_p) > 0 && (norm_v == norm_p || grepl(norm_p, norm_v, fixed = TRUE) || grepl(norm_v, norm_p, fixed = TRUE))) {
            prov_meta <- prov[[pk]]
            break
          }
        }

        if (!is.null(prov_meta) && isTRUE(include_provenance_footnotes)) {
          sym <- letters_vec[((length(rendered_footnotes_list)) %% length(letters_vec)) + 1]
          parts <- character(0)
          if (!is.null(prov_meta$window)) parts <- c(parts, paste0("window=", prov_meta$window))
          if (!is.null(prov_meta$anchor)) parts <- c(parts, paste0("anchor=", prov_meta$anchor))
          if (!is.null(prov_meta$bounds)) parts <- c(parts, paste0("bounds=", prov_meta$bounds))
          if (!is.null(prov_meta$units)) parts <- c(parts, paste0("units=", prov_meta$units))
          if (!is.null(prov_meta$fill_rule)) parts <- c(parts, paste0("fill=", prov_meta$fill_rule))
          if (!is.null(prov_meta$concept_set)) parts <- c(parts, paste0("concept_set=", prov_meta$concept_set))
          txt <- if (length(parts) > 0) paste(parts, collapse = ", ") else "provenance documented"
          rendered_footnotes_list[[length(rendered_footnotes_list) + 1]] <- list(sym = sym, text = txt)
          v <- paste0(v, "^", sym)
        } else if (include_loinc_footnotes && !is.null(matched_key) && length(active_loincs[[matched_key]]) > 0) {
          sym <- letters_vec[((length(rendered_footnotes_list)) %% length(letters_vec)) + 1]
          codes_str <- paste(active_loincs[[matched_key]], collapse = ", ")
          rendered_footnotes_list[[length(rendered_footnotes_list) + 1]] <- list(sym = sym, text = paste0("LOINC ", codes_str))
          v <- paste0(v, "^", sym)
        }
      }
      vals[r_idx] <- v
    }
    df[[c_name]] <- vals
  }

  cols <- names(df)
  align_spec <- ifelse(seq_along(cols) == 1, ":---", ":---:")

  header_row <- paste0("| ", paste(cols, collapse = " | "), " |")
  divider_row <- paste0("| ", paste(align_spec, collapse = " | "), " |")

  data_rows <- apply(df, 1, function(row) {
    paste0("| ", paste(row, collapse = " | "), " |")
  })

  table_body <- paste(c(header_row, divider_row, data_rows), collapse = "\n")

  footnote_lines <- character(0)
  if (length(rendered_footnotes_list) > 0) {
    fn_parts <- sapply(rendered_footnotes_list, function(fn) paste0("^", fn$sym, " ", fn$text))
    footnote_lines <- c(footnote_lines, paste0(paste(fn_parts, collapse = "; "), "."))
  }
  footnote_lines <- c(footnote_lines, "*Note:* Continuous variables expressed as Mean $\\\\pm$ SD or Median [IQR]; categorical variables as N (%). SMD = Standardized Mean Difference.")

  footnote_block <- paste(sapply(footnote_lines, function(ln) paste0("::: {.table-footnote}\n", ln, "\n:::")), collapse = "\n")

  content <- paste0(
    "#| label: ", lbl, "\n",
    "#| tbl-cap: \"", cap, "\"\n\n",
    table_body, "\n\n",
    footnote_block, "\n"
  )

  if (!is.null(output_path)) {
    writeLines(content, output_path)
  }
  content
}


#' Format Table 1 into Native Typst Manuscript Table Syntax
#'
#' @description
#' Generates publication-ready Typst table code with `#table(columns: ...)`, bracketed
#' confidence intervals, and superscript LOINC code footnotes.
#'
#' @param table1_data Result list from `generate_table1()` or a `data.frame`.
#' @param output_path Optional file path to write output (.typ).
#' @param which_table Name of table to export (`"table1"` or `"table1b"`).
#' @param caption Table caption (default: `"Baseline Demographic and Clinical Characteristics"`).
#' @param label Typst figure label (e.g. `"tbl-baseline"`).
#' @param include_loinc_footnotes Logical; whether to generate superscript LOINC code footnotes (default `TRUE`).
#' @param loinc_map Optional named list of LOINC codes by variable name.
#' @param loinc_footnotes Optional named list or vector of LOINC codes or footnotes.
#' @param font_size Font size for table content (default: `"9pt"`).
#' @param provenance_notes Optional named list mapping variable names to provenance metadata dictionaries.
#' @param include_provenance_footnotes Logical; whether to generate superscript provenance footnotes (default \code{TRUE}).
#' @param ... Additional arguments.
#' @return Formatted Typst character string.
#' @export
table1_to_typst <- function(table1_data,
                           output_path = NULL,
                           which_table = "table1",
                           caption = NULL,
                           label = NULL,
                           include_loinc_footnotes = TRUE,
                           loinc_map = NULL,
                           loinc_footnotes = NULL,
                           font_size = "9pt",
                           provenance_notes = NULL,
                           include_provenance_footnotes = TRUE,
                           ...) {
  df <- if (is.list(table1_data) && !is.data.frame(table1_data)) {
    if (!is.null(table1_data[[which_table]])) table1_data[[which_table]] else table1_data[[1]]
  } else {
    table1_data
  }
  df <- as.data.frame(df, stringsAsFactors = FALSE)

  cap <- if (!is.null(caption)) as.character(caption) else "Baseline Demographic and Clinical Characteristics"
  lbl <- label

  active_loincs <- list(
    albumin = c("1751-7", "2862-1"),
    alt = c("1742-6", "1743-4", "1744-2"),
    anion_gap = c("1863-0", "33037-3"),
    ast = c("1920-8", "30239-8"),
    bicarbonate = c("1963-8", "2028-9", "2026-3"),
    bun = c("3094-0", "6299-2"),
    creatinine = c("2160-0", "38483-4"),
    egfr = c("33914-3", "48642-3", "48643-1", "62238-1", "69405-9", "77147-7", "88293-6", "88294-4"),
    glucose = c("2345-7", "2339-0", "41653-7"),
    hba1c = c("4548-4", "17856-6", "17855-8", "59261-8"),
    hematocrit = c("20570-8", "4544-3", "4545-0"),
    hemoglobin = c("718-7", "59260-0"),
    ldl = c("13457-7", "2089-1", "18262-6"),
    wbc = c("26464-8", "6690-2"),
    sodium = c("2951-2", "2947-0")
  )
  if (!is.null(loinc_map)) {
    for (nm in names(loinc_map)) active_loincs[[nm]] <- loinc_map[[nm]]
  }
  if (!is.null(loinc_footnotes)) {
    for (nm in names(loinc_footnotes)) active_loincs[[nm]] <- loinc_footnotes[[nm]]
  }

  var_col <- names(df)[1]
  letters_vec <- letters
  rendered_footnotes_list <- list()
  prov <- if (is.null(provenance_notes)) list() else provenance_notes

  typst_esc <- function(x) {
    s <- gsub("\\\\", "\\\\\\\\", as.character(x))
    s <- gsub('"', '\\\\"', s)
    s <- gsub("\\[", "\\\\[", s)
    s <- gsub("\\]", "\\\\]", s)
    s <- gsub("\\$", "\\\\$", s)
    s <- gsub("#", "\\\\#", s)
    s <- gsub("\\*", "\\\\*", s)
    s <- gsub("_", "\\\\_", s)
    s
  }

  num_cols <- ncol(df)
  col_widths <- sapply(seq_len(num_cols), function(i) {
    if (i == 1) "1.8fr"
    else if (i == 2 && grepl("category", tolower(names(df)[2]))) "1.2fr"
    else "1fr"
  })
  align_specs <- sapply(seq_len(num_cols), function(i) if (i == 1) "left" else "center")

  lines <- c(
    paste0("// Table 1: ", cap),
    "#figure(",
    paste0("  caption: [", cap, "],"),
    paste0("  #set text(", font_size, ")"),
    "  #table(",
    paste0("    columns: (", paste(col_widths, collapse = ", "), "),"),
    paste0("    align: (", paste(align_specs, collapse = ", "), "),"),
    "    stroke: none,",
    "    fill: (col, row) => if row == 0 { rgb(\"f0f4f8\") } else if calc.even(row) { rgb(\"fafbfc\") } else { none },",
    "    table.hline(stroke: 1.5pt),"
  )

  header_cells <- sapply(names(df), function(c_name) {
    paste0("    [*table.cell()[", typst_esc(c_name), "]*]")
  })
  lines <- c(lines, header_cells, "    table.hline(stroke: 1pt),")

  for (i in seq_len(nrow(df))) {
    row_cells <- character(num_cols)
    for (j in seq_len(num_cols)) {
      v <- df[i, j]
      if (is.na(v) || is.null(v)) {
        row_cells[j] <- "    []"
        next
      }

      s_val <- trimws(as.character(v))
      s_val <- gsub("\\s*\\+/-\\s*", " \\u00b1 ", s_val)
      s_val <- gsub("\\[\\s*([0-9.-]+)\\s*,\\s*([0-9.-]+)\\s*\\]", "[IQR: \\1, \\2]", s_val)

      if (j == 1 && s_val != "") {
        norm_v <- gsub("[^a-z0-9_]", "", tolower(s_val))
        matched_key <- NULL
        for (lk in names(active_loincs)) {
          norm_k <- gsub("[^a-z0-9_]", "", tolower(lk))
          if (nchar(norm_k) > 0 && (norm_v == norm_k || grepl(norm_k, norm_v, fixed = TRUE) || grepl(norm_v, norm_k, fixed = TRUE))) {
            matched_key <- lk
            break
          }
        }

        prov_meta <- NULL
        for (pk in names(prov)) {
          norm_p <- gsub("[^a-z0-9_]", "", tolower(pk))
          if (nchar(norm_p) > 0 && (norm_v == norm_p || grepl(norm_p, norm_v, fixed = TRUE) || grepl(norm_v, norm_p, fixed = TRUE))) {
            prov_meta <- prov[[pk]]
            break
          }
        }

        if (!is.null(prov_meta) && isTRUE(include_provenance_footnotes)) {
          sym <- letters_vec[((length(rendered_footnotes_list)) %% length(letters_vec)) + 1]
          parts <- character(0)
          if (!is.null(prov_meta$window)) parts <- c(parts, paste0("window=", prov_meta$window))
          if (!is.null(prov_meta$anchor)) parts <- c(parts, paste0("anchor=", prov_meta$anchor))
          if (!is.null(prov_meta$bounds)) parts <- c(parts, paste0("bounds=", prov_meta$bounds))
          if (!is.null(prov_meta$units)) parts <- c(parts, paste0("units=", prov_meta$units))
          if (!is.null(prov_meta$fill_rule)) parts <- c(parts, paste0("fill=", prov_meta$fill_rule))
          if (!is.null(prov_meta$concept_set)) parts <- c(parts, paste0("concept_set=", prov_meta$concept_set))
          txt <- if (length(parts) > 0) paste(parts, collapse = ", ") else "provenance documented"
          rendered_footnotes_list[[length(rendered_footnotes_list) + 1]] <- list(sym = sym, text = txt)
          cell_content <- paste0("[", typst_esc(s_val), "#super[", sym, "]]")
        } else if (include_loinc_footnotes && !is.null(matched_key) && length(active_loincs[[matched_key]]) > 0) {
          sym <- letters_vec[((length(rendered_footnotes_list)) %% length(letters_vec)) + 1]
          codes_str <- paste(active_loincs[[matched_key]], collapse = ", ")
          rendered_footnotes_list[[length(rendered_footnotes_list) + 1]] <- list(sym = sym, text = paste0("LOINC ", codes_str))
          cell_content <- paste0("[", typst_esc(s_val), "#super[", sym, "]]")
        } else {
          cell_content <- paste0("[", typst_esc(s_val), "]")
        }
      } else {
        cell_content <- paste0("[", typst_esc(s_val), "]")
      }
      row_cells[j] <- paste0("    ", cell_content)
    }
    lines <- c(lines, row_cells)
  }

  close_fig <- if (!is.null(lbl)) {
    paste0("  )\n) <", gsub("^<|>$", "", lbl), ">")
  } else {
    "  )\n)"
  }

  lines <- c(lines, "    table.hline(stroke: 1.5pt),", close_fig, "#v(3pt)", "#text(8pt, fill: rgb(\"555555\"))[")
  if (length(rendered_footnotes_list) > 0) {
    fn_parts <- sapply(rendered_footnotes_list, function(fn) paste0("#super[", fn$sym, "] ", typst_esc(fn$text)))
    lines <- c(lines, paste0("  ", paste(fn_parts, collapse = "; "), "\\\\ "))
  }
  lines <- c(lines, "  _Note:_ Values expressed as Mean \\u00b1 SD, Median [IQR], or N (%). SMD = Standardized Mean Difference.", "]")

  content <- paste(lines, collapse = "\n")
  if (!is.null(output_path)) {
    writeLines(content, output_path)
  }
  content
}


