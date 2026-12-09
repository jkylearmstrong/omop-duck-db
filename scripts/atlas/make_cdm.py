"""Writes a small DuckDB OMOP CDM for ATLAS: the five persons / seven visits of the cross-dialect cohort tests, plus persons
11-19 who exercise the diabetes-phenotype and metformin-only definitions (concept sets with descendants and exclusions, the
adult-at-entry rule, prediabetes / both PCOS codings, other diabetes drugs, a diabetes diagnosis).

    python scripts/atlas/make_cdm.py scripts/atlas/data/cdm.duckdb

Synthetic people; concept ids 9010000x are made-up descendants that hang under real ancestors in ``concept_ancestor``.
"""
import sys
from pathlib import Path

import duckdb

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "python"))
from omop_etl.build_omop_cdm import build_schema  # noqa: E402


def main(path: str) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).unlink(missing_ok=True)
    con = duckdb.connect(path)
    build_schema(con)
    con.execute("INSERT INTO cdm_source (cdm_source_name, cdm_source_abbreviation, cdm_holder, source_description, cdm_etl_reference, source_release_date, "
                "cdm_release_date, cdm_version, cdm_version_concept_id, vocabulary_version) VALUES ('omop-duck-db fixture', 'odd', 'x', 'x', 'x', "
                "DATE '2020-01-01', DATE '2020-01-01', 'v5.4', 756265, 'v5.0')")
    for cid, name, dom, vocab, cls in ((9201, "Inpatient Visit", "Visit", "Visit", "Visit"), (262, "Emergency Room and Inpatient Visit", "Visit", "Visit", "Visit"),
                                       (9203, "Emergency Room Visit", "Visit", "Visit", "Visit"), (8507, "MALE", "Gender", "Gender", "Gender"),
                                       (0, "No matching concept", "Metadata", "None", "Undefined")):
        con.execute("INSERT INTO concept VALUES (?, ?, ?, ?, ?, 'S', ?, DATE '1970-01-01', DATE '2099-12-31', NULL)",
                    [cid, name, dom, vocab, cls, str(cid)])
    for pid, yob in {1: 1980, 2: 1980, 3: 2015, 4: 1980, 5: 1980}.items():
        con.execute("INSERT INTO person (person_id, gender_concept_id, year_of_birth, race_concept_id, ethnicity_concept_id) "
                    f"VALUES ({pid}, 8507, {yob}, 0, 0)")
        end = "2020-02-01" if pid == 4 else "2020-12-31"
        con.execute("INSERT INTO observation_period (observation_period_id, person_id, observation_period_start_date, observation_period_end_date, "
                    f"period_type_concept_id) VALUES ({pid}, {pid}, DATE '2015-01-01', DATE '{end}', 0)")
    for vid, pid, cid, s, e, dc in ((1, 1, 9201, "2020-03-01", "2020-03-05", None), (2, 1, 9201, "2020-02-01", "2020-02-04", None),
                                    (3, 2, 9201, "2020-03-01", "2020-03-05", 4216643), (4, 3, 9201, "2020-03-01", "2020-03-05", None),
                                    (5, 4, 9201, "2020-01-10", "2020-01-20", None), (6, 5, 262, "2020-03-01", "2020-03-05", None),
                                    (7, 1, 9203, "2020-01-01", "2020-01-01", None)):
        con.execute("INSERT INTO visit_occurrence (visit_occurrence_id, person_id, visit_concept_id, visit_start_date, visit_end_date, "
                    f"visit_type_concept_id, discharged_to_concept_id) VALUES ({vid}, {pid}, {cid}, DATE '{s}', DATE '{e}', 0, {dc if dc else 'NULL'})")
    _add_diabetes_people(con)
    con.close()


# concept_id, name, domain, vocabulary, class, standard
_CONCEPTS = [(201820, "Diabetes mellitus", "Condition", "SNOMED", "Clinical Finding", "S"),
             (4024659, "Gestational diabetes mellitus", "Condition", "SNOMED", "Clinical Finding", "S"),
             (90100003, "Type 2 diabetes mellitus (fixture)", "Condition", "SNOMED", "Clinical Finding", "S"),
             (37018196, "Prediabetes", "Condition", "SNOMED", "Clinical Finding", "S"),
             (40443308, "Polycystic ovary syndrome (ICD-10 E28.2 mapping)", "Condition", "SNOMED", "Clinical Finding", "S"),
             (36683296, "Polycystic ovary syndrome (SNOMED)", "Condition", "SNOMED", "Clinical Finding", "S"),
             (21600712, "DRUGS USED IN DIABETES", "Drug", "ATC", "ATC 2nd", None),
             (21600745, "Biguanides", "Drug", "ATC", "ATC 4th", None),
             (1503297, "metformin", "Drug", "RxNorm", "Ingredient", "S"),
             (90100001, "metformin 500 MG Oral Tablet (fixture)", "Drug", "RxNorm", "Clinical Drug", "S"),
             (90100002, "insulin glargine injectable (fixture)", "Drug", "RxNorm", "Clinical Drug", "S"),
             (3004410, "Hemoglobin A1c/Hemoglobin.total in Blood", "Measurement", "LOINC", "Lab Test", "S")]
