"""Stronger shallow baselines as a fairness control for the deep arms (LightGBM, CatBoost).

The champion is an XGBoost model tuned by the study's grid search. A deep network that matches or beats it should also be compared with the other
gradient-boosting libraries, otherwise "deep vs shallow" really means "this network vs this one library's settings". These wrappers have the same
``fit_predict(x_train, y_train, x_test)`` shape as :func:`omop_etl.deep_models.make_mlp_fit_predict`, so they go through
:func:`omop_etl.challenger.fit_temporal_challenger` and the registry's promotion gate unchanged.

Fixed, library-default style settings (no search on any held-out stays): ``n_estimators`` upper bound with early stopping on a validation slice
taken by distinct row from the training sample (so repeated minority rows never straddle it), depth 6 and learning rate 0.05 like the champion,
sub-sampling of rows and columns. Missing values are passed through (both libraries handle them natively).
"""

from __future__ import annotations

import tempfile
import time
from pathlib import Path
from typing import Callable

import numpy as np

from omop_etl.deep_models import _validation_split

__all__ = ["make_gbm_fit_predict"]


def make_gbm_fit_predict(kind: str = "lightgbm", *, n_estimators: int = 1000, learning_rate: float = 0.05, max_depth: int = 6,
                         subsample: float = 0.8, colsample: float = 0.8, early_stopping_rounds: int = 50, val_fraction: float = 0.1,
                         random_state: int = 42, num_threads: int | None = None, capture: list | None = None) -> Callable[[np.ndarray, np.ndarray, np.ndarray], np.ndarray]:
    """A ``fit_predict`` for ``kind`` ``"lightgbm"``, ``"catboost"`` or ``"xgboost"`` (the champion's library with the same early stopping and
    sub-sampling, to tell a library effect from a settings effect). Seeded; the best-validation iteration predicts ``x_test``.

    ``capture``: a list to which each call appends ``{"kind", "best_iteration", "random_state"}`` and the model cut at its best iteration, which
    predicts like the fitted model on raw features (missing values passed through, as in training): ``model_json`` (XGBoost and CatBoost, bytes of
    the library's own JSON format) or ``model_text`` (LightGBM's text format). :mod:`omop_etl.model_saver` writes it into a bundle."""
    if kind not in ("lightgbm", "catboost", "xgboost"):
        raise ValueError("kind must be 'lightgbm', 'catboost' or 'xgboost'.")

    def fit_predict(xtr: np.ndarray, ytr: np.ndarray, xte: np.ndarray) -> np.ndarray:
        t_fit = time.time()
        xtr, xte = np.asarray(xtr, dtype="float64"), np.asarray(xte, dtype="float64")
        ytr = np.asarray(ytr).astype(int)
        va, tr = _validation_split(xtr, val_fraction, np.random.default_rng(random_state))
        if len(va) == 0:
            va = tr[: max(1, len(tr) // 10)]
        if kind == "lightgbm":
            try:
                import lightgbm as lgb
            except ImportError as exc:  # pragma: no cover
                raise ImportError("kind='lightgbm' needs lightgbm: pip install lightgbm") from exc
            m = lgb.LGBMClassifier(n_estimators=n_estimators, learning_rate=learning_rate, max_depth=max_depth, num_leaves=2 ** max_depth - 1,
                                   subsample=subsample, subsample_freq=1, colsample_bytree=colsample, random_state=random_state,
                                   n_jobs=num_threads or -1, verbose=-1)
            m.fit(xtr[tr], ytr[tr], eval_set=[(xtr[va], ytr[va])], eval_metric="binary_logloss",
                  callbacks=[lgb.early_stopping(early_stopping_rounds, verbose=False)])
            if capture is not None:
                capture.append({"kind": "lightgbm", "model_text": m.booster_.model_to_string(num_iteration=m.best_iteration_),
                                "best_iteration": int(m.best_iteration_ or 0), "random_state": random_state})
        elif kind == "xgboost":
            try:
                import xgboost as xgb
            except ImportError as exc:  # pragma: no cover
                raise ImportError("kind='xgboost' needs xgboost: pip install xgboost") from exc
            m = xgb.XGBClassifier(n_estimators=n_estimators, learning_rate=learning_rate, max_depth=max_depth, subsample=subsample,
                                  colsample_bytree=colsample, random_state=random_state, n_jobs=num_threads or -1, tree_method="hist",
                                  eval_metric="logloss", early_stopping_rounds=early_stopping_rounds)
            m.fit(xtr[tr], ytr[tr], eval_set=[(xtr[va], ytr[va])], verbose=False)
            if capture is not None:
                best = int(m.best_iteration)
                capture.append({"kind": "xgboost", "model_json": bytes(m.get_booster()[: best + 1].save_raw("json")),
                                "best_iteration": best, "random_state": random_state})
        else:
            try:
                import catboost as cb
            except ImportError as exc:  # pragma: no cover
                raise ImportError("kind='catboost' needs catboost: pip install catboost") from exc
            m = cb.CatBoostClassifier(iterations=n_estimators, learning_rate=learning_rate, depth=max_depth, subsample=subsample,
                                      rsm=colsample, random_seed=random_state, thread_count=num_threads or -1, verbose=False,
                                      allow_writing_files=False, bootstrap_type="Bernoulli", early_stopping_rounds=early_stopping_rounds)
            m.fit(xtr[tr], ytr[tr], eval_set=(xtr[va], ytr[va]), use_best_model=True)
            if capture is not None:
                with tempfile.TemporaryDirectory() as tmp:
                    m.save_model(f"{tmp}/model.json", format="json")
                    capture.append({"kind": "catboost", "model_json": Path(f"{tmp}/model.json").read_bytes(), "best_iteration": int(m.get_best_iteration() or 0),
                                    "random_state": random_state})
        t_score = time.time()
        p = m.predict_proba(xte)[:, 1]
        # 0.50.0: timing and the fitted model of the last call (TreeSHAP in omop_etl.run_record.tree_shap_summary)
        fit_predict.timing = {"fit_seconds": round(t_score - t_fit, 3), "score_seconds": round(time.time() - t_score, 4), "n_scored": int(len(xte))}
        fit_predict.fitted = {"model": m, "transform": None, "kind": kind}
        return p

    fit_predict.timing = fit_predict.fitted = None
    return fit_predict
