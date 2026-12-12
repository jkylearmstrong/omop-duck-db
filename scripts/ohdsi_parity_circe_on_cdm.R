# Runs OHDSI cohort definitions through the official engine (CirceR + SqlRender, plain DuckDB connection) and through the package's
# native Circe compiler on people drawn from existing OMOP DuckDB files, and compares people, entry dates and end dates.
# scripts/ohdsi_parity_phenotypelibrary.R does the same on synthetic events; this one uses a real CDM.
# scripts/ohdsi_parity_circe_synthetic.R runs it on made-up people, for CI.
#
# The CDM files are opened read-only and the sampled people are held in memory only. The output has no site names, ids or counts of
# people: only how many definitions agree.
#
# Needs: CirceR and SqlRender (Java), omopduckdb, a vocabulary DuckDB, and a folder of Circe JSON files (inst/cohorts of
# https://github.com/OHDSI/PhenotypeLibrary).
#   Rscript scripts/ohdsi_parity_circe_on_cdm.R definitions_dir vocabulary.duckdb people_per_file cdm1.duckdb [cdm2.duckdb ...]
# Exit status 1 when a definition differs. PARITY_OUT=file.csv saves one row per definition (agree or not, any people or not).
args <- if (exists("parity_args")) parity_args else commandArgs(TRUE)  # set by scripts/ohdsi_parity_circe_synthetic.R
if (length(args) < 4L) stop("give: definitions_dir vocabulary.duckdb people_per_file cdm.duckdb ...")
if (!"omopduckdb" %in% loadedNamespaces()) suppressMessages(library(omopduckdb))
slash <- function(p) normalizePath(p, winslash = "/", mustWork = TRUE)

files <- list.files(args[1], pattern = "\\.json$", full.names = TRUE)
json <- vapply(files, function(f) paste(readLines(f, warn = FALSE, encoding = "UTF-8"), collapse = "\n"), character(1))
ok <- vapply(json, function(j) tryCatch({ suppressWarnings(compile_circe_to_duckdb(j)); TRUE }, error = function(e) FALSE), logical(1))
cat(sprintf("%d of %d definitions are accepted by the native compiler\n", sum(ok), length(ok)))
files <- files[ok]; json <- unname(json[ok])

con <- DBI::dbConnect(duckdb::duckdb())
run <- function(...) DBI::dbExecute(con, sprintf(...))
run("ATTACH '%s' AS central_vocab (READ_ONLY)", slash(args[2]))
items <- unique(unlist(lapply(json, function(j) lapply(jsonlite::fromJSON(j, simplifyVector = FALSE)$ConceptSets, function(s)
  vapply(s$expression$items, function(i) as.numeric(i$concept$CONCEPT_ID), numeric(1))))))
duckdb::duckdb_register(con, "_items", data.frame(id = items))
run("CREATE TABLE concept_ancestor AS SELECT * FROM central_vocab.concept_ancestor WHERE ancestor_concept_id IN (SELECT id FROM _items)")
run("CREATE TABLE concept AS SELECT * FROM central_vocab.concept WHERE concept_id IN (SELECT id FROM _items UNION SELECT descendant_concept_id FROM concept_ancestor)")
run("CREATE TABLE concept_relationship AS SELECT * FROM central_vocab.concept_relationship WHERE relationship_id = 'Maps to'")

tables <- c("person", "observation_period", "visit_occurrence", "visit_detail", "condition_occurrence", "drug_exposure",
            "procedure_occurrence", "device_exposure", "measurement", "observation", "death", "specimen", "condition_era", "drug_era",
            "dose_era", "payer_plan_period")
