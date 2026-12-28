"""Temporal-gate evaluation of a challenger against the champion (deep-model plan, work item 4).

The champion's comparator bundle (:func:`omop_etl.champion.export_study_bundle` with ``holdout_cutoff``) was fitted on stays admitted before a
date. A challenger is fitted on the same stays the same way (50/50 training sample, probabilities mapped back to the training rate), both
score the stays admitted on or after the date, and :func:`omop_etl.registry.check_promotion` judges them on those rows:

* :func:`load_study_frame`      - the study's pooled analysed frame rebuilt from the private per-site feature files of a run, so a
  challenger sees exactly the rows and columns of the run it is compared with (guarded against the frozen benchmark's hash).
* :func:`fit_temporal_challenger` - fit on the pre-cutoff stays, score the held-out stays, score the champion bundle on the same rows.
* :func:`inner_cutoff`          - a date inside the pre-cutoff stays, so hyperparameters are tuned on a later pre-cutoff slice (0.45.0).
* :func:`export_split_frame`    - the modelling matrix with a split column, for trainers outside the package such as OHDSI
  DeepPatientLevelPrediction (``scripts/run_deepplp_challenger.R``); :func:`join_external_scores` brings their held-out
  probabilities back for the gate (0.45.0).
* :func:`fit_site_left_out`     - leave-one-site-out on the same held-out stays: each site's held-out stays are scored by a model fitted on the
  other sites' pre-cutoff stays; :func:`site_left_out_report` compares such models, without site labels.
* :func:`heldout_report`        - AUROC, AUPRC, Brier, calibration slope / intercept, observed / expected and the top-fraction
  sensitivity and PPV, from a vector of probabilities.

Everything returned or written as a report is aggregate. The row-level scores frame stays in the private folder.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import numpy as np
import pandas as pd

__all__ = ["load_study_frame", "drop_extra_columns", "temporal_split_rows", "prevalence_shift", "heldout_report", "blend_probabilities", "fit_temporal_challenger",
           "inner_cutoff", "export_split_frame", "join_external_scores", "fit_site_left_out",
           "site_left_out_report", "ChallengerError"]


class ChallengerError(RuntimeError):
    """The rebuilt frame is not the benchmark's (rows, order, features) or the cutoff leaves no training or held-out stays."""


def load_study_frame(private_dir: str | Path, decisions: Mapping[str, Any] | str | Path, *,
                     extra_features: str | Path | Sequence[str | Path] | None = None) -> pd.DataFrame:
    """The pooled analysed frame of a run: every ``features_<site>.parquet`` of ``private_dir`` (not ``features_all_*``), pooled in the
    canonical order and with the run's lab and duplicate-predictor decisions applied, as :func:`omop_etl.study_run.run_study` does before
    it fits the models. ``decisions`` is the ``"decisions"`` object of the run's ``Study_run.json`` (or the path of that file).
    ``extra_features`` (0.47.0): the folder or parquet of :func:`omop_etl.encounter_fields.save_encounter_fields` or
    :func:`omop_etl.procedure_groups.save_procedure_groups` (or a list of them, 0.49.0), each joined by site and visit; the added names
    are in ``frame.attrs["extra_columns"]``."""
    from omop_etl.study_run import _canonical_order, apply_lab_decisions, drop_duplicate_predictors

    if isinstance(decisions, (str, Path)):
        decisions = json.loads(Path(decisions).read_text(encoding="utf-8"))["decisions"]
    files = sorted(p for p in Path(private_dir).glob("features_*.parquet") if not p.name.startswith("features_all_"))
    if not files:
        raise ChallengerError(f"no features_<site>.parquet in {private_dir}.")
    pooled = _canonical_order([pd.read_parquet(p) for p in files])
    out = apply_lab_decisions(drop_duplicate_predictors(pooled), dict(decisions))
    if extra_features is not None:  # 0.47.0: extra-feature tables (deep-model / champion track; the paper's frame never has them)
        from omop_etl.encounter_fields import join_encounter_fields

        paths = [extra_features] if isinstance(extra_features, (str, Path)) else list(extra_features)
        cols: list[str] = []
        for path in paths:
            out, added = join_encounter_fields(out, load_extra_table(path))
            cols += added
        out.attrs["extra_columns"] = cols
    return out


