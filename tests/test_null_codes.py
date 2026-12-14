"""PCORnet null codes (NI, UN, OT, blank) are never read as real values (null-code audit, 2026-12-14). Synthetic data only.

Each test was written to fail on the code before the audit's fix (see validation/TEST_REGISTER.md, ET-25 to ET-29)."""
from __future__ import annotations

import shutil
from pathlib import Path

import duckdb
import pandas as pd
import pytest

from omop_etl import build_schema, etl_pcornet
from omop_etl.pcornet_codes import NO_INFORMATION_VALUES, PCORNET_NULL_CODES, SOP_NO_PAYER_CODES, is_no_information

SAMPLE_DIR = Path(__file__).resolve().parent / "fixtures" / "pcornet_sample"

_CONCEPTS = """
    (8554, 'percent', 'Unit', 'UCUM', 'Unit', 'S', '%', DATE '1970-01-01', DATE '2099-12-31', NULL),
    (8840, 'milligram per deciliter', 'Unit', 'UCUM', 'Unit', 'S', 'mg/dL', DATE '1970-01-01', DATE '2099-12-31', NULL),
    (9191, 'Positive', 'Meas Value', 'SNOMED', 'Qualifier Value', 'S', '10828004', DATE '1970-01-01', DATE '2099-12-31', NULL),
    (9189, 'Negative', 'Meas Value', 'SNOMED', 'Qualifier Value', 'S', '260385009', DATE '1970-01-01', DATE '2099-12-31', NULL),
    (2514406, 'Initial hospital care', 'Procedure', 'CPT4', 'CPT4', 'S', '99223', DATE '1970-01-01', DATE '2099-12-31', NULL),
    (2514404, 'Office visit', 'Procedure', 'CPT4', 'CPT4', 'S', '99213', DATE '1970-01-01', DATE '2099-12-31', NULL),
    (2718906, 'Injection, insulin', 'Procedure', 'HCPCS', 'HCPCS', 'S', 'J1815', DATE '1970-01-01', DATE '2099-12-31', NULL)"""


def _rows(db, sql):
    c = duckdb.connect(str(db), read_only=True)
    try:
        return c.execute(sql).fetchall()
    finally:
        c.close()


def _build(tmp_path, files: dict[str, str]):
    src = tmp_path / "src"
    shutil.copytree(SAMPLE_DIR, src)
    for name, text in files.items():
        (src / name).write_text(text)
    db = tmp_path / "cdm.duckdb"
    c = duckdb.connect(str(db))
    build_schema(c)
    c.execute("INSERT INTO concept VALUES " + _CONCEPTS)
    c.close()
    audits = []
    etl_pcornet(str(src), str(db), key_check="ignore", date_audit_callback=audits.extend)
    return db, audits


def test_shared_code_lists():
    assert PCORNET_NULL_CODES == ("NI", "UN", "OT")
    assert "OT" not in NO_INFORMATION_VALUES                     # "other" is information
    assert SOP_NO_PAYER_CODES == ("99", "9999")
    assert all(is_no_information(v) for v in (None, float("nan"), "", "  ", " ni", "Un", "unknown", "NULL"))
    assert not any(is_no_information(v) for v in ("OT", "HO", "05", 0))
    assert is_no_information("ot", extra=("OT",))


# (id, date, RESULT_NUM, RESULT_UNIT, RESULT_QUAL, RAW_RESULT) -> expected value_as_concept_id
_QUAL_CASES = [
    ("Q1", "2024-03-01", "", "", "NI", "POSITIVE", 9191),      # word only in RAW_RESULT, RESULT_QUAL = NI: was 0
    ("Q2", "2024-03-02", "", "", "", "Negative", 9189),        # RESULT_QUAL blank: was 0
    ("Q3", "2024-03-03", "", "", "UN", "neg", 9189),            # UN, RAW_RESULT spelling from the reviewed table
    ("Q4", "2024-03-04", "", "", "NEGATIVE", "POSITIVE", 9189),  # an informative RESULT_QUAL always wins over RAW_RESULT
    ("Q5", "2024-03-05", "", "", "OT", "see comment", 0),      # free text is never guessed
    ("Q6", "2024-03-06", "7.2", "%", "NI", "7.2", 0),          # a number: no result word, unchanged
    ("Q7", "2024-03-07", "", "", "POSITIVE", "", 9191),        # unchanged
]


