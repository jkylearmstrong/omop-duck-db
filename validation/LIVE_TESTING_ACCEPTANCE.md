# Live-testing acceptance list

**Status: Proposed.** Nothing here says the package is validated. This is the to-do list for external acceptance on real data: each
item is a prediction about what live testing of 0.50.0 will find, written down before the results were seen, with the evidence that
would close it, who would gather that evidence, and the outcome that would most change the assessment ("surprise").

The predictions come from an external reviewer's pre-registered expectations for 0.50.0 live testing (recorded 2026-12-13, before
live testing concluded). Earlier reviews of 0.49.0 and 0.50.0 used synthetic or demo data only; these items are what synthetic data
could not settle. Each item is scored against the recorded live results afterwards, including where the prediction was wrong.

Rules, as in the [checklist](STATISTICAL_CLINICAL_VALIDATION_CHECKLIST.md#how-this-is-maintained):

- Counts from site data stay at the site. Only totals across sites, yes/no answers, or synthetic numbers go into this repository.
  No site names, site letters or per-site counts here.
- An item closes only on recorded evidence from a live run, never on a fixture or a demo database. A sign-off is recorded only by
  the person who gives it.
- A surprise is not a failure of the item. It is recorded with what it suggests, and may open a new item.

## Coverage by the C500 run

C500 is the 0.50.0 start-to-finish rerun of the study on real data, compared with the paper of record (C372). It answers parts of
items LT-03, LT-04 and LT-11 only; it does not cover LT-01 (see the first limit). Two limits apply to what it can show:

- The study's site databases are built by a separate builder, not by the package's PCORnet ETL, so the package's drop-and-count
  paths (LT-01) do not run in C500.
- C500 compares one cohort path (`define_study_cohort`) with itself across versions; it does not run the Circe/SQL definitions
  (LT-04) or DQD (LT-06) on the site databases.

Those three gaps are scheduled for run C502 (next section).

## Scheduled: run C502, after C500 and C501

C502 covers the three items C500 cannot: LT-01, LT-04(b) and LT-06. It runs on the same site databases once the C500 and C501
runs have finished, read-only, with a stated runtime and stop limit. Each script writes its per-site result to the site's private
folder and has a `--pool` mode that prints only what this file allows: totals across sites, yes/no answers and the number of
sites, never which site.

| Item | Script | What it adds | Limit |
| --- | --- | --- | --- |
| LT-01 | `scripts/validation/site_etl_audit.py` | The package ETL's drop-and-count rules applied read-only to each site's raw extract and existing database: rows of patients missing from DEMOGRAPHIC (per source file, and orphan rows in the database), inpatient stays with no discharge date, enrolment rows left out or clipped (ET-05, ET-12, ET-03) | Equivalent counts, not a package ETL build: the item's evidence asks for the package ETL run, so C502 can confirm or contradict the prediction but a site build is still needed to close it |
| LT-04(b) | `scripts/validation/cohort_path_comparison.py` | `define_study_cohort` (the run's cohort settings) against `target_cohort.sql`, `target_cohort.circe.json` and `diabetes_phenotype.circe.json` on the same databases; patient-level differences attributed rule by rule, with the HbA1c raw-value part (F4) separated (CO-05, CO-07) | Sequential attribution in a fixed order; the residual is reported, not explained away. Patient membership only: the same patients can have different index stays, index dates and outcomes on the two paths, so agreement here is not outcome equivalence (a stay-level comparison is proposed, not built, in the script's docstring) |
| LT-06 | `scripts/validation/site_dqd.py` | `run_dqd_full` (hand-written checks, the DQD 2.9.1 catalog and its 472 concept-level checks) on each database with the central vocabulary attached; failing check names with their number of sites (ET-02) | The package's DQD catalog, not the official R DataQualityDashboard (parity of the two is CI's `dqd-official` job); classes start as "undecided" |

The scripts are tested on synthetic data in `tests/test_live_testing_scripts.py` (register CO-08, CO-10, ET-15, ET-16, ET-22, FD-04).

Each per-site result records how it was made: the run label (`--label`), an anonymous site label (`--site "Site A"`; a real name is refused), the time, the package, git, DuckDB and vocabulary versions, the database fingerprint, the parameters and their hash, and the input files. `--pool` refuses results of another kind or version, a site label or database seen twice, and different run labels, versions or parameters; `--allow-mixed` pools anyway and prints each problem above the table. Conditions that could hide a result are reported, not dropped: `define_study_cohort` warnings and unexposed tables (LT-04(b)), expected source tables missing or without PATID (LT-01), and a DQD headline that says "clean at every site" only when the vocabulary was attached, the concept-level checks ran and every table was exposed at every site (LT-06).

## Items

