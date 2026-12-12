# AUPRC must not depend on row order when scores are tied (independent review R-001, 2026-12-12). Same fixtures and expected values as
# tests/test_auprc_ties.py: average precision over distinct score thresholds, each group of tied scores one threshold (the definition of
# sklearn.metrics.average_precision_score and of average_precision()).
auprc_fixtures <- list(
  two_tied = list(y = c(1, 0), p = c(0.5, 0.5), ap = 0.5),
  two_tied_reversed = list(y = c(0, 1), p = c(0.5, 0.5), ap = 0.5),
  all_tied = list(y = c(1, 0, 0, 1, 0), p = rep(0.3, 5), ap = 0.4),
  tied_block = list(y = c(1, 0, 1, 1, 0), p = c(0.9, 0.5, 0.5, 0.5, 0.1), ap = 5 / 6),
  no_ties = list(y = c(1, 0, 1, 0, 0, 1), p = c(0.9, 0.8, 0.7, 0.4, 0.3, 0.2), ap = (1 + 2 / 3 + 3 / 6) / 3)
)

test_that("AUPRC fixtures give the threshold-group value (same as the Python twin and sklearn)", {
  for (nm in names(auprc_fixtures)) {
    f <- auprc_fixtures[[nm]]
    expect_equal(.m_auprc(f$y, f$p), f$ap, tolerance = 1e-12, info = nm)
    expect_equal(average_precision(f$y, f$p), f$ap, tolerance = 1e-12, info = nm)
  }
  expect_equal(.m_auprc(c(1, 0), c(.5, .5)), .m_auprc(c(0, 1), c(.5, .5)))
})

test_that("AUPRC is the same under any row order, tied scores included", {
  set.seed(7)
  for (trial in 1:20) {
    n <- sample(5:300, 1)
    y <- rbinom(n, 1, 0.3); y[1:2] <- c(1, 0)
    p <- round(runif(n), sample(1:2, 1))
    ref <- average_precision(y, p)
    expect_equal(.m_auprc(y, p), ref, tolerance = 1e-12)
    expect_equal(.tr_auprc(y, p), ref, tolerance = 1e-12)
    for (k in 1:5) {
      o <- sample.int(n)
      expect_equal(.m_auprc(y[o], p[o]), ref, tolerance = 1e-12)
    }
  }
})

test_that("weighted AUPRC equals AUPRC of the repeated rows and does not depend on row order", {
  set.seed(8)
  for (trial in 1:10) {
    n <- sample(10:200, 1)
    y <- rbinom(n, 1, 0.25); y[1:2] <- c(1, 0)
    p <- round(runif(n), 1)
    w <- tabulate(sample.int(n, n, replace = TRUE), nbins = n); w[1:2] <- pmax(w[1:2], 1)
    got <- .weighted_metrics(.weighted_prepare(y, p), w)
    expect_equal(got$auprc, .m_auprc(rep(y, w), rep(p, w)), tolerance = 1e-9)
    o <- sample.int(n)
    again <- .weighted_metrics(.weighted_prepare(y[o], p[o]), w[o])
    expect_equal(again$auprc, got$auprc, tolerance = 1e-12)
    expect_equal(again$auroc, got$auroc, tolerance = 1e-12)
  }
})