def test_qualitative_result_falls_back_to_raw_result_when_result_qual_is_a_null_code(tmp_path):
    lab = ("LAB_RESULT_CM_ID,PATID,ENCOUNTERID,LAB_LOINC,RESULT_DATE,RESULT_NUM,RESULT_UNIT,RESULT_QUAL,RAW_RESULT,RAW_LAB_NAME,PROVIDERID\n"
           + "".join(f"{i},FAKE-P002,FAKE-E002,94500-6,{d},{num},{unit},{qual},{raw},Lab,FAKE-PR002\n"
                     for i, d, num, unit, qual, raw, _ in _QUAL_CASES))
    db, audits = _build(tmp_path, {"lab_result_cm.csv": lab})
    got = dict(_rows(db, "SELECT CAST(measurement_date AS VARCHAR), value_as_concept_id FROM measurement"))
    for _id, d, *_rest, expected in _QUAL_CASES:
        assert got[d] == expected, (_id, got[d])
    cm = next(a for a in audits if a["source"] == "LAB_RESULT_CM")["concept_mapping"]
    assert cm["result_unmapped_top"] == {"SEE COMMENT": 1}        # OT is not counted; the free text is


def test_null_code_units_are_no_unit_and_counted_apart(tmp_path, capsys):
    units = ["NI", "UN", " ot ", "ni", "mg/dL", "furlongs"]
    lab = ("LAB_RESULT_CM_ID,PATID,ENCOUNTERID,LAB_LOINC,RESULT_DATE,RESULT_NUM,RESULT_UNIT,RESULT_QUAL,RAW_LAB_NAME,PROVIDERID\n"
           + "".join(f"U{k},FAKE-P002,FAKE-E002,2345-7,2024-04-{k + 1:02d},100,{u},NI,Lab,FAKE-PR002\n" for k, u in enumerate(units)))
    db, audits = _build(tmp_path, {"lab_result_cm.csv": lab})
    rows = _rows(db, "SELECT unit_source_value, unit_concept_id FROM measurement ORDER BY measurement_date")
    assert [r[0] for r in rows] == units                         # the source unit text is kept as written
    assert [r[1] for r in rows] == [0, 0, 0, 0, 8840, 0]
    cm = next(a for a in audits if a["source"] == "LAB_RESULT_CM")["concept_mapping"]
    # before the audit the null codes were "units with no UCUM concept": unit_unmapped was 5 and NI topped the list
    assert cm["unit_unmapped"] == 1 and cm["unit_unmapped_top"] == {"furlongs": 1}
    assert cm["unit_null_code"] == 4
    assert "4 row(s) have NI, UN or OT as their unit" in capsys.readouterr().out


def test_pcornet_ch_procedures_map_to_cpt4_and_hcpcs(tmp_path):
    px = ("PROCEDURESID,PATID,ENCOUNTERID,PX,PX_TYPE,PX_DATE,PROVIDERID\n"
          "X1,FAKE-P001,FAKE-E001,99223,CH,2024-01-05,FAKE-PR001\n"          # PCORnet CPT/HCPCS type: was concept 0
          "X2,FAKE-P001,FAKE-E001,J1815,CH,2024-01-06,FAKE-PR001\n"          # HCPCS level II under CH
          "X3,FAKE-P002,FAKE-E002,99213, ch ,2024-02-10,FAKE-PR002\n"        # case and spaces
          "X4,FAKE-P002,FAKE-E002,99213,01,2024-02-11,FAKE-PR002\n"          # the older numeric type, unchanged
          "X5,FAKE-P002,FAKE-E002,99213,NI,2024-02-12,FAKE-PR002\n")         # no type: stays 0
    db, _ = _build(tmp_path, {"procedures.csv": px})
    got = dict(_rows(db, "SELECT CAST(procedure_date AS VARCHAR), procedure_concept_id FROM procedure_occurrence"))
    assert got == {"2024-01-05": 2514406, "2024-01-06": 2718906, "2024-02-10": 2514404, "2024-02-11": 2514404, "2024-02-12": 0}


