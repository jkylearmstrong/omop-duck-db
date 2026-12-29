#!/usr/bin/env python3
"""Tests the distance between patients (omop_etl.patient_distance) on a study run's own stays. Reads only; prints and shares totals only.

Written down before the first run on study data:

1. The laws hold on real records: same both ways, no shorter detour, zero only for equal vectors, and for one patient at two times the same
   changes as ``snapshot_delta``. Any failure is a bug and stops the run.
2. Closer patients agree more often on readmission. Shown by distance, next to pairs drawn at random. If the closest pairs are no better than
   random ones, the distance says nothing about readmission.
3. Half the share of close pairs with different outcomes estimates the part of the Brier score that no model can remove. It is an estimate: at a
   distance above zero it is usually too high, and it needs enough close pairs.
4. How much the risks of two models differ between close and far patients.
5. Which score finds a smaller difference between two models on the same stays, Brier or AUROC: difference divided by its standard error.
6. A second, simpler distance (the share of concepts only one of the two has, whatever the numbers and days): do its closest pairs agree more often on
   readmission than those of the first? The lower half-share in the row "to 1%" wins; within 0.002 they count as equal.
7. Is each model right among judged stays that are alike? The gap counts only when it is above what chance gives a perfect model (its 95% limit).
8. A half-and-half blend of the two models: its Brier score, beside the gain over their average that the proof gives without outcomes.

9. Do close pairs agree more than their own readmission rates explain? Yes, if the interval of (expected - seen) in the rows "closest 0.1%" and "to 1%" is
   above 0. Otherwise the pattern of 2 comes from close pairs being stays with a low risk, and 3 is no estimate of the floor.

Points 6 to 8 were added on 2026-12-29, before any result of 1 to 5 was seen. The idea for them came from an example on stays before the cutoff.
Point 9 was added after the first run, whose single nearest neighbours had an AUROC of about one half although close pairs differed little. Point 8 now
takes all judged stays instead of those with a vector. Both are therefore exploratory.

Stays: admitted before the cutoff only. The earliest 85% fit the models, the scales and the weights, and give the pool of neighbours; the next 7.5% are
judged. The held-out stays, and the last 7.5% before the cutoff, are never read from the databases or judged. The two models are fitted here with
fixed settings and are not the study's. Outcomes are never part of a vector.
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "python"))
from omop_etl import patient_distance as pdist  # noqa: E402

KEYS = ["site_source", "visit_occurrence_id"]


def shown(n: float) -> str:
    return "<11" if 0 < n < 11 else f"{int(n):,}"


def load(a: argparse.Namespace) -> tuple[pd.DataFrame, pd.DataFrame, np.ndarray]:
    """Stays before the cutoff in order of admission, with the name of their database, their inputs and their outcomes."""
    from omop_etl.challenger import load_study_frame, temporal_split_rows
    from omop_etl.study_report import prepare_model_matrix

    df = load_study_frame(a.private_dir, a.run_json).reset_index(drop=True)
    files = sorted(p for p in Path(a.private_dir).glob("features_*.parquet") if not p.name.startswith("features_all_"))
    where = pd.concat([pd.read_parquet(p, columns=[*KEYS, "person_id", "discharge_date"]).assign(db=p.stem.removeprefix("features_")) for p in files])
    if where.duplicated(KEYS).any():
        raise SystemExit("a stay is in two files. Nothing was computed.")
    df = df.iloc[temporal_split_rows(df, a.cutoff)[0]].sort_values(["admit_date", *KEYS], kind="stable").reset_index(drop=True)
    at = df[KEYS].merge(where, on=KEYS, how="left", validate="one_to_one")
    if at["db"].isna().any():
        raise SystemExit("a stay has no file. Nothing was computed.")
    at["admit_date"] = pd.to_datetime(df["admit_date"])
    X, y = prepare_model_matrix(df)
    return at, X, y.to_numpy()


def snapshots(a: argparse.Namespace, stays: pd.DataFrame, t: pd.Series) -> pd.DataFrame:
    """The snapshots of ``stays`` at ``t``, from each site's database, in the order of ``stays``."""
    import duckdb

    parts, order = [], []
    for db, rows in stays.groupby("db").indices.items():
        con = duckdb.connect(str(Path(a.db_dir) / f"omop_{db}.duckdb"), read_only=True)
        con.execute(f"SET threads = {int(a.threads)}")
        try:
            parts.append(pdist.patient_snapshots(con, pd.DataFrame({"person_id": stays["person_id"].to_numpy()[rows], "t": pd.to_datetime(t).to_numpy()[rows]})))
        finally:
            con.close()
        order.extend(rows)
    out = pdist.stack_snapshots(parts)
    n = out.attrs["patients"]
    out["row"] = np.asarray(order)[out["row"].to_numpy()]
    out.attrs["patients"] = n
    return out


