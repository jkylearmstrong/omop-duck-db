"""Generates the shipped cohorts in ATLAS / WebAPI on PostgreSQL and checks they match the package's own run on DuckDB.

WebAPI refuses DuckDB sources ("Unsupported data source dialect: duckdb"), so ATLAS works with a DuckDB CDM through a copy of
it in PostgreSQL. This script does the whole path against the local stack in this folder (docker-compose.yml):

    docker compose -f scripts/atlas/docker-compose.yml up -d postgres webapi
    python scripts/atlas/make_cdm.py scripts/atlas/data/cdm.duckdb           # or your own CDM DuckDB file
    python scripts/atlas/atlas_parity.py --duckdb scripts/atlas/data/cdm.duckdb

1. copies every table of the DuckDB file into the PostgreSQL schema ``cdm`` (``omop_etl.embedded_postgres.store_site``,
   checked value by value);
2. creates the WebAPI results tables in schema ``results`` (from WebAPI's own ``/ddl/results``) and schema ``temp``;
3. registers the CDM as a WebAPI source (rows in ``webapi.source`` / ``webapi.source_daimon``, then ``/source/refresh``) and
   empties WebAPI's generation cache for it: WebAPI keys that cache by definition and source, not by data, so after a reload
   it would otherwise return the cohorts of the previous load;
4. imports each ``inst/cohorts/*.circe.json``, asks WebAPI to generate it on that source and waits for it;
5. runs the same JSON with the package's Circe compiler (``omop_etl.circe.execute_circe_cohort``) on a copy of the DuckDB file
   and compares the cohort rows (subject, start, end).

Exit code 0 only when every cohort generated in WebAPI and matched the DuckDB rows exactly. A definition the package's compiler
refuses (an unsupported Circe feature) is reported and, unless ``--strict``, does not fail the run. Synthetic or local data only:
the PostgreSQL copy and the WebAPI tables hold the CDM in full. Credentials default to the stack's throwaway ones; for another
PostgreSQL pass ``--pg-url`` (SQLAlchemy URL or ``env:NAME``) and ``--jdbc`` (as WebAPI's container reaches that server).
Expected runtime on the fixture: under a minute once WebAPI is up (WebAPI's first start takes 1-3 minutes).
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "python"))

STACK_PG = "postgresql+psycopg2://ohdsi:ohdsi_local_only@127.0.0.1:15432/ohdsi"  # secret-scan:allow (local throwaway stack)
STACK_JDBC = "jdbc:postgresql://postgres:5432/ohdsi?user=ohdsi&password=ohdsi_local_only"
DAIMONS = {0: "cdm", 1: "cdm", 2: "results", 5: "temp"}   # CDM, Vocabulary, Results, Temp


def call(base: str, method: str, path: str, body=None, timeout: int = 120):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(base.rstrip("/") + path, data=data, method=method,
                                 headers={"Content-Type": "application/json", "Accept": "application/json, text/plain"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # the stack is local: never through a proxy
    try:
        with opener.open(req, timeout=timeout) as r:
            raw = r.read().decode()
            return json.loads(raw) if raw.strip().startswith(("{", "[")) else raw
    except urllib.error.HTTPError as exc:
        raise SystemExit(f"{method} {path} -> HTTP {exc.code}: {exc.read().decode()[:600]}")


def wait_ready(base: str, seconds: int) -> dict:
    deadline, last = time.time() + seconds, ""
    while time.time() < deadline:
        try:
            info = call(base, "GET", "/info", timeout=10)
            if isinstance(info, dict):
                return info
        except (SystemExit, OSError) as exc:
            last = str(exc)
        time.sleep(5)
    raise SystemExit(f"WebAPI at {base} not ready after {seconds}s ({last})")


def load_cdm(pg_url: str, duckdb_path: Path) -> int:
    from omop_etl.embedded_postgres import store_site

    report = store_site(pg_url, duckdb_path, "cdm", tables="all")
    rows = sum(x["rows"] for x in report.attrs["load"])
    print(f"CDM copied to PostgreSQL schema cdm: {len(report.attrs['load'])} tables, {rows} rows, checked value by value")
    return rows


def clear_webapi_caches(pg_url: str, source_key: str) -> None:
    import psycopg2

    from omop_etl.embedded_postgres import _pg

    conn = psycopg2.connect(_pg(pg_url)[1])
    try:
        with conn, conn.cursor() as cur:
            cur.execute("SELECT source_id FROM webapi.source WHERE source_key = %s", (source_key,))
            hit = cur.fetchone()
            if hit:
                sid = hit[0]
                # WebAPI caches generations by definition hash and source, not by data: after a reload it would hand back
                # the old rows (seen on 2.15: a reloaded CDM still generated the cohorts of the previous load).
                cur.execute("DELETE FROM webapi.generation_cache WHERE source_id = %s", (sid,))
                cur.execute("DELETE FROM webapi.cdm_cache WHERE source_id = %s", (sid,))
                cur.execute("DELETE FROM webapi.achilles_cache WHERE source_id = %s", (sid,))
            for t in ("cohort_cache", "cohort_inclusion_result_cache", "cohort_inclusion_stats_cache",
                      "cohort_summary_stats_cache", "cohort_censor_stats_cache"):
                cur.execute("SELECT to_regclass(%s) IS NOT NULL", (f"results.{t}",))
                if cur.fetchone()[0]:
                    cur.execute(f"DELETE FROM results.{t}")
    finally:
        conn.close()


def setup_results_and_source(base: str, pg_url: str, source_key: str, source_name: str, jdbc: str) -> None:
    import psycopg2

    from omop_etl.embedded_postgres import _pg

    ddl = call(base, "GET", "/ddl/results?dialect=postgresql&schema=results&vocabSchema=cdm&tempSchema=temp&initConceptHierarchy=false")
    _, dsn = _pg(pg_url)
    conn = psycopg2.connect(dsn)
    try:
        with conn, conn.cursor() as cur:
            cur.execute("CREATE SCHEMA IF NOT EXISTS results; CREATE SCHEMA IF NOT EXISTS temp;")
            cur.execute("SELECT to_regclass('results.cohort') IS NOT NULL")
            if not cur.fetchone()[0]:          # WebAPI's DDL is not re-runnable (its indexes have no IF NOT EXISTS)
                cur.execute(ddl)
            cur.execute("SELECT source_id FROM webapi.source WHERE source_key = %s", (source_key,))
            hit = cur.fetchone()
            if hit:
                sid = hit[0]
                cur.execute("UPDATE webapi.source SET source_name = %s, source_connection = %s, source_dialect = 'postgresql', "
                            "deleted_date = NULL WHERE source_id = %s", (source_name, jdbc, sid))
                cur.execute("DELETE FROM webapi.source_daimon WHERE source_id = %s", (sid,))
            else:
                cur.execute("INSERT INTO webapi.source (source_name, source_key, source_connection, source_dialect) "
                            "VALUES (%s, %s, %s, 'postgresql') RETURNING source_id", (source_name, source_key, jdbc))
                sid = cur.fetchone()[0]
            for daimon, schema in DAIMONS.items():
                cur.execute("INSERT INTO webapi.source_daimon (source_id, daimon_type, table_qualifier, priority) VALUES (%s, %s, %s, 1)",
                            (sid, daimon, schema))
    finally:
        conn.close()
    clear_webapi_caches(pg_url, source_key)
    call(base, "GET", "/source/refresh")
    keys = [s.get("sourceKey") for s in call(base, "GET", "/source/sources")]
    if source_key not in keys:
        raise SystemExit(f"WebAPI does not list source {source_key} after refresh: {keys}")
    print(f"WebAPI source {source_key} registered (results tables in schema results)")


def generate_in_webapi(base: str, source_key: str, name: str, expr: dict, wait: int) -> tuple[int, dict]:
    created = call(base, "POST", "/cohortdefinition", {"name": name, "description": "scripts/atlas/atlas_parity.py",
                                                       "expressionType": "SIMPLE_EXPRESSION", "expression": expr})
    cid = created["id"]
    call(base, "GET", f"/cohortdefinition/{cid}/generate/{source_key}")
    deadline = time.time() + wait
    while time.time() < deadline:
        info = [i for i in call(base, "GET", f"/cohortdefinition/{cid}/info") if i.get("id", {}).get("cohortDefinitionId") == cid]
        if info:
            status = info[0].get("status")
            if status == "COMPLETE":
                return cid, info[0]
            if status == "FAILED":
                raise SystemExit(f"WebAPI generation of {name} failed: {info[0].get('failMessage') or info[0]}")
        time.sleep(2)
    raise SystemExit(f"WebAPI generation of {name} did not complete in {wait}s")


def webapi_rows(pg_url: str, cid: int) -> list[tuple]:
    import psycopg2

    from omop_etl.embedded_postgres import _pg

    conn = psycopg2.connect(_pg(pg_url)[1])
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT subject_id, cohort_start_date, cohort_end_date FROM results.cohort WHERE cohort_definition_id = %s", (cid,))
            return sorted((int(a), str(b), str(c)) for a, b, c in cur.fetchall())
    finally:
        conn.close()


def duckdb_rows(con, expr: dict, cohort_id: int) -> list[tuple]:
    from omop_etl.circe import execute_circe_cohort

    df = execute_circe_cohort(con, expr, target_cohort_id=cohort_id, cohort_table="atlas_parity_cohort")
    return sorted((int(r.subject_id), str(r.cohort_start_date)[:10], str(r.cohort_end_date)[:10]) for r in df.itertuples(index=False))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--duckdb", required=True, help="CDM DuckDB file (read; a temporary copy is used for the DuckDB run)")
    ap.add_argument("--webapi", default="http://127.0.0.1:18080/WebAPI")
    ap.add_argument("--pg-url", default=STACK_PG, help="SQLAlchemy URL (or env:NAME) of the PostgreSQL WebAPI uses (default: the stack's)")
    ap.add_argument("--jdbc", default=STACK_JDBC, help="JDBC URL WebAPI uses to reach that PostgreSQL (default: the stack's)")
    ap.add_argument("--source-key", default="ODDB")
    ap.add_argument("--source-name", default="omop-duck-db CDM (PostgreSQL copy)")
    ap.add_argument("--cohorts", default=str(ROOT / "inst" / "cohorts"))
    ap.add_argument("--wait", type=int, default=300, help="seconds to wait for WebAPI to come up, and for each generation")
    ap.add_argument("--skip-load", action="store_true", help="the CDM is already in schema cdm and the source registered")
    ap.add_argument("--strict", action="store_true", help="also fail when the package's compiler refuses a definition")
    ap.add_argument("--out", help="write the comparison as JSON here")
    a = ap.parse_args(argv)

    import duckdb

    info = wait_ready(a.webapi, a.wait)
    print("WebAPI version:", info.get("version"))
    if not a.skip_load:
        load_cdm(a.pg_url, Path(a.duckdb))
        setup_results_and_source(a.webapi, a.pg_url, a.source_key, a.source_name, a.jdbc)
    else:
        clear_webapi_caches(a.pg_url, a.source_key)
    tmp = Path(tempfile.mkdtemp(prefix="atlas_parity_"))
    copy = tmp / "cdm.duckdb"
    shutil.copyfile(a.duckdb, copy)
    con = duckdb.connect(str(copy))
    stamp = time.strftime("%Y%m%d-%H%M%S")
    ok, out = True, []
    try:
        for n, f in enumerate(sorted(Path(a.cohorts).glob("*.circe.json")), start=1):
            expr = json.loads(f.read_text(encoding="utf-8"))
            stem = f.name.replace(".circe.json", "")
            cid, gen = generate_in_webapi(a.webapi, a.source_key, f"omop-duck-db {stem} {stamp}", expr, a.wait)
            try:
                atlas = webapi_rows(a.pg_url, cid)
            finally:
                call(a.webapi, "DELETE", f"/cohortdefinition/{cid}")
            try:
                native = duckdb_rows(con, expr, n)
                note = ""
            except (NotImplementedError, ValueError) as exc:
                native, note = None, f"package compiler refused it: {exc}"
            if native is None:
                status = "UNSUPPORTED"
                ok &= not a.strict
            else:
                status = "MATCH" if native == atlas else "DIFFER"
                ok &= status == "MATCH"
            rec = {"cohort": stem, "webapi_id": cid, "status": status, "webapi_rows": len(atlas),
                   "webapi_persons": len({r[0] for r in atlas}), "duckdb_rows": None if native is None else len(native), "note": note}
            if status == "DIFFER":
                rec["only_webapi"] = sorted(set(atlas) - set(native))[:20]
                rec["only_duckdb"] = sorted(set(native) - set(atlas))[:20]
            out.append(rec)
            print(f"{status:<11} {stem}: WebAPI {len(atlas)} rows ({rec['webapi_persons']} persons), "
                  f"DuckDB {'-' if native is None else len(native)} rows {note}".rstrip())
            for k in ("only_webapi", "only_duckdb"):
                if rec.get(k):
                    print(f"            {k}: {rec[k]}")
    finally:
        con.close()
        shutil.rmtree(tmp, ignore_errors=True)
    if a.out:
        Path(a.out).write_text(json.dumps({"webapi_version": info.get("version"), "cohorts": out}, indent=2), encoding="utf-8")
    print("ATLAS (WebAPI on PostgreSQL) and the DuckDB run agree" if ok else "ATLAS and the DuckDB run DIFFER (see above)")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
