

<!-- README.md is generated from README.Rmd. Edit README.Rmd, then run: quarto render README.Rmd (or scripts/render_readme.R). Do not edit README.md by hand. -->

# omop-duck-db <a href="https://jkylearmstrong.github.io/omop-duck-db/"><img src="man/figures/logo.png" align="right" height="139" alt="omop-duck-db website" /></a>

<!-- badges: start -->

[![CI](https://github.com/jkylearmstrong/omop-duck-db/actions/workflows/ci.yml/badge.svg)](https://github.com/jkylearmstrong/omop-duck-db/actions/workflows/ci.yml)
[![R
Coverage](https://github.com/jkylearmstrong/omop-duck-db/actions/workflows/test-coverage.yaml/badge.svg)](https://github.com/jkylearmstrong/omop-duck-db/actions/workflows/test-coverage.yaml)
[![Python
Coverage](https://github.com/jkylearmstrong/omop-duck-db/actions/workflows/python-test-coverage.yaml/badge.svg)](https://github.com/jkylearmstrong/omop-duck-db/actions/workflows/python-test-coverage.yaml)
[![Codecov](https://codecov.io/gh/jkylearmstrong/omop-duck-db/graph/badge.svg)](https://app.codecov.io/gh/jkylearmstrong/omop-duck-db)
[![PyPI](https://img.shields.io/pypi/v/omop-duck-db.svg)](https://pypi.org/project/omop-duck-db/)
<a href="https://jkylearmstrong.r-universe.dev/omopduckdb"><img src="https://jkylearmstrong.r-universe.dev/omopduckdb/badges/version" alt="r-universe" /></a>
[![Docker
image](https://github.com/jkylearmstrong/omop-duck-db/actions/workflows/docker-release.yml/badge.svg)](https://github.com/jkylearmstrong/omop-duck-db/pkgs/container/omop-duck-db)
<!-- badges: end -->

Standardize multi-source clinical extracts (including PCORnet CDM) into
an analysis-ready [OMOP Common Data
Model](https://ohdsi.github.io/CommonDataModel/) (CDM) v5.4 database in
a single local [DuckDB](https://duckdb.org/) file—with Athena vocabulary
loading, automated data-quality checks, cohort & feature extraction, and
disclosure-safe multi-site study pooling in both **R** (`omopduckdb`)
and **Python** (`omop_etl`, also importable as `omop_duck_db`).

**In live consortium use.** Actively running across a five-site clinical
research consortium (~225,500 index inpatient stays; ~530,000 qualifying
stays) to build local OMOP CDM v5.4 databases from PCORnet extracts,
audit data quality, and validate cross-site clinical prediction models.

**Privacy & PHI posture (local-by-default).** The PCORnet build,
data-quality checks and cohort and feature extraction run offline behind
your institution’s firewall, and the package sends no telemetry.
Features that use the network are opt-in and never part of that build:
exporting tables to a database you name (`to_sql()`), BigQuery sync, and
downloads of public Census or vocabulary files. This repository ships
only code and a small fabricated sample fixture
(`tests/fixtures/pcornet_sample`). Multi-site study outputs are meant to
hold aggregate statistics only: the study reports suppress small cells
(`<11`, with complementary subtraction blanking), and
`scripts/check_run_privacy.py` scans an output folder for site names
before you share it. Review every file yourself before it leaves your
site.

## Try it at your site

Whether your institution already cut a PCORnet extract, maintains an
existing OMOP CDM database, or wants to evaluate the tooling before
requesting data, you can test locally in two steps (full walkthrough in
[`vignette("sister_site_guide")`](https://jkylearmstrong.github.io/omop-duck-db/articles/sister_site_guide.html)):

| Question | What to expect |
|----|----|
| **How much work & hardware?** | **Step 0 (3 min, zero PHI):** run the synthetic smoke test below on any laptop. **Step 1 (unattended; our estimate is 30–60 min, depending on extract size):** point the release container (`--network none`, raw extract mounted read-only `:ro`) at an existing PCORnet extract (or attach an existing OMOP database) on a workstation or VM (suggested 16–32 GB RAM, an estimate rather than a tested minimum)—no database server, DBA, or GPU required. |
| **What comes back to your site?** | **(1)** A single-file OMOP CDM v5.4 `omop_site.duckdb` reusable across R, Python, and OHDSI tools; **(2)** a local Data Quality Dashboard (`run_dqd` / `scripts/validation/site_dqd.py`) and ETL drop/date audit (`scripts/validation/site_etl_audit.py`); **(3)** local cohort summaries and an optional plain-text `bundle.json` (one estimate, its standard error and a run manifest) for cross-site comparison, which you check for small counts and read before sending. |
| **What could go wrong & who helps?** | `scripts/check_env.py` verifies exact package/DuckDB versions up front; `etl_pcornet()` prints date-fallback, orphan-row, and unmapped-unit counts rather than failing silently; unnamed Athena CPT4 codes map automatically as `CPT4 <code>` without blocking on UMLS. Open an [issue](https://github.com/jkylearmstrong/omop-duck-db/issues) (aggregate/synthetic logs only) or see [`CONTRIBUTING.md`](CONTRIBUTING.md) and [`SECURITY.md`](SECURITY.md). |

## Install

**Recommended (container):** the published GHCR image ships matched
Python 3.13.17, R 4.6.1, DuckDB 2.0.1, Quarto, and CPU PyTorch with both
test suites passing:

``` bash
docker pull ghcr.io/jkylearmstrong/omop-duck-db:0.52.0
```

**R binary or source install:** base `omopduckdb` requires **R \>= 4.1**
(prebuilt Windows and macOS binaries on
[r-universe](https://jkylearmstrong.r-universe.dev/omopduckdb); on Linux
the same command installs from source, so the container is easier); only
the optional OHDSI `PatientLevelPrediction` /
`DeepPatientLevelPrediction` stack in `Suggests` requires **R \>= 4.5**,
or `docker build --build-arg WITH_DEEPPLP=true`):

``` r
# From r-universe (prebuilt binary on Windows and macOS; source on Linux):
install.packages("omopduckdb", repos = c("https://jkylearmstrong.r-universe.dev", "https://cloud.r-project.org"))

# Or from GitHub source:
# install.packages("remotes")
remotes::install_github("jkylearmstrong/omop-duck-db")
```

``` bash
pip install omop-duck-db            # or: pip install 'omop-duck-db[ml]' for the ML dependencies
pip install 'omop-duck-db[postgres-embedded]'   # optional: PostgreSQL inside Python, see testing/postgres-in-python.md
pip install 'omop-duck-db[manuscript]'          # the study manuscript (run_study document=True): jinja2, grateful_py, pypdf
```

Working inside this repository with R? `.Rprofile` activates `renv`; run
`renv::restore()`, or set `RENV_CONFIG_AUTOLOADER = FALSE` / use
`Rscript --no-init-file` to use your system library.

## Quick start

**Zero-PHI synthetic smoke test (runs in seconds on fabricated sample
data, after the first image download):**

``` bash
docker run --rm --network none ghcr.io/jkylearmstrong/omop-duck-db:0.52.0 python -c "
import duckdb
from omop_etl import etl_pcornet, run_dqd
etl_pcornet('tests/fixtures/pcornet_sample', '/tmp/demo.duckdb', build_schema_flag=True, key_check='ignore')
con = duckdb.connect('/tmp/demo.duckdb', read_only=True)
print('Persons loaded:', con.execute('SELECT count(*) FROM person').fetchone()[0], '| DQD checks:', len(run_dqd(con)['CheckResults']))
"
```

**Build an OMOP CDM v5.4 database from your own Athena vocabulary and
PCORnet extract:**

``` r
library(omopduckdb)

build_schema("omop_cdm.duckdb")                                    # empty CDM v5.4 schema
load_vocabulary("path/to/athena_download", "omop_cdm.duckdb")      # Athena vocabulary
etl_pcornet("path/to/pcornet_extract", "omop_cdm.duckdb")          # PCORnet -> CDM

con <- omop_connect("omop_cdm.duckdb")                             # also attaches a sibling central vocabulary
cohort <- define_study_cohort(con, visit_type = "inpatient", min_age = 18, table_name = "cohort")
```

``` python
from omop_etl import build_schema, etl_pcornet, load_vocabulary, omop_connect, define_study_cohort
import duckdb

con = duckdb.connect("omop_cdm.duckdb"); build_schema(con); con.close()
load_vocabulary("path/to/athena_download", "omop_cdm.duckdb")
etl_pcornet("path/to/pcornet_extract", "omop_cdm.duckdb")          # a second full run needs overwrite=True

con = omop_connect("omop_cdm.duckdb")
cohort = define_study_cohort(con, visit_type="inpatient", min_age=18, table_name="cohort")
```

Command-line equivalents:
`Rscript inst/scripts/etl_pcornet.R --source-dir ...` and
`python -m omop_etl.build_omop_cdm --source-dir ...`. A full
`etl_pcornet()` run stops with an error when the database already holds
ETL output, naming the tables that have rows. Pass `overwrite = TRUE`
(Python `overwrite=True`, CLI `--overwrite`) to empty those CDM tables
(including `device_exposure`, `payer_plan_period` and `cost`; never the
vocabulary) and load again, or `mode = "append"` to add new rows only.

## Docker image

Every version tag publishes a multi-arch (amd64, arm64) image to GitHub
Container Registry and mirrors the same tags to Docker Hub
(`jkylearmstrong/omop-duck-db`); the build runs both test suites. The
badge above shows the latest build and links to the package page.

``` bash
docker pull ghcr.io/jkylearmstrong/omop-duck-db:latest
# or, from Docker Hub
docker pull jkylearmstrong/omop-duck-db:latest
```

## Guides

The long-form documentation lives in vignettes (the website’s *Articles*
menu). Each link opens the rendered guide on the package website; the
sources are in [`vignettes/`](vignettes).

New here? Start with the guide for your job:

| You are | Read, in order |
|----|----|
| A site deciding whether to take part | [sister-site guide](https://jkylearmstrong.github.io/omop-duck-db/articles/sister_site_guide.html), then [disclosure and site packages](https://jkylearmstrong.github.io/omop-duck-db/articles/disclosure_and_site_packages.html) |
| Building or refreshing a site database | [database and mapping](https://jkylearmstrong.github.io/omop-duck-db/articles/database_and_mapping.html), then the backfill table in the [sister-site guide](https://jkylearmstrong.github.io/omop-duck-db/articles/sister_site_guide.html) |
| Running a study, with or without the OHDSI tools | [cohorts and features](https://jkylearmstrong.github.io/omop-duck-db/articles/study_cohorts_and_features.html), [your own features](https://jkylearmstrong.github.io/omop-duck-db/articles/study_features.html), then [OHDSI integration](https://jkylearmstrong.github.io/omop-duck-db/articles/ohdsi_integration.html) |
| Developing or testing a model | [ML bridge](https://jkylearmstrong.github.io/omop-duck-db/articles/ml_bridge.html), then [deep learning and benchmarks](https://jkylearmstrong.github.io/omop-duck-db/articles/deep_learning_and_benchmarks.html) |
| Reviewing what is verified | [status, verification and roadmap](https://jkylearmstrong.github.io/omop-duck-db/articles/status_and_roadmap.html), then [`validation/`](validation) |

All guides by topic:

| Topic | Guide |
|----|----|
| **1. ETL: build the database** |  |
|   Build the database, refresh the vocabulary, central vocabulary, custom and Usagi mappings, run the tests, sync large files | [`vignette("database_and_mapping")`](https://jkylearmstrong.github.io/omop-duck-db/articles/database_and_mapping.html) |
|   Keep site databases in a PostgreSQL that runs inside Python (no install, no admin rights) and check the DuckDB \<-\> PostgreSQL round trip | [`testing/postgres-in-python.md`](testing/postgres-in-python.md) |
| **2. Table 1: define and describe the cohort** |  |
|   Study cohorts, comorbidity, measurement sanitisation, features, Table 1, reconciliation, the shipped eDERRI cohort definitions | [`vignette("study_cohorts_and_features")`](https://jkylearmstrong.github.io/omop-duck-db/articles/study_cohorts_and_features.html) |
| **3. Models: features, evaluation and scoring** |  |
|   Add your own person-level features (R and Python), and fit them once for use across sites | [`vignette("study_features")`](https://jkylearmstrong.github.io/omop-duck-db/articles/study_features.html) |
|   Circe evaluation, cohort reconciliation, bundles, feature ablation and the DQD catalog for a downstream study | [`vignette("study_design_tools")`](https://jkylearmstrong.github.io/omop-duck-db/articles/study_design_tools.html) |
|   scikit-learn, omop-learn, OHDSI PLP / DeepPLP, tidymodels | [`vignette("ml_bridge")`](https://jkylearmstrong.github.io/omop-duck-db/articles/ml_bridge.html) |
|   What was checked against the official OHDSI tools, and what was not | [`vignette("ohdsi_integration")`](https://jkylearmstrong.github.io/omop-duck-db/articles/ohdsi_integration.html) |
| **4. Deep models** |  |
|   Benchmark features, deep-learning datasets, DGX Spark, Oracle | [`vignette("deep_learning_and_benchmarks")`](https://jkylearmstrong.github.io/omop-duck-db/articles/deep_learning_and_benchmarks.html) |
| **5. Several sites: pool, protect and record** |  |
|   Run this study at a sister site from raw PCORnet extracts (table & backfill matrix, anonymous outputs, relabelling) | [`vignette("sister_site_guide")`](https://jkylearmstrong.github.io/omop-duck-db/articles/sister_site_guide.html) |
|   Risk scores, wide tables, phenotypes, consortium federation, calibration, decision curves | [`vignette("clinical_tools_and_consortium")`](https://jkylearmstrong.github.io/omop-duck-db/articles/clinical_tools_and_consortium.html) |
|   Small-cell suppression, CONSORT counts, site summary packages | [`vignette("disclosure_and_site_packages")`](https://jkylearmstrong.github.io/omop-duck-db/articles/disclosure_and_site_packages.html) |
| **Reference** |  |
|   Run the diabetes cohort on public BigQuery data (CMS SynPUF); the runnable BigQuery-to-DuckDB check is `inst/examples/bigquery_duckdb_roundtrip.qmd` | [`vignette("bigquery_synthetic_demo")`](https://jkylearmstrong.github.io/omop-duck-db/articles/bigquery_synthetic_demo.html) |
|   Reproducing the delivered manuscript, decisions that move the numbers | [`vignette("reproducing_the_manuscript")`](https://jkylearmstrong.github.io/omop-duck-db/articles/reproducing_the_manuscript.html) |
|   What is claimed, verified and planned; architecture notes and the R/Python parity table | [`vignette("status_and_roadmap")`](https://jkylearmstrong.github.io/omop-duck-db/articles/status_and_roadmap.html) |

## Works with the OHDSI ecosystem

The package is built to sit beside the standard OMOP tools, not replace
them. Status by tool (the evidence is in
[`vignette("ohdsi_integration")`](https://jkylearmstrong.github.io/omop-duck-db/articles/ohdsi_integration.html);
[`vignette("status_and_roadmap")`](https://jkylearmstrong.github.io/omop-duck-db/articles/status_and_roadmap.html)
says what is claimed versus verified):

| Status | Tools |
|----|----|
| **Compared against the official tool** (DuckDB, DatabaseConnector 8.0.0) | [CirceR](https://github.com/OHDSI/CirceR) + CohortGenerator (cohort definitions), [FeatureExtraction](https://github.com/OHDSI/FeatureExtraction) (visit counts, custom covariates), [PatientLevelPrediction](https://github.com/OHDSI/PatientLevelPrediction) (`getPlpData`, study population, `runPlp`), [DeepPatientLevelPrediction](https://github.com/OHDSI/DeepPatientLevelPrediction) (an MLP trained on `as_plp_data()` output), [CohortMethod](https://github.com/OHDSI/CohortMethod) (study population and an unadjusted odds ratio), [CohortConstructor](https://github.com/OHDSI/CohortConstructor) (concept and demographic cohorts), [DataQualityDashboard](https://github.com/OHDSI/DataQualityDashboard), Achilles, PhenotypeLibrary, CohortDiagnostics, via [HADES](https://github.com/OHDSI) DatabaseConnector; [omop-learn](https://github.com/clinicalml/omop-learn) (`DuckDBBackend` against the real classes) |
| **Works, partly checked** | [ATLAS](https://github.com/OHDSI/Atlas) 2.x via PostgreSQL: WebAPI refuses DuckDB sources, so `scripts/atlas/atlas_parity.py` copies the DuckDB CDM into the stack’s PostgreSQL, registers it in WebAPI, generates every shipped Circe cohort there and checks the rows match the package’s own DuckDB run (CI job `atlas-parity.yml`, WebAPI 2.15, synthetic fixture). The package’s default Charlson index (Quan ICD code lists) is **not** equivalent to FeatureExtraction’s. |
| **Not covered by any check** | ATLAS 3 (UI never run), [Data2Evidence](https://github.com/OHDSI/Data2Evidence), [Phenelope](https://github.com/OHDSI/Phenelope) (needs an LLM), [OHDSI GIS / Gaia](https://github.com/OHDSI/GIS) (PostgreSQL/PostGIS). Reasons in [`vignette("ohdsi_integration")`](https://jkylearmstrong.github.io/omop-duck-db/articles/ohdsi_integration.html). |

Where the package overlaps an OHDSI tool (cohort engine, DQD catalog,
Achilles subset, Table 1) it covers a subset and says so; prefer the
official tool for anything you publish.

## Repository layout

- `inst/extdata/5.4/duckdb/*.sql` – CDM v5.4 DDL; the schema source of
  truth for **both** languages.
- `inst/sql/*.sql` – DuckDB macros shared by both ETLs (ID hashing, date
  parsing, ancestry). Concept resolution itself is written out in each
  loader.
- `R/` – the R package. `python/omop_etl/` – the Python package, closely
  mirroring it (some features are language-specific; see
  [`vignette("status_and_roadmap")`](https://jkylearmstrong.github.io/omop-duck-db/articles/status_and_roadmap.html)).
  `python/omop_duck_db/` re-exports `omop_etl`.
- `inst/scripts/` – command-line wrappers; `inst/cohorts/` – shipped
  Circe cohort definitions; `inst/examples/`, `scripts/` – worked
  examples and repository helper scripts; `vignettes/` – the guides
  above.

## Things to know before you rely on results

- **Age.** `define_study_cohort()` computes age in completed years. The
  old calendar-year method is still available as
  `age_method = "year_difference"`, but it is deprecated: it admits
  people younger than `min_age`.
- **Disclosure.** Aggregate helpers suppress counts from 1 to
  `min_cell_count - 1` (default 11) and blank what could be recovered
  from them by subtraction. Only the duplicate/overlap helpers and the
  site-summary export were audited; treat other helpers’ output as
  pre-suppression. Details:
  [`vignette("disclosure_and_site_packages")`](https://jkylearmstrong.github.io/omop-duck-db/articles/disclosure_and_site_packages.html).
- **Vocabulary.** Athena downloads give CPT4 codes without their names
  (AMA licence). `load_vocabulary()` (R and Python) keeps the CPT4
  concepts, from `CONCEPT.csv` or a separate `CONCEPT_CPT4.csv`, and
  names an unnamed one `CPT4 <code>`, so CPT4 procedures map by code;
  run the licensed CPT4 tool only for the real names. A vocabulary
  loaded by other means without the CPT4 rows leaves CPT4 procedures at
  concept 0. A few source fields (e.g. admission source) are not mapped
  yet.
- **Post-build backfills.** Fresh builds via `etl_pcornet()` in both R
  and Python natively parse censored lab values (`operator_concept_id`),
  map `VITAL.TOBACCO` when `SMOKING` is absent, and route `MED_ADMIN` /
  `drug_exposure` records to their OMOP v5.4 domain tables
  (`route_drug_domains()`). Post-build repair functions for databases
  built by an older or external builder (`backfill_all()`,
  `backfill_condition_concepts()`, `backfill_drug_concepts()`,
  `backfill_lab_values()`, `backfill_vital_tobacco()`,
  `backfill_med_admin()`, `repair_routed_med_admin_values()`) are
  implemented in Python (`omop_etl`); the R package provides
  `reticulate` wrappers of the same names that raise a clear error when
  Python / `omop_etl` is not configured. See
  [`vignette("sister_site_guide")`](https://jkylearmstrong.github.io/omop-duck-db/articles/sister_site_guide.html).
- **Not run live.** The BigQuery sync and Oracle cohort-SQL translation
  are unit-tested only. Oracle transfers (`to_sql` / `verify_transfer`)
  and the DGX Spark image (`gpu-check`, `dgx-smoke`) have each been run
  on one real system; `testing/tested-environments.md` says what those
  runs show and what they do not. R behaviour on production-size data is
  less field-tested than Python’s.

The stable API of 1.0.0 is every exported function except the
experimental ones: the deep models, the champion and challenger tools,
and the study-pipeline and manuscript helpers may change in any release.
`tests/api/experimental.txt` lists their names, and the status and
roadmap vignette gives the scope. The OMCP query server for AI
assistants (`omop_etl.omcp_server`, not exported) is experimental too:
it runs locally over stdio by default, and over HTTP it listens on
127.0.0.1 unless remote access is allowed with a token
(`OMCP_AUTH_TOKEN`); `validation/OMCP_THREAT_MODEL.md` says what it does
and does not protect. See `NEWS.md` for changes and
[`vignette("status_and_roadmap")`](https://jkylearmstrong.github.io/omop-duck-db/articles/status_and_roadmap.html)
for architecture notes and the R/Python parity table.

## License

The R package is dual-licensed: you may use it under either the GPL-3 or
the MIT licence (`License: GPL-3 | MIT + file LICENSE` in
`DESCRIPTION`). The Python package `omop_etl` is MIT (`pyproject.toml`).
The full MIT text is in [`LICENSE.md`](LICENSE.md); `LICENSE` is the
two-line `YEAR` / `COPYRIGHT HOLDER` stub that R’s `MIT + file LICENSE`
form requires. GitHub cannot match that stub to a licence, so the
repository page lists the licence as “Other” (`NOASSERTION`); the terms
above are the ones that apply.