def drop_extra_columns(df: pd.DataFrame, pattern: str) -> tuple[pd.DataFrame, list[str]]:
    """``(df without the extra-feature columns whose name matches the regular expression ``pattern``, their names)``, for example
    ``"^(mdc|drg)_"`` (DRG and MDC are assigned at billing, after discharge). Only columns that :func:`load_study_frame` added from
    ``extra_features`` can go, never a study feature; a pattern that matches none raises :class:`ChallengerError`."""
    extra = list(df.attrs.get("extra_columns", []))
    drop = [c for c in extra if re.search(pattern, str(c))]
    if not drop:
        raise ChallengerError(f"{pattern!r} matches no extra-feature column.")
    out = df.drop(columns=drop)
    out.attrs["extra_columns"] = [c for c in extra if c not in set(drop)]
    return out, drop


def load_extra_table(path: str | Path) -> pd.DataFrame:
    """An extra-feature table: a parquet file, or a folder holding ``encounter_fields.parquet`` or ``procedure_groups.parquet``."""
    p = Path(path)
    if p.is_dir():
        found = [p / n for n in ("encounter_fields.parquet", "procedure_groups.parquet") if (p / n).is_file()]
        if len(found) != 1:
            raise ChallengerError(f"{p.name}: expected exactly one of encounter_fields.parquet / procedure_groups.parquet.")
        p = found[0]
    return pd.read_parquet(p)


def _feature_sha(X: pd.DataFrame) -> str:
    feats = [{"name": str(c), "dtype": str(X[c].dtype)} for c in X.columns]
    return hashlib.sha256(json.dumps(feats, sort_keys=True).encode("utf-8")).hexdigest()


def temporal_split_rows(df: pd.DataFrame, cutoff: str, *, date_col: str = "admit_date") -> tuple[np.ndarray, np.ndarray]:
    """Row positions admitted before ``cutoff`` and on or after it. Missing dates are refused (a stay must sit on one side)."""
    if date_col not in df.columns:
        raise ChallengerError(f"the frame has no {date_col!r} column.")
    dates = pd.to_datetime(df[date_col]).reset_index(drop=True)
    if dates.isna().any():
        raise ChallengerError(f"{date_col!r} has missing dates.")
    before = (dates < pd.Timestamp(cutoff)).to_numpy()
    tr, te = np.flatnonzero(before), np.flatnonzero(~before)
    if len(tr) == 0 or len(te) == 0:
        raise ChallengerError(f"cutoff {cutoff} leaves no training or no held-out stays.")
    return tr, te


def prevalence_shift(p: Any, rate_train: float, rate_balanced: float) -> np.ndarray:
    """Maps probabilities from a model trained on a sample with event rate ``rate_balanced`` back to ``rate_train`` (a logit shift: the
    champion bundle's calibration step, so both read as risks)."""
    q = np.clip(np.asarray(p, dtype="float64"), 1e-12, 1 - 1e-12)
    lg = lambda r: float(np.log(r / (1.0 - r)))  # noqa: E731
    return 1.0 / (1.0 + np.exp(-(np.log(q / (1 - q)) + lg(rate_train) - lg(rate_balanced))))


