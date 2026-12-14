# C501 status: deep-model comparison report (re-judge)

**Status: Executed, not reviewed.** C501 ran to completion on the maintainer's machine on 2026-12-14 (UTC). The rendered report
was not reviewed by anyone other than the maintainer's run report, and nothing was registered, promoted or uploaded. C501 is not
part of the shallow-models manuscript: deep models are a point of comparison only, and nothing from them enters the paper without
the maintainer's decision.

This file records what ran and what the comparison decided, with the headline held-out numbers only (totals over the pooled
held-out stays, as NEWS already reports for champion v1). The report, its ledger and every per-site value stay with the run.

## What ran

| Item | Value |
| --- | --- |
| Package | 0.50.0 (tag `v0.50.0`, `44f4d27`); report generator `scripts/render_deep_report.py` (PR 176) |
| Data | The frozen C380 frame (pre-cutoff training, held-out stays after the cutoff); not the C500 cohort, so the HbA1c defect found by C500 does not reach it |
| Judge | `run_challenger` schema-2 records: tree and study models with 3 seeds and blends; TabM and sequence networks on CPU, 1 seed, labelled untuned in the report |
| Run time | About 50 minutes, within the prompt's limit |
| Privacy | Report text scan: 0 hits. Its 8 figure images cannot be text-scanned and need a visual check before the report leaves the site |

## Outcome

| Question | Answer |
| --- | --- |
| Reproduces the earlier held-out results | Yes: all seven tree and study models within 0.001 AUROC of the 2026-12-09 results |
| Champion v1 held-out AUROC | 0.713 |
| Did a pre-named challenger pass the promotion gate against the champion? | No. XGBoost challenger 0.716 [0.708, 0.724], gain +0.003 [+0.001, +0.005]; TabM network 0.714, gain +0.001 [-0.002, +0.005]; sequence network 0.711, gain -0.002 [-0.006, +0.002] |
| Models that passed the gate | 5 of 20, all blends that include the champion (AUROC 0.716 to 0.718) |
| Champion changed? | No (champion v1 stays; nothing promoted) |
| Feature attribution for the registered blend `blend-seq-v2` | Skipped: only its full bundle is on the machine, and that bundle has already seen the held-out stays |
| Network results comparable with tuned GPU runs? | No: untuned single-seed CPU fits |

## Open

- Review of the report (tables, figures and text) by the maintainer, then, if it is to be shared, the figure check above.
- Attribution for `blend-seq-v2` needs its pre-cutoff bundle (`scripts/backfill_attribution.py`).
- Reviewer: not named. This record accepts nothing.
