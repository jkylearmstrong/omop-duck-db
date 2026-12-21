"""Unit tests for ChronoSite-Net and the Unified LOSO Arena (all need PyTorch)."""

from __future__ import annotations

import numpy as np
import pytest

from omop_etl.chronosite_net import (
    CLINICAL_AXES,
    HORIZON_NAMES,
    fit_predict_chronosite,
)
from omop_etl.loso_arena import run_loso_arena
from omop_etl.synthetic_benchmark import generate_multisite_synthetic_benchmark

pytest.importorskip("torch")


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


def test_chronosite_is_calibrated_after_upsampled_training():
    # E29 regression: trained on a 50/50 sample made by repeating minority rows, ChronoSite-Net memorised them
    # (temporal hold-out slope 0.33). Early stopping on distinct rows keeps the slope near 1 after the prevalence shift.
    from sklearn.linear_model import LogisticRegression
    from sklearn.metrics import roc_auc_score

    rng = np.random.default_rng(1)
    n, k = 6000, 10
    x = rng.normal(size=(n, k)).astype(np.float32)
    s = rng.choice(["a", "b", "c", "d"], size=n)
    off = {"a": 0.0, "b": 0.6, "c": -0.4, "d": 0.3}
    logit = -2.2 + 0.9 * x[:, 0] - 0.6 * x[:, 1] + 0.4 * x[:, 2] + np.array([off[v] for v in s])
    x[rng.random((n, k)) < 0.15] = np.nan
    y = (rng.random(n) < 1 / (1 + np.exp(-logit))).astype(np.float32)
    tr, te = np.arange(4500), np.arange(4500, n)
    pos, neg = tr[y[tr] == 1], tr[y[tr] == 0]
    idx = np.concatenate([neg, rng.choice(pos, len(neg))])
    res_p = fit_predict_chronosite(x[idx], y[idx], s[idx], x[te], sites_test=s[te], epochs=35, recalibrate="platt")
    assert res_p.calibration["method"] == "platt" and 0.25 <= float(res_p.calibration["slope"]) <= 4.0
    p = res_p.probabilities_30d
    prev = y[tr].mean()
    odds = p / (1 - p) * prev / (1 - prev)
    q = odds / (1 + odds)
    lp = np.log(q / (1 - q)).reshape(-1, 1)
    slope = float(LogisticRegression(C=1e6).fit(lp, y[te]).coef_[0, 0])
    assert roc_auc_score(y[te], q) > 0.70
    assert 0.80 < slope < 1.25  # post-hoc validation Platt recalibration lands cleanly around 1.0
    assert 0.85 < y[te].mean() / q.mean() < 1.20
    assert np.allclose(res_p.horizon_probs[:, :3].sum(axis=1), p, atol=1e-5)

    res_t = fit_predict_chronosite(x[idx], y[idx], s[idx], x[te], sites_test=s[te], epochs=20, recalibrate="temperature")
    assert res_t.calibration["method"] == "temperature" and "temperature" in res_t.calibration


def test_chronosite_with_intrastay_tokens_and_arena_tabm():
    rng = np.random.default_rng(7)
    bench = generate_multisite_synthetic_benchmark(n_per_site=90, seed=7)
    df = bench.data
    tok = rng.integers(3, 18, size=(len(df), 6, 8), dtype=np.int64)
    tr_m = (df["site"] != "site_e").to_numpy()
    te_m = ~tr_m
    res = fit_predict_chronosite(
        df.loc[tr_m, bench.feature_cols].to_numpy(dtype=np.float32),
        df.loc[tr_m, bench.target_col].to_numpy(dtype=np.float32),
        df.loc[tr_m, bench.site_col].to_numpy(),
        df.loc[te_m, bench.feature_cols].to_numpy(dtype=np.float32),
        tokens_train=tok[tr_m],
        tokens_test=tok[te_m],
        d_clin=24,
        d_token=12,
        epochs=6,
    )
    assert res.probabilities_30d.shape == (int(te_m.sum()),)
    arena = run_loso_arena(
        df,
        bench.feature_cols,
        models=("tabm", "chronosite_zeroshot"),
        random_state=7,
    )
    assert set(arena.summary["model"]) == {"tabm", "chronosite_zeroshot"}
