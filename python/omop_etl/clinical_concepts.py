"""Labs and conditions the risk scores and small feature helpers look for, in one place.

Labs come from the bundled concept sets (``concept_sets/labs``, expanded from the LOINC vocabulary), looked up by code in the
connected vocabulary; conditions are a few named SNOMED ancestors plus everything below them in ``concept_ancestor``. No module
should type its own list of concept ids: ``tests/test_clinical_concepts.py`` checks the ids kept here, and those of the other
built-in lists, against their official names. Mirror of ``R/aab_clinical_concepts.R``.
"""

from __future__ import annotations

from omop_etl.comorbidity import _resolve_concept_ancestor
from omop_etl.concept_sets import concept_set_ids, load_concept_set, resolve_concept_set

__all__ = ["CONDITION_ANCESTORS", "lab_ids", "lab_predicate", "condition_predicate"]

#: Condition -> {ancestor concept id: official name}. A patient has it when a record is one of these or a descendant.
CONDITION_ANCESTORS: dict[str, dict[int, str]] = {
    "heart_failure": {316139: "Heart failure"},
    "hypertension": {316866: "Hypertensive disorder"},
    "diabetes": {201820: "Diabetes mellitus"},
    "stroke_tia": {443454: "Cerebral infarction", 372924: "Cerebral artery occlusion", 373503: "Transient cerebral ischemia",
                   434056: "Late effects of cerebrovascular disease"},
    "vascular_disease": {4329847: "Myocardial infarction", 321052: "Peripheral vascular disease"},
    "malignancy": {443392: "Malignant neoplastic disease"},
    "ckd": {46271022: "Chronic kidney disease"},
}
#: Common descendants, used only when no ``concept_ancestor`` is reachable.
_WITHOUT_ANCESTOR: dict[str, dict[int, str]] = {
    "hypertension": {320128: "Essential hypertension"},
    "diabetes": {201826: "Type 2 diabetes mellitus"},
    "ckd": {193782: "End-stage renal disease"},
}
#: In the hemoglobin set but in mmol/L; the cut-offs here are in g/dL.
_OTHER_UNIT = {"hemoglobin": {40762351}}
_MEAN_BP = {"items": [{"concept": {"CONCEPT_CODE": "8478-0", "VOCABULARY_ID": "LOINC", "CONCEPT_ID": 3027598}},   # Mean blood pressure
                      {"concept": {"CONCEPT_CODE": "76536-2", "VOCABULARY_ID": "LOINC"}}]}                     # ... by Noninvasive
#: Source text -> (match, exclude), only for rows without a standard concept.
_TEXT = {
    "hemoglobin": ("hemoglobin|haemoglobin|hgb", "a1c|glyc|urine|fetal|free|plasma|mean|mch"),
    "sodium": ("sodium", "urine|excretion"),
    "platelets": ("platelet", "volume|antibod|function|aggreg"),
    "bilirubin_total": ("bilirubin", "direct|indirect|conjugated|urine|neonat"),
    "creatinine": ("creatinine", "urine|ratio|clearance"),
    "mean_bp": ("mean arterial|mean blood pressure|^map$", "pulmonary"),
}


def lab_ids(name: str, con=None) -> tuple[int, ...]:
    """Concept ids of one lab (``"sodium"``): looked up by LOINC code in ``con``'s vocabulary, else the ids stored in the set."""
    expr = _MEAN_BP if name == "mean_bp" else load_concept_set(f"labs/{name}")["expression"]
    ids = resolve_concept_set(con, expr, warn=False) if con is not None else []
    return tuple(i for i in (ids or concept_set_ids(expr)) if i not in _OTHER_UNIT.get(name, ()))


def lab_predicate(con, name: str, alias: str = "m") -> str:
    """SQL condition: this ``measurement`` row is that lab. The source text decides only when the row has no standard concept."""
    ids = ", ".join(map(str, lab_ids(name, con)))
    sql = f"{alias}.measurement_concept_id IN ({ids})"
    if name in _TEXT:
        match, exclude = _TEXT[name]
        src = f"lower({alias}.measurement_source_value)"
        sql += (f" OR (COALESCE({alias}.measurement_concept_id, 0) = 0 AND regexp_matches({src}, '{match}')"
                f" AND NOT regexp_matches({src}, '{exclude}'))")
    return f"({sql})"


def condition_predicate(con, name: str, column: str = "cond.condition_concept_id") -> str:
    """SQL condition: ``column`` is one of the condition's ancestors or below one in the vocabulary hierarchy."""
    top = ", ".join(map(str, CONDITION_ANCESTORS[name]))
    ref = _resolve_concept_ancestor(con)[0]
    if ref is None:
        return f"{column} IN ({', '.join(map(str, [*CONDITION_ANCESTORS[name], *_WITHOUT_ANCESTOR.get(name, ())]))})"
    return (f"({column} IN ({top}) OR {column} IN "
            f"(SELECT descendant_concept_id FROM {ref} WHERE ancestor_concept_id IN ({top})))")
