"""Builds a synthetic DuckDB OMOP CDM for the OMCP read-only demo.

Reuses ``scripts/atlas/make_cdm.py`` and stamps ``cdm_source`` as a synthetic
demo fixture so ``run_omcp.sh`` can refuse non-demo databases.

    python scripts/omcp/make_demo_cdm.py scripts/omcp/data/demo_cdm.duckdb
"""
import sys
from pathlib import Path

import duckdb

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "scripts" / "atlas"))
sys.path.insert(0, str(REPO_ROOT / "python"))

import make_cdm as atlas_make_cdm  # noqa: E402
from omop_etl.build_omop_cdm import materialize_vocabulary  # noqa: E402

DEMO_SOURCE_NAME = "omop-duck-db synthetic demo"
DEMO_SOURCE_ABBR = "SYNTHETIC_DEMO"


def main(path: str) -> None:
    atlas_make_cdm.main(path)
    con = duckdb.connect(path)
    try:
        materialize_vocabulary(con)
        con.execute("DELETE FROM cdm_source")
        con.execute(
            "INSERT INTO cdm_source "
            "(cdm_source_name, cdm_source_abbreviation, cdm_holder, source_description, "
            "cdm_etl_reference, source_release_date, cdm_release_date, cdm_version, "
            "cdm_version_concept_id, vocabulary_version) "
            "VALUES (?, ?, 'omop-duck-db', 'Synthetic demo CDM for OMCP (no real patients)', "
            "'scripts/omcp/make_demo_cdm.py', DATE '2020-01-01', DATE '2020-01-01', 'v5.4', 756265, 'v5.0')",
            [DEMO_SOURCE_NAME, DEMO_SOURCE_ABBR],
        )
        con.execute("CHECKPOINT")
    finally:
        con.close()


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "scripts/omcp/data/demo_cdm.duckdb")
