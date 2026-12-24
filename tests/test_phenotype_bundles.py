"""The phenotype bundles hold the right concepts, by official name, in Python and R (LC-07, LC-08 of the test register)."""

from __future__ import annotations

import re
from pathlib import Path

import duckdb
import pytest

from omop_etl import get_phenotype_concept_set, list_available_phenotypes, resolve_concept_set
from omop_etl.concept_sets import resolve_concept_set as circe_ids
from omop_etl.phenotypes import PHENOTYPE_BUNDLES
from test_clinical_concepts import NAMES

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("key", sorted(PHENOTYPE_BUNDLES))
def test_bundle_ids_have_their_official_names(key):
    b = get_phenotype_concept_set(key)
    assert b["standard_concept_ids"] == list(b["concept_names"]) and b["domain_id"] == "Condition"
    assert b["standard_concept_ids"] and b["primary_snomed_id"] == b["standard_concept_ids"][0]
    for i, name in b["concept_names"].items():
        assert NAMES.get(i) == name, f"{key}: concept {i} is {NAMES.get(i)!r}"


def test_r_and_python_bundles_agree():
    src = (ROOT / "R" / "phenotypes.R").read_text(encoding="utf-8")
    blocks = dict(re.findall(r"^  (\w+) = list\(\n(.*?)\n  \)", src, re.S | re.M))
    assert set(blocks) == set(PHENOTYPE_BUNDLES) == set(list_available_phenotypes())
    for key, b in PHENOTYPE_BUNDLES.items():
        one_line = re.sub(r",\n {8,}", ", ", blocks[key])                            # a long id list wraps
        field = {m[0]: m[1] for m in re.findall(r"^    (\w+) = (.*?),?$", one_line, re.M)}
        r_names = {int(i): n for n, i in re.findall(r'"([^"]+)" = (\d+)L', field["standard_concept_ids"])}
        assert r_names == b["concept_names"], key
        for f in ("icd10_prefixes", "icd9_prefixes"):
            assert re.findall(r'"([^"]+)"', field[f]) == b[f], (key, f)
        assert field["description"].strip('"') == b["description"], key


def test_the_concept_set_takes_descendants():
    con = duckdb.connect()
    con.execute("CREATE TABLE concept AS SELECT *, 'SNOMED' AS vocabulary_id, concept_id::VARCHAR AS concept_code "
                "FROM (VALUES (316139, 'S'), (999001, 'S'), (316866, 'S')) "
                "t(concept_id, standard_concept)")
    con.execute("CREATE TABLE concept_ancestor AS SELECT * FROM (VALUES (316139, 316139), (316139, 999001), (316866, 316866)) "
                "t(ancestor_concept_id, descendant_concept_id)")
    b = get_phenotype_concept_set("heart_failure")
    for ids in (resolve_concept_set(con, b["standard_concept_ids"]), circe_ids(con, b["concept_set"], warn=False)):
        assert 999001 in ids and 316866 not in ids
