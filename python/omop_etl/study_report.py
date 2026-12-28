"""Study report tables: the aggregate-only tables behind a readmission-style prediction manuscript (unreleased).

Given a patient-level feature table (one randomly drawn index stay per patient is the usual cohort, see
``define_study_cohort(sample_stay_rule="random")``) this module produces the tables a protocol of this kind reports, from
out-of-fold (OOF) predictions with training folds balanced 50/50:

* :func:`prepare_model_matrix`  - feature table -> numeric ``X`` / ``y`` (dummy coding, all-NaN columns dropped).
* :func:`oof_predictions`       - stratified (optionally patient-grouped) k-fold; median imputation, optional scaling and
  upsampling to 50/50 are fitted on the training fold only.
* :func:`default_model_grid`    - logistic regression, random forest, HistGBM and XGBoost, benchmark configuration first.
* :func:`tune_models`           - every configuration scored OOF; picks the best by AUC-ROC and by F1 beside the fixed
  benchmark. Returns the tuning comparison table and the performance table (with bootstrap CIs) of the F1-tuned models.
* :func:`stay_type_auc`         - AUC for stays that were the patient's first vs a later admission.
* :func:`random_stay_draw` / :func:`seed_sensitivity` - the seeded one-stay-per-patient draw and its stability over seeds.
* :func:`los_by_site`, :func:`index_stay_dates` - length-of-stay table and the observed admission / discharge dates.
* :func:`export_workbook`       - the tables as one formatted Excel workbook with a manifest sheet.
* :func:`plot_cohort_flowchart` - Figure 1, the cohort selection flowchart, from an attrition table.
* :func:`explain_models` / :func:`plot_shap_beeswarm` / :func:`plot_shap_panels` - SHAP values for the four benchmark models,
  the ranked-predictor table and the beeswarm / 2 x 2 composite figures.
* :func:`build_study_tables`    - runs the tables (and, on request, the figures) and writes them to a folder.

Everything returned or written is aggregate (metrics, counts, intervals); no row-level prediction leaves these functions
unless you keep the ``oof`` dictionary yourself. Counts below ``min_cell`` are blanked with :mod:`omop_etl.disclosure`
where a table shows counts by subgroup. scikit-learn is required (``pip install 'omop-duck-db[sklearn]'``); xgboost is
used when installed (``[bundle]``) and its rows are skipped otherwise.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import numpy as np
import pandas as pd

__all__ = [
    "prepare_model_matrix", "classification_metrics", "bootstrap_ci", "oof_predictions", "default_model_grid",
    "tune_models", "stay_type_auc", "random_stay_draw", "seed_sensitivity", "stay_sensitivity", "los_by_site", "index_stay_dates",
    "export_workbook", "build_study_tables", "study_fit_predict", "DEFAULT_ID_COLUMNS", "plot_cohort_flowchart", "explain_models", "shap_ranking",
    "plot_shap_beeswarm", "plot_shap_panels", "table_one", "logistic_regression_table", "missingness_table", "LR_DROP_COLUMNS", "study_folds", "balanced_training_indices",
    "performance_from_predictions", "encode_concept_ids", "drop_model_duplicates", "MODEL_DUPLICATES",
    "write_benchmark_predictions", "BENCHMARK_ID_COLUMNS",
]

DEFAULT_ID_COLUMNS = (
    "person_id", "visit_occurrence_id", "admit_date", "discharge_date", "encounterid", "patid", "site_source", "site_anon", "site_id",
    # cohort bookkeeping and outcome-derived columns (never predictors)
    "subject_id", "row_id", "cohort_definition_id", "cohort_start_date", "cohort_end_date", "outcome_flag", "outcome_date",
    "followup_verified", "target_outcome", "stay_rank", "y", "index_date",
)


def _patients(k: int) -> str:
    """"patient" for a count of 1, else "patients" (Figure 1 printed "1 patients")."""
    return "patient" if int(k) == 1 else "patients"


def _sk():
    try:
        import sklearn  # noqa: F401
    except ImportError as exc:  # pragma: no cover
        raise ImportError("scikit-learn is required: pip install 'omop-duck-db[sklearn]'") from exc


#: Predictors that repeat another one in the model matrix: dropped when both are present and equal in every row (0.37.0, Kyle's item 16:
#: ``prior_ip_count`` and ``readmission_count_twelve_months`` both count the inpatient stays of the 365 days before admission, so the
#: two split one effect). The tables keep both columns of the feature table; only the models see one.
MODEL_DUPLICATES: dict[str, str] = {"prior_ip_count": "readmission_count_twelve_months"}

#: OMOP concept ids among the feature columns: codes, not quantities (0.37.0, Kyle's item 17). The models get indicators built from
#: them (race as Table 1 groups it, Hispanic ethnicity, an index stay entered through the emergency department) or nothing when
#: another column already carries them (the discharge disposition is the ``disp_*`` indicators).
_WHITE, _BLACK, _HISPANIC, _ED_INPATIENT = 8527, 8516, 38003563, 262


def encode_concept_ids(X: pd.DataFrame) -> pd.DataFrame:
    """``race_concept_id`` -> ``race_black``, ``race_other`` (White the reference); ``ethnicity_concept_id`` -> ``hispanic``;
    ``visit_concept_id`` -> ``index_ed_admission`` (emergency room and inpatient visit, 262) when the cohort has both visit types;
    ``discharged_to_concept_id`` dropped. A raw concept id as a number would give a linear model a slope across arbitrary codes."""
    X = X.copy()
    if "race_concept_id" in X:
        r = pd.to_numeric(X.pop("race_concept_id"), errors="coerce")
        X["race_black"] = (r == _BLACK).astype(float)
        X["race_other"] = (~r.isin([_WHITE, _BLACK])).astype(float)
    if "ethnicity_concept_id" in X:
        e = pd.to_numeric(X.pop("ethnicity_concept_id"), errors="coerce")
        if "hispanic" not in X:
            X["hispanic"] = (e == _HISPANIC).astype(float)
    if "visit_concept_id" in X:
        v = pd.to_numeric(X.pop("visit_concept_id"), errors="coerce")
        if v.nunique(dropna=True) > 1:
            X["index_ed_admission"] = (v == _ED_INPATIENT).astype(float)
    return X.drop(columns=[c for c in ("discharged_to_concept_id",) if c in X.columns])


def drop_model_duplicates(X: pd.DataFrame, duplicates: Mapping[str, str] | None = None) -> pd.DataFrame:
    """``X`` without each :data:`MODEL_DUPLICATES` column that equals its counterpart in every row (missing in the same rows)."""
    drop = []
    for c, keep in (MODEL_DUPLICATES if duplicates is None else duplicates).items():
        if c in X.columns and keep in X.columns:
            a, b = pd.to_numeric(X[c], errors="coerce"), pd.to_numeric(X[keep], errors="coerce")
            if a.isna().equals(b.isna()) and np.allclose(a[a.notna()].to_numpy(float), b[b.notna()].to_numpy(float)):
                drop.append(c)
    return X.drop(columns=drop)


# ------------------------------------------------------------------ feature matrix
def prepare_model_matrix(df: pd.DataFrame, *, label_col: str = "readmitted_30d", drop_cols: Sequence[str] = (),
                         id_cols: Sequence[str] = DEFAULT_ID_COLUMNS) -> tuple[pd.DataFrame, pd.Series]:
    """Feature table -> ``(X, y)``: identifiers, outcome-derived cohort columns, date columns and ``drop_cols`` removed, numeric-looking text converted, categoricals dummy
    coded (first level dropped), characters XGBoost rejects (``[ ] <``) replaced, all-NaN columns dropped."""
    if label_col not in df:
        raise ValueError(f"label column {label_col!r} not found.")
    y = df[label_col].astype(int).reset_index(drop=True)
    drop = [c for c in [*id_cols, *drop_cols, label_col] if c in df.columns]
    X = df.drop(columns=drop).reset_index(drop=True)
    X = X.drop(columns=X.select_dtypes(include=["datetime", "datetimetz", "timedelta"]).columns)  # dates are not predictors
    before = set(X.columns)
    X = drop_model_duplicates(encode_concept_ids(X))  # 0.37.0: no raw concept ids, no duplicate utilization count (items 16, 17)
    dropped_dups = sorted(c for c in MODEL_DUPLICATES if c in before and c not in X.columns)
    leak = [c for c in X.columns if pd.api.types.is_numeric_dtype(X[c]) and X[c].notna().all() and np.array_equal(X[c].to_numpy(float), y.to_numpy(float))]
    if leak:  # a copy of the label among the predictors would give a perfect, meaningless AUC
        import warnings

        warnings.warn(f"dropped column(s) identical to the label: {leak}", stacklevel=2)
        X = X.drop(columns=leak)
    for c in X.select_dtypes(include=["object"]).columns:  # e.g. DuckDB DECIMAL arriving as Python Decimal
        conv = pd.to_numeric(X[c], errors="coerce")
        if conv.notna().sum() == X[c].notna().sum():
            X[c] = conv.astype(float)
    cats = X.select_dtypes(include=["object", "category"]).columns.tolist()
    if cats:
        X = pd.get_dummies(X, columns=cats, drop_first=True)
    X = X.astype({c: float for c in X.columns if X[c].dtype == bool})
    X.columns = [str(c).replace("<", "under ").replace("[", "(").replace("]", ")") for c in X.columns]
    X = X.loc[:, ~X.isna().all()]
    X.attrs["model_duplicates_dropped"] = dropped_dups
    return X, y


# ------------------------------------------------------------------ metrics
def classification_metrics(y_true: Any, y_prob: Any, threshold: float = 0.5) -> dict[str, float]:
    """AUC, F1, sensitivity, specificity, accuracy and Brier score (rounded to 3 places) plus the unrounded ``auc_raw`` / ``f1_raw``
    and (0.36.1) ``sensitivity_raw`` / ``specificity_raw`` / ``brier_raw``, from which the printed 2-decimal tables are rounded once."""
    _sk()
    from sklearn.metrics import (accuracy_score, brier_score_loss, confusion_matrix, f1_score, recall_score, roc_auc_score)

    y, p = np.asarray(y_true).astype(int), np.asarray(y_prob, dtype=float)
    pred = (p >= threshold).astype(int)
    auc, f1 = float(roc_auc_score(y, p)), float(f1_score(y, pred, zero_division=0))
    tn, fp, _fn, _tp = confusion_matrix(y, pred, labels=[0, 1]).ravel()
    sens, spec = float(recall_score(y, pred, zero_division=0)), float(tn / (tn + fp)) if (tn + fp) else 0.0
    brier = float(brier_score_loss(y, p))
    return {
        "AUC": round(auc, 3), "F1": round(f1, 3), "Sensitivity": round(sens, 3),
        "Specificity": round(spec, 3), "Accuracy": round(float(accuracy_score(y, pred)), 3),
        "Brier": round(brier, 3), "auc_raw": auc, "f1_raw": f1, "sensitivity_raw": sens, "specificity_raw": spec, "brier_raw": brier,
    }


def bootstrap_ci(y_true: Any, y_prob: Any, *, n_bootstraps: int = 100, seed: int = 42, threshold: float = 0.5,
                 groups: Any = None) -> dict[str, tuple[float, float]]:
    """95% percentile bootstrap intervals for AUC, F1, sensitivity, specificity and Brier score.

    With ``groups`` (patient codes) whole patients are resampled instead of rows (cluster bootstrap) by weighting."""
    _sk()
    from sklearn.metrics import brier_score_loss, f1_score, recall_score, roc_auc_score

    y, p = np.asarray(y_true).astype(int), np.asarray(y_prob, dtype=float)
    rng = np.random.RandomState(seed)
    keys = ["AUC", "F1", "Sensitivity", "Specificity", "Brier"]
    vals: dict[str, list[float]] = {k: [] for k in keys}
    n = len(y)
    g = None
    if groups is not None:
        _, g = np.unique(np.asarray(groups), return_inverse=True)
    for _ in range(int(n_bootstraps)):
        if g is not None:
            w = np.bincount(rng.randint(0, g.max() + 1, g.max() + 1), minlength=g.max() + 1)[g].astype(float)
            idx, sw = np.arange(n), w
        else:
            idx, sw = rng.randint(0, n, n), None
        yy, pp = y[idx], p[idx]
        if len(np.unique(yy[(sw > 0) if sw is not None else slice(None)])) < 2:
            continue
        pred = (pp >= threshold).astype(int)
        neg = yy == 0
        wn = sw if sw is not None else np.ones(len(yy))
        vals["AUC"].append(roc_auc_score(yy, pp, sample_weight=sw))
        vals["F1"].append(f1_score(yy, pred, zero_division=0, sample_weight=sw))
        vals["Sensitivity"].append(recall_score(yy, pred, zero_division=0, sample_weight=sw))
        denom = float(wn[neg].sum())
        vals["Specificity"].append(float(wn[neg & (pred == 0)].sum() / denom) if denom else 0.0)
        vals["Brier"].append(brier_score_loss(yy, pp, sample_weight=sw))
    return {k: ((round(float(np.percentile(v, 2.5)), 3), round(float(np.percentile(v, 97.5)), 3)) if v else (0.0, 0.0))
            for k, v in vals.items()}


# ------------------------------------------------------------------ shared folds and deep-model reporting
def study_folds(y: Any, *, n_splits: int = 5, groups: Any = None, random_state: int = 42) -> list[tuple[np.ndarray, np.ndarray]]:
    """The cross-validation folds :func:`oof_predictions` / :func:`tune_models` use, as ``[(train_idx, validation_idx), ...]``.

    Hand the same list to a deep-learning run (and to ``oof_predictions(splits=...)``) so every model is scored on identical
    validation stays. ``groups`` (patient ids) keeps a patient's rows in one fold."""
    _sk()
    from sklearn.model_selection import StratifiedGroupKFold, StratifiedKFold

    yv = np.asarray(y).astype(int)
    X = np.zeros((len(yv), 1))
    it = (StratifiedGroupKFold(n_splits=n_splits, shuffle=True, random_state=random_state).split(X, yv, groups) if groups is not None
          else StratifiedKFold(n_splits=n_splits, shuffle=True, random_state=random_state).split(X, yv))
    return [(tr, va) for tr, va in it]


