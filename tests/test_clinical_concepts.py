"""Built-in concept ids carry the right meaning (LC-01..LC-05 of ``validation/TEST_REGISTER.md``).

The names come from official lists already in the repository: the OHDSI Data Quality Dashboard concept file, the physiologic
limits, the concept sets expanded from the vocabulary, and the comorbidity ancestor tables. An id without a name there fails.
"""

from __future__ import annotations

import csv
import json
import re
from pathlib import Path

import duckdb
import pytest

from omop_etl import clinical_concepts as cc
from omop_etl.quality import KNOWN_UNIT_CONVERSIONS
from omop_etl.risk_scores import _CANCER_ICD, _hospital_admissions, calculate_bedside_scores
from omop_etl.trajectories import extract_acute_trajectories
from omop_etl.velocity import VELOCITY_CONCEPTS, extract_velocity_features

ROOT = Path(__file__).resolve().parents[1]
EXT = ROOT / "inst" / "extdata"


def _official_names() -> dict[int, str]:
    out: dict[int, str] = {}
    for table in ("charlson_codes.csv", "elixhauser_codes.csv", "charlson_codes_hierarchy.csv"):
        for r in csv.DictReader(open(EXT / "comorbidity" / table, encoding="utf-8")):
            if r["code_system"] == "SNOMED_ANCESTOR":
                out[int(r["code"])] = r["note"].split(" (any")[0]
    for r in csv.DictReader(open(EXT / "physiologic_limits.csv", encoding="utf-8")):
        out[int(r["concept_id"])] = r["name"]
    for f in (EXT / "concept_sets").glob("*/*.json"):
        for item in json.loads(f.read_text(encoding="utf-8"))["expression"]["items"]:
            c = item["concept"]
            if c.get("CONCEPT_ID") and c.get("CONCEPT_NAME"):
                out[int(c["CONCEPT_ID"])] = c["CONCEPT_NAME"]
    for r in csv.DictReader(open(EXT / "dqd" / "OMOP_CDMv5.4_Concept_Level.csv", encoding="utf-8")):
        if r["conceptId"].isdigit():
            out[int(r["conceptId"])] = r["conceptName"]
    for r in csv.DictReader(open(ROOT / "tests" / "fixtures" / "confirmed_concept_names.csv", encoding="utf-8")):
        out[int(r["concept_id"])] = r["concept_name"]   # looked up in a full Athena vocabulary, 2026-12-22
    from omop_etl.circe_definitions import _C
    return out | {i: c[0] for i, c in _C.items() if i not in out}


NAMES = _official_names()
#: What the official name of every id in a list must say, and must not say.
MEANING = {
    "heart_rate": ("^heart rate", None), "systolic_bp": ("^systolic", None), "diastolic_bp": ("^diastolic", None),
    "bun": ("^urea nitrogen", "urine|ratio"), "creatinine": ("^creatinine", "urine|clearance|ratio"),
    "sodium": ("^sodium", "urine"), "potassium": ("^potassium", "urine"), "chloride": ("^chloride", "urine"),
    "bicarbonate": ("^(bicarbonate|carbon dioxide)", "partial pressure"), "anion_gap": ("^anion gap", None),
    "egfr": ("^glomerular filtration rate", None), "glucose": ("glucose", "urine|post|tolerance"),
    "calcium": ("^calcium", "ionized|urine"), "albumin": ("^albumin", "urine|ratio"),
    "bilirubin_total": ("^bilirubin", "direct|indirect|conjugated"), "wbc": ("^leukocytes", None),
    "platelets": ("^platelets \\[#", None), "hemoglobin": ("^hemoglobin \\[", "a1c"),
}


def _check(ids, name):
    match, exclude = MEANING[name]
    for i in ids:
        assert i in NAMES, f"{name}: concept {i} has no official name in the bundled lists"
        assert re.search(match, NAMES[i], re.I), f"{name}: concept {i} is {NAMES[i]!r}"
        assert not (exclude and re.search(exclude, NAMES[i], re.I)), f"{name}: concept {i} is {NAMES[i]!r}"


