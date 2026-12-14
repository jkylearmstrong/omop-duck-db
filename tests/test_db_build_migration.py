"""Review item 47: a builder stamp, a warning for stale or unknown builds, and migrate_database() for databases built by an
earlier release. The proof: a database built under the 0.49.0 stored rules, migrated, holds the same rows as a fresh
0.50.0 build of the same source. Register ET-23 (stamp and warning) and ET-24 (migration)."""

from __future__ import annotations

import contextlib
import io
import shutil
from pathlib import Path

import duckdb
import pytest
from omop_etl import (
    check_database_build,
    etl_pcornet,
    migrate_database,
    read_build_history,
)
from omop_etl.build_omop_cdm import build_drug_era, build_observation_period
from omop_etl.db_build import (
    _WARNED,
    BUILD_TABLE,
    STORED_RULES,
    DatabaseBuildNote,
    DatabaseBuildWarning,
    warn_if_stale,
)
from test_review_2026_12_13 import _LAB_CASES, _UNIT_CONCEPTS

SAMPLE = Path(__file__).resolve().parent / "fixtures" / "pcornet_sample"
COMPARED = ("person", "visit_occurrence", "condition_occurrence", "drug_exposure", "measurement", "observation_period",
            "drug_era", "condition_era", "death")
DRUG_CONCEPTS = """
    (1112807, 'aspirin', 'Drug', 'RxNorm', 'Ingredient', 'S', '1191', DATE '1970-01-01', DATE '2099-12-31', NULL),
    (19059056, 'aspirin 81 MG Oral Tablet', 'Drug', 'RxNorm', 'Clinical Drug', 'S', '243670', DATE '1970-01-01', DATE '2099-12-31', NULL)"""


def _source(tmp_path) -> Path:
    """The sample extract plus labs with units and results, dispensings with supply, a death and an orphan diagnosis."""
    src = tmp_path / "src"
    shutil.copytree(SAMPLE, src)
    (src / "lab_result_cm.csv").write_text(
        "LAB_RESULT_CM_ID,PATID,ENCOUNTERID,LAB_LOINC,RESULT_DATE,RESULT_NUM,RESULT_UNIT,RESULT_QUAL,RAW_LAB_NAME,PROVIDERID\n"
        + "".join(f"{i},FAKE-P002,FAKE-E002,{loinc},{d},{num},{unit},{qual},Lab,FAKE-PR002\n"
                  for i, loinc, d, num, unit, qual, _ in _LAB_CASES))
    (src / "dispensing.csv").write_text(
        "DISPENSINGID,PATID,PRESCRIBINGID,DISPENSING_DATE,NDC,DISPENSING_TYPE,DISPENSING_SUP,DISPENSING_AMT\n"
        "D1,FAKE-P001,,2024-02-01,243670,RX,30,30\nD2,FAKE-P001,,2024-03-15,243670,RX,30,30\n"
        "D3,FAKE-P002,,2024-02-01,243670,RX,,30\n", encoding="utf-8")
    (src / "death.csv").write_text("PATID,DEATH_DATE,DEATH_SOURCE\nFAKE-P002,2024-11-30,L\n", encoding="utf-8")
    with open(src / "diagnosis.csv", "a", encoding="utf-8") as fh:
        fh.write("FAKE-DX999,FAKE-P999,,I12,10,2024-01-05,2024-01-05,S,\n")
    return src


def _build(src: Path, db: Path) -> None:
    from omop_etl import build_schema

    c = duckdb.connect(str(db))
    build_schema(c)
    c.execute("INSERT INTO concept VALUES " + _UNIT_CONCEPTS + "," + DRUG_CONCEPTS)
    c.execute("INSERT INTO concept_ancestor VALUES (1112807, 1112807, 0, 0), (1112807, 19059056, 1, 1)")
    c.close()
    with contextlib.redirect_stdout(io.StringIO()):
        etl_pcornet(str(src), str(db), key_check="ignore", data_cutoff="2025-01-01")


