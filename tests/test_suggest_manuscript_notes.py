"""scripts/suggest_manuscript_notes.py: the optional BMI-by-age and discharge-status sentences (made-up numbers)."""
import importlib.util
import json
from pathlib import Path

import pandas as pd
import pytest

_spec = importlib.util.spec_from_file_location(
    "suggest_manuscript_notes", Path(__file__).resolve().parents[1] / "scripts" / "suggest_manuscript_notes.py")
notes = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(notes)


def _bmi(obese_old=9.0, metformin_old=30.0):
    rows = [("18–44 years", "Normal (18.5–24.9 kg/m²)", 12.0, 10.0), ("18–44 years", "Obese (30.0+ kg/m²)", 7.0, 25.0),
            ("75+ years", "Normal (18.5–24.9 kg/m²)", 14.0, 20.0), ("75+ years", "Obese (30.0+ kg/m²)", obese_old, metformin_old)]
    return pd.DataFrame(rows, columns=["Age group", "BMI category", notes.RATE, notes.METFORMIN])


def test_bmi_note_reports_the_ranges_and_only_what_holds():
    text = notes.bmi_by_age_note(_bmi())
    assert "7.0% to 9.0%" in text and "12.0% to 14.0%" in text and "Metformin" in text
    assert "Metformin" not in notes.bmi_by_age_note(_bmi(metformin_old=15.0))
    with pytest.raises(ValueError, match="not lower in every age group"):
        notes.bmi_by_age_note(_bmi(obese_old=15.0))
    with pytest.raises(ValueError, match="no readmission rate"):  # suppressed small cell
        notes.bmi_by_age_note(_bmi(obese_old=None))


def test_bmi_note_reads_the_table_a_run_writes():
    from omop_etl.manuscript_tables import _MEDS, bmi_age_readmission

    n = 200
    df = pd.DataFrame({"age_at_index": [30] * n, "vital_bmi": [22.0] * 100 + [35.0] * 100,
                       "readmitted_30d": ([1] * 20 + [0] * 80) + ([1] * 10 + [0] * 90)})
    table = bmi_age_readmission(df)
    assert notes.RATE in table and notes.METFORMIN in {f"{lab.replace('Medication: ', '')} (%)" for _, lab in _MEDS}
    with pytest.raises(ValueError, match="no readmission rate"):
        notes.bmi_by_age_note(table)  # the other age groups are empty
    assert "10.0% to 10.0%" in notes.bmi_by_age_note(table[table["Age group"].str.startswith("18")])


def test_discharge_note_names_no_site():
    d = pd.DataFrame({"site": ["Site Q", "Site R"], "patients": [1000, 1000], "missing": [190, 10]})
    text = notes.discharge_limitation_note(d)
    assert "10.0% of patients" in text and "one health system" in text and "Site" not in text and "190" not in text
    assert "one health system" not in notes.discharge_limitation_note(d.assign(missing=[100, 100]))
    with pytest.raises(ValueError, match="no discharge status is missing"):
        notes.discharge_limitation_note(d.assign(missing=0))


def test_main_adds_notes_to_a_copy_and_drops_an_unsupported_one(tmp_path):
    params = tmp_path / "params.json"
    params.write_text(json.dumps({"title": "T", "bmi_by_age_note": "old"}), encoding="utf-8")
    _bmi().to_csv(tmp_path / "good.csv", index=False)
    _bmi(obese_old=15.0).to_csv(tmp_path / "bad.csv", index=False)
    assert notes.main(["--bmi-by-age", str(tmp_path / "good.csv"), "--params", str(params), "--out", str(tmp_path / "a.json")]) == 0
    out = json.loads((tmp_path / "a.json").read_text(encoding="utf-8"))
    assert out["title"] == "T" and out["bmi_by_age_note"].startswith("The lower readmission rate")
    assert notes.main(["--bmi-by-age", str(tmp_path / "bad.csv"), "--params", str(params), "--out", str(tmp_path / "b.json")]) == 1
    assert "bmi_by_age_note" not in json.loads((tmp_path / "b.json").read_text(encoding="utf-8"))
    assert json.loads(params.read_text(encoding="utf-8"))["bmi_by_age_note"] == "old"