def balanced_training_indices(y_train: Any, *, random_state: int = 42) -> np.ndarray:
    """Row positions (into ``y_train``) of the 50/50 training sample: every majority row plus the minority class upsampled with
    replacement to the same size. The sampling :func:`oof_predictions` applies to each training fold, for a deep model to reuse."""
    _sk()
    from sklearn.utils import resample

    ytr = np.asarray(y_train).astype(int)
    pos, neg = np.flatnonzero(ytr == 1), np.flatnonzero(ytr == 0)
    minority, majority = (pos, neg) if len(pos) <= len(neg) else (neg, pos)
    return np.concatenate([majority, resample(minority, replace=True, n_samples=len(majority), random_state=random_state)])


def performance_from_predictions(y: Any, prob: Any, *, model_name: str = "Deep model", n_bootstraps: int = 100, threshold: float = 0.5,
                                 groups: Any = None, random_state: int = 42) -> pd.DataFrame:
    """One row in the layout of the ``Model_Performance`` table (AUC-ROC with 95% bootstrap CI, sensitivity, specificity, F1, Brier)
    from out-of-fold (or held-out) probabilities of any model, for example a neural network trained on :func:`study_folds` folds.
    Concatenate it with ``build_study_tables(...)['tables']['Model_Performance']`` to put the deep model in the same table."""
    m = classification_metrics(y, prob, threshold)
    ci = bootstrap_ci(y, prob, n_bootstraps=n_bootstraps, seed=random_state, threshold=threshold, groups=groups)
    return pd.DataFrame([{"Model": model_name, "AUC-ROC (95% CI)": f"{_fmt(m['AUC'])} ({_fmt(ci['AUC'][0])}–{_fmt(ci['AUC'][1])})",
                          "Sensitivity": _fmt(m["Sensitivity"]), "Specificity": _fmt(m["Specificity"]), "F1": _fmt(m["F1"]), "Brier": _fmt(m["Brier"])}])


# ------------------------------------------------------------------ out-of-fold predictions
def oof_predictions(model_factory: Callable[[], Any], X: pd.DataFrame, y: pd.Series | np.ndarray, *, n_splits: int = 5,
                    scale: bool = False, balanced: bool = True, groups: Any = None, random_state: int = 42,
                    splits: Sequence[tuple[np.ndarray, np.ndarray]] | None = None) -> np.ndarray:
    """Out-of-fold probabilities. Imputation (median), scaling and the 50/50 upsampling of the minority class are fitted on
    each training fold only; validation folds keep their natural distribution. ``groups`` keeps a patient's rows in one fold."""
    _sk()
    from sklearn.impute import SimpleImputer
    from sklearn.model_selection import StratifiedGroupKFold, StratifiedKFold
    from sklearn.preprocessing import StandardScaler
    from sklearn.utils import resample

    yv = np.asarray(y).astype(int)
    if splits is None:
        splits = (StratifiedGroupKFold(n_splits=n_splits, shuffle=True, random_state=random_state).split(X, yv, groups)
                  if groups is not None else
                  StratifiedKFold(n_splits=n_splits, shuffle=True, random_state=random_state).split(X, yv))
    out = np.zeros(len(yv))
    for tr, va in splits:
        Xtr, ytr = X.iloc[tr], yv[tr]
        if balanced:
            keep = balanced_training_indices(ytr, random_state=random_state)
            Xtr, ytr = Xtr.iloc[keep], ytr[keep]
        imp = SimpleImputer(strategy="median", keep_empty_features=True)
        A, B = imp.fit_transform(Xtr), imp.transform(X.iloc[va])
        if scale:
            sc = StandardScaler()
            A, B = sc.fit_transform(A), sc.transform(B)
        m = model_factory()
        m.fit(A, ytr)
        out[va] = m.predict_proba(B)[:, 1]
    return out


# ------------------------------------------------------------------ model grid and tuning
def default_model_grid(random_state: int = 42, n_jobs: int = -1) -> dict[str, tuple[bool, list[tuple[str, Callable[[], Any]]]]]:
    """``{model: (needs_scaling, [(label, factory), ...])}``; the first configuration of each model is the fixed benchmark.

    XGBoost is left out when the package is not installed."""
    _sk()
    from sklearn.ensemble import HistGradientBoostingClassifier, RandomForestClassifier
    from sklearn.linear_model import LogisticRegression

    def lr(C):
        return lambda: LogisticRegression(C=C, max_iter=500, random_state=random_state)

    def rf(depth, leaf=1):
        return lambda: RandomForestClassifier(n_estimators=100, max_depth=depth, min_samples_split=10, min_samples_leaf=leaf,
                                              n_jobs=n_jobs, random_state=random_state)

    def hgb(it, lrate, depth):
        return lambda: HistGradientBoostingClassifier(max_iter=it, learning_rate=lrate, max_depth=depth, l2_regularization=1.0,
                                                      random_state=random_state)

    grid: dict[str, tuple[bool, list[tuple[str, Callable[[], Any]]]]] = {
        "Logistic Regression": (True, [("C=1 (benchmark)", lr(1.0)), ("C=0.01", lr(0.01)), ("C=0.1", lr(0.1)), ("C=10", lr(10.0))]),
        "Random Forest": (False, [("depth 12 (benchmark)", rf(12)), ("depth 8", rf(8)), ("depth 16", rf(16))]),
        "HistGBM": (False, [("100 iter, lr 0.1, depth 6 (benchmark)", hgb(100, 0.1, 6)), ("300 iter, lr 0.05, depth 6", hgb(300, 0.05, 6)),
                            ("300 iter, lr 0.1, depth 4", hgb(300, 0.1, 4))]),
    }
    try:
        import xgboost as xgb

        def xg(n, lrate, depth):
            return lambda: xgb.XGBClassifier(n_estimators=n, max_depth=depth, learning_rate=lrate, tree_method="hist", subsample=0.8,
                                             colsample_bytree=0.8, eval_metric="logloss", random_state=random_state, n_jobs=n_jobs)
        grid["XGBoost"] = (False, [("100 trees, lr 0.1, depth 6 (benchmark)", xg(100, 0.1, 6)),
                                   ("300 trees, lr 0.05, depth 6", xg(300, 0.05, 6)), ("300 trees, lr 0.1, depth 4", xg(300, 0.1, 4))])
    except ImportError:
        pass
    return grid


_MODEL_ORDER = ("HistGBM", "XGBoost", "Random Forest", "Logistic Regression")


def _fmt(v: float) -> str:
    return f"{v:.3f}"


def _fmt_raw(v: float) -> str:
    """An estimate with 6 places, so the 2-decimal printed table rounds it once (0.36.1)."""
    return f"{v:.6f}"


