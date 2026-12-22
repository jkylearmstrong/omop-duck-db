# Log hazard ratio, standard error and proportional-hazards p value of a 0/1 covariate: Cox partial likelihood with Efron ties, as
# survival::coxph(), and the score test of survival::cox.zph() with its default Kaplan-Meier time scale. NA when the ratio cannot be estimated: no events, or events in one group only while the other is at risk.
.fs_cox_binary <- function(t, e, z, max_iter = 50L) {
  none <- c(log_hr = NA_real_, se = NA_real_, ph_p = NA_real_)
  times <- sort(unique(t[e == 1]))
  if (!length(times)) return(none)
  n <- vapply(times, function(u) sum(t >= u), numeric(1))
  n1 <- vapply(times, function(u) sum(z[t >= u]), numeric(1))
  d <- vapply(times, function(u) sum(t == u & e == 1), numeric(1))
  d1 <- vapply(times, function(u) sum(z[t == u & e == 1]), numeric(1))
  # Efron: the k-th of d tied events sees the risk set less k/d of the tied events
  k <- unlist(lapply(d, function(m) (seq_len(m) - 1) / m))
  r1 <- rep(n1, d) - k * rep(d1, d)
  r0 <- rep(n - n1, d) - k * rep(d - d1, d)
  if (!any(r1 > 0 & r0 > 0) || sum(d1) <= sum(r0 <= 0) || sum(d1) >= sum(r1 > 0)) return(none)
  beta <- 0
  for (i in seq_len(max_iter)) {
    p <- r1 * exp(beta) / (r1 * exp(beta) + r0)
    step <- (sum(d1) - sum(p)) / sum(p * (1 - p))
    beta <- beta + max(min(step, 2), -2)
    if (abs(step) < 1e-10) break
  }
  p <- r1 * exp(beta) / (r1 * exp(beta) + r0)
  v <- p * (1 - p)
  g <- c(0, 1 - cumprod(1 - d / n))[seq_along(d)]  # 1 - Kaplan-Meier just before each event time
  centred <- rep(g, d) - sum(rep(g, d) * v) / sum(v)
  spread <- sum(centred^2 * v)
  score <- sum((g - sum(rep(g, d) * v) / sum(v)) * d1) - sum(centred * p)
  ph_p <- if (spread > 1e-12) stats::pchisq(score^2 / spread, 1, lower.tail = FALSE) else NA_real_
  c(log_hr = beta, se = 1 / sqrt(sum(v)), ph_p = ph_p)
}

# What a site's estimate is an estimate of. Estimates that differ in one of the first five are not pooled.
.fs_described_by <- c("model", "outcome", "term", "adjusted_for", "se_type", "ties")

# The descriptive fields of one estimate as text; covariates in alphabetical order, NA when not given.
.fs_describe <- function(info) {
  as.data.frame(lapply(stats::setNames(.fs_described_by, .fs_described_by), function(f) {
    v <- info[[f]]
    if (is.null(v)) return(NA_character_)
    if (f != "adjusted_for") return(trimws(as.character(v)))
    v <- trimws(unlist(strsplit(as.character(v), ",")))
    v <- sort(v[nzchar(v)], method = "radix")
    if (length(v)) paste(v, collapse = ", ") else "none"
  }), stringsAsFactors = FALSE)
}

# Refuse to pool different kinds of estimate; warn when the tie methods differ or a site left out what others gave.
.fs_check_same_estimate <- function(est) {
  for (f in .fs_described_by) {
    given <- !is.na(est[[f]])
    if (length(unique(est[[f]][given])) > 1L) {
      what <- paste(sprintf("%s: %s", est$site_id[given], est[[f]][given]), collapse = "; ")
      if (f != "ties") stop(sprintf("The sites' estimates differ in '%s' and cannot be pooled (%s).", f, what), call. = FALSE)
      warning(sprintf("The sites' models handle ties differently (%s).", what), call. = FALSE)
    }
    if (f %in% c("model", "term", "adjusted_for", "se_type") && any(given) && !all(given)) {
      warning(sprintf("'%s' is not given for %s, so it is not known whether the estimates can be pooled.", f,
                      paste(est$site_id[!given], collapse = ", ")), call. = FALSE)
    }
  }
}

