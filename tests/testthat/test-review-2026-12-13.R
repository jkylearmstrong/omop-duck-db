# External review of 2026-12-13 (commit a540d24): ETL re-run contract (F1), site_id in SQL text (F5), vocabulary load
# failures (F13), deterministic source de-duplication (F14), Laplace noise helper (F2), googledrive guard (F17).

sample_dir <- function() normalizePath(file.path(testthat::test_path(), "..", "fixtures", "pcornet_sample"))

n_rows <- function(db, table) {
  con <- DBI::dbConnect(duckdb::duckdb(), dbdir = db, read_only = TRUE)
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE))
  DBI::dbGetQuery(con, sprintf("SELECT count(*) AS n FROM %s", table))$n
}

test_that("a second full etl_pcornet run refuses unless overwrite = TRUE, and overwrite empties every ETL table", {
  db <- tempfile(fileext = ".duckdb")
  on.exit(unlink(db), add = TRUE)
  build_schema(db_path = db)
  utils::capture.output(etl_pcornet(sample_dir(), db, key_check = "ignore"))
  first <- vapply(c("person", "visit_occurrence", "device_exposure", "payer_plan_period", "cost"),
                  function(t) as.numeric(n_rows(db, t)), numeric(1))
  expect_gt(first[["person"]], 0)
  expect_error(utils::capture.output(etl_pcornet(sample_dir(), db, key_check = "ignore")),
               "already holds ETL output.*person.*overwrite = TRUE")
  expect_equal(as.numeric(n_rows(db, "person")), first[["person"]])

  con <- DBI::dbConnect(duckdb::duckdb(), dbdir = db)
  DBI::dbExecute(con, paste("INSERT INTO device_exposure (device_exposure_id, person_id, device_concept_id,",
                            "device_exposure_start_date, device_type_concept_id) VALUES (990001, 1, 0, DATE '2020-01-01', 32817)"))
  DBI::dbExecute(con, paste("INSERT INTO cost (cost_id, cost_event_id, cost_domain_id, cost_type_concept_id)",
                            "VALUES (990001, 1, 'Visit', 32817)"))
  DBI::dbDisconnect(con, shutdown = TRUE)
  utils::capture.output(etl_pcornet(sample_dir(), db, key_check = "ignore", overwrite = TRUE))
  again <- vapply(names(first), function(t) as.numeric(n_rows(db, t)), numeric(1))
  expect_equal(again, first)
})

test_that("site_id must be a whole number before it reaches SQL text", {
  sfx <- omopduckdb:::.site_suffix_sql
  expect_equal(sfx(3L), "-3")
  expect_equal(sfx(3), "-3")
  expect_equal(sfx("007"), "-007")
  for (bad in list("1'; DROP TABLE person; --", "x'y", "Site A", "", TRUE, 1.5, NA)) {
    expect_error(sfx(bad), "site_id must be a whole number")
  }
  db <- tempfile(fileext = ".duckdb")
  on.exit(unlink(db), add = TRUE)
  expect_error(etl_pcornet(sample_dir(), db, site_id = "1' OR '1'='1", disambiguate_patids = TRUE),
               "site_id must be a whole number")
})

test_that("a duplicated FACILITYID keeps the same row whatever the input order", {
  picks <- character(0)
  for (ord in list(c("A", "B"), c("B", "A"))) {
    src <- file.path(tempfile(), "src")
    dir.create(src, recursive = TRUE)
    file.copy(list.files(sample_dir(), full.names = TRUE), src)
    rows <- c(A = "F1,Clinic type A", B = "F1,Clinic type B")
    writeLines(c("FACILITYID,FACILITY_TYPE", rows[ord]), file.path(src, "facility.csv"))
    db <- tempfile(fileext = ".duckdb")
    build_schema(db_path = db)
    utils::capture.output(etl_pcornet(src, db, key_check = "ignore"))
    con <- DBI::dbConnect(duckdb::duckdb(), dbdir = db, read_only = TRUE)
    picks <- c(picks, DBI::dbGetQuery(con, "SELECT place_of_service_source_value AS p FROM care_site WHERE care_site_source_value = 'F1'")$p)
    DBI::dbDisconnect(con, shutdown = TRUE)
    unlink(db)
  }
  expect_length(unique(picks), 1L)
})

