# Lab mapping tables (PCORnet LAB_RESULT_CM)

Read by the PCORnet ETL in R (`etl_pcornet()`) and Python (`omop_etl.etl_pcornet`) since 0.50.0.

**`ucum_unit_variants.csv`**: spellings of `RESULT_UNIT` that are not UCUM codes, and the UCUM code each one means.
`RESULT_UNIT` is first matched to a UCUM `concept_code` exactly (UCUM is case-sensitive: `g` is gram and `G` gauss,
`s` is second and `S` siemens). Only when there is no exact match is the unit, upper-cased and trimmed, looked up in this
table. Nothing else is case-folded. A spelling whose meaning depends on case (`G`, `S`, `MS`, `MG` without a
denominator, and so on) must never be added. The UCUM concept is then taken from the loaded vocabulary; a code the
vocabulary lacks gives 0. `unit_source_value` always keeps the source text.

**`result_qual_values.csv`**: `RESULT_QUAL` values (upper-cased, trimmed) and the name of the standard SNOMED concept in
the Meas Value domain they mean. The concept id comes from the loaded vocabulary by that exact name; a name the vocabulary
lacks gives 0. PCORnet's `NI`, `UN`, `OT` and values not listed here (`INVALID`, `UNDETERMINED`, free text) give 0, with
the text kept in `value_source_value`.

The ETL prints how many lab rows have a unit or a qualitative result that mapped to no concept, with the most common
source values, so an unlisted spelling is seen. Add a spelling here only after checking what the source means by it;
both tables are reviewed with the ETL (validation/TEST_REGISTER.md, ET-08).
