"""The run preflight: every check of the databases before the long work starts, and one gate that decides whether a run may go on.

Three steps:

1. A **terms file** (JSON) states what the run is: window, preset, package version, vocabulary release, sites by anonymous label,
   the diabetes medication rule, the observation period cap and the limits. A missing term stops everything before a database is opened.
2. :func:`run_preflight` opens the databases read-only, counts, and returns a :class:`PreflightReport`.
3. :func:`clear_run` is the only gate. It returns a :class:`ClearedRun`, or raises :class:`PreflightError` naming every check that
   fails or did not run and has no signed override.

A result holds a check name, a site label, counts, limits and a verdict. It has no text field and no table, so a patient row
has nowhere to go. The report still holds per-site counts: keep it private and share :meth:`PreflightReport.summary` instead.

R has the same functions, and both languages read each other's terms files, reports, site files and overrides.
"""

from __future__ import annotations

import csv
import datetime as _dt
import hashlib
import json
import re
import statistics
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

__all__ = ["ClearedRun", "PreflightError", "PreflightReport", "clear_run", "measure_preflight_baseline", "read_preflight_report",
           "run_preflight", "write_preflight_templates"]

FORMAT = 1
PASS, WARN, FAIL, NOT_RUN = "pass", "warn", "fail", "not_run"

#: share checks -> (table, date column, source code column, what makes a row miss). ``hba1c_unit`` is filled in by :func:`_share_sql`.
_SHARES: dict[str, tuple[str, str, str, str]] = {
    "unmapped_conditions": ("condition_occurrence", "condition_start_date", "condition_source_value", "COALESCE(m.condition_concept_id, 0) = 0"),
    "unmapped_measurements": ("measurement", "measurement_date", "measurement_source_value", "COALESCE(m.measurement_concept_id, 0) = 0"),
    "unmapped_drugs": ("drug_exposure", "drug_exposure_start_date", "drug_source_value", "COALESCE(m.drug_concept_id, 0) = 0"),
    "unmapped_procedures": ("procedure_occurrence", "procedure_date", "procedure_source_value", "COALESCE(m.procedure_concept_id, 0) = 0"),
    "discharge_status": ("visit_occurrence", "visit_start_date", "discharged_to_source_value", "COALESCE(m.discharged_to_concept_id, 0) = 0"),
    "hba1c_unit": ("measurement", "measurement_date", "unit_source_value", ""),
}
_TABLES = ("person", "visit_occurrence", "observation_period", "condition_occurrence", "drug_exposure", "measurement", "procedure_occurrence")
_ARMS = ("diagnosis", "medication", "hba1c")
_INPATIENT = "9201, 262"

#: check -> kind. ``flag``: any count fails. ``present``: a count of 0 fails. ``share``: count / total against the limits.
CHECKS: dict[str, str] = {
    "package_version": "flag",
    **{f"table_{t}": "present" for t in _TABLES},
    "vocabulary": "flag",
    "vocabulary_release": "flag",
    "database_build": "flag",
    "study_window": "flag",
    "observation_period_ends": "flag",
    **{c: "share" for c in _SHARES},
    **{f"diabetes_{a}": "present" for a in _ARMS},
    **{f"diabetes_{a}_change": "flag" for a in _ARMS},
}
#: Checks of the run as a whole; their site is ``"all"``.
_RUN_CHECKS = ("package_version",)
#: No override and no site file can relax these.
NEVER_OVERRIDE = frozenset({"vocabulary", *(f"table_{t}" for t in _TABLES)})
_CHANGE = tuple(f"diabetes_{a}_change" for a in _ARMS)

_SITE_LIMIT_MARGIN = 0.05         # a signed site share fails again once it has risen by this much
_BAND_WIDTH, _MAD_SCALE = 3.0, 1.4826
_BAND_MIN_ROWS, _BAND_MIN_QUARTERS = 1000, 4
_WINDOW_SLACK_DAYS = 90
_BLANK_CODES = {"", "ni", "un", "ot", "null", "none", "na", "n/a", "nan", "unknown"}
_TERMS = ("format", "study_window", "preset", "package_version", "vocabulary_version", "sites", "diabetes_drug_rule",
          "diabetes_drug_records", "diabetes_rxnorm_cuis", "observation_period_cap", "previous_report", "limits")


class PreflightError(RuntimeError):
    """The run may not go on. ``failures`` lists the blocking ``(check, site, verdict)``."""

    def __init__(self, message: str, failures: Sequence[tuple[str, str, str]] = ()) -> None:
        super().__init__(message)
        self.failures = list(failures)


