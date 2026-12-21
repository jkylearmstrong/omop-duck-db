"""MEDS (Medical Event Data Standard) and FEMR export bridge for OMOP DuckDB.

Uses set-based DuckDB SQL queries (no per-patient Python loops) to extract
longitudinal clinical events from an OMOP CDM v5.4 database into:
1. **MEDS** Parquet/Arrow event tables (``subject_id``, ``time``, ``code``,
   ``numeric_value``, ``text_value``, ``visit_id``, ``table_source``) plus
   ``metadata.json``.
2. **FEMR**-compatible patient timeline dictionaries/lists (sorted event
   streams per ``patient_id``), usable directly or with ``femr`` if installed.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any, Sequence

import duckdb
import pandas as pd

from omop_etl._duckdb_compat import fetchone


DEFAULT_MEDS_TABLES: tuple[str, ...] = (
    "visit_occurrence",
    "condition_occurrence",
    "drug_exposure",
    "measurement",
    "procedure_occurrence",
    "observation",
    "death",
)

_TABLE_SQL: dict[str, str] = {
    "visit_occurrence": """
        SELECT
            CAST(person_id AS BIGINT) AS subject_id,
            CAST(COALESCE(visit_start_datetime, CAST(visit_start_date AS TIMESTAMP)) AS TIMESTAMP) AS time,
            'VISIT/' || COALESCE(CAST(visit_concept_id AS VARCHAR), '0') AS code,
            CAST(NULL AS DOUBLE) AS numeric_value,
            CAST(visit_source_value AS VARCHAR) AS text_value,
            CAST(visit_occurrence_id AS BIGINT) AS visit_id,
            'visit_occurrence' AS table_source
        FROM visit_occurrence
        WHERE visit_start_date IS NOT NULL
    """,
    "condition_occurrence": """
        SELECT
            CAST(person_id AS BIGINT) AS subject_id,
            CAST(COALESCE(condition_start_datetime, CAST(condition_start_date AS TIMESTAMP)) AS TIMESTAMP) AS time,
            'CONDITION/' || COALESCE(CAST(condition_concept_id AS VARCHAR), '0') AS code,
            CAST(NULL AS DOUBLE) AS numeric_value,
            CAST(condition_source_value AS VARCHAR) AS text_value,
            CAST(visit_occurrence_id AS BIGINT) AS visit_id,
            'condition_occurrence' AS table_source
        FROM condition_occurrence
        WHERE condition_start_date IS NOT NULL
    """,
    "drug_exposure": """
        SELECT
            CAST(person_id AS BIGINT) AS subject_id,
            CAST(COALESCE(drug_exposure_start_datetime, CAST(drug_exposure_start_date AS TIMESTAMP)) AS TIMESTAMP) AS time,
            'DRUG/' || COALESCE(CAST(drug_concept_id AS VARCHAR), '0') AS code,
            CAST(quantity AS DOUBLE) AS numeric_value,
            CAST(drug_source_value AS VARCHAR) AS text_value,
            CAST(visit_occurrence_id AS BIGINT) AS visit_id,
            'drug_exposure' AS table_source
        FROM drug_exposure
        WHERE drug_exposure_start_date IS NOT NULL
    """,
    "measurement": """
        SELECT
            CAST(person_id AS BIGINT) AS subject_id,
            CAST(COALESCE(measurement_datetime, CAST(measurement_date AS TIMESTAMP)) AS TIMESTAMP) AS time,
            'MEASUREMENT/' || COALESCE(CAST(measurement_concept_id AS VARCHAR), '0') AS code,
            CAST(value_as_number AS DOUBLE) AS numeric_value,
            CAST(value_source_value AS VARCHAR) AS text_value,
            CAST(visit_occurrence_id AS BIGINT) AS visit_id,
            'measurement' AS table_source
        FROM measurement
        WHERE measurement_date IS NOT NULL
    """,
    "procedure_occurrence": """
        SELECT
            CAST(person_id AS BIGINT) AS subject_id,
            CAST(COALESCE(procedure_datetime, CAST(procedure_date AS TIMESTAMP)) AS TIMESTAMP) AS time,
            'PROCEDURE/' || COALESCE(CAST(procedure_concept_id AS VARCHAR), '0') AS code,
            CAST(quantity AS DOUBLE) AS numeric_value,
            CAST(procedure_source_value AS VARCHAR) AS text_value,
            CAST(visit_occurrence_id AS BIGINT) AS visit_id,
            'procedure_occurrence' AS table_source
        FROM procedure_occurrence
        WHERE procedure_date IS NOT NULL
    """,
    "observation": """
        SELECT
            CAST(person_id AS BIGINT) AS subject_id,
            CAST(COALESCE(observation_datetime, CAST(observation_date AS TIMESTAMP)) AS TIMESTAMP) AS time,
            'OBSERVATION/' || COALESCE(CAST(observation_concept_id AS VARCHAR), '0') AS code,
            CAST(value_as_number AS DOUBLE) AS numeric_value,
            CAST(value_as_string AS VARCHAR) AS text_value,
            CAST(visit_occurrence_id AS BIGINT) AS visit_id,
            'observation' AS table_source
        FROM observation
        WHERE observation_date IS NOT NULL
    """,
    "death": """
        SELECT
            CAST(person_id AS BIGINT) AS subject_id,
            CAST(COALESCE(death_datetime, CAST(death_date AS TIMESTAMP)) AS TIMESTAMP) AS time,
            'DEATH/DEATH' AS code,
            CAST(NULL AS DOUBLE) AS numeric_value,
            CAST(cause_source_value AS VARCHAR) AS text_value,
            CAST(NULL AS BIGINT) AS visit_id,
            'death' AS table_source
        FROM death
        WHERE death_date IS NOT NULL
    """,
}


@dataclass(frozen=True)
class MedsExportResult:
    """Summary of an OMOP-to-MEDS export."""

    output_dir: Path
    data_path: Path
    metadata_path: Path
    n_events: int
    n_subjects: int
    tables_included: tuple[str, ...]


def _open_con(con_or_path: duckdb.DuckDBPyConnection | str | Path) -> tuple[duckdb.DuckDBPyConnection, bool]:
    if isinstance(con_or_path, duckdb.DuckDBPyConnection):
        return con_or_path, False
    return duckdb.connect(str(con_or_path), read_only=True), True


def _build_meds_query(
    con: duckdb.DuckDBPyConnection,
    *,
    tables: Sequence[str],
    subject_ids: Sequence[int] | None,
    visit_ids: Sequence[int] | None,
    end_time: str | pd.Timestamp | None,
    registered: list[str],
) -> tuple[str | None, list[Any], set[str]]:
    existing = {
        r[0].lower()
        for r in con.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'main'"
        ).fetchall()
    }
    missing_tables = [tbl for tbl in tables if tbl.lower() in _TABLE_SQL and tbl.lower() not in existing]
    for tbl in tables:
        if tbl.lower() not in _TABLE_SQL:
            raise ValueError(f"Unsupported OMOP table for MEDS export: {tbl!r}")
    if missing_tables:
        raise ValueError(f"Requested OMOP table(s) not found in database: {', '.join(missing_tables)}")

    if subject_ids is not None:
        uniq_s = pd.Series(list(subject_ids), dtype="int64").drop_duplicates()
        if uniq_s.empty:
            return None, [], existing
        con.register("_meds_subj_filter", pd.DataFrame({"subject_id": uniq_s}))
        registered.append("_meds_subj_filter")
    if visit_ids is not None:
        uniq_v = pd.Series(list(visit_ids), dtype="int64").drop_duplicates()
        if uniq_v.empty:
            return None, [], existing
        con.register("_meds_visit_filter", pd.DataFrame({"visit_id": uniq_v}))
        registered.append("_meds_visit_filter")

    parts: list[str] = []
    for tbl in tables:
        key = tbl.lower()
        sql = _TABLE_SQL[key]
        joins: list[str] = []
        if "_meds_subj_filter" in registered:
            joins.append("INNER JOIN _meds_subj_filter AS fs USING (subject_id)")
        if "_meds_visit_filter" in registered and key != "death":
            joins.append("INNER JOIN _meds_visit_filter AS fv USING (visit_id)")
        if joins:
            parts.append(f"SELECT t.* FROM ({sql}) AS t {' '.join(joins)}")
        else:
            parts.append(sql)

    if not parts:
        return None, [], existing

    where_sql = ""
    if end_time is not None:
        ts_lit = pd.Timestamp(end_time).isoformat(sep=" ").replace("'", "")
        where_sql = f" WHERE m.time < TIMESTAMP '{ts_lit}'"

    union_sql = " UNION ALL ".join(parts)
    base_sql = f"SELECT * FROM ({union_sql}) AS m{where_sql}"
    query = f"{base_sql} ORDER BY subject_id, time, code"
    return query, [base_sql], existing


def extract_meds_events(
    con_or_path: duckdb.DuckDBPyConnection | str | Path,
    *,
    tables: Sequence[str] = DEFAULT_MEDS_TABLES,
    subject_ids: Sequence[int] | None = None,
    visit_ids: Sequence[int] | None = None,
    end_time: str | pd.Timestamp | None = None,
) -> pd.DataFrame:
    """Extract a sorted MEDS event DataFrame from an OMOP DuckDB database.

    Uses registered DuckDB relations for ``subject_ids`` and ``visit_ids`` rather than
    inline SQL string lists so multi-hundred-thousand-stay cohorts scale cleanly.
    """
    con, should_close = _open_con(con_or_path)
    registered: list[str] = []
    try:
        query, _, _ = _build_meds_query(
            con,
            tables=tables,
            subject_ids=subject_ids,
            visit_ids=visit_ids,
            end_time=end_time,
            registered=registered,
        )
        if query is None:
            return pd.DataFrame(
                columns=["subject_id", "time", "code", "numeric_value", "text_value", "visit_id", "table_source"]
            )
        return con.execute(query).df()
    finally:
        for reg_name in registered:
            con.unregister(reg_name)
        if should_close:
            con.close()


def export_omop_to_meds(
    con_or_path: duckdb.DuckDBPyConnection | str | Path,
    output_dir: str | Path,
    *,
    tables: Sequence[str] = DEFAULT_MEDS_TABLES,
    subject_ids: Sequence[int] | None = None,
    visit_ids: Sequence[int] | None = None,
    end_time: str | pd.Timestamp | None = None,
    dataset_name: str = "omop_duck_db_meds",
    dataset_version: str = "1.0",
) -> MedsExportResult:
    """Export an OMOP DuckDB database to a MEDS Parquet dataset + metadata.json.

    Streams sorted MEDS events directly to Parquet via DuckDB ``COPY`` so cohorts with
    tens of millions of events export without pandas memory amplification. No event at all
    (empty tables, or ``subject_ids``/``visit_ids`` that match nobody) is an error, and
    nothing is written. Requested tables without events are listed in ``tables_without_events``.
    """
    empty_err = ValueError(
        f"No events to export from {', '.join(tables)}"
        + (" for the given subject_ids." if subject_ids is not None else ".")
    )
    con, should_close = _open_con(con_or_path)
    registered: list[str] = []
    try:
        query, base_holder, _ = _build_meds_query(
            con,
            tables=tables,
            subject_ids=subject_ids,
            visit_ids=visit_ids,
            end_time=end_time,
            registered=registered,
        )
        if query is None:
            raise empty_err
        base_sql = base_holder[0]
        stats_row = fetchone(
            con.execute(
                f"SELECT count(*), count(DISTINCT subject_id), list(DISTINCT table_source) FROM ({base_sql}) AS s"
            )
        )
        n_events = int(stats_row[0] or 0)
        if n_events == 0:
            raise empty_err
        n_subjects = int(stats_row[1] or 0)
        included = tuple(sorted(str(x) for x in (stats_row[2] or []) if x is not None))

        out = Path(output_dir)
        data_dir = out / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        data_path = data_dir / "train-0.parquet"
        sql_dest = data_path.resolve().as_posix().replace("'", "''")
        con.execute(f"COPY ({query}) TO '{sql_dest}' (FORMAT PARQUET)")
    finally:
        for reg_name in registered:
            con.unregister(reg_name)
        if should_close:
            con.close()

    meta = {
        "dataset_name": dataset_name,
        "dataset_version": dataset_version,
        "etl_name": "omop_etl.meds_femr",
        "meds_schema_version": "0.3",
        "n_events": n_events,
        "n_subjects": n_subjects,
        "tables_included": list(included),
        "tables_without_events": sorted({t.lower() for t in tables} - set(included)),
    }
    meta_path = out / "metadata.json"
    meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")

    return MedsExportResult(
        output_dir=out,
        data_path=data_path,
        metadata_path=meta_path,
        n_events=n_events,
        n_subjects=n_subjects,
        tables_included=included,
    )


def to_femr_patients(
    meds_source: pd.DataFrame | str | Path,
) -> list[dict[str, Any]]:
    """Convert MEDS events (DataFrame or MEDS directory/parquet) into FEMR-style patient timelines."""
    if isinstance(meds_source, (str, Path)):
        p = Path(meds_source)
        parquet_path = p / "data" / "train-0.parquet" if p.is_dir() else p
        df = pd.read_parquet(parquet_path)
    else:
        df = meds_source

    if df.empty:
        return []

    df_sorted = df.sort_values(["subject_id", "time", "code"], kind="mergesort")
    patients: list[dict[str, Any]] = []
    for pid, grp in df_sorted.groupby("subject_id", sort=False):
        events: list[dict[str, Any]] = []
        for row in grp.itertuples(index=False):
            ev: dict[str, Any] = {
                "start": pd.Timestamp(row.time).isoformat(),
                "code": str(row.code),
                "table": str(row.table_source),
            }
            if pd.notna(row.numeric_value):
                ev["numeric_value"] = float(row.numeric_value)
            if pd.notna(row.text_value):
                ev["text_value"] = str(row.text_value)
            if pd.notna(row.visit_id):
                ev["visit_id"] = int(row.visit_id)
            events.append(ev)
        patients.append({"patient_id": int(pid), "events": events})
    return patients
