# Acceptance matrix for release 0.51.0

**Status: Proposed.** Nothing here says the package is validated, and no sign-off is recorded. This is the
[0.50.0 matrix](ACCEPTANCE_MATRIX_0.50.0.md) carried to release 0.51.0: same rows and rules, with the evidence column moved to what
0.51.0 holds. Rows whose evidence or status changed are marked **(0.51.0)**. Requirements and priorities come from the external
statistical and clinical assessment of 0.50.0 (2026-12-13, not a sign-off; verdicts in
[`reviews/statistical_clinical_assessment_2026-12-13.md`](reviews/statistical_clinical_assessment_2026-12-13.md)).

The external reviewer's carry-forward of its technical acceptance to tag `v0.51.0` (dated 2026-12-14, an automated AI review
service) is recorded in
[`reviews/technical_acceptance_0.51.0_2026-12-14.md`](reviews/technical_acceptance_0.51.0_2026-12-14.md). It is an external
technical review: it fills no reviewer role below and accepts no row. Conditions C-1, C-3 and C-4 are closed there; C-2 is row
G2-09 and stays open. The reviewer retracted its 0.50.0 DQD figure (97 checks, 97 passed); no single check count stands for a
release here.

- **Release:** 0.51.0, tag `v0.51.0` at `d697198`. Evidence added after that commit counts for the next release's matrix, not this one.
  Exception: records of live runs made with this tagged release (C510, and C502 when it runs) are evidence for it; rows that cite
  them are marked **(2026-12-14 record)**. The records are drafts written from the maintainer's run reports, totals only; see
  [`reviews/live_testing_evidence_review_2026-12-14.md`](reviews/live_testing_evidence_review_2026-12-14.md).
- **Live-testing items** (`LT-xx`) refer to [`LIVE_TESTING_ACCEPTANCE.md`](LIVE_TESTING_ACCEPTANCE.md); register IDs (`SV-`, `CR-`,
  `PS-`, `CO-`, `ET-` ...) refer to [`TEST_REGISTER.md`](TEST_REGISTER.md).
- **Counts from site data stay at the site.** Only totals across sites, yes/no answers or synthetic numbers are written here. No
  site names, site letters or per-site counts.
