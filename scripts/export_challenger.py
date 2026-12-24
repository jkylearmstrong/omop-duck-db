"""Export a challenger tree bundle (default: XGBoost with early stopping) and judge it against the champion on the temporal hold-out.

Fits the challenger on the stays admitted before ``--cutoff`` exactly as the champion's comparator bundle was fitted (same preparation,
50/50 training sample, prevalence calibration) with :func:`omop_etl.champion.export_study_bundle` (``--config early_stopping`` is
XGBoost with up to 1,000 trees, early stopping and row / column sub-sampling instead of the grid's fixed trees), also writes the same
configuration refitted on every stay (the bundle that would be registered), scores the held-out stays with the challenger's pre-cutoff
bundle and the champion's comparator bundle, and runs the registry's promotion gate. Nothing is registered or promoted.

``--tree-seeds 42 43 44 45 46`` exports instead what ``run_challenger.py --archs xgboost`` judges with those seeds: one early-stopped XGBoost per
seed, averaged (after calibration; the runner averages before it, a very small difference), with missing values left to the trees (the bundle's feature spec says ``"missing": "native"``). ``--exclude-features`` drops extra
columns by name, for example the billing-time DRG/MDC ones.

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
from omop_etl.challenger import heldout_report, drop_extra_columns, load_study_frame, temporal_split_rows  # noqa: E402
from omop_etl.champion import DEFAULT_CAPACITY_TIERS, EARLY_STOPPING_CONFIG, _dtype, _xgb_version, export_study_bundle  # noqa: E402
from omop_etl.model_bundle import load_model_bundle  # noqa: E402
from omop_etl.study_report import balanced_training_indices, prepare_model_matrix  # noqa: E402
from run_challenger import _subgroups  # noqa: E402


def _score(bundle_dir, X: pd.DataFrame, rows) -> np.ndarray:
    b = load_model_bundle(bundle_dir)
    names = [f["name"] for f in b.feature_spec["features"]]
    if not set(names) <= set(X.columns) or [c for c in X.columns if c in set(names)] != names:
        raise SystemExit("a bundle's features are not in the modelling matrix (names or order).")
    if b.feature_spec.get("missing") == "native":  # the components handle missing values, as in training
        return b.predict_proba(X.iloc[rows][b.feature_names].to_numpy("float64"))
    filled = X.iloc[rows].fillna({f["name"]: f["impute"] for f in b.feature_spec["features"]})
    return b.predict_proba(filled[b.feature_names].to_numpy("float64"))


def export_tree_seeds(X: pd.DataFrame, y: pd.Series, rows, out_dir: Path, seeds, *, name: str, version: str, extra_columns=(), num_threads=None,
                      tiers: bool = False, tol: float = 1e-5) -> dict:
    """The bundle of ``run_challenger.py --archs xgboost --seeds ...``: early-stopped XGBoost, one model per seed on the same 50/50 sample of
    ``rows``, each mapped back to their event rate, then averaged. The written bundle must reproduce the fitted models within ``tol``.
    ``tiers=True`` adds capacity risk tiers from the scores of every stay."""
    import tempfile

    from omop_etl.blend_bundle import compose_components_bundle, export_xgboost_components
    from omop_etl.challenger import _feature_sha, prevalence_shift
    from omop_etl.gbm_models import make_gbm_fit_predict
    from omop_etl.risk_tiers import fit_capacity_thresholds

    A, yv = X.iloc[rows].to_numpy("float64"), y.iloc[rows].to_numpy().astype(int)
    keep = balanced_training_indices(yv, random_state=42)
    rate, rate_bal = float(yv.mean()), float(yv[keep].mean())
    caps: list = []
    probe = A[: min(5000, len(A))]
    mem = np.mean([prevalence_shift(make_gbm_fit_predict("xgboost", random_state=s, num_threads=num_threads, capture=caps)(A[keep], yv[keep], probe),
                                    rate, rate_bal) for s in seeds], axis=0)
    cal = {"method": "platt", "slope": 1.0, "intercept": float(np.log(rate / (1 - rate)) - np.log(rate_bal / (1 - rate_bal)))}
    med, miss, ex = X.iloc[rows].median(), X.iloc[rows].isna().mean(), set(extra_columns)
    spec = {"features": [{"name": str(c), "dtype": _dtype(X[c]), "impute": float(0.0 if pd.isna(med[c]) else med[c]), "missing_share": round(float(miss[c]), 6),
                          **({"source": "extra"} if c in ex else {})} for c in X.columns]}
    with tempfile.TemporaryDirectory(dir=out_dir.parent) as parts:
        comps = [{"name": f"xgboost early-stopped, seed {c['random_state']} (best iteration {c['best_iteration']})", "kind": "xgboost_json", "file": str(f),
                  "filename": f.name, "weight": round(1.0 / len(caps), 8), "calibration": cal} for c, f in zip(caps, export_xgboost_components(caps, parts))]
        kw = dict(name=name, version=version)
        compose_components_bundle(out_dir, comps, spec, **kw)
        diff = float(np.max(np.abs(load_model_bundle(out_dir).predict_proba(probe) - mem)))
        if diff > tol:
            raise SystemExit(f"the written bundle differs from the fitted models by {diff:.3g} > {tol:g}. Nothing judged.")
        if tiers:
            p_all = load_model_bundle(out_dir).predict_proba(X.to_numpy("float64"))
            compose_components_bundle(out_dir, comps, spec, risk_tiers=[{"name": t["name"], "min": t["min"]} for t in
                                                                      fit_capacity_thresholds(p_all, DEFAULT_CAPACITY_TIERS)], **kw)
    prov = {"package_version": __version__, "config": f"early-stopped XGBoost, mean of seeds {list(seeds)}", "best_iteration": [c["best_iteration"] for c in caps],
            "n_train": int(len(yv)), "train_rate": round(rate, 6), "xgboost_version": _xgb_version(), "feature_spec_sha256": _feature_sha(X), "n_features": int(X.shape[1]),
            "extra_features": [c for c in X.columns if c in ex], "missing": "native", "check": {"rows": len(probe), "max_abs_diff": diff}}
    (out_dir / "provenance.json").write_text(json.dumps(prov, indent=1), encoding="utf-8")
    return prov


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--private-dir", required=True); p.add_argument("--run-json", required=True)
    p.add_argument("--champion-bundle", required=True, help="the champion's pre-cutoff comparator bundle")
    p.add_argument("--expect-champion", metavar="FILE|SHA256", help="the champion's fingerprint (omop-duckdb registry fingerprint, written where it "
                   "was fitted) or its manifest SHA-256: stop before any fit when --champion-bundle is another bundle or scores differently here")
    p.add_argument("--benchmark", help="Study_benchmark_manifest.json: refuse a frame whose feature hash differs")
    p.add_argument("--cutoff", default="2021-08-01")
    p.add_argument("--config", default=EARLY_STOPPING_CONFIG, help="XGBoost configuration name (default early_stopping)")
    p.add_argument("--out-dir", required=True, help="private folder: pre_<cutoff>/ and full/ bundles, scores, evidence")
    p.add_argument("--name", default="readmission-30d"); p.add_argument("--version", default="2")
    p.add_argument("--subgroup-col", action="append", default=[]); p.add_argument("--criteria"); p.add_argument("--n-boot", type=int, default=1000)
    p.add_argument("--skip-full", action="store_true", help="do not also fit the all-stays bundle")
    p.add_argument("--extra-features", nargs="+", help="one or more folders (or parquets) written by extract_encounter_fields.py / extract_procedure_groups.py: their columns are added to the study features "
                   "(0.47.0; deep-model / champion track, never the paper); the champion comparator keeps its own features")
    p.add_argument("--exclude-features", metavar="REGEX", help="drop the --extra-features columns whose name matches, e.g. '^(mdc|drg)_'")
    p.add_argument("--tree-seeds", type=int, nargs="+", help="export the mean of early-stopped XGBoost models, one per seed, instead of --config")
    p.add_argument("--num-threads", type=int)
    a = p.parse_args(argv)
    t0 = time.time()
    out = Path(a.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    champ_id = R.champion_identity(a.champion_bundle, a.expect_champion)
    df = load_study_frame(a.private_dir, a.run_json, extra_features=a.extra_features)
    if a.exclude_features:
        df, dropped = drop_extra_columns(df, a.exclude_features)
        print(f"excluded {len(dropped)} extra column(s) matching {a.exclude_features!r}: {', '.join(dropped)}")
    extra_cols = list(df.attrs.get("extra_columns", []))
    X, y = prepare_model_matrix(df)
    tr, te = temporal_split_rows(df, a.cutoff)
    kw = dict(config=a.config, benchmark_manifest=a.benchmark, name=a.name, version=a.version, extra_columns=extra_cols)
    if a.tree_seeds:
        from omop_etl.challenger import fit_temporal_challenger

        if a.benchmark:  # the study features must be the benchmark's; nothing is fitted here
            fit_temporal_challenger(df, None, cutoff=a.cutoff, benchmark_manifest=a.benchmark, extra_columns=extra_cols)
        tkw = dict(name=a.name, extra_columns=extra_cols, num_threads=a.num_threads)
        pre = export_tree_seeds(X, y, tr, out / f"pre_{a.cutoff}", a.tree_seeds, version=f"{a.version}-pre_{a.cutoff}", **tkw)
        full = None if a.skip_full else export_tree_seeds(X, y, np.arange(len(y)), out / "full", a.tree_seeds, version=a.version, tiers=True, **tkw)
    else:
        pre = export_study_bundle(df, out / f"pre_{a.cutoff}", holdout_cutoff=a.cutoff, **kw)
        full = None if a.skip_full else export_study_bundle(df, out / "full", **kw)
    print(f"omop-duck-db {__version__}; pre-cutoff bundle: {pre['n_train']:,} stays, config {pre['config']}, best iteration {pre.get('best_iteration')}, "
          f"reproduction max|diff| {pre['check']['max_abs_diff']:.2g}")
    yte = y.iloc[te].to_numpy().astype(int)
    p_ch, p_new = _score(a.champion_bundle, X, te), _score(out / f"pre_{a.cutoff}", X, te)
    crit = {**(json.loads(Path(a.criteria).read_text(encoding="utf-8")) if a.criteria else {}), "n_boot": a.n_boot}
    sub = _subgroups(df, te, a.subgroup_col)
    sites = df.iloc[te]["site_anon"].to_numpy() if "site_anon" in df.columns else None
    feats = [f["name"] for f in load_model_bundle(out / f"pre_{a.cutoff}").feature_spec["features"]]
    gate = R.check_promotion(yte, p_ch, p_new, sites=sites, subgroups=sub or None, criteria=crit,
                             feature_frames=(X.iloc[tr][feats], X.iloc[te][feats]))  # drift: pre-cutoff vs held-out (reported)
    rep = {"challenger": heldout_report(yte, p_new), "champion": heldout_report(yte, p_ch)}
    evidence = {"package_version": __version__, "challenger_config": pre["config"], "cutoff": a.cutoff, "heldout": rep,
                "champion_bundle": champ_id, "passed": gate["passed"],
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
