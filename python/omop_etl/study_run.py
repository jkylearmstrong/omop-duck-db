"""One call from per-site OMOP DuckDB files to the manuscript tables, figures and workbook (unreleased).

``run_study`` is the repeatable form of the multi-site readmission study: for each site it builds the cohort
(:func:`omop_etl.cohort.define_study_cohort`, one random stay per patient in a date window, or the stays you pin from a file),
the benchmark features (:func:`omop_etl.benchmark_features.extract_benchmark_features`, ``profile="ederri"`` by default), pools
the sites, runs :func:`omop_etl.study_report.build_study_tables` and writes the manuscript workbook
(:func:`omop_etl.manuscript_tables.manuscript_workbook`); with ``compare_to`` it also compares the new workbook with a previous
one. Site databases are read-only. ``scripts/reproduce_study.py`` is the command-line form.
"""

from __future__ import annotations

import contextlib

import json
import os
import re
import shutil
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np
import pandas as pd
from omop_etl._duckdb_compat import fetchone

__all__ = ["assign_site_labels", "load_site_labels", "save_site_labels", "validate_site_labels", "RunPrivacyError", "run_environment", "run_study", "PROTOCOL_COHORT_PARAMS", "pin_stays", "figure1_attrition", "redraw_cohort_flowchart", "mark_random_draw", "drop_last_lab_values", "use_last_lab_values", "drop_acute_labs", "apply_lab_decisions", "ACUTE_LABS", "drop_duplicate_predictors", "hemoglobin_is_hematocrit", "DUPLICATE_PREDICTORS", "STUDY_DECISIONS", "STUDY_PRESETS", "resolve_decisions", "write_output_manifest"]

from omop_etl.concept_sets import CONCEPT_SET_VERSION, LEGACY_CONCEPT_SETS  # noqa: E402

#: Version of the package's default feature rules, saved with every site's features. Bumped when a default changes what the same
#: database gives (0.35.0: combination drugs count for each ingredient's class, SI-unit labs are converted), so --reuse-features
#: refuses features saved under older rules (stale_features) instead of reusing them silently.
#: 0.51.1 (C510 review): principal_dx_missing counts a principal diagnosis on the index visit whatever its date, and the
#: 0.51.0 defaults unknown_sex / missing_principal_dx = "indicator" added sex_unknown / principal_dx_missing.
#: 0.52.0: released with the 0.51.1 rules (version aligned with the package release).
#: 0.53.0: the diabetes diagnosis follows the vocabulary hierarchy, so the cohort can change.
FEATURE_RULES_VERSION = "0.53.0"

# Every choice that moves the published numbers, with the options and what each does. Nothing is hard-wired: each can be set on
# run_study (or on reproduce_study.py) and the values used are written to <prefix>_run.json.
STUDY_DECISIONS: dict[str, dict[str, Any]] = {
    "concept_sets": {"options": ("bundled", LEGACY_CONCEPT_SETS, CONCEPT_SET_VERSION),
                     "about": "Lab and vital definitions: 'bundled' (the concept sets of this release, now version " + CONCEPT_SET_VERSION + ", with "
                              "troponin I, lactate, pCO2 and pO2), '" + LEGACY_CONCEPT_SETS + "' (the plain LOINC lists of 0.20.0 to 0.28.1 behind the "
                              "workbook delivered on 2026-11-11), or an exact bundled version, which fails on a release that ships another one."},
    "age_method": {"options": ("completed_years", "year_difference"),
                   "about": "How age at index is computed: 'completed_years' (exact whole years on index date, the 0.21.0 default) "
                            "or 'year_difference' (calendar year boundary difference, deprecated 0.20.0 default)."},
    "address_undated": {"options": ("last", "first"),
                        "about": "Rank of an address with no start date among those in effect at admission: after dated ones (documented rule) or before them "
                                 "(what the study pandas pipeline did; with first_listed it reproduces the delivered geography)."},
    "address_tie_break": {"options": ("deterministic", "highest_zip", "ambiguous_missing", "arbitrary", "first_listed"),
                          "about": "Which ZIP a patient gets when several addresses tie for the index date (feeds SDI, RUCA, Table 1 geography). "
                                   "'first_listed' (address-table order) reproduces the study pipeline and is the same on every run; 'arbitrary' (engine order) is not reproducible; 'deterministic' lowest ZIP."},
    "sdi_missing_term": {"options": (True, False),
                         "about": "Keep an 'SDI Quintile: Missing / Unknown' term in Table 6. False is what the delivered workbook did."},
    "table5": {"options": ("manuscript", "calibrated"),
               "about": "Table 5 metrics: delivered rule (0.5 threshold, uncalibrated, tuned XGBoost on 50/50 upsampled training) or prior-shift calibrated."},
    "attrition_mode": {"options": ("windowed", "full_history"),
                       "about": "CONSORT layout: steps that built the cohort, or every rule over all history then window and one stay last (the manuscript layout)."},
    "consort_final_steps": {"options": (True, False),
                            "about": "Table S3 ends with the date window / one-stay-per-patient step and the pinned-list step (True), or with the last eligibility rule "
                                     "as in the delivered workbook (False)."},
    "table6_increments": {"options": ("sd", "clinical"),
                          "about": "Continuous Table 6 rows per 1 SD, or per clinical unit (10 mmHg, 30 days, ...) as delivered. Same model; only OR and CI are rescaled."},
    "table6_missing": {"options": ("indicator", "median"),
                       "about": "How a continuous Table 6 measure with missing values enters the model: 'indicator' (a 'not measured' term next to it, "
                                "the measure's OR estimated from the stays where it was measured; right when a lab is measured only when ordered) or "
                                "'median' (median imputation only, as delivered; biases the OR of a mostly-unmeasured lab towards 1)."},
    "last_lab_values": {"options": ("drop", "keep", "only"),
                        "about": "Which in-stay laboratory value the study uses. 'only' (package preset since 0.37.0, Dr. Rubin's Nov 4 / Nov 11 "
                                 "decision): the last plausible value of the index stay replaces the mean everywhere, Table 1, Table 4 and every "
                                 "model, and the mean is not offered; 'drop' (delivered preset, package preset 0.33.5 to 0.36.1): the index-stay "
                                 "mean only; 'keep': the mean in the tables and both mean and last value (lab_<name>_last) in the models. The "
                                 "saved features keep both, so features can be reused any way."},
    "acute_labs": {"options": ("drop", "keep"),
                   "about": "Troponin I, lactate, pCO2 and pO2, the acute-care labs added to the concept sets in 0.29.0 and measured in a "
                            "minority of stays. 'drop' (package preset since 0.37.0, Dr. Rubin's Aug 19 / Sep 2 / Oct 14 decision) leaves them "
                            "out of Table 1, Table 4 and the models; 'keep' uses them. Extraction is unchanged, so saved features can be reused."},
    "ineligible_draw": {"options": ("redraw", "exclude"),
                        "about": "A patient whose stay in the pinned draw is not eligible in this data (for example a discharge status corrected to a "
                                 "transfer or death) but who has other eligible stays: 'redraw' (both presets since 0.34.1, Kyle: the draw samples "
                                 "eligible stays only) gives the patient one of those stays at random (seeded by random_state); 'exclude' leaves the "
                                 "patient out at the random-draw step, as 0.34.0 did."},
}
STUDY_PRESETS: dict[str, dict[str, Any]] = {
    # The package follows the Nov 11 deliverable except where it was wrong (Kyle, 2026-11-17): hierarchy-based concept sets, a
    # "not measured" term instead of median imputation alone, an SDI-missing term (without it missing SDI joins the reference
    # quintile), a CONSORT table that ends at the analysed cohort, and dated addresses ahead of undated ones (the delivered order
    # came from an operator-precedence slip in the study pipeline).
    "package": {"consort_final_steps": True, "address_undated": "last", "address_tie_break": "first_listed", "sdi_missing_term": True, "table5": "manuscript",
                "attrition_mode": "full_history", "table6_increments": "clinical", "age_method": "completed_years",
                "concept_sets": "bundled", "table6_missing": "indicator", "last_lab_values": "only",
                "ineligible_draw": "redraw", "acute_labs": "drop"},
    "delivered_2026_11_11": {"consort_final_steps": False, "address_undated": "first", "address_tie_break": "first_listed", "sdi_missing_term": False, "table5": "manuscript", "attrition_mode": "full_history",
                             "table6_increments": "clinical", "age_method": "completed_years",
                             # pinned: a rerun on a later release must not mix feature-definition changes into the comparison with Nov 11
                             "concept_sets": LEGACY_CONCEPT_SETS, "table6_missing": "median",
                             # Kyle, 2026-11-22: the manuscript describes index-stay mean labs only, so the models use only those
                             "last_lab_values": "drop",
                             # Kyle, 2026-11-24: sample from eligible stays only (the delivered draw predates the discharge-status repair)
                             "ineligible_draw": "redraw", "acute_labs": "keep"},
}


def assign_site_labels(sites: Sequence[str], *, mode: str = "random", seed: int | None = None, prefix: str = "Site ") -> dict[str, str]:
    """Anonymous labels (``Site A``, ``Site B``, ...) for ``sites``, so that tables and figures do not identify a health system.

    ``mode="random"`` (default) gives each site a random letter: a fresh shuffle every call, or a repeatable one with ``seed``;
    ``mode="ordered"`` follows the order of ``sites``. Keep the mapping private and **outside the repository and the shared outputs**
    (:func:`save_site_labels`), and assign it once for a whole consortium and hand each site its own letter, or every site's "Site A"
    would be a different system. With a ``seed`` the mapping can be rebuilt only by whoever holds both the seed and the site list."""
    import random

    sites = list(dict.fromkeys(sites))
    def _letters(i: int) -> str:  # A..Z, AA..AZ, BA.. (any number of sites)
        out, i = "", i + 1
        while i:
            i, r = divmod(i - 1, 26)
            out = chr(65 + r) + out
        return out

    letters = [_letters(i) for i in range(len(sites))]
    if mode == "random":
        (random.Random(seed) if seed is not None else random.SystemRandom()).shuffle(letters)
    elif mode != "ordered":
        raise ValueError("mode must be 'random' or 'ordered'.")
    return {s: f"{prefix}{c}" for s, c in zip(sites, letters)}


def save_site_labels(labels: Mapping[str, str], path: str | Path) -> Path:
    """Writes a ``site -> label`` mapping as JSON. Put it somewhere that is not committed or shared with the results."""
    p = Path(path)
    p.write_text(json.dumps(dict(labels), indent=1), encoding="utf-8")
    return p


def load_site_labels(path: str | Path) -> dict[str, str]:
    """Reads a mapping written by :func:`save_site_labels`."""
    return {str(k): str(v) for k, v in json.loads(Path(path).read_text(encoding="utf-8")).items()}


def validate_site_labels(sites: Sequence[str], labels: Mapping[str, str]) -> dict[str, str]:
    """Checks a ``site -> label`` mapping for a run over ``sites`` and returns the part of it those sites use.

    Raises ``ValueError`` when a site has no label (it would appear in the tables under its own name), when two sites share a label,
    when a label is empty, or when a label is one of the site names. Extra entries are allowed, so one consortium-wide mapping file can be
    handed to every site and each runs with only its own databases. Any number of sites is fine."""
    sites = list(dict.fromkeys(str(s) for s in sites))
    lab = {str(k): str(v).strip() for k, v in dict(labels).items()}
    missing = [s for s in sites if s not in lab]
    if missing:
        raise ValueError(f"{len(missing)} of {len(sites)} site(s) have no label (site number(s) {[sites.index(m) + 1 for m in missing]} in the order "
                         "given); every site needs one, or it would appear under its own name. Give one label per site.")
    used = {s: lab[s] for s in sites}
    if any(not v for v in used.values()):
        raise ValueError("A site label is empty.")
    vals = [v.casefold() for v in used.values()]
    if len(set(vals)) != len(vals):
        raise ValueError("Two sites share a label; each site needs its own.")
    keys = {s.casefold() for s in sites}
    if any(v in keys for v in vals):
        raise ValueError("A label is the same as a site name; labels must be anonymous.")
    return used


def run_environment() -> dict[str, str | None]:
    """Versions of Python and the libraries that move the model numbers, plus the platform (operating system, CPU count, the XGBoost build
    and the BLAS / OpenMP thread pools), for ``<prefix>_run.json``: two runs on the same data that differ in a model-performance cell
    usually differ here (a newer scikit-learn or XGBoost, or Windows versus Linux), not in the package's seeds."""
    import platform
    from importlib import metadata

    out: dict[str, str | None] = {"python": platform.python_version()}
    for pkg in ("omop-duck-db", "numpy", "pandas", "scikit-learn", "xgboost", "scipy", "duckdb", "pyarrow", "shap"):
        try:
            out[pkg] = metadata.version(pkg)
        except metadata.PackageNotFoundError:
            out[pkg] = None
    from omop_etl.package_citations import omop_duck_db_version

    out["omop-duck-db"] = omop_duck_db_version()  # the code that ran, even from a checkout over an older installed package
    out.update(_platform_details())
    return out


