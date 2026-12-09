"""In-stay procedure groups (deep-model / champion track). Synthetic data only."""
from __future__ import annotations

import duckdb
import pandas as pd
import pytest

from omop_etl.procedure_groups import (ProcedureGroupsError, encode_procedure_groups, extract_site_procedure_groups,
                                       fit_procedure_groups, load_procedure_groups, save_procedure_groups, stay_procedures)

# concept_id, name, domain, vocabulary, standard
CONCEPTS = [
    (100, "Lab tests", "Measurement", "CPT4", "C"), (101, "Chemistry", "Measurement", "CPT4", "C"),
    (111, "Basic metabolic panel", "Measurement", "CPT4", "S"), (112, "Hepatic panel", "Measurement", "CPT4", "S"),
    (200, "Surgery", "Procedure", "CPT4", "C"), (201, "Cardiovascular surgery", "Procedure", "CPT4", "C"),
    (211, "Pacemaker insertion", "Procedure", "CPT4", "S"), (212, "Valve repair", "Procedure", "CPT4", "S"),
    (300, "Imaging", "Procedure", "SNOMED", "S"), (311, "Chest x-ray", "Procedure", "SNOMED", "S"),
]
ANCESTOR = [(101, 111, 1), (100, 111, 2), (101, 112, 1), (100, 112, 2), (100, 101, 1),
            (201, 211, 1), (200, 211, 2), (201, 212, 1), (200, 212, 2), (200, 201, 1)]


def _db(path, visits, procs, *, vocab=True):
    con = duckdb.connect(str(path))
    con.execute("CREATE TABLE visit_occurrence (visit_occurrence_id BIGINT, person_id BIGINT, visit_start_date DATE, visit_end_date DATE)")
    con.executemany("INSERT INTO visit_occurrence VALUES (?, ?, ?, ?)", visits)
    con.execute("CREATE TABLE procedure_occurrence (procedure_occurrence_id BIGINT, person_id BIGINT, procedure_concept_id INTEGER, "
                "procedure_date DATE, visit_occurrence_id BIGINT)")
    con.executemany("INSERT INTO procedure_occurrence VALUES (?, ?, ?, ?, ?)", procs)
    if vocab:
        con.execute("CREATE TABLE concept (concept_id INTEGER, concept_name VARCHAR, domain_id VARCHAR, vocabulary_id VARCHAR, "
                    "standard_concept VARCHAR)")
        con.executemany("INSERT INTO concept VALUES (?, ?, ?, ?, ?)", CONCEPTS)
        con.execute("CREATE TABLE concept_ancestor (ancestor_concept_id INTEGER, descendant_concept_id INTEGER, "
                    "min_levels_of_separation INTEGER, max_levels_of_separation INTEGER)")
        con.executemany("INSERT INTO concept_ancestor VALUES (?, ?, ?, ?)", [(a, d, n, n) for a, d, n in ANCESTOR])
        con.execute("CREATE TABLE concept_relationship (concept_id_1 INTEGER, concept_id_2 INTEGER, relationship_id VARCHAR, "
                    "invalid_reason VARCHAR)")
        con.execute("INSERT INTO concept_relationship VALUES (311, 300, 'Is a', NULL)")  # SNOMED: no concept_ancestor rows
    con.close()


def _site_rows(n, start_id, *, year):
    visits, procs, pid = [], [], start_id * 10
    for i in range(n):
        v = start_id + i
        d = pd.Timestamp(f"{year}-03-01") + pd.Timedelta(days=i)
        visits.append((v, v, d.date(), (d + pd.Timedelta(days=3)).date()))
        procs.append((pid := pid + 1, v, 111, d.date(), v))  # every stay: a metabolic panel (lab order)
        if i % 2 == 0:
            procs.append((pid := pid + 1, v, 211, (d + pd.Timedelta(days=1)).date(), None))  # by person + date only
        if i % 4 == 0:
            procs.append((pid := pid + 1, v, 311, d.date(), v))
        procs.append((pid := pid + 1, v, 111, d.date(), v))  # duplicate row: dropped
    procs.append((pid + 1, start_id, 212, pd.Timestamp(f"{year + 1}-01-01").date(), None))  # outside the stay: not counted
    return visits, procs


def test_stay_procedures_by_visit_or_person_and_date(tmp_path):
    v, p = _site_rows(4, 1, year=2020)
    _db(tmp_path / "a.duckdb", v, p)
    con = duckdb.connect(str(tmp_path / "a.duckdb"), read_only=True)
    lng = stay_procedures(con, pd.DataFrame({"visit_occurrence_id": [1, 2, 3, 4]}))
    con.close()
    per = lng.groupby("visit_occurrence_id")["concept_id"].apply(sorted).to_dict()
    assert per == {1: [111, 211, 311], 2: [111], 3: [111, 211], 4: [111]}