def rule_id(rule: str, cuis: Any = None) -> str:
    """The medication rule as the report names it: a drug list is part of the rule, so it is named by its hash."""
    from omop_etl.cohort import _read_cuis

    if rule != "rxnorm_cuis":
        return rule
    codes = sorted(_read_cuis(cuis))
    return "rxnorm_cuis sha256:" + hashlib.sha256(",".join(codes).encode("ascii")).hexdigest()


def _min_band(check: str) -> float:
    return 0.005 if check == "hba1c_unit" else 0.01


def _verdict(kind: str, numerator: int, denominator: int, warn_low: float | None, warn: float | None, fail: float | None) -> str:
    if denominator <= 0:
        return NOT_RUN
    if kind == "present":
        return PASS if numerator > 0 else FAIL
    if kind == "flag":
        return FAIL if numerator > 0 else PASS
    if fail is None or warn is None:
        return NOT_RUN
    share = numerator / denominator
    if share >= fail:
        return FAIL
    return WARN if share >= warn or (warn_low is not None and share < warn_low) else PASS


@dataclass(frozen=True)
class PreflightCheck:
    """One check at one site. The verdict is computed from the counts and limits; it cannot be set to anything else."""

    check: str
    site: str
    numerator: int = 0
    denominator: int = 0
    explained: int = 0
    warn_low: float | None = None
    warn: float | None = None
    fail: float | None = None
    verdict: str = field(default="")

    def __post_init__(self) -> None:
        if self.check not in CHECKS:
            raise ValueError(f"unknown preflight check {self.check!r}")
        if not isinstance(self.site, str) or not self.site.strip():
            raise ValueError(f"{self.check}: a site label is required")
        for k in ("numerator", "denominator", "explained"):
            v = getattr(self, k)
            if isinstance(v, bool) or not isinstance(v, int) or v < 0:
                raise ValueError(f"{self.check}: {k} must be a count")
        for k in ("warn_low", "warn", "fail"):
            v = getattr(self, k)
            if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v <= 1):
                raise ValueError(f"{self.check}: {k} must be a share from 0 to 1")
        kind = CHECKS[self.check]
        if kind == "share" and self.numerator + self.explained > self.denominator:
            raise ValueError(f"{self.check}: more rows counted than there are")
        made = _verdict(kind, self.numerator, self.denominator, self.warn_low, self.warn, self.fail)
        if self.verdict not in ("", made):
            raise ValueError(f"{self.check}: verdict {self.verdict!r} does not follow from its counts and limits")
        object.__setattr__(self, "verdict", made)

    def _line(self) -> str:
        lim = ["" if v is None else f"{v:.6f}" for v in (self.warn_low, self.warn, self.fail)]
        return "|".join([self.check, self.site, str(self.numerator), str(self.denominator), str(self.explained), *lim, self.verdict])


@dataclass(frozen=True)
class PreflightReport:
    """The result of :func:`run_preflight`. ``report_id`` is a hash of everything in it, so an edited report is refused."""

    package_version: str
    terms_sha256: str
    window: tuple[str, str]
    preset: str
    diabetes_drug_rule: str
    diabetes_drug_records: str
    observation_period_cap: str
    previous_report: str
    databases: Mapping[str, str]
    checks: tuple[PreflightCheck, ...]
    created: str = ""

    @property
    def report_id(self) -> str:
        lines = [f"format|{FORMAT}", self.package_version, self.terms_sha256, *self.window, self.preset, self.diabetes_drug_rule,
                 self.diabetes_drug_records, self.observation_period_cap, self.previous_report]
        lines += [f"{s}|{self.databases[s]}" for s in sorted(self.databases)]
        lines += sorted(c._line() for c in self.checks)
        return "sha256:" + hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()

    def get(self, check: str, site: str = "all") -> PreflightCheck:
        found = [c for c in self.checks if (c.check, c.site) == (check, site)]
        if len(found) != 1:
            raise KeyError(f"{check} at {site}: {len(found)} results")
        return found[0]

    def blocking(self) -> list[PreflightCheck]:
        """Checks that stop the run unless overridden: every fail, and every check that did not run."""
        return [c for c in self.checks if c.verdict == FAIL or (c.verdict == NOT_RUN and not (c.check in _CHANGE and self.previous_report == "none"))]

    def summary(self) -> str:
        """The shareable Markdown: the worst verdict of each check over the sites, with no count, share or site."""
        order = {PASS: 0, NOT_RUN: 1, WARN: 2, FAIL: 3}
        out = ["# Run preflight", "", f"Package {self.package_version}. {len(self.databases)} site(s).", "", "| Check | Worst verdict |", "| --- | --- |"]
        for name in CHECKS:
            v = [c.verdict for c in self.checks if c.check == name]
            out.append(f"| {name.replace('_', ' ')} | {max(v, key=order.__getitem__).replace('_', ' ') if v else 'not run'} |")
        return "\n".join(out) + "\n"

    def write(self, path: str | Path) -> Path:
        """Writes the private report (JSON; it holds counts per site)."""
        rec = {"format": FORMAT, "report_id": self.report_id, "created": self.created, "package_version": self.package_version,
               "terms_sha256": self.terms_sha256, "window": list(self.window), "preset": self.preset,
               "diabetes_drug_rule": self.diabetes_drug_rule, "diabetes_drug_records": self.diabetes_drug_records,
               "observation_period_cap": self.observation_period_cap, "previous_report": self.previous_report, "databases": dict(self.databases),
               "checks": [{k: getattr(c, k) for k in _CHECK_FIELDS} for c in self.checks]}
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(rec, indent=1), encoding="utf-8")
        return path


