"""Reading DuckDB results so the connection is left free for the next call, on DuckDB 1.x and 2.x alike.

``con.execute(sql)`` returns the connection itself, holding the query's result. ``fetchall()`` and ``df()`` read that
result to its end; ``fetchone()`` reads one row and leaves the rest pending. DuckDB 1.x quietly dropped a pending result
at the next call. DuckDB 2.0 keeps it open and refuses ``register()``, ``from_df()``, ``sql()``, ``table()`` and
``create_function()`` on that connection until it is finished ("connection has an unfinished result from execute()").
A single-row ``SELECT count(*)`` read with ``fetchone()`` counts as unfinished too, because the reader never asked for
the end of the stream.

:func:`fetchone` reads one row and then finishes the result, which is what the package always meant. On DuckDB 1.x
(no ``complete()``) it is exactly ``fetchone()``, so results there are unchanged.
"""
from __future__ import annotations

from typing import Any

import duckdb


def finish(con: Any) -> None:
    """Run a DuckDB connection's pending result to its end without reading it (a no-op on DuckDB 1.x and other drivers).

    ``complete()`` rather than ``abort()``: abort cancels the statement, and a statement that may write would then fail
    an open transaction. Every result this package reads one row from is complete after that row anyway.
    """
    if isinstance(con, duckdb.DuckDBPyConnection):
        complete = getattr(con, "complete", None)   # DuckDB >= 2.0
        if complete is not None:
            complete()


def fetchone(result: Any) -> Any:
    """``result.fetchone()``, then finish a DuckDB result so the connection is free for the next call.

    Takes any DB-API cursor or result (DuckDB, SQLAlchemy, psycopg2, oracledb); only a DuckDB connection is finished.
    """
    row = result.fetchone()
    finish(result)
    return row
