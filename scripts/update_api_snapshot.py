"""Rewrites the API snapshots that the API-freeze tests compare against.

    python scripts/update_api_snapshot.py          # rewrite both snapshots from NAMESPACE and omop_etl.__all__
    python scripts/update_api_snapshot.py --check  # exit 1 if either snapshot is out of date (what the tests check)

The R snapshot is ``tests/testthat/api/NAMESPACE-exports.txt`` (every ``export()`` of ``NAMESPACE``); the Python one is
``tests/api/omop_etl-all.txt`` (``omop_etl.__all__``). ``tests/api/experimental.txt`` lists the exports outside the stable API. Run it only for a deliberate API change, and say in NEWS.md what was
added or removed: a removed name breaks code at other sites.

It also rewrites the export counts in the R/Python parity paragraph of ``vignettes/status_and_roadmap.Rmd`` (the text between
``<!-- api-counts ... -->`` and ``<!-- /api-counts -->``) from the snapshots, so the doc never restates stale numbers by hand.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
R_SNAPSHOT = ROOT / "tests" / "testthat" / "api" / "NAMESPACE-exports.txt"
PY_SNAPSHOT = ROOT / "tests" / "api" / "omop_etl-all.txt"
PARITY_DOC = ROOT / "vignettes" / "status_and_roadmap.Rmd"
EXPERIMENTAL = ROOT / "tests" / "api" / "experimental.txt"
#: Exports defined here are outside the stable API: deep models and the study pipeline. Modules that are not exported at the top level
#: (blend_bundle, champion, challenger, registry, encounter_fields) are experimental too.
EXPERIMENTAL_MODULES = ("deep_dataset", "deep_models", "study_run", "study_report", "study_relabel", "manuscript", "manuscript_document",
                        "manuscript_report", "manuscript_tables", "preflight")
EXPERIMENTAL_CONSTANTS = ("PROTOCOL_COHORT_PARAMS", "STUDY_DECISIONS", "STUDY_PRESETS")  # of study_run; a constant has no __module__
COUNTS_RE = re.compile(r"(<!-- api-counts[^>]*-->)(.*?)(<!-- /api-counts -->)", flags=re.S)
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


def experimental_exports() -> list[str]:
    """Names of ``omop_etl.__all__`` that are not part of the stable API. An R export with the same name is experimental too."""
    names = py_exports()
    import omop_etl

    modules = {f"omop_etl.{m}" for m in EXPERIMENTAL_MODULES}
    return [n for n in names if n in EXPERIMENTAL_CONSTANTS or getattr(getattr(omop_etl, n), "__module__", None) in modules]


def read_snapshot(path: Path) -> list[str]:
    return [ln.strip() for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip() and not ln.startswith("#")]


def render(names: list[str], what: str, src: str) -> str:
    return HEADER.format(what=what, src=src) + "\n".join(names) + "\n"


def counts_text(r_names: list[str], py_names: list[str]) -> str:
    shared = len(set(r_names) & set(py_names))
    return (f"the R package exports {len(r_names)} names and `omop_etl` {len(py_names)}; {shared} names are the same in "
            "both")


def render_parity_doc(text: str, r_names: list[str], py_names: list[str]) -> str:
    """``text`` with the counts between the api-counts markers regenerated; raises if the markers are missing."""
    if not COUNTS_RE.search(text):
        raise ValueError(f"{PARITY_DOC.name}: no <!-- api-counts --> ... <!-- /api-counts --> span to update")
    return COUNTS_RE.sub(lambda m: m.group(1) + counts_text(r_names, py_names) + m.group(3), text, count=1)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", action="store_true", help="report differences and exit 1 instead of rewriting")
    a = ap.parse_args(argv)
    targets = [(R_SNAPSHOT, r_exports(), "R package exports", "NAMESPACE"),
               (PY_SNAPSHOT, py_exports(), "Python package omop_etl", "omop_etl.__all__")]
    experimental = experimental_exports()
    targets.append((EXPERIMENTAL, experimental, "exports outside the stable API (R and Python)", "EXPERIMENTAL_MODULES in scripts/update_api_snapshot.py"))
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
    # the parity doc's counts follow the snapshots (as written above, or as they stand in --check mode)
    r_names, py_names = read_snapshot(R_SNAPSHOT), read_snapshot(PY_SNAPSHOT)
    doc = PARITY_DOC.read_text(encoding="utf-8")
    new_doc = render_parity_doc(doc, r_names, py_names)
    if new_doc != doc:
        stale = True
        print(f"{PARITY_DOC.relative_to(ROOT)}: export counts -> {counts_text(r_names, py_names)}")
        if not a.check:
            PARITY_DOC.write_text(new_doc, encoding="utf-8")
    return 1 if (a.check and stale) else 0


if __name__ == "__main__":
    raise SystemExit(main())
