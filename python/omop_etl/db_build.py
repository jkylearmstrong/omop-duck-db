"""Which package build made a database, and moving a database built by an earlier release to the current stored rules.

Some package changes live in stored tables, so a database built by an earlier release keeps the old rule until something
rewrites it (review item 47). Every package build now writes a row to ``omop_duck_db_build``: who built it (builder,
language, package version, git commit, time) and the version of each *stored rule* it applied. :func:`check_database_build`
compares that with the running package, :func:`warn_if_stale` warns once per database file (``define_study_cohort`` calls it),
and :func:`migrate_database` rewrites the stale stored rules of a package-built database in place, dry run first.

Stored rules (:data:`STORED_RULES`, the release that last changed each):

* ``orphan_rows_dropped`` (0.50.0): rows of patients missing from DEMOGRAPHIC are dropped.
* ``dispensing_end_date`` (0.51.0): a PCORnet dispensing ends on ``start + days_supply - 1``, end datetime empty; a days
  supply of 0 or less, or above 365, is missing and the exposure ends on the dispensing day (0.51.0; 0.50.0 used any supply).
* ``lab_unit_and_result_concepts`` (0.51.0): lab units get UCUM concepts, qualitative results SNOMED Meas Value concepts; a
  blank or null-code ``RESULT_QUAL`` takes the concept from ``RAW_RESULT`` (0.51.0).
* ``observation_period_domains`` (0.50.0): observation periods also use observations, devices and death.
* ``drug_era_by_ingredient`` (0.50.0): drug eras per RxNorm ingredient, inclusive dates, ``gap_days``.

Read-time rules (``visit_type = "inpatient"`` with 262, the HbA1c NGSP scale, estimands, SMDs) need no migration: an old
database gets them by being read with the new package.

A database built by another builder (the study's site databases, an external ETL) has no stamp. The warning then says the
stored rules are unknown; :func:`migrate_database` refuses it unless ``assume_builder="omop-duck-db"`` says it was a package
build made before stamps existed.
"""

from __future__ import annotations

import json
import os
import warnings
import weakref
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from omop_etl._duckdb_compat import fetchone
from omop_etl._log import get_logger

log = get_logger(__name__)

BUILD_TABLE = "omop_duck_db_build"
BUILDER = "omop-duck-db"

#: Stored rule -> the package release that last changed what the stored tables hold under it.
STORED_RULES: dict[str, str] = {
    "orphan_rows_dropped": "0.50.0",
    "dispensing_end_date": "0.51.0",
    "lab_unit_and_result_concepts": "0.51.0",
    "observation_period_domains": "0.50.0",
    "drug_era_by_ingredient": "0.50.0",
}

#: What each stored rule changes, for messages.
RULE_TEXT: dict[str, str] = {
    "orphan_rows_dropped": "rows of patients missing from DEMOGRAPHIC dropped",
    "dispensing_end_date": "dispensing end date = start + days_supply - 1",
    "lab_unit_and_result_concepts": "lab unit and qualitative-result concepts",
    "observation_period_domains": "observation periods include observations, devices and death",
    "drug_era_by_ingredient": "drug eras per RxNorm ingredient with gap_days",
}

GUIDE = 'vignette("sister_site_guide"), section "Upgrading a database built by an earlier release"'

TYPE_CONCEPT_DISPENSING = 38000175
TYPE_CONCEPT_EHR_MEASUREMENT = 32817
PERIOD_TYPE_EHR = 32827


class DatabaseBuildWarning(UserWarning):
    """The database was built under older stored rules than the running package uses, or its build is unknown."""


class DatabaseBuildNote(DatabaseBuildWarning):
    """The database has no omop-duck-db build stamp (another builder, such as a site's own ETL, or a package build before
    0.50.1). Informational: the package cannot tell which stored rules it holds, which is expected for a database it did not
    build. A study run records it as check ``database_build``, severity ``info``, cause ``intentional`` (expected), so it does
    not count as an unexpected data finding (C510 review, 2026-12-14). A stale or newer build stays a plain
    :class:`DatabaseBuildWarning`."""


