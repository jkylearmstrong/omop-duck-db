"""Temporal-gate evaluation of a challenger against the champion (deep-model plan, work item 4).

The champion's comparator bundle (:func:`omop_etl.champion.export_study_bundle` with ``holdout_cutoff``) was fitted on stays admitted before a
date. A challenger is fitted on the same stays the same way (50/50 training sample, probabilities mapped back to the training rate), both
score the stays admitted on or after the date, and :func:`omop_etl.registry.check_promotion` judges them on those rows:

* :func:`load_study_frame`      - the study's pooled analysed frame rebuilt from the private per-site feature files of a run, so a
  challenger sees exactly the rows and columns of the run it is compared with (guarded against the frozen benchmark's hash).
* :func:`fit_temporal_challenger` - fit on the pre-cutoff stays, score the held-out stays, score the champion bundle on the same rows.
* :func:`heldout_report`        - AUROC, AUPRC, Brier, calibration slope / intercept, observed / expected and the top-fraction
  sensitivity and PPV, from a vector of probabilities.

Everything returned or written as a report is aggregate. The row-level scores frame stays in the private folder.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import numpy as np
import pandas as pd

__all__ = ["load_study_frame", "temporal_split_rows", "prevalence_shift", "heldout_report", "blend_probabilities", "fit_temporal_challenger",
           "ChallengerError"]


class ChallengerError(RuntimeError):
    """The rebuilt frame is not the benchmark's (rows, order, features) or the cutoff leaves no training or held-out stays."""


def load_study_frame(private_dir: str | Path, decisions: Mapping[str, Any] | str | Path) -> pd.DataFrame:
    """The pooled analysed frame of a run: every ``features_<site>.parquet`` of ``private_dir`` (not ``features_all_*``), pooled in the
    canonical order and with the run's lab and duplicate-predictor decisions applied, as :func:`omop_etl.study_run.run_study` does before
    it fits the models. ``decisions`` is the ``"decisions"`` object of the run's ``Study_run.json`` (or the path of that file)."""
    from omop_etl.study_run import _canonical_order, apply_lab_decisions, drop_duplicate_predictors

    if isinstance(decisions, (str, Path)):
        decisions = json.loads(Path(decisions).read_text(encoding="utf-8"))["decisions"]
    files = sorted(p for p in Path(private_dir).glob("features_*.parquet") if not p.name.startswith("features_all_"))
    if not files:
        raise ChallengerError(f"no features_<site>.parquet in {private_dir}.")
    pooled = _canonical_order([pd.read_parquet(p) for p in files])
    return apply_lab_decisions(drop_duplicate_predictors(pooled), dict(decisions))


def _feature_sha(X: pd.DataFrame) -> str:
    feats = [{"name": str(c), "dtype": str(X[c].dtype)} for c in X.columns]
    return hashlib.sha256(json.dumps(feats, sort_keys=True).encode("utf-8")).hexdigest()


def temporal_split_rows(df: pd.DataFrame, cutoff: str, *, date_col: str = "admit_date") -> tuple[np.ndarray, np.ndarray]:
    """Row positions admitted before ``cutoff`` and on or after it. Missing dates are refused (a stay must sit on one side)."""
    if date_col not in df.columns:
        raise ChallengerError(f"the frame has no {date_col!r} column.")
    dates = pd.to_datetime(df[date_col]).reset_index(drop=True)
    if dates.isna().any():
        raise ChallengerError(f"{date_col!r} has missing dates.")
    before = (dates < pd.Timestamp(cutoff)).to_numpy()
    tr, te = np.flatnonzero(before), np.flatnonzero(~before)
    if len(tr) == 0 or len(te) == 0:
        raise ChallengerError(f"cutoff {cutoff} leaves no training or no held-out stays.")
    return tr, te


def prevalence_shift(p: Any, rate_train: float, rate_balanced: float) -> np.ndarray:
    """Maps probabilities from a model trained on a sample with event rate ``rate_balanced`` back to ``rate_train`` (a logit shift: the
    champion bundle's calibration step, so both read as risks)."""
    q = np.clip(np.asarray(p, dtype="float64"), 1e-12, 1 - 1e-12)
    lg = lambda r: float(np.log(r / (1.0 - r)))  # noqa: E731
    return 1.0 / (1.0 + np.exp(-(np.log(q / (1 - q)) + lg(rate_train) - lg(rate_balanced))))


def heldout_report(y: Any, p: Any, *, top_fraction: float = 0.10) -> dict[str, Any]:
    """Aggregate metrics of probabilities ``p`` against outcomes ``y``: ``auroc``, ``auprc``, ``brier``, calibration ``slope`` /
    ``intercept`` and ``oe_ratio`` (:func:`omop_etl.monitoring.calibration_summary`), and ``sensitivity`` / ``ppv`` when the riskiest
    ``top_fraction`` are flagged (:func:`omop_etl.transport.evaluate_at_capacity`). Rounded to 3 decimals."""
    from sklearn.metrics import average_precision_score, roc_auc_score

    from omop_etl.monitoring import calibration_summary
    from omop_etl.transport import evaluate_at_capacity

    yv, pv = np.asarray(y).astype(int), np.asarray(p, dtype="float64")
    cal = calibration_summary(yv, pv)
    cap = evaluate_at_capacity(yv, pv, top_fraction)
    out = {"n": int(len(yv)), "event_rate": float(yv.mean()), "auroc": float(roc_auc_score(yv, pv)), "auprc": float(average_precision_score(yv, pv)),
           "brier": cal["brier"], "slope": cal["slope"], "intercept": cal["intercept"], "oe_ratio": cal["oe_ratio"],
           f"sensitivity_top{int(round(100 * top_fraction))}": cap["sensitivity"], f"ppv_top{int(round(100 * top_fraction))}": cap["ppv"]}
    return {k: (round(v, 3) if isinstance(v, float) else v) for k, v in out.items()}


