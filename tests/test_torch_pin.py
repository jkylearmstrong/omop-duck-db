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


def test_dgx_block_holds_the_base_images_own_versions_and_the_rest_stays_on_the_main_reference():
    dgx = REF["dgx"]["versions"]
    base = {**REF["versions"], **dgx, "torch": dgx["torch"] + "a0+ecf3bae40a.nv25.01"}
    r = _rows(base, dgx=True)
    assert set(dgx) < set(r) and all(x["status"] == "match" for x in r.values())
    assert r["pyarrow"]["reference"] == REF["versions"]["pyarrow"]      # the package's own floor, not the base image's
    assert _rows({**base, "pyarrow": "17.0.0"}, dgx=True)["pyarrow"]["compatible"] is False


def test_r_duckdb_must_share_pythons_major_version():
    base = dict(REF["versions"])
    assert "duckdb (R)" not in _rows(base)                              # no R duckdb installed: nothing to compare
    assert _rows({**base, "duckdb": "2.0.1", "duckdb (R)": "2.0.0"})["duckdb (R)"]["status"] == "match"
    assert _rows({**base, "duckdb": "2.0.1", "duckdb (R)": "2.1.0"})["duckdb (R)"]["status"] == "compatible_drift"
    assert _rows({**base, "duckdb": "1.5.6", "duckdb (R)": "2.0.0"})["duckdb (R)"]["status"] == "incompatible"
    assert "duckdb (R)" not in _rows({**base, "duckdb (R)": "1.5.6"}, skip_r=True)


def test_the_probe_reports_every_reference_component():
    assert set(REF["versions"]) <= set(check_env.probe_local())


def test_dgx_image_has_the_challenger_libraries():
    text = (REPO_ROOT / "Dockerfile.dgx").read_text(encoding="utf-8")
    extras = re.search(r'omop-duck-db\[([a-z,\-]+)\]"', text).group(1).split(",")
    assert "gbm" in extras and "bundle" in extras
