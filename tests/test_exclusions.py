"""Metformin-only prediabetes / PCOS exclusion and the configurable diabetes-medication rule of the eDERRI phenotype."""
import sys
import warnings
from pathlib import Path

import duckdb
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "python"))

from omop_etl import build_schema, cohort_attrition
from omop_etl.exclusions import find_metformin_only_prediabetes_pcos, metformin_only_sql

MET, MET_BRAND, GLIPIZIDE_MET, INSULIN, SU = 1503297, 1000001, 1000002, 1000003, 1000004
A10, A10A, A10BA, A10BD = 21600712, 21600713, 21600745, 21600765
PREDIAB, PCOS_ICD, PCOS_SNOMED, DM, DM_CHILD = 37018196, 40443308, 36683296, 201820, 1000005


def _cdm(with_vocab=True):
    c = duckdb.connect()
    build_schema(c)
    if with_vocab:
        anc = [(MET, MET), (MET, MET_BRAND), (MET, GLIPIZIDE_MET), (A10, A10), (A10, A10A), (A10, A10BA), (A10, A10BD),
               (A10, MET_BRAND), (A10, GLIPIZIDE_MET), (A10, INSULIN), (A10, SU), (A10A, A10A), (A10A, INSULIN),
               (A10BA, A10BA), (A10BA, MET_BRAND), (A10BD, A10BD), (A10BD, GLIPIZIDE_MET), (DM, DM), (DM, DM_CHILD),
               (PREDIAB, PREDIAB), (PCOS_ICD, PCOS_ICD), (PCOS_SNOMED, PCOS_SNOMED)]
        for a, d in anc:
            c.execute(f"INSERT INTO concept_ancestor VALUES ({a}, {d}, 0, 0)")
    return c


def _person(c, pid, drugs=(), conds=(), drug_src=None):
    c.execute("INSERT INTO person (person_id, gender_concept_id, year_of_birth, race_concept_id, ethnicity_concept_id) "
              f"VALUES ({pid}, 8507, 1970, 0, 0)")
    for i, d in enumerate(drugs):
        c.execute("INSERT INTO drug_exposure (drug_exposure_id, person_id, drug_concept_id, drug_exposure_start_date, drug_exposure_end_date, "
                  "drug_type_concept_id, drug_source_value) VALUES (?, ?, ?, DATE '2019-01-01', DATE '2019-01-31', 0, ?)",
                  [pid * 100 + i, pid, d, drug_src])
    for i, (cid, src) in enumerate(conds):
        c.execute("INSERT INTO condition_occurrence (condition_occurrence_id, person_id, condition_concept_id, "
                  "condition_start_date, condition_type_concept_id, condition_source_value) "
                  f"VALUES (?, ?, ?, DATE '2019-02-01', 0, ?)", [pid * 100 + i, pid, cid, src])


def _populate(c):
    _person(c, 1, [MET_BRAND], [(PREDIAB, None)])                                  # metformin + prediabetes -> excluded
    _person(c, 2, [MET], [(0, "E28.2")])                                           # metformin + PCOS by ICD-10 source value
    _person(c, 3, [MET_BRAND, INSULIN], [(PREDIAB, None)])                         # + insulin -> kept
    _person(c, 4, [MET_BRAND], [(PREDIAB, None), (DM_CHILD, None)])                # + diabetes dx -> kept
    _person(c, 5, [MET_BRAND], [])                                                 # metformin only, no prediabetes/PCOS -> kept
    _person(c, 6, [], [(PREDIAB, None)])                                           # prediabetes, no metformin -> kept
    _person(c, 7, [MET_BRAND], [(PCOS_SNOMED, None)])                              # PCOS through the SNOMED-side concept
    _person(c, 8, [GLIPIZIDE_MET], [(PREDIAB, None)])                              # metformin combination = another drug -> kept
    _person(c, 9, [0], [(0, "R73.03")], drug_src="Metformin HCl 500 mg")           # unmapped drug, source value only -> excluded
    _person(c, 10, [MET_BRAND], [(0, "E11.9")])                                    # diabetes by source value -> kept (and no prediabetes)
    _person(c, 11, [MET_BRAND, 0], [(PREDIAB, None)], drug_src=None)
    c.execute("UPDATE drug_exposure SET drug_source_value = 'insulin glargine' WHERE drug_exposure_id = 1101")  # unmapped insulin -> kept


