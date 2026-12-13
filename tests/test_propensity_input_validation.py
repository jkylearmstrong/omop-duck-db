"""Review 2026-12-13 (second review, findings 1 and 6): SMD with zero pooled variance and propensity input checks.

Finding 1: a covariate that is constant within each group but differs between the groups has a pooled SD of 0. It used to
report SMD 0 ("balanced"). The convention now follows ``cobalt::col_w_smd`` (cobalt 5.1.0): a zero pooled SD is replaced by
the SD of the whole sample. Reference values below were computed with ``cobalt::col_w_smd(..., std = TRUE,
s.d.denom = "pooled", bin.vars = FALSE)``; ``tests/testthat/test-propensity-input-validation.R`` holds the R side and the
live comparison with ``cobalt``.

Finding 6: one group only, the same id for target and comparator, and ``trim`` outside [0, 0.5) are refused.
"""

from __future__ import annotations

import math
import warnings

import numpy as np
import pandas as pd
import pytest

from omop_etl.propensity import _calculate_smd, consortium_propensity_score, generate_propensity_weights


def _cohort(n: int = 60, seed: int = 1) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    z = np.array([1] * (n // 2) + [2] * (n // 2))
    age = rng.normal(60, 10, n) + (z == 1) * 3
    return pd.DataFrame({"subject_id": np.arange(n), "cohort_definition_id": z, "age": age})


# --- Finding 1 -------------------------------------------------------------------------------------------------------------


# cobalt 5.1.0: col_w_smd(cbind(sep = rep(c(1, 0), each = 5)), rep(c(1, 0), each = 5), std = TRUE, bin.vars = FALSE)
COBALT_SEPARATED_5_5 = 1.8973666


def test_perfectly_separated_constant_is_not_balanced():
    smd, m_t, m_c, sd = _calculate_smd(np.ones(5), np.zeros(5))
    assert (m_t, m_c) == (1.0, 0.0)
    assert sd == pytest.approx(np.std(np.r_[np.ones(5), np.zeros(5)], ddof=1))
    assert smd == pytest.approx(COBALT_SEPARATED_5_5, abs=1e-6)


def test_identical_constant_reports_zero():
    smd, *_ = _calculate_smd(np.ones(5), np.ones(5))
    assert smd == 0.0


def test_zero_denominator_with_a_difference_is_never_zero():
    # Guard: a caller that passes a zero denominator with different means gets inf, not 0.
    smd, *_ = _calculate_smd(np.ones(3), np.zeros(3), w_target=np.ones(3), w_comp=np.full(3, 2.0), pooled_sd=0.0)
    assert math.isinf(smd)
    smd0, *_ = _calculate_smd(np.ones(3), np.ones(3), w_target=np.ones(3), w_comp=np.full(3, 2.0), pooled_sd=0.0)
    assert smd0 == 0.0


def test_ordinary_smd_unchanged():
    x_t, x_c = np.array([1.0, 2.0, 3.0, 4.0]), np.array([2.0, 3.0, 4.0, 5.0])
    sd = math.sqrt((np.var(x_t, ddof=1) + np.var(x_c, ddof=1)) / 2)
    smd, *_ = _calculate_smd(x_t, x_c)
    assert smd == pytest.approx(1.0 / sd)


def test_separated_covariate_fails_balance_in_the_table():
    df = _cohort()
    df["flag"] = (df["cohort_definition_id"] == 1).astype(float)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        res = generate_propensity_weights(cohort_table=df, covariate_cols=["age", "flag"])
    row = res.balance.set_index("covariate").loc["flag"]
    expected = 1.0 / np.std(df["flag"], ddof=1)  # whole-sample SD, as cobalt
    assert row["pre_smd"] == pytest.approx(expected, abs=1e-4)
    # weighting cannot move constants: the weighted means are still 1 and 0, over the same denominator
    assert row["post_smd_ate"] == pytest.approx(expected, abs=1e-4) and row["post_smd_att"] == pytest.approx(expected, abs=1e-4)
    assert res.max_post_smd > 0.1


def test_constant_in_both_groups_stays_zero_in_the_table():
    df = _cohort()
    df["const"] = 1.0
    res = generate_propensity_weights(cohort_table=df, covariate_cols=["age", "const"])
    row = res.balance.set_index("covariate").loc["const"]
    assert row["pre_smd"] == 0.0 and row["post_smd_ate"] == 0.0


def test_love_plot_handles_infinite_smd():
    from omop_etl.propensity import plot_love_plot

    bal = pd.DataFrame({"covariate": ["a", "b"], "pre_smd": [0.3, float("inf")], "post_smd": [0.05, float("inf")]})
    svg = plot_love_plot(bal)
    assert "nan" not in svg.lower()


def test_reconciliation_smd_separated_constant_is_not_zero():
    from omop_etl import reconciliation

    a, b = pd.Series(np.ones(5)), pd.Series(np.zeros(5))
    assert reconciliation._smd_two_samples(a, b, 1.0, 0.0, 0.0) == pytest.approx(COBALT_SEPARATED_5_5, abs=1e-6)
    assert reconciliation._smd_two_samples(a, a, 1.0, 1.0, 0.0) == 0.0


# --- Finding 6 -------------------------------------------------------------------------------------------------------------


def test_one_group_only_is_refused():
    df = _cohort()
    df = df[df["cohort_definition_id"] == 1]
    with pytest.raises(ValueError, match="both"):
        generate_propensity_weights(cohort_table=df, covariate_cols=["age"])


def test_same_target_and_comparator_id_is_refused():
    with pytest.raises(ValueError, match="differ"):
        generate_propensity_weights(cohort_table=_cohort(), target_id=1, comparator_id=1, covariate_cols=["age"])


@pytest.mark.parametrize("trim", [-0.01, 0.5, 0.7, float("nan"), "0.1"])
def test_invalid_trim_is_refused(trim):
    with pytest.raises(ValueError, match="trim"):
        generate_propensity_weights(cohort_table=_cohort(), covariate_cols=["age"], trim=trim)


@pytest.mark.parametrize("trim", [None, 0, 0.0, 0.01, 0.499])
def test_valid_trim_boundaries_are_accepted(trim):
    res = generate_propensity_weights(cohort_table=_cohort(), covariate_cols=["age"], trim=trim)
    ps = res.data["propensity_score"]
    if trim:
        assert ps.min() >= trim and ps.max() <= 1 - trim
    assert ps.nunique() > 1


def test_consortium_refuses_invalid_trim_and_one_group():
    df = _cohort().rename(columns={"cohort_definition_id": "treatment"})
    df["treatment"] = (df["treatment"] == 1).astype(int)
    with pytest.raises(ValueError, match="trim"):
        consortium_propensity_score(cohort_table=df, covariate_cols=["age"], trim=0.7)
    with pytest.raises(ValueError, match="both"):
        consortium_propensity_score(cohort_table=df[df["treatment"] == 1], covariate_cols=["age"])
