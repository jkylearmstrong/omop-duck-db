"""DuckDB 2.0 keeps a half-read result open and refuses register()/from_df()/sql() on that connection until it is finished.

The package reads single rows with :func:`omop_etl._duckdb_compat.fetchone`, which finishes the result, so these work on
DuckDB 1.x and 2.x alike. On 1.x the helper is plain ``fetchone()`` (no ``complete()``), so results there are unchanged.
"""
import ast
from pathlib import Path

import duckdb
import pandas as pd
import pytest

from omop_etl._duckdb_compat import fetchone

PKG = Path(__file__).resolve().parents[1] / "python" / "omop_etl"


@pytest.mark.parametrize("sql", ["SELECT count(*) FROM range(5)", "SELECT * FROM range(10)", "SELECT 1 WHERE false"])
def test_connection_is_free_after_fetchone(sql):
    con = duckdb.connect()
    row = fetchone(con.execute(sql))
    con.register("_t", pd.DataFrame({"a": [1, 2]}))          # DuckDB 2.0 raised ResourceInUseException here
    assert con.sql("SELECT sum(a) FROM _t").fetchall() == [(3,)]
    con.unregister("_t")
    assert row == duckdb.connect().execute(sql).fetchone()   # same row as a plain fetchone


def test_other_cursors_pass_through():
    class Cursor:
        def fetchone(self):
            return (7,)
    assert fetchone(Cursor()) == (7,)


def test_package_never_leaves_a_duckdb_result_half_read():
    """Every ``x.fetchone()`` in the package goes through the helper (DB-API cursors of other drivers pass straight through)."""
    bare = []
    for path in sorted(PKG.rglob("*.py")):
        if path.name == "_duckdb_compat.py":
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "fetchone":
                bare.append(f"{path.relative_to(PKG)}:{node.lineno}")
    assert not bare, ("use omop_etl._duckdb_compat.fetchone(con.execute(...)) instead of .fetchone(): on DuckDB 2.0 a "
                      f"half-read result blocks the next register()/sql() on the connection. Found: {bare}")