def test_fit_and_encode_groups(tmp_path):
    v, p = _site_rows(20, 1, year=2020)
    _db(tmp_path / "a.duckdb", v, p)
    con = duckdb.connect(str(tmp_path / "a.duckdb"), read_only=True)
    stays = pd.DataFrame({"visit_occurrence_id": range(1, 21)})
    lng = stay_procedures(con, stays)
    with pytest.raises(ProcedureGroupsError):
        fit_procedure_groups(con, lng, [])
    spec = fit_procedure_groups(con, lng, range(1, 21), max_share=0.6)
    con.close()
    groups = {g["group_id"]: g for g in spec["groups"]}
    # 101 / 100 cover every stay (> 60%): out; 201 and 200 cover the same stays: the more general (200) is kept by id order tie-break
    # (equal share), 201 dropped as a near-duplicate; 300 comes from the 'Is a' walk (no concept_ancestor rows for SNOMED)
    assert set(groups) == {200, 300}
    assert groups[200]["class"] == "intervention" and groups[300]["class"] == "intervention"
    assert groups[200]["train_share"] == 0.5 and groups[300]["train_share"] == 0.25
    enc = encode_procedure_groups(lng, stays, spec)
    assert list(enc.columns[:6]) == ["visit_occurrence_id", "proc_n", "proc_rows", "proc_n_distinct", "proc_any", "proc_days_last_to_discharge"]
    assert enc.loc[0, ["proc_n", "proc_rows", "proc_grp_200", "proc_grp_300"]].tolist() == [3.0, 4.0, 1.0, 1.0]  # the duplicate panel row counts in proc_rows
    assert enc.loc[1, ["proc_n", "proc_grp_200", "proc_grp_300", "proc_days_last_to_discharge"]].tolist() == [1.0, 0.0, 0.0, 3.0]
    only = encode_procedure_groups(lng, stays, spec, classes=["lab_order"])
    assert [c for c in only.columns if c.startswith("proc_grp_")] == [] and only["proc_n"].sum() == 0
    with pytest.raises(ProcedureGroupsError):
        encode_procedure_groups(lng, stays, spec, classes=["surgery"])


def test_lab_order_class_from_vocabulary_domain(tmp_path):
    v, p = _site_rows(20, 1, year=2020)
    p = [r for r in p if r[2] != 111] + [(9000 + r[0], r[0], 112, r[2], r[0]) for r in v[:8]] + \
        [(9100 + r[0], r[0], 111, r[2], r[0]) for r in v[8:12]]
    _db(tmp_path / "a.duckdb", v, p)
    con = duckdb.connect(str(tmp_path / "a.duckdb"), read_only=True)
    lng = stay_procedures(con, pd.DataFrame({"visit_occurrence_id": range(1, 21)}))
    spec = fit_procedure_groups(con, lng, range(1, 21), max_share=0.6)
    con.close()
    cls = {g["group_id"]: g["class"] for g in spec["groups"]}
    assert cls[100] == "lab_order" and cls[200] == "intervention"  # 101 has the same stays as 100: the more general one is kept


def test_site_driver_fits_on_pre_cutoff_stays_only_and_never_writes(tmp_path):
    for k, (site, start, year) in enumerate((("a", 1, 2020), ("b", 1, 2022))):  # same visit ids at both sites
        v, p = _site_rows(12, start, year=year)
        _db(tmp_path / f"omop_{site}.duckdb", v, p)
        pd.DataFrame({"site_source": site, "visit_occurrence_id": [r[0] for r in v]}).to_parquet(tmp_path / f"features_{site}.parquet")
    before = {s: (tmp_path / f"omop_{s}.duckdb").stat().st_mtime_ns for s in "ab"}
    lines = []
    res = extract_site_procedure_groups(tmp_path, tmp_path, ["a", "b"], cutoff="2021-08-01", vocabulary_db=None, progress=lines.append)
    assert {s: (tmp_path / f"omop_{s}.duckdb").stat().st_mtime_ns for s in "ab"} == before
    t = res["table"]
    assert len(t) == 24 and list(t["site_source"]) == ["a"] * 12 + ["b"] * 12 and t["visit_occurrence_id"].tolist()[:2] == [1, 2]
    assert res["spec"]["n_train"] == 12  # site b's stays (2022) are after the cut-off and choose nothing
    assert res["summary"]["any_procedure_share"] == 1.0 and not any("omop_" in x for x in lines)
    assert t.loc[12, "proc_grp_200"] == 1.0  # site b is encoded with the groups fitted on site a
    save_procedure_groups(tmp_path / "out", res)
    back = load_procedure_groups(tmp_path / "out")
    pd.testing.assert_frame_equal(back, t)
    assert "members" in (tmp_path / "out" / "procedure_groups.json").read_text()


def test_script_and_several_extra_tables(tmp_path):
    import subprocess
    import sys
    from pathlib import Path

    from omop_etl.challenger import ChallengerError, load_extra_table

    v, p = _site_rows(12, 1, year=2020)
    _db(tmp_path / "omop_a.duckdb", v, p)
    pd.DataFrame({"site_source": "a", "visit_occurrence_id": [r[0] for r in v]}).to_parquet(tmp_path / "features_a.parquet")
    script = Path(__file__).resolve().parents[1] / "scripts" / "extract_procedure_groups.py"
    r = subprocess.run([sys.executable, str(script), "--db-dir", str(tmp_path), "--sites", "a", "--private-dir", str(tmp_path),
                        "--cutoff", "2021-08-01", "--out-dir", str(tmp_path / "pg"), "--vocabulary-db", "none"],
                       capture_output=True, text=True, check=True)
    assert "groups kept" in r.stdout and str(tmp_path) not in r.stdout.split("procedure groups (private")[0]
    pg = load_extra_table(tmp_path / "pg")
    assert "proc_grp_200" in pg.columns
    (tmp_path / "both").mkdir()
    for n in ("encounter_fields.parquet", "procedure_groups.parquet"):
        pg.to_parquet(tmp_path / "both" / n)
    with pytest.raises(ChallengerError):
        load_extra_table(tmp_path / "both")
