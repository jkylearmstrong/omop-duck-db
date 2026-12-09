"""Schema-driven DataQualityDashboard check catalog, executed in DuckDB SQL.

Where ``omop_etl.dqd.run_dqd`` runs a hand-picked set of checks, ``run_dqd_catalog`` generates the checks from the CDM
DDL (``load_cdm_schema``) so every table and field of the CDM is covered, one batched scan per table:

* ``cdmTable`` / ``cdmField``      - the table / column exists (conformance)
* ``isRequired``                   - NOT NULL columns hold no NULL (conformance)
* ``isPrimaryKey``                 - the table's key (``<table>_id``, or the CDM key for ``death``, ``concept`` etc.) is unique (conformance)
* ``isForeignKey``                 - ids resolve in person / visit / provider / care_site / location / concept (conformance)
* ``measureValueCompleteness``     - share of NULLs per field (completeness)
* ``standardConceptRecordCompleteness`` - share of ``*_concept_id = 0`` per field (completeness)
* ``visitPersonMatch``             - a row's ``visit_occurrence_id`` points at a visit of the same ``person_id`` (conformance)
* ``plausibleStartBeforeEnd``, ``plausibleAfterBirth``, ``plausibleBeforeDeath``, ``plausibleFutureDate`` (plausibility)

``plausibleFutureDate`` also flags ``observation_period`` ends set to the build date (the ETL default ``max_date``); read
those as a known artefact of the build date, not a regression.

Results use the OHDSI DQD JSON shape (Metadata / Overview / CheckResults) with ``category`` and ``context`` (Kahn
framework) added. This is a generated structural/temporal catalog, not the full ~4000-check OHDSI list: concept-level
checks that need per-concept reference data (``plausibleGender``, ``plausibleUnitConceptIds``, ``plausibleValueLow/High`` by concept;
``sanitize_measurements`` covers physiologic limits) are out of scope here.
"""

from __future__ import annotations

import datetime
import hashlib
from pathlib import Path
from typing import Any, Sequence

import duckdb

from omop_etl.dqd import _sanitize_bundled_limits, _sanitize_limits_cte, run_dqd
from omop_etl.export_targets import load_cdm_schema
from omop_etl.jsonio import strict_dumps
from omop_etl._duckdb_compat import fetchone

__all__ = ["run_dqd_catalog", "run_dqd_full", "dqd_provenance", "DQD_CATALOG_CHECKS"]

# check names that exist in the official DataQualityDashboard (checked against v2.x for CDM 5.4); the other catalog checks
# (plausibleFutureDate, visitPersonMatch) are extensions of this package and are labelled so in ``check_origin``
_OFFICIAL_DQD_CHECKS = frozenset({"cdmTable", "cdmField", "isRequired", "isPrimaryKey", "isForeignKey", "measureValueCompleteness",
                                  "standardConceptRecordCompleteness", "plausibleStartBeforeEnd", "plausibleAfterBirth",
                                  "plausibleBeforeDeath", "fkDomain", "isStandardValidConcept", "fkClass", "plausibleValueLow",
                                  "plausibleValueHigh", "sourceConceptRecordCompleteness", "measurePersonCompleteness",
                                  "measureConditionEraCompleteness", "measureObservationPeriodOverlap"})
DQD_CATALOG_CHECKS = ("cdmTable", "cdmField", "isRequired", "isPrimaryKey", "isForeignKey", "visitPersonMatch", "measureValueCompleteness",
                      "standardConceptRecordCompleteness", "sourceConceptRecordCompleteness", "fkDomain", "fkClass",
                      "isStandardValidConcept", "measurePersonCompleteness", "measureConditionEraCompleteness",
                      "measureObservationPeriodOverlap", "plausibleValueLow", "plausibleValueHigh", "plausibleStartBeforeEnd",
                      "plausibleAfterBirth", "plausibleBeforeDeath", "plausibleFutureDate")
