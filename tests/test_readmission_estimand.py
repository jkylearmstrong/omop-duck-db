"""Review 2026-12-13 F5 (Kyle's decision: survivors stay the default, population mode is opt-in).

``define_study_cohort(readmission_estimand="survivors")`` (default, unchanged): a patient who dies within the readmission
window without another record has no verified follow-up and leaves the cohort, so readmission is estimated among 30-day
survivors. ``readmission_estimand="population"``: such a death completes follow-up (the competing event was observed), so the
patient stays with ``outcome_flag = 0`` and ``prepare_competing_risks_data`` gives them status 2. Before this option a
``followup_evidence`` including ``"death"`` only counted deaths on or after day 30, so it did not do this (KNOWN_LIMITATIONS
said it did). R side: ``tests/testthat/test-readmission-estimand.R``.
"""

from __future__ import annotations

import duckdb
import pytest

from omop_etl import build_schema
from omop_etl.cohort import define_study_cohort


def _cdm() -> duckdb.DuckDBPyConnection:
    c = duckdb.connect()
    build_schema(c)
    # 1: dies day 20 after discharge, no other record; 2: readmitted day 10; 3: record on day 40 (followed, no event);
    # 4: no record at all (lost); 5: dies day 45 (after the window)
    for pid in range(1, 6):
        c.execute("INSERT INTO person (person_id, gender_concept_id, year_of_birth, race_concept_id, ethnicity_concept_id) "
                  "VALUES (?, 8507, 1960, 0, 0)", [pid])
        c.execute("INSERT INTO observation_period (observation_period_id, person_id, observation_period_start_date, "
                  "observation_period_end_date, period_type_concept_id) VALUES (?, ?, DATE '2015-01-01', DATE '2020-12-31', 0)",
                  [pid, pid])
        c.execute("INSERT INTO visit_occurrence (visit_occurrence_id, person_id, visit_concept_id, visit_start_date, visit_end_date, "
                  "visit_type_concept_id) VALUES (?, ?, 9201, DATE '2020-03-01', DATE '2020-03-05', 0)", [pid, pid])
    c.execute("INSERT INTO death (person_id, death_date, death_type_concept_id) VALUES (1, DATE '2020-03-25', 0), (5, DATE '2020-04-19', 0)")
    c.execute("INSERT INTO visit_occurrence (visit_occurrence_id, person_id, visit_concept_id, visit_start_date, visit_end_date, "
              "visit_type_concept_id) VALUES (20, 2, 9201, DATE '2020-03-15', DATE '2020-03-18', 0)")
    c.execute("INSERT INTO measurement (measurement_id, person_id, measurement_concept_id, measurement_date, measurement_type_concept_id) "
              "VALUES (3, 3, 3004249, DATE '2020-04-14', 0)")
    return c


def _run(c, **kw):
    return define_study_cohort(c, washin_days=0, sample_stay_rule="earliest", materialise=False, **kw)


def test_default_is_survivors_and_unchanged():
    c = _cdm()
    df = _run(c)
    assert sorted(df["subject_id"]) == [2, 3]
    assert df.attrs["definition"]["readmission_estimand"] == "survivors"
    assert sorted(_run(c, readmission_estimand="survivors")["subject_id"]) == [2, 3]


def test_population_keeps_deaths_in_the_window_as_non_readmissions():
    df = _run(_cdm(), readmission_estimand="population").set_index("subject_id")
    assert sorted(df.index) == [1, 2, 3, 5]
    assert df.loc[1, "outcome_flag"] == 0 and df.loc[2, "outcome_flag"] == 1
    assert df.attrs["definition"]["readmission_estimand"] == "population"
    assert "death" in df.attrs["definition"]["followup_evidence"]


def test_population_feeds_competing_risks():
    from omop_etl.cohort import prepare_competing_risks_data

    c = _cdm()
    define_study_cohort(c, washin_days=0, sample_stay_rule="earliest", materialise=True, readmission_estimand="population")
    data, summary = prepare_competing_risks_data(c, cohort_table="cohort")
    status = dict(zip(data["subject_id"], data["status"]))
    assert status[1] == 2 and status[2] == 1 and status[3] == 0


def test_population_needs_a_readmission_outcome():
    with pytest.raises(ValueError, match="readmission_estimand"):
        _run(_cdm(), target_outcome="mortality", readmission_estimand="population")
    with pytest.raises(ValueError, match="readmission_estimand"):
        _run(_cdm(), readmission_estimand="everyone")