_CHECK_FIELDS = ("check", "site", "numerator", "denominator", "explained", "warn_low", "warn", "fail", "verdict")
_REPORT_KEYS = {"format", "report_id", "created", "package_version", "terms_sha256", "window", "preset", "diabetes_drug_rule",
                "diabetes_drug_records", "observation_period_cap", "previous_report", "databases", "checks"}


def read_preflight_report(path: str | Path) -> PreflightReport:
    """Reads a report written by Python or R and refuses one that was edited."""
    rec = _read_json(path, "preflight report")
    _exact_keys(rec, _REPORT_KEYS, "preflight report")
    checks = []
    for c in rec["checks"]:
        _exact_keys(c, set(_CHECK_FIELDS), "a check in the preflight report")
        checks.append(PreflightCheck(**{**c, **{k: _count(c[k], k) for k in ("numerator", "denominator", "explained")}}))
    rep = PreflightReport(rec["package_version"], rec["terms_sha256"], (rec["window"][0], rec["window"][1]), rec["preset"], rec["diabetes_drug_rule"],
                          rec["diabetes_drug_records"], rec["observation_period_cap"], rec["previous_report"], dict(rec["databases"]), tuple(checks), rec["created"])
    if rep.report_id != rec["report_id"]:
        raise ValueError("the preflight report was changed after it was written (its report_id does not match); run the preflight again")
    return rep


# ---- input files -------------------------------------------------------------------------------------