def test_demographic_and_encounter_codes_are_trimmed_and_padded(tmp_path):
    demo = ("PATID,SEX,BIRTH_DATE,RACE,HISPANIC,PROVIDERID\n"
            "FAKE-P001, M ,1958-03-14,5,N,FAKE-PR001\n"         # race written as a number (zero lost): was 0
            "FAKE-P002,f,1972-11-02, 03 , y ,FAKE-PR002\n"      # spaces: sex and ethnicity were 0
            "FAKE-P003,NI,1980-01-01,NI,UN,\n"                  # null codes stay unknown
            "FAKE-P004,F,1980-01-01,,N,\n")                     # blank race stays 0
    enc = ("ENCOUNTERID,PATID,ENC_TYPE,ADMIT_DATE,ADMIT_TIME,DISCHARGE_DATE,DISCHARGE_TIME,PROVIDERID,FACILITYID,DISCHARGE_STATUS\n"
           "FAKE-E001,FAKE-P001, ip ,2024-01-05,08:15,2024-01-08,11:00,FAKE-PR001,FAKE-FAC01,HO\n"   # was visit concept 0
           "FAKE-E002,FAKE-P002,EI,2024-02-10,09:30,2024-02-12,10:00,FAKE-PR002,FAKE-FAC01,NI\n"
           "FAKE-E003,FAKE-P003,OT,2024-02-10,09:30,2024-02-10,10:00,,FAKE-FAC01,UN\n")
    db, _ = _build(tmp_path, {"demographic.csv": demo, "encounter.csv": enc})
    p = {r[0]: r[1:] for r in _rows(db, "SELECT person_source_value, gender_concept_id, race_concept_id, ethnicity_concept_id FROM person")}
    assert p["FAKE-P001"] == (8507, 8527, 38003564)
    assert p["FAKE-P002"] == (8532, 8516, 38003563)
    assert p["FAKE-P003"] == (0, 0, 0)
    assert p["FAKE-P004"] == (8532, 0, 38003564)
    v = dict(_rows(db, "SELECT visit_source_value, visit_concept_id FROM visit_occurrence"))
    assert v == {"FAKE-E001": 9201, "FAKE-E002": 262, "FAKE-E003": 0}


def test_unit_harmonization_reports_null_code_units_as_no_unit():
    from omop_etl.measurement_filter import harmonize_measurement_units

    con = duckdb.connect()
    con.execute("CREATE TABLE measurement (measurement_id BIGINT, person_id BIGINT, measurement_concept_id INT, value_as_number DOUBLE, "
                "unit_source_value VARCHAR, measurement_source_value VARCHAR)")
    con.execute("INSERT INTO measurement VALUES (1, 1, 3004501, 100, 'NI', '2345-7'), (2, 1, 3004501, 5.5, 'mmol/L', '2345-7'), "
                "(3, 1, 3004501, 90, NULL, '2345-7'), (4, 1, 3004501, 95, 'OT', '2345-7')")
    rep = harmonize_measurement_units(con, {"glucose": ["2345-7"]})
    status = dict(zip(rep["unit"].fillna(""), rep["status"]))
    assert status == {"NI": "no_unit", "OT": "no_unit", "": "no_unit", "mmol/L": "scaled"}   # NI / OT were "unrecognized"
    vals = dict(con.execute("SELECT measurement_id, value_as_number FROM measurement_harmonized").fetchall())
    assert vals[1] == 100 and vals[4] == 95 and round(vals[2], 3) == round(5.5 * 18.016, 3)
    con.close()


