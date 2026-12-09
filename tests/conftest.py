"""Shared pytest fixtures for the ML-feature / omop-learn bridge tests.

Optional-dependency hook: set ``OMOP_LEARN_SRC`` to a checkout's ``src`` directory (e.g. a plain
``git clone https://github.com/clinicalml/omop-learn``) to run the omop-learn integration tests without
installing it. omop-learn's subpackages have no ``__init__.py``, so a source path is the most reliable way to
import them.
"""

import os
import subprocess
import sys
from pathlib import Path

os.environ.setdefault("MPLBACKEND", "Agg")  # headless: a CI runner's Tk install can be broken

import duckdb
import pandas as pd
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "python"))
if os.environ.get("OMOP_LEARN_SRC"):
    sys.path.append(os.environ["OMOP_LEARN_SRC"])

from omop_etl import build_schema  # noqa: E402


def import_or_skip(name: str):
    """``pytest.importorskip`` that also skips when the library is installed but cannot load.

    On Windows a PyTorch wheel without its VC++ / CUDA redistributables raises ``OSError: [WinError 1114] DLL
    initialization failed`` (not ``ImportError``), which ``importorskip`` would turn into a test error.
    """
    try:
        if name in ("torch", "onnxruntime") and sys.platform == "win32" and name not in sys.modules:
            # onnxruntime has the same failure mode on some runners. On CPU-only Windows hosts torch can die with a native access violation (SEH) while probing CUDA DLLs, which
            # no ``except`` can catch and which kills the whole pytest process. Probe in a child process first.
            probe = subprocess.run([sys.executable, "-c", f"import {name}"], capture_output=True)
            if probe.returncode != 0:
                pytest.skip(f"{name} cannot be imported on this host (probe exit code {probe.returncode})")
        return __import__(name)
    except (ImportError, OSError) as exc:
        pytest.skip(f"{name} is unavailable: {type(exc).__name__}: {exc}", allow_module_level=False)


def _insert_person(con, ids):
    for pid in ids:
        con.execute(
            "INSERT INTO person (person_id, gender_concept_id, year_of_birth, race_concept_id, "
            f"ethnicity_concept_id) VALUES ({pid}, {8532 if pid == 2 else 8507}, 1970, 8527, 38003564)"
        )


def _cond(con, oid, pid, cid, date, visit):
    v = "NULL" if visit is None else visit
    con.execute(
        "INSERT INTO condition_occurrence (condition_occurrence_id, person_id, condition_concept_id, "
        f"condition_start_date, condition_type_concept_id, visit_occurrence_id) VALUES ({oid}, {pid}, {cid}, DATE '{date}', 32020, {v})"
    )


def _drug(con, oid, pid, cid, date, visit):
    con.execute(
        "INSERT INTO drug_exposure (drug_exposure_id, person_id, drug_concept_id, drug_exposure_start_date, "
        f"drug_exposure_end_date, drug_type_concept_id, visit_occurrence_id) VALUES ({oid}, {pid}, {cid}, DATE '{date}', DATE '{date}', 32838, {visit})"
    )


def _proc(con, oid, pid, cid, date, visit):
    con.execute(
        "INSERT INTO procedure_occurrence (procedure_occurrence_id, person_id, procedure_concept_id, "
        f"procedure_date, procedure_type_concept_id, visit_occurrence_id) VALUES ({oid}, {pid}, {cid}, DATE '{date}', 32817, {visit})"
    )


def _visit(con, vid, pid, date):
    con.execute(
        "INSERT INTO visit_occurrence (visit_occurrence_id, person_id, visit_concept_id, visit_start_date, "
        f"visit_end_date, visit_type_concept_id) VALUES ({vid}, {pid}, 9202, DATE '{date}', DATE '{date}', 32827)"
    )