def _make_049(db: Path) -> None:
    """Put a 0.50.0 build back on the 0.49.0 stored rules, as a 0.49.0 build of the same source would hold them."""
    c = duckdb.connect(str(db))
    c.execute("INSERT INTO condition_occurrence (condition_occurrence_id, person_id, condition_concept_id, condition_start_date, "
              "condition_type_concept_id) VALUES (999999, 987654, 0, DATE '2024-01-05', 32840)")  # an orphan row kept
    c.execute("UPDATE drug_exposure SET drug_exposure_end_date = drug_exposure_start_date, "
              "drug_exposure_end_datetime = drug_exposure_start_datetime WHERE drug_type_concept_id = 38000175")
    c.execute("UPDATE measurement SET unit_concept_id = 0, unit_source_concept_id = 0, value_as_concept_id = 0 "
              "WHERE measurement_type_concept_id = 32817")  # 0.49.0 wrote 0 for every lab row
    build_observation_period(c, max_date="2025-01-01", event_domains="legacy")
    build_drug_era(c, by="legacy")
    c.execute(f"DROP TABLE {BUILD_TABLE}")
    c.close()


def _table(db: Path, t: str):
    with duckdb.connect(str(db), read_only=True) as c:
        cols = [r[0] for r in c.execute(f"DESCRIBE {t}").fetchall() if not r[0].endswith("_id") or r[0] == "person_id"
                or r[0].endswith("concept_id")]
        return sorted(c.execute(f"SELECT {', '.join(cols)} FROM {t}").fetchall(), key=repr)


