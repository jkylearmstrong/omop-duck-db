"""Delta Lake and Apache Iceberg Lakehouse Connector for OMOP DuckDB.

Enables zero-copy querying of remote cloud object stores (S3, MinIO, Azure Blob, GCS)
or local Lakehouses stored in Delta Lake or Apache Iceberg format.
"""

from __future__ import annotations

import os
import warnings
from pathlib import Path
from typing import Any, Mapping, Sequence
import duckdb
import pandas as pd

from omop_etl.data_gaps import DataGapWarning

DEFAULT_LAKEHOUSE_TABLES = [
    "person",
    "observation_period",
    "visit_occurrence",
    "condition_occurrence",
    "procedure_occurrence",
    "drug_exposure",
    "measurement",
    "observation",
    "death",
    "care_site",
    "provider",
    "location",
    "cdm_source",
    "condition_era",
    "drug_era",
]


def _configure_s3(con: duckdb.DuckDBPyConnection, s3_options: Mapping[str, Any]) -> None:
    """Configures DuckDB S3 / MinIO / Ceph credentials and endpoint settings."""
    mapping = {
        "endpoint": "s3_endpoint",
        "s3_endpoint": "s3_endpoint",
        "access_key_id": "s3_access_key_id",
        "s3_access_key_id": "s3_access_key_id",
        "secret_access_key": "s3_secret_access_key",
        "s3_secret_access_key": "s3_secret_access_key",
        "region": "s3_region",
        "s3_region": "s3_region",
        "session_token": "s3_session_token",
        "s3_session_token": "s3_session_token",
        "use_ssl": "s3_use_ssl",
        "s3_use_ssl": "s3_use_ssl",
        "url_style": "s3_url_style",
        "s3_url_style": "s3_url_style",
    }

    for opt_key, opt_val in s3_options.items():
        var_name = mapping.get(opt_key.lower())
        if var_name is None:
            raise ValueError(f"Unknown S3 option {opt_key!r}; known: {', '.join(k for k in mapping if not k.startswith('s3_'))}")
        val_str = str(opt_val).lower() if isinstance(opt_val, bool) else "'" + str(opt_val).replace("'", "''") + "'"
        try:
            con.execute(f"SET {var_name} = {val_str};")
        except duckdb.Error:
            # the DuckDB message can repeat the value, which may be a secret
            raise ValueError(f"DuckDB did not accept the S3 option {opt_key!r}") from None


def _load_extension(con: duckdb.DuckDBPyConnection, name: str) -> None:
    """Loads a DuckDB extension, installing it when possible. Offline, one installed beforehand is enough."""
    try:
        con.execute(f"INSTALL {name}; LOAD {name};")
    except duckdb.Error:
        con.execute(f"LOAD {name};")


def omop_connect_lakehouse(
    lake_uri: str | Path,
    format: str = "delta",
    s3_options: Mapping[str, Any] | None = None,
    tables: Sequence[str] | None = None,
    output_con: duckdb.DuckDBPyConnection | None = None,
    create_bare_aliases: bool = True,
) -> duckdb.DuckDBPyConnection:
    """Connects to a Delta Lake or Apache Iceberg OMOP repository and registers views.

    Dynamically attaches tables located under `lake_uri/{table}` as OMOP views
    `v_person`, `v_condition_occurrence`, etc.

    Args:
        lake_uri: Root URI or filesystem path to the lakehouse storage directory.
        format: Lakehouse table format ('delta', 'iceberg', or 'parquet').
        s3_options: S3/MinIO configuration dictionary (endpoint, access keys, region, SSL).
        tables: Sequence of CDM table names to scan (defaults to standard CDM tables).
        output_con: Optional existing DuckDB connection (creates new in-memory connection if None).
        create_bare_aliases: Whether to also create views without 'v_' prefix (e.g. `person`).

    Returns:
        duckdb.DuckDBPyConnection: Active connection with registered lakehouse views.

    A table named in ``tables`` that has no data is an error; of the default tables, the absent ones are named in one
    :class:`~omop_etl.data_gaps.DataGapWarning`. A Delta or Iceberg table is read only through its DuckDB extension and never as plain
    parquet files, which would bring back deleted rows.
    """
    con = output_con if output_con is not None else duckdb.connect(":memory:")
    try:
        _register_lakehouse_views(con, lake_uri, format.lower().strip(), s3_options, tables, create_bare_aliases)
    except Exception:
        if output_con is None:
            con.close()
        raise
    return con