def _platform_details() -> dict[str, str | None]:
    """Operating system, CPU and the native builds under the model libraries. The same library versions can still give slightly
    different model numbers on Windows and Linux (another compiler and BLAS build), so the run record says which platform made it.
    No host name, user name or file path is recorded."""
    import os
    import platform

    out: dict[str, str | None] = {"platform": platform.platform(terse=True), "machine": platform.machine() or None,
                                  "cpu_count": str(os.cpu_count()) if os.cpu_count() else None,
                                  "container": "yes" if (os.path.exists("/.dockerenv") or os.path.exists("/run/.containerenv")) else "no"}
    try:
        import xgboost

        info = xgboost.build_info()
        keep = {k: v for k, v in info.items() if any(t in k.upper() for t in ("GCC", "CLANG", "MSVC", "COMPILER", "OPENMP"))}
        out["xgboost_build"] = ", ".join(f"{k}={'.'.join(map(str, v)) if isinstance(v, (list, tuple)) else v}" for k, v in sorted(keep.items())) or None
    except Exception:  # noqa: BLE001 - not installed, or an older build without build_info()
        out["xgboost_build"] = None
    try:
        from threadpoolctl import threadpool_info

        pools = [f"{p.get('internal_api')} {p.get('version')} ({p.get('num_threads')} threads)" for p in threadpool_info()]
        out["thread_pools"] = "; ".join(sorted(set(pools))) or None  # BLAS / OpenMP libraries and thread counts; file paths left out
    except Exception:  # noqa: BLE001
        out["thread_pools"] = None
    return out


class RunPrivacyError(RuntimeError):
    """A shareable study output contains a real site name (raised by :func:`run_study` after the scan; the message names files, never sites)."""


def _allowed_passages(params: Mapping[str, Any] | str | Path | None) -> list[str]:
    """The study team's review-board statement and author affiliations, the passages that may name an institution."""
    from omop_etl.manuscript_document import _param_authors
    from omop_etl.manuscript_text import load_params

    p = dict(params) if isinstance(params, Mapping) else load_params(params)
    out = [str(p["irb_statement"])] if p.get("irb_statement") else []
    for a in _param_authors(p):
        out += [str(x) for x in a["affiliations"]]
    return out


def _privacy_names(sites: Sequence[str], labels: Mapping[str, str], site_names: Sequence[str] | str | Path | None) -> list[str]:
    """Names the output scan looks for: the given real names plus the site keys, except keys too short or too label-like to search for
    (a key ``A`` would match ``Site A``)."""
    from omop_etl.run_privacy import read_names_file

    names = (read_names_file(site_names) if isinstance(site_names, (str, Path)) else list(site_names or []))
    words = {w.casefold() for v in labels.values() for w in re.split(r"[^A-Za-z0-9]+", v) if w}
    names += [s for s in sites if len(s) >= 3 and s.casefold() not in words and not any(s.casefold() == v.casefold() for v in labels.values())]
    return list(dict.fromkeys(n for n in names if n.strip()))


def resolve_decisions(preset: str = "package", **overrides: Any) -> dict[str, Any]:
    """The decisions in force: the named preset in :data:`STUDY_PRESETS`, then any explicit (not None) override. Unknown names or values raise."""
    if preset not in STUDY_PRESETS:
        raise ValueError(f"preset must be one of {sorted(STUDY_PRESETS)}.")
    out = dict(STUDY_PRESETS[preset])
    for k, v in overrides.items():
        if k not in STUDY_DECISIONS:
            raise ValueError(f"Unknown decision {k!r}; known: {sorted(STUDY_DECISIONS)}.")
        if v is not None:
            if v not in STUDY_DECISIONS[k]["options"]:
                raise ValueError(f"{k} must be one of {STUDY_DECISIONS[k]['options']}, got {v!r}.")
            out[k] = v
    return out

#: The eDERRI protocol's cohort definition (all-cause 30-day readmission after an inpatient stay in a patient with diabetes).
PROTOCOL_COHORT_PARAMS: dict[str, Any] = dict(
    visit_type=[9201, 262], require_diabetes=True, min_age=18, min_los_days=1, washin_days=365, followup_days=30,
    require_verified_followup=True, target_outcome="all_cause_readmission", outcome_visit_type=[9201, 262],
    transfer_discharge_concept_ids=[8717], still_in_hospital_status=["SH"], exclude_metformin_only_prediabetes_pcos=True)


def pin_stays(cohort: pd.DataFrame, selection: str | Path | pd.DataFrame, *, on: str = "visit_occurrence_id", strict: bool = True,
              redraw: bool = False, random_state: int = 42, patients: Sequence[Any] | None = None) -> pd.DataFrame:
    """Keeps the cohort rows whose ``on`` value is listed in ``selection`` (a DataFrame or a CSV path), to reproduce a previous
    stay-per-patient draw exactly. Build the cohort with ``sample_stay_rule="all"`` so every candidate stay is present.

    ``strict=True`` raises if a selected stay is not in the cohort (a different cohort definition, window or data cut); ``False`` keeps
    what is found. Raises if the selection lists a patient more than once.

    ``redraw=True``: a patient of the selection whose selected stay is not among the cohort rows (it is no longer eligible) but who has
    other cohort stays gets one of them drawn at random, seeded by ``random_state``, so the result samples eligible stays only. The
    selection's patients are ``patients`` (ids), else its ``subject_id`` / ``person_id`` column; a patient outside the selection is not
    added. The draw does not depend on row order. ``attrs["redrawn"]`` is the number of patients drawn this way."""
    sel = pd.read_csv(selection) if isinstance(selection, (str, Path)) else selection
    if on not in sel:
        raise ValueError(f"the selection needs a {on!r} column.")
    ids = sel[on].dropna().astype("int64")
    if ids.duplicated().any():
        raise ValueError(f"the selection lists {int(ids.duplicated().sum())} stay id(s) more than once.")
    out = cohort[cohort[on].isin(set(ids))]
    missing = len(ids) - len(out)
    if strict and missing:
        raise ValueError(f"{missing} of {len(ids)} selected stays are not in the cohort (different definition, window or data).")
    pid = "subject_id" if "subject_id" in out else ("person_id" if "person_id" in out else None)
    if pid and out[pid].duplicated().any():
        raise ValueError("the selection yields more than one stay for some patients.")
    n_redrawn = 0
    if redraw:
        if pid is None:
            raise ValueError("redraw needs a subject_id or person_id column in the cohort.")
        if patients is None:
            col = next((c for c in ("subject_id", "person_id") if c in sel), None)
            if col is None:
                raise ValueError("redraw needs the selection's patients: pass patients= or a subject_id / person_id column.")
            patients = sel[col].dropna().tolist()
        listed = {int(x) for x in patients}
        rest = cohort[cohort[pid].astype("int64").isin(listed) & ~cohort[pid].isin(set(out[pid]))]
        if len(rest):
            rest = rest.sort_values([pid, on], kind="mergesort")
            key = np.random.default_rng(random_state).random(len(rest))
            pick = rest.assign(_k=key).sort_values([pid, "_k"], kind="mergesort").drop_duplicates(pid).drop(columns="_k")
            n_redrawn = len(pick)
            out = pd.concat([out, pick]).sort_index(kind="mergesort")
    out = out.reset_index(drop=True)
    out.attrs["redrawn"] = n_redrawn
    return out


def _implied_feature_rules(meta: Mapping[str, Any]) -> dict[str, str]:
    """Features saved by the first 0.35.0 build (before ``feature_rules`` was recorded) already used the 0.35.0 rules: their metadata
    has ``unit_converted``, which 0.34.2 and earlier never wrote."""
    if "feature_rules" not in meta.get("settings", {}) and "unit_converted" in meta:
        return {"feature_rules": "0.35.0"}
    return {}


@contextlib.contextmanager
def _period_end_check_reported():
    """Silences define_study_cohort()'s own observation-period-end warning: _site_frame() has already reported the spike as an
    ``observation_period`` finding (or capped the periods, which piles them on the cap date on purpose), so the library warning
    would only repeat it as an unexplained ``warning`` (C18 review)."""
    import warnings

    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message=r".* observation periods end on ", category=UserWarning)
        yield


