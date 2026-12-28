"""Manuscript layout: reshape :mod:`omop_etl.study_report` results into the tables of a readmission-prediction manuscript (unreleased).

``build_study_tables`` returns generic tables. This module turns them (and the patient-level feature table) into the layout a
manuscript prints, one sheet per table, so a rerun with newer data fills the same sheets:

* :func:`manuscript_frame`        - feature table -> labelled categories (age band, race group, discharge status, BMI band ...).
* :func:`manuscript_table1`       - Table 1: counts / mean +- SD for the whole cohort, the readmitted and the not readmitted.
* :func:`manuscript_completeness` - Table S2: missing / unmeasured counts per feature.
* :func:`manuscript_consort`      - Table S3: stepwise attrition, all sites combined and per site.
* :func:`manuscript_regression`   - Table 6: multivariable logistic regression, adjusted OR (95% CI), standardised beta, p.
* :func:`manuscript_workbook`     - all of the above plus Tables 2-5, S1 and S4 in one workbook (sheet names ``Table 1 - Descriptive`` ...).
* :func:`compare_workbooks`       - cell-by-cell comparison of two such workbooks (a rerun against a previous deliverable).

Everything is aggregate. Counts under ``min_cell`` are shown as ``<min_cell``.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np
import pandas as pd

from omop_etl.study_report import _newton_logit, export_workbook

__all__ = ["upgrade_manuscript_workbook", "LABEL_FIXES_0361", "write_manuscript_sheets", "read_internal_sheets", "internal_sheet_name", "printed_sheet_names", "printed_sheet", "feature_label", "FEATURE_LABELS", "manuscript_frame", "bmi_age_readmission", "round_metric_text", "excel_text", "TABLE1_DECIMALS", "METRIC_DECIMALS", "manuscript_table1", "manuscript_completeness", "manuscript_consort", "manuscript_regression",
           "manuscript_workbook", "compare_workbooks", "workbook_similarity", "workbook_deltas", "delta_summary", "SIMILARITY_TOLERANCES", "MANUSCRIPT_LABS", "MANUSCRIPT_ELIXHAUSER", "ManuscriptValidationError", "validate_manuscript_sheets"]

EN = "–"
_WORDS = {2: "two", 3: "three", 4: "four", 5: "five", 6: "six", 7: "seven", 8: "eight", 9: "nine", 10: "ten"}
PM = "±"
#: (feature-table column names tried in order, label)
MANUSCRIPT_LABS = [(("lab_albumin",), "Albumin"), (("lab_alt",), "ALT"), (("lab_anion_gap",), "Anion Gap"), (("lab_ast",), "AST"),
                   (("lab_bicarbonate",), "Bicarbonate (CO2)"), (("lab_bun",), "BUN"), (("lab_creatinine",), "Creatinine"),
                   (("lab_egfr",), "eGFR (2021)"), (("lab_glucose",), "Glucose"), (("lab_hba1c",), "HbA1c"), (("lab_hematocrit",), "Hematocrit"),
                   (("lab_lactate",), "Lactate"), (("lab_ldl",), "LDL"), (("lab_wbc",), "Leukocytes (WBC)"), (("lab_pco2",), "pCO2"),
                   (("lab_po2",), "pO2"), (("lab_sodium",), "Sodium"), (("lab_troponin_i",), "Troponin I")]
#: A lab whose column is absent (for example the four 0.29.0 labs under the ``legacy_2026_11_11`` concept sets) gets no row.


def _manuscript_labs(m: pd.DataFrame) -> list[tuple[tuple[str, ...], str]]:
    """:data:`MANUSCRIPT_LABS`, with a Hemoglobin row in Hematocrit's place when the model has hemoglobin but no hematocrit (0.35.0:
    hemoglobin estimated as hematocrit / 3 at every site keeps the hemoglobin column; run C19 left it out of Tables 1 and 4)."""
    if "lab_hematocrit" in m.columns or "lab_hemoglobin" not in m.columns:
        return list(MANUSCRIPT_LABS)
    return [((("lab_hemoglobin",), "Hemoglobin") if lab == "Hematocrit" else (names, lab)) for names, lab in MANUSCRIPT_LABS]
_MEDS = [("med_insulins", "Medication: Insulins"), ("med_biguanides", "Medication: Biguanides (Metformin)"),
         ("med_sulfonylureas", "Medication: Sulfonylureas"), ("med_lipid_modifying", "Medication: Lipid Modifying Agents (ATC C10)"),
         ("med_antihypertensives", "Medication: Other Antihypertensives (ATC C02)"), ("med_raas", "Medication: RAAS Inhibitors (ACEi/ARB)"),
         ("med_beta_blockers", "Medication: Beta Blockers"), ("med_systemic_corticosteroids", "Medication: Systemic Corticosteroids")]
#: (names tried in order, label): Elixhauser flags in the manuscript's order
MANUSCRIPT_ELIXHAUSER = [(("elix_mets", "elix_metastatic_cancer"), "Metastatic Cancer"), (("elix_chf",), "Congestive Heart Failure"),
                         (("elix_fluid_electrolyte",), "Fluid & Electrolyte Disorders"), (("elix_solid_tumor",), "Solid Tumor (Non-Metastatic)"),
                         (("elix_weight_loss",), "Weight Loss / Malnutrition"), (("elix_arrhythmia", "elix_cardiac_arrhythmias"), "Cardiac Arrhythmia"),
                         (("elix_pvd", "elix_peripheral_vascular"), "Peripheral Vascular Disorder"), (("elix_lymphoma",), "Lymphoma"),
                         (("elix_liver_disease",), "Liver Disease"), (("elix_renal_failure",), "Renal Failure / CKD"), (("elix_psychoses",), "Psychoses"),
                         (("elix_pulm_circ", "elix_pulmonary_circulation"), "Pulmonary Circulation Disorder"),
                         (("elix_copd",), "Chronic Pulmonary Disease (COPD)"), (("elix_dm_uncomp", "elix_diabetes_uncomplicated"), "Diabetes (Uncomplicated)"),
                         (("elix_dm_comp", "elix_diabetes_complicated"), "Diabetes (Complicated)"), (("elix_paralysis",), "Paralysis"),
                         (("elix_depression",), "Depression"), (("elix_valvular", "elix_valvular_disease"), "Valvular Heart Disease"),
                         (("elix_pud", "elix_peptic_ulcer"), "Peptic Ulcer Disease"), (("elix_coagulopathy",), "Coagulopathy"),
                         (("elix_htn_uncomp", "elix_htn_uncomplicated"), "Hypertension (Uncomplicated)"), (("elix_alcohol_abuse",), "Alcohol Abuse"),
                         (("elix_htn_comp", "elix_htn_complicated"), "Hypertension (Complicated)"), (("elix_hypothyroid", "elix_hypothyroidism"), "Hypothyroidism"),
                         (("elix_drug_abuse",), "Drug Abuse"), (("elix_blood_loss_anemia",), "Blood Loss Anemia"), (("elix_deficiency_anemia",), "Deficiency Anemia"),
                         (("elix_neuro_other", "elix_other_neuro"), "Other Neurological Disorders"), (("elix_hiv", "elix_aids_hiv"), "AIDS / HIV"),
                         (("elix_rheumatic", "elix_rheumatoid_arthritis"), "Rheumatoid Arthritis / Collagen Vascular"), (("elix_obesity",), "Obesity")]
_SDI = ["SDI Quintile 1 (Least Deprived)", "SDI Quintile 2", "SDI Quintile 3", "SDI Quintile 4", "SDI Quintile 5 (Most Deprived)"]
_RUCA = ["RUCA: Metropolitan (1.0)", "RUCA: Micropolitan (2.0)", "RUCA: Small Town / Rural (3+)", "RUCA: Missing / Unknown"]
#: "Other" (hospice, assisted living, PCORnet OT ...) is its own level since 0.33.0; "Missing / Unknown" is only a stay with no
#: discharge status (PCORnet NI / UN / blank), or a feature table that has no ``disp_other`` column.
_DISC = ["Home", "Home Health", "SNF / Rehab", "Against Medical Advice", "Other", "Missing / Unknown"]
_BMI = [f"BMI: Underweight (<18.5 kg/m²)", f"BMI: Normal (18.5{EN}24.9 kg/m²)", f"BMI: Overweight (25.0{EN}29.9 kg/m²)",
        "BMI: Obese (30.0+ kg/m²)", "BMI: Missing / Unknown"]
_AGE = [f"Age: 18{EN}44 years", f"Age: 45{EN}64 years", f"Age: 65{EN}74 years", "Age: 75+ years"]
_RACE = ["Race: White", "Race: Black / African American", "Race: Other / Unknown"]
_TOB = ["Tobacco: Never user", "Tobacco: Former user", "Tobacco: Current user"]
#: 0.34.1: a stay with no smoking status and no tobacco code; printed only when the feature table has such stays
TOB_MISSING = "Tobacco: Missing / Unknown"


def _tob_levels(m) -> list[str]:
    s = m.get("m_tobacco") if hasattr(m, "get") else None
    return _TOB + ([TOB_MISSING] if s is not None and (s == TOB_MISSING).any() else [])

#: Model feature columns -> the clinical label printed in Figure 2 (SHAP) and the text; the labels of Tables 1 and 4 where they exist.
FEATURE_LABELS = {
    "age_at_index": "Age at Index Admission (years)", "female": "Sex: Female", "male": "Sex: Male",
    "race_concept_id": "Race (OMOP concept)", "ethnicity_concept_id": "Ethnicity (OMOP concept)", "hispanic": "Ethnicity: Hispanic",
    # 0.37.0: the models' race and visit-type indicators (encode_concept_ids), never the raw concept ids
    "race_black": "Race: Black / African American", "race_other": "Race: Other / Unknown",
    "index_ed_admission": "Index Stay Admitted Through the ED",
    "index_los_days": "Index Admission Length of Stay (days)", "los_days": "Index Admission Length of Stay (days)",
    "prior_ip_os_ed_count": "Prior Inpatient / Obs / ED Count", "prior_encounters_all_count": "Prior Encounters (All Types)",
    "prior_ip_count": "Prior Inpatient Stays (12 Months)", "prior_ed_count": "Prior ED Visits (12 Months)", "n_prior_ed": "Prior ED Visits (12 Months)",
    "prior_ip_los_days": "Prior Inpatient Length of Stay (days)", "n_secondary_dx_ccs": "Number of Secondary Diagnosis CCS Categories", "n_secondary_dx": "Secondary Diagnosis Count (Index Stay)",
    "principal_dx_missing": "No Principal Diagnosis Recorded (Index Stay)", "sex_unknown": "Sex: Unknown",
    "prior_outpatient_count": "Prior Outpatient Visits (12 Months)",
    "days_since_prior_encounter": "Days Since Prior Encounter", "days_since_prior_ip_ed": "Days Since Prior Inpatient / Obs / ED Encounter",
    "readmission_count_twelve_months": "Prior Readmissions in Past 12 Months",
    "ip_velocity": "Inpatient Visit Velocity", "ed_velocity": "ED Visit Velocity", "utilization_density": "Utilization Density",
    "vital_heart_rate": "Heart Rate", "vital_respiratory_rate": "Respiratory Rate", "vital_body_temperature": "Body Temperature",
    "vital_oxygen_saturation": "Oxygen Saturation", "lab_alkaline_phosphatase": "Alkaline Phosphatase",
    "vital_bmi": "BMI (kg/m²)", "vital_systolic_bp": "Systolic Blood Pressure (mmHg)", "vital_diastolic_bp": "Diastolic Blood Pressure (mmHg)",
    "systolic_bp": "Systolic Blood Pressure (mmHg)", "diastolic_bp": "Diastolic Blood Pressure (mmHg)",
    "elix_van_walraven_score": "Elixhauser Score (van Walraven)", "elix_total_conditions": "Elixhauser Comorbidity Count",
    "elix_pre_index_conditions_count": "Conditions Recorded Before Admission",
    "disp_home": "Discharge Status: Home", "disp_home_health": "Discharge Status: Home Health", "disp_snf": "Discharge Status: SNF / Rehab",
    "disp_ama": "Discharge Status: Against Medical Advice", "disp_other": "Discharge Status: Other", "disp_missing": "Discharge Status: Missing / Unknown",
}
#: laboratories that have a model column but no row in Tables 1 and 4
_EXTRA_LABS = {"lab_hemoglobin": "Hemoglobin", "lab_potassium": "Potassium", "lab_chloride": "Chloride", "lab_platelets": "Platelets",
               "lab_bilirubin_total": "Total Bilirubin", "lab_alk_phos": "Alkaline Phosphatase", "lab_calcium": "Calcium"}
#: one-hot prefixes (``<feature>_<level>``) whose levels carry no feature name of their own
_LEVEL_PREFIX = {"tobacco": "Tobacco", "sdi_quintile": "SDI", "ruca_category": "RUCA", "bmi_category": "BMI", "age_group": "Age",
                 "race": "Race", "sex": "Sex", "discharge_status": "Discharge Status"}
_ACRONYMS = {"ip": "IP", "ed": "ED", "os": "Obs", "bmi": "BMI", "bp": "BP", "ccs": "CCS", "sdi": "SDI", "ruca": "RUCA", "los": "LOS",
             "ama": "AMA", "snf": "SNF", "hba1c": "HbA1c", "egfr": "eGFR", "bun": "BUN", "ldl": "LDL", "wbc": "WBC", "alt": "ALT", "ast": "AST"}


def feature_label(col: Any) -> str:
    """The clinical label of a model feature column (``"lab_bun_last"`` -> ``"BUN (last value)"``, ``"elix_mets"`` -> ``"Metastatic
    Cancer"``, ``"tobacco_Never user"`` -> ``"Tobacco: Never user"``), as Tables 1 and 4 name it; a column the package does not know is
    turned into words, so no column name with underscores reaches the figure or the text."""
    c = str(col)
    if c in FEATURE_LABELS:
        return FEATURE_LABELS[c]
    labs = {n: lab for names, lab in MANUSCRIPT_LABS for n in names} | _EXTRA_LABS
    for suffix, words in (("_last", " (last value)"), ("_first", " (first value)"), ("_min", " (minimum)"), ("_max", " (maximum)")):
        if c.endswith(suffix) and (c[: -len(suffix)] in labs or c[: -len(suffix)] in FEATURE_LABELS):
            return feature_label(c[: -len(suffix)]) + words
    if c in labs:
        return labs[c]
    elix = {n: lab for names, lab in MANUSCRIPT_ELIXHAUSER for n in names}
    if c in elix:
        return elix[c]
    meds = dict(_MEDS)
    if c in meds:
        return meds[c]
    for pre, name in sorted(_LEVEL_PREFIX.items(), key=lambda kv: -len(kv[0])):
        if c.startswith(pre + "_") and len(c) > len(pre) + 1:
            level = c[len(pre) + 1:]
            return level if ":" in level or level.startswith(name) else f"{name}: {level}"
    if c.startswith("lab_"):
        return _words(c[4:])
    if c.startswith("med_"):
        return "Medication: " + _words(c[4:])
    if c.startswith("elix_"):
        return _words(c[5:])
    return _words(c)


def _words(c: str) -> str:
    parts = [p for p in re.split(r"[_\s]+", c) if p]
    return " ".join(_ACRONYMS.get(p.lower(), p if any(ch.isupper() for ch in p) else p.capitalize()) for p in parts) or c


def _col(df: pd.DataFrame, *names: str) -> pd.Series | None:
    for n in names:
        if n in df:
            return df[n]
    return None


def _need(df: pd.DataFrame, *names: str) -> pd.Series:
    s = _col(df, *names)
    if s is None:
        raise ValueError(f"none of the columns {names} found in the feature table.")
    return s


# ------------------------------------------------------------------ labelled categories
def manuscript_frame(df: pd.DataFrame) -> pd.DataFrame:
    """Adds the labelled categories the manuscript tables use: ``m_age``, ``m_sex`` ("Female" / "Male"), ``m_race``, ``m_hispanic``,
    ``m_disch`` (discharge status), ``m_bmi`` (BMI band), ``m_sdi``, ``m_ruca``, ``m_tobacco``. Works from this package's feature columns
    (``age_at_index``, ``female``, ``race_concept_id``, ``disp_*``, ``vital_bmi`` ...) or from a table that already has text
    categories (``age_category``, ``sex``, ``race``, ``discharge_status`` ...)."""
    o = df.copy()
    age = _col(o, "age_at_index", "age")
    if age is not None:
        o["m_age"] = pd.cut(age, [-np.inf, 44, 64, 74, np.inf], labels=_AGE).astype(object)
    elif "age_category" in o:
        o["m_age"] = o["age_category"].map({"18-44": _AGE[0], "45-64": _AGE[1], "65-74": _AGE[2], "75+": _AGE[3]})
    if "female" in o:
        o["m_sex"] = np.where(o["female"].astype(float) == 1, "Female", "Male")
        if "sex_unknown" in o:  # extract_benchmark_features(unknown_sex="indicator"): unknown is its own category, never Male
            o["m_sex"] = np.where(pd.to_numeric(o["sex_unknown"], errors="coerce").fillna(0) == 1, "Unknown", o["m_sex"])
    elif "sex" in o:
        o["m_sex"] = np.where(o["sex"].astype(str).str.upper().str[0] == "F", "Female", "Male")
    if "race_concept_id" in o:
        o["m_race"] = o["race_concept_id"].map(lambda c: _RACE[0] if c == 8527 else _RACE[1] if c == 8516 else _RACE[2])
    elif "race" in o:
        o["m_race"] = o["race"].map(lambda r: _RACE[0] if r == "White" else _RACE[1] if str(r).startswith("Black") else _RACE[2])
    if "ethnicity_concept_id" in o:
        o["m_hispanic"] = o["ethnicity_concept_id"] == 38003563
    elif "ethnicity" in o:
        o["m_hispanic"] = o["ethnicity"] == "Hispanic"
    disp = [c for c in ("disp_home", "disp_home_health", "disp_snf", "disp_ama", "disp_other") if c in o]
    if disp:
        names = dict(zip(("disp_home", "disp_home_health", "disp_snf", "disp_ama", "disp_other"), _DISC))
        d = pd.Series(_DISC[-1], index=o.index, dtype=object)
        for c in reversed(disp):
            d[o[c].astype(float) == 1] = names[c]
        o["m_disch"] = d
    elif "discharge_status" in o:
        o["m_disch"] = o["discharge_status"].map({"Home": _DISC[0], "Home Health": _DISC[1], "SNF / Rehab": _DISC[2],
                                                  "Against Medical Advice": _DISC[3], "Other": _DISC[4]}).fillna(_DISC[-1])
    bmi = _col(o, "vital_bmi", "bmi")
    if bmi is not None:
        o["m_bmi"] = pd.cut(bmi, [-np.inf, 18.5, 25, 30, np.inf], labels=_BMI[:4], right=False).astype(object)
        o.loc[bmi.isna(), "m_bmi"] = _BMI[4]
    if "sdi_quintile" in o:
        o["m_sdi"] = o["sdi_quintile"].astype(object).where(o["sdi_quintile"].isin(_SDI), "SDI: Missing / Unknown")
    if "ruca_category" in o:
        o["m_ruca"] = o["ruca_category"].astype(object).where(o["ruca_category"].isin(_RUCA[:3]), _RUCA[3])
    if "tobacco" in o:
        o["m_tobacco"] = "Tobacco: " + o["tobacco"].astype(str)
    return o


def _grp(df: pd.DataFrame, label_col: str):
    y = df[label_col].astype(int).to_numpy()
    return [("Whole cohort", np.ones(len(df), bool)), ("Subset with readmission", y == 1), ("Subset without readmission", y == 0)]


#: decimal places of the percentages and mean +- SD of Table 1, and of the model metrics of Tables 2 and 5 (printed Tables 2 and 3)
#: and of the text that quotes them (Dr. Rubin, 2026-11-23; the Nov 11 deliverable printed 2 and 3)
TABLE1_DECIMALS = 1
METRIC_DECIMALS = 2
#: sheets whose metric columns Excel shows with METRIC_DECIMALS places (0.35.1: C20's Table 5 showed 0.6 where the PDF printed 0.60,
#: and Table 6's standardized betas 0 / -0.1)
METRIC_SHEETS = ("Table 2 - Model Performance", "Table 4 - Stay Type Decomp", "Table 5 - Cross-Site LOSO", "Table 6 - Multivariable LR")


def _n_pct(mask: np.ndarray, base: np.ndarray, min_cell: int | None) -> str:
    n, d = int((mask & base).sum()), int(base.sum())
    shown = f"<{min_cell}" if (min_cell and 0 < n < min_cell) else f"{n}"
    return f"{shown} ({100 * n / d:.{TABLE1_DECIMALS}f}%)" if d else ""


def _ms(v: pd.Series) -> str:
    v = pd.to_numeric(v, errors="coerce").dropna()
    return f"{v.mean():.{TABLE1_DECIMALS}f} {PM} {v.std():.{TABLE1_DECIMALS}f}" if len(v) > 1 else ""


def excel_text(v: Any, digits: int = METRIC_DECIMALS) -> str:
    """``v`` with ``digits`` places as Excel shows it: half away from zero on the number as written (0.695 shows 0.70). Python's
    ``f"{0.695:.2f}"`` rounds the binary double just below 0.695 and prints 0.69, so a printed table formatted that way can differ
    from the workbook by 0.01 (C20r Table S1)."""
    from decimal import ROUND_HALF_UP, Decimal

    q = Decimal(repr(float(v))).quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP)
    return f"{q + 0:.{digits}f}" if q else f"{0:.{digits}f}"  # no "-0.00"


def round_metric_text(v: Any, digits: int = METRIC_DECIMALS) -> Any:
    """Every decimal number in a metric cell ("0.7312 (0.7254–0.7371)", 0.6381) to ``digits`` places, half away from zero on the
    number as written (:func:`excel_text`), as Table S4 and Excel round; whole numbers and text are left alone. (Before 0.36.1 the
    text was rounded through the binary double: C22 printed the Random Forest F1 0.305 as 0.30 in Table 2 and 0.31 in Table S4.)"""
    if isinstance(v, (float, np.floating)) and not pd.isna(v):
        return float(excel_text(v, digits))
    if isinstance(v, str):
        return re.sub(r"(?<![\d.])\d+\.\d+(?![\d.])", lambda m: _half_up(m.group(), digits), v)
    return v


def _half_up(text: str, digits: int) -> str:
    from decimal import ROUND_HALF_UP, Decimal

    return f"{Decimal(text).quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP):.{digits}f}"


# ------------------------------------------------------------------ Table 1
def manuscript_table1(df: pd.DataFrame, *, label_col: str = "readmitted_30d", min_cell: int | None = 11,
                      frame: pd.DataFrame | None = None) -> pd.DataFrame:
    """Table 1 in the manuscript layout. ``Feature`` rows with ``n (%)`` for categories and ``mean +- SD`` for continuous measures
    (labs and blood pressure among the stays that have a value)."""
    m = frame if frame is not None else manuscript_frame(df)
    groups = _grp(m, label_col)
    rows: list[tuple[str, Any]] = [("# Unique Patients", lambda mk: f"{int(mk.sum())} Unique Patients")]

    def cont(label: str, s: pd.Series | None):
        if s is not None:
            rows.append((label, lambda mk, s=s: _ms(s[mk])))

    def cat(label: str, s: pd.Series | None, level: Any):
        if s is not None:
            rows.append((label, lambda mk, s=s, level=level: _n_pct((s == level).to_numpy(), mk, min_cell)))

    ip = _col(m, "prior_ip_os_ed_count")
    allp = _col(m, "prior_encounters_all_count")
    cont("Prior Inpatient / Observation / ED Encounter Count", ip)
    if _col(m, "prior_outpatient_count") is not None:  # 0.34.0: outpatient and telehealth visits only
        cont("Prior Outpatient Visit Count", _col(m, "prior_outpatient_count"))
    elif ip is not None and allp is not None:
        cont("Prior Outpatient / Other Encounter Count", allp - ip)
    if _col(m, "n_secondary_dx") is not None:  # 0.34.0: distinct diagnosis codes of the index stay, principal left out
        cont("Secondary Diagnosis Count (Index Stay)", _col(m, "n_secondary_dx"))
    else:
        cont("Secondary Diagnosis Count (CCS Categories)", _col(m, "n_secondary_dx_ccs"))
    if _col(m, "principal_dx_missing") is not None:  # 2026-12-14: PCORnet PDX NI / UN / OT / blank on every row of the stay
        cat("No Principal Diagnosis Recorded", _col(m, "principal_dx_missing"), 1)
    cont("Index Admission Length of Stay (Days)", _col(m, "index_los_days", "los_days"))
    cont("Days Since Prior Encounter", _col(m, "days_since_prior_encounter"))
    cont("Days Since Prior Inpatient / Observation / ED Encounter", _col(m, "days_since_prior_ip_ed"))
    cont("Prior 12-Month Readmission Count", _col(m, "readmission_count_twelve_months"))
    for lv in _AGE:
        cat(lv, m.get("m_age"), lv)
    cat("Sex: Female", m.get("m_sex"), "Female")
    if "m_sex" in m and (m["m_sex"] == "Unknown").any():  # only with unknown_sex="indicator" and at least one such person
        cat("Sex: Unknown", m.get("m_sex"), "Unknown")
    cat("Ethnicity: Hispanic", m.get("m_hispanic"), True)
    for lv in _RACE:
        cat(lv, m.get("m_race"), lv)
    for lv in _SDI:
        cat(lv, m.get("m_sdi"), lv)
    cat("SDI Quintile: Missing / Unknown", m.get("m_sdi"), "SDI: Missing / Unknown")  # 0.35.1: Section 3.1 says each category ends with it (C20)
    for lv in _RUCA:
        cat(lv, m.get("m_ruca"), lv)
    for lv in _DISC:
        cat("Discharge Status: " + lv, m.get("m_disch"), lv)
    for lv in _tob_levels(m):
        cat(lv, m.get("m_tobacco"), lv)
    for lv in _BMI:
        cat(lv, m.get("m_bmi"), lv)
    cont("Systolic Blood Pressure (mmHg)", _col(m, "vital_systolic_bp", "systolic_bp"))
    cont("Diastolic Blood Pressure (mmHg)", _col(m, "vital_diastolic_bp", "diastolic_bp"))
    for c, lab in _MEDS:
        cat(lab, _col(m, c), 1)
    for names, lab in _manuscript_labs(m):
        cont(lab, _col(m, *names))
    out = [{"Feature": lab, **{g: f(mk) for g, mk in groups}} for lab, f in rows]
    return pd.DataFrame(out)


# ------------------------------------------------------------------ BMI by age
def bmi_age_readmission(df: pd.DataFrame, *, label_col: str = "readmitted_30d", min_cell: int | None = 11,
                        medications: Sequence[str] = ("med_insulins", "med_biguanides")) -> pd.DataFrame:
    """Readmission by BMI band within each age group (Dr. Rubin, 2026-11-23: is the lower readmission rate with obesity an age
    effect?). One row per age group and BMI band: ``N``, ``% of age group``, ``30-day readmission (%)`` and, for each column of
    ``medications`` present, the % of the stays with that medication. Pooled over sites; counts under ``min_cell`` print as
    "<11" and their rates are left blank."""
    m = manuscript_frame(df)
    if "m_age" not in m or "m_bmi" not in m:
        raise ValueError("bmi_age_readmission needs an age column (age_at_index) and vital_bmi.")
    y = pd.to_numeric(m[label_col], errors="coerce")
    meds = [(c, lab) for c, lab in _MEDS if c in medications and c in m]
    rows = []
    for age in _AGE:
        in_age = (m["m_age"] == age).to_numpy()
        n_age = int(in_age.sum())
        for band in _BMI:
            sel = in_age & (m["m_bmi"] == band).to_numpy()
            n = int(sel.sum())
            small = bool(min_cell) and 0 < n < min_cell
            row = {"Age group": age.replace("Age: ", ""), "BMI category": band.replace("BMI: ", ""), "N": f"<{min_cell}" if small else f"{n:,}",
                   "% of age group": "" if small or not n_age else f"{100 * n / n_age:.1f}",
                   "30-day readmission (%)": "" if small or not n else f"{100 * float(y[sel].mean()):.1f}"}
            for c, lab in meds:
                row[f"{lab.replace('Medication: ', '')} (%)"] = "" if small or not n else f"{100 * float((pd.to_numeric(m.loc[sel, c], errors='coerce') == 1).mean()):.1f}"
            rows.append(row)
    return pd.DataFrame(rows)


# ------------------------------------------------------------------ Table S2
def manuscript_completeness(df: pd.DataFrame, *, label_col: str = "readmitted_30d", min_cell: int | None = 11,
                            frame: pd.DataFrame | None = None) -> pd.DataFrame:
    """Table S2: how many stays lack each feature (missing category or not measured at the index admission)."""
    m = frame if frame is not None else manuscript_frame(df)
    groups = _grp(m, label_col)
    items: list[tuple[str, np.ndarray]] = []
    if "m_race" in m:
        items.append(("Race: Other / Unknown", (m["m_race"] == _RACE[2]).to_numpy()))
    if "m_disch" in m:
        items.append(("Discharge Status: Missing / Unknown", (m["m_disch"] == _DISC[-1]).to_numpy()))
    if "m_bmi" in m:
        items.append(("BMI: Missing / Unknown", (m["m_bmi"] == _BMI[4]).to_numpy()))
    if "m_sdi" in m:
        items.append(("SDI Quintile: Missing / Unknown", (m["m_sdi"] == "SDI: Missing / Unknown").to_numpy()))
    if "m_ruca" in m:
        items.append(("RUCA: Missing / Unknown", (m["m_ruca"] == _RUCA[3]).to_numpy()))
    if "m_tobacco" in m and (m["m_tobacco"] == TOB_MISSING).any():  # Table 1's sixth Missing / Unknown row (C22 left it out of Table S2)
        items.append((TOB_MISSING, (m["m_tobacco"] == TOB_MISSING).to_numpy()))
    for names, lab in ((("vital_systolic_bp", "systolic_bp"), "Systolic Blood Pressure not recorded"),
                       (("vital_diastolic_bp", "diastolic_bp"), "Diastolic Blood Pressure not recorded")):
        s = _col(m, *names)
        if s is not None:
            items.append((lab, s.isna().to_numpy()))
    for names, lab in _manuscript_labs(m):
        s = _col(m, *names)
        if s is not None:
            items.append((f"{lab} not measured at index admission", s.isna().to_numpy()))

    def fmt(mask: np.ndarray, base: np.ndarray) -> str:
        n, d = int((mask & base).sum()), int(base.sum())
        shown = f"<{min_cell}" if (min_cell and 0 < n < min_cell) else f"{n:,}"
        return f"{shown} ({100 * n / d:.1f}%)" if d else ""

    return pd.DataFrame([{"Feature": lab, **{g: fmt(mk, base) for g, base in groups}} for lab, mk in items])


# ------------------------------------------------------------------ Table S3
def manuscript_consort(attrition: pd.DataFrame, *, site_col: str = "site", site_labels: Mapping[str, str] | None = None,
                       reason: str = "Patient-level step from omop-duck-db define_study_cohort()") -> pd.DataFrame:
    """Table S3 from per-site attrition (``site``, ``step_name``, ``subjects_retained`` and optionally ``rows_retained``): the combined
    cohort first, then each site (anonymous labels from ``site_labels``, sorted). Stays equal patients unless ``rows_retained`` is given."""
    a = attrition.copy()
    if site_labels:
        a[site_col] = a[site_col].map(lambda s: site_labels.get(s, s))
    rows_col = "rows_retained" if "rows_retained" in a else "subjects_retained"

    def block(g: pd.DataFrame, name: str) -> list[dict[str, Any]]:
        out, prev_p, prev_r = [], None, None
        for i, r in enumerate(g.itertuples(index=False), 1):
            p, rr = int(getattr(r, "subjects_retained")), int(getattr(r, rows_col))
            out.append({"Site": name, "Step": f"Step {i}", "Stage / Description": r.step_name, "Remaining Stays (N)": rr,
                        "Remaining Patients (P)": p, "Excluded Stays (Delta N)": 0 if prev_r is None else prev_r - rr,
                        "Excluded Patients (Delta P)": 0 if prev_p is None else prev_p - p, "Exclusion Reason": reason})
            prev_p, prev_r = p, rr
        return out

    order = list(dict.fromkeys(a["step_name"]))
    combined = a.groupby("step_name", sort=False).agg(subjects_retained=("subjects_retained", "sum"), **{rows_col: (rows_col, "sum")}).reindex(order).reset_index() \
        if rows_col != "subjects_retained" else a.groupby("step_name", sort=False).agg(subjects_retained=("subjects_retained", "sum")).reindex(order).reset_index()
    out = block(combined, "All_Sites_Combined")
    for site in sorted(a[site_col].unique()):
        out += block(a[a[site_col] == site], site)
    return pd.DataFrame(out)


class ManuscriptValidationError(ValueError):
    """A manuscript table holds a value that must not be published (a non-finite number, an inverted or absurdly wide confidence
    interval, terms the model cannot tell apart). ``errors`` lists each problem; the run stops before any document is written."""

    def __init__(self, errors: list[str]):
        self.errors = list(errors)
        super().__init__("manuscript tables failed validation:\n- " + "\n- ".join(self.errors))


#: Two missing-value indicators enter Table 6 as one term when they disagree in fewer than this share of the stays where either is
#: missing. Systolic and diastolic pressure come from one reading and are missing together in all but a few stays; fitted
#: separately, the two indicators are nearly collinear and split one effect into two opposite, unstable ones (run C4: systolic
#: "not measured" OR 0.41 and diastolic OR 1.92, estimated from about 120 stays where only one of them was missing).
INDICATOR_MERGE_TOLERANCE = 0.02


def _merge_identical_indicators(terms: list, with_indicator: set[str], *, tolerance: float = INDICATOR_MERGE_TOLERANCE) -> list:
    """Missing-value indicators that are the same 0/1 column, or nearly so, cannot both enter the model (eGFR is computed from
    creatinine, so both are missing in the same stays; systolic and diastolic pressure come from one reading). Identical columns
    leave the coefficients unidentified (a split with a standard error set only by the ridge, a CI to 10^60); nearly identical ones
    give two large, opposite and unstable odds ratios. Indicators that differ in fewer than ``tolerance`` of the stays where either is
    missing become one term, missing when any of its measures is missing, labelled with every measure it stands for
    ("Creatinine / eGFR (2021): not measured", "Systolic Blood Pressure (mmHg) / Diastolic Blood Pressure (mmHg): not measured")."""
    keep: list = []
    names: dict[int, list[str]] = {}
    for t in terms:
        group, label, inc, vals = t
        base, sep, word = label.rpartition(": ")
        if sep and base in with_indicator and word in ("not measured", "missing"):
            v = np.asarray(vals, dtype=float)
            for i in names:
                kv = np.asarray(keep[i][3], dtype=float)
                either = int(((kv == 1) | (v == 1)).sum())
                if keep[i][2] == inc and either and int((kv != v).sum()) <= tolerance * either:
                    names[i].append(base)
                    g0, l0, i0, _ = keep[i]
                    keep[i] = (g0, l0, i0, pd.Series(np.maximum(kv, v), index=getattr(vals, "index", None)))
                    break
            else:
                names[len(keep)] = [base]
                keep.append(t)
            continue
        keep.append(t)
    for i, bases in names.items():
        if len(bases) > 1:
            group, label, inc, vals = keep[i]
            keep[i] = (group, " / ".join(bases) + ": " + label.rpartition(": ")[2], inc, vals)
    return keep


def _check_full_rank(A: np.ndarray, labels: list[str]) -> None:
    """Stops when two or more Table 6 terms are linear combinations of each other (their ORs would be arbitrary)."""
    G = A.T @ A
    d = np.sqrt(np.clip(np.diag(G), 1e-300, None))
    C = G / np.outer(d, d)
    ev, vec = np.linalg.eigh(C)
    bad = ev < 1e-10 * max(ev.max(), 1.0)
    if bad.any():
        involved = sorted({labels[j] for k in np.where(bad)[0] for j in np.where(np.abs(vec[:, k]) > 0.1)[0]})
        raise ManuscriptValidationError([f"Table 6: terms are collinear and cannot be estimated separately: {', '.join(involved)}"])


#: The odds-ratio cell of a reference-category row in Table 6.
REFERENCE_OR = "1.00 (reference)"

_CI = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*\((-?\d+(?:\.\d+)?)\s*[–-]\s*(-?\d+(?:\.\d+)?)\)\s*$")
#: A ratio CI wider than this (upper / lower) means a standard error of about 3.5 on the log scale: not estimable from this cohort.
MAX_RATIO_CI_WIDTH = 1e6


def validate_manuscript_sheets(sheets: Mapping[str, tuple[str, pd.DataFrame]], *, bootstrap_intervals: bool = True) -> None:
    """Checks every cell of the manuscript sheets before anything is written. Fails (:class:`ManuscriptValidationError`) on
    NaN or infinite numbers in "estimate (lower–upper)" cells, an estimate outside its interval, an interval whose bounds are
    swapped, and in an odds-ratio column an upper bound or an upper / lower ratio above :data:`MAX_RATIO_CI_WIDTH`.

    ``bootstrap_intervals=False`` skips the estimate-inside-interval check for the bootstrap (non-OR) intervals, for smoke runs with a
    handful of bootstrap draws, whose percentile intervals can miss the estimate; Wald OR intervals are always checked."""
    errors: list[str] = []
    for name, (_, t) in sheets.items():
        if not isinstance(t, pd.DataFrame) or t.empty:
            continue
        first = t.columns[0]
        for col in t.columns:
            is_or = bool(re.search(r"\bOR\b", str(col))) or "odds" in str(col).lower()
            for i, v in t[col].items():
                where = f"{name}, {t.at[i, first] if col != first else i}, {col}"
                if isinstance(v, (float, np.floating)) and np.isinf(v):
                    errors.append(f"{where}: infinite value")
                    continue
                if not isinstance(v, str):
                    continue
                if re.search(r"\b(nan|inf)\b", v, re.I):
                    errors.append(f"{where}: non-finite value '{v}'")
                    continue
                mm = _CI.match(v.replace(",", ""))
                if not mm:
                    continue
                pt, lo, hi = (float(x) for x in mm.groups())
                if not all(np.isfinite([pt, lo, hi])):
                    errors.append(f"{where}: non-finite value")
                elif lo > hi:
                    errors.append(f"{where}: lower bound above upper bound ({v})")
                elif not lo <= pt <= hi and (is_or or bootstrap_intervals):
                    errors.append(f"{where}: estimate outside its interval ({v})")
                elif is_or and (hi > MAX_RATIO_CI_WIDTH or (lo > 0 and hi / lo > MAX_RATIO_CI_WIDTH)):
                    errors.append(f"{where}: interval not estimable ({v[:40]}{'…' if len(v) > 40 else ''})")
    if errors:
        raise ManuscriptValidationError(errors)


# ------------------------------------------------------------------ Table 6
# Table 6 increments as the delivered workbook prints them: label -> (increment text, size in the measure's own unit).
CLINICAL_INCREMENTS: dict[str, tuple[str, float]] = {
    "Prior Inpatient / Obs / ED Count": ("1 stay", 1), "Prior Outpatient / Other Encounter Count": ("10 encounters", 10),
    "Prior Outpatient Visits (12 Months)": ("10 visits", 10), "Prior Outpatient Visit Count": ("10 visits", 10), "Secondary Diagnosis Count (Index Stay)": ("1 diagnosis", 1),
    "Number of Secondary Diagnosis CCS Categories": ("1 category", 1), "Index Admission Length of Stay (days)": ("1 day", 1),
    "Days Since Prior Encounter": ("30 days", 30), "Days Since Prior Inpatient / Obs / ED Encounter": ("30 days", 30),
    "Prior Readmissions in Past 12 Months": ("1 readmission", 1), "Systolic Blood Pressure (mmHg)": ("10 mmHg", 10),
    "Diastolic Blood Pressure (mmHg)": ("10 mmHg", 10), "Albumin": ("1 g/dL", 1), "ALT": ("10 U/L", 10), "Anion Gap": ("1 mEq/L", 1),
    "AST": ("10 U/L", 10), "Bicarbonate (CO2)": ("5 mEq/L", 5), "BUN": ("10 mg/dL", 10), "Creatinine": ("1 mg/dL", 1),
    "eGFR (2021)": ("10 mL/min/1.73 m²", 10), "Glucose": ("50 mg/dL", 50), "HbA1c": ("1 percentage point", 1),
    "Hematocrit": ("5 percentage points", 5), "Hemoglobin": ("1 g/dL", 1), "LDL": ("30 mg/dL", 30), "Leukocytes (WBC)": ("5 x10^9/L", 5), "Sodium": ("5 mEq/L", 5),
    # 0.29.0 labs. Troponin I stays per 1 SD: conventional (ng/mL) and high-sensitivity (ng/L) assays differ by 1000x in unit.
    "Lactate": ("1 mmol/L", 1), "pCO2": ("10 mmHg", 10), "pO2": ("10 mmHg", 10)}


def manuscript_regression(df: pd.DataFrame, *, label_col: str = "readmitted_30d", frame: pd.DataFrame | None = None,
                          sdi_missing_term: bool = True, increments: str | Mapping[str, tuple[str, float]] = "sd",
                          missing: str = "indicator", min_missing: int = 11) -> pd.DataFrame:
    """Table 6: one multivariable logistic regression, rows grouped as the manuscript prints them. Flags enter as 0/1 (OR for yes vs
    no, reference categories: age 18-44, female, White, non-Hispanic, SDI quintile 1, metropolitan, discharged home, never tobacco,
    BMI 18.5-24.9). Since 0.33.0 each multilevel feature (age, race, SDI, RUCA, discharge status, tobacco, BMI) prints its reference
    category as a row of its own, Increment "Reference" and OR :data:`REFERENCE_OR`, and its other levels say "Vs. reference";
    continuous measures are standardised (OR per 1 SD). ``Standardized Beta`` is the coefficient times the predictor's
    SD (unchanged by ``increments``).

    ``missing``: how a continuous measure with missing values enters. ``"indicator"`` (default) adds a "not measured" (labs, vitals) or
    "missing" (other measures) 0/1 term next to it, and fills the missing values with the mean of the measured stays, so the measure's
    OR is estimated from the stays where it was measured, per 1 SD of those stays, and the indicator carries the difference of the
    unmeasured stays. In EHR data a lab is measured because a clinician ordered it, so whether it was measured is itself a predictor;
    median imputation without an indicator treats every unmeasured stay as a typical measured one, which pulls the OR towards 1 for a
    lab measured in a minority of stays and moves the other terms. A measure with fewer than ``min_missing`` missing (or measured)
    stays is median imputed without an indicator, to keep small cells out of the table. ``"median"``: median imputation only, the rule
    of the workbook delivered on 2026-11-11.

    Terms the data cannot estimate are handled before the fit, not printed: a flag whose stays all have the same outcome is left out
    (its OR would be 0 or infinite); "not measured" terms that are the same column (eGFR is computed from creatinine, so both are
    missing in the same stays) become one term named after every measure it covers; any remaining exact collinearity raises
    :class:`ManuscriptValidationError`.

    ``increments``: ``"sd"`` (default) reports continuous measures per 1 SD; ``"clinical"`` reports them per the clinical unit of the
    delivered workbook (:data:`CLINICAL_INCREMENTS`, for example 10 mmHg or 30 days); a mapping ``label -> (text, size)`` sets
    its own (labels not in it stay per 1 SD). The fit is the same model, so p-values do not change; only OR and CI are rescaled."""
    if isinstance(increments, str) and increments not in ("sd", "clinical"):
        raise ValueError("increments must be 'sd', 'clinical' or a mapping.")
    inc_map = CLINICAL_INCREMENTS if increments == "clinical" else ({} if increments == "sd" else dict(increments))
    if missing not in ("indicator", "median"):
        raise ValueError("missing must be 'indicator' or 'median'.")
    m = frame if frame is not None else manuscript_frame(df)
    y = m[label_col].astype(float).to_numpy()
    terms: list[tuple[str, str, str, pd.Series]] = []  # group, label, increment, values

    def flag(group: str, label: str, mask: pd.Series | None):
        if mask is None:
            return
        v = mask.astype(float)
        on = v.to_numpy() == 1
        if on.any() and y[on].min() == y[on].max():  # every flagged stay has the same outcome: the OR is not estimable (0 or infinity)
            return
        terms.append((group, label, "Vs. reference" if group_of_levels else "Yes vs. no", v))

    def ref(group: str, label: str, col: str) -> None:
        """The reference category of a multilevel feature: printed as its own row (OR 1.00), not fitted."""
        if col in m:
            terms.append((group, label, "Reference", None))

    group_of_levels = False
    members: dict[str, list[str]] = {}  # reference label -> the labels of its fitted levels
    with_indicator: set[str] = set()

    def num(group: str, label: str, s: pd.Series | None):
        if s is None:
            return
        s = pd.to_numeric(s, errors="coerce")
        terms.append((group, label, "Per 1 SD", s))
        n_miss = int(s.isna().sum())
        if missing == "indicator" and n_miss >= max(min_missing, 1) and len(s) - n_miss >= max(min_missing, 1):
            with_indicator.add(label)
            word = "not measured" if group in ("Vital Signs", "Laboratory values") else "missing"
            terms.append((group, f"{label}: {word}", "Yes vs. no", s.isna().astype(float)))

    def levels(group: str, col: str, reference: str, others: Sequence[str], before: Sequence[str] = (),
               rename: Mapping[str, str] | None = None) -> None:
        """A multilevel feature: ``before`` levels, the reference row, then ``others``; each fitted level is "vs. reference"."""
        nonlocal group_of_levels
        group_of_levels = True
        if col in m:
            members[reference] = [(rename or {}).get(lv, lv) for lv in (*before, *others)]
        for lv in before:
            flag(group, (rename or {}).get(lv, lv), (m[col] == lv) if col in m else None)
        ref(group, reference, col)
        for lv in others:
            flag(group, (rename or {}).get(lv, lv), (m[col] == lv) if col in m else None)
        group_of_levels = False

    g = "Demographics"
    levels(g, "m_age", _AGE[0], _AGE[1:])
    flag(g, "Sex: Male", (m["m_sex"] == "Male") if "m_sex" in m else None)
    if "m_sex" in m and (m["m_sex"] == "Unknown").any():
        flag(g, "Sex: Unknown", m["m_sex"] == "Unknown")
    flag(g, "Ethnicity: Hispanic", m["m_hispanic"] if "m_hispanic" in m else None)
    levels(g, "m_race", _RACE[0], _RACE[1:])
    levels(g, "m_sdi", _SDI[0] if sdi_missing_term else _SDI[0] + " and Missing / Unknown",
           _SDI[1:] + (["SDI: Missing / Unknown"] if sdi_missing_term else []),
           rename={"SDI: Missing / Unknown": "SDI Quintile: Missing / Unknown"})
    levels(g, "m_ruca", _RUCA[0], _RUCA[1:])
    g = "Encounter Information"
    ip, allp = _col(m, "prior_ip_os_ed_count"), _col(m, "prior_encounters_all_count")
    num(g, "Prior Inpatient / Obs / ED Count", ip)
    if _col(m, "prior_outpatient_count") is not None:
        num(g, "Prior Outpatient Visit Count", _col(m, "prior_outpatient_count"))
    elif ip is not None and allp is not None:
        num(g, "Prior Outpatient / Other Encounter Count", allp - ip)
    if _col(m, "n_secondary_dx") is not None:
        num(g, "Secondary Diagnosis Count (Index Stay)", _col(m, "n_secondary_dx"))
    else:
        num(g, "Number of Secondary Diagnosis CCS Categories", _col(m, "n_secondary_dx_ccs"))
    if _col(m, "principal_dx_missing") is not None:
        flag(g, "No Principal Diagnosis Recorded", _col(m, "principal_dx_missing") == 1)
    num(g, "Index Admission Length of Stay (days)", _col(m, "index_los_days", "los_days"))
    num(g, "Days Since Prior Encounter", _col(m, "days_since_prior_encounter"))
    num(g, "Days Since Prior Inpatient / Obs / ED Encounter", _col(m, "days_since_prior_ip_ed"))
    num(g, "Prior Readmissions in Past 12 Months", _col(m, "readmission_count_twelve_months"))
    levels(g, "m_disch", "Discharge Status: " + _DISC[0], _DISC[1:], rename={lv: "Discharge Status: " + lv for lv in _DISC})
    g = "Vital Signs"
    num(g, "Systolic Blood Pressure (mmHg)", _col(m, "vital_systolic_bp", "systolic_bp"))
    num(g, "Diastolic Blood Pressure (mmHg)", _col(m, "vital_diastolic_bp", "diastolic_bp"))
    g = "Laboratory values"
    for names, lab in _manuscript_labs(m):
        num(g, lab, _col(m, *names))
    g = "Other clinical features"
    levels(g, "m_tobacco", _TOB[0], _tob_levels(m)[1:])
    levels(g, "m_bmi", _BMI[1], _BMI[2:], before=_BMI[:1])
    for c, lab in _MEDS:
        flag(g, lab, _col(m, c))
    for names, lab in MANUSCRIPT_ELIXHAUSER:
        flag(g, lab, _col(m, *names))

    terms = _merge_identical_indicators(terms, with_indicator)
    cols = {}
    sd: dict[str, float] = {}
    terms_by_label = {label: s for _, label, _, s in terms}
    for _, label, inc, s in terms:
        if inc == "Reference":
            continue
        if label in with_indicator:  # measured stays set the scale; unmeasured ones sit at their mean (0 after standardising)
            s = s.fillna(s.mean())
        elif s.isna().any():
            s = s.fillna(s.median())
        if s.nunique() < 2:
            continue
        if label in with_indicator:
            v = s[terms_by_label[label].notna()]
            mu, sdv = float(v.mean()), float(v.std(ddof=0))
        else:
            mu, sdv = float(s.mean()), float(s.std(ddof=0))
        if inc == "Per 1 SD" and not sdv > 0:
            continue
        sd[label] = sdv
        cols[label] = ((s - mu) / sdv).to_numpy() if inc == "Per 1 SD" else s.to_numpy(float)
    A = np.column_stack([np.ones(len(y))] + list(cols.values()))
    _check_full_rank(A, ["(intercept)", *cols])
    beta, se = _newton_logit(A, y)
    from scipy import stats

    res = {lab: (b, e) for lab, b, e in zip(cols, beta[1:], se[1:])}
    out: list[dict[str, Any]] = []
    last = None
    for group, label, inc, _ in terms:
        if inc == "Reference":
            if not any(lab in res for lab in members.get(label, [])):
                continue  # no level of this feature was estimated
        elif label not in res:
            continue
        if group != last:
            out.append({"Feature": group, "Increment": None, "Adjusted OR (95% CI)*": None, "Standardized Beta": None, "P-Value": None})
            last = group
        if inc == "Reference":
            out.append({"Feature": label, "Increment": "Reference", "Adjusted OR (95% CI)*": REFERENCE_OR, "Standardized Beta": None,
                        "P-Value": None})
            continue
        b, e = res[label]
        sdv = 1.0 if inc == "Per 1 SD" else sd[label]
        p = 2 * (1 - stats.norm.cdf(abs(b / e))) if e > 0 else np.nan
        beta_std = round(float(b * sdv), 2)  # standardised beta is per SD whichever increment the OR is shown in
        shown = inc
        if inc == "Per 1 SD" and label in inc_map:  # same fit, rescaled from 1 SD to the clinical unit
            shown, size = inc_map[label]
            b, e = b * size / sd[label], e * size / sd[label]
        out.append({"Feature": label, "Increment": shown, "Adjusted OR (95% CI)*": f"{np.exp(b):.2f} ({np.exp(b - 1.96 * e):.2f}{EN}{np.exp(b + 1.96 * e):.2f})",
                    "Standardized Beta": beta_std, "P-Value": "<0.001" if p < 0.001 else f"{p:.3f}"})
    return pd.DataFrame(out)


# ------------------------------------------------------------------ workbook
MANIFEST_SHEET = "Manifest & Index"  # the delivered workbook's (2026-11-11) index sheet
MANIFEST_HEADERS = ("Sheet Name", "Manuscript Table Title", "Rows", "Description / Key Dimension")


def _manifest_description(caption: str) -> str:
    """The delivered index's description column: supplementary tables ("Table S…") are listings, the rest primary tables."""
    if caption.startswith(REFERENCE_TITLE):
        return "Reference Table (not printed in the manuscript)"
    return "Supplementary Material / Listing" if caption.startswith("Table S") else "Primary Manuscript Table"


def manuscript_workbook(df: pd.DataFrame, tables: Mapping[str, pd.DataFrame], path: str | Path, *, attrition: pd.DataFrame | None = None,
                        site_labels: Mapping[str, str] | None = None, label_col: str = "readmitted_30d", min_cell: int | None = 11,
                        title: str = "Manuscript tables", table5: str = "manuscript", sdi_missing_term: bool = True,
                        table6_increments: str | Mapping[str, tuple[str, float]] = "sd",
                        sheet_site_labels: Mapping[str, Mapping[str, str]] | None = None, table6_missing: str = "indicator",
                        check_bootstrap_intervals: bool = True, byline: str = "", subtitle: str | None = None) -> dict[str, Any]:
    """Builds the manuscript sheets from the ``tables`` returned by :func:`omop_etl.study_report.build_study_tables` and the feature table
    ``df``, and writes one workbook. ``attrition`` is the per-site attrition (``site``, ``step_name``, ``subjects_retained``) for
    Table S3. ``table5``: ``"manuscript"`` (default; AUC-ROC with CI, F1, sensitivity and specificity at the 0.5 threshold of
    the balanced-trained model (F1 replaced the uncalibrated Brier score in 0.33.0), as the manuscript reports) or ``"calibrated"`` (prior-shift calibrated Brier, top-10% sensitivity and PPV).
    ``sdi_missing_term``: keep an "SDI Quintile: Missing / Unknown" term in Table 6 (default; ``False`` leaves it out, as the manuscript did,
    so those stays join the reference quintile). ``table6_increments``: ``"sd"`` or ``"clinical"``, see :func:`manuscript_regression`. ``table6_missing``: ``"indicator"`` or ``"median"``, the ``missing`` of :func:`manuscript_regression`. ``sheet_site_labels``: ``{"Table S1": {label: other label}, "Table S3": {...}}`` relabels the sites of those sheets only (the delivered workbook labels the sites one way in Table 5 and another in Tables S1 and S3; the default uses one labelling throughout). Every sheet is checked by :func:`validate_manuscript_sheets` before the workbook is written, and a failure raises :class:`ManuscriptValidationError`; ``check_bootstrap_intervals=False`` (smoke runs with few bootstrap draws) skips only the estimate-inside-interval check of the bootstrap intervals. The first sheet is the "Manifest & Index" of the workbook delivered on 2026-11-11: ``title``, ``subtitle`` (default ``"N = <n>; aggregate results only"``), ``byline`` (e.g. ``"Authors: ..."``; empty leaves the row blank; the package stores no names), then one row per sheet with its title, row count and whether it is a primary or a supplementary table. Returns ``{"sheets": {sheet name: DataFrame}, "path": Path}``."""
    m = manuscript_frame(df)
    n = len(df)
    sheets: dict[str, tuple[str, pd.DataFrame]] = {}
    sheets["Table 1 - Descriptive"] = (f"Table 1: Baseline Descriptive Characteristics at the Randomly Drawn Index Stay (N = {n:,})",
                                      manuscript_table1(df, label_col=label_col, min_cell=min_cell, frame=m))
    if "Model_Performance" in tables:
        perf = tables["Model_Performance"].copy()
        for c in perf.columns[1:]:
            perf[c] = perf[c].map(round_metric_text)
        sheets["Table 2 - Model Performance"] = ("Table 2: Primary Benchmark Model Performance (50/50 Balanced Training, F1-Tuned, 5-Fold Stratified CV)", perf)  # one stay per patient: StratifiedKFold (0.36.1)
    if "Tuning_AUC_vs_F1" in tables:
        tun = tables["Tuning_AUC_vs_F1"].copy()
        if "Selection" in tun:  # "benchmark" names the F1-tuned Table 2; the fixed configuration is the baseline (0.36.1)
            tun["Selection"] = tun["Selection"].replace({"Fixed (benchmark)": FIXED_SELECTION})
        sheets["Table 3 - Tuning AUC vs F1"] = (f"Table 3: {TUNING_TITLE}", tun)
    if "By_Stay_Type_AUC" in tables:
        t = tables["By_Stay_Type_AUC"]
        auc_col = [c for c in t.columns if c.endswith("AUC")][0]
        sheets["Table 4 - Stay Type Decomp"] = ("Table 4: Cohort Partition by Whether the Drawn Stay Was the Patient's First Admission", pd.DataFrame({
            "Stay drawn for the patient": t["Subset"], "Patients (N)": t["Stays"], "Share of patients": (100 * t["Share"]).map("{:.1f}%".format),
            "30-Day Readmission Rate": (100 * t["Readmit rate"]).map("{:.1f}%".format), auc_col.replace("AUC", "AUC-ROC"): t[auc_col].map(round_metric_text)}))  # at METRIC_DECIMALS as Tables 2 and 5 (C20r: 0.695 printed 0.69, Excel 0.70)
    if "LOSO_By_Site" in tables:
        if table5 not in ("manuscript", "calibrated"):
            raise ValueError("table5 must be 'manuscript' or 'calibrated'.")
        t = tables["LOSO_By_Site"]
        base = {"Held-out site": t["site"], "Test patients": t["n"].map("{:,}".format),
                "Training patients (other systems)": (t["n"].sum() - t["n"]).map("{:,}".format),
                "AUC-ROC (95% CI)": [f"{a:.{METRIC_DECIMALS}f} ({l:.{METRIC_DECIMALS}f}{EN}{h:.{METRIC_DECIMALS}f})"
                                     for a, l, h in zip(t["auroc"], t["auroc_lo"], t["auroc_hi"])]}
        if table5 == "manuscript" and "sensitivity_050" in t:
            # F1 at the 0.5 threshold since 0.33.0 (the models are tuned to F1); a results table from an earlier release has only Brier
            first = ("F1", "f1_050") if "f1_050" in t else ("Brier", "brier_uncalibrated")
            cols = [first, ("Sensitivity", "sensitivity_050"), ("Specificity", "specificity_050")]
        else:
            cols = [("Brier", "brier"), ("Top-10% sensitivity", "top10_sensitivity"), ("Top-10% PPV", "top10_ppv")]
        lo = pd.DataFrame({**base, **{name: t[src].round(METRIC_DECIMALS) for name, src in cols}})
        mean_row = ([(f"Mean of {_WORDS.get(len(t), len(t))} sites", None, None, f"{t['auroc'].mean():.{METRIC_DECIMALS}f}")]
                    + [round(float(t[src].mean()), METRIC_DECIMALS) for _, src in cols])
        lo.loc[len(lo)] = [x for part in mean_row for x in (part if isinstance(part, tuple) else (part,))]
        sheets["Table 5 - Cross-Site LOSO"] = (f"Table 5: Harmonized Leave-One-Site-Out (LOSO) Cross-Site External Validation Across {len(t)} Health Systems", lo)
    sheets["Table 6 - Multivariable LR"] = ("Table 6: Multivariable Logistic Regression Independent Risk Factors for 30-Day Readmission",
                                           manuscript_regression(df, label_col=label_col, frame=m, sdi_missing_term=sdi_missing_term, increments=table6_increments,
                                                                 missing=table6_missing, min_missing=min_cell or 11))
    if "LOS_Distribution_By_Site" in tables:
        s1 = tables["LOS_Distribution_By_Site"].copy()
        if "Table S1" in (sheet_site_labels or {}):
            s1[s1.columns[0]] = s1[s1.columns[0]].map(lambda x: sheet_site_labels["Table S1"].get(x, x))
        sheets["Table S1 - LOS Distribution"] = ("Table S1: Distribution of Index Stay Length of Stay (Days) by Participating Health System", s1)
    sheets["Table S2 - Data Completeness"] = (f"Table S2: Missingness and Measurement Completeness Across Clinical Features (N = {n:,})",
                                              manuscript_completeness(df, label_col=label_col, min_cell=min_cell, frame=m))
    if attrition is not None:
        sheets["Table S3 - CONSORT Attrition"] = ("Table S3: Multi-Center CONSORT Stepwise Cohort Attrition and Eligibility Accounting",
                                                  manuscript_consort(attrition, site_labels=(
                                                      {k: sheet_site_labels["Table S3"].get(v, v) for k, v in site_labels.items()}
                                                      if site_labels and "Table S3" in (sheet_site_labels or {}) else site_labels)))
    if "Tuning_All_Configs" in tables:
        grid = tables["Tuning_All_Configs"].copy()
        if "Configuration" in grid:  # "benchmark" names the F1-tuned Table 2; the fixed configuration is the baseline (0.36.1)
            grid["Configuration"] = grid["Configuration"].map(lambda v: v.replace("(benchmark)", "(fixed baseline)") if isinstance(v, str) else v)
        sheets["Table S4 - All Tuning Grid"] = ("Table S4: Full Grid Evaluation Metrics for All Evaluated Hyperparameter Configurations", grid)
    validate_manuscript_sheets(sheets, bootstrap_intervals=check_bootstrap_intervals)
    written = write_manuscript_sheets(sheets, path, title=title, subtitle=f"N = {n:,}; aggregate results only" if subtitle is None else subtitle,
                                      byline=byline)
    return {"sheets": {k: v[1] for k, v in sheets.items()}, "path": written}


#: the workbook-only part of a sheet name -> its internal name (the numbering of the workbook delivered on 2026-11-11). Since 0.36.1 the
#: workbook's sheets carry the numbers the manuscript prints (Table 3 is the leave-one-site-out table, not the tuning comparison), and
#: the two sheets the manuscript does not print are named "Ref - ..."; every reader maps them back with :func:`internal_sheet_name`, so
#: the code keeps one set of names and a workbook of either layout reads the same.
INTERNAL_SHEETS = {"Descriptive": "Table 1 - Descriptive", "Model Performance": "Table 2 - Model Performance",
                   "Tuning AUC vs F1": "Table 3 - Tuning AUC vs F1", "Stay Type Decomp": "Table 4 - Stay Type Decomp",
                   "Cross-Site LOSO": "Table 5 - Cross-Site LOSO", "Multivariable LR": "Table 6 - Multivariable LR",
                   "LOS Distribution": "Table S1 - LOS Distribution", "Data Completeness": "Table S2 - Data Completeness",
                   "CONSORT Attrition": "Table S3 - CONSORT Attrition", "All Tuning Grid": "Table S4 - All Tuning Grid"}
REFERENCE_TITLE = "Reference table, not printed in the manuscript"
_SHEET_RE = re.compile(r"^(?:Table S?\d+|Ref) - (.+)$")
_TITLE_RE = re.compile(r"^(?:Table S?\d+|" + re.escape(REFERENCE_TITLE) + r"):\s*")


def internal_sheet_name(name: str) -> str:
    """The internal (2026-11-11) name of a manuscript sheet of either layout: "Table 3 - Cross-Site LOSO" (0.36.1) -> "Table 5 -
    Cross-Site LOSO"; an unknown sheet keeps its name."""
    m = _SHEET_RE.match(str(name))
    return INTERNAL_SHEETS.get(m.group(1), name) if m else name


def printed_sheet(book: Any, internal: str) -> str:
    """The name under which a workbook (a path, an openpyxl workbook or a list of sheet names) holds the sheet with internal name
    ``internal`` ("Table 5 - Cross-Site LOSO" is "Table 3 - Cross-Site LOSO" in a 0.36.1 workbook). Raises KeyError if absent."""
    if isinstance(book, (str, Path)):
        import openpyxl

        names = openpyxl.load_workbook(book, read_only=True).sheetnames
    else:
        names = list(getattr(book, "sheetnames", book))
    for n in names:
        if internal_sheet_name(n) == internal:
            return n
    raise KeyError(internal)


def internal_title(internal: str, title: str) -> str:
    """A sheet title with the internal table number ("Table 5: Harmonized ...") whatever number the workbook printed."""
    num = internal.split(" - ")[0]
    return _TITLE_RE.sub(f"{num}: ", str(title), count=1) if _TITLE_RE.match(str(title)) and num.startswith("Table") else title


def printed_sheet_names(names: Sequence[str], version: str | None = None) -> dict[str, tuple[str, str]]:
    """``{internal sheet name: (printed sheet name, printed number)}`` for the sheets of one workbook, from the manuscript template's
    ``layout.json`` (main tables, then supplementary, in reading order, numbered among the sheets present); a sheet the manuscript does
    not print becomes "Ref - ..." with number "Ref"."""
    import json

    from omop_etl.manuscript_text import SHEET_KEYS, template_dir

    layout = json.loads((template_dir(version) / "layout.json").read_text(encoding="utf-8"))
    key_of = {}
    for nm in names:
        m = re.match(r"^(Table S?\d+) - (.+)$", nm)
        if m and SHEET_KEYS.get(m.group(1)):
            key_of[SHEET_KEYS[m.group(1)]] = nm
    out: dict[str, tuple[str, str]] = {}
    for group, pre in (("tables", "Table "), ("supplementary", "Table S")):
        present = [k for k in layout.get(group, []) if k in key_of]
        for i, k in enumerate(present, 1):
            nm = key_of[k]
            out[nm] = (f"{pre}{i} - {nm.split(' - ', 1)[1]}", f"{pre}{i}")
    for k, nm in key_of.items():
        out.setdefault(nm, (f"Ref - {nm.split(' - ', 1)[1]}", "Ref"))
    return out


def write_manuscript_sheets(sheets: Mapping[str, tuple[str, pd.DataFrame]], path: str | Path, *, title: str = "Manuscript tables",
                            subtitle: str = "", byline: str = "", version: str | None = None) -> Path:
    """Writes manuscript sheets kept under their internal names (``{name: (title, table)}``) with the names and table numbers the
    manuscript prints (:func:`printed_sheet_names`), the Manifest & Index first."""
    from omop_etl.study_report import export_workbook

    printed = printed_sheet_names(list(sheets), version)
    rows, fmts = [], {}
    for name, (cap, t) in sheets.items():
        new, num = printed.get(name, (name, None))
        if num == "Ref":
            cap = _TITLE_RE.sub(f"{REFERENCE_TITLE}: ", str(cap), count=1)
        elif num:
            cap = _TITLE_RE.sub(f"{num}: ", str(cap), count=1)
        rows.append((new, cap, t, num))
        if name in METRIC_SHEETS or name == "Table S4 - All Tuning Grid":  # S4 shown to 2 decimals too, as printed (0.36.1)
            fmts[new] = "0" + "." + "0" * METRIC_DECIMALS
    def order(row):  # the manuscript's reading order: Table 1.., Table S1.., then the reference sheets
        num = row[3] or ""
        m = re.match(r"^Table (S?)(\d+)$", num)
        return (1 if m.group(1) else 0, int(m.group(2))) if m else (2, 0)

    rows = [r[:3] for r in sorted(rows, key=order)]
    return export_workbook(rows, path, title=title, subtitle=subtitle, manifest_sheet=MANIFEST_SHEET, byline=byline,
                           manifest_headers=MANIFEST_HEADERS, describe=_manifest_description, number_formats=fmts)


def read_internal_sheets(path: str | Path, **kwargs) -> dict[str, pd.DataFrame]:
    """``pd.read_excel(path, sheet_name=None, header=None)`` with every manuscript sheet under its internal name and its title cell
    (A1) under its internal number, whichever layout wrote the workbook."""
    out: dict[str, pd.DataFrame] = {}
    for name, raw in pd.read_excel(path, sheet_name=None, header=None, **kwargs).items():
        new = internal_sheet_name(name)
        if new != name and raw.shape[0] and raw.shape[1]:
            raw = raw.copy()
            raw.iat[0, 0] = internal_title(new, raw.iat[0, 0])
        out[new] = raw
    return out


#: the tuning comparison's fixed-configuration row and title (0.36.1; earlier releases said "Fixed (benchmark)" / "Fixed Benchmark")
FIXED_SELECTION = "Fixed baseline"
TUNING_TITLE = "Hyperparameter Selection Comparison: Fixed Baseline vs. Tuned for AUC-ROC vs. Tuned for F1"

#: label fixes of 0.36.1 applied to a workbook written by an earlier release (Table 1 and the regression table)
LABEL_FIXES_0361 = {"Medication: Lipid Modifying Agents (Statins)": "Medication: Lipid Modifying Agents (ATC C10)",
                    "Medication: Antihypertensives": "Medication: Other Antihypertensives (ATC C02)"}


def _sheet_frame(raw: pd.DataFrame) -> tuple[str, pd.DataFrame]:
    """(title, table) of one manuscript sheet read with ``header=None``: the title in A1, the header in row 3."""
    head = [str(v) for v in raw.iloc[2].tolist()]
    t = raw.iloc[3:].reset_index(drop=True)
    t.columns = head
    t = t.loc[:, [c for c in head if c != "nan"]]
    return str(raw.iat[0, 0]), t.where(pd.notna(t), None)


def _thousands(cell: Any) -> Any:
    m = re.match(r"^(\d+)( \(.*\))$", str(cell)) if isinstance(cell, str) else None
    return f"{int(m.group(1)):,}{m.group(2)}" if m else cell


def upgrade_manuscript_workbook(src: str | Path, dst: str | Path, *, version: str | None = None) -> dict[str, Any]:
    """Rewrites a manuscript workbook of an earlier release (C22, 0.35.3) with the 0.36.1 fixes that need no model run: sheets named
    and numbered as the manuscript prints them; the medication labels of :data:`LABEL_FIXES_0361`; no "(Simpson's Paradox)" in the
    stay-type title; "(fixed baseline)" for the fixed configuration in Table S4; Table 1's tobacco Missing / Unknown row added to
    Table S2; and the Table 2 cells re-derived so that Table 2 and Table S4 agree (each model's "Tuned for F1" configuration of the
    tuning comparison: F1 from Table S4's raw estimate, the other metrics from their 3-decimal values rounded half up). A Table 2
    metric whose 3-decimal value ends in 5 cannot be rounded exactly without the raw estimate; those cells are listed under
    ``"ambiguous"``. Returns ``{"path": Path, "changes": [str], "ambiguous": [str]}``."""
    raw = read_internal_sheets(src)
    man = raw.get(MANIFEST_SHEET)
    title = str(man.iat[0, 0]) if man is not None else "Manuscript tables"
    subtitle = str(man.iat[1, 0]) if man is not None and pd.notna(man.iat[1, 0]) else ""
    byline = str(man.iat[2, 0]) if man is not None and man.shape[0] > 2 and pd.notna(man.iat[2, 0]) else ""
    sheets = {k: _sheet_frame(v) for k, v in raw.items() if k != MANIFEST_SHEET}
    changes: list[str] = []
    ambiguous: list[str] = []
    for name in ("Table 1 - Descriptive", "Table 6 - Multivariable LR"):
        if name in sheets:
            cap, t = sheets[name]
            col = t.columns[0]
            hit = t[col].isin(list(LABEL_FIXES_0361))
            if hit.any():
                t[col] = t[col].map(lambda v: LABEL_FIXES_0361.get(v, v))
                changes.append(f"{name}: {int(hit.sum())} medication label(s)")
    if "Table 4 - Stay Type Decomp" in sheets:
        cap, t = sheets["Table 4 - Stay Type Decomp"]
        if "(Simpson" in cap:
            sheets["Table 4 - Stay Type Decomp"] = (re.sub(r"\s*\(Simpson's Paradox\)", "", cap), t)
            changes.append("stay-type title: (Simpson's Paradox) removed")
    if "Table 2 - Model Performance" in sheets and "Grouped CV" in sheets["Table 2 - Model Performance"][0]:
        cap, t = sheets["Table 2 - Model Performance"]
        sheets["Table 2 - Model Performance"] = (cap.replace("5-Fold Grouped CV", "5-Fold Stratified CV"), t)
        changes.append("Table 2 title: Grouped CV -> Stratified CV")
    if "Table 3 - Tuning AUC vs F1" in sheets:
        cap, t = sheets["Table 3 - Tuning AUC vs F1"]
        if "Selection" in t.columns and (t["Selection"] == "Fixed (benchmark)").any():
            t["Selection"] = t["Selection"].replace({"Fixed (benchmark)": FIXED_SELECTION})
            sheets["Table 3 - Tuning AUC vs F1"] = (cap.replace("Fixed Benchmark vs.", "Fixed Baseline vs."), t)
            changes.append(f"tuning comparison: Fixed (benchmark) -> {FIXED_SELECTION}")
    if "Table S4 - All Tuning Grid" in sheets:
        cap, t = sheets["Table S4 - All Tuning Grid"]
        if t["Configuration"].astype(str).str.contains(r"\(benchmark\)").any():
            t["Configuration"] = t["Configuration"].map(lambda v: v.replace("(benchmark)", "(fixed baseline)") if isinstance(v, str) else v)
            changes.append("Table S4: (benchmark) -> (fixed baseline)")
    if "Table 1 - Descriptive" in sheets and "Table S2 - Data Completeness" in sheets:
        _, t1 = sheets["Table 1 - Descriptive"]
        cap, s2 = sheets["Table S2 - Data Completeness"]
        tob = t1[t1[t1.columns[0]] == TOB_MISSING]
        if len(tob) and not (s2[s2.columns[0]] == TOB_MISSING).any():
            row = {c: _thousands(v) for c, v in zip(s2.columns, tob.iloc[0].tolist())}
            at = int((s2[s2.columns[0]].astype(str).str.contains("Missing / Unknown")).to_numpy().nonzero()[0].max()) + 1
            s2 = pd.concat([s2.iloc[:at], pd.DataFrame([row]), s2.iloc[at:]], ignore_index=True)
            sheets["Table S2 - Data Completeness"] = (cap, s2)
            changes.append(f"Table S2: {TOB_MISSING} row added from Table 1")
    if all(k in sheets for k in ("Table 2 - Model Performance", "Table 3 - Tuning AUC vs F1", "Table S4 - All Tuning Grid")):
        _, t2 = sheets["Table 2 - Model Performance"]
        _, t3 = sheets["Table 3 - Tuning AUC vs F1"]
        _, s4 = sheets["Table S4 - All Tuning Grid"]
        clean = lambda v: re.sub(r"\s*\((?:benchmark|fixed baseline)\)\s*$", "", str(v)).strip()  # noqa: E731
        for i, r in t2.iterrows():
            model = str(r.iloc[0]).strip()
            pick = t3[(t3["Model"].astype(str).str.strip() == model) & t3["Selection"].astype(str).str.contains("F1")]
            if not len(pick):
                continue
            p = pick.iloc[0]
            g = s4[(s4["Model"].astype(str).str.strip() == model) & (s4["Configuration"].map(clean) == str(p["Configuration"]).strip())]
            for col in ("Sensitivity", "Specificity", "F1", "Brier"):
                if col not in t2.columns:
                    continue
                rawcol = f"{col.lower()}_raw"
                if len(g) and rawcol in g.columns and pd.notna(g.iloc[0][rawcol]):
                    new = excel_text(float(g.iloc[0][rawcol]))
                elif col in p.index and p[col] is not None:
                    text = str(p[col]).strip()
                    if re.match(r"^\d+\.\d{2}5$", text):
                        ambiguous.append(f"{model} {col} ({text})")
                    new = _half_up(text, METRIC_DECIMALS)
                else:
                    continue
                if str(r[col]).strip() != new:
                    changes.append(f"Table 2 {model} {col}: {r[col]} -> {new}")
                    t2.at[i, col] = new
    path = write_manuscript_sheets(sheets, dst, title=title, subtitle=subtitle, byline=byline, version=version)
    return {"path": path, "changes": changes, "ambiguous": ambiguous}


# ------------------------------------------------------------------ comparison
def _numbers(v: Any) -> list[float]:
    if v is None or (isinstance(v, float) and np.isnan(v)):
        return []
    if isinstance(v, (int, float, np.number)):
        return [float(v)]
    # a minus sign counts only where it cannot be a range hyphen ("0.728-0.735" is two positive numbers, "OR -0.5" is negative)
    return [float(x) for x in re.findall(r"(?<![\d.])-?\d+(?:\.\d+)?|\d+(?:\.\d+)?", str(v).replace(",", "").replace("\u2212", "-"))]


def _cell_text(v: Any, digits: bool = True) -> str:
    """A cell as text for an exact comparison; ``digits=False`` blanks the numbers (so only the words are compared)."""
    if v is None or (isinstance(v, float) and np.isnan(v)):
        return ""
    t = re.sub(r"\s+", " ", str(v)).strip()
    return t if digits else re.sub(r"-?\d+(?:\.\d+)?", "#", t.replace(",", ""))


def compare_workbooks(new: str | Path, old: str | Path, *, key_columns: Mapping[str, int] | None = None, atol: float = 0.01,
                      rtol: float = 0.02, header_row: int = 2, text: bool = False) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Compares two workbooks in the layout of :func:`manuscript_workbook` (title row, blank row, header row, then the table).

    Sheets are paired by name; rows by their first ``key_columns[sheet]`` columns (default 1; a repeated key is numbered); cells by the
    numbers they contain (``"0.731 (0.728-0.735)"`` is three numbers). A number differs when it is off by more than both ``atol`` and
    ``rtol`` of the old value; ``atol=0, rtol=0`` lists every number that moved, the last digit included. ``text=True`` also lists
    cells whose numbers agree but whose text differs (a renamed model, a changed label) and cells with no number. Returns
    ``(summary, differences)``: per sheet the rows only in one workbook, the cells compared and the cells that differ; and every
    differing cell."""
    kc = dict(key_columns or {})
    kc.setdefault("Table 3 - Tuning AUC vs F1", 2)
    kc.setdefault("Table S4 - All Tuning Grid", 2)
    kc.setdefault("Table S3 - CONSORT Attrition", 2)
    a_all, b_all = read_internal_sheets(new), read_internal_sheets(old)
    summ, diffs = [], []

    def tidy(raw: pd.DataFrame, n_key: int) -> pd.DataFrame:
        hdr = raw.iloc[header_row].astype(str).tolist()
        t = raw.iloc[header_row + 1:].reset_index(drop=True)
        t.columns = hdr
        key = t.iloc[:, :n_key].astype(str).agg(" | ".join, axis=1)
        key = key + key.groupby(key).cumcount().map(lambda i: "" if i == 0 else f" #{i + 1}")
        return t.set_index(key)

    for sheet in b_all:
        if sheet == "Manifest & Index" or sheet == "Manifest":
            continue
        if sheet not in a_all:
            summ.append({"sheet": sheet, "rows_new": None, "rows_old": None, "only_new": None, "only_old": None, "cells": 0, "differ": None, "note": "missing in new"})
            continue
        n_key = kc.get(sheet, 1)
        A, B = tidy(a_all[sheet], n_key), tidy(b_all[sheet], n_key)
        common = [k for k in B.index if k in A.index]
        cols = [c for c in B.columns[n_key:] if c in A.columns]
        cells = differ = 0
        for k in common:
            for c in cols:
                va, vb = A.at[k, c], B.at[k, c]
                x, y = _numbers(va), _numbers(vb)
                if not x and not y and not text:
                    continue
                cells += 1
                bad = len(x) != len(y) or any(abs(p - q) > atol and abs(p - q) > rtol * abs(q) for p, q in zip(x, y))
                if not bad and text and _cell_text(va) != _cell_text(vb) and not (x and y and _cell_text(va, digits=False) == _cell_text(vb, digits=False)):
                    bad = True
                if bad:
                    differ += 1
                    diffs.append({"sheet": sheet, "row": k, "column": c, "new": A.at[k, c], "old": B.at[k, c]})
        summ.append({"sheet": sheet, "rows_new": len(A), "rows_old": len(B), "only_new": len(A.index.difference(B.index)),
                     "only_old": len(B.index.difference(A.index)), "cells": cells, "differ": differ, "note": ""})
    for sheet in a_all:
        if sheet not in b_all and not sheet.startswith("Manifest"):
            summ.append({"sheet": sheet, "rows_new": None, "rows_old": None, "only_new": None, "only_old": None, "cells": 0, "differ": None, "note": "missing in old"})
    return pd.DataFrame(summ), pd.DataFrame(diffs, columns=["sheet", "row", "column", "new", "old"])


def workbook_deltas(new: str | Path, old: str | Path, **kw: Any) -> tuple[pd.DataFrame, pd.DataFrame]:
    """The deltas between two manuscript workbooks, ready to read or sort. Returns ``(cells, rows)``.

    ``cells``: every differing cell of :func:`compare_workbooks` (same tolerances; pass ``atol``, ``rtol``, ``key_columns`` through
    ``kw``) with ``new_value`` / ``old_value`` (the first number in the cell), ``delta`` (new - old), ``rel_delta`` (delta / |old|) and
    ``max_abs_delta`` (the largest change of any number in the cell, so a CI bound that moved shows even when the estimate did not) and
    ``kind`` (``"numeric"``, ``"text"`` for labels, ``"shape"`` when the cells hold a different count of numbers), largest ``|rel_delta|``
    first. For an exact list of everything that moved, pass ``atol=0, rtol=0, text=True`` (what ``scripts/compare_study_deltas.py``
    does unless ``--tolerant``). ``rows``: the rows present in only one workbook (``side`` is ``"only_new"`` or ``"only_old"``), which is where an extra
    attrition step or a missing model term shows up."""
    summary, diffs = compare_workbooks(new, old, **kw)
    rows_out: list[dict[str, Any]] = []
    for r in diffs.itertuples(index=False):
        x, y = _numbers(r.new), _numbers(r.old)
        if x and y and len(x) == len(y):
            kind, d = "numeric", x[0] - y[0]
            rel = d / abs(y[0]) if y[0] else float("nan")
            rows_out.append({"sheet": r.sheet, "row": r.row, "column": r.column, "kind": kind, "new_value": x[0], "old_value": y[0],
                             "delta": d, "rel_delta": rel, "max_abs_delta": max(abs(p - q) for p, q in zip(x, y)), "new": r.new, "old": r.old})
        else:
            rows_out.append({"sheet": r.sheet, "row": r.row, "column": r.column, "kind": "shape" if (x or y) else "text", "new_value": None,
                             "old_value": None, "delta": None, "rel_delta": None, "max_abs_delta": None, "new": r.new, "old": r.old})
    cells = pd.DataFrame(rows_out, columns=["sheet", "row", "column", "kind", "new_value", "old_value", "delta", "rel_delta", "max_abs_delta", "new", "old"])
    # with no numeric cell these columns hold only None and stay object, where .abs() and .round() fail
    num = ["new_value", "old_value", "delta", "rel_delta", "max_abs_delta"]
    cells[num] = cells[num].astype(float)
    if len(cells):
        cells = (cells.assign(_m=cells["rel_delta"].abs().fillna(-1), _n=cells["max_abs_delta"].fillna(-1))
                 .sort_values(["_m", "_n"], ascending=False, kind="stable").drop(columns=["_m", "_n"]).reset_index(drop=True))
    kc = dict(kw.get("key_columns") or {})
    for name in ("Table 3 - Tuning AUC vs F1", "Table S4 - All Tuning Grid", "Table S3 - CONSORT Attrition"):
        kc.setdefault(name, 2)
    a_all, b_all = read_internal_sheets(new), read_internal_sheets(old)
    hdr = kw.get("header_row", 2)
    extra: list[dict[str, Any]] = []
    for sheet in b_all:
        if sheet.startswith("Manifest") or sheet not in a_all:
            continue
        n = kc.get(sheet, 1)

        def keys(raw: pd.DataFrame) -> list[str]:
            t = raw.iloc[hdr + 1:]
            kk = t.iloc[:, :n].astype(str).agg(" | ".join, axis=1)
            return (kk + kk.groupby(kk).cumcount().map(lambda i: "" if i == 0 else f" #{i + 1}")).tolist()

        ka, kb = keys(a_all[sheet]), keys(b_all[sheet])
        extra += [{"sheet": sheet, "row": r, "side": "only_new"} for r in ka if r not in set(kb)]
        extra += [{"sheet": sheet, "row": r, "side": "only_old"} for r in kb if r not in set(ka)]
    return cells, pd.DataFrame(extra, columns=["sheet", "row", "side"])


def delta_summary(cells: pd.DataFrame) -> pd.DataFrame:
    """Per sheet: how many cells moved, how many are numeric, the median and largest relative change of the cell's first number, and
    the largest absolute change of any number in a cell (``max_abs_delta``: a CI bound or a 4th-decimal AUC shows here) (from
    :func:`workbook_deltas`)."""
    if cells.empty:
        return pd.DataFrame(columns=["sheet", "cells", "numeric", "median_abs_rel", "max_abs_rel", "max_abs_delta"])
    if "max_abs_delta" not in cells:
        cells = cells.assign(max_abs_delta=cells["delta"].abs())
    g = cells.assign(a=cells["rel_delta"].abs()).groupby("sheet", sort=False)
    return pd.DataFrame({"cells": g.size(), "numeric": g["kind"].apply(lambda s: int((s == "numeric").sum())),
                         "median_abs_rel": g["a"].median().round(4), "max_abs_rel": g["a"].max().round(4),
                         "max_abs_delta": g["max_abs_delta"].max().round(4)}).reset_index()


#: What "similar to the delivered manuscript" means, as checks a run must pass. These are proposals to be agreed with the study
#: lead, not a published standard; pass your own ``tolerances`` to :func:`workbook_similarity` to change them.
SIMILARITY_TOLERANCES: dict[str, float] = {
    "table2_auc_abs": 0.01,        # every Table 2 AUC within this of the delivered value
    "table5_auc_abs": 0.02,        # every Table 5 per-site AUC within this (sites paired by label)
    "table6_or_rel": 0.10,         # Table 6 odds ratio within this relative difference ...
    "table6_or_share": 0.95,       # ... for at least this share of rows
    "table6_sig_share": 0.95,      # share of rows whose p < 0.05 verdict agrees
    "table6_dir_share": 0.95,      # share of rows (old OR outside 0.97-1.03) whose direction agrees
    "table1_rel": 0.05,            # Table 1 value within this relative difference ...
    "table1_share": 0.90,          # ... for at least this share of numeric cells
}


def _first_number(v: Any) -> float | None:
    n = _numbers(v)
    return n[0] if n else None


def _p_value(v: Any) -> float | None:
    s = str(v).strip()
    if s.startswith("<"):
        return float(s[1:]) / 2 if _numbers(s[1:]) else None
    return _first_number(s)


def _sheet(path: str | Path, name: str, header_row: int = 2) -> pd.DataFrame | None:
    raw = read_internal_sheets(path).get(name)
    if raw is None:
        return None
    t = raw.iloc[header_row + 1:].reset_index(drop=True)
    t.columns = raw.iloc[header_row].astype(str).tolist()
    return t.set_index(t.columns[0])


def workbook_similarity(new: str | Path, old: str | Path, *, tolerances: Mapping[str, float] | None = None) -> pd.DataFrame:
    """Checks a new manuscript workbook against a delivered one with explicit, named tolerances (:data:`SIMILARITY_TOLERANCES`).

    Unlike :func:`compare_workbooks`, which counts every cell that moved, this asks whether the conclusions are the same: Table 2 AUCs,
    Table 5 per-site AUCs (rows paired by site label, so pass ``site_labels`` to ``run_study`` to match the delivered convention), the Table 6 odds ratios, their direction and their p < 0.05 verdicts, and the share of
    Table 1 cells that agree. Returns one row per check with the number of items, how many passed, the observed worst case, the
    threshold and ``passed``."""
    tol = {**SIMILARITY_TOLERANCES, **dict(tolerances or {})}
    out: list[dict[str, Any]] = []

    def add(check: str, n: int, ok: int, worst: float | None, threshold: float, need_all: bool) -> None:
        share = ok / n if n else float("nan")
        passed = bool(n) and (ok == n if need_all else share >= threshold)
        out.append({"check": check, "items": n, "within": ok, "share": round(share, 3) if n else None,
                    "worst": None if worst is None else round(worst, 4), "threshold": threshold, "passed": passed})

    def pairs(sheet: str, col: str):
        a, b = _sheet(new, sheet), _sheet(old, sheet)
        if a is None or b is None or col not in a.columns or col not in b.columns:
            return []
        keep = [k for k in b.index if k in a.index and not str(k).startswith("Mean")]
        return [(k, _first_number(a.at[k, col]), _first_number(b.at[k, col])) for k in keep
                if _first_number(a.at[k, col]) is not None and _first_number(b.at[k, col]) is not None]

    d2 = [abs(x - y) for _, x, y in pairs("Table 2 - Model Performance", "AUC-ROC (95% CI)")]
    add("Table 2 AUC within abs tolerance", len(d2), sum(d <= tol["table2_auc_abs"] for d in d2), max(d2, default=None), tol["table2_auc_abs"], True)
    d5 = [abs(x - y) for _, x, y in pairs("Table 5 - Cross-Site LOSO", "AUC-ROC (95% CI)")]
    add("Table 5 per-site AUC within abs tolerance", len(d5), sum(d <= tol["table5_auc_abs"] for d in d5), max(d5, default=None), tol["table5_auc_abs"], True)
    a6, b6 = _sheet(new, "Table 6 - Multivariable LR"), _sheet(old, "Table 6 - Multivariable LR")
    if a6 is not None and b6 is not None:
        orc, pc = "Adjusted OR (95% CI)*", "P-Value"
        rows = [k for k in b6.index if k in a6.index and _first_number(a6.at[k, orc]) is not None and _first_number(b6.at[k, orc]) is not None]
        rel = [abs(_first_number(a6.at[k, orc]) / _first_number(b6.at[k, orc]) - 1) for k in rows]
        add("Table 6 odds ratio within relative tolerance", len(rows), sum(r <= tol["table6_or_rel"] for r in rel), max(rel, default=None), tol["table6_or_share"], False)
        sig = [(_p_value(a6.at[k, pc]) < 0.05) == (_p_value(b6.at[k, pc]) < 0.05) for k in rows
               if _p_value(a6.at[k, pc]) is not None and _p_value(b6.at[k, pc]) is not None]
        add("Table 6 p < 0.05 verdict agrees", len(sig), sum(sig), None, tol["table6_sig_share"], False)
        far = [k for k in rows if not 0.97 <= _first_number(b6.at[k, orc]) <= 1.03]
        dr = [(_first_number(a6.at[k, orc]) > 1) == (_first_number(b6.at[k, orc]) > 1) for k in far]
        add("Table 6 direction agrees (old OR outside 0.97-1.03)", len(dr), sum(dr), None, tol["table6_dir_share"], False)
        add("Table 6 rows missing from the new workbook", len(b6.index), len(b6.index) - len(b6.index.difference(a6.index)), None, 1.0, True)
    a1, b1 = _sheet(new, "Table 1 - Descriptive"), _sheet(old, "Table 1 - Descriptive")
    if a1 is not None and b1 is not None:
        cells = [(x, y) for k in b1.index if k in a1.index for c in b1.columns if c in a1.columns
                 for x, y in [(_first_number(a1.at[k, c]), _first_number(b1.at[k, c]))] if x is not None and y is not None]
        ok = [abs(x - y) <= tol["table1_rel"] * max(abs(y), 1e-9) or abs(x - y) <= 0.01 for x, y in cells]
        add("Table 1 cells within relative tolerance", len(cells), sum(ok), None, tol["table1_share"], False)
    return pd.DataFrame(out)