def test_generic_disposition_reads_ni_and_un_as_missing():
    from omop_etl.benchmark_features import extract_benchmark_features

    con = duckdb.connect()
    con.execute("CREATE TABLE person (person_id BIGINT, year_of_birth INT, month_of_birth INT, day_of_birth INT, gender_concept_id INT, "
                "race_concept_id INT, ethnicity_concept_id INT)")
    con.execute("INSERT INTO person SELECT i, 1960, 1, 1, 8532, 0, 0 FROM range(1, 7) t(i)")
    con.execute("CREATE TABLE visit_occurrence (visit_occurrence_id BIGINT, discharged_to_concept_id INT, discharged_to_source_value VARCHAR)")
    con.execute("INSERT INTO visit_occurrence VALUES (101, 0, 'NI'), (102, 0, ' un '), (103, 0, NULL), (104, 0, 'OT'), (105, 8536, 'HO'), "
                "(106, NULL, NULL)")
    con.execute("CREATE TABLE cohort_t AS SELECT i AS subject_id, DATE '2020-01-10' AS cohort_start_date, DATE '2020-01-15' AS cohort_end_date, "
                "100 + i AS visit_occurrence_id, 0 AS outcome_flag FROM range(1, 7) t(i)")
    kw = dict(include_labs=False, include_vitals=False, include_medications=False, include_elixhauser=False, include_utilization=False,
              include_protocol_history=False, vocabulary_db=None)
    f = extract_benchmark_features(con, "cohort_t", **kw).sort_values("visit_occurrence_id")
    # before: 101, 102 and 103 (concept 0, no information) were "other"
    assert f["disp_missing"].tolist() == [1, 1, 1, 0, 0, 1]
    assert f["disp_other"].tolist() == [0, 0, 0, 1, 0, 0]          # OT is "other"
    assert f["disp_home"].tolist() == [0, 0, 0, 0, 1, 0]
    ederri = extract_benchmark_features(con, "cohort_t", profile="ederri", **kw).sort_values("visit_occurrence_id")
    assert ederri["disp_missing"].tolist() == f["disp_missing"].tolist()   # the protocol rule agrees
    con.close()


def test_sop_99_and_9999_are_no_payer(tmp_path):
    from omop_etl.encounter_fields import backfill_encounter_fields, extract_encounter_fields

    con = duckdb.connect(str(tmp_path / "omop.duckdb"))
    con.execute("CREATE TABLE visit_occurrence AS SELECT * FROM (VALUES (1, 1, 9201, DATE '2021-01-04', DATE '2021-01-07', 'E1'), "
                "(2, 2, 9201, DATE '2021-02-06', DATE '2021-02-08', 'E2'), (3, 3, 9201, DATE '2021-03-01', DATE '2021-03-02', 'E3'), "
                "(4, 4, 9201, DATE '2021-04-01', DATE '2021-04-03', 'E4')) t(visit_occurrence_id, person_id, visit_concept_id, "
                "visit_start_date, visit_end_date, visit_source_value)")
    con.execute("ALTER TABLE visit_occurrence ADD COLUMN visit_start_datetime TIMESTAMP")
    con.execute("ALTER TABLE visit_occurrence ADD COLUMN visit_end_datetime TIMESTAMP")
    con.execute("ALTER TABLE visit_occurrence ADD COLUMN provider_id BIGINT")
    con.execute("ALTER TABLE visit_occurrence ADD COLUMN admitted_from_source_value VARCHAR")
    con.execute("ALTER TABLE visit_occurrence ADD COLUMN admitted_from_concept_id INTEGER")
    from omop_etl.build_omop_cdm import _resource_path
    import re
    ddl = Path(_resource_path("extdata", "5.4", "duckdb", "OMOPCDM_duckdb_5.4_ddl.sql")).read_text(encoding="utf-8")
    for t in ("payer_plan_period", "cost", "provider"):
        m = re.search(r"CREATE TABLE @cdmDatabaseSchema\." + t + r" \((.*?)\);", ddl, flags=re.S)
        con.execute(f"CREATE TABLE {t} ({m.group(1)})")
    raw = tmp_path / "ENCOUNTER.csv"
    raw.write_text("ENCOUNTERID,PATID,ENC_TYPE,ADMIT_DATE,DISCHARGE_DATE,PAYER_TYPE_PRIMARY\n"
                   "E1,P1,IP,2021-01-04,2021-01-07,9999\nE2,P2,IP,2021-02-06,2021-02-08,99\n"
                   "E3,P3,IP,2021-03-01,2021-03-02,98\nE4,P4,IP,2021-04-01,2021-04-03,11\n")
    backfill_encounter_fields(con, raw)
    got = extract_encounter_fields(con, pd.DataFrame({"visit_occurrence_id": [1, 2, 3, 4]}))["payer_group"].tolist()
    # before: 9999 and 99 were the "other" group (first digit 9); 98 "other specified" is a real other payer
    assert got[:2] == [None, None] and got[2:] == ["other", "medicare"]
    con.close()


# ---- Kyle's answers to the five open questions (2026-12-14): OMOP / PCORnet / data-science standards ----

