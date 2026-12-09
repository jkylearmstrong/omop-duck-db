# DataQualityDashboard concept-level reference table

`OMOP_CDMv5.4_Concept_Level.csv` is copied unchanged from the OHDSI
[DataQualityDashboard](https://github.com/OHDSI/DataQualityDashboard)
R package, version 2.9.1 (tag `v2.9.1`, file `inst/csv/OMOP_CDMv5.4_Concept_Level.csv`).
`source.json` records the exact URL and the file's SHA-256; a test fails if the
bundled file and that record disagree.

DataQualityDashboard is licensed under the Apache License, Version 2.0
(copyright the OHDSI DataQualityDashboard authors). A copy of that licence is in
`LICENSE-Apache-2.0.txt` next to this file. The rest of omop-duck-db keeps its own
licence; only this table is Apache-2.0.

## What the package reads from it

`run_dqd_catalog()` (R and Python) runs three of DQD's concept-level checks from
this table, with DQD's per-concept thresholds:

| Check | Rows used | Table and field |
|---|---|---|
| `plausibleGender` | rows with `plausibleGender` set (Male / Female) | `condition_occurrence.condition_concept_id`, `procedure_occurrence.procedure_concept_id` |
| `plausibleGenderUseDescendants` | rows with `plausibleGenderUseDescendants` set; `conceptId` is a list of ancestors, expanded through `concept_ancestor` | same |
| `plausibleUnitConceptIds` | rows with `plausibleUnitConceptIdsThreshold` set (DQD's own filter); `-1` means the only plausible unit is "no unit" | `measurement.measurement_concept_id` |

The other columns (per-concept `plausibleValueLow/High`, `isTemporallyConstant`,
`validPrevalenceLow/High`) are not run: DQD 2.9.1 does not run them either for
CDM 5.4.

These pairings are curated knowledge kept by the DQD maintainers; they cannot be
derived from `concept` or `concept_ancestor`. They change between DQD releases.

## Refreshing

```
python scripts/refresh_dqd_concept_level.py --tag v2.9.1        # re-download and check the recorded hash
python scripts/refresh_dqd_concept_level.py --tag v2.10.0 --write  # move to a newer DQD release
```

`--write` replaces the CSV, rewrites `source.json` and prints how many rows each
check gained or lost. After a refresh, re-run the official DQD on the planted
fixture (`.github/workflows/dqd-official.yml`) and update the golden counts.
