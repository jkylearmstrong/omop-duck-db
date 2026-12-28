#!/usr/bin/env python3
"""Per-patient agent test, step 4: scores the answers. Prints and writes totals only.

    python score_agent.py choose --truth <folder> --answers <folder> --model <served name>       earlier stays: picks the form, fits the correction
    python score_agent.py judge  --truth <folder> --answers <folder> --out <summary.md>          held-out stays: the rules set before the run

``choose`` writes ``frozen.json`` into the answers folder and refuses to replace it. AUROC uses the stated risks; the two-number correction is
only for calibration. Readmitted and other stays are drawn in equal numbers, so calibration, Brier score, AUPRC, sensitivity and PPV are weighted
back to the real readmission rate. Intervals resample stays within each outcome, the same draws for every model.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd

MIN_CELL = 11
BOUND = -0.02  # "comparable": the interval of agent minus champion lies above this
NAMES = {"champion": "Champion", "xgboost": "XGBoost with the extra features", "mean_of": "Equal mean of three models", "alone": "Agent alone, as stated",
         "alone_cal": "Agent alone, corrected", "review": "Agent as reviewer, as stated", "average": "Weighted average of XGBoost and agent alone"}


def logit(p):
    p = np.clip(np.asarray(p, float), 0.001, 0.999)
    return np.log(p / (1 - p))


def expit(z):
    return 1 / (1 + np.exp(-np.asarray(z, float)))


def auroc(y, p):
    from scipy.stats import rankdata

    n1 = int(y.sum())
    return float((rankdata(p)[y == 1].sum() - n1 * (n1 + 1) / 2) / (n1 * (len(y) - n1)))


def fit_logistic(Z, y, w, steps=100):
    """Weighted logistic regression with an intercept, by Newton's method: ``[intercept, coefficients...]``."""
    A = np.column_stack([np.ones(len(y)), Z])
    w = w / w.mean()
    b = np.zeros(A.shape[1])
    for _ in range(steps):
        q = expit(A @ b)
        H = (A * (w * q * (1 - q))[:, None]).T @ A + 1e-8 * np.eye(len(b))
        d = np.linalg.solve(H, A.T @ (w * (y - q)))
        b += np.clip(d, -2, 2)
        if np.abs(d).max() < 1e-9:
            break
    return b


def top_share(y, p, w, share=0.10):
    """``(sensitivity, PPV)`` when the riskiest ``share`` (by weight) is flagged; stays with the same risk are flagged in part, all alike."""
    d = pd.DataFrame({"p": p, "w": w, "e": w * y}).groupby("p")[["w", "e"]].sum().iloc[::-1]
    cap = share * w.sum()
    before = d["w"].cumsum() - d["w"]
    part = ((cap - before) / d["w"]).clip(0, 1)
    hit = float((part * d["e"]).sum())
    return hit / float((w * y).sum()), hit / cap


def metrics(y, p, w):
    from sklearn.metrics import average_precision_score

    sens, ppv = top_share(y, p, w)
    slope = fit_logistic(logit(p)[:, None], y, w)[1] if np.ptp(p) > 0 else float("nan")
    return {"AUROC": auroc(y, p), "AUPRC": float(average_precision_score(y, p, sample_weight=w)), "Brier": float(np.average((p - y) ** 2, weights=w)),
            "Slope": float(slope), "O/E": float((w * y).sum() / (w * p).sum()), "Sensitivity, top 10%": sens, "PPV, top 10%": ppv}


def class_weights(y, rate):
    """Weights with which the readmission rate of the drawn stays is ``rate``."""
    return np.where(y == 1, rate / y.mean(), (1 - rate) / (1 - y.mean()))


