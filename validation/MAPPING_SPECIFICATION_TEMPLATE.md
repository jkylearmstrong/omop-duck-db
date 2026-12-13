# Clinical domain mapping specification: template

**Status: Proposed (template).** A blank specification of how one clinical domain goes from the source extract into OMOP. Write one
per domain (drug exposure, diagnoses, laboratory results, procedures, visits, death, observation periods). Keep it in
`validation/mappings/<domain>.md`, versioned with the code that implements it. No specification has been filled in or approved yet.

A mapping that runs without error is not necessarily a clinically valid mapping. This document is the definition the code is
checked against (acceptance gate 1 in the [checklist](STATISTICAL_CLINICAL_VALIDATION_CHECKLIST.md#acceptance-gates)); the
[vocabulary mapping review](VOCABULARY_MAPPING_REVIEW_TEMPLATE.md) records whether a site's data follow it.

Only codes, concept ids and rules belong here: no site names, per-site counts or patient-level values.

## 1. Header

| Field | Value |
| --- | --- |
| Domain | |
| Target OMOP table(s) | |
| Specification version and date | |
| Package version and git revision it describes | |
| Implementing functions (Python and R) | |
| Tests that check it (register ids from [`TEST_REGISTER.md`](TEST_REGISTER.md)) | |
| Clinical owner | |

## 2. Source fields

| Source table | Source field | Meaning | Required? | Target field |
| --- | --- | --- | --- | --- |
| | | | | |

## 3. Codes and target concepts

One row per source code system or value set. Where a concept set is used, name its file under `inst/extdata/concept_sets/` and
its version instead of listing every code.

| Source code system / value | Source concept or code | Target OMOP concept (id and name) | Standard? | How chosen (vocabulary `Maps to`, custom mapping, rule) |
| --- | --- | --- | --- | --- |
| | | | | |

## 4. Inclusion and exclusion rules

| Rule | Rows kept | Rows dropped, and how the drop is counted |
| --- | --- | --- |
| | | |

## 5. Units and values

For measurements and drug quantities. UCUM codes are case-sensitive: matching is exact unless a reviewed row in this table says
otherwise. The original source value and unit are kept in the `*_source_value` fields.

| Source unit (exact text) | Target unit concept (UCUM code, id) | Conversion | Plausible range after conversion | Reviewed by |
| --- | --- | --- | --- | --- |
| | | | | |

Qualitative results (positive, negative, detected, text values):

| Source value | Target `value_as_concept_id` | Reviewed by |
| --- | --- | --- |
| | | |

Clinical thresholds applied to this domain (for example HbA1c 6.5 % applies to NGSP % only, not to IFCC mmol/mol without
conversion):

| Threshold | Unit it applies to | Conversion for other units |
| --- | --- | --- |
| | | |

## 6. Dates

Date conventions are inclusive unless stated. Use the terms of the
[temporal definitions](STATISTICAL_CLINICAL_VALIDATION_CHECKLIST.md#temporal-definitions).

| Target date field | Source field(s), in order of precedence | Fallback when missing | Rows dropped when no date | Notes (for example end = start + days_supply - 1) |
| --- | --- | --- | --- | --- |
| | | | | |

## 7. Missing, invalid and conflicting records

| Situation | What the ETL does | How it is reported |
| --- | --- | --- |
| Missing value | | |
| Missing or malformed date | | |
| Duplicate record | | |
| Conflicting records for one patient | | |
| Patient missing from the patient file | | |

## 8. Known limitations

List each limitation and link its entry in [`KNOWN_LIMITATIONS.md`](KNOWN_LIMITATIONS.md).

## 9. Review and approval

Filled in only by the reviewer. Nothing here is filled in by a script or an assistant.

| Role | Name | Date | Specification version | Decision (approved / approved with changes / not approved) | Notes |
| --- | --- | --- | --- | --- | --- |
| Clinical reviewer | | | | | |
| Statistical reviewer (dates, units, thresholds) | | | | | |
