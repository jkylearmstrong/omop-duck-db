# The confidence level as text for labels: 0.95 -> "95", 0.975 -> "97.5". Same as survival._level_text.
.surv_level_text <- function(conf_level) {
  if (is.null(conf_level)) conf_level <- 0.95
  format(round(100 * conf_level, 6), trim = TRUE, drop0trailing = TRUE)
}

# Two-sided standard-normal critical value for a (1 - alpha) confidence interval.
.surv_z_critical <- function(alpha) {
  if (!is.numeric(alpha) || length(alpha) != 1L || is.na(alpha) || alpha <= 0 || alpha >= 1) {
    stop("`alpha` must be a single number strictly between 0 and 1.", call. = FALSE)
  }
  stats::qnorm(1 - alpha / 2)
}

# Follow-up times and status codes, refusing what would otherwise be dropped or miscounted
# without a word: missing or non-finite times, negative times, missing or non-integer
# status, and status codes outside `allowed`.
.surv_validated_time_status <- function(df, time_col, status_col, allowed) {
  for (cc in c(time_col, status_col)) {
    if (!cc %in% names(df)) stop(sprintf("Column '%s' not found.", cc), call. = FALSE)
  }
  times <- suppressWarnings(as.numeric(df[[time_col]]))
  bad <- !is.finite(times)
  if (any(bad)) {
    stop(sprintf("%d row(s) have a missing or non-finite follow-up time in '%s'.", sum(bad), time_col), call. = FALSE)
  }
  if (any(times < 0)) {
    stop(sprintf("%d row(s) have a negative follow-up time in '%s'; follow-up must start at 0 (time zero) or later.",
                 sum(times < 0), time_col), call. = FALSE)
  }
  raw <- df[[status_col]]
  if (is.logical(raw)) raw <- as.integer(raw)
  raw <- suppressWarnings(as.numeric(as.character(raw)))
  if (any(!is.finite(raw)) || any(raw != round(raw))) {
    stop(sprintf("Status column '%s' must hold whole-number codes with no missing values.", status_col), call. = FALSE)
  }
  statuses <- as.integer(raw)
  other <- sort(setdiff(unique(statuses), allowed))
  if (length(other) > 0) {
    stop(sprintf("Status column '%s' has unsupported code(s) %s; allowed: %s.", status_col,
                 paste(other, collapse = ", "), paste(sort(unique(allowed)), collapse = ", ")), call. = FALSE)
  }
  list(times = times, statuses = statuses)
}

# Infinitesimal-jackknife standard errors of the two Aalen-Johansen CIFs (status 1 and 2) at
# each `grid` time. Subjects with the same time and status have the same influence, so the sum
# runs over those groups. Matches survival::survfit on multi-state data. Same as the Python
# omop_etl.survival._aalen_johansen_se.
.surv_aj_se <- function(times, statuses, grid) {
  u <- as.numeric(grid)
  m <- length(u)
  Y <- vapply(u, function(x) sum(times >= x), numeric(1))
  d1 <- vapply(u, function(x) sum(times == x & statuses == 1L), numeric(1))
  d2 <- vapply(u, function(x) sum(times == x & statuses == 2L), numeric(1))
  d <- d1 + d2
  Ys <- ifelse(Y > 0, Y, 1)
  S <- cumprod(ifelse(Y > 0, 1 - d / Ys, 1))
  Sm <- c(1, S[-m])
  den <- Y - d
  dens <- ifelse(den > 0, den, 1)
  key <- paste(times, statuses)
  grp <- !duplicated(key)
  tg <- times[grp]
  sg <- statuses[grp]
  ng <- as.numeric(table(factor(key, levels = key[grp])))
  out <- vector("list", 2)
  for (k in 1:2) {
    dk <- if (k == 1) d1 else d2
    lam <- dk / Ys
    v <- numeric(m)
    for (g in seq_along(tg)) {
      Yg <- as.numeric(u <= tg[g])
      at <- as.numeric(u == tg[g])
      dMk <- at * (sg[g] == k) - Yg * dk / Ys
      dM <- at * (sg[g] > 0) - Yg * d / Ys
      r <- ifelse(den > 0, dM / dens, 0)
      ifs_minus <- -Sm * c(0, cumsum(r)[-m])
      IF <- cumsum(Sm * dMk / Ys + lam * ifs_minus)
      v <- v + ng[g] * IF^2
    }
    out[[k]] <- sqrt(v)
  }
  out
}

