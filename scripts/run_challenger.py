"""Fit a deep challenger on the pre-cutoff stays of a finished study run, score the held-out stays, and judge it against the champion.

Reads the private per-site feature files of a run (``--private-dir``) and the run's decisions (``--run-json``), refits the network the way
the champion's comparator bundle was fitted (50/50 training sample, probabilities mapped back to the training rate), scores the stays
admitted on or after ``--cutoff`` with the network and with ``--champion-bundle`` (the pre-cutoff bundle), and runs the registry's promotion
gate on the two. Row-level scores stay in ``--out-dir`` (private); the printed report and ``<name>_report.json`` are aggregate only.

Example (a tabular MLP and a residual network against the champion's comparator, on a finished run):

    python scripts/run_challenger.py --private-dir run_C380_private --run-json run_C380/Study_run.json \
        --champion-bundle run_C380_private/champion/pre_2021-08-01 --benchmark run_C380_private/benchmark/Study_benchmark_manifest.json \
        --cutoff 2021-08-01 --archs mlp resnet --out-dir run_C381_private/challengers
"""
import argparse
import json
import sys
import time
from pathlib import Path

try:  # lightgbm 4.7 on Windows crashes in Dataset.set_label ("access violation") when pandas is imported first (C390): load it first
    import lightgbm  # noqa: F401
except ImportError:
    pass

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))
from omop_etl import __version__  # noqa: E402


