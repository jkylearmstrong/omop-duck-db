"""External review of 2026-12-13 (commit a540d24): ETL re-run contract (F1), site_id in SQL text (F5), vocabulary load
failures (F13), deterministic source de-duplication (F14), CLI identifiers (F11), Laplace noise helper (F2), PDF caption
text (failing check 16), dependency manifests (F3, F21)."""
from __future__ import annotations

import math
import re
import sys
import warnings
from pathlib import Path

import duckdb
import pytest

from omop_etl import etl_pcornet
from omop_etl.build_omop_cdm import _FULL_RELOAD_TABLES, _site_suffix_sql

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    tomllib = None

ROOT = Path(__file__).resolve().parents[1]
SAMPLE_DIR = Path(__file__).resolve().parent / "fixtures" / "pcornet_sample"


def _rows(db, sql):
    c = duckdb.connect(str(db), read_only=True)
    try:
        return c.execute(sql).fetchall()
    finally:
        c.close()


# --- F1: a second full run refuses unless overwrite=True, and the reset covers every table the ETL fills ---------------

def test_second_full_run_refuses_without_overwrite(tmp_path):
    db = tmp_path / "cdm.duckdb"
    etl_pcornet(str(SAMPLE_DIR), str(db), build_schema_flag=True, key_check="ignore")
    before = _rows(db, "SELECT count(*) FROM person")[0][0]
    assert before > 0
    with pytest.raises(ValueError, match=r"already holds ETL output.*person.*overwrite=True"):
        etl_pcornet(str(SAMPLE_DIR), str(db), key_check="ignore")
    assert _rows(db, "SELECT count(*) FROM person")[0][0] == before  # nothing was emptied


def test_overwrite_empties_device_payer_and_cost_too(tmp_path):
    db = tmp_path / "cdm.duckdb"
    etl_pcornet(str(SAMPLE_DIR), str(db), build_schema_flag=True, key_check="ignore")
    first = {t: _rows(db, f"SELECT count(*) FROM {t}")[0][0] for t in ("person", "visit_occurrence", "device_exposure",
                                                                     "payer_plan_period", "cost")}
    c = duckdb.connect(str(db))
    c.execute("INSERT INTO device_exposure (device_exposure_id, person_id, device_concept_id, device_exposure_start_date, "
              "device_type_concept_id) VALUES (990001, 1, 0, DATE '2020-01-01', 32817)")
    c.execute("INSERT INTO payer_plan_period (payer_plan_period_id, person_id, payer_plan_period_start_date, "
              "payer_plan_period_end_date) VALUES (990001, 1, DATE '2020-01-01', DATE '2020-01-02')")
    c.execute("INSERT INTO cost (cost_id, cost_event_id, cost_domain_id, cost_type_concept_id) VALUES (990001, 1, 'Visit', 32817)")
    c.close()
    etl_pcornet(str(SAMPLE_DIR), str(db), key_check="ignore", overwrite=True)
    again = {t: _rows(db, f"SELECT count(*) FROM {t}")[0][0] for t in first}
    assert again == first


def test_reset_list_covers_the_tables_the_etl_writes():
    assert {"device_exposure", "payer_plan_period", "cost"} <= set(_FULL_RELOAD_TABLES)
    r_src = (ROOT / "R" / "etl_pcornet.R").read_text(encoding="utf-8")
    body = r_src[r_src.index(".full_reload_tables <- c("):]
    body = body[: body.index(")\n")]
    r_tables = re.findall(r'"([a-z_]+)"', body)
    assert sorted(r_tables) == sorted(_FULL_RELOAD_TABLES), "R and Python reset lists differ"


def test_readme_rerun_sentence_matches_the_code():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "overwrite = TRUE" in readme and "overwrite=True" in readme
    import inspect

    assert "overwrite" in inspect.signature(etl_pcornet).parameters


def test_cli_has_overwrite_flag():
    src = (ROOT / "python" / "omop_etl" / "build_omop_cdm.py").read_text(encoding="utf-8")
    assert '"--overwrite"' in src
    assert "--overwrite" in (ROOT / "inst" / "scripts" / "etl_pcornet.R").read_text(encoding="utf-8")


