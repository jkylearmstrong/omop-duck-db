"""Champion bundle export (deep-model plan, work item 2): refit the selected configuration and ship it as a hash-verified bundle."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "python"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
pytest.importorskip("sklearn")
xgb = pytest.importorskip("xgboost")
pytest.importorskip("pyarrow")

from omop_etl import champion as ch  # noqa: E402
from omop_etl import study_report as sr  # noqa: E402
from omop_etl.model_bundle import BundleIntegrityError, load_model_bundle, score_cohort  # noqa: E402
from test_study_report import make_cohort  # noqa: E402


@pytest.fixture()
def small_grid(monkeypatch):
    def grid(random_state=42, n_jobs=-1):
        mk = lambda n, d: (lambda: xgb.XGBClassifier(n_estimators=n, max_depth=d, learning_rate=0.1, tree_method="hist",  # noqa: E731
                                                     eval_metric="logloss", random_state=random_state, n_jobs=1))
        return {"XGBoost": (False, [("20 trees (benchmark)", mk(20, 3)), ("40 trees", mk(40, 2))])}
    monkeypatch.setattr(sr, "default_model_grid", grid)


@pytest.fixture(scope="module")
def cohort():
    return make_cohort(n=800)


def test_export_reproduces_the_fitted_pipeline_and_tiers(cohort, small_grid, tmp_path):
    prov = ch.export_study_bundle(cohort, tmp_path / "b", config="40 trees")
    assert prov["check"]["ok"] and prov["check"]["max_abs_diff"] <= 1e-6 and prov["check"]["rows"] == len(cohort)
    b = load_model_bundle(tmp_path / "b")
    X, y = sr.prepare_model_matrix(cohort)
    assert b.feature_names == list(X.columns)
    # prevalence calibration: mean predicted risk on the training rows is close to the observed rate (balanced training would be ~0.5)
    p = b.predict_proba(X.fillna({f["name"]: f["impute"] for f in b.feature_spec["features"]}).to_numpy(float))
    assert abs(p.mean() - y.mean()) < 0.06 and b.calibration["slope"] == 1.0
    tiers = {t["name"]: t["min"] for t in b.risk_tiers}
    assert set(tiers) == {"high", "moderate", "low"} and tiers["low"] == 0.0 < tiers["moderate"] < tiers["high"]
    assert 0.07 <= (p >= tiers["high"]).mean() <= 0.13
    # the public scorer works on the encoded matrix with ids beside it
    scored = score_cohort(b, X.assign(visit_occurrence_id=cohort["visit_occurrence_id"].to_numpy()), on_violation="clip")
    assert np.allclose(scored["prob"].to_numpy(), p, atol=1e-12)
    assert json.loads((tmp_path / "b" / "provenance.json").read_text())["config"] == "40 trees"


def test_uncalibrated_and_holdout_cutoff(cohort, small_grid, tmp_path):
    raw = ch.export_study_bundle(cohort, tmp_path / "raw", config="40 trees", calibration=None, capacity_tiers=None)
    assert raw["calibration"] is None and raw["risk_tiers"] is None
    cut = "2019-01-01"
    pre = ch.export_study_bundle(cohort, tmp_path / "pre", config="40 trees", holdout_cutoff=cut)
    n_before = int((cohort["admit_date"] < pd.Timestamp(cut)).sum())
    assert pre["n_train"] == n_before and pre["n_holdout"] == len(cohort) - n_before and pre["holdout_cutoff"] == cut
    with pytest.raises(ValueError, match="leaves no training"):
        ch.export_study_bundle(cohort, tmp_path / "x", config="40 trees", holdout_cutoff="2000-01-01")


def test_benchmark_manifest_picks_config_and_guards_features(cohort, small_grid, tmp_path):
    res = sr.build_study_tables(cohort, tmp_path / "out", prefix="T", n_bootstraps=5, workbook=False, descriptive=False, loso=False,
                                benchmark_dir=tmp_path / "bench")
    man = tmp_path / "bench" / "T_benchmark_manifest.json"
    prov = ch.export_study_bundle(cohort, tmp_path / "b", benchmark_manifest=man)
    assert prov["config"] == res["summary"]["tuning"]["XGBoost"]["best_by_f1"]
    assert prov["feature_spec_sha256"] == prov["benchmark_feature_spec_sha256"]
    with pytest.raises(ch.ChampionExportError, match="not the benchmark"):
        ch.export_study_bundle(cohort.drop(columns=["lab_x"]), tmp_path / "c", benchmark_manifest=man)


def test_tampered_bundle_is_refused(cohort, small_grid, tmp_path):
    ch.export_study_bundle(cohort, tmp_path / "b", config="20 trees (benchmark)")
    f = tmp_path / "b" / "gbdt_xgb.json"
    f.write_text(f.read_text().replace('"', '"', 1) + " ")
    with pytest.raises(BundleIntegrityError):
        load_model_bundle(tmp_path / "b")


def test_guards(cohort, small_grid, tmp_path):
    with pytest.raises(ValueError, match="only XGBoost"):
        ch.export_study_bundle(cohort, tmp_path / "x", model="HistGBM", config="a")
    with pytest.raises(ValueError, match="give config"):
        ch.export_study_bundle(cohort, tmp_path / "x")
    with pytest.raises(ValueError, match="no configuration"):
        ch.export_study_bundle(cohort, tmp_path / "x", config="nope")


def test_early_stopping_config_exports_a_bundle_that_reproduces_the_estimator(cohort, small_grid, tmp_path):
    prov = ch.export_study_bundle(cohort, tmp_path / "es", config=ch.EARLY_STOPPING_CONFIG)
    assert prov["config"] == "early_stopping" and prov["best_iteration"] is not None and 0 <= prov["best_iteration"] < 1000
    assert prov["check"]["ok"] and prov["check"]["max_abs_diff"] <= 1e-6   # the bundle's booster is cut at the best iteration
    b = load_model_bundle(tmp_path / "es")
    X, y = sr.prepare_model_matrix(cohort)
    p = b.predict_proba(X.fillna({f["name"]: f["impute"] for f in b.feature_spec["features"]}).to_numpy(float))
    assert abs(p.mean() - y.mean()) < 0.06
    with pytest.raises(ValueError, match="early_stopping"):
        ch.export_study_bundle(cohort, tmp_path / "bad", config="no such config")


def test_score_cohort_refuses_a_feature_that_arrives_empty(cohort, small_grid, tmp_path):
    # a column filled in training but missing in every scored row means its table was not joined: imputing it all would score wrong
    df = cohort.assign(extra_flag=(np.arange(len(cohort)) % 3 == 0).astype(float))
    ch.export_study_bundle(df, tmp_path / "b", config="40 trees", extra_columns=["extra_flag"])
    b = load_model_bundle(tmp_path / "b")
    spec = {f["name"]: f for f in b.feature_spec["features"]}
    assert spec["extra_flag"]["source"] == "extra" and spec["extra_flag"]["missing_share"] == 0.0
    X, _ = sr.prepare_model_matrix(df)
    X = X[b.feature_names]
    assert len(score_cohort(b, X, key_columns=[], on_violation="clip")) == len(X)
    gone = X.assign(extra_flag=np.nan)
    with pytest.raises(ValueError, match="extra-feature table"):
        score_cohort(b, gone, key_columns=[], on_violation="clip")
    with pytest.warns(UserWarning, match="left out"):
        score_cohort(b, gone, key_columns=[], on_violation="clip", empty_check="warn")
    assert len(score_cohort(b, gone, key_columns=[], on_violation="clip", empty_check="off")) == len(X)
    assert len(score_cohort(b, gone.iloc[:5], key_columns=[], on_violation="clip")) == 5   # too few rows to judge
