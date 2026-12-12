"""0.49.0: champion v3 bundle (XGBoost seeds + TabM + seq, extra-feature tables, missing values handled natively), end to end."""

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

from omop_etl import blend_bundle as bb  # noqa: E402
from omop_etl import challenger as ch  # noqa: E402
from omop_etl import deep_models as dm  # noqa: E402
from omop_etl import gbm_models as gm  # noqa: E402
from omop_etl import model_bundle as mb  # noqa: E402
from omop_etl import registry as R  # noqa: E402
from omop_etl import study_report as sr  # noqa: E402
from omop_etl.champion import export_study_bundle  # noqa: E402
from test_blend_bundle_0470 import _vocab  # noqa: E402
from test_challenger import CUTOFF, _tokens_for, cohort  # noqa: E402,F401


def test_tabm_scorer_and_xgboost_capture_reproduce_the_fits_with_nan(cohort, tmp_path):
    X, y = sr.prepare_model_matrix(cohort)
    A, yv = X.to_numpy("float64"), y.to_numpy().astype(int)
    assert np.isnan(A).any()                                              # raw features with missing values, as scored
    caps: list = []
    p_mem = np.mean([dm.make_mlp_fit_predict(arch="tabm", k=4, hidden=(16,), epochs=3, batch_size=128, device="cpu", random_state=s,
                                             capture=caps)(A[:600], yv[:600], A[600:]) for s in (1, 2)], axis=0)
    path = bb.export_tabm_scorer(caps, tmp_path / "tabm.ts", n_features=A.shape[1])
    with torch.no_grad():
        p_ts = torch.jit.load(str(path))(torch.as_tensor(A[600:])).numpy()
    assert np.max(np.abs(p_ts - p_mem)) < 1e-5
    xc: list = []
    p_x = gm.make_gbm_fit_predict("xgboost", n_estimators=60, random_state=3, capture=xc)(A[:600], yv[:600], A[600:])
    f = bb.export_xgboost_components(xc, tmp_path / "x")[0]
    import xgboost as xgb

    booster = xgb.Booster()
    booster.load_model(str(f))
    assert np.max(np.abs(booster.predict(xgb.DMatrix(A[600:])) - p_x)) < 1e-6 and xc[0]["best_iteration"] < 60
    with pytest.raises(bb.BlendBundleError, match="tabm"):
        bb.export_tabm_scorer([{"arch": "seq"}], tmp_path / "x.ts", n_features=A.shape[1])
    with pytest.raises(ValueError, match="xgboost"):
        gm.make_gbm_fit_predict("lightgbm", capture=[])
    with pytest.raises(bb.BlendBundleError, match="vocabulary"):
        bb.compose_components_bundle(tmp_path / "b", [{"name": "s", "kind": "torchscript", "file": str(path), "filename": "s.ts", "weight": 1,
                                                       "input": "dense_tokens", "token_shape": [4, 5]}], {"features": [{"name": "a"}]})