def _gender_concept_con():
    con = duckdb.connect()
    con.execute("CREATE TABLE person (person_id BIGINT, year_of_birth INT, month_of_birth INT, day_of_birth INT, gender_concept_id INT, "
                "race_concept_id INT, ethnicity_concept_id INT)")
    # male, female, concept 0 (PCORnet NI / UN / OT / A), 8551 UNKNOWN, 8521 OTHER (older builds)
    con.execute("INSERT INTO person VALUES (1, 1960, 1, 1, 8507, 0, 0), (2, 1960, 1, 1, 8532, 0, 0), (3, 1960, 1, 1, 0, 0, 0), "
                "(4, 1960, 1, 1, 8551, 0, 0), (5, 1960, 1, 1, 8521, 0, 0)")
    con.execute("CREATE TABLE cohort_t AS SELECT i AS subject_id, DATE '2020-01-10' AS cohort_start_date, DATE '2020-01-15' AS cohort_end_date, "
                "100 + i AS visit_occurrence_id, 0 AS outcome_flag FROM range(1, 6) t(i)")
    return con


_DEMOGRAPHICS_ONLY_KW = dict(include_disposition=False, include_labs=False, include_vitals=False, include_medications=False, include_elixhauser=False,
               include_utilization=False, include_protocol_history=False, vocabulary_db=None)


def test_unknown_sex_is_its_own_category_not_male():
    from omop_etl.benchmark_features import extract_benchmark_features

    con = _gender_concept_con()
    f = extract_benchmark_features(con, "cohort_t", **_DEMOGRAPHICS_ONLY_KW).sort_values("visit_occurrence_id")
    assert f["female"].tolist() == [0, 1, 0, 0, 0]
    assert f["sex_unknown"].tolist() == [0, 0, 1, 1, 1]          # before: no indicator, all three read as male
    assert f.attrs["sex_unknown_n"] == 3
    # the eDERRI profile (the paper) uses the indicator too since Kyle's decision of 2026-12-14
    e = extract_benchmark_features(con, "cohort_t", profile="ederri", **_DEMOGRAPHICS_ONLY_KW)
    assert int(e["sex_unknown"].sum()) == 3
    # the old rule, to reproduce an earlier run
    old = extract_benchmark_features(con, "cohort_t", profile="ederri", unknown_sex="male", **_DEMOGRAPHICS_ONLY_KW)
    old = old.sort_values("visit_occurrence_id")
    assert "sex_unknown" not in old.columns and old["female"].tolist() == [0, 1, 0, 0, 0] and old.attrs["sex_unknown_n"] == 3
    with pytest.raises(ValueError, match="unknown_sex"):
        extract_benchmark_features(con, "cohort_t", unknown_sex="drop", **_DEMOGRAPHICS_ONLY_KW)
    con.close()


def test_table1_and_regression_show_unknown_sex_apart_from_male():
    from omop_etl.manuscript_tables import manuscript_frame, manuscript_table1

    df = pd.DataFrame({"female": [0, 1, 0, 0, 1, 0], "sex_unknown": [0, 0, 1, 0, 0, 0], "readmitted_30d": [0, 1, 0, 1, 0, 0]})
    assert manuscript_frame(df)["m_sex"].tolist() == ["Male", "Female", "Unknown", "Male", "Female", "Male"]
    t1 = manuscript_table1(df, min_cell=None)
    labels = t1.iloc[:, 0].astype(str).tolist()
    assert "Sex: Unknown" in labels
    # without the indicator (the eDERRI rule) the table is as before: no Unknown row
    labels_old = manuscript_table1(df.drop(columns="sex_unknown"), min_cell=None).iloc[:, 0].astype(str).tolist()
    assert "Sex: Unknown" not in labels_old


def test_implausible_days_supply_is_missing_and_counted(tmp_path):
    disp = ("DISPENSINGID,PATID,DISPENSING_DATE,RAW_RX_NDC,DISPENSING_SUP,DISPENSING_TYPE\n"
            "FAKE-D1,FAKE-P001,2024-01-10,00000000001,30,RX\n"      # kept: ends day 30
            "FAKE-D2,FAKE-P001,2024-01-10,00000000001,999,RX\n"     # was: 999-day exposure
            "FAKE-D3,FAKE-P001,2024-01-10,00000000001,0,RX\n"
            "FAKE-D4,FAKE-P001,2024-01-10,00000000001,-5,RX\n"
            "FAKE-D5,FAKE-P001,2024-01-10,00000000001,365,RX\n"     # the DQD upper limit itself is plausible
            "FAKE-D6,FAKE-P001,2024-01-10,00000000001,NI,RX\n")     # not a number: missing, as before, not counted
    db, audits = _build(tmp_path, {"dispensing.csv": disp})
    ends = sorted(_rows(db, "SELECT days_supply, CAST(drug_exposure_end_date AS VARCHAR) FROM drug_exposure "
                            "WHERE drug_type_concept_id = 38000175"), key=lambda r: (r[0] is None, r[0] or 0, r[1]))
    assert ends == [(30, "2024-02-08"), (365, "2025-01-08"), (None, "2024-01-10"), (None, "2024-01-10"),
                    (None, "2024-01-10"), (None, "2024-01-10")]
    disp_audit = next(a for a in audits if a["source"] == "DISPENSING")
    assert disp_audit["days_supply_implausible"] == 3


