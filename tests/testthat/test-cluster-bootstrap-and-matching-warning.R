# Review 2026-12-13 (second paste, item 4). Same cases as tests/test_cluster_bootstrap_and_matching_warning.py:
# ablate_feature_groups(cluster = ) keeps a patient's rows in one fold and resamples whole patients; the default is
# unchanged. match_nearest_neighbor() warns when treated subjects are dropped (the estimand changes).

.cbm_data <- function(n = 120L) {
  i <- seq_len(n) - 1L
  a <- ((i * 37L) %% 101L) / 50 - 1
  b <- ((i * 13L) %% 17L) / 8 - 1
  y <- as.integer(((i * 7919L) %% 1000L) / 1000 < stats::plogis(2 * a - 0.5))
  list(x = data.frame(a = a, b = b), y = y)
}

test_that("the default is unchanged by the cluster argument", {
  d <- .cbm_data()
  expect_identical(ablate_feature_groups(d$x, d$y, list(g = "a"), n_boot = 30L, seed = 1),
                   ablate_feature_groups(d$x, d$y, list(g = "a"), n_boot = 30L, seed = 1, cluster = NULL))
})

test_that("cluster folds keep a patient together", {
  y <- c(0, 1, 0, 0, 1, 0, 0, 0, 1, 1)
  codes <- rep(1:5, each = 2)
  set.seed(1)
  fold <- omopduckdb:::.ablate_cluster_folds(y, codes, 2L)
  for (k in 1:5) expect_length(unique(fold[codes == k]), 1L)
})

test_that("a cluster bootstrap widens the interval when stays repeat", {
  d <- .cbm_data(80L)
  xr <- d$x[rep(seq_len(80), each = 5), , drop = FALSE]
  yr <- rep(d$y, each = 5)
  pid <- rep(seq_len(80), each = 5)
  rows <- ablate_feature_groups(xr, yr, list(g = "a"), n_boot = 200L, seed = 2)
  clus <- ablate_feature_groups(xr, yr, list(g = "a"), n_boot = 200L, seed = 2, cluster = pid)
  expect_gt(clus$auroc_delta_hi[2] - clus$auroc_delta_lo[2], 1.5 * (rows$auroc_delta_hi[2] - rows$auroc_delta_lo[2]))
})

test_that("cluster must align and be complete", {
  d <- .cbm_data(40L)
  expect_error(ablate_feature_groups(d$x, d$y, list(g = "a"), n_boot = 5L, cluster = 1:10), "one id per row")
  expect_error(ablate_feature_groups(d$x, d$y, list(g = "a"), n_boot = 5L, cluster = rep(NA, 40)), "missing")
})

test_that("unmatched treated subjects give a warning that names the estimand", {
  df <- data.frame(t = c(1, 1, 1, 0, 0, 0), ps = c(0.9, 0.5, 0.52, 0.1, 0.49, 0.51))
  expect_warning(res <- match_nearest_neighbor(df, propensity_score_col = "ps", treatment_col = "t", caliper = 0.05), "ATT")
  expect_gte(attr(res$matched_data, "n_treated_unmatched"), 1)
})
