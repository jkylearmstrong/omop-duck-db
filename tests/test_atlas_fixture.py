"""The ATLAS fixture (scripts/atlas/make_cdm.py) reaches every shipped Circe definition on DuckDB.

.github/workflows/atlas-parity.yml generates the same definitions in WebAPI on a PostgreSQL copy of this fixture and requires
identical rows; this test pins the DuckDB side so a fixture or compiler change cannot make both sides agree on nothing."""
import importlib.util
import json
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parents[1]


def _make(path):
    spec = importlib.util.spec_from_file_location("atlas_make_cdm", ROOT / "scripts" / "atlas" / "make_cdm.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.main(str(path))


def test_fixture_reaches_every_shipped_definition(tmp_path):
    from omop_etl.circe import execute_circe_cohort

    db = tmp_path / "cdm.duckdb"
    _make(db)
    con = duckdb.connect(str(db))
    got = {}
    for i, f in enumerate(sorted((ROOT / "inst" / "cohorts").glob("*.circe.json")), start=1):
        df = execute_circe_cohort(con, json.loads(f.read_text(encoding="utf-8")), target_cohort_id=i)
        got[f.name.replace(".circe.json", "")] = sorted(int(x) for x in df["subject_id"])
    con.close()
    assert got == {
        "diabetes_phenotype": [11, 12, 13, 14, 15, 16, 18, 19],      # 17 is under 18 at entry
        "metformin_only_prediabetes_pcos_both": [11, 12, 13],       # 14 insulin, 15 diabetes, 16 gestational diabetes, 19 no indication
        "metformin_only_prediabetes_pcos_icd10": [11, 12],
        "metformin_only_prediabetes_pcos_snomed": [11, 13],
        "outcome_cohort": [1, 1, 2, 3, 4, 5],
        "target_cohort": [1, 2, 5],
    }