def heldout_report(y: Any, p: Any, *, top_fraction: float = 0.10) -> dict[str, Any]:
    """Aggregate metrics of probabilities ``p`` against outcomes ``y``: ``auroc``, ``auprc``, ``brier``, calibration ``slope`` /
    ``intercept`` and ``oe_ratio`` (:func:`omop_etl.monitoring.calibration_summary`), and ``sensitivity`` / ``ppv`` when the riskiest
    ``top_fraction`` are flagged (:func:`omop_etl.transport.evaluate_at_capacity`). Rounded to 3 decimals."""
    from sklearn.metrics import average_precision_score, roc_auc_score

    from omop_etl.monitoring import calibration_summary
    from omop_etl.transport import evaluate_at_capacity

    yv, pv = np.asarray(y).astype(int), np.asarray(p, dtype="float64")
    cal = calibration_summary(yv, pv)
    cap = evaluate_at_capacity(yv, pv, top_fraction)
    out = {"n": int(len(yv)), "event_rate": float(yv.mean()), "auroc": float(roc_auc_score(yv, pv)), "auprc": float(average_precision_score(yv, pv)),
           "brier": cal["brier"], "slope": cal["slope"], "intercept": cal["intercept"], "oe_ratio": cal["oe_ratio"],
           f"sensitivity_top{int(round(100 * top_fraction))}": cap["sensitivity"], f"ppv_top{int(round(100 * top_fraction))}": cap["ppv"]}
    return {k: (round(v, 3) if isinstance(v, float) else v) for k, v in out.items()}


def blend_probabilities(*probs: Any, weights: Sequence[float] | None = None) -> np.ndarray:
    """Weighted mean of probability vectors (equal weights by default). Fix the weights before looking at the held-out stays: tuning them
    there makes the blend's held-out score optimistic."""
    arr = np.vstack([np.asarray(p, dtype="float64") for p in probs])
    w = np.ones(len(arr)) if weights is None else np.asarray(weights, dtype="float64")
    if len(w) != len(arr) or (w < 0).any() or w.sum() <= 0:
        raise ValueError("weights must be non-negative, one per probability vector, with a positive sum.")
    return (arr * (w / w.sum())[:, None]).sum(axis=0)


