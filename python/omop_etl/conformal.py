"""Mondrian (per-site) split conformal prediction for binary clinical risk models.

Provides finite-sample, distribution-free uncertainty quantification per health
system—flagging patients whose prediction set is ambiguous (``{0, 1}``) or
empty (out-of-distribution) at target coverage ``1 - alpha``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

import numpy as np
import pandas as pd


@dataclass
class ConformalPredictionResult:
    """Conformal prediction sets and per-site coverage diagnostics."""

    in_set_0: np.ndarray
    in_set_1: np.ndarray
    set_size: np.ndarray
    ambiguous_mask: np.ndarray
    qhats: dict[str, float]

    @property
    def abstention_rate(self) -> float:
        return float(self.ambiguous_mask.mean()) if len(self.ambiguous_mask) else 0.0

    def evaluate_coverage(
        self,
        y_true: np.ndarray,
        sites: Sequence[str] | np.ndarray | None = None,
    ) -> pd.DataFrame:
        y = np.asarray(y_true, dtype=int)
        covered = np.where(y == 1, self.in_set_1, self.in_set_0)
        if sites is None:
            return pd.DataFrame(
                [
                    {
                        "site": "__all__",
                        "n": len(y),
                        "coverage": float(covered.mean()) if len(y) else 0.0,
                        "abstention_rate": self.abstention_rate,
                        "mean_set_size": float(self.set_size.mean()) if len(y) else 0.0,
                    }
                ]
            )
        s_arr = np.asarray(sites)
        rows: list[dict[str, Any]] = []
        for s in sorted(set(s_arr.tolist())):
            m = s_arr == s
            rows.append(
                {
                    "site": str(s),
                    "n": int(m.sum()),
                    "coverage": float(covered[m].mean()),
                    "abstention_rate": float(self.ambiguous_mask[m].mean()),
                    "mean_set_size": float(self.set_size[m].mean()),
                }
            )
        return pd.DataFrame(rows)


class MondrianConformalClassifier:
    """Split Mondrian conformal predictor calibrated separately per site."""

    def __init__(self, *, alpha: float = 0.10, min_site_n: int = 20) -> None:
        if not 0.0 < alpha < 1.0:
            raise ValueError("alpha must be in (0, 1).")
        self.alpha = float(alpha)
        self.min_site_n = int(min_site_n)
        self.qhats_: dict[str, float] = {}
        self.global_qhat_: float = 1.0

    @staticmethod
    def _finite_sample_quantile(scores: np.ndarray, alpha: float) -> float:
        n = len(scores)
        if n == 0:
            return 1.0
        q_level = min(np.ceil((n + 1) * (1.0 - alpha)) / n, 1.0)
        return float(np.quantile(scores, q_level, method="higher"))

    def fit(
        self,
        probs_cal: np.ndarray,
        y_cal: np.ndarray,
        sites_cal: Sequence[str] | np.ndarray | None = None,
    ) -> "MondrianConformalClassifier":
        p = np.clip(np.asarray(probs_cal, dtype=float), 1e-7, 1.0 - 1e-7)
        y = np.asarray(y_cal, dtype=int)
        scores = np.where(y == 1, 1.0 - p, p)
        self.global_qhat_ = self._finite_sample_quantile(scores, self.alpha)
        self.qhats_ = {"__global__": self.global_qhat_}

        if sites_cal is not None:
            s_arr = np.asarray(sites_cal)
            for s in sorted(set(s_arr.tolist())):
                m = s_arr == s
                if int(m.sum()) >= self.min_site_n:
                    self.qhats_[str(s)] = self._finite_sample_quantile(scores[m], self.alpha)
                else:
                    self.qhats_[str(s)] = self.global_qhat_
        return self

    def predict_sets(
        self,
        probs: np.ndarray,
        sites: Sequence[str] | np.ndarray | None = None,
    ) -> ConformalPredictionResult:
        p = np.clip(np.asarray(probs, dtype=float), 1e-7, 1.0 - 1e-7)
        if sites is None:
            q = np.full(len(p), self.global_qhat_, dtype=float)
        else:
            s_arr = np.asarray(sites)
            q = np.array([self.qhats_.get(str(s), self.global_qhat_) for s in s_arr], dtype=float)

        in_0 = p <= q
        in_1 = (1.0 - p) <= q
        set_size = in_0.astype(int) + in_1.astype(int)
        ambiguous = set_size != 1
        return ConformalPredictionResult(
            in_set_0=in_0,
            in_set_1=in_1,
            set_size=set_size,
            ambiguous_mask=ambiguous,
            qhats=dict(self.qhats_),
        )