def test_default_icd10_set():
    c = _cdm()
    _populate(c)
    out = find_metformin_only_prediabetes_pcos(c)
    assert out["person_id"].tolist() == [1, 2, 9]
    row = out.set_index("person_id")
    assert row.loc[1, "has_prediabetes"] and not row.loc[1, "has_pcos"]
    assert row.loc[2, "has_pcos"] and not row.loc[2, "has_prediabetes"]


def test_snomed_and_both_pcos_sets():
    c = _cdm()
    _populate(c)
    assert find_metformin_only_prediabetes_pcos(c, "snomed")["person_id"].tolist() == [1, 7, 9]   # 2 is ICD-only; 7 is SNOMED-only
    assert find_metformin_only_prediabetes_pcos(c, "both")["person_id"].tolist() == [1, 2, 7, 9]


def test_without_vocabulary_falls_back_to_ids_and_source_values():
    c = _cdm(with_vocab=False)
    _populate(c)
    with pytest.warns(UserWarning, match="concept_ancestor"):
        out = find_metformin_only_prediabetes_pcos(c)
    # no descendants: brand metformin ids (1000001) are unknown, so only source-value / listed-id matches remain
    assert out["person_id"].tolist() == [2, 9]


def test_arguments_and_sql():
    with pytest.raises(ValueError, match="pcos"):
        metformin_only_sql("nope")
    assert "R7303" in metformin_only_sql("icd10") and "E282" in metformin_only_sql("both") and "E282" not in metformin_only_sql("snomed")


# ---------------------------------------------------------------------------------------- cohort integration
def _stay_cdm(with_vocab=True):
    c = _cdm(with_vocab)
    _populate(c)
    for pid in range(1, 12):
        c.execute("INSERT INTO observation_period (observation_period_id, person_id, observation_period_start_date, "
                  f"observation_period_end_date, period_type_concept_id) VALUES ({pid}, {pid}, DATE '2015-01-01', DATE '2022-01-01', 0)")
        c.execute("INSERT INTO visit_occurrence (visit_occurrence_id, person_id, visit_concept_id, visit_start_date, visit_end_date, "
                  f"visit_type_concept_id) VALUES ({pid}, {pid}, 9201, DATE '2020-03-01', DATE '2020-03-05', 0)")
    return c


def _ederri(c, **kw):
    from omop_etl import build_ederri_diabetes_cohort
    return build_ederri_diabetes_cohort(c, transfer_discharge_concept_ids=(), **kw)


def test_metformin_only_exclusion_in_the_cohort_and_attrition():
    # give the metformin concepts a drug name so they qualify through the 'names' medication arm
    c = _stay_cdm()
    c.execute("UPDATE drug_exposure SET drug_source_value = 'metformin' WHERE drug_concept_id IN (1000001, 1503297, 1000002)")
    base = _ederri(c)
    assert {1, 2, 5, 7, 8}.issubset(set(base["subject_id"]))                   # metformin users qualify through the drug arm
    out = _ederri(c, exclude_metformin_only_prediabetes_pcos=True)
    assert set(base["subject_id"]) - set(out["subject_id"]) == {1, 2, 9} & set(base["subject_id"])
    assert "Not metformin-only prediabetes / PCOS (patient-level)" in cohort_attrition(out).step_name.tolist()
    both = _ederri(c, exclude_metformin_only_prediabetes_pcos="both")
    assert 7 not in set(both["subject_id"]) and 7 in set(out["subject_id"])
    assert c.execute("SELECT count(*) FROM duckdb_tables() WHERE table_name = '_study_metformin_only'").fetchone()[0] == 0
    with pytest.raises(ValueError, match="exclude_metformin_only"):
        _ederri(c, exclude_metformin_only_prediabetes_pcos="maybe")


