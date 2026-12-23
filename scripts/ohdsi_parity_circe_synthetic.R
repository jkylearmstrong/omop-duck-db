# The comparison of scripts/ohdsi_parity_circe_on_cdm.R on made-up people and a made-up vocabulary, small enough for CI. It takes the
# definitions in inst/cohorts plus the constructs that differed on real data: CustomEra, censoring events, DateOffset from the end date,
# ExpressionLimit First, drug exposures without an end date, and a retired concept in a concept set.
#
# Needs: CirceR and SqlRender (Java) and omopduckdb; no vocabulary file.
#   Rscript scripts/ohdsi_parity_circe_synthetic.R       (exit status 1 when a definition differs; about a minute)
if (!"omopduckdb" %in% loadedNamespaces()) suppressMessages(library(omopduckdb))
parity_root <- Sys.getenv("PARITY_ROOT", ".")
work <- tempfile("circe_parity_"); dir.create(file.path(work, "definitions"), recursive = TRUE)
shipped <- list.files(file.path(parity_root, "inst", "cohorts"), pattern = "\\.circe\\.json$", full.names = TRUE)
stopifnot(length(shipped) > 0, file.copy(shipped, file.path(work, "definitions")))
set.seed(20261212)

## Definitions
concept <- function(id, domain) list(concept = list(CONCEPT_ID = id, CONCEPT_NAME = "x", STANDARD_CONCEPT = "S", STANDARD_CONCEPT_CAPTION = "Standard",
  INVALID_REASON = "V", INVALID_REASON_CAPTION = "Valid", CONCEPT_CODE = "x", DOMAIN_ID = domain, VOCABULARY_ID = "x", CONCEPT_CLASS_ID = "x"),
  isExcluded = FALSE, includeDescendants = TRUE, includeMapped = FALSE)
sets <- list(list(id = 0L, name = "drug", expression = list(items = list(concept(1503297, "Drug")))),
             list(id = 1L, name = "condition", expression = list(items = list(concept(201820, "Condition")))),
             list(id = 2L, name = "condition with a retired concept", expression = list(items = list(concept(201820, "Condition"), concept(2000000001, "Condition")))))
define <- function(name, events, end = NULL, censor = list(), limit = "All", pad = 0L) {
  d <- list(ConceptSets = sets,
            PrimaryCriteria = list(CriteriaList = events, ObservationWindow = list(PriorDays = 0L, PostDays = 0L), PrimaryCriteriaLimit = list(Type = "All")),
            QualifiedLimit = list(Type = "All"), ExpressionLimit = list(Type = limit), InclusionRules = list(), CensoringCriteria = censor,
            CollapseSettings = list(CollapseType = "ERA", EraPad = pad), CensorWindow = structure(list(), names = character()), cdmVersionRange = ">=5.0.0")
  if (!is.null(end)) d$EndStrategy <- end
  writeLines(jsonlite::toJSON(d, auto_unbox = TRUE), file.path(work, "definitions", paste0(name, ".json")))
}
drug <- list(DrugExposure = list(CodesetId = 0L)); condition <- list(ConditionOccurrence = list(CodesetId = 1L))
visit_end <- function(days) list(DateOffset = list(DateField = "EndDate", Offset = days))
era <- function(gap, offset, supply = NULL) list(CustomEra = c(list(DrugCodesetId = 0L, GapDays = gap, Offset = offset), if (!is.null(supply)) list(DaysSupplyOverride = supply)))
define("observation_end", list(condition))
define("retired_concept", list(list(ConditionOccurrence = list(CodesetId = 2L))))
# CirceR orders events on the same day by their start date only, so which one "First" keeps is arbitrary there (the package takes the lowest
# record id). The end is therefore counted from the start date, which is the same whichever event is kept.
define("first_of_two_domains", list(drug, condition), limit = "First", end = list(DateOffset = list(DateField = "StartDate", Offset = 45L)))
define("end_date_offset", list(drug), end = visit_end(30L), pad = 14L)
define("custom_era", list(drug), end = era(30L, 0L))
define("custom_era_offset", list(drug), end = era(7L, 14L), pad = 30L)
define("custom_era_supply", list(drug), end = era(30L, 0L, 60L), limit = "First")
define("censored", list(drug), censor = list(condition))
define("censored_era", list(drug), end = era(60L, 0L), censor = list(condition, list(VisitOccurrence = structure(list(), names = character()))), limit = "First")

## Vocabulary: every concept the definitions name, each with two made-up descendants
files <- list.files(file.path(work, "definitions"), full.names = TRUE)
items <- unique(do.call(rbind, lapply(files, function(f) do.call(rbind, lapply(jsonlite::fromJSON(f, simplifyVector = FALSE)$ConceptSets, function(s)
  do.call(rbind, lapply(s$expression$items, function(i) data.frame(id = as.numeric(i$concept$CONCEPT_ID), domain = i$concept$DOMAIN_ID))))))))
