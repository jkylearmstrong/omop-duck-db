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
framework) added.

Concept-level checks (``plausibleGender``, ``plausibleGenderUseDescendants``, ``plausibleUnitConceptIds``) read their parameters
from DQD's own curated table, bundled unchanged from DataQualityDashboard 2.9.1 (Apache-2.0) in ``inst/extdata/dqd`` (see
``PROVENANCE.md`` there): one check per row of that table, with DQD's per-concept threshold. DQD 2.9.1 runs no per-concept
``plausibleValueLow/High`` for CDM 5.4 (``sanitize_measurements`` covers physiologic limits). Official field-level checks not run
here: ``cdmDatatype``, ``sourceValueCompleteness``, ``withinVisitDates``, ``plausibleTemporalAfter``, ``plausibleDuringLife``.
"""

from __future__ import annotations

import csv
import datetime
from pathlib import Path
from typing import Any, Sequence

import duckdb

from omop_etl.build_omop_cdm import _resource_path
from omop_etl.dqd import _sanitize_bundled_limits, _sanitize_limits_cte, run_dqd
from omop_etl.export_targets import load_cdm_schema
from omop_etl.jsonio import strict_dumps
from omop_etl._duckdb_compat import fetchone

__all__ = ["run_dqd_catalog", "run_dqd_full", "dqd_concept_level_table", "dqd_provenance", "DQD_CATALOG_CHECKS"]

# check names that exist in the official DataQualityDashboard (checked against v2.x for CDM 5.4); the other catalog checks
# (plausibleFutureDate, visitPersonMatch) are extensions of this package and are labelled so in ``check_origin``
_OFFICIAL_DQD_CHECKS = frozenset({"cdmTable", "cdmField", "isRequired", "isPrimaryKey", "isForeignKey", "measureValueCompleteness",
                                  "standardConceptRecordCompleteness", "plausibleStartBeforeEnd", "plausibleAfterBirth",
                                  "plausibleBeforeDeath", "fkDomain", "isStandardValidConcept", "fkClass", "plausibleValueLow",
                                  "plausibleValueHigh", "sourceConceptRecordCompleteness", "measurePersonCompleteness",
                                  "measureConditionEraCompleteness", "measureObservationPeriodOverlap",
                                  "plausibleGender", "plausibleGenderUseDescendants", "plausibleUnitConceptIds"})
DQD_CATALOG_CHECKS = ("cdmTable", "cdmField", "isRequired", "isPrimaryKey", "isForeignKey", "visitPersonMatch", "measureValueCompleteness",
                      "standardConceptRecordCompleteness", "sourceConceptRecordCompleteness", "fkDomain", "fkClass",
                      "isStandardValidConcept", "measurePersonCompleteness", "measureConditionEraCompleteness",
                      "measureObservationPeriodOverlap", "plausibleValueLow", "plausibleValueHigh", "plausibleStartBeforeEnd",
                      "plausibleAfterBirth", "plausibleBeforeDeath", "plausibleFutureDate", "plausibleGender",
                      "plausibleGenderUseDescendants", "plausibleUnitConceptIds")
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
         "plausibleBeforeDeath": ("Plausibility", "Validation"), "plausibleFutureDate": ("Plausibility", "Validation"),
         "plausibleGender": ("Plausibility", "Validation"), "plausibleGenderUseDescendants": ("Plausibility", "Validation"),
         "plausibleUnitConceptIds": ("Plausibility", "Verification")}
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
                    value_completeness_threshold_pct: float | None = None, zero_concept_threshold_pct: float = 10.0,
                    death_grace_days: int = 60, today: datetime.date | None = None,
                    strict_domains: bool = False, source_concept_threshold_pct: float = 100.0,
                    person_completeness_threshold_pct: float = 100.0, concept_level: bool = True,
                    concept_threshold_pct: float | None = None,
                    concept_level_file: str | Path | None = None) -> dict[str, Any]:
    """Generates and runs the catalog checks. A check fails when its violating share exceeds its threshold
    (``threshold_pct`` for conformance and plausibility; ``zero_concept_threshold_pct`` for unmapped concepts).

    ``measureValueCompleteness`` reports the NULL share of every field. By default only a required field that is fully empty fails: the
    CDM lets the others be empty (``person.provider_id``, ``visit_detail_id``), so an empty one passes with ``pct_violated_rows`` 100.
    ``value_completeness_threshold_pct`` fails every field at or above that NULL share, optional ones too (100 flags each fully empty field).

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
    limit, so an ETL that leaves it 0 gets ``NOT_APPLICABLE`` (use ``sanitize_measurements`` there).

    Concept-level checks (``concept_level=True``, the default) come from DQD 2.9.1's curated table (``dqd_concept_level_table``),
    one result per row, ``check_level`` ``CONCEPT`` with ``concept_id`` / ``concept_name`` added, the same SQL semantics as DQD:
    ``plausibleGender`` counts rows of a gender-specific condition or procedure concept whose person has another
    ``gender_concept_id`` (an unknown gender counts as implausible, as in DQD; rows without a person row count only in the
    denominator); ``plausibleGenderUseDescendants`` does the same for every descendant of a list of ancestors through
    ``concept_ancestor`` (a row under two listed ancestors counts twice, as in DQD); ``plausibleUnitConceptIds`` counts
    measurement rows of a concept whose ``unit_concept_id`` is not one of its plausible units (unit 0 and NULL are left to
    ``standardConceptRecordCompleteness``; ``-1`` means the only plausible unit is none). A check fails when its violated share
    exceeds DQD's per-concept threshold, or ``concept_threshold_pct`` when given. A concept with no rows is ``NOT_APPLICABLE``.
    The gender checks need ``person.gender_concept_id`` (and ``concept_ancestor`` for the descendant form); without them they
    are not generated. ``concept_level_file`` reads another copy of the table (same columns), e.g. from a newer DQD release.
    The rest of the official list is not run (see the module docstring); report the subset when you cite the result."""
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
        return results[-1]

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
            strict = value_completeness_threshold_pct is not None
            add("measureValueCompleteness", tbl, c.name, f"Share of NULL values in {tbl}.{c.name}.", nulls, n,
                value_completeness_threshold_pct if strict else 100.0, cmp="ge" if strict or not c.nullable else "gt")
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

    if concept_level:
        _concept_level_checks(con, present, want, add, dqd_concept_level_table(concept_level_file), concept_threshold_pct)
    return _package(results, cdm_version, output_json, dqd_provenance(con))


_CONCEPT_LEVEL_FILE = "OMOP_CDMv5.4_Concept_Level.csv"
_GENDER = {"male": 8507, "female": 8532}
# check -> (column that selects the rows, as DQD's evaluationFilter; parameter column; threshold column)
_CONCEPT_LEVEL = {"plausibleGender": ("plausibleGender", "plausibleGender", "plausibleGenderThreshold"),
                  "plausibleGenderUseDescendants": ("plausibleGenderUseDescendants", "plausibleGenderUseDescendants",
                                                    "plausibleGenderUseDescendantsThreshold"),
                  "plausibleUnitConceptIds": ("plausibleUnitConceptIdsThreshold", "plausibleUnitConceptIds",
                                              "plausibleUnitConceptIdsThreshold")}


def _ids(text: str, where: str) -> list[int]:
    out: list[int] = []
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            v = int(part)
        except ValueError as e:
            raise ValueError(f"{where}: {text!r} is not a comma-separated list of concept ids") from e
        if v not in out:
            out.append(v)
    return out


def dqd_concept_level_table(path: str | Path | None = None) -> list[dict[str, Any]]:
    """The concept-level checks of the bundled DQD table (``inst/extdata/dqd/OMOP_CDMv5.4_Concept_Level.csv``, DQD 2.9.1).

    One dict per (row, check) for ``plausibleGender``, ``plausibleGenderUseDescendants`` and ``plausibleUnitConceptIds``:
    ``check_name``, ``table`` / ``field`` (lower case), ``concept_ids`` (list; the ancestors for the descendant form),
    ``concept_id`` / ``concept_name`` as written in the table, ``threshold`` (percent; DQD's blank means 0), and ``gender``
    (8507 / 8532) or ``units`` (plausible unit concept ids; empty when the only plausible unit is none, DQD's ``-1``)."""
    path = Path(path) if path is not None else Path(_resource_path("extdata", "dqd", _CONCEPT_LEVEL_FILE))
    if not path.exists():
        raise FileNotFoundError(f"DQD concept-level table not found at {path}. A source checkout needs inst/extdata/dqd/"
                                f"{_CONCEPT_LEVEL_FILE}; an installed wheel ships it as omop_etl/resources/extdata/dqd/{_CONCEPT_LEVEL_FILE}.")
    out: list[dict[str, Any]] = []
    with open(path, newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        need = {"cdmTableName", "cdmFieldName", "conceptId", "conceptName"} | {c for v in _CONCEPT_LEVEL.values() for c in v}
        absent = sorted(need - set(reader.fieldnames or []))
        if absent:
            raise ValueError(f"{path} is missing column(s) {absent}")
        for rec in reader:
            where = f"{path} line {reader.line_num}"
            for check, (sel, par, thr) in _CONCEPT_LEVEL.items():
                if not (rec[sel] or "").strip():
                    continue
                item = {"check_name": check, "table": rec["cdmTableName"].strip().lower(), "field": rec["cdmFieldName"].strip().lower(),
                        "concept_ids": _ids(rec["conceptId"], where), "concept_id": rec["conceptId"].strip(),
                        "concept_name": rec["conceptName"].strip(), "threshold": float(rec[thr]) if (rec[thr] or "").strip() else 0.0}
                if not item["concept_ids"]:
                    raise ValueError(f"{where}: no conceptId for {check}")
                if check == "plausibleUnitConceptIds":
                    units = _ids(rec[par] or "", where)
                    if not units:
                        raise ValueError(f"{where}: {check} has a threshold but no plausible units")
                    item["units"] = [] if units == [-1] else units
                else:
                    g = _GENDER.get((rec[par] or "").strip().lower())
                    if g is None:
                        raise ValueError(f"{where}: {check} must be Male or Female, not {rec[par]!r}")
                    item["gender"] = g
                out.append(item)
    return out


def _values(rows: list[tuple[int, ...]], alias: str, names: str) -> str:
    """An inline ``(VALUES ...) alias(names)`` of integers (never user text)."""
    return "(VALUES " + ", ".join("(" + ", ".join(str(int(x)) for x in r) + ")" for r in rows) + f") {alias}({names})"


def _concept_level_checks(con, present, want, add, rows: list[dict[str, Any]], threshold_override: float | None) -> None:
    def has(t: str, *cols: str) -> bool:
        return t in present and all(c in present[t] for c in cols)

    groups: dict[tuple[str, str, str], list[int]] = {}
    for i, r in enumerate(rows):
        groups.setdefault((r["check_name"], r["table"], r["field"]), []).append(i)
    for (check, tbl, fld), idx in groups.items():
        if (want and tbl not in want) or not has(tbl, fld):
            continue
        t, f = _q(tbl), _q(fld)
        if check == "plausibleUnitConceptIds":
            if tbl != "measurement" or not has(tbl, "unit_concept_id"):
                continue
            c = _values([(i, cid) for i in idx for cid in rows[i]["concept_ids"]], "c", "rid, cid")
            u = _values([(i, x) for i in idx for x in rows[i]["units"]] or [(-1, -1)], "u", "rid, unit")
            den = dict(con.execute(f"SELECT c.rid, count(*) FROM {t} m JOIN {c} ON m.{f} = c.cid "  # noqa: S608 - ints and quoted names
                                   "WHERE m.unit_concept_id <> 0 OR m.unit_concept_id IS NULL GROUP BY 1").fetchall())
            viol = dict(con.execute(f"SELECT c.rid, count(*) FROM {t} m JOIN {c} ON m.{f} = c.cid "
                                    f"LEFT JOIN {u} ON u.rid = c.rid AND u.unit = m.unit_concept_id "
                                    "WHERE m.unit_concept_id IS NOT NULL AND m.unit_concept_id <> 0 AND u.rid IS NULL GROUP BY 1").fetchall())
        else:
            if not (has(tbl, "person_id") and has("person", "person_id", "gender_concept_id")):
                continue
            k = _values([(i, cid, rows[i]["gender"]) for i in idx for cid in rows[i]["concept_ids"]], "k", "rid, cid, g")
            if check == "plausibleGender":
                src = f"{t} x JOIN {k} ON x.{f} = k.cid"
            else:
                if not has("concept_ancestor", "ancestor_concept_id", "descendant_concept_id"):
                    continue
                src = f"{t} x JOIN concept_ancestor ca ON ca.descendant_concept_id = x.{f} JOIN {k} ON k.cid = ca.ancestor_concept_id"
            den = dict(con.execute(f"SELECT k.rid, count(*) FROM {src} GROUP BY 1").fetchall())
            viol = dict(con.execute(f"SELECT k.rid, count(*) FROM {src} JOIN person p ON p.person_id = x.person_id "
                                    "WHERE p.gender_concept_id <> k.g GROUP BY 1").fetchall())
        for i in idx:
            r = rows[i]
            thr = r["threshold"] if threshold_override is None else threshold_override
            if check == "plausibleUnitConceptIds":
                desc = (f"Rows of concept {r['concept_id']} ({r['concept_name']}) whose unit_concept_id is not one of "
                        f"{', '.join(map(str, r['units'])) or 'no unit'}.")
            else:
                sex = "Male" if r["gender"] == 8507 else "Female"
                what = f"descendants of concept {r['concept_id']}" if check.endswith("UseDescendants") else f"concept {r['concept_id']}"
                desc = f"Rows of {what} ({r['concept_name']}) in persons whose gender is not {sex}."
            row = add(check, tbl, fld, desc, viol.get(i, 0), den.get(i, 0), thr, level="CONCEPT")
            row["check_id"] = f"CAT_{check}_{tbl}_{fld}_{'_'.join(map(str, r['concept_ids']))}".upper()
            row["concept_id"], row["concept_name"] = r["concept_id"], r["concept_name"]


def dqd_provenance(con: duckdb.DuckDBPyConnection) -> dict[str, Any]:
    """Provenance stamped into a DQD result's ``Metadata``: the package and DuckDB versions, and an identity of the
    database checked.

    ``database_fingerprint`` is a SHA-256 over every table of the connection's current schema, its columns and types,
    and its row count, so two runs on the same CDM give the same value and a reloaded or changed CDM gives another.
    It does not read the file's bytes (cheap on a large CDM) and it holds no path, file name or count: a path can name
    a site, and the JSON is meant to be shareable. ``vocabulary_version`` is copied from ``cdm_source`` when present.
    """
    from omop_etl import __version__ as pkg_version
    from omop_etl.run_manifest import database_fingerprint

    fp = database_fingerprint(con)
    cdm_cols = {r[0] for r in con.execute("SELECT lower(column_name) FROM information_schema.columns WHERE table_catalog = "
                                          "current_database() AND table_schema = current_schema() AND lower(table_name) = 'cdm_source'").fetchall()}
    vocab = None
    if "vocabulary_version" in cdm_cols:
        row = fetchone(con.execute("SELECT max(vocabulary_version) FROM cdm_source"))
        vocab = row[0] if row else None
    return {"package": "omop-duck-db", "package_version": pkg_version, "duckdb_version": duckdb.__version__,
            **fp, "vocabulary_version": vocab}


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
