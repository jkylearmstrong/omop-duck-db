"""scripts/validation/cohort_rule_comparison.py: totals only, hand-counted on the exclusion fixture."""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts" / "validation"), str(ROOT / "tests")]

import cohort_rule_comparison as crc  # noqa: E402
from test_exclusions import _condition, _stay_cdm  # noqa: E402


@pytest.fixture
def world(tmp_path):
    c = _stay_cdm()
    c.execute("UPDATE drug_exposure SET drug_type_concept_id = 32838, drug_source_value = 'metformin'")
    _condition(c, 1, 3, "2019-02-02", "O80")
    for s in ("alpha", "beta"):
        c.execute(f"ATTACH '{(tmp_path / f'omop_{s}.duckdb').as_posix()}' AS o")
        c.execute("COPY FROM DATABASE memory TO o")
        c.execute("DETACH o")
    run = {"cohort_params": {"washin_days": None, "require_verified_followup": False, "require_diabetes": True, "transfer_discharge_concept_ids": []}}
    (tmp_path / "run.json").write_text(json.dumps(run))
    return tmp_path


def _args(root, versions, *extra):
    (root / "versions.json").write_text(json.dumps(versions))
    return ["--db-dir", str(root), "--sites", "alpha", "beta", "--versions", str(root / "versions.json"), "--start", "2020-01-01", "--end", "2020-12-31",
            "--run-json", str(root / "run.json"), "--private", str(root / "private.json"), "--out", str(root / "summary.md"), *extra]


def test_counts_and_a_summary_without_sites_or_small_counts(world):
    versions = {"prescribed": {"diabetes_drug_records": "prescribed"}, "not pregnant": {"diabetes_drug_records": "prescribed_not_pregnant"}}
    assert crc.main(_args(world, versions)) == 0
    for r in json.loads((world / "private.json").read_text()):
        old, new = r["counts"]["prescribed"], r["counts"]["not pregnant"]
        assert old["patients"] > 1 and (old["patients_in"], old["patients_out"]) == (0, 0)
        assert (new["patients"], new["patients_in"], new["patients_out"], new["stays_out"]) == (old["patients"] - 1, 0, 1, 1)
    text = (world / "summary.md").read_text()
    assert "alpha" not in text and "beta" not in text and "| not pregnant |" in text and text.rstrip().endswith("| <11 | <11 |")


def test_refused_versions_and_the_time_limit(world):
    for bad in ({"one": {}}, {"a": {}, "b": {"sample_stay_rule": "first"}}):
        with pytest.raises(SystemExit):
            crc.main(_args(world, bad))
    assert crc.main(_args(world, {"a": {}, "b": {}}, "--max-minutes", "-1")) == 2
    assert "STOPPED" in (world / "summary.md").read_text()
