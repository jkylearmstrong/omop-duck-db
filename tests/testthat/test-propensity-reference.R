# Propensity scores, weights and matching against WeightIt and MatchIt (validation checklist M2a/M2b).
# Same deterministic data and reference values as tests/test_propensity_reference.py; compares live
# when WeightIt / MatchIt are installed.

.ref_weighting_data <- function() {
  i <- 0:239
  x1 <- ((i * 37) %% 101) / 50 - 1
  x2 <- as.integer((i * 13) %% 7 < 3)
  x3 <- 20 + (i * 29) %% 61
  lp <- -0.3 + 0.9 * x1 - 0.6 * x2 + 0.03 * (x3 - 50)
  data.frame(treatment = as.integer(((i * 7919) %% 1000) / 1000 < stats::plogis(lp)), x1 = x1, x2 = x2, x3 = x3)
}

.ref_matching_data <- function() {
  j <- 0:59
  x <- ((j * 43) %% 89) / 30 - 1.5
  tr <- as.integer(((j * 389) %% 97) / 97 < stats::plogis(-1 + 1.1 * x))
  lg <- -1 + 1.1 * x + ((j * 17) %% 11 - 5) / 20
  data.frame(tr = tr, x = x, ps = stats::plogis(lg))
}

.ref_fit <- function(df, trim = NULL) {
  generate_propensity_weights(cohort_table = df, target_id = 1L, comparator_id = 0L, treatment_col = "treatment",
                              covariate_cols = c("x1", "x2", "x3"), trim = trim)
}

.ref_rows <- c(1, 2, 3, 50, 120, 240)
.ref_weightit <- list(
  propensity_score = c(0.0843014087378, 0.413690914468, 0.722085129109, 0.414171708459, 0.365001451676, 0.545465745291),
  iptw_ate = c(11.8621979748, 1.7055850313, 3.5982241497, 2.41445752951, 2.73971513102, 2.20005420854),
  iptw_att = c(1, 0.705585031303, 2.5982241497, 1, 1, 1.20005420854),
  iptw_stabilized_ate = c(4.8437308397, 1.00913781019, 2.12894928857, 0.985903491217, 1.11871701183, 1.30169874006)
)

.ref_match_weights <- list(
  "1_FALSE" = "0,1,0,1,0,1,0,1,0,1,0,1,1,1,1,1,1,1,1,0,1,0,1,0,1,0,1,0,1,0,1,0,1,0,1,0,1,0,0,0,0,0,0,0,0,1,0,1,0,1,0,1,0,1,0,1,0,1,0,1",
  "2_FALSE" = paste0("0,1,0,1,0,1,0,1,0,1,0,1,1,1,1,0.6666666667,1,0.6666666667,1,0.6666666667,1,0,1,0,1,0,1,0,1.333333333,0,",
                     "1.333333333,0,1.333333333,0,0.6666666667,0,0.6666666667,0,0.6666666667,0,0.6666666667,0,0.6666666667,0,",
                     "0.6666666667,1.333333333,0,1.333333333,0,1.333333333,0,1.333333333,0,1.333333333,0,1.333333333,0,1.333333333,0,",
                     "0.6666666667"),
  "1_TRUE" = paste0("0,1,0,1,0,1,0,1,0,1,0,1,1,1,1,0.8888888889,1,0,1,0,1,0,1,0,1,0,1,0,1.777777778,0,0.4444444444,0,0.4444444444,0,",
                    "0.4444444444,0,0.4444444444,0,0,1,0,1,0,1,0,3.111111111,0,0.4444444444,0,0,0,0,0,0,0,0,0,0,0,0"),
  "2_TRUE" = paste0("0,1,0,1,0,1,0,1,0,1,0,1,1,1,1,0.6666666667,1,0.6666666667,1,0,1,0,1,0,1,0,1,0,1.333333333,0,0.3333333333,0,",
                    "0.3333333333,0,0.6666666667,0,0.3333333333,0,0,1,0,1,0,1,0,3.333333333,0,2,0,0,0,0,0,0,0,1.333333333,0,",
                    "0.3333333333,0,0.6666666667")
)

.ref_match_w <- function(md, ratio, replacement, ord = seq_len(nrow(md))) {
  r <- match_nearest_neighbor(md[ord, ], "ps", "tr", caliper = 0.2, ratio = ratio, replacement = replacement)
  w <- numeric(nrow(md))
  w[as.integer(rownames(r$matched_data))] <- r$matched_data$match_weight
  w
}

test_that("propensity model and weights match glm and WeightIt", {
  d <- .ref_weighting_data()
  res <- .ref_fit(d)
  expect_true(res$converged)
  expect_equal(res$n_truncated, 0L)
  expect_equal(unname(res$coefficients),
               c(-1.28005571695011, 0.841683761347799, -0.733004516185614, 0.0234727654336043), tolerance = 1e-7)
  for (col in names(.ref_weightit)) expect_equal(res$data[[col]][.ref_rows], .ref_weightit[[col]], tolerance = 1e-8)
  dg <- weight_diagnostics(res$data)
  ess <- function(g, w) dg$ess[dg$group == g & dg$weight == w]
  expect_equal(ess(1, "iptw_ate"), 74.98055, tolerance = 1e-6)
  expect_equal(ess(0, "iptw_ate"), 131.6347, tolerance = 1e-6)
  expect_equal(ess(0, "iptw_att"), 95.76905, tolerance = 1e-6)
  skip_if_not_installed("WeightIt")
  for (est in c("ATE", "ATT")) {
    w <- WeightIt::weightit(treatment ~ x1 + x2 + x3, data = d, method = "glm", estimand = est)
    expect_equal(res$data$propensity_score, unname(w$ps), tolerance = 1e-7)
    expect_equal(res$data[[if (est == "ATE") "iptw_ate" else "iptw_att"]], unname(w$weights), tolerance = 1e-7)
  }
})

