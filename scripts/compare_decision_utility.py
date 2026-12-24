"""Do the challengers change decisions, and what does each model cost? Reads stored scores and existing bundles; the only fit is one timed refit of the champion's configuration.

``--scores-dir`` is the output folder of ``run_challenger.py --archs xgboost ... --mean-of ... --loso`` (``xgboost_heldout_scores.parquet``,
``mean_of_heldout_scores.parquet``, ``loso_scores.parquet``, ``loso.json``). Four questions (:mod:`omop_etl.decision_utility`):

1. Who is flagged, and the net benefit: champion, XGBoost with the extra features, and the equal mean, on the later stays and at left-out sites.
2. How much of a gain depends on the seeds (needs ``--blend-dir``, the output of ``export_full_blend.py``, whose ``seed_scores.parquet`` has every seed).
3. Calibration and AUROC by sex, age, race, payer and admission source, at left-out sites and on the later stays of sites seen in training.
4. Cost: fitting time, scoring time on the CPU, bundle size, extra inputs.

    python scripts/compare_decision_utility.py --scores-dir run_D09_private/main --private-dir run_C380_private --run-json run_C380/Study_run.json \
        --benchmark run_C380_private/benchmark/Study_benchmark_manifest.json --champion-bundle run_C380_private/champion/pre_2021-08-01 \
        --challenger-bundle run_D11_private/xgb_ef_discharge/pre_2021-08-01 --blend-dir run_D15_private/blend \
        --extra-features run_E10c_private/encounter_fields run_E23_private/procedure_groups --exclude-features '^(mdc|drg)_' \
        --tokens run_C385_private/tokens_d14_t30 --out-dir run_D15_private/decision

It stops unless the stored scores belong to this frame and give the numbers in ``loso.json``. ``decision_utility.json`` and the printed tables are aggregate
only: no site label and no count.
"""
import argparse
import json
import os
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from omop_etl import __version__  # noqa: E402

KEYS = ["site_anon", "visit_occurrence_id"]
LABEL = {"8507": "male", "8532": "female"}


def read_scores(path: Path, base: pd.DataFrame | None = None) -> pd.DataFrame:
    """A stored score table; with ``base`` in that table's row order, and refused unless stays and outcomes are the same."""
    if not path.is_file():
        raise SystemExit(f"{path.name} is not in the folder given. Nothing was computed.")
    d = pd.read_parquet(path)
    if d.duplicated(KEYS).any():
        raise SystemExit(f"{path.name}: a stay appears twice (site and visit).")
    if base is None:
        return d.reset_index(drop=True)
    i = pd.MultiIndex.from_frame(d[KEYS]).get_indexer(pd.MultiIndex.from_frame(base[KEYS]))
    if len(d) != len(base) or (i < 0).any() or not np.array_equal(d["y"].to_numpy()[i], base["y"].to_numpy()):
        raise SystemExit(f"{path.name}: not the same stays or outcomes as the other scores. Nothing was computed.")
    return d.iloc[i].reset_index(drop=True)


def bundle_cost(folder: str | Path, X: pd.DataFrame, tokens, *, batch: int = 1000, repeats: int = 20) -> dict:
    """Size on disk, inputs, and the CPU time to score 1,000 stays with the loaded bundle (median of ``repeats``; reading the data is not included)."""
    from omop_etl.model_bundle import load_model_bundle

    b = load_model_bundle(folder)
    D = X[b.feature_names]
    if b.feature_spec.get("missing") != "native":
        D = D.fillna({f["name"]: f["impute"] for f in b.feature_spec["features"]})
    A = D.to_numpy("float64")
    n = min(batch, len(A))
    ms = []
    for r in range(repeats + 1):  # the first call loads the components and is not counted
        i = (np.arange(n) + r * n) % len(A)
        kw = {"X_seq": tokens[i]} if b.needs_tokens else {}
        t = time.perf_counter()
        b.predict_proba(A[i], **kw)
        ms.append(1000 * (time.perf_counter() - t) * 1000 / n)
    return {"size_mb": round(sum(f.stat().st_size for f in Path(folder).rglob("*") if f.is_file()) / 1e6, 2), "features": len(b.feature_names),
            "daily_tokens": bool(b.needs_tokens), "score_ms_per_1000": round(float(np.median(ms[1:])), 1)}


