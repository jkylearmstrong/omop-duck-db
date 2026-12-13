# LT-09 record: site-scale build and operations (template)

One row per site build is kept at the site. Here: ranges across sites and the list of operational problems, without saying which
site met which problem.

| Field | Value |
|---|---|
| Run label, date | |
| Package version and git commit | |
| DuckDB version | |
| Number of sites that built | |

## Ranges across sites

| Measure | Smallest | Largest |
|---|---|---|
| ETL wall time (minutes) | | |
| Peak memory (GB) | | |
| DuckDB file size (GB) | | |
| Machine cores and memory (as "cores / GB") | | |

## Operational problems met

| Problem (for example vocabulary attach, container resources, r-universe install lag) | Time lost (hours, rounded) | Fix | Issue or note |
|---|---|---|---|
| | | | |

## Scoring

Outcome: as predicted / surprise / not run. Prediction: workable but noticeable at the largest site, and at least one rough edge
that costs someone an afternoon. Surprise: no operational friction at any site.
