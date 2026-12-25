"""The study's headline numbers do not move unnoticed: patients, 30-day readmission, AUROC per model, main odds ratios.

Two stored files, both totals only:

* ``tests/golden/synthetic_headline.json``: a made-up three-site study (tests/_headline_study.py), run here from raw PCORnet files
  to the workbook with the paper's settings. A change in code or defaults that moves it fails. If the change is meant, say so in NEWS.md and
  regenerate the file: ``OMOP_HEADLINE_UPDATE=1 pytest tests/test_headline_numbers.py``.
* ``validation/fixtures/c372_headline.json``: C372, the paper of record. Its data are not in the repository, so CI can only test that
  the check works; ``scripts/validation/check_headline_numbers.py`` compares a real run with it where the site databases are."""
from __future__ import annotations

import copy
import importlib.util
import inspect
import json
import os
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "python"), str(ROOT / "tests"), str(ROOT / "scripts" / "validation")]

import _headline_study as study  # noqa: E402
from check_headline_numbers import C372, compare_headline, main, read_headline  # noqa: E402

GOLDEN = ROOT / "tests" / "golden" / "synthetic_headline.json"
TERMS = ("Prior Inpatient / Obs / ED Count", "Discharge Status: Against Medical Advice", "Albumin", "Metastatic Cancer", "Congestive Heart Failure")
# The tree models differ a little between library versions; the cohort, its outcome and the regressions do not.
TOLERANCES = {"readmission_points": 0.0, "auroc": {"default": 0.03, "Logistic Regression": 0.003}, "odds_ratio_relative": 0.02}


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    for lib in ("sklearn", "openpyxl", "statsmodels"):
        pytest.importorskip(lib)
    root = tmp_path_factory.mktemp("headline")
    study.build_sites(root)
    return root


def _expected(path: Path) -> dict:
    d = json.loads(path.read_text(encoding="utf-8"))
    if path == GOLDEN and importlib.util.find_spec("xgboost") is None:
        d["auroc"].pop("XGBoost")                         # the study leaves the model out when the library is missing
    return d


def test_synthetic_study_keeps_its_headline_numbers(built):
    out = study.run(built)
    got = read_headline(out / "Study_Manuscript_Tables.xlsx")
    if os.environ.get("OMOP_HEADLINE_UPDATE") == "1":
        new = {"label": "Synthetic study", "_about": "Made-up data from tests/_headline_study.py; regenerate with OMOP_HEADLINE_UPDATE=1.", **got,
               "odds_ratios": {t: got["odds_ratios"][t] for t in TERMS}, "tolerances": TOLERANCES}
        assert "XGBoost" in got["auroc"], "install xgboost before regenerating"
        text = re.sub(r"\[\s+([\d.]+),\s+([\d.]+),\s+([\d.]+)\s+\]", r"[\1, \2, \3]", json.dumps(new, indent=1, ensure_ascii=False))
        GOLDEN.write_text(text + "\n", encoding="utf-8")
    from omop_etl.manuscript_rules import methods_rules

    record = json.loads((out / "Study_run.json").read_text(encoding="utf-8"))
    assert record["methods_rules"] == json.loads(json.dumps(methods_rules()))        # what the Methods text is filled from
    moved = [r for r in compare_headline(got, _expected(GOLDEN)) if not r["ok"]]
    assert not moved, "headline numbers moved; if this is meant, explain it in NEWS.md and regenerate the file:\n" + "\n".join(map(str, moved))


def test_a_changed_diabetes_rule_is_caught(built):
    from omop_etl.study_run import PROTOCOL_COHORT_PARAMS

    out = study.run(built, "by_code", cohort_params={**PROTOCOL_COHORT_PARAMS, "diabetes_drug_rule": "atc_a10"})
    moved = {r["item"] for r in compare_headline(read_headline(out / "Study_Manuscript_Tables.xlsx"), _expected(GOLDEN)) if not r["ok"]}
    assert "Patients" in moved


@pytest.mark.parametrize("path", [C372, GOLDEN], ids=["C372", "synthetic"])
def test_each_stored_number_is_checked(path):
    want = json.loads(path.read_text(encoding="utf-8"))
    assert len(want["auroc"]) == 4 and len(want["odds_ratios"]) >= 5
    n_items = 2 + len(want["auroc"]) + len(want["odds_ratios"])
    same = compare_headline(want, want)
    assert len(same) == n_items and all(r["ok"] for r in same)

    def moved(change):
        got = copy.deepcopy(want)
        change(got)
        return [r["item"] for r in compare_headline(got, want) if not r["ok"]]

    assert moved(lambda d: d.update(patients=d["patients"] + 1)) == ["Patients"]
    assert moved(lambda d: d.update(readmission_pct=d["readmission_pct"] + 0.1)) == ["30-day readmission, %"]
    for m in want["auroc"]:
        lim = want["tolerances"]["auroc"].get(m, want["tolerances"]["auroc"]["default"])
        assert moved(lambda d: d["auroc"].update({m: d["auroc"][m] - lim - 0.001})) == [f"AUROC, {m}"]
        assert moved(lambda d: d["auroc"].update({m: d["auroc"][m] + lim})) == []
        assert moved(lambda d: d["auroc"].pop(m)) == [f"AUROC, {m}"]
    for t, (ratio, low, high) in want["odds_ratios"].items():
        assert moved(lambda d: d["odds_ratios"].update({t: [ratio * 1.06, low, high]})) == [f"Odds ratio, {t}"]
        assert moved(lambda d: d["odds_ratios"].update({t: [ratio, 0.9, 1.1]})) == [f"Odds ratio, {t}"]          # the interval now includes 1
        assert moved(lambda d: d["odds_ratios"].pop(t)) == [f"Odds ratio, {t}"]


