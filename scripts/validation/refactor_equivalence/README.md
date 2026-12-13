# Refactor equivalence checks (review F7)

Review finding F7 (2026-12-13) asked for the largest functions to be split. Each split must change no output. These
scripts snapshot a function's results on the committed test fixtures before and after a refactor, and compare them.

A snapshot records, for each case: the returned rows (exact), the attributes (attrition, definition, summary), every
warning with the file it points at (so a moved `warnings.warn` keeps its `stacklevel`), the error type and message for
invalid inputs, and the tables the call writes (`cohort`, `cohort_definition`, a `table_name` table). The R snapshot also
records the temporary tables left behind.

Take both snapshots with the same script file: a warning records the file it points at, which is the snapshot script
itself when the warning targets the caller.

## define_study_cohort

Cases: the 70 scenarios of `tests/fixtures/study_cohort_define_scenarios.csv` (attrition on), plus 27 option variants
(materialise, outcome cohort, all stays, protocol aliases, admit dates, episode merging, still-in-hospital, transfers,
diabetes and metformin/PCOS rules, deprecated age method, every outcome) and 19 (R: 20) invalid inputs, plus a
`persist_keys` round trip.

```sh
# before the change (e.g. on a checkout of main)
python scripts/validation/refactor_equivalence/snapshot_define_study_cohort.py <repo> before.pkl
Rscript scripts/validation/refactor_equivalence/snapshot_define_study_cohort.R <repo> before.rds
# after the change
python scripts/validation/refactor_equivalence/snapshot_define_study_cohort.py <repo> after.pkl
Rscript scripts/validation/refactor_equivalence/snapshot_define_study_cohort.R <repo> after.rds
python scripts/validation/refactor_equivalence/compare_snapshots.py before.pkl after.pkl    # prints IDENTICAL
Rscript -e 'stopifnot(identical(readRDS("before.rds"), readRDS("after.rds")))'
```

Result for the 2026-12-13 split (main d951136 vs the refactor): Python 97 cases identical, R 98 cases identical. Two
snapshots of unchanged code are identical too, so the comparison is deterministic.

## run_study

Cases: 20 scenarios on the fake-site fixtures of `tests/test_multisite_anonymous.py` and `tests/test_data_gaps.py` (the
cohort and feature builders are stand-ins, so a whole run takes seconds): random labels with LOSO, figures and the DOCX
manuscript; reused features, the pre-0.25 folder layout and stale settings; a comparison with an earlier workbook; the
privacy check finding a site name; the benchmark and champion options; check-only runs; the legacy preset; sensitivity
(and its reuse without saved all-stays features); data gaps that fail, are allowed or are listed together; and the input
errors (unlabelled site, private_dir = out_dir, unknown gap name, observation-period cap too early, stray pinned site).

The clock is frozen, so the timings in the run record are 0. A snapshot records the returned dict and every file under
the output and private folders: JSON parsed, CSV and Quarto text, parquet frames, workbook cell values, DOCX document XML
and PNG hashes. XLSX and DOCX files embed their creation time, so their hashes in the output manifest (and the compared
workbook's hash in the run record) are masked; their contents are compared instead.

```sh
python scripts/validation/refactor_equivalence/snapshot_run_study.py <repo> before.pkl   # and after.pkl
python scripts/validation/refactor_equivalence/compare_snapshots.py before.pkl after.pkl
```

Result for the 2026-12-13 split: 20 scenarios identical (two snapshots of unchanged code are identical too).

## run_dqd

Cases: four databases (the study-cohort fixture; `dqd_violations.sql`, a small CDM that fails every check run_dqd makes
except NOT NULL, which the schema's own constraints prevent; an empty CDM schema; a database with no tables) times 12
option sets (all levels, each level alone, a lower-case level, an unknown level, two date ranges, a failure threshold, an
observation-period floor, a CDM version, and writing `output_json`). The snapshot keeps the result as JSON text, so the
order of checks and of their keys is compared too; the execution timestamp is masked.

```sh
python scripts/validation/refactor_equivalence/snapshot_run_dqd.py <repo> before.pkl scripts/validation/refactor_equivalence/dqd_violations.sql
Rscript scripts/validation/refactor_equivalence/snapshot_run_dqd.R <repo> before.rds scripts/validation/refactor_equivalence/dqd_violations.sql
```

Result for the 2026-12-13 split: Python 48 cases identical, R 48 cases identical (both find the same 404 failed checks).

## extract_medication_classes

Cases: two fixtures from the tests (`tests/test_v064b_medication_quality.py`: ATC beta blockers, oral and ophthalmic forms,
two sites; `tests/test_issue106_0350.py`: deprecated and brand-name combination products, with source values, routes and
drug types added) times 30 option sets: each strategy, every window and anchor, route and drug-type filters, by type,
combinations split, dose-form exclusions on the standard and the source side, combination ingredients off, the three
`on_unresolved` modes, a crosswalk with an unknown class, the audit, and invalid inputs. A snapshot records the flags,
their attributes, warnings and errors, and the temporary tables left on the connection. The R snapshot reads the same
fixtures from DuckDB files that `medication_fixture_files.py` writes. R's default `on_unresolved` was `"raise"` at the
time of the split (Python's is `"ignore"`), so the R beta-blocker cases pass `"ignore"` unless they set it; the R default
is now `"ignore"` too.

```sh
python scripts/validation/refactor_equivalence/snapshot_extract_medication_classes.py <repo> before.pkl
python scripts/validation/refactor_equivalence/medication_fixture_files.py <repo> fixtures/
Rscript scripts/validation/refactor_equivalence/snapshot_extract_medication_classes.R <repo> before.rds fixtures/
```

Result for the 2026-12-13 split: Python 60 cases identical, R 60 cases identical.
