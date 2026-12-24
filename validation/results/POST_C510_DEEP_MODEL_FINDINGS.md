# Deep-model and transport findings after C510

**Status: Reported by the maintainer, not reviewed.** These numbers were first written down in `AGENTS.md` (PR 212). The run label,
package version, commit and confidence intervals of each one are not recorded in this repository yet, so treat them as exploratory
until they are. They come from the experimental deep-model track and are not part of the shallow-models manuscript.

All values are pooled or summarised over the five anonymous sites. Nothing here is a per-site count.

| Question | Finding as reported |
| --- | --- |
| Does recalibration bring ChronoSite-Net inside the promotion gate? | Only with billing-time DRG features: AUROC 0.721, gain 0.008 (0.003 to 0.013), slope 1.09, O/E 0.91, pass (464 features, judged again on 2026-12-22). Without them it fails on slope (run D08, below) |
| Do intra-stay daily tokens help ChronoSite-Net? | Yes, by 0.005 AUROC (0.002 to 0.008) in run D08; it still fails the gate on calibration slope |
| How much of the gain is left without the 13 billing-time DRG/MDC features? | 81.3% of the AUROC gain (+0.013 of +0.016). Champion v3 blend: 0.726 on 451 discharge-time features (gate pass), 0.729 on 464 features with DRG |
| Which model transports best in leave-one-site-out testing? | On a sample of earlier stays, with small untuned networks: FT-Transformer: mean AUROC 0.7336, worst site 0.7035. HistGBM: 0.7312, 0.7063. XGBoost: 0.7300, 0.7072 |
| Do class-conditional (Mondrian) conformal sets reach their target? | Not quite. Champion v1, grouped by race, target 90%: 87.6% overall, 83.7% among readmitted stays (run D10, below). The 89.9% reported earlier is not confirmed |
| What drives the change in missingness before and after the cutoff? | Kitagawa-Oaxaca decomposition points to `lab_albumin` and `spec_missing` |
| Do the crude BMI and metformin contrasts hold after adjustment? | 5-fold AIPW attenuates them by about 76-82% |
| How large was the MEDS pretraining set? | 529,840 qualifying stays, 181M events |
| Does federated training work across the five sites? | Flower FedProx reached AUROC 0.6936, above FedAvg and an unregularised centralised MLP |

## Run D08 (2026-12-24)

Package 0.52.0 development version, commit 684696f, on a GPU. Fitted on stays admitted before 2021-08-01 and judged on the later ones (9.6% readmitted),
with the 450 features known at discharge (96 study features and 367 extra ones, less 13 DRG/MDC columns). The comparator is champion v1, AUROC 0.713, checked before any fit. Five seeds per network; settings tuned
before the cutoff, except ChronoSite-Net, which ran with its defaults. Gains are AUROC differences with paired 95% intervals. The equal mean was named
in advance; the other rows are exploratory.

| Model | AUROC | Gain | Slope | O/E | Gate |
| --- | --- | --- | --- | --- | --- |
| Equal mean of XGBoost, TabM and the sequence network | 0.727 | 0.014 (0.010 to 0.017) | 0.98 | 0.98 | pass |
| TabM | 0.724 | 0.011 (0.007 to 0.015) | 0.96 | 0.94 | pass |
| XGBoost | 0.722 | 0.010 (0.007 to 0.012) | 1.03 | 1.02 | pass |
| ChronoSite-Net with tokens | 0.723 | 0.010 (0.005 to 0.015) | 1.16 | 0.94 | fail: slope |
| Sequence network | 0.719 | 0.006 (0.001 to 0.011) | 0.82 | 0.99 | fail: slope |
| ChronoSite-Net | 0.718 | 0.006 (0.001 to 0.010) | 1.12 | 0.93 | fail: slope, sensitivity in the top 10% |

This hold-out has been used for more than 200 models, so small differences between the rows above say little.

## Run D09 (2026-12-24): each site left out

Same commit, features, settings and held-out stays as D08. Each site's held-out stays are scored by models fitted on the other four sites' earlier stays
(three seeds). The comparator is the champion's configuration refitted the same way; the champion itself is listed for reference, because it saw every
site. Each site counts the same. The equal mean was named in advance; the other rows are exploratory.

