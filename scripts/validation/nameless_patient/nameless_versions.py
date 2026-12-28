#!/usr/bin/env python3
"""Nameless-patient tests, options b and c: what is lost, and who could still be found, when a stay is anonymized or replaced by a synthetic twin.

    python nameless_versions.py --made-up 20000 --out <summary.md>

This version runs on made-up stays only; reading the study's stays is a later step with its own go.

Price of privacy = AUROC on the full record minus AUROC on the nameless version, same stays, same kind of model (XGBoost). The earliest 85% of
the stays fit, the next 7.5% judge, and the last 7.5% are never read.

b. Anonymized features, three levels from fine to coarse. The model is refitted on each. A stay whose age band, sex, length of stay and earlier
   stays (what an outsider could know) are shared by fewer than 11 judging stays is withheld. The share of stays that are alone or nearly alone on
   all fields together is shown as well.
c. Synthetic twin: the average of the 11 most similar earlier patients, never the patient's own stays, from inputs only. The full-record model
   scores the twin. Two attacks: is the real stay among the 11 judging stays closest to its twin (more than 5% of the time: the twin is patient
   data), and can one tell which earlier patients were blended (AUROC of the distance to the closest twin; 0.5 is chance)?

Only totals are printed.
"""
from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import pandas as pd

K = 11
LINK_LIMIT, GROUP_LIMIT = 0.05, 0.99
LABS = {"potassium": (3.5, 5.1), "creatinine": (0.6, 1.3), "hemoglobin": (12.0, 17.0), "sodium": (135, 145), "glucose": (70, 180)}
QUASI = ["age", "sex", "stay", "prior"]
LEVELS = ("fine", "medium", "coarse")


def made_up_stays(n: int, seed: int = 1) -> tuple[pd.DataFrame, np.ndarray, np.ndarray]:
    """Inputs, outcomes and patient numbers of ``n`` made-up stays in order of admission. About one in ten is readmitted."""
    r = np.random.default_rng(seed)
    patient = r.integers(0, int(n * 0.8), n)
    frail = r.normal(size=int(n * 0.8))[patient]
    X = pd.DataFrame({"age": np.clip(62 + 12 * r.normal(size=n) + 4 * frail, 18, 99).round(), "female": r.integers(0, 2, n).astype(float),
                      "los": 1 + r.poisson(np.exp(1.1 + 0.25 * frail)), "prior_stays": r.poisson(np.exp(-0.9 + 0.7 * frail)).astype(float)})
    for (lab, (lo, hi)), push in zip(LABS.items(), (0.2, 0.5, -0.5, -0.3, 0.2)):
        v = (lo + hi) / 2 + (hi - lo) * (0.55 * r.normal(size=n) + push * frail)
        X[lab] = np.where(r.random(n) < 0.12, np.nan, np.maximum(v, 0.2 * lo))
    for j, base in enumerate((-0.4, -1.0, -1.4, -2.0, -2.6, -3.2, -4.2, -5.0)):
        X[f"dx_{j + 1}"] = (r.random(n) < 1 / (1 + np.exp(-(base + 0.5 * frail)))).astype(float)
    z = -2.8 + 0.45 * np.minimum(X["prior_stays"], 5) + 0.05 * X["los"] - 0.12 * (X["hemoglobin"].fillna(13) - 13) + 0.25 * X["dx_2"] + 0.4 * X["dx_4"]
    return X, (r.random(n) < 1 / (1 + np.exp(-z))).astype(int).to_numpy(), patient


def generalize(X: pd.DataFrame, level: str, common: pd.Series) -> pd.DataFrame:
    """The anonymized version, as whole numbers that stand for groups. ``common``: how frequent each diagnosis is among the fitting stays."""
    if level not in LEVELS:
        raise ValueError(f"level must be one of {', '.join(LEVELS)}")
    i = LEVELS.index(level)
    band = lambda v, edges: np.digitize(v.to_numpy(float), edges)  # noqa: E731
    out = pd.DataFrame({"age": band(X["age"], ([30, 40, 50, 60, 70, 80, 90], [45, 65, 80], [65])[i]), "sex": X["female"].to_numpy(int),
                        "stay": band(X["los"], ([2, 4, 7, 14], [4, 8], [4])[i]), "prior": band(X["prior_stays"], ([1, 2, 3], [1], [1])[i])}, index=X.index)
    state = pd.DataFrame({k: np.select([X[k].isna(), X[k] < lo, X[k] > hi], [3, 1, 2], 0) for k, (lo, hi) in LABS.items()}, index=X.index)  # 0 normal, 3 missing
    dx = [c for c in X if c.startswith("dx_") and common[c] >= (0.01, 0.05, 0)[i]]
    if level == "coarse":
        out["abnormal"] = np.digitize(state.isin([1, 2]).sum(axis=1), [1, 3])
        out["diagnoses"] = np.digitize(X[dx].sum(axis=1), [1, 3])
        return out
    return pd.concat([out, state if level == "fine" else state.replace(2, 1), X[dx].astype(int)], axis=1)


