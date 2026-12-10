# dsOMOP + DataSHIELD DuckDB Pilot Notes

This folder holds the minimal resource template for piloting an `omop-duck-db` CDM file with [`isglobal-brge/dsOMOP`](https://github.com/isglobal-brge/dsOMOP) (v2.11.0) over DataSHIELD / Opal.

## Prerequisites

1. **Self-contained DuckDB file (vocabulary inside).** dsOMOP's `duckdb` resource factory opens a single file via DBI and does not `ATTACH` an external `central_vocab` database. If your CDM exposes vocabulary tables as views into `central_vocab`, materialize them first (e.g., `omop_etl.build_omop_cdm.materialize_vocabulary()` or `R/ohdsi_diagnostics.R`'s `.prepare_scratch_cdm()`).
2. **Matching client/server versions.** `dsOMOP` and `dsOMOPClient` must match at every participating site (2.11.0 / 2.11.0).
3. **Same versions before pooling.** Every site's run manifest must record the same package, DuckDB and vocabulary versions and run options; check them with the package's pooling-compatibility check before pooling site results.
