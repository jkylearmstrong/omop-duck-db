"""Source-to-target reconciliation and rerun checks of the PCORnet ETL (validation checklist M3b, section 3)."""

from __future__ import annotations

import contextlib
import io
import shutil
from pathlib import Path

import duckdb
import pytest
from omop_etl.build_omop_cdm import etl_pcornet
from omop_etl.etl_reconciliation import (
    compare_table_hashes,
    etl_reconciliation_report,
    table_hashes,
)

SAMPLE = Path(__file__).resolve().parent / "fixtures" / "pcornet_sample"
TABLES = ["person", "visit_occurrence", "condition_occurrence", "procedure_occurrence", "measurement", "drug_exposure",
          "observation_period", "provider", "location", "death", "condition_era", "drug_era"]
# rows that exercise each documented drop: a duplicate id, a missing id, a patient missing from DEMOGRAPHIC, no usable date
EXTRA_DIAGNOSIS = """FAKE-DX001,FAKE-P001,FAKE-E001,I10,10,2024-01-05,2024-01-05,P,FAKE-PR001
,FAKE-P001,FAKE-E001,I11,10,2024-01-05,2024-01-05,S,FAKE-PR001
FAKE-DX090,FAKE-P999,,I12,10,2024-01-05,2024-01-05,S,
FAKE-DX091,FAKE-P002,,I13,10,,,S,
"""


def _build(src: Path, db: Path, *, overwrite: bool = False) -> list[dict]:
    audit: list[dict] = []
    with contextlib.redirect_stdout(io.StringIO()):
        etl_pcornet(str(src), db_path=str(db), build_schema_flag=True, date_audit_callback=audit.extend, data_cutoff="2025-01-01",
                    overwrite=overwrite)
    return audit


@pytest.fixture(scope="module")
def adversarial(tmp_path_factory):
    src = tmp_path_factory.mktemp("src")
    for f in SAMPLE.glob("*.csv"):
        shutil.copy(f, src / f.name)
    with open(src / "diagnosis.csv", "a", encoding="utf-8") as fh:
        fh.write(EXTRA_DIAGNOSIS)
    db = tmp_path_factory.mktemp("db") / "a.duckdb"
    audit = _build(src, db)
    return src, db, audit


def _totals(report):
    return report[report["source"] == "TOTAL"].set_index("target")


def test_sample_reconciles_exactly(tmp_path):
    db = tmp_path / "s.duckdb"
    audit = _build(SAMPLE, db)
    with duckdb.connect(str(db), read_only=True) as con:
        rep = etl_reconciliation_report(str(SAMPLE), con, date_audit=audit)
    t = _totals(rep)
    assert set(t["status"]) == {"ok"}
    assert t.loc["visit_occurrence", "target_rows"] == t.loc["visit_occurrence", "distinct_ids"]


def test_each_drop_is_explained_and_no_orphans_are_left(adversarial):
    src, db, audit = adversarial
    with duckdb.connect(str(db), read_only=True) as con:
        rep = etl_reconciliation_report(str(src), con, date_audit=audit)
    dx = rep[rep["source"] == "DIAGNOSIS"].iloc[0]
    assert (dx["source_rows"], dx["missing_id"], dx["distinct_ids"]) == (8, 1, 6)  # the duplicate counts once
    assert (dx["unknown_patient"], dx["dropped_undated"], dx["expected"]) == (1, 1, 4)
    t = _totals(rep).loc["condition_occurrence"]
    # the row of the patient missing from DEMOGRAPHIC is dropped by the ETL (0.50.0), so no orphan person_id is left
    assert (t["target_rows"], t["orphan_rows"], t["unexplained"], t["status"]) == (4, 0, 0, "ok")
    assert set(_totals(rep).drop(index="condition_occurrence")["status"]) == {"ok"}


def test_without_the_date_audit_the_undated_drop_is_unexplained(adversarial):
    src, db, _ = adversarial
    with duckdb.connect(str(db), read_only=True) as con:
        t = _totals(etl_reconciliation_report(str(src), con)).loc["condition_occurrence"]
    assert (t["unexplained"], t["status"]) == (-1, "check")


