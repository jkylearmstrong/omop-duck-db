# Example Opal / resourcer definition for a self-contained omop-duck-db DuckDB CDM
# Register as an `omop.dbi.db` resource with factory `duckdb` in the Opal project.
# Ensure vocabulary tables are real tables inside `cdm_path` (no central_vocab views).

dsomop_duckdb_resource <- function(cdm_path,
                                   cdm_schema = "main",
                                   vocabulary_schema = "main",
                                   results_schema = "main") {
  list(
    format = "omop.dbi.db",
    url = sprintf("duckdb:///%s", normalizePath(cdm_path, winslash = "/", mustWork = TRUE)),
    credentials = list(
      driver = "duckdb",
      database = normalizePath(cdm_path, winslash = "/", mustWork = TRUE),
      cdm_schema = cdm_schema,
      vocabulary_schema = vocabulary_schema,
      results_schema = results_schema
    )
  )
}