@pytest.mark.parametrize("name", sorted(set(MEANING) - {"heart_rate", "systolic_bp", "diastolic_bp"}))
def test_lab_ids_mean_the_lab(name):
    _check(cc.lab_ids(name), name)


@pytest.mark.parametrize("name", sorted(VELOCITY_CONCEPTS))
def test_velocity_concepts_mean_the_input(name):
    _check(VELOCITY_CONCEPTS[name], name.removeprefix("lab_"))


@pytest.mark.parametrize("name", sorted(KNOWN_UNIT_CONVERSIONS))
def test_unit_conversion_concepts_mean_the_analyte(name):
    _check(KNOWN_UNIT_CONVERSIONS[name]["concept_ids"], name)


def test_condition_ancestors_have_their_official_name():
    for table in (cc.CONDITION_ANCESTORS, cc._WITHOUT_ANCESTOR, cc.CONDITION_EXCLUDED):
        for name, ids in table.items():
            for i, label in ids.items():
                assert NAMES.get(i) == label, f"{name}: concept {i} is {NAMES.get(i)!r}, not {label!r}"


def test_no_id_serves_two_labs():
    seen: dict[int, str] = {}
    for name in set(MEANING) - {"heart_rate", "systolic_bp", "diastolic_bp"}:
        for i in cc.lab_ids(name):
            assert i not in seen, f"concept {i} is in both {seen.get(i)} and {name}"
            seen[i] = name


#: Files that may keep a typed list, with the reason.
_TYPED_LISTS = {
    "measurement_filter": "height, weight and BMI, one or two standard concepts each",
}


@pytest.mark.parametrize("folder,ext", [("python/omop_etl", "py"), ("R", "R")])
def test_no_new_typed_concept_lists_in_sql(folder, ext):
    """A query that names measurement or condition ids itself is how the wrong ids got in; use ``clinical_concepts``."""
    typed = re.compile(r"(?:measurement|condition)_concept_id\s*(?:IN\s*\(\s*[1-9]\d{4,}|=\s*[1-9]\d{4,})", re.I)
    comment = re.compile(r"^\s*#.*$", re.M)  # a help page example may show a query with an id
    bad = {f.stem for f in (ROOT / folder).glob(f"*.{ext}") if typed.search(comment.sub("", f.read_text(encoding="utf-8")))}
    assert bad <= set(_TYPED_LISTS), f"typed concept ids in {sorted(bad - set(_TYPED_LISTS))}"


# --- behaviour -----------------------------------------------------------------------------------------------------------

def _cdm(labs=(), conditions=(), n_prior=0, ancestors=()):
    """One 60-year-old man admitted 2020-06-01 to 2020-06-03."""
    con = duckdb.connect()
    con.execute("""
        CREATE TABLE person (person_id INT, gender_concept_id INT, year_of_birth INT, month_of_birth INT, day_of_birth INT,
                             birth_datetime TIMESTAMP);
        INSERT INTO person VALUES (1, 8507, 1960, 1, 1, NULL);
        CREATE TABLE visit_occurrence (visit_occurrence_id INT, person_id INT, visit_concept_id INT, visit_start_date DATE,
                                       visit_end_date DATE);
        INSERT INTO visit_occurrence VALUES (1, 1, 9201, '2020-06-01', '2020-06-03');
        CREATE TABLE measurement (measurement_id INT, person_id INT, measurement_concept_id INT, measurement_date DATE,
                                  value_as_number DOUBLE, measurement_source_value VARCHAR, visit_occurrence_id INT);
        CREATE TABLE condition_occurrence (condition_occurrence_id INT, person_id INT, condition_concept_id INT,
                                           condition_start_date DATE, condition_source_value VARCHAR);
        CREATE TABLE procedure_occurrence (procedure_occurrence_id INT, person_id INT, procedure_date DATE);
        CREATE TABLE cohort AS SELECT 1 AS subject_id, 1 AS visit_occurrence_id, DATE '2020-06-01' AS cohort_start_date,
                                      DATE '2020-06-03' AS cohort_end_date;
    """)
    for k, (cid, value, src) in enumerate(labs, 1):
        con.execute("INSERT INTO measurement VALUES (?, 1, ?, '2020-06-01', ?, ?, 1)", [k, cid, value, src])
    for k, (cid, src) in enumerate(conditions, 1):
        con.execute("INSERT INTO condition_occurrence VALUES (?, 1, ?, '2020-05-01', ?)", [k, cid, src])
    for k in range(n_prior):
        con.execute(f"INSERT INTO visit_occurrence VALUES ({100 + k}, 1, 9201, DATE '2020-05-01' - {k * 10}, DATE '2020-05-02' - {k * 10})")
    if ancestors:
        con.execute("CREATE TABLE concept_ancestor (ancestor_concept_id INT, descendant_concept_id INT)")
        con.executemany("INSERT INTO concept_ancestor VALUES (?, ?)", list(ancestors))
    return con