def _subgroups(df: pd.DataFrame, rows: np.ndarray, explicit: list[str]) -> dict[str, pd.Series]:
    """Subgroup labels per held-out row: the named columns, else sex, race and an age band when the frame has them."""
    out: dict[str, pd.Series] = {}
    sub = df.iloc[rows].reset_index(drop=True)
    names = list(explicit)
    if not names:
        for key in ("gender", "sex", "race"):
            names += [c for c in sub.columns if key in str(c).lower() and sub[c].nunique(dropna=True) <= 12 and c not in names][:1]
    for c in names:
        if c in sub.columns:
            out[c] = sub[c].astype(str)
    if not explicit and "age" in sub.columns:
        out["age_band"] = pd.cut(pd.to_numeric(sub["age"], errors="coerce"), [-np.inf, 45, 65, 80, np.inf], labels=["<45", "45-64", "65-79", "80+"]).astype(str)
    return out


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--private-dir", required=True, help="the run's private folder (features_<site>.parquet)")
    p.add_argument("--run-json", required=True, help="the run's Study_run.json (its decisions are applied to the frame)")
    p.add_argument("--champion-bundle", required=True, help="the pre-cutoff champion bundle (comparator)")
    p.add_argument("--benchmark", help="Study_benchmark_manifest.json: refuse a frame whose feature hash or size differs")
    p.add_argument("--cutoff", default="2021-08-01", help="stays admitted on or after this date are held out")
    p.add_argument("--archs", nargs="+", default=["mlp", "resnet"], choices=["mlp", "resnet", "ft", "seq", "sard", "lightgbm", "catboost", "xgboost"],
                   help="ft is the FT-Transformer (DeepPLP-style); seq (deep arm B) needs --tokens; sard (deep arm C, a labelled extra arm using prior visits) needs --history; lightgbm and catboost are the shallow fairness-control baselines")
    p.add_argument("--epochs", type=int, default=40)
    p.add_argument("--batch-size", type=int, default=256)
    p.add_argument("--lr", type=float, default=2e-3)
    p.add_argument("--dropout", type=float, default=0.2)
    p.add_argument("--hidden", type=int, nargs="+", default=[256, 128], help="widths of the MLP layers")
    p.add_argument("--blocks", type=int, default=2); p.add_argument("--width", type=int, default=128)
    p.add_argument("--seeds", type=int, nargs="+", default=[42], help="one network per seed; the probabilities are averaged")
    p.add_argument("--history", help="folder written by extract_history.py (history_tokens.npz): the prior-visit history of arch sard")
    p.add_argument("--n-layers", type=int, default=2); p.add_argument("--n-heads", type=int, default=2)
    p.add_argument("--tokens", help="folder written by extract_intra_stay.py (intra_stay_tokens.npz): the intra-stay tokens of arch seq")
    p.add_argument("--d-token", type=int, default=32); p.add_argument("--d-model", type=int, default=64)
    p.add_argument("--blend", action="store_true",
                   help="also judge the equal-weight mean of the champion's probabilities and each network's (and, with several --archs, of all "
                        "networks): weights are fixed in advance, not tuned on the held-out stays")
    p.add_argument("--device", default="auto"); p.add_argument("--num-threads", type=int)
    p.add_argument("--subgroup-col", action="append", default=[], help="column of subgroup labels (repeatable); default sex, race, age band if present")
    p.add_argument("--criteria", help="JSON overriding the registry's DEFAULT_CRITERIA")
    p.add_argument("--n-boot", type=int, default=1000)
    p.add_argument("--out-dir", required=True, help="private folder for the row-level scores and the reports")
    a = p.parse_args(argv)

    from omop_etl import registry as R
    from omop_etl.challenger import blend_probabilities, fit_temporal_challenger, heldout_report, load_study_frame, temporal_split_rows
    from omop_etl.deep_models import device_report, make_mlp_fit_predict

    out = Path(a.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    df = load_study_frame(a.private_dir, a.run_json)
    _, te = temporal_split_rows(df, a.cutoff)
    crit = {**(json.loads(Path(a.criteria).read_text(encoding="utf-8")) if a.criteria else {}), "n_boot": a.n_boot}
    dev = device_report()
    print(f"omop-duck-db {__version__}; torch {dev['torch']}; device {dev['checked_device']}; N={len(df):,}; held out {100 * len(te) / len(df):.0f}%")
    scored: dict = {}
    tokens = None
    if "seq" in a.archs:
        from omop_etl.intra_stay import align_stay_tokens, load_stay_tokens

        if not a.tokens:
            p.error("--archs seq needs --tokens")
        tokens, missing = align_stay_tokens(df, load_stay_tokens(a.tokens))
        print(f"intra-stay tokens aligned: {tokens.shape[1]} days x {tokens.shape[2]} tokens; {100 * missing:.2f}% of stays without an entry")

    hist = hist_days = None
    if "sard" in a.archs:
        from omop_etl.history import align_history_tokens, load_history_tokens

        if not a.history:
            p.error("--archs sard needs --history; lightgbm and catboost are the shallow fairness-control baselines")
        hist, hist_days, missing = align_history_tokens(df, load_history_tokens(a.history))
        print(f"prior-visit history aligned: {hist.shape[1]} visits x {hist.shape[2]} concepts; {100 * missing:.2f}% of stays without an entry "
              f"(arm C sees visits before admission: report it apart from the index-stay-only arms)")

    def judge(name, sc, p_new, rep, prov, seconds):
        sc.to_parquet(out / f"{name}_heldout_scores.parquet")  # row-level: private
        sub = _subgroups(df, te, a.subgroup_col)
        gate = R.check_promotion(sc["y"], sc["p_champion"], p_new, sites=sc["site_anon"] if "site_anon" in sc else None,
                                 subgroups=sub or None, criteria=crit)
        checks = gate["checks"]
        report = {"package_version": __version__, "arch": name, "seeds": a.seeds, "epochs": a.epochs, "provenance": prov, "heldout": rep,
                  "gate_passed": gate["passed"], "gate": checks.to_dict(orient="records"), "criteria": gate["criteria"],
                  "subgroup_columns": sorted(sub), "seconds": round(seconds, 1)}
        (out / f"{name}_report.json").write_text(json.dumps(report, indent=1, default=str), encoding="utf-8")
        print(f"\n== {name} vs champion (comparator) on the held-out stays ({report['seconds']} s) ==")
        print(pd.DataFrame(rep).T.to_string())
        print(checks.to_string(index=False))
        print(f"promotion gate: {'PASSED' if gate['passed'] else 'NOT PASSED'}")

    for arch in a.archs:
        def fit_predict(xtr, ytr, xte, _arch=arch):
            ps = []
            for s in a.seeds:
                if _arch in ("lightgbm", "catboost", "xgboost"):
                    from omop_etl.gbm_models import make_gbm_fit_predict

                    ps.append(make_gbm_fit_predict(_arch, random_state=s, num_threads=a.num_threads)(xtr, ytr, xte))
                    continue
                fp = make_mlp_fit_predict(arch=_arch, hidden=a.hidden, blocks=a.blocks, width=a.width, dropout=a.dropout, epochs=a.epochs,
                                          batch_size=a.batch_size, lr=a.lr, device=a.device, random_state=s, num_threads=a.num_threads,
                                          tokens=hist if _arch == "sard" else tokens, visit_days=hist_days, d_token=a.d_token,
                                          d_model=a.d_model, n_layers=a.n_layers, n_heads=a.n_heads)
                ps.append(fp(xtr, ytr, xte))
            return np.mean(ps, axis=0)

        t1 = time.time()
        res = fit_temporal_challenger(df, fit_predict, cutoff=a.cutoff, champion_bundle=a.champion_bundle, benchmark_manifest=a.benchmark, name=arch,
                                       row_ids=(arch in ("seq", "sard")))
        scored[arch] = res
        judge(arch, res["scores"], res["scores"]["p_challenger"].to_numpy(), res["report"], res["provenance"], time.time() - t1)
    if a.blend:
        base = next(iter(scored.values()))["scores"]
        groups = {f"blend_{arch}": [scored[arch]["scores"]["p_challenger"].to_numpy()] for arch in scored}
        if len(scored) > 1:
            groups["blend_all"] = [scored[arch]["scores"]["p_challenger"].to_numpy() for arch in scored]
        for name, parts in groups.items():
            p_blend = blend_probabilities(base["p_champion"].to_numpy(), np.mean(parts, axis=0))
            sc = base.drop(columns=["p_challenger"]).assign(p_challenger=p_blend)
            prov = {**next(iter(scored.values()))["provenance"], "name": name, "blend": "equal-weight mean of the champion and the network mean"}
            rep = {name: heldout_report(sc["y"], p_blend), "champion": next(iter(scored.values()))["report"]["champion"]}
            judge(name, sc, p_blend, rep, prov, 0.0)
    print(f"\nrow-level scores (private): {out}; total {round(time.time() - t0, 1)} s")
    return 0  # the gate result is a finding, not a failure of the run


if __name__ == "__main__":
    raise SystemExit(main())
