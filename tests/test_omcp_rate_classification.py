"""OMCP shares of counts (validation checklist section 4, Milestone 1).

A share is one count divided by another count, possibly cast, rounded or multiplied by a constant, in the outermost SELECT.
It is shown only when neither its numerator nor its denominator is a small count (0 < n < min_cell_count): the server adds both
as hidden columns, checks them and drops them. Anything else that divides a count used to pass as a "rate" whatever it held
(any division by a non-constant anywhere in the expression), which returned small counts unsuppressed; such queries are now
refused. A mean of a 0/1 indicator (AVG(CASE ...)) is not a count and is not checked: see the module notes."""
from __future__ import annotations

import duckdb
import pytest

from omop_etl.omcp_server import OmcpSecurityError, OmcpToolkit


@pytest.fixture()
def toolkit(tmp_path):
    db = tmp_path / "cdm.duckdb"
    con = duckdb.connect(str(db))
    con.execute("CREATE TABLE person (person_id INTEGER, gender_concept_id INTEGER, year_of_birth INTEGER)")
    # 3 people in gender 8507, 30 in 8532
    con.execute("INSERT INTO person SELECT i, CASE WHEN i < 3 THEN 8507 ELSE 8532 END, 1950 + i FROM range(33) t(i)")
    con.close()
    return OmcpToolkit(db_path=db, min_cell_count=5)


# each of these passed as a "rate" before and returned the count 3 (or 33) unsuppressed
DISGUISED_COUNTS = [
    "SELECT COUNT(*) + 0 * (COUNT(*) / COUNT(*)) AS n FROM person WHERE gender_concept_id = 8507",
    "SELECT COUNT(*) / (SELECT 1) AS n FROM person WHERE gender_concept_id = 8507",
    "SELECT COUNT(*) / NULLIF(1, 0) AS n FROM person WHERE gender_concept_id = 8507",
    "SELECT COUNT(*) / MAX(1) AS n FROM person WHERE gender_concept_id = 8507",
    "SELECT COUNT(*) / AVG(1) AS n FROM person WHERE gender_concept_id = 8507",
    "SELECT COUNT(*) / (1 + 0 * year_of_birth) AS n FROM person WHERE gender_concept_id = 8507 GROUP BY year_of_birth",
    "SELECT CAST(COUNT(*) AS VARCHAR) || CAST(1 / COUNT(*) AS VARCHAR) AS n FROM person",
    "SELECT (COUNT(*) + 1) / COUNT(*) AS n FROM person WHERE gender_concept_id = 8507",
    "SELECT COUNT(*) / (COUNT(*) - COUNT(*) + 1) AS n FROM person WHERE gender_concept_id = 8507",
    # a share inside a CTE or subquery cannot be checked there
    "WITH a AS (SELECT COUNT(*) / (COUNT(DISTINCT 1) * 2) AS r FROM person WHERE gender_concept_id = 8507) SELECT r FROM a",
    "SELECT r FROM (SELECT COUNT(*) * 1.0 / COUNT(DISTINCT 1) AS r FROM person) AS t",
]


@pytest.mark.parametrize("sql", DISGUISED_COUNTS)
def test_division_that_is_not_a_share_is_refused(toolkit, sql):
    with pytest.raises(OmcpSecurityError):
        toolkit.read_only_query(sql)


