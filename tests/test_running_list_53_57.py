"""Reviewer running-list items 53-57 (2026-12-14): a CONCEPT_CPT4.csv row given twice loads once (53), live-testing pooling
stops when no site recorded a version (54), the build stamp records the package's own commit and never another
repository's (55), the stale-build warning is counted per database file, not per connection object (56), and the
unstamped-database warning names the release that added stamps (57). Register ET-34, FD-05, ET-35."""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
import warnings
from pathlib import Path

import duckdb
import pytest
from omop_etl import build_schema
from omop_etl.db_build import _WARNED, _WARNED_CONNECTIONS, DatabaseBuildWarning, _build_commit, record_build, warn_if_stale

ROOT = Path(__file__).resolve().parents[1]
HEAD = ("concept_id\tconcept_name\tdomain_id\tvocabulary_id\tconcept_class_id\tstandard_concept\tconcept_code\t"
        "valid_start_date\tvalid_end_date\tinvalid_reason\n")


# --- item 53 ------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("keys", [False, True])
def test_a_cpt4_row_given_twice_loads_once(tmp_path, keys):
    """A repeated CONCEPT_CPT4.csv row loaded the concept twice without keys (doubling every join on it) and failed the
    whole file with keys. One row per concept_id is kept: a named one before an unnamed one."""
    from omop_etl.vocabulary import load_vocabulary

    db = tmp_path / "v.duckdb"
    with duckdb.connect(str(db)) as c:
        build_schema(c, keys=keys)
    vocab = tmp_path / "vocab"
    vocab.mkdir()
    (vocab / "CONCEPT.csv").write_text(HEAD + "2414397\t\tProcedure\tCPT4\tCPT4\tS\t99223\t19700101\t20991231\t\n",
                                       encoding="utf-8")
    (vocab / "CONCEPT_CPT4.csv").write_text(
        HEAD
        + "2414398\t\tProcedure\tCPT4\tCPT4\tS\t99232\t19700101\t20991231\t\n"
        + "2414398\t\tProcedure\tCPT4\tCPT4\tS\t99232\t19700101\t20991231\t\n"            # the same row again
        + "2414399\t\tProcedure\tCPT4\tCPT4\tS\t99233\t19700101\t20991231\t\n"
        + "2414399\tSubsequent hospital care\tProcedure\tCPT4\tCPT4\tS\t99233\t19700101\t20991231\t\n"  # named copy wins
        + "2414397\t\tProcedure\tCPT4\tCPT4\tS\t99223\t19700101\t20991231\t\n",           # also in CONCEPT.csv
        encoding="utf-8")
    assert load_vocabulary(str(vocab), str(db), tables=["concept"]) is True
    with duckdb.connect(str(db), read_only=True) as c:
        got = c.execute("SELECT concept_id, concept_name FROM concept WHERE vocabulary_id = 'CPT4' ORDER BY 1").fetchall()
    assert got == [(2414397, "CPT4 99223"), (2414398, "CPT4 99232"), (2414399, "Subsequent hospital care")]


# --- item 54 ------------------------------------------------------------------------------------------------------------

