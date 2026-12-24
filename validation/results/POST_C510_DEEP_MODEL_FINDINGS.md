# Deep-model and transport findings after C510

**The deep-model track is frozen since 2026-12-24** (decision and reasons under run D15).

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
| Do the gains change who should be followed up after discharge? | Not shown: at unseen sites the PPV in the riskiest 10% rises by 0.8 points (-0.3 to 1.7) with XGBoost and its extra features, below the 1 point set in advance (run D15, below) |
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

## Run D12r (2026-12-24): how many local stays does a new site need to recalibrate?

**Can a new site fix the risk level with 50 to 200 of its own stays? No. Updates on so few stays usually made it worse.** (D12r is a different run from D12
above; both were made on the same day.)

Package 0.52.0 development version, commit 0ee49cb, 15 seconds, `scripts/recalibrate_left_out_sites.py`. No model was fitted: it uses run D09's stored risks,
each from a model that never saw the stay's site. Local stays were drawn 1,000 times per site from those admitted in the first 180 days after 2021-08-01, and
each update was judged on the site's stays admitted at least 45 days after that. All five sites were judged. Before any update, observed / expected (O/E) ran from 0.88 to
1.50 for XGBoost with the extra features (450 features, the settings of `xgb-ef-discharge-v4`), with four of five sites inside 0.80 to 1.25.
(Run D09 gives 0.92 to 1.41 for the same stored risks because it judges all held-out stays; here only the later ones count.)

Intercept update of XGBoost, the comparison named in advance:

| Local stays | O/E range removed (middle 95% of draws) | O/E one site can expect | Inside 0.80 to 1.25 | Worse than no update |
| --- | --- | --- | --- | --- |
| 50 | -100% (-303% to 30%) | 0.54 to 4.31 | 41% | 97% |
| 100 | -43% (-198% to 49%) | 0.63 to 2.43 | 52% | 91% |
| 200 | -4% (-98% to 58%) | 0.71 to 1.80 | 63% | 77% |
| 500 | 26% (-39% to 72%) | 0.79 to 1.53 | 79% | 47% |
| 1,000 | 39% (-5% to 75%) | 0.83 to 1.38 | 87% | 22% |
| All of the 180 days, one fit | 54% | range over sites 0.94 to 1.20 | 5 of 5 sites | no |

A negative share means the update widened the range. "Worse" compares the mean absolute log O/E over the five sites.

- **The rule set in advance was not met at any size tested.** It asked for a worse result in at most 5% of draws and O/E inside 0.80 to 1.25 in at least 90%. With 1,000 stays XGBoost reached 22% and
  87%, and the champion's configuration (site left out) 4% and 88%.
- **Platt scaling adds nothing here** (secondary). It gives the same O/E as the intercept update and, with 50 stays, reversed the ranking in 8% of site draws (mean AUROC 0.713
  to 0.679). XGBoost's slope at unseen sites was already 1.04 (0.92 to 1.28 over sites).
- **Shrinking the update makes small samples harmless, not useful** (secondary): with 50 to 200 stays it removed 3% to 9% of the range.
- **AUROC does not depend on the update.** A shift cannot change a site's ranking, so flagging a fixed share of the riskiest stays needs no recalibration.

What this suggests for a new site: do not update on fewer than about 500 stays; collect six months of stays with known outcomes, and at least 1,000, then update the intercept only and
check O/E on later stays. That is where updating starts to help in most draws, not where it becomes safe. Outcomes are complete only 30 days after discharge, so six months
of stays take more than seven months on the calendar; the run left 45 days between the local and the later stays for this. Until then use the ranking, not the risk values or fixed risk cut-offs.

Limits: the draws cover which local stays a site has, not the later stays or the choice of five sites. The "all" row is a single fit, so its 5 of 5 has no
interval. One site accounts for the upper end of the range before the update.

## Run D15 (2026-12-24): do the deep models change decisions?

**What did we ask?** Whether a gain of about 0.01 AUROC changes who is followed up after discharge, and whether it is worth its cost.
**What did we find?** No model met the rule set before the run.

- **At sites the model never saw**, flagging the riskiest 10% of stays with XGBoost and its extra features found 0.8 more readmissions per 100 flagged stays than the champion's
  configuration. The interval (0.3 fewer to 1.7 more) includes no gain.
- **The equal mean of three models does not justify itself.** At unseen sites it was no better than XGBoost alone (0.4 fewer per 100 flagged, 1.3 fewer to 0.7 more), its
  net benefit was lower, and it takes 18 times as long to score.
