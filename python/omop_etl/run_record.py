"""Aggregate run-record blocks for a judged model (0.50.0; spec ``testing/deep-model-report-spec.md`` sections 3 and 8).

``scripts/run_challenger.py`` and the two blend export scripts call these when a model is judged on the held-out stays, so that the
deep-model report (:mod:`omop_etl.model_comparison_report`) can be built from the ``<name>_report.json`` files alone, without reading
the private row-level scores again (decision C5). Every block here is aggregate:

* :func:`model_inputs` / :func:`model_family`: which inputs a model used (manuscript features, encounter fields, procedure groups,
  intra-stay tokens, prior-visit history) and its family (``manuscript``, ``trees``, ``deep_tabular``, ``deep_extra_inputs``, ``blend``,
  ``stacker``, ``trees_extra_inputs``, ``other``);
* :func:`platform_info`: operating system, machine, Python and torch versions and the device (never the host name);
* :func:`auroc_interval`: the model's own AUROC with a DeLong 95% interval;
* :func:`aggregate_curves`: calibration deciles, sensitivity and PPV against the share flagged (1-30%), flagged and caught counts at
  5/10/20%, the decision curve (true- and false-positive counts and net benefit on a 0.01 grid), the paired-bootstrap net-benefit
  difference from the champion at fixed thresholds, monthly AUROC and O/E after the cutoff, the range of site results (no site
  labels, no site counts) and AUROC / O/E per subgroup. Months, sites and groups with fewer than ``min_group_events`` events or
  non-events are left out;
* :func:`feature_groups` / :func:`grouped_permutation_importance`: the AUROC drop when one feature group is permuted, with a paired
  bootstrap interval (section 8.2; written to ``<name>_attribution.json``).

Nothing here returns a row-level value, a site label or a per-site count.
"""
from __future__ import annotations

import math
import platform as _platform
import re
from typing import Any, Mapping, Sequence

import numpy as np
import pandas as pd

__all__ = ["RECORD_SCHEMA", "FAMILIES", "INPUT_SETS", "model_inputs", "model_family", "platform_info", "auroc_interval", "aggregate_curves",
           "feature_groups", "permute_matrix", "grouped_permutation_importance", "comparison_records", "record_fields",
           "tree_shap_summary", "bundle_tree_shap", "token_domains", "mask_tokens"]

#: version of the report.json layout written by run_challenger (1: up to 0.49.0, no family / inputs / curves)
RECORD_SCHEMA = 2

FAMILIES = ("manuscript", "trees", "trees_extra_inputs", "deep_tabular", "deep_extra_inputs", "blend", "stacker", "other")

#: input sets a model can use, and when each is available for scoring a stay
INPUT_SETS: dict[str, str] = {
    "manuscript features": "at discharge (index stay only)",
    "encounter fields": "mostly at discharge; DRG only at billing",
    "procedure groups": "at discharge, once procedures are coded",
    "intra-stay tokens": "during the stay, complete at discharge",
    "prior-visit history": "before admission (outside the index-stay-only rule)",
}

TREE_ARCHS = ("lightgbm", "catboost", "xgboost")
NET_ARCHS = ("mlp", "resnet", "ft", "tabm", "seq", "sard", "fused", "grud", "chronosite", "chronosite_tokens")


def model_inputs(*, extra_columns: Sequence[str] = (), tokens: bool = False, history: bool = False, daily_values: bool = False) -> list[str]:
    """The input sets of a model: always the manuscript features, plus encounter fields (extra columns not named ``proc_grp_*``),
    procedure groups (``proc_grp_*``), intra-stay tokens, prior-visit history and daily lab and vital values."""
    extra = [str(c) for c in extra_columns]
    out = ["manuscript features"]
    if any(not c.startswith("proc_grp_") for c in extra):
        out.append("encounter fields")
    if any(c.startswith("proc_grp_") for c in extra):
        out.append("procedure groups")
    if tokens:
        out.append("intra-stay tokens")
    if history:
        out.append("prior-visit history")
    if daily_values:
        out.append("daily lab and vital values")
    return out


