# Spec: the deep-model comparison report

Status: draft spec, nothing built yet. This lists the tables, figures and text a generated deep-model report should hold, the inputs it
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
2. Sites stay anonymous: no site names anywhere, no site counts, and no site letter beside a site-level value (see open choice C3).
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

### Gaps to close before the generator can run on records alone

- `report.json` does not record `inputs`, `tuned`, `family` or `platform`; the hand-built CSV inferred them from folder names. Add them
  in `run_challenger.judge` (inputs from `--tokens/--history/--extra-features`, tuned from `--tune > 0`, platform from `device_report`).
- `report.json` holds the lower bound of the AUROC gain but not the upper bound or the model's own AUROC interval. Keep both from
  `compare_model_runs`.
- Curves for the figures (calibration deciles, sensitivity at 5-30% flagged, net benefit, monthly AUROC and O/E) are not saved. Add an
  aggregate `curves` block to `report.json` at judge time, so the report never needs the private scores (open choice C5).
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
| F7 | Decision curve (net benefit) | optional, see C6 |

Figure style follows the manuscript's figures (same fonts and sizes as `study_report._figure`). Every figure is drawn from aggregate
curves, never from row-level scores in the output folder.

### Facts file (`deep_report_facts.json`)

Keys at least: `generated`, `package_version`, `cutoff`, `n_train`, `n_heldout`, `heldout_event_rate`, `champion_id`,
`champion_auroc`, `n_models`, `n_passed`, `best_passing` (id, AUROC, gain, interval), `best_alone_by_family`, `registered`,
`ceiling_range` (lowest and highest AUROC among passing models).

## 5. Output folder

```
<out>/DeepReport.md
<out>/DeepReport.html          self-contained, figures embedded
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

## 7. Open choices

- **C1 Which comparator leads.** Lead with the gain over champion v1 (the paper's XGBoost twin), or over the current best registered
  challenger? Proposed: v1 in D1 and F1, the newest challenger as a second column.
- **C2 Multiple comparisons.** Report the count and mark post-hoc picks (as now), or name one to three primary comparisons in advance and
  correct the rest (Holm)? Proposed: name the primaries in the report config, report the rest as exploratory.
- **C3 Site labels.** Show worst-site results with no letter (proposed), or with the anonymous letter?
- **C4 Arm C (prior-visit history).** Keep it in the main tables with a label (proposed), or move it to the appendix?
- **C5 Curves.** Save aggregate curves in each `report.json` at run time (proposed, no private reads at report time), or let the
  report read the private scores on the machine where they live?
- **C6 Extras.** Decision curve (F7) and feature attribution for the tree part of the blend: include, or leave out of the first version?
- **C7 R wrapper.** Python only at first (proposed), or an R wrapper too, as for the results report?
- **C8 Where it is shared.** Markdown and HTML only (proposed), or also DOCX via the manuscript's Quarto path?
