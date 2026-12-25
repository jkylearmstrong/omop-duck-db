"""Cohort generation, concept ancestor hierarchy navigation, and phenotyping helpers.

Provides helpers for querying transitive closures in concept_ancestor, performing
concept set algebra, managing the OMOP cohort and cohort_definition tables,
and tracking patient attrition across CONSORT flowchart phenotyping criteria.
"""

from __future__ import annotations

import dataclasses
import datetime
import inspect
import numbers
import os
import re
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

import duckdb
import numpy as np
import pandas as pd
from omop_etl.concept_sets import _hba1c_phenotype_set, concept_set_ids
from omop_etl.sqlsafe import check_ident
from omop_etl._duckdb_compat import fetchone


def ensure_cohort_tables(con: duckdb.DuckDBPyConnection) -> None:
    """Ensures standard OMOP CDM v5.4 cohort and cohort_definition tables exist."""
    con.execute("""
        CREATE TABLE IF NOT EXISTS cohort (
            cohort_definition_id BIGINT NOT NULL,
            subject_id BIGINT NOT NULL,
            cohort_start_date DATE NOT NULL,
            cohort_end_date DATE NOT NULL
        );
        CREATE TABLE IF NOT EXISTS cohort_definition (
            cohort_definition_id BIGINT NOT NULL,
            cohort_definition_name VARCHAR(255) NOT NULL,
            cohort_definition_description VARCHAR,
            definition_type_concept_id INTEGER,
            cohort_definition_syntax VARCHAR,
            subject_concept_id INTEGER,
            cohort_initiation_date DATE
        );
    """)


def get_concept_descendants(
    con: duckdb.DuckDBPyConnection,
    ancestor_concept_ids: int | Sequence[int],
    include_self: bool = True,
    min_levels_of_separation: int = 0,
    max_levels_of_separation: int | None = None,
) -> pd.DataFrame:
    """Queries concept_ancestor to resolve all standard descendants at any distance.
    
    Args:
        con: Active DuckDB connection.
        ancestor_concept_ids: A single concept ID or collection of concept IDs.
        include_self: Whether to include zero-level self mappings.
        min_levels_of_separation: Minimum hierarchy depth (default 0).
        max_levels_of_separation: Maximum hierarchy depth (None = unlimited).
    
    Returns:
        pd.DataFrame: Descendant records with concept metadata.
    """
    if isinstance(ancestor_concept_ids, int):
        ids = [ancestor_concept_ids]
    else:
        ids = list(ancestor_concept_ids)

    if not ids:
        return pd.DataFrame(columns=[
            "ancestor_concept_id", "descendant_concept_id", "min_levels_of_separation",
            "max_levels_of_separation", "concept_name", "vocabulary_id", "concept_code", "standard_concept"
        ])

    in_clause = ", ".join(str(int(i)) for i in ids)
    max_filter = f"AND ca.max_levels_of_separation <= {int(max_levels_of_separation)}" if max_levels_of_separation is not None else ""
    self_filter = "" if include_self else "AND ca.ancestor_concept_id != ca.descendant_concept_id"

    query = f"""
        SELECT 
            ca.ancestor_concept_id,
            ca.descendant_concept_id,
            ca.min_levels_of_separation,
            ca.max_levels_of_separation,
            c.concept_name,
            c.vocabulary_id,
            c.concept_code,
            c.standard_concept
        FROM concept_ancestor ca
        JOIN concept c ON ca.descendant_concept_id = c.concept_id
        WHERE ca.ancestor_concept_id IN ({in_clause})
          AND ca.min_levels_of_separation >= {int(min_levels_of_separation)}
          {max_filter}
          {self_filter}
        ORDER BY ca.ancestor_concept_id, ca.min_levels_of_separation, ca.descendant_concept_id;
    """
    return con.execute(query).df()


def get_concept_ancestors(
    con: duckdb.DuckDBPyConnection,
    descendant_concept_ids: int | Sequence[int],
    include_self: bool = True,
    min_levels_of_separation: int = 0,
    max_levels_of_separation: int | None = None,
) -> pd.DataFrame:
    """Navigates upward through polyhierarchies in concept_ancestor.
    
    Args:
        con: Active DuckDB connection.
        descendant_concept_ids: A single concept ID or collection of concept IDs.
        include_self: Whether to include zero-level self mappings.
        min_levels_of_separation: Minimum hierarchy depth (default 0).
        max_levels_of_separation: Maximum hierarchy depth (None = unlimited).
    
    Returns:
        pd.DataFrame: Ancestor records with concept metadata.
    """
    if isinstance(descendant_concept_ids, int):
        ids = [descendant_concept_ids]
    else:
        ids = list(descendant_concept_ids)

    if not ids:
        return pd.DataFrame(columns=[
            "descendant_concept_id", "ancestor_concept_id", "min_levels_of_separation",
            "max_levels_of_separation", "concept_name", "vocabulary_id", "concept_code", "standard_concept"
        ])

    in_clause = ", ".join(str(int(i)) for i in ids)
    max_filter = f"AND ca.max_levels_of_separation <= {int(max_levels_of_separation)}" if max_levels_of_separation is not None else ""
    self_filter = "" if include_self else "AND ca.ancestor_concept_id != ca.descendant_concept_id"

    query = f"""
        SELECT 
            ca.descendant_concept_id,
            ca.ancestor_concept_id,
            ca.min_levels_of_separation,
            ca.max_levels_of_separation,
            c.concept_name,
            c.vocabulary_id,
            c.concept_code,
            c.standard_concept
        FROM concept_ancestor ca
        JOIN concept c ON ca.ancestor_concept_id = c.concept_id
        WHERE ca.descendant_concept_id IN ({in_clause})
          AND ca.min_levels_of_separation >= {int(min_levels_of_separation)}
          {max_filter}
          {self_filter}
        ORDER BY ca.descendant_concept_id, ca.min_levels_of_separation, ca.ancestor_concept_id;
    """
    return con.execute(query).df()


def get_concept_relationships(
    con: duckdb.DuckDBPyConnection,
    concept_ids: int | Sequence[int],
    relationship_id: str = "Maps to",
) -> pd.DataFrame:
    """Looks up direct concept relationships from concept_relationship."""
    if isinstance(concept_ids, int):
        ids = [concept_ids]
    else:
        ids = list(concept_ids)

    if not ids:
        return pd.DataFrame(columns=[
            "concept_id_1", "concept_id_2", "relationship_id", "concept_name_2",
            "vocabulary_id_2", "concept_code_2", "standard_concept_2"
        ])

    in_clause = ", ".join(str(int(i)) for i in ids)
    rel_esc = str(relationship_id).replace("'", "''")

    query = f"""
        SELECT 
            cr.concept_id_1,
            cr.concept_id_2,
            cr.relationship_id,
            c.concept_name AS concept_name_2,
            c.vocabulary_id AS vocabulary_id_2,
            c.concept_code AS concept_code_2,
            c.standard_concept AS standard_concept_2
        FROM concept_relationship cr
        JOIN concept c ON cr.concept_id_2 = c.concept_id
        WHERE cr.concept_id_1 IN ({in_clause})
          AND cr.relationship_id = '{rel_esc}'
          AND (cr.invalid_reason IS NULL OR cr.invalid_reason = '')
        ORDER BY cr.concept_id_1, cr.concept_id_2;
    """
    return con.execute(query).df()


def resolve_concept_set(
    con: duckdb.DuckDBPyConnection,
    include_concepts: int | Sequence[int] | None = None,
    exclude_concepts: int | Sequence[int] | None = None,
    include_descendants: bool = True,
    exclude_descendants: bool = True,
    patterns: Sequence[Any] | None = None,
    **kwargs,
) -> Any:
    r"""Evaluates concept set algebra or resolves concept patterns with wildcards/regexes.

    If `patterns` is provided, resolves concept patterns via `omop_etl.rollups.resolve_concept_set`.
    Otherwise evaluates standard OHDSI ATLAS concept set algebra: (A ∪ Desc(A) \ (B ∪ Desc(B))).

    Returns:
        list[int] or pd.DataFrame: Resolved standard concept IDs or DataFrame.
    """
    if patterns is not None:
        from omop_etl.rollups import resolve_concept_set as _resolve_patterns
        return _resolve_patterns(con, patterns=patterns, **kwargs)

    if include_concepts is None:
        return []
    if isinstance(include_concepts, int):
        inc_ids = [include_concepts]
    else:
        inc_ids = list(include_concepts)

    if not inc_ids:
        return []

    inc_clause = ", ".join(str(int(i)) for i in inc_ids)

    if include_descendants:
        inc_query = f"""
            SELECT descendant_concept_id AS concept_id 
            FROM concept_ancestor 
            WHERE ancestor_concept_id IN ({inc_clause})
            UNION
            SELECT concept_id FROM concept WHERE concept_id IN ({inc_clause})
        """
    else:
        inc_query = f"SELECT concept_id FROM concept WHERE concept_id IN ({inc_clause})"

    if exclude_concepts:
        if isinstance(exclude_concepts, int):
            exc_ids = [exclude_concepts]
        else:
            exc_ids = list(exclude_concepts)
        exc_clause = ", ".join(str(int(i)) for i in exc_ids)

        if exclude_descendants:
            exc_query = f"""
                SELECT descendant_concept_id AS concept_id 
                FROM concept_ancestor 
                WHERE ancestor_concept_id IN ({exc_clause})
                UNION
                SELECT concept_id FROM concept WHERE concept_id IN ({exc_clause})
            """
        else:
            exc_query = f"SELECT concept_id FROM concept WHERE concept_id IN ({exc_clause})"

        final_query = f"({inc_query}) EXCEPT ({exc_query}) ORDER BY 1;"
    else:
        final_query = f"({inc_query}) ORDER BY 1;"

    res = con.execute(final_query).fetchall()
    return [row[0] for row in res]


def create_cohort(
    con: duckdb.DuckDBPyConnection,
    cohort_id: int,
    cohort_name: str,
    cohort_description: str | None = None,
    entry_sql: str | None = None,
    exit_rule: str = "fixed_days",
    exit_offset_days: int = 0,
) -> int:
    """Materializes a cohort into the OMOP cohort and cohort_definition tables.
    
    Args:
        con: Active DuckDB connection.
        cohort_id: Integer identifier for this cohort.
        cohort_name: Display name.
        cohort_description: Optional detailed description.
        entry_sql: SQL selecting qualifying events. Must project `person_id` (or `subject_id`)
                   and `start_date` (or `cohort_start_date`), and optionally `end_date`. Rows that give the same
                   subject, start and end are stored once.
        exit_rule: Exit strategy ('fixed_days' or 'from_query').
        exit_offset_days: Offset added to start_date when exit_rule='fixed_days'.
    
    Returns:
        int: Number of cohort records inserted.
    """
    ensure_cohort_tables(con)

    name_esc = cohort_name.replace("'", "''")
    desc_esc = (cohort_description or "").replace("'", "''")

    con.execute(f"DELETE FROM cohort_definition WHERE cohort_definition_id = {int(cohort_id)};")
    con.execute(f"""
        INSERT INTO cohort_definition (
            cohort_definition_id,
            cohort_definition_name,
            cohort_definition_description,
            definition_type_concept_id,
            cohort_definition_syntax,
            subject_concept_id,
            cohort_initiation_date
        ) VALUES (
            {int(cohort_id)},
            '{name_esc}',
            '{desc_esc}',
            0,
            NULL,
            0,
            DATE '{datetime.date.today().isoformat()}'
        );
    """)

    con.execute(f"DELETE FROM cohort WHERE cohort_definition_id = {int(cohort_id)};")

    if entry_sql is None:
        return 0

    cols_info = con.execute(f"DESCRIBE ({entry_sql})").fetchall()
    actual_cols = {c[0].upper(): c[0] for c in cols_info}

    subj_col = None
    for cand in ["SUBJECT_ID", "PERSON_ID", "PATID"]:
        if cand in actual_cols:
            subj_col = actual_cols[cand]
            break
    if subj_col is None:
        subj_col = cols_info[0][0]

    start_col = None
    for cand in ["COHORT_START_DATE", "START_DATE", "INDEX_DATE", "CONDITION_START_DATE", "DRUG_EXPOSURE_START_DATE", "PROCEDURE_DATE", "VISIT_START_DATE"]:
        if cand in actual_cols:
            start_col = actual_cols[cand]
            break
    if start_col is None:
        start_col = cols_info[1][0] if len(cols_info) > 1 else cols_info[0][0]

    end_col = None
    for cand in ["COHORT_END_DATE", "END_DATE", "CONDITION_END_DATE", "DRUG_EXPOSURE_END_DATE", "VISIT_END_DATE"]:
        if cand in actual_cols:
            end_col = actual_cols[cand]
            break

    if exit_rule == "fixed_days":
        end_date_expr = f'CAST("{start_col}" AS DATE) + {int(exit_offset_days)}'
    else:
        end_date_expr = f'COALESCE(CAST("{end_col}" AS DATE), CAST("{start_col}" AS DATE))' if end_col else f'CAST("{start_col}" AS DATE)'

    insert_sql = f"""
        INSERT INTO cohort (
            cohort_definition_id,
            subject_id,
            cohort_start_date,
            cohort_end_date
        )
        SELECT DISTINCT
            {int(cohort_id)} AS cohort_definition_id,
            CAST("{subj_col}" AS BIGINT) AS subject_id,
            CAST("{start_col}" AS DATE) AS cohort_start_date,
            {end_date_expr} AS cohort_end_date
        FROM ({entry_sql}) raw_entry
        WHERE "{subj_col}" IS NOT NULL AND "{start_col}" IS NOT NULL;
    """
    con.execute(insert_sql)
    n = fetchone(con.execute(f"SELECT COUNT(*) FROM cohort WHERE cohort_definition_id = {int(cohort_id)};"))[0]
    return n


def compute_attrition(
    con: duckdb.DuckDBPyConnection,
    cohort_id: int,
    steps: Sequence[tuple[str, str]],
    count_stays: bool = False,
) -> pd.DataFrame:
    """Tracks patient attrition across sequential CONSORT inclusion/exclusion steps.

    With ``count_stays=True`` (used for ``define_study_cohort(one_per_patient=False)``) and steps that return a
    ``visit_occurrence_id`` column, ``stays_retained`` and ``stays_dropped`` are added beside the patient counts.

    Args:
        con: Active DuckDB connection.
        cohort_id: Cohort ID being evaluated.
        steps: List of (step_name, step_query) where step_query returns eligible subjects.
               The query may reference `_step_current` to filter down from the previous step.
    
    Returns:
        pd.DataFrame: Table with columns [step_number, step_name, subjects_retained, subjects_dropped, percent_retained].
    """
    records = []
    con.execute("DROP TABLE IF EXISTS _step_current;")

    prev_count = None
    initial_count = None

    prev_stays = None
    for i, (step_name, step_query) in enumerate(steps, start=1):
        if i == 1:
            con.execute(f"CREATE TEMPORARY TABLE _step_current AS {step_query};")
        else:
            con.execute(f"CREATE TEMPORARY TABLE _step_next AS {step_query};")
            con.execute("DROP TABLE _step_current;")
            con.execute("ALTER TABLE _step_next RENAME TO _step_current;")

        cols_info = con.execute("DESCRIBE _step_current").fetchall()
        actual_cols = {c[0].upper(): c[0] for c in cols_info}
        subj_col = actual_cols.get("SUBJECT_ID", actual_cols.get("PERSON_ID", actual_cols.get("PATID", cols_info[0][0])))
        current_count = fetchone(con.execute(f'SELECT COUNT(DISTINCT "{subj_col}") FROM _step_current'))[0]

        stays = None
        if count_stays and "VISIT_OCCURRENCE_ID" in actual_cols:
            stays = fetchone(con.execute(
                f'SELECT COUNT(DISTINCT "{actual_cols["VISIT_OCCURRENCE_ID"]}") FROM _step_current'))[0]

        if i == 1:
            initial_count = current_count
            prev_count = current_count
            dropped = 0
            pct = 100.0 if initial_count > 0 else 0.0
        else:
            dropped = max(0, prev_count - current_count)
            pct = round((current_count / initial_count * 100.0), 2) if initial_count and initial_count > 0 else 0.0
            prev_count = current_count

        records.append({
            "step_number": i,
            "step_name": step_name,
            "subjects_retained": current_count,
            "subjects_dropped": dropped,
            "percent_retained": pct,
        })
        if stays is not None:
            records[-1]["stays_retained"] = stays
            records[-1]["stays_dropped"] = 0 if i == 1 or prev_stays is None else max(0, prev_stays - stays)
        prev_stays = stays

    con.execute("DROP TABLE IF EXISTS _step_current;")
    return pd.DataFrame(records)


def combine_cohorts(
    con: duckdb.DuckDBPyConnection,
    new_cohort_id: int,
    cohort_id_a: int,
    cohort_id_b: int,
    operation: str = "UNION",
    name: str | None = None,
    description: str | None = None,
) -> int:
    """Combines two cohorts using set operations (UNION, INTERSECT, DIFFERENCE)."""
    ensure_cohort_tables(con)
    op = operation.strip().upper()
    if op not in ("UNION", "INTERSECT", "DIFFERENCE", "EXCEPT"):
        raise ValueError(f"Unsupported operation '{operation}'. Use UNION, INTERSECT, or DIFFERENCE.")

    sql_op = "EXCEPT" if op == "DIFFERENCE" else op
    name = name or f"Cohort {new_cohort_id} ({op} of {cohort_id_a} and {cohort_id_b})"

    entry_sql = f"""
        SELECT subject_id, cohort_start_date, cohort_end_date FROM cohort WHERE cohort_definition_id = {int(cohort_id_a)}
        {sql_op}
        SELECT subject_id, cohort_start_date, cohort_end_date FROM cohort WHERE cohort_definition_id = {int(cohort_id_b)}
    """
    return create_cohort(
        con,
        cohort_id=new_cohort_id,
        cohort_name=name,
        cohort_description=description,
        entry_sql=entry_sql,
        exit_rule="from_query",
    )


def get_cohort_summary(
    con: duckdb.DuckDBPyConnection,
    cohort_id: int | None = None,
) -> pd.DataFrame:
    """Returns summary metrics (subject count, record count, min/max start dates, mean duration)."""
    ensure_cohort_tables(con)
    filter_clause = f"WHERE c.cohort_definition_id = {int(cohort_id)}" if cohort_id is not None else ""

    query = f"""
        SELECT 
            c.cohort_definition_id,
            COALESCE(cd.cohort_definition_name, 'Cohort ' || c.cohort_definition_id) AS cohort_name,
            COUNT(DISTINCT c.subject_id) AS total_subjects,
            COUNT(*) AS total_records,
            MIN(c.cohort_start_date) AS min_start_date,
            MAX(c.cohort_start_date) AS max_start_date,
            ROUND(AVG(c.cohort_end_date - c.cohort_start_date), 1) AS mean_duration_days
        FROM cohort c
        LEFT JOIN cohort_definition cd ON c.cohort_definition_id = cd.cohort_definition_id
        {filter_clause}
        GROUP BY c.cohort_definition_id, cd.cohort_definition_name
        ORDER BY c.cohort_definition_id;
    """
    return con.execute(query).df()


# ======================================================================================================
# Study-cohort engine
#
# One parameterised SQL generator shared by define_study_cohort, build_readmission_cohort and
# build_end_of_life_cohort. The two legacy builders are thin wrappers that pin the conventions they have
# always used (see _READMISSION_CONVENTIONS / _END_OF_LIFE_CONVENTIONS); the golden-file tests in
# tests/test_define_study_cohort.py guarantee their results did not change.
# ======================================================================================================

# "inpatient" is every inpatient stay: Inpatient Visit (9201) and Emergency Room and Inpatient Visit (262, PCORnet EI
# encounters), as in the shipped Circe target cohort. "inpatient_only" (9201 alone) is what "inpatient" meant before 0.50.0.
_VISIT_TYPE_CONCEPTS = {"inpatient": (262, 9201), "inpatient_only": (9201,), "emergency": (9203,), "outpatient": (9202,)}
_SAMPLING_RULES = ("first", "earliest", "last", "random", "stable_random")
_AGE_METHODS = ("completed_years", "year_difference")
_DEATH_SOURCES = ("death_table", "discharge_disposition")
_FOLLOWUP_EVIDENCE = ("observation_period", "visit", "measurement", "condition", "drug", "death")
_MORTALITY_TYPES = ("in_hospital", "post_discharge", "fixed_window", "composite_readmit_or_death")
_STUDY_TMP_TABLE = "_study_cohort_tmp"