def _register_lakehouse_views(
    con: duckdb.DuckDBPyConnection, lake_uri: str | Path, fmt: str, s3_options: Mapping[str, Any] | None,
    tables: Sequence[str] | None, create_bare_aliases: bool,
) -> None:
    markers = {"delta": "_delta_log", "iceberg": "metadata", "parquet": None}
    if fmt not in markers:
        raise ValueError(f"format must be 'delta', 'iceberg' or 'parquet', got {fmt!r}")
    marker = markers[fmt]
    uri_str = str(lake_uri).rstrip("/\\").replace("\\", "/")
    target_tables = list(tables) if tables is not None else DEFAULT_LAKEHOUSE_TABLES
    is_remote = uri_str.startswith(("s3://", "s3a://", "http://", "https://", "azure://", "abfs://", "gcs://"))

    if is_remote:
        _load_extension(con, "httpfs")
    if s3_options:
        _configure_s3(con, s3_options)

    # Load the delta / iceberg extension only for tables that are one (a `_delta_log` or `metadata` directory, or a remote URI that
    # cannot be inspected). A plain parquet directory never needs it, and a failed INSTALL / LOAD crashes the R binding of DuckDB
    # (intermittent segfault, reproduced on Windows), so both bindings behave the same way.
    def is_lake_table(tbl: str) -> bool:
        return marker is not None and (is_remote or (Path(uri_str) / tbl / marker).is_dir())

    if any(is_lake_table(t) for t in target_tables):
        try:
            _load_extension(con, fmt)
        except duckdb.Error as exc:
            # reading the parquet files instead would also return the rows and files the table has since deleted or replaced
            raise RuntimeError(f"The DuckDB {fmt!r} extension could not be loaded, so the {fmt} tables in {uri_str} cannot be read. "
                               f"Run INSTALL {fmt} once on a connection with internet access.") from exc

    missing: list[str] = []
    failure: Exception | None = None
    for tbl in target_tables:
        if is_lake_table(tbl):
            scan_expr = f"{fmt}_scan('{uri_str}/{tbl}')"
        elif is_remote or next(Path(uri_str, tbl).glob("**/*.parquet"), None) is not None:
            scan_expr = f"read_parquet('{uri_str}/{tbl}/**/*.parquet')"
        elif Path(uri_str, f"{tbl}.parquet").is_file():
            scan_expr = f"read_parquet('{uri_str}/{tbl}.parquet')"
        else:
            missing.append(tbl)
            continue
        try:
            con.execute(f"CREATE OR REPLACE VIEW v_{tbl} AS SELECT * FROM {scan_expr};")
        except duckdb.Error as exc:
            if tables is not None or not is_remote:
                raise RuntimeError(f"Cannot read {fmt} table {tbl!r} in {uri_str}: {exc}") from exc
            missing.append(tbl)  # a remote store cannot be listed, so a default table that cannot be read may just not be there
            failure = exc
            continue
        if create_bare_aliases:
            con.execute(f"CREATE OR REPLACE VIEW {tbl} AS SELECT * FROM v_{tbl};")

    if len(missing) == len(target_tables) or (missing and tables is not None):
        raise FileNotFoundError(f"No readable data for {', '.join(missing)} in {uri_str}") from failure
    if missing:
        warnings.warn(f"The lakehouse {uri_str} has no readable data for {', '.join(missing)}: no view is made for them", DataGapWarning,
                      stacklevel=3)


def export_to_delta_lake(
    data: Any,
    table_uri: str | Path,
    *,
    table_name: str | None = None,
    mode: str = "overwrite",
    partition_by: Sequence[str] | None = None,
    storage_options: Mapping[str, Any] | None = None,
) -> Path | str:
    """Exports a pandas DataFrame, DuckDB table, or Parquet dataset to Delta Lake.

    Requires the ``deltalake`` package. Writes ACID-compliant, versioned Delta Lake tables
    with support for partition pruning and schema validation.

    Args:
        data: A pandas DataFrame, a DuckDB relation, a DuckDB connection (with ``table_name``), or a path to a
            parquet file or a directory of parquet files (searched recursively; the files are stacked by column name).
        table_uri: Target directory path or cloud URI (s3://, gcs://, abfs://) for the Delta table.
        table_name: Table name (optionally schema-qualified) if ``data`` is a DuckDB connection.
        mode: Write mode ('overwrite', 'append', 'error', 'ignore'). Default 'overwrite'.
        partition_by: Optional sequence of column names to partition the Delta table by.
        storage_options: Optional storage options mapping for cloud object stores.

    Returns:
        Path | str: Path or URI to the target Delta Lake directory.
    """
    try:
        import deltalake
    except ImportError as exc:
        raise ImportError(
            "The 'deltalake' package is required for export_to_delta_lake(). "
            "Install it with 'pip install deltalake' or 'pip install omop-duck-db[delta]'."
        ) from exc

    if mode not in ("overwrite", "append", "error", "ignore"):
        raise ValueError(f"mode must be 'overwrite', 'append', 'error' or 'ignore', got {mode!r}.")
    is_remote = str(table_uri).startswith(("s3://", "s3a://", "http://", "https://", "azure://", "abfs://", "gcs://"))
    target_str = str(table_uri).rstrip("/\\")

    if not is_remote:
        target_path = Path(table_uri).resolve()
        target_path.mkdir(parents=True, exist_ok=True)
        target_str = str(target_path)

    if isinstance(data, pd.DataFrame):
        df = data
    elif isinstance(data, duckdb.DuckDBPyRelation):
        df = data.df()
    elif isinstance(data, duckdb.DuckDBPyConnection):
        if not table_name:
            raise ValueError("table_name must be specified when exporting from a DuckDB connection")
        df = data.table(table_name).df()  # resolves (schema-qualified) names without splicing them into SQL
    elif isinstance(data, (str, Path)):
        p = Path(data)
        if p.is_file():
            df = pd.read_parquet(p)
        elif p.is_dir():
            pq_files = sorted(p.rglob("*.parquet"))  # rglob already includes the top level: each file once
            if not pq_files:
                raise FileNotFoundError(f"No parquet files found under directory {p}")
            df = pd.concat([pd.read_parquet(f) for f in pq_files], ignore_index=True)
        else:
            raise FileNotFoundError(f"Source path does not exist: {p}")
    else:
        raise TypeError(f"Unsupported data source type: {type(data)}")

    deltalake.write_deltalake(
        target_str,
        df,
        mode=mode,
        partition_by=list(partition_by) if partition_by else None,
        storage_options=dict(storage_options) if storage_options else None,
    )

    return Path(target_str) if not is_remote else target_str
