# Built-in concept ids carry the right meaning, and the scores and helpers built on them (mirror of tests/test_clinical_concepts.py).

.cc_names <- function() {
  ext <- system.file("extdata", package = "omopduckdb")
  dqd <- utils::read.csv(file.path(ext, "dqd", "OMOP_CDMv5.4_Concept_Level.csv"), colClasses = "character")
  lim <- utils::read.csv(file.path(ext, "physiologic_limits.csv"), colClasses = "character")
  com <- do.call(rbind, lapply(c("charlson_codes.csv", "elixhauser_codes.csv", "charlson_codes_hierarchy.csv"), function(f)
    utils::read.csv(file.path(ext, "comorbidity", f), colClasses = "character")[, c("code_system", "code", "note")]))
  com <- com[com$code_system == "SNOMED_ANCESTOR", ]
  sets <- do.call(rbind, lapply(list.files(file.path(ext, "concept_sets"), "[.]json$", recursive = TRUE, full.names = TRUE), function(f) {
    items <- jsonlite::fromJSON(f, simplifyVector = FALSE)$expression$items
    do.call(rbind, lapply(items, function(i) if (!is.null(i$concept$CONCEPT_ID) && !is.null(i$concept$CONCEPT_NAME))
      data.frame(id = as.character(i$concept$CONCEPT_ID), name = i$concept$CONCEPT_NAME)))
  }))
  all <- rbind(data.frame(id = dqd$conceptId, name = dqd$conceptName), sets, data.frame(id = lim$concept_id, name = lim$name),
               data.frame(id = com$code, name = sub(" \\(any.*", "", com$note)))
  # looked up in a full Athena vocabulary, 2026-12-22 (tests/fixtures/confirmed_concept_names.csv), and the Circe definition's name
  seen <- c("443729" = "Peripheral circulatory disorder due to type 2 diabetes mellitus", "201254" = "Type 1 diabetes mellitus",
            "443730" = "Disorder of nervous system due to diabetes mellitus", "443731" = "Renal disorder due to type 2 diabetes mellitus",
            "443732" = "Disorder due to type 2 diabetes mellitus", "443733" = "Disorder of eye due to type 2 diabetes mellitus",
            "443734" = "Ketoacidosis due to type 2 diabetes mellitus", "443735" = "Coma due to diabetes mellitus",
            "4016045" = "Diabetic - good control", "4024659" = "Gestational diabetes mellitus",
            "4058243" = "Diabetes mellitus during pregnancy, childbirth and the puerperium", "444094" = "Finding related to pregnancy")
  all <- rbind(all, data.frame(id = names(seen), name = unname(seen)))
  all <- all[!duplicated(all$id), ]
  stats::setNames(all$name, all$id)
}

.cc_meaning <- c(heart_rate = "^heart rate", systolic_bp = "^systolic", diastolic_bp = "^diastolic", bun = "^urea nitrogen",
                 creatinine = "^creatinine \\[", sodium = "^sodium \\[", potassium = "^potassium \\[", chloride = "^chloride \\[",
                 bicarbonate = "^(bicarbonate|carbon dioxide, total)", anion_gap = "^anion gap", egfr = "^glomerular filtration rate",
                 glucose = "glucose \\[mass", calcium = "^calcium \\[", albumin = "^albumin \\[", bilirubin_total = "^bilirubin\\.total",
                 wbc = "^leukocytes \\[#", platelets = "^platelets \\[#", hemoglobin = "^hemoglobin \\[mass")

.cc_expect <- function(ids, name, names_) {
  label <- names_[as.character(ids)]
  expect_true(all(!is.na(label) & grepl(.cc_meaning[[name]], label, ignore.case = TRUE)),
              info = paste(name, paste(ids, label, sep = " = ", collapse = "; ")))
}