# Conventions of build_readmission_cohort: only the index stay's own discharge disposition ('Patient died')
# and the death table count as death; follow-up is evidenced by later encounters or clinical records.
_READMISSION_CONVENTIONS = {
    "death_ids": (4216643,),
    "death_sources": ("death_table",),
    "evidence": ("visit", "measurement", "condition", "drug"),
    # Off by default so the pinned attrition steps of the RFC example do not change. A transfer to another acute-care
    # hospital (PCORnet DISCHARGE_STATUS 'IP', written as 8717 'Inpatient Hospital' by the PCORnet ETL) is not a
    # discharge to the community; build_ederri_diabetes_cohort turns the exclusion on.
    "transfer_ids": (),
}
# Conventions of build_end_of_life_cohort: death is the earliest date across the death table and every
# visit discharged to a death concept; follow-up is also evidenced by observation periods and by a death
# at/after the horizon. NOTE: 4155309 is kept for backwards compatibility only (pinned by golden files). In the Athena vocabulary it is
# 'Ileal part' (an anatomic site); older versions of this package's PCORnet ETL wrote it for 'discharged against medical
# advice' (now 32216), so databases built before that fix count AMA stays as deaths here. Pass death_discharge_concept_ids=(4216643,) to count only 'Patient died'.
_END_OF_LIFE_CONVENTIONS = {
    "death_ids": (4216643, 4155309),
    "death_sources": _DEATH_SOURCES,
    "evidence": _FOLLOWUP_EVIDENCE,
    "transfer_ids": (),
}
# (outcome family) -> (min_los_days, exclude_in_hospital_death) used when the caller passes "auto"
_AUTO_STAY_RULES = {
    "none": (1, True),
    "readmission": (1, True),
    "post_discharge": (1, True),
    "composite": (1, True),
    "in_hospital": (0, False),
    "fixed_window": (None, False),
}
_MORTALITY_FAMILIES = ("in_hospital", "post_discharge", "fixed_window", "composite")

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ALL_CAUSE_RE = re.compile(r"^all_cause_readmission(?:_(\d+)d)?$")


@dataclass(frozen=True)
class _StudySpec:
    """Fully resolved, validated definition handed to the SQL generators."""

    cohort_id: int
    outcome: str  # none | readmission | in_hospital | post_discharge | fixed_window | composite
    label: str  # value written to the target_outcome / mortality_type column
    schema: str | None = None
    visit_ids: tuple[int, ...] | None = (9201,)
    outcome_visit_ids: tuple[int, ...] = (9201,)
    study_start: str | None = None
    study_end: str | None = None
    min_age: int | None = 18
    age_method: str = "completed_years"
    min_los_days: int | None = 1
    washin_days: int = 365
    exclude_death: bool = True
    death_ids: tuple[int, ...] = (4216643,)
    death_sources: tuple[str, ...] = ("death_table",)
    transfer_ids: tuple[int, ...] = ()
    still_in_hospital: tuple[str, ...] = ()  # discharge source values meaning "still in hospital" (PCORnet SH); excluded
    window_days: int | None = 30
    gap_days: int = 0
    verified: bool = True
    evidence: tuple[str, ...] = _FOLLOWUP_EVIDENCE
    rule: str = "random"
    seed: int = 42
    pinned_keys: bool = False  # prefer stays listed in the _study_pinned_keys temp table (see persist_keys)
    require_diabetes: bool = False
    diabetes_drug_rule: str = "names"                  # names | atc_a10 | rxnorm_cuis (medication arm of the phenotype)
    diabetes_drug_ancestors: tuple[int, ...] = ()     # atc_a10: the ancestor concept; rxnorm_cuis: the listed concepts
    concept_ancestor_ref: str | None = None           # resolved concept_ancestor table for those rules
    diabetes_drug_records: str = "all"                # all | prescribed | prescribed_not_pregnant (drug records the medication arm reads)
    diabetes_ancestor_ref: str | None = None          # the same for the diagnosis arm (None: listed concept ids only)
    metformin_only_pcos: str | None = None            # PCOS concept set of the metformin-only exclusion, or None
    metformin_only_keep_hba1c: bool = False           # an HbA1c >= 6.5 % keeps a patient of that exclusion
    one_per_patient: bool = True                      # False keeps every eligible stay (adds stay_rank)
    visit_table: str | None = None                    # stands in for visit_occurrence (the merged episodes of merge_episodes_days)
    death_completes_followup: bool = False            # readmission_estimand="population": a death after discharge verifies follow-up


# ---- identifier / literal helpers -------------------------------------------------------------------

def _sql_str(value: Any) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _int_list(ids: Sequence[int]) -> str:
    return ", ".join(str(int(x)) for x in ids)


def _quote_ident_path(name: Any, what: str, max_parts: int) -> str:
    """Validates ``name`` as dot-separated plain identifiers and returns it double-quoted."""
    if not isinstance(name, str) or not name:
        raise ValueError(f"{what} must be a non-empty string, got {name!r}.")
    parts = name.split(".")
    if len(parts) > max_parts or not all(_IDENT_RE.match(p) for p in parts):
        raise ValueError(
            f"Invalid {what} {name!r}: use up to {max_parts} dot-separated names made of letters, digits and underscores."
        )
    return ".".join(f'"{p}"' for p in parts)


def _tbl(spec: _StudySpec, name: str) -> str:
    if name == "visit_occurrence" and spec.visit_table:
        return spec.visit_table
    return name if spec.schema is None else f"{_quote_ident_path(spec.schema, 'schema', 2)}.{name}"


# ---- SQL generators ---------------------------------------------------------------------------------

_STUDY_PINNED_TABLE = "_study_pinned_keys"
_STUDY_METFORMIN_TABLE = "_study_metformin_only"


_DIABETES_DRUG_RULES = ("names", "atc_a10", "rxnorm_cuis")
_ATC_A10_CONCEPT = 21600712
_DIABETES_DRUG_RECORDS = ("all", "prescribed", "prescribed_not_pregnant")
#: Drug types that are prescriptions: EHR prescription, prescription written, EHR (as in ``integrity``'s drug-type check).
_PRESCRIBED_DRUG_TYPES = (32838, 38000177, 32817)


def _read_cuis(value: Any) -> list[str]:
    """RxNorm CUIs from a sequence or a text/CSV file (quotes and other characters around the digits are ignored)."""
    if isinstance(value, (str, os.PathLike)) and Path(value).exists():
        text = Path(value).read_text(encoding="utf-8", errors="replace")
        items = re.findall(r"\d+", text)
    elif isinstance(value, (str, os.PathLike)):
        raise ValueError(f"diabetes_rxnorm_cuis file {str(value)!r} does not exist.")
    else:
        items = [str(int(v)) for v in value]
    cuis = sorted(set(items))
    if not cuis:
        raise ValueError("diabetes_rxnorm_cuis is empty.")
    return cuis


def _resolve_diabetes_drug_rule(con, rule: Any, cuis: Any, schema: str | None) -> tuple[tuple[int, ...], str | None]:
    """Validates the medication-arm rule of the diabetes phenotype; returns (concept ids, concept_ancestor reference)."""
    if rule not in _DIABETES_DRUG_RULES:
        raise ValueError(f"diabetes_drug_rule must be one of {_DIABETES_DRUG_RULES}; got {rule!r}.")
    if rule != "rxnorm_cuis" and cuis is not None:
        raise ValueError("diabetes_rxnorm_cuis is only used with diabetes_drug_rule='rxnorm_cuis'.")
    if rule == "names":
        return (), None
    from omop_etl.exclusions import resolve_concept_ancestor_ref

    ca = resolve_concept_ancestor_ref(con, schema)
    if ca is None:
        raise ValueError(f"diabetes_drug_rule={rule!r} needs a vocabulary with concept_ancestor on this connection "
                         "(load or attach it, e.g. omop_connect()).")
    if rule == "atc_a10":
        if fetchone(con.execute(f"SELECT 1 FROM {ca} WHERE ancestor_concept_id = {_ATC_A10_CONCEPT} LIMIT 1")) is None:
            raise ValueError("concept_ancestor has no descendants of ATC A10 (concept 21600712); the ATC vocabulary is missing.")
        return (_ATC_A10_CONCEPT,), ca
    if cuis is None:
        raise ValueError("diabetes_drug_rule='rxnorm_cuis' needs diabetes_rxnorm_cuis (a list of RxNorm CUIs or a file of them).")
    wanted = _read_cuis(cuis)
    concept = ca[: -len("concept_ancestor")] + "concept"
    codes = ", ".join(_sql_str(c) for c in wanted)
    ids = [int(r[0]) for r in con.execute(
        f"SELECT concept_id FROM {concept} WHERE vocabulary_id = 'RxNorm' AND concept_code IN ({codes})").fetchall()]
    if not ids:
        raise ValueError("None of diabetes_rxnorm_cuis is an RxNorm concept_code in this vocabulary.")
    missing = len(wanted) - len(ids)
    if missing > 0:
        warnings.warn(f"diabetes_rxnorm_cuis: {missing} of {len(wanted)} CUIs are not RxNorm concepts in this vocabulary and "
                      "are ignored.", UserWarning, stacklevel=3)
    return tuple(sorted(ids)), ca


def _resolve_diabetes_drug_records(con, records: Any, schema: str | None) -> str:
    """Validates ``diabetes_drug_records``; a prescriptions-only choice on a database without one is an error, not an empty arm."""
    if records not in _DIABETES_DRUG_RECORDS:
        raise ValueError(f"diabetes_drug_records must be one of {_DIABETES_DRUG_RECORDS}; got {records!r}.")
    if records != "all":
        table = f"{schema}.drug_exposure" if schema else "drug_exposure"
        if fetchone(con.execute(f"SELECT 1 FROM {table} WHERE drug_type_concept_id IN ({_int_list(_PRESCRIBED_DRUG_TYPES)}) LIMIT 1")) is None:
            raise ValueError(f"diabetes_drug_records={records!r}: drug_exposure has no prescription record (drug_type_concept_id "
                             f"{_int_list(_PRESCRIBED_DRUG_TYPES)}), so the medication criterion would find nobody.")
    return records


def _create_metformin_only_table(con, spec: "_StudySpec") -> None:
    from omop_etl.exclusions import metformin_only_sql, resolve_concept_ancestor_ref

    ca = resolve_concept_ancestor_ref(con, spec.schema)
    if ca is None:
        from omop_etl.data_gaps import DataGapWarning
        warnings.warn(DataGapWarning("exclude_metformin_only_prediabetes_pcos: no usable concept_ancestor was found on this connection "
                                     "(including attached vocabulary catalogs), so descendant concepts are not resolved and the concept "
                                     "sets are limited to the listed ids and source-value patterns; the cohort will differ from one "
                                     "built with the vocabulary. Attach or load the vocabulary (e.g. omop_connect()).", "vocabulary"),
                      stacklevel=3)
    con.execute(f"CREATE OR REPLACE TEMP TABLE {_STUDY_METFORMIN_TABLE} AS SELECT person_id FROM "
                f"({metformin_only_sql(spec.metformin_only_pcos, spec.schema, ca, spec.metformin_only_keep_hba1c)})")


def _warn_unmapped_transfer_discharge(con, spec: "_StudySpec") -> None:
    """Warns when the transfer exclusion is set but no stay carries a transfer concept id (databases built before the
    ETL mapped discharge status 'IP' to 8717 hold 0, so the exclusion would silently do nothing)."""
    if not spec.transfer_ids:
        return
    vo = _tbl(spec, "visit_occurrence")
    try:
        hit = fetchone(con.execute(
            f"SELECT 1 FROM {vo} WHERE discharged_to_concept_id IN ({_int_list(spec.transfer_ids)}) LIMIT 1"))
        if hit is not None:
            return
        unmapped = fetchone(con.execute(
            f"SELECT 1 FROM {vo} WHERE COALESCE(discharged_to_concept_id, 0) = 0 "
            "AND UPPER(TRIM(discharged_to_source_value)) = 'IP' LIMIT 1"))
    except duckdb.Error:
        return
    if unmapped is not None:
        from omop_etl.data_gaps import DataGapWarning
        warnings.warn(DataGapWarning(
            f"transfer_discharge_concept_ids={list(spec.transfer_ids)} matches no stay, but visits with "
            "discharged_to_source_value = 'IP' have discharged_to_concept_id 0 (the database predates the ETL mapping "
            "to 8717), so the transfer exclusion removes nothing. Run remap_discharge_status(con) to recode them.", "transfer"),
            stacklevel=3)


