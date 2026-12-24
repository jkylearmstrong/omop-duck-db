"""Mondrian (per-site) split conformal prediction for binary clinical risk models.

Provides finite-sample, distribution-free uncertainty quantification per health
system—flagging patients whose prediction set is ambiguous (``{0, 1}``) or
empty (out-of-distribution) at target coverage ``1 - alpha``.

By default calibration is also **class-conditional** (label-Mondrian): a separate
threshold per site *and* outcome, so coverage holds among readmitted stays as well
as among the rest. With one pooled threshold and a ~10% event rate, ``1 - alpha``
coverage can be met by predicting ``{0}`` for almost everyone: on the real
hold-out (E29) that covered 0.037 of readmitted stays.

Coverage holds only for stays like the calibration stays. Never calibrate on
stays the model was fitted on: it separates those better than new ones, so the
sets come out too narrow. :mod:`omop_etl.conformal_coverage` measures this.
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
                        "coverage_y1": float(covered[y == 1].mean()) if (y == 1).any() else float("nan"),
                        "coverage_y0": float(covered[y == 0].mean()) if (y == 0).any() else float("nan"),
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
                    "coverage_y1": float(covered[m & (y == 1)].mean()) if (m & (y == 1)).any() else float("nan"),
                    "coverage_y0": float(covered[m & (y == 0)].mean()) if (m & (y == 0)).any() else float("nan"),
                    "abstention_rate": float(self.ambiguous_mask[m].mean()),
                    "mean_set_size": float(self.set_size[m].mean()),
                }
            )
        return pd.DataFrame(rows)


def _finite_probs(probs: Any) -> np.ndarray:
    """A NaN would make the threshold NaN and every later prediction set empty, which reads as out of distribution."""
    p = np.asarray(probs, dtype=float)
    if not np.isfinite(p).all():
        raise ValueError(f"{int((~np.isfinite(p)).sum())} of {p.size} probabilities are missing or infinite")
    return np.clip(p, 1e-7, 1.0 - 1e-7)


class MondrianConformalClassifier:
    """Split Mondrian conformal predictor calibrated separately per site."""

    def __init__(self, *, alpha: float = 0.10, min_site_n: int = 20, class_conditional: bool = True) -> None:
        if not 0.0 < alpha < 1.0:
            raise ValueError("alpha must be in (0, 1).")
        self.alpha = float(alpha)
        self.min_site_n = int(min_site_n)
        self.class_conditional = bool(class_conditional)
        self.qhats_: dict[str, float] = {}
        self.global_qhat_: float = 1.0
        self.class_qhats_: dict[tuple[str, int], float] = {}

    @staticmethod
    def _finite_sample_quantile(scores: np.ndarray, alpha: float) -> float:
        n = len(scores)
        if n == 0:
            return 1.0
        k = int(np.ceil((n + 1) * (1.0 - alpha)))
        if k > n:
            return 1.0
        if k <= 1:
            return float(np.min(scores))
        return float(np.partition(np.asarray(scores, dtype=float), k - 1)[k - 1])

    def fit(
        self,
        probs_cal: np.ndarray,
        y_cal: np.ndarray,
        sites_cal: Sequence[str] | np.ndarray | None = None,
    ) -> "MondrianConformalClassifier":
        p = _finite_probs(probs_cal)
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
        if self.class_conditional:
            # one threshold per (site, label); a site with too few stays of a label falls back to that label's pooled threshold
            self.class_qhats_ = {}
            for k in (0, 1):
                mk = y == k
                self.class_qhats_[("__global__", k)] = self._finite_sample_quantile(scores[mk], self.alpha)
                if sites_cal is not None:
                    for s in sorted(set(s_arr.tolist())):
                        m = (s_arr == s) & mk
                        self.class_qhats_[(str(s), k)] = (self._finite_sample_quantile(scores[m], self.alpha)
                                                          if int(m.sum()) >= self.min_site_n else self.class_qhats_[("__global__", k)])
        return self

    def predict_sets(
        self,
        probs: np.ndarray,
        sites: Sequence[str] | np.ndarray | None = None,
    ) -> ConformalPredictionResult:
        p = _finite_probs(probs)
        if sites is None:
            q = np.full(len(p), self.global_qhat_, dtype=float)
        else:
            s_arr = np.asarray(sites)
            q = np.array([self.qhats_.get(str(s), self.global_qhat_) for s in s_arr], dtype=float)

        if self.class_conditional and self.class_qhats_:
            keys = ["__global__"] * len(p) if sites is None else [str(x) for x in np.asarray(sites)]
            g0, g1 = self.class_qhats_[("__global__", 0)], self.class_qhats_[("__global__", 1)]
            q0 = np.array([self.class_qhats_.get((k, 0), g0) for k in keys], dtype=float)
            q1 = np.array([self.class_qhats_.get((k, 1), g1) for k in keys], dtype=float)
        else:
            q0 = q1 = q
        in_0 = p <= q0
        in_1 = (1.0 - p) <= q1
        set_size = in_0.astype(int) + in_1.astype(int)
        ambiguous = set_size != 1
        return ConformalPredictionResult(
            in_set_0=in_0,
            in_set_1=in_1,
            set_size=set_size,
            ambiguous_mask=ambiguous,
            qhats={**self.qhats_, **{f"{k}|y={c}": v for (k, c), v in self.class_qhats_.items()}},
        )
