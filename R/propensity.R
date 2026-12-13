# SMD helpers shared with reconciliation.R. A pooled within-group SD of 0 (the covariate is constant within each group) is
# replaced by the SD of the whole sample, as cobalt::col_w_smd does (cobalt 5.1.0), so a covariate that separates the groups
# perfectly is never reported with SMD 0. Same as omop_etl.propensity._whole_sample_sd / _smd_or_inf.
.ps_whole_sample_sd <- function(x_a, x_b) {
  both <- c(as.numeric(x_a), as.numeric(x_b))
  both <- both[!is.na(both)]
  if (length(both) > 1) stats::sd(both) else 0.0
}

.ps_smd_or_inf <- function(m_a, m_b, p_sd, tol = 1e-12) {
  d <- abs(m_a - m_b)
  if (is.na(d)) return(NA_real_)
  if (d <= tol) return(0.0)
  if (is.na(p_sd) || !is.finite(p_sd) || p_sd <= tol) return(Inf)
  d / p_sd
}

# `trim` must be NULL or one number in [0, 0.5): at 0.5 or more the clipping interval is empty or a single point.
.ps_check_trim <- function(trim) {
  if (is.null(trim)) return(invisible(NULL))
  if (!is.numeric(trim) || length(trim) != 1L || is.na(trim) || !is.finite(trim) || trim < 0 || trim >= 0.5) {
    stop(sprintf("`trim` must be NULL or a number in [0, 0.5) (scores are bounded to [trim, 1 - trim]), not %s.",
                 paste(format(trim), collapse = ", ")), call. = FALSE)
  }
  invisible(NULL)
}

