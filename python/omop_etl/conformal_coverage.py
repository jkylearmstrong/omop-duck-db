"""Why conformal sets miss their target on later stays or at a new site, and which calibration stays repair it (experimental).

A class-conditional conformal set (:mod:`omop_etl.conformal`) covers ``1 - alpha`` of the readmitted and of the other stays only when the
calibration stays are like the stays it is used on, scored by a model that has seen neither. Two reports, both of stored risks; nothing is fitted:

* :func:`calibration_source_report` - one model, thresholds from (a) the stays it was fitted on, (b) a random half of the held-out stays, (c) the early
  held-out stays. (b) says whether the method works, (b) - (c) what change over time costs, (c) - (a) what calibrating on fitted stays costs.
* :func:`left_out_site_coverage` - leave-one-site-out risks: coverage at a site the model never saw, with thresholds from the other sites, from the
  highest of the other sites, from ``n`` stays of the site itself, or from the other sites after a shift fitted on those ``n`` stays.

Both reports are aggregate and have no site label.
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

import numpy as np

from omop_etl.conformal import MondrianConformalClassifier

__all__ = ["SITE_METHODS", "calibration_source_report", "left_out_site_coverage"]

#: ways to set the thresholds of :func:`left_out_site_coverage`; the last two use local stays
SITE_METHODS = ("other_sites", "highest_site", "local", "shifted_other_sites")


def _checked(y: Any, p: Any, name: str = "p") -> tuple[np.ndarray, np.ndarray]:
    yv, pv = np.asarray(y).astype(int), np.asarray(p, dtype="float64")
    if yv.shape != pv.shape or not np.isfinite(pv).all() or (pv < 0).any() or (pv > 1).any():
        raise ValueError(f"{name}: one probability per stay is needed.")
    return yv, pv


def _set_summary(y: np.ndarray, in0: np.ndarray, in1: np.ndarray) -> dict[str, float]:
    cov = np.where(y == 1, in1, in0)
    only0, only1 = in0 & ~in1, in1 & ~in0
    return {"coverage": cov.mean(), "coverage_y1": cov[y == 1].mean(), "coverage_y0": cov[y == 0].mean(), "both": (in0 & in1).mean(),
            "only_no": only0.mean(), "only_yes": only1.mean(), "empty": (~in0 & ~in1).mean()}


def calibration_source_report(y: Any, p: Any, fitted: Any, early: Any, later: Any, *, groups: Any = None, alpha: float = 0.10, n_splits: int = 200,
                              seed: int = 0) -> dict[str, Any]:
    """Coverage of one model's class-conditional sets by where the calibration stays come from.

    ``fitted``, ``early`` and ``later`` are row masks: the stays the model was fitted on, and the early and later held-out stays (stays between
    the two may be in neither, so that the outcomes of the early ones are known). ``groups`` gives thresholds per group as well as per outcome, as
    :class:`omop_etl.conformal.MondrianConformalClassifier` does with sites. Each row of ``"sources"`` has ``calibrated_on``, ``judged_on``, and the
    overall coverage, that of readmitted (``coverage_y1``) and other stays, the shares of stays with both outcomes, only one, or none in the set.
    ``random_half`` is the mean of ``n_splits`` splits of the held-out stays. ``"auroc"`` is on the fitted, early and later stays: a much higher value
    on the fitted ones is what makes thresholds taken from them too tight."""
    from sklearn.metrics import roc_auc_score

    yv, pv = _checked(y, p)
    fit_m, ea, la = (np.asarray(k, dtype=bool) for k in (fitted, early, later))
    if any(k.shape != yv.shape for k in (fit_m, ea, la)) or (groups is not None and len(np.asarray(groups)) != len(yv)):
        raise ValueError("the row masks and groups need one value per stay.")
    if (fit_m & (ea | la)).any() or (ea & la).any():
        raise ValueError("a stay can be only one of fitted, early and later.")
    if any(len(np.unique(yv[k])) < 2 for k in (fit_m, ea, la)):
        raise ValueError("every period needs readmitted and other stays.")
    g = None if groups is None else np.asarray(groups).astype(str)

    def judge(cal: np.ndarray, on: np.ndarray) -> dict[str, float]:
        sets = (MondrianConformalClassifier(alpha=alpha).fit(pv[cal], yv[cal], None if g is None else g[cal])
                .predict_sets(pv[on], None if g is None else g[on]))
        return _set_summary(yv[on], sets.in_set_0, sets.in_set_1)

    held = np.flatnonzero(ea | la)
    fi, ei, li = np.flatnonzero(fit_m), np.flatnonzero(ea), np.flatnonzero(la)
    rng = np.random.default_rng(seed)
    halves = []
    for _ in range(n_splits):
        r = rng.permutation(held)
        halves.append(judge(r[: len(r) // 2], r[len(r) // 2:]))
    rows = [("fitted_stays", "early and later", judge(fi, held)), ("fitted_stays", "later", judge(fi, li)),
            ("random_half", "other half", {k: float(np.mean([h[k] for h in halves])) for k in halves[0]}), ("early", "later", judge(ei, li))]
    return {"alpha": alpha, "grouped": g is not None, "n_splits": n_splits, "seed": seed,
            "auroc": {k: round(float(roc_auc_score(yv[r], pv[r])), 4) for k, r in (("fitted", fi), ("early", ei), ("later", li))},
            "sources": [{"calibrated_on": a, "judged_on": b, **{k: round(float(v), 4) for k, v in s.items()}} for a, b, s in rows]}


def _z_thresholds(z: np.ndarray, y: np.ndarray, alpha: float) -> tuple[float, float]:
    """``(t0, t1)``: on the log-odds scale "no" is in the set when ``z <= t0`` and "yes" when ``z >= t1``. Same order statistics as
    :class:`omop_etl.conformal.MondrianConformalClassifier`; too few calibration stays of an outcome keep that outcome in every set."""
    out = []
    for s in (z[y == 0], -z[y == 1]):
        k = int(np.ceil((len(s) + 1) * (1.0 - alpha)))
        out.append(np.inf if len(s) == 0 or k > len(s) else float(np.partition(s, k - 1)[k - 1]))
    return out[0], -out[1]


def left_out_site_coverage(y: Any, sites: Any, probs: Mapping[str, Any], early: Any, later: Any, *, sizes: Sequence[int] = (50, 100, 200, 500, 1000, 2000),
                           alpha: float = 0.10, tolerance: float = 0.03, n_draws: int = 1000, min_events: int = 30, seed: int = 0) -> dict[str, Any]:
    """Coverage at sites the model never saw. ``probs`` maps a model name to leave-one-site-out probabilities; thresholds come from ``early`` stays, and
    are judged on each site's ``later`` stays. ``n`` local stays are drawn without replacement, the same draw for every model and method.

    Methods (all with one threshold per outcome):

    * ``other_sites``         - the other sites' early stays, pooled. No local data.
    * ``highest_site``        - per outcome, the most cautious of the other sites' own thresholds. No local data.
    * ``local``               - ``n`` early stays of the site itself. With fewer than 9 stays of an outcome (at ``alpha`` 0.10) that outcome is in every set.
    * ``shifted_other_sites`` - as ``other_sites``, after moving every site's risks to its own overall level: the other sites with all their early stays,
      this site with ``n``, shrunk towards the other sites' mean shift (their spread is the prior), so that few stays leave it close to ``other_sites``.

    Each row gives, over sites (each counting the same) and draws: mean coverage, overall and per outcome; ``worst_y1`` and ``worst_y0``, the lowest site
    (median over the draws); ``ok_share``, the share of sites and draws where both outcomes are covered to within ``tolerance`` of the target; and the mean
    shares of stays with both outcomes (no decision), one or none in the set. ``"smallest_n"`` is the smallest size from which on every size has
    ``ok_share >= 0.90``. Sites with fewer than ``min_events`` of either outcome in either period are left out and counted."""
    from omop_etl.local_update import MIN_PRIOR_SD, intercept_update_fit
    from omop_etl.transport import _expit, _logit

    lab, ea, la = np.asarray(sites).astype(str), np.asarray(early, dtype=bool), np.asarray(later, dtype=bool)
    if not probs:
        raise ValueError("no probabilities given.")
    pv = {str(m): _checked(y, p, str(m))[1] for m, p in probs.items()}
    yv = np.asarray(y).astype(int)
    if any(k.shape != yv.shape for k in (lab, ea, la)):
        raise ValueError("y, sites, early and later need one value per stay.")
    if (ea & la).any():
        raise ValueError("a stay cannot be both early (used for the thresholds) and later (used to judge them).")
    if n_draws < 1 or any(int(n) < 1 for n in sizes):
        raise ValueError("n_draws and every size must be at least 1.")
    names = np.unique(lab)

    def enough(k: np.ndarray) -> bool:
        return min(int(yv[k].sum()), int((1 - yv[k]).sum())) >= min_events

    judged = [(np.flatnonzero(ea & (lab == s)), np.flatnonzero(la & (lab == s))) for s in names]
    judged = [(a, b) for a, b in judged if enough(a) and enough(b)]
    J = len(judged)
    if J < 3:
        raise ValueError(f"fewer than three sites have {min_events} events and non-events in both periods.")
    smallest = min(len(a) for a, _ in judged)
    used = sorted({int(n) for n in sizes if int(n) <= smallest})
    base_rate = [float(yv[b].mean()) for _, b in judged]
    rng = np.random.default_rng(seed)
    draws = {n: [[rng.choice(a, n, replace=False) for a, _ in judged] for _ in range(n_draws)] for n in used}
    draws["all"] = [[a for a, _ in judged]]
    cols = ("coverage", "coverage_y1", "coverage_y0", "both", "only_no", "only_yes", "empty")

    models, smallest_n = [], {}
    for m, p in pv.items():
        z = _logit(p)
        later_z = [(np.sort(z[b][yv[b] == 0]), np.sort(z[b][yv[b] == 1])) for _, b in judged]
        own = [_z_thresholds(z[a], yv[a], alpha) for a, _ in judged]
        shift = np.array([intercept_update_fit(yv[a], p[a]) for a, _ in judged], dtype="float64")
        others = [np.concatenate([judged[i][0] for i in range(J) if i != j]) for j in range(J)]
        moved = [np.concatenate([z[judged[i][0]] + shift[i] for i in range(J) if i != j]) for j in range(J)]
        pooled = [_z_thresholds(z[o], yv[o], alpha) for o in others]
        pooled_moved = [_z_thresholds(v, yv[o], alpha) for v, o in zip(moved, others)]
        centre = [float(np.delete(shift, j).mean()) for j in range(J)]
        prior = [max(MIN_PRIOR_SD, float(np.delete(shift, j).std(ddof=1))) for j in range(J)]
        at_centre = [_expit(z + c) for c in centre]

        def shares(j: int, t0: float, t1: float) -> list[float]:
            """cols at site j, by counting in its sorted later log odds"""
            r = base_rate[j]
            parts = []
            for v in later_z[j]:
                no, yes = np.searchsorted(v, t0, "right") / len(v), 1 - np.searchsorted(v, t1, "left") / len(v)
                both = max(no + yes - 1.0, 0.0) if t1 <= t0 else 0.0
                parts.append((no, yes, both))
            (n0, y0, b0), (n1, y1, b1) = parts
            mix = lambda a0, a1: (1 - r) * a0 + r * a1  # noqa: E731
            no, yes, both = mix(n0, n1), mix(y0, y1), mix(b0, b1)
            return [mix(n0, y1), y1, n0, both, no - both, yes - both, max(1 - no - yes + both, 0.0)]

        def row(method: str, n: Any, res: np.ndarray) -> dict[str, Any]:
            ok = (res[:, :, 1:3] >= 1 - alpha - tolerance).all(axis=2)
            return {"method": method, "n": n, **{c: round(float(res[:, :, i].mean()), 4) for i, c in enumerate(cols)},
                    "worst_y1": round(float(np.median(res[:, :, 1].min(axis=1))), 4), "worst_y0": round(float(np.median(res[:, :, 2].min(axis=1))), 4),
                    "ok_share": round(float(ok.mean()), 4)}

        rows = [row("other_sites", 0, np.array([[shares(j, *pooled[j]) for j in range(J)]])),
                row("highest_site", 0, np.array([[shares(j, max(own[i][0] for i in range(J) if i != j), min(own[i][1] for i in range(J) if i != j))
                                                  for j in range(J)]]))]
        for method in SITE_METHODS[2:]:
            passes = {}
            for n, dr in draws.items():
                res = np.empty((len(dr), J, len(cols)))
                for d, picks in enumerate(dr):
                    for j, k in enumerate(picks):
                        if method == "local":
                            t = _z_thresholds(z[k], yv[k], alpha)
                        else:
                            s = centre[j] + intercept_update_fit(yv[k], at_centre[j][k], prior_sd=prior[j])
                            t = (pooled_moved[j][0] - s, pooled_moved[j][1] - s)
                        res[d, j] = shares(j, *t)
                rows.append(row(method, n, res))
                if n != "all":
                    passes[n] = rows[-1]["ok_share"] >= 0.90
            good = None
            for n in reversed(used):
                if not passes[n]:
                    break
                good = n
            smallest_n.setdefault(m, {})[method] = good
        models.append({"model": m, "rows": rows})
    return {"alpha": alpha, "tolerance": tolerance, "sites_judged": f"{J} of {len(names)}", "min_events": min_events, "n_draws": n_draws, "seed": seed,
            "sizes": used, "sizes_skipped": sorted({int(n) for n in sizes} - set(used)),
            "rule": f"both outcomes covered to within {tolerance:g} of {1 - alpha:g} in at least 90% of sites and draws", "smallest_n": smallest_n, "models": models}