# Log-transformed interval f * exp(+-z se / f), clipped to [0, 1]; (0, 0) where f is 0.
.surv_log_ci <- function(f, se, z) {
  pos <- f > 0
  w <- ifelse(pos, z * se / ifelse(pos, f, 1), 0)
  list(lower = ifelse(pos, pmin(pmax(f * exp(-w), 0), 1), 0),
       upper = ifelse(pos, pmin(pmax(f * exp(w), 0), 1), 0))
}

# Fine-Gray model with one covariate z, as cmprsk::crr: list(beta, se = crr's sandwich SE,
# se_model). Subjects with the same time, status and covariate are grouped. Returns beta 0 and
# NA standard errors when z does not vary or there is no primary event. Mirrors the Python
# omop_etl.survival._fine_gray_fit.
.surv_fine_gray_fit <- function(times, statuses, z, ev, cr, tol = 1e-12, max_iter = 100L) {
  key <- paste(times, statuses, z)
  first <- !duplicated(key)
  tg <- times[first]
  sg <- statuses[first]
  zg <- as.numeric(z[first])
  ng <- as.numeric(table(factor(key, levels = key[first])))
  evt <- sort(unique(tg[sg == ev]))
  none <- list(beta = 0, se = NA_real_, se_model = NA_real_)
  if (length(evt) == 0 || length(unique(zg)) < 2) return(none)
  ut <- sort(unique(tg))
  at_risk <- vapply(ut, function(u) sum(ng[tg >= u]), numeric(1))
  n_cens <- vapply(ut, function(u) sum(ng[tg == u & sg == 0]), numeric(1))
  G <- cumprod(1 - n_cens / at_risk)
  g_minus <- function(x) {
    i <- findInterval(x, ut, left.open = TRUE)
    ifelse(i > 0, G[pmax(i, 1)], 1)
  }
  comp <- sg == cr
  W <- outer(evt, tg, function(t, x) as.numeric(x >= t))
  later <- outer(evt, tg, function(t, x) x < t) & matrix(comp, length(evt), length(tg), byrow = TRUE)
  ratio <- outer(g_minus(evt), g_minus(tg), "/")
  W[later] <- ratio[later]
  is_ev <- outer(evt, tg, function(t, x) x == t) & matrix(sg == ev, length(evt), length(tg), byrow = TRUE)
  D <- as.numeric(is_ev %*% ng)
  Zd <- as.numeric(is_ev %*% (ng * zg))
  sums <- function(beta) {
    e <- exp(beta * zg)
    list(e = e, S0 = as.numeric(W %*% (ng * e)), S1 = as.numeric(W %*% (ng * e * zg)),
         S2 = as.numeric(W %*% (ng * e * zg * zg)))
  }
  beta <- 0
  for (it in seq_len(max_iter)) {
    s <- sums(beta)
    info <- sum(D * (s$S2 / s$S0 - (s$S1 / s$S0)^2))
    if (info <= 0) return(none)
    step <- sum(Zd - D * s$S1 / s$S0) / info
    beta <- beta + step
    if (abs(step) < tol) break
  }
  s <- sums(beta)
  zbar <- s$S1 / s$S0
  info <- sum(D * (s$S2 / s$S0 - zbar^2))
  dL <- D / s$S0
  zdiff <- outer(zbar, zg, function(a, b) b - a)
  eta <- colSums(zdiff * (is_ev - W * matrix(s$e, length(evt), length(tg), byrow = TRUE) * dL))
  A <- zdiff * W * matrix(s$e * ng * comp, length(evt), length(tg), byrow = TRUE) * dL
  psi <- numeric(length(tg))
  for (u in sort(unique(tg[sg == 0]))) {
    pi_u <- sum(ng[tg >= u])
    q <- sum(A[evt >= u, tg < u, drop = FALSE])
    dlc <- sum(ng[tg == u & sg == 0]) / pi_u
    psi <- psi + (q / pi_u) * (as.numeric(tg == u & sg == 0) - (tg >= u) * dlc)
  }
  list(beta = beta, se = sqrt(sum(ng * (eta + psi)^2)) / info, se_model = 1 / sqrt(info))
}

