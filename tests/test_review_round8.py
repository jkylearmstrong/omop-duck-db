"""Regression tests for the round-8 review (2026-12-08) of 0.47.0: F1 single-column 12-hour datetimes, F2 DQD provenance,
F3 blend-weight / logit degenerate inputs, F5 core install imports without the optional libraries."""
import re
import subprocess
import sys
from pathlib import Path

import duckdb
import numpy as np
import pytest

from omop_etl import build_schema
from omop_etl.blend_bundle import BlendBundleError, choose_blend_weight
from omop_etl.datetime_utils import DEFAULT_DATETIME_FORMATS, install_vectorized_strptime, vectorized_strptime
from omop_etl.dqd_catalog import run_dqd_catalog, run_dqd_full

REPO = Path(__file__).resolve().parents[1]
MACROS = REPO / "inst" / "sql" / "mapping_macros.sql"


@pytest.fixture()
def con():
    c = duckdb.connect()
    src = MACROS.read_text(encoding="utf-8")
    for m in re.finditer(r"CREATE OR REPLACE MACRO (parse_omop_date|normalize_time_str|parse_omop_datetime)\(.*?\n\);", src, re.S):
        c.execute(m.group(0))
    yield c
    c.close()


def _one(con, sql, params=None):
    return con.execute(sql, params or []).fetchall()[0][0]


# F1: one column holding a 12-hour datetime (no separate time column)
SINGLE_COLUMN = [
    ("2020-03-01 4:15 PM", "2020-03-01 16:15:00"),
    ("2020-03-01 12:05 AM", "2020-03-01 00:05:00"),
    ("2020-03-01 12:15 PM", "2020-03-01 12:15:00"),
    ("2020-03-01 4:15:09 pm", "2020-03-01 16:15:09"),
    ("03/01/2020 4:15 PM", "2020-03-01 16:15:00"),
    ("03/01/2020 11:59:59 PM", "2020-03-01 23:59:59"),
    ("01JAN2020 4:15 PM", "2020-01-01 16:15:00"),
    ("01JAN2020 4:15PM", "2020-01-01 16:15:00"),
]


@pytest.mark.parametrize("value,expected", SINGLE_COLUMN)
def test_vectorized_strptime_reads_a_single_column_12_hour_datetime(con, value, expected):
    assert str(_one(con, f"SELECT {vectorized_strptime('d')} FROM (SELECT ?::VARCHAR AS d)", [value])) == expected
    # with a time column too: a date that already carries a time keeps it
    assert str(_one(con, f"SELECT {vectorized_strptime('d', 't')} FROM (SELECT ?::VARCHAR AS d, NULL::VARCHAR AS t)", [value])) == expected


@pytest.mark.parametrize("value,expected", SINGLE_COLUMN)
def test_vectorized_strptime_macro_reads_a_single_column_12_hour_datetime(value, expected):
    c = duckdb.connect()
    install_vectorized_strptime(c)
    assert str(_one(c, "SELECT vectorized_strptime(?, NULL)", [value])) == expected


@pytest.mark.parametrize("value,expected", SINGLE_COLUMN + [("01JAN2020 16:15", "2020-01-01 16:15:00"),
                                                            ("03/01/2020 16:15:30", "2020-03-01 16:15:30")])
def test_parse_omop_datetime_keeps_the_time_of_a_single_column_datetime(con, value, expected):
    assert str(_one(con, "SELECT parse_omop_datetime(?, NULL)", [value])) == expected


@pytest.mark.parametrize("d,t,expected", [
    ("2020-03-01", "4:15 PM", "2020-03-01 16:15:00"),     # split form, unchanged
    ("05JAN2020", "4:15 PM", "2020-01-05 16:15:00"),
    ("2020-03-01", None, "2020-03-01 00:00:00"),         # date only -> midnight, unchanged
    ("01JAN2020", None, "2020-01-01 00:00:00"),
    ("2020-03-01 16:15:00", None, "2020-03-01 16:15:00"),
    ("01AUG2002", "1:01", "2002-08-01 01:01:00"),
])
def test_parse_omop_datetime_values_that_parsed_before_are_unchanged(con, d, t, expected):
    assert str(_one(con, "SELECT parse_omop_datetime(?, ?)", [d, t])) == expected


@pytest.mark.parametrize("value", ["garbage", "2020-13-45 4:15 PM", "", None])
def test_unparseable_single_column_values_stay_null(con, value):
    assert _one(con, "SELECT parse_omop_datetime(?, NULL)", [value]) is None
    assert _one(con, f"SELECT {vectorized_strptime('d')} FROM (SELECT ?::VARCHAR AS d)", [value]) is None


def test_default_formats_have_12_hour_shapes_and_keep_the_24_hour_order():
    fm = list(DEFAULT_DATETIME_FORMATS)
    assert fm[:3] == ["%d%b%Y %H:%M", "%Y-%m-%d %H:%M:%S", "%m/%d/%Y %H:%M"]
    for shape in ("%Y-%m-%d", "%m/%d/%Y", "%d%b%Y"):
        assert f"{shape} %I:%M %p" in fm and f"{shape} %I:%M:%S %p" in fm


