# LT-08 record: drug eras vs the OHDSI era script (template)

`build_drug_era()` and the OHDSI drug-era script run on the same real drug exposures. Per-site results stay at the site; only
totals across sites come here. See [KNOWN_LIMITATIONS](../KNOWN_LIMITATIONS.md) for why `gap_days` is 11 here and 12 there.

| Field | Value |
|---|---|
| Run label, date | |
| Package version and git commit | |
| OHDSI era script and version (name, commit or release) | |
| Vocabulary version | |
| Number of sites | |
| Persistence window (days) used by both | |

## Comparison (totals across sites)

| Measure | Total |
|---|---|
| Eras from `build_drug_era()` | |
| Eras from the OHDSI script | |
| Eras identical (person, ingredient, start, end, exposure count) | |
| Eras equal except `gap_days`, differing by exactly one day per gap | |
| Any other difference (must be zero or explained below) | |

## Other differences

For each kind of other difference: what it is, how many eras (total), and its explanation, or "unexplained".

## Scoring

Outcome: as predicted / surprise / not run. Prediction: a small systematic difference of one day per gap. Surprise: exact
agreement (would suggest the comparison did not run). Register row: ET-10.
