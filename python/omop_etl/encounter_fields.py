"""Encounter fields the readmission models did not use yet: payer, DRG, admission and discharge times, admitting source and the
attending provider's specialty (0.47.0 development; deep-model / champion-challenger track, not the shallow-models paper).

Inventory I01 and test E01 (2026-12-08) found these fields in the raw PCORnet ``ENCOUNTER`` and ``PROVIDER`` files of every site,
but site databases built before this release never loaded them into OMOP (visit times all midnight, ``payer_plan_period`` and
``cost`` empty, ``admitted_from`` not set). On the frozen temporal hold-out they lifted early-stopped XGBoost from 0.716 to 0.720
AUROC. This module puts them where the OMOP CDM v5.4 keeps them and reads them back as features:

* :func:`backfill_encounter_fields` - from a raw ``ENCOUNTER`` (and optionally ``PROVIDER``) file into an OMOP connection:
  ``visit_occurrence.visit_start_datetime`` / ``visit_end_datetime`` (only where they hold midnight of the same date),
  ``visit_occurrence.admitted_from_source_value``, ``payer_plan_period`` (primary and secondary payer for the stay's dates, payer
  concept from the ``SOP`` vocabulary when the vocabulary has it), ``cost`` (one ``Visit`` row with ``drg_source_value`` and the
  ``DRG`` vocabulary concept), ``provider.specialty_concept_id`` (``NUCC``) and an empty ``visit_occurrence.provider_id``.
  Idempotent, never overwrites a value that is already there, ``dry_run=True`` counts only.
* :func:`stay_overlay` - an in-memory OMOP connection holding only the index stays' visits (and the provider, payer and cost rows),
  built from a site database opened read-only, so a backfill never touches the site database.
* :func:`extract_encounter_fields` - one row per stay of raw categories and numbers (codes are rolled up through the vocabulary:
  payer to its top-level SOP group, DRG to its Major Diagnostic Category, specialty to its NUCC classification).
* :func:`encode_encounter_fields` - one-hot columns for categories with at least ``min_share`` of the stays (fitted on the pooled
  stays and returned, so a new site is encoded with the same columns), plus a ``<group>_missing`` indicator per group.
* :func:`extract_site_encounter_fields` - all of the above for every site of a run's private folder; ``save`` / ``load`` /
  :func:`join_encounter_fields` handle the row-level table (keep it private, like every row-level file of a run).

Timing: DRG is assigned when the stay is billed, after discharge (the index stay's diagnoses, already used, are coded by discharge
too). In live scoring at discharge it may be missing; ``drg_missing`` carries that.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np
import pandas as pd

from omop_etl._duckdb_compat import fetchone
from omop_etl.pcornet_codes import SOP_NO_PAYER_CODES

__all__ = ["backfill_encounter_fields", "stay_overlay", "extract_encounter_fields", "encode_encounter_fields", "extract_site_encounter_fields",
           "save_encounter_fields", "load_encounter_fields", "join_encounter_fields", "SOP_TOP_LEVEL", "PCORNET_ADMITTING_SOURCE",
           "CATEGORY_GROUPS", "PRIMARY_PAYER_PLAN", "SECONDARY_PAYER_PLAN", "EncounterFieldsError"]

#: Source of Payment Typology: the first digit of a code is its top-level group (the SOP standard's own hierarchy; the OMOP ``SOP``
#: vocabulary encodes the same tree). Used to name the groups and when the vocabulary has no SOP concepts.
SOP_TOP_LEVEL: dict[str, str] = {"1": "medicare", "2": "medicaid", "3": "other_government", "4": "corrections", "5": "private",
                                 "6": "bcbs", "7": "managed_care_unspecified", "8": "no_payment", "9": "other"}
#: PCORnet CDM ``ENCOUNTER.ADMITTING_SOURCE`` value set (NI / UN / OT and blank are missing).
PCORNET_ADMITTING_SOURCE = ("AF", "AL", "AV", "ED", "HH", "HO", "HS", "IP", "NH", "RH", "RS", "SN")
#: ``payer_plan_period.plan_source_value`` of the rows this module writes.
PRIMARY_PAYER_PLAN, SECONDARY_PAYER_PLAN = "PCORnet PAYER_TYPE_PRIMARY", "PCORnet PAYER_TYPE_SECONDARY"
#: Categorical groups of :func:`extract_encounter_fields` and the prefix of their one-hot columns.
CATEGORY_GROUPS = {"payer_group": "payer", "mdc": "mdc", "admit_source": "admit_src", "specialty": "spec"}
_MISSING = ("", "NI", "UN", "OT", "NULL")
_TYPE_EHR = 32817  # Type Concept "EHR"
_KEYS = ["site_source", "visit_occurrence_id"]


class EncounterFieldsError(RuntimeError):
    """A raw file without the columns needed, or a table that does not match the stays it is joined to."""


def _tables(con) -> set[str]:
    return {r[0].lower() for r in con.execute("SELECT table_name FROM duckdb_tables() UNION SELECT view_name FROM duckdb_views()").fetchall()}


def _cols(con, table: str) -> set[str]:
    return {r[0].lower() for r in con.execute(f"DESCRIBE SELECT * FROM {table} LIMIT 0").fetchall()}


def _clean(expr: str) -> str:
    bad = ", ".join(f"'{v}'" for v in _MISSING)
    return f"CASE WHEN upper(trim(coalesce({expr}, ''))) IN ({bad}) THEN NULL ELSE upper(trim({expr})) END"


def _one(expr: str) -> str:
    """The value when every raw row of an encounter agrees, else NULL."""
    return f"CASE WHEN count(DISTINCT {expr}) = 1 THEN max({expr}) END"


def backfill_encounter_fields(con, encounter, *, provider=None, dry_run: bool = False) -> dict[str, int]:
    """Load payer, DRG, visit times, admitting source and provider specialty from raw PCORnet files into ``con`` (see the module).

    ``encounter`` / ``provider``: ``.csv``, ``.parquet`` or single-file ``.zip``. Encounters are matched to visits by
    ``visit_source_value`` = ``ENCOUNTERID`` (as the converter writes it); a field whose raw rows for one encounter disagree is left
    alone. Tables or columns the database does not have are skipped. Returns counts (``matched``, ``times_start``, ``times_end``,
    ``admitted_from``, ``payer_primary``, ``payer_secondary``, ``drg``, ``drg_concept``, ``provider_specialty``, ``provider_added``,
    ``visit_provider``); with ``dry_run`` they are what would be written. With ``provider``, a provider named by an encounter but missing
    from the database is added, and a visit whose provider is missing or has no specialty is linked to its encounter's provider when that
    one has a specialty; a link to a provider with a specialty is never replaced."""
    from omop_etl.build_omop_cdm import _insert_mapped_cols
    from omop_etl.lab_text import _date_sql, _hhmm_sql, _open_raw_relation

    have_t = _tables(con)
    if "visit_occurrence" not in have_t:
        raise EncounterFieldsError("the database has no visit_occurrence table.")
    vcols = _cols(con, "visit_occurrence")
    if "visit_source_value" not in vcols:
        raise EncounterFieldsError("visit_occurrence has no visit_source_value (the ENCOUNTERID) to match encounters on.")
    out = dict.fromkeys(("matched", "times_start", "times_end", "admitted_from", "payer_primary", "payer_secondary", "drg", "drg_concept",
                         "provider_specialty", "provider_added", "visit_provider"), 0)
    has_concept = "concept" in have_t
    temps, temps_extra = ("_ef_raw", "_ef", "_ef_prov"), []
    try:
        with _open_raw_relation(encounter) as (src, _):
            have = {r[0].upper(): r[0] for r in con.execute(f"DESCRIBE SELECT * FROM {src} LIMIT 0").fetchall()}
            if "ENCOUNTERID" not in have:
                raise EncounterFieldsError("the ENCOUNTER file has no ENCOUNTERID column.")
            col = lambda n: f"r.{have[n]}" if n in have else "CAST(NULL AS VARCHAR)"  # noqa: E731
            sel = {
                "eid": f"trim(CAST(r.{have['ENCOUNTERID']} AS VARCHAR))",
                "adate": _date_sql([have["ADMIT_DATE"]], "r") if "ADMIT_DATE" in have else "CAST(NULL AS DATE)",
                "atime": _hhmm_sql(have["ADMIT_TIME"], "r") if "ADMIT_TIME" in have else "CAST(NULL AS VARCHAR)",
                "ddate": _date_sql([have["DISCHARGE_DATE"]], "r") if "DISCHARGE_DATE" in have else "CAST(NULL AS DATE)",
                "dtime": _hhmm_sql(have["DISCHARGE_TIME"], "r") if "DISCHARGE_TIME" in have else "CAST(NULL AS VARCHAR)",
                "asrc": _clean(col("ADMITTING_SOURCE")), "pay1": _clean(col("PAYER_TYPE_PRIMARY")), "pay2": _clean(col("PAYER_TYPE_SECONDARY")),
                "drg": _clean(col("DRG")), "drgt": _clean(col("DRG_TYPE")), "prov": f"NULLIF(trim(CAST({col('PROVIDERID')} AS VARCHAR)), '')",
            }
            # keep only the raw rows of encounters the database holds (E10b: the whole raw file was copied into a temp table first)
            con.execute("CREATE OR REPLACE TEMP TABLE _ef_raw AS SELECT " + ", ".join(f"{v} AS {k}" for k, v in sel.items()) + f" FROM {src} r "
                        f"WHERE {sel['eid']} IN (SELECT trim(CAST(visit_source_value AS VARCHAR)) FROM visit_occurrence)")
        con.execute(f"""CREATE OR REPLACE TEMP TABLE _ef AS
            SELECT v.visit_occurrence_id AS vid, v.person_id AS pid, v.visit_start_date AS vsd, v.visit_end_date AS ved,
                   {', '.join(f'{_one("e." + k)} AS {k}' for k in sel if k != 'eid')}
            FROM visit_occurrence v JOIN _ef_raw e ON e.eid = trim(CAST(v.visit_source_value AS VARCHAR))
            GROUP BY ALL""")
        out["matched"] = int(fetchone(con.execute("SELECT count(*) FROM _ef"))[0])

        # visit times: only a datetime that is missing or midnight of the same date, and only from the same raw date
        for which, dcol, tcol, vd, key in (("start", "adate", "atime", "vsd", "times_start"), ("end", "ddate", "dtime", "ved", "times_end")):
            tgt = f"visit_{which}_datetime"
            if tgt not in vcols:
                continue
            cond = (f"e.{tcol} IS NOT NULL AND e.{dcol} = e.{vd} AND v.visit_occurrence_id = e.vid "
                    f"AND (v.{tgt} IS NULL OR v.{tgt} = CAST(e.{vd} AS TIMESTAMP)) AND e.{tcol} <> '00:00'")
            out[key] = int(fetchone(con.execute(f"SELECT count(*) FROM visit_occurrence v, _ef e WHERE {cond}"))[0])
            if out[key] and not dry_run:
                con.execute(f"UPDATE visit_occurrence v SET {tgt} = TRY_CAST(CAST(e.{vd} AS VARCHAR) || ' ' || e.{tcol} || ':00' AS TIMESTAMP) "
                            f"FROM _ef e WHERE {cond}")

        asv = "admitted_from_source_value" if "admitted_from_source_value" in vcols else ("admitting_source_value" if "admitting_source_value" in vcols else None)
        if asv:
            cond = f"v.visit_occurrence_id = e.vid AND e.asrc IS NOT NULL AND (v.{asv} IS NULL OR trim(v.{asv}) = '')"
            out["admitted_from"] = int(fetchone(con.execute(f"SELECT count(*) FROM visit_occurrence v, _ef e WHERE {cond}"))[0])
            if out["admitted_from"] and not dry_run:
                con.execute(f"UPDATE visit_occurrence v SET {asv} = e.asrc FROM _ef e WHERE {cond}")

        if "payer_plan_period" in have_t:
            sop = ("(SELECT min(c.concept_id) FROM concept c WHERE c.vocabulary_id = 'SOP' AND c.concept_code = x.code)" if has_concept else "0")
            for key, vcol, plan in (("payer_primary", "pay1", PRIMARY_PAYER_PLAN), ("payer_secondary", "pay2", SECONDARY_PAYER_PLAN)):
                rows = f"""FROM (SELECT e.pid, e.vsd, e.ved, e.{vcol} AS code FROM _ef e WHERE e.{vcol} IS NOT NULL AND e.ved IS NOT NULL) x
                    WHERE NOT EXISTS (SELECT 1 FROM payer_plan_period p WHERE p.person_id = x.pid AND p.payer_plan_period_start_date = x.vsd
                                      AND p.payer_plan_period_end_date = x.ved AND p.plan_source_value = '{plan}')"""
                out[key] = int(fetchone(con.execute(f"SELECT count(*) {rows}"))[0])
                if out[key] and not dry_run:
                    _insert_mapped_cols(con, "payer_plan_period", {
                        "payer_plan_period_id": "(SELECT coalesce(max(payer_plan_period_id), 0) FROM payer_plan_period) + row_number() OVER (ORDER BY x.pid, x.vsd)",
                        "person_id": "x.pid", "payer_plan_period_start_date": "x.vsd", "payer_plan_period_end_date": "x.ved",
                        "payer_concept_id": f"coalesce({sop}, 0)", "payer_source_value": "x.code", "payer_source_concept_id": f"coalesce({sop}, 0)",
                        "plan_concept_id": "0", "plan_source_value": f"'{plan}'", "sponsor_concept_id": "0", "stop_reason_concept_id": "0",
                    }, rows)

        if "cost" in have_t:
            drg_code = "lpad(x.drg, 3, '0')"
            drg_cid = (f"""(SELECT c.concept_id FROM concept c WHERE c.vocabulary_id = 'DRG' AND c.concept_code = {drg_code}
                            ORDER BY (x.ved BETWEEN c.valid_start_date AND c.valid_end_date) DESC, c.valid_end_date DESC, c.concept_id LIMIT 1)"""
                       if has_concept else "NULL")
            # MS-DRG only (DRG_TYPE 02, or not given); the older CMS-DRG codes (01) keep their source value and concept 0
            rows = """FROM (SELECT e.vid, e.drg, e.drgt, e.ved FROM _ef e WHERE regexp_full_match(coalesce(e.drg, ''), '\\d{1,3}')) x
                WHERE NOT EXISTS (SELECT 1 FROM cost k WHERE k.cost_event_id = x.vid AND k.cost_domain_id = 'Visit' AND k.drg_source_value IS NOT NULL)"""
            out["drg"] = int(fetchone(con.execute(f"SELECT count(*) {rows}"))[0])
            if has_concept:
                out["drg_concept"] = int(fetchone(con.execute(f"SELECT count(*) {rows} AND coalesce(x.drgt, '02') = '02' AND {drg_cid} IS NOT NULL"))[0])
            if out["drg"] and not dry_run:
                _insert_mapped_cols(con, "cost", {
                    "cost_id": "(SELECT coalesce(max(cost_id), 0) FROM cost) + row_number() OVER (ORDER BY x.vid)",
                    "cost_event_id": "x.vid", "cost_domain_id": "'Visit'", "cost_type_concept_id": str(_TYPE_EHR),
                    "drg_concept_id": f"CASE WHEN coalesce(x.drgt, '02') = '02' THEN coalesce({drg_cid}, 0) ELSE 0 END",
                    "drg_source_value": drg_code,
                }, rows)

        if "provider" in have_t:
            pcols = _cols(con, "provider")
            if provider is not None and {"provider_source_value", "specialty_concept_id"} <= pcols:
                with _open_raw_relation(provider) as (psrc, _):
                    ph = {r[0].upper(): r[0] for r in con.execute(f"DESCRIBE SELECT * FROM {psrc} LIMIT 0").fetchall()}
                    if "PROVIDERID" in ph and "PROVIDER_SPECIALTY_PRIMARY" in ph:
                        con.execute(f"""CREATE OR REPLACE TEMP TABLE _ef_prov AS
                            SELECT trim(CAST(r.{ph['PROVIDERID']} AS VARCHAR)) AS prov, {_one(_clean('r.' + ph['PROVIDER_SPECIALTY_PRIMARY']))} AS code
                            FROM {psrc} r GROUP BY 1""")
                        nucc = ("""(SELECT coalesce(max(CASE WHEN c.standard_concept = 'S' THEN c.concept_id END), max(cr.concept_id_2))
                                    FROM concept c LEFT JOIN concept_relationship cr ON cr.concept_id_1 = c.concept_id AND cr.relationship_id = 'Maps to'
                                         AND cr.invalid_reason IS NULL
                                    WHERE c.vocabulary_id = 'NUCC' AND upper(c.concept_code) = s.code)""" if has_concept and "concept_relationship" in have_t else "NULL")
                        nucc_src = ("(SELECT min(c.concept_id) FROM concept c WHERE c.vocabulary_id = 'NUCC' AND upper(c.concept_code) = s.code)"
                                    if has_concept else "NULL")
                        # a non-standard NUCC code without a 'Maps to' row still records its NUCC source concept (specialty_concept_id
                        # stays 0); once recorded, the row is not counted again (idempotent)
                        has_src = "specialty_source_concept_id" in pcols and nucc_src != "NULL"
                        todo = (f"({nucc} IS NOT NULL OR ({nucc_src} IS NOT NULL AND coalesce(p.specialty_source_concept_id, 0) = 0))"
                                if has_src else f"{nucc} IS NOT NULL")
                        cond = (f"trim(CAST(p.provider_source_value AS VARCHAR)) = s.prov AND s.code IS NOT NULL "
                                f"AND coalesce(p.specialty_concept_id, 0) = 0 AND {todo}")
                        out["provider_specialty"] = int(fetchone(con.execute(f"SELECT count(*) FROM provider p, _ef_prov s WHERE {cond}"))[0])
                        if out["provider_specialty"] and not dry_run:
                            src_set = ", specialty_source_value = coalesce(p.specialty_source_value, s.code)" if "specialty_source_value" in pcols else ""
                            if has_src:
                                # the NUCC concept itself (E10b: most classification-level NUCC codes are non-standard and map to
                                # Medicare Specialty / ABMS, so specialty_concept_id alone loses the NUCC code)
                                src_set += f", specialty_source_concept_id = coalesce(nullif(p.specialty_source_concept_id, 0), {nucc_src}, 0)"
                            con.execute(f"UPDATE provider p SET specialty_concept_id = coalesce({nucc}, 0){src_set} FROM _ef_prov s WHERE {cond}")
                        # a provider the stays' encounters name that the database does not hold under its PROVIDERID (E10: site builders
                        # keyed providers differently): add it, so the visit can be linked to the encounter's own provider below
                        new_p = """FROM _ef_prov s WHERE s.code IS NOT NULL AND s.prov IN (SELECT prov FROM _ef WHERE prov IS NOT NULL)
                            AND NOT EXISTS (SELECT 1 FROM provider p WHERE trim(CAST(p.provider_source_value AS VARCHAR)) = s.prov)"""
                        out["provider_added"] = int(fetchone(con.execute(f"SELECT count(*) {new_p}"))[0])
                        if out["provider_added"] and not dry_run:
                            _insert_mapped_cols(con, "provider", {
                                "provider_id": "(SELECT coalesce(max(provider_id), 0) FROM provider) + row_number() OVER (ORDER BY s.prov)",
                                "provider_source_value": "s.prov", "specialty_concept_id": f"coalesce({nucc}, 0)", "specialty_source_value": "s.code",
                                "gender_concept_id": "0", "specialty_source_concept_id": f"coalesce({nucc_src}, 0)" if nucc_src != "NULL" else "0",
                                "gender_source_concept_id": "0"}, new_p)
            if "provider_id" in vcols and "provider_source_value" in pcols:
                # link the visit to its encounter's provider when it has none, or when the one it has carries no specialty and the
                # encounter's own provider does (a link that holds a specialty is never replaced)
                # one hash-joined link table (E10b: correlated subqueries per visit x provider pair took minutes per site)
                src_spec = " OR coalesce(specialty_source_concept_id, 0) <> 0" if "specialty_source_concept_id" in pcols else ""
                con.execute(f"""CREATE OR REPLACE TEMP TABLE _ef_link AS
                    WITH pmap AS (SELECT trim(CAST(provider_source_value AS VARCHAR)) AS prov, min(provider_id) AS pid FROM provider
                                  WHERE provider_source_value IS NOT NULL GROUP BY 1),
                         spec AS (SELECT provider_id, coalesce(specialty_concept_id, 0) <> 0{src_spec} AS has_spec FROM provider)
                    SELECT e.vid, m.pid AS new_pid FROM _ef e
                    JOIN visit_occurrence v ON v.visit_occurrence_id = e.vid
                    JOIN pmap m ON m.prov = e.prov
                    LEFT JOIN spec cur ON cur.provider_id = v.provider_id
                    JOIN spec tgt ON tgt.provider_id = m.pid
                    WHERE e.prov IS NOT NULL AND v.provider_id IS DISTINCT FROM m.pid
                      AND (v.provider_id IS NULL OR (NOT coalesce(cur.has_spec, FALSE) AND tgt.has_spec))""")
                temps_extra.append("_ef_link")
                out["visit_provider"] = int(fetchone(con.execute("SELECT count(*) FROM _ef_link"))[0])
                if out["visit_provider"] and not dry_run:
                    con.execute("UPDATE visit_occurrence v SET provider_id = l.new_pid FROM _ef_link l WHERE v.visit_occurrence_id = l.vid")
        return out
    finally:
        for t in (*temps, *temps_extra):
            con.execute(f"DROP TABLE IF EXISTS {t}")


def stay_overlay(db_path: str | os.PathLike, stays: pd.DataFrame, *, vocabulary_db: str | os.PathLike | None = "auto"):
    """An in-memory DuckDB connection with only the index stays' rows of ``visit_occurrence``, the whole ``provider`` table and the
    stays' ``payer_plan_period`` / ``cost`` rows (empty tables with the CDM columns when the site has none), plus the vocabulary as views.

    ``db_path`` is opened read-only through ``ATTACH``; nothing is written to it. ``stays`` needs ``visit_occurrence_id``.
    ``vocabulary_db="auto"`` attaches ``central_vocabulary.duckdb`` next to the site file when it exists (as the study run does)."""
    import duckdb

    from omop_etl.paths import sql_path_literal

    con = duckdb.connect()
    con.execute(f"ATTACH {sql_path_literal(str(db_path))} AS src (READ_ONLY)")
    if vocabulary_db == "auto":
        cand = Path(db_path).with_name("central_vocabulary.duckdb")
        vocabulary_db = cand if cand.is_file() else None
    if vocabulary_db is not None:
        con.execute(f"ATTACH {sql_path_literal(str(vocabulary_db))} AS central_vocab (READ_ONLY)")
    src_tables = {r[0].lower() for r in con.execute(
        "SELECT table_name FROM duckdb_tables() WHERE database_name = 'src' UNION SELECT view_name FROM duckdb_views() WHERE database_name = 'src'").fetchall()}
    for v in ("concept", "concept_relationship", "concept_ancestor"):
        if vocabulary_db is not None:
            con.execute(f"CREATE VIEW {v} AS SELECT * FROM central_vocab.main.{v}")
        elif v in src_tables:
            con.execute(f"CREATE VIEW {v} AS SELECT * FROM src.main.{v}")
    con.register("_ov_stays", stays[["visit_occurrence_id"]].astype("int64"))
    con.execute("CREATE TABLE visit_occurrence AS SELECT v.* FROM src.main.visit_occurrence v WHERE v.visit_occurrence_id IN (SELECT visit_occurrence_id FROM _ov_stays)")
    con.unregister("_ov_stays")
    ddl = _cdm_ddl()
    for t, where in (("provider", ""), ("payer_plan_period", "WHERE person_id IN (SELECT person_id FROM visit_occurrence)"),
                     ("cost", "WHERE cost_domain_id = 'Visit' AND cost_event_id IN (SELECT visit_occurrence_id FROM visit_occurrence)")):
        if t in src_tables:
            con.execute(f"CREATE TABLE {t} AS SELECT * FROM src.main.{t} {where}")
        else:
            con.execute(ddl[t])
    # a site database may hold 64-bit keys (hashed ids) while its tables, or the CDM DDL, type some id columns INTEGER: widen every
    # record id (not concept ids) so a key copied from visit_occurrence or person always fits
    for t in ("visit_occurrence", "provider", "payer_plan_period", "cost"):
        for name, typ in con.execute(f"SELECT column_name, data_type FROM information_schema.columns WHERE table_name = '{t}'").fetchall():
            if name.lower().endswith("_id") and not name.lower().endswith("concept_id") and typ.upper() in ("INTEGER", "SMALLINT", "TINYINT"):
                con.execute(f'ALTER TABLE {t} ALTER COLUMN "{name}" TYPE BIGINT')
    return con


def _cdm_ddl() -> dict[str, str]:
    """``CREATE TABLE`` statements of ``provider``, ``payer_plan_period`` and ``cost`` from the bundled OMOP CDM v5.4 DuckDB DDL."""
    import re

    from omop_etl.build_omop_cdm import _resource_path

    text = Path(_resource_path("extdata", "5.4", "duckdb", "OMOPCDM_duckdb_5.4_ddl.sql")).read_text(encoding="utf-8")
    out = {}
    for t in ("provider", "payer_plan_period", "cost"):
        m = re.search(r"CREATE TABLE @cdmDatabaseSchema\." + t + r" \((.*?)\);", text, flags=re.S)
        if not m:
            raise EncounterFieldsError(f"no {t} table in the bundled CDM DDL.")
        out[t] = f"CREATE TABLE {t} ({m.group(1)})"
    return out


def extract_encounter_fields(con, stays: pd.DataFrame) -> pd.DataFrame:
    """One row per stay of ``stays`` (``visit_occurrence_id``; order kept) with numbers and raw categories:

    ``admit_hour``, ``discharge_hour``, ``los_hours`` (NaN when the visit has no time of day: both datetimes missing or midnight),
    ``admit_weekend``, ``discharge_weekend`` (from the dates), ``payer_group`` (top-level SOP group of the primary payer; through
    ``concept_ancestor`` when the vocabulary has the SOP concepts, else the code's first digit, which is the same level; SOP 99 and
    9999, which name no payer, are missing),
    ``payer_secondary_any``, ``mdc`` (Major Diagnostic Category code of the stay's MS-DRG, via the vocabulary), ``drg_severity``
    (2 "W MCC", 1 "W CC" / "W CC/MCC", 0 otherwise, from the DRG concept name; NaN without a DRG), ``drg_missing``,
    ``admit_source`` (PCORnet ADMITTING_SOURCE value; other values ``OTHER``) and ``specialty`` (the visit provider's specialty rolled up
    to its top-level NUCC ancestor through ``concept_ancestor``, else by walking ``concept_relationship`` 'Is a' within NUCC; a code with no
    parent is its own group; only when the vocabulary holds no NUCC hierarchy at all the code's classification level, its first four
    characters + ``00000X``, is used).
    A raw time of exactly 00:00 counts as no time of day: one site writes it for every untimed stay, and as hour 0 it would be a false signal."""
    have_t = _tables(con)
    vcols = _cols(con, "visit_occurrence")
    has_voc = {"concept", "concept_relationship", "concept_ancestor"} <= have_t
    con.register("_xs", pd.DataFrame({"vid": stays["visit_occurrence_id"].astype("int64").to_numpy(), "ord": np.arange(len(stays))}))
    try:
        sdt = "v.visit_start_datetime" if "visit_start_datetime" in vcols else "CAST(NULL AS TIMESTAMP)"
        edt = "v.visit_end_datetime" if "visit_end_datetime" in vcols else "CAST(NULL AS TIMESTAMP)"
        asv = "v.admitted_from_source_value" if "admitted_from_source_value" in vcols else (
            "v.admitting_source_value" if "admitting_source_value" in vcols else "CAST(NULL AS VARCHAR)")
        timed = f"(({sdt} IS NOT NULL AND {sdt} <> CAST(v.visit_start_date AS TIMESTAMP)) OR ({edt} IS NOT NULL AND {edt} <> CAST(v.visit_end_date AS TIMESTAMP)))"
        base = con.execute(f"""SELECT x.ord, v.visit_occurrence_id AS vid, v.person_id AS pid, v.visit_start_date AS vsd, v.visit_end_date AS ved,
                   CASE WHEN {timed} THEN hour({sdt}) END AS admit_hour, CASE WHEN {timed} THEN hour({edt}) END AS discharge_hour,
                   CASE WHEN {timed} AND {edt} >= {sdt} AND date_diff('minute', {sdt}, {edt}) <= 365 * 1440
                        THEN date_diff('minute', {sdt}, {edt}) / 60.0 END AS los_hours,
                   CAST(isodow(v.visit_start_date) >= 6 AS DOUBLE) AS admit_weekend, CAST(isodow(v.visit_end_date) >= 6 AS DOUBLE) AS discharge_weekend,
                   upper(trim({asv})) AS admit_source, v.provider_id AS prov
            FROM _xs x LEFT JOIN visit_occurrence v ON v.visit_occurrence_id = x.vid ORDER BY x.ord""").df()
        if base["vid"].isna().any():
            n = int(base["vid"].isna().sum())
            if n == len(base):
                raise EncounterFieldsError("none of the stays is in visit_occurrence.")
        base["admit_source"] = base["admit_source"].where(base["admit_source"].isin(PCORNET_ADMITTING_SOURCE),
                                                          np.where(base["admit_source"].isna() | base["admit_source"].isin(_MISSING), None, "OTHER"))

        # payer
        base["payer_group"], base["payer_secondary_any"] = None, 0.0
        if "payer_plan_period" in have_t:
            pay = con.execute(f"""SELECT x.ord, max(CASE WHEN p.plan_source_value = '{PRIMARY_PAYER_PLAN}' THEN coalesce(nullif(p.payer_concept_id, 0), -1) END) AS pcid,
                       max(CASE WHEN p.plan_source_value = '{PRIMARY_PAYER_PLAN}' THEN p.payer_source_value END) AS pcode,
                       max(CASE WHEN p.plan_source_value = '{SECONDARY_PAYER_PLAN}' THEN 1 ELSE 0 END) AS sec
                FROM _xs x JOIN visit_occurrence v ON v.visit_occurrence_id = x.vid
                JOIN payer_plan_period p ON p.person_id = v.person_id AND p.payer_plan_period_start_date = v.visit_start_date
                     AND p.payer_plan_period_end_date = v.visit_end_date
                GROUP BY 1""").df().set_index("ord")
            pay = pay.astype(object).where(pay.notna(), None)  # nullable integers (pd.NA) when a stay has only a secondary payer
            top = {}
            pcid = pd.to_numeric(pay["pcid"], errors="coerce").fillna(0).astype("int64")
            if has_voc and len(pay) and (pcid > 0).any():
                ids = ", ".join(str(int(i)) for i in pcid[pcid > 0].unique())
                top = {int(d): str(a) for d, a in con.execute(f"""SELECT ca.descendant_concept_id, arg_max(c.concept_code, ca.max_levels_of_separation)
                    FROM concept_ancestor ca JOIN concept c ON c.concept_id = ca.ancestor_concept_id AND c.vocabulary_id = 'SOP'
                    WHERE ca.descendant_concept_id IN ({ids}) GROUP BY 1""").fetchall()}
            # SOP 99 / 9999 name no payer: missing, not the "other" group their first digit falls in (null-code audit, 2026-12-14)
            grp = [None if isinstance(code, str) and code.strip() in SOP_NO_PAYER_CODES else
                   SOP_TOP_LEVEL.get((top[int(c)] if c in top else (code.strip() if isinstance(code, str) else ""))[:1])
                   for c, code in zip(pcid, pay["pcode"])]
            base.loc[pay.index, "payer_group"] = grp
            base.loc[pay.index, "payer_secondary_any"] = pd.to_numeric(pay["sec"], errors="coerce").fillna(0).astype(float)

        # DRG -> MDC and severity
        base["mdc"], base["drg_severity"], base["drg_missing"] = None, np.nan, 1.0
        if "cost" in have_t:
            drg = con.execute("""SELECT x.ord, max(k.drg_concept_id) AS cid, max(k.drg_source_value) AS code FROM _xs x
                JOIN cost k ON k.cost_event_id = x.vid AND k.cost_domain_id = 'Visit' AND k.drg_source_value IS NOT NULL GROUP BY 1""").df().set_index("ord")
            drg["cid"] = pd.to_numeric(drg["cid"], errors="coerce").astype("float64")
            base.loc[drg.index, "drg_missing"] = 0.0
            if has_voc and len(drg) and (drg["cid"].fillna(0) > 0).any():
                ids = ", ".join(str(int(i)) for i in drg.loc[drg["cid"].fillna(0) > 0, "cid"].unique())
                info = con.execute(f"""SELECT d.concept_id, d.concept_name,
                        coalesce((SELECT min(m.concept_code) FROM concept_relationship r JOIN concept m ON m.concept_id = r.concept_id_2 AND m.vocabulary_id = 'MDC'
                                  WHERE r.concept_id_1 = d.concept_id AND r.invalid_reason IS NULL),
                                 (SELECT min(m.concept_code) FROM concept_ancestor a JOIN concept m ON m.concept_id = a.ancestor_concept_id AND m.vocabulary_id = 'MDC'
                                  WHERE a.descendant_concept_id = d.concept_id)) AS mdc
                    FROM concept d WHERE d.concept_id IN ({ids})""").df().set_index("concept_id")
                cid = drg["cid"].fillna(0).astype("int64")
                ok = cid.isin(info.index)
                names = info["concept_name"].str.upper()
                sev = np.where(names.str.contains(r"\bW MCC\b|\bWITH MCC\b"), 2.0, np.where(names.str.contains(r"\bW CC\b|\bWITH CC\b|W CC/MCC"), 1.0, 0.0))
                sev = pd.Series(sev, index=info.index)
                base.loc[cid[ok].index, "mdc"] = info.loc[cid[ok], "mdc"].to_numpy()
                base.loc[cid[ok].index, "drg_severity"] = sev.loc[cid[ok]].to_numpy()

        # provider specialty -> NUCC classification
        base["specialty"] = None
        if "provider" in have_t and has_voc and base["prov"].notna().any():
            spec = con.execute("""SELECT x.ord, max(c.concept_id) AS cid, max(c.concept_code) AS code
                FROM _xs x JOIN visit_occurrence v ON v.visit_occurrence_id = x.vid
                JOIN provider p ON p.provider_id = v.provider_id
                JOIN concept c ON c.vocabulary_id = 'NUCC' AND c.concept_id = coalesce(
                    (SELECT n.concept_id FROM concept n WHERE n.concept_id = nullif(p.specialty_source_concept_id, 0) AND n.vocabulary_id = 'NUCC'),
                    (SELECT n.concept_id FROM concept n WHERE n.concept_id = nullif(p.specialty_concept_id, 0) AND n.vocabulary_id = 'NUCC'),
                    (SELECT min(n.concept_id) FROM concept n WHERE n.vocabulary_id = 'NUCC' AND upper(n.concept_code) = upper(trim(CAST(p.specialty_source_value AS VARCHAR)))))
                GROUP BY 1""").df().set_index("ord")
            top = _nucc_top(con, spec["cid"].astype("int64").unique().tolist(), "concept_relationship" in have_t) if len(spec) else {}
            code = spec["code"].astype(str).str.upper()
            fallback = np.where(code.str.len() == 10, code.str[:4] + "00000X", code)
            base.loc[spec.index, "specialty"] = [top.get(int(c), f) for c, f in zip(spec["cid"], fallback)]
    finally:
        con.unregister("_xs")
    keep = ["admit_hour", "discharge_hour", "los_hours", "admit_weekend", "discharge_weekend", "payer_group", "payer_secondary_any",
            "mdc", "drg_severity", "drg_missing", "admit_source", "specialty"]
    out = base[keep].copy()
    out.insert(0, "visit_occurrence_id", stays["visit_occurrence_id"].astype("int64").to_numpy())
    for c in ("admit_hour", "discharge_hour", "los_hours", "drg_severity"):
        out[c] = pd.to_numeric(out[c], errors="coerce").astype("float64")
    return out


def encode_encounter_fields(raw: pd.DataFrame, *, min_share: float = 0.01, categories: Mapping[str, Sequence[str]] | None = None
                            ) -> tuple[pd.DataFrame, dict[str, list[str]]]:
    """Numeric feature table from :func:`extract_encounter_fields` rows: numbers kept, each categorical group one-hot coded over its
    categories plus ``<prefix>_missing``. ``categories`` (a previous call's second return value) fixes the columns, so a new site gets
    the training columns; without it a category is kept when it has at least ``min_share`` of the rows. Columns other than the raw
    fields (keys) pass through unchanged."""
    fitted: dict[str, list[str]] = {}
    out = raw.drop(columns=[c for c in CATEGORY_GROUPS if c in raw.columns]).copy()
    for col, prefix in CATEGORY_GROUPS.items():
        if col not in raw.columns:
            continue
        s = raw[col].astype("object").where(raw[col].notna(), None)
        if categories is not None:
            cats = list(categories.get(col, []))
        else:
            share = s.value_counts(dropna=True) / max(len(s), 1)
            cats = sorted(str(k) for k, v in share.items() if v >= min_share)
        fitted[col] = cats
        for k in cats:
            out[f"{prefix}_{str(k).lower()}"] = (s.astype(str) == str(k)).astype("float64").to_numpy()
        out[f"{prefix}_missing"] = s.isna().astype("float64").to_numpy()
    return out, fitted


def _nucc_top(con, cids: list[int], has_rel: bool) -> dict[int, str]:
    """Top-level NUCC ancestor code of each concept: the farthest NUCC ancestor in ``concept_ancestor``, else the root reached by walking
    ``concept_relationship`` 'Is a' within NUCC (E10b: the shared vocabulary keeps the NUCC hierarchy there, with almost no NUCC rows in
    ``concept_ancestor``; the classification-level code left 3 categories with >= 1% of stays). A concept with no NUCC parent but a
    vocabulary that has a NUCC hierarchy keeps its own code; with no NUCC hierarchy at all the caller falls back to the classification level."""
    if not cids:
        return {}
    ids = ", ".join(str(int(i)) for i in cids)
    label = "coalesce(nullif(upper(a.concept_code), ''), CAST(a.concept_id AS VARCHAR))"
    rows = con.execute(f"""SELECT ca.descendant_concept_id, arg_max({label}, ca.max_levels_of_separation), max(ca.max_levels_of_separation)
        FROM concept_ancestor ca JOIN concept a ON a.concept_id = ca.ancestor_concept_id AND a.vocabulary_id = 'NUCC'
        WHERE ca.descendant_concept_id IN ({ids}) GROUP BY 1""").fetchall()
    top = {int(d): str(t) for d, t, lv in rows if lv and lv > 0}
    hierarchy = bool(fetchone(con.execute("""SELECT count(*) > 0 FROM concept_ancestor ca JOIN concept a ON a.concept_id = ca.ancestor_concept_id
        AND a.vocabulary_id = 'NUCC' WHERE ca.max_levels_of_separation > 0"""))[0])
    if has_rel:
        rest = [i for i in cids if int(i) not in top]
        if rest:
            walk = con.execute(f"""WITH RECURSIVE up(start, cid, depth) AS (
                    SELECT unnest([{", ".join(str(int(i)) for i in rest)}]), unnest([{", ".join(str(int(i)) for i in rest)}]), 0
                    UNION ALL
                    SELECT u.start, r.concept_id_2, u.depth + 1 FROM up u
                    JOIN concept_relationship r ON r.concept_id_1 = u.cid AND r.relationship_id = 'Is a' AND r.invalid_reason IS NULL
                         AND r.concept_id_2 <> u.cid
                    JOIN concept p ON p.concept_id = r.concept_id_2 AND p.vocabulary_id = 'NUCC'
                    WHERE u.depth < 10)
                SELECT u.start, arg_max({label}, u.depth), max(u.depth) FROM up u JOIN concept a ON a.concept_id = u.cid GROUP BY 1""").fetchall()
            top.update({int(d): str(t) for d, t, dep in walk if dep and dep > 0})
            hierarchy = hierarchy or bool(fetchone(con.execute("""SELECT count(*) > 0 FROM concept_relationship r
                JOIN concept a ON a.concept_id = r.concept_id_1 AND a.vocabulary_id = 'NUCC'
                JOIN concept b ON b.concept_id = r.concept_id_2 AND b.vocabulary_id = 'NUCC'
                WHERE r.relationship_id = 'Is a' AND r.invalid_reason IS NULL AND r.concept_id_1 <> r.concept_id_2"""))[0])
    if hierarchy:  # a concept with no NUCC parent is a top-level code itself
        for cid, code in con.execute(f"SELECT concept_id, upper(concept_code) FROM concept WHERE concept_id IN ({ids})").fetchall():
            top.setdefault(int(cid), str(code))
    return top


def extract_site_encounter_fields(db_dir: str | os.PathLike, private_dir: str | os.PathLike, sites: Sequence[str], *,
                                  encounter: Mapping[str, Sequence[str | os.PathLike]] | None = None,
                                  provider: Mapping[str, str | os.PathLike] | None = None, min_share: float = 0.01, limit: int | None = None,
                                  features_pattern: str = "features_{site}.parquet", db_pattern: str = "omop_{site}.duckdb",
                                  vocabulary_db: str | os.PathLike | None = "auto", match_enough: float | None = None,
                                  progress=None) -> dict[str, Any]:
    """Encounter features for every stay of ``private_dir/features_<site>.parquet``, keyed by ``site_source`` and ``visit_occurrence_id``.

    For each site the stays' rows are copied into memory (:func:`stay_overlay`; the site database is only read). With ``encounter``
    (``{site: [raw ENCOUNTER file, ...]}``) the raw fields are backfilled into that copy first; with several files for a site the one
    that matches the most stays is used. ``provider`` (``{site: raw PROVIDER file}``) adds the specialty. Categories are chosen on the
    pooled stays. Choosing among versions reads each file's ``ENCOUNTERID`` column in full (E10b: about 60 GB for 15 versions took
    15 minutes): pass one file per site when the version is known, or ``match_enough`` (e.g. 0.99) to stop at the first file that matches
    that share of the stays. ``progress`` (e.g. ``print``) gets one line per site and per candidate file, with positions and shares only.
    Returns ``{"table": DataFrame, "categories": {...}, "summary": {aggregate shares, no counts per site}}``."""
    import time

    t0 = time.time()
    raws, summary_sites = [], []
    for k, site in enumerate(sites, 1):
        f = Path(private_dir) / features_pattern.format(site=site)
        if not f.is_file():
            raise EncounterFieldsError(f"{f.name} not found in the private folder.")
        feat = pd.read_parquet(f, columns=None)
        if limit:
            feat = feat.head(int(limit))
        need = {"visit_occurrence_id", "site_source"} - set(feat.columns)
        if need:
            raise EncounterFieldsError(f"{f.name} lacks {sorted(need)}.")
        db = Path(db_dir) / db_pattern.format(site=site)
        best, best_i, best_share, files = None, None, -1.0, list((encounter or {}).get(site, []) or [])
        con = stay_overlay(db, feat, vocabulary_db=vocabulary_db)
        try:
            for i, path in enumerate(files):  # the extract version that matches the most stays (reads the ENCOUNTERID column only)
                # one candidate: no choice to make, so skip the extra full read of the file (E10b: the largest file took > 2 min a pass)
                share = _match_share(con, path, len(feat)) if len(files) > 1 else None
                if share is None:
                    best, best_i = path, i
                    break
                if progress:
                    progress(f"site {k} of {len(sites)}: version {i + 1} of {len(files)} matches {100 * share:.1f}% ({time.time() - t0:.0f} s)")
                if share > best_share:
                    best, best_i, best_share = path, i, share
                if match_enough is not None and share >= match_enough:
                    break
            counts = backfill_encounter_fields(con, best, provider=(provider or {}).get(site)) if best is not None else {}
            if best is not None and best_share < 0:  # single candidate: its match share comes from the backfill itself
                best_share = counts.get("matched", 0) / max(len(feat), 1)
                if progress:
                    progress(f"site {k} of {len(sites)}: version 1 of 1 matches {100 * best_share:.1f}% ({time.time() - t0:.0f} s)")
            r = extract_encounter_fields(con, feat)
        finally:
            con.close()
        r.insert(0, "site_source", feat["site_source"].astype(str).to_numpy())
        raws.append(r)
        if progress:
            progress(f"site {k} of {len(sites)} done ({time.time() - t0:.0f} s)")
        summary_sites.append({"match_share": round(best_share, 3) if best is not None else None, "n_candidates": len(files), "chosen_index": best_i,
                              **{f"{k}_share": round(v / max(len(feat), 1), 3) for k, v in counts.items() if k != "matched"}})
    raw = pd.concat(raws, ignore_index=True)
    table, cats = encode_encounter_fields(raw, min_share=min_share)
    fill = {c: round(float(raw[c].notna().mean()), 3) for c in ("admit_hour", "payer_group", "mdc", "drg_severity", "admit_source", "specialty")}
    return {"table": table, "categories": cats, "summary": {"n_sites": len(sites), "fill_share": fill, "sites": summary_sites}}


def _match_share(con, path, n_stays: int) -> float:
    """Share of the overlay's stays whose ``visit_source_value`` is an ``ENCOUNTERID`` of the raw file (0 when it has no such column)."""
    from omop_etl.lab_text import _open_raw_relation

    with _open_raw_relation(path) as (src, _):
        have = {r[0].upper(): r[0] for r in con.execute(f"DESCRIBE SELECT * FROM {src} LIMIT 0").fetchall()}
        if "ENCOUNTERID" not in have:
            return 0.0
        n = fetchone(con.execute(f"""SELECT count(*) FROM visit_occurrence v WHERE trim(CAST(v.visit_source_value AS VARCHAR)) IN
            (SELECT DISTINCT trim(CAST(r.{have['ENCOUNTERID']} AS VARCHAR)) FROM (SELECT {have['ENCOUNTERID']} FROM {src}) r)"""))[0]
    return int(n) / max(n_stays, 1)


def save_encounter_fields(out_dir: str | os.PathLike, result: Mapping[str, Any]) -> Path:
    """``encounter_fields.parquet`` (row-level: keep private) and ``encounter_fields.json`` (categories and aggregate shares)."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    result["table"].to_parquet(out / "encounter_fields.parquet", index=False)
    from omop_etl import __version__

    meta = {"package_version": __version__, "categories": result["categories"], "columns": [c for c in result["table"].columns if c not in _KEYS],
            "summary": result.get("summary", {})}
    (out / "encounter_fields.json").write_text(json.dumps(meta, indent=1, default=str), encoding="utf-8")
    return out


def load_encounter_fields(path: str | os.PathLike) -> pd.DataFrame:
    """The table written by :func:`save_encounter_fields` (``path`` is its folder or the parquet file)."""
    p = Path(path)
    return pd.read_parquet(p / "encounter_fields.parquet" if p.is_dir() else p)


def join_encounter_fields(df: pd.DataFrame, table: pd.DataFrame, *, max_missing_share: float = 0.01) -> tuple[pd.DataFrame, list[str]]:
    """``(df with the table's feature columns added, their names)``, joined on ``site_source`` and ``visit_occurrence_id`` in ``df``'s
    row order. Stays without an entry get NaN; more than ``max_missing_share`` of them raises :class:`EncounterFieldsError`. A column
    already in ``df`` is refused."""
    if not set(_KEYS) <= set(df.columns) or not set(_KEYS) <= set(table.columns):
        raise EncounterFieldsError(f"both tables need {_KEYS}.")
    cols = [c for c in table.columns if c not in _KEYS]
    clash = sorted(set(cols) & set(df.columns))
    if clash:
        raise EncounterFieldsError(f"columns already in the frame: {clash[:5]}")
    t = table.assign(site_source=table["site_source"].astype(str), visit_occurrence_id=table["visit_occurrence_id"].astype("int64"))
    if t.duplicated(_KEYS).any():
        raise EncounterFieldsError("the encounter table has duplicate (site_source, visit_occurrence_id) keys.")
    left = df[_KEYS].assign(site_source=df["site_source"].astype(str), visit_occurrence_id=df["visit_occurrence_id"].astype("int64"))
    m = left.merge(t, on=_KEYS, how="left", validate="one_to_one", indicator=True)
    missing = float((m["_merge"] == "left_only").mean())
    if missing > max_missing_share:
        raise EncounterFieldsError(f"{100 * missing:.1f}% of the frame's stays are not in the encounter table (limit {100 * max_missing_share:.1f}%).")
    out = df.copy()
    for c in cols:
        out[c] = m[c].to_numpy()
    return out, cols
