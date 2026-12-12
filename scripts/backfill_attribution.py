"""Feature attribution for a model bundle that was judged before 0.50.0 (spec testing/deep-model-report-spec.md, section 8.3 step 4).

For each ``--bundle NAME=folder`` (a registered champion or challenger, or the pre-cutoff bundle it came from): scores the held-out stays
(admitted on or after ``--cutoff``) with the bundle, then writes ``NAME_attribution.json`` to ``--out-dir`` with

* grouped permutation importance (AUROC drop per feature group, paired bootstrap 95% interval) of the whole bundle's score;
* with ``--tokens`` and a bundle that reads intra-stay tokens: masking importance per token domain and for all tokens;
* TreeSHAP of every XGBoost component on a seeded sample of ``--shap-sample`` held-out stays (top 50 features, aggregate only);
* the bundle's scoring time per 1,000 stays on this machine.

No refit. Everything written is aggregate; the row-level frame stays in memory. Point the report at the files with the report config's
``attribution`` map ({ledger model id: path}). Use the pre-cutoff bundle: a bundle refitted on every stay has seen the held-out stays.

    python scripts/backfill_attribution.py --private-dir run_C380_private --run-json run_C380/Study_run.json --cutoff 2021-08-01 \\
        --bundle champion-v1=run_C380_private/champion/pre_2021-08-01 --out-dir run_C380_private/attribution
"""
import argparse
import json
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))
from omop_etl import __version__  # noqa: E402


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--private-dir", required=True)
    p.add_argument("--run-json", required=True)
    p.add_argument("--cutoff", default="2021-08-01")
    p.add_argument("--bundle", action="append", required=True, metavar="NAME=FOLDER")
    p.add_argument("--tokens", help="folder written by extract_intra_stay.py, for bundles that read intra-stay tokens")
    p.add_argument("--extra-features", nargs="+", help="as in run_challenger.py, for bundles fitted with extra features")
    p.add_argument("--shap-sample", type=int, default=2000)
    p.add_argument("--n-boot", type=int, default=200)
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--out-dir", required=True)
    a = p.parse_args(argv)

    from omop_etl import run_record as RR
    from omop_etl.challenger import load_study_frame, temporal_split_rows
    from omop_etl.model_bundle import load_model_bundle
    from omop_etl.study_report import prepare_model_matrix

    out = Path(a.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    df = load_study_frame(a.private_dir, a.run_json, extra_features=a.extra_features)
    extra = list(df.attrs.get("extra_columns", []))
    X, y = prepare_model_matrix(df)
    _, te = temporal_split_rows(df, a.cutoff)
    yte = y.iloc[te].to_numpy().astype(int)
    tok_te = doms = None
    if a.tokens:
        from omop_etl.intra_stay import align_stay_tokens, load_stay_tokens

        tok, _ = align_stay_tokens(df, load_stay_tokens(a.tokens))
        tok_te = tok[te]
        voc = Path(a.tokens) / "intra_stay_vocabulary.json"
        doms = RR.token_domains(json.loads(voc.read_text(encoding="utf-8"))["tokens"]) if voc.is_file() else {}
    rng = np.random.default_rng(2026)
    sample = np.sort(rng.choice(te, size=min(a.shap_sample, len(te)), replace=False))
    for spec in a.bundle:
        if "=" not in spec:
            p.error("--bundle takes NAME=FOLDER")
        name, folder = spec.split("=", 1)
        b = load_model_bundle(folder)
        if b.needs_tokens and tok_te is None:
            p.error(f"{name} reads intra-stay tokens: give --tokens")
        Xb = X.iloc[te][b.feature_names]
        if b.feature_spec.get("missing") != "native":  # as when scoring: fill with the bundle's values unless its components take NaN
            Xb = Xb.fillna({f["name"]: f["impute"] for f in b.feature_spec["features"]})
        Xb = Xb.to_numpy("float64")
        kw = {"X_seq": tok_te} if b.needs_tokens else {}
        b.predict_proba(Xb[:10], **({"X_seq": tok_te[:10]} if b.needs_tokens else {}))  # warm-up, not timed
        t0 = time.time()
        base = b.predict_proba(Xb, **kw)
        per_1000 = round(1000 * (time.time() - t0) / max(1, len(te)), 4)
        groups = RR.feature_groups(b.feature_names, extra)
        perm = {g: b.predict_proba(RR.permute_matrix(Xb, idx, a.seed + k), **kw) for k, (g, idx) in enumerate(groups.items())}
        attr = {"package_version": __version__, "arch": name, "bundle": Path(folder).name, "source": "backfill_attribution.py (no refit)",
                "method": "grouped permutation (AUROC drop, paired bootstrap 95% interval)", "n_boot": a.n_boot,
                "score_seconds_per_1000": per_1000, "n_heldout": int(len(te)),
                "groups": RR.grouped_permutation_importance(yte, base, perm, n_boot=a.n_boot, n_columns={g: len(v) for g, v in groups.items()})}
        if b.needs_tokens:
            masked = {f"intra-stay tokens: {d}": b.predict_proba(Xb, X_seq=RR.mask_tokens(tok_te, ids)) for d, ids in (doms or {}).items()}
            masked["intra-stay tokens: all"] = b.predict_proba(Xb, X_seq=RR.mask_tokens(tok_te, None))
            attr["masking"] = RR.grouped_permutation_importance(yte, base, masked, n_boot=a.n_boot)
        try:
            ts = RR.bundle_tree_shap(folder, X.iloc[sample], extra_columns=extra)
        except ImportError:
            ts = []
        if ts:
            attr["tree_shap"] = ts
        (out / f"{name}_attribution.json").write_text(json.dumps(attr, indent=1, default=str), encoding="utf-8")
        print(f"{name}: {len(groups)} feature groups, {len(attr.get('masking', []))} masks, {len(ts)} tree part(s); "
              f"scoring {per_1000 * 1000:.1f} ms per 1,000 stays -> {out / f'{name}_attribution.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
