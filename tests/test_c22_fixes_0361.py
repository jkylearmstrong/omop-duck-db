"""0.36.1: the review of run C22 before Dr. Rubin's review (2026-12-01). Workbook numbering, single rounding, the zero-rerun
workbook upgrade and the new release checks."""
from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from omop_etl import manuscript_tables as mt  # noqa: E402
from omop_etl.manuscript_checks import final_draft_checks, workbook_checks  # noqa: E402
from test_manuscript_tables import make_features  # noqa: E402

def _tables():
    perf = pd.DataFrame({"Model": ["Random Forest", "Logistic Regression"], "AUC-ROC (95% CI)": ["0.7218 (0.7180–0.7255)", "0.7226 (0.7190–0.7262)"],
                         "Sensitivity": ["0.525", "0.625"], "Specificity": ["0.780", "0.701"], "F1": ["0.305", "0.296"], "Brier": ["0.182", "0.210"]})
    tun = pd.DataFrame({"Model": ["Random Forest"] * 3 + ["Logistic Regression"] * 3,
                        "Selection": ["Fixed (benchmark)", "Tuned for AUC-ROC", "Tuned for F1"] * 2,
                        "Configuration": ["depth 12"] * 3 + ["C=1", "C=0.01", "C=0.01"],
                        "AUC-ROC": ["0.722"] * 3 + ["0.723"] * 3, "Sensitivity": ["0.525"] * 3 + ["0.625"] * 3,
                        "Specificity": ["0.780"] * 3 + ["0.701"] * 3, "F1": ["0.305"] * 3 + ["0.296"] * 3, "Brier": ["0.182"] * 3 + ["0.210"] * 3})
    grid = pd.DataFrame({"Model": ["Random Forest", "Logistic Regression", "Logistic Regression"],
                         "Configuration": ["depth 12 (benchmark)", "C=1 (benchmark)", "C=0.01"], "AUC": [0.722, 0.723, 0.723],
                         "F1": [0.305, 0.296, 0.296], "Sensitivity": [0.525, 0.625, 0.625], "Specificity": [0.78, 0.701, 0.701],
                         "Brier": [0.182, 0.21, 0.21], "auc_raw": [0.72185, 0.72254, 0.72257], "f1_raw": [0.30540, 0.29584, 0.29590]})
    return {"Model_Performance": perf, "Tuning_AUC_vs_F1": tun, "Tuning_All_Configs": grid}


@pytest.fixture(scope="module")
def workbook(tmp_path_factory):
    p = tmp_path_factory.mktemp("wb") / "Study_Manuscript_Tables.xlsx"
    return mt.manuscript_workbook(make_features(n=1500, seed=5), _tables(), p, check_bootstrap_intervals=False)


def test_sheets_carry_the_printed_numbers_and_read_back_internally(workbook):
    import openpyxl

    names = openpyxl.load_workbook(workbook["path"]).sheetnames
    assert names[:3] == ["Manifest & Index", "Table 1 - Descriptive", "Table 2 - Model Performance"]
    assert names[-1] == "Ref - Tuning AUC vs F1" and "Table 3 - Tuning AUC vs F1" not in names
    assert mt.printed_sheet(workbook["path"], "Table 6 - Multivariable LR") == "Table 3 - Multivariable LR"  # numbered among the sheets present
    internal = mt.read_internal_sheets(workbook["path"])
    assert "Table 3 - Tuning AUC vs F1" in internal and str(internal["Table 3 - Tuning AUC vs F1"].iat[0, 0]).startswith("Table 3:")
    assert mt.internal_sheet_name("Table 3 - Cross-Site LOSO") == "Table 5 - Cross-Site LOSO"


def test_table2_rounds_once_half_up_and_matches_the_grid(workbook):
    t2 = workbook["sheets"]["Table 2 - Model Performance"].set_index("Model")
    assert t2.loc["Random Forest", "F1"] == "0.31" and t2.loc["Logistic Regression", "Sensitivity"] == "0.63"  # C22: 0.30, 0.62
    assert mt.round_metric_text("0.7218 (0.7180–0.7255)") == "0.72 (0.72–0.73)" and mt.round_metric_text(0.305) == 0.31
    checks = {c["check"]: c for c in workbook_checks(workbook["path"])}
    assert checks["Table 2 matches Table S4"]["ok"], checks
    grid = workbook["sheets"]["Table S4 - All Tuning Grid"]
    assert grid["Configuration"].str.contains("(fixed baseline)", regex=False).sum() == 2 and not grid["Configuration"].str.contains("benchmark").any()