def check_observation_period_ends(con: duckdb.DuckDBPyConnection, warn: bool = True, min_ratio: float = 10.0,
                                  min_periods: int = 5) -> dict:
    """Flags observation periods that pile up on one end date, the signature of events filled with the build date.

    The latest period-end date is compared with the median number of periods ending per day over the preceding 30 days
    that have any. It is flagged when at least ``min_periods`` periods end on it and the count is ``min_ratio`` times that
    median (a genuine data cutoff holds about one ordinary day of ends). The share of all periods is deliberately not
    tested: 33 ends against a typical day of 1 is unmistakable even when it is 0.015% of 200,000 periods. Returns
    ``{"flagged": bool, "end_date": ..., "periods": n, "total": N, "typical_daily": m}``; with ``warn=True`` a flagged
    result also raises a ``UserWarning`` naming :func:`omop_etl.build_omop_cdm.cap_observation_period`. Never raises:
    a database without ``observation_period`` returns ``{"flagged": False}``.
    """
    try:
        total = fetchone(con.execute("SELECT COUNT(*) FROM observation_period"))[0]
        rows = con.execute("""SELECT observation_period_end_date d, COUNT(*) n FROM observation_period
                              WHERE observation_period_end_date IS NOT NULL GROUP BY 1 ORDER BY 1 DESC LIMIT 31""").fetchall()
    except duckdb.Error:
        return {"flagged": False}
    if not rows or not total:
        return {"flagged": False}
    last, n_last = rows[0]
    prior = sorted(n for _, n in rows[1:])
    typical = float(prior[len(prior) // 2]) if prior else 0.0
    flagged = bool(n_last >= min_periods and n_last >= min_ratio * max(typical, 1.0))
    if flagged and warn:
        warnings.warn(f"{n_last} of {total} observation periods end on {last}, about {n_last / max(typical, 1.0):.0f} times "
                      "a typical day, which usually means source events were filled with the build date. Follow-up and "
                      "lookback windows are unreliable at that end; cap them with "
                      "omop_etl.build_omop_cdm.cap_observation_period(con, cutoff).", UserWarning, stacklevel=3)
    return {"flagged": flagged, "end_date": last, "periods": int(n_last), "total": int(total), "typical_daily": typical}


def remap_discharge_status(con: duckdb.DuckDBPyConnection, schema: str | None = None,
                           concept_id: int = 8717, dry_run: bool = False, as_view: bool = False,
                           view_name: str = "visit_occurrence_recoded") -> int:
    """Recodes transfer visits in a database built before the PCORnet ETL mapped discharge status 'IP' to 8717.

    Sets ``discharged_to_concept_id`` to ``concept_id`` for visits whose ``discharged_to_source_value`` is 'IP'
    (case-insensitive, whitespace ignored) and whose concept id is NULL or 0. Idempotent. Needs write access, except
    with ``dry_run=True``, which only counts the visits that would be recoded and works on a read-only connection.

    ``as_view=True`` writes nothing to the database: it creates a TEMP view ``view_name`` (default
    ``visit_occurrence_recoded``) with the same columns as ``visit_occurrence`` and the recoded concept id, for read-only
    production databases. Pass ``view_name="visit_occurrence"`` to make the view shadow the table for unqualified
    queries on this connection (``define_study_cohort`` then sees the recode); the view disappears with the connection.

    Returns the number of visits recoded (or, with ``dry_run`` or ``as_view``, that are or would be recoded).
    """
    vo = f"{schema}.visit_occurrence" if schema else "visit_occurrence"
    where = ("COALESCE(discharged_to_concept_id, 0) = 0 AND UPPER(TRIM(discharged_to_source_value)) = 'IP'")
    n = fetchone(con.execute(f"SELECT COUNT(*) FROM {vo} WHERE {where}"))[0]
    if as_view:
        if dry_run:
            return int(n)
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(view_name)):
            raise ValueError(f"view_name must be a plain identifier, got {view_name!r}.")
        if schema:
            base = vo
        else:    # fully qualified, so a view named visit_occurrence does not refer to itself
            cat, sch = fetchone(con.execute("SELECT current_database(), current_schema()"))
            base = f'"{cat}"."{sch}".visit_occurrence'
        con.execute(f"""CREATE OR REPLACE TEMP VIEW {view_name} AS
                        SELECT * REPLACE (CASE WHEN {where} THEN {int(concept_id)} ELSE discharged_to_concept_id END
                                          AS discharged_to_concept_id)
                        FROM {base}""")
        return int(n)
    if n and not dry_run:
        con.execute(f"UPDATE {vo} SET discharged_to_concept_id = {int(concept_id)} WHERE {where}")
    return int(n)


_SAMPLE_STAY_RULES = {"random": "stable_random", "earliest": "first", "latest": "last", "all": "stable_random",
                      "first": "first", "last": "last"}


def _study_order_by(rule: str, seed: int, pinned: bool = False) -> str:
    pin = (f"(f.visit_occurrence_id IN (SELECT visit_occurrence_id FROM {_STUDY_PINNED_TABLE})) DESC, "
           if pinned else "")
    return pin + _study_order_by_rule(rule, seed)


def _study_order_by_rule(rule: str, seed: int) -> str:
    if rule == "random":
        return f"hash(f.visit_occurrence_id, {int(seed)}), f.visit_occurrence_id"
    if rule == "stable_random":
        # MD5 is specified by RFC 1321 and stable across DuckDB versions, unlike hash() (FR-D2).
        return f"md5_number_lower(CAST(f.visit_occurrence_id AS VARCHAR) || ':{int(seed)}'), f.visit_occurrence_id"
    if rule in ("first", "earliest"):
        return "f.visit_start_date ASC, f.visit_occurrence_id ASC"
    if rule == "last":
        return "f.visit_start_date DESC, f.visit_occurrence_id DESC"
    raise ValueError(f"Unsupported sampling rule '{rule}'. Use 'first' (alias 'earliest'), 'last', 'random' or 'stable_random'.")


def _study_age_expr(spec: _StudySpec) -> str:
    dob = "make_date(p.year_of_birth, COALESCE(p.month_of_birth, 1), COALESCE(p.day_of_birth, 1))"
    fn = "date_diff" if spec.age_method == "year_difference" else "date_sub"
    return f"{fn}('year', {dob}, v.visit_start_date)"


def _study_anchor(spec: _StudySpec) -> str:
    """Date the outcome / follow-up windows are measured from: index start (fixed window) or discharge."""
    return "e.visit_start_date" if spec.outcome == "fixed_window" else "e.visit_end_date"


def _study_followup_applicable(spec: _StudySpec) -> bool:
    """Verified follow-up needs a horizon and is not defined for in-hospital outcomes."""
    return spec.outcome != "in_hospital" and spec.window_days is not None


def _study_conditions(spec: _StudySpec) -> list[tuple[str, str]]:
    """Index-stay eligibility criteria as (label, SQL predicate on v / p / pd), in attrition order."""
    conds: list[tuple[str, str]] = []
    if spec.visit_ids is None:
        conds.append(("Any visit type", "1=1"))
    else:
        ids = _int_list(spec.visit_ids)
        conds.append((f"Index visit type in ({ids})", f"v.visit_concept_id IN ({ids})"))

    if spec.study_start is not None or spec.study_end is not None:
        parts = []
        if spec.study_start is not None:
            parts.append(f"v.visit_start_date >= DATE '{spec.study_start}'")
        if spec.study_end is not None:
            parts.append(f"v.visit_start_date <= DATE '{spec.study_end}'")
        if spec.study_start is not None and spec.study_end is not None:
            label = f"Index visit start between {spec.study_start} and {spec.study_end} (inclusive)"
        elif spec.study_start is not None:
            label = f"Index visit start on or after {spec.study_start}"
        else:
            label = f"Index visit start on or before {spec.study_end}"
        conds.append((label, " AND ".join(parts)))

    if spec.min_age is not None:
        conds.append((f"Age >= {int(spec.min_age)} years at index", f"{_study_age_expr(spec)} >= {int(spec.min_age)}"))

    if spec.min_los_days is not None:
        n = int(spec.min_los_days)
        conds.append((f"Length of stay >= {n} day(s)", f"date_diff('day', v.visit_start_date, v.visit_end_date) >= {n}"))

    if spec.washin_days and int(spec.washin_days) > 0:
        w = int(spec.washin_days)
        op, vo = _tbl(spec, "observation_period"), _tbl(spec, "visit_occurrence")
        conds.append((
            f"Prior observation >= {w} days (wash-in)",
            f"""(
                EXISTS (
                    SELECT 1 FROM {op} op
                    WHERE op.person_id = v.person_id
                      AND op.observation_period_start_date <= (v.visit_start_date - {w})
                      AND op.observation_period_end_date >= v.visit_start_date
                )
                OR EXISTS (
                    SELECT 1 FROM {vo} pv
                    WHERE pv.person_id = v.person_id
                      AND pv.visit_occurrence_id != v.visit_occurrence_id
                      AND pv.visit_start_date <= (v.visit_start_date - {w})
                )
            )""",
        ))

    if spec.exclude_death:
        d = _int_list(spec.death_ids)
        conds.append((
            "No in-hospital death at index stay",
            f"COALESCE(v.discharged_to_concept_id, 0) NOT IN ({d}) AND (pd.death_date IS NULL OR pd.death_date > v.visit_end_date)",
        ))
    else:
        conds.append(("Alive at index admission", "(pd.death_date IS NULL OR pd.death_date >= v.visit_start_date)"))
    if spec.transfer_ids:
        conds.append((
            "Not transferred to another acute-care hospital",
            f"COALESCE(v.discharged_to_concept_id, 0) NOT IN ({_int_list(spec.transfer_ids)})",
        ))
    if spec.still_in_hospital:
        conds.append((
            "Discharged (not still in hospital)",
            f"UPPER(TRIM(COALESCE(v.discharged_to_source_value, ''))) NOT IN ({', '.join(_sql_str(x) for x in spec.still_in_hospital)})",
        ))
    if spec.metformin_only_pcos:
        conds.append((
            "Not metformin-only prediabetes / PCOS (patient-level)",
            f"v.person_id NOT IN (SELECT person_id FROM {_STUDY_METFORMIN_TABLE})",
        ))

    if getattr(spec, "require_diabetes", False):
        co, de, meas = _tbl(spec, "condition_occurrence"), _tbl(spec, "drug_exposure"), _tbl(spec, "measurement")
        drug_arm = _diabetes_drug_sql(spec.diabetes_drug_rule, spec.diabetes_drug_ancestors,
                                      spec.concept_ancestor_ref or _tbl(spec, "concept_ancestor"), spec.diabetes_drug_records,
                                      conditions=co, until="v.visit_end_date")
        conds.append((
            f"eDERRI diabetes phenotype (diabetes diagnosis, antidiabetic medication, or HbA1c >= {_HBA1C_DIABETES_PERCENT}%)",
            f"""(
                EXISTS (
                    SELECT 1 FROM {co} co
                    WHERE co.person_id = v.person_id
                      AND co.condition_start_date <= v.visit_start_date
                      AND ({_diabetes_diagnosis_sql(spec.diabetes_ancestor_ref)})
                )
                OR EXISTS (
                    SELECT 1 FROM {de} de
                    WHERE de.person_id = v.person_id
                      AND de.drug_exposure_start_date <= v.visit_start_date
                      AND ({drug_arm})
                )
                OR EXISTS (
                    SELECT 1 FROM {meas} m
                    WHERE m.person_id = v.person_id
                      AND m.measurement_date <= v.visit_start_date
                      AND ({_hba1c_percent_sql('m')}) >= {_HBA1C_DIABETES_PERCENT}
                      AND ({_hba1c_row_sql('m')})
                )
            )""",
        ))
    return conds


# The three criteria of the diabetes phenotype, one definition each: the cohort and the run preflight count the same rows.
# omop_etl.manuscript_rules states them in the manuscript's Methods from these constants.
#: ICD-9-CM and ICD-10-CM categories whose source codes count as a diabetes diagnosis.
_DIABETES_SOURCE_CATEGORIES: tuple[str, ...] = ("249", "250", "E08", "E09", "E10", "E11", "E12", "E13")
#: The lowest HbA1c (NGSP %) that counts as diabetes.
_HBA1C_DIABETES_PERCENT: float = 6.5
_DIABETES_DRUG_NAMES_RE = "(insulin|metformin|glipizide|glyburide|glimepiride|sitagliptin|empagliflozin|dapagliflozin|liraglutide|semaglutide)"
#: Pregnancy, birth and the weeks after, as ICD-10-CM (O, Z33, Z34, Z36, Z37, Z39, Z3A) and ICD-9-CM (630-679, V22-V24, V27) source codes.
_PREGNANCY_SOURCE_RE = r"^(O[0-9]|Z3[34679]|Z3A|6[3-7][0-9]([.]?[0-9]{1,2})?$|V2[234]([.]?[0-9]{1,2})?$|V27([.]?[0-9])?$)"
_PREGNANCY_DAYS = 280
#: The nine HbA1c concepts, from the bundled concept set (``cohorts/hba1c_diabetes_phenotype.concept_set.json``).
_HBA1C_CONCEPT_IDS = tuple(concept_set_ids(_hba1c_phenotype_set()["expression"]))
_HBA1C_SOURCE_RE = "(4548-4|41995-2|55454-3|71875-9|4549-2|17856-6|59261-8|62388-4|17855-8|A1C|HBA1C|HbA1c)"


def _diabetes_diagnosis_sql(ancestor_ref: str | None, alias: str = "co") -> str:
    from omop_etl.clinical_concepts import condition_predicate_ref

    return (f"{condition_predicate_ref(ancestor_ref, 'diabetes', f'{alias}.condition_concept_id')} "
            f"OR regexp_matches(COALESCE({alias}.condition_source_value, ''), '^({'|'.join(_DIABETES_SOURCE_CATEGORIES)})')")


def _diabetes_drug_sql(rule: str, ancestors: Sequence[int], concept_ancestor: str | None, records: str, alias: str = "de",
                       *, conditions: str = "condition_occurrence", until: str | None = None) -> str:
    """The medication criterion. ``until``: the last day a pregnancy code may carry, so that a stay is not judged by later records."""
    if rule == "names":
        sql = f"regexp_matches(lower(COALESCE({alias}.drug_source_value, '')), '{_DIABETES_DRUG_NAMES_RE}')"
    elif rule == "rxnorm_cuis":                       # the listed codes themselves: a broad code on the list must not bring in other drugs
        sql = f"{alias}.drug_concept_id IN ({_int_list(ancestors)})"
    else:
        sql = (f"{alias}.drug_concept_id IN (SELECT descendant_concept_id FROM {concept_ancestor} "
               f"WHERE ancestor_concept_id IN ({_int_list(ancestors)}))")
    if records == "all":
        return sql
    sql = f"{alias}.drug_type_concept_id IN ({_int_list(_PRESCRIBED_DRUG_TYPES)}) AND {sql}"
    if records == "prescribed":
        return sql
    day, bound = f"{alias}.drug_exposure_start_date", "" if until is None else f" AND pc.condition_start_date <= {until}"
    return (f"{sql} AND NOT EXISTS (SELECT 1 FROM {conditions} pc WHERE pc.person_id = {alias}.person_id "
            f"AND pc.condition_start_date BETWEEN {day} - {_PREGNANCY_DAYS} AND {day} + {_PREGNANCY_DAYS}{bound} "
            f"AND regexp_matches(upper(trim(COALESCE(pc.condition_source_value, ''))), '{_PREGNANCY_SOURCE_RE}'))")


def _hba1c_row_sql(alias: str = "m") -> str:
    """An HbA1c row, by concept or by its source code or name."""
    return (f"{alias}.measurement_concept_id IN ({_int_list(_HBA1C_CONCEPT_IDS)}) "
            f"OR regexp_matches(COALESCE({alias}.measurement_source_value, ''), '{_HBA1C_SOURCE_RE}')")


# HbA1c concepts / LOINC codes reported in mmol/mol (IFCC): LOINC 59261-8.
_HBA1C_IFCC_CONCEPT_IDS: tuple[int, ...] = (40762352,)
_HBA1C_IFCC_LOINC: tuple[str, ...] = ("59261-8",)
# Unitless HbA1c values above this are not read as NGSP % (the assay range ends well below it; an IFCC value is 20-200).
_HBA1C_UNITLESS_MAX_PERCENT: float = 20.0
# PCORnet null codes found in unit_source_value: NI (no information) and UN (unknown) mean no unit was recorded and are read
# as a blank unit; OT (other) is read as blank only up to _HBA1C_UNITLESS_MAX_PERCENT (no mmol/mol HbA1c is that low; above
# it the value is not used). The OT choice needs clinical review.
_HBA1C_NULL_UNIT_CODES: tuple[str, ...] = ("ni", "un")
_HBA1C_OTHER_UNIT_CODE: str = "ot"


def _hba1c_percent_sql(alias: str = "m") -> str:
    """SQL for an HbA1c measurement's value on the NGSP % scale, or NULL when the unit cannot be trusted (review 2026-12-13, F4).

    * unit % (``unit_concept_id`` 8554, or unit text starting with ``%`` or ``percent``): the value as recorded;
    * unit mmol/mol (9579, or that text): ``0.09148 * value + 2.152`` (IFCC-NGSP master equation, the same factors as
      ``measurement_filter.DEFAULT_UNIT_RULES["hba1c"]``);
    * any other recorded unit: NULL (g/dL, mg/g, mmol/L cannot be converted without total haemoglobin);
    * no unit: LOINC 59261-8 is read as mmol/mol; every other code as %, but only up to ``_HBA1C_UNITLESS_MAX_PERCENT``;
    * PCORnet null codes as unit text: ``NI`` and ``UN`` are read as no unit; ``OT`` is read as no unit only for values up to
      ``_HBA1C_UNITLESS_MAX_PERCENT``, and above it the value is not used (OT choice needs clinical review). Before this,
      all three counted as "any other recorded unit" and the value was dropped.

    These rules need clinical review before the phenotype is approved (validation checklist item 2).
    """
    a = alias
    unit_txt = f"lower(regexp_replace(COALESCE({a}.unit_source_value, ''), '\\s', '', 'g'))"
    ucid = f"COALESCE({a}.unit_concept_id, 0)"
    ifcc_code = (f"({a}.measurement_concept_id IN ({_int_list(_HBA1C_IFCC_CONCEPT_IDS)}) OR regexp_matches("
                 f"COALESCE({a}.measurement_source_value, ''), '({'|'.join(_HBA1C_IFCC_LOINC)})'))")
    to_pct = f"(0.09148 * {a}.value_as_number + 2.152)"
    null_codes = ", ".join(f"'{c}'" for c in (*_HBA1C_NULL_UNIT_CODES, _HBA1C_OTHER_UNIT_CODE))
    return (
        f"CASE WHEN {a}.value_as_number IS NULL THEN NULL "
        f"WHEN {ucid} = 8554 OR left({unit_txt}, 1) = '%' OR left({unit_txt}, 7) = 'percent' THEN {a}.value_as_number "
        f"WHEN {ucid} = 9579 OR {unit_txt} = 'mmol/mol' THEN {to_pct} "
        f"WHEN {unit_txt} = '{_HBA1C_OTHER_UNIT_CODE}' AND {a}.value_as_number > {_HBA1C_UNITLESS_MAX_PERCENT} THEN NULL "
        f"WHEN {unit_txt} NOT IN ({null_codes}) AND ({ucid} <> 0 OR {unit_txt} <> '') THEN NULL "
        f"WHEN {ifcc_code} THEN {to_pct} "
        f"WHEN {a}.value_as_number <= {_HBA1C_UNITLESS_MAX_PERCENT} THEN {a}.value_as_number "
        "ELSE NULL END"
    )


def _study_death_ctes(spec: _StudySpec) -> str:
    selects = []
    if "death_table" in spec.death_sources:
        selects.append(
            f"SELECT person_id, CAST(death_date AS DATE) AS death_date FROM {_tbl(spec, 'death')} WHERE death_date IS NOT NULL"
        )
    if "discharge_disposition" in spec.death_sources:
        selects.append(
            f"SELECT person_id, CAST(visit_end_date AS DATE) AS death_date FROM {_tbl(spec, 'visit_occurrence')} "
            f"WHERE discharged_to_concept_id IN ({_int_list(spec.death_ids)}) AND visit_end_date IS NOT NULL"
        )
    union = "\n        UNION ALL\n        ".join(selects)
    return f"""all_deaths AS (
        {union}
    ),
    patient_death AS (
        SELECT person_id, MIN(death_date) AS death_date
        FROM all_deaths
        GROUP BY person_id
    )"""


def _study_eligible_select(spec: _StudySpec, conditions: list[tuple[str, str]]) -> str:
    where = "\n          AND ".join(c for _, c in conditions)
    return f"""SELECT
            v.visit_occurrence_id,
            v.person_id AS subject_id,
            v.visit_concept_id,
            v.visit_start_date,
            v.visit_end_date,
            v.discharged_to_concept_id,
            pd.death_date,
            date_diff('day', v.visit_start_date, v.visit_end_date) AS los_days,
            {_study_age_expr(spec)} AS age_at_index
        FROM {_tbl(spec, 'visit_occurrence')} v
        JOIN {_tbl(spec, 'person')} p ON v.person_id = p.person_id
        LEFT JOIN patient_death pd ON v.person_id = pd.person_id
        WHERE {where}"""


def _study_readmit_predicate(spec: _StudySpec) -> str:
    return (
        "ro.person_id = e.subject_id "
        "AND ro.visit_occurrence_id != e.visit_occurrence_id "
        f"AND ro.visit_concept_id IN ({_int_list(spec.outcome_visit_ids)}) "
        f"AND ro.visit_start_date > (e.visit_end_date + {int(spec.gap_days)}) "
        f"AND ro.visit_start_date <= (e.visit_end_date + {int(spec.window_days)})"
    )


def _study_outcome_sql(spec: _StudySpec) -> str:
    """The outcome_flag / outcome_date select-list items, evaluated per eligible stay (alias e)."""
    gap, win = int(spec.gap_days), spec.window_days
    vo = _tbl(spec, "visit_occurrence")
    if spec.outcome == "none":
        return "CAST(NULL AS INTEGER) AS outcome_flag, CAST(NULL AS DATE) AS outcome_date"
    if spec.outcome == "readmission":
        pred = _study_readmit_predicate(spec)
        return (
            f"CASE WHEN EXISTS (SELECT 1 FROM {vo} ro WHERE {pred}) THEN 1 ELSE 0 END AS outcome_flag, "
            f"CAST((SELECT MIN(ro.visit_start_date) FROM {vo} ro WHERE {pred}) AS DATE) AS outcome_date"
        )
    d = _int_list(spec.death_ids)
    if spec.outcome == "in_hospital":
        cond = (
            f"(COALESCE(e.discharged_to_concept_id, 0) IN ({d}) "
            "OR (e.death_date IS NOT NULL AND e.death_date >= e.visit_start_date AND e.death_date <= e.visit_end_date))"
        )
        return (
            f"CASE WHEN {cond} THEN 1 ELSE 0 END AS outcome_flag, "
            f"CASE WHEN {cond} THEN CAST(COALESCE(e.death_date, e.visit_end_date) AS DATE) ELSE NULL END AS outcome_date"
        )
    anchor = _study_anchor(spec)
    death_in_window = (
        f"(e.death_date IS NOT NULL AND e.death_date > ({anchor} + {gap}) AND e.death_date <= ({anchor} + {int(win)}))"
    )
    if spec.outcome in ("post_discharge", "fixed_window"):
        return (
            f"CASE WHEN {death_in_window} THEN 1 ELSE 0 END AS outcome_flag, "
            f"CASE WHEN {death_in_window} THEN CAST(e.death_date AS DATE) ELSE NULL END AS outcome_date"
        )
    if spec.outcome == "composite":
        pred = _study_readmit_predicate(spec)
        return (
            f"CASE WHEN ({death_in_window} OR EXISTS (SELECT 1 FROM {vo} ro WHERE {pred})) THEN 1 ELSE 0 END AS outcome_flag, "
            f"CAST(LEAST(CASE WHEN {death_in_window} THEN e.death_date ELSE NULL END, "
            f"(SELECT MIN(ro.visit_start_date) FROM {vo} ro WHERE {pred})) AS DATE) AS outcome_date"
        )
    raise ValueError(f"Unsupported outcome family '{spec.outcome}'.")


def _study_followup_sql(spec: _StudySpec) -> str:
    """The has_subsequent_event select-list item: evidence of observation at / after anchor + horizon."""
    if not _study_followup_applicable(spec):
        return "CAST(NULL AS INTEGER) AS has_subsequent_event"
    h = int(spec.window_days)
    anchor = _study_anchor(spec)
    t = lambda name: _tbl(spec, name)  # noqa: E731
    clauses = {
        "observation_period": (
            f"EXISTS (SELECT 1 FROM {t('observation_period')} op WHERE op.person_id = e.subject_id "
            f"AND op.observation_period_end_date >= ({anchor} + {h}))"
        ),
        "visit": (
            f"EXISTS (SELECT 1 FROM {t('visit_occurrence')} sv WHERE sv.person_id = e.subject_id "
            f"AND sv.visit_occurrence_id != e.visit_occurrence_id AND sv.visit_start_date >= ({anchor} + {h}))"
        ),
        "measurement": (
            f"EXISTS (SELECT 1 FROM {t('measurement')} sm WHERE sm.person_id = e.subject_id "
            f"AND sm.measurement_date >= ({anchor} + {h}))"
        ),
        "condition": (
            f"EXISTS (SELECT 1 FROM {t('condition_occurrence')} sc WHERE sc.person_id = e.subject_id "
            f"AND sc.condition_start_date >= ({anchor} + {h}))"
        ),
        "drug": (
            f"EXISTS (SELECT 1 FROM {t('drug_exposure')} sd WHERE sd.person_id = e.subject_id "
            f"AND sd.drug_exposure_start_date >= ({anchor} + {h}))"
        ),
        # population estimand: any death after discharge completes follow-up (the competing event was observed)
        "death": (f"(e.death_date IS NOT NULL AND e.death_date >= {anchor})" if spec.death_completes_followup
                  else f"(e.death_date IS NOT NULL AND e.death_date >= ({anchor} + {h}))"),
    }
    ors = "\n                OR ".join(clauses[k] for k in _FOLLOWUP_EVIDENCE if k in spec.evidence)
    return f"""CASE WHEN (
                {ors}
            ) THEN 1 ELSE 0 END AS has_subsequent_event"""


def _study_verified_sql(spec: _StudySpec) -> str:
    if not _study_followup_applicable(spec):
        return "CAST(NULL AS INTEGER)"
    if spec.outcome == "none":
        return "CASE WHEN o.has_subsequent_event = 1 THEN 1 ELSE 0 END"
    return "CASE WHEN (o.outcome_flag = 1 OR o.has_subsequent_event = 1) THEN 1 ELSE 0 END"


def _study_ctes(spec: _StudySpec, through: str = "ranked_stays") -> str:
    """The WITH clause, ending at CTE ``through`` (verified_stays for attrition, ranked_stays for the cohort)."""
    ctes = [
        _study_death_ctes(spec),
        f"eligible_stays AS (\n        {_study_eligible_select(spec, _study_conditions(spec))}\n    )",
        f"""outcomes_and_followup AS (
        SELECT
            e.*,
            {_study_outcome_sql(spec)},
            {_study_followup_sql(spec)}
        FROM eligible_stays e
    )""",
        f"verified_stays AS (\n        SELECT o.*, {_study_verified_sql(spec)} AS followup_verified\n        FROM outcomes_and_followup o\n    )",
    ]
    if through != "verified_stays":
        keep = "WHERE followup_verified = 1" if (spec.verified and _study_followup_applicable(spec)) else ""
        ctes.append(f"filtered_stays AS (\n        SELECT *\n        FROM verified_stays\n        {keep}\n    )")
        ctes.append(
            f"""ranked_stays AS (
        SELECT
            f.*,
            ROW_NUMBER() OVER (
                PARTITION BY f.subject_id
                ORDER BY {_study_order_by(spec.rule, spec.seed, spec.pinned_keys)}
            ) AS stay_rank
        FROM filtered_stays f
    )"""
        )
    return "WITH " + ",\n    ".join(ctes)


def _study_query_sql(spec: _StudySpec) -> str:
    return f"""{_study_ctes(spec)}
    SELECT
        {int(spec.cohort_id)} AS cohort_definition_id,
        subject_id,
        visit_start_date AS cohort_start_date,
        visit_end_date AS cohort_end_date,
        visit_occurrence_id,
        visit_concept_id,
        outcome_flag,
        outcome_date,
        followup_verified,
        age_at_index,
        los_days,
        discharged_to_concept_id,
        {_sql_str(spec.label)} AS target_outcome{"" if spec.one_per_patient else ", stay_rank"}
    FROM ranked_stays
    {"WHERE stay_rank = 1" if spec.one_per_patient else ""}
    ORDER BY subject_id, cohort_start_date, visit_occurrence_id"""


def _study_attrition_steps(spec: _StudySpec) -> list[tuple[str, str]]:
    """Cumulative CONSORT steps for compute_attrition, built from the same predicates as the cohort query."""
    conds = _study_conditions(spec)
    head = _study_death_ctes(spec)
    steps = []
    for k in range(1, len(conds) + 1):
        sql = (
            f"WITH {head}\n    SELECT subject_id, visit_occurrence_id FROM (\n"
            f"        {_study_eligible_select(spec, conds[:k])}\n    ) s"
        )
        steps.append((conds[k - 1][0], sql))
    if spec.verified and _study_followup_applicable(spec):
        anchor_label = "index start" if spec.outcome == "fixed_window" else "discharge"
        steps.append((
            f"Verified follow-up (evidence >= {int(spec.window_days)} days after {anchor_label})",
            f"{_study_ctes(spec, through='verified_stays')}\n    SELECT subject_id, visit_occurrence_id FROM verified_stays WHERE followup_verified = 1",
        ))
    return steps


# ---- materialisation --------------------------------------------------------------------------------

def _materialize_study_cohort(
    con: duckdb.DuckDBPyConnection,
    spec: _StudySpec,
    tmp: str,
    *,
    name: str,
    description: str,
    outcome_cohort_id: int | None = None,
    outcome_name: str | None = None,
    outcome_description: str | None = None,
    outcome_style: str = "visits",
    overwrite: bool = True,
) -> None:
    """Writes the cohort (and optional outcome cohort) held in temp table ``tmp`` to the OMOP cohort tables.

    ``outcome_style='visits'`` writes one row per qualifying readmission visit (its start/end dates);
    ``'event_date'`` writes one point event per patient on ``outcome_date``.
    """
    ensure_cohort_tables(con)
    t_cohort, t_def = _tbl(spec, "cohort"), _tbl(spec, "cohort_definition")
    today = datetime.date.today().isoformat()
    cid = int(spec.cohort_id)
    ids = [cid] + ([int(outcome_cohort_id)] if outcome_cohort_id is not None else [])

    if overwrite:
        for i in ids:
            con.execute(f"DELETE FROM {t_cohort} WHERE cohort_definition_id = {i};")
            con.execute(f"DELETE FROM {t_def} WHERE cohort_definition_id = {i};")

    def define(i: int, nm: str, desc: str) -> None:
        con.execute(f"""
            INSERT INTO {t_def} (
                cohort_definition_id, cohort_definition_name, cohort_definition_description,
                definition_type_concept_id, cohort_definition_syntax, subject_concept_id, cohort_initiation_date
            ) VALUES (
                {i}, {_sql_str(nm)}, {_sql_str(desc)}, 0, NULL, 0, DATE '{today}'
            );
        """)

    define(cid, name, description)
    con.execute(f"""
        INSERT INTO {t_cohort} (cohort_definition_id, subject_id, cohort_start_date, cohort_end_date)
        SELECT DISTINCT cohort_definition_id, subject_id, cohort_start_date, cohort_end_date
        FROM {tmp};
    """)

    if outcome_cohort_id is not None:
        oid = int(outcome_cohort_id)
        define(oid, outcome_name, outcome_description)
        if outcome_style == "visits":
            con.execute(f"""
                INSERT INTO {t_cohort} (cohort_definition_id, subject_id, cohort_start_date, cohort_end_date)
                SELECT DISTINCT
                    {oid} AS cohort_definition_id,
                    tc.subject_id,
                    ro.visit_start_date AS cohort_start_date,
                    ro.visit_end_date AS cohort_end_date
                FROM {tmp} tc
                JOIN {_tbl(spec, 'visit_occurrence')} ro ON tc.subject_id = ro.person_id
                WHERE tc.outcome_flag = 1
                  AND ro.visit_occurrence_id != tc.visit_occurrence_id
                  AND ro.visit_concept_id IN ({_int_list(spec.outcome_visit_ids)})
                  AND ro.visit_start_date > (tc.cohort_end_date + {int(spec.gap_days)})
                  AND ro.visit_start_date <= (tc.cohort_end_date + {int(spec.window_days)});
            """)
        else:
            con.execute(f"""
                INSERT INTO {t_cohort} (cohort_definition_id, subject_id, cohort_start_date, cohort_end_date)
                SELECT DISTINCT
                    {oid} AS cohort_definition_id,
                    subject_id,
                    COALESCE(outcome_date, cohort_end_date) AS cohort_start_date,
                    COALESCE(outcome_date, cohort_end_date) AS cohort_end_date
                FROM {tmp}
                WHERE outcome_flag = 1;
            """)


_STUDY_COLUMNS = (
    "cohort_definition_id, subject_id, cohort_start_date, cohort_end_date, visit_occurrence_id, visit_concept_id, "
    "outcome_flag, outcome_date, followup_verified, age_at_index, los_days, discharged_to_concept_id, target_outcome"
)


def _run_study_engine(
    con: duckdb.DuckDBPyConnection,
    spec: _StudySpec,
    projection: str,
    *,
    materialise: bool,
    table_name: str | None,
    materialize_kwargs: dict[str, Any] | None = None,
) -> pd.DataFrame:
    """Builds the cohort in a temp table, optionally materialises it, and returns ``projection`` as a frame."""
    table_sql = _quote_ident_path(table_name, "table_name", 3) if table_name else None
    tmp = _STUDY_TMP_TABLE
    con.execute(f"CREATE OR REPLACE TEMP TABLE {tmp} AS {_study_query_sql(spec)}")
    try:
        try:
            if materialise:
                _materialize_study_cohort(con, spec, tmp, **(materialize_kwargs or {}))
            if table_sql:
                con.execute(f"DROP TABLE IF EXISTS {table_sql};")
                con.execute(f"CREATE TABLE {table_sql} AS SELECT {projection} FROM {tmp} ORDER BY subject_id;")
        except duckdb.Error as exc:
            if "read-only" in str(exc).lower():
                raise RuntimeError(
                    "Cannot write the cohort: the connection is read-only. Pass materialise=False (and no "
                    "table_name) to build the cohort without writing to the database."
                ) from exc
            raise
        return con.execute(f"SELECT {projection} FROM {tmp} ORDER BY subject_id;").df()
    finally:
        con.execute(f"DROP TABLE IF EXISTS {tmp};")


# ---- argument validation (define_study_cohort) -----------------------------------------------------

def _whole_number(value: Any, name: str, *, minimum: int | None = None, allow_none: bool = False) -> int | None:
    if value is None:
        if allow_none:
            return None
        raise ValueError(f"{name} must not be None.")
    if isinstance(value, (bool, np.bool_)) or not isinstance(value, numbers.Real):
        raise ValueError(f"{name} must be a whole number, got {value!r}.")
    if isinstance(value, numbers.Integral):
        n = int(value)
    else:
        f = float(value)
        if not f.is_integer():
            raise ValueError(f"{name} must be a whole number, got {value!r}.")
        n = int(f)
    if minimum is not None and n < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {n}.")
    return n


def _flag(value: Any, name: str) -> bool:
    if isinstance(value, (bool, np.bool_)):
        return bool(value)
    raise ValueError(f"{name} must be True or False, got {value!r}.")


def _materialise_mode(value: Any) -> bool | str:
    if isinstance(value, str) and value.strip().lower() == "auto":
        return "auto"
    if isinstance(value, (bool, np.bool_)):
        return bool(value)
    raise ValueError(f"materialise must be True, False or 'auto', got {value!r}.")


def _database_is_read_only(con: duckdb.DuckDBPyConnection, schema: str | None) -> bool:
    """True when the database that holds the cohort tables was opened read-only."""
    catalog = schema.split(".")[0] if schema is not None and "." in schema else None
    if catalog is None:
        row = fetchone(con.execute("SELECT readonly FROM duckdb_databases() WHERE database_name = current_database()"))
    else:
        row = fetchone(con.execute("SELECT readonly FROM duckdb_databases() WHERE database_name = ?", [catalog]))
    return bool(row and row[0])


def _iso_date(value: Any, name: str) -> str | None:
    if value is None or (isinstance(value, float) and np.isnan(value)) or value is pd.NaT:
        return None
    if isinstance(value, datetime.datetime):
        return value.date().isoformat()
    if isinstance(value, datetime.date):
        return value.isoformat()
    if isinstance(value, str) and _ISO_DATE_RE.match(value.strip()):
        try:
            return datetime.date.fromisoformat(value.strip()).isoformat()
        except ValueError:
            pass
    raise ValueError(f"{name} must be a valid date ('YYYY-MM-DD', a date, or None), got {value!r}.")


def _resolve_study_window(study_window: Any) -> tuple[str | None, str | None]:
    if study_window is None:
        return None, None
    if isinstance(study_window, (str, bytes)) or not isinstance(study_window, (tuple, list)) or len(study_window) != 2:
        raise ValueError("study_window must be None or a (start, end) pair; either element may be None.")
    start = _iso_date(study_window[0], "study_window start")
    end = _iso_date(study_window[1], "study_window end")
    if start is not None and end is not None and start > end:
        raise ValueError(f"study_window start ({start}) must not be after its end ({end}).")
    return start, end


def _resolve_visit_types(value: Any, name: str, *, allow_none: bool) -> tuple[int, ...] | None:
    """'inpatient' / 'emergency' / 'outpatient', visit_concept_ids, or a mix of both in a list."""
    if value is None:
        if allow_none:
            return None
        raise ValueError(f"{name} must not be None.")
    items = [value] if isinstance(value, (str, numbers.Real)) else list(value)
    if not items:
        raise ValueError(f"{name} must not be empty.")
    out: list[int] = []
    for item in items:
        if isinstance(item, str):
            key = item.strip().lower()
            if key in _VISIT_TYPE_CONCEPTS:
                out.extend(_VISIT_TYPE_CONCEPTS[key])
            elif key.isdigit():
                out.append(int(key))
            else:
                raise ValueError(
                    f"Unknown {name} '{item}'. Use 'inpatient', 'inpatient_only', 'emergency', 'outpatient', or explicit visit_concept_ids."
                )
        else:
            out.append(_whole_number(item, f"{name} concept id"))
    return tuple(sorted(set(out)))


def _resolve_choices(value: Any, allowed: tuple[str, ...], name: str) -> tuple[str, ...]:
    items = [value] if isinstance(value, str) else list(value)
    cleaned = [str(x).strip().lower() for x in items]
    bad = [x for x in cleaned if x not in allowed]
    if not cleaned or bad:
        raise ValueError(f"{name} must be a non-empty subset of {allowed}; got {items!r}.")
    return tuple(a for a in allowed if a in cleaned)


def _resolve_death_ids(value: Any, name: str) -> tuple[int, ...]:
    items = [value] if isinstance(value, numbers.Real) else list(value)
    if not items:
        raise ValueError(f"{name} must not be empty.")
    return tuple(sorted({_whole_number(x, f"{name} concept id") for x in items}))


def _resolve_outcome(target_outcome: Any, mortality_type: Any, followup_days: int | None) -> tuple[str, str]:
    """Maps target_outcome (+ mortality_type) to (engine outcome family, target_outcome label)."""
    if not isinstance(target_outcome, str):
        raise ValueError(f"target_outcome must be a string, got {target_outcome!r}.")
    t = target_outcome.strip().lower()
    m = _ALL_CAUSE_RE.match(t)
    if m:
        if m.group(1) is not None and followup_days is not None and int(m.group(1)) != followup_days:
            raise ValueError(
                f"target_outcome '{target_outcome}' implies a {int(m.group(1))}-day window but followup_days={followup_days}; "
                "make them agree or use 'all_cause_readmission'."
            )
        return "readmission", "all_cause_readmission"
    if t == "none":
        return "none", "none"
    if t in ("readmission_or_death", "composite_readmit_or_death"):
        return "composite", "readmission_or_death"
    if t == "mortality":
        mt = str(mortality_type).strip().lower()
        if mt == "composite_readmit_or_death":
            return "composite", "readmission_or_death"
        if mt not in ("in_hospital", "post_discharge", "fixed_window"):
            raise ValueError(
                f"Unsupported mortality_type '{mortality_type}'. Must be one of 'in_hospital', 'post_discharge', "
                "'fixed_window' (or 'composite_readmit_or_death')."
            )
        return mt, f"mortality_{mt}"
    raise ValueError(
        f"Unsupported target_outcome '{target_outcome}'. Use 'none', 'all_cause_readmission' (alias "
        "'all_cause_readmission_<N>d'), 'mortality', or 'readmission_or_death'."
    )


def _describe_study(spec: _StudySpec) -> str:
    bits = [f"index visit concept ids {'any' if spec.visit_ids is None else '(' + _int_list(spec.visit_ids) + ')'}"]
    if spec.study_start or spec.study_end:
        bits.append(f"index start {spec.study_start or '*'} to {spec.study_end or '*'}")
    if spec.min_age is not None:
        bits.append(f"age >= {spec.min_age} ({spec.age_method})")
    if spec.min_los_days is not None:
        bits.append(f"LOS >= {spec.min_los_days} d")
    if spec.washin_days:
        bits.append(f"wash-in {spec.washin_days} d")
    bits.append("exclude in-hospital death" if spec.exclude_death else "in-hospital death retained")
    if spec.transfer_ids:
        bits.append("exclude acute-care transfers")
    if spec.still_in_hospital:
        bits.append("exclude stays still in hospital")
    bits.append(f"outcome {spec.label}")
    if spec.window_days is not None and spec.outcome != "in_hospital":
        bits.append(f"window ({spec.gap_days}, {spec.window_days}] d")
    bits.append("verified follow-up required" if (spec.verified and _study_followup_applicable(spec)) else "verified follow-up not required")
    bits.append(f"sampling {spec.rule}" + (f" (seed {spec.seed})" if spec.rule == "random" else ""))
    return "Study cohort: " + "; ".join(bits)


def persist_index_visits(con: duckdb.DuckDBPyConnection, cohort_table: str = "cohort",
                         table: str = "index_visit", *, cohort_id: int | None = None) -> int:
    """Writes the chosen index stays to a durable ``index_visit`` table once so later builds reuse them (FR-D2).

    Reads ``subject_id`` and ``cohort_start_date`` from ``cohort_table``, resolves each to its
    ``visit_occurrence_id`` (the stay discharged on ``cohort_start_date``) and returns the row count written.
    """
    _quote_ident_path(cohort_table, "cohort_table", 2)
    _quote_ident_path(table, "table", 2)
    where = "" if cohort_id is None else f"WHERE c.cohort_definition_id = {int(cohort_id)}"
    con.execute(f"""
        CREATE OR REPLACE TABLE {table} AS
        SELECT DISTINCT v.person_id, v.visit_occurrence_id, c.cohort_start_date
        FROM {cohort_table} c
        JOIN visit_occurrence v ON v.person_id = c.subject_id
         AND COALESCE(v.visit_end_date, v.visit_start_date) = c.cohort_start_date
        {where}""")
    return int(fetchone(con.execute(f"SELECT COUNT(*) FROM {table}"))[0])


# ---- define_study_cohort, step by step (review F7: the function was one 500-line block). Each helper keeps the exact checks,
# messages and order of the code it replaced; warnings use stacklevel=3 so they still point at the caller of define_study_cohort.

def _apply_protocol_aliases(sample_stay_rule, random_seed, min_admit_date, max_admit_date, *, sampling_rule, one_per_patient,
                            random_state, study_window):
    """The protocol-level names (sample_stay_rule, random_seed, min/max_admit_date) folded into the engine's arguments."""
    if sample_stay_rule is not None:
        stay_rule = str(sample_stay_rule).strip().lower()
        if stay_rule not in _SAMPLE_STAY_RULES:
            raise ValueError(f"Unsupported sample_stay_rule '{sample_stay_rule}'. Use 'random', 'earliest' (or 'first'), 'latest' (or 'last') or 'all'.")
        sampling_rule = _SAMPLE_STAY_RULES[stay_rule]
        one_per_patient = stay_rule != "all"
    if random_seed is not None:
        random_state = random_seed
    if min_admit_date is not None or max_admit_date is not None:
        lo, hi = _resolve_study_window(study_window) if study_window is not None else (None, None)
        new_lo = _iso_date(min_admit_date, "min_admit_date")
        new_hi = _iso_date(max_admit_date, "max_admit_date")
        if lo is not None and new_lo is not None and lo != new_lo:
            raise ValueError(f"min_admit_date ({new_lo}) disagrees with study_window start ({lo}).")
        if hi is not None and new_hi is not None and hi != new_hi:
            raise ValueError(f"max_admit_date ({new_hi}) disagrees with study_window end ({hi}).")
        study_window = (lo or new_lo, hi or new_hi)
    return sampling_rule, one_per_patient, random_state, study_window


def _resolve_sampling_and_age(sampling_rule, age_method) -> tuple[str, str]:
    """Validated sampling rule and age method; warns (pointing at the caller of define_study_cohort) for year_difference."""
    rule = str(sampling_rule).strip().lower()
    if rule not in _SAMPLING_RULES:
        raise ValueError(f"Unsupported sampling_rule '{sampling_rule}'. Use 'first' (alias 'earliest'), 'last', 'random' or 'stable_random'.")
    method = str(age_method).strip().lower()
    if method not in _AGE_METHODS:
        raise ValueError(f"Unsupported age_method '{age_method}'. Use one of {_AGE_METHODS}.")
    if method == "year_difference":
        warnings.warn(
            "age_method='year_difference' is deprecated: it counts calendar-year boundaries, so it overstates age "
            "by one year before the birthday and admits people younger than min_age. Use the default "
            "'completed_years'.", FutureWarning, stacklevel=3)
    return rule, method


def _resolve_stay_rules(outcome, label, min_los_days, exclude_in_hospital_death, followup_n, gap_n, verified):
    """Length-of-stay floor, in-hospital-death exclusion and outcome window for the outcome, with their consistency checks."""
    if min_los_days == "auto":
        min_los = _AUTO_STAY_RULES[outcome][0]
    else:
        min_los = _whole_number(min_los_days, "min_los_days", minimum=0, allow_none=True)
    if exclude_in_hospital_death == "auto":
        exclude = _AUTO_STAY_RULES[outcome][1]
    else:
        exclude = _flag(exclude_in_hospital_death, "exclude_in_hospital_death")
    if outcome == "in_hospital" and exclude:
        raise ValueError(
            "exclude_in_hospital_death=True cannot be combined with in-hospital mortality: it would remove every event."
        )
    if outcome in ("post_discharge", "composite") and not exclude:
        raise ValueError(
            "Post-discharge mortality and readmission_or_death need exclude_in_hospital_death=True: "
            "stays that ended in death would otherwise be labelled as survivors."
        )

    needs_window = outcome in ("readmission", "post_discharge", "fixed_window", "composite")
    if needs_window:
        if followup_n is None:
            raise ValueError(f"followup_days is required for target_outcome '{label}'.")
        if gap_n >= followup_n:
            raise ValueError(
                f"Inconsistent windows: gap_days ({gap_n}) must be smaller than followup_days ({followup_n}); "
                "the outcome window would be empty."
            )
    else:
        if gap_n != 0:
            raise ValueError(f"gap_days has no effect for target_outcome '{label}'; leave it at 0.")
        if outcome == "none" and verified and followup_n is None:
            raise ValueError(
                "require_verified_followup=True needs followup_days when target_outcome='none'; "
                "set require_verified_followup=False or provide followup_days."
            )
    window = followup_n if outcome != "in_hospital" else None
    return min_los, exclude, window


def _resolve_death_conventions(outcome, death_discharge_concept_ids, transfer_discharge_concept_ids, death_sources,
                               followup_evidence):
    """Death / transfer concepts, death sources and follow-up evidence: the outcome family's convention unless given."""
    conv = _END_OF_LIFE_CONVENTIONS if outcome in _MORTALITY_FAMILIES else _READMISSION_CONVENTIONS
    death_ids = conv["death_ids"] if death_discharge_concept_ids is None else _resolve_death_ids(
        death_discharge_concept_ids, "death_discharge_concept_ids")
    transfer_ids = conv["transfer_ids"] if transfer_discharge_concept_ids is None else (
        () if not isinstance(transfer_discharge_concept_ids, numbers.Real) and len(list(transfer_discharge_concept_ids)) == 0
        else _resolve_death_ids(transfer_discharge_concept_ids, "transfer_discharge_concept_ids"))
    sources = conv["death_sources"] if death_sources is None else _resolve_choices(
        death_sources, _DEATH_SOURCES, "death_sources")
    evidence = conv["evidence"] if followup_evidence is None else _resolve_choices(
        followup_evidence, _FOLLOWUP_EVIDENCE, "followup_evidence")
    return death_ids, transfer_ids, sources, evidence


def _resolve_outcome_cohort_id(outcome_cohort_id, outcome, cohort_id) -> int | None:
    oid = _whole_number(outcome_cohort_id, "outcome_cohort_id", allow_none=True)
    if oid is not None:
        if outcome == "none":
            raise ValueError("outcome_cohort_id cannot be used with target_outcome='none' (there are no outcome events).")
        if oid == cohort_id:
            raise ValueError("outcome_cohort_id must differ from cohort_definition_id.")
    return oid


def _resolve_metformin_pcos(value) -> str | None:
    if value is True:
        value = "icd10"
    if value in (False, None, ""):
        return None
    if value in ("icd10", "snomed", "both"):
        return str(value)
    raise ValueError("exclude_metformin_only_prediabetes_pcos must be False, True, 'icd10', 'snomed' or 'both'; got "
                     f"{value!r}.")


def _resolve_still_in_hospital(con, schema, still_in_hospital_status) -> tuple[str, ...]:
    """Upper-cased still-in-hospital discharge codes; empty (with a warning) when visit_occurrence lacks the column."""
    sih: tuple[str, ...] = ()
    if still_in_hospital_status:
        sih = tuple(str(x).strip().upper() for x in ([still_in_hospital_status] if isinstance(still_in_hospital_status, str)
                                                    else still_in_hospital_status) if str(x).strip())
        vcols = {r[0].lower() for r in con.execute(f"DESCRIBE {'visit_occurrence' if schema is None else _quote_ident_path(schema, 'schema', 2) + '.visit_occurrence'}").fetchall()}
        if sih and "discharged_to_source_value" not in vcols:
            warnings.warn("still_in_hospital_status is set but visit_occurrence has no discharged_to_source_value; the step is skipped.",
                          UserWarning, stacklevel=3)
            sih = ()
    return sih


def _apply_episode_merge(con, spec, merge_episodes_days, visit_ids, outcome_ids):
    """With merge_episodes_days, points the spec at a temporary episode view; returns (spec, merge days or None)."""
    if merge_episodes_days is None:
        return spec, None
    merge_n = _whole_number(merge_episodes_days, "merge_episodes_days", minimum=0)
    types = sorted(set(visit_ids or ()) | set(outcome_ids))
    con.execute(f"CREATE OR REPLACE TEMP VIEW {_STUDY_EPISODES_VIEW} AS "
                + episode_view_sql(con, _tbl(spec, "visit_occurrence"), types, merge_n))
    return dataclasses.replace(spec, visit_table=_STUDY_EPISODES_VIEW), merge_n


def _pin_persisted_keys(con, keys_path, spec):
    """Loads an existing persist_keys file into the pinned-keys temp table; returns the spec flagged accordingly."""
    if keys_path is None or not keys_path.exists():
        return spec
    pinned = pd.read_csv(keys_path)
    if "visit_occurrence_id" not in pinned.columns:
        raise ValueError(f"persist_keys file {str(keys_path)!r} needs a visit_occurrence_id column.")
    con.register("_study_pinned_df", pinned[["visit_occurrence_id"]].dropna().astype("int64"))
    try:
        con.execute(f"CREATE OR REPLACE TEMP TABLE {_STUDY_PINNED_TABLE} AS SELECT * FROM _study_pinned_df")
    finally:
        con.unregister("_study_pinned_df")
    return dataclasses.replace(spec, pinned_keys=True)


def _resolve_auto_materialise(con, schema, materialise):
    """materialise='auto': write unless the connection is read-only (then warn and do not write)."""
    if materialise != "auto":
        return materialise
    if _database_is_read_only(con, schema):
        warnings.warn(
            "The connection is read-only, so the cohort was returned but not written to the cohort / "
            "cohort_definition tables. Pass materialise=False to silence this warning.",
            UserWarning,
            stacklevel=3,
        )
        return False
    return True


def _execute_study(con, spec, *, one_per_patient, materialise, table_name, mat_kwargs, keys_path, attrition):
    """Runs the engine (then drops the metformin-only and pinned-keys temp tables), rewrites persist_keys and adds attrition.

    The caller creates the metformin-only table first, so that table's warning still points at the caller of define_study_cohort."""
    try:
        try:
            df = _run_study_engine(con, spec, _STUDY_COLUMNS if one_per_patient else _STUDY_COLUMNS + ", stay_rank", materialise=materialise, table_name=table_name,
                                   materialize_kwargs=mat_kwargs)
        finally:
            if spec.pinned_keys:
                con.execute(f"DROP TABLE IF EXISTS {_STUDY_PINNED_TABLE}")
        if keys_path is not None:
            _write_index_keys(df, keys_path)

        if attrition:
            df.attrs["attrition"] = AttritionRecords(compute_attrition(
                con, spec.cohort_id, _study_attrition_steps(spec), count_stays=not one_per_patient).to_dict("records"))   # list of dicts: a DataFrame in attrs breaks pd.concat (O5)
    finally:
        if spec.metformin_only_pcos:
            con.execute(f"DROP TABLE IF EXISTS {_STUDY_METFORMIN_TABLE}")
    return df


def _study_definition(spec, *, visit_ids, outcome_ids, death_ids, sources, transfer_ids, evidence, diabetes_drug_rule,
                      one_per_patient, merge_n, readmission_estimand) -> dict:
    """The resolved settings stored in ``attrs['definition']``."""
    return {
        "visit_concept_ids": None if visit_ids is None else list(visit_ids),
        "study_window": [spec.study_start, spec.study_end],
        "min_age": spec.min_age,
        "age_method": spec.age_method,
        "min_los_days": spec.min_los_days,
        "washin_days": spec.washin_days,
        "followup_days": spec.window_days,
        "gap_days": spec.gap_days,
        "exclude_in_hospital_death": spec.exclude_death,
        "target_outcome": spec.label,
        "outcome_visit_concept_ids": list(outcome_ids),
        "sampling_rule": spec.rule,
        "random_state": spec.seed,
        "require_verified_followup": spec.verified and _study_followup_applicable(spec),
        "death_discharge_concept_ids": list(death_ids),
        "death_sources": list(sources),
        "transfer_discharge_concept_ids": list(transfer_ids),
        "still_in_hospital_status": list(spec.still_in_hospital),
        "diabetes_drug_rule": diabetes_drug_rule,
        "diabetes_drug_records": spec.diabetes_drug_records,
        "exclude_metformin_only_prediabetes_pcos": spec.metformin_only_pcos,
        "metformin_only_keep_hba1c": spec.metformin_only_keep_hba1c,
        "followup_evidence": list(evidence),
        "readmission_estimand": readmission_estimand,
        "one_per_patient": one_per_patient,
        "merge_episodes_days": merge_n,
        "schema": spec.schema,
    }


def define_study_cohort(
    con: duckdb.DuckDBPyConnection,
    *,
    visit_type: str | int | Sequence[str | int] | None = "inpatient",
    study_window: tuple[Any, Any] | None = None,
    min_age: int | None = 18,
    min_los_days: int | str | None = "auto",
    washin_days: int | None = 365,
    followup_days: int | None = 30,
    exclude_in_hospital_death: bool | str = "auto",
    target_outcome: str = "all_cause_readmission",
    mortality_type: str = "post_discharge",
    outcome_visit_type: str | int | Sequence[str | int] = "inpatient",
    gap_days: int = 0,
    sampling_rule: str = "random",
    random_state: int = 42,
    require_verified_followup: bool = True,
    death_discharge_concept_ids: int | Sequence[int] | None = None,
    death_sources: str | Sequence[str] | None = None,
    transfer_discharge_concept_ids: int | Sequence[int] | None = None,
    still_in_hospital_status: str | Sequence[str] | None = None,
    followup_evidence: str | Sequence[str] | None = None,
    age_method: str = "completed_years",
    cohort_definition_id: int = 1,
    outcome_cohort_id: int | None = None,
    cohort_name: str | None = None,
    cohort_description: str | None = None,
    materialise: bool | str = "auto",
    table_name: str | None = None,
    schema: str | None = None,
    attrition: bool = True,
    one_per_patient: bool = True,
    persist_keys: str | os.PathLike | None = None,
    require_diabetes: bool = False,
    diabetes_drug_rule: str = "names",
    diabetes_rxnorm_cuis: Sequence[str | int] | str | os.PathLike | None = None,
    diabetes_drug_records: str = "all",
    exclude_metformin_only_prediabetes_pcos: bool | str = False,
    metformin_only_keep_hba1c: bool = False,
    min_admit_date: Any = None,
    max_admit_date: Any = None,
    sample_stay_rule: str | None = None,
    random_seed: int | None = None,
    merge_episodes_days: int | None = None,
    readmission_estimand: str = "survivors",
) -> pd.DataFrame:
    r"""Defines a leak-free index-stay study cohort (one stay per patient) with an optional outcome.

    A single parameterised template that generalises :func:`build_readmission_cohort` and
    :func:`build_end_of_life_cohort` (both now run on the same engine, so a cohort defined here and one built by
    a legacy builder with equivalent settings are identical row for row). It adds emergency / outpatient /
    custom index visit types, a study window on the index date, and a cohort-only mode (``target_outcome='none'``).

    All arguments are keyword-only.

    Parameters
    ----------
    con : duckdb.DuckDBPyConnection
        Connection to an OMOP CDM v5.4 DuckDB database. May be read-only (see ``materialise``).
    visit_type : str, int, sequence or None, default "inpatient"
        Index visit type: ``'inpatient'`` (visit_concept_ids 9201 and 262, Emergency Room and Inpatient Visit, since
        0.50.0), ``'inpatient_only'`` (9201 alone, what ``'inpatient'`` meant before 0.50.0), ``'emergency'`` (9203),
        ``'outpatient'`` (9202), explicit visit_concept_ids, or a list mixing both (``['inpatient', 'emergency']``).
        ``None`` accepts any visit. Site-specific concepts (for example a local inpatient concept) are passed as ids.
    study_window : (start, end) or None
        Inclusive bounds on the index visit **start date**; either end may be ``None``. Dates are ``'YYYY-MM-DD'``
        strings, ``datetime.date`` or ``datetime.datetime`` values. Only the index date is restricted: follow-up
        and outcome ascertainment may use records after ``end``.
    min_age : int or None, default 18
        Minimum age at the index visit start (see ``age_method``). ``None`` disables the age rule.
    min_los_days : int, None or "auto", default "auto"
        Minimum length of stay in days (``visit_end_date - visit_start_date``); ``None`` disables the rule.
        ``"auto"`` follows the legacy builders: 1 for readmission, post-discharge mortality, composite and
        cohort-only; 0 for in-hospital mortality; no restriction for fixed-window mortality.
    washin_days : int or None, default 365
        Required prior observation. The index stay qualifies when an ``observation_period`` satisfies
        ``start <= index_start - washin_days`` and ``end >= index_start``, or, when observation periods are
        missing, when another visit of the patient started on or before ``index_start - washin_days``
        (inclusive). ``0`` / ``None`` disables the rule.
    followup_days : int or None, default 30
        Length F of the follow-up / outcome horizon in days. Required for every outcome except
        ``'none'`` (where ``None`` also disables follow-up verification) and in-hospital mortality (ignored).
    exclude_in_hospital_death : bool or "auto", default "auto"
        Drops index stays that ended in death: the stay's discharge disposition is one of
        ``death_discharge_concept_ids`` **or** the patient's earliest known death date is on/before the stay's end
        (sources chosen by ``death_sources``). When False, only stays starting after the patient's death date are
        dropped. ``"auto"``: True except for in-hospital and fixed-window mortality. True is rejected for
        in-hospital mortality and False for post-discharge / composite outcomes, because either would mislabel
        deaths.
    target_outcome : {"all_cause_readmission", "none", "mortality", "readmission_or_death"}
        ``'all_cause_readmission'`` (alias ``'all_cause_readmission_<N>d'`` with N equal to ``followup_days``):
        another ``outcome_visit_type`` visit starts in (e + G, e + F]. ``'mortality'``: see ``mortality_type``.
        ``'readmission_or_death'`` (alias ``'composite_readmit_or_death'``): readmission or death in (e + G, e + F].
        ``'none'``: cohort only; ``outcome_flag`` and ``outcome_date`` are NULL.
    mortality_type : {"post_discharge", "in_hospital", "fixed_window"}
        Used when ``target_outcome='mortality'``. ``post_discharge``: death in (e + G, e + F];
        ``fixed_window``: death in (s + G, s + F] measured from the index start (SARD-style); ``in_hospital``:
        discharge to a death concept, or death date within [s, e].
    outcome_visit_type : str, int or sequence, default "inpatient"
        Visit types that count as readmissions (``readmission`` and ``readmission_or_death`` outcomes).
    gap_days : int, default 0
        G, the gap between the window anchor and the start of the outcome window (``grace_days`` in
        ``build_readmission_cohort``, ``gap_days`` in ``build_end_of_life_cohort``). Must be < ``followup_days``.
    sampling_rule : {"random", "first", "last"}, default "random"
        Which eligible stay represents a patient: earliest start (``first``), latest start (``last``) or the
        stay minimising ``md5(visit_occurrence_id:random_state)`` (``stable_random``: identical across DuckDB versions
        and engines; ``earliest`` is an alias of ``first``). ``random`` minimises DuckDB ``hash(visit_occurrence_id,
        random_state)``, reproducible within one DuckDB version only (FR-D2); ties broken by
        visit_occurrence_id).
    random_state : int, default 42
        Seed of the ``random`` rule.
    require_verified_followup : bool, default True
        Keeps a stay only if it has an outcome event, or evidence of observation on/after anchor + F (see
        ``followup_evidence``), preventing lost-to-follow-up bias. Not applicable to in-hospital mortality or
        when ``followup_days`` is ``None``. The result column ``followup_verified`` is reported either way.
    death_discharge_concept_ids : int or sequence, optional
        Discharge-disposition concepts meaning "died". Default: ``(4216643,)`` for readmission / cohort-only,
        ``(4216643, 4155309)`` for mortality outcomes (the legacy end-of-life convention; 4155309 is 'Ileal part'
        in Athena; PCORnet ETL versions before the fix wrote it for 'discharged against medical advice' (now
        32216), so on such databases consider passing ``(4216643,)``).
    transfer_discharge_concept_ids : int or sequence, optional
        Discharge-disposition concepts meaning "transferred to another acute-care hospital"; those index stays are
        excluded (replication rule A6: only death and acute transfer are ineligible, AMA is kept). Default none, so
        existing attrition tables do not change; the PCORnet ETL writes ``8717`` for a transfer (``DISCHARGE_STATUS``
        'IP'). Adds the attrition step "Not transferred to another acute-care hospital".
    still_in_hospital_status : str or sequence, optional
        Discharge source values (``discharged_to_source_value``, case and spaces ignored) meaning the patient was still in hospital
        when the data were extracted (PCORnet DISCHARGE_STATUS ``"SH"``); those index stays have no discharge and are excluded
        (0.34.2; the legacy notebooks dropped SH with IP and EX). Default none. Adds the attrition step "Discharged (not still in
        hospital)". A database without ``discharged_to_source_value`` skips the step with a warning.
    diabetes_drug_rule : {"names", "atc_a10", "rxnorm_cuis"}, default "names"
        Medication arm of ``require_diabetes``. ``names`` (default, unchanged) matches ten drug names in
        ``drug_source_value``. ``atc_a10`` matches ``drug_concept_id`` that descends from ATC A10 in ``concept_ancestor``
        (branded drugs and combinations included). ``rxnorm_cuis`` matches the RxNorm concepts of ``diabetes_rxnorm_cuis``
        (a list of CUIs, or a text/CSV file with one per line, e.g. the SAS extraction's list) and nothing below them, so the
        list must name the codes the records use (clinical drugs), not only ingredients.
        The last two need the vocabulary on the connection.
    diabetes_drug_records : {"all", "prescribed", "prescribed_not_pregnant"}, default "all"
        Drug records the medication arm reads. ``all`` (default, unchanged) takes every ``drug_exposure`` row, doses given in
        hospital and dispensings included. ``prescribed`` takes prescriptions only (``drug_type_concept_id`` 32838, 38000177 or
        32817), as the SAS extraction did; a prescription written during a hospital stay counts. An error when the database has
        no prescription record. ``prescribed_not_pregnant`` also leaves out a prescription with a pregnancy or birth code (ICD-10-CM
        O, Z33, Z34, Z36, Z37, Z39, Z3A; ICD-9-CM 630-679, V22-V24, V27 in ``condition_source_value``) within 280 days of it, up
        to the discharge of the stay; a diagnosis, an HbA1c of 6.5 % or more or another prescription still qualifies the patient.
        Only the medication arm changes, not the metformin-only exclusion.
    exclude_metformin_only_prediabetes_pcos : bool or {"icd10", "snomed", "both"}, default False
        Drop patients whose only diabetes drug is metformin and who have prediabetes or PCOS and no diabetes diagnosis
        (see :func:`omop_etl.exclusions.find_metformin_only_prediabetes_pcos`). ``True`` means ``"icd10"`` (PCOS = ICD-10
        E28.2 / "Polycystic ovary syndrome"); ``"snomed"`` uses SNOMED 69878008 / "Polycystic ovary". Adds the attrition
        step "Not metformin-only prediabetes / PCOS (patient-level)".
    metformin_only_keep_hba1c : bool, default False
        Keep a patient of that exclusion who has an HbA1c of 6.5 % or more at any time (same rows and unit rules as the HbA1c
        criterion). Needs ``exclude_metformin_only_prediabetes_pcos``.
    min_admit_date, max_admit_date : str, date or None, default None
        Calendar bounds on the index admission date (inclusive), e.g. ``min_admit_date="2010-01-01"``,
        ``max_admit_date="2022-09-30"``. They are shorthand for ``study_window=(min_admit_date, max_admit_date)`` and are
        counted in the same attrition step ("study window"), so dropped stays appear in the CONSORT table. Combining them
        with a ``study_window`` that disagrees raises ``ValueError``; a ``study_window`` bound that is ``None`` takes the
        value of the matching argument.
    sample_stay_rule : {"random", "earliest", "latest", "all"} or None, default None
        Protocol-level name for the stay-per-patient choice (``None`` keeps ``sampling_rule`` / ``one_per_patient``
        unchanged, so existing calls do not change). ``"random"`` is the **MD5-based** ``stable_random`` rule, identical
        across DuckDB versions and sites for a given ``random_seed``; ``"earliest"`` = ``first``; ``"latest"`` = ``last``;
        ``"all"`` keeps every eligible stay (``one_per_patient=False``; ``stay_rank`` follows the stable random order).
        When given it overrides ``sampling_rule`` and ``one_per_patient``.
    random_seed : int, optional
        Seed of the random rule; when given it overrides ``random_state``.
    merge_episodes_days : int or None, default None
        Sensitivity analysis (0.35.0, issue 106). ``None`` (default) keeps every stay as recorded: a readmission must start
        after the discharge day, so one that starts on the discharge day or overlaps the index stay is not counted (the legacy
        rule). An integer first merges the index and outcome visit types of a person into episodes (:func:`episode_view_sql`):
        ``0`` joins overlapping stays and a stay starting on the discharge day of the one before, ``k`` also those starting up
        to ``k`` days later. Every rule (length of stay, death and transfer at discharge, the outcome) then applies to the
        episode, which keeps its first stay's ``visit_occurrence_id``. The CDM is not changed (a temporary view). Features
        extracted afterwards read the unmerged ``visit_occurrence`` and join diagnoses by that first stay's id, so the discharge
        status and the visit-linked diagnosis counts describe the first stay, not the episode: use it for the cohort and outcome
        counts, not as a feature table.
    death_sources : {"death_table", "discharge_disposition"} or sequence, optional
        Where a patient's death date comes from: the ``death`` table and / or the end date of any visit
        discharged to a death concept. Default: ``death_table`` only for readmission / cohort-only, both for
        mortality outcomes.
    readmission_estimand : {"survivors", "population"}, default "survivors"
        Readmission outcomes only. ``"survivors"`` (default, as in every earlier release): a patient who dies within the
        window without another record has no verified follow-up and leaves the cohort, so the rate is readmission among
        window survivors and the cohort holds no competing deaths. ``"population"``: a death after discharge completes
        follow-up (``"death"`` is added to ``followup_evidence`` and counts from discharge, not from day F), so those
        patients stay with ``outcome_flag = 0`` and :func:`prepare_competing_risks_data` / :func:`estimate_cif` /
        :func:`fine_gray_estimator` see them as competing events (population-level risk).
    followup_evidence : sequence of str, optional
        Records that verify follow-up when dated on/after anchor + F: any of ``'observation_period'`` (period end),
        ``'visit'`` (another visit's start), ``'measurement'``, ``'condition'``, ``'drug'`` (record dates) and
        ``'death'`` (death date). Default: the four record types for readmission / cohort-only, all six for
        mortality outcomes.
    age_method : {"completed_years", "year_difference"}, default "completed_years"
        ``completed_years`` is the exact age in whole years on the index date (``date_sub``). ``year_difference``
        (deprecated, kept to reproduce older results) is ``date_diff('year', birth, index_start)``, the number of
        calendar-year boundaries crossed, which overstates age by one year before the birthday and so admits people
        just under ``min_age``; it emits a ``FutureWarning``. Missing birth month / day count as 1.
    cohort_definition_id : int, default 1
        Id written to ``cohort`` / ``cohort_definition``.
    outcome_cohort_id : int, optional
        When given (and ``materialise=True``), the outcome events are written under this id. Readmission
        outcomes write each qualifying readmission visit (start, end); mortality and composite outcomes write a
        one-day event on ``outcome_date``.
    cohort_name, cohort_description : str, optional
        Metadata for ``cohort_definition``; the description defaults to a summary of all settings.
    materialise : bool or "auto", default "auto"
        ``True`` writes the cohort to the OMOP ``cohort`` / ``cohort_definition`` tables (created if missing),
        exactly as the legacy builders do; rows for the same ids are replaced, so re-running is idempotent. It
        raises ``RuntimeError`` on a read-only connection. ``False`` leaves the database untouched. ``"auto"``
        writes unless the connection is read-only, in which case it emits a ``UserWarning`` and behaves like
        ``False`` (so the same call works on ``omop_connect(..., read_only=True)`` connections).
    table_name : str, optional
        Also persist the full result as this table (up to three dot-separated plain identifiers).
    schema : str, optional
        Schema (or ``catalog.schema``) holding the CDM tables. Default: resolved through the search path.
    attrition : bool, default True
        Compute the stepwise patient attrition (via :func:`compute_attrition`) into ``attrs``. With
        ``one_per_patient=False`` it also has ``stays_retained`` / ``stays_dropped``. It is a DataFrame, so set
        ``df.attrs = {}`` before ``pd.concat`` of several cohort frames (pandas compares ``attrs`` and raises).
    one_per_patient : bool, default True
        ``False`` returns every eligible stay per patient with an extra ``stay_rank`` column (1 = the stay
        ``sampling_rule`` would pick, so the rank-1 rows equal the one-per-patient cohort). Models on such output
        need patient-grouped cross-validation folds and patient-clustered intervals. Cannot be combined with
        ``persist_keys``.
    persist_keys : path, optional
        CSV (``subject_id,visit_occurrence_id``, sorted by subject) of the selected index stays. When the file
        exists, the listed stays are preferred over resampling (so selection is identical across re-runs, sites
        sharing the file, and changed seeds); a patient missing from the file, or whose listed stay is no longer
        eligible, is sampled by ``sampling_rule`` and the file is rewritten. The file is only written when its
        content changes, and is byte-identical for identical selections.

    Returns
    -------
    pandas.DataFrame
        One row per patient, ordered by ``subject_id``: ``cohort_definition_id, subject_id, cohort_start_date``
        (index visit start), ``cohort_end_date`` (index visit end), ``visit_occurrence_id, visit_concept_id,
        outcome_flag, outcome_date, followup_verified, age_at_index, los_days, discharged_to_concept_id,
        target_outcome``. ``attrs['attrition']`` holds the :func:`compute_attrition` rows as a list of dicts (:func:`cohort_attrition` gives a DataFrame) (CONSORT steps, in the
        order: visit type, study window, age, length of stay, wash-in, in-hospital death, verified follow-up),
        ``attrs['summary']`` the :func:`get_cohort_summary` row when materialised into the default schema, and
        ``attrs['definition']`` a dict of the resolved settings.

    Raises
    ------
    ValueError
        For an unknown ``visit_type`` / ``target_outcome`` / ``sampling_rule``, negative or non-whole numbers,
        a malformed or inverted ``study_window``, inconsistent windows (``gap_days >= followup_days``),
        contradictory outcome / death settings, or invalid identifiers.
    RuntimeError
        If ``materialise=True`` (or ``table_name``) is requested on a read-only connection.

    Warns
    -----
    UserWarning
        With ``materialise="auto"`` on a read-only connection: the cohort is returned but not written.

    Notes
    -----
    With ``s`` the index visit start date and ``e`` its end date (DATE values; ``+ n`` adds n days), ``F`` =
    ``followup_days`` and ``G`` = ``gap_days``:

    * **Index stay**: ``visit_concept_id`` in the visit type, ``study_start <= s <= study_end`` (both ends
      inclusive), age at ``s`` >= ``min_age``, ``e - s >= min_los_days``, wash-in satisfied, not an in-hospital
      death.
    * **Wash-in**: an ``observation_period`` with ``start <= s - washin_days`` and ``end >= s`` exists or, as
      fallback evidence when observation periods are missing, another visit of the patient started on or before
      ``s - washin_days`` (inclusive).
    * **Outcome windows** (open on the left, closed on the right): readmission ``e + G < start <= e + F``;
      post-discharge death ``e + G < death <= e + F``; fixed-window death ``s + G < death <= s + F``; in-hospital
      death ``s <= death <= e`` or a discharge disposition in ``death_discharge_concept_ids``.
    * **Verified follow-up**: an outcome event, or evidence (see ``followup_evidence``) dated ``>= anchor + F``,
      where the anchor is ``e`` (``s`` for fixed-window mortality).
    * **Leak-free scoping**: history (wash-in) lies at or before ``s`` and outcomes strictly after the anchor, so
      lookback and outcome periods are disjoint; follow-up evidence is dated ``>= anchor + F``. ``study_window``
      restricts only the index date: follow-up and outcome ascertainment may use records after ``study_end``.

    Reproducing the legacy builders (every example below is asserted against stored golden results):

    * ``build_readmission_cohort(target_visit_concept_ids=T, outcome_visit_concept_ids=O, followup_window_days=F,
      grace_days=G, washin_days=W, index_selection_rule=R, random_state=S, require_verified_followup=V)`` ==
      ``define_study_cohort(visit_type=T, outcome_visit_type=O, followup_days=F, gap_days=G, washin_days=W,
      sampling_rule=R, random_state=S, require_verified_followup=V, min_age=18)``;
    * ``build_end_of_life_cohort(mortality_type=M, mortality_window_days=F, gap_days=G, min_age=A, ...)`` ==
      ``define_study_cohort(target_outcome='mortality', mortality_type=M, followup_days=F, gap_days=G, min_age=A, ...)``
      (for ``composite_readmit_or_death`` use ``target_outcome='readmission_or_death'``).

    Examples
    --------
    >>> cohort = define_study_cohort(
    ...     con,
    ...     visit_type="inpatient",
    ...     study_window=("2017-01-01", "2020-12-31"),
    ...     min_age=18,
    ...     min_los_days=1,
    ...     washin_days=365,
    ...     followup_days=30,
    ...     exclude_in_hospital_death=True,
    ...     target_outcome="all_cause_readmission_30d",
    ... )  # doctest: +SKIP
    >>> cohort.attrs["attrition"]  # doctest: +SKIP
    """
    from omop_etl.db_build import warn_if_stale

    warn_if_stale(con)  # a database built under older stored rules, or by an unknown builder, is named once (item 47)
    sampling_rule, one_per_patient, random_state, study_window = _apply_protocol_aliases(
        sample_stay_rule, random_seed, min_admit_date, max_admit_date, sampling_rule=sampling_rule,
        one_per_patient=one_per_patient, random_state=random_state, study_window=study_window)
    one_per_patient = _flag(one_per_patient, "one_per_patient")
    if not one_per_patient and persist_keys is not None:
        raise ValueError("persist_keys pins one index stay per patient and cannot be combined with one_per_patient=False.")
    visit_ids = _resolve_visit_types(visit_type, "visit_type", allow_none=True)
    study_start, study_end = _resolve_study_window(study_window)
    min_age_n = _whole_number(min_age, "min_age", minimum=0, allow_none=True)
    washin_n = _whole_number(washin_days, "washin_days", minimum=0, allow_none=True) or 0
    followup_n = _whole_number(followup_days, "followup_days", minimum=1, allow_none=True)
    gap_n = _whole_number(gap_days, "gap_days", minimum=0)
    seed_n = _whole_number(random_state, "random_state")
    cohort_id = _whole_number(cohort_definition_id, "cohort_definition_id")
    verified = _flag(require_verified_followup, "require_verified_followup")
    materialise = _materialise_mode(materialise)
    attrition = _flag(attrition, "attrition")
    rule, method = _resolve_sampling_and_age(sampling_rule, age_method)
    if schema is not None:
        _quote_ident_path(schema, "schema", 2)
    if table_name is not None:
        _quote_ident_path(table_name, "table_name", 3)

    outcome, label = _resolve_outcome(target_outcome, mortality_type, followup_n)
    min_los, exclude, window = _resolve_stay_rules(outcome, label, min_los_days, exclude_in_hospital_death, followup_n, gap_n,
                                                   verified)
    outcome_ids = _resolve_visit_types(
        "inpatient" if outcome_visit_type is None else outcome_visit_type, "outcome_visit_type", allow_none=False
    )
    death_ids, transfer_ids, sources, evidence = _resolve_death_conventions(
        outcome, death_discharge_concept_ids, transfer_discharge_concept_ids, death_sources, followup_evidence)
    if readmission_estimand not in ("survivors", "population"):
        raise ValueError(f"readmission_estimand must be 'survivors' or 'population', not {readmission_estimand!r}.")
    population = readmission_estimand == "population"
    if population:
        if outcome != "readmission":
            raise ValueError("readmission_estimand='population' applies to readmission outcomes only "
                             f"(target_outcome={target_outcome!r}).")
        evidence = tuple(evidence) + (() if "death" in evidence else ("death",))
    oid = _resolve_outcome_cohort_id(outcome_cohort_id, outcome, cohort_id)
    mf_pcos = _resolve_metformin_pcos(exclude_metformin_only_prediabetes_pcos)
    if metformin_only_keep_hba1c and mf_pcos is None:
        raise ValueError("metformin_only_keep_hba1c=True needs exclude_metformin_only_prediabetes_pcos.")
    drug_ancestors, drug_ca = _resolve_diabetes_drug_rule(con, diabetes_drug_rule, diabetes_rxnorm_cuis, schema)
    drug_records = _resolve_diabetes_drug_records(con, diabetes_drug_records, schema)
    diabetes_ca = None
    if require_diabetes:
        from omop_etl.exclusions import resolve_concept_ancestor_ref
        diabetes_ca = resolve_concept_ancestor_ref(con, schema)
    sih = _resolve_still_in_hospital(con, schema, still_in_hospital_status)
    spec = _StudySpec(
        cohort_id=cohort_id, outcome=outcome, label=label, schema=schema, visit_ids=visit_ids,
        outcome_visit_ids=outcome_ids, study_start=study_start, study_end=study_end, min_age=min_age_n,
        age_method=method, min_los_days=min_los, washin_days=washin_n, exclude_death=exclude,
        death_ids=tuple(death_ids), death_sources=tuple(sources), transfer_ids=tuple(transfer_ids), still_in_hospital=sih, window_days=window, gap_days=gap_n,
        verified=verified, evidence=tuple(evidence), rule=rule, seed=seed_n,
        require_diabetes=bool(require_diabetes), diabetes_drug_rule=diabetes_drug_rule,
        diabetes_drug_ancestors=drug_ancestors, concept_ancestor_ref=drug_ca, diabetes_ancestor_ref=diabetes_ca,
        diabetes_drug_records=drug_records,
        metformin_only_pcos=mf_pcos, metformin_only_keep_hba1c=bool(metformin_only_keep_hba1c),
        one_per_patient=one_per_patient, death_completes_followup=population,
    )
    spec, merge_n = _apply_episode_merge(con, spec, merge_episodes_days, visit_ids, outcome_ids)

    _warn_unmapped_transfer_discharge(con, spec)
    check_observation_period_ends(con)

    keys_path = Path(persist_keys) if persist_keys is not None else None
    spec = _pin_persisted_keys(con, keys_path, spec)
    materialise = _resolve_auto_materialise(con, schema, materialise)

    name = cohort_name or "Study Cohort"
    mat_kwargs = dict(
        name=name,
        description=cohort_description or _describe_study(spec),
        outcome_cohort_id=oid,
        outcome_name=f"{name} - Outcome ({label})",
        outcome_description=f"Outcome events ({label}) for {name}",
        outcome_style="visits" if outcome == "readmission" else "event_date",
        overwrite=True,
    )
    if spec.metformin_only_pcos:
        _create_metformin_only_table(con, spec)
    df = _execute_study(con, spec, one_per_patient=one_per_patient, materialise=materialise, table_name=table_name,
                        mat_kwargs=mat_kwargs, keys_path=keys_path, attrition=attrition)
    if materialise and schema is None:
        df.attrs["summary"] = get_cohort_summary(con, cohort_id)
    df.attrs["definition"] = _study_definition(
        spec, visit_ids=visit_ids, outcome_ids=outcome_ids, death_ids=death_ids, sources=sources, transfer_ids=transfer_ids,
        evidence=evidence, diabetes_drug_rule=diabetes_drug_rule, one_per_patient=one_per_patient, merge_n=merge_n,
        readmission_estimand=readmission_estimand)
    return df


#: What each argument of :func:`define_study_cohort` is when a run leaves it out (``omop_etl.manuscript_rules`` describes a run from it).
_STUDY_COHORT_DEFAULTS = {n: p.default for n, p in inspect.signature(define_study_cohort).parameters.items()}

_STUDY_EPISODES_VIEW = "_study_episodes"


def episode_view_sql(con, visit_table: str, visit_concept_ids: Sequence[int], merge_days: int) -> str:
    """SQL of the visits with stays merged into episodes (0.35.0, issue 106; the episode-merging sensitivity analysis).

    Visits of ``visit_concept_ids`` of one person are merged when one starts no later than ``merge_days`` after the latest end
    of the episode so far: ``0`` merges overlapping stays and a stay that starts on the discharge day of the one before (a transfer
    or a same-day readmission, which the readmission rule ``start > discharge`` never counts), ``1`` also the next day. The episode
    keeps its first stay's row (``visit_occurrence_id``, type, admission) with the earliest start, the latest end and the discharge
    status of the stay that ends last. Other visits are returned unchanged."""
    cols = [r[0] for r in con.execute(f"DESCRIBE SELECT * FROM {visit_table}").fetchall()]
    low = {c.lower(): c for c in cols}
    ids = _int_list(visit_concept_ids)
    k = int(merge_days)
    rep = ["e._s AS visit_start_date", "e._e AS visit_end_date"]
    rep += [f'l."{low[c]}" AS "{low[c]}"' for c in ("visit_end_datetime", "discharged_to_concept_id", "discharged_to_source_value")
            if c in low]
    order = "visit_start_date, visit_end_date, visit_occurrence_id"
    return f"""
        WITH m AS (SELECT * FROM {visit_table} WHERE visit_concept_id IN ({ids})),
        o AS (SELECT person_id, visit_occurrence_id, visit_start_date, visit_end_date,
                     max(visit_end_date) OVER (PARTITION BY person_id ORDER BY {order}
                                               ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) AS _prev_end FROM m),
        g AS (SELECT *, sum(CASE WHEN _prev_end IS NULL OR CAST(visit_start_date AS DATE) > CAST(_prev_end AS DATE) + {k} THEN 1 ELSE 0 END)
                        OVER (PARTITION BY person_id ORDER BY {order} ROWS UNBOUNDED PRECEDING) AS _ep FROM o),
        e AS (SELECT person_id, _ep, min(visit_start_date) AS _s, max(visit_end_date) AS _e,
                     arg_min(visit_occurrence_id, struct_pack(a := visit_start_date, b := visit_end_date, c := visit_occurrence_id)) AS _first,
                     arg_max(visit_occurrence_id, struct_pack(n := visit_end_date IS NOT NULL, a := visit_end_date, b := visit_start_date,
                                                               c := visit_occurrence_id)) AS _last
              FROM g GROUP BY person_id, _ep)
        SELECT f.* REPLACE ({", ".join(rep)})
        FROM e JOIN m f ON f.visit_occurrence_id = e._first JOIN m l ON l.visit_occurrence_id = e._last
        UNION ALL
        SELECT * FROM {visit_table} WHERE visit_concept_id IS NULL OR visit_concept_id NOT IN ({ids})"""


def _write_index_keys(df: pd.DataFrame, path: Path) -> None:
    """Writes ``subject_id,visit_occurrence_id`` sorted by subject; leaves an identical file untouched."""
    keys = df[["subject_id", "visit_occurrence_id"]].sort_values("subject_id")
    text = keys.to_csv(index=False, lineterminator=chr(10))
    path = Path(path)
    if path.exists() and path.read_bytes() == text.encode("utf-8"):
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


# ---- legacy builders: thin wrappers over the engine -------------------------------------------------

def _legacy_ids(value: Any) -> tuple[int, ...] | None:
    if value is None:
        return None
    if isinstance(value, numbers.Integral):
        return (int(value),)
    return tuple(int(x) for x in value)


def build_readmission_cohort(
    con: duckdb.DuckDBPyConnection,
    cohort_id: int = 1,
    outcome_cohort_id: int | None = None,
    cohort_name: str = "Inpatient 30-Day Readmission Cohort",
    cohort_description: str | None = None,
    target_visit_concept_ids: int | Sequence[int] = (9201,),
    outcome_visit_concept_ids: int | Sequence[int] = (9201,),
    followup_window_days: int = 30,
    grace_days: int = 0,
    washin_days: int = 365,
    index_selection_rule: str = "random",
    random_state: int = 42,
    require_verified_followup: bool = True,
    table_name: str | None = None,
) -> pd.DataFrame:
    r"""Constructs a leak-free 30-day readmission cohort in DuckDB.

    Implements standard hospital readmission protocol:
        1. Index Admission: Adult (age >= 18 at admission), inpatient visit,
           length of stay >= 1 day, discharged alive (no in-hospital death).
        2. Verified Follow-up: Admission is eligible only if patient has an acute
           readmission in (discharge + grace_days, discharge + followup_window_days],
           OR active system encounters >= discharge + followup_window_days (preventing
           lost-to-follow-up censoring bias).
        3. Index Sampling: When multiple eligible admissions exist, samples one per patient
           using a reproducible seed (or first/last).
        4. Outcome Scoping: All-cause readmission strictly scoped to post-discharge window,
           completely disjoint from prior lookback history.

    This is a thin wrapper over the shared study-cohort engine (see :func:`define_study_cohort`, which
    generalises it): the legacy conventions (death from the death table and the index stay's own discharge
    disposition 4216643; follow-up evidenced by later visits, measurements, conditions or drug exposures;
    age as calendar-year difference) are pinned here and covered by golden-file tests.

    Args:
        con: Active DuckDB connection.
        cohort_id: Integer identifier for target index cohort in OMOP cohort table.
        outcome_cohort_id: Optional integer cohort ID for materialized readmission outcome cohort.
        cohort_name: Display name for cohort_definition table.
        cohort_description: Description for cohort_definition table.
        target_visit_concept_ids: Visit concept IDs defining index stay (default 9201: Inpatient).
        outcome_visit_concept_ids: Visit concept IDs defining outcome readmission (default 9201).
        followup_window_days: Days post-discharge for readmission window (default 30).
        grace_days: Grace period days immediately post-discharge before outcome window begins (default 0).
        washin_days: Prior observation window requirement in days (default 365).
        index_selection_rule: 'random' (reproducible seed), 'first', or 'last'.
        random_state: Integer seed for reproducible random index admission sampling (default 42).
        require_verified_followup: Whether to filter out lost-to-follow-up censored patients (default True).
        table_name: Optional custom table name to materialize the full index cohort with metadata.

    Returns:
        pd.DataFrame: Cohort records with metadata (cohort_definition_id, subject_id,
                      cohort_start_date, cohort_end_date, visit_occurrence_id, outcome_flag,
                      los_days, age_at_admission, discharged_to_concept_id).
    """
    rule = index_selection_rule.lower().strip()
    if rule not in _SAMPLING_RULES:
        raise ValueError(f"Unsupported index_selection_rule '{index_selection_rule}'. Use 'random', 'first', or 'last'.")

    spec = _StudySpec(
        cohort_id=int(cohort_id), outcome="readmission", label="all_cause_readmission",
        visit_ids=_legacy_ids(target_visit_concept_ids), outcome_visit_ids=_legacy_ids(outcome_visit_concept_ids),
        min_age=18, age_method="completed_years", min_los_days=1,
        washin_days=int(washin_days) if washin_days and washin_days > 0 else 0,
        exclude_death=True, death_ids=_READMISSION_CONVENTIONS["death_ids"],
        death_sources=_READMISSION_CONVENTIONS["death_sources"], transfer_ids=_READMISSION_CONVENTIONS["transfer_ids"],
        window_days=int(followup_window_days),
        gap_days=int(grace_days), verified=bool(require_verified_followup),
        evidence=_READMISSION_CONVENTIONS["evidence"], rule=rule, seed=int(random_state),
    )
    projection = (
        "cohort_definition_id, subject_id, cohort_start_date, cohort_end_date, visit_occurrence_id, outcome_flag, "
        "los_days, age_at_index AS age_at_admission, discharged_to_concept_id"
    )
    return _run_study_engine(
        con, spec, projection, materialise=True, table_name=table_name,
        materialize_kwargs=dict(
            name=cohort_name,
            description=cohort_description or "Inpatient 30-day readmission index cohort",
            outcome_cohort_id=outcome_cohort_id,
            outcome_name=f"{cohort_name} - Readmission Outcome",
            outcome_description="Patients experiencing 30-day readmission outcome",
            outcome_style="visits",
            overwrite=True,
        ),
    )


def build_end_of_life_cohort(
    con: duckdb.DuckDBPyConnection,
    cohort_id: int = 1,
    outcome_cohort_id: int | None = 2,
    cohort_name: str = "End of Life Cohort",
    cohort_description: str | None = None,
    mortality_type: str = "post_discharge",
    target_visit_concept_ids: int | Sequence[int] | None = (9201,),
    outcome_visit_concept_ids: int | Sequence[int] = (9201,),
    mortality_window_days: int = 30,
    gap_days: int = 0,
    min_age: int = 18,
    washin_days: int = 365,
    require_verified_followup: bool = True,
    index_selection_rule: str = "random",
    random_state: int = 42,
    table_name: str | None = None,
    schema: str = "main",
    overwrite: bool = True,
) -> pd.DataFrame:
    r"""Constructs a standardized End of Life / Mortality cohort in DuckDB.

    Supports four mortality ascertainment paradigms:
        1. "in_hospital": In-hospital mortality during the index stay (expired/died in hospital).
        2. "post_discharge": Post-discharge mortality within (t_discharge + gap_days, t_discharge + mortality_window_days].
        3. "fixed_window": SARD-style EOL prediction within (t_index + gap_days, t_index + mortality_window_days].
        4. "composite_readmit_or_death": Clinical composite of acute readmission OR all-cause death post-discharge.

    Resolves dual OMOP death sources:
        - `death` table: `death_date` linked to `person_id`.
        - `visit_occurrence` table: `discharged_to_concept_id IN (4216643, 4155309)` (Expired / 'Ileal part'; the legacy convention, see ``death_discharge_concept_ids``).

    This is a thin wrapper over the shared study-cohort engine (see :func:`define_study_cohort`, which
    generalises it); its legacy conventions are pinned here and covered by golden-file tests.

    Args:
        con: Active DuckDB connection.
        cohort_id: Target cohort definition ID in OMOP cohort table (default 1).
        outcome_cohort_id: Optional outcome cohort definition ID (default 2). Set None to skip outcome cohort table population.
        cohort_name: Display name for cohort_definition table.
        cohort_description: Detailed description for cohort_definition table.
        mortality_type: Mode of mortality ascertainment ('in_hospital', 'post_discharge', 'fixed_window', 'composite_readmit_or_death').
        target_visit_concept_ids: Visit concept IDs defining qualifying index encounters (default 9201: Inpatient).
        outcome_visit_concept_ids: Visit concept IDs defining readmissions for composite mode (default 9201).
        mortality_window_days: Number of days for mortality outcome window (e.g. 30, 90, 180). Default 30.
        gap_days: Days between index date / discharge and start of outcome window (default 0; e.g. 90 for SARD EOL).
        min_age: Minimum patient age at index encounter (default 18).
        washin_days: Baseline continuous observation lookback requirement before index stay (default 365).
        require_verified_followup: If True, excludes lost-to-follow-up patients without confirmed survival follow-up (default True).
        index_selection_rule: 'random' (reproducible seed), 'first', or 'last'.
        random_state: Seed for reproducible random sampling (default 42).
        table_name: Optional custom table name in DuckDB to materialize cohort records with metadata.
        schema: CDM schema containing tables (default 'main').
        overwrite: If True, cleans existing cohort and cohort_definition entries for cohort_id and outcome_cohort_id (default True).

    Returns:
        pd.DataFrame: Cohort records with metadata (cohort_definition_id, subject_id,
                      cohort_start_date, cohort_end_date, visit_occurrence_id, outcome_flag,
                      outcome_date, mortality_type, age_at_index, los_days, discharged_to_concept_id).
    """
    m_type = mortality_type.lower().strip()
    if m_type not in _MORTALITY_TYPES:
        raise ValueError(f"Unsupported mortality_type '{mortality_type}'. Must be one of {_MORTALITY_TYPES}.")

    rule = index_selection_rule.lower().strip()
    if rule not in _SAMPLING_RULES:
        raise ValueError(f"Unsupported index_selection_rule '{index_selection_rule}'. Use 'random', 'first', or 'last'.")

    outcome = "composite" if m_type == "composite_readmit_or_death" else m_type
    min_los, exclude = _AUTO_STAY_RULES[outcome]
    spec = _StudySpec(
        cohort_id=int(cohort_id), outcome=outcome, label=m_type, schema=schema,
        visit_ids=_legacy_ids(target_visit_concept_ids), outcome_visit_ids=_legacy_ids(outcome_visit_concept_ids),
        min_age=int(min_age), age_method="completed_years", min_los_days=min_los,
        washin_days=int(washin_days) if washin_days and washin_days > 0 else 0,
        exclude_death=exclude, death_ids=_END_OF_LIFE_CONVENTIONS["death_ids"],
        death_sources=_END_OF_LIFE_CONVENTIONS["death_sources"],
        window_days=int(mortality_window_days) if m_type != "in_hospital" else None, gap_days=int(gap_days),
        verified=bool(require_verified_followup), evidence=_END_OF_LIFE_CONVENTIONS["evidence"],
        rule=rule, seed=int(random_state),
    )
    projection = (
        "cohort_definition_id, subject_id, cohort_start_date, cohort_end_date, visit_occurrence_id, outcome_flag, "
        "outcome_date, target_outcome AS mortality_type, age_at_index, los_days, discharged_to_concept_id"
    )
    return _run_study_engine(
        con, spec, projection, materialise=True, table_name=table_name,
        materialize_kwargs=dict(
            name=cohort_name,
            description=cohort_description or f"{cohort_name} ({m_type})",
            outcome_cohort_id=outcome_cohort_id,
            outcome_name=f"{cohort_name} Outcome",
            outcome_description=f"Outcome events for {cohort_name}",
            outcome_style="event_date",
            overwrite=bool(overwrite),
        ),
    )


# Alias for clinical consistency
build_mortality_cohort = build_end_of_life_cohort


def prepare_competing_risks_data(
    con: duckdb.DuckDBPyConnection,
    cohort_table: str = "cohort",
    cohort_id: int | None = None,
    followup_window_days: int = 30,
    grace_days: int = 0,
    outcome_visit_concept_ids: int | Sequence[int] = (9201,),
) -> tuple[pd.DataFrame, dict]:
    r"""Prepares competing risk survival data for readmission vs. post-discharge mortality.

    Under CMS HRRP and traditional binary readmission models, patients who die post-discharge
    without an acute readmission are often either censored or mislabeled as non-events (survivors),
    introducing survivor bias into hospital benchmarking.

    This function formats index stays into a 3-state competing risk survival framework:
        - Status 0: Censored (event-free throughout the entire follow-up window)
        - Status 1: Primary event of interest (acute hospital readmission)
        - Status 2: Competing event (all-cause mortality post-discharge without readmission)

    Args:
        con: Active DuckDB connection.
        cohort_table: Source cohort table name containing index stays (default "cohort").
        cohort_id: Optional cohort_definition_id to filter cohort_table.
        followup_window_days: Observation horizon in days (default 30).
        grace_days: Days post-discharge before outcome evaluation begins (default 0).
        outcome_visit_concept_ids: Visit concept IDs for readmission (default (9201,)).

    Returns:
        tuple[pd.DataFrame, dict]:
            - DataFrame with columns:
                - subject_id: Person identifier
                - visit_occurrence_id: Index visit identifier
                - cohort_start_date: Index admission date
                - cohort_end_date: Index discharge date
                - time_days: Follow-up time in days (min of readmit, death, or followup window)
                - status: Competing risk status (0 = censored, 1 = readmission, 2 = competing death)
                - event_type: Descriptive label ("censored", "readmission", "death_competing")
                - composite_event: Binary indicator (1 if status in (1, 2) else 0)
            - Summary dictionary with event counts, crude rates, and competing-risk metrics.
    """
    if isinstance(outcome_visit_concept_ids, int):
        out_ids = [outcome_visit_concept_ids]
    else:
        out_ids = list(outcome_visit_concept_ids)
    out_in = ", ".join(str(int(x)) for x in out_ids)

    cohort_filter = f"WHERE c.cohort_definition_id = {int(cohort_id)}" if cohort_id is not None else ""

    cols = [r[0].lower() for r in con.execute(f"DESCRIBE SELECT * FROM {cohort_table}").fetchall()]
    vid_col = "c.visit_occurrence_id" if "visit_occurrence_id" in cols else "v.visit_occurrence_id"

    query = f"""
    WITH cohort_src AS (
        SELECT 
            c.subject_id,
            c.cohort_start_date,
            c.cohort_end_date,
            {vid_col} AS visit_occurrence_id
        FROM {cohort_table} c
        LEFT JOIN visit_occurrence v 
          ON v.person_id = c.subject_id 
         AND v.visit_start_date = c.cohort_start_date
        {cohort_filter}
    ),
    earliest_readmit AS (
        SELECT 
            cs.subject_id,
            cs.cohort_start_date,
            cs.cohort_end_date,
            cs.visit_occurrence_id,
            MIN(ro.visit_start_date) AS readmit_date
        FROM cohort_src cs
        LEFT JOIN visit_occurrence ro
          ON ro.person_id = cs.subject_id
         AND ro.visit_occurrence_id != cs.visit_occurrence_id
         AND ro.visit_concept_id IN ({out_in})
         AND ro.visit_start_date > (cs.cohort_end_date + {int(grace_days)})
         AND ro.visit_start_date <= (cs.cohort_end_date + {int(followup_window_days)})
        GROUP BY cs.subject_id, cs.cohort_start_date, cs.cohort_end_date, cs.visit_occurrence_id
    ),
    earliest_death AS (
        SELECT 
            cs.subject_id,
            cs.cohort_start_date,
            cs.cohort_end_date,
            cs.visit_occurrence_id,
            MIN(d.death_date) AS death_date
        FROM cohort_src cs
        LEFT JOIN (
            SELECT person_id, death_date FROM death
            UNION
            SELECT person_id, visit_end_date AS death_date 
            FROM visit_occurrence 
            WHERE discharged_to_concept_id = 4216643
        ) d
          ON d.person_id = cs.subject_id
         AND d.death_date > cs.cohort_end_date
         AND d.death_date <= (cs.cohort_end_date + {int(followup_window_days)})
        GROUP BY cs.subject_id, cs.cohort_start_date, cs.cohort_end_date, cs.visit_occurrence_id
    ),
    combined AS (
        SELECT 
            r.subject_id,
            r.cohort_start_date,
            r.cohort_end_date,
            r.visit_occurrence_id,
            r.readmit_date,
            d.death_date,
            date_diff('day', r.cohort_end_date, r.readmit_date) AS days_to_readmit,
            date_diff('day', r.cohort_end_date, d.death_date) AS days_to_death
        FROM earliest_readmit r
        JOIN earliest_death d
          ON d.subject_id = r.subject_id
         AND d.cohort_start_date = r.cohort_start_date
         AND d.cohort_end_date = r.cohort_end_date
         AND COALESCE(d.visit_occurrence_id, -1) = COALESCE(r.visit_occurrence_id, -1)
    )
    SELECT 
        subject_id,
        visit_occurrence_id,
        cohort_start_date,
        cohort_end_date,
        CAST(CASE 
            WHEN readmit_date IS NOT NULL AND (death_date IS NULL OR readmit_date <= death_date) THEN days_to_readmit
            WHEN death_date IS NOT NULL AND (readmit_date IS NULL OR death_date < readmit_date) THEN days_to_death
            ELSE {int(followup_window_days)}
        END AS INTEGER) AS time_days,
        CAST(CASE 
            WHEN readmit_date IS NOT NULL AND (death_date IS NULL OR readmit_date <= death_date) THEN 1
            WHEN death_date IS NOT NULL AND (readmit_date IS NULL OR death_date < readmit_date) THEN 2
            ELSE 0
        END AS INTEGER) AS status,
        CASE 
            WHEN readmit_date IS NOT NULL AND (death_date IS NULL OR readmit_date <= death_date) THEN 'readmission'
            WHEN death_date IS NOT NULL AND (readmit_date IS NULL OR death_date < readmit_date) THEN 'death_competing'
            ELSE 'censored'
        END AS event_type,
        CAST(CASE 
            WHEN (readmit_date IS NOT NULL OR death_date IS NOT NULL) THEN 1 
            ELSE 0 
        END AS INTEGER) AS composite_event
    FROM combined
    ORDER BY subject_id, cohort_start_date;
    """
    df = con.execute(query).df()
    n_total = len(df)
    n_readmit = int((df["status"] == 1).sum()) if n_total > 0 else 0
    n_competing = int((df["status"] == 2).sum()) if n_total > 0 else 0
    n_censored = int((df["status"] == 0).sum()) if n_total > 0 else 0
    n_composite = n_readmit + n_competing

    summary = {
        "total_patients": n_total,
        "n_readmissions": n_readmit,
        "readmission_rate": float(n_readmit / n_total) if n_total > 0 else 0.0,
        "n_competing_deaths": n_competing,
        "competing_death_rate": float(n_competing / n_total) if n_total > 0 else 0.0,
        "n_censored": n_censored,
        "censored_rate": float(n_censored / n_total) if n_total > 0 else 0.0,
        "n_composite_events": n_composite,
        "composite_rate": float(n_composite / n_total) if n_total > 0 else 0.0,
        "followup_window_days": followup_window_days,
    }
    return df, summary


class AttritionRecords(list):
    """The attrition rows as a list of dicts, with a deprecated DataFrame-style access path.

    Before 0.11.1 ``cohort.attrs['attrition']`` was a DataFrame. Scripts that still index it by column name or call
    DataFrame methods on it keep working and get a ``FutureWarning``; use :func:`cohort_attrition` for a DataFrame.
    """

    def _frame(self, what):
        warnings.warn(f"cohort.attrs['attrition'] is a list of dicts since 0.11.1; {what} is deprecated on it. "
                      "Use omop_etl.cohort.cohort_attrition(cohort) to get the DataFrame.", FutureWarning, stacklevel=3)
        return pd.DataFrame(list(self))

    def __getitem__(self, item):
        if isinstance(item, str):
            return self._frame(f"indexing by column name {item!r}")[item]
        return super().__getitem__(item)

    def __getattr__(self, name):
        if name.startswith("_") or not hasattr(pd.DataFrame, name):
            raise AttributeError(name)
        return getattr(self._frame(f"'.{name}'"), name)

    def copy(self):
        return AttritionRecords(super().copy())


def cohort_attrition(cohort: pd.DataFrame) -> pd.DataFrame:
    """Returns the attrition table stored on a :func:`define_study_cohort` result as a DataFrame.

    ``cohort.attrs['attrition']`` is a list of dicts (so ``pd.concat`` of cohort frames works); this converts it.
    Empty when the cohort was built with ``attrition=False``.
    """
    att = cohort.attrs.get("attrition")
    if att is None:
        return pd.DataFrame()
    return att.copy() if isinstance(att, pd.DataFrame) else pd.DataFrame(list(att))


def _hidden(v: Any) -> bool:
    return v is None or (isinstance(v, float) and v != v) or v is pd.NA


def _cnt(v: Any, min_cell: int | None) -> str:
    """A shown count with thousands separators, or ``<min_cell`` for a suppressed (NaN) one."""
    return f"<{min_cell or 11}" if _hidden(v) else f"{int(v):,}"


def _pct_txt(v: Any) -> str:
    return "" if _hidden(v) else f"{float(v):.1f}%"


class ConsortAttrition:
    """Represents a CONSORT/STROBE participant attrition flow with multi-format exporters.

    A table suppressed for release (:func:`omop_etl.disclosure.suppress_attrition_table`) has NaN where a count is
    hidden; every exporter writes those as ``<min_cell`` (default 11) and never prints a hidden percentage.
    """

    def __init__(self, df: pd.DataFrame, min_cell: int | None = None):
        self.df = df.copy()
        self.min_cell = min_cell

    def to_csv(self, path: str | Path, *, digits: int = 1) -> Path:
        """Writes the table as CSV, suppressed counts as ``<min_cell``."""
        from omop_etl.consort import consort_table_to_csv

        return consort_table_to_csv(self.df, path, min_cell=self.min_cell or (11 if "suppressed" in self.df.columns else None), digits=digits)

    @property
    def summary_table(self) -> pd.DataFrame:
        return self.df

    def to_dataframe(self) -> pd.DataFrame:
        return self.df

    def to_markdown(self) -> str:
        try:
            return self.df.to_markdown(index=False)
        except Exception:
            cols = [str(c) for c in self.df.columns]
            header = "| " + " | ".join(cols) + " |"
            sep = "| " + " | ".join(["---"] * len(cols)) + " |"
            rows = []
            for row in self.df.itertuples(index=False):
                rows.append("| " + " | ".join(str(val) if val is not None and not pd.isna(val) else "" for val in row) + " |")
            return "\n".join([header, sep] + rows)

    def to_mermaid(self) -> str:
        """Render a Mermaid flowchart diagram (flowchart TD)."""
        lines = ["flowchart TD"]
        for _, row in self.df.iterrows():
            idx = int(row["step_number"])
            name = str(row["step_name"]).replace('"', "'")
            retained = _cnt(row["subjects_retained"], self.min_cell)
            pct = _pct_txt(row.get("percent_retained", 100.0))
            dropped_raw = row.get("subjects_dropped", 0)
            dropped = 1 if _hidden(dropped_raw) else int(dropped_raw)

            lines.append(f'    S{idx}["{idx}. {name}<br/>(N = {retained}{", " + pct if pct else ""})"]')
            if idx > 1:
                prev = idx - 1
                lines.append(f"    S{prev} --> S{idx}")
                if dropped > 0:
                    lines.append(f'    E{idx}["Excluded: {_cnt(dropped_raw, self.min_cell)}"]')
                    lines.append(f"    S{prev} -.-> E{idx}")
        return "\n".join(lines)

    def to_latex(self, output_path: str | Path | None = None) -> str:
        """Render a LaTeX tabular representation."""
        try:
            latex_str = self.df.to_latex(index=False)
        except Exception:
            cols = [str(c) for c in self.df.columns]
            align = "l" * len(cols)
            header = " & ".join(cols) + " \\\\"
            rows = []
            for row in self.df.itertuples(index=False):
                rows.append(" & ".join(str(val) if val is not None and not pd.isna(val) else "" for val in row) + " \\\\")
            latex_str = "\\begin{tabular}{" + align + "}\n\\toprule\n" + header + "\n\\midrule\n" + "\n".join(rows) + "\n\\bottomrule\n\\end{tabular}\n"
        if output_path:
            Path(output_path).write_text(latex_str, encoding="utf-8")
        return latex_str

    def to_typst(self, output_path: str | Path | None = None) -> str:
        """Render a Typst flowchart representation for Quarto/Typst manuscripts."""
        lines = [
            "// CONSORT / STROBE Participant Attrition Flowchart",
            "#align(center)[",
            "  #block(width: 100%, stroke: none)[",
        ]
        for _, row in self.df.iterrows():
            idx = int(row["step_number"])
            name = str(row["step_name"]).replace('"', '\\"')
            retained = _cnt(row["subjects_retained"], self.min_cell)
            pct = _pct_txt(row.get("percent_retained", 100.0))
            dropped_raw = row.get("subjects_dropped", 0)
            dropped = 1 if _hidden(dropped_raw) else int(dropped_raw)

            if idx > 1:
                lines.append("    #v(6pt)")
                lines.append("    #text(12pt)[$arrow.b$]")
                lines.append("    #v(6pt)")

            box_content = f"[*Step {idx}: {name}*\\ \n    (N = {retained}{', ' + pct if pct else ''})]"
            lines.append(
                f'    #rect(width: 85%, inset: 8pt, radius: 4pt, stroke: 0.75pt + rgb("204060"), fill: rgb("f4f7fa"))'
                f"{box_content}"
            )
            if dropped > 0:
                reason = str(row.get("exclusion_reason", "Excluded criteria not met")).replace('"', '\\"')
                excl_content = f"[_Excluded (N = {_cnt(dropped_raw, self.min_cell)})_\\ \n    {reason}]"
                lines.append(
                    f'    #v(3pt)\n    #rect(width: 70%, inset: 6pt, radius: 3pt, stroke: (dash: "dashed", paint: rgb("b03030")), fill: rgb("fff5f5"))'
                    f"{excl_content}"
                )

        lines.extend([
            "  ]",
            "]",
        ])
        typst_str = "\n".join(lines) + "\n"
        if output_path:
            Path(output_path).write_text(typst_str, encoding="utf-8")
        return typst_str

    def to_tikz(self, output_path: str | Path | None = None) -> str:
        """Render a LaTeX TikZ flowchart environment for publication manuscripts."""
        lines = [
            "% CONSORT / STROBE Flowchart in TikZ",
            "\\begin{tikzpicture}[",
            "  node distance = 1.3cm and 1.8cm,",
            "  auto,",
            "  box/.style = {rectangle, draw=blue!70!black, fill=blue!5, rounded corners=3pt, text width=7cm, align=center, minimum height=1.1cm, inner sep=6pt, font=\\small},",
            "  exclude/.style = {rectangle, draw=red!70!black, fill=red!5, dashed, text width=5cm, align=center, minimum height=0.9cm, inner sep=5pt, font=\\footnotesize},",
            "  arrow/.style = {draw=black!75, -latex, thick}",
            "]",
        ]
        prev_node = None
        for _, row in self.df.iterrows():
            idx = int(row["step_number"])
            name = str(row["step_name"]).replace("_", "\\_").replace("&", "\\&").replace("%", "\\%")
            retained = _cnt(row["subjects_retained"], self.min_cell)
            pct = _pct_txt(row.get("percent_retained", 100.0))
            dropped_raw = row.get("subjects_dropped", 0)
            dropped = 1 if _hidden(dropped_raw) else int(dropped_raw)

            node_id = f"step{idx}"
            node_label = f"\\textbf{{{idx}. {name}}}\\\\(N = {retained}{', ' + pct.replace('%', chr(92) + '%') if pct else ''})"

            if idx == 1:
                lines.append(f"  \\node [box] ({node_id}) {{{node_label}}};")
            else:
                lines.append(f"  \\node [box, below of={prev_node}, node distance=1.8cm] ({node_id}) {{{node_label}}};")
                lines.append(f"  \\path [arrow] ({prev_node}) -- ({node_id});")

                if dropped > 0:
                    excl_id = f"excl{idx}"
                    reason = str(row.get("exclusion_reason", "Excluded criteria not met")).replace("_", "\\_").replace("&", "\\&").replace("%", "\\%")
                    excl_label = f"\\textit{{Excluded (N = {_cnt(dropped_raw, self.min_cell)})}}\\\\{reason}"
                    lines.append(f"  \\node [exclude, right of={prev_node}, node distance=6.5cm, yshift=-0.9cm] ({excl_id}) {{{excl_label}}};")
                    lines.append(f"  \\path [arrow, dashed, draw=red!70!black] ({prev_node}.south) |- ({excl_id}.west);")

            prev_node = node_id

        lines.append("\\end{tikzpicture}\n")
        tikz_str = "\n".join(lines)
        if output_path:
            Path(output_path).write_text(tikz_str, encoding="utf-8")
        return tikz_str


def generate_consort_attrition(
    con: duckdb.DuckDBPyConnection | None = None,
    cohort_data: Any = None,
    cohort_id: int = 1,
    steps: Sequence[tuple[str, str]] | None = None,
    *,
    initial_n: int | None = None,
    exclusions: Any = None,
    sites: Any = None,
    initial_label: str = "Source population",
    min_cell: int | None = None,
) -> ConsortAttrition:
    """Generate CONSORT attrition flowchart object with Mermaid, LaTeX, Typst, TikZ, CSV and PNG/SVG/PDF exporters.

    Four ways in, checked in this order:

    * ``steps`` (+ ``con``): list of (step_name, query) tuples evaluated via ``compute_attrition``.
    * ``initial_n`` + ``exclusions``: raw counts for one site - the source population and what each step removed
      (``[("Washout", 120), ("Age < 18", 40), ("Died in hospital", 31), ("Transferred out", 9)]``); see
      :func:`omop_etl.consort.consort_from_counts`.
    * ``sites``: ``{site_label: attrition table | ConsortAttrition | {"initial_n": ..., "exclusions": ...}}`` pooled by
      summing the counts per step (:func:`omop_etl.consort.pool_consort_tables`). Pooled output is suppressed
      with ``min_cell`` (default 11) because it leaves the site.
    * ``cohort_data``: a DataFrame carrying an ``attrition`` attribute, an attrition DataFrame or a Cohort object.

    ``min_cell`` suppresses counts from 1 to ``min_cell - 1`` (and anything they could be recovered from by subtraction);
    the exporters then print ``<min_cell``. It is ``None`` (exact counts) for single-site input unless you pass it.

    Returns:
        ConsortAttrition: Object with .to_mermaid(), .to_latex(), .to_markdown(), .to_csv() and .to_dataframe().
    """
    from omop_etl.consort import consort_from_counts, pool_consort_tables
    from omop_etl.disclosure import DEFAULT_MIN_CELL, suppress_attrition_table

    if steps is not None:
        if con is None:
            raise ValueError("Must provide active DuckDB connection `con` when `steps` is provided.")
        df = compute_attrition(con, cohort_id, steps)
        return ConsortAttrition(suppress_attrition_table(df, min_cell) if min_cell else df, min_cell)

    if initial_n is not None:
        if exclusions is None:
            raise ValueError("`exclusions` is required with `initial_n`")
        return ConsortAttrition(consort_from_counts(initial_n, exclusions, initial_label=initial_label, min_cell=min_cell), min_cell)

    if sites is not None:
        tables = {}
        for name, t in dict(sites).items():
            if isinstance(t, dict):
                t = consort_from_counts(t["initial_n"], t.get("exclusions", []), initial_label=t.get("initial_label", initial_label))
            elif hasattr(t, "to_dataframe"):
                t = t.to_dataframe()
            tables[str(name)] = t
        mc = DEFAULT_MIN_CELL if min_cell is None else min_cell
        return ConsortAttrition(pool_consort_tables(tables, min_cell=mc), mc)

    if isinstance(cohort_data, pd.DataFrame):
        if "attrition" in getattr(cohort_data, "attrs", {}):
            df = cohort_attrition(cohort_data)
        elif "step_name" in cohort_data.columns and "subjects_retained" in cohort_data.columns:
            df = cohort_data
        else:
            df = None
        if df is not None:
            return ConsortAttrition(suppress_attrition_table(df, min_cell) if min_cell else df, min_cell)

    if hasattr(cohort_data, "attrition"):
        att = getattr(cohort_data, "attrition")
        if isinstance(att, pd.DataFrame):
            return ConsortAttrition(suppress_attrition_table(att, min_cell) if min_cell else att, min_cell)

    raise ValueError(
        "Could not extract attrition data. Provide `steps` with `con`, `initial_n` with `exclusions`, `sites`, "
        "or a cohort DataFrame with an 'attrition' attribute."
    )


def export_consort_flowchart(attrition: Any, out_path: str | Path = "figure1.png", *, title: str | None = None,
                             dpi: int = 300, format: str | None = None,
                             terminal_split: dict[str, int] | None = None) -> Path:
    """Render a publication-ready CONSORT flowchart from an attrition table and write it to ``out_path``.

    ``attrition`` is a :class:`ConsortAttrition`, the DataFrame from ``compute_attrition`` or anything
    :func:`generate_consort_attrition` accepts. One box per step shows ``N`` (and the percentage retained); the
    subjects excluded at a step go in a box to its right. The counts come from the table itself, so the figure cannot
    drift from the SQL output. When the table has an ``exclusion_reason`` column the exclusion box carries that reason.
    ``terminal_split`` (label -> N, e.g. ``{"Readmitted": 31560, "No readmission": 238393}``) adds a final row of
    branching outcome boxes under the last step, each with its percentage of the split total. The format follows the file extension (png, svg, pdf) unless ``format`` is given.
    Needs matplotlib.
    """
    try:
        from matplotlib.figure import Figure
    except ImportError as e:  # pragma: no cover - matplotlib is optional
        raise ImportError("export_consort_flowchart needs matplotlib (pip install matplotlib).") from e
    if hasattr(attrition, "to_dataframe"):
        df = attrition.to_dataframe()
    elif isinstance(attrition, pd.DataFrame) and "step_name" in attrition.columns:
        df = attrition
    else:
        df = generate_consort_attrition(cohort_data=attrition).to_dataframe()
    if df.empty:
        raise ValueError("The attrition table has no steps.")
    df = df.reset_index(drop=True)
    mc = getattr(attrition, "min_cell", None) or (11 if "suppressed" in df.columns else None)
    retained = [v if _hidden(v) else int(v) for v in df["subjects_retained"]]
    dropped = ([v if _hidden(v) else max(int(v), 0) for v in df["subjects_dropped"]] if "subjects_dropped" in df.columns else
               [0] + [max(a - b, 0) for a, b in zip(retained, retained[1:])])
    pct = [float("nan") if _hidden(v) else float(v) for v in df["percent_retained"]] if "percent_retained" in df.columns else \
        [100.0 * n / retained[0] if retained[0] else 0.0 for n in retained]
    reasons = [str(v).strip() if isinstance(v, str) and v.strip() else "" for v in df["exclusion_reason"]]         if "exclusion_reason" in df.columns else [""] * len(df)
    n = len(df)
    extra = 1 if terminal_split else 0
    fig = Figure(figsize=(8.0, 1.6 * (n + extra) + 0.8))
    ax = fig.add_axes([0, 0, 1, 1])
    ax.set_xlim(0, 10)
    ax.set_ylim(-extra * 2, n * 2 + 1)
    ax.axis("off")
    box = dict(boxstyle="round,pad=0.4", fc="white", ec="black", lw=1.2)
    for i in range(n):
        y = (n - i) * 2 - 0.5
        label = f"{df['step_name'].iloc[i]}\nN = {_cnt(retained[i], mc)}" + ("" if _hidden(pct[i]) else f" ({pct[i]:.1f}%)")
        ax.text(3.6, y, label, ha="center", va="center", fontsize=10, bbox=box)
        if i > 0:
            ax.annotate("", xy=(3.6, y + 0.26), xytext=(3.6, y + 2 - 0.26),
                        arrowprops=dict(arrowstyle="-|>", lw=1.2, shrinkA=0, shrinkB=0))
            if _hidden(dropped[i]) or dropped[i] > 0:
                ym = y + 1
                ax.annotate("", xy=(7.65, ym), xytext=(3.6, ym), arrowprops=dict(arrowstyle="-|>", lw=1.0, shrinkA=0, shrinkB=0))
                ax.text(8.1, ym, (f"Excluded: {reasons[i]}\nn = {_cnt(dropped[i], mc)}" if reasons[i] else f"Excluded\nn = {_cnt(dropped[i], mc)}"), ha="center", va="center", fontsize=9,
                        bbox=dict(boxstyle="round,pad=0.4", fc="#f2f2f2", ec="black", lw=1.0))
    if terminal_split:
        total = sum(int(v) for v in terminal_split.values())
        k = len(terminal_split)
        y0, yb = 1.5, -1.0
        for j, (lab, cnt) in enumerate(terminal_split.items()):
            x = 3.6 + (j - (k - 1) / 2) * 3.4
            ax.annotate("", xy=(x, yb + 0.5), xytext=(3.6, y0 - 0.26),
                        arrowprops=dict(arrowstyle="-|>", lw=1.2, shrinkA=0, shrinkB=0))
            share = 100.0 * int(cnt) / total if total else 0.0
            ax.text(x, yb, f"{lab}\nN = {int(cnt):,} ({share:.1f}%)", ha="center", va="center", fontsize=10, bbox=box)
    if title:
        ax.text(5, n * 2 + 0.6, title, ha="center", va="center", fontsize=12, fontweight="bold")
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out, dpi=dpi, format=format or (out.suffix.lstrip(".").lower() or "png"))
    return out


