# Milestone 1 survival checks (validation checklist 1.1 / 1.2), against survival::survfit.
# Same data and reference values as tests/test_survival_validation.py.

ref <- data.frame(time = c(0, 1, 2, 2, 2, 3, 4, 4, 5, 6, 7, 8),
                  status = c(1, 1, 0, 1, 2, 2, 1, 0, 2, 0, 1, 0))
surv_ref <- c(0.9166667, 0.8333333, 0.6666667, 0.5714286, 0.4761905, 0.3571429, 0.3571429, 0.1785714, 0.1785714)
se_ref <- c(0.07978559, 0.10758287, 0.13608276, 0.14621895, 0.14968563, 0.15242214, 0.15242214, 0.14748561, 0.14748561)
ll95_lo <- c(0.53897718, 0.48171494, 0.33701893, 0.25380278, 0.18228999, 0.09826535, 0.09826535, 0.01217169, 0.01217169)
ll80_lo <- c(0.7308396, 0.6364867, 0.4616511, 0.3658627, 0.2788882, 0.1735361, 0.1735361, 0.0413949, 0.0413949)
ll80_hi <- c(0.9761440, 0.9290653, 0.8084024, 0.7323786, 0.6498040, 0.5459069, 0.5459069, 0.3937803, 0.3937803)
cif1_ref <- c(0.08333333, 0.16666667, 0.25, 0.25, 0.3452381, 0.3452381, 0.3452381, 0.52380952, 0.52380952)
cif2_ref <- c(0, 0, 0.08333333, 0.17857143, 0.17857143, 0.29761905, 0.29761905, 0.29761905, 0.29761905)

test_that("KM matches survfit with an event at time 0, tied events and tied censoring", {
  tl <- estimate_km_survival(ref)$timeline
  expect_equal(tl$time, c(0, 1, 2, 3, 4, 5, 6, 7, 8))
  expect_equal(tl$n_at_risk, c(12, 11, 10, 7, 6, 4, 3, 2, 1))
  expect_equal(tl$n_events, c(1, 1, 2, 1, 1, 1, 0, 1, 0))
  expect_equal(tl$survival, surv_ref, tolerance = 1e-6)
  expect_equal(tl$std_err, se_ref, tolerance = 1e-6)
  expect_equal(tl$ci_lower, ll95_lo, tolerance = 1e-6)
  if (requireNamespace("survival", quietly = TRUE)) {
    f <- survival::survfit(survival::Surv(time, status > 0) ~ 1, data = ref, conf.type = "log-log")
    expect_equal(tl$survival, f$surv, tolerance = 1e-8)
    expect_equal(tl$ci_upper, f$upper, tolerance = 1e-6)
  }
})

test_that("alpha sets the critical value for KM, CIF and Fine-Gray", {
  tl <- estimate_km_survival(ref, alpha = 0.2)$timeline
  expect_equal(tl$ci_lower, ll80_lo, tolerance = 1e-6)
  expect_equal(tl$ci_upper, ll80_hi, tolerance = 1e-6)
  wide <- estimate_cif(ref, alpha = 0.01)$summary
  narrow <- estimate_cif(ref, alpha = 0.5)$summary
  expect_lt(wide$cif_primary_30d_ci_lower, narrow$cif_primary_30d_ci_lower)
  d <- ref
  d$g <- rep(c(0, 1), 6)
  a <- fine_gray_estimator(d, group_col = "g", alpha = 0.05)
  b <- fine_gray_estimator(d, group_col = "g", alpha = 0.2)
  expect_gt(b$ci_lower, a$ci_lower)
  expect_lt(b$ci_upper, a$ci_upper)
  expect_equal(b$conf_level, 0.8)
  for (bad in list(0, 1, -0.1, NA_real_, "x")) expect_error(estimate_km_survival(ref, alpha = bad), "alpha")
})

test_that("Fine-Gray matches cmprsk::crr", {
  d <- ref
  d$g <- rep(c(0, 1), 6)
  fg <- fine_gray_estimator(d, group_col = "g")
  # crr(time, status, g, gtol = 1e-14): coefficient and sqrt(var)
  expect_equal(fg$log_shr, -0.383807424521095, tolerance = 1e-10)
  expect_equal(fg$std_err, 0.847000199949529, tolerance = 1e-10)
  if (requireNamespace("cmprsk", quietly = TRUE)) {
    set.seed(11)
    n <- 150
    g <- stats::rbinom(n, 1, 0.5)
    sim <- data.frame(time = round(stats::rexp(n, 0.05 * (1 + g))), status = sample(0:2, n, TRUE, prob = c(0.3, 0.45, 0.25)), g = g)
    ref_fit <- cmprsk::crr(sim$time, sim$status, sim$g, gtol = 1e-14, maxiter = 200)
    fg <- fine_gray_estimator(sim, group_col = "g")
    expect_equal(fg$log_shr, unname(ref_fit$coef), tolerance = 1e-8)
    expect_equal(fg$std_err, sqrt(ref_fit$var[1, 1]), tolerance = 1e-8)
  }
  overall <- fine_gray_estimator(ref)
  expect_equal(overall$shr, 1)
  expect_true(is.na(overall$std_err))
})

