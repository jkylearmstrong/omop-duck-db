"""Causal auditing (AIPW) and automated error-slice discovery for clinical models.

Supports debugging clinical paradoxes (e.g. obesity paradox, metformin
confounding) via cross-fitted doubly robust ATE estimation, and surfaces
subpopulations where model discrimination or calibration degrades.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

import numpy as np
import pandas as pd
from sklearn.ensemble import GradientBoostingClassifier, GradientBoostingRegressor
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import brier_score_loss, roc_auc_score
from sklearn.model_selection import StratifiedKFold


@dataclass(frozen=True)
class AipwResult:
    """Doubly robust Average Treatment Effect (ATE) estimate."""

    ate: float
    se: float
    ci_low: float
    ci_high: float
    n: int
    treated_rate: float


def _fold_strata(a: np.ndarray, y: np.ndarray, n_splits: int) -> np.ndarray:
    """Treatment crossed with the outcome, so that every fold has the same share of treated rows and of events in each arm.

    A numeric outcome with more than 5 values is cut at its quartiles, as ``rsample::vfold_cv(strata=)`` does. An arm with an
    outcome group smaller than ``n_splits`` is stratified as a whole.
    """
    uniq = np.unique(y[~np.isnan(y)])
    bins = (np.searchsorted(np.unique(np.nanquantile(y, [0.25, 0.5, 0.75])), y, side="left") if len(uniq) > 5
            else np.searchsorted(uniq, y))
    strata = np.array([f"{i}/{j}" for i, j in zip(a, bins)], dtype=object)
    for arm in (0, 1):
        if np.unique(strata[a == arm], return_counts=True)[1].min() < n_splits:
            strata[a == arm] = str(arm)
    return strata


def estimate_ate_aipw(
    df: pd.DataFrame,
    *,
    treatment_col: str,
    outcome_col: str,
    confounder_cols: Sequence[str],
    n_splits: int = 3,
    random_state: int = 42,
) -> AipwResult:
    """Cross-fitted doubly robust AIPW estimator for binary treatment/exposure (coded 0/1 or bool, no missing values).

    The folds are stratified on treatment and outcome. R's ``estimate_ate_aipw()`` is the counterpart; its nuisance models and
    random folds differ, so the two estimates agree within sampling error, not to the digit.
    """
    treat = pd.to_numeric(df[treatment_col], errors="coerce")
    if set(treat.unique()) != {0, 1}:
        raise ValueError(f"treatment {treatment_col!r} must be coded 0/1 with both values present and none missing; "
                         f"found {list(df[treatment_col].unique()[:5])}")
    if int(n_splits) < 2 or len(df) < int(n_splits) or treat.value_counts().min() < 2:
        raise ValueError(f"n_splits must be at least 2 and at most the number of rows, with at least 2 rows in each arm; got "
                         f"n_splits={n_splits}, {len(df)} rows, {int((treat == 1).sum())} treated")
    x_df = df[list(confounder_cols)].copy()
    for c in x_df.columns:
        if pd.api.types.is_numeric_dtype(x_df[c]):
            x_df[c] = x_df[c].fillna(x_df[c].median())
        else:
            x_df[c] = pd.Categorical(x_df[c].fillna("<NA>")).codes

    x = x_df.to_numpy(dtype=float)
    a = treat.to_numpy(dtype=int)
    y = df[outcome_col].to_numpy(dtype=float)

    n = len(df)
    e_hat = np.zeros(n, dtype=float)
    mu0 = np.zeros(n, dtype=float)
    mu1 = np.zeros(n, dtype=float)

    kf = StratifiedKFold(n_splits=int(n_splits), shuffle=True, random_state=int(random_state))
    for tr, va in kf.split(x, _fold_strata(a, y, int(n_splits))):
        prop = LogisticRegression(max_iter=500, random_state=int(random_state))
        prop.fit(x[tr], a[tr])
        e_hat[va] = np.clip(prop.predict_proba(x[va])[:, 1], 0.02, 0.98)

        m0 = GradientBoostingRegressor(max_depth=3, n_estimators=50, random_state=int(random_state))
        m1 = GradientBoostingRegressor(max_depth=3, n_estimators=50, random_state=int(random_state))
        if (a[tr] == 0).sum() >= 5:
            m0.fit(x[tr][a[tr] == 0], y[tr][a[tr] == 0])
            mu0[va] = m0.predict(x[va])
        else:
            import warnings
            warnings.warn("Fewer than 5 untreated rows in training fold; using arm mean outcome.", UserWarning, stacklevel=2)
            mu0[va] = float(y[tr][a[tr] == 0].mean()) if (a[tr] == 0).any() else float(y[tr].mean())
        if (a[tr] == 1).sum() >= 5:
            m1.fit(x[tr][a[tr] == 1], y[tr][a[tr] == 1])
            mu1[va] = m1.predict(x[va])
        else:
            import warnings
            warnings.warn("Fewer than 5 treated rows in training fold; using arm mean outcome.", UserWarning, stacklevel=2)
            mu1[va] = float(y[tr][a[tr] == 1].mean()) if (a[tr] == 1).any() else float(y[tr].mean())

    psi = (
        (mu1 - mu0)
        + a * (y - mu1) / e_hat
        - (1 - a) * (y - mu0) / (1.0 - e_hat)
    )
    ate = float(np.mean(psi))
    se = float(np.std(psi, ddof=1) / np.sqrt(n))
    return AipwResult(
        ate=ate,
        se=se,
        ci_low=ate - 1.96 * se,
        ci_high=ate + 1.96 * se,
        n=n,
        treated_rate=float(a.mean()),
    )


def discover_error_slices(
    df: pd.DataFrame,
    y_true: np.ndarray,
    y_prob: np.ndarray,
    *,
    slice_cols: Sequence[str],
    min_slice_n: int = 30,
    max_auroc_drop: float = 0.05,
) -> pd.DataFrame:
    """Scan categorical/binned clinical slices for degraded AUROC or O/E calibration."""
    if not len(df) == len(y_true) == len(y_prob):
        raise ValueError(f"df, y_true and y_prob must have the same length; got {len(df)}, {len(y_true)} and {len(y_prob)}")
    df = df.reset_index(drop=True)
    y = np.asarray(y_true, dtype=int)
    p = np.clip(np.asarray(y_prob, dtype=float), 1e-6, 1.0 - 1e-6)
    global_auc = float(roc_auc_score(y, p)) if len(np.unique(y)) == 2 else float("nan")

    rows: list[dict[str, Any]] = []
    for col in slice_cols:
        if col not in df.columns:
            continue
        s = df[col]
        if pd.api.types.is_numeric_dtype(s) and s.nunique(dropna=True) > 6:
            groups = pd.qcut(s, q=3, duplicates="drop").astype(str)
        else:
            groups = s.fillna("<NA>").astype(str)

        for val, idx in groups.groupby(groups).groups.items():
            pos_idx = np.asarray(list(idx), dtype=int)
            if len(pos_idx) < int(min_slice_n):
                continue
            ys = y[pos_idx]
            ps = p[pos_idx]
            auc = float(roc_auc_score(ys, ps)) if len(np.unique(ys)) == 2 else float("nan")
            oe = float(ys.sum() / max(ps.sum(), 1e-6))
            brier = float(brier_score_loss(ys, ps))
            auc_drop = (global_auc - auc) if not (np.isnan(global_auc) or np.isnan(auc)) else 0.0
            rows.append(
                {
                    "feature": col,
                    "slice_value": str(val),
                    "n": int(len(pos_idx)),
                    "event_rate": float(ys.mean()),
                    "auroc": auc,
                    "auroc_drop": float(auc_drop),
                    "oe_ratio": oe,
                    "brier": brier,
                    "flagged": bool(auc_drop >= max_auroc_drop or oe < 0.7 or oe > 1.4),
                }
            )

    out = pd.DataFrame(rows)
    if not out.empty:
        out = out.sort_values(["flagged", "auroc_drop"], ascending=[False, False]).reset_index(drop=True)
    return out
