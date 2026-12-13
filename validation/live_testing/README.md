# Live-testing record templates

**Status: Proposed.** Blank templates for the items of [`LIVE_TESTING_ACCEPTANCE.md`](../LIVE_TESTING_ACCEPTANCE.md) that have no
script of their own. Copy a template, fill it in after the run, and keep it where the rules below allow. A filled record is
evidence only when it comes from a live run; nothing here is a result.

Rules for every record:

- Totals across sites, yes/no answers, ranges and synthetic numbers only. No site names, site letters linked to counts, hostnames,
  usernames or per-site counts. Anything finer stays at the site.
- Every record names its run label, date, package version and git commit, and the vocabulary version, so it can be tied to the
  run that made it.
- A person is named only by that person. Where a role is not filled, the record says "to be named"; it is never filled by
  inference.

| Item | How the evidence is made | Record |
|---|---|---|
| LT-01 | `scripts/validation/site_etl_audit.py` (C502), then a package ETL build at a site | Script output |
| LT-02 | A federated exchange of bundles; the pooling attempt | [LT-02_federation_record.md](LT-02_federation_record.md) |
| LT-03 | `scripts/validation/visit_type_reconciliation.py` (C500) | Script output |
| LT-04 | C500 (a); `scripts/validation/cohort_path_comparison.py` (C502) (b) | Script output |
| LT-05 | `extract_charlson_index()` with `code_table = "hierarchy"` and with the Quan ICD lists on the same data | [LT-05_charlson_agreement_record.md](LT-05_charlson_agreement_record.md) |
| LT-06 | `scripts/validation/site_dqd.py` (C502) | Script output |
| LT-07 | Clinical review of the phenotypes used in live testing | [LT-07_clinical_review_index.md](LT-07_clinical_review_index.md), one [review record](../CLINICAL_REVIEW_RECORD_TEMPLATE.md) per phenotype |
| LT-08 | `build_drug_era()` and the OHDSI era script on the same exposures | [LT-08_drug_era_comparison_record.md](LT-08_drug_era_comparison_record.md) |
| LT-09 | Each site's package ETL build | [LT-09_site_operations_record.md](LT-09_site_operations_record.md) |
| LT-10 | Real exploratory sessions with OMCP or `read_only_query` | [LT-10_omcp_session_log.md](LT-10_omcp_session_log.md) |
| LT-11 | Every defect found in live testing | [LT-11_defect_log.md](LT-11_defect_log.md) |
