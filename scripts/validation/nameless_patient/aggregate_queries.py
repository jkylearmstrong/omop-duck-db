#!/usr/bin/env python3
"""Nameless-patient tests, option a: an outside model asks for rounded group rates and writes one points rule; the site runs it.

    python aggregate_queries.py ask   --made-up 20000 --log <private>/queries.jsonl --by prior [--by2 age]
    python aggregate_queries.py judge --made-up 20000 --log <private>/queries.jsonl --rule rule.json

Study stays instead of made-up ones: ``--private-dir``, ``--run-json`` and ``--extra-features``, as in nameless_versions.py.

Every rate is computed on the fitting stays, which are all earlier than the stays that are scored; the two never overlap.
There is one request form: the readmission rate by one or two grouped fields. A group is shown only with at least 100 stays and at least 11 in both
outcomes. If a single group is hidden within a value of either field, the next smallest is hidden too, so it cannot be found by subtraction. Counts
are rounded to 20 and the rate is computed from the rounded counts. At most 40 different requests are answered per log; each is logged, and a repeated one is free.

A rule is ``{"points": [{"field": "prior", "value": 1, "points": 2}, ...]}``: a stay's score is the sum of its points. ``judge`` compares it with
XGBoost and logistic regression, both fitted on the full record, on the judging stays only. One log takes one rule: after it is judged, another rule or
another request is refused. Rounding and the limit make subtraction across requests hard, not impossible.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from study_stays import add_arguments, from_arguments, split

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


def read_log(log: Path) -> list[dict]:
    return [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []


def write_log(log: Path, **entry) -> None:
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"time": datetime.now(timezone.utc).isoformat(timespec="seconds"), **entry}) + "\n")


def ask(G: pd.DataFrame, y: np.ndarray, by: list[str], log: Path) -> pd.DataFrame:
    """:func:`rates` with the log and the limit."""
    old = read_log(log)
    name = sorted(by)
    entry = {"by": name, "answered": False}
    try:
        if any("judged" in q for q in old):
            raise PermissionError("a rule was already judged with this log, so no more requests are answered")
        used = {tuple(q["by"]) for q in old if q["answered"]}
        if tuple(name) not in used and len(used) >= BUDGET:
            raise PermissionError(f"all {BUDGET} requests are used")
        out = rates(G, y, name)  # sorted, so that a, b and b, a are one request with one answer
        entry.update(answered=True, groups_shown=len(out))
        return out
    finally:
        write_log(log, **entry)


def score(G: pd.DataFrame, rule: dict) -> np.ndarray:
    s = np.zeros(len(G))
    for p in rule["points"]:
        if set(p) != {"field", "value", "points"} or p["field"] not in G:
            raise ValueError("a rule line needs field, value and points, with a field of the list")
        s += float(p["points"]) * (G[p["field"]].to_numpy() == p["value"])
    return s


def judge(X: pd.DataFrame, G: pd.DataFrame, y: np.ndarray, rule: dict, log: Path, seed: int = 1) -> str:
    """The one test of the frozen rule, next to two models that read the whole record of the same stays."""
    from sklearn.linear_model import LogisticRegression

    from nameless_versions import Space, fit, price

    n1, n2 = split(len(X))
    s = score(G.iloc[n1:n2], rule)  # a wrong rule stops here, before it counts as judged
    name = hashlib.sha256(json.dumps(rule, sort_keys=True).encode()).hexdigest()[:12]
    judged = {q["judged"] for q in read_log(log) if "judged" in q}
    if judged - {name}:
        raise PermissionError("another rule was already judged with this log")
    write_log(log, judged=name)
    A, J, yj = X.iloc[:n1], X.iloc[n1:n2], y[n1:n2]
    space = Space(A)
    models = {"XGBoost, full record": fit(A, y[:n1], seed).predict_proba(J)[:, 1],
              "Logistic regression, full record": LogisticRegression(C=0.01, max_iter=2000).fit(space(A), y[:n1]).predict_proba(space(J))[:, 1]}
    rng = np.random.default_rng(seed)
    lines, own = [], 0.0
    for label, p in models.items():
        own, diff, lo, hi = price(yj, p, s, rng)
        lines.append(f"| {label} | {own + diff:.3f} | {diff:+.3f} ({lo:+.3f} to {hi:+.3f}) |")
    return "\n".join([f"Rule {name}, {len(rule['points'])} lines, {len(np.unique(s))} different scores. {n1:,} stays fit the models, {n2 - n1:,} judge ({100 * yj.mean():.1f}% readmitted).", "",
                      "| Judged on the same stays | AUROC | Gain over the rule (95% interval) |", "| --- | --- | --- |", f"| The rule, from group rates only | {own:.3f} | |", *lines, "",
                      "The gain is not a pure price of privacy: the information and the method both differ."])


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("what", choices=("ask", "judge"))
    add_arguments(ap)
    ap.add_argument("--by")
    ap.add_argument("--by2")
    ap.add_argument("--log", type=Path)
    ap.add_argument("--rule", type=Path)
    a = ap.parse_args(argv)
    if (a.what == "ask" and not (a.by and a.log)) or (a.what == "judge" and not (a.rule and a.log)):
        ap.error("ask needs --by and --log, judge needs --rule and --log")
    d = from_arguments(ap, a)
    print(d.what)
    n1 = split(len(d.X))[0]
    G, y = d.general("fine").drop(columns=d.hide), d.y
    try:
        if a.what == "ask":
            print(ask(G.iloc[:n1], y[:n1], [b for b in (a.by, a.by2) if b], a.log).to_string(index=False))
        else:
            print(judge(d.X, G, y, json.loads(a.rule.read_text(encoding="utf-8")), a.log, a.seed))
    except (ValueError, PermissionError) as exc:
        sys.exit(f"{exc}. Fields: {', '.join(G)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
