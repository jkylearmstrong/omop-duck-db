"""The Methods text states the rules the code applies.

The template (v0.53.0) takes codes, limits and windows from ``omop_etl.manuscript_rules``. Here: the sentences of a default run, the
same facts read from the code that applies them, the text following a changed setting, older runs described with their own rules, and
the model settings that the text still spells out."""
from __future__ import annotations

import csv
import inspect
import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "python"), str(ROOT / "tests")]

pytest.importorskip("jinja2")
pytest.importorskip("sklearn")

from omop_etl import cohort, manuscript_rules as mr, manuscript_text as mtx  # noqa: E402
from omop_etl.manuscript_report import read_workbook_tables  # noqa: E402
from omop_etl.study_run import FEATURE_RULES_VERSION, PROTOCOL_COHORT_PARAMS, STUDY_PRESETS  # noqa: E402
from test_table6_missing_and_compare import _full_workbook  # noqa: E402

TEMPLATE = (mtx.template_dir() / "manuscript.md.j2").read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def text(tmp_path_factory):
    wb = _full_workbook(tmp_path_factory.mktemp("wb") / "Study_Manuscript_Tables.xlsx", {"s1": "Site A", "s2": "Site B", "s3": "Site C"})
    tabs = {k: v for k, v in read_workbook_tables(wb).items() if not k.startswith("Manifest")}

    def render(ran: str = FEATURE_RULES_VERSION, record: dict | None = None, **changes) -> str:
        run = {"n_sites": 3, "window": ["2017-01-01", "2022-09-30"], "decisions": STUDY_PRESETS["package"], "bootstraps": 1000, "random_state": 42,
               "bmi_fill": "derive_lookback", "environment": {"python": "3.13", "omop-duck-db": ran},
               "observation_period_cap": {"cap": "2023-06-30"}, "cohort_params": {**PROTOCOL_COHORT_PARAMS, **changes}, **(record or {})}
        out = mtx.full_manuscript_markdown(tabs, [], workbook=wb, run=run, summary={"n_features": 96})
        assert not [m for m in out["missing"] if m.startswith("rules")], out["missing"]
        return out["markdown"]

    return render


def _criteria(md: str) -> list[str]:
    part = md.split("Criteria were applied in this order", 1)[1].split("Predictors were taken from", 1)[0]
    return re.findall(r"(?m)^\d+\. (.*)$", part)


def test_the_criteria_of_the_default_study(text):
    """Word for word. If a default changes, read the new sentence, then change it here and in NEWS.md."""
    md = text()
    assert _criteria(md) == [
        "Index stay: inpatient (OMOP visit concept 9201) or emergency-to-inpatient (262) stays. Observation and emergency-department-only visits are "
        "used only to count prior utilization.",
        "Age: at least 18 years at admission (completed years).",
        "Length of stay: at least 1 day.",
        "Wash-in: at least 365 days of observation before admission: an observation period that began at least 365 days before admission and covers it, "
        "or another visit that long before. Observation periods were read as ending no later than the data cutoff, June 30, 2023, at every site.",
        "Discharge alive: stays ending in in-hospital death were excluded (Section 2.1.1).",
        "Not transferred: stays discharged to another acute-care hospital were excluded (Section 2.1.1).",
        "Discharged: stays still in hospital when the data were extracted were excluded (Section 2.1.1).",
        "Not metformin-only prediabetes or PCOS: patients with prediabetes or polycystic ovary syndrome (PCOS), no diabetes diagnosis, and metformin "
        "as their only diabetes medication were excluded (Section 2.1.1).",
        'Diabetes phenotype: at least one of the following on or before the admission date. (a) Diagnosis: a condition classified under "Diabetes '
        'mellitus" or "Complication due to diabetes mellitus" in the OMOP vocabulary hierarchy, except diabetes coded in pregnancy, or a source code '
        "in ICD-9-CM 249 or 250 or ICD-10-CM E08–E13; the hierarchy adds related codes outside those categories, such as ICD-9-CM 357.2 (diabetic "
        "neuropathy). (b) Medication: a drug record whose source description contains one of ten antidiabetic drug names (insulin, metformin, "
        "glipizide, glyburide, glimepiride, sitagliptin, empagliflozin, dapagliflozin, liraglutide, or semaglutide), whether prescribed, dispensed or "
        "given in hospital. (c) Laboratory: HbA1c ≥ 6.5% (results in mmol/mol were converted to %; a result without a unit was read as % only up to "
        "20, and results in any other unit were not used).",
        "Verified 30-day follow-up: a readmission within 30 days of discharge, or evidence of continued observation on or after day 30 after discharge: "
        "a later visit, a measurement, a condition record, or a drug exposure (Section 2.1.1). A death is not itself evidence of follow-up, so a stay "
        "followed by death within 30 days, with neither a readmission nor a later record, was excluded.",
        "Study window: an index admission between January 1, 2017 and September 30, 2022.",
        "One randomly drawn stay per patient (primary analysis): every stay that met the criteria above is a candidate index stay, with its own 30-day "
        "outcome and its own history window. For each patient one candidate was drawn uniformly at random (a seeded pseudo-random draw, so the selection "
        "is reproducible), so every patient is one observation and the cohort has no repeated patients."]
    for sentence in ("adults with an inpatient or emergency-to-inpatient stay of at least one day, at least 365 days of prior observation, a diabetes "
                     "diagnosis, antidiabetic medication or HbA1c ≥ 6.5%, discharge alive, and a verified 30-day follow-up window.",
                     "(PCORnet discharge status IP, OMOP concept 8717)", "(PCORnet discharge status SH, still in hospital)",
                     "any inpatient or emergency-to-inpatient stay that starts on days 1 to 30 after discharge",
                     "The last available plausible laboratory measurement recorded between admission and discharge",
                     "where glucose, BUN, creatinine, albumin or hemoglobin was recorded in SI units",
                     "Exposure in the 365 days before discharge to 8 therapeutic classes",
                     f"those of rules version {FEATURE_RULES_VERSION}."):
        assert sentence in md, sentence


