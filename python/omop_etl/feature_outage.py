"""What a model's risks do when a site stops sending some of its features (experimental).

:func:`apply_outage` makes a feature matrix look the way the pipeline would write it if the source were gone. :func:`outage_report` scores the held-out stays
of each model before and after, and gives AUROC, calibration slope, observed / expected and who gets flagged. Nothing is fitted.
The report is aggregate and has no site label.
"""

from __future__ import annotations

import re
from typing import Any, Callable, Mapping

import numpy as np
import pandas as pd

__all__ = ["apply_outage", "outage_report"]


def apply_outage(X: pd.DataFrame, pattern: str) -> tuple[pd.DataFrame, list[str]]:
    """``(copy of X without the information in the columns whose name matches ``pattern``, their names)``. Among the matching columns an indicator
    ``<name>_missing`` becomes 1, one-hot columns ``<name>_...`` beside it become 0 (as :func:`omop_etl.encounter_fields.encode_encounter_fields`
    codes an unknown category), and every other column becomes missing."""
    cols = [c for c in X.columns if re.search(pattern, str(c))]
    out = X.copy()
    flags = [c for c in cols if str(c).endswith("_missing")]
    stems = tuple(str(c)[: -len("missing")] for c in flags)  # "spec_missing" -> "spec_"
    for c in cols:
        out[c] = 1.0 if c in flags else 0.0 if stems and str(c).startswith(stems) else np.nan
    return out, cols


def _span(v: Any) -> list[float]:
    return [round(float(x), 4) for x in np.percentile(np.asarray(v, dtype="float64"), [2.5, 97.5])]


def outage_report(y: Any, sites: Any, X: pd.DataFrame, models: Mapping[str, Callable[[pd.DataFrame], Any]], outages: Mapping[str, str], *,
                  comparator: str | None = None, top_fraction: float = 0.10, min_events: int = 30, n_boot: int = 500, seed: int = 0) -> dict[str, Any]:
    """Every model of ``models`` (name -> function from a feature matrix to risks) on the same stays, first with ``X`` as it is, then after each outage
    of ``outages`` (name -> regular expression, see :func:`apply_outage`).

    Per model and outage: the pooled :func:`omop_etl.challenger.heldout_report` with the outage at every site; ``auroc_change`` with a paired 95% interval
    (stays resampled); the same at one site at a time (``site_auroc_change``: mean and worst; ``site_oe_before`` and ``site_oe_after``: lowest and highest);
    and with the high-risk cut-off kept at the level that flagged ``top_fraction`` before, the share flagged now (``flagged``), the share of
    readmitted stays among all readmitted that are flagged (``sensitivity_fixed_cutoff``), and the share of the stays flagged before that still are
    (``still_flagged``). ``rows_changed`` is the share of stays whose risk moves at all: a site that never sent the feature loses nothing.
    ``gate_calibration`` is whether slope and O/E stay inside the promotion gate's ranges. With ``comparator``, ``gain`` is the AUROC difference
    from that model under the same outage."""
    from omop_etl.challenger import _weighted_auroc, heldout_report
    from omop_etl.registry import DEFAULT_CRITERIA

    yv, lab = np.asarray(y).astype(int), np.asarray(sites).astype(str)
    if len(X) != len(yv) or lab.shape != yv.shape:
        raise ValueError("y, sites and X need one row per stay.")
    if comparator is not None and comparator not in models:
        raise ValueError(f"no model named {comparator!r}.")
    if "none" in outages:
        raise ValueError("'none' is the name of the run without an outage.")
    masks = [k for k in (lab == s for s in np.unique(lab)) if min(int(yv[k].sum()), int((1 - yv[k]).sum())) >= min_events]
    if not masks:
        raise ValueError(f"no site has {min_events} events and non-events.")

    def risks(name: str, M: pd.DataFrame) -> np.ndarray:
        p = np.asarray(models[name](M), dtype="float64")
        if p.shape != yv.shape or not np.isfinite(p).all():
            raise ValueError(f"{name}: one finite risk per stay is needed.")
        return p

    p: dict[tuple[str, str], np.ndarray] = {(m, "none"): risks(m, X) for m in models}
    touched = {}
    for o, pat in outages.items():
        M, cols = apply_outage(X, pat)
        if not cols:
            raise ValueError(f"{o}: no feature matches {pat!r}.")
        touched[o] = len(cols)
        p.update({(m, o): risks(m, M) for m in models})
    tie = {k: np.unique(v, return_inverse=True)[1] for k, v in p.items()}
    one = np.ones(len(yv))
    auc = {k: _weighted_auroc(yv, t, one) for k, t in tie.items()}
    rng = np.random.default_rng(seed)
    boot: dict[tuple[str, str], list[float]] = {k: [] for k in p}
    for _ in range(n_boot):
        w = np.bincount(rng.integers(0, len(yv), len(yv)), minlength=len(yv)).astype("float64")
        for k, t in tie.items():
            boot[k].append(_weighted_auroc(yv, t, w))

    def site_auc(v: np.ndarray) -> np.ndarray:
        return np.array([_weighted_auroc(yv[k], np.unique(v[k], return_inverse=True)[1], np.ones(int(k.sum()))) for k in masks])

    slope_lo, slope_hi = DEFAULT_CRITERIA["slope_range"]
    oe_lo, oe_hi = DEFAULT_CRITERIA["oe_range"]
    rows = []
    for m in models:
        before = p[(m, "none")]
        cut = float(np.quantile(before, 1 - top_fraction))
        was = before >= cut
        sa0, oe0 = site_auc(before), [float(yv[k].mean() / before[k].mean()) for k in masks]
        for o in ["none", *outages]:
            v = p[(m, o)]
            rep = heldout_report(yv, v, top_fraction=top_fraction)
            row: dict[str, Any] = {"model": m, "outage": o, **{k: rep[k] for k in rep if k not in ("n", "event_rate")},
                                   "gate_calibration": bool(rep["slope"] is not None and slope_lo <= rep["slope"] <= slope_hi and oe_lo <= rep["oe_ratio"] <= oe_hi)}
            if comparator is not None and m != comparator:
                row["gain"] = round(auc[(m, o)] - auc[(comparator, o)], 4)
                if n_boot:
                    row["gain_ci"] = _span(np.subtract(boot[(m, o)], boot[(comparator, o)]))
            if o != "none":
                now, oe1, d = v >= cut, [float(yv[k].mean() / v[k].mean()) for k in masks], site_auc(v) - sa0
                row.update({"auroc_change": round(auc[(m, o)] - auc[(m, "none")], 4),
                            **({"auroc_change_ci": _span(np.subtract(boot[(m, o)], boot[(m, "none")]))} if n_boot else {}),
                            "rows_changed": round(float((np.abs(v - before) > 1e-9).mean()), 3),
                            "site_auroc_change": {"mean": round(float(d.mean()), 4), "worst": round(float(d.min()), 4)},
                            "site_oe_before": [round(min(oe0), 3), round(max(oe0), 3)], "site_oe_after": [round(min(oe1), 3), round(max(oe1), 3)],
                            "flagged": round(float(now.mean()), 4), "sensitivity_fixed_cutoff": round(float(now[yv == 1].mean()), 3),
                            "still_flagged": round(float(now[was].mean()), 3)})
            rows.append(row)
    return {"n_stays": int(len(yv)), "sites_judged": f"{len(masks)} of {len(np.unique(lab))}", "top_fraction": top_fraction, "n_boot": n_boot, "seed": seed,
            "comparator": comparator, "features_out": touched, "rows": rows}