def test_upgrade_brings_a_c22_workbook_to_the_new_layout(workbook, tmp_path):
    import openpyxl

    book = openpyxl.load_workbook(workbook["path"])
    for name in book.sheetnames:  # write the 0.35.3 layout: delivered numbering, old labels, double-rounded Table 2
        book[name].title = mt.internal_sheet_name(name)
    t2 = book["Table 2 - Model Performance"]
    t2["A1"] = t2["A1"].value.replace("Stratified CV", "Grouped CV")
    for row in t2.iter_rows(min_row=4):
        if row[0].value == "Random Forest":
            row[4].value = "0.30"
        if row[0].value == "Logistic Regression":
            row[2].value = "0.62"
    s4 = book["Table S4 - All Tuning Grid"]
    for row in s4.iter_rows(min_row=4):
        if isinstance(row[1].value, str):
            row[1].value = row[1].value.replace("(fixed baseline)", "(benchmark)")
    old_path = tmp_path / "old.xlsx"
    book.save(old_path)
    assert not {c["check"]: c["ok"] for c in workbook_checks(old_path)}["Table 2 matches Table S4"]
    res = mt.upgrade_manuscript_workbook(old_path, tmp_path / "new.xlsx")
    assert "Table 2 Random Forest F1: 0.30 -> 0.31" in res["changes"] and "Table 2 Logistic Regression Sensitivity: 0.62 -> 0.63" in res["changes"]
    assert "Table 2 title: Grouped CV -> Stratified CV" in res["changes"]
    assert res["ambiguous"] == ["Random Forest Sensitivity (0.525)", "Logistic Regression Sensitivity (0.625)"]
    assert openpyxl.load_workbook(res["path"]).sheetnames == openpyxl.load_workbook(workbook["path"]).sheetnames
    assert all(c["ok"] for c in workbook_checks(res["path"])), workbook_checks(res["path"])
    again = mt.upgrade_manuscript_workbook(res["path"], tmp_path / "again.xlsx")  # idempotent
    assert again["changes"] == []


def test_medication_labels_name_their_atc_classes():
    assert mt.feature_label("med_lipid_modifying") == "Medication: Lipid Modifying Agents (ATC C10)"
    assert mt.feature_label("med_antihypertensives") == "Medication: Other Antihypertensives (ATC C02)"
    assert set(mt.LABEL_FIXES_0361.values()) == {mt.feature_label("med_lipid_modifying"), mt.feature_label("med_antihypertensives")}


def test_final_draft_checks_catch_a_phi_clash_and_uncited_supplement(tmp_path):
    pytest.importorskip("pypdf")
    import test_manuscript_fixes_0337 as t37

    text = ["A title", "approved under a waiver for de-identified electronic health record data.",
            "These data contain protected health information.", "Table S1: Something", "Table 4: LR", "Adjusted OR (95% CI)*"]
    res = {c["check"]: c for c in final_draft_checks(t37.text_pdf(tmp_path / "x.pdf", text))}
    assert not res["data not called both de-identified and PHI"]["ok"]
    assert not res["every supplementary table cited in the text"]["ok"]


def test_kyle_nits_on_pr114(workbook, tmp_path):
    from omop_etl.manuscript_text import full_manuscript_markdown
    from omop_etl.manuscript_report import read_workbook_tables
    from omop_etl.study_report import _excluded_text

    # Figure 1: a step named as a negation excludes the condition itself, not "did not meet No ..."
    assert _excluded_text("No in-hospital death at index stay") == "Excluded: in-hospital death at index stay"
    assert _excluded_text("Not transferred to another acute-care hospital") == "Excluded: transferred to another acute-care hospital"
    assert _excluded_text("Age >= 18 years at index") == "Excluded: did not meet Age >= 18 years at index"
    # the tuning comparison calls the fixed configuration the baseline too
    tun = workbook["sheets"]["Table 3 - Tuning AUC vs F1"]
    assert "Fixed baseline" in set(tun["Selection"]) and not tun["Selection"].str.contains("benchmark").any()
    # the text names the delivered workbook file, and the observation-period cap call is code (no curly quotes)
    md = full_manuscript_markdown(read_workbook_tables(workbook["path"]), [], workbook=workbook["path"],
                                  run={"n_sites": 3, "observation_period_cap": {"cap": "2022-12-31"}},
                                  workbook_name="Study_Manuscript_Tables_C361.xlsx")["markdown"]
    assert "(Study_Manuscript_Tables_C361.xlsx)" in md
    assert '(`run_study(observation_period_cap="2022-12-31")`)' in md


def test_final_gate_needs_the_review_board_protocol_number(tmp_path):
    pytest.importorskip("pypdf")
    import test_manuscript_fixes_0337 as t37
    from omop_etl.manuscript_checks import review_board_check

    generic = ["A title", "5 Ethical Approval & IRB Compliance", "This study was reviewed and approved by the institutional review board of",
               "the coordinating institution. The protocol number is held by the study team.", "6 Data & Code Availability"]
    named = ["A title", "5 Ethical Approval & IRB Compliance", "Approved by the review board of the study team (IRB Protocol #12345)",
             "under a waiver of informed consent.", "6 Data & Code Availability"]
    assert not review_board_check(t37.text_pdf(tmp_path / "g.pdf", generic))["ok"]
    assert review_board_check(t37.text_pdf(tmp_path / "n.pdf", named))["ok"]


