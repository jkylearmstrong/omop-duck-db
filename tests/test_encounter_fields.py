"""Encounter fields (payer, DRG, visit times, admitting source, provider specialty) for the deep-model / champion track. Synthetic data only."""
from __future__ import annotations

import duckdb
import numpy as np
import pandas as pd
import pytest

from omop_etl.encounter_fields import (EncounterFieldsError, PRIMARY_PAYER_PLAN, backfill_encounter_fields, encode_encounter_fields,
                                       extract_encounter_fields, extract_site_encounter_fields, join_encounter_fields,
                                       load_encounter_fields, save_encounter_fields, stay_overlay)

VOCAB = [  # concept_id, name, vocabulary, code, standard
    (1001, "Medicare", "SOP", "1", "S"), (1002, "Medicare FFS", "SOP", "11", "S"), (1005, "Private health insurance", "SOP", "5", "S"),
    (2001, "Heart failure and shock w MCC", "DRG", "291", "S"), (2002, "Heart failure and shock w CC", "DRG", "292", "S"),
    (2003, "Major joint replacement w/o MCC", "DRG", "470", "S"),
    (3005, "Diseases & disorders of the circulatory system", "MDC", "05", "S"), (3008, "Musculoskeletal system", "MDC", "08", "S"),
    (4001, "Internal Medicine", "NUCC", "207R00000X", "S"), (4002, "Cardiovascular Disease", "NUCC", "207RC0000X", "S"),
    (4003, "Orthopaedic Surgery", "NUCC", "207X00000X", "S"),
]


def _ddl(con, tables):
    import re
    from pathlib import Path
    from omop_etl.build_omop_cdm import _resource_path

    text = Path(_resource_path("extdata", "5.4", "duckdb", "OMOPCDM_duckdb_5.4_ddl.sql")).read_text(encoding="utf-8")
    for t in tables:
        m = re.search(r"CREATE TABLE @cdmDatabaseSchema\." + t + r" \((.*?)\);", text, flags=re.S)
        con.execute(f"CREATE TABLE {t} ({m.group(1)})")


def _site_db(path, *, with_vocab=True):
    con = duckdb.connect(str(path))
    _ddl(con, ["visit_occurrence", "provider", "payer_plan_period", "cost"])
    if with_vocab:
        con.execute("CREATE TABLE concept (concept_id INTEGER, concept_name VARCHAR, domain_id VARCHAR, vocabulary_id VARCHAR, concept_class_id VARCHAR, "
                    "standard_concept VARCHAR, concept_code VARCHAR, valid_start_date DATE, valid_end_date DATE, invalid_reason VARCHAR)")
        con.executemany("INSERT INTO concept VALUES (?, ?, 'X', ?, 'X', ?, ?, DATE '1970-01-01', DATE '2099-12-31', NULL)",
                        [(i, n, v, s, c) for i, n, v, c, s in VOCAB])
        con.execute("CREATE TABLE concept_relationship (concept_id_1 INTEGER, concept_id_2 INTEGER, relationship_id VARCHAR, valid_start_date DATE, "
                    "valid_end_date DATE, invalid_reason VARCHAR)")
        con.execute("INSERT INTO concept_relationship VALUES (2001, 3005, 'Is a', NULL, NULL, NULL), (2002, 3005, 'Is a', NULL, NULL, NULL), "
                    "(2003, 3008, 'Is a', NULL, NULL, NULL)")
        con.execute("CREATE TABLE concept_ancestor (ancestor_concept_id INTEGER, descendant_concept_id INTEGER, min_levels_of_separation INTEGER, "
                    "max_levels_of_separation INTEGER)")
        con.execute("INSERT INTO concept_ancestor VALUES (1001, 1001, 0, 0), (1002, 1002, 0, 0), (1001, 1002, 1, 1), (1005, 1005, 0, 0)")
    visits = [  # id, person, start, end, start_dt, end_dt, provider, source
        (1, 1, "2021-01-04", "2021-01-07", "2021-01-04 00:00:00", "2021-01-07 00:00:00", None, "E1"),
        (2, 2, "2021-02-06", "2021-02-08", "2021-02-06 00:00:00", "2021-02-08 00:00:00", 10, "E2"),
        (3, 3, "2021-03-01", "2021-03-02", "2021-03-01 09:30:00", "2021-03-02 00:00:00", None, "E3"),
        (4, 4, "2021-04-01", "2021-04-03", None, None, None, "E4"),
        (5, 5, "2021-05-01", "2021-05-02", None, None, None, "NOT_IN_RAW"),
    ]
    for v in visits:
        con.execute("INSERT INTO visit_occurrence (visit_occurrence_id, person_id, visit_concept_id, visit_start_date, visit_end_date, "
                    "visit_start_datetime, visit_end_datetime, visit_type_concept_id, provider_id, visit_source_value) "
                    "VALUES (?, ?, 9201, ?, ?, ?, ?, 32827, ?, ?)", list(v[:6]) + [v[6], v[7]])
    con.execute("INSERT INTO provider (provider_id, provider_source_value, specialty_concept_id) VALUES (10, 'PR10', 0), (11, 'PR11', 0)")
    con.close()