def build_treatment_episodes(
    con: duckdb.DuckDBPyConnection,
    target_table: str = "drug_exposure",
    person_id_col: str = "person_id",
    concept_id_col: str = "drug_concept_id",
    start_date_col: str = "drug_exposure_start_date",
    end_date_col: str = "drug_exposure_end_date",
    max_gap_days: int = 30,
    output_table: str | None = None,
) -> pd.DataFrame:
    """Collapses discrete medication exposures into continuous treatment episodes (eras).

    Allows a configurable grace period (max_gap_days) between consecutive refills.

    Args:
        con: Active DuckDB connection.
        target_table: Source table (default 'drug_exposure').
        person_id_col: Person identifier column.
        concept_id_col: Concept identifier column (e.g. drug_concept_id).
        start_date_col: Exposure start date column.
        end_date_col: Exposure end date column.
        max_gap_days: Maximum permissible gap between exposure end and subsequent start (default 30).
        output_table: Optional name of temporary or permanent table to create with results.

    Returns:
        pd.DataFrame: Table with columns [person_id, concept_id, episode_number,
            episode_start_date, episode_end_date, duration_days, exposure_count].
    """
    sql = f"""
    WITH clean_exposures AS (
        SELECT 
            {person_id_col} AS person_id,
            {concept_id_col} AS concept_id,
            CAST({start_date_col} AS DATE) AS start_date,
            CAST(COALESCE({end_date_col}, {start_date_col}) AS DATE) AS end_date
        FROM {target_table}
        WHERE {concept_id_col} IS NOT NULL AND {concept_id_col} != 0
    ),
    ordered_exposures AS (
        SELECT 
            person_id,
            concept_id,
            start_date,
            end_date,
            MAX(end_date) OVER (
                PARTITION BY person_id, concept_id 
                ORDER BY start_date, end_date
                ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
            ) AS prev_max_end
        FROM clean_exposures
    ),
    episode_flags AS (
        SELECT 
            person_id,
            concept_id,
            start_date,
            end_date,
            CASE 
                WHEN prev_max_end IS NULL THEN 1
                WHEN date_diff('day', prev_max_end, start_date) > {int(max_gap_days)} THEN 1
                ELSE 0
            END AS is_new_episode
        FROM ordered_exposures
    ),
    episode_numbered AS (
        SELECT 
            person_id,
            concept_id,
            start_date,
            end_date,
            SUM(is_new_episode) OVER (
                PARTITION BY person_id, concept_id 
                ORDER BY start_date, end_date
            ) AS episode_id
        FROM episode_flags
    ),
    episodes AS (
        SELECT 
            person_id,
            concept_id,
            episode_id AS episode_number,
            MIN(start_date) AS episode_start_date,
            MAX(end_date) AS episode_end_date,
            CAST(date_diff('day', MIN(start_date), MAX(end_date)) + 1 AS INTEGER) AS duration_days,
            COUNT(*) AS exposure_count
        FROM episode_numbered
        GROUP BY person_id, concept_id, episode_id
    )
    SELECT * FROM episodes
    ORDER BY person_id, concept_id, episode_number;
    """

    if output_table:
        con.execute(f"CREATE OR REPLACE TABLE {check_ident(output_table, 'output_table')} AS {sql}")
        return con.execute(f"SELECT * FROM {output_table}").df()
    return con.execute(sql).df()