def group_size(G: pd.DataFrame, by: list[str]) -> np.ndarray:
    """For each stay, how many stays share its values."""
    return G.groupby(by)[by[0]].transform("size").to_numpy()


class Space:
    """Puts stays on one scale (that of the fitting stays), so that distances can be compared."""

    def __init__(self, X: pd.DataFrame):
        self.mid, self.sd = X.median(), X.std().replace(0, 1)

    def __call__(self, X: pd.DataFrame) -> np.ndarray:
        gaps = X[list(LABS)].isna().to_numpy(float)
        return np.column_stack([((X.fillna(self.mid) - self.mid) / self.sd).to_numpy(), gaps]).astype(np.float32)


def neighbours(pool: np.ndarray, pool_id: np.ndarray, ask: np.ndarray, ask_id: np.ndarray, k: int, chunk: int = 512) -> np.ndarray:
    """The ``k`` closest rows of ``pool`` for each row of ``ask``: ``k`` different patients, never the asking one."""
    out = np.empty((len(ask), k), int)
    norm = (pool**2).sum(1)
    for s in range(0, len(ask), chunk):
        A = ask[s:s + chunk]
        D = norm - 2 * A @ pool.T
        for j, d in enumerate(D):
            m = min(8 * k, len(d))
            while True:
                near = np.argpartition(d, m - 1)[:m]
                near = near[np.argsort(d[near], kind="stable")]
                near = near[pool_id[near] != ask_id[s + j]]
                near = near[np.sort(np.unique(pool_id[near], return_index=True)[1])]
                if len(near) >= k or m == len(d):
                    break
                m = min(4 * m, len(d))
            if len(near) < k:
                raise ValueError(f"fewer than {k} different patients to blend")
            out[s + j] = near[:k]
    return out


def make_twins(pool: pd.DataFrame, near: np.ndarray) -> pd.DataFrame:
    """Averages of the blended stays; yes/no inputs by majority, a result is missing if it is missing in most of them."""
    out = {}
    for c in pool:
        v = pool[c].to_numpy(float)[near]
        gap = np.isnan(v)
        if set(np.unique(v[~gap])) <= {0.0, 1.0}:
            out[c] = (v.mean(1) > 0.5).astype(float)
        else:
            mean = np.where(gap, 0, v).sum(1) / np.maximum((~gap).sum(1), 1)
            out[c] = np.where(gap.mean(1) > 0.5, np.nan, mean)
    return pd.DataFrame(out)


def linked(twins: np.ndarray, real: np.ndarray, k: int = K, chunk: int = 512) -> float:
    """How often the real stay is among the ``k`` stays closest to its own twin. By chance: ``k / len(real)``."""
    hits, norm = 0, (real**2).sum(1)
    for s in range(0, len(twins), chunk):
        D = norm - 2 * twins[s:s + chunk] @ real.T
        own = D[np.arange(len(D)), np.arange(s, s + len(D))]
        hits += int(((D < own[:, None]).sum(1) < k).sum())  # a tie counts as found
    return hits / len(twins)


def membership(twins: np.ndarray, pool: np.ndarray, near: np.ndarray, rng: np.random.Generator, n: int = 2000) -> float:
    """AUROC of 'closer to some twin' for telling blended from not blended earlier stays."""
    from sklearn.metrics import roc_auc_score

    used = np.zeros(len(pool), bool)
    used[near.ravel()] = True
    if used.all() or not used.any():
        return float("nan")
    pick = np.concatenate([rng.permutation(np.flatnonzero(used == u))[:n] for u in (True, False)])
    d = np.array([((twins - pool[i]) ** 2).sum(1).min() for i in pick])
    return float(roc_auc_score(used[pick], -d))


def fit(X: pd.DataFrame, y: np.ndarray, seed: int = 1):
    from xgboost import XGBClassifier

    return XGBClassifier(n_estimators=250, max_depth=4, learning_rate=0.05, subsample=0.8, colsample_bytree=0.8, tree_method="hist", random_state=seed, n_jobs=4).fit(X, y)