def test_deaths_without_a_usable_date_are_counted_not_dated(tmp_path, capsys):
    death = ("PATID,DEATH_DATE,DEATH_SOURCE\n"
             "FAKE-P001,2024-12-01,L\n"
             "FAKE-P002,NI,L\n"
             "FAKE-P003,not a date,L\n")
    db, audits = _build(tmp_path, {"death.csv": death})
    assert _rows(db, "SELECT count(*) FROM death")[0][0] == 1        # no date is invented
    d = next(a for a in audits if a["source"] == "DEATH")
    assert (d["dropped_undated"], d["dropped_null_code_date"], d["dropped_unreadable_date"]) == (2, 1, 1)
    out = capsys.readouterr()
    assert "no usable date" in out.out + out.err


def test_migrated_dispensing_rule_matches_a_fresh_build():
    from omop_etl.db_build import _step_dispensing

    con = duckdb.connect()
    con.execute("CREATE TABLE drug_exposure (drug_exposure_id BIGINT, drug_type_concept_id INT, drug_exposure_start_date DATE, "
                "drug_exposure_end_date DATE, drug_exposure_end_datetime TIMESTAMP, days_supply INT)")
    con.execute("INSERT INTO drug_exposure VALUES (1, 38000175, DATE '2024-01-10', DATE '2024-02-08', NULL, 30), "
                "(2, 38000175, DATE '2024-01-10', DATE '2026-10-04', NULL, 999), (3, 38000175, DATE '2024-01-10', DATE '2024-01-10', NULL, 0)")
    assert _step_dispensing(con)["rows_changed"] == 2
    got = con.execute("SELECT drug_exposure_id, days_supply, CAST(drug_exposure_end_date AS VARCHAR) FROM drug_exposure ORDER BY 1").fetchall()
    assert got == [(1, 30, "2024-02-08"), (2, None, "2024-01-10"), (3, None, "2024-01-10")]
    con.close()


def _pdx_con():
    con = duckdb.connect()
    con.execute("CREATE TABLE visit_occurrence (visit_occurrence_id BIGINT, person_id BIGINT, visit_concept_id INT, visit_start_date DATE, "
                "visit_end_date DATE)")
    con.execute("INSERT INTO visit_occurrence VALUES (100, 1, 9201, DATE '2020-01-10', DATE '2020-01-15'), "
                "(200, 2, 9201, DATE '2020-01-10', DATE '2020-01-15')")
    con.execute("CREATE TABLE condition_occurrence (person_id BIGINT, condition_concept_id INT, condition_start_date DATE, "
                "condition_source_value VARCHAR, visit_occurrence_id BIGINT, condition_status_source_value VARCHAR)")
    con.execute("""INSERT INTO condition_occurrence VALUES
        (1, 1, DATE '2020-01-10', 'I50.9', 100, 'P'), (1, 2, DATE '2020-01-10', 'E11.9', 100, 'S'),
        (2, 1, DATE '2020-01-10', 'I50.9', 200, 'UN'), (2, 2, DATE '2020-01-10', 'E11.9', 200, 'NI')""")
    con.execute("CREATE TABLE observation (person_id BIGINT, observation_concept_id INT, observation_date DATE)")
    cohort = pd.DataFrame({"row_id": [0, 1], "subject_id": [1, 2], "cohort_start_date": pd.to_datetime(["2020-01-10"] * 2),
                           "cohort_end_date": pd.to_datetime(["2020-01-15"] * 2), "visit_occurrence_id": [100, 200]})
    return con, cohort