Who: **Maintainer** = package maintainer; **Site** = a site running its own build; **Statistician** and **Clinical reviewer** =
independent reviewers, not yet named.

| ID | Expectation | Surprise | Evidence that closes it | Who | C500 | Status |
| --- | --- | --- | --- | --- | --- | --- |
| LT-01 | ETL drop-and-count paths fire on real PCORnet extracts at every site: rows of patients missing from DEMOGRAPHIC, enrolment rows clipped or dropped, inpatient stays without a discharge date (ET-05, ET-12, ET-03). Counts small but nonzero, and different by site. | A site with every count zero (the audit may not see what it should), or counts large enough to change cohort sizes materially. | The package PCORnet ETL run on each site's real extract; the reconciliation report (`scripts/validation/etl_reconciliation.py`) kept at the site; in the repository, per count: zero at all sites yes/no, nonzero at all sites yes/no, largest share of its table across sites (1-decimal %). | Site, Maintainer | Not covered: site databases use a separate builder. Scheduled in C502 (equivalent read-only audit) | Proposed |
| LT-02 | Vocabulary stamping is the main federation friction: at least one site's first manifest carries an unrecorded or "Unknown" vocabulary version, or options that differ from the others, and `check_pooling_compatibility()` stops the pooling. | All sites pool cleanly on the first try. | A federated run with every sister site sending a bundle built by the package; the first pooling attempt's outcome recorded (stopped yes/no, with the field that differed); the round-trip to fix it described without naming sites. | Maintainer, each Site | Not covered: C500 is one maintainer's run, not a federated exchange | Proposed |
| LT-03 | Including concept 262 (emergency room and inpatient visit) raises inpatient cohort sizes at every site; the C372 reconciliation is nonzero. | A site where 262 stays are absent or negligible (encounter-type coding differs from the PCORnet convention there). | `scripts/validation/visit_type_reconciliation.py` on each site database (output private), totals old rule to new rule in the repository, and whether any site's 262 share is under 1% (yes/no) (CO-04). | Maintainer | Covered (step 1b, totals only) | Proposed |
| LT-04 | HbA1c: some patients' diabetes evidence is HbA1c alone in mmol/mol, other units or unitless values over 20, so C500 differs from C372 by a small nonzero number; and the Circe/SQL definitions (raw value >= 6.5) classify mmol/mol patients differently from `define_study_cohort`, so the two paths give different counts on the same site data. | Zero reclassified patients across all sites (would retire the HbA1c unit item cheaply). | (a) C500 step 1a and 3e totals of reclassified people (old only, new only, both). (b) Still open: the canonical cohort and the Circe/SQL portable diabetes definitions run on the same site databases, with the membership difference total and its attribution (CO-05, CO-07). | Maintainer, then Clinical reviewer for the unit rules | (a) covered; (b) scheduled in C502 | Proposed |
| LT-05 | Charlson from the vocabulary hierarchy agrees highly with the Quan ICD lists overall; disagreement concentrated in metastatic cancer (vocabulary descendants vs ICD list) and in any category whose hierarchy definition is broader. | Disagreement in a category nobody flagged. | Both Charlson definitions run on the same real site data, a per-category agreement table (kappa or percent agreement, totals across sites, small cells suppressed) and the codes behind the largest disagreements (CO-02 extended from FeatureExtraction parity to real data). | Maintainer, then Clinical reviewer | Not covered | Proposed |
| LT-06 | DQD on real data fails checks that synthetic data passed, plausibility and completeness especially, and the concept-level checks (`plausibleGender`, `plausibleUnitConceptIds`) fire on real unit and gender coding. Each failure is classed as a data problem or a check problem. | A clean DQD run at any site. | DQD (official workflow plus the concept-level checks) run on each site database; failing checks listed by check name with the class (data problem, check problem, undecided) and their count of sites, not which sites (ET-02). | Site, Maintainer | Not covered: C500 does not run DQD. Scheduled in C502 | Proposed |
| LT-07 | Circe executed parity (896 of 896 on sampled real-OMOP people) holds for cohort generation; live testing adds clinical validity, where at least one definition looks wrong to a clinician even though it runs exactly as written. | No clinical questions raised at all. | A named clinical reviewer reviews the shipped phenotypes used in live testing (starting with `phenotypes/readmission_study_cohort.md`) on the [review record template](CLINICAL_REVIEW_RECORD_TEMPLATE.md); questions raised and their resolution recorded (Milestone 4). | Clinical reviewer (to be named) | Not covered | Proposed |
| LT-08 | `gap_days` = 11 here vs 12 from the OHDSI era scripts: drug eras compared against OHDSI-tool output on the same exposures differ slightly and systematically, one day per gap ([KNOWN_LIMITATIONS](KNOWN_LIMITATIONS.md)). Nothing breaks; comparability is the cost. | Exact agreement (would mean the comparison was not actually run). | `build_drug_era` and the OHDSI era script run on the same real exposures; totals of eras compared, eras identical, eras whose `gap_days` differ by exactly one day per gap, any other difference (must be zero or explained) (ET-10). | Maintainer | Not covered | Proposed |
| LT-09 | ETL runtime and DuckDB file size at site scale are workable but noticeable: the largest site notices build time and memory, and at least one operational rough edge (vocabulary attach, container resources, r-universe install lag) costs someone an afternoon. | Every site builds with no operational friction at all. | Each site's build recorded: wall time, peak memory, database file size (ranges across sites, not per site), and an issue or note for each operational problem met and its fix. | Site, Maintainer | Not covered: C500 times the study run, not a package ETL build | Proposed |
| LT-10 | OMCP and `read_only_query` on real data: small-count suppression fires routinely on stratified queries; the documented residuals (differencing, `AVG(CASE ...)` shares) stay theoretical unless someone looks for them ([threat model](OMCP_THREAT_MODEL.md)). | A disclosure-relevant result produced by an ordinary query. | A log of real exploratory sessions at a site (queries kept at the site): share of queries with suppressed cells; any result judged disclosure-relevant, with the query pattern added as an adversarial test (PR-01..03). | Site, Maintainer | Not covered | Proposed |
| LT-11 | Live testing finds at least one defect class that synthetic data structurally could not reveal (real coding variation, missingness patterns, scale). Finding one is the testing working. | Live testing finds nothing new. Then the first question is whether 0.50.0 is unusually ready for 1.0.0 or the testing did not reach the corners. | Each live-found defect recorded as an issue tagged as live-found, with a fix and a regression test in [`TEST_REGISTER.md`](TEST_REGISTER.md); if none is found, a written account of which items above were actually run. | Maintainer, then Statistician | Partly: C500 step 3e reports any unexplained difference | Proposed |

