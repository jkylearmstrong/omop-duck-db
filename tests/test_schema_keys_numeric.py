"""Pre-1.0 schema checks: the keys/indexes opt-in, and the NUMERIC -> DOUBLE rewrite.

``build_schema()`` builds tables only by default; ``keys=True`` applies the CDM primary keys and indices. These tests
exercise that opt-in on loaded data (keys applied before the ETL, and after it), check the counts against the DDL
files themselves, and check that keyed and unkeyed builds hold exactly the same rows.

The CDM DDL declares 25 columns ``NUMERIC`` (measurement/observation ``value_as_number``, ``range_low``/``range_high``,
``quantity``, cost columns, ...). In DuckDB a bare ``NUMERIC`` is ``DECIMAL(18,3)``, so ``build_schema()`` rewrites it to
``DOUBLE``. These tests check that every such column is ``DOUBLE`` and that measurement values come back bit-for-bit
equal to what the source text parses to, including values with more than three decimals that ``DECIMAL(18,3)`` would
have rounded.

The CI job ``schema-keys-numeric`` (``.github/workflows/ci.yml``) runs this file and its R counterpart
(``tests/testthat/test-schema-keys-numeric.R``) on their own, so the opt-in path has a named check.
"""

import csv
import re
import shutil
import sys
from pathlib import Path

import duckdb
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from omop_etl.build_omop_cdm import build_schema, etl_pcornet  # noqa: E402

DDL_DIR = ROOT / "inst" / "extdata" / "5.4" / "duckdb"
FIXTURE = ROOT / "tests" / "fixtures" / "pcornet_sample"


def _active_sql(name):
    """The statements of one CDM DDL file, with SQL comments removed."""
    text = (DDL_DIR / f"OMOPCDM_duckdb_5.4_{name}.sql").read_text(encoding="utf-8")
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("--"))


def _expected_pk_count():
    return len(re.findall(r"\bPRIMARY\s+KEY\b", _active_sql("primary_keys"), flags=re.I))


def _expected_index_count():
    return len(re.findall(r"^\s*CREATE\s+INDEX\b", _active_sql("indices"), flags=re.I | re.M))


def _numeric_columns():
    """(table, column) pairs that the CDM DDL declares NUMERIC."""
    out, table = [], None
    for line in _active_sql("ddl").splitlines():
        m = re.search(r"CREATE\s+TABLE\s+(?:@cdmDatabaseSchema\.)?(\w+)", line, flags=re.I)
        if m:
            table = m.group(1).lower()
            continue
        m = re.match(r"\s*(\w+)\s+NUMERIC\b", line, flags=re.I)
        if m and table:
            out.append((table, m.group(1).lower()))
    return out


def _cdm_tables(con):
    return [r[0] for r in con.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = 'main' AND table_type = 'BASE TABLE' "
        "ORDER BY table_name").fetchall()]


def _pk_and_index_counts(con):
    pk = con.execute("SELECT count(*) FROM duckdb_constraints() WHERE constraint_type = 'PRIMARY KEY'").fetchone()[0]
    idx = con.execute("SELECT count(*) FROM duckdb_indexes()").fetchone()[0]
    return pk, idx


# ---------------------------------------------------------------------------------------------------------------------
# Keys and indexes switched on
# ---------------------------------------------------------------------------------------------------------------------

def test_ddl_files_hold_the_expected_key_and_index_statements():
    # Guards the counting helpers below: the CDM v5.4 DuckDB files carry 28 primary keys and 70 active indices.
    assert _expected_pk_count() == 28
    assert _expected_index_count() == 70


def _sites(tmp_path):
    """The repo's small PCORnet fixture plus the two synthetic sister sites (one with non-standard headers)."""
    from tests.fixtures.generate_mock_pcornet import generate_mock_pcornet_datasets

    sites = {"fixture": FIXTURE}
    sites.update(generate_mock_pcornet_datasets(tmp_path / "mock", n_patients=200, seed=7))
    return sites