def _version_tuple(v: Any) -> tuple[int, ...]:
    out = []
    for part in str(v or "0").split("+")[0].split("-")[0].split("."):
        digits = "".join(ch for ch in part if ch.isdigit())
        out.append(int(digits) if digits else 0)
    return tuple(out + [0] * (3 - len(out)))


def _package_version() -> str | None:
    from omop_etl.run_manifest import _package_version as pv

    return pv()


def _build_commit() -> str | None:
    """The commit the running package comes from, or None: its own git checkout's HEAD, else the commit a pip install from
    git recorded (PEP 610 ``direct_url.json``). Never a guess: another repository's commit would be a wrong stamp. R stamps
    by the same rule (``RemoteSha``, else the checkout it is loaded from)."""
    from omop_etl.integrity import _source_commit

    sha = _source_commit()
    if sha:
        return sha
    try:
        from importlib.metadata import distribution

        raw = distribution("omop-duck-db").read_text("direct_url.json")
        sha = ((json.loads(raw) if raw else {}).get("vcs_info") or {}).get("commit_id")
    except Exception:  # noqa: BLE001 - not installed as a distribution, or no record
        return None
    return sha if isinstance(sha, str) and len(sha) == 40 and all(ch in "0123456789abcdef" for ch in sha) else None


def _has_table(con, name: str) -> bool:
    try:
        return bool(fetchone(con.execute(
            "SELECT count(*) FROM information_schema.tables WHERE lower(table_name) = ? "
            "AND table_schema = current_schema() AND table_catalog = current_database()", [name]))[0])
    except Exception:  # noqa: BLE001 - not a DuckDB connection
        return False


def _ensure_table(con) -> None:
    con.execute(f"""CREATE TABLE IF NOT EXISTS {BUILD_TABLE} (
        build_event_id INTEGER, event VARCHAR, builder VARCHAR, language VARCHAR, package_version VARCHAR,
        git_commit VARCHAR, made_utc VARCHAR, rules VARCHAR, detail VARCHAR)""")


def record_build(con, event: str = "build", *, rules: dict[str, str] | None = None, detail: dict[str, Any] | None = None,
                 builder: str = BUILDER, language: str = "python") -> dict[str, Any]:
    """Append one row to ``omop_duck_db_build``: ``event`` is ``"build"`` (a full ETL), ``"append"`` (new rows under the
    current rules; the stored rules of the older rows do not change) or ``"migrate"`` (:func:`migrate_database`).
    ``rules`` defaults to :data:`STORED_RULES` (what this package writes). Holds no path, count or site name."""
    if event not in ("build", "append", "migrate"):
        raise ValueError('event must be "build", "append" or "migrate".')
    _ensure_table(con)
    row = {"event": event, "builder": builder, "language": language, "package_version": _package_version(),
           "git_commit": _build_commit(),
           "made_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "rules": json.dumps(dict(STORED_RULES if rules is None else rules), sort_keys=True),
           "detail": json.dumps(detail or {}, sort_keys=True, default=str)}
    nid = int(fetchone(con.execute(f"SELECT COALESCE(MAX(build_event_id), 0) + 1 FROM {BUILD_TABLE}"))[0])
    con.execute(f"INSERT INTO {BUILD_TABLE} VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [nid, row["event"], row["builder"], row["language"], row["package_version"], row["git_commit"], row["made_utc"],
                 row["rules"], row["detail"]])
    return {"build_event_id": nid, **row}


def read_build_history(con) -> list[dict[str, Any]]:
    """The rows of ``omop_duck_db_build``, oldest first (empty when the database has no stamp)."""
    if not _has_table(con, BUILD_TABLE):
        return []
    cols = ["build_event_id", "event", "builder", "language", "package_version", "git_commit", "made_utc", "rules", "detail"]
    rows = con.execute(f"SELECT {', '.join(cols)} FROM {BUILD_TABLE} ORDER BY build_event_id").fetchall()
    out = []
    for r in rows:
        d = dict(zip(cols, r))
        for k in ("rules", "detail"):
            try:
                d[k] = json.loads(d[k]) if d[k] else {}
            except (TypeError, ValueError):
                d[k] = {}
        out.append(d)
    return out


