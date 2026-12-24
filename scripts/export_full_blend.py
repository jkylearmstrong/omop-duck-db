"""Build champion v3: early-stopped XGBoost seeds + TabM + the intra-stay sequence network, as one hash-verified bundle (0.49.0).

The three families see the study features plus the extra-feature tables (``--extra-features``: encounter fields, procedure groups). Each
family gets a third of the weight, fixed in advance (the trees' third is split evenly over their seeds). Every component handles missing
values as it did in training (XGBoost natively, each network with its own training medians): the bundle's feature spec says
``"missing": "native"``. Steps (nothing is registered or promoted; bundles and row-level scores go to the private ``--out-dir``):

1. **Pre-cutoff bundle** (``pre_<cutoff>/``): every component fitted on the stays admitted before ``--cutoff`` (the same 50/50 training
   sample and prevalence step as ``run_challenger.py``). The bundle scores the held-out stays; it must reproduce the in-memory blend
   (same arithmetic) within ``--cross-device-tol``.
2. **Gate**: the bundle's held-out probabilities against the champion comparator's, with the registry's promotion gate (calibration,
   subgroup and drift rows included).
3. **All-stays bundle** (``full/``, the one that would be registered): every component refitted on every stay; capacity risk tiers fitted
   on its scores of every stay. Skipped with ``--skip-full``.

``seed_scores.parquet`` (private) keeps the held-out probabilities of every single seed, and ``v3_evidence.json`` the seconds of every fit, for
``compare_decision_utility.py``. ``--exclude-features`` drops extra columns by name, for example the billing-time DRG/MDC ones.

Network settings: ``run_challenger.py``'s defaults, then ``--epochs`` / ``--batch-size``, then the ``best`` entry of ``--tabm-tune`` /
``--seq-tune`` (``<arch>_tune.json`` of ``run_challenger.py --tune``, chosen on the pre-cutoff tuning slice), then ``--tabm-params`` /
``--seq-params`` (JSON).

Example (DGX Spark, E26's folders):

    python scripts/export_full_blend.py --private-dir /data/run_C380_private --run-json /data/run_C380/Study_run.json \\
        --champion-bundle /data/run_C380_private/champion/pre_2021-08-01 --cutoff 2021-08-01 \\
        --extra-features /data/run_E10c_private/encounter_fields /data/run_E23_private/procedure_groups \\
        --tokens /data/run_C385_private/tokens_d14_t30 --tabm-tune /data/run_E26_private/tabm_tune.json \\
        --seq-tune /data/run_E26_private/seq_tune.json --seeds 42 43 44 45 46 --tree-seeds 42 43 44 45 46 \\
        --device cuda --out-dir /data/run_E28_private/champion_v3
"""
import argparse
import json
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from omop_etl import __version__  # noqa: E402

NET_DEFAULTS = dict(hidden=[256, 128], dropout=0.2, epochs=40, batch_size=256, lr=2e-3, weight_decay=1e-4, patience=5, d_token=32, d_model=64,
                    k=8, distill=0.0, distill_epochs=0, teacher_c=0.1, pretrain_epochs=0, mask_rate=0.15)


def _logit(p: float, what: str) -> float:
    p = float(p)
    if not 0.0 < p < 1.0:
        raise SystemExit(f"the {what} is {p!r}: it must be strictly between 0 and 1.")
    return float(np.log(p / (1.0 - p)))


