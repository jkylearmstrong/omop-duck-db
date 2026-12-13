# LT-05 record: Charlson from the vocabulary hierarchy vs the Quan ICD lists (template)

Both definitions run on the same real data at each site: `extract_charlson_index(code_table = "hierarchy")` and the default Quan
ICD lists, with the same cohort, index dates and look-back. Per-site tables stay at the site; only the totals below come here.

| Field | Value |
|---|---|
| Run label, date | |
| Package version and git commit | |
| Vocabulary version | |
| Number of sites | |
| People compared (total across sites) | |
| Look-back and index definition | |

## Agreement by category (totals across sites)

Cells under 11 are written as "<11". Kappa or percent agreement, as stated in the header.

| Category | Flagged by both | Hierarchy only | ICD only | Neither | Agreement |
|---|---|---|---|---|---|
| Myocardial infarction | | | | | |
| Congestive heart failure | | | | | |
| Peripheral vascular disease | | | | | |
| Cerebrovascular disease | | | | | |
| Dementia | | | | | |
| Chronic pulmonary disease | | | | | |
| Rheumatic disease | | | | | |
| Peptic ulcer disease | | | | | |
| Mild liver disease | | | | | |
| Diabetes without complications | | | | | |
| Diabetes with complications | | | | | |
| Hemiplegia or paraplegia | | | | | |
| Renal disease | | | | | |
| Any malignancy | | | | | |
| Moderate or severe liver disease | | | | | |
| Metastatic solid tumour | | | | | |
| AIDS/HIV | | | | | |
| Total score equal (people) | | | | | |

## Largest disagreements

For the three categories with the lowest agreement: the codes (concept ids and names, or ICD codes) behind most of the
disagreement, with counts only as totals across sites. Name the category nobody flagged in advance, if any.

## Scoring

Outcome: as predicted / surprise / not run. Prediction: high agreement overall, disagreement concentrated in metastatic cancer and
any category whose hierarchy definition is broader. Surprise: disagreement in a category nobody flagged. Register row: CO-02.