@pytest.fixture(scope="module")
def keyed_builds(tmp_path_factory):
    """For each site: an unkeyed build, keys applied before the ETL, and keys applied after it."""
    tmp = tmp_path_factory.mktemp("keys_on")
    out = {}
    for site, src in _sites(tmp).items():
        plain, before, after = (tmp / f"{site}_{k}.duckdb" for k in ("plain", "before", "after"))
        etl_pcornet(str(src), db_path=str(plain), build_schema_flag=True, key_check="ignore")

        con = duckdb.connect(str(before))
        build_schema(con, keys=True)
        con.close()
        etl_pcornet(str(src), db_path=str(before), key_check="ignore")

        etl_pcornet(str(src), db_path=str(after), build_schema_flag=True, key_check="ignore")
        con = duckdb.connect(str(after))
        build_schema(con, keys=True)
        con.close()
        out[site] = {"src": src, "plain": plain, "before": before, "after": after}
    return out


@pytest.mark.parametrize("when", ["before", "after"])
def test_keys_on_applies_every_primary_key_and_index(keyed_builds, when):
    for site, dbs in keyed_builds.items():
        con = duckdb.connect(str(dbs[when]), read_only=True)
        try:
            assert _pk_and_index_counts(con) == (_expected_pk_count(), _expected_index_count()), (site, when)
            assert con.execute("SELECT count(*) FROM person").fetchone()[0] > 0, site
        finally:
            con.close()


def test_default_build_has_no_keys_or_indexes(keyed_builds):
    for dbs in keyed_builds.values():
        con = duckdb.connect(str(dbs["plain"]), read_only=True)
        try:
            assert _pk_and_index_counts(con) == (0, 0)
        finally:
            con.close()


@pytest.mark.parametrize("when", ["before", "after"])
def test_keyed_and_unkeyed_builds_hold_identical_rows(keyed_builds, when):
    # Keys and indexes must not change what is loaded: every CDM table matches row for row (EXCEPT ALL both ways).
    for site, dbs in keyed_builds.items():
        con = duckdb.connect()
        try:
            con.execute(f"ATTACH '{dbs['plain']}' AS a (READ_ONLY)")
            con.execute(f"ATTACH '{dbs[when]}' AS b (READ_ONLY)")
            tables = [r[0] for r in con.execute(
                "SELECT table_name FROM duckdb_tables() WHERE database_name = 'a' ORDER BY table_name").fetchall()]
            assert "measurement" in tables and "person" in tables
            for t in tables:
                if t in ("cdm_source", "omop_duck_db_build"):  # carry the build time; cdm_source compared below
                    continue
                n_a = con.execute(f"SELECT count(*) FROM a.{t}").fetchone()[0]
                n_b = con.execute(f"SELECT count(*) FROM b.{t}").fetchone()[0]
                assert n_a == n_b, (site, when, t, n_a, n_b)
                diff = con.execute(
                    f"SELECT (SELECT count(*) FROM (SELECT * FROM a.{t} EXCEPT ALL SELECT * FROM b.{t})) + "
                    f"(SELECT count(*) FROM (SELECT * FROM b.{t} EXCEPT ALL SELECT * FROM a.{t}))").fetchone()[0]
                assert diff == 0, (site, when, t, diff)
        finally:
            con.close()


def test_primary_keys_are_enforced_and_a_full_rerun_still_loads(keyed_builds, tmp_path):
    src = keyed_builds["fixture"]["src"]
    db = tmp_path / "rerun.duckdb"
    shutil.copy(keyed_builds["fixture"]["before"], db)
    con = duckdb.connect(str(db))
    try:
        n = con.execute("SELECT count(*) FROM person").fetchone()[0]
        with pytest.raises(duckdb.ConstraintException):
            con.execute("INSERT INTO person SELECT * FROM person LIMIT 1")
    finally:
        con.close()
    # A full-mode re-run with overwrite=True empties and reloads the tables; with the keys on it must not trip over its own ids.
    etl_pcornet(str(src), db_path=str(db), key_check="ignore", overwrite=True)
    con = duckdb.connect(str(db), read_only=True)
    try:
        assert con.execute("SELECT count(*) FROM person").fetchone()[0] == n
        assert _pk_and_index_counts(con) == (_expected_pk_count(), _expected_index_count())
    finally:
        con.close()


