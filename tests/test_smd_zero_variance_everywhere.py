"""Review 2026-12-13, F1 follow-up: every SMD in the package uses the cobalt convention for a zero pooled SD.

Before: ``propensity`` gave 0, ``table1`` gave inf, ``table1_pooled`` and ``parity`` gave NaN for two different constants.
Now all fall back to the SD of both groups together, as ``cobalt::col_w_smd`` 5.1.0 (continuous: n - 1 variance; binary:
p(1 - p) of the combined proportion). Reference values from cobalt 5.1.0:
``col_w_smd(cbind(x = rep(c(1, 0), each = 5)), rep(c(1, 0), each = 5), std = TRUE, bin.vars = FALSE)`` = 1.8973666 and
``bin.vars = TRUE`` = 2.0. R side: ``tests/testthat/test-smd-zero-variance-everywhere.R``.
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from omop_etl import _smd
from omop_etl.parity import audit_matrix_parity
from omop_etl.table1 import _calc_smd_binary, _calc_smd_continuous
from omop_etl.table1_pooled import build_table1, summarize_table1_site

COBALT_CONT, COBALT_BIN = 1.8973666, 2.0


def test_helpers_match_cobalt():
    assert _smd.smd_continuous(1.0, 0.0, 5, 0.0, 0.0, 5) == pytest.approx(COBALT_CONT, abs=1e-6)
    assert _smd.smd_binary(1.0, 5, 0.0, 5) == pytest.approx(COBALT_BIN)
    assert _smd.smd_continuous(2.0, 0.0, 5, 2.0, 0.0, 5) == 0.0
    assert _smd.smd_binary(1.0, 5, 1.0, 5) == 0.0
    # the whole-sample variance from summaries equals the variance of the concatenated data
    x1, x0 = np.array([1.0, 2.0, 4.0]), np.array([3.0, 3.5, 7.0, 9.0])
    v = _smd.whole_sample_var(x1.mean(), x1.std(ddof=1), 3, x0.mean(), x0.std(ddof=1), 4)
    assert v == pytest.approx(np.var(np.r_[x1, x0], ddof=1))


def test_ordinary_values_unchanged():
    assert _smd.smd_continuous(1.0, 1.0, 10, 0.0, 1.0, 10) == pytest.approx(1.0)
    assert _smd.smd_binary(0.5, 10, 0.3, 10) == pytest.approx(0.2 / math.sqrt((0.25 + 0.21) / 2))


def test_table1_separated_constants():
    assert _calc_smd_continuous(pd.Series([1.0] * 5), pd.Series([0.0] * 5)) == pytest.approx(COBALT_CONT, abs=1e-6)
    assert _calc_smd_binary(1.0, 0.0, 5, 5) == pytest.approx(COBALT_BIN)
    assert _calc_smd_continuous(pd.Series([3.0] * 5), pd.Series([3.0] * 5)) == 0.0


def test_table1_pooled_separated_constants_are_not_nan():
    df = pd.DataFrame({"g": ["a"] * 20 + ["b"] * 20, "x": [1.0] * 20 + [0.0] * 20, "flag": [1] * 20 + [0] * 20})
    t = build_table1(summarize_table1_site(df, continuous=["x"], binary=["flag"], group_col="g"), min_cell=None)
    num = t.attrs["numeric"].set_index("variable")["SMD"]
    expected_cont = 1.0 / np.std(df["x"], ddof=1)
    assert abs(num["x"]) == pytest.approx(expected_cont, abs=1e-6)
    assert abs(num["flag"]) == pytest.approx(2.0)


def test_parity_separated_constants_are_not_nan():
    legacy = pd.DataFrame({"id": range(10), "v": [1.0] * 10})
    omop = pd.DataFrame({"id": range(10), "v": [0.0] * 10})
    audit = audit_matrix_parity(legacy, omop, "id", min_cell=None)
    row = audit.ledger.set_index("column").loc["v"]
    smd = float(row["smd"])
    assert np.isfinite(smd) and abs(smd) == pytest.approx(1.0 / np.std(np.r_[np.ones(10), np.zeros(10)], ddof=1))
