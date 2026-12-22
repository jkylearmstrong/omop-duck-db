# A small synthetic OMOP CDM for the help-page examples: 120 adults with one or two inpatient stays and a clinic visit, diabetes, metformin, two labs and
# a five-row vocabulary. Every value is made up and seeded, so the same call always gives the same database.
#
#   source(system.file("examples", "small_cdm.R", package = "omopduckdb"))
#   db <- small_cdm()                    # path of a temporary DuckDB file
#   site_b <- small_cdm(seed = 2)        # another "site": same structure, other patients

small_cdm <- function(db_path = tempfile(fileext = ".duckdb"), n = 120, seed = 1) {
  set.seed(seed)
  suppressMessages(build_schema(db_path))
  con <- DBI::dbConnect(duckdb::duckdb(), dbdir = db_path)
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE))
  put <- function(table, df) DBI::dbAppendTable(con, table, df)
  id <- seq_len(n)

  put("person", data.frame(person_id = id, gender_concept_id = sample(c(8507L, 8532L), n, TRUE), year_of_birth = sample(1935:1985, n, TRUE),
                           race_concept_id = sample(c(8527L, 8516L), n, TRUE), ethnicity_concept_id = 38003564L))
  put("observation_period", data.frame(observation_period_id = id, person_id = id, observation_period_start_date = as.Date("2015-01-01"),
                                       observation_period_end_date = as.Date("2021-12-31") + sample(0:364, n, TRUE), period_type_concept_id = 32827L))

  # Everyone has an index stay; people with more comorbidity come back within 30 days more often.
  burden <- rbinom(n, 1, 0.4)
  back <- runif(n) < 0.10 + 0.35 * burden
  start <- as.Date("2018-01-01") + sample(0:900, n, TRUE)
  end <- start + sample(2:8, n, TRUE)
  again <- end[back] + sample(3:28, sum(back), TRUE)
  clinic <- end + sample(60:300, n, TRUE)     # an outpatient visit later on shows that the patient was still followed
  put("visit_occurrence", data.frame(visit_occurrence_id = seq_len(2 * n + sum(back)), person_id = c(id, id[back], id),
                                     visit_concept_id = c(rep(9201L, n + sum(back)), rep(9202L, n)),
                                     visit_start_date = c(start, again, clinic), visit_end_date = c(end, again + 2, clinic),
                                     visit_type_concept_id = 32827L))

  dx <- data.frame(person_id = c(id, id[burden == 1]), condition_concept_id = c(rep(201826L, n), rep(316139L, sum(burden))),
                   condition_source_value = c(rep("E11.9", n), rep("I50.9", sum(burden))))
  put("condition_occurrence", cbind(condition_occurrence_id = seq_len(nrow(dx)), dx, condition_start_date = start[dx$person_id] - 60,
                                    condition_type_concept_id = 32827L))
  on_metformin <- id[runif(n) < 0.6]
  put("drug_exposure", data.frame(drug_exposure_id = seq_along(on_metformin), person_id = on_metformin, drug_concept_id = 1503297L,
                                  drug_exposure_start_date = start[on_metformin] - 90, drug_exposure_end_date = start[on_metformin] - 1,
                                  drug_type_concept_id = 32827L, drug_source_value = "metformin"))
  put("measurement", data.frame(measurement_id = seq_len(2 * n), person_id = rep(id, 2), visit_occurrence_id = rep(id, 2),
                                measurement_concept_id = rep(c(3016723L, 3004410L), each = n), measurement_date = rep(start + 1, 2),
                                measurement_type_concept_id = 32827L, unit_concept_id = rep(c(8840L, 8554L), each = n),
                                value_as_number = round(c(rnorm(n, 1.1 + 0.4 * burden, 0.2), rnorm(n, 7.5, 1)), 1)))

  put("concept", data.frame(concept_id = c(201826L, 316139L, 1503297L, 3016723L, 3004410L),
                            concept_name = c("Type 2 diabetes mellitus", "Heart failure", "metformin", "Creatinine [Mass/volume] in Serum or Plasma",
                                             "Hemoglobin A1c/Hemoglobin.total in Blood"),
                            domain_id = c("Condition", "Condition", "Drug", "Measurement", "Measurement"),
                            vocabulary_id = c("SNOMED", "SNOMED", "RxNorm", "LOINC", "LOINC"),
                            concept_class_id = c("Disorder", "Disorder", "Ingredient", "Lab Test", "Lab Test"), standard_concept = "S",
                            concept_code = c("44054006", "84114007", "6809", "2160-0", "4548-4"),
                            valid_start_date = as.Date("1970-01-01"), valid_end_date = as.Date("2099-12-31")))
  put("concept_ancestor", data.frame(ancestor_concept_id = c(201826L, 316139L, 1503297L), descendant_concept_id = c(201826L, 316139L, 1503297L),
                                     min_levels_of_separation = 0L, max_levels_of_separation = 0L))
  put("vocabulary", data.frame(vocabulary_id = "None", vocabulary_name = "OMOP Standardized Vocabularies", vocabulary_reference = "synthetic",
                               vocabulary_version = "synthetic example", vocabulary_concept_id = 0L))
  put("cdm_source", data.frame(cdm_source_name = "Synthetic example", cdm_source_abbreviation = "example", cdm_holder = "example",
                               source_release_date = as.Date("2022-12-31"), cdm_release_date = as.Date("2022-12-31"), cdm_version = "5.4",
                               cdm_version_concept_id = 756265L, vocabulary_version = "synthetic example"))
  invisible(db_path)
}

# One row per patient of such a database: 30-day readmission (y), age, length of stay and heart failure before the stay.
small_cohort <- function(db_path) {
  con <- omop_connect(db_path, read_only = TRUE)
  on.exit(DBI::dbDisconnect(con, shutdown = TRUE))
  cohort <- define_study_cohort(con, target_outcome = "all_cause_readmission_30d", materialise = FALSE)
  hf <- DBI::dbGetQuery(con, "SELECT DISTINCT person_id FROM condition_occurrence WHERE condition_concept_id = 316139")$person_id
  data.frame(y = as.integer(cohort$outcome_flag), age = as.numeric(cohort$age_at_index), los_days = as.numeric(cohort$los_days),
             heart_failure = as.integer(cohort$subject_id %in% hf))
}