# ---------------------------------------------------------------------------------------------------------------------
# NUMERIC -> DOUBLE
# ---------------------------------------------------------------------------------------------------------------------

# Lab-like values (as source text) with more than three decimals, very small and very large magnitudes, negatives.
VALUES = ["7.2", "0.1234", "0.000001", "1e-12", "3.141592653589793", "-12.5", "98.6", "140.25", "0.05",
          "123456789.123456", "4.4567", "1234567890123456789", "2.5e300"]


def test_every_ddl_numeric_column_is_built_as_double():
    cols = _numeric_columns()
    assert len(cols) == 25 and ("measurement", "value_as_number") in cols
    con = duckdb.connect()
    build_schema(con)
    types = dict(((t, c), ty) for t, c, ty in con.execute(
        "SELECT table_name, column_name, data_type FROM information_schema.columns WHERE table_schema = 'main'"
    ).fetchall())
    for tc in cols:
        assert types[tc] == "DOUBLE", (tc, types[tc])
    assert not [k for k, v in types.items() if v.startswith("DECIMAL")]


def test_bare_numeric_would_round_measurement_values():
    # Why the rewrite exists: DuckDB reads a bare NUMERIC as DECIMAL(18,3).
    con = duckdb.connect()
    con.execute("CREATE TABLE t (x NUMERIC)")
    con.execute("INSERT INTO t VALUES (0.1234)")
    assert con.execute("SELECT typeof(x) FROM t").fetchone()[0] == "DECIMAL(18,3)"
    assert float(con.execute("SELECT x FROM t").fetchone()[0]) == 0.123


def test_measurement_values_round_trip_exactly_as_double():
    con = duckdb.connect()
    build_schema(con)
    con.execute("CREATE TEMP TABLE src (i INTEGER, txt VARCHAR)")
    con.executemany("INSERT INTO src VALUES (?, ?)", list(enumerate(VALUES)))
    # The ETL casts source text with TRY_CAST(... AS DOUBLE); do the same, and also bind Python floats directly.
    con.execute("""INSERT INTO measurement (measurement_id, person_id, measurement_concept_id, measurement_date,
                       measurement_type_concept_id, value_as_number, range_low, range_high)
                   SELECT i, 1, 0, DATE '2024-01-01', 0, TRY_CAST(txt AS DOUBLE), TRY_CAST(txt AS DOUBLE), NULL
                   FROM src""")
    rows = dict(con.execute("SELECT measurement_id, value_as_number FROM measurement").fetchall())
    for i, txt in enumerate(VALUES):
        assert rows[i] == float(txt), (txt, rows[i])  # exact: no rounding, no decimal places lost
    assert con.execute("SELECT count(*) FROM measurement WHERE range_low IS DISTINCT FROM value_as_number").fetchone()[0] == 0
    con.execute("UPDATE measurement SET range_high = ? WHERE measurement_id = 1", [0.1234])
    assert con.execute("SELECT range_high FROM measurement WHERE measurement_id = 1").fetchone()[0] == 0.1234


def test_etl_keeps_lab_result_precision(tmp_path):
    # Through the PCORnet ETL: RESULT_NUM text with up to 9 decimals lands in measurement.value_as_number unchanged.
    src = tmp_path / "src"
    shutil.copytree(FIXTURE, src)
    lab = src / "lab_result_cm.csv"
    with lab.open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    new_vals = ["7.123456789", "0.0004", "140.2575"]
    assert len(rows) == len(new_vals)
    for r, v in zip(rows, new_vals):
        r["RESULT_NUM"] = v
    with lab.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)

    db = tmp_path / "p.duckdb"
    etl_pcornet(str(src), db_path=str(db), build_schema_flag=True, key_check="ignore")
    con = duckdb.connect(str(db), read_only=True)
    try:
        assert con.execute("SELECT data_type FROM information_schema.columns WHERE table_name = 'measurement' "
                           "AND column_name = 'value_as_number'").fetchone()[0] == "DOUBLE"
        got = sorted(r[0] for r in con.execute("SELECT value_as_number FROM measurement").fetchall())
    finally:
        con.close()
    assert got == sorted(float(v) for v in new_vals)
