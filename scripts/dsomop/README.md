# dsOMOP + DataSHIELD on an omop-duck-db CDM

[`isglobal-brge/dsOMOP`](https://github.com/isglobal-brge/dsOMOP) puts an OMOP CDM behind DataSHIELD. It reads DuckDB files.

- `resource_example.R` builds the resource (URL and format) that dsOMOP needs.
- `local_pilot.R` runs the real server packages with DSLite, so no Opal server is needed. It compares each released number with plain SQL.

```bash
Rscript scripts/dsomop/local_pilot.R                          # two synthetic sites
Rscript scripts/dsomop/local_pilot.R work_dir copy1.duckdb copy2.duckdb
```

## What was checked

dsOMOP 2.11.3, dsBase 6.3.5, DSLite 1.5.0 and DSI 1.8.0, on R 4.6 and Windows, with two synthetic sites and with samples of real CDMs:

- The CDM opens, and dsOMOP reads it as CDM 5.4.
- Counts of people, condition records and people by sex equal plain SQL, and so do the descendants of a concept.
- Person ids above 2^53 cause no errors or wrong counts.
- Source values and year of birth are refused.
- An extraction plan puts type 2 diabetes events into each session, and dsBase sees the right number of rows.

Not checked: an Opal or Rock server, `dsOMOPClient`, `dsBaseClient` (so no pooled model), and dsOMOP on Linux.

## Before you use it

1. **Give it a copy of the CDM.** dsOMOP opens the DuckDB file with write access, and a file open for writing cannot be opened by another process.
2. **Put the vocabulary inside the file.** dsOMOP opens one file and does not attach `central_vocabulary.duckdb`. If the vocabulary tables are views, copy them in first with `omop_etl.build_omop_cdm.materialize_vocabulary()`.
3. **Use a Linux server.** dsOMOP keeps its pseudonym key in a file with POSIX permissions and refuses to do so on Windows. For a test on Windows, set `DSOMOP_STATE_DIR` to a path that starts with `/`; `local_pilot.R` supplies a throwaway key through dsOMOP's `dsomop.pseudonym_root` option.
4. **Small counts hide whole tables.** If one nonzero cell is below `nfilter.tab` (3 by default), dsOMOP returns no rows for that table. A list of all conditions in a CDM will often come back empty, because it has rare conditions.
5. **Event dates are not in extracted tables by default.** The pilot asked for `condition_start_date`, and the extracted table came back without it.
6. **Use the same versions everywhere.** `dsOMOP` and `dsOMOPClient` must match at every site. Check the sites' run manifests with the package's pooling check before pooling results.
