"""Loader for OHDSI PatientGenerator / synthetic OMOP CDM table exports.

Loads a directory of CSV, Parquet, or JSON files exported by PatientGenerator
into an OMOP CDM v5.4 DuckDB database built with ``build_omop_cdm.build_schema``,
aligning columns to the target DDL schema. A column the export lacks is loaded as
NULL, so a missing NOT NULL column is an error.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

import duckdb
import numpy as np
import pandas as pd

from omop_etl.build_omop_cdm import build_schema


SUPPORTED_PG_TABLES: tuple[str, ...] = (
    "person",
    "observation_period",
    "visit_occurrence",
    "condition_occurrence",
    "drug_exposure",
    "measurement",
    "procedure_occurrence",
    "observation",
    "death",
)


@dataclass(frozen=True)
class PatientGeneratorLoadResult:
    """Summary of loading PatientGenerator tables into DuckDB."""

    db_path: Path
    tables_loaded: dict[str, int]
    total_rows: int


def _read_table_file(path: Path) -> pd.DataFrame:
    suf = path.suffix.lower()
    if suf == ".parquet":
        return pd.read_parquet(path)
    if suf == ".csv":
        return pd.read_csv(path)
    if suf == ".json":
        return pd.read_json(path)
    raise ValueError(f"Unsupported file format: {path}")


def load_patient_generator(
    input_dir: str | Path,
    db_path: str | Path,
    *,
    tables: Sequence[str] = SUPPORTED_PG_TABLES,
    overwrite: bool = True,
) -> PatientGeneratorLoadResult:
    """Load PatientGenerator CSV/Parquet/JSON exports into an OMOP v5.4 DuckDB database.

    ``overwrite=True`` (the default) deletes an existing file at ``db_path`` first.
    """
    src = Path(input_dir)
    if not src.is_dir():
        raise FileNotFoundError(f"PatientGenerator directory not found: {src}")

    db = Path(db_path)
    if overwrite and db.exists():
        db.unlink()

    con = duckdb.connect(str(db))
    loaded: dict[str, int] = {}
    try:
        build_schema(con)
        for tbl in tables:
            candidate: Path | None = None
            for ext in (".parquet", ".csv", ".json"):
                p = src / f"{tbl}{ext}"
                if p.exists():
                    candidate = p
                    break
            if candidate is None:
                continue

            df = _read_table_file(candidate)
            if df.empty:
                loaded[tbl] = 0
                continue

            df = df.rename(columns={c: str(c).strip().lower() for c in df.columns})
            ddl_cols = [
                r[0].lower()
                for r in con.execute(f"DESCRIBE {tbl}").fetchall()
            ]
            aligned = pd.DataFrame(index=df.index)
            for col in ddl_cols:
                if col in df.columns:
                    aligned[col] = df[col]
                else:
                    aligned[col] = None

            con.register("_pg_stage", aligned)
            con.execute(f"INSERT INTO {tbl} SELECT * FROM _pg_stage")
            con.unregister("_pg_stage")
            loaded[tbl] = int(len(aligned))
    finally:
        con.close()

    return PatientGeneratorLoadResult(
        db_path=db,
        tables_loaded=loaded,
        total_rows=int(sum(loaded.values())),
    )


def generate_patient_generator_fixture(
    output_dir: str | Path,
    *,
    n_persons: int = 50,
    seed: int = 42,
    file_format: str = "parquet",
) -> Path:
    """Create a small PatientGenerator-compatible OMOP fixture directory for tests/CI."""
    rng = np.random.default_rng(int(seed))
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)

    person_ids = np.arange(1, int(n_persons) + 1, dtype=np.int64)
    years = rng.integers(1940, 1995, size=n_persons)
    genders = rng.choice([8507, 8532], size=n_persons)

    person = pd.DataFrame(
        {
            "person_id": person_ids,
            "gender_concept_id": genders,
            "year_of_birth": years,
            "race_concept_id": np.full(n_persons, 8527, dtype=np.int64),
            "ethnicity_concept_id": np.full(n_persons, 38003564, dtype=np.int64),
        }
    )
    obs = pd.DataFrame(
        {
            "observation_period_id": person_ids,
            "person_id": person_ids,
            "observation_period_start_date": pd.to_datetime("2018-01-01"),
            "observation_period_end_date": pd.to_datetime("2022-12-31"),
            "period_type_concept_id": np.full(n_persons, 32817, dtype=np.int64),
        }
    )
    visit_start = pd.to_datetime("2020-06-01") + pd.to_timedelta(rng.integers(0, 180, size=n_persons), unit="D")
    visits = pd.DataFrame(
        {
            "visit_occurrence_id": person_ids,
            "person_id": person_ids,
            "visit_concept_id": np.full(n_persons, 9201, dtype=np.int64),
            "visit_start_date": visit_start,
            "visit_end_date": visit_start + pd.to_timedelta(rng.integers(1, 15, size=n_persons), unit="D"),
            "visit_type_concept_id": np.full(n_persons, 32817, dtype=np.int64),
        }
    )
    conds = pd.DataFrame(
        {
            "condition_occurrence_id": person_ids,
            "person_id": person_ids,
            "condition_concept_id": rng.choice([201826, 443767], size=n_persons),
            "condition_start_date": visits["visit_start_date"],
            "condition_type_concept_id": np.full(n_persons, 32817, dtype=np.int64),
            "visit_occurrence_id": person_ids,
        }
    )

    tables = {
        "person": person,
        "observation_period": obs,
        "visit_occurrence": visits,
        "condition_occurrence": conds,
    }
    for name, df in tables.items():
        if file_format == "parquet":
            df.to_parquet(out / f"{name}.parquet", index=False)
        elif file_format == "csv":
            df.to_csv(out / f"{name}.csv", index=False)
        else:
            raise ValueError(f"Unsupported file_format: {file_format!r}")
    return out
