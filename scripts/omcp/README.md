# OMCP Read-Only Demo (Synthetic Data Only)

This directory demonstrates connecting an MCP client (such as Claude Desktop) to an `omop-duck-db` synthetic DuckDB CDM through [`fastomop/omcp`](https://github.com/fastomop/omcp) (pinned at commit `4922d41`).

## Why non-default settings are required

`omcp` defaults are **unsafe** for `omop-duck-db` databases:

| Setting | `omcp` default | Pinned in `omcp.env` | Reason |
|---|---|---|---|
| `CDM_SCHEMA` / `VOCAB_SCHEMA` | `base` | `main` | `omop-duck-db` stores all CDM and vocabulary tables in `main`. |
| `DB_READ_ONLY` | `false` | `true` | Opens DuckDB with `access_mode = read_only`. |
| `ENABLE_LANGFUSE` | `true` | `false` | Disables sending tool inputs and query results to `cloud.langfuse.com`. |
| `MCP_TRANSPORT` | `stdio` | `stdio` | Local stdio transport for desktop MCP clients. |

In addition, `omcp` opens a single DuckDB file without `ATTACH`, so any vocabulary views into `central_vocab` must be materialized first (`make_demo_cdm.py` calls `materialize_vocabulary()`).

## Guardrails

- **Synthetic data only, never real patient data (including CBE).** `omcp` can send up to 1,000 query result rows per call to a language model.
- `run_omcp.sh` verifies that `cdm_source` carries the synthetic demo stamp (`omop-duck-db synthetic demo` / `SYNTHETIC_DEMO`) and refuses to start on any other database.
- Because `omcp` is pre-alpha and read-only mode does not block local file-reading DuckDB functions, run the server in an isolated container with only the synthetic file mounted and network disabled.

## Quick start

1. Build the synthetic demo CDM:

   ```bash
   python scripts/omcp/make_demo_cdm.py scripts/omcp/data/demo_cdm.duckdb
   ```

2. Run the smoke test (requires Python 3.13+, `uv`, `mcp`, and `duckdb`):

   ```bash
   python scripts/omcp/smoke_test.py --db scripts/omcp/data/demo_cdm.duckdb
   ```

3. For Claude Desktop, adapt `claude_desktop_config.example.json` with your local repository path.
