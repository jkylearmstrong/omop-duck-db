# External review of 2026-12-13: what happened to each finding

**Status: record.** One row per finding of the external review of commit `a540d24` (F1 to F23), of the review of
PR 185, and of the second review pasted the same day, with the verdict after checking it against the code, and where the
change is. "Confirmed" means the finding was reproduced; "partly" means some of it held. Each fix was written test-first
in R and Python unless the row says otherwise; the tests are in `tests/test_review_2026_12_13.py` and
`tests/testthat/test-review-2026-12-13.R`, and in [TEST_REGISTER.md](../TEST_REGISTER.md).

## F1 to F23 (review of `a540d24`)

| Finding | Verdict | What was done | Where |
| --- | --- | --- | --- |
| F1 ETL re-run contract | Confirmed | A second full `etl_pcornet()` run stops unless `overwrite = TRUE` (maintainer's choice); the reset also empties `device_exposure`, `payer_plan_period`, `cost` | PR 180 (ET-07) |
| F2 `with_differential_privacy()` | Confirmed, wider | `with_laplace_noise()`: inverse-CDF Laplace, drawn once into a table, no DP claim; old name deprecated, removed in 1.0.0 (a test enforces it) | PR 180, PR 185 (PR-04) |
| F3 pyarrow pin | Confirmed | `>=23.0.1,<27.0`; exact pin in `constraints/reference-env.txt` | PR 180 |
| F4 manuscript dependencies, hardcoded values | Confirmed, except the metformin id | `pypdf`, `grateful_py`, `jinja2` moved to the `[manuscript]` extra; `run_study(document = TRUE)` stops before any work with the install hint; `load_cdm_source()` takes `cdm_etl_reference` and `source_documentation_reference` (default still the package URL). `_METFORMIN_INGREDIENT = 1503297` is kept: it is the standard OMOP concept id of the RxNorm metformin ingredient (stable across vocabulary releases) and is expanded to all descendants through `concept_ancestor`, as the vocabulary-hierarchy rule asks | PR 185 |
| F5 `site_id` in SQL text | Partly | Whole numbers only, refused before anything is written | PR 180 (ET-08) |
| F6 observation period, drug era | Confirmed | Periods also use observation, device and death (`event_domains = "legacy"` keeps the old rule); eras per RxNorm ingredient, inclusive dates, `gap_days` = uncovered days (`by = "legacy"` keeps the old rule); DISPENSING ends on its last day of supply | PR 185 (ET-10, ET-13) |
| F7 very large functions | Done before 0.50.0 | Kyle asked (2026-12-13) for it before 0.50.0. Done as behaviour-preserving splits, one function per PR, each proven to change no output with `scripts/validation/refactor_equivalence/` (rows, attrition, warnings, errors, written tables, before vs after). Done: `define_study_cohort()`, `run_dqd()` and `extract_medication_classes()` (R and Python), `run_study()` (Python; there is no R version). Found while splitting, left unchanged by the split and then fixed in a separate commit (Kyle's choice, 2026-12-13): R's source strategy ignored `drug_type_concept_ids` (Python applies it), and R's `on_unresolved` defaulted to `"raise"` (Python `"ignore"`); R now matches Python on both | `scripts/validation/refactor_equivalence/` |
| F8 `print()` in the library | Confirmed | Python ETL, vocabulary, mapping and remapping lines go through the `omop_etl` logger (prints as before by default; quiet with `logging`); CLI output still printed; R keeps `cat()` progress, errors already use `stop()` / `warning()` | PR 185 |
| F9 swallowed exceptions | Confirmed | 48 `except Exception: pass` handlers now log at DEBUG; a test keeps the package free of them | PR 185 |
| F10 vitals plausibility | Documented, not changed | Plausibility filtering stays off by default (an ETL does not delete source values; DQD flags them); `plausible_ranges = TRUE` turns it on | PR 180 |
| F11 identifiers | Partly | `dqd.py` and `export.py` were already safe; CLI table/partition/output names are now checked | PR 180 |
| F12 lab units | Confirmed | Exact UCUM code, then only the reviewed spellings in `inst/extdata/lab_mappings/` (UCUM is case-sensitive: no case folding); `RESULT_QUAL` through a reviewed list; unmapped values counted | PR 185 (ET-11) |
| F13 vocabulary load failures | Confirmed | A partial load warns and returns `FALSE` (not an error, by choice) | PR 180 (ET-06) |
| F14 source de-duplication | Confirmed, wider | 12 sites per language now order by the whole source row | PR 180 (ET-09) |
| F15 repeated `Maps to` SQL | Confirmed | One definition, `inst/sql/maps_to.sql`, for both ETLs | PR 185 |
| F16 duplicate import | Confirmed | Removed | PR 180 |
| F17 `googledrive` guard | Confirmed | Named in the error | PR 180 |
| F18 missing R examples | Confirmed | Examples for `build_schema()` (runs), `load_vocabulary()` and `etl_pcornet()` (need real files, so not run) | PR 185 |
| F19 dependency monitoring | Confirmed | Dependabot and a weekly `pip-audit` workflow; the security-updates switch in the repository settings is the maintainer's to check | PR 180 |
| F20 Windows CI note | Confirmed | KNOWN_LIMITATIONS corrected | PR 180 |
| F21 `requirements.txt` | Confirmed | `jinja2` added; a test keeps it a superset of the core dependencies | PR 180 |
| F22 `"inpatient"` and 262 | Confirmed | `"inpatient"` = 9201 and 262; `"inpatient_only"` = 9201. The study protocol already used both, so the manuscript cohort does not change; `visit_type_reconciliation()` counts the effect | PR 185 (CO-04) |
| F23 missing discharge date | Confirmed | A 0-day stay is still loaded (the CDM needs an end date) and is now counted and printed; orphan encounters are not counted | PR 185 (ET-12) |

## Review of PR 185

| Finding | Verdict | What was done |
| --- | --- | --- |
| F-185-01 end date one day late | Confirmed (OHDSI THEMIS: start + days_supply - 1) | Fixed in the era SQL and the DISPENSING loader; 1-day supply ends on its start day; missing, zero, negative or non-numeric supply gives a 1-day exposure |
| F-185-02 `gap_days` overcounts | Confirmed (12 where 11 days were uncovered) | Inclusive day counts; tests for adjacent, overlapping, same-day, separated exposures, several gaps and the 30-day window. A later review of the first commit accepted 12 as "era span − covered days"; that holds only if dates are exclusive. With the inclusive end date of F-185-01 (an exposure covers its end day), Jan 1-20 covers 20 days and Feb 1-Mar 2 covers 31, the era spans 62 days, and Jan 21-31 (11 days) is uncovered. 11 is kept; the difference from OHDSI's date-difference scripts is in KNOWN_LIMITATIONS |
| F-185-03 case-insensitive UCUM | Confirmed (`G` gauss vs `g` gram, `S` siemens vs `s` second) | Fallback removed; exact code, then the reviewed spelling table only; collision tests |
| Qualitative mapping inventory | Accepted | Reviewed list (positive, negative, detected, not detected, indeterminate, borderline, equivocal, normal, abnormal, high, low, reactive, non-reactive, present, absent, trace); NI/UN/OT and unlisted values stay 0 |
| Cohort reconciliation for 262 | Accepted | `scripts/validation/visit_type_reconciliation.py`; to run on the site databases as part of the 0.50.0 rerun (maintainer, 2026-12-13), with the HbA1c unit check |
| Running list 31 to 34 | Confirmed | DISPENSING end dates (31), Rd regenerated (32), discharge audit counts only loaded rows of known patients (33), unmapped units and results counted (34) |

## Second review of 2026-12-13

| Item | Verdict | What was done |
| --- | --- | --- |
| 1 `dgx-build.yml` paths | Already fixed | PR 182 added `pyproject.toml`. `python/**` not added: it would run the 90-minute arm64 build on almost every PR, and ordinary CI catches Python import errors |
| 2 `check_env.py` hides import errors | Confirmed | An installed library that fails to import is `import_error`, never `missing`, and fails the `pinned` / `compatible` policies |
| 3 federated views use the first site's columns | Partly (columns were matched by name, so order did not matter) | A column missing at a site failed the view, an extra one was dropped silently; columns now come from every site, NULL plus a warning where a site lacks one (ET-14) |
| 4 statistical and privacy edge cases | Already documented | `KNOWN_LIMITATIONS.md` and `OMCP_THREAT_MODEL.md` (query tool stays non-blocking, maintainer's decision) |
| 5a R/Python surface area | Noted | Parity tests and the API snapshots are the control; no change |
| 5b Node 20 action versions | Already fixed | PR 184 moved to `actions/checkout@v7`, `docker/setup-buildx-action@v4`, `docker/build-push-action@v7` |

## Running list, low items

| Item | What was done |
| --- | --- |
| 25 register IDs | Duplicates renumbered (ET-07 to ET-09, PR-04); a test keeps IDs unique |
| 26 Laplace sign | Comment on why the dropped minus sign gives the same distribution; Kolmogorov-Smirnov test instead of a string match |
| 27 deprecated alias | Removal in 1.0.0 stated in the warning and enforced by a test |
| 28 report generator | Disagreeing cutoffs / training sizes listed, not the first record's; `merge_ledgers()`; figure text written into the PNG and scanned |
| 29 ENROLLMENT rows | Rows of unknown patients, with no start date or empty after clipping are counted and printed |
