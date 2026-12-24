# Manuscript template v0.53.0

v0.53.0 is v0.51.0 with the study's rules read from the run (Kyle, 2026-12-24). Codes, age, day counts, drug names, the HbA1c limit and the
kinds of follow-up evidence come from `rules` (`omop_etl.manuscript_rules`): `methods_rules` in `<prefix>_run.json`, or, for a run before 0.53.0, its
cohort parameters read with the rules of its package version. `tests/test_manuscript_rules.py` compares the sentences with the defaults of the code.
No model, table or number changes. **Wording for Kyle and Dr. Rubin to accept or edit.**

The last column says what a re-render of the paper of record (C372, 0.37.2) would read.

| Where | v0.51.0 | v0.53.0 | C372 |
|---|---|---|---|
| 2.1 Verified follow-up | An observation period that continues to day 30 and a recorded death counted as evidence | Neither does: a later visit, measurement, condition record or drug exposure; a stay followed by death without a readmission or later record was excluded | **Same correction.** The rule never counted either for this outcome, so the published sentence was wrong; the cohort was not |
| 2.1 Diabetes, diagnosis | ICD-9 249/250 or ICD-10 E08–E13 | Those, or a condition below "Diabetes mellitus" or "Complication due to diabetes mellitus" in the vocabulary, except diabetes coded in pregnancy | Those, or a condition on the package's fixed list of concepts (the rule until 0.52.0); the list was not mentioned before |
| 2.1 Diabetes, medication | "an antidiabetic medication" | The ten names looked for in the source text, and which records count | Same clarification |
| 2.1 Diabetes, HbA1c | ≥ 6.5% | Adds how units are handled | ≥ 6.5% (units were not read before 0.50.0) |
| 2.1 Diabetes, date | On or before the index date | On or before the admission date | Same clarification |
| 2.1, 2.1.1 Metformin-only exclusion | Did not say that a patient with a diabetes diagnosis is kept | Says so, and that a high HbA1c does not keep the patient | Same clarification |
| 2.1 Wash-in | "365 days of observation" | Says what shows it (an observation period, or an earlier visit); the data cutoff of observation periods is stated here, the one rule that reads them | Same clarification |
| 2.2 Unit conversion | Every laboratory recorded in SI units | Names the laboratories that are converted | Same correction |
| 4.2 Limitations | "no further encounter of any kind" | Refers to the evidence of Section 2.1 | Same correction |
| 6 | Not stated | The rules version, and that arguments not shown have the package's defaults | Not printed (not recorded) |

# Manuscript template v0.51.0

v0.51.0 is v0.37.1 with Methods text for the two indicators that 0.51.0 adds to the shallow-models paper profile (PRs 200, 201;
Kyle, 2026-12-14). **Draft wording for Kyle and Dr. Rubin**: the text changes are theirs to accept or edit. Each sentence prints only
when the run's Table 1 or odds-ratio table has the indicator's row, so a run made with the earlier rules (C372, or
`unknown_sex = "male"` / `missing_principal_dx = "count_all"`) renders exactly as v0.37.1 did. No number in the text changes.

| Where | Added (only for a run that has the row) | Why |
|---|---|---|
| Section 2.2, Demographic Features | How sex is read; PCORnet `A` / `OT` / `UN` / `NI` / blank is a separate "Sex: Unknown" category, nobody excluded; its own model indicator; in the odds-ratio table male and unknown are each compared with female | Before 0.51.0 these patients were counted as male (`female = 0`); the table row needs a Methods line |
| Section 2.2, Laboratory Measures (eGFR sentence) | eGFR left missing when sex is unknown | CKD-EPI 2021 needs sex; 0.51.0 no longer computes it as male |
| Section 2.2, Historical Healthcare Utilization | A stay with no diagnosis marked principal (`PDX` `NI` / `UN` / `OT` / blank) counts all its codes as secondary and is flagged "No Principal Diagnosis Recorded"; such stays are kept | The secondary-diagnosis count is otherwise one higher for these stays with no way to tell them apart |

`manuscript_context()` sets `indicators.sex_unknown` and `indicators.principal_dx_missing` from the Table 1 / odds-ratio rows.

