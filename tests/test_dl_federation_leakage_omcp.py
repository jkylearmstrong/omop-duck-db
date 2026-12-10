"""Unit tests for leakage_linter, site_drift, meds_femr, grud, deep_survival, flower_federation, patient_generator, and omcp_server."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from omop_etl.deep_models import ARCHS, make_mlp_fit_predict
from omop_etl.deep_survival import fit_predict_deephit, fit_predict_deepsurv
from omop_etl.flower_federation import run_flower_simulation
from omop_etl.leakage_linter import lint_feature_spec, lint_feature_sql
from omop_etl.meds_femr import export_omop_to_meds, to_femr_patients
from omop_etl.omcp_server import OmcpSecurityError, OmcpToolkit, validate_omcp_sql
from omop_etl.patient_generator import (
    generate_patient_generator_fixture,
    load_patient_generator,
)
from omop_etl.site_drift import (
    audit_site_missingness_and_prevalence,
    compute_covariate_drift,
)


def test_leakage_linter_catches_temporal_and_sql_leakage():
    spec = {
        "features": {
            "hba1c_mean": {"lookback_days": 365, "window_end_days": 0},
            "future_lab": {"lookback_days": -30},
            "post_discharge_dx": {"window_end_days": 14, "post_index": True},
            "bad_sql": {"sql": "SELECT * FROM measurement WHERE measurement_date > index_date"},
            "readmitted_flag": {"lookback_days": 30},
        }
    }
    report = lint_feature_spec(spec)
    assert not report.passed
    assert report.n_errors >= 4
    assert report.n_warnings >= 1
    with pytest.raises(ValueError, match="Pre-flight leakage lint failed"):
        report.raise_if_failed()

    clean_sql = lint_feature_sql(
        "SELECT person_id, AVG(value_as_number) FROM measurement WHERE measurement_date <= index_date"
    )
    assert clean_sql == []


def test_site_missingness_and_covariate_drift():
    rng = np.random.default_rng(7)
    n = 120
    site_a = pd.DataFrame(
        {
            "discharge_status": ["Home"] * n,
            "med_metformin": rng.binomial(1, 0.45, size=n),
            "hba1c": rng.normal(7.5, 1.0, size=n),
        }
    )
    site_b = pd.DataFrame(
        {
            "discharge_status": ["Unknown"] * 60 + ["Home"] * 60,
            "med_metformin": rng.binomial(1, 0.05, size=n),
            "hba1c": rng.normal(7.6, 1.0, size=n),
        }
    )
    audit = audit_site_missingness_and_prevalence({"site_a": site_a, "site_b": site_b})
    assert not audit.passed
    metrics = {(f.site, f.feature, f.metric) for f in audit.flags}
    assert ("site_b", "discharge_status", "missingness_outlier") in metrics
    assert ("site_b", "med_metformin", "prevalence_outlier") in metrics

    ref = pd.DataFrame({"hba1c": rng.normal(7.0, 1.0, size=300), "site": ["A"] * 300})
    cur = pd.DataFrame({"hba1c": rng.normal(9.5, 1.0, size=300), "site": ["A"] * 300})
    cur.loc[:60, "hba1c"] = np.nan
    drift = compute_covariate_drift(ref, cur)
    assert not drift.passed
    assert "hba1c" in drift.flagged_features


def test_patient_generator_meds_femr_and_omcp(tmp_path: Path):
    pg_dir = generate_patient_generator_fixture(tmp_path / "pg", n_persons=25, file_format="parquet")
    db_path = tmp_path / "pg_omop.duckdb"
    res = load_patient_generator(pg_dir, db_path)
    assert res.tables_loaded["person"] == 25
    assert res.total_rows == 100

    meds_res = export_omop_to_meds(db_path, tmp_path / "meds")
    assert meds_res.n_subjects == 25
    assert meds_res.n_events >= 50
    meta = json.loads(meds_res.metadata_path.read_text(encoding="utf-8"))
    assert meta["n_subjects"] == 25

    femr_patients = to_femr_patients(meds_res.output_dir)
    assert len(femr_patients) == 25
    assert all("events" in p and len(p["events"]) >= 2 for p in femr_patients)

    toolkit = OmcpToolkit(db_path, min_cell_count=5)
    assert "person" in toolkit.list_omop_tables()
    cols = {c["column_name"] for c in toolkit.describe_omop_table("person")}
    assert "person_source_value" not in cols

    with pytest.raises(OmcpSecurityError):
        validate_omcp_sql("DROP TABLE person")
    with pytest.raises(OmcpSecurityError):
        validate_omcp_sql("SELECT person_source_value FROM person")
    with pytest.raises(OmcpSecurityError):
        validate_omcp_sql("SELECT * FROM read_parquet('secret.parquet')")

    agg = toolkit.safe_aggregate_query(
        "SELECT gender_concept_id, COUNT(*) AS n_patients FROM person GROUP BY gender_concept_id"
    )
    assert len(agg) >= 1
    miss = toolkit.site_missingness_summary("person", "year_of_birth")
    assert miss["n_total"] == 25
    assert miss["missing_rate"] == 0.0


def test_grud_deep_survival_and_flower_simulation():
    pytest.importorskip("torch")
    assert "grud" in ARCHS
    rng = np.random.default_rng(11)
    n, steps, chans = 60, 5, 3
    x_dense = rng.normal(size=(n, 4)).astype(np.float32)
    row_ids = np.arange(n, dtype=np.float32)[:, None]
    x_with_row = np.hstack([x_dense, row_ids])
    y = (x_dense[:, 0] + rng.normal(0, 0.5, size=n) > 0).astype(np.float32)

    obs = rng.normal(size=(n, steps, chans)).astype(np.float32)
    obs_mask = rng.binomial(1, 0.7, size=(n, steps, chans)).astype(np.float32)
    fit_predict = make_mlp_fit_predict(
        arch="grud",
        obs=obs,
        obs_mask=obs_mask,
        epochs=4,
        batch_size=16,
        hidden=(16,),
        d_model=8,
        patience=2,
        val_fraction=0.2,
    )
    probs = fit_predict(x_with_row[:45], y[:45], x_with_row[45:])
    assert probs.shape == (15,)
    assert np.all((probs >= 0.0) & (probs <= 1.0))

    time = rng.uniform(1.0, 30.0, size=n).astype(np.float32)
    event_bin = rng.binomial(1, 0.5, size=n)
    surv_res = fit_predict_deepsurv(
        x_dense[:45], time[:45], event_bin[:45], x_dense[45:], epochs=5, hidden=(16,)
    )
    assert surv_res.risk_scores.shape == (15,)

    event_cr = rng.choice([0, 1, 2], size=n, p=[0.4, 0.4, 0.2])
    hit_res = fit_predict_deephit(
        x_dense[:45], time[:45], event_cr[:45], x_dense[45:], n_bins=5, epochs=5, hidden=(16,)
    )
    assert hit_res.cif.shape == (15, 2, 5)
    assert np.all(hit_res.cif >= 0.0) and np.all(hit_res.cif <= 1.0001)

    import torch.nn as nn

    def _factory():
        return nn.Sequential(nn.Linear(4, 8), nn.ReLU(), nn.Linear(8, 1))

    sites = {
        "site_a": (x_dense[:20], y[:20], x_dense[20:30], y[20:30]),
        "site_b": (x_dense[30:50], y[30:50], x_dense[50:], y[50:]),
    }
    fed = run_flower_simulation(sites, _factory, num_rounds=2, local_epochs=2, proximal_mu=0.01, backend="local")
    assert fed.backend == "local_fedavg"
    assert len(fed.history) == 2
    assert fed.history[-1].total_examples == 40


def test_deephit_is_not_constant_when_most_stays_are_censored_at_the_horizon():
    """Regression: with ~90% censored at day 30, quantile bins over all times collapsed and the CIF at the horizon was ~1 for everyone."""
    pytest.importorskip("torch")
    from sklearn.metrics import roc_auc_score

    rng = np.random.default_rng(0)
    n = 3000
    x = rng.normal(size=(n, 4)).astype(np.float32)
    risk = 1 / (1 + np.exp(-(x[:, 0] * 1.5 - 2.4)))
    event = (rng.random(n) < risk).astype(int)
    time = np.where(event == 1, rng.integers(1, 31, n), 30).astype(np.float32)
    res = fit_predict_deephit(x[:2000], time[:2000], event[:2000], x[2000:], n_bins=5, epochs=40, hidden=(16,))
    p30 = res.cif[:, 0, -1]
    assert p30.std() > 0.01 and 0.05 < p30.mean() < 0.35          # event rate ~0.15; it was ~1.0 for every stay
    assert roc_auc_score(event[2000:], p30) > 0.65
    assert res.time_bins[-1] > 30 and np.all(np.diff(res.time_bins) > 0)