.surv_input_df <- function(df_or_list) {
  if (is.list(df_or_list) && !is.data.frame(df_or_list) && "data" %in% names(df_or_list)) {
    df_or_list$data
  } else if (is.data.frame(df_or_list)) {
    df_or_list
  } else {
    stop("`df_or_list` must be a data.frame or a list with a `$data` element.", call. = FALSE)
  }
}

.surv_detect_col <- function(df, candidates, what) {
  matched <- intersect(candidates, names(df))
  if (length(matched) == 0) stop(sprintf("Could not auto-detect %s column.", what), call. = FALSE)
  matched[1]
}

#' Kaplan-Meier Survival and Fine-Gray Competing Risks Cumulative Incidence (CIF) Estimator
#'
#' @description
#' Estimates non-parametric Kaplan-Meier survival curves, Greenwood standard errors,
#' confidence intervals, and cause-specific Aalen-Johansen / Fine-Gray Cumulative
#' Incidence Functions (CIF) for 3-state competing risks data.
#'
#' @param df_or_list A `data.frame` or output list from `prepare_competing_risks_data()`.
#' @param time_col Character column name for event times (auto-detected if `NULL`).
#' @param status_col Character column name for status indicators (auto-detected if `NULL`).
#' @param ci_type Type of confidence interval: `"log-log"` (default) or `"linear"`.
#' @param alpha Significance level for confidence intervals (default `0.05`).
#'
#' @return An object of class `c("omop_survival_result", "list")` containing:
#' \describe{
#'   \item{timeline}{Tidy `data.frame` with time, n_at_risk, events, survival, std_err, CI bounds, and CIFs.}
#'   \item{summary}{List of summary metrics including total events, censoring, and median survival.}
#'   \item{has_competing_risks}{Logical flag indicating whether competing risks were evaluated.}
#' }
#' @export
estimate_km_survival <- function(df_or_list,
                                 time_col = NULL,
                                 status_col = NULL,
                                 ci_type = c("log-log", "linear"),
                                 alpha = 0.05) {
  ci_type <- match.arg(ci_type)

  if (is.list(df_or_list) && !is.data.frame(df_or_list) && "data" %in% names(df_or_list)) {
    df <- df_or_list$data
  } else if (is.data.frame(df_or_list)) {
    df <- df_or_list
  } else {
    stop("`df_or_list` must be a data.frame or a list with a `$data` element.")
  }

  if (nrow(df) == 0) {
    stop("Input data.frame is empty.")
  }

  if (is.null(time_col)) {
    candidates <- c("time_days", "time", "followup_days", "duration", "days")
    matched <- intersect(candidates, names(df))
    if (length(matched) == 0) {
      stop("Could not auto-detect time column.")
    }
    time_col <- matched[1]
  }

  if (is.null(status_col)) {
    candidates <- c("status", "event", "composite_event", "outcome")
    matched <- intersect(candidates, names(df))
    if (length(matched) == 0) {
      stop("Could not auto-detect status column.")
    }
    status_col <- matched[1]
  }

  ts <- .surv_validated_time_status(df, time_col, status_col, c(0L, 1L, 2L))
  times <- ts$times
  statuses <- ts$statuses

  # Competing-risk columns whenever a competing event (2) is observed, with or without
  # primary events (1). With no 2s the primary CIF is 1 - KM (estimate_cif fills it in).
  has_competing <- any(statuses == 2L)

  n_total <- length(times)
  unique_times <- sort(unique(times))

  z_crit <- .surv_z_critical(alpha)

  # The row before any follow-up (S = 1) is shown at time 0 unless someone has time 0,
  # whose own row then is time 0: events at time 0 count, as in survival::survfit.
  keep <- if (any(times == 0)) 0L else 1L
  t_vec <- c(0.0)[seq_len(keep)]
  at_risk_vec <- c(n_total)[seq_len(keep)]
  events_vec <- c(0L)[seq_len(keep)]
  censored_vec <- c(0L)[seq_len(keep)]
  surv_vec <- c(1.0)[seq_len(keep)]
  se_vec <- c(0.0)[seq_len(keep)]
  ci_low_vec <- c(1.0)[seq_len(keep)]
  ci_high_vec <- c(1.0)[seq_len(keep)]

  events_1_vec <- c(0L)[seq_len(keep)]
  events_2_vec <- c(0L)[seq_len(keep)]
  cif_1_vec <- c(0.0)[seq_len(keep)]
  cif_2_vec <- c(0.0)[seq_len(keep)]
  naive_km_1_vec <- c(0.0)[seq_len(keep)]

  current_surv <- 1.0
  greenwood_sum <- 0.0

  current_overall_surv <- 1.0
  cif_1 <- 0.0
  cif_2 <- 0.0
  naive_km_surv_1 <- 1.0

  for (t in unique_times) {
    n_at_risk <- sum(times >= t)
    if (n_at_risk <= 0) next

    mask_t <- times == t
    st_at_t <- statuses[mask_t]

    if (has_competing) {
      d_1 <- sum(st_at_t == 1L)
      d_2 <- sum(st_at_t == 2L)
      d_all <- d_1 + d_2
      c_t <- sum(st_at_t == 0L)

      prev_overall <- current_overall_surv
      if (d_all > 0) {
        current_overall_surv <- current_overall_surv * (1.0 - d_all / n_at_risk)
      }

      cif_1 <- cif_1 + prev_overall * (d_1 / n_at_risk)
      cif_2 <- cif_2 + prev_overall * (d_2 / n_at_risk)

      if (d_1 > 0) {
        naive_km_surv_1 <- naive_km_surv_1 * (1.0 - d_1 / n_at_risk)
      }

      d_t <- d_all
    } else {
      d_t <- sum(st_at_t > 0L)
      c_t <- sum(st_at_t == 0L)
      d_1 <- d_t
      d_2 <- 0L
    }

    if (d_t > 0) {
      hazard <- d_t / n_at_risk
      current_surv <- current_surv * (1.0 - hazard)
      denom <- n_at_risk * (n_at_risk - d_t)
      if (denom > 0) {
        greenwood_sum <- greenwood_sum + (d_t / denom)
      }
    }

    var_s <- (current_surv^2) * greenwood_sum
    se_s <- sqrt(max(0.0, var_s))

    if (current_surv >= 1.0) {
      ci_low <- 1.0
      ci_high <- 1.0
    } else if (current_surv <= 0.0) {
      ci_low <- 0.0
      ci_high <- 0.0
    } else if (ci_type == "log-log") {
      log_s <- log(current_surv)
      if (log_s == 0) {
        ci_low <- ci_high <- current_surv
      } else {
        w <- z_crit * se_s / (current_surv * abs(log_s))
        ci_low <- min(max(current_surv^exp(w), 0.0), 1.0)
        ci_high <- min(max(current_surv^exp(-w), 0.0), 1.0)
      }
    } else {
      ci_low <- min(max(current_surv - z_crit * se_s, 0.0), 1.0)
      ci_high <- min(max(current_surv + z_crit * se_s, 0.0), 1.0)
    }

    t_vec <- c(t_vec, t)
    at_risk_vec <- c(at_risk_vec, n_at_risk)
    events_vec <- c(events_vec, d_t)
    censored_vec <- c(censored_vec, c_t)
    surv_vec <- c(surv_vec, current_surv)
    se_vec <- c(se_vec, se_s)
    ci_low_vec <- c(ci_low_vec, ci_low)
    ci_high_vec <- c(ci_high_vec, ci_high)

    if (has_competing) {
      events_1_vec <- c(events_1_vec, d_1)
      events_2_vec <- c(events_2_vec, d_2)
      cif_1_vec <- c(cif_1_vec, cif_1)
      cif_2_vec <- c(cif_2_vec, cif_2)
      naive_km_1_vec <- c(naive_km_1_vec, 1.0 - naive_km_surv_1)
    }
  }

  timeline_df <- data.frame(
    time = t_vec,
    n_at_risk = at_risk_vec,
    n_events = events_vec,
    n_censored = censored_vec,
    survival = surv_vec,
    std_err = se_vec,
    ci_lower = ci_low_vec,
    ci_upper = ci_high_vec,
    stringsAsFactors = FALSE
  )

  if (has_competing) {
    timeline_df$events_primary <- events_1_vec
    timeline_df$events_competing <- events_2_vec
    timeline_df$cif_primary <- cif_1_vec
    timeline_df$cif_competing <- cif_2_vec
    timeline_df$naive_km_primary <- naive_km_1_vec
  }

  under_half <- timeline_df[timeline_df$survival <= 0.5, ]
  median_time <- if (nrow(under_half) > 0) under_half$time[1] else NA_real_

  summary_stats <- list(
    n_total = n_total,
    n_events = sum(events_vec),
    n_censored = sum(censored_vec),
    median_survival_time = median_time,
    has_competing_risks = has_competing,
    final_survival = utils::tail(surv_vec, 1),
    conf_level = 1 - alpha
  )

  if (has_competing) {
    summary_stats$final_cif_primary <- utils::tail(cif_1_vec, 1)
    summary_stats$final_cif_competing <- utils::tail(cif_2_vec, 1)
  }

  res <- list(
    timeline = timeline_df,
    summary = summary_stats,
    has_competing_risks = has_competing,
    to_dataframe = function() timeline_df
  )
  class(res) <- c("omop_survival_result", "list")
  res
}