def test_stay_with_no_principal_diagnosis_gets_an_indicator_and_the_count_is_unchanged():
    from omop_etl.benchmark_features import extract_protocol_history_features

    con, cohort = _pdx_con()
    old = extract_protocol_history_features(con, cohort)                       # the paper's rule: no flag
    assert old["n_secondary_dx"].tolist() == [1, 2] and "principal_dx_missing" not in old.columns
    assert old.attrs["principal_dx_missing_n"] == 1                            # PDX UN / NI: counted either way
    new = extract_protocol_history_features(con, cohort, missing_principal_dx="indicator")
    assert new["n_secondary_dx"].tolist() == [1, 2]                            # the count itself does not move
    assert new["principal_dx_missing"].tolist() == [0, 1]
    with pytest.raises(ValueError, match="missing_principal_dx"):
        extract_protocol_history_features(con, cohort, missing_principal_dx="drop")
    con.close()


def test_missing_principal_dx_indicator_is_the_default_for_every_profile():
    from omop_etl.benchmark_features import extract_benchmark_features

    con, cohort = _pdx_con()
    con.execute("CREATE TABLE person (person_id BIGINT, year_of_birth INT, month_of_birth INT, day_of_birth INT, gender_concept_id INT, "
                "race_concept_id INT, ethnicity_concept_id INT)")
    con.execute("INSERT INTO person VALUES (1, 1960, 1, 1, 8507, 0, 0), (2, 1960, 1, 1, 8532, 0, 0)")
    con.execute("CREATE TABLE cohort_t AS SELECT * EXCLUDE (row_id), 0 AS outcome_flag FROM cohort")
    kw = dict(_DEMOGRAPHICS_ONLY_KW, include_protocol_history=True)
    generic = extract_benchmark_features(con, "cohort_t", **kw)
    assert generic["principal_dx_missing"].tolist() == [0, 1] and generic.attrs["principal_dx_missing_n"] == 1
    paper = extract_benchmark_features(con, "cohort_t", profile="ederri", **kw)          # switched 2026-12-14 (Kyle)
    assert paper["principal_dx_missing"].tolist() == [0, 1]
    old = extract_benchmark_features(con, "cohort_t", profile="ederri", missing_principal_dx="count_all", **kw)
    assert "principal_dx_missing" not in old.columns and old.attrs["principal_dx_missing_n"] == 1
    assert old["n_secondary_dx"].tolist() == paper["n_secondary_dx"].tolist() == [1, 2]
    con.close()


def test_table1_and_regression_show_stays_with_no_principal_diagnosis():
    from omop_etl.manuscript_tables import manuscript_table1

    df = pd.DataFrame({"n_secondary_dx": [3, 5, 2, 4], "principal_dx_missing": [0, 1, 0, 0], "readmitted_30d": [0, 1, 0, 1]})
    labels = manuscript_table1(df, min_cell=None).iloc[:, 0].astype(str).tolist()
    assert "No Principal Diagnosis Recorded" in labels
    assert "No Principal Diagnosis Recorded" not in manuscript_table1(df.drop(columns="principal_dx_missing"),
                                                                      min_cell=None).iloc[:, 0].astype(str).tolist()


