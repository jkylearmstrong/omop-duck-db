"""0.45.0: TabM, the fused network, SARD reverse distillation, masked-token pretraining, tuning on a pre-cutoff slice, and judging
probabilities made outside the package (DeepPLP export and --external)."""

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
pytest.importorskip("xgboost")
pytest.importorskip("pyarrow")
torch = pytest.importorskip("torch")

from omop_etl import challenger as ch  # noqa: E402
from omop_etl import deep_models as dm  # noqa: E402
from omop_etl import study_report as sr  # noqa: E402
from test_challenger import CUTOFF, _fast, _history_for, _tokens_for, comparator, cohort  # noqa: E402,F401


def _xy(n=900, seed=0):
    rng = np.random.default_rng(seed)
    x = rng.normal(size=(n, 6))
    y = (x[:, 0] + 0.5 * x[:, 1] + rng.normal(scale=0.7, size=n) > 0).astype(int)
    return x, y


def test_tabm_learns_and_is_seeded():
    x, y = _xy()
    fp = dm.make_mlp_fit_predict(arch="tabm", k=4, hidden=(16, 16), epochs=4, batch_size=128, device="cpu", random_state=3)
    p1, p2 = fp(x[:700], y[:700], x[700:]), fp(x[:700], y[:700], x[700:])
    assert p1.shape == (200,) and np.allclose(p1, p2) and ((p1 > 0) & (p1 < 1)).all()
    assert sr.classification_metrics(y[700:], p1)["auc_raw"] > 0.75
    with pytest.raises(ValueError, match="k must"):
        dm.make_mlp_fit_predict(arch="tabm", k=0)
    assert "tabm" in dm.ARCHS and "fused" in dm.ARCHS


def test_reverse_distillation_and_guards():
    x, y = _xy()
    fp = dm.make_mlp_fit_predict(arch="mlp", hidden=(16,), epochs=15, batch_size=128, device="cpu", distill=0.15, distill_epochs=1)
    p = fp(x[:700], y[:700], x[700:])
    assert sr.classification_metrics(y[700:], p)["auc_raw"] > 0.75
    with pytest.raises(ValueError, match="distill"):
        dm.make_mlp_fit_predict(distill=1.0)
    with pytest.raises(ValueError, match="pretrain_epochs"):
        dm.make_mlp_fit_predict(arch="mlp", pretrain_epochs=1)


def test_fused_uses_both_sequences_and_pretraining_runs(cohort):
    _, y = sr.prepare_model_matrix(cohort)
    tok = _tokens_for(cohort, y)
    hist, days = _history_for(cohort, y, signal=False)
    fp = dm.make_mlp_fit_predict(arch="fused", tokens=tok, history=hist, history_days=days, epochs=4, hidden=(16,), d_token=8, d_model=8,
                                 batch_size=128, device="cpu", pretrain_epochs=1, distill=0.15, distill_epochs=1)
    res = ch.fit_temporal_challenger(cohort, fp, cutoff=CUTOFF, name="fused", row_ids=True)
    plain = ch.fit_temporal_challenger(cohort, _fast(), cutoff=CUTOFF, name="mlp")["report"]["mlp"]["auroc"]
    assert res["report"]["fused"]["auroc"] > plain + 0.05, (res["report"], plain)
    with pytest.raises(ValueError, match="tokens, history"):
        dm.make_mlp_fit_predict(arch="fused")
    with pytest.raises(ValueError, match="history_days"):
        dm.make_mlp_fit_predict(arch="fused", history=hist)


def test_old_architectures_keep_their_seeded_outputs():
    """The encoder refactor (0.45.0) must not move seq / sard results: same seed, same probabilities as the pre-refactor classes."""
    rng = np.random.default_rng(0)
    n = 300
    x = rng.normal(size=(n, 4))
    y = (x[:, 0] + rng.normal(size=n) > 0).astype(int)
    tok = rng.integers(4, 40, size=(n, 3, 4))
    days = rng.integers(0, 200, size=(n, 3))
    X = np.hstack([x, np.arange(n)[:, None]])
    p_seq = dm.make_mlp_fit_predict(arch="seq", tokens=tok, epochs=2, hidden=(8,), d_token=4, d_model=4, batch_size=64, device="cpu")(X[:200], y[:200], X[200:])
    p_fused = dm.make_mlp_fit_predict(arch="fused", tokens=tok, epochs=2, hidden=(8,), d_token=4, d_model=4, batch_size=64, device="cpu")(X[:200], y[:200], X[200:])
    assert np.allclose(p_seq, p_fused)  # fused with stay tokens only is the seq network, draw for draw
    p_sard = dm.make_mlp_fit_predict(arch="sard", tokens=tok, visit_days=days, epochs=2, hidden=(8,), d_model=4, batch_size=64, device="cpu")(X[:200], y[:200], X[200:])
    p_fh = dm.make_mlp_fit_predict(arch="fused", history=tok, history_days=days, epochs=2, hidden=(8,), d_model=4, batch_size=64, device="cpu")(X[:200], y[:200], X[200:])
    assert np.allclose(p_sard, p_fh)


def test_inner_cutoff_tunes_inside_the_pre_cutoff_stays(cohort):
    pre, date = ch.inner_cutoff(cohort, CUTOFF, val_share=0.2)
    assert date < CUTOFF
    res = ch.fit_temporal_challenger(cohort, _fast(), cutoff=date, rows=pre, name="mlp")
    held_ids = set(cohort.iloc[ch.temporal_split_rows(cohort, CUTOFF)[1]]["visit_occurrence_id"])
    assert not held_ids & set(res["scores"]["visit_occurrence_id"])
    assert 0.1 < res["provenance"]["heldout_share"] < 0.3
    with pytest.raises(ValueError):
        ch.inner_cutoff(cohort, CUTOFF, val_share=0.6)


