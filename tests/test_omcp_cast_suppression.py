"""OMCP small-cell suppression must hold however a count is returned (independent review R-002, 2026-12-12).

A count below ``min_cell_count`` is returned as ``"<k>"`` when it is returned as a number (any integer, decimal or float type, aliased,
through a CTE or subquery, COALESCE). A query that turns a count into text or applies arithmetic, comparisons, CASE or other functions
to it is refused, since the result could no longer be recognised as a count. Zero is a count, shown as 0. Non-count aggregates and
booleans that are not counts are returned unchanged."""
from __future__ import annotations

import decimal

import duckdb
import pytest

from omop_etl.omcp_server import OmcpSecurityError, OmcpToolkit


@pytest.fixture()
def toolkit(tmp_path):
    db = tmp_path / "cdm.duckdb"
    con = duckdb.connect(str(db))
    con.execute("CREATE TABLE person (person_id INTEGER, gender_concept_id INTEGER, year_of_birth INTEGER)")
    con.execute("INSERT INTO person VALUES (1, 8507, 1950), (2, 8507, 1960), (3, 8532, 1970), (4, 8532, 1980)")
    con.execute("CREATE TABLE visit_occurrence (visit_occurrence_id INTEGER, person_id INTEGER)")
    con.execute("INSERT INTO visit_occurrence SELECT i, 1 + (i % 4) FROM range(40) t(i)")  # 10 visits per person
    con.close()
    return OmcpToolkit(db_path=db, min_cell_count=5)


SUPPRESSED = [
    "SELECT COUNT(*) AS n FROM person",
    "SELECT COUNT(*) n FROM person",
    "SELECT CAST(COUNT(*) AS DECIMAL(10, 0)) AS n FROM person",
    "SELECT CAST(COUNT(*) AS DECIMAL(18, 2)) AS n FROM person",
    "SELECT CAST(COUNT(*) AS DOUBLE) AS n FROM person",
    "SELECT CAST(COUNT(*) AS HUGEINT) AS n FROM person",
    "SELECT TRY_CAST(COUNT(*) AS INTEGER) AS n FROM person",
    "SELECT COALESCE(COUNT(*), 0) AS n FROM person",
    "SELECT ROUND(COUNT(*)) AS n FROM person",
    "WITH a AS (SELECT COUNT(*) AS k FROM person) SELECT k AS n FROM a",
    "WITH a AS (SELECT COUNT(*) AS k FROM person) SELECT CAST(k AS DECIMAL(10, 0)) AS n FROM a",
    "SELECT n FROM (SELECT COUNT(*) AS n FROM person) AS t",
    "SELECT (SELECT COUNT(*) FROM person) AS n",
    "SELECT SUM(k) AS n FROM (SELECT COUNT(*) AS k FROM person GROUP BY gender_concept_id) AS t",
]


@pytest.mark.parametrize("sql", SUPPRESSED)
def test_small_numeric_counts_are_suppressed(toolkit, sql):
    assert toolkit.read_only_query(sql) == [{"n": "<5"}]


LEAKS = [
    "SELECT CAST(COUNT(*) AS VARCHAR) AS n FROM person",
    "SELECT COUNT(*)::TEXT AS n FROM person",
    "SELECT COUNT(*) || '' AS n FROM person",
    "SELECT CAST(COUNT(*) AS VARCHAR) || ' people' AS n FROM person",
    "SELECT concat('n=', COUNT(*)) AS n FROM person",
    "SELECT format('{}', COUNT(*)) AS n FROM person",
    "SELECT printf('%d', COUNT(*)) AS n FROM person",
    "WITH a AS (SELECT COUNT(*) AS k FROM person) SELECT CAST(k AS VARCHAR) AS n FROM a",
    "WITH a AS (SELECT CAST(COUNT(*) AS VARCHAR) AS k FROM person) SELECT k AS n FROM a",
    "SELECT (SELECT CAST(COUNT(*) AS VARCHAR) FROM person) AS n",
    "SELECT n FROM (SELECT CAST(COUNT(*) AS VARCHAR) AS n FROM person) AS t",
    "SELECT gender_concept_id, CAST(COUNT(*) AS VARCHAR) AS n FROM person GROUP BY gender_concept_id",
    # arithmetic, sign and comparisons recover the value from a single query
    "SELECT -COUNT(*) AS n FROM person",
    "SELECT COUNT(*) - 10 AS n FROM person",
    "SELECT COUNT(*) * 1000 AS n FROM person",
    "SELECT COUNT(*) + COUNT(*) AS n FROM person",
    "SELECT COUNT(*) / 1.0 AS n FROM person",
    "SELECT COUNT(*) / 8 AS n FROM person",
    "SELECT CASE WHEN COUNT(*) = 4 THEN 1000 ELSE 0 END AS n FROM person",
    "SELECT COUNT(*) = 4 AS n FROM person",
    "WITH a AS (SELECT COUNT(*) * 1000 AS k FROM person) SELECT k AS n FROM a",
    "WITH a AS (SELECT COUNT(*) AS k FROM person) SELECT k + 100 AS n FROM a",
    "SELECT length(CAST(COUNT(*) AS VARCHAR)) AS n FROM person",
]


