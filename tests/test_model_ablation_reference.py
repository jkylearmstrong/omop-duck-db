"""Reference tests for the metric helpers of ``omop_etl.model_ablation`` (validation M5b: mutation testing showed that the
row-weighted metrics' Brier score, the empty-class guards and ``_interval`` were not pinned by any test)."""
from __future__ import annotations

import numpy as np
import pytest
from omop_etl.model_ablation import (
    _auprc,
    _auroc,
    _interval,
    _paired_bootstrap,
    _WeightedMetrics,
)

sk = pytest.importorskip("sklearn.metrics")

Y = np.array([1, 0, 1, 1, 0, 0, 1, 0, 0, 1, 0, 1])
P = np.array([0.9, 0.8, 0.8, 0.7, 0.6, 0.6, 0.6, 0.4, 0.3, 0.3, 0.2, 0.1])  # ties across classes
W = np.array([1, 2, 0, 3, 1, 1, 2, 0, 4, 1, 2, 1])


def test_auroc_and_auprc_match_sklearn_and_refuse_one_class():
    assert _auroc(Y, P) == pytest.approx(sk.roc_auc_score(Y, P), abs=1e-12)
    assert _auprc(Y, P) == pytest.approx(sk.average_precision_score(Y, P), abs=1e-12)
    one = np.array([0, 0, 1, 0, 0])  # a single positive still gives an AUROC
    assert _auroc(one, np.linspace(0, 1, 5)) == pytest.approx(sk.roc_auc_score(one, np.linspace(0, 1, 5)))
    for y in (np.zeros(5, int), np.ones(5, int)):
        assert np.isnan(_auroc(y, np.linspace(0, 1, 5)))
        assert np.isnan(_auprc(y, np.linspace(0, 1, 5)))


def test_weighted_metrics_equal_the_repeated_rows():
    got = _WeightedMetrics(Y, P).metrics(W)
    yr, pr = np.repeat(Y, W), np.repeat(P, W)
    assert got["auroc"] == pytest.approx(sk.roc_auc_score(yr, pr), abs=1e-12)
    assert got["auprc"] == pytest.approx(sk.average_precision_score(yr, pr), abs=1e-12)
    assert got["brier"] == pytest.approx(sk.brier_score_loss(yr, pr), abs=1e-12)


def test_weighted_metrics_need_both_classes():
    m = _WeightedMetrics(Y, P)
    assert m.metrics(np.where(Y == 1, 1, 0)) is None  # no negative drawn
    assert m.metrics(np.where(Y == 0, 1, 0)) is None  # no positive drawn


def test_interval_percentiles_and_two_sided_share():
    draws = np.arange(-10, 30, dtype=float)  # 40 draws, 10 below zero, one at zero
    lo, hi, p = _interval(draws, 0.9)
    assert (lo, hi) == pytest.approx(tuple(np.percentile(draws, [5, 95])))
    assert p == pytest.approx(2 * 11 / 40)
    assert _interval(np.array([1.0, 2.0]), 0.95)[2] == 0.0
    assert _interval(np.array([-1.0, 1.0]), 0.95)[2] == 1.0  # capped at 1
    empty = _interval(np.array([]), 0.95)
    assert len(empty) == 3 and all(np.isnan(v) for v in empty)
    # mostly negative draws with one at zero: the share at or above zero is the smaller side and counts the zero
    assert _interval(np.array([-3.0, -2.0, -1.0, 0.0]), 0.95)[2] == pytest.approx(2 * 1 / 4)


def test_paired_bootstrap_differences():
    rng = np.random.default_rng(3)
    same = _paired_bootstrap(Y, P, P, ["auroc", "auprc", "brier"], 30, rng)
    assert all(np.all(v == 0) for v in same.values())
    better = np.where(Y == 1, 0.95, 0.05)
    d = _paired_bootstrap(Y, P, better, ["auroc", "brier"], 30, np.random.default_rng(3))
    assert len(d["auroc"]) > 0 and np.all(d["auroc"] > 0)  # b - a: the perfect score has the higher AUROC
    assert np.all(d["brier"] < 0)                          # and the lower Brier score
    # the first draw equals the metrics on that resample computed directly
    counts = np.bincount(np.random.default_rng(3).integers(0, len(Y), len(Y)), minlength=len(Y))
    yr, pa, pb = np.repeat(Y, counts), np.repeat(P, counts), np.repeat(better, counts)
    if len(set(yr)) == 2:
        assert d["auroc"][0] == pytest.approx(sk.roc_auc_score(yr, pb) - sk.roc_auc_score(yr, pa), abs=1e-12)
