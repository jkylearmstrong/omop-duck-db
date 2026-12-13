"""Write the source-to-target reconciliation of an OMOP build as markdown (validation checklist M3b).

    python scripts/validation/etl_reconciliation.py --source-dir <pcornet dir> --db <omop.duckdb> \
        [--manifest run_manifest.json] --out etl_reconciliation.md

Counts only: no row values, ids or patient data are written. Keep the output with the site's records; per-site counts do not
go into the public repository."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import duckdb
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "python"))

from omop_etl.etl_reconciliation import (
    date_audit_from_manifest,
    etl_reconciliation_report,
)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--source-dir", required=True)
    ap.add_argument("--db", required=True)
    ap.add_argument("--manifest", help="run_manifest.json of the build (for rows dropped for having no date)")
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    audit = date_audit_from_manifest(a.manifest) if a.manifest else None
    with duckdb.connect(a.db, read_only=True) as con:
        rep = etl_reconciliation_report(a.source_dir, con, date_audit=audit)
    cols = [c for c in rep.columns if c != "one_to_one"]
    lines = ["# ETL source-to-target reconciliation", "",
             ("Status values: ok (every row explained), orphans (extra rows belong to people missing from person), check "
              "(rows not explained), not reconciled (a source that expands rows)."), "",
             "| " + " | ".join(cols) + " |", "| " + " | ".join("---" for _ in cols) + " |"]
    for r in rep[cols].itertuples(index=False):
        lines.append("| " + " | ".join("" if v is None or pd.isna(v) else str(int(v)) if isinstance(v, float) else str(v) for v in r) + " |")
    if audit is None:
        lines += ["", "No run manifest given: rows dropped for having no date show as unexplained."]
    Path(a.out).write_text("\n".join(lines) + "\n", encoding="utf-8")
    bad = rep[(rep["source"] == "TOTAL") & (rep["status"] == "check")]
    print(f"wrote {a.out}; {len(bad)} target table(s) with unexplained rows")
    return 1 if len(bad) else 0


if __name__ == "__main__":
    raise SystemExit(main())
