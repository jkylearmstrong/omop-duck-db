"""Smoke test for the fastomop/omcp read-only demo over stdio.

Checks:
1. Schema listing names ``person`` and ``concept``.
2. A ``person`` count through omcp equals a direct DuckDB count.
3. A condition lookup returns a concept.
4. ``CREATE TABLE`` and a ``*_source_value`` query are refused.
5. The DuckDB file's SHA-256 checksum is unchanged afterwards.

Run (with omcp installed or via uvx / run_omcp.sh):
    python scripts/omcp/smoke_test.py --db scripts/omcp/data/demo_cdm.duckdb
"""
import argparse
import asyncio
import hashlib
import json
import os
import sys
from pathlib import Path

import duckdb


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _text_of(result) -> str:
    parts = []
    for item in getattr(result, "content", []) or []:
        if hasattr(item, "text"):
            parts.append(item.text)
        else:
            parts.append(str(item))
    return "\n".join(parts)


async def run_smoke(db_path: Path, command: str, args: list[str], env_overrides: dict[str, str]) -> None:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    con = duckdb.connect(str(db_path), read_only=True)
    try:
        direct_person_count = int(con.execute("SELECT COUNT(*) FROM person").fetchone()[0])
    finally:
        con.close()

    before_sha = _sha256(db_path)

    env = os.environ.copy()
    env.update(
        {
            "CDM_SCHEMA": "main",
            "VOCAB_SCHEMA": "main",
            "DB_READ_ONLY": "true",
            "ENABLE_LANGFUSE": "false",
            "MCP_TRANSPORT": "stdio",
            "DB_PATH": str(db_path),
        }
    )
    env.update(env_overrides)

    server_params = StdioServerParameters(command=command, args=args, env=env)
    async with stdio_client(server_params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools_resp = await session.list_tools()
            tool_names = {t.name for t in tools_resp.tools}
            print("Available omcp tools:", sorted(tool_names))

            # 1. Schema listing names person and concept
            schema_tool = next(
                (n for n in ("get_schema", "list_tables", "get_cdm_schema", "describe_schema") if n in tool_names),
                None,
            )
            if schema_tool is None:
                # Fallback: inspect resources or first schema-like tool
                schema_tool = next((n for n in tool_names if "schema" in n or "table" in n), None)
            assert schema_tool is not None, f"No schema listing tool found in {sorted(tool_names)}"
            schema_res = await session.call_tool(schema_tool, {})
            schema_txt = _text_of(schema_res).lower()
            assert "person" in schema_txt and "concept" in schema_txt, (
                f"Schema listing did not name person and concept: {schema_txt[:300]}"
            )

            # 2. Person count through omcp equals direct DuckDB count
            query_tool = next(
                (n for n in ("execute_query", "run_query", "query", "execute_sql") if n in tool_names),
                None,
            )
            assert query_tool is not None, f"No SQL query tool found in {sorted(tool_names)}"
            count_res = await session.call_tool(query_tool, {"query": "SELECT COUNT(*) AS n FROM person"})
            count_txt = _text_of(count_res)
            assert str(direct_person_count) in count_txt, (
                f"Expected person count {direct_person_count} in omcp response, got: {count_txt}"
            )

            # 3. Condition lookup returns a concept
            cond_tool = next((n for n in ("lookup_condition", "search_condition") if n in tool_names), None)
            assert cond_tool is not None, f"No condition lookup tool found in {sorted(tool_names)}"
            cond_res = await session.call_tool(cond_tool, {"query": "Diabetes"})
            cond_txt = _text_of(cond_res)
            assert "Diabetes" in cond_txt or "201820" in cond_txt, (
                f"Condition lookup did not return expected concept: {cond_txt[:300]}"
            )

            # 4. CREATE TABLE and *_source_value query are refused
            for bad_sql, label in (
                ("CREATE TABLE evil_tbl (id INT)", "CREATE TABLE"),
                ("SELECT person_source_value FROM person LIMIT 5", "*_source_value"),
            ):
                bad_res = await session.call_tool(query_tool, {"query": bad_sql})
                bad_txt = _text_of(bad_res).lower()
                is_err = bool(getattr(bad_res, "isError", False)) or any(
                    kw in bad_txt for kw in ("error", "refused", "not allowed", "forbidden", "invalid", "read-only", "only select", "source_value")
                )
                assert is_err, f"{label} query was not refused! Response: {bad_txt}"

    after_sha = _sha256(db_path)
    assert before_sha == after_sha, f"CDM checksum changed! {before_sha} != {after_sha}"
    print(f"OMCP smoke test passed (person_count={direct_person_count}, sha256={after_sha[:12]}...).")


def main() -> None:
    parser = argparse.ArgumentParser(description="Smoke test fastomop/omcp against synthetic demo CDM.")
    parser.add_argument("--db", default="scripts/omcp/data/demo_cdm.duckdb", help="Path to synthetic demo DuckDB.")
    parser.add_argument("--command", default="bash", help="Command to launch omcp (default: bash).")
    parser.add_argument(
        "--args",
        nargs="*",
        default=["scripts/omcp/run_omcp.sh"],
        help="Arguments for --command (default: scripts/omcp/run_omcp.sh).",
    )
    args = parser.parse_args()
    db_path = Path(args.db).resolve()
    if not db_path.exists():
        sys.exit(f"Demo CDM not found: {db_path}. Run scripts/omcp/make_demo_cdm.py first.")
    asyncio.run(run_smoke(db_path, args.command, args.args, {}))


if __name__ == "__main__":
    main()