def check_laws(a: argparse.Namespace, stays: pd.DataFrame, now: pd.DataFrame, vecs: pd.DataFrame, weights: dict[str, float]) -> list[str]:
    import duckdb

    from omop_etl.snapshot_delta import snapshot_delta

    n = min(150, len(stays))
    few = vecs[vecs["row"] < n].copy()
    few.attrs["patients"] = n
    d = pdist.record_distances(few, few, weights)
    if not np.allclose(d, d.T) or d.min() < 0 or np.diag(d).max() > 0:
        raise SystemExit("the distance is not the same both ways, is negative, or is not 0 from a patient to itself. Stopped.")
    if (d[:, None, :] > d[:, :, None] + d[None, :, :] + 1e-6).any():
        raise SystemExit("a detour is shorter than the direct way. Stopped.")
    names = ["kind", "domain", "concept_id", "unit", "value"]
    own = {r: frozenset(map(tuple, g[names].itertuples(index=False))) for r, g in few.groupby("row")}
    if any((d[i, j] == 0) != (own[i] == own[j]) for i in range(n) for j in range(i)):
        raise SystemExit("a distance is 0 for different vectors, or the other way round. Stopped.")
    m = min(20, n)
    before = stays["admit_date"].iloc[:m] - pd.Timedelta(days=1)
    old = snapshots(a, stays.iloc[:m].reset_index(drop=True), before)
    new = now[now["row"] < m].copy()
    new.attrs["patients"] = m
    two = pdist.stack_snapshots([old, new])
    changes = 0
    for i in range(m):
        con = duckdb.connect(str(Path(a.db_dir) / f"omop_{stays['db'].iloc[i]}.duckdb"), read_only=True)
        try:
            want = snapshot_delta(con, int(stays["person_id"].iloc[i]), before.iloc[i], stays["discharge_date"].iloc[i]).drop(columns="delta_days")
        finally:
            con.close()
        got = pdist.patient_delta(two, i, m + i)
        if len(got) != len(want) or not (got.astype(object).where(got.notna(), None).to_numpy() == want.astype(object).where(want.notna(), None).to_numpy()).all():
            raise SystemExit("the changes of a patient differ from snapshot_delta. Stopped.")
        changes += int((got["delta_kind"] != "UNCHANGED").sum())
    return [f"Laws: hold for {n} stays (all pairs and all detours).",
            f"Changes from the day before admission to discharge: the same as snapshot_delta for {m} stays, {shown(changes)} changes in all."]


def fit_models(X: pd.DataFrame, y: np.ndarray, end: int, threads: int) -> dict[str, np.ndarray]:
    from sklearn.impute import SimpleImputer
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler
    from xgboost import XGBClassifier

    models = {"Logistic regression": make_pipeline(SimpleImputer(strategy="median"), StandardScaler(), LogisticRegression(max_iter=2000)),
              "XGBoost": XGBClassifier(n_estimators=300, max_depth=4, learning_rate=0.05, subsample=0.8, colsample_bytree=0.8, random_state=0, n_jobs=threads)}
    return {name: m.fit(X.iloc[:end], y[:end]).predict_proba(X)[:, 1] for name, m in models.items()}


def auroc(y: np.ndarray, p: np.ndarray) -> float:
    from scipy.stats import rankdata

    n1 = int(y.sum())
    return float((rankdata(p)[y == 1].sum() - n1 * (n1 + 1) / 2) / (n1 * (len(y) - n1)))


