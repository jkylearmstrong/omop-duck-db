"""Expected cohort membership, one person per rule edge (validation checklist M3a, section 2).

``validation/fixtures/cohort_membership_cases.csv`` is written for a reviewer: one row per case with the rule it checks, the
person's records and the expected result, derived from the documented rules of :func:`omop_etl.cohort.define_study_cohort`
(index stay, age, length of stay, wash-in, in-hospital death, transfer, still in hospital, verified follow-up, outcome window
(e, e + 30], earliest stay). This test builds the CDM from that file and checks every row; R runs the same file in
``tests/testthat/test-cohort-membership-cases.R``.

Settings: the study protocol's cohort (``omop_etl.study_run.PROTOCOL_COHORT_PARAMS``) without the diabetes requirement and the
metformin-only exclusion (tested in ``tests/test_circe_definitions.py`` and ``tests/test_define_study_cohort.py``), and with the
earliest eligible stay instead of the seeded random draw, so the index is known in advance.

Visits are ``concept:start:end[:discharged_to_concept_id[:discharged_to_source_value]]``, separated by ``;``."""

from __future__ import annotations

import csv
import warnings
from pathlib import Path

import duckdb
import pytest
from omop_etl import build_schema
from omop_etl.cohort import define_study_cohort
from omop_etl.study_run import PROTOCOL_COHORT_PARAMS

CASES = Path(__file__).resolve().parent.parent / "validation" / "fixtures" / "cohort_membership_cases.csv"
SETTINGS = {**PROTOCOL_COHORT_PARAMS, "require_diabetes": False, "exclude_metformin_only_prediabetes_pcos": False,
            "sample_stay_rule": "earliest", "materialise": False}


def _cases() -> list[dict]:
    with open(CASES, newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def _cdm(cases: list[dict]) -> duckdb.DuckDBPyConnection:
    c = duckdb.connect()
    build_schema(c)
    vid = 0
    for pid, case in enumerate(cases, start=1):
        y, m, d = (int(x) for x in case["birth_date"].split("-"))
        c.execute("INSERT INTO person (person_id, gender_concept_id, year_of_birth, month_of_birth, day_of_birth, race_concept_id, "
                  f"ethnicity_concept_id) VALUES ({pid}, 8507, {y}, {m}, {d}, 8527, 38003564)")
        c.execute("INSERT INTO observation_period (observation_period_id, person_id, observation_period_start_date, "
                  f"observation_period_end_date, period_type_concept_id) VALUES ({pid}, {pid}, DATE '{case['obs_start']}', "
                  "DATE '2020-12-31', 32817)")
        for v in case["visits"].split(";"):
            parts = v.split(":")
            vid += 1
            disch = parts[3] if len(parts) > 3 else "NULL"
            disch_src = f"'{parts[4]}'" if len(parts) > 4 else "NULL"
            c.execute("INSERT INTO visit_occurrence (visit_occurrence_id, person_id, visit_concept_id, visit_start_date, visit_end_date, "
                      f"visit_type_concept_id, discharged_to_concept_id, discharged_to_source_value) VALUES ({vid}, {pid}, {parts[0]}, "
                      f"DATE '{parts[1]}', DATE '{parts[2]}', 32827, {disch}, {disch_src})")
        if case["death_date"]:
            c.execute(f"INSERT INTO death (person_id, death_date, death_type_concept_id) VALUES ({pid}, DATE '{case['death_date']}', 32817)")
        if case["evidence_date"]:
            c.execute("INSERT INTO measurement (measurement_id, person_id, measurement_concept_id, measurement_date, "
                      f"measurement_type_concept_id) VALUES ({pid}, {pid}, 3004249, DATE '{case['evidence_date']}', 32817)")
    return c


@pytest.fixture(scope="module")
def result():
    cases = _cases()
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message=".*observation periods end on.*")  # one shared end date, by design
        df = define_study_cohort(_cdm(cases), **SETTINGS)
    return cases, {int(r.subject_id): r for r in df.itertuples()}


def test_case_file_is_well_formed():
    cases = _cases()
    assert len({c["case_id"] for c in cases}) == len(cases)
    for c in cases:
        assert c["expected_included"] in {"0", "1"}
        assert bool(c["expected_index_start"]) == (c["expected_included"] == "1"), c["case_id"]
        assert bool(c["expected_outcome_date"]) == (c["expected_outcome"] == "1"), c["case_id"]


@pytest.mark.parametrize("case_id", [c["case_id"] for c in _cases()])
def test_expected_membership(result, case_id):
    cases, rows = result
    pid = next(i for i, c in enumerate(cases, start=1) if c["case_id"] == case_id)
    case = cases[pid - 1]
    if case["expected_included"] == "0":
        assert pid not in rows, f"{case_id}: {case['what_it_checks']}"
        return
    assert pid in rows, f"{case_id}: {case['what_it_checks']}"
    row = rows[pid]
    assert str(row.cohort_start_date)[:10] == case["expected_index_start"], case_id
    assert int(row.outcome_flag) == int(case["expected_outcome"]), case_id
    got_date = "" if row.outcome_date is None or str(row.outcome_date) in {"NaT", "None", "nan"} else str(row.outcome_date)[:10]
    assert got_date == case["expected_outcome_date"], case_id