def fit_temporal_challenger(df: pd.DataFrame, fit_predict: Callable[[np.ndarray, np.ndarray, np.ndarray], np.ndarray] | None, *, cutoff: str,
                            champion_bundle: str | Path | None = None, benchmark_manifest: Mapping[str, Any] | str | Path | None = None,
                            label_col: str = "readmitted_30d", date_col: str = "admit_date", random_state: int = 42, calibration: str | None = "prevalence",
                            top_fraction: float = 0.10, name: str = "challenger", row_ids: bool = False,
                            rows: Sequence[int] | np.ndarray | None = None, extra_columns: Sequence[str] = (),
                            permute_groups: bool | Mapping[str, Sequence[str]] = False, permute_seed: int = 0,
                            score_variants: Mapping[str, Callable[[np.ndarray, np.ndarray], np.ndarray]] | None = None) -> dict[str, Any]:
    """Fit ``fit_predict`` on the stays admitted before ``cutoff`` and score the rest.

    Preparation matches :func:`omop_etl.champion.export_study_bundle`: :func:`omop_etl.study_report.prepare_model_matrix`, the 50/50
    training sample of :func:`omop_etl.study_report.balanced_training_indices`, and (``calibration="prevalence"``) the logit shift back to
    the training rows' event rate. ``fit_predict`` does its own imputation and scaling (every :mod:`omop_etl.deep_models` network does).
    With ``champion_bundle`` (the pre-cutoff bundle) the same held-out rows are scored by it, imputing with the values stored in the bundle.
    ``row_ids=True`` appends each stay's row number in ``df`` as a last column of the matrices handed to ``fit_predict`` (for networks that
    look up per-stay arrays, :func:`omop_etl.deep_models.make_mlp_fit_predict` with ``arch="seq"``).
    With ``benchmark_manifest`` the modelling matrix must have the benchmark's feature hash, else :class:`ChallengerError`.
    ``rows`` (0.45.0) restricts the fit and the scoring to those row positions of ``df`` (split at ``cutoff`` among them): with the
    pre-cutoff rows and an earlier date it tunes on a validation slice that never touches the held-out stays. Row numbers handed to
    ``fit_predict`` stay positions in the whole ``df``. ``fit_predict=None`` (0.45.0) fits nothing and scores only the champion, for
    judging probabilities produced elsewhere (for example by OHDSI DeepPatientLevelPrediction).
    ``extra_columns`` (0.47.0): columns of ``df`` added to the study's features (for example by
    :func:`omop_etl.encounter_fields.join_encounter_fields`). The benchmark hash is checked on the matrix without them, the champion is
    scored with its own features only, and the provenance records the extra names and the full matrix's hash.

    ``permute_groups`` (0.50.0, spec section 8.2): ``True`` (the groups of :func:`omop_etl.run_record.feature_groups`) or
    ``{group: [column names]}``. The held-out matrix is scored once more per group with that group's columns permuted jointly (one fit,
    the extra rows only scored); the champion is scored on the same permuted copies of its own columns. The result then also has
    ``"permuted": {group: p_challenger}``, ``"champion_permuted": {group: p_champion}`` (row-level, private: never written) and
    ``"permuted_columns": {group: number of columns}``. ``score_variants`` (0.50.0): ``{name: f(held-out matrix, held-out row numbers) ->
    changed matrix}``, scored from the same fit too (for example the row-number column pointing at masked copies of the stays' tokens);
    their scores are added to ``"permuted"`` under ``name`` and the champion's (unchanged) to ``"champion_permuted"``.

    Returns ``{"scores": row-level DataFrame (ids, site, y, p_challenger[, p_champion]) -- private, "report": {name: heldout_report},
    "provenance": {...aggregate...}, "rates": (event rate of the training stays, and of the balanced sample)}``."""
    from omop_etl.study_report import balanced_training_indices, prepare_model_matrix

    if calibration not in ("prevalence", None):
        raise ValueError("calibration must be 'prevalence' or None.")
    X, y = prepare_model_matrix(df, label_col=label_col)
    extra = [c for c in X.columns if c in set(extra_columns)]  # an extra column that is empty everywhere is dropped by prepare_model_matrix
    sha_all = _feature_sha(X)
    sha = _feature_sha(X.drop(columns=extra)) if extra else sha_all
    if benchmark_manifest is not None:
        bm = json.loads(Path(benchmark_manifest).read_text(encoding="utf-8")) if isinstance(benchmark_manifest, (str, Path)) else dict(benchmark_manifest)
        if bm.get("feature_spec_sha256") != sha:
            raise ChallengerError(f"the modelling matrix (feature hash {sha[:12]}) is not the benchmark's ({str(bm.get('feature_spec_sha256'))[:12]}).")
        if bm.get("n") is not None and int(bm["n"]) != len(y):
            raise ChallengerError("the frame does not have the benchmark's number of stays.")
    if rows is not None:
        rows = np.asarray(rows, dtype="int64")
        tr_l, te_l = temporal_split_rows(df.iloc[rows], cutoff, date_col=date_col)
        tr, te = rows[tr_l], rows[te_l]
    else:
        tr, te = temporal_split_rows(df, cutoff, date_col=date_col)
    ytr, yte = y.iloc[tr].to_numpy().astype(int), y.iloc[te].to_numpy().astype(int)
    keep = balanced_training_indices(ytr, random_state=random_state)
    Atr, Ate = X.iloc[tr].to_numpy("float64"), X.iloc[te].to_numpy("float64")
    if row_ids:
        Atr, Ate = np.hstack([Atr, tr[:, None].astype("float64")]), np.hstack([Ate, te[:, None].astype("float64")])
    rate, rate_bal = float(ytr.mean()), float(ytr[keep].mean())
    ids = [c for c in ("person_id", "visit_occurrence_id", "site_anon") if c in df.columns]
    scores = df.iloc[te][ids].reset_index(drop=True).assign(y=yte)
    report: dict[str, Any] = {}
    groups: dict[str, list[int]] = {}
    if permute_groups:
        from omop_etl.run_record import feature_groups, permute_matrix

        cols = list(X.columns)
        groups = (feature_groups(cols, extra) if permute_groups is True else
                  {str(g): [cols.index(c) for c in names if c in cols] for g, names in dict(permute_groups).items()})
        groups = {g: v for g, v in groups.items() if v}
    perm_mats = {g: permute_matrix(Ate, v, permute_seed + k) for k, (g, v) in enumerate(groups.items())} if groups else {}
    for name_v, fn in (score_variants or {}).items():
        perm_mats[str(name_v)] = np.asarray(fn(Ate, te), dtype="float64")
    permuted: dict[str, np.ndarray] = {}
    if fit_predict is not None:
        stacked = np.vstack([Ate, *perm_mats.values()]) if perm_mats else Ate
        raw_all = np.asarray(fit_predict(Atr[keep], ytr[keep], stacked), dtype="float64")
        raw = raw_all[: len(Ate)]
        shift = (lambda r: prevalence_shift(r, rate, rate_bal)) if calibration == "prevalence" else (lambda r: r)
        p_new = shift(raw)
        for k, g in enumerate(perm_mats):
            permuted[g] = shift(raw_all[(k + 1) * len(Ate):(k + 2) * len(Ate)])
        scores["p_challenger"] = p_new
        report[name] = heldout_report(yte, p_new, top_fraction=top_fraction)
    prov: dict[str, Any] = {"name": name, "cutoff": cutoff, "feature_spec_sha256": sha, "n_features": int(X.shape[1]), "train_rate": round(rate, 6),
                            "extra_features": extra, "full_feature_spec_sha256": sha_all,
                            "random_state": random_state, "calibration": calibration, "heldout_share": round(len(te) / (len(rows) if rows is not None else len(y)), 4)}
    if champion_bundle is not None:
        from omop_etl.model_bundle import load_model_bundle

        bundle = load_model_bundle(champion_bundle)
        names = [f["name"] for f in bundle.feature_spec["features"]]
        if names != [c for c in X.columns if c not in set(extra)]:
            raise ChallengerError("the champion bundle's features are not the modelling matrix's (names or order).")
        fill = {f["name"]: f["impute"] for f in bundle.feature_spec["features"]}
        filled = X.iloc[te].fillna(fill)
        import time as _time

        fx = filled[bundle.feature_names].to_numpy("float64")
        bundle.predict_proba(fx[:10])  # warm-up, not timed
        t_sc = _time.time()
        scores["p_champion"] = bundle.predict_proba(filled[bundle.feature_names].to_numpy("float64"))
        prov["champion_score_seconds_per_1000"] = round(1000 * (_time.time() - t_sc) / max(1, len(te)), 4)  # 0.50.0
        report["champion"] = heldout_report(yte, scores["p_champion"].to_numpy(), top_fraction=top_fraction)
        champ_perm = {}
        for g, M in perm_mats.items():
            mine = [c for c in bundle.feature_names if X.columns.get_loc(c) in set(groups.get(g, ()))]
            if not mine:  # a group of extra inputs only: the champion does not see it
                champ_perm[g] = scores["p_champion"].to_numpy()
                continue
            pf = pd.DataFrame(M[:, : X.shape[1]], columns=X.columns).fillna(fill)
            champ_perm[g] = bundle.predict_proba(pf[bundle.feature_names].to_numpy("float64"))
    out = {"scores": scores, "report": report, "provenance": prov, "rates": (rate, rate_bal)}
    if perm_mats:
        out.update({"permuted": permuted, "permuted_columns": {g: len(v) for g, v in groups.items()},
                    "variants": [g for g in perm_mats if g not in groups]})
        if champion_bundle is not None:
            out["champion_permuted"] = champ_perm
    return out


