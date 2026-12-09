"""Export a challenger tree bundle (default: XGBoost with early stopping) and judge it against the champion on the temporal hold-out.

Fits the challenger on the stays admitted before ``--cutoff`` exactly as the champion's comparator bundle was fitted (same preparation,
50/50 training sample, prevalence calibration) with :func:`omop_etl.champion.export_study_bundle` (``--config early_stopping`` is
XGBoost with up to 1,000 trees, early stopping and row / column sub-sampling instead of the grid's fixed trees), also writes the same
configuration refitted on every stay (the bundle that would be registered), scores the held-out stays with the challenger's pre-cutoff
bundle and the champion's comparator bundle, and runs the registry's promotion gate. Nothing is registered or promoted.

Bundles and row-level scores hold weights / rows fitted on patient data: keep ``--out-dir`` private. The evidence JSON is aggregate only.

Example:
    python scripts/export_challenger.py --private-dir run_C380_private --run-json run_C380/Study_run.json \
        --champion-bundle run_C380_private/champion/pre_2021-08-01 --benchmark run_C380_private/benchmark/Study_benchmark_manifest.json \
        --cutoff 2021-08-01 --out-dir run_C393_private/challenger_v2
"""
import argparse
import json
import sys
import time
from pathlib import Path

try:  # lightgbm on Windows crashes if pandas is imported first (C390); harmless when it is not installed
    import lightgbm  # noqa: F401
except ImportError:
    pass

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from omop_etl import __version__  # noqa: E402
from omop_etl import registry as R  # noqa: E402
from omop_etl.challenger import heldout_report, load_study_frame, temporal_split_rows  # noqa: E402
from omop_etl.champion import EARLY_STOPPING_CONFIG, export_study_bundle  # noqa: E402
from omop_etl.model_bundle import load_model_bundle  # noqa: E402
from omop_etl.study_report import prepare_model_matrix  # noqa: E402
from run_challenger import _subgroups  # noqa: E402


def _score(bundle_dir, X: pd.DataFrame, rows) -> np.ndarray:
    b = load_model_bundle(bundle_dir)
    names = [f["name"] for f in b.feature_spec["features"]]
    if not set(names) <= set(X.columns) or [c for c in X.columns if c in set(names)] != names:
        raise SystemExit("a bundle's features are not in the modelling matrix (names or order).")
    filled = X.iloc[rows].fillna({f["name"]: f["impute"] for f in b.feature_spec["features"]})
    return b.predict_proba(filled[b.feature_names].to_numpy("float64"))


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--private-dir", required=True); p.add_argument("--run-json", required=True)
    p.add_argument("--champion-bundle", required=True, help="the champion's pre-cutoff comparator bundle")
    p.add_argument("--benchmark", help="Study_benchmark_manifest.json: refuse a frame whose feature hash differs")
    p.add_argument("--cutoff", default="2021-08-01")
    p.add_argument("--config", default=EARLY_STOPPING_CONFIG, help="XGBoost configuration name (default early_stopping)")
    p.add_argument("--out-dir", required=True, help="private folder: pre_<cutoff>/ and full/ bundles, scores, evidence")
    p.add_argument("--name", default="readmission-30d"); p.add_argument("--version", default="2")
    p.add_argument("--subgroup-col", action="append", default=[]); p.add_argument("--criteria"); p.add_argument("--n-boot", type=int, default=1000)
    p.add_argument("--skip-full", action="store_true", help="do not also fit the all-stays bundle")
    p.add_argument("--extra-features", nargs="+", help="one or more folders (or parquets) written by extract_encounter_fields.py / extract_procedure_groups.py: their columns are added to the study features "
                   "(0.47.0; deep-model / champion track, never the paper); the champion comparator keeps its own features")
    a = p.parse_args(argv)
    t0 = time.time()
    out = Path(a.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    df = load_study_frame(a.private_dir, a.run_json, extra_features=a.extra_features)
    extra_cols = list(df.attrs.get("extra_columns", []))
    X, y = prepare_model_matrix(df)
    tr, te = temporal_split_rows(df, a.cutoff)
    kw = dict(config=a.config, benchmark_manifest=a.benchmark, name=a.name, version=a.version, extra_columns=extra_cols)
    pre = export_study_bundle(df, out / f"pre_{a.cutoff}", holdout_cutoff=a.cutoff, **kw)
    print(f"omop-duck-db {__version__}; pre-cutoff bundle: {pre['n_train']:,} stays, config {pre['config']}, best iteration {pre.get('best_iteration')}, "
          f"reproduction max|diff| {pre['check']['max_abs_diff']:.2g}")
    full = None if a.skip_full else export_study_bundle(df, out / "full", **kw)
    yte = y.iloc[te].to_numpy().astype(int)
    p_ch, p_new = _score(a.champion_bundle, X, te), _score(out / f"pre_{a.cutoff}", X, te)
    crit = {**(json.loads(Path(a.criteria).read_text(encoding="utf-8")) if a.criteria else {}), "n_boot": a.n_boot}
    sub = _subgroups(df, te, a.subgroup_col)
    sites = df.iloc[te]["site_anon"].to_numpy() if "site_anon" in df.columns else None
    feats = [f["name"] for f in load_model_bundle(out / f"pre_{a.cutoff}").feature_spec["features"]]
    gate = R.check_promotion(yte, p_ch, p_new, sites=sites, subgroups=sub or None, criteria=crit,
                             feature_frames=(X.iloc[tr][feats], X.iloc[te][feats]))  # drift: pre-cutoff vs held-out (reported)
    rep = {"challenger": heldout_report(yte, p_new), "champion": heldout_report(yte, p_ch)}
    evidence = {"package_version": __version__, "challenger_config": a.config, "cutoff": a.cutoff, "heldout": rep, "passed": gate["passed"],
                "gate": gate["checks"].to_dict(orient="records"), "criteria": gate["criteria"], "n_heldout": int(len(te)),
                "provenance_challenger": {k: pre[k] for k in ("config", "best_iteration", "n_train", "train_rate", "feature_spec_sha256", "extra_features")},
                "seconds": round(time.time() - t0, 1)}
    (out / "challenger_evidence.json").write_text(json.dumps(evidence, indent=1, default=str), encoding="utf-8")
    pd.DataFrame({"y": yte, "p_champion": p_ch, "p_challenger": p_new}).to_parquet(out / "heldout_scores.parquet")  # row-level: private
    print(pd.DataFrame(rep).T.to_string())
    print(gate["checks"].to_string(index=False))
    print(f"promotion gate: {'PASSED' if gate['passed'] else 'NOT PASSED'}; nothing registered or promoted. Evidence: {out / 'challenger_evidence.json'}")
    if full:
        print(f"all-stays bundle (private, not registered): {out / 'full'}; {full['n_train']:,} stays, best iteration {full.get('best_iteration')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