cdm <- args[-(1:3)]
for (k in seq_along(cdm)) {
  run("ATTACH '%s' AS s (READ_ONLY)", slash(cdm[k]))
  # the same people every time: ordered by a hash of the id
  run("CREATE OR REPLACE TEMP TABLE _who AS SELECT person_id FROM s.person ORDER BY hash(person_id), person_id LIMIT %d", as.integer(args[3]))
  for (t in tables) {
    cols <- DBI::dbGetQuery(con, sprintf("SELECT column_name FROM duckdb_columns() WHERE database_name = 's' AND table_name = '%s'", t))$column_name
    if (!length(cols)) next
    ids <- intersect(cols, c("person_id", paste0(t, "_id"), "visit_occurrence_id", "visit_detail_id"))  # keep files apart
    sel <- sprintf("SELECT * REPLACE (%s) FROM s.%s WHERE person_id IN (SELECT person_id FROM _who)",
                   paste(sprintf("CASE WHEN %s IS NOT NULL THEN CAST(hash(%d, %s) >> 1 AS BIGINT) END AS %s", ids, k, ids, ids), collapse = ", "), t)
    exists <- DBI::dbExistsTable(con, t)
    run(if (exists) "INSERT INTO %s BY NAME %s" else "CREATE TABLE %s AS %s", t, sel)
  }
  run("DETACH s")
}
run("CREATE TABLE official (cohort_definition_id INTEGER, subject_id BIGINT, cohort_start_date DATE, cohort_end_date DATE)")

opts <- CirceR::createGenerateOptions(generateStats = FALSE)
res <- lapply(seq_along(json), function(i) {
  out <- data.frame(definition = sub("\\.json$", "", basename(files[i])), found = NA, same_people = NA, same_entries = NA, same_rows = NA, error = "")
  tryCatch({
    sql <- CirceR::buildCohortQuery(CirceR::cohortExpressionFromJson(json[i]), opts)
    sql <- SqlRender::render(sql, cdm_database_schema = "main", vocabulary_database_schema = "main", target_database_schema = "main",
                             target_cohort_table = "official", target_cohort_id = i, warnOnMissingParameters = FALSE)
    for (st in SqlRender::splitSql(SqlRender::translate(sql, "duckdb"))) DBI::dbExecute(con, st)
  }, error = function(e) out$error <<- paste("official:", substr(conditionMessage(e), 1, 200)))
  if (!nzchar(out$error)) tryCatch(invisible(execute_circe_cohort(con, json[i], i, "native")),
                                   error = function(e) out$error <<- paste("native:", substr(conditionMessage(e), 1, 200)))
  if (!nzchar(out$error)) {
    n <- function(a, b, col) DBI::dbGetQuery(con, sprintf("SELECT count(*) AS n FROM (SELECT DISTINCT %s FROM %s WHERE cohort_definition_id = %d EXCEPT SELECT %s FROM %s WHERE cohort_definition_id = %d)", col, a, i, col, b, i))$n
    same <- function(col) n("official", "native", col) + n("native", "official", col) == 0
    out$found <- DBI::dbGetQuery(con, sprintf("SELECT count(*) AS n FROM official WHERE cohort_definition_id = %d", i))$n > 0
    out$same_people <- same("subject_id")
    out$same_entries <- same("subject_id, cohort_start_date")
    out$same_rows <- same("subject_id, cohort_start_date, cohort_end_date")
  }
  if (i %% 100 == 0) message(i, " of ", length(json))
  out
})
DBI::dbDisconnect(con, shutdown = TRUE)
res <- do.call(rbind, res)
if (nzchar(Sys.getenv("PARITY_OUT"))) utils::write.csv(res, Sys.getenv("PARITY_OUT"), row.names = FALSE)
bad <- res[nzchar(res$error) | !res$same_people %in% TRUE | !res$same_rows %in% TRUE, ]
cat(sprintf("ran %d, errors %d, with people in the official cohort %d\nsame people %d, same people and entry dates %d, same entry and end dates %d\n", nrow(res), sum(nzchar(res$error)),
            sum(res$found %in% TRUE), sum(res$same_people %in% TRUE), sum(res$same_entries %in% TRUE), sum(res$same_rows %in% TRUE)))
if (nrow(bad)) { print(utils::head(bad, 40), row.names = FALSE); quit(status = 1) }