# ----------------------------------------------------------------------------------------
# Multi-Domain Provenance & Type Concept Disambiguation (RFC v0.6.7)
# ----------------------------------------------------------------------------------------
DEFAULT_INPATIENT_VISIT_TYPE_CONCEPT_IDS = (32035, 9201, 32827)
DEFAULT_OUTPATIENT_VISIT_TYPE_CONCEPT_IDS = (9202, 38000251)
DEFAULT_EMERGENCY_VISIT_TYPE_CONCEPT_IDS = (9203, 262)

VISIT_PROVENANCE_MAP = {
    "inpatient": DEFAULT_INPATIENT_VISIT_TYPE_CONCEPT_IDS,
    "acute": DEFAULT_INPATIENT_VISIT_TYPE_CONCEPT_IDS,
    "outpatient": DEFAULT_OUTPATIENT_VISIT_TYPE_CONCEPT_IDS,
    "ambulatory": DEFAULT_OUTPATIENT_VISIT_TYPE_CONCEPT_IDS,
    "emergency": DEFAULT_EMERGENCY_VISIT_TYPE_CONCEPT_IDS,
    "er": DEFAULT_EMERGENCY_VISIT_TYPE_CONCEPT_IDS,
}

DEFAULT_PRIMARY_CONDITION_TYPE_CONCEPT_IDS = (38000230, 32821)
DEFAULT_ADMITTING_CONDITION_TYPE_CONCEPT_IDS = (38000199,)
DEFAULT_PROBLEM_LIST_CONDITION_TYPE_CONCEPT_IDS = (32020,)

