# Deep-model and transport findings after C510

**Status: Reported by the maintainer, not reviewed.** These numbers were first written down in `AGENTS.md` (PR 212). The run label,
package version, commit and confidence intervals of each one are not recorded in this repository yet, so treat them as exploratory
until they are. They come from the experimental deep-model track and are not part of the shallow-models manuscript.

All values are pooled or summarised over the five anonymous sites. Nothing here is a per-site count.

| Question | Finding as reported |
| --- | --- |
| Does recalibration bring ChronoSite-Net inside the promotion gate? | No (run D08, below). The "pass" reported earlier was judged against a wrongly scored champion and is withdrawn |
| Do intra-stay daily tokens help ChronoSite-Net? | Yes, by 0.005 AUROC (0.002 to 0.008) in run D08; it still fails the gate on calibration slope |
| How much of the gain is left without the 13 billing-time DRG/MDC features? | 81.3% of the AUROC gain (+0.013 of +0.016). Champion v3 blend: 0.726 on 451 discharge-time features (gate pass), 0.729 on 464 features with DRG |
| Which model transports best in leave-one-site-out testing? | On a sample of earlier stays, with small untuned networks: FT-Transformer: mean AUROC 0.7336, worst site 0.7035. HistGBM: 0.7312, 0.7063. XGBoost: 0.7300, 0.7072 |
| Do class-conditional (Mondrian) conformal sets reach their target? | About 89.9% coverage at alpha = 0.10 |
| What drives the change in missingness before and after the cutoff? | Kitagawa-Oaxaca decomposition points to `lab_albumin` and `spec_missing` |
| Do the crude BMI and metformin contrasts hold after adjustment? | 5-fold AIPW attenuates them by about 76-82% |
| How large was the MEDS pretraining set? | 529,840 qualifying stays, 181M events |
| Does federated training work across the five sites? | Flower FedProx reached AUROC 0.6936, above FedAvg and an unregularised centralised MLP |

## Run D08 (2026-12-24)

Package 0.52.0 development version, commit 684696f, on a GPU. Fitted on stays admitted before 2021-08-01 and judged on the later ones (9.6% readmitted),
with the 451 features known at discharge. The comparator is champion v1, AUROC 0.713, checked before any fit. Five seeds per network; settings tuned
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

## Withdrawn and doubtful results

- **Withdrawn:** the gains of about 0.04, the gate results and the champion blends recorded with the earlier recalibrated ChronoSite-Net runs. They read
  the champion at about 0.683 instead of 0.713. The likely cause is a script that called the champion's `predict_proba()` without filling missing values;
  this has not been reproduced. The scores of those runs were not kept, so D08 refitted the network instead.
- **Overstated:** the gain of the MEDS-pretrained network in C520. Its script made the same call and read its champion at about 0.711, where the other C520 runs
  read 0.714, so the gain is about 0.004 and not 0.007. The network's own AUROC (0.718) stands. The gate results and the blend need judging again.
- **To be repeated:** the conformal coverage in the table above, and the calibration check in one race group, if they come from the C520 audit script. It
  scored the champion without filling missing values too.

DRG and MDC codes are assigned at billing, so the 464-feature results do not describe a model that could run at discharge.

To close the gap, add for each row: run label, package version and commit, cohort and hold-out definition, comparator, and interval.
