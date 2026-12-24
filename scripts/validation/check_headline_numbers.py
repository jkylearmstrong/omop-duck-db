#!/usr/bin/env python3
"""Compares a study run's headline numbers with stored ones: patients, 30-day readmission, AUROC per model, main odds ratios.

    python scripts/validation/check_headline_numbers.py --workbook <run>/Study_Manuscript_Tables.xlsx [--expected validation/fixtures/c372_headline.json]

The default file holds C372, the paper of record: totals over all sites, no site letter and no per-site count. It is meant for the
machine that holds the site databases. CI has no real data; there, tests/test_headline_numbers.py checks a synthetic study the same way.
A difference is not always an error, but it always needs an explanation in NEWS.md. Exit code 1: something moved. Reads one workbook, opens no database.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

C372 = Path(__file__).resolve().parents[2] / "validation" / "fixtures" / "c372_headline.json"
_OR = re.compile(r"\s*([\d.]+)\s*\(([\d.]+)\D+([\d.]+)\)")


def _rows(book: Any, name: str) -> list[tuple]:
    """The rows of the one sheet whose title ends in ``name``: table numbers differ between runs with and without a site-left-out table."""
    hits = [ws for ws in book.worksheets if ws.title.endswith(name)]
    if len(hits) != 1:
        raise ValueError(f"the workbook has {len(hits)} sheets named '... {name}', expected 1")
    return [tuple(r) for r in hits[0].iter_rows(values_only=True)]


def read_headline(workbook: str | Path) -> dict[str, Any]:
    """The headline numbers of a manuscript workbook, in the layout of the stored files."""
    import openpyxl

    book = openpyxl.load_workbook(workbook, read_only=True, data_only=True)
    try:
        people = next(r for r in _rows(book, "Descriptive") if r[0] == "# Unique Patients")
        n, readmitted = (int(re.match(r"[\d,]+", str(c))[0].replace(",", "")) for c in people[1:3])
        auc = {r[0]: float(r[3]) for r in _rows(book, "Tuning AUC vs F1") if r[1] == "Tuned for F1"}
        ors = {}
        for r in _rows(book, "Multivariable LR"):
            m = _OR.match(str(r[2]))
            if m:
                ors[str(r[0])] = [float(x) for x in m.groups()]
    finally:
        book.close()
    return {"patients": n, "readmission_pct": round(100 * readmitted / n, 2), "auroc": auc, "odds_ratios": ors}


def _side(ci: list[float]) -> int:
    """1: the interval lies above 1; -1: below; 0: it includes 1."""
    return (ci[1] > 1) - (ci[2] < 1)


def compare_headline(got: Mapping[str, Any], expected: Mapping[str, Any]) -> list[dict[str, Any]]:
    """One row per stored number: ``item``, ``expected``, ``got``, ``allowed`` and ``ok``. A number missing from the run is not ok."""
    tol, out = expected["tolerances"], []

    def add(item: str, want: Any, have: Any, allowed: str, ok: bool) -> None:
        out.append({"item": item, "expected": want, "got": have, "allowed": allowed, "ok": bool(ok)})

    n, rate = got["patients"], got["readmission_pct"]
    add("Patients", expected["patients"], n, "exact", n == expected["patients"])
    add("30-day readmission, %", expected["readmission_pct"], rate, f"+/- {tol['readmission_points']}",
        abs(rate - expected["readmission_pct"]) <= tol["readmission_points"] + 1e-9)
    for model, want in expected["auroc"].items():
        have, lim = got["auroc"].get(model), tol["auroc"].get(model, tol["auroc"]["default"])
        add(f"AUROC, {model}", want, have, f"+/- {lim}", have is not None and abs(have - want) <= lim + 1e-9)
    for term, want in expected["odds_ratios"].items():
        have, lim = got["odds_ratios"].get(term), tol["odds_ratio_relative"]
        ok = have is not None and abs(have[0] / want[0] - 1) <= lim + 1e-9 and _side(have) == _side(want)
        add(f"Odds ratio, {term}", want, have, f"+/- {lim:.0%}, interval on the same side of 1", ok)
    return out


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--workbook", required=True, type=Path, help="the run's *_Manuscript_Tables.xlsx")
    p.add_argument("--expected", type=Path, default=C372, help="stored headline numbers (default: C372)")
    a = p.parse_args(argv)
    expected = json.loads(a.expected.read_text(encoding="utf-8"))
    rows = compare_headline(read_headline(a.workbook), expected)
    for r in rows:
        print(f"{'ok   ' if r['ok'] else 'MOVED'}  {r['item']}: expected {r['expected']}, got {r['got']} (allowed: {r['allowed']})")
    moved = sum(not r["ok"] for r in rows)
    print(f"\n{expected['label']}: {len(rows) - moved} of {len(rows)} headline numbers hold" + (f", {moved} MOVED" if moved else ""))
    return 1 if moved else 0


if __name__ == "__main__":
    sys.exit(main())
