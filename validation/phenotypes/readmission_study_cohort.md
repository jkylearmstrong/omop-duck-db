# Phenotype specification: 30-day readmission study cohort (diabetes)

Filled from `validation/PHENOTYPE_SPECIFICATION_TEMPLATE.md`. Sections 1, 3, 4 and 6 describe the code; sections 2, 5 and 7 are for
the clinical owner and are left open. This is not a clinical approval.

## 1. Identity

| Field | Value |
| --- | --- |
| Name and version | All-cause 30-day readmission after an adult inpatient stay, patients with diabetes; package version 0.53.0 |
| Kind | Cohort entry (index stay) and outcome (readmission) |
| Clinical owner | to be named |
| Implementation | `define_study_cohort()` (R and Python) with `omop_etl.study_run.PROTOCOL_COHORT_PARAMS`; portable versions `inst/cohorts/target_cohort.sql` / `.circe.json` and `outcome_cohort.sql`, which differ in documented ways (section 3) |
| Status | Draft |

## 2. Clinical intent

To be completed by the clinical owner.

## 3. Definition (from the implementation)

With `s` the admission date and `e` the discharge date of a stay:

- **Index stays:** visits with `visit_concept_id` 9201 (inpatient) or 262 (emergency room and inpatient), with `e - s >= 1` day.
- **Age:** 18 or over in completed years on the admission date (missing birth month or day count as 1). A missing month or day
  therefore takes the earliest possible birth date, which gives the oldest possible age: the convention can only admit a person
  at the limit, never exclude one. A person with no birth year has no age and is not eligible. A day recorded without a month
  counts as no month. Size on real data: `scripts/validation/age_birth_date_boundary.sql` counts the stays whose verdict would
  change if the latest possible date were used (CO-11); the convention needs clinical approval (section 5).
- **Wash-in:** an observation period that starts on or before `s - 365` and covers `s`; without observation periods, another visit
  on or before `s - 365`.
- **Diabetes (patient-level, on or before admission):** a condition with ICD-9-CM 249/250 or ICD-10-CM E08–E13 source codes or, since
  0.53.0, any concept below "Diabetes mellitus" (201820) or "Complication due to diabetes mellitus" (442793) except diabetes coded in pregnancy
  (until 0.52.0, one of 11 listed standard concepts); or a drug record whose source text names one of ten antidiabetic drugs (`diabetes_drug_rule =
  "names"`; `"atc_a10"` uses the ATC A10 hierarchy instead; `"rxnorm_cuis"` with a list of codes, matched exactly, and `diabetes_drug_records =
  "prescribed"` is the rule of the SAS extraction, prescriptions only, not the default; `"prescribed_not_pregnant"` also
  leaves out a prescription within 280 days of a pregnancy or birth code, not the default and not in the SAS extraction); or an HbA1c result of 6.5 % or more (listed concepts or LOINC codes) on the NGSP % scale: mmol/mol results (LOINC
  59261-8, unit 9579) converted with the IFCC-NGSP master equation, results in any other recorded unit not used, unitless results
  read as % only up to 20 (review 2026-12-13 F4; needs clinical review). The PCORnet null codes `NI` and `UN` as unit text count as
  no unit; `OT` counts as no unit only for values up to 20 and above 20 is not used (C500 follow-up; the `OT` choice needs clinical
  review).
- **Excluded stays:** discharged to "Patient died" (4216643) or a death record on or before `e`; discharged to another acute-care
  hospital (8717); discharge status "SH" (still in hospital at extraction).
- **Excluded patients:** metformin as the only antidiabetic drug with prediabetes or polycystic ovary syndrome and no diabetes
  diagnosis (ICD-10 rule, `exclude_metformin_only_prediabetes_pcos = TRUE`). `metformin_only_keep_hba1c = TRUE`,
  not the default, keeps those with an HbA1c of 6.5 % or more at any time.
