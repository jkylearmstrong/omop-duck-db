"""Hardened, privacy-preserving OMOP Model Context Protocol (OMCP) server.

Provides read-only, aggregate-safe DuckDB tools for LLM/agent exploration of
OMOP CDM v5.4 databases:
- Rejects non-SELECT / DDL / DML statements (``CREATE``, ``DROP``, ``INSERT``,
  ``UPDATE``, ``DELETE``, ``ATTACH``, ``COPY``, ``EXPORT``, ``PRAGMA``).
- Blocks PHI / raw source columns (``*_source_value``, ``person_source_value``,
  ``location_id``, ``provider_id``).
- Blocks DuckDB file-reading and network table functions (``read_csv``,
  ``read_parquet``, ``read_json``, ``glob``, ``httpfs``, ``duckdb_secrets``).
- Enforces small-cell suppression (``min_cell_count >= 5``) on aggregate counts.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Any

import duckdb

from ._duckdb_compat import fetchone


_FORBIDDEN_SQL_KEYWORDS = re.compile(
    r"\b(CREATE|DROP|ALTER|INSERT|UPDATE|DELETE|TRUNCATE|REPLACE|MERGE|"
    r"ATTACH|DETACH|COPY|EXPORT|IMPORT|PRAGMA|SET|LOAD|INSTALL|CALL|VACUUM)\b",
    re.I,
)

_FORBIDDEN_FILE_FUNCTIONS = re.compile(
    r"\b(read_csv|read_csv_auto|read_parquet|read_json|read_json_auto|"
    r"read_text|read_blob|parquet_scan|csv_scan|glob|httpfs|duckdb_secrets)\s*\(",
    re.I,
)

_FORBIDDEN_PHI_COLUMNS = re.compile(
    r"\b([a-z0-9_]*_source_value|person_source_value|location_source_value|"
    r"provider_name|npi|dea|ssn|mrn)\b",
    re.I,
)

_FORBIDDEN_FILE_FROM = re.compile(r"\b(?:FROM|JOIN)\s*['\"]", re.I)
_FORBIDDEN_SELECT_STAR = re.compile(r"\bSELECT\s+(?:DISTINCT\s+)?\*|\.\s*\*", re.I)
_COUNT_COL_RE = re.compile(r"(?:^|_)(?:count|n|total|patients)(?:_|$)", re.I)

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class OmcpSecurityError(ValueError):
    """Raised when a query violates OMCP read-only or privacy guardrails."""


def validate_omcp_sql(sql: str) -> str:
    """Validate that ``sql`` is a single read-only SELECT/WITH query without PHI or file I/O."""
    cleaned = sql.strip().rstrip(";").strip()
    if not cleaned:
        raise OmcpSecurityError("Empty SQL query is not allowed.")
    if ";" in cleaned:
        raise OmcpSecurityError("Multiple SQL statements are not allowed.")
    if not re.match(r"^(SELECT|WITH)\b", cleaned, re.I):
        raise OmcpSecurityError("Only SELECT or WITH queries are permitted.")
    if _FORBIDDEN_SQL_KEYWORDS.search(cleaned):
        raise OmcpSecurityError("DDL/DML/configuration keywords are forbidden in OMCP.")
    if _FORBIDDEN_FILE_FUNCTIONS.search(cleaned) or _FORBIDDEN_FILE_FROM.search(cleaned):
        raise OmcpSecurityError("DuckDB file-reading and secret functions are forbidden in OMCP.")
    if _FORBIDDEN_SELECT_STAR.search(cleaned):
        raise OmcpSecurityError("SELECT * is forbidden in OMCP; name explicit non-PHI columns.")
    if _FORBIDDEN_PHI_COLUMNS.search(cleaned):
        raise OmcpSecurityError("Query references forbidden *_source_value or PHI columns.")
    return cleaned


@dataclass
class OmcpToolkit:
    """Privacy-preserving OMOP DuckDB query toolkit."""

    db_path: Path
    min_cell_count: int = 5

    def __post_init__(self) -> None:
        self.db_path = Path(self.db_path)
        if self.min_cell_count < 1:
            raise ValueError("min_cell_count must be >= 1.")

    def _connect(self) -> duckdb.DuckDBPyConnection:
        return duckdb.connect(str(self.db_path), read_only=True)

    def list_omop_tables(self) -> list[str]:
        """List available OMOP tables in the read-only DuckDB database."""
        with self._connect() as con:
            rows = con.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'main' ORDER BY table_name"
            ).fetchall()
        return [str(r[0]) for r in rows]

    def describe_omop_table(self, table: str) -> list[dict[str, str]]:
        """Return column names and types for ``table``, hiding ``*_source_value`` columns."""
        if not _IDENT_RE.match(table):
            raise OmcpSecurityError(f"Invalid table name: {table!r}")
        with self._connect() as con:
            rows = con.execute(f"DESCRIBE {table}").fetchall()
        return [
            {"column_name": str(r[0]), "column_type": str(r[1])}
            for r in rows
            if not _FORBIDDEN_PHI_COLUMNS.search(str(r[0]))
        ]

    def safe_aggregate_query(self, sql: str, *, max_rows: int = 200) -> list[dict[str, Any]]:
        """Execute a validated read-only query and suppress small integer counts."""
        validated = validate_omcp_sql(sql)
        with self._connect() as con:
            df = con.execute(f"SELECT * FROM ({validated}) AS _omcp LIMIT {int(max_rows)}").df()

        records: list[dict[str, Any]] = []
        for row in df.to_dict(orient="records"):
            suppressed: dict[str, Any] = {}
            for k, v in row.items():
                if (
                    _COUNT_COL_RE.search(k)
                    and isinstance(v, (int, float))
                    and not isinstance(v, bool)
                    and 0 < v < self.min_cell_count
                ):
                    suppressed[k] = f"<{self.min_cell_count}"
                else:
                    suppressed[k] = v
            records.append(suppressed)
        return records

    def site_missingness_summary(self, table: str, column: str) -> dict[str, Any]:
        """Return privacy-safe missingness counts/rates for a non-PHI column."""
        if not _IDENT_RE.match(table) or not _IDENT_RE.match(column):
            raise OmcpSecurityError("Invalid table or column identifier.")
        if _FORBIDDEN_PHI_COLUMNS.search(column):
            raise OmcpSecurityError(f"Column {column!r} is blocked by PHI policy.")
        with self._connect() as con:
            n_total, n_null = fetchone(con.execute(
                f"SELECT COUNT(*), SUM(CASE WHEN {column} IS NULL THEN 1 ELSE 0 END) FROM {table}"
            ))
        n_total = int(n_total or 0)
        n_null = int(n_null or 0)
        rate = float(n_null / n_total) if n_total > 0 else 0.0
        return {
            "table": table,
            "column": column,
            "n_total": f"<{self.min_cell_count}" if 0 < n_total < self.min_cell_count else n_total,
            "n_null": f"<{self.min_cell_count}" if 0 < n_null < self.min_cell_count else n_null,
            "missing_rate": round(rate, 4),
        }


def build_fastmcp_server(db_path: str | Path, *, min_cell_count: int = 5) -> Any:
    """Build a FastMCP server exposing the hardened OMCP toolkit (supports mcp 1.x and 2.x)."""
    fastmcp_cls: Any = None
    for mod_path in ("mcp.server.fastmcp", "mcp.fastmcp", "fastmcp"):
        try:
            mod = __import__(mod_path, fromlist=["FastMCP"])
            fastmcp_cls = getattr(mod, "FastMCP")
            break
        except ImportError:
            continue
    if fastmcp_cls is None:
        raise ImportError("No compatible `mcp` FastMCP package found.")

    toolkit = OmcpToolkit(db_path=Path(db_path), min_cell_count=min_cell_count)
    mcp = fastmcp_cls("omop-duck-db-omcp")
    mcp.tool()(toolkit.list_omop_tables)
    mcp.tool()(toolkit.describe_omop_table)
    mcp.tool()(toolkit.safe_aggregate_query)
    mcp.tool()(toolkit.site_missingness_summary)
    return mcp
