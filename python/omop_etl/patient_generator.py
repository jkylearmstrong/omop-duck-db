"""Loader for OHDSI PatientGenerator / synthetic OMOP CDM table exports.

Loads a directory of CSV, Parquet, or JSON files exported by PatientGenerator
into an OMOP CDM v5.4 DuckDB database built with ``build_omop_cdm.build_schema``,
aligning columns to the target DDL schema. A column the export lacks is loaded as
NULL with a warning, so a missing NOT NULL column is an error. A table file that is
absent gives a warning, or an error when the caller asked for that table.
"""

from __future__ import annotations

import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence

import duckdb
import numpy as np
import pandas as pd

from omop_etl._duckdb_compat import fetchone
from omop_etl.build_omop_cdm import build_schema
from omop_etl.data_gaps import DataGapWarning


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
    #: supported tables without a file in the export
    tables_missing: tuple[str, ...] = ()
    #: per table, CDM columns the export lacks (loaded as NULL)
    columns_missing: dict[str, list[str]] = field(default_factory=dict)
    #: per table, export columns the CDM table does not have (not loaded)
    columns_ignored: dict[str, list[str]] = field(default_factory=dict)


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
    tables: Sequence[str] | None = None,
    overwrite: bool = True,
) -> PatientGeneratorLoadResult:
    """Load PatientGenerator CSV/Parquet/JSON exports into an OMOP v5.4 DuckDB database.

    All or nothing: the files are read and checked first and loaded in one transaction. ``overwrite=True`` (the default)
    replaces an existing file at ``db_path`` once the load has succeeded; ``overwrite=False`` adds to it. An id that occurs
    twice, or is already in the database, is an error.

    ``tables`` names the tables to load, and each must have a file. By default every supported table with a file is loaded and one
    :class:`~omop_etl.data_gaps.DataGapWarning` names the tables without one. Columns the export lacks, and export columns the CDM
    does not have, are named in a warning too. The result lists all of them.
    """
    src = Path(input_dir)
    if not src.is_dir():
        raise FileNotFoundError(f"PatientGenerator directory not found: {src}")

    requested = tables is not None
    tables = tuple(tables) if tables is not None else SUPPORTED_PG_TABLES
    frames: dict[str, pd.DataFrame] = {}
    missing: list[str] = []
    for tbl in tables:
        path = next((p for ext in (".parquet", ".csv", ".json") if (p := src / f"{tbl}{ext}").exists()), None)
        if path is None:
            missing.append(tbl)
            continue
        df = _read_table_file(path)
        df = df.rename(columns={c: str(c).strip().lower() for c in df.columns})
        key = _primary_key(tbl)
        if key in df.columns and df[key].duplicated().any():
            raise ValueError(f"{path.name}: {int(df[key].duplicated().sum())} repeated {key} value(s)")
        frames[tbl] = df
    if not frames:
        raise FileNotFoundError(f"No table file (.parquet, .csv or .json) for {', '.join(tables)} in {src}")
    if missing and requested:
        raise FileNotFoundError(f"no .parquet, .csv or .json file for {', '.join(missing)} in {src}")
    if missing:
        warnings.warn(f"PatientGenerator export has no file for {', '.join(missing)}: these tables stay empty", DataGapWarning, stacklevel=2)

    db = Path(db_path)
    replace = overwrite or not db.exists()
    target = db.with_name(db.name + ".partial") if replace else db
    if replace:
        target.unlink(missing_ok=True)
    loaded: dict[str, int] = {}
    lacking: dict[str, list[str]] = {}
    ignored: dict[str, list[str]] = {}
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
                if gone := [c for c in cols if c not in df.columns]:
                    lacking[tbl] = gone
                if extra := [c for c in df.columns if c not in cols]:
                    ignored[tbl] = extra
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

    for what, found in (("columns the export lacks, loaded as NULL", lacking), ("export columns the CDM does not have, not loaded", ignored)):
        if found:
            warnings.warn(f"PatientGenerator: {what}: " + "; ".join(f"{t} ({', '.join(c)})" for t, c in found.items()), DataGapWarning,
                          stacklevel=2)
    return PatientGeneratorLoadResult(
        db_path=db,
        tables_loaded=loaded,
        total_rows=int(sum(loaded.values())),
        tables_missing=tuple(missing),
        columns_missing=lacking,
        columns_ignored=ignored,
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