def check_database_build(con) -> dict[str, Any]:
    """How the database behind ``con`` was built, compared with the running package.

    ``status``: ``"current"`` (every stored rule as this package writes it), ``"stale"`` (``stale_rules`` lists the rules
    built under an older release), ``"unstamped"`` (no stamp: another builder, or a package build before stamps), or
    ``"newer"`` (built by a newer package than the one running). Also ``builder``, ``built_with`` (package version of the
    last full build), ``rules`` (the stored-rule versions now in the database) and ``events`` (number of stamp rows)."""
    hist = read_build_history(con)
    running = _package_version()
    if not hist:
        return {"status": "unstamped", "builder": None, "built_with": None, "rules": {}, "stale_rules": list(STORED_RULES),
                "events": 0, "running": running}
    rules: dict[str, str] = {}
    built_with, builder = None, None
    for h in hist:  # a full build sets every rule; a migration raises the ones it applied; an append changes none
        if h["event"] == "build":
            rules = dict(h["rules"])
            built_with, builder = h["package_version"], h["builder"]
        elif h["event"] == "migrate":
            rules.update(h["rules"])
            builder = builder or h["builder"]
    stale = [r for r, v in STORED_RULES.items() if _version_tuple(rules.get(r)) < _version_tuple(v)]
    newest = max((_version_tuple(h["package_version"]) for h in hist), default=(0, 0, 0))
    if stale:
        status = "stale"
    elif running and newest > _version_tuple(running):
        status = "newer"
    else:
        status = "current"
    return {"status": status, "builder": builder, "built_with": built_with, "rules": rules, "stale_rules": stale,
            "events": len(hist), "running": running}


_WARNED: set[str] = set()  # database files already named
_WARNED_CONNECTIONS: "weakref.WeakSet[Any]" = weakref.WeakSet()  # in-memory databases already named (by connection)


def _warn_key(con) -> str | None:
    """What "once" is counted by: the file of the database behind ``con`` (resolved, so two connections to one file share
    it), or None for an in-memory database or a connection this cannot read (then the connection itself counts)."""
    try:
        path = fetchone(con.execute(
            "SELECT path FROM duckdb_databases() WHERE database_name = current_database()"))[0]
    except Exception:  # noqa: BLE001 - not a DuckDB connection
        path = None
    if path and str(path) != ":memory:":
        return "file:" + os.path.normcase(os.path.realpath(str(path)))
    return None


def _already_warned(con, key: str | None) -> bool:
    if key is not None:
        return key in _WARNED
    try:
        return con in _WARNED_CONNECTIONS
    except TypeError:  # not weak-referenceable
        return False


def _mark_warned(con, key: str | None) -> None:
    if key is not None:
        _WARNED.add(key)
        return
    try:
        _WARNED_CONNECTIONS.add(con)
    except TypeError:
        pass


def warn_if_stale(con) -> dict[str, Any] | None:
    """Warn (:class:`DatabaseBuildWarning`) once per database file when the database is stale or its build is unknown
    (once per connection for an in-memory database). Returns the :func:`check_database_build` result, or None when it could
    not be read. Never raises."""
    try:
        res = check_database_build(con)
    except Exception as exc:  # noqa: BLE001 - a connection this check cannot read must not stop a study
        log.debug("database build check skipped: %s: %s", type(exc).__name__, exc)
        return None
    key = _warn_key(con)
    if _already_warned(con, key):
        return res
    msg = None
    if res["status"] == "stale":
        msg = (f"this database was built by {res['builder'] or BUILDER} {res['built_with'] or '?'} under older stored rules: "
               + "; ".join(RULE_TEXT[r] for r in res["stale_rules"])
               + f". migrate_database(con, dry_run=True) shows what it would change; or rebuild. See {GUIDE}.")
    elif res["status"] == "unstamped":
        msg = ("this database has no omop-duck-db build stamp (another builder, or a package build before 0.51.0), so the "
               "package cannot tell which stored rules it holds (observation periods, drug eras, dispensing end dates, lab "
               f"unit concepts, orphan rows). See {GUIDE}.")
    elif res["status"] == "newer":
        msg = (f"this database was built by a newer omop-duck-db than the one running ({res['running']}); "
               "its stored rules may be ones this version does not know.")
    if msg:
        _mark_warned(con, key)
        warnings.warn(msg, DatabaseBuildNote if res["status"] == "unstamped" else DatabaseBuildWarning, stacklevel=3)
    return res


