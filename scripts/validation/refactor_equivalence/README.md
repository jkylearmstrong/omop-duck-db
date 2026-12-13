# Refactor equivalence checks (review F7)

Review finding F7 (2026-12-13) asked for the largest functions to be split. Each split must change no output. These
scripts snapshot a function's results on the committed test fixtures before and after a refactor, and compare them.

A snapshot records, for each case: the returned rows (exact), the attributes (attrition, definition, summary), every
warning with the file it points at (so a moved `warnings.warn` keeps its `stacklevel`), the error type and message for
invalid inputs, and the tables the call writes (`cohort`, `cohort_definition`, a `table_name` table). The R snapshot also
records the temporary tables left behind.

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
