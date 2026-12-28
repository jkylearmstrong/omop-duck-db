#!/usr/bin/env python3
"""What every stored model says about the same held-out stay: one private table, one card for a single stay, and totals to share.

    python patient_risks.py --scores-dir <folder> [<folder> ...] --private <private folder> [--out <summary.md>] [--card 17]

Reads each ``<model>_heldout_scores.parquet`` below the folders (run_challenger.py writes them). Fits nothing and chooses nothing. ``patient_risks.csv`` in the
private folder has one row per stay: a random number, the outcome, each model's risk, the lowest and highest of them, and how many models flag the
stay among their riskiest 10%. ``--card N`` writes the row of stay N in words. Both are patient records: they are never printed. Only totals are.

The spread between models shows how much the choice of model matters for a stay. It is not the uncertainty about what happens to the patient. The
outcomes of these stays may be described, but nothing may be tuned on them.
"""
from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import pandas as pd

KEYS, MIN_CELL, SHARE = ["site_anon", "visit_occurrence_id"], 11, 0.10


def read(folders: list[Path]) -> tuple[pd.DataFrame, list[str]]:
    """Outcome and each model's risk of the same stays, in one order."""
    base, names = None, []
    for folder in folders:
        for f in sorted(folder.rglob("*_heldout_scores.parquet")):
            s = pd.read_parquet(f, columns=[*KEYS, "y", "p_champion", "p_challenger"]).astype({"site_anon": str, "visit_occurrence_id": "int64"}).set_index(KEYS)
            if s.index.has_duplicates:
                raise SystemExit("a file has the same stay twice. Nothing was written.")
            name = f"{f.parent.name}/{f.name.removesuffix('_heldout_scores.parquet')}"
            if base is None:
                base = s[["y"]].assign(champion=s["p_champion"])
                names.append("champion")
            if name in names:
                raise SystemExit(f"two files for {name}. Nothing was written.")
            if len(s) != len(base) or not base.index.isin(s.index).all() or not np.array_equal(s["y"].reindex(base.index), base["y"]):
                raise SystemExit(f"{name}: not the same stays or outcomes as the first file. Nothing was written.")
            base[name] = s["p_challenger"].reindex(base.index)
            names.append(name)
    if base is None:
        raise SystemExit("no *_heldout_scores.parquet in these folders.")
    if base[names].isna().any().any():
        raise SystemExit("a risk is missing. Nothing was written.")
    return base.reset_index(drop=True), names  # site and visit end here


def flag(p: pd.Series) -> np.ndarray:
    """The riskiest 10%, exactly; equal risks in row order."""
    out = np.zeros(len(p), bool)
    out[np.argsort(-p.to_numpy(), kind="stable")[:int(round(SHARE * len(p)))]] = True
    return out


def few(n: int) -> str:
    return f"<{MIN_CELL}" if 0 < n < MIN_CELL else f"{n:,}"


def rate(events: int, n: int) -> str:
    return "not shown" if min(events, n - events) < MIN_CELL else f"{100 * events / n:.1f}%"


def summary(t: pd.DataFrame, names: list[str], F: pd.DataFrame) -> str:
    from sklearn.metrics import roc_auc_score

    y, n, k = t["y"].to_numpy(), len(t), F.sum(axis=1).to_numpy()
    out = [f"{n:,} held-out stays, {100 * y.mean():.1f}% readmitted, {len(names)} models. Flagged: the riskiest 10% of each model.", "",
           "| Model | AUROC | Readmitted among flagged | Readmitted stays it misses |", "| --- | --- | --- | --- |"]
    for m in names:
        f = F[m].to_numpy()
        out.append(f"| {m} | {roc_auc_score(y, t[m]):.3f} | {rate(int(y[f].sum()), int(f.sum()))} | {rate(int(y[~f].sum()), int(y.sum()))} |")
    out += ["", "| Flagged by | Stays | Readmitted |", "| --- | --- | --- |"]
    for label, sel in (("no model", k == 0), ("some models", (k > 0) & (k < len(names))), ("every model", k == len(names))):
        out.append(f"| {label} | {few(int(sel.sum()))} | {rate(int(y[sel].sum()), int(sel.sum())) if sel.any() else 'none'} |")
    width = 100 * (t["highest"] - t["lowest"])
    q = width.quantile([0.5, 0.9, 0.99])
    out += ["", f"Highest minus lowest risk of the same stay: median {q[0.5]:.1f} points, 90% of stays below {q[0.9]:.1f}, 99% below {q[0.99]:.1f}.",
            f"Readmitted stays that no model flags: {rate(int(((k == 0) & (y == 1)).sum()), int(y.sum()))} of all readmitted stays."]
    return "\n".join(out)


def card(r: pd.Series, names: list[str], F: pd.Series, base: float) -> str:
    """One stay in words. Patient record."""
    lines = [f"Stay {int(r['stay'])} (PATIENT RECORD, keep on this machine)", "", "| Model | Risk | Flagged |", "| --- | --- | --- |"]
    lines += [f"| {m} | {100 * r[m]:.1f}% | {'yes' if F[m] else 'no'} |" for m in sorted(names, key=lambda m: -r[m])]
    return "\n".join([*lines, "", f"Lowest risk {100 * r['lowest']:.1f}%, highest {100 * r['highest']:.1f}%; the average stay has {100 * base:.1f}%.",
                      f"What happened: {'readmitted' if r['y'] == 1 else 'not readmitted'} within 30 days."])


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--scores-dir", required=True, nargs="+", type=Path)
    ap.add_argument("--private", required=True, type=Path)
    ap.add_argument("--out", type=Path)
    ap.add_argument("--card", type=int, metavar="N")
    ap.add_argument("--seed", type=int, default=1)
    a = ap.parse_args(argv)
    if a.out and a.out.parent.resolve() == a.private.resolve():
        ap.error("--out must not be in the private folder")
    t, names = read(a.scores_dir)
    t = t.iloc[np.random.default_rng(a.seed).permutation(len(t))].reset_index(drop=True)  # the number of a stay says nothing about site or date
    F = pd.DataFrame({m: flag(t[m]) for m in names})
    t = t.assign(lowest=t[names].min(axis=1), highest=t[names].max(axis=1), flagged_by=F.sum(axis=1))
    t.insert(0, "stay", np.arange(1, len(t) + 1))
    if a.card is not None and not 1 <= a.card <= len(t):
        ap.error(f"--card must be from 1 to {len(t)}")
    a.private.mkdir(parents=True, exist_ok=True)
    t.to_csv(a.private / "patient_risks.csv", index=False, float_format="%.4f")
    text = summary(t, names, F)
    print(text)
    if a.out:
        a.out.parent.mkdir(parents=True, exist_ok=True)
        a.out.write_text(text + "\n", encoding="utf-8")
    if a.card is not None:
        (a.private / f"card_{a.card}.md").write_text(card(t.iloc[a.card - 1], names, F.iloc[a.card - 1], float(t["y"].mean())) + "\n", encoding="utf-8")
        print("the card is in the private folder")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