def _params(a, tune_file, params_json, arch):
    prm = dict(NET_DEFAULTS, epochs=a.epochs, batch_size=a.batch_size)
    src = None
    if tune_file:
        tune = json.loads(Path(tune_file).read_text(encoding="utf-8"))
        prm.update({k: v for k, v in (tune.get("best") or {}).items() if k in NET_DEFAULTS})
        src = {"file": Path(tune_file).name, "best_trial": tune.get("best_trial"), "best": tune.get("best"), "tuning_cutoff": tune.get("tuning_cutoff")}
    if params_json:
        prm.update({k: v for k, v in json.loads(params_json).items() if k in NET_DEFAULTS})
    if arch != "seq":
        prm["pretrain_epochs"] = 0
    return prm, src


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--private-dir", required=True); p.add_argument("--run-json", required=True)
    p.add_argument("--champion-bundle", required=True, help="the champion's pre-cutoff comparator bundle")
    p.add_argument("--benchmark", help="Study_benchmark_manifest.json: refuse a frame whose feature hash (without the extra columns) differs")
    p.add_argument("--cutoff", default="2021-08-01")
    p.add_argument("--extra-features", nargs="+", help="extra-feature folders or parquets (encounter fields, procedure groups)")
    p.add_argument("--exclude-features", metavar="REGEX", help="drop the --extra-features columns whose name matches, e.g. '^(mdc|drg)_'")
    p.add_argument("--tokens", required=True, help="folder written by extract_intra_stay.py (tokens + vocabulary)")
    p.add_argument("--tabm-tune"); p.add_argument("--seq-tune"); p.add_argument("--tabm-params"); p.add_argument("--seq-params")
    p.add_argument("--seeds", type=int, nargs="+", default=[42, 43, 44, 45, 46], help="network seeds (TabM and seq)")
    p.add_argument("--tree-seeds", type=int, nargs="+", default=[42, 43, 44, 45, 46], help="early-stopped XGBoost seeds")
    p.add_argument("--epochs", type=int, default=40); p.add_argument("--batch-size", type=int, default=256)
    p.add_argument("--device", default="auto"); p.add_argument("--num-threads", type=int)
    p.add_argument("--name", default="readmission-30d"); p.add_argument("--version", default="3")
    p.add_argument("--subgroup-col", action="append", default=[]); p.add_argument("--criteria"); p.add_argument("--n-boot", type=int, default=1000)
    p.add_argument("--cross-device-tol", type=float, default=2e-3,
                   help="CPU-scored bundle vs the in-memory blend fitted on --device (cuDNN vs CPU kernels differ in float32)")
    p.add_argument("--check-rows", type=int, default=5000, help="all-stays bundle: rows checked against the in-memory fit")
    p.add_argument("--skip-full", action="store_true", help="do not build the all-stays bundle")
    p.add_argument("--out-dir", required=True, help="private folder: bundles, row-level scores, evidence")
    a = p.parse_args(argv)

    from omop_etl import registry as R
    from omop_etl.blend_bundle import compose_components_bundle, export_seq_scorer, export_tabm_scorer, export_xgboost_components
    from omop_etl.challenger import drop_extra_columns, fit_temporal_challenger, heldout_report, load_study_frame, prevalence_shift, temporal_split_rows
    from omop_etl.champion import DEFAULT_CAPACITY_TIERS, _dtype
    from omop_etl.deep_models import device_report, make_mlp_fit_predict
    from omop_etl.gbm_models import make_gbm_fit_predict
    from omop_etl.intra_stay import align_stay_tokens, load_stay_tokens
    from omop_etl.model_bundle import load_model_bundle
    from omop_etl.risk_tiers import fit_capacity_thresholds
    from omop_etl.study_report import balanced_training_indices, prepare_model_matrix
    from run_challenger import _subgroups

    t0 = time.time()
    out = Path(a.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    df = load_study_frame(a.private_dir, a.run_json, extra_features=a.extra_features)
    if a.exclude_features:
        df, dropped = drop_extra_columns(df, a.exclude_features)
        print(f"excluded {len(dropped)} extra column(s) matching {a.exclude_features!r}: {', '.join(dropped)}")
    extra_cols = list(df.attrs.get("extra_columns", []))
    X, y = prepare_model_matrix(df)
    yv = y.to_numpy().astype(int)
    tr, te = temporal_split_rows(df, a.cutoff)
    tokens, missing = align_stay_tokens(df, load_stay_tokens(a.tokens))
    vocab = Path(a.tokens) / "intra_stay_vocabulary.json"
    token_shape = [int(tokens.shape[1]), int(tokens.shape[2])]
    p_tabm, src_tabm = _params(a, a.tabm_tune, a.tabm_params, "tabm")
    p_seq, src_seq = _params(a, a.seq_tune, a.seq_params, "seq")
    dev = device_report()
    print(f"omop-duck-db {__version__}; torch {dev['torch']}; device {dev['checked_device']}; N={len(df):,}; {X.shape[1]} features "
          f"({len([c for c in X.columns if c in set(extra_cols)])} extra); held out {100 * len(te) / len(df):.0f}%; tokens {token_shape[0]} days x "
          f"{token_shape[1]}, {100 * missing:.2f}% of stays without an entry\nTabM {p_tabm}\nseq {p_seq}\nXGBoost seeds {a.tree_seeds}; network seeds {a.seeds}",
          flush=True)

    def spec_for(rows):
        Xr = X.iloc[rows]
        med, miss = Xr.median(), Xr.isna().mean()
        ex = set(extra_cols)
        return {"features": [{"name": str(c), "dtype": _dtype(X[c]), "impute": float(0.0 if pd.isna(med[c]) else med[c]),
                              "missing_share": round(float(miss[c]), 6), **({"source": "extra"} if c in ex else {})} for c in X.columns]}

    def each_seed(fns, raws, seconds):
        """Fits one model per seed and returns their mean; ``raws`` and ``seconds`` collect each seed's scores and fitting time."""
        def fit_predict(xtr, ytr, xte):
            for f in fns:
                raws.append(f(xtr, ytr, xte))
                seconds.append((f.timing or {}).get("fit_seconds"))
            return np.mean(raws, axis=0)
        return fit_predict

    def tree_fp(caps, raws, seconds):
        return each_seed([make_gbm_fit_predict("xgboost", random_state=s, num_threads=a.num_threads, capture=caps) for s in a.tree_seeds], raws, seconds)

    def net_fp(arch, prm, caps, raws, seconds):
        arrays = dict(tokens=tokens) if arch == "seq" else {}
        return each_seed([make_mlp_fit_predict(arch=arch, device=a.device, random_state=s, num_threads=a.num_threads, capture=caps, **arrays, **prm)
                          for s in a.seeds], raws, seconds)

    def components(parts, caps_x, caps_t, caps_s, cal):
        """Component dicts for compose_components_bundle (files written to the scratch folder ``parts``, outside the bundle); ``cal`` is
        the platt prevalence step shared by every component."""
        files = export_xgboost_components(caps_x, parts)
        tabm_ts = export_tabm_scorer(caps_t, parts / "tabm_net.ts", n_features=X.shape[1])
        seq_ts = export_seq_scorer(caps_s, parts / "seq_net.ts", n_features=X.shape[1])
        w_tree = round(1.0 / (3 * len(files)), 8)
        comps = [{"name": f"xgboost early-stopped, seed {c['random_state']} (best iteration {c['best_iteration']})", "kind": "xgboost_json",
                  "file": str(f), "filename": f.name, "weight": w_tree, "calibration": cal} for c, f in zip(caps_x, files)]
        comps.append({"name": f"tabm ({len(caps_t)} seeds)", "kind": "torchscript", "file": str(tabm_ts), "filename": "tabm_net.ts",
                      "weight": round(1.0 / 3, 8), "calibration": cal})
        comps.append({"name": f"seq ({len(caps_s)} seeds, intra-stay tokens)", "kind": "torchscript", "file": str(seq_ts), "filename": "seq_net.ts",
                      "weight": round(1.0 / 3, 8), "calibration": cal, "input": "dense_tokens", "token_shape": token_shape})
        return comps

    def cleanup(parts):
        import shutil
        shutil.rmtree(parts, ignore_errors=True)

    # 1. pre-cutoff bundle
    t1 = time.time()
    caps_x, raws_x, caps_t, raws_t, caps_s, raws_s = [], [], [], [], [], []
    seconds = {"xgboost": [], "tabm": [], "seq": []}
    kw = dict(cutoff=a.cutoff, extra_columns=extra_cols)
    rx = fit_temporal_challenger(df, tree_fp(caps_x, raws_x, seconds["xgboost"]), champion_bundle=a.champion_bundle, benchmark_manifest=a.benchmark, name="trees", **kw)
    print(f"XGBoost seeds fitted ({round(time.time() - t1, 1)} s)", flush=True)
    rt = fit_temporal_challenger(df, net_fp("tabm", p_tabm, caps_t, raws_t, seconds["tabm"]), name="tabm", **kw)
    print(f"TabM fitted ({round(time.time() - t1, 1)} s)", flush=True)
    rs = fit_temporal_challenger(df, net_fp("seq", p_seq, caps_s, raws_s, seconds["seq"]), name="seq", row_ids=True, **kw)
    print(f"seq fitted ({round(time.time() - t1, 1)} s)", flush=True)
    ytr = yv[tr]
    rate, rate_bal = float(ytr.mean()), float(ytr[balanced_training_indices(ytr, random_state=42)].mean())
    cal = {"method": "platt", "slope": 1.0, "intercept": _logit(rate, "pre-cutoff training rate") - _logit(rate_bal, "balanced training rate")}
    sc = rx["scores"]
    p_ch, yte = sc["p_champion"].to_numpy(), sc["y"].to_numpy().astype(int)
    p_trees = np.mean([prevalence_shift(r, rate, rate_bal) for r in raws_x], axis=0)  # the bundle's arithmetic: each seed calibrated, then averaged
    p_t, p_s = rt["scores"]["p_challenger"].to_numpy(), rs["scores"]["p_challenger"].to_numpy()
    p_mem = (p_trees + p_t + p_s) / 3.0
    p_e27 = (rx["scores"]["p_challenger"].to_numpy() + p_t + p_s) / 3.0  # run_challenger's arithmetic (calibration after the seed mean)
    pre_dir = out / f"pre_{a.cutoff}"
    compose_components_bundle(pre_dir, components(out / "_parts_pre", caps_x, caps_t, caps_s, cal), spec_for(tr), name=a.name,
                              version=f"{a.version}-pre_{a.cutoff}", vocabulary=vocab)
    cleanup(out / "_parts_pre")
    bundle = load_model_bundle(pre_dir)
    if bundle.feature_names != list(X.columns):
        raise SystemExit("the bundle's features are not the modelling matrix's (names or order).")
    p_bundle = bundle.predict_proba(X.iloc[te].to_numpy("float64"), X_seq=tokens[te])
    diff = float(np.max(np.abs(p_bundle - p_mem)))
    diff_e27 = float(np.max(np.abs(p_bundle - p_e27)))
    print(f"pre-cutoff bundle: {len(tr):,} training stays; CPU bundle vs in-memory blend max|diff| {diff:.3e} (tolerance {a.cross_device_tol:.0e}); "
          f"vs run_challenger arithmetic {diff_e27:.3e}; {round(time.time() - t1, 1)} s", flush=True)
    if diff > a.cross_device_tol:
        raise SystemExit(f"the CPU-scored bundle differs from the in-memory blend by {diff:.3g} > {a.cross_device_tol:g}. Nothing judged.")

    # 2. gate
    crit = {**(json.loads(Path(a.criteria).read_text(encoding="utf-8")) if a.criteria else {}), "n_boot": a.n_boot}
    sub = _subgroups(df, te, a.subgroup_col)
    sites = sc["site_anon"].to_numpy() if "site_anon" in sc else None
    gate = R.check_promotion(yte, p_ch, p_bundle, sites=sites, subgroups=sub or None, criteria=crit, feature_frames=(X.iloc[tr], X.iloc[te]))
    rep = {"v3_bundle": heldout_report(yte, p_bundle), "trees": heldout_report(yte, p_trees), "tabm": heldout_report(yte, p_t),
           "seq": heldout_report(yte, p_s), "champion": heldout_report(yte, p_ch)}
    keys = [c for c in ("site_anon", "visit_occurrence_id") if c in sc]
    sc[keys].assign(y=yte, p_champion=p_ch, p_trees=p_trees, p_tabm=p_t, p_seq=p_s, p_v3_bundle=p_bundle).to_parquet(out / "heldout_scores.parquet")  # private
    per_seed = {f"p_{m}_{s}": prevalence_shift(r, rate, rate_bal) for m, ss, rs_ in (("xgboost", a.tree_seeds, raws_x), ("tabm", a.seeds, raws_t),
                                                                                    ("seq", a.seeds, raws_s)) for s, r in zip(ss, rs_)}
    sc[keys].assign(y=yte, p_champion=p_ch, **per_seed).to_parquet(out / "seed_scores.parquet")  # private
    print(pd.DataFrame(rep).T.to_string())
    print(gate["checks"].to_string(index=False))
    print(f"promotion gate: {'PASSED' if gate['passed'] else 'NOT PASSED'}", flush=True)

    # 3. all-stays bundle
    full_info = None
    if not a.skip_full:
        t1 = time.time()
        keep = balanced_training_indices(yv, random_state=42)
        A = X.to_numpy("float64")
        Ar = np.hstack([A, np.arange(len(yv), dtype="float64")[:, None]])
        n_check = int(min(a.check_rows, len(yv)))
        fx, rawf, ft, fs = [], [], [], []
        tree_fp(fx, rawf, [])(A[keep], yv[keep], A[:n_check])
        raw_t = net_fp("tabm", p_tabm, ft, [], [])(A[keep], yv[keep], A[:n_check])
        raw_s = net_fp("seq", p_seq, fs, [], [])(Ar[keep], yv[keep], Ar[:n_check])
        rate_f, rate_bal_f = float(yv.mean()), float(yv[keep].mean())
        cal_f = {"method": "platt", "slope": 1.0, "intercept": _logit(rate_f, "full-data rate") - _logit(rate_bal_f, "balanced full-data rate")}
        mem = (np.mean([prevalence_shift(r, rate_f, rate_bal_f) for r in rawf], axis=0) + prevalence_shift(raw_t, rate_f, rate_bal_f)
               + prevalence_shift(raw_s, rate_f, rate_bal_f)) / 3.0
        full_dir = out / "full"
        comps = components(out / "_parts_full", fx, ft, fs, cal_f)
        spec = spec_for(np.arange(len(yv)))
        compose_components_bundle(full_dir, comps, spec, name=a.name, version=a.version, vocabulary=vocab)
        bfull = load_model_bundle(full_dir)
        p_all = bfull.predict_proba(A, X_seq=tokens)
        diff_f = float(np.max(np.abs(p_all[:n_check] - mem)))
        if diff_f > a.cross_device_tol:
            raise SystemExit(f"the CPU-scored all-stays bundle differs from the in-memory blend by {diff_f:.3g} > {a.cross_device_tol:g}.")
        tiers = [{"name": t["name"], "min": t["min"]} for t in fit_capacity_thresholds(p_all, DEFAULT_CAPACITY_TIERS)]
        compose_components_bundle(full_dir, comps, spec, name=a.name, version=a.version, vocabulary=vocab, risk_tiers=tiers)
        cleanup(out / "_parts_full")
        bfull = load_model_bundle(full_dir)
        man = json.loads((full_dir / "manifest.json").read_text(encoding="utf-8"))
        full_info = {"n_train": int(len(yv)), "train_rate": round(rate_f, 6), "check": {"rows": n_check, "max_abs_diff_cpu_bundle": diff_f, "ok": True},
                     "risk_tiers": tiers, "best_iterations": [c["best_iteration"] for c in fx], "seconds": round(time.time() - t1, 1),
                     "model_sha256": man["model_sha256"]}
        (full_dir / "provenance.json").write_text(json.dumps({
            "package_version": __version__, "kind": "champion v3: XGBoost seeds + TabM + seq, a third each", "extra_features": extra_cols,
            "n_features": int(X.shape[1]), "tabm_params": p_tabm, "seq_params": p_seq, "tabm_tune": src_tabm, "seq_tune": src_seq,
            "seeds": a.seeds, "tree_seeds": a.tree_seeds, "missing": "native", **full_info}, indent=1, default=str), encoding="utf-8")
        tier_txt = ", ".join("{} >= {:.3f}".format(t["name"], t["min"]) for t in tiers)
        print(f"all-stays bundle (private, not registered): {len(yv):,} stays; reproduction max|diff| {diff_f:.1e}; tiers {tier_txt}; "
              f"{full_info['seconds']} s", flush=True)

    evidence = {"package_version": __version__, "cutoff": a.cutoff, "extra_features": len(extra_cols), "tabm_params": p_tabm, "seq_params": p_seq,
                "tabm_tune": src_tabm, "seq_tune": src_seq, "seeds": a.seeds, "tree_seeds": a.tree_seeds, "fit_seconds": seconds, "device": dev["checked_device"], "heldout": rep, "passed": gate["passed"],
                "gate": gate["checks"].to_dict(orient="records"), "criteria": gate["criteria"], "n_heldout": int(len(te)),
                "pre_check": {"max_abs_diff_cpu_bundle": diff, "max_abs_diff_vs_run_challenger_arithmetic": diff_e27, "tolerance": a.cross_device_tol},
                "full": full_info, "seconds": round(time.time() - t0, 1)}
    (out / "v3_evidence.json").write_text(json.dumps(evidence, indent=1, default=str), encoding="utf-8")
    # 0.50.0: the same model as a schema-2 run record (v3_bundle_report.json), so the deep-model report reads it like a run_challenger result
    from omop_etl import run_record as RR

    record = {"package_version": __version__, "arch": "v3_bundle", "seeds": a.seeds, "provenance": {"name": "v3_bundle", "cutoff": a.cutoff,
              "source": "export_full_blend.py", "evidence": "v3_evidence.json"}, "heldout": {"v3_bundle": rep["v3_bundle"], "champion": rep["champion"]},
              "gate_passed": gate["passed"], "gate": gate["checks"].to_dict(orient="records"), "criteria": gate["criteria"],
              "subgroup_columns": sorted(sub), "seconds": evidence["seconds"],
              **RR.record_fields(yte, p_bundle, p_ch, gate, inputs=RR.model_inputs(extra_columns=extra_cols, tokens=True), family="blend", cutoff=a.cutoff, n_train=int(len(tr)),
                                 fit_seconds=evidence["seconds"], tuned=bool(src_tabm or src_seq), device=dev,
                                 months=pd.to_datetime(df.iloc[te]["admit_date"]).to_numpy() if "admit_date" in df.columns else None,
                                 sites=sites, subgroups=sub or None, n_extra_features=len(extra_cols))}
    (out / "v3_bundle_report.json").write_text(json.dumps(record, indent=1, default=str), encoding="utf-8")
    print(f"nothing registered or promoted. Evidence: {out / 'v3_evidence.json'}; total {evidence['seconds']} s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