# --- migration ----------------------------------------------------------------------------------------------------------

def _count(con, sql: str) -> int:
    return int(fetchone(con.execute(sql))[0] or 0)


def _tables(con) -> set[str]:
    return {r[0].lower() for r in con.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema() "
        "AND table_catalog = current_database()").fetchall()}


def _step_orphans(con) -> dict[str, Any]:
    from omop_etl.build_omop_cdm import drop_orphan_person_rows

    dropped = drop_orphan_person_rows(con)
    return {"rows_dropped": int(sum(dropped.values())), "by_table": dropped}


def _step_dispensing(con) -> dict[str, Any]:
    where = f"drug_type_concept_id = {TYPE_CONCEPT_DISPENSING} AND drug_exposure_start_date IS NOT NULL"
    from omop_etl.build_omop_cdm import MAX_DAYS_SUPPLY

    ok = f"days_supply BETWEEN 1 AND {MAX_DAYS_SUPPLY}"  # outside it the supply is missing (null-code audit), as a fresh build
    new_end = (f"CASE WHEN {ok} THEN CAST(drug_exposure_start_date AS DATE) + (days_supply - 1) "
               "ELSE CAST(drug_exposure_start_date AS DATE) END")
    new_supply = f"CASE WHEN {ok} THEN days_supply END"
    n = _count(con, f"SELECT count(*) FROM drug_exposure WHERE {where} AND (drug_exposure_end_date IS DISTINCT FROM {new_end} "
                    f"OR drug_exposure_end_datetime IS NOT NULL OR days_supply IS DISTINCT FROM {new_supply})")
    con.execute(f"UPDATE drug_exposure SET drug_exposure_end_date = {new_end}, drug_exposure_end_datetime = NULL, "
                f"days_supply = {new_supply} WHERE {where}")
    return {"rows_changed": n}


