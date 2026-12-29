#!/usr/bin/env python3
"""Stay reader, step 5: the rules set before the run. Prints and writes totals only.

    python gate1.py first  ...              after the first seed: stop if it is more than 0.01 AUROC below the equal mean on Tune
    python gate1.py pick   --seed 42 ...    which saved point of a seed to score on all of Tune
    python gate1.py freeze ... --model /model --adapters /adapters    chooses the points, fits one Platt correction per seed, writes frozen.json
    python gate1.py judge  ... --out <summary.md>                     once, on Check: passed with a gain of at least 0.003 AUROC over the equal mean
                                                                      and a 95% interval above 0, so chance alone rarely passes

Common: ``--truth`` (truth.parquet, meta.json, comparators.parquet) and ``--scores`` (output of score.py). Each seed's risk is corrected on its own;
the final risk is the mean of the corrected risks, and nothing is fitted after that.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parents[2] / "python"), str(HERE)]
from reader_common import PICK, POINTS, SEEDS, code_hash, expit, folder_sha, prompt_hash, read_jsonl  # noqa: E402

EARLY, NEEDED, TIE = -0.01, 0.003, -0.01
LABEL = {"reader": "Stay reader, mean of the seeds", "p_equal_mean": "Equal mean of three models", "p_xgboost": "XGBoost with the extra features",
         "p_champion": "Champion's configuration", "untrained": "Same model without fine-tuning (ranking only)"}


def auroc(y, s):
    from sklearn.metrics import roc_auc_score

    return float(roc_auc_score(y, s))


def scores(folder: Path, name: str, stays: pd.Series) -> np.ndarray:
    f = folder / f"{name}.jsonl"
    if not f.exists():
        raise SystemExit(f"{name}: not scored yet.")
    z = pd.Series({r["stay"]: r["z"] for r in read_jsonl(f)}, dtype=float).reindex(stays)
    if z.isna().any():
        raise SystemExit(f"{name}: {int(z.isna().sum()):,} stays have no score yet. Run score.py again first.")
    return z.to_numpy()


def platt(z, y):
    """``(intercept, slope)`` of the outcome on the log odds, by Newton's method."""
    A, b = np.column_stack([np.ones(len(z)), z]), np.zeros(2)
    for _ in range(100):
        q = expit(A @ b)
        d = np.linalg.solve((A * (q * (1 - q))[:, None]).T @ A + 1e-9 * np.eye(2), A.T @ (y - q))
        b += np.clip(d, -2, 2)
        if np.abs(d).max() < 1e-10:
            break
    return float(b[0]), float(b[1])


def name_result(lo: float, hi: float) -> str:
    return "BETTER" if lo > 0 else "WORSE" if hi < 0 else "TIE" if lo > TIE else "UNCLEAR"


def passes(gain: float, lo: float) -> bool:
    return gain >= NEEDED and lo > 0


