"""0.37.1: Kyle's review of C370. Section 3.1 wording (template v0.37.1); the run's privacy scan excuses the review-board statement
and affiliations only; every run writes the BMI-by-age table; the run record names its model columns and the release gate checks
them."""
from __future__ import annotations

import json
import sys
import zipfile
from pathlib import Path

import jinja2
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))

from omop_etl.manuscript_checks import model_feature_problems, run_record_checks  # noqa: E402
from omop_etl.manuscript_text import template_dir  # noqa: E402
from omop_etl.run_privacy import scan_files  # noqa: E402

# a made-up institution: real names never go into the repository
NAME = "Northfield Regional Medical Center"
IRB = f"This study was approved by the institutional review board of {NAME} (protocol 12345) under a waiver of consent."
AFFIL = f"Department of Medicine, School of Medicine at {NAME}, Springfield"


def test_template_0371_reads_blood_pressure_and_bmi():
    assert template_dir("0.37.1").name == "v0.37.1"
    line = next(x for x in (template_dir("0.37.1") / "manuscript.md.j2").read_text(encoding="utf-8").splitlines()
                if x.startswith("{{ ref.table1 }} summarizes"))
    # render the sentence with the pieces it uses stubbed
    env = jinja2.Environment(undefined=jinja2.ChainableUndefined)
    env.filters["n"] = lambda v: str(v)
    last = env.from_string("{% set last_labs = true %}" + line).render(ref={}, cohort={})
    mean = env.from_string("{% set last_labs = false %}" + line).render(ref={}, cohort={})
    assert "blood pressure and BMI are the mean" in last and "blood pressure, BMI are" not in last
    assert "blood pressure, BMI and laboratory values are the mean" in mean


def _docx(path: Path, text: str) -> Path:
    # the name split across two Word runs, as Word writes it
    body = "".join(f"<w:p><w:r><w:t>{t}</w:t></w:r></w:p>" for t in text.split("\n"))
    body = body.replace(NAME, "Northfield Regional </w:t></w:r><w:r><w:t>Medical Center")
    xml = ('<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
           f"{body}</w:body></w:document>")
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("word/document.xml", xml)
    return path


def test_privacy_scan_excuses_only_the_allowed_passages(tmp_path):
    good = tmp_path / "Study_Manuscript.qmd"
    good.write_text(f"Title\n\n{AFFIL}\n\n## 5 Ethical Approval\n\n{IRB.replace(' (protocol', chr(10) + '(protocol')}\n", encoding="utf-8")
    docx = _docx(tmp_path / "Study_Manuscript.docx", f"Title\n{AFFIL}\n{IRB}")
    allowed = [IRB, AFFIL]
    hits, _ = scan_files([good, docx], [NAME], allowed_passages=allowed)
    assert hits == []
    # without the passages the name is found, as before
    assert scan_files([good, docx], [NAME])[0]
    # the name anywhere else is still a hit, in text and in Word
    bad = tmp_path / "Study_Other.qmd"
    bad.write_text(f"{IRB}\n\nSite A ({NAME}) had the most stays.\n", encoding="utf-8")
    bad_docx = _docx(tmp_path / "Study_Other.docx", f"{IRB}\nSite A is {NAME}")
    hits, _ = scan_files([bad, bad_docx], [NAME], allowed_passages=allowed)
    assert {h[0] for h in hits} == {"Study_Other.qmd", "Study_Other.docx"}


def test_xml_entities_in_an_allowed_passage_do_not_withhold_the_document(tmp_path):
    # Kyle, PR 117: an affiliation with "&" is "&amp;" in word/document.xml (quotes "&quot;" / "&apos;"); the passage must still
    # be taken out of both the XML part and the document text
    affil = f"Section of Endocrinology, Diabetes & Metabolism, School of Medicine at {NAME}"
    irb = f"The \"{NAME}\" review board's approval covers this study under a waiver of consent."
    escaped = (affil + "\n" + irb).replace("&", "&amp;").replace('"', "&quot;").replace("'", "&apos;")
    docx = _docx(tmp_path / "Study_Manuscript.docx", escaped)
    assert scan_files([docx], [NAME], allowed_passages=[affil, irb])[0] == []
    # the name outside the passages is still found
    bad = _docx(tmp_path / "Study_Other.docx", f"{affil}\nSite A is {NAME}".replace("&", "&amp;"))
    assert {h[0] for h in scan_files([bad], [NAME], allowed_passages=[affil])[0]} == {"Study_Other.docx"}


