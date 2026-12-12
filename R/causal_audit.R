# Treatment crossed with the outcome (Python: causal_audit._fold_strata), so that every fold has the same share of treated rows
# and of events in each arm. An arm with an outcome group smaller than `n_splits` is stratified as a whole.
.aipw_strata <- function(a, y, n_splits) {
  uniq <- sort(unique(y))
  bins <- if (length(uniq) > 5L) {
    findInterval(y, unique(stats::quantile(y, c(0.25, 0.5, 0.75), na.rm = TRUE)), left.open = TRUE)
  } else {
    match(y, uniq)
  }
  strata <- paste(a, bins, sep = "/")
  for (arm in 0:1) if (min(table(strata[a == arm])) < n_splits) strata[a == arm] <- as.character(arm)
  strata
}

#' Cross-fitted doubly robust average treatment effect (AIPW)
#'
#' Augmented inverse probability weighting for a binary treatment. The propensity (logistic regression) and one outcome model per
#' arm (50 boosted trees of depth 3, `xgboost`) are fitted on the other folds. The folds come from `rsample::vfold_cv()`,
#' stratified on treatment crossed with the outcome (a numeric outcome with more than 5 values is cut at its quartiles), so a rare
#' treatment or event is spread evenly over the folds.
#'
#' Python's `omop_etl.causal_audit.estimate_ate_aipw()` is the counterpart. Its nuisance models are scikit-learn's and its random
#' folds differ, so the two estimates agree within sampling error, not to the digit.
#'
#' @param df Data frame, one row per unit.
#' @param treatment_col Name of the treatment column: 0/1 or logical, no missing values.
#' @param outcome_col Name of the numeric or 0/1 outcome column.
#' @param confounder_cols Names of the confounders. Missing numbers are filled with the median; other columns are used as integer codes.
#' @param n_splits Number of folds.
#' @param random_state Seed for the folds and the trees (the caller's RNG state is restored).
#' @return A list with `ate`, `se`, `ci_low`, `ci_high`, `n` and `treated_rate`.
#' @examplesIf requireNamespace("rsample", quietly = TRUE) && requireNamespace("xgboost", quietly = TRUE)
#' set.seed(1)
#' d <- data.frame(age = rnorm(300))
#' d$treated <- rbinom(300, 1, plogis(d$age))
#' d$y <- 2 * d$treated + d$age + rnorm(300)
#' estimate_ate_aipw(d, "treated", "y", "age")$ate
#' @export
estimate_ate_aipw <- function(df, treatment_col, outcome_col, confounder_cols, n_splits = 3L, random_state = 42L) {
  for (pkg in c("rsample", "xgboost")) {
    if (!requireNamespace(pkg, quietly = TRUE)) stop("estimate_ate_aipw() needs the '", pkg, "' package.", call. = FALSE)
  }
  a <- df[[treatment_col]]
  if (!(is.numeric(a) || is.logical(a)) || anyNA(a) || !setequal(unique(as.numeric(a)), c(0, 1))) {
    stop(sprintf("treatment '%s' must be coded 0/1 with both values present and none missing", treatment_col), call. = FALSE)
  }
  a <- as.integer(a)
  y <- as.numeric(df[[outcome_col]])
  if (anyNA(y)) stop(sprintf("outcome '%s' has missing values", outcome_col), call. = FALSE)
  n <- nrow(df)
  n_splits <- as.integer(n_splits)
  if (n_splits < 2L || n < n_splits || min(table(a)) < 2L) {
    stop(sprintf("n_splits must be at least 2 and at most the number of rows, with at least 2 rows in each arm; got n_splits=%d, %d rows, %d treated",
                 n_splits, n, sum(a)), call. = FALSE)
  }
  x <- vapply(confounder_cols, function(col) {
    v <- df[[col]]
    if (is.numeric(v) || is.logical(v)) {
      v <- as.numeric(v)
      v[is.na(v)] <- stats::median(v, na.rm = TRUE)
      v
    } else {
      v <- as.character(v)
      v[is.na(v)] <- "<NA>"
      as.numeric(factor(v)) - 1
    }
  }, numeric(n))
  dim(x) <- c(n, length(confounder_cols))

  # pool = 0: the default would move a stratum under 10% of the rows, such as a rare treatment, into the others
  make_folds <- function() {
    withCallingHandlers(
      rsample::vfold_cv(data.frame(stratum = .aipw_strata(a, y, n_splits)), v = n_splits, strata = "stratum", pool = 0),
      warning = function(w) if (grepl("statistically risky", conditionMessage(w))) invokeRestart("muffleWarning")
    )
  }

  outcome_model <- function(tr, va, arm) {
    i <- tr[a[tr] == arm]
    if (length(i) < 5L) {
      warning(sprintf("Fewer than 5 %s rows in training fold; using arm mean outcome.", if (arm == 1L) "treated" else "untreated"),
              call. = FALSE)
      return(rep(mean(y[i]), length(va)))
    }
    # scikit-learn's GradientBoostingRegressor settings
    fit <- xgboost::xgb.train(
      params = list(objective = "reg:squarederror", max_depth = 3, eta = 0.1, lambda = 0, base_score = mean(y[i]), nthread = 1),
      data = xgboost::xgb.DMatrix(x[i, , drop = FALSE], label = y[i]), nrounds = 50, verbose = 0
    )
    stats::predict(fit, xgboost::xgb.DMatrix(x[va, , drop = FALSE]))
  }

  e_hat <- mu0 <- mu1 <- numeric(n)
  fit_fold <- function(split) {
    tr <- as.integer(split, data = "analysis")
    va <- as.integer(split, data = "assessment")
    # a fitted probability of 0 or 1 is expected with few treated rows and is clipped below
    beta <- suppressWarnings(stats::glm.fit(cbind(1, x[tr, , drop = FALSE]), a[tr], family = stats::binomial()))$coefficients
    beta[is.na(beta)] <- 0
    e_hat[va] <<- pmin(pmax(stats::plogis(drop(cbind(1, x[va, , drop = FALSE]) %*% beta)), 0.02), 0.98)
    mu0[va] <<- outcome_model(tr, va, 0L)
    mu1[va] <<- outcome_model(tr, va, 1L)
  }
  # xgboost draws from R's generator too
  .with_seed(as.integer(random_state), function() for (split in make_folds()$splits) fit_fold(split))

  psi <- (mu1 - mu0) + a * (y - mu1) / e_hat - (1 - a) * (y - mu0) / (1 - e_hat)
  ate <- mean(psi)
  se <- stats::sd(psi) / sqrt(n)
  list(ate = ate, se = se, ci_low = ate - 1.96 * se, ci_high = ate + 1.96 * se, n = n, treated_rate = mean(a))
}