#' In-Engine Propensity Score and Inverse Probability of Treatment Weighting (IPTW) Module
#'
#' @description
#' Computes logistic regression propensity scores, Inverse Probability of Treatment
#' Weighting (IPTW: ATE, ATT/SMR, stabilized weights), and pre/post Standardized Mean
#' Difference (SMD) covariate balance diagnostics for comparative effectiveness studies.
#'
#' @param con Active DBI/DuckDB connection (required if `cohort_table` is a character table name).
#' @param cohort_table Character table name or `data.frame` containing cohort subjects and covariates.
#' @param target_id Integer identifier representing target (treated) cohort (`Z = 1`, default 1L).
#' @param comparator_id Integer identifier representing comparator cohort (`Z = 0`, default 2L).
#' @param covariate_cols Optional character vector of covariate column names to balance.
#'   If `NULL`, auto-detects all numeric columns excluding cohort identifiers.
#' @param treatment_col Column containing group indicators (default `"cohort_definition_id"`).
#' @param trim Optional clipping threshold for extreme propensity scores (default `0.01`).
#'   `NULL` or a number in `[0, 0.5)`; anything else is refused.
#'
#' @return An object of class `c("omop_propensity_result", "list")` containing:
#' \describe{
#'   \item{data}{`data.frame` with added columns `propensity_score` (truncated by `trim`),
#'     `propensity_score_untruncated`, `iptw_ate`, `iptw_att`, and `iptw_stabilized_ate`.}
#'   \item{balance}{`data.frame` of pre- and post-weighting SMDs and means for each covariate.}
#'   \item{coefficients}{Named numeric vector of logistic regression coefficients on the original
#'     covariate scale (the same as `glm` on the raw covariates).}
#'   \item{max_post_smd}{Numeric maximum post-weighting ATE SMD across all evaluated covariates.}
#'   \item{converged}{Whether the propensity model converged.}
#'   \item{n_truncated}{Number of scores changed by `trim`.}
#' }
#'
#' Missing covariate values are set to the column median, with a warning. A warning is also
#' given when the model does not converge or a score is 0 or 1 (separation). Scores, weights and
#' coefficients equal `WeightIt::weightit(method = "glm")` (tests/testthat/test-propensity-reference.R).
#'
#' Balance: SMD = |difference in means| / pooled SD of the unweighted groups, `sqrt((var_t + var_c) / 2)`.
#' A covariate constant within each group has a pooled SD of 0; its denominator is then the SD of the
#' whole unweighted sample, as in `cobalt::col_w_smd()`, so a perfectly separating covariate is never
#' reported as balanced. `target_id` equal to `comparator_id`, a group with no rows, and an
#' out-of-range `trim` are refused.
#' @export
generate_propensity_weights <- function(con = NULL,
                                        cohort_table = "cohort",
                                        target_id = 1L,
                                        comparator_id = 2L,
                                        covariate_cols = NULL,
                                        treatment_col = "cohort_definition_id",
                                        trim = 0.01) {
  if (identical(as.character(target_id), as.character(comparator_id))) {
    stop(sprintf("`target_id` and `comparator_id` must differ (both are %s).", target_id), call. = FALSE)
  }
  .ps_check_trim(trim)
  if (is.character(cohort_table)) {
    if (is.null(con)) {
      stop("Must provide active DBI connection `con` when `cohort_table` is a string table name.")
    }
    sql <- sprintf(
      "SELECT * FROM %s WHERE %s IN (%d, %d)",
      cohort_table, treatment_col, as.integer(target_id), as.integer(comparator_id)
    )
    df <- DBI::dbGetQuery(con, sql)
  } else if (is.data.frame(cohort_table)) {
    df <- cohort_table[cohort_table[[treatment_col]] %in% c(target_id, comparator_id), , drop = FALSE]
  } else {
    stop("`cohort_table` must be a character table name or a data.frame.")
  }

  if (nrow(df) == 0) {
    stop(sprintf("No rows found matching %s in (%s, %s).", treatment_col, target_id, comparator_id))
  }

  df[[".treatment_z"]] <- as.integer(df[[treatment_col]] == target_id)
  z <- df[[".treatment_z"]]
  n_target <- sum(z == 1L)
  n_comp <- sum(z == 0L)
  if (n_target == 0L || n_comp == 0L) {
    stop(sprintf("The propensity model needs both groups: %d rows have %s = %s (target) and %d have %s = %s (comparator).",
                 n_target, treatment_col, target_id, n_comp, treatment_col, comparator_id), call. = FALSE)
  }

  if (is.null(covariate_cols)) {
    exclude_cols <- c(
      treatment_col, ".treatment_z", "cohort_definition_id", "subject_id",
      "person_id", "cohort_start_date", "cohort_end_date", "visit_occurrence_id",
      "propensity_score", "iptw_ate", "iptw_att", "iptw_stabilized_ate", "propensity_score_untruncated"
    )
    covariate_cols <- names(df)[sapply(df, is.numeric) & !(names(df) %in% exclude_cols)]
  }

  if (length(covariate_cols) == 0) {
    stop("No valid numeric covariate columns found or specified for propensity modeling.")
  }

  # Prepare covariate matrix with median imputation for missing values
  X_df <- data.frame(row.names = seq_len(nrow(df)))
  imputed <- integer(0)
  for (col in covariate_cols) {
    vals <- as.numeric(df[[col]])
    if (all(is.na(vals))) {
      med <- 0.0
    } else {
      med <- stats::median(vals, na.rm = TRUE)
    }
    if (anyNA(vals)) imputed[col] <- sum(is.na(vals))
    vals[is.na(vals)] <- med
    X_df[[col]] <- vals
  }
  if (length(imputed) > 0) {
    warning(sprintf("Missing covariate values were set to the column median before fitting the propensity model: %s. Median imputation assumes the values are missing at random; consider a missingness indicator.",
                    paste(sprintf("%s (%d)", names(imputed), imputed), collapse = ", ")), call. = FALSE)
  }

  # Scale covariates for numerical stability in logistic regression
  X_scaled <- as.data.frame(scale(X_df))
  # Handle zero-variance columns in scale()
  for (col in names(X_scaled)) {
    if (any(is.nan(X_scaled[[col]]))) {
      X_scaled[[col]] <- 0.0
    }
  }

  fit_df <- cbind(z_outcome = z, X_scaled)
  fit <- suppressWarnings(stats::glm(z_outcome ~ ., data = fit_df, family = stats::binomial(),
                                     control = stats::glm.control(epsilon = 1e-10, maxit = 100)))

  eta <- stats::predict(fit, type = "link")
  eta <- pmin(pmax(eta, -30.0), 30.0)
  e_raw <- as.numeric(1.0 / (1.0 + exp(-eta)))
  if (!isTRUE(fit$converged) || any(e_raw < 1e-8) || any(e_raw > 1 - 1e-8)) {
    warning("The propensity model did not converge or gives scores of 0 or 1: the covariates separate the groups completely or almost completely. Weights are unreliable; drop or combine the separating covariates, or restrict the cohort to the region of overlap.", call. = FALSE)
  }

  # `trim` truncates (bounds) the scores; no subject is dropped. Truncation changes the weights,
  # so it changes the estimand slightly: the number of truncated scores is in `n_truncated`.
  if (!is.null(trim) && trim > 0) {
    e <- pmin(pmax(e_raw, trim), 1.0 - trim)
  } else {
    e <- pmin(pmax(e_raw, 1e-6), 1.0 - 1e-6)
  }
  n_truncated <- sum(e != e_raw)
  df[["propensity_score_untruncated"]] <- e_raw

  # Compute IPTW weights
  ate <- (z / e) + ((1.0 - z) / (1.0 - e))
  att <- z + (1.0 - z) * (e / (1.0 - e))
  z_mean <- mean(z)
  stab_ate <- (z * z_mean / e) + ((1.0 - z) * (1.0 - z_mean) / (1.0 - e))

  df[["propensity_score"]] <- e
  df[["iptw_ate"]] <- ate
  df[["iptw_att"]] <- att
  df[["iptw_stabilized_ate"]] <- stab_ate

  # Calculate SMD balance table
  balance_rows <- list()
  tgt_idx <- which(z == 1)
  cmp_idx <- which(z == 0)

  calc_smd_internal <- function(x_t, x_c, w_t = NULL, w_c = NULL, base_pooled_sd = NULL) {
    if (is.null(w_t)) {
      m_t <- mean(x_t)
      v_t <- if (length(x_t) > 1) stats::var(x_t) else 0.0
    } else {
      s_wt <- sum(w_t)
      m_t <- if (s_wt > 0) sum(w_t * x_t) / s_wt else 0.0
      v_t <- 0.0
    }

    if (is.null(w_c)) {
      m_c <- mean(x_c)
      v_c <- if (length(x_c) > 1) stats::var(x_c) else 0.0
    } else {
      s_wc <- sum(w_c)
      m_c <- if (s_wc > 0) sum(w_c * x_c) / s_wc else 0.0
      v_c <- 0.0
    }

    if (is.null(base_pooled_sd)) {
      p_var <- (v_t + v_c) / 2.0
      p_sd <- if (p_var > 0) sqrt(p_var) else 0.0
      if (p_sd <= 1e-12) p_sd <- .ps_whole_sample_sd(x_t, x_c)
    } else {
      p_sd <- base_pooled_sd
    }

    smd_val <- .ps_smd_or_inf(m_t, m_c, p_sd)
    list(smd = smd_val, m_t = m_t, m_c = m_c, p_sd = p_sd)
  }

  for (col in covariate_cols) {
    vals_t <- X_df[[col]][tgt_idx]
    vals_c <- X_df[[col]][cmp_idx]

    w_t_ate <- ate[tgt_idx]
    w_c_ate <- ate[cmp_idx]
    w_t_att <- att[tgt_idx]
    w_c_att <- att[cmp_idx]

    # Pre-weighting SMD
    pre <- calc_smd_internal(vals_t, vals_c)
    # Post-weighting ATE SMD
    post_ate <- calc_smd_internal(vals_t, vals_c, w_t = w_t_ate, w_c = w_c_ate, base_pooled_sd = pre$p_sd)
    # Post-weighting ATT SMD
    post_att <- calc_smd_internal(vals_t, vals_c, w_t = w_t_att, w_c = w_c_att, base_pooled_sd = pre$p_sd)

    balance_rows[[length(balance_rows) + 1]] <- data.frame(
      covariate = col,
      pre_smd = pre$smd,
      post_smd_ate = post_ate$smd,
      post_smd_att = post_att$smd,
      mean_target_pre = pre$m_t,
      mean_comparator_pre = pre$m_c,
      mean_target_post_ate = post_ate$m_t,
      mean_comparator_post_ate = post_ate$m_c,
      stringsAsFactors = FALSE
    )
  }

  balance_df <- do.call(rbind, balance_rows)
  max_post_smd <- if (nrow(balance_df) > 0) max(balance_df$post_smd_ate, na.rm = TRUE) else 0.0

  df[[".treatment_z"]] <- NULL

  # Coefficients on the original covariate scale (the same as glm on the raw covariates)
  sc_coef <- stats::coef(fit)
  ctr <- attr(scale(X_df), "scaled:center")
  sds <- attr(scale(X_df), "scaled:scale")
  slope <- sc_coef[-1] / sds
  slope[!is.finite(slope)] <- NA_real_
  raw_coef <- c(`(Intercept)` = unname(sc_coef[1] - sum((slope * ctr)[is.finite(slope)])), slope)
  names(raw_coef) <- c("(Intercept)", covariate_cols)

  res <- list(
    data = df,
    balance = balance_df,
    coefficients = raw_coef,
    max_post_smd = max_post_smd,
    converged = isTRUE(fit$converged),
    n_truncated = n_truncated
  )
  class(res) <- c("omop_propensity_result", "list")
  res
}