def _score(name, **kw):
    out = calculate_bedside_scores(_cdm(**kw), scores=[name])
    return int(out[f"{name}_score"].iloc[0])


def test_normal_labs_add_no_hospital_point():
    """Potassium 4.1, WBC 7, MCV 88, glucose 6 and chloride 101 are not a low hemoglobin or a low sodium."""
    base = _score("hospital")
    normal = [(3023103, 4.1, "potassium"), (3010813, 7.0, "wbc"), (3023599, 88.0, "mcv"), (3004501, 6.0, "glucose"),
              (3014576, 101.0, "chloride"), (3004410, 6.1, "hemoglobin a1c"), (0, 6.1, "Hemoglobin A1c"), (0, 80.0, "urine sodium")]
    assert _score("hospital", labs=normal) == base
    assert _score("hospital", labs=[(3000963, 9.0, "hgb")]) == base + 1
    assert _score("hospital", labs=[(3002173, 9.0, None)]) == base + 1  # arterial blood: in the concept set, not in the old list
    assert _score("hospital", labs=[(3019550, 130.0, "sodium")]) == base + 1
    assert _score("hospital", labs=[(0, 130.0, "SODIUM"), (0, 9.0, "HGB")]) == base + 2


@pytest.mark.parametrize("n,points", [(0, 0), (1, 0), (2, 2), (5, 2), (6, 5)])
def test_hospital_admission_points(n, points):
    assert _hospital_admissions(n) == points
    assert _score("hospital", n_prior=n) == _score("hospital") + points


def test_cancer_source_codes():
    for code in ("C50.911", "C7A.0", "153.9", "1539", "209.30"):
        assert re.match(_CANCER_ICD, code), code
    for code in ("CKD", "COPD", "14", "2011-01", "210.0", "139.8", "D12.6"):
        assert not re.match(_CANCER_ICD, code), code


def test_sofa_ignores_neutrophils_and_reads_mean_pressure():
    assert _score("sofa", labs=[(3013650, 4.0, "neutrophils"), (3012888, 60.0, "diastolic"), (0, 0.4, "direct bilirubin")]) == 0
    assert _score("sofa", labs=[(3024929, 90.0, "platelets")]) == 2
    assert _score("sofa", labs=[(3027598, 60.0, None)]) == 1


def test_hypertension_is_not_diabetes():
    assert _score("chads_vasc") == 0
    assert _score("chads_vasc", conditions=[(316866, None)]) == 1
    assert _score("chads_vasc", conditions=[(201826, None)]) == 1
    # below an ancestor in the hierarchy (diabetes and heart failure), and an unrelated condition
    tree = [(201820, 999001), (316139, 999002), (255573, 999003)]
    assert _score("chads_vasc", conditions=[(999001, None), (999002, None), (999003, None)], ancestors=tree) == 2


