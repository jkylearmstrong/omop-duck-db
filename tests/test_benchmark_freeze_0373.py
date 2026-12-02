"""0.37.3: opt-in frozen model benchmark (row-level OOF / LOSO predictions, fold ids, manifest) without changing any table."""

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
pytest.importorskip("pyarrow")

from omop_etl import study_report as sr  # noqa: E402
from test_study_report import make_cohort  # noqa: E402


@pytest.fixture()
def small_grid(monkeypatch):
    from sklearn.ensemble import HistGradientBoostingClassifier
    from sklearn.linear_model import LogisticRegression

    monkeypatch.setattr(sr, "default_model_grid", lambda *a, **k: {
        "HistGBM": (False, [("fast (benchmark)", lambda: HistGradientBoostingClassifier(max_iter=20, random_state=0)),
                            ("slower", lambda: HistGradientBoostingClassifier(max_iter=30, learning_rate=0.05, random_state=0))]),
        "Logistic Regression": (True, [("C=1 (benchmark)", lambda: LogisticRegression(max_iter=200))])})


@pytest.fixture(scope="module")
def cohort():
    return make_cohort(n=600)


def test_benchmark_written_and_tables_unchanged(cohort, small_grid, tmp_path):
    plain = sr.build_study_tables(cohort, tmp_path / "a", prefix="T", n_bootstraps=5, workbook=False, descriptive=False)
    frozen = sr.build_study_tables(cohort, tmp_path / "b", prefix="T", n_bootstraps=5, workbook=False, descriptive=False,
                                   benchmark_dir=tmp_path / "bench")
    assert "benchmark" not in plain
    for name, t in plain["tables"].items():
        pd.testing.assert_frame_equal(t, frozen["tables"][name], check_exact=False, rtol=1e-9)
    # the shareable folder gets no row-level file
    assert not list((tmp_path / "b").glob("*benchmark*"))

    oof = pd.read_parquet(tmp_path / "bench" / "T_benchmark_oof.parquet")
    assert len(oof) == len(cohort) and "site_source" not in oof.columns
    assert {"person_id", "visit_occurrence_id", "site_anon", "y", "fold"} <= set(oof.columns)
    assert sorted(oof["fold"].unique()) == [0, 1, 2, 3, 4]
    assert {"oof::HistGBM::fast (benchmark)", "oof::HistGBM::slower", "oof::Logistic Regression::C=1 (benchmark)"} <= set(oof.columns)
    assert oof.filter(like="oof::").notna().all().all()

    # the stored predictions reproduce the printed AUC of the F1-selected configuration
    sel = frozen["summary"]["tuning"]["HistGBM"]["best_by_f1"]
    auc = sr.classification_metrics(oof["y"].to_numpy(), oof[f"oof::HistGBM::{sel}"].to_numpy())["auc_raw"]
    printed = frozen["tables"]["Tuning_All_Configs"].query("Model == 'HistGBM' and Configuration == @sel")["auc_raw"].iloc[0]
    assert auc == pytest.approx(printed, abs=1e-12)

    # folds are the ones study_folds hands a deep model
    splits = sr.study_folds(oof["y"].to_numpy(), n_splits=5, random_state=42)
    for k, (_tr, va) in enumerate(splits):
        assert (oof["fold"].to_numpy()[va] == k).all()

    loso = pd.read_parquet(tmp_path / "bench" / "T_benchmark_loso.parquet")
    assert set(loso["site"]) == set(cohort["site_anon"]) and "site_source" not in loso.columns

    m = json.loads((tmp_path / "bench" / "T_benchmark_manifest.json").read_text())
    assert m["n"] == len(cohort) and m["n_features"] == len(m["features"]) == frozen["summary"]["n_features"]
    assert set(m["files"]) == {"T_benchmark_oof.parquet", "T_benchmark_loso.parquet"}
    assert len(m["feature_spec_sha256"]) == 64 and m["folds"]["n_splits"] == 5


def test_benchmark_dir_must_not_be_out_dir(cohort, small_grid, tmp_path):
    with pytest.raises(ValueError, match="benchmark_dir must not be out_dir"):
        sr.build_study_tables(cohort, tmp_path, prefix="T", n_bootstraps=5, workbook=False, descriptive=False, loso=False,
                              benchmark_dir=tmp_path)


def test_write_benchmark_needs_oof(cohort, tmp_path):
    X, y = sr.prepare_model_matrix(cohort)
    with pytest.raises(ValueError, match="keep_oof=True"):
        sr.write_benchmark_predictions(tmp_path, cohort, X, y, {"summary": {}})


def test_reproduce_study_has_save_benchmark_flag():
    text = (Path(__file__).resolve().parent.parent / "scripts" / "reproduce_study.py").read_text(encoding="utf-8")
    assert "--save-benchmark" in text and "save_benchmark=a.save_benchmark" in text
