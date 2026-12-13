# Review 2026-12-13, F1 follow-up: every SMD uses cobalt's convention for a zero pooled SD (R/smd.R). Same cases as
# tests/test_smd_zero_variance_everywhere.py. cobalt 5.1.0 reference: continuous 1.8973666, binary 2.0 for a 1/0 split of 5/5.

test_that("SMD helpers match cobalt for separated and equal constants", {
  expect_equal(omopduckdb:::.smd_continuous(1, 0, 5, 0, 0, 5), 1.8973666, tolerance = 1e-6)
  expect_equal(omopduckdb:::.smd_binary(1, 5, 0, 5), 2)
  expect_equal(omopduckdb:::.smd_continuous(2, 0, 5, 2, 0, 5), 0)
  expect_equal(omopduckdb:::.smd_binary(1, 5, 1, 5), 0)
  x1 <- c(1, 2, 4); x0 <- c(3, 3.5, 7, 9)
  expect_equal(omopduckdb:::.smd_whole_sample_var(mean(x1), sd(x1), 3, mean(x0), sd(x0), 4), stats::var(c(x1, x0)))
  expect_equal(omopduckdb:::.smd_continuous(1, 1, 10, 0, 1, 10), 1)
})

test_that("table1 SMDs are finite for separated constants", {
  expect_equal(omopduckdb:::.calc_smd_cont(rep(1, 5), rep(0, 5)), 1.8973666, tolerance = 1e-6)
  expect_equal(omopduckdb:::.calc_smd_bin(1, 0, 5, 5), 2)
  expect_equal(omopduckdb:::.calc_smd_cont(rep(3, 5), rep(3, 5)), 0)
})

test_that("table1 SMDs match cobalt live", {
  skip_if_not_installed("cobalt")
  tr <- rep(c(1, 0), each = 5)
  expect_equal(omopduckdb:::.calc_smd_cont(rep(1, 5), rep(0, 5)),
               unname(abs(cobalt::col_w_smd(cbind(x = tr), tr, std = TRUE, bin.vars = FALSE))), tolerance = 1e-6)
  expect_equal(omopduckdb:::.calc_smd_bin(1, 0, 5, 5),
               unname(abs(cobalt::col_w_smd(cbind(x = tr), tr, std = TRUE, bin.vars = TRUE))), tolerance = 1e-6)
})

test_that("parity SMD is finite for two different constant columns", {
  legacy <- data.frame(id = 1:10, v = rep(1, 10))
  omop <- data.frame(id = 1:10, v = rep(0, 10))
  res <- audit_matrix_parity(legacy, omop, "id", min_cell = NULL)
  led <- if (is.data.frame(res)) res else res$ledger
  smd <- led$smd[led$column == "v"]
  expect_true(is.finite(smd))
  expect_equal(abs(smd), 1 / stats::sd(c(rep(1, 10), rep(0, 10))), tolerance = 1e-6)
})