def model_family(arch: str, inputs: Sequence[str] = ("manuscript features",), *, blend: bool = False, stacker: bool = False) -> str:
    """One of :data:`FAMILIES`. ``study_*`` archs on the manuscript features are ``manuscript``; gradient-boosted trees are ``trees``
    (``trees_extra_inputs`` with any extra input); networks are ``deep_tabular`` or ``deep_extra_inputs``; blends and stackers by flag
    (or by an arch name starting ``blend`` / ``stack``)."""
    a = str(arch).lower()
    extra = any(i != "manuscript features" for i in inputs)
    if stacker or a.startswith("stack"):
        return "stacker"
    if blend or a.startswith("blend") or a.endswith("_bundle"):
        return "blend"
    if a.startswith("study_"):
        return "manuscript" if not extra else "other"
    if a in TREE_ARCHS:
        return "trees_extra_inputs" if extra else "trees"
    if a in NET_ARCHS:
        return "deep_extra_inputs" if extra else "deep_tabular"
    return "other"


def platform_info(device: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Where the model was fitted: operating system, machine, Python, and from ``device`` (:func:`omop_etl.deep_models.device_report`)
    torch, CUDA and the device names. The host name is never recorded."""
    out: dict[str, Any] = {"system": _platform.system(), "machine": _platform.machine(), "python": _platform.python_version()}
    if device:
        out.update({"torch": device.get("torch"), "device": device.get("checked_device"), "cuda": device.get("cuda_version"),
                    "gpus": [d.get("name") for d in device.get("devices", [])]})
    return out


def _auroc(y: np.ndarray, p: np.ndarray) -> float:
    n1 = int(y.sum())
    n0 = len(y) - n1
    if n1 == 0 or n0 == 0:
        return float("nan")
    r = pd.Series(p).rank(method="average").to_numpy()
    return float((r[y == 1].sum() - n1 * (n1 + 1) / 2) / (n1 * n0))


def auroc_interval(y: Any, p: Any) -> dict[str, float]:
    """``{"auroc", "lo", "hi"}``: AUROC with a DeLong 95% interval (rounded to 4 decimals)."""
    from omop_etl.telemetry import auroc_delong

    yv, pv = np.asarray(y).astype(int), np.asarray(p, dtype=float)
    auc, se = auroc_delong(yv, pv)
    return {"auroc": round(auc, 4), "lo": round(auc - 1.96 * se, 4), "hi": round(auc + 1.96 * se, 4)}


def comparison_records(difference: pd.DataFrame | Sequence[Mapping[str, Any]] | None) -> list[dict[str, Any]]:
    """The paired-bootstrap rows of :func:`omop_etl.model_ablation.compare_model_runs` (challenger - champion), rounded: ``metric``,
    ``delta``, ``delta_lo``, ``delta_hi``, ``p_boot``."""
    if difference is None:
        return []
    rows = difference.to_dict(orient="records") if isinstance(difference, pd.DataFrame) else list(difference)
    keep = ("metric", "delta", "delta_lo", "delta_hi", "p_boot")
    return [{k: (round(float(r[k]), 5) if k != "metric" and r.get(k) is not None and np.isfinite(float(r[k])) else r.get(k)) for k in keep} for r in rows]


def _enough(y: np.ndarray, k: int) -> bool:
    e = int(y.sum())
    return e >= k and len(y) - e >= k


def _oe(y: np.ndarray, p: np.ndarray) -> float | None:
    s = float(p.sum())
    return round(float(y.sum()) / s, 4) if s > 0 else None


def _r(x: Any, d: int = 4) -> Any:
    return None if x is None or (isinstance(x, float) and not math.isfinite(x)) else round(float(x), d)


def _deciles(y: np.ndarray, p: np.ndarray, bins: int = 10) -> list[dict[str, float]]:
    edges = np.unique(np.quantile(p, np.linspace(0, 1, bins + 1)[1:-1]))
    idx = np.searchsorted(edges, p, side="right")
    return [{"bin": int(k + 1), "mean_predicted": _r(p[idx == k].mean()), "observed": _r(y[idx == k].mean())} for k in np.unique(idx)]


def _flag_top(p: np.ndarray, share: float) -> np.ndarray:
    k = max(1, int(round(share * len(p))))
    flag = np.zeros(len(p), dtype=bool)
    flag[np.argsort(-p, kind="stable")[:k]] = True
    return flag


def _net_benefit(y: np.ndarray, p: np.ndarray, t: float) -> float:
    n = len(y)
    pos = p >= t
    tp, fp = float((pos & (y == 1)).sum()), float((pos & (y == 0)).sum())
    return tp / n - fp / n * t / (1 - t)


def aggregate_curves(y: Any, p: Any, p_champion: Any | None = None, *, months: Any = None, sites: Any = None,
                     subgroups: Mapping[str, Any] | None = None, min_group_events: int = 30,
                     nb_thresholds: Sequence[float] = (0.10, 0.15, 0.20), dca_range: tuple[float, float] = (0.01, 0.50),
                     capacity_shares: Sequence[float] = tuple(round(0.01 * k, 2) for k in range(1, 31)),
                     count_shares: Sequence[float] = (0.05, 0.10, 0.20), n_boot: int = 200, seed: int = 0) -> dict[str, Any]:
    """The aggregate ``curves`` block of a run record (spec section 3, decision C5, and section 8.1).

    ``months``: admission month (or date) per held-out row, for the monthly AUROC and O/E; ``sites``: a site label per row, used only
    to compute the range over sites (labels are not kept); ``subgroups``: ``{name: label per row}``. Model and champion values side by
    side wherever ``p_champion`` is given."""
    from omop_etl.ml import decision_curve_analysis

    yv, pv = np.asarray(y).astype(int), np.asarray(p, dtype=float)
    pc = None if p_champion is None else np.asarray(p_champion, dtype=float)
    out: dict[str, Any] = {"n_heldout": int(len(yv)), "event_rate": _r(yv.mean(), 5), "min_group_events": int(min_group_events)}

    out["calibration"] = {"model": _deciles(yv, pv), **({"champion": _deciles(yv, pc)} if pc is not None else {})}

    cap = []
    for s in capacity_shares:
        row = {"share": float(s)}
        for key, q in (("model", pv), ("champion", pc)):
            if q is None:
                continue
            f = _flag_top(q, s)
            tp = int((yv[f] == 1).sum())
            row[f"sensitivity_{key}"] = _r(tp / max(1, int(yv.sum())))
            row[f"ppv_{key}"] = _r(tp / max(1, int(f.sum())))
        cap.append(row)
    out["capacity"] = cap
    counts = []
    for s in count_shares:
        f = _flag_top(pv, s)
        row = {"share": float(s), "flagged": int(f.sum()), "caught_model": int((yv[f] == 1).sum())}
        if pc is not None:
            row["caught_champion"] = int((yv[_flag_top(pc, s)] == 1).sum())
        counts.append(row)
    out["capacity_counts"] = counts  # whole-hold-out counts: the report rounds them and applies min_cell

    dca = decision_curve_analysis(yv, pv, threshold_range=dca_range, step=0.01).net_benefit
    dc = pd.DataFrame({"threshold": dca["threshold"].round(2), "tp": dca["tp"], "fp": dca["fp"], "net_benefit": dca["model"].round(5),
                       "net_benefit_all": dca["all"].round(5)})
    if pc is not None:
        dcc = decision_curve_analysis(yv, pc, threshold_range=dca_range, step=0.01).net_benefit
        dc = dc.assign(tp_champion=dcc["tp"].to_numpy(), fp_champion=dcc["fp"].to_numpy(), net_benefit_champion=dcc["model"].round(5).to_numpy())
    out["decision_curve"] = dc.to_dict(orient="records")
    if pc is not None and len(nb_thresholds):
        rng = np.random.default_rng(seed)
        draws = {t: [] for t in nb_thresholds}
        for _ in range(max(0, int(n_boot))):
            i = rng.integers(0, len(yv), len(yv))
            for t in nb_thresholds:
                draws[t].append(_net_benefit(yv[i], pv[i], t) - _net_benefit(yv[i], pc[i], t))
        nbd = []
        for t in nb_thresholds:
            d = np.asarray(draws[t])
            lo, hi = (np.quantile(d, [0.025, 0.975]) if len(d) else (np.nan, np.nan))
            nbd.append({"threshold": float(t), "net_benefit": _r(_net_benefit(yv, pv, t), 5), "net_benefit_champion": _r(_net_benefit(yv, pc, t), 5),
                        "delta": _r(_net_benefit(yv, pv, t) - _net_benefit(yv, pc, t), 5), "delta_lo": _r(lo, 5), "delta_hi": _r(hi, 5)})
        out["net_benefit_delta"] = {"n_boot": int(n_boot), "rows": nbd}

    if months is not None:
        m = pd.to_datetime(pd.Series(np.asarray(months))).dt.to_period("M").astype(str).to_numpy()
        rows = []
        for mm in sorted(pd.unique(m)):
            k = m == mm
            if not _enough(yv[k], min_group_events):
                continue
            row = {"month": str(mm), "auroc": _r(_auroc(yv[k], pv[k])), "oe": _oe(yv[k], pv[k])}
            if pc is not None:
                row.update({"auroc_champion": _r(_auroc(yv[k], pc[k])), "oe_champion": _oe(yv[k], pc[k])})
            rows.append(row)
        out["monthly"] = rows

    if sites is not None:
        lab = np.asarray(sites).astype(str)
        vals = []
        for g in pd.unique(lab):
            k = lab == g
            if _enough(yv[k], min_group_events):
                v = {"auroc": _auroc(yv[k], pv[k]), "oe": _oe(yv[k], pv[k])}
                if pc is not None:
                    v.update({"drop": _auroc(yv[k], pc[k]) - v["auroc"], "oe_champion": _oe(yv[k], pc[k])})
                vals.append(v)
        rng_ = {"n_sites": int(len(pd.unique(lab))), "n_judged": len(vals)}  # how many sites, never how many stays at each

        def span(key: str) -> list[Any]:
            xs = [v[key] for v in vals if v.get(key) is not None]
            return [_r(min(xs)), _r(max(xs))] if xs else [None, None]

        for key in ("auroc", "oe", "drop", "oe_champion"):
            if vals and key in vals[0]:
                rng_[f"{key}_range"] = span(key)
        out["site_range"] = rng_

    if subgroups:
        sg: dict[str, Any] = {}
        for name, labels in subgroups.items():
            lab = np.asarray(labels).astype(str)
            rows, hidden = [], 0
            for g in sorted(pd.unique(lab)):
                k = lab == g
                if not _enough(yv[k], min_group_events):
                    hidden += 1
                    continue
                row = {"group": str(g), "auroc": _r(_auroc(yv[k], pv[k])), "oe": _oe(yv[k], pv[k])}
                if pc is not None:
                    row.update({"auroc_champion": _r(_auroc(yv[k], pc[k])), "oe_champion": _oe(yv[k], pc[k])})
                rows.append(row)
            sg[str(name)] = {"groups": rows, "hidden": hidden}
        out["subgroups"] = sg
    return out


#: (group, pattern on the feature name) for the manuscript features; the first match wins
_GROUP_RULES: tuple[tuple[str, str], ...] = (
    ("procedure groups", r"^proc_grp_"),
    ("labs", r"^lab_|hemoglobin|hematocrit|creatinine|glucose|a1c|sodium|potassium"),
    ("vitals and BMI", r"^vital_|bmi|systolic|diastolic|heart_rate|pulse|resp|temperature|spo2|weight|height"),
    ("demographics", r"^(age|sex|gender|race|ethnic|hispanic|payer|insurance)|_(male|female)$"),
    ("prior utilisation", r"^prior_|^n_prior|days_since|previous|_count$"),
    ("diagnoses and comorbidity", r"^dx_|charlson|cci|comorb|elix|^n_secondary|diagnos|^has_|_dx$"),
    ("medications", r"^med_|^rx_|insulin|metformin|drug"),
    ("stay", r"los|length_of_stay|admit|discharge|icu|tobacco|smok"),
)


def feature_groups(columns: Sequence[str], extra_columns: Sequence[str] = ()) -> dict[str, list[int]]:
    """Column positions per feature group: the manuscript features by name (labs, vitals and BMI, demographics, prior utilisation,
    diagnoses and comorbidity, medications, stay, other), and the extra inputs as ``encounter fields`` and ``procedure groups``.
    Empty groups are left out."""
    extra = {str(c) for c in extra_columns}
    out: dict[str, list[int]] = {}
    for i, c in enumerate(columns):
        name = str(c)
        if name in extra:
            g = "procedure groups" if name.startswith("proc_grp_") else "encounter fields"
        else:
            g = next((grp for grp, pat in _GROUP_RULES if re.search(pat, name, re.I) and grp != "procedure groups"), "other features")
        out.setdefault(g, []).append(i)
    return out


def permute_matrix(A: np.ndarray, cols: Sequence[int], seed: int) -> np.ndarray:
    """A copy of ``A`` whose rows are shuffled jointly in ``cols`` (one group permuted, its internal structure kept)."""
    B = np.array(A, copy=True)
    idx = np.random.default_rng(seed).permutation(len(B))
    cols = list(cols)
    B[:, cols] = A[idx][:, cols]
    return B


def grouped_permutation_importance(y: Any, p_base: Any, permuted: Mapping[str, Any], *, n_boot: int = 200, seed: int = 0,
                                   n_columns: Mapping[str, int] | None = None) -> list[dict[str, Any]]:
    """AUROC drop (base - permuted) per feature group with a paired bootstrap 95% interval, largest first. Aggregate only."""
    yv, pb = np.asarray(y).astype(int), np.asarray(p_base, dtype=float)
    base = _auroc(yv, pb)
    rng = np.random.default_rng(seed)
    idx = [rng.integers(0, len(yv), len(yv)) for _ in range(max(0, int(n_boot)))]
    base_draws = [_auroc(yv[i], pb[i]) for i in idx]
    rows = []
    for g, pp in permuted.items():
        pp = np.asarray(pp, dtype=float)
        d = np.asarray([b - _auroc(yv[i], pp[i]) for b, i in zip(base_draws, idx)])
        lo, hi = (np.nanquantile(d, [0.025, 0.975]) if len(d) else (np.nan, np.nan))
        rows.append({"group": str(g), "n_columns": (int(n_columns[g]) if n_columns and g in n_columns else None),
                     "auroc_drop": _r(base - _auroc(yv, pp), 5), "lo": _r(lo, 5), "hi": _r(hi, 5)})
    return sorted(rows, key=lambda r: -(r["auroc_drop"] if r["auroc_drop"] is not None else -np.inf))


def record_fields(y: Any, p: Any, p_champion: Any, gate: Mapping[str, Any], *, inputs: Sequence[str], family: str, cutoff: str | None = None,
                  n_train: int | None = None, fit_seconds: float | None = None, tuned: bool = False, tune_trials: int = 0,
                  device: Mapping[str, Any] | None = None, months: Any = None, sites: Any = None, subgroups: Mapping[str, Any] | None = None,
                  nb_thresholds: Sequence[float] = (0.10, 0.15, 0.20), n_boot: int = 200, n_extra_features: int = 0,
                  score_seconds_per_1000: float | None = None) -> dict[str, Any]:
    """The schema-2 fields a judged model's report JSON adds to the 0.49.0 layout (``gate`` is the result of
    :func:`omop_etl.registry.check_promotion` on the same rows). Aggregate only."""
    yv, pv, pc = np.asarray(y).astype(int), np.asarray(p, dtype=float), np.asarray(p_champion, dtype=float)
    crit = gate.get("criteria", {})
    return {"schema": RECORD_SCHEMA, "family": family, "inputs": list(inputs), "n_extra_features": int(n_extra_features), "tuned": bool(tuned),
            "tune_trials": int(tune_trials), "platform": platform_info(device), "cutoff": cutoff, "n_train": n_train, "n_heldout": int(len(yv)),
            "fit_seconds": None if fit_seconds is None else round(float(fit_seconds), 1), "score_seconds_per_1000": score_seconds_per_1000,
            "auroc_ci": {"model": auroc_interval(yv, pv), "champion": auroc_interval(yv, pc)},
            "comparison": comparison_records(gate.get("comparison")), "drift": gate.get("drift"),
            "curves": aggregate_curves(yv, pv, pc, months=months, sites=sites, subgroups=subgroups,
                                       min_group_events=int(crit.get("min_group_events", 30)), nb_thresholds=nb_thresholds, n_boot=n_boot,
                                       seed=int(crit.get("seed", 0))),
            "attribution": None}


# ---------------------------------------------------------------------------------------------------------------------
# 0.50.0 (spec section 8.2): TreeSHAP for tree models, token / prior-visit masking for sequence and history networks
# ---------------------------------------------------------------------------------------------------------------------
def _contributions(model: Any, X: np.ndarray, kind: str | None = None) -> tuple[np.ndarray, str] | None:
    """Per-row, per-feature contributions (bias column dropped) and the method name, or ``None`` when the model has no tree or linear
    explainer here. XGBoost, LightGBM and CatBoost use their own TreeSHAP; scikit-learn trees use ``shap.TreeExplainer`` when ``shap`` is
    installed; a logistic regression gives the linear contributions ``coef * (x - mean)``."""
    mod = type(model).__module__
    name = type(model).__name__
    if mod.startswith("xgboost") or name == "Booster" and "xgboost" in mod:
        import xgboost as xgb

        booster = model.get_booster() if hasattr(model, "get_booster") else model
        best = getattr(model, "best_iteration", None)
        kw = {"iteration_range": (0, int(best) + 1)} if best is not None else {}
        c = booster.predict(xgb.DMatrix(X, missing=np.nan), pred_contribs=True, **kw)
        return np.asarray(c)[:, :-1], "TreeSHAP (log-odds)"
    if mod.startswith("lightgbm"):
        c = model.predict(X, pred_contrib=True)
        return np.asarray(c)[:, :-1], "TreeSHAP (log-odds)"
    if mod.startswith("catboost"):
        from catboost import Pool

        c = model.get_feature_importance(Pool(X), type="ShapValues")
        return np.asarray(c)[:, :-1], "TreeSHAP (log-odds)"
    if hasattr(model, "coef_") and np.ndim(model.coef_) == 2 and model.coef_.shape[0] == 1:
        return (X - X.mean(axis=0)) * model.coef_[0][None, :], "linear contributions (log-odds)"
    try:
        import shap
    except ImportError:
        return None
    try:
        v = shap.TreeExplainer(model).shap_values(X, check_additivity=False)
    except Exception:  # noqa: BLE001 - a model shap cannot explain is reported as not captured
        return None
    v = np.asarray(v[1] if isinstance(v, list) else v)
    if v.ndim == 3:
        v = v[..., 1]
    return v, "TreeSHAP (shap.TreeExplainer)"


def _summarise_contributions(C: np.ndarray, X_raw: np.ndarray, names: Sequence[str], *, extra_columns: Sequence[str] = (), top: int = 50,
                             min_cell: int = 11) -> list[dict[str, Any]]:
    groups = {i: g for g, idx in feature_groups(names, extra_columns).items() for i in idx}
    mean_abs = np.abs(C).mean(axis=0)
    rows = []
    for i in np.argsort(-mean_abs, kind="stable"):
        nonmiss = int(np.isfinite(X_raw[:, i]).sum())
        if nonmiss < min_cell:  # a feature seen in too few sampled stays is not shown
            continue
        ok = np.isfinite(X_raw[:, i])
        xv, cv = X_raw[ok, i], C[ok, i]
        sign = float(np.corrcoef(xv, cv)[0, 1]) if len(xv) > 2 and xv.std() > 0 and cv.std() > 0 else None
        rows.append({"feature": str(names[i]), "group": groups.get(int(i), "other features"), "mean_abs": _r(mean_abs[i], 5),
                     "direction": _r(sign, 3), "n_nonmissing": nonmiss})
        if len(rows) >= top:
            break
    return rows


def tree_shap_summary(fitted: Sequence[Mapping[str, Any]], X: np.ndarray, names: Sequence[str], *, extra_columns: Sequence[str] = (),
                      top: int = 50, min_cell: int = 11) -> dict[str, Any] | None:
    """Aggregate TreeSHAP for the models fitted per seed (``fitted``: ``{"model", "transform"}`` as left by the ``fit_predict`` of
    :func:`omop_etl.gbm_models.make_gbm_fit_predict` or :func:`omop_etl.study_report.study_fit_predict`) on a held-out sample ``X``
    (raw features). Contributions are averaged over seeds per stay; per feature only ``mean_abs`` (mean |SHAP|), ``direction`` (the
    correlation of the feature's value with its SHAP value) and the sample's non-missing count are kept, for the ``top`` features.
    Per-stay values are never returned. ``None`` when no model can be explained."""
    parts, method = [], None
    for f in fitted:
        if not f or f.get("model") is None:
            continue
        Xt = f["transform"](X) if f.get("transform") else X
        got = _contributions(f["model"], np.asarray(Xt, dtype=float))
        if got is None:
            return None
        parts.append(got[0])
        method = got[1]
    if not parts:
        return None
    C = np.mean(parts, axis=0)
    return {"method": method, "n_sample": int(len(X)), "n_models": len(parts),
            "features": _summarise_contributions(C, np.asarray(X, dtype=float), names, extra_columns=extra_columns, top=top, min_cell=min_cell)}


def bundle_tree_shap(bundle_dir: Any, X: pd.DataFrame, *, extra_columns: Sequence[str] = (), top: int = 50, min_cell: int = 11) -> list[dict[str, Any]]:
    """TreeSHAP for every XGBoost component of a model bundle (the champion, or the tree part of a blend), on a held-out sample ``X`` with
    the bundle's features (missing values filled with the bundle's imputation values, as when scoring). One summary per component, with
    its blend weight. Reads ``blend.json`` and ``feature_spec.json``; components are hash-checked by :func:`omop_etl.model_bundle.load_model_bundle`."""
    import json
    from pathlib import Path

    import xgboost as xgb

    from omop_etl.model_bundle import load_model_bundle, load_xgboost_model

    b = load_model_bundle(bundle_dir)  # verifies hashes
    root = Path(bundle_dir)
    blend = json.loads((root / "blend.json").read_text(encoding="utf-8"))
    Xf = X[b.feature_names]
    if b.feature_spec.get("missing") != "native":
        Xf = Xf.fillna({f["name"]: f["impute"] for f in b.feature_spec["features"]})
    Xf = Xf.to_numpy("float64")
    Xraw = X[b.feature_names].to_numpy("float64")
    total = sum(float(c.get("weight", 1.0)) for c in blend.get("components", []))
    out = []
    for c in blend.get("components", []):
        if c.get("kind") not in ("xgboost", "xgboost_json"):
            continue
        booster = load_xgboost_model(root / c["file"])
        C = booster.predict(xgb.DMatrix(Xf, missing=np.nan), pred_contribs=True)[:, :-1]
        out.append({"part": c.get("name", c["file"]), "weight": round(float(c.get("weight", 1.0)) / total, 4), "method": "TreeSHAP (log-odds)",
                    "n_sample": int(len(Xf)), "features": _summarise_contributions(C, Xraw, b.feature_names, extra_columns=extra_columns,
                                                                                    top=top, min_cell=min_cell)})
    return out


def token_domains(vocabulary_tokens: Sequence[str]) -> dict[str, np.ndarray]:
    """Token ids per concept domain from a vocabulary's ordered token list (``"<id> - <domain>[:flag] - <name>"``; special tokens have no
    domain): ``{"lab": ids, "labtrend": ids, "drug": ids, ...}``."""
    out: dict[str, list[int]] = {}
    for i, t in enumerate(vocabulary_tokens):
        parts = str(t).split(" - ")
        if len(parts) < 2:
            continue
        out.setdefault(parts[1].split(":")[0].strip(), []).append(i)
    return {k: np.asarray(v, dtype="int64") for k, v in out.items()}


def mask_tokens(tokens: np.ndarray, ids: np.ndarray | None, *, pad: int = 3) -> np.ndarray:
    """A copy of ``tokens`` with the given ids (every token when ``ids`` is None) replaced by the padding id."""
    t = np.array(tokens, copy=True)
    hit = (t != pad) if ids is None else np.isin(t, ids)
    t[hit] = pad
    return t