test_that("every built-in lab, vital and condition id has the right official name", {
  nm <- .cc_names()
  for (n in setdiff(names(.cc_meaning), c("heart_rate", "systolic_bp", "diastolic_bp"))) .cc_expect(omopduckdb:::.lab_ids(n), n, nm)
  for (n in names(VELOCITY_CONCEPTS)) .cc_expect(VELOCITY_CONCEPTS[[n]], sub("^lab_", "", n), nm)
  for (n in names(KNOWN_UNIT_CONVERSIONS)) {
    .cc_expect(KNOWN_UNIT_CONVERSIONS[[n]]$concept_ids, if (n == "total_bilirubin") "bilirubin_total" else n, nm)
  }
  for (tab in list(omopduckdb:::.CONDITION_ANCESTORS, omopduckdb:::.WITHOUT_ANCESTOR,
                   omopduckdb:::.CONDITION_EXCLUDED)) for (ids in tab) {
    expect_identical(unname(nm[as.character(ids)]), names(ids))
  }
})

.cc_cdm <- function(labs = list(), conditions = integer(), n_prior = 0L, ancestors = NULL) {
  con <- DBI::dbConnect(duckdb::duckdb())
  for (s in c(
    "CREATE TABLE person (person_id INT, gender_concept_id INT, year_of_birth INT, month_of_birth INT, day_of_birth INT, birth_datetime TIMESTAMP)",
    "INSERT INTO person VALUES (1, 8507, 1960, 1, 1, NULL)",
    "CREATE TABLE visit_occurrence (visit_occurrence_id INT, person_id INT, visit_concept_id INT, visit_start_date DATE, visit_end_date DATE)",
    "INSERT INTO visit_occurrence VALUES (1, 1, 9201, '2020-06-01', '2020-06-03')",
    "CREATE TABLE measurement (measurement_id INT, person_id INT, measurement_concept_id INT, measurement_date DATE, value_as_number DOUBLE, measurement_source_value VARCHAR)",
    "CREATE TABLE condition_occurrence (condition_occurrence_id INT, person_id INT, condition_concept_id INT, condition_start_date DATE, condition_source_value VARCHAR)",
    "CREATE TABLE procedure_occurrence (procedure_occurrence_id INT, person_id INT, procedure_date DATE)",
    "CREATE TABLE cohort AS SELECT 1 AS subject_id, 1 AS visit_occurrence_id, DATE '2020-06-01' AS cohort_start_date, DATE '2020-06-03' AS cohort_end_date"
  )) DBI::dbExecute(con, s)
  for (k in seq_along(labs)) {
    l <- labs[[k]]
    DBI::dbExecute(con, sprintf("INSERT INTO measurement VALUES (%d, 1, %d, '2020-06-01', %f, '%s')", k, l[[1]], l[[2]], l[[3]]))
  }
  for (cid in conditions) DBI::dbExecute(con, sprintf("INSERT INTO condition_occurrence VALUES (1, 1, %d, '2020-05-01', '')", cid))
  for (k in seq_len(n_prior)) {
    DBI::dbExecute(con, sprintf("INSERT INTO visit_occurrence VALUES (%d, 1, 9201, DATE '2020-05-01' - %d, DATE '2020-05-02' - %d)",
                                100L + k, k * 10L, k * 10L))
  }
  if (!is.null(ancestors)) DBI::dbWriteTable(con, "concept_ancestor", ancestors)
  con
}

.cc_score <- function(name, ...) {
  con <- .cc_cdm(...)
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE))
  calculate_bedside_scores(con, scores = name)[[paste0(name, "_score")]]
}

test_that("normal labs add no HOSPITAL point and low ones add one each", {
  skip_if_not_installed("duckdb")
  base <- .cc_score("hospital")
  normal <- list(list(3023103L, 4.1, "potassium"), list(3010813L, 7, "wbc"), list(3023599L, 88, "mcv"), list(3004501L, 6, "glucose"),
                 list(3014576L, 101, "chloride"), list(3004410L, 6.1, "hemoglobin a1c"), list(0L, 6.1, "Hemoglobin A1c"))
  expect_identical(.cc_score("hospital", labs = normal), base)
  expect_identical(.cc_score("hospital", labs = list(list(3000963L, 9, "hgb"))), base + 1L)
  expect_identical(.cc_score("hospital", labs = list(list(0L, 130, "SODIUM"), list(0L, 9, "HGB"))), base + 2L)
  expect_identical(vapply(c(0L, 1L, 2L, 5L, 6L), function(n) .cc_score("hospital", n_prior = n), integer(1)), base + c(0L, 0L, 2L, 2L, 5L))
})