def test_two_builds_from_the_same_source_hold_the_same_rows(adversarial, tmp_path):
    src, db, _ = adversarial
    db2 = tmp_path / "b.duckdb"
    _build(src, db2)
    # rebuilding into the first file again must not add or change rows either
    _build(src, db, overwrite=True)
    excl = {"cdm_source": ["cdm_release_date"]}
    with duckdb.connect(str(db), read_only=True) as a, duckdb.connect(str(db2), read_only=True) as b:
        cmp = compare_table_hashes(table_hashes(a, TABLES, exclude_columns=excl), table_hashes(b, TABLES, exclude_columns=excl))
    assert cmp["same"].all(), cmp[~cmp["same"]]


def test_hashes_see_a_changed_value_and_ignore_row_order():
    con = duckdb.connect()
    con.execute("CREATE TABLE t AS SELECT * FROM (VALUES (1, 'a'), (2, 'b')) v(id, x)")
    con.execute("CREATE TABLE u AS SELECT * FROM (VALUES (2, 'b'), (1, 'a')) v(id, x)")
    con.execute("CREATE TABLE w AS SELECT * FROM (VALUES (1, 'a'), (2, 'c')) v(id, x)")
    con.execute("CREATE TABLE d AS SELECT * FROM (VALUES (1, 'a'), (1, 'a')) v(id, x)")
    con.execute("CREATE TABLE e AS SELECT * FROM (VALUES (2, 'b'), (2, 'b')) v(id, x)")
    h = table_hashes(con, ["t", "u", "w", "d", "e"])
    assert h["t"] == h["u"]
    assert h["t"] != h["w"]
    assert h["d"] != h["e"]  # duplicated rows do not cancel out


def test_script_writes_markdown_and_reads_the_manifest(adversarial, tmp_path):
    import importlib.util
    import json

    src, db, audit = adversarial
    manifest = tmp_path / "run_manifest.json"
    manifest.write_text(json.dumps({"attrition": [{"step": f"date_audit:{r['source']}", "n": 0, "dropped_undated": r["dropped_undated"]}
                                                  for r in audit]}), encoding="utf-8")
    spec = importlib.util.spec_from_file_location("recon_script", Path(__file__).resolve().parent.parent / "scripts" / "validation"
                                                  / "etl_reconciliation.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    out = tmp_path / "r.md"
    assert mod.main(["--source-dir", str(src), "--db", str(db), "--manifest", str(manifest), "--out", str(out)]) == 0
    text = out.read_text(encoding="utf-8")
    assert "| TOTAL | condition_occurrence |" in text and "orphans" in text
    assert "FAKE-" not in text  # counts only


def test_orphan_rows_are_dropped_and_reported(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    for f in SAMPLE.glob("*.csv"):
        shutil.copy(f, src / f.name)
    with open(src / "diagnosis.csv", "a", encoding="utf-8") as fh:
        fh.write("FAKE-DX090,FAKE-P999,,I12,10,2024-01-05,2024-01-05,S,\n")
    dropped: dict = {}
    with contextlib.redirect_stdout(io.StringIO()) as out:
        etl_pcornet(str(src), db_path=str(tmp_path / "o.duckdb"), build_schema_flag=True, orphan_callback=dropped.update,
                    data_cutoff="2025-01-01")
    assert dropped == {"condition_occurrence": 1}
    assert "Rows of patients missing from DEMOGRAPHIC dropped: 1 (condition_occurrence 1)" in out.getvalue()
    with duckdb.connect(str(tmp_path / "o.duckdb"), read_only=True) as con:
        for t in ("visit_occurrence", "condition_occurrence", "measurement", "drug_exposure", "death"):
            assert con.execute(f"SELECT COUNT(*) FROM {t} x WHERE NOT EXISTS "
                               "(SELECT 1 FROM person p WHERE p.person_id = x.person_id)").fetchone()[0] == 0