def test_export_split_frame_and_external_scores(cohort, comparator):
    frame, meta = ch.export_split_frame(cohort, CUTOFF, n_folds=3)
    _, te = ch.temporal_split_rows(cohort, CUTOFF)
    assert (frame["split_index"] == -1).sum() == len(te) and set(frame.loc[frame["split_index"] > 0, "split_index"]) == {1, 2, 3}
    feats = [c for c in frame.columns if c.startswith("f0")]
    assert not frame[feats].isna().any().any() and len(meta["columns"]) == len(feats)
    pre = frame[frame["split_index"] > 0]
    plain = [c for c in feats if not c.endswith("_missing")]
    assert np.allclose(pre[plain].mean(), 0, atol=1e-6)
    X, _ = sr.prepare_model_matrix(cohort)
    assert meta["feature_spec_sha256"] == ch._feature_sha(X)

    base = ch.fit_temporal_challenger(cohort, None, cutoff=CUTOFF, champion_bundle=comparator)
    assert "p_challenger" not in base["scores"] and set(base["report"]) == {"champion"}
    held = frame[frame["split_index"] == -1]
    ext = held[["site_anon", "visit_occurrence_id"]].assign(p=np.linspace(0.01, 0.99, len(held))).sample(frac=1, random_state=0)
    ext["visit_occurrence_id"] = ext["visit_occurrence_id"].astype(float)  # as written by R
    p = ch.join_external_scores(base["scores"], ext)
    assert np.allclose(np.sort(p), np.sort(ext["p"].to_numpy()))
    with pytest.raises(ch.ChallengerError, match="no external"):
        ch.join_external_scores(base["scores"], ext.iloc[1:])
    with pytest.raises(ch.ChallengerError, match="more than one"):
        ch.join_external_scores(base["scores"], pd.concat([ext, ext.iloc[:1]]))


def test_scripts_tune_fused_and_external(cohort, comparator, tmp_path, capsys):
    for site, d in cohort.groupby("site_source"):
        d.to_parquet(tmp_path / f"features_{site.replace(' ', '')}.parquet")
    (tmp_path / "Study_run.json").write_text(json.dumps({"decisions": {}}))
    _, y = sr.prepare_model_matrix(cohort)
    tok = _tokens_for(cohort, y)
    np.savez_compressed(tmp_path / "intra_stay_tokens.npz", site_source=cohort["site_source"].to_numpy().astype("U"),
                        visit_occurrence_id=cohort["visit_occurrence_id"].to_numpy("int64"), tokens=tok)
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import export_plp_split
    import run_challenger

    out = tmp_path / "out"
    base = ["--private-dir", str(tmp_path), "--run-json", str(tmp_path / "Study_run.json"), "--champion-bundle", str(comparator),
            "--cutoff", CUTOFF, "--epochs", "2", "--hidden", "16", "--d-token", "8", "--d-model", "8", "--device", "cpu", "--n-boot", "50",
            "--out-dir", str(out)]
    assert run_challenger.main([*base, "--archs", "tabm", "fused", "--k", "2", "--tokens", str(tmp_path), "--tune", "2"]) == 0
    tune = json.loads((out / "tabm_tune.json").read_text())
    assert len(tune["trials"]) == 2 and tune["tuning_cutoff"] < CUTOFF and (out / "fused_report.json").is_file()
    rep = json.loads((out / "tabm_report.json").read_text())
    assert rep["provenance"]["params"]["k"] in (2, 8, 16, 32)
    assert "tune tabm trial 1" in capsys.readouterr().out
    assert run_challenger.sample_space("ft", 3, 1) == run_challenger.sample_space("ft", 3, 1)

    split = tmp_path / "split"
    assert export_plp_split.main(["--private-dir", str(tmp_path), "--run-json", str(tmp_path / "Study_run.json"), "--cutoff", CUTOFF,
                                  "--out", str(split)]) == 0
    frame = pd.read_parquet(split / "split.parquet")
    held = frame[frame["split_index"] == -1]
    held[["site_anon", "visit_occurrence_id", "person_id"]].assign(p=0.1 + 0.8 * held["y"]).to_parquet(tmp_path / "ext.parquet")
    assert run_challenger.main([*base, "--archs", "--external", f"oracle={tmp_path / 'ext.parquet'}", "--blend"]) == 0
    rep = json.loads((out / "oracle_report.json").read_text())
    assert rep["heldout"]["oracle"]["auroc"] > 0.99 and (out / "blend_oracle_report.json").is_file()


def test_external_ids_beyond_float_precision_are_refused_and_text_ids_join(cohort, comparator):
    base = ch.fit_temporal_challenger(cohort, None, cutoff=CUTOFF, champion_bundle=comparator)["scores"]
    ext = base[["site_anon", "visit_occurrence_id"]].assign(p=0.5)
    as_text = ext.assign(visit_occurrence_id=ext["visit_occurrence_id"].astype(str))   # what the DeepPLP runner writes
    assert len(ch.join_external_scores(base, as_text)) == len(base)
    big = ext.assign(visit_occurrence_id=ext["visit_occurrence_id"].astype(float) + 2.0 ** 60)
    with pytest.raises(ch.ChallengerError, match="2\\^53"):
        ch.join_external_scores(base, big)
