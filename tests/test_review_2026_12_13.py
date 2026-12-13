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
