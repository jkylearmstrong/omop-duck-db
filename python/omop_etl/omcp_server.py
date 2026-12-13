"""Read-only OMOP Model Context Protocol (OMCP) server. **Experimental**: outside the stable API, may change in any release.

Lets an LLM or agent explore an OMOP CDM v5.4 DuckDB database. It lowers the risk of a leak; it does not make results
anonymous and does not check that they are aggregates:
- Rejects non-SELECT / DDL / DML statements (``CREATE``, ``DROP``, ``INSERT``,
  ``UPDATE``, ``DELETE``, ``ATTACH``, ``COPY``, ``EXPORT``, ``PRAGMA``).
- Blocks PHI / raw source columns (``*_source_value``, ``location_id``, ``provider_id``), identifying ones (street address,
  city, ZIP, coordinates, month / day / time of birth, date of death) and free text (``note_text``, ``value_as_string``).
- Blocks DuckDB file-reading and network table functions (``read_csv``,
  ``read_parquet``, ``read_json``, ``glob``, ``httpfs``, ``duckdb_secrets``).
  The database is also opened with external access off, so no query can reach a file or the network.
- Refuses ``SELECT *`` at any depth, whole-row references, columns taken by position and functions that collect values into
  one cell, since each would return blocked columns without naming them.
- Caps every result at ``MAX_ROWS`` (1000) rows and says so when rows were left out.
- Shows only the kind of a run-time error (conversion, overflow, invalid input), not its message, which can quote a value from
  the data or a count that suppression would hide. Errors found before any row is read (syntax, unknown table or column) are
  shown in full. Either way ``OmcpQueryError`` is raised.
- Suppresses counts below ``min_cell_count`` (default 5; 1 turns this off), whatever the column is called, when a count is
  returned as a number of any type (integer, decimal, float), aliased, cast to a numeric type, wrapped in ``COALESCE``, summed,
  or passed up from a CTE or subquery. A count of 0 is shown as 0: it says nobody matched, which identifies no one.
- Refuses a query whose select list (at any depth) turns a count into something else: text (``CAST(COUNT(*) AS VARCHAR)``,
  ``||``, ``concat``, ``format``), arithmetic other than a share of another count (``-COUNT(*)``, ``COUNT(*) * 1000``,
  ``COUNT(*) / 8``, ``COUNT(*) / (SELECT 1)``, ``COUNT(*) / MAX(1)``), comparisons, ``CASE`` or other functions. Each would
  return a small count in a form the suppression could not recognise. Filtering on a count in ``WHERE`` / ``HAVING`` is allowed.
- Allows a share (one count divided by another count, which may be cast, rounded or multiplied by a constant:
  ``ROUND(100.0 * COUNT(*) / (SELECT COUNT(*) FROM person), 1)``) only in the outermost ``SELECT``, and shows it only when
  neither its numerator nor its denominator is below ``min_cell_count``. The server runs the query with both counts added as
  hidden columns, checks them row by row, and drops them. This also covers a denominator made to equal 1.

Small-count suppression is a limited disclosure control, not differential privacy. It does not stop differencing (two allowed
queries subtracted), probing (``HAVING COUNT(*) = 3`` shows whether a group of 3 exists), or a mean of a 0/1 indicator
(``AVG(CASE WHEN ... THEN 1 ELSE 0 END)``), which is not a count and is returned as it is.

Results with one row per person, stay or event (``GROUP BY person_id``) are allowed. Such rows are individual-level data even
without names. Governance is the site's job, not this server's:

- Whatever a query returns goes to the model that asked and to its provider. Connect only a model that your data use agreement and
  IRB or privacy office allow to see individual-level data, for people who may see it themselves.
- Do not publish or pass on those rows. What leaves the site goes through the package's suppressed tables (minimum cell 11), not
  through this tool, whose own minimum is 5 and looks at one query at a time: two queries can be subtracted.
- The server keeps no log. Keep the assistant's transcript if your site needs a record of what was asked.

Who may connect (:func:`serve_omcp`, ``python -m omop_etl.omcp_server``):

- **Local only by default.** The default transport is stdio: the assistant's client starts the server as a child process on the
  site's own machine, under the account that may already read the database, and there is no network listener. An HTTP transport
  binds to the loopback address (127.0.0.1) unless ``allow_remote=True``.
- **Token check, opt in.** Set a shared secret of at least 32 characters in the environment variable ``OMCP_AUTH_TOKEN`` (or pass
  ``auth_token``): every HTTP request must then carry ``Authorization: Bearer <token>``, compared in constant time; anything else
  gets 401 before it reaches a tool. The token is never printed, logged or put in an error. ``allow_remote=True`` refuses to start
  without a token. The token is a shared secret, not per-user identity: a site that needs to know who asked puts the server behind
  its own authenticating gateway. A request with more than one ``Authorization`` header is refused.
- **Rotating or revoking the token.** The token is read once, when the server starts. To rotate it, or to revoke it after
  someone leaves, set a new ``OMCP_AUTH_TOKEN`` and restart the server; the old token stops working at the restart. Clients
  must be given the new token. There is no list of tokens and no per-client revocation.
- **Other accounts on the same machine.** A loopback HTTP listener without a token is open to every process on the machine,
  not just the analyst's. On a shared machine use stdio, or set a token even for loopback.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
import decimal
import json
import math
import numbers
import os
from pathlib import Path
import re
import sys
from typing import Any, Iterator
import warnings

import duckdb
import numpy as np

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
MAX_ROWS = 1000  # of any result, whatever max_rows asks for
_COUNTERS = {"count", "count_star", "count_if", "countif", "approx_count_distinct", "sum", "sum_no_overflow"}


class OmcpSecurityError(ValueError):
    """Raised when a query violates OMCP read-only or privacy guardrails."""


class OmcpQueryError(duckdb.Error):
    """A query failed. A run-time error names only its kind, not the values that caused it. A ``duckdb.Error``, so code that
    caught DuckDB errors still does."""


# Errors raised before any row is read (the query does not parse, names a table, column or function that does not exist, or
# reaches for a file or the network). Their messages hold only the query text and the schema, so they are passed on as they are.
_COMPILE_ERRORS = tuple(getattr(duckdb, n) for n in ("ParserException", "SyntaxException", "BinderException", "CatalogException",
                                                                "PermissionException")
                        if hasattr(duckdb, n))


def _run_error(exc: Exception) -> Exception:
    """The error to show for a failed query. A run-time error (a conversion, overflow or invalid input) can quote a value
    from the data, a count that suppression would hide, or a blocked column's contents (``CAST(COUNT(*)::VARCHAR || 'x' AS
    INTEGER)`` in ``HAVING`` shows the count), so only its kind is shown."""
    if isinstance(exc, _COMPILE_ERRORS):
        return OmcpQueryError(str(exc))
    kind = type(exc).__name__.replace("Exception", " error").strip()
    return OmcpQueryError(f"{kind} while running the query. The message is not shown because it can quote values from the data; "
                          f"check casts, divisions and arithmetic on the columns used.")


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


def _count_names(node: dict[str, Any]) -> set[str]:
    """Every name under which a count is passed on: aliases of expressions with a counter, and columns renamed by position."""
    names = {str(d["alias"]).lower() for d in _walk(node) if d.get("alias") and d.get("class") and _functions(d) & _COUNTERS}
    for d in _walk(node):  # WITH a(g, k) AS ... and FROM (...) AS a(g, k) rename the columns by position: treat them all as counts
        for key in ("aliases", "column_name_alias"):
            names |= {str(v).lower() for v in d.get(key) or []}
    return names


def _has_count(e: Any, names: set[str]) -> bool:
    refs = {str(d["column_names"][-1]).lower() for d in _walk(e) if d.get("class") == "COLUMN_REF" and d.get("column_names")}
    return bool(_functions(e) & _COUNTERS or refs & names or any(r.split("(")[0] in _COUNTERS for r in refs))


def _args(d: dict[str, Any]) -> list[Any]:
    """The arguments of a function node (``children`` before DuckDB 2.0, ``arguments`` of ``{name, expression}`` after)."""
    if d.get("children") is not None:
        return list(d["children"])
    return [a.get("expression", a) if isinstance(a, dict) else a for a in d.get("arguments") or []]


def _is_const(e: Any) -> bool:
    while isinstance(e, dict) and e.get("class") == "CAST":
        e = e.get("child")
    return isinstance(e, dict) and e.get("class") == "CONSTANT"


# wrappers whose first argument carries the value when every other argument is a constant
_VALUE_WRAPPERS = {"round", "coalesce", "ifnull", "nullif", "abs", "floor", "ceil", "ceiling", "trunc"}


def _peel(e: Any) -> Any:
    """``e`` without casts, value-keeping wrappers (ROUND(x, 1), NULLIF(x, 0), ...) and multiplication by a constant
    (``100.0 * x``): what is left decides whether ``e`` is a share."""
    while isinstance(e, dict):
        if e.get("class") == "CAST":
            e = e.get("child")
            continue
        if e.get("class") == "FUNCTION":
            name, args = str(e.get("function_name")).lower(), _args(e)
            if name in _VALUE_WRAPPERS and args and all(_is_const(a) for a in args[1:]):
                e = args[0]
                continue
            if name == "*" and len(args) == 2 and (_is_const(args[0]) or _is_const(args[1])):
                e = args[1] if _is_const(args[0]) else args[0]
                continue
        break
    return e


def _clean_count(e: Any, names: set[str]) -> bool:
    """A count returned as itself, with nothing around it but casts: a counter, a column holding a count, or a scalar subquery
    returning one."""
    while isinstance(e, dict) and e.get("class") == "CAST":
        e = e.get("child")
    if isinstance(e, dict) and e.get("class") == "SUBQUERY":
        sub = (e.get("subquery") or {}).get("node") or {}
        sel = sub.get("select_list") or []
        return sub.get("type") == "SELECT_NODE" and len(sel) == 1 and _clean_count(sel[0], names | _count_names(sub))
    return _has_count(e, names) and _count_misuse(e, names) is None


def _rate_parts(e: Any, names: set[str]) -> tuple[Any, Any] | None:
    """``(numerator, denominator)`` when ``e`` is a share: one count divided by another count, possibly cast, rounded or
    multiplied by a constant (``100.0 * COUNT(*) FILTER (...) / COUNT(*)``). Anything else that divides a count is not a share.
    Dividing by a constant, by a non-count or by arithmetic on counts would give a count back in a form the value check cannot
    recognise (``COUNT(*) / (SELECT 1)``, ``COUNT(*) / MAX(1)``), so such queries are refused, not treated as shares."""
    core = _peel(e)
    if not (isinstance(core, dict) and core.get("class") == "FUNCTION"
            and str(core.get("function_name")).lower() in ("/", "//", "divide")):
        return None
    args = [_peel(a) for a in _args(core)]
    if len(args) != 2 or not _clean_count(args[0], names) or not _clean_count(args[1], names):
        return None
    return args[0], args[1]  # the counts themselves, without the constants that scale them


def _top_select(node: dict[str, Any]) -> dict[str, Any] | None:
    """The outermost SELECT whose select list is the result, or None (a UNION and the like)."""
    while node.get("type") == "CTE_NODE":
        node = node.get("child") or {}
    return node if node.get("type") == "SELECT_NODE" else None


# what may stand between a count and the result: casts, COALESCE, rounding and aggregates of counts (SUM of per-group counts, MAX,
# ...). Each keeps a small count a small number, which the value check then suppresses.
_KEEPS_COUNT = _COUNTERS | {"min", "max", "avg", "mean", "median", "coalesce", "ifnull", "round", "floor", "ceil", "ceiling", "trunc", "abs"}


def _count_misuse(e: Any, names: set[str]) -> str | None:
    """The first operation in ``e`` that turns a count into something else (text, arithmetic, a comparison, CASE, another function),
    or None. A scalar subquery is judged on its own select list."""
    if isinstance(e, list):
        return next((m for m in (_count_misuse(v, names) for v in e) if m), None)
    if not isinstance(e, dict):
        return None
    cls = e.get("class")
    if cls == "SUBQUERY":
        return None
    if cls:
        name = str(e.get("function_name") or "").lower()
        keeps = (cls in ("CAST", "COLUMN_REF", "CONSTANT") or (cls == "OPERATOR" and e.get("type") == "OPERATOR_COALESCE")
                 or (cls in ("FUNCTION", "WINDOW") and name in _KEEPS_COUNT))
        if not keeps and _has_count(e, names):
            return name or str(e.get("type") or cls).lower()
    return next((m for m in (_count_misuse(v, names) for k, v in e.items() if k not in ("filter", "order_bys")) if m), None)


def _check_count_expressions(node: dict[str, Any]) -> None:
    """Refuse a query that returns a count, anywhere in its select lists, as anything but the count itself or a share of
    another count in the outermost SELECT (where the server can check the share's numerator and denominator)."""
    names = _count_names(node)
    top = _top_select(node)
    for d in _walk(node):
        if d.get("type") != "SELECT_NODE":
            continue
        for e in d.get("select_list") or []:
            if _rate_parts(e, names):
                if d is not top:
                    raise OmcpSecurityError("A share of counts (COUNT / COUNT) is allowed only in the outermost SELECT, where its "
                                            "numerator and denominator can be checked for small counts; compute it there.")
                if any(m.get("type") == "DISTINCT_MODIFIER" for m in d.get("modifiers") or []):
                    raise OmcpSecurityError("A share of counts cannot be combined with SELECT DISTINCT; drop DISTINCT or return "
                                            "the two counts.")
                continue
            bad = _count_misuse(e, names)
            if bad:
                raise OmcpSecurityError(f"A count may be returned only as a number, aliased, cast to a numeric type, summed or "
                                        f"divided by another count in the outermost SELECT; this query applies {bad!r} to a "
                                        f"count, which would get around small-count suppression. Return the count itself (or "
                                        f"filter on it in WHERE / HAVING).")


def _count_columns(node: dict[str, Any]) -> list[bool]:
    """For each output column, whether it holds a count (under any name, or passed up from a subquery)."""
    names = _count_names(node)
    while node.get("type") in ("SET_OPERATION_NODE", "CTE_NODE"):
        node = node.get("child") or node.get("left") or (node.get("children") or [{}])[0]
    return [_has_count(e, names) and not _rate_parts(e, names) for e in node.get("select_list") or []]


def _with_rate_parts(node: dict[str, Any]) -> tuple[str, list[tuple[int, str, str]]]:
    """The query with each share's numerator and denominator added as hidden columns at the end of the outermost SELECT,
    and ``(column index, numerator column, denominator column)`` for each share. Returns the query unchanged when there is
    no share."""
    names = _count_names(node)
    top = _top_select(node)
    if top is None:
        return "", []
    sel = top.get("select_list") or []
    parts = [(i, _rate_parts(e, names)) for i, e in enumerate(sel)]
    parts = [(i, rp) for i, rp in parts if rp]
    if not parts:
        return "", []
    root = copy.deepcopy(node)
    rtop = _top_select(root)
    hidden: list[tuple[int, str, str]] = []
    for i, (num, den) in parts:
        cols = (f"__omcp_num_{i}", f"__omcp_den_{i}")
        for expr, alias in zip((num, den), cols):
            x = copy.deepcopy(expr)
            x["alias"] = alias
            rtop["select_list"].append(x)
        hidden.append((i, *cols))
    con = duckdb.connect()
    try:
        sql = fetchone(con.execute("SELECT json_deserialize_sql(?::JSON)",
                                   [json.dumps({"error": False, "statements": [{"node": root}]})]))[0]
    finally:
        con.close()
    return str(sql), hidden


def _small_count(v: Any, k: int) -> bool:
    """Whether ``v`` is a whole number with 0 < v < k, whatever numeric type holds it (int, float, Decimal, numpy)."""
    if isinstance(v, (bool, np.bool_)) or not isinstance(v, (numbers.Real, decimal.Decimal)):
        return False
    try:
        x = float(v)
    except (TypeError, ValueError, OverflowError):
        return False
    return math.isfinite(x) and x.is_integer() and 0 < x < k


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
    _check_count_expressions(node)
    tables: set[str] = set()
    for d in _walk(node):
        if d.get("class") == "STAR":
            raise OmcpSecurityError("SELECT * is forbidden in OMCP; name explicit non-PHI columns.")
        if d.get("type") == "TABLE_FUNCTION":
            raise OmcpSecurityError("Table functions are forbidden in OMCP.")
        if d.get("class") == "POSITIONAL_REFERENCE" or (d.get("type") == "BASE_TABLE" and d.get("column_name_alias")):
            raise OmcpSecurityError("Columns taken by position (#1, or person AS t(a, b)) are forbidden in OMCP; name the columns.")
        if d.get("type") in ("BASE_TABLE", "SUBQUERY") and not d.get("class"):
            tables |= {str(d[k]).lower() for k in ("alias", "table_name") if d.get(k)}
    for d in _walk(node):
        if d.get("class") == "COLUMN_REF" and d.get("column_names") and str(d["column_names"][-1]).lower() in tables:
            raise OmcpSecurityError("A table name used as a column returns whole rows; name explicit non-PHI columns.")
    collectors = sorted(f for f in _functions(node) if _COLLECTORS.search(f))
    if collectors:
        raise OmcpSecurityError(f"Functions that collect row values are forbidden in OMCP: {collectors}.")
    return cleaned


@dataclass
class OmcpToolkit:
    """Read-only OMOP DuckDB query toolkit; see the module notes on what it does and does not protect."""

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

    def read_only_query(self, sql: str, *, max_rows: int = 200) -> list[dict[str, Any]]:
        """Execute a validated read-only query and suppress small counts (see the module notes for what counts as a count).

        At most ``max_rows`` rows come back, never more than 1000; a warning says when rows were left out. A result may have
        one row per person, stay or event. Those rows are individual-level data: use them for the analysis, do not publish them.
        """
        validated = validate_omcp_sql(sql)
        limit = min(int(max_rows), MAX_ROWS)
        node = _parse(validated)
        # a share is shown only when neither its numerator nor its denominator is a small count: the server runs the query with
        # both added as hidden columns, checks them, and drops them.
        with_parts, hidden = _with_rate_parts(node)
        with self._connect() as con:
            try:
                df = con.execute(f"SELECT * FROM ({with_parts or validated}) AS _omcp LIMIT {limit + 1}").df()
            except duckdb.Error as exc:
                err = _run_error(exc)
            else:
                err = None
        if err is not None:
            raise err  # outside the handler, so the original message is not attached as its context
        if len(df) > limit:
            df = df.head(limit)
            warnings.warn(f"only the first {limit} rows are returned: the query has more (the cap is {MAX_ROWS})", stacklevel=2)
        hidden_cols = [c for _, *cols in hidden for c in cols]
        rate_parts = {df.columns[i]: (n, d) for i, n, d in hidden}
        parts_df = df[hidden_cols] if hidden_cols else None
        df = df.drop(columns=hidden_cols) if hidden_cols else df

        is_count = _count_columns(node)
        known = len(is_count) == len(df.columns)
        count_cols = {c for c, yes in zip(df.columns, is_count) if yes} if known else set(df.columns)
        records: list[dict[str, Any]] = []
        for r, row in enumerate(df.to_dict(orient="records")):
            suppressed: dict[str, Any] = {}
            for k, v in row.items():
                if k in rate_parts and parts_df is not None:
                    n, d = (parts_df.iloc[r][c] for c in rate_parts[k])
                    small = _small_count(n, self.min_cell_count) or _small_count(d, self.min_cell_count)
                    suppressed[k] = f"<{self.min_cell_count}" if small else v
                    continue
                if k in count_cols and known and isinstance(v, (str, bytes)):
                    raise OmcpSecurityError(f"Column {k!r} returns a count as text, which would get around small-count suppression; "
                                            f"return it as a number.")
                if k in count_cols and isinstance(v, str) and not known:
                    small = bool(re.fullmatch(r"\s*\d+(\.0*)?\s*", v)) and 0 < float(v) < self.min_cell_count
                else:
                    small = k in count_cols and _small_count(v, self.min_cell_count)
                suppressed[k] = f"<{self.min_cell_count}" if small else v
            records.append(suppressed)
        return records

    def safe_aggregate_query(self, sql: str, *, max_rows: int = 200) -> list[dict[str, Any]]:
        """The old name of :meth:`read_only_query`. The result need not be an aggregate."""
        return self.read_only_query(sql, max_rows=max_rows)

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
    """Build a FastMCP server exposing the hardened OMCP toolkit (supports mcp 1.x and 2.x).

    The returned object has no access control of its own; start it with :func:`serve_omcp`, which keeps it local by default and
    can require a token.
    """
    fastmcp_cls: Any = None
    # mcp 2.x renamed FastMCP to MCPServer (mcp.server.mcpserver); mcp 1.x and the standalone fastmcp package keep FastMCP
    for mod_path, cls_name in (("mcp.server.mcpserver", "MCPServer"), ("mcp.server.fastmcp", "FastMCP"), ("mcp.fastmcp", "FastMCP"),
                               ("fastmcp", "FastMCP")):
        try:
            mod = __import__(mod_path, fromlist=[cls_name])
            fastmcp_cls = getattr(mod, cls_name)
            break
        except (ImportError, AttributeError):
            continue
    if fastmcp_cls is None:
        raise ImportError("No compatible `mcp` FastMCP package found.")

    toolkit = OmcpToolkit(db_path=Path(db_path), min_cell_count=min_cell_count)
    mcp = fastmcp_cls("omop-duck-db-omcp")
    mcp.tool()(toolkit.list_omop_tables)
    mcp.tool()(toolkit.describe_omop_table)

    def read_only_query(sql: str, max_rows: int = 200) -> dict[str, Any]:
        with warnings.catch_warnings(record=True) as caught:  # the client sees the result, not Python warnings
            warnings.simplefilter("always")
            rows = toolkit.read_only_query(sql, max_rows=max_rows)
        return {"rows": rows, "notes": [str(w.message) for w in caught if w.category is UserWarning]}

    read_only_query.__doc__ = OmcpToolkit.read_only_query.__doc__
    mcp.tool()(read_only_query)
    mcp.tool()(toolkit.site_missingness_summary)
    return mcp


# --- Who may connect: local by default, optional bearer token ------------------------------------------------------------

AUTH_TOKEN_ENV = "OMCP_AUTH_TOKEN"
MIN_TOKEN_LENGTH = 32
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_TRANSPORTS = ("stdio", "streamable-http", "sse")


class OmcpAuthError(ValueError):
    """The server was asked to start in a way that would let unauthenticated clients in; nothing was started."""


class BearerTokenMiddleware:
    """ASGI middleware: every HTTP or WebSocket request must carry ``Authorization: Bearer <token>``, else 401.

    The comparison is constant-time (:func:`hmac.compare_digest`) and the token is never echoed, logged or shown in ``repr``.
    Lifespan events pass through so the wrapped app can start and stop.
    """

    def __init__(self, app: Any, token: str):
        _check_token(token)
        self._app = app
        self._expected = b"Bearer " + token.encode("utf-8")

    def __repr__(self) -> str:
        return f"{type(self).__name__}(app={self._app!r}, token=<hidden>)"

    def _authorized(self, scope: dict) -> bool:
        import hmac

        got = [value for name, value in scope.get("headers") or () if name.lower() == b"authorization"]
        # exactly one Authorization header: with two, a proxy and this check could each read a different one
        if len(got) != 1:
            return False
        return hmac.compare_digest(got[0], self._expected)

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope.get("type") not in ("http", "websocket") or self._authorized(scope):
            await self._app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        body = b'{"error": "unauthorized"}'
        await send({"type": "http.response.start", "status": 401,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
                                (b"www-authenticate", b'Bearer realm="omcp"')]})
        await send({"type": "http.response.body", "body": body})