test_that("a partial vocabulary load warns and returns FALSE", {
  db <- tempfile(fileext = ".duckdb")
  on.exit(unlink(db), add = TRUE)
  build_schema(db_path = db)
  vocab <- tempfile()
  dir.create(vocab)
  writeLines("concept_id\tconcept_name", file.path(vocab, "CONCEPT.csv"))
  res <- NULL
  expect_warning(utils::capture.output(res <- load_vocabulary(vocab, db)), "vocabulary is incomplete")
  expect_false(res)
})

test_that("with_laplace_noise draws Laplace noise once, and refuses bad input", {
  con <- DBI::dbConnect(duckdb::duckdb())
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE), add = TRUE)
  DBI::dbExecute(con, "CREATE TABLE agg AS SELECT i AS cell, 1000000 AS n_patients FROM range(20000) t(i)")
  out <- with_laplace_noise(con, "agg", "n_patients", epsilon = 0.1, seed = 0.25)
  x <- DBI::dbGetQuery(con, sprintf("SELECT n_patients FROM %s ORDER BY cell", out))$n_patients - 1e6
  scale <- 10
  expect_lt(abs(mean(x)), 0.5)
  expect_lt(abs(mean(abs(x)) - scale), 0.5)
  expect_lt(abs(mean(x^2) - 2 * scale^2), 20)
  expect_lt(abs(mean(abs(x) > scale * log(20)) - 0.05), 0.01)
  expect_equal(DBI::dbGetQuery(con, sprintf("SELECT n_patients FROM %s ORDER BY cell", out))$n_patients - 1e6, x)
  expect_error(with_laplace_noise(con, "agg", "n_patients", epsilon = 0), "epsilon")
  expect_error(with_laplace_noise(con, "agg", character(0)), "count_columns")
  expect_error(with_laplace_noise(con, "agg", "nope"), "not in agg")
  expect_error(with_laplace_noise(con, "agg; DROP TABLE agg", "n_patients"))
})

test_that("gdrive helpers name the missing googledrive package", {
  src <- paste(deparse(body(gdrive_upload_snapshot)), collapse = "\n")
  expect_match(src, ".require_packages(\"googledrive\"", fixed = TRUE)
  src <- paste(deparse(body(gdrive_download_latest)), collapse = "\n")
  expect_match(src, ".require_packages(\"googledrive\"", fixed = TRUE)
})

# --- Second part: F23 missing discharge, F12 lab units / qualitative results, F6 drug era + observation period, F22 ---

copy_sample <- function() {
  src <- file.path(tempfile(), "src")
  dir.create(src, recursive = TRUE)
  file.copy(list.files(sample_dir(), full.names = TRUE), src)
  src
}

# Run the ETL on a copy of the sample whose encounter.csv is changed by edit(header, rows); return the ENCOUNTER audit and db.
encounter_audit <- function(edit) {
  src <- copy_sample()
  enc <- readLines(file.path(src, "encounter.csv"))
  header <- strsplit(enc[1], ",")[[1]]
  rows <- lapply(strsplit(enc[-1], ",", fixed = TRUE), function(r) { length(r) <- length(header); r[is.na(r)] <- ""; r })
  rows <- edit(header, rows)
  writeLines(c(enc[1], vapply(rows, paste, character(1), collapse = ",")), file.path(src, "encounter.csv"))
  db <- tempfile(fileext = ".duckdb")
  build_schema(db_path = db)
  audit <- NULL
  out <- utils::capture.output(etl_pcornet(src, db, key_check = "ignore", date_audit_callback = function(x) audit <<- x))
  list(audit = Filter(function(a) identical(a$source, "ENCOUNTER"), audit)[[1]], db = db, out = out)
}

first_ip <- function(header, rows) {
  which(vapply(rows, function(r) r[match("ENC_TYPE", header)] %in% c("IP", "EI"), logical(1)))[1]
}

test_that("inpatient stays with no or an unparseable discharge date are counted in the ENCOUNTER audit", {
  for (bad in c("", "not-a-date")) {
    res <- encounter_audit(function(h, rows) { rows[[first_ip(h, rows)]][match("DISCHARGE_DATE", h)] <- bad; rows })
    expect_equal(as.numeric(res$audit$end_date_from_admit$inpatient), 1)
    if (identical(bad, "")) expect_true(any(grepl("1 inpatient (IP/EI) stay(s) have no discharge date", res$out, fixed = TRUE)))
    unlink(res$db)
  }
})

