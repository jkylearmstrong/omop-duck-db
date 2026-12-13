# Statistical and clinical assessment of 0.50.0 (2026-12-13): what each claim checked out as

**Status: record.** An external statistical and clinical validation assessment of tag `v0.50.0` (`44f4d27`), received
2026-12-13. Its conclusion was *not approved for sign-off*; it is a technical review, not a statistical or clinical approval, and
it names no reviewer. Each concrete claim was checked against the code and documents at `44f4d27`. "Correct" means the release
shows it; "partly" means some of it holds; "already covered" means the release already says or does it. Its proposed next step,
a release-specific acceptance matrix, is [`ACCEPTANCE_MATRIX_0.50.0.md`](../ACCEPTANCE_MATRIX_0.50.0.md); the last column points to
its rows.

| Claim | Verdict | What the release shows | Matrix |
| --- | --- | --- | --- |
| None of the four gates is met; no statistical or clinical sign-off is recorded | Correct, already covered | Checklist, Acceptance gates and section 3 of How this is maintained | Gate 4 |
| The readmission phenotype specification is a draft; intent, owner, failure modes and acceptance criteria are open | Correct, already covered | `phenotypes/readmission_study_cohort.md` sections 2, 5, 7 left for the clinical owner. Its section 5 still said HbA1c values are not unit-checked, which F4 changed; corrected with this record | G1-01 |
| HbA1c unitless assumptions and the drug-name rule need clinical review | Correct, already covered | KNOWN_LIMITATIONS and CO-05 say so | G1-02 |
| No phenotype has independent clinical review or reference-standard validation | Correct, already covered | KNOWN_LIMITATIONS, checklist section 5 | G1-01, G1-09 |
| Orphan records are counted, but not who is affected | Correct | ET-05 counts dropped rows per table (so the domains are known), not distinct patients, and not whether those patients could have entered a cohort. The study's site databases are built by a separate builder, where these rows show as `orphans` in `etl_reconciliation_report` | G2-02 |
| CPT4 procedures can map to concept 0 | Partly | The README says so. The code does not obviously do it: `load_vocabulary()` keeps CPT4 concepts (including a separate `CONCEPT_CPT4.csv`) with placeholder names, and the procedure loader maps by vocabulary and code. Either the README line is out of date or Athena downloads lack the CPT4 rows; needs a check on a real download. The readmission cohort reads no procedure table | G2-06 |
| Observation periods are extended with observations, devices and death; extension is not proof of continuous observation | Correct | ET-13; `event_domains = "legacy"` keeps the old rule. The checklist already lists the missing before/after follow-up comparison (D5). Does not reach C500 (separate builder) | G2-08 |
| Missing, zero, negative or non-numeric days supply gives a one-day exposure | Correct | NEWS 0.50.0 and `build_omop_cdm` (DISPENSING). The rows that take the fallback are not counted, and there is no sensitivity analysis. The study's medication features read start dates, which the fallback does not change | G2-04 |
| Two readmission estimands, `"survivors"` and `"population"`; the choice belongs to the protocol | Correct, already covered | CO-06; survivors default was the maintainer's decision; the checklist marks the study's choice as needing statistical review | G1-06 |
| Portable Circe/SQL definitions index on the discharge date; `define_study_cohort()` on admission | Correct, already covered | `inst/cohorts/target_cohort.sql` header, phenotype spec section 3, CO-07 pins every difference; the maintainer decided the canonical definition and that the portable files are approximations | G1-07 |
| Survival simulation: 1,000 replicates of n = 200; coverage 95.7%, 96.1%, 96.1%, 95.5% | Correct | `results/survival_simulation.md`, one data-generating process | G3-09 |
| Fine-Gray takes one binary or numeric covariate, covariate-independent censoring, no time-varying covariates | Correct, already covered | KNOWN_LIMITATIONS | G3-03 |
| Propensity model is main-effects logistic with median imputation | Correct, already covered | KNOWN_LIMITATIONS | G3-04 |
| Independent reference tests exist for survival, competing risks, propensity, matching, calibration | Correct | SV-, CR-, PS-, MT-, CA-, PM- rows of the register | Gate 3 |
| Parity is not independent verification | Correct, already covered | Checklist introduction says the same | G3-11 |

No claim was found wrong. The new gaps it adds over the checklist are counts the code does not produce yet (distinct orphan
patients, concept-0 rows per domain, rows on the one-day supply fallback) and the wider simulation list.
