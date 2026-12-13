"""Review item 51: when the encounter-fields step of ``etl_pcornet`` fails, the build goes on but says so (a warning, and a
status for the run manifest) instead of an info line. Register ET-20."""

from __future__ import annotations

import contextlib
import io
from pathlib import Path

import pytest
from omop_etl import encounter_fields
from omop_etl.build_omop_cdm import etl_pcornet

SAMPLE = Path(__file__).resolve().parent / "fixtures" / "pcornet_sample"


def _build(tmp_path, **kw):
    got = []
    with contextlib.redirect_stdout(io.StringIO()):
        etl_pcornet(str(SAMPLE), db_path=str(tmp_path / "x.duckdb"), build_schema_flag=True, data_cutoff="2025-01-01",
                    encounter_fields_callback=got.append, **kw)
    return got


def test_loaded_encounter_fields_are_reported(tmp_path):
    got = _build(tmp_path)
    assert len(got) == 1 and got[0]["status"] == "loaded" and "payer_primary" in got[0] and got[0]["matched"] > 0


def test_a_failed_encounter_fields_step_warns_and_is_reported(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise encounter_fields.EncounterFieldsError("planted failure")

    monkeypatch.setattr(encounter_fields, "backfill_encounter_fields", boom)
    with pytest.warns(UserWarning, match="encounter fields .* were not loaded"):
        got = _build(tmp_path)
    assert got == [{"status": "skipped", "error": "EncounterFieldsError"}]
