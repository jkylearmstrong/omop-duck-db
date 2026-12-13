"""LT-01: the package ETL's drop-and-count audits, run read-only on a site's raw PCORnet extract and its existing OMOP database.

    python scripts/validation/site_etl_audit.py --source-dir <raw pcornet dir> --db <omop site.duckdb> --out <private>.json \
        --site "Site A" --label C502 [--vocab <central_vocabulary.duckdb>] [--map ENCOUNTER=<file> ...] [--min-date 1900-01-02] \
        [--max-date YYYY-MM-DD]
    python scripts/validation/site_etl_audit.py --pool <site1>.json <site2>.json ... [--min-cell 11] [--allow-mixed]

A database built by another builder never runs the package ETL's drop-and-count paths (validation/LIVE_TESTING_ACCEPTANCE.md,
LT-01), so this script counts, without building anything, what those paths would count on the same extract:

* source side, with the package ETL's own rules (``omop_etl.build_omop_cdm``):
  - ``orphan_source_rows:<TABLE>``: rows whose PATID is empty or not in DEMOGRAPHIC (ET-05: the ETL drops them after the load);
  - ``patients_without_birth_date``: DEMOGRAPHIC patients the ETL does not load (no usable BIRTH_DATE);
  - ``inpatient_no_discharge_date``: IP/EI encounters the loader keeps (an ENCOUNTERID, a parseable ADMIT_DATE, one row per
    ENCOUNTERID) whose DISCHARGE_DATE is missing or unparseable and whose patient is in DEMOGRAPHIC (ET-12);
  - ENROLLMENT rows: ``enrollment_unknown_patient``, ``enrollment_no_start_date``, ``enrollment_empty_after_clipping`` (rows
    that give no span, as ``_audit_enrollment_rows``) and ``enrollment_clipped`` / ``enrollment_open_end`` (rows kept with a
    start before ``--min-date`` or an end after ``--max-date``, or with no end date);
* database side (what the existing database holds):
  - ``orphan_db_rows:<table>``: rows whose person_id has no person row (what ``drop_orphan_person_rows`` would delete);
  - ``inpatient_zero_day_stays`` and ``inpatient_null_end_date``: 9201/262 visits ending on their admission day or with no end
    date (the database-side trace of a missing discharge date).

Every count carries its denominator (the rows of its table), so the share can be compared across sites. The per-site JSON and
markdown are PRIVATE: they hold per-site counts and stay with the site. ``--pool`` reads several of them and prints only what
the acceptance list allows in the repository: per count, zero at all sites (yes/no), nonzero at all sites (yes/no), the largest
share of its table at any site (1-decimal %), and the total across sites (under ``--min-cell`` printed as ``<11``).

Nothing is written to the database or the extract; the database is opened READ_ONLY and the extract through an in-memory
connection. ``--max-date`` defaults to the database's latest observation_period_end_date (its data cutoff).

Every per-site JSON records how it was made (``provenance``: run label, anonymous site label, time, package, git, DuckDB and
vocabulary versions, database fingerprint, parameters, input files; ``_site_views.stamp``) and which source tables were expected,
found, missing, or found without a PATID column (``source_tables``). ``--pool`` refuses results of another kind or version, a
site label or database seen twice, or different run labels, versions or parameters (``--allow-mixed`` pools anyway and prints
the problems), and says how many sites lacked each expected table.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

import duckdb

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "python"))
sys.path.insert(0, str(HERE))

from _site_views import check_poolable, min_cell, pool_header, stamp
from omop_etl._duckdb_compat import fetchone
from omop_etl.build_omop_cdm import _source_relation, load_macros

# PCORnet tables with a PATID that the package ETL loads (or would load) into a CDM table
PATIENT_TABLES = ("ENCOUNTER", "DIAGNOSIS", "PROCEDURES", "LAB_RESULT_CM", "VITAL", "PRESCRIBING", "DISPENSING", "MED_ADMIN",
                  "CONDITION", "DEATH", "ENROLLMENT", "OBS_CLIN", "IMMUNIZATION", "LDS_ADDRESS_HISTORY")
SOURCE_SUFFIXES = (".csv", ".parquet")
KNOWN_TABLES = (*PATIENT_TABLES, "DEMOGRAPHIC", "DEATH_CAUSE", "OBS_GEN", "PRO_CM", "LAB_HISTORY", "HASH_TOKEN", "PROVIDER",
                "HARVEST", "PCORNET_TRIAL", "EXTERNAL_MEDS", "PAT_RELATIONSHIP")


def find_file(source_dir: Path, table: str, overrides: dict[str, str]) -> Path | None:
    """``<table>.csv`` / ``.parquet`` (any case); else the one file whose name starts with ``<table>`` followed by a non-letter
    (``ENCOUNTER_<site>.csv``); ``--map TABLE=path`` wins. Two candidates: an error (pass --map)."""
    if table in overrides:
        return Path(overrides[table])
    files = [p for p in sorted(source_dir.iterdir()) if p.is_file() and p.suffix.lower() in SOURCE_SUFFIXES]
    exact = [p for p in files if p.stem.lower() == table.lower()]
    if exact:
        return exact[0]

    def starts(stem: str, name: str) -> bool:
        return re.match(rf"^{re.escape(name.lower())}(?![a-z])", stem.lower()) is not None

    # a file of a longer table name (DEATH_CAUSE_<site> for DEATH) is not a candidate
    longer = [t for t in KNOWN_TABLES if t != table and t.startswith(table)]
    cands = [p for p in files if starts(p.stem, table) and not any(starts(p.stem, t) for t in longer)]
    if len(cands) > 1:
        raise SystemExit(f"{table}: {len(cands)} candidate files; pass --map {table}=<file>")
    return cands[0] if cands else None


def _cols(con, rel: str) -> set[str]:
    return {r[0].upper() for r in con.execute(f"DESCRIBE SELECT * FROM {rel}").fetchall()}


def source_counts(source_dir: Path, overrides: dict[str, str], lo: str, hi: str) -> tuple[dict, dict]:
    con = duckdb.connect()
    load_macros(con, temporary=True, skip_unresolved=True)
    out: dict[str, dict[str, int]] = {}
    found: dict[str, Path] = {}
    no_patid: list[str] = []
    demo = find_file(source_dir, "DEMOGRAPHIC", overrides)
    if demo is None:
        raise SystemExit("no DEMOGRAPHIC file found: pass --map DEMOGRAPHIC=<file>")
    found["DEMOGRAPHIC"] = demo
    con.execute(f"CREATE TEMP VIEW src_demographic AS SELECT * FROM {_source_relation(str(demo))}")
    con.execute("CREATE TEMP TABLE patients AS SELECT PATID FROM src_demographic WHERE PATID IS NOT NULL GROUP BY PATID")
    n_pat = fetchone(con.execute("SELECT count(*) FROM patients"))[0]
    no_bd = fetchone(con.execute("SELECT count(*) FROM (SELECT PATID, min(parse_omop_date(BIRTH_DATE)) AS bd FROM src_demographic "
                                 "WHERE PATID IS NOT NULL GROUP BY PATID) WHERE bd IS NULL"))[0]
    out["patients_without_birth_date"] = {"n": int(no_bd), "of": int(n_pat)}
    for table in PATIENT_TABLES:
        path = find_file(source_dir, table, overrides)
        if path is None:
            continue
        found[table] = path
        rel = _source_relation(str(path))
        if "PATID" not in _cols(con, rel):
            no_patid.append(table)  # found, but nothing could be counted: recorded, not silent
            continue
        n, orphan = fetchone(con.execute(
            f"SELECT count(*), count(*) FILTER (WHERE s.PATID IS NULL OR NOT EXISTS (SELECT 1 FROM patients p WHERE p.PATID = s.PATID)) "
            f"FROM (SELECT PATID FROM {rel}) s"))
        out[f"orphan_source_rows:{table}"] = {"n": int(orphan), "of": int(n)}
        if table == "ENCOUNTER":
            n_ip, no_dis = fetchone(con.execute(f"""
                WITH kept AS (
                    SELECT src.ENC_TYPE, src.DISCHARGE_DATE, src.PATID FROM {rel} src
                    WHERE src.ENCOUNTERID IS NOT NULL AND parse_omop_date(src.ADMIT_DATE) IS NOT NULL
                    QUALIFY ROW_NUMBER() OVER (PARTITION BY src.ENCOUNTERID ORDER BY CAST(src AS VARCHAR)) = 1)
                SELECT count(*), count(*) FILTER (WHERE parse_omop_date(k.DISCHARGE_DATE) IS NULL)
                FROM kept k WHERE UPPER(k.ENC_TYPE) IN ('IP', 'EI') AND EXISTS (SELECT 1 FROM patients p WHERE p.PATID = k.PATID)"""))
            out["inpatient_no_discharge_date"] = {"n": int(no_dis), "of": int(n_ip)}
        if table == "ENROLLMENT":
            row = fetchone(con.execute(f"""
                WITH e AS (
                    SELECT EXISTS (SELECT 1 FROM patients p WHERE p.PATID = s.PATID) AS known,
                           CAST(parse_omop_date(s.ENR_START_DATE) AS DATE) AS s0, CAST(parse_omop_date(s.ENR_END_DATE) AS DATE) AS e0
                    FROM {rel} s)
                SELECT count(*),
                       count(*) FILTER (WHERE NOT known),
                       count(*) FILTER (WHERE known AND s0 IS NULL),
                       count(*) FILTER (WHERE known AND s0 IS NOT NULL
                                        AND GREATEST(s0, DATE '{lo}') > LEAST(COALESCE(e0, DATE '{hi}'), DATE '{hi}')),
                       count(*) FILTER (WHERE known AND s0 IS NOT NULL
                                        AND GREATEST(s0, DATE '{lo}') <= LEAST(COALESCE(e0, DATE '{hi}'), DATE '{hi}')
                                        AND (s0 < DATE '{lo}' OR e0 > DATE '{hi}')),
                       count(*) FILTER (WHERE known AND s0 IS NOT NULL AND e0 IS NULL)
                FROM e"""))
            n_enr = int(row[0])
            for key, v in zip(("enrollment_unknown_patient", "enrollment_no_start_date", "enrollment_empty_after_clipping",
                               "enrollment_clipped", "enrollment_open_end"), row[1:]):
                out[key] = {"n": int(v), "of": n_enr}
    con.close()
    return out, found, no_patid


def db_counts(db: Path) -> tuple[dict, str | None]:
    con = duckdb.connect()
    con.execute(f"ATTACH '{db.as_posix()}' AS site_db (READ_ONLY)")
    out: dict[str, dict[str, int]] = {}
    tables = [r[0] for r in con.execute(
        "SELECT DISTINCT c.table_name FROM duckdb_columns() c JOIN duckdb_tables() t ON t.database_name = c.database_name "
        "AND t.schema_name = c.schema_name AND t.table_name = c.table_name WHERE c.database_name = 'site_db' AND c.schema_name = 'main' "
        "AND lower(c.column_name) = 'person_id' AND lower(c.table_name) <> 'person' ORDER BY 1").fetchall()]
    for t in tables:
        n, orphan = fetchone(con.execute(
            f'SELECT count(*), count(*) FILTER (WHERE NOT EXISTS (SELECT 1 FROM site_db.main.person p WHERE p.person_id = x.person_id)) '
            f'FROM site_db.main."{t}" x'))
        out[f"orphan_db_rows:{t.lower()}"] = {"n": int(orphan), "of": int(n)}
    n_ip, zero, null_end = fetchone(con.execute(
        "SELECT count(*), count(*) FILTER (WHERE visit_end_date = visit_start_date), count(*) FILTER (WHERE visit_end_date IS NULL) "
        "FROM site_db.main.visit_occurrence WHERE visit_concept_id IN (9201, 262)"))
    out["inpatient_zero_day_stays"] = {"n": int(zero), "of": int(n_ip)}
    out["inpatient_null_end_date"] = {"n": int(null_end), "of": int(n_ip)}
    cutoff = None
    try:
        v = fetchone(con.execute("SELECT max(observation_period_end_date) FROM site_db.main.observation_period"))[0]
        cutoff = str(v)[:10] if v is not None else None
    except duckdb.Error:
        pass
    con.close()
    return out, cutoff


EXPECTED_TABLES = ("DEMOGRAPHIC", *PATIENT_TABLES)


def audit(source_dir: Path, db: Path, overrides: dict[str, str], min_date: str, max_date: str | None, *, site: str = "Site X",
          label: str = "unlabelled", vocab: Path | None = None) -> dict:
    t0 = time.time()
    dbc, cutoff = db_counts(db)
    hi = max_date or cutoff or time.strftime("%Y-%m-%d")
    src, found, no_patid = source_counts(source_dir, overrides, min_date, hi)
    params = {"min_date": min_date, "max_date_argument": max_date, "mapped_tables": sorted(overrides)}
    prov = stamp(db, site=site, label=label, vocab=vocab, params=params, inputs=[found[t] for t in sorted(found)])
    return {"kind": "site_etl_audit", "version": 2, "provenance": prov, "min_date": min_date, "max_date": hi,
            "max_date_from": "argument" if max_date else ("database cutoff" if cutoff else "today"),
            "source_files": sorted(found),
            "source_tables": {"expected": list(EXPECTED_TABLES), "found": sorted(found),
                              "missing": [t for t in EXPECTED_TABLES if t not in found], "found_without_patid": no_patid},
            "counts": {**src, **dbc}, "seconds": round(time.time() - t0, 1)}


def write_private(res: dict, out: Path) -> None:
    out.write_text(json.dumps(res, indent=2), encoding="utf-8")
    lines = ["# Site ETL audit (LT-01) - PRIVATE: per-site counts, keep at the site", "",
             f"Enrolment clipping window: {res['min_date']} to {res['max_date']} ({res['max_date_from']}).",
             f"Source tables found: {', '.join(res['source_files'])}.",
             (f"Expected source tables missing: {', '.join(res['source_tables']['missing']) or 'none'}; found without PATID: "
              f"{', '.join(res['source_tables']['found_without_patid']) or 'none'}."), "", "| count | n | of | % |", "| --- | --- | --- | --- |"]
    for k, v in res["counts"].items():
        pct = f"{100 * v['n'] / v['of']:.1f}" if v["of"] else ""
        lines.append(f"| {k} | {v['n']} | {v['of']} | {pct} |")
    out.with_suffix(".md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def pool(paths: list[Path], k: int, *, allow_mixed: bool = False) -> str:
    res = [json.loads(p.read_text(encoding="utf-8")) for p in paths]
    problems = check_poolable(res, "site_etl_audit", allow_mixed=allow_mixed)
    keys = sorted({key for r in res for key in r["counts"]})
    missing = {t: sum(1 for r in res if t in r["source_tables"]["missing"]) for t in res[0]["source_tables"]["expected"]}
    no_patid = {t: sum(1 for r in res if t in r["source_tables"]["found_without_patid"]) for t in res[0]["source_tables"]["expected"]}
    gaps = ([f"{t} missing at {n} of {len(res)}" for t, n in missing.items() if n]
            + [f"{t} without PATID at {n} of {len(res)}" for t, n in no_patid.items() if n])
    lines = [f"Site ETL audit pooled over {len(res)} site(s): totals across sites only.", *pool_header(res, problems),
             f"Expected source tables not counted: {'; '.join(gaps) if gaps else 'none (every expected table found at every site)'}.", "",
             "| count | zero at all sites | nonzero at all sites | largest share of its table (%) | total across sites | sites with the table |",
             "| --- | --- | --- | --- | --- | --- |"]
    for key in keys:
        vals = [r["counts"][key] for r in res if key in r["counts"]]
        ns = [v["n"] for v in vals]
        shares = [100 * v["n"] / v["of"] for v in vals if v["of"]]
        lines.append(f"| {key} | {'yes' if not any(ns) else 'no'} | {'yes' if all(ns) and len(vals) == len(res) else 'no'} | "
                     f"{max(shares):.1f} | {min_cell(sum(ns), k)} | {len(vals)} of {len(res)} |" if shares else
                     f"| {key} | {'yes' if not any(ns) else 'no'} | no | | {min_cell(sum(ns), k)} | {len(vals)} of {len(res)} |")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--source-dir")
    ap.add_argument("--db")
    ap.add_argument("--out", help="private per-site JSON (a .md with the same name is written next to it)")
    ap.add_argument("--map", action="append", default=[], metavar="TABLE=PATH", help="source file of a PCORnet table")
    ap.add_argument("--min-date", default="1900-01-02")
    ap.add_argument("--max-date", default=None)
    ap.add_argument("--pool", nargs="+", type=Path, help="per-site JSONs to pool (prints the repository-safe summary)")
    ap.add_argument("--min-cell", type=int, default=11)
    ap.add_argument("--site", help="anonymous site label, e.g. 'Site A' (recorded in the private JSON)")
    ap.add_argument("--label", help="run label, e.g. C502")
    ap.add_argument("--vocab", help="central vocabulary file the database's vocabulary views point at (for its release)")
    ap.add_argument("--allow-mixed", action="store_true", help="--pool: pool results made differently, printing the problems")
    a = ap.parse_args(argv)
    if a.pool:
        print(pool(a.pool, a.min_cell, allow_mixed=a.allow_mixed))
        return 0
    if not (a.source_dir and a.db and a.out and a.site and a.label):
        ap.error("--source-dir, --db, --out, --site and --label are needed (or --pool)")
    overrides = {}
    for m in a.map:
        t, _, p = m.partition("=")
        overrides[t.strip().upper()] = p
    res = audit(Path(a.source_dir), Path(a.db), overrides, a.min_date, a.max_date, site=a.site, label=a.label,
                vocab=Path(a.vocab) if a.vocab else None)
    write_private(res, Path(a.out))
    nz = sum(1 for v in res["counts"].values() if v["n"])
    print(f"wrote {a.out} (private): {len(res['counts'])} counts, {nz} nonzero, {res['seconds']} s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