ENC = """ENCOUNTERID,PATID,ENC_TYPE,ADMIT_DATE,ADMIT_TIME,DISCHARGE_DATE,DISCHARGE_TIME,ADMITTING_SOURCE,PAYER_TYPE_PRIMARY,PAYER_TYPE_SECONDARY,DRG,DRG_TYPE,PROVIDERID
E1,P1,IP,2021-01-04,14:20,2021-01-07,11:05,ED,11,,291,02,PR11
E2,P2,IP,2021-02-06,0830,2021-02-08,16:00,HO,5,1,470,02,PR10
E3,P3,IP,2021-03-01,07:00,2021-03-02,12:00,NI,NI,,92,01,
E4,P4,EI,2021-04-01,,2021-04-03,,XX,UN,,,,
E4,P4,EI,2021-04-01,,2021-04-03,,XX,UN,,,,
"""
PROV = """PROVIDERID,PROVIDER_SPECIALTY_PRIMARY
PR10,207X00000X
PR11,207RC0000X
"""


@pytest.fixture()
def site(tmp_path):
    _site_db(tmp_path / "omop_a.duckdb")
    (tmp_path / "ENCOUNTER.csv").write_text(ENC)
    (tmp_path / "PROVIDER.csv").write_text(PROV)
    return tmp_path


def test_dry_run_counts_and_writes_nothing(site):
    con = duckdb.connect(str(site / "omop_a.duckdb"), read_only=True)
    r = backfill_encounter_fields(con, site / "ENCOUNTER.csv", provider=site / "PROVIDER.csv", dry_run=True)
    assert r["matched"] == 4
    assert (r["times_start"], r["times_end"]) == (2, 3)  # visit 3 start already timed; visit 4 has no raw time
    assert (r["admitted_from"], r["payer_primary"], r["payer_secondary"], r["drg"], r["drg_concept"]) == (3, 2, 1, 3, 2)
    assert (r["provider_specialty"], r["visit_provider"]) == (2, 1)
    assert con.execute("SELECT count(*) FROM payer_plan_period").fetchone()[0] == 0
    con.close()


def test_backfill_writes_cdm_places_and_is_idempotent(site):
    con = duckdb.connect(str(site / "omop_a.duckdb"))
    first = backfill_encounter_fields(con, site / "ENCOUNTER.csv", provider=site / "PROVIDER.csv")
    v = con.execute("SELECT visit_occurrence_id, CAST(visit_start_datetime AS VARCHAR), CAST(visit_end_datetime AS VARCHAR), admitted_from_source_value, "
                    "provider_id FROM visit_occurrence ORDER BY 1").fetchall()
    assert v[0] == (1, "2021-01-04 14:20:00", "2021-01-07 11:05:00", "ED", 11)
    assert v[1][1:4] == ("2021-02-06 08:30:00", "2021-02-08 16:00:00", "HO") and v[1][4] == 10
    assert v[2][1] == "2021-03-01 09:30:00"  # an existing time of day is never overwritten
    assert v[3][3] == "XX" and v[4][1] is None
    pay = con.execute("SELECT person_id, payer_concept_id, payer_source_value, plan_source_value FROM payer_plan_period ORDER BY 1, 4").fetchall()
    assert pay == [(1, 1002, "11", PRIMARY_PAYER_PLAN), (2, 1005, "5", PRIMARY_PAYER_PLAN), (2, 1001, "1", "PCORnet PAYER_TYPE_SECONDARY")]
    cost = con.execute("SELECT cost_event_id, cost_domain_id, drg_concept_id, drg_source_value FROM cost ORDER BY 1").fetchall()
    assert cost == [(1, "Visit", 2001, "291"), (2, "Visit", 2003, "470"), (3, "Visit", 0, "092")]  # CMS-DRG (type 01): source only
    assert con.execute("SELECT provider_id, specialty_concept_id FROM provider ORDER BY 1").fetchall() == [(10, 4003), (11, 4002)]
    again = backfill_encounter_fields(con, site / "ENCOUNTER.csv", provider=site / "PROVIDER.csv")
    assert first["matched"] == again["matched"] == 4
    assert all(again[k] == 0 for k in again if k != "matched")
    con.close()