#' @export
as.data.frame.omop_survival_result <- function(x, ...) {
  x$timeline
}

#' @export
plot.omop_survival_result <- function(x, ...) {
  tl <- x$timeline
  if (x$has_competing_risks) {
    graphics::plot(
      tl$time, tl$cif_primary, type = "s", col = "blue", lwd = 2,
      ylim = c(0, max(1, max(c(tl$cif_primary, tl$cif_competing)) * 1.15)),
      xlab = "Time (Days)", ylab = "Cumulative Incidence",
      main = "Competing Risks Cumulative Incidence (CIF)", ...
    )
    graphics::lines(tl$time, tl$cif_competing, type = "s", col = "red", lwd = 2)
    graphics::legend("topleft", legend = c("Primary Event", "Competing Event"),
                     col = c("blue", "red"), lwd = 2, bty = "n")
  } else {
    graphics::plot(
      tl$time, tl$survival, type = "s", col = "blue", lwd = 2,
      ylim = c(0, 1.05), xlab = "Time (Days)", ylab = "Survival Probability S(t)",
      main = "Kaplan-Meier Survival Curve", ...
    )
    graphics::lines(tl$time, tl$ci_lower, type = "s", col = "blue", lty = 2)
    graphics::lines(tl$time, tl$ci_upper, type = "s", col = "blue", lty = 2)
    graphics::legend("bottomleft", legend = c("S(t)", sprintf("%s%% CI", .surv_level_text(x$summary$conf_level))),
                     col = "blue", lty = c(1, 2), lwd = c(2, 1), bty = "n")
  }
}

