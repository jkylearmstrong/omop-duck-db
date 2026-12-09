# 0.49.0: provenance stamp in run manifests and the version / options check before pooling sites (synthetic data only).

.prov_cdm <- function(vocab = "v5.0 01-JAN-26", rows = 3L) {
  con <- DBI::dbConnect(duckdb::duckdb())
  DBI::dbExecute(con, "CREATE TABLE person (person_id BIGINT, gender_concept_id INTEGER)")
  DBI::dbExecute(con, sprintf("INSERT INTO person SELECT range, 8507 FROM range(%d)", rows))
  DBI::dbExecute(con, "CREATE TABLE vocabulary (vocabulary_id VARCHAR, vocabulary_name VARCHAR, vocabulary_version VARCHAR)")
  DBI::dbExecute(con, sprintf("INSERT INTO vocabulary VALUES ('None', 'OMOP Standardized Vocabularies', '%s'), ('LOINC', 'LOINC', '2.80')", vocab))
  DBI::dbExecute(con, "CREATE TABLE cdm_source (cdm_source_name VARCHAR, vocabulary_version VARCHAR)")
  DBI::dbExecute(con, "INSERT INTO cdm_source VALUES ('synthetic', 'from cdm_source')")
  con
}

test_that("run_provenance stamps versions, the vocabulary release and the DQD fingerprint", {
  skip_if_not_installed("duckdb")
  con <- .prov_cdm()
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE))
  p <- run_provenance(con)
  expect_setequal(names(p), c("package", "package_version", "language", "language_version", "duckdb_version",
                              "vocabulary_version", "database_fingerprint", "database_tables"))
  expect_identical(p$language, "R")
  expect_identical(p$vocabulary_version, "v5.0 01-JAN-26")
  expect_identical(p$database_fingerprint, dqd_provenance(con)$database_fingerprint)
  expect_identical(p$database_tables, 3L)
  DBI::dbExecute(con, "INSERT INTO person VALUES (99, 8532)")
  expect_false(identical(run_provenance(con)$database_fingerprint, p$database_fingerprint))
  DBI::dbExecute(con, "DELETE FROM vocabulary WHERE vocabulary_id = 'None'")
  expect_identical(run_provenance(con)$vocabulary_version, "from cdm_source")
  expect_null(run_provenance()$database_fingerprint)
})

test_that("write_run_manifest carries provenance and options", {
  skip_if_not_installed("duckdb")
  con <- .prov_cdm()
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE))
  path <- tempfile(fileext = ".json")
  write_run_manifest(run_manifest("unit", con = con, options = list(preset = "package")), path)
  m <- jsonlite::fromJSON(path, simplifyVector = FALSE)
  expect_identical(m$manifest_version, 2L)
  expect_match(m$provenance$database_fingerprint, "^sha256:")
  expect_identical(m$options$preset, "package")
})

.man <- function(pkg = "0.49.0", duck = "2.0.1", vocab = "v5.0 01-JAN-26", options = NULL) {
  list(provenance = list(package_version = pkg, duckdb_version = duck, vocabulary_version = vocab), options = options)
}

test_that("check_pooling_compatibility passes alike sites and names every difference", {
  rep <- check_pooling_compatibility(list(`Site A` = .man(), `Site B` = .man(duck = "2.0.3")))
  expect_length(rep$differences, 0L)
  err <- tryCatch(check_pooling_compatibility(list(`Site A` = .man(), `Site B` = .man(pkg = "0.48.0", duck = "1.5.6"),
                                                   `Site C` = .man(vocab = NULL))), pooling_compatibility_error = function(e) e)
  expect_s3_class(err, "pooling_compatibility_error")
  expect_match(conditionMessage(err), "0.48.0: Site B", fixed = TRUE)
  expect_match(conditionMessage(err), "1.5: Site B", fixed = TRUE)
  expect_match(conditionMessage(err), "unknown: Site C", fixed = TRUE)
  expect_setequal(vapply(err$report$differences, `[[`, "", "check"), c("package_version", "duckdb_version", "vocabulary_version"))
  expect_identical(check_pooling_compatibility(list(`Site A` = .man(), `Site B` = .man(pkg = "0.48.0")),
                                               allow = "package_version")$allowed, "package_version")
  expect_error(check_pooling_compatibility(list(`Site A` = .man()), allow = "typo"), "unknown")
})

test_that("options are compared key by key, and version 1 manifests and JSON paths are read", {
  a <- .man(options = list(window = c("2017-01-01", "2022-09-30"), preset = "package"))
  b <- .man(options = list(preset = "package", window = c("2018-01-01", "2022-09-30")))
  expect_error(check_pooling_compatibility(list(`Site A` = a, `Site B` = b)), "options \\(keys: window\\)")
  expect_error(check_pooling_compatibility(list(`Site A` = a, `Site B` = .man())), "options not recorded")
  # key order does not matter
  b2 <- .man(options = list(preset = "package", window = c("2017-01-01", "2022-09-30")))
  expect_length(check_pooling_compatibility(list(`Site A` = a, `Site B` = b2))$differences, 0L)
  v1 <- tempfile(fileext = ".json")
  jsonlite::write_json(list(packages = list(`omop-duck-db` = "0.49.0", duckdb = "2.0.1"),
                            vocabulary = list(vocabulary_version = "v5.0 01-JAN-26")), v1, auto_unbox = TRUE)
  rep <- check_pooling_compatibility(list(`Site A` = .man(), `Site B` = v1),
                                     checks = c("package_version", "duckdb_version", "vocabulary_version"))
  expect_length(rep$differences, 0L)
})