# One site's rows as time, status (0 censored, 1 event, 2 competing) and group, refusing unusable values.
.fs_site_rows <- function(sdf, site, time_col, event_col, group_col, competing_risk_col, competing_event) {
  need <- c(time_col, event_col, group_col, competing_risk_col)
  absent <- setdiff(need, names(sdf))
  if (length(absent)) stop(sprintf("site %s: column(s) %s not found.", site, paste(absent, collapse = ", ")), call. = FALSE)
  if (anyNA(sdf[need])) {
    stop(sprintf("site %s: missing values in %s; drop or recode them first.", site, paste(need, collapse = ", ")), call. = FALSE)
  }
  t <- as.numeric(sdf[[time_col]])
  raw <- as.numeric(sdf[[event_col]])
  if (!all(raw %in% c(0, 1, competing_event))) {
    stop(sprintf("site %s: '%s' must hold only 0, 1 and %d.", site, event_col, competing_event), call. = FALSE)
  }
  if (any(t < 0) || !all(is.finite(t))) stop(sprintf("site %s: '%s' must be finite and not negative.", site, time_col), call. = FALSE)
  status <- ifelse(raw == 1, 1L, ifelse(raw == competing_event, 2L, 0L))
  if (!is.null(competing_risk_col)) status <- ifelse(status != 1L & as.numeric(sdf[[competing_risk_col]]) == 1, 2L, status)
  out <- data.frame(time = t, status = as.integer(status))
  if (!is.null(group_col)) {
    out$group <- as.numeric(sdf[[group_col]])
    if (!all(out$group %in% c(0, 1))) stop(sprintf("site %s: '%s' must be 0 (reference) or 1 (exposed).", site, group_col), call. = FALSE)
  }
  out
}

# Subjects at risk, events and competing events of one site at every time of the common grid.
.fs_risk_table <- function(rows, grid) {
  at <- function(code) tabulate(match(rows$time[rows$status == code], grid), nbins = length(grid))
  data.frame(n_risk = vapply(grid, function(u) sum(rows$time >= u), numeric(1)), n_events = at(1L), n_competing = at(2L))
}

# A risk table a site sent, at every time of the common grid. Between two of its own times the number at risk is the one at its
# next time (who was censored in between is not known).
.fs_on_grid <- function(tab, grid, site) {
  if (!all(c("time", "n_risk", "n_events") %in% names(tab))) {
    stop(sprintf("site %s: a risk table needs time, n_risk and n_events.", site), call. = FALSE)
  }
  tab <- tab[order(tab$time), , drop = FALSE]
  if (is.null(tab$n_competing)) tab$n_competing <- 0
  own <- match(grid, tab$time)
  nxt <- vapply(grid, function(u) which(tab$time >= u)[1], integer(1))
  fill <- function(x, i) ifelse(is.na(i), 0, x[i])
  data.frame(n_risk = fill(tab$n_risk, nxt), n_events = fill(tab$n_events, own), n_competing = fill(tab$n_competing, own))
}

# Block number of each time, so that every block holds 0 or at least `min_cell` events of each kind (-1: none can).
.fs_blocks <- function(events, competing, min_cell) {
  ok <- function(...) all(vapply(list(...), function(v) v == 0 || v >= min_cell, logical(1)))
  block <- integer(length(events))
  current <- 0L; a <- 0; b <- 0
  for (i in seq_along(events)) {
    block[i] <- current
    a <- a + events[i]; b <- b + competing[i]
    if (a + b > 0 && ok(a, b)) { current <- current + 1L; a <- 0; b <- 0 }
  }
  if (a + b > 0) {  # the last times do not fill a block: they join earlier blocks until the counts are large enough
    full <- function() ok(sum(events[block >= current]), sum(competing[block >= current]))
    while (current > 0L && !full()) { current <- current - 1L; block[block > current] <- current }
    if (!full()) block[] <- -1L
  }
  block
}