#' Weight and Overlap Diagnostics for Propensity Weights
#'
#' @description
#' One row per weight column and treatment group (1 = treated, 0 = comparator): `n`,
#' `sum_weights`, `ess` (Kish effective sample size, (sum w)^2 / sum w^2), `min_weight`,
#' `p50_weight`, `p99_weight`, `max_weight`, `max_weight_share` (largest weight / sum of
#' weights), the group's propensity-score range, and `share_outside_other_range` (the share of
#' the group whose score lies outside the other group's range). Same as the Python
#' `omop_etl.propensity.weight_diagnostics()`.
#'
#' @param df Data frame with the treatment indicator, weights and propensity score.
#' @param treatment_col 0/1 (or logical) treatment column.
#' @param weight_cols Weight columns to describe (those present are used).
#' @param propensity_score_col Propensity score column.
#' @return A data.frame.
#' @export
weight_diagnostics <- function(df, treatment_col = "treatment",
                               weight_cols = c("iptw_ate", "iptw_att", "iptw_stabilized_ate"),
                               propensity_score_col = "propensity_score") {
  tr <- as.integer(df[[treatment_col]])
  ps <- if (propensity_score_col %in% names(df)) as.numeric(df[[propensity_score_col]]) else rep(NA_real_, nrow(df))
  rng <- lapply(c(`0` = 0L, `1` = 1L), function(g) if (any(tr == g)) range(ps[tr == g], na.rm = TRUE) else c(NA_real_, NA_real_))
  rows <- list()
  for (col in intersect(weight_cols, names(df))) {
    w_all <- as.numeric(df[[col]])
    for (g in c(1L, 0L)) {
      w <- w_all[tr == g]
      if (length(w) == 0) next
      other <- rng[[as.character(1L - g)]]
      p <- ps[tr == g]
      s <- sum(w)
      rows[[length(rows) + 1]] <- data.frame(
        weight = col, group = g, n = length(w), sum_weights = s,
        ess = if (sum(w^2) > 0) s^2 / sum(w^2) else 0,
        min_weight = min(w), p50_weight = stats::median(w),
        p99_weight = unname(stats::quantile(w, 0.99, type = 7)), max_weight = max(w),
        max_weight_share = if (s > 0) max(w) / s else NA_real_,
        ps_min = rng[[as.character(g)]][1], ps_max = rng[[as.character(g)]][2],
        share_outside_other_range = if (all(is.finite(other))) mean(p < other[1] | p > other[2]) else NA_real_,
        stringsAsFactors = FALSE)
    }
  }
  if (length(rows) == 0) return(data.frame())
  do.call(rbind, rows)
}