| Model | Mean AUROC | Worst site | Difference | Sites better | O/E over sites |
| --- | --- | --- | --- | --- | --- |
| Champion's configuration, site left out | 0.702 | 0.670 | reference | | 0.94 to 1.44 |
| XGBoost with the extra features | 0.713 | 0.689 | 0.011 (0.007 to 0.015) | 5 of 5 | 0.92 to 1.41 |
| Equal mean of XGBoost, TabM and the sequence network | 0.713 | 0.693 | 0.011 (0.006 to 0.016) | 4 of 5 | 0.73 to 1.71 |
| TabM | 0.711 | 0.699 | 0.009 (0.002 to 0.015) | 4 of 5 | 0.73 to 1.60 |
| Sequence network | 0.682 | 0.654 | -0.020 (-0.028 to -0.012) | 1 of 5 | 0.61 to 5.94 |
| Champion, fitted with the site | 0.713 | 0.686 | 0.010 (0.007 to 0.014) | 5 of 5 | 0.89 to 1.14 |

The sequence network does not carry over to a site it has not seen, and it pulls the calibration of the equal mean with it. No model is calibrated well
enough at an unseen site to use its risks without a local check. Settings were tuned on earlier stays of all five sites, which favours the tuned networks
slightly. The intervals cover the stays, not the choice of five sites.

## Run D10 (2026-12-24): champion scored without filling missing values

Some C520 scripts called the champion's `predict_proba()` on features with missing values. This is confirmed as the cause of the wrong comparator: champion
v1 reads 0.683 that way and 0.713 with the values filled. `predict_proba()` refuses such input since PR 233.

- **ChronoSite-Net.** The gains of about 0.04 were wrong. The runs had already been judged again on 2026-12-22 against 0.713, and those results stand: gain
  0.008 (0.003 to 0.013), pass, for the recalibrated network; 0.011 (0.007 to 0.016) with tokens, fail. Both use billing-time DRG features.
- **MEDS pretraining.** Not affected. The stored results use a champion at 0.711, which is what the C520 champion scores with the values filled
  (0.681 without). The gain of 0.007 over that champion stands. An earlier version of this page called it overstated; that was wrong. Other C520
  runs read their champion at 0.714, because it was a second fit of the same model (run D12, below), so gains from the two groups should not be compared.
- **Calibration in one race group (`race_concept_id` 8515), champion v1.** Observed / expected is 0.80 and AUROC 0.748. Unfilled scoring had given 1.34 and 0.778,
  so the direction was reversed: the champion overestimates risk in this group.
- **Conformal sets, champion v1, target 90%.** Coverage is 87.6% overall, 83.7% among readmitted stays and 88.9% in the race group above, against 90.5%,
  84.8% and 94.0% with unfilled scoring. The sets fall short of their target on later stays.

## Run D12 (2026-12-24): why the C520 champion reads 0.711 in one group and 0.714 in the other

The two groups used two separate fits of the same champion recipe. Nothing was refitted for this check.

| | MEDS runs | 98-feature tree, TabM and sequence runs |
| --- | --- | --- |
| Champion AUROC | 0.711 | 0.714 |
| Champion bundle (manifest) | `011906a5dec9` | `2d5a667a6f2c` |
| Fitted with | XGBoost 3.4.1, workstation | XGBoost 2.1.1, GPU machine |

- **The same in both.** Configuration (300 trees, learning rate 0.05, depth 6), seed 42, feature hash, training stays (180,066), cutoff, and number of
  held-out stays (45,440). Missing values are filled in both.
- **Likely reason the fits differ.** Each tree uses a random 80% of rows and columns, and the same seed does not give the same trees in the two XGBoost
  versions. On synthetic data with these settings, changing only the version moved the AUROC about as much as changing the seed. The two machines also
  differ in other ways, which this check does not separate.
- **How sure this is.** The first bundle reproduces all ten stored champion metrics of the MEDS runs. The second was identified from the run script and its
  provenance file; it was not scored again.
- **What it means.** A gain is measured against one fit of the champion, and refitting it moves the AUROC by about 0.003. AUROCs of the two groups can be
  compared, because the held-out stays are the same; their gains and gate results cannot. The intervals do not cover this variation, so
  gains of about 0.003 or less should not be read as improvements.
- **From now on.** The champion is fitted once and its bundle is copied to the other machine. `run_challenger.py --expect-champion` stops a run whose
  bundle is another one or gives other risks there (steps in `testing/deep-model-report-spec.md`, section 3).

DRG and MDC codes are assigned at billing, so the 464-feature results do not describe a model that could run at discharge.

To close the gap, add for each row: run label, package version and commit, cohort and hold-out definition, comparator, and interval.