test_that("SOFA and CHA2DS2-VASc read the right labs and conditions", {
  skip_if_not_installed("duckdb")
  expect_identical(.cc_score("sofa", labs = list(list(3013650L, 4, "neutrophils"), list(3012888L, 60, "diastolic"))), 0L)
  expect_identical(.cc_score("sofa", labs = list(list(3024929L, 90, "platelets"))), 2L)
  expect_identical(.cc_score("sofa", labs = list(list(3027598L, 60, ""))), 1L)
  expect_identical(.cc_score("chads_vasc", conditions = 316866L), 1L)
  tree <- data.frame(ancestor_concept_id = c(201820L, 316139L, 255573L), descendant_concept_id = c(999001L, 999002L, 999003L))
  expect_identical(.cc_score("chads_vasc", conditions = c(999001L, 999002L, 999003L), ancestors = tree), 2L)
})

test_that("the study's diabetes diagnosis is diabetes, complications included", {
  skip_if_not_installed("duckdb")
  tree <- data.frame(ancestor_concept_id = c(201820L, 442793L, 442793L, 201820L, 4024659L, 201820L, 4058243L, 201820L, 444094L),
                     descendant_concept_id = c(999001L, 443731L, 999002L, 4024659L, 999003L, 999004L, 999004L, 999005L, 999005L))
  ids <- c(201820L, 201826L, 443731L, 4016045L, 999001L, 999002L, 999003L, 999004L, 999005L, 4024659L, 4058243L, 435222L, 316866L)
  con <- .cc_cdm(ancestors = tree)
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE))
  DBI::dbWriteTable(con, "ids", data.frame(cid = ids))
  counted <- function(ref) {
    sql <- paste("SELECT cid FROM ids WHERE", omopduckdb:::.condition_predicate_ref(ref, "diabetes", "cid"))
    sort(DBI::dbGetQuery(con, sql)$cid)
  }
  expect_equal(counted("concept_ancestor"), sort(ids[1:6]))
  expect_equal(counted(NULL), sort(ids[1:4]))
})

test_that("velocity labs are not swapped and acute trajectories use one analyte", {
  skip_if_not_installed("duckdb")
  con <- .cc_cdm(labs = list(list(3014576L, 101, ""), list(3028437L, 160, ""), list(3019550L, 139, ""), list(3023103L, 4.2, ""),
                             list(3051825L, 1.0, ""), list(3016723L, 1.6, ""), list(3020564L, 141, ""), list(3027018L, 80, ""),
                             list(3024171L, 130, ""), list(3004249L, 120, ""), list(3012888L, 60, "")))
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE))
  raw <- extract_velocity_features(con, engineer = FALSE)
  expect_equal(c(raw$lab_sodium, raw$lab_potassium, raw$lab_chloride), c(139, 4.2, 101))
  DBI::dbExecute(con, "UPDATE measurement SET measurement_date = '2020-06-02' WHERE measurement_id = 6")
  tr <- extract_acute_trajectories(con, "cohort")
  expect_equal(c(tr$cr_baseline, tr$cr_peak, tr$kdigo_aki_stage, tr$hr_peak, tr$sbp_nadir), c(1.0, 1.6, 1, 80, 120))
})

test_that("the diabetes phenotype reads its HbA1c ids from the concept set", {
  expect_setequal(.hba1c_concept_ids(), c(3003309, 3004410, 3005673, 3007263, 3034639, 40758583, 40762352, 40765129, 42869630))
  expect_match(.hba1c_row_sql("m"), "3004410", fixed = TRUE)
})
