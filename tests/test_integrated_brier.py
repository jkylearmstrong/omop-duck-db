"""omop_etl.integrated_brier on made-up stays."""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "python"))

from omop_etl.integrated_brier import integrated_brier, readmitted_by_day, spread_risks  # noqa: E402


def made_up(seed, n=300, horizon=30, leavers=True):
    """Days with many ties, also on day 0 and on the last day."""
    rng = np.random.default_rng(seed)
    x = rng.random(n)
    back, dead, gone = rng.geometric(0.005 + 0.03 * x) - 1, rng.geometric(0.01, n) - 1, rng.geometric(0.02, n) - 1 if leavers else np.full(n, 999)
    end = np.minimum(np.minimum(back, dead), horizon)
    status = np.where(np.minimum(back, dead) > horizon, 0, np.where(back <= dead, 1, 2))
    status, end = np.where(gone < end, 0, status), np.minimum(gone, end)
    risks = 1 - (1 - 0.03 * x[:, None]) ** np.arange(1, horizon + 1)
    return end, status, risks


def by_hand(end, status, risks, horizon=30):
    """The definition again, one stay and one day at a time."""
    n, total = len(end), 0.0

    def followed(s):  # share still followed on day s
        g = 1.0
        for u in range(s):
            left = sum(1 for e, k in zip(end, status) if e == u and k == 0)
            still = sum(1 for e, k in zip(end, status) if e > u or (e == u and k == 0))
            g *= 1 - left / still if still else 1
        return g

    g = [followed(s) for s in range(horizon + 1)]
    for t in range(1, horizon + 1):
        for i in range(n):
            if status[i] != 0 and end[i] <= t:
                y, w = float(status[i] == 1), 1 / g[end[i]]
            elif end[i] >= t:
                y, w = 0.0, 1 / g[t]
            else:
                continue
            total += w * (risks[i][t - 1] - y) ** 2
    return total / n / horizon


@pytest.mark.parametrize("seed", range(4))
def test_the_score_is_its_definition(seed):
    end, status, risks = made_up(seed)
    assert {0, 1, 2} == set(status) and (end == 0).any()
    assert integrated_brier(end, status, risks).score == pytest.approx(by_hand(end, status, risks), rel=1e-12)


def test_a_small_example_worked_out_on_paper():
    # three days. A comes back on day 2, B dies on day 1, C is followed to the end, D leaves after day 1.
    end, status = [2, 1, 3, 1], [1, 2, 0, 0]
    risks = np.array([[0.1, 0.5, 0.6], [0.2, 0.2, 0.2], [0.0, 0.1, 0.1], [0.3, 0.3, 0.3]])
    # after day 1, 1 of the 3 stays that had not ended is gone: G(2) = G(3) = 2/3, weight 1.5
    day1 = (0.01 + 0.04 + 0.0 + 0.09) / 4
    day2 = (1.5 * 0.25 + 0.04 + 1.5 * 0.01) / 4
    day3 = (1.5 * 0.16 + 0.04 + 1.5 * 0.01) / 4
    got = integrated_brier(end, status, risks, 3)
    assert got.days["brier"].tolist() == pytest.approx([day1, day2, day3])
    assert got.score == pytest.approx((day1 + day2 + day3) / 3)
    assert got.days["known"].tolist() == [1.0, 0.75, 0.75]


def test_without_early_leavers_the_last_day_is_the_ordinary_brier_score():
    end, status, risks = made_up(7, leavers=False)
    got = integrated_brier(end, status, risks)
    assert got.days["brier"].iloc[-1] == pytest.approx(np.mean((risks[:, -1] - (status == 1)) ** 2))
    assert (got.days["known"] == 1).all()


def test_a_death_is_not_a_readmission_and_not_a_leaver():
    risks = np.full((2, 5), 0.0)
    assert integrated_brier([5, 1], [0, 2], risks, 5).score == 0
    assert integrated_brier([5, 1], [0, 1], risks, 5).score == 0.5
    assert integrated_brier([5, 1], [0, 0], risks, 5).days["known"].tolist() == [1, .5, .5, .5, .5]


def test_shares_are_the_aalen_johansen_estimate():
    pytest.importorskip("scipy")
    from omop_etl.survival import estimate_cif

    end, status, _ = made_up(3, n=500)
    # estimate_cif takes the same follow-up; the share by day t is its last value up to t
    curve = estimate_cif(pd.DataFrame({"time_days": end, "status": status})).cif_table
    col = next(c for c in curve.columns if c.startswith("cif"))
    at = [curve.loc[curve["time"] <= t, col].iloc[-1] for t in range(1, 31)]
    assert readmitted_by_day(end, status) == pytest.approx(at, abs=1e-6)


def test_the_true_risks_win():
    rng = np.random.default_rng(11)
    x = rng.choice([0.01, 0.05], 20000)
    back, gone = rng.geometric(x), rng.geometric(0.02, len(x))
    end, status = np.minimum(np.minimum(back, gone), 30), np.where((back <= gone) & (back <= 30), 1, 0)
    true = 1 - (1 - x[:, None]) ** np.arange(1, 31)
    best = integrated_brier(end, status, true)
    assert best.score < best.same_for_all
    assert best.score < integrated_brier(end, status, true ** 1.3).score and best.score < integrated_brier(end, status, true ** 0.7).score
    # the weights undo the early leaving: nearly the score on complete follow-up
    full = integrated_brier(np.minimum(back, 30), np.where(back <= 30, 1, 0), true)
    assert best.score == pytest.approx(full.score, rel=0.03)


def test_one_risk_spread_over_the_days():
    end, status, risks = made_up(5)
    course = readmitted_by_day(end, status)
    curves = spread_risks(risks[:, -1], course)
    assert curves[:, -1] == pytest.approx(risks[:, -1]) and (np.diff(curves, axis=1) >= 0).all()
    integrated_brier(end, status, curves)
    for risk, earlier in (([1.2], course), ([0.1], [0.0, 0.0]), ([0.1], [0.2, 0.1]), ([np.nan], course)):
        with pytest.raises(ValueError):
            spread_risks(risk, earlier)


def test_what_is_refused():
    ok = dict(day=[1, 3], status=[1, 0], risks=np.full((2, 3), 0.2), horizon=3)
    integrated_brier(**ok)
    nan, falls = np.full((2, 3), 0.2), np.full((2, 3), 0.2)
    nan[0, 1], falls[0, 2] = np.nan, 0.1
    for bad in (dict(day=[-1, 3]), dict(day=[1.5, 3]), dict(day=[1, np.nan]), dict(status=[3, 0]), dict(status=[1]), dict(risks=nan), dict(risks=falls),
                dict(risks=np.full((2, 3), 1.1)), dict(risks=np.full((2, 2), 0.2)), dict(horizon=0), dict(day=[1, 2]), dict(day=[1, 0], status=[0, 0])):
        with pytest.raises(ValueError):
            integrated_brier(**{**ok, **bad})
