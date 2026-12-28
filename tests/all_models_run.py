"""A small copy of ``scripts/refit_models.sh`` on made-up stays: every model of the settled recipes, saved. Shared by the tests of the saved
models and of the model server; built once per test session."""

from __future__ import annotations

import contextlib
import io
import json
import re
import sys
import tempfile
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "python"), str(ROOT / "scripts"), str(ROOT / "tests")]

CUTOFF = "2020-01-01"
CONFIG = "300 trees, lr 0.05, depth 6"


@lru_cache(maxsize=1)
def saved_run() -> SimpleNamespace:
    import fit_federated
    import run_challenger
    from omop_etl.challenger import _feature_sha, load_study_frame
    from omop_etl.champion import export_study_bundle
    from omop_etl.study_report import prepare_model_matrix
    from test_challenger import _history_for, _tokens_for
    from test_challenger_0470 import _manifest
    from test_study_report import make_cohort

    tmp = Path(tempfile.mkdtemp(prefix="all-models-"))
    d = make_cohort(n=1500)
    for i, (_, g) in enumerate(d.groupby("site_source")):
        g.to_parquet(tmp / f"features_h{i}.parquet")
    (tmp / "Study_run.json").write_text(json.dumps({"decisions": {}}))
    df = load_study_frame(tmp, tmp / "Study_run.json")
    X, y = prepare_model_matrix(df)
    export_study_bundle(df, tmp / "champion", config=CONFIG, holdout_cutoff=CUTOFF, check_rows=100)
    _manifest(df, tmp / "manifest.json")
    keys = {"site_source": df["site_source"].to_numpy().astype("U"), "visit_occurrence_id": df["visit_occurrence_id"].to_numpy("int64")}
    rng = np.random.default_rng(3)
    for folder in ("enc", "tok", "hist"):
        (tmp / folder).mkdir()
    pd.DataFrame({**keys, "payer_medicare": rng.integers(0, 2, len(df)).astype(float), "los_hours": rng.gamma(2, 30, len(df)),
                  "drg_1": rng.integers(0, 2, len(df)).astype(float)}).to_parquet(tmp / "enc" / "encounter_fields.parquet")
    special = [f"[{i}]" for i in range(5)]
    stay_words = {"tokens": special + ["101 - lab:H", "101 - lab:N", "101 - labtrend:up", "201 - drug", "301 - procedure"]}
    visit_words = {"tokens": special + ["201 - drug - made-up drug", "401 - condition - made-up condition", "402 - condition - another", "403 - condition - third",
                                        "404 - condition - fourth"]}
    np.savez_compressed(tmp / "tok" / "intra_stay_tokens.npz", tokens=_tokens_for(df, y), **keys)
    (tmp / "tok" / "intra_stay_vocabulary.json").write_text(json.dumps(stay_words))
    visits, days = _history_for(df, y)
    np.savez_compressed(tmp / "hist" / "history_tokens.npz", tokens=visits, days_before=days, **keys)
    (tmp / "hist" / "history_vocabulary.json").write_text(json.dumps(visit_words))

    frame = ["--private-dir", str(tmp), "--run-json", str(tmp / "Study_run.json"), "--cutoff", CUTOFF]
    extra = ["--extra-features", str(tmp / "enc"), "--exclude-features", "^(mdc|drg)_"]
    tok, hist = ["--tokens", str(tmp / "tok")], ["--history", str(tmp / "hist")]
    nets = ["--device", "cpu", "--epochs", "2", "--seeds", "1", "2", "--batch-size", "256", "--hidden", "16", "--width", "16", "--d-token", "8",
            "--d-model", "8", "--n-layers", "1", "--k", "2"]
    log = io.StringIO()

    def stage(name, *args):
        with contextlib.redirect_stdout(log):
            rc = run_challenger.main([*frame, "--champion-bundle", str(tmp / "champion"), "--benchmark", str(tmp / "manifest.json"), "--n-boot", "20",
                                      "--curve-boot", "5", "--no-attribution", "--no-pairwise", "--save-models", str(tmp / "models"), "--save-prefix",
                                      f"T1-{name}", "--out-dir", str(tmp / name), *args])
        assert rc == 0, log.getvalue()[-2000:]

    stage("main", *extra, *tok, *nets, "--archs", "xgboost", "tabm", "seq", "--mean-of", "xgboost", "tabm", "seq")
    stage("chronosite", *extra, *tok, *nets, "--archs", "chronosite", "chronosite_tokens")
    stage("study", "--archs", "study_lr", "study_rf", "study_hgb", "study_xgb")
    stage("tabular96", *nets, "--archs", "tabm", "mlp", "resnet", "--blend")
    stage("sequence96", *tok, *hist, *nets, "--archs", "seq", "ft", "fused", "sard", "--blend")
    with contextlib.redirect_stdout(log):
        assert fit_federated.main([*frame, "--rounds", "2", "--run-label", "T1", "--out-dir", str(tmp / "federated")]) == 0
    stage("federated", "--archs", "--external", f"federated_lr={tmp / 'federated' / 'federated_lr'}", "--external", f"fedprox={tmp / 'federated' / 'fedprox'}")
    return SimpleNamespace(root=tmp, models=tmp / "models", frame=df, X=X, y=y, stay_words=stay_words["tokens"], visit_words=visit_words["tokens"], log=log.getvalue(), sha=_feature_sha(X),
                           stages_in_script=re.findall(r"\$SAVE-(\w+)", (ROOT / "scripts" / "refit_models.sh").read_text(encoding="utf-8")))