# --- F5: site_id must be a whole number before it reaches SQL text --------------------------------------------------

@pytest.mark.parametrize("good, suffix", [(3, "-3"), ("12", "-12"), ("007", "-007")])
def test_site_suffix_accepts_whole_numbers_unchanged(good, suffix):
    assert _site_suffix_sql(good) == suffix  # same text as before, so person_source_value and person_id do not move


@pytest.mark.parametrize("bad", ["1'; DROP TABLE person; --", "x'y", "Site A", "", " ", True, 1.5, "1e3"])
def test_site_suffix_refuses_anything_else(bad):
    with pytest.raises(ValueError, match="site_id must be a whole number"):
        _site_suffix_sql(bad)


def test_etl_refuses_a_quoted_site_id_before_writing(tmp_path):
    db = tmp_path / "cdm.duckdb"
    with pytest.raises(ValueError, match="site_id must be a whole number"):
        etl_pcornet(str(SAMPLE_DIR), str(db), build_schema_flag=True, site_id="1' OR '1'='1", disambiguate_patids=True)


def test_no_raw_site_id_in_etl_sql_text():
    py = (ROOT / "python" / "omop_etl" / "build_omop_cdm.py").read_text(encoding="utf-8")
    r = (ROOT / "R" / "etl_pcornet.R").read_text(encoding="utf-8")
    assert "'-{site_id}'" not in py
    assert "'-%s'\", site_id" not in r and 'paste0("-", site_id)' not in r


# --- F14: duplicated source ids keep the same row whatever the input order ------------------------------------------

def test_source_dedup_has_a_tiebreak_everywhere():
    for path in (ROOT / "python" / "omop_etl" / "build_omop_cdm.py", ROOT / "R" / "etl_pcornet.R"):
        text = path.read_text(encoding="utf-8")
        bare = re.findall(r"ROW_NUMBER\(\) OVER \(PARTITION BY [^()]*\) = 1", text)
        assert not bare, f"{path.name}: ROW_NUMBER() without ORDER BY: {bare}"


def test_duplicate_facility_row_choice_is_order_independent(tmp_path):
    import shutil

    from omop_etl import build_schema

    picks = set()
    for order in (["A", "B"], ["B", "A"]):
        src = tmp_path / f"src_{''.join(order)}"
        shutil.copytree(SAMPLE_DIR, src)
        rows = {"A": "F1,Clinic type A", "B": "F1,Clinic type B"}
        (src / "facility.csv").write_text("FACILITYID,FACILITY_TYPE\n" + "\n".join(rows[k] for k in order) + "\n")
        db = tmp_path / f"cdm_{''.join(order)}.duckdb"
        c = duckdb.connect(str(db)); build_schema(c); c.close()
        etl_pcornet(str(src), str(db), key_check="ignore")
        picks.add(tuple(_rows(db, "SELECT place_of_service_source_value FROM care_site WHERE care_site_source_value = 'F1'")))
    assert len(picks) == 1, picks


# --- F11: CLI / quality identifiers --------------------------------------------------------------------------------

def test_cli_export_refuses_bad_table_and_partition(tmp_path):
    from omop_etl import cli

    db = tmp_path / "x.duckdb"
    c = duckdb.connect(str(db)); c.execute("CREATE TABLE person (person_id INTEGER, year_of_birth INTEGER)"); c.close()
    for argv in (["export", "parquet", "--db", str(db), "--table", "person TO '/tmp/x' (FORMAT CSV); --", "--out", str(tmp_path / "o")],
                 ["export", "parquet", "--db", str(db), "--table", "person", "--partition-by", "year_of_birth); SELECT 1; --",
                  "--out", str(tmp_path / "o")]):
        with pytest.raises((ValueError, SystemExit)):
            cli.main(argv)
    assert cli.main(["export", "parquet", "--db", str(db), "--table", "person", "--partition-by", "year_of_birth",
                     "--out", str(tmp_path / "ok")]) == 0


