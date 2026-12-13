# Validation M2d: calibration against glm and net benefit against a hand calculation.
# Same deterministic data and reference values as tests/test_calibration_reference.py.

cal_i <- 0:399
cal_p <- ((cal_i * 37) %% 97 + 1) / 100
cal_y <- as.integer(((cal_i * 7919) %% 100) < 90 * cal_p + 3)

test_that("calibration fit matches glm", {
  c <- .calibration_fit(cal_y, cal_p)
  expect_equal(c$intercept, -0.2088866227980246, tolerance = 1e-8)
  expect_equal(c$slope, 0.8481193303619333, tolerance = 1e-8)
  expect_equal(c$intercept_se, 0.1170012496008871, tolerance = 1e-6)
  expect_equal(c$slope_se, 0.0969927691620511, tolerance = 1e-6)
  expect_equal(c$citl, -0.223209167849713, tolerance = 1e-8)
  z <- stats::qlogis(cal_p)
  m <- stats::glm(cal_y ~ z, family = stats::binomial())
  expect_equal(unname(stats::coef(m)), c(c$intercept, c$slope), tolerance = 1e-6)
})

test_that("net benefit matches a hand calculation and refuses bad input", {
  y <- c(1, 1, 0, 0, 1, 0)
  p <- c(0.9, 0.4, 0.35, 0.2, 0.1, 0.6)
  nb <- decision_curve_analysis(y, p, threshold_range = c(0.3, 0.3))$net_benefit
  expect_equal(nb$model[1], 2 / 6 - 2 / 6 * 0.3 / 0.7)
  expect_equal(nb$all[1], 0.5 - 0.5 * 0.3 / 0.7)
  expect_error(decision_curve_analysis(c(1, 0, 1), c(0.2, NA, 0.4)), "y_prob")
  expect_error(decision_curve_analysis(c(1, 0, 1), c(0.2, Inf, 0.4)), "y_prob")
  expect_error(decision_curve_analysis(c(1, 2, 1), c(0.2, 0.3, 0.4)), "y_true")
  expect_error(.calibration_fit(c(1, 0, 1), c(0.2, NA, 0.4)), "calibration")
})