test_that("the discharge audit leaves out orphan and unadmitted encounters, and counts a duplicate as the loader keeps it", {
  res <- encounter_audit(function(h, rows) {
    ip <- rows[[first_ip(h, rows)]]
    orphan <- ip; orphan[match(c("ENCOUNTERID", "PATID", "DISCHARGE_DATE"), h)] <- c("FAKE-ORPHAN-E1", "FAKE-NOT-IN-DEMOGRAPHIC", "")
    unadm <- ip; unadm[match(c("ENCOUNTERID", "ADMIT_DATE", "DISCHARGE_DATE"), h)] <- c("FAKE-NOADMIT-E1", "", "")
    c(rows, list(orphan, unadm))
  })
  expect_equal(as.numeric(res$audit$end_date_from_admit$inpatient), 0)
  unlink(res$db)
  id <- NULL
  res <- encounter_audit(function(h, rows) {
    ip <- rows[[first_ip(h, rows)]]
    id <<- ip[match("ENCOUNTERID", h)]
    dup <- ip; dup[match("DISCHARGE_DATE", h)] <- ""
    c(rows, list(dup))
  })
  con <- DBI::dbConnect(duckdb::duckdb(), dbdir = res$db, read_only = TRUE)
  zero_day <- DBI::dbGetQuery(con, sprintf("SELECT COUNT(*) AS n FROM visit_occurrence WHERE visit_source_value = '%s'
                                           AND visit_end_date = visit_start_date", id))$n
  expect_equal(DBI::dbGetQuery(con, sprintf("SELECT COUNT(*) AS n FROM visit_occurrence WHERE visit_source_value = '%s'", id))$n, 1)
  DBI::dbDisconnect(con, shutdown = TRUE)
  expect_equal(as.numeric(res$audit$end_date_from_admit$inpatient), as.numeric(zero_day))
  unlink(res$db)
})

unit_concepts_sql <- "INSERT INTO concept VALUES
  (8554, 'percent', 'Unit', 'UCUM', 'Unit', 'S', '%', DATE '1970-01-01', DATE '2099-12-31', NULL),
  (8713, 'gram per deciliter', 'Unit', 'UCUM', 'Unit', 'S', 'g/dL', DATE '1970-01-01', DATE '2099-12-31', NULL),
  (8840, 'milligram per deciliter', 'Unit', 'UCUM', 'Unit', 'S', 'mg/dL', DATE '1970-01-01', DATE '2099-12-31', NULL),
  (8504, 'gram', 'Unit', 'UCUM', 'Unit', 'S', 'g', DATE '1970-01-01', DATE '2099-12-31', NULL),
  (9999101, 'Gauss', 'Unit', 'UCUM', 'Unit', 'S', 'G', DATE '1970-01-01', DATE '2099-12-31', NULL),
  (8555, 'second', 'Unit', 'UCUM', 'Unit', 'S', 's', DATE '1970-01-01', DATE '2099-12-31', NULL),
  (9999102, 'Siemens', 'Unit', 'UCUM', 'Unit', 'S', 'S', DATE '1970-01-01', DATE '2099-12-31', NULL),
  (45884084, 'Positive', 'Meas Value', 'LOINC', 'Answer', 'S', 'LA6576-8', DATE '1970-01-01', DATE '2099-12-31', NULL),
  (9191, 'Positive', 'Meas Value', 'SNOMED', 'Qualifier Value', 'S', '10828004', DATE '1970-01-01', DATE '2099-12-31', NULL),
  (9189, 'Negative', 'Meas Value', 'SNOMED', 'Qualifier Value', 'S', '260385009', DATE '1970-01-01', DATE '2099-12-31', NULL),
  (4126681, 'Detected', 'Meas Value', 'SNOMED', 'Qualifier Value', 'S', '260373001', DATE '1970-01-01', DATE '2099-12-31', NULL),
  (9190, 'Not detected', 'Meas Value', 'SNOMED', 'Qualifier Value', 'S', '260415000', DATE '1970-01-01', DATE '2099-12-31', NULL),
  (9999103, 'Indeterminate', 'Meas Value', 'SNOMED', 'Qualifier Value', 'S', '82334004', DATE '1970-01-01', DATE '2099-12-31', NULL),
  (9999104, 'Borderline', 'Meas Value', 'SNOMED', 'Qualifier Value', 'S', '52101004', DATE '1970-01-01', DATE '2099-12-31', NULL)"

# id, LOINC, date, RESULT_NUM, RESULT_UNIT, RESULT_QUAL, expected unit_concept_id, expected value_as_concept_id
# (the same cases as tests/test_review_2026_12_13.py::_LAB_CASES)
lab_cases <- read.csv(text = "id,loinc,d,num,unit,qual,u,v
L01,4548-4,2024-01-05,7.2,%,,8554,0
L02,1751-7,2024-02-10,3.9,G/DL,,8713,0
L03,2345-7,2024-02-10,99,mg/dl,,8840,0
L04,1751-7,2024-02-11,4.0,g,,8504,0
L05,1751-7,2024-02-12,4.0,G,,9999101,0
L06,1751-7,2024-02-13,4.0,s,,8555,0
L07,1751-7,2024-02-14,4.0,S,,9999102,0
L08,1751-7,2024-02-15,4.0,SEC,,8555,0
L09,1751-7,2024-02-16,4.0,furlongs,,0,0
L10,1751-7,2024-02-17,4.0,Mg/dL,,8840,0
L11,94500-6,2024-03-01,,,POSITIVE,0,9191
L12,94500-6,2024-03-02,,,Negative,0,9189
L13,94500-6,2024-03-03,,,DETECTED,0,4126681
L14,94500-6,2024-03-04,,,not detected,0,9190
L15,94500-6,2024-03-05,,,UNDETECTED,0,9190
L16,94500-6,2024-03-06,,,INDETERMINATE,0,9999103
L17,94500-6,2024-03-07,,,BORDERLINE,0,9999104
L18,94500-6,2024-03-08,,,NI,0,0
L19,94500-6,2024-03-09,,,UN,0,0
L20,94500-6,2024-03-10,,,OT,0,0
L21,94500-6,2024-03-11,,,UNDETERMINED,0,0
L22,94500-6,2024-03-12,,,EQUIVOCAL,0,0
L23,94500-6,2024-03-13,,,positive?,0,0", colClasses = "character", na.strings = character(0))

test_that("lab units map exactly or through the reviewed spellings, results through the reviewed list, unmapped ones counted", {
  src <- copy_sample()
  writeLines(c("LAB_RESULT_CM_ID,PATID,ENCOUNTERID,LAB_LOINC,RESULT_DATE,RESULT_NUM,RESULT_UNIT,RESULT_QUAL,RAW_LAB_NAME,PROVIDERID",
               sprintf("%s,FAKE-P002,FAKE-E002,%s,%s,%s,%s,%s,Lab,FAKE-PR002", lab_cases$id, lab_cases$loinc, lab_cases$d,
                       lab_cases$num, lab_cases$unit, lab_cases$qual)), file.path(src, "lab_result_cm.csv"))
  db <- tempfile(fileext = ".duckdb")
  on.exit(unlink(db), add = TRUE)
  build_schema(db_path = db)
  con <- DBI::dbConnect(duckdb::duckdb(), dbdir = db)
  DBI::dbExecute(con, unit_concepts_sql)
  DBI::dbDisconnect(con, shutdown = TRUE)
  audit <- NULL
  out <- utils::capture.output(etl_pcornet(src, db, key_check = "ignore", date_audit_callback = function(x) audit <<- x))
  con <- DBI::dbConnect(duckdb::duckdb(), dbdir = db, read_only = TRUE)
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE), add = TRUE)
  m <- DBI::dbGetQuery(con, "SELECT measurement_source_value || '@' || CAST(measurement_date AS VARCHAR) AS k,
                                    unit_concept_id AS u, value_as_concept_id AS v, unit_source_value AS us,
                                    value_source_value AS vs FROM measurement")
  rownames(m) <- m$k
  for (i in seq_len(nrow(lab_cases))) {
    r <- m[sprintf("%s@%s", lab_cases$loinc[i], lab_cases$d[i]), ]
    expect_equal(as.numeric(c(r$u, r$v)), as.numeric(c(lab_cases$u[i], lab_cases$v[i])), label = lab_cases$id[i])
    expect_equal(r$us, if (nzchar(lab_cases$unit[i])) lab_cases$unit[i] else NA_character_, label = lab_cases$id[i])
  }
  lab <- Filter(function(a) identical(a$source, "LAB_RESULT_CM"), audit)[[1]]$concept_mapping
  expect_equal(lab$unit_unmapped, 1L)
  expect_equal(lab$unit_unmapped_top, list(furlongs = 1L))
  expect_equal(lab$result_unmapped, 3L)
  expect_setequal(names(lab$result_unmapped_top), c("UNDETERMINED", "EQUIVOCAL", "POSITIVE?"))
  expect_true(any(grepl("1 row(s) have a unit with no UCUM concept (most common: furlongs=1)", out, fixed = TRUE)))
})

era_con <- function(exposures) {
  db <- tempfile(fileext = ".duckdb")
  build_schema(db_path = db)
  con <- DBI::dbConnect(duckdb::duckdb(), dbdir = db)
  DBI::dbExecute(con, "INSERT INTO concept VALUES
    (1112807, 'aspirin', 'Drug', 'RxNorm', 'Ingredient', 'S', '1191', DATE '1970-01-01', DATE '2099-12-31', NULL),
    (19059056, 'aspirin 81 MG Oral Tablet', 'Drug', 'RxNorm', 'Clinical Drug', 'S', '243670', DATE '1970-01-01', DATE '2099-12-31', NULL),
    (19073183, 'aspirin 325 MG Oral Tablet', 'Drug', 'RxNorm', 'Clinical Drug', 'S', '198466', DATE '1970-01-01', DATE '2099-12-31', NULL),
    (99999001, 'no ingredient drug', 'Drug', 'RxNorm', 'Clinical Drug', 'S', 'x', DATE '1970-01-01', DATE '2099-12-31', NULL)")
  DBI::dbExecute(con, "INSERT INTO concept_ancestor VALUES (1112807, 1112807, 0, 0), (1112807, 19059056, 1, 1),
                       (1112807, 19073183, 1, 1)")
  for (x in exposures) {
    DBI::dbExecute(con, sprintf("INSERT INTO drug_exposure (drug_exposure_id, person_id, drug_concept_id, drug_exposure_start_date,
                                 drug_exposure_end_date, drug_type_concept_id) VALUES (%s, 1, %s, DATE '%s', DATE '%s', 32817)",
                                x[[1]], x[[2]], x[[3]], x[[4]]))
  }
  con
}

eras <- function(con) {
  DBI::dbGetQuery(con, "SELECT drug_concept_id AS c, CAST(drug_era_start_date AS VARCHAR) AS s,
                               CAST(drug_era_end_date AS VARCHAR) AS e, drug_exposure_count AS n, gap_days AS g
                        FROM drug_era ORDER BY drug_era_start_date")
}

test_that("drug eras count uncovered calendar days (same cases as Python)", {
  A <- 19059056; B <- 19073183
  cases <- list(
    list(list(list(1, A, "2020-01-01", "2020-01-20"), list(2, A, "2020-02-01", "2020-03-02")), c("2020-01-01", "2020-03-02", 2, 11)),
    list(list(list(1, A, "2020-01-01", "2020-01-10"), list(2, B, "2020-01-11", "2020-01-20")), c("2020-01-01", "2020-01-20", 2, 0)),
    list(list(list(1, A, "2020-01-01", "2020-01-10"), list(2, B, "2020-01-05", "2020-01-20")), c("2020-01-01", "2020-01-20", 2, 0)),
    list(list(list(1, A, "2020-01-01", "2020-01-01"), list(2, B, "2020-01-01", "2020-01-01")), c("2020-01-01", "2020-01-01", 2, 0)),
    list(list(list(1, A, "2020-01-01", "2020-01-10"), list(2, A, "2020-01-16", "2020-01-25"), list(3, B, "2020-02-01", "2020-02-05")),
         c("2020-01-01", "2020-02-05", 3, 11)),
    list(list(list(1, A, "2020-01-01", "2020-01-01"), list(2, A, "2020-01-31", "2020-01-31"), list(3, A, "2020-03-03", "2020-03-03")),
         c("2020-01-01", "2020-01-31", 2, 29, "2020-03-03", "2020-03-03", 1, 0))
  )
  for (cs in cases) {
    con <- era_con(cs[[1]])
    utils::capture.output(build_drug_era(con))
    e <- eras(con)
    got <- as.character(unlist(lapply(seq_len(nrow(e)), function(i) c(e$s[i], e$e[i], e$n[i], e$g[i]))))
    expect_equal(got, as.character(cs[[2]]))
    expect_true(all(e$c == 1112807))
    DBI::dbDisconnect(con, shutdown = TRUE)
  }
})

test_that("a missing drug end date is start + days_supply - 1, else the start date", {
  con <- era_con(list())
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE), add = TRUE)
  DBI::dbExecute(con, "ALTER TABLE drug_exposure ALTER COLUMN drug_exposure_end_date DROP NOT NULL")
  DBI::dbExecute(con, "INSERT INTO drug_exposure (drug_exposure_id, person_id, drug_concept_id, drug_exposure_start_date,
                       drug_exposure_end_date, days_supply, drug_type_concept_id) VALUES
                       (1, 1, 19059056, DATE '2020-02-01', NULL, 30, 32817), (2, 2, 19059056, DATE '2020-02-01', NULL, 1, 32817),
                       (3, 3, 19059056, DATE '2020-02-01', NULL, 0, 32817), (4, 4, 19059056, DATE '2020-02-01', NULL, NULL, 32817)")
  DBI::dbExecute(con, omopduckdb:::.DRUG_ERA_INGREDIENT_SQL)
  e <- DBI::dbGetQuery(con, "SELECT person_id AS p, CAST(drug_era_end_date AS VARCHAR) AS e FROM drug_era ORDER BY person_id")
  expect_equal(e$e, c("2020-03-01", "2020-02-01", "2020-02-01", "2020-02-01"))
})

test_that("exposures without an ingredient are reported; legacy keeps eras per drug concept", {
  con <- era_con(list(list(1, 19059056, "2020-01-01", "2020-01-10"), list(2, 19073183, "2020-01-05", "2020-01-20"),
                      list(3, 99999001, "2020-01-01", "2020-01-02")))
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE), add = TRUE)
  out <- utils::capture.output(build_drug_era(con))
  expect_true(any(grepl("1 mapped drug exposure(s) have no RxNorm ingredient", out, fixed = TRUE)))
  utils::capture.output(build_drug_era(con, by = "legacy"))
  ids <- DBI::dbGetQuery(con, "SELECT DISTINCT drug_concept_id AS c FROM drug_era")$c
  expect_setequal(as.numeric(ids), c(19059056, 19073183, 99999001))
  expect_error(build_drug_era(con, by = "drug"))
})

