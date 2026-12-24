"""0.39.0: deep arm A (residual network) and the temporal-gate evaluation of a challenger against the champion's comparator bundle."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "python"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
pytest.importorskip("sklearn")
xgboost = pytest.importorskip("xgboost")
pytest.importorskip("pyarrow")
torch = pytest.importorskip("torch")

from omop_etl import challenger as ch  # noqa: E402
from omop_etl import deep_models as dm  # noqa: E402
from omop_etl import registry as R  # noqa: E402
from omop_etl import study_report as sr  # noqa: E402
from omop_etl.champion import export_study_bundle  # noqa: E402
from test_study_report import make_cohort  # noqa: E402

CUTOFF = "2020-01-01"


@pytest.fixture(scope="module")
def cohort():
    return make_cohort(n=1500)


@pytest.fixture(scope="module")
def comparator(cohort, tmp_path_factory):
    out = tmp_path_factory.mktemp("bundle")
    export_study_bundle(cohort, out, config="300 trees, lr 0.05, depth 6", holdout_cutoff=CUTOFF, check_rows=300)
    return out


def _fast(arch="mlp", **kw):
    return dm.make_mlp_fit_predict(arch=arch, epochs=3, hidden=(16,), width=16, blocks=1, batch_size=128, device="cpu", **kw)


def test_resnet_learns_and_is_seeded():
    rng = np.random.default_rng(0)
    x = rng.normal(size=(800, 6))
    y = (x[:, 0] + 0.5 * x[:, 1] + rng.normal(scale=0.7, size=800) > 0).astype(int)
    p1 = _fast("resnet", random_state=1)(x[:600], y[:600], x[600:])
    p2 = _fast("resnet", random_state=1)(x[:600], y[:600], x[600:])
    assert p1.shape == (200,) and np.allclose(p1, p2)
    assert sr.classification_metrics(y[600:], p1)["auc_raw"] > 0.75
    with pytest.raises(ValueError, match="arch"):
        dm.make_mlp_fit_predict(arch="transformer")


def test_default_architecture_unchanged():
    assert dm.make_mlp_fit_predict(device="cpu").__name__ == "mlp"
    assert dm.make_mlp_fit_predict(arch="resnet", device="cpu").__name__ == "resnet"


def test_temporal_split_and_prevalence_shift(cohort):
    tr, te = ch.temporal_split_rows(cohort, CUTOFF)
    assert len(tr) + len(te) == len(cohort) and (pd.to_datetime(cohort["admit_date"]).iloc[te] >= pd.Timestamp(CUTOFF)).all()
    with pytest.raises(ch.ChallengerError, match="no training or no held-out"):
        ch.temporal_split_rows(cohort, "2099-01-01")
    p = np.array([0.2, 0.5, 0.8])
    assert np.allclose(ch.prevalence_shift(p, 0.5, 0.5), p)
    assert (ch.prevalence_shift(p, 0.1, 0.5) < p).all()


def test_heldout_report_fields():
    rng = np.random.default_rng(1)
    p = rng.uniform(0.01, 0.6, 3000)
    y = (rng.random(3000) < p).astype(int)
    r = ch.heldout_report(y, p)
    assert {"auroc", "auprc", "brier", "slope", "intercept", "oe_ratio", "sensitivity_top10", "ppv_top10", "n", "event_rate"} <= set(r)
    assert 0.5 < r["auroc"] < 1 and 0.8 < r["oe_ratio"] < 1.2


def test_fit_temporal_challenger_scores_same_rows_as_champion(cohort, comparator):
    res = ch.fit_temporal_challenger(cohort, _fast(), cutoff=CUTOFF, champion_bundle=comparator, name="mlp")
    sc = res["scores"]
    tr, te = ch.temporal_split_rows(cohort, CUTOFF)
    assert len(sc) == len(te) and list(sc["visit_occurrence_id"]) == list(cohort["visit_occurrence_id"].iloc[te])
    assert {"person_id", "site_anon", "y", "p_challenger", "p_champion"} <= set(sc.columns) and "site_source" not in sc.columns
    assert sc[["p_challenger", "p_champion"]].apply(lambda s: s.between(0, 1).all()).all()
    assert set(res["report"]) == {"mlp", "champion"} and res["provenance"]["heldout_share"] == pytest.approx(len(te) / len(cohort), abs=1e-4)
    gate = R.check_promotion(sc["y"], sc["p_champion"], sc["p_challenger"], sites=sc["site_anon"], criteria={"n_boot": 50})
    assert "checks" in gate and gate["passed"] in (True, False)


def test_benchmark_guard(cohort):
    X, y = sr.prepare_model_matrix(cohort)
    good = {"feature_spec_sha256": ch._feature_sha(X), "n": len(y)}
    ch.fit_temporal_challenger(cohort, _fast(), cutoff=CUTOFF, benchmark_manifest=good)
    with pytest.raises(ch.ChallengerError, match="not the benchmark"):
        ch.fit_temporal_challenger(cohort, _fast(), cutoff=CUTOFF, benchmark_manifest={**good, "feature_spec_sha256": "0" * 64})
    with pytest.raises(ch.ChallengerError, match="number of stays"):
        ch.fit_temporal_challenger(cohort, _fast(), cutoff=CUTOFF, benchmark_manifest={**good, "n": len(y) + 1})


def test_champion_feature_mismatch_refused(cohort, comparator):
    with pytest.raises(ch.ChallengerError, match="not the modelling matrix"):
        ch.fit_temporal_challenger(cohort.drop(columns=["lab_x"]), _fast(), cutoff=CUTOFF, champion_bundle=comparator)


def test_load_study_frame_rebuilds_pooled_frame(cohort, tmp_path):
    for site, d in cohort.groupby("site_source"):
        d.to_parquet(tmp_path / f"features_{site.replace(' ', '')}.parquet")
        d.head(3).to_parquet(tmp_path / f"features_all_{site.replace(' ', '')}.parquet")  # sensitivity frames are not the analysed rows
    run = tmp_path / "Study_run.json"
    run.write_text(json.dumps({"decisions": {}}))
    got = ch.load_study_frame(tmp_path, run)
    assert len(got) == len(cohort) and set(got["visit_occurrence_id"]) == set(cohort["visit_occurrence_id"])
    with pytest.raises(ch.ChallengerError, match="no features"):
        ch.load_study_frame(tmp_path / "empty", {})


def test_run_challenger_script_end_to_end(cohort, comparator, tmp_path, capsys):
    for site, d in cohort.groupby("site_source"):
        d.to_parquet(tmp_path / f"features_{site.replace(' ', '')}.parquet")
    run = tmp_path / "Study_run.json"
    run.write_text(json.dumps({"decisions": {}}))
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import run_challenger

    out = tmp_path / "out"
    rc = run_challenger.main(["--private-dir", str(tmp_path), "--run-json", str(run), "--champion-bundle", str(comparator), "--cutoff", CUTOFF,
                              "--archs", "mlp", "resnet", "--epochs", "2", "--hidden", "16", "--width", "16", "--blocks", "1",
                              "--device", "cpu", "--n-boot", "50", "--blend", "--seeds", "1", "2", "--out-dir", str(out)])
    assert rc == 0
    for arch in ("mlp", "resnet", "blend_mlp", "blend_resnet", "blend_all"):
        rep = json.loads((out / f"{arch}_report.json").read_text())
        assert rep["arch"] == arch and set(rep["heldout"]) == {arch, "champion"} and rep["gate_passed"] in (True, False)
        assert (out / f"{arch}_heldout_scores.parquet").is_file()
        assert "person_id" not in json.dumps(rep)  # the report is aggregate: no row-level value or id column
    assert "promotion gate" in capsys.readouterr().out


def test_early_stopping_slice_never_shares_a_row_with_training():
    """A 50/50 training sample repeats minority rows; a validation slice holding a copy of a training row rewards memorising (C381)."""
    rng = np.random.default_rng(3)
    x = rng.normal(size=(300, 5))
    y = (rng.random(300) < 0.1).astype(int)
    xb = x[sr.balanced_training_indices(y, random_state=0)]  # repeats positives
    assert len(np.unique(xb, axis=0)) < len(xb)
    va, tr = dm._validation_split(xb, 0.2, np.random.default_rng(1))
    assert len(va) > 0 and len(va) + len(tr) == len(xb)
    assert not {r.tobytes() for r in xb[va]} & {r.tobytes() for r in xb[tr]}
    assert len(dm._validation_split(xb[:10], 0.2, np.random.default_rng(1))[0]) == 0  # tiny samples: no validation slice


def test_blend_probabilities():
    a, b = np.array([0.1, 0.5]), np.array([0.3, 0.9])
    assert np.allclose(ch.blend_probabilities(a, b), [0.2, 0.7])
    assert np.allclose(ch.blend_probabilities(a, b, weights=[3, 1]), [0.15, 0.6])
    with pytest.raises(ValueError, match="weights"):
        ch.blend_probabilities(a, b, weights=[1])
    with pytest.raises(ValueError, match="weights"):
        ch.blend_probabilities(a, b, weights=[-1, 2])


def _tokens_for(cohort, y, days=4, per_day=5, signal=True):
    """Token array carrying outcome signal: token 7 appears on day 0 more often in readmitted stays."""
    rng = np.random.default_rng(0)
    t = np.full((len(cohort), days, per_day), 3, dtype="int32")
    t[:, 0, 0] = 6
    hit = (y.to_numpy() == 1) & (rng.random(len(cohort)) < 0.9) if signal else rng.random(len(cohort)) < 0.3
    t[hit, 1, 0] = 7
    t[rng.random(len(cohort)) < 0.5, 2, :2] = 8
    return t


def test_seq_architecture_uses_the_stay_tokens(cohort):
    _, y = sr.prepare_model_matrix(cohort)
    tok = _tokens_for(cohort, y)
    fp = dm.make_mlp_fit_predict(arch="seq", tokens=tok, epochs=4, hidden=(16,), d_token=8, d_model=8, batch_size=128, device="cpu")
    res = ch.fit_temporal_challenger(cohort, fp, cutoff=CUTOFF, name="seq", row_ids=True)
    yte = res["scores"]["y"].to_numpy()
    plain = ch.fit_temporal_challenger(cohort, _fast(), cutoff=CUTOFF, name="mlp")["report"]["mlp"]["auroc"]
    assert res["report"]["seq"]["auroc"] > plain + 0.05 and res["report"]["seq"]["auroc"] > 0.8, (res["report"], plain)
    assert len(yte) == len(res["scores"]) and res["scores"]["p_challenger"].between(0, 1).all()


def test_seq_architecture_guards():
    with pytest.raises(ValueError, match="tokens"):
        dm.make_mlp_fit_predict(arch="seq")
    with pytest.raises(ValueError, match="tokens"):
        dm.make_mlp_fit_predict(arch="seq", tokens=np.zeros((5, 3)))


def test_run_challenger_script_with_the_sequence_arm(cohort, comparator, tmp_path, capsys):
    from omop_etl import intra_stay as ist

    for site, d in cohort.groupby("site_source"):
        d.to_parquet(tmp_path / f"features_{site.replace(' ', '')}.parquet")
    (tmp_path / "Study_run.json").write_text(json.dumps({"decisions": {}}))
    _, y = sr.prepare_model_matrix(cohort)
    tok = _tokens_for(cohort, y)
    np.savez_compressed(tmp_path / "intra_stay_tokens.npz", site_source=cohort["site_source"].to_numpy().astype("U"),
                        visit_occurrence_id=cohort["visit_occurrence_id"].to_numpy("int64"), tokens=tok)
    assert len(ist.load_stay_tokens(tmp_path)["keys"]) == len(cohort)
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import run_challenger

    out = tmp_path / "out"
    base = ["--private-dir", str(tmp_path), "--run-json", str(tmp_path / "Study_run.json"), "--champion-bundle", str(comparator),
            "--cutoff", CUTOFF, "--epochs", "3", "--hidden", "16", "--d-token", "8", "--d-model", "8", "--device", "cpu", "--n-boot", "50",
            "--out-dir", str(out)]
    assert run_challenger.main([*base, "--archs", "seq", "--tokens", str(tmp_path), "--blend"]) == 0
    rep = json.loads((out / "seq_report.json").read_text())
    assert rep["arch"] == "seq" and rep["heldout"]["seq"]["auroc"] > 0.8 and (out / "blend_seq_report.json").is_file()
    assert "intra-stay tokens aligned" in capsys.readouterr().out
    with pytest.raises(SystemExit):   # seq without --tokens is a usage error
        run_challenger.main([*base, "--archs", "seq"])


def _history_for(cohort, y, visits=4, width=5, signal=True):
    """Prior-visit tensor with outcome signal: concept 9 on the oldest visit in most readmitted stays, noise elsewhere."""
    rng = np.random.default_rng(1)
    t = np.full((len(cohort), visits, width), 3, dtype="int32")
    t[:, 0, 0] = 6
    hit = (y.to_numpy() == 1) & (rng.random(len(cohort)) < 0.9) if signal else rng.random(len(cohort)) < 0.3
    t[hit, 1, 0] = 9
    t[rng.random(len(cohort)) < 0.4, 2, :2] = 8
    t[rng.random(len(cohort)) < 0.1] = 3       # some stays with no history at all
    days = np.where((t != 3).any(axis=2), np.arange(visits)[None, :] * 20 + 5, 0).astype("int32")
    return t, days


def test_sard_architecture_uses_prior_visits(cohort):
    _, y = sr.prepare_model_matrix(cohort)
    tok, days = _history_for(cohort, y)
    fp = dm.make_mlp_fit_predict(arch="sard", tokens=tok, visit_days=days, epochs=4, hidden=(16,), d_model=8, n_heads=2, batch_size=128,
                                 device="cpu")
    res = ch.fit_temporal_challenger(cohort, fp, cutoff=CUTOFF, name="sard", row_ids=True)
    plain = ch.fit_temporal_challenger(cohort, _fast(), cutoff=CUTOFF, name="mlp")["report"]["mlp"]["auroc"]
    assert res["report"]["sard"]["auroc"] > plain + 0.03 and res["report"]["sard"]["auroc"] > 0.75, (res["report"], plain)
    assert res["scores"]["p_challenger"].between(0, 1).all() and res["scores"]["p_challenger"].notna().all()


def test_sard_architecture_guards():
    with pytest.raises(ValueError, match="tokens"):
        dm.make_mlp_fit_predict(arch="sard")
    with pytest.raises(ValueError, match="visit_days"):
        dm.make_mlp_fit_predict(arch="sard", tokens=np.zeros((5, 3, 2), dtype="int32"))
    with pytest.raises(ValueError, match="visit_days"):
        dm.make_mlp_fit_predict(arch="sard", tokens=np.zeros((5, 3, 2), dtype="int32"), visit_days=np.zeros((5, 4)))


def test_run_challenger_script_with_the_history_arm(cohort, comparator, tmp_path, capsys):
    for site, d in cohort.groupby("site_source"):
        d.to_parquet(tmp_path / f"features_{site.replace(' ', '')}.parquet")
    (tmp_path / "Study_run.json").write_text(json.dumps({"decisions": {}}))
    _, y = sr.prepare_model_matrix(cohort)
    tok, days = _history_for(cohort, y)
    hdir = tmp_path / "hist"
    hdir.mkdir()
    np.savez_compressed(hdir / "history_tokens.npz", site_source=cohort["site_source"].to_numpy().astype("U"),
                        visit_occurrence_id=cohort["visit_occurrence_id"].to_numpy("int64"), tokens=tok, days_before=days)
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import run_challenger

    out = tmp_path / "out"
    base = ["--private-dir", str(tmp_path), "--run-json", str(tmp_path / "Study_run.json"), "--champion-bundle", str(comparator),
            "--cutoff", CUTOFF, "--epochs", "3", "--hidden", "16", "--d-model", "8", "--device", "cpu", "--n-boot", "50", "--out-dir", str(out)]
    assert run_challenger.main([*base, "--archs", "sard", "--history", str(hdir), "--blend"]) == 0
    rep = json.loads((out / "sard_report.json").read_text())
    assert rep["arch"] == "sard" and rep["heldout"]["sard"]["auroc"] > 0.75 and (out / "blend_sard_report.json").is_file()
    assert "prior-visit history aligned" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        run_challenger.main([*base, "--archs", "sard"])


@pytest.mark.parametrize("kind", ["lightgbm", "catboost", "xgboost"])
def test_gbm_baselines_learn_and_are_seeded(kind):
    pytest.importorskip(kind)
    from omop_etl.gbm_models import make_gbm_fit_predict

    rng = np.random.default_rng(0)
    x = rng.normal(size=(1200, 6))
    x[rng.random(x.shape) < 0.05] = np.nan
    y = (np.nan_to_num(x[:, 0]) + 0.5 * np.nan_to_num(x[:, 1]) + rng.normal(scale=0.7, size=1200) > 0).astype(int)
    fp = lambda: make_gbm_fit_predict(kind, n_estimators=60, random_state=3, num_threads=1)  # noqa: E731
    p1, p2 = fp()(x[:900], y[:900], x[900:]), fp()(x[:900], y[:900], x[900:])
    assert p1.shape == (300,) and np.allclose(p1, p2) and ((p1 >= 0) & (p1 <= 1)).all()
    assert sr.classification_metrics(y[900:], p1)["auc_raw"] > 0.8
    with pytest.raises(ValueError, match="kind"):
        make_gbm_fit_predict("sklearn")


def test_run_challenger_script_with_gbm_baselines(cohort, comparator, tmp_path):
    pytest.importorskip("lightgbm")
    for site, d in cohort.groupby("site_source"):
        d.to_parquet(tmp_path / f"features_{site.replace(' ', '')}.parquet")
    (tmp_path / "Study_run.json").write_text(json.dumps({"decisions": {}}))
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import run_challenger

    out = tmp_path / "out"
    fp = tmp_path / "champion_fingerprint.json"
    fp.write_text(json.dumps(R.bundle_fingerprint(comparator)))
    args = ["--private-dir", str(tmp_path), "--run-json", str(tmp_path / "Study_run.json"), "--champion-bundle", str(comparator),
            "--cutoff", CUTOFF, "--archs", "lightgbm", "--n-boot", "50", "--num-threads", "1", "--out-dir", str(out)]
    with pytest.raises(SystemExit, match="not the expected bundle.*Nothing was fitted"):
        run_challenger.main([*args, "--expect-champion", "0" * 12])
    assert not (out / "lightgbm_report.json").exists()
    assert run_challenger.main([*args, "--expect-champion", str(fp)]) == 0
    rep = json.loads((out / "lightgbm_report.json").read_text())
    assert rep["champion_bundle"] == {"manifest_sha256": R._file_sha(comparator / "manifest.json"), "fitted_with_xgboost": xgboost.__version__,
                                      "scored_with_xgboost": xgboost.__version__, "check": "files and risks"}
    assert rep["arch"] == "lightgbm" and 0.5 < rep["heldout"]["lightgbm"]["auroc"] <= 1


def test_ft_transformer_learns_and_is_seeded():
    rng = np.random.default_rng(0)
    x = rng.normal(size=(800, 6))
    x[rng.random(x.shape) < 0.05] = np.nan
    y = (np.nan_to_num(x[:, 0]) + 0.5 * np.nan_to_num(x[:, 1]) + rng.normal(scale=0.7, size=800) > 0).astype(int)
    kw = dict(arch="ft", epochs=6, d_token=8, n_layers=1, n_heads=2, batch_size=128, device="cpu", random_state=1)
    p1 = dm.make_mlp_fit_predict(**kw)(x[:600], y[:600], x[600:])
    p2 = dm.make_mlp_fit_predict(**kw)(x[:600], y[:600], x[600:])
    assert p1.shape == (200,) and np.allclose(p1, p2) and ((p1 >= 0) & (p1 <= 1)).all()
    assert sr.classification_metrics(y[600:], p1)["auc_raw"] > 0.75


def test_export_challenger_script_judges_an_early_stopped_bundle(cohort, comparator, tmp_path):
    for site, d in cohort.groupby("site_source"):
        d.to_parquet(tmp_path / f"features_{site.replace(' ', '')}.parquet")
    (tmp_path / "Study_run.json").write_text(json.dumps({"decisions": {}}))
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import export_challenger

    out = tmp_path / "v2"
    assert export_challenger.main(["--private-dir", str(tmp_path), "--run-json", str(tmp_path / "Study_run.json"), "--champion-bundle", str(comparator),
                                   "--cutoff", CUTOFF, "--n-boot", "50", "--out-dir", str(out)]) == 0
    ev = json.loads((out / "challenger_evidence.json").read_text())
    assert ev["challenger_config"] == "early_stopping" and ev["passed"] in (True, False) and ev["provenance_challenger"]["best_iteration"] >= 0
    assert set(ev["heldout"]) == {"challenger", "champion"} and "person_id" not in json.dumps(ev)
    assert (out / f"pre_{CUTOFF}").is_dir() and (out / "full").is_dir() and (out / "heldout_scores.parquet").is_file()


def test_extra_features_join_challengers_and_keep_champion_features(cohort, comparator, tmp_path):
    """0.47.0: an encounter-fields table adds columns to every challenger; the champion and the benchmark hash use the study features."""
    for site, d in cohort.groupby("site_source"):
        d.to_parquet(tmp_path / f"features_{site.replace(' ', '')}.parquet")
    (tmp_path / "Study_run.json").write_text(json.dumps({"decisions": {}}))
    rng = np.random.default_rng(3)
    extra = pd.DataFrame({"site_source": cohort["site_source"].astype(str), "visit_occurrence_id": cohort["visit_occurrence_id"].astype("int64"),
                          "payer_medicare": rng.integers(0, 2, len(cohort)).astype(float),
                          "los_hours": rng.gamma(2, 30, len(cohort)), "admit_hour": np.full(len(cohort), np.nan)})
    (tmp_path / "enc").mkdir()
    extra.to_parquet(tmp_path / "enc" / "encounter_fields.parquet")
    df = ch.load_study_frame(tmp_path, tmp_path / "Study_run.json", extra_features=tmp_path / "enc")
    assert df.attrs["extra_columns"] == ["payer_medicare", "los_hours", "admit_hour"]
    base = ch.fit_temporal_challenger(df.drop(columns=df.attrs["extra_columns"]), None, cutoff=CUTOFF, champion_bundle=comparator)
    r = ch.fit_temporal_challenger(df, None, cutoff=CUTOFF, champion_bundle=comparator, extra_columns=df.attrs["extra_columns"],
                                   benchmark_manifest={"feature_spec_sha256": base["provenance"]["feature_spec_sha256"]})
    assert np.allclose(r["scores"]["p_champion"], base["scores"]["p_champion"])  # the champion is scored with its own features
    prov = r["provenance"]
    assert prov["extra_features"] == ["payer_medicare", "los_hours"]  # an all-empty column is dropped by prepare_model_matrix
    assert prov["n_features"] == base["provenance"]["n_features"] + 2 and prov["full_feature_spec_sha256"] != prov["feature_spec_sha256"]
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import export_challenger
    import run_challenger

    out = tmp_path / "out"
    assert run_challenger.main(["--private-dir", str(tmp_path), "--run-json", str(tmp_path / "Study_run.json"), "--champion-bundle", str(comparator),
                                "--cutoff", CUTOFF, "--archs", "xgboost", "--n-boot", "50", "--num-threads", "1",
                                "--extra-features", str(tmp_path / "enc"), "--out-dir", str(out)]) == 0
    rep = json.loads((out / "xgboost_report.json").read_text())
    assert rep["provenance"]["extra_features"] == ["payer_medicare", "los_hours"]
    v3 = tmp_path / "v3"
    assert export_challenger.main(["--private-dir", str(tmp_path), "--run-json", str(tmp_path / "Study_run.json"), "--champion-bundle", str(comparator),
                                   "--cutoff", CUTOFF, "--n-boot", "50", "--skip-full", "--extra-features", str(tmp_path / "enc"),
                                   "--out-dir", str(v3)]) == 0
    ev = json.loads((v3 / "challenger_evidence.json").read_text())
    assert ev["provenance_challenger"]["extra_features"] == ["payer_medicare", "los_hours"]
