"""Review 2026-12-13 F7 (Kyle's decision: ``define_study_cohort`` is the canonical study cohort; ``inst/cohorts/target_cohort.sql``
and ``target_cohort.circe.json`` are approximate portable versions).

Runs all three on the reviewer case file (``validation/fixtures/cohort_membership_cases.csv``, protocol settings without the
diabetes rule) and pins exactly where the portable versions differ, with the reason. A change to either side that adds or
removes a difference fails here and must update ``validation/phenotypes/readmission_study_cohort.md`` section 3.
"""

from __future__ import annotations

import warnings

import pytest

from test_cohort_membership_cases import SETTINGS, _cases, _cdm  # noqa: E402  (same CDM as CO-03)

from omop_etl.circe import execute_circe_cohort
from omop_etl.circe_definitions import target_cohort_circe
from omop_etl.cohort import define_study_cohort

# case -> why the portable versions (both) include it while the canonical cohort does not
BOTH_INCLUDE = {
    "C07": "age: year difference at discharge, not completed years at admission",
    "C09": "no length-of-stay rule",
    "C11": "no 365-day wash-in rule",
    "C14": "follow-up verified by the observation period end, not by a later record",
    "C16": "a death in the window verifies follow-up (the population estimand; canonical default is survivors)",
    "C22": "no transfer exclusion",
    "C23": "no 'still in hospital' (SH) exclusion",
}
CIRCE_ONLY = {"C13": "Circe has no discharge-disposition criterion: discharged dead without a death record stays"}
# included by all three, but with another index stay
OTHER_INDEX = {"C19": "no length-of-stay rule, so the earlier same-day stay is the index"}


@pytest.fixture(scope="module")
def cohorts():
    pytest.importorskip("sqlglot")
    from pathlib import Path

    from omop_etl.cohort_sql import run_cohort_sql

    cases = _cases()
    c = _cdm(cases)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        canon = {int(r.subject_id): str(r.cohort_start_date)[:10] for r in define_study_cohort(c, **SETTINGS).itertuples()}
    root = Path(__file__).resolve().parent.parent / "inst" / "cohorts"
    run_cohort_sql(c, root / "target_cohort.sql", target_cohort_id=1, cdm_database_schema="main", target_database_schema="main",
                   target_cohort_table="cohort", followup_days=30, min_age=18)
    sql = {int(a): str(b)[:10] for a, b in c.execute("SELECT subject_id, cohort_start_date FROM cohort WHERE cohort_definition_id = 1").fetchall()}
    circe = {int(r.subject_id): str(r.cohort_start_date)[:10] for r in execute_circe_cohort(c, target_cohort_circe()).itertuples()}
    ids = {i: case["case_id"] for i, case in enumerate(cases, start=1)}
    return ids, canon, sql, circe


def test_membership_differences_are_exactly_the_documented_ones(cohorts):
    ids, canon, sql, circe = cohorts
    name = lambda s: {ids[p] for p in s}  # noqa: E731
    assert name(set(sql) - set(canon)) == set(BOTH_INCLUDE)
    assert name(set(circe) - set(canon)) == set(BOTH_INCLUDE) | set(CIRCE_ONLY)
    assert not (set(canon) - set(sql)) and not (set(canon) - set(circe))  # portable versions never drop a canonical member


def test_index_date_is_discharge_in_the_portable_versions(cohorts):
    from datetime import date, timedelta

    ids, canon, sql, _ = cohorts
    for pid, start in canon.items():
        if ids[pid] in OTHER_INDEX:
            assert sql[pid] < start
            continue
        # canonical index = admission; portable index = discharge of the same stay (every case stay here lasts 4 days)
        assert date.fromisoformat(sql[pid]) == date.fromisoformat(start) + timedelta(days=4), ids[pid]