def test_the_facts_are_the_ones_the_code_applies():
    r = mr.methods_rules()
    d = {n: p.default for n, p in inspect.signature(cohort.define_study_cohort).parameters.items()}
    dm = r["diabetes"]
    assert (dm["drug_rule"], dm["drug_records"], r["metformin_only_keep_hba1c"]) == (d["diabetes_drug_rule"], d["diabetes_drug_records"], d["metformin_only_keep_hba1c"])
    # the resolver of define_study_cohort itself, with the study's arguments
    resolved = cohort._resolve_death_conventions("readmission", None, r["transfer_concepts"], None, None)
    assert tuple(r["followup_evidence"]) == tuple(resolved[3]) and tuple(r["transfer_concepts"]) == tuple(resolved[1])
    # and the SQL
    dx = cohort._diabetes_diagnosis_sql("concept_ancestor")
    assert f"'^({'|'.join(dm['icd9'])}|" in dx and dm["icd10"][0] in dx and dm["icd10"][-1] in dx and "201820, 442793" in dx and "4058243" in dx
    codes = cohort._DIABETES_SOURCE_CATEGORIES[len(dm["icd9"]):]
    assert [int(c[1:]) for c in codes] == list(range(int(codes[0][1:]), int(codes[-1][1:]) + 1))      # "E08–E13" leaves out no category
    assert "|".join(dm["drug_names"]) in cohort._diabetes_drug_sql("names", (), None, "all")
    assert json.loads(json.dumps(r)) == r                    # goes into the run record as it is


def test_every_argument_of_the_cohort_function_is_accounted_for():
    """A new argument must be stated in the Methods text (DESCRIBED) or be listed as not affecting it (NOT_DESCRIBED)."""
    args = set(inspect.signature(cohort.define_study_cohort).parameters)
    assert args == mr.DESCRIBED | mr.NOT_DESCRIBED and not mr.DESCRIBED & mr.NOT_DESCRIBED
    assert set(PROTOCOL_COHORT_PARAMS) - {"target_outcome"} <= mr.DESCRIBED


def test_the_template_types_no_rule():
    methods = TEMPLATE.split("### 2.1 Cohort", 1)[1].split("### 2.4 ", 1)[0]
    prose = re.sub(r"\{\{.*?\}\}|\{%.*?%\}|\{#.*?#\}", " ", methods, flags=re.S)
    # the feature "prior readmissions in past 12 months" always counts 365 days (extract_protocol_history_features)
    prose = prose.replace("counts all inpatient stays in the 365 days before admission", "")
    for typed in ("365", "249", "E08", "6.5", "9201", "8717", "30 days", "30-day follow", "18 years", "semaglutide", " SH", "status IP", "11 stays"):
        assert typed not in prose, f"{typed!r} is typed into Section 2.1 to 2.3; take it from rules"


@pytest.mark.parametrize("changes, expected, gone", [
    ({"diabetes_drug_rule": "atc_a10"}, "any drug below ATC class A10", "antidiabetic drug names"),
    ({"diabetes_drug_rule": "rxnorm_cuis", "diabetes_rxnorm_cuis": [1, 2, 3], "diabetes_drug_records": "prescribed"},
     "a drug on a prespecified list of 3 RxNorm codes, counting prescriptions only.", "given in hospital"),
    ({"diabetes_drug_records": "prescribed_not_pregnant"}, "leaving out a prescription within 280 days of a pregnancy or birth code", "given in hospital"),
    ({"metformin_only_keep_hba1c": True}, "Patients with an HbA1c ≥ 6.5% at any time were kept.", "This applies also to patients"),
    ({"exclude_metformin_only_prediabetes_pcos": False}, "was metformin were not excluded", "Not metformin-only prediabetes"),
    ({"readmission_estimand": "population"}, "a drug exposure, or a recorded death (Section 2.1.1)", "A death is not itself evidence"),
    ({"followup_evidence": ["observation_period"]}, "does not count as continued observation", "a later visit"),
    ({"require_verified_followup": False}, "Stays were kept whether or not a later record confirmed", "Verified 30-day follow-up:"),
    ({"min_age": 21, "washin_days": 180, "min_los_days": 2}, "patients aged at least 21 years with an inpatient or emergency-to-inpatient stay of at least two days, "
     "at least 180 days of prior observation", "at least 18 years"),
    ({"visit_type": [9201], "outcome_visit_type": "inpatient_only"}, "the outcome is any inpatient stay that starts", "(262)"),
    ({"transfer_discharge_concept_ids": None, "still_in_hospital_status": None}, "Discharge alive:", "Not transferred:"),
    ({"merge_episodes_days": 1}, "within 1 days were first merged", "merged into two"),
])
def test_the_text_follows_the_run(text, changes, expected, gone):
    md = text(**changes)
    assert expected in md and gone not in md


