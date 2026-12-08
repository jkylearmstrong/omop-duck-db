# Install the R duckdb package for CI and the Docker image, then check its version.
#
# The package supports DuckDB 1.x and 2.x (DESCRIPTION: duckdb (>= 1.0.0); Python: duckdb>=1.0,<3.0). CI tests the
# current line, 2.x, from one dated Posit Package Manager snapshot so every job sees the same build; keep DUCKDB_SNAPSHOT
# in step with the RSPM lines in .github/workflows/*.yml and the Dockerfiles (tests/test_duckdb_versions.py checks it).
#
# --paper installs the DuckDB the paper's runs used (C370 to C372: duckdb 1.5.6) from a snapshot taken before 2.0,
# the R half of the paper's reproduction path (constraints/paper-duckdb.txt is the Python half).
#
# Usage: Rscript .github/scripts/install_duckdb.R            # install 2.x if needed, then check it is 2.x
#        Rscript .github/scripts/install_duckdb.R --check    # check only
#        Rscript .github/scripts/install_duckdb.R --paper    # install duckdb 1.5.6, then check it is exactly that
DUCKDB_SNAPSHOT <- "2026-12-07"
DUCKDB_AT_LEAST <- "2.0.0"
PAPER_SNAPSHOT <- "2026-10-15"
PAPER_VERSION <- "1.5.6"

args <- commandArgs(trailingOnly = TRUE)
paper <- "--paper" %in% args
installed <- function() {
  if (!requireNamespace("duckdb", quietly = TRUE)) return(NULL)
  utils::packageVersion("duckdb")
}
repo_for <- function(snapshot) {
  if (.Platform$OS.type == "windows" || Sys.info()[["sysname"]] == "Darwin") {
    return(sprintf("https://packagemanager.posit.co/cran/%s", snapshot))
  }
  codename <- tryCatch(system("lsb_release -cs", intern = TRUE), error = function(e) "")
  if (length(codename) && nzchar(codename[1])) {
    sprintf("https://packagemanager.posit.co/cran/__linux__/%s/%s", codename[1], snapshot)
  } else {
    sprintf("https://packagemanager.posit.co/cran/%s", snapshot)
  }
}
ok <- function(v) {
  if (is.null(v)) return(FALSE)
  if (paper) v == PAPER_VERSION else v >= DUCKDB_AT_LEAST
}

if (!"--check" %in% args && !ok(installed())) {
  repo <- repo_for(if (paper) PAPER_SNAPSHOT else DUCKDB_SNAPSHOT)
  message("Installing duckdb from ", repo)
  utils::install.packages("duckdb", repos = repo)
}

v <- installed()
if (is.null(v)) stop("R duckdb is not installed")
message("R duckdb ", format(v))
if (!ok(v)) {
  stop(if (paper) sprintf("R duckdb %s is installed; the paper's runs used %s", format(v), PAPER_VERSION)
       else sprintf("R duckdb %s is installed; CI tests duckdb >= %s", format(v), DUCKDB_AT_LEAST))
}
