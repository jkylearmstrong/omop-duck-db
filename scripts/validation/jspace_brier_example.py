"""Runnable J-space (Jaccard distance) vs. Brier score calibration example.

Synthetic by default (no patient data, no paths). Demonstrates:
1. Brier score decomposition (Reliability - Resolution + Uncertainty).
2. Jensen's inequality for a 2-model RSI probability blend.
3. Pairwise Jaccard J-space distance axioms and kNN local calibration check.
"""
from __future__ import annotations

import numpy as np
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import roc_auc_score


def brier_decomposition(y: np.ndarray, p: np.ndarray, n_bins: int = 10) -> dict[str, float]:
    bins = np.quantile(p, np.linspace(0.0, 1.0, n_bins + 1))
    bins[0], bins[-1] = 0.0, 1.0 + 1e-12
    idx = np.clip(np.digitize(p, bins) - 1, 0, n_bins - 1)
    ybar = float(np.mean(y))
    rel = res = 0.0
    for b in range(n_bins):
        m = idx == b
        if m.any():
            w = float(np.mean(m))
            rel += w * (float(np.mean(p[m])) - float(np.mean(y[m]))) ** 2
            res += w * (float(np.mean(y[m])) - ybar) ** 2
    unc = ybar * (1.0 - ybar)
    brier = float(np.mean((p - y) ** 2))
    pc = np.clip(p, 1e-6, 1.0 - 1e-6)
    lg = np.log(pc / (1.0 - pc)).reshape(-1, 1)
    slope = float(LogisticRegression(C=1e6, max_iter=200).fit(lg, y).coef_[0, 0])
    oe = float(np.sum(y) / np.sum(p))
    return {
        "auroc": float(roc_auc_score(y, p)),
        "brier": brier,
        "reliability": rel,
        "resolution": res,
        "uncertainty": unc,
        "slope": slope,
        "oe": oe,
    }


def jaccard_distance_matrix(binary_matrix: np.ndarray) -> np.ndarray:
    b = (binary_matrix > 0).astype(float)
    inter = b @ b.T
    sums = b.sum(axis=1, keepdims=True)
    union = sums + sums.T - inter
    j = np.where(union > 0, 1.0 - inter / np.maximum(union, 1.0), 0.0)
    return j


def main(seed: int = 42, n: int = 1200, n_bin: int = 24, k: int = 40) -> None:
    rng = np.random.default_rng(seed)
    X_bin = rng.binomial(1, 0.25, size=(n, n_bin)).astype(float)
    w = rng.normal(0.0, 0.45, size=n_bin)
    logits = -2.0 + X_bin @ w
    q = 1.0 / (1.0 + np.exp(-logits))
    y = rng.binomial(1, q).astype(float)

    p_cal = q
    p_over = 1.0 / (1.0 + np.exp(-(1.4 * logits + 0.6)))
    p_blend = 0.7 * p_cal + 0.3 * p_over

    print(f"SYNTHETIC_N={n} RATE={y.mean():.4f} BIN_COLS={n_bin}")
    res = {}
    for name, prob in (("calibrated", p_cal), ("overconfident", p_over), ("blend_70_30", p_blend)):
        m = brier_decomposition(y, prob)
        res[name] = m["brier"]
        print(
            f"{name:14s} auroc={m['auroc']:.4f} brier={m['brier']:.4f} "
            f"rel={m['reliability']:.4f} res={m['resolution']:.4f} "
            f"slope={m['slope']:.4f} oe={m['oe']:.4f}"
        )

    rhs = 0.7 * res["calibrated"] + 0.3 * res["overconfident"]
    print(f"JENSEN_OK={res['blend_70_30'] <= rhs + 1e-12} ({res['blend_70_30']:.6f} <= {rhs:.6f})")

    J = jaccard_distance_matrix(X_bin)
    max_asym = float(np.max(np.abs(J - J.T)))
    max_diag = float(np.max(np.abs(np.diag(J))))
    np.fill_diagonal(J, np.inf)
    nn = np.argpartition(J, k, axis=1)[:, :k]
    local_gap = np.abs(y[nn].mean(axis=1) - p_cal[nn].mean(axis=1))
    print(
        f"JACCARD_OK max_asym={max_asym:.1e} max_diag={max_diag:.1e} "
        f"local_k{k}_mae={local_gap.mean():.4f}"
    )


if __name__ == "__main__":
    main()
