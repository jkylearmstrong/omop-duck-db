"""0.49.0: run provenance stamped into every output, and a version / options check before site outputs are pooled.

All data here are synthetic; site labels are anonymous letters."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import duckdb
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "python"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from omop_etl.data_gaps import DataGapError  # noqa: E402
from omop_etl.dqd_catalog import dqd_provenance  # noqa: E402
from omop_etl.run_manifest import (  # noqa: E402
    POOLING_CHECKS, PoolingCompatibilityError, RunManifest, check_pooling_compatibility, database_fingerprint, run_provenance)


def _cdm(vocab="v5.0 01-JAN-26", rows=3):
    con = duckdb.connect()
    con.execute("CREATE TABLE person (person_id BIGINT, gender_concept_id INTEGER)")
    con.execute(f"INSERT INTO person SELECT range, 8507 FROM range({rows})")
    con.execute("CREATE TABLE vocabulary (vocabulary_id VARCHAR, vocabulary_name VARCHAR, vocabulary_version VARCHAR)")
    con.execute("INSERT INTO vocabulary VALUES ('None', 'OMOP Standardized Vocabularies', ?), ('LOINC', 'LOINC', '2.80')", [vocab])
    con.execute("CREATE TABLE cdm_source (cdm_source_name VARCHAR, vocabulary_version VARCHAR, cdm_version VARCHAR)")
    con.execute("INSERT INTO cdm_source VALUES ('synthetic', 'from cdm_source', 'v5.4')")
    return con


def test_run_provenance_stamps_versions_vocabulary_and_the_dqd_fingerprint():
    con = _cdm()
    p = run_provenance(con)
    assert set(p) == {"package", "package_version", "language", "language_version", "duckdb_version", "vocabulary_version",
                      "cdm_version", "database_fingerprint", "database_tables"}
    assert p["cdm_version"] == "v5.4"
    assert p["package"] == "omop-duck-db" and p["language"] == "python" and p["duckdb_version"] == duckdb.__version__
    assert p["vocabulary_version"] == "v5.0 01-JAN-26"            # the Athena release row wins over cdm_source
    assert p["database_fingerprint"] == dqd_provenance(con)["database_fingerprint"] == database_fingerprint(con)["database_fingerprint"]
    assert p["database_tables"] == 3
    # no path, file name or count in the stamp
    assert not any(isinstance(v, int) and v > 3 for v in p.values())
    con.execute("INSERT INTO person VALUES (99, 8532)")
    assert run_provenance(con)["database_fingerprint"] != p["database_fingerprint"]
    con.execute("DELETE FROM vocabulary WHERE vocabulary_id = 'None'")
    assert run_provenance(con)["vocabulary_version"] == "from cdm_source"
    # without a connection the versions are still stamped
    bare = run_provenance()
    assert bare["package_version"] and bare["database_fingerprint"] is None


def test_run_manifest_carries_provenance_and_options(tmp_path):
    con = _cdm()
    m = RunManifest("unit", con=con)
    m.set_options({"window": ["2017-01-01", "2022-09-30"], "preset": "package"})
    d = m.to_dict()
    assert d["manifest_version"] == 2
    assert d["provenance"]["database_fingerprint"].startswith("sha256:")
    assert d["options"] == {"preset": "package", "window": ["2017-01-01", "2022-09-30"]}
    assert RunManifest("no-con").to_dict()["provenance"]["database_fingerprint"] is None


def _man(pkg="0.49.0", duck="2.0.1", vocab="v5.0 01-JAN-26", options=None):
    return {"provenance": {"package_version": pkg, "duckdb_version": duck, "vocabulary_version": vocab, "cdm_version": "5.4"}, "options": options}


OPT = {"preset": "package"}


def test_pooling_check_passes_alike_sites_and_names_every_difference():
    rep = check_pooling_compatibility({"Site A": _man(options=OPT), "Site B": _man(duck="2.0.3", options=OPT)})   # patch level only
    assert rep["differences"] == [] and rep["sites"] == ["Site A", "Site B"]
    with pytest.raises(PoolingCompatibilityError) as e:
        check_pooling_compatibility({"Site A": _man(options=OPT), "Site B": _man(pkg="0.48.0", duck="1.5.6", options=OPT), "Site C": _man(vocab=None, options=OPT)})
    msg = str(e.value)
    assert "package_version" in msg and "0.48.0: Site B" in msg
    assert "duckdb_version" in msg and "1.5: Site B" in msg
    assert "vocabulary_version" in msg and "unknown: Site C" in msg
    assert {d["check"] for d in e.value.report["differences"]} == {"package_version", "duckdb_version", "vocabulary_version"}
    rep = check_pooling_compatibility({"Site A": _man(options=OPT), "Site B": _man(pkg="0.48.0", options=OPT)}, allow=["package_version"])
    assert rep["allowed"] == ["package_version"]
    assert check_pooling_compatibility({"Site A": _man(options=OPT), "Site B": _man(vocab="x", options=OPT)}, allow=["all"])["allowed"] == ["vocabulary_version"]
    with pytest.raises(ValueError, match="unknown"):
        check_pooling_compatibility({"Site A": _man(options=OPT)}, allow=["typo"])
    assert set(POOLING_CHECKS) == {"package_version", "duckdb_version", "vocabulary_version", "cdm_version", "options"}


def test_pooling_check_compares_options_key_by_key_and_reads_version_1_manifests(tmp_path):
    a = _man(options={"window": ["2017-01-01", "2022-09-30"], "preset": "package"})
    b = _man(options={"window": ["2018-01-01", "2022-09-30"], "preset": "package"})
    with pytest.raises(PoolingCompatibilityError, match=r"options \(keys: window\)"):
        check_pooling_compatibility({"Site A": a, "Site B": b})
    with pytest.raises(PoolingCompatibilityError, match="options not recorded"):
        check_pooling_compatibility({"Site A": a, "Site B": _man()})
    # a version 1 manifest (before provenance) is read from its packages / vocabulary keys, from a file path too
    v1 = {"packages": {"omop-duck-db": "0.49.0", "duckdb": "2.0.1"}, "vocabulary": {"vocabulary_version": "v5.0 01-JAN-26"}}
    (tmp_path / "m.json").write_text(json.dumps(v1))
    assert check_pooling_compatibility({"Site A": _man(), "Site B": tmp_path / "m.json"}, checks=["package_version", "duckdb_version",
                                                                                                   "vocabulary_version"])["differences"] == []


def _package(tmp_path, label, con, **kw):
    from omop_etl import consort_from_counts
    from omop_etl.site_export import export_site_summary

    att = consort_from_counts(600, [("Washout", 60), ("Age < 18", 30)])
    return export_site_summary(tmp_path / label, label, attrition=att, con=con, **kw)


def test_site_packages_are_stamped_and_refused_when_versions_or_options_differ(tmp_path):
    from omop_etl.site_export import pool_site_packages

    opts = {"window": ["2017-01-01", "2022-09-30"]}
    _package(tmp_path, "site_a", _cdm(), options=opts)
    _package(tmp_path, "site_b", _cdm(rows=5), options=opts)
    _package(tmp_path, "site_c", _cdm(vocab="v5.0 01-JUL-26"), options=opts)
    man = json.loads((tmp_path / "site_a" / "manifest.json").read_text())
    assert man["provenance"]["database_fingerprint"].startswith("sha256:") and man["options"] == opts
    ok = pool_site_packages({"a": tmp_path / "site_a", "b": tmp_path / "site_b"})
    assert ok["compatibility"]["differences"] == [] and ok["attrition"] is not None
    with pytest.raises(PoolingCompatibilityError, match="vocabulary_version"):
        pool_site_packages({"a": tmp_path / "site_a", "c": tmp_path / "site_c"})
    r = pool_site_packages({"a": tmp_path / "site_a", "c": tmp_path / "site_c"}, allow_mismatch=["vocabulary_version"])
    assert r["compatibility"]["allowed"] == ["vocabulary_version"]


def test_run_study_stamps_every_output_and_refuses_a_changed_database_on_reuse(tmp_path, monkeypatch):
    from test_data_gaps import _gapped_study

    from omop_etl.run_manifest import verify_manifest
    from omop_etl.study_run import run_study

    db, sites = _gapped_study(tmp_path, monkeypatch)
    kw = dict(sites=sites, n_bootstraps=3, loso=False, figures=False, profile=None, document=False)
    r = run_study(db, tmp_path / "o", **kw)
    rec = json.loads((tmp_path / "o" / "Study_run.json").read_text())
    prov = rec["provenance"]
    assert prov["n_databases"] == 3 and prov["database_fingerprint"].startswith("sha256:")
    assert prov["features_package_versions"] == [prov["package_version"]]
    assert rec["pooling_compatibility"]["differences"] == []
    # no site letter next to any per-site value in the shareable record; the per-site stamps stay private
    assert "Site" not in json.dumps(prov)
    private = json.loads((r["private_dir"] / "Study_run_private.json").read_text())
    assert set(private["provenance_by_site"]) == set(sites)
    # every shareable file is hashed under the stamp
    out_man = json.loads((tmp_path / "o" / "Study_manifest.json").read_text())
    assert "Study_run.json" in out_man["outputs"] and "Study_Manuscript_Tables.xlsx" in out_man["outputs"]
    assert out_man["provenance"] == prov
    verify_manifest(tmp_path / "o" / "Study_manifest.json", base_dir=tmp_path / "o")
    # reuse after a site database changed: its saved features are stale
    con = duckdb.connect(str(db / f"omop_{sites[1]}.duckdb"))
    con.execute("CREATE TABLE note (note_id BIGINT)")
    con.close()
    with pytest.raises(DataGapError, match=r"\[Site B\] pooling_compatibility: the site database changed"):
        run_study(db, tmp_path / "o", reuse_features=True, private_dir=r["private_dir"], **kw)
    # unchanged databases reuse fine
    con = duckdb.connect(str(db / f"omop_{sites[1]}.duckdb"))
    con.execute("DROP TABLE note")
    con.close()
    assert run_study(db, tmp_path / "o", reuse_features=True, private_dir=r["private_dir"], **kw)["data"] is not None


def _site_with_vocabulary_views(path, vocab_path, release="v5.0 01-JAN-26"):
    """A site database whose vocabulary tables are views over a separate central vocabulary file."""
    if not vocab_path.exists():
        v = duckdb.connect(str(vocab_path))
        v.execute("CREATE TABLE vocabulary (vocabulary_id VARCHAR, vocabulary_version VARCHAR)")
        v.execute("INSERT INTO vocabulary VALUES ('None', ?)", [release])
        v.execute("CREATE TABLE concept_ancestor (ancestor_concept_id BIGINT, descendant_concept_id BIGINT)")
        v.close()
    con = duckdb.connect(str(path))
    con.execute(f"ATTACH '{vocab_path.as_posix()}' AS central_vocab (READ_ONLY)")
    con.execute("CREATE OR REPLACE VIEW vocabulary AS SELECT * FROM central_vocab.vocabulary")
    con.execute("CREATE OR REPLACE VIEW concept_ancestor AS SELECT * FROM central_vocab.concept_ancestor")
    return con


def test_a_database_with_central_vocabulary_views_is_fingerprinted_alone_and_attached(tmp_path):
    site, vocab = tmp_path / "site.duckdb", tmp_path / "central_vocabulary.duckdb"
    con = _site_with_vocabulary_views(site, vocab)
    con.execute("CREATE TABLE person (person_id BIGINT)")
    con.execute("CREATE TABLE cdm_source (vocabulary_version VARCHAR)")
    con.execute("INSERT INTO cdm_source VALUES ('free text')")
    attached = run_provenance(con)
    assert attached["vocabulary_version"] == "v5.0 01-JAN-26"
    # a temporary view over a table of the site changes nothing: the stored table is counted
    con.execute("INSERT INTO person VALUES (1), (2)")
    two = database_fingerprint(con)
    con.execute("CREATE TEMP VIEW person AS SELECT 1 AS person_id")
    assert database_fingerprint(con) == two != {k: attached[k] for k in two}
    con.close()
    con = duckdb.connect(str(site), read_only=True)       # the file alone: the views cannot be read
    alone = run_provenance(con)
    assert {k: alone[k] for k in two} == two and alone["database_tables"] == 4
    assert alone["vocabulary_version"] == "free text"
    con.execute(f"ATTACH '{vocab.as_posix()}' AS central_vocab (READ_ONLY)")
    assert run_provenance(con)["vocabulary_version"] == "v5.0 01-JAN-26"
    con.close()
    # a site file with no vocabulary table at all takes the release from the attached file too
    con = duckdb.connect()
    con.execute(f"ATTACH '{vocab.as_posix()}' AS central_vocab (READ_ONLY)")
    assert run_provenance(con)["vocabulary_version"] == "v5.0 01-JAN-26"


def test_a_database_that_cannot_be_fingerprinted_is_reported():
    class NotDuckDB:
        def execute(self, *a):
            raise RuntimeError("C:/private/site_name.duckdb")

    with pytest.warns(UserWarning, match="could not be fingerprinted") as w:
        assert run_provenance(NotDuckDB())["database_fingerprint"] is None
    assert "site_name" not in str(w[0].message)


def test_run_study_fingerprints_sites_with_vocabulary_views_and_catches_a_change(tmp_path, monkeypatch):
    from test_data_gaps import _gapped_study

    from omop_etl.study_run import run_study

    db, sites = _gapped_study(tmp_path, monkeypatch)
    for s in sites:
        _site_with_vocabulary_views(db / f"omop_{s}.duckdb", db / "central_vocabulary.duckdb").close()
    kw = dict(sites=sites, n_bootstraps=3, loso=False, figures=False, profile=None, document=False)
    r = run_study(db, tmp_path / "o", **kw)
    prov = json.loads((tmp_path / "o" / "Study_run.json").read_text())["provenance"]
    assert prov["n_fingerprinted"] == prov["n_databases"] == 3
    assert prov["vocabulary_versions"] == ["v5.0 01-JAN-26"]
    reuse = dict(reuse_features=True, private_dir=r["private_dir"], **kw)
    run_study(db, tmp_path / "o", **reuse)
    con = duckdb.connect(str(db / f"omop_{sites[1]}.duckdb"))
    con.execute("CREATE TABLE note (note_id BIGINT)")
    con.close()
    with pytest.raises(DataGapError, match=r"\[Site B\] pooling_compatibility: the site database changed"):
        run_study(db, tmp_path / "o", **reuse)
    # features saved by a release that left the fingerprint empty: unknown, so a warning and not a change
    for s in sites:
        m = r["private_dir"] / f"features_{s}.meta.json"
        meta = json.loads(m.read_text())
        meta["provenance"]["database_fingerprint"] = None
        m.write_text(json.dumps(meta))
    run_study(db, tmp_path / "o", **reuse)
    found = json.loads((tmp_path / "o" / "Study_run.json").read_text())["data_checks"]["findings"]
    assert [f["severity"] for f in found if "no database fingerprint" in f["message"]] == ["warning"] * 3


def test_run_study_refuses_to_pool_sites_on_different_vocabulary_releases(tmp_path, monkeypatch):
    from test_data_gaps import _gapped_study

    from omop_etl.study_run import run_study

    db, sites = _gapped_study(tmp_path, monkeypatch)
    for i, s in enumerate(sites):
        con = duckdb.connect(str(db / f"omop_{s}.duckdb"))
        con.execute("CREATE TABLE vocabulary (vocabulary_id VARCHAR, vocabulary_version VARCHAR)")
        con.execute("INSERT INTO vocabulary VALUES ('None', ?)", ["v5.0 01-JUL-26" if i == 2 else "v5.0 01-JAN-26"])
        con.close()
    kw = dict(sites=sites, n_bootstraps=3, loso=False, figures=False, profile=None, document=False)
    with pytest.raises(DataGapError, match=r"pooling_compatibility: .*vocabulary_version differs across sites"):
        run_study(db, tmp_path / "o", **kw)
    run_study(db, tmp_path / "o2", allow_data_gaps=["pooling_compatibility"], **kw)
    rec = json.loads((tmp_path / "o2" / "Study_run.json").read_text())
    assert rec["pooling_compatibility"]["differences"] == ["vocabulary_version"]
    assert rec["provenance"]["vocabulary_versions"] == ["v5.0 01-JAN-26", "v5.0 01-JUL-26"]
    for s in sites:   # no site says which release or CDM version it used
        with duckdb.connect(str(db / f"omop_{s}.duckdb")) as con:
            con.execute("DROP TABLE vocabulary; DROP TABLE cdm_source")
    with pytest.raises(DataGapError, match="vocabulary_version was not recorded by any site"):
        run_study(db, tmp_path / "o3", **kw)


def test_cdm_version_is_stamped_and_compared_by_major_minor():
    con = _cdm()
    con.execute("ALTER TABLE cdm_source DROP COLUMN cdm_version")
    assert run_provenance(con)["cdm_version"] is None
    base = {"package_version": "0.49.0", "duckdb_version": "2.0.1", "vocabulary_version": "v5.0 01-JAN-26"}
    same = check_pooling_compatibility({"Site A": {"provenance": {**base, "cdm_version": "v5.4"}},
                                        "Site B": {"provenance": {**base, "cdm_version": "5.4.0"}}}, checks=["cdm_version"])
    assert same["differences"] == [] and same["values"]["cdm_version"] == {"5.4": ["Site A", "Site B"]}
    with pytest.raises(PoolingCompatibilityError, match="cdm_version"):
        check_pooling_compatibility({"Site A": {"provenance": {**base, "cdm_version": "v5.4"}},
                                     "Site B": {"provenance": {**base, "cdm_version": "v5.3.1"}}})
    with pytest.raises(PoolingCompatibilityError, match="cdm_version"):   # known at one site, unknown at the other
        check_pooling_compatibility({"Site A": {"provenance": {**base, "cdm_version": "v5.4"}}, "Site B": {"provenance": base}})


def test_top_level_and_extra_keys_are_read_and_unrecorded_checks_are_listed():
    """Hand-made or federated manifests may carry the versions at top level or under ``extra``; none may pass silently."""
    a = {"package_version": "0.49.0", "extra": {"vocabulary_version": "v5.0 01-JAN-26", "cdm_version": "5.4"}}
    b = {"package_version": "0.49.0", "vocabulary_version": "v5.0 01-JAN-26", "cdm_version": "v5.4"}
    with pytest.raises(PoolingCompatibilityError, match="duckdb_version was not recorded by any site -> unknown: Site A, Site B"):
        check_pooling_compatibility({"Site A": a, "Site B": b})
    with pytest.raises(PoolingCompatibilityError, match="options was not recorded by any site"):   # options like versions
        check_pooling_compatibility({"Site A": a, "Site B": b}, allow=["duckdb_version"])
    assert check_pooling_compatibility({"Site A": a})["differences"] == []   # one site: nothing is pooled
    rep = check_pooling_compatibility({"Site A": a, "Site B": b}, allow=["duckdb_version", "options"])
    assert rep["allowed"] == ["duckdb_version", "options"] and rep["values"]["vocabulary_version"] == {"v5.0 01-JAN-26": ["Site A", "Site B"]}
    assert rep["unrecorded"] == ["duckdb_version", "options"]
    with pytest.raises(PoolingCompatibilityError, match="vocabulary_version"):
        check_pooling_compatibility({"Site A": a, "Site B": {**b, "vocabulary_version": "v5.0 30-AUG-25"}})


def test_federated_meta_analysis_checks_manifests_before_pooling():
    from omop_etl.federation import federated_meta_analysis

    base = {"provenance": {"package_version": "0.49.0", "duckdb_version": "2.0.1", "vocabulary_version": "v5.0 01-JAN-26",
                           "cdm_version": "5.4"}, "options": {"preset": "package"}}
    kw = dict(estimates=[0.2, 0.3], std_errors=[0.1, 0.1], sites=["Site A", "Site B"])
    assert "compatibility" not in federated_meta_analysis(**kw).data
    res = federated_meta_analysis(**kw, manifests={"Site A": base, "Site B": base})
    assert res.data["compatibility"]["differences"] == []
    other = {**base, "provenance": {**base["provenance"], "vocabulary_version": "v5.0 30-AUG-25"}}
    with pytest.raises(PoolingCompatibilityError, match="vocabulary_version"):
        federated_meta_analysis(**kw, manifests={"Site A": base, "Site B": other})
    res = federated_meta_analysis(**kw, manifests={"Site A": base, "Site B": other}, allow_mismatch=["vocabulary_version"])
    assert res.data["compatibility"]["allowed"] == ["vocabulary_version"]
