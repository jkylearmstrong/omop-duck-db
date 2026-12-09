#!/usr/bin/env python3
"""Check or refresh the bundled DataQualityDashboard concept-level table (inst/extdata/dqd).

    python scripts/refresh_dqd_concept_level.py --tag v2.9.1            # download, compare with the bundled copy, change nothing
    python scripts/refresh_dqd_concept_level.py --tag v2.10.0 --write   # replace the bundled copy and source.json

The table comes unchanged from OHDSI/DataQualityDashboard (Apache-2.0), file inst/csv/OMOP_CDMv5.4_Concept_Level.csv at the
given tag. After --write, re-run the official DQD on the planted fixture (.github/workflows/dqd-official.yml) and update the
golden counts in tests/test_dqd_concept_level.py and tests/testthat/test-dqd-concept-level.R.
"""

from __future__ import annotations

import argparse
import csv
import datetime
import hashlib
import io
import json
import sys
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
DIR = REPO / "inst" / "extdata" / "dqd"
NAME = "OMOP_CDMv5.4_Concept_Level.csv"
UPSTREAM = "inst/csv/OMOP_CDMv5.4_Concept_Level.csv"
CHECKS = {"plausibleGender": "plausibleGender", "plausibleGenderUseDescendants": "plausibleGenderUseDescendants",
          "plausibleUnitConceptIds": "plausibleUnitConceptIdsThreshold"}   # check -> the column DQD filters on


def counts(data: bytes) -> dict[str, int]:
    rows = list(csv.DictReader(io.StringIO(data.decode("utf-8"))))
    return {k: sum(1 for r in rows if (r.get(col) or "").strip()) for k, col in CHECKS.items()}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tag", required=True, help="DataQualityDashboard git tag, e.g. v2.9.1")
    ap.add_argument("--write", action="store_true", help="replace the bundled table and source.json")
    ap.add_argument("--timeout", type=float, default=60.0)
    a = ap.parse_args(argv)
    url = f"https://raw.githubusercontent.com/OHDSI/DataQualityDashboard/{a.tag}/{UPSTREAM}"
    with urllib.request.urlopen(url, timeout=a.timeout) as r:   # noqa: S310 - fixed https host
        new = r.read()
    sha = hashlib.sha256(new).hexdigest()
    old = (DIR / NAME).read_bytes() if (DIR / NAME).exists() else b""
    meta = json.loads((DIR / "source.json").read_text(encoding="utf-8")) if (DIR / "source.json").exists() else {}
    before, after = counts(old) if old else {}, counts(new)
    print(f"{a.tag}: {len(new)} bytes, sha256 {sha}")
    print(f"bundled: {meta.get('tag', '?')}, sha256 {meta.get('sha256', '?')}")
    for k in CHECKS:
        print(f"  {k}: {before.get(k, 0)} -> {after[k]} rows")
    if not a.write:
        same = sha == meta.get("sha256") and hashlib.sha256(old).hexdigest() == sha
        print("identical to the bundled copy" if same else "DIFFERENT from the bundled copy (use --write to replace it)")
        return 0 if same else 1
    (DIR / NAME).write_bytes(new)
    meta.update({"package": "DataQualityDashboard", "version": a.tag.lstrip("v"), "tag": a.tag, "upstream_path": UPSTREAM,
                 "url": url, "file": NAME, "sha256": sha, "license": "Apache-2.0",
                 "retrieved": datetime.date.today().isoformat()})
    (DIR / "source.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {DIR / NAME} and source.json; update PROVENANCE.md's version line and the golden counts")
    return 0


if __name__ == "__main__":
    sys.exit(main())