- **What now?** Champion v1 stays. XGBoost with the extra features stays a registered challenger. Nothing is promoted. The deep-model track is frozen (below).

Package 0.52.0 development version, commit c9e6b04, `scripts/compare_decision_utility.py`. Same cohort, cutoff and 45,440 held-out stays as D08 and D09 (9.6% readmitted), using
their stored scores. The rule: PPV among the riskiest 10% at least 1 point better, with its 95% interval above 0. The two comparisons named in advance are marked; the
others are exploratory. Intervals resample stays, not sites.

### Who is flagged?

| Riskiest 10% flagged | PPV | PPV difference, points (95% interval) | Rule |
| --- | --- | --- | --- |
| **Left-out sites**, each site flags its own 10% | | | |
| Champion's configuration | 26.4% | reference | |
| XGBoost with the extra features (named in advance) | 27.3% | 0.8 (-0.3 to 1.7) | not met |
| Equal mean, against the champion's configuration | 26.9% | 0.5 (-0.8 to 1.8) | not met |
| Equal mean, against XGBoost (named in advance) | 26.9% | -0.4 (-1.3 to 0.7) | not met |
| **Later stays**, sites seen in training | | | |
| Champion | 27.3% | reference | |
| XGBoost with the extra features | 27.9% | 0.6 (0.0 to 1.5) | not met |
| Equal mean, against the champion | 28.2% | 0.9 (0.1 to 1.8) | not met |
| Equal mean, against XGBoost | 28.2% | 0.2 (-0.5 to 0.8) | not met |

