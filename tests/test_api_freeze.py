"""API freeze: the R exports (NAMESPACE) and the Python ``omop_etl.__all__`` must match their snapshots.

Sister sites write code against these names, so a removed or renamed one breaks their scripts and a new one becomes API that
has to be kept. ``python scripts/update_api_snapshot.py`` rewrites both snapshots; run it only for a deliberate change and note
the change in NEWS.md. The R side is checked here from the NAMESPACE text (no R needed) and again by testthat on the installed
package (tests/testthat/test-api-freeze.R).
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import update_api_snapshot as snap  # noqa: E402

HINT = "run `python scripts/update_api_snapshot.py` for a deliberate API change and note it in NEWS.md"


@pytest.mark.parametrize("which", ["R NAMESPACE", "Python omop_etl.__all__"])
def test_exports_match_the_api_snapshot(which):
    path, names = (snap.R_SNAPSHOT, snap.r_exports()) if which.startswith("R") else (snap.PY_SNAPSHOT, snap.py_exports())
    frozen = snap.read_snapshot(path)
    assert frozen == sorted(set(frozen)), f"{path.name} must be sorted and free of duplicates ({HINT})"
    removed = sorted(set(frozen) - set(names))
    added = sorted(set(names) - set(frozen))
    assert not removed, (f"{which}: names in the API snapshot are gone (a breaking change for sites that call them): {removed}. "
                         f"Restore them or keep a deprecated alias; if the removal is deliberate, {HINT}.")
    assert not added, f"{which}: new names are not in the API snapshot: {added}. If they are public API, {HINT}."


def test_every_python_export_exists():
    sys.path.insert(0, str(ROOT / "python"))
    import omop_etl

    missing = [n for n in omop_etl.__all__ if not hasattr(omop_etl, n)]
    assert not missing, f"omop_etl.__all__ lists names the package does not define: {missing}"


def test_snapshot_script_check_mode_passes_on_a_clean_tree():
    assert snap.main(["--check"]) == 0