_KAHN = {"cdmTable": ("Conformance", "Verification"), "cdmField": ("Conformance", "Verification"),
         "isRequired": ("Conformance", "Verification"), "isPrimaryKey": ("Conformance", "Verification"),
         "isForeignKey": ("Conformance", "Verification"), "visitPersonMatch": ("Conformance", "Verification"),
         "measureValueCompleteness": ("Completeness", "Verification"),
         "standardConceptRecordCompleteness": ("Completeness", "Verification"),
         "fkDomain": ("Conformance", "Verification"), "isStandardValidConcept": ("Conformance", "Verification"),
         "fkClass": ("Conformance", "Verification"), "sourceConceptRecordCompleteness": ("Completeness", "Verification"),
         "measurePersonCompleteness": ("Completeness", "Verification"), "measureConditionEraCompleteness": ("Completeness", "Verification"),
         "measureObservationPeriodOverlap": ("Plausibility", "Validation"),
         "plausibleValueLow": ("Plausibility", "Verification"), "plausibleValueHigh": ("Plausibility", "Verification"),
         "plausibleStartBeforeEnd": ("Plausibility", "Validation"), "plausibleAfterBirth": ("Plausibility", "Validation"),
         "plausibleBeforeDeath": ("Plausibility", "Validation"), "plausibleFutureDate": ("Plausibility", "Validation")}
_FK = {"person_id": "person", "visit_occurrence_id": "visit_occurrence", "preceding_visit_occurrence_id": "visit_occurrence",
       "visit_detail_id": "visit_detail", "provider_id": "provider", "care_site_id": "care_site", "location_id": "location"}
# the domain the concept of a clinical field must belong to (the official fkDomain check); a field is checked only when the
# concept table carries domain_id. Observation facts may also be carried by a Measurement-domain concept in some ETLs, so the
# measurement and observation fields accept both unless ``strict_domains`` is set.
_DOMAIN = {"condition_concept_id": ("Condition",), "drug_concept_id": ("Drug",), "procedure_concept_id": ("Procedure",),
           "device_concept_id": ("Device",), "visit_concept_id": ("Visit",), "specimen_concept_id": ("Specimen",),
           "measurement_concept_id": ("Measurement",), "observation_concept_id": ("Observation",),
           "gender_concept_id": ("Gender",), "race_concept_id": ("Race",), "ethnicity_concept_id": ("Ethnicity",),
           "unit_concept_id": ("Unit",)}
# fields whose concept must also be standard and valid (the official isStandardValidConcept)
_STANDARD = ("condition_concept_id", "drug_concept_id", "procedure_concept_id", "device_concept_id", "visit_concept_id",
             "specimen_concept_id", "measurement_concept_id", "observation_concept_id")
# the concept class the concept of a field must have (the official fkClass)
_CLASS = {("drug_era", "drug_concept_id"): ("Ingredient",), ("drug_strength", "ingredient_concept_id"): ("Ingredient",)}
# fixed plausible bounds (low, high) of a field; None leaves that side open. year_of_birth's upper bound is the run year
_RANGE = {("person", "year_of_birth"): (1850, "year"), ("drug_exposure", "days_supply"): (0, 365), ("drug_exposure", "quantity"): (0, None)}
# a person with no row in these tables is a completeness gap (the official measurePersonCompleteness)
_PERSON_TABLES = ("visit_occurrence", "condition_occurrence", "drug_exposure", "procedure_occurrence", "measurement", "observation",
                  "device_exposure")
# CDM keys that are not ``<table>_id``
_PK = {"death": "person_id", "concept_class": "concept_class_id", "vocabulary": "vocabulary_id", "domain": "domain_id",
       "relationship": "relationship_id", "concept": "concept_id", "cohort_definition": "cohort_definition_id"}
