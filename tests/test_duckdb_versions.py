"""The package supports DuckDB 1.x and 2.x in both languages; CI tests 2.x, and the paper's 1.5.6 path stays reproducible.

* ``pyproject.toml`` and ``python/requirements.txt`` allow ``duckdb>=1.0,<3.0``; ``DESCRIPTION`` imports ``duckdb (>= 1.0.0)``.
* Every CI job that installs R packages takes them from one dated Posit Package Manager snapshot that carries R duckdb 2.x
  (``DUCKDB_SNAPSHOT`` in ``.github/scripts/install_duckdb.R``), and so do the Dockerfiles; this test keeps that date the
  same everywhere it appears.
* The shallow-models paper's runs (C370 to C372) used duckdb 1.5.6. ``constraints/paper-duckdb.txt`` (Python),
  ``install_duckdb.R --paper`` (R) and the ``paper`` block of ``config/reference_env.json`` record it, and the CI job
  ``paper-duckdb-1x`` runs the suite on it.
* ``OMOP_EXPECT_DUCKDB`` (set by CI: a major such as ``2``, or an exact version such as ``1.5.6``) makes this test check
  that the installed Python duckdb is the line the job meant to test.
"""

import json
import os
import re
from pathlib import Path

import duckdb
import pytest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
SCRIPT = ROOT / ".github" / "scripts" / "install_duckdb.R"
PAPER_VERSION = "1.5.6"
# R duckdb 2.0.0 reached CRAN on 2026-10-23 (DuckDB 2.0.0 itself was released on 2026-10-21).
R_DUCKDB_2_ON_CRAN = "2026-10-23"
PPM_DATE = r"packagemanager\.posit\.co/cran/(?:__linux__/[^/\s\"']+/)?(\d{4}-\d{2}-\d{2})"


def _script_value(name):
    m = re.search(rf'^{name} <- "([^"]+)"$', SCRIPT.read_text(encoding="utf-8"), flags=re.M)
    assert m, f"install_duckdb.R must set {name}"
    return m.group(1)


def test_installed_python_duckdb_is_the_expected_line():
    want = os.environ.get("OMOP_EXPECT_DUCKDB")
    if not want:
        pytest.skip("OMOP_EXPECT_DUCKDB not set (only CI says which DuckDB line a job tests)")
    got = duckdb.__version__
    if "." in want:
        assert got == want, got
    else:
        assert got.split(".")[0] == want, got