def test_c372_file_holds_the_published_totals_and_no_site():
    text = C372.read_text(encoding="utf-8")
    d = json.loads(text)
    assert (d["patients"], round(d["readmission_pct"], 1)) == (225506, 10.3)
    assert {m: round(v, 2) for m, v in d["auroc"].items()} == {"HistGBM": 0.73, "XGBoost": 0.73, "Random Forest": 0.72, "Logistic Regression": 0.72}
    assert set(d) == {"label", "_about", "patients", "readmission_pct", "auroc", "odds_ratios", "tolerances"}
    assert not re.search(r"\bSite [A-Z]\b", text)


def test_command_line_exit_codes(tmp_path, capsys):
    openpyxl = pytest.importorskip("openpyxl")
    want = json.loads(C372.read_text(encoding="utf-8"))

    def workbook(patients):
        book = openpyxl.Workbook()
        t1, auc, ors = book.active, book.create_sheet("Ref - Tuning AUC vs F1"), book.create_sheet("Table 4 - Multivariable LR")
        t1.title = "Table 1 - Descriptive"
        readmitted = round(patients * want["readmission_pct"] / 100)
        t1.append(["# Unique Patients", f"{patients} Unique Patients", f"{readmitted} Unique Patients", f"{patients - readmitted} Unique Patients"])
        for m, v in want["auroc"].items():
            auc.append([m, "Fixed baseline", "x", 0.5])
            auc.append([m, "Tuned for F1", "x", v])
        for t, (r, lo, hi) in want["odds_ratios"].items():
            ors.append([t, "Yes vs. no", f"{r:.2f} ({lo:.2f}–{hi:.2f})"])
        book.save(tmp_path / "w.xlsx")
        return ["--workbook", str(tmp_path / "w.xlsx")]

    assert main(workbook(225506)) == 0 and "C372: 20 of 20 headline numbers hold" in capsys.readouterr().out
    assert main(workbook(225738)) == 1 and "MOVED  Patients: expected 225506, got 225738" in capsys.readouterr().out


# ------------------------------------------------------------------ the diabetes rule is stated with every release
#: The defaults NEWS.md states under "Diabetes rule in this release", as ``name = value``.
RULE = {"diabetes_drug_rule": "names", "diabetes_drug_records": "all", "metformin_only_keep_hba1c": False}


def test_the_diabetes_rule_defaults_are_the_same_in_python_and_r():
    from omop_etl import cohort
    from omop_etl.study_run import PROTOCOL_COHORT_PARAMS

    r_source = (ROOT / "R" / "cohort.R").read_text(encoding="utf-8")
    for fn in ("define_study_cohort", "build_ederri_diabetes_cohort"):
        py = inspect.signature(getattr(cohort, fn)).parameters
        r_args = re.search(rf"(?ms)^{fn} <- function\((.*?)\) \{{", r_source)[1]
        for name, value in RULE.items():
            assert py[name].default == value, (fn, name)
            assert re.search(rf"\b{name} = {_shown(value)}(,|\s|$)", r_args), (fn, name)
    assert PROTOCOL_COHORT_PARAMS["require_diabetes"] is True and PROTOCOL_COHORT_PARAMS["exclude_metformin_only_prediabetes_pcos"] is True
    assert not set(RULE) & set(PROTOCOL_COHORT_PARAMS)         # the study takes the defaults


def _shown(value: object) -> str:
    return f'"{value}"' if isinstance(value, str) else str(value).upper()


@pytest.mark.skipif(not (ROOT / "NEWS.md").exists(), reason="NEWS.md is not in the Docker build context (.dockerignore)")
def test_news_states_the_diabetes_rule():
    sections = re.split(r"(?m)^# omopduckdb ", (ROOT / "NEWS.md").read_text(encoding="utf-8"))[1:]
    with_rule = [x for x in sections if "\n## Diabetes rule in this release\n" in x]
    # a release must state the rule itself; between releases the last statement holds until a default changes
    assert with_rule and (sections[0].startswith("(development version)") or with_rule[0] is sections[0]), \
        "the newest release in NEWS.md must state the diabetes rule (CONTRIBUTING.md, Releases)"
    stated = with_rule[0].split("\n## Diabetes rule in this release\n", 1)[1].split("\n## ", 1)[0]
    for name, value in RULE.items():
        assert f"`{name} = {_shown(value)}`" in stated, f"NEWS.md does not state {name} = {_shown(value)}"