#' 1:k Nearest-Neighbor Caliper Matching on Propensity Scores
#'
#' @description
#' Greedy nearest-neighbor matching on the logit of the propensity score within a caliper, as
#' `MatchIt::matchit(method = "nearest")`. Treated units are matched in `order` (`"largest"`
#' propensity score first by default, as MatchIt; ties by row position), so the result does not
#' depend on how the rows are sorted. Without replacement, matching runs in `ratio` rounds; with
#' replacement each treated unit takes its `ratio` nearest controls. Treated units with no control
#' inside the caliper are dropped, which changes the estimand to the ATT of the matched treated
#' units (`attr(matched_data, "n_treated_unmatched")`).
#'
#' @param df Data frame containing propensity scores and treatment indicators.
#' @param propensity_score_col Column name holding estimated propensity scores.
#' @param treatment_col Binary indicator column (1 = target/treated, 0 = comparator/control).
#' @param caliper Caliper in standard deviations of logit(PS) over all units (default 0.2); `NULL` for none.
#' @param ratio Number of comparator subjects to match per target subject (default 1L).
#' @param replacement Match controls with replacement (default `FALSE`).
#' @param order `"largest"`, `"smallest"` or `"data"` (row order).
#'
#' @return A list with `matched_data` (matched rows with `matched` and `match_weight`, MatchIt's
#'   weights) and `pairs` (pairing ledger with `round`).
#' @export
match_nearest_neighbor <- function(df,
                                   propensity_score_col = "propensity_score",
                                   treatment_col = "treatment",
                                   caliper = 0.2,
                                   ratio = 1L,
                                   replacement = FALSE,
                                   order = c("largest", "smallest", "data")) {
  order <- match.arg(order)
  for (col in c(propensity_score_col, treatment_col)) {
    if (!col %in% names(df)) stop(sprintf("Column '%s' not found in df.", col), call. = FALSE)
  }
  ratio <- as.integer(ratio)
  if (ratio < 1L) stop("`ratio` must be at least 1.", call. = FALSE)
  ps <- suppressWarnings(as.numeric(df[[propensity_score_col]]))
  if (any(!is.finite(ps))) stop(sprintf("'%s' has missing or non-finite propensity scores.", propensity_score_col), call. = FALSE)
  tr <- df[[treatment_col]]
  if (anyNA(tr) || !all(tr %in% c(0, 1))) stop(sprintf("'%s' must hold only 0 and 1.", treatment_col), call. = FALSE)
  t_pos <- which(tr == 1)
  c_pos <- which(tr == 0)
  empty <- df[0, , drop = FALSE]
  if (length(t_pos) == 0 || length(c_pos) == 0) {
    return(list(matched_data = empty, pairs = data.frame()))
  }
  ps <- pmin(pmax(ps, 1e-6), 1 - 1e-6)
  lg <- log(ps / (1 - ps))
  sdl <- if (length(lg) > 1) stats::sd(lg) else 0
  cal <- if (is.null(caliper)) Inf else if (sdl > 1e-12) caliper * sdl else caliper
  t_order <- switch(order,
                    largest = t_pos[base::order(-lg[t_pos], seq_along(t_pos))],
                    smallest = t_pos[base::order(lg[t_pos], seq_along(t_pos))],
                    data = t_pos)
  key <- as.character(t_order)
  matches <- stats::setNames(vector("list", length(t_order)), key)
  for (k in key) matches[[k]] <- data.frame(control = integer(0), dist = numeric(0), round = integer(0))
  if (isTRUE(replacement)) {
    for (i in t_order) {
      d <- abs(lg[c_pos] - lg[i])
      ok <- which(d <= cal)
      sel <- utils::head(ok[base::order(d[ok], ok)], ratio)
      matches[[as.character(i)]] <- data.frame(control = c_pos[sel], dist = d[sel], round = rep(1L, length(sel)))
    }
  } else {
    free <- rep(TRUE, length(c_pos))
    for (rnd in seq_len(ratio)) {
      for (i in t_order) {
        m <- matches[[as.character(i)]]
        if (nrow(m) != rnd - 1L) next
        d <- ifelse(free, abs(lg[c_pos] - lg[i]), Inf)
        j <- which.min(d)
        if (!is.finite(d[j]) || d[j] > cal) next
        free[j] <- FALSE
        matches[[as.character(i)]] <- rbind(m, data.frame(control = c_pos[j], dist = d[j], round = rnd))
      }
    }
  }
  w <- numeric(nrow(df))
  pair_rows <- list()
  sub <- 0L
  for (i in t_order) {
    m <- matches[[as.character(i)]]
    if (nrow(m) == 0) next
    sub <- sub + 1L
    w[i] <- 1
    for (r in seq_len(nrow(m))) w[m$control[r]] <- w[m$control[r]] + 1 / nrow(m)
    pair_rows[[length(pair_rows) + 1]] <- data.frame(subclass_id = sub, target_row = i, control_row = m$control,
                                                     logit_distance = m$dist, round = m$round)
  }
  cw <- w[c_pos]
  if (sum(cw) > 0) w[c_pos] <- cw * (sum(cw > 0) / sum(cw))
  keep <- which(w > 0)
  matched_df <- df[keep, , drop = FALSE]
  matched_df$matched <- rep(1L, length(keep))
  matched_df$match_weight <- w[keep]
  n_unmatched <- sum(vapply(matches, nrow, integer(1)) == 0)
  attr(matched_df, "n_treated_unmatched") <- n_unmatched
  attr(matched_df, "caliper_logit") <- cal
  if (n_unmatched > 0) {
    warning(sprintf(paste0("%d of %d treated subjects had no control within the caliper and were dropped: the estimand is now ",
                           "the effect in the matched treated (ATM), not the ATT of every treated subject. Report the number ",
                           "dropped, widen the caliper, or use weighting."), n_unmatched, length(matches)), call. = FALSE)
  }
  pairs_df <- if (length(pair_rows) > 0) do.call(rbind, pair_rows) else data.frame()
  list(matched_data = matched_df, pairs = pairs_df)
}