def fit_site_left_out(df: pd.DataFrame, fit_predict: Callable[[np.ndarray, np.ndarray, np.ndarray], np.ndarray], *, cutoff: str,
                      site_col: str = "site_anon", date_col: str = "admit_date", **kwargs: Any) -> np.ndarray:
    """Held-out probabilities of models that never saw the stay's site: for each site, ``fit_predict`` is fitted by
    :func:`fit_temporal_challenger` on the *other* sites' stays admitted before ``cutoff`` and scores that site's stays admitted on or
    after it. The probabilities come back in the row order of that function's ``scores`` frame (every held-out stay once), so the temporal
    and the leave-one-site-out result are read on the same stays. ``kwargs`` go to :func:`fit_temporal_challenger`."""
    if site_col not in df.columns or df[site_col].isna().any():
        raise ChallengerError(f"leave-one-site-out needs a {site_col!r} column without missing values.")
    tr, te = temporal_split_rows(df, cutoff, date_col=date_col)
    site = df[site_col].astype(str).to_numpy()
    if len(np.unique(site)) < 3:
        raise ChallengerError("leave-one-site-out needs at least three sites.")
    out = np.full(len(te), np.nan)
    for s in np.unique(site[te]):
        mine = site[te] == s
        rows = np.concatenate([tr[site[tr] != s], te[mine]])  # temporal_split_rows keeps this order on each side of the cutoff
        res = fit_temporal_challenger(df, fit_predict, cutoff=cutoff, date_col=date_col, rows=rows, **kwargs)
        out[mine] = res["scores"]["p_challenger"].to_numpy()
    return out


