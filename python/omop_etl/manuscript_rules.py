"""The rules a study run used, as facts the manuscript's Methods text is filled from.

:func:`methods_rules` reads them from the code that applies them: the run's own cohort parameters, the defaults of
:func:`omop_etl.cohort.define_study_cohort` and :func:`omop_etl.benchmark_features.extract_benchmark_features` for what the run left
unset, and the constants behind the SQL (code lists, drug names, the HbA1c limit). ``run_study`` stores the result as
``methods_rules`` in ``<prefix>_run.json``, so a document rendered later describes the rules of the run, not of the package that
renders it. :func:`rules_of_record` does the same for a record written before that block existed (0.53.0), and knows which rules
changed since.

The prose is in the versioned template, never here. ``tests/test_manuscript_rules.py`` checks the sentences against the defaults, and
fails when ``define_study_cohort`` gains an argument that is neither described nor listed in :data:`NOT_DESCRIBED`.
"""
from __future__ import annotations

import inspect
import os
import re
from typing import Any, Mapping, Sequence

__all__ = ["methods_rules", "rules_of_record", "DESCRIBED", "NOT_DESCRIBED"]

#: Arguments of ``define_study_cohort`` that change who is in the study or the outcome, and that the Methods text states.
DESCRIBED = frozenset({
    "visit_type", "study_window", "min_admit_date", "max_admit_date", "min_age", "age_method", "min_los_days", "washin_days", "followup_days",
    "outcome_visit_type", "gap_days", "sampling_rule", "sample_stay_rule", "one_per_patient", "random_state", "random_seed",
    "require_verified_followup", "followup_evidence", "readmission_estimand", "transfer_discharge_concept_ids", "still_in_hospital_status",
    "require_diabetes", "diabetes_drug_rule", "diabetes_rxnorm_cuis", "diabetes_drug_records", "exclude_metformin_only_prediabetes_pcos",
    "metformin_only_keep_hba1c", "merge_episodes_days"})
#: The others: where the result is written, or a choice the readmission study does not offer (its text is about readmission after a
#: discharge alive).
NOT_DESCRIBED = frozenset({
    "con", "exclude_in_hospital_death", "target_outcome", "mortality_type", "death_discharge_concept_ids", "death_sources",
    "cohort_definition_id", "outcome_cohort_id", "cohort_name", "cohort_description", "materialise", "table_name", "schema", "attrition",
    "persist_keys"})

_VISIT_NAMES = {9201: "inpatient", 262: "emergency-to-inpatient", 9203: "emergency-department", 9202: "outpatient", 581385: "observation"}
_LAB_NAMES = {"bun": "BUN"}


def _defaults(fn: Any, names: Sequence[str]) -> dict[str, Any]:
    prm = inspect.signature(fn).parameters
    return {n: prm[n].default for n in names}


def _visits(value: Any, name: str) -> list[dict[str, Any]]:
    from omop_etl.cohort import _resolve_visit_types

    ids = _resolve_visit_types(value, name, allow_none=True) or ()
    return [{"id": i, "name": _VISIT_NAMES.get(i, "other")} for i in sorted(ids, key=lambda i: (i != 9201, i))]


def _texts(value: Any) -> list[str]:
    return [str(v).strip().upper() for v in ([value] if isinstance(value, str) else (value or ())) if str(v).strip()]


def _diabetes(p: Mapping[str, Any]) -> dict[str, Any] | None:
    if not p["require_diabetes"]:
        return None
    from omop_etl import cohort as c
    from omop_etl.clinical_concepts import CONDITION_ANCESTORS

    cats = c._DIABETES_SOURCE_CATEGORIES
    icd10 = [x for x in cats if x[0].isalpha()]
    codes = p["diabetes_rxnorm_cuis"]
    return {
        "icd9": [x for x in cats if not x[0].isalpha()],
        "icd10": [icd10[0], icd10[-1]],
        "diagnosis": "hierarchy",
        "ancestors": list(CONDITION_ANCESTORS["diabetes"].values()),
        "drug_rule": p["diabetes_drug_rule"],
        "drug_names": c._DIABETES_DRUG_NAMES_RE.strip("()").split("|"),
        # the number of codes only: a file name could say where the run was made
        "n_drug_codes": None if codes is None or isinstance(codes, (str, os.PathLike)) else len(set(map(str, codes))),
        "drug_records": p["diabetes_drug_records"],
        "pregnancy_days": c._PREGNANCY_DAYS,
        "hba1c_percent": c._HBA1C_DIABETES_PERCENT,
        "hba1c_units": True,
        "hba1c_unitless_max": c._HBA1C_UNITLESS_MAX_PERCENT,
    }


