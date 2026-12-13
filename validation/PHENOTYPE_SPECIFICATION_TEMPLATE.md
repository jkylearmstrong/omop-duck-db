# Phenotype specification: template

**Status: Proposed (template).** One specification per phenotype or outcome intended for clinical use. Copy this file to
`validation/phenotypes/<name>.md`. The *Definition* sections can be filled from the code; the *Clinical intent*, *Known failure
modes* and *Acceptance criteria* sections need the clinical owner, and stay marked "to be completed by the clinical owner" until
then. A specification is not approval: approval is recorded with `CLINICAL_REVIEW_RECORD_TEMPLATE.md`.

## 1. Identity

| Field | Value |
| --- | --- |
| Name and version | |
| Kind (cohort entry / inclusion rule / outcome / exposure / covariate) | |
| Clinical owner (name and role) | to be named |
| Implementation (function, SQL or Circe file, concept-set files) | |
| Package version and revision described | |
| Status (Draft / Under review / Approved for use / Retired) | Draft |

## 2. Clinical intent (clinical owner)

What the phenotype is meant to capture, in clinical words; who should be in and who should not; the intended use (cohort entry,
outcome for a prediction model, covariate).

## 3. Definition (from the implementation)

- Entry event and index date.
- Inclusion and exclusion criteria, each with its time window relative to the index date.
- Concept sets: file, vocabulary, standard concepts and whether descendants are included; source-code rules, if any.
- Outcome window (open or closed at each end), follow-up requirement and censoring.
- Tie rules (same-day events, several eligible episodes per person).
- Parameters and their defaults.

## 4. Data dependencies

Tables and fields used; known gaps at any site (fields empty, vocabularies not mapped); what happens when a field is missing.

## 5. Known failure modes (clinical owner, with the implementer)

Patients the definition is likely to miss (false negatives) or include wrongly (false positives), and why.

## 6. Tests and evidence

Test register rows (`validation/TEST_REGISTER.md`) and expected-membership cases that cover this definition.

## 7. Validation plan and acceptance criteria (clinical owner, before results are seen)

Reference standard (chart review or other), sampling (algorithm-positive and algorithm-negative), sample size, adjudicators,
measures (PPV, sensitivity with intervals) and the thresholds that count as acceptable.

## 8. Change log

| Date | Version | Change | By |
| --- | --- | --- | --- |
