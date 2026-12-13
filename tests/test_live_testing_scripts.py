"""Live-testing scripts (validation/LIVE_TESTING_ACCEPTANCE.md, run C502): LT-01 site ETL audit, LT-06 site DQD and LT-04(b)
canonical vs portable cohort comparison. Synthetic data only: each script must count what it says, leave the database
unchanged, and its pooled output must carry no per-site count."""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import shutil
import sys
from pathlib import Path

import duckdb
import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts" / "validation"
SAMPLE = Path(__file__).resolve().parent / "fixtures" / "pcornet_sample"


def _load(name: str):
    sys.path.insert(0, str(SCRIPTS))
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    """A site as the private builder leaves it: raw files named with a site part, a database that still holds an orphan row."""
    from omop_etl.build_omop_cdm import etl_pcornet

    src = tmp_path_factory.mktemp("raw")
    for f in SAMPLE.glob("*.csv"):
        shutil.copy(f, src / f"{f.stem.upper()}_SITEX.csv")
    with open(src / "DIAGNOSIS_SITEX.csv", "a", encoding="utf-8") as fh:  # two orphan rows: unknown patient, no PATID
        fh.write("FAKE-DX090,FAKE-P999,,I12,10,2024-01-05,2024-01-05,S,\nFAKE-DX091,,,I13,10,2024-01-05,2024-01-05,S,\n")
    with open(src / "ENCOUNTER_SITEX.csv", "a", encoding="utf-8") as fh:  # IP with no discharge, EI with a bad one, IP orphan
        fh.write("FAKE-E010,FAKE-P002,IP,2024-02-01,08:00,,,FAKE-PR001,FAKE-FAC01,A\n"
                 "FAKE-E011,FAKE-P003,EI,2024-02-03,08:00,not-a-date,,FAKE-PR001,FAKE-FAC01,A\n"
                 "FAKE-E012,FAKE-P999,IP,2024-02-05,08:00,,,FAKE-PR001,FAKE-FAC01,A\n")
    (src / "DEATH_CAUSE_SITEX.csv").write_text("PATID,DEATH_CAUSE\nFAKE-P001,X\n", encoding="utf-8")  # not DEATH
    (src / "ENROLLMENT_SITEX.csv").write_text(
        "PATID,ENR_START_DATE,ENR_END_DATE\n"
        "FAKE-P001,2020-01-01,2023-12-31\n"   # kept as is
        "FAKE-P001,1890-01-01,2021-01-01\n"   # clipped at the start
        "FAKE-P002,2023-01-01,\n"             # open end
        "FAKE-P003,,2023-01-01\n"             # no start date
        "FAKE-P003,2030-01-01,2031-01-01\n"   # empty after clipping
        "FAKE-P999,2020-01-01,2021-01-01\n", encoding="utf-8")  # unknown patient
    clean = tmp_path_factory.mktemp("clean")
    for f in SAMPLE.glob("*.csv"):
        shutil.copy(f, clean / f.name)
    db = tmp_path_factory.mktemp("db") / "site.duckdb"
    with contextlib.redirect_stdout(io.StringIO()):
        etl_pcornet(str(clean), db_path=str(db), build_schema_flag=True, data_cutoff="2025-01-01")
    with duckdb.connect(str(db)) as con:
        pid = con.execute("SELECT max(person_id) + 1000 FROM person").fetchone()[0]
        con.execute(f"INSERT INTO condition_occurrence (condition_occurrence_id, person_id, condition_concept_id, condition_start_date, "
                    f"condition_type_concept_id) VALUES (999999, {pid}, 0, DATE '2024-01-01', 32817)")
    return src, db


def test_site_etl_audit_counts_what_the_package_etl_would_drop(site, tmp_path):
    mod = _load("site_etl_audit")
    src, db = site
    before = _sha(db)
    out = tmp_path / "a.json"
    assert mod.main(["--source-dir", str(src), "--db", str(db), "--out", str(out), "--max-date", "2024-12-31"]) == 0
    assert _sha(db) == before  # read-only
    c = json.loads(out.read_text())["counts"]
    assert c["orphan_source_rows:DIAGNOSIS"]["n"] == 2
    assert c["orphan_source_rows:ENCOUNTER"]["n"] == 1
    assert c["inpatient_no_discharge_date"] == {"n": 2, "of": 3}  # the orphan IP stay is not counted, as in the ETL
    assert "orphan_source_rows:DEATH" not in c  # DEATH_CAUSE_<site> is not the DEATH file
    assert c["enrollment_unknown_patient"]["n"] == 1
    assert c["enrollment_no_start_date"]["n"] == 1
    assert c["enrollment_empty_after_clipping"]["n"] == 1
    assert c["enrollment_clipped"]["n"] == 1
    assert c["enrollment_open_end"]["n"] == 1
    assert c["orphan_db_rows:condition_occurrence"]["n"] == 1
    assert c["orphan_db_rows:visit_occurrence"]["n"] == 0
    assert (tmp_path / "a.md").exists()