#' Consortium Causal Inference Propensity Engine
#'
#' @description
#' Supports 1:k nearest-neighbor caliper matching and IPTW weighting for observational cohorts.
#'
#' @param con Active DBI connection (required if `cohort_table` is a string table name).
#' @param cohort_table Character table name or `data.frame`.
#' @param exposure_col Column indicating treatment (1 = target, 0 = comparator).
#' @param covariate_cols Optional character vector of covariate column names to balance.
#' @param method Adjustment method: 'matching' (1:k caliper matching) or 'iptw' (IPTW weighting).
#' @param caliper Caliper distance in units of SD of logit(PS) (default 0.2).
#' @param ratio Ratio for 1:k matching (default 1L).
#' @param trim Trimming threshold for extreme propensity scores (default 0.01).
#'
#' @return An object of class `c("omop_propensity_result", "list")`.
#' @export
consortium_propensity_score <- function(con = NULL,
                                        cohort_table = "cohort",
                                        exposure_col = "treatment",
                                        covariate_cols = NULL,
                                        method = "matching",
                                        caliper = 0.2,
                                        ratio = 1L,
                                        trim = 0.01) {
  if (is.character(cohort_table)) {
    if (is.null(con)) {
      stop("Must provide active DBI connection `con` when `cohort_table` is a character table name.")
    }
    df <- DBI::dbGetQuery(con, sprintf("SELECT * FROM %s", cohort_table))
  } else if (is.data.frame(cohort_table)) {
    df <- as.data.frame(cohort_table)
  } else {
    stop("`cohort_table` must be a character table name or data.frame.")
  }

  if (!exposure_col %in% names(df)) {
    stop(sprintf("Exposure column '%s' not found in cohort.", exposure_col))
  }
  .ps_check_trim(trim)

  iptw_res <- generate_propensity_weights(
    con = NULL,
    cohort_table = df,
    target_id = 1L,
    comparator_id = 0L,
    covariate_cols = covariate_cols,
    treatment_col = exposure_col,
    trim = trim
  )

  if (tolower(method) == "iptw") {
    return(iptw_res)
  }

  # Matching method
  scored_df <- iptw_res$data
  covs <- if (!is.null(covariate_cols)) covariate_cols else iptw_res$balance$covariate

  match_res <- match_nearest_neighbor(
    scored_df,
    propensity_score_col = "propensity_score",
    treatment_col = exposure_col,
    caliper = caliper,
    ratio = ratio
  )

  matched_df <- match_res$matched_data
  if (nrow(matched_df) == 0) {
    res <- list(
      data = matched_df,
      balance = iptw_res$balance,
      coefficients = iptw_res$coefficients,
      max_post_smd = 1.0,
      converged = FALSE
    )
    class(res) <- c("omop_propensity_result", "list")
    return(res)
  }

  tgt_m <- matched_df[matched_df[[exposure_col]] == 1, , drop = FALSE]
  cmp_m <- matched_df[matched_df[[exposure_col]] == 0, , drop = FALSE]

  bal_rows <- list()
  for (col in covs) {
    x_t <- as.numeric(tgt_m[[col]])
    x_c <- as.numeric(cmp_m[[col]])

    m_t <- mean(x_t, na.rm = TRUE)
    m_c <- mean(x_c, na.rm = TRUE)
    v_t <- if (length(x_t) > 1) stats::var(x_t, na.rm = TRUE) else 0.0
    v_c <- if (length(x_c) > 1) stats::var(x_c, na.rm = TRUE) else 0.0

    p_sd <- sqrt((v_t + v_c) / 2.0)
    if (!is.na(p_sd) && p_sd <= 1e-12) p_sd <- .ps_whole_sample_sd(x_t, x_c)
    post_smd <- .ps_smd_or_inf(m_t, m_c, p_sd)

    pre_row <- iptw_res$balance[iptw_res$balance$covariate == col, ]
    pre_smd <- if (nrow(pre_row) > 0) pre_row$pre_smd[1] else 0.0

    bal_rows[[length(bal_rows) + 1]] <- data.frame(
      covariate = col,
      pre_smd = round(pre_smd, 4),
      post_smd = round(post_smd, 4),
      balanced = as.logical(post_smd < 0.10),
      mean_target_matched = round(m_t, 4),
      mean_comparator_matched = round(m_c, 4),
      stringsAsFactors = FALSE
    )
  }

  bal_df <- do.call(rbind, bal_rows)
  max_post_smd <- if (nrow(bal_df) > 0) max(bal_df$post_smd, na.rm = TRUE) else 0.0

  res <- list(
    data = matched_df,
    balance = bal_df,
    coefficients = iptw_res$coefficients,
    max_post_smd = max_post_smd,
    converged = TRUE
  )
  class(res) <- c("omop_propensity_result", "list")
  res
}

