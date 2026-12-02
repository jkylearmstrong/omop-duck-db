# Install the R duckdb package below 2.0 and fail if the library ends up with 2.x.
#
# Python pins duckdb>=1.0,<2.0 (pyproject.toml) to keep the paper's duckdb 1.5.6 runs reproducible until it is out;
# DESCRIPTION carries the same bound for R. CRAN's current duckdb is 2.x, so CI takes it from a dated Posit Package Manager
# snapshot taken before duckdb 2.0 was released. Keep DUCKDB_SNAPSHOT in step with the `extra-repositories` lines
# in .github/workflows/*.yml and the Dockerfile (tests/test_duckdb_pin.py checks they agree).
#
# Usage: Rscript .github/scripts/install_pinned_duckdb.R          # install if needed, then check
#        Rscript .github/scripts/install_pinned_duckdb.R --check  # check only
DUCKDB_SNAPSHOT <- "2026-10-15"
DUCKDB_BELOW <- "2.0.0"

args <- commandArgs(trailingOnly = TRUE)
installed <- function() {
  if (!requireNamespace("duckdb", quietly = TRUE)) return(NULL)
  utils::packageVersion("duckdb")
}

if (!"--check" %in% args) {
  v <- installed()
  if (is.null(v) || v >= DUCKDB_BELOW) {
    repo <- if (.Platform$OS.type == "windows" || Sys.info()[["sysname"]] == "Darwin") {
      sprintf("https://packagemanager.posit.co/cran/%s", DUCKDB_SNAPSHOT)
    } else {
      codename <- tryCatch(system("lsb_release -cs", intern = TRUE), error = function(e) "")
      if (length(codename) && nzchar(codename[1])) {
        sprintf("https://packagemanager.posit.co/cran/__linux__/%s/%s", codename[1], DUCKDB_SNAPSHOT)
      } else {
        sprintf("https://packagemanager.posit.co/cran/%s", DUCKDB_SNAPSHOT)
      }
    }
    message("Installing duckdb from ", repo)
    utils::install.packages("duckdb", repos = repo)
  }
}

v <- installed()
if (is.null(v)) stop("R duckdb is not installed")
message("R duckdb ", format(v))
if (v >= DUCKDB_BELOW) stop(sprintf("R duckdb %s is installed; this repo pins duckdb < %s", format(v), DUCKDB_BELOW))