def test_kyle_standards_checks_ported(workbook, tmp_path):
    """Kyle's standards checker (2026-12-01): review-board fallback, Table 1/2/3 decimals, Missing / Unknown last in its block,
    curly quotes in a printed call, Typst markup in the Word file."""
    pytest.importorskip("pypdf")
    import zipfile

    import test_manuscript_fixes_0337 as t37
    from omop_etl.manuscript_checks import docx_checks

    bad = ["A title", "The protocol number is held by the study team.", "Table 1: Cohort", "Age (years) 61.25 +/- 14.10 (12.34%)",
           "Table 2: Models", "AUC-ROC 0.722 F1 0.31 x", "Table 3: LOSO", "Site A 0.70 F1 0.301 x", "3.4 Multivariable"]
    res = {c["check"]: c for c in final_draft_checks(t37.text_pdf(tmp_path / "bad.pdf", bad))}
    assert not res["review-board statement is not the generic fallback"]["ok"]
    assert not res["Table 1 % and mean ± SD to 1 decimal"]["ok"]
    assert "Table 2 0.722" in res["Tables 2 and 3 metrics to 2 decimals"]["detail"]
    assert "Table 3 0.301" in res["Tables 2 and 3 metrics to 2 decimals"]["detail"]
    good = ["A title", "Approved (IRB Protocol #12345).", "Table 1: Cohort", "Age (years) 61.3 +/- 14.1 (12.3%)",
            "Table 2: Models", "AUC-ROC 0.72 F1 0.31", "Table 3: LOSO", "Site A 0.70 F1 0.30", "3.4 Multivariable"]
    res = {c["check"]: c for c in final_draft_checks(t37.text_pdf(tmp_path / "good.pdf", good))}
    for name in ("review-board statement is not the generic fallback", "Table 1 % and mean ± SD to 1 decimal",
                 "Tables 2 and 3 metrics to 2 decimals", "no curly quotes in printed calls"):
        assert res[name]["ok"], (name, res[name])
    # the real workbook keeps Missing / Unknown last; moving it up fails
    wb = {c["check"]: c for c in workbook_checks(workbook["path"])}
    assert wb["Table 1 Missing / Unknown last in each block"]["ok"]
    import openpyxl

    book = openpyxl.load_workbook(workbook["path"])
    ws = book[next(n for n in book.sheetnames if n.startswith("Table 1 "))]
    rows = [r for r in range(4, ws.max_row + 1) if str(ws.cell(r, 1).value or "").startswith("Race:")]
    last = rows[-1]
    assert str(ws.cell(last, 1).value).endswith("Unknown")
    for c in range(1, ws.max_column + 1):  # swap the last two Race rows
        ws.cell(last, c).value, ws.cell(last - 1, c).value = ws.cell(last - 1, c).value, ws.cell(last, c).value
    moved = tmp_path / "moved.xlsx"
    book.save(moved)
    wb = {c["check"]: c for c in workbook_checks(moved)}
    assert not wb["Table 1 Missing / Unknown last in each block"]["ok"] and "Race" in wb["Table 1 Missing / Unknown last in each block"]["detail"]
    # the Word file: the generic review-board wording and raw Typst markup fail
    d = tmp_path / "x.docx"
    with zipfile.ZipFile(d, "w") as z:
        z.writestr("word/document.xml", '<w:document xmlns:w="x"><w:body><w:p><w:r><w:t>A title</w:t></w:r></w:p><w:p><w:r><w:t>'
                   'Reviewed by the institutional review board of the coordinating institution.</w:t></w:r></w:p><w:p><w:r><w:t>'
                   '#figure(image("f.png"))</w:t></w:r></w:p></w:body></w:document>')
    res = {c["check"]: c for c in docx_checks(d, title="A title")}
    assert not res["DOCX review-board statement is not the generic fallback"]["ok"]
    assert not res["DOCX has no raw Typst markup"]["ok"]


def test_suffix_labels_every_delivered_file(workbook, tmp_path):
    """Kyle (2026-12-01): a C361 deliverable shows no file under the earlier run's label; --suffix copies every file and adds a
    provenance note naming the release that fitted the models."""
    import importlib.util
    import json
    import shutil

    spec = importlib.util.spec_from_file_location("umw", Path(__file__).resolve().parents[1] / "scripts" / "upgrade_manuscript_workbook.py")
    umw = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(umw)
    run = tmp_path / "run"
    run.mkdir()
    shutil.copy2(workbook["path"], run / "Study_Manuscript_Tables.xlsx")
    (run / "Study_run.json").write_text(json.dumps({"environment": {"omop-duck-db": "0.35.3"}}), encoding="utf-8")
    (run / "Study_BMI_by_Age.csv").write_text("BMI,N\n", encoding="utf-8")
    out = tmp_path / "out"
    assert umw.main(["--src", str(run / "Study_Manuscript_Tables.xlsx"), "--out", str(out), "--no-render", "--suffix", "C361"]) == 0
    names = {f.name for f in out.iterdir()}
    for base in ("Study_Manuscript_Tables_C361.xlsx", "Study_run_C361.json", "Study_BMI_by_Age_C361.csv", "Study_Provenance_C361.txt"):
        assert base in names, names
    assert "0.35.3" in (out / "Study_Provenance_C361.txt").read_text(encoding="utf-8")