_VOCAB = {"concept", "vocabulary", "domain", "concept_class", "relationship", "concept_relationship", "concept_ancestor",
          "concept_synonym", "drug_strength", "source_to_concept_map", "cdm_source", "metadata", "cohort_definition"}


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def run_dqd_catalog(con: duckdb.DuckDBPyConnection, output_json: str | Path | None = None, *, cdm_version: str = "5.4",
                    tables: Sequence[str] | None = None, threshold_pct: float = 0.0,
                    value_completeness_threshold_pct: float = 100.0, zero_concept_threshold_pct: float = 10.0,
                    death_grace_days: int = 60, today: datetime.date | None = None,
                    strict_domains: bool = False, source_concept_threshold_pct: float = 100.0,
                    person_completeness_threshold_pct: float = 100.0) -> dict[str, Any]:
    """Generates and runs the catalog checks. A check fails when its violating share exceeds its threshold
    (``threshold_pct`` for conformance and plausibility; ``value_completeness_threshold_pct`` fails a field at or above
    that NULL share, so the default flags fully-empty fields; ``zero_concept_threshold_pct`` for unmapped concepts).

    ``fkDomain``, ``fkClass`` and ``isStandardValidConcept`` need a populated ``concept`` table with ``domain_id`` /
    ``concept_class_id`` (and ``standard_concept`` / ``invalid_reason``); without them those checks are not generated.

    Checked against the official DataQualityDashboard (2.9.1) on a planted fixture: the violated-row counts agree for every check both
    tools run on the same table and field. Differences by design: an empty clinical table is ``NOT_APPLICABLE`` for
    ``measurePersonCompleteness`` here (the official run counts all persons as missing, with a per-table threshold); the NULL-with-a-source-
    value cases the official concept-record check adds for a few fields are not counted; the official plausible-value checks have
    per-concept thresholds that this catalog does not.

    Completeness gaps: ``sourceConceptRecordCompleteness`` fails a ``*_source_concept_id`` that is 0 in at least
    ``source_concept_threshold_pct`` of rows (default 100, a field that is never mapped); ``measurePersonCompleteness`` fails a
    clinical table that has no row for at least ``person_completeness_threshold_pct`` of persons; ``measureConditionEraCompleteness``
    flags persons with conditions but no ``condition_era``. ``measureObservationPeriodOverlap`` flags overlapping observation periods
    of one person. ``plausibleValueLow`` / ``plausibleValueHigh`` check fixed bounds (birth year, days supply, quantity) and the
    bundled physiologic limits of ``measurement.value_as_number``; the latter apply only to rows whose ``unit_concept_id`` matches a
    limit, so an ETL that leaves it 0 gets ``NOT_APPLICABLE`` (use ``sanitize_measurements`` there). Not run: the per-concept
    plausibility checks of the official list (``plausibleGender``, ``plausibleUnitConceptIds`` ...); report the subset when you
    cite the result."""
    schema = load_cdm_schema()
    want = {t.lower() for t in tables} if tables else None
    today = today or datetime.date.today()
    info = con.execute("SELECT lower(table_name), lower(column_name), upper(data_type) FROM information_schema.columns "
                       "WHERE table_catalog = current_database() AND table_schema = current_schema()").fetchall()
    present: dict[str, dict[str, str]] = {}
    for t, c, d in info:
        present.setdefault(t, {})[c] = d
    results: list[dict[str, Any]] = []

    def add(name, tbl, fld, desc, viol, denom, thr, level="FIELD", cmp="gt"):
        if denom == 0:
            status, failed, pct = "NOT_APPLICABLE", False, 0.0
        else:
            pct = 100.0 * viol / denom
            failed = pct >= thr if cmp == "ge" else pct > thr
            status = "FAILED" if failed else "PASSED"
        cat, ctx = _KAHN[name]
        results.append({"check_id": f"CAT_{name}_{tbl}_{fld or 'TABLE'}".upper(), "check_name": name, "check_level": level,
                        "category": cat, "context": ctx, "cdm_table_name": tbl, "cdm_field_name": fld,
                        "check_origin": "DQD" if name in _OFFICIAL_DQD_CHECKS else "omop-duck-db",
                        "check_description": desc, "num_violated_rows": int(viol), "pct_violated_rows": round(pct, 4),
                        "num_denominator_rows": int(denom), "threshold_value": thr, "execution_status": status, "failed": failed})

    concept_rows = fetchone(con.execute("SELECT count(*) FROM concept"))[0] if "concept" in present else 0
    death_ok = "death" in present and {"person_id", "death_date"} <= set(present["death"])
    person_ok = "person" in present and "year_of_birth" in present["person"]
    for tbl, cols in schema.items():
        if want and tbl not in want:
            continue
        exists = tbl in present
        add("cdmTable", tbl, None, f"Table {tbl} exists in the database.", 0 if exists else 1, 1, 0.0, level="TABLE")
        if not exists:
            continue
        have = present[tbl]
        for c in cols:
            add("cdmField", tbl, c.name, f"Column {tbl}.{c.name} exists.", 0 if c.name in have else 1, 1, 0.0)
        usable = [c for c in cols if c.name in have]
        n = fetchone(con.execute(f"SELECT count(*) FROM {_q(tbl)}"))[0]
        aggs = []
        for c in usable:
            aggs.append(f"count(*) FILTER (WHERE {_q(c.name)} IS NULL)")
            aggs.append(f"count(*) FILTER (WHERE {_q(c.name)} = 0)" if c.name.endswith("_concept_id") else "0")
        row = fetchone(con.execute(f"SELECT {', '.join(aggs)} FROM {_q(tbl)}")) if usable else ()
        pk = _PK.get(tbl, f"{tbl}_id")
        for i, c in enumerate(usable):
            nulls, zeros = row[2 * i], row[2 * i + 1]
            if not c.nullable:
                add("isRequired", tbl, c.name, f"{tbl}.{c.name} is NOT NULL in the CDM.", nulls, n, threshold_pct)
            add("measureValueCompleteness", tbl, c.name, f"Share of NULL values in {tbl}.{c.name}.", nulls, n,
                value_completeness_threshold_pct, cmp="ge")
            if c.name.endswith("_concept_id") and not c.name.endswith("source_concept_id"):
                # like the official DQD, the denominator is the rows where the concept field is not NULL
                add("standardConceptRecordCompleteness", tbl, c.name, f"Share of {tbl}.{c.name} = 0 (unmapped).", zeros, n - nulls,
                    zero_concept_threshold_pct)
            elif c.name.endswith("source_concept_id"):
                add("sourceConceptRecordCompleteness", tbl, c.name, f"Share of {tbl}.{c.name} = 0 (source code not mapped to a concept).",
                    zeros, n - nulls, source_concept_threshold_pct, cmp="ge")
            bounds = _RANGE.get((tbl, c.name))
            if bounds and n:
                lo, hi = bounds[0], (today.year if bounds[1] == "year" else bounds[1])
                nn = n - nulls
                if lo is not None:
                    v = fetchone(con.execute(f"SELECT count(*) FROM {_q(tbl)} WHERE {_q(c.name)} < {lo}"))[0]
                    add("plausibleValueLow", tbl, c.name, f"{tbl}.{c.name} is at least {lo}.", v, nn, threshold_pct)
                if hi is not None:
                    v = fetchone(con.execute(f"SELECT count(*) FROM {_q(tbl)} WHERE {_q(c.name)} > {hi}"))[0]
                    add("plausibleValueHigh", tbl, c.name, f"{tbl}.{c.name} is at most {hi}.", v, nn, threshold_pct)
            if concept_rows and n and (tbl, c.name) in _CLASS and "concept_class_id" in present.get("concept", {}):
                lst = ", ".join("'" + a + "'" for a in _CLASS[(tbl, c.name)])
                v = fetchone(con.execute(f"SELECT count(*) FROM {_q(tbl)} t JOIN concept r ON r.concept_id = t.{_q(c.name)} "
                                f"WHERE t.{_q(c.name)} <> 0 AND r.concept_class_id NOT IN ({lst})"))[0]
                add("fkClass", tbl, c.name, f"The concept of {tbl}.{c.name} has class {'/'.join(_CLASS[(tbl, c.name)])}.", v, n, threshold_pct)
            if c.name == pk and n:
                # like the official DQD: every row whose key occurs more than once (not only the surplus copies)
                dup = fetchone(con.execute(f"SELECT count(*) FROM (SELECT count(*) OVER (PARTITION BY {_q(pk)}) AS k FROM {_q(tbl)}) WHERE k > 1"))[0]
                add("isPrimaryKey", tbl, pk, f"{tbl}.{pk} is unique.", dup, n, threshold_pct)
            ref = _FK.get(c.name)
            if ref and ref != tbl and ref in present and n:
                rid = f"{ref}_id" if c.name != "preceding_visit_occurrence_id" else "visit_occurrence_id"
                if rid in present[ref]:
                    v = fetchone(con.execute(f"SELECT count(*) FROM {_q(tbl)} t WHERE t.{_q(c.name)} IS NOT NULL AND NOT EXISTS "
                                    f"(SELECT 1 FROM {_q(ref)} r WHERE r.{_q(rid)} = t.{_q(c.name)})"))[0]
                    add("isForeignKey", tbl, c.name, f"{tbl}.{c.name} resolves in {ref}.{rid}.", v, n, threshold_pct)
                    if ref == "visit_occurrence" and c.name == "visit_occurrence_id" and "person_id" in have and "person_id" in present[ref]:
                        v = fetchone(con.execute(f"SELECT count(*) FROM {_q(tbl)} t JOIN {_q(ref)} r ON r.{_q(rid)} = t.{_q(c.name)} "
                                        f"WHERE t.person_id IS NOT NULL AND r.person_id <> t.person_id"))[0]
                        add("visitPersonMatch", tbl, c.name, f"{tbl}.person_id equals the person of its visit_occurrence.", v, n, threshold_pct)
            elif c.name.endswith("_concept_id") and concept_rows and tbl != "concept" and n:
                v = fetchone(con.execute(f"SELECT count(*) FROM {_q(tbl)} t WHERE t.{_q(c.name)} IS NOT NULL AND t.{_q(c.name)} <> 0 AND NOT EXISTS "
                                f"(SELECT 1 FROM concept r WHERE r.concept_id = t.{_q(c.name)})"))[0]
                add("isForeignKey", tbl, c.name, f"{tbl}.{c.name} resolves in concept.concept_id.", v, n, threshold_pct)
            if concept_rows and tbl != "concept" and n and c.name in _DOMAIN and "domain_id" in present.get("concept", {}):
                allowed = _DOMAIN[c.name] + (("Observation", "Measurement") if (c.name in ("measurement_concept_id", "observation_concept_id") and not strict_domains) else ())
                lst = ", ".join("'" + a + "'" for a in allowed)
                v = fetchone(con.execute(f"SELECT count(*) FROM {_q(tbl)} t JOIN concept r ON r.concept_id = t.{_q(c.name)} "
                                f"WHERE t.{_q(c.name)} <> 0 AND r.domain_id NOT IN ({lst})"))[0]
                add("fkDomain", tbl, c.name, f"The concept of {tbl}.{c.name} is in the {'/'.join(allowed)} domain.", v, n, threshold_pct)
            if (concept_rows and tbl != "concept" and n and c.name in _STANDARD
                    and {"standard_concept", "invalid_reason"} <= set(present.get("concept", {}))):
                v = fetchone(con.execute(f"SELECT count(*) FROM {_q(tbl)} t JOIN concept r ON r.concept_id = t.{_q(c.name)} "
                                f"WHERE t.{_q(c.name)} <> 0 AND (r.standard_concept IS DISTINCT FROM 'S' OR r.invalid_reason IS NOT NULL)"))[0]
                add("isStandardValidConcept", tbl, c.name, f"The concept of {tbl}.{c.name} is standard and valid.", v, n, threshold_pct)

        if tbl in _PERSON_TABLES and n and "person_id" in have and "person" in present and "person_id" in present["person"]:
            people = fetchone(con.execute("SELECT count(*) FROM person"))[0]
            miss = fetchone(con.execute(f"SELECT count(*) FROM person p WHERE NOT EXISTS (SELECT 1 FROM {_q(tbl)} t WHERE t.person_id = p.person_id)"))[0]
            add("measurePersonCompleteness", tbl, None, f"Share of persons with no row in {tbl}.", miss, people,
                person_completeness_threshold_pct, level="TABLE", cmp="ge")
        if tbl == "condition_era" and "condition_occurrence" in present and "person_id" in have and "person_id" in present["condition_occurrence"]:
            miss = fetchone(con.execute("SELECT count(DISTINCT person_id) FROM condition_occurrence o WHERE NOT EXISTS "
                               "(SELECT 1 FROM condition_era e WHERE e.person_id = o.person_id)"))[0]
            den = fetchone(con.execute("SELECT count(DISTINCT person_id) FROM condition_occurrence"))[0]
            add("measureConditionEraCompleteness", tbl, None, "Share of persons with a condition_occurrence but no condition_era.",
                miss, den, threshold_pct, level="TABLE")
        if tbl == "observation_period" and n and {"observation_period_id", "person_id", "observation_period_start_date",
                                                  "observation_period_end_date"} <= set(have):
            # a self-join, not a correlated EXISTS: DuckDB returned 0 for the EXISTS form on overlapping rows
            v = fetchone(con.execute("SELECT count(DISTINCT a.observation_period_id) FROM observation_period a JOIN observation_period b ON "
                            "b.person_id = a.person_id AND b.observation_period_id <> a.observation_period_id AND "
                            "b.observation_period_start_date <= a.observation_period_end_date AND "
                            "b.observation_period_end_date >= a.observation_period_start_date"))[0]
            add("measureObservationPeriodOverlap", tbl, "observation_period_start_date", "Observation periods of one person do not overlap.",
                v, n, threshold_pct)
        if tbl == "measurement" and n and {"measurement_concept_id", "unit_concept_id", "value_as_number"} <= set(have):
            lim = _sanitize_limits_cte(_sanitize_bundled_limits())
            lo, hi, den = fetchone(con.execute(
                f"WITH {lim} SELECT count(*) FILTER (WHERE m.value_as_number < l.min_value), count(*) FILTER (WHERE m.value_as_number > l.max_value), "
                "count(*) FROM measurement m JOIN lim l ON l.concept_id = m.measurement_concept_id AND l.unit_concept_id = m.unit_concept_id "
                "WHERE m.value_as_number IS NOT NULL"))
            add("plausibleValueLow", tbl, "value_as_number", "measurement.value_as_number is not below the bundled physiologic minimum "
                "(rows whose unit matches a limit).", lo, den, threshold_pct)
            add("plausibleValueHigh", tbl, "value_as_number", "measurement.value_as_number is not above the bundled physiologic maximum "
                "(rows whose unit matches a limit).", hi, den, threshold_pct)

        if tbl in _VOCAB or tbl in ("cohort", "person") or "person_id" not in have or not n:
            continue
        dates = [c.name for c in usable if have[c.name] == "DATE" or have[c.name].startswith("TIMESTAMP")]
        for sd in [d for d in dates if d.endswith(("_start_date", "_start_datetime"))]:
            ed = sd.replace("_start_date", "_end_date")
            if ed in dates:
                v = fetchone(con.execute(f"SELECT count(*) FROM {_q(tbl)} WHERE {_q(ed)} < {_q(sd)}"))[0]
                nn = fetchone(con.execute(f"SELECT count(*) FROM {_q(tbl)} WHERE {_q(ed)} IS NOT NULL AND {_q(sd)} IS NOT NULL"))[0]
                add("plausibleStartBeforeEnd", tbl, sd, f"{tbl}.{ed} is not before {sd}.", v, nn, threshold_pct)
        for d in dates:
            nn = fetchone(con.execute(f"SELECT count(*) FROM {_q(tbl)} WHERE {_q(d)} IS NOT NULL"))[0]
            if person_ok:
                v = fetchone(con.execute(f"SELECT count(*) FROM {_q(tbl)} t JOIN person p ON p.person_id = t.person_id "
                                f"WHERE t.{_q(d)} IS NOT NULL AND p.year_of_birth IS NOT NULL AND year(t.{_q(d)}) < p.year_of_birth"))[0]
                add("plausibleAfterBirth", tbl, d, f"{tbl}.{d} is not before the person's birth year.", v, nn, threshold_pct)
            if death_ok and tbl != "death":
                v = fetchone(con.execute(f"SELECT count(*) FROM {_q(tbl)} t JOIN (SELECT person_id, min(death_date) AS dd FROM death GROUP BY 1) x "
                                f"ON x.person_id = t.person_id WHERE t.{_q(d)} > x.dd + INTERVAL '{int(death_grace_days)}' DAY"))[0]
                add("plausibleBeforeDeath", tbl, d, f"{tbl}.{d} is within {int(death_grace_days)} days after death at most.", v, nn, threshold_pct)
            v = fetchone(con.execute(f"SELECT count(*) FROM {_q(tbl)} WHERE CAST({_q(d)} AS DATE) > DATE '{today.isoformat()}'"))[0]
            add("plausibleFutureDate", tbl, d, f"{tbl}.{d} is not after {today.isoformat()}.", v, nn, threshold_pct)

    return _package(results, cdm_version, output_json, dqd_provenance(con))


