"""Hardened, privacy-preserving OMOP Model Context Protocol (OMCP) server.

Provides read-only, aggregate-safe DuckDB tools for LLM/agent exploration of
OMOP CDM v5.4 databases:
- Rejects non-SELECT / DDL / DML statements (``CREATE``, ``DROP``, ``INSERT``,
  ``UPDATE``, ``DELETE``, ``ATTACH``, ``COPY``, ``EXPORT``, ``PRAGMA``).
- Blocks PHI / raw source columns (``*_source_value``, ``location_id``, ``provider_id``), identifying ones (street address,
  city, ZIP, coordinates, month / day / time of birth, date of death) and free text (``note_text``, ``value_as_string``).
- Blocks DuckDB file-reading and network table functions (``read_csv``,
  ``read_parquet``, ``read_json``, ``glob``, ``httpfs``, ``duckdb_secrets``).
  The database is also opened with external access off, so no query can reach a file or the network.
- Accepts aggregate queries only: a query whose rows are patient rows, or that has one row per person, stay or event
  (``GROUP BY person_id``), is refused. A per-person subquery under an outer aggregate is fine. Also refused are ``SELECT *`` at any depth,
  whole-row references and functions that collect values into one cell.
- Suppresses counts below ``min_cell_count`` (default 5), whatever the column is called.

These checks stop accidental disclosure, not a determined user: two allowed queries can be subtracted from each other, and a
group of one person still shows as a row with a suppressed count. Expose the server only to people who may see the data.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import json
from pathlib import Path
import re
from typing import Any, Iterator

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
    r"location_id|provider_id|provider_name|care_site_name|npi|dea|ssn|mrn|"
    r"address_[12]|city|zip|county|latitude|longitude|birth_datetime|month_of_birth|day_of_birth|death_date|death_datetime|"
    r"note_title|note_text|snippet|lexical_variant|value_as_string)\b",
    re.I,
)

_FORBIDDEN_FILE_FROM = re.compile(r"\b(?:FROM|JOIN)\s*['\"]", re.I)
_FORBIDDEN_SELECT_STAR = re.compile(r"\bSELECT\s+(?:DISTINCT\s+)?\*|\.\s*\*", re.I)

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


_COLLECTORS = re.compile(r"list|agg$|group_concat|histogram|^(arg_)?(max|min)_by$|^arg_(max|min)|^(first|last|any_value|arbitrary)$|"
                         r"approx_top_k|json|struct_pack|^row$|^map", re.I)
# one value per person, stay or event: may be counted, joined and filtered on, but not returned or grouped by in the result
_ROW_IDS = re.compile(r"^(rowid|(person|subject|patient|visit_detail|measurement|observation|observation_period|note|note_nlp|specimen|"
                      r"episode|cost|payer_plan_period|\w+_era|\w+_occurrence|\w+_exposure)_id)$", re.I)
_ID_SAFE = {"count", "count_star", "count_if", "countif", "approx_count_distinct"}
_COUNTERS = {"count", "count_star", "count_if", "countif", "approx_count_distinct", "sum", "sum_no_overflow"}


class OmcpSecurityError(ValueError):
    """Raised when a query violates OMCP read-only or privacy guardrails."""


@lru_cache(maxsize=1)
def _aggregate_functions() -> frozenset[str]:
    con = duckdb.connect()
    try:
        rows = con.execute("SELECT DISTINCT lower(function_name) FROM duckdb_functions() WHERE function_type = 'aggregate'").fetchall()
    finally:
        con.close()
    return frozenset(str(r[0]) for r in rows) | {"count_star"}


def _parse(sql: str) -> dict[str, Any]:
    """The query as DuckDB's own parser reads it, so comments, quoting and nesting cannot hide anything."""
    con = duckdb.connect()
    try:
        out = json.loads(fetchone(con.execute("SELECT json_serialize_sql(?::VARCHAR)", [sql]))[0])
    finally:
        con.close()
    if out.get("error") or len(out.get("statements") or []) != 1:
        raise OmcpSecurityError("The query could not be parsed as one SELECT statement.")
    return out["statements"][0]["node"]


