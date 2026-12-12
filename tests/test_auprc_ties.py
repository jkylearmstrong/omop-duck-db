"""AUPRC must not depend on row order when scores are tied (independent review R-001, 2026-12-12).

Convention: average precision over distinct score thresholds, AP = sum_t (R_t - R_{t-1}) * P_t, where every group of tied scores is one
threshold. This is the definition of ``sklearn.metrics.average_precision_score`` and of ``telemetry.average_precision``. The
weighted (bootstrap) form must equal the metric on the rows repeated as many times as their weight."""
from __future__ import annotations

import numpy as np
import pytest

from omop_etl.model_ablation import _WeightedMetrics, _auprc
from omop_etl.telemetry import average_precision
from omop_etl.transport import _auprc as transport_auprc

sklearn_metrics = pytest.importorskip("sklearn.metrics")

# small fixtures shared with tests/testthat/test-auprc-ties.R (same values, same expected results)
FIXTURES = {
    "two_tied": ([1, 0], [0.5, 0.5], 0.5),
    "two_tied_reversed": ([0, 1], [0.5, 0.5], 0.5),
    "all_tied": ([1, 0, 0, 1, 0], [0.3] * 5, 0.4),
    # thresholds 0.9 {1}, 0.5 {0, 1, 1}, 0.1 {0}: AP = 1/3 * 1 + 2/3 * 3/4 = 0.8333...
    "tied_block": ([1, 0, 1, 1, 0], [0.9, 0.5, 0.5, 0.5, 0.1], 5 / 6),
    "no_ties": ([1, 0, 1, 0, 0, 1], [0.9, 0.8, 0.7, 0.4, 0.3, 0.2], (1 + 2 / 3 + 3 / 6) / 3),
}


@pytest.mark.parametrize("name", sorted(FIXTURES))
def test_auprc_fixtures_match_sklearn(name):
    y, p, expected = FIXTURES[name]
    y, p = np.asarray(y, dtype=float), np.asarray(p, dtype=float)
    assert _auprc(y, p) == pytest.approx(expected, abs=1e-12)
    assert _auprc(y, p) == pytest.approx(sklearn_metrics.average_precision_score(y, p), abs=1e-12)


def test_review_counterexample_is_order_free():
    p = np.array([0.5, 0.5])
    assert _auprc(np.array([1, 0]), p) == _auprc(np.array([0, 1]), p) == pytest.approx(0.5)


@pytest.mark.parametrize("seed", range(20))
def test_auprc_is_permutation_invariant_and_matches_sklearn(seed):
    rng = np.random.default_rng(seed)
    n = int(rng.integers(5, 300))
    y = rng.binomial(1, 0.3, n).astype(float)
    y[0], y[1] = 1.0, 0.0
    p = np.round(rng.random(n), int(rng.integers(1, 3)))  # 1-2 decimals: many ties
    ref = sklearn_metrics.average_precision_score(y, p)
    assert _auprc(y, p) == pytest.approx(ref, abs=1e-12)
    for _ in range(5):
        perm = rng.permutation(n)
        assert _auprc(y[perm], p[perm]) == pytest.approx(ref, abs=1e-12)
    # the other AUPRCs in the package already use the threshold convention; keep them in agreement
    assert average_precision(y, p) == pytest.approx(ref, abs=1e-12)
    assert transport_auprc(y, p) == pytest.approx(ref, abs=1e-12)


@pytest.mark.parametrize("seed", range(10))
def test_weighted_auprc_equals_repeated_rows_and_is_order_free(seed):
    rng = np.random.default_rng(100 + seed)
    n = int(rng.integers(10, 200))
    y = rng.binomial(1, 0.25, n).astype(float)
    y[0], y[1] = 1.0, 0.0
    p = np.round(rng.random(n), 1)
    counts = np.bincount(rng.integers(0, n, n), minlength=n)
    counts[0] = max(counts[0], 1); counts[1] = max(counts[1], 1)
    got = _WeightedMetrics(y, p).metrics(counts)
    yy, pp = np.repeat(y, counts), np.repeat(p, counts)
    assert got["auprc"] == pytest.approx(sklearn_metrics.average_precision_score(yy, pp), abs=1e-9)
    assert got["auprc"] == pytest.approx(_auprc(yy, pp), abs=1e-9)
    perm = rng.permutation(n)
    again = _WeightedMetrics(y[perm], p[perm]).metrics(counts[perm])
    assert again["auprc"] == pytest.approx(got["auprc"], abs=1e-12)
    assert again["auroc"] == pytest.approx(got["auroc"], abs=1e-12)
