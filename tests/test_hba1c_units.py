"""Review 2026-12-13 (second review), finding 4: the diabetes phenotype compared every HbA1c result with 6.5 whatever its unit.

LOINC 59261-8 (concept 40762352) is the IFCC result in mmol/mol, so 48 mmol/mol (= 6.5 %) and 40 mmol/mol (= 5.8 %) both
passed "value >= 6.5". Values are now put on the NGSP % scale before the threshold:

* unit % (concept 8554, or unit text starting with "%" or "percent"): as recorded;
* unit mmol/mol (concept 9579, or that text): NGSP % = 0.09148 * IFCC + 2.152 (the IFCC-NGSP master equation, as in
  ``measurement_filter.DEFAULT_UNIT_RULES``);
* any other recorded unit (g/dL, mg/g, mmol/L, ...): not convertible without total haemoglobin, so not used;
* no unit: 59261-8 is read as mmol/mol (the unit its LOINC code fixes); every other listed code as %, as before, but only
  within the plausible NGSP range (<= 20 %): a unitless 48 is no longer read as 48 %.

R side: ``tests/testthat/test-hba1c-units.R``. Clinical review of these rules is still needed (validation checklist).
"""

from __future__ import annotations

import duckdb
import pytest

from omop_etl import build_ederri_diabetes_cohort, build_schema

IFCC = 40762352       # LOINC 59261-8, mmol/mol
NGSP = 3004410        # LOINC 4548-4, %
MASS_VOL = 3034639    # LOINC 41995-2, mass/volume
PCT, MMOL_MOL, G_DL = 8554, 9579, 8713


def _cohort(rows: list[tuple[int, int, float, int | None, str | None, str | None]]) -> list[int]:
    """rows: (person_id, concept_id, value, unit_concept_id, unit_source_value, measurement_source_value)."""
    c = duckdb.connect()
    build_schema(c)
    for pid, cid, val, ucid, usv, msv in rows:
        c.execute("INSERT INTO person (person_id, gender_concept_id, year_of_birth, race_concept_id, ethnicity_concept_id) "
                  "VALUES (?, 8507, 1960, 0, 0)", [pid])
        c.execute("INSERT INTO observation_period (observation_period_id, person_id, observation_period_start_date, "
                  "observation_period_end_date, period_type_concept_id) VALUES (?, ?, DATE '2015-01-01', DATE '2022-01-01', 0)",
                  [pid, pid])
        c.execute("INSERT INTO visit_occurrence (visit_occurrence_id, person_id, visit_concept_id, visit_start_date, visit_end_date, "
                  "visit_type_concept_id) VALUES (?, ?, 9201, DATE '2020-03-01', DATE '2020-03-05', 0)", [pid, pid])
        c.execute("INSERT INTO measurement (measurement_id, person_id, measurement_concept_id, measurement_date, value_as_number, "
                  "measurement_type_concept_id, unit_concept_id, unit_source_value, measurement_source_value) "
                  "VALUES (?, ?, ?, DATE '2020-01-01', ?, 0, ?, ?, ?)", [pid, pid, cid, val, ucid, usv, msv])
    return sorted(int(x) for x in build_ederri_diabetes_cohort(c)["subject_id"])


def test_equivalent_percent_and_mmol_mol_results_classify_the_same():
    # 6.5 % = 48 mmol/mol (master equation: 0.09148 * 48 + 2.152 = 6.543); 6.0 % ~ 42 mmol/mol; 5.8 % ~ 40 mmol/mol
    rows = [
        (1, NGSP, 6.5, PCT, "%", None),
        (2, IFCC, 48.0, MMOL_MOL, "mmol/mol", None),
        (3, NGSP, 6.0, PCT, "%", None),
        (4, IFCC, 42.0, MMOL_MOL, "mmol/mol", None),
        (5, IFCC, 40.0, MMOL_MOL, "mmol/mol", None),
    ]
    assert _cohort(rows) == [1, 2]


