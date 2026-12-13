"""Source-to-target reconciliation and rerun checks for an OMOP build (validation checklist M3b, section 3).

:func:`etl_reconciliation_report` counts the rows of each source file and the rows of the CDM table they feed, and explains the
difference by the rows the ETL is documented to drop (no id, duplicate id, unknown patient, no usable date). A target whose
count is not explained is marked ``check``. It works for the package's PCORnet ETL (:data:`PCORNET_SOURCES`, the default) and,
with another ``sources`` map, for any build whose source rows carry an id.

:func:`table_hashes` and :func:`compare_table_hashes` show whether two builds hold the same rows (order ignored): build twice
from the same source, or rebuild into the same file, and compare. Only counts and hashes are returned, never row values.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import pandas as pd

from omop_etl._duckdb_compat import fetchone
from omop_etl.sqlsafe import check_ident

__all__ = ["PCORNET_SOURCES", "SourceSpec", "compare_table_hashes", "date_audit_from_manifest", "etl_reconciliation_report",
           "visit_type_reconciliation",
           "table_hashes"]


@dataclass(frozen=True)
class SourceSpec:
    """One source file: its id column, the CDM table it feeds, and whether one source row gives exactly one target row."""

    source: str
    id_col: str
    target: str
    one_to_one: bool = True
    patient_col: str | None = "PATID"


# The package PCORnet ETL (omop_etl.build_omop_cdm.etl_pcornet). VITAL gives several measurement / observation rows per source
# row, so a target it feeds is reported but not reconciled exactly.
PCORNET_SOURCES: tuple[SourceSpec, ...] = (
    SourceSpec("demographic", "PATID", "person", patient_col=None),
    SourceSpec("provider", "PROVIDERID", "provider", patient_col=None),
    SourceSpec("encounter", "ENCOUNTERID", "visit_occurrence"),
    SourceSpec("diagnosis", "DIAGNOSISID", "condition_occurrence"),
    SourceSpec("procedures", "PROCEDURESID", "procedure_occurrence"),
    SourceSpec("lab_result_cm", "LAB_RESULT_CM_ID", "measurement"),
    SourceSpec("vital", "VITALID", "measurement", one_to_one=False),
    SourceSpec("prescribing", "PRESCRIBINGID", "drug_exposure"),
    SourceSpec("med_admin", "MEDADMINID", "drug_exposure"),
    SourceSpec("dispensing", "DISPENSINGID", "drug_exposure"),
)


def _source_stats(con: Any, path: str, spec: SourceSpec, patients: str | None) -> dict[str, int]:
    from omop_etl.build_omop_cdm import _source_relation

    rel = _source_relation(path)
    cols = {r[0].upper() for r in con.execute(f"DESCRIBE SELECT * FROM {rel}").fetchall()}
    idc = check_ident(spec.id_col.upper(), "id column")
    if idc not in cols:
        raise ValueError(f"{spec.source}: id column {spec.id_col} not found in {path}")
    unknown = "0"
    if patients is not None and spec.patient_col and spec.patient_col.upper() in cols:
        pc = check_ident(spec.patient_col.upper(), "patient column")
        unknown = (f"COUNT(DISTINCT {idc}) FILTER (WHERE {idc} IS NOT NULL AND {pc} NOT IN "
                   f"(SELECT PATID FROM {patients} WHERE PATID IS NOT NULL))")
    row = fetchone(con.execute(f"SELECT COUNT(*), COUNT(*) FILTER (WHERE {idc} IS NULL), COUNT(DISTINCT {idc}), {unknown} FROM {rel}"))
    return {"source_rows": int(row[0]), "missing_id": int(row[1]), "distinct_ids": int(row[2]), "unknown_patient": int(row[3])}


def etl_reconciliation_report(
    source_dir: str,
    con: Any,
    *,
    sources: Sequence[SourceSpec] = PCORNET_SOURCES,
    date_audit: Iterable[Mapping[str, Any]] | None = None,
) -> pd.DataFrame:
    """Rows read from each source file against rows in the CDM table it feeds.

    One row per source file found, then one ``TOTAL`` row per target table with ``expected`` (distinct ids, less rows of
    patients missing from the patient file and rows dropped for having no date), ``target_rows``, ``orphan_rows`` (target
    rows whose ``person_id`` is not in ``person``) and ``unexplained`` (``target_rows - orphan_rows - expected``). ``status``
    is ``ok`` when every row is explained, ``orphans`` when the only extra rows belong to people missing from ``person`` (the package
    ETL drops those since 0.50.0; a database from another builder may still hold them), ``check`` when rows are unexplained, and ``not reconciled`` for a target fed by a
    source that expands rows (VITAL). ``date_audit`` is the list ``etl_pcornet(date_audit_callback=...)`` receives (or the
    run manifest's ``date_audit``); without it undated drops count as unexplained. Duplicate ids are counted once, as the ETL
    loads them. An unknown patient and a missing date on the same row are both subtracted, so ``check`` can be a false alarm
    when both happen; it is never a false ``ok``."""
    import duckdb

    from omop_etl.build_omop_cdm import _source_relation, find_source_file

    undated = {str(a.get("source", "")).lower(): int(a.get("dropped_undated", 0) or 0) for a in (date_audit or [])}
    src_con = duckdb.connect()
    demo = find_source_file(source_dir, "demographic")
    patients = None
    if demo is not None:
        src_con.execute(f"CREATE TEMP VIEW _recon_patients AS SELECT * FROM {_source_relation(demo)}")
        patients = "_recon_patients"
    rows = []
    for spec in sources:
        path = find_source_file(source_dir, spec.source)
        if path is None:
            continue
        st = _source_stats(src_con, path, spec, patients)
        rows.append({"source": spec.source.upper(), "target": spec.target, **st,
                     "dropped_undated": undated.get(spec.source.lower(), 0),
                     "one_to_one": spec.one_to_one})
    src_con.close()
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows)
    df["expected"] = df["distinct_ids"] - df["unknown_patient"] - df["dropped_undated"]
    totals = []
    for target, g in df.groupby("target", sort=False):
        t = check_ident(target, "target table")
        n = int(fetchone(con.execute(f"SELECT COUNT(*) FROM {t}"))[0])
        orphans = 0
        if t != "person" and "person_id" in {r[0] for r in con.execute(f"DESCRIBE {t}").fetchall()}:
            orphans = int(fetchone(con.execute(f"SELECT COUNT(*) FROM {t} x WHERE NOT EXISTS "
                                               f"(SELECT 1 FROM person p WHERE p.person_id = x.person_id)"))[0])
        exact = bool(g["one_to_one"].all())
        expected = int(g["expected"].sum())
        unexplained = n - orphans - expected
        totals.append({"source": "TOTAL", "target": target, "source_rows": int(g["source_rows"].sum()),
                       "missing_id": int(g["missing_id"].sum()), "distinct_ids": int(g["distinct_ids"].sum()),
                       "unknown_patient": int(g["unknown_patient"].sum()), "dropped_undated": int(g["dropped_undated"].sum()),
                       "one_to_one": exact, "expected": expected, "target_rows": n, "orphan_rows": orphans,
                       "unexplained": unexplained if exact else None,
                       "status": ("check" if unexplained else "orphans" if orphans else "ok") if exact else "not reconciled"})
    out = pd.concat([df, pd.DataFrame(totals)], ignore_index=True)
    return out[["source", "target", "source_rows", "missing_id", "distinct_ids", "unknown_patient", "dropped_undated",
                "expected", "target_rows", "orphan_rows", "unexplained", "status", "one_to_one"]]


def date_audit_from_manifest(path: str) -> list[dict[str, Any]]:
    """The date audit a ``run_manifest.json`` of the ETL CLI records (its ``date_audit:<SOURCE>`` steps)."""
    import json

    with open(path, encoding="utf-8") as fh:
        m = json.load(fh)
    return [{"source": str(r["step"]).split(":", 1)[1], "dropped_undated": int(r.get("dropped_undated", 0) or 0)}
            for r in m.get("attrition", []) if str(r.get("step", "")).startswith("date_audit:")]


def table_hashes(con: Any, tables: Sequence[str], *, exclude_columns: Mapping[str, Sequence[str]] | None = None) -> dict[str, tuple[int, int]]:
    """``{table: (rows, hash)}`` with an order-independent hash of every row (DuckDB ``hash``; compare within one DuckDB
    version). ``exclude_columns`` leaves columns out per table (for example a load timestamp)."""
    out = {}
    for t in tables:
        tt = check_ident(t, "table")
        excl = [check_ident(c, "column") for c in (exclude_columns or {}).get(t, ())]
        sel = "*" if not excl else f"* EXCLUDE ({', '.join(excl)})"
        row = fetchone(con.execute(f"SELECT COUNT(*), COALESCE(SUM(hash(_r)::HUGEINT), 0) FROM (SELECT {sel} FROM {tt}) _r"))
        out[t] = (int(row[0]), int(row[1]))
    return out


def compare_table_hashes(a: Mapping[str, tuple[int, int]], b: Mapping[str, tuple[int, int]]) -> pd.DataFrame:
    """Side-by-side counts and hashes of two :func:`table_hashes` results, with ``same`` per table."""
    rows = []
    for t in sorted(set(a) | set(b)):
        ra, rb = a.get(t), b.get(t)
        rows.append({"table": t, "rows_a": ra[0] if ra else None, "rows_b": rb[0] if rb else None,
                     "same": ra is not None and ra == rb})
    return pd.DataFrame(rows)


def visit_type_reconciliation(con: Any, *, min_cell: int | None = 11, **cohort_kwargs: Any) -> pd.DataFrame:
    """How a cohort changes when ``visit_type="inpatient"`` gains Emergency Room and Inpatient Visit (262) in 0.50.0.

    Builds :func:`omop_etl.cohort.define_study_cohort` twice with the same ``cohort_kwargs``: once with the pre-0.50.0
    meaning (``visit_type`` and ``outcome_visit_type`` = ``"inpatient_only"``, 9201) and once with the new one
    (``"inpatient"``, 9201 and 262). Returns one row per rule with the index stays, the patients, the stays with the
    outcome, and the index stays by visit concept, plus a ``difference`` row. Counts only; a count below ``min_cell``
    (default 11; ``None`` shows all) is shown as ``"<min_cell"``, and a difference computed from a hidden count is hidden too.
    The study protocol (``PROTOCOL_COHORT_PARAMS``) already names 9201 and 262, so it is not affected; this is for
    ``define_study_cohort(visit_type="inpatient")`` callers (the ``cohort define --type inpatient`` CLI, ``evaluate.py``).
    """
    from omop_etl.cohort import define_study_cohort

    kw = {k: v for k, v in cohort_kwargs.items() if k not in ("visit_type", "outcome_visit_type")}
    rows = []
    for rule in ("inpatient_only", "inpatient"):
        df = define_study_cohort(con, visit_type=rule, outcome_visit_type=rule, **kw)
        by = df["visit_concept_id"].value_counts().to_dict() if len(df) else {}
        rows.append({"rule": rule, "index_stays": len(df), "patients": int(df["subject_id"].nunique()) if len(df) else 0,
                     "stays_with_outcome": int(df["outcome_flag"].fillna(0).sum()) if "outcome_flag" in df else 0,
                     "index_9201": int(by.get(9201, 0)), "index_262": int(by.get(262, 0))})
    out = pd.DataFrame(rows)
    cols = [c for c in out.columns if c != "rule"]
    diff = {"rule": "difference", **{c: int(out[c].iloc[1] - out[c].iloc[0]) for c in cols}}
    out = pd.concat([out, pd.DataFrame([diff])], ignore_index=True)
    if min_cell:
        shown = out.astype(object)
        for c in cols:
            small = (out[c].iloc[:2] > 0) & (out[c].iloc[:2] < min_cell)
            for i in range(2):
                if small.iloc[i]:
                    shown.loc[i, c] = f"<{min_cell}"
            if small.any() or 0 < abs(out[c].iloc[2]) < min_cell:
                shown.loc[2, c] = f"<{min_cell}" if not small.any() else "hidden"
        out = shown
    return out