def main(argv=None) -> int:
    from run_challenger import _subgroups

    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--scores-dir", required=True)
    p.add_argument("--private-dir", required=True)
    p.add_argument("--run-json", required=True)
    p.add_argument("--benchmark", help="Study_benchmark_manifest.json: times one fit of the champion's configuration (its scores are thrown away)")
    p.add_argument("--champion-bundle", required=True, help="the champion's bundle fitted before the cutoff")
    p.add_argument("--challenger-bundle", required=True, help="the XGBoost challenger's bundle fitted before the cutoff (cost only)")
    p.add_argument("--blend-dir", help="output of export_full_blend.py; without it the seed table and the blend's cost are left out")
    p.add_argument("--extra-features", nargs="+", required=True)
    p.add_argument("--exclude-features", metavar="REGEX")
    p.add_argument("--tokens", help="folder of extract_intra_stay.py (cost of the blend)")
    p.add_argument("--num-threads", type=int)
    p.add_argument("--n-boot", type=int, default=1000)
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--out-dir", required=True, help="folder for decision_utility.json (aggregate only)")
    a = p.parse_args(argv)

    from omop_etl.challenger import drop_extra_columns, fit_temporal_challenger, load_study_frame, site_left_out_report, temporal_split_rows
    from omop_etl.decision_utility import decision_utility_report, group_calibration_report, one_hot_labels, seed_spread_report
    from omop_etl.run_record import _auroc
    from omop_etl.study_report import prepare_model_matrix, study_fit_predict

    if a.blend_dir and not a.tokens:
        p.error("--blend-dir needs --tokens")
    t0 = time.time()
    src = Path(a.scores_dir)
    xgb = read_scores(src / "xgboost_heldout_scores.parquet")
    mean = read_scores(src / "mean_of_heldout_scores.parquet", xgb)
    left = read_scores(src / "loso_scores.parquet", xgb)
    loso = json.loads((src / "loso.json").read_text(encoding="utf-8"))
    y, site = xgb["y"].to_numpy().astype(int), xgb["site_anon"].astype(str).to_numpy()

    df = load_study_frame(a.private_dir, a.run_json, extra_features=a.extra_features)
    where = pd.MultiIndex.from_frame(df[KEYS]).get_indexer(pd.MultiIndex.from_frame(xgb[KEYS]))
    te = temporal_split_rows(df, loso["cutoff"])[1]
    if len(where) != len(te) or not np.array_equal(np.sort(where), np.sort(te)) or not np.array_equal(df["readmitted_30d"].astype(int).to_numpy()[where], y):
        raise SystemExit("the stored scores are not of this frame's stays after the cutoff. Nothing was computed.")
    later = {"champion": xgb["p_champion"].to_numpy(), "xgboost": xgb["p_challenger"].to_numpy(), "mean_of": mean["p_challenger"].to_numpy()}
    away = {m: left[f"p_{m}"].to_numpy() for m in ("champion_config", "xgboost", "mean_of")}
    stored = {r["model"]: r for r in loso["models"]}
    for r in site_left_out_report(y, site, away, comparator="champion_config", min_events=loso["min_events"], n_boot=0)["models"]:
        if not np.allclose([r["mean_auroc"], *r["oe_range"]], [stored[r["model"]]["mean_auroc"], *stored[r["model"]]["oe_range"]], atol=0.0011):
            raise SystemExit(f"{r['model']}: the stored scores do not give the AUROC and O/E range in loso.json. Nothing was computed.")
        print(f"check: left-out sites, {r['model']}: AUROC {r['mean_auroc']}, O/E {r['oe_range'][0]} to {r['oe_range'][1]}, as in loso.json")
    print("check: later stays, AUROC " + ", ".join(f"{m} {_auroc(y, q):.3f}" for m, q in later.items()), flush=True)

    kw = dict(n_boot=a.n_boot, seed=a.seed, min_events=loso["min_events"])
    rep: dict = {"package_version": __version__, "cutoff": loso["cutoff"], "same_sites": decision_utility_report(
        y, later, [("xgboost", "champion"), ("mean_of", "champion"), ("mean_of", "xgboost")], **kw)}
    rep["left_out_sites"] = decision_utility_report(y, away, [("xgboost", "champion_config"), ("mean_of", "champion_config"), ("mean_of", "xgboost")], sites=site, **kw)

    groups = {k: v.astype(str).str.replace(r"\.0$", "", regex=True).replace(LABEL) for k, v in _subgroups(df, where, []).items()}
    held = df.iloc[where].reset_index(drop=True)
    for name, prefix, drop in (("payer", "payer", ["payer_secondary_any"]), ("admission source", "admit_src", [])):
        lab = one_hot_labels(held, prefix, exclude=drop)
        if lab is None:
            print(f"no {prefix}_* columns: {name} skipped")
        else:
            groups[name] = lab
    if not {"sex", "age_band"} <= set(groups):
        print(f"WARNING: groups found: {', '.join(groups)}; sex or age is not among them")
    rep["groups_same_sites"] = group_calibration_report(y, site, later, groups, **kw)
    rep["groups_left_out_sites"] = group_calibration_report(y, site, {m: away[m] for m in ("xgboost", "champion_config")}, groups, **kw)

    if a.exclude_features:
        df, _ = drop_extra_columns(df, a.exclude_features)
    extra = list(df.attrs.get("extra_columns", []))
    Xh = prepare_model_matrix(df)[0].iloc[where].reset_index(drop=True)
    cost = {"champion": bundle_cost(a.champion_bundle, Xh, None), "xgboost": bundle_cost(a.challenger_bundle, Xh, None)}
    if a.benchmark:
        cfg = json.loads(Path(a.benchmark).read_text(encoding="utf-8"))["selected"]["XGBoost"]["best_by_f1"]
        fp = study_fit_predict("XGBoost", cfg)
        fit_temporal_challenger(df.drop(columns=extra), fp, cutoff=loso["cutoff"], benchmark_manifest=a.benchmark)
        cost["champion"].update({"fits": 1, "fit_seconds": round(fp.timing["fit_seconds"], 1), "fitted_on": "cpu"})
    if a.blend_dir:
        bd = Path(a.blend_dir)
        ev = json.loads((bd / "v3_evidence.json").read_text(encoding="utf-8"))
        sc = read_scores(bd / "seed_scores.parquet", xgb)
        ids = {m: [c for c in sc.columns if c.startswith(f"p_{m}_")] for m in ("xgboost", "tabm", "seq")}
        seeds = {m: [sc[c].to_numpy() for c in cs] for m, cs in ids.items()}
        seeds["mean_of"] = [np.mean(t, axis=0) for t in zip(*(seeds[m] for m in ids), strict=True)]
        gap = {m: round(_auroc(y, np.mean(seeds[m], axis=0)) - _auroc(y, later[m]), 4) for m in ("xgboost", "mean_of")}
        same_champion = bool(np.allclose(sc["p_champion"], later["champion"], atol=1e-6))
        print(f"check: refitted blend against the stored scores, AUROC difference {gap}; same champion scores: {same_champion}")
        rep["refit"] = {"auroc_difference": gap, "same_champion": same_champion, "reproduces": bool(same_champion and max(map(abs, gap.values())) <= 0.002)}
        if not rep["refit"]["reproduces"]:
            print("WARNING: the refitted models are not the ones judged before; the seed table does not describe the stored scores")
        rep["seeds"] = seed_spread_report(y, sc["p_champion"], seeds, [*((m, "champion") for m in seeds), ("mean_of", "xgboost")], n_boot=a.n_boot, seed=a.seed)
        from omop_etl.intra_stay import align_stay_tokens, load_stay_tokens

        tok = align_stay_tokens(df, load_stay_tokens(a.tokens))[0][where]
        cost["mean_of"] = bundle_cost(bd / f"pre_{loso['cutoff']}", Xh, tok)
        fs = ev["fit_seconds"]
        cost["xgboost"].update({"fits": len(fs["xgboost"]), "fit_seconds": round(sum(fs["xgboost"]), 1), "fitted_on": "cpu"})
        cost["mean_of"].update({"fits": sum(map(len, fs.values())), "fit_seconds": round(sum(map(sum, fs.values())), 1), "fitted_on": f"cpu (trees), {ev['device']} (networks)"})
    rep["cost"] = {"cpu_threads": os.cpu_count(), "note": "tuning, reading the data and building the inputs are not included; scoring is on the CPU", "models": cost}
    rep["seconds"] = round(time.time() - t0, 1)

    out = Path(a.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "decision_utility.json").write_text(json.dumps(rep, indent=1), encoding="utf-8")
    print(f"omop-duck-db {__version__}")
    with pd.option_context("display.width", 250, "display.max_columns", None, "display.max_rows", None):
        for key, title in (("same_sites", "later stays, sites seen in training"), ("left_out_sites", "left-out sites")):
            r = rep[key]
            print(f"\n== 1. {title}: riskiest share flagged {r['flagged']}" + (f"; sites judged {r['sites_judged']}" if r["sites_judged"] else "") + " ==")
            print(pd.DataFrame(r["capacity"]).to_string(index=False))
            print("net benefit per 1,000 stays (flagging nobody = 0)")
            print(pd.DataFrame(r["curve"]).to_string(index=False))
            for c in r["contrasts"]:
                print(f"\n{c['new']} - {c['reference']}   changes decisions ({r['rule']}): {'YES' if c['changes_decisions'] else 'NO'}")
                print(pd.DataFrame(c["capacity"]).to_string(index=False))
                print(pd.DataFrame(c["net_benefit"]).to_string(index=False))
        if "seeds" in rep:
            print(f"\n== 2. seeds ({rep['seeds']['n_seeds']} per model), later stays, AUROC ==\n{pd.DataFrame(rep['seeds']['contrasts']).to_string(index=False)}")
        for key, title in (("groups_left_out_sites", "at left-out sites"), ("groups_same_sites", "on later stays, sites seen in training")):
            g = rep[key]
            print(f"\n== 3. calibration by group {title} ==\n{pd.DataFrame(g['groups']).to_string(index=False)}")
            print(f"hidden groups: {json.dumps(g['hidden'])}\noutside {g['band'][0]} to {g['band'][1]} after the site's level is corrected: {json.dumps(g['outside_band'])}")
        print(f"\n== 4. cost ({rep['cost']['note']}; {rep['cost']['cpu_threads']} CPU threads) ==\n{pd.DataFrame(cost).T.to_string()}")
    print(f"\ntotal {rep['seconds']} s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
