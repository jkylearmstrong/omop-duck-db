"""Both images run R and Python: ./Dockerfile (CBE, amd64 + arm64) and Dockerfile.dgx (DGX Spark, NGC CUDA torch).

R is pinned to one version in both images and in config/reference_env.json (CI checks the built images against it). R >= 4.5 is
needed for OHDSI PatientLevelPrediction / DeepPatientLevelPrediction, which both images can add with --build-arg WITH_DEEPPLP=true.
"""

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REF = json.loads((ROOT / "config" / "reference_env.json").read_text(encoding="utf-8"))
DOCKERFILE = (ROOT / "Dockerfile").read_text(encoding="utf-8")
DGX = (ROOT / "Dockerfile.dgx").read_text(encoding="utf-8")


def _arg(text, name):
    m = re.search(rf"^ARG {name}=(\S+)$", text, flags=re.M)
    assert m, f"ARG {name}= not found"
    return m.group(1)


def _ver(v):
    return tuple(int(x) for x in v.split("."))


def test_r_pinned_the_same_everywhere_and_new_enough_for_deepplp():
    r = REF["versions"]["R"]
    assert "R" in REF["pinned"]
    assert _arg(DOCKERFILE, "R_VERSION") == r
    assert _arg(DGX, "R_VERSION") == r
    assert _ver(r) >= (4, 5, 0), r
    assert DOCKERFILE.count("FROM rocker/r-ver:${R_VERSION}") == 2  # builder and runtime stages


def test_dgx_r_packages_come_from_the_duckdb_snapshot():
    script = (ROOT / ".github" / "scripts" / "install_pinned_duckdb.R").read_text(encoding="utf-8")
    date = re.search(r'^DUCKDB_SNAPSHOT <- "(\d{4}-\d{2}-\d{2})"$', script, flags=re.M).group(1)
    assert _arg(DGX, "CRAN_SNAPSHOT") == date
    assert f"__linux__/noble/{date}" in DOCKERFILE


def test_deepplp_is_opt_in_and_the_same_release_in_both_images():
    assert _arg(DOCKERFILE, "WITH_DEEPPLP") == "false"
    assert _arg(DGX, "WITH_DEEPPLP") == "false"
    assert _arg(DOCKERFILE, "DEEPPLP_VERSION") == _arg(DGX, "DEEPPLP_VERSION")
    for text in (DOCKERFILE, DGX):
        assert "scripts/install_deepplp.sh" in text
        assert "RETICULATE_PYTHON=" in text
        assert "RENV_ACTIVATE_PROJECT=FALSE" in text


def test_dgx_image_is_checked_with_r():
    wf = (ROOT / ".github" / "workflows" / "dgx-build.yml").read_text(encoding="utf-8")
    assert "--skip-r" not in wf
    assert "--skip-r" not in DGX
