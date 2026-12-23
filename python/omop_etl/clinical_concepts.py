"""Labs and conditions the risk scores and small feature helpers look for, in one place.

Labs come from the bundled concept sets (``concept_sets/labs``, expanded from the LOINC vocabulary), looked up by code in the
connected vocabulary; conditions are a few named SNOMED ancestors plus everything below them in ``concept_ancestor``. No module
should type its own list of concept ids: ``tests/test_clinical_concepts.py`` checks the ids kept here, and those of the other
built-in lists, against their official names. Mirror of ``R/aab_clinical_concepts.R``.
"""

from __future__ import annotations

from omop_etl.comorbidity import _resolve_concept_ancestor
from omop_etl.concept_sets import concept_set_ids, load_concept_set, resolve_concept_set

__all__ = ["CONDITION_ANCESTORS", "lab_ids", "lab_predicate", "condition_predicate", "condition_predicate_ref"]

#: Condition -> {ancestor concept id: official name}. A patient has it when a record is one of these or a descendant.
CONDITION_ANCESTORS: dict[str, dict[int, str]] = {
    "heart_failure": {316139: "Heart failure"},
    "hypertension": {316866: "Hypertensive disorder"},
    # the vocabulary keeps the complications (what E11.2x-E11.6x map to) outside "Diabetes mellitus"
    "diabetes": {201820: "Diabetes mellitus", 442793: "Complication due to diabetes mellitus"},
    "stroke_tia": {443454: "Cerebral infarction", 372924: "Cerebral artery occlusion", 373503: "Transient cerebral ischemia",
                   434056: "Late effects of cerebrovascular disease"},
    "vascular_disease": {4329847: "Myocardial infarction", 321052: "Peripheral vascular disease"},
    "malignancy": {443392: "Malignant neoplastic disease"},
    "ckd": {46271022: "Chronic kidney disease"},
}
#: Below an ancestor, but not counted: diabetes coded in pregnancy (ICD-10 O24, ICD-9 648) is outside the study's ICD rule (249,
#: 250, E08-E13). It is excluded by hierarchy; a patient who also has another diabetes diagnosis still counts.
CONDITION_EXCLUDED: dict[str, dict[int, str]] = {
    "diabetes": {4024659: "Gestational diabetes mellitus", 444094: "Finding related to pregnancy",
                 4058243: "Diabetes mellitus during pregnancy, childbirth and the puerperium"},
}
#: Common members, always counted; with the ancestors they are the whole list when no ``concept_ancestor`` is reachable.
_WITHOUT_ANCESTOR: dict[str, dict[int, str]] = {
    "hypertension": {320128: "Essential hypertension"},
    "diabetes": {
        201826: "Type 2 diabetes mellitus", 201254: "Type 1 diabetes mellitus", 195771: "Secondary diabetes mellitus",
        443729: "Peripheral circulatory disorder due to type 2 diabetes mellitus",
        443730: "Disorder of nervous system due to diabetes mellitus", 443731: "Renal disorder due to type 2 diabetes mellitus",
        443732: "Disorder due to type 2 diabetes mellitus", 443733: "Disorder of eye due to type 2 diabetes mellitus",
        443734: "Ketoacidosis due to type 2 diabetes mellitus", 443735: "Coma due to diabetes mellitus",
        4016045: "Diabetic - good control",
    },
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
    return condition_predicate_ref(_resolve_concept_ancestor(con)[0], name, column)


def condition_predicate_ref(ref: str | None, name: str, column: str) -> str:
    """:func:`condition_predicate` for a ``concept_ancestor`` table already found; ``None`` leaves the listed ids only."""
    def ids(*tables):
        return ", ".join(str(i) for t in tables for i in t.get(name, ()))

    listed = f"{column} IN ({ids(CONDITION_ANCESTORS, _WITHOUT_ANCESTOR)})"
    if ref is None:
        return listed
    below = f"{column} IN (SELECT descendant_concept_id FROM {ref} WHERE ancestor_concept_id IN ({ids(CONDITION_ANCESTORS)}))"
    if name in CONDITION_EXCLUDED:
        below = (f"({below} AND {column} NOT IN ({ids(CONDITION_EXCLUDED)}) "
                 f"AND {column} NOT IN (SELECT descendant_concept_id FROM {ref} WHERE ancestor_concept_id IN ({ids(CONDITION_EXCLUDED)})))")
    return f"({listed} OR {below})"
