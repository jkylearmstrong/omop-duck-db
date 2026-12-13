# LT-10 record: OMCP and read_only_query on real exploratory sessions (template)

The queries themselves stay at the site. This summary carries only counts of queries and the patterns found, never a result or a
count of people. See the [threat model](../OMCP_THREAT_MODEL.md).

| Field | Value |
|---|---|
| Run label, date range | |
| Package version and git commit | |
| Number of sites, number of sessions | |
| Transport (stdio, loopback HTTP, remote HTTP with token) | |

## Summary

| Measure | Value |
|---|---|
| Queries run | |
| Queries with at least one suppressed cell | |
| Share with a suppressed cell (1-decimal %) | |
| Queries refused by the checker | |
| Results judged disclosure-relevant | |

## Disclosure-relevant results

For each: the query pattern in general form (no table values, no counts), why it was judged disclosure-relevant, who judged it
(by role), and the adversarial test added for it (PR-01..PR-03 or a new register row).

## Scoring

Outcome: as predicted / surprise / not run. Prediction: suppression fires routinely; the documented residuals stay theoretical.
Surprise: a disclosure-relevant result from an ordinary query.