def _check_token(token: str | None) -> None:
    if not isinstance(token, str) or len(token.strip()) < MIN_TOKEN_LENGTH or token != token.strip():
        raise OmcpAuthError(f"The OMCP token must be at least {MIN_TOKEN_LENGTH} characters with no surrounding spaces "
                            "(for example: python -c \"import secrets; print(secrets.token_urlsafe(32))\").")


def resolve_auth_token(auth_token: str | None = None) -> str | None:
    """The token to require: ``auth_token`` if given, else ``$OMCP_AUTH_TOKEN``, else None (no token check). A token that is
    set but too short raises :class:`OmcpAuthError` rather than running without a check.

    An explicit ``auth_token=""`` is refused: it would otherwise switch the check off even when ``$OMCP_AUTH_TOKEN`` is set.
    Pass ``None`` (the default) to use the environment. An empty ``$OMCP_AUTH_TOKEN`` counts as not set, as in a shell."""
    if auth_token is not None:
        if auth_token == "":
            raise OmcpAuthError("auth_token='' is not a token: pass None to use $" + AUTH_TOKEN_ENV + ", or a token of at least "
                                f"{MIN_TOKEN_LENGTH} characters.")
        _check_token(auth_token)
        return auth_token
    token = os.environ.get(AUTH_TOKEN_ENV)
    if token is None or token == "":
        return None
    _check_token(token)
    return token