def _walk(x: Any) -> Iterator[dict[str, Any]]:
    if isinstance(x, dict):
        yield x
        for v in x.values():
            yield from _walk(v)
    elif isinstance(x, list):
        for v in x:
            yield from _walk(v)


def _functions(x: Any, *, windows: bool = True) -> set[str]:
    return {str(d["function_name"]).lower() for d in _walk(x)
            if d.get("class") == "FUNCTION" or (windows and d.get("class") == "WINDOW")}


def _uses(x: Any, ids: set[str]) -> bool:
    """Whether an expression carries a row identifier, other than inside a count."""
    if isinstance(x, list):
        return any(_uses(v, ids) for v in x)
    if not isinstance(x, dict):
        return False
    if x.get("class") == "FUNCTION" and str(x["function_name"]).lower() in _ID_SAFE:
        return False
    if x.get("class") == "COLUMN_REF":
        name = str((x.get("column_names") or [""])[-1])
        return bool(_ROW_IDS.match(name)) or name.lower() in ids
    return any(_uses(v, ids) for v in x.values())


def _branches(node: Any) -> list[list[Any]]:
    """The select lists of a query node, one per branch of a UNION."""
    if not isinstance(node, dict):
        return []
    if node.get("type") == "CTE_NODE":
        return _branches(node.get("child"))
    if node.get("type") == "SET_OPERATION_NODE":
        return [b for p in node.get("children") or [node.get("left"), node.get("right")] for b in _branches(p)]
    return [node.get("select_list") or []]


def _renamed_ids(node: Any) -> set[str]:
    """Every other name a row identifier goes by in the query: ``person_id AS p``, ``WITH a(p) AS ...``, ``(...) AS t(p)``."""
    ids: set[str] = set()
    while True:
        new: set[str] = set()
        for d in _walk(node):
            if d.get("class") and d.get("alias") and _uses(d, ids):
                new.add(str(d["alias"]).lower())
            renamed = [str(v).lower() for v in d.get("aliases") or d.get("column_name_alias") or []]
            if renamed:
                inner = d.get("query_node") or ((d.get("query") or d.get("subquery")) or {}).get("node") or d.get("query")
                branches = _branches(inner)
                if not branches or any(len(b) < len(renamed) for b in branches):
                    new |= set(renamed)  # a renamed table: which name is the identifier is not known
                else:
                    new |= {v for i, v in enumerate(renamed) if any(_uses(b[i], ids) for b in branches)}
        if new <= ids:
            return ids
        ids |= new


def _returns_aggregates(node: Any, ctes: dict[str, bool], ids: set[str]) -> bool:
    """Whether every row of a query node is an aggregate over people, or comes from a subquery or CTE whose rows are."""
    if not isinstance(node, dict):
        return False
    ctes = dict(ctes)
    for entry in (node.get("cte_map") or {}).get("map") or []:
        value = entry["value"]
        inner = value.get("query_node") or (value.get("query") or {}).get("node")
        ctes[str(entry["key"]).lower()] = _returns_aggregates(inner, ctes, ids)
    kind = node.get("type")
    if kind == "CTE_NODE":  # some parser versions nest the WITH clause
        ctes[str(node.get("cte_name", "")).lower()] = _returns_aggregates(node.get("query"), ctes, ids)
        return _returns_aggregates(node.get("child"), ctes, ids)
    if kind == "SET_OPERATION_NODE":
        return all(_returns_aggregates(p, ctes, ids) for p in node.get("children") or [node.get("left"), node.get("right")])
    if kind != "SELECT_NODE":
        return False
    selected = node.get("select_list") or []
    if _uses(selected, ids) or _uses(node.get("group_expressions"), ids):
        return False
    # a subquery in the select list returns its own rows, aggregated or not
    nested = [e for e in selected if any(d.get("class") == "SUBQUERY" for d in _walk(e))]
    for d in _walk(nested):
        if d.get("class") == "SUBQUERY" and not _returns_aggregates((d.get("subquery") or {}).get("node"), ctes, ids):
            return False
    if _functions([e for e in selected if e not in nested], windows=False) & _aggregate_functions():
        return True

    def aggregated(t: Any) -> bool:
        kind = t.get("type") if isinstance(t, dict) else None
        if kind == "BASE_TABLE":
            return ctes.get(str(t.get("table_name", "")).lower(), False)
        if kind == "SUBQUERY":
            return _returns_aggregates((t.get("subquery") or {}).get("node"), ctes, ids)
        if kind == "JOIN":
            return aggregated(t.get("left")) and aggregated(t.get("right"))
        return kind == "EMPTY"

    return aggregated(node.get("from_table"))