def test_extract_and_encode(site):
    con = duckdb.connect(str(site / "omop_a.duckdb"))
    backfill_encounter_fields(con, site / "ENCOUNTER.csv", provider=site / "PROVIDER.csv")
    stays = pd.DataFrame({"visit_occurrence_id": [2, 1, 4, 5, 99]})
    raw = extract_encounter_fields(con, stays)
    con.close()
    assert list(raw["visit_occurrence_id"]) == [2, 1, 4, 5, 99]
    r = raw.set_index("visit_occurrence_id")
    assert r.loc[1, "admit_hour"] == 14 and r.loc[1, "discharge_hour"] == 11 and r.loc[1, "los_hours"] == pytest.approx(3 * 24 - 3.25)
    assert np.isnan(r.loc[4, "admit_hour"]) and np.isnan(r.loc[4, "los_hours"])  # no time of day: missing, not midnight
    assert r.loc[2, "admit_weekend"] == 1.0 and r.loc[1, "admit_weekend"] == 0.0  # 2021-02-06 was a Saturday
    assert (r.loc[1, "payer_group"], r.loc[2, "payer_group"]) == ("medicare", "private")
    assert (r.loc[2, "payer_secondary_any"], r.loc[1, "payer_secondary_any"]) == (1.0, 0.0)
    assert (r.loc[1, "mdc"], r.loc[2, "mdc"], r.loc[1, "drg_severity"], r.loc[2, "drg_severity"]) == ("05", "08", 2.0, 0.0)
    assert (r.loc[1, "drg_missing"], r.loc[4, "drg_missing"]) == (0.0, 1.0)
    assert (r.loc[1, "specialty"], r.loc[2, "specialty"]) == ("207R00000X", "207X00000X")  # cardiology rolls up to internal medicine
    assert (r.loc[1, "admit_source"], r.loc[4, "admit_source"]) == ("ED", "OTHER")
    assert pd.isna(r.loc[5, "admit_source"]) and pd.isna(r.loc[99, "payer_group"])
    enc, cats = encode_encounter_fields(raw, min_share=0.3)
    assert cats["payer_group"] == [] and cats["admit_source"] == []  # each value is 1 of 5 stays (20%)
    assert enc["payer_missing"].tolist() == [0, 0, 1, 1, 1]
    enc2, cats2 = encode_encounter_fields(raw, min_share=0.0)
    assert {"payer_medicare", "payer_private", "mdc_05", "mdc_08", "spec_207r00000x", "admit_src_ed", "admit_src_other"} <= set(enc2.columns)
    again, _ = encode_encounter_fields(raw.iloc[:1], categories=cats2)
    assert list(again.columns) == list(enc2.columns)  # fitted categories fix the columns for a new site


def test_sop_fallback_without_vocabulary(tmp_path):
    _site_db(tmp_path / "omop_a.duckdb", with_vocab=False)
    (tmp_path / "ENCOUNTER.csv").write_text(ENC)
    con = duckdb.connect(str(tmp_path / "omop_a.duckdb"))
    r = backfill_encounter_fields(con, tmp_path / "ENCOUNTER.csv")
    assert r["payer_primary"] == 2 and r["drg_concept"] == 0
    raw = extract_encounter_fields(con, pd.DataFrame({"visit_occurrence_id": [1, 2]}))
    assert raw["payer_group"].tolist() == ["medicare", "private"]  # first digit of the SOP code = its top level
    assert raw["mdc"].isna().all() and raw["drg_missing"].tolist() == [0.0, 0.0]
    con.close()


