test_that("verify_federated_manifests passes on matching manifests and fails on mismatch", {
  m1 <- list(
    packages = list(omopduckdb = "0.48.0"),
    cdm_version = "v5.4",
    vocabulary_version = "v5.0 2026-01-01"
  )
  m2 <- list(
    packages = list(omopduckdb = "0.48.0"),
    cdm_version = "v5.4",
    vocabulary_version = "v5.0 2026-01-01"
  )
  res <- federated_meta_analysis(
    estimates = c(0.4, 0.6),
    std_errors = c(0.1, 0.12),
    sites = c("Site A", "Site B"),
    manifests = list("Site A" = m1, "Site B" = m2)
  )
  expect_equal(nrow(res$manifests), 2L)

  # Mismatched vocabulary_version must fail loudly
  m2_bad_vocab <- m2
  m2_bad_vocab$vocabulary_version <- "v5.0 2025-01-01"
  expect_error(
    federated_meta_analysis(
      estimates = c(0.4, 0.6),
      std_errors = c(0.1, 0.12),
      sites = c("Site A", "Site B"),
      manifests = list("Site A" = m1, "Site B" = m2_bad_vocab)
    ),
    "vocabulary_version"
  )

  # Mismatched package_version via JSON files on disk
  f1 <- tempfile(fileext = ".json")
  f2 <- tempfile(fileext = ".json")
  on.exit(unlink(c(f1, f2)), add = TRUE)
  jsonlite::write_json(m1, f1, auto_unbox = TRUE)
  m2_bad_pkg <- m2
  m2_bad_pkg$packages$omopduckdb <- "0.47.0"
  jsonlite::write_json(m2_bad_pkg, f2, auto_unbox = TRUE)
  expect_error(
    verify_federated_manifests(list("Site A" = f1, "Site B" = f2)),
    "package_version"
  )
})
