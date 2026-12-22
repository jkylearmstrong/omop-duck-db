"""The website's function index lists every help page, by task, and marks the experimental ones.

pkgdown stops when an exported help page is missing from ``_pkgdown.yml``, but the site is only built after a merge to main, so
a missing entry would first show there. These checks need no R.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

ROOT = Path(__file__).resolve().parents[1]
CONFIG = yaml.safe_load((ROOT / "_pkgdown.yml").read_text(encoding="utf-8"))
SECTIONS = {s.get("subtitle", s.get("title")): s["contents"] for s in CONFIG["reference"] if "contents" in s}
PARTS = [s["title"] for s in CONFIG["reference"] if "title" in s]
TOOLKITS = "Toolkits used across stages"  # guides only: their functions are listed under the stage they serve
START = "Start here"  # a shortcut: its entries are listed again in their own section
CONSTANTS = "Default values you can inspect or override"


def _alias_to_page() -> dict[str, str]:
    pages = {}
    for path in (ROOT / "man").glob("*.Rd"):
        text = path.read_text(encoding="utf-8")
        for alias in re.findall(r"^\\alias\{(.+?)\}", text, flags=re.M):
            pages[alias] = path.stem
    return pages


PAGE = _alias_to_page()


def test_every_entry_is_a_help_page_and_every_help_page_is_listed():
    listed = [c for contents in SECTIONS.values() for c in contents]
    unknown = sorted(set(listed) - set(PAGE))
    assert not unknown, f"_pkgdown.yml lists names without a help page: {unknown}"
    missing = sorted(set(PAGE.values()) - {PAGE[c] for c in listed})
    assert not missing, f"add these help pages to a section of _pkgdown.yml: {missing}"


def test_no_page_is_in_two_task_sections():
    pages = [PAGE[c] for title, contents in SECTIONS.items() if title not in (START, "Experimental") for c in contents]
    assert not {p for p in pages if pages.count(p) > 1}


def test_sections_are_named_for_tasks_not_releases():
    bad = [t for t in [*PARTS, *SECTIONS] if re.search(r"v?\d+\.\d+", t) or t.lower().startswith("other")]
    assert not bad, f"name these sections after a task: {bad}"


def test_experimental_section_matches_the_experimental_list():
    names = {ln.strip() for ln in (ROOT / "tests" / "api" / "experimental.txt").read_text(encoding="utf-8").splitlines()
             if ln.strip() and not ln.startswith("#")}
    exports = set(re.findall(r"^export\((.+?)\)", (ROOT / "NAMESPACE").read_text(encoding="utf-8"), flags=re.M))
    shown = {PAGE[c] for c in SECTIONS["Experimental"]} - {"manuscript"}  # the module's overview page, not an export
    assert shown == {PAGE[n] for n in names & exports}


def test_constants_are_apart_from_functions():
    constant = re.compile(r"[A-Z][A-Z0-9_]+")
    stray = [c for title, contents in SECTIONS.items() if title != CONSTANTS for c in contents if constant.fullmatch(c)]
    assert not stray, f"list constants under '{CONSTANTS}': {stray}"


def test_guides_and_functions_share_the_same_parts():
    titles = [a["title"] for a in CONFIG["articles"] if a["title"] != TOOLKITS]
    assert titles == [p for p in PARTS if p != START]


def test_every_guide_is_listed_once_and_old_addresses_redirect():
    guides = {p.stem for p in (ROOT / "vignettes").glob("*.Rmd")}
    listed = [c for a in CONFIG["articles"] for c in a["contents"]]
    assert sorted(listed) == sorted(guides)
    for old, new in CONFIG["redirects"]:
        page, _, anchor = new.partition("#")
        assert Path(old).stem not in guides and Path(page).stem in guides
        text = (ROOT / "vignettes" / f"{Path(page).stem}.Rmd").read_text(encoding="utf-8")
        ids = {re.sub(r"[^a-z0-9]+", "-", h.lower()).strip("-") for h in re.findall(r"^## (.+)$", text, flags=re.M)}
        assert anchor in ids, f"{new}: no such section"


def test_titles_are_not_numbered():
    """pkgdown renders titles as markdown, so "1. ETL" would become a list item inside the heading."""
    assert not [t for t in [*PARTS, *SECTIONS] if re.match(r"\d+\.\s", t)]


def test_start_here_functions_have_an_example_that_runs():
    without = []
    for entry in SECTIONS[START]:
        if entry == "omopduckdb-package":  # the package overview
            continue
        text = (ROOT / "man" / f"{PAGE[entry]}.Rd").read_text(encoding="utf-8")
        _, _, example = text.partition("\\examples{")
        if not example.strip() or example.lstrip().startswith("\\dontrun{"):
            without.append(entry)
    assert not without, f"add an example that runs in R CMD check (inst/examples/small_cdm.R has a small database): {without}"