def _site_frame(db_dir: Path, site: str, *, start: str, end: str, params: Mapping[str, Any], profile: str | None, pinned: pd.DataFrame | None,
                ruca: Any, sdi: Any, cuts: Sequence[float] | None, address_table: str | None, transfer_source_values: Sequence[str],
                feature_kwargs: Mapping[str, Any], work: Path, attrition_mode: str = "windowed", redraw: bool = False, random_state: int = 42,
                observation_period_cap: str | None = None, all_stays: bool = False):
    """One site's pooled-ready frame, its attrition and ``meta`` (feature groups, skipped features, the address source used,
    pinned-list coverage). Data gaps it can see are raised as :class:`omop_etl.data_gaps.DataGapWarning` for run_study to judge.
    ``observation_period_cap``: observation periods are read through a temporary view that ends them at this date (the database
    is not changed). ``all_stays``: the features are extracted for every eligible stay in the window, and ``meta["all_stays_frame"]``
    holds them (the sensitivity analyses); the primary frame is the same subset of rows as without it."""
    import warnings

    import duckdb

    from omop_etl.data_gaps import DataGapWarning

    from omop_etl.benchmark_features import extract_benchmark_features
    from omop_etl.cohort import define_study_cohort

    con = duckdb.connect()
    try:
        # OMOP_DUCKDB_THREADS=1 fixes the order of DuckDB's parallel sums, for runs that must reproduce floats bit for bit
        # (unset: DuckDB's own default, as every run so far).
        if os.environ.get("OMOP_DUCKDB_THREADS"):
            con.execute(f"SET threads = {int(os.environ['OMOP_DUCKDB_THREADS'])}")
        con.execute(f"ATTACH '{(db_dir / f'omop_{site}.duckdb').as_posix()}' AS site_db (READ_ONLY); USE site_db;")
        from omop_etl.run_manifest import run_provenance

        has_vocab = _attach_vocabulary(con, db_dir)
        # versions and the database fingerprint, before any temp view: checked across sites before pooling, and against the
        # database again when these features are reused (a changed database makes them stale)
        provenance = run_provenance(con)
        if transfer_source_values:
            vals = ", ".join("'" + v.strip().upper().replace("'", "''") + "'" for v in transfer_source_values)
            con.execute("CREATE OR REPLACE TEMP VIEW visit_occurrence AS SELECT * REPLACE (CASE WHEN upper(trim(discharged_to_source_value)) IN "
                        f"({vals}) THEN 8717 ELSE discharged_to_concept_id END AS discharged_to_concept_id) FROM site_db.main.visit_occurrence")
        if has_vocab:
            _read_central_vocabulary(con)
        meta: dict[str, Any] = {"address_table": None, "provenance": provenance}
        if observation_period_cap is not None:
            from omop_etl.cohort import check_observation_period_ends

            raw = check_observation_period_ends(con, warn=False)
            tot, short = fetchone(con.execute(f"SELECT count(*), count(*) FILTER (WHERE observation_period_end_date > DATE '{observation_period_cap}') "
                                     "FROM observation_period"))
            meta["observation_period_cap"] = {"cap": observation_period_cap, "share_shortened": round(short / tot, 4) if tot else None,
                                              "spike_before_cap": bool(raw.get("flagged"))}
            # CASE, not least(): least() ignores NULL and would give an open period the cap as its end date
            con.execute("CREATE OR REPLACE TEMP VIEW observation_period AS SELECT * REPLACE (CASE WHEN observation_period_end_date > "
                        f"DATE '{observation_period_cap}' THEN DATE '{observation_period_cap}' ELSE observation_period_end_date END "
                        "AS observation_period_end_date) FROM site_db.main.observation_period "
                        f"WHERE observation_period_start_date <= DATE '{observation_period_cap}'")
        _check_coverage_of_window(con, start, end, params, spike=observation_period_cap is None)
        if ruca is not None and sdi is not None:
            # before the (slow) cohort build, so a missing address table fails in seconds, not after the whole site
            from omop_etl.geography import PERSON_LOCATION, resolve_address_table
            try:
                address_table = resolve_address_table(con, address_table)
            except ValueError as exc:
                warnings.warn(DataGapWarning(str(exc), "address_table"), stacklevel=2)
                address_table = None
            meta["address_table"] = address_table or PERSON_LOCATION
        rule = {"sample_stay_rule": "all"} if pinned is not None else {"sample_stay_rule": "random"}
        with _period_end_check_reported():
            cohort = define_study_cohort(con, materialise=False, min_admit_date=start, max_admit_date=end, **rule, **dict(params))
        att = pd.DataFrame(cohort.attrs.get("attrition"))
        att["site"] = site
        cohort.attrs = {}
        every = None
        if all_stays:  # every eligible stay in the window: the pinned path already built them, the random path builds them once more
            with _period_end_check_reported():
                every = cohort.copy() if pinned is not None else define_study_cohort(con, materialise=False, min_admit_date=start, max_admit_date=end,
                                                                                     sample_stay_rule="all", attrition=False, **dict(params))
            every.attrs = {}
        qualifying_rows = None
        if attrition_mode == "full_history":
            # the manuscript's CONSORT: every rule over the whole history, then the study window and the one stay per patient last
            with _period_end_check_reported():
                full = define_study_cohort(con, materialise=False, sample_stay_rule="all", **dict(params))
            att = pd.DataFrame(full.attrs.get("attrition"))
            att["site"] = site
            n_final = int(cohort["subject_id"].nunique()) if "subject_id" in cohort else len(cohort)
            # the qualifying stays the one-per-patient draw chose from: every eligible stay with an index admission in the window.
            # Recorded only when those stays belong to exactly the analysed patients, so the text never prints a patient count as stays.
            if {"cohort_start_date", "subject_id"} <= set(full.columns):
                d = pd.to_datetime(full["cohort_start_date"])
                in_win = full[(d >= pd.Timestamp(start)) & (d <= pd.Timestamp(end))]
                if int(in_win["subject_id"].nunique()) == n_final:
                    meta["qualifying_stays"] = int(len(in_win))
                    qualifying_rows = in_win
            att = pd.concat([att, pd.DataFrame([{"step_name": f"Index admission {start} to {end}, one stay per patient", "subjects_retained": n_final, "site": site}])],
                            ignore_index=True)
        elif attrition_mode != "windowed":
            raise ValueError("attrition_mode must be 'windowed' or 'full_history'.")
        if pinned is not None:
            from_site = pinned[pinned["site_source"] == site] if "site_source" in pinned else pinned
            patients = None
            if redraw:  # the patients of the listed stays, so a patient outside the draw is never added
                ids = from_site["visit_occurrence_id"].dropna().astype("int64").tolist() if "visit_occurrence_id" in from_site else []
                patients = [r[0] for r in con.execute("SELECT DISTINCT person_id FROM visit_occurrence WHERE visit_occurrence_id IN "
                                                      "(SELECT unnest(?::BIGINT[]))", [ids]).fetchall()] if ids else []
            cohort = pin_stays(cohort, from_site, strict=False, redraw=redraw, random_state=random_state, patients=patients)
            redrawn = int(cohort.attrs.get("redrawn", 0))
            cohort.attrs = {}
            meta["redrawn"] = redrawn  # pooled for the text; the per-site value stays in the private metadata
            listed = int(from_site["visit_occurrence_id"].nunique()) if "visit_occurrence_id" in from_site else 0
            meta["pinned_found_share"] = round((len(cohort) - redrawn) / listed, 4) if listed else None
            if not listed:
                warnings.warn(DataGapWarning("the pinned stay list has no stay for this site", "pinned"), stacklevel=2)
            elif len(cohort) - redrawn < listed:
                warnings.warn(DataGapWarning(f"{1 - (len(cohort) - redrawn) / listed:.2%} of the pinned stays for this site are not in the cohort "
                                             "(different cohort definition, window or data cut); "
                                             + ("their patients were given another eligible stay at random" if redraw else "they were dropped"), "pinned"), stacklevel=2)
            att = pd.concat([att, pd.DataFrame([{"step_name": "Stay selected for the patient (pinned list)", "subjects_retained": len(cohort), "site": site}])], ignore_index=True)
            if meta.get("qualifying_stays") is not None and qualifying_rows is not None and "subject_id" in cohort:
                # the stays of the analysed patients only: a patient outside the pinned draw is not in the cohort (C19 printed one stay more)
                meta["qualifying_stays"] = int(qualifying_rows["subject_id"].isin(set(cohort["subject_id"])).sum())
        path = work / f"cohort_{site}.parquet"
        cohort.to_parquet(path)
        if every is not None:  # features once, for every eligible stay; the primary rows are picked out of them below
            path_all = work / f"cohort_all_{site}.parquet"
            every.to_parquet(path_all)
            con.execute(f"CREATE OR REPLACE TEMP VIEW cohort_t AS SELECT * FROM read_parquet('{path_all.as_posix()}')")
        else:
            con.execute(f"CREATE OR REPLACE TEMP VIEW cohort_t AS SELECT * FROM read_parquet('{path.as_posix()}')")
        kw: dict[str, Any] = dict(feature_kwargs)
        if ruca is not None and sdi is not None:
            kw.update(include_sdoh=True, ruca_crosswalk=str(ruca), sdi_table=str(sdi), sdi_cut_points=list(cuts or ()), address_table=address_table)
        feats = extract_benchmark_features(con, "cohort_t", vocabulary_db=None, profile=profile, **kw)
        meta["feature_groups"] = {k: list(v) for k, v in (feats.attrs.get("feature_groups") or {}).items()} or None
        meta["skipped"] = list(feats.attrs.get("skipped") or [])
        if feats.attrs.get("address_table"):
            meta["address_table"] = feats.attrs["address_table"]
        meta["geography"] = feats.attrs.get("geography")
        meta["bmi_filled_share"] = ({k: round(v / len(feats), 4) for k, v in (feats.attrs.get("bmi_filled") or {}).items()}
                                    if len(feats) else None)  # shares, not counts: the per-site metadata stays shareable
        meta["unit_converted"] = feats.attrs.get("unit_converted") or {}   # shares of each lab's values converted from SI units
        meta["combination_share"] = ({k: round(v / len(feats), 4) for k, v in (feats.attrs.get("combination_flags") or {}).items() if v}
                                     if len(feats) else {})  # share of stays a med class reached only through an ingredient of a combination
    finally:
        con.close()

    def _frame(c: pd.DataFrame) -> pd.DataFrame:
        d = c.merge(feats, on="visit_occurrence_id", suffixes=("", "_f"))
        d = d.drop(columns=[x for x in d.columns if x.endswith("_f")])
        d["readmitted_30d"] = d["outcome_flag"].astype(int)
        d["site_source"] = site
        d["admit_date"] = pd.to_datetime(d["cohort_start_date"])
        d["discharge_date"] = pd.to_datetime(d["cohort_end_date"])
        d["index_los_days"] = (d["discharge_date"] - d["admit_date"]).dt.days
        d["person_id"] = d["subject_id"]
        return d

    df = _frame(cohort)
    if every is not None:
        meta["all_stays_frame"] = _frame(every)
    return df, att, meta


def _check_coverage_of_window(con: Any, start: str, end: str, params: Mapping[str, Any], slack_days: int = 90, spike: bool = True) -> None:
    """Gap warnings when a site's stays do not cover the study window, or (``spike``) its observation periods pile up on the build
    date. Reports day counts and shares, never dates (a site's data end could identify it)."""
    import warnings

    import duckdb

    from omop_etl.cohort import check_observation_period_ends
    from omop_etl.data_gaps import DataGapWarning

    types = [int(x) for x in (params.get("visit_type") or (9201, 262))] if not isinstance(params.get("visit_type"), int) else [int(params["visit_type"])]
    try:
        lo, hi = fetchone(con.execute(f"SELECT min(CAST(visit_start_date AS DATE)), max(CAST(visit_start_date AS DATE)) FROM visit_occurrence "
                             f"WHERE visit_concept_id IN ({', '.join(map(str, types))})"))
    except duckdb.Error:
        return
    s, e = pd.Timestamp(start), pd.Timestamp(end)
    if hi is None:
        warnings.warn(DataGapWarning("the site has no inpatient stay at all", "window"), stacklevel=2)
        return
    short_end, late_start = (e - pd.Timestamp(hi)).days, (pd.Timestamp(lo) - s).days
    if short_end > slack_days:
        warnings.warn(DataGapWarning(f"the site's inpatient stays end {short_end} days before the study window ends, so its later "
                                     "admissions and their readmissions are missing", "window"), stacklevel=2)
    if late_start > slack_days:
        warnings.warn(DataGapWarning(f"the site's inpatient stays begin {late_start} days after the study window starts", "window"), stacklevel=2)
    if not spike:  # the periods are capped at a data cutoff (run_study observation_period_cap): a pile on the cap is intended
        return
    try:
        op = check_observation_period_ends(con, warn=False)
    except Exception:  # pragma: no cover - the check itself never raises; a broken table is reported by the cohort build
        return
    if op.get("flagged"):
        warnings.warn(DataGapWarning(
            f"{op['periods'] / max(op['total'], 1):.3%} of observation periods end on the last end date, about "
            f"{op['periods'] / max(op['typical_daily'], 1.0):.0f} times a typical day: source events were probably filled with the build "
            "date, so follow-up there is unreliable (omop_etl.build_omop_cdm.cap_observation_period)", "observation_period"), stacklevel=2)


def _attach_vocabulary(con: Any, db_dir: Path) -> bool:
    """Attaches ``central_vocabulary.duckdb`` next to the site databases as ``central_vocab``, if there is one. A site's vocabulary
    tables can be views over it, so it comes before the provenance stamp, which then holds the real vocabulary release."""
    vocab = db_dir / "central_vocabulary.duckdb"
    if not vocab.exists():
        return False
    con.execute(f"ATTACH '{vocab.as_posix()}' AS central_vocab (READ_ONLY);")
    return True


def _read_central_vocabulary(con: Any) -> None:
    """Temp views over ``central_vocab`` for the vocabulary tables a site database does not fill itself.

    ``etl_pcornet(central_vocab=...)`` leaves them empty in the site file. With an empty ``concept`` every concept set listed by
    code (all vitals, some labs) resolved to nothing. A table the site does fill is read as it is, except ``concept_ancestor``,
    which has always come from the central file."""
    import duckdb

    from omop_etl.build_omop_cdm import VOCABULARY_TABLES

    central = {r[0] for r in con.execute("SELECT table_name FROM duckdb_tables() WHERE database_name = 'central_vocab'").fetchall()}
    for t in VOCABULARY_TABLES:
        if t != "concept_ancestor":
            if t not in central:
                continue
            try:
                if con.execute(f"SELECT 1 FROM site_db.main.{t} LIMIT 1").fetchall():
                    continue
            except duckdb.CatalogException:  # the site has no such table
                pass
        con.execute(f"CREATE OR REPLACE TEMP VIEW {t} AS SELECT * FROM central_vocab.main.{t}")


def _site_provenance(db_dir: Path, site: str) -> dict[str, Any]:
    """:func:`omop_etl.run_manifest.run_provenance` of one site database, opened read-only (what --reuse-features compares)."""
    import duckdb

    from omop_etl.run_manifest import run_provenance

    con = duckdb.connect()
    try:
        con.execute(f"ATTACH '{(db_dir / f'omop_{site}.duckdb').as_posix()}' AS site_db (READ_ONLY); USE site_db;")
        _attach_vocabulary(con, db_dir)
        return run_provenance(con)
    finally:
        con.close()


def _verify_cleared(cleared: Any, db: Path, labels: Mapping[str, str], start: str, end: str, preset: str, c_params: Mapping[str, Any],
                    observation_period_cap: str | None = None) -> None:
    """Stops unless ``cleared`` came from the gate and is for this run."""
    from omop_etl.preflight import ClearedRun, rule_id

    if not isinstance(cleared, ClearedRun):
        raise TypeError("cleared must be the result of omop_etl.clear_run()")
    cleared.verify(databases={labels[s]: _site_provenance(db, s)["database_fingerprint"] for s in labels}, window=(start, end), preset=preset,
                   diabetes_drug_rule=rule_id(c_params.get("diabetes_drug_rule", "names"), c_params.get("diabetes_rxnorm_cuis")), diabetes_drug_records=c_params.get("diabetes_drug_records", "all"),
                   observation_period_cap=observation_period_cap)