def test_diabetes_medication_rules(tmp_path):
    c = _stay_cdm()
    names = set(_ederri(c)["subject_id"])
    # a concept below "Diabetes mellitus" (4); names rule: metformin source name (9), insulin name (11); E11 source code (10)
    assert names == {4, 9, 10, 11}
    # the ATC rule adds everyone with a drug concept under A10 (brands and combinations included)
    atc = set(_ederri(c, diabetes_drug_rule="atc_a10")["subject_id"])
    assert {1, 3, 5, 7, 8, 11}.issubset(atc) and 6 not in atc                   # metformin brands (A10BA) and combos (A10BD) qualify
    (tmp_path / "cuis.txt").write_text("'1000004'\n'999999'\n", encoding="utf-8")
    c.execute("INSERT INTO concept (concept_id, concept_name, domain_id, vocabulary_id, concept_class_id, concept_code, "
              "valid_start_date, valid_end_date) VALUES (1000004, 'x', 'Drug', 'RxNorm', 'Ingredient', '1000004', DATE '1970-01-01', DATE '2099-12-31')")
    _person(c, 12, [SU], [])
    c.execute("INSERT INTO observation_period VALUES (12, 12, DATE '2015-01-01', DATE '2022-01-01', 0)")
    c.execute("INSERT INTO visit_occurrence (visit_occurrence_id, person_id, visit_concept_id, visit_start_date, visit_end_date, "
              "visit_type_concept_id) VALUES (12, 12, 9201, DATE '2020-03-01', DATE '2020-03-05', 0)")
    with pytest.warns(UserWarning, match="not RxNorm concepts"):
        cuis = set(_ederri(c, diabetes_drug_rule="rxnorm_cuis", diabetes_rxnorm_cuis=tmp_path / "cuis.txt")["subject_id"])
    assert 12 in cuis and 1 not in cuis
    # M05, 2026-12-22: only the listed codes count. A broad code (the metformin ingredient) finds its own records, not the brands below it.
    c.execute("DELETE FROM concept WHERE concept_id = 1503297")
    c.execute("INSERT INTO concept (concept_id, concept_name, domain_id, vocabulary_id, concept_class_id, concept_code, "
              "valid_start_date, valid_end_date) VALUES (1503297, 'x', 'Drug', 'RxNorm', 'Ingredient', '6809', DATE '1970-01-01', DATE '2099-12-31')")
    cuis = set(_ederri(c, diabetes_drug_rule="rxnorm_cuis", diabetes_rxnorm_cuis=[6809])["subject_id"])
    assert 2 in cuis and not cuis & {1, 5, 7, 8, 12}
    for kw, msg in (({"diabetes_drug_rule": "x"}, "diabetes_drug_rule must"),
                    ({"diabetes_drug_rule": "rxnorm_cuis"}, "needs diabetes_rxnorm_cuis"),
                    ({"diabetes_rxnorm_cuis": [1]}, "only used with")):
        with pytest.raises(ValueError, match=msg):
            _ederri(c, **kw)
    empty = _stay_cdm(with_vocab=False)
    with pytest.raises(ValueError, match="concept_ancestor"):
        _ederri(empty, diabetes_drug_rule="atc_a10")


def _listed_drugs(c):
    """A CUI list with metformin and insulin; person 3's insulin becomes a dose given in hospital, person 5's drug a prescription."""
    for i in (MET_BRAND, INSULIN):
        c.execute("INSERT INTO concept (concept_id, concept_name, domain_id, vocabulary_id, concept_class_id, concept_code, valid_start_date, "
                  "valid_end_date) VALUES (?, 'x', 'Drug', 'RxNorm', 'Ingredient', ?, DATE '1970-01-01', DATE '2099-12-31')", [i, str(i)])
    c.execute("DELETE FROM drug_exposure WHERE person_id = 3 AND drug_concept_id <> " + str(INSULIN))
    c.execute("UPDATE drug_exposure SET drug_type_concept_id = CASE WHEN person_id = 3 THEN 38000180 WHEN person_id = 7 THEN 38000175 ELSE 32838 END")
    return {"diabetes_drug_rule": "rxnorm_cuis", "diabetes_rxnorm_cuis": [MET_BRAND, INSULIN]}