def test_study_hba1c_ids_mean_hba1c():
    from omop_etl.cohort import _HBA1C_CONCEPT_IDS

    # the ids in use before they moved to a concept set: a change here changes the study cohort
    assert sorted(_HBA1C_CONCEPT_IDS) == [3003309, 3004410, 3005673, 3007263, 3034639, 40758583, 40762352, 40765129, 42869630]
    for i in _HBA1C_CONCEPT_IDS:
        assert re.search("hemoglobin a1c", NAMES[i], re.I), f"concept {i} is {NAMES.get(i)!r}"


@pytest.mark.parametrize("vocabulary", [True, False])
def test_study_diabetes_diagnosis_is_diabetes(vocabulary):
    """The study cohort counted 435222, a behavior problem of childhood, as diabetes, and only some complications."""
    tree = [(201820, 999001), (442793, 443731), (442793, 999002), (201820, 4024659), (4024659, 999003),
            (201820, 999004), (4058243, 999004), (201820, 999005), (444094, 999005)] if vocabulary else []
    want = {201820, 201826, 443731, 4016045} | ({999001, 999002} if vocabulary else set())
    got = set()
    for cid in (201820, 201826, 443731, 4016045, 999001, 999002, 999003, 999004, 999005, 4024659, 4058243, 435222, 316866):
        con = _cdm(conditions=[(cid, None)], ancestors=tree)
        con.execute("CREATE TABLE d AS SELECT unnest([%s]) AS cid" % cid)
        ref = cc._resolve_concept_ancestor(con)[0]
        if con.execute(f"SELECT count(*) FROM d WHERE {cc.condition_predicate_ref(ref, 'diabetes', 'cid')}").fetchone()[0]:
            got.add(cid)
    assert got == want
    for f in ("python/omop_etl/cohort.py", "R/cohort.R"):
        assert "435222" not in (ROOT / f).read_text(encoding="utf-8")


#: Outside every named parent on purpose: a statement that the patient's diabetes is well controlled, and the pregnancy branch that is excluded.
OUTSIDE_PARENTS = {4016045, 444094}


def test_condition_ids_sit_under_their_parent():
    """``condition_parents.csv`` was read from ``concept_ancestor`` of a full vocabulary; an id it does not hold must be looked up there first."""
    with open(ROOT / "tests" / "fixtures" / "condition_parents.csv", encoding="utf-8", newline="") as f:
        found = {(r["condition"], int(r["parent_id"]), int(r["concept_id"])): r["under_parent"] == "yes" for r in csv.DictReader(f)}
    outside = set()
    for condition, parents in cc.CONDITION_ANCESTORS.items():
        for cid in {**cc._WITHOUT_ANCESTOR.get(condition, {}), **cc.CONDITION_EXCLUDED.get(condition, {})}:
            looked_up = [found.get((condition, parent, cid)) for parent in parents]
            assert None not in looked_up, f"{condition}: {cid} was never looked up below {sorted(parents)}"
            if not any(looked_up):
                outside.add(cid)
    assert outside == OUTSIDE_PARENTS


def test_velocity_labs_are_not_swapped():
    """Chloride has the lower row id: it must not be read as sodium, nor LDL as potassium."""
    con = _cdm(labs=[(3014576, 101.0, None), (3028437, 160.0, None), (3019550, 139.0, None), (3023103, 4.2, None)])
    row = extract_velocity_features(con, engineer=False).iloc[0]
    assert (row["lab_sodium"], row["lab_potassium"], row["lab_chloride"]) == (139.0, 4.2, 101.0)


def test_acute_trajectories_use_one_analyte_and_the_first_value():
    con = _cdm(labs=[(3051825, 1.0, None), (3016723, 1.6, None), (3020564, 141.0, None), (3015632, 24.0, None),
                     (3027018, 80.0, None), (3024171, 130.0, None), (3004249, 120.0, None), (3012888, 60.0, None)])
    con.execute("UPDATE measurement SET measurement_date = '2020-06-02' WHERE measurement_id = 2")
    row = extract_acute_trajectories(con, "cohort").iloc[0]
    assert (row["cr_baseline"], row["cr_peak"], row["kdigo_aki_stage"]) == (1.0, 1.6, 1)
    assert (row["hr_peak"], row["sbp_nadir"]) == (80.0, 120.0)