def tune_models(X: pd.DataFrame, y: pd.Series | np.ndarray, *, grid: Mapping[str, Any] | None = None, n_splits: int = 5,
                balanced: bool = True, groups: Any = None, n_bootstraps: int = 100, random_state: int = 42,
                keep_oof: bool = False) -> dict[str, Any]:
    """Scores every configuration OOF, then compares the benchmark configuration with the one chosen by AUC-ROC and by F1.

    Returns a dict with ``tuning_table`` (Model, Selection, metrics), ``performance_table`` (the F1-tuned model per
    algorithm with AUC 95% CI), ``all_configs`` (every configuration), ``summary`` (selected labels per model) and, if
    ``keep_oof``, ``oof`` (``{(model, config): probabilities}``; row-level, so not for sharing).

    The selection and the reported metrics use the same OOF predictions (not nested), so tuned rows are slightly optimistic."""
    _sk()
    from sklearn.model_selection import StratifiedGroupKFold, StratifiedKFold

    grid = dict(grid) if grid is not None else default_model_grid(random_state)
    yv = np.asarray(y).astype(int)
    splits = study_folds(yv, n_splits=n_splits, groups=groups, random_state=random_state)
    all_rows: list[dict[str, Any]] = []
    tuning_rows: list[dict[str, Any]] = []
    perf_rows: list[dict[str, Any]] = []
    summary: dict[str, Any] = {}
    oof_keep: dict[tuple[str, str], np.ndarray] = {}
    for name in [m for m in _MODEL_ORDER if m in grid] + [m for m in grid if m not in _MODEL_ORDER]:
        scale, cfgs = grid[name]
        scored = []
        for label, factory in cfgs:
            p = oof_predictions(factory, X, yv, scale=scale, balanced=balanced, splits=splits, random_state=random_state)
            m = classification_metrics(yv, p)
            scored.append((label, m, p))
            all_rows.append({"Model": name, "Configuration": label, **{k: v for k, v in m.items()}})
            if keep_oof:
                oof_keep[(name, label)] = p
        fixed = scored[0]
        by_auc = max(scored, key=lambda s: s[1]["auc_raw"])
        by_f1 = max(scored, key=lambda s: s[1]["f1_raw"])
        summary[name] = {"fixed": fixed[0], "best_by_auc": by_auc[0], "best_by_f1": by_f1[0], "same": by_auc[0] == by_f1[0],
                         "n_configs": len(scored)}
        for how, (label, m, _p) in (("Fixed baseline", fixed), ("Tuned for AUC-ROC", by_auc), ("Tuned for F1", by_f1)):
            tuning_rows.append({"Model": name, "Selection": how, "Configuration": label.replace(" (benchmark)", ""),
                                "AUC-ROC": _fmt(m["AUC"]), "Sensitivity": _fmt(m["Sensitivity"]), "Specificity": _fmt(m["Specificity"]),
                                "F1": _fmt(m["F1"]), "Brier": _fmt(m["Brier"])})
        ci = bootstrap_ci(yv, by_f1[2], n_bootstraps=n_bootstraps, seed=random_state, groups=groups)
        m = by_f1[1]
        # Table 2 carries the unrounded estimates, so the manuscript rounds each once (C22: the Random Forest F1 0.3054 went through
        # 0.305 and printed 0.30 while Table S4 printed 0.31)
        raw = lambda k: _fmt_raw(m.get(f"{k.lower()}_raw", m[k]))  # noqa: E731
        perf_rows.append({"Model": name, "AUC-ROC (95% CI)": f"{raw('AUC')} ({_fmt_raw(ci['AUC'][0])}–{_fmt_raw(ci['AUC'][1])})",
                          "Sensitivity": raw("Sensitivity"), "Specificity": raw("Specificity"), "F1": raw("F1"), "Brier": raw("Brier")})
    out = {"tuning_table": pd.DataFrame(tuning_rows), "performance_table": pd.DataFrame(perf_rows),
           "all_configs": pd.DataFrame(all_rows), "summary": summary}
    if keep_oof:
        out["oof"] = oof_keep
    return out


# ------------------------------------------------------------------ stay type, draws, seeds
def stay_type_auc(y: Any, prob: Any, is_first: Any, *, model_name: str = "HistGBM", min_cell: int | None = 11) -> pd.DataFrame:
    """AUC-ROC (and readmission rate) separately for index stays that were the patient's first admission and for later ones.

    ``is_first`` is a boolean per row (for example ``stay_rank == 1`` or ``prior_ip_count == 0``). A subset with fewer than
    ``min_cell`` stays, or a single outcome class, gets a blank AUC and rate."""
    from sklearn.metrics import roc_auc_score

    yv, p, first = np.asarray(y).astype(int), np.asarray(prob, dtype=float), np.asarray(is_first).astype(bool)
    rows = []
    for label, m in (("Drawn stay was patient's first admission", first), ("Drawn stay was a later admission", ~first)):
        n = int(m.sum())
        small = min_cell is not None and 0 < n < min_cell
        ok = n > 0 and not small and len(np.unique(yv[m])) == 2
        rows.append({"Subset": label, "Stays": ("<" + str(min_cell)) if small else n, "Share": (n / len(yv)) if not small and len(yv) else np.nan,
                     "Readmit rate": float(yv[m].mean()) if ok else np.nan, f"{model_name} AUC": float(roc_auc_score(yv[m], p[m])) if ok else np.nan})
    return pd.DataFrame(rows)


def random_stay_draw(df: pd.DataFrame, seed: int, *, site_col: str = "site_source", person_col: str = "person_id",
                     visit_col: str = "visit_occurrence_id") -> pd.DataFrame:
    """One stay per patient chosen by a seeded uniform draw (``numpy.random.default_rng(seed)``), deterministic for the data and seed.

    Rows are sorted by site, person and visit first, so the result does not depend on input order. Patients are
    ``site:person`` pairs. (The in-database equivalent is ``define_study_cohort(sample_stay_rule="random", random_seed=)``,
    which uses a different, MD5-based rule; the two draws are both valid but not identical.)"""
    d = df.sort_values([site_col, person_col, visit_col], kind="mergesort").reset_index(drop=True)
    codes, _ = pd.factorize(d[site_col].astype(str) + ":" + d[person_col].astype(str))
    u = np.random.default_rng(seed).random(len(d))
    d = d.assign(_u=u, _g=codes)
    pick = d.loc[d.groupby("_g")["_u"].idxmin()].drop(columns=["_u", "_g"])
    return pick.sort_values([site_col, person_col], kind="mergesort").reset_index(drop=True)


def seed_sensitivity(all_stays: pd.DataFrame, seeds: Sequence[int], *, model_factory: Callable[[], Any] | None = None,
                     model_name: str = "HistGBM", label_col: str = "readmitted_30d", site_col: str = "site_source",
                     person_col: str = "person_id", visit_col: str = "visit_occurrence_id", balanced: bool = True,
                     n_splits: int = 5, random_state: int = 42) -> pd.DataFrame:
    """OOF AUC-ROC of one model on the cohort drawn with each seed: how much the random-stay choice matters.

    Returns ``Seed, Stays (= patients), Readmit rate, <model> AUC, Brier`` (one row per seed)."""
    _sk()
    from sklearn.ensemble import HistGradientBoostingClassifier
    from sklearn.metrics import brier_score_loss, roc_auc_score

    factory = model_factory or (lambda: HistGradientBoostingClassifier(max_iter=100, max_depth=6, l2_regularization=1.0, random_state=random_state))
    rows = []
    for s in seeds:
        pick = random_stay_draw(all_stays, int(s), site_col=site_col, person_col=person_col, visit_col=visit_col)
        X, y = prepare_model_matrix(pick, label_col=label_col)
        p = oof_predictions(factory, X, y, balanced=balanced, n_splits=n_splits, random_state=random_state)
        rows.append({"Seed": int(s), "Stays (= patients)": int(len(y)), "Readmit rate": round(float(y.mean()), 4),
                     f"{model_name} AUC": round(float(roc_auc_score(y, p)), 4), "Brier": round(float(brier_score_loss(y, p)), 4)})
    return pd.DataFrame(rows, columns=["Seed", "Stays (= patients)", "Readmit rate", f"{model_name} AUC", "Brier"])


def _count_word(n: int) -> str:
    words = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"]
    return words[n] if 0 <= n <= 10 else str(n)


def stay_sensitivity(all_stays: pd.DataFrame, seeds: Sequence[int] = tuple(range(1, 11)), *, model_name: str = "HistGBM",
                     model_factory: Callable[[], Any] | None = None, label_col: str = "readmitted_30d", site_col: str = "site_source",
                     person_col: str = "person_id", visit_col: str = "visit_occurrence_id", n_splits: int = 5,
                     random_state: int = 42) -> tuple[pd.DataFrame, dict[str, Any]]:
    """The two sensitivity analyses of the random-stay design (0.35.0, issue 106; the Nov 11 deliverable reported both):
    (i) the one-stay-per-patient draw repeated with each of ``seeds`` (:func:`seed_sensitivity`), and (ii) every eligible stay
    scored, with a patient's stays kept in one fold (patient-grouped cross-validation, 50/50 balanced training as the primary
    models). ``all_stays`` holds every eligible stay with its features and ``label_col``.

    Returns ``(table, summary)``: one row per seed plus an "All eligible stays" row (stays, readmission rate, AUC-ROC, Brier), and
    the values the manuscript template prints under ``sensitivity`` (no per-site value)."""
    _sk()
    from sklearn.ensemble import HistGradientBoostingClassifier
    from sklearn.metrics import brier_score_loss, roc_auc_score

    factory = model_factory or (lambda: HistGradientBoostingClassifier(max_iter=100, max_depth=6, l2_regularization=1.0, random_state=random_state))
    seeds = [int(x) for x in seeds]
    col = f"{model_name} AUC"
    tab = seed_sensitivity(all_stays, seeds, model_factory=factory, model_name=model_name, label_col=label_col, site_col=site_col,
                           person_col=person_col, visit_col=visit_col, n_splits=n_splits, random_state=random_state)
    d = all_stays.sort_values([site_col, person_col, visit_col], kind="mergesort").reset_index(drop=True)
    groups, _ = pd.factorize(d[site_col].astype(str) + ":" + d[person_col].astype(str))
    X, y = prepare_model_matrix(d, label_col=label_col)
    p = oof_predictions(factory, X, y, balanced=True, groups=groups, n_splits=n_splits, random_state=random_state)
    auc_all, brier_all, prev = float(roc_auc_score(y, p)), float(brier_score_loss(y, p)), float(y.mean())
    tab = pd.concat([tab.rename(columns={"Stays (= patients)": "Stays"}).assign(Analysis=lambda t: "Random draw, seed " + t["Seed"].astype(str))
                     if len(tab) else pd.DataFrame(columns=["Analysis", "Seed", "Stays", "Readmit rate", col, "Brier"]),
                     pd.DataFrame([{"Analysis": "All eligible stays (patient-grouped folds)", "Seed": None, "Stays": int(len(y)),
                                    "Readmit rate": round(prev, 4), col: round(auc_all, 4), "Brier": round(brier_all, 4)}])],
                    ignore_index=True)[["Analysis", "Seed", "Stays", "Readmit rate", col, "Brier"]]
    aucs = tab.loc[tab["Seed"].notna(), col].astype(float)
    summary = {"model": model_name, "seeds": seeds, "n_seeds": len(seeds), "n_seeds_word": _count_word(len(seeds)),
               "n_further_seeds_word": _count_word(len(seeds)),
               "seed_auc_range": [round(float(aucs.min()), 4), round(float(aucs.max()), 4)] if len(aucs) else None,
               "all_stays_n": int(len(y)), "all_stays_patients": int(groups.max() + 1) if len(groups) else 0,
               "all_stays_prevalence": round(prev, 4), "all_stays_rate_pct": round(100 * prev, 2),
               "all_stays_auc": round(auc_all, 4), "all_stays_auc_text": f"an AUC-ROC of {auc_all:.2f} ({model_name})",
               "all_stays_brier": round(brier_all, 4), "all_stays_brier_text": f"{brier_all:.2f} ({model_name})"}
    return tab, summary


# ------------------------------------------------------------------ descriptive tables
# composite scores and duplicates are collinear with the columns they summarise, which makes odds ratios unstable
LR_DROP_COLUMNS = ("elix_total_conditions", "elix_van_walraven_score", "elix_pre_index_conditions_count", "los_days", "lab_hemoglobin_last",
                   "lab_hematocrit_last")

