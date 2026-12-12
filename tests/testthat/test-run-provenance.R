# 0.49.0: provenance stamp in run manifests and the version / options check before pooling sites (synthetic data only).

.prov_cdm <- function(vocab = "v5.0 01-JAN-26", rows = 3L) {
  con <- DBI::dbConnect(duckdb::duckdb())
  DBI::dbExecute(con, "CREATE TABLE person (person_id BIGINT, gender_concept_id INTEGER)")
  DBI::dbExecute(con, sprintf("INSERT INTO person SELECT range, 8507 FROM range(%d)", rows))
  DBI::dbExecute(con, "CREATE TABLE vocabulary (vocabulary_id VARCHAR, vocabulary_name VARCHAR, vocabulary_version VARCHAR)")
  DBI::dbExecute(con, sprintf("INSERT INTO vocabulary VALUES ('None', 'OMOP Standardized Vocabularies', '%s'), ('LOINC', 'LOINC', '2.80')", vocab))
  DBI::dbExecute(con, "CREATE TABLE cdm_source (cdm_source_name VARCHAR, vocabulary_version VARCHAR, cdm_version VARCHAR)")
  DBI::dbExecute(con, "INSERT INTO cdm_source VALUES ('synthetic', 'from cdm_source', 'v5.4')")
  con
}

test_that("run_provenance stamps versions, the vocabulary release and the DQD fingerprint", {
  skip_if_not_installed("duckdb")
  con <- .prov_cdm()
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE))
  p <- run_provenance(con)
  expect_setequal(names(p), c("package", "package_version", "language", "language_version", "duckdb_version",
                              "vocabulary_version", "cdm_version", "database_fingerprint", "database_tables"))
  expect_identical(p$cdm_version, "v5.4")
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

test_that("a database with central vocabulary views is fingerprinted alone and attached", {
  skip_if_not_installed("duckdb")
  dir <- withr::local_tempdir()
  vocab <- gsub("\\\\", "/", file.path(dir, "central_vocabulary.duckdb"))
  site <- file.path(dir, "site.duckdb")
  v <- DBI::dbConnect(duckdb::duckdb(), vocab)
  DBI::dbExecute(v, "CREATE TABLE vocabulary (vocabulary_id VARCHAR, vocabulary_version VARCHAR)")
  DBI::dbExecute(v, "INSERT INTO vocabulary VALUES ('None', 'v5.0 01-JAN-26')")
  DBI::dbDisconnect(v, shutdown = TRUE)
  con <- DBI::dbConnect(duckdb::duckdb(), site)
  DBI::dbExecute(con, sprintf("ATTACH '%s' AS central_vocab (READ_ONLY)", vocab))
  DBI::dbExecute(con, "CREATE TABLE person (person_id BIGINT)")
  DBI::dbExecute(con, "CREATE VIEW vocabulary AS SELECT * FROM central_vocab.vocabulary")
  attached <- run_provenance(con)
  expect_identical(attached$vocabulary_version, "v5.0 01-JAN-26")
  DBI::dbExecute(con, "CREATE TEMP VIEW person AS SELECT 1 AS person_id")
  expect_identical(run_provenance(con)$database_fingerprint, attached$database_fingerprint)
  DBI::dbDisconnect(con, shutdown = TRUE)
  con <- DBI::dbConnect(duckdb::duckdb(), site, read_only = TRUE)
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE))
  alone <- expect_no_warning(run_provenance(con))
  expect_match(alone$database_fingerprint, "^sha256:")
  expect_identical(alone$database_fingerprint, attached$database_fingerprint)
  expect_identical(alone$database_tables, 2L)
  expect_null(alone$vocabulary_version)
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
  list(provenance = list(package_version = pkg, duckdb_version = duck, vocabulary_version = vocab, cdm_version = "5.4"), options = options)
}

test_that("check_pooling_compatibility passes alike sites and names every difference", {
  opt <- list(preset = "package")
  rep <- check_pooling_compatibility(list(`Site A` = .man(options = opt), `Site B` = .man(duck = "2.0.3", options = opt)))
  expect_length(rep$differences, 0L)
  err <- tryCatch(check_pooling_compatibility(list(`Site A` = .man(options = opt), `Site B` = .man(pkg = "0.48.0", duck = "1.5.6", options = opt),
                                                   `Site C` = .man(vocab = NULL, options = opt))), pooling_compatibility_error = function(e) e)
  expect_s3_class(err, "pooling_compatibility_error")
  expect_match(conditionMessage(err), "0.48.0: Site B", fixed = TRUE)
  expect_match(conditionMessage(err), "1.5: Site B", fixed = TRUE)
  expect_match(conditionMessage(err), "unknown: Site C", fixed = TRUE)
  expect_setequal(vapply(err$report$differences, `[[`, "", "check"), c("package_version", "duckdb_version", "vocabulary_version"))
  expect_identical(check_pooling_compatibility(list(`Site A` = .man(options = opt), `Site B` = .man(pkg = "0.48.0", options = opt)),
                                               allow = "package_version")$allowed, "package_version")
  expect_error(check_pooling_compatibility(list(`Site A` = .man(options = opt)), allow = "typo"), "unknown")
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

test_that("cdm_version is stamped and compared by major.minor", {
  skip_if_not_installed("duckdb")
  con <- .prov_cdm()
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE))
  DBI::dbExecute(con, "ALTER TABLE cdm_source DROP COLUMN cdm_version")
  expect_null(run_provenance(con)$cdm_version)
})

