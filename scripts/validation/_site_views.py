"""Shared helper of the live-testing scripts (validation/LIVE_TESTING_ACCEPTANCE.md): a site database opened read-only.

``open_site()`` returns an in-memory DuckDB connection that ATTACHes the site database (and, if given, the central vocabulary)
READ_ONLY and puts one view per table in the in-memory ``main`` schema. Every package function then sees an ordinary CDM in
the current schema, can create its own temporary or in-memory tables, and nothing is written to the site database or to disk.

The study run's two read-time adjustments can be repeated, so that a check sees the stays the study saw: ``transfer_source_values``
recodes those discharge source values to a transfer (8717), and ``observation_period_cap`` ends observation periods at that date
(both as in ``omop_etl.study_run``; the databases are not changed).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import duckdb

VOCAB_TABLES = ("concept", "concept_relationship", "concept_ancestor", "concept_synonym", "vocabulary", "relationship",
                "concept_class", "domain", "drug_strength")


def _lit(path: str | Path) -> str:
    return "'" + Path(path).as_posix().replace("'", "''") + "'"


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def open_site(db: str | Path, *, vocab: str | Path | None = None, observation_period_cap: str | None = None,
              transfer_source_values: Sequence[str] = ()) -> duckdb.DuckDBPyConnection:
    """In-memory connection with read-only views over ``db`` (and ``vocab``). :func:`skipped` lists the tables whose view could
    not be bound, e.g. a vocabulary view of the site database when its vocabulary file was not given."""
    if not Path(db).exists():
        raise FileNotFoundError(f"site database not found: {db}")
    con = duckdb.connect()
    if vocab is not None:
        # the alias the site databases' own vocabulary views use (omop_etl.build_omop_cdm.attach_central_vocabulary)
        con.execute(f"ATTACH {_lit(vocab)} AS central_vocab (READ_ONLY)")
    con.execute(f"ATTACH {_lit(db)} AS site_db (READ_ONLY)")
    names = [r[0] for r in con.execute(
        "SELECT table_name FROM duckdb_tables() WHERE database_name = 'site_db' AND schema_name = 'main' "
        "UNION SELECT view_name FROM duckdb_views() WHERE database_name = 'site_db' AND schema_name = 'main' "
        "AND NOT internal ORDER BY 1").fetchall()]
    skipped: list[str] = []
    made: set[str] = set()
    for t in names:
        try:
            con.execute(f"CREATE VIEW main.{_q(t)} AS SELECT * FROM site_db.main.{_q(t)}")
            con.execute(f"SELECT * FROM main.{_q(t)} LIMIT 0")
            made.add(t.lower())
        except duckdb.Error:
            con.execute(f"DROP VIEW IF EXISTS main.{_q(t)}")
            skipped.append(t)
    if vocab is not None:
        have = {r[0].lower() for r in con.execute(
            "SELECT table_name FROM duckdb_tables() WHERE database_name = 'central_vocab' AND schema_name = 'main'").fetchall()}
        for t in VOCAB_TABLES:
            if t not in made and t in have:
                con.execute(f"CREATE VIEW main.{_q(t)} AS SELECT * FROM central_vocab.main.{_q(t)}")
                made.add(t)
                if t in skipped:
                    skipped.remove(t)
    if transfer_source_values and "visit_occurrence" in made:
        vals = ", ".join("'" + str(v).upper().replace("'", "''") + "'" for v in transfer_source_values)
        con.execute("CREATE OR REPLACE VIEW main.visit_occurrence AS SELECT * REPLACE (CASE WHEN upper(discharged_to_source_value) "
                    f"IN ({vals}) THEN 8717 ELSE discharged_to_concept_id END AS discharged_to_concept_id) "
                    "FROM site_db.main.visit_occurrence")
    if observation_period_cap is not None and "observation_period" in made:
        cap = str(observation_period_cap)[:10]
        con.execute("CREATE OR REPLACE VIEW main.observation_period AS SELECT * REPLACE (CASE WHEN observation_period_end_date > "
                    f"DATE '{cap}' THEN DATE '{cap}' ELSE observation_period_end_date END AS observation_period_end_date) "
                    f"FROM site_db.main.observation_period WHERE observation_period_start_date <= DATE '{cap}'")
    _SKIPPED[id(con)] = skipped
    return con


_SKIPPED: dict[int, list[str]] = {}


def skipped(con: duckdb.DuckDBPyConnection) -> list[str]:
    """Tables of the site database that :func:`open_site` could not expose (their view did not bind)."""
    return list(_SKIPPED.get(id(con), []))


def min_cell(n: int, k: int = 11) -> str:
    """A total for a report that leaves the site: under ``k`` (but not 0) prints as ``<k``."""
    return "0" if n == 0 else (f"<{k}" if n < k else f"{n:,}")


# --- Provenance of a per-site result, and the checks before pooling (review items 42 and 44) -----------------------------------

#: An anonymous site label ("Site A", "Site 7"): a real name must never reach a result file.
SITE_LABEL = re.compile(r"Site [A-Z0-9]{1,3}")
#: Inputs larger than this are recorded by size and modification time only (hashing a raw extract would take too long).
HASH_LIMIT_BYTES = 64 * 1024 * 1024


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def input_record(path: str | Path) -> dict[str, Any]:
    """Name, size and modification time of an input file; its SHA-256 too when it is under :data:`HASH_LIMIT_BYTES`."""
    p = Path(path)
    st = p.stat()
    rec: dict[str, Any] = {"name": p.name, "bytes": st.st_size,
                           "modified_utc": datetime.fromtimestamp(st.st_mtime, timezone.utc).isoformat(timespec="seconds")}
    rec["sha256"] = _sha256(p) if st.st_size <= HASH_LIMIT_BYTES else None
    return rec


def params_sha256(params: Any) -> str:
    return "sha256:" + hashlib.sha256(json.dumps(params, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def stamp(db: str | Path, *, site: str, label: str, vocab: str | Path | None = None, params: Any = None,
          inputs: Sequence[str | Path] = ()) -> dict[str, Any]:
    """What a per-site result records about how it was made: run label, anonymous site label, UTC time, the package, git
    commit, Python, DuckDB and vocabulary versions, the database fingerprint (``omop_etl.run_manifest.database_fingerprint``:
    tables, columns and row counts, no path), the parameters and their hash, and the input files (name, size, time, hash).

    The database (and vocabulary) are attached READ_ONLY. ``site`` must look like ``Site A``: never a real name."""
    from omop_etl.run_manifest import _git_commit, run_provenance

    if not SITE_LABEL.fullmatch(str(site or "")):
        raise SystemExit(f"--site must be an anonymous label such as 'Site A' (got {site!r}); never a real name.")
    if not str(label or "").strip():
        raise SystemExit("--label (the run label, e.g. C502) is needed.")
    con = duckdb.connect()
    try:
        if vocab is not None:
            con.execute(f"ATTACH {_lit(vocab)} AS central_vocab (READ_ONLY)")
        con.execute(f"ATTACH {_lit(db)} AS site_db (READ_ONLY)")
        con.execute("USE site_db")
        prov = run_provenance(con)
    finally:
        con.close()
    return {"run_label": str(label).strip(), "site": site, "made_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "git_commit": _git_commit(Path(__file__).resolve().parents[2]), **prov,
            "vocabulary_file_attached": vocab is not None, "params": params, "params_sha256": params_sha256(params),
            "inputs": [input_record(p) for p in inputs]}


#: What must agree across the sites of one pooled table (a difference is refused unless --allow-mixed).
POOL_SAME = ("run_label", "package_version", "git_commit", "duckdb_version", "vocabulary_version", "params_sha256")


#: Versions that must be recorded somewhere: when every site left one empty, pooling stops (unless --allow-mixed).
UNRECORDED_STOPS = ("package_version", "git_commit", "duckdb_version", "vocabulary_version")


def check_poolable(results: Sequence[dict], kind: str, *, allow_mixed: bool = False) -> list[str]:
    """Refuse to pool per-site results that are not of one kind and version, not from distinct sites and databases, or not
    made the same way (:data:`POOL_SAME`), or when a version of :data:`UNRECORDED_STOPS` was recorded by no site. With ``allow_mixed`` the problems are returned (to print above the pooled table)
    instead of stopping. The messages name site labels and versions only, never a count."""
    problems: list[str] = []
    kinds = {(r.get("kind"), r.get("version")) for r in results}
    if any(k != kind for k, _ in kinds) or len(kinds) != 1:
        raise SystemExit(f"cannot pool: expected {kind} results of one version, got {sorted(map(str, kinds))}")
    unstamped = sum(1 for r in results if not isinstance(r.get("provenance"), dict))
    if unstamped:
        problems.append(f"{unstamped} result(s) carry no provenance (made before provenance was recorded): re-run them")
    prov = [r.get("provenance") or {} for r in results]
    sites = [p.get("site") for p in prov]
    dup = sorted({s for s in sites if s and sites.count(s) > 1})
    if dup:
        problems.append(f"the same site label appears more than once: {', '.join(dup)}")
    fps = [p.get("database_fingerprint") for p in prov if p.get("database_fingerprint")]
    if len(fps) != len(set(fps)):
        problems.append("two results come from the same database (same fingerprint): a site counted twice")
    if any(p and not p.get("database_fingerprint") for p in prov):
        problems.append("a database could not be fingerprinted")
    for key in POOL_SAME:
        vals = sorted({str(p.get(key)) for p in prov if p})
        if len(vals) > 1:
            problems.append(f"{key} differs across sites: {', '.join(vals)}")
    # a version no site recorded shows nothing about whether the sites agree, so it stops pooling too (review item 54; the
    # package's check_pooling_compatibility() settled the same, 2026-12-12)
    stamped = [p for p in prov if p]
    if len(stamped) > 1:
        for key in UNRECORDED_STOPS:
            if all(p.get(key) in (None, "", "Unknown", "unknown") for p in stamped):
                problems.append(f"{key} was not recorded by any site: nothing shows the sites agree")
    if problems and not allow_mixed:
        raise SystemExit("cannot pool these results:\n  " + "\n  ".join(problems) +
                         "\nRe-run the sites the same way, or pass --allow-mixed to pool anyway (the problems are then printed).")
    return problems


def pool_header(results: Sequence[dict], problems: Sequence[str]) -> list[str]:
    """Lines above a pooled table: how many sites, the run label and versions they share, and any --allow-mixed problems."""
    prov = [r.get("provenance") or {} for r in results]
    shared = {k: prov[0].get(k) for k in ("run_label", "package_version", "git_commit", "duckdb_version", "vocabulary_version")
              if prov and all(p.get(k) == prov[0].get(k) for p in prov)}
    lines = [f"Provenance: {len(results)} site(s); " + "; ".join(f"{k} {v}" for k, v in shared.items() if v is not None) + "."]
    lines += [f"WARNING (pooled with --allow-mixed): {p}" for p in problems]
    return lines
