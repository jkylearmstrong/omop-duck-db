# Review 2026-12-13 (second review), findings 2 and 3. Same cases as tests/test_survival_group_and_conf_level.py:
# fine_gray_estimator() refuses group columns that are not exactly two non-missing values, and a custom alpha is
# labelled with its own level in results, print output and plots.

.sgc_data <- function(n = 120L) {
  i <- seq_len(n) - 1L
  data.frame(time_days = 1 + (i * 7L) %% 30L, status = (i * 5L) %% 3L,
             grp = ifelse(i %% 2L == 0L, "a", "b"), three = c("a", "b", "c")[i %% 3L + 1L],
             stringsAsFactors = FALSE)
}

test_that("a binary group still fits", {
  res <- fine_gray_estimator(.sgc_data(), group_col = "grp")
  expect_equal(res$group_name, "grp (b vs a)")
  expect_true(is.finite(res$shr))
})

test_that("three levels, one level, missing values and an unknown column are refused", {
  df <- .sgc_data()
  expect_error(fine_gray_estimator(df, group_col = "three"), "exactly two")
  one <- df
  one$grp <- "a"
  expect_error(fine_gray_estimator(one, group_col = "grp"), "exactly two")
  miss <- df
  miss$grp[4] <- NA
  expect_error(fine_gray_estimator(miss, group_col = "grp"), "missing")
  expect_error(fine_gray_estimator(df, group_col = "no_such_column"), "not found")
})

test_that("a factor group with an unused third level is accepted as two groups", {
  df <- .sgc_data()
  df$grp <- factor(df$grp, levels = c("a", "b", "unused"))
  expect_equal(fine_gray_estimator(df, group_col = "grp")$group_name, "grp (b vs a)")
})

test_that("custom alpha is carried into results and labels", {
  df <- .sgc_data()
  fg <- fine_gray_estimator(df, group_col = "grp", alpha = 0.2)
  expect_equal(fg$conf_level, 0.8)
  expect_equal(as.data.frame(fg)$conf_level, 0.8)
  out <- paste(utils::capture.output(print(fg)), collapse = "\n")
  expect_match(out, "80% CI", fixed = TRUE)
  expect_false(grepl("95%", out, fixed = TRUE))
  expect_equal(estimate_km_survival(df, alpha = 0.2)$summary$conf_level, 0.8)
  cif <- estimate_cif(df, alpha = 0.1)
  expect_equal(cif$summary$conf_level, 0.9)
  out <- paste(utils::capture.output(print(cif)), collapse = "\n")
  expect_match(out, "90% CI", fixed = TRUE)
  expect_equal(omopduckdb:::.surv_level_text(0.975), "97.5")
})

test_that("the KM plot draws with a custom level", {
  df <- .sgc_data()
  df$status <- as.integer(df$status == 1L)
  km <- estimate_km_survival(df, alpha = 0.2)
  f <- tempfile(fileext = ".pdf")
  grDevices::pdf(f)
  on.exit(unlink(f), add = TRUE)
  expect_no_error(plot(km))
  grDevices::dev.off()
  # the legend text is built from the result's level
  expect_equal(sprintf("%s%% CI", omopduckdb:::.surv_level_text(km$summary$conf_level)), "80% CI")
})