def _weighted_auroc(y: np.ndarray, tie: np.ndarray, w: np.ndarray) -> float:
    """AUROC with row weights; ``tie`` is each row's position among the sorted distinct scores."""
    k = int(tie.max()) + 1
    w1, w0 = np.bincount(tie, w * y, k), np.bincount(tie, w * (1 - y), k)
    return float((w1 * (np.cumsum(w0) - 0.5 * w0)).sum() / (w1.sum() * w0.sum()))


def site_left_out_report(y: Any, sites: Any, probs: Mapping[str, Any], *, comparator: str, min_events: int = 30, n_boot: int = 1000,
                         seed: int = 0) -> dict[str, Any]:
    """Compares models over the sites, each site counting the same. ``probs`` maps a model name to its probabilities for the same stays
    (:func:`fit_site_left_out`); ``comparator`` names the one the others are compared with.

    Each entry of ``"models"`` has the mean and worst site AUROC, the range of observed / expected over the sites, and against the
    comparator the mean AUROC difference with a paired 95% interval (stays resampled within each site) and the number of sites where the
    model is better. The interval covers the stays, not the choice of sites: with five sites it does not speak for a new one. Sites with
    fewer than ``min_events`` readmitted or non-readmitted stays are left out and counted. No site label and no per-site row is returned."""
    if comparator not in probs:
        raise ValueError(f"no probabilities for the comparator {comparator!r}.")
    yv, lab = np.asarray(y).astype(int), np.asarray(sites).astype(str)
    pv = {str(m): np.asarray(p, dtype="float64") for m, p in probs.items()}
    for m, p in pv.items():
        if p.shape != yv.shape or not np.isfinite(p).all():
            raise ValueError(f"{m}: one finite probability per stay is needed.")
    masks = [lab == s for s in np.unique(lab)]
    judged = [k for k in masks if min(int(yv[k].sum()), int((1 - yv[k]).sum())) >= min_events]
    if not judged:
        raise ValueError(f"no site has {min_events} events and non-events.")
    ties = {m: [np.unique(p[k], return_inverse=True)[1] for k in judged] for m, p in pv.items()}
    auc = {m: np.array([_weighted_auroc(yv[k], ties[m][j], np.ones(int(k.sum()))) for j, k in enumerate(judged)]) for m in pv}
    rng = np.random.default_rng(seed)
    draws: dict[str, list[float]] = {m: [] for m in pv if m != comparator}
    for _ in range(n_boot):
        diff = dict.fromkeys(draws, 0.0)
        for j, k in enumerate(judged):
            n = int(k.sum())
            w = np.bincount(rng.integers(0, n, n), minlength=n).astype("float64")
            base = _weighted_auroc(yv[k], ties[comparator][j], w)
            for m in diff:
                diff[m] += (_weighted_auroc(yv[k], ties[m][j], w) - base) / len(judged)
        for m, v in diff.items():
            draws[m].append(v)
    models = []
    for m, p in pv.items():
        oe = [float(yv[k].mean() / p[k].mean()) for k in judged]
        row: dict[str, Any] = {"model": m, "mean_auroc": round(float(auc[m].mean()), 4), "worst_auroc": round(float(auc[m].min()), 4),
                               "auroc_range": [round(float(auc[m].min()), 4), round(float(auc[m].max()), 4)],
                               "oe_range": [round(min(oe), 3), round(max(oe), 3)], "sites_judged": f"{len(judged)} of {len(masks)}"}
        if m != comparator:
            d = auc[m] - auc[comparator]
            row.update({"delta": round(float(d.mean()), 4), "sites_better": int((d > 0).sum())})
            if n_boot:
                lo, hi = np.nanpercentile(draws[m], [2.5, 97.5])
                row.update({"delta_lo": round(float(lo), 4), "delta_hi": round(float(hi), 4)})
        models.append(row)
    return {"comparator": comparator, "min_events": min_events, "n_boot": n_boot, "models": models}