def test_overlay_never_writes_the_site_db_and_site_driver(site):
    db = site / "omop_a.duckdb"
    before = db.stat().st_mtime_ns
    feats = pd.DataFrame({"person_id": [1, 2, 3, 4], "visit_occurrence_id": [1, 2, 3, 4], "site_source": "a"})
    feats.to_parquet(site / "features_a.parquet")
    (site / "ENC_OLD.csv").write_text("ENCOUNTERID,ADMIT_DATE\nZZ,2020-01-01\n")
    res = extract_site_encounter_fields(site, site, ["a"], encounter={"a": [site / "ENC_OLD.csv", site / "ENCOUNTER.csv"]},
                                        provider={"a": site / "PROVIDER.csv"}, min_share=0.0, vocabulary_db=None)
    assert db.stat().st_mtime_ns == before
    con = duckdb.connect(str(db), read_only=True)
    assert con.execute("SELECT count(*) FROM payer_plan_period").fetchone()[0] == 0
    con.close()
    t = res["table"]
    assert list(t["visit_occurrence_id"]) == [1, 2, 3, 4] and (t["site_source"] == "a").all()
    assert res["summary"]["sites"][0]["match_share"] == 1.0  # the matching extract version was chosen
    assert t.loc[0, "payer_medicare"] == 1.0 and t.loc[0, "mdc_05"] == 1.0
    save_encounter_fields(site / "out", res)
    back = load_encounter_fields(site / "out")
    frame = feats.assign(readmitted_30d=[0, 1, 0, 1])
    joined, cols = join_encounter_fields(frame, back)
    assert len(cols) == back.shape[1] - 2 and joined["admit_hour"].tolist()[:2] == [14, 8]
    with pytest.raises(EncounterFieldsError):
        join_encounter_fields(frame.assign(visit_occurrence_id=[7, 8, 9, 10]), back)
    lines = []  # E10b: --match-enough stops at the first good version; progress lines carry positions and shares, never names
    res2 = extract_site_encounter_fields(site, site, ["a"], encounter={"a": [site / "ENCOUNTER.csv", site / "ENC_OLD.csv"]},
                                         min_share=0.0, vocabulary_db=None, match_enough=0.99, progress=lines.append)
    assert res2["summary"]["sites"][0]["chosen_index"] == 0 and len(lines) == 2
    assert lines[0].startswith("site 1 of 1: version 1 of 2 matches 100.0%") and lines[1].startswith("site 1 of 1 done")
    assert not any("ENC" in x or str(site) in x for x in lines)
    lines.clear()  # a single candidate is not read twice: its match share comes from the backfill
    res3 = extract_site_encounter_fields(site, site, ["a"], encounter={"a": [site / "ENCOUNTER.csv"]}, min_share=0.0, vocabulary_db=None,
                                         progress=lines.append)
    assert res3["summary"]["sites"][0]["match_share"] == 1.0 and res3["summary"]["sites"][0]["chosen_index"] == 0
    assert lines[0].startswith("site 1 of 1: version 1 of 1 matches 100.0%")
    pd.testing.assert_frame_equal(res3["table"], res2["table"])