def price(y: np.ndarray, full: np.ndarray, nameless: np.ndarray, rng: np.random.Generator, reps: int = 500) -> tuple[float, float, float, float]:
    """AUROC of the nameless version and the price with a paired 95% interval (stays resampled within each outcome)."""
    from scipy.stats import rankdata

    def auc(t, p):
        n1 = t.sum()
        return (rankdata(p)[t == 1].sum() - n1 * (n1 + 1) / 2) / (n1 * (len(t) - n1))

    groups, d = [np.flatnonzero(y == k) for k in (0, 1)], []
    for _ in range(reps):
        i = np.concatenate([rng.choice(g, len(g)) for g in groups])
        d.append(auc(y[i], full[i]) - auc(y[i], nameless[i]))
    a = auc(y, nameless)
    return a, auc(y, full) - a, *np.percentile(d, [2.5, 97.5])


def compare(X: pd.DataFrame, y: np.ndarray, patient: np.ndarray, seed: int = 1) -> tuple[str, dict]:
    """Rows must be in order of admission."""
    n1, n2 = int(0.85 * len(X)), int(0.925 * len(X))
    A, J, ya, yj = X.iloc[:n1], X.iloc[n1:n2].reset_index(drop=True), y[:n1], y[n1:n2]
    rng = np.random.default_rng(seed)
    model = fit(A, ya)
    full = model.predict_proba(J)[:, 1]
    facts: dict = {"judging": len(J), "full": price(yj, full, full, rng, 1)[0]}
    lines = [f"{len(A):,} stays fit, {len(J):,} judge ({100 * yj.mean():.1f}% readmitted), {len(X) - n2:,} not read. AUROC on the full record {facts['full']:.3f}", "",
             "| Version | AUROC, stays not withheld | Price of privacy (95% interval) | Withheld | In a group under 11, all fields | May it count as anonymous? |", "| --- | --- | --- | --- | --- | --- |"]
    common = A[[c for c in A if c.startswith("dx_")]].mean()
    for level in LEVELS:
        GA, GJ = generalize(A, level, common), generalize(J, level, common)
        keep = group_size(GJ, QUASI) >= K
        rare = float((group_size(GJ, list(GJ)) < K).mean())
        p = fit(GA, ya).predict_proba(GJ)[:, 1]
        a, d, lo, hi = price(yj[keep], full[keep], p[keep], rng)
        ok = keep.mean() >= GROUP_LIMIT and rare <= 1 - GROUP_LIMIT
        facts[level] = {"auroc": a, "price": d, "withheld": 1 - keep.mean(), "rare": rare, "ok": bool(ok)}
        lines.append(f"| Anonymized, {level} | {a:.3f} | {d:+.3f} ({lo:+.3f} to {hi:+.3f}) | {100 * (1 - keep.mean()):.1f}% | {100 * rare:.1f}% | {'passes' if ok else 'no'} |")
    space = Space(A)
    SA, SJ = space(A), space(J)
    near = neighbours(SA, patient[:n1], SJ, patient[n1:n2], K)
    twins = make_twins(A, near)
    ST = space(twins)
    a, d, lo, hi = price(yj, full, model.predict_proba(twins[A.columns])[:, 1], rng)
    link, member = linked(ST, SJ), membership(ST, SA, near, rng)
    facts["twin"] = {"auroc": a, "price": d, "linked": link, "membership": member, "ok": link <= LINK_LIMIT}
    lines += [f"| Synthetic twin | {a:.3f} | {d:+.3f} ({lo:+.3f} to {hi:+.3f}) | none | does not apply | {'passes' if link <= LINK_LIMIT else 'no'} |", "",
              f"Twin, linkage: the real stay is among the 11 closest to its twin in {100 * link:.1f}% of cases (chance {100 * K / len(J):.1f}%, limit {100 * LINK_LIMIT:.0f}%).",
              f"Twin, membership: AUROC {member:.2f} for telling which earlier stays were blended (0.5 is chance).",
              "The price is measured on the stays that are not withheld; those left out are often the unusual ones, so read it together with the share withheld.",
              "Passing means passing these checks. It is not a finding that the data are de-identified."]
    return "\n".join(lines), facts


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--made-up", type=int, required=True, metavar="N", help="number of made-up stays (at least 5,000)")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--out", type=Path, help="also write the summary here")
    a = ap.parse_args(argv)
    if a.made_up < 5000:
        ap.error("--made-up needs at least 5,000 stays")
    text, _ = compare(*made_up_stays(a.made_up, a.seed), seed=a.seed)
    text = "Made-up stays: the numbers show that the checks work, and say nothing about the study.\n\n" + text
    print(text)
    if a.out:
        a.out.parent.mkdir(parents=True, exist_ok=True)
        a.out.write_text(text + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