# ancestor -> descendants (each concept is also its own ancestor at level 0)
_TREE = {201820: [4024659, 90100003], 21600712: [21600745, 1503297, 90100001, 90100002], 21600745: [1503297, 90100001],
         1503297: [90100001]}


def _add_diabetes_people(con) -> None:
    for cid, name, dom, vocab, cls, std in _CONCEPTS:
        con.execute("INSERT INTO concept VALUES (?, ?, ?, ?, ?, ?, ?, DATE '1970-01-01', DATE '2099-12-31', NULL)",
                    [cid, name, dom, vocab, cls, std, str(cid)])
        con.execute("INSERT INTO concept_ancestor VALUES (?, ?, 0, 0)", [cid, cid])
    for anc, kids in _TREE.items():
        for k in kids:
            con.execute("INSERT INTO concept_ancestor VALUES (?, ?, 1, 1)", [anc, k])
    # person: (year of birth, gender, [(table, concept, date)])
    people = {
        11: (1980, 8532, [("drug", 90100001, "2019-03-01"), ("cond", 37018196, "2018-01-01")]),          # metformin + prediabetes
        12: (1985, 8532, [("drug", 90100001, "2019-05-01"), ("cond", 40443308, "2017-06-01")]),          # PCOS, ICD-10 coding
        13: (1985, 8532, [("drug", 1503297, "2019-05-01"), ("cond", 36683296, "2017-06-01")]),           # PCOS, SNOMED coding
        14: (1980, 8507, [("drug", 90100001, "2019-03-01"), ("cond", 37018196, "2018-01-01"),
                          ("drug", 90100002, "2020-02-01")]),                                             # + insulin: excluded
        15: (1980, 8507, [("drug", 90100001, "2019-03-01"), ("cond", 37018196, "2018-01-01"),
                          ("cond", 90100003, "2020-02-01")]),                                             # + diabetes: excluded
        16: (1980, 8532, [("drug", 90100001, "2019-03-01"), ("cond", 37018196, "2018-01-01"),
                          ("cond", 4024659, "2016-02-01")]),                                              # gestational diabetes
        17: (2010, 8507, [("meas", 3004410, "2019-04-01")]),                                              # HbA1c, under 18
        18: (1970, 8507, [("cond", 201820, "2016-05-01"), ("meas", 3004410, "2017-01-01")]),              # diabetes, then HbA1c
        19: (1975, 8532, [("drug", 90100001, "2019-03-01")]),                                             # metformin, no indication
    }
    eid = 100
    for pid, (yob, sex, events) in people.items():
        con.execute("INSERT INTO person (person_id, gender_concept_id, year_of_birth, race_concept_id, ethnicity_concept_id) "
                    f"VALUES ({pid}, {sex}, {yob}, 0, 0)")
        con.execute("INSERT INTO observation_period (observation_period_id, person_id, observation_period_start_date, "
                    f"observation_period_end_date, period_type_concept_id) VALUES ({pid}, {pid}, DATE '2015-01-01', DATE '2021-12-31', 0)")
        for kind, cid, day in events:
            eid += 1
            if kind == "drug":
                con.execute("INSERT INTO drug_exposure (drug_exposure_id, person_id, drug_concept_id, drug_exposure_start_date, "
                            f"drug_exposure_end_date, drug_type_concept_id) VALUES ({eid}, {pid}, {cid}, DATE '{day}', "
                            f"DATE '{day}' + INTERVAL 30 DAY, 32838)")
            elif kind == "cond":
                con.execute("INSERT INTO condition_occurrence (condition_occurrence_id, person_id, condition_concept_id, "
                            f"condition_start_date, condition_type_concept_id) VALUES ({eid}, {pid}, {cid}, DATE '{day}', 32020)")
            else:
                con.execute("INSERT INTO measurement (measurement_id, person_id, measurement_concept_id, measurement_date, "
                            f"measurement_type_concept_id, value_as_number, unit_concept_id) VALUES ({eid}, {pid}, {cid}, DATE '{day}', "
                            "32817, 6.8, 8554)")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "scripts/atlas/data/cdm.duckdb")