#' Cause-Specific Cumulative Incidence Function (CIF) Estimator
#'
#' @description
#' Estimates non-parametric Cumulative Incidence Functions (CIF) for primary clinical events
#' (such as 30-day hospital readmission) in the presence of competing events (such as mortality).
#'
#' @param df_or_list A `data.frame` or output list from `prepare_competing_risks_data()`.
#' @param time_col Name of time column (auto-detected if `NULL`).
#' @param status_col Name of status column (auto-detected if `NULL`).
#' @param event_code Indicator integer for primary event (default `1L`).
#' @param competing_code Indicator integer for competing risk (default `2L`).
#' @param alpha Significance level for confidence intervals (default `0.05`).
#'
#' @return A `cif_result` S3 object containing `$cif_table` and `$summary`.
#' @export
estimate_cif <- function(df_or_list,
                         time_col = NULL,
                         status_col = NULL,
                         event_code = 1L,
                         competing_code = 2L,
                         alpha = 0.05) {
  df <- .surv_input_df(df_or_list)
  if (nrow(df) == 0) stop("Input data.frame is empty.", call. = FALSE)
  if (is.null(time_col)) time_col <- .surv_detect_col(df, c("time_days", "time", "followup_days", "duration", "days"), "time")
  if (is.null(status_col)) status_col <- .surv_detect_col(df, c("status", "event", "composite_event", "outcome"), "status")
  event_code <- as.integer(event_code)
  competing_code <- as.integer(competing_code)
  if (event_code == competing_code || 0L %in% c(event_code, competing_code)) {
    stop("`event_code` and `competing_code` must differ from each other and from 0 (censored).", call. = FALSE)
  }
  raw <- .surv_validated_time_status(df, time_col, status_col, c(0L, event_code, competing_code))$statuses
  # Recode to 0 / 1 (primary) / 2 (competing) so the codes the caller named are the ones counted.
  coded <- data.frame(time = df[[time_col]], status = ifelse(raw == event_code, 1L, ifelse(raw == competing_code, 2L, 0L)))
  surv_res <- estimate_km_survival(
    coded,
    time_col = "time",
    status_col = "status",
    alpha = alpha
  )
  tl <- surv_res$timeline

  if (!isTRUE(surv_res$has_competing_risks)) {
    tl$cif_primary <- 1.0 - tl$survival
    tl$cif_competing <- 0.0
    tl$cif_primary_ci_lower <- pmax(0.0, 1.0 - tl$ci_upper)
    tl$cif_primary_ci_upper <- pmin(1.0, 1.0 - tl$ci_lower)
    tl$naive_km_primary <- tl$cif_primary
    tl$events_primary <- tl$n_events
    tl$events_competing <- 0L
  } else {
    # Aalen-Johansen standard errors by the infinitesimal jackknife (as survival::survfit for
    # multi-state data), with log-transformed intervals (survfit's default for multi-state curves).
    z_crit <- .surv_z_critical(alpha)
    se <- .surv_aj_se(as.numeric(coded$time), coded$status, tl$time)
    for (k in 1:2) {
      col <- c("cif_primary", "cif_competing")[k]
      f <- tl[[col]]
      tl[[paste0(col, "_se")]] <- se[[k]]
      ci <- .surv_log_ci(f, se[[k]], z_crit)
      tl[[paste0(col, "_ci_lower")]] <- ci$lower
      tl[[paste0(col, "_ci_upper")]] <- ci$upper
    }
  }

  summary_stats <- surv_res$summary
  sub30 <- tl[tl$time <= 30.0, ]
  if (nrow(sub30) > 0) {
    last_r <- sub30[nrow(sub30), ]
    summary_stats$cif_primary_30d <- last_r$cif_primary
    summary_stats$cif_primary_30d_ci_lower <- last_r$cif_primary_ci_lower
    summary_stats$cif_primary_30d_ci_upper <- last_r$cif_primary_ci_upper
    summary_stats$cif_competing_30d <- last_r$cif_competing
    summary_stats$naive_km_30d <- if ("naive_km_primary" %in% names(last_r)) last_r$naive_km_primary else last_r$cif_primary
    summary_stats$km_overestimation_bias_30d <- summary_stats$naive_km_30d - summary_stats$cif_primary_30d
  } else {
    summary_stats$cif_primary_30d <- 0.0
    summary_stats$cif_primary_30d_ci_lower <- 0.0
    summary_stats$cif_primary_30d_ci_upper <- 0.0
    summary_stats$cif_competing_30d <- 0.0
    summary_stats$naive_km_30d <- 0.0
    summary_stats$km_overestimation_bias_30d <- 0.0
  }

  res <- list(
    cif_table = tl,
    summary = summary_stats
  )
  class(res) <- c("cif_result", "list")
  res
}

