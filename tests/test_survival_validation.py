"""Milestone 1 survival checks (validation checklist 1.1 / 1.2), against survival::survfit reference values.

Reference data: 12 subjects with an event at time 0, tied events, a tie of events and censoring at the same time, and both
event types. Reference values were computed once with R's survival package (survfit, log-log and plain intervals, and the
multi-state Aalen-Johansen fit) and are pasted here, so the test needs no R.
"""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from omop_etl.survival import estimate_cif, estimate_km_survival, fine_gray_estimator

REF = pd.DataFrame({"time": [0, 1, 2, 2, 2, 3, 4, 4, 5, 6, 7, 8], "status": [1, 1, 0, 1, 2, 2, 1, 0, 2, 0, 1, 0]})
# survfit(Surv(time, status > 0) ~ 1): time, n.risk, n.event, surv, Greenwood SE of S, 95% plain CI, 95% log-log CI, 80% log-log CI
T = [0, 1, 2, 3, 4, 5, 6, 7, 8]
N_RISK = [12, 11, 10, 7, 6, 4, 3, 2, 1]
N_EVENT = [1, 1, 2, 1, 1, 1, 0, 1, 0]
SURV = [0.9166667, 0.8333333, 0.6666667, 0.5714286, 0.4761905, 0.3571429, 0.3571429, 0.1785714, 0.1785714]
SE = [0.07978559, 0.10758287, 0.13608276, 0.14621895, 0.14968563, 0.15242214, 0.15242214, 0.14748561, 0.14748561]
LL95_LO = [0.53897718, 0.48171494, 0.33701893, 0.25380278, 0.18228999, 0.09826535, 0.09826535, 0.01217169, 0.01217169]
LL95_HI = [0.9878256, 0.9555094, 0.8597118, 0.7958127, 0.7236870, 0.6332246, 0.6332246, 0.5100706, 0.5100706]
LL80_LO = [0.7308396, 0.6364867, 0.4616511, 0.3658627, 0.2788882, 0.1735361, 0.1735361, 0.0413949, 0.0413949]
LL80_HI = [0.9761440, 0.9290653, 0.8084024, 0.7323786, 0.6498040, 0.5459069, 0.5459069, 0.3937803, 0.3937803]
# survfit(Surv(time, factor(status, 0:2)) ~ 1)$pstate: Aalen-Johansen cumulative incidence
CIF1 = [0.08333333, 0.16666667, 0.25, 0.25, 0.3452381, 0.3452381, 0.3452381, 0.52380952, 0.52380952]
CIF2 = [0.0, 0.0, 0.08333333, 0.17857143, 0.17857143, 0.29761905, 0.29761905, 0.29761905, 0.29761905]
# survfit multi-state $std.err (infinitesimal jackknife) and log-interval bounds for the primary CIF
CIF1_SE = [0.07978559231, 0.10758287073, 0.125, 0.125, 0.14074520726, 0.14074520726, 0.14074520726, 0.17515389981, 0.17515389981]
CIF2_SE = [0.0, 0.0, 0.07978559231, 0.11487147929, 0.11487147929, 0.14586659115, 0.14586659115, 0.14586659115, 0.14586659115]
CIF1_LO = [0.01276013656, 0.04703276554, 0.09382946435, 0.09382946435, 0.15527604651, 0.15527604651, 0.15527604651, 0.27198478035, 0.27198478035]
CIF1_HI = [0.5442296335, 0.5906048148, 0.6661020654, 0.6661020654, 0.7675964521, 0.7675964521, 0.7675964521, 1.0, 1.0]
# cmprsk::crr(time, status, g, gtol = 1e-14): coefficient and sqrt(var), with g = 0, 1, 0, 1, ...
CRR_BETA, CRR_SE = -0.383807424521095, 0.847000199949529


def test_km_matches_survfit_with_time_zero_and_ties():
    tl = estimate_km_survival(REF).to_dataframe()
    assert tl["time"].tolist() == T  # the event at time 0 is its own row, not dropped
    assert tl["n_at_risk"].tolist() == N_RISK
    assert tl["n_events"].tolist() == N_EVENT
    np.testing.assert_allclose(tl["survival"], SURV, atol=1e-6)
    np.testing.assert_allclose(tl["std_err"], SE, atol=1e-6)
    np.testing.assert_allclose(tl["ci_lower"], LL95_LO, atol=1e-6)
    np.testing.assert_allclose(tl["ci_upper"], LL95_HI, atol=1e-6)
    s = estimate_km_survival(REF).summary()
    assert s["n_events"] == 8 and s["n_censored"] == 4 and s["n_total"] == 12