def los_by_site(df: pd.DataFrame, *, site_col: str = "site_anon", los_col: str = "index_los_days",
                label_col: str = "readmitted_30d", min_cell: int | None = 11) -> pd.DataFrame:
    """Length of stay (days) by site and overall: mean ± SD, median [IQR] for all, readmitted and not, with Welch t and Mann-Whitney p.

    A site (or outcome group) with fewer than ``min_cell`` stays is reported with its count blanked as ``<min_cell``
    and no statistics."""
    from scipy import stats

    def p_text(p):  # a test with no variation in a group has no p-value: shown as a dash, never as "nan"
        return "—" if not np.isfinite(p) else "<0.001" if p < 0.001 else f"{p:.3f}"

    def ms(s):  # one decimal, as Table 1 (0.35.1; C20 printed 5.28 ± 6.81 here and 5.3 ± 6.8 there)
        return f"{s.mean():.1f} ± {s.std():.1f}"

    def md(s):
        return f"{s.median():.1f} [{s.quantile(.25):.1f}–{s.quantile(.75):.1f}]"

    cols = ["Health System", "Total Cohort (N)", "Readmitted (N)", "Non-Readmitted (N)", "Readmission Rate (%)", "Overall Mean ± SD (days)",
            "Readmitted Mean ± SD (days)", "Non-Readmitted Mean ± SD (days)", "Overall Median [IQR] (days)", "Readmitted Median [IQR] (days)",
            "Non-Readmitted Median [IQR] (days)", "Readmitted Max (days)", "Non-Readmitted Max (days)", "Two-Sample T-Test P-Value",
            "Mann-Whitney U Test P-Value"]
    groups = [(str(s), df[df[site_col] == s]) for s in sorted(df[site_col].dropna().unique())] + [("All Sites Combined", df)]
    rows = []
    for name, d in groups:
        y = d[label_col].astype(bool)
        a, b = d.loc[y, los_col].dropna(), d.loc[~y, los_col].dropna()
        if min_cell is not None and (len(d) < min_cell or len(a) < min_cell or len(b) < min_cell):
            rows.append([name, f"<{min_cell}" if len(d) < min_cell else len(d)] + [""] * (len(cols) - 2))
            continue
        allv = d[los_col].dropna()
        rows.append([name, len(d), int(y.sum()), int((~y).sum()), f"{100 * y.mean():.1f}%", ms(allv), ms(a), ms(b), md(allv), md(a), md(b),
                     a.max(), b.max(), p_text(stats.ttest_ind(a, b, equal_var=False).pvalue), p_text(stats.mannwhitneyu(a, b).pvalue)])
    return pd.DataFrame(rows, columns=cols)


def index_stay_dates(df: pd.DataFrame, *, admit_col: str = "admit_date", discharge_col: str = "discharge_date",
                     site_col: str = "site_anon", window_start: str | None = None, window_end: str | None = None) -> dict[str, Any]:
    """Observed first/last admission and last discharge dates, overall and by site, plus counts outside an optional window.

    Use it to state in the Methods exactly which dates the analytic cohort covers (a stay admitted on the last day of the
    window is discharged later, so the last discharge date is after the window end)."""
    a, d = pd.to_datetime(df[admit_col]), pd.to_datetime(df[discharge_col])

    def block(mask):
        return {"n": int(mask.sum()), "admit_first": str(a[mask].min().date()), "admit_last": str(a[mask].max().date()),
                "discharge_last": str(d[mask].max().date())}

    out = block(pd.Series(True, index=df.index))
    out["sites"] = {str(s): block(df[site_col] == s) for s in sorted(df[site_col].dropna().unique())}
    if window_end:
        out["discharged_after_window_end"] = int((d > pd.Timestamp(window_end)).sum())
    if window_start:
        out["admitted_before_window_start"] = int((a < pd.Timestamp(window_start)).sum())
    return out


# ------------------------------------------------------------------ workbook
def export_workbook(sheets: Sequence[tuple[str, str, pd.DataFrame]], path: str | Path, *, title: str = "Study tables",
                    subtitle: str = "", manifest_sheet: str = "Manifest", byline: str | None = None,
                    manifest_headers: Sequence[str] = ("Sheet", "Caption", "Rows"),
                    describe: Callable[[str], str] | None = None, number_formats: Mapping[str, str] | None = None) -> Path:
    """Writes ``[(sheet_name, caption, table), ...]`` to one formatted .xlsx with a manifest sheet listing each table.

    The manifest sheet (named ``manifest_sheet``) has the title, the subtitle, then, when ``byline`` is not ``None``, a byline row
    (an empty string leaves that row blank) and the table index one row lower. ``manifest_headers`` names the index columns (sheet,
    caption, rows); ``describe(caption)``, when given, fills a fourth column (its header is ``manifest_headers[3]``).
    ``number_formats`` maps a sheet name to an Excel number format (``"0.00"``) for its metric columns (a column with a non-whole
    number; every number in it, so an exact 0.0 shows as 0.00 too, and count columns stay as they are), so Excel shows 0.6 as 0.60, as
    the printed table does (C20 Table 5). Sheet names are truncated to Excel's 31 characters. Requires openpyxl (``pip install openpyxl``)."""
    try:
        import openpyxl
        from openpyxl.styles import Alignment, Font, PatternFill
        from openpyxl.utils import get_column_letter
    except ImportError as exc:  # pragma: no cover
        raise ImportError("openpyxl is required for export_workbook: pip install openpyxl") from exc
    wb = openpyxl.Workbook()
    ws0 = wb.active
    ws0.title = manifest_sheet[:31]
    head_fill, head_font = PatternFill("solid", start_color="1F4E79", end_color="1F4E79"), Font(bold=True, color="FFFFFF")
    ws0["A1"], ws0["A1"].font = title, Font(bold=True, size=14, color="1F4E79")
    if subtitle:
        ws0["A2"], ws0["A2"].font = subtitle, Font(color="595959")
    head_row = 4
    if byline is not None:
        if byline:
            ws0["A3"], ws0["A3"].font = byline, Font(size=10, color="595959")
        head_row = 5
    headers = list(manifest_headers)[:4 if describe else 3]
    if describe and len(headers) < 4:
        headers.append("Description")
    for j, h in enumerate(headers, 1):
        c = ws0.cell(row=head_row, column=j, value=h)
        c.fill, c.font = head_fill, head_font
    used: set[str] = set()
    for i, (name, caption, table) in enumerate(sheets, head_row + 1):
        sheet = name[:31]
        k = 1
        while sheet in used:
            sheet = f"{name[:28]}_{k}"
            k += 1
        used.add(sheet)
        ws = wb.create_sheet(sheet)
        fmt_ = (number_formats or {}).get(name)
        metric_cols = ({j for j, col in enumerate(table.columns, 1) if not str(col).endswith("_raw")  # unrounded values keep their places
                        and any(isinstance(v, (float, np.floating)) and np.isfinite(v) and not float(v).is_integer() for v in table[col])}
                       if fmt_ else set())
        ws["A1"], ws["A1"].font = caption, Font(bold=True, color="1F4E79")
        for j, col in enumerate(table.columns, 1):
            c = ws.cell(row=3, column=j, value=str(col))
            c.fill, c.font, c.alignment = head_fill, head_font, Alignment(wrap_text=True, vertical="center")
        for r, row in enumerate(table.itertuples(index=False), 4):
            for j, v in enumerate(row, 1):
                c = ws.cell(row=r, column=j, value=None if (isinstance(v, float) and np.isnan(v)) else (v.item() if hasattr(v, "item") else v))
                if j in metric_cols and isinstance(c.value, (int, float)) and not isinstance(c.value, bool):  # an int 0 too (0.35.2)
                    c.number_format = fmt_
        for j, col in enumerate(table.columns, 1):
            width = max([len(str(col))] + [len(str(v)) for v in table.iloc[:, j - 1].head(200)] + [8])
            ws.column_dimensions[get_column_letter(j)].width = min(width + 2, 60)
        ws.freeze_panes = "B4"
        ws0.cell(row=i, column=1, value=sheet)
        ws0.cell(row=i, column=2, value=caption)
        ws0.cell(row=i, column=3, value=int(len(table)))
        if describe:
            ws0.cell(row=i, column=4, value=describe(caption))
    ws0.column_dimensions["A"].width, ws0.column_dimensions["B"].width = 34, 110
    if describe:
        ws0.column_dimensions["D"].width = 36
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    wb.save(out)
    return out


# ------------------------------------------------------------------ figures
def _figure(figsize: tuple[float, float]):
    """A matplotlib Figure that does not touch pyplot's global state or need a display."""
    try:
        from matplotlib.figure import Figure
    except ImportError as exc:  # pragma: no cover
        raise ImportError("matplotlib is required for figures: pip install 'omop-duck-db[plot]'") from exc
    return Figure(figsize=figsize)


def _save(fig: Any, path: str | Path | None, dpi: int) -> None:
    if path is not None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(str(path), dpi=dpi, bbox_inches="tight")


def _renderer(fig: Any) -> Any:
    """A renderer for measuring text: the figure's own canvas, or an Agg canvas attached to it (a bare Figure has none)."""
    if not hasattr(fig.canvas, "get_renderer"):
        from matplotlib.backends.backend_agg import FigureCanvasAgg

        FigureCanvasAgg(fig)
    return fig.canvas.get_renderer()


def _excluded_text(step: str) -> str:
    """A step's exclusion text: "Excluded: did not meet <step>", or for a step named as a negation ("No in-hospital death ...",
    "Not transferred ...") the excluded condition itself, "Excluded: in-hospital death ..." (0.36.1: C22 printed double negatives)."""
    import re

    m = re.match(r"^(?:No|Not)\s+(.+)$", str(step).strip())
    return f"Excluded: {m.group(1)}" if m else f"Excluded: did not meet {step}"