def detectable(y: np.ndarray, p: dict[str, np.ndarray], n_boot: int, rng: np.random.Generator) -> list[str]:
    (na, a), (nb, b) = p.items()
    scores = {"Brier": lambda i: float(np.mean((a[i] - y[i]) ** 2) - np.mean((b[i] - y[i]) ** 2)), "AUROC": lambda i: auroc(y[i], b[i]) - auroc(y[i], a[i])}
    every = np.arange(len(y))
    draws = [i for i in (rng.integers(0, len(y), len(y)) for _ in range(n_boot)) if 0 < y[i].sum() < len(y)]
    out = [f"| Score | {na} | {nb} | Gain of {nb} | Standard error | Gain / error | Smallest gain found with 80% power |", "| --- | --- | --- | --- | --- | --- | --- |"]
    for name, gain in scores.items():
        g, se = gain(every), float(np.std([gain(i) for i in draws], ddof=1))
        one = (np.mean((a - y) ** 2), np.mean((b - y) ** 2)) if name == "Brier" else (auroc(y, a), auroc(y, b))
        out.append(f"| {name} | {one[0]:.4f} | {one[1]:.4f} | {g:+.5f} | {se:.5f} | {g / se:.1f} | {2.8 * se:.5f} |")
    return out


def by_distance(d: np.ndarray, columns: dict[str, np.ndarray]) -> list[str]:
    """Pairs in groups from the closest to the farthest."""
    order, n = np.argsort(d, kind="stable"), len(d)
    cuts = [0, *(int(n * q) for q in (0.0001, 0.001, 0.01, 0.1, 0.5)), n]
    names = ["closest 0.01%", "to 0.1%", "to 1%", "to 10%", "to 50%", "farthest half"]
    out = [f"| Pairs | Number | Median distance | {' | '.join(columns)} |", "|" + " --- |" * (3 + len(columns))]
    for name, lo, hi in zip(names, cuts, cuts[1:]):
        at = order[lo:hi]
        if len(at) < 100:
            out.append(f"| {name} | {shown(len(at))} | " + " | ".join(["too few"] * (1 + len(columns))) + " |")
        else:
            out.append(f"| {name} | {len(at):,} | {np.median(d[at]):.2f} | " + " | ".join(f"{np.mean(c[at]):.4f}" for c in columns.values()) + " |")
    return out