def test_overlay_widens_ids_for_64_bit_keys(tmp_path):
    """E10 (real data): hashed 64-bit visit / person ids overflowed the INTEGER id columns of the overlay's cost table."""
    con = duckdb.connect(str(tmp_path / "omop_a.duckdb"))
    con.execute("CREATE TABLE visit_occurrence (visit_occurrence_id BIGINT, person_id BIGINT, visit_concept_id INTEGER, visit_start_date DATE, "
                "visit_end_date DATE, visit_start_datetime TIMESTAMP, visit_end_datetime TIMESTAMP, provider_id BIGINT, visit_source_value VARCHAR)")
    big_v, big_p = 7_000_000_000_000_000_001, 6_000_000_000_000_000_002
    con.execute("INSERT INTO visit_occurrence VALUES (?, ?, 9201, DATE '2021-01-04', DATE '2021-01-07', NULL, NULL, NULL, 'E1')", [big_v, big_p])
    con.execute("CREATE TABLE cost (cost_id INTEGER, cost_event_id INTEGER, cost_domain_id VARCHAR, cost_type_concept_id INTEGER, "
                "drg_concept_id INTEGER, drg_source_value VARCHAR)")  # a site builder's narrow ids
    con.close()
    (tmp_path / "ENCOUNTER.csv").write_text(ENC)
    ov = stay_overlay(tmp_path / "omop_a.duckdb", pd.DataFrame({"visit_occurrence_id": [big_v]}), vocabulary_db=None)
    r = backfill_encounter_fields(ov, tmp_path / "ENCOUNTER.csv")
    assert (r["matched"], r["drg"], r["payer_primary"]) == (1, 1, 1)
    assert ov.execute("SELECT cost_event_id FROM cost").fetchone()[0] == big_v
    assert ov.execute("SELECT person_id FROM payer_plan_period").fetchone()[0] == big_p
    raw = extract_encounter_fields(ov, pd.DataFrame({"visit_occurrence_id": [big_v]}))
    assert raw.loc[0, "payer_group"] == "medicare" and raw.loc[0, "drg_missing"] == 0.0
    ov.close()


def test_nulls_from_real_site_tables_do_not_break_extraction(tmp_path):
    """E10 (real data): pd.NA from nullable integer columns (payer without concept, secondary-only payer, DRG without concept, untimed visits)."""
    _site_db(tmp_path / "omop_a.duckdb", with_vocab=False)
    con = duckdb.connect(str(tmp_path / "omop_a.duckdb"))
    con.execute("INSERT INTO payer_plan_period (payer_plan_period_id, person_id, payer_plan_period_start_date, payer_plan_period_end_date, "
                "payer_concept_id, payer_source_value, plan_source_value) VALUES "
                "(1, 1, DATE '2021-01-04', DATE '2021-01-07', NULL, '21', 'PCORnet PAYER_TYPE_PRIMARY'), "
                "(2, 2, DATE '2021-02-06', DATE '2021-02-08', NULL, '5', 'PCORnet PAYER_TYPE_SECONDARY'), "
                "(3, 3, DATE '2021-03-01', DATE '2021-03-02', NULL, NULL, 'PCORnet PAYER_TYPE_PRIMARY')")
    con.execute("INSERT INTO cost (cost_id, cost_event_id, cost_domain_id, cost_type_concept_id, drg_concept_id, drg_source_value) VALUES "
                "(1, 1, 'Visit', 32817, NULL, '291'), (2, 2, 'Visit', 32817, 2003, '470')")
    raw = extract_encounter_fields(con, pd.DataFrame({"visit_occurrence_id": [1, 2, 3, 4]}))
    con.close()
    assert raw["payer_group"].tolist()[:3] == ["medicaid", None, None]  # secondary only: no primary group; no code: missing
    assert raw["payer_secondary_any"].tolist() == [0.0, 1.0, 0.0, 0.0]
    assert raw["drg_missing"].tolist() == [0.0, 0.0, 1.0, 1.0] and raw["mdc"].isna().all()  # no vocabulary: no MDC
    assert raw["admit_hour"].isna().sum() == 3 and raw.loc[2, "admit_hour"] == 9
    enc, _ = encode_encounter_fields(raw, min_share=0.0)
    assert enc.select_dtypes(exclude="number").empty


