# Review 2026-12-13 (second review), findings 1 and 6: SMD with zero pooled variance and propensity input checks.
# Same cases as tests/test_propensity_input_validation.py. A zero pooled SD is replaced by the SD of the whole sample,
# as cobalt::col_w_smd() does; compared live when cobalt is installed.

.piv_cohort <- function(n = 60L) {
  i <- seq_len(n) - 1L
  grp <- rep(c(1L, 2L), each = n / 2L)
  data.frame(subject_id = i, cohort_definition_id = grp,
             age = 60 + ((i * 37L) %% 23L) - 11 + (grp == 1L) * 3)
}

# cobalt 5.1.0: col_w_smd(cbind(sep = rep(c(1, 0), each = 5)), rep(c(1, 0), each = 5), std = TRUE, bin.vars = FALSE)
.piv_cobalt_separated <- 1.8973666

test_that("a perfectly separated constant covariate is not reported as balanced", {
  df <- .piv_cohort()
  df$flag <- as.numeric(df$cohort_definition_id == 1L)
  res <- suppressWarnings(generate_propensity_weights(cohort_table = df, covariate_cols = c("age", "flag")))
  row <- res$balance[res$balance$covariate == "flag", ]
  expected <- 1 / stats::sd(df$flag)
  expect_equal(row$pre_smd, expected, tolerance = 1e-4)
  expect_equal(row$post_smd_ate, expected, tolerance = 1e-4)
  expect_equal(row$post_smd_att, expected, tolerance = 1e-4)
  expect_gt(res$max_post_smd, 0.1)
})

test_that("a covariate constant in both groups keeps SMD 0", {
  df <- .piv_cohort()
  df$const <- 1
  res <- generate_propensity_weights(cohort_table = df, covariate_cols = c("age", "const"))
  row <- res$balance[res$balance$covariate == "const", ]
  expect_equal(row$pre_smd, 0)
  expect_equal(row$post_smd_ate, 0)
})

test_that("SMD helpers follow cobalt's zero-SD convention", {
  sd0 <- omopduckdb:::.ps_whole_sample_sd(rep(1, 5), rep(0, 5))
  expect_equal(omopduckdb:::.ps_smd_or_inf(1, 0, sd0), .piv_cobalt_separated, tolerance = 1e-6)
  expect_equal(omopduckdb:::.ps_smd_or_inf(1, 1, 0), 0)
  expect_identical(omopduckdb:::.ps_smd_or_inf(1, 0, 0), Inf)
})

test_that("SMD matches cobalt::col_w_smd live, including the separated and constant columns", {
  skip_if_not_installed("cobalt")
  df <- .piv_cohort()
  df$flag <- as.numeric(df$cohort_definition_id == 1L)
  df$const <- 1
  res <- suppressWarnings(generate_propensity_weights(cohort_table = df, covariate_cols = c("age", "flag", "const")))
  tr <- as.integer(df$cohort_definition_id == 1L)
  mat <- as.matrix(df[, c("age", "flag", "const")])
  ref <- abs(cobalt::col_w_smd(mat, tr, std = TRUE, s.d.denom = "pooled", bin.vars = c(FALSE, FALSE, FALSE)))
  got <- stats::setNames(res$balance$pre_smd, res$balance$covariate)[names(ref)]
  expect_equal(unname(got), unname(ref), tolerance = 1e-4)
  # post-weighting: the same denominator (unweighted sample), weighted means
  ref_w <- abs(cobalt::col_w_smd(mat, tr, weights = res$data$iptw_ate, std = TRUE, s.d.denom = "pooled",
                                 bin.vars = c(FALSE, FALSE, FALSE)))
  got_w <- stats::setNames(res$balance$post_smd_ate, res$balance$covariate)[names(ref_w)]
  expect_equal(unname(got_w), unname(ref_w), tolerance = 1e-4)
})

test_that("love plot handles an infinite SMD", {
  bal <- data.frame(covariate = c("a", "b"), pre_smd = c(0.3, Inf), post_smd = c(0.05, Inf))
  svg <- plot_love_plot(bal)
  expect_false(grepl("NaN", paste(svg, collapse = "")))
})

test_that("one group only is refused", {
  df <- .piv_cohort()
  expect_error(generate_propensity_weights(cohort_table = df[df$cohort_definition_id == 1L, ], covariate_cols = "age"),
               "both groups")
})

test_that("the same target and comparator id is refused", {
  expect_error(generate_propensity_weights(cohort_table = .piv_cohort(), target_id = 1L, comparator_id = 1L,
                                           covariate_cols = "age"), "must differ")
})

test_that("invalid trim values are refused", {
  for (tr in list(-0.01, 0.5, 0.7, NA_real_, "0.1", c(0.01, 0.02))) {
    expect_error(generate_propensity_weights(cohort_table = .piv_cohort(), covariate_cols = "age", trim = tr), "trim")
  }
})

test_that("valid trim boundaries are accepted", {
  for (tr in list(NULL, 0, 0.01, 0.499)) {
    res <- generate_propensity_weights(cohort_table = .piv_cohort(), covariate_cols = "age", trim = tr)
    ps <- res$data$propensity_score
    if (!is.null(tr) && tr > 0) {
      expect_gte(min(ps), tr)
      expect_lte(max(ps), 1 - tr)
    }
    expect_gt(length(unique(ps)), 1L)
  }
})

test_that("consortium_propensity_score refuses invalid trim and one group", {
  df <- .piv_cohort()
  df$treatment <- as.integer(df$cohort_definition_id == 1L)
  expect_error(consortium_propensity_score(cohort_table = df, covariate_cols = "age", trim = 0.7), "trim")
  expect_error(consortium_propensity_score(cohort_table = df[df$treatment == 1L, ], covariate_cols = "age"), "both groups")
})