def dqd_provenance(con: duckdb.DuckDBPyConnection) -> dict[str, Any]:
    """Provenance stamped into a DQD result's ``Metadata``: the package and DuckDB versions, and an identity of the
    database checked.

    ``database_fingerprint`` is a SHA-256 over every table of the connection's current schema, its columns and types,
    and its row count, so two runs on the same CDM give the same value and a reloaded or changed CDM gives another.
    It does not read the file's bytes (cheap on a large CDM) and it holds no path, file name or count: a path can name
    a site, and the JSON is meant to be shareable. ``vocabulary_version`` is copied from ``cdm_source`` when present.
    """
    from omop_etl import __version__ as pkg_version

    cols = con.execute("SELECT lower(table_name), lower(column_name), upper(data_type) FROM information_schema.columns "
                       "WHERE table_catalog = current_database() AND table_schema = current_schema() "
                       "ORDER BY 1, ordinal_position").fetchall()
    tables: dict[str, list[str]] = {}
    for t, c, d in cols:
        tables.setdefault(t, []).append(f"{c}:{d}")
    h = hashlib.sha256()
    for t in sorted(tables):
        n = fetchone(con.execute(f"SELECT count(*) FROM {_q(t)}"))[0]
        h.update(f"{t}|{','.join(tables[t])}|{int(n)}\n".encode("utf-8"))
    vocab = None
    if "cdm_source" in tables and any(c.startswith("vocabulary_version:") for c in tables["cdm_source"]):
        row = fetchone(con.execute("SELECT max(vocabulary_version) FROM cdm_source"))
        vocab = row[0] if row else None
    return {"package": "omop-duck-db", "package_version": pkg_version, "duckdb_version": duckdb.__version__,
            "database_fingerprint": "sha256:" + h.hexdigest(), "database_tables": len(tables), "vocabulary_version": vocab}