# --- F2: Laplace noise helper -------------------------------------------------------------------------------------

def _noisy(n_rows=20000, epsilon=0.1, seed=0.25):
    from omop_etl import with_laplace_noise

    con = duckdb.connect()
    con.execute(f"CREATE TABLE agg AS SELECT i AS cell, 1000000 AS n_patients FROM range({n_rows}) t(i)")
    out = with_laplace_noise(con, "agg", ["n_patients"], epsilon=epsilon, seed=seed)
    return con, out


def test_laplace_noise_has_laplace_moments():
    scale = 10.0  # sensitivity 1 / epsilon 0.1
    con, out = _noisy()
    x = [r[0] - 1_000_000 for r in con.execute(f"SELECT n_patients FROM {out}").fetchall()]
    n = len(x)
    mean = sum(x) / n
    mad = sum(abs(v) for v in x) / n
    var = sum(v * v for v in x) / n
    tail = sum(abs(v) > scale * math.log(20) for v in x) / n  # P(|X| > b ln 20) = 0.05 for Laplace(0, b)
    assert abs(mean) < 0.5                     # sd of the mean is about 0.1
    assert abs(mad - scale) < 0.5              # E|X| = b
    assert abs(var - 2 * scale**2) < 20        # Var X = 2 b^2 (+1/12 from rounding)
    assert abs(tail - 0.05) < 0.01
    pos = [v for v in x if v > 0]
    assert abs(sum(pos) / len(pos) - scale) < 0.7  # each tail is Exp(b): the old helper's branches were biased


def test_laplace_noise_is_drawn_once_and_seedable():
    con, out = _noisy(n_rows=50)
    first = con.execute(f"SELECT * FROM {out} ORDER BY cell").fetchall()
    assert con.execute(f"SELECT * FROM {out} ORDER BY cell").fetchall() == first  # a table, not a view: no redraw
    con2, out2 = _noisy(n_rows=50)
    assert con2.execute(f"SELECT * FROM {out2} ORDER BY cell").fetchall() == first  # same seed, same draw


def test_laplace_noise_validates_inputs():
    from omop_etl import with_laplace_noise

    con = duckdb.connect()
    con.execute("CREATE TABLE agg AS SELECT 1 AS cell, 50 AS n")
    for kwargs, msg in (({"epsilon": 0}, "epsilon"), ({"sensitivity": -1}, "sensitivity"), ({"seed": 3}, "seed")):
        with pytest.raises(ValueError, match=msg):
            with_laplace_noise(con, "agg", ["n"], **kwargs)
    with pytest.raises(ValueError, match="count_columns"):
        with_laplace_noise(con, "agg", [])
    with pytest.raises(ValueError, match="not in agg"):
        with_laplace_noise(con, "agg", ["nope"])
    with pytest.raises(ValueError):
        with_laplace_noise(con, "agg; DROP TABLE agg", ["n"])


def test_no_dp_guarantee_wording_left():
    for path in (ROOT / "python" / "omop_etl" / "federation.py", ROOT / "R" / "federation.R"):
        text = path.read_text(encoding="utf-8")
        assert "Implements (epsilon, delta)-Differential Privacy" not in text
        assert "Differential Privacy Laplace Noise" not in text


def test_laplace_inverse_cdf_uses_the_correct_sign():
    py = (ROOT / "python" / "omop_etl" / "federation.py").read_text(encoding="utf-8")
    r = (ROOT / "R" / "federation.R").read_text(encoding="utf-8")
    assert "-scale * sign" not in py
    assert "scale * sign" in py
    assert "-%.17g * sign" not in r
    assert "%.17g * sign" in r


def test_check_env_logs_every_import_exception():
    text = (ROOT / "scripts" / "check_env.py").read_text(encoding="utf-8")
    assert "except Exception as exc:" in text
    assert "[check_env] failed to import" in text


# --- F13: a partial vocabulary load warns --------------------------------------------------------------------------

