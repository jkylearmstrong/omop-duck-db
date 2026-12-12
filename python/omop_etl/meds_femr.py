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


def extract_meds_events(
    con_or_path: duckdb.DuckDBPyConnection | str | Path,
    *,
    tables: Sequence[str] = DEFAULT_MEDS_TABLES,
    subject_ids: Sequence[int] | None = None,
) -> pd.DataFrame:
    """Extract a sorted MEDS event DataFrame from an OMOP DuckDB database."""
    con, should_close = _open_con(con_or_path)
    try:
        existing = {
            r[0].lower()
            for r in con.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = 'main'"
            ).fetchall()
        }
        parts: list[str] = []
        missing_tables: list[str] = []
        for tbl in tables:
            key = tbl.lower()
            if key not in _TABLE_SQL:
                raise ValueError(f"Unsupported OMOP table for MEDS export: {tbl!r}")
            if key in existing:
                parts.append(_TABLE_SQL[key])
            else:
                missing_tables.append(tbl)

        if missing_tables:
            raise ValueError(f"Requested OMOP table(s) not found in database: {', '.join(missing_tables)}")

        if not parts:
            return pd.DataFrame(
                columns=["subject_id", "time", "code", "numeric_value", "text_value", "visit_id", "table_source"]
            )

        union_sql = " UNION ALL ".join(parts)
        if subject_ids is not None:
            ids_csv = ", ".join(str(int(x)) for x in subject_ids)
            if not ids_csv:
                return pd.DataFrame(
                    columns=["subject_id", "time", "code", "numeric_value", "text_value", "visit_id", "table_source"]
                )
            query = f"SELECT * FROM ({union_sql}) AS m WHERE subject_id IN ({ids_csv}) ORDER BY subject_id, time, code"
        else:
            query = f"SELECT * FROM ({union_sql}) AS m ORDER BY subject_id, time, code"

        return con.execute(query).df()
    finally:
        if should_close:
            con.close()


def export_omop_to_meds(
    con_or_path: duckdb.DuckDBPyConnection | str | Path,
    output_dir: str | Path,
    *,
    tables: Sequence[str] = DEFAULT_MEDS_TABLES,
    subject_ids: Sequence[int] | None = None,
    dataset_name: str = "omop_duck_db_meds",
    dataset_version: str = "1.0",
) -> MedsExportResult:
    """Export an OMOP DuckDB database to a MEDS Parquet dataset + metadata.json.

    No event at all (empty tables, or ``subject_ids`` that match nobody) is an error, and nothing is written. Requested tables
    without events are listed in the metadata as ``tables_without_events``.
    """
    df = extract_meds_events(con_or_path, tables=tables, subject_ids=subject_ids)
    if df.empty:
        raise ValueError(f"No events to export from {', '.join(tables)}"
                         + (" for the given subject_ids." if subject_ids is not None else "."))
    out = Path(output_dir)
    data_dir = out / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    data_path = data_dir / "train-0.parquet"
    df.to_parquet(data_path, index=False)

    included = tuple(sorted(df["table_source"].unique().tolist())) if not df.empty else ()
    n_subjects = int(df["subject_id"].nunique()) if not df.empty else 0

    meta = {
        "dataset_name": dataset_name,
        "dataset_version": dataset_version,
        "etl_name": "omop_etl.meds_femr",
        "meds_schema_version": "0.3",
        "n_events": int(len(df)),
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
        n_events=int(len(df)),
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