# Kaplan-Meier, Greenwood error and cumulative incidence, at the last time of each block.
.fs_curves <- function(tab, min_cell) {
  tab <- tab[tab$n_events + tab$n_competing > 0 & tab$n_risk > 0, , drop = FALSE]
  n <- tab$n_risk; d <- tab$n_events; cc <- tab$n_competing
  overall <- cumprod(1 - (d + cc) / n)
  before <- c(1, overall)[seq_along(overall)]
  surv <- cumprod(1 - d / n)
  se <- surv * sqrt(cumsum(ifelse(n > d, d / (n * (n - d)), 0)))
  cif1 <- cumsum(before * d / n); cif2 <- cumsum(before * cc / n)
  block <- .fs_blocks(d, cc, min_cell)
  hidden <- length(unique(block)) < length(block) || any(block < 0)
  keep <- block >= 0
  first <- which(keep & !duplicated(block))
  last <- which(keep & !duplicated(block, fromLast = TRUE))
  per_block <- function(x) as.integer(vapply(block[last], function(k) sum(x[block == k]), numeric(1)))
  list(hidden = hidden, tab = data.frame(
    time = tab$time[last], n_risk = as.integer(n[first]), n_events = per_block(d), n_competing = per_block(cc),
    surv = surv[last], se = se[last], overall = overall[last], cif1 = cif1[last], cif2 = cif2[last]))
}

.fs_cif_frame <- function(tab) {
  data.frame(tab[c("time", "n_risk", "n_events", "n_competing")], cif_event_1 = round(tab$cif1, 4), cif_event_2 = round(tab$cif2, 4),
             survival_overall = round(tab$overall, 4))
}

# DerSimonian-Laird random effects over the sites with an estimate; names the sites left out.
.fs_pool <- function(est, what) {
  ok <- is.finite(est$log_hr) & is.finite(est$se) & est$se > 0
  if (!all(ok)) {
    warning(sprintf("%s could not be estimated at %s; left out of the pooled value.", what, paste(est$site_id[!ok], collapse = ", ")),
            call. = FALSE)
  }
  beta <- est$log_hr[ok]; se <- est$se[ok]
  k <- length(beta)
  if (k == 0L) return(as.list(c(hr = NA_real_, lower = NA, upper = NA, log_hr = NA, se = NA, p = NA, i2 = NA, tau2 = NA, q = NA, p_q = NA)))
  q <- 0; p_q <- 1; i2 <- 0; tau2 <- 0; b <- beta[1]; s <- se[1]
  if (k > 1L) {
    w <- 1 / pmax(se^2, 1e-6)
    q <- sum(w * (beta - sum(w * beta) / sum(w))^2)
    p_q <- stats::pchisq(q, k - 1, lower.tail = FALSE)
    i2 <- max(0, (q - (k - 1)) / max(1e-6, q)) * 100
    tau2 <- max(0, (q - (k - 1)) / max(1e-6, sum(w) - sum(w^2) / sum(w)))
    w <- 1 / (se^2 + tau2)
    b <- sum(w * beta) / sum(w)
    s <- 1 / sqrt(sum(w))
  }
  list(hr = exp(b), lower = exp(b - 1.96 * s), upper = exp(b + 1.96 * s), log_hr = b, se = s,
       p = 2 * stats::pnorm(abs(b / s), lower.tail = FALSE), i2 = i2, tau2 = tau2, q = q, p_q = p_q)
}

