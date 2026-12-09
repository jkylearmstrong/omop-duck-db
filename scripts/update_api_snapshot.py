"""Rewrites the API snapshots that the API-freeze tests compare against.

    python scripts/update_api_snapshot.py          # rewrite both snapshots from NAMESPACE and omop_etl.__all__
    python scripts/update_api_snapshot.py --check  # exit 1 if either snapshot is out of date (what the tests check)

The R snapshot is ``tests/testthat/api/NAMESPACE-exports.txt`` (every ``export()`` of ``NAMESPACE``); the Python one is
``tests/api/omop_etl-all.txt`` (``omop_etl.__all__``). Run it only for a deliberate API change, and say in NEWS.md what was
added or removed: a removed name breaks code at other sites.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
R_SNAPSHOT = ROOT / "tests" / "testthat" / "api" / "NAMESPACE-exports.txt"
PY_SNAPSHOT = ROOT / "tests" / "api" / "omop_etl-all.txt"
HEADER = ("# API snapshot for the {what} (one name per line, sorted). The API-freeze test fails when {src} adds or drops a name\n"
          "# that this file does not. Update it with `python scripts/update_api_snapshot.py` only for a deliberate API change,\n"
          "# and note the change in NEWS.md (a removed name breaks code at other sites).\n")


def r_exports(namespace: Path = ROOT / "NAMESPACE") -> list[str]:
    names = re.findall(r"^export\((.+?)\)\s*$", namespace.read_text(encoding="utf-8"), flags=re.M)
    return sorted({n.strip().strip('"').strip("`") for n in names})


def py_exports() -> list[str]:
    sys.path.insert(0, str(ROOT / "python"))
    import omop_etl

    return sorted(set(omop_etl.__all__))


def read_snapshot(path: Path) -> list[str]:
    return [ln.strip() for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip() and not ln.startswith("#")]


def render(names: list[str], what: str, src: str) -> str:
    return HEADER.format(what=what, src=src) + "\n".join(names) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", action="store_true", help="report differences and exit 1 instead of rewriting")
    a = ap.parse_args(argv)
    targets = [(R_SNAPSHOT, r_exports(), "R package exports", "NAMESPACE"),
               (PY_SNAPSHOT, py_exports(), "Python package omop_etl", "omop_etl.__all__")]
    stale = False
    for path, names, what, src in targets:
        old = read_snapshot(path) if path.exists() else []
        added, removed = sorted(set(names) - set(old)), sorted(set(old) - set(names))
        if added or removed:
            stale = True
            print(f"{path.relative_to(ROOT)}: +{len(added)} {added[:20]} -{len(removed)} {removed[:20]}")
        if not a.check:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(render(names, what, src), encoding="utf-8")
    return 1 if (a.check and stale) else 0


if __name__ == "__main__":
    raise SystemExit(main())