def _check_listen(host: str, allow_remote: bool, token: str | None) -> None:
    """The rules every HTTP listener follows: loopback unless ``allow_remote``, and ``allow_remote`` only with a token."""
    if host not in _LOOPBACK_HOSTS and not allow_remote:
        raise OmcpAuthError(f"Refusing to listen on {host!r}: the OMCP server is local-only by default. Use host='127.0.0.1', or "
                            f"allow_remote=True with a token in ${AUTH_TOKEN_ENV}.")
    if allow_remote and not token:
        raise OmcpAuthError(f"allow_remote=True needs a token: set ${AUTH_TOKEN_ENV} (at least {MIN_TOKEN_LENGTH} characters).")


def omcp_http_app(server: Any, *, transport: str = "streamable-http", auth_token: str | None = None,
                  host: str = "127.0.0.1", allow_remote: bool = False) -> Any:
    """The ASGI app of ``server`` for an HTTP transport, wrapped in :class:`BearerTokenMiddleware` when a token is set.

    ``host`` is where the caller will serve the app. The same rules as :func:`serve_omcp` apply, so this helper is not a way
    around them: a non-loopback ``host`` needs ``allow_remote=True``, and ``allow_remote=True`` needs a token
    (``auth_token`` or ``$OMCP_AUTH_TOKEN``); otherwise :class:`OmcpAuthError` before any app is made. The caller must then
    serve it on that ``host``: the app cannot see where it is served."""
    if transport not in ("streamable-http", "sse"):
        raise ValueError(f"transport must be 'streamable-http' or 'sse' for an HTTP app; got {transport!r}.")
    token = resolve_auth_token(auth_token)
    _check_listen(host, allow_remote, token)
    make = server.streamable_http_app if transport == "streamable-http" else server.sse_app
    try:
        app = make(host=host)  # mcp 2.x: the host sets its DNS-rebinding protection
    except TypeError:  # mcp 1.x reads the host from the server's settings
        app = make()
    return BearerTokenMiddleware(app, token) if token else app