def inner_cutoff(df: pd.DataFrame, cutoff: str, *, val_share: float = 0.15, date_col: str = "admit_date") -> tuple[np.ndarray, str]:
    """``(pre_cutoff_rows, date)``: the row positions admitted before ``cutoff`` and the admission date that leaves the latest
    ``val_share`` of them as a tuning slice. Tune on ``fit_temporal_challenger(df, fp, cutoff=date, rows=pre_cutoff_rows)``: the held-out
    stays are never seen while choosing hyperparameters."""
    if not 0.0 < val_share < 0.5:
        raise ValueError("val_share must be in (0, 0.5).")
    tr, _ = temporal_split_rows(df, cutoff, date_col=date_col)
    dates = pd.to_datetime(df[date_col]).reset_index(drop=True).iloc[tr]
    date = pd.Timestamp(dates.quantile(1.0 - val_share)).normalize()
    return tr, date.strftime("%Y-%m-%d")


def export_split_frame(df: pd.DataFrame, cutoff: str, *, n_folds: int = 3, label_col: str = "readmitted_30d", date_col: str = "admit_date",
                       random_state: int = 42) -> tuple[pd.DataFrame, dict[str, Any]]:
    """The modelling matrix of :func:`fit_temporal_challenger` ready for an outside trainer (row-level: keep it private).

    Returns ``(frame, meta)``. ``frame`` holds the identifiers, ``y``, ``admit_date``, ``split_index`` (``-1`` for stays admitted on or
    after ``cutoff``, else a stratified fold ``1..n_folds`` -- the ``index`` of PatientLevelPrediction's ``createExistingSplitSettings``)
    and the features as ``f0000``, ``f0001``, ...: missing values filled with the pre-cutoff medians and every column standardised with
    pre-cutoff statistics, plus a 0/1 ``<f>_missing`` column for each feature that has missing values. ``meta`` (aggregate only) maps the
    column names back to the study's feature names and carries the feature hash."""
    from sklearn.model_selection import StratifiedKFold

    from omop_etl.study_report import prepare_model_matrix

    X, y = prepare_model_matrix(df, label_col=label_col)
    tr, te = temporal_split_rows(df, cutoff, date_col=date_col)
    A = X.to_numpy("float64")
    pre = A[tr]
    med = np.nanmedian(pre, axis=0)
    med = np.where(np.isnan(med), 0.0, med)
    miss = np.isnan(A)
    filled = np.where(miss, med, A)
    mu, sd = filled[tr].mean(axis=0), filled[tr].std(axis=0)
    sd = np.where(sd < 1e-8, 1.0, sd)
    Z = (filled - mu) / sd
    names = {f"f{j:04d}": str(c) for j, c in enumerate(X.columns)}
    cols: dict[str, Any] = {k: Z[:, j] for j, k in enumerate(names)}
    for j, k in enumerate(list(names)):
        if miss[:, j].any():
            cols[f"{k}_missing"] = miss[:, j].astype("float64")
            names[f"{k}_missing"] = f"{X.columns[j]} (missing)"
    split = np.full(len(y), -1, dtype="int64")
    yv = y.to_numpy().astype(int)
    for f, (_, va) in enumerate(StratifiedKFold(n_splits=n_folds, shuffle=True, random_state=random_state).split(tr, yv[tr]), start=1):
        split[tr[va]] = f
    ids = [c for c in ("person_id", "visit_occurrence_id", "site_anon") if c in df.columns]
    frame = pd.concat([df[ids].reset_index(drop=True), pd.DataFrame({"y": yv, "admit_date": pd.to_datetime(df[date_col]).reset_index(drop=True),
                                                                     "split_index": split}), pd.DataFrame(cols)], axis=1)
    meta = {"cutoff": cutoff, "n_folds": n_folds, "feature_spec_sha256": _feature_sha(X), "n_features": int(X.shape[1]),
            "columns": names, "heldout_share": round(len(te) / len(y), 4), "random_state": random_state}
    return frame, meta


