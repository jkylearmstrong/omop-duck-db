"""Verify package and runtime versions agree across DESCRIPTION, pyproject.toml, Dockerfiles, and reference_env.json."""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _extract(pattern: str, text: str, label: str) -> str:
    m = re.search(pattern, text, flags=re.M)
    assert m, f"Could not find {label}"
    return m.group(1)


def test_package_version_agrees_across_manifests():
    desc_ver = _extract(r"^Version:\s*([^\s]+)$", (ROOT / "DESCRIPTION").read_text(encoding="utf-8"), "DESCRIPTION Version")
    py_ver = _extract(r'^version\s*=\s*"([^"]+)"$', (ROOT / "pyproject.toml").read_text(encoding="utf-8"), "pyproject.toml version")
    etl_ver = _extract(r'^__version__\s*=\s*"([^"]+)"$', (ROOT / "python" / "omop_etl" / "__init__.py").read_text(encoding="utf-8"), "omop_etl.__version__")
    duck_ver = _extract(r'^__version__\s*=.*?"([^"]+)"\)$', (ROOT / "python" / "omop_duck_db" / "__init__.py").read_text(encoding="utf-8"), "omop_duck_db.__version__")
    assert desc_ver == py_ver == etl_ver == duck_ver


def test_dockerfile_and_reference_env_agree():
    ref = json.loads((ROOT / "config" / "reference_env.json").read_text(encoding="utf-8"))
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    dockerfile_dgx = (ROOT / "Dockerfile.dgx").read_text(encoding="utf-8")

    assert _extract(r"^ARG PYTHON_VERSION=([^\s]+)$", dockerfile, "Dockerfile PYTHON_VERSION") == ref["versions"]["python"]
    assert _extract(r"^ARG R_VERSION=([^\s]+)$", dockerfile, "Dockerfile R_VERSION") == ref["versions"]["R"]
    assert _extract(r'"torch==([^"]+)"', dockerfile, "Dockerfile torch") == ref["versions"]["torch"]
    assert _extract(r"^ARG NGC_TAG=([^\s]+)$", dockerfile_dgx, "Dockerfile.dgx NGC_TAG") == ref["dgx"]["ngc_tag"]


def test_duckdb_ranges_agree_across_manifests():
    ref = json.loads((ROOT / "config" / "reference_env.json").read_text(encoding="utf-8"))
    want_py = ref["compatible_ranges"]["duckdb"]
    assert want_py == ">=1.0,<3.0"
    assert f'"duckdb{want_py}"' in (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert f"duckdb{want_py}" in (ROOT / "python" / "requirements.txt").read_text(encoding="utf-8").splitlines()
    assert re.search(r"^\s+duckdb \(>= 1\.0\.0\),?$", (ROOT / "DESCRIPTION").read_text(encoding="utf-8"), flags=re.M)
