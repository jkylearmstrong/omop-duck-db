"""DQD concept-level checks (plausibleGender, plausibleGenderUseDescendants, plausibleUnitConceptIds) from the bundled DQD 2.9.1 table.

The golden counts in tests/fixtures/dqd_concept_level_golden.csv are what the official DataQualityDashboard 2.9.1 returns on
tests/fixtures/dqd_concept_level_fixture.sql (.github/workflows/dqd-official.yml checks that in CI)."""
import csv
import datetime
import hashlib
import json
from pathlib import Path

import duckdb
import pytest

from omop_etl.build_omop_cdm import build_schema
from omop_etl.dqd_catalog import dqd_concept_level_table, run_dqd_catalog

ROOT = Path(__file__).resolve().parents[1]
FIX = ROOT / "tests" / "fixtures"
DQD = ROOT / "inst" / "extdata" / "dqd"
TODAY = datetime.date(2024, 1, 1)
CONCEPT_CHECKS = {"plausibleGender", "plausibleGenderUseDescendants", "plausibleUnitConceptIds"}


def _norm(ids: str) -> str:
    return ",".join(x.strip() for x in ids.split(",") if x.strip())


def _fixture():
    c = duckdb.connect()
    build_schema(c)
    c.execute((FIX / "dqd_concept_level_fixture.sql").read_text(encoding="utf-8"))
    return c


def _golden():
    with open(FIX / "dqd_concept_level_golden.csv", newline="", encoding="utf-8") as fh:
        return {(r["check_name"], r["cdm_table_name"], _norm(r["concept_id"])): (int(r["num_violated_rows"]), int(r["num_denominator_rows"]))
                for r in csv.DictReader(fh)}


def _concept_rows(res):
    return [r for r in res["CheckResults"] if r["check_name"] in CONCEPT_CHECKS]


def test_bundled_table_matches_its_recorded_source():
    meta = json.loads((DQD / "source.json").read_text(encoding="utf-8"))
    assert meta["version"] == "2.9.1" and meta["license"] == "Apache-2.0"
    assert hashlib.sha256((DQD / meta["file"]).read_bytes()).hexdigest() == meta["sha256"]
    assert (DQD / "LICENSE-Apache-2.0.txt").exists() and (DQD / "PROVENANCE.md").exists()


def test_table_parses_into_the_dqd_check_counts():
    rows = dqd_concept_level_table()
    by = {}
    for r in rows:
        by[r["check_name"]] = by.get(r["check_name"], 0) + 1
    assert by == {"plausibleGender": 287, "plausibleGenderUseDescendants": 4, "plausibleUnitConceptIds": 181}
    assert {(r["table"], r["field"]) for r in rows if r["check_name"] != "plausibleUnitConceptIds"} == {
        ("condition_occurrence", "condition_concept_id"), ("procedure_occurrence", "procedure_concept_id")}
    pain = next(r for r in rows if r["concept_ids"] == [43055141])
    assert pain["units"] == []                       # DQD's -1: the only plausible unit is none
    desc = next(r for r in rows if r["check_name"] == "plausibleGenderUseDescendants" and r["table"] == "condition_occurrence"
                and r["gender"] == 8507)
    assert desc["concept_ids"] == [4090861, 4025213] and desc["threshold"] == 2.0


def test_agrees_with_the_official_dqd_on_the_planted_fixture():
    res = run_dqd_catalog(_fixture(), today=TODAY)
    got = {(r["check_name"], r["cdm_table_name"], _norm(r["concept_id"])): (r["num_violated_rows"], r["num_denominator_rows"])
           for r in _concept_rows(res)}
    gold = _golden()
    assert {k: got[k] for k in gold} == gold
    # every other concept-level check has no rows in the fixture
    assert all(v[1] == 0 for k, v in got.items() if k not in gold)
    assert len(got) == 472


def test_status_threshold_and_shape():
    res = run_dqd_catalog(_fixture(), today=TODAY)
    rows = {(r["check_name"], _norm(r["concept_id"])): r for r in _concept_rows(res)}
    male = rows[("plausibleGender", "26662")]
    assert male["failed"] and male["execution_status"] == "FAILED" and male["threshold_value"] == 5.0
    assert male["check_level"] == "CONCEPT" and male["check_origin"] == "DQD" and male["category"] == "Plausibility"
    assert male["check_id"] == "CAT_PLAUSIBLEGENDER_CONDITION_OCCURRENCE_CONDITION_CONCEPT_ID_26662"
    assert male["concept_name"] == "Testicular hypofunction"
    assert rows[("plausibleGender", "192367")]["execution_status"] == "PASSED"
    assert rows[("plausibleUnitConceptIds", "3004249")]["failed"]           # 25% > 5%
    assert rows[("plausibleUnitConceptIds", "3004410")]["execution_status"] == "PASSED"
    assert rows[("plausibleGender", "26935")]["execution_status"] == "NOT_APPLICABLE"
    # a caller threshold replaces DQD's per-concept one
    loose = run_dqd_catalog(_fixture(), today=TODAY, concept_threshold_pct=60.0)
    lr = {(r["check_name"], _norm(r["concept_id"])): r for r in _concept_rows(loose)}
    assert not lr[("plausibleGender", "26662")]["failed"] and lr[("plausibleGenderUseDescendants", "4090861,4025213")]["failed"]
    ids = [r["check_id"] for r in res["CheckResults"]]
    assert len(ids) == len(set(ids))


def test_switches_tables_and_missing_prerequisites():
    assert not _concept_rows(run_dqd_catalog(_fixture(), today=TODAY, concept_level=False))
    only = _concept_rows(run_dqd_catalog(_fixture(), today=TODAY, tables=["measurement"]))
    assert only and {r["check_name"] for r in only} == {"plausibleUnitConceptIds"}
    c = _fixture()
    c.execute("DROP TABLE concept_ancestor")
    names = {r["check_name"] for r in _concept_rows(run_dqd_catalog(c, today=TODAY))}
    assert names == {"plausibleGender", "plausibleUnitConceptIds"}          # the descendant form needs concept_ancestor


def test_a_bad_reference_table_is_refused(tmp_path):
    src = (DQD / "OMOP_CDMv5.4_Concept_Level.csv").read_text(encoding="utf-8").splitlines()
    head = src[0].split(",")
    row = [""] * len(head)
    row[head.index("cdmTableName")], row[head.index("cdmFieldName")] = "CONDITION_OCCURRENCE", "CONDITION_CONCEPT_ID"
    row[head.index("conceptId")], row[head.index("plausibleGender")] = "26662", "Other"
    bad = tmp_path / "bad.csv"
    bad.write_text(src[0] + "\n" + ",".join(row) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Male or Female"):
        dqd_concept_level_table(bad)
    with pytest.raises(FileNotFoundError):
        dqd_concept_level_table(tmp_path / "missing.csv")
