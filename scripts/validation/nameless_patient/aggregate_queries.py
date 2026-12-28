#!/usr/bin/env python3
"""Nameless-patient tests, option a: an outside model asks for rounded group rates and writes one points rule; the site runs it.

    python aggregate_queries.py ask   --made-up 20000 --log <private>/queries.jsonl --by prior [--by2 age]
    python aggregate_queries.py judge --made-up 20000 --rule rule.json

Every rate is computed on the fitting stays, which are all earlier than the stays that are scored; the two never overlap.
There is one request form: the readmission rate by one or two grouped fields. A group is shown only with at least 100 stays and at least 11 in both
outcomes. If a single group is hidden within a value of either field, the next smallest is hidden too, so it cannot be found by subtraction. Counts
are rounded to 20 and the rate is computed from the rounded counts. At most 40 different requests are answered per log; each is logged, and a repeated one is free.

A rule is ``{"points": [{"field": "prior", "value": 1, "points": 2}, ...]}``: a stay's score is the sum of its points. ``judge`` gives its AUROC on
the judging stays only. Made-up stays only in this version. Rounding and the limit make subtraction across requests hard, not impossible.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from nameless_versions import generalize, made_up_stays

MIN_STAYS, MIN_CELL, ROUND, BUDGET = 100, 11, 20, 40


def rates(G: pd.DataFrame, y: np.ndarray, by: list[str]) -> pd.DataFrame:
    if not 1 <= len(by) <= 2 or len(set(by)) != len(by) or not set(by) <= set(G):
        raise ValueError("ask for one or two different fields of the list")
    t = G[by].assign(y=y).groupby(by)["y"].agg(stays="size", readmitted="sum").reset_index()
    hide = (t["stays"] < MIN_STAYS) | (t["readmitted"] < MIN_CELL) | (t["stays"] - t["readmitted"] < MIN_CELL)
    # a single hidden group could be found from a total, so it never stands alone: in the whole table, nor within a value of either field
    parents = [pd.Series(0, index=t.index)] if len(by) == 1 else [t[c] for c in by]
    before = -1
    while before != hide.sum():
        before = hide.sum()
        for parent in parents:
            for rows in t.groupby(parent).groups.values():
                if hide[rows].sum() == 1 and (~hide[rows]).any():
                    hide[t.loc[rows][~hide[rows]]["stays"].idxmin()] = True
    r = t[["stays", "readmitted"]].apply(lambda c: (c / ROUND).round() * ROUND)
    out = t[by].assign(stays=r["stays"].astype(int), rate_percent=(100 * r["readmitted"] / r["stays"].where(r["stays"] > 0)).round(1))
    return out[~hide].reset_index(drop=True)


def ask(G: pd.DataFrame, y: np.ndarray, by: list[str], log: Path) -> pd.DataFrame:
    """:func:`rates` with the log and the limit."""
    old = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []
    name = sorted(by)
    entry = {"time": datetime.now(timezone.utc).isoformat(timespec="seconds"), "by": name, "answered": False}
    try:
        used = {tuple(q["by"]) for q in old if q["answered"]}
        if tuple(name) not in used and len(used) >= BUDGET:
            raise PermissionError(f"all {BUDGET} requests are used")
        out = rates(G, y, name)  # sorted, so that a, b and b, a are one request with one answer
        entry.update(answered=True, groups_shown=len(out))
        return out
    finally:
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")


def score(G: pd.DataFrame, rule: dict) -> np.ndarray:
    s = np.zeros(len(G))
    for p in rule["points"]:
        if set(p) != {"field", "value", "points"} or p["field"] not in G:
            raise ValueError("a rule line needs field, value and points, with a field of the list")
        s += float(p["points"]) * (G[p["field"]].to_numpy() == p["value"])
    return s


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("what", choices=("ask", "judge"))
    ap.add_argument("--made-up", type=int, required=True, metavar="N")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--by")
    ap.add_argument("--by2")
    ap.add_argument("--log", type=Path)
    ap.add_argument("--rule", type=Path)
    a = ap.parse_args(argv)
    if (a.what == "ask" and not (a.by and a.log)) or (a.what == "judge" and not a.rule):
        ap.error("ask needs --by and --log, judge needs --rule")
    X, y, _ = made_up_stays(a.made_up, a.seed)
    n1, n2 = int(0.85 * len(X)), int(0.925 * len(X))
    G = generalize(X, "fine", X.iloc[:n1][[c for c in X if c.startswith("dx_")]].mean())
    if a.what == "ask":
        try:
            print(ask(G.iloc[:n1], y[:n1], [b for b in (a.by, a.by2) if b], a.log).to_string(index=False))
        except (ValueError, PermissionError) as exc:
            sys.exit(f"{exc}. Fields: {', '.join(G)}")
        return 0
    from sklearn.metrics import roc_auc_score

    s = score(G.iloc[n1:n2], json.loads(a.rule.read_text(encoding="utf-8")))
    print(f"{n2 - n1:,} judging stays, {len(np.unique(s))} different scores, AUROC {roc_auc_score(y[n1:n2], s):.3f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