def test_python_allows_duckdb_1_and_2():
    assert '"duckdb>=1.0,<3.0"' in (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert "duckdb>=1.0,<3.0" in (ROOT / "python" / "requirements.txt").read_text(encoding="utf-8").splitlines()


def test_description_allows_r_duckdb_1_and_2():
    desc = (ROOT / "DESCRIPTION").read_text(encoding="utf-8")
    assert re.search(r"^\s+duckdb \(>= 1\.0\.0\),?$", desc, flags=re.M), "DESCRIPTION must import duckdb (>= 1.0.0)"
    assert not re.search(r"duckdb \(< ?2", desc)


def test_paper_path_is_recorded_once_and_agrees():
    lines = [x.strip() for x in (ROOT / "constraints" / "paper-duckdb.txt").read_text(encoding="utf-8").splitlines()]
    assert f"duckdb=={PAPER_VERSION}" in lines
    assert _script_value("PAPER_VERSION") == PAPER_VERSION
    assert _script_value("PAPER_SNAPSHOT") < "2026-10-21", "the paper snapshot must predate DuckDB 2.0"
    ref = json.loads((ROOT / "config" / "reference_env.json").read_text(encoding="utf-8"))
    assert ref["paper"]["versions"]["duckdb"] == PAPER_VERSION
    assert ref["versions"]["duckdb"].split(".")[0] == "2"
    assert ref["compatible_ranges"]["duckdb"] == ">=1.0,<3.0"


def test_snapshot_carries_duckdb_2():
    assert _script_value("DUCKDB_SNAPSHOT") >= R_DUCKDB_2_ON_CRAN
    assert _script_value("DUCKDB_AT_LEAST") == "2.0.0"


def test_every_r_install_in_ci_uses_the_snapshot():
    date = _script_value("DUCKDB_SNAPSHOT")
    for wf in sorted(WORKFLOWS.glob("*.y*ml")):
        text = wf.read_text(encoding="utf-8")
        # An install.packages() call that names duckdb would take whatever the runner's repository has.
        for call in re.findall(r"install\.packages\(c\(([^)]*)\)", text):
            assert "'duckdb'" not in call and '"duckdb"' not in call, f"{wf.name} installs duckdb outside install_duckdb.R: {call}"
        if "install.packages(" in text and "Rscript" in text:
            assert "install_duckdb.R" in text, f"{wf.name} installs R packages without install_duckdb.R"
        if "setup-r-dependencies" in text:
            # pak only looks at the first repository that has a package, so the pak jobs take every R package from the
            # dated snapshot (RSPM), then check the duckdb they got.
            assert re.search(r"RSPM=https://packagemanager\.posit\.co/cran/(?:__linux__/[^/\s]+/)?" + date, text), wf.name
            assert "install_duckdb.R --check" in text, wf.name
        for other in re.findall(PPM_DATE, text):
            assert other == date, f"{wf.name} uses snapshot {other}, expected {date}"


@pytest.mark.parametrize("name", ["Dockerfile", "Dockerfile.dgx"])
def test_dockerfiles_take_r_packages_from_the_snapshot(name):
    path = ROOT / name
    if not path.exists():
        pytest.skip(f"no {name}")
    text = path.read_text(encoding="utf-8")
    date = _script_value("DUCKDB_SNAPSHOT")
    dates = re.findall(PPM_DATE, text) + re.findall(r"CRAN_SNAPSHOT=(\d{4}-\d{2}-\d{2})", text)
    assert all(d == date for d in dates), f"{name} uses snapshots {sorted(set(dates))}, expected {date}"
    assert 'v < "2.0.0"' not in text and '< "2.0.0")' not in text, f"{name} still requires R duckdb below 2.0"
    if name == "Dockerfile":
        assert date in dates
        assert 'stopifnot(v >= "2.0.0")' in text


def test_check_env_paper_holds_duckdb_exactly():
    import sys

    sys.path.insert(0, str(ROOT / "scripts"))
    import check_env

    ref = json.loads((ROOT / "config" / "reference_env.json").read_text(encoding="utf-8"))
    current = {r["component"]: r for r in check_env.compare_environment({**ref["versions"], "duckdb": "1.5.6"}, ref)}
    assert current["duckdb"]["compatible"] is True  # 1.x stays supported by the package
    paper = {r["component"]: r for r in check_env.compare_environment({**ref["versions"], "duckdb": "1.5.6"}, ref, paper=True)}
    assert paper["duckdb"]["status"] == "match" and paper["duckdb"]["pinned"] is True
    off = {r["component"]: r for r in check_env.compare_environment(dict(ref["versions"]), ref, paper=True)}
    assert off["duckdb"]["compatible"] is False  # 2.x is not the paper's environment


@pytest.mark.parametrize("value, expected", [(None, []), ("1", ["SET threads = 1"])])
def test_omop_duckdb_threads_sets_the_site_extraction_threads(tmp_path, monkeypatch, value, expected):
    """OMOP_DUCKDB_THREADS fixes DuckDB's thread count for a site's extraction (repeatable float sums); unset, DuckDB's default."""
    import sys

    sys.path.insert(0, str(ROOT / "python"))
    from omop_etl import study_run

    statements = []
    real_connect = duckdb.connect

    class Recorder:
        def __init__(self, con):
            self._con = con

        def execute(self, sql, *args, **kwargs):
            statements.append(sql)
            return self._con.execute(sql, *args, **kwargs)

        def __getattr__(self, name):
            return getattr(self._con, name)

    if value is None:
        monkeypatch.delenv("OMOP_DUCKDB_THREADS", raising=False)
    else:
        monkeypatch.setenv("OMOP_DUCKDB_THREADS", value)
    monkeypatch.setattr(duckdb, "connect", lambda *a, **k: Recorder(real_connect(*a, **k)))
    with pytest.raises(duckdb.Error):  # no site database here: the extraction stops at ATTACH, after the thread setting
        study_run._site_frame(tmp_path, "nosite", start="2020-01-01", end="2020-12-31", params={}, profile=None, pinned=None,
                              ruca=None, sdi=None, cuts=None, address_table=None, transfer_source_values=(), feature_kwargs={},
                              work=tmp_path)
    assert [s for s in statements if s.startswith("SET threads")] == expected
    assert statements and "ATTACH" in statements[-1]
