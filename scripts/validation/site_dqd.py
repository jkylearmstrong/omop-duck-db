"""LT-06: DQD (the package's hand-written checks, the DQD 2.9.1 check catalog and its concept-level checks) on a site database,
read-only.

    python scripts/validation/site_dqd.py --db <omop site.duckdb> [--vocab <central_vocabulary.duckdb>] --out <private>.json \
        --site "Site A" --label C502
    python scripts/validation/site_dqd.py --pool <site1>.json <site2>.json ... [--classes <classes>.csv] [--allow-mixed]

The site database is opened READ_ONLY through in-memory views (``_site_views.open_site``), so ``run_dqd_full`` sees its tables and,
with ``--vocab``, the central vocabulary that its vocabulary views point at (the concept-level and concept-domain checks need
``concept`` and ``concept_ancestor``). Nothing is written to the database.

The per-site JSON is the full DQD-shaped result and is PRIVATE (per-site counts). ``--pool`` prints only what the acceptance list
allows in the repository: one row per failing check name with the number of sites where it failed (not which), and the class from
``--classes`` (a CSV ``check_name,class`` with class ``data problem``, ``check problem`` or ``undecided``; default undecided). A
check counts once per site however many tables, fields or concepts it failed on.

The pooled headline says "clean at every site" only when coverage was complete at every site: the vocabulary attached, the
concept-level checks run, and every table of the database exposed; otherwise it says which of these was missing and how many
sites it affected, and "no failing check among those run". Every per-site JSON records its provenance (``_site_views.stamp``);
``--pool`` refuses results not made the same way unless ``--allow-mixed``.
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

from _site_views import check_poolable, open_site, pool_header, skipped, stamp
from omop_etl.dqd_catalog import run_dqd_full

CLASSES = ("data problem", "check problem", "undecided")


def _failed(rows: list[dict]) -> list[dict]:
    return [r for r in rows if r.get("failed") or str(r.get("execution_status", "")).upper() in ("FAILED", "FAIL")]


def run(db: Path, vocab: Path | None, *, site: str = "Site X", label: str = "unlabelled") -> dict:
    t0 = time.time()
    prov = stamp(db, site=site, label=label, vocab=vocab, params={"vocab_attached": vocab is not None})
    con = open_site(db, vocab=vocab)
    try:
        res = run_dqd_full(con)
    finally:
        miss = skipped(con)
        con.close()
    rows = res.get("CheckResults", [])
    by_name = Counter(r.get("check_name") or r.get("checkName") for r in _failed(rows))
    return {"kind": "site_dqd", "version": 2, "provenance": prov, "vocab_attached": vocab is not None, "tables_not_exposed": miss,
            "n_checks": len(rows), "n_failed": sum(by_name.values()), "failed_by_check_name": dict(sorted(by_name.items())),
            "concept_level_checks": sum(1 for r in rows if r.get("check_level") == "CONCEPT"),
            "metadata": res.get("Metadata", {}), "check_results": rows, "seconds": round(time.time() - t0, 1)}


def pool(paths: list[Path], classes_csv: Path | None, *, allow_mixed: bool = False) -> str:
    res = [json.loads(p.read_text(encoding="utf-8")) for p in paths]
    problems = check_poolable(res, "site_dqd", allow_mixed=allow_mixed)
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
    n = len(res)
    gaps = {"vocabulary not attached": sum(1 for r in res if not r["vocab_attached"]),
            "concept-level checks not run": sum(1 for r in res if not r["concept_level_checks"]),
            "tables of the database not exposed": sum(1 for r in res if r.get("tables_not_exposed"))}
    concept = "yes" if not gaps["concept-level checks not run"] else "not at every site"
    vocab = "yes" if not gaps["vocabulary not attached"] else "no"
    if sites:
        clean = "no"
    elif any(gaps.values()):
        clean = ("no failing check among those run, but coverage was incomplete: "
                 + "; ".join(f"{g} at {k} of {n} site(s)" for g, k in gaps.items() if k))
    else:
        clean = "yes"
    lines = [f"DQD pooled over {n} site(s); concept-level checks run: {concept}; vocabulary attached at every site: {vocab}.",
             *pool_header(res, problems),
             (f"Check names run: {len(run_anywhere)}; failing at one site or more: {len(sites)}; "
              f"clean at every site: {clean}."), "",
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
    ap.add_argument("--site", help="anonymous site label, e.g. 'Site A' (recorded in the private JSON)")
    ap.add_argument("--label", help="run label, e.g. C502")
    ap.add_argument("--allow-mixed", action="store_true", help="--pool: pool results made differently, printing the problems")
    a = ap.parse_args(argv)
    if a.pool:
        print(pool(a.pool, a.classes, allow_mixed=a.allow_mixed))
        return 0
    if not (a.db and a.out and a.site and a.label):
        ap.error("--db, --out, --site and --label are needed (or --pool)")
    res = run(Path(a.db), Path(a.vocab) if a.vocab else None, site=a.site, label=a.label)
    Path(a.out).write_text(json.dumps(res, indent=2, default=str), encoding="utf-8")
    print(f"wrote {a.out} (private): {res['n_checks']} checks, {res['n_failed']} failed, "
          f"{len(res['failed_by_check_name'])} failing check names, {res['concept_level_checks']} concept-level, "
          f"tables not exposed: {len(res['tables_not_exposed'])}, {res['seconds']} s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
