"""OMCP counts reached through set operations and CTEs are still suppressed (validation M5b: mutation testing showed no test
pinned how the server finds the output columns of a UNION or a WITH query)."""
from __future__ import annotations

import duckdb
import pytest
from omop_etl.omcp_server import OmcpSecurityError, OmcpToolkit, validate_omcp_sql


@pytest.fixture()
def toolkit(tmp_path):
    db = tmp_path / "cdm.duckdb"
    con = duckdb.connect(str(db))
    con.execute("CREATE TABLE person (person_id INTEGER, gender_concept_id INTEGER, year_of_birth INTEGER)")
    con.execute("INSERT INTO person SELECT i, CASE WHEN i < 3 THEN 8507 ELSE 8532 END, 1950 + i FROM range(33) t(i)")
    con.close()
    return OmcpToolkit(db_path=db, min_cell_count=5)


@pytest.mark.parametrize("sql", [
    ("SELECT 'a' AS g, COUNT(*) AS n FROM person WHERE gender_concept_id = 8507 "
     "UNION ALL SELECT 'b', COUNT(*) FROM person WHERE gender_concept_id = 8532"),
    "WITH c AS (SELECT gender_concept_id AS g, COUNT(*) AS n FROM person GROUP BY 1) SELECT g, n FROM c ORDER BY g",
    ("WITH c AS (SELECT COUNT(*) AS n FROM person WHERE gender_concept_id = 8507) SELECT n FROM c "
     "UNION ALL SELECT COUNT(*) FROM person WHERE gender_concept_id = 8532"),
])
def test_small_counts_are_suppressed_through_unions_and_ctes(toolkit, sql):
    rows = toolkit.read_only_query(sql)
    values = sorted(str(v) for r in rows for k, v in r.items() if k != "g")
    assert values == ["30", "<5"]


@pytest.mark.parametrize("sql", [
    "SELECT a FROM 'person.csv'",            # a file named in FROM, no function
    "SELECT a FROM read_csv('person.csv')",  # a file function
])
def test_each_file_check_refuses_on_its_own(sql):
    with pytest.raises(OmcpSecurityError, match="file"):
        validate_omcp_sql(sql)