def load(truth_dir: Path, answers: Path, which: str, kind: str, max_unreadable: float):
    """Truth and stated risks (0 to 1) of one set, joined. An unreadable answer gets the average risk."""
    frames = []
    for t in sorted(truth_dir.glob("truth_part*.parquet")):
        f = answers / f"cases_{t.stem[6:]}_{which}_{kind}.jsonl"
        d = pd.read_parquet(t)
        d = d[d["set"] == which]
        if not len(d) or not f.exists():
            continue
        r = pd.DataFrame([{k: json.loads(x)[k] for k in ("case", "risk")} for x in open(f, encoding="utf-8")]).drop_duplicates("case")
        d = d.merge(r, on="case", how="left", validate="one_to_one", indicator=True)
        if (d["_merge"] == "left_only").any():
            raise SystemExit(f"{which}, {kind}: {int((d['_merge'] == 'left_only').sum())} stays have no answer yet. Run the agent again first.")
        frames.append(d.drop(columns="_merge"))
    if not frames:
        raise SystemExit(f"{which}, {kind}: no answers.")
    d = pd.concat(frames, ignore_index=True)
    bad = d["risk"].isna()
    if bad.mean() > max_unreadable:
        raise SystemExit(f"{which}, {kind}: {100 * bad.mean():.1f}% of the answers are unreadable (limit {100 * max_unreadable:.0f}%). Not scored.")
    return d, (d["risk"].astype(float) / 100).fillna(d["rate"]).to_numpy(), int(bad.sum())


def few(n):
    return f"<{MIN_CELL}" if 0 < n < MIN_CELL else f"{n:,}"


def choose(a) -> int:
    import run_agent

    frozen = a.answers / "frozen.json"
    if frozen.exists():
        raise SystemExit("the form was chosen before; it stays. Nothing was changed.")
    got = {}
    for form in ("direct", "reasons"):
        d, p, bad = load(a.truth, a.answers, "dev", form, 0.02)
        y = d["y"].to_numpy()
        w = class_weights(y, float(d["rate"].iloc[0]))
        got[form] = (auroc(y, p), fit_logistic(logit(p)[:, None], y, w), len(y))
        print(f"{form}: {len(y)} earlier stays, AUROC {got[form][0]:.3f}, {few(bad)} unreadable, {len(np.unique(p))} different risks, "
              f"mean stated risk {100 * np.average(p, weights=w):.1f}% against {100 * d['rate'].iloc[0]:.1f}% readmitted")
    form = max(("reasons", "direct"), key=lambda f: got[f][0])  # equal: reasons
    b0, b1 = map(float, got[form][1])
    usable = b1 > 0
    frozen.write_text(json.dumps({"form": form, "model": a.model, "prompts_sha256": run_agent.prompt_hash(), "intercept": b0, "slope": b1,
                                  "correction_usable": usable, "dev_auroc": {f: round(v[0], 4) for f, v in got.items()}, "n_dev": got[form][2]}, indent=1), encoding="utf-8")
    print(f"chosen and frozen: {form}; correction: log odds = {b0:.3f} + {b1:.3f} x stated log odds" + ("" if usable else " (NOT USABLE: higher stated risk did not mean more readmissions)"))
    return 0


def cross_fitted_average(y, w, base, other, folds=10, seed=0):
    """``base`` and ``other`` (log odds) averaged with a weight fitted on the other folds; a negative weight becomes 0. A log-odds score for ranking."""
    rng, out, weights = np.random.default_rng(seed), np.zeros(len(y)), []
    fold = np.zeros(len(y), int)
    for k in (0, 1):
        i = np.flatnonzero(y == k)
        fold[rng.permutation(i)] = np.arange(len(i)) % folds
    for f in range(folds):
        t = fold != f
        b = np.clip(fit_logistic(np.column_stack([base, other])[t], y[t], w[t])[1:], 0, None)
        s = b[1] / b.sum() if b.sum() > 0 else 0.0
        weights.append(s)
        out[~t] = (1 - s) * base[~t] + s * other[~t]
    return out, float(np.mean(weights))