#' Multi-Site Federated Survival Meta-Analysis
#'
#' Pools each site's hazard ratio (DerSimonian-Laird random effects), and builds survival and cumulative incidence curves over all
#' sites.
#'
#' @section What to pass:
#' A site gives either patient rows (a hub that may hold them) or a summary from a model fitted at the site.
#' - **Rows with `group_col`**: a Cox model per site (Efron ties, as `survival::coxph()`). With competing events those subjects are
#'   censored at their event, so `pooled_hr` is the cause-specific hazard ratio, and a Fine-Gray model per site
#'   ([fine_gray_estimator()], as `cmprsk::crr()`) gives `fine_gray_hr`. A site whose ratio cannot be estimated (no events, or
#'   events in one group only) is shown with missing values, left out of the pooling and named in a warning.
#' - **Rows without `group_col`**: curves only. There is no hazard ratio, and `pooled_hr` is `NA`.
#' - **Summary**: `list(log_hr =, se =, n_patients =, n_events =)`; the first two are required. Say what was estimated with
#'   `model` ("cox", "fine_gray", ...), `outcome`, `term` (with its reference, such as "treated (1 vs 0)"), `adjusted_for` (the other
#'   covariates), `se_type` ("model" or "robust") and `ties`. Sites that differ in one of the first five are refused, different `ties`
#'   give a warning, and so does a field that only some sites give. When every site sends Fine-Gray estimates, `pooled_hr` is a
#'   subdistribution hazard ratio. Optional risk tables `km` (time, n_risk, n_events) and `cif` (also n_competing) add the site to
#'   the curves. Send them at a time grid agreed between sites:
#'   between a site's own times its number at risk is taken from its next time.
#'
#' Rows are one per patient, with the first event only; recurrent readmissions need a model fitted at the site. The site models are not
#' adjusted for covariates. `ph_p` in `site_estimates` is each site's test of proportional hazards (as `survival::cox.zph()`), and
#' `ph_violated` marks p < 0.05: there, one hazard ratio does not describe the whole follow-up.
#'
#' @section Small cells:
#' A curve row covers all times since the row before it, and each row holds 0 or at least `min_cell_size` events of each kind; the
#' survival and incidence values are exact at the row's time. Smaller event totals leave the curve empty, and counts below the limit
#' are missing in `site_estimates`. Censoring counts are not protected, and `min_cell_size = 1` turns the rule off.
#'
#' @param site_data Data frame of rows with a site column, or a named list of data frames or summaries (they may be mixed).
#' @param time_col Name of the follow-up time column (default "time").
#' @param event_col Name of the event column (default "event"): 0 = censored, 1 = event, `competing_event` = competing event. Other
#'   codes are refused.
#' @param strata_col Name of the site column of a combined data frame (default "site_id").
#' @param group_col Optional exposure column, 1 = exposed and 0 = reference.
#' @param min_cell_size Smallest event count a curve row or a site count may show (default 11L).
#' @param competing_event Code of the competing event (default 2L).
#' @param competing_risk_col Optional 0/1 column that marks a competing event; `event_col` = 1 wins when both are set.
#'
#' @return An object of class `c("omop_federated_survival", "list")`: the pooled hazard ratio with its 95% interval and heterogeneity,
#'   `site_estimates`, `km_table`, and with competing events `cif_table`, `site_cifs`, `cause_specific_hr` and `fine_gray_hr`.
#' @examples
#' # At each site: a Cox model on local rows; only the log hazard ratio, its standard error and two counts are shared
#' site_summary <- function(seed) {
#'   set.seed(seed)
#'   treated <- rbinom(200, 1, 0.5)
#'   days <- rexp(200, 0.02 * exp(0.5 * treated))
#'   local <- data.frame(treated, time = pmin(days, 90), event = as.integer(days < 90))
#'   cox <- summary(survival::coxph(survival::Surv(time, event) ~ treated, data = local))$coefficients
#'   list(log_hr = cox[1, "coef"], se = cox[1, "se(coef)"], n_patients = nrow(local), n_events = sum(local$event),
#'        model = "cox", term = "treated (1 vs 0)", adjusted_for = "", se_type = "model", ties = "efron")
#' }
#' if (requireNamespace("survival", quietly = TRUE)) {
#'   pooled <- consortium_survival_meta_analysis(list("Site A" = site_summary(1), "Site B" = site_summary(2), "Site C" = site_summary(3)))
#'   print(pooled$pooled_hr)
#'   print(pooled$pooled_hr_ci)
#'   print(pooled$site_estimates)
#' }
#' @export
consortium_survival_meta_analysis <- function(site_data,
                                             time_col = "time",
                                             event_col = "event",
                                             strata_col = "site_id",
                                             group_col = NULL,
                                             min_cell_size = 11L,
                                             competing_event = 2L,
                                             competing_risk_col = NULL) {
  comp <- as.integer(competing_event)
  if (comp %in% c(0L, 1L)) stop("`competing_event` must differ from 0 (censored) and 1 (event).", call. = FALSE)
  if (is.data.frame(site_data)) {
    if (strata_col %in% names(site_data)) {
      if (anyNA(site_data[[strata_col]])) stop(sprintf("'%s' has missing values.", strata_col), call. = FALSE)
      site_data <- split(as.data.frame(site_data), as.character(site_data[[strata_col]]))
    } else {
      site_data <- list(Site_1 = as.data.frame(site_data))
    }
  } else if (!is.list(site_data) || !length(site_data) || is.null(names(site_data))) {
    stop("`site_data` must be a data frame or a named list of site data.", call. = FALSE)
  }

  is_rows <- vapply(site_data, is.data.frame, logical(1))
  rows <- lapply(stats::setNames(names(site_data)[is_rows], names(site_data)[is_rows]), function(s)
    .fs_site_rows(as.data.frame(site_data[[s]]), s, time_col, event_col, group_col, competing_risk_col, comp))
  summaries <- site_data[!is_rows]
  sent <- lapply(c(km = "km", cif = "cif"), function(k) Filter(is.data.frame, lapply(summaries, function(i) i[[k]])))
  has_competing <- length(sent$cif) > 0 || any(vapply(rows, function(r) any(r$status == 2L), logical(1)))

  estimates <- list()
  fine_gray <- list()
  for (s in names(site_data)) {
    if (s %in% names(rows)) {
      r <- rows[[s]]
      est <- c(NA_real_, NA_real_, NA_real_)
      about <- .fs_describe(if (!is.null(group_col)) {
        list(model = "cox", term = sprintf("%s (1 vs 0)", group_col), adjusted_for = "", se_type = "model", ties = "efron")
      })
      if (!is.null(group_col)) {
        est <- .fs_cox_binary(r$time, as.integer(r$status == 1L), r$group)
        if (has_competing) {
          fg <- list(log_shr = NA_real_, std_err = NA_real_)
          if (is.finite(est[[1]]) && all(0:1 %in% r$group[r$status == 1L])) {
            fg <- fine_gray_estimator(r, group_col = "group", time_col = "time", status_col = "status")
          }
          fine_gray[[s]] <- data.frame(site_id = s, log_hr = fg$log_shr, se = fg$std_err, hr = exp(fg$log_shr))
        }
      }
      n <- nrow(r)
      d <- sum(r$status == 1L)
    } else {
      info <- summaries[[s]]
      est <- list(info[["log_hr"]] %||% info[["effect"]], info[["se"]] %||% info[["se_log_hr"]], info[["ph_p"]] %||% NA_real_)
      if (is.null(est[[1]]) || is.null(est[[2]])) stop(sprintf("site %s: a summary needs log_hr and se.", s), call. = FALSE)
      about <- .fs_describe(info)
      n <- info[["n_patients"]] %||% NA
      d <- info[["n_events"]] %||% NA
    }
    shown <- function(v) if (is.na(v) || (v > 0 && v < min_cell_size)) NA_integer_ else as.integer(v)
    estimates[[s]] <- data.frame(site_id = s, log_hr = as.numeric(est[[1]]), se = as.numeric(est[[2]]), hr = exp(as.numeric(est[[1]])),
                                 n_patients = shown(n), n_events = shown(d), about,
                                 ph_p = as.numeric(est[[3]]), ph_violated = as.numeric(est[[3]]) < 0.05, stringsAsFactors = FALSE)
  }
  bind <- function(x) { out <- do.call(rbind, x); rownames(out) <- NULL; out }
  site_df <- bind(estimates)
  if (!is.null(group_col) || length(summaries)) .fs_check_same_estimate(site_df)
  pooled <- if (!is.null(group_col) || length(summaries)) .fs_pool(site_df, "The hazard ratio") else
    suppressWarnings(.fs_pool(site_df, ""))
  fg_df <- if (length(fine_gray)) bind(fine_gray) else NULL
  fg_hr <- if (!is.null(fg_df)) .fs_pool(fg_df, "The subdistribution hazard ratio")$hr else NULL

  curve <- function(kind) {
    grid <- sort(unique(as.numeric(unlist(c(lapply(sent[[kind]], function(x) x$time),
                                            lapply(rows, function(r) r$time[r$status > 0L])), use.names = FALSE))))
    per_site <- c(lapply(rows, .fs_risk_table, grid = grid),
                  lapply(stats::setNames(names(sent[[kind]]), names(sent[[kind]])), function(s) .fs_on_grid(sent[[kind]][[s]], grid, s)))
    total <- if (length(per_site)) Reduce(`+`, per_site) else data.frame(n_risk = numeric(), n_events = numeric(), n_competing = numeric())
    if (kind == "km") total$n_competing <- rep(0, nrow(total))
    c(.fs_curves(cbind(time = grid, total), min_cell_size), list(per_site = per_site, grid = grid))
  }

  km <- curve("km")
  k <- km$tab
  km_df <- data.frame(k[c("time", "n_risk", "n_events")], survival_prob = round(k$surv, 4), std_err = round(k$se, 4),
                      ci_lower = round(pmax(0, k$surv - 1.96 * k$se), 4), ci_upper = round(pmin(1, k$surv + 1.96 * k$se), 4))
  hidden <- km$hidden || (length(rows) > 0 && anyNA(site_df$n_events))

  cif_df <- NULL
  site_cifs <- list()
  if (has_competing) {
    cif <- curve("cif")
    cif_df <- .fs_cif_frame(cif$tab)
    site_cifs <- lapply(cif$per_site, function(p) .fs_cif_frame(.fs_curves(cbind(time = cif$grid, p), min_cell_size)$tab))
    hidden <- hidden || cif$hidden
  }

  res <- list(
    pooled_hr = round(pooled$hr, 4),
    pooled_hr_ci = c(round(pooled$lower, 4), round(pooled$upper, 4)),
    pooled_log_hr = round(pooled$log_hr, 4),
    pooled_se = round(pooled$se, 4),
    pooled_p = round(pooled$p, 6),
    i_squared = round(pooled$i2, 2),
    tau_squared = round(pooled$tau2, 4),
    cochran_q = round(pooled$q, 4),
    p_heterogeneity = round(pooled$p_q, 6),
    site_estimates = site_df,
    km_table = km_df,
    small_cell_suppression = hidden,
    cif_table = cif_df,
    pooled_cif = cif_df,
    cause_specific_hr = if (has_competing && !is.null(group_col) && length(rows)) round(pooled$hr, 4) else NULL,
    fine_gray_hr = if (!is.null(fg_hr)) round(fg_hr, 4) else NULL,
    fine_gray_subdistribution_hr = if (!is.null(fg_hr)) round(fg_hr, 4) else NULL,
    competing_risk_estimates = fg_df,
    site_cifs = site_cifs
  )
  class(res) <- c("omop_federated_survival", "list")
  res
}
