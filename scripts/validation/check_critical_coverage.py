"""Fail when a critical module's line coverage falls below its floor (validation checklist M5a).

Run after ``pytest --cov=python/omop_etl`` (it reads the ``.coverage`` data file):

    python scripts/validation/check_critical_coverage.py

The floors are set about three points under the coverage each module had in a local run of the whole suite on 2026-12-13 (the
CI job installs more optional packages and covers at least as much), so the check stops coverage from slipping without failing
on today's code. The goal for these modules is 90% (validation checklist section 6). Raise a floor when tests are added; lower one only with a reason in the pull request.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

# module (relative to the repository) -> minimum line coverage in percent
FLOORS: dict[str, float] = {
    "python/omop_etl/survival.py": 84.0,
    "python/omop_etl/propensity.py": 85.0,
    "python/omop_etl/model_ablation.py": 94.0,
    "python/omop_etl/telemetry.py": 88.0,
    "python/omop_etl/omcp_server.py": 90.0,
    "python/omop_etl/disclosure.py": 90.0,
    "python/omop_etl/federated_survival.py": 80.0,
    "python/omop_etl/cohort.py": 89.0,
    "python/omop_etl/etl_reconciliation.py": 95.0,
}


def measured(data_file: str) -> dict[str, float]:
    import coverage

    cov = coverage.Coverage(data_file=data_file)
    cov.load()
    root = Path.cwd().resolve()
    out = {}
    for f in cov.get_data().measured_files():
        rel = Path(f).resolve()
        try:
            key = rel.relative_to(root).as_posix()
        except ValueError:
            continue
        if key in FLOORS:
            _, statements, _, missing, _ = cov.analysis2(f)
            out[key] = 100.0 * (len(statements) - len(missing)) / len(statements) if statements else 100.0
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--data-file", default=".coverage")
    a = ap.parse_args(argv)
    got = measured(a.data_file)
    failed = False
    for mod, floor in FLOORS.items():
        pct = got.get(mod)
        if pct is None:
            print(f"MISSING {mod}: not in the coverage data")
            failed = True
            continue
        ok = pct + 1e-9 >= floor
        failed |= not ok
        print(f"{'ok  ' if ok else 'FAIL'} {mod}: {pct:.1f}% (floor {floor:.0f}%)")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
