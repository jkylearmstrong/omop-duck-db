"""Why do the 90% conformal sets cover less, and what repairs them? Reads model bundles and stored leave-one-site-out risks; fits no model.

Two parts, either can be left out:

1. ``--bundle NAME=FOLDER`` (repeatable; bundles fitted on the stays admitted before ``--cutoff``): class-conditional thresholds from the stays the bundle
   was fitted on, from a random half of the held-out stays, and from the early held-out stays (:func:`omop_etl.conformal_coverage.calibration_source_report`),
   once per outcome and once per outcome and ``--group-col``.
2. ``--loso-dir`` (output folder of ``run_challenger.py --loso``): coverage at sites the model never saw, with thresholds from the other sites, from a few
   local stays, or both (:func:`omop_etl.conformal_coverage.left_out_site_coverage`).

Early held-out stays: admitted in the first ``--local-days`` days from the cutoff. Later ones: admitted ``--gap-days`` after those or later, so that the
early outcomes are known.

    python scripts/check_conformal_coverage.py --private-dir run_C380_private --run-json run_C380/Study_run.json --cutoff 2021-08-01 \
        --bundle champion=run_C380_private/champion/pre_2021-08-01 --loso-dir run_D09_private/main --out-dir run_D13_private

``conformal_coverage.json`` and the printed tables are aggregate only: no site or group label.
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


def named(values, p) -> dict[str, str]:
    out = {}
    for v in values or []:
        name, _, folder = v.partition("=")
        if not name or not folder or name in out:
            p.error(f"expected NAME=FOLDER with a new name, got {v!r}")
        out[name] = folder
    return out


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--private-dir", required=True, help="the study run's private folder (features_<site>.parquet)")
    p.add_argument("--run-json", required=True, help="the study run's Study_run.json")
    p.add_argument("--extra-features", nargs="+", help="extra-feature tables, needed when a bundle uses them")
    p.add_argument("--cutoff", required=True, help="the date the bundles were fitted before")
    p.add_argument("--bundle", action="append", metavar="NAME=FOLDER", help="a pre-cutoff bundle (part 1)")
    p.add_argument("--expect-auroc", type=float, help="held-out AUROC the first bundle must have (within 0.0015), or the run stops")
    p.add_argument("--group-col", default="race_concept_id", help="column for thresholds per group in part 1")
    p.add_argument("--loso-dir", help="folder with loso.json and loso_scores.parquet (part 2)")
    p.add_argument("--models", nargs="+", default=["xgboost", "champion_config"], help="models of loso.json (part 2)")
    p.add_argument("--sizes", type=int, nargs="+", default=[50, 100, 200, 500, 1000, 2000], help="numbers of local stays (part 2)")
    p.add_argument("--alpha", type=float, default=0.10)
    p.add_argument("--local-days", type=int, default=180)
    p.add_argument("--gap-days", type=int, default=45)
    p.add_argument("--n-draws", type=int, default=1000)
    p.add_argument("--n-splits", type=int, default=200)
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--out-dir", required=True, help="folder for conformal_coverage.json (aggregate only)")
    a = p.parse_args(argv)

    from omop_etl.challenger import load_study_frame, site_left_out_report, temporal_split_rows
    from omop_etl.conformal_coverage import calibration_source_report, left_out_site_coverage

    bundles = named(a.bundle, p)
    if not bundles and not a.loso_dir:
        p.error("give --bundle, --loso-dir or both")
    if a.local_days < 1 or a.gap_days < 30:
        p.error("--local-days must be at least 1, and --gap-days at least 30 (the outcome is a readmission within 30 days)")
    t0 = time.time()
    start = pd.Timestamp(a.cutoff)
    end = start + pd.Timedelta(days=a.local_days)

    def periods(dates: pd.Series) -> tuple[np.ndarray, np.ndarray]:
        return ((dates >= start) & (dates < end)).to_numpy(), (dates >= end + pd.Timedelta(days=a.gap_days)).to_numpy()

    df = load_study_frame(a.private_dir, a.run_json, extra_features=a.extra_features)
    rep = {"package_version": __version__, "cutoff": a.cutoff, "local_days": a.local_days, "gap_days": a.gap_days, "bundles": [], "left_out_sites": None}
    pd.set_option("display.width", 250, "display.max_columns", None)

    if bundles:
        from export_challenger import _score
        from sklearn.metrics import roc_auc_score

        from omop_etl.study_report import prepare_model_matrix

        X, y = prepare_model_matrix(df)
        yv = y.to_numpy().astype(int)
        early, later = periods(pd.to_datetime(df["admit_date"]).reset_index(drop=True))
        tr, te = temporal_split_rows(df, a.cutoff)
        fitted = np.zeros(len(yv), bool)
        fitted[tr] = True
        groups = df[a.group_col].astype(str).to_numpy() if a.group_col in df.columns else None
        if groups is None:
            print(f"no column {a.group_col!r}: thresholds per group are left out")
        for i, (name, folder) in enumerate(bundles.items()):
            prov = json.loads((Path(folder) / "provenance.json").read_text(encoding="utf-8"))
            if prov.get("n_train") != len(tr):  # a bundle fitted on every stay would make each held-out stay a fitted one
                raise SystemExit(f"{name}: the bundle was not fitted on this frame's {len(tr):,} stays before the cutoff. Nothing was computed.")
            pv = _score(folder, X, np.arange(len(yv)))
            auc = float(roc_auc_score(yv[te], pv[te]))
            print(f"check: {name} held-out AUROC {auc:.3f} on {len(te):,} stays")
            if i == 0 and a.expect_auroc is not None and abs(auc - a.expect_auroc) > 0.0015:
                raise SystemExit(f"{name}: expected AUROC {a.expect_auroc}. Nothing was computed.")
            entry = {"model": name, "heldout_auroc": round(auc, 4)}
            for label, g in (("per_outcome", None), ("per_outcome_and_group", groups)):
                if label == "per_outcome" or g is not None:
                    entry[label] = r = calibration_source_report(yv, pv, fitted, early, later, groups=g, alpha=a.alpha, n_splits=a.n_splits, seed=a.seed)
                    print(f"\n== {name}, thresholds {label.replace('_', ' ')}; AUROC {json.dumps(r['auroc'])} ==\n{pd.DataFrame(r['sources']).to_string(index=False)}")
            rep["bundles"].append(entry)

    if a.loso_dir:
        from recalibrate_left_out_sites import admission_dates

        loso = json.loads((Path(a.loso_dir) / "loso.json").read_text(encoding="utf-8"))
        sc = pd.read_parquet(Path(a.loso_dir) / "loso_scores.parquet")
        if loso["cutoff"] != a.cutoff:
            p.error("--cutoff is not the one in loso.json")
        missing = [m for m in a.models if f"p_{m}" not in sc.columns]
        if missing:
            p.error(f"--models: no scores for {', '.join(missing)}")
        probs = {m: sc[f"p_{m}"].to_numpy() for m in dict.fromkeys(a.models)}
        stored = {r["model"]: r["mean_auroc"] for r in loso["models"]}
        for r in site_left_out_report(sc["y"], sc["site_anon"], probs, comparator=a.models[0], min_events=loso["min_events"], n_boot=0)["models"]:
            if abs(r["mean_auroc"] - stored.get(r["model"], -1)) > 0.0011:
                raise SystemExit(f"{r['model']}: the stored scores do not give the AUROC in loso.json. Nothing was computed.")
            print(f"check: {r['model']} leave-one-site-out AUROC {r['mean_auroc']}, as in loso.json")
        early, later = periods(admission_dates(sc, df))
        rep["left_out_sites"] = r = left_out_site_coverage(sc["y"], sc["site_anon"], probs, early, later, sizes=a.sizes, alpha=a.alpha, n_draws=a.n_draws,
                                                           min_events=loso["min_events"], seed=a.seed)
        print(f"\nleft-out sites judged: {r['sites_judged']}; sizes skipped (above the smallest site): {r['sizes_skipped'] or 'none'}")
        for m in r["models"]:
            print(f"\n== {m['model']}, site left out, judged on the later stays ==\n{pd.DataFrame(m['rows']).to_string(index=False)}")
        print(f"\nsmallest n meeting the rule ({r['rule']}): {json.dumps(r['smallest_n'])}")

    rep["seconds"] = round(time.time() - t0, 1)
    out = Path(a.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "conformal_coverage.json").write_text(json.dumps(rep, indent=1), encoding="utf-8")
    print(f"\nomop-duck-db {__version__}; total {rep['seconds']} s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