def test_mmol_mol_by_unit_text_or_by_code_alone():
    rows = [
        (1, IFCC, 40.0, 0, "mmol/mol", None),        # unit text only
        (2, IFCC, 40.0, None, None, None),           # no unit: 59261-8 fixes mmol/mol
        (3, 0, 40.0, None, None, "59261-8"),         # source code only, no unit
        (4, IFCC, 53.0, None, None, None),           # 53 mmol/mol = 7.0 %
        (5, NGSP, 40.0, MMOL_MOL, None, None),       # a % code reported in mmol/mol: the recorded unit wins
    ]
    assert _cohort(rows) == [4]


def test_unconvertible_units_are_not_used():
    rows = [
        (1, MASS_VOL, 7.0, G_DL, "g/dL", None),
        (2, NGSP, 7.0, 0, "mg/g", None),
        (3, NGSP, 7.0, PCT, "%", None),
    ]
    assert _cohort(rows) == [3]


def test_unitless_values_keep_the_legacy_reading_only_in_the_plausible_percent_range():
    rows = [
        (1, NGSP, 7.0, None, None, None),            # unitless 7.0 on a % code: 7 %, as before
        (2, NGSP, 48.0, 0, "", None),                # unitless 48 is not 48 %
        (3, MASS_VOL, 7.0, None, None, None),        # the SAS extraction's codes, unitless: as before
        (4, 0, 7.2, None, None, "HbA1c"),            # source text only
    ]
    assert _cohort(rows) == [1, 3, 4]


def test_percent_unit_text_variants():
    rows = [
        (1, NGSP, 6.6, 0, "% of total Hgb", None),
        (2, NGSP, 6.6, 0, "PERCENT", None),
        (3, NGSP, 6.4, 0, "%", None),
    ]
    assert _cohort(rows) == [1, 2]


# PCORnet null codes in unit_source_value (C500 follow-up to F4): NI and UN mean no unit was recorded and are read as a blank
# unit; OT (other) is read as blank only up to 20, above which the value is still not used. Before this fix all three counted
# as "another recorded unit", so an HbA1c of 6.5-20 with one of these codes was dropped (fewer cohort members than 0.37.2).

@pytest.mark.parametrize("code", ["NI", "UN", "ni", " UN "])
def test_ni_and_un_units_are_read_as_no_unit(code):
    rows = [
        (1, NGSP, 7.0, 0, code, None),               # 7.0 with NI/UN: 7 %
        (2, NGSP, 19.5, None, code, None),           # up to 20: still %
        (3, NGSP, 6.4, 0, code, None),               # below threshold
        (4, NGSP, 48.0, 0, code, None),              # like a blank unit: 48 is not 48 %
        (5, IFCC, 53.0, 0, code, None),              # like a blank unit: 59261-8 read as mmol/mol (53 = 7.0 %)
    ]
    assert _cohort(rows) == [1, 2, 5]


def test_ot_unit_is_read_as_no_unit_only_up_to_20():
    rows = [
        (1, NGSP, 6.5, 0, "OT", None),               # 6.5 % with OT: used
        (2, NGSP, 20.0, 0, "OT", None),              # boundary: used
        (3, NGSP, 20.5, 0, "OT", None),              # above 20: not used
        (4, IFCC, 53.0, 0, "OT", None),              # above 20 on the mmol/mol code: still not used
        (5, NGSP, 6.4, 0, "OT", None),
    ]
    assert _cohort(rows) == [1, 2]


def test_null_codes_do_not_override_a_recorded_percent_or_mmol_mol_unit():
    rows = [
        (1, NGSP, 7.0, PCT, "NI", None),             # unit concept % wins
        (2, IFCC, 53.0, MMOL_MOL, "OT", None),       # unit concept mmol/mol wins: 7.0 %
        (3, NGSP, 7.0, 0, "NIL", None),              # not a null code: another unit, not used
    ]
    assert _cohort(rows) == [1, 2]