def _pdx_dated_before_admission_con():
    """Stay 1: its principal diagnosis is on the index visit but dated the day before admission (an ED arrival); stay 2: a
    principal diagnosis dated before admission with no visit id; stay 3: a principal diagnosis on another visit, dated inside
    the stay; stay 4: a principal diagnosis on the index visit dated after discharge (C510 review, 2026-12-14)."""
    con = duckdb.connect()
    con.execute("CREATE TABLE visit_occurrence (visit_occurrence_id BIGINT, person_id BIGINT, visit_concept_id INT, "
                "visit_start_date DATE, visit_end_date DATE)")
    con.execute("INSERT INTO visit_occurrence VALUES " + ", ".join(
        f"({100 * p}, {p}, 9201, DATE '2020-01-10', DATE '2020-01-15')" for p in (1, 2, 3, 4)) + ", (301, 3, 9202, DATE '2020-01-12', DATE '2020-01-12')")
    con.execute("CREATE TABLE condition_occurrence (person_id BIGINT, condition_concept_id INT, condition_start_date DATE, "
                "condition_source_value VARCHAR, visit_occurrence_id BIGINT, condition_status_source_value VARCHAR)")
    con.execute("""INSERT INTO condition_occurrence VALUES
        (1, 1, DATE '2020-01-09', 'I50.9', 100, 'P'), (1, 2, DATE '2020-01-10', 'E11.9', 100, 'S'),
        (2, 1, DATE '2020-01-09', 'I50.9', NULL, 'P'), (2, 2, DATE '2020-01-10', 'E11.9', 200, 'S'),
        (3, 1, DATE '2020-01-12', 'I50.9', 301, 'P'), (3, 2, DATE '2020-01-10', 'E11.9', 300, 'S'),
        (4, 1, DATE '2020-01-16', 'I50.9', 400, 'P'), (4, 2, DATE '2020-01-10', 'E11.9', 400, 'S')""")
    con.execute("CREATE TABLE observation (person_id BIGINT, observation_concept_id INT, observation_date DATE)")
    cohort = pd.DataFrame({"row_id": [0, 1, 2, 3], "subject_id": [1, 2, 3, 4],
                           "cohort_start_date": pd.to_datetime(["2020-01-10"] * 4),
                           "cohort_end_date": pd.to_datetime(["2020-01-15"] * 4), "visit_occurrence_id": [100, 200, 300, 400]})
    return con, cohort


def test_principal_diagnosis_on_the_index_visit_counts_whatever_its_date():
    from omop_etl.benchmark_features import extract_protocol_history_features

    con, cohort = _pdx_dated_before_admission_con()
    new = extract_protocol_history_features(con, cohort, missing_principal_dx="indicator")
    # on the index visit (before admission, after discharge): found; no visit id and before admission, or another visit: not
    assert new["principal_dx_missing"].tolist() == [0, 1, 1, 0]
    assert new.attrs["principal_dx_missing_n"] == 2
    old = extract_protocol_history_features(con, cohort, missing_principal_dx="indicator", principal_dx_rule="stay_dates")
    assert old["principal_dx_missing"].tolist() == [1, 1, 1, 1]                 # the 0.51.0 rule (C510)
    assert old.attrs["principal_dx_missing_n"] == 4
    assert new["n_secondary_dx"].tolist() == old["n_secondary_dx"].tolist()     # the count does not move
    plain = extract_protocol_history_features(con, cohort)                       # count_all: no column, the count follows the rule
    assert "principal_dx_missing" not in plain.columns and plain.attrs["principal_dx_missing_n"] == 2
    with pytest.raises(ValueError, match="principal_dx_rule"):
        extract_protocol_history_features(con, cohort, principal_dx_rule="any_date")
    # without visit ids on the cohort there is no index visit to look at: the dates decide, as before
    by_date = extract_protocol_history_features(con, cohort.drop(columns="visit_occurrence_id"), missing_principal_dx="indicator")
    assert by_date["principal_dx_missing"].tolist() == [1, 1, 0, 1]
    con.close()


def test_principal_dx_rule_reaches_extract_benchmark_features():
    from omop_etl.benchmark_features import extract_benchmark_features

    con, cohort = _pdx_dated_before_admission_con()
    con.execute("CREATE TABLE person (person_id BIGINT, year_of_birth INT, month_of_birth INT, day_of_birth INT, gender_concept_id INT, "
                "race_concept_id INT, ethnicity_concept_id INT)")
    con.execute("INSERT INTO person VALUES " + ", ".join(f"({p}, 1960, 1, 1, 8507, 0, 0)" for p in (1, 2, 3, 4)))
    con.execute("CREATE TABLE cohort_t AS SELECT * EXCLUDE (row_id), 0 AS outcome_flag FROM cohort")
    kw = dict(_DEMOGRAPHICS_ONLY_KW, include_protocol_history=True, profile="ederri")
    paper = extract_benchmark_features(con, "cohort_t", **kw).sort_values("visit_occurrence_id")
    assert paper["principal_dx_missing"].tolist() == [0, 1, 1, 0]
    old = extract_benchmark_features(con, "cohort_t", principal_dx_rule="stay_dates", **kw).sort_values("visit_occurrence_id")
    assert old["principal_dx_missing"].tolist() == [1, 1, 1, 1]
    with pytest.raises(ValueError, match="principal_dx_rule"):
        extract_benchmark_features(con, "cohort_t", principal_dx_rule="x", **kw)
    con.close()
