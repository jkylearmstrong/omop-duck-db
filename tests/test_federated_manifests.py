"""Tests for federated manifest verification before pooling."""
import json
import pytest

from omop_etl.federation import federated_meta_analysis, verify_federated_manifests


def test_verify_federated_manifests_matching_and_mismatch(tmp_path):
    m1 = {
        "packages": {"omop-duck-db": "0.48.0"},
        "cdm_version": "v5.4",
        "vocabulary_version": "v5.0 2026-01-01",
    }
    m2 = {
        "packages": {"omop-duck-db": "0.48.0"},
        "cdm_version": "v5.4",
        "vocabulary_version": "v5.0 2026-01-01",
    }
    res = federated_meta_analysis(
        estimates=[0.4, 0.6],
        std_errors=[0.1, 0.12],
        sites=["Site A", "Site B"],
        manifests={"Site A": m1, "Site B": m2},
    )
    assert len(res.data["manifests"]) == 2

    m2_bad_vocab = {**m2, "vocabulary_version": "v5.0 2025-01-01"}
    with pytest.raises(ValueError, match="vocabulary_version"):
        federated_meta_analysis(
            estimates=[0.4, 0.6],
            std_errors=[0.1, 0.12],
            sites=["Site A", "Site B"],
            manifests={"Site A": m1, "Site B": m2_bad_vocab},
        )

    f1 = tmp_path / "m1.json"
    f2 = tmp_path / "m2.json"
    f1.write_text(json.dumps(m1), encoding="utf-8")
    f2.write_text(json.dumps({**m2, "cdm_version": "v5.3"}), encoding="utf-8")
    with pytest.raises(ValueError, match="cdm_version"):
        verify_federated_manifests({"Site A": f1, "Site B": f2})