def test_alpha_sets_the_critical_value():
    tl = estimate_km_survival(REF, alpha=0.2).to_dataframe()
    np.testing.assert_allclose(tl["ci_lower"], LL80_LO, atol=1e-6)
    np.testing.assert_allclose(tl["ci_upper"], LL80_HI, atol=1e-6)
    lin = estimate_km_survival(REF, ci_type="linear", alpha=0.1).to_dataframe()
    z = 1.6448536269514722
    np.testing.assert_allclose(lin["ci_lower"], np.clip(np.array(SURV) - z * np.array(SE), 0, 1), atol=1e-6)
    wide = estimate_cif(REF, alpha=0.01).summary()
    narrow = estimate_cif(REF, alpha=0.5).summary()
    assert wide["cif_primary_30d_ci_lower"] < narrow["cif_primary_30d_ci_lower"]
    a = fine_gray_estimator(REF.assign(g=[0, 1] * 6), group_col="g", alpha=0.05)
    b = fine_gray_estimator(REF.assign(g=[0, 1] * 6), group_col="g", alpha=0.2)
    assert b.ci_lower > a.ci_lower and b.ci_upper < a.ci_upper and b.conf_level == pytest.approx(0.8)


@pytest.mark.parametrize("alpha", [0, 1, -0.1, 1.5, float("nan"), "x"])
def test_alpha_out_of_range_is_refused(alpha):
    with pytest.raises(ValueError, match="alpha"):
        estimate_km_survival(REF, alpha=alpha)


def test_cif_matches_aalen_johansen():
    tl = estimate_cif(REF).cif_table
    np.testing.assert_allclose(tl["cif_primary"], CIF1, atol=1e-6)
    np.testing.assert_allclose(tl["cif_competing"], CIF2, atol=1e-6)
    # each CIF is non-decreasing, and together they never pass 1 - S (all-cause)
    assert (np.diff(tl["cif_primary"]) >= -1e-12).all() and (np.diff(tl["cif_competing"]) >= -1e-12).all()
    np.testing.assert_allclose(tl["cif_primary"] + tl["cif_competing"], 1 - tl["survival"], atol=1e-9)


def test_cif_standard_errors_and_intervals_match_survfit():
    tl = estimate_cif(REF).cif_table
    np.testing.assert_allclose(tl["cif_primary_se"], CIF1_SE, atol=1e-9)
    np.testing.assert_allclose(tl["cif_competing_se"], CIF2_SE, atol=1e-9)
    np.testing.assert_allclose(tl["cif_primary_ci_lower"], CIF1_LO, atol=1e-9)
    np.testing.assert_allclose(tl["cif_primary_ci_upper"], CIF1_HI, atol=1e-9)
    assert (tl["cif_competing_ci_lower"] <= tl["cif_competing"]).all() and (tl["cif_competing"] <= tl["cif_competing_ci_upper"]).all()


def test_fine_gray_matches_cmprsk_crr():
    fg = fine_gray_estimator(REF.assign(g=[0, 1] * 6), group_col="g")
    assert fg.log_shr == pytest.approx(CRR_BETA, abs=1e-10)
    assert fg.std_err == pytest.approx(CRR_SE, abs=1e-10)
    # no covariate variation: no estimate rather than a made-up one
    overall = fine_gray_estimator(REF)
    assert overall.shr == 1.0 and np.isnan(overall.std_err) and np.isnan(overall.p_value)


def test_only_competing_events_are_not_counted_as_primary():
    df = pd.DataFrame({"time": [1, 2, 3, 4], "status": [2, 0, 2, 0]})
    s = estimate_cif(df).summary()
    assert s["cif_primary_30d"] == 0.0
    assert s["cif_competing_30d"] == pytest.approx(0.625)


def test_only_primary_events_give_one_minus_km():
    df = pd.DataFrame({"time": [1, 2, 3, 4], "status": [1, 0, 1, 0]})
    s = estimate_cif(df).summary()
    assert s["cif_primary_30d"] == pytest.approx(0.625) and s["cif_competing_30d"] == 0.0


def test_no_events_gives_zero_incidence():
    df = pd.DataFrame({"time": [1, 2, 3], "status": [0, 0, 0]})
    s = estimate_cif(df).summary()
    assert s["cif_primary_30d"] == 0.0 and s["cif_competing_30d"] == 0.0
    assert estimate_km_survival(df).summary()["final_survival"] == 1.0


