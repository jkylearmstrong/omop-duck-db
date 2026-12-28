#!/usr/bin/env python3
"""Stay reader, step 4 (Spark): fits the comparison models on the same Fit group and scores Tune and Check. Held-out stays are not used.

Champion configuration (the study's features), XGBoost and the equal mean of XGBoost, TabM and the sequence network (with the extra features,
without DRG and MDC), with the settings chosen before. ``comparators.parquet`` holds risks per stay: private. Only totals are printed.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "python"), str(ROOT / "scripts")]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--private-dir", required=True)
    ap.add_argument("--run-json", required=True)
    ap.add_argument("--benchmark", required=True, type=Path)
    ap.add_argument("--extra-features", nargs="+", required=True)
    ap.add_argument("--exclude-features", default="^(mdc|drg)_")
    ap.add_argument("--tokens", required=True)
    ap.add_argument("--tabm-tune", required=True)
    ap.add_argument("--seq-tune", required=True)
    ap.add_argument("--truth", required=True, type=Path, help="folder with truth.parquet and meta.json")
    ap.add_argument("--seeds", type=int, nargs="+", default=[42, 43, 44, 45, 46])
    ap.add_argument("--epochs", type=int, default=40)
    ap.add_argument("--batch-size", type=int, default=512)
    ap.add_argument("--device", default="cuda")
    ap.add_argument("--out", required=True, type=Path)
    a = ap.parse_args(argv)
    from export_full_blend import _params

    from omop_etl.challenger import blend_probabilities, drop_extra_columns, fit_temporal_challenger, load_study_frame, temporal_split_rows
    from omop_etl.deep_models import make_mlp_fit_predict
    from omop_etl.gbm_models import make_gbm_fit_predict
    from omop_etl.intra_stay import align_stay_tokens, load_stay_tokens
    from omop_etl.study_report import study_fit_predict

    meta = json.loads((a.truth / "meta.json").read_text(encoding="utf-8"))
    truth = pd.read_parquet(a.truth / "truth.parquet").sort_values("row")
    df = load_study_frame(a.private_dir, a.run_json, extra_features=a.extra_features).reset_index(drop=True)
    plain = df.drop(columns=df.attrs["extra_columns"])
    plain.attrs = {}
    df, _ = drop_extra_columns(df, a.exclude_features)
    extra = df.attrs["extra_columns"]
    tr, _ = temporal_split_rows(df, meta["cutoff"])
    tokens, _ = align_stay_tokens(df, load_stay_tokens(a.tokens))
    best = json.loads(a.benchmark.read_text(encoding="utf-8"))["selected"]["XGBoost"]["best_by_f1"]

    def mean_of(fns):
        return lambda xtr, ytr, xte: np.mean([f(xtr, ytr, xte) for f in fns], axis=0)

    def net(arch, tune):
        prm, _ = _params(a, tune, None, arch)
        arrays = dict(tokens=tokens) if arch == "seq" else {}
        return mean_of([make_mlp_fit_predict(arch=arch, device=a.device, random_state=s, **arrays, **prm) for s in a.seeds])

    runs = {"champion": (plain, study_fit_predict("XGBoost", best, random_state=42), {}),
            "xgboost": (df, mean_of([make_gbm_fit_predict("xgboost", random_state=s) for s in a.seeds]), {"extra_columns": extra}),
            "tabm": (df, net("tabm", a.tabm_tune), {"extra_columns": extra}),
            "seq": (df, net("seq", a.seq_tune), {"extra_columns": extra, "row_ids": True})}
    out = truth[["stay", "set", "y"]].reset_index(drop=True)
    for name, (frame, fp, kw) in runs.items():
        t = time.time()
        r = fit_temporal_challenger(frame, fp, cutoff=meta["tune_from"], rows=tr, name=name, benchmark_manifest=None, **kw)["scores"]
        # fit_temporal_challenger keeps the frame's order, and truth is sorted by row
        if len(r) != len(out) or not np.array_equal(r["y"].to_numpy(), out["y"].to_numpy()):
            raise SystemExit(f"{name}: not the stays of Tune and Check. Nothing was written.")
        out[f"p_{name}"] = r["p_challenger"].to_numpy()
        print(f"{name}: fitted and scored in {time.time() - t:.0f} s", flush=True)
    out["p_equal_mean"] = blend_probabilities(out["p_xgboost"], out["p_tabm"], out["p_seq"])
    a.out.mkdir(parents=True, exist_ok=True)
    out.to_parquet(a.out / "comparators.parquet")
    from sklearn.metrics import roc_auc_score

    t = out[out["set"] == "tune"]
    print("AUROC on Tune: " + ", ".join(f"{c[2:]} {roc_auc_score(t['y'], t[c]):.3f}" for c in out if c.startswith("p_")))
    print("Check is judged by gate1.py only.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