def agreement(d: np.ndarray, y0: np.ndarray, y1: np.ndarray, n_boot: int, rng: np.random.Generator) -> list[str]:
    """Do close pairs agree more than their own readmission rates explain? Pairs of low-risk stays agree often without being alike in any useful way. If a
    share ``a`` of the first and ``b`` of the second stays of the pairs is readmitted, unrelated pairs differ in ``a + b - 2ab``. The interval comes from
    drawing the judged stays again; the earlier stays are kept as they are."""
    order, n = np.argsort(d.ravel(), kind="stable"), d.size
    cuts = [0, *(int(n * q) for q in (0.001, 0.01, 0.1, 0.5)), n]
    draws = np.vstack([np.ones(len(y0)), rng.multinomial(len(y0), np.full(len(y0), 1 / len(y0)), size=n_boot)])
    out = ["| Pairs | Readmitted, judged | Readmitted, earlier | Half that differ | Expected if unrelated | Expected - seen (95% interval) |", "|" + " --- |" * 6]
    for name, lo, hi in zip(["closest 0.1%", "to 1%", "to 10%", "to 50%", "farthest half"], cuts, cuts[1:]):
        i, j = np.divmod(order[lo:hi], d.shape[1])
        if len(i) < 1000:
            out.append(f"| {name} |" + " too few |" * 5)
            continue
        size, first, second, differ = (draws @ np.bincount(i, weights=v, minlength=len(y0)) for v in (np.ones(len(i)), y0[i], y1[j], (y0[i] != y1[j]).astype(float)))
        size = np.where(size > 0, size, np.nan)
        a, b, seen = first / size, second / size, differ / size / 2
        gain = (a + b - 2 * a * b) / 2 - seen
        low, high = np.nanquantile(gain[1:], [0.025, 0.975])
        out.append(f"| {name} | {a[0]:.3f} | {b[0]:.3f} | {seen[0]:.4f} | {seen[0] + gain[0]:.4f} | {gain[0]:+.4f} ({low:+.4f} to {high:+.4f}) |")
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--private-dir", required=True, help="the run's private folder (features_<site>.parquet)")
    ap.add_argument("--run-json", required=True)
    ap.add_argument("--db-dir", required=True, help="folder with omop_<site>.duckdb, opened read-only")
    ap.add_argument("--share", required=True, help="new folder for the report (totals only)")
    ap.add_argument("--cutoff", default="2021-08-01")
    ap.add_argument("--judge", type=int, default=1500, help="judged stays that get a vector")
    ap.add_argument("--pool", type=int, default=5000, help="earlier stays that can be neighbours")
    ap.add_argument("--boot", type=int, default=1000)
    ap.add_argument("--threads", type=int, default=8)
    ap.add_argument("--limit-minutes", type=float, default=40)
    a = ap.parse_args(argv)
    start, rng = time.monotonic(), np.random.default_rng(20261229)

    def step(what: str) -> None:
        minutes = (time.monotonic() - start) / 60
        print(f"[{minutes:.1f} min] {what}", flush=True)
        if minutes > a.limit_minutes:
            raise SystemExit(f"over {a.limit_minutes:g} minutes. Stopped.")

    share = Path(a.share)
    if share.exists() and any(share.iterdir()):
        raise SystemExit("the share folder is not empty.")
    stays, X, y = load(a)
    end, last = int(0.85 * len(stays)), int(0.925 * len(stays))
    step(f"{len(stays):,} stays before the cutoff: {end:,} fit, {last - end:,} judged, the rest unused")
    # a patient has one place: a judged patient is not in the pool (the study keeps one stay per patient, so this only guards against other frames)
    judge = np.sort(rng.choice(np.arange(end, last), min(a.judge, last - end), replace=False))
    people = set(zip(stays["db"].iloc[judge], stays["person_id"].iloc[judge]))
    free = np.array([i for i in range(end) if (stays["db"].iat[i], stays["person_id"].iat[i]) not in people])
    pool = np.sort(rng.choice(free, min(a.pool, len(free)), replace=False))
    J, P = (stays.iloc[i].reset_index(drop=True) for i in (judge, pool))
    sj, sp = snapshots(a, J, J["discharge_date"]), snapshots(a, P, P["discharge_date"])
    step(f"snapshots at discharge read for {len(J):,} judged and {len(P):,} pool stays")
    scales = pdist.number_scales(sp)
    vj, vp = pdist.patient_vectors(sj, scales), pdist.patient_vectors(sp, scales)
    some = vp[vp["row"] < 400].copy()
    some.attrs["patients"] = min(400, len(P))
    typical = {k: float(v[np.triu_indices(len(v), 1)].mean()) for k, v in pdist.record_distances(some, some, by_kind=True).items()}
    weights = {k: 1 / v if v > 0 else 1.0 for k, v in typical.items()}  # every kind adds 1 on average, so a typical pair is about 6 apart
    laws = check_laws(a, J, sj, vj, weights)
    step("laws checked")
    dp, dj = pdist.record_distances(vj, vp, weights), pdist.record_distances(vj, vj, weights)
    op, oj = pdist.overlap_distances(vj, vp), pdist.overlap_distances(vj, vj)
    if not np.allclose(oj, oj.T) or np.diag(oj).max() > 0 or (oj[:150, None, :150] > oj[:150, :150, None] + oj[None, :150, :150] + 1e-9).any():
        raise SystemExit("the overlap distance breaks a law. Stopped.")
    step("distances computed")
    risks = fit_models(X, y, end, a.threads)
    step("models fitted")

    yj, yp = y[judge], y[pool]
    differ = (yj[:, None] != yp[None, :]).astype(float)
    rate = y[end:last].mean()
    near = np.argsort(dp, axis=1, kind="stable")
    lines = ["# Distance between patients on study stays", "",
             f"Stays before {a.cutoff} only: {end:,} fit, {last - end:,} judged ({100 * rate:.1f}% readmitted). Distances: {len(J):,} judged stays against {len(P):,} earlier ones, "
             f"records up to discharge, a median of {int(sj.groupby('row').size().median()) - 2:,} concepts per stay. No held-out stay was used. Exploratory.", "",
             "## 1. Laws", "", *(f"- {x}" for x in laws), "", "## 2 and 3. Do closer patients agree on readmission?", "",
             f"Half the share of pairs with different outcomes. For pairs at random it is {differ.mean() / 2:.4f}; for truly alike patients it is the lowest possible Brier score.", "",
             *by_distance(dp.ravel(), {"Half the share that differ": differ.ravel() / 2}), "",
             "The share readmitted among the nearest earlier stays, used as a risk:", "", "| Neighbours | Brier | AUROC | Readmitted among them |", "| --- | --- | --- | --- |"]
    for k in (1, 10, 50, 200):
        if k <= len(P) // 2:
            p = yp[near[:, :k]].mean(axis=1)
            lines.append(f"| {k} | {np.mean((p - yj) ** 2):.4f} | {auroc(yj, p):.3f} | {p.mean():.3f} |")
    lines += [f"| all {len(P):,} (same risk for everyone) | {np.mean((yp.mean() - yj) ** 2):.4f} | 0.500 | {yp.mean():.3f} |",
              *(f"| {n}, same stays | {np.mean((p[judge] - yj) ** 2):.4f} | {auroc(yj, p[judge]):.3f} | |" for n, p in risks.items()), "",
              "## 4. Do closer patients get closer risks?", "", "Mean difference in risk between two judged stays:", ""]
    up = np.triu_indices(len(J), 1)
    gaps = {n: pdist.risk_distances(p[judge][:, None], p[judge][:, None])[up] for n, p in risks.items()}
    lines += by_distance(dj[up], gaps)
    close = dj[up] <= np.quantile(dj[up], 0.01)
    k, ya = min(50, len(J) - 1), y[end:last]
    pa, pb = (p[end:last] for p in risks.values())
    lines += ["", "Among the closest 1% of pairs, one in a hundred differs in risk by more than " + ", ".join(f"{np.quantile(g[close], 0.99):.3f} ({n})" for n, g in gaps.items()) + ".", "",
              "## 5. Brier or AUROC: which finds the smaller difference?", "", f"All {last - end:,} judged stays, {a.boot:,} redraws of the same stays for both models.", "",
              *detectable(y[end:last], {n: p[end:last] for n, p in risks.items()}, a.boot, rng), "",
              "The larger gain / error finds this difference with fewer stays. It holds for these two models and need not hold for others.", "",
              "## 6. The overlap distance", "", "The share of concepts that only one of the two stays has. Same pairs and columns as in 2 and 3.", "",
              *by_distance(op.ravel(), {"Half the share that differ": differ.ravel() / 2}), "",
              f"## 7. Are the models right among stays that are alike? ({k} nearest judged stays)", "",
              "| Model | Distance | Mean gap | Expected by chance | 95% limit of chance |", "| --- | --- | --- | --- | --- |",
              *(f"| {n} | {name} | {c['gap']:.4f} | {c['chance']:.4f} | {c['chance_high']:.4f} |" for n, p in risks.items()
                for name, dist in (("first", dj), ("overlap", oj)) for c in [pdist.neighbour_calibration(dist, yj, p[judge], k)]), "",
              "## 8. A half-and-half blend", "",
              f"All {last - end:,} judged stays. Brier {np.mean(((pa + pb) / 2 - ya) ** 2):.5f}; the two models {np.mean((pa - ya) ** 2):.5f} and {np.mean((pb - ya) ** 2):.5f}. "
              f"Gain over their average, known without outcomes: {np.mean((pa - pb) ** 2) / 4:.5f}.", "",
              "## 9. Do close pairs agree more than their own readmission rates explain?", "", "First distance:", "", *agreement(dp, yj, yp, a.boot, rng), "",
              "Overlap distance:", "", *agreement(op, yj, yp, a.boot, rng), "",
              "Weights per kind (1 / average difference in the pool): " + ", ".join(f"{k} {v:.3g}" for k, v in weights.items()) + "."]
    share.mkdir(parents=True, exist_ok=True)
    (share / "patient_distance.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    step("report written")
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
