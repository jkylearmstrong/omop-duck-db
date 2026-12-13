"""Review 2026-12-13 (second paste, item 4).

* ``ablate_feature_groups`` resampled rows and assigned CV folds by row. With one row per patient (the study cohort) that is
  right; with repeated stays it treats a patient's stays as independent. ``cluster=`` (a patient id per row) now keeps a
  patient's rows in one fold and resamples whole patients. The default is unchanged (same draws, same numbers).
* ``match_nearest_neighbor`` dropped treated subjects without a control in the caliper with only an attribute; it now warns
  that the estimand changed.

``compare_model_runs`` already requires one row per patient, so its bootstrap is patient-level. R side:
``tests/testthat/test-cluster-bootstrap-and-matching-warning.R``.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from omop_etl.model_ablation import _cluster_folds, _paired_bootstrap, ablate_feature_groups
from omop_etl.propensity import match_nearest_neighbor


def _data(n: int = 300, seed: int = 3):
    rng = np.random.default_rng(seed)
    x = pd.DataFrame({"a": rng.normal(size=n), "b": rng.normal(size=n), "c": rng.normal(size=n)})
    y = (rng.random(n) < 1 / (1 + np.exp(-(x["a"] - 1)))).astype(int)
    return x, y


def test_default_is_unchanged_and_cluster_of_singletons_matches_rows():
    x, y = _data()
    base = ablate_feature_groups(x, y, {"g": ["a"]}, n_boot=50, seed=1)
    again = ablate_feature_groups(x, y, {"g": ["a"]}, n_boot=50, seed=1, cluster=None)
    pd.testing.assert_frame_equal(base, again)


def test_cluster_bootstrap_moves_whole_patients():
    rng = np.random.default_rng(0)
    y = np.array([1, 0] * 10)
    p_a, p_b = rng.random(20), rng.random(20)
    codes = np.repeat(np.arange(10), 2)  # patient k has rows 2k, 2k+1
    seen = []

    class Spy:
        def __init__(self, inner):
            self.inner = inner

        def integers(self, lo, hi, size):
            out = self.inner.integers(lo, hi, size)
            seen.append((hi, size))
            return out

    _paired_bootstrap(y, p_a, p_b, ["auroc"], 5, Spy(np.random.default_rng(1)), codes)
    assert seen and all(h == 10 and s == 10 for h, s in seen)  # 10 patients drawn, not 20 rows


def test_cluster_folds_keep_a_patient_together():
    y = np.array([0, 1, 0, 0, 1, 0, 0, 0, 1, 1])
    codes = np.array([0, 0, 1, 1, 2, 2, 3, 3, 4, 4])
    fold = _cluster_folds(y, codes, 2, np.random.default_rng(0))
    for k in range(5):
        assert len(set(fold[codes == k])) == 1


def test_cluster_bootstrap_widens_the_interval_when_stays_repeat():
    # every patient appears 5 times with identical rows: a row bootstrap thinks there are 5x as many patients
    x, y = _data(n=80, seed=5)
    xr, yr = x.loc[x.index.repeat(5)].reset_index(drop=True), np.repeat(y.to_numpy(), 5)
    pid = np.repeat(np.arange(80), 5)
    rows = ablate_feature_groups(xr, yr, {"g": ["a"]}, n_boot=200, seed=2)
    clus = ablate_feature_groups(xr, yr, {"g": ["a"]}, n_boot=200, seed=2, cluster=pid)
    w_rows = float(rows.loc[1, "auroc_delta_hi"] - rows.loc[1, "auroc_delta_lo"])
    w_clus = float(clus.loc[1, "auroc_delta_hi"] - clus.loc[1, "auroc_delta_lo"])
    assert w_clus > 1.5 * w_rows


def test_cluster_must_align_and_be_complete():
    x, y = _data(n=40)
    with pytest.raises(ValueError, match="one id per row"):
        ablate_feature_groups(x, y, {"g": ["a"]}, n_boot=5, cluster=np.arange(10))
    with pytest.raises(ValueError, match="missing"):
        ablate_feature_groups(x, y, {"g": ["a"]}, n_boot=5, cluster=[None] * 40)


def test_unmatched_treated_warn_and_name_the_estimand():
    df = pd.DataFrame({"t": [1, 1, 1, 0, 0, 0], "ps": [0.9, 0.5, 0.52, 0.1, 0.49, 0.51]})
    with pytest.warns(UserWarning, match="ATT"):
        matched, _ = match_nearest_neighbor(df, propensity_score_col="ps", treatment_col="t", caliper=0.05)
    assert matched.attrs["n_treated_unmatched"] >= 1