SMALL_SHARES = [
    # numerator small (3): share x the known total gives it back
    "SELECT COUNT(*) * 1.0 / (SELECT COUNT(*) FROM person) AS s FROM person WHERE gender_concept_id = 8507",
    "SELECT ROUND(100.0 * COUNT(*) / (SELECT COUNT(*) FROM person), 1) AS s FROM person WHERE gender_concept_id = 8507",
    "SELECT COUNT(*) FILTER (WHERE gender_concept_id = 8507) * 1.0 / COUNT(*) AS s FROM person",
    "SELECT CAST(COUNT(*) FILTER (WHERE gender_concept_id = 8507) AS DOUBLE) / NULLIF(COUNT(*), 0) AS s FROM person",
    # denominator made to equal 1 (or 2): the share is the count
    "SELECT COUNT(*) / COUNT(DISTINCT 1) AS s FROM person",
    "SELECT COUNT(*) * 1.0 / (COUNT(DISTINCT 1) * 2) AS s FROM person",
    "SELECT COUNT(*) * 1.0 / (SELECT COUNT(*) FROM person WHERE person_id = 0) AS s FROM person",
]


@pytest.mark.parametrize("sql", SMALL_SHARES)
def test_shares_with_a_small_numerator_or_denominator_are_suppressed(toolkit, sql):
    assert toolkit.read_only_query(sql) == [{"s": "<5"}]


def test_shares_of_large_counts_are_shown(toolkit):
    got = toolkit.read_only_query("SELECT COUNT(*) FILTER (WHERE gender_concept_id = 8532) * 1.0 / COUNT(*) AS s FROM person")
    assert got == [{"s": pytest.approx(30 / 33)}]
    got = toolkit.read_only_query("SELECT ROUND(100.0 * COUNT(*) / (SELECT COUNT(*) FROM person), 1) AS pct FROM person "
                                  "WHERE gender_concept_id = 8532")
    assert got == [{"pct": pytest.approx(90.9)}]


def test_shares_are_checked_row_by_row_and_hidden_columns_are_dropped(toolkit):
    got = toolkit.read_only_query("SELECT gender_concept_id AS g, COUNT(*) AS n, COUNT(*) * 1.0 / (SELECT COUNT(*) FROM person) AS s "
                                  "FROM person GROUP BY g ORDER BY g")
    assert got == [{"g": 8507, "n": "<5", "s": "<5"}, {"g": 8532, "n": 30, "s": pytest.approx(30 / 33)}]


def test_zero_numerator_is_shown(toolkit):
    got = toolkit.read_only_query("SELECT COUNT(*) FILTER (WHERE year_of_birth > 3000) * 1.0 / COUNT(*) AS s FROM person")
    assert got == [{"s": 0.0}]


def test_share_cannot_be_combined_with_distinct(toolkit):
    with pytest.raises(OmcpSecurityError, match="DISTINCT"):
        toolkit.read_only_query("SELECT DISTINCT COUNT(*) * 1.0 / (SELECT COUNT(*) FROM person) AS s FROM person GROUP BY gender_concept_id")


def test_mean_of_a_sum_over_count_is_a_share(toolkit):
    # SUM is treated as a count, so SUM / COUNT (a mean) is shown only when both are not small
    got = toolkit.read_only_query("SELECT SUM(year_of_birth) * 1.0 / COUNT(*) AS s FROM person WHERE gender_concept_id = 8532")
    assert got == [{"s": pytest.approx(sum(1950 + i for i in range(3, 33)) / 30)}]
    assert toolkit.read_only_query("SELECT SUM(year_of_birth) * 1.0 / COUNT(*) AS s FROM person "
                                   "WHERE gender_concept_id = 8507") == [{"s": "<5"}]


def test_hidden_parts_are_the_counts_not_their_scaled_forms(toolkit):
    # 100 * 3 = 300 would pass the check; the server checks the count 3 itself
    assert toolkit.read_only_query("SELECT (100.0 * COUNT(*)) / (SELECT COUNT(*) FROM person) AS s FROM person "
                                   "WHERE gender_concept_id = 8507") == [{"s": "<5"}]
    with pytest.raises(OmcpSecurityError):  # a scaled count inside the denominator's subquery is not a plain count
        toolkit.read_only_query("SELECT COUNT(*) * 1.0 / (SELECT COUNT(*) * 100 FROM person WHERE gender_concept_id = 8507) AS s "
                                "FROM person")
