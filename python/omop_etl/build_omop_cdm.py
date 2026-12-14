"""PCORnet -> OMOP CDM v5.4 ETL (Python implementation).

Usage:
    python python/omop_etl/build_omop_cdm.py --source-dir path/to/pcornet_extract [--db-path omop_cdm.duckdb]

Mirrors R/etl_pcornet.R table-for-table. Both read the same PCORnet-format
source directory, share the same schema and concept-resolution logic, and generate
100% deterministic surrogate keys and OHDSI v5.4 tables.
"""

import argparse
import contextlib
import os
import re
import warnings
import duckdb
from omop_etl.paths import sanitize_sql_path, sql_path_literal
from omop_etl._duckdb_compat import fetchone
from omop_etl._log import get_logger
from omop_etl._log import get_logger as _debug_log

log = get_logger(__name__)

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__))


def _resource_path(*repo_relative_parts):
    packaged = os.path.join(PACKAGE_DIR, "resources", *repo_relative_parts)
    if os.path.exists(packaged):
        return packaged
    return os.path.join(REPO_ROOT, "inst", *repo_relative_parts)


# EHR-derived record, per the OMOP Type Concept vocabulary.
TYPE_CONCEPT_EHR_ENCOUNTER = 32827
TYPE_CONCEPT_EHR_CONDITION = 32020
TYPE_CONCEPT_EHR_PROCEDURE = 32817
TYPE_CONCEPT_EHR_MEASUREMENT = 32817
CONCEPT_TOBACCO_SMOKING_STATUS = 43054909  # LOINC 72166-2 "Tobacco smoking status"
TYPE_CONCEPT_EHR_DRUG = 32838
TYPE_CONCEPT_MED_ADMIN = 38000180  # Inpatient administration
TYPE_CONCEPT_DISPENSING = 38000175  # Prescription dispensed in pharmacy
TYPE_CONCEPT_EHR_DEATH = 32815
TYPE_CONCEPT_PRIMARY_DX = 44786627  # "Primary admission diagnosis"

DEFAULT_ALIASES = {
    "PATID": ["PATID", "SSID", "PAT_ID", "PERSON_ID"],
    "PROVIDERID": ["PROVIDERID", "PROVIDER_ID", "MEDADMIN_PROVIDERID", "RX_PROVIDERID"],
    "ENCOUNTERID": ["ENCOUNTERID", "ENCOUNTER_ID"],
    "DIAGNOSISID": ["DIAGNOSISID", "DIAGNOSIS_ID"],
    "PROCEDURESID": ["PROCEDURESID", "PROCEDURES_ID", "PROCEDUREID"],
    "LAB_RESULT_CM_ID": ["LAB_RESULT_CM_ID", "LAB_RESULT_ID", "MEASUREMENTID"],
    "PRESCRIBINGID": ["PRESCRIBINGID", "PRESCRIBING_ID", "DRUGEXPOSUREID"],
    "RAW_RX_MED_NAME": ["RAW_RX_MED_NAME", "RX_MED_NAME", "MED_NAME"],
    "RAW_RX_NDC": ["RAW_RX_NDC", "RX_NDC", "NDC"],
    "RXNORM_CUI": ["RXNORM_CUI", "RXNORM", "CUI"],
    "MEDADMINID": ["MEDADMINID", "MEDADMIN_ID"],
    "MEDADMIN_CODE": ["MEDADMIN_CODE", "MED_CODE", "RXNORM_CUI", "RXNORM"],
    "MEDADMIN_TYPE": ["MEDADMIN_TYPE", "ADMIN_TYPE", "MED_TYPE", "MEDADMIN_CODE_TYPE"],
    "MEDADMIN_START_DATE": ["MEDADMIN_START_DATE", "ADMIN_DATE", "START_DATE"],
    "MEDADMIN_START_TIME": ["MEDADMIN_START_TIME", "ADMIN_TIME", "START_TIME"],
    "MEDADMIN_STOP_DATE": ["MEDADMIN_STOP_DATE", "STOP_DATE"],
    "MEDADMIN_DOSE_ADMIN": ["MEDADMIN_DOSE_ADMIN", "DOSE_ADMIN"],
    "MEDADMIN_DOSE_ADMIN_UNIT": ["MEDADMIN_DOSE_ADMIN_UNIT", "RAW_MEDADMIN_DOSE_ADMIN_UNIT"],
    "MEDADMIN_ROUTE": ["MEDADMIN_ROUTE", "RAW_MEDADMIN_ROUTE"],
    "RAW_MEDADMIN_MED_NAME": ["RAW_MEDADMIN_MED_NAME", "MEDADMIN_MED_NAME", "RAW_RX_MED_NAME", "MED_NAME"],
    "DISPENSINGID": ["DISPENSINGID", "DISPENSING_ID"],
    "DISPENSING_TYPE": ["DISPENSING_TYPE", "DISP_TYPE", "DISPENSING_SRC", "NDC_TYPE", "DISP_CODE_TYPE"],
    "DISPENSING_DATE": ["DISPENSING_DATE", "DISPENSE_DATE"],
    "DISPENSING_SUP": ["DISPENSING_SUP", "DAYS_SUPPLY", "SUPPLY"],
    "DISPENSING_AMT": ["DISPENSING_AMT", "QUANTITY", "AMOUNT"],
    "RAW_LAB_NAME": ["RAW_LAB_NAME", "LAB_NAME"],
    "RAW_LAB_CODE": ["RAW_LAB_CODE", "LAB_CODE"],
    "LAB_LOINC": ["LAB_LOINC", "LOINC"],
    "FACILITYID": ["FACILITYID", "FACILITY_ID"],
    "FACILITY_TYPE": ["FACILITY_TYPE", "FACILITY_LOCATION"],
    "FACILITY_LOCATION": ["FACILITY_LOCATION", "FACILITY_LOCATION_ZIP"],
    "ADDRESSID": ["ADDRESSID", "ADDRESS_ID"],
    "ADDRESS_CITY": ["ADDRESS_CITY", "CITY"],
    "ADDRESS_STATE": ["ADDRESS_STATE", "STATE"],
    "ADDRESS_ZIP5": ["ADDRESS_ZIP5", "ZIP5", "ZIP"],
    "ADDRESS_ZIP9": ["ADDRESS_ZIP9", "ZIP9"],
    "ADDRESS_PREFERRED": ["ADDRESS_PREFERRED", "PREFERRED"],
    "ADDRESS_USE": ["ADDRESS_USE", "USE"],
    "ADDRESS_TYPE": ["ADDRESS_TYPE", "TYPE"],
    "ADDRESS_PERIOD_START": ["ADDRESS_PERIOD_START", "PERIOD_START"],
    "ADDRESS_PERIOD_END": ["ADDRESS_PERIOD_END", "PERIOD_END"],
}


def find_source_file(source_dir, table_name, source_format=None):
    """Locates ``<table_name>.csv`` or ``<table_name>.parquet`` (case-insensitive) in ``source_dir``.

    ``source_format`` ('csv' | 'parquet' | None) restricts the search; None prefers CSV, then Parquet."""
    formats = ("csv", "parquet") if source_format is None else (str(source_format).lower(),)
    for fmt in formats:
        pattern = re.compile(rf"^{re.escape(table_name)}\.{fmt}$", re.IGNORECASE)
        for name in sorted(os.listdir(source_dir)):
            if pattern.match(name):
                return os.path.join(source_dir, name)
    return None


def _source_relation(path):
    """SQL relation reading a source file with every column as VARCHAR (the ETL casts explicitly)."""
    if str(path).lower().endswith(".parquet"):
        return f"(SELECT COLUMNS(*)::VARCHAR FROM read_parquet({sql_path_literal(path)}))"
    return f"read_csv_auto({sql_path_literal(path)}, union_by_name = true, all_varchar = true)"


# Active only inside etl_pcornet(mode="append"): {"since": "YYYY-MM-DD"}. Event views keep rows dated on/after ``since``.
_APPEND: dict = {}
_SINCE_COLS = {
    "_temp_encounter": ["ADMIT_DATE"], "_temp_diagnosis": ["DX_DATE", "ADMIT_DATE"], "_temp_procedures": ["PX_DATE", "ADMIT_DATE"],
    "_temp_lab_result": ["RESULT_DATE", "SPECIMEN_DATE", "LAB_ORDER_DATE"], "_temp_vital": ["MEASURE_DATE"],
    "_temp_prescribing": ["RX_START_DATE", "RX_ORDER_DATE"], "_temp_med_admin": ["MEDADMIN_START_DATE"],
    "_temp_dispensing": ["DISPENSE_DATE", "DISPENSING_DATE"], "_temp_death": ["DEATH_DATE"],
}
# Dimension/anchor views: keep only source rows whose key is not already in the CDM (new patients, providers, encounters).
_APPEND_ANTIJOIN = {
    "_temp_demographic": ("PATID", "person", "person_source_value"),
    "_temp_provider": ("PROVIDERID", "provider", "provider_source_value"),
    "_temp_encounter": ("ENCOUNTERID", "visit_occurrence", "visit_source_value"),
}


def _site_suffix_sql(site_id) -> str:
    """The ``'-<site_id>'`` text appended to PATID when ``disambiguate_patids`` is on, checked first.

    ``site_id`` is the numeric site identifier (``care_site_id`` of the site's root record), so it must be a whole number;
    anything else (a quote, a space, a name) is refused here instead of reaching the SQL text."""
    text = str(site_id).strip() if site_id is not None else ""
    if isinstance(site_id, bool) or not re.fullmatch(r"-?\d{1,18}", text):
        raise ValueError(f"site_id must be a whole number (the site's numeric identifier), got {site_id!r}.")
    return "-" + text


def _patid_with_site(site_id, disambiguate_patids) -> str:
    return f"src.PATID || '{_site_suffix_sql(site_id)}'" if (disambiguate_patids and site_id is not None) else "src.PATID"


def _append_filter(view_name, expected_columns, disambiguate_suffix=None):
    conds = []
    if "since" in _APPEND and view_name in _SINCE_COLS:
        cols = [c for c in _SINCE_COLS[view_name] if c in expected_columns]
        if cols:
            conds.append("COALESCE(" + ", ".join(f"parse_omop_date({c})" for c in cols)
                         + f") >= DATE '{_APPEND['since']}'")
    if _APPEND and view_name in _APPEND_ANTIJOIN:
        key, table, col = _APPEND_ANTIJOIN[view_name]
        if key in expected_columns:
            keyexpr = key
            if view_name == "_temp_demographic" and _APPEND.get("patid_suffix"):
                keyexpr = f"{key} || '{_APPEND['patid_suffix']}'"
            conds.append(f"NOT EXISTS (SELECT 1 FROM {table} t WHERE t.{col} = {keyexpr})")
    return (" WHERE " + " AND ".join(conds)) if conds else ""


def prepare_source_view(con, view_name, csv_path, expected_columns, aliases=None):
    """Creates a temporary view over a source CSV with case-insensitive column discovery,
    alias resolution (e.g. ssid -> PATID), and NULL projections for missing columns."""
    if aliases is None:
        aliases = DEFAULT_ALIASES

    cols_info = con.execute(
        f"DESCRIBE SELECT * FROM {_source_relation(csv_path)} LIMIT 0"
    ).fetchall()
    actual_cols = {col[0].upper(): col[0] for col in cols_info}

    exprs = []
    aliased, padded = [], []
    for tgt in expected_columns:
        tgt_upper = tgt.upper()
        candidates = aliases.get(tgt_upper, [tgt_upper])
        if tgt_upper not in candidates:
            candidates = [tgt_upper] + candidates

        found = None
        for cand in candidates:
            if cand.upper() in actual_cols:
                found = actual_cols[cand.upper()]
                break

        if found is not None:
            exprs.append(f'"{found}" AS {tgt}')
            if found.upper() != tgt_upper:
                aliased.append(f"{found} -> {tgt}")
        else:
            exprs.append(f"NULL AS {tgt}")
            padded.append(tgt)

    label = os.path.basename(str(csv_path))
    if aliased:
        log.info(f"  [{label}] aliased columns: {', '.join(aliased)}")
    if padded:
        log.info(f"  [{label}] null-padded missing columns: {', '.join(padded)}")

    if _APPEND:
        sql = (f"CREATE OR REPLACE TEMPORARY VIEW {view_name} AS SELECT * FROM (SELECT {', '.join(exprs)} "
               f"FROM {_source_relation(csv_path)}) s{_append_filter(view_name, expected_columns)};")
    else:
        sql = f"CREATE OR REPLACE TEMPORARY VIEW {view_name} AS SELECT {', '.join(exprs)} FROM {_source_relation(csv_path)};"
    con.execute(sql)


def build_safe_source_view(con, table_name, csv_path, expected_columns, aliases=None):
    """Create view ``src_<table_name>`` over a source CSV, aliasing header variants (e.g. ``ssid`` -> PATID)
    and padding absent expected columns with NULL. Aliased / padded columns are printed."""
    view_name = f"src_{table_name}"
    prepare_source_view(con, view_name, csv_path, expected_columns, aliases)
    return view_name


_MAPS_TO_SQL = None


def maps_to_sql() -> str:
    """The shared 'Maps to' query (inst/sql/maps_to.sql), as a parenthesised subquery."""
    global _MAPS_TO_SQL
    if _MAPS_TO_SQL is None:
        with open(_resource_path("sql", "maps_to.sql"), encoding="utf-8") as fh:
            body = "\n".join(l for l in fh.read().splitlines() if not l.lstrip().startswith("--"))
        _MAPS_TO_SQL = f"(\n{body.strip()}\n)"
    return _MAPS_TO_SQL


def run_insert(con, label, sql):
    if "@MAPS_TO@" in sql:
        sql = sql.replace("@MAPS_TO@", maps_to_sql())
    log.info(f"Loading {label} ...")
    n = con.execute(sql).rowcount
    log.info(f"  -> {n} rows inserted")
    return n


def _audit_source_dates(con, source_name: str, cdm_table: str, view_name: str, id_col: str, primary_expr: str,
                        fallbacks=(), *, join_visit: bool = False, vo_sdt: str = "CAST(NULL AS DATE)") -> dict:
    """Counts deduplicated source rows dated via fallback columns vs dropped for having no parseable date (0.36.0)."""
    dedup = (f"(SELECT d.* FROM {view_name} d WHERE {id_col} IS NOT NULL "
             f"QUALIFY ROW_NUMBER() OVER (PARTITION BY {id_col} ORDER BY CAST(d AS VARCHAR)) = 1) src")
    if join_visit and vo_sdt != "CAST(NULL AS DATE)":
        rel = (f"{dedup} LEFT JOIN (SELECT visit_source_value, MIN(visit_start_date) AS visit_start_date "
               f"FROM visit_occurrence GROUP BY 1) vo ON vo.visit_source_value = src.ENCOUNTERID")
    else:
        rel = dedup

    prior_nulls = [f"({primary_expr}) IS NULL"]
    select_parts = []
    fb_names = []
    all_exprs = [primary_expr]
    for idx, (fb_label, fb_expr) in enumerate(fallbacks):
        cond = " AND ".join([*prior_nulls, f"({fb_expr}) IS NOT NULL"])
        select_parts.append(f"COUNT(*) FILTER (WHERE {cond}) AS fb_{idx}")
        prior_nulls.append(f"({fb_expr}) IS NULL")
        fb_names.append(fb_label)
        all_exprs.append(fb_expr)

    undated_cond = f"COALESCE({', '.join(all_exprs)}) IS NULL" if len(all_exprs) > 1 else f"({primary_expr}) IS NULL"
    select_parts.append(f"COUNT(*) FILTER (WHERE {undated_cond}) AS n_drop")
    row = fetchone(con.execute(f"SELECT {', '.join(select_parts)} FROM {rel}"))
    fb_map = {fb_names[i]: int(row[i]) for i in range(len(fb_names))}
    n_fb = sum(fb_map.values())
    n_drop = int(row[-1])
    if n_fb or n_drop:
        fb_detail = ", ".join(f"{k}={v}" for k, v in fb_map.items() if v)
        fb_str = f"{n_fb} dated by fallback ({fb_detail})" if fb_detail else f"{n_fb} dated by fallback"
        log.info(f"  -> [{source_name}] date audit: {fb_str}, {n_drop} dropped (no date)")
    return {
        "source": source_name,
        "cdm_table": cdm_table,
        "dated_by_fallback": n_fb,
        "fallback_by_column": fb_map,
        "dropped_undated": n_drop,
    }


def _audit_missing_discharge(con, patid_expr="src.PATID") -> dict:
    """Encounters loaded with no parseable DISCHARGE_DATE. ``visit_end_date`` is required, so it is set to the admit date
    and the stay reads as 0 days long; counted here (inpatient = IP/EI) and printed, so it is never silent. A cohort with
    ``min_los_days >= 1`` (the readmission default) leaves these stays out.

    The rows counted are the rows the loader keeps (a parseable ADMIT_DATE, one row per ENCOUNTERID chosen as the loader
    chooses it) whose patient is in ``person``: encounters of patients missing from DEMOGRAPHIC are dropped after the load
    and are not counted. A missing and an unparseable DISCHARGE_DATE count alike."""
    row = fetchone(con.execute(f"""
        WITH kept AS (
            SELECT src.ENC_TYPE, src.DISCHARGE_DATE, {patid_expr} AS patid_key FROM _temp_encounter src
            WHERE src.ENCOUNTERID IS NOT NULL AND parse_omop_date(src.ADMIT_DATE) IS NOT NULL
            QUALIFY ROW_NUMBER() OVER (PARTITION BY src.ENCOUNTERID ORDER BY CAST(src AS VARCHAR)) = 1
        )
        SELECT COUNT(*) FILTER (WHERE UPPER(TRIM(k.ENC_TYPE)) IN ('IP', 'EI')),
               COUNT(*) FILTER (WHERE UPPER(TRIM(k.ENC_TYPE)) NOT IN ('IP', 'EI') OR k.ENC_TYPE IS NULL)
        FROM kept k
        WHERE parse_omop_date(k.DISCHARGE_DATE) IS NULL
          AND EXISTS (SELECT 1 FROM person p WHERE p.person_source_value = k.patid_key)"""))
    out = {"inpatient": int(row[0] or 0), "other": int(row[1] or 0)}
    if out["inpatient"]:
        log.info(f"  -> [ENCOUNTER] {out['inpatient']} inpatient (IP/EI) stay(s) have no discharge date: visit_end_date = admit "
              "date (a 0-day stay); a cohort with min_los_days >= 1 leaves them out")
    return out


def _read_cdm_sql(name):
    path = _resource_path("extdata", "5.4", "duckdb", f"OMOPCDM_duckdb_5.4_{name}.sql")
    with open(path, encoding="utf-8") as f:
        return path, f.read().replace("@cdmDatabaseSchema.", "").replace(" NUMERIC ", " DOUBLE ")