def test_r_and_python_default_formats_match():
    r_src = (REPO / "R" / "datetime_utils.R").read_text(encoding="utf-8")
    block = r_src.split("DEFAULT_DATETIME_FORMATS <- c(", 1)[1].split(")", 1)[0]
    assert re.findall(r'"([^"]+)"', block) == list(DEFAULT_DATETIME_FORMATS)


# F2: provenance in the DQD catalog JSON
def test_dqd_catalog_metadata_carries_package_and_database_identity(tmp_path):
    from omop_etl import __version__

    c = duckdb.connect()
    build_schema(c)
    out = run_dqd_catalog(c, output_json=tmp_path / "dqd.json")["Metadata"]
    assert out["package"] == "omop-duck-db" and out["package_version"] == __version__
    assert out["duckdb_version"] == duckdb.__version__
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", out["database_fingerprint"])
    assert '"database_fingerprint"' in (tmp_path / "dqd.json").read_text(encoding="utf-8")
    # same database -> same fingerprint; full run carries it too
    assert run_dqd_full(c)["Metadata"]["database_fingerprint"] == out["database_fingerprint"]
    # a changed database -> a different fingerprint
    c.execute("INSERT INTO person (person_id, gender_concept_id, year_of_birth, race_concept_id, ethnicity_concept_id) "
              "VALUES (1, 8507, 1970, 8527, 38003564)")
    assert run_dqd_catalog(c)["Metadata"]["database_fingerprint"] != out["database_fingerprint"]


def test_dqd_metadata_holds_no_path(tmp_path):
    db = tmp_path / "Some Named Site.duckdb"
    c = duckdb.connect(str(db))
    build_schema(c)
    meta = run_dqd_catalog(c)["Metadata"]
    c.close()
    assert "Some Named Site" not in repr(meta) and str(tmp_path) not in repr(meta)


# F3: degenerate blend-weight inputs fail with a clear error, before sklearn is needed
def test_choose_blend_weight_single_class_slice():
    with pytest.raises(BlendBundleError, match="only one outcome class"):
        choose_blend_weight([0, 0, 0, 0], [0.1, 0.2, 0.3, 0.4], [0.2, 0.1, 0.4, 0.3])


def test_choose_blend_weight_grid_without_an_interior_point():
    with pytest.raises(BlendBundleError, match="strictly between 0 and 1"):
        choose_blend_weight([0, 1, 0, 1], [0.1, 0.8, 0.3, 0.6], [0.2, 0.7, 0.4, 0.9], grid=[0.0, 1.0])
    with pytest.raises(BlendBundleError, match="strictly between 0 and 1"):
        choose_blend_weight([0, 1, 0, 1], [0.1, 0.8, 0.3, 0.6], [0.2, 0.7, 0.4, 0.9], grid=[])


def test_choose_blend_weight_bad_shapes_and_values():
    with pytest.raises(BlendBundleError, match="same length"):
        choose_blend_weight([0, 1, 0], [0.1, 0.8], [0.2, 0.7, 0.4])
    with pytest.raises(BlendBundleError, match="finite"):
        choose_blend_weight([0, 1], [0.1, np.nan], [0.2, 0.7])
    with pytest.raises(BlendBundleError, match=r"\[0, 1\]"):
        choose_blend_weight([0, 1], [0.1, 0.8], [0.2, 0.7], grid=[0.5, 1.5])


def test_choose_blend_weight_still_works():
    pytest.importorskip("sklearn")
    rng = np.random.default_rng(0)
    y = rng.integers(0, 2, 200)
    out = choose_blend_weight(y, y * 0.5 + rng.random(200) * 0.5, rng.random(200))
    assert 0.0 < out["weight"] < 1.0 and len(out["table"]) == 11


def test_export_blend_logit_refuses_a_degenerate_rate():
    sys.path.insert(0, str(REPO / "scripts"))
    try:
        src = (REPO / "scripts" / "export_blend.py").read_text(encoding="utf-8")
        ns: dict = {"np": np}
        exec(re.search(r"def _logit\(.*?\n(?=\n\n)", src, re.S).group(0), ns)  # the helper alone: the script needs torch
    finally:
        sys.path.remove(str(REPO / "scripts"))
    logit = ns["_logit"]
    assert logit(0.5) == 0.0
    for bad in (0.0, 1.0, float("nan"), -0.1):
        with pytest.raises(SystemExit, match="strictly between 0 and 1"):
            logit(bad, "training rate")


# F5: the core install imports without scipy (it is in the [ml] / [dev] extras, not a core dependency)
def test_omop_etl_imports_without_scipy():
    code = ("import sys; sys.modules['scipy'] = None; sys.modules['scipy.stats'] = None; "
            "sys.path.insert(0, sys.argv[1]); import omop_etl; print(omop_etl.__version__)")
    r = subprocess.run([sys.executable, "-c", code, str(REPO / "python")], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-2000:]
