"""What a site that the model never saw has to do before it uses the risks: recalibration on a few local stays (experimental).

:func:`local_update_report` takes the leave-one-site-out probabilities of :func:`omop_etl.challenger.fit_site_left_out` (each stay scored by a
model fitted without its site). At every site it draws ``n`` local stays with known outcomes from an early window, fits a small update on them,
applies it to that site's later stays, and repeats the draw many times. Nothing is refitted.

Updates (``logit(p') = a + b * logit(p)``):

* ``intercept``        - ``b = 1``, ``a`` by maximum likelihood. Moves the overall level only.
* ``intercept_shrunk`` - the same with ``a`` pulled towards 0 by a normal prior. Its spread is the root mean square of the *other* sites'
  shifts, so nothing about the site itself is used beyond its ``n`` stays.
* ``platt``            - ``a`` and ``b`` by maximum likelihood (:func:`omop_etl.transport.platt_scaling_fit`).

The report is aggregate and has no site label.
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

import numpy as np

__all__ = ["UPDATES", "intercept_update_fit", "local_update_report"]

UPDATES = ("intercept", "intercept_shrunk", "platt")
#: spread of the prior of ``intercept_shrunk`` is never below this (log odds), so that near-identical other sites do not switch the update off
MIN_PRIOR_SD = 0.05


def intercept_update_fit(y: Any, p: Any, *, prior_sd: float | None = None) -> float | None:
    """The shift ``a`` of ``logit(p') = a + logit(p)`` by maximum likelihood, or with a ``Normal(0, prior_sd)`` prior on ``a``. ``None`` when
    there is no prior and all outcomes are the same (no finite estimate)."""
    from omop_etl.transport import _binary, _expit, _logit, _prob

    yv, z = _binary(y), _logit(_prob(p))
    if len(yv) != len(z):
        raise ValueError("y and p must have the same length.")
    if prior_sd is None and yv.min() == yv.max():
        return None
    if prior_sd is not None and not prior_sd > 0:
        raise ValueError("prior_sd must be positive.")
    pen = 0.0 if prior_sd is None else 1.0 / prior_sd ** 2
    a = 0.0
    for _ in range(100):
        mu = _expit(a + z)
        step = float(((yv - mu).sum() - pen * a) / ((mu * (1 - mu)).sum() + pen))
        a += float(np.clip(step, -1.0, 1.0))  # bounded, so a rare-event draw cannot overshoot
        if abs(step) < 1e-9:
            break
    return a


def _span(v: Any, digits: int = 3) -> list[float]:
    return [round(float(x), digits) for x in np.percentile(np.asarray(v, dtype="float64"), [2.5, 97.5])]


def local_update_report(y: Any, sites: Any, probs: Mapping[str, Any], local: Any, later: Any, *, sizes: Sequence[int] = (50, 100, 200, 500, 1000, 2000),
                        n_draws: int = 1000, min_events: int = 30, oe_band: tuple[float, float] = (0.8, 1.25), seed: int = 0) -> dict[str, Any]:
    """Observed / expected (O/E), calibration slope and AUROC at left-out sites, before and after an update on ``n`` local stays.

    ``probs`` maps a model name to leave-one-site-out probabilities; ``local`` and ``later`` are row masks: updates are fitted on draws from
    ``local`` and judged on ``later``, always the same later stays. ``n`` stays are drawn with replacement, separately at each site and with the
    same draw for every model and update. Sites with fewer than ``min_events`` readmitted or non-readmitted stays on either side are left out and
    counted. A size above the smallest site's number of ``local`` stays is skipped. ``"all"`` rows fit once on every local stay: what is left there is
    change over time, not too few stays.

    Per model, ``"before"`` and one ``"after"`` row per update and size. Every ``_ci`` is the middle 95% of the draws: it covers which local stays
    a site happens to have, not the later stays and not the choice of sites.

    * ``oe_range``: lowest and highest site O/E (``after``: median over the draws of each).
    * ``range_removed``: 1 - (width of the O/E range after / before), on the log scale. Negative: the update widened the range.
    * ``site_oe_ci``: middle 95% of O/E over all sites and draws, what a single site can expect.
    * ``in_band_share``: share of sites and draws with O/E inside ``oe_band``; ``worse_share``: share of draws whose mean absolute log O/E over the
      sites is larger than with no update.
    * ``slope``: median site slope; ``slope_ci``; ``mean_auroc`` and ``mean_auroc_ci``: over draws, of the mean site AUROC. A shift, or a positive slope,
      cannot change a site's AUROC; a negative fitted slope reverses the ranking (``reversed_share``).
    * ``brier_change``: mean over sites, after - before (below 0 is better). ``no_fit_share``: draws with one outcome only, where the site keeps
      the unchanged risks.

    ``"smallest_n"`` gives, per model and update, the smallest size from which on every size has ``worse_share <= 0.05`` and
    ``in_band_share >= 0.90``, or ``None``."""
    from omop_etl.challenger import _weighted_auroc
    from omop_etl.telemetry import calibration_fit
    from omop_etl.transport import _expit, _logit, platt_scaling_fit

    yv, lab = np.asarray(y).astype(int), np.asarray(sites).astype(str)
    lo_m, la_m = np.asarray(local, dtype=bool), np.asarray(later, dtype=bool)
    pv = {str(m): np.asarray(p, dtype="float64") for m, p in probs.items()}
    if not pv or lab.shape != yv.shape or lo_m.shape != yv.shape or la_m.shape != yv.shape:
        raise ValueError("y, sites, local, later and every model's probabilities need one value per stay.")
    for m, p in pv.items():
        if p.shape != yv.shape or not np.isfinite(p).all() or (p < 0).any() or (p > 1).any():
            raise ValueError(f"{m}: one probability per stay is needed.")
    if (lo_m & la_m).any():
        raise ValueError("a stay cannot be both local (used for the update) and later (used to judge it).")
    if n_draws < 1 or any(int(n) < 1 for n in sizes):
        raise ValueError("n_draws and every size must be at least 1.")
    names = np.unique(lab)

    def enough(k: np.ndarray) -> bool:
        return min(int(yv[k].sum()), int((1 - yv[k]).sum())) >= min_events

    judged = [(np.flatnonzero(lo_m & (lab == s)), np.flatnonzero(la_m & (lab == s))) for s in names]
    judged = [(a, b) for a, b in judged if enough(a) and enough(b)]
    J = len(judged)
    if J < 3:
        raise ValueError(f"fewer than three sites have {min_events} events and non-events in both periods.")
    smallest = min(len(a) for a, _ in judged)
    used = sorted({int(n) for n in sizes if int(n) <= smallest})
    skipped = sorted({int(n) for n in sizes} - set(used))

    z = {m: _logit(p) for m, p in pv.items()}
    obs = np.array([yv[b].mean() for _, b in judged])
    base: dict[str, dict[str, np.ndarray]] = {}
    for m, p in pv.items():
        shifts = np.array([intercept_update_fit(yv[a], p[a]) for a, _ in judged], dtype="float64")
        base[m] = {
            "oe": obs / np.array([p[b].mean() for _, b in judged]),
            "slope": np.array([calibration_fit(yv[b], p[b])["slope"] for _, b in judged], dtype="float64"),
            "auroc": np.array([_weighted_auroc(yv[b], np.unique(p[b], return_inverse=True)[1], np.ones(len(b))) for _, b in judged]),
            "brier": np.array([np.mean((p[b] - yv[b]) ** 2) for _, b in judged]),
            "prior_sd": np.array([max(MIN_PRIOR_SD, float(np.sqrt(np.mean(np.delete(shifts, j) ** 2)))) for j in range(J)])}

    def fit(m: str, update: str, j: int, rows: np.ndarray) -> tuple[float, float, bool]:
        """(a, b, fitted)"""
        if update == "intercept_shrunk":
            return float(intercept_update_fit(yv[rows], pv[m][rows], prior_sd=float(base[m]["prior_sd"][j]))), 1.0, True
        if yv[rows].min() == yv[rows].max():
            return 0.0, 1.0, False
        if update == "intercept":
            return float(intercept_update_fit(yv[rows], pv[m][rows])), 1.0, True
        f = platt_scaling_fit(yv[rows], pv[m][rows])
        return (f["intercept"], f["slope"], True) if np.isfinite([f["intercept"], f["slope"]]).all() else (0.0, 1.0, False)

    rng = np.random.default_rng(seed)
    results: dict[tuple[str, str, Any], dict[str, np.ndarray]] = {}
    for n in [*used, "all"]:
        B = 1 if n == "all" else n_draws
        res = {(m, u): {k: np.empty((B, J)) for k in ("oe", "slope", "auroc", "brier", "fitted")} for m in pv for u in UPDATES}
        for d in range(B):
            for j, (a, b) in enumerate(judged):
                rows = a if n == "all" else a[rng.integers(0, len(a), n)]
                for (m, u), r in res.items():
                    c0, c1, ok = fit(m, u, j, rows)
                    q = _expit(c0 + c1 * z[m][b])
                    auc = base[m]["auroc"][j]
                    r["oe"][d, j] = obs[j] / q.mean()
                    r["slope"][d, j] = base[m]["slope"][j] / c1 if abs(c1) > 1e-6 else np.inf  # the slope of a + b*logit(p) is the slope of p over b
                    r["auroc"][d, j] = auc if c1 > 0 else 1.0 - auc if c1 < 0 else 0.5
                    r["brier"][d, j] = np.mean((q - yv[b]) ** 2)
                    r["fitted"][d, j] = ok
        results.update({(m, u, n): r for (m, u), r in res.items()})

    models, smallest_n = [], {}
    for m in pv:
        b0 = base[m]
        log0 = np.log(b0["oe"])
        width0 = float(np.ptp(log0))
        after = []
        for u in UPDATES:
            meets = {}
            for n in [*used, "all"]:
                r = results[(m, u, n)]
                lg = np.log(r["oe"])
                removed = 1.0 - np.ptp(lg, axis=1) / width0 if width0 > 0 else np.zeros(len(lg))
                worse = np.abs(lg).mean(axis=1) > np.abs(log0).mean()
                band = (r["oe"] >= oe_band[0]) & (r["oe"] <= oe_band[1])
                row: dict[str, Any] = {
                    "update": u, "n": n, "oe_range": [round(float(np.median(r["oe"].min(axis=1))), 3), round(float(np.median(r["oe"].max(axis=1))), 3)],
                    "range_removed": round(float(np.median(removed)), 3), "in_band_share": round(float(band.mean()), 3),
                    "worse_share": round(float(worse.mean()), 3), "slope": round(float(np.median(r["slope"])), 3),
                    "mean_auroc": round(float(r["auroc"].mean()), 4), "reversed_share": round(float((r["auroc"] != b0["auroc"]).mean()), 4),
                    "brier_change": round(float((r["brier"] - b0["brier"]).mean()), 5), "no_fit_share": round(float(1 - r["fitted"].mean()), 4)}
                if n != "all":  # one fit has no spread over draws
                    row.update({"range_removed_ci": _span(removed), "site_oe_ci": _span(r["oe"]), "slope_ci": _span(r["slope"]),
                                "mean_auroc_ci": _span(r["auroc"].mean(axis=1), 4)})
                    meets[n] = worse.mean() <= 0.05 and band.mean() >= 0.90
                after.append(row)
            good = None
            for n in reversed(used):
                if not meets[n]:
                    break
                good = n
            smallest_n.setdefault(m, {})[u] = good
        models.append({"model": m, "before": {
            "oe_range": [round(float(b0["oe"].min()), 3), round(float(b0["oe"].max()), 3)],
            "in_band_share": round(float(((b0["oe"] >= oe_band[0]) & (b0["oe"] <= oe_band[1])).mean()), 3),
            "slope": round(float(np.median(b0["slope"])), 3), "slope_range": [round(float(b0["slope"].min()), 3), round(float(b0["slope"].max()), 3)],
            "mean_auroc": round(float(b0["auroc"].mean()), 4)}, "after": after})
    return {"sites_judged": f"{J} of {len(names)}", "min_events": min_events, "n_draws": n_draws, "seed": seed, "oe_band": list(oe_band),
            "sizes": used, "sizes_skipped": skipped, "rule": "worse_share <= 0.05 and in_band_share >= 0.90, at this size and every larger one",
            "smallest_n": smallest_n, "models": models}
