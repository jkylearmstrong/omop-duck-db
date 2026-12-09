"""Champion model bundles from a study run (deep-model plan, work item 2).

:func:`export_study_bundle` refits the configuration a study's tuning grid selected (by default XGBoost, the one selected by F1, as in
Table 5) on the study's own modelling matrix and writes it as a hash-verified :mod:`omop_etl.model_bundle` bundle:

* the same preparation as the study's out-of-fold models: :func:`omop_etl.study_report.prepare_model_matrix`, the 50/50 training sample
  of :func:`omop_etl.study_report.balanced_training_indices` and median imputation fitted on that sample (all-missing columns -> 0);
* the imputation values go into the bundle's feature spec, so :func:`omop_etl.model_bundle.score_cohort` reproduces the fitted pipeline;
* ``calibration="prevalence"`` (default) maps the 50/50-trained probabilities back to the training rows' readmission rate (a Platt
  step with slope 1 and intercept ``logit(rate)``), so scores read as risks; ``None`` keeps the raw balanced-sample probabilities the
  manuscript's threshold metrics use;
* risk tiers are capacity tiers (default: top 10% high, next 15% moderate) fitted on the training rows' calibrated scores;
* ``holdout_cutoff`` trains on stays admitted before that date only (the temporal gate of champion-challenger: both models are later
  scored on the held-out stays);
* before returning, the written bundle is loaded (hashes verified), applied to up to ``check_rows`` training rows with its own
  imputation values, calibration and booster, and compared with the in-memory pipeline; a difference above ``check_tol`` raises.
  XGBoost computes in float32 and the native booster and the scikit-learn wrapper round differently (seen: 8e-8), so the default
  tolerance is 1e-6, well below the 3-decimal precision any table reports.
  (:func:`omop_etl.model_bundle.score_cohort` adds the feature-contract checks on top; the spec carries no bounds yet.)

``provenance.json`` beside the bundle records the model, configuration, versions, feature-spec hash, the benchmark it was checked
against, training size and rate, cutoff and the reproduction check. A bundle holds weights fitted on patient rows: keep it private.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np
import pandas as pd

__all__ = ["export_study_bundle", "DEFAULT_CAPACITY_TIERS", "EARLY_STOPPING_CONFIG", "ChampionExportError"]

EARLY_STOPPING_CONFIG = "early_stopping"  # config name: XGBoost with early stopping and sub-sampling instead of one of the grid's fixed configurations

DEFAULT_CAPACITY_TIERS: list[dict[str, Any]] = [{"name": "high", "top_fraction": 0.10}, {"name": "moderate", "top_fraction": 0.25},
                                                {"name": "low"}]


class ChampionExportError(RuntimeError):
    """The study matrix does not match the benchmark, or the written bundle does not reproduce the fitted model."""


def _logit(p: float) -> float:
    return float(np.log(p / (1.0 - p)))


def _dtype(s: pd.Series) -> str:
    k = s.dtype.kind
    return "int" if k in "iu" else ("bool" if k == "b" else "float")


def _feature_sha(X: pd.DataFrame) -> str:
    """Same hash as :func:`omop_etl.study_report.write_benchmark_predictions` (ordered names and dtypes)."""
    feats = [{"name": str(c), "dtype": str(X[c].dtype)} for c in X.columns]
    return hashlib.sha256(json.dumps(feats, sort_keys=True).encode("utf-8")).hexdigest()


def export_study_bundle(df: pd.DataFrame, out_dir: str | Path, *, model: str = "XGBoost", config: str | None = None,
                        benchmark_manifest: Mapping[str, Any] | str | Path | None = None, label_col: str = "readmitted_30d",
                        random_state: int = 42, calibration: str | None = "prevalence",
                        capacity_tiers: Sequence[Mapping[str, Any]] | None = DEFAULT_CAPACITY_TIERS,
                        holdout_cutoff: str | None = None, date_col: str = "admit_date", name: str = "readmission-30d",
                        version: str = "1", check_rows: int = 5000, check_tol: float = 1e-6, extra_columns: Sequence[str] = ()) -> dict[str, Any]:
    """Refit the selected configuration on ``df`` (the study's analysed frame, one row per stay) and write a bundle to ``out_dir``.

    ``config`` defaults to the benchmark manifest's ``selected[model]["best_by_f1"]``. With ``benchmark_manifest`` (a dict or the
    path of ``<prefix>_benchmark_manifest.json``) the modelling matrix must have the benchmark's feature-spec hash, else
    :class:`ChampionExportError`. Returns the provenance dict (also written as ``provenance.json``).
    ``extra_columns`` (0.47.0): columns of ``df`` beyond the study's features (an encounter-fields table); they are fitted and stored in
    the bundle like any feature, and the benchmark hash is checked on the matrix without them."""
    from sklearn.impute import SimpleImputer

    from omop_etl import __version__ as package_version
    from omop_etl.model_bundle import load_model_bundle, write_model_bundle
    from omop_etl.risk_tiers import fit_capacity_thresholds
    from omop_etl.study_report import balanced_training_indices, default_model_grid, prepare_model_matrix

    if model != "XGBoost":
        raise ValueError("only XGBoost is exported for now (the bundle stores it as native XGBoost JSON).")
    if calibration not in ("prevalence", None):
        raise ValueError("calibration must be 'prevalence' or None.")
    bench: dict[str, Any] | None = None
    if benchmark_manifest is not None:
        bench = (json.loads(Path(benchmark_manifest).read_text(encoding="utf-8")) if isinstance(benchmark_manifest, (str, Path))
                 else dict(benchmark_manifest))
    if config is None:
        if bench is None:
            raise ValueError("give config= or a benchmark_manifest that records the selected configuration.")
        config = bench["selected"][model]["best_by_f1"]

    X, y = prepare_model_matrix(df, label_col=label_col)
    extra = [c for c in X.columns if c in set(extra_columns)]
    sha = _feature_sha(X)
    base_sha = _feature_sha(X.drop(columns=extra)) if extra else sha
    if bench is not None and bench.get("feature_spec_sha256") != base_sha:
        raise ChampionExportError(f"the modelling matrix (feature hash {sha[:12]}) is not the benchmark's "
                                  f"({str(bench.get('feature_spec_sha256'))[:12]}): different features, order or dtypes.")
    rows = np.arange(len(y))
    if holdout_cutoff is not None:
        if date_col not in df.columns:
            raise ValueError(f"holdout_cutoff needs the {date_col!r} column.")
        dates = pd.to_datetime(df[date_col]).reset_index(drop=True)
        if dates.isna().any():
            raise ValueError(f"{date_col!r} has missing dates: cannot place every stay on one side of the cutoff.")
        rows = np.flatnonzero((dates < pd.Timestamp(holdout_cutoff)).to_numpy())
        if len(rows) == 0 or len(rows) == len(y):
            raise ValueError(f"cutoff {holdout_cutoff} leaves no training or no held-out stays.")
    Xtr, ytr = X.iloc[rows].reset_index(drop=True), y.iloc[rows].to_numpy().astype(int)

    scale, configs = default_model_grid(random_state)[model]
    factories = dict(configs)
    if config != EARLY_STOPPING_CONFIG and config not in factories:
        raise ValueError(f"{model} has no configuration {config!r}; the grid has {list(factories) + [EARLY_STOPPING_CONFIG]}.")
    keep = balanced_training_indices(ytr, random_state=random_state)
    imp = SimpleImputer(strategy="median", keep_empty_features=True)
    A = imp.fit_transform(Xtr.iloc[keep])
    best_iteration = None
    if config == EARLY_STOPPING_CONFIG:
        # up to 1,000 trees (depth 6, learning rate 0.05, row and column sub-sampling 0.8, as the LightGBM / CatBoost / XGBoost controls of
        # C390 and C392) with early stopping on a validation slice taken by distinct row of the 50/50 sample, so repeated minority rows never
        # straddle it; the booster is cut at the best iteration so the bundle's native model predicts like the fitted estimator
        import xgboost as xgb

        from omop_etl.deep_models import _validation_split

        va, tr = _validation_split(A, 0.1, np.random.default_rng(random_state))
        est = xgb.XGBClassifier(n_estimators=1000, learning_rate=0.05, max_depth=6, subsample=0.8, colsample_bytree=0.8,
                                random_state=random_state, n_jobs=-1, tree_method="hist", eval_metric="logloss", early_stopping_rounds=50)
        ya = ytr[keep]
        est.fit(A[tr], ya[tr], eval_set=[(A[va], ya[va])], verbose=False)
        best_iteration = int(est.best_iteration)
    else:
        est = factories[config]()
        est.fit(A, ytr[keep])

    rate = float(ytr.mean())
    cal = {"method": "platt", "slope": 1.0, "intercept": _logit(rate) - _logit(float(ytr[keep].mean()))} if calibration else None
    raw_train = est.predict_proba(imp.transform(Xtr))[:, 1]

    def _calibrated(p: np.ndarray) -> np.ndarray:
        if not cal:
            return p
        q = np.clip(p, 1e-12, 1 - 1e-12)
        return 1.0 / (1.0 + np.exp(-(np.log(q / (1 - q)) + cal["intercept"])))

    tiers = None
    if capacity_tiers:
        tiers = [{"name": t["name"], "min": t["min"]} for t in fit_capacity_thresholds(_calibrated(raw_train), capacity_tiers)]

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    tmp = out / "_component.json"
    booster = est.get_booster()
    (booster[: best_iteration + 1] if best_iteration is not None else booster).save_model(str(tmp))
    miss = Xtr.isna().mean()  # training missing share per feature: score_cohort refuses a column that arrives empty though it was mostly filled
    extra_set = set(extra or ())
    spec = {"features": [{"name": str(c), "dtype": _dtype(X[c]), "impute": float(v), "missing_share": round(float(miss[c]), 6),
                          **({"source": "extra"} if c in extra_set else {})} for c, v in zip(X.columns, imp.statistics_)]}
    write_model_bundle(out, name=name, version=str(version), feature_spec=spec,
                       components=[{"name": f"{model}: {config}", "kind": "xgboost_json", "file": str(tmp), "filename": "gbdt_xgb.json"}],
                       calibration=cal, risk_tiers=tiers, license="UNLICENSED (private: fitted on patient data)",
                       intended_use="30-day readmission risk at discharge from an index inpatient stay; research and shadow scoring only.")
    tmp.unlink()

    n_check = int(min(check_rows, len(Xtr)))
    sample = Xtr.iloc[:n_check]
    bundle = load_model_bundle(out)  # hash-verified
    filled = sample.fillna({f["name"]: f["impute"] for f in bundle.feature_spec["features"]})
    got = bundle.predict_proba(filled[bundle.feature_names].to_numpy(dtype="float64"))
    expect = _calibrated(est.predict_proba(imp.transform(sample))[:, 1])
    diff = float(np.max(np.abs(got - expect))) if n_check else 0.0
    prov = {"model": model, "config": config, "package_version": package_version, "xgboost_version": _xgb_version(),
            "best_iteration": best_iteration, "feature_spec_sha256": sha, "n_features": int(X.shape[1]),
            "benchmark_feature_spec_sha256": bench.get("feature_spec_sha256") if bench else None, "extra_features": extra,
            "n_train": int(len(ytr)), "train_rate": round(rate, 6), "holdout_cutoff": holdout_cutoff, "date_col": date_col if holdout_cutoff else None,
            "n_holdout": int(len(y) - len(ytr)), "random_state": random_state, "calibration": cal, "risk_tiers": tiers,
            "check": {"rows": n_check, "max_abs_diff": diff, "tolerance": check_tol, "ok": diff <= check_tol}}
    (out / "provenance.json").write_text(json.dumps(prov, indent=1), encoding="utf-8")
    if diff > check_tol:
        raise ChampionExportError(f"the bundle does not reproduce the fitted model: max |diff| {diff:.3g} > {check_tol:g}.")
    return prov


def _xgb_version() -> str | None:
    try:
        import xgboost

        return str(xgboost.__version__)
    except ImportError:  # pragma: no cover
        return None