@pytest.fixture(scope="module")
def cdm_and_cohort(tmp_path_factory):
    """A tiny CDM plus a cohort parquet, small enough to verify by hand.

    Each record targets a failure mode: an event ON the index date, one AFTER it (leakage), one older than
    365 days, concept 0 (collides with the PAD token), a record with no visit id, a patient with two index
    rows, a patient with no events, and a cohort file deliberately not sorted by person.
    """
    tmp_path = tmp_path_factory.mktemp("mlfeat")
    con = duckdb.connect(":memory:")
    build_schema(con)
    _insert_person(con, [1, 2, 3])

    for cid, name in [(201, "Type 2 diabetes"), (301, "Metformin")]:
        con.execute(
            "INSERT INTO concept (concept_id, concept_name, domain_id, vocabulary_id, concept_class_id, "
            "standard_concept, concept_code, valid_start_date, valid_end_date) VALUES "
            f"({cid}, '{name}', 'Condition', 'SNOMED', 'Clinical Finding', 'S', 'X{cid}', DATE '1970-01-01', DATE '2099-12-31')"
        )

    _visit(con, 11, 1, "2021-05-20")
    _visit(con, 12, 1, "2021-05-25")
    _visit(con, 21, 2, "2021-05-30")
    _visit(con, 13, 1, "2021-06-10")

    # person 1: index rows 2021-06-01 and 2021-09-01
    _cond(con, 1, 1, 201, "2021-05-20", 11)
    _cond(con, 2, 1, 201, "2021-05-25", 12)
    _drug(con, 1, 1, 301, "2021-05-25", 12)
    _cond(con, 3, 1, 202, "2021-06-01", 12)      # ON index date of row 1 -> excluded by default
    _cond(con, 4, 1, 203, "2021-06-10", 13)      # AFTER index of row 1 (leakage) / inside row 3 window
    _cond(con, 5, 1, 204, "2020-01-01", 11)      # outside 365d for both of person 1's index rows
    _cond(con, 6, 1, 0, "2021-05-01", 11)        # concept 0 -> must be dropped (collides with PAD)
    _proc(con, 1, 1, 401, "2021-05-22", 11)
    # person 2
    _cond(con, 7, 2, 201, "2021-05-30", 21)
    _drug(con, 2, 2, 301, "2021-05-30", 21)
    _cond(con, 8, 2, 205, "2021-05-10", None)    # no visit id -> pseudo-visit grouped by date

    # Deliberately not sorted by person: parquet position, not person id, defines row order.
    cohort = pd.DataFrame({
        "subject_id": [2, 1, 3, 1],
        "cohort_start_date": pd.to_datetime(["2021-06-01", "2021-06-01", "2021-06-01", "2021-09-01"]),
        "outcome_flag": [1, 0, 0, 1],
        "extra_feature": [0.1, 0.2, 0.3, 0.4],
    })
    path = tmp_path / "cohort.parquet"
    duckdb.connect().register("cohort", cohort).execute(
        f"COPY (SELECT * FROM cohort) TO '{path.as_posix()}' (FORMAT PARQUET)")
    return con, path


# --- Optional test dependencies -------------------------------------------------------------------------------------
# The full suite needs the [dev] extra (pip install -e ".[dev]"): scikit-learn, scipy, tabulate, openpyxl, python-docx,
# matplotlib, statsmodels, shap, ... ; the deep / bundle tests also use torch and xgboost ([deep], [bundle]) and skip
# without them. In a smaller install a test that fails only because one of these is missing is reported as SKIPPED with
# the install hint, not as a failure. CI sets OMOP_REQUIRE_TEST_DEPS=1 so a missing dependency there still fails.
_OPTIONAL_TEST_MODULES = {
    "sklearn": "scikit-learn", "scipy": "scipy", "tabulate": "tabulate", "openpyxl": "openpyxl", "docx": "python-docx",
    "matplotlib": "matplotlib", "statsmodels": "statsmodels", "shap": "shap", "yaml": "pyyaml", "sqlglot": "sqlglot",
    "sqlalchemy": "sqlalchemy", "zarr": "zarr", "onnx": "onnx", "onnxruntime": "onnxruntime", "deltalake": "deltalake",
    "xgboost": "xgboost", "torch": "torch", "lightgbm": "lightgbm", "catboost": "catboost", "pypdf": "pypdf",
    "grateful_py": "grateful_py", "jinja2": "jinja2",
}
_INSTALL_HINT = 'pip install -e ".[dev]"'


def _require_test_deps() -> bool:
    return os.environ.get("OMOP_REQUIRE_TEST_DEPS", "").strip().lower() in ("1", "true", "yes")


def _missing_optional_module(exc: BaseException | None) -> str | None:
    """The optional library whose absence raised ``exc`` (or any exception in its chain), else None."""
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, ModuleNotFoundError) and exc.name and exc.name.split(".")[0] in _OPTIONAL_TEST_MODULES:
            return _OPTIONAL_TEST_MODULES[exc.name.split(".")[0]]
        if isinstance(exc, ImportError) and "pip install 'omop-duck-db[" in str(exc):
            return str(exc).split("pip install ", 1)[1].strip()
        exc = exc.__cause__ or exc.__context__
    return None


def pytest_report_header(config):
    import importlib.util

    missing = sorted({pkg for mod, pkg in _OPTIONAL_TEST_MODULES.items() if importlib.util.find_spec(mod) is None})
    if not missing:
        return "optional test dependencies: all installed"
    mode = "they FAIL (OMOP_REQUIRE_TEST_DEPS=1)" if _require_test_deps() else "tests that need them are skipped"
    return f"optional test dependencies missing: {', '.join(missing)}; {mode}. Full suite: {_INSTALL_HINT} (+ torch, xgboost)"


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    rep = outcome.get_result()
    if not rep.failed or call.excinfo is None or _require_test_deps():
        return
    pkg = _missing_optional_module(call.excinfo.value)
    if pkg:
        rep.outcome = "skipped"
        rep.longrepr = (str(item.path), (item.location[1] or 0) + 1,
                        f"Skipped: optional dependency {pkg} is not installed ({_INSTALL_HINT})")
