"""Unit tests for domain_adapt, conformal, concept_graph, tabular_pretrain, causal_audit, and synthetic_benchmark."""

from __future__ import annotations

import numpy as np
import pandas as pd

from omop_etl.causal_audit import discover_error_slices, estimate_ate_aipw
from omop_etl.concept_graph import (
    build_semantic_concept_embeddings,
    rollup_concepts_by_ancestor,
)
from omop_etl.conformal import MondrianConformalClassifier
from omop_etl.domain_adapt import (
    fit_predict_dann,
    fit_predict_groupdro,
    fit_predict_site_adapters,
)
from omop_etl.site_drift import audit_site_missingness_and_prevalence
from omop_etl.synthetic_benchmark import generate_multisite_synthetic_benchmark
from omop_etl.tabular_pretrain import (
    fit_predict_realmlp,
    pretrain_next_event_encoder,
)


def test_synthetic_benchmark_and_domain_adaptation():
    bench = generate_multisite_synthetic_benchmark(n_per_site=120, seed=7)
    df = bench.data
    assert set(df["site"].unique()) == {"site_a", "site_b", "site_c", "site_d", "site_e"}

    # Verify site_b missingness & metformin prevalence shifts are caught by site_drift
    site_frames = {s: g for s, g in df.groupby("site")}
    audit = audit_site_missingness_and_prevalence(site_frames)
    assert not audit.passed
    flags = {(f.site, f.feature, f.metric) for f in audit.flags}
    assert ("site_b", "discharge_status", "missingness_outlier") in flags
    assert ("site_b", "med_metformin", "prevalence_outlier") in flags

    train_df = df[df["site"] != "site_e"].reset_index(drop=True)
    test_df = df[df["site"] == "site_e"].reset_index(drop=True)

    x_tr = train_df[bench.feature_cols].to_numpy()
    y_tr = train_df[bench.target_col].to_numpy()
    s_tr = train_df[bench.site_col].to_numpy()
    x_te = test_df[bench.feature_cols].to_numpy()

    dro = fit_predict_groupdro(x_tr, y_tr, s_tr, x_te, epochs=6, hidden=(16,))
    assert dro.probabilities.shape == (len(test_df),)
    assert abs(sum(dro.site_weights.values()) - 1.0) < 1e-5

    dann = fit_predict_dann(x_tr, y_tr, s_tr, x_te, epochs=6, hidden=(16,))
    assert dann.probabilities.shape == (len(test_df),)

    ad = fit_predict_site_adapters(
        x_tr, y_tr, x_te[:40], test_df[bench.target_col].to_numpy()[:40], x_te[40:],
        epochs_base=6, epochs_adapt=5, hidden=(16,),
    )
    assert ad.probabilities.shape == (len(test_df) - 40,)


def test_mondrian_conformal_and_concept_graph():
    rng = np.random.default_rng(13)
    n = 200
    probs_cal = rng.uniform(0.05, 0.95, size=n)
    y_cal = (probs_cal > 0.5).astype(int)
    sites_cal = np.array(["site_a"] * 100 + ["site_b"] * 100)

    cp = MondrianConformalClassifier(alpha=0.10, min_site_n=20).fit(probs_cal, y_cal, sites_cal)
    res = cp.predict_sets(probs_cal, sites_cal)
    cov = res.evaluate_coverage(y_cal, sites_cal)
    assert len(cov) == 2
    assert (cov["coverage"] >= 0.85).all()

    patient_concepts = pd.DataFrame(
        {"person_id": [1, 1, 2], "concept_id": [201826, 443767, 201826]}
    )
    ancestors = pd.DataFrame(
        {
            "descendant_concept_id": [201826, 443767],
            "ancestor_concept_id": [201820, 201820],
            "min_levels_of_separation": [1, 2],
        }
    )
    rolled = rollup_concepts_by_ancestor(patient_concepts, ancestors)
    assert len(rolled) == 2
    assert set(rolled["ancestor_concept_id"]) == {201820}

    ids, emb = build_semantic_concept_embeddings(
        {201826: "Type 2 diabetes mellitus", 443767: "Disorder due to diabetes mellitus", 999: "Fracture of femur"},
        dim=32,
    )
    assert emb.shape == (3, 32)
    sim_dm = float(np.dot(emb[1], emb[2]))  # 201826 vs 443767
    sim_fx = float(np.dot(emb[0], emb[1]))  # 999 vs 201826
    assert sim_dm > sim_fx


def test_realmlp_pretrain_and_causal_audit():
    rng = np.random.default_rng(21)
    n = 180
    x_tr = rng.normal(size=(n, 5)).astype(np.float32)
    y_tr = (x_tr[:, 0] - 0.5 * x_tr[:, 1] > 0).astype(np.float32)
    probs = fit_predict_realmlp(x_tr[:140], y_tr[:140], x_tr[140:], epochs=6, width=32, n_blocks=1)
    assert probs.shape == (40,)
    assert np.all((probs >= 0.0) & (probs <= 1.0))

    meds_df = pd.DataFrame(
        {
            "subject_id": [1, 1, 1, 2, 2, 3, 3, 3],
            "time": pd.date_range("2020-01-01", periods=8, freq="D"),
            "code": ["VISIT/9201", "CONDITION/201826", "DRUG/1503297", "VISIT/9201", "CONDITION/201826", "VISIT/9201", "MEASUREMENT/3004410", "DRUG/1503297"],
        }
    )
    pre = pretrain_next_event_encoder(meds_df, epochs=3, d_model=16)
    assert pre.n_sequences == 3
    assert pre.embeddings.shape[1] == 16

    # Causal audit (AIPW) + error slices
    age = rng.normal(60, 10, size=n)
    bmi = rng.normal(30, 5, size=n)
    treat = (rng.random(n) < 1 / (1 + np.exp(-(0.05 * (age - 60))))).astype(int)
    outcome = (rng.random(n) < 1 / (1 + np.exp(-(-1.0 + 0.04 * (age - 60) - 0.6 * treat)))).astype(int)
    df = pd.DataFrame({"age": age, "bmi": bmi, "metformin": treat, "readmitted": outcome})
    ate = estimate_ate_aipw(df, treatment_col="metformin", outcome_col="readmitted", confounder_cols=["age", "bmi"])
    assert ate.ate < 0.0
    assert ate.ci_low <= ate.ate <= ate.ci_high

    p_hat = np.clip(0.2 + 0.4 * outcome + rng.normal(0, 0.1, size=n), 0.01, 0.99)
    slices = discover_error_slices(df, outcome, p_hat, slice_cols=["age", "metformin"], min_slice_n=25)
    assert not slices.empty
    assert "oe_ratio" in slices.columns