def _count_columns(node: dict[str, Any]) -> list[bool]:
    """For each output column, whether it holds a count (under any name, or passed up from a subquery)."""
    names = {str(d["alias"]).lower() for d in _walk(node) if d.get("alias") and d.get("class") and _functions(d) & _COUNTERS}
    for d in _walk(node):  # WITH a(g, k) AS ... and FROM (...) AS a(g, k) rename the columns by position: treat them all as counts
        for key in ("aliases", "column_name_alias"):
            names |= {str(v).lower() for v in d.get(key) or []}
    while node.get("type") in ("SET_OPERATION_NODE", "CTE_NODE"):
        node = node.get("child") or node.get("left") or (node.get("children") or [{}])[0]

    def is_count(e: Any) -> bool:
        if _functions(e) & {"/", "//", "divide"}:
            return False  # a rate
        refs = {str(d["column_names"][-1]).lower() for d in _walk(e) if d.get("class") == "COLUMN_REF" and d.get("column_names")}
        return bool(_functions(e) & _COUNTERS or refs & names or any(r.split("(")[0] in _COUNTERS for r in refs))

    return [is_count(e) for e in node.get("select_list") or []]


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
    node = _parse(cleaned)
    tables: set[str] = set()
    for d in _walk(node):
        if d.get("class") == "STAR":
            raise OmcpSecurityError("SELECT * is forbidden in OMCP; name explicit non-PHI columns.")
        if d.get("type") == "TABLE_FUNCTION":
            raise OmcpSecurityError("Table functions are forbidden in OMCP.")
        if d.get("type") in ("BASE_TABLE", "SUBQUERY") and not d.get("class"):
            tables |= {str(d[k]).lower() for k in ("alias", "table_name") if d.get(k)}
    for d in _walk(node):
        if d.get("class") == "COLUMN_REF" and len(d.get("column_names") or []) == 1 and str(d["column_names"][0]).lower() in tables:
            raise OmcpSecurityError("A table name used as a column returns whole rows; name explicit non-PHI columns.")
    collectors = sorted(f for f in _functions(node) if _COLLECTORS.search(f))
    if collectors:
        raise OmcpSecurityError(f"Functions that collect row values are forbidden in OMCP: {collectors}.")
    if not _returns_aggregates(node, {}, _renamed_ids(node)):
        raise OmcpSecurityError("Only aggregate queries are allowed in OMCP: this one returns patient rows, or one row per person, "
                                "stay or event. Use COUNT, AVG, ... over groups of people.")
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
        return duckdb.connect(str(self.db_path), read_only=True, config={"enable_external_access": "false"})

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

        is_count = _count_columns(_parse(validated))
        count_cols = {c for c, yes in zip(df.columns, is_count) if yes} if len(is_count) == len(df.columns) else set(df.columns)
        records: list[dict[str, Any]] = []
        for row in df.to_dict(orient="records"):
            suppressed: dict[str, Any] = {}
            for k, v in row.items():
                if (
                    isinstance(v, (int, float))
                    and not isinstance(v, bool)
                    and 0 < v < self.min_cell_count
                    and k in count_cols
                    and float(v).is_integer()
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
        small = any(0 < n < self.min_cell_count for n in (n_total, n_null))
        rate = float(n_null / n_total) if n_total > 0 else 0.0
        return {
            "table": table,
            "column": column,
            "n_total": f"<{self.min_cell_count}" if 0 < n_total < self.min_cell_count else n_total,
            "n_null": f"<{self.min_cell_count}" if 0 < n_null < self.min_cell_count else n_null,
            "missing_rate": None if small else round(rate, 4),  # times n_total it would give the suppressed count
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