#' @export
as.data.frame.cif_result <- function(x, ...) {
  x$cif_table
}

#' @export
summary.cif_result <- function(object, ...) {
  object$summary
}

#' @export
print.cif_result <- function(x, ...) {
  s <- x$summary
  cat(sprintf("=== Competing Risks Cumulative Incidence Function (CIF) ===\n"))
  cat(sprintf("30-Day Readmission CIF: %.2f%% (%s%% CI: [%.2f%%, %.2f%%])\n",
              s$cif_primary_30d * 100, .surv_level_text(s$conf_level), s$cif_primary_30d_ci_lower * 100,
              s$cif_primary_30d_ci_upper * 100))
  cat(sprintf("30-Day Competing Mortality CIF: %.2f%%\n", s$cif_competing_30d * 100))
  cat(sprintf("Naive 1-KM Rate: %.2f%% (Overestimation Bias: +%.2f%%)\n",
              s$naive_km_30d * 100, s$km_overestimation_bias_30d * 100))
  invisible(x)
}

#' Plot Cumulative Incidence Function (CIF)
#'
#' @param x A `cif_result` object.
#' @param title Optional plot title.
#' @param ... Additional arguments passed to [graphics::plot()].
#' @return Called for its side effect: draws the plot on the current device.
#' @export
plot_cif <- function(x, title = NULL, ...) {
  tl <- x$cif_table
  y_max <- max(0.25, max(tl$cif_primary) * 1.35)
  graphics::plot(
    tl$time, tl$cif_primary, type = "s", col = "blue", lwd = 2.5,
    xlim = c(0, max(30, max(tl$time))), ylim = c(0, y_max),
    xlab = "Follow-up Time (Days)", ylab = "Cumulative Incidence",
    main = if (!is.null(title)) title else "Fine-Gray Competing Risks Cumulative Incidence (CIF)", ...
  )
  if ("cif_competing" %in% names(tl) && max(tl$cif_competing) > 0) {
    graphics::lines(tl$time, tl$cif_competing, type = "s", col = "red", lwd = 2)
  }
  if ("naive_km_primary" %in% names(tl)) {
    graphics::lines(tl$time, tl$naive_km_primary, type = "s", col = "blue", lty = 2, lwd = 1.5)
  }
  graphics::legend(
    "topleft",
    legend = c("30-day Readmission (CIF)", "Competing Mortality (CIF)", "Naive (1 - KM)"),
    col = c("blue", "red", "blue"),
    lty = c(1, 1, 2),
    lwd = c(2.5, 2, 1.5),
    bty = "n"
  )
}

