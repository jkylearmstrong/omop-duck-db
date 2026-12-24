"""What happens to the champion and a challenger when a site stops sending some features? Scores held-out stays with existing bundles; fits no model.

    python scripts/simulate_feature_outage.py --private-dir run_C380_private --run-json run_C380/Study_run.json --cutoff 2021-08-01 \
        --bundle champion=run_C380_private/champion/pre_2021-08-01 --bundle challenger=run_D11_private/xgb_ef_discharge/pre_2021-08-01 \
        --extra-features run_E10c_private/encounter_fields run_E23_private/procedure_groups --expect-auroc 0.713 0.723 --out-dir run_D13_private

Each ``--outage NAME=REGEX`` removes the matching features (default: albumin, the attending provider's specialty, and both), as the pipeline would write
them without the source. A model that does not use a feature is unaffected by its loss. The first bundle is the comparator. The script also tries
``score_cohort()`` on a batch with the outage and says whether its own check for empty features stops the scoring.
``feature_outage.json`` and the printed tables are aggregate only: no site label.
"""
import argparse
import json
import re
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from omop_etl import __version__  # noqa: E402

OUTAGES = ["albumin=^lab_albumin", "specialty=^spec_", "albumin_and_specialty=^(lab_albumin|spec_)"]


def stops_scoring(bundle, X: pd.DataFrame, pattern: str) -> bool:
    """Whether :func:`omop_etl.model_bundle.score_cohort` refuses a batch in which the features are gone (its ``empty_check``)."""
    from omop_etl.feature_outage import apply_outage
    from omop_etl.model_bundle import score_cohort

    batch = apply_outage(X, pattern)[0]
    try:
        score_cohort(bundle, batch, key_columns=[], on_violation="clip")
    except ValueError as e:
        if "missing in every scored row" not in str(e):
            raise
        return True
    return False


def main(argv=None) -> int:
    from check_conformal_coverage import named
    from export_challenger import _score

    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--private-dir", required=True)
    p.add_argument("--run-json", required=True)
    p.add_argument("--extra-features", nargs="+")
    p.add_argument("--cutoff", required=True, help="the date the bundles were fitted before; later stays are scored")
    p.add_argument("--bundle", action="append", required=True, metavar="NAME=FOLDER", help="a pre-cutoff bundle; the first is the comparator")
    p.add_argument("--expect-auroc", type=float, nargs="+", help="held-out AUROC of each bundle without an outage (within 0.0015), or the run stops")
    p.add_argument("--outage", action="append", metavar="NAME=REGEX", help=f"default: {' '.join(OUTAGES)}")
    p.add_argument("--n-boot", type=int, default=500)
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--out-dir", required=True, help="folder for feature_outage.json (aggregate only)")
    a = p.parse_args(argv)

    from omop_etl.challenger import load_study_frame, temporal_split_rows
    from omop_etl.feature_outage import outage_report
    from omop_etl.model_bundle import load_model_bundle
    from omop_etl.study_report import prepare_model_matrix

    bundles, outages = named(a.bundle, p), named(a.outage or OUTAGES, p)
    if a.expect_auroc and len(a.expect_auroc) != len(bundles):
        p.error("--expect-auroc needs one value per --bundle")
    t0 = time.time()
    df = load_study_frame(a.private_dir, a.run_json, extra_features=a.extra_features)
    X, y = prepare_model_matrix(df)
    tr, te = temporal_split_rows(df, a.cutoff)
    for name, folder in bundles.items():
        if json.loads((Path(folder) / "provenance.json").read_text(encoding="utf-8")).get("n_train") != len(tr):
            raise SystemExit(f"{name}: the bundle was not fitted on this frame's {len(tr):,} stays before the cutoff. Nothing was computed.")
    Xte, yte, rows = X.iloc[te].reset_index(drop=True), y.iloc[te].to_numpy().astype(int), np.arange(len(te))
    if a.expect_auroc:
        from sklearn.metrics import roc_auc_score

        for (name, folder), want in zip(bundles.items(), a.expect_auroc):
            got = float(roc_auc_score(yte, _score(folder, Xte, rows)))
            print(f"check: {name} held-out AUROC {got:.3f}")
            if abs(got - want) > 0.0015:
                raise SystemExit(f"{name}: expected AUROC {want}. Nothing was computed.")
    fns = {n: (lambda M, f=f: _score(f, M, rows)) for n, f in bundles.items()}
    rep = {"package_version": __version__, "cutoff": a.cutoff,
           **outage_report(yte, df.iloc[te]["site_anon"], Xte, fns, outages, comparator=next(iter(bundles)), n_boot=a.n_boot, seed=a.seed)}
    use = []
    for n, f in bundles.items():
        b = load_model_bundle(f)
        for o, pat in outages.items():
            cols = [c for c in b.feature_names if re.search(pat, c)]
            use.append({"model": n, "outage": o, "features_used": len(cols), "scoring_stops": stops_scoring(b, Xte.iloc[:200], pat) if cols else None})
    rep["guard"], rep["seconds"] = use, round(time.time() - t0, 1)
    out = Path(a.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "feature_outage.json").write_text(json.dumps(rep, indent=1), encoding="utf-8")
    t = pd.DataFrame(rep["rows"])
    with pd.option_context("display.width", 250, "display.max_columns", None, "display.max_colwidth", None):
        print(f"\nomop-duck-db {__version__}; {rep['n_stays']:,} held-out stays, sites judged {rep['sites_judged']}\n\n== outage at every site ==")
        print(t[[c for c in ("model", "outage", "auroc", "auroc_change", "auroc_change_ci", "gain", "gain_ci", "slope", "oe_ratio", "gate_calibration",
                             "sensitivity_top10", "ppv_top10", "rows_changed") if c in t]].to_string(index=False))
        print("\n== outage at one site at a time; and flagging with the cut-off kept ==")
        print(t.loc[t["outage"] != "none", ["model", "outage", "site_auroc_change", "site_oe_before", "site_oe_after", "flagged", "sensitivity_fixed_cutoff",
                                            "still_flagged"]].to_string(index=False))
        print("\n== does score_cohort() stop when the whole batch lacks the features? ==")
        print(pd.DataFrame(use).to_string(index=False))
    print(f"\ntotal {rep['seconds']} s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
