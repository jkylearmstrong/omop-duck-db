"""A run saves every model it judged, and the registry takes them all or none."""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pandas as pd
import pytest

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parent.parent / "python")]
for _m in ("torch", "onnx", "onnxscript", "onnxruntime", "xgboost", "sklearn", "pyarrow", "scipy"):
    pytest.importorskip(_m)

from all_models_run import saved_run  # noqa: E402
from omop_etl import cli  # noqa: E402
from omop_etl import registry as R  # noqa: E402
from omop_etl.model_bundle import load_model_bundle  # noqa: E402


@pytest.fixture(scope="module")
def run():
    return saved_run()


def test_every_judged_model_is_saved_and_judged_from_its_file(run):
    found = R.check_run(run.models, expect=28)
    assert set(run.stages_in_script) == {"main", "chronosite", "study", "tabular96", "sequence96", "federated"} == {n.split("-")[1] for n in found}
    judged = {f"T1-{p.parent.name}-{p.name[:-len('_report.json')]}" for p in run.root.glob("*/*_report.json")}
    assert judged == set(found)
    for n, m in found.items():
        assert m["evaluation"]["max_difference_from_fitted"] <= 1e-5
        assert (run.root / n.split("-")[1] / f"{n.split('-')[2]}_heldout_scores.parquet").is_file()
        assert load_model_bundle(m["bundle"]).record["known_at"]["study features"] == "discharge"
    blend = load_model_bundle(run.models / "T1-sequence96-blend_all")
    assert blend.needs == ["stay_tokens", "history_tokens", "history_days"] and [g["weight"] for g in blend.groups] == [0.5, 0.125, 0.125, 0.125, 0.125]
    main = load_model_bundle(run.models / "T1-main-mean_of")
    assert main.record["known_at"]["encounter fields"] == "discharge" and "drg_1" not in main.feature_names
    assert main.record["fit"].startswith("stays admitted before")


def test_register_run_takes_all_or_none(run, tmp_path, capsys):
    reg, copy = tmp_path / "reg", tmp_path / "models"
    shutil.copytree(run.models, copy)
    (copy / "T1-study-study_lr.json").rename(tmp_path / "aside.json")
    with pytest.raises(R.RegistryError, match="T1-study-study_lr: no evaluation file"):
        R.register_run(reg, copy, by="t")
    assert cli.main(["registry", "register-run", "--registry", str(reg), "--dir", str(copy), "--by", "t", "--expect", "28"]) == 2
    assert not (reg / "registry.json").exists()
    (tmp_path / "aside.json").rename(copy / "T1-study-study_lr.json")
    with pytest.raises(R.RegistryError, match="28 models found, 29 expected"):
        R.register_run(reg, copy, by="t", expect=29)
    assert cli.main(["registry", "register-run", "--dir", str(copy), "--expect", "28", "--check-only"]) == 0
    assert cli.main(["registry", "register-run", "--registry", str(reg), "--dir", str(copy), "--by", "t", "--expect", "28"]) == 0
    assert set(R.list_models(reg)["status"]) == {"research"} and len(R.list_models(reg)) == 28
    assert R.verify(reg)["ok"].all()
    before = (reg / "registry.json").read_bytes()
    assert R.register_run(reg, copy, by="t")["registered"] == [] and (reg / "registry.json").read_bytes() == before
    with pytest.raises(R.RegistryError, match="cannot be a challenger"):  # fitted on part of the stays
        R.nominate(reg, "T1-main-xgboost", by="t", reason="r")
    shutil.rmtree(copy / "T1-study-study_lr")
    shutil.copytree(copy / "T1-study-study_rf", copy / "T1-study-study_lr")
    with pytest.raises(R.RegistryError, match="other files: T1-study-study_lr"):
        R.register_run(reg, copy, by="t")


def test_a_failure_while_registering_leaves_nothing_behind(run, tmp_path, monkeypatch):
    real, seen = R._add, []

    def add(*a, **k):
        seen.append(1)
        if len(seen) == 3:
            raise OSError("disk full")
        return real(*a, **k)

    monkeypatch.setattr(R, "_add", add)
    with pytest.raises(OSError):
        R.register_run(tmp_path, run.models, by="t")
    monkeypatch.undo()
    assert not (tmp_path / "registry.json").exists() and not any((tmp_path / "models").iterdir())
    assert len(R.register_run(tmp_path, run.models, by="t")["registered"]) == 28


def test_a_model_that_cannot_be_saved_is_reported_and_the_run_goes_on(run, tmp_path, monkeypatch, capsys):
    import run_challenger
    from omop_etl import model_saver as MS

    args = ["--private-dir", str(run.root), "--run-json", str(run.root / "Study_run.json"), "--cutoff", "2020-01-01", "--champion-bundle",
            str(run.root / "champion"), "--benchmark", str(run.root / "manifest.json"), "--n-boot", "10", "--curve-boot", "2", "--no-attribution",
            "--no-pairwise", "--save-models", str(tmp_path / "models"), "--out-dir", str(tmp_path / "part")]
    real = MS._split_tables
    monkeypatch.setattr(MS, "_split_tables", lambda m, n: {**real(m, n), "base": 0.5})  # a file that does not give the fitted risks
    assert run_challenger.main([*args, "--archs", "study_lr", "study_hgb"]) == 1
    assert "part-study_hgb" in capsys.readouterr().err
    assert {p.name for p in (tmp_path / "models").iterdir()} == {"part-study_lr", "part-study_lr.json"}
    assert (tmp_path / "part" / "study_hgb_report.json").is_file()  # still judged, from the fitted model
    with pytest.raises(SystemExit):
        run_challenger.main([*args, "--archs", "grud"])  # needs --daily-values
    with pytest.raises(SystemExit, match="only scores were given"):
        pd.DataFrame({"visit_occurrence_id": run.frame["visit_occurrence_id"], "site_anon": run.frame["site_anon"], "p": 0.1}).to_parquet(tmp_path / "s.parquet")
        run_challenger.main([*args, "--archs", "--external", f"x={tmp_path / 's.parquet'}"])


def test_the_evaluation_files_name_no_stay(run):
    for f in run.models.glob("*.json"):
        doc = json.loads(f.read_text(encoding="utf-8"))
        assert set(doc) == {"model_id", "max_difference_from_fitted", "rows_compared", "track", "evaluation"}
        assert "person_id" not in f.read_text(encoding="utf-8")