def test_partial_vocabulary_load_warns(tmp_path):
    from omop_etl import build_schema, load_vocabulary

    db = tmp_path / "v.duckdb"
    c = duckdb.connect(str(db)); build_schema(c); c.close()
    vocab = tmp_path / "vocab"
    vocab.mkdir()
    (vocab / "CONCEPT.csv").write_text("concept_id\tconcept_name\n")  # header only: loads zero rows and is rolled back
    with pytest.warns(UserWarning, match=r"vocabulary is incomplete.*concept"):
        assert load_vocabulary(str(vocab), str(db)) is False


# --- F3 / F21: dependency manifests -------------------------------------------------------------------------------

def test_pyarrow_range_is_wide_in_the_package_and_exact_in_the_constraints():
    if tomllib is None:
        pytest.skip("tomllib needs Python 3.11")
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    core = [d for d in pyproject["project"]["dependencies"] if d.startswith("pyarrow")]
    assert core == ["pyarrow>=23.0.1,<27.0"]
    for extra in ("bigquery", "deep"):
        assert "pyarrow>=23.0.1,<27.0" in pyproject["project"]["optional-dependencies"][extra]
    ref = __import__("json").loads((ROOT / "config" / "reference_env.json").read_text(encoding="utf-8"))
    assert ref["compatible_ranges"]["pyarrow"] == ">=23.0.1,<27.0"
    pins = (ROOT / "constraints" / "reference-env.txt").read_text(encoding="utf-8").splitlines()
    assert f"pyarrow=={ref['versions']['pyarrow']}" in pins


def test_requirements_txt_lists_every_core_dependency():
    if tomllib is None:
        pytest.skip("tomllib needs Python 3.11")
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    req = (ROOT / "python" / "requirements.txt").read_text(encoding="utf-8").splitlines()
    names = {re.split(r"[<>=!~ ;\[]", r, maxsplit=1)[0].lower() for r in req if r.strip() and not r.startswith("#")}
    for dep in pyproject["project"]["dependencies"]:
        assert re.split(r"[<>=!~ ;\[]", dep, maxsplit=1)[0].lower() in names, dep


# --- failing check 16: kerning spaces in PDF text ------------------------------------------------------------------

def test_section_sites_reads_kerned_pdf_captions():
    from omop_etl.delivered_compare import _section_sites

    plain = "Table 4: Other\nSite B 1\nTable 5: Leave-One-Site-Out results\nSite A 0.7\nSite C 0.6\nTable 6: Next\nSite B"
    kerned = plain.replace("Table 5", "T able 5").replace("Table 6", "T able 6").replace("Site C", "Si te C")
    assert _section_sites(plain) == ["Site A", "Site C"]
    assert _section_sites(kerned) == ["Site A", "Site C"]
    assert _section_sites("Notable 5: x\nSite A") == []  # a word ending in "table" is not a caption


def test_known_limitations_says_windows_runs_in_ci():
    text = (ROOT / "validation" / "KNOWN_LIMITATIONS.md").read_text(encoding="utf-8")
    assert "Windows and macOS are checked by hand" not in text
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "windows-latest" in ci


# --- F23: missing discharge dates are counted, not silent ------------------------------------------------------------

def test_missing_discharge_dates_are_counted_and_printed(tmp_path, capsys):
    import shutil

    from omop_etl import build_schema

    src = tmp_path / "src"
    shutil.copytree(SAMPLE_DIR, src)
    enc = (src / "encounter.csv").read_text().splitlines()
    header = enc[0].split(",")
    i_type, i_dis = header.index("ENC_TYPE"), header.index("DISCHARGE_DATE")
    rows = [r.split(",") for r in enc[1:]]
    ip = next(r for r in rows if r[i_type] in ("IP", "EI"))
    ip[i_dis] = ""
    (src / "encounter.csv").write_text("\n".join([enc[0]] + [",".join(r) for r in rows]) + "\n")
    db = tmp_path / "cdm.duckdb"
    c = duckdb.connect(str(db)); build_schema(c); c.close()
    captured = []
    etl_pcornet(str(src), str(db), key_check="ignore", date_audit_callback=captured.extend)
    enc_audit = next(r for r in captured if r["source"] == "ENCOUNTER")
    assert enc_audit["end_date_from_admit"]["inpatient"] == 1
    assert "1 inpatient (IP/EI) stay(s) have no discharge date" in capsys.readouterr().out


