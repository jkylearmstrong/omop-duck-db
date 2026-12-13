# Vocabulary mapping review: template

**Status: Proposed (template).** A blank record for one review of how a site's source codes map to standard OMOP concepts. Copy it
per site and vocabulary release, fill it in at the site, and keep the filled copy where the site's governance allows. Only
aggregate, suppressed numbers belong in this repository. No review has been recorded yet.

Mechanical parity (R and Python produce the same rows) is checked by the test suite. This review is the other half: whether the
mapping is clinically right. A reviewer fills in the judgement fields; nothing here is filled in by a script or an assistant.

## 1. What was reviewed

| Field | Value |
| --- | --- |
| Site (letter only, never the name) | |
| Source system and extract date | |
| ETL and package version (`omop_etl.__version__`, git revision) | |
| Vocabulary release (`vocabulary` table, `vocabulary_version` of `None`) | |
| Custom mappings in use (`source_to_concept_map`, Usagi files) and their version | |
| Reviewer(s) and role | |
| Review date | |

## 2. Coverage, from the build

Run `omop_etl.mapping_coverage.mapping_coverage_report(con)` (counts below 11 are suppressed) and paste the `summary` table.

| Domain table | Rows | % rows mapped | % rows standard | Source codes | % codes fully mapped | Notes |
| --- | --- | --- | --- | --- | --- | --- |
| condition_occurrence | | | | | | |
| procedure_occurrence | | | | | | |
| drug_exposure | | | | | | |
| measurement | | | | | | |
| observation | | | | | | |
| visit_occurrence | | | | | | |

Source-to-target counts: attach the output of `scripts/validation/etl_reconciliation.py` (kept at the site; per-site counts do not
go into the public repository). Every target with status `check` needs an explanation below.

## 3. Unmapped and doubtful codes

From the `unmapped` table of the same report, and `omop_etl.mapping.export_unmapped_codes()` for the full list at the site. List
the codes that matter for the study (outcome, exposure, inclusion and exclusion criteria, features), not every rare code.

| Domain | Source code (or group) | Rows (suppressed) | Used by the study? | Proposed action (map / leave / custom) | Decision and reason |
| --- | --- | --- | --- | --- | --- |
| | | | | | |

## 4. Custom mappings

One row per custom mapping (`source_to_concept_map` row or Usagi entry). Each needs a reason a second person can check.

| Source code | Source vocabulary | Target concept id and name | Equivalence (equal / wider / narrower) | Reason | Second reviewer agrees? |
| --- | --- | --- | --- | --- | --- |
| | | | | | |

## 5. Study-critical concept sets

For each concept set the study uses, confirm the mapped source codes land inside it, and that no frequent source code that should
be inside it falls outside.

| Concept set (file in `inst/`) | Checked by | Codes inside as expected? | Codes missing that should be inside | Action |
| --- | --- | --- | --- | --- |
| | | | | |

## 6. Findings and disposition

| # | Finding | Severity (critical / high / medium / low) | Disposition (fixed in version, accepted with reason, open) | Owner |
| --- | --- | --- | --- | --- |
| | | | | |

## 7. Sign-off

Signed only by the reviewer, with the date, the package version and the vocabulary release reviewed. Left blank until then.

| Reviewer | Role | Date | Package version and revision | Vocabulary release | Signature |
| --- | --- | --- | --- | --- | --- |
| | | | | | |
