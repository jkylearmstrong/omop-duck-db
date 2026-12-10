"""Tests for the OMCP synthetic demo builder and safe configuration."""
import sys
from pathlib import Path

import duckdb

REPO_ROOT = Path(__file__).resolve().parents[1]
OMCP_DIR = REPO_ROOT / "scripts" / "omcp"


def test_omcp_env_pins_safe_defaults():
    env_text = (OMCP_DIR / "omcp.env").read_text(encoding="utf-8")
    kv = {}
    for line in env_text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        kv[k.strip()] = v.strip()

    assert kv["CDM_SCHEMA"] == "main"
    assert kv["VOCAB_SCHEMA"] == "main"
    assert kv["DB_READ_ONLY"] == "true"
    assert kv["ENABLE_LANGFUSE"] == "false"
    assert kv["MCP_TRANSPORT"] == "stdio"


def test_make_demo_cdm_stamps_source_and_materializes_vocab(tmp_path):
    sys.path.insert(0, str(OMCP_DIR))
    import make_demo_cdm  # noqa: E402

    db_path = tmp_path / "demo_cdm.duckdb"
    make_demo_cdm.main(str(db_path))
    assert db_path.exists()

    con = duckdb.connect(str(db_path), read_only=True)
    try:
        src = con.execute(
            "SELECT cdm_source_name, cdm_source_abbreviation FROM cdm_source"
        ).fetchall()
        assert src == [(make_demo_cdm.DEMO_SOURCE_NAME, make_demo_cdm.DEMO_SOURCE_ABBR)]

        views = con.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'main' AND table_type = 'VIEW'"
        ).fetchall()
        assert views == []

        person_n = con.execute("SELECT COUNT(*) FROM person").fetchone()[0]
        concept_n = con.execute("SELECT COUNT(*) FROM concept").fetchone()[0]
        assert person_n >= 14
        assert concept_n >= 10
    finally:
        con.close()