# --- F12: lab units and qualitative results map to concepts from the vocabulary --------------------------------------

def _lab_db(tmp_path):
    import shutil

    from omop_etl import build_schema

    src = tmp_path / "src"
    shutil.copytree(SAMPLE_DIR, src)
    (src / "lab_result_cm.csv").write_text(
        "LAB_RESULT_CM_ID,PATID,ENCOUNTERID,LAB_LOINC,RESULT_DATE,RESULT_NUM,RESULT_UNIT,RESULT_QUAL,RAW_LAB_NAME,PROVIDERID\n"
        "L1,FAKE-P001,FAKE-E001,4548-4,2024-01-05,7.2,%,,HbA1c,FAKE-PR001\n"
        "L2,FAKE-P002,FAKE-E002,1751-7,2024-02-10,3.9,G/DL,,Albumin,FAKE-PR002\n"
        "L3,FAKE-P002,FAKE-E002,94500-6,2024-02-10,,,POSITIVE,SARS-CoV-2,FAKE-PR002\n"
        "L4,FAKE-P002,FAKE-E002,94500-6,2024-02-11,,,NI,SARS-CoV-2,FAKE-PR002\n"
        "L5,FAKE-P002,FAKE-E002,1751-7,2024-02-12,4.0,furlongs,,Albumin,FAKE-PR002\n")
    db = tmp_path / "cdm.duckdb"
    c = duckdb.connect(str(db))
    build_schema(c)
    c.execute("""INSERT INTO concept VALUES
        (8554, 'percent', 'Unit', 'UCUM', 'Unit', 'S', '%', DATE '1970-01-01', DATE '2099-12-31', NULL),
        (8713, 'gram per deciliter', 'Unit', 'UCUM', 'Unit', 'S', 'g/dL', DATE '1970-01-01', DATE '2099-12-31', NULL),
        (45884084, 'Positive', 'Meas Value', 'LOINC', 'Answer', 'S', 'LA6576-8', DATE '1970-01-01', DATE '2099-12-31', NULL),
        (9191, 'Positive', 'Meas Value', 'SNOMED', 'Qualifier Value', 'S', '10828004', DATE '1970-01-01', DATE '2099-12-31', NULL)""")
    c.close()
    etl_pcornet(str(src), str(db), key_check="ignore")
    return dict((r[0], r[1:]) for r in _rows(db, "SELECT measurement_source_value || '@' || CAST(measurement_date AS VARCHAR), "
                                                    "unit_concept_id, value_as_concept_id, unit_source_value, value_source_value "
                                                    "FROM measurement"))


def test_lab_units_and_qualitative_results_get_concepts(tmp_path):
    m = _lab_db(tmp_path)
    assert m["4548-4@2024-01-05"][:2] == (8554, 0)          # exact UCUM code
    assert m["1751-7@2024-02-10"][:2] == (8713, 0)          # G/DL read as g/dL (case-insensitive fallback)
    assert m["94500-6@2024-02-10"][:2] == (0, 9191)         # POSITIVE -> SNOMED "Positive" before the LOINC answer
    assert m["94500-6@2024-02-10"][3] == "POSITIVE"         # the source text is kept
    assert m["94500-6@2024-02-11"][:2] == (0, 0)            # PCORnet NI (no information) is not a value
    assert m["1751-7@2024-02-12"][:3] == (0, 0, "furlongs")  # an unknown unit stays 0, text kept


# --- F6: drug eras per ingredient with gap_days; observation periods cover observations, devices and death ----------

