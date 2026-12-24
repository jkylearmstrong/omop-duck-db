# Deep-model and transport findings after C510

**Status: Reported by the maintainer, not reviewed.** These numbers were first written down in `AGENTS.md` (PR 212). The run label,
package version, commit and confidence intervals of each one are not recorded in this repository yet, so treat them as exploratory
until they are. They come from the experimental deep-model track and are not part of the shallow-models manuscript.

All values are pooled or summarised over the five anonymous sites. Nothing here is a per-site count.

| Question | Finding as reported |
| --- | --- |
| Does recalibration bring ChronoSite-Net (464 features) inside the promotion gate? | Uncalibrated slope 0.735 (fail). With Platt recalibration: AUROC 0.721, slope 1.090, O/E 0.912 (pass) |
| Do intra-stay daily tokens help ChronoSite-Net? | AUROC 0.724, AUPRC 0.239. The 5-seed ensemble slope is 1.175, outside the 0.90-1.10 slope band |
| How much of the gain is left without the 13 billing-time DRG/MDC features? | 81.3% of the AUROC gain (+0.013 of +0.016). Champion v3 blend: 0.726 on 451 discharge-time features (gate pass), 0.729 on 464 features with DRG |
| Which model transports best in leave-one-site-out testing? | FT-Transformer: mean AUROC 0.7336, worst site 0.7035. HistGBM: 0.7312, 0.7063. XGBoost: 0.7300, 0.7072 |
| Do class-conditional (Mondrian) conformal sets reach their target? | About 89.9% coverage at alpha = 0.10 |
| What drives the change in missingness before and after the cutoff? | Kitagawa-Oaxaca decomposition points to `lab_albumin` and `spec_missing` |
| Do the crude BMI and metformin contrasts hold after adjustment? | 5-fold AIPW attenuates them by about 76-82% |
| How large was the MEDS pretraining set? | 529,840 qualifying stays, 181M events |
| Does federated training work across the five sites? | Flower FedProx reached AUROC 0.6936, above FedAvg and an unregularised centralised MLP |

**Row 1, the "pass" is not confirmed.** The gains recorded with the recalibrated ChronoSite-Net runs (rows 1 and 2) imply a champion AUROC of about
0.683 on the held-out stays, while the champion scores 0.713 there. The network's own AUROC, slope and O/E do not depend on the comparator; the gate
result, the gain and the blends do. Treat those as unknown until the runs are judged again with `run_challenger.py --expect-champion-auroc`.

DRG and MDC codes are assigned at billing, so the 464-feature results do not describe a model that could run at discharge.

To close the gap, add for each row: run label, package version and commit, cohort and hold-out definition, comparator, and interval.