def _pooled_provenance(by_site: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """The shareable stamp of a multi-site run: this run's versions, the distinct vocabulary releases and package versions the
    features were made with, and one fingerprint over the sorted site fingerprints. No site label is attached to any value:
    a fingerprint next to a letter would let anyone holding a site's database find its letter."""
    import hashlib

    from omop_etl.run_manifest import run_provenance

    now = run_provenance(None)
    fps = sorted(str(p.get("database_fingerprint")) for p in by_site.values() if p.get("database_fingerprint"))
    return {"package": now["package"], "package_version": now["package_version"], "language": now["language"],
            "language_version": now["language_version"], "duckdb_version": now["duckdb_version"],
            "features_package_versions": sorted({str(p.get("package_version")) for p in by_site.values()}),
            "features_duckdb_versions": sorted({str(p.get("duckdb_version")) for p in by_site.values()}),
            "vocabulary_versions": sorted({str(p.get("vocabulary_version")) for p in by_site.values()}),
            "cdm_versions": sorted({str(p.get("cdm_version")) for p in by_site.values()}),
            "n_databases": len(by_site), "n_fingerprinted": len(fps),
            "database_fingerprint": ("sha256:" + hashlib.sha256("\n".join(fps).encode("utf-8")).hexdigest()) if fps else None}


def write_output_manifest(out_dir: str | Path, provenance: Mapping[str, Any], *, prefix: str = "Study") -> Path:
    """Writes ``<prefix>_manifest.json`` into ``out_dir``: the provenance stamp of the run and the SHA-256 of every other file
    in the folder (relative names only), so each output, CSV and figure included, is tied to the versions and data that made it.
    :func:`omop_etl.run_manifest.verify_manifest` re-checks the files (``base_dir=out_dir``)."""
    from omop_etl.run_manifest import MANIFEST_VERSION, file_sha256

    out = Path(out_dir)
    name = f"{prefix}_manifest.json"
    files = sorted(p for p in out.rglob("*") if p.is_file() and p.name != name)
    body = {"manifest_version": MANIFEST_VERSION, "entry_point": "run_study", "provenance": dict(provenance),
            "inputs": {}, "outputs": {p.relative_to(out).as_posix(): file_sha256(p) for p in files}}
    path = out / name
    path.write_text(json.dumps(body, indent=1, sort_keys=True, default=str), encoding="utf-8")
    return path


def _file_fingerprint(path: Any) -> dict[str, Any] | None:
    """File name (no folder: paths can name a user) and SHA-256 of an input file, for the run record."""
    if path is None or not isinstance(path, (str, Path)) or not Path(path).is_file():
        return None
    import hashlib

    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return {"file": Path(path).name, "sha256": h.hexdigest()}


def _caught_findings(caught: Sequence[Any], label: str, scrub: Mapping[str, str]) -> list[dict[str, Any]]:
    """The gap warnings raised while one site was built (errors) and the other warnings the library printed (warnings)."""
    import warnings

    from omop_etl.data_gaps import ConceptSetExclusionWarning, DataGapWarning, mask_counts, sanitize
    from omop_etl.db_build import DatabaseBuildNote

    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for w in caught:
        msg = sanitize(str(w.message), scrub)
        if isinstance(w.message, ConceptSetExclusionWarning):
            # an intentional concept-set exclusion: listed once per study by run_study, not once per site (0.35.0)
            out.append({"site": label, "check": "concept_set_exclusion", "severity": "info", "column": w.message.column,
                        "codes": list(w.message.codes), "message": mask_counts(msg)})
            continue
        if isinstance(w.message, DatabaseBuildNote):
            # a site database built outside the package has no build stamp: expected, not an unexplained warning (C510 review)
            if ("database_build", msg) not in seen:
                seen.add(("database_build", msg))
                out.append(_build_note_finding(label, msg))
            continue
        if not isinstance(w.message, DataGapWarning):
            # library warnings were not written for a shareable record and can carry row counts ("33 of 61,204 periods"):
            # the run record keeps their wording, not their numbers
            msg = mask_counts(msg)
        if isinstance(w.message, DataGapWarning):
            key = (w.message.check, msg)
            if key not in seen:
                seen.add(key)
                out.append({"site": label, "check": w.message.check, "severity": "error", "message": msg,
                            **({"column": w.message.column} if getattr(w.message, "column", None) else {})})
        elif issubclass(w.category, UserWarning):
            if ("warning", msg) not in seen:
                seen.add(("warning", msg))
                out.append({"site": label, "check": "warning", "severity": "warning", "message": msg})
        else:  # deprecations and the like: show them as before
            warnings.warn_explicit(w.message, w.category, w.filename, w.lineno)
    return out


def _build_note_finding(label: str, msg: str) -> dict[str, Any]:
    """The finding of an unstamped site database (:class:`omop_etl.db_build.DatabaseBuildNote`): severity info, cause intentional (expected)."""
    return {"site": label, "check": "database_build", "severity": "info", "cause": "intentional", "message": msg}


def _is_build_note(x: Mapping[str, Any]) -> bool:
    """A saved finding of 0.51.0 or earlier that recorded the unstamped-database note as a plain, unexplained ``warning``."""
    return x.get("check") == "warning" and "has no omop-duck-db build stamp" in str(x.get("message", ""))


def _with_coverage(raised: list[dict[str, Any]], frame: pd.DataFrame, meta: Mapping[str, Any], label: str, threshold: float) -> list[dict[str, Any]]:
    """``raised`` plus the feature-coverage findings; a group already reported by the code that saw the gap is not reported twice."""
    from omop_etl.data_gaps import feature_coverage, geography_findings

    cover = feature_coverage(frame, site=label, groups=meta.get("feature_groups"), skipped=meta.get("skipped") or (), threshold=threshold)
    cover += geography_findings(meta.get("geography"), site=label)
    have = {f["check"] for f in raised}
    return raised + [f for f in cover if not (f["check"] in have and f["check"] in ("sdoh", "group_skipped", "empty_site", "address_table"))
                     and not (f["check"] == "sdoh" and "address_table" in have)]


def _final_steps(attrition: pd.DataFrame) -> pd.Series:
    """Rows of the steps run_study adds after the eligibility rules: the window / one-stay-per-patient step and the pinned-list step."""
    name = attrition["step_name"].astype(str)
    return name.str.startswith("Index admission ") | name.str.startswith("Stay selected for the patient")


def figure1_attrition(attrition: pd.DataFrame, start: str, end: str) -> pd.DataFrame:
    """The steps Figure 1 draws, summed over sites: every eligibility rule, then the grant protocol window (index admission from
    ``start`` to ``end``, one stay per patient) and, with pinned stays, the pinned list, so the figure ends at the analysed cohort.
    Returns ``step_name``, ``subjects_retained``, ``subjects_dropped``, ``excluded_label`` (the text of the exclusion arrow) and
    ``excluded_shown`` and ``into_final`` (True for the random-draw step, :func:`mark_random_draw`)."""
    from omop_etl.manuscript_text import _date_text

    first = attrition.groupby("step_name", sort=False)["subjects_retained"].sum().rename("subjects_retained").reset_index()
    first["subjects_dropped"] = (first["subjects_retained"].shift(1) - first["subjects_retained"]).fillna(0).astype(int)
    first["excluded_label"] = None
    win = first["step_name"].astype(str).str.startswith("Index admission ")
    first.loc[win, "excluded_label"] = "Excluded: no qualifying index admission in the grant protocol window"
    first.loc[win, "step_name"] = f"Grant protocol window: index admission {_date_text(start)} to {_date_text(end)}"
    # the pinned list is the study's own random draw of one qualifying stay per patient. Since 0.33.7 the figure draws no box for it: the
    # grant window box leads straight into the analytic cohort box, and the patients whose qualifying stay is not in the draw branch off
    # that last down arrow (Kyle, 2026-11-23: one random-stay box, no "pinned" anywhere); the run record keeps the step's counts
    return mark_random_draw(first)


RANDOM_DRAW_STEP = "Randomly selected qualifying stay per patient"
RANDOM_DRAW_EXCLUDED = "Excluded: qualifying stay not in the study's original random draw"


def mark_random_draw(steps: pd.DataFrame) -> pd.DataFrame:
    """Marks the random-draw step of a Figure 1 attrition table (named "Stay selected for the patient ..." by the run, or
    :data:`RANDOM_DRAW_STEP` in a saved ``<prefix>_CONSORT_Attrition.csv``): it gets the name :data:`RANDOM_DRAW_STEP`, the exclusion text
    :data:`RANDOM_DRAW_EXCLUDED` and ``into_final=True``, so :func:`omop_etl.study_report.plot_cohort_flowchart` draws no box for it and
    shows its excluded patients on the arrow into the analytic cohort box."""
    out = steps.copy()
    name = out["step_name"].astype(str)
    pin = name.str.startswith("Stay selected for the patient") | (name == RANDOM_DRAW_STEP)
    if "excluded_label" not in out:
        out["excluded_label"] = None
    out["excluded_label"] = out["excluded_label"].astype(object)
    out.loc[pin, "step_name"] = RANDOM_DRAW_STEP
    out.loc[pin, "excluded_label"] = RANDOM_DRAW_EXCLUDED
    out["excluded_shown"] = True
    out["into_final"] = pin.to_numpy()
    return out


def redraw_cohort_flowchart(run_dir: str | Path, *, prefix: str = "Study", path: str | Path | None = None, label_col: str = "readmitted_30d") -> Path:
    """Draws Figure 1 again from a finished run's shareable outputs, with no data access: the pooled steps in
    ``<prefix>_CONSORT_Attrition.csv`` and the cohort and readmission counts in the "N" row of ``<prefix>_Table1.csv``. Writes
    ``<prefix>_Figure1_Cohort_Flowchart.png`` in ``run_dir`` (or ``path``) and returns its path. Use it to bring an older run's figure up to
    the current layout before re-rendering its manuscript."""
    from omop_etl.study_report import plot_cohort_flowchart

    run_dir = Path(run_dir)
    steps = pd.read_csv(run_dir / f"{prefix}_CONSORT_Attrition.csv")
    t1 = pd.read_csv(run_dir / f"{prefix}_Table1.csv", dtype=str)
    row = t1[t1["Variable"].astype(str) == "N"].iloc[0]
    n, events = int(float(row["Overall"])), int(float(row[f"{label_col}=1"]))
    out = Path(path) if path is not None else run_dir / f"{prefix}_Figure1_Cohort_Flowchart.png"
    win = steps["step_name"].astype(str).str.startswith("Grant protocol window")
    steps["excluded_label"] = None
    steps.loc[win, "excluded_label"] = "Excluded: no qualifying index admission in the grant protocol window"
    plot_cohort_flowchart(mark_random_draw(steps), n, events, path=out)
    return out


def drop_last_lab_values(df: pd.DataFrame) -> pd.DataFrame:
    """The feature table without the latest in-stay lab values (``lab_<name>_last``): the models see each laboratory's index-stay
    mean only (decision ``last_lab_values="drop"``)."""
    return df.drop(columns=[c for c in df.columns if re.fullmatch(r"lab_.+_last", str(c))])


def use_last_lab_values(df: pd.DataFrame) -> pd.DataFrame:
    """The feature table with each laboratory's last in-stay value under its plain name (``lab_<name>`` takes ``lab_<name>_last``)
    and no ``_last`` columns, so Table 1, Table 4 and every model use the last value and never the mean beside it (decision
    ``last_lab_values="only"``). A laboratory without a ``_last`` column keeps what it has."""
    out = df.copy()
    for c in [c for c in df.columns if re.fullmatch(r"lab_.+_last", str(c))]:
        out[c[: -len("_last")]] = out.pop(c)
    return out


#: The acute-care laboratories Dr. Rubin left out of the study (Aug 19, Sep 2, Oct 14; decision ``acute_labs="drop"``).
ACUTE_LABS = ("lab_troponin_i", "lab_lactate", "lab_pco2", "lab_po2")


def drop_acute_labs(df: pd.DataFrame) -> pd.DataFrame:
    """The feature table without :data:`ACUTE_LABS` (and their ``_last`` columns)."""
    return df.drop(columns=[c for c in df.columns if c in ACUTE_LABS or (str(c).endswith("_last") and str(c)[:-5] in ACUTE_LABS)])


def apply_lab_decisions(df: pd.DataFrame, dec: Mapping[str, Any]) -> pd.DataFrame:
    """The lab decisions of ``dec`` (``acute_labs``, ``last_lab_values``) applied to a pooled feature table."""
    if dec.get("acute_labs") == "drop":
        df = drop_acute_labs(df)
    if dec.get("last_lab_values") == "drop":  # the models see the index-stay mean of each laboratory only
        df = drop_last_lab_values(df)
    elif dec.get("last_lab_values") == "only":  # the last in-stay value everywhere (Dr. Rubin, Nov 4 / Nov 11)
        df = use_last_lab_values(df)
    return df


# a predictor that repeats another one (same value in every row, or the same quantity capped differently) -> the column it repeats;
# both in the model split one effect between two coefficients and list the same thing twice among the predictors
DUPLICATE_PREDICTORS: dict[str, str] = {"los_days": "index_los_days", "days_since_last_encounter": "days_since_prior_encounter"}


def drop_duplicate_predictors(df: pd.DataFrame, duplicates: Mapping[str, str] | None = None) -> pd.DataFrame:
    """The feature table without the columns of :data:`DUPLICATE_PREDICTORS` whose counterpart is present (``los_days`` repeats
    ``index_los_days``; ``days_since_last_encounter`` is ``days_since_prior_encounter`` capped differently). A column whose counterpart
    is absent is kept."""
    dup = DUPLICATE_PREDICTORS if duplicates is None else duplicates
    drop = [c for c, keep in dup.items() if c in df.columns and keep in df.columns]
    if hemoglobin_is_hematocrit(df):  # hemoglobin was filled from hematocrit / 3 for every stay: one feature, kept as hemoglobin (Kyle, C18)
        drop += [c for c in ("lab_hematocrit", "lab_hematocrit_last") if c in df.columns]
    return df.drop(columns=drop)


def hemoglobin_is_hematocrit(df: pd.DataFrame) -> bool:
    """True when ``lab_hemoglobin`` is ``lab_hematocrit / 3`` in every stay that has either (no measured hemoglobin at all, so the
    eDERRI fill made it a rescaled copy of hematocrit; run C18 found this at every site). Then the two are one predictor."""
    if "lab_hemoglobin" not in df.columns or "lab_hematocrit" not in df.columns:
        return False
    hgb = pd.to_numeric(df["lab_hemoglobin"], errors="coerce")
    hct = pd.to_numeric(df["lab_hematocrit"], errors="coerce")
    if not hct.notna().any() or (hgb.notna() != hct.notna()).any():
        return False
    both = hgb.notna()
    return bool(np.allclose(hgb[both].to_numpy(float), hct[both].to_numpy(float) / 3.0, rtol=1e-9, atol=1e-9))


def _canonical_order(frames: Sequence[pd.DataFrame]) -> pd.DataFrame:
    """Pools the site frames in an order that depends only on the data: sites by their key (``site_source``), then rows by person and
    stay. The cross-validation folds and the upsampled training rows are drawn by row position, so before this the model tables changed
    with the order of ``--sites`` (and with any change in the order a query returned rows), not only with the data."""
    def key(d: pd.DataFrame) -> str:
        return str(d["site_source"].iloc[0]) if "site_source" in d and len(d) else ""

    pooled = pd.concat(sorted(frames, key=key), ignore_index=True, sort=False)
    cols = [c for c in ("site_source", "person_id", "visit_occurrence_id", "admit_date") if c in pooled]
    if cols:
        pooled = pooled.sort_values(cols, kind="mergesort", na_position="last").reset_index(drop=True)
    return pooled


MANUSCRIPT_EXTRA_HINT = "pip install 'omop-duck-db[manuscript]'"


def require_manuscript_extra(pdf_scan: bool = True) -> None:
    """Stop before any work when the manuscript document cannot be written or checked.

    The manuscript text is a jinja2 template, its software citations come from grateful_py, and the privacy check reads
    the PDF with pypdf. These are the ``manuscript`` extra, not core dependencies. Without pypdf the privacy check cannot
    read the PDF, so the document would be withheld after the whole run; this check fails first and names the install.
    ``pdf_scan=False`` (no PDF requested, or no privacy check) does not need pypdf.
    """
    import importlib.util

    need = ["jinja2", "grateful_py"] + (["pypdf"] if pdf_scan else [])
    missing = [m for m in need if importlib.util.find_spec(m) is None]
    if missing:
        raise ImportError(f"The study manuscript needs {', '.join(missing)} (the manuscript extra): {MANUSCRIPT_EXTRA_HINT}. "
                          "Pass document=False (scripts/reproduce_study.py --no-document) to run the study without the manuscript document.",
                          name=missing[0])


# ---- run_study, step by step (review F7: the function was one 500-line block). Each helper keeps the exact checks, messages,
# files and order of the code it replaced; snapshot proof in scripts/validation/refactor_equivalence/.

def _study_cohort_params(cohort_params: Mapping[str, Any] | None, age_method: str | None, dec: dict[str, Any]) -> dict[str, Any]:
    """The cohort parameters of the run; sets ``dec['age_method']`` to the rule actually used."""
    c_params = dict(cohort_params or PROTOCOL_COHORT_PARAMS)
    # an explicit age_method wins over cohort_params; the preset's value only fills a cohort_params that does not set one
    if age_method is not None or "age_method" not in c_params:
        c_params["age_method"] = dec["age_method"]
    dec["age_method"] = c_params["age_method"]  # the run record shows the rule that was actually used
    return c_params


def _resolve_run_labels(sites: Sequence[str], site_labels: Any, label_seed: int | None) -> dict[str, str]:
    if isinstance(site_labels, (str, Path)) and str(site_labels) not in ("random", "ordered"):
        site_labels = load_site_labels(site_labels)  # a JSON file written by save_site_labels
    elif isinstance(site_labels, str):
        site_labels = assign_site_labels(sites, mode=site_labels, seed=label_seed)
    return validate_site_labels(sites, site_labels or assign_site_labels(sites, mode="ordered"))


def _label_mode(site_labels_arg: Any) -> str:
    """How the labels were given, for the run record (never the mapping itself)."""
    return ("explicit" if isinstance(site_labels_arg, Mapping) else "file" if isinstance(site_labels_arg, (str, Path)) and
            str(site_labels_arg) not in ("random", "ordered") else str(site_labels_arg or "ordered"))


def _private_run_dir(out: Path, private_dir: str | Path | None) -> Path:
    priv = Path(private_dir) if private_dir is not None else out.parent / f"{out.name}_private"
    if priv.resolve() == out.resolve():
        raise ValueError("private_dir must not be out_dir: out_dir is the shareable folder.")
    priv.mkdir(parents=True, exist_ok=True)
    return priv


def _check_observation_period_cap(cap: str | None, end: str, c_params: Mapping[str, Any]) -> str | None:
    if cap is None:
        return None
    from omop_etl.build_omop_cdm import _iso_date

    cap = _iso_date(cap, "observation_period_cap")
    need = pd.Timestamp(end) + pd.Timedelta(days=int(c_params.get("followup_days") or 30))
    if pd.Timestamp(cap) < need:
        raise ValueError(f"observation_period_cap ({cap}) is before the study end plus the follow-up window "
                         f"({need.date()}): the last stays would lose their follow-up.")
    return cap


def _path_scrub(db: Path, sites: Sequence[str], labels: Mapping[str, str]) -> dict[str, str]:
    """Replacements that keep database paths, the home folder and site keys out of shareable messages."""
    home = str(Path.home())
    scrub: dict[str, str] = {str(db.resolve()): "<db_dir>", str(db): "<db_dir>", **({home: "~"} if len(home) > 1 else {})}
    for s_ in sites:
        scrub.update({str((db / f"omop_{s_}.duckdb").resolve()): f"<db_dir>/omop_<{labels[s_]}>.duckdb", f"omop_{s_}": f"omop_<{labels[s_]}>",
                      **({s_: labels[s_]} if len(s_) >= 3 else {})})
    return scrub


class _GapLog:
    """Every data-gap finding of a run, and the gate that fails it (all sites' findings at once with ``check_only``)."""

    def __init__(self, out: Path, prefix: str, threshold: float, allow: list[str], known_gaps: Any, site_keys: dict[str, str],
                 check_only: bool):
        self.out, self.prefix, self.threshold, self.allow = out, prefix, threshold, allow
        self.known_gaps, self.site_keys, self.check_only = known_gaps, site_keys, check_only
        self.findings: list[dict[str, Any]] = []
        self.coverage: dict[str, dict[str, float]] = {}
        self.geography: dict[str, Any] = {}

    def write(self) -> None:
        (self.out / f"{self.prefix}_data_gaps.json").write_text(
            json.dumps({"threshold": self.threshold, "allowed": self.allow, "findings": self.findings,
                        "share_missing_by_group": self.coverage, "geography": self.geography}, indent=1, default=str), encoding="utf-8")

    def gate(self, new: list[dict[str, Any]]) -> None:
        from omop_etl.data_gaps import DataGapError, assess, classify_findings

        classify_findings(new, self.known_gaps, self.site_keys)
        for f_ in new:  # the reason comes from the private known-gaps file and may name a site: it stays out of the shareable record
            f_.pop("known_reason", None)
        self.findings.extend(new)
        try:
            assess(new, self.allow)
        except DataGapError:
            if not self.check_only:  # check_only: keep going, every site's gaps are reported together at the end
                self.write()
                raise


class _SiteResults:
    """What the per-site loop collects for pooling and the run record."""

    def __init__(self) -> None:
        self.frames: list[pd.DataFrame] = []
        self.atts: list[pd.DataFrame] = []
        self.all_frames: list[pd.DataFrame] = []
        self.op_capped: dict[str, Any] = {}
        self.unit_converted: dict[str, Any] = {}
        self.combination_share: dict[str, Any] = {}
        self.qualifying_stays: dict[str, int | None] = {}
        self.redrawn_total = 0
        self.site_provenance: dict[str, dict[str, Any]] = {}
        self.address_used: dict[str, Any] = {}

    def note_meta(self, label: str, meta: Mapping[str, Any]) -> None:
        if meta.get("observation_period_cap"):
            self.op_capped[label] = meta["observation_period_cap"]
        if meta.get("unit_converted"):
            self.unit_converted[label] = meta["unit_converted"]
        if meta.get("combination_share"):
            self.combination_share[label] = meta["combination_share"]


def _feature_settings(*, start, end, profile, concept_sets, c_params, attrition_mode, address_table, address_tie_break, undated,
                      ruca_crosswalk, sdi_table, sdi_cut_points, transfer_source_values, pinned, dec, observation_period_cap,
                      feature_kwargs) -> dict[str, Any]:
    """What the saved features of a site depend on: reuse_features refuses features built with other settings."""
    return json.loads(json.dumps({"window": [start, end], "profile": profile, "concept_sets": concept_sets["sha256"], "cohort_params": c_params, "attrition_mode": attrition_mode,
                                  "address_table": address_table, "address_tie_break": address_tie_break, "address_undated": undated,
                                  "ruca": (_file_fingerprint(ruca_crosswalk) or {}).get("sha256", None if ruca_crosswalk is None else "in memory"),
                                  "sdi": (_file_fingerprint(sdi_table) or {}).get("sha256", None if sdi_table is None else "in memory"),
                                  "sdi_cut_points": list(sdi_cut_points or ()), "transfer_source_values": list(transfer_source_values),
                                  "pinned": None if pinned is None else pd.util.hash_pandas_object(pinned, index=False).sum().item(),
                                  **({"ineligible_draw": dec["ineligible_draw"]} if pinned is not None and dec["ineligible_draw"] != "exclude" else {}),
                                  **({"observation_period_cap": observation_period_cap} if observation_period_cap is not None else {}),
                                  "feature_rules": FEATURE_RULES_VERSION,
                                  "feature_kwargs": feature_kwargs or {}}, default=str, sort_keys=True))


def _reuse_site_features(site: str, *, db: Path, out: Path, priv: Path, label: str, settings: Mapping[str, Any], sensitivity: bool,
                         scrub: Mapping[str, str], gaps: _GapLog, acc: _SiteResults) -> bool:
    """With reuse_features: loads the saved features of a site (moving pre-0.25 files out of out_dir) and checks they still
    fit the settings and the database. Returns False when there is nothing to reuse, so the site is built."""
    from omop_etl.data_gaps import group_missing_shares, sanitize

    f = priv / f"features_{site}.parquet"
    a = priv / f"attrition_{site}.csv"
    if not (f.exists() and a.exists()) and (out / f.name).exists() and (out / a.name).exists():
        shutil.move(str(out / f.name), f)  # a folder from 0.24.0 or earlier: move the site-named files out of the shareable folder
        shutil.move(str(out / a.name), a)
        if (out / f"cohort_{site}.parquet").exists():
            shutil.move(str(out / f"cohort_{site}.parquet"), priv / f"cohort_{site}.parquet")
    m = priv / f"features_{site}.meta.json"
    if not (f.exists() and a.exists()):
        return False
    df = pd.read_parquet(f).assign(site_anon=label)  # the current labels, even if the saved run used others
    meta = json.loads(m.read_text(encoding="utf-8")) if m.exists() else {"address_table": "unknown (reused features from before 0.29.0)"}
    # the cohort build's own period-end warning, saved by 0.35.0 runs before the fix: it repeats the observation_period finding
    saved = [_build_note_finding(label, str(x.get("message", ""))) if _is_build_note(x) else dict(x, site=label)
             for x in meta.get("raised", [])
             if not (x.get("check") == "warning" and " observation periods end on " in str(x.get("message", "")))]
    if "settings" not in meta:
        saved.append({"site": label, "check": "stale_features", "severity": "warning",
                      "message": "reused features were saved before 0.29.0: the settings they were built with are unknown"})
    elif {**meta["settings"], **_implied_feature_rules(meta)} != settings:
        saved_settings = {**meta["settings"], **_implied_feature_rules(meta)}
        diff = sorted(k for k in set(settings) | set(saved_settings) if settings.get(k) != saved_settings.get(k))
        saved.append({"site": label, "check": "stale_features", "severity": "error",
                      "message": f"reused features were built with different settings ({', '.join(diff)}); rerun without --reuse-features"})
    now_prov = _site_provenance(db, site) if (db / f"omop_{site}.duckdb").exists() else None
    if not meta.get("provenance"):
        saved.append({"site": label, "check": "pooling_compatibility", "severity": "warning",
                      "message": "reused features were saved before 0.49.0: the package, DuckDB and vocabulary versions and the "
                                 "database they were built from are unknown"})
    elif not meta["provenance"].get("database_fingerprint"):
        # 0.49.0 could not fingerprint a site database whose vocabulary tables are views over central_vocabulary.duckdb
        saved.append({"site": label, "check": "pooling_compatibility", "severity": "warning",
                      "message": "reused features carry no database fingerprint: whether the site database changed since they "
                                 "were saved is unknown"})
    elif now_prov is not None and now_prov.get("database_fingerprint") != meta["provenance"].get("database_fingerprint"):
        saved.append({"site": label, "check": "pooling_compatibility", "severity": "error",
                      "message": "the site database changed (tables, columns or row counts) since these features were saved; "
                                 "rerun this site without --reuse-features"})
    acc.site_provenance[site] = dict(meta.get("provenance") or {**(now_prov or {}), "package_version": None, "duckdb_version": None})
    acc.address_used[label] = sanitize(str(meta.get("address_table")), scrub)
    gaps.coverage[label] = group_missing_shares(df, meta.get("feature_groups"))
    if meta.get("geography"):
        gaps.geography[label] = {k: v for k, v in meta["geography"].items() if k != "address_table"}
    gaps.gate(_with_coverage(saved, df, meta, label, gaps.threshold))
    acc.qualifying_stays[label] = meta.get("qualifying_stays")
    acc.redrawn_total += int(meta.get("redrawn") or 0)
    acc.note_meta(label, meta)
    if sensitivity:
        fa = priv / f"features_all_{site}.parquet"
        if not fa.exists():
            raise ValueError(f"sensitivity=True with reuse_features=True needs the saved all-stays features of every site "
                             f"({label} has none): rerun once without reuse_features.")
        acc.all_frames.append(pd.read_parquet(fa).assign(site_anon=label))
    acc.frames.append(df)
    acc.atts.append(pd.read_csv(a))
    return True


def _build_site_features(site: str, *, db: Path, priv: Path, labels: Mapping[str, str], settings: Mapping[str, Any],
                         scrub: Mapping[str, str], gaps: _GapLog, acc: _SiteResults, site_frame_kwargs: Mapping[str, Any]) -> None:
    """Builds one site's cohort and features, saves them to private_dir and gates its data-gap findings."""
    import warnings

    from omop_etl.data_gaps import group_missing_shares, sanitize

    label = labels[site]
    f = priv / f"features_{site}.parquet"
    a = priv / f"attrition_{site}.csv"
    m = priv / f"features_{site}.meta.json"
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        df, att, meta = _site_frame(db, site, work=priv, **site_frame_kwargs)
    df["site_anon"] = labels.get(site, site)
    acc.site_provenance[site] = dict(meta.get("provenance") or {})
    every = meta.pop("all_stays_frame", None)
    if every is not None:
        every["site_anon"] = labels.get(site, site)
        every.to_parquet(priv / f"features_all_{site}.parquet")
        acc.all_frames.append(every)
    acc.note_meta(label, meta)
    raised = _caught_findings(caught, label, scrub)
    acc.address_used[label] = sanitize(str(meta.get("address_table")), scrub)
    df.to_parquet(f)
    att.to_csv(a, index=False)
    m.write_text(json.dumps({**meta, "settings": settings, "raised": [{k: v for k, v in x.items() if k != "site"} for x in raised]}, indent=1, default=str),
                 encoding="utf-8")
    gaps.coverage[label] = group_missing_shares(df, meta.get("feature_groups"))
    if meta.get("geography"):
        gaps.geography[label] = {k: v for k, v in meta["geography"].items() if k != "address_table"}
    gaps.gate(_with_coverage(raised, df, meta, label, gaps.threshold))
    acc.qualifying_stays[label] = meta.get("qualifying_stays")
    acc.redrawn_total += int(meta.get("redrawn") or 0)
    acc.frames.append(df)
    acc.atts.append(att)


def _check_site_pooling(acc: _SiteResults, labels: Mapping[str, str], gaps: _GapLog) -> dict[str, Any]:
    """Every site's features must come from the same package, DuckDB line and vocabulary before they are pooled."""
    from omop_etl.run_manifest import PoolingCompatibilityError, check_pooling_compatibility

    try:
        return check_pooling_compatibility({labels[s_]: {"provenance": p_} for s_, p_ in acc.site_provenance.items()},
                                           checks=("package_version", "duckdb_version", "vocabulary_version", "cdm_version"))
    except PoolingCompatibilityError as exc:
        gaps.gate([{"site": "-", "check": "pooling_compatibility", "severity": "error", "message": " ".join(str(exc).split())}])
        return exc.report


def _export_champion_bundles(pooled: pd.DataFrame, res: Mapping[str, Any], priv: Path, *, random_state: int,
                             holdout_cutoff: str | None) -> dict[str, Any]:
    from omop_etl.champion import export_study_bundle

    if "XGBoost" not in res["summary"]["tuning"]:
        raise ValueError("export_champion=True needs XGBoost in the model grid (pip install xgboost).")
    sel = res["summary"]["tuning"]["XGBoost"]["best_by_f1"]
    champion = {"full": export_study_bundle(pooled, priv / "champion" / "full", config=sel, benchmark_manifest=res.get("benchmark"),
                                            random_state=random_state)}
    if holdout_cutoff:
        champion["pre_cutoff"] = export_study_bundle(pooled, priv / "champion" / f"pre_{holdout_cutoff}", config=sel,
                                                     benchmark_manifest=res.get("benchmark"), random_state=random_state,
                                                     holdout_cutoff=holdout_cutoff)
    return champion


def _stay_sensitivity_run(pooled: pd.DataFrame, all_frames: list[pd.DataFrame], dec: Mapping[str, Any], seeds: Sequence[int],
                          random_state: int) -> tuple[pd.DataFrame, dict[str, Any]]:
    from omop_etl.study_report import stay_sensitivity

    every_pooled = apply_lab_decisions(drop_duplicate_predictors(_canonical_order(all_frames)), dec)
    every_pooled = every_pooled[[c for c in pooled.columns if c in every_pooled.columns]]   # the primary models' columns
    if {"site_source", "person_id"} <= set(every_pooled.columns) and {"site_source", "person_id"} <= set(pooled.columns):
        # the primary cohort's patients only: a patient left out of the primary draw (outside a pinned draw) is not in the
        # sensitivity analyses either, so each seed draw has exactly the primary N (C18 had one stay more)
        keys_ = pd.MultiIndex.from_frame(pooled[["site_source", "person_id"]].astype(str))
        every_pooled = every_pooled[pd.MultiIndex.from_frame(every_pooled[["site_source", "person_id"]].astype(str)).isin(keys_)]
    return stay_sensitivity(every_pooled, seeds, random_state=random_state)


def _compare_with_workbook(wb_path: Path, compare_to: str | Path, out: Path, prefix: str) -> tuple[pd.DataFrame, pd.DataFrame]:
    from omop_etl.manuscript_tables import compare_workbooks, workbook_deltas, workbook_similarity

    summary, diffs = compare_workbooks(wb_path, compare_to)
    summary.to_csv(out / f"{prefix}_Comparison_Summary.csv", index=False)
    diffs.to_csv(out / f"{prefix}_Comparison_Differences.csv", index=False)
    workbook_similarity(wb_path, compare_to).to_csv(out / f"{prefix}_Similarity.csv", index=False)
    d_cells, d_rows = workbook_deltas(wb_path, compare_to)
    d_cells.to_csv(out / f"{prefix}_Deltas.csv", index=False)
    d_rows.to_csv(out / f"{prefix}_Delta_Rows.csv", index=False)
    return summary, diffs


def _privacy_scan(out: Path, staged: list[Path], names: list[str], manuscript_params: Any) -> tuple[dict[str, Any], list]:
    """Scans out_dir and the staged manuscript for site names; returns (record, hits)."""
    from omop_etl.run_privacy import scan, scan_files

    hits, skipped = scan(out, names)
    # the review-board statement and the affiliations may name the institution (Dr. Rubin, 2026-11-18); only the rendered
    # document is excused, and only inside those passages (C370 withheld its document for its own review-board statement)
    s_hits, s_skipped = scan_files(staged, names, allowed_passages=_allowed_passages(manuscript_params))
    hits += s_hits
    skipped += s_skipped
    # a document that could not be read is not called clean; images carry no searchable text here
    unread = [x for x in skipped if not x.split(" (")[0].lower().endswith((".png", ".jpg", ".jpeg", ".svg"))]
    privacy = {"checked": True, "n_names": len(names), "hits": len(hits), "not_scanned": skipped,
               "hit_files": sorted({h[0] for h in hits}), "unreadable": unread}
    if unread and not hits:
        hits = [(x, 0, "not readable, so not shown to be clean") for x in unread]
    return privacy, hits


def _write_run_records(out: Path, priv: Path, *, prefix, labels, sites, start, end, profile, preset, dec, pinned, acc: _SiteResults,
                       bmi_fill_used, sens_summary, observation_period_cap, hgb_from_hct, res, pooled, n_qualifying, n_bootstraps,
                       random_state, timings, c_params, address_table, ruca_crosswalk, sdi_table, sdi_cut_points, transfer_source_values,
                       label_mode, concept_sets, pinned_stays, compare_to, gaps: _GapLog, doc_record, privacy, run_stamp, pooling,
                       label_seed, run_args, cleared=None, rules=None) -> None:
    """``<prefix>_run.json`` (shareable) and ``<prefix>_run_private.json`` (private_dir: the --sites order and the command line)."""
    from omop_etl.data_gaps import GAP_CAUSES

    findings = gaps.findings
    (out / f"{prefix}_run.json").write_text(json.dumps({"n_sites": len(labels), "labels": sorted(labels.values()), "window": [start, end], "profile": profile, "preset": preset, "decisions": dec, "pinned": pinned is not None,
                                                     **({"random_draw_redrawn": acc.redrawn_total} if pinned is not None else {}),
                                                       "bmi_fill": bmi_fill_used,
                                                       **({"sensitivity": sens_summary} if sens_summary else {}),
                                                       **({"observation_period_cap": {"cap": observation_period_cap, "by_site": dict(sorted(acc.op_capped.items()))}}
                                                          if observation_period_cap is not None else {}),
                                                       "unit_converted": dict(sorted(acc.unit_converted.items())),
                                                       "medication_combination_share": dict(sorted(acc.combination_share.items())),
                                                       "hemoglobin_from_hematocrit": hgb_from_hct,
                                                       # the exact model columns, so a count that moves is explained by name (C370: 96, not the 97 expected)
                                                       "model_features": list((res.get("summary") or {}).get("features") or []),
                                                       "n": int(len(pooled)), "qualifying_stays": n_qualifying, "bootstraps": n_bootstraps, "random_state": random_state, "timings_seconds": timings,
                                                       "cohort_params": json.loads(json.dumps(c_params, default=str)),
                                                       "methods_rules": rules,
                                                       "address_table": {"requested": address_table, "used": dict(sorted(acc.address_used.items()))},
                                                       "sdoh": {"on": ruca_crosswalk is not None and sdi_table is not None, "sdi_cut_points": list(sdi_cut_points or ())},
                                                       "transfer_source_values": list(transfer_source_values), "site_labels": label_mode,
                                                       "concept_sets": concept_sets,
                                                       "inputs": {k: v for k, v in {"ruca_crosswalk": _file_fingerprint(ruca_crosswalk), "sdi_table": _file_fingerprint(sdi_table),
                                                                                     "pinned_stays": _file_fingerprint(pinned_stays), "compare_to": _file_fingerprint(compare_to)}.items() if v},
                                                       "data_checks": {"threshold": gaps.threshold, "allowed": gaps.allow, "findings": findings,
                                                                       "share_missing_by_group": dict(sorted(gaps.coverage.items())),
                                                                       "geography": dict(sorted(gaps.geography.items())),
                                                                       "n_errors_allowed": sum(1 for x in findings if x.get("severity") == "error"),
                                                                       "n_warnings": sum(1 for x in findings if x.get("severity") == "warning"),
                                                                       "by_cause": {c: sum(1 for x in findings if x.get("cause") == c) for c in GAP_CAUSES},
                                                                       "n_unexpected": sum(1 for x in findings if not x.get("expected")),
                                                                       "known_source_gaps": len(gaps.known_gaps)},
                                                       "document": doc_record, "privacy_check": privacy, "environment": run_environment(),
                                                       "provenance": run_stamp,
                                                       "preflight": None if cleared is None else cleared.record(),
                                                       "pooling_compatibility": {"checked": sorted(pooling["values"]),
                                                                                 "differences": [d["check"] for d in pooling["differences"]],
                                                                                 "allowed": pooling["allowed"]}}, indent=1, default=str), encoding="utf-8")
    # what only the operating site may see: the --sites order and the command line (with real names they reveal the labels)
    (priv / f"{prefix}_run_private.json").write_text(json.dumps({"sites": list(sites), "label_seed": label_seed, "address_table_by_site":
                                                                {s_: acc.address_used.get(labels[s_]) for s_ in sites}, "run_args": dict(run_args or {}),
                                                                "provenance_by_site": {s_: acc.site_provenance.get(s_) for s_ in sites}},
                                                               indent=1, default=str), encoding="utf-8")


def run_study(db_dir: str | Path, out_dir: str | Path, *, sites: Sequence[str], site_labels: Mapping[str, str] | str | Path | None = None, label_seed: int | None = None, labels_out: str | Path | None = None,
              start: str = "2017-01-01", end: str = "2022-09-30", cohort_params: Mapping[str, Any] | None = None, profile: str | None = "ederri",
              pinned_stays: str | Path | pd.DataFrame | None = None, ruca_crosswalk: str | Path | None = None, sdi_table: str | Path | None = None,
              sdi_cut_points: Sequence[float] | None = (25, 41, 58, 77), address_table: str | None = "auto", transfer_source_values: Sequence[str] = ("IP",),
              feature_kwargs: Mapping[str, Any] | None = None, n_bootstraps: int = 100, loso: bool = True, figures: bool = True,
              reuse_features: bool = False, compare_to: str | Path | None = None, prefix: str = "Study", random_state: int = 42,
              min_cell: int | None = 11, attrition_mode: str | None = None, table5: str | None = None, sdi_missing_term: bool | None = None,
              address_tie_break: str | None = None, address_undated: str | None = None, table6_increments: str | None = None, consort_final_steps: bool | None = None,
              age_method: str | None = None, concept_sets: str | None = None, table6_missing: str | None = None, last_lab_values: str | None = None,
              ineligible_draw: str | None = None, acute_labs: str | None = None,
              sheet_site_labels: Mapping[str, Mapping[str, str]] | None = None, preset: str = "package",
              private_dir: str | Path | None = None, document: bool = True, document_formats: Sequence[str] = ("docx", "pdf"),
              document_title: str | None = None, document_author: str = "", site_names: Sequence[str] | str | Path | None = None,
              privacy_check: bool = True, document_cache_dir: str | Path | None = None, allow_data_gaps: Sequence[str] = (),
              data_gap_threshold: float = 0.95, run_args: Mapping[str, Any] | None = None, check_only: bool = False,
              manuscript_profile: str | None = None, manuscript_params: Mapping[str, Any] | str | Path | None = None,
              known_source_gaps: Mapping[str, str] | Sequence[str] | str | Path | None = None, observation_period_cap: str | None = None,
              sensitivity: bool = False, sensitivity_seeds: Sequence[int] = tuple(range(1, 11)), save_benchmark: bool = False,
              export_champion: bool = False, holdout_cutoff: str | None = None, cleared: Any = None) -> dict[str, Any]:
    """Runs the whole study; returns ``{"data": pooled DataFrame, "tables": {...}, "workbook": Path, "files": [...], "comparison": (summary, differences) | None}``.

    ``db_dir`` holds ``omop_<site>.duckdb`` per site (and, optionally, ``central_vocabulary.duckdb``). ``site_labels`` maps site to the
    anonymous label used in the tables (default Site A, B, ... in the order of ``sites``); ``"random"`` assigns a random letter to each site
    (repeatable with ``label_seed``), a path reads a mapping saved by :func:`save_site_labels`, and ``labels_out`` saves the mapping used. The
    mapping is never written to the run record or the workbook: keep it private. ``pinned_stays`` (CSV or frame with
    ``site_source`` and ``visit_occurrence_id``) reproduces an earlier draw instead of the package's random stay rule.
    ``ruca_crosswalk`` + ``sdi_table`` turn on the SDI / RUCA features (cut points ``sdi_cut_points``, address history ``address_table``).
    ``transfer_source_values``: discharge source values recoded to a transfer (8717) so the transfer exclusion applies (``("IP",)`` for
    PCORnet-derived sites; pass ``()`` for none). ``reuse_features=True`` reads ``features_<site>.parquet`` from ``out_dir`` when present.
    ``compare_to``: a previous workbook to compare the new one with (:func:`omop_etl.manuscript_tables.compare_workbooks`).
    ``attrition_mode``: ``"windowed"`` (default; the steps that built the cohort, the date window second) or ``"full_history"`` (every rule over
    all history, then the window and one stay per patient last, which is how the manuscript's CONSORT table is laid out; costs one extra
    cohort build per site). ``table5`` / ``sdi_missing_term``: see :func:`omop_etl.manuscript_tables.manuscript_workbook`.
    ``sheet_site_labels``: ``{"Table S1": {label: other label}, "Table S3": {...}}`` relabels the sites of those sheets only (see
    :func:`omop_etl.manuscript_tables.manuscript_workbook`).
    ``save_benchmark=True`` (0.37.3, off by default) freezes the model benchmark in ``<private_dir>/benchmark``: row-level out-of-fold
    and leave-one-site-out predictions, fold ids and a manifest (:func:`omop_etl.study_report.write_benchmark_predictions`), so later
    models are compared on the same stays and folds. It changes no table.
    **Anonymity and sharing.** ``out_dir`` holds only shareable, anonymous outputs. The per-site intermediates (``features_<site>.parquet``,
    ``cohort_<site>.parquet``, ``attrition_<site>.csv``) carry the site key in their name and a ``site_source`` column, so they go to
    ``private_dir`` (default ``<out_dir>_private`` next to ``out_dir``; keep it unshared). Every site must have its own label
    (:func:`validate_site_labels`; a site without one used to appear under its own name). ``document=True`` (default) also writes
    ``<prefix>_Manuscript.docx`` / ``.pdf`` / ``.qmd`` from the workbook (:func:`omop_etl.manuscript_document.render_manuscript_document`,
    formats ``document_formats``; ``manuscript_profile`` ``"full"`` (default) writes the manuscript text from the package's versioned
    template, ``"tables_only"`` the tables under their sheet names; ``manuscript_params`` is the study team's own file of title, authors and
    review-board statement, never stored in the package; without Quarto the run record says what was not rendered; ``document_cache_dir``: a writable folder for
    Quarto's cache in a sandbox, see :func:`omop_etl.manuscript_document.renderer_env`). ``privacy_check=True`` (default) then scans
    every file in ``out_dir`` (text, workbook, DOCX and PDF text and metadata, :mod:`omop_etl.run_privacy`) for ``site_names`` (a list or
    a names file, one per line) and the site keys; a hit raises :class:`RunPrivacyError` after the run record is written, and the
    manuscript files are not moved into ``out_dir``.
    ``address_tie_break``: see :func:`omop_etl.geography.derive_geography_features`. ``preset`` names a set of the decisions above
    (:data:`STUDY_PRESETS`: ``"package"`` or ``"delivered_2026_11_11"``); any of ``attrition_mode``, ``table5``, ``sdi_missing_term``,
    ``address_tie_break``, ``address_undated``, ``table6_increments``, ``consort_final_steps``, ``age_method``, ``concept_sets``, ``table6_missing`` given (not None) overrides the preset. ``concept_sets`` picks the lab and vital definitions (see :data:`STUDY_DECISIONS`); the ``delivered_2026_11_11`` preset pins the pre-0.29.0 LOINC lists, so a rerun on a later release compares only cohort and modelling changes with the delivered workbook. The run record names the version used. :data:`STUDY_DECISIONS` lists the options. The result has ``timings`` (seconds per stage).
    **Data gaps fail the run.** Each site is checked as soon as it is built (:mod:`omop_etl.data_gaps`): no usable address table,
    a feature group missing (or all zero) for at least ``data_gap_threshold`` of the stays (SDI / RUCA included), a group that
    could not be computed, no reachable vocabulary, pinned stays not found, a site with no stays. Any of these raises
    :class:`omop_etl.data_gaps.DataGapError` (after writing ``<prefix>_data_gaps.json``) unless its check or group is named in
    ``allow_data_gaps`` (``"all"`` allows every one). Every finding, allowed or a plain warning, goes into ``<prefix>_run.json``
    with the address table used per site. ``check_only=True`` builds every site, collects every finding (no fail-fast), writes
    ``<prefix>_data_gaps.json`` and stops before any modelling: it raises ``DataGapError`` listing every gap of every site, or returns
    ``{"data_checks": [...], ...}`` when there is none. ``run_args`` (the command line) and the ``sites`` order are written only to
    ``<prefix>_run_private.json`` in ``private_dir``: together with real names they would reveal which label is which site.
    **Expected and unexpected findings (0.35.0).** Every finding gets a ``cause`` (:data:`omop_etl.data_gaps.GAP_CAUSES`):
    ``source_gap`` when ``known_source_gaps`` lists it (a file or mapping of the study team's confirmed source-extract gaps, see
    :func:`omop_etl.data_gaps.load_known_source_gaps`; such a gap never fails the run), ``intentional`` for a concept set that leaves
    codes out on purpose (listed once per study, not once per site), ``etl_mapping`` for rows that were not mapped or read, and
    ``unexplained`` for the rest. The run record counts them by cause.
    ``observation_period_cap`` (ISO date): observation periods are read as ending no later than this date (a temporary view; the
    databases are not changed), as :func:`omop_etl.build_omop_cdm.cap_observation_period` would write them, so the end-date spike of
    periods filled with the build date needs no manual repair. It must be at least the study end plus the follow-up window.
    ``sensitivity=True`` also extracts the features of every eligible stay in the window (``features_all_<site>.parquet`` in
    ``private_dir``) and runs :func:`omop_etl.study_report.stay_sensitivity`: the random draw repeated with each of
    ``sensitivity_seeds`` and every eligible stay scored with patient-grouped folds. The results go to ``<prefix>_Sensitivity.csv``,
    to ``sensitivity`` in the run record and to the manuscript's sensitivity paragraphs. The primary analysis does not change.
    ``cleared``: the :class:`omop_etl.preflight.ClearedRun` of this run's preflight. It must be for the same databases, window, preset,
    medication rule, observation period cap and package version, else the run stops before a site is built. Without it the run works as before and its record says that no
    preflight was cleared, which :func:`omop_etl.manuscript_checks.run_record_checks` does not accept for a final run.
    **Provenance and pooling (0.49.0).** Each site's features record :func:`omop_etl.run_manifest.run_provenance` of its database
    (package, DuckDB, vocabulary and CDM versions, database fingerprint). Before pooling, the sites must agree on package version,
    DuckDB major.minor, vocabulary release and CDM major.minor (check ``pooling_compatibility``, an error that ``allow_data_gaps`` can accept);
    reused features whose database has changed since they were saved fail the same check. ``<prefix>_run.json`` carries the
    pooled stamp (``provenance``: versions, distinct vocabulary releases, one fingerprint over all sites, no site letter beside
    any value); the per-site stamps go to ``<prefix>_run_private.json``. Last, ``<prefix>_manifest.json`` hashes every shareable
    file under that stamp (:func:`write_output_manifest`)."""
    if document and not check_only:
        require_manuscript_extra(pdf_scan=privacy_check and "pdf" in [str(f).lower() for f in document_formats])
    import time

    from omop_etl.data_gaps import assess, collapse_concept_set_exclusions, load_known_source_gaps
    from omop_etl.manuscript_tables import manuscript_workbook
    from omop_etl.study_report import build_study_tables

    dec = resolve_decisions(preset, attrition_mode=attrition_mode, table5=table5, sdi_missing_term=sdi_missing_term,
                            address_tie_break=address_tie_break, address_undated=address_undated, table6_increments=table6_increments,
                            consort_final_steps=consort_final_steps, age_method=age_method, concept_sets=concept_sets,
                            table6_missing=table6_missing, last_lab_values=last_lab_values,
                            ineligible_draw=ineligible_draw, acute_labs=acute_labs)
    attrition_mode, table5, sdi_missing_term, address_tie_break = (dec["attrition_mode"], dec["table5"], dec["sdi_missing_term"], dec["address_tie_break"])
    undated = dec["address_undated"]
    c_params = _study_cohort_params(cohort_params, age_method, dec)
    db, out = Path(db_dir), Path(out_dir)
    site_labels_arg = site_labels
    out.mkdir(parents=True, exist_ok=True)
    labels = _resolve_run_labels(sites, site_labels, label_seed)
    observation_period_cap = _check_observation_period_cap(observation_period_cap, end, c_params)
    if cleared is not None:
        _verify_cleared(cleared, db, labels, start, end, preset, c_params, observation_period_cap)
    priv = _private_run_dir(out, private_dir)
    if labels_out is not None:
        save_site_labels(labels, labels_out)
    pinned = None if pinned_stays is None else (pd.read_csv(pinned_stays) if isinstance(pinned_stays, (str, Path)) else pinned_stays)

    allow = [str(x) for x in (allow_data_gaps or ())]
    assess([], allow)  # unknown names are refused before any site is built
    known_gaps = load_known_source_gaps(known_source_gaps)
    gaps = _GapLog(out, prefix, data_gap_threshold, allow, known_gaps, {labels[s_]: s_ for s_ in sites}, check_only)
    scrub = _path_scrub(db, sites, labels)

    from omop_etl.concept_sets import concept_set_version_fingerprint, legacy_feature_codes

    concept_sets = concept_set_version_fingerprint(dec["concept_sets"])
    if dec["concept_sets"] == LEGACY_CONCEPT_SETS:
        # the pre-concept-set LOINC lists; an explicit lab_loincs / vital_loincs in feature_kwargs still wins
        legacy = legacy_feature_codes()
        feature_kwargs = {"lab_loincs": legacy["labs"], "vital_loincs": legacy["vitals"], **dict(feature_kwargs or {})}
        if "all" not in allow and "concept_set_coverage" not in allow:
            # the old lists are known to miss codes the bundled sets hold: reproducing them must not fail on it (still recorded)
            allow.append("concept_set_coverage")
    # how a missing in-stay BMI is filled (extract_benchmark_features' default for the profile); the Methods text describes it
    bmi_fill_used = (feature_kwargs or {}).get("bmi_fill") or ("derive_lookback" if profile in ("ederri", "both") else "derive")
    from omop_etl.manuscript_rules import methods_rules

    rules = methods_rules(c_params, transfer_source_values=transfer_source_values, feature_kwargs=feature_kwargs, min_cell=min_cell)
    settings = _feature_settings(start=start, end=end, profile=profile, concept_sets=concept_sets, c_params=c_params,
                                 attrition_mode=attrition_mode, address_table=address_table, address_tie_break=address_tie_break,
                                 undated=undated, ruca_crosswalk=ruca_crosswalk, sdi_table=sdi_table, sdi_cut_points=sdi_cut_points,
                                 transfer_source_values=transfer_source_values, pinned=pinned, dec=dec,
                                 observation_period_cap=observation_period_cap, feature_kwargs=feature_kwargs)

    if compare_to is not None and preset == "package":
        from omop_etl.data_gaps import classify_findings

        gaps.findings.extend(classify_findings([{"site": "-", "check": "preset", "severity": "warning", "cause": "intentional",
                             "message": "--compare-to with the default preset 'package': a workbook delivered under another preset (such as "
                                        "delivered_2026_11_11) differs in its decisions too, so not every difference is a data difference"}]))
    if pinned is not None and "site_source" in pinned:
        stray = sorted(set(pinned["site_source"].dropna().astype(str)) - set(map(str, sites)))
        if stray:
            gaps.gate([{"site": "-", "check": "pinned", "severity": "error",
                        "message": f"the pinned stay list names {len(stray)} site(s) that are not in --sites; their stays are not used"}])

    t_start = time.time()
    timings: dict[str, float] = {}
    acc = _SiteResults()
    site_frame_kwargs = dict(start=start, end=end, params=c_params, profile=profile, pinned=pinned, ruca=ruca_crosswalk, sdi=sdi_table,
                             cuts=sdi_cut_points, address_table=address_table, transfer_source_values=transfer_source_values,
                             feature_kwargs={"address_tie_break": address_tie_break, "address_undated": undated, **dict(feature_kwargs or {})},
                             attrition_mode=attrition_mode, redraw=dec["ineligible_draw"] == "redraw", random_state=random_state,
                             observation_period_cap=observation_period_cap, all_stays=sensitivity)
    for site in sites:
        t_site = time.time()
        if reuse_features and _reuse_site_features(site, db=db, out=out, priv=priv, label=labels[site], settings=settings,
                                                   sensitivity=sensitivity, scrub=scrub, gaps=gaps, acc=acc):
            continue
        _build_site_features(site, db=db, priv=priv, labels=labels, settings=settings, scrub=scrub, gaps=gaps, acc=acc,
                             site_frame_kwargs=site_frame_kwargs)
        timings[f"site_{labels.get(site, site)}"] = round(time.time() - t_site, 1)  # keyed by the anonymous letter: the run record is shareable and must not name sites
    pooling = _check_site_pooling(acc, labels, gaps)
    gaps.findings[:] = collapse_concept_set_exclusions(gaps.findings)   # an intentional concept-set exclusion is listed once per study
    if check_only:
        gaps.write()
        assess(gaps.findings, allow)  # raises with every site's gaps at once
        return {"data_checks": gaps.findings, "address_table": acc.address_used, "share_missing_by_group": gaps.coverage,
                "geography": gaps.geography, "private_dir": priv, "checked_only": True}
    pooled = _canonical_order(acc.frames)
    hgb_from_hct = hemoglobin_is_hematocrit(pooled)
    pooled = apply_lab_decisions(drop_duplicate_predictors(pooled), dec)  # Methods 2.2, Tables 1 and 4 and the models alike
    attrition = pd.concat(acc.atts, ignore_index=True)
    # Figure 1 always shows every step down to the analysed cohort, the grant protocol window included, so the figure, the text and
    # the tables give the same N; consort_final_steps only decides whether Table S3 of the workbook lists the last two steps
    first = figure1_attrition(attrition, start, end)
    if int(first["subjects_retained"].iloc[-1]) != int(len(pooled)):
        gaps.gate([{"site": "all", "check": "figure1_cohort", "severity": "warning",
                    "message": f"Figure 1 ends at {int(first['subjects_retained'].iloc[-1]):,} patients but the analysed cohort has {len(pooled):,}"}])
    if not dec["consort_final_steps"]:
        attrition = attrition[~_final_steps(attrition)].reset_index(drop=True)
    qualifying = [acc.qualifying_stays.get(labels[s_]) for s_ in sites]
    n_qualifying = sum(qualifying) if qualifying and all(q is not None for q in qualifying) else None
    t_tab = time.time()
    res = build_study_tables(pooled, out, prefix=prefix, n_bootstraps=n_bootstraps, loso=loso, attrition=first, figures=figures, workbook=False,
                             window=(start, end), min_cell=min_cell, random_state=random_state,
                             benchmark_dir=(priv / "benchmark") if save_benchmark else None)
    timings["tables_figures"] = round(time.time() - t_tab, 1)
    champion: dict[str, Any] | None = None
    if export_champion:
        t_ch = time.time()
        champion = _export_champion_bundles(pooled, res, priv, random_state=random_state, holdout_cutoff=holdout_cutoff)
        timings["champion_bundles"] = round(time.time() - t_ch, 1)
    wb = manuscript_workbook(pooled, res["tables"], out / f"{prefix}_Manuscript_Tables.xlsx", attrition=attrition, site_labels=labels, min_cell=min_cell,
                             title=document_title or f"{prefix} manuscript tables", byline=f"Authors: {document_author}" if document_author else "",
                             table5=table5, sdi_missing_term=sdi_missing_term,
                             table6_increments=dec["table6_increments"], table6_missing=dec["table6_missing"], sheet_site_labels=sheet_site_labels,
                             check_bootstrap_intervals=n_bootstraps >= 50)  # fewer draws: a smoke run, its percentile CIs are not meaningful
    # Dr. Rubin's BMI-by-age question (2026-11-23): written with every run, so a deliverable never needs it made by hand (C370)
    import warnings

    from omop_etl.data_gaps import DataGapWarning
    from omop_etl.manuscript_tables import bmi_age_readmission

    try:
        bmi_age_readmission(pooled, min_cell=min_cell).to_csv(out / f"{prefix}_BMI_by_Age.csv", index=False)
        res["files"].append(str(out / f"{prefix}_BMI_by_Age.csv"))
    except ValueError as e:  # no age or BMI column: say so in the run record rather than fail the run
        warnings.warn(DataGapWarning(f"BMI by age not written: {e}", "bmi_by_age"), stacklevel=2)
    sens_summary = None
    if sensitivity:
        t_sens = time.time()
        sens_tab, sens_summary = _stay_sensitivity_run(pooled, acc.all_frames, dec, sensitivity_seeds, random_state)
        sens_tab.to_csv(out / f"{prefix}_Sensitivity.csv", index=False)
        res["files"].append(str(out / f"{prefix}_Sensitivity.csv"))
        timings["sensitivity"] = round(time.time() - t_sens, 1)
        if n_qualifying is not None:  # the same stays by definition: one count in the text (reused features from before the fix)
            n_qualifying = int(sens_summary["all_stays_n"])
    comparison = None if compare_to is None else _compare_with_workbook(wb["path"], compare_to, out, prefix)
    files = res["files"] + [str(wb["path"])]
    doc_record: dict[str, Any] = {"requested": bool(document)}
    staged: list[Path] = []
    stage = priv / f"{prefix}_manuscript_build"
    if document:
        from omop_etl.manuscript_document import render_manuscript_document

        t_doc = time.time()
        shutil.rmtree(stage, ignore_errors=True)
        figs = [Path(x) for x in res["files"] if str(x).lower().endswith(".png")]
        d = render_manuscript_document(wb["path"], stage, prefix=prefix, figures=figs, window=(start, end), title=document_title,
                                       author=document_author, formats=document_formats, min_cell=min_cell, cache_dir=document_cache_dir,
                                       software_versions=run_environment(), profile=manuscript_profile, params=manuscript_params,
                                       run={"n_sites": len(labels), "window": [start, end], "decisions": dec, "bootstraps": n_bootstraps,
                                            "random_state": random_state, "preset": preset, "environment": run_environment(),
                                            "cohort_params": c_params, "methods_rules": rules, "qualifying_stays": n_qualifying,
                                            "hemoglobin_from_hematocrit": hgb_from_hct,  # the record has it; the live text needs it too (Kyle, 0.37.0 review)
                                            **({"random_draw_redrawn": acc.redrawn_total} if pinned is not None else {}), "bmi_fill": bmi_fill_used,
                                            **({"sensitivity": sens_summary} if sens_summary else {}),
                                            # the text names the fixed SDI cut points and the observation-period cap (0.36.1); the
                                            # document is rendered before the run record is written, so pass them as the record has them
                                            "sdoh": {"on": ruca_crosswalk is not None and sdi_table is not None, "sdi_cut_points": list(sdi_cut_points or ())},
                                            **({"observation_period_cap": {"cap": observation_period_cap}} if observation_period_cap is not None else {})},
                                       summary=res.get("summary"))
        staged = [d["qmd"], *([d["bib"]] if d.get("bib") else []), *d["files"].values()]
        doc_record.update({"renderer": d["renderer"], "files": [p.name for p in staged], "missing": d["missing"], "note": d["note"],
                           "cache": d["cache"], "cites_omop_duck_db": d.get("software"), "profile": d.get("profile"),
                           "template": d.get("template"), "text_missing": d.get("text_missing", [])})
        timings["document"] = round(time.time() - t_doc, 1)
    privacy: dict[str, Any] = {"checked": False}
    hits: list = []
    if privacy_check:
        names = _privacy_names(sites, labels, site_names)
        if names:
            privacy, hits = _privacy_scan(out, staged, names, manuscript_params)
    if staged and not hits:
        for p_ in staged:
            shutil.move(str(p_), out / p_.name)
        files += [str(out / p_.name) for p_ in staged]
    elif staged:  # the record must not say the manuscript was written when it was held back
        doc_record.update({"withheld": True, "files": [], "rendered": doc_record.get("files", []), "missing": list(document_formats),
                           "note": "; ".join(x for x in [doc_record.get("note"), "withheld: the privacy check found a site name; nothing was written to the output folder"] if x)})
    shutil.rmtree(stage, ignore_errors=True)
    timings["total"] = round(time.time() - t_start, 1)
    run_stamp = _pooled_provenance(acc.site_provenance)
    _write_run_records(out, priv, prefix=prefix, labels=labels, sites=sites, start=start, end=end, profile=profile, preset=preset, dec=dec,
                       pinned=pinned, acc=acc, bmi_fill_used=bmi_fill_used, sens_summary=sens_summary,
                       observation_period_cap=observation_period_cap, hgb_from_hct=hgb_from_hct, res=res, pooled=pooled,
                       n_qualifying=n_qualifying, n_bootstraps=n_bootstraps, random_state=random_state, timings=timings, c_params=c_params,
                       address_table=address_table, ruca_crosswalk=ruca_crosswalk, sdi_table=sdi_table, sdi_cut_points=sdi_cut_points,
                       transfer_source_values=transfer_source_values, label_mode=_label_mode(site_labels_arg), concept_sets=concept_sets,
                       pinned_stays=pinned_stays, compare_to=compare_to, gaps=gaps, doc_record=doc_record, privacy=privacy,
                       run_stamp=run_stamp, pooling=pooling, label_seed=label_seed, run_args=run_args, cleared=cleared, rules=rules)
    # last: every shareable file (run record, workbook, CSVs, figures, manuscript) hashed under the run's provenance stamp
    out_manifest = write_output_manifest(out, run_stamp, prefix=prefix)
    files.append(str(out_manifest))
    if hits:
        where = "; ".join(sorted({f"{h[0]} ({h[2]})" for h in hits})[:20])
        raise RunPrivacyError(f"{len(hits)} privacy finding(s) in the study outputs, reported by file only: {where}. "
                              "The manuscript DOCX/PDF were not written to the output folder. Do not share the folder until this is fixed.")
    return {"data": pooled, "tables": res["tables"], "workbook": wb["path"], "files": files, "comparison": comparison, "summary": res["summary"], "timings": timings,
            "document": doc_record, "privacy_check": privacy, "private_dir": priv, "data_checks": gaps.findings, "address_table": acc.address_used,
            "benchmark": res.get("benchmark"), "champion": champion}
