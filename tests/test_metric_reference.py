"""Milestone 1 reference tests (validation checklist 1.4): every AUROC / AUPRC implementation in the package agrees with
scikit-learn on scores with many ties, and does not depend on row order. ``model_ablation`` (including its weighted bootstrap
form) is covered in ``test_auprc_ties.py``; the challenger, LOSO and study-report metrics call scikit-learn directly."""
from __future__ import annotations

import numpy as np
import pytest

sk = pytest.importorskip("sklearn.metrics")

from omop_etl.ml import _calc_auroc_pure  # noqa: E402
from omop_etl.telemetry import auroc_delong, average_precision  # noqa: E402
from omop_etl.transport import _auprc, _auroc  # noqa: E402

AUPRC = {"telemetry.average_precision": average_precision, "transport._auprc": _auprc}
AUROC = {"telemetry.auroc_delong": lambda y, p: auroc_delong(y, p)[0], "transport._auroc": _auroc,
         "ml._calc_auroc_pure": _calc_auroc_pure}


def _cases():
    for seed in range(200):
        r = np.random.default_rng(seed)
        n = int(r.integers(5, 80))
        y = r.integers(0, 2, n)
        if y.min() == y.max():
            continue
        # one decimal: most scores are tied; every 7th case all scores tied
        p = np.full(n, 0.3) if seed % 7 == 0 else np.round(r.random(n), 1)
        yield seed, y, p


@pytest.mark.parametrize("name", sorted(AUPRC))
def test_auprc_matches_sklearn_with_ties_and_any_row_order(name):
    f = AUPRC[name]
    for seed, y, p in _cases():
        ref = sk.average_precision_score(y, p)
        assert f(y, p) == pytest.approx(ref, abs=1e-12), seed
        perm = np.random.default_rng(seed + 1).permutation(len(y))
        assert f(y[perm], p[perm]) == pytest.approx(ref, abs=1e-12), seed


@pytest.mark.parametrize("name", sorted(AUROC))
def test_auroc_matches_sklearn_with_ties_and_any_row_order(name):
    f = AUROC[name]
    for seed, y, p in _cases():
        ref = sk.roc_auc_score(y, p)
        assert f(y, p) == pytest.approx(ref, abs=1e-12), seed
        perm = np.random.default_rng(seed + 1).permutation(len(y))
        assert f(y[perm], p[perm]) == pytest.approx(ref, abs=1e-12), seed


def test_known_values():
    y = np.array([0, 0, 1, 1])
    p = np.array([0.1, 0.4, 0.35, 0.8])
    for f in AUROC.values():
        assert f(y, p) == pytest.approx(0.75)
    for f in AUPRC.values():
        assert f(y, p) == pytest.approx(0.8333333333333333)
    # all scores tied: AUROC 0.5, AUPRC = prevalence
    t = np.full(4, 0.5)
    for f in AUROC.values():
        assert f(y, t) == pytest.approx(0.5)
    for f in AUPRC.values():
        assert f(y, t) == pytest.approx(0.5)


def test_single_class_auroc_is_not_reported_as_a_number_by_transport():
    assert np.isnan(_auroc(np.zeros(5, int), np.linspace(0, 1, 5)))
    assert np.isnan(_auprc(np.zeros(5, int), np.linspace(0, 1, 5)))
