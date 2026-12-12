"""Regression tests for post-merge P1 fixes (OMCP, GRU-D capture, linter, drift, MEDS, AIPW, slices)."""
import duckdb
import numpy as np
import pandas as pd
import pytest

from omop_etl.causal_audit import discover_error_slices, estimate_ate_aipw
from omop_etl.leakage_linter import lint_feature_spec
from omop_etl.meds_femr import extract_meds_events
from omop_etl.omcp_server import OmcpSecurityError, OmcpToolkit, validate_omcp_sql
from omop_etl.site_drift import audit_site_missingness_and_prevalence


def test_omcp_blocks_select_star_and_file_from(tmp_path):
    with pytest.raises(OmcpSecurityError, match="SELECT \\*"):
        validate_omcp_sql("SELECT * FROM person")
    with pytest.raises(OmcpSecurityError, match="file-reading"):
        validate_omcp_sql("SELECT a FROM '/tmp/secret.csv'")

    db_path = tmp_path / "cdm.duckdb"
    con = duckdb.connect(str(db_path))
    con.execute("CREATE TABLE person (person_id BIGINT, gender_concept_id INT)")
    con.execute("INSERT INTO person VALUES (1, 8507), (2, 8507), (3, 8532)")
    con.close()

    tk = OmcpToolkit(db_path, min_cell_count=5)
    per_person = tk.safe_aggregate_query("SELECT person_id, AVG(gender_concept_id) AS g FROM person GROUP BY person_id ORDER BY person_id")
    assert per_person == [{"person_id": 1, "g": 8507.0}, {"person_id": 2, "g": 8507.0}, {"person_id": 3, "g": 8532.0}]
    rows = tk.safe_aggregate_query("SELECT gender_concept_id, COUNT(DISTINCT person_id) AS n_patients FROM person GROUP BY 1 ORDER BY 1")
    assert rows == [{"gender_concept_id": 8507, "n_patients": "<5"}, {"gender_concept_id": 8532, "n_patients": "<5"}]


def test_grud_capture_excludes_patient_buffers():
    torch = pytest.importorskip("torch")
    from omop_etl.deep_models import make_mlp_fit_predict

    rng = np.random.default_rng(0)
    X = rng.normal(size=(40, 4)).astype("float32")
    y = (rng.random(40) > 0.5).astype(int)
    obs = rng.normal(size=(40, 3, 2)).astype("float32")
    mask = np.ones_like(obs)
    cap = []
    fn = make_mlp_fit_predict(arch="grud", obs=obs, obs_mask=mask, epochs=2, capture=cap, random_state=1)
    fn(X[:30], y[:30], X[30:])
    assert len(cap) == 1
    state_keys = list(cap[0]["state"].keys())
    assert not any(k.endswith((".x_obs", ".m_obs", ".dt")) for k in state_keys)


def test_leakage_linter_catches_readmission_and_gte_and_duckdb_date_add():
    r1 = lint_feature_spec(
        {
            "readmission_30d": {"sql": "SELECT 1"},
            "death_flag": {"sql": "SELECT 1"},
            "mortality": {"sql": "SELECT 1"},
            "gte_feat": {"sql": "SELECT * FROM measurement WHERE measurement_date >= index_date"},
            "rev_feat": {"sql": "SELECT * FROM measurement WHERE index_date < measurement_date"},
            "duck_add": {"sql": "SELECT date_add(index_date, INTERVAL 30 DAY) FROM cohort"},
        }
    )
    flagged = {f.feature for f in r1.findings}
    assert {"readmission_30d", "death_flag", "mortality", "gte_feat", "rev_feat", "duck_add"} <= flagged


def test_single_site_all_missing_flags_failure():
    df = pd.DataFrame({"dead_col": [np.nan, np.nan, np.nan], "ok_col": [1.0, 2.0, 3.0]})
    rep = audit_site_missingness_and_prevalence({"site_a": df})
    assert not rep.passed
    assert any(f.feature == "dead_col" and f.metric == "all_missing" for f in rep.flags)


def test_meds_export_raises_on_missing_requested_table():
    con = duckdb.connect()
    con.execute("CREATE TABLE person (person_id BIGINT)")
    with pytest.raises(ValueError, match="not found"):
        extract_meds_events(con, tables=("condition_occurrence",))


def test_aipw_warns_and_falls_back_on_small_arm():
    rng = np.random.default_rng(7)
    n = 60
    df = pd.DataFrame(
        {
            "x1": rng.normal(size=n),
            "a": [1, 1, 1] + [0] * (n - 3),
            "y": rng.normal(loc=10.0, size=n),
        }
    )
    with pytest.warns(UserWarning, match="Fewer than 5 treated"):
        res = estimate_ate_aipw(df, treatment_col="a", outcome_col="y", confounder_cols=["x1"], n_splits=3)
    assert np.isfinite(res.ate)


def test_discover_error_slices_handles_filtered_dataframe():
    rng = np.random.default_rng(1)
    full = pd.DataFrame({"sex": ["M", "F"] * 50, "x": rng.normal(size=100)})
    sub = full.iloc[10:90]
    y = np.array(([0, 1] * 40), dtype=int)
    p = np.where(sub["sex"] == "F", 0.8, 0.2)
    out = discover_error_slices(sub, y, p, slice_cols=["sex"], min_slice_n=10)
    assert set(out["slice_value"]) == {"M", "F"}
    f_rate = float(out.loc[out["slice_value"] == "F", "event_rate"].iloc[0])
    m_rate = float(out.loc[out["slice_value"] == "M", "event_rate"].iloc[0])
    assert f_rate == pytest.approx(1.0)
    assert m_rate == pytest.approx(0.0)
