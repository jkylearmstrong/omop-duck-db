"""Shared helper of the live-testing scripts (validation/LIVE_TESTING_ACCEPTANCE.md): a site database opened read-only.

``open_site()`` returns an in-memory DuckDB connection that ATTACHes the site database (and, if given, the central vocabulary)
READ_ONLY and puts one view per table in the in-memory ``main`` schema. Every package function then sees an ordinary CDM in
the current schema, can create its own temporary or in-memory tables, and nothing is written to the site database or to disk.

The study run's two read-time adjustments can be repeated, so that a check sees the stays the study saw: ``transfer_source_values``
recodes those discharge source values to a transfer (8717), and ``observation_period_cap`` ends observation periods at that date
(both as in ``omop_etl.study_run``; the databases are not changed).
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import duckdb

VOCAB_TABLES = ("concept", "concept_relationship", "concept_ancestor", "concept_synonym", "vocabulary", "relationship",
                "concept_class", "domain", "drug_strength")


def _lit(path: str | Path) -> str:
    return "'" + Path(path).as_posix().replace("'", "''") + "'"


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def open_site(db: str | Path, *, vocab: str | Path | None = None, observation_period_cap: str | None = None,
              transfer_source_values: Sequence[str] = ()) -> duckdb.DuckDBPyConnection:
    """In-memory connection with read-only views over ``db`` (and ``vocab``). :func:`skipped` lists the tables whose view could
    not be bound, e.g. a vocabulary view of the site database when its vocabulary file was not given."""
    if not Path(db).exists():
        raise FileNotFoundError(f"site database not found: {db}")
    con = duckdb.connect()
    if vocab is not None:
        # the alias the site databases' own vocabulary views use (omop_etl.build_omop_cdm.attach_central_vocabulary)
        con.execute(f"ATTACH {_lit(vocab)} AS central_vocab (READ_ONLY)")
    con.execute(f"ATTACH {_lit(db)} AS site_db (READ_ONLY)")
    names = [r[0] for r in con.execute(
        "SELECT table_name FROM duckdb_tables() WHERE database_name = 'site_db' AND schema_name = 'main' "
        "UNION SELECT view_name FROM duckdb_views() WHERE database_name = 'site_db' AND schema_name = 'main' "
        "AND NOT internal ORDER BY 1").fetchall()]
    skipped: list[str] = []
    made: set[str] = set()
    for t in names:
        try:
            con.execute(f"CREATE VIEW main.{_q(t)} AS SELECT * FROM site_db.main.{_q(t)}")
            con.execute(f"SELECT * FROM main.{_q(t)} LIMIT 0")
            made.add(t.lower())
        except duckdb.Error:
            con.execute(f"DROP VIEW IF EXISTS main.{_q(t)}")
            skipped.append(t)
    if vocab is not None:
        have = {r[0].lower() for r in con.execute(
            "SELECT table_name FROM duckdb_tables() WHERE database_name = 'central_vocab' AND schema_name = 'main'").fetchall()}
        for t in VOCAB_TABLES:
            if t not in made and t in have:
                con.execute(f"CREATE VIEW main.{_q(t)} AS SELECT * FROM central_vocab.main.{_q(t)}")
                made.add(t)
                if t in skipped:
                    skipped.remove(t)
    if transfer_source_values and "visit_occurrence" in made:
        vals = ", ".join("'" + str(v).upper().replace("'", "''") + "'" for v in transfer_source_values)
        con.execute("CREATE OR REPLACE VIEW main.visit_occurrence AS SELECT * REPLACE (CASE WHEN upper(discharged_to_source_value) "
                    f"IN ({vals}) THEN 8717 ELSE discharged_to_concept_id END AS discharged_to_concept_id) "
                    "FROM site_db.main.visit_occurrence")
    if observation_period_cap is not None and "observation_period" in made:
        cap = str(observation_period_cap)[:10]
        con.execute("CREATE OR REPLACE VIEW main.observation_period AS SELECT * REPLACE (CASE WHEN observation_period_end_date > "
                    f"DATE '{cap}' THEN DATE '{cap}' ELSE observation_period_end_date END AS observation_period_end_date) "
                    f"FROM site_db.main.observation_period WHERE observation_period_start_date <= DATE '{cap}'")
    _SKIPPED[id(con)] = skipped
    return con


_SKIPPED: dict[int, list[str]] = {}


def skipped(con: duckdb.DuckDBPyConnection) -> list[str]:
    """Tables of the site database that :func:`open_site` could not expose (their view did not bind)."""
    return list(_SKIPPED.get(id(con), []))


def min_cell(n: int, k: int = 11) -> str:
    """A total for a report that leaves the site: under ``k`` (but not 0) prints as ``<k``."""
    return "0" if n == 0 else (f"<{k}" if n < k else f"{n:,}")