test_that("cdm_version, top-level and extra keys are compared, and unrecorded checks are listed", {
  base <- list(package_version = "0.49.0", duckdb_version = "2.0.1", vocabulary_version = "v5.0 01-JAN-26")
  pm <- function(...) list(provenance = utils::modifyList(base, list(...)))
  rep <- check_pooling_compatibility(list(`Site A` = pm(cdm_version = "v5.4"), `Site B` = pm(cdm_version = "5.4.0")), checks = "cdm_version")
  expect_length(rep$differences, 0L)
  expect_identical(names(rep$values$cdm_version), "5.4")
  expect_error(check_pooling_compatibility(list(`Site A` = pm(cdm_version = "v5.4"), `Site B` = pm(cdm_version = "v5.3.1"))),
               class = "pooling_compatibility_error")
  expect_error(check_pooling_compatibility(list(`Site A` = pm(cdm_version = "v5.4"), `Site B` = pm())),
               class = "pooling_compatibility_error")
  a <- list(package_version = "0.49.0", extra = list(vocabulary_version = "v5.0 01-JAN-26", cdm_version = "5.4"))
  b <- list(package_version = "0.49.0", vocabulary_version = "v5.0 01-JAN-26", cdm_version = "v5.4")
  expect_error(check_pooling_compatibility(list(`Site A` = a, `Site B` = b)),
               "duckdb_version was not recorded by any site -> unknown: Site A, Site B")
  expect_length(check_pooling_compatibility(list(`Site A` = a))$differences, 0L)  # one site: nothing is pooled
  rep <- check_pooling_compatibility(list(`Site A` = a, `Site B` = b), allow = c("duckdb_version", "options"))
  expect_identical(rep$allowed, c("duckdb_version", "options"))
  expect_error(check_pooling_compatibility(list(`Site A` = a, `Site B` = b), allow = "duckdb_version"),
               "options was not recorded by any site")  # options like versions
  expect_identical(rep$unrecorded, c("duckdb_version", "options"))
  b$vocabulary_version <- "v5.0 30-AUG-25"
  expect_error(check_pooling_compatibility(list(`Site A` = a, `Site B` = b)), "vocabulary_version")
})

test_that("federated_meta_analysis checks manifests before pooling", {
  m <- list(provenance = list(package_version = "0.49.0", duckdb_version = "2.0.1", vocabulary_version = "v5.0 01-JAN-26", cdm_version = "5.4"),
            options = list(preset = "package"))
  other <- m; other$provenance$vocabulary_version <- "v5.0 30-AUG-25"
  res <- federated_meta_analysis(estimates = c(0.2, 0.3), std_errors = c(0.1, 0.1), sites = c("Site A", "Site B"),
                                 manifests = list(`Site A` = m, `Site B` = m))
  expect_length(res$compatibility$differences, 0L)
  expect_null(federated_meta_analysis(estimates = c(0.2, 0.3), std_errors = c(0.1, 0.1))$compatibility)
  expect_error(federated_meta_analysis(estimates = c(0.2, 0.3), std_errors = c(0.1, 0.1),
                                       manifests = list(`Site A` = m, `Site B` = other)), class = "pooling_compatibility_error")
  res <- federated_meta_analysis(estimates = c(0.2, 0.3), std_errors = c(0.1, 0.1),
                                 manifests = list(`Site A` = m, `Site B` = other), allow_mismatch = "vocabulary_version")
  expect_identical(res$compatibility$allowed, "vocabulary_version")
})

test_that("verify_manifest also checks the output files a Python manifest lists", {
  d <- withr::local_tempdir()
  out <- file.path(d, "out.csv")
  writeLines("a", out)
  man <- file.path(d, "m.json")
  jsonlite::write_json(list(inputs = stats::setNames(list(), character()),
                            outputs = stats::setNames(list(digest::digest(file = out, algo = "sha256")), out)),
                       man, auto_unbox = TRUE)
  expect_no_error(verify_manifest(man))
  writeLines("b", out)
  expect_error(verify_manifest(man), "SHA-256 changed")
})

test_that("an 'Unknown' vocabulary release is unrecorded, not a release two sites share", {
  m <- function(v) list(provenance = list(package_version = "0.49.0", vocabulary_version = v))
  expect_error(check_pooling_compatibility(list(A = m("Unknown"), B = m("unknown "))), "vocabulary_version was not recorded by any site")
  expect_true("vocabulary_version" %in% check_pooling_compatibility(list(A = m("Unknown"), B = m("unknown ")), allow = "all")$unrecorded)
  expect_error(check_pooling_compatibility(list(A = m("Unknown"), B = m("v5.0 29-AUG-26"))), "vocabulary_version")
  con <- DBI::dbConnect(duckdb::duckdb())
  withr::defer(DBI::dbDisconnect(con, shutdown = TRUE))
  DBI::dbExecute(con, "CREATE TABLE cdm_source AS SELECT 'Unknown' AS vocabulary_version, '5.4' AS cdm_version")
  expect_null(run_provenance(con)$vocabulary_version)
})

test_that("federated_meta_analysis warns when a pooled site has no manifest", {
  expect_warning(federated_meta_analysis(estimates = c(0.2, 0.3), std_errors = c(0.1, 0.1), sites = c("A", "B"),
                                         manifests = list(A = list(provenance = list(package_version = "0.49.0")))), "not checked")
})