def test_site_etl_audit_pool_prints_no_per_site_count(site, tmp_path):
    mod = _load("site_etl_audit")
    src, db = site
    a, b = tmp_path / "s1.json", tmp_path / "s2.json"
    mod.main(["--source-dir", str(src), "--db", str(db), "--out", str(a)])
    mod.main(["--source-dir", str(SAMPLE), "--db", str(db), "--out", str(b)])
    text = mod.pool([a, b], 11)
    row = next(line for line in text.splitlines() if line.startswith("| orphan_source_rows:DIAGNOSIS "))
    # nonzero at one site only; DIAGNOSIS share 2 of 6 = 33.3 %; total 2 shown as <11
    assert row.split(" | ")[1:5] == ["no", "no", "33.3", "<11"]


def test_site_dqd_runs_read_only_and_pools_by_check_name(site, tmp_path):
    mod = _load("site_dqd")
    _, db = site
    before = _sha(db)
    out = tmp_path / "d.json"
    assert mod.main(["--db", str(db), "--out", str(out)]) == 0
    assert _sha(db) == before
    res = json.loads(out.read_text())
    assert res["concept_level_checks"] > 0 and res["n_checks"] > res["concept_level_checks"]
    assert res["failed_by_check_name"].get("isForeignKey")  # the planted orphan condition row
    classes = tmp_path / "classes.csv"
    classes.write_text("check_name,class\nisForeignKey,data problem\n", encoding="utf-8")
    text = mod.pool([out, out], classes)
    assert "| isForeignKey | 2 of 2 | data problem |" in text
    assert all("undecided" in line for line in text.splitlines() if line.startswith("| ") and "isForeignKey" not in line
               and "---" not in line and "check name" not in line)
    bad = tmp_path / "bad.csv"
    bad.write_text("check_name,class\nisForeignKey,maybe\n", encoding="utf-8")
    with pytest.raises(SystemExit):
        mod.pool([out], bad)


@pytest.fixture(scope="module")
def case_db(tmp_path_factory):
    """The reviewer case file's CDM (tests/test_cohort_membership_cases.py) as a database file, plus three HbA1c-only patients."""
    pytest.importorskip("sqlglot")
    from test_cohort_membership_cases import _cases, _cdm

    con = _cdm(_cases())
    # HbA1c 40 mmol/mol (5.8 %) and unitless 25 (not read as %): raw >= 6.5, NGSP not; 7.1 %: both paths
    con.execute("INSERT INTO measurement (measurement_id, person_id, measurement_concept_id, measurement_date, measurement_type_concept_id, "
                "value_as_number, unit_concept_id) VALUES (900001, 1, 3004410, DATE '2015-01-01', 32817, 40, 9579), "
                "(900002, 2, 3004410, DATE '2015-01-01', 32817, 25, 0), (900003, 3, 3004410, DATE '2015-01-01', 32817, 7.1, 8554)")
    db = tmp_path_factory.mktemp("cases") / "cases.duckdb"
    con.execute(f"ATTACH '{db.as_posix()}' AS f; COPY FROM DATABASE memory TO f; DETACH f")
    con.close()
    return db


def test_cohort_path_comparison_attributes_the_documented_differences(case_db, tmp_path):
    mod = _load("cohort_path_comparison")
    before = _sha(case_db)
    out = tmp_path / "c.json"
    assert mod.main(["--db", str(case_db), "--out", str(out)]) == 0
    assert _sha(case_db) == before
    res = json.loads(out.read_text())
    steps = {s["step"]: s for s in res["target_ladder"]}
    # tests/test_canonical_vs_portable_cohort.py: C09 length of stay, C11 wash-in, C22 + C23 transfer/SH, C07 age, C14 + C16 follow-up
    assert [steps[n]["vs_sql"]["attributed"] for n in ("length of stay", "wash-in", "transfer and SH exclusions",
                                                        "age (year difference)", "follow-up (observation period or death)")] == [1, 1, 2, 1, 2]
    last = res["target_ladder"][-1]
    assert last["vs_sql"]["canonical_only"] == last["vs_sql"]["portable_only"] == 0
    assert (last["vs_circe"]["canonical_only"], last["vs_circe"]["portable_only"]) == (0, 1)  # C13: Circe has no discharge-died rule
    # diabetes: both HbA1c-only patients enter the portable diabetes cohort through the raw value only (F4)
    d = res["diabetes"]
    assert d["total"] == {"canonical_only": 0, "portable_only": 2, "both": 1}
    assert d["HbA1c raw value vs NGSP % (F4)"] == 2
    assert res["atc_a10_error"]  # no concept_ancestor in this fixture: the ATC arm is reported as not run, not guessed
    text = mod.pool([out, out], 11)
    assert "not run at every site" in text
    assert "Residual after the last step (index date, stay choice, Circe-only cases): SQL 0, Circe <11." in text