#' @export
plot.cif_result <- function(x, ...) {
  plot_cif(x, ...)
}

#' Fine-Gray Subdistribution Hazard Estimator
#'
#' @description
#' Evaluates the subdistribution hazard ratio (sHR) between clinical exposure groups
#' under competing risks.
#'
#' @param df_or_list A `data.frame` or output list from `prepare_competing_risks_data()`.
#' @param group_col Character column name for group comparison (e.g. `"high_risk"`). It must hold
#'   exactly two values and no missing values; the second sorted value is the exposed group.
#'   Anything else is refused rather than pooled.
#' @param time_col Character column name for event times.
#' @param status_col Character column name for 3-state status.
#' @param event_code Primary event code (default `1L`).
#' @param competing_code Competing risk code (default `2L`).
#' @param alpha Significance level for the confidence interval (default `0.05`, a 95% CI).
#'
#' @return A `fine_gray_result` S3 object containing `$shr`, `$ci_lower`, `$ci_upper`, `$p_value`.
#' @export
fine_gray_estimator <- function(df_or_list,
                                group_col = NULL,
                                time_col = NULL,
                                status_col = NULL,
                                event_code = 1L,
                                competing_code = 2L,
                                alpha = 0.05) {
  if (is.list(df_or_list) && !is.data.frame(df_or_list) && "data" %in% names(df_or_list)) {
    df <- df_or_list$data
  } else if (is.data.frame(df_or_list)) {
    df <- df_or_list
  } else {
    stop("`df_or_list` must be a data.frame or list with `$data`.", call. = FALSE)
  }

  if (nrow(df) == 0) stop("Input data is empty.", call. = FALSE)

  if (is.null(time_col)) {
    candidates <- c("time_days", "time", "followup_days", "duration", "days")
    matched <- intersect(candidates, names(df))
    if (length(matched) == 0) stop("Could not auto-detect time column.", call. = FALSE)
    time_col <- matched[1]
  }

  if (is.null(status_col)) {
    candidates <- c("status", "event", "composite_event", "outcome")
    matched <- intersect(candidates, names(df))
    if (length(matched) == 0) stop("Could not auto-detect status column.", call. = FALSE)
    status_col <- matched[1]
  }

  event_code <- as.integer(event_code)
  competing_code <- as.integer(competing_code)
  if (event_code == competing_code || 0L %in% c(event_code, competing_code)) {
    stop("`event_code` and `competing_code` must differ from each other and from 0 (censored).", call. = FALSE)
  }
  z_crit <- .surv_z_critical(alpha)
  ts <- .surv_validated_time_status(df, time_col, status_col, c(0L, event_code, competing_code))
  times <- ts$times
  statuses <- ts$statuses
  n_samples <- length(times)
  n_events <- sum(statuses == event_code)
  n_competing <- sum(statuses == competing_code)

  if (!is.null(group_col)) {
    if (!group_col %in% names(df)) {
      stop(sprintf("`group_col` '%s' not found. Available columns: %s", group_col, paste(names(df), collapse = ", ")),
           call. = FALSE)
    }
    g_raw <- df[[group_col]]
    n_missing <- sum(is.na(g_raw))
    if (n_missing > 0) {
      stop(sprintf("`group_col` '%s' has %d missing value(s); drop or recode them first.", group_col, n_missing),
           call. = FALSE)
    }
    u_vals <- sort(unique(as.vector(g_raw)))
    if (length(u_vals) != 2L) {
      stop(sprintf(paste0("`group_col` '%s' must hold exactly two values (reference and exposed); it has %d. ",
                          "Make a binary column for the contrast you want (or filter to two groups) rather than pooling levels."),
                   group_col, length(u_vals)), call. = FALSE)
    }
    # The second sorted value is the exposed group, the first the reference.
    z_cov <- as.numeric(as.vector(g_raw) == u_vals[2])
    group_name <- sprintf("%s (%s vs %s)", group_col, u_vals[2], u_vals[1])
  } else {
    z_cov <- rep(1, n_samples)
    group_name <- "Overall"
  }

  # Fine and Gray (1999) for one covariate, as cmprsk::crr (IPCW risk set, Breslow ties,
  # Newton-Raphson, crr's sandwich variance with the censoring-estimation term).
  fit <- .surv_fine_gray_fit(times, statuses, z_cov, event_code, competing_code)
  log_shr <- fit$beta
  se_beta <- fit$se

  z_stat <- if (is.finite(se_beta) && se_beta > 0) log_shr / se_beta else NA_real_
  p_val <- if (is.finite(z_stat)) 2.0 * stats::pnorm(abs(z_stat), lower.tail = FALSE) else NA_real_
  shr <- exp(log_shr)
  ci_low <- exp(log_shr - z_crit * se_beta)
  ci_high <- exp(log_shr + z_crit * se_beta)

  res <- list(
    group_name = group_name,
    subdistribution_hazard_ratio = shr,
    shr = shr,
    log_shr = log_shr,
    std_err = se_beta,
    ci_lower = ci_low,
    ci_upper = ci_high,
    z_statistic = z_stat,
    p_value = p_val,
    n_samples = n_samples,
    n_events = n_events,
    n_competing = n_competing,
    std_err_model = fit$se_model,
    conf_level = 1 - alpha
  )
  class(res) <- c("fine_gray_result", "list")
  res
}