## Record templates and the defect log

Items without a script of their own (LT-02, LT-05, LT-07, LT-08, LT-09, LT-10) have a blank record template in
[`live_testing/`](live_testing/README.md), which also says how each item's evidence is made. Every defect found while running any
item goes into the [LT-11 defect log](live_testing/LT-11_defect_log.md) the day it is found. Owner of the log: Kyle (to confirm);
its deadline is set by the owner, proposed as before the first item is scored.

## Scoring

After live testing, each item gets a result line below: date, run label, outcome (as predicted, surprise, not run), the evidence
location, and whether it closes. Fixes landed during or after live testing are re-verified by running code before an item closes.

Recorded 2026-12-14 from the maintainer's runs on the study's site databases (totals only; per-site outputs stay private). The
evidence files are in [`results/`](results/). No item closes yet: each one still needs its reviewer.

| Item | Date | Run | Outcome | Evidence | Closes? |
| --- | --- | --- | --- | --- | --- |
| LT-01 | — | C502 | Not run | [`results/C502_RESULTS.md`](results/C502_RESULTS.md) (template) | No |
| LT-03 | 2026-12-13 | C500 | Surprise: the site databases hold no 262 visits (their builder codes those stays as 9201), so the new rule changed no cohort size; 438,160 eligible stays before and after | [`results/C500_EVIDENCE_RECONCILIATION.md`](results/C500_EVIDENCE_RECONCILIATION.md) | No: the item's evidence asks for the 262 share per site (yes/no), which needs a package-built database |
| LT-04(a) | 2026-12-13 / 2026-12-14 | C500, cohort recheck | Surprise: fewer than 11 patients moved in C500, but the cause was a defect (PCORnet null codes as HbA1c unit text, LF-01), not mmol/mol results; the site databases hold no mmol/mol HbA1c rows. With the fix, 0 patients lost and 0 gained against C372 | [`results/C500_EVIDENCE_RECONCILIATION.md`](results/C500_EVIDENCE_RECONCILIATION.md) | No: clinical review of the unit rules (G1-02) |
| LT-04(b) | — | C502 | Not run | [`results/C502_RESULTS.md`](results/C502_RESULTS.md) (template) | No |
| LT-06 | — | C502 | Not run | [`results/C502_RESULTS.md`](results/C502_RESULTS.md) (template) | No |
| LT-11 | 2026-12-13 / 2026-12-14 | C500, C510 | As predicted: live runs found defects synthetic data could not show ([LT-11 log](live_testing/LT-11_defect_log.md), LF-01 to LF-03) | LT-11 log | No: LF-02 and LF-03 fixes are in review (PR 205) |

LT-02, LT-05, LT-07, LT-08, LT-09 and LT-10: not run.
