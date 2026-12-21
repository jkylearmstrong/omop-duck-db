"""Unified Leave-One-Site-Out (LOSO) & Temporal-Shift Arena.

Benchmarks classical, deep tabular, domain-adaptation, and ChronoSite-Net models
under a single protocol reporting AUROC, AUPRC, F1, 10-bin ECE, O:E ratio,
worst-site AUROC, and Mondrian conformal abstention rate.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score, f1_score, roc_auc_score
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from omop_etl.chronosite_net import fit_predict_chronosite
from omop_etl.conformal import MondrianConformalClassifier
from omop_etl.deep_models import make_mlp_fit_predict
from omop_etl.domain_adapt import fit_predict_groupdro
from omop_etl.monitoring import calibration_summary
from omop_etl.tabular_pretrain import fit_predict_realmlp


DEFAULT_ARENA_MODELS: tuple[str, ...] = (
    "logreg",
    "histgbm",
    "mlp",
    "ft",
    "realmlp",
    "groupdro",
    "chronosite_zeroshot",
    "chronosite_fewshot",
)


@dataclass
class ArenaResult:
    """Per-site and aggregated LOSO benchmark tables."""

    per_site: pd.DataFrame
    summary: pd.DataFrame


def _run_model(
    model_name: str,
    x_tr: np.ndarray,
    y_tr: np.ndarray,
    s_tr: np.ndarray,
    x_te: np.ndarray,
    y_te: np.ndarray,
    *,
    fewshot_n: int,
    random_state: int,
) -> tuple[np.ndarray, np.ndarray]:
    """Return ``(y_eval, prob_eval)`` for a single held-out site."""
    if model_name == "logreg":
        pipe = make_pipeline(
            SimpleImputer(strategy="median"),
            StandardScaler(),
            LogisticRegression(max_iter=500, random_state=random_state),
        )
        pipe.fit(x_tr, y_tr)
        return y_te, pipe.predict_proba(x_te)[:, 1]

    if model_name == "histgbm":
        clf = HistGradientBoostingClassifier(
            max_depth=4, max_iter=80, random_state=random_state
        )
        clf.fit(x_tr, y_tr)
        return y_te, clf.predict_proba(x_te)[:, 1]

    if model_name == "mlp":
        fn = make_mlp_fit_predict(
            arch="mlp", hidden=(64, 32), epochs=25, patience=4, random_state=random_state
        )
        return y_te, fn(x_tr, y_tr.astype(np.float32), x_te)

    if model_name == "ft":
        fn = make_mlp_fit_predict(
            arch="ft", d_token=16, n_layers=1, n_heads=2, epochs=25, patience=4, random_state=random_state
        )
        return y_te, fn(x_tr, y_tr.astype(np.float32), x_te)

    if model_name == "tabm":
        fn = make_mlp_fit_predict(
            arch="tabm", k=8, hidden=(128, 64), epochs=25, patience=4, random_state=random_state
        )
        return y_te, fn(x_tr, y_tr.astype(np.float32), x_te)

    if model_name == "xgboost":
        from omop_etl.gbm_models import make_gbm_fit_predict

        fn = make_gbm_fit_predict("xgboost", random_state=random_state)
        return y_te, fn(x_tr, y_tr, x_te)

    if model_name == "realmlp":
        return y_te, fit_predict_realmlp(
            x_tr, y_tr, x_te, width=64, n_blocks=1, epochs=25, random_state=random_state
        )

    if model_name == "groupdro":
        res = fit_predict_groupdro(
            x_tr, y_tr, s_tr, x_te, hidden=(64, 32), epochs=25, random_state=random_state
        )
        return y_te, res.probabilities

    if model_name == "chronosite_zeroshot":
        res = fit_predict_chronosite(
            x_tr, y_tr, s_tr, x_te, d_clin=32, epochs=25, random_state=random_state
        )
        return y_te, res.probabilities_30d

    if model_name == "chronosite_fewshot":
        k = min(int(fewshot_n), max(len(x_te) // 3, 1))
        res = fit_predict_chronosite(
            x_tr,
            y_tr,
            s_tr,
            x_te[k:],
            x_adapt=x_te[:k],
            y_adapt=y_te[:k],
            d_clin=32,
            epochs=25,
            adapt_epochs=15,
            random_state=random_state,
        )
        return y_te[k:], res.probabilities_30d

    raise ValueError(f"Unknown arena model: {model_name!r}")


def run_loso_arena(
    df: pd.DataFrame,
    feature_cols: Sequence[str],
    *,
    target_col: str = "readmitted_30d",
    site_col: str = "site",
    models: Sequence[str] = DEFAULT_ARENA_MODELS,
    fewshot_n: int = 50,
    conformal_alpha: float = 0.10,
    random_state: int = 42,
    shuffle_eval: bool = True,
) -> ArenaResult:
    """Run Leave-One-Site-Out evaluation across all requested models.

    When ``shuffle_eval=True`` (default), each held-out site's rows are shuffled
    deterministically via ``random_state`` before slicing ``fewshot_n`` adaptation
    rows and the internal conformal calibration split, preventing chronological
    DataFrame ordering from biasing few-shot or conformal calibration.
    """
    sites = sorted(df[site_col].astype(str).unique().tolist())
    rows: list[dict[str, Any]] = []

    for site_idx, held_out in enumerate(sites):
        tr_df = df[df[site_col].astype(str) != held_out].reset_index(drop=True)
        te_df = df[df[site_col].astype(str) == held_out].reset_index(drop=True)
        if shuffle_eval and len(te_df) > 1:
            perm = np.random.default_rng(int(random_state) + site_idx).permutation(len(te_df))
            te_df = te_df.iloc[perm].reset_index(drop=True)

        x_tr = tr_df[list(feature_cols)].to_numpy(dtype=np.float32)
        y_tr = tr_df[target_col].to_numpy(dtype=int)
        s_tr = tr_df[site_col].astype(str).to_numpy()
        x_te = te_df[list(feature_cols)].to_numpy(dtype=np.float32)
        y_te = te_df[target_col].to_numpy(dtype=int)

        for model_name in models:
            y_eval, probs = _run_model(
                model_name,
                x_tr,
                y_tr,
                s_tr,
                x_te,
                y_te,
                fewshot_n=fewshot_n,
                random_state=random_state,
            )
            probs_c = np.clip(np.asarray(probs, dtype=float), 1e-6, 1.0 - 1e-6)
            auroc = float(roc_auc_score(y_eval, probs_c)) if len(np.unique(y_eval)) == 2 else float("nan")
            auprc = float(average_precision_score(y_eval, probs_c)) if len(np.unique(y_eval)) == 2 else float("nan")
            f1 = float(f1_score(y_eval, (probs_c >= 0.5).astype(int), zero_division=0))
            cal = calibration_summary(y_eval, probs_c)

            # Conformal abstention rate using internal calibration split of eval
            mid = max(len(y_eval) // 3, 10)
            cp = MondrianConformalClassifier(alpha=conformal_alpha).fit(probs_c[:mid], y_eval[:mid])
            cp_res = cp.predict_sets(probs_c[mid:])

            rows.append(
                {
                    "site": held_out,
                    "model": model_name,
                    "n_eval": int(len(y_eval)),
                    "auroc": auroc,
                    "auprc": auprc,
                    "f1_at_05": f1,
                    "ece": float(cal["ece"]) if cal.get("ece") is not None else float("nan"),
                    "oe_ratio": float(cal["oe_ratio"]) if cal.get("oe_ratio") is not None else float("nan"),
                    "conformal_abstention": float(cp_res.abstention_rate) if len(y_eval) > mid else float("nan"),
                }
            )

    per_site = pd.DataFrame(rows)
    summary = (
        per_site.groupby("model", as_index=False)
        .agg(
            mean_auroc=("auroc", "mean"),
            worst_site_auroc=("auroc", "min"),
            mean_auprc=("auprc", "mean"),
            mean_ece=("ece", "mean"),
            mean_oe=("oe_ratio", "mean"),
            mean_abstention=("conformal_abstention", "mean"),
        )
        .sort_values("mean_auroc", ascending=False)
        .reset_index(drop=True)
    )
    return ArenaResult(per_site=per_site, summary=summary)