def test_missing_raw_provider_is_added_and_visit_relinked(tmp_path):
    """E10 (real data): the site DB keyed providers differently, so the encounter's PROVIDERID was absent and the visit's own provider
    carried no specialty. The raw provider is added and the visit relinked; a link that already has a specialty is kept."""
    _site_db(tmp_path / "omop_a.duckdb")
    con = duckdb.connect(str(tmp_path / "omop_a.duckdb"))
    con.execute("UPDATE visit_occurrence SET provider_id = 11 WHERE visit_occurrence_id = 3")  # E3 has no raw PROVIDERID: keep as is
    con.execute("UPDATE visit_occurrence SET provider_id = 12 WHERE visit_occurrence_id = 1")
    con.execute("INSERT INTO provider (provider_id, provider_source_value, specialty_concept_id) VALUES (12, 'OTHER_KEY', 0)")
    con.execute("UPDATE provider SET provider_source_value = 'X10' WHERE provider_id = 10")  # PR10 no longer present by source value
    con.execute("UPDATE provider SET specialty_concept_id = 4001 WHERE provider_id = 11")  # visit 3's link has a specialty
    con.close()
    enc = ENC.replace("E3,P3,IP,2021-03-01,07:00,2021-03-02,12:00,NI,NI,,92,01,", "E3,P3,IP,2021-03-01,07:00,2021-03-02,12:00,NI,NI,,92,01,PR10")
    (tmp_path / "ENCOUNTER.csv").write_text(enc)
    (tmp_path / "PROVIDER.csv").write_text(PROV)
    con = duckdb.connect(str(tmp_path / "omop_a.duckdb"))
    dry = backfill_encounter_fields(con, tmp_path / "ENCOUNTER.csv", provider=tmp_path / "PROVIDER.csv", dry_run=True)
    assert dry["provider_added"] == 1
    r = backfill_encounter_fields(con, tmp_path / "ENCOUNTER.csv", provider=tmp_path / "PROVIDER.csv")
    assert r["provider_added"] == 1
    new_id, spec = con.execute("SELECT provider_id, specialty_concept_id FROM provider WHERE provider_source_value = 'PR10'").fetchone()
    assert spec == 4003
    links = dict(con.execute("SELECT visit_occurrence_id, provider_id FROM visit_occurrence").fetchall())
    assert links[2] == new_id  # visit 2 pointed at a provider without specialty: relinked to the encounter's own provider
    assert links[1] == 11  # PR11 (now with specialty 4002) replaces OTHER_KEY, which has none
    assert links[3] == 11  # a link that already holds a specialty is never replaced
    again = backfill_encounter_fields(con, tmp_path / "ENCOUNTER.csv", provider=tmp_path / "PROVIDER.csv")
    assert (again["provider_added"], again["visit_provider"]) == (0, 0)
    con.close()


def test_specialty_rolls_up_to_top_level_nucc_ancestor(site):
    """E10 (real data): the classification-level code kept 3 categories with >= 1% of stays and sent the rest to missing (fill 10% vs
    60% in E01); the specialty now rolls up through concept_ancestor to its top-level NUCC ancestor, as E01 did."""
    con = duckdb.connect(str(site / "omop_a.duckdb"))
    con.execute("INSERT INTO concept VALUES (4000, 'Allopathic & Osteopathic Physicians', 'X', 'NUCC', 'X', 'S', '20', "
                "DATE '1970-01-01', DATE '2099-12-31', NULL)")
    con.execute("INSERT INTO concept_ancestor VALUES (4000, 4000, 0, 0), (4001, 4001, 0, 0), (4002, 4002, 0, 0), (4003, 4003, 0, 0), "
                "(4000, 4001, 1, 1), (4000, 4003, 1, 1), (4001, 4002, 1, 1), (4000, 4002, 2, 2)")
    backfill_encounter_fields(con, site / "ENCOUNTER.csv", provider=site / "PROVIDER.csv")
    r = extract_encounter_fields(con, pd.DataFrame({"visit_occurrence_id": [1, 2, 3]})).set_index("visit_occurrence_id")
    assert (r.loc[1, "specialty"], r.loc[2, "specialty"]) == ("20", "20")  # cardiology (2 levels) and orthopaedics (1) -> one group
    assert pd.isna(r.loc[3, "specialty"])
    con.execute("DELETE FROM concept_ancestor WHERE ancestor_concept_id = 4000")  # a code at the top keeps itself
    r = extract_encounter_fields(con, pd.DataFrame({"visit_occurrence_id": [1, 2]})).set_index("visit_occurrence_id")
    assert (r.loc[1, "specialty"], r.loc[2, "specialty"]) == ("207R00000X", "207X00000X")
    con.close()


