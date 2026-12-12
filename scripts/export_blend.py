"""Build champion v2: the champion XGBoost blended with the intra-stay sequence network (deep arm B), as one hash-verified bundle.

Steps (nothing is registered or promoted; bundles and row-level scores go to the private ``--out-dir``):

1. **Blend weight, without the held-out stays.** ``--weight auto`` refits the champion's configuration and the sequence network on the
   pre-cutoff stays admitted before an inner date and picks the champion's weight (grid 0.1 .. 0.9) by AUROC on the latest
   ``--tune-val-share`` of the pre-cutoff stays (:func:`omop_etl.challenger.inner_cutoff`). ``--weight 0.5`` fixes it instead.
2. **Pre-cutoff blend bundle** (``pre_<cutoff>/``): the champion's own pre-cutoff comparator bundle (its XGBoost file, unchanged) plus
   the sequence network fitted on the pre-cutoff stays (one TorchScript file holding every seed). The bundle scores the held-out stays
   (admitted on or after ``--cutoff``) from their features and tokens; it must reproduce the in-memory blend within ``--check-tol``.
3. **Gate**: the bundle's held-out probabilities against the champion comparator's, with the registry's promotion gate.
4. **All-stays blend bundle** (``full/``, the one that would be registered): ``--champion-full`` (champion v1's own bundle) plus the
   sequence network refitted on every stay; capacity risk tiers fitted on its scores of every stay. Skipped with ``--skip-full``.

The sequence network's settings come from ``--seq-tune`` (``seq_tune.json`` of ``run_challenger.py --tune``: its ``best`` entry, chosen
on the pre-cutoff tuning slice) over the command-line values; seeds are averaged inside the bundle as ``run_challenger.py`` averages them.

Example (DGX Spark, D05's folders):

    python scripts/export_blend.py --private-dir /data/run_C380_private --run-json /data/run_C380/Study_run.json \
        --champion-bundle /data/run_C380_private/champion/pre_2021-08-01 --champion-full /data/run_C380_private/champion/full \
        --benchmark /data/run_C380_private/benchmark/Study_benchmark_manifest.json --cutoff 2021-08-01 \
        --tokens /data/run_C385_private/tokens_d14_t30 --seq-tune /data/run_D05_private/stage2/seq_tune.json \
        --seeds 42 43 44 45 46 --epochs 40 --batch-size 512 --device cuda --out-dir /data/run_D06_private/champion_v2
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

SEQ_DEFAULTS = dict(hidden=[256, 128], dropout=0.2, epochs=40, batch_size=256, lr=2e-3, weight_decay=1e-4, patience=5, d_token=32, d_model=64,
                    distill=0.0, distill_epochs=0, teacher_c=0.1, pretrain_epochs=0, mask_rate=0.15)
SEQ_KEYS = set(SEQ_DEFAULTS)


def _logit(p: float, what: str = "outcome rate") -> float:
    """log(p / (1 - p)); refuses a rate of 0 or 1 (a degenerate cohort), which would give an infinite Platt intercept."""
    p = float(p)
    if not 0.0 < p < 1.0:
        raise SystemExit(f"the {what} is {p!r}: it must be strictly between 0 and 1 to calibrate the sequence scorer "
                         "(a cohort with no events, or only events, cannot be calibrated).")
    return float(np.log(p / (1.0 - p)))


def _filled(bundle, X: pd.DataFrame, rows) -> np.ndarray:
    if bundle.feature_names != list(X.columns):
        raise SystemExit("a bundle's features are not the modelling matrix's (names or order).")
    sub = X.iloc[rows].fillna({f["name"]: f["impute"] for f in bundle.feature_spec["features"]})
    return sub[bundle.feature_names].to_numpy("float64")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--private-dir", required=True); p.add_argument("--run-json", required=True)
    p.add_argument("--champion-bundle", required=True, help="the champion's pre-cutoff comparator bundle")
    p.add_argument("--champion-full", help="champion v1's all-stays bundle (the XGBoost part of the bundle that would be registered)")
    p.add_argument("--champion-config", help="the champion's XGBoost configuration for the weight search (default: the comparator's provenance.json)")
    p.add_argument("--benchmark", help="Study_benchmark_manifest.json: refuse a frame whose feature hash or size differs")
    p.add_argument("--cutoff", default="2021-08-01")
    p.add_argument("--tokens", required=True, help="folder written by extract_intra_stay.py (tokens + vocabulary)")
    p.add_argument("--seq-tune", help="seq_tune.json from run_challenger.py --tune: its 'best' settings are used")
    p.add_argument("--seq-params", help="JSON object of sequence-network settings, applied last")
    p.add_argument("--seeds", type=int, nargs="+", default=[42, 43, 44, 45, 46])
    p.add_argument("--epochs", type=int, default=40); p.add_argument("--batch-size", type=int, default=512)
    p.add_argument("--weight", default="auto", help="the champion's weight in the blend, or 'auto' (pre-cutoff tuning slice)")
    p.add_argument("--tune-val-share", type=float, default=0.15)
    p.add_argument("--device", default="auto"); p.add_argument("--num-threads", type=int)
    p.add_argument("--name", default="readmission-30d"); p.add_argument("--version", default="2")
    p.add_argument("--subgroup-col", action="append", default=[]); p.add_argument("--criteria"); p.add_argument("--n-boot", type=int, default=1000)
    p.add_argument("--check-tol", type=float, default=1e-5,
                   help="exported sequence scorer vs the in-memory networks, both on --device (same arithmetic: tight)")
    p.add_argument("--cross-device-tol", type=float, default=2e-3,
                   help="CPU-scored bundle vs the in-memory blend fitted on --device (cuDNN vs CPU GRU kernels differ in float32; D06 smoke: 1e-4)")
    p.add_argument("--skip-full", action="store_true", help="do not build the all-stays bundle")
    p.add_argument("--out-dir", required=True, help="private folder: bundles, row-level scores, evidence")
    a = p.parse_args(argv)
    if not a.skip_full and not a.champion_full:
        p.error("give --champion-full, or --skip-full")

    from omop_etl import registry as R
    from omop_etl.blend_bundle import choose_blend_weight, compose_blend_bundle, export_seq_scorer
    from omop_etl.challenger import fit_temporal_challenger, heldout_report, inner_cutoff, load_study_frame, prevalence_shift, temporal_split_rows
    from omop_etl.champion import DEFAULT_CAPACITY_TIERS
    from omop_etl.deep_models import device_report, make_mlp_fit_predict
    from omop_etl.intra_stay import align_stay_tokens, load_stay_tokens
    from omop_etl.model_bundle import load_model_bundle
    from omop_etl.risk_tiers import fit_capacity_thresholds
    from omop_etl.study_report import balanced_training_indices, default_model_grid, prepare_model_matrix
    from run_challenger import _subgroups

    t0 = time.time()
    out = Path(a.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    df = load_study_frame(a.private_dir, a.run_json)
    X, y = prepare_model_matrix(df)
    yv = y.to_numpy().astype(int)
    tr, te = temporal_split_rows(df, a.cutoff)
    _logit(float(yv[tr].mean()) if len(tr) else float("nan"), "pre-cutoff training rate")  # fail fast, before any training
    tokens, missing = align_stay_tokens(df, load_stay_tokens(a.tokens))
    vocab = Path(a.tokens) / "intra_stay_vocabulary.json"
    token_shape = [int(tokens.shape[1]), int(tokens.shape[2])]
    dev = device_report()
    print(f"omop-duck-db {__version__}; torch {dev['torch']}; device {dev['checked_device']}; N={len(df):,}; held out {100 * len(te) / len(df):.0f}%; "
          f"tokens {token_shape[0]} days x {token_shape[1]}, {100 * missing:.2f}% of stays without an entry", flush=True)

    params = dict(SEQ_DEFAULTS, epochs=a.epochs, batch_size=a.batch_size)
    tune_src = None
    if a.seq_tune:
        tune = json.loads(Path(a.seq_tune).read_text(encoding="utf-8"))
        params.update({k: v for k, v in (tune.get("best") or {}).items() if k in SEQ_KEYS})
        tune_src = {"file": Path(a.seq_tune).name, "best_trial": tune.get("best_trial"), "best": tune.get("best"), "tuning_cutoff": tune.get("tuning_cutoff")}
    if a.seq_params:
        params.update({k: v for k, v in json.loads(a.seq_params).items() if k in SEQ_KEYS})
    print(f"sequence network settings: {params}; seeds {a.seeds}", flush=True)

    def scorer_on_device(path, Xf, tok):
        """The exported TorchScript scorer run on --device: isolates export errors from CPU vs GPU float differences."""
        import torch

        from omop_etl.deep_models import _resolve_device

        dv = _resolve_device(a.device)
        m = torch.jit.load(str(path), map_location=dv).eval()
        res = []
        # no TorchScript fuser: the NGC 25.01 torch cannot NVRTC-compile fused kernels for the GB10 (D06); the fused part is only the
        # standardisation and the vocabulary clamp, so scores are unchanged
        with torch.no_grad(), torch.jit.fuser("none"):
            for i in range(0, len(Xf), 4096):
                res.append(m(torch.as_tensor(Xf[i:i + 4096], device=dv), torch.as_tensor(tok[i:i + 4096], device=dv).long()).cpu().numpy())
        return np.concatenate(res).astype("float64")

    def seq_fp(capture=None):
        def fit_predict(xtr, ytr, xte):
            return np.mean([make_mlp_fit_predict(arch="seq", tokens=tokens, device=a.device, random_state=s, num_threads=a.num_threads,
                                                 capture=capture, **params)(xtr, ytr, xte) for s in a.seeds], axis=0)
        return fit_predict

    champ_pre = load_model_bundle(a.champion_bundle)
    prov_path = Path(a.champion_bundle) / "provenance.json"
    config = a.champion_config or (json.loads(prov_path.read_text(encoding="utf-8")).get("config") if prov_path.is_file() else None)

    # 1. blend weight on the pre-cutoff tuning slice
    weight_info: dict = {}
    if str(a.weight).lower() == "auto":
        if not config:
            p.error("--weight auto needs the champion's configuration: --champion-config or provenance.json beside --champion-bundle")
        from sklearn.impute import SimpleImputer

        _, factories = default_model_grid(42)["XGBoost"]
        factories = dict(factories)
        if config not in factories:
            p.error(f"configuration {config!r} is not in the XGBoost grid {list(factories)}")

        def xgb_fp(xtr, ytr, xte):
            imp = SimpleImputer(strategy="median", keep_empty_features=True)
            est = factories[config]()
            est.fit(imp.fit_transform(xtr), ytr)
            return est.predict_proba(imp.transform(xte))[:, 1]

        pre_rows, tune_date = inner_cutoff(df, a.cutoff, val_share=a.tune_val_share)
        t1 = time.time()
        rx = fit_temporal_challenger(df, xgb_fp, cutoff=tune_date, rows=pre_rows, name="champion_config")
        rs = fit_temporal_challenger(df, seq_fp(), cutoff=tune_date, rows=pre_rows, name="seq", row_ids=True)
        choice = choose_blend_weight(rx["scores"]["y"], rx["scores"]["p_challenger"], rs["scores"]["p_challenger"],
                                     grid=[round(0.1 * i, 1) for i in range(1, 10)])
        w = float(choice["weight"])
        weight_info = {"method": "auto: AUROC on the pre-cutoff tuning slice", "tuning_date": tune_date, "val_share": a.tune_val_share,
                       "n_tuning": int(len(rx["scores"])), "champion_config": config, "table": choice["table"], "weight_champion": w,
                       "tuning_auroc": {"champion_config": rx["report"]["champion_config"]["auroc"], "seq": rs["report"]["seq"]["auroc"]},
                       "seconds": round(time.time() - t1, 1)}
        print(f"blend weight: champion {w:.1f}, seq {1 - w:.1f} (tuning slice from {tune_date}, before the cutoff; "
              f"tuning AUROC champion config {weight_info['tuning_auroc']['champion_config']:.3f}, seq {weight_info['tuning_auroc']['seq']:.3f}; "
              f"{weight_info['seconds']} s)", flush=True)
        print(pd.DataFrame(choice["table"]).round(4).to_string(index=False), flush=True)
    else:
        w = float(a.weight)
        if not 0.0 < w < 1.0:
            p.error("--weight must be strictly between 0 and 1, or 'auto'")
        weight_info = {"method": "fixed on the command line", "weight_champion": w}
    (out / "blend_weight.json").write_text(json.dumps(weight_info, indent=1, default=str), encoding="utf-8")

    # 2. pre-cutoff blend bundle
    t1 = time.time()
    caps: list = []
    res = fit_temporal_challenger(df, seq_fp(caps), cutoff=a.cutoff, champion_bundle=a.champion_bundle, benchmark_manifest=a.benchmark,
                                  name="seq", row_ids=True)
    ytr = yv[tr]
    rate, rate_bal = float(ytr.mean()), float(ytr[balanced_training_indices(ytr, random_state=42)].mean())
    seq_cal = {"method": "platt", "slope": 1.0, "intercept": _logit(rate, "pre-cutoff training rate") - _logit(rate_bal, "balanced training rate")}
    impute = [f["impute"] for f in champ_pre.feature_spec["features"]]
    pre_dir = out / f"pre_{a.cutoff}"
    scorer = export_seq_scorer(caps, out / "_seq_pre.ts", n_features=X.shape[1], impute=impute)
    compose_blend_bundle(pre_dir, a.champion_bundle, scorer, vocab, weight_champion=w, seq_calibration=seq_cal, token_shape=token_shape,
                         name=a.name, version=f"{a.version}-pre_{a.cutoff}")
    bundle = load_model_bundle(pre_dir)
    Xte = _filled(bundle, X, te)
    sc = res["scores"]
    p_ch, p_seq = sc["p_champion"].to_numpy(), sc["p_challenger"].to_numpy()
    dev_diff = float(np.max(np.abs(prevalence_shift(scorer_on_device(scorer, Xte, tokens[te]), rate, rate_bal) - p_seq)))
    scorer.unlink()
    p_blend = bundle.predict_proba(Xte, X_seq=tokens[te])
    diff = float(np.max(np.abs(p_blend - (w * p_ch + (1 - w) * p_seq))))
    print(f"pre-cutoff blend bundle: {len(tr):,} training stays; exported seq vs in-memory on {a.device} max|diff| {dev_diff:.3e} "
          f"(tolerance {a.check_tol:.0e}); CPU bundle vs in-memory blend max|diff| {diff:.3e} (tolerance {a.cross_device_tol:.0e}); "
          f"{round(time.time() - t1, 1)} s", flush=True)
    if dev_diff > a.check_tol:
        raise SystemExit(f"the exported sequence network does not reproduce the fitted one: max |diff| {dev_diff:.3g} > {a.check_tol:g}. Nothing judged.")
    if diff > a.cross_device_tol:
        raise SystemExit(f"the CPU-scored bundle differs from the in-memory blend by {diff:.3g} > {a.cross_device_tol:g}. Nothing judged.")

    # 3. gate
    yte = yv[te]
    crit = {**(json.loads(Path(a.criteria).read_text(encoding="utf-8")) if a.criteria else {}), "n_boot": a.n_boot}
    sub = _subgroups(df, te, a.subgroup_col)
    sites = df.iloc[te]["site_anon"].to_numpy() if "site_anon" in df.columns else None
    gate = R.check_promotion(yte, p_ch, p_blend, sites=sites, subgroups=sub or None, criteria=crit)
    rep = {"blend_bundle": heldout_report(yte, p_blend), "seq_alone": heldout_report(yte, p_seq), "champion": heldout_report(yte, p_ch)}
    pd.DataFrame({"y": yte, "p_champion": p_ch, "p_seq": p_seq, "p_blend_bundle": p_blend}).to_parquet(out / "heldout_scores.parquet")  # private
    print(pd.DataFrame(rep).T.to_string())
    print(gate["checks"].to_string(index=False))
    print(f"promotion gate: {'PASSED' if gate['passed'] else 'NOT PASSED'}", flush=True)

    # 4. all-stays blend bundle
    full_info = None
    if not a.skip_full:
        t1 = time.time()
        champ_full = load_model_bundle(a.champion_full)
        if champ_full.feature_names != list(X.columns):
            raise SystemExit("the champion's all-stays bundle does not have the modelling matrix's features.")
        keep = balanced_training_indices(yv, random_state=42)
        A = np.hstack([X.to_numpy("float64"), np.arange(len(yv), dtype="float64")[:, None]])
        n_check = int(min(5000, len(yv)))
        caps_full: list = []
        raw = seq_fp(caps_full)(A[keep], yv[keep], A[:n_check])
        rate_f, rate_bal_f = float(yv.mean()), float(yv[keep].mean())
        cal_f = {"method": "platt", "slope": 1.0, "intercept": _logit(rate_f, "full-data rate") - _logit(rate_bal_f, "balanced full-data rate")}
        full_dir = out / "full"
        scorer = export_seq_scorer(caps_full, out / "_seq_full.ts", n_features=X.shape[1],
                                   impute=[f["impute"] for f in champ_full.feature_spec["features"]])
        compose_blend_bundle(full_dir, a.champion_full, scorer, vocab, weight_champion=w, seq_calibration=cal_f, token_shape=token_shape,
                             name=a.name, version=a.version)
        bfull = load_model_bundle(full_dir)
        all_rows = np.arange(len(yv))
        p_all = bfull.predict_proba(_filled(bfull, X, all_rows), X_seq=tokens)
        p_cf = champ_full.predict_proba(_filled(champ_full, X, all_rows[:n_check]))
        dev_diff_f = float(np.max(np.abs(scorer_on_device(scorer, _filled(bfull, X, all_rows[:n_check]), tokens[:n_check]) - raw)))
        diff_f = float(np.max(np.abs(p_all[:n_check] - (w * p_cf + (1 - w) * prevalence_shift(raw, rate_f, rate_bal_f)))))
        if dev_diff_f > a.check_tol:
            raise SystemExit(f"the exported all-stays sequence network does not reproduce the fitted one: max |diff| {dev_diff_f:.3g} > {a.check_tol:g}.")
        if diff_f > a.cross_device_tol:
            raise SystemExit(f"the CPU-scored all-stays bundle differs from the in-memory blend by {diff_f:.3g} > {a.cross_device_tol:g}.")
        tiers = [{"name": t["name"], "min": t["min"]} for t in fit_capacity_thresholds(p_all, DEFAULT_CAPACITY_TIERS)]
        compose_blend_bundle(full_dir, a.champion_full, scorer, vocab, weight_champion=w, seq_calibration=cal_f, token_shape=token_shape,
                             name=a.name, version=a.version, risk_tiers=tiers)  # same files, now with the capacity tiers
        scorer.unlink()
        bfull = load_model_bundle(full_dir)
        man = json.loads((full_dir / "manifest.json").read_text(encoding="utf-8"))
        full_info = {"n_train": int(len(yv)), "train_rate": round(rate_f, 6), "check": {"rows": n_check, "max_abs_diff_same_device": dev_diff_f,
                                                                                   "max_abs_diff_cpu_bundle": diff_f, "ok": True},
                     "risk_tiers": tiers, "seconds": round(time.time() - t1, 1), "model_sha256": man["model_sha256"],
                     "champion_component_sha256": man["model_sha256"]["gbdt_xgb.json"]}
        (full_dir / "provenance.json").write_text(json.dumps({"package_version": __version__, "blend_weight_champion": w, "seq_params": params,
                                                              "seeds": a.seeds, "seq_tune": tune_src, "champion_bundle": Path(a.champion_full).name,
                                                              **full_info}, indent=1, default=str), encoding="utf-8")
        tier_txt = ", ".join("{} >= {:.3f}".format(t["name"], t["min"]) for t in tiers)
        print(f"all-stays blend bundle (private, not registered): {len(yv):,} stays; reproduction max|diff| {dev_diff_f:.1e} on {a.device}, {diff_f:.1e} CPU bundle; tiers {tier_txt}; "
              f"XGBoost part sha256 {full_info['champion_component_sha256'][:12]}; {full_info['seconds']} s", flush=True)

    evidence = {"package_version": __version__, "cutoff": a.cutoff, "blend_weight": weight_info, "seq_params": params, "seeds": a.seeds,
                "seq_tune": tune_src, "heldout": rep, "passed": gate["passed"], "gate": gate["checks"].to_dict(orient="records"),
                "criteria": gate["criteria"], "n_heldout": int(len(te)), "pre_check": {"max_abs_diff_same_device": dev_diff, "tolerance": a.check_tol,
                                                                       "max_abs_diff_cpu_bundle": diff, "cross_device_tolerance": a.cross_device_tol},
                "full": full_info, "seconds": round(time.time() - t0, 1)}
    (out / "blend_evidence.json").write_text(json.dumps(evidence, indent=1, default=str), encoding="utf-8")
    # 0.50.0: the same model as a schema-2 run record (blend_bundle_report.json), so the deep-model report reads it like a run_challenger result
    from omop_etl import run_record as RR

    record = {"package_version": __version__, "arch": "blend_bundle", "seeds": a.seeds, "provenance": {"name": "blend_bundle", "cutoff": a.cutoff,
              "source": "export_blend.py", "evidence": "blend_evidence.json"}, "heldout": {"blend_bundle": rep["blend_bundle"], "champion": rep["champion"]},
              "gate_passed": gate["passed"], "gate": gate["checks"].to_dict(orient="records"), "criteria": gate["criteria"],
              "subgroup_columns": sorted(sub), "seconds": evidence["seconds"],
              **RR.record_fields(yte, p_blend, p_ch, gate, inputs=RR.model_inputs(tokens=True), family="blend", cutoff=a.cutoff, n_train=int(len(tr)),
                                 fit_seconds=evidence["seconds"], tuned=tune_src is not None, device=dev,
                                 months=pd.to_datetime(df.iloc[te]["admit_date"]).to_numpy() if "admit_date" in df.columns else None,
                                 sites=sites, subgroups=sub or None, n_extra_features=0)}
    (out / "blend_bundle_report.json").write_text(json.dumps(record, indent=1, default=str), encoding="utf-8")
    print(f"nothing registered or promoted. Evidence: {out / 'blend_evidence.json'}; total {evidence['seconds']} s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
