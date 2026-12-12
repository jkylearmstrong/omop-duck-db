# Example resource definition for a self-contained omop-duck-db DuckDB CDM, for dsOMOP 2.x.
# dsOMOP reads everything from the URL, the schemas included: "omop+dbi:duckdb:///path?cdm_schema=...". On Opal, register the same URL
# with format `omop.dbi.db`. Vocabulary tables must be real tables inside `cdm_path` (no central_vocab views).

dsomop_duckdb_resource <- function(cdm_path,
                                   cdm_schema = "main",
                                   vocabulary_schema = "main",
                                   results_schema = "main") {
  path <- normalizePath(cdm_path, winslash = "/", mustWork = TRUE)
  path <- paste(vapply(strsplit(path, "/", fixed = TRUE)[[1]], utils::URLencode, character(1), reserved = TRUE, USE.NAMES = FALSE), collapse = "/")
  # a Windows path (E:/...) needs a host part, or dsOMOP puts a "/" before the drive letter
  if (!startsWith(path, "/")) path <- paste0("localhost/", path)
  list(
    format = "omop.dbi.db",
    url = sprintf("omop+dbi:duckdb://%s?cdm_schema=%s&vocabulary_schema=%s&results_schema=%s",
                  path, cdm_schema, vocabulary_schema, results_schema)
  )
}