def test_the_text_follows_a_constant_in_the_code(text, monkeypatch):
    monkeypatch.setattr(cohort, "_HBA1C_DIABETES_PERCENT", 7.0)
    monkeypatch.setattr(cohort, "_DIABETES_DRUG_NAMES_RE", "(insulin|metformin)")
    md = text()
    assert "HbA1c ≥ 7.0%" in md and "HbA1c ≥ 6.5" not in md and "one of two antidiabetic drug names (insulin or metformin)" in md


def test_an_older_run_is_described_with_its_own_rules(text):
    paper = text("0.37.2")
    assert "or a condition on the package's fixed list of OMOP concepts" in paper and "vocabulary hierarchy, except diabetes" not in paper
    assert "(c) Laboratory: HbA1c ≥ 6.5%." in paper and "rules version" not in paper
    assert "A death is not itself evidence of follow-up" in paper          # the rule is the same in every release
    assert "mmol/mol were converted" in text("0.52.0") and "fixed list of OMOP concepts" in text("0.52.0")
    # a record that holds its rules is described from them, whichever package renders it
    held = mr.methods_rules({**PROTOCOL_COHORT_PARAMS, "min_age": 40})
    assert "at least 40 years at admission" in text("9.0.0", record={"methods_rules": held})


def test_a_drug_list_file_is_not_named_in_the_record(tmp_path):
    f = tmp_path / "some_site_codes.txt"
    f.write_text("6809\n", encoding="utf-8")
    r = mr.methods_rules({**PROTOCOL_COHORT_PARAMS, "diabetes_drug_rule": "rxnorm_cuis", "diabetes_rxnorm_cuis": str(f)})
    assert "some_site" not in json.dumps(r) and r["diabetes"]["n_drug_codes"] is None


def test_the_figure_step_names_the_whole_rule():
    for src in (ROOT / "R" / "cohort.R", ROOT / "python" / "omop_etl" / "cohort.py"):
        steps = re.findall(r'"(eDERRI diabetes phenotype [^"]*)"', src.read_text(encoding="utf-8"))
        assert steps and all("diabetes diagnosis" in s and "ICD" not in s for s in steps), src.name


def test_model_settings_spelled_out_in_the_text():
    """What the study run gives no option for is still typed in Sections 2.2 to 2.5 and Appendix A; it must match the code."""
    from omop_etl import study_report as sr
    from omop_etl.benchmark_features import EDERRI_MEDICATION_SPECS
    from omop_etl.manuscript_tables import INDICATOR_MERGE_TOLERANCE

    for fn in (sr.study_folds, sr.tune_models, sr.oof_predictions):
        assert inspect.signature(fn).parameters["n_splits"].default == 5
    assert "5-fold stratified cross-validation" in TEMPLATE and "five mutually exclusive folds" in TEMPLATE
    assert inspect.signature(sr.classification_metrics).parameters["threshold"].default == 0.5 and "default 0.50 decision threshold" in TEMPLATE
    assert INDICATOR_MERGE_TOLERANCE == 0.02 and "fewer than 2% of the stays" in TEMPLATE
    with open(ROOT / "inst" / "extdata" / "comorbidity" / "elixhauser_codes_ederri.csv", encoding="utf-8") as fh:
        domains = {row["domain"] for row in csv.DictReader(line for line in fh if not line.startswith("#"))}
    assert len(domains) == 31 and "31 Elixhauser comorbidity domains" in TEMPLATE
    classes = {"biguanides": "Biguanides", "insulins": "Insulins", "sulfonylureas": "Sulfonylureas", "raas": "RAAS Inhibitors",
               "antihypertensives": "Other Antihypertensives (ATC C02", "beta_blockers": "Beta Blockers",
               "systemic_corticosteroids": "Systemic Corticosteroids", "lipid_modifying": "Lipid Modifying Agents (ATC C10"}
    assert set(EDERRI_MEDICATION_SPECS) == set(classes) and all(c in TEMPLATE for c in classes.values())
    grid = sr.default_model_grid(42, n_jobs=1)
    forest, boosted = (grid[m][1][0][1]() for m in ("Random Forest", "HistGBM"))
    assert (forest.criterion, forest.class_weight, forest.max_features) == ("gini", None, "sqrt")
    assert (boosted.early_stopping, boosted.validation_fraction) == ("auto", 0.1)
