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


def test_the_experimental_list_matches_the_modules():
    """Deep models and study helpers are exported but not stable; the README and the roadmap point to this list."""
    listed = snap.read_snapshot(snap.EXPERIMENTAL)
    assert listed == snap.experimental_exports(), HINT
    assert {"deep_study_tables", "run_study", "manuscript_table1"} <= set(listed)
    assert not {"build_schema", "etl_pcornet", "extract_charlson_index", "define_study_cohort"} & set(listed)
    for doc in (ROOT / "README.md", snap.PARITY_DOC):
        assert "tests/api/experimental.txt" in doc.read_text(encoding="utf-8")


def test_every_python_export_exists():
    sys.path.insert(0, str(ROOT / "python"))
    import omop_etl

    missing = [n for n in omop_etl.__all__ if not hasattr(omop_etl, n)]
    assert not missing, f"omop_etl.__all__ lists names the package does not define: {missing}"


def test_parity_doc_counts_come_from_the_snapshots():
    r_names, py_names = snap.read_snapshot(snap.R_SNAPSHOT), snap.read_snapshot(snap.PY_SNAPSHOT)
    doc = snap.PARITY_DOC.read_text(encoding="utf-8")
    assert snap.render_parity_doc(doc, r_names, py_names) == doc, (
        f"the export counts in {snap.PARITY_DOC.name} differ from the API snapshots: run `python scripts/update_api_snapshot.py`")
    assert snap.counts_text(["a", "b"], ["b", "c", "d"]) in snap.render_parity_doc(
        "x <!-- api-counts -->old<!-- /api-counts --> y", ["a", "b"], ["b", "c", "d"])
    assert "2 names and `omop_etl` 3; 1 names" in snap.counts_text(["a", "b"], ["b", "c", "d"])


def test_snapshot_script_check_mode_passes_on_a_clean_tree():
    assert snap.main(["--check"]) == 0


def test_pkgdown_reference_covers_all_rd_topics():
    """Every non-internal man/*.Rd topic must appear in _pkgdown.yml reference contents."""
    import re
    import yaml

    pkgdown = yaml.safe_load((ROOT / "_pkgdown.yml").read_text(encoding="utf-8"))
    listed: set[str] = set()
    for section in pkgdown.get("reference") or []:
        for item in section.get("contents") or []:
            if isinstance(item, str):
                listed.add(item)

    missing: list[str] = []
    for rd_path in sorted((ROOT / "man").glob("*.Rd")):
        text = rd_path.read_text(encoding="utf-8")
        if re.search(r"\\keyword\{internal\}", text):
            continue
        aliases = set(re.findall(r"\\alias\{([^}]+)\}", text))
        name_m = re.search(r"\\name\{([^}]+)\}", text)
        if name_m:
            aliases.add(name_m.group(1))
        if not (aliases & listed):
            missing.append(rd_path.stem)

    assert not missing, (
        f"Topics missing from _pkgdown.yml reference index (causes pkgdown::build_site failure): {missing}"
    )
