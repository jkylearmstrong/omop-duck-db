"""How many local stays does a new site need to recalibrate the model? Reads the scores of a finished ``run_challenger.py --loso``; fits no model.

``--loso-dir`` is that run's output folder (``loso.json`` and the private ``loso_scores.parquet``). Each site's held-out stays are split by admission
date: the first ``--local-days`` days after the cutoff are the stays a new site could collect outcomes for, the stays admitted ``--gap-days`` later or
more are the ones its updated model is used on. :func:`omop_etl.local_update.local_update_report` then fits an intercept, a shrunken intercept
and Platt scaling on repeated draws of ``--sizes`` local stays and judges them on the later stays.

    python scripts/recalibrate_left_out_sites.py --loso-dir run_D09_private/main --private-dir run_C380_private \
        --run-json run_C380/Study_run.json --out-dir run_D12_private/recalibration

It stops unless the stored scores give the AUROC and O/E range recorded in ``loso.json``. ``local_update.json`` and the printed tables are aggregate only.
"""
import argparse
import json
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))
from omop_etl import __version__  # noqa: E402

KEYS = ["site_anon", "visit_occurrence_id"]


def admission_dates(scores: pd.DataFrame, frame: pd.DataFrame) -> pd.Series:
    """The admission date of every scored stay, matched by site and visit."""
    look = frame[KEYS + ["admit_date"]].copy()
    if look.duplicated(KEYS).any() or scores.duplicated(KEYS).any():
        raise SystemExit("a stay appears twice (site and visit): the scores cannot be matched to admission dates.")
    out = scores[KEYS].merge(look, on=KEYS, how="left", validate="one_to_one")["admit_date"]
    if out.isna().any():
        raise SystemExit("some scored stays are not in --private-dir: the scores come from another run.")
    return pd.to_datetime(out)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--loso-dir", required=True, help="output folder of run_challenger.py --loso (loso.json, loso_scores.parquet)")
    p.add_argument("--private-dir", required=True, help="the study run's private folder (features_<site>.parquet), for the admission dates")
    p.add_argument("--run-json", required=True, help="the study run's Study_run.json")
    p.add_argument("--models", nargs="+", default=["xgboost", "champion_config"], help="models of loso.json to update")
    p.add_argument("--sizes", type=int, nargs="+", default=[50, 100, 200, 500, 1000, 2000], help="numbers of local stays")
    p.add_argument("--local-days", type=int, default=180, help="local stays: admitted in this many days from the cutoff")
    p.add_argument("--gap-days", type=int, default=45, help="days left out after them (length of stay and 30-day follow-up)")
    p.add_argument("--n-draws", type=int, default=1000)
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--out-dir", required=True, help="folder for local_update.json (aggregate only)")
    a = p.parse_args(argv)

    from omop_etl.challenger import load_study_frame, site_left_out_report
    from omop_etl.local_update import local_update_report

    if a.local_days < 1 or a.gap_days < 30:
        p.error("--local-days must be at least 1, and --gap-days at least 30 (the outcome is a readmission within 30 days)")
    t0 = time.time()
    loso = json.loads((Path(a.loso_dir) / "loso.json").read_text(encoding="utf-8"))
    sc = pd.read_parquet(Path(a.loso_dir) / "loso_scores.parquet")
    missing = [m for m in a.models if f"p_{m}" not in sc.columns]
    if missing:
        p.error(f"--models: no scores for {', '.join(missing)}")
    probs = {m: sc[f"p_{m}"].to_numpy() for m in dict.fromkeys(a.models)}
    stored = {r["model"]: r for r in loso["models"]}
    now = {r["model"]: r for r in site_left_out_report(sc["y"], sc["site_anon"], probs, comparator=a.models[0], min_events=loso["min_events"], n_boot=0)["models"]}
    for m, r in now.items():
        if m not in stored or not np.allclose([r["mean_auroc"], *r["oe_range"]], [stored[m]["mean_auroc"], *stored[m]["oe_range"]], atol=0.0011):
            raise SystemExit(f"{m}: the stored scores do not give the AUROC and O/E range in loso.json. Nothing was computed.")
        print(f"check: {m} leave-one-site-out AUROC {r['mean_auroc']}, O/E {r['oe_range'][0]} to {r['oe_range'][1]}, as in loso.json")

    dates = admission_dates(sc, load_study_frame(a.private_dir, a.run_json))
    start = pd.Timestamp(loso["cutoff"])
    if (dates < start).any():
        raise SystemExit("a scored stay was admitted before the cutoff: the scores come from another run.")
    local_end = start + pd.Timedelta(days=a.local_days)
    local, later = (dates < local_end).to_numpy(), (dates >= local_end + pd.Timedelta(days=a.gap_days)).to_numpy()
    rep = {"package_version": __version__, "cutoff": loso["cutoff"], "local_days": a.local_days, "gap_days": a.gap_days,
           "note": "scores of models fitted without the site; updates fitted on draws of early held-out stays and judged on later ones",
           "local_share": round(float(local.mean()), 3), "later_share": round(float(later.mean()), 3),
           **local_update_report(sc["y"], sc["site_anon"], probs, local, later, sizes=a.sizes, n_draws=a.n_draws, min_events=loso["min_events"], seed=a.seed)}
    rep["seconds"] = round(time.time() - t0, 1)
    out = Path(a.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "local_update.json").write_text(json.dumps(rep, indent=1), encoding="utf-8")
    print(f"omop-duck-db {__version__}; sites judged {rep['sites_judged']}; local stays {rep['local_share']:.0%} and later stays {rep['later_share']:.0%} "
          f"of the held-out stays; sizes skipped (above the smallest site): {rep['sizes_skipped'] or 'none'}")
    cols = ["update", "n", "oe_range", "range_removed", "range_removed_ci", "site_oe_ci", "in_band_share", "worse_share", "slope", "slope_ci", "mean_auroc",
            "mean_auroc_ci", "reversed_share", "brier_change", "no_fit_share"]
    with pd.option_context("display.width", 250, "display.max_columns", None):
        for m in rep["models"]:
            print(f"\n== {m['model']}, judged on the later stays ==\nbefore: {json.dumps(m['before'])}")
            print(pd.DataFrame(m["after"]).reindex(columns=cols).to_string(index=False))
    print(f"\nsmallest n meeting the rule ({rep['rule']}): {json.dumps(rep['smallest_n'])}\ntotal {rep['seconds']} s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