def _views():
    sys.path.insert(0, str(ROOT / "scripts" / "validation"))
    spec = importlib.util.spec_from_file_location("_site_views", ROOT / "scripts" / "validation" / "_site_views.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _result(site, fp, **p):
    return {"kind": "site_dqd", "version": 2,
            "provenance": {"run_label": "T1", "site": site, "package_version": "0.51.0", "git_commit": "abc",
                           "duckdb_version": "1.5.6", "vocabulary_version": "v5", "params_sha256": "sha256:1",
                           "database_fingerprint": fp, **p}}


@pytest.mark.parametrize("key", ["vocabulary_version", "git_commit", "package_version", "duckdb_version"])
def test_live_pooling_stops_when_no_site_recorded_a_version(key):
    views = _views()
    for empty in (None, "Unknown"):
        both = [_result("Site A", "sha256:a", **{key: empty}), _result("Site B", "sha256:b", **{key: empty})]
        with pytest.raises(SystemExit, match=f"{key} was not recorded by any site"):
            views.check_poolable(both, "site_dqd")
        assert any(key in p and "not recorded" in p for p in views.check_poolable(both, "site_dqd", allow_mixed=True))
    one = [_result("Site A", "sha256:a", **{key: None}), _result("Site B", "sha256:b")]
    with pytest.raises(SystemExit, match=f"{key} differs across sites"):
        views.check_poolable(one, "site_dqd")
    assert views.check_poolable([_result("Site A", "sha256:a"), _result("Site B", "sha256:b")], "site_dqd") == []


def test_the_package_pooling_check_also_stops_on_versions_no_site_recorded():
    """The package check settled this on 2026-12-12 (FD-02); the live-testing check now matches it."""
    from omop_etl.run_manifest import PoolingCompatibilityError, check_pooling_compatibility

    man = {"provenance": {"package_version": "0.51.0", "duckdb_version": "1.5.6", "vocabulary_version": None,
                          "cdm_version": "5.4"}, "options": {"a": 1}}
    with pytest.raises(PoolingCompatibilityError, match="vocabulary_version was not recorded by any site"):
        check_pooling_compatibility({"Site A": man, "Site B": man})


# --- item 55 ------------------------------------------------------------------------------------------------------------

def test_the_build_stamp_records_the_packages_own_commit_or_none(tmp_path, monkeypatch):
    with duckdb.connect(str(tmp_path / "s.duckdb")) as c:
        row = record_build(c, "build")
    expected = None
    if (ROOT / ".git").exists() and shutil.which("git"):
        expected = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
    if expected:
        assert row["git_commit"] == expected
    # outside its checkout, with no pip record, nothing is guessed (never the working directory's repository)
    import importlib.metadata as md

    import omop_etl.integrity as integrity

    def missing(name):
        raise md.PackageNotFoundError(name)

    monkeypatch.setattr(integrity, "_source_commit", lambda: None)
    monkeypatch.setattr(md, "distribution", missing)
    monkeypatch.chdir(ROOT)  # inside a git checkout, which must not be read
    assert _build_commit() is None


def test_a_pip_install_from_git_stamps_the_recorded_commit(monkeypatch):
    import importlib.metadata as md

    import omop_etl.integrity as integrity

    sha = "0123456789abcdef0123456789abcdef01234567"

    class Dist:
        def read_text(self, name):
            return json.dumps({"url": "https://example.invalid/x.git", "vcs_info": {"vcs": "git", "commit_id": sha}})

    monkeypatch.setattr(integrity, "_source_commit", lambda: None)
    monkeypatch.setattr(md, "distribution", lambda name: Dist())
    assert _build_commit() == sha

    class Bad(Dist):
        def read_text(self, name):
            return json.dumps({"vcs_info": {"commit_id": "main"}})

    monkeypatch.setattr(md, "distribution", lambda name: Bad())
    assert _build_commit() is None


# --- items 56 and 57 ----------------------------------------------------------------------------------------------------

def test_the_warning_is_once_per_database_file_and_names_051(tmp_path):
    db = tmp_path / "u.duckdb"
    with duckdb.connect(str(db)) as c:
        c.execute("CREATE TABLE person (person_id BIGINT)")
    _WARNED.clear()
    a = duckdb.connect(str(db), read_only=True)
    with pytest.warns(DatabaseBuildWarning, match=r"package build before 0\.51\.0"):
        warn_if_stale(a)
    a.close()
    b = duckdb.connect(str(db), read_only=True)  # a new connection to the same file: already named
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        warn_if_stale(b)
    b.close()
    other = tmp_path / "v.duckdb"
    shutil.copy(db, other)  # another database file is named on its own
    with duckdb.connect(str(other), read_only=True) as c, pytest.warns(DatabaseBuildWarning):
        warn_if_stale(c)


def test_in_memory_databases_are_each_named(tmp_path):
    _WARNED.clear()
    _WARNED_CONNECTIONS.clear()
    for _ in range(2):
        c = duckdb.connect()
        c.execute("CREATE TABLE person (person_id BIGINT)")
        with pytest.warns(DatabaseBuildWarning, match="no omop-duck-db build stamp"):
            warn_if_stale(c)
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            warn_if_stale(c)
        c.close()