test_that("CIF standard errors and intervals match survfit", {
  tl <- estimate_cif(ref)$cif_table
  expect_equal(tl$cif_primary_se, c(0.07978559231, 0.10758287073, 0.125, 0.125, 0.14074520726, 0.14074520726,
                                    0.14074520726, 0.17515389981, 0.17515389981), tolerance = 1e-9)
  if (requireNamespace("survival", quietly = TRUE)) {
    set.seed(2)
    d2 <- data.frame(time = round(stats::rexp(300, 0.1)), status = sample(0:2, 300, TRUE))
    tl <- estimate_cif(d2)$cif_table
    ms <- survival::survfit(survival::Surv(time, factor(status, 0:2)) ~ 1, data = d2)
    i <- match(tl$time, ms$time)
    ok <- !is.na(i)
    expect_equal(tl$cif_primary_se[ok], ms$std.err[i[ok], 2], tolerance = 1e-9)
    expect_equal(tl$cif_competing_se[ok], ms$std.err[i[ok], 3], tolerance = 1e-9)
    expect_equal(tl$cif_primary_ci_lower[ok], ms$lower[i[ok], 2], tolerance = 1e-9)
    expect_equal(tl$cif_competing_ci_upper[ok], ms$upper[i[ok], 3], tolerance = 1e-9)
  }
})

test_that("CIF matches Aalen-Johansen and stays coherent", {
  tl <- estimate_cif(ref)$cif_table
  expect_equal(tl$cif_primary, cif1_ref, tolerance = 1e-6)
  expect_equal(tl$cif_competing, cif2_ref, tolerance = 1e-6)
  expect_true(all(diff(tl$cif_primary) >= -1e-12))
  expect_true(all(diff(tl$cif_competing) >= -1e-12))
  expect_equal(tl$cif_primary + tl$cif_competing, 1 - tl$survival, tolerance = 1e-9)
})

test_that("one event type absent: competing-only is not counted as primary", {
  s <- estimate_cif(data.frame(time = 1:4, status = c(2, 0, 2, 0)))$summary
  expect_equal(s$cif_primary_30d, 0)
  expect_equal(s$cif_competing_30d, 0.625)
  s <- estimate_cif(data.frame(time = 1:4, status = c(1, 0, 1, 0)))$summary
  expect_equal(s$cif_primary_30d, 0.625)
  expect_equal(s$cif_competing_30d, 0)
  s <- estimate_cif(data.frame(time = 1:3, status = c(0, 0, 0)))$summary
  expect_equal(c(s$cif_primary_30d, s$cif_competing_30d), c(0, 0))
})

test_that("all events reach zero survival without NaN", {
  tl <- estimate_km_survival(data.frame(time = 1:3, status = c(1, 1, 1)))$timeline
  expect_equal(utils::tail(tl$survival, 1), 0)
  expect_true(all(is.finite(tl$std_err)))
})

test_that("custom event codes are honoured", {
  d <- ref
  d$status <- c(0, 7, 9)[d$status + 1]
  tl <- estimate_cif(d, event_code = 7L, competing_code = 9L)$cif_table
  expect_equal(tl$cif_primary, cif1_ref, tolerance = 1e-6)
  expect_equal(tl$cif_competing, cif2_ref, tolerance = 1e-6)
  sw <- estimate_cif(ref, event_code = 2L, competing_code = 1L)$cif_table
  expect_equal(sw$cif_primary, cif2_ref, tolerance = 1e-6)
  expect_error(estimate_cif(ref, event_code = 1L, competing_code = 1L), "differ")
})

test_that("bad times and status codes are refused, not dropped", {
  cases <- list(
    list(c(-1, 2), c(1, 0), "negative"),
    list(c(NA, 2), c(1, 0), "missing or non-finite"),
    list(c(Inf, 2), c(1, 0), "missing or non-finite"),
    list(c(1, 2), c(3, 0), "unsupported code"),
    list(c(1, 2), c(-1, 0), "unsupported code"),
    list(c(1, 2), c(NA, 0), "whole-number"),
    list(c(1, 2), c(0.5, 0), "whole-number")
  )
  for (cc in cases) {
    d <- data.frame(time = cc[[1]], status = cc[[2]])
    expect_error(estimate_km_survival(d), cc[[3]])
    expect_error(estimate_cif(d), cc[[3]])
    expect_error(fine_gray_estimator(d), cc[[3]])
  }
})
