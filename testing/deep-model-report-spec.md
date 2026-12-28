# Spec: the deep-model comparison report

Status: spec agreed 2026-12-12 (section 7). First version built (0.50.0 development): `omop_etl.model_comparison_report`,
`scripts/render_deep_report.py`, run records schema 2 (`omop_etl.run_record`); see section 9. This lists the tables, figures and text a generated deep-model report should hold, the inputs it
reads, and what has to change in the package so the report can be built from run records alone.

## 1. What the report is, and what it is not

- **It is not part of the manuscript.** The manuscript covers the shallow models only (logistic regression, random forest, HistGBM,
  XGBoost, cross-validated, index-stay features). This report is a separate, internal comparison of the experimental models on the
  temporal hold-out. Nothing from it goes into the manuscript unless the study lead says so. Every page carries that banner.
- **It answers four questions:** (1) does any model beat the champion on stays it never saw, by more than noise? (2) is it calibrated
  well enough to use? (3) is the gain from the architecture or from extra inputs? (4) what would it take to run it live?
- **It is generated, not typed.** As with the manuscript's `manuscript_facts.json`, every number in the text comes from a facts file
  written from the run records, so a rerun fills the same report.

## 2. Rules the generator enforces

1. Aggregate values only: metrics, intervals, counts. It reads row-level scores only inside the private folder and writes none.
2. Sites stay anonymous: no site names anywhere, no site counts, and no site letter beside a site-level value (decision C3).
   Site results are shown as a range (worst, best) or as "worst site" only.
