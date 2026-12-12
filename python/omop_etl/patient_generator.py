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

from omop_etl._duckdb_compat import fetchone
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


def _primary_key(table: str) -> str:
    return "person_id" if table == "death" else f"{table}_id"


def load_patient_generator(
    input_dir: str | Path,
    db_path: str | Path,
    *,
    tables: Sequence[str] = SUPPORTED_PG_TABLES,
    overwrite: bool = True,
) -> PatientGeneratorLoadResult:
    """Load PatientGenerator CSV/Parquet/JSON exports into an OMOP v5.4 DuckDB database.

    All or nothing: the files are read and checked first and loaded in one transaction. ``overwrite=True`` (the default)
    replaces an existing file at ``db_path`` once the load has succeeded; ``overwrite=False`` adds to it. An id that occurs
    twice, or is already in the database, is an error.
    """
    src = Path(input_dir)
    if not src.is_dir():
        raise FileNotFoundError(f"PatientGenerator directory not found: {src}")

    frames: dict[str, pd.DataFrame] = {}
    for tbl in tables:
        path = next((p for ext in (".parquet", ".csv", ".json") if (p := src / f"{tbl}{ext}").exists()), None)
        if path is None:
            continue
        df = _read_table_file(path)
        df = df.rename(columns={c: str(c).strip().lower() for c in df.columns})
        key = _primary_key(tbl)
        if key in df.columns and df[key].duplicated().any():
            raise ValueError(f"{path.name}: {int(df[key].duplicated().sum())} repeated {key} value(s)")
        frames[tbl] = df
    if not frames:
        raise FileNotFoundError(f"No table file (.parquet, .csv or .json) for {', '.join(tables)} in {src}")

    db = Path(db_path)
    replace = overwrite or not db.exists()
    target = db.with_name(db.name + ".partial") if replace else db
    if replace:
        target.unlink(missing_ok=True)
    loaded: dict[str, int] = {}
    try:
        con = duckdb.connect(str(target))
        try:
            build_schema(con)
            con.execute("BEGIN")
            for tbl, df in frames.items():
                loaded[tbl] = len(df)
                if df.empty:
                    continue
                cols = [r[0].lower() for r in con.execute(f"DESCRIBE {tbl}").fetchall()]
                con.register("_pg_stage", pd.DataFrame({c: df[c] if c in df.columns else None for c in cols}, index=df.index))
                key = _primary_key(tbl)
                known = fetchone(con.execute(f"SELECT count(*) FROM _pg_stage s JOIN {tbl} t ON t.{key} = s.{key}"))[0]
                if known:
                    raise ValueError(f"{tbl}: {known} {key} value(s) are already in {db.name}")
                con.execute(f"INSERT INTO {tbl} SELECT * FROM _pg_stage")
                con.unregister("_pg_stage")
            con.execute("COMMIT")  # closing without it rolls the load back
        finally:
            con.close()
        if replace:
            target.replace(db)
    except BaseException:
        if replace:
            target.unlink(missing_ok=True)
        raise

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
