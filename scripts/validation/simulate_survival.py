"""Simulation check of the survival estimators (validation checklist 1.5, Milestone 2 item M2c).

Data are drawn from known models, so the true values are known. For each scenario the script reports bias, the empirical
standard deviation against the mean reported standard error, and the coverage of the (1 - alpha) interval:

- km: Kaplan-Meier S(t) at t = 10, exponential event times (rate 0.05) and uniform censoring.
- cif: Aalen-Johansen CIF of the primary event at t = 10, constant cause-specific hazards 0.03 and 0.02, uniform censoring.
- fg_null / fg_effect: Fine-Gray log subdistribution hazard ratio for a binary covariate, data from the Fine and Gray (1999)
  design (p = 0.3) with beta = 0 and beta = 0.5, uniform censoring. fg_null also gives the type I error at alpha.

Usage:  python scripts/validation/simulate_survival.py [--reps 1000] [--n 200] [--seed 20261213] [--out FILE.md]
Results of a run are kept in validation/results/survival_simulation.md.
"""
from __future__ import annotations

import argparse
import math
import time

import numpy as np
import pandas as pd

from omop_etl.survival import estimate_cif, estimate_km_survival, fine_gray_estimator

T0 = 10.0


def _censor(rng: np.random.Generator, n: int, upper: float = 60.0) -> np.ndarray:
    return rng.uniform(0, upper, n)


def sim_km(rng, n, alpha):
    t = rng.exponential(1 / 0.05, n)
    c = _censor(rng, n)
    df = pd.DataFrame({"time": np.minimum(t, c), "status": (t <= c).astype(int)})
    r = estimate_km_survival(df, alpha=alpha).predict_at_time(T0)
    return r["survival"], r["std_err"], r["ci_lower"], r["ci_upper"]


def sim_cif(rng, n, alpha):
    l1, l2 = 0.03, 0.02
    t = rng.exponential(1 / (l1 + l2), n)
    cause = np.where(rng.random(n) < l1 / (l1 + l2), 1, 2)
    c = _censor(rng, n)
    df = pd.DataFrame({"time": np.minimum(t, c), "status": np.where(t <= c, cause, 0)})
    tl = estimate_cif(df, alpha=alpha).cif_table
    row = tl[tl["time"] <= T0].iloc[-1]
    return row["cif_primary"], row["cif_primary_se"], row["cif_primary_ci_lower"], row["cif_primary_ci_upper"]


def fg_data(rng, n, beta, p=0.3):
    z = rng.integers(0, 2, n).astype(float)
    theta = np.exp(beta * z)
    p1 = 1 - (1 - p) ** theta
    is1 = rng.random(n) < p1
    u = rng.random(n)
    inner = 1 - (1 - u * p1) ** (1 / theta)
    t1 = -np.log(np.clip(1 - inner / p, 1e-300, None))
    t2 = rng.exponential(1 / theta)
    t = np.where(is1, t1, t2)
    c = rng.uniform(0, 3, n)
    return pd.DataFrame({"time": np.minimum(t, c), "status": np.where(t <= c, np.where(is1, 1, 2), 0), "g": z})


def sim_fg(beta):
    def run(rng, n, alpha):
        f = fine_gray_estimator(fg_data(rng, n, beta), group_col="g", alpha=alpha)
        return f.log_shr, f.std_err, math.log(f.ci_lower), math.log(f.ci_upper)
    return run


TRUTH = {
    "km": math.exp(-0.05 * T0),
    "cif": 0.03 / 0.05 * (1 - math.exp(-0.05 * T0)),
    "fg_null": 0.0,
    "fg_effect": 0.5,
}
SCENARIOS = {"km": sim_km, "cif": sim_cif, "fg_null": sim_fg(0.0), "fg_effect": sim_fg(0.5)}


def run(reps: int, n: int, seed: int, alpha: float, which=None) -> pd.DataFrame:
    rows = []
    for name, fn in SCENARIOS.items():
        if which and name not in which:
            continue
        rng = np.random.default_rng([seed, list(SCENARIOS).index(name)])
        est, se, cover = [], [], []
        for _ in range(reps):
            e, s, lo, hi = fn(rng, n, alpha)
            if not (np.isfinite(e) and np.isfinite(s)):
                continue
            est.append(e)
            se.append(s)
            cover.append(lo <= TRUTH[name] <= hi)
        est, se = np.array(est), np.array(se)
        rows.append({"scenario": name, "truth": TRUTH[name], "reps": len(est), "n": n, "mean_estimate": est.mean(),
                     "bias": est.mean() - TRUTH[name], "empirical_sd": est.std(ddof=1), "mean_se": se.mean(),
                     "coverage": float(np.mean(cover)), "mc_se_coverage": float(np.sqrt(np.mean(cover) * (1 - np.mean(cover)) / len(est)))})
    return pd.DataFrame(rows)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--reps", type=int, default=1000)
    ap.add_argument("--n", type=int, default=200)
    ap.add_argument("--seed", type=int, default=20261213)
    ap.add_argument("--alpha", type=float, default=0.05)
    ap.add_argument("--out")
    a = ap.parse_args()
    t0 = time.time()
    res = run(a.reps, a.n, a.seed, a.alpha)
    table = res.to_markdown(index=False, floatfmt=".4f")
    note = (f"Seed {a.seed}, {a.reps} replicates of n = {a.n}, alpha = {a.alpha}, {time.time() - t0:.0f} s. "
            f"Nominal coverage {1 - a.alpha:.2f}. fg_null coverage = 1 - type I error.")
    print(table)
    print(note)
    if a.out:
        with open(a.out, "w", encoding="utf-8") as fh:
            fh.write("# Survival simulation results\n\nProduced by `scripts/validation/simulate_survival.py`; see its docstring for "
                     f"the data-generating models.\n\n{note}\n\n{table}\n")


if __name__ == "__main__":
    main()