def test_export_full_blend_script_builds_judges_and_registers(cohort, tmp_path, capsys):
    for site, d in cohort.groupby("site_source"):
        d.to_parquet(tmp_path / f"features_{site.replace(' ', '')}.parquet")
    (tmp_path / "Study_run.json").write_text(json.dumps({"decisions": {}}))
    frame = ch.load_study_frame(tmp_path, tmp_path / "Study_run.json")
    _, y = sr.prepare_model_matrix(frame)
    rng = np.random.default_rng(5)
    enc = pd.DataFrame({"site_source": frame["site_source"].astype(str), "visit_occurrence_id": frame["visit_occurrence_id"].astype("int64"),
                        "payer_medicare": np.where(rng.random(len(frame)) < 0.3, np.nan, rng.integers(0, 2, len(frame))).astype(float)})
    (tmp_path / "enc").mkdir()
    enc.to_parquet(tmp_path / "enc" / "encounter_fields.parquet")
    toks = tmp_path / "tokens"
    toks.mkdir()
    np.savez_compressed(toks / "intra_stay_tokens.npz", site_source=frame["site_source"].to_numpy().astype("U"),
                        visit_occurrence_id=frame["visit_occurrence_id"].to_numpy("int64"), tokens=_tokens_for(frame, y))
    _vocab(toks / "intra_stay_vocabulary.json")
    pre_champ = tmp_path / "champion_pre"
    export_study_bundle(frame, pre_champ, config="300 trees, lr 0.05, depth 6", holdout_cutoff=CUTOFF, check_rows=300)
    (tmp_path / "seq_tune.json").write_text(json.dumps({"best_trial": 1, "best": {"d_token": 8, "d_model": 8, "hidden": [16], "lr": 0.003}}))
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import export_full_blend

    out = tmp_path / "v3"
    rc = export_full_blend.main(["--private-dir", str(tmp_path), "--run-json", str(tmp_path / "Study_run.json"), "--champion-bundle", str(pre_champ),
                                 "--cutoff", CUTOFF, "--extra-features", str(tmp_path / "enc"), "--tokens", str(toks),
                                 "--seq-tune", str(tmp_path / "seq_tune.json"), "--tabm-params", json.dumps({"k": 4, "hidden": [16]}),
                                 "--seeds", "1", "2", "--tree-seeds", "1", "2", "--epochs", "3", "--batch-size", "128", "--device", "cpu",
                                 "--n-boot", "50", "--check-rows", "300", "--out-dir", str(out)])
    assert rc == 0
    text = capsys.readouterr().out
    assert "promotion gate:" in text and "nothing registered" in text
    ev = json.loads((out / "v3_evidence.json").read_text())
    assert ev["pre_check"]["max_abs_diff_cpu_bundle"] < 1e-4 and ev["full"]["check"]["ok"] and ev["extra_features"] == 1
    assert ev["seq_params"]["d_token"] == 8 and ev["tabm_params"]["k"] == 4 and ev["tabm_params"]["pretrain_epochs"] == 0
    assert set(ev["heldout"]) == {"v3_bundle", "trees", "tabm", "seq", "champion"}
    rec = json.loads((out / "v3_bundle_report.json").read_text())  # 0.50.0 schema-2 run record for the deep-model report
    assert rec["schema"] == 2 and rec["family"] == "blend" and rec["n_extra_features"] == 1 and isinstance(rec["tuned"], bool)
    assert {"manuscript features", "encounter fields", "intra-stay tokens"} <= set(rec["inputs"]) and rec["auroc_ci"]["model"]["lo"] < rec["auroc_ci"]["model"]["hi"]
    full = mb.load_model_bundle(out / "full")
    kinds = [c.kind for c in full.components]
    assert kinds.count("xgboost_json") == 2 and kinds.count("torchscript") == 2 and full.needs_tokens
    assert abs(sum(c.weight for c in full.components) - 1.0) < 1e-6
    assert full.feature_spec["missing"] == "native" and "payer_medicare" in full.feature_names
    assert {f["name"]: f.get("source") for f in full.feature_spec["features"]}["payer_medicare"] == "extra"
    assert not list(out.glob("_parts*"))
    # scoring passes NaN through to the components and matches the bundle's own arithmetic; the empty-table guard still applies
    X, _ = sr.prepare_model_matrix(ch.load_study_frame(tmp_path, tmp_path / "Study_run.json", extra_features=tmp_path / "enc"))
    tok = _tokens_for(frame, y)
    scored = mb.score_cohort(full, X, key_columns=[], X_seq=tok, on_violation="clip")
    assert np.allclose(scored["prob"].to_numpy(), full.predict_proba(X.to_numpy("float64"), X_seq=tok), atol=1e-9)
    with pytest.raises(ValueError, match="extra-feature table"):
        mb.score_cohort(full, X.assign(payer_medicare=np.nan), key_columns=[], X_seq=tok, on_violation="clip")
    reg = tmp_path / "registry"
    R.register(reg, out / "full", model_id="v3-test", by="test", evaluation=out / "v3_evidence.json")
    assert R.verify(reg)["ok"].all()


def test_component_exporters_refuse_what_does_not_fit(cohort, tmp_path):
    X, y = sr.prepare_model_matrix(cohort)
    A, yv = X.to_numpy("float64"), y.to_numpy().astype(int)
    caps: list = []
    dm.make_mlp_fit_predict(arch="tabm", k=2, hidden=(8,), epochs=1, batch_size=256, device="cpu", capture=caps)(A[:400], yv[:400], A[400:])
    with pytest.raises(bb.BlendBundleError, match="no captured"):
        bb.export_tabm_scorer([], tmp_path / "a.ts", n_features=A.shape[1])
    with pytest.raises(bb.BlendBundleError, match="fitted on"):
        bb.export_tabm_scorer(caps, tmp_path / "a.ts", n_features=A.shape[1] + 1)
    bad = [{**caps[0], "keep": np.r_[caps[0]["keep"][:-1], not caps[0]["keep"][-1]] if caps[0]["keep"].all() else ~caps[0]["keep"]}]
    with pytest.raises(bb.BlendBundleError, match="inputs"):
        bb.export_tabm_scorer(bad, tmp_path / "a.ts", n_features=A.shape[1])
    path = bb.export_tabm_scorer(caps, tmp_path / "a.ts", n_features=A.shape[1])
    with pytest.raises(Exception, match="dense features"):
        torch.jit.load(str(path))(torch.as_tensor(A[:3, :-1]))
    with pytest.raises(bb.BlendBundleError, match="kind='xgboost'"):
        bb.export_xgboost_components([{"kind": "lightgbm"}], tmp_path / "x")
    spec = {"features": [{"name": c, "impute": 0.0} for c in X.columns]}
    with pytest.raises(bb.BlendBundleError, match="no components"):
        bb.compose_components_bundle(tmp_path / "b", [], spec)
    with pytest.raises(bb.BlendBundleError, match="kind must be"):
        bb.compose_components_bundle(tmp_path / "b", [{"name": "x", "kind": "onnx", "file": str(path), "filename": "x.onnx", "weight": 1}], spec)
    with pytest.raises(bb.BlendBundleError, match="weight must be positive"):
        bb.compose_components_bundle(tmp_path / "b", [{"name": "x", "kind": "torchscript", "file": str(path), "filename": "x.ts", "weight": 0}], spec)
    b = bb.compose_components_bundle(tmp_path / "b", [{"name": "t", "kind": "torchscript", "file": str(path), "filename": "tabm.ts", "weight": 1}], spec)
    loaded = mb.load_model_bundle(b)
    assert loaded.feature_spec["missing"] == "native" and not loaded.needs_tokens
    assert np.isfinite(loaded.predict_proba(A[:20])).all()          # NaN pass through to the network, which fills its own medians