def _era_db():
    from omop_etl import build_schema

    c = duckdb.connect()
    build_schema(c)
    c.execute("""INSERT INTO concept VALUES
        (1112807, 'aspirin', 'Drug', 'RxNorm', 'Ingredient', 'S', '1191', DATE '1970-01-01', DATE '2099-12-31', NULL),
        (19059056, 'aspirin 81 MG Oral Tablet', 'Drug', 'RxNorm', 'Clinical Drug', 'S', '243670', DATE '1970-01-01', DATE '2099-12-31', NULL),
        (19073183, 'aspirin 325 MG Oral Tablet', 'Drug', 'RxNorm', 'Clinical Drug', 'S', '198466', DATE '1970-01-01', DATE '2099-12-31', NULL),
        (99999001, 'no ingredient drug', 'Drug', 'RxNorm', 'Clinical Drug', 'S', 'x', DATE '1970-01-01', DATE '2099-12-31', NULL)""")
    c.execute("""INSERT INTO concept_ancestor VALUES (1112807, 1112807, 0, 0), (1112807, 19059056, 1, 1),
                 (1112807, 19073183, 1, 1)""")
    # Two products of one ingredient: 1/1-1/10 and 1/5-1/20 overlap (one sub-exposure, 19 days); 2/1 + 30 days supply
    # starts 12 days after 1/20, inside the 30-day window -> one era 1/1..3/3 with gap 12. A 7/1 exposure starts a new era.
    c.execute("""INSERT INTO drug_exposure (drug_exposure_id, person_id, drug_concept_id, drug_exposure_start_date,
                                            drug_exposure_end_date, days_supply, drug_type_concept_id) VALUES
        (1, 1, 19059056, DATE '2020-01-01', DATE '2020-01-10', NULL, 32817),
        (2, 1, 19073183, DATE '2020-01-05', DATE '2020-01-20', NULL, 32817),
        (3, 1, 19059056, DATE '2020-02-01', DATE '2020-03-02', 30, 32817),
        (4, 1, 19059056, DATE '2020-07-01', DATE '2020-07-01', 30, 32817),
        (5, 1, 99999001, DATE '2020-01-01', DATE '2020-01-02', NULL, 32817)""")
    return c


def test_drug_era_rolls_up_to_the_ingredient_with_gap_days(capsys):
    from omop_etl import build_drug_era

    c = _era_db()
    build_drug_era(c)
    eras = c.execute("SELECT drug_concept_id, drug_era_start_date::VARCHAR, drug_era_end_date::VARCHAR, "
                     "drug_exposure_count, gap_days FROM drug_era ORDER BY drug_era_start_date").fetchall()
    assert eras == [(1112807, "2020-01-01", "2020-03-02", 3, 12), (1112807, "2020-07-01", "2020-07-01", 1, 0)]
    assert "1 mapped drug exposure(s) have no RxNorm ingredient" in capsys.readouterr().out


def test_drug_era_legacy_keeps_eras_per_drug_concept():
    from omop_etl import build_drug_era

    c = _era_db()
    build_drug_era(c, by="legacy")
    ids = {r[0] for r in c.execute("SELECT DISTINCT drug_concept_id FROM drug_era").fetchall()}
    assert ids == {19059056, 19073183, 99999001}
    assert c.execute("SELECT COUNT(*) FROM drug_era WHERE gap_days IS NOT NULL").fetchone()[0] == 0
    with pytest.raises(ValueError, match="ingredient"):
        build_drug_era(c, by="drug")