test_that("a dispensing ends on the last day of its supply", {
  for (cs in list(c("30", "2024-03-01"), c("1", "2024-02-01"), c("0", "2024-02-01"), c("", "2024-02-01"),
                  c("-5", "2024-02-01"), c("abc", "2024-02-01"))) {
    src <- copy_sample()
    unlink(file.path(src, c("prescribing.csv", "med_admin.csv", "dispensing.csv")))
    writeLines(c("DISPENSINGID,PATID,PRESCRIBINGID,DISPENSING_DATE,NDC,DISPENSING_SUP,DISPENSING_AMT",
                 sprintf("D1,FAKE-P001,,2024-02-01,00000000001,%s,30", cs[[1]])), file.path(src, "dispensing.csv"))
    db <- tempfile(fileext = ".duckdb")
    build_schema(db_path = db)
    utils::capture.output(etl_pcornet(src, db, key_check = "ignore"))
    con <- DBI::dbConnect(duckdb::duckdb(), dbdir = db, read_only = TRUE)
    d <- DBI::dbGetQuery(con, "SELECT CAST(drug_exposure_start_date AS VARCHAR) AS s, CAST(drug_exposure_end_date AS VARCHAR) AS e
                               FROM drug_exposure")
    DBI::dbDisconnect(con, shutdown = TRUE)
    unlink(db)
    expect_equal(c(d$s, d$e), c("2024-02-01", cs[[2]]), label = paste("supply", cs[[1]]))
  }
})

test_that("observation periods reach death, devices and observations unless event_domains = 'legacy'", {
  db <- tempfile(fileext = ".duckdb")
  on.exit(unlink(db), add = TRUE)
  build_schema(db_path = db)
  con <- DBI::dbConnect(duckdb::duckdb(), dbdir = db)
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE), add = TRUE)
  DBI::dbExecute(con, "INSERT INTO visit_occurrence (visit_occurrence_id, person_id, visit_concept_id, visit_start_date,
                 visit_end_date, visit_type_concept_id) VALUES (1, 1, 9201, DATE '2020-01-01', DATE '2020-01-03', 32817),
                 (2, 2, 9201, DATE '2020-01-01', DATE '2020-01-03', 32817)")
  DBI::dbExecute(con, "INSERT INTO death (person_id, death_date, death_type_concept_id) VALUES (1, DATE '2020-06-01', 32817)")
  DBI::dbExecute(con, "INSERT INTO device_exposure (device_exposure_id, person_id, device_concept_id,
                 device_exposure_start_date, device_type_concept_id) VALUES (1, 2, 0, DATE '2019-12-01', 32817)")
  DBI::dbExecute(con, "INSERT INTO observation (observation_id, person_id, observation_concept_id, observation_date,
                 observation_type_concept_id) VALUES (1, 2, 0, DATE '2020-04-01', 32817)")
  spans <- function() DBI::dbGetQuery(con, "SELECT person_id AS p, CAST(observation_period_start_date AS VARCHAR) AS s,
                                                   CAST(observation_period_end_date AS VARCHAR) AS e
                                            FROM observation_period ORDER BY person_id")
  utils::capture.output(build_observation_period(con, max_date = "2021-01-01"))
  expect_equal(spans()$s, c("2020-01-01", "2019-12-01"))
  expect_equal(spans()$e, c("2020-06-01", "2020-04-01"))
  utils::capture.output(build_observation_period(con, max_date = "2021-01-01", event_domains = "legacy"))
  expect_equal(spans()$s, c("2020-01-01", "2020-01-01"))
  expect_equal(spans()$e, c("2020-01-03", "2020-01-03"))
})