- **The lists do change, the yield hardly does.** At left-out sites XGBoost and the champion's configuration flag 77% of the same stays. Of the stays only one of them flags, 20.1%
  (XGBoost) and 17.8% (champion's configuration) are readmitted.
- **More capacity helps a little.** At 20% flagged, XGBoost's PPV at left-out sites is 0.8 points better (0.2 to 1.3). At 5% there is no difference (-0.2, -2.0 to 1.5).
- **Net benefit at left-out sites.** Against the champion's configuration, per 1,000 stays, XGBoost gains 1.9 (0.6 to 3.2) at a risk threshold of 10%, 1.7 (0.4 to 3.1) at 15%
  and 0.1 (-1.0 to 1.2) at 20%. The equal mean is worse than XGBoost by 2.5 (1.0 to 4.1) at 10% and 2.0 (0.5 to 3.4) at 15%: its risks are poorly calibrated there.
- **What this does not show.** The interval of the main comparison is about 2 points wide, so a real gain of 1 point is not ruled out.

### Does the gain depend on the random seeds?

Little, once five seeds are averaged. The models were fitted again with every seed kept, and gave the stored AUROCs within 0.0001. Later stays, gain over the champion:

| Model | Gain, five seeds averaged | 95% interval, stays | 95% interval, stays and seeds | Gain of a single seed, mean (range) |
| --- | --- | --- | --- | --- |
| Equal mean | 0.014 | 0.010 to 0.018 | 0.010 to 0.018 | 0.012 (0.011 to 0.014) |
| TabM | 0.011 | 0.007 to 0.015 | 0.007 to 0.015 | 0.009 (0.006 to 0.011) |
| XGBoost | 0.010 | 0.007 to 0.013 | 0.007 to 0.013 | 0.007 (0.007 to 0.008) |
| Sequence network | 0.006 | 0.002 to 0.011 | 0.001 to 0.011 | -0.002 (-0.004 to 0.001) |

Averaging does part of the work: a single sequence network is no better than the champion. The champion is one fit, and refitting it moves its AUROC by about 0.003 (run D12), which
these intervals do not include.

### Are the risks right in each patient group?

At left-out sites, after each site's overall level is corrected, observed / expected should be between 0.80 and 1.25. XGBoost with the extra features:

| Group | Share of stays | O/E as scored | O/E, level corrected (95% interval) |
| --- | --- | --- | --- |
| Women | 50% | 1.07 | 0.98 (0.96 to 1.01) |
| Men | 50% | 1.10 | 1.01 (0.99 to 1.04) |
| Age up to 45 | 11% | 1.14 | 1.05 (0.96 to 1.15) |
| Age 46 to 65 | 34% | 1.07 | 1.00 (0.96 to 1.03) |
| Age 66 to 80 | 39% | 1.08 | 1.00 (0.97 to 1.03) |
| Age over 80 | 15% | 1.08 | 0.98 (0.92 to 1.04) |
| Race 8527 | 73% | 1.11 | 1.01 (1.00 to 1.03) |
| Race 8516 | 19% | 0.99 | 0.96 (0.90 to 1.01) |
| Race 0 (not recorded) | 6% | 1.08 | 1.04 (0.93 to 1.15) |
| **Race 8515** | 1% | 0.80 | **0.76 (0.53 to 0.98), outside** |
| Payer Medicare | 26% | 1.25 | 1.00 (0.97 to 1.03) |
| Payer private | 5% | 1.19 | 1.00 (0.87 to 1.12) |
| Payer Medicaid | 3% | 1.39 | 1.08 (0.94 to 1.25) |
| Payer missing | 63% | 1.00 | 1.00 (0.98 to 1.01) |
| Admission source: inpatient facility | 4% | 0.94 | 1.01 (0.87 to 1.15) |
| Admission source missing | 68% | 1.16 | 0.99 (0.98 to 1.00) |

- **The condition is not met for `race_concept_id` 8515.** The risk is overestimated there, as run D10 found for champion v1. The champion's configuration has the same
  fault at left-out sites (0.76, 0.53 to 0.98), so this is not a reason to prefer either model. It should be checked before any site acts on risk values in this group.
- **Payer groups differ mainly because their sites differ**: correcting the site's level removes most of the gap.
- **Payer and admission source are missing for about two thirds of the stays**, so these checks are weak. Eight small or single-site groups are hidden.
- **Sex and age: the condition is met in every group** (run D15b, 2026-12-24, commit 5bb3e4a, same scores; all other results equal D15's).
- **The youngest patients are underestimated by the champion.** On later stays its O/E up to age 45 is 1.17 (1.06 to 1.28). XGBoost with the extra features has 1.11
  (1.01 to 1.22) and the equal mean 1.05 (0.95 to 1.15).
- **Ranking is weakest over age 80.** XGBoost's AUROC there is 0.644 at left-out sites and 0.654 on later stays, against 0.634 for the champion's configuration and
  0.645 for the champion.

**Why sex and age came later.** D15 looked for columns named `sex` and `age`; the study frame has `female` and `age_at_index`. The promotion gates of earlier runs used the
same lookup, so by default their subgroup check covered race only. PR 243 fixes this. D15b repeated the missing part on later stays, with conditions named before it ran: O/E
as scored between 0.80 and 1.25, and an AUROC at most 0.02 below the champion's. XGBoost and the equal mean meet both in every sex and age group (O/E 0.96 to 1.11, AUROC above
the champion's in each). Other models that passed a gate earlier, such as TabM alone, were not checked again.

D15b printed the age bands as `<45`, `45-64`, `65-79` and `80+`, but put ages 45, 65 and 80 in the band below. The table names the bands as they were computed. The code now
follows the labels; the results were not computed again.

### What does each model cost?

| | Champion | XGBoost with the extra features | Equal mean |
| --- | --- | --- | --- |
| Inputs | 96 features | 450 features | 450 features and daily tokens |
| Models to fit | 1 | 5 | 15 |
| Fitting time | 4 s | 65 s | 310 s, networks on a GPU |
| Scoring 1,000 stays on the CPU | 4 ms | 19 ms | 344 ms |
| Size on disk | 2 MB | 6 MB | 25 MB |

Tuning, reading the data and building the inputs are not included. None of the models needs a GPU for scoring. For a new site the real cost is likely the inputs: 354 extra
features, and for the equal mean also the daily tokens.

### Decision: the deep-model track is frozen

Decided by the maintainer on 2026-12-24.

- **No more** testing of new architectures on this hold-out. It has judged more than 200 models, so another small gain would say little.
- **Kept:** champion v1 as champion, XGBoost with the extra features as the registered challenger, and the code as experimental.
- **Finished:** the sex and age check above was the last open item.
- **Reopened** only for evidence this hold-out cannot give: a sister site scoring both models on its own later stays, or a silent run on new admissions with
  outcomes awaited. The same rule should be fixed in advance there: PPV at that site's real follow-up capacity.

DRG and MDC codes are assigned at billing, so the 464-feature results do not describe a model that could run at discharge.

To close the gap, add for each row: run label, package version and commit, cohort and hold-out definition, comparator, and interval.
