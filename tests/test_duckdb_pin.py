"""duckdb is pinned below 2.0 in both languages, and CI installs a version that honours the pin.

The paper's runs (C370/C371) used duckdb 1.5.6, so ``pyproject.toml`` pins ``duckdb>=1.0,<2.0`` to keep them
reproducible until the paper is out. The package itself also works on 2.x (CI job ``python-duckdb-next``). R carries the same bound in DESCRIPTION. CRAN's current R duckdb is 2.x, so every CI job that
installs R packages takes duckdb from one dated Posit Package Manager snapshot taken before duckdb 2.0; this test
keeps that date the same everywhere it appears.
"""

import re
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
SCRIPT = ROOT / ".github" / "scripts" / "install_pinned_duckdb.R"


def _major(version):
    return int(re.match(r"(\d+)", version).group(1))


def test_installed_python_duckdb_is_below_2():
    assert _major(duckdb.__version__) < 2, duckdb.__version__


def test_python_pins_agree():
    assert '"duckdb>=1.0,<2.0"' in (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert "duckdb>=1.0,<2.0" in (ROOT / "python" / "requirements.txt").read_text(encoding="utf-8").splitlines()


def test_description_pins_r_duckdb_below_2():
    desc = (ROOT / "DESCRIPTION").read_text(encoding="utf-8")
    assert re.search(r"^\s+duckdb \(< 2\.0\.0\),?$", desc, flags=re.M), "DESCRIPTION must import duckdb (< 2.0.0)"


def _snapshot_date():
    m = re.search(r'^DUCKDB_SNAPSHOT <- "(\d{4}-\d{2}-\d{2})"$', SCRIPT.read_text(encoding="utf-8"), flags=re.M)
    assert m, "install_pinned_duckdb.R must set DUCKDB_SNAPSHOT"
    return m.group(1)


def test_snapshot_predates_duckdb_2():
    # duckdb 2.0.0 was released on 2026-10-21; the snapshot must come from before it.
    assert _snapshot_date() < "2026-10-21"


def test_every_r_install_in_ci_honours_the_pin():
    date = _snapshot_date()
    for wf in sorted(WORKFLOWS.glob("*.y*ml")):
        text = wf.read_text(encoding="utf-8")
        # An install.packages() call that names duckdb would take CRAN's current 2.x.
        for call in re.findall(r"install\.packages\(c\(([^)]*)\)", text):
            assert "'duckdb'" not in call and '"duckdb"' not in call, f"{wf.name} installs unpinned duckdb: {call}"
        if "install.packages(" in text and "Rscript" in text:
            assert "install_pinned_duckdb.R" in text, f"{wf.name} installs R packages without the duckdb pin"
        if "setup-r-dependencies" in text:
            # pak only looks at the first repository that has a package, so the pak jobs take their R packages from
            # the dated snapshot (RSPM) to satisfy DESCRIPTION's duckdb (< 2.0.0); then the job checks the result.
            assert re.search(r"RSPM=https://packagemanager\.posit\.co/cran/(?:__linux__/[^/\s]+/)?" + date, text), wf.name
            assert "install_pinned_duckdb.R --check" in text, wf.name
        for other in re.findall(r"packagemanager\.posit\.co/cran/(?:__linux__/[^/\s]+/)?(\d{4}-\d{2}-\d{2})", text):
            assert other == date, f"{wf.name} uses snapshot {other}, expected {date}"


def test_dockerfile_installs_r_duckdb_from_the_snapshot():
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    for call in re.findall(r"install\.packages\(c\(([^)]*)\)", text):
        assert '"duckdb"' not in call
    assert f"packagemanager.posit.co/cran/__linux__/noble/{_snapshot_date()}" in text
    assert 'stopifnot(v < "2.0.0")' in text