def test_specialty_walks_is_a_when_concept_ancestor_has_no_nucc_rows(site):
    """E10b (real data): the shared vocabulary keeps the NUCC hierarchy in concept_relationship 'Is a' and has almost no NUCC rows in
    concept_ancestor, so the roll-up walks 'Is a' to the root."""
    con = duckdb.connect(str(site / "omop_a.duckdb"))
    con.execute("INSERT INTO concept VALUES (4000, 'Allopathic & Osteopathic Physicians', 'X', 'NUCC', 'X', 'S', '20', "
                "DATE '1970-01-01', DATE '2099-12-31', NULL)")
    con.execute("INSERT INTO concept_relationship VALUES (4002, 4001, 'Is a', NULL, NULL, NULL), (4001, 4000, 'Is a', NULL, NULL, NULL), "
                "(4003, 4000, 'Is a', NULL, NULL, NULL), (4001, 4002, 'Subsumes', NULL, NULL, NULL)")
    backfill_encounter_fields(con, site / "ENCOUNTER.csv", provider=site / "PROVIDER.csv")
    r = extract_encounter_fields(con, pd.DataFrame({"visit_occurrence_id": [1, 2]})).set_index("visit_occurrence_id")
    con.close()
    assert (r.loc[1, "specialty"], r.loc[2, "specialty"]) == ("20", "20")  # cardiology -> internal medicine -> physicians; orthopaedics


def test_non_standard_nucc_code_keeps_its_nucc_group(site):
    """E10b (real data): most classification-level NUCC codes are non-standard and map to another vocabulary, so the NUCC code must
    come from specialty_source_concept_id (or specialty_source_value), not from specialty_concept_id."""
    con = duckdb.connect(str(site / "omop_a.duckdb"))
    con.execute("UPDATE concept SET standard_concept = NULL WHERE concept_id = 4003")
    con.execute("INSERT INTO concept VALUES (5003, 'Orthopedic Surgery', 'X', 'Medicare Specialty', 'X', 'S', '20', DATE '1970-01-01', "
                "DATE '2099-12-31', NULL)")
    con.execute("INSERT INTO concept_relationship VALUES (4003, 5003, 'Maps to', NULL, NULL, NULL)")
    backfill_encounter_fields(con, site / "ENCOUNTER.csv", provider=site / "PROVIDER.csv")
    assert con.execute("SELECT specialty_concept_id, specialty_source_concept_id, specialty_source_value FROM provider "
                       "WHERE provider_source_value = 'PR10'").fetchone() == (5003, 4003, "207X00000X")
    r = extract_encounter_fields(con, pd.DataFrame({"visit_occurrence_id": [1, 2]})).set_index("visit_occurrence_id")
    assert r.loc[2, "specialty"] == "207X00000X"
    # a site builder that set a non-NUCC specialty concept and kept only the raw code: the code is looked up in NUCC
    con.execute("UPDATE provider SET specialty_source_concept_id = 0 WHERE provider_source_value = 'PR10'")
    r = extract_encounter_fields(con, pd.DataFrame({"visit_occurrence_id": [2]}))
    con.close()
    assert r.loc[0, "specialty"] == "207X00000X"


def test_non_standard_nucc_code_without_maps_to_still_recorded(site):
    """Review of PR 151: a non-standard NUCC code with no 'Maps to' row was skipped by the specialty update; its NUCC source concept is
    now recorded (specialty_concept_id stays 0) and the extract reads it. A second run changes nothing."""
    con = duckdb.connect(str(site / "omop_a.duckdb"))
    con.execute("UPDATE concept SET standard_concept = NULL WHERE concept_id = 4003")
    r1 = backfill_encounter_fields(con, site / "ENCOUNTER.csv", provider=site / "PROVIDER.csv")
    assert con.execute("SELECT specialty_concept_id, specialty_source_concept_id FROM provider "
                       "WHERE provider_source_value = 'PR10'").fetchone() == (0, 4003)
    r = extract_encounter_fields(con, pd.DataFrame({"visit_occurrence_id": [2]}))
    assert r.loc[0, "specialty"] == "207X00000X"
    r2 = backfill_encounter_fields(con, site / "ENCOUNTER.csv", provider=site / "PROVIDER.csv")
    con.close()
    assert r1["provider_specialty"] == 2 and r2["provider_specialty"] == 0