tree <- rbind(data.frame(a = items$id, d = items$id, domain = items$domain),
              data.frame(a = items$id, d = 2000000100 + seq_len(nrow(items)), domain = items$domain),
              data.frame(a = items$id, d = 2000001100 + seq_len(nrow(items)), domain = items$domain))
schema <- function(path) { invisible(utils::capture.output(build_schema(path))); DBI::dbConnect(duckdb::duckdb(), dbdir = path) }
vocabulary <- file.path(work, "vocabulary.duckdb"); con <- schema(vocabulary)
duckdb::duckdb_register(con, "_t", tree)
DBI::dbExecute(con, "INSERT INTO concept_ancestor SELECT a, d, CAST(a <> d AS INTEGER), CAST(a <> d AS INTEGER) FROM _t")
DBI::dbExecute(con, "INSERT INTO concept (concept_id, concept_name, domain_id, vocabulary_id, concept_class_id, standard_concept, concept_code, valid_start_date, valid_end_date, invalid_reason)
  SELECT d, 'x', domain, 'x', 'x', CASE WHEN d = 2000000001 THEN NULL ELSE 'S' END, 'x', DATE '1970-01-01', DATE '2099-12-31', CASE WHEN d = 2000000001 THEN 'U' END
  FROM (SELECT DISTINCT d, domain FROM _t)")
DBI::dbDisconnect(con, shutdown = TRUE)

## People: events drawn close together, with ties, missing ends and ends before the start
people <- 1500L
cdm <- file.path(work, "cdm.duckdb"); con <- schema(cdm)
day0 <- as.Date("2017-01-01")
start <- sample(0:400, people, TRUE)
person <- data.frame(person_id = seq_len(people), gender = sample(c(8507, 8532), people, TRUE), yob = sample(1935:2000, people, TRUE),
                     s = day0 + start, e = day0 + start + sample(400:1800, people, TRUE))
draw <- function(domain, per_person) {
  pool <- unique(tree$d[tree$domain == domain])
  pid <- rep(seq_len(people), stats::rpois(people, per_person)); n <- length(pid)
  s <- person$s[pid] + floor(stats::runif(n, -20, 900) / 5) * 5  # on a five-day grid, so that events share days
  data.frame(id = seq_len(n), pid = pid, concept = pool[sample.int(length(pool), n, TRUE)], s = s,
             e = s + ifelse(stats::runif(n) < 0.3, NA, sample(-3:40, n, TRUE)), supply = sample(c(NA, 0, 10, 30, 90), n, TRUE), value = stats::runif(n, 4, 12))
}
load <- function(data, sql) { duckdb::duckdb_register(con, "_d", data); DBI::dbExecute(con, sql); duckdb::duckdb_unregister(con, "_d") }
load(person, "INSERT INTO person (person_id, gender_concept_id, year_of_birth, race_concept_id, ethnicity_concept_id) SELECT person_id, gender, yob, 0, 0 FROM _d")
load(person, "INSERT INTO observation_period SELECT person_id, person_id, s, e, 0 FROM _d")
load(draw("Condition", 4), "INSERT INTO condition_occurrence (condition_occurrence_id, person_id, condition_concept_id, condition_start_date, condition_end_date, condition_type_concept_id) SELECT id, pid, concept, s, e, 0 FROM _d")
load(draw("Measurement", 3), "INSERT INTO measurement (measurement_id, person_id, measurement_concept_id, measurement_date, measurement_type_concept_id, value_as_number) SELECT id, pid, concept, s, 0, value FROM _d")
visits <- draw("Visit", 2); visits$e[is.na(visits$e)] <- visits$s[is.na(visits$e)]  # the CDM requires a visit end
load(visits, "INSERT INTO visit_occurrence (visit_occurrence_id, person_id, visit_concept_id, visit_start_date, visit_end_date, visit_type_concept_id) SELECT id, pid, concept, s, e, 0 FROM _d")
drugs <- draw("Drug", 5); metformin <- tree$d[tree$a == 1503297]
swap <- stats::runif(nrow(drugs)) < 0.6; drugs$concept[swap] <- metformin[sample.int(length(metformin), sum(swap), TRUE)]
DBI::dbExecute(con, "ALTER TABLE drug_exposure ALTER drug_exposure_end_date DROP NOT NULL")  # sites leave it empty
load(drugs, "INSERT INTO drug_exposure (drug_exposure_id, person_id, drug_concept_id, drug_exposure_start_date, drug_exposure_end_date, days_supply, drug_type_concept_id) SELECT id, pid, concept, s, e, supply, 0 FROM _d")
DBI::dbDisconnect(con, shutdown = TRUE)

parity_args <- c(file.path(work, "definitions"), vocabulary, people, cdm)
source(file.path(parity_root, "scripts", "ohdsi_parity_circe_on_cdm.R"))
unlink(work, recursive = TRUE)
if (nrow(res) != length(files) || !all(res$found)) { print(res[!res$found, 1:2]); stop("a definition was refused or found nobody, so it checked nothing") }
cat("All synthetic Circe parity checks passed\n")