- A row moves to *Evidence complete* only when its missing work is done, and to *Accepted* only when the named reviewer role records
  it in [Decisions](#decisions), with date, release and commit. No row is accepted yet.

## Reviewer roles

None of the independent roles is filled. Roles are never filled by inference: a person is named here only by their own record.

| Role | Certifies | Named |
| --- | --- | --- |
| Technical reviewer | The implementation matches the documented requirements and the reference results | Not named |
| Independent statistician | Methods, estimands, assumptions and numerical behaviour are appropriate for the study | Not named |
| Clinical reviewer | Phenotypes, mappings and outcome definitions are clinically appropriate | Not named |
| Release owner | All required evidence and approvals are complete for this release | Package maintainer |

The package maintainer gathers evidence and drafts specifications for every row; a row's **Reviewer** column names who must accept it.

## Status values and priority

Status: **Not started**, **Partly evidenced**, **Evidence exists, not reviewed**, **Evidence complete (awaiting review)**, **Accepted**.

Priority, from the assessment: **P0** = release-critical for the readmission study; **P1** = needed for broader statistical
confidence and package-level validation; **P2** = needed only if the package is used beyond the readmission study.

## Gate 1: Clinical definition validity

| ID | Requirement | Evidence in 0.51.0 | Status | Missing work | Reviewer | Priority | Live |
| --- | --- | --- | --- | --- | --- | --- | --- |
| G1-01 | Complete specification of the study phenotype and outcome (intent, concepts, temporal rules, exclusions, approval) | [`phenotypes/readmission_study_cohort.md`](phenotypes/readmission_study_cohort.md): definition sections filled from the code; clinical intent, failure modes, acceptance criteria and clinical owner open | Partly evidenced | Clinical owner fills sections 2, 5 and 7; approval on the [review record](CLINICAL_REVIEW_RECORD_TEMPLATE.md) | Clinical reviewer | P0 | LT-07 |
| G1-02 | Diabetes rule: ICD lists, drug-name list, HbA1c threshold and units **(0.51.0)** | CO-05 (HbA1c on the NGSP % scale; mmol/mol converted; other units unused; unitless read as % only up to 20; PCORnet `NI` / `UN` unit read as no unit, `OT` only up to 20, a defect found by C500 and fixed in 0.51.0); `diabetes_drug_rule = "names"` or `"atc_a10"`; listed condition concept ids | Evidence exists, not reviewed | Clinical review of the unitless rule, the `OT` unit rule (KNOWN_LIMITATIONS), the ten drug names against `atc_a10`, and the listed condition concepts (the project rule prefers vocabulary hierarchies); totals of reclassified people recorded with G2-09. **(2026-12-14 record)** On real data: no mmol/mol HbA1c rows; with the null-code fix the C372 cohort is unchanged (0 lost, 0 gained), so the unit rules move no study patient today ([C500 record](results/C500_EVIDENCE_RECONCILIATION.md)) | Clinical reviewer | P0 | LT-04a |
| G1-03 | Concept mapping specification per clinical domain | [`MAPPING_SPECIFICATION_TEMPLATE.md`](MAPPING_SPECIFICATION_TEMPLATE.md) only (checklist item D2) | Not started | `validation/mappings/` specifications, first for drug exposure, laboratory results and visits, then conditions, procedures, death | Clinical reviewer (maintainer drafts) | P0 | — |
| G1-04 | Laboratory unit and qualitative-result rules **(0.51.0)** | ET-11; ET-25 (`RESULT_QUAL` null code falls back to `RAW_RESULT`), ET-26 (null unit codes get no unit concept and are counted apart); reviewed tables `inst/extdata/lab_mappings/ucum_unit_variants.csv` and `result_qual_values.csv`; unmapped values counted by the ETL | Evidence exists, not reviewed | Clinical review of both tables; totals of unmapped units and results on real builds | Clinical reviewer | P0 | LT-01 |
| G1-05 | Cohort inclusion and exclusion rules approved (age, length of stay, wash-in, transfer 8717, death, "SH", one stay per patient, outcome window) | CO-03 (25 reviewer-readable cases, R and Python); phenotype spec section 3 | Evidence exists, not reviewed | Clinical approval of each rule, including the open questions in spec section 5 (discharge-day readmissions, transfers, and **(2026-12-14 record)** the partial-birth-date convention: CO-11 pins it and `scripts/validation/age_birth_date_boundary.sql` counts the stays at stake; count on the site databases not yet run) | Clinical reviewer | P0 | LT-07 |
| G1-06 | Readmission estimand stated and approved | CO-06: `readmission_estimand = "survivors"` (default, maintainer's decision 2026-12-13) or `"population"` (death as a competing event); KNOWN_LIMITATIONS | Evidence exists, not reviewed | Protocol states which estimand the study reports; statistician and clinical reviewer accept it | Independent statistician, Clinical reviewer | P0 | — |
| G1-07 | Canonical and portable cohort definitions not presented as equivalent | Maintainer's decision 2026-12-13: `define_study_cohort()` is canonical, the Circe/SQL files are approximations; CO-07 pins every membership and index-date difference (portable index = discharge date); the portable diabetes definition is unit-blind | Evidence exists, not reviewed | Membership difference of the two paths on the same real data, with its attribution; reviewer accepts the wording used wherever the portable files are offered. **(2026-12-14 record)** The LT-04(b) comparison is patient-level only and shows no outcome equivalence (documented; a stay-level comparison is proposed, not built); C502 not run ([C502 template](results/C502_RESULTS.md)) | Clinical reviewer | P0 | LT-04b |
| G1-08 | Specifications for every other shipped phenotype a study uses (Circe definitions, Charlson, Elixhauser) | Circe executed parity (CO-01); Charlson vs FeatureExtraction (CO-02); no specifications | Not started | A specification per phenotype, only for those a study uses | Clinical reviewer | P2 | LT-05 |
| G1-09 | Reference-standard validation (chart review: PPV, sensitivity) where feasible | None | Not started | Sampling plan, adjudicators and performance criteria agreed before results are seen (checklist section 5); results kept at the site | Clinical reviewer, Site | P1 | — |

## Gate 2: Data integrity

Per-domain reconciliation (G2-01) asks for these measures in every domain: source records, mapped, concept 0, excluded or
dropped, duplicates, invalid or missing dates, missing required fields.

| ID | Requirement | Evidence in 0.51.0 | Status | Missing work | Reviewer | Priority | Live |
| --- | --- | --- | --- | --- | --- | --- | --- |
| G2-01 | Source-to-target reconciliation by domain | ET-03 (`etl_reconciliation_report`: duplicates, missing ids, patients missing from DEMOGRAPHIC, undated rows; unexplained rows flagged); ET-04 (rebuild gives the same rows); date audits (ET-12) | Partly evidenced | Add the concept-0 count per domain to the report; run it on real extracts and record totals | Technical reviewer | P0 | LT-01 |
| G2-02 | Patients missing from DEMOGRAPHIC: who and what is lost | ET-05: rows dropped and counted per table (manifest `orphan_rows_dropped`) | Partly evidenced | Count distinct patients as well as rows; how many of them have a 9201/262 stay (could have qualified); totals on real extracts. The study's site databases come from a separate builder, where `etl_reconciliation_report` shows the same rows as `orphans` | Technical reviewer | P0 | LT-01 |
| G2-03 | Visits: encounter type, admission and discharge dates, transfers | CO-04 (`"inpatient"` = 9201 + 262; `visit_type_reconciliation()`); ET-12 (missing discharge dates counted) | Partly evidenced | **(2026-12-14 record)** C500 totals recorded: 438,160 stays before and after; the site databases hold no 262 visits (their builder codes them 9201), so the 262 share cannot be tested there ([C500 record](results/C500_EVIDENCE_RECONCILIATION.md)). Still open: a package-built real database for the 262 share; transfer handling written in the visit mapping specification | Technical reviewer, Clinical reviewer | P0 | LT-03 |
| G2-04 | Drug exposure: dates, days supply, eras **(0.51.0)** | ET-10 (inclusive ends, eras per ingredient, `gap_days`); ET-31 (0.51.0): a recorded supply outside 1–365 is read as missing and counted (`days_supply_implausible`); missing or non-numeric supply still becomes a 1-day exposure | Partly evidenced | Count the blank and non-numeric rows that take the 1-day fallback (only implausible recorded values are counted); a source-specific rationale; a sensitivity analysis of exposure classification under another rule. The study's medication features read start dates, so the fallback changes end dates and eras, not those features | Technical reviewer (count), Independent statistician (sensitivity) | P0 (count), P1 (sensitivity) | LT-08 |
| G2-05 | Measurement: values, UCUM units, qualitative results **(0.51.0)** | ET-11, ET-25, ET-26; unmapped values printed by the ETL, null unit codes counted as `unit_null_code`; stored rule `lab_unit_and_result_concepts` at 0.51.0, migratable | Partly evidenced | Totals of unmapped units and results on real builds; see G1-04 | Technical reviewer | P0 | LT-01 |
| G2-06 | Procedures, including CPT4 **(0.51.0)** | ET-21: unnamed CPT4 concepts load from `CONCEPT.csv` or a separate `CONCEPT_CPT4.csv`, with or without keys (the keys-off load failure found after 0.50.0 is fixed); ET-27: PCORnet `PX_TYPE = CH` maps to CPT4 or HCPCS (it mapped to no vocabulary before) | Partly evidenced | Confirm on a real Athena download and on the central vocabulary the sites use how many CPT4 concepts are present; a written determination that the readmission cohort and its features do not read `procedure_occurrence` (spec section 4 lists no procedure table). `CH` concepts need a rebuild (no migration step) | Technical reviewer | P1 | — |
| G2-07 | Death: date, source precedence, use in follow-up **(0.51.0)** | Death loader date audit; ET-32: deaths with a blank, null-code or unreadable date are left out undated, counted apart and warned; death or "Patient died" (4216643) on or before discharge excludes the stay (CO-03); estimand rows above | Partly evidenced | Write the death source precedence (death table, discharge disposition) in a death mapping specification and test it | Technical reviewer, Clinical reviewer | P0 | — |
| G2-08 | Observation periods: defensible start and end, follow-up coverage | ET-13 (observation, device and death extend periods; `event_domains = "legacy"` keeps the old rule); `data_cutoff`, end-date cap | Partly evidenced | Checklist item D5: before/after follow-up distributions (median, quartiles) and eligibility changes on a test database, then totals on a package-built real database; a source-specific definition. The study's site databases come from a separate builder, so this change does not reach C500 | Technical reviewer, Independent statistician | P0 | — |
| G2-09 | Cohort before/after reconciliation for every definition change (checklist rule 4), no unexplained count change **(0.51.0)** | C500 ran on real data and found the HbA1c null-unit defect (fixed, CO-05), so it is not a baseline; a read-only totals check sized the null-code rules (ET-30..ET-33). C510 prompt: C372 vs 0.51.0 (same cohort rows expected; only `sex_unknown` and `principal_dx_missing` added; models refit). Nothing recorded in the repository yet | Evidence exists, not reviewed **(2026-12-14 record)** | Recorded as drafts, totals only: [C500 reconciliation](results/C500_EVIDENCE_RECONCILIATION.md) (incl. pooled null-code totals), [C510 comparison](results/C510_COMPARISON.md) (cohort N 225,506 identical, readmission 10.3%, every difference attributed to the two indicators, 0 unexplained), LT-11 entries LF-01 to LF-03. Still open: the technical reviewer's review; the principal-diagnosis flag fix (PR 205) and a rerun recording its rate and a 52/52 gate before any manuscript number is replaced (condition C-2) | Technical reviewer | P0 | LT-03, LT-04a, LT-11 |
| G2-10 | Duplicates, keys and data quality | ET-02 (keys, concept-level DQD checks), ET-09 (order-independent de-duplication), DQD official workflow | Evidence exists, not reviewed | DQD on each site database, failures classed as data or check problems | Technical reviewer, Site | P1 | LT-06 |
| G2-11 | Site-specific data-quality evidence | Kept at the site by rule | Not started | Each site's reconciliation and DQD results kept at the site; the repository records only totals and yes/no answers | Site | P1 | LT-01, LT-06 |

## Gate 3: Statistical implementation

| ID | Requirement | Evidence in 0.51.0 | Status | Missing work | Reviewer | Priority | Live |
| --- | --- | --- | --- | --- | --- | --- | --- |
| G3-01 | Kaplan-Meier against `survival::survfit`: ties, time zero, censoring, `alpha` | SV-01..04 | Evidence exists, not reviewed | Reference test for median survival and single-event data | Independent statistician | P1 | — |
| G3-02 | Aalen-Johansen CIF: independent comparison, monotone, sums to 1 − KM, SEs | CR-01..03, CR-05 | Evidence exists, not reviewed | Statistician's review | Independent statistician | P1 | — |
| G3-03 | Fine-Gray against `cmprsk::crr`: coefficient and SE; input checks | CR-04, CR-06; one binary or numeric covariate only, covariate-independent censoring (KNOWN_LIMITATIONS) | Evidence exists, not reviewed | Statistician confirms the study analysis fits these limits | Independent statistician | P1 | — |
| G3-04 | Propensity scores against `glm` and `WeightIt`; weights, ESS, truncation, input checks | PS-01..03, PS-05; main-effects logistic model, median imputation with a warning | Evidence exists, not reviewed | Simulation under poor overlap, extreme scores and missing covariates; analyst's assessment of the model for the study | Independent statistician | P1 | — |
| G3-05 | SMD against `cobalt`, zero variance and separated covariates | PS-04 (zero pooled SD falls back to the whole-sample SD as `col_w_smd` does) | Evidence exists, not reviewed | Statistician accepts that binary columns are standardised as continuous (cobalt's default is the raw difference) | Independent statistician | P1 | — |
| G3-06 | Matching against `MatchIt`: calipers, ratio, replacement, unmatched treated | MT-01..03 | Evidence exists, not reviewed | Statistician's review | Independent statistician | P1 | — |
| G3-07 | Calibration and decision curves | CA-01 (R `glm`), CA-02 (hand-calculated net benefit) | Evidence exists, not reviewed | Statistician's review | Independent statistician | P1 | — |
| G3-08 | AUROC and AUPRC, tied scores, weights | PM-01..03 (scikit-learn, repeated rows) | Evidence exists, not reviewed | Statistician's review | Independent statistician | P1 | — |
| G3-09 | Simulation across relevant conditions: bias, empirical SE, coverage, convergence, failure rate | SIM-01: one data-generating process, 1,000 replicates of n = 200 (coverage KM 95.7%, CIF 96.1%, Fine-Gray null 96.1%, effect 95.5%) | Partly evidenced | Small samples, sparse outcomes, high censoring, unequal groups, several competing-event frequencies, informative censoring (to show the failure), missing covariates, non-proportional effects; propensity scenarios (G3-04); bootstrap interval coverage | Independent statistician | P1 | — |
| G3-10 | Estimand, assumptions, inputs, failure conditions and interpretation written for every statistical function | KNOWN_LIMITATIONS covers survival, Fine-Gray, propensity, SMD, matching, bootstrap, pooled AUPRC; not every function has a written definition (checklist gate 3) | Partly evidenced | One method sheet per function used in the study | Independent statistician | P1 | — |
| G3-11 | Python/R equivalence and tolerances set in advance | Cross-language tests (ET-01); tolerances live in each test (for example 1e-6 against `survfit`) | Partly evidenced | One table of tolerances by quantity, written before comparisons are run; parity never counted as independent verification | Technical reviewer | P1 | — |
| G3-12 | Deterministic results under fixed seeds | Seeded draws (`stable_random` is the same on every engine); DuckDB multithreaded sums can differ in the last digits between runs | Partly evidenced | State the tolerance for exact-reproduction checks, or run them single-threaded | Technical reviewer | P1 | — |
| G3-13 | A regression test for every defect found | Register rows of type Regression; mutation testing (MU-01: survival 71%, propensity 64% of sampled mutants killed) | Partly evidenced | Close the listed surviving mutants in survival and propensity | Technical reviewer | P1 | LT-11 |
| G3-14 | Drug-era `gap_days` = uncovered calendar days (11 in the Jan 1-20 / Feb 1-Mar 2 example) vs the OHDSI era scripts' 12: endorsed or changed | ET-10; [`KNOWN_LIMITATIONS.md`](KNOWN_LIMITATIONS.md) | Evidence exists, not reviewed | The statistician endorses the convention or asks for the OHDSI one; LT-08 compares eras with OHDSI-tool output on the same exposures | Independent statistician | P1 | LT-08 |

## Gate 4: Independent approval

| ID | Requirement | Evidence in 0.51.0 | Status | Missing work | Reviewer | Priority |
| --- | --- | --- | --- | --- | --- | --- |
| G4-01 | Named independent statistician | None | Not started | Release owner appoints one; the person records their own name | Release owner | P0 |
| G4-02 | Named clinical reviewer | None | Not started | Release owner appoints one; the person records their own name | Release owner | P0 |
| G4-03 | Signed decisions carrying release and commit | [`CLINICAL_REVIEW_RECORD_TEMPLATE.md`](CLINICAL_REVIEW_RECORD_TEMPLATE.md); no statistical review record template | Not started | A statistical review record template; signed records in [Decisions](#decisions) | Independent statistician, Clinical reviewer | P0 |
| G4-04 | Limitations and deviations formally accepted | [`KNOWN_LIMITATIONS.md`](KNOWN_LIMITATIONS.md) published | Partly evidenced | Each limitation that touches the study accepted or resolved by the matching reviewer | Independent statistician, Clinical reviewer | P1 |
| G4-05 | Versioned validation dossier | None (checklist item D6) | Not started | One dossier per release: this matrix, register, limitations, reconciliations, mapping decisions, approvals | Release owner | P1 |

## Operational and federation scope (outside the four gates)

Rows the four gates do not cover but a site deployment needs (review item 45). They follow the same status values; the release
owner accepts them.

| ID | Requirement | Evidence in 0.51.0 | Status | Missing work | Reviewer | Priority | Live |
| --- | --- | --- | --- | --- | --- | --- | --- |
| OP-01 | Federation **(0.51.0)**: every site's manifest carries versions, vocabulary release and options; pooling stops on a difference or an unrecorded value | FD-01, FD-02, FD-03 (synthetic, R and Python) | Evidence exists, not reviewed | First real multi-site manifests checked with `check_pooling_compatibility()`; live-testing results carry provenance and refuse mixed pooling (FD-04, in 0.51.0) | Technical reviewer | P1 | LT-02 |
| OP-02 | Performance and operations at site scale: build time, memory, file size, vocabulary attach, container | `scripts/benchmark_features.py` (synthetic); full re-extraction about 2 h 42 min on one machine (C372) | Partly evidenced | Per-site runtime and size recorded as totals or ranges; operational issues written down with a fix or a workaround | Technical reviewer | P2 | LT-09 |
| OP-03 | OMCP query tool and privacy on real data: suppression, residuals R1-R10, access (stdio, loopback, token) **(0.51.0)** | [`OMCP_THREAT_MODEL.md`](OMCP_THREAT_MODEL.md), PR-01..PR-06; first-party `omop_etl.omcp_server` (stdio default, loopback unless `allow_remote=True`, token of at least 32 characters, experimental): condition C-3 closed | Evidence exists, not reviewed | A site's stratified queries reviewed for suppression; residual risks accepted by the site's privacy office | Technical reviewer, site privacy office | P1 | LT-10 |
| OP-04 | Existing databases: what a site whose database was built by an earlier release must do (rebuild, migrate, or keep), and a builder-version stamp so a stale database is noticed **(0.51.0)** | `omop_duck_db_build` stamp written by every package build, `check_database_build()`, one warning per database, `migrate_database()` (dry run by default, one transaction, refuses other builders) and a sister-site guide section (ET-23, ET-24); stored rules `lab_unit_and_result_concepts` and `dispensing_end_date` at 0.51.0. Site databases built outside the package are unstamped | Evidence exists, not reviewed | A site run of the migration on a real database built by an earlier package release; the migration limit for qualitative results (a fresh build is exact) accepted or the site rebuilds. **(2026-12-14 record)** The sister-site guide now has a "What `migrate_database()` does not change" table (rebuild-only items, CPT4 vocabulary reload, other builders) and says that `"current"` covers stored rules only | Technical reviewer | P0 for site operators | — |

## What the four gates need, in order

1. **P0, maintainer evidence:** G2-09 (C510 vs C372 totals recorded as a draft; rerun after PR 205 pending), C502 run (LT-01, LT-04(b), LT-06, and the CO-11 age count), G2-01/G2-02/G2-04 count columns (concept 0, distinct orphan
   patients, blank-supply 1-day fallback rows), G2-07 and G2-08 (death precedence, observation-period before/after), G1-03 mapping
   specifications for drug, lab, visit and death.
2. **P0, reviewers:** G4-01 and G4-02 (reviewers named), then G1-01, G1-02, G1-04..07 (clinical) and G1-06 (estimand).
3. **P1:** G3-09 and G3-04 simulations, G3-10 method sheets, G3-11 tolerance table, G4-03..05 records and dossier.

## Decisions

Accepted rows, each with reviewer role, the person's own name, date, release and commit. None recorded.