def join_external_scores(scores: pd.DataFrame, external: pd.DataFrame, *, prob_col: str = "p") -> np.ndarray:
    """Probabilities from ``external`` (one row per held-out stay, keyed by ``site_anon`` and ``visit_occurrence_id`` where present, else
    ``person_id``) in the row order of ``scores`` (the frame :func:`fit_temporal_challenger` returns). Every held-out stay must have
    exactly one probability, else :class:`ChallengerError`."""
    keys = [c for c in ("site_anon", "visit_occurrence_id") if c in scores.columns and c in external.columns] or \
        [c for c in ("person_id",) if c in scores.columns and c in external.columns]
    if not keys:
        raise ChallengerError("external scores share no key column (site_anon, visit_occurrence_id, person_id) with the held-out stays.")
    if prob_col not in external.columns:
        raise ChallengerError(f"external scores have no {prob_col!r} column.")
    ext, left = external[keys + [prob_col]].copy(), scores[keys].copy()
    for k in keys:  # ids written by R arrive as doubles: compare as integers where both sides are numeric
        if pd.api.types.is_float_dtype(ext[k]) and (ext[k].abs() > 2 ** 53).any():
            raise ChallengerError(f"external {k!r} is floating point with values above 2^53, so ids have lost digits; write ids as "
                                  "integers or text (scripts/run_deepplp_challenger.R writes them as text).")
        if pd.api.types.is_numeric_dtype(ext[k]) and pd.api.types.is_numeric_dtype(left[k]):
            ext[k], left[k] = ext[k].astype("int64"), left[k].astype("int64")
        else:
            ext[k], left[k] = ext[k].astype(str), left[k].astype(str)
    if ext.duplicated(keys).any():
        raise ChallengerError("external scores have more than one row for a stay.")
    merged = left.merge(ext, on=keys, how="left", validate="one_to_one")
    if merged[prob_col].isna().any():
        raise ChallengerError(f"{int(merged[prob_col].isna().sum())} held-out stays have no external probability.")
    return merged[prob_col].to_numpy("float64")
