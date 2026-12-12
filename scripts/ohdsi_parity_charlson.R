# Compares extract_charlson_index(code_table = "hierarchy") with OHDSI FeatureExtraction's Charlson index ("Romano adaptation")
# on synthetic people whose condition concepts are drawn from a real vocabulary.
#
# FeatureExtraction sums the weights of all categories (no hierarchy rules) over the whole history up to and including the index
# day, so the package is called the same way. One difference is expected: FeatureExtraction looks for metastatic cancer under
# concept 432851, which current vocabulary releases retired (no descendants), so it finds none; the package also looks under its
# replacement 36769180. The check is therefore made without that category, and the script reports how many people it affects.
#
# FeatureExtraction's shipped SQL (inst/sql/sql_server/CharlsonIndex.sql) is run in DuckDB without Java: the statements that fill its
# concept and weight tables as they are, and its per-person score query rewritten below in DuckDB syntax.
#
# Needs: FeatureExtraction (its files only), omopduckdb and a vocabulary DuckDB file.
#   Rscript scripts/ohdsi_parity_charlson.R path/to/central_vocabulary.duckdb       (exit status 1 on any mismatch)
#   Rscript scripts/ohdsi_parity_charlson.R --synthetic       made-up descendants instead of a vocabulary file, for CI
vocab <- if (exists("parity_args")) parity_args else commandArgs(TRUE)[1]
if (!"omopduckdb" %in% loadedNamespaces()) suppressMessages(library(omopduckdb))
if (identical(vocab, "--synthetic")) {
  vocab <- tempfile(fileext = ".duckdb")
  invisible(utils::capture.output(build_schema(vocab)))
  v <- DBI::dbConnect(duckdb::duckdb(), dbdir = vocab)
  roots <- utils::read.csv(system.file("extdata", "comorbidity", "charlson_codes_hierarchy.csv", package = "omopduckdb"))
  roots <- as.numeric(setdiff(roots$code, 432851))  # retired: it has no descendants in current releases
  made_up <- rbind(data.frame(a = roots, d = roots), data.frame(a = rep(roots, 3), d = 2000000000 + seq_len(3 * length(roots))))
  duckdb::duckdb_register(v, "_t", made_up)
  DBI::dbExecute(v, "INSERT INTO concept_ancestor SELECT a, d, CAST(a <> d AS INTEGER), CAST(a <> d AS INTEGER) FROM _t")
  DBI::dbExecute(v, "INSERT INTO concept (concept_id, concept_name, domain_id, vocabulary_id, concept_class_id, standard_concept, concept_code, valid_start_date, valid_end_date)
    SELECT DISTINCT d, 'x', 'Condition', 'x', 'x', 'S', 'x', DATE '1970-01-01', DATE '2099-12-31' FROM _t")
  DBI::dbDisconnect(v, shutdown = TRUE)
}
if (is.na(vocab) || !file.exists(vocab)) stop("give the path of a vocabulary DuckDB file, or --synthetic")
set.seed(20261212)

codes <- utils::read.csv(system.file("extdata", "comorbidity", "charlson_codes_hierarchy.csv", package = "omopduckdb"))
db_path <- tempfile(fileext = ".duckdb")
invisible(utils::capture.output(build_schema(db_path)))
con <- DBI::dbConnect(duckdb::duckdb(), dbdir = db_path)
DBI::dbExecute(con, sprintf("ATTACH '%s' AS v (READ_ONLY)", normalizePath(vocab, winslash = "/")))
DBI::dbExecute(con, sprintf("INSERT INTO concept_ancestor BY NAME SELECT * FROM v.concept_ancestor WHERE ancestor_concept_id IN (%s)",
                            paste(codes$code, collapse = ", ")))
DBI::dbExecute(con, "INSERT INTO concept (concept_id, concept_name, domain_id, vocabulary_id, concept_class_id, standard_concept, concept_code, valid_start_date, valid_end_date)
  SELECT concept_id, concept_name, domain_id, vocabulary_id, concept_class_id, standard_concept, concept_code, valid_start_date, valid_end_date
  FROM v.concept WHERE concept_id IN (SELECT descendant_concept_id FROM concept_ancestor)")
pool <- DBI::dbGetQuery(con, "SELECT ancestor_concept_id AS a, descendant_concept_id AS d FROM concept_ancestor ORDER BY a, d")

n <- 2000L
k <- sample(0:5, n, TRUE)
roots <- unique(pool$a)
pid <- rep(seq_len(n), k)
concept <- vapply(sample(roots, length(pid), TRUE), function(a) { d <- pool$d[pool$a == a]; d[sample.int(length(d), 1)] }, numeric(1))
index <- as.Date("2021-06-01")
cond <- data.frame(id = seq_along(pid), person_id = pid, concept_id = concept, d = index - sample(-30:900, length(pid), TRUE))
duckdb::duckdb_register(con, "_c", cond)
DBI::dbExecute(con, "INSERT INTO condition_occurrence (condition_occurrence_id, person_id, condition_concept_id, condition_start_date, condition_type_concept_id) SELECT id, person_id, concept_id, d, 32817 FROM _c")
DBI::dbExecute(con, "INSERT INTO condition_era (condition_era_id, person_id, condition_concept_id, condition_era_start_date, condition_era_end_date, condition_occurrence_count) SELECT id, person_id, concept_id, d, d, 1 FROM _c")
DBI::dbExecute(con, sprintf("INSERT INTO person (person_id, gender_concept_id, year_of_birth, race_concept_id, ethnicity_concept_id) SELECT range, 8507, 1950, 0, 0 FROM range(1, %d)", n + 1L))
DBI::dbExecute(con, "INSERT INTO observation_period SELECT person_id, person_id, DATE '2010-01-01', DATE '2023-12-31', 32817 FROM person")
DBI::dbExecute(con, "INSERT INTO cohort SELECT 1, person_id, DATE '2021-06-01', DATE '2021-06-02' FROM person")
ours <- extract_charlson_index(con, code_table = "hierarchy", lookback_days = NULL, hierarchy_adjusted = FALSE,
                               end_inclusive = TRUE, exclude_index_diagnoses = FALSE)

sql <- paste(readLines(system.file("sql", "sql_server", "CharlsonIndex.sql", package = "FeatureExtraction")), collapse = "\n")
sql <- sub("-- Feature construction.*", "", sql)
sql <- gsub("IF OBJECT_ID[^;]*;", "", sql)
sql <- gsub("@cdm_database_schema", "main", gsub("#", "fe_", sql, fixed = TRUE), fixed = TRUE)
for (st in strsplit(sql, ";", fixed = TRUE)[[1]]) if (grepl("INSERT|CREATE", st)) DBI::dbExecute(con, st)
stopifnot(DBI::dbGetQuery(con, "SELECT count(*) AS n FROM fe_charlson_scoring")$n == 17)
fe <- DBI::dbGetQuery(con, "
  SELECT subject_id, sum(weight) AS score FROM (
    SELECT DISTINCT s.diag_category_id, s.weight, c.subject_id
    FROM cohort c
    JOIN condition_era e ON c.subject_id = e.person_id
    JOIN fe_charlson_concepts k ON e.condition_concept_id = k.concept_id
    JOIN fe_charlson_scoring s ON k.diag_category_id = s.diag_category_id
    WHERE e.condition_era_start_date <= c.cohort_start_date)
  GROUP BY subject_id")
DBI::dbDisconnect(con, shutdown = TRUE)
theirs <- numeric(n)
theirs[fe$subject_id] <- fe$score
fe_finds_mets <- any(pool$a == 432851)
mine <- if (fe_finds_mets) ours$charlson_index else ours$charlson_index - 6L * ours$cci_mets
cat(sprintf("people: %d, with an index above 0: %d, same index: %d, FeatureExtraction misses metastatic cancer in: %d\n", n, sum(theirs > 0),
            sum(mine == theirs), if (fe_finds_mets) 0L else sum(ours$cci_mets)))
for (c in grep("^cci_", setdiff(names(ours), "cci_total_conditions"), value = TRUE)) if (!any(ours[[c]] == 1L)) stop(c, " was never drawn")
if (!identical(as.numeric(mine), theirs)) quit(status = 1)
cat("OK\n")
