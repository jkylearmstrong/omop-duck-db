"""Propensity scores, weights and matching against WeightIt and MatchIt (validation checklist M2a/M2b).

Reference values come from R 4.3: ``WeightIt::weightit(method = "glm")`` (scores, ATE/ATT/stabilized weights, effective sample
sizes from its ``summary()``) and ``MatchIt::matchit(method = "nearest", distance = <logit PS>, caliper = 0.2,
std.caliper = TRUE, m.order = "largest")`` (matching weights, which say both which units are matched and how much each
counts). The script that made them is ``tests/testthat/test-propensity-reference.R``, which also compares live when the
packages are installed. The data are deterministic so both languages build the same rows."""

from __future__ import annotations

import warnings

import numpy as np
import pandas as pd
import pytest
from omop_etl.propensity import (
    generate_propensity_weights,
    match_nearest_neighbor,
    weight_diagnostics,
)


def _weighting_data() -> pd.DataFrame:
    i = np.arange(240)
    x1 = ((i * 37) % 101) / 50 - 1
    x2 = ((i * 13) % 7 < 3).astype(int)
    x3 = 20 + (i * 29) % 61
    lp = -0.3 + 0.9 * x1 - 0.6 * x2 + 0.03 * (x3 - 50)
    tr = (((i * 7919) % 1000) / 1000 < 1 / (1 + np.exp(-lp))).astype(int)
    return pd.DataFrame({"treatment": tr, "x1": x1, "x2": x2, "x3": x3})


def _matching_data() -> pd.DataFrame:
    j = np.arange(60)
    x = ((j * 43) % 89) / 30 - 1.5
    tr = (((j * 389) % 97) / 97 < 1 / (1 + np.exp(-(-1 + 1.1 * x)))).astype(int)
    lg = -1 + 1.1 * x + ((j * 17) % 11 - 5) / 20
    return pd.DataFrame({"tr": tr, "x": x, "ps": 1 / (1 + np.exp(-lg))})


# glm(treatment ~ x1 + x2 + x3, binomial) coefficients
GLM_COEF = {"(Intercept)": -1.28005571695011, "x1": 0.841683761347799, "x2": -0.733004516185614, "x3": 0.0234727654336043}
ROWS = [0, 1, 2, 49, 119, 239]
WEIGHTIT = {
    "propensity_score": [0.0843014087378, 0.413690914468, 0.722085129109, 0.414171708459, 0.365001451676, 0.545465745291],
    "iptw_ate": [11.8621979748, 1.7055850313, 3.5982241497, 2.41445752951, 2.73971513102, 2.20005420854],
    "iptw_att": [1, 0.705585031303, 2.5982241497, 1, 1, 1.20005420854],
    "iptw_stabilized_ate": [4.8437308397, 1.00913781019, 2.12894928857, 0.985903491217, 1.11871701183, 1.30169874006],
}
WEIGHT_SUMS = {"iptw_ate": 482.763336786, "iptw_att": 194.207317274, "iptw_stabilized_ate": 240.799704021}
# summary(weightit)$effective.sample.size: (group, weight) -> ESS
ESS = {(1, "iptw_ate"): 74.98055, (0, "iptw_ate"): 131.6347, (1, "iptw_att"): 98.0, (0, "iptw_att"): 95.76905}

