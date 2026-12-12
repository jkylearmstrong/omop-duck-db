#!/usr/bin/env bash
# Install OHDSI PatientLevelPrediction + DeepPatientLevelPrediction into an image that already has R (>= 4.5) and Python with torch.
# Used by Dockerfile and Dockerfile.dgx when built with --build-arg WITH_DEEPPLP=true. Not meant for a workstation.
#
# Environment:
#   DEEPPLP_VERSION   release tag to install (default 2.4.0; DeepPLP is not on CRAN or the OHDSI r-universe)
#   CRAN_URL          CRAN mirror for non-HADES packages (the dated Posit Package Manager snapshot of install_duckdb.R, R duckdb 2.x)
#   R_LIB             library to install into (default: R's first library path)
#   PIP               pip of the Python that reticulate will use (default: pip)
#   PIP_CONSTRAINT    optional constraint file (Dockerfile.dgx: keeps the NGC torch and NumPy)
#
# Gotchas met on the DGX Spark (D03/D03b/D03c): rJava needs libtirpc-dev, a JDK and `R CMD javareconf`; PPM only serves binaries
# when R's HTTPUserAgent is set; the repository's .Rprofile switches to renv unless RENV_ACTIVATE_PROJECT=FALSE.
set -euo pipefail
DEEPPLP_VERSION="${DEEPPLP_VERSION:-2.4.0}"
CRAN_URL="${CRAN_URL:?set CRAN_URL}"
PIP="${PIP:-pip}"
export RENV_ACTIVATE_PROJECT=FALSE RENV_CONFIG_AUTOLOADER_ENABLED=FALSE DEBIAN_FRONTEND=noninteractive

apt-get update
apt-get install -y --no-install-recommends default-jdk-headless libtirpc-dev gfortran libblas-dev liblapack-dev \
    libcurl4-openssl-dev libssl-dev libxml2-dev libfontconfig1-dev libharfbuzz-dev libfribidi-dev libfreetype6-dev libpng-dev \
    libtiff5-dev libjpeg-dev libbz2-dev liblzma-dev libzstd-dev
R CMD javareconf
rm -rf /var/lib/apt/lists/*

# Python side of DeepPLP (torch is already there and must not be replaced).
if [ -n "${PIP_CONSTRAINT:-}" ]; then "$PIP" install -c "$PIP_CONSTRAINT" "polars>=1.31" tqdm nvidia-ml-py
else "$PIP" install "polars>=1.31" tqdm nvidia-ml-py; fi

Rscript - <<RS
lib <- if (nzchar("${R_LIB:-}")) "${R_LIB:-}" else .libPaths()[1]
options(repos = c(OHDSI = "https://ohdsi.r-universe.dev", CRAN = "${CRAN_URL}"), Ncpus = parallel::detectCores(),
        HTTPUserAgent = sprintf("R/%s R (%s)", getRversion(), paste(getRversion(), R.version["platform"], R.version["arch"], R.version["os"])))
had_duckdb <- requireNamespace("duckdb", lib.loc = lib, quietly = TRUE)
install.packages(c("rJava", "reticulate", "remotes", "Andromeda", "FeatureExtraction", "PatientLevelPrediction"), lib = lib)
# The release archive, not install_github(): that asks api.github.com, which allows 60 anonymous requests an hour per address, and shared
# CI runners often have none left.
remotes::install_url("https://github.com/OHDSI/DeepPatientLevelPrediction/archive/refs/tags/v${DEEPPLP_VERSION}.tar.gz", upgrade = "never", lib = lib)
.libPaths(c(lib, .libPaths()))
stopifnot(packageVersion("DeepPatientLevelPrediction") >= "${DEEPPLP_VERSION}",
          packageVersion("PatientLevelPrediction") >= "6.5.0",
          packageVersion("duckdb") >= "2.0.0")  # R and Python on the same DuckDB line: a 2.x file cannot be opened by 1.x
cat("PLP", as.character(packageVersion("PatientLevelPrediction")), "| DeepPLP", as.character(packageVersion("DeepPatientLevelPrediction")),
    "| duckdb", as.character(packageVersion("duckdb")), if (had_duckdb) "(kept)" else "(new)", "\n")
RS
