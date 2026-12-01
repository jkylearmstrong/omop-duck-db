"""0.37.0: the final run's decisions. Last in-stay laboratory value only, the four acute labs dropped (Dr. Rubin), one prior inpatient
count and no raw concept ids in the model matrix (Kyle's items 16 and 17). All data are synthetic."""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))
from omop_etl.study_report import drop_model_duplicates, encode_concept_ids, prepare_model_matrix  # noqa: E402
from omop_etl.study_run import ACUTE_LABS, STUDY_PRESETS, apply_lab_decisions, resolve_decisions  # noqa: E402


def _frame() -> pd.DataFrame:
    return pd.DataFrame({
        "readmitted_30d": [0, 1, 0, 1], "person_id": [1, 2, 3, 4],
        "race_concept_id": [8527, 8516, 0, 8527], "ethnicity_concept_id": [38003563, 0, 0, 38003564],
        "visit_concept_id": [9201, 262, 9201, 9201], "discharged_to_concept_id": [8536, 8863, 8536, 8536],
        "prior_ip_count": [0, 1, 2, np.nan], "readmission_count_twelve_months": [0, 1, 2, np.nan],
        "lab_bun": [10.0, 20.0, 30.0, 40.0], "lab_bun_last": [11.0, 21.0, 31.0, np.nan],
        "lab_lactate": [1.0, 2.0, 3.0, 4.0], "lab_lactate_last": [1.5, 2.5, 3.5, 4.5],
        "lab_troponin_i": [0.01] * 4, "lab_pco2": [40.0] * 4, "lab_po2": [90.0] * 4, "vital_systolic_bp": [120.0, 130, 140, 150]})


def test_presets():
    assert STUDY_PRESETS["package"]["last_lab_values"] == "only" and STUDY_PRESETS["package"]["acute_labs"] == "drop"
    assert STUDY_PRESETS["delivered_2026_11_11"]["last_lab_values"] == "drop"
    assert resolve_decisions("package", last_lab_values="drop", acute_labs="keep")["acute_labs"] == "keep"


def test_last_value_replaces_the_mean_and_acute_labs_go():
    d = apply_lab_decisions(_frame(), resolve_decisions("package"))
    assert d["lab_bun"].tolist()[:3] == [11.0, 21.0, 31.0] and np.isnan(d["lab_bun"].iloc[3])  # never the mean beside it
    assert not [c for c in d.columns if c.endswith("_last")]
    assert not set(ACUTE_LABS) & set(d.columns)
    assert d["vital_systolic_bp"].tolist() == [120.0, 130, 140, 150]  # vital signs stay stay means
    kept = apply_lab_decisions(_frame(), resolve_decisions("package", last_lab_values="drop", acute_labs="keep"))
    assert kept["lab_bun"].tolist() == [10.0, 20.0, 30.0, 40.0] and "lab_lactate" in kept and "lab_lactate_last" not in kept


def test_model_matrix_has_indicators_not_concept_ids_and_one_ip_count():
    X, _ = prepare_model_matrix(apply_lab_decisions(_frame(), resolve_decisions("package")))
    assert not [c for c in X.columns if c.endswith("_concept_id")]
    assert X["race_black"].tolist() == [0, 1, 0, 0] and X["race_other"].tolist() == [0, 0, 1, 0]
    assert X["hispanic"].tolist() == [1, 0, 0, 0] and X["index_ed_admission"].tolist() == [0, 1, 0, 0]
    assert "prior_ip_count" not in X and "readmission_count_twelve_months" in X
    assert X.attrs["model_duplicates_dropped"] == ["prior_ip_count"]


def test_counts_that_differ_are_both_kept_and_one_visit_type_adds_nothing():
    f = _frame().assign(prior_ip_count=[0, 1, 3, np.nan], visit_concept_id=9201)
    assert "prior_ip_count" in drop_model_duplicates(f)
    assert "index_ed_admission" not in encode_concept_ids(f.drop(columns=["readmitted_30d"]))


def test_template_text_follows_the_lab_decision():
    from omop_etl.manuscript_text import template_dir

    t = (template_dir("0.37.0") / "manuscript.md.j2").read_text(encoding="utf-8")
    assert template_dir("0.37.0").name == "v0.37.0"
    assert 'set last_labs = decisions.last_lab_values == "only"' in t
    assert "Last Value in the Index Stay" in t and "last available" in t
    assert "features.duplicate_ip_count" in t


def test_kept_count_is_defined_and_live_render_gets_the_hemoglobin_flag():
    # Kyle's 0.37.0 review: with prior_ip_count dropped, Section 2.2 must say what the kept
    # "Prior Readmissions in Past 12 Months" feature counts; and run_study's live render must
    # pass hemoglobin_from_hematocrit (it was only in the run record written afterwards)
    import inspect

    import jinja2

    from omop_etl import study_run
    from omop_etl.manuscript_text import template_dir

    line = next(x for x in (template_dir("0.37.0") / "manuscript.md.j2").read_text(encoding="utf-8").splitlines()
                if x.startswith("- Historical Healthcare Utilization"))
    ref = {"lr": "Table 4", "shap": "Figure 2"}
    one = jinja2.Template(line).render(features={"duplicate_ip_count": False}, ref=ref)
    both = jinja2.Template(line).render(features={"duplicate_ip_count": True}, ref=ref)
    assert "labelled prior readmissions in past 12 months in Table 4 and Figure 2" in one
    assert "not only 30-day readmissions" in one and "the same count as prior inpatient stays" not in one
    assert "the same count as prior inpatient stays" in both and "in Table 4 and Figure 2" not in both
    src = inspect.getsource(study_run.run_study)
    live = src[src.index("render_manuscript_document("):src.index("summary=res.get(\"summary\")")]
    assert '"hemoglobin_from_hematocrit": hgb_from_hct' in live
