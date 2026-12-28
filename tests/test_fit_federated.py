"""scripts/fit_federated.py: both federated models are saved as bundles that score like the fitted model, and the summary names no site."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "python"), str(ROOT / "scripts"), str(ROOT / "tests")]
pytest.importorskip("sklearn")
pytest.importorskip("pyarrow")
pytest.importorskip("scipy")

import fit_federated as ff  # noqa: E402
from omop_etl.model_bundle import load_model_bundle  # noqa: E402
from omop_etl.study_report import prepare_model_matrix  # noqa: E402
from test_study_report import make_cohort  # noqa: E402

CUTOFF = "2020-01-01"


@pytest.fixture(scope="module")
def run_folder(tmp_path_factory):
    d, root = make_cohort(n=2500), tmp_path_factory.mktemp("run")
    for i, (_, g) in enumerate(d.groupby("site_source")):
        g.to_parquet(root / f"features_h{i}.parquet")
    (root / "Study_run.json").write_text(json.dumps({"decisions": {}}), encoding="utf-8")
    return root


def _run(run_folder, out, *extra):
    return ff.main(["--private-dir", str(run_folder), "--run-json", str(run_folder / "Study_run.json"), "--cutoff", CUTOFF, "--out-dir", str(out), *extra])


def test_scaling_from_site_sums_is_the_pooled_scaling():
    rng = np.random.default_rng(0)
    x = np.column_stack([rng.normal(5, 2, 300), np.full(300, 7.0), rng.normal(0, 1, 300)])
    x[rng.random(300) < 0.3, 0] = np.nan
    mean, sd = ff.federated_scaling([x[:50], x[50:120], x[120:]])
    assert np.allclose(mean, np.nanmean(x, axis=0))
    assert np.allclose(sd, [np.nanstd(x[:, 0]), 1.0, x[:, 2].std()])
    z = ff.scaled(x, mean, sd)
    assert not np.isnan(z).any() and (z[np.isnan(x[:, 0]), 0] == 0).all()


def test_federated_lr_equals_the_pooled_fit(run_folder, tmp_path):
    from sklearn.linear_model import LogisticRegression

    from omop_etl.challenger import load_study_frame, temporal_split_rows

    assert _run(run_folder, tmp_path, "--models", "federated_lr", "--full") == 0
    df = load_study_frame(run_folder, run_folder / "Study_run.json")
    X, y = prepare_model_matrix(df)
    tr, te = temporal_split_rows(df, CUTOFF)
    mean, sd = ff.federated_scaling([X.iloc[tr].to_numpy("float64")])
    pooled = LogisticRegression(C=1.0, tol=1e-10, max_iter=5000).fit(ff.scaled(X.iloc[tr].to_numpy("float64"), mean, sd), y.iloc[tr])
    want = pooled.predict_proba(ff.scaled(X.iloc[te].to_numpy("float64"), mean, sd))[:, 1]
    assert np.allclose(ff.score(tmp_path / "federated_lr", X.iloc[te]), want, atol=1e-5)
    text = (tmp_path / "federated_summary.json").read_text(encoding="utf-8")
    assert "Site " not in text and "Hospital" not in text
    assert json.loads(text)["models"]["federated_lr"]["heldout"]["auroc"] > 0.6
    assert (tmp_path / "federated_lr_all_stays" / "manifest.json").is_file()


def test_fedprox_bundle_and_the_usual_comparison(run_folder, tmp_path):
    pytest.importorskip("torch")
    pytest.importorskip("xgboost")
    import run_challenger as rc
    from omop_etl.challenger import load_study_frame
    from omop_etl.champion import export_study_bundle

    assert _run(run_folder, tmp_path, "--rounds", "15", "--batch-size", "64", "--lr", "0.005") == 0
    facts = json.loads((tmp_path / "federated_summary.json").read_text(encoding="utf-8"))["models"]["fedprox"]
    assert facts["heldout"]["auroc"] > 0.6 and facts["check"]["max_abs_diff"] <= ff.CHECK_TOL
    assert facts["settings"]["validation_loss_per_round"][-1] < facts["settings"]["validation_loss_per_round"][0]
    assert load_model_bundle(tmp_path / "fedprox").components[0].kind == "torchscript"

    df = load_study_frame(run_folder, run_folder / "Study_run.json")
    export_study_bundle(df, tmp_path / "champ", config="300 trees, lr 0.05, depth 6", holdout_cutoff=CUTOFF)
    ext = [v for n in ("federated_lr", "fedprox") for v in ("--external", f"{n}={tmp_path / (n + '_heldout.parquet')}")]
    assert rc.main(["--private-dir", str(run_folder), "--run-json", str(run_folder / "Study_run.json"), "--champion-bundle", str(tmp_path / "champ"),
                    "--cutoff", CUTOFF, "--archs", *ext, "--n-boot", "50", "--no-attribution", "--out-dir", str(tmp_path / "judged")]) == 0
    for n in ("federated_lr", "fedprox"):
        rep = json.loads((tmp_path / "judged" / f"{n}_report.json").read_text(encoding="utf-8"))
        assert rep["heldout"][n]["auroc"] == json.loads((tmp_path / "federated_summary.json").read_text(encoding="utf-8"))["models"][n]["heldout"]["auroc"]