# Manuscript template v0.37.1

v0.37.1 is v0.37.0 with one wording fix from Kyle's review of C370 (2026-12-01). No model, table or number changes; a C370 run is
re-rendered with `scripts/upgrade_manuscript_workbook.py`.

| Was (C370) | Now | Why |
|---|---|---|
| Section 3.1: "Each value describes the index admission: blood pressure, BMI are the mean ..." when laboratory values are the last value | "blood pressure and BMI are the mean ..." (a mean-lab run still reads "blood pressure, BMI and laboratory values are the mean ...") | The `and` sat inside the mean-lab branch, so the last-value text lost it (Kyle's review, item 1) |

## Template v0.37.0

v0.37.0 is v0.36.1 for the final model run (C370): Dr. Rubin's settled laboratory decisions and Kyle's model-matrix items 16 and 17.
The text follows the run's decisions, so a run with the earlier decisions still renders as v0.36.1 described it.

| Was (C22 / C361) | Now | Why |
|---|---|---|
| Laboratory values were the index-stay mean (Section 2.2 "Laboratory Measures (Index Stay Mean)", Abstract, 2.1, Table 1 text) | The last available plausible value in the index stay, in Table 1, Table 4 and every model; the mean is not used | Dr. Rubin, Nov 4 / Nov 11 (decision `last_lab_values="only"`) |
| eGFR from the stay's mean creatinine | From the last creatinine | Follows the laboratory value used |
| Troponin I, lactate, pCO2 and pO2 in Table 1, Table 4 and the models | Left out (the lab list is read from the tables, so the text follows) | Dr. Rubin, Aug 19 / Sep 2 / Oct 14 (decision `acute_labs="drop"`) |
| Section 2.2 explained that "prior readmissions in past 12 months" is the same count as prior inpatient stays | The sentence is printed only for a run whose models saw both counts | Kyle's item 16: the models now see one |
| Raw race, ethnicity, visit and discharge concept ids entered the models as numbers | Race, Hispanic ethnicity and ED admission indicators; the discharge concept id is left out (the disposition indicators carry it) | Kyle's item 17 (no text change; Figure 2 labels follow) |

## Template v0.36.1

v0.36.1 is v0.36.0 with the review of run C22 before Dr. Rubin's review (2026-12-01): Kyle's 18-item list (items 16 to 18, the
model-matrix changes, are left for a later run) and ten further findings. None of it changes a model; a C22 workbook is brought to
this layout with `omop_etl.manuscript_tables.upgrade_manuscript_workbook` (`scripts/upgrade_manuscript_workbook.py`) and re-rendered.

| Was (C22) | Now | Why |
|---|---|---|
| Workbook sheets numbered as delivered on 2026-11-11 (Table 3 tuning, Table 5 LOSO, S3 CONSORT) | Sheets carry the printed numbers; the two sheets the PDF does not print are "Ref - ..." | Kyle: the workbook and PDF numbering differed. Readers map either layout back (`read_internal_sheets`). |
| Table 2 and Table S4 disagreed (RF F1 0.30 vs 0.31, LR sensitivity 0.62 vs 0.63) | Table 2 is rounded once, half up, from the raw estimates; a release check compares them | Double rounding (raw to 3 decimals, then Python's half-even). |
| Abstract ranked risk factors on 2-decimal betas and dropped a tie | Ties at the printed beta are named ("the last two with equal standardized beta") | Anion gap and BUN both 0.13. |
| Table 4 note's protective list was filtered on the rounded upper limit | Every OR < 1 with p < 0.05, missing-value indicators left out | It omitted HbA1c, pO2, overweight, AIDS and RA. |
| "Antihypertensives", "Lipid Modifying Agents (Statins)" | "Other Antihypertensives (ATC C02)", "Lipid Modifying Agents (ATC C10)" | The concept sets are ATC C02 only and all of C10. |
| Section 2.2 listed age and BMI categories only | Continuous age and BMI in the models, categories in Tables 1 and 4; full utilization list | SHAP's top predictors were not described. |
| "Patient-grouped" 5-fold CV | StratifiedKFold (one stay per patient); grouped folds only for the all-stays analysis | What the code runs. |
| SHAP described as the benchmark model | XGBoost fixed baseline refit on the last fold's balanced training part | What `explain_models` fits. |
| Tuning not disclosed as non-nested | Disclosed in 2.4 and 4.2, with the AUC spread across the grid | Selection and evaluation use the same folds. |
| "(benchmark)" in Table S4 meant the fixed configuration | "(fixed baseline)" | "Primary Benchmark" is the F1-tuned Table 2. |
| Section 3.2 "Calibration" title, "Simpson's Paradox" label, "100% fidelity", "robust", "representative", "prospectively aligned" | Removed or reworded | Overclaims. |
| Section 6 said the data "contain protected health information" while the IRB statement says de-identified | Neutral data-availability text (`data_availability_statement` parameter overrides it) | The two sentences contradicted each other; the IRB wording is the study team's call. |
| Criteria list order differed from Figure 1; censored labs not described | Twelve steps in Figure 1's order; follow-up evidence and the observation-period cap stated; censored results enter at their limit | Kyle's list. |
| Yuan et al. for logistic regression; no PCORnet, OMOP, Elixhauser, van Walraven, LACE, HOSPITAL, CKD-EPI, SDI, RUCA citations | Hosmer et al. 2013 and those primary references | Citations for every named method. |
| statsmodels cited | Not cited | It is not used. |
| Software section cited the version that rendered | A re-render from saved results says which version ran and which rendered | C361 re-renders C22 (0.35.3) with 0.36.1. |
| Table 2 caption "5-Fold Grouped CV" | "5-Fold Stratified CV" | As above. |
| Section 6 printed run_study(observation_period_cap=...) as prose, with curly quotes | Set as code | Kyle's PR 114 review. |
| Section 1 named Study_Manuscript_Tables.xlsx when the file is delivered under another name | `render_manuscript_document(workbook_name=)` / `upgrade_manuscript_workbook.py --suffix` | Kyle's PR 114 review. |
| Tuning comparison said "Fixed (benchmark)", "Fixed Benchmark vs." | "Fixed baseline", "Fixed Baseline vs." | As Table S4. |
| Figure 1: "Excluded: did not meet No in-hospital death ..." | "Excluded: in-hospital death ..." for steps named as a negation | Double negatives (next run; C361 keeps the C22 figure). |
| Table S2 had five of Table 1's six Missing / Unknown rows | Tobacco Missing / Unknown added | Release check "every Table 1 Missing / Unknown row in Table S2". |

New release checks: supplementary tables cited, no de-identified vs PHI clash, Table 4 asterisk footnote, Table 2 matches Table S4,
every Table 1 Missing / Unknown row in Table S2, workbook sheet numbers match the PDF.

## v0.35.2

v0.35.2 is v0.35.1 with the polish from the PR 108 and C20r audits (2026-11-25): `layout.json` keeps the stay-type, completeness and tuning-grid tables on one page (C20r: Table S4's last row ran alone onto page 18), a table that may break across pages keeps its caption with its first rows (set in `render_manuscript_body`; C20r: the Table 1 caption sat alone at the foot of page 5), and the bootstrap count prints with a thousands separator ("1,000 bootstrap replicates"). The Section 2.3 increment examples name a counted unit once ("10 prior outpatient visits", not "10 visits of prior outpatient visits"); that wording is built in `manuscript_text.py`.

## v0.35.1

v0.35.1 is v0.35.0 with Kyle's review of run C20 (2026-11-25): a range whose ends round to one value reads "was 0.73 in every draw (0.732 to 0.735)" instead of "ranged from 0.73."; Section 2.1 calls the cohort free of an external list of index stays only when no saved draw was reapplied, and Section 6 then prints the `pin_stays()` call; the Section 2.3 increment examples are read from Table 4; `layout.json` keeps the length-of-stay table on one page.

The prose follows the manuscript delivered on 2026-11-11, with every number replaced by a value read from the run
(`omop_etl.manuscript_text.manuscript_context`). Table and figure numbers come from `layout.json`, so a table that a run
does not produce is skipped and every later number and reference follows.

`scripts/check_manuscript_text.py` renders this template from a workbook and compares it, sentence by sentence, with a
delivered PDF. Rendered from the 2026-11-11 workbook, the sentences below are expected to differ from that PDF. Each is a
deliberate change, not a rendering error:

| Delivered text | This template | Why |
|---|---|---|
| Confidence intervals of the regression table are "Huber-White robust" | Wald intervals from the model-based standard errors | The package fits the table by Newton-Raphson and reports model-based standard errors; no robust variance is computed. |
| Methods 2.3 says L2 regularization stabilizes the odds-ratio estimates | The benchmark Logistic Regression is L2-regularized; the odds-ratio table is fit without a penalty | The delivered text said both. |
| Leave-one-site-out uses "the benchmark XGBoost (100 trees, learning rate 0.1, depth 6)" | The F1-tuned XGBoost configuration, read from Table 3 | The delivered Table 5 was computed with the F1-tuned configuration. |
| Lactate, arterial blood gases and troponin "were not extracted" | The laboratory list is read from the regression table | Since 0.30.0 these laboratories are extracted. |
| Laboratories "matched across health systems by LOINC code" | Matched through the OMOP vocabulary hierarchy (concept_ancestor) | Since 0.29.0 every laboratory is a hierarchy-based concept set. |
| "Evaluating the models across calendar subsets confirms ..." | Left out | No calendar-subset analysis is run by the package. |
| Hash-collision history, the hand-edited cohort query, `build_random_stay_cohort.py` | Left out | They describe the one-off pipeline behind that delivery, not the package. |
| Seeds and all-stays sensitivity analyses (ten seeds, 534,429 stays, AUC 0.74–0.75) | Shown only when the run records them (`sensitivity` in the context) | `run_study(sensitivity=True)` / `reproduce_study.py --sensitivity` records them (0.35.0). |
| "(Table 6)" for the seed analysis | Table numbers from `layout.json` | The delivered "(Table 6)" pointed at the wrong table. Section numbers (2.1, 2.1.1, ...) and "(Section 2.1.1)" are kept as delivered. |
| Review-board statement, author list | From the study team's parameters file (`--manuscript-params`) | Institution names and people are not stored in the package. |
| Software section with Python 3.10 | The run's own versions, cited through grateful_py | The delivered section was edited by hand. |
| Table 1 values are "the latest plausible measurement" and differ from the model inputs (glucose 151 vs 161 mg/dL) | Table 1 shows the within-stay mean, the value the models use | The package's Table 1 is built from the model features; there is no separate latest-value table. |
| Accuracy and AUC-PR "computed in the benchmark output files but not tabulated" | Left out | The package does not write them to any output file. |
| AMA readmission rate compared with "11.0% overall" | Compared with the rate of the other discharges | The AMA group is part of the overall rate, so the contrast is with the other discharges. |
| "(seed 20261104)" for the random stay draw | "seeded" without the number | The package draws in the database (`define_study_cohort(sample_stay_rule="random")`), not with that script's seed. |
| Methods 2.4 hyperparameters (e.g. HistGBM and XGBoost at 300 iterations, learning rate 0.05) | The fixed benchmark configuration read from the estimators, plus the configuration F1 tuning selected | The delivered 2.4 and Appendix B disagreed; both now come from `default_model_grid`, so they cannot drift from the code. |
| Feature extraction and manuscript code "held by the study team, available on request" | The `define_study_cohort` call and the package version | The code is the open-source package; the call is printed from the run record's cohort parameters. |
| "Several terms show odds ratios slightly below 1" (any p) | Terms with an upper confidence limit below 1 and p < 0.05; "slightly" only when every such OR is at least 0.8 | The delivered list was chosen by hand. |
| "Global SHAP feature importance confirms that historical acute care utilization ... are the primary drivers" | Names the three top SHAP predictors of the run | The delivered sentence was written for one result. |

The check lays the rendered Markdown out as a PDF's extracted text reads (a sub-heading runs into its first paragraph, list items
run on from the paragraph above, figure captions are included), so a sentence counts as identical only when its words match.
Sentences the PDF splits across a page break, table text, and the review-board and author sections without a parameters file
still come back as absent.

## Changes in v0.33.0 (revisions requested on 2026-11-18)

| v0.32.0 | v0.33.0 | Why |
|---|---|---|
| Table 3 compared configurations selected by F1, by AUC-ROC and the fixed baseline | Not printed; the text cites the full grid (supplementary) instead, and Section 3.2.1 is folded into 3.2 | Requested: drop Table 3. The workbook keeps the sheet, so the text still names the F1-tuned configurations. |
| Cross-site table reported the uncalibrated Brier score | F1 at the 0.50 threshold, beside sensitivity and specificity | Requested: replace Brier with F1. |
| Regression table listed only the non-reference levels | Each multilevel feature (age, race, SDI, RUCA, discharge status, tobacco, BMI) prints its reference category (OR 1.00) | Requested. |
| Discharge status "Missing / Unknown" held every status outside home, home health, SNF/rehab and AMA | "Other" (hospice, assisted living, PCORnet OT, ...) and "Missing / Unknown" (no status recorded) are separate levels | The old label counted known statuses as unknown. |
| Figure 1 drew each exclusion as a dashed arrow into a box beside the previous step | Each exclusion branches off the middle of the down arrow into its step, with its text to the right (as in McCoy et al., JGIM 2017) | Requested. |

## Changes in v0.33.2 (reviewer check of run C4, 2026-11-20)

| v0.33.0 | v0.33.2 | Why |
|---|---|---|
| Abstract named the two significant risk terms with the largest standardized beta, "not measured" indicators included | Missing-value indicators are left out of that ranking | Run C4 led with "diastolic blood pressure: not measured", a data-capture term. |
| Systolic and diastolic "not measured" were two terms (merged only when identical) | Indicators that differ in fewer than 2% of the stays where either is missing are one term | The two were nearly collinear and split one effect into OR 0.41 and OR 1.92. |
| "Stays without a usable ZIP code are reported as Missing/Unknown rather than assigned a reference category" in every run | Follows `sdi_missing_term`: with it off, the text says missing SDI shares the reference with quintile 1 | The sentence contradicted the regression table when the term was off. |
| Labels in a sentence lower-cased their first letter ("aLT", "bMI", "diastolic Blood Pressure") | Ordinary words of the feature name are lower-cased; acronyms and the level after ": " stay as written | Casing errors. |
| The cohort call had no seed; the text said "drawn at random with a seed" | The call prints `random_seed` (define_study_cohort's default unless the run set one) | Readers could not see the seed. |
| Columns with no observed values listed each measure once per column ("lab potassium, lab potassium") | Each measure named once; the count is still the number of columns | Duplicate names. |

Not template changes but in the same release: the printed grid table (workbook Table S4, printed as S5) leaves out the unrounded `auc_raw` / `f1_raw` columns, which the workbook keeps.

## Changes in v0.33.3 (Kyle's review of run C5, 2026-11-21)

- Figure 1 always ends with the grant protocol window box and the analytic cohort, whatever `consort_final_steps` says, so the
  figure, the text and Table 1 give the same N. The paragraph after the eligibility list now points to Figure 1.
- The CONSORT table (workbook "Table S3 - CONSORT Attrition") is not printed; the workbook keeps it. Later supplementary tables move up.
- The length-of-stay table is printed with the sites and "All Sites Combined" as columns and one statistic per row (`layout.json`
  `"transpose"`); the workbook keeps one row per site, as delivered.
- "Total qualifying stays" is the number of eligible stays with an index admission in the window (from the run record). Before,
  with `consort_final_steps=False`, the text printed the first CONSORT step's patient count there.

## Changes in v0.33.4 (Kyle's review of run C6, 2026-11-22)

| v0.33.3 | v0.33.4 | Why |
|---|---|---|
| A paragraph ending in `{% endif %}` lost the blank line after it (`trim_blocks`), so the abstract's Results and Conclusions ran on inside Methods, and the Table 1 caption ran on from the sentence before it | Such lines end in `+%}`, which keeps the newline | Fourteen paragraphs were affected; `tests/test_manuscript_fixes_0334.py` checks that none is left. |
| The Section 2.4 model list rendered as one paragraph ("...standard errors.2. Random Forest...") | One numbered item per line | The loop's last tag ate each item's newline. |
| Section 2.2 named `prior_IP_OS_ED_count`, `readmission_count_twelve_months` and `n_secondary_dx_ccs` | Named in words | Column names do not belong in the prose. |
| Section 3.5 and Figure 2 listed column names (`elix_van_walraven_score`, `lab_bun_last`, ...) | Clinical labels (`manuscript_tables.feature_label`), the labels of Tables 1 and 4 where they exist | As in the GrantScoped draft. |
| Page 1 read "Study manuscript" when the parameters file had no title | `layout.json` `"title"` is the study title, used when neither an explicit title nor the parameters give one | The full text describes this one study. |
| Table 3 (leave-one-site-out) could split across pages | `layout.json` `"keep_together"`: Tables 2 and 3 stay on one page with their caption in the PDF | Word paginates on its own. |

## Changes in v0.33.5 (Kyle's review of run C7, 2026-11-22)

| v0.33.4 | v0.33.5 | Why |
|---|---|---|
| The abstract named the two clinical risk factors with the largest standardized beta (C7: prior readmissions, anion gap) | The same two "by standardized effect", plus the significant clinical risk factor with the largest odds ratio when it is not one of them (C7: discharge against medical advice, OR 1.88) | Per-unit and yes/no odds ratios are not comparable, so the ranking stays standardized; the largest OR is named alongside it, chosen by the run. |

## Changes in v0.33.6 (audit of run C8 before the draft for Dr. Rubin, 2026-11-22)

| v0.33.5 | v0.33.6 | Why |
|---|---|---|
| The author list ran on ("manuscript drafting.- Daniel J. Rubin") | One author per line | The item line ended in `{% endif %}`, which ate its newline. |
| "ranks elixhauser score (van walraven), ..." | "Elixhauser score (van Walraven)" | `lower_first` keeps proper names (`manuscript_text.PROPER_NOUNS`). |
| Section 2.2 named empty columns as "vital heart rate", "lab potassium", "with no observed values" | "heart rate", "potassium", "with no values in any site's source data" | Clinical labels, as elsewhere; the C8 check found these were never in the sites' extracts (PCORnet VITAL has no heart rate, respiratory rate, temperature or SpO2; the lab pulls followed the study list). |
| Section 2.2 listed Table 4's laboratories only | Every laboratory the models used (hemoglobin was a top SHAP predictor) | Read from `<prefix>_Missingness.csv` when it is next to the workbook. |
| "HistGBM and XGBoost AUC-ROC 0.777–0.777" | "0.777" when both ends print the same | `fmt_range`. |
| Section 2.1 repeated the same date range for each site | One sentence when every site spans the whole window | Repetition. |
| Section 2.3 gave the logistic regression's C as 1.0 | The F1-tuned C, with a pointer to Section 2.4 | Section 2.4 and Table 2 report the tuned model. |
| Appendix B gave the baseline settings without saying so | Says they are the fixed baselines and points to Section 2.4 | Same reason. |
| "strictly ran", "standalone ... standalone", "(stays with unverified follow-up status were excluded)" twice, "2017-01-01 to 2022-09-30 protocol period (spanning from January 1, 2017 to ...)" | Each said once | Repetition. |
| The bootstrap paragraph listed AUPRC | Lists the metrics that are reported | No AUPRC is reported. |
| No qualifying-stay count when the caller passed no run record | The run's own `<prefix>_run.json` next to the workbook fills what the caller leaves out | C8 printed no count. |

## v0.34.0 (Dr. Rubin's review of C9, 2026-11-23)

| Was | Now | Why |
|---|---|---|
| Model metrics in the text to 3 decimals (AUC-ROC 0.731, Brier 0.198) | 2 decimals, the values printed in Tables 2 and 3; the LOSO mean is the table's own "Mean" row | Dr. Rubin: Tables 2 and 3 and the text to 2 decimals, the same values throughout. |
| Section 3.5 described a beeswarm ("points ... red points") | Describes the violin plot of Figure 2 | Figure 2 is a violin plot again. |
| Section 2.1 did not say why Figure 1 excludes patients at its last step | Says the study scores one random draw made once and reused, and how many patients outside it are excluded; the Figure 1 caption says the same | External reviewers. |
| Section 2.2: "distinct CCS condition categories recorded during the index stay" | "distinct ICD-9-CM and ICD-10-CM codes recorded during the index stay, other than the principal diagnosis" | The column counted distinct standard concepts, not CCS categories, and included the principal diagnosis. Since 0.34.0 it is `n_secondary_dx`, counted as the text now says (Kyle: do what is correct). |
| Utilization list without outpatient visits; Table 1 "Prior Outpatient / Other Encounter Count" was all prior visits minus inpatient / observation / ED | Lists "prior outpatient and telehealth visits"; Table 1 prints `prior_outpatient_count` | The difference also counted visits of other or unknown type, which varied by site. |
| Section 2.1: patients whose stay in the reused draw no longer qualified were excluded at the last step | Says how many patients were given another of their qualifying stays at random with a fixed seed (`random_draw.redrawn`, from `random_draw_redrawn` in the run record) | Since 0.34.1 the draw samples qualifying stays only (Kyle, 2026-11-24): the discharge-status repair made some drawn stays transfers or in-hospital deaths. |
| C14: "1 patients", and "made once and reused" twice in Section 2.1 | Singular for a count of one (Section 2.1, Figure 1, caption); the redraw sentence starts "For N patients" after the exclusion sentence | Kyle's C14 reviewer flags. |
| Methods said BMI is the index-stay mean only | Abstract, Sections 2.1, 2.2 and 3.1 describe the BMI fill (`bmi_fill` from the run record; height and weight, then the 365 days before admission) | Kyle's PR 104 review: the 0.34.1 features fill a missing BMI. |
| Section 2.2 did not say eGFR and the anion gap fallback are computed | One sentence each, shown when the lab is listed | Kyle's PR 104 review. |
| Appendix B defined AUPRC, which is not reported (removed from the text in v0.33.6) | AUPRC subsection removed | Kyle's PR 104 review. |
| Days since prior inpatient / obs / ED encounter ignored observation stays | No text change; the feature now counts observation stays (581385) as its label says | Kyle's PR 104 review. |
| Tobacco: a stay with no status was "Never user" | Table 1 and Table 4 print "Tobacco: Missing / Unknown" when stays have no smoking status or tobacco code | Kyle's PR 104 review; the legacy Table 1b had 31.8% missing. |

## v0.34.2

| Was | Now | Why |
|---|---|---|
| Exclusions did not mention stays still in hospital | Section 2.1.1 item 1: stays with PCORnet discharge status SH are excluded (`still_in_hospital_status`, a new cohort step) | Kyle's gotchas review: the legacy notebooks dropped SH with IP and EX; C10 had 456 SH stays. |
| RUCA coding note | Adds that USDA code 99 (not coded) is Missing/Unknown | Since 0.34.2 `ruca_category(code_99_missing = TRUE)` is the default. |
| Tobacco use was not defined in Methods | Section 2.2 (Comorbidity Indices item): the latest tobacco record on or before discharge decides; none is Missing/Unknown | Kyle chose the latest status (2026-11-24); until 0.34.1 any current-use record ever made the stay "Current user". |

## v0.35.0

| Was | Now | Why |
|---|---|---|
| Discussion said "the random draw was stable across seeds" whenever the sensitivity analyses ran | Prints the AUC-ROC range over the repeated draws (`sensitivity.seed_auc_range`) | The sentence is read from the run (`run_study(sensitivity=True)`, issue 106), not asserted. |
| The seed and all-stays sensitivity paragraphs never rendered | Shown when the run record has `sensitivity` (`reproduce_study.py --sensitivity`) | Issue 106: the Nov 11 deliverable reported them. |
