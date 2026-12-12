test_that("folds keep the treated share and the event share, also for a rare treatment", {
  skip_if_not_installed("rsample")
  a <- c(rep(1L, 12), rep(0L, 288))
  y <- c(rep(1:0, each = 6), rep(1:0, each = 144))
  d <- data.frame(s = omopduckdb:::.aipw_strata(a, y, 3L))
  folds <- suppressWarnings(rsample::vfold_cv(d, v = 3, strata = "s", pool = 0))
  for (s in folds$splits) {
    va <- as.integer(s, data = "assessment")
    expect_equal(c(sum(a[va]), sum(y[va][a[va] == 1L])), c(4, 2))
  }
  # a continuous outcome is cut at its quartiles; an arm with a group smaller than n_splits is stratified as a whole
  cont <- omopduckdb:::.aipw_strata(a, seq_len(300), 3L)
  expect_length(unique(cont[a == 0L]), 4)
  expect_length(unique(omopduckdb:::.aipw_strata(c(1, 1, 1, 1, rep(0, 96)), c(1, rep(0, 99)), 3L)[1:4]), 1)
})

test_that("AIPW recovers a known effect and leaves the RNG alone", {
  skip_if_not_installed("rsample")
  skip_if_not_installed("xgboost")
  withr::local_seed(1)
  d <- data.frame(x = rnorm(600), sex = rep(c("F", "M", NA), 200))
  d$t <- rbinom(600, 1, plogis(d$x))
  d$y <- 2 * d$t + d$x + rnorm(600)
  before <- .Random.seed
  res <- expect_no_warning(estimate_ate_aipw(d, "t", "y", c("x", "sex")))
  expect_identical(.Random.seed, before)
  expect_equal(res$ate, 2, tolerance = 0.15)
  expect_true(res$ci_low < res$ate && res$ate < res$ci_high)
  expect_identical(estimate_ate_aipw(d, "t", "y", c("x", "sex")), res)

  small <- data.frame(x = rnorm(60), t = c(1, 1, 1, rep(0, 57)), y = rnorm(60, 10))
  suppressWarnings(expect_warning(estimate_ate_aipw(small, "t", "y", "x"), "Fewer than 5 treated"))  # one per fold
})

test_that("AIPW refuses a treatment that is not 0/1 and too few rows", {
  skip_if_not_installed("rsample")
  skip_if_not_installed("xgboost")
  for (t in list(c(1, 2), c(0.2, 0.7), c(0, NA), c(1, 1))) {
    expect_error(estimate_ate_aipw(data.frame(t = rep(t, 10), y = 1:20, x = 1:20), "t", "y", "x"), "coded 0/1")
  }
  expect_error(estimate_ate_aipw(data.frame(t = 0:1, y = 0:1, x = 0:1), "t", "y", "x"), "at least 2")
})