def test_observation_period_reaches_death_and_devices_unless_legacy():
    from omop_etl import build_observation_period, build_schema

    c = duckdb.connect()
    build_schema(c)
    c.execute("""INSERT INTO visit_occurrence (visit_occurrence_id, person_id, visit_concept_id, visit_start_date,
                 visit_end_date, visit_type_concept_id) VALUES (1, 1, 9201, DATE '2020-01-01', DATE '2020-01-03', 32817),
                 (2, 2, 9201, DATE '2020-01-01', DATE '2020-01-03', 32817)""")
    c.execute("INSERT INTO death (person_id, death_date, death_type_concept_id) VALUES (1, DATE '2020-06-01', 32817)")
    c.execute("""INSERT INTO device_exposure (device_exposure_id, person_id, device_concept_id,
                 device_exposure_start_date, device_type_concept_id) VALUES (1, 2, 0, DATE '2019-12-01', 32817)""")
    c.execute("""INSERT INTO observation (observation_id, person_id, observation_concept_id, observation_date,
                 observation_type_concept_id) VALUES (1, 2, 0, DATE '2020-04-01', 32817)""")
    build_observation_period(c, max_date="2021-01-01")
    spans = dict((r[0], r[1:]) for r in c.execute(
        "SELECT person_id, observation_period_start_date::VARCHAR, observation_period_end_date::VARCHAR "
        "FROM observation_period").fetchall())
    assert spans == {1: ("2020-01-01", "2020-06-01"), 2: ("2019-12-01", "2020-04-01")}
    build_observation_period(c, max_date="2021-01-01", event_domains="legacy")
    spans = dict((r[0], r[1:]) for r in c.execute(
        "SELECT person_id, observation_period_start_date::VARCHAR, observation_period_end_date::VARCHAR "
        "FROM observation_period").fetchall())
    assert spans == {1: ("2020-01-01", "2020-01-03"), 2: ("2020-01-01", "2020-01-03")}
    with pytest.raises(ValueError, match="event_domains"):
        build_observation_period(c, event_domains="some")


# --- F22: "inpatient" covers Emergency Room and Inpatient Visit (262) ----------------------------------------------

def test_inpatient_visit_type_includes_262_and_inpatient_only_keeps_9201():
    from omop_etl.cohort import _VISIT_TYPE_CONCEPTS

    assert set(_VISIT_TYPE_CONCEPTS["inpatient"]) == {262, 9201}
    assert _VISIT_TYPE_CONCEPTS["inpatient_only"] == (9201,)


# --- F4: manuscript dependencies are an extra, and the study run stops early without them -------------------------

def test_manuscript_dependencies_are_an_extra_not_core():
    if tomllib is None:
        pytest.skip("tomllib needs Python 3.11")
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    core = {re.split(r"[<>=!~ ;\[]", d, maxsplit=1)[0].lower() for d in pyproject["project"]["dependencies"]}
    extra = {re.split(r"[<>=!~ ;\[]", d, maxsplit=1)[0].lower() for d in pyproject["project"]["optional-dependencies"]["manuscript"]}
    dev = {re.split(r"[<>=!~ ;\[]", d, maxsplit=1)[0].lower() for d in pyproject["project"]["optional-dependencies"]["dev"]}
    assert extra == {"pypdf", "grateful_py", "jinja2"}
    assert not core & extra
    assert extra <= dev
    for f in ("Dockerfile", "Dockerfile.dgx"):
        assert re.search(r"\[[^\]]*\bmanuscript\b[^\]]*\]", (ROOT / f).read_text(encoding="utf-8")), f


def test_study_run_stops_before_work_without_the_manuscript_extra(monkeypatch, tmp_path):
    import importlib.util

    from omop_etl import study_run

    real = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a, **k: None if name == "pypdf" else real(name, *a, **k))
    with pytest.raises(ImportError, match=r"pypdf.*omop-duck-db\[manuscript\]"):
        study_run.run_study(tmp_path / "no_dbs", tmp_path / "out", sites=["x"])
    assert not (tmp_path / "out").exists()
    study_run.require_manuscript_extra(pdf_scan=False)  # no PDF to scan: pypdf not needed


def test_cdm_source_etl_reference_can_be_set():
    from omop_etl import build_schema
    from omop_etl.build_omop_cdm import load_cdm_source

    c = duckdb.connect()
    build_schema(c)
    load_cdm_source(c)
    assert c.execute("SELECT cdm_etl_reference FROM cdm_source").fetchone()[0] == "https://github.com/jkylearmstrong/omop-duck-db"
    load_cdm_source(c, cdm_etl_reference="https://example.org/site-etl", source_documentation_reference="local docs")
    assert c.execute("SELECT cdm_etl_reference, source_documentation_reference FROM cdm_source").fetchone() == (
        "https://example.org/site-etl", "local docs")