#' @export
as.data.frame.fine_gray_result <- function(x, ...) {
  data.frame(
    group = x$group_name,
    sHR = x$subdistribution_hazard_ratio,
    log_sHR = x$log_shr,
    se = x$std_err,
    ci_lower = x$ci_lower,
    ci_upper = x$ci_upper,
    conf_level = if (is.null(x$conf_level)) 0.95 else x$conf_level,
    z = x$z_statistic,
    p_value = x$p_value,
    stringsAsFactors = FALSE
  )
}

#' @export
summary.fine_gray_result <- function(object, ...) {
  as.data.frame(object, ...)
}

#' @export
print.fine_gray_result <- function(x, ...) {
  cat(sprintf("=== Fine-Gray Subdistribution Hazard Model ===\n"))
  cat(sprintf("Exposure: %s\n", x$group_name))
  cat(sprintf("Subdistribution Hazard Ratio (sHR): %.3f (%s%% CI: [%.3f, %.3f])\n",
              x$subdistribution_hazard_ratio, .surv_level_text(x$conf_level), x$ci_lower, x$ci_upper))
  cat(sprintf("Test of Effect: Z = %.2f, p = %.4e\n", x$z_statistic, x$p_value))
  cat(sprintf("Primary Events: %d | Competing Risks: %d | Total N: %d\n",
              x$n_events, x$n_competing, x$n_samples))
  invisible(x)
}