- **Follow-up:** kept only with a readmission in the window or a visit, measurement, condition or drug record dated on or after
  `e + 30`. A death is not follow-up evidence for this outcome (default `readmission_estimand = "survivors"`; with `"population"`
  a death after discharge completes follow-up).
- **One stay per patient:** a seeded random draw among the patient's eligible stays (MD5-based `stable_random`, the same on every
  engine); a previous draw can be pinned.
- **Outcome:** another 9201 or 262 visit starting in `(e, e + 30]`: not on the discharge day, up to and including day 30.

**Canonical definition (Kyle, 2026-12-13):** `define_study_cohort()` as above. The portable SQL / Circe files are approximations for
other OHDSI tools and are not expected to give the same population; `tests/test_canonical_vs_portable_cohort.py` pins every
difference on the reviewer case file: the portable versions also include C07 (age), C09 (length of stay), C11 (wash-in), C14
(follow-up by observation period), C16 (death in the window), C22 (transfer), C23 (SH), Circe also C13 (discharged dead without a
death record); C19 gets an earlier index stay; every index date is the discharge date. The portable diabetes definition
(`diabetes_phenotype.circe.json`) compares the raw HbA1c value with 6.5 (no unit conversion).

**Estimand (Kyle, 2026-12-13):** readmission among 30-day survivors by default (`readmission_estimand = "survivors"`); the opt-in
`readmission_estimand = "population"` keeps patients who die after discharge as competing events.

Differences of the portable SQL / Circe target cohort: index date is the discharge date, the earliest eligible stay is used, age is
the year difference at discharge, follow-up is verified by the observation period (or a death in the window), and there is no
length-of-stay, wash-in, diabetes, transfer or "SH" rule (see the header of `inst/cohorts/target_cohort.sql`).

## 4. Data dependencies

`person` (birth date), `visit_occurrence` (visit concept, dates, `discharged_to_concept_id`, `discharged_to_source_value`),
`observation_period`, `death`, `condition_occurrence` (source values), `drug_exposure` (source text), `measurement` (HbA1c).
A site without `discharged_to_source_value` skips the "SH" rule with a warning.

## 5. Known failure modes

To be completed by the clinical owner. Points the implementation raises for review (questions, not findings):

- The diabetes rule uses listed concept ids and drug-name text, not vocabulary hierarchies; HbA1c is put on the NGSP % scale (section 3), but the unitless rule and the portable Circe/SQL diabetes definition (unit-blind) need review.
- Patients who die within 30 days of discharge without another record leave the cohort (KNOWN_LIMITATIONS).
- A readmission on the discharge day (transfer, overlapping record) is not counted.
- Partial birth dates (section 3, Age): approve the earliest-date convention or name another (latest date, mid-point, or
  exclude stays whose verdict depends on it). The count query gives the number of stays at stake; with full PCORnet `BIRTH_DATE`
  values it is expected to be zero, but that is to be confirmed on the site databases.
- Portable definitions and outcomes: the live-testing comparison of the canonical and portable cohorts (LT-04b, C502) compares
  patients, not index stays. Two definitions can select the same patients with different index stays, index dates and so
  different 30-day outcomes. That comparison does not show outcome equivalence, and none is claimed (canonical definition note
  above).

## 6. Tests and evidence

Register rows CO-11 (partial birth dates at the age limit), CO-03 (expected membership, 25 cases with these settings apart from the diabetes rules and the random draw), and the
`define_study_cohort` golden and oracle tests (`tests/test_define_study_cohort.py`). Diabetes pathways: `tests/test_circe_definitions.py`.

## 7. Validation plan and acceptance criteria

To be completed by the clinical owner.

## 8. Change log

| Date | Version | Change | By |
| --- | --- | --- | --- |
| 2026-12-13 | draft | Definition sections filled from the code | Package maintainer (draft) |
| 2026-12-14 | draft | Age with a partial birth date spelled out, boundary count (CO-11); patient-level limit of LT-04b noted | Package maintainer (draft) |