def plot_cohort_flowchart(attrition: pd.DataFrame, n: int, n_readmitted: int, *, path: str | Path | None = None,
                          first_box: str = "All patients with an inpatient or emergency-to-inpatient stay",
                          final_box: str = "one randomly drawn stay per patient", dpi: int = 200) -> Any:
    """Figure 1: cohort selection flowchart from an attrition table, with the analytic cohort and outcome split at the bottom.

    ``attrition`` needs ``step_name``, ``subjects_retained`` and ``subjects_dropped`` (the shape of
    :func:`omop_etl.consort.consort_from_counts` / ``pool_consort_tables``, summed over sites); the first row is the source
    population. An optional ``excluded_label`` column replaces the exclusion text of a step (default ``"Excluded: did not meet <step>"``), and an optional
    ``excluded_shown`` column set to False draws a step without its exclusion arrow, and steps with ``into_final`` True (the last rows;
    the random draw of one stay per patient) get no box: their exclusions branch off the arrow into the analytic cohort box.
    ``n`` is the analytic cohort size and ``n_readmitted`` its events. Returns the matplotlib Figure.

    Layout (since 0.33.0) follows the usual journal cohort figure (e.g. McCoy et al., JGIM 2017): the boxes form one column joined
    by down arrows, and each exclusion is a horizontal arrow that branches off the middle of the down arrow into the step it
    belongs to, with its text to the right. Since 0.33.1 every text is wrapped to the width it has, measured in the rendered font,
    and each box is as tall as its wrapped text and each gap as tall as its exclusion text, so no text leaves its box or runs
    into the next step however long the step names are (:func:`flowchart_overlaps` checks this)."""
    from matplotlib.patches import FancyArrowPatch, Rectangle

    for c in ("step_name", "subjects_retained", "subjects_dropped"):
        if c not in attrition:
            raise ValueError(f"attrition needs a {c!r} column.")
    if n <= 0 or not 0 <= n_readmitted <= n:
        raise ValueError("n must be positive and 0 <= n_readmitted <= n.")
    labels = attrition["excluded_label"] if "excluded_label" in attrition else pd.Series([None] * len(attrition), index=attrition.index)
    steps = [(str(r.step_name), int(r.subjects_retained), int(r.subjects_dropped)) for r in attrition.itertuples()]
    excluded = [str(x) if isinstance(x, str) and x.strip() else None for x in labels]
    shown = [bool(x) for x in attrition["excluded_shown"]] if "excluded_shown" in attrition else [True] * len(attrition)
    # steps marked into_final (the random draw of one stay per patient) get no box of their own: their exclusions branch off the
    # down arrow into the analytic cohort box, so the figure has one random-stay box (Kyle, 2026-11-23)
    final = [bool(x) for x in attrition["into_final"]] if "into_final" in attrition else [False] * len(attrition)
    if any(final) and not all(final[final.index(True):]):
        raise ValueError("into_final steps must be the last rows of attrition.")
    final_notes = [(excluded[i] or _excluded_text(steps[i][0]), steps[i][2]) for i in range(len(steps)) if final[i] and steps[i][2] > 0]
    keep = [i for i in range(len(steps)) if not final[i]]
    steps, excluded, shown = [steps[i] for i in keep], [excluded[i] for i in keep], [shown[i] for i in keep]
    # all positions are in inches: the axes fill the figure, x runs 0..W, y runs down from 0 and the height is set at the end
    W = 9.5
    x0, x1 = 0.2, 5.1                  # main column edges
    cx = (x0 + x1) / 2                 # main column centre: the down arrows
    branch_x = 5.6                     # where an exclusion arrow ends and its text starts
    pad_x, pad_y = 0.12, 0.08          # text padding inside a box
    min_gap, min_box = 0.42, 0.40
    fig = _figure((W, 4.0))
    ax = fig.add_axes((0, 0, 1, 1))
    ax.axis("off")
    ax.set_xlim(0, W)
    renderer = _renderer(fig)

    def style(fs: float, bold: bool = False, italic: bool = False) -> dict[str, Any]:
        return {"fontsize": fs, "fontweight": "bold" if bold else "normal", "fontstyle": "italic" if italic else "normal"}

    def measure(text: str, st: Mapping[str, Any]) -> tuple[float, float]:
        t = ax.text(0, 0, text, **st)
        bb = t.get_window_extent(renderer)
        t.remove()
        return bb.width / fig.dpi, bb.height / fig.dpi

    def wrap(text: str, width: float, st: Mapping[str, Any]) -> list[str]:
        lines: list[str] = []
        cur = ""
        for word in text.split():
            cand = f"{cur} {word}" if cur else word
            if cur and measure(cand, st)[0] > width:
                lines.append(cur)
                cur = word
            else:
                cur = cand
        return lines + [cur] if cur else lines

    def box_text(parts: Sequence[str], width: float, st: Mapping[str, Any]) -> tuple[str, float]:
        text = "\n".join(line for part in parts for line in wrap(part, width - 2 * pad_x, st))
        return text, max(min_box, measure(text, st)[1] + 2 * pad_y)

    def box(xa: float, xb: float, top: float, text: str, h: float, st: Mapping[str, Any]) -> float:
        ax.add_patch(Rectangle((xa, top - h), xb - xa, h, fc="white", ec="black", lw=1.3))
        ax.text((xa + xb) / 2, top - h / 2, text, ha="center", va="center", multialignment="center", **st)
        return top - h

    def arrow(xa: float, ya: float, xb: float, yb: float) -> None:
        ax.add_patch(FancyArrowPatch((xa, ya), (xb, yb), arrowstyle="-|>", mutation_scale=11, color="black", lw=1.1,
                                     shrinkA=0, shrinkB=0))

    main, excl, outcome = style(8.3, bold=True), style(7.6, italic=True), style(8)
    y = -0.1                           # top of the next box
    bottom = y
    for i, (name, kept, dropped) in enumerate(steps):
        dropped = dropped if shown[i] else 0
        text, h = box_text([first_box if i == 0 else name, f"P = {kept:,} {_patients(kept)}"], x1 - x0, main)
        if i > 0:
            gap = min_gap
            if dropped:
                note = "\n".join(wrap(excluded[i] or _excluded_text(name), W - branch_x - 0.15, excl) + [f"P = {dropped:,} {_patients(dropped)}"])
                gap = max(min_gap, measure(note, excl)[1] + 0.18)
                mid = bottom - gap / 2
                arrow(cx, mid, branch_x - 0.08, mid)
                ax.text(branch_x, mid, note, ha="left", va="center", **excl)
            y = bottom - gap
            arrow(cx, bottom, cx, y)   # down arrow from the box above into this one; the exclusion branches off its midpoint
        bottom = box(x0, x1, y, text, h, main)
    text, h = box_text([f"Analytic cohort: {final_box}", f"N = P = {n:,}"], x1 - x0, main)
    gap = min_gap
    if final_notes:
        note = "\n".join(line for label, k in final_notes for line in wrap(label, W - branch_x - 0.15, excl) + [f"P = {k:,} {_patients(k)}"])
        gap = max(min_gap, measure(note, excl)[1] + 0.18)
        mid = bottom - gap / 2
        arrow(cx, mid, branch_x - 0.08, mid)
        ax.text(branch_x, mid, note, ha="left", va="center", **excl)
    y = bottom - gap
    arrow(cx, bottom, cx, y)
    final_bottom = box(x0, x1, y, text, h, main)
    lx, rx = (x0 + cx - 0.1) / 2, (cx + 0.1 + x1) / 2
    left, lh = box_text(["30-day readmission", f"N = {n_readmitted:,} ({100 * n_readmitted / n:.1f}%)"], cx - 0.1 - x0, outcome)
    right, rh = box_text(["No readmission", f"N = {n - n_readmitted:,} ({100 * (n - n_readmitted) / n:.1f}%)"], x1 - cx - 0.1, outcome)
    yo = final_bottom - 0.5
    ym = (final_bottom + yo) / 2
    ax.plot([cx, cx], [final_bottom, ym], color="black", lw=1.1)
    ax.plot([lx, rx], [ym, ym], color="black", lw=1.1)
    arrow(lx, ym, lx, yo)
    arrow(rx, ym, rx, yo)
    oh = max(lh, rh)
    box(x0, cx - 0.1, yo, left, oh, outcome)
    box(cx + 0.1, x1, yo, right, oh, outcome)
    low = yo - oh - 0.1
    ax.set_ylim(low, 0)
    fig.set_size_inches(W, -low)
    _save(fig, path, dpi)
    return fig


def flowchart_overlaps(fig: Any, tol_px: float = 0.5) -> list[str]:
    """Layout problems in a flowchart Figure (:func:`plot_cohort_flowchart`): a text centred in a box that does not fit inside it,
    or a text outside the boxes (an exclusion note) that overlaps a box or another such text. Returns one line per problem;
    an empty list means every text sits where it belongs."""
    from matplotlib.patches import Rectangle

    ax = fig.axes[0]
    renderer = _renderer(fig)
    boxes = [p.get_window_extent(renderer) for p in ax.patches if isinstance(p, Rectangle)]
    free, problems = [], []
    for t in ax.texts:
        bb = t.get_window_extent(renderer)
        cxp, cyp = (bb.x0 + bb.x1) / 2, (bb.y0 + bb.y1) / 2
        home = [b for b in boxes if b.x0 <= cxp <= b.x1 and b.y0 <= cyp <= b.y1]
        label = t.get_text().split("\n")[0]
        if home:
            b = home[0]
            if bb.x0 < b.x0 - tol_px or bb.x1 > b.x1 + tol_px or bb.y0 < b.y0 - tol_px or bb.y1 > b.y1 + tol_px:
                problems.append(f"text overflows its box: {label!r}")
        else:
            if any(bb.overlaps(b) for b in boxes):
                problems.append(f"text overlaps a box: {label!r}")
            problems += [f"texts overlap: {label!r} and {o!r}" for o, ob in free if bb.overlaps(ob)]
            free.append((label, bb))
    return problems


def shap_ranking(values: Any, data: pd.DataFrame) -> pd.DataFrame:
    """Features ranked by mean |SHAP| with ``direction`` = sign of the correlation between feature value and SHAP value
    (+1 higher values raise risk, -1 lower, 0 undefined or flat). Aggregate: one row per feature."""
    sv = np.asarray(values, dtype=float)
    rows = []
    for j, col in enumerate(data.columns):
        a, b = data[col].to_numpy(dtype=float), sv[:, j]
        rows.append((col, float(np.abs(b).mean()), float(np.sign(np.corrcoef(a, b)[0, 1])) if np.std(a) > 0 and np.std(b) > 0 else 0.0))
    return pd.DataFrame(rows, columns=["feature", "mean_abs_shap", "direction"]).assign(
        mean_abs_shap=lambda d: d["mean_abs_shap"].round(4)).sort_values("mean_abs_shap", ascending=False).reset_index(drop=True)


def _positive_class(sv: Any) -> np.ndarray:
    if isinstance(sv, list):
        sv = sv[-1]
    sv = np.asarray(sv, dtype=float)
    return sv[:, :, -1] if sv.ndim == 3 else sv