#' Generate SVG Love Plot for Covariate Balance
#'
#' @description
#' Generates an SVG Love Plot visualizing pre- and post-adjustment Standardized Mean Differences (SMDs)
#' against the clinical 0.10 balance threshold.
#'
#' @param balance_df Covariate balance data frame from `consortium_propensity_score` or `generate_propensity_weights`.
#' @param threshold Numerical threshold for acceptable balance (default 0.10).
#' @param title Chart title.
#' @param output_path Optional path to write the SVG file.
#'
#' @return Standalone SVG string.
#' @export
plot_love_plot <- function(balance_df,
                           threshold = 0.10,
                           title = "Covariate Balance (Love Plot)",
                           output_path = NULL) {
  df <- as.data.frame(balance_df)
  if (!"post_smd" %in% names(df) && "post_smd_ate" %in% names(df)) {
    df$post_smd <- df$post_smd_ate
  }

  covariates <- as.character(df$covariate)
  n <- length(covariates)
  height <- max(300, 40 * n + 100)
  width <- 650

  finite_smd <- suppressWarnings(as.numeric(c(df$pre_smd, df$post_smd)))
  finite_smd <- finite_smd[is.finite(finite_smd)]
  max_smd <- max(0.40, if (length(finite_smd)) max(finite_smd) * 1.1 else 0)
  margin_left <- 180
  margin_right <- 50
  margin_top <- 60
  margin_bottom <- 50
  plot_width <- width - margin_left - margin_right
  plot_height <- height - margin_top - margin_bottom

  x_scale <- function(val) {
    margin_left + (min(val, max_smd) / max_smd) * plot_width
  }
  y_scale <- function(idx) {
    margin_top + (idx - 0.5) * (plot_height / max(1, n))
  }

  thresh_x <- x_scale(threshold)

  svg_elements <- c(
    sprintf('<svg xmlns="http://www.w3.org/2000/svg" width="%d" height="%d" viewBox="0 0 %d %d" style="background-color: #ffffff; font-family: -apple-system, BlinkMacSystemFont, \'Segoe UI\', Roboto, sans-serif;">', width, height, width, height),
    sprintf('<text x="%f" y="35" text-anchor="middle" font-size="16" font-weight="600" fill="#2d3748">%s</text>', width / 2, title),
    sprintf('<rect x="%d" y="%d" width="%d" height="%d" fill="#f8fafc" stroke="#e2e8f0" />', margin_left, margin_top, plot_width, plot_height),
    sprintf('<line x1="%f" y1="%d" x2="%f" y2="%d" stroke="#e53e3e" stroke-width="1.5" stroke-dasharray="4,4" />', thresh_x, margin_top, thresh_x, margin_top + plot_height),
    sprintf('<text x="%f" y="%d" text-anchor="middle" font-size="11" fill="#e53e3e" font-weight="600">Threshold (%s)</text>', thresh_x, margin_top - 8, threshold),
    sprintf('<circle cx="%d" cy="%d" r="5" fill="#a0aec0" />', margin_left + 20, margin_top - 20),
    sprintf('<text x="%d" y="%d" font-size="11" fill="#4a5568">Unadjusted (Pre-Match)</text>', margin_left + 30, margin_top - 16),
    sprintf('<circle cx="%d" cy="%d" r="5" fill="#3182ce" />', margin_left + 180, margin_top - 20),
    sprintf('<text x="%d" y="%d" font-size="11" fill="#4a5568">Adjusted (Post-Match)</text>', margin_left + 190, margin_top - 16)
  )

  for (i in seq_along(covariates)) {
    y <- y_scale(i)
    cov_name <- covariates[i]
    pre_val <- as.numeric(df$pre_smd[i])
    post_val <- as.numeric(df$post_smd[i])

    x_pre <- x_scale(pre_val)
    x_post <- x_scale(post_val)

    svg_elements <- c(
      svg_elements,
      sprintf('<text x="%d" y="%f" text-anchor="end" font-size="12" fill="#2d3748">%s</text>', margin_left - 10, y + 4, cov_name),
      sprintf('<line x1="%f" y1="%f" x2="%f" y2="%f" stroke="#cbd5e0" stroke-width="1.5" />', x_pre, y, x_post, y),
      sprintf('<circle cx="%f" cy="%f" r="5" fill="#a0aec0" stroke="#718096" stroke-width="1" />', x_pre, y),
      sprintf('<circle cx="%f" cy="%f" r="5.5" fill="#3182ce" stroke="#2b6cb0" stroke-width="1" />', x_post, y)
    )
  }

  svg_elements <- c(
    svg_elements,
    sprintf('<text x="%f" y="%d" text-anchor="middle" font-size="12" fill="#4a5568">Absolute Standardized Mean Difference (SMD)</text>', margin_left + plot_width / 2, height - 15),
    '</svg>'
  )

  svg_content <- paste(svg_elements, collapse = "\n")
  if (!is.null(output_path)) {
    writeLines(svg_content, output_path)
  }
  svg_content
}
