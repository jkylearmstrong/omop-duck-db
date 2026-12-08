"""0.47.0: the manuscript's own models (logistic regression, random forest, HistGBM, XGBoost) refitted on the pre-cutoff stays and judged on the
temporal hold-out by run_challenger.py, so the deep arms can be compared with the models the paper reports."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "python"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
pytest.importorskip("sklearn")
pytest.importorskip("xgboost")
pytest.importorskip("pyarrow")

from omop_etl import challenger as ch  # noqa: E402
from omop_etl import study_report as sr  # noqa: E402
from omop_etl.champion import export_study_bundle  # noqa: E402
from test_study_report import make_cohort  # noqa: E402

CUTOFF = "2020-01-01"
CHAMPION = "300 trees, lr 0.05, depth 6"


@pytest.fixture(scope="module")
def cohort():
    return make_cohort(n=1500)


@pytest.fixture(scope="module")
def comparator(cohort, tmp_path_factory):
    out = tmp_path_factory.mktemp("bundle")
    export_study_bundle(cohort, out, config=CHAMPION, holdout_cutoff=CUTOFF, check_rows=300)
    return out


def _manifest(cohort, path):
    X, y = sr.prepare_model_matrix(cohort)
    selected = {"Logistic Regression": {"fixed": "C=1 (benchmark)", "best_by_auc": "C=0.1", "best_by_f1": "C=0.01"},
                "Random Forest": {"fixed": "depth 12 (benchmark)", "best_by_auc": "depth 8", "best_by_f1": "depth 8"},
                "HistGBM": {"fixed": "100 iter, lr 0.1, depth 6 (benchmark)", "best_by_auc": "300 iter, lr 0.05, depth 6",
                            "best_by_f1": "300 iter, lr 0.05, depth 6"},
                "XGBoost": {"fixed": "100 trees, lr 0.1, depth 6 (benchmark)", "best_by_auc": CHAMPION, "best_by_f1": CHAMPION}}
    path.write_text(json.dumps({"feature_spec_sha256": ch._feature_sha(X), "n": len(y), "selected": selected}))
    return path


def test_study_fit_predict_scales_logistic_regression_like_the_oof_path(cohort):
    from sklearn.impute import SimpleImputer
    from sklearn.linear_model import LogisticRegression
    from sklearn.preprocessing import StandardScaler

    X, y = sr.prepare_model_matrix(cohort)
    xtr, ytr, xte = X.iloc[:1000].to_numpy(), y.iloc[:1000].to_numpy().astype(int), X.iloc[1000:].to_numpy()
    p = sr.study_fit_predict("Logistic Regression", "C=0.01")(xtr, ytr, xte)
    imp, sc = SimpleImputer(strategy="median", keep_empty_features=True), StandardScaler()
    A = sc.fit_transform(imp.fit_transform(xtr))
    ref = LogisticRegression(C=0.01, max_iter=500, random_state=42).fit(A, ytr).predict_proba(sc.transform(imp.transform(xte)))[:, 1]
    assert np.allclose(p, ref)


def test_study_fit_predict_guards():
    with pytest.raises(ValueError, match="no configuration"):
        sr.study_fit_predict("XGBoost", "999 trees")
    with pytest.raises(ValueError, match="no model"):
        sr.study_fit_predict("SVM", "x")
    with pytest.raises(ValueError, match="scaled"):  # leave-one-site-out keeps refusing scaled models, as before
        sr._tuned_fit_predict("Logistic Regression", "C=1 (benchmark)", 42)


def test_run_challenger_scores_the_manuscript_models(cohort, comparator, tmp_path):
    pytest.importorskip("torch")  # run_challenger reports the torch device
    for site, d in cohort.groupby("site_source"):
        d.to_parquet(tmp_path / f"features_{site.replace(' ', '')}.parquet")
    (tmp_path / "Study_run.json").write_text(json.dumps({"decisions": {}}))
    man = _manifest(cohort, tmp_path / "manifest.json")
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import run_challenger

    out = tmp_path / "out"
    assert run_challenger.main(["--private-dir", str(tmp_path), "--run-json", str(tmp_path / "Study_run.json"), "--champion-bundle", str(comparator),
                                "--benchmark", str(man), "--cutoff", CUTOFF, "--archs", "study_lr", "study_rf", "study_hgb", "study_xgb",
                                "--n-boot", "50", "--out-dir", str(out)]) == 0
    for arch, model, cfg in (("study_lr", "Logistic Regression", "C=0.01"), ("study_rf", "Random Forest", "depth 8"),
                             ("study_hgb", "HistGBM", "300 iter, lr 0.05, depth 6"), ("study_xgb", "XGBoost", CHAMPION)):
        rep = json.loads((out / f"{arch}_report.json").read_text())
        assert rep["provenance"]["params"] == {"model": model, "configuration": cfg, "selection": "f1"}
        assert 0.5 < rep["heldout"][arch]["auroc"] <= 1
    assert (out / "study_xgb_heldout_scores.parquet").is_file()


def test_study_xgb_reproduces_the_champion_comparator(cohort, comparator):
    # the F1-tuned XGBoost is the champion's configuration; on the frame the comparator was fitted from (same rows, same order, same 50/50
    # pre-cutoff sample) it gives the comparator bundle's held-out probabilities
    r = ch.fit_temporal_challenger(cohort, sr.study_fit_predict("XGBoost", CHAMPION), cutoff=CUTOFF, champion_bundle=comparator, name="study_xgb")
    assert np.allclose(r["scores"]["p_challenger"], r["scores"]["p_champion"], atol=1e-5)


def test_run_challenger_study_archs_need_a_benchmark(cohort, comparator, tmp_path):
    pytest.importorskip("torch")
    (tmp_path / "Study_run.json").write_text(json.dumps({"decisions": {}}))
    for site, d in cohort.groupby("site_source"):
        d.to_parquet(tmp_path / f"features_{site.replace(' ', '')}.parquet")
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import run_challenger

    with pytest.raises(SystemExit):
        run_challenger.main(["--private-dir", str(tmp_path), "--run-json", str(tmp_path / "Study_run.json"), "--champion-bundle", str(comparator),
                             "--cutoff", CUTOFF, "--archs", "study_lr", "--out-dir", str(tmp_path / "out")])
    bad = tmp_path / "m.json"
    bad.write_text(json.dumps({"selected": {}}))
    with pytest.raises(SystemExit):
        run_challenger.main(["--private-dir", str(tmp_path), "--run-json", str(tmp_path / "Study_run.json"), "--champion-bundle", str(comparator),
                             "--benchmark", str(bad), "--cutoff", CUTOFF, "--archs", "study_lr", "--out-dir", str(tmp_path / "out")])