test_that("visit_type 'inpatient' covers 262 and 9201, 'inpatient_only' keeps 9201", {
  vt <- omopduckdb:::.STUDY_VISIT_TYPES
  expect_setequal(vt$inpatient, c(262, 9201))
  expect_equal(vt$inpatient_only, 9201)
})

test_that("load_cdm_source takes the ETL and documentation references", {
  db <- tempfile(fileext = ".duckdb")
  on.exit(unlink(db), add = TRUE)
  build_schema(db_path = db)
  con <- DBI::dbConnect(duckdb::duckdb(), dbdir = db)
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE), add = TRUE)
  utils::capture.output(load_cdm_source(con))
  expect_equal(DBI::dbGetQuery(con, "SELECT cdm_etl_reference AS r FROM cdm_source")$r,
               "https://github.com/jkylearmstrong/omop-duck-db")
  utils::capture.output(load_cdm_source(con, cdm_etl_reference = "https://example.org/site-etl",
                                        source_documentation_reference = "local docs"))
  r <- DBI::dbGetQuery(con, "SELECT cdm_etl_reference AS e, source_documentation_reference AS d FROM cdm_source")
  expect_equal(c(r$e, r$d), c("https://example.org/site-etl", "local docs"))
})

test_that("federated views align columns by name across sites, NULL plus a warning where a site lacks one", {
  dir <- tempfile(); dir.create(dir)
  a <- file.path(dir, "a.duckdb"); b <- file.path(dir, "b.duckdb")
  con <- DBI::dbConnect(duckdb::duckdb(), dbdir = a)
  DBI::dbExecute(con, "CREATE TABLE person (person_id BIGINT, year_of_birth INTEGER)")
  DBI::dbExecute(con, "INSERT INTO person VALUES (1, 1950)")
  DBI::dbDisconnect(con, shutdown = TRUE)
  con <- DBI::dbConnect(duckdb::duckdb(), dbdir = b)
  DBI::dbExecute(con, "CREATE TABLE person (year_of_birth INTEGER, person_id BIGINT, site_note VARCHAR)")
  DBI::dbExecute(con, "INSERT INTO person VALUES (1950, 1, 'x')")
  DBI::dbDisconnect(con, shutdown = TRUE)
  expect_warning(fed <- create_federated_consortium(c("Site A" = a, "Site B" = b)), "v_person: column site_note is missing at Site A")
  on.exit(DBI::dbDisconnect(fed, shutdown = TRUE), add = TRUE)
  r <- DBI::dbGetQuery(fed, "SELECT site_anon, person_id, year_of_birth, site_note FROM v_person ORDER BY site_anon")
  expect_equal(as.numeric(r$person_id), c(1, 1))
  expect_equal(as.numeric(r$year_of_birth), c(1950, 1950))
  expect_equal(r$site_note, c(NA, "x"))
})