def _step_labs(con) -> dict[str, Any]:
    from omop_etl.build_omop_cdm import (
        LAB_QUAL_JOIN_TEMPLATE,
        LAB_UNIT_CONCEPT_SQL,
        LAB_UNIT_JOIN_SQL,
        _load_lab_mapping_tables,
    )

    if "concept" not in _tables(con) and not _count(con, "SELECT count(*) FROM duckdb_views() WHERE lower(view_name) = 'concept'"):
        raise ValueError("lab unit and result concepts need the vocabulary: attach the central vocabulary first.")
    _load_lab_mapping_tables(con)
    lab = f"measurement_type_concept_id = {TYPE_CONCEPT_EHR_MEASUREMENT}"
    con.execute(f"""CREATE OR REPLACE TEMP TABLE _mig_unit AS
        SELECT src.RESULT_UNIT AS u, {LAB_UNIT_CONCEPT_SQL} AS cid
        FROM (SELECT DISTINCT unit_source_value AS RESULT_UNIT FROM measurement
              WHERE {lab} AND unit_concept_id = 0 AND NULLIF(trim(unit_source_value), '') IS NOT NULL) src
        {LAB_UNIT_JOIN_SQL}""")
    n_unit = _count(con, f"SELECT count(*) FROM measurement m JOIN _mig_unit x ON x.u = m.unit_source_value "
                         f"WHERE m.{lab} AND m.unit_concept_id = 0 AND x.cid <> 0")
    con.execute(f"""UPDATE measurement SET unit_concept_id = x.cid, unit_source_concept_id = x.cid FROM _mig_unit x
        WHERE x.u = measurement.unit_source_value AND measurement.{lab} AND measurement.unit_concept_id = 0 AND x.cid <> 0""")
    # qualitative results: from value_source_value where there is no number (the raw RESULT_QUAL is not stored)
    con.execute(f"""CREATE OR REPLACE TEMP TABLE _mig_qual AS
        SELECT src.RESULT_QUAL AS v, COALESCE(qv.concept_id, 0) AS cid
        FROM (SELECT DISTINCT value_source_value AS RESULT_QUAL FROM measurement
              WHERE {lab} AND value_as_concept_id = 0 AND value_as_number IS NULL
                AND NULLIF(trim(value_source_value), '') IS NOT NULL) src
        {LAB_QUAL_JOIN_TEMPLATE.format(key="upper(trim(src.RESULT_QUAL))")}""")
    n_qual = _count(con, f"SELECT count(*) FROM measurement m JOIN _mig_qual x ON x.v = m.value_source_value "
                         f"WHERE m.{lab} AND m.value_as_concept_id = 0 AND m.value_as_number IS NULL AND x.cid <> 0")
    con.execute(f"""UPDATE measurement SET value_as_concept_id = x.cid FROM _mig_qual x
        WHERE x.v = measurement.value_source_value AND measurement.{lab} AND measurement.value_as_concept_id = 0
          AND measurement.value_as_number IS NULL AND x.cid <> 0""")
    con.execute("DROP TABLE IF EXISTS _mig_unit; DROP TABLE IF EXISTS _mig_qual")
    return {"unit_rows_mapped": n_unit, "result_rows_mapped": n_qual}


def _step_observation_period(con, data_cutoff: Any) -> dict[str, Any]:
    from omop_etl.build_omop_cdm import build_observation_period

    before = _count(con, "SELECT count(*) FROM observation_period")
    types = [r[0] for r in con.execute(
        f"SELECT DISTINCT period_type_concept_id FROM observation_period WHERE period_type_concept_id <> {PERIOD_TYPE_EHR}").fetchall()]
    if len(types) > 1:
        raise ValueError(f"observation_period holds enrolment spans of {len(types)} period types; migrate_database keeps one "
                         "type only. Rebuild this database from its source instead.")
    enrolled = bool(types)
    if enrolled:  # enrolment spans are kept as they are; only the event-span periods are rebuilt
        con.execute(f"""CREATE OR REPLACE TEMP TABLE _enrollment_spans AS
            SELECT person_id, observation_period_start_date AS start_date, observation_period_end_date AS end_date
            FROM observation_period WHERE period_type_concept_id <> {PERIOD_TYPE_EHR}""")
    build_observation_period(con, max_date=data_cutoff, use_enrollment=enrolled,
                             enrollment_type_concept_id=int(types[0]) if enrolled else 0)
    if enrolled:
        con.execute("DROP TABLE IF EXISTS _enrollment_spans")
    after = _count(con, "SELECT count(*) FROM observation_period")
    return {"periods_before": before, "periods_after": after, "enrolment_spans_kept": enrolled}


def _step_drug_era(con) -> dict[str, Any]:
    from omop_etl.build_omop_cdm import build_condition_era, build_drug_era

    before = _count(con, "SELECT count(*) FROM drug_era")
    build_drug_era(con)
    build_condition_era(con)  # the fresh build makes it after the orphan rows are dropped
    return {"drug_eras_before": before, "drug_eras_after": _count(con, "SELECT count(*) FROM drug_era")}