def blend_probabilities(*probs: Any, weights: Sequence[float] | None = None) -> np.ndarray:
    """Weighted mean of probability vectors (equal weights by default). Fix the weights before looking at the held-out stays: tuning them
    there makes the blend's held-out score optimistic."""
    arr = np.vstack([np.asarray(p, dtype="float64") for p in probs])
    w = np.ones(len(arr)) if weights is None else np.asarray(weights, dtype="float64")
    if len(w) != len(arr) or (w < 0).any() or w.sum() <= 0:
        raise ValueError("weights must be non-negative, one per probability vector, with a positive sum.")
    return (arr * (w / w.sum())[:, None]).sum(axis=0)


def fit_temporal_challenger(df: pd.DataFrame, fit_predict: Callable[[np.ndarray, np.ndarray, np.ndarray], np.ndarray], *, cutoff: str,
                            champion_bundle: str | Path | None = None, benchmark_manifest: Mapping[str, Any] | str | Path | None = None,
                            label_col: str = "readmitted_30d", date_col: str = "admit_date", random_state: int = 42, calibration: str | None = "prevalence",
                            top_fraction: float = 0.10, name: str = "challenger", row_ids: bool = False) -> dict[str, Any]:
    """Fit ``fit_predict`` on the stays admitted before ``cutoff`` and score the rest.

    Preparation matches :func:`omop_etl.champion.export_study_bundle`: :func:`omop_etl.study_report.prepare_model_matrix`, the 50/50
    training sample of :func:`omop_etl.study_report.balanced_training_indices`, and (``calibration="prevalence"``) the logit shift back to
    the training rows' event rate. ``fit_predict`` does its own imputation and scaling (every :mod:`omop_etl.deep_models` network does).
    With ``champion_bundle`` (the pre-cutoff bundle) the same held-out rows are scored by it, imputing with the values stored in the bundle.
    ``row_ids=True`` appends each stay's row number in ``df`` as a last column of the matrices handed to ``fit_predict`` (for networks that
    look up per-stay arrays, :func:`omop_etl.deep_models.make_mlp_fit_predict` with ``arch="seq"``).
    With ``benchmark_manifest`` the modelling matrix must have the benchmark's feature hash, else :class:`ChallengerError`.

    Returns ``{"scores": row-level DataFrame (ids, site, y, p_challenger[, p_champion]) -- private, "report": {name: heldout_report},
    "provenance": {...aggregate...}}``."""
    from omop_etl.study_report import balanced_training_indices, prepare_model_matrix

    if calibration not in ("prevalence", None):
        raise ValueError("calibration must be 'prevalence' or None.")
    X, y = prepare_model_matrix(df, label_col=label_col)
    sha = _feature_sha(X)
    if benchmark_manifest is not None:
        bm = json.loads(Path(benchmark_manifest).read_text(encoding="utf-8")) if isinstance(benchmark_manifest, (str, Path)) else dict(benchmark_manifest)
        if bm.get("feature_spec_sha256") != sha:
            raise ChallengerError(f"the modelling matrix (feature hash {sha[:12]}) is not the benchmark's ({str(bm.get('feature_spec_sha256'))[:12]}).")
        if bm.get("n") is not None and int(bm["n"]) != len(y):
            raise ChallengerError("the frame does not have the benchmark's number of stays.")
    tr, te = temporal_split_rows(df, cutoff, date_col=date_col)
    ytr, yte = y.iloc[tr].to_numpy().astype(int), y.iloc[te].to_numpy().astype(int)
    keep = balanced_training_indices(ytr, random_state=random_state)
    Atr, Ate = X.iloc[tr].to_numpy("float64"), X.iloc[te].to_numpy("float64")
    if row_ids:
        Atr, Ate = np.hstack([Atr, tr[:, None].astype("float64")]), np.hstack([Ate, te[:, None].astype("float64")])
    raw = np.asarray(fit_predict(Atr[keep], ytr[keep], Ate), dtype="float64")
    rate, rate_bal = float(ytr.mean()), float(ytr[keep].mean())
    p_new = prevalence_shift(raw, rate, rate_bal) if calibration == "prevalence" else raw

    ids = [c for c in ("person_id", "visit_occurrence_id", "site_anon") if c in df.columns]
    scores = df.iloc[te][ids].reset_index(drop=True).assign(y=yte, p_challenger=p_new)
    report = {name: heldout_report(yte, p_new, top_fraction=top_fraction)}
    prov: dict[str, Any] = {"name": name, "cutoff": cutoff, "feature_spec_sha256": sha, "n_features": int(X.shape[1]), "train_rate": round(rate, 6),
                            "random_state": random_state, "calibration": calibration, "heldout_share": round(len(te) / len(y), 4)}
    if champion_bundle is not None:
        from omop_etl.model_bundle import load_model_bundle

        bundle = load_model_bundle(champion_bundle)
        names = [f["name"] for f in bundle.feature_spec["features"]]
        if names != list(X.columns):
            raise ChallengerError("the champion bundle's features are not the modelling matrix's (names or order).")
        filled = X.iloc[te].fillna({f["name"]: f["impute"] for f in bundle.feature_spec["features"]})
        scores["p_champion"] = bundle.predict_proba(filled[bundle.feature_names].to_numpy("float64"))
        report["champion"] = heldout_report(yte, scores["p_champion"].to_numpy(), top_fraction=top_fraction)
    return {"scores": scores, "report": report, "provenance": prov}
