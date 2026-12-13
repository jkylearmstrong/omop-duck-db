"""Review 2026-12-13 (second review), findings 2 and 3.

Finding 2: ``fine_gray_estimator`` took the second sorted value of a multilevel ``group_col`` as exposed and pooled every
other value into the reference. A group column must now hold exactly two non-missing values; a missing column, missing
values, one level or three or more levels are refused (no silent collapse).

Finding 3: a custom ``alpha`` was labelled "95%" in ``FineGrayResult.summary()`` and in the plots. The level is now carried
in every result (``conf_level``) and used in summary keys and plot labels. R side:
``tests/testthat/test-survival-group-and-conf-level.R``.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from omop_etl.survival import estimate_cif, estimate_km_survival, fine_gray_estimator, plot_cif


def _data(n: int = 120) -> pd.DataFrame:
    i = np.arange(n)
    return pd.DataFrame({
        "time_days": 1 + (i * 7) % 30,
        "status": (i * 5) % 3,
        "grp": np.where(i % 2 == 0, "a", "b"),
        "three": np.array(["a", "b", "c"])[i % 3],
    })


# --- Finding 2 -------------------------------------------------------------------------------------------------------------


def test_binary_group_still_fits():
    res = fine_gray_estimator(_data(), group_col="grp")
    assert res.group_name == "grp (b vs a)" and np.isfinite(res.shr)


def test_three_level_group_is_refused():
    with pytest.raises(ValueError, match="exactly two"):
        fine_gray_estimator(_data(), group_col="three")


def test_one_level_group_is_refused():
    df = _data()
    df["grp"] = "a"
    with pytest.raises(ValueError, match="exactly two"):
        fine_gray_estimator(df, group_col="grp")


def test_missing_group_values_are_refused():
    df = _data()
    df["grp"] = df["grp"].astype(object)
    df.loc[3, "grp"] = None
    with pytest.raises(ValueError, match="missing"):
        fine_gray_estimator(df, group_col="grp")
    df["num"] = np.where(np.arange(len(df)) % 2 == 0, 0.0, 1.0)
    df.loc[5, "num"] = np.nan
    with pytest.raises(ValueError, match="missing"):
        fine_gray_estimator(df, group_col="num")


def test_unknown_group_column_is_refused():
    with pytest.raises(ValueError, match="not found"):
        fine_gray_estimator(_data(), group_col="no_such_column")


# --- Finding 3 -------------------------------------------------------------------------------------------------------------


def test_fine_gray_summary_labels_the_level():
    s80 = fine_gray_estimator(_data(), group_col="grp", alpha=0.2).summary()
    assert s80["conf_level"] == pytest.approx(0.8)
    assert "ci_lower_95" not in s80 and "ci_upper_95" not in s80
    assert s80["ci_lower_80"] == s80["ci_lower"] and s80["ci_upper_80"] == s80["ci_upper"]
    s95 = fine_gray_estimator(_data(), group_col="grp").summary()
    assert s95["ci_lower_95"] == s95["ci_lower"]  # default keys unchanged
    s975 = fine_gray_estimator(_data(), group_col="grp", alpha=0.025).summary()
    assert "ci_lower_97.5" in s975


def test_km_and_cif_summaries_carry_the_level():
    assert estimate_km_survival(_data(), alpha=0.2).summary()["conf_level"] == pytest.approx(0.8)
    assert estimate_cif(_data(), alpha=0.1).summary()["conf_level"] == pytest.approx(0.9)
    assert estimate_km_survival(_data()).summary()["conf_level"] == pytest.approx(0.95)


def _legend_labels(fig) -> list[str]:
    return [t.get_text() for ax in fig.axes for t in ax.get_legend().get_texts()]


def test_plots_label_the_level():
    pytest.importorskip("matplotlib")
    import matplotlib

    matplotlib.use("Agg")
    km = estimate_km_survival(_data().assign(status=lambda d: (d["status"] == 1).astype(int)), alpha=0.2)
    labels = _legend_labels(km.plot())
    assert "80% CI" in labels and not any("95%" in x for x in labels)
    cif = estimate_cif(_data(), alpha=0.1)
    labels = _legend_labels(plot_cif(cif))
    assert any("90% CI" in x for x in labels) and not any("95%" in x for x in labels)