def test_all_events_reach_zero_survival():
    df = pd.DataFrame({"time": [1, 2, 3], "status": [1, 1, 1]})
    tl = estimate_km_survival(df).to_dataframe()
    assert tl["survival"].iloc[-1] == 0.0 and tl["ci_lower"].iloc[-1] == 0.0
    assert np.isfinite(tl["std_err"]).all()


def test_custom_event_codes_are_honoured():
    df = REF.assign(status=REF["status"].map({0: 0, 1: 7, 2: 9}))
    tl = estimate_cif(df, event_code=7, competing_code=9).cif_table
    np.testing.assert_allclose(tl["cif_primary"], CIF1, atol=1e-6)
    np.testing.assert_allclose(tl["cif_competing"], CIF2, atol=1e-6)
    swapped = estimate_cif(REF, event_code=2, competing_code=1).cif_table
    np.testing.assert_allclose(swapped["cif_primary"], CIF2, atol=1e-6)
    with pytest.raises(ValueError, match="differ"):
        estimate_cif(REF, event_code=1, competing_code=1)


@pytest.mark.parametrize("times,statuses,match", [
    ([-1, 2], [1, 0], "negative"),
    ([np.nan, 2], [1, 0], "missing or non-finite"),
    ([np.inf, 2], [1, 0], "missing or non-finite"),
    ([1, 2], [3, 0], "unsupported code"),
    ([1, 2], [-1, 0], "unsupported code"),
    ([1, 2], [np.nan, 0], "whole-number"),
    ([1, 2], [0.5, 0], "whole-number"),
])
def test_bad_inputs_are_refused_not_dropped(times, statuses, match):
    df = pd.DataFrame({"time": times, "status": statuses})
    for fn in (estimate_km_survival, estimate_cif, fine_gray_estimator):
        with pytest.raises(ValueError, match=match):
            fn(df)


def test_censoring_tied_with_events_stays_in_the_risk_set():
    # at t = 2: 2 events and 1 censored among 10 at risk; the censored subject counts in the risk set at 2
    tl = estimate_km_survival(REF).to_dataframe().set_index("time")
    assert tl.loc[2, "n_at_risk"] == 10 and tl.loc[2, "n_censored"] == 1
    assert tl.loc[3, "n_at_risk"] == 7


# ---- gaps found by mutation testing (validation M5b) ------------------------------------------------------------------------

def test_linear_interval_upper_bound():
    lin = estimate_km_survival(REF, ci_type="linear", alpha=0.1).to_dataframe()
    z = 1.6448536269514722
    np.testing.assert_allclose(lin["ci_upper"], np.clip(np.array(SURV) + z * np.array(SE), 0, 1), atol=1e-6)


def test_cif_without_competing_events_mirrors_the_km_interval():
    df = REF.assign(status=REF["status"].replace(2, 0))
    km = estimate_km_survival(df).to_dataframe()
    tl = estimate_cif(df).cif_table
    np.testing.assert_allclose(tl["cif_primary"], 1 - km["survival"], atol=1e-12)
    np.testing.assert_allclose(tl["cif_primary_ci_lower"], 1 - km["ci_upper"], atol=1e-12)
    np.testing.assert_allclose(tl["cif_primary_ci_upper"], 1 - km["ci_lower"], atol=1e-12)


def test_day_30_summary_and_naive_km_bias():
    s = estimate_cif(REF).summary()
    assert s["cif_primary_30d"] == pytest.approx(CIF1[-1], abs=1e-6)       # all follow-up is within 30 days
    assert s["cif_competing_30d"] == pytest.approx(CIF2[-1], abs=1e-6)
    # 1 - KM with competing events censored overstates the primary incidence
    km_naive = 1 - estimate_km_survival(REF.assign(status=REF["status"].replace(2, 0))).to_dataframe()["survival"].iloc[-1]
    assert s["naive_km_30d"] == pytest.approx(km_naive, abs=1e-9)
    assert s["km_overestimation_bias_30d"] == pytest.approx(km_naive - CIF1[-1], abs=1e-6) and s["km_overestimation_bias_30d"] > 0


def test_fine_gray_counts_and_group_label():
    fg = fine_gray_estimator(REF.assign(g=["a", "b"] * 6), group_col="g")
    d = fg.to_dict() if hasattr(fg, "to_dict") else fg.summary()
    assert d["n_competing_events"] == 3
    assert fg.n_events == 5 and fg.group_name == "g (b vs a)"
    assert fg.log_shr == pytest.approx(CRR_BETA, abs=1e-10)  # string groups: the second level is the exposed group