def _read_json(path: str | Path, what: str) -> dict[str, Any]:
    p = Path(path)
    if not p.is_file():
        raise ValueError(f"{what}: file not found")
    data = json.loads(p.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(f"{what}: expected a JSON object")
    if data.get("format") != FORMAT:
        raise ValueError(f"{what}: format must be {FORMAT}")
    return data


def _exact_keys(data: Any, keys: Iterable[str], what: str) -> None:
    keys = set(keys)
    if not isinstance(data, Mapping):
        raise ValueError(f"{what}: expected an object")
    missing, extra = sorted(keys - set(data)), sorted(set(data) - keys)
    if missing or extra:
        raise ValueError(f"{what}: " + "; ".join(([f"missing {', '.join(missing)}"] if missing else []) + ([f"unknown {', '.join(extra)}"] if extra else [])))


def _count(v: Any, what: str) -> int:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != int(v):
        raise ValueError(f"{what} must be a whole number")
    return int(v)


def _text(v: Any, what: str) -> str:
    if not isinstance(v, str) or not v.strip():
        raise ValueError(f"{what} is missing")
    return v.strip()


def _date(v: Any, what: str) -> _dt.date:
    if not isinstance(v, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
        raise ValueError(f"{what} must be a date, YYYY-MM-DD")
    try:
        return _dt.date.fromisoformat(v)
    except ValueError:
        raise ValueError(f"{what} must be a date, YYYY-MM-DD") from None


def _read_terms(path: str | Path) -> dict[str, Any]:
    from omop_etl.cohort import _DIABETES_DRUG_RECORDS, _DIABETES_DRUG_RULES
    from omop_etl.run_manifest import file_sha256

    t = _read_json(path, "terms file")
    _exact_keys(t, _TERMS, "terms file")
    _exact_keys(t["study_window"], ("start", "end"), "terms file, study_window")
    start, end = (_date(t["study_window"][k], f"terms file: study_window {k}") for k in ("start", "end"))
    if start >= end:
        raise ValueError("terms file: study_window must start before it ends")
    for k in ("preset", "package_version", "vocabulary_version", "previous_report", "observation_period_cap"):
        _text(t[k], f"terms file: {k}")
    if t["observation_period_cap"] != "none" and _date(t["observation_period_cap"], "terms file: observation_period_cap (or 'none')") < end:
        raise ValueError("terms file: observation_period_cap is before the end of the study window")
    sites = t["sites"]
    if not isinstance(sites, list) or not sites:
        raise ValueError("terms file: sites is missing")
    for s in sites:
        _text(s, "terms file: a site label")
        if s != s.strip() or s == "all" or "|" in s or "\n" in s:
            raise ValueError("terms file: a site label cannot be 'all', hold '|' or start or end with a space")
    if len(set(sites)) != len(sites):
        raise ValueError("terms file: a site label is listed twice")
    if t["diabetes_drug_rule"] not in _DIABETES_DRUG_RULES or t["diabetes_drug_records"] not in _DIABETES_DRUG_RECORDS:
        raise ValueError(f"terms file: diabetes_drug_rule must be one of {_DIABETES_DRUG_RULES} and diabetes_drug_records one of {_DIABETES_DRUG_RECORDS}")
    if (t["diabetes_drug_rule"] == "rxnorm_cuis") != bool(t["diabetes_rxnorm_cuis"]):
        raise ValueError("terms file: diabetes_rxnorm_cuis goes with diabetes_drug_rule 'rxnorm_cuis', and only with it")
    _exact_keys(t["limits"], _SHARES, "terms file, limits")
    for name, lim in t["limits"].items():
        _exact_keys(lim, ("warn", "fail"), f"terms file, limits, {name}")
        w, f = lim["warn"], lim["fail"]
        if any(isinstance(x, bool) or not isinstance(x, (int, float)) for x in (w, f)) or not 0 < w <= f <= 1:
            raise ValueError(f"terms file: limits of {name} must satisfy 0 < warn <= fail <= 1")
    return {**t, "sha256": file_sha256(path)}


def _signed(e: Mapping[str, Any], what: str, today: _dt.date) -> None:
    _text(e["reason"], f"{what}: reason")
    _text(e["person"], f"{what}: person")
    if _date(e["date"], f"{what}: date") > today:
        raise ValueError(f"{what}: date is in the future")


def _read_site_file(path: str | Path, label: str, today: _dt.date) -> tuple[dict[str, list[str]], dict[str, float]]:
    """``(codes by check, share by check)`` of the entries that still count. An entry past its review date does not."""
    what = f"site file of {label}"
    d = _read_json(path, what)
    _exact_keys(d, ("format", "site", "local_codes", "limits"), what)
    if d["site"] != label:
        raise ValueError(f"{what}: it is signed for another site")
    codes: dict[str, list[str]] = {}
    shares: dict[str, float] = {}
    for e in d["local_codes"]:
        _exact_keys(e, ("check", "code", "reason", "person", "date", "review_by"), f"{what}, local_codes")
        if e["check"] not in _SHARES or e["check"] == "hba1c_unit":
            raise ValueError(f"{what}: local codes are for the unmapped shares and discharge status only")
        code = e["code"].strip() if isinstance(e["code"], str) else ""
        if code.lower() in _BLANK_CODES or any(x in code for x in "%*"):
            raise ValueError(f"{what}: a local code must be one exact code, not a blank value or a pattern")
        _signed(e, what, today)
        if _date(e["review_by"], f"{what}: review_by") >= today:
            codes.setdefault(e["check"], []).append(code)
    for e in d["limits"]:
        _exact_keys(e, ("check", "share", "reason", "person", "date", "review_by"), f"{what}, limits")
        if e["check"] not in _SHARES:
            raise ValueError(f"{what}: only the share checks can have a limit of their own")
        if e["check"] in shares:
            raise ValueError(f"{what}: two limits for {e['check']}")
        s = e["share"]
        if isinstance(s, bool) or not isinstance(s, (int, float)) or not 0 < s < 1:
            raise ValueError(f"{what}: share must be the site's current share, between 0 and 1")
        _signed(e, what, today)
        if _date(e["review_by"], f"{what}: review_by") >= today:
            shares[e["check"]] = float(s)
    return codes, shares


def _site_limits(check: str, terms: Mapping[str, Any], signed: float | None, band: tuple[float, float] | None) -> dict[str, float | None]:
    lim = terms["limits"][check]
    fail = float(lim["fail"]) if signed is None else min(1.0, signed + _SITE_LIMIT_MARGIN)
    if band is not None:
        low, warn = band
    else:
        low, warn = None, float(lim["warn"]) if signed is None else signed + _min_band(check)
    # six decimals, as in the report_id, so a value read back from JSON gives the same verdict
    return {"warn_low": None if low is None else round(low, 6), "warn": round(min(warn, fail), 6), "fail": round(fail, 6)}


def _read_bands(path: str | Path | None, sites: Sequence[str]) -> dict[tuple[str, str], tuple[float, float]]:
    """Each site's own warning band per share check: its median quarter plus or minus three scaled median absolute deviations, at least 1 point
    (0.5 for HbA1c) either way."""
    if path is None:
        return {}
    shares: dict[tuple[str, str], list[float]] = {}
    with open(path, newline="", encoding="utf-8") as fh:
        rows = csv.DictReader(fh)
        if rows.fieldnames != ["site", "check", "quarter", "missed", "explained", "denominator"]:
            raise ValueError("baseline file: not written by measure_preflight_baseline")
        for r in rows:
            if r["site"] not in sites:
                raise ValueError("baseline file: it holds a site that is not in the terms file")
            if int(r["denominator"]) >= _BAND_MIN_ROWS:
                shares.setdefault((r["check"], r["site"]), []).append((int(r["missed"]) - int(r["explained"])) / int(r["denominator"]))
    out = {}
    for (check, site), v in shares.items():
        if len(v) >= _BAND_MIN_QUARTERS:
            mid = statistics.median(v)
            half = max(_BAND_WIDTH * _MAD_SCALE * statistics.median(abs(x - mid) for x in v), _min_band(check))
            out[check, site] = (max(0.0, mid - half), min(1.0, mid + half))
    return out


# ---- measurement -------------------------------------------------------------------------------------


def _query(name: str, **values: Any) -> str:
    from omop_etl.build_omop_cdm import _resource_path

    text = Path(_resource_path("sql", "preflight_checks.sql")).read_text(encoding="utf-8")
    sql = next(b.split("\n", 1)[1] for b in text.split("-- name: ")[1:] if b.split("\n", 1)[0].strip() == name)
    sql = "\n".join(ln for ln in sql.splitlines() if not ln.startswith("--"))
    return re.sub(r"@(\w+)@", lambda m: str(values[m.group(1)]), sql)


def _open_site(database: str | Path, vocabulary: str | Path | None) -> Any:
    import duckdb

    from omop_etl.build_omop_cdm import sql_path_literal

    con = duckdb.connect()
    try:
        for path, alias in ((vocabulary, "central_vocab"), (database, "site_db")):
            if path is not None:
                if not Path(path).is_file():
                    raise ValueError("a site database or the vocabulary file was not found")
                con.execute(f"ATTACH {sql_path_literal(str(path))} AS {alias} (READ_ONLY)")
        con.execute("USE site_db")
    except Exception:
        con.close()
        raise
    return con


def _share_by_quarter(con: Any, check: str, terms: Mapping[str, Any], codes: Sequence[str]) -> list[tuple[str, int, int, int]]:
    from omop_etl.cohort import _hba1c_percent_sql, _hba1c_row_sql, _sql_str

    table, date, source, bad = _SHARES[check]
    where = "TRUE"
    if check == "discharge_status":
        where = f"m.visit_concept_id IN ({_INPATIENT})"
    if check == "hba1c_unit":
        where = f"m.value_as_number IS NOT NULL AND ({_hba1c_row_sql('m')})"
        bad = f"({_hba1c_percent_sql('m')}) IS NULL"
    sql = _query("share_by_quarter", table=table, date=date, source=f"m.{source}", bad=bad, where=where,
                 codes=", ".join(_sql_str(c) for c in codes) or "NULL", start=terms["study_window"]["start"], end=terms["study_window"]["end"])
    return [(str(q), int(d), int(m), int(e)) for q, d, m, e in con.execute(sql).fetchall()]


def _diabetes_people(con: Any, arm: str, terms: Mapping[str, Any]) -> int:
    from omop_etl._duckdb_compat import fetchone
    from omop_etl.cohort import (_HBA1C_DIABETES_PERCENT, _diabetes_diagnosis_sql, _diabetes_drug_sql, _hba1c_percent_sql, _hba1c_row_sql, _resolve_diabetes_drug_records,
                                 _resolve_diabetes_drug_rule)
    from omop_etl.exclusions import resolve_concept_ancestor_ref

    if arm == "diagnosis":
        table, alias, crit = "condition_occurrence", "co", _diabetes_diagnosis_sql(resolve_concept_ancestor_ref(con))
    elif arm == "medication":
        ancestors, ca = _resolve_diabetes_drug_rule(con, terms["diabetes_drug_rule"], terms["diabetes_rxnorm_cuis"] or None, None)
        records = _resolve_diabetes_drug_records(con, terms["diabetes_drug_records"], None)
        table, alias, crit = "drug_exposure", "de", _diabetes_drug_sql(terms["diabetes_drug_rule"], ancestors, ca, records)
    else:
        table, alias, crit = "measurement", "m", f"({_hba1c_percent_sql('m')}) >= {_HBA1C_DIABETES_PERCENT} AND ({_hba1c_row_sql('m')})"
    return int(fetchone(con.execute(_query("people", table=table, alias=alias, criterion=crit)))[0])


def _site_checks(con: Any, site: str, terms: Mapping[str, Any], codes: Mapping[str, Sequence[str]], shares: Mapping[str, float],
                 bands: Mapping[tuple[str, str], tuple[float, float]], previous: PreflightReport | None) -> tuple[str, list[PreflightCheck]]:
    import duckdb

    from omop_etl._duckdb_compat import fetchone
    from omop_etl.cohort import check_observation_period_ends
    from omop_etl.db_build import check_database_build
    from omop_etl.exclusions import resolve_concept_ancestor_ref
    from omop_etl.run_manifest import run_provenance

    out: list[PreflightCheck] = []

    def take(check: str, fn: Any, **limits: Any) -> None:
        try:
            got = fn()
        except (duckdb.Error, ValueError) as exc:  # never silent: the check is recorded as not run, which blocks
            warnings.warn(f"{check} could not be measured at one site ({type(exc).__name__})", stacklevel=2)
            got = (0, 0)
        out.append(PreflightCheck(check, site, *got, **limits))

    def rows(table: str) -> int:
        return int(fetchone(con.execute(f"SELECT count(*) FROM {table}"))[0])

    def share(check: str) -> tuple[int, int, int]:
        q = _share_by_quarter(con, check, terms, codes.get(check, ()))
        den, missed, explained = (sum(r[i] for r in q) for i in (1, 2, 3))
        return missed - explained, den, explained

    def window() -> tuple[int, int]:
        stays, short = fetchone(con.execute(_query("window_cover", slack=_WINDOW_SLACK_DAYS, inpatient=_INPATIENT, start=terms["study_window"]["start"],
                                                   end=terms["study_window"]["end"])))
        return int(short), int(stays > 0)

    def period_ends() -> tuple[int, int]:
        # a pile on or after the cap is what the cap is for: the run reads those periods as ending at the cap
        got, cap = check_observation_period_ends(con, warn=False), terms["observation_period_cap"]
        flagged = bool(got.get("flagged")) and (cap == "none" or str(got["end_date"])[:10] < cap)
        return int(flagged), int(rows("observation_period") > 0)

    prov = run_provenance(con)
    # an empty or absent table is a fail, not a check that did not run: the missing table is the finding
    for t in _TABLES:
        try:
            n = rows(t)
        except duckdb.Error:
            n = 0
        out.append(PreflightCheck(f"table_{t}", site, int(n > 0), 1))
    ca = resolve_concept_ancestor_ref(con)
    try:
        concepts = 0 if ca is None else rows(ca[: -len("concept_ancestor")] + "concept")
    except duckdb.Error:
        concepts = 0
    out.append(PreflightCheck("vocabulary", site, int(concepts == 0), 1))
    out.append(PreflightCheck("vocabulary_release", site, int(prov["vocabulary_version"] != terms["vocabulary_version"]), 1))
    # a database from another builder has no stamp: expected, so only a stale or newer build fails
    take("database_build", lambda: (int(check_database_build(con)["status"] in ("stale", "newer")), 1))
    take("study_window", window)
    take("observation_period_ends", period_ends)
    for c in _SHARES:
        take(c, lambda c=c: share(c), **_site_limits(c, terms, shares.get(c), bands.get((c, site))))
    for a in _ARMS:
        take(f"diabetes_{a}", lambda a=a: (_diabetes_people(con, a, terms), rows("person")))
        now = out[-1]
        change = (0, 0)
        if previous is not None and now.verdict != NOT_RUN:
            before = [c for c in previous.checks if (c.check, c.site) == (f"diabetes_{a}", site) and c.verdict != NOT_RUN]
            if before:
                change = (abs(now.numerator - before[0].numerator), now.denominator)
        out.append(PreflightCheck(f"diabetes_{a}_change", site, *change))
    fp = prov["database_fingerprint"]
    if not fp:
        raise ValueError("a site database could not be fingerprinted")
    return fp, out


def _check_sites(terms: Mapping[str, Any], databases: Mapping[str, Any]) -> None:
    if set(databases) != set(terms["sites"]):
        raise ValueError("the databases must be given for exactly the sites of the terms file, by label")


def run_preflight(terms: str | Path, databases: Mapping[str, str | Path], *, vocabulary: str | Path | None = None,
                  site_files: Mapping[str, str | Path] | None = None, baseline: str | Path | None = None,
                  previous: str | Path | None = None, today: _dt.date | None = None) -> PreflightReport:
    """Runs every check on every site database, read-only, and returns the report. It decides nothing: :func:`clear_run` does.

    ``terms`` is the terms file, ``databases`` maps each site label in it to a DuckDB file, and ``vocabulary`` is a separate vocabulary
    file. ``site_files`` maps a label to that site's signed file of local codes and limits. ``baseline`` is the file of
    :func:`measure_preflight_baseline`; with it a site's warnings come from its own usual range. ``previous`` is the report of the last
    cleared run, which the terms file must name by its ``report_id`` (or say ``"none"``). :func:`write_preflight_templates` writes blank files.
    """
    from omop_etl.run_manifest import _package_version

    t = _read_terms(terms)
    _check_sites(t, databases)
    today = today or _dt.date.today()
    if set(site_files or {}) - set(t["sites"]):
        raise ValueError("site_files names a site that is not in the terms file")
    prev = None if previous is None else read_preflight_report(previous)
    if (prev.report_id if prev else "none") != t["previous_report"]:
        raise ValueError("terms file: previous_report must be the report_id of the previous report given, or 'none' without one")
    rule = rule_id(t["diabetes_drug_rule"], t["diabetes_rxnorm_cuis"])
    if prev is not None and (prev.diabetes_drug_rule, prev.diabetes_drug_records) != (rule, t["diabetes_drug_records"]):
        warnings.warn("the previous report used another diabetes medication rule, so a change in who meets it is expected", stacklevel=2)
    signed = {s: _read_site_file(p, s, today) for s, p in (site_files or {}).items()}
    bands = _read_bands(baseline, t["sites"])
    version = _package_version()
    checks = [PreflightCheck("package_version", "all", int(version != t["package_version"]), 1)]
    fingerprints = {}
    for s in t["sites"]:
        codes, shares = signed.get(s, ({}, {}))
        con = _open_site(databases[s], vocabulary)
        try:
            fingerprints[s], got = _site_checks(con, s, t, codes, shares, bands, prev)
        finally:
            con.close()
        checks += got
    return PreflightReport(str(version), t["sha256"], (t["study_window"]["start"], t["study_window"]["end"]), t["preset"], rule,
                           t["diabetes_drug_records"], t["observation_period_cap"], t["previous_report"], fingerprints, tuple(checks), today.isoformat())


def measure_preflight_baseline(terms: str | Path, databases: Mapping[str, str | Path], out: str | Path, *, vocabulary: str | Path | None = None,
                               site_files: Mapping[str, str | Path] | None = None, today: _dt.date | None = None) -> Path:
    """Writes each site's share per quarter to a CSV, read-only: the baseline that ``run_preflight(baseline=)`` takes its bands from.

    The file holds counts per site and quarter. Keep it private, and measure it again only for a stated reason: a baseline
    that follows the data hides slow drift."""
    t = _read_terms(terms)
    _check_sites(t, databases)
    rows = []
    for s in t["sites"]:
        codes = _read_site_file(site_files[s], s, today or _dt.date.today())[0] if s in (site_files or {}) else {}
        con = _open_site(databases[s], vocabulary)
        try:
            for c in _SHARES:
                rows += [(s, c, q, missed, explained, den) for q, den, missed, explained in _share_by_quarter(con, c, t, codes.get(c, ()))]
        finally:
            con.close()
    path = Path(out)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh, lineterminator="\n")
        w.writerow(["site", "check", "quarter", "missed", "explained", "denominator"])
        w.writerows(rows)
    return path


# ---- the gate ----------------------------------------------------------------------------------------

_KEY = object()


class ClearedRun:
    """Proof that a report passed :func:`clear_run`, which is the only thing that makes one. ``run_study(cleared=)`` takes it."""

    __slots__ = ("report", "n_overrides")

    def __init__(self, report: PreflightReport, n_overrides: int, _key: object = None) -> None:
        if _key is not _KEY:
            raise TypeError("a ClearedRun comes from clear_run()")
        object.__setattr__(self, "report", report)
        object.__setattr__(self, "n_overrides", n_overrides)

    def __setattr__(self, *_: Any) -> None:
        raise AttributeError("a ClearedRun cannot be changed")

    def record(self) -> dict[str, Any]:
        """What the shareable run record says about the preflight: no site and no count of patients."""
        return {"cleared": True, "report_id": self.report.report_id, "terms_sha256": self.report.terms_sha256,
                "n_warnings": sum(c.verdict == WARN for c in self.report.checks), "n_overrides": self.n_overrides}

    def verify(self, *, databases: Mapping[str, str | None], window: Sequence[str], preset: str, diabetes_drug_rule: str = "names",
               diabetes_drug_records: str = "all", observation_period_cap: str | None = None) -> None:
        """Raises :class:`PreflightError` unless the run about to start is the one that was cleared."""
        from omop_etl.run_manifest import _package_version

        r = self.report
        pairs = {"package version": (_package_version(), r.package_version), "study window": (tuple(window), tuple(r.window)), "preset": (preset, r.preset),
                 "diabetes medication rule": ((diabetes_drug_rule, diabetes_drug_records), (r.diabetes_drug_rule, r.diabetes_drug_records)),
                 "observation period cap": (observation_period_cap or "none", r.observation_period_cap),
                 "sites": (sorted(databases), sorted(r.databases)), "databases": (dict(databases), dict(r.databases))}
        bad = [k for k, (now, was) in pairs.items() if now != was]
        if bad:
            raise PreflightError(f"the cleared preflight is for another run ({', '.join(bad)} differ); run the preflight again")


def _read_overrides(path: str | Path, report: PreflightReport, today: _dt.date) -> set[tuple[str, str]]:
    d = _read_json(path, "overrides file")
    _exact_keys(d, ("format", "report_id", "overrides"), "overrides file")
    if d["report_id"] != report.report_id:
        raise ValueError("overrides file: it was signed for another report; an override lapses when the databases, the terms or a result change")
    blocking = {(c.check, c.site) for c in report.blocking()}
    out: set[tuple[str, str]] = set()
    for e in d["overrides"]:
        _exact_keys(e, ("check", "site", "reason", "person", "date"), "overrides file")
        key = (e["check"], e["site"])
        if e["check"] in NEVER_OVERRIDE:
            raise ValueError(f"overrides file: {e['check']} cannot be overridden")
        if key not in blocking:
            raise ValueError(f"overrides file: {key[0]} at {key[1]} is not a failed check of this report")
        if key in out:
            raise ValueError(f"overrides file: {key[0]} at {key[1]} is listed twice")
        _signed(e, "overrides file", today)
        out.add(key)
    return out


def clear_run(report: PreflightReport | str | Path, overrides: str | Path | None = None, *, today: _dt.date | None = None) -> ClearedRun:
    """The gate. Returns a :class:`ClearedRun`, or raises :class:`PreflightError` with every check that stands in the way.

    A check blocks when it fails or did not run. Each one needs its own signed override (one check at one site, with a reason, a person
    and a date) in the ``overrides`` file, which names the report it was signed for. The vocabulary and the required tables cannot be overridden.
    """
    rep = report if isinstance(report, PreflightReport) else read_preflight_report(report)
    if not isinstance(rep.checks, tuple) or not all(isinstance(c, PreflightCheck) for c in rep.checks):
        raise PreflightError("the report holds something that is not a check result")
    want = sorted((c, s) for c in CHECKS for s in (("all",) if c in _RUN_CHECKS else rep.databases))
    have = sorted((c.check, c.site) for c in rep.checks)
    if not rep.databases or want != have:
        raise PreflightError("the report does not hold every check exactly once for every site")
    done = set() if overrides is None else _read_overrides(overrides, rep, today or _dt.date.today())
    left = [(c.check, c.site, c.verdict) for c in rep.blocking() if (c.check, c.site) not in done]
    if left:
        raise PreflightError("the run may not start:\n" + "\n".join(f"  {c} at {s}: {v.replace('_', ' ')}" for c, s, v in left), left)
    return ClearedRun(rep, len(done), _KEY)


def write_preflight_templates(directory: str | Path) -> list[Path]:
    """Copies the blank terms, site and overrides files into ``directory``. An existing file is never replaced."""
    from omop_etl.build_omop_cdm import _resource_path

    out = Path(directory)
    out.mkdir(parents=True, exist_ok=True)
    made = []
    for name in ("terms", "site", "overrides"):
        target = out / f"{name}.json"
        if target.exists():
            raise FileExistsError(f"{target.name} already exists")
        target.write_text(Path(_resource_path("extdata", "preflight", f"{name}.template.json")).read_text(encoding="utf-8"), encoding="utf-8")
        made.append(target)
    return made
