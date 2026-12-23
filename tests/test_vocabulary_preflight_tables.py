"""vocabulary_preflight must not pass when a clinical table is missing, empty or unreadable (it returned passed = True)."""

import duckdb
import pytest

from omop_etl import vocabulary_preflight

TABLES = {"drug_exposure": "drug_concept_id", "condition_occurrence": "condition_concept_id", "measurement": "measurement_concept_id"}


def _con(skip=(), empty=(), unreadable=()):
    con = duckdb.connect()
    con.execute("CREATE TABLE concept (concept_id INTEGER, vocabulary_id VARCHAR); INSERT INTO concept VALUES (1, 'LOINC')")
    con.execute("CREATE TABLE concept_ancestor (ancestor_concept_id INTEGER, descendant_concept_id INTEGER)")
    for t, col in TABLES.items():
        if t in skip:
            continue
        con.execute(f"CREATE TABLE {t} ({'other_column' if t in unreadable else col} INTEGER, drug_type_concept_id INTEGER)")
        if t not in empty:
            con.execute(f"INSERT INTO {t} VALUES (1, 38000177)")
    return con


def _run(con, **kw):
    return vocabulary_preflight(con, required=["LOINC"], fail_fast=False, **kw)


def test_complete_database_passes():
    assert _run(_con())["passed"] is True


@pytest.mark.parametrize("table", TABLES)
@pytest.mark.parametrize("how, text", [("skip", "is missing"), ("empty", "is empty"), ("unreadable", "could not be read")])
def test_a_table_that_was_not_checked_fails(table, how, text):
    r = _run(_con(**{how: [table]}))
    assert r["passed"] is False
    assert [i for i in r["issues"] if table in i and text in i] and len(r["issues"]) == 1
    # a site that legitimately lacks the table says so
    assert _run(_con(**{how: [table]}), required_tables=[t for t in TABLES if t != table])["passed"] is True


def test_fail_fast_raises_and_names_every_table():
    with pytest.raises(ValueError, match="(?s)drug_exposure.*condition_occurrence.*measurement"):
        vocabulary_preflight(_con(skip=TABLES), required=["LOINC"])
    assert _run(_con(skip=TABLES), required_tables=())["passed"] is True


def test_an_optional_table_that_is_there_is_still_checked():
    con = _con()
    con.execute("UPDATE measurement SET measurement_concept_id = 0")
    r = _run(con, required_tables=())
    assert r["passed"] is False and "unmapped rate" in r["issues"][0]


def test_unknown_required_table_is_refused():
    with pytest.raises(ValueError, match="unknown table"):
        _run(_con(), required_tables=["mesurement"])


def test_required_vocabularies_decides_whether_atc_is_needed():
    r = vocabulary_preflight(_con(), required_vocabularies=["LOINC"], fail_fast=False)
    assert r["passed"] is True, r["issues"]