def test_the_medication_arm_can_read_prescriptions_only():
    """2026-12-22: the SAS extraction matched its drug list on PRESCRIBING; a dose given in hospital or a dispensing did not count."""
    c = _stay_cdm()
    rule = _listed_drugs(c)
    every, rx = _ederri(c, **rule), _ederri(c, **rule, diabetes_drug_records="prescribed")
    assert set(every["subject_id"]) - set(rx["subject_id"]) == {3, 7}           # the hospital dose and the dispensing
    assert set(rx["subject_id"]) <= set(every["subject_id"]) and {1, 5} <= set(rx["subject_id"])
    assert (every.attrs["definition"]["diabetes_drug_records"], rx.attrs["definition"]["diabetes_drug_records"]) == ("all", "prescribed")
    c.execute("UPDATE drug_exposure SET drug_type_concept_id = 32838 WHERE person_id = 3")
    assert 3 in set(_ederri(c, **rule, diabetes_drug_records="prescribed")["subject_id"])   # insulin counts once it is prescribed


def test_prescriptions_only_needs_prescription_records():
    c = _stay_cdm()                                                             # every drug record has type 0
    with pytest.raises(ValueError, match="no prescription record"):
        _ederri(c, diabetes_drug_records="prescribed")
    with pytest.raises(ValueError, match="diabetes_drug_records must"):
        _ederri(c, diabetes_drug_records="given")


def test_the_study_script_takes_the_code_list(tmp_path, monkeypatch):
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    import reproduce_study
    from omop_etl.study_run import PROTOCOL_COHORT_PARAMS
    seen = {}

    def fake(*a, **kw):
        seen.update(kw)
        raise RuntimeError("stop here")
    monkeypatch.setattr(reproduce_study, "run_study", fake)
    (tmp_path / "list.txt").write_text("'6809'\n'274783'\n", encoding="utf-8")
    base = ["--db-dir", str(tmp_path), "--out", str(tmp_path / "o"), "--sites", "a"]
    for extra, want in (([], None), (["--diabetes-rxnorm-cuis", str(tmp_path / "list.txt")],
                        dict(PROTOCOL_COHORT_PARAMS, diabetes_drug_rule="rxnorm_cuis", diabetes_rxnorm_cuis=["274783", "6809"],
                             diabetes_drug_records="prescribed"))):
        with pytest.raises(RuntimeError, match="stop here"):
            reproduce_study.main(base + extra)
        assert seen["cohort_params"] == want


def _condition(c, i, pid, day, code):
    c.execute("INSERT INTO condition_occurrence (condition_occurrence_id, person_id, condition_concept_id, condition_start_date, condition_type_concept_id, "
              f"condition_source_value) VALUES (?, ?, 0, DATE '{day}', 0, ?)", [9000 + i, pid, code])


def _hba1c(c, i, pid, day, value):
    c.execute("INSERT INTO measurement (measurement_id, person_id, measurement_concept_id, measurement_date, measurement_type_concept_id, "
              f"value_as_number, unit_concept_id) VALUES (?, ?, 3004410, DATE '{day}', 0, ?, 8554)", [9000 + i, pid, value])


def test_a_prescription_around_a_pregnancy_does_not_count_on_its_own():
    """Stays: 2020-03-01 to 2020-03-05; prescriptions: 2019-01-01, so the window is 2018-03-27 to 2019-10-08."""
    def found(*conds, records="prescribed_not_pregnant", more=None):
        c = _stay_cdm()
        rule = _listed_drugs(c)
        c.execute("UPDATE drug_exposure SET drug_type_concept_id = 32838")
        for i, (pid, day, code) in enumerate(conds):
            _condition(c, i, pid, day, code)
        if more:
            more(c)
        d = _ederri(c, **rule, diabetes_drug_records=records)
        assert d.attrs["definition"]["diabetes_drug_records"] == records
        return set(d["subject_id"])

    base = found(records="prescribed")
    assert {1, 3, 5, 7} <= base and found() == base                             # nobody is pregnant: nothing changes
    codes = ((1, "2019-05-01", "O80"), (3, "2018-06-01", "Z34.90"), (5, "2019-10-08", "650"), (7, "2018-03-27", "V22.1"))
    assert found(*codes, records="prescribed") == base
    assert found(*codes) == base - {1, 3, 5, 7}
    # a day outside the window, and codes that only look alike (a perinatal code, an ICD-9 code outside 630-679, a SNOMED number)
    assert found((1, "2019-10-09", "O80"), (3, "2018-03-26", "O80"), (5, "2019-05-01", "P07.3"), (7, "2019-05-01", "63012345")) == base
    # another prescription, a diagnosis or a high HbA1c still brings the patient in; 6.4 % does not
    assert found(*codes, more=lambda c: c.execute("UPDATE drug_exposure SET drug_exposure_start_date = DATE '2017-01-01' WHERE person_id = 1")) >= {1}
    assert found(*codes, (1, "2019-06-01", "E11.9")) >= {1}
    kept = found(*codes, more=lambda c: (_hba1c(c, 1, 1, "2019-06-01", 6.5), _hba1c(c, 2, 5, "2019-06-01", 6.4)))
    assert 1 in kept and 5 not in kept


