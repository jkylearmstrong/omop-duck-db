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
| Which model transports best in leave-one-site-out testing? | FT-Transformer: mean AUROC 0.7336, worst site 0.7035. HistGBM: 0.7312, 0.7063. XGBoost: 0.7300, 0.7072 |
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

**Withdrawn:** the gains of about 0.04, the gate results and the champion blends recorded with the earlier recalibrated ChronoSite-Net runs. Their
script called the champion's `predict_proba()` on features with missing values, without filling them, and read the champion at about 0.683. The scores of
those runs were not kept, so they cannot be judged again; D08 refitted the network instead. This hold-out has been used for more than 200 models, so
small differences between the rows above say little.

DRG and MDC codes are assigned at billing, so the 464-feature results do not describe a model that could run at discharge.

To close the gap, add for each row: run label, package version and commit, cohort and hold-out definition, comparator, and interval.