def serve_omcp(db_path: str | Path, *, transport: str = "stdio", host: str = "127.0.0.1", port: int = 8000,
               allow_remote: bool = False, auth_token: str | None = None, min_cell_count: int = 5) -> None:
    """Run the OMCP server. Local only unless asked otherwise; a token check when a token is set.

    ``transport="stdio"`` (default): the assistant's client starts this process on the same machine; no network listener, so
    access is whatever the operating-system account allows (a token is not used and a note says so).
    ``"streamable-http"`` / ``"sse"``: listens on ``host:port``. ``host`` must be a loopback address unless
    ``allow_remote=True``, and ``allow_remote=True`` refuses to start without a token (``auth_token`` or ``$OMCP_AUTH_TOKEN``).
    When a token is set every request needs ``Authorization: Bearer <token>``. Raises :class:`OmcpAuthError` before anything
    listens when these rules are not met.
    """
    if transport not in _TRANSPORTS:
        raise ValueError(f"transport must be one of {_TRANSPORTS}; got {transport!r}.")
    token = resolve_auth_token(auth_token)
    if transport == "stdio":
        if token:
            warnings.warn("OMCP over stdio has no network listener; the token is not used (access is the local account's).",
                          UserWarning, stacklevel=2)
        build_fastmcp_server(db_path, min_cell_count=min_cell_count).run("stdio")
        return
    _check_listen(host, allow_remote, token)
    import uvicorn

    app = omcp_http_app(build_fastmcp_server(db_path, min_cell_count=min_cell_count), transport=transport, auth_token=token,
                        host=host, allow_remote=allow_remote)
    uvicorn.run(app, host=host, port=int(port), log_level="warning")


def main(argv: list[str] | None = None) -> int:
    """``python -m omop_etl.omcp_server DB [--transport ...] [--host ...] [--port ...] [--allow-remote]``. The token is read
    from ``$OMCP_AUTH_TOKEN`` only, never from the command line, where other users of the machine could see it."""
    import argparse

    ap = argparse.ArgumentParser(prog="python -m omop_etl.omcp_server", description="Read-only OMCP server (experimental).")
    ap.add_argument("db_path")
    ap.add_argument("--transport", choices=_TRANSPORTS, default="stdio")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--allow-remote", action="store_true", help=f"listen on a non-loopback host (needs ${AUTH_TOKEN_ENV})")
    ap.add_argument("--min-cell-count", type=int, default=5)
    a = ap.parse_args(argv)
    try:
        serve_omcp(a.db_path, transport=a.transport, host=a.host, port=a.port, allow_remote=a.allow_remote,
                   min_cell_count=a.min_cell_count)
    except OmcpAuthError as e:
        print(f"omcp_server: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
