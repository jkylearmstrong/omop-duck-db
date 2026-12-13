"""Validation M2d: calibration, Brier and decision curves against independent references.

Calibration slope / intercept / SEs and calibration-in-the-large: R ``glm(y ~ qlogis(p), binomial)`` and
``glm(y ~ 1 + offset(qlogis(p)), binomial)`` on a deterministic data set that both languages build the same way (values pasted
below; ``tests/testthat/test-calibration-reference.R`` uses the same ones). Net benefit: hand calculation (Vickers 2006).
"""
from __future__ import annotations

import numpy as np
import pytest

from omop_etl.ml import _fit_logistic_calibration, decision_curve_analysis
from omop_etl.telemetry import calibration_fit

I = np.arange(400)
P = ((I * 37) % 97 + 1) / 100
Y = (((I * 7919) % 100) < 90 * P + 3).astype(int)
GLM_INTERCEPT, GLM_SLOPE = -0.2088866227980246, 0.8481193303619333
GLM_INTERCEPT_SE, GLM_SLOPE_SE = 0.1170012496008871, 0.0969927691620511
GLM_CITL = -0.223209167849713
BRIER = 0.1838455


def test_calibration_fit_matches_glm():
    assert Y.sum() == 180
    c = calibration_fit(Y, P)
    assert c["intercept"] == pytest.approx(GLM_INTERCEPT, abs=1e-8)
    assert c["slope"] == pytest.approx(GLM_SLOPE, abs=1e-8)
    assert c["intercept_se"] == pytest.approx(GLM_INTERCEPT_SE, abs=1e-6)
    assert c["slope_se"] == pytest.approx(GLM_SLOPE_SE, abs=1e-6)
    assert c["citl"] == pytest.approx(GLM_CITL, abs=1e-8)


def test_transport_calibration_matches_glm():
    a, b = _fit_logistic_calibration(Y.astype(float), P)
    assert a == pytest.approx(GLM_INTERCEPT, abs=1e-5) and b == pytest.approx(GLM_SLOPE, abs=1e-5)


def test_perfectly_calibrated_predictions_give_slope_one():
    rng = np.random.default_rng(0)
    p = rng.uniform(0.02, 0.98, 20000)
    y = (rng.random(20000) < p).astype(int)
    c = calibration_fit(y, p)
    assert c["slope"] == pytest.approx(1.0, abs=4 * c["slope_se"])
    assert c["citl"] == pytest.approx(0.0, abs=0.05)


def test_brier_matches_sklearn():
    sk = pytest.importorskip("sklearn.metrics")
    from omop_etl.transport import _metrics
    assert _metrics(Y, P, [])["brier"] == pytest.approx(sk.brier_score_loss(Y, P), abs=1e-12)
    assert sk.brier_score_loss(Y, P) == pytest.approx(BRIER, abs=1e-7)


def test_net_benefit_hand_calculation():
    y = [1, 1, 0, 0, 1, 0]
    p = [0.9, 0.4, 0.35, 0.2, 0.1, 0.6]
    nb = decision_curve_analysis(y, p, threshold_range=(0.3, 0.3)).net_benefit.iloc[0]
    # p >= 0.3 treats rows 0, 1, 2, 5: TP 2, FP 2; odds 0.3 / 0.7
    assert nb["model"] == pytest.approx(2 / 6 - 2 / 6 * 0.3 / 0.7)
    assert nb["all"] == pytest.approx(0.5 - 0.5 * 0.3 / 0.7)
    assert nb["none"] == 0.0
    assert nb["standardized_net_benefit"] == pytest.approx(nb["model"] / 0.5)
    # harm shifts both strategies by the same amount
    h = decision_curve_analysis(y, p, threshold_range=(0.3, 0.3), harm=0.05).net_benefit.iloc[0]
    assert h["model"] == pytest.approx(nb["model"] - 0.05) and h["all"] == pytest.approx(nb["all"] - 0.05)


def test_net_benefit_is_row_order_free():
    rng = np.random.default_rng(1)
    y = rng.integers(0, 2, 300)
    p = np.round(rng.random(300), 2)
    a = decision_curve_analysis(y, p).net_benefit
    perm = rng.permutation(300)
    b = decision_curve_analysis(y[perm], p[perm]).net_benefit
    np.testing.assert_allclose(a["model"], b["model"], atol=1e-15)


@pytest.mark.parametrize("y,p", [([1, 0, 1], [0.2, np.nan, 0.4]), ([1, 0, 1], [0.2, np.inf, 0.4]), ([1, 0, 1], [0.2, 1.4, 0.4]),
                                 ([1, 2, 1], [0.2, 0.3, 0.4]), ([1, np.nan, 1], [0.2, 0.3, 0.4])])
def test_missing_or_invalid_predictions_are_refused(y, p):
    with pytest.raises(ValueError):
        decision_curve_analysis(y, p)
    with pytest.raises(ValueError):
        calibration_fit(np.asarray(y, float), np.asarray(p, float))
