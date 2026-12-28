#!/usr/bin/env python3
"""Two optional manuscript sentences, written from a run's own tables: BMI by age (Section 3.1) and missing discharge status (Section 4.2).

The manuscript template prints ``bmi_by_age_note`` and ``discharge_limitation_note`` when the ``--manuscript-params`` file has them.
This script drafts both, so their numbers come from the run. A statement is written only if the table supports it; otherwise the script
says what does not hold and leaves that note out. Nothing enters a manuscript until the study team puts the notes in its parameters file.

* ``--bmi-by-age``: ``<prefix>_BMI_by_Age.csv`` of the run.
* ``--discharge-by-site``: a private CSV with one row per site and the columns ``patients`` and ``missing`` (study patients, and those
  without a discharge status). Other columns are ignored. The sentence says how concentrated the gap is, never at which site.

Example:
    python scripts/suggest_manuscript_notes.py --bmi-by-age Study_BMI_by_Age.csv --discharge-by-site <PRIVATE>/discharge.csv \\
        --params <PRIVATE>/manuscript_params.json --out <PRIVATE>/manuscript_params_with_notes.json
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import pandas as pd

RATE = "30-day readmission (%)"
METFORMIN = "Biguanides (Metformin) (%)"
#: one site holds "almost all" of the missing values from this share on
CONCENTRATED = 0.9


def bmi_by_age_note(table: pd.DataFrame) -> str:
    """The sentence for Section 3.1. ValueError if a rate is missing or obesity does not go with a lower rate in every age group."""
    def band(name: str, col: str) -> pd.Series:
        rows = table[table["BMI category"].astype(str).str.startswith(name)]
        return pd.to_numeric(rows.set_index("Age group")[col], errors="coerce")

    ages = list(dict.fromkeys(table["Age group"]))
    obese, normal = band("Obese", RATE).reindex(ages), band("Normal", RATE).reindex(ages)
    if not ages or obese.isna().any() or normal.isna().any():
        raise ValueError("an age group has no readmission rate for the obese or the normal BMI band")
    if not (obese < normal).all():
        raise ValueError("the readmission rate with obesity is not lower in every age group")
    note = ("The lower readmission rate among patients with obesity was present in every age group: "
            f"{obese.min():.1f}% to {obese.max():.1f}% of patients with a BMI of 30 kg/m² or more were readmitted, against "
            f"{normal.min():.1f}% to {normal.max():.1f}% of those with a BMI of 18.5 to 24.9 kg/m². These rates are not adjusted for other characteristics.")
    if METFORMIN in table and (band("Obese", METFORMIN).reindex(ages) > band("Normal", METFORMIN).reindex(ages)).all():
        note += " Metformin use was also more common with obesity in every age group."
    return note


def discharge_limitation_note(by_site: pd.DataFrame) -> str:
    """The sentence for Section 4.2. ValueError without missing values or with impossible counts."""
    n, missing = pd.to_numeric(by_site["patients"]), pd.to_numeric(by_site["missing"])
    if n.isna().any() or missing.isna().any() or (missing < 0).any() or (missing > n).any():
        raise ValueError("every site needs a number of patients and a number missing that is not larger")
    if missing.sum() == 0:
        raise ValueError("no discharge status is missing")
    note = f"Discharge status was not recorded for {100 * missing.sum() / n.sum():.1f}% of patients"
    if len(by_site) > 1 and missing.max() / missing.sum() >= CONCENTRATED:
        return (note + ", almost all of them from one health system, so the Missing / Unknown category mainly reflects how that system's "
                "data were captured and its coefficient should not be read as a clinical effect.")
    return note + ", and its Missing / Unknown category should not be read as a clinical effect."


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--bmi-by-age", type=Path, help="<prefix>_BMI_by_Age.csv of the run")
    p.add_argument("--discharge-by-site", type=Path, help="private CSV, one row per site: patients, missing")
    p.add_argument("--params", type=Path, help="existing --manuscript-params file (JSON) to add the notes to; it is not changed")
    p.add_argument("--out", required=True, type=Path, help="JSON file to write; must not exist")
    a = p.parse_args(argv)
    if not (a.bmi_by_age or a.discharge_by_site):
        p.error("give --bmi-by-age, --discharge-by-site or both")
    if a.out.exists():
        p.error(f"{a.out} exists")
    params = json.loads(a.params.read_text(encoding="utf-8")) if a.params else {}
    failed = False
    for key, path, make in (("bmi_by_age_note", a.bmi_by_age, bmi_by_age_note),
                            ("discharge_limitation_note", a.discharge_by_site, discharge_limitation_note)):
        if path is None:
            continue
        try:
            params[key] = make(pd.read_csv(path))
        except (KeyError, ValueError) as e:
            print(f"{key}: not written, {e}", file=sys.stderr)
            params.pop(key, None)  # an older note must not stay next to a table that does not support it
            failed = True
            continue
        print(f"{key}: {params[key]}")
    a.out.write_text(json.dumps(params, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