def _evidence(p: Mapping[str, Any]) -> list[str]:
    """Kinds of record that verify follow-up, as ``define_study_cohort`` resolves them for a readmission outcome."""
    from omop_etl.cohort import _FOLLOWUP_EVIDENCE, _READMISSION_CONVENTIONS

    given = p["followup_evidence"]
    kinds = set(_READMISSION_CONVENTIONS["evidence"] if given is None else [given] if isinstance(given, str) else given)
    if p["readmission_estimand"] == "population":
        kinds.add("death")
    return [k for k in _FOLLOWUP_EVIDENCE if k in kinds]


def methods_rules(cohort_params: Mapping[str, Any] | None = None, *, transfer_source_values: Sequence[str] = ("IP",),
                  feature_kwargs: Mapping[str, Any] | None = None, min_cell: int | None = 11) -> dict[str, Any]:
    """The rules of a run with these settings (``run_study``'s arguments; default: the study protocol), ready for JSON."""
    from omop_etl.benchmark_features import DEFAULT_UNIT_CONVERSIONS, EDERRI_MEDICATION_SPECS, extract_benchmark_features
    from omop_etl.cohort import _resolve_metformin_pcos, define_study_cohort
    from omop_etl.study_run import FEATURE_RULES_VERSION, PROTOCOL_COHORT_PARAMS

    p = _defaults(define_study_cohort, sorted(DESCRIBED))
    p.update({k: v for k, v in dict(PROTOCOL_COHORT_PARAMS if cohort_params is None else cohort_params).items() if k in DESCRIBED})
    f = _defaults(extract_benchmark_features, ("lookback_days", "bmi_lookback_days"))
    f.update({k: v for k, v in dict(feature_kwargs or {}).items() if k in f})
    transfer = p["transfer_discharge_concept_ids"]
    metformin = _resolve_metformin_pcos(p["exclude_metformin_only_prediabetes_pcos"])
    return {
        "version": FEATURE_RULES_VERSION,
        "index_visits": _visits(p["visit_type"], "visit_type"),
        "outcome_visits": _visits(p["outcome_visit_type"], "outcome_visit_type"),
        "min_age": p["min_age"],
        "age_completed_years": p["age_method"] == "completed_years",
        "min_los_days": 1 if p["min_los_days"] == "auto" else p["min_los_days"],
        "washin_days": p["washin_days"] or None,
        "followup_days": p["followup_days"],
        "gap_days": p["gap_days"],
        "verified_followup": bool(p["require_verified_followup"]),
        "followup_evidence": _evidence(p),
        "transfer_concepts": [int(x) for x in ([transfer] if isinstance(transfer, int) else (transfer or ()))],
        "transfer_statuses": _texts(transfer_source_values),
        "still_in_hospital": _texts(p["still_in_hospital_status"]),
        "metformin_only": metformin,
        "metformin_only_keep_hba1c": bool(p["metformin_only_keep_hba1c"]),
        "merge_episodes_days": p["merge_episodes_days"],
        "diabetes": _diabetes(p),
        "lookback_days": int(f["lookback_days"]),
        "bmi_lookback_days": int(f["bmi_lookback_days"]),
        "n_medication_classes": len(EDERRI_MEDICATION_SPECS),
        "converted_labs": [_LAB_NAMES.get(k, k) for k in DEFAULT_UNIT_CONVERSIONS],
        "min_missing": int(min_cell or 11),
    }


def rules_of_record(record: Mapping[str, Any]) -> dict[str, Any]:
    """The rules of the run that wrote ``record`` (``<prefix>_run.json``): its ``methods_rules`` block or, for a run before 0.53.0, its
    cohort parameters read with the rules of its package version. A record without a version is read with the current rules."""
    if record.get("methods_rules"):
        return dict(record["methods_rules"])
    out = methods_rules(record.get("cohort_params"), transfer_source_values=record.get("transfer_source_values", ("IP",)))
    ran = tuple(int(x) for x in re.findall(r"\d+", str((record.get("environment") or {}).get("omop-duck-db") or ""))[:3])
    if not ran:
        return out
    if ran < (0, 53, 0):
        out["version"] = None  # the record does not say which rules version saved the features
        if out["diabetes"]:
            # until 0.52.0 the diagnosis was the ICD categories or a list of concept ids typed in the code, with nothing below them
            out["diabetes"].update(diagnosis="list", ancestors=[])
    if ran < (0, 50, 0) and out["diabetes"]:
        out["diabetes"]["hba1c_units"] = False  # the recorded number was compared with the limit whatever its unit
    return out