CONDITION_PROVENANCE_MAP = {
    "primary": DEFAULT_PRIMARY_CONDITION_TYPE_CONCEPT_IDS,
    "discharge": DEFAULT_PRIMARY_CONDITION_TYPE_CONCEPT_IDS,
    "admitting": DEFAULT_ADMITTING_CONDITION_TYPE_CONCEPT_IDS,
    "problem_list": DEFAULT_PROBLEM_LIST_CONDITION_TYPE_CONCEPT_IDS,
    "history": DEFAULT_PROBLEM_LIST_CONDITION_TYPE_CONCEPT_IDS,
}

DEFAULT_LAB_RESULT_MEASUREMENT_TYPE_CONCEPT_IDS = (44818702,)
DEFAULT_ORDER_MEASUREMENT_TYPE_CONCEPT_IDS = (32836,)
DEFAULT_POC_MEASUREMENT_TYPE_CONCEPT_IDS = (32828,)

MEASUREMENT_PROVENANCE_MAP = {
    "lab_result": DEFAULT_LAB_RESULT_MEASUREMENT_TYPE_CONCEPT_IDS,
    "result": DEFAULT_LAB_RESULT_MEASUREMENT_TYPE_CONCEPT_IDS,
    "order": DEFAULT_ORDER_MEASUREMENT_TYPE_CONCEPT_IDS,
    "point_of_care": DEFAULT_POC_MEASUREMENT_TYPE_CONCEPT_IDS,
    "poc": DEFAULT_POC_MEASUREMENT_TYPE_CONCEPT_IDS,
}


