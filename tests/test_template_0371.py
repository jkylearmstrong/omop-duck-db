"""0.37.1: Section 3.1 keeps its "and" when laboratory values are the last in-stay value (Kyle's review of C370)."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))


def _section_31_sentence(version: str) -> str:
    from omop_etl.manuscript_text import template_dir

    t = (template_dir(version) / "manuscript.md.j2").read_text(encoding="utf-8")
    start = t.index("Each value describes the index admission:")
    return t[start:t.index("the same values the models", start)]


def _render(version: str, last_labs: bool) -> str:
    import jinja2

    return jinja2.Template(_section_31_sentence(version)).render(last_labs=last_labs, bmi_fill=None)


def test_package_picks_the_v0371_template():
    import omop_etl
    from omop_etl.manuscript_text import template_dir

    assert omop_etl.__version__ in ("0.37.1", "0.37.2", "0.37.3", "0.38.0", "0.39.0", "0.39.1", "0.39.2", "0.40.0", "0.41.0", "0.42.0", "0.43.0", "0.43.1", "0.44.0", "0.45.0", "0.46.0", "0.46.1", "0.47.0", "0.48.0", "0.49.0", "0.50.0", "0.51.0", "0.52.0", "0.53.0", "0.53.1", "0.54.0")
    assert template_dir("0.37.1").name == "v0.37.1"
    assert template_dir("0.37.0").name == "v0.37.0"  # the released template is kept as it was


def test_last_value_run_reads_blood_pressure_and_bmi():
    text = _render("0.37.1", last_labs=True)
    assert "blood pressure and BMI are the mean" in text
    assert "blood pressure, BMI are" not in text
    assert "laboratory values are the last available plausible value" in text


def test_mean_lab_run_reads_as_before():
    text = _render("0.37.1", last_labs=False)
    assert "blood pressure, BMI and laboratory values are the mean" in text
    assert "last available" not in text


def test_v0370_had_the_missing_and():
    # documents the C370 wording that 0.37.1 fixes
    assert "blood pressure, BMI are the mean" in _render("0.37.0", last_labs=True)


def test_rerender_skips_figures_labelled_by_an_earlier_suffix(tmp_path):
    # re-rendering a C370 folder (which holds <name>.png and its <name>_C370.png copy) as C371 delivered <name>_C370_C371.png
    import importlib.util

    spec = importlib.util.spec_from_file_location("upgrade_script", Path(__file__).resolve().parents[1] / "scripts" / "upgrade_manuscript_workbook.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    for n in ("Study_Figure1_Cohort_Flowchart", "Study_Figure1_Cohort_Flowchart_C370", "Study_Figure_SHAP_4Panel",
              "Study_Figure_SHAP_4Panel_C370", "Study_Figure_SHAP_XGBoost", "Other_Figure"):
        (tmp_path / f"{n}.png").write_bytes(b"png")
    names = [f.name for f in mod.run_figures(tmp_path, "Study")]
    assert names == ["Study_Figure1_Cohort_Flowchart.png", "Study_Figure_SHAP_4Panel.png", "Study_Figure_SHAP_XGBoost.png"]