def build_schema(con, keys=False):
    """Create the OMOP CDM v5.4 tables from the bundled DDL.

    Re-running on a database that already has the schema is a no-op (a partly built schema raises, naming the tables
    found). The DDL runs in one transaction. ``keys=True`` also applies the primary keys and indices; it is opt-in
    because a primary key makes the bulk loads reject duplicate ids instead of storing them, and DuckDB cannot apply
    the CDM's foreign-key constraints at all.
    """
    ddl_path, ddl = _read_cdm_sql("ddl")
    wanted = {m.lower() for m in re.findall(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(\w+)", ddl, re.IGNORECASE)}
    have = {r[0].lower() for r in con.execute("SELECT table_name FROM information_schema.tables").fetchall()}
    present = wanted & have
    if present and present == wanted:
        log.info("Schema already present - nothing to build")
    elif present:
        raise RuntimeError(f"Database already has part of the CDM schema ({sorted(present)}); refusing to build over it.")
    else:
        with _atomic(con):
            con.execute(ddl)
        log.info("Schema built from %s", ddl_path)
    if keys:
        _, pks = _read_cdm_sql("primary_keys")
        _, idx = _read_cdm_sql("indices")
        existing = {r[0].lower() for r in con.execute("SELECT constraint_name FROM duckdb_constraints() WHERE constraint_type = 'PRIMARY KEY'").fetchall()}
        if not existing:
            with _atomic(con):
                con.execute(pks)
        have_idx = {r[0].lower() for r in con.execute("SELECT index_name FROM duckdb_indexes()").fetchall()}
        if not have_idx:
            with _atomic(con):
                con.execute(idx)


MACRO_FILES = ["mapping_macros.sql", "cohort_readmission.sql", "table1_aggregations.sql", "cohort_mortality.sql"]
_CREATE_MACRO_RE = re.compile(r"\bCREATE\s+OR\s+REPLACE\s+MACRO\b", re.IGNORECASE)


def _connection_is_read_only(con):
    """True when the connection's current database is attached read-only."""
    row = fetchone(con.execute(
        "SELECT readonly FROM duckdb_databases() WHERE database_name = current_database()"
    ))
    return bool(row[0]) if row else False


def _split_sql_statements(sql):
    """Split a macro file into statements. Sufficient for ``inst/sql``: no string literal in those
    files contains ``--`` or ``;`` (tests/test_omop_connect.py checks the split against the file)."""
    return [stmt.strip() for stmt in re.sub(r"--[^\r\n]*", "", sql).split(";") if stmt.strip()]


def load_macros(con, temporary=None, skip_unresolved=False):
    """Load the shared SQL macro files (``inst/sql``) into a connection.

    DuckDB validates the body of some macros when it *creates* them, so a macro such as
    ``map_to_standard_concept_id()`` cannot be created while a vocabulary table (or a column it
    reads) is not visible on the connection. Others, like ``descendants_of()``, are created
    regardless and look their table up when they are used.

    Parameters
    ----------
    con : duckdb.DuckDBPyConnection
    temporary : bool, optional
        ``True`` creates every macro as a ``TEMP`` macro (session-scoped, nothing is written to the
        database file, works on read-only databases); ``False`` creates persistent macros stored in
        the database. The default ``None`` picks ``True`` only when the connection's current database
        is read-only, so ETL runs on a writable database persist macros exactly as before.
    skip_unresolved : bool, default False
        If False, a macro that cannot be created because a table or column it reads is missing
        raises, as always. If True, such macros are skipped (all others are still created) and
        reported in the return value. Only DuckDB's catalog and binder errors are skipped; any other
        error still raises.

    Returns
    -------
    list of str
        Names of the macros skipped because a table or column they read is not available (always
        empty unless ``skip_unresolved``); the caller decides how to report them.
    """
    if temporary is None:
        temporary = _connection_is_read_only(con)
    skipped = []
    for macro_file in MACRO_FILES:
        macros_path = _resource_path("sql", macro_file)
        if not os.path.exists(macros_path):
            warnings.warn(
                f"SQL macro file '{macro_file}' was not found; the macros it defines are not available.",
                RuntimeWarning,
                stacklevel=2,
            )
            continue
        with open(macros_path, encoding="utf-8") as f:
            sql = f.read()
        if temporary:
            sql = _CREATE_MACRO_RE.sub("CREATE OR REPLACE TEMP MACRO", sql)
        if not skip_unresolved:
            con.execute(sql)
            continue
        for stmt in _split_sql_statements(sql):
            try:
                con.execute(stmt)
            except (duckdb.CatalogException, duckdb.BinderException):
                _m = re.search(r"\bMACRO\s+(\w+)", stmt)
                if _m is not None:
                    skipped.append(_m.group(1))
    return skipped


def attach_central_vocabulary(con, vocab_db_path, temporary=True):
    """Attach an external DuckDB database containing Athena vocabulary tables and
    create zero-copy views, avoiding copying 10-15 GB of vocabulary data into the local database."""
    if not os.path.exists(vocab_db_path):
        raise FileNotFoundError(f"Central vocabulary database not found: {vocab_db_path}")

    con.execute(f"ATTACH {sql_path_literal(vocab_db_path)} AS central_vocab (READ_ONLY);")
    vocab_tables = [
        "concept", "concept_relationship", "concept_ancestor", "concept_synonym",
        "vocabulary", "relationship", "concept_class", "domain", "drug_strength"
    ]
    for tbl in vocab_tables:
        has_tbl = fetchone(con.execute(
            f"SELECT 1 FROM information_schema.tables WHERE table_catalog = 'central_vocab' AND table_name = '{tbl}'"
        ))
        if has_tbl:
            if temporary:
                con.execute(f"CREATE OR REPLACE TEMPORARY VIEW {tbl} AS SELECT * FROM central_vocab.{tbl};")
            else:
                con.execute(f"DROP TABLE IF EXISTS {tbl} CASCADE;")
                con.execute(f"CREATE OR REPLACE VIEW {tbl} AS SELECT * FROM central_vocab.{tbl};")
    log.info(f"Attached central vocabulary from {vocab_db_path} with zero-copy views.")


VOCABULARY_TABLES = ("concept", "vocabulary", "domain", "concept_class", "relationship", "concept_relationship",
                     "concept_ancestor", "concept_synonym", "drug_strength")


def materialize_vocabulary(con, tables=VOCABULARY_TABLES, catalog="central_vocab"):
    """Copies vocabulary tables that are views over an attached ``central_vocab`` into real tables (FR-C9).

    HADES (DatabaseConnector) opens the file alone and cannot ATTACH, so views into ``central_vocab`` fail with
    "schema central_vocab does not exist". Returns ``{table: row_count}`` for the tables copied.
    """
    done = {}
    for tbl in tables:
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", tbl):
            raise ValueError(f"Invalid table name {tbl!r}.")
        kind = fetchone(con.execute(
            "SELECT table_type FROM information_schema.tables WHERE table_name = ? "
            "AND table_catalog IN (current_database(), 'temp') AND table_type = 'VIEW'", [tbl]))
        if kind is None:
            continue
        con.execute(f"CREATE OR REPLACE TABLE {tbl}__mat AS SELECT * FROM {tbl};")
        con.execute(f"DROP VIEW IF EXISTS {tbl};")
        con.execute(f"ALTER TABLE {tbl}__mat RENAME TO {tbl};")
        done[tbl] = int(fetchone(con.execute(f"SELECT COUNT(*) FROM {tbl}"))[0])
    return done


def attach_read_only(con, cdm_db, vocab_db=None, cdm_alias="cdm", vocab_alias="central_vocab"):
    """ATTACHes a CDM file, and optionally a vocabulary file, READ_ONLY on ``con`` (FR-D4).

    Site files often expose ``concept`` and the other vocabulary tables as views into a catalog named
    ``central_vocab``; those views only resolve when the vocabulary file is attached under exactly that name
    (``vocab_alias``). Run this on every connection that reads the CDM. Nothing is written to either file.
    Returns ``{"cdm": cdm_alias, "vocab": vocab_alias or None}``.
    """
    for alias in (cdm_alias, vocab_alias):
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", alias):
            raise ValueError(f"Invalid catalog alias {alias!r}.")
    for label, path in (("CDM", cdm_db), ("vocabulary", vocab_db)):
        if path is not None and not os.path.exists(path):
            raise FileNotFoundError(f"{label} database not found: {path}")
        if path is not None and os.path.exists(f"{path}.wal"):
            warnings.warn(f"{path}.wal exists: ATTACH ... (READ_ONLY) will fail with 'WAL replay is required'. "
                          "Run checkpoint_database() on the file first.", stacklevel=2)
    con.execute(f"ATTACH {sql_path_literal(cdm_db)} AS {cdm_alias} (READ_ONLY);")
    if vocab_db is not None:
        con.execute(f"ATTACH {sql_path_literal(vocab_db)} AS {vocab_alias} (READ_ONLY);")
    return {"cdm": cdm_alias, "vocab": vocab_alias if vocab_db is not None else None}


def checkpoint_database(db_path):
    """Folds a DuckDB file's write-ahead log into the file so it can be distributed and attached ``READ_ONLY``.

    DuckDB refuses ``ATTACH ... (READ_ONLY)`` while ``<file>.wal`` exists ("WAL replay is required"). Run this on every
    consortium database before copying it. Needs exclusive access: no other process may have the file open. Raises
    ``RuntimeError`` if a ``.wal`` file is still present afterwards. Returns the path.
    """
    if not os.path.exists(db_path):
        raise FileNotFoundError(f"Database not found: {db_path}")
    con = duckdb.connect(str(db_path))
    try:
        con.execute("CHECKPOINT;")
    finally:
        con.close()
    if os.path.exists(f"{db_path}.wal"):
        raise RuntimeError(f"{db_path}.wal still exists after CHECKPOINT; close every other connection and retry.")
    return db_path


def load_care_site(con, source_dir, site_id=None, site_anon=None, site_name=None):
    """Loads care_site records from facility.csv if present and/or seeds root institutional care_site."""
    path = find_source_file(source_dir, "facility")
    loaded_facility = False

    if path:
        prepare_source_view(
            con,
            "_temp_facility",
            path,
            ["FACILITYID", "FACILITY_TYPE", "FACILITY_LOCATION"],
        )
        run_insert(con, "CARE_SITE (from FACILITY)", """
            INSERT INTO care_site (
                care_site_id,
                care_site_name,
                place_of_service_concept_id,
                location_id,
                care_site_source_value,
                place_of_service_source_value
            )
            SELECT
                pcornet_id(src.FACILITYID) AS care_site_id,
                COALESCE(src.FACILITY_TYPE, 'Facility ' || src.FACILITYID) AS care_site_name,
                0 AS place_of_service_concept_id,
                NULL AS location_id,
                src.FACILITYID AS care_site_source_value,
                src.FACILITY_TYPE AS place_of_service_source_value
            FROM _temp_facility src
            WHERE src.FACILITYID IS NOT NULL
            QUALIFY ROW_NUMBER() OVER (PARTITION BY src.FACILITYID ORDER BY CAST(src AS VARCHAR)) = 1;
        """)
        con.execute("DROP VIEW IF EXISTS _temp_facility;")
        loaded_facility = True

    if site_id is not None:
        root_name = site_anon if site_anon is not None else f"Site {site_id}"
        root_source = site_name if site_name is not None else root_name
        root_name_esc = str(root_name).replace("'", "''")
        root_source_esc = str(root_source).replace("'", "''")

        run_insert(con, "CARE_SITE (root institutional record)", f"""
            INSERT INTO care_site (
                care_site_id,
                care_site_name,
                place_of_service_concept_id,
                location_id,
                care_site_source_value,
                place_of_service_source_value
            )
            SELECT
                {int(site_id)} AS care_site_id,
                '{root_name_esc}' AS care_site_name,
                0 AS place_of_service_concept_id,
                NULL AS location_id,
                '{root_source_esc}' AS care_site_source_value,
                NULL AS place_of_service_source_value
            WHERE NOT EXISTS (
                SELECT 1 FROM care_site WHERE care_site_id = {int(site_id)}
            );
        """)
    elif not loaded_facility:
        log.info("Skipping CARE_SITE - no facility.csv found and no site_id provided")


def load_provider(con, source_dir):
    path = find_source_file(source_dir, "provider")
    if path is None:
        log.info("Skipping PROVIDER - no provider.csv found")
        return

    prepare_source_view(
        con,
        "_temp_provider",
        path,
        ["PROVIDERID", "PROVIDER_NPI", "PROVIDER_SPECIALTY_PRIMARY", "PROVIDER_SEX", "RAW_PROVIDER_SPECIALTY_PRIMARY"],
    )

    run_insert(con, "PROVIDER", """
        INSERT INTO provider
        SELECT
            ROW_NUMBER() OVER (ORDER BY src.PROVIDERID) + (SELECT COALESCE(MAX(provider_id), 0) FROM provider) AS provider_id,
            NULL AS provider_name,
            src.PROVIDER_NPI AS npi,
            NULL AS dea,
            COALESCE(
                stcm.target_concept_id,
                cr.concept_id_2,
                CASE WHEN c.standard_concept = 'S' THEN c.concept_id ELSE 0 END,
                0
            ) AS specialty_concept_id,
            NULL AS care_site_id,
            NULL AS year_of_birth,
            CASE UPPER(src.PROVIDER_SEX) WHEN 'M' THEN 8507 WHEN 'F' THEN 8532 ELSE 0 END AS gender_concept_id,
            src.PROVIDERID AS provider_source_value,
            src.RAW_PROVIDER_SPECIALTY_PRIMARY AS specialty_source_value,
            COALESCE(c.concept_id, 0) AS specialty_source_concept_id,
            src.PROVIDER_SEX AS gender_source_value,
            0 AS gender_source_concept_id
        FROM _temp_provider src
        LEFT JOIN concept c
          ON c.vocabulary_id = 'NUCC'
         AND c.concept_code = src.PROVIDER_SPECIALTY_PRIMARY
        LEFT JOIN @MAPS_TO@ cr
          ON cr.concept_id_1 = c.concept_id
        LEFT JOIN (
            SELECT source_code, MIN(target_concept_id) AS target_concept_id
            FROM source_to_concept_map
            WHERE source_vocabulary_id = 'NUCC'
              AND (invalid_reason IS NULL OR invalid_reason = '')
              AND (valid_end_date IS NULL OR valid_end_date >= CURRENT_DATE)
            GROUP BY source_code
        ) stcm
          ON stcm.source_code = src.PROVIDER_SPECIALTY_PRIMARY
        WHERE src.PROVIDERID IS NOT NULL
        QUALIFY ROW_NUMBER() OVER (PARTITION BY src.PROVIDERID ORDER BY CAST(src AS VARCHAR)) = 1;
    """)
    con.execute("DROP VIEW IF EXISTS _temp_provider;")


def _audit_person(con):
    """Counts the DEMOGRAPHIC patients that cannot be loaded, or load with a value worth a look, and warns about them."""
    undated, future, sex, race, hispanic = (int(n) for n in fetchone(con.execute("""
        SELECT count(*) FILTER (WHERE bd IS NULL),
               count(*) FILTER (WHERE bd > CURRENT_DATE),
               count(*) FILTER (WHERE bad_sex), count(*) FILTER (WHERE bad_race), count(*) FILTER (WHERE bad_hisp)
        FROM (SELECT min(parse_omop_date(BIRTH_DATE)) AS bd,
                     bool_or(upper(trim(SEX)) NOT IN ('M', 'F', 'A', 'OT', 'UN', 'NI', '')) AS bad_sex,
                     bool_or(CASE WHEN trim(RACE) = '' THEN '' ELSE lpad(upper(trim(RACE)), 2, '0') END NOT IN ('01', '02', '03', '04', '05', '06', '07', 'OT', 'UN', 'NI', '')) AS bad_race,
                     bool_or(upper(trim(HISPANIC)) NOT IN ('Y', 'N', 'R', 'OT', 'UN', 'NI', '')) AS bad_hisp
              FROM _temp_demographic WHERE PATID IS NOT NULL GROUP BY PATID)
    """)))
    notes = []
    if undated:
        notes.append(f"{undated} patient(s) without a usable BIRTH_DATE not loaded (person.year_of_birth is required)")
    if future:
        notes.append(f"{future} patient(s) with a BIRTH_DATE in the future")
    codes = ", ".join(f"{name}={n}" for name, n in (("SEX", sex), ("RACE", race), ("HISPANIC", hispanic)) if n)
    if codes:
        notes.append(f"patients with a code outside the PCORnet value set, loaded as concept 0: {codes}")
    for note in notes:
        log.info(f"  -> [DEMOGRAPHIC] audit: {note}")
    if notes:
        warnings.warn("DEMOGRAPHIC: " + "; ".join(notes), stacklevel=3)


def load_person(con, source_dir, site_id=None, disambiguate_patids=False):
    """Loads DEMOGRAPHIC into ``person``. A patient without a usable birth date is skipped and counted, like an undated event."""
    path = find_source_file(source_dir, "demographic")
    if path is None:
        log.info("Skipping PERSON - no demographic.csv found")
        return

    prepare_source_view(
        con,
        "_temp_demographic",
        path,
        ["PATID", "SEX", "BIRTH_DATE", "RACE", "HISPANIC", "PROVIDERID"],
    )

    if disambiguate_patids:
        if site_id is None:
            raise ValueError("disambiguate_patids requires site_id to be specified.")
        person_src_expr = _patid_with_site(site_id, True)
        person_id_expr = f"pcornet_id({person_src_expr})"
    else:
        person_id_expr = "ROW_NUMBER() OVER (ORDER BY src.PATID) + (SELECT COALESCE(MAX(person_id), 0) FROM person)"
        person_src_expr = "src.PATID"

    care_site_id_expr = str(int(site_id)) if site_id is not None else "NULL"

    run_insert(con, "PERSON (from DEMOGRAPHIC)", f"""
        INSERT INTO person
        SELECT
            {person_id_expr} AS person_id,
            CASE UPPER(TRIM(src.SEX))
                WHEN 'M' THEN 8507  -- Male
                WHEN 'F' THEN 8532  -- Female
                -- A (ambiguous), OT, UN, NI and anything else: 0. OMOP convention (THEMIS): an unknown or other sex is concept 0 with the
                -- source value kept; 8551 UNKNOWN and 8521 OTHER are not standard concepts (null-code audit, 2026-12-14)
                ELSE 0
            END AS gender_concept_id,
            YEAR(parse_omop_date(src.BIRTH_DATE)) AS year_of_birth,
            MONTH(parse_omop_date(src.BIRTH_DATE)) AS month_of_birth,
            DAY(parse_omop_date(src.BIRTH_DATE)) AS day_of_birth,
            parse_omop_datetime(src.BIRTH_DATE, NULL) AS birth_datetime,
            CASE LPAD(TRIM(src.RACE), 2, '0') -- '5' as well as '05' (a code read as a number loses its zero)
                WHEN '05' THEN 8527 -- White
                WHEN '03' THEN 8516 -- Black or African American
                WHEN '02' THEN 8515 -- Asian
                WHEN '01' THEN 8657 -- American Indian or Alaska Native
                WHEN '04' THEN 8557 -- Native Hawaiian or Other Pacific Islander
                ELSE 0
            END AS race_concept_id,
            CASE UPPER(TRIM(src.HISPANIC)) WHEN 'Y' THEN 38003563 WHEN 'N' THEN 38003564 ELSE 0 END AS ethnicity_concept_id,
            NULL AS location_id,
            COALESCE(pr.provider_id, pcornet_id(src.PROVIDERID)) AS provider_id,
            {care_site_id_expr} AS care_site_id,
            {person_src_expr} AS person_source_value,
            src.SEX AS gender_source_value,
            0 AS gender_source_concept_id,
            src.RACE AS race_source_value,
            0 AS race_source_concept_id,
            src.HISPANIC AS ethnicity_source_value,
            0 AS ethnicity_source_concept_id
        FROM _temp_demographic src
        LEFT JOIN provider pr
          ON pr.provider_source_value = src.PROVIDERID
        WHERE src.PATID IS NOT NULL AND parse_omop_date(src.BIRTH_DATE) IS NOT NULL
        QUALIFY ROW_NUMBER() OVER (PARTITION BY src.PATID ORDER BY parse_omop_date(src.BIRTH_DATE)) = 1;
    """)
    _audit_person(con)
    con.execute("DROP VIEW IF EXISTS _temp_demographic;")


def _repair_address_csv(path):
    """Return ``path``, or a repaired temp copy when rows have more fields than the header.

    PCORnet address extracts often leave a comma in ``ADDRESS_CITY`` unquoted ("St. Louis, MO"), which shifts every later
    column (state, ZIP, dates) with no error from the CSV reader. Surplus fields are folded back into the city column.
    """
    import csv
    import tempfile

    if str(path).lower().endswith((".parquet", ".pq")):
        return path                                    # columnar sources have no delimiters to misread
    try:
        with open(path, newline="", encoding="utf-8-sig", errors="replace") as fh:
            rows = list(csv.reader(fh))
    except csv.Error:
        return path                                    # not a delimited text file; let the normal reader decide
    if not rows:
        return path
    header = rows[0]
    city = next((i for i, h in enumerate(header) if h.strip().upper() == "ADDRESS_CITY"), None)
    bad = [r for r in rows[1:] if len(r) > len(header)]
    if city is None or not bad:
        return path
    for r in bad:
        extra = len(r) - len(header)
        r[city:city + extra + 1] = [",".join(r[city:city + extra + 1])]
    out = tempfile.NamedTemporaryFile("w", suffix="_address_history.csv", delete=False, newline="", encoding="utf-8")
    with out:
        csv.writer(out).writerows(rows)
    log.info(f"  [{os.path.basename(str(path))}] repaired {len(bad)} row(s) with unquoted commas in ADDRESS_CITY")
    return out.name


def load_location(con, source_dir, site_id=None, disambiguate_patids=False):
    """Maps PCORnet lds_address_history.csv into OMOP location and updates person.location_id."""
    path = find_source_file(source_dir, "lds_address_history")
    if path is None:
        path = find_source_file(source_dir, "address_history")
    if path is None:
        log.info("Skipping LOCATION - no lds_address_history.csv found (optional table)")
        return
    path = _repair_address_csv(path)

    prepare_source_view(
        con,
        "_temp_address_history",
        path,
        [
            "ADDRESSID", "PATID", "ADDRESS_USE", "ADDRESS_TYPE", "ADDRESS_PREFERRED",
            "ADDRESS_CITY", "ADDRESS_STATE", "ADDRESS_ZIP5", "ADDRESS_ZIP9",
            "ADDRESS_PERIOD_START", "ADDRESS_PERIOD_END"
        ],
    )

    patid_expr = _patid_with_site(site_id, disambiguate_patids)

    run_insert(con, "LOCATION (from LDS_ADDRESS_HISTORY)", f"""
        INSERT INTO location (
            location_id,
            address_1,
            address_2,
            city,
            state,
            zip,
            county,
            location_source_value,
            country_concept_id,
            country_source_value,
            latitude,
            longitude
        )
        SELECT
            pcornet_id(COALESCE(UPPER(ADDRESS_STATE), '') || '_' || COALESCE(ADDRESS_ZIP5, '') || '_' || COALESCE(UPPER(ADDRESS_CITY), '')) AS location_id,
            NULL AS address_1,
            NULL AS address_2,
            ADDRESS_CITY AS city,
            UPPER(ADDRESS_STATE) AS state,
            {ZIP5_SQL.replace('src.', '')} AS zip,  -- 5 digits, leading zeros restored (0.34.2; was the raw ZIP9 or ZIP5)
            NULL AS county,
            COALESCE(ADDRESS_ZIP5, '') || ', ' || COALESCE(ADDRESS_STATE, '') AS location_source_value,
            4330426 AS country_concept_id,
            'US' AS country_source_value,
            NULL AS latitude,
            NULL AS longitude
        FROM _temp_address_history
        WHERE (ADDRESS_STATE IS NOT NULL OR ADDRESS_ZIP5 IS NOT NULL OR ADDRESS_CITY IS NOT NULL)
          AND pcornet_id(COALESCE(UPPER(ADDRESS_STATE), '') || '_' || COALESCE(ADDRESS_ZIP5, '') || '_' || COALESCE(UPPER(ADDRESS_CITY), '')) NOT IN (
              SELECT location_id FROM location
          )
        GROUP BY ADDRESS_CITY, ADDRESS_STATE, ADDRESS_ZIP5, ADDRESS_ZIP9;
    """)

    con.execute(f"""
        UPDATE person
        SET location_id = loc.location_id
        FROM (
            SELECT 
                {patid_expr} AS patid_key,
                pcornet_id(COALESCE(UPPER(src.ADDRESS_STATE), '') || '_' || COALESCE(src.ADDRESS_ZIP5, '') || '_' || COALESCE(UPPER(src.ADDRESS_CITY), '')) AS location_id
            FROM _temp_address_history src
            WHERE src.PATID IS NOT NULL
              AND (src.ADDRESS_STATE IS NOT NULL OR src.ADDRESS_ZIP5 IS NOT NULL OR src.ADDRESS_CITY IS NOT NULL)
            QUALIFY ROW_NUMBER() OVER (
                PARTITION BY src.PATID 
                ORDER BY 
                    CASE UPPER(COALESCE(src.ADDRESS_PREFERRED, 'N')) WHEN 'Y' THEN 1 ELSE 2 END,
                    src.ADDRESS_PERIOD_END DESC NULLS LAST,
                    src.ADDRESS_PERIOD_START DESC NULLS LAST,
                    src.ADDRESSID DESC
            ) = 1
        ) loc
        WHERE person.person_source_value = loc.patid_key;
    """)

    # person.location_id keeps one address per person; the dated history is what lets a model pick the address in effect
    # at an index admission (omop_etl.geography). Additive: not part of the CDM DDL, rebuilt per person on every call.
    con.execute("""
        CREATE TABLE IF NOT EXISTS person_address_history (
            person_id BIGINT, location_id BIGINT, zip5 VARCHAR, address_start DATE, address_end DATE, preferred VARCHAR
        );
    """)
    con.execute(f"""
        CREATE OR REPLACE TEMPORARY TABLE _new_address_history AS
        SELECT p.person_id,
               pcornet_id(COALESCE(UPPER(src.ADDRESS_STATE), '') || '_' || COALESCE(src.ADDRESS_ZIP5, '') || '_' || COALESCE(UPPER(src.ADDRESS_CITY), '')) AS location_id,
               {ZIP5_SQL} AS zip5,
               parse_omop_date(src.ADDRESS_PERIOD_START) AS address_start,
               parse_omop_date(src.ADDRESS_PERIOD_END) AS address_end,
               UPPER(src.ADDRESS_PREFERRED) AS preferred
        FROM _temp_address_history src
        JOIN person p ON p.person_source_value = {patid_expr}
        WHERE src.PATID IS NOT NULL
          AND (src.ADDRESS_STATE IS NOT NULL OR src.ADDRESS_ZIP5 IS NOT NULL OR src.ADDRESS_ZIP9 IS NOT NULL OR src.ADDRESS_CITY IS NOT NULL);
    """)
    con.execute("DELETE FROM person_address_history WHERE person_id IN (SELECT person_id FROM _new_address_history);")
    con.execute("""
        INSERT INTO person_address_history
        SELECT person_id, location_id, nullif(zip5, ''), address_start, address_end, preferred FROM _new_address_history;
    """)
    con.execute("DROP TABLE IF EXISTS _new_address_history;")
    con.execute("DROP VIEW IF EXISTS _temp_address_history;")


#: PCORnet ENCOUNTER.DISCHARGE_STATUS -> OMOP discharged_to_concept_id (0.34.1: shared by the converter and
#: :func:`backfill_discharge_status`). NI, UN, OT, blank and any other code map to 0; the source value is kept as written.
PCORNET_DISCHARGE_STATUS_CONCEPTS: tuple[tuple[tuple[str, ...], int], ...] = (
    (("E", "EX", "EXPIRED", "DIED", "DECEASED"), 4216643),  # Expired
    (("AM", "AMA"), 32216),  # Left against medical advice or discontinued care (UB04 Pt dis status 07)
    (("HS", "HOSPICE"), 8546),  # Hospice (PCORnet HS)
    (("SN", "SNF"), 8863),  # Skilled Nursing Facility
    (("NH",), 8676),  # Nursing Facility
    (("HH",), 32215),  # UB04 06: home care of organized home health service
    (("RH",), 32228),  # UB04 62: inpatient rehabilitation facility
    (("IP",), 8717),  # Other acute inpatient hospital (transfer)
    (("HO", "HOME", "ROUTINE"), 8536),  # Home / self care (PCORnet HO)
    (("A",), 4161979),  # Discharged alive (PCORnet A: disposition unspecified, not home)
)
#: DISCHARGE_STATUS values that carry no discharge status (the backfill replaces them; the features count them as missing).
UNINFORMATIVE_DISCHARGE_STATUS = ("", "NI", "UN", "UNKNOWN", "NULL")


def discharge_status_case(expr):
    """SQL CASE mapping a PCORnet DISCHARGE_STATUS expression to its discharged_to_concept_id (0 when unmapped)."""
    whens = " ".join("WHEN UPPER(TRIM({e})) IN ({v}) THEN {c}".format(e=expr, v=", ".join(f"'{x}'" for x in codes), c=cid)
                     for codes, cid in PCORNET_DISCHARGE_STATUS_CONCEPTS)
    return f"CASE {whens} ELSE 0 END"


def backfill_discharge_status(con, supplemental_csv=None, *, remap=True):
    """Repairs the discharge status of an existing CDM database (0.34.1; run C10 found a site whose ENCOUNTER extract is all NI
    while a separate discharge file holds the codes, and a builder that mapped only 'A' and 'E').

    ``supplemental_csv``: a PCORnet-style file with ENCOUNTERID and DISCHARGE_STATUS (other columns ignored). Its status replaces
    ``discharged_to_source_value`` of the visit whose ``visit_source_value`` is that ENCOUNTERID, where the supplemental status
    is informative and the visit's is not (NI, UN, blank or NULL); both ids are compared trimmed. An ENCOUNTERID listed more than
    once with different statuses is skipped.
    ``remap``: then sets ``discharged_to_concept_id`` of every visit from its source value with :func:`discharge_status_case`. A
    source value the mapping does not know (it gives 0) leaves a concept already set alone, so a valid concept is never zeroed.
    Returns ``{"visits": n, "source_filled": n, "concept_changed": n}``. The connection must be writable; work on a copy."""
    bad = ", ".join(f"'{x}'" for x in UNINFORMATIVE_DISCHARGE_STATUS)
    out = {"visits": int(fetchone(con.execute("SELECT count(*) FROM visit_occurrence"))[0]), "source_filled": 0, "concept_changed": 0}
    if supplemental_csv is not None:
        con.execute(f"""CREATE OR REPLACE TEMP TABLE _supp_dis AS
            SELECT TRIM(CAST(ENCOUNTERID AS VARCHAR)) AS eid, max(UPPER(TRIM(DISCHARGE_STATUS))) AS status
            FROM read_csv_auto({sql_path_literal(os.fspath(supplemental_csv))}, all_varchar = true, header = true)
            WHERE UPPER(TRIM(coalesce(DISCHARGE_STATUS, ''))) NOT IN ({bad})
            GROUP BY 1 HAVING count(DISTINCT UPPER(TRIM(DISCHARGE_STATUS))) = 1""")
        cond = (f"TRIM(v.visit_source_value) = s.eid AND UPPER(TRIM(coalesce(v.discharged_to_source_value, ''))) IN ({bad})")
        out["source_filled"] = int(fetchone(con.execute(f"SELECT count(*) FROM visit_occurrence v JOIN _supp_dis s ON {cond}"))[0])
        con.execute(f"UPDATE visit_occurrence v SET discharged_to_source_value = s.status FROM _supp_dis s WHERE {cond}")
        con.execute("DROP TABLE _supp_dis")
    if remap:
        new = discharge_status_case("discharged_to_source_value")
        # a source value the mapping does not know (NULL, NI, a local label) never replaces a concept that is already set
        where = f"coalesce(discharged_to_concept_id, -1) <> {new} AND ({new} <> 0 OR discharged_to_concept_id IS NULL)"
        out["concept_changed"] = int(fetchone(con.execute(f"SELECT count(*) FROM visit_occurrence WHERE {where}"))[0])
        con.execute(f"UPDATE visit_occurrence SET discharged_to_concept_id = {new} WHERE {where}")
    return out



def backfill_drug_concepts(con, *, dry_run: bool = False):
    """Maps unmapped drug rows (``drug_concept_id`` 0 or NULL) from their ``drug_source_value`` (0.34.1; run C10 found a site with
    a fifth of its drug rows unmapped, their source values plain ingredient names such as "insulin lispro", and another with raw NDC codes).

    In order: an NDC (11 digits once everything else is removed, or a hyphenated 10-digit form padded to 11) through the vocabulary's NDC 'Maps to';
    else an RxNorm code (an RXCUI of up to 8 digits; the C10 site-quality report listed many unmapped rows of this form): the RxNorm / RxNorm
    Extension concept of that code if it is standard, else its 'Maps to'; else the exact name
    (trimmed, any case) of a standard RxNorm / RxNorm Extension concept, an Ingredient preferred, then the single concept of that name.
    The medication features roll concepts up through concept_ancestor, so an ingredient is enough. Needs the vocabulary on the
    connection (attach the central vocabulary first); ``dry_run=True`` (0.36.0) writes nothing and runs on a read-only connection. Returns
    ``{"unmapped_before": n, "by_ndc": n, "by_rxnorm": n, "by_name": n, "non_standard_before": n, "by_maps_to": n,
    "by_ingredient": n, "non_standard_after": n}`` (row counts). Raises ``ValueError`` when ``concept_relationship`` has no 'Maps to' row (vocabulary not attached).

    First (0.34.2; the C15 close-out found 4 to 17% of drug rows per site on a non-standard or deprecated concept, which the
    medication classes cannot roll up through concept_ancestor): a row whose ``drug_concept_id`` is not a valid standard concept
    takes that concept's 'Maps to' target when there is exactly one valid standard target; failing that (deprecated RxNorm drugs,
    Brand Name concepts), its single standard RxNorm Ingredient (``by_ingredient``). The old concept is kept in
    ``drug_source_concept_id`` when that column is empty. Rows with no target or several are left as they are."""
    nonstd = """SELECT x.drug_concept_id AS src FROM drug_exposure x JOIN concept c ON c.concept_id = x.drug_concept_id
                WHERE coalesce(x.drug_concept_id, 0) <> 0 AND (c.standard_concept IS DISTINCT FROM 'S' OR c.invalid_reason IS NOT NULL)"""
    non_standard_before = int(fetchone(con.execute(f"SELECT count(*) FROM ({nonstd})"))[0])
    has_maps_to = fetchone(con.execute("SELECT 1 FROM concept_relationship WHERE relationship_id = 'Maps to' LIMIT 1"))
    if not has_maps_to:  # C16: the remap matched nothing at any site; an empty or site-local concept_relationship must not pass silently
        raise ValueError("backfill_drug_concepts: concept_relationship holds no 'Maps to' rows; attach the central vocabulary "
                         "(attach_central_vocabulary) so that concept and concept_relationship resolve to it.")
    con.execute(f"""CREATE OR REPLACE TEMP TABLE _dstd AS
        SELECT cr.concept_id_1 AS src, min(cr.concept_id_2) AS cid
        FROM (SELECT DISTINCT src FROM ({nonstd})) s
        JOIN concept_relationship cr ON cr.concept_id_1 = s.src AND cr.relationship_id = 'Maps to' AND cr.invalid_reason IS NULL
        JOIN concept t ON t.concept_id = cr.concept_id_2 AND t.standard_concept = 'S' AND t.invalid_reason IS NULL
        GROUP BY 1 HAVING count(DISTINCT cr.concept_id_2) = 1""")
    by_maps_to = int(fetchone(con.execute("SELECT count(*) FROM drug_exposure x JOIN _dstd m ON x.drug_concept_id = m.src"))[0])
    cols = {r[0] for r in con.execute("DESCRIBE drug_exposure").fetchall()}
    if not dry_run:
        if "drug_source_concept_id" in cols:
            con.execute("""UPDATE drug_exposure SET drug_source_concept_id = drug_concept_id FROM _dstd m
                           WHERE drug_exposure.drug_concept_id = m.src AND coalesce(drug_exposure.drug_source_concept_id, 0) = 0""")
        con.execute("UPDATE drug_exposure SET drug_concept_id = m.cid FROM _dstd m WHERE drug_exposure.drug_concept_id = m.src")
    # Then (C16 audit: the rows left were deprecated RxNorm drugs and valid Brand Name concepts, none with a 'Maps to'): the
    # single standard RxNorm ingredient of the concept.
    try:  # the unqualified name must resolve (a drug_strength in another attached catalog does not count)
        con.execute("SELECT 1 FROM drug_strength LIMIT 0")
        has_ds = True
    except duckdb.Error:
        has_ds = False
    ds_sql = "UNION SELECT r.src, ds.ingredient_concept_id FROM rel r JOIN drug_strength ds ON ds.drug_concept_id = r.cid" if has_ds else ""
    rem_nonstd = f"SELECT src FROM ({nonstd}) WHERE src NOT IN (SELECT src FROM _dstd)" if dry_run else nonstd
    con.execute(f"""CREATE OR REPLACE TEMP TABLE _ding AS
        WITH s AS (SELECT DISTINCT src FROM ({rem_nonstd})),
        rel AS (SELECT src, src AS cid FROM s
                UNION SELECT s.src, cr.concept_id_2 FROM s JOIN concept_relationship cr ON cr.concept_id_1 = s.src
                      AND cr.relationship_id IN ('Tradename of', 'Quantified form of', 'Consists of')),
        cand AS (SELECT r.src, cr.concept_id_2 AS ing FROM rel r JOIN concept_relationship cr ON cr.concept_id_1 = r.cid
                      AND cr.relationship_id IN ('RxNorm has ing', 'Has ingredient', 'Brand name of', 'Tradename of')
                 {ds_sql}
                 UNION SELECT s.src, t.concept_id FROM s JOIN concept c ON c.concept_id = s.src AND c.concept_class_id = 'Ingredient'
                       JOIN concept t ON lower(t.concept_name) = lower(c.concept_name) AND t.concept_id <> c.concept_id)
        SELECT cand.src, min(t.concept_id) AS cid FROM cand
        JOIN concept t ON t.concept_id = cand.ing AND t.concept_class_id = 'Ingredient' AND t.vocabulary_id IN ('RxNorm', 'RxNorm Extension')
         AND t.standard_concept = 'S' AND t.invalid_reason IS NULL
        GROUP BY 1 HAVING count(DISTINCT t.concept_id) = 1""")
    by_ingredient = int(fetchone(con.execute("SELECT count(*) FROM drug_exposure x JOIN _ding m ON x.drug_concept_id = m.src"))[0])
    if not dry_run:
        if "drug_source_concept_id" in cols:
            con.execute("""UPDATE drug_exposure SET drug_source_concept_id = drug_concept_id FROM _ding m
                           WHERE drug_exposure.drug_concept_id = m.src AND coalesce(drug_exposure.drug_source_concept_id, 0) = 0""")
        con.execute("UPDATE drug_exposure SET drug_concept_id = m.cid FROM _ding m WHERE drug_exposure.drug_concept_id = m.src")
    con.execute("DROP TABLE _dstd")
    con.execute("DROP TABLE _ding")
    before = int(fetchone(con.execute("SELECT count(*) FROM drug_exposure WHERE coalesce(drug_concept_id, 0) = 0"))[0])
    con.execute("""CREATE OR REPLACE TEMP TABLE _dsv AS
        SELECT DISTINCT drug_source_value AS sv, lower(trim(drug_source_value)) AS nm,
               CASE  -- a 10-digit NDC in its 4-4-2, 5-3-2 or 5-4-1 form is padded to the 11-digit 5-4-2 code
                   WHEN regexp_matches(trim(drug_source_value), '^[0-9]{4}-[0-9]{4}-[0-9]{2}$') THEN '0' || replace(trim(drug_source_value), '-', '')
                   WHEN regexp_matches(trim(drug_source_value), '^[0-9]{5}-[0-9]{3}-[0-9]{2}$')
                       THEN split_part(trim(drug_source_value), '-', 1) || '0' || split_part(trim(drug_source_value), '-', 2) || split_part(trim(drug_source_value), '-', 3)
                   WHEN regexp_matches(trim(drug_source_value), '^[0-9]{5}-[0-9]{4}-[0-9]$')
                       THEN split_part(trim(drug_source_value), '-', 1) || split_part(trim(drug_source_value), '-', 2) || '0' || split_part(trim(drug_source_value), '-', 3)
                   ELSE regexp_replace(drug_source_value, '[^0-9]', '', 'g') END AS digits
        FROM drug_exposure WHERE coalesce(drug_concept_id, 0) = 0 AND drug_source_value IS NOT NULL""")
    con.execute("""CREATE OR REPLACE TEMP TABLE _dmap AS
        WITH ndc AS (
            SELECT d.sv, min(cr.concept_id_2) AS cid, count(DISTINCT cr.concept_id_2) AS k, 'ndc' AS how
            FROM _dsv d JOIN concept c ON c.vocabulary_id = 'NDC' AND c.concept_code = d.digits AND length(d.digits) = 11
            JOIN concept_relationship cr ON cr.concept_id_1 = c.concept_id AND cr.relationship_id = 'Maps to' AND cr.invalid_reason IS NULL
            GROUP BY d.sv),
        rx AS (  -- an RxNorm code (RXCUI, up to 8 digits; an NDC has 10 or 11): the concept itself if standard, else its 'Maps to'
            SELECT d.sv, min(coalesce(CASE WHEN c.standard_concept = 'S' AND c.invalid_reason IS NULL THEN c.concept_id END, cr.concept_id_2)) AS cid,
                   count(DISTINCT coalesce(CASE WHEN c.standard_concept = 'S' AND c.invalid_reason IS NULL THEN c.concept_id END, cr.concept_id_2)) AS k,
                   'rxnorm' AS how
            FROM _dsv d JOIN concept c ON c.vocabulary_id IN ('RxNorm', 'RxNorm Extension') AND c.concept_code = trim(d.sv)
            LEFT JOIN concept_relationship cr ON cr.concept_id_1 = c.concept_id AND cr.relationship_id = 'Maps to' AND cr.invalid_reason IS NULL
            WHERE regexp_matches(trim(d.sv), '^[0-9]{1,8}$') AND d.sv NOT IN (SELECT sv FROM ndc WHERE k = 1)
            GROUP BY d.sv),
        nm AS (
            SELECT d.sv, c.concept_id, c.concept_class_id
            FROM _dsv d JOIN concept c ON lower(c.concept_name) = d.nm AND c.vocabulary_id IN ('RxNorm', 'RxNorm Extension')
             AND c.standard_concept = 'S' AND c.invalid_reason IS NULL
            WHERE d.sv NOT IN (SELECT sv FROM ndc WHERE k = 1) AND d.sv NOT IN (SELECT sv FROM rx WHERE k = 1 AND cid IS NOT NULL)),
        byname AS (
            SELECT sv, CASE WHEN count(*) FILTER (WHERE concept_class_id = 'Ingredient') = 1
                            THEN min(concept_id) FILTER (WHERE concept_class_id = 'Ingredient')
                            WHEN count(*) = 1 THEN min(concept_id) END AS cid, 'name' AS how
            FROM nm GROUP BY sv)
        SELECT sv, cid, how FROM ndc WHERE k = 1
        UNION ALL SELECT sv, cid, how FROM rx WHERE k = 1 AND cid IS NOT NULL
        UNION ALL SELECT sv, cid, how FROM byname WHERE cid IS NOT NULL""")
    counts = dict(con.execute("""SELECT m.how, count(*) FROM drug_exposure x JOIN _dmap m ON x.drug_source_value = m.sv
                                 WHERE coalesce(x.drug_concept_id, 0) = 0 GROUP BY 1""").fetchall())
    if not dry_run:
        con.execute("""UPDATE drug_exposure SET drug_concept_id = m.cid FROM _dmap m
                       WHERE drug_exposure.drug_source_value = m.sv AND coalesce(drug_exposure.drug_concept_id, 0) = 0""")
        non_standard_after = int(fetchone(con.execute(f"SELECT count(*) FROM ({nonstd})"))[0])
    else:
        mapped_nonstd = int(fetchone(con.execute("""
            SELECT count(*) FROM drug_exposure x JOIN _dmap m ON x.drug_source_value = m.sv
            LEFT JOIN concept c ON c.concept_id = m.cid
            WHERE coalesce(x.drug_concept_id, 0) = 0
              AND coalesce(m.cid, 0) <> 0
              AND (c.standard_concept IS DISTINCT FROM 'S' OR c.invalid_reason IS NOT NULL)"""))[0])
        non_standard_after = max(0, non_standard_before - by_maps_to - by_ingredient) + mapped_nonstd
    con.execute("DROP TABLE _dsv")
    con.execute("DROP TABLE _dmap")
    return {"unmapped_before": before, "by_ndc": int(counts.get("ndc", 0)), "by_rxnorm": int(counts.get("rxnorm", 0)),
            "by_name": int(counts.get("name", 0)), "non_standard_before": non_standard_before, "by_maps_to": by_maps_to,
            "by_ingredient": by_ingredient, "non_standard_after": non_standard_after}


def backfill_condition_concepts(con, *, add_rows=True, dry_run: bool = False):
    """Maps condition rows that are not on a valid standard concept, as :func:`backfill_drug_concepts` does for drugs (0.35.0,
    issue 106: 2 to 4% of condition rows per site sat on a non-standard concept; Elixhauser and ``n_secondary_dx`` read the ICD
    source codes, but concept sets, ``elix_pre_index_conditions_count`` and PLP read ``condition_concept_id``).

    For a row whose ``condition_concept_id`` is 0, NULL, non-standard or deprecated, the source concept is its
    ``condition_source_concept_id``, else its non-zero ``condition_concept_id``, else its ``condition_source_value`` looked up as an
    ICD-10-CM / ICD-9-CM code without dots (ICD-10-CM first from 2015-10-01, as the PCORnet converter does). The targets are the
    source concept's valid 'Maps to' targets, and those of the concept that replaces it when it is deprecated ('Concept replaced by'),
    kept only when they are valid standard concepts of the Condition domain. One target: the row takes it. Several (OMOP maps a
    code to every concept it names, such as a diabetes code with a complication): the row takes the first and, with ``add_rows=True``
    (the OMOP convention), a copy of the row is added for each other one (new ``condition_occurrence_id`` above the current maximum).
    A target in another domain (an observation, a procedure) is never written into condition_occurrence; such rows are left as
    they are and counted. The source concept is kept in ``condition_source_concept_id`` when that is empty. Needs the vocabulary
    on the connection (attach the central vocabulary first) and a writable connection; work on a copy.

    Returns ``{"non_standard_before": n, "by_maps_to": n, "rows_added": n, "other_domain": n, "no_target": n,
    "non_standard_after": n}`` (row counts). Raises ``ValueError`` when ``concept_relationship`` has no 'Maps to' row."""
    if not fetchone(con.execute("SELECT 1 FROM concept_relationship WHERE relationship_id = 'Maps to' LIMIT 1")):
        raise ValueError("backfill_condition_concepts: concept_relationship holds no 'Maps to' rows; attach the central vocabulary "
                         "(attach_central_vocabulary) so that concept and concept_relationship resolve to it.")
    cols = {r[0].lower() for r in con.execute("DESCRIBE condition_occurrence").fetchall()}
    ccols = {r[0].lower() for r in con.execute("DESCRIBE concept").fetchall()}
    src_cid = "nullif(x.condition_source_concept_id, 0)" if "condition_source_concept_id" in cols else "NULL"
    sv = "x.condition_source_value" if "condition_source_value" in cols else "CAST(NULL AS VARCHAR)"
    dom = "AND t.domain_id = 'Condition'" if "domain_id" in ccols else ""
    bad = """(coalesce(x.condition_concept_id, 0) = 0 OR c.concept_id IS NULL OR c.standard_concept IS DISTINCT FROM 'S'
              OR c.invalid_reason IS NOT NULL)"""
    con.execute(f"""CREATE OR REPLACE TEMP TABLE _cbf_rows AS
        SELECT x.rowid AS rid, x.condition_concept_id AS old_cid,
               coalesce({src_cid}, nullif(x.condition_concept_id, 0)) AS src, {sv} AS sv,
               replace(upper(trim({sv})), '.', '') AS k, CAST(x.condition_start_date AS DATE) AS d
        FROM condition_occurrence x LEFT JOIN concept c ON c.concept_id = x.condition_concept_id
        WHERE {bad}""")
    before = int(fetchone(con.execute("SELECT count(*) FROM _cbf_rows"))[0])
    out = {"non_standard_before": before, "by_maps_to": 0, "rows_added": 0, "other_domain": 0, "no_target": 0, "non_standard_after": before}
    if not before:
        con.execute("DROP TABLE _cbf_rows")
        return out
    # a row with no source concept: its source value as an ICD code without dots, the revision in use on the date first
    con.execute("""CREATE OR REPLACE TEMP TABLE _cbf_codes AS
        SELECT vocabulary_id, k, concept_id FROM (
            SELECT vocabulary_id, replace(upper(concept_code), '.', '') AS k, concept_id,
                   row_number() OVER (PARTITION BY vocabulary_id, replace(upper(concept_code), '.', '')
                                      ORDER BY (invalid_reason IS NULL) DESC, concept_id) AS rn
            FROM concept WHERE vocabulary_id IN ('ICD9CM', 'ICD10CM')) WHERE rn = 1""")
    con.execute("""UPDATE _cbf_rows r SET src = coalesce(
            (SELECT c.concept_id FROM _cbf_codes c WHERE c.k = r.k
               AND c.vocabulary_id = CASE WHEN r.d < DATE '2015-10-01' THEN 'ICD9CM' ELSE 'ICD10CM' END),
            (SELECT c.concept_id FROM _cbf_codes c WHERE c.k = r.k
               AND c.vocabulary_id = CASE WHEN r.d < DATE '2015-10-01' THEN 'ICD10CM' ELSE 'ICD9CM' END))
        WHERE r.src IS NULL AND r.k IS NOT NULL AND r.k <> ''""")
    con.execute(f"""CREATE OR REPLACE TEMP TABLE _cbf_targets AS
        WITH s AS (SELECT DISTINCT src FROM _cbf_rows WHERE src IS NOT NULL),
        via AS (SELECT src, src AS cid FROM s
                UNION SELECT s.src, cr.concept_id_2 FROM s JOIN concept_relationship cr ON cr.concept_id_1 = s.src
                      AND cr.relationship_id = 'Concept replaced by'),
        cand AS (SELECT v.src, cr.concept_id_2 AS tgt FROM via v JOIN concept_relationship cr ON cr.concept_id_1 = v.cid
                      AND cr.relationship_id = 'Maps to' AND cr.invalid_reason IS NULL
                 UNION SELECT v.src, v.cid FROM via v WHERE v.cid <> v.src)
        SELECT cand.src, t.concept_id AS tgt, (TRUE {dom}) AS in_domain FROM cand
        JOIN concept t ON t.concept_id = cand.tgt AND t.standard_concept = 'S' AND t.invalid_reason IS NULL""")
    con.execute("""CREATE OR REPLACE TEMP TABLE _cbf_map AS
        SELECT src, list(tgt ORDER BY tgt) AS tgts FROM (SELECT DISTINCT src, tgt FROM _cbf_targets WHERE in_domain) GROUP BY src""")
    out["other_domain"] = int(fetchone(con.execute("""SELECT count(*) FROM _cbf_rows r WHERE r.src IN (SELECT src FROM _cbf_targets)
                                             AND r.src NOT IN (SELECT src FROM _cbf_map)"""))[0])
    out["no_target"] = int(fetchone(con.execute("SELECT count(*) FROM _cbf_rows r WHERE r.src IS NULL OR r.src NOT IN (SELECT src FROM _cbf_targets)"))[0])
    if add_rows:
        n_extra = int(fetchone(con.execute("SELECT coalesce(sum(len(m.tgts) - 1), 0) FROM _cbf_rows r JOIN _cbf_map m USING (src)"))[0])
        if n_extra:
            if not dry_run:
                names = [r[0] for r in con.execute("DESCRIBE condition_occurrence").fetchall()]
                sel = ", ".join(
                    "(SELECT coalesce(max(condition_occurrence_id), 0) FROM condition_occurrence) + row_number() OVER (ORDER BY x.rowid, e.tgt)"
                    if n.lower() == "condition_occurrence_id" else "e.tgt" if n.lower() == "condition_concept_id"
                    else "coalesce(nullif(x.condition_source_concept_id, 0), e.src)" if n.lower() == "condition_source_concept_id"
                    else f'x."{n}"' for n in names)
                con.execute(f"""INSERT INTO condition_occurrence
                    SELECT {sel} FROM condition_occurrence x
                    JOIN (SELECT r.rid, r.src, unnest(m.tgts[2:]) AS tgt FROM _cbf_rows r JOIN _cbf_map m USING (src)) e ON e.rid = x.rowid""")
            out["rows_added"] = n_extra
    out["by_maps_to"] = int(fetchone(con.execute("SELECT count(*) FROM _cbf_rows r JOIN _cbf_map m USING (src)"))[0])
    if not dry_run:
        # one UPDATE: DuckDB rewrites a row whose indexed column changes as delete + insert, which gives it a new rowid, so a second
        # UPDATE keyed on the saved rowid would miss it (review of PR 107)
        src_set = (", condition_source_concept_id = coalesce(nullif(condition_occurrence.condition_source_concept_id, 0), r.src)"
                   if "condition_source_concept_id" in cols else "")
        con.execute(f"""UPDATE condition_occurrence SET condition_concept_id = m.tgts[1]{src_set} FROM _cbf_rows r JOIN _cbf_map m USING (src)
                       WHERE condition_occurrence.rowid = r.rid""")
        out["non_standard_after"] = int(fetchone(con.execute(f"""SELECT count(*) FROM condition_occurrence x
            LEFT JOIN concept c ON c.concept_id = x.condition_concept_id WHERE {bad}"""))[0])
    else:
        out["non_standard_after"] = max(0, before - out["by_maps_to"])
    for t in ("_cbf_rows", "_cbf_codes", "_cbf_targets", "_cbf_map"):
        con.execute(f"DROP TABLE IF EXISTS {t}")
    return out


def _insert_mapped_cols(con, table_name: str, col_exprs: dict[str, str], from_where_sql: str) -> int:
    """Inserts into ``table_name`` populating only columns that exist on ``table_name`` (others get 0 if NOT NULL integer else NULL)."""
    desc = con.execute(f"DESCRIBE {table_name}").fetchall()
    col_names = []
    select_exprs = []
    lower_map = {k.lower(): v for k, v in col_exprs.items()}
    for r in desc:
        cname, ctype, nullable = r[0], str(r[1]).upper(), str(r[2]).upper()
        col_names.append(f'"{cname}"')
        if cname.lower() in lower_map:
            select_exprs.append(lower_map[cname.lower()])
        elif nullable == "NO" and ("INT" in ctype or "DOUBLE" in ctype or "FLOAT" in ctype or "DECIMAL" in ctype):
            select_exprs.append("0")
        else:
            select_exprs.append("NULL")
    before = int(fetchone(con.execute(f"SELECT count(*) FROM {table_name}"))[0])
    con.execute(f"INSERT INTO {table_name} ({', '.join(col_names)}) SELECT {', '.join(select_exprs)} {from_where_sql}")
    return int(fetchone(con.execute(f"SELECT count(*) FROM {table_name}"))[0]) - before


def backfill_vital_tobacco(con, vital_path, *, dry_run: bool = False, crosswalk=None) -> dict:
    """Backfills ``observation`` (concept 43054909, LOINC 72166-2) from PCORnet ``VITAL.TOBACCO`` when ``SMOKING`` has no status
    (0.35.3; databases built before 0.34.1 loaded ``SMOKING`` only).

    Applies the exact 0.34.1 converter rule: when ``SMOKING`` is not one of ``01``..``08``, ``TOBACCO`` ``01`` -> 45881518
    (current smoker), ``02`` -> 45879404 (never smoker), ``03`` -> 45883458 (former smoker), with ``value_source_value`` set to
    ``'TOBACCO ' || trim(TOBACCO)``. Accepts ``PATID`` / ``SSID`` aliases, optional ``crosswalk`` CSV, ``ENCOUNTERID`` fallback,
    and ``.csv`` / ``.parquet`` / ``.zip`` inputs. Idempotent: rows matching an existing ``(person_id, observation_date,
    value_as_concept_id)`` under concept 43054909 are skipped. ``dry_run=True`` runs on a read-only connection."""
    from pathlib import Path
    from omop_etl.lab_text import _date_sql, _hhmm_sql, _open_raw_relation, _resolve_col

    with _open_raw_relation(vital_path) as (src, parent_dir):
        have = {r[0].upper(): r[0] for r in con.execute(f"DESCRIBE SELECT * FROM {src} LIMIT 0").fetchall()}
        pat_col = _resolve_col(have, "PATID")
        eid_col = _resolve_col(have, "ENCOUNTERID")
        tob_col = _resolve_col(have, "TOBACCO", ("TOBACCO",))
        if tob_col is None or "MEASURE_DATE" not in have:
            return {"candidates": 0, "inserted": 0, "already_present": 0}
        if pat_col is None and eid_col is None:
            raise ValueError(f"{vital_path!r} has neither a PATID/SSID column nor an ENCOUNTERID column.")
        smk_col = _resolve_col(have, "SMOKING", ("SMOKING",))
        vid_col = _resolve_col(have, "VITALID", ("VITALID", "VITAL_ID"))
        t_col = have.get("MEASURE_TIME")

        tables_lower = {r[0].lower() for r in con.execute("SELECT table_name FROM duckdb_tables()").fetchall()}
        has_vo = "visit_occurrence" in tables_lower
        vcols = ({r[0].lower() for r in con.execute("DESCRIBE SELECT * FROM visit_occurrence LIMIT 0").fetchall()}
                 if has_vo else set())
        can_eid = bool(eid_col and has_vo and "visit_source_value" in vcols)

        try:
            con.execute("""CREATE OR REPLACE TEMP TABLE _bvt_pmap AS
                SELECT DISTINCT trim(CAST(person_source_value AS VARCHAR)) AS rk, person_id AS pid
                FROM person WHERE person_source_value IS NOT NULL AND trim(CAST(person_source_value AS VARCHAR)) <> ''""")
            xw_path = Path(os.fspath(crosswalk)) if crosswalk is not None else (parent_dir / "crosswalk.csv")
            if pat_col and xw_path.is_file():
                xsrc = f"read_csv_auto({sql_path_literal(str(xw_path))}, all_varchar = true, header = true, ignore_errors = true)"
                xhave = {r[0].upper(): r[0] for r in con.execute(f"DESCRIBE SELECT * FROM {xsrc} LIMIT 0").fetchall()}
                if "PATID" in xhave and "SSID" in xhave:
                    con.execute(f"""INSERT INTO _bvt_pmap
                        SELECT DISTINCT trim(x.{xhave['SSID']}), pm.pid FROM {xsrc} x JOIN _bvt_pmap pm ON pm.rk = trim(x.{xhave['PATID']})
                        WHERE trim(x.{xhave['SSID']}) NOT IN (SELECT rk FROM _bvt_pmap)
                        UNION
                        SELECT DISTINCT trim(x.{xhave['PATID']}), pm.pid FROM {xsrc} x JOIN _bvt_pmap pm ON pm.rk = trim(x.{xhave['SSID']})
                        WHERE trim(x.{xhave['PATID']}) NOT IN (SELECT rk FROM _bvt_pmap)""")

            joins = []
            pid_exprs = []
            if pat_col:
                joins.append(f"LEFT JOIN _bvt_pmap pm ON pm.rk = trim(r.{pat_col})")
                pid_exprs.append("pm.pid")
            if can_eid:
                con.execute("""CREATE OR REPLACE TEMP TABLE _bvt_vmap AS
                    SELECT trim(CAST(visit_source_value AS VARCHAR)) AS eid, min(visit_occurrence_id) AS vid, min(person_id) AS pid
                    FROM visit_occurrence WHERE visit_source_value IS NOT NULL AND trim(CAST(visit_source_value AS VARCHAR)) <> ''
                    GROUP BY 1 HAVING count(DISTINCT person_id) = 1""")
                joins.append(f"LEFT JOIN _bvt_vmap vm ON vm.eid = trim(r.{eid_col})")
                pid_exprs.append("vm.pid")
                vid_expr = "vm.vid"
            else:
                vid_expr = "CAST(NULL AS BIGINT)"
            pid_sql = f"COALESCE({', '.join(pid_exprs)})" if len(pid_exprs) > 1 else pid_exprs[0]

            smk_none = (f"lpad(trim(coalesce(r.{smk_col}, '')), 2, '0') NOT IN ('01','02','03','04','05','06','07','08')"
                        if smk_col else "TRUE")
            dt_sql = _date_sql(["MEASURE_DATE"], "r")
            hhmm_sql = _hhmm_sql(t_col, "r") if t_col else "CAST(NULL AS VARCHAR)"
            ts_sql = f"TRY_CAST(CAST({dt_sql} AS VARCHAR) || ' ' || coalesce({hhmm_sql}, '00:00') || ':00' AS TIMESTAMP)"
            dedup = (f"QUALIFY row_number() OVER (PARTITION BY r.{vid_col}) = 1"
                     if vid_col else "QUALIFY row_number() OVER (PARTITION BY pid, dt, vcid, vsv) = 1")

            con.execute(f"""CREATE OR REPLACE TEMP TABLE _bvt_cand AS
                SELECT {pid_sql} AS pid, {vid_expr} AS vid, {dt_sql} AS dt, {ts_sql} AS dts,
                       CASE lpad(trim(r.{tob_col}), 2, '0')
                            WHEN '01' THEN 45881518 WHEN '02' THEN 45879404 WHEN '03' THEN 45883458 END AS vcid,
                       'TOBACCO ' || trim(r.{tob_col}) AS vsv
                FROM {src} r {' '.join(joins)}
                WHERE ({smk_none}) AND lpad(trim(coalesce(r.{tob_col}, '')), 2, '0') IN ('01', '02', '03')
                  AND {pid_sql} IS NOT NULL AND {dt_sql} IS NOT NULL
                {dedup}""")

            n_cand = int(fetchone(con.execute("SELECT count(*) FROM _bvt_cand"))[0])
            con.execute(f"""CREATE OR REPLACE TEMP TABLE _bvt_new AS
                SELECT c.* FROM _bvt_cand c
                WHERE NOT EXISTS (
                    SELECT 1 FROM observation o
                    WHERE o.person_id = c.pid AND o.observation_concept_id = {CONCEPT_TOBACCO_SMOKING_STATUS}
                      AND o.observation_date = c.dt AND o.value_as_concept_id = c.vcid)""")
            n_new = int(fetchone(con.execute("SELECT count(*) FROM _bvt_new"))[0])
            inserted = 0
            if n_new and not dry_run:
                inserted = _insert_mapped_cols(
                    con, "observation",
                    {
                        "observation_id": "(SELECT coalesce(max(observation_id), 0) FROM observation) + row_number() OVER (ORDER BY pid, dt, vcid)",
                        "person_id": "pid",
                        "observation_concept_id": str(CONCEPT_TOBACCO_SMOKING_STATUS),
                        "observation_date": "dt",
                        "observation_datetime": "dts",
                        "observation_type_concept_id": str(TYPE_CONCEPT_EHR_MEASUREMENT),
                        "value_as_concept_id": "vcid",
                        "visit_occurrence_id": "vid",
                        "observation_source_value": "'72166-2'",
                        "observation_source_concept_id": "0",
                        "value_source_value": "vsv",
                        "obs_event_field_concept_id": "0",
                    },
                    "FROM _bvt_new",
                )
            return {"candidates": n_cand, "inserted": inserted if not dry_run else n_new, "already_present": n_cand - n_new}
        finally:
            for t in ("_bvt_pmap", "_bvt_vmap", "_bvt_cand", "_bvt_new"):
                con.execute(f"DROP TABLE IF EXISTS {t}")


def route_drug_domains(con, *, dry_run: bool = False) -> dict:
    """Moves rows in ``drug_exposure`` whose standard ``drug_concept_id`` belongs to another OMOP v5.4 clinical event domain
    (``Device``, ``Procedure``, ``Observation``, ``Measurement``) into the matching domain table and removes them from
    ``drug_exposure`` (0.35.3)."""
    tables_lower = {r[0].lower() for r in con.execute("SELECT table_name FROM duckdb_tables()").fetchall()}
    out = {"device_exposure": 0, "procedure_occurrence": 0, "observation": 0, "measurement": 0, "total_routed": 0}
    dcols = {r[0].lower() for r in con.execute("DESCRIBE drug_exposure").fetchall()}
    qty_expr = "TRY_CAST(round(x.quantity) AS INTEGER)" if "quantity" in dcols else "NULL"
    qty_flt = "TRY_CAST(x.quantity AS DOUBLE)" if "quantity" in dcols else "NULL"
    prov_expr = "x.provider_id" if "provider_id" in dcols else "NULL"
    vid_expr = "x.visit_occurrence_id" if "visit_occurrence_id" in dcols else "NULL"
    vd_expr = "x.visit_detail_id" if "visit_detail_id" in dcols else "NULL"
    sv_expr = "x.drug_source_value" if "drug_source_value" in dcols else "NULL"
    scid_expr = "coalesce(x.drug_source_concept_id, 0)" if "drug_source_concept_id" in dcols else "0"
    usv_expr = "x.dose_unit_source_value" if "dose_unit_source_value" in dcols else "NULL"
    edt_expr = "x.drug_exposure_end_date" if "drug_exposure_end_date" in dcols else "x.drug_exposure_start_date"
    edts_expr = "x.drug_exposure_end_datetime" if "drug_exposure_end_datetime" in dcols else "NULL"
    sdts_expr = "x.drug_exposure_start_datetime" if "drug_exposure_start_datetime" in dcols else "CAST(x.drug_exposure_start_date AS TIMESTAMP)"

    try:
        con.execute(f"""CREATE OR REPLACE TEMP TABLE _rdd_src AS
            SELECT x.rowid AS rid, c.domain_id AS dom, x.person_id AS pid, x.drug_concept_id AS cid,
                   x.drug_exposure_start_date AS sdt, {sdts_expr} AS sdts, {edt_expr} AS edt, {edts_expr} AS edts,
                   x.drug_type_concept_id AS tcid, {qty_expr} AS qty_i, {qty_flt} AS qty_f,
                   {prov_expr} AS prov, {vid_expr} AS vid, {vd_expr} AS vd,
                   {sv_expr} AS sv, {scid_expr} AS scid, {usv_expr} AS usv
            FROM drug_exposure x JOIN concept c ON c.concept_id = x.drug_concept_id
            WHERE coalesce(x.drug_concept_id, 0) <> 0
              AND c.domain_id IN ('Device', 'Procedure', 'Observation', 'Measurement')""")
        counts = dict(con.execute("SELECT dom, count(*) FROM _rdd_src GROUP BY 1").fetchall())
        domain_tables = [("Device", "device_exposure"), ("Procedure", "procedure_occurrence"),
                         ("Observation", "observation"), ("Measurement", "measurement")]
        routed_domains = []
        for dom, tbl in domain_tables:
            n = int(counts.get(dom, 0))
            if not n or tbl not in tables_lower:
                continue
            out[tbl] = n
            routed_domains.append(dom)
            if dry_run:
                continue
            if tbl == "device_exposure":
                _insert_mapped_cols(con, tbl, {
                    "device_exposure_id": "(SELECT coalesce(max(device_exposure_id), 0) FROM device_exposure) + row_number() OVER (ORDER BY rid)",
                    "person_id": "pid", "device_concept_id": "cid",
                    "device_exposure_start_date": "sdt", "device_exposure_start_datetime": "sdts",
                    "device_exposure_end_date": "edt", "device_exposure_end_datetime": "edts",
                    "device_type_concept_id": "tcid", "quantity": "qty_i", "provider_id": "prov",
                    "visit_occurrence_id": "vid", "visit_detail_id": "vd",
                    "device_source_value": "sv", "device_source_concept_id": "scid",
                    "unit_concept_id": "0", "unit_source_value": "usv", "unit_source_concept_id": "0",
                }, "FROM _rdd_src WHERE dom = 'Device'")
            elif tbl == "procedure_occurrence":
                _insert_mapped_cols(con, tbl, {
                    "procedure_occurrence_id": "(SELECT coalesce(max(procedure_occurrence_id), 0) FROM procedure_occurrence) + row_number() OVER (ORDER BY rid)",
                    "person_id": "pid", "procedure_concept_id": "cid",
                    "procedure_date": "sdt", "procedure_datetime": "sdts",
                    "procedure_end_date": "edt", "procedure_end_datetime": "edts",
                    "procedure_type_concept_id": "tcid", "modifier_concept_id": "0", "quantity": "qty_i",
                    "provider_id": "prov", "visit_occurrence_id": "vid", "visit_detail_id": "vd",
                    "procedure_source_value": "sv", "procedure_source_concept_id": "scid",
                }, "FROM _rdd_src WHERE dom = 'Procedure'")
            elif tbl == "observation":
                _insert_mapped_cols(con, tbl, {
                    "observation_id": "(SELECT coalesce(max(observation_id), 0) FROM observation) + row_number() OVER (ORDER BY rid)",
                    "person_id": "pid", "observation_concept_id": "cid",
                    "observation_date": "sdt", "observation_datetime": "sdts",
                    "observation_type_concept_id": "tcid", "value_as_number": "CAST(NULL AS DOUBLE)", "value_as_concept_id": "0",
                    "provider_id": "prov", "visit_occurrence_id": "vid", "visit_detail_id": "vd",
                    "observation_source_value": "sv", "observation_source_concept_id": "scid",
                    "unit_source_value": "usv",
                    "value_source_value": "CASE WHEN qty_f IS NOT NULL THEN regexp_replace(CAST(qty_f AS VARCHAR), '\\.0$', '') END",
                    "obs_event_field_concept_id": "0",
                }, "FROM _rdd_src WHERE dom = 'Observation'")
            elif tbl == "measurement":
                _insert_mapped_cols(con, tbl, {
                    "measurement_id": "(SELECT coalesce(max(measurement_id), 0) FROM measurement) + row_number() OVER (ORDER BY rid)",
                    "person_id": "pid", "measurement_concept_id": "cid",
                    "measurement_date": "sdt", "measurement_datetime": "sdts",
                    "measurement_type_concept_id": "tcid", "operator_concept_id": "0",
                    "value_as_number": "CAST(NULL AS DOUBLE)", "value_as_concept_id": "0", "unit_concept_id": "0",
                    "provider_id": "prov", "visit_occurrence_id": "vid", "visit_detail_id": "vd",
                    "measurement_source_value": "sv", "measurement_source_concept_id": "scid",
                    "unit_source_value": "usv", "unit_source_concept_id": "0",
                    "value_source_value": "CASE WHEN qty_f IS NOT NULL THEN regexp_replace(CAST(qty_f AS VARCHAR), '\\.0$', '') END",
                    "meas_event_field_concept_id": "0",
                }, "FROM _rdd_src WHERE dom = 'Measurement'")
        out["total_routed"] = sum(out[k] for k in ("device_exposure", "procedure_occurrence", "observation", "measurement"))
        if routed_domains and not dry_run:
            dom_in = ", ".join(f"'{d}'" for d in routed_domains)
            con.execute(f"DELETE FROM drug_exposure WHERE rowid IN (SELECT rid FROM _rdd_src WHERE dom IN ({dom_in}))")
        return out
    finally:
        con.execute("DROP TABLE IF EXISTS _rdd_src")


def backfill_med_admin(con, med_admin_path, *, dry_run: bool = False, crosswalk=None, route_domains: bool = True,
                       force: bool = False) -> dict:
    """Loads PCORnet ``MED_ADMIN`` into an existing CDM database (0.35.3), resolving RxNorm, 10/11-digit NDC, HCPCS/CPT4 and
    exact RxNorm drug names to valid standard OMOP concepts, and routing each record to the OMOP v5.4 table of its target
    concept's ``domain_id`` (``drug_exposure`` for ``Drug`` and unmapped rows, ``device_exposure`` for ``Device``,
    ``procedure_occurrence`` for ``Procedure``, ``observation`` for ``Observation``, ``measurement`` for ``Measurement``;
    ``type_concept_id`` = 38000180).

    Accepts ``.csv``, ``.parquet``, or ``.zip`` inputs and ``PATID`` / ``SSID`` / ``MEDADMIN_PROVIDERID`` aliases. Idempotent:
    when the database already holds ``drug_type_concept_id`` = 38000180 rows and ``force=False``, returns immediately without
    duplicating rows. Needs the vocabulary attached; ``dry_run=True`` runs on a read-only connection."""
    from pathlib import Path
    from omop_etl.lab_text import _date_sql, _hhmm_sql, _open_raw_relation, _resolve_col

    if not fetchone(con.execute("SELECT 1 FROM concept_relationship WHERE relationship_id = 'Maps to' LIMIT 1")):
        raise ValueError("backfill_med_admin: concept_relationship holds no 'Maps to' rows; attach the central vocabulary first.")

    out = {"source_rows": 0, "drug_exposure": 0, "device_exposure": 0, "procedure_occurrence": 0,
           "observation": 0, "measurement": 0, "unmapped_drug": 0, "already_loaded": False}
    tables_lower = {r[0].lower() for r in con.execute("SELECT table_name FROM duckdb_tables()").fetchall()}
    if not force:
        existing = 0
        for _tbl, _tcol in (
            ("drug_exposure", "drug_type_concept_id"),
            ("device_exposure", "device_type_concept_id"),
            ("procedure_occurrence", "procedure_type_concept_id"),
            ("observation", "observation_type_concept_id"),
            ("measurement", "measurement_type_concept_id"),
        ):
            if _tbl in tables_lower:
                _tcols = {r[0].lower() for r in con.execute(f"DESCRIBE {_tbl}").fetchall()}
                if _tcol in _tcols:
                    existing += int(fetchone(con.execute(f"SELECT count(*) FROM {_tbl} WHERE {_tcol} = {TYPE_CONCEPT_MED_ADMIN}"))[0])
                    if existing > 0:
                        out["already_loaded"] = True
                        return out
    has_vo = "visit_occurrence" in tables_lower
    vcols = ({r[0].lower() for r in con.execute("DESCRIBE SELECT * FROM visit_occurrence LIMIT 0").fetchall()} if has_vo else set())
    has_pr = "provider" in tables_lower
    pcols = ({r[0].lower() for r in con.execute("DESCRIBE SELECT * FROM provider LIMIT 0").fetchall()} if has_pr else set())

    with _open_raw_relation(med_admin_path) as (src, parent_dir):
        have = {r[0].upper(): r[0] for r in con.execute(f"DESCRIBE SELECT * FROM {src} LIMIT 0").fetchall()}
        pat_col = _resolve_col(have, "PATID")
        eid_col = _resolve_col(have, "ENCOUNTERID")
        sdate_col = _resolve_col(have, "MEDADMIN_START_DATE")
        if sdate_col is None or (pat_col is None and eid_col is None):
            raise ValueError(f"{med_admin_path!r} lacks required MEDADMIN_START_DATE or PATID/SSID/ENCOUNTERID columns.")
        id_col = _resolve_col(have, "MEDADMINID")
        stime_col = _resolve_col(have, "MEDADMIN_START_TIME")
        edate_col = _resolve_col(have, "MEDADMIN_STOP_DATE")
        mtype_col = _resolve_col(have, "MEDADMIN_TYPE")
        mcode_col = _resolve_col(have, "MEDADMIN_CODE")
        ndc_col = _resolve_col(have, "RAW_RX_NDC", ("RAW_MEDADMIN_CODE",))
        mname_col = _resolve_col(have, "RAW_MEDADMIN_MED_NAME")
        prov_col = _resolve_col(have, "PROVIDERID")
        route_col = _resolve_col(have, "MEDADMIN_ROUTE", ("MEDADMIN_ROUTE", "RAW_MEDADMIN_ROUTE"))
        unit_col = _resolve_col(have, "MEDADMIN_DOSE_ADMIN_UNIT", ("MEDADMIN_DOSE_ADMIN_UNIT", "RAW_MEDADMIN_DOSE_ADMIN_UNIT"))
        dose_col = _resolve_col(have, "MEDADMIN_DOSE_ADMIN", ("MEDADMIN_DOSE_ADMIN",))

        can_eid = bool(eid_col and has_vo and "visit_source_value" in vcols)
        can_prov = bool(prov_col and has_pr and "provider_source_value" in pcols)

        try:
            con.execute("""CREATE OR REPLACE TEMP TABLE _bma_pmap AS
                SELECT DISTINCT trim(CAST(person_source_value AS VARCHAR)) AS rk, person_id AS pid
                FROM person WHERE person_source_value IS NOT NULL AND trim(CAST(person_source_value AS VARCHAR)) <> ''""")
            xw_path = Path(os.fspath(crosswalk)) if crosswalk is not None else (parent_dir / "crosswalk.csv")
            if pat_col and xw_path.is_file():
                xsrc = f"read_csv_auto({sql_path_literal(str(xw_path))}, all_varchar = true, header = true, ignore_errors = true)"
                xhave = {r[0].upper(): r[0] for r in con.execute(f"DESCRIBE SELECT * FROM {xsrc} LIMIT 0").fetchall()}
                if "PATID" in xhave and "SSID" in xhave:
                    con.execute(f"""INSERT INTO _bma_pmap
                        SELECT DISTINCT trim(x.{xhave['SSID']}), pm.pid FROM {xsrc} x JOIN _bma_pmap pm ON pm.rk = trim(x.{xhave['PATID']})
                        WHERE trim(x.{xhave['SSID']}) NOT IN (SELECT rk FROM _bma_pmap)
                        UNION
                        SELECT DISTINCT trim(x.{xhave['PATID']}), pm.pid FROM {xsrc} x JOIN _bma_pmap pm ON pm.rk = trim(x.{xhave['SSID']})
                        WHERE trim(x.{xhave['PATID']}) NOT IN (SELECT rk FROM _bma_pmap)""")

            joins = []
            pid_exprs = []
            if pat_col:
                joins.append(f"LEFT JOIN _bma_pmap pm ON pm.rk = trim(r.{pat_col})")
                pid_exprs.append("pm.pid")
            if can_eid:
                con.execute("""CREATE OR REPLACE TEMP TABLE _bma_vmap AS
                    SELECT trim(CAST(visit_source_value AS VARCHAR)) AS eid, min(visit_occurrence_id) AS vid, min(person_id) AS pid
                    FROM visit_occurrence WHERE visit_source_value IS NOT NULL AND trim(CAST(visit_source_value AS VARCHAR)) <> ''
                    GROUP BY 1 HAVING count(DISTINCT person_id) = 1""")
                joins.append(f"LEFT JOIN _bma_vmap vm ON vm.eid = trim(r.{eid_col})")
                pid_exprs.append("vm.pid")
                vid_sql = "vm.vid"
            else:
                vid_sql = "CAST(NULL AS BIGINT)"
            if can_prov:
                con.execute("""CREATE OR REPLACE TEMP TABLE _bma_prmap AS
                    SELECT trim(CAST(provider_source_value AS VARCHAR)) AS psv, min(provider_id) AS prid
                    FROM provider WHERE provider_source_value IS NOT NULL AND trim(CAST(provider_source_value AS VARCHAR)) <> ''
                    GROUP BY 1""")
                joins.append(f"LEFT JOIN _bma_prmap prm ON prm.psv = trim(r.{prov_col})")
                pr_sql = "prm.prid"
            else:
                pr_sql = "CAST(NULL AS BIGINT)"
            pid_sql = f"COALESCE({', '.join(pid_exprs)})" if len(pid_exprs) > 1 else pid_exprs[0]

            sdt_sql = _date_sql([sdate_col], "r")
            edt_sql = f"COALESCE({_date_sql([edate_col], 'r')}, {sdt_sql})" if edate_col else sdt_sql
            hhmm_sql = _hhmm_sql(stime_col, "r") if stime_col else "CAST(NULL AS VARCHAR)"
            sdts_sql = f"TRY_CAST(CAST({sdt_sql} AS VARCHAR) || ' ' || coalesce({hhmm_sql}, '00:00') || ':00' AS TIMESTAMP)"
            edts_sql = (f"CAST({_date_sql([edate_col], 'r')} AS TIMESTAMP)" if edate_col else "CAST(NULL AS TIMESTAMP)")

            tp_sql = f"upper(trim(coalesce(r.{mtype_col}, '')))" if mtype_col else "''"
            cd_sql = f"NULLIF(trim(r.{mcode_col}), '')" if mcode_col else "CAST(NULL AS VARCHAR)"
            nd_sql = f"NULLIF(trim(r.{ndc_col}), '')" if ndc_col else "CAST(NULL AS VARCHAR)"
            nm_sql = f"NULLIF(trim(r.{mname_col}), '')" if mname_col else "CAST(NULL AS VARCHAR)"
            rt_sql = f"NULLIF(trim(r.{route_col}), '')" if route_col else "CAST(NULL AS VARCHAR)"
            un_sql = f"NULLIF(trim(r.{unit_col}), '')" if unit_col else "CAST(NULL AS VARCHAR)"
            qt_sql = f"TRY_CAST(r.{dose_col} AS DOUBLE)" if dose_col else "CAST(NULL AS DOUBLE)"
            dtxt_sql = f"NULLIF(trim(r.{dose_col}), '')" if dose_col else "CAST(NULL AS VARCHAR)"
            dedup = f"WHERE r.{id_col} IS NOT NULL AND trim(r.{id_col}) <> '' QUALIFY row_number() OVER (PARTITION BY r.{id_col}) = 1" if id_col else ""

            con.execute(f"""CREATE OR REPLACE TEMP TABLE _bma_stg AS
                SELECT pid, vid, prid, sdt, sdts, edt, edts, tp, cd, nd, nm,
                       COALESCE(cd, nd, nm) AS sv, rt, un, qt, dtxt,
                       md5(coalesce(tp, '') || chr(31) || coalesce(cd, '') || chr(31) || coalesce(nd, '') || chr(31) || coalesce(nm, '')) AS hk
                FROM (
                    SELECT {pid_sql} AS pid, {vid_sql} AS vid, {pr_sql} AS prid,
                           {sdt_sql} AS sdt, {sdts_sql} AS sdts, {edt_sql} AS edt, {edts_sql} AS edts,
                           {tp_sql} AS tp, {cd_sql} AS cd, {nd_sql} AS nd, {nm_sql} AS nm,
                           {rt_sql} AS rt, {un_sql} AS un, {qt_sql} AS qt, {dtxt_sql} AS dtxt
                           {f', r.{id_col}' if id_col else ''}
                    FROM {src} r {' '.join(joins)}
                    {dedup}
                ) sub
                WHERE pid IS NOT NULL AND sdt IS NOT NULL""")

            out["source_rows"] = int(fetchone(con.execute("SELECT count(*) FROM _bma_stg"))[0])
            if out["source_rows"] == 0:
                return out

            # Distinct code dictionary -> standard concept + domain_id
            try:
                con.execute("SELECT 1 FROM drug_strength LIMIT 0")
                has_ds = True
            except duckdb.Error:
                has_ds = False
            ds_union = "UNION SELECT r.key_id, ds.ingredient_concept_id FROM rel r JOIN drug_strength ds ON ds.drug_concept_id = r.scid" if has_ds else ""

            con.execute("""CREATE OR REPLACE TEMP TABLE _bma_keys AS
                SELECT row_number() OVER () AS key_id, hk, tp, cd, nd, nm,
                       COALESCE(cd, nd) AS raw_code,
                       upper(COALESCE(cd, nd)) AS ucode,
                       CASE
                           WHEN regexp_matches(COALESCE(cd, nd, ''), '^[0-9]{4}-[0-9]{4}-[0-9]{2}$') THEN '0' || replace(COALESCE(cd, nd), '-', '')
                           WHEN regexp_matches(COALESCE(cd, nd, ''), '^[0-9]{5}-[0-9]{3}-[0-9]{2}$')
                               THEN split_part(COALESCE(cd, nd), '-', 1) || '0' || split_part(COALESCE(cd, nd), '-', 2) || split_part(COALESCE(cd, nd), '-', 3)
                           WHEN regexp_matches(COALESCE(cd, nd, ''), '^[0-9]{5}-[0-9]{4}-[0-9]$')
                               THEN split_part(COALESCE(cd, nd), '-', 1) || split_part(COALESCE(cd, nd), '-', 2) || '0' || split_part(COALESCE(cd, nd), '-', 3)
                           ELSE regexp_replace(COALESCE(cd, nd, ''), '[^0-9]', '', 'g') END AS digits,
                       lower(trim(nm)) AS lnm
                FROM (SELECT DISTINCT hk, tp, cd, nd, nm FROM _bma_stg)""")

            con.execute(f"""CREATE OR REPLACE TEMP TABLE _bma_kmap AS
                WITH rx_c AS (
                    SELECT concept_id, concept_code, standard_concept, invalid_reason, domain_id
                    FROM concept WHERE vocabulary_id IN ('RxNorm', 'RxNorm Extension')
                ),
                ndc_c AS (
                    SELECT concept_id, concept_code, standard_concept, invalid_reason, domain_id
                    FROM concept WHERE vocabulary_id = 'NDC'
                ),
                proc_c AS (
                    SELECT concept_id, upper(concept_code) AS ucode, standard_concept, invalid_reason, domain_id
                    FROM concept WHERE vocabulary_id IN ('HCPCS', 'CPT4')
                ),
                src_match AS (
                    -- 1. Explicit or pattern vocabulary hash equi-joins (avoids nested-loop OR join on 7M concepts)
                    SELECT k.key_id, c.concept_id AS scid, c.standard_concept AS std, c.invalid_reason AS inv, c.domain_id AS sdom
                    FROM _bma_keys k JOIN rx_c c ON c.concept_code = k.raw_code
                    WHERE k.raw_code IS NOT NULL
                      AND (k.tp = 'RX' OR (k.tp NOT IN ('ND', 'CH', 'CP') AND regexp_matches(k.raw_code, '^[0-9]{{1,8}}$')))
                    UNION ALL
                    SELECT k.key_id, c.concept_id AS scid, c.standard_concept AS std, c.invalid_reason AS inv, c.domain_id AS sdom
                    FROM _bma_keys k JOIN ndc_c c ON c.concept_code = k.digits
                    WHERE length(k.digits) = 11
                    UNION ALL
                    SELECT k.key_id, c.concept_id AS scid, c.standard_concept AS std, c.invalid_reason AS inv, c.domain_id AS sdom
                    FROM _bma_keys k JOIN proc_c c ON c.ucode = k.ucode
                    WHERE k.ucode IS NOT NULL AND k.tp IN ('CH', 'CP')
                ),
                best_src AS (
                    SELECT key_id, scid, std, inv, sdom FROM (
                        SELECT *, row_number() OVER (PARTITION BY key_id ORDER BY (std = 'S' AND inv IS NULL) DESC, (inv IS NULL) DESC, scid) AS rn
                        FROM src_match
                    ) WHERE rn = 1
                ),
                mapped AS (
                    -- Direct valid standard concept or valid 'Maps to' target
                    SELECT b.key_id, b.scid,
                           CASE WHEN b.std = 'S' AND b.inv IS NULL THEN b.scid ELSE min(t.concept_id) END AS tcid
                    FROM best_src b
                    LEFT JOIN concept_relationship cr ON cr.concept_id_1 = b.scid AND cr.relationship_id = 'Maps to' AND cr.invalid_reason IS NULL
                    LEFT JOIN concept t ON t.concept_id = cr.concept_id_2 AND t.standard_concept = 'S' AND t.invalid_reason IS NULL
                    GROUP BY b.key_id, b.scid, b.std, b.inv
                    HAVING (b.std = 'S' AND b.inv IS NULL) OR count(DISTINCT t.concept_id) = 1
                ),
                unmapped_src AS (
                    SELECT b.key_id, b.scid FROM best_src b WHERE b.key_id NOT IN (SELECT key_id FROM mapped WHERE tcid IS NOT NULL)
                ),
                rel AS (
                    SELECT key_id, scid FROM unmapped_src
                    UNION SELECT u.key_id, cr.concept_id_2 AS scid FROM unmapped_src u
                    JOIN concept_relationship cr ON cr.concept_id_1 = u.scid AND cr.relationship_id IN ('Tradename of', 'Quantified form of', 'Consists of')
                ),
                ing_cand AS (
                    SELECT r.key_id, cr.concept_id_2 AS ing FROM rel r
                    JOIN concept_relationship cr ON cr.concept_id_1 = r.scid AND cr.relationship_id IN ('RxNorm has ing', 'Has ingredient', 'Brand name of', 'Tradename of')
                    {ds_union}
                ),
                by_ing AS (
                    SELECT ic.key_id, u.scid, min(t.concept_id) AS tcid
                    FROM ing_cand ic JOIN unmapped_src u USING (key_id)
                    JOIN concept t ON t.concept_id = ic.ing AND t.concept_class_id = 'Ingredient'
                     AND t.vocabulary_id IN ('RxNorm', 'RxNorm Extension') AND t.standard_concept = 'S' AND t.invalid_reason IS NULL
                    GROUP BY ic.key_id, u.scid HAVING count(DISTINCT t.concept_id) = 1
                ),
                rx_names AS (
                    SELECT concept_id, lower(concept_name) AS lnm, concept_class_id
                    FROM concept
                    WHERE vocabulary_id IN ('RxNorm', 'RxNorm Extension') AND standard_concept = 'S' AND invalid_reason IS NULL
                ),
                by_name AS (
                    SELECT k.key_id, 0 AS scid,
                           CASE WHEN count(*) FILTER (WHERE c.concept_class_id = 'Ingredient') = 1
                                THEN min(c.concept_id) FILTER (WHERE c.concept_class_id = 'Ingredient')
                                WHEN count(*) = 1 THEN min(c.concept_id) END AS tcid
                    FROM _bma_keys k JOIN rx_names c ON c.lnm = k.lnm
                    WHERE k.lnm IS NOT NULL AND k.lnm NOT IN ('', 'ni', 'un', 'ot')
                      AND k.key_id NOT IN (SELECT key_id FROM mapped WHERE tcid IS NOT NULL)
                      AND k.key_id NOT IN (SELECT key_id FROM by_ing WHERE tcid IS NOT NULL)
                    GROUP BY k.key_id
                ),
                combined AS (
                    SELECT key_id, scid, tcid FROM mapped WHERE tcid IS NOT NULL
                    UNION ALL SELECT key_id, scid, tcid FROM by_ing WHERE tcid IS NOT NULL
                    UNION ALL SELECT key_id, scid, tcid FROM by_name WHERE tcid IS NOT NULL
                )
                SELECT k.hk,
                       coalesce(cb.scid, bs.scid, 0) AS scid,
                       coalesce(cb.tcid, 0) AS tcid,
                       coalesce(tc.domain_id, 'Drug') AS dom
                FROM _bma_keys k
                LEFT JOIN combined cb ON cb.key_id = k.key_id
                LEFT JOIN best_src bs ON bs.key_id = k.key_id
                LEFT JOIN concept tc ON tc.concept_id = cb.tcid""")

            con.execute("""CREATE OR REPLACE TEMP TABLE _bma_resolved AS
                SELECT s.pid, s.vid, s.prid, s.sdt, s.sdts, s.edt, s.edts, s.sv, s.rt, s.un, s.qt, s.dtxt,
                       m.scid, m.tcid,
                       CASE WHEN m.dom IN ('Drug', 'Device', 'Procedure', 'Observation', 'Measurement') THEN m.dom ELSE 'Drug' END AS dom
                FROM _bma_stg s
                JOIN _bma_kmap m ON m.hk = s.hk""")

            if not route_domains:
                con.execute("UPDATE _bma_resolved SET tcid = CASE WHEN dom = 'Drug' THEN tcid ELSE 0 END, dom = 'Drug'")

            dom_counts = dict(con.execute("SELECT dom, count(*) FROM _bma_resolved GROUP BY 1").fetchall())
            out["unmapped_drug"] = int(fetchone(con.execute("SELECT count(*) FROM _bma_resolved WHERE dom = 'Drug' AND tcid = 0"))[0])

            targets = [
                ("Drug", "drug_exposure", {
                    "drug_exposure_id": "(SELECT coalesce(max(drug_exposure_id), 0) FROM drug_exposure) + row_number() OVER ()",
                    "person_id": "pid", "drug_concept_id": "tcid",
                    "drug_exposure_start_date": "sdt", "drug_exposure_start_datetime": "sdts",
                    "drug_exposure_end_date": "edt", "drug_exposure_end_datetime": "edts",
                    "drug_type_concept_id": str(TYPE_CONCEPT_MED_ADMIN), "quantity": "qt",
                    "route_concept_id": "0", "provider_id": "prid", "visit_occurrence_id": "vid",
                    "drug_source_value": "sv", "drug_source_concept_id": "scid",
                    "route_source_value": "rt", "dose_unit_source_value": "un",
                }),
                ("Device", "device_exposure", {
                    "device_exposure_id": "(SELECT coalesce(max(device_exposure_id), 0) FROM device_exposure) + row_number() OVER ()",
                    "person_id": "pid", "device_concept_id": "tcid",
                    "device_exposure_start_date": "sdt", "device_exposure_start_datetime": "sdts",
                    "device_exposure_end_date": "edt", "device_exposure_end_datetime": "edts",
                    "device_type_concept_id": str(TYPE_CONCEPT_MED_ADMIN), "quantity": "TRY_CAST(round(qt) AS INTEGER)",
                    "provider_id": "prid", "visit_occurrence_id": "vid",
                    "device_source_value": "sv", "device_source_concept_id": "scid",
                    "unit_concept_id": "0", "unit_source_value": "un", "unit_source_concept_id": "0",
                }),
                ("Procedure", "procedure_occurrence", {
                    "procedure_occurrence_id": "(SELECT coalesce(max(procedure_occurrence_id), 0) FROM procedure_occurrence) + row_number() OVER ()",
                    "person_id": "pid", "procedure_concept_id": "tcid",
                    "procedure_date": "sdt", "procedure_datetime": "sdts",
                    "procedure_end_date": "edt", "procedure_end_datetime": "edts",
                    "procedure_type_concept_id": str(TYPE_CONCEPT_MED_ADMIN), "modifier_concept_id": "0",
                    "quantity": "TRY_CAST(round(qt) AS INTEGER)", "provider_id": "prid", "visit_occurrence_id": "vid",
                    "procedure_source_value": "sv", "procedure_source_concept_id": "scid",
                }),
                ("Observation", "observation", {
                    "observation_id": "(SELECT coalesce(max(observation_id), 0) FROM observation) + row_number() OVER ()",
                    "person_id": "pid", "observation_concept_id": "tcid",
                    "observation_date": "sdt", "observation_datetime": "sdts",
                    "observation_type_concept_id": str(TYPE_CONCEPT_MED_ADMIN), "value_as_number": "CAST(NULL AS DOUBLE)",
                    "value_as_concept_id": "0", "provider_id": "prid", "visit_occurrence_id": "vid",
                    "observation_source_value": "sv", "observation_source_concept_id": "scid",
                    "unit_source_value": "un", "value_source_value": "dtxt", "obs_event_field_concept_id": "0",
                }),
                ("Measurement", "measurement", {
                    "measurement_id": "(SELECT coalesce(max(measurement_id), 0) FROM measurement) + row_number() OVER ()",
                    "person_id": "pid", "measurement_concept_id": "tcid",
                    "measurement_date": "sdt", "measurement_datetime": "sdts",
                    "measurement_type_concept_id": str(TYPE_CONCEPT_MED_ADMIN), "operator_concept_id": "0",
                    "value_as_number": "CAST(NULL AS DOUBLE)", "value_as_concept_id": "0", "unit_concept_id": "0",
                    "provider_id": "prid", "visit_occurrence_id": "vid",
                    "measurement_source_value": "sv", "measurement_source_concept_id": "scid",
                    "unit_source_value": "un", "unit_source_concept_id": "0", "value_source_value": "dtxt",
                    "meas_event_field_concept_id": "0",
                }),
            ]
            for dom, tbl, exprs in targets:
                n = int(dom_counts.get(dom, 0))
                if not n:
                    continue
                if tbl not in tables_lower:
                    # Fallback if optional domain table is absent in a minimal schema: route as unmapped drug
                    if dom != "Drug" and "drug_exposure" in tables_lower and not dry_run:
                        _insert_mapped_cols(con, "drug_exposure", targets[0][2], f"FROM _bma_resolved WHERE dom = '{dom}'")
                        out["drug_exposure"] += n
                    continue
                out[tbl] += n
                if not dry_run:
                    _insert_mapped_cols(con, tbl, exprs, f"FROM _bma_resolved WHERE dom = '{dom}'")
            return out
        finally:
            for t in ("_bma_pmap", "_bma_vmap", "_bma_prmap", "_bma_stg", "_bma_keys", "_bma_kmap", "_bma_resolved"):
                con.execute(f"DROP TABLE IF EXISTS {t}")


def repair_routed_med_admin_values(con, *, dry_run: bool = False) -> dict:
    """One-time repair for databases routed under 0.35.3 (0.36.0, M1): clears ``value_as_number`` on ``measurement`` and
    ``observation`` rows carrying ``type_concept_id`` = 38000180 (``Inpatient administration``), preserving the numeric dose text
    in ``value_source_value`` when ``value_source_value`` is empty. ``dry_run=True`` runs on a read-only connection."""
    tables_lower = {r[0].lower() for r in con.execute("SELECT table_name FROM duckdb_tables()").fetchall()}
    out = {"measurement_cleared": 0, "observation_cleared": 0, "total_cleared": 0}
    for tbl, type_col, key in (
        ("measurement", "measurement_type_concept_id", "measurement_cleared"),
        ("observation", "observation_type_concept_id", "observation_cleared"),
    ):
        if tbl not in tables_lower:
            continue
        cols = {r[0].lower() for r in con.execute(f"DESCRIBE {tbl}").fetchall()}
        if type_col not in cols or "value_as_number" not in cols:
            continue
        cond = f"{type_col} = {TYPE_CONCEPT_MED_ADMIN} AND value_as_number IS NOT NULL"
        n = int(fetchone(con.execute(f"SELECT count(*) FROM {tbl} WHERE {cond}"))[0])
        out[key] = n
        if n and not dry_run:
            if "value_source_value" in cols:
                con.execute(f"""
                    UPDATE {tbl}
                    SET value_source_value = COALESCE(NULLIF(trim(value_source_value), ''), regexp_replace(CAST(value_as_number AS VARCHAR), '\\.0$', '')),
                        value_as_number = NULL
                    WHERE {cond}
                """)
            else:
                con.execute(f"UPDATE {tbl} SET value_as_number = NULL WHERE {cond}")
    out["total_cleared"] = out["measurement_cleared"] + out["observation_cleared"]
    return out


def _find_raw_table_any(raw_dir, stem: str):
    """Finds ``<stem>.{parquet,csv,zip}`` case-insensitively in ``raw_dir``."""
    from pathlib import Path

    d = Path(os.fspath(raw_dir))
    if not d.is_dir():
        raise FileNotFoundError(f"Raw PCORnet directory not found: {raw_dir}")
    by_lower = {p.name.lower(): p for p in d.iterdir() if p.is_file()}
    for ext in (".parquet", ".csv", ".zip"):
        hit = by_lower.get(f"{stem.lower()}{ext}")
        if hit is not None:
            return hit
    return None


def backfill_all(con, raw_dir, *, dry_run: bool = True, supplemental_discharge=None, crosswalk=None,
                 start: str | None = None, end: str | None = None):
    """Runs the five post-build backfills in a fixed order and returns a summary DataFrame of changes (0.36.0, S1).

    Order:
      1. ``condition_concepts`` (:func:`backfill_condition_concepts`)
      2. ``drug_concepts`` (:func:`backfill_drug_concepts`)
      3. ``lab_values`` (:func:`omop_etl.lab_text.backfill_lab_values`)
      4. ``vital_tobacco`` (:func:`backfill_vital_tobacco`)
      5. ``med_admin_and_routing`` (:func:`backfill_med_admin` + :func:`route_drug_domains` + :func:`repair_routed_med_admin_values`)

    If ``supplemental_discharge`` is supplied (and ``dry_run=False``), :func:`backfill_discharge_status` runs first.
    ``dry_run=True`` (the default) writes nothing and works on a ``read_only=True`` connection."""
    import json as _json
    import pandas as pd
    from omop_etl.lab_text import backfill_lab_values

    rows: list[dict] = []
    if supplemental_discharge is not None:
        if dry_run:
            rows.append({"step": "discharge_status", "changes": 0, "source_file": os.path.basename(str(supplemental_discharge)),
                         "detail": _json.dumps({"note": "skipped in dry_run"})})
        else:
            r_dis = backfill_discharge_status(con, supplemental_discharge)
            rows.append({"step": "discharge_status", "changes": int(r_dis["source_filled"] + r_dis["concept_changed"]),
                         "source_file": os.path.basename(str(supplemental_discharge)), "detail": _json.dumps(r_dis)})

    # 1. Condition concepts
    r_cond = backfill_condition_concepts(con, dry_run=dry_run)
    rows.append({
        "step": "condition_concepts",
        "changes": int(r_cond["by_maps_to"] + r_cond["rows_added"]),
        "source_file": "",
        "detail": _json.dumps(r_cond),
    })

    # 2. Drug concepts
    r_drug = backfill_drug_concepts(con, dry_run=dry_run)
    drug_chg = int(r_drug["by_maps_to"] + r_drug["by_ingredient"] + r_drug["by_ndc"] + r_drug["by_rxnorm"] + r_drug["by_name"])
    rows.append({
        "step": "drug_concepts",
        "changes": drug_chg,
        "source_file": "",
        "detail": _json.dumps(r_drug),
    })

    # 3. Lab values
    lab_path = _find_raw_table_any(raw_dir, "lab_result_cm")
    if lab_path is not None:
        df_lab = backfill_lab_values(con, lab_path, start=start, end=end, dry_run=dry_run, crosswalk=crosswalk)
        lab_filled = int(df_lab["filled"].sum()) if len(df_lab) else 0
        lab_cens = int(df_lab["filled_censored"].sum()) if len(df_lab) else 0
        rows.append({
            "step": "lab_values",
            "changes": lab_filled,
            "source_file": lab_path.name,
            "detail": _json.dumps({"filled": lab_filled, "filled_censored": lab_cens}),
        })
    else:
        rows.append({"step": "lab_values", "changes": 0, "source_file": "(absent)", "detail": "{}"})

    # 4. VITAL.TOBACCO
    vital_path = _find_raw_table_any(raw_dir, "vital")
    if vital_path is not None:
        r_tob = backfill_vital_tobacco(con, vital_path, dry_run=dry_run, crosswalk=crosswalk)
        rows.append({
            "step": "vital_tobacco",
            "changes": int(r_tob["inserted"]),
            "source_file": vital_path.name,
            "detail": _json.dumps(r_tob),
        })
    else:
        rows.append({"step": "vital_tobacco", "changes": 0, "source_file": "(absent)", "detail": "{}"})

    # 5. MED_ADMIN + OMOP v5.4 domain routing + M1 dose repair
    med_path = _find_raw_table_any(raw_dir, "med_admin")
    r_med = (backfill_med_admin(con, med_path, dry_run=dry_run, crosswalk=crosswalk, route_domains=True)
             if med_path is not None else {"already_loaded": False, "drug_exposure": 0, "device_exposure": 0,
                                           "procedure_occurrence": 0, "observation": 0, "measurement": 0})
    r_route = route_drug_domains(con, dry_run=dry_run)
    r_rep = repair_routed_med_admin_values(con, dry_run=dry_run)
    med_loaded = sum(int(r_med.get(k, 0)) for k in ("drug_exposure", "device_exposure", "procedure_occurrence", "observation", "measurement"))
    rows.append({
        "step": "med_admin_and_routing",
        "changes": int(med_loaded + r_route["total_routed"] + r_rep["total_cleared"]),
        "source_file": med_path.name if med_path is not None else "(absent)",
        "detail": _json.dumps({"med_admin": r_med, "routed": r_route, "dose_repaired": r_rep}),
    })

    return pd.DataFrame(rows, columns=["step", "changes", "source_file", "detail"])


def load_visit_occurrence(con, source_dir, site_id=None, disambiguate_patids=False):
    path = find_source_file(source_dir, "encounter")
    if path is None:
        log.info("Skipping VISIT_OCCURRENCE - no encounter.csv found")
        return None

    prepare_source_view(
        con,
        "_temp_encounter",
        path,
        [
            "ENCOUNTERID", "PATID", "ENC_TYPE", "ADMIT_DATE", "ADMIT_TIME",
            "DISCHARGE_DATE", "DISCHARGE_TIME", "PROVIDERID", "FACILITYID", "DISCHARGE_STATUS"
        ],
    )

    patid_expr = _patid_with_site(site_id, disambiguate_patids)
    care_site_id_expr = str(int(site_id)) if site_id is not None else "NULL"

    run_insert(con, "VISIT_OCCURRENCE (from ENCOUNTER)", f"""
        INSERT INTO visit_occurrence
        SELECT
            ROW_NUMBER() OVER (ORDER BY src.ENCOUNTERID) + (SELECT COALESCE(MAX(visit_occurrence_id), 0) FROM visit_occurrence) AS visit_occurrence_id,
            COALESCE(p.person_id, pcornet_id({patid_expr})) AS person_id,
            CASE UPPER(TRIM(src.ENC_TYPE))
                WHEN 'IP' THEN 9201 -- Inpatient
                WHEN 'EI' THEN 262 -- Emergency Room and Inpatient Visit (PCORnet emergency-to-inpatient; an index stay with 9201)
                WHEN 'OS' THEN 581385 -- Observation Room (never an index inpatient stay; still counts as prior utilization)
                WHEN 'ED' THEN 9203 -- Emergency
                WHEN 'AV' THEN 9202 -- Outpatient
                WHEN 'OA' THEN 9202 -- Outpatient
                -- OT (other) and NI / UN fall through to 0: an encounter of unknown type is not an outpatient visit (0.34.0)
                WHEN 'TH' THEN 5083 -- Telehealth
                ELSE 0
            END AS visit_concept_id,
            parse_omop_date(src.ADMIT_DATE) AS visit_start_date,
            parse_omop_datetime(src.ADMIT_DATE, src.ADMIT_TIME) AS visit_start_datetime,
            COALESCE(parse_omop_date(src.DISCHARGE_DATE), parse_omop_date(src.ADMIT_DATE)) AS visit_end_date,
            parse_omop_datetime(COALESCE(src.DISCHARGE_DATE, src.ADMIT_DATE), src.DISCHARGE_TIME) AS visit_end_datetime,
            {TYPE_CONCEPT_EHR_ENCOUNTER} AS visit_type_concept_id,
            COALESCE(pr.provider_id, pcornet_id(src.PROVIDERID)) AS provider_id,
            COALESCE(cs.care_site_id, {care_site_id_expr}, pcornet_id(src.FACILITYID)) AS care_site_id,
            src.ENCOUNTERID AS visit_source_value,
            0 AS visit_source_concept_id,
            0 AS admitted_from_concept_id,
            NULL AS admitted_from_source_value,
            {discharge_status_case('src.DISCHARGE_STATUS')} AS discharged_to_concept_id,
            src.DISCHARGE_STATUS AS discharged_to_source_value,
            NULL AS preceding_visit_occurrence_id
        FROM _temp_encounter src
        LEFT JOIN person p
          ON p.person_source_value = {patid_expr}
        LEFT JOIN provider pr
          ON pr.provider_source_value = src.PROVIDERID
        LEFT JOIN care_site cs
          ON cs.care_site_source_value = src.FACILITYID
        WHERE src.ENCOUNTERID IS NOT NULL
          AND parse_omop_date(src.ADMIT_DATE) IS NOT NULL
        QUALIFY ROW_NUMBER() OVER (PARTITION BY src.ENCOUNTERID ORDER BY CAST(src AS VARCHAR)) = 1;
    """)
    audit = _audit_source_dates(con, "ENCOUNTER", "visit_occurrence", "_temp_encounter", "ENCOUNTERID", "parse_omop_date(src.ADMIT_DATE)")
    audit["end_date_from_admit"] = _audit_missing_discharge(con, patid_expr)
    con.execute("DROP VIEW IF EXISTS _temp_encounter;")

    try:
        unmapped_disch = con.execute("""
            SELECT discharged_to_source_value, COUNT(*) AS count
            FROM visit_occurrence
            WHERE discharged_to_concept_id = 0
              AND discharged_to_source_value IS NOT NULL
              AND TRIM(discharged_to_source_value) != ''
            GROUP BY discharged_to_source_value
            ORDER BY count DESC
            LIMIT 10;
        """).fetchall()
        if unmapped_disch:
            unmapped_str = ", ".join(f"'{r[0]}' (n={r[1]})" for r in unmapped_disch)
            log.info(f"Notice: Visit occurrence contains unmapped discharge statuses (concept_id = 0): {unmapped_str}")
    except Exception as _exc:
        _debug_log(__name__).debug("ignored: %s: %s", type(_exc).__name__, _exc)
    return audit


def load_condition_occurrence(con, source_dir, site_id=None, disambiguate_patids=False):
    path = find_source_file(source_dir, "diagnosis")
    if path is None:
        log.info("Skipping CONDITION_OCCURRENCE - no diagnosis.csv found")
        return None

    prepare_source_view(
        con,
        "_temp_diagnosis",
        path,
        ["DIAGNOSISID", "PATID", "DX_TYPE", "DX", "DX_DATE", "ADMIT_DATE", "PDX", "PROVIDERID", "ENCOUNTERID"],
    )

    patid_expr = _patid_with_site(site_id, disambiguate_patids)
    vo_sdt = "vo.visit_start_date" if "visit_start_date" in {r[0].lower() for r in con.execute("DESCRIBE visit_occurrence").fetchall()} else "CAST(NULL AS DATE)"

    con.execute("""CREATE OR REPLACE TEMP TABLE _dx_codes AS
        SELECT vocabulary_id, k, concept_id, standard_concept FROM (
            SELECT vocabulary_id, replace(upper(concept_code), '.', '') AS k, concept_id, standard_concept,
                   -- one concept per code without dots: a valid one before a deprecated one, then the lowest id
                   row_number() OVER (PARTITION BY vocabulary_id, replace(upper(concept_code), '.', '')
                                      ORDER BY (invalid_reason IS NULL) DESC, concept_id) AS rn
            FROM concept WHERE vocabulary_id IN ('ICD9CM', 'ICD10CM', 'SNOMED')) WHERE rn = 1""")
    run_insert(con, "CONDITION_OCCURRENCE (from DIAGNOSIS)", f"""
        INSERT INTO condition_occurrence
        SELECT
            ROW_NUMBER() OVER (ORDER BY src.DIAGNOSISID) + (SELECT COALESCE(MAX(condition_occurrence_id), 0) FROM condition_occurrence) AS condition_occurrence_id,
            COALESCE(p.person_id, pcornet_id({patid_expr})) AS person_id,
            COALESCE(
                stcm.target_concept_id,
                cr.concept_id_2,
                CASE WHEN COALESCE(c1.standard_concept, c2.standard_concept) = 'S' THEN COALESCE(c1.concept_id, c2.concept_id) ELSE 0 END,
                0
            ) AS condition_concept_id,
            COALESCE(parse_omop_date(COALESCE(src.DX_DATE, src.ADMIT_DATE)), {vo_sdt}) AS condition_start_date,
            COALESCE(parse_omop_datetime(COALESCE(src.DX_DATE, src.ADMIT_DATE), NULL), CAST({vo_sdt} AS TIMESTAMP)) AS condition_start_datetime,
            NULL AS condition_end_date,
            NULL AS condition_end_datetime,
            CASE UPPER(src.PDX) WHEN 'P' THEN {TYPE_CONCEPT_PRIMARY_DX} ELSE 0 END AS condition_type_concept_id,
            0 AS condition_status_concept_id,
            NULL AS stop_reason,
            COALESCE(pr.provider_id, pcornet_id(src.PROVIDERID)) AS provider_id,
            COALESCE(vo.visit_occurrence_id, pcornet_id(src.ENCOUNTERID)) AS visit_occurrence_id,
            NULL AS visit_detail_id,
            src.DX AS condition_source_value,
            COALESCE(c1.concept_id, c2.concept_id, 0) AS condition_source_concept_id,
            src.PDX AS condition_status_source_value
        FROM (
            SELECT *,
                -- an unknown DX_TYPE (missing, NI, UN, OT): the ICD revision in use on the diagnosis date (ICD-10-CM from 2015-10-01), then the other
                CASE UPPER(trim(coalesce(DX_TYPE, ''))) WHEN '09' THEN 'ICD9CM' WHEN '10' THEN 'ICD10CM' WHEN 'SM' THEN 'SNOMED'
                     ELSE CASE WHEN parse_omop_date(COALESCE(DX_DATE, ADMIT_DATE)) < DATE '2015-10-01' THEN 'ICD9CM' ELSE 'ICD10CM' END END AS dx_vocabulary_id,
                replace(upper(trim(DX)), '.', '') AS dx_key,
                CASE UPPER(trim(coalesce(DX_TYPE, ''))) WHEN '09' THEN 'ICD10CM' WHEN '10' THEN 'ICD9CM' WHEN 'SM' THEN NULL
                     ELSE CASE WHEN parse_omop_date(COALESCE(DX_DATE, ADMIT_DATE)) < DATE '2015-10-01' THEN 'ICD10CM' ELSE 'ICD9CM' END END AS dx_other_vocabulary_id
            FROM _temp_diagnosis
        ) src
        LEFT JOIN person p
          ON p.person_source_value = {patid_expr}
        LEFT JOIN provider pr
          ON pr.provider_source_value = src.PROVIDERID
        LEFT JOIN visit_occurrence vo
          ON vo.visit_source_value = src.ENCOUNTERID
        -- the code is looked up without its dots, and under the other ICD revision when DX_TYPE names the wrong one (a site's
        -- DX_TYPE was found unreliable, 0.34.1)
        LEFT JOIN _dx_codes c1
          ON c1.vocabulary_id = src.dx_vocabulary_id
         AND c1.k = src.dx_key
        LEFT JOIN _dx_codes c2
          ON c2.vocabulary_id = src.dx_other_vocabulary_id
         AND c2.k = src.dx_key
        LEFT JOIN @MAPS_TO@ cr
          ON cr.concept_id_1 = COALESCE(c1.concept_id, c2.concept_id)
        LEFT JOIN (
            SELECT source_vocabulary_id, source_code, MIN(target_concept_id) AS target_concept_id
            FROM source_to_concept_map
            WHERE (invalid_reason IS NULL OR invalid_reason = '')
              AND (valid_end_date IS NULL OR valid_end_date >= CURRENT_DATE)
            GROUP BY source_vocabulary_id, source_code
        ) stcm
          ON stcm.source_vocabulary_id = src.dx_vocabulary_id
         AND stcm.source_code = src.DX
        WHERE src.DIAGNOSISID IS NOT NULL
          AND COALESCE(parse_omop_date(COALESCE(src.DX_DATE, src.ADMIT_DATE)), {vo_sdt}) IS NOT NULL
        QUALIFY ROW_NUMBER() OVER (PARTITION BY src.DIAGNOSISID ORDER BY CAST(src AS VARCHAR)) = 1;
    """)
    audit = _audit_source_dates(
        con, "DIAGNOSIS", "condition_occurrence", "_temp_diagnosis", "DIAGNOSISID",
        "parse_omop_date(src.DX_DATE)",
        [("ADMIT_DATE", "parse_omop_date(src.ADMIT_DATE)"), ("visit_start_date", vo_sdt)],
        join_visit=True, vo_sdt=vo_sdt,
    )
    con.execute("DROP VIEW IF EXISTS _temp_diagnosis;")
    con.execute("DROP TABLE IF EXISTS _dx_codes;")
    return audit


#: PCORnet PROCEDURES.PX_TYPE -> OMOP vocabulary (null-code audit, 2026-12-14). PCORnet writes CPT and HCPCS codes as one type,
#: CH; before, CH matched no vocabulary and every such procedure got concept 0. A CH code starting with a digit is CPT4 (CPT
#: codes are 5 characters, the first a digit), one starting with a letter is HCPCS level II. The type is compared trimmed, upper
#: case, and a 1-digit type is zero-padded ('9' -> '09'). NI, UN, OT and other types (11 ICD-11-PCS, LC, ND, RE) keep their
#: text, which names no vocabulary, so they stay concept 0.
PX_VOCABULARY_SQL = """CASE lpad(upper(trim(PX_TYPE)), 2, '0')
                    WHEN '01' THEN 'CPT4'
                    WHEN '02' THEN 'HCPCS'
                    WHEN '09' THEN 'ICD9Proc'
                    WHEN '10' THEN 'ICD10PCS'
                    WHEN 'CH' THEN CASE WHEN regexp_matches(trim(PX), '^[0-9]') THEN 'CPT4' ELSE 'HCPCS' END
                    ELSE PX_TYPE
                END"""


def load_procedure_occurrence(con, source_dir, site_id=None, disambiguate_patids=False):
    path = find_source_file(source_dir, "procedures")
    if path is None:
        log.info("Skipping PROCEDURE_OCCURRENCE - no procedures.csv found")
        return None

    prepare_source_view(
        con,
        "_temp_procedures",
        path,
        ["PROCEDURESID", "PATID", "PX_TYPE", "PX", "PX_DATE", "ADMIT_DATE", "PROVIDERID", "ENCOUNTERID"],
    )

    patid_expr = _patid_with_site(site_id, disambiguate_patids)
    vo_sdt = "vo.visit_start_date" if "visit_start_date" in {r[0].lower() for r in con.execute("DESCRIBE visit_occurrence").fetchall()} else "CAST(NULL AS DATE)"

    run_insert(con, "PROCEDURE_OCCURRENCE (from PROCEDURES)", f"""
        INSERT INTO procedure_occurrence
        SELECT
            ROW_NUMBER() OVER (ORDER BY src.PROCEDURESID) + (SELECT COALESCE(MAX(procedure_occurrence_id), 0) FROM procedure_occurrence) AS procedure_occurrence_id,
            COALESCE(p.person_id, pcornet_id({patid_expr})) AS person_id,
            COALESCE(
                stcm.target_concept_id,
                cr.concept_id_2,
                CASE WHEN c.standard_concept = 'S' THEN c.concept_id ELSE 0 END,
                0
            ) AS procedure_concept_id,
            COALESCE(parse_omop_date(COALESCE(src.PX_DATE, src.ADMIT_DATE)), {vo_sdt}) AS procedure_date,
            COALESCE(parse_omop_datetime(COALESCE(src.PX_DATE, src.ADMIT_DATE), NULL), CAST({vo_sdt} AS TIMESTAMP)) AS procedure_datetime,
            NULL AS procedure_end_date,
            NULL AS procedure_end_datetime,
            {TYPE_CONCEPT_EHR_PROCEDURE} AS procedure_type_concept_id,
            0 AS modifier_concept_id,
            NULL AS quantity,
            COALESCE(pr.provider_id, pcornet_id(src.PROVIDERID)) AS provider_id,
            COALESCE(vo.visit_occurrence_id, pcornet_id(src.ENCOUNTERID)) AS visit_occurrence_id,
            NULL AS visit_detail_id,
            src.PX AS procedure_source_value,
            COALESCE(c.concept_id, 0) AS procedure_source_concept_id,
            NULL AS modifier_source_value
        FROM (
            SELECT *,
                {PX_VOCABULARY_SQL} AS px_vocabulary_id
            FROM _temp_procedures
        ) src
        LEFT JOIN person p
          ON p.person_source_value = {patid_expr}
        LEFT JOIN provider pr
          ON pr.provider_source_value = src.PROVIDERID
        LEFT JOIN visit_occurrence vo
          ON vo.visit_source_value = src.ENCOUNTERID
        LEFT JOIN concept c
          ON c.vocabulary_id = src.px_vocabulary_id
         AND c.concept_code = src.PX
        LEFT JOIN @MAPS_TO@ cr
          ON cr.concept_id_1 = c.concept_id
        LEFT JOIN (
            SELECT source_vocabulary_id, source_code, MIN(target_concept_id) AS target_concept_id
            FROM source_to_concept_map
            WHERE (invalid_reason IS NULL OR invalid_reason = '')
              AND (valid_end_date IS NULL OR valid_end_date >= CURRENT_DATE)
            GROUP BY source_vocabulary_id, source_code
        ) stcm
          ON stcm.source_vocabulary_id = src.px_vocabulary_id
         AND stcm.source_code = src.PX
        WHERE src.PROCEDURESID IS NOT NULL
          AND COALESCE(parse_omop_date(COALESCE(src.PX_DATE, src.ADMIT_DATE)), {vo_sdt}) IS NOT NULL
        QUALIFY ROW_NUMBER() OVER (PARTITION BY src.PROCEDURESID ORDER BY CAST(src AS VARCHAR)) = 1;
    """)
    audit = _audit_source_dates(
        con, "PROCEDURES", "procedure_occurrence", "_temp_procedures", "PROCEDURESID",
        "parse_omop_date(src.PX_DATE)",
        [("ADMIT_DATE", "parse_omop_date(src.ADMIT_DATE)"), ("visit_start_date", vo_sdt)],
        join_visit=True, vo_sdt=vo_sdt,
    )
    con.execute("DROP VIEW IF EXISTS _temp_procedures;")
    return audit


#: The 5-digit ZIP of an address row (0.34.1): ADDRESS_ZIP5, else the first 5 digits of ADDRESS_ZIP9. A ZIP read as a number lost its
#: leading zeros, so a 3- or 4-digit ZIP5 is left-padded with zeros (and an 8-digit ZIP9 to 9 digits). Before, such rows had no ZIP.
ZIP5_SQL = """CASE WHEN regexp_matches(NULLIF(TRIM(CAST(src.ADDRESS_ZIP5 AS VARCHAR)), ''), '^[0-9]{5}') THEN substr(NULLIF(TRIM(CAST(src.ADDRESS_ZIP5 AS VARCHAR)), ''), 1, 5) WHEN regexp_matches(NULLIF(TRIM(CAST(src.ADDRESS_ZIP5 AS VARCHAR)), ''), '^[0-9]{3,4}$') THEN lpad(NULLIF(TRIM(CAST(src.ADDRESS_ZIP5 AS VARCHAR)), ''), 5, '0') WHEN regexp_matches(NULLIF(TRIM(CAST(src.ADDRESS_ZIP9 AS VARCHAR)), ''), '^[0-9]{5}([^0-9]|$)') OR regexp_matches(NULLIF(TRIM(CAST(src.ADDRESS_ZIP9 AS VARCHAR)), ''), '^[0-9]{9}$') THEN substr(NULLIF(TRIM(CAST(src.ADDRESS_ZIP9 AS VARCHAR)), ''), 1, 5) WHEN regexp_matches(NULLIF(TRIM(CAST(src.ADDRESS_ZIP9 AS VARCHAR)), ''), '^[0-9]{8}$') THEN substr(lpad(NULLIF(TRIM(CAST(src.ADDRESS_ZIP9 AS VARCHAR)), ''), 9, '0'), 1, 5) END"""

#: The lab value as a number (0.34.0). RESULT_NUM first, as before; then RESULT_NUM with thousands separators or a leading operator
#: removed ("1,200", "<0.01"); then RAW_RESULT when it is only a number with an optional leading operator. A text result ("positive",
#: "7.5 H") stays NULL. The original text is kept in value_source_value.
LAB_VALUE_SQL = """COALESCE(
                TRY_CAST(src.RESULT_NUM AS DOUBLE),
                TRY_CAST(regexp_replace(trim(src.RESULT_NUM), '^[<>= ]+|,', '', 'g') AS DOUBLE),
                TRY_CAST(regexp_replace(trim(src.RAW_RESULT), '^[<>= ]+|,', '', 'g') AS DOUBLE))"""


#: The operator of a censored lab value (0.35.2): "<0.01" is stored as 0.01 with operator_concept_id 4171756 ("<"), so the number
#: is no longer read as an exact value. OMOP "Meas Value Operator" concepts; 0 when the text has no leading operator.
LAB_OPERATOR_SQL = """CASE regexp_extract(COALESCE(NULLIF(trim(src.RESULT_NUM), ''), trim(src.RAW_RESULT)), '^(<=|>=|=<|=>|<|>|=)', 1)
                WHEN '<' THEN 4171756 WHEN '<=' THEN 4171754 WHEN '=<' THEN 4171754 WHEN '>' THEN 4172704 WHEN '>=' THEN 4171755
                WHEN '=>' THEN 4171755 WHEN '=' THEN 4172703 ELSE 0 END"""


#: RESULT_UNIT -> UCUM unit concept (0.50.0). UCUM is case-sensitive (g gram / G gauss, s second / S siemens), so the unit
#: is matched to a UCUM concept_code exactly; only when that fails is it looked up, upper-cased, in the reviewed spelling
#: table inst/extdata/lab_mappings/ucum_unit_variants.csv (MG/DL -> mg/dL). Nothing else is case-folded. Units with no
#: concept stay 0; unit_source_value keeps the text either way.
LAB_UNIT_JOIN_SQL = """LEFT JOIN (
            SELECT concept_code AS k, MIN(concept_id) AS concept_id FROM concept
            WHERE vocabulary_id = 'UCUM' AND invalid_reason IS NULL GROUP BY concept_code
        ) uc_exact ON uc_exact.k = trim(src.RESULT_UNIT)
        LEFT JOIN _lab_ucum_variants uv ON uv.source_unit = upper(trim(src.RESULT_UNIT))
        LEFT JOIN (
            SELECT concept_code AS k, MIN(concept_id) AS concept_id FROM concept
            WHERE vocabulary_id = 'UCUM' AND invalid_reason IS NULL GROUP BY concept_code
        ) uc_var ON uc_var.k = uv.ucum_code"""

#: The text looked up for a qualitative result (null-code audit, 2026-12-14): RESULT_QUAL, or RAW_RESULT when RESULT_QUAL is
#: blank or a PCORnet null code (NI, UN, OT). Some extracts write the result word only in RAW_RESULT with RESULT_QUAL = NI;
#: before, those rows got no concept although the reviewed table knows the word (``migrate_database`` already read it there).
LAB_QUAL_KEY_SQL = ("CASE WHEN upper(trim(coalesce(src.RESULT_QUAL, ''))) IN ('', 'NI', 'UN', 'OT') "
                    "THEN upper(trim(src.RAW_RESULT)) ELSE upper(trim(src.RESULT_QUAL)) END")

#: RESULT_QUAL -> standard SNOMED Meas Value concept through the reviewed table
#: inst/extdata/lab_mappings/result_qual_values.csv (POSITIVE -> "Positive", NOT DETECTED -> "Not detected"), resolved by
#: exact concept name in the loaded vocabulary (0.50.0). NI / UN / OT and unlisted values stay 0. ``{key}`` is the text looked
#: up: :data:`LAB_QUAL_KEY_SQL` in the loader.
LAB_QUAL_JOIN_TEMPLATE = """LEFT JOIN _lab_qual_values qmap ON qmap.source_value = {key}
        LEFT JOIN (
            SELECT concept_name AS k, MIN(concept_id) AS concept_id FROM concept
            WHERE domain_id = 'Meas Value' AND vocabulary_id = 'SNOMED' AND standard_concept = 'S' AND invalid_reason IS NULL
            GROUP BY concept_name
        ) qv ON qv.k = qmap.meas_value_name"""
LAB_QUAL_JOIN_SQL = LAB_QUAL_JOIN_TEMPLATE.format(key=LAB_QUAL_KEY_SQL)

#: Unit texts that are PCORnet null codes, not units (compared trimmed, upper case). They map to no UCUM concept and are
#: counted apart from real units with no concept in the lab mapping audit.
LAB_NULL_UNIT_CODES: tuple[str, ...] = ("NI", "UN", "OT")

LAB_UNIT_CONCEPT_SQL = "COALESCE(uc_exact.concept_id, uc_var.concept_id, 0)"


def _load_lab_mapping_tables(con):
    """The reviewed lab spelling tables (inst/extdata/lab_mappings) as temp tables for LAB_UNIT_JOIN_SQL / LAB_QUAL_JOIN_SQL."""
    for table, name in (("_lab_ucum_variants", "ucum_unit_variants.csv"), ("_lab_qual_values", "result_qual_values.csv")):
        path = _resource_path("extdata", "lab_mappings", name).replace("'", "''")
        con.execute(f"CREATE OR REPLACE TEMP TABLE {table} AS SELECT * FROM read_csv('{path}', header = true, all_varchar = true, "
                    "delim = ',', quote = '\"')")


def _audit_lab_mapping(con, first_id):
    """Lab rows (measurement_id > ``first_id``) whose unit or qualitative result mapped to no concept, with the most common
    source values (unit strings and result words only; no patient data). Printed, and returned for the date audit."""
    null_units = ", ".join(f"'{c}'" for c in LAB_NULL_UNIT_CODES)
    real_unit = (f"NULLIF(trim(unit_source_value), '') IS NOT NULL AND upper(trim(unit_source_value)) NOT IN ({null_units})")
    unit = con.execute(f"""
        SELECT unit_source_value, COUNT(*) AS n FROM measurement
        WHERE measurement_id > {int(first_id)} AND unit_concept_id = 0 AND {real_unit}
        GROUP BY 1 ORDER BY n DESC, 1 LIMIT 10""").fetchall()
    n_unit = fetchone(con.execute(f"""
        SELECT COUNT(*) FROM measurement WHERE measurement_id > {int(first_id)} AND unit_concept_id = 0
          AND {real_unit}"""))[0]
    # a unit written as a PCORnet null code (NI, UN, OT) is no unit: counted apart, not as an unmapped spelling (null-code audit)
    n_null_unit = fetchone(con.execute(f"""
        SELECT COUNT(*) FROM measurement WHERE measurement_id > {int(first_id)}
          AND upper(trim(unit_source_value)) IN ({null_units})"""))[0]
    qual = con.execute(f"""
        SELECT upper(trim(value_source_value)), COUNT(*) AS n FROM measurement
        WHERE measurement_id > {int(first_id)} AND value_as_concept_id = 0 AND value_as_number IS NULL
          AND NULLIF(trim(value_source_value), '') IS NOT NULL
          AND upper(trim(value_source_value)) NOT IN ('NI', 'UN', 'OT')
        GROUP BY 1 ORDER BY n DESC, 1 LIMIT 10""").fetchall()
    n_qual = fetchone(con.execute(f"""
        SELECT COUNT(*) FROM measurement WHERE measurement_id > {int(first_id)} AND value_as_concept_id = 0
          AND value_as_number IS NULL AND NULLIF(trim(value_source_value), '') IS NOT NULL
          AND upper(trim(value_source_value)) NOT IN ('NI', 'UN', 'OT')"""))[0]
    out = {"unit_unmapped": int(n_unit or 0), "unit_unmapped_top": {str(k): int(v) for k, v in unit},
           "unit_null_code": int(n_null_unit or 0),
           "result_unmapped": int(n_qual or 0), "result_unmapped_top": {str(k): int(v) for k, v in qual}}
    if out["unit_unmapped"]:
        log.info(f"  -> [LAB_RESULT_CM] {out['unit_unmapped']} row(s) have a unit with no UCUM concept (most common: "
                 + ", ".join(f"{k}={v}" for k, v in out["unit_unmapped_top"].items()) + ")")
    if out["unit_null_code"]:
        log.info(f"  -> [LAB_RESULT_CM] {out['unit_null_code']} row(s) have NI, UN or OT as their unit (read as no unit)")
    if out["result_unmapped"]:
        log.info(f"  -> [LAB_RESULT_CM] {out['result_unmapped']} row(s) have a non-numeric result with no Meas Value concept "
                 "(most common: " + ", ".join(f"{k}={v}" for k, v in out["result_unmapped_top"].items()) + ")")
    return out


def load_measurement(con, source_dir, site_id=None, disambiguate_patids=False):
    path = find_source_file(source_dir, "lab_result_cm")
    if path is None:
        log.info("Skipping MEASUREMENT - no lab_result_cm.csv found")
        return None

    prepare_source_view(
        con,
        "_temp_lab_result",
        path,
        [
            "LAB_RESULT_CM_ID", "PATID", "LAB_LOINC", "RESULT_DATE", "RESULT_TIME",
            "RESULT_NUM", "RESULT_UNIT", "PROVIDERID", "ENCOUNTERID", "RAW_LAB_NAME", "RAW_LAB_CODE",
            "SPECIMEN_DATE", "SPECIMEN_TIME", "LAB_ORDER_DATE", "RAW_RESULT", "RESULT_QUAL"
        ],
    )

    patid_expr = _patid_with_site(site_id, disambiguate_patids)
    _load_lab_mapping_tables(con)
    first_id = fetchone(con.execute("SELECT COALESCE(MAX(measurement_id), 0) FROM measurement"))[0]

    run_insert(con, "MEASUREMENT (from LAB_RESULT_CM)", f"""
        INSERT INTO measurement
        SELECT
            ROW_NUMBER() OVER (ORDER BY src.LAB_RESULT_CM_ID) + (SELECT COALESCE(MAX(measurement_id), 0) FROM measurement) AS measurement_id,
            COALESCE(p.person_id, pcornet_id({patid_expr})) AS person_id,
            COALESCE(
                stcm.target_concept_id,
                cr.concept_id_2,
                CASE WHEN c.standard_concept = 'S' THEN c.concept_id ELSE 0 END,
                0
            ) AS measurement_concept_id,
            COALESCE(parse_omop_date(src.RESULT_DATE), parse_omop_date(src.SPECIMEN_DATE),
                     parse_omop_date(src.LAB_ORDER_DATE)) AS measurement_date,
            COALESCE(parse_omop_datetime(src.RESULT_DATE, src.RESULT_TIME),
                     parse_omop_datetime(src.SPECIMEN_DATE, src.SPECIMEN_TIME),
                     parse_omop_datetime(src.LAB_ORDER_DATE, NULL)) AS measurement_datetime,
            src.RESULT_TIME AS measurement_time,
            {TYPE_CONCEPT_EHR_MEASUREMENT} AS measurement_type_concept_id,
            {LAB_OPERATOR_SQL} AS operator_concept_id,
            {LAB_VALUE_SQL} AS value_as_number,
            COALESCE(qv.concept_id, 0) AS value_as_concept_id,
            {LAB_UNIT_CONCEPT_SQL} AS unit_concept_id,
            NULL AS range_low,
            NULL AS range_high,
            COALESCE(pr.provider_id, pcornet_id(src.PROVIDERID)) AS provider_id,
            COALESCE(vo.visit_occurrence_id, pcornet_id(src.ENCOUNTERID)) AS visit_occurrence_id,
            NULL AS visit_detail_id,
            COALESCE(src.LAB_LOINC, src.RAW_LAB_NAME, src.RAW_LAB_CODE) AS measurement_source_value,
            COALESCE(c.concept_id, 0) AS measurement_source_concept_id,
            src.RESULT_UNIT AS unit_source_value,
            {LAB_UNIT_CONCEPT_SQL} AS unit_source_concept_id,
            COALESCE(src.RESULT_NUM, src.RAW_RESULT, src.RESULT_QUAL) AS value_source_value,
            NULL AS measurement_event_id,
            0 AS meas_event_field_concept_id
        FROM _temp_lab_result src
        LEFT JOIN person p
          ON p.person_source_value = {patid_expr}
        LEFT JOIN provider pr
          ON pr.provider_source_value = src.PROVIDERID
        LEFT JOIN visit_occurrence vo
          ON vo.visit_source_value = src.ENCOUNTERID
        LEFT JOIN concept c
          ON c.vocabulary_id = 'LOINC'
         AND c.concept_code = src.LAB_LOINC
        LEFT JOIN @MAPS_TO@ cr
          ON cr.concept_id_1 = c.concept_id
        LEFT JOIN (
            SELECT source_code, MIN(target_concept_id) AS target_concept_id
            FROM source_to_concept_map
            WHERE source_vocabulary_id = 'LOINC'
              AND (invalid_reason IS NULL OR invalid_reason = '')
              AND (valid_end_date IS NULL OR valid_end_date >= CURRENT_DATE)
            GROUP BY source_code
        ) stcm
          ON stcm.source_code = src.LAB_LOINC
        {LAB_UNIT_JOIN_SQL}
        {LAB_QUAL_JOIN_SQL}
        WHERE src.LAB_RESULT_CM_ID IS NOT NULL
          AND COALESCE(parse_omop_date(src.RESULT_DATE), parse_omop_date(src.SPECIMEN_DATE),
                       parse_omop_date(src.LAB_ORDER_DATE)) IS NOT NULL
        QUALIFY ROW_NUMBER() OVER (PARTITION BY src.LAB_RESULT_CM_ID ORDER BY CAST(src AS VARCHAR)) = 1;
    """)
    audit = _audit_source_dates(
        con, "LAB_RESULT_CM", "measurement", "_temp_lab_result", "LAB_RESULT_CM_ID",
        "parse_omop_date(src.RESULT_DATE)",
        [("SPECIMEN_DATE", "parse_omop_date(src.SPECIMEN_DATE)"), ("LAB_ORDER_DATE", "parse_omop_date(src.LAB_ORDER_DATE)")],
    )
    audit["concept_mapping"] = _audit_lab_mapping(con, first_id)
    con.execute("DROP VIEW IF EXISTS _temp_lab_result;")
    con.execute("DROP TABLE IF EXISTS _lab_ucum_variants; DROP TABLE IF EXISTS _lab_qual_values;")
    return audit


#: PCORnet VITAL column -> (LOINC code, standard OMOP concept used when the vocabulary tables cannot resolve the LOINC code,
#: UCUM unit string, unit concept). 3004249 = systolic BP, 3012888 = diastolic BP (OMOP CDM v5.4 standard concepts).
VITAL_ANALYTES = {
    "HT": ("8302-2", 3036277, "[in_us]", 9326),
    "WT": ("29463-7", 3025315, "[lb_av]", 8739),
    "BMI": ("39156-5", 3038553, "kg/m2", 9531),
    "SYSTOLIC": ("8480-6", 3004249, "mm[Hg]", 8876),
    "DIASTOLIC": ("8462-4", 3012888, "mm[Hg]", 8876),
}
#: Physiologic limits in the units PCORnet stores (inches, pounds, kg/m2, mm Hg) for ``load_vital(plausible_ranges=True)``.
DEFAULT_VITAL_RANGES = {"HT": (10, 100), "WT": (1, 1500), "BMI": (5, 200), "SYSTOLIC": (40, 300), "DIASTOLIC": (20, 200)}


def load_vital(con, source_dir, site_id=None, disambiguate_patids=False, derive_bmi=True, plausible_ranges=None):
    """Loads PCORnet ``vital.csv`` into ``measurement`` (height, weight, BMI, systolic and diastolic BP) and ``observation`` (smoking).

    Each analyte becomes a standard LOINC-based concept: the vocabulary lookup (source_to_concept_map, then 'Maps to', then a
    standard LOINC concept) is tried first, and when it finds nothing - an ETL run before the vocabulary is loaded, or a
    trimmed vocabulary - the fixed OMOP concept in :data:`VITAL_ANALYTES` is used (3004249 systolic BP, 3012888 diastolic BP,
    3036277 height, 3025315 weight, 3038553 BMI), never 0.

    ``derive_bmi`` (default True) adds a BMI measurement (703 x lb / in^2) for rows that have height and weight but no BMI.
    ``plausible_ranges`` (``True`` for :data:`DEFAULT_VITAL_RANGES`, or ``{"SYSTOLIC": (40, 300), ...}``) drops values outside
    the range instead of loading them; the counts are returned. Zero and negative values are always dropped.

    Returns ``{"rows_loaded": {analyte: n}, "rows_dropped_implausible": {analyte: n}}`` (empty when there is no vital file).
    """
    path = find_source_file(source_dir, "vital")
    if path is None:
        log.info("Skipping VITAL - no vital.csv found (optional table)")
        return {"rows_loaded": {}, "rows_dropped_implausible": {}, "dropped_undated": 0, "date_audit": None}
    ranges = dict(DEFAULT_VITAL_RANGES) if plausible_ranges is True else dict(plausible_ranges or {})
    summary = {"rows_loaded": {}, "rows_dropped_implausible": {}, "dropped_undated": 0, "date_audit": None}

    prepare_source_view(
        con,
        "_temp_vital",
        path,
        [
            "VITALID", "PATID", "ENCOUNTERID", "MEASURE_DATE", "MEASURE_TIME",
            "VITAL_SOURCE", "HT", "WT", "ORIGINAL_BMI", "BMI", "SYSTOLIC", "DIASTOLIC", "SMOKING", "TOBACCO"
        ],
    )

    patid_expr = _patid_with_site(site_id, disambiguate_patids)

    # Staged, single-analyte inserts (FR-C5) avoid DuckDB memory access violations
    # on massive vital files by avoiding a single massive 5-way UNION ALL with sort.
    bmi_col = "TRY_CAST(COALESCE(ORIGINAL_BMI, BMI) AS DOUBLE)"
    ht_col, wt_col = "TRY_CAST(HT AS DOUBLE)", "TRY_CAST(WT AS DOUBLE)"
    stages = [(tag, tag, f"TRY_CAST({tag} AS DOUBLE)") for tag in ("HT", "WT")]
    stages.append(("BMI", "BMI", bmi_col))
    stages += [(tag, tag, f"TRY_CAST({tag} AS DOUBLE)") for tag in ("SYSTOLIC", "DIASTOLIC")]
    if derive_bmi:
        stages.append(("BMI_DERIVED", "BMI", f"ROUND(703.0 * {wt_col} / ({ht_col} * {ht_col}), 2)"))
    for tag, analyte, val_expr in stages:
        loinc_code, fallback_cid, unit_str, unit_cid = VITAL_ANALYTES[analyte]
        where_cond = f"{val_expr} IS NOT NULL AND {val_expr} > 0"
        if tag == "BMI_DERIVED":
            where_cond = f"{bmi_col} IS NULL AND {ht_col} > 0 AND {wt_col} > 0"
        if analyte in ranges:
            lo, hi = ranges[analyte]
            bad = fetchone(con.execute(f"SELECT COUNT(*) FROM _temp_vital WHERE {where_cond} AND NOT ({val_expr} BETWEEN {float(lo)} AND {float(hi)})"))[0]
            summary["rows_dropped_implausible"][tag] = int(bad)
            where_cond += f" AND {val_expr} BETWEEN {float(lo)} AND {float(hi)}"
        before = fetchone(con.execute("SELECT COUNT(*) FROM measurement"))[0]
        run_insert(con, f"MEASUREMENT (from VITAL - {tag})", f"""
            INSERT INTO measurement
            SELECT
                ROW_NUMBER() OVER () + (SELECT COALESCE(MAX(measurement_id), 0) FROM measurement) AS measurement_id,
                COALESCE(p.person_id, pcornet_id({patid_expr})) AS person_id,
                COALESCE(
                    NULLIF(COALESCE(
                        stcm.target_concept_id,
                        cr.concept_id_2,
                        CASE WHEN c.standard_concept = 'S' THEN c.concept_id ELSE 0 END
                    ), 0),
                    {fallback_cid}
                ) AS measurement_concept_id,
                parse_omop_date(src.MEASURE_DATE) AS measurement_date,
                parse_omop_datetime(src.MEASURE_DATE, src.MEASURE_TIME) AS measurement_datetime,
                src.MEASURE_TIME AS measurement_time,
                {TYPE_CONCEPT_EHR_MEASUREMENT} AS measurement_type_concept_id,
                0 AS operator_concept_id,
                {val_expr} AS value_as_number,
                0 AS value_as_concept_id,
                {unit_cid} AS unit_concept_id,
                NULL AS range_low,
                NULL AS range_high,
                NULL AS provider_id,
                COALESCE(vo.visit_occurrence_id, pcornet_id(src.ENCOUNTERID)) AS visit_occurrence_id,
                NULL AS visit_detail_id,
                '{loinc_code}' AS measurement_source_value,
                COALESCE(c.concept_id, 0) AS measurement_source_concept_id,
                '{unit_str}' AS unit_source_value,
                {unit_cid} AS unit_source_concept_id,
                CAST({val_expr} AS VARCHAR) AS value_source_value,
                NULL AS measurement_event_id,
                0 AS meas_event_field_concept_id
            FROM _temp_vital src
            LEFT JOIN person p
              ON p.person_source_value = {patid_expr}
            LEFT JOIN visit_occurrence vo
              ON vo.visit_source_value = src.ENCOUNTERID
            LEFT JOIN concept c
              ON c.vocabulary_id = 'LOINC'
             AND c.concept_code = '{loinc_code}'
            LEFT JOIN @MAPS_TO@ cr
              ON cr.concept_id_1 = c.concept_id
            LEFT JOIN (
                SELECT source_code, MIN(target_concept_id) AS target_concept_id
                FROM source_to_concept_map
                WHERE source_vocabulary_id = 'LOINC'
                  AND (invalid_reason IS NULL OR invalid_reason = '')
                  AND (valid_end_date IS NULL OR valid_end_date >= CURRENT_DATE)
                GROUP BY source_code
            ) stcm
              ON stcm.source_code = '{loinc_code}'
            WHERE {where_cond}
              AND parse_omop_date(src.MEASURE_DATE) IS NOT NULL
            QUALIFY ROW_NUMBER() OVER (PARTITION BY src.VITALID, '{tag}' ORDER BY CAST(src AS VARCHAR)) = 1;
        """)
        summary["rows_loaded"][tag] = int(fetchone(con.execute("SELECT COUNT(*) FROM measurement"))[0]) - int(before)
    # PCORnet VITAL.SMOKING -> OBSERVATION "Tobacco smoking status" (LOINC 72166-2, concept 43054909) with the
    # matching LOINC answer concept in value_as_concept_id. NI/UN/OT and unrecognized codes carry no status. When SMOKING has no
    # status, VITAL.TOBACCO is used (0.34.1; the legacy study read it): 01 current user -> "smoker, current status unknown",
    # 02 never -> never smoker, 03 quit / former -> former smoker; value_source_value then reads "TOBACCO <code>".
    run_insert(con, "OBSERVATION (smoking status from VITAL)", f"""
        INSERT INTO observation
        SELECT
            ROW_NUMBER() OVER (ORDER BY src.VITALID) + (SELECT COALESCE(MAX(observation_id), 0) FROM observation) AS observation_id,
            COALESCE(p.person_id, pcornet_id({patid_expr})) AS person_id,
            {CONCEPT_TOBACCO_SMOKING_STATUS} AS observation_concept_id,
            parse_omop_date(src.MEASURE_DATE) AS observation_date,
            parse_omop_datetime(src.MEASURE_DATE, src.MEASURE_TIME) AS observation_datetime,
            {TYPE_CONCEPT_EHR_MEASUREMENT} AS observation_type_concept_id,
            NULL AS value_as_number,
            NULL AS value_as_string,
            sm.value_concept_id AS value_as_concept_id,
            NULL AS qualifier_concept_id,
            NULL AS unit_concept_id,
            NULL AS provider_id,
            COALESCE(vo.visit_occurrence_id, pcornet_id(src.ENCOUNTERID)) AS visit_occurrence_id,
            NULL AS visit_detail_id,
            '72166-2' AS observation_source_value,
            0 AS observation_source_concept_id,
            NULL AS unit_source_value,
            NULL AS qualifier_source_value,
            CASE WHEN LPAD(TRIM(src.SMOKING), 2, '0') IN ('01', '02', '03', '04', '05', '06', '07', '08') THEN src.SMOKING ELSE 'TOBACCO ' || TRIM(src.TOBACCO) END AS value_source_value,
            NULL AS observation_event_id,
            0 AS obs_event_field_concept_id
        FROM _temp_vital src
        JOIN (VALUES ('01', 45881517), ('02', 45884037), ('03', 45883458), ('04', 45879404), ('05', 45881518), ('06', 45885135), ('07', 45884038), ('08', 45878118)) sm(code, value_concept_id)
          ON sm.code = CASE WHEN LPAD(TRIM(src.SMOKING), 2, '0') IN ('01', '02', '03', '04', '05', '06', '07', '08') THEN LPAD(TRIM(src.SMOKING), 2, '0') ELSE CASE LPAD(TRIM(src.TOBACCO), 2, '0') WHEN '01' THEN '05' WHEN '02' THEN '04' WHEN '03' THEN '03' END END
        LEFT JOIN person p
          ON p.person_source_value = {patid_expr}
        LEFT JOIN visit_occurrence vo
          ON vo.visit_source_value = src.ENCOUNTERID
        WHERE src.VITALID IS NOT NULL
          AND parse_omop_date(src.MEASURE_DATE) IS NOT NULL
        QUALIFY ROW_NUMBER() OVER (PARTITION BY src.VITALID ORDER BY CAST(src AS VARCHAR)) = 1;
    """)
    v_audit = _audit_source_dates(con, "VITAL", "measurement", "_temp_vital", "VITALID", "parse_omop_date(src.MEASURE_DATE)")
    summary["dropped_undated"] = v_audit["dropped_undated"]
    summary["date_audit"] = v_audit
    con.execute("DROP VIEW IF EXISTS _temp_vital;")
    return summary


def load_drug_exposure(con, source_dir, site_id=None, disambiguate_patids=False):
    patid_expr = _patid_with_site(site_id, disambiguate_patids)
    vo_sdt = (
        "vo.visit_start_date"
        if ("visit_occurrence" in {r[0].lower() for r in con.execute("SELECT table_name FROM duckdb_tables()").fetchall()}
            and "visit_start_date" in {r[0].lower() for r in con.execute("DESCRIBE visit_occurrence").fetchall()})
        else "CAST(NULL AS DATE)"
    )
    loaded_any = False
    audits = []

    # 1. PRESCRIBING (Prescriptions written)
    path_rx = find_source_file(source_dir, "prescribing")
    if path_rx is not None:
        loaded_any = True
        prepare_source_view(
            con,
            "_temp_prescribing",
            path_rx,
            [
                "PRESCRIBINGID", "PATID", "RXNORM_CUI", "RX_START_DATE", "RX_ORDER_DATE", "RX_END_DATE",
                "RAW_RX_MED_NAME", "RAW_RX_NDC", "PROVIDERID", "ENCOUNTERID"
            ],
        )
        run_insert(con, "DRUG_EXPOSURE (from PRESCRIBING)", f"""
            INSERT INTO drug_exposure
            SELECT
                ROW_NUMBER() OVER (ORDER BY src.PRESCRIBINGID) + (SELECT COALESCE(MAX(drug_exposure_id), 0) FROM drug_exposure) AS drug_exposure_id,
                COALESCE(p.person_id, pcornet_id({patid_expr})) AS person_id,
                COALESCE(
                    stcm.target_concept_id,
                    cr.concept_id_2,
                    CASE WHEN c.standard_concept = 'S' THEN c.concept_id ELSE 0 END,
                    0
                ) AS drug_concept_id,
                COALESCE(parse_omop_date(src.RX_START_DATE), parse_omop_date(src.RX_ORDER_DATE), {vo_sdt}) AS drug_exposure_start_date,
                COALESCE(parse_omop_datetime(COALESCE(src.RX_START_DATE, src.RX_ORDER_DATE), NULL), CAST({vo_sdt} AS TIMESTAMP)) AS drug_exposure_start_datetime,
                COALESCE(parse_omop_date(src.RX_END_DATE), parse_omop_date(src.RX_START_DATE), parse_omop_date(src.RX_ORDER_DATE), {vo_sdt}) AS drug_exposure_end_date,
                parse_omop_datetime(src.RX_END_DATE, NULL) AS drug_exposure_end_datetime,
                NULL AS verbatim_end_date,
                {TYPE_CONCEPT_EHR_DRUG} AS drug_type_concept_id,
                NULL AS stop_reason,
                NULL AS refills,
                NULL AS quantity,
                NULL AS days_supply,
                NULL AS sig,
                0 AS route_concept_id,
                NULL AS lot_number,
                COALESCE(pr.provider_id, pcornet_id(src.PROVIDERID)) AS provider_id,
                COALESCE(vo.visit_occurrence_id, pcornet_id(src.ENCOUNTERID)) AS visit_occurrence_id,
                NULL AS visit_detail_id,
                COALESCE(src.RXNORM_CUI, src.RAW_RX_NDC, src.RAW_RX_MED_NAME) AS drug_source_value,
                COALESCE(c.concept_id, 0) AS drug_source_concept_id,
                NULL AS route_source_value,
                NULL AS dose_unit_source_value
            FROM _temp_prescribing src
            LEFT JOIN person p
              ON p.person_source_value = {patid_expr}
            LEFT JOIN provider pr
              ON pr.provider_source_value = src.PROVIDERID
            LEFT JOIN visit_occurrence vo
              ON vo.visit_source_value = src.ENCOUNTERID
            LEFT JOIN concept c
              ON c.vocabulary_id = 'RxNorm'
             AND c.concept_code = src.RXNORM_CUI
            LEFT JOIN @MAPS_TO@ cr
              ON cr.concept_id_1 = c.concept_id
            LEFT JOIN (
                SELECT source_code, MIN(target_concept_id) AS target_concept_id
                FROM source_to_concept_map
                WHERE source_vocabulary_id = 'RxNorm'
                  AND (invalid_reason IS NULL OR invalid_reason = '')
                  AND (valid_end_date IS NULL OR valid_end_date >= CURRENT_DATE)
                GROUP BY source_code
            ) stcm
              ON stcm.source_code = src.RXNORM_CUI
            WHERE src.PRESCRIBINGID IS NOT NULL
              AND COALESCE(parse_omop_date(src.RX_START_DATE), parse_omop_date(src.RX_ORDER_DATE), {vo_sdt}) IS NOT NULL
            QUALIFY ROW_NUMBER() OVER (PARTITION BY src.PRESCRIBINGID ORDER BY CAST(src AS VARCHAR)) = 1;
        """)
        audits.append(_audit_source_dates(
            con, "PRESCRIBING", "drug_exposure", "_temp_prescribing", "PRESCRIBINGID",
            "parse_omop_date(src.RX_START_DATE)",
            [("RX_ORDER_DATE", "parse_omop_date(src.RX_ORDER_DATE)"), ("visit_start_date", vo_sdt)],
            join_visit=True, vo_sdt=vo_sdt,
        ))
        con.execute("DROP VIEW IF EXISTS _temp_prescribing;")

    # 2. MED_ADMIN (Administered medications)
    path_admin = find_source_file(source_dir, "med_admin")
    if path_admin is not None:
        loaded_any = True
        prepare_source_view(
            con,
            "_temp_med_admin",
            path_admin,
            [
                "MEDADMINID", "PATID", "ENCOUNTERID", "MEDADMIN_CODE", "MEDADMIN_TYPE", "MEDADMIN_START_DATE",
                "MEDADMIN_START_TIME", "MEDADMIN_STOP_DATE", "RAW_MEDADMIN_MED_NAME",
                "RAW_RX_NDC", "PROVIDERID", "MEDADMIN_DOSE_ADMIN", "MEDADMIN_DOSE_ADMIN_UNIT", "MEDADMIN_ROUTE"
            ],
        )
        run_insert(con, "DRUG_EXPOSURE (from MED_ADMIN)", f"""
            INSERT INTO drug_exposure
            SELECT
                ROW_NUMBER() OVER (ORDER BY src.MEDADMINID) + (SELECT COALESCE(MAX(drug_exposure_id), 0) FROM drug_exposure) AS drug_exposure_id,
                COALESCE(p.person_id, pcornet_id({patid_expr})) AS person_id,
                COALESCE(
                    stcm.target_concept_id,
                    cr.concept_id_2,
                    CASE WHEN c.standard_concept = 'S' THEN c.concept_id ELSE 0 END,
                    0
                ) AS drug_concept_id,
                COALESCE(parse_omop_date(src.MEDADMIN_START_DATE), {vo_sdt}) AS drug_exposure_start_date,
                COALESCE(parse_omop_datetime(src.MEDADMIN_START_DATE, src.MEDADMIN_START_TIME), CAST({vo_sdt} AS TIMESTAMP)) AS drug_exposure_start_datetime,
                COALESCE(parse_omop_date(src.MEDADMIN_STOP_DATE), parse_omop_date(src.MEDADMIN_START_DATE), {vo_sdt}) AS drug_exposure_end_date,
                parse_omop_datetime(COALESCE(src.MEDADMIN_STOP_DATE, src.MEDADMIN_START_DATE), NULL) AS drug_exposure_end_datetime,
                NULL AS verbatim_end_date,
                {TYPE_CONCEPT_MED_ADMIN} AS drug_type_concept_id,
                NULL AS stop_reason,
                NULL AS refills,
                TRY_CAST(src.MEDADMIN_DOSE_ADMIN AS DOUBLE) AS quantity,
                NULL AS days_supply,
                NULL AS sig,
                0 AS route_concept_id,
                NULL AS lot_number,
                COALESCE(pr.provider_id, pcornet_id(src.PROVIDERID)) AS provider_id,
                COALESCE(vo.visit_occurrence_id, pcornet_id(src.ENCOUNTERID)) AS visit_occurrence_id,
                NULL AS visit_detail_id,
                COALESCE(src.MEDADMIN_CODE, src.RAW_RX_NDC, src.RAW_MEDADMIN_MED_NAME) AS drug_source_value,
                COALESCE(c.concept_id, 0) AS drug_source_concept_id,
                src.MEDADMIN_ROUTE AS route_source_value,
                src.MEDADMIN_DOSE_ADMIN_UNIT AS dose_unit_source_value
            FROM _temp_med_admin src
            LEFT JOIN person p
              ON p.person_source_value = {patid_expr}
            LEFT JOIN provider pr
              ON pr.provider_source_value = src.PROVIDERID
            LEFT JOIN visit_occurrence vo
              ON vo.visit_source_value = src.ENCOUNTERID
            LEFT JOIN concept c
              ON c.vocabulary_id = CASE
                   WHEN UPPER(TRIM(COALESCE(src.MEDADMIN_TYPE, ''))) = 'ND' THEN 'NDC'
                   WHEN UPPER(TRIM(COALESCE(src.MEDADMIN_TYPE, ''))) IN ('CH', 'CP') THEN 'HCPCS'
                   WHEN UPPER(TRIM(COALESCE(src.MEDADMIN_TYPE, ''))) = 'RX' THEN 'RxNorm'
                   WHEN src.MEDADMIN_CODE IS NULL AND src.RAW_RX_NDC IS NOT NULL THEN 'NDC'
                   ELSE 'RxNorm'
                 END
             AND c.concept_code = COALESCE(src.MEDADMIN_CODE, src.RAW_RX_NDC)
            LEFT JOIN @MAPS_TO@ cr
              ON cr.concept_id_1 = c.concept_id
            LEFT JOIN (
                SELECT source_code, source_vocabulary_id, MIN(target_concept_id) AS target_concept_id
                FROM source_to_concept_map
                WHERE (invalid_reason IS NULL OR invalid_reason = '')
                  AND (valid_end_date IS NULL OR valid_end_date >= CURRENT_DATE)
                GROUP BY source_code, source_vocabulary_id
            ) stcm
              ON stcm.source_code = COALESCE(src.MEDADMIN_CODE, src.RAW_RX_NDC)
             AND stcm.source_vocabulary_id = CASE
                   WHEN UPPER(TRIM(COALESCE(src.MEDADMIN_TYPE, ''))) = 'ND' THEN 'NDC'
                   WHEN UPPER(TRIM(COALESCE(src.MEDADMIN_TYPE, ''))) IN ('CH', 'CP') THEN 'HCPCS'
                   WHEN UPPER(TRIM(COALESCE(src.MEDADMIN_TYPE, ''))) = 'RX' THEN 'RxNorm'
                   WHEN src.MEDADMIN_CODE IS NULL AND src.RAW_RX_NDC IS NOT NULL THEN 'NDC'
                   ELSE 'RxNorm'
                 END
            WHERE src.MEDADMINID IS NOT NULL
              AND COALESCE(parse_omop_date(src.MEDADMIN_START_DATE), {vo_sdt}) IS NOT NULL
            QUALIFY ROW_NUMBER() OVER (PARTITION BY src.MEDADMINID ORDER BY CAST(src AS VARCHAR)) = 1;
        """)
        audits.append(_audit_source_dates(
            con, "MED_ADMIN", "drug_exposure", "_temp_med_admin", "MEDADMINID",
            "parse_omop_date(src.MEDADMIN_START_DATE)",
            [("visit_start_date", vo_sdt)],
            join_visit=True, vo_sdt=vo_sdt,
        ))
        con.execute("DROP VIEW IF EXISTS _temp_med_admin;")

    # 3. DISPENSING (Prescriptions dispensed in pharmacy)
    path_disp = find_source_file(source_dir, "dispensing")
    if path_disp is not None:
        loaded_any = True
        prepare_source_view(
            con,
            "_temp_dispensing",
            path_disp,
            [
                "DISPENSINGID", "PATID", "PRESCRIBINGID", "DISPENSING_DATE",
                "RAW_RX_NDC", "DISPENSING_SUP", "DISPENSING_AMT", "DISPENSING_TYPE"
            ],
        )
        run_insert(con, "DRUG_EXPOSURE (from DISPENSING)", f"""
            INSERT INTO drug_exposure
            SELECT
                ROW_NUMBER() OVER (ORDER BY src.DISPENSINGID) + (SELECT COALESCE(MAX(drug_exposure_id), 0) FROM drug_exposure) AS drug_exposure_id,
                COALESCE(p.person_id, pcornet_id({patid_expr})) AS person_id,
                COALESCE(
                    stcm.target_concept_id,
                    cr.concept_id_2,
                    CASE WHEN c.standard_concept = 'S' THEN c.concept_id ELSE 0 END,
                    0
                ) AS drug_concept_id,
                parse_omop_date(src.DISPENSING_DATE) AS drug_exposure_start_date,
                parse_omop_datetime(src.DISPENSING_DATE, NULL) AS drug_exposure_start_datetime,
                {DISPENSING_END_DATE_SQL} AS drug_exposure_end_date,
                NULL AS drug_exposure_end_datetime,
                NULL AS verbatim_end_date,
                {TYPE_CONCEPT_DISPENSING} AS drug_type_concept_id,
                NULL AS stop_reason,
                NULL AS refills,
                TRY_CAST(src.DISPENSING_AMT AS DOUBLE) AS quantity,
                {DISPENSING_SUPPLY_SQL} AS days_supply,
                NULL AS sig,
                0 AS route_concept_id,
                NULL AS lot_number,
                NULL AS provider_id,
                NULL AS visit_occurrence_id,
                NULL AS visit_detail_id,
                src.RAW_RX_NDC AS drug_source_value,
                COALESCE(c.concept_id, 0) AS drug_source_concept_id,
                NULL AS route_source_value,
                NULL AS dose_unit_source_value
            FROM _temp_dispensing src
            LEFT JOIN person p
              ON p.person_source_value = {patid_expr}
            LEFT JOIN concept c
              ON c.vocabulary_id = CASE
                   WHEN UPPER(TRIM(COALESCE(src.DISPENSING_TYPE, ''))) = 'RX' THEN 'RxNorm'
                   WHEN UPPER(TRIM(COALESCE(src.DISPENSING_TYPE, ''))) IN ('CH', 'CP') THEN 'HCPCS'
                   WHEN UPPER(TRIM(COALESCE(src.DISPENSING_TYPE, ''))) = 'ND' THEN 'NDC'
                   ELSE 'NDC'
                 END
             AND c.concept_code = src.RAW_RX_NDC
            LEFT JOIN @MAPS_TO@ cr
              ON cr.concept_id_1 = c.concept_id
            LEFT JOIN (
                SELECT source_code, source_vocabulary_id, MIN(target_concept_id) AS target_concept_id
                FROM source_to_concept_map
                WHERE (invalid_reason IS NULL OR invalid_reason = '')
                  AND (valid_end_date IS NULL OR valid_end_date >= CURRENT_DATE)
                GROUP BY source_code, source_vocabulary_id
            ) stcm
              ON stcm.source_code = src.RAW_RX_NDC
             AND stcm.source_vocabulary_id = CASE
                   WHEN UPPER(TRIM(COALESCE(src.DISPENSING_TYPE, ''))) = 'RX' THEN 'RxNorm'
                   WHEN UPPER(TRIM(COALESCE(src.DISPENSING_TYPE, ''))) IN ('CH', 'CP') THEN 'HCPCS'
                   WHEN UPPER(TRIM(COALESCE(src.DISPENSING_TYPE, ''))) = 'ND' THEN 'NDC'
                   ELSE 'NDC'
                 END
            WHERE src.DISPENSINGID IS NOT NULL
              AND parse_omop_date(src.DISPENSING_DATE) IS NOT NULL
            QUALIFY ROW_NUMBER() OVER (PARTITION BY src.DISPENSINGID ORDER BY CAST(src AS VARCHAR)) = 1;
        """)
        disp_audit = _audit_source_dates(
            con, "DISPENSING", "drug_exposure", "_temp_dispensing", "DISPENSINGID",
            "parse_omop_date(src.DISPENSING_DATE)",
        )
        # a recorded supply outside 1..MAX_DAYS_SUPPLY is read as missing (null-code audit): counted, never silent
        n_bad = int(fetchone(con.execute(f"""SELECT count(*) FROM _temp_dispensing src
            WHERE TRY_CAST(src.DISPENSING_SUP AS INTEGER) IS NOT NULL
              AND NOT TRY_CAST(src.DISPENSING_SUP AS INTEGER) BETWEEN 1 AND {MAX_DAYS_SUPPLY}"""))[0])
        disp_audit["days_supply_implausible"] = n_bad
        if n_bad:
            log.info(f"  -> [DISPENSING] {n_bad} row(s) have a days supply outside 1-{MAX_DAYS_SUPPLY}: read as missing "
                     "(days_supply empty, exposure ends on the dispensing day)")
        audits.append(disp_audit)
        con.execute("DROP VIEW IF EXISTS _temp_dispensing;")

    if not loaded_any:
        log.info("Skipping DRUG_EXPOSURE - no prescribing.csv, med_admin.csv, or dispensing.csv found")
    else:
        routed = route_drug_domains(con)
        if routed["total_routed"]:
            log.info(f"  -> routed {routed['total_routed']} non-Drug exposure row(s) to OMOP v5.4 domain tables: {routed}")
    return audits


def load_death(con, source_dir, site_id=None, disambiguate_patids=False):
    """Modular ingestion of PCORnet death.csv into OMOP death table.
    Gracefully skipped if death.csv is missing."""
    path = find_source_file(source_dir, "death")
    if path is None:
        log.info("Skipping DEATH - no death.csv found (optional table)")
        return None

    prepare_source_view(
        con,
        "_temp_death",
        path,
        ["PATID", "DEATH_DATE", "DEATH_DATE_IMPUTE", "DEATH_SOURCE", "DEATH_MATCH_CONFIDENCE"],
    )

    patid_expr = _patid_with_site(site_id, disambiguate_patids)

    run_insert(con, "DEATH", f"""
        INSERT INTO death (
            person_id,
            death_date,
            death_datetime,
            death_type_concept_id,
            cause_concept_id,
            cause_source_value,
            cause_source_concept_id
        )
        SELECT
            COALESCE(p.person_id, pcornet_id({patid_expr})) AS person_id,
            parse_omop_date(src.DEATH_DATE) AS death_date,
            parse_omop_datetime(src.DEATH_DATE, NULL) AS death_datetime,
            {TYPE_CONCEPT_EHR_DEATH} AS death_type_concept_id,
            0 AS cause_concept_id,
            src.DEATH_SOURCE AS cause_source_value,
            0 AS cause_source_concept_id
        FROM _temp_death src
        LEFT JOIN person p
          ON p.person_source_value = {patid_expr}
        WHERE src.PATID IS NOT NULL 
          AND parse_omop_date(src.DEATH_DATE) IS NOT NULL
        QUALIFY ROW_NUMBER() OVER (PARTITION BY {patid_expr} ORDER BY parse_omop_date(src.DEATH_DATE) DESC) = 1;
    """)
    # A death record needs a date in OMOP, so a person whose every DEATH_DATE is
    # blank, a PCORnet null code or unreadable is left out of the death table. No
    # date is invented; the count is reported (and warned) so these deaths are
    # visible instead of silently read as "alive".
    d_drop, d_null, d_bad = (int(v or 0) for v in fetchone(con.execute(f"""
        SELECT COUNT(*) FILTER (WHERE max_d IS NULL),
               COUNT(*) FILTER (WHERE max_d IS NULL AND n_text = 0),
               COUNT(*) FILTER (WHERE max_d IS NULL AND n_text > 0)
        FROM (
            SELECT MAX(parse_omop_date(src.DEATH_DATE)) AS max_d,
                   COUNT(*) FILTER (WHERE NULLIF(upper(trim(CAST(src.DEATH_DATE AS VARCHAR))), '')
                                    NOT IN ('NI', 'UN', 'OT')) AS n_text
            FROM _temp_death src WHERE src.PATID IS NOT NULL GROUP BY {patid_expr}
        )
    """)))
    if d_drop:
        log.warning(
            f"  -> [DEATH] {d_drop} person(s) with a death record but no usable date were left out of "
            f"the death table ({d_null} blank/NI/UN/OT, {d_bad} unreadable); no date was invented"
        )
    con.execute("DROP VIEW IF EXISTS _temp_death;")
    return {"source": "DEATH", "cdm_table": "death", "dated_by_fallback": 0, "fallback_by_column": {},
            "dropped_undated": d_drop, "dropped_null_code_date": d_null, "dropped_unreadable_date": d_bad}


def _iso_date(value, name):
    """Returns ``value`` (a date or ISO string) as a validated ``YYYY-MM-DD`` string."""
    import datetime as _dt

    try:
        return _dt.date.fromisoformat(str(value)[:10]).isoformat()
    except ValueError as exc:
        raise ValueError(f"{name} must be a date like '1900-01-02', got {value!r}.") from exc


def resolve_max_date(con, max_date=None, min_date="1900-01-02"):
    """Resolves the data cutoff for observation periods (N2).

    ``None`` keeps today (the extraction date). ``"auto"`` takes the latest clinical event date strictly before today, so
    events a source fills with the build date do not extend the periods. Any other value must be an ISO date. Returns an ISO
    date string, or ``None`` when ``max_date`` is ``None`` or ``"auto"`` finds no event.
    """
    if max_date is None:
        return None
    if isinstance(max_date, str) and max_date.lower() == "auto":
        lo = _iso_date(min_date, "min_date")
        row = fetchone(con.execute(f"""
            SELECT MAX(d) FROM (
                SELECT MAX(visit_start_date) d FROM visit_occurrence WHERE visit_start_date < CURRENT_DATE AND visit_start_date >= DATE '{lo}'
                UNION ALL SELECT MAX(visit_end_date) FROM visit_occurrence WHERE visit_end_date < CURRENT_DATE AND visit_end_date >= DATE '{lo}'
                UNION ALL SELECT MAX(condition_start_date) FROM condition_occurrence WHERE condition_start_date < CURRENT_DATE AND condition_start_date >= DATE '{lo}'
                UNION ALL SELECT MAX(procedure_date) FROM procedure_occurrence WHERE procedure_date < CURRENT_DATE AND procedure_date >= DATE '{lo}'
                UNION ALL SELECT MAX(drug_exposure_start_date) FROM drug_exposure WHERE drug_exposure_start_date < CURRENT_DATE AND drug_exposure_start_date >= DATE '{lo}'
                UNION ALL SELECT MAX(measurement_date) FROM measurement WHERE measurement_date < CURRENT_DATE AND measurement_date >= DATE '{lo}'
            )"""))[0]
        return None if row is None else row.isoformat()
    return _iso_date(max_date, "max_date")


def cap_observation_period(con, cutoff, dry_run=False, by_end_date=False):
    """Caps observation periods of an already-built database at a data cutoff (N2).

    For databases built before ``max_date="auto"``/``data_cutoff`` was used, whose periods end on the build date.
    Periods ending after ``cutoff`` (ISO date) are shortened to it; periods starting after it are deleted. Returns
    ``{"shortened": n, "deleted": m}``; with ``dry_run=True`` returns the same counts and changes nothing.

    Unlike ``data_cutoff="auto"`` at build time, which caps only open-ended enrollment spans and keeps recorded end
    dates, this shortens every period ending after ``cutoff``, recorded ends included. ``"auto"`` also picks the cutoff
    heuristically (latest event before today); here the cutoff is the one you pass.

    ``by_end_date=True`` adds ``"by_end_date"``, a list of ``(end_date, periods)`` for the periods that would be shortened
    (most common first, at most 20), for planning a cap before running it. It is filled only with ``dry_run=True`` (empty after a real run, which has already changed them).
    """
    hi = _iso_date(cutoff, "cutoff")
    short = fetchone(con.execute(f"""SELECT COUNT(*) FROM observation_period WHERE observation_period_start_date <= DATE '{hi}'
                            AND observation_period_end_date > DATE '{hi}'"""))[0]
    gone = fetchone(con.execute(f"SELECT COUNT(*) FROM observation_period WHERE observation_period_start_date > DATE '{hi}'"))[0]
    if not dry_run:
        con.execute(f"DELETE FROM observation_period WHERE observation_period_start_date > DATE '{hi}'")
        con.execute(f"""UPDATE observation_period SET observation_period_end_date = DATE '{hi}'
                        WHERE observation_period_end_date > DATE '{hi}'""")
    out = {"shortened": int(short), "deleted": int(gone)}
    if by_end_date:
        out["by_end_date"] = [(d, int(n)) for d, n in con.execute(
            f"""SELECT observation_period_end_date, COUNT(*) n FROM observation_period
                WHERE observation_period_start_date <= DATE '{hi}' AND observation_period_end_date > DATE '{hi}'
                GROUP BY 1 ORDER BY n DESC, 1 LIMIT 20""").fetchall()] if dry_run else []
    return out


def load_enrollment_spans(con, source_dir, site_id=None, disambiguate_patids=False,
                          min_date="1900-01-02", max_date=None, open_end=None):
    """Builds ``_enrollment_spans(person_id, start_date, end_date)`` from the PCORnet ENROLLMENT file (FR-C10).

    Returns the number of merged enrolment spans (0 and no table when the source has no ENROLLMENT file). Spans are
    clipped to ``[min_date, max_date]`` (default: today), dropped when empty, and merged when they overlap or touch,
    so each row is one continuous enrolment. Persons are matched on ``person_source_value``. ``open_end`` (ISO date)
    is the end given to spans with no end date, instead of ``max_date``; the ETL passes the data cutoff here under
    ``data_cutoff="auto"``, so an ongoing enrolment is not extended to the build date while recorded end dates are kept.
    """
    path = find_source_file(source_dir, "enrollment")
    if path is None:
        return 0
    lo = _iso_date(min_date, "min_date")
    hi = f"DATE '{_iso_date(max_date, 'max_date')}'" if max_date is not None else "CURRENT_DATE"
    open_hi = f"DATE '{_iso_date(open_end, 'open_end')}'" if open_end is not None else hi
    prepare_source_view(con, "_temp_enrollment", path, ["PATID", "ENR_START_DATE", "ENR_END_DATE"])
    patid_expr = _patid_with_site(site_id, disambiguate_patids)
    con.execute("DROP TABLE IF EXISTS _enrollment_spans;")
    con.execute(f"""
        CREATE TEMPORARY TABLE _enrollment_spans AS
        WITH raw AS (
            SELECT p.person_id,
                   GREATEST(CAST(parse_omop_date(src.ENR_START_DATE) AS DATE), DATE '{lo}') AS s,
                   LEAST(COALESCE(CAST(parse_omop_date(src.ENR_END_DATE) AS DATE), {open_hi}), {hi}) AS e
            FROM _temp_enrollment src
            JOIN person p ON p.person_source_value = {patid_expr}
            WHERE parse_omop_date(src.ENR_START_DATE) IS NOT NULL
        ),
        valid AS (SELECT * FROM raw WHERE s <= e),
        marked AS (
            SELECT *, CASE WHEN s <= MAX(e) OVER (PARTITION BY person_id ORDER BY s, e
                                                  ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) + INTERVAL 1 DAY
                           THEN 0 ELSE 1 END AS new_span
            FROM valid
        ),
        grouped AS (SELECT *, SUM(new_span) OVER (PARTITION BY person_id ORDER BY s, e) AS span_id FROM marked)
        SELECT person_id, MIN(s) AS start_date, MAX(e) AS end_date
        FROM grouped GROUP BY person_id, span_id;
    """)
    n = fetchone(con.execute("SELECT COUNT(*) FROM _enrollment_spans"))[0]
    log.info(f"  -> {n} enrolment spans from {os.path.basename(path)}")
    _audit_enrollment_rows(con, patid_expr, lo, hi, open_hi)
    return int(n)


def _audit_enrollment_rows(con, patid_expr, lo, hi, open_hi) -> dict:
    """ENROLLMENT rows that give no span, by reason, printed when any (running list item 29; they were left out silently):
    the patient is not in ``person``, the start date is missing or unparseable, or the span is empty after clipping."""
    row = fetchone(con.execute(f"""
        SELECT COUNT(*) FILTER (WHERE NOT EXISTS (SELECT 1 FROM person p WHERE p.person_source_value = {patid_expr})),
               COUNT(*) FILTER (WHERE EXISTS (SELECT 1 FROM person p WHERE p.person_source_value = {patid_expr})
                                  AND parse_omop_date(src.ENR_START_DATE) IS NULL),
               COUNT(*) FILTER (WHERE EXISTS (SELECT 1 FROM person p WHERE p.person_source_value = {patid_expr})
                                  AND parse_omop_date(src.ENR_START_DATE) IS NOT NULL
                                  AND GREATEST(CAST(parse_omop_date(src.ENR_START_DATE) AS DATE), DATE '{lo}')
                                      > LEAST(COALESCE(CAST(parse_omop_date(src.ENR_END_DATE) AS DATE), {open_hi}), {hi}))
        FROM _temp_enrollment src"""))
    out = {"unknown_patient": int(row[0] or 0), "no_start_date": int(row[1] or 0), "empty_after_clipping": int(row[2] or 0)}
    if any(out.values()):
        log.info("  -> [ENROLLMENT] rows left out: " + ", ".join(f"{k}={v}" for k, v in out.items() if v))
    return out


# Event domains whose dates set the event-span observation period. "all" (0.50.0) adds observation, device_exposure and
# death to the "legacy" five (visits, conditions, procedures, drugs, measurements), so a period covers a person's death
# and their observation-domain records, as the OHDSI conventions expect.
_OBS_PERIOD_EXTRA_EVENTS = (
    ("observation", "SELECT person_id, observation_date AS event_date FROM observation WHERE observation_date IS NOT NULL"),
    ("device_exposure", "SELECT person_id, device_exposure_start_date AS event_date FROM device_exposure WHERE device_exposure_start_date IS NOT NULL"),
    ("device_exposure", "SELECT person_id, COALESCE(device_exposure_end_date, device_exposure_start_date) AS event_date FROM device_exposure WHERE device_exposure_start_date IS NOT NULL"),
    ("death", "SELECT person_id, death_date AS event_date FROM death WHERE death_date IS NOT NULL"),
)


def build_observation_period(con, min_date="1900-01-02", max_date="auto", use_enrollment=False,
                             enrollment_type_concept_id=0, event_domains="all"):
    """Synthesizes patient observation envelopes across all clinical event tables (FR-C10).

    The period is the span from a person's first to last *plausible* event, not a real enrolment window. Events
    dated before ``min_date`` (default 1900-01-02: SAS/Excel zero dates such as 1840-12-31 and 1899-12-30 and
    ``1900-01-01`` placeholders) or after ``max_date`` are ignored. A person with no plausible event gets no
    observation period. The default ``max_date="auto"`` uses the latest event dated before today (see
    :func:`resolve_max_date`), so events a source fills with the build date do not set period ends; pass an ISO date
    for the source's real data cutoff, or ``max_date=None`` for the old behaviour (today, the extraction date).

    ``use_enrollment=True`` (needs ``_enrollment_spans`` from :func:`load_enrollment_spans`) writes each person's real
    enrolment spans with ``period_type_concept_id = enrollment_type_concept_id`` (default 0: set your site's concept)
    and keeps the event-span rule only for people with no enrolment record.

    ``event_domains="all"`` (default since 0.50.0) takes event dates from visits, conditions, procedures, drugs,
    measurements, observations, devices and death, so a period never ends before a recorded death. ``"legacy"`` uses
    only the first five, as before 0.50.0 (the shallow-models paper's site databases were built that way).
    """
    if event_domains not in ("all", "legacy"):
        raise ValueError('event_domains must be "all" or "legacy".')
    lo = _iso_date(min_date, "min_date")
    cutoff = resolve_max_date(con, max_date, min_date)
    hi = f"DATE '{cutoff}'" if cutoff is not None else "CURRENT_DATE"
    con.execute("DELETE FROM observation_period;")
    if use_enrollment:
        enr_type = int(enrollment_type_concept_id)
        run_insert(con, "OBSERVATION_PERIOD (enrolment spans)", f"""
            INSERT INTO observation_period (observation_period_id, person_id, observation_period_start_date,
                                            observation_period_end_date, period_type_concept_id)
            SELECT ROW_NUMBER() OVER (ORDER BY person_id, start_date), person_id, start_date, end_date, {enr_type}
            FROM _enrollment_spans;
        """)
    extra_events = ""
    if event_domains == "all":
        have = {r[0].lower() for r in con.execute("SELECT table_name FROM information_schema.tables").fetchall()}
        extra_events = "".join(f"\n            UNION ALL\n            {sql}" for t, sql in _OBS_PERIOD_EXTRA_EVENTS if t in have)
    run_insert(con, "OBSERVATION_PERIOD (synthesized)", f"""
        INSERT INTO observation_period (
            observation_period_id,
            person_id,
            observation_period_start_date,
            observation_period_end_date,
            period_type_concept_id
        )
        WITH clinical_events AS (
            SELECT person_id, visit_start_date AS event_date FROM visit_occurrence WHERE visit_start_date IS NOT NULL
            UNION ALL
            SELECT person_id, visit_end_date AS event_date FROM visit_occurrence WHERE visit_end_date IS NOT NULL
            UNION ALL
            SELECT person_id, condition_start_date AS event_date FROM condition_occurrence WHERE condition_start_date IS NOT NULL
            UNION ALL
            SELECT person_id, COALESCE(condition_end_date, condition_start_date) AS event_date FROM condition_occurrence WHERE condition_start_date IS NOT NULL
            UNION ALL
            SELECT person_id, procedure_date AS event_date FROM procedure_occurrence WHERE procedure_date IS NOT NULL
            UNION ALL
            SELECT person_id, drug_exposure_start_date AS event_date FROM drug_exposure WHERE drug_exposure_start_date IS NOT NULL
            UNION ALL
            SELECT person_id, COALESCE(drug_exposure_end_date, drug_exposure_start_date) AS event_date FROM drug_exposure WHERE drug_exposure_start_date IS NOT NULL
            UNION ALL
            SELECT person_id, measurement_date AS event_date FROM measurement WHERE measurement_date IS NOT NULL{extra_events}
        ),
        envelopes AS (
            SELECT
                person_id,
                MIN(event_date) AS obs_start_date,
                MAX(event_date) AS obs_end_date
            FROM clinical_events
            WHERE event_date >= DATE '{lo}' AND event_date <= {hi}
            GROUP BY person_id
        )
        SELECT
            ROW_NUMBER() OVER (ORDER BY person_id) + (SELECT COALESCE(MAX(observation_period_id), 0) FROM observation_period)
                AS observation_period_id,
            person_id,
            obs_start_date AS observation_period_start_date,
            obs_end_date AS observation_period_end_date,
            32827 AS period_type_concept_id -- EHR encounter record
        FROM envelopes
        {"WHERE person_id NOT IN (SELECT person_id FROM _enrollment_spans)" if use_enrollment else ""};
    """)
    if cutoff is None:
        total, at_build = fetchone(con.execute(
            "SELECT COUNT(*), COUNT(*) FILTER (WHERE observation_period_end_date = CURRENT_DATE) "
            "FROM observation_period"))
        if at_build and at_build >= max(1, 0.01 * total):
            warnings.warn(
                f"{at_build} of {total} observation periods end on the build date, which usually means "
                "source events were filled with the extraction date. Pass data_cutoff='auto' (or an ISO date) to "
                "cap period ends at the real data cutoff.", UserWarning, stacklevel=2)


#: A dispensing's last day of supply (0.50.0): DISPENSING_DATE + DISPENSING_SUP - 1, so the dispensing day counts and a
#: 1-day supply ends on the day it was dispensed (OHDSI THEMIS: end = start + days_supply - 1). A missing, zero, negative or
#: non-numeric supply gives a 1-day exposure (end = start). Before 0.50.0 every dispensing ended on its dispensing day.
#: Since the null-code audit (2026-12-14) a supply above :data:`MAX_DAYS_SUPPLY` (the OHDSI DQD plausible range of
#: ``drug_exposure.days_supply`` is 0 to 365; 999 and 9999 are placeholders) is treated as missing too: ``days_supply`` is
#: stored empty, the exposure ends on its dispensing day, and the ETL counts the rows. Nothing is capped or guessed.
MAX_DAYS_SUPPLY = 365
DISPENSING_SUPPLY_SQL = f"""CASE WHEN TRY_CAST(src.DISPENSING_SUP AS INTEGER) BETWEEN 1 AND {MAX_DAYS_SUPPLY}
                     THEN TRY_CAST(src.DISPENSING_SUP AS INTEGER) END"""
DISPENSING_END_DATE_SQL = f"""CASE WHEN ({DISPENSING_SUPPLY_SQL}) IS NOT NULL
                     THEN CAST(parse_omop_date(src.DISPENSING_DATE) AS DATE) + (({DISPENSING_SUPPLY_SQL}) - 1)
                     ELSE CAST(parse_omop_date(src.DISPENSING_DATE) AS DATE) END"""


# OHDSI drug era (CDM v5.4 conventions): exposures roll up to their RxNorm / RxNorm Extension ingredient through
# concept_ancestor. Dates are inclusive: an exposure covers its start and end day. A missing end date is
# start + days_supply - 1, else the start date (a 1-day exposure); overlapping exposures merge into sub-exposures, and a
# sub-exposure starting within 30 days of the previous end joins its era. gap_days = calendar days in the era that no
# exposure covers: (end - start + 1) - sum of (sub end - sub start + 1).
DRUG_ERA_INGREDIENT_SQL = """
    INSERT INTO drug_era (drug_era_id, person_id, drug_concept_id, drug_era_start_date, drug_era_end_date,
                          drug_exposure_count, gap_days)
    WITH src AS (
        SELECT de.person_id, ca.ancestor_concept_id AS drug_concept_id, de.drug_exposure_start_date AS s,
               COALESCE(de.drug_exposure_end_date,
                        CASE WHEN de.days_supply BETWEEN 1 AND 365 THEN de.drug_exposure_start_date + (CAST(de.days_supply AS INTEGER) - 1) END,
                        de.drug_exposure_start_date) AS e
        FROM drug_exposure de
        JOIN concept_ancestor ca ON ca.descendant_concept_id = de.drug_concept_id
        JOIN concept c ON c.concept_id = ca.ancestor_concept_id
         AND c.vocabulary_id IN ('RxNorm', 'RxNorm Extension') AND c.concept_class_id = 'Ingredient'
        WHERE de.drug_concept_id != 0 AND de.drug_exposure_start_date IS NOT NULL
    ),
    clean AS (SELECT person_id, drug_concept_id, s, GREATEST(e, s) AS e FROM src),
    sub_mark AS (
        SELECT *, CASE WHEN s <= MAX(e) OVER (PARTITION BY person_id, drug_concept_id ORDER BY s, e
                                              ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) THEN 0 ELSE 1 END AS new_sub
        FROM clean
    ),
    sub_grp AS (SELECT *, SUM(new_sub) OVER (PARTITION BY person_id, drug_concept_id ORDER BY s, e
                                            ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS sub_id FROM sub_mark),
    subs AS (SELECT person_id, drug_concept_id, MIN(s) AS s, MAX(e) AS e, COUNT(*) AS n
             FROM sub_grp GROUP BY person_id, drug_concept_id, sub_id),
    era_mark AS (
        SELECT *, CASE WHEN s <= MAX(e) OVER (PARTITION BY person_id, drug_concept_id ORDER BY s, e
                                              ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) + INTERVAL 30 DAY
                       THEN 0 ELSE 1 END AS new_era
        FROM subs
    ),
    era_grp AS (SELECT *, SUM(new_era) OVER (PARTITION BY person_id, drug_concept_id ORDER BY s, e
                                            ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS era_id FROM era_mark)
    SELECT ROW_NUMBER() OVER (ORDER BY person_id, drug_concept_id, MIN(s)) AS drug_era_id, person_id, drug_concept_id,
           MIN(s) AS drug_era_start_date, MAX(e) AS drug_era_end_date, CAST(SUM(n) AS INTEGER) AS drug_exposure_count,
           CAST(date_diff('day', MIN(s), MAX(e)) + 1 - SUM(date_diff('day', s, e) + 1) AS INTEGER) AS gap_days
    FROM era_grp
    GROUP BY person_id, drug_concept_id, era_id
"""


def build_drug_era(con, by="ingredient"):
    """Collapses drug exposures into eras with the OHDSI 30-day persistence window.

    ``by="ingredient"`` (default since 0.50.0) follows the OHDSI drug-era conventions (see ``DRUG_ERA_INGREDIENT_SQL``):
    eras per RxNorm ingredient through ``concept_ancestor``, inclusive dates, a missing end date = start + ``days_supply``
    - 1 (else the start date), and ``gap_days`` = the era's calendar days no exposure covers. Exposures whose concept
    has no ingredient ancestor get no era, and the number is printed. ``by="legacy"`` is the pre-0.50.0 rule: eras per ``drug_concept_id``, a missing end date = start date,
    ``gap_days`` NULL.
    """
    if by not in ("ingredient", "legacy"):
        raise ValueError('by must be "ingredient" or "legacy".')
    con.execute("DELETE FROM drug_era;")
    if by == "ingredient":
        n = run_insert(con, "DRUG_ERA (by ingredient)", DRUG_ERA_INGREDIENT_SQL)
        no_ing = fetchone(con.execute("""
            SELECT COUNT(*) FROM drug_exposure de
            WHERE de.drug_concept_id != 0 AND de.drug_exposure_start_date IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM concept_ancestor ca JOIN concept c ON c.concept_id = ca.ancestor_concept_id
                WHERE ca.descendant_concept_id = de.drug_concept_id
                  AND c.vocabulary_id IN ('RxNorm', 'RxNorm Extension') AND c.concept_class_id = 'Ingredient')"""))[0]
        if no_ing:
            log.info(f"  -> DRUG_ERA: {no_ing} mapped drug exposure(s) have no RxNorm ingredient in concept_ancestor and get "
                  "no era (attach the vocabulary, or build_drug_era(con, by='legacy') for eras per drug concept)")
        return n
    run_insert(con, "DRUG_ERA (legacy, by drug concept)", """
        INSERT INTO drug_era (
            drug_era_id,
            person_id,
            drug_concept_id,
            drug_era_start_date,
            drug_era_end_date,
            drug_exposure_count,
            gap_days
        )
        WITH exposures AS (
            SELECT
                person_id,
                drug_concept_id,
                drug_exposure_start_date AS start_date,
                COALESCE(drug_exposure_end_date, drug_exposure_start_date) AS end_date
            FROM drug_exposure
            WHERE drug_concept_id != 0 AND drug_exposure_start_date IS NOT NULL
        ),
        lagged AS (
            SELECT
                person_id,
                drug_concept_id,
                start_date,
                end_date,
                MAX(end_date) OVER (
                    PARTITION BY person_id, drug_concept_id
                    ORDER BY start_date, end_date
                    ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
                ) AS prev_max_end_date
            FROM exposures
        ),
        era_starts AS (
            SELECT
                person_id,
                drug_concept_id,
                start_date,
                end_date,
                CASE
                    WHEN prev_max_end_date IS NULL THEN 1
                    WHEN start_date > prev_max_end_date + INTERVAL 30 DAY THEN 1
                    ELSE 0
                END AS is_new_era
            FROM lagged
        ),
        era_groups AS (
            SELECT
                person_id,
                drug_concept_id,
                start_date,
                end_date,
                SUM(is_new_era) OVER (
                    PARTITION BY person_id, drug_concept_id
                    ORDER BY start_date, end_date
                    ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
                ) AS era_group
            FROM era_starts
        )
        SELECT
            ROW_NUMBER() OVER (ORDER BY person_id, drug_concept_id, MIN(start_date)) AS drug_era_id,
            person_id,
            drug_concept_id,
            MIN(start_date) AS drug_era_start_date,
            MAX(end_date) AS drug_era_end_date,
            COUNT(*) AS drug_exposure_count,
            NULL AS gap_days
        FROM era_groups
        GROUP BY person_id, drug_concept_id, era_group;
    """)


def build_condition_era(con):
    """Collapses condition occurrences into continuous eras using standard OHDSI 30-day persistence window."""
    con.execute("DELETE FROM condition_era;")
    run_insert(con, "CONDITION_ERA (synthesized)", """
        INSERT INTO condition_era (
            condition_era_id,
            person_id,
            condition_concept_id,
            condition_era_start_date,
            condition_era_end_date,
            condition_occurrence_count
        )
        WITH conditions AS (
            SELECT
                person_id,
                condition_concept_id,
                condition_start_date AS start_date,
                COALESCE(condition_end_date, condition_start_date) AS end_date
            FROM condition_occurrence
            WHERE condition_concept_id != 0 AND condition_start_date IS NOT NULL
        ),
        lagged AS (
            SELECT
                person_id,
                condition_concept_id,
                start_date,
                end_date,
                MAX(end_date) OVER (
                    PARTITION BY person_id, condition_concept_id
                    ORDER BY start_date, end_date
                    ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
                ) AS prev_max_end_date
            FROM conditions
        ),
        era_starts AS (
            SELECT
                person_id,
                condition_concept_id,
                start_date,
                end_date,
                CASE
                    WHEN prev_max_end_date IS NULL THEN 1
                    WHEN start_date > prev_max_end_date + INTERVAL 30 DAY THEN 1
                    ELSE 0
                END AS is_new_era
            FROM lagged
        ),
        era_groups AS (
            SELECT
                person_id,
                condition_concept_id,
                start_date,
                end_date,
                SUM(is_new_era) OVER (
                    PARTITION BY person_id, condition_concept_id
                    ORDER BY start_date, end_date
                    ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
                ) AS era_group
            FROM era_starts
        )
        SELECT
            ROW_NUMBER() OVER (ORDER BY person_id, condition_concept_id, MIN(start_date)) AS condition_era_id,
            person_id,
            condition_concept_id,
            MIN(start_date) AS condition_era_start_date,
            MAX(end_date) AS condition_era_end_date,
            COUNT(*) AS condition_occurrence_count
        FROM era_groups
        GROUP BY person_id, condition_concept_id, era_group;
    """)


_PACKAGE_URL = "https://github.com/jkylearmstrong/omop-duck-db"


def load_cdm_source(con, cdm_source_name=None, cdm_holder=None, site_id=None, site_anon=None, site_name=None,
                    cdm_etl_reference=_PACKAGE_URL, source_documentation_reference=_PACKAGE_URL):
    """Populates the CDM_SOURCE metadata table with OMOP CDM v5.4.0 concept ID (756265).

    ``cdm_etl_reference`` and ``source_documentation_reference`` default to this package's URL; a site whose database was
    built by its own code (a fork, a private builder) should name that code or its documentation instead.
    """
    con.execute("DELETE FROM cdm_source;")
    if cdm_source_name is None:
        if site_anon is not None:
            cdm_source_name = site_anon
        elif site_name is not None:
            cdm_source_name = site_name
        else:
            cdm_source_name = "PCORnet -> DuckDB OMOP CDM"

    cdm_source_abbreviation = site_anon if site_anon is not None else "PCORNET"

    if cdm_holder is None:
        cdm_holder = site_name if site_name is not None else (site_anon if site_anon is not None else "omop-duck-db")

    src_name_esc = str(cdm_source_name).replace("'", "''")
    src_abbr_esc = str(cdm_source_abbreviation).replace("'", "''")
    holder_esc = str(cdm_holder).replace("'", "''")
    etl_ref_esc = str(cdm_etl_reference).replace("'", "''")
    doc_ref_esc = str(source_documentation_reference).replace("'", "''")

    run_insert(con, "CDM_SOURCE", f"""
        INSERT INTO cdm_source
        SELECT
            '{src_name_esc}' AS cdm_source_name,
            '{src_abbr_esc}' AS cdm_source_abbreviation,
            '{holder_esc}' AS cdm_holder,
            'PCORnet extract mapped to OMOP CDM v5.4 in DuckDB' AS source_description,
            '{doc_ref_esc}' AS source_documentation_reference,
            '{etl_ref_esc}' AS cdm_etl_reference,
            CURRENT_DATE AS source_release_date,
            CURRENT_DATE AS cdm_release_date,
            'v5.4' AS cdm_version,
            756265 AS cdm_version_concept_id,
            COALESCE((SELECT vocabulary_version FROM vocabulary WHERE vocabulary_id = 'None' LIMIT 1), 'Unknown') AS vocabulary_version;
    """)


_ATOMIC_DEPTH = {}


@contextlib.contextmanager
def _atomic(con):
    """Run the block in one transaction (or inside the caller's, if one is already open), rolling back on error (M-23).

    DuckDB aborts the open transaction when a nested ``BEGIN`` fails, so nesting is tracked here instead of probed for.
    """
    key = id(con)
    owner = _ATOMIC_DEPTH.get(key, 0) == 0
    if owner:
        con.execute("BEGIN TRANSACTION")
    _ATOMIC_DEPTH[key] = _ATOMIC_DEPTH.get(key, 0) + 1
    try:
        yield
    except BaseException:
        if owner:
            con.execute("ROLLBACK")
        raise
    else:
        if owner:
            con.execute("COMMIT")
    finally:
        _ATOMIC_DEPTH[key] -= 1
        if _ATOMIC_DEPTH[key] <= 0:
            _ATOMIC_DEPTH.pop(key, None)


_FULL_RELOAD_TABLES = (
    "drug_era", "condition_era", "observation_period", "death", "drug_exposure", "device_exposure", "observation",
    "measurement", "procedure_occurrence", "condition_occurrence", "payer_plan_period", "cost", "visit_occurrence",
    "person_address_history", "person", "location", "provider", "care_site", "cdm_source",
)


def _etl_output_tables(con) -> list[str]:
    """The tables a full-mode ETL fills that already hold rows (empty list for a fresh database)."""
    have = {r[0].lower() for r in con.execute("SELECT table_name FROM information_schema.tables").fetchall()}
    return [t for t in _FULL_RELOAD_TABLES if t in have and fetchone(con.execute(f"SELECT 1 FROM {t} LIMIT 1"))]


def _reset_clinical_tables(con):
    """Empty the tables a full-mode ETL populates so a re-run replaces rather than doubles them (C-02). Includes
    ``device_exposure`` (drug records routed to the Device domain), ``payer_plan_period`` and ``cost`` (encounter fields)."""
    have = {r[0] for r in con.execute("SELECT table_name FROM information_schema.tables").fetchall()}
    con.execute("BEGIN")
    try:
        for t in _FULL_RELOAD_TABLES:
            if t in have:
                con.execute(f"DELETE FROM {t}")
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise


def drop_orphan_person_rows(con) -> dict:
    """Delete clinical rows whose ``person_id`` has no ``person`` row and return the count per table (0.50.0).

    The PCORnet loaders join each source row to ``person`` on ``person_source_value``; a row of a patient missing from
    DEMOGRAPHIC (or with no PATID) would otherwise keep a ``person_id`` that points at nobody. Such a row cannot be
    used by any cohort (no birth date, sex or observation period) and fails the foreign-key checks, so the full
    pipeline drops it here and reports how many it dropped. Every base table of the current schema with a
    ``person_id`` column is checked, except ``person`` itself.
    """
    tables = [r[0] for r in con.execute(
        "SELECT c.table_name FROM duckdb_columns() c JOIN duckdb_tables() t "
        "ON t.database_name = c.database_name AND t.schema_name = c.schema_name AND t.table_name = c.table_name "
        "WHERE c.database_name = current_database() AND c.schema_name = current_schema() "
        "AND lower(c.column_name) = 'person_id' AND lower(c.table_name) <> 'person' ORDER BY c.table_name").fetchall()]
    dropped = {}
    for t in tables:
        n = int(fetchone(con.execute(
            f'SELECT COUNT(*) FROM "{t}" x WHERE NOT EXISTS (SELECT 1 FROM person p WHERE p.person_id = x.person_id)'))[0])
        if n:
            con.execute(f'DELETE FROM "{t}" WHERE NOT EXISTS (SELECT 1 FROM person p WHERE p.person_id = "{t}".person_id)')
            dropped[t] = n
    total = sum(dropped.values())
    detail = ", ".join(f"{t} {n:,}" for t, n in dropped.items())
    log.info(f"Rows of patients missing from DEMOGRAPHIC dropped: {total:,}" + (f" ({detail})" if detail else ""))
    return dropped


def etl_pcornet(
    source_dir,
    db_path="omop_cdm.duckdb",
    build_schema_flag=False,
    memory_limit=None,
    threads=None,
    temp_dir=None,
    central_vocab=None,
    site_id=None,
    site_anon=None,
    site_name=None,
    disambiguate_patids=False,
    auto_resources=False,
    source_format=None,
    strict_source=False,
    key_check="warn",
    key_check_callback=None,
    date_audit_callback=None,
    orphan_callback=None,
    encounter_fields_callback=None,
    use_enrollment="auto",
    enrollment_type_concept_id=0,
    data_cutoff="auto",
    mode="full",
    since=None,
    overwrite=False,
):
    """Run full PCORnet -> OMOP CDM v5.4 pipeline.

    A full run (``mode="full"``) refuses a database that already holds ETL output and raises ``ValueError`` naming the
    tables that have rows, because loading again would replace them. ``overwrite=True`` empties those tables (every table
    in ``_FULL_RELOAD_TABLES``: clinical events, eras, observation periods, person, location, provider, care_site,
    device_exposure, payer_plan_period, cost, cdm_source) and loads afresh. The vocabulary tables are never touched.
    ``mode="append"`` ignores ``overwrite``.

    ``mode="append"`` (with ``since`` = ISO date) adds only newly arrived rows to an existing database: patients,
    providers and encounters already present are skipped (matched on their source values), event rows (diagnosis,
    procedures, labs, vitals, drugs, deaths) dated before ``since`` are skipped, and surrogate keys continue from the
    current maximum. care_site/location are left as they are; observation_period and the eras are derived tables and
    are rebuilt (their ids are regenerated). Encounters are selected by admit date, so an encounter already loaded is
    never duplicated, but a stay admitted before ``since`` and discharged after it is not updated.

    Rows of patients missing from DEMOGRAPHIC are dropped after the clinical tables load (``drop_orphan_person_rows``);
    ``orphan_callback`` receives the ``{table: rows dropped}`` dict.

    Payer, DRG and admitting source are loaded from ENCOUNTER when it has them (``backfill_encounter_fields``). When that step
    fails the build goes on without them, with a warning; ``encounter_fields_callback`` receives ``{"status": "loaded", counts}``
    or ``{"status": "skipped", "error": <exception type>}`` (the CLI writes it to ``run_manifest.json``).

    ``key_check`` ('warn' | 'raise' | 'ignore') compares distinct source ids with distinct surrogate keys at the end
    of the build (FR-C12, see ``omop_etl.key_checks.check_etl_keys``); ``key_check_callback`` receives the list of
    result dicts (the CLI writes them to ``run_manifest.json``).

    ``use_enrollment`` ('auto' | True | False) builds ``observation_period`` from the PCORnet ENROLLMENT file when the
    source has one (see ``build_observation_period``); people without an enrolment record keep the event-span period.

    ``data_cutoff`` (``"auto"`` | ISO date | None) caps observation-period ends (N2): ``"auto"`` (default) uses the
    latest event dated before today, so build-date placeholders do not set period ends; None keeps today.

    ``auto_resources=True`` sizes DuckDB to the host (see ``omop_etl.resources.configure_resources``);
    explicit ``memory_limit`` / ``threads`` / ``temp_dir`` still win over the detected values.

    ``source_dir`` holds ``<table>.csv`` or ``<table>.parquet`` files (see ``omop_etl.source_check``).
    ``strict_source=True`` runs ``check_source`` first and raises ``SourceContractError`` naming any missing
    required table / column instead of null-padding it; ``source_format`` ('csv' | 'parquet') restricts that check.
    """
    if not os.path.isdir(source_dir):
        raise FileNotFoundError(f"Source directory not found: {source_dir}")
    if mode not in ("full", "append"):
        raise ValueError("mode must be 'full' or 'append'.")
    append = mode == "append"
    if append:
        if since is None:
            raise ValueError("mode='append' requires since='YYYY-MM-DD'.")
        since = _iso_date(since, "since")
        if not os.path.exists(db_path):
            raise FileNotFoundError(f"mode='append' needs an existing database: {db_path}")
        if build_schema_flag:
            raise ValueError("build_schema_flag cannot be combined with mode='append'.")
    if strict_source:
        from omop_etl.source_check import check_source

        check_source(source_dir, source_format, raise_on_error=True)

    if disambiguate_patids and site_id is None:
        raise ValueError("disambiguate_patids requires site_id to be specified.")
    if site_id is not None:
        _site_suffix_sql(site_id)  # refuses a site_id that is not a whole number before anything is written

    if not (use_enrollment is True or use_enrollment is False or use_enrollment == "auto"):
        raise ValueError('use_enrollment must be "auto", True or False.')
    if memory_limit and not re.fullmatch(r"\d+(\.\d+)?\s*[A-Za-z]{1,3}", str(memory_limit).strip()):
        raise ValueError(f"memory_limit must look like '8GB', got {memory_limit!r}.")
    if threads:
        threads = int(threads)
    con = duckdb.connect(sanitize_sql_path(db_path))
    if auto_resources:
        from omop_etl.resources import configure_resources

        cfg = configure_resources(con, temp_directory=temp_dir, threads=threads)
        log.info(f"Auto resources: memory_limit={cfg.memory_limit}, threads={cfg.threads}, temp={cfg.temp_directory}")
    if memory_limit:
        con.execute(f"SET memory_limit = '{memory_limit}';")
    if threads:
        con.execute(f"SET threads = {threads};")
    if temp_dir:
        os.makedirs(temp_dir, exist_ok=True)
        con.execute(f"SET temp_directory = '{sanitize_sql_path(temp_dir)}';")

    if central_vocab:
        attach_central_vocabulary(con, central_vocab, temporary=True)

    if build_schema_flag:
        build_schema(con)
    load_macros(con)

    _APPEND.clear()
    if append:
        _APPEND["since"] = since
        if disambiguate_patids:
            _APPEND["patid_suffix"] = _site_suffix_sql(site_id)
        log.info(f"Append mode: new patients/providers/encounters and events dated >= {since}.")
    else:
        loaded = _etl_output_tables(con)
        if loaded and not overwrite:
            con.close()
            raise ValueError(
                f"{db_path} already holds ETL output (rows in: {', '.join(loaded)}). A full run would replace it: pass "
                "overwrite=True (CLI: --overwrite) to empty these tables and load again, or use mode='append' to add new rows."
            )
        if loaded:
            log.info(f"overwrite=True: emptying {len(loaded)} table(s) before loading: {', '.join(loaded)}")
        _reset_clinical_tables(con)
        load_care_site(con, source_dir, site_id=site_id, site_anon=site_anon, site_name=site_name)
    load_provider(con, source_dir)
    load_person(con, source_dir, site_id=site_id, disambiguate_patids=disambiguate_patids)
    if not append:
        load_location(con, source_dir, site_id=site_id, disambiguate_patids=disambiguate_patids)
    date_report: list[dict] = []
    for _rec in (
        load_visit_occurrence(con, source_dir, site_id=site_id, disambiguate_patids=disambiguate_patids),
        load_condition_occurrence(con, source_dir, site_id=site_id, disambiguate_patids=disambiguate_patids),
        load_procedure_occurrence(con, source_dir, site_id=site_id, disambiguate_patids=disambiguate_patids),
        load_measurement(con, source_dir, site_id=site_id, disambiguate_patids=disambiguate_patids),
    ):
        if _rec is not None:
            date_report.append(_rec)
    _vit_res = load_vital(con, source_dir, site_id=site_id, disambiguate_patids=disambiguate_patids)
    if _vit_res.get("date_audit") is not None:
        date_report.append(_vit_res["date_audit"])
    date_report.extend(load_drug_exposure(con, source_dir, site_id=site_id, disambiguate_patids=disambiguate_patids) or [])
    _dth_rec = load_death(con, source_dir, site_id=site_id, disambiguate_patids=disambiguate_patids)
    if _dth_rec is not None:
        date_report.append(_dth_rec)
    with _atomic(con):
        orphans = drop_orphan_person_rows(con)
    if orphan_callback is not None:
        orphan_callback(orphans)
    _enc_path = find_source_file(source_dir, "encounter")
    if _enc_path is not None:  # 0.47.0: payer, DRG and admitting source into payer_plan_period / cost / visit_occurrence
        try:
            from omop_etl.encounter_fields import backfill_encounter_fields

            _enc = backfill_encounter_fields(con, _enc_path, provider=find_source_file(source_dir, "provider"))
            log.info(f"Encounter fields: primary payer {_enc['payer_primary']:,}, DRG {_enc['drg']:,}, admitting source "
                  f"{_enc['admitted_from']:,} visits")
            _enc_status = {"status": "loaded", **{k: v for k, v in _enc.items() if isinstance(v, (int, float))}}
        except Exception as exc:  # an extract without these columns, or an unusual file format: the build goes on without them
            # a warning, not an info line: payer_plan_period, cost and the admitting source stay empty (review item 51)
            log.warning(f"Encounter fields (payer, DRG, admitting source) NOT loaded: {type(exc).__name__}: {exc}. "
                        "payer_plan_period, cost and visit_occurrence.admitted_from_* stay empty.")
            warnings.warn(f"etl_pcornet: encounter fields (payer, DRG, admitting source) were not loaded ({type(exc).__name__}); "
                          "payer_plan_period, cost and the admitting source stay empty.", UserWarning, stacklevel=2)
            _enc_status = {"status": "skipped", "error": type(exc).__name__}
        if encounter_fields_callback is not None:
            encounter_fields_callback(_enc_status)

    _APPEND.clear()
    # the era and observation-period builders each clear their own table, so append mode needs no up-front delete
    cutoff = resolve_max_date(con, data_cutoff)
    enrolled = False
    if use_enrollment in ("auto", True):
        # an inferred cutoff only replaces the build-date fill of open-ended spans; recorded end dates are kept
        inferred = str(data_cutoff).lower() == "auto"
        enrolled = load_enrollment_spans(con, source_dir, site_id=site_id, disambiguate_patids=disambiguate_patids,
                                         max_date=None if inferred else cutoff,
                                         open_end=cutoff if inferred else None) > 0
        if use_enrollment is True and not enrolled:
            raise FileNotFoundError(f"use_enrollment=True but {source_dir} has no ENROLLMENT file with usable rows.")
    with _atomic(con):
        build_observation_period(con, max_date=cutoff, use_enrollment=enrolled, enrollment_type_concept_id=enrollment_type_concept_id)
    if cutoff is not None:
        log.info(f"  -> observation periods capped at the data cutoff {cutoff}"
              + (" (data_cutoff='auto': latest event before today)" if str(data_cutoff).lower() == "auto" else ""))
    else:
        log.info("  -> observation periods not capped (data_cutoff=None): periods may end on the build date; "
              "cap_observation_period(con, cutoff) caps them afterwards")
    with _atomic(con):
        build_drug_era(con)
    with _atomic(con):
        build_condition_era(con)
    if not append:
        with _atomic(con):
            load_cdm_source(con, site_id=site_id, site_anon=site_anon, site_name=site_name)

    if key_check != "ignore" and not append:  # the check compares whole-source ids with whole-table keys
        from omop_etl.key_checks import check_etl_keys

        try:
            report = check_etl_keys(con, source_dir, site_id=site_id, disambiguate_patids=disambiguate_patids,
                                    on_collision=key_check)
        except Exception:
            con.close()
            raise
        for r in report:
            log.info(f"Key check {r['table']}.{r['id_column']}: {r['distinct_ids']} ids -> {r['distinct_keys']} keys "
                  f"({'ok' if r['ok'] else str(r['lost']) + ' lost'}); {r['cdm_table']} rows = {r['cdm_rows']}")
        if key_check_callback is not None:
            key_check_callback(report)

    tot_fb = sum(r["dated_by_fallback"] for r in date_report)
    tot_drop = sum(r["dropped_undated"] for r in date_report)
    log.info(f"Date audit summary: {tot_fb} row(s) dated by fallback, {tot_drop} undated row(s) dropped across {len(date_report)} clinical source table(s).")
    if date_audit_callback is not None:
        date_audit_callback(date_report)

    # which package and stored rules built this database (review item 47): read by check_database_build()
    from omop_etl.db_build import record_build

    record_build(con, "append" if append else "build", detail={"source": "pcornet", "data_cutoff": str(cutoff),
                                                               "use_enrollment": bool(enrolled)})
    con.close()
    log.info("PCORnet ETL complete.")
    return db_path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-dir", required=True, help="Directory containing PCORnet-format CSVs")
    parser.add_argument("--db-path", default="omop_cdm.duckdb", help="Path to the OMOP CDM DuckDB file")
    parser.add_argument("--central-vocab", default=None, help="Optional path to central vocabulary DuckDB to attach with zero-copy views")
    parser.add_argument("--build-schema", action="store_true", help="(Re)create CDM tables before loading")
    parser.add_argument("--memory-limit", default=None, help="DuckDB memory limit (e.g. 16GB)")
    parser.add_argument("--threads", type=int, default=None, help="DuckDB worker threads")
    parser.add_argument("--temp-dir", default=None, help="DuckDB disk spill temporary directory")
    parser.add_argument("--auto-resources", action="store_true", help="Size DuckDB memory_limit (75%% of available RAM), threads and the spill directory to this host")
    parser.add_argument("--site-id", type=int, default=None, help="Numeric site identifier (e.g. 1 to 5)")
    parser.add_argument("--site-anon", default=None, help="Publication pseudonym (e.g. 'Site A')")
    parser.add_argument("--site-name", default=None, help="Optional institutional name or internal descriptor (e.g. 'Hospital System A')")
    parser.add_argument("--disambiguate-patids", action="store_true", help="Suffix PATID with -<site_id> to disambiguate patient IDs across sites")
    parser.add_argument("--key-check", choices=["warn", "raise", "ignore"], default="warn", help="Compare distinct source ids with distinct surrogate keys after the build")
    parser.add_argument("--use-enrollment", choices=["auto", "true", "false"], default="auto", help="Build observation_period from the PCORnet ENROLLMENT file")
    parser.add_argument("--enrollment-type-concept-id", type=int, default=0, help="period_type_concept_id for enrolment-derived periods")
    parser.add_argument("--overwrite", action="store_true", help="Empty the CDM tables of a database that already holds ETL output, then load again")
    args = parser.parse_args()

    etl_pcornet(
        source_dir=args.source_dir,
        db_path=args.db_path,
        build_schema_flag=args.build_schema,
        memory_limit=args.memory_limit,
        threads=args.threads,
        temp_dir=args.temp_dir,
        central_vocab=args.central_vocab,
        site_id=args.site_id,
        site_anon=args.site_anon,
        site_name=args.site_name,
        disambiguate_patids=args.disambiguate_patids,
        auto_resources=args.auto_resources,
        key_check=args.key_check,
        use_enrollment={"auto": "auto", "true": True, "false": False}[args.use_enrollment],
        enrollment_type_concept_id=args.enrollment_type_concept_id,
        overwrite=args.overwrite,
    )


if __name__ == "__main__":
    main()