def judge(a) -> int:
    fz = json.loads((a.answers / "frozen.json").read_text(encoding="utf-8"))
    d, alone, bad1 = load(a.truth, a.answers, "held", "alone", a.max_unreadable)
    P = {m: d[f"p_{m}"].to_numpy() for m in ("champion", "xgboost", "mean_of")}
    P["alone"] = alone
    if fz["correction_usable"]:
        P["alone_cal"] = expit(fz["intercept"] + fz["slope"] * logit(alone))
    bad2 = None
    try:
        r, review, bad2 = load(a.truth, a.answers, "held", "review", a.max_unreadable)
        if set(r["case"]) == set(d["case"]):
            P["review"] = pd.Series(review, index=r["case"]).loc[d["case"]].to_numpy()
        else:
            raise SystemExit("the reviewer and the agent alone did not answer the same stays yet.")
    except SystemExit as exc:
        if not a.alone_only:
            raise
        print(f"reviewer left out: {exc}")
    y, rate = d["y"].to_numpy(), float(d["rate"].iloc[0])
    w = class_weights(y, rate)
    avg, share = cross_fitted_average(y, w, logit(P["xgboost"]), logit(alone))
    P["average"] = expit(avg)
    final = int(y.sum()) >= a.final_events
    table = pd.DataFrame({NAMES[m]: metrics(y, p, w) for m, p in P.items()}).T

    pairs = [("alone", "champion"), ("alone", "xgboost")] + ([("review", "xgboost"), ("review", "average")] if "review" in P else []) + [("average", "xgboost")]
    rng = np.random.default_rng(a.seed)
    i1, i0 = np.flatnonzero(y == 1), np.flatnonzero(y == 0)
    boot = {q: [] for q in pairs}
    used = sorted({m for q in pairs for m in q})
    for _ in range(a.n_boot):
        i = np.concatenate([rng.choice(i1, len(i1)), rng.choice(i0, len(i0))])
        v = {m: (auroc(y[i], P[m][i]), top_share(y[i], P[m][i], w[i])[1]) for m in used}
        for q in pairs:
            boot[q].append([v[q[0]][k] - v[q[1]][k] for k in (0, 1)])
    diff = {}
    for q in pairs:
        point = [auroc(y, P[q[0]]) - auroc(y, P[q[1]]), top_share(y, P[q[0]], w)[1] - top_share(y, P[q[1]], w)[1]]
        diff[q] = [(point[k], *np.percentile(np.array(boot[q])[:, k], [2.5, 97.5])) for k in (0, 1)]

    say = []
    m, lo, hi = diff[("alone", "champion")][0]
    if final:
        say.append("Agent alone: " + ("BETTER than the champion." if lo > 0 else "COMPARABLE with the champion." if lo > BOUND else "NOT SHOWN to be comparable with the champion."
                                      if hi >= 0 else "WORSE than the champion."))
    else:
        say.append("Agent alone: " + ("STOP. It ranks clearly worse than the champion." if hi < 0 else "not clearly worse; part 2 may go on for this question."))
    if "review" in P:
        m, lo, hi = diff[("review", "xgboost")][0]
        if final:
            ok = lo > 0 and diff[("review", "average")][0][1] > 0
            say.append("Reviewer: " + ("BETTER than XGBoost's own risk and than the average." if ok else
                                       "the gain is no more than an average gives; the review itself adds nothing shown." if lo > 0 else "no gain shown over XGBoost's own risk."))
        else:
            say.append("Reviewer: " + ("STOP. The reviewed risk ranks no better than the original." if m <= 0 else "ranks better than the original here; part 2 may go on for this question."))

    f3 = lambda v: "" if not np.isfinite(v) else f"{v:.3f}"
    out = [f"# Per-patient agent: {'final result' if final else 'part 1'}", "", f"{len(y):,} held-out stays, {int(y.sum()):,} of them readmitted, weighted back to {100 * rate:.1f}%. "
           f"Form: {fz['form']}. Unreadable answers: {few(bad1)} (alone)" + (f", {few(bad2)} (review)." if bad2 is not None else "."), "", *[f"- **{s}**" for s in say], "",
           "| Risk | " + " | ".join(table.columns) + " |", "|" + " --- |" * (len(table.columns) + 1)]
    out += [f"| {n} | " + " | ".join(f3(v) for v in r) + " |" for n, r in zip(table.index, table.to_numpy())]
    if not fz["correction_usable"]:
        out += ["", "The correction was not usable: on the earlier stays a higher stated risk did not mean more readmissions."]
    out += ["", "| Difference | AUROC (95% interval) | PPV in the top 10%, points (95% interval) |", "| --- | --- | --- |"]
    out += [f"| {NAMES[q[0]]} minus {NAMES[q[1]]} | {v[0][0]:+.3f} ({v[0][1]:+.3f} to {v[0][2]:+.3f}) | {100 * v[1][0]:+.1f} ({100 * v[1][1]:+.1f} to {100 * v[1][2]:+.1f}) |" for q, v in diff.items()]
    top = pd.Series(alone).value_counts(normalize=True)
    out += ["", f"- Weight of the agent in the average: {100 * share:.0f}%. The average ranks; its calibration is not meaningful.",
            f"- The agent alone used {len(top)} different risks; the most frequent one covers {100 * top.iloc[0]:.0f}% of the stays drawn."]
    if "review" in P:
        c = 100 * P["review"] - np.round(100 * P["xgboost"], 1)
        moved = np.abs(c) > 0.05
        out.append(f"- The reviewer changed {100 * np.average(moved, weights=w):.0f}% of the risks (up {100 * np.average(c > 0.05, weights=w):.0f}%, down {100 * np.average(c < -0.05, weights=w):.0f}%)"
                   + (f"; typical change {np.median(np.abs(c[moved])):.1f} points." if moved.any() else "."))
    band = pd.cut(d["age"], [0, 45, 65, 80, 200], right=False, labels=["Age under 45", "Age 45 to 64", "Age 65 to 79", "Age 80 and over"]).astype(object)
    rows = []
    for lab, s in [("Women", d["female"] == 1), ("Men", d["female"] == 0), *[(b, band == b) for b in ("Age under 45", "Age 45 to 64", "Age 65 to 79", "Age 80 and over")]]:
        s = s.to_numpy()
        if min((y[s] == 1).sum(), (y[s] == 0).sum()) >= 30:
            key = "alone_cal" if "alone_cal" in P else "alone"
            rows.append(f"| {lab} | {auroc(y[s], alone[s]):.3f} | {auroc(y[s], P['champion'][s]):.3f} | {(w[s] * y[s]).sum() / (w[s] * P[key][s]).sum():.2f} | {(w[s] * y[s]).sum() / (w[s] * P['champion'][s]).sum():.2f} |")
    if rows:
        out += ["", "Groups with at least 30 readmitted and 30 other stays, descriptive only:", "", "| Group | AUROC, agent | AUROC, champion | O/E, agent" + (" corrected" if "alone_cal" in P else "") + " | O/E, champion |",
                "| --- | --- | --- | --- | --- |", *rows]
    text = "\n".join(out) + "\n"
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.out.write_text(text, encoding="utf-8")
    print(text)
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("step", choices=("choose", "judge"))
    ap.add_argument("--truth", required=True, type=Path)
    ap.add_argument("--answers", required=True, type=Path)
    ap.add_argument("--model", help="the served name of the model (choose)")
    ap.add_argument("--out", type=Path, help="summary file (judge)")
    ap.add_argument("--alone-only", action="store_true", help="judge the agent alone when the reviewer's answers are missing")
    ap.add_argument("--max-unreadable", type=float, default=0.02)
    ap.add_argument("--final-events", type=int, default=1500, help="readmitted stays from which the final rules apply instead of the stopping rules")
    ap.add_argument("--n-boot", type=int, default=2000)
    ap.add_argument("--seed", type=int, default=0)
    a = ap.parse_args(argv)
    if a.step == "choose":
        if not a.model:
            ap.error("choose needs --model")
        return choose(a)
    if not a.out:
        ap.error("judge needs --out")
    return judge(a)


if __name__ == "__main__":
    raise SystemExit(main())
