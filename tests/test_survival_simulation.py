"""Small, seeded run of scripts/validation/simulate_survival.py (validation checklist 1.5, M2c).

200 replicates per scenario, about 5 s. The bounds are loose (about 3 Monte Carlo standard errors around the nominal 95%)
so the test catches a broken estimator or interval, not small-sample noise. The full run is in
validation/results/survival_simulation.md."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

pytest.importorskip("tabulate")  # pandas.to_markdown, used by the script's report


def _load():
    path = Path(__file__).resolve().parents[1] / "scripts" / "validation" / "simulate_survival.py"
    spec = importlib.util.spec_from_file_location("simulate_survival", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_estimators_are_unbiased_and_intervals_cover():
    res = _load().run(reps=200, n=200, seed=7, alpha=0.05).set_index("scenario")
    assert set(res.index) == {"km", "cif", "fg_null", "fg_effect"}
    for name, row in res.iterrows():
        assert 0.90 <= row["coverage"] <= 0.99, name
        assert abs(row["mean_se"] / row["empirical_sd"] - 1) < 0.2, name  # reported SE tracks the real spread
    assert abs(res.loc["km", "bias"]) < 0.01 and abs(res.loc["cif", "bias"]) < 0.01
    assert abs(res.loc["fg_null", "bias"]) < 0.08 and abs(res.loc["fg_effect", "bias"]) < 0.08
