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


def test_laplace_draw_follows_the_laplace_cdf():
    """Kolmogorov-Smirnov on the unrounded draw: whatever sign convention the formula uses, the values are Laplace(0, b)."""
    from omop_etl.federation import _laplace_sql

    b, n = 3.0, 20000
    con = duckdb.connect()
    con.execute("SELECT setseed(0.25)")
    x = sorted(r[0] for r in con.execute(f"SELECT {_laplace_sql('u', b)} FROM (SELECT random() - 0.5 AS u FROM range({n}))").fetchall())

    def cdf(v):
        return 0.5 * math.exp(v / b) if v < 0 else 1 - 0.5 * math.exp(-v / b)
    d = max(max((i + 1) / n - cdf(v), cdf(v) - i / n) for i, v in enumerate(x))
    assert d < 1.36 / math.sqrt(n)                          # KS critical value at the 5% level
    assert abs(sum(v > 0 for v in x) / n - 0.5) < 0.015     # symmetric about 0
    assert abs(sorted(abs(v) for v in x)[n // 2] - b * math.log(2)) < 0.15  # median |X| = b ln 2


def _probe(tmp_path, module_source):
    """Run check_env's probe with a fake ``numpy`` on the path; return its output."""
    import json
    import subprocess

    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import check_env
    finally:
        sys.path.pop(0)
    (tmp_path / "numpy.py").write_text(module_source)
    env = {**__import__("os").environ, "PYTHONPATH": str(tmp_path)}
    out = subprocess.run([sys.executable, "-c", check_env._PROBE_SNIPPET], capture_output=True, text=True, env=env, timeout=300)
    return check_env, json.loads(out.stdout.strip().splitlines()[-1]), out.stderr


def test_check_env_tells_a_broken_import_from_a_missing_package(tmp_path):
    check_env, got, err = _probe(tmp_path, "raise ImportError('numpy ABI mismatch: compiled against 2.x')\n")
    assert got["numpy"] is None
    assert "numpy ABI mismatch" in got["_import_errors"]["numpy"]
    assert "[check_env] failed to import numpy" in err
    ref = {"versions": {"numpy": "1.26.4"}, "optional": ["numpy"], "compatible_ranges": {"numpy": ">=1.26"}}
    row = check_env.compare_environment(got, ref)[0]
    assert row["status"] == "import_error" and row["compatible"] is False   # never read as "missing", even when optional
    missing = check_env.compare_environment({"numpy": None, "_import_errors": {}}, ref)[0]
    assert missing["status"] == "missing" and missing["compatible"] is True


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

def _encounter_db(tmp_path, edit):
    """Run the ETL on a copy of the sample whose encounter.csv is changed by ``edit(header, rows)``; return the ENCOUNTER audit."""
    import shutil

    from omop_etl import build_schema

    src = tmp_path / "src"
    shutil.copytree(SAMPLE_DIR, src)
    enc = (src / "encounter.csv").read_text().splitlines()
    header = enc[0].split(",")
    rows = [r.split(",") for r in enc[1:]]
    rows = edit(header, rows)
    (src / "encounter.csv").write_text("\n".join([enc[0]] + [",".join(r) for r in rows]) + "\n")
    db = tmp_path / "cdm.duckdb"
    c = duckdb.connect(str(db)); build_schema(c); c.close()
    captured = []
    etl_pcornet(str(src), str(db), key_check="ignore", date_audit_callback=captured.extend)
    return next(r for r in captured if r["source"] == "ENCOUNTER"), db


def _ip_rows(header, rows):
    i_type = header.index("ENC_TYPE")
    return [r for r in rows if r[i_type] in ("IP", "EI")]


def test_missing_discharge_dates_are_counted_and_printed(tmp_path, capsys):
    def edit(h, rows):
        _ip_rows(h, rows)[0][h.index("DISCHARGE_DATE")] = ""
        return rows
    audit, _ = _encounter_db(tmp_path, edit)
    assert audit["end_date_from_admit"]["inpatient"] == 1
    assert "1 inpatient (IP/EI) stay(s) have no discharge date" in capsys.readouterr().out


def test_unparseable_discharge_date_counts_as_missing(tmp_path):
    def edit(h, rows):
        _ip_rows(h, rows)[0][h.index("DISCHARGE_DATE")] = "not-a-date"
        return rows
    audit, _ = _encounter_db(tmp_path, edit)
    assert audit["end_date_from_admit"]["inpatient"] == 1


def test_discharge_audit_ignores_orphans_and_unadmitted_rows(tmp_path):
    def edit(h, rows):
        ip = _ip_rows(h, rows)[0]
        i_dis, i_pat, i_adm, i_id = (h.index(c) for c in ("DISCHARGE_DATE", "PATID", "ADMIT_DATE", "ENCOUNTERID"))
        orphan = list(ip); orphan[i_id] = "FAKE-ORPHAN-E1"; orphan[i_pat] = "FAKE-NOT-IN-DEMOGRAPHIC"; orphan[i_dis] = ""
        unadmitted = list(ip); unadmitted[i_id] = "FAKE-NOADMIT-E1"; unadmitted[i_adm] = ""; unadmitted[i_dis] = ""
        return rows + [orphan, unadmitted]
    audit, _ = _encounter_db(tmp_path, edit)
    assert audit["end_date_from_admit"]["inpatient"] == 0   # neither row becomes a loaded stay


def test_discharge_audit_counts_a_duplicated_encounter_as_the_loader_keeps_it(tmp_path):
    seen = {}

    def edit(h, rows):
        ip = _ip_rows(h, rows)[0]
        i_dis, i_adm = h.index("DISCHARGE_DATE"), h.index("ADMIT_DATE")
        assert ip[i_dis] and ip[i_dis] != ip[i_adm]
        seen["id"] = ip[h.index("ENCOUNTERID")]
        dup = list(ip); dup[i_dis] = ""
        return rows + [dup]
    audit, db = _encounter_db(tmp_path, edit)
    zero_day = _rows(db, f"SELECT COUNT(*) FROM visit_occurrence WHERE visit_source_value = '{seen['id']}' "
                         "AND visit_end_date = visit_start_date")[0][0]
    assert _rows(db, f"SELECT COUNT(*) FROM visit_occurrence WHERE visit_source_value = '{seen['id']}'")[0][0] == 1
    assert audit["end_date_from_admit"]["inpatient"] == zero_day


# --- F12: lab units and qualitative results map to concepts from the vocabulary --------------------------------------

_UNIT_CONCEPTS = """
    (8554, 'percent', 'Unit', 'UCUM', 'Unit', 'S', '%', DATE '1970-01-01', DATE '2099-12-31', NULL),
    (8713, 'gram per deciliter', 'Unit', 'UCUM', 'Unit', 'S', 'g/dL', DATE '1970-01-01', DATE '2099-12-31', NULL),
    (8840, 'milligram per deciliter', 'Unit', 'UCUM', 'Unit', 'S', 'mg/dL', DATE '1970-01-01', DATE '2099-12-31', NULL),
    (8504, 'gram', 'Unit', 'UCUM', 'Unit', 'S', 'g', DATE '1970-01-01', DATE '2099-12-31', NULL),
    (9999101, 'Gauss', 'Unit', 'UCUM', 'Unit', 'S', 'G', DATE '1970-01-01', DATE '2099-12-31', NULL),
    (8555, 'second', 'Unit', 'UCUM', 'Unit', 'S', 's', DATE '1970-01-01', DATE '2099-12-31', NULL),
    (9999102, 'Siemens', 'Unit', 'UCUM', 'Unit', 'S', 'S', DATE '1970-01-01', DATE '2099-12-31', NULL),
    (45884084, 'Positive', 'Meas Value', 'LOINC', 'Answer', 'S', 'LA6576-8', DATE '1970-01-01', DATE '2099-12-31', NULL),
    (9191, 'Positive', 'Meas Value', 'SNOMED', 'Qualifier Value', 'S', '10828004', DATE '1970-01-01', DATE '2099-12-31', NULL),
    (9189, 'Negative', 'Meas Value', 'SNOMED', 'Qualifier Value', 'S', '260385009', DATE '1970-01-01', DATE '2099-12-31', NULL),
    (4126681, 'Detected', 'Meas Value', 'SNOMED', 'Qualifier Value', 'S', '260373001', DATE '1970-01-01', DATE '2099-12-31', NULL),
    (9190, 'Not detected', 'Meas Value', 'SNOMED', 'Qualifier Value', 'S', '260415000', DATE '1970-01-01', DATE '2099-12-31', NULL),
    (9999103, 'Indeterminate', 'Meas Value', 'SNOMED', 'Qualifier Value', 'S', '82334004', DATE '1970-01-01', DATE '2099-12-31', NULL),
    (9999104, 'Borderline', 'Meas Value', 'SNOMED', 'Qualifier Value', 'S', '52101004', DATE '1970-01-01', DATE '2099-12-31', NULL)"""

# (id, LOINC, date, RESULT_NUM, RESULT_UNIT, RESULT_QUAL) -> expected (unit_concept_id, value_as_concept_id)
_LAB_CASES = [
    ("L01", "4548-4", "2024-01-05", "7.2", "%", "", (8554, 0)),          # exact UCUM code
    ("L02", "1751-7", "2024-02-10", "3.9", "G/DL", "", (8713, 0)),       # reviewed spelling G/DL -> g/dL
    ("L03", "2345-7", "2024-02-10", "99", "mg/dl", "", (8840, 0)),       # reviewed spelling (any case) -> mg/dL
    ("L04", "1751-7", "2024-02-11", "4.0", "g", "", (8504, 0)),          # g is gram
    ("L05", "1751-7", "2024-02-12", "4.0", "G", "", (9999101, 0)),       # G is gauss: exact, never folded to gram
    ("L06", "1751-7", "2024-02-13", "4.0", "s", "", (8555, 0)),          # s is second
    ("L07", "1751-7", "2024-02-14", "4.0", "S", "", (9999102, 0)),       # S is siemens: exact, never folded to second
    ("L08", "1751-7", "2024-02-15", "4.0", "SEC", "", (8555, 0)),        # reviewed spelling SEC -> s
    ("L09", "1751-7", "2024-02-16", "4.0", "furlongs", "", (0, 0)),      # unknown unit: 0, text kept
    ("L10", "1751-7", "2024-02-17", "4.0", "Mg/dL", "", (8840, 0)),      # reviewed spelling, odd case
    ("L11", "94500-6", "2024-03-01", "", "", "POSITIVE", (0, 9191)),     # SNOMED "Positive", not the LOINC answer
    ("L12", "94500-6", "2024-03-02", "", "", "Negative", (0, 9189)),
    ("L13", "94500-6", "2024-03-03", "", "", "DETECTED", (0, 4126681)),
    ("L14", "94500-6", "2024-03-04", "", "", "not detected", (0, 9190)),
    ("L15", "94500-6", "2024-03-05", "", "", "UNDETECTED", (0, 9190)),
    ("L16", "94500-6", "2024-03-06", "", "", "INDETERMINATE", (0, 9999103)),
    ("L17", "94500-6", "2024-03-07", "", "", "BORDERLINE", (0, 9999104)),
    ("L18", "94500-6", "2024-03-08", "", "", "NI", (0, 0)),              # PCORnet no information
    ("L19", "94500-6", "2024-03-09", "", "", "UN", (0, 0)),              # PCORnet unknown
    ("L20", "94500-6", "2024-03-10", "", "", "OT", (0, 0)),              # PCORnet other
    ("L21", "94500-6", "2024-03-11", "", "", "UNDETERMINED", (0, 0)),    # not in the reviewed list
    ("L22", "94500-6", "2024-03-12", "", "", "EQUIVOCAL", (0, 0)),       # listed, but the vocabulary here lacks the concept
    ("L23", "94500-6", "2024-03-13", "", "", "positive?", (0, 0)),       # free text is not guessed
]


def _lab_db(tmp_path, capsys=None):
    import shutil

    from omop_etl import build_schema

    src = tmp_path / "src"
    shutil.copytree(SAMPLE_DIR, src)
    (src / "lab_result_cm.csv").write_text(
        "LAB_RESULT_CM_ID,PATID,ENCOUNTERID,LAB_LOINC,RESULT_DATE,RESULT_NUM,RESULT_UNIT,RESULT_QUAL,RAW_LAB_NAME,PROVIDERID\n"
        + "".join(f"{i},FAKE-P002,FAKE-E002,{loinc},{d},{num},{unit},{qual},Lab,FAKE-PR002\n"
                  for i, loinc, d, num, unit, qual, _ in _LAB_CASES))
    db = tmp_path / "cdm.duckdb"
    c = duckdb.connect(str(db))
    build_schema(c)
    c.execute("INSERT INTO concept VALUES " + _UNIT_CONCEPTS)
    c.close()
    captured = []
    etl_pcornet(str(src), str(db), key_check="ignore", date_audit_callback=captured.extend)
    rows = dict((r[0], r[1:]) for r in _rows(db, "SELECT measurement_source_value || '@' || CAST(measurement_date AS VARCHAR), "
                                                   "unit_concept_id, value_as_concept_id, unit_source_value, value_source_value "
                                                   "FROM measurement"))
    return rows, next(r for r in captured if r["source"] == "LAB_RESULT_CM")


def test_lab_units_and_qualitative_results_get_concepts(tmp_path):
    m, _ = _lab_db(tmp_path)
    for _id, loinc, d, num, unit, qual, expected in _LAB_CASES:
        got = m[f"{loinc}@{d}"]
        assert got[:2] == expected, (_id, unit, qual, got)
        assert got[2] == (unit or None), _id                      # the source unit is always kept
        assert got[3] == (num or qual or None), _id               # and the source result


def test_unmapped_lab_units_and_results_are_counted(tmp_path, capsys):
    _, audit = _lab_db(tmp_path)
    cm = audit["concept_mapping"]
    assert cm["unit_unmapped"] == 1 and cm["unit_unmapped_top"] == {"furlongs": 1}
    assert cm["result_unmapped"] == 3                           # UNDETERMINED, EQUIVOCAL, positive? (NI/UN/OT are not results)
    assert set(cm["result_unmapped_top"]) == {"UNDETERMINED", "EQUIVOCAL", "POSITIVE?"}
    out = capsys.readouterr().out
    assert "1 row(s) have a unit with no UCUM concept (most common: furlongs=1)" in out
    assert "3 row(s) have a non-numeric result with no Meas Value concept" in out


def test_lab_spelling_tables_never_fold_case_sensitive_units():
    import csv

    folder = ROOT / "inst" / "extdata" / "lab_mappings"
    with open(folder / "ucum_unit_variants.csv", encoding="utf-8") as fh:
        units = list(csv.DictReader(fh))
    keys = [r["source_unit"] for r in units]
    assert len(keys) == len(set(keys)) and all(k == k.upper().strip() for k in keys)
    # a spelling whose meaning depends on case must not be listed
    assert not {"G", "S", "MS", "M", "L", "MG", "KS", "PS"} & set(keys)
    with open(folder / "result_qual_values.csv", encoding="utf-8") as fh:
        quals = {r["source_value"] for r in csv.DictReader(fh)}
    assert not {"NI", "UN", "OT"} & quals
    assert {"POSITIVE", "NEGATIVE", "DETECTED", "NOT DETECTED", "INDETERMINATE", "BORDERLINE"} <= quals


# --- F6: drug eras per ingredient with gap_days; observation periods cover observations, devices and death ----------

def _era_db(exposures):
    """``exposures``: (id, drug_concept_id, start, end) with ISO dates; person 1."""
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
    for i, cid, s, e in exposures:
        c.execute(f"""INSERT INTO drug_exposure (drug_exposure_id, person_id, drug_concept_id, drug_exposure_start_date,
                      drug_exposure_end_date, drug_type_concept_id) VALUES ({i}, 1, {cid}, DATE '{s}', DATE '{e}', 32817)""")
    return c


def _eras(c):
    return c.execute("SELECT drug_concept_id, drug_era_start_date::VARCHAR, drug_era_end_date::VARCHAR, "
                     "drug_exposure_count, gap_days FROM drug_era ORDER BY drug_era_start_date").fetchall()


A, B = 19059056, 19073183  # two aspirin products: one ingredient


@pytest.mark.parametrize("exposures, expected", [
    # separated: Jan 1-20 and Feb 1-Mar 2 (2020); Jan 21-31 is uncovered = 11 days
    ([(1, A, "2020-01-01", "2020-01-20"), (2, A, "2020-02-01", "2020-03-02")], [(1112807, "2020-01-01", "2020-03-02", 2, 11)]),
    # adjacent: Jan 1-10 then Jan 11-20, no uncovered day
    ([(1, A, "2020-01-01", "2020-01-10"), (2, B, "2020-01-11", "2020-01-20")], [(1112807, "2020-01-01", "2020-01-20", 2, 0)]),
    # overlapping products of one ingredient: covered once, no gap
    ([(1, A, "2020-01-01", "2020-01-10"), (2, B, "2020-01-05", "2020-01-20")], [(1112807, "2020-01-01", "2020-01-20", 2, 0)]),
    # same-day exposures: one day
    ([(1, A, "2020-01-01", "2020-01-01"), (2, B, "2020-01-01", "2020-01-01")], [(1112807, "2020-01-01", "2020-01-01", 2, 0)]),
    # two gaps in one era: Jan 11-15 (5) and Jan 26-31 (6)
    ([(1, A, "2020-01-01", "2020-01-10"), (2, A, "2020-01-16", "2020-01-25"), (3, B, "2020-02-01", "2020-02-05")],
     [(1112807, "2020-01-01", "2020-02-05", 3, 11)]),
    # 30 uncovered days still join (persistence window), 31 start a new era
    ([(1, A, "2020-01-01", "2020-01-01"), (2, A, "2020-01-31", "2020-01-31"), (3, A, "2020-03-03", "2020-03-03")],
     [(1112807, "2020-01-01", "2020-01-31", 2, 29), (1112807, "2020-03-03", "2020-03-03", 1, 0)]),
])
def test_drug_era_counts_uncovered_calendar_days(exposures, expected):
    from omop_etl import build_drug_era

    c = _era_db(exposures)
    build_drug_era(c)
    assert _eras(c) == expected


def test_drug_era_missing_end_uses_days_supply_inclusively():
    from omop_etl.build_omop_cdm import DRUG_ERA_INGREDIENT_SQL

    c = _era_db([])
    # drug_exposure_end_date is NOT NULL in the CDM DDL; another builder's table may allow NULL, so test the rule on one
    c.execute("ALTER TABLE drug_exposure ALTER COLUMN drug_exposure_end_date DROP NOT NULL")
    c.execute("""INSERT INTO drug_exposure (drug_exposure_id, person_id, drug_concept_id, drug_exposure_start_date,
                 drug_exposure_end_date, days_supply, drug_type_concept_id) VALUES
                 (1, 1, 19059056, DATE '2020-02-01', NULL, 30, 32817),
                 (2, 2, 19059056, DATE '2020-02-01', NULL, 1, 32817),
                 (3, 3, 19059056, DATE '2020-02-01', NULL, 0, 32817),
                 (4, 4, 19059056, DATE '2020-02-01', NULL, NULL, 32817)""")
    c.execute(DRUG_ERA_INGREDIENT_SQL)
    ends = dict(c.execute("SELECT person_id, drug_era_end_date::VARCHAR FROM drug_era").fetchall())
    assert ends == {1: "2020-03-01", 2: "2020-02-01", 3: "2020-02-01", 4: "2020-02-01"}  # 2020 is a leap year


def test_drug_era_reports_exposures_without_an_ingredient(capsys):
    from omop_etl import build_drug_era

    c = _era_db([(1, A, "2020-01-01", "2020-01-10"), (2, 99999001, "2020-01-01", "2020-01-02")])
    build_drug_era(c)
    assert [e[0] for e in _eras(c)] == [1112807]
    assert "1 mapped drug exposure(s) have no RxNorm ingredient" in capsys.readouterr().out


def test_drug_era_legacy_keeps_eras_per_drug_concept():
    from omop_etl import build_drug_era

    c = _era_db([(1, A, "2020-01-01", "2020-01-10"), (2, B, "2020-01-05", "2020-01-20"), (3, 99999001, "2020-01-01", "2020-01-02")])
    build_drug_era(c, by="legacy")
    ids = {r[0] for r in c.execute("SELECT DISTINCT drug_concept_id FROM drug_era").fetchall()}
    assert ids == {A, B, 99999001}
    assert c.execute("SELECT COUNT(*) FROM drug_era WHERE gap_days IS NOT NULL").fetchone()[0] == 0
    with pytest.raises(ValueError, match="ingredient"):
        build_drug_era(c, by="drug")


@pytest.mark.parametrize("sup, end", [("30", "2024-03-01"), ("1", "2024-02-01"), ("0", "2024-02-01"), ("", "2024-02-01"),
                                      ("-5", "2024-02-01"), ("abc", "2024-02-01")])
def test_dispensing_end_date_is_the_last_day_of_supply(tmp_path, sup, end):
    import shutil

    from omop_etl import build_schema

    src = tmp_path / "src"
    shutil.copytree(SAMPLE_DIR, src)
    for f in ("prescribing.csv", "med_admin.csv", "dispensing.csv"):
        (src / f).unlink(missing_ok=True)
    (src / "dispensing.csv").write_text("DISPENSINGID,PATID,PRESCRIBINGID,DISPENSING_DATE,NDC,DISPENSING_SUP,DISPENSING_AMT\n"
                                        f"D1,FAKE-P001,,2024-02-01,00000000001,{sup},30\n")
    db = tmp_path / "cdm.duckdb"
    c = duckdb.connect(str(db)); build_schema(c); c.close()
    etl_pcornet(str(src), str(db), key_check="ignore")
    got = _rows(db, "SELECT drug_exposure_start_date::VARCHAR, drug_exposure_end_date::VARCHAR FROM drug_exposure")
    assert got == [("2024-02-01", end)]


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


def test_visit_type_reconciliation_counts_the_262_stays():
    from omop_etl import build_schema
    from omop_etl.etl_reconciliation import visit_type_reconciliation

    c = duckdb.connect()
    build_schema(c)
    for pid, concept in [(1, 9201), (2, 262), (3, 262), (4, 9203)]:
        c.execute(f"INSERT INTO person (person_id, gender_concept_id, year_of_birth, race_concept_id, ethnicity_concept_id) "
                  f"VALUES ({pid}, 8507, 1950, 0, 0)")
        c.execute(f"""INSERT INTO visit_occurrence (visit_occurrence_id, person_id, visit_concept_id, visit_start_date,
                      visit_end_date, visit_type_concept_id) VALUES ({pid * 10}, {pid}, {concept}, DATE '2021-01-01',
                      DATE '2021-01-03', 32817)""")
    kw = dict(target_outcome="none", min_age=None, washin_days=None, followup_days=None, min_los_days=None,
              exclude_in_hospital_death=False, require_verified_followup=False)
    r = visit_type_reconciliation(c, min_cell=None, **kw).set_index("rule")
    assert r.loc["inpatient_only", "index_stays"] == 1 and r.loc["inpatient", "index_stays"] == 3
    assert r.loc["difference", "index_stays"] == 2 and r.loc["difference", "patients"] == 2
    assert r.loc["inpatient", "index_262"] == 2 and r.loc["inpatient_only", "index_262"] == 0
    hidden = visit_type_reconciliation(c, **kw).set_index("rule")
    assert hidden.loc["inpatient", "index_stays"] == "<11" and hidden.loc["difference", "index_stays"] == "hidden"


# --- Review 2026-12-13 (second paste) item 3: federated views align columns across sites ---------------------------

def test_federated_views_align_columns_across_sites(tmp_path):
    from omop_etl import create_federated_consortium

    paths = {}
    for name, extra, order in (("Site A", "", "person_id, year_of_birth"), ("Site B", ", site_note VARCHAR", "year_of_birth, person_id")):
        p = tmp_path / f"{name[-1]}.duckdb"
        c = duckdb.connect(str(p))
        cols = {"person_id": "person_id BIGINT", "year_of_birth": "year_of_birth INTEGER"}
        c.execute(f"CREATE TABLE person ({', '.join(cols[x.strip()] for x in order.split(','))}{extra})")
        c.execute("INSERT INTO person (person_id, year_of_birth) VALUES (1, 1950)")
        if extra:
            c.execute("UPDATE person SET site_note = 'x'")
        c.close()
        paths[name] = str(p)
    with pytest.warns(UserWarning, match=r"v_person: column site_note is missing at Site A"):
        con = create_federated_consortium(paths)
    rows = con.execute("SELECT site_anon, person_id, year_of_birth, site_note FROM v_person ORDER BY site_anon").fetchall()
    assert rows == [("Site A", 1, 1950, None), ("Site B", 1, 1950, "x")]   # by name, whatever the column order


# --- F8 / F9: library output goes through the omop_etl logger; no exception is swallowed without a trace -----------

def test_no_silent_exception_handlers_in_the_package():
    pat = re.compile(r"except Exception(?: as \w+)?:[ \t]*(?:#[^\n]*)?\n[ \t]*pass[ \t]*$", re.M)
    offenders = [p.name for p in (ROOT / "python" / "omop_etl").glob("*.py") if pat.search(p.read_text(encoding="utf-8"))]
    assert offenders == []


def test_etl_progress_can_be_quieted_with_logging(tmp_path, capsys):
    import logging

    from omop_etl import build_schema

    db = tmp_path / "cdm.duckdb"
    c = duckdb.connect(str(db)); build_schema(c); c.close()
    capsys.readouterr()
    lg = logging.getLogger("omop_etl")
    old = lg.level
    lg.setLevel(logging.WARNING)
    try:
        etl_pcornet(str(SAMPLE_DIR), str(db), key_check="ignore")
    finally:
        lg.setLevel(old)
    assert "Loading PERSON" not in capsys.readouterr().out
    etl_pcornet(str(SAMPLE_DIR), str(db), key_check="ignore", overwrite=True)
    assert "Loading PERSON" in capsys.readouterr().out        # the default still prints, as print() did


def test_one_maps_to_definition_for_both_etls():
    for f in ("python/omop_etl/build_omop_cdm.py", "R/etl_pcornet.R"):
        text = (ROOT / f).read_text(encoding="utf-8")
        assert not re.search(r"SELECT concept_id_1, MIN\(concept_id_2\) AS concept_id_2\s+FROM concept_relationship", text), f
        assert text.count("@MAPS_TO@") >= 8, f
    from omop_etl.build_omop_cdm import maps_to_sql
    assert "relationship_id = 'Maps to' AND invalid_reason IS NULL" in maps_to_sql()


def test_validation_register_ids_are_unique():
    text = (ROOT / "validation" / "TEST_REGISTER.md").read_text(encoding="utf-8")
    ids = re.findall(r"^\| ([A-Z]+-\d+) \|", text, flags=re.M)
    assert len(ids) == len(set(ids)), sorted({i for i in ids if ids.count(i) > 1})


def test_enrollment_rows_left_out_are_counted(tmp_path, capsys):
    import shutil

    from omop_etl import build_schema
    from omop_etl.build_omop_cdm import load_enrollment_spans

    src = tmp_path / "src"
    shutil.copytree(SAMPLE_DIR, src)
    (src / "enrollment.csv").write_text("PATID,ENR_START_DATE,ENR_END_DATE\n"
                                        "FAKE-P001,2020-01-01,2020-12-31\n"
                                        "FAKE-NOBODY,2020-01-01,2020-12-31\n"
                                        "FAKE-P002,,2020-12-31\n"
                                        "FAKE-P002,2021-05-01,2021-01-01\n")
    db = tmp_path / "cdm.duckdb"
    c = duckdb.connect(str(db)); build_schema(c); c.close()
    etl_pcornet(str(src), str(db), key_check="ignore")
    capsys.readouterr()
    c = duckdb.connect(str(db))
    from omop_etl.build_omop_cdm import load_macros
    load_macros(c)
    assert load_enrollment_spans(c, str(src), max_date="2024-01-01") == 1
    assert "rows left out: unknown_patient=1, no_start_date=1, empty_after_clipping=1" in capsys.readouterr().out


def test_deprecated_dp_alias_is_removed_by_1_0_0():
    """Item 27: with_differential_privacy() is a deprecated alias, tracked here: this fails once the version reaches 1.0.0
    while the alias is still exported."""
    import omop_etl

    major = int(omop_etl.__version__.split(".")[0])
    if major >= 1:
        assert "with_differential_privacy" not in omop_etl.__all__
    else:
        with pytest.warns(FutureWarning, match="removed in 1.0.0"):
            con = duckdb.connect()
            con.execute("CREATE TABLE agg AS SELECT 1 AS cell, 50 AS n_patients")
            omop_etl.with_differential_privacy(con, "agg", epsilon=1.0)