def explain_models(X: pd.DataFrame, y: pd.Series | np.ndarray, *, grid: Mapping[str, Any] | None = None,
                   models: Sequence[str] = ("Logistic Regression", "Random Forest", "HistGBM", "XGBoost"), sample_n: int = 2000,
                   n_splits: int = 5, balanced: bool = True, groups: Any = None, random_state: int = 42) -> dict[str, dict[str, Any]]:
    """SHAP values per model, following the benchmark's protocol: each model (its first, benchmark configuration) is trained on
    the balanced training part of the **last** cross-validation fold and explains ``sample_n`` randomly sampled patients.

    Returns ``{model: {"values": (n, p) array, "data": imputed feature DataFrame, "table": shap_ranking}}``. Logistic regression
    uses the exact linear SHAP (``coef * (x - mean)`` in the scaled space) and XGBoost its exact tree contributions, so neither
    needs the ``shap`` package; random forest and HistGBM use ``shap.TreeExplainer`` (``pip install shap``) and are skipped,
    with a warning, when it is missing. The per-patient values are row-level: keep them local, publish only ``table`` or the figure."""
    _sk()
    import warnings

    from sklearn.impute import SimpleImputer
    from sklearn.model_selection import StratifiedGroupKFold, StratifiedKFold
    from sklearn.preprocessing import StandardScaler
    from sklearn.utils import resample

    grid = dict(grid) if grid is not None else default_model_grid(random_state)
    yv = np.asarray(y).astype(int)
    splits = list(StratifiedGroupKFold(n_splits=n_splits, shuffle=True, random_state=random_state).split(X, yv, groups)
                  if groups is not None else StratifiedKFold(n_splits=n_splits, shuffle=True, random_state=random_state).split(X, yv))
    tr, _va = splits[-1]
    Xtr, ytr = X.iloc[tr], yv[tr]
    if balanced:
        pos, neg = np.flatnonzero(ytr == 1), np.flatnonzero(ytr == 0)
        minority, majority = (pos, neg) if len(pos) <= len(neg) else (neg, pos)
        keep = np.concatenate([majority, resample(minority, replace=True, n_samples=len(majority), random_state=random_state)])
        Xtr, ytr = Xtr.iloc[keep], ytr[keep]
    imp = SimpleImputer(strategy="median", keep_empty_features=True)
    A = imp.fit_transform(Xtr)
    full = pd.DataFrame(imp.transform(X), columns=X.columns)
    sample = np.sort(np.random.RandomState(random_state).choice(len(full), size=min(int(sample_n), len(full)), replace=False))
    data = full.iloc[sample].reset_index(drop=True)
    scaler = StandardScaler().fit(A)
    out: dict[str, dict[str, Any]] = {}
    for name in models:
        if name not in grid:
            warnings.warn(f"{name!r} is not in the model grid; skipped.")
            continue
        need_scale, cfgs = grid[name]
        model = cfgs[0][1]()
        model.fit(scaler.transform(A) if need_scale else A, ytr)
        if name == "Logistic Regression":
            xs = scaler.transform(data.to_numpy())
            vals = model.coef_.ravel() * (xs - scaler.transform(A).mean(axis=0))
        elif name == "XGBoost":
            import xgboost as xgb
            vals = model.get_booster().predict(xgb.DMatrix(data.to_numpy(), feature_names=list(X.columns)), pred_contribs=True)[:, :-1]
        else:
            try:
                import shap
            except ImportError:
                warnings.warn(f"{name}: the 'shap' package is not installed (pip install shap); skipped.")
                continue
            vals = _positive_class(shap.TreeExplainer(model).shap_values(data.to_numpy(), check_additivity=False))
        out[name] = {"values": np.asarray(vals, dtype=float), "data": data, "table": shap_ranking(vals, data)}
    return out


