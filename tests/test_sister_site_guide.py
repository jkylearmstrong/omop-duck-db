"""Runs the single-site and hub code of vignettes/sister_site_guide.Rmd as written, on two small synthetic sites."""
import json
import re
from pathlib import Path

import duckdb
import pytest
from test_issue69_e2e_sister_sites import _build_central_vocab, _write_pcornet_sister_site

from omop_etl.run_manifest import PoolingCompatibilityError

GUIDE = Path(__file__).resolve().parents[1] / "vignettes" / "sister_site_guide.Rmd"


def _blocks(section):
    body = GUIDE.read_text(encoding="utf-8").split(f"\n## {section}. ", 1)[1].split("\n## ", 1)[0]
    return re.findall(r"```python\n(.*?)```", body, re.S)


def _run_site(folder, index, label, monkeypatch, release="v5.0 29-AUG-26"):
    (folder / "db").mkdir(parents=True)
    _build_central_vocab(folder / "db" / "central_vocabulary.duckdb")
    with duckdb.connect(str(folder / "db" / "central_vocabulary.duckdb")) as con:
        con.execute("DELETE FROM vocabulary WHERE vocabulary_id = 'None'")
        if release:
            con.execute("INSERT INTO vocabulary VALUES ('None', 'OMOP Standardized Vocabularies', '', ?, 0)", [release])
    _write_pcornet_sister_site(folder / "raw" / "site1", index, n_patients=120)
    monkeypatch.chdir(folder)
    scope = {}
    for code in [_blocks("2b")[-1], *_blocks("3"), *_blocks("4")]:
        exec(compile(code.replace('"Site A"', f'"{label}"'), str(GUIDE), "exec"), scope)
    return scope


def test_section_2b_schema_and_vocab_load_snippet_runs(tmp_path, monkeypatch):
    """The first Python block of section 2b creates central_vocabulary.duckdb and loads a vocabulary folder."""
    (tmp_path / "db").mkdir()
    (tmp_path / "vocab").mkdir()
    head = ("concept_id\tconcept_name\tdomain_id\tvocabulary_id\tconcept_class_id\tstandard_concept\tconcept_code\t"
            "valid_start_date\tvalid_end_date\tinvalid_reason\n")
    (tmp_path / "vocab" / "CONCEPT.csv").write_text(
        head + "2414397\t\tProcedure\tCPT4\tCPT4\tS\t99223\t19700101\t20991231\t\n", encoding="utf-8"
    )
    monkeypatch.chdir(tmp_path)
    exec(compile(_blocks("2b")[0], str(GUIDE), "exec"), {})
    with duckdb.connect(str(tmp_path / "db" / "central_vocabulary.duckdb"), read_only=True) as con:
        assert con.execute("SELECT concept_name FROM concept WHERE concept_id = 2414397").fetchone() == ("CPT4 99223",)


def test_the_guide_runs_from_raw_files_to_a_pooled_estimate(tmp_path, monkeypatch):
    inbox = tmp_path / "hub" / "inbox"
    inbox.mkdir(parents=True)
    sites = {}
    for i, label in enumerate(("Site A", "Site B"), start=1):
        sites[label] = _run_site(tmp_path / f"s{i}", i, label, monkeypatch)
        text = (tmp_path / f"s{i}" / "out" / "bundle.json").read_text(encoding="utf-8")
        assert tmp_path.name not in text
        (inbox / f"bundle_{i}.json").write_text(text, encoding="utf-8")

    monkeypatch.chdir(inbox.parent)
    hub = {}
    (code,) = _blocks("5")
    exec(compile(code, str(GUIDE), "exec"), hub)
    est = [s["estimate"] for s in sites.values()]
    assert min(est) <= hub["result"].data["pooled_estimate"] <= max(est)
    assert hub["result"].data["compatibility"]["unrecorded"] == []

    other = json.loads((inbox / "bundle_2.json").read_text(encoding="utf-8"))
    other["manifest"]["provenance"]["vocabulary_version"] = "v5.0 01-JAN-20"
    (inbox / "bundle_2.json").write_text(json.dumps(other), encoding="utf-8")
    with pytest.raises(PoolingCompatibilityError, match="vocabulary_version"):
        exec(compile(code, str(GUIDE), "exec"), {})


def test_the_guide_stops_a_site_without_a_vocabulary_release(tmp_path, monkeypatch):
    with pytest.raises(SystemExit, match="vocabulary_version"):
        _run_site(tmp_path / "s", 1, "Site A", monkeypatch, release=None)
    assert not (tmp_path / "s" / "out").exists()


def test_the_terms_example_of_the_guide_is_accepted(tmp_path):
    from omop_etl.preflight import _read_terms, write_preflight_templates

    text = GUIDE.read_text(encoding="utf-8").split("<!-- terms example -->", 1)[1]
    example = json.loads(re.search(r"```json\n(.*?)```", text, re.S)[1])
    write_preflight_templates(tmp_path)
    terms = json.loads((tmp_path / "terms.json").read_text(encoding="utf-8"))
    assert set(example) <= set(terms)
    (tmp_path / "terms.json").write_text(json.dumps({**terms, **example}), encoding="utf-8")
    assert _read_terms(tmp_path / "terms.json")["sites"] == example["sites"]


def test_the_study_run_reads_the_central_vocabulary_of_a_database_that_has_none(tmp_path):
    """Section 3 leaves the site's vocabulary tables empty; a table the site fills itself is not replaced."""
    from omop_etl import build_schema
    from omop_etl.study_run import _attach_vocabulary, _read_central_vocabulary

    _build_central_vocab(tmp_path / "central_vocabulary.duckdb")
    with duckdb.connect(str(tmp_path / "central_vocabulary.duckdb")) as con:
        con.execute("DROP TABLE drug_strength CASCADE")  # neither file has rows of it: left alone
    with duckdb.connect(str(tmp_path / "omop_s.duckdb")) as con:
        build_schema(con)
        con.execute("DROP TABLE concept_relationship CASCADE")  # a site database without the table at all
        con.execute("INSERT INTO vocabulary VALUES ('None', 'site copy', '', 'v0', 0)")
    con = duckdb.connect()
    try:
        con.execute(f"ATTACH '{(tmp_path / 'omop_s.duckdb').as_posix()}' AS site_db (READ_ONLY); USE site_db;")
        assert _attach_vocabulary(con, tmp_path)
        _read_central_vocabulary(con)
        assert con.execute("SELECT concept_code FROM concept WHERE concept_id = 3038553").fetchall() == [("39156-5",)]
        assert con.execute("SELECT count(*) > 0 FROM concept_ancestor").fetchall() == [(True,)]
        assert con.execute("SELECT count(*) > 0 FROM concept_relationship").fetchall() == [(True,)]
        assert con.execute("SELECT count(*) FROM drug_strength").fetchall() == [(0,)]
        assert con.execute("SELECT vocabulary_name FROM vocabulary").fetchall() == [("site copy",)]
    finally:
        con.close()