@pytest.mark.parametrize("sql", LEAKS)
def test_counts_turned_into_something_else_are_refused(toolkit, sql):
    with pytest.raises(OmcpSecurityError, match="count"):
        toolkit.read_only_query(sql)


def test_counts_at_or_above_the_threshold_are_unchanged(toolkit):
    assert toolkit.read_only_query("SELECT COUNT(*) AS n FROM visit_occurrence") == [{"n": 40}]
    got = toolkit.read_only_query("SELECT CAST(COUNT(*) AS DECIMAL(10, 0)) AS n FROM visit_occurrence")
    assert float(got[0]["n"]) == 40.0
    assert toolkit.read_only_query("WITH a AS (SELECT COUNT(*) AS k FROM visit_occurrence) SELECT k AS n FROM a") == [{"n": 40}]


def test_zero_counts_are_shown_as_zero(toolkit):
    """Zero is not a small cell: a count of 0 says nobody matched, which identifies no one."""
    assert toolkit.read_only_query("SELECT COUNT(*) AS n FROM person WHERE year_of_birth > 2000") == [{"n": 0}]


def test_non_count_aggregates_and_booleans_are_not_suppressed(toolkit):
    got = toolkit.read_only_query("SELECT AVG(year_of_birth) AS a, MIN(year_of_birth) AS lo, COUNT(*) AS n FROM visit_occurrence "
                                       "JOIN person USING (person_id)")
    assert got == [{"a": 1965.0, "lo": 1950, "n": 40}]
    # a grouping key that happens to be 1 / True is not a count
    got = toolkit.read_only_query("SELECT gender_concept_id = 8507 AS male, 1 AS one, COUNT(*) AS n FROM visit_occurrence "
                                       "JOIN person USING (person_id) GROUP BY 1 ORDER BY 1")
    assert got == [{"male": False, "one": 1, "n": 20}, {"male": True, "one": 1, "n": 20}]
    # a rate (a count divided by another count) is a share, not a count; shown when neither count is small
    # (test_omcp_rate_classification.py covers shares of small counts)
    got = toolkit.read_only_query("SELECT COUNT(*) FILTER (WHERE person_id IN (1, 2)) * 1.0 / COUNT(*) AS share FROM visit_occurrence")
    assert got == [{"share": pytest.approx(0.5)}]
    # rounding a sum of values is not refused
    got = toolkit.read_only_query("SELECT ROUND(SUM(year_of_birth), 1) AS s FROM visit_occurrence JOIN person USING (person_id)")
    assert got == [{"s": 78600}]
    # counts compared or filtered on outside the select list still work
    got = toolkit.read_only_query("SELECT COUNT(*) AS n FROM (SELECT person_id, COUNT(*) AS c FROM visit_occurrence "
                                       "GROUP BY person_id) AS t WHERE c >= 2")
    assert got == [{"n": "<5"}]


def test_decimal_and_numeric_string_values_are_suppressed_by_value():
    """The value check accepts every numeric type DuckDB can hand back, not just int and float."""
    from omop_etl.omcp_server import _small_count

    assert _small_count(decimal.Decimal("4"), 5) and _small_count(4.0, 5) and _small_count(3, 5)
    assert not _small_count(decimal.Decimal("5"), 5) and not _small_count(0, 5) and not _small_count(True, 5)
    assert not _small_count(2.5, 5) and not _small_count(None, 5)
    import numpy as np
    assert _small_count(np.int64(2), 5) and _small_count(np.float32(1.0), 5)
