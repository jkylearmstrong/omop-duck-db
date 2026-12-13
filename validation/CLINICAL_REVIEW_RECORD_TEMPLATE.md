# Clinical review record: template

**Status: Proposed (template).** The record of one independent clinical review of a phenotype specification. Copy per review to
`validation/reviews/<phenotype>-<date>.md` if the content may be public, otherwise keep it at the site under its governance. It is
filled in by the reviewer, not by the implementer, a script or an assistant. No review has been recorded yet.

Patient-level adjudication (charts, identifiers, dates) never goes into this repository; only aggregate results, with counts below
the minimum cell size suppressed.

## 1. What was reviewed

| Field | Value |
| --- | --- |
| Phenotype specification (file and version) | |
| Package version and revision | |
| Reviewer (name, role, specialty) | |
| Independence (not an author of the definition? conflicts?) | |
| Review dates | |

## 2. Review of the definition

| Element | Reviewer's assessment (agree / change / question) | Comment | Implementer's response | Resolved? |
| --- | --- | --- | --- | --- |
| Clinical intent | | | | |
| Entry event and index date | | | | |
| Inclusion and exclusion criteria | | | | |
| Concept sets | | | | |
| Outcome definition and window | | | | |
| Washout and follow-up | | | | |
| Known failure modes | | | | |

## 3. Reference-standard validation (if done)

| Field | Value |
| --- | --- |
| Reference standard and adjudication guide | |
| Sampling (algorithm-positive, algorithm-negative, strata) | |
| Adjudicators and blinding | |
| Agreement between adjudicators (kappa or percent) | |
| PPV (95% CI) | |
| Sensitivity (95% CI), if the sampling supports it | |
| Results by subgroup and period | |
| Acceptance criteria met? | |

## 4. Disagreements

| # | Issue | Positions | Resolution | Date |
| --- | --- | --- | --- | --- |

## 5. Decision

One of: approved for the stated intended use; approved with conditions (listed); not approved (reasons). Signed only by the
reviewer.

| Decision | Conditions | Reviewer | Date | Specification version | Package revision |
| --- | --- | --- | --- | --- | --- |
| | | | | | |
