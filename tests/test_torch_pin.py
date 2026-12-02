"""Torch in the reference environment: CPU wheel pinned in the Docker image, NGC build on the DGX, optional elsewhere."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import check_env  # noqa: E402

REF = json.loads((REPO_ROOT / "config" / "reference_env.json").read_text(encoding="utf-8"))


def _rows(actual, **kw):
    return {r["component"]: r for r in check_env.compare_environment(actual, REF, **kw)}


def test_reference_pins_torch_and_dockerfile_installs_that_version():
    cpu = REF["versions"]["torch"]
    assert re.fullmatch(r"\d+\.\d+\.\d+", cpu)
    assert "torch" in REF["optional"] and REF["dgx"]["versions"]["torch"]
    assert f'"torch=={cpu}"' in (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert f'"torch=={cpu}"' in (REPO_ROOT / ".github" / "workflows" / "live-db.yml").read_text(encoding="utf-8")
    assert "--dgx" in (REPO_ROOT / ".github" / "workflows" / "dgx-build.yml").read_text(encoding="utf-8")


def test_torch_missing_is_allowed_but_out_of_range_is_not():
    base = dict(REF["versions"])
    no_torch = {k: v for k, v in base.items() if k != "torch"}
    r = _rows(no_torch)["torch"]
    assert r["status"] == "missing" and r["compatible"] is True
    assert _rows({**base, "torch": "1.13.1"})["torch"]["compatible"] is False
    assert _rows({**base, "torch": REF["versions"]["torch"] + "+cpu"})["torch"]["status"] == "match"


def test_dgx_compares_against_the_ngc_build():
    ngc = REF["dgx"]["versions"]["torch"]
    actual = {**REF["versions"], "torch": ngc + "a0+ecf3bae40a.nv25.01"}
    r = _rows(actual, skip_r=True, skip_pinned_python=True, dgx=True)["torch"]
    assert r["reference"] == ngc and r["compatible"] is True
    # without --dgx the NGC build is in range but not the CPU pin
    assert _rows(actual, skip_r=True, skip_pinned_python=True)["torch"]["status"] == "compatible_drift"