_W = {
    (1, False): "0,1,0,1,0,1,0,1,0,1,0,1,1,1,1,1,1,1,1,0,1,0,1,0,1,0,1,0,1,0,1,0,1,0,1,0,1,0,0,0,0,0,0,0,0,1,0,1,0,1,0,1,0,1,0,1,0,1,0,1",
    (2, False): "0,1,0,1,0,1,0,1,0,1,0,1,1,1,1,0.6666666667,1,0.6666666667,1,0.6666666667,1,0,1,0,1,0,1,0,1.333333333,0,"
                "1.333333333,0,1.333333333,0,0.6666666667,0,0.6666666667,0,0.6666666667,0,0.6666666667,0,0.6666666667,0,"
                "0.6666666667,1.333333333,0,1.333333333,0,1.333333333,0,1.333333333,0,1.333333333,0,1.333333333,0,1.333333333,0,"
                "0.6666666667",
    (1, True): "0,1,0,1,0,1,0,1,0,1,0,1,1,1,1,0.8888888889,1,0,1,0,1,0,1,0,1,0,1,0,1.777777778,0,0.4444444444,0,0.4444444444,0,"
               "0.4444444444,0,0.4444444444,0,0,1,0,1,0,1,0,3.111111111,0,0.4444444444,0,0,0,0,0,0,0,0,0,0,0,0",
    (2, True): "0,1,0,1,0,1,0,1,0,1,0,1,1,1,1,0.6666666667,1,0.6666666667,1,0,1,0,1,0,1,0,1,0,1.333333333,0,0.3333333333,0,"
               "0.3333333333,0,0.6666666667,0,0.3333333333,0,0,1,0,1,0,1,0,3.333333333,0,2,0,0,0,0,0,0,0,1.333333333,0,"
               "0.3333333333,0,0.6666666667",
}
MATCHIT_WEIGHTS = {k: np.array([float(v) for v in s.split(",")]) for k, s in _W.items()}


def _fit(df: pd.DataFrame, **kw):
    return generate_propensity_weights(cohort_table=df, target_id=1, comparator_id=0, treatment_col="treatment",
                                       covariate_cols=["x1", "x2", "x3"], trim=kw.pop("trim", None), **kw)


def test_propensity_model_matches_glm_and_weightit():
    res = _fit(_weighting_data())
    assert res.converged
    assert res.n_truncated == 0
    for k, v in GLM_COEF.items():
        assert res.coefficients[k] == pytest.approx(v, abs=1e-8)
    for col, ref in WEIGHTIT.items():
        np.testing.assert_allclose(res.data[col].to_numpy()[ROWS], ref, rtol=1e-9)
    for col, ref in WEIGHT_SUMS.items():
        assert res.data[col].sum() == pytest.approx(ref, rel=1e-9)


def test_effective_sample_size_matches_weightit():
    diag = weight_diagnostics(_fit(_weighting_data()).data)
    for (g, col), ref in ESS.items():
        row = diag[(diag["group"] == g) & (diag["weight"] == col)].iloc[0]
        assert row["ess"] == pytest.approx(ref, abs=1e-4)
    assert set(diag.columns) >= {"sum_weights", "max_weight_share", "p99_weight", "share_outside_other_range"}


def test_truncation_is_counted_and_untruncated_scores_kept():
    res = _fit(_weighting_data(), trim=0.1)
    raw = res.data["propensity_score_untruncated"].to_numpy()
    assert res.n_truncated == int(np.sum((raw < 0.1) | (raw > 0.9))) > 0
    assert res.data["propensity_score"].between(0.1, 0.9).all()
    np.testing.assert_allclose(raw[ROWS], WEIGHTIT["propensity_score"], rtol=1e-9)


def test_overlap_share_outside_other_range():
    df = pd.DataFrame({"treatment": [1, 1, 1, 0, 0, 0], "propensity_score": [0.2, 0.5, 0.9, 0.1, 0.3, 0.6],
                       "iptw_ate": [5, 2, 1.1, 1.1, 1.4, 2.5]})
    d = weight_diagnostics(df, weight_cols=["iptw_ate"]).set_index("group")
    assert d.loc[1, "share_outside_other_range"] == pytest.approx(1 / 3)  # 0.9 > max control 0.6
    assert d.loc[0, "share_outside_other_range"] == pytest.approx(1 / 3)  # 0.1 < min treated 0.2
    assert d.loc[1, "ess"] == pytest.approx(8.1 ** 2 / (25 + 4 + 1.21))
    assert d.loc[1, "max_weight_share"] == pytest.approx(5 / 8.1)


def test_missing_covariates_warn_and_name_the_column():
    df = _weighting_data()
    df.loc[[3, 7], "x3"] = np.nan
    with pytest.warns(UserWarning, match=r"'x3': 2"):
        _fit(df)


def test_separation_warns():
    df = _weighting_data()
    df["x1"] = df["treatment"] * 5.0 + 0.01 * np.arange(len(df)) % 1
    with pytest.warns(UserWarning, match="separate"):
        _fit(df)