def _package(results: list[dict[str, Any]], cdm_version: str, output_json: str | Path | None,
             provenance: dict[str, Any] | None = None) -> dict[str, Any]:
    applicable = [r for r in results if r["execution_status"] != "NOT_APPLICABLE"]
    failed = sum(1 for r in applicable if r["failed"])
    out = {"Metadata": {"cdm_version": cdm_version, "dqa_tool": "omop-duck-db native DQD catalog",
                        "execution_timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                        **(provenance or {})},
           "Overview": {"count_total": len(results), "count_not_applicable": len(results) - len(applicable),
                        "count_passed": len(applicable) - failed, "count_failed": failed,
                        "percent_passed": round(100.0 * (len(applicable) - failed) / len(applicable), 2) if applicable else 100.0},
           "CheckResults": results}
    if output_json is not None:
        p = Path(output_json)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(strict_dumps(out, indent=2), encoding="utf-8")
    return out


def run_dqd_full(con: duckdb.DuckDBPyConnection, output_json: str | Path | None = None, **catalog_kwargs: Any) -> dict[str, Any]:
    """``run_dqd`` (the hand-written checks) plus ``run_dqd_catalog`` in one DQD-shaped result."""
    base = run_dqd(con)
    cat = run_dqd_catalog(con, **catalog_kwargs)
    prov = {k: v for k, v in cat["Metadata"].items() if k not in ("cdm_version", "dqa_tool", "execution_timestamp")}
    return _package(base["CheckResults"] + cat["CheckResults"], catalog_kwargs.get("cdm_version", "5.4"), output_json, prov)
