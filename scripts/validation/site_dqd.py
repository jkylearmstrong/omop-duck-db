"""LT-06: DQD (the package's hand-written checks, the DQD 2.9.1 check catalog and its concept-level checks) on a site database,
read-only.

    python scripts/validation/site_dqd.py --db <omop site.duckdb> [--vocab <central_vocabulary.duckdb>] --out <private>.json
    python scripts/validation/site_dqd.py --pool <site1>.json <site2>.json ... [--classes <classes>.csv]

The site database is opened READ_ONLY through in-memory views (``_site_views.open_site``), so ``run_dqd_full`` sees its tables and,
with ``--vocab``, the central vocabulary that its vocabulary views point at (the concept-level and concept-domain checks need
``concept`` and ``concept_ancestor``). Nothing is written to the database.

The per-site JSON is the full DQD-shaped result and is PRIVATE (per-site counts). ``--pool`` prints only what the acceptance list
allows in the repository: one row per failing check name with the number of sites where it failed (not which), and the class from
``--classes`` (a CSV ``check_name,class`` with class ``data problem``, ``check problem`` or ``undecided``; default undecided). A
check counts once per site however many tables, fields or concepts it failed on.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import time
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "python"))
sys.path.insert(0, str(HERE))

from _site_views import open_site, skipped
from omop_etl.dqd_catalog import run_dqd_full

CLASSES = ("data problem", "check problem", "undecided")


def _failed(rows: list[dict]) -> list[dict]:
    return [r for r in rows if r.get("failed") or str(r.get("execution_status", "")).upper() in ("FAILED", "FAIL")]


def run(db: Path, vocab: Path | None) -> dict:
    t0 = time.time()
    con = open_site(db, vocab=vocab)
    try:
        res = run_dqd_full(con)
    finally:
        miss = skipped(con)
        con.close()
    rows = res.get("CheckResults", [])
    by_name = Counter(r.get("check_name") or r.get("checkName") for r in _failed(rows))
    return {"kind": "site_dqd", "version": 1, "vocab_attached": vocab is not None, "tables_not_exposed": miss,
            "n_checks": len(rows), "n_failed": sum(by_name.values()), "failed_by_check_name": dict(sorted(by_name.items())),
            "concept_level_checks": sum(1 for r in rows if r.get("check_level") == "CONCEPT"),
            "metadata": res.get("Metadata", {}), "check_results": rows, "seconds": round(time.time() - t0, 1)}


def pool(paths: list[Path], classes_csv: Path | None) -> str:
    res = [json.loads(p.read_text(encoding="utf-8")) for p in paths]
    classes: dict[str, str] = {}
    if classes_csv is not None:
        with open(classes_csv, newline="", encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                c = r["class"].strip().lower()
                if c not in CLASSES:
                    raise SystemExit(f"{classes_csv}: class {r['class']!r} is not one of {CLASSES}")
                classes[r["check_name"].strip()] = c
    sites = Counter(name for r in res for name in r["failed_by_check_name"])
    run_anywhere = sorted({(c.get("check_name") or c.get("checkName")) for r in res for c in r["check_results"]})
    concept = "yes" if all(r["concept_level_checks"] for r in res) else "not at every site"
    vocab = "yes" if all(r["vocab_attached"] for r in res) else "no"
    lines = [f"DQD pooled over {len(res)} site(s); concept-level checks run: {concept}; vocabulary attached at every site: {vocab}.",
             (f"Check names run: {len(run_anywhere)}; failing at one site or more: {len(sites)}; "
              f"clean at every site: {'yes' if not sites else 'no'}."), "",
             "| check name | sites where it failed | class |", "| --- | --- | --- |"]
    for name, k in sorted(sites.items(), key=lambda kv: (-kv[1], kv[0])):
        lines.append(f"| {name} | {k} of {len(res)} | {classes.get(name, 'undecided')} |")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db")
    ap.add_argument("--vocab")
    ap.add_argument("--out", help="private per-site JSON")
    ap.add_argument("--pool", nargs="+", type=Path)
    ap.add_argument("--classes", type=Path, help="CSV check_name,class for --pool")
    a = ap.parse_args(argv)
    if a.pool:
        print(pool(a.pool, a.classes))
        return 0
    if not (a.db and a.out):
        ap.error("--db and --out are needed (or --pool)")
    res = run(Path(a.db), Path(a.vocab) if a.vocab else None)
    Path(a.out).write_text(json.dumps(res, indent=2, default=str), encoding="utf-8")
    print(f"wrote {a.out} (private): {res['n_checks']} checks, {res['n_failed']} failed, "
          f"{len(res['failed_by_check_name'])} failing check names, {res['concept_level_checks']} concept-level, "
          f"tables not exposed: {len(res['tables_not_exposed'])}, {res['seconds']} s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