3. Counts below `min_cell` (default 11) are shown as `<11`, using the same helper as the results report (`manuscript_report._suppress_small`).
   Subgroups with fewer than `min_group_events` events (default 30, the gate's value) are not shown.
4. The output folder must pass `run_privacy.scan` before it is written, as a study run does (`RunPrivacyError`, exit 1).
5. Any model that uses inputs outside the manuscript's feature definition is labelled with them in every table and figure:
   intra-stay tokens, prior-visit history (outside the index-stay-only rule), encounter fields, procedure groups.

## 3. Inputs

| Input | Written by | Used for |
|---|---|---|
| `<name>_report.json` per model | `scripts/run_challenger.py` (also `--external`, `--blend`), `scripts/export_blend.py`, `scripts/export_full_blend.py` | held-out metrics, gate rows, criteria, provenance, seeds, run time |
| `<arch>_tune.json` | `run_challenger.py --tune` | tuning slice, trials, chosen configuration |
| `registry.json` | `omop_etl.registry` | model ids, status (champion / challenger / retired), event log, champion lineage |
| benchmark manifest | `run_study(save_benchmark=True)` | feature-spec hash, cohort size, cutoff |
| `run_manifest.json` / provenance | `omop_etl.run_manifest` | package, DuckDB, torch versions, platform |
| `<name>_heldout_scores.parquet` (private) | `run_challenger.py` | only to compute aggregate curves (calibration bins, capacity, monthly metrics) when the report JSON does not already hold them |

The generator first builds one **results ledger** (one row per model and run), the formal version of the hand-built
`heldout_metrics_all.csv`:

`run, model_id, family, arch, inputs, feature_set_hash, n_features, seeds, tuned, platform, n_heldout, event_rate, auroc, auroc_lo95,
auroc_hi95, auprc, brier, slope, intercept, oe, ece, sens_top10, ppv_top10, champion_id, champion_auroc, auroc_delta, auroc_delta_lo95,
auroc_delta_hi95, gate_passed, failing_checks, registry_status, fit_seconds, score_seconds`

`family` is one of: `manuscript` (the paper's four models refitted pre-cutoff), `trees` (stronger shallow controls), `deep_tabular`,
`deep_extra_inputs`, `blend`, `stacker`, `trees_extra_inputs`, `other`.

### One comparator, whatever the machine

A gain is measured against one fit of the champion. The same recipe and seed give other trees in another XGBoost version, so a refit is another
model (findings page, run D12). Fit the pre-cutoff champion once, on one machine, then:

1. Where it was fitted: `omop-duckdb registry fingerprint --bundle <bundle> --out champion_fingerprint.json`. The file holds hashes, versions and the
   risks of 64 made-up rows; it has no patient row, but keep it private with the bundle.
2. Copy the whole bundle folder and the fingerprint to the other machine, byte for byte. Never export the champion again there.
3. On the other machine: `omop-duckdb registry verify-copy --bundle <copy> --expect champion_fingerprint.json`. Exit code 1 means other files, or the same
   files with other risks (limit 1e-5).
4. On both: `run_challenger.py --champion-bundle <copy> --expect-champion champion_fingerprint.json` (also `export_challenger.py`). A mismatch stops the run
   before any fit. Without the option the run goes on and its reports say `not checked`.

A bundle that reads stay tokens is checked by its files only. Each `<name>_report.json` records `champion_bundle` (manifest hash, the XGBoost versions that
fitted and scored it, what was checked), and the generator warns when the runs of one report used different bundles.

### Gaps to close before the generator can run on records alone

- `report.json` does not record `inputs`, `tuned`, `family` or `platform`; the hand-built CSV inferred them from folder names. Add them
  in `run_challenger.judge` (inputs from `--tokens/--history/--extra-features`, tuned from `--tune > 0`, platform from `device_report`).
- `report.json` holds the lower bound of the AUROC gain but not the upper bound or the model's own AUROC interval. Keep both from
  `compare_model_runs`.
- Curves for the figures (calibration deciles, sensitivity at 5-30% flagged, net benefit, monthly AUROC and O/E) are not saved. Add an
  aggregate `curves` block to `report.json` at judge time, so the report never needs the private scores (decision C5).
- Fit and scoring time are only partly recorded (`seconds`); scoring time per 1,000 stays is not.

## 4. Report contents

### Text

- **T0 Banner:** not part of the manuscript; aggregate results only; date, package version, champion id.
- **T1 Summary (generated):** 3 to 5 sentences from the facts file: hold-out size and rate, champion's AUROC, the best gate-passing
  model and its gain with interval, how many models were compared, how many passed.
- **T2 How everything was judged (template text, numbers filled in):** same rows (cutoff, train and hold-out sizes), same features unless
  labelled, same comparator (the champion's pre-cutoff twin), same gate (criteria table D2), tuning only on a late pre-cutoff slice,
  seed averaging.
- **T3 Findings (written by a person, numbers linked to the facts file):** the generator leaves a placeholder per finding and checks
  that every number quoted in it matches the facts file (like `check_manuscript_text.py` does for the manuscript).
- **T4 Caveats (template, conditional):** number of comparisons on one hold-out and post-hoc selection; the noisiest gate check;
  arms that break the index-stay rule; inputs not available at prediction time (DRG is assigned at billing); platform differences
  (GPU vs CPU); any ledger column that was inferred rather than recorded.
- **T5 Status:** current champion, registered challengers, what each needs at scoring time, next steps.

### Tables

| # | Table | Rows | Columns |
|---|---|---|---|
| D1 | Held-out leaderboard | one per model, grouped by family; best entry per family in the short version, all entries in the appendix | AUROC (95% CI), AUPRC, Brier, slope, O/E, ECE, sensitivity and PPV at top 10%, AUROC gain vs champion (95% CI), gate, failing checks |
| D2 | Gate criteria | one per criterion | threshold, blocking or reported only (from `criteria` in the report JSON, so a changed threshold shows) |
| D3 | Gate detail | one per check, for every registered model and the top 3 others | value, threshold, pass |
| D4 | Architecture vs inputs | paired comparisons fixed in advance: same model with and without each extra input set, and same inputs with trees vs networks | gain (95% CI), keep / drop by the rule "interval above 0" |
| D5 | Champion lineage and registry | one per registered model | id, status, date, held-out AUROC, components, inputs needed at scoring, bundle size, risk-tier cut-points |
| D6 | Subgroups | sex, race group, age band, for the champion and each registered model | AUROC and O/E per group; groups under `min_group_events` hidden |
| D7 | Transport | worst site and range over sites (no letters, no counts); leave-one-site-out arena summary | AUROC drop, O/E range, mean and worst LOSO AUROC |
| D8 | Capacity | flagged share 5, 10, 20% | sensitivity, PPV, extra readmissions caught vs champion (rounded, suppressed under `min_cell`) |
| D9 | Data drift, pre vs post cutoff | top 10 features by PSI, top 10 by missing-share change | same for every model, so shown once |
| D10 | Running it | one per registered model | platform, fit time, scoring time per 1,000 stays, inputs and when each is available, bundle size |
| A1 | Appendix: tuning | one per tuned network | search space, trials, chosen setting, tuning-slice AUROC |
| A2 | Appendix: models that failed or were found broken | one per model | what failed and whether it was fixed |

### Figures

| # | Figure | Notes |
|---|---|---|
| F1 | Forest plot of AUROC gain vs champion with 95% CI, grouped by family | vertical line at 0; gate pass marked; one panel |
| F2 | Calibration (deciles of predicted risk, observed vs expected) | champion, each registered challenger, best network alone |
| F3 | Sensitivity vs share flagged (0 to 30%) | same models as F2; 10% capacity marked |
| F4 | AUROC vs O/E map | every model; shows that networks alone under-predict and blends fix it |
| F5 | Monthly AUROC and O/E after the cutoff | champion vs current best challenger; months under `min_group_events` dropped |
| F6 | Subgroup AUROC dot plot | from D6 |
| F7 | Decision curve (net benefit) | not in the first version (C6) |

Figure style follows the manuscript's figures (same fonts and sizes as `study_report._figure`). Every figure is drawn from aggregate
curves, never from row-level scores in the output folder.

### Facts file (`deep_report_facts.json`)

Keys at least: `primary_comparisons` (from the report config, C2), `generated`, `package_version`, `cutoff`, `n_train`, `n_heldout`, `heldout_event_rate`, `champion_id`,
`champion_auroc`, `n_models`, `n_passed`, `best_passing` (id, AUROC, gain, interval), `best_alone_by_family`, `registered`,
`ceiling_range` (lowest and highest AUROC among passing models).

## 5. Output folder

```
<out>/DeepReport.md
<out>/DeepReport.html          self-contained, figures embedded
<out>/DeepReport_Appendix.md / .html   guides, full tables, other figures (section 10)
<out>/deep_report_facts.json
<out>/tables/D1_leaderboard.csv ...
<out>/figures/F1_forest.png ...
<out>/deep_report_manifest.json   input report hashes, package version, privacy-scan result
```

Every file name carries the run label suffix, as for study runs (for example `DeepReport_<label>.md`).

## 6. How to build it (later)

- New module `omop_etl/model_comparison_report.py` with `collect_results(paths) -> ledger`, `registry_summary(root)`,
  `comparison_facts(ledger)`, `render_model_comparison_report(ledger, out_dir, *, registry=None, figures=True, min_cell=11, label=...)`.
  Reuse `_md_table`, `_check_aggregate` and `_suppress_small` from `manuscript_report` (move them to a shared helper).
- Script `scripts/render_deep_report.py --reports <dirs> --registry <dir> --out <dir> --label <label>`.
- The run-time gaps in section 3 go first, in `run_challenger.py` and the two export scripts, so new runs record what the report needs.
- Tests: a synthetic ledger renders every table and figure; a site name planted in a report JSON makes the render fail; a row-level
  column is refused; the 2026-12-09 hand-built CSV loads as a ledger and gives the same headline table.

## 7. Decisions (2026-12-12)

The study lead took every proposed option:

- **C1 Comparator.** D1 and F1 show the gain over champion v1 (the manuscript's XGBoost refitted before the cutoff). The newest
  registered challenger goes in a second column.
- **C2 Multiple comparisons.** One to three primary comparisons are named in advance in the report config. Everything else is reported as
  exploratory, with the number of comparisons stated.
- **C3 Site labels.** Worst-site results carry no letter.
- **C4 Arm C (prior-visit history).** It stays in the main tables, labelled as outside the index-stay-only rule.
- **C5 Curves.** Each `report.json` saves aggregate curves when the model is judged, so the report never reads private scores.
- **C6 Extras.** The first version has no decision curve (F7) and no feature attribution. Both are planned for later versions
  (section 8), and the data they need is captured from the first version on.
- **C7 R wrapper.** Python only for now.
- **C8 Formats.** Markdown and HTML only.

## 8. Later versions: decision curve and feature attribution

These two parts are left out of the first version (C6) but are planned. The data they need is saved from the first version on, so adding
them later does not mean refitting models. Refitting the networks would take hours of GPU time, and for unregistered models the fitted
weights are already gone.

### 8.1 Decision curve

**What it adds**
- **F7:** net benefit against the decision threshold (0.05 to 0.35), for the champion, each registered challenger, "treat all" and
  "treat none". The tiers' probability cut-offs are marked.
- **D11:** net benefit at three thresholds fixed in the report config (proposed 0.10, 0.15, 0.20), and the difference from the
  champion with a paired bootstrap 95% interval.

**Captured now.** The `curves` block of every `report.json` (C5) also holds:
- a `decision_curve`: thresholds on a 0.01 grid, with true-positive and false-positive counts and net benefit, from
  `omop_etl.ml.decision_curve_analysis`;
- `net_benefit_delta`: the paired bootstrap difference from the champion at the configured thresholds, computed when the model is judged.
  This needs the row-level scores, which exist only at that point or in the private folder.

**Privacy.** These are counts over the whole hold-out set. The same `min_cell` rule applies, and there are no per-site curves.

### 8.2 Feature attribution

**What it adds**
- **D12:** the 20 most important features for the champion and each registered challenger, with their feature group (manuscript features,
  encounter fields, procedure groups, intra-stay tokens, prior-visit history).
- **D13:** importance by feature group for every model in D1, so trees and networks can be compared on one scale.
- **F8:** a dot plot of D12, and **F9:** a bar chart of D13.

**Method by model family**
- **Trees** (XGBoost and the other gradient-boosted models, including the tree parts of blends): TreeSHAP on a fixed, seeded sample of
  2,000 held-out stays. Saved per feature: mean |SHAP| and its sign (the correlation of the feature value with its SHAP value). This
  reuses `study_report.explain_models` and `shap_ranking`.
- **Networks** (MLP, ResNet, TabM, FT-Transformer): grouped permutation importance. Permute one feature group at a time on the held-out
  stays and record the AUROC drop with a paired bootstrap interval. There is one rescore per group, so it is cheap.
- **Sequence and history networks:** mask all tokens of one concept domain (or all prior visits) instead of permuting, and record the AUROC
  drop.
- **Blends and stackers:** grouped permutation of the inputs, applied to the blended score, so a blend has one number per group like any
  other model.

**Captured now.** When a model is judged, `run_challenger.judge` writes an aggregate `<name>_attribution.json`. It holds grouped
permutation importance for every model, and TreeSHAP summaries for the top 50 features of tree models. Registered models can also be
redone later from their bundles and the private frame without refitting. Models judged before this lands keep "not captured" unless the
study lead asks for a refit.

**Privacy**
- Only per-feature and per-group aggregates leave the private folder. Per-stay SHAP values stay there.
- No beeswarm plots in the output, since every point is one stay.
- A feature whose non-missing count in the sample is under `min_cell` is not shown.
- No attribution by site (C3).

### 8.3 Order of work

1. With the first-version run-record changes (section 3), add the decision-curve fields and the grouped permutation importance to
   `report.json` and `<name>_attribution.json`, so every new run captures them.
2. Build the first-version generator (tables D1 to D10, figures F1 to F6).
3. Add F7 and D11 (the decision curve). This needs no new runs.
4. Add TreeSHAP for the tree models and tree parts of blends (D12, F8), and backfill the registered models from their bundles in one short
   CPU run.
5. Add grouped permutation for the networks (D13, F9) and the token and history masking for the sequence and history networks.

## 9. What was built (0.50.0)

- Run records: section 3's gaps are closed in `run_challenger.py`, `export_blend.py` and `export_full_blend.py` (schema 2), including
  scoring time per 1,000 stays (timed apart from the fit inside each `fit_predict`; blends add the champion's scoring time).
- Section 8.3 step 1: the decision-curve counts and net-benefit differences are in every new record; `<name>_attribution.json` holds
  grouped permutation importance (every model, blends included).
- Step 3: F7 and D11 are drawn when the records hold the curves.
- Step 4: TreeSHAP for the tree models (XGBoost, LightGBM, CatBoost, the `study_*` refits; scikit-learn trees through `shap` when installed;
  logistic regression as linear contributions), for the champion bundle and for the tree parts of blends, on a seeded 2,000-stay held-out
  sample: D12 and F8. `scripts/backfill_attribution.py` does it for registered bundles without refitting.
- Step 5: grouped permutation for the networks (D13, F9) and masking per concept domain of the intra-stay tokens and the prior visits
  (and all of them) for `seq`, `sard` and `fused`: the masked copies of the held-out stays are appended to the token arrays and scored
  from the same fit.
- D4 uses `pairwise.json` (the archs fitted in one `run_challenger.py` call). For pairs from different runs it shows the point difference and
  does not judge keep / drop.
- The renderer imports `_md_table`, `_check_aggregate` and `_suppress_small` from `manuscript_report` rather than moving them.
- Report config (JSON): `champion_id`, `primary_comparisons`, `registry_ids` (ledger model id to registry id), `pairs`, `findings`,
  `known_issues`, `loso`, `next_steps`, `title`, `attribution` (ledger model id to an attribution file).

## 10. Layout for readers (2026-12-26)

Readers found the first version hard to read: every table was in one document, most of it the full ledger. The report is now two documents.

- **`DeepReport_<label>`** (`.md`, `.html`) is the one to send. First page: what was asked, what was found (the models named in advance before the best of
  all models), what is done now, and one small table. Then one question per section, each with a one-sentence answer from the records and one figure
  or small table: discrimination, model type against information, calibration, capacity, sites and patient groups, drivers. Then caveats, status, how
  the models were judged, and the words used. A question that no record can answer is left out.
- **`DeepReport_Appendix_<label>`** holds the guides A0a and A0b, `narrative_chapter`, `formalizations`, every table D1 to D13, D1a, A1 and A2, and the figures the report does
  not show. Tables over 40 rows are folded. Tables without data are named once at the end. D3 lists only checks that were not passed. Rows and
  columns that are left out are still in the CSV files, which did not get smaller.
- The table on model type against information separates models fitted without the DRG (no-DRG or discharge-only in the run, the model name or `display_names`) from
  all models with encounter fields. A model that does not say so counts as fitted with it.
- F1 draws the headline models and the best of each family when the ledger has more than 20 models. F2, F3 and F7 draw the comparator and at most four models.
- The automatic narrative is gone: its sentences were fixed text that did not always fit the numbers. `executive_narrative` in the config is still printed.
- Input sets of old records are read from their extra column names, the model's name, or the registered bundle's feature spec. Before, the v3 blend counted
  as a model on the study features only, which raised the best AUROC reported for those features.

## 11. After the outside review of 2026-12-28

- **One result** is one model scored once on the held-out stays (a single fit, a seed average, or a blend). The report counts results, not different models, and says how many were
  fitted for it: those whose run name is the label or starts with `<label>_`. Name the runs of a new render that way.
- **Named in advance** in the config means chosen before this report's results. It does not mean that the hold-out had never judged the recipe. Name a comparison only if it was
  written down before the first run that scored it, and keep the others as headline models.
- **Texts in the config are not generated.** Check version numbers, run labels and counts in `title`, `banner`, `recommendation`, `findings` and `next_steps` at every render. The generator only
  warns about package versions that are not its own.
- **Still not in the run records:** group sizes, events and intervals per patient group; the spread over seeds; attribution when a run used `--no-attribution` (as `refit_models.sh` does).
