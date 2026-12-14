# External review 2026-12-14: live-testing evidence (sections 9-12)

**What this is:** the maintainer's verification of an external reviewer's further review (an AI-assisted review, received
2026-12-14), claim by claim, against the repository at `d697198` (tag `v0.51.0`) and the maintainer's run records. It is a review
input, not a sign-off: it fills no reviewer role in the [acceptance matrix](../ACCEPTANCE_MATRIX_0.51.0.md) and accepts no row.

## Verdicts

| # | Claim | Verdict | Evidence |
| --- | --- | --- | --- |
| 1 | PR 191 added the C502 scripts and synthetic tests and states none was run on real data | Correct | PR 191 description ("Nothing here was run on real data"); still true: [C502_RESULTS.md](../results/C502_RESULTS.md) is a template marked NOT RUN |
| 2 | `LIVE_TESTING_ACCEPTANCE.md` records no completed result lines | Correct at `d697198` | Scoring lines added with this record (C500 and C510 items only; C502 items say "not run") |
| 3 | PR 201 records five-site aggregates: 72,500 of 1,959,300 stays with no principal diagnosis (3.7%); about 100 of 610,400 people with unknown sex; 12,200 of 2,023,900 stays with discharge `OT` (0.6%); two new indicators | Correct, and correctly described as aggregate release-check results not independently reproduced | PR 201; [C500_EVIDENCE_RECONCILIATION.md](../results/C500_EVIDENCE_RECONCILIATION.md) section 3 |
| 4 | Unknown sex should not be read as male; missing principal diagnosis deserves its own representation; discharge `OT` is a recorded category, not missingness | Agrees with the decisions already taken (PR 200, 201; `OT` unchanged) | ET-29, ET-30, ET-33 |
| 5 | The next manuscript rerun is a new analytical specification; the old options reproduce C372/C500 | Correct, with one correction: C500 is not a valid baseline (it carries the HbA1c null-unit defect, LF-01). The old options reproduce C372 | NEWS 0.51.0; [C510_COMPARISON.md](../results/C510_COMPARISON.md) |
| 6 | PR 198: a null or blank `RESULT_QUAL` with a meaningful `RAW_RESULT` gave concept 0 in a fresh build while the migration already used `RAW_RESULT` | Correct | PR 198 table row 1; ET-25 |
| 7 | "PR #218 subsequently raised the stored-rule versions to 0.51.0" | **Wrong identifier, right substance.** There is no PR 218 (the newest PR is in the 200s). `218b83c` is a commit SHA: "Stored rules: lab result concepts and dispensing supply raised to 0.51.0", part of PR 202 (the 0.51.0 bump, merged at `d697198`) | `git show 218b83c`; PR 202 |
| 8 | Migration: package-built databases migrate the two raised stored rules; CPT4 / `CH` procedure mapping and trimmed demographic and encounter codes need a rebuild; databases from a separate builder are not changed by `migrate_database()` | Correct. The sister-site guide's upgrade table already said so row by row; it now also has a "What `migrate_database()` does not change" table, says that `"current"` after a migration covers stored rules only (`built_with` shows the last full build), and adds the CPT4 vocabulary reload | `vignettes/sister_site_guide.Rmd`; `python/omop_etl/db_build.py` (`check_database_build`, `migrate_database`) |
| 9 | C500: partially evidenced | Fair. Consolidated now (totals only) | [C500_EVIDENCE_RECONCILIATION.md](../results/C500_EVIDENCE_RECONCILIATION.md) |
| 10 | C501: no completed public validation record; unverified | Accurate about the public record, not about execution: C501 ran to completion on 2026-12-14 (no pre-named challenger passed the gate; champion unchanged). It is not reviewed | [C501_STATUS.md](../results/C501_STATUS.md) |
| 11 | C502 (ETL audit, cohort parity, DQD): ready, execution unverified | Correct | [C502_RESULTS.md](../results/C502_RESULTS.md) |
| 12 | Age: missing birth month or day treated as 1 can misclassify age near the threshold | Correct. One addition: day and month 1 is the earliest possible birth date, so the computed age is the oldest possible and the convention can only admit a person at the limit, never exclude one. Spelled out in the phenotype specification; the convention is a clinical question there (section 5); boundary test and a read-only count query added (CO-11). The count on the site databases is not yet run | `validation/phenotypes/readmission_study_cohort.md`; `tests/test_age_birth_date_boundary.py`; `scripts/validation/age_birth_date_boundary.sql` |
| 13 | The C502 cohort comparison is patient-level and does not establish equivalence of index admission, index discharge date, outcome window or follow-up | Correct. Documented in the script, the phenotype specification and LT-04(b). A stay-level comparison (canonical with `sampling_rule = "first"`, matched on person and discharge date, then the outcome) is proposed, not built: the maintainer's decision of 2026-12-13 is that the portable files are approximations, so no outcome equivalence is claimed | `scripts/validation/cohort_path_comparison.py` docstring |
| 14 | HbA1c raw value against normalised value in the portable definitions is unresolved | Correct and already recorded: the portable diabetes definition compares the raw value with 6.5; LT-04(b) separates that part (F4) | Phenotype specification section 3; acceptance matrix G1-07 |
| 15 | Statistical numerical reference tests, synthetic membership tests, null-code regression tests, migration and round-trip infrastructure, and the two indicators can be accepted as existing evidence | Agree that the evidence exists; acceptance itself needs the named reviewer roles (none named) | Acceptance matrix gates 3 and 4 |

## What changed in the repository with this record

- `validation/results/`: C500 evidence reconciliation, C501 status, C502 results template (not run), C510 comparison.
- `LIVE_TESTING_ACCEPTANCE.md`: scoring lines; LT-04(b) limit. LT-11 log: LF-01 to LF-03.
- Acceptance matrix 0.51.0: rows G1-02, G1-05, G1-07, G2-03, G2-09, OP-04 point to the new evidence; no row accepted.
- Phenotype specification (age rule, two questions for the clinical reviewer); register row CO-11; sister-site guide migration
  table.
