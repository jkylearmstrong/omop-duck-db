"""Fit a deep challenger on the pre-cutoff stays of a finished study run, score the held-out stays, and judge it against the champion.

Reads the private per-site feature files of a run (``--private-dir``) and the run's decisions (``--run-json``), refits the network the way
the champion's comparator bundle was fitted (50/50 training sample, probabilities mapped back to the training rate), scores the stays
admitted on or after ``--cutoff`` with the network and with ``--champion-bundle`` (the pre-cutoff bundle), and runs the registry's promotion
gate on the two. Row-level scores stay in ``--out-dir`` (private); the printed report and ``<name>_report.json`` are aggregate only.

Example (a tabular MLP and a residual network against the champion's comparator, on a finished run):

    python scripts/run_challenger.py --private-dir run_C380_private --run-json run_C380/Study_run.json \
        --champion-bundle run_C380_private/champion/pre_2021-08-01 --benchmark run_C380_private/benchmark/Study_benchmark_manifest.json \
        --cutoff 2021-08-01 --archs mlp resnet --out-dir run_C381_private/challengers

0.45.0: ``--archs tabm`` (TabM-mini) and ``fused`` (dense + stay tokens + prior visits, needs --tokens and/or --history); SARD reverse
distillation (``--distill``, ``--distill-epochs``) and masked-token pretraining of the stay encoder (``--pretrain-epochs``) for any
network that can use them; ``--tune N`` random hyperparameter search judged on the latest ``--tune-val-share`` of the pre-cutoff stays
(never on the held-out stays), the best configuration then refitted with every seed; ``--external NAME=PATH`` judges probabilities
produced outside the package (for example by ``scripts/run_deepplp_challenger.R``) against the champion on the same held-out stays.

0.47.0: ``--archs study_lr study_rf study_hgb study_xgb`` refit the manuscript's own models (the configuration the study's grid search selected,
``--study-select f1`` as in the paper's Table 2) on the pre-cutoff stays and judge them on the same held-out stays, so the deep arms can be
compared with the models the paper reports and not only with the champion. ``study_xgb`` with ``f1`` is the champion's configuration.

Next release: ``--loso`` repeats every arch leave-one-site-out on the same held-out stays (each site scored by a model fitted on the other
sites' pre-cutoff stays) against the champion's configuration refitted the same way, and writes ``loso.json``; ``--mean-of`` judges the equal
mean of some of the fitted archs; ``--exclude-features`` drops extra columns by name (billing-time DRG/MDC); ``--archs chronosite
chronosite_tokens`` run ChronoSite-Net here, against the same comparator as everything else; ``--expect-champion-auroc`` stops the run when
the comparator does not score what it should. ``--expect-champion`` stops it when ``--champion-bundle`` is not the one named: fit the champion
once and copy the bundle between machines, because a second fit is another model. Every report records the bundle under ``champion_bundle``.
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
    """Subgroup labels per held-out row: the named columns, else sex, race and an age band when the frame has them. The study frame calls them
    ``female`` (0 / 1, with ``sex_unknown`` where that is recorded), ``race_concept_id`` and ``age_at_index``."""
    out: dict[str, pd.Series] = {}
    sub = df.iloc[rows].reset_index(drop=True)
    names = list(explicit)
    if not names:
        for key in ("gender", "sex", "race"):
            names += [c for c in sub.columns if key in str(c).lower() and sub[c].nunique(dropna=True) <= 12 and c not in names][:1]
    for c in names:
        if c in sub.columns:
            out[c] = sub[c].astype(str)
    if not explicit and "female" in sub.columns and not any("sex" in c or "gender" in c for c in out if c != "sex_unknown"):
        f = pd.to_numeric(sub["female"], errors="coerce")
        lab = f.map({0: "male", 1: "female"}).fillna("unknown")
        out.pop("sex_unknown", None)
        if "sex_unknown" in sub.columns:
            lab = lab.mask(pd.to_numeric(sub["sex_unknown"], errors="coerce") == 1, "unknown")
        out["sex"] = lab
    age = next((c for c in ("age_at_index", "age") if c in sub.columns), None)
    if not explicit and age:
        out["age_band"] = pd.cut(pd.to_numeric(sub[age], errors="coerce"), [-np.inf, 45, 65, 80, np.inf], right=False, labels=["<45", "45-64", "65-79", "80+"]).astype(str)
    return out


_LOG = "log"

#: the manuscript models (0.47.0): arch name -> model name in :func:`omop_etl.study_report.default_model_grid`
STUDY_ARCHS = {"study_lr": "Logistic Regression", "study_rf": "Random Forest", "study_hgb": "HistGBM", "study_xgb": "XGBoost"}
#: ChronoSite-Net (:mod:`omop_etl.chronosite_net`), without and with the intra-stay tokens
CHRONOSITE_ARCHS = ("chronosite", "chronosite_tokens")
SPACES = {
    "mlp": {"hidden": [[128, 64], [256, 128], [512, 256], [512, 256, 128]], "dropout": [0.1, 0.2, 0.3, 0.4], "lr": (_LOG, 3e-4, 3e-3),
            "weight_decay": [1e-5, 1e-4, 1e-3], "batch_size": [256, 512, 1024]},
    "resnet": {"blocks": [2, 3, 4, 6], "width": [128, 256, 512], "dropout": [0.1, 0.2, 0.3, 0.4], "lr": (_LOG, 3e-4, 3e-3),
               "weight_decay": [1e-5, 1e-4, 1e-3], "batch_size": [256, 512, 1024]},
    "ft": {"d_token": [16, 32, 64], "n_layers": [1, 2, 3], "n_heads": [2, 4], "dropout": [0.1, 0.2, 0.3], "lr": (_LOG, 1e-4, 1e-3),
           "weight_decay": [1e-5, 1e-4], "batch_size": [512, 1024]},
    "tabm": {"k": [8, 16, 32], "hidden": [[256, 256], [512, 512], [256, 256, 256]], "dropout": [0.1, 0.2, 0.3], "lr": (_LOG, 3e-4, 3e-3),
             "weight_decay": [1e-5, 1e-4, 1e-3], "batch_size": [256, 512, 1024]},
    "seq": {"d_token": [16, 32, 64], "d_model": [32, 64, 128], "dropout": [0.1, 0.2, 0.3], "lr": (_LOG, 3e-4, 3e-3), "weight_decay": [1e-5, 1e-4],
            "pretrain_epochs": [0, 2]},
    "sard": {"d_model": [32, 64], "n_layers": [1, 2], "n_heads": [2, 4], "dropout": [0.1, 0.2, 0.3], "lr": (_LOG, 1e-4, 1e-3),
             "weight_decay": [1e-5, 1e-4, 1e-3], "distill": [0.0, 0.15], "distill_epochs": [0, 2]},
    "fused": {"d_token": [16, 32], "d_model": [32, 64], "n_layers": [1, 2], "n_heads": [2, 4], "dropout": [0.1, 0.2, 0.3], "lr": (_LOG, 1e-4, 1e-3),
              "weight_decay": [1e-5, 1e-4], "distill": [0.0, 0.15], "distill_epochs": [0, 2], "pretrain_epochs": [0, 2]},
    "grud": {"d_model": [32, 64, 128], "dropout": [0.1, 0.2, 0.3], "lr": (_LOG, 3e-4, 3e-3), "weight_decay": [1e-5, 1e-4]},
}


def sample_space(arch: str, n: int, seed: int) -> list[dict]:
    """``n`` random settings from the arch's search space (seeded); lists are choices, ``("log", lo, hi)`` a log-uniform range."""
    rng = np.random.default_rng(seed)
    out = []
    for _ in range(max(0, n)):
        d = {}
        for k, v in SPACES[arch].items():
            if isinstance(v, tuple) and v[0] == _LOG:
                d[k] = float(f"{np.exp(rng.uniform(np.log(v[1]), np.log(v[2]))):.2e}")
            else:
                d[k] = v[int(rng.integers(len(v)))]
        out.append(d)
    return out


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--private-dir", required=True, help="the run's private folder (features_<site>.parquet)")
    p.add_argument("--run-json", required=True, help="the run's Study_run.json (its decisions are applied to the frame)")
    p.add_argument("--champion-bundle", required=True, help="the pre-cutoff champion bundle (comparator)")
    p.add_argument("--expect-champion", metavar="FILE|SHA256", help="the champion's fingerprint (omop-duckdb registry fingerprint, written where it "
                   "was fitted) or its manifest SHA-256: stop before any fit when --champion-bundle is another bundle or scores differently here")
    p.add_argument("--benchmark", help="Study_benchmark_manifest.json: refuse a frame whose feature hash or size differs")
    p.add_argument("--cutoff", default="2021-08-01", help="stays admitted on or after this date are held out")
    p.add_argument("--archs", nargs="*", default=["mlp", "resnet"],
                   choices=["mlp", "resnet", "ft", "tabm", "seq", "sard", "fused", "grud", "lightgbm", "catboost", "xgboost", "chronosite",
                            "chronosite_tokens"] + list(STUDY_ARCHS),
                   help="study_lr, study_rf, study_hgb and study_xgb are the manuscript's own models (logistic regression, random forest, HistGBM, "
                        "XGBoost) in the configuration the study's grid search selected (--study-select; needs --benchmark), refitted on the "
                        "pre-cutoff stays (0.47.0); ft is the FT-Transformer (DeepPLP-style); tabm is TabM-mini; seq (deep arm B) needs --tokens; sard (deep arm C, a labelled "
                        "extra arm using prior visits) needs --history; fused needs --tokens and/or --history (with --history it is an arm C model); "
                        "grud is GRU-D on the lab and vital values per day (needs --daily-values); "
                        "lightgbm and catboost are the shallow fairness-control baselines; chronosite and chronosite_tokens (needs --tokens) are "
                        "ChronoSite-Net with its own default settings (only --epochs, --seeds and --device apply; --tune skips it). Give no arch with --external to judge outside scores only")
    p.add_argument("--study-select", choices=["f1", "auc", "fixed"], default="f1",
                   help="which configuration of each manuscript model: the one tuned for F1 (the paper's Table 2), for AUC-ROC, or the fixed benchmark")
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
    p.add_argument("--daily-values", help="folder written by extract_daily_values.py (daily_values.npz): the lab and vital values per day of arch grud")
    p.add_argument("--d-token", type=int, default=32); p.add_argument("--d-model", type=int, default=64)
    p.add_argument("--weight-decay", type=float, default=1e-4); p.add_argument("--patience", type=int, default=5)
    p.add_argument("--k", type=int, default=8, help="TabM ensemble members")
    p.add_argument("--npools", type=int, default=4, help="learned poolings over prior visits (sard, fused)")
    p.add_argument("--distill", type=float, default=0.0, help="weight of the teacher term after the distillation stage (SARD used 0.15)")
    p.add_argument("--distill-epochs", type=int, default=0, help="epochs fitting the logistic-regression teacher's probabilities first (SARD used 2)")
    p.add_argument("--teacher-c", type=float, default=0.1, help="inverse L2 strength of the teacher")
    p.add_argument("--pretrain-epochs", type=int, default=0, help="masked-token pretraining epochs of the stay encoder (seq, fused with --tokens)")
    p.add_argument("--mask-rate", type=float, default=0.15)
    p.add_argument("--tune", type=int, default=0, help="random-search trials per network (the first is the command-line setting), one seed each, "
                                                       "judged by AUROC on the latest --tune-val-share of the pre-cutoff stays")
    p.add_argument("--tune-val-share", type=float, default=0.15)
    p.add_argument("--tune-seed", type=int, default=2026)
    p.add_argument("--external", action="append", default=[], metavar="NAME=PATH",
                   help="parquet of held-out probabilities made elsewhere (columns site_anon, visit_occurrence_id or person_id, and p), or the folder "
                        "of a model bundle that reads the study's features, which is scored here: judged against the champion like a network (repeatable)")
    p.add_argument("--extra-features", nargs="+", help="one or more folders (or parquets) written by extract_encounter_fields.py / extract_procedure_groups.py: columns joined to "
                   "the study features by site and visit, for every arch (0.47.0; the champion comparator keeps its own features)")
    p.add_argument("--blend", action="store_true",
                   help="also judge the equal-weight mean of the champion's probabilities and each network's (and, with several --archs, of all "
                        "networks): weights are fixed in advance, not tuned on the held-out stays")
    p.add_argument("--exclude-features", metavar="REGEX", help="drop the --extra-features columns whose name matches (for example '^(mdc|drg)_': DRG and "
                   "MDC are assigned at billing, after discharge). Study features are never dropped; a pattern that matches nothing is an error")
    p.add_argument("--mean-of", nargs="+", metavar="ARCH", help="also judge the equal mean of these fitted archs, without the champion (reported as mean_of)")
    p.add_argument("--loso", action="store_true",
                   help="also leave each site out: its held-out stays are scored by the archs fitted on the other sites' pre-cutoff stays, compared with the "
                        "champion's configuration refitted the same way (needs --benchmark; writes loso.json). Settings tuned with --tune saw every site")
    p.add_argument("--loso-seeds", type=int, nargs="+", help="seeds of the --loso fits (default: --seeds)")
    p.add_argument("--expect-champion-auroc", type=float, help="stop before any fit unless the champion's held-out AUROC is within 0.002 of this")
    p.add_argument("--device", default="auto"); p.add_argument("--num-threads", type=int)
    p.add_argument("--subgroup-col", action="append", default=[], help="column of subgroup labels (repeatable); default sex, race, age band if present")
    p.add_argument("--criteria", help="JSON overriding the registry's DEFAULT_CRITERIA")
    p.add_argument("--n-boot", type=int, default=1000)
    p.add_argument("--curve-boot", type=int, default=200, help="bootstrap draws for the net-benefit differences and the grouped permutation intervals")
    p.add_argument("--nb-thresholds", type=float, nargs="*", default=[0.10, 0.15, 0.20], help="thresholds of the net-benefit difference from the champion")
    p.add_argument("--no-attribution", dest="attribution", action="store_false",
                   help="skip the grouped permutation importance (<name>_attribution.json); it costs one extra scoring pass per feature group")
    p.add_argument("--shap-sample", type=int, default=2000, help="held-out stays (seeded sample) for TreeSHAP of tree models and of the champion")
    p.add_argument("--no-pairwise", dest="pairwise", action="store_false", help="skip pairwise.json (paired AUROC differences between the fitted archs)")
    p.add_argument("--save-models", metavar="DIR", help="also save every judged model there as a bundle (<prefix>-<name>/ and <prefix>-<name>.json), for "
                   "'omop-duckdb registry register-run'. The held-out stays are then scored from the saved file. Private: weights fitted on patient data")
    p.add_argument("--save-prefix", help="start of the saved models' ids (default: the name of --out-dir); use the run's label, ids must be new in the registry")
    p.add_argument("--run-label", help="the run's name, sealed into every saved model (default: the start of --save-prefix up to the first '-')")
    p.add_argument("--save-tolerance", type=float, default=1e-5, help="largest accepted difference between a saved file's risks and the fitted model's")
    p.add_argument("--out-dir", required=True, help="private folder for the row-level scores and the reports")
    a = p.parse_args(argv)

    from omop_etl import registry as R
    from omop_etl.challenger import (ChallengerError, blend_probabilities, drop_extra_columns, fit_site_left_out, fit_temporal_challenger,
                                     heldout_report, load_study_frame, site_left_out_report, temporal_split_rows)
    from omop_etl.deep_models import device_report, make_mlp_fit_predict

    if a.mean_of and (len(set(a.mean_of)) < 2 or not set(a.mean_of) <= set(a.archs)):
        p.error("--mean-of takes two or more of the --archs")
    if a.loso and not (a.archs and a.benchmark):
        p.error("--loso needs at least one arch, and --benchmark for the champion's configuration")
    if a.save_models:
        from omop_etl.model_saver import RunSaver, _torch

        _torch()  # stop now, not after the fits, when the packages that write the files are missing
    out = Path(a.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    champ_id = R.champion_identity(a.champion_bundle, a.expect_champion)
    df = load_study_frame(a.private_dir, a.run_json, extra_features=a.extra_features)
    extra_cols = list(df.attrs.get("extra_columns", []))
    if extra_cols:
        print(f"extra features joined (deep-model / champion track, not the paper): {len(extra_cols)} columns from {len(a.extra_features)} table(s)")
    if a.exclude_features:
        try:
            df, drop = drop_extra_columns(df, a.exclude_features)
        except ChallengerError as exc:
            p.error(f"--exclude-features: {exc}")
        extra_cols = df.attrs["extra_columns"]
        print(f"excluded {len(drop)} extra column(s) matching {a.exclude_features!r}: {', '.join(drop)}")
    tr, te = temporal_split_rows(df, a.cutoff)
    if a.expect_champion_auroc is not None:
        r0 = fit_temporal_challenger(df, extra_columns=extra_cols, fit_predict=None, cutoff=a.cutoff, champion_bundle=a.champion_bundle, benchmark_manifest=a.benchmark)
        got = r0["report"]["champion"]["auroc"]
        if abs(got - a.expect_champion_auroc) > 0.0021:
            raise SystemExit(f"the champion scores AUROC {got:.3f} on the held-out stays, not {a.expect_champion_auroc:.3f}: its inputs are not the ones "
                             "it was fitted on, so no comparison would be valid. Nothing was fitted.")
        print(f"comparator check: champion held-out AUROC {got:.3f} (expected {a.expect_champion_auroc:.3f})")
    from omop_etl.study_report import prepare_model_matrix

    Xd, yd = prepare_model_matrix(df)
    drift_frames = (Xd.iloc[tr], Xd.iloc[te])  # 0.49.0: feature drift, pre-cutoff vs held-out (reported in every gate, not blocking)
    crit = {**(json.loads(Path(a.criteria).read_text(encoding="utf-8")) if a.criteria else {}), "n_boot": a.n_boot}
    dev = device_report()
    print(f"omop-duck-db {__version__}; torch {dev['torch']}; device {dev['checked_device']}; N={len(df):,}; held out {100 * len(te) / len(df):.0f}%")
    scored: dict = {}
    tokens = None
    if "seq" in a.archs or "chronosite_tokens" in a.archs or ("fused" in a.archs and a.tokens):
        from omop_etl.intra_stay import align_stay_tokens, load_stay_tokens

        if not a.tokens:
            p.error("--archs seq and chronosite_tokens need --tokens")
        tokens, missing = align_stay_tokens(df, load_stay_tokens(a.tokens))
        print(f"intra-stay tokens aligned: {tokens.shape[1]} days x {tokens.shape[2]} tokens; {100 * missing:.2f}% of stays without an entry")

    hist = hist_days = None
    if "sard" in a.archs or ("fused" in a.archs and a.history):
        from omop_etl.history import align_history_tokens, load_history_tokens

        if not a.history:
            p.error("--archs sard needs --history; lightgbm and catboost are the shallow fairness-control baselines")
        hist, hist_days, missing = align_history_tokens(df, load_history_tokens(a.history))
        print(f"prior-visit history aligned: {hist.shape[1]} visits x {hist.shape[2]} concepts; {100 * missing:.2f}% of stays without an entry "
              f"(arm C sees visits before admission: report it apart from the index-stay-only arms)")

    values = value_note = value_arrays = None
    if "grud" in a.archs:
        from omop_etl.daily_values import align_daily_values, load_daily_values, scale_values, value_scale

        if not a.daily_values:
            p.error("--archs grud needs --daily-values")
        table = load_daily_values(a.daily_values)
        values, missing = align_daily_values(df, table)
        value_note = {"concepts": table["concepts"], "shape": list(values.shape[1:]), "scale": value_scale(values[tr])}  # centre and scale: pre-cutoff stays only
        value_arrays = dict(zip(("obs", "obs_mask"), scale_values(values, value_note["scale"])))
        print(f"daily values aligned: {values.shape[1]} days x {values.shape[2]} concepts; {100 * missing:.2f}% of stays without an entry")

    from omop_etl import run_record as RR

    months = pd.to_datetime(df.iloc[te]["admit_date"]).to_numpy() if "admit_date" in df.columns else None
    nb_t = tuple(a.nb_thresholds)

    def arch_inputs(arch):
        return RR.model_inputs(extra_columns=extra_cols, tokens=(arch in ("seq", "chronosite_tokens") or (arch == "fused" and bool(a.tokens))),
                               history=(arch == "sard" or (arch == "fused" and bool(a.history))), daily_values=arch == "grud")

    saver = None
    if a.save_models:
        from omop_etl.model_labels import run_origin

        prefix = a.save_prefix or out.resolve().name
        saver = RunSaver(a.save_models, prefix, X=Xd, train_rows=tr, rows=te, extra_columns=extra_cols, tol=a.save_tolerance,
                         inputs={"stay_tokens": tokens, "history_tokens": hist, "history_days": hist_days, "daily_values": values,
                                 "site": df["site_anon"].astype(str).to_numpy() if "site_anon" in df.columns else None},
                         stay_vocabulary=Path(a.tokens) / "intra_stay_vocabulary.json" if a.tokens else None,
                         history_vocabulary=Path(a.history) / "history_vocabulary.json" if a.history else None, champion_bundle=a.champion_bundle,
                         daily_values=value_note, record={"fit": f"stays admitted before {a.cutoff}",
                                 "origin": {**run_origin(a.run_label or prefix.split("-")[0], a.cutoff, Xd, yd, Path(__file__).resolve().parents[1]),
                                            "champion_manifest_sha256": champ_id.get("manifest_sha256")}})

    def judge(name, sc, p_new, rep, prov, seconds, *, inputs, family, tuned=False, tune_trials=0, perm=None, perm_champion=None, perm_cols=None,
              variants=None, score_per_1000=None, tree_shap=None):
        sc.to_parquet(out / f"{name}_heldout_scores.parquet")  # row-level: private
        sub = _subgroups(df, te, a.subgroup_col)
        sites = sc["site_anon"] if "site_anon" in sc else None
        gate = R.check_promotion(sc["y"], sc["p_champion"], p_new, sites=sites,
                                 subgroups=sub or None, criteria=crit, feature_frames=drift_frames)
        checks = gate["checks"]
        y_, pc_ = sc["y"].to_numpy(), sc["p_champion"].to_numpy()
        report = {"package_version": __version__, "arch": name, "seeds": a.seeds, "epochs": a.epochs, "provenance": prov, "heldout": rep,
                  "champion_bundle": champ_id, "gate_passed": gate["passed"], "gate": checks.to_dict(orient="records"), "criteria": gate["criteria"],
                  "subgroup_columns": sorted(sub), "seconds": round(seconds, 1),
                  # 0.50.0 run record (schema 2, spec testing/deep-model-report-spec.md section 3): aggregate only
                  **RR.record_fields(y_, p_new, pc_, gate, inputs=inputs, family=family, cutoff=a.cutoff, n_train=int(len(tr)), fit_seconds=seconds,
                                     tuned=tuned, tune_trials=tune_trials, device=dev, months=months, sites=sites, subgroups=sub or None,
                                     nb_thresholds=nb_t, n_boot=a.curve_boot, n_extra_features=len(extra_cols), score_seconds_per_1000=score_per_1000)}
        if perm or tree_shap:
            var = set(variants or [])
            dense = {g: v for g, v in (perm or {}).items() if g not in var}
            masked = {g: v for g, v in (perm or {}).items() if g in var}
            attr = {"package_version": __version__, "arch": name, "method": "grouped permutation (AUROC drop, paired bootstrap 95% interval)",
                    "n_boot": a.curve_boot, "groups": RR.grouped_permutation_importance(y_, p_new, dense, n_boot=a.curve_boot, n_columns=perm_cols)}
            if masked:
                attr["masking"] = RR.grouped_permutation_importance(y_, p_new, masked, n_boot=a.curve_boot)
            if perm_champion:
                pch = {g: v for g, v in perm_champion.items() if g not in var}
                attr["champion_groups"] = RR.grouped_permutation_importance(y_, pc_, pch, n_boot=a.curve_boot, n_columns=perm_cols)
            if tree_shap:
                attr["tree_shap"] = tree_shap
            cts = champion_tree_shap()
            if cts:
                attr["champion_tree_shap"] = cts
            (out / f"{name}_attribution.json").write_text(json.dumps(attr, indent=1, default=str), encoding="utf-8")
            report["attribution"] = f"{name}_attribution.json"
        (out / f"{name}_report.json").write_text(json.dumps(report, indent=1, default=str), encoding="utf-8")
        if saver is not None:
            saver.judged(name, {k: report[k] for k in ("package_version", "arch", "heldout", "gate_passed", "gate", "seeds")} | {"family": family, "inputs": inputs})
        print(f"\n== {name} vs champion (comparator) on the held-out stays ({report['seconds']} s) ==")
        print(pd.DataFrame(rep).T.to_string())
        print(checks.to_string(index=False))
        print(f"promotion gate: {'PASSED' if gate['passed'] else 'NOT PASSED'}")

    base_params = dict(hidden=a.hidden, blocks=a.blocks, width=a.width, dropout=a.dropout, epochs=a.epochs, batch_size=a.batch_size, lr=a.lr,
                       weight_decay=a.weight_decay, patience=a.patience, d_token=a.d_token, d_model=a.d_model, n_layers=a.n_layers,
                       n_heads=a.n_heads, npools=a.npools, k=a.k, distill=a.distill, distill_epochs=a.distill_epochs, teacher_c=a.teacher_c,
                       pretrain_epochs=a.pretrain_epochs, mask_rate=a.mask_rate)
    study_cfg = {}
    champion_cfg = None
    if a.loso or any(arch in STUDY_ARCHS for arch in a.archs):
        if not a.benchmark:
            p.error("the study_* archs need --benchmark (its manifest records the configuration the grid search selected)")
        selected = json.loads(Path(a.benchmark).read_text(encoding="utf-8")).get("selected", {})
        key = {"f1": "best_by_f1", "auc": "best_by_auc", "fixed": "fixed"}[a.study_select]
        champion_cfg = selected.get("XGBoost", {}).get("best_by_f1")  # what export_study_bundle fits as the champion
        if a.loso and champion_cfg is None:
            p.error("the benchmark manifest records no best_by_f1 configuration for XGBoost (the champion's)")
        for arch in a.archs:
            if arch in STUDY_ARCHS:
                model = STUDY_ARCHS[arch]
                if model not in selected or key not in selected[model]:
                    p.error(f"the benchmark manifest records no {key} configuration for {model}")
                study_cfg[arch] = (model, selected[model][key])
                print(f"{arch}: {model}, configuration {selected[model][key]!r} ({key})")
    if "fused" in a.archs and tokens is None and hist is None:
        p.error("--archs fused needs --tokens, --history or both")

    site_of = df["site_anon"].astype(str).to_numpy() if "site_anon" in df.columns else None
    if site_of is None and any(arch in CHRONOSITE_ARCHS for arch in a.archs):
        p.error("ChronoSite-Net needs the site_anon column")

    def chronosite_fp(arch, seed, capture=None):
        """ChronoSite-Net as a ``fit_predict``: sites and tokens are looked up by the row number in the last column. A site that was not in
        training is scored without the site residual."""
        from omop_etl.chronosite_net import fit_predict_chronosite

        def f(xtr, ytr, xte):
            i, j = xtr[:, -1].astype("int64"), xte[:, -1].astype("int64")
            known = set(site_of[j]) <= set(site_of[i])
            tok = dict(tokens_train=tokens[i], tokens_test=tokens[j]) if arch == "chronosite_tokens" else {}
            return fit_predict_chronosite(xtr[:, :-1], ytr, site_of[i], xte[:, :-1], sites_test=site_of[j] if known else None, epochs=a.epochs,
                                          random_state=seed, device=a.device, capture=capture, **tok).probabilities_30d
        return f

    def make_fp(arch, params, seeds, arrays_override=None, capture=None):
        def fit_predict(xtr, ytr, xte):
            ps, fitted, timing = [], [], []
            for s in seeds:
                if arch in STUDY_ARCHS:
                    from omop_etl.study_report import study_fit_predict

                    f = study_fit_predict(*study_cfg[arch], random_state=s)
                elif arch in ("lightgbm", "catboost", "xgboost"):
                    from omop_etl.gbm_models import make_gbm_fit_predict

                    f = make_gbm_fit_predict(arch, random_state=s, num_threads=a.num_threads, capture=capture)
                elif arch in CHRONOSITE_ARCHS:
                    f = chronosite_fp(arch, s, capture)
                else:
                    prm = dict(params)
                    if arch not in ("seq", "fused"):
                        prm["pretrain_epochs"] = 0
                    arrays = arrays_override if arrays_override is not None else {
                        "seq": dict(tokens=tokens), "sard": dict(tokens=hist, visit_days=hist_days),
                        "fused": dict(tokens=tokens, history=hist, history_days=hist_days), "grud": value_arrays}.get(arch, {})
                    f = make_mlp_fit_predict(arch=arch, device=a.device, random_state=s, num_threads=a.num_threads, capture=capture, **arrays, **prm)
                ps.append(f(xtr, ytr, xte))
                fitted.append(getattr(f, "fitted", None))
                timing.append(getattr(f, "timing", None))
            fit_predict.fitted, fit_predict.timing = fitted, timing  # 0.50.0: for TreeSHAP and the scoring time per 1,000 stays
            return np.mean(ps, axis=0)
        fit_predict.fitted = fit_predict.timing = None
        return fit_predict

    def masking_plan(arch):
        """0.50.0 (spec 8.2): masked copies of the held-out stays' tokens / prior visits, one per concept domain and one with all of them,
        appended to the per-stay arrays; each variant's row-number column points at its copy."""
        use_tok = tokens is not None and arch in ("seq", "fused")
        use_hist = hist is not None and arch in ("sard", "fused")
        if not a.attribution or not (use_tok or use_hist):
            return None, None
        blocks = []  # (name, tokens block, history block, history days block)
        if use_tok:
            voc = Path(a.tokens) / "intra_stay_vocabulary.json"
            doms = RR.token_domains(json.loads(voc.read_text(encoding="utf-8"))["tokens"]) if voc.is_file() else {}
            for d, ids in doms.items():
                blocks.append((f"intra-stay tokens: {d}", RR.mask_tokens(tokens[te], ids), None, None))
            blocks.append(("intra-stay tokens: all", RR.mask_tokens(tokens[te], None), None, None))
        if use_hist:
            voc = Path(a.history) / "history_vocabulary.json"
            doms = RR.token_domains(json.loads(voc.read_text(encoding="utf-8"))["tokens"]) if voc.is_file() else {}
            for d, ids in list(doms.items()) + [("all", None)]:
                hb = RR.mask_tokens(hist[te], ids)
                blocks.append((f"prior-visit history: {d}", None, hb, np.where((hb != 3).any(axis=2), hist_days[te], 0).astype(hist_days.dtype)))
        n0, k = len(df), len(te)
        ext = {}
        if use_tok:
            ext["tokens"] = np.concatenate([tokens] + [b[1] if b[1] is not None else tokens[te] for b in blocks])
        if use_hist:
            ext["hist"] = np.concatenate([hist] + [b[2] if b[2] is not None else hist[te] for b in blocks])
            ext["days"] = np.concatenate([hist_days] + [b[3] if b[3] is not None else hist_days[te] for b in blocks])
        arrays = {"seq": dict(tokens=ext.get("tokens")), "sard": dict(tokens=ext.get("hist"), visit_days=ext.get("days")),
                  "fused": dict(tokens=ext.get("tokens"), history=ext.get("hist"), history_days=ext.get("days"))}[arch]

        def point(j):
            def f(A, _te):
                B = np.array(A, copy=True)
                B[:, -1] = n0 + j * k + np.arange(k)
                return B
            return f

        return arrays, {b[0]: point(j) for j, b in enumerate(blocks)}

    shap_rows = None
    champion_shap = None

    def shap_sample():
        nonlocal shap_rows
        if shap_rows is None:
            rng_s = np.random.default_rng(2026)
            shap_rows = np.sort(rng_s.choice(te, size=min(a.shap_sample, len(te)), replace=False))
        return shap_rows

    def champion_tree_shap():
        nonlocal champion_shap
        if champion_shap is None and a.attribution:
            try:
                champion_shap = RR.bundle_tree_shap(a.champion_bundle, Xd.iloc[shap_sample()])
            except ImportError:
                champion_shap = []
        return champion_shap or []

    row_archs = ("seq", "sard", "fused", "grud") + CHRONOSITE_ARCHS
    fitted_params: dict = {}
    for arch in a.archs:
        params = dict(base_params)
        tuned_trials = 0
        if a.tune and arch not in ("lightgbm", "catboost", "xgboost") + CHRONOSITE_ARCHS + tuple(STUDY_ARCHS):
            from omop_etl.challenger import inner_cutoff

            pre_rows, tune_date = inner_cutoff(df, a.cutoff, val_share=a.tune_val_share)
            trials = [{}] + sample_space(arch, a.tune - 1, a.tune_seed)
            table = []
            for i, change in enumerate(trials):
                prm = {**base_params, **change}
                t1 = time.time()
                r = fit_temporal_challenger(df, extra_columns=extra_cols, fit_predict=make_fp(arch, prm, a.seeds[:1]), cutoff=tune_date, rows=pre_rows, name=arch,
                                            row_ids=(arch in row_archs))
                rep = r["report"][arch]
                table.append({"trial": i, **{k: v for k, v in change.items()}, "auroc": rep["auroc"], "slope": rep["slope"],
                              "seconds": round(time.time() - t1, 1)})
                print(f"tune {arch} trial {i}: {change or 'command-line setting'} -> AUROC {rep['auroc']:.3f}, slope {rep['slope']:.3f} "
                      f"({table[-1]['seconds']} s)", flush=True)
            best = max(range(len(table)), key=lambda j: table[j]["auroc"])
            params = {**base_params, **trials[best]}
            tuned_trials = len(trials)
            (out / f"{arch}_tune.json").write_text(json.dumps({"tuning_cutoff": tune_date, "val_share": a.tune_val_share, "trials": table,
                                                                "best_trial": best, "best": trials[best]}, indent=1, default=str), encoding="utf-8")
            print(f"tune {arch}: best trial {best} {trials[best] or '(command-line setting)'}; tuning slice admitted from {tune_date}, before the cutoff")
        fitted_params[arch] = params
        t1 = time.time()
        arrays_m, variants = masking_plan(arch)
        captured: list = []
        fp = make_fp(arch, params, a.seeds, arrays_override=arrays_m, capture=captured if saver is not None else None)
        res = fit_temporal_challenger(df, extra_columns=extra_cols, fit_predict=fp, cutoff=a.cutoff, champion_bundle=a.champion_bundle, benchmark_manifest=a.benchmark,
                                      name=arch, row_ids=(arch in row_archs), permute_groups=a.attribution, score_variants=variants)
        res["provenance"]["params"] = ({"model": study_cfg[arch][0], "configuration": study_cfg[arch][1], "selection": a.study_select}
                                       if arch in STUDY_ARCHS else {"epochs": a.epochs, "other": "fit_predict_chronosite defaults"} if arch in CHRONOSITE_ARCHS else
                                       {k: params[k] for k in sorted(params)} if arch not in ("lightgbm", "catboost", "xgboost") else None)
        tm = [t for t in (fp.timing or []) if t]
        res["score_per_1000"] = round(1000 * sum(t["score_seconds"] / max(1, t["n_scored"]) for t in tm), 4) if tm else None
        res["tree_shap"] = None
        if a.attribution and (arch in STUDY_ARCHS or arch in ("lightgbm", "catboost", "xgboost")) and any(fp.fitted or []):
            ts = RR.tree_shap_summary(fp.fitted, Xd.iloc[shap_sample()].to_numpy("float64"), list(Xd.columns), extra_columns=extra_cols)
            res["tree_shap"] = [{"part": arch, "weight": 1.0, **ts}] if ts else None
        scored[arch] = res
        ins = arch_inputs(arch)
        if saver is not None:
            kind = "study" if arch in STUDY_ARCHS else "chronosite" if arch in CHRONOSITE_ARCHS else "xgboost" if arch == "xgboost" else "gbm" if arch in RR.TREE_ARCHS else "network"
            saver.add(arch, kind, fp.fitted if kind == "study" else captured, res["rates"])
            captured.clear()
            from_file = saver.save(arch, {arch: 1.0}, res["scores"]["p_challenger"].to_numpy(), seeds=a.seeds,
                                   params=res["provenance"]["params"])
            res["scores"]["p_challenger"], res["report"][arch] = from_file, heldout_report(res["scores"]["y"], from_file)
        judge(arch, res["scores"], res["scores"]["p_challenger"].to_numpy(), res["report"], res["provenance"], time.time() - t1, inputs=ins,
              family=RR.model_family(arch, ins), tuned=tuned_trials > 0, tune_trials=tuned_trials, perm=res.get("permuted"),
              perm_champion=res.get("champion_permuted"), perm_cols=res.get("permuted_columns"), variants=res.get("variants"),
              score_per_1000=res["score_per_1000"], tree_shap=res["tree_shap"])

    if a.mean_of:
        members = list(dict.fromkeys(a.mean_of))
        first = scored[members[0]]
        p_mean = blend_probabilities(*[scored[m]["scores"]["p_challenger"].to_numpy() for m in members])
        if saver is not None:
            p_mean = saver.save("mean_of", {m: 1.0 for m in members}, p_mean, seeds=a.seeds)
        sc = first["scores"].assign(p_challenger=p_mean)
        rep = {"mean_of": heldout_report(sc["y"], p_mean), "champion": first["report"]["champion"]}
        prov = {**first["provenance"], "name": "mean_of", "members": members, "params": None, "blend": "equal-weight mean of the members, without the champion"}
        # permuted copies are shared by the archs; token masking differs between them, so it is left to the members' own records
        perm = {g: blend_probabilities(*[scored[m]["permuted"][g] for m in members]) for g in first.get("permuted") or {}
                if all(g in (scored[m].get("permuted") or {}) for m in members)}
        sp = [scored[m].get("score_per_1000") for m in members]
        scored["mean_of"] = {"scores": sc, "report": rep, "provenance": prov}
        judge("mean_of", sc, p_mean, rep, prov, 0.0, inputs=list(dict.fromkeys(i for m in members for i in arch_inputs(m))), family="blend",
              perm=perm or None, perm_champion={g: first["champion_permuted"][g] for g in perm} or None, perm_cols=first.get("permuted_columns"),
              score_per_1000=round(sum(sp), 4) if all(x is not None for x in sp) else None)

    if a.loso:
        from omop_etl.study_report import study_fit_predict

        seeds = a.loso_seeds or a.seeds
        base = next(iter(scored.values()))["scores"]
        kw = dict(cutoff=a.cutoff, benchmark_manifest=a.benchmark)
        # the champion: its own features, configuration and random state (one fit), refitted without the site
        probs = {"champion_config": fit_site_left_out(df.drop(columns=extra_cols), study_fit_predict("XGBoost", champion_cfg), **kw)}
        for arch in a.archs:
            t1 = time.time()
            probs[arch] = fit_site_left_out(df, make_fp(arch, fitted_params[arch], seeds), extra_columns=extra_cols, row_ids=(arch in row_archs), **kw)
            print(f"leave-one-site-out {arch}: {round(time.time() - t1, 1)} s", flush=True)
        if a.mean_of:
            probs["mean_of"] = blend_probabilities(*[probs[m] for m in dict.fromkeys(a.mean_of)])
        probs["champion_saw_site"] = base["p_champion"].to_numpy()
        base.drop(columns=["p_challenger", "p_champion"]).assign(**{f"p_{m}": v for m, v in probs.items()}).to_parquet(out / "loso_scores.parquet")  # private
        loso = {"package_version": __version__, "cutoff": a.cutoff, "seeds": seeds, "n_extra_features": len(extra_cols), "mean_of": a.mean_of,
                "tuned_on_all_sites": bool(a.tune),
                "note": "each site's held-out stays scored by models fitted on the other sites' pre-cutoff stays; champion_config is the champion's "
                        "configuration refitted that way; champion_saw_site is the champion itself, fitted with the site, for reference",
                **site_left_out_report(base["y"], base["site_anon"], probs, comparator="champion_config", n_boot=a.n_boot)}
        (out / "loso.json").write_text(json.dumps(loso, indent=1), encoding="utf-8")
        print("\n== leave-one-site-out on the held-out stays, against champion_config ==")
        print(pd.DataFrame(loso["models"]).to_string(index=False))

    if a.external:
        from omop_etl.model_saver import bundle_matrix
        from omop_etl.challenger import join_external_scores

        base = next(iter(scored.values()))["scores"] if scored else None
        champ_rep = next(iter(scored.values()))["report"]["champion"] if scored else None
        prov0 = next(iter(scored.values()))["provenance"] if scored else None
        if base is None:
            r0 = fit_temporal_challenger(df, extra_columns=extra_cols, fit_predict=None, cutoff=a.cutoff, champion_bundle=a.champion_bundle, benchmark_manifest=a.benchmark)
            base, champ_rep, prov0 = r0["scores"], r0["report"]["champion"], r0["provenance"]
        for spec in a.external:
            if "=" not in spec:
                p.error("--external takes NAME=PATH")
            name, path = spec.split("=", 1)
            if Path(path).is_dir():
                from omop_etl.model_bundle import load_model_bundle

                ext = load_model_bundle(path)
                if ext.needs or not set(ext.feature_names) <= set(Xd.columns):
                    raise SystemExit(f"--external {name}: the bundle reads inputs that are not features of this run.")
                p_ext = ext.predict_proba(bundle_matrix(ext, Xd.iloc[te]))
                if saver is not None:
                    saver.keep_bundle(name, path, p_ext)
            else:
                p_ext = join_external_scores(base, pd.read_parquet(path))
                if saver is not None:
                    raise SystemExit(f"--external {name}: only scores were given, so there is no model to save. Give the bundle's folder.")
            sc = base.drop(columns=["p_challenger"], errors="ignore").assign(p_challenger=p_ext)
            rep = {name: heldout_report(sc["y"], p_ext), "champion": champ_rep}
            prov = {**prov0, "name": name, "source": "external probabilities (fitted outside this script)"}
            scored[name] = {"scores": sc, "report": rep, "provenance": prov}
            judge(name, sc, p_ext, rep, prov, 0.0, inputs=["not recorded (external probabilities)"], family="other")
    if a.blend:
        base = next(iter(scored.values()))["scores"]
        single = [m for m in scored if m != "mean_of"]
        groups = {f"blend_{arch}": [arch] for arch in single}
        if len(single) > 1:
            groups["blend_all"] = single
        for name, members in groups.items():
            parts = [scored[m]["scores"]["p_challenger"].to_numpy() for m in members]
            p_blend = blend_probabilities(base["p_champion"].to_numpy(), np.mean(parts, axis=0))
            if saver is not None:
                p_blend = saver.save(name, {"champion": 0.5, **{m: 0.5 / len(members) for m in members}}, p_blend, seeds=a.seeds)
            ins = list(dict.fromkeys(i for m in members for i in (arch_inputs(m) if m in a.archs else ["not recorded (external probabilities)"])))
            # grouped permutation of a blend: the same permuted copies through the champion and every member (when all have them)
            perm = None
            pch = scored[members[0]].get("champion_permuted")
            if pch and all(scored[m].get("permuted") for m in members):
                perm = {g: blend_probabilities(pch[g], np.mean([scored[m]["permuted"][g] for m in members], axis=0)) for g in pch
                        if all(g in scored[m]["permuted"] for m in members)}
            sc = base.drop(columns=["p_challenger"]).assign(p_challenger=p_blend)
            prov = {**next(iter(scored.values()))["provenance"], "name": name, "blend": "equal-weight mean of the champion and the network mean"}
            rep = {name: heldout_report(sc["y"], p_blend), "champion": next(iter(scored.values()))["report"]["champion"]}
            # tree parts of the blend: the champion's XGBoost (half the weight) and any tree member (the other half, shared)
            parts = [{**c, "part": f"comparator: {c['part']}", "weight": round(0.5 * c["weight"], 4)} for c in champion_tree_shap()]
            for m in members:
                for c in scored[m].get("tree_shap") or []:
                    parts.append({**c, "part": m, "weight": round(0.5 / len(members), 4)})
            var = set().union(*[set(scored[m].get("variants") or []) for m in members])
            sp = [scored[m].get("score_per_1000") for m in members]
            judge(name, sc, p_blend, rep, prov, 0.0, inputs=ins, family="blend", perm=perm, perm_cols=scored[members[0]].get("permuted_columns"),
                  variants=sorted(var), tree_shap=parts or None,
                  score_per_1000=(round(sum(sp) + (scored[members[0]]["provenance"].get("champion_score_seconds_per_1000") or 0.0), 4)
                                  if sp and all(x is not None for x in sp) else None))
    if a.pairwise and len(scored) > 1:
        from omop_etl.model_ablation import compare_model_runs

        base = next(iter(scored.values()))["scores"]
        ids = np.arange(len(base))
        pairs = []
        names = list(scored)
        for i, m1 in enumerate(names):
            for m2 in names[i + 1:]:
                c = compare_model_runs(pd.DataFrame({"person_id": ids, "pred": scored[m1]["scores"]["p_challenger"].to_numpy(), "outcome": base["y"].to_numpy()}),
                                       pd.DataFrame({"person_id": ids, "pred": scored[m2]["scores"]["p_challenger"].to_numpy()}),
                                       names=(m1, m2), n_boot=a.n_boot, seed=0)
                d = c["difference"].set_index("metric").loc["auroc"]
                pairs.append({"a": m1, "b": m2, "metric": "auroc", "delta": round(float(d["delta"]), 5), "delta_lo": round(float(d["delta_lo"]), 5),
                              "delta_hi": round(float(d["delta_hi"]), 5)})
        (out / "pairwise.json").write_text(json.dumps({"package_version": __version__, "cutoff": a.cutoff, "note": "b - a on the same held-out stays",
                                                       "pairs": pairs}, indent=1), encoding="utf-8")
    print(f"\nrow-level scores (private): {out}; total {round(time.time() - t0, 1)} s")
    if saver is not None:
        print(f"saved models (private): {len(saver.saved) - len(set(saver.saved) & set(saver.failed))} in {saver.folder}")
        if saver.failed:
            print("NOT SAVED: " + "; ".join(f"{saver.model_id(n)} ({why})" for n, why in saver.failed.items()), file=sys.stderr)
            return 1
    return 0  # the gate result is a finding, not a failure of the run


if __name__ == "__main__":
    raise SystemExit(main())
