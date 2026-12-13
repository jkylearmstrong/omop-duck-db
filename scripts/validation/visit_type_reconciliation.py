"""How the cohort changes when visit_type "inpatient" gains Emergency Room and Inpatient Visit (262) in 0.50.0.

    python scripts/validation/visit_type_reconciliation.py --db <omop.duckdb> [--min-cell 11] [--out visit_type_262.md]

Builds define_study_cohort() with the package defaults twice: the pre-0.50.0 rule (visit_type and outcome_visit_type
"inpatient_only", 9201) and the new one ("inpatient", 9201 and 262), and prints index stays, patients, stays with the
outcome and index stays by visit concept for each, with the difference. Counts only, small counts hidden. Keep the output
with the site's records; per-site counts do not go into the public repository. The study protocol already uses 9201 and
262, so the manuscript cohort is not affected."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import duckdb

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "python"))

from omop_etl.etl_reconciliation import visit_type_reconciliation


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", required=True)
    ap.add_argument("--min-cell", type=int, default=11)
    ap.add_argument("--out", help="write the table as markdown here (default: print it)")
    a = ap.parse_args(argv)
    with duckdb.connect(a.db, read_only=True) as con:
        rep = visit_type_reconciliation(con, min_cell=a.min_cell or None)
    cols = list(rep.columns)
    lines = ["# visit_type 'inpatient' with and without 262", "",
             "| " + " | ".join(cols) + " |", "| " + " | ".join("---" for _ in cols) + " |"]
    lines += ["| " + " | ".join(str(v) for v in r) + " |" for r in rep.itertuples(index=False)]
    text = "\n".join(lines) + "\n"
    if a.out:
        Path(a.out).write_text(text, encoding="utf-8")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