def filter_visits(
    con: duckdb.DuckDBPyConnection | Any,
    visit_table: str = "visit_occurrence",
    kind: str | Sequence[str] = ("inpatient", "emergency"),
    type_concept_ids: Sequence[int] | None = None,
    output_table: str | None = None,
) -> pd.DataFrame:
    """Filter visits by provenance / visit_type_concept_id (e.g. inpatient, emergency, outpatient)."""
    if type_concept_ids is not None:
        cids = list(type_concept_ids)
    else:
        kinds = [kind] if isinstance(kind, str) else list(kind)
        cids = []
        for k in kinds:
            k_clean = k.lower().strip()
            cids.extend(VISIT_PROVENANCE_MAP.get(k_clean, []))
        cids = list(set(cids))
    if not cids:
        raise ValueError(f"No valid visit type concept IDs resolved for kind={kind!r}")
    cid_str = ", ".join(str(int(c)) for c in cids)
    sql = f"SELECT * FROM {visit_table} WHERE visit_type_concept_id IN ({cid_str})"
    if output_table:
        con.execute(f"CREATE OR REPLACE TABLE {check_ident(output_table, 'output_table')} AS {sql}")
        return con.execute(f"SELECT * FROM {output_table}").df()
    return con.execute(sql).df()


def filter_conditions(
    con: duckdb.DuckDBPyConnection | Any,
    condition_table: str = "condition_occurrence",
    kind: str | Sequence[str] = ("primary", "discharge"),
    type_concept_ids: Sequence[int] | None = None,
    output_table: str | None = None,
) -> pd.DataFrame:
    """Filter conditions by diagnostic provenance / condition_type_concept_id."""
    if type_concept_ids is not None:
        cids = list(type_concept_ids)
    else:
        kinds = [kind] if isinstance(kind, str) else list(kind)
        cids = []
        for k in kinds:
            k_clean = k.lower().strip()
            cids.extend(CONDITION_PROVENANCE_MAP.get(k_clean, []))
        cids = list(set(cids))
    if not cids:
        raise ValueError(f"No valid condition type concept IDs resolved for kind={kind!r}")
    cid_str = ", ".join(str(int(c)) for c in cids)
    sql = f"SELECT * FROM {condition_table} WHERE condition_type_concept_id IN ({cid_str})"
    if output_table:
        con.execute(f"CREATE OR REPLACE TABLE {check_ident(output_table, 'output_table')} AS {sql}")
        return con.execute(f"SELECT * FROM {output_table}").df()
    return con.execute(sql).df()


