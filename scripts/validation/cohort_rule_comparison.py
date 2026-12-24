#!/usr/bin/env python3
"""How many stays and patients each version of a cohort rule moves, read-only, before anyone reruns a study.

The versions file (JSON) maps a label to the ``define_study_cohort`` options that version changes; the first one is the reference:

    {"today": {}, "drug codes": {"diabetes_drug_rule": "atc_a10"}}

    python scripts/validation/cohort_rule_comparison.py --db-dir <dir> --sites a b c --versions versions.json --start 2017-01-01 --end 2022-09-30 \\
        [--run-json Study_run.json] --private private/counts.json --out summary.md

``--run-json`` takes the other cohort options, the observation period cap and the transfer values from a run record; without it they are
``PROTOCOL_COHORT_PARAMS``. The summary holds totals over all sites, and a total from 1 to 10 prints as "<11". The private file holds counts per site.
Every eligible stay in the window counts, before one stay per patient is drawn. Exit code 2: stopped at ``--max-minutes``.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import warnings
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _site_views import min_cell, open_site

COLUMNS = ("stays", "patients", "stays_in", "patients_in", "stays_out", "patients_out")
#: Set by this script, so neither a run record nor a version may set them.
_OWN = {"sample_stay_rule", "sampling_rule", "random_state", "random_seed", "materialise", "attrition", "min_admit_date", "max_admit_date",
        "study_window", "table_name", "schema", "persist_keys"}


def compare_versions(con: Any, versions: Mapping[str, Mapping[str, Any]], params: Mapping[str, Any], start: str, end: str) -> dict[str, dict[str, int]]:
    """Counts of each version at one site, and what enters and leaves against the first version."""
    from omop_etl import define_study_cohort

    got: dict[str, tuple[set, set]] = {}
    for name, change in versions.items():
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            d = define_study_cohort(con, **{**params, **change}, materialise=False, attrition=False, sample_stay_rule="all",
                                    min_admit_date=start, max_admit_date=end)
        got[name] = set(d["visit_occurrence_id"]), set(d["subject_id"])
    stays, people = got[next(iter(versions))]
    return {k: dict(zip(COLUMNS, (len(v), len(p), len(v - stays), len(p - people), len(stays - v), len(people - p)))) for k, (v, p) in got.items()}


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db-dir", required=True, type=Path)
    ap.add_argument("--sites", required=True, nargs="+")
    ap.add_argument("--versions", required=True, type=Path)
    ap.add_argument("--start", required=True)
    ap.add_argument("--end", required=True)
    ap.add_argument("--run-json", type=Path)
    ap.add_argument("--private", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--max-minutes", type=float, default=55)
    a = ap.parse_args(argv)
    from omop_etl import PROTOCOL_COHORT_PARAMS

    versions = json.loads(a.versions.read_text(encoding="utf-8"))
    if not isinstance(versions, dict) or len(versions) < 2 or not all(isinstance(v, dict) for v in versions.values()):
        ap.error("--versions must map two or more labels to their options")
    if any(_OWN & set(v) for v in versions.values()):
        ap.error(f"a version cannot set {', '.join(sorted(_OWN))}")
    run = json.loads(a.run_json.read_text(encoding="utf-8")) if a.run_json else {}
    params = {k: v for k, v in (run.get("cohort_params") or PROTOCOL_COHORT_PARAMS).items() if k not in _OWN}
    vocab = a.db_dir / "central_vocabulary.duckdb"
    t0, by_site, stopped = time.time(), [], False
    for i, s in enumerate(a.sites, 1):
        if time.time() - t0 > a.max_minutes * 60:
            stopped = True
            break
        con = open_site(a.db_dir / f"omop_{s}.duckdb", vocab=vocab if vocab.exists() else None,
                        observation_period_cap=(run.get("observation_period_cap") or {}).get("cap"), transfer_source_values=run.get("transfer_source_values") or ())
        try:
            by_site.append({"site": s, "counts": compare_versions(con, versions, params, a.start, a.end)})
        finally:
            con.close()
        print(f"database {i} of {len(a.sites)} done at {time.time() - t0:.0f} s", flush=True)
    for p in (a.private, a.out):
        p.parent.mkdir(parents=True, exist_ok=True)
    a.private.write_text(json.dumps(by_site, indent=1), encoding="utf-8")
    out = ["# Cohort rule comparison", "", *(["STOPPED at the time limit: the totals cover only some of the sites.", ""] if stopped else []),
           f"Totals over {len(by_site)} of {len(a.sites)} sites. Eligible stays in the window, before one stay per patient is drawn.", "",
           "| Version | Stays | Patients | Stays entering | New patients | Stays leaving | Patients leaving |", "| --- | --- | --- | --- | --- | --- | --- |"]
    out += [f"| {k} | " + " | ".join(min_cell(sum(r["counts"][k][c] for r in by_site)) for c in COLUMNS) + " |" for k in versions]
    a.out.write_text("\n".join(out) + "\n", encoding="utf-8")
    return 2 if stopped else 0


if __name__ == "__main__":
    sys.exit(main())
