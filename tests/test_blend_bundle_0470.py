"""0.47.0: champion v2 as a blend bundle (champion XGBoost + intra-stay sequence network), hash-verified, registered and rolled back."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "python"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
pytest.importorskip("sklearn")
pytest.importorskip("xgboost")
pytest.importorskip("pyarrow")
torch = pytest.importorskip("torch")

from omop_etl import blend_bundle as bb  # noqa: E402
from omop_etl import challenger as ch  # noqa: E402
from omop_etl import deep_models as dm  # noqa: E402
from omop_etl import model_bundle as mb  # noqa: E402
from omop_etl import registry as R  # noqa: E402
from omop_etl import study_report as sr  # noqa: E402
from omop_etl.champion import export_study_bundle  # noqa: E402
from test_challenger import CUTOFF, _tokens_for, comparator, cohort  # noqa: E402,F401


def _vocab(path: Path) -> Path:
    from omop_etl.deep_dataset import export_concept_vocabulary
    from omop_etl.ml_features import build_concept_tokenizer

    export_concept_vocabulary(build_concept_tokenizer(["1 - drug", "2 - lab:H", "3 - procedure"]), path, name="intra_stay")
    return path


@pytest.fixture(scope="module")
def seq_fit(cohort):
    """Two seeds of the seq network fitted on the pre-cutoff stays, captured, with their in-memory held-out probabilities."""
    _, y = sr.prepare_model_matrix(cohort)
    tok = _tokens_for(cohort, y)
    caps: list = []

    def fp(xtr, ytr, xte):
        return np.mean([dm.make_mlp_fit_predict(arch="seq", tokens=tok, epochs=3, hidden=(16,), d_token=8, d_model=8, batch_size=128,
                                                device="cpu", random_state=s, capture=caps, pretrain_epochs=1)(xtr, ytr, xte)
                        for s in (1, 2)], axis=0)

    return {"res": ch.fit_temporal_challenger(cohort, fp, cutoff=CUTOFF, name="seq", row_ids=True), "caps": caps, "tok": tok}


def test_capture_and_scorer_reproduce_the_network_without_patient_tokens(cohort, comparator, seq_fit, tmp_path):
    X, _ = sr.prepare_model_matrix(cohort)
    _, te = ch.temporal_split_rows(cohort, CUTOFF)
    champ = mb.load_model_bundle(comparator)
    impute = [f["impute"] for f in champ.feature_spec["features"]]
    path = bb.export_seq_scorer(seq_fit["caps"], tmp_path / "seq.ts", n_features=X.shape[1], impute=impute)
    m = torch.jit.load(str(path))
    assert not [k for k in m.state_dict() if k.endswith("tok")]           # the per-stay token table is not in the file
    filled = X.iloc[te].fillna({f["name"]: f["impute"] for f in champ.feature_spec["features"]}).to_numpy("float64")
    with torch.no_grad():
        got = m(torch.as_tensor(filled), torch.as_tensor(seq_fit["tok"][te]).long()).numpy()
    rate = seq_fit["res"]["provenance"]["train_rate"]
    raw_expect = seq_fit["res"]["scores"]["p_challenger"].to_numpy()
    tr, _ = ch.temporal_split_rows(cohort, CUTOFF)
    _, y = sr.prepare_model_matrix(cohort)
    ytr = y.to_numpy()[tr]
    rate_bal = float(ytr[sr.balanced_training_indices(ytr, random_state=42)].mean())
    assert np.max(np.abs(ch.prevalence_shift(got, float(ytr.mean()), rate_bal) - raw_expect)) < 1e-5, rate
    # unknown token ids (a new site's concept) fall back to [UNK] instead of failing
    bad = seq_fit["tok"][te].copy()
    bad[:, 0, 0] = 10 ** 6
    with torch.no_grad():
        assert np.isfinite(m(torch.as_tensor(filled), torch.as_tensor(bad).long()).numpy()).all()
    with pytest.raises(bb.BlendBundleError, match="medians differ"):
        bb.export_seq_scorer(seq_fit["caps"], tmp_path / "x.ts", n_features=X.shape[1], impute=[v + 1.0 for v in impute])
    with pytest.raises(bb.BlendBundleError, match="arch='seq'"):
        bb.export_seq_scorer([{**seq_fit["caps"][0], "arch": "sard"}], tmp_path / "x.ts", n_features=X.shape[1])


def test_blend_bundle_scores_with_both_parts_and_verifies_hashes(cohort, comparator, seq_fit, tmp_path):
    X, _ = sr.prepare_model_matrix(cohort)
    _, te = ch.temporal_split_rows(cohort, CUTOFF)
    champ = mb.load_model_bundle(comparator)
    scorer = bb.export_seq_scorer(seq_fit["caps"], tmp_path / "seq.ts", n_features=X.shape[1],
                                  impute=[f["impute"] for f in champ.feature_spec["features"]])
    tr, _ = ch.temporal_split_rows(cohort, CUTOFF)
    _, y = sr.prepare_model_matrix(cohort)
    ytr = y.to_numpy()[tr]
    rb = float(ytr[sr.balanced_training_indices(ytr, random_state=42)].mean())
    lg = lambda r: float(np.log(r / (1 - r)))  # noqa: E731
    cal = {"method": "platt", "slope": 1.0, "intercept": lg(float(ytr.mean())) - lg(rb)}
    out = bb.compose_blend_bundle(tmp_path / "blend", comparator, scorer, _vocab(tmp_path / "v.json"), weight_champion=0.6,
                                  seq_calibration=cal, token_shape=seq_fit["tok"].shape[1:])
    b = mb.load_model_bundle(out)
    assert b.needs_tokens and b.token_shape == tuple(seq_fit["tok"].shape[1:]) and b.vocabulary_path.name == "intra_stay_vocabulary.json"
    filled = X.iloc[te].fillna({f["name"]: f["impute"] for f in b.feature_spec["features"]}).to_numpy("float64")
    p = b.predict_proba(filled, X_seq=seq_fit["tok"][te])
    sc = seq_fit["res"]["scores"]
    p_ch = champ.predict_proba(filled)
    assert np.max(np.abs(p - (0.6 * p_ch + 0.4 * sc["p_challenger"].to_numpy()))) < 1e-5
    scored = mb.score_cohort(b, X.iloc[te], key_columns=[], X_seq=seq_fit["tok"][te])
    assert np.allclose(scored["prob"].to_numpy(), p)
    with pytest.raises(ValueError, match="intra-stay tokens"):
        b.predict_proba(filled)
    with pytest.raises(ValueError, match="tokens must be"):
        b.predict_proba(filled, X_seq=seq_fit["tok"][te][:, :2])
    with pytest.raises(NotImplementedError):
        mb.export_to_onnx(b, tmp_path / "x.onnx")
    with pytest.raises(NotImplementedError):
        mb.explain_rows(b, cohort.iloc[te].head(3))
    # tampering with any listed file, the vocabulary included, is refused
    voc = out / "intra_stay_vocabulary.json"
    voc.write_text(voc.read_text().replace("drug", "drux"))
    with pytest.raises(mb.BundleIntegrityError, match="intra_stay_vocabulary.json"):
        mb.load_model_bundle(out)
    with pytest.raises(bb.BlendBundleError, match="strictly between"):
        bb.compose_blend_bundle(tmp_path / "b2", comparator, scorer, tmp_path / "v.json", weight_champion=1.0, seq_calibration=None,
                                token_shape=(4, 5))


def test_choose_blend_weight_stays_inside_and_prefers_the_better_part():
    rng = np.random.default_rng(0)
    y = (rng.random(4000) < 0.2).astype(int)
    good = np.clip(0.2 + 0.3 * (y - 0.2) + rng.normal(0, 0.1, 4000), 0.01, 0.99)
    noise = rng.uniform(0.05, 0.4, 4000)
    r = bb.choose_blend_weight(y, good, noise, grid=[0.0, 0.3, 0.5, 0.7, 1.0])
    assert r["weight"] == 0.7 and len(r["table"]) == 5          # 1.0 would drop a component: the best inner weight is kept
    assert bb.choose_blend_weight(y, noise, good, grid=[0.1, 0.5, 0.9])["weight"] == 0.1


def test_old_bundles_unchanged(comparator):
    b = mb.load_model_bundle(comparator)
    assert not b.needs_tokens and b.token_shape is None and b.vocabulary_path is None
    with pytest.raises(bb.BlendBundleError, match="no stay-token"):
        bb.bundle_stay_tokens(None, None, b)


def test_export_blend_script_register_promote_rollback(cohort, tmp_path, capsys):
    from omop_etl.challenger import load_study_frame

    for site, d in cohort.groupby("site_source"):
        d.to_parquet(tmp_path / f"features_{site.replace(' ', '')}.parquet")
    (tmp_path / "Study_run.json").write_text(json.dumps({"decisions": {}}))
    frame = load_study_frame(tmp_path, tmp_path / "Study_run.json")
    _, y = sr.prepare_model_matrix(frame)
    tok = _tokens_for(frame, y)
    toks = tmp_path / "tokens"
    toks.mkdir()
    np.savez_compressed(toks / "intra_stay_tokens.npz", site_source=frame["site_source"].to_numpy().astype("U"),
                        visit_occurrence_id=frame["visit_occurrence_id"].to_numpy("int64"), tokens=tok)
    _vocab(toks / "intra_stay_vocabulary.json")
    full_champ, pre_champ = tmp_path / "champion_full", tmp_path / "champion_pre"
    export_study_bundle(frame, full_champ, config="300 trees, lr 0.05, depth 6", check_rows=300)
    export_study_bundle(frame, pre_champ, config="300 trees, lr 0.05, depth 6", holdout_cutoff=CUTOFF, check_rows=300)  # the run's own frame
    (tmp_path / "tune.json").write_text(json.dumps({"best_trial": 1, "best": {"d_token": 8, "d_model": 8, "hidden": [16], "lr": 0.003}}))
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import export_blend

    out = tmp_path / "v2"
    rc = export_blend.main(["--private-dir", str(tmp_path), "--run-json", str(tmp_path / "Study_run.json"), "--champion-bundle", str(pre_champ),
                            "--champion-full", str(full_champ), "--champion-config", "300 trees, lr 0.05, depth 6", "--cutoff", CUTOFF,
                            "--tokens", str(toks), "--seq-tune", str(tmp_path / "tune.json"), "--seeds", "1", "2", "--epochs", "3",
                            "--batch-size", "128", "--device", "cpu", "--n-boot", "50", "--out-dir", str(out)])
    assert rc == 0
    text = capsys.readouterr().out
    assert "blend weight: champion" in text and "promotion gate:" in text and "nothing registered" in text
    ev = json.loads((out / "blend_evidence.json").read_text())
    assert 0 < ev["blend_weight"]["weight_champion"] < 1 and ev["blend_weight"]["tuning_date"] < CUTOFF
    assert ev["seq_params"]["d_token"] == 8 and ev["pre_check"]["max_abs_diff_same_device"] < 1e-5 and ev["pre_check"]["max_abs_diff_cpu_bundle"] < 1e-4 and ev["full"]["check"]["ok"]
    assert ev["heldout"]["blend_bundle"]["auroc"] > ev["heldout"]["champion"]["auroc"]
    full = mb.load_model_bundle(out / "full")
    assert full.needs_tokens and {t["name"] for t in full.risk_tiers} == {"low", "moderate", "high"}
    assert (out / "full" / "gbdt_xgb.json").read_bytes() == (full_champ / "gbdt_xgb.json").read_bytes()  # champion part unchanged
    # registry: v1 champion, v2 blend registered, promoted on the passing evidence, then rolled back
    reg = tmp_path / "registry"
    R.register(reg, full_champ, model_id="xgb-f1-v1", by="test")
    R.promote(reg, "xgb-f1-v1", by="test", reason="first")
    R.register(reg, out / "full", model_id="blend-seq-v2", by="test", evaluation=out / "blend_evidence.json")
    R.promote(reg, "blend-seq-v2", by="test", reason="gate", evidence={"passed": True, "checks": ev["gate"]})
    assert R.champion(reg) == "blend-seq-v2" and R.verify(reg)["ok"].all()
    R.rollback(reg, by="test", reason="drill")
    assert R.champion(reg) == "xgb-f1-v1" and R.load_registry(reg)["models"]["blend-seq-v2"]["status"] == "retired"
    with pytest.raises(SystemExit):
        export_blend.main(["--private-dir", str(tmp_path), "--run-json", str(tmp_path / "Study_run.json"), "--champion-bundle", str(pre_champ),
                           "--tokens", str(toks), "--out-dir", str(out)])  # neither --champion-full nor --skip-full
