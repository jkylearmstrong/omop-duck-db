"""Unit tests for ChronoSite-Net and the Unified LOSO Arena."""

from __future__ import annotations

import numpy as np

from omop_etl.chronosite_net import (
    CLINICAL_AXES,
    HORIZON_NAMES,
    fit_predict_chronosite,
)
from omop_etl.loso_arena import run_loso_arena
from omop_etl.synthetic_benchmark import generate_multisite_synthetic_benchmark


def test_chronosite_net_zeroshot_and_fewshot():
    bench = generate_multisite_synthetic_benchmark(n_per_site=100, seed=42)
    df = bench.data
    tr = df[df["site"] != "site_e"].reset_index(drop=True)
    te = df[df["site"] == "site_e"].reset_index(drop=True)

    x_tr = tr[bench.feature_cols].to_numpy(dtype=np.float32)
    y_tr = tr[bench.target_col].to_numpy(dtype=np.float32)
    s_tr = tr[bench.site_col].to_numpy()
    x_te = te[bench.feature_cols].to_numpy(dtype=np.float32)
    y_te = te[bench.target_col].to_numpy(dtype=np.float32)

    res_zs = fit_predict_chronosite(x_tr, y_tr, s_tr, x_te, d_clin=24, epochs=8)
    assert res_zs.probabilities_30d.shape == (len(te),)
    assert res_zs.horizon_probs.shape == (len(te), len(HORIZON_NAMES))
    assert res_zs.concept_axes.shape == (len(te), len(CLINICAL_AXES))
    assert np.all((res_zs.probabilities_30d >= 0.0) & (res_zs.probabilities_30d <= 1.0))

    res_fs = fit_predict_chronosite(
        x_tr, y_tr, s_tr, x_te[30:], x_adapt=x_te[:30], y_adapt=y_te[:30],
        d_clin=24, epochs=8, adapt_epochs=6,
    )
    assert res_fs.probabilities_30d.shape == (len(te) - 30,)


def test_loso_arena_end_to_end():
    bench = generate_multisite_synthetic_benchmark(n_per_site=120, seed=99)
    arena = run_loso_arena(
        bench.data,
        bench.feature_cols,
        models=("logreg", "histgbm", "realmlp", "chronosite_zeroshot", "chronosite_fewshot"),
        fewshot_n=30,
        random_state=99,
    )
    assert set(arena.summary["model"]) == {
        "logreg",
        "histgbm",
        "realmlp",
        "chronosite_zeroshot",
        "chronosite_fewshot",
    }
    assert len(arena.per_site) == 5 * 5
    assert arena.summary["mean_auroc"].between(0.5, 1.0).all()
