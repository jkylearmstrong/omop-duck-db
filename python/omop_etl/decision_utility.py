"""Does a better AUROC change decisions? Compares models on who gets flagged, on net benefit, by seed and by patient group (experimental).

Everything here works on probabilities that already exist; nothing is fitted. Three reports, all aggregate and without a site label:

* :func:`decision_utility_report` - sensitivity, PPV and readmissions caught when the riskiest share of the stays is flagged, the decision curve,
  and how far two models flag the same stays. Pooled, or site by site with every site flagging its own riskiest share and counting the same.
* :func:`seed_spread_report` - the AUROC gain of each single seed, and an interval that covers the seeds as well as the stays.
* :func:`group_calibration_report` - observed / expected per patient group, before and after each site's overall level is corrected.
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

import numpy as np
import pandas as pd

__all__ = ["decision_utility_report", "seed_spread_report", "group_calibration_report", "one_hot_labels"]

SHARES = (0.05, 0.10, 0.20)
MIN_CELL = 11


def _inputs(y: Any, probs: Mapping[str, Any]) -> tuple[np.ndarray, dict[str, np.ndarray]]:
    yv = np.asarray(y).astype(int)
    pv = {str(m): np.asarray(p, dtype="float64") for m, p in probs.items()}
    if not np.isin(yv, (0, 1)).all():
        raise ValueError("outcomes must be 0 or 1.")
    for m, p in pv.items():
        if p.shape != yv.shape or not np.isfinite(p).all() or (p < 0).any() or (p > 1).any():
            raise ValueError(f"{m}: one probability per stay is needed.")
    return yv, pv


def _order(p: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    """Riskiest first; ties in random order, so that the row order (which follows the sites) decides nothing."""
    return np.lexsort((rng.random(len(p)), -p))


def _span(v: Any, digits: int) -> list[float]:
    return [round(float(x), digits) for x in np.percentile(np.asarray(v, dtype="float64"), [2.5, 97.5])]


def _enough(y: np.ndarray, k: int) -> bool:
    return min(int(y.sum()), int((1 - y).sum())) >= k


def decision_utility_report(y: Any, probs: Mapping[str, Any], contrasts: Sequence[tuple[str, str]], *, sites: Any = None, shares: Sequence[float] = SHARES,
                            thresholds: Sequence[float] = (0.10, 0.15, 0.20), curve: Sequence[float] = tuple(np.round(np.arange(0.05, 0.305, 0.01), 2)),
                            rule_share: float = 0.10, min_ppv_gain: float = 0.01, min_events: int = 30, n_boot: int = 1000, seed: int = 0) -> dict[str, Any]:
    """Flagging and net benefit of each model, and paired differences for ``contrasts`` (``(new, reference)`` pairs).

    With ``sites`` every site flags its own riskiest share and all values are plain means over the sites; sites with fewer than ``min_events``
    readmitted or other stays are left out and counted. Without ``sites`` the stays are one group. Intervals resample stays (within each site), so
    they do not cover the choice of sites.

    * ``capacity``: per model and share, ``sensitivity``, ``ppv`` and ``caught_per_1000`` (readmitted stays flagged per 1,000 stays).
    * ``curve``: net benefit per 1,000 stays by risk threshold, with flagging everyone (``all``); flagging nobody is 0. It uses the risks as they
      are, so poor calibration costs net benefit here and not in ``capacity``.
    * ``contrasts``: differences new - reference. ``both_flagged`` is the share of the new model's flagged stays that the reference flags too;
      ``rate_only_new`` / ``rate_only_reference`` are the readmission rates of the stays only one of them flags (``None`` when that rests on
      fewer than 11 readmitted or other stays). At a fixed share the net benefit difference at threshold t is the difference in readmissions caught
      divided by (1 - t), so the two always agree on the better model.
    * ``changes_decisions``: at ``rule_share``, the PPV difference is at least ``min_ppv_gain`` and its interval is above 0."""
    yv, pv = _inputs(y, probs)
    pairs = [(str(a), str(b)) for a, b in contrasts]
    if any(m not in pv for pair in pairs for m in pair):
        raise ValueError("a contrast names a model without probabilities.")
    shares = sorted({float(s) for s in shares} | {float(rule_share)})
    if not all(0 < s < 1 for s in shares) or not all(0 < t < 1 for t in (*thresholds, *curve)):
        raise ValueError("shares and thresholds must be between 0 and 1.")
    lab = np.zeros(len(yv), dtype=int) if sites is None else np.unique(np.asarray(sites).astype(str), return_inverse=True)[1]
    if lab.shape != yv.shape:
        raise ValueError("sites needs one value per stay.")
    masks = [np.flatnonzero(lab == s) for s in np.unique(lab)]
    judged = [k for k in masks if _enough(yv[k], min_events)]
    if not judged:
        raise ValueError(f"no site has {min_events} events and non-events.")
    rng = np.random.default_rng(seed)
    grid = sorted({float(t) for t in (*thresholds, *curve)})
    odds = np.array([t / (1 - t) for t in grid])
    ready = []  # per site: outcomes, and per model the order, the sorted outcomes and how many stays reach each threshold
    for k in judged:
        per = {}
        for m, p in pv.items():
            o = _order(p[k], rng)
            per[m] = (o, yv[k][o].astype("float64"), np.searchsorted(-p[k][o], -np.array(grid), side="right"))
        ready.append((len(k), float(yv[k].sum()), per))

    def stats(weights: list[np.ndarray] | None) -> dict[str, np.ndarray]:
        """Per model: caught per stay, sensitivity and PPV by share, then net benefit by threshold; means over the sites."""
        out = {m: np.zeros(3 * len(shares) + len(grid)) for m in pv}
        for j, (n, _, per) in enumerate(ready):
            for m, (o, ys, reach) in per.items():
                w = np.ones(n) if weights is None else weights[j][o]
                c, tp = np.r_[0.0, np.cumsum(w)], np.r_[0.0, np.cumsum(w * ys)]
                size = np.array([max(1, round(s * n)) for s in shares], dtype="float64")
                i = np.minimum(np.searchsorted(c, size, side="left"), n)  # the stay at which the share is full may count in part
                hit = tp[i - 1] + ys[i - 1] * (size - c[i - 1])
                nb = tp[reach] / n - (c[reach] - tp[reach]) / n * odds
                out[m] += np.concatenate([hit / n, hit / max(tp[-1], 1e-12), hit / size, nb]) / len(ready)
        return out

    S, point = len(shares), stats(None)
    draws = {pair: np.empty((n_boot, 3 * S + len(grid))) for pair in pairs}
    for b in range(n_boot):
        st = stats([np.bincount(rng.integers(0, n, n), minlength=n).astype("float64") for n, _, _ in ready])
        for pair in pairs:
            draws[pair][b] = st[pair[0]] - st[pair[1]]

    capacity = [{"model": m, "share": s, "sensitivity": round(float(v[S + i]), 4), "ppv": round(float(v[2 * S + i]), 4), "caught_per_1000": round(1000 * float(v[i]), 2)}
                for m, v in point.items() for i, s in enumerate(shares)]
    prev = float(np.mean([e / n for n, e, _ in ready]))
    at = {t: 3 * S + i for i, t in enumerate(grid)}
    curve_rows = [{"threshold": float(t), "all": round(1000 * (prev - (1 - prev) * float(t) / (1 - float(t))), 2),
                   **{m: round(1000 * float(v[at[float(t)]]), 2) for m, v in point.items()}} for t in curve]

    rows = []
    for new, ref in pairs:
        d, D = point[new] - point[ref], draws[(new, ref)]
        cap = []
        for i, s in enumerate(shares):
            only_new, only_ref, both, flagged = [], [], 0, 0
            for (n, _, per) in ready:
                size = max(1, round(s * n))
                f1, f0 = np.zeros(n, dtype=bool), np.zeros(n, dtype=bool)
                f1[per[new][0][:size]], f0[per[ref][0][:size]] = True, True
                ys = np.empty(n)
                ys[per[new][0]] = per[new][1]
                only_new.append(ys[f1 & ~f0])
                only_ref.append(ys[f0 & ~f1])
                both, flagged = both + int((f1 & f0).sum()), flagged + size
            a, r = np.concatenate(only_new), np.concatenate(only_ref)
            show = all(_enough(v, MIN_CELL) for v in (a, r))
            row = {"share": s, "both_flagged": round(both / flagged, 3), "rate_only_new": round(float(a.mean()), 3) if show else None,
                   "rate_only_reference": round(float(r.mean()), 3) if show else None, "caught_per_1000": round(1000 * float(d[i]), 2),
                   "sensitivity": round(float(d[S + i]), 4), "ppv": round(float(d[2 * S + i]), 4)}
            if n_boot:
                row.update({"caught_per_1000_ci": _span(1000 * D[:, i], 2), "sensitivity_ci": _span(D[:, S + i], 4), "ppv_ci": _span(D[:, 2 * S + i], 4)})
            cap.append(row)
        nb = [{"threshold": float(t), "net_benefit_per_1000": round(1000 * float(d[at[float(t)]]), 2),
               **({"ci": _span(1000 * D[:, at[float(t)]], 2)} if n_boot else {})} for t in thresholds]
        main = cap[shares.index(float(rule_share))]
        rows.append({"new": new, "reference": ref, "capacity": cap, "net_benefit": nb,
                     "changes_decisions": bool(main["ppv"] >= min_ppv_gain and main["ppv_ci"][0] > 0) if n_boot else None})
    return {"flagged": "over all stays" if sites is None else "within each site, sites count the same", "sites_judged": None if sites is None else f"{len(judged)} of {len(masks)}",
            "event_rate": round(prev, 4), "n_boot": n_boot, "seed": seed, "rule": f"PPV at the top {rule_share:.0%} better by at least {min_ppv_gain:.2f}, with its 95% interval above 0",
            "capacity": capacity, "curve": curve_rows, "contrasts": rows}


def seed_spread_report(y: Any, reference: Any, seeds: Mapping[str, Sequence[Any]], contrasts: Sequence[tuple[str, str]], *, reference_name: str = "champion",
                       share: float = 0.10, n_boot: int = 1000, seed: int = 0) -> dict[str, Any]:
    """How much of a gain depends on the random seeds. ``seeds`` maps a model to its probabilities per seed (the same number for each model);
    ``contrasts`` are ``(new, reference)`` pairs of those models or ``reference_name``, a model with one set of probabilities.

    Per pair, on AUROC: ``gain`` (each side averaged over its seeds), ``stay_ci`` (stays resampled, seeds fixed: the interval reported so far),
    ``seed_se`` (jackknife over the seeds: the standard error of the averaged gain if other seeds had been drawn), ``both_ci`` (stays and seeds) and the
    single-seed gains (``single_mean``, ``single_sd``, ``single_range``). ``ppv_range`` is the PPV difference of single seeds at the top ``share``.
    The seeds change how a model is fitted, not which stays it is fitted on, and the reference is one fit."""
    from omop_etl.challenger import _weighted_auroc

    yv, _ = _inputs(y, {reference_name: reference})
    sets = {str(m): np.vstack([_inputs(yv, {str(m): p})[1][str(m)] for p in ps]) for m, ps in seeds.items()}
    K = {len(v) for v in sets.values()}
    if len(K) != 1 or min(K) < 3:
        raise ValueError("every model needs the same number of seeds, at least three.")
    k = K.pop()
    ref = np.asarray(reference, dtype="float64")
    sets[reference_name] = np.repeat(ref[None, :], k, axis=0)
    one = np.ones(len(yv))

    def auc(p: np.ndarray, w: np.ndarray = one) -> float:
        return _weighted_auroc(yv, np.unique(p, return_inverse=True)[1], w)

    full = {m: auc(v.mean(axis=0)) for m, v in sets.items()}
    single = {m: np.array([auc(p) for p in v]) if m != reference_name else np.full(k, full[m]) for m, v in sets.items()}
    left = {m: np.array([auc(np.delete(v, i, axis=0).mean(axis=0)) for i in range(k)]) if m != reference_name else np.full(k, full[m]) for m, v in sets.items()}
    size = max(1, round(share * len(yv)))
    rng = np.random.default_rng(seed)
    ppv = {m: np.array([yv[_order(p, rng)[:size]].mean() for p in v]) if m != reference_name else np.full(k, yv[_order(ref, rng)[:size]].mean()) for m, v in sets.items()}
    ties = {m: np.unique(v.mean(axis=0), return_inverse=True)[1] for m, v in sets.items()}
    boot = {m: np.empty(n_boot) for m in sets}
    for b in range(n_boot):
        w = np.bincount(rng.integers(0, len(yv), len(yv)), minlength=len(yv)).astype("float64")
        for m, t in ties.items():
            boot[m][b] = _weighted_auroc(yv, t, w)
    rows = []
    for new, old in [(str(a), str(b)) for a, b in contrasts]:
        gain, lo = full[new] - full[old], left[new] - left[old]
        s, p = single[new] - single[old], ppv[new] - ppv[old]
        d = boot[new] - boot[old]
        se = float(np.sqrt((k - 1) / k * ((lo - lo.mean()) ** 2).sum()))
        tot = float(np.hypot(d.std(ddof=1), se))
        rows.append({"new": new, "reference": old, "gain": round(gain, 4), "stay_ci": _span(d, 4), "stay_se": round(float(d.std(ddof=1)), 5), "seed_se": round(se, 5),
                     "both_ci": [round(gain - 1.96 * tot, 4), round(gain + 1.96 * tot, 4)], "single_mean": round(float(s.mean()), 4),
                     "single_sd": round(float(s.std(ddof=1)), 5), "single_range": [round(float(s.min()), 4), round(float(s.max()), 4)],
                     "ppv_range": [round(float(p.min()), 4), round(float(p.max()), 4)]})
    return {"n_seeds": k, "n_boot": n_boot, "share": share, "auroc": {m: round(v, 4) for m, v in full.items()}, "contrasts": rows}


def one_hot_labels(df: pd.DataFrame, prefix: str, *, exclude: Sequence[str] = ()) -> pd.Series | None:
    """One label per row from the one-hot columns ``<prefix>_*`` of :func:`omop_etl.encounter_fields.encode_encounter_fields`: the column's suffix,
    ``missing`` (also when the row is in no encounter table), or ``other`` when no column is set. ``None`` without such columns."""
    cols = [c for c in df.columns if str(c).startswith(f"{prefix}_") and c not in set(exclude)]
    if not cols:
        return None
    A = df[cols].to_numpy("float64")
    if (np.nansum(A > 0, axis=1) > 1).any():
        raise ValueError(f"{prefix}: a row has more than one category.")
    names = np.array([str(c)[len(prefix) + 1:] for c in cols], dtype=object)
    out = np.where((A > 0).any(axis=1), names[np.argmax(np.nan_to_num(A), axis=1)], "other")
    return pd.Series(np.where(np.isnan(A).all(axis=1), "missing", out), index=df.index)


def group_calibration_report(y: Any, sites: Any, probs: Mapping[str, Any], groups: Mapping[str, Any], *, min_events: int = 30, one_site_share: float = 0.9,
                             band: tuple[float, float] = (0.8, 1.25), n_boot: int = 1000, seed: int = 0) -> dict[str, Any]:
    """Calibration per patient group. ``groups`` maps a name (``sex``) to one label per stay.

    Per group and model: ``oe`` (observed / expected), ``oe_level_corrected`` (the same after each site's risks are multiplied by that site's own
    observed / expected, so what is left is not the site's overall level but the group), both with 95% intervals (stays resampled within
    each site), ``slope`` and ``auroc``. ``share`` is the group's rounded share of the stays. Groups with fewer than ``min_events`` readmitted or other
    stays are hidden, and so are groups with at least ``one_site_share`` of their readmitted stays at one site, whose value would describe that site; only
    their number is given. ``outside_band``: groups whose level-corrected O/E is outside ``band``. With many groups, about one interval in
    twenty misses 1 by chance."""
    from omop_etl.challenger import _weighted_auroc
    from omop_etl.telemetry import calibration_fit

    yv, pv = _inputs(y, probs)
    st = np.unique(np.asarray(sites).astype(str), return_inverse=True)[1]
    J = int(st.max()) + 1
    if st.shape != yv.shape:
        raise ValueError("sites needs one value per stay.")
    kept, codes, hidden = {}, {}, {}
    for name, labels in groups.items():
        lab = np.asarray(labels).astype(str)
        if lab.shape != yv.shape:
            raise ValueError(f"{name}: one label per stay is needed.")
        values = sorted(np.unique(lab))
        ok = []
        small = single = 0
        for g in values:
            k = lab == g
            if not _enough(yv[k], min_events):
                small += 1
            elif np.bincount(st[k], yv[k], J).max() >= one_site_share * yv[k].sum():
                single += 1
            else:
                ok.append(g)
        kept[str(name)] = ok
        hidden[str(name)] = {"too_few": small, "mostly_one_site": single}
        codes[str(name)] = np.select([lab == g for g in ok], range(len(ok)), default=len(ok)) if ok else np.zeros(len(lab), dtype=int)

    def ratios(w: np.ndarray) -> dict[tuple[str, str], np.ndarray]:
        out = {}
        for m, p in pv.items():
            level = np.bincount(st, w * yv, J) / np.maximum(np.bincount(st, w * p, J), 1e-12)
            for name, code in codes.items():
                G = len(kept[name]) + 1
                obs = np.bincount(code, w * yv, G)
                exp = np.bincount(code * J + st, w * p, G * J).reshape(G, J)
                with np.errstate(divide="ignore", invalid="ignore"):
                    out[(name, m)] = np.vstack([obs / exp.sum(axis=1), obs / (exp * level).sum(axis=1)])[:, : G - 1]
        return out

    point = ratios(np.ones(len(yv)))
    by_site = [np.flatnonzero(st == s) for s in range(J)]
    rng = np.random.default_rng(seed)
    draws: dict[tuple[str, str], list[np.ndarray]] = {k: [] for k in point}
    for _ in range(n_boot):
        w = np.bincount(np.concatenate([k[rng.integers(0, len(k), len(k))] for k in by_site]), minlength=len(yv)).astype("float64")
        for key, v in ratios(w).items():
            draws[key].append(v)
    rows, outside = [], []
    for name, ok in kept.items():
        for i, g in enumerate(ok):
            k = codes[name] == i
            for m, p in pv.items():
                r = point[(name, m)][:, i]
                row = {"by": name, "group": g, "share": round(float(k.mean()), 2), "model": m, "oe": round(float(r[0]), 3), "oe_level_corrected": round(float(r[1]), 3),
                       "slope": round(float(calibration_fit(yv[k], p[k])["slope"] or np.nan), 3),
                       "auroc": round(_weighted_auroc(yv[k], np.unique(p[k], return_inverse=True)[1], np.ones(int(k.sum()))), 3)}
                if n_boot:
                    D = np.stack(draws[(name, m)])
                    row.update({"oe_ci": _span(D[:, 0, i], 3), "oe_level_corrected_ci": _span(D[:, 1, i], 3)})
                rows.append(row)
                if not band[0] <= r[1] <= band[1]:
                    outside.append({"model": m, "by": name, "group": g})
    return {"min_events": min_events, "band": list(band), "n_boot": n_boot, "hidden": hidden, "groups": rows, "outside_band": outside}