def test_a_short_passage_never_excuses_the_name(tmp_path):
    f = tmp_path / "x.md"
    f.write_text(f"Site A ({NAME})\n", encoding="utf-8")
    assert scan_files([f], [NAME], allowed_passages=[NAME])[0]  # an affiliation that is only the name excuses nothing


def test_allowed_passages_come_from_the_params():
    from omop_etl.study_run import _allowed_passages

    p = {"irb_statement": IRB, "authors": [{"name": "A. Author", "affiliations": [AFFIL]}, "B. Author"]}
    assert _allowed_passages(p) == [IRB, AFFIL]
    assert _allowed_passages(None) == []


FEATS = ["age_at_index", "vital_bmi", "lab_sodium", "race_black", "race_other", "hispanic", "readmission_count_twelve_months"]
DEC = {"last_lab_values": "only", "acute_labs": "drop"}


def test_model_feature_problems():
    assert model_feature_problems(FEATS, DEC) == []
    assert model_feature_problems(FEATS, DEC, expected=FEATS) == []
    bad = model_feature_problems(FEATS + ["race_concept_id", "lab_lactate", "lab_sodium_last", "prior_ip_count", "hispanic"], DEC,
                                 expected=FEATS + ["index_ed_admission"])
    text = "; ".join(bad)
    for part in ("raw concept ids: race_concept_id", "acute labs the decisions dropped: lab_lactate", "lab_sodium_last",
                 "both duplicate counts", "repeated: hispanic", "missing from the expected list (1): index_ed_admission"):
        assert part in text, text


def _record(**kw):
    r = {"pinned": False, "privacy_check": {"checked": True, "hits": 0}, "data_checks": {"n_unexpected": 0},
         "document": {"missing": [], "text_missing": [], "cites_omop_duck_db": "0.37.1"}, "environment": {"omop-duck-db": "0.37.1"},
         "decisions": DEC}
    r.update(kw)
    return r


def test_gate_needs_the_feature_list_from_0371():
    name = "run: model features recorded and follow the decisions"
    by = {c["check"]: c for c in run_record_checks(_record(model_features=FEATS))}
    assert by[name]["ok"]
    by = {c["check"]: c for c in run_record_checks(_record())}  # 0.37.1 record without the list
    assert not by[name]["ok"]
    by = {c["check"]: c for c in run_record_checks(_record(model_features=FEATS), expected_features=FEATS[:-1])}
    assert not by[name]["ok"] and "readmission_count_twelve_months" in by[name]["detail"]
    # a record from 0.37.0 (C370) has no list and is not asked for one
    old = _record(environment={"omop-duck-db": "0.37.0"}, document={"missing": [], "text_missing": [], "cites_omop_duck_db": "0.37.0"})
    assert name not in {c["check"] for c in run_record_checks(old)}
    # an expected list passed for such a record runs the check and fails it, never a silent pass (Kyle, PR 117)
    by = {c["check"]: c for c in run_record_checks(old, expected_features=["fake_feature"])}
    assert name in by and not by[name]["ok"]


def test_run_writes_bmi_by_age_and_the_feature_list(tmp_path, monkeypatch):
    pytest.importorskip("sklearn")
    import test_multisite_anonymous as tma

    from omop_etl.study_run import run_study

    db, keys = tma._study(tmp_path, monkeypatch, 3)
    out = tmp_path / "o"
    run_study(db, out, sites=keys, n_bootstraps=3, loso=False, figures=False, profile=None, document=False)
    rec = json.loads((out / "Study_run.json").read_text(encoding="utf-8"))
    assert rec["model_features"] and not model_feature_problems(rec["model_features"], rec["decisions"])
    bmi = pd.read_csv(out / "Study_BMI_by_Age.csv", dtype=str)
    assert {"Age group", "BMI category", "N"} <= set(bmi.columns)