def _violin_profile(x: np.ndarray, rank: np.ndarray, grid: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Gaussian-smoothed density of ``x`` on ``grid`` and, at each grid point, the density-weighted mean of ``rank`` (the colour)."""
    if len(x) == 0:
        return np.zeros(len(grid)), np.full(len(grid), 0.5)
    sd = float(np.std(x))
    bw = 1.06 * (sd if sd > 0 else (grid[-1] - grid[0]) / 50) * len(x) ** (-1 / 5)
    bw = max(bw, (grid[-1] - grid[0]) / 200)
    if len(x) > 5000:  # the profile of a large sample is the same from a binned one; keeps the plot fast
        edges = np.linspace(grid[0], grid[-1], 801)
        idx = np.clip(np.digitize(x, edges) - 1, 0, 799)
        w = np.bincount(idx, minlength=800).astype(float)
        wr = np.bincount(idx, weights=rank, minlength=800)
        centers = (edges[:-1] + edges[1:]) / 2
        keep = w > 0
        x, rank_w, w = centers[keep], wr[keep], w[keep]
    else:
        rank_w, w = rank.astype(float), np.ones(len(x))
    k = np.exp(-0.5 * ((grid[:, None] - x[None, :]) / bw) ** 2)
    dens = k @ w
    col = np.divide(k @ rank_w, dens, out=np.full(len(grid), 0.5), where=dens > 0)
    return dens, np.clip(col, 0, 1)


def plot_shap_beeswarm(values: Any, data: pd.DataFrame, *, max_display: int = 15, title: str | None = None, ax: Any = None,
                       path: str | Path | None = None, dpi: int = 200, seed: int = 0, labels: Callable[[str], str] | None = None,
                       kind: str = "violin") -> Any:
    """SHAP summary plot for the ``max_display`` most important features. ``kind="violin"`` (default since 0.34.0, Dr. Rubin: the
    vertical extent shows how many patients have each SHAP value) draws one violin per feature, its height the density of the
    patients' SHAP values and its colour the mean value rank of the feature among the patients at that SHAP value (blue low, red
    high), as the shap package's layered violin does; ``kind="beeswarm"`` draws one dot per patient, coloured by the feature's value
    rank. Returns the Figure (or the Axes' figure when ``ax`` is given). ``labels`` turns a column name into its axis label; the
    default is the clinical label of :func:`omop_etl.manuscript_tables.feature_label` (``labels=str`` keeps the column names).

    Drawn with matplotlib alone, so it looks the same whether or not the ``shap`` package is installed."""
    if kind not in ("violin", "beeswarm"):
        raise ValueError("kind must be 'violin' or 'beeswarm'.")
    sv = np.asarray(values, dtype=float)
    if sv.shape != data.shape:
        raise ValueError(f"values {sv.shape} and data {data.shape} must have the same shape.")
    import matplotlib
    from matplotlib import cm

    top = np.argsort(-np.abs(sv).mean(axis=0))[: int(max_display)]
    rng = np.random.default_rng(seed)
    own = ax is None
    if own:
        fig = _figure((8, 0.38 * len(top) + 1.8))
        ax = fig.subplots()
    else:
        fig = ax.figure
    cmap = matplotlib.colormaps["coolwarm"]
    lo_x, hi_x = float(np.nanmin(sv[:, top])) if len(top) else -1.0, float(np.nanmax(sv[:, top])) if len(top) else 1.0
    pad = 0.05 * (hi_x - lo_x or 1.0)
    grid = np.linspace(lo_x - pad, hi_x + pad, 121)
    for row, j in enumerate(top[::-1]):
        a = data.iloc[:, j].to_numpy(dtype=float)
        rank = pd.Series(a).rank(pct=True).to_numpy() if np.nanstd(a) > 0 else np.full(len(a), 0.5)
        if kind == "beeswarm":
            ax.scatter(sv[:, j], row + rng.uniform(-0.28, 0.28, len(a)), c=cmap(rank), s=5, linewidths=0, rasterized=True)
            continue
        x = sv[:, j]
        ok = ~np.isnan(x)
        dens, rk = _violin_profile(x[ok], np.nan_to_num(rank[ok], nan=0.5), grid)
        half = 0.42 * dens / dens.max() if dens.max() > 0 else dens
        for k in range(len(grid) - 1):
            h = max(half[k], half[k + 1])
            if h > 1e-3:
                ax.fill_between(grid[k:k + 2], row - half[k:k + 2], row + half[k:k + 2], color=cmap(rk[k]), linewidth=0)
    ax.axvline(0, color="#888888", lw=0.8)
    ax.set_yticks(range(len(top)))
    if labels is None:
        from omop_etl.manuscript_tables import feature_label as labels
    ax.set_yticklabels([labels(str(data.columns[j])) for j in top[::-1]], fontsize=8)
    ax.set_xlabel("SHAP value (impact on model output)")
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    if title:
        ax.set_title(title, loc="left", fontsize=12, fontweight="bold")
    if own:
        sm = cm.ScalarMappable(cmap=cmap)
        sm.set_array([0, 1])
        cb = fig.colorbar(sm, ax=ax, ticks=[0, 1], pad=0.02, fraction=0.03)
        cb.ax.set_yticklabels(["Low", "High"])
        cb.set_label("Feature value", fontsize=8)
        _save(fig, path, dpi)
    return fig


def plot_shap_panels(explained: Mapping[str, Mapping[str, Any]], *, top: int = 10, path: str | Path | None = None, dpi: int = 200,
                     order: Sequence[str] = ("Logistic Regression", "Random Forest", "HistGBM", "XGBoost"),
                     labels: Callable[[str], str] | None = None) -> Any:
    """The 2 x 2 composite of SHAP beeswarms, panels lettered (A)-(D) in ``order``; ``explained`` is :func:`explain_models` output."""
    names = [m for m in order if m in explained] + [m for m in explained if m not in order]
    if not names:
        raise ValueError("explained is empty.")
    rows = (len(names) + 1) // 2
    fig = _figure((18, 4.2 + 0.42 * top * rows))
    for i, name in enumerate(names):
        ax = fig.add_subplot(rows, 2, i + 1)
        plot_shap_beeswarm(explained[name]["values"], explained[name]["data"], max_display=top, ax=ax,
                           title=f"({chr(65 + i)}) {name}", labels=labels)
    fig.tight_layout(w_pad=4, h_pad=2)
    _save(fig, path, dpi)
    return fig


# ------------------------------------------------------------------ descriptive tables
def _supp(n: int, min_cell: int | None) -> Any:
    return "<%d" % min_cell if (min_cell and 0 < n < min_cell) else int(n)


def _p_text(p: float) -> str:
    return "" if p is None or not np.isfinite(p) else ("<0.001" if p < 0.001 else f"{p:.3f}")


def table_one(df: pd.DataFrame, *, label_col: str = "readmitted_30d", columns: Sequence[str] | None = None,
              id_cols: Sequence[str] = DEFAULT_ID_COLUMNS, min_cell: int | None = 11, max_levels: int = 12) -> pd.DataFrame:
    """Table 1: every column described overall and by outcome (``label_col`` 0 / 1) with a p-value.

    Numeric columns: median [Q1, Q3] (Mann-Whitney p). 0/1 columns: n (%) with the flag (chi-square p). Text / category columns:
    n (%) per level, up to ``max_levels`` levels (chi-square p). Counts between 1 and ``min_cell - 1`` show as ``<min_cell``."""
    from scipy import stats

    y = df[label_col].astype(int).to_numpy()
    cols = list(columns) if columns is not None else [c for c in df.columns if c not in {*id_cols, label_col} and not pd.api.types.is_datetime64_any_dtype(df[c])]
    n0, n1 = int((y == 0).sum()), int((y == 1).sum())
    rows: list[dict[str, Any]] = [{"Variable": "N", "Level": "", "Overall": len(df), f"{label_col}=0": n0, f"{label_col}=1": n1, "p": ""}]

    def cnt(mask: np.ndarray) -> tuple[str, str, str]:
        out = []
        for m, d in ((np.ones(len(y), bool), len(y)), (y == 0, n0), (y == 1, n1)):
            k = int((mask & m).sum())
            out.append(f"{_supp(k, min_cell)} ({100 * k / d:.1f}%)" if d else "")
        return tuple(out)  # type: ignore[return-value]

    def chi(masks: list[np.ndarray]) -> str:
        tab = np.array([[int((m & (y == 0)).sum()), int((m & (y == 1)).sum())] for m in masks])
        tab = tab[tab.sum(axis=1) > 0]
        if tab.shape[0] < 2 or (tab.sum(axis=0) == 0).any():
            return ""
        try:
            return _p_text(stats.chi2_contingency(tab)[1])
        except ValueError:
            return ""

    for c in cols:
        s = df[c]
        nn = s.dropna()
        if nn.empty:
            continue
        num = pd.to_numeric(s, errors="coerce") if s.dtype == object else s
        if pd.api.types.is_bool_dtype(s) or (pd.api.types.is_numeric_dtype(num) and set(pd.unique(num.dropna())) <= {0, 1}):
            m = (num == 1).fillna(False).to_numpy()
            a, b, c1 = cnt(m)
            rows.append({"Variable": c, "Level": "yes", "Overall": a, f"{label_col}=0": b, f"{label_col}=1": c1, "p": chi([m, ~m])})
        elif pd.api.types.is_numeric_dtype(num):
            def q(v: pd.Series) -> str:
                v = v.dropna()
                return "" if v.empty else f"{v.median():.2f} [{v.quantile(.25):.2f}, {v.quantile(.75):.2f}]"
            a0, a1 = num[y == 0].dropna(), num[y == 1].dropna()
            p = stats.mannwhitneyu(a0, a1).pvalue if len(a0) and len(a1) and num.nunique() > 1 else np.nan
            rows.append({"Variable": c, "Level": "median [Q1, Q3]", "Overall": q(num), f"{label_col}=0": q(num[y == 0]),
                         f"{label_col}=1": q(num[y == 1]), "p": _p_text(p)})
        else:
            levels = s.value_counts().index[:max_levels]
            masks = [(s == lv).fillna(False).to_numpy() for lv in levels]
            p = chi(masks)
            for lv, m in zip(levels, masks):
                a, b, c1 = cnt(m)
                rows.append({"Variable": c, "Level": str(lv), "Overall": a, f"{label_col}=0": b, f"{label_col}=1": c1, "p": p if lv == levels[0] else ""})
    return pd.DataFrame(rows)


def _newton_logit(A: np.ndarray, t: np.ndarray, *, max_iter: int = 100, ridge: float = 1e-4) -> tuple[np.ndarray, np.ndarray]:
    """Unpenalised (ridge 1e-4 for stability) logistic regression by Newton-Raphson: ``(coefficients, standard errors)``."""
    beta = np.zeros(A.shape[1])
    for _ in range(max_iter):
        p = 1 / (1 + np.exp(-np.clip(A @ beta, -30, 30)))
        W = np.clip(p * (1 - p), 1e-9, None)
        H = A.T @ (A * W[:, None]) + ridge * np.eye(A.shape[1])
        step = np.linalg.solve(H, A.T @ (t - p) - ridge * beta)
        beta = beta + step
        if np.max(np.abs(step)) < 1e-8:
            break
    return beta, np.sqrt(np.clip(np.diag(np.linalg.inv(H)), 0, None))


def logistic_regression_table(X: pd.DataFrame, y: pd.Series | np.ndarray, *, max_iter: int = 100, ridge: float = 1e-4) -> pd.DataFrame:
    """Multivariable logistic regression (no penalty, Newton-Raphson) -> odds ratios with 95% Wald CIs and p-values.

    Missing values are median imputed; 0/1 columns enter as they are (OR for the flag), other columns are standardised (OR per
    1 SD); constant columns are dropped. Fitted on the full ``X`` (not a prediction model: no hold-out)."""
    from scipy import stats

    Z = X.copy()
    Z = Z.fillna(Z.median(numeric_only=True)).loc[:, lambda d: d.nunique() > 1]
    kind = {}
    for c in Z.columns:
        if set(pd.unique(Z[c])) <= {0, 1, 0.0, 1.0}:
            kind[c] = "per flag"
        else:
            Z[c] = (Z[c] - Z[c].mean()) / Z[c].std(ddof=0)
            kind[c] = "per 1 SD"
    A = np.column_stack([np.ones(len(Z)), Z.to_numpy(float)])
    beta, se = _newton_logit(A, np.asarray(y, float), max_iter=max_iter, ridge=ridge)
    b, s = beta[1:], se[1:]
    with np.errstate(divide="ignore", invalid="ignore"):
        pv = 2 * (1 - stats.norm.cdf(np.abs(b / s)))
    return pd.DataFrame({"Variable": list(Z.columns), "Scale": [kind[c] for c in Z.columns], "OR": np.exp(b).round(3),
                         "CI_low": np.exp(b - 1.96 * s).round(3), "CI_high": np.exp(b + 1.96 * s).round(3),
                         "p": [_p_text(v) for v in pv]}).sort_values("OR", key=lambda v: (v - 1).abs(), ascending=False).reset_index(drop=True)


def missingness_table(df: pd.DataFrame, *, site_col: str | None = "site_anon", id_cols: Sequence[str] = DEFAULT_ID_COLUMNS,
                      label_col: str | None = "readmitted_30d", min_cell: int | None = 11) -> pd.DataFrame:
    """Per-column missingness: ``% missing`` overall and per site (counts below ``min_cell`` are not shown, only percentages)."""
    cols = [c for c in df.columns if c not in {*id_cols, label_col, site_col}]
    out = pd.DataFrame({"Variable": cols, "n_missing": [_supp(int(df[c].isna().sum()), min_cell) for c in cols],
                        "pct_missing": [round(100 * df[c].isna().mean(), 2) for c in cols]})
    if site_col and site_col in df:
        for site, g in df.groupby(site_col):
            out[f"pct_missing_{site}"] = [round(100 * g[c].isna().mean(), 2) for c in cols]
    return out.sort_values("pct_missing", ascending=False).reset_index(drop=True)



def _tuned_fit_predict(model: str, config: str, random_state: int) -> Callable:
    """``fit_predict(x_train, y_train, x_test)`` for one configuration of :func:`default_model_grid` with the training-median
    imputation of :func:`oof_predictions`, for leave-one-site-out scoring with the model the F1 tuning selected."""
    return study_fit_predict(model, config, random_state, allow_scaled=False)


def study_fit_predict(model: str, config: str, random_state: int = 42, *, allow_scaled: bool = True) -> Callable:
    """``fit_predict(x_train, y_train, x_test)`` for one configuration of :func:`default_model_grid` (the manuscript's models), with the
    training-median imputation and, for a scaled model (logistic regression), the standard scaling of :func:`oof_predictions`, both
    fitted on the training rows only. No class balancing here: callers such as :func:`omop_etl.challenger.fit_temporal_challenger`
    hand it the 50/50 sample already (0.47.0, the manuscript models on the temporal hold-out)."""
    from sklearn.impute import SimpleImputer
    from sklearn.preprocessing import StandardScaler

    grid = default_model_grid(random_state)
    if model not in grid:
        raise ValueError(f"no model {model!r} in the study grid; it has {list(grid)}.")
    scale, configs = grid[model]
    factories = dict(configs)
    if config not in factories:
        raise ValueError(f"{model} has no configuration {config!r}; the grid has {list(factories)}.")
    factory = factories[config]
    if scale and not allow_scaled:
        raise ValueError(f"{model} is a scaled model; only unscaled models are supported here.")

    def fit_predict(xtr, ytr, xte):
        import time

        t_fit = time.time()
        imp = SimpleImputer(strategy="median", keep_empty_features=True)
        A = imp.fit_transform(xtr)
        sc = None
        if scale:
            sc = StandardScaler()
            A = sc.fit_transform(A)
        m = factory()
        m.fit(A, ytr)
        t_score = time.time()

        def transform(x):
            b = imp.transform(x)
            return sc.transform(b) if sc is not None else b

        p = m.predict_proba(transform(xte))[:, 1]
        # 0.50.0: timing and the fitted model of the last call (TreeSHAP / linear attribution in omop_etl.run_record)
        fit_predict.timing = {"fit_seconds": round(t_score - t_fit, 3), "score_seconds": round(time.time() - t_score, 4), "n_scored": int(len(xte))}
        fit_predict.fitted = {"model": m, "transform": transform, "kind": model, "fill": np.asarray(imp.statistics_, dtype="float64"),
                              "mean": None if sc is None else sc.mean_, "scale": None if sc is None else sc.scale_}
        return p

    fit_predict.timing = fit_predict.fitted = None
    fit_predict.__name__ = f"{model}: {config}"
    return fit_predict


# ------------------------------------------------------------------ frozen benchmark (0.37.3)
#: Row keys written next to the benchmark predictions. ``site_source`` (the real site name) is never written.
BENCHMARK_ID_COLUMNS = ("person_id", "visit_occurrence_id", "site_anon")


def _sha256_bytes(b: bytes) -> str:
    import hashlib

    return hashlib.sha256(b).hexdigest()


def write_benchmark_predictions(out_dir: str | Path, df: pd.DataFrame, X: pd.DataFrame, y: pd.Series | np.ndarray, tuned: Mapping[str, Any], *,
                                prefix: str = "Study", n_splits: int = 5, random_state: int = 42, loso_predictions: pd.DataFrame | None = None,
                                loso_model: str | None = None) -> dict[str, Any]:
    """Freeze the shallow-model benchmark so later models (deep or shallow challengers) are scored on exactly the same stays and folds.

    Writes to ``out_dir`` (row-level: keep it with the other private intermediates, never share it):

    * ``<prefix>_benchmark_oof.parquet`` - one row per stay: ``row``, the :data:`BENCHMARK_ID_COLUMNS` present in ``df``, ``y``,
      ``fold`` (the validation fold of :func:`study_folds` with the same ``n_splits`` / ``random_state``) and one ``oof::<model>::<config>``
      column per configuration :func:`tune_models` scored (``tuned`` must come from ``tune_models(keep_oof=True)``).
    * ``<prefix>_benchmark_loso.parquet`` - the leave-one-site-out predictions (``site``, ``y``, ``p_raw``, ``p``...), when given.
    * ``<prefix>_benchmark_manifest.json`` - N, readmission count, ordered feature list and its SHA-256, fold settings, the selected
      configurations, package version and the SHA-256 of each parquet file.

    Returns the manifest dict."""
    if "oof" not in tuned:
        raise ValueError("tuned has no 'oof': call tune_models(..., keep_oof=True).")
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    yv = np.asarray(y).astype(int)
    if len(yv) != len(df) or len(X) != len(df):
        raise ValueError("df, X and y must have the same rows in the same order.")
    fold = np.full(len(yv), -1, dtype=np.int16)
    for k, (_tr, va) in enumerate(study_folds(yv, n_splits=n_splits, random_state=random_state)):
        fold[va] = k
    frame = pd.DataFrame({"row": np.arange(len(yv), dtype=np.int64)})
    for c in BENCHMARK_ID_COLUMNS:
        if c in df.columns:
            frame[c] = df[c].to_numpy()
    frame["y"] = yv
    frame["fold"] = fold
    for (model, config), p in tuned["oof"].items():
        frame[f"oof::{model}::{config}"] = np.asarray(p, dtype=float)
    files: dict[str, str] = {}
    f = out / f"{prefix}_benchmark_oof.parquet"
    frame.to_parquet(f, index=False)
    files[f.name] = _sha256_bytes(f.read_bytes())
    if loso_predictions is not None:
        lp = loso_predictions.drop(columns=[c for c in ("site_source",) if c in loso_predictions.columns])
        f = out / f"{prefix}_benchmark_loso.parquet"
        lp.to_parquet(f, index=False)
        files[f.name] = _sha256_bytes(f.read_bytes())
    features = [{"name": str(c), "dtype": str(X[c].dtype)} for c in X.columns]
    try:
        from omop_etl import __version__ as version
    except Exception:  # pragma: no cover - partial import during packaging
        version = "unknown"
    manifest = {"n": int(len(yv)), "n_events": int(yv.sum()), "n_features": len(features), "features": features,
                "feature_spec_sha256": _sha256_bytes(json.dumps(features, sort_keys=True).encode("utf-8")),
                "folds": {"function": "study_folds", "n_splits": int(n_splits), "random_state": int(random_state), "balanced_training": True},
                "selected": tuned.get("summary", {}), "loso_model": loso_model, "package_version": version, "files": files}
    (out / f"{prefix}_benchmark_manifest.json").write_text(json.dumps(manifest, indent=1, default=str), encoding="utf-8")
    return manifest


# ------------------------------------------------------------------ driver
def build_study_tables(df: pd.DataFrame, out_dir: str | Path, *, prefix: str = "Study", label_col: str = "readmitted_30d",
                       site_col: str = "site_anon", los_col: str = "index_los_days", first_stay_col: str | None = "prior_ip_count",
                       n_bootstraps: int = 100, loso: bool = True, workbook: bool = True, window: tuple[str, str] | None = None,
                       min_cell: int | None = 11, random_state: int = 42, attrition: pd.DataFrame | None = None,
                       figures: bool = False, shap_sample_n: int = 2000, shap_top: int = 10,
                       descriptive: bool = True, lr_drop_cols: Sequence[str] = LR_DROP_COLUMNS, extra_tables: Mapping[str, pd.DataFrame] | None = None,
                       first_box: str = "All patients with an inpatient or emergency-to-inpatient stay",
                       final_box: str = "one randomly drawn stay per patient", loso_model: str = "tuned_xgboost",
                       benchmark_dir: str | Path | None = None) -> dict[str, Any]:
    """Runs the model benchmark, tuning comparison, stay-type split, length of stay, dates and (optionally) leave-one-site-out
    on ``df`` (one row per patient) and writes ``<prefix>_*.csv`` (plus an .xlsx workbook) to ``out_dir``.

    ``first_stay_col``: a count column that is 0 when the drawn stay was the patient's first admission (``prior_ip_count``);
    ``None`` skips the stay-type table. The leave-one-site-out table uses :func:`omop_etl.transport.evaluate_loso_transport`
    (balanced training, prior-shift calibration), which is not the same estimator as an uncalibrated pooled-OOF split, so
    expect similar but not identical AUCs to a hand-built script.

    ``figures=True`` also writes ``<prefix>_Figure1_Cohort_Flowchart.png`` (needs ``attrition``), ``<prefix>_Figure_SHAP_XGBoost.png``,
    ``<prefix>_Figure_SHAP_4Panel.png`` and ``<prefix>_Table_SHAP_Top_Predictors.csv`` (SHAP is computed on ``shap_sample_n``
    patients; random forest and HistGBM panels need the ``shap`` package and are left out without it). Only the ranked table
    and the figures are written; per-patient SHAP values are not.

    ``descriptive=True`` adds ``Table1`` (:func:`table_one`), ``Logistic_Regression`` (:func:`logistic_regression_table`) and
    ``Missingness`` (:func:`missingness_table`; the regression leaves out ``lr_drop_cols``, composites such as the Van Walraven score); ``attrition`` also becomes a ``CONSORT_Attrition`` table. ``extra_tables``
    (``{name: DataFrame}``) are written as further CSVs and workbook sheets.

    ``benchmark_dir`` (0.37.3, off by default) also freezes the benchmark with :func:`write_benchmark_predictions`: row-level
    out-of-fold and leave-one-site-out predictions, fold ids and a manifest. It must not be ``out_dir`` (the shareable folder).
    No table changes.

    Returns ``{"tables": {name: DataFrame}, "files": [paths], "summary": {...}}`` (plus ``"benchmark"``, the manifest, when written)."""
    out = Path(out_dir)
    if benchmark_dir is not None and Path(benchmark_dir).resolve() == out.resolve():
        raise ValueError("benchmark_dir must not be out_dir: the benchmark files are row-level.")
    loso_preds: pd.DataFrame | None = None
    loso_label: str | None = None
    out.mkdir(parents=True, exist_ok=True)
    X, y = prepare_model_matrix(df, label_col=label_col)
    tuned = tune_models(X, y, n_bootstraps=n_bootstraps, random_state=random_state, keep_oof=True)
    tables: dict[str, pd.DataFrame] = {"Model_Performance": tuned["performance_table"], "Tuning_AUC_vs_F1": tuned["tuning_table"],
                                       "Tuning_All_Configs": tuned["all_configs"]}
    if first_stay_col and first_stay_col in df:
        best = tuned["summary"].get("HistGBM") or next(iter(tuned["summary"].values()))
        model = "HistGBM" if "HistGBM" in tuned["summary"] else next(iter(tuned["summary"]))
        tables["By_Stay_Type_AUC"] = stay_type_auc(y, tuned["oof"][(model, best["best_by_f1"])], (df[first_stay_col].to_numpy() == 0),
                                                   model_name=model, min_cell=min_cell)
    if descriptive:
        tables["Table1"] = table_one(df, label_col=label_col, min_cell=min_cell)
        tables["Logistic_Regression"] = logistic_regression_table(X.drop(columns=[c for c in lr_drop_cols if c in X.columns]), y)
        tables["Missingness"] = missingness_table(df, site_col=site_col, label_col=label_col, min_cell=min_cell)
    if attrition is not None:
        tables["CONSORT_Attrition"] = attrition.drop(columns=["excluded_label", "excluded_shown", "into_final"], errors="ignore").reset_index(drop=True)
    for k, v in (extra_tables or {}).items():
        tables[k] = v
    if los_col in df and site_col in df:
        tables["LOS_Distribution_By_Site"] = los_by_site(df, site_col=site_col, los_col=los_col, label_col=label_col, min_cell=min_cell)
    if loso and site_col in df and df[site_col].nunique() >= 2:
        from omop_etl.transport import evaluate_loso_transport

        # the prepared matrix (outcome copies, ids and dates already removed), not the raw frame: a label copy among the features
        # gave a held-out AUROC of 1.0
        feats = X.assign(**{"__y": y.to_numpy(), site_col: df[site_col].to_numpy()})
        model_type: Any = "hist_gbm"
        if loso_model == "tuned_xgboost" and "XGBoost" in tuned["summary"]:
            model_type = _tuned_fit_predict("XGBoost", tuned["summary"]["XGBoost"]["best_by_f1"], random_state)
        elif loso_model not in ("tuned_xgboost", "hist_gbm"):
            raise ValueError("loso_model must be 'tuned_xgboost' or 'hist_gbm'.")
        # the delivered Table 5 trains on the same 50/50 upsampled sample as Tables 2 to 4, whichever model scores the held-out site
        res = evaluate_loso_transport(feats, site_col=site_col, model_type=model_type, label_col="__y", n_bootstraps=n_bootstraps,
                                      random_state=random_state, keep_predictions=True, balance_method="upsample")
        loso_preds = res.predictions
        loso_label = getattr(model_type, "__name__", str(model_type))
        per = res.per_site.copy()
        # the uncalibrated view a manuscript usually reports: balanced-trained scores at the 0.5 threshold on the natural held-out site
        extra = []
        for site, g in res.predictions.groupby("site"):
            pred, yy = (g["p_raw"].to_numpy() >= 0.5), g["y"].to_numpy().astype(int)
            tp, fp, fn = int((pred & (yy == 1)).sum()), int((pred & (yy == 0)).sum()), int((~pred & (yy == 1)).sum())
            extra.append({"site": site, "sensitivity_050": float((pred & (yy == 1)).sum() / max(1, (yy == 1).sum())),
                          "f1_050": float(2 * tp / (2 * tp + fp + fn)) if (2 * tp + fp + fn) else 0.0,
                          "specificity_050": float((~pred & (yy == 0)).sum() / max(1, (yy == 0).sum())),
                          "brier_uncalibrated": float(np.mean((g["p_raw"].to_numpy() - yy) ** 2))})
        tables["LOSO_By_Site"] = per.merge(pd.DataFrame(extra), on="site", how="left")
    binary = [c for c in X.columns if set(pd.unique(X[c].dropna())) <= {0, 1}]
    empty = [str(c) for c in df.columns if c != label_col and df[c].isna().all()]
    summary: dict[str, Any] = {"n": int(len(y)), "n_features": int(X.shape[1]), "features": [str(c) for c in X.columns], "model_duplicates_dropped": list(X.attrs.get("model_duplicates_dropped", [])), "readmit_rate_pct": round(float(y.mean() * 100), 2),
                               "tuning": tuned["summary"], "n_binary": len(binary), "n_continuous": int(X.shape[1] - len(binary)),
                               "n_columns": int(df.shape[1]), "empty_columns": empty}
    if figures:
        summary["shap_sample_n"] = int(min(shap_sample_n, len(y)))
    if "admit_date" in df and "discharge_date" in df and site_col in df:
        summary["dates"] = index_stay_dates(df, site_col=site_col, window_start=window[0] if window else None,
                                            window_end=window[1] if window else None)
    files: list[str] = []
    for name, t in tables.items():
        f = out / f"{prefix}_{name}.csv"
        t.to_csv(f, index=False, encoding="utf-8")
        files.append(str(f))
    sf = out / f"{prefix}_summary.json"
    sf.write_text(json.dumps(summary, indent=1, default=str), encoding="utf-8")
    files.append(str(sf))
    if figures:
        if attrition is not None:
            f = out / f"{prefix}_Figure1_Cohort_Flowchart.png"
            plot_cohort_flowchart(attrition, int(len(y)), int(y.sum()), path=f, first_box=first_box, final_box=final_box)
            files.append(str(f))
        explained = explain_models(X, y, sample_n=shap_sample_n, random_state=random_state)
        if "XGBoost" in explained:
            e = explained["XGBoost"]
            f = out / f"{prefix}_Figure_SHAP_XGBoost.png"
            plot_shap_beeswarm(e["values"], e["data"], max_display=15, title="SHAP summary: top 15 predictors of 30-day readmission", path=f)
            t = out / f"{prefix}_Table_SHAP_Top_Predictors.csv"
            e["table"].to_csv(t, index=False, encoding="utf-8")
            files += [str(f), str(t)]
        if explained:
            f = out / f"{prefix}_Figure_SHAP_4Panel.png"
            plot_shap_panels(explained, top=shap_top, path=f)
            files.append(str(f))
    if workbook:
        files.append(str(export_workbook([(n[:31], n.replace("_", " "), t) for n, t in tables.items()], out / f"{prefix}_Tables.xlsx",
                                         title=f"{prefix} tables", subtitle=f"N = {len(y):,}; aggregate results only")))
    result: dict[str, Any] = {"tables": tables, "files": files, "summary": summary}
    if benchmark_dir is not None:
        result["benchmark"] = write_benchmark_predictions(benchmark_dir, df, X, y, tuned, prefix=prefix, random_state=random_state,
                                                          loso_predictions=loso_preds, loso_model=loso_label)
    return result