def test_a_pregnancy_code_after_the_stay_is_not_used():
    c = _stay_cdm()
    rule = _listed_drugs(c)
    c.execute("UPDATE drug_exposure SET drug_type_concept_id = 32838, drug_exposure_start_date = DATE '2020-02-20'")
    _condition(c, 1, 1, "2020-03-06", "O80")                                     # the day after discharge
    _condition(c, 2, 5, "2020-03-05", "O80")                                     # the day of discharge
    got = set(_ederri(c, **rule, diabetes_drug_records="prescribed_not_pregnant")["subject_id"])
    assert 1 in got and 5 not in got


def test_a_high_hba1c_keeps_a_metformin_only_patient():
    c = _cdm()
    _populate(c)
    everyone = set(find_metformin_only_prediabetes_pcos(c)["person_id"])
    assert everyone == {1, 2, 9} and set(find_metformin_only_prediabetes_pcos(c, keep_hba1c=True)["person_id"]) == everyone
    _hba1c(c, 1, 1, "2021-06-01", 6.5)
    _hba1c(c, 2, 2, "2019-06-01", 6.4)
    assert set(find_metformin_only_prediabetes_pcos(c)["person_id"]) == everyone
    assert set(find_metformin_only_prediabetes_pcos(c, keep_hba1c=True)["person_id"]) == {2, 9}
    c = _stay_cdm()
    c.execute("UPDATE drug_exposure SET drug_source_value = 'metformin' WHERE drug_concept_id IN (1000001, 1503297, 1000002)")
    _hba1c(c, 1, 1, "2019-06-01", 7.0)
    drop = {"exclude_metformin_only_prediabetes_pcos": True}
    assert 1 not in set(_ederri(c, **drop)["subject_id"])
    d = _ederri(c, **drop, metformin_only_keep_hba1c=True)
    assert 1 in set(d["subject_id"]) and 2 not in set(d["subject_id"]) and d.attrs["definition"]["metformin_only_keep_hba1c"] is True
    with pytest.raises(ValueError, match="needs exclude_metformin_only"):
        _ederri(c, metformin_only_keep_hba1c=True)


def test_the_study_script_passes_the_two_options_on(tmp_path, monkeypatch):
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    import reproduce_study
    seen = {}

    def fake(*a, **kw):
        seen.update(kw)
        raise RuntimeError("stop here")
    monkeypatch.setattr(reproduce_study, "run_study", fake)
    (tmp_path / "list.txt").write_text("6809\n", encoding="utf-8")
    base = ["--db-dir", str(tmp_path), "--out", str(tmp_path / "o"), "--sites", "a"]
    with pytest.raises(RuntimeError, match="stop here"):
        reproduce_study.main([*base, "--diabetes-rxnorm-cuis", str(tmp_path / "list.txt"), "--not-pregnant-prescriptions", "--metformin-only-keep-hba1c"])
    assert seen["cohort_params"]["diabetes_drug_records"] == "prescribed_not_pregnant" and seen["cohort_params"]["metformin_only_keep_hba1c"] is True
    with pytest.raises(SystemExit):
        reproduce_study.main([*base, "--not-pregnant-prescriptions"])