test_that("truncation is counted and the untruncated score is kept", {
  res <- .ref_fit(.ref_weighting_data(), trim = 0.1)
  raw <- res$data$propensity_score_untruncated
  expect_equal(res$n_truncated, sum(raw < 0.1 | raw > 0.9))
  expect_gt(res$n_truncated, 0)
  expect_true(all(res$data$propensity_score >= 0.1 & res$data$propensity_score <= 0.9))
})

test_that("missing covariates and separation warn", {
  d <- .ref_weighting_data()
  d$x3[c(4, 8)] <- NA
  expect_warning(.ref_fit(d), "x3")
  d <- .ref_weighting_data()
  d$x1 <- d$treatment * 5
  expect_warning(.ref_fit(d), "separate")
})

test_that("weight diagnostics report overlap and weight concentration", {
  df <- data.frame(treatment = c(1, 1, 1, 0, 0, 0), propensity_score = c(0.2, 0.5, 0.9, 0.1, 0.3, 0.6),
                   iptw_ate = c(5, 2, 1.1, 1.1, 1.4, 2.5))
  d <- weight_diagnostics(df, weight_cols = "iptw_ate")
  expect_equal(d$share_outside_other_range, c(1 / 3, 1 / 3))
  expect_equal(d$ess[d$group == 1], 8.1^2 / (25 + 4 + 1.21))
  expect_equal(d$max_weight_share[d$group == 1], 5 / 8.1)
})

test_that("nearest-neighbour matching equals MatchIt and does not depend on row order", {
  md <- .ref_matching_data()
  set.seed(11)
  shuf <- sample(nrow(md))
  for (cfg in names(.ref_match_weights)) {
    parts <- strsplit(cfg, "_")[[1]]
    ratio <- as.integer(parts[1])
    rep <- as.logical(parts[2])
    ref <- as.numeric(strsplit(.ref_match_weights[[cfg]], ",")[[1]])
    expect_equal(.ref_match_w(md, ratio, rep), ref, tolerance = 1e-8, info = cfg)
    expect_equal(.ref_match_w(md, ratio, rep, shuf), ref, tolerance = 1e-8, info = paste(cfg, "shuffled"))
  }
  r <- match_nearest_neighbor(md, "ps", "tr", caliper = 0.2)
  expect_equal(attr(r$matched_data, "n_treated_unmatched"), sum(md$tr) - sum(r$matched_data$tr == 1))
  skip_if_not_installed("MatchIt")
  for (cfg in names(.ref_match_weights)) {
    parts <- strsplit(cfg, "_")[[1]]
    mi <- suppressWarnings(MatchIt::matchit(tr ~ x, data = md, distance = stats::qlogis(md$ps), method = "nearest",
                                            caliper = 0.2, std.caliper = TRUE, ratio = as.integer(parts[1]),
                                            replace = as.logical(parts[2]), m.order = "largest"))
    expect_equal(.ref_match_w(md, as.integer(parts[1]), as.logical(parts[2])), unname(mi$weights), tolerance = 1e-10,
                 info = cfg)
  }
})

test_that("smallest-first matching equals MatchIt; an empty group returns nothing; truncation bounds both ends", {
  md <- .ref_matching_data()
  ref <- as.numeric(strsplit("0,1,0,1,0,1,0,1,0,1,0,1,0,1,0,1,0,1,1,0,1,0,0,0,1,0,1,0,1,0,1,0,1,0,1,0,1,0,0,0,0,0,0,1,0,1,0,1,0,1,0,0,0,0,0,1,0,1,0,0", ",")[[1]])
  r <- match_nearest_neighbor(md, "ps", "tr", caliper = 0.2, order = "smallest")
  w <- numeric(nrow(md))
  w[as.integer(rownames(r$matched_data))] <- r$matched_data$match_weight
  expect_equal(w, ref, tolerance = 1e-8)
  empty <- match_nearest_neighbor(md[md$tr == 1, ], "ps", "tr")
  expect_equal(nrow(empty$matched_data), 0L)
  res <- .ref_fit(.ref_weighting_data(), trim = 0.25)
  raw <- res$data$propensity_score_untruncated
  expect_true(max(raw) > 0.75 && min(raw) < 0.25)
  expect_equal(range(res$data$propensity_score), c(0.25, 0.75))
  skip_if_not_installed("MatchIt")
  mi <- suppressWarnings(MatchIt::matchit(tr ~ x, data = md, distance = stats::qlogis(md$ps), method = "nearest", caliper = 0.2,
                                          std.caliper = TRUE, m.order = "smallest"))
  expect_equal(w, unname(mi$weights), tolerance = 1e-10)
})