def test_no_warning_on_clean_data():
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        _fit(_weighting_data())


@pytest.mark.parametrize("ratio,replacement", sorted(MATCHIT_WEIGHTS))
def test_matching_weights_match_matchit(ratio, replacement):
    md = _matching_data()
    m, pairs = match_nearest_neighbor(md, "ps", "tr", caliper=0.2, ratio=ratio, replacement=replacement)
    w = np.zeros(len(md))
    w[m.index.to_numpy()] = m["match_weight"].to_numpy()
    np.testing.assert_allclose(w, MATCHIT_WEIGHTS[(ratio, replacement)], atol=1e-9)
    assert not pairs.empty


@pytest.mark.parametrize("ratio,replacement", sorted(MATCHIT_WEIGHTS))
def test_matching_does_not_depend_on_row_order(ratio, replacement):
    md = _matching_data()
    m1, _ = match_nearest_neighbor(md, "ps", "tr", 0.2, ratio, replacement)
    shuffled = md.sample(frac=1, random_state=11)
    m2, _ = match_nearest_neighbor(shuffled, "ps", "tr", 0.2, ratio, replacement)
    a = m1["match_weight"].sort_index()
    b = m2["match_weight"].sort_index()
    pd.testing.assert_index_equal(a.index, b.index)
    np.testing.assert_allclose(a.to_numpy(), b.to_numpy(), atol=1e-12)


def test_unmatched_treated_are_reported():
    md = _matching_data()
    m, _ = match_nearest_neighbor(md, "ps", "tr", caliper=0.2, ratio=1, replacement=False)
    n_matched_treated = int((md.loc[m.index, "tr"] == 1).sum())
    assert m.attrs["n_treated_unmatched"] == int(md["tr"].sum()) - n_matched_treated
    assert m.attrs["n_treated_unmatched"] > 0  # 28 treated, 32 controls, caliper 0.2: some treated go unmatched


# ---- gaps found by mutation testing (validation M5b) ------------------------------------------------------------------------

# MatchIt m.order = "smallest", 1:1 without replacement, same data
MATCHIT_SMALLEST = np.array([float(v) for v in (
    "0,1,0,1,0,1,0,1,0,1,0,1,0,1,0,1,0,1,1,0,1,0,0,0,1,0,1,0,1,0,1,0,1,0,1,0,1,0,0,0,0,0,0,1,0,1,0,1,0,1,0,0,0,0,0,1,0,1,0,0"
).split(",")])


def test_matching_smallest_first_matches_matchit():
    md = _matching_data()
    m, _ = match_nearest_neighbor(md, "ps", "tr", caliper=0.2, ratio=1, replacement=False, order="smallest")
    w = np.zeros(len(md))
    w[m.index.to_numpy()] = m["match_weight"].to_numpy()
    np.testing.assert_allclose(w, MATCHIT_SMALLEST, atol=1e-9)


def test_matching_with_one_group_empty_returns_nothing():
    md = _matching_data()
    m, pairs = match_nearest_neighbor(md[md["tr"] == 1], "ps", "tr")
    assert m.empty and pairs.empty and {"matched", "match_weight"} <= set(m.columns)


def test_truncation_bounds_both_ends():
    res = _fit(_weighting_data(), trim=0.25)
    raw = res.data["propensity_score_untruncated"]
    assert raw.max() > 0.75 and raw.min() < 0.25  # both ends are truncated
    assert res.data["propensity_score"].max() == pytest.approx(0.75) and res.data["propensity_score"].min() == pytest.approx(0.25)
    assert res.n_truncated == int(((raw < 0.25) | (raw > 0.75)).sum())


def test_constant_covariate_does_not_break_the_model():
    df = _weighting_data().assign(x4=7.0)
    res = generate_propensity_weights(cohort_table=df, target_id=1, comparator_id=0, treatment_col="treatment",
                                      covariate_cols=["x1", "x2", "x3", "x4"], trim=None)
    np.testing.assert_allclose(res.data["propensity_score"].to_numpy()[ROWS], WEIGHTIT["propensity_score"], rtol=1e-8)