def filter_measurements(
    con: duckdb.DuckDBPyConnection | Any,
    measurement_table: str = "measurement",
    kind: str | Sequence[str] = ("lab_result", "point_of_care"),
    type_concept_ids: Sequence[int] | None = None,
    output_table: str | None = None,
) -> pd.DataFrame:
    """Filter measurements by clinical provenance / measurement_type_concept_id."""
    if type_concept_ids is not None:
        cids = list(type_concept_ids)
    else:
        kinds = [kind] if isinstance(kind, str) else list(kind)
        cids = []
        for k in kinds:
            k_clean = k.lower().strip()
            cids.extend(MEASUREMENT_PROVENANCE_MAP.get(k_clean, []))
        cids = list(set(cids))
    if not cids:
        raise ValueError(f"No valid measurement type concept IDs resolved for kind={kind!r}")
    cid_str = ", ".join(str(int(c)) for c in cids)
    sql = f"SELECT * FROM {measurement_table} WHERE measurement_type_concept_id IN ({cid_str})"
    if output_table:
        con.execute(f"CREATE OR REPLACE TABLE {check_ident(output_table, 'output_table')} AS {sql}")
        return con.execute(f"SELECT * FROM {output_table}").df()
    return con.execute(sql).df()






def build_ederri_diabetes_cohort(
    con: duckdb.DuckDBPyConnection,
    *,
    target_table: str = "cohort",
    cohort_definition_id: int = 1,
    random_state: int = 42,
    persist_keys: str | os.PathLike | None = None,
    materialise: bool | str = "auto",
    schema: str | None = None,
    followup_days: int | None = None,
    require_verified_followup: bool = False,
    transfer_discharge_concept_ids: int | Sequence[int] = (8717,),
    still_in_hospital_status: str | Sequence[str] | None = ("SH",),
    diabetes_drug_rule: str = "names",
    diabetes_rxnorm_cuis: Sequence[str | int] | str | os.PathLike | None = None,
    diabetes_drug_records: str = "all",
    exclude_metformin_only_prediabetes_pcos: bool | str = False,
    metformin_only_keep_hba1c: bool = False,
) -> pd.DataFrame:
    """Builds the authoritative eDERRI diabetes inclusion cohort (FR-A6).

    ``diabetes_drug_rule`` / ``diabetes_rxnorm_cuis`` / ``diabetes_drug_records`` choose the medication arm and
    ``exclude_metformin_only_prediabetes_pcos`` drops metformin-only prediabetes / PCOS patients
    (``metformin_only_keep_hba1c`` keeps those with an HbA1c of 6.5 % or more); see :func:`define_study_cohort`.

    Stays discharged to another acute-care hospital (``transfer_discharge_concept_ids``, default 8717) are excluded;
    AMA discharges are kept. Pass ``()`` to keep transfers. Stays still in hospital at extraction (``still_in_hospital_status``,
    PCORnet "SH", 0.34.2) are excluded; pass ``None`` to keep them.

    Phenotype:
      Adult (>=18y) inpatient stays with length of stay >= 1 day, >=365 days wash-in,
      discharged alive, with diabetes evidence:
      - ICD-9: 249, 250
      - ICD-10: E08, E09, E10, E11, E13 (or standard descendant of concept 201820)
      - Antidiabetic medications (insulin, metformin, sulfonylureas, GLP-1, SGLT2)
      - HbA1c >= 6.5% prior to or on index date.
    """
    return define_study_cohort(
        con,
        visit_type=[9201, 262],        # inpatient + emergency-to-inpatient (PCORnet IP and EI)
        require_diabetes=True,
        min_age=18,
        min_los_days=1,
        washin_days=365,
        target_outcome="none",
        followup_days=followup_days,
        require_verified_followup=require_verified_followup,
        transfer_discharge_concept_ids=transfer_discharge_concept_ids,
        still_in_hospital_status=still_in_hospital_status,
        diabetes_drug_rule=diabetes_drug_rule,
        diabetes_rxnorm_cuis=diabetes_rxnorm_cuis,
        diabetes_drug_records=diabetes_drug_records,
        exclude_metformin_only_prediabetes_pcos=exclude_metformin_only_prediabetes_pcos,
        metformin_only_keep_hba1c=metformin_only_keep_hba1c,
        random_state=random_state,
        persist_keys=persist_keys,
        cohort_definition_id=cohort_definition_id,
        cohort_name="eDERRI Diabetes Inpatient Cohort",
        cohort_description="Authoritative eDERRI diabetes inclusion phenotype (adult inpatient, DM dx/rx/A1c)",
        table_name=target_table,
        materialise=materialise,
        schema=schema,
    )