def migrate_database(con_or_path: Any, *, dry_run: bool = True, assume_builder: str | None = None, data_cutoff: Any = "auto",
                     central_vocab: str | Path | None = None, force: bool = False) -> dict[str, Any]:
    """Bring a database built by an earlier package release to the current stored rules (:data:`STORED_RULES`).

    Steps, in the order a fresh build applies them, each only when its rule is stale: drop rows of patients missing from
    DEMOGRAPHIC; dispensing end dates from the stored ``days_supply``; lab unit and qualitative-result concepts from the
    stored source values (vocabulary needed: pass ``central_vocab`` or attach it); rebuild the event-span observation
    periods (enrolment spans are kept as they are) with ``data_cutoff`` (``"auto"`` as the ETL, or the ISO date the database
    was built with); rebuild drug and condition eras. Then a ``"migrate"`` row is added to ``omop_duck_db_build``.

    ``dry_run=True`` (default) runs every step inside one transaction, reports the counts, and rolls back: nothing changes.
    A database with no stamp is refused unless ``assume_builder="omop-duck-db"`` (a package build made before stamps); a
    database stamped by another builder is refused. ``force=True`` runs every step even when the stamp says current.

    Limits: qualitative results are mapped from ``value_source_value`` where a row has no number (the raw ``RESULT_QUAL`` is
    not stored, so a row with both a number and a result word keeps 0 where a fresh build would map the word); lab rows are
    those with ``measurement_type_concept_id = 32817`` and unit concept 0. A fresh build from the raw extract is exact.

    Returns ``{"status", "dry_run", "stale_rules", "steps": {rule: counts}}``.
    """
    import duckdb

    own = not hasattr(con_or_path, "execute")
    con = duckdb.connect(str(con_or_path)) if own else con_or_path
    try:
        if central_vocab is not None:
            from omop_etl.build_omop_cdm import attach_central_vocabulary

            attach_central_vocabulary(con, str(central_vocab), temporary=True)
        state = check_database_build(con)
        if state["status"] == "unstamped":
            if assume_builder != BUILDER:
                raise ValueError("this database has no omop-duck-db build stamp, so it may come from another builder. Pass "
                                 f"assume_builder='{BUILDER}' only if this package built it (before stamps existed); a "
                                 "database from another builder is rebuilt or backfilled, not migrated.")
        elif state["builder"] not in (None, BUILDER):
            raise ValueError(f"this database was built by {state['builder']!r}, not {BUILDER}: it is not migrated.")
        stale = list(STORED_RULES) if force else state["stale_rules"]
        report: dict[str, Any] = {"status": state["status"], "dry_run": bool(dry_run), "stale_rules": stale, "steps": {}}
        if not stale:
            log.info("migrate_database: every stored rule is current; nothing to do.")
            return report
        steps = (("orphan_rows_dropped", lambda: _step_orphans(con)),
                 ("dispensing_end_date", lambda: _step_dispensing(con)),
                 ("lab_unit_and_result_concepts", lambda: _step_labs(con)),
                 ("observation_period_domains", lambda: _step_observation_period(con, data_cutoff)),
                 ("drug_era_by_ingredient", lambda: _step_drug_era(con)))
        # a changed stored rule earlier in the order changes the derived tables after it
        need_obs = any(r in stale for r in ("orphan_rows_dropped", "dispensing_end_date", "observation_period_domains"))
        need_era = any(r in stale for r in ("orphan_rows_dropped", "dispensing_end_date", "drug_era_by_ingredient"))
        con.execute("BEGIN TRANSACTION")
        try:
            for rule, fn in steps:
                run = (rule in stale or (rule == "observation_period_domains" and need_obs)
                       or (rule == "drug_era_by_ingredient" and need_era))
                if run:
                    report["steps"][rule] = fn()
                    log.info(f"migrate_database: {RULE_TEXT[rule]}: {report['steps'][rule]}")
            if dry_run:
                con.execute("ROLLBACK")
            else:
                record_build(con, "migrate", rules={r: STORED_RULES[r] for r in report["steps"]},
                             detail={"assumed_builder": state["status"] == "unstamped", "data_cutoff": str(data_cutoff),
                                     "from": state["built_with"]})
                con.execute("COMMIT")
        except Exception:
            con.execute("ROLLBACK")
            raise
        if dry_run:
            log.info("migrate_database: dry run, nothing changed. Run with dry_run=False to apply.")
        return report
    finally:
        if own:
            con.close()
