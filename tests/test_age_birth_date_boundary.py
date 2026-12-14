"""Age with a partial birth date (CO-11).

``define_study_cohort`` reads a missing birth month or day as 1, the earliest possible birth date, so the age it computes is the
oldest the person can be. These tests pin that convention at the age-18 boundary and check the read-only count query
``scripts/validation/age_birth_date_boundary.sql`` that bounds how many stays it can move across the limit on real data.
"""

from __future__ import annotations

import sys
import warnings
from pathlib import Path

import duckdb
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "python"))

from omop_etl import build_schema  # noqa: E402
from omop_etl.cohort import define_study_cohort  # noqa: E402
from omop_etl.db_build import DatabaseBuildWarning  # noqa: E402

QUERY = REPO_ROOT / "scripts" / "validation" / "age_birth_date_boundary.sql"
KW = dict(target_outcome="none", min_age=18, age_method="completed_years", washin_days=0,
          require_verified_followup=False)

# person_id: (year, month, day, admission date, what the convention does)
PEOPLE = {
    1: (2003, None, None, "2021-03-10", "no month: read as 1 Jan 2003, 18 in 2021; could be 17 (born after 10 Mar)"),
    2: (2003, 6, None, "2021-06-10", "no day: read as 1 Jun 2003, 18; could be 17 (born after 10 Jun)"),
    3: (2003, 6, None, "2021-07-01", "no day, admitted after the birth month: 18 whatever the day"),
    4: (2003, None, None, "2022-01-01", "no month, admitted the next calendar year: read as 19, in on any reading"),
    5: (2003, 6, 15, "2021-06-14", "full date, one day short of 18: out"),
    6: (2004, None, None, "2021-12-31", "no month, 17 on any reading (turns 17 on 31 Dec at the latest): out"),
    7: (2003, None, 20, "2021-02-01", "day without a month counts as no month: read as 1 Jan, could be 17"),
}


@pytest.fixture()
def con():
    c = duckdb.connect(":memory:")
    build_schema(c)
    for pid, (y, m, d, adm, _) in PEOPLE.items():
        c.execute("INSERT INTO person (person_id, gender_concept_id, year_of_birth, month_of_birth, day_of_birth, "
                  "race_concept_id, ethnicity_concept_id) VALUES (?, 8507, ?, ?, ?, 8527, 38003564)", [pid, y, m, d])
        c.execute("INSERT INTO visit_occurrence (visit_occurrence_id, person_id, visit_concept_id, visit_start_date, "
                  "visit_end_date, visit_type_concept_id) VALUES (?, ?, 9201, CAST(? AS DATE), CAST(? AS DATE) + 3, 32827)",
                  [pid * 10, pid, adm, adm])
    yield c
    c.close()


def _define(c, **kw):
    with warnings.catch_warnings():  # an unstamped test database warns once; not what this test is about
        warnings.simplefilter("ignore", DatabaseBuildWarning)
        return define_study_cohort(c, visit_type="inpatient", **kw)


def _ids(c) -> list[int]:
    df = _define(c, **KW)
    return sorted(int(x) for x in df.subject_id)


def test_missing_birth_month_or_day_takes_the_earliest_date_so_the_oldest_age(con):
    # 1, 2 and 7 could be 17 on the day; the convention admits them. 5 and 6 are under 18 on any reading.
    assert _ids(con) == [1, 2, 3, 4, 7]
    ages = _define(con, **{**KW, "min_age": 0})
    got = dict(zip((int(x) for x in ages.subject_id), (int(x) for x in ages.age_at_index)))
    assert got == {1: 18, 2: 18, 3: 18, 4: 19, 5: 17, 6: 17, 7: 18}


def test_boundary_query_counts_exactly_the_stays_the_convention_could_move(con):
    row = con.execute(QUERY.read_text(encoding="utf-8")).fetchdf().iloc[0].to_dict()
    assert int(row["persons"]) == 7
    assert int(row["persons_no_birth_month"]) == 4      # 1, 4, 6, 7
    assert int(row["persons_no_birth_day_only"]) == 2   # 2, 3
    assert int(row["stays"]) == 7
    assert int(row["stays_partial_birth_date"]) == 6
    assert int(row["stays_age_uncertain_at_18"]) == 3   # 1, 2, 7
    assert int(row["persons_age_uncertain_at_18"]) == 3
    # the age feature (not only the 18 rule) could be a year lower for 1, 2, 7 and also 4 (19 or 18)
    assert int(row["stays_age_feature_uncertain"]) == 4


def test_boundary_query_is_read_only_and_runs_on_a_read_only_connection(tmp_path):
    db = tmp_path / "site.duckdb"
    c = duckdb.connect(str(db))
    build_schema(c)
    c.execute("INSERT INTO person (person_id, gender_concept_id, year_of_birth, race_concept_id, ethnicity_concept_id) "
              "VALUES (1, 8507, 1960, 8527, 38003564)")
    c.close()
    with duckdb.connect(str(db), read_only=True) as ro:
        row = ro.execute(QUERY.read_text(encoding="utf-8")).fetchone()
    assert row[0] == 1 and row[4] == 0  # one person, no qualifying stay