@pytest.fixture(scope="module")
def builds(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("mig")
    src = _source(tmp)
    fresh, old = tmp / "fresh.duckdb", tmp / "old.duckdb"
    _build(src, fresh)
    shutil.copy(fresh, old)
    _make_049(old)
    return fresh, old


def test_a_package_build_is_stamped_and_current(builds):
    fresh, _ = builds
    with duckdb.connect(str(fresh), read_only=True) as c:
        res = check_database_build(c)
        hist = read_build_history(c)
    assert res["status"] == "current" and res["builder"] == "omop-duck-db" and res["stale_rules"] == []
    assert hist[-1]["event"] == "build" and hist[-1]["rules"] == STORED_RULES and hist[-1]["language"] == "python"
    assert hist[-1]["detail"]["data_cutoff"] == "2025-01-01"


def test_the_049_fixture_really_holds_the_old_rules(builds):
    fresh, old = builds
    for t in ("drug_exposure", "measurement", "observation_period", "drug_era", "condition_occurrence"):
        assert _table(old, t) != _table(fresh, t), t


def test_unstamped_and_stale_databases_warn_once_per_connection(builds, tmp_path):
    _, old = builds
    c = duckdb.connect(str(old), read_only=True)
    _WARNED.discard(id(c))
    with pytest.warns(DatabaseBuildNote, match="no omop-duck-db build stamp"):  # informational (C510 review)
        assert warn_if_stale(c)["status"] == "unstamped"
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        warn_if_stale(c)  # once per connection
    c.close()
    stale = tmp_path / "stale.duckdb"
    shutil.copy(old, stale)
    with duckdb.connect(str(stale)) as c:
        from omop_etl.db_build import record_build

        record_build(c, "build", rules={**STORED_RULES, "drug_era_by_ingredient": "0.49.0"})
        _WARNED.discard(id(c))
        with pytest.warns(DatabaseBuildWarning, match="drug eras per RxNorm ingredient") as rec:
            assert warn_if_stale(c)["stale_rules"] == ["drug_era_by_ingredient"]
        assert not any(issubclass(w.category, DatabaseBuildNote) for w in rec)  # stale is a real warning, not a note


def test_define_study_cohort_names_an_unknown_build(builds):
    from omop_etl import define_study_cohort

    _, old = builds
    with duckdb.connect(str(old), read_only=True) as c:
        _WARNED.discard(id(c))
        with pytest.warns(DatabaseBuildWarning):
            define_study_cohort(c, materialise=False, target_outcome="none", min_los_days=0, washin_days=None,
                                followup_days=None, require_verified_followup=False)


def test_migration_refuses_an_unstamped_database_unless_told_who_built_it(builds, tmp_path):
    _, old = builds
    db = tmp_path / "x.duckdb"
    shutil.copy(old, db)
    with pytest.raises(ValueError, match="assume_builder"):
        migrate_database(db)


def test_dry_run_reports_and_changes_nothing(builds, tmp_path):
    _, old = builds
    db = tmp_path / "x.duckdb"
    shutil.copy(old, db)
    before = {t: _table(db, t) for t in COMPARED}
    rep = migrate_database(db, assume_builder="omop-duck-db")
    assert rep["dry_run"] and rep["steps"]["orphan_rows_dropped"]["by_table"] == {"condition_occurrence": 1, "observation_period": 1}
    assert rep["steps"]["dispensing_end_date"]["rows_changed"] == 3
    assert rep["steps"]["lab_unit_and_result_concepts"]["unit_rows_mapped"] > 0
    assert {t: _table(db, t) for t in COMPARED} == before
    with duckdb.connect(str(db), read_only=True) as c:
        assert check_database_build(c)["status"] == "unstamped"


def test_a_migrated_049_build_equals_a_fresh_050_build(builds, tmp_path):
    fresh, old = builds
    db = tmp_path / "x.duckdb"
    shutil.copy(old, db)
    rep = migrate_database(db, dry_run=False, assume_builder="omop-duck-db", data_cutoff="2025-01-01")
    assert set(rep["steps"]) == set(STORED_RULES)
    for t in COMPARED:
        assert _table(db, t) == _table(fresh, t), t
    with duckdb.connect(str(db), read_only=True) as c:
        res = check_database_build(c)
        assert res["status"] == "current" and read_build_history(c)[-1]["event"] == "migrate"
    assert migrate_database(db, dry_run=False)["steps"] == {}  # nothing left to do


def test_another_builders_stamp_is_refused(builds, tmp_path):
    from omop_etl.db_build import record_build

    _, old = builds
    db = tmp_path / "x.duckdb"
    shutil.copy(old, db)
    with duckdb.connect(str(db)) as c:
        record_build(c, "build", builder="site-builder", rules={})
    with pytest.raises(ValueError, match="site-builder"):
        migrate_database(db)


def test_r_and_python_stamp_the_same_stored_rules():
    import re

    text = (Path(__file__).resolve().parents[1] / "R" / "db_build.R").read_text(encoding="utf-8")
    block = text[text.index(".stored_rules <- list("):]
    block = block[:block.index(")\n")]
    r_rules = dict(re.findall(r'(\w+) = "([0-9.]+)"', block))
    assert r_rules == STORED_RULES


def test_an_unstamped_site_database_is_an_expected_finding_in_a_study_run():
    """C510 review (2026-12-14): a site database from a private builder has no stamp. The run record lists that as check
    database_build, severity info, cause intentional, expected, so data_checks.n_unexpected stays 0; a stale build does not."""
    import warnings

    from omop_etl.data_gaps import assess, classify_findings
    from omop_etl.study_run import _caught_findings, _is_build_note

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        warnings.warn("this database has no omop-duck-db build stamp (another builder)", DatabaseBuildNote)
        warnings.warn("this database has no omop-duck-db build stamp (another builder)", DatabaseBuildNote)
        warnings.warn("this database was built by omop-duck-db 0.49.0 under older stored rules", DatabaseBuildWarning)
    found = classify_findings(_caught_findings(caught, "Site A", {}))
    note, stale = found
    assert len(found) == 2                                                            # once per site
    assert (note["check"], note["severity"], note["cause"], note["expected"]) == ("database_build", "info", "intentional", True)
    assert (stale["check"], stale["cause"], stale["expected"]) == ("warning", "unexplained", False)
    assert sum(1 for f in found if not f["expected"]) == 1
    assess(found)                                                                     # an info finding never fails a run
    # features saved by 0.51.0 recorded the note as a plain warning: --reuse-features reads it as the note
    assert _is_build_note({"check": "warning", "message": "this database has no omop-duck-db build stamp (another builder)"})
    assert not _is_build_note({"check": "warning", "message": "something else"})
