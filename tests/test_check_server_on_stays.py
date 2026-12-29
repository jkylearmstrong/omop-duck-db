"""scripts/validation/check_server_on_stays.py on the made-up runs, and the settings of scripts/refit_extra_models.sh."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "python"), str(ROOT / "scripts"), str(ROOT / "scripts" / "validation")]


@pytest.fixture(scope="module")
def run():
    for m in ("torch", "onnx", "onnxscript", "onnxruntime", "xgboost", "sklearn", "pyarrow", "scipy"):
        pytest.importorskip(m)
    from all_models_run import saved_run

    return saved_run()


def arguments(base, registry, label, scores):
    return ["--registry", str(registry), "--run-label", label, "--scores", str(scores), "--private-dir", str(base.root), "--run-json", str(base.root / "Study_run.json"),
            "--extra", str(base.root / "enc"), "--tokens", str(base.root / "tok"), "--history", str(base.root / "hist"), "--cutoff", "2020-01-01", "--n", "3"]


def test_all_models_answer_and_faults_are_answered_the_right_way(run, tmp_path, capsys):
    import check_server_on_stays as C
    from omop_etl import registry as R

    R.register_run(tmp_path / "reg", run.models, by="t", expect=28)
    before = {f: f.read_bytes() for f in (tmp_path / "reg").rglob("*") if f.is_file()}
    args = arguments(run, tmp_path / "reg", "T1", run.root)
    assert C.main([*args, "--faults", str(tmp_path / "faults")]) == 0
    out = capsys.readouterr().out
    assert out.endswith("PASS\n") and out.count("\nok: ") == 8 and "WRONG" not in out  # whole, five input groups, token, damaged file
    assert {f: f.read_bytes() for f in (tmp_path / "reg").rglob("*") if f.is_file()} == before
    with pytest.raises(SystemExit):
        C.main([*args, "--faults", str(tmp_path / "faults")])  # a folder that exists

    scores = tmp_path / "scores"
    shutil.copytree(run.root, scores, ignore=shutil.ignore_patterns("models", "champion"))
    f = scores / "study" / "study_rf_heldout_scores.parquet"
    d = pd.read_parquet(f)
    d["p_challenger"] += 0.01
    d.to_parquet(f)
    assert C.main(arguments(run, tmp_path / "reg", "T1", scores)) == 1
    assert "NOT EQUAL" in capsys.readouterr().out


def test_the_three_extra_models(run, tmp_path, capsys):
    for m in ("lightgbm", "catboost"):
        pytest.importorskip(m)
    import check_server_on_stays as C
    import run_challenger
    from omop_etl import daily_values as DV
    from omop_etl import registry as R

    df, rng = run.frame, np.random.default_rng(4)
    values = np.round(rng.normal([5.0, 140.0], [1.0, 9.0], size=(len(df), 4, 2)), 3)
    values[rng.random(values.shape) < 0.5] = np.nan
    DV.save_daily_values(tmp_path / "values", {"keys": df[["site_source", "visit_occurrence_id"]], "values": values, "concepts": [3004410, 3019550]})
    common = ["--private-dir", str(run.root), "--run-json", str(run.root / "Study_run.json"), "--cutoff", "2020-01-01", "--champion-bundle", str(run.root / "champion"),
              "--benchmark", str(run.root / "manifest.json"), "--n-boot", "10", "--curve-boot", "2", "--no-attribution", "--no-pairwise", "--device", "cpu", "--epochs", "1",
              "--seeds", "1", "--hidden", "16", "--d-model", "8", "--extra-features", str(run.root / "enc"), "--exclude-features", "^(mdc|drg)_",
              "--save-models", str(tmp_path / "models"), "--run-label", "T3"]
    assert run_challenger.main([*common, "--archs", "lightgbm", "catboost", "--save-prefix", "T3-trees", "--out-dir", str(tmp_path / "trees")]) == 0
    assert run_challenger.main([*common, "--archs", "grud", "--daily-values", str(tmp_path / "values"), "--save-prefix", "T3-grud", "--out-dir", str(tmp_path / "grud")]) == 0
    R.register_run(tmp_path / "reg", tmp_path / "models", by="t", expect=3)
    args = arguments(run, tmp_path / "reg", "T3", tmp_path)
    assert C.main([*args, "--daily-values", str(tmp_path / "values"), "--faults", str(tmp_path / "faults")]) == 0
    assert "ok: without daily_values: 1 models use it" in capsys.readouterr().out
    assert C.main(args) == 1  # GRU-D has no input, which is not hidden
    assert "T3-grud-grud: missing_inputs (3)" in capsys.readouterr().out


@pytest.mark.skipif(sys.platform == "win32", reason="a bash script for Linux")
def test_the_extra_script_asks_for_the_same_frame_as_the_main_one(tmp_path):
    script, main = ((ROOT / "scripts" / n).read_text(encoding="utf-8") for n in ("refit_extra_models.sh", "refit_models.sh"))
    for part in ("--n-boot 1000 --no-attribution", "^(mdc|drg)_", "--expect-champion-auroc", "42 43 44 45 46", "2021-08-01", "champion/pre_$CUTOFF"):
        assert part in script and part in main, part
    env = {k: v for k, v in os.environ.items() if k not in ("RUN", "OUT", "LABEL")}
    assert subprocess.run(["bash", str(ROOT / "scripts" / "refit_extra_models.sh")], env=env, capture_output=True).returncode == 2
    fake = tmp_path / "bin"  # records the calls instead of fitting
    fake.mkdir()
    (fake / "python").write_text(f'#!/bin/bash\nprintf "%s|" "$@" >> "{tmp_path}/calls"; echo >> "{tmp_path}/calls"\n')
    (fake / "python").chmod(0o755)
    env.update(PATH=f"{fake}{os.pathsep}{env['PATH']}", LABEL="C9", OUT=str(tmp_path / "out dir"),
               **{k: f"/x/{k}" for k in ("RUN", "RUN_JSON", "ENCOUNTER", "PROCEDURES", "DAILY_VALUES", "FINGERPRINT")})
    subprocess.run(["bash", str(ROOT / "scripts" / "refit_extra_models.sh")], env=env, check=True)
    calls = (tmp_path / "calls").read_text().splitlines()
    assert len(calls) == 4 and "|--archs|lightgbm|catboost|" in calls[1] and "|--archs|grud|--daily-values|/x/DAILY_VALUES|" in calls[2]
    assert all("|--exclude-features|^(mdc|drg)_|" in c and re.search(r"--save-prefix\|C9-(trees|grud)\|", c) for c in calls[1:3])
    assert (tmp_path / "out dir" / "status.txt").read_text().endswith("all stages done\n")
