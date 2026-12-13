"""OMCP error messages do not show protected values (validation checklist section 4, security item).

A run-time error (conversion, overflow, invalid input) quotes the value that caused it. Before this check a query could make one
on purpose and read a suppressed count, or the text of a column, from the error message:
``HAVING CAST(CAST(COUNT(*) AS VARCHAR) || 'x' AS INTEGER) > 0`` failed with "Could not convert string '3x' to INT32". Now only
the kind of a run-time error is shown; errors found before any row is read (syntax, unknown names) keep their message."""
from __future__ import annotations

import duckdb
import pytest

from omop_etl.omcp_server import OmcpQueryError, OmcpToolkit


@pytest.fixture()
def toolkit(tmp_path):
    db = tmp_path / "cdm.duckdb"
    con = duckdb.connect(str(db))
    con.execute("CREATE TABLE person (person_id INTEGER, gender_concept_id INTEGER, year_of_birth INTEGER, note VARCHAR)")
    # 3 people in gender 8507 (a count that must be suppressed), 30 in 8532
    con.execute("INSERT INTO person SELECT i, CASE WHEN i < 3 THEN 8507 ELSE 8532 END, 1950 + i, 'secret-' || i FROM range(33) t(i)")
    con.close()
    return OmcpToolkit(db_path=db, min_cell_count=5)


PROBES = [
    # a suppressed count turned into a failing cast in HAVING
    ("SELECT gender_concept_id FROM person GROUP BY 1 HAVING CAST(CAST(COUNT(*) AS VARCHAR) || 'x' AS INTEGER) > 0", "3x"),
    # a column value in a failing cast
    ("SELECT CAST(note AS INTEGER) AS n FROM person WHERE person_id = 2", "secret-2"),
    ("SELECT CAST(year_of_birth || 'y' AS INTEGER) FROM person WHERE person_id = 1", "1951y"),
    # DuckDB's error() raises with any text, here the count
    ("SELECT gender_concept_id FROM person GROUP BY 1 HAVING error('n=' || CAST(COUNT(*) AS VARCHAR)) IS NULL", "n=3"),
]


@pytest.mark.parametrize("sql,secret", PROBES)
def test_run_time_errors_do_not_quote_values(toolkit, sql, secret):
    with pytest.raises(OmcpQueryError) as info:
        toolkit.read_only_query(sql)
    msg = str(info.value)
    assert secret not in msg
    assert "while running the query" in msg
    # the original message is not attached as context or cause either
    assert info.value.__context__ is None and info.value.__cause__ is None


def test_compile_errors_keep_their_message(toolkit):
    with pytest.raises(OmcpQueryError, match="nosuch"):
        toolkit.read_only_query("SELECT nosuch FROM person")
    with pytest.raises(OmcpQueryError, match="(?i)table.*no_table|no_table"):
        toolkit.read_only_query("SELECT person_id FROM no_table")


def test_a_valid_query_is_unchanged(toolkit):
    assert toolkit.read_only_query("SELECT gender_concept_id, COUNT(*) AS n FROM person GROUP BY 1 ORDER BY 1") == [
        {"gender_concept_id": 8507, "n": "<5"}, {"gender_concept_id": 8532, "n": 30}]