def paired(y, a, b, n_boot: int, seed: int) -> list[float]:
    """AUROC of ``a`` minus ``b`` with its 95% interval; stays are drawn within each outcome."""
    rng, i1, i0 = np.random.default_rng(seed), np.flatnonzero(y == 1), np.flatnonzero(y == 0)
    d = []
    for _ in range(n_boot):
        i = np.r_[rng.choice(i1, len(i1)), rng.choice(i0, len(i0))]
        d.append(auroc(y[i], a[i]) - auroc(y[i], b[i]))
    return [auroc(y, a) - auroc(y, b), *map(float, np.percentile(d, [2.5, 97.5]))]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("step", choices=("first", "pick", "freeze", "judge"))
    ap.add_argument("--truth", required=True, type=Path)
    ap.add_argument("--scores", required=True, type=Path)
    ap.add_argument("--seed", type=int, default=SEEDS[0])
    ap.add_argument("--model", type=Path)
    ap.add_argument("--adapters", type=Path)
    ap.add_argument("--out", type=Path)
    ap.add_argument("--n-boot", type=int, default=2000)
    a = ap.parse_args(argv)
    meta = json.loads((a.truth / "meta.json").read_text(encoding="utf-8"))
    truth = pd.read_parquet(a.truth / "truth.parquet")
    tune = truth[truth["set"] == "tune"].sort_values("stay").reset_index(drop=True)
    y, few = tune["y"].to_numpy(), tune.iloc[:PICK]  # the names number the stays in random order

    def pick(seed):
        v = [auroc(few["y"], scores(a.scores, f"tune_seed_{seed}_point_{k}", few["stay"])) for k in range(1, POINTS + 1)]
        return int(np.argmax(v)) + 1, v

    def compared(which):
        c = pd.read_parquet(a.truth / "comparators.parquet").set_index("stay").loc[which["stay"]]
        if not np.array_equal(c["y"].to_numpy(), which["y"].to_numpy()):
            raise SystemExit("the comparison models were scored on other stays.")
        return c

    if a.step == "pick":
        k, v = pick(a.seed)
        print(f"seed {a.seed}: AUROC on {len(few):,} Tune stays " + ", ".join(f"point {i + 1} {x:.3f}" for i, x in enumerate(v)) + f"; use point {k}")
        return 0
    if a.step == "first":
        k, _ = pick(SEEDS[0])
        got, ref = auroc(y, scores(a.scores, f"tune_seed_{SEEDS[0]}_point_{k}", tune["stay"])), auroc(y, compared(tune)["p_equal_mean"])
        go = got - ref >= EARLY
        print(f"seed {SEEDS[0]}, point {k}, all of Tune: AUROC {got:.4f}; equal mean {ref:.4f}; difference {got - ref:+.4f}")
        print("GO ON with the other seeds" if go else "STOP: the first seed is more than 0.01 below the equal mean")
        return 0 if go else 3
    frozen = a.scores / "frozen.json"
    if a.step == "freeze":
        if not (a.model and a.adapters):
            ap.error("freeze needs --model and --adapters")
        if frozen.exists():
            raise SystemExit("frozen before; it stays. Nothing was changed.")
        if meta["prompt_sha256"] != prompt_hash():
            raise SystemExit("the texts were written for another prompt.")
        fz = {"prompt_sha256": prompt_hash(), "code_sha256": code_hash(), "inputs_sha256": meta["inputs_sha256"], "model_sha256": folder_sha(a.model), "seeds": {}}
        for s in SEEDS:
            k, _ = pick(s)
            folder = a.adapters / f"seed_{s}" / f"point_{k}"
            trained = json.loads((folder / "done.json").read_text(encoding="utf-8"))
            if (trained["prompt_sha256"], trained["code_sha256"]) != (fz["prompt_sha256"], fz["code_sha256"]):
                raise SystemExit(f"seed {s} was trained with another prompt or other code.")
            z = scores(a.scores, f"tune_seed_{s}_point_{k}", tune["stay"])
            b0, b1 = platt(z, y)
            if b1 <= 0:
                raise SystemExit(f"seed {s}: a higher score did not mean more readmissions. Not frozen.")
            fz["seeds"][str(s)] = {"point": k, "intercept": b0, "slope": b1, "adapter_sha256": folder_sha(folder)}
            print(f"seed {s}: point {k}, AUROC on Tune {auroc(y, z):.4f}; correction: log odds = {b0:.3f} + {b1:.3f} x score")
        frozen.write_text(json.dumps(fz, indent=1), encoding="utf-8")
        print("frozen")
        return 0

    if not a.out:
        ap.error("judge needs --out")
    mark = a.scores / "judged.json"
    if mark.exists():
        raise SystemExit("Check was judged before. It is judged once.")
    from omop_etl.challenger import heldout_report

    fz = json.loads(frozen.read_text(encoding="utf-8"))
    if (fz["prompt_sha256"], fz["code_sha256"]) != (prompt_hash(), code_hash()):
        raise SystemExit("the prompt or the code is not the frozen one. Not judged.")
    chk = truth[truth["set"] == "check"].sort_values("stay").reset_index(drop=True)
    yc, comp = chk["y"].to_numpy(), compared(chk)
    each = {s: expit(fz["seeds"][str(s)]["intercept"] + fz["seeds"][str(s)]["slope"] * scores(a.scores, f"check_seed_{s}_point_{fz['seeds'][str(s)]['point']}", chk["stay"]))
            for s in SEEDS}
    P = {"reader": np.mean(list(each.values()), axis=0), **{c: comp[c].to_numpy() for c in ("p_equal_mean", "p_xgboost", "p_champion")}}
    diff = {c: paired(yc, P["reader"], P[c], a.n_boot, 0) for c in P if c != "reader"}
    gain, lo, hi = diff["p_equal_mean"]
    passed = passes(gain, lo)
    mark.write_text(json.dumps({"passed": passed, "difference": gain}), encoding="utf-8")
    cols = [("auroc", "AUROC"), ("auprc", "AUPRC"), ("brier", "Brier"), ("slope", "Slope"), ("oe_ratio", "O/E"), ("sensitivity_top10", "Sensitivity, top 10%"), ("ppv_top10", "PPV, top 10%")]
    text = ["# Stay reader: gate 1", "", f"{len(yc):,} stays admitted before the cut-off, {100 * yc.mean():.1f}% readmitted. No held-out stay was used.", "",
            f"- **Gate 1: {'PASSED' if passed else 'NOT PASSED'}.** AUROC against the equal mean {gain:+.4f} (needed: at least +{NEEDED}, with a 95% interval above 0).",
            f"- **Name of the result: {name_result(lo, hi)}** (95% interval {lo:+.4f} to {hi:+.4f}).", "",
            "| Risk | " + " | ".join(t for _, t in cols) + " |", "|" + " --- |" * (len(cols) + 1)]
    for m, p in {**P, **{f"seed {s}": p for s, p in each.items()}}.items():
        r = heldout_report(yc, p)
        text.append(f"| {LABEL.get(m, m)} | " + " | ".join("" if r[c] is None else f"{r[c]:.3f}" for c, _ in cols) + " |")
    v = [auroc(yc, p) for p in each.values()]
    text += ["", f"Seeds: mean AUROC {np.mean(v):.4f}, SD {np.std(v, ddof=1):.4f}.", "", "| Stay reader minus | AUROC (95% interval) |", "| --- | --- |",
             *(f"| {LABEL[c]} | {d[0]:+.4f} ({d[1]:+.4f} to {d[2]:+.4f}) |" for c, d in diff.items())]
    if (a.scores / "tune_untrained.jsonl").exists():
        u = auroc(few["y"], scores(a.scores, "tune_untrained", few["stay"]))
        t = [auroc(few["y"], scores(a.scores, f"tune_seed_{s}_point_{fz['seeds'][str(s)]['point']}", few["stay"])) for s in SEEDS]
        text += ["", f"Effect of the fine-tuning, on {len(few):,} Tune stays: AUROC {u:.3f} without it, {np.mean(t):.3f} with it (mean of the seeds; their points were chosen on these stays)."]
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.out.write_text("\n".join(text) + "\n", encoding="utf-8")
    print("\n".join(text))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
