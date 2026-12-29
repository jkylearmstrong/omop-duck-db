"""What changed in one patient's OMOP record between two dates (experimental, outside the 1.0.0 API).

:func:`snapshot_delta` takes two snapshots of a patient, one at ``t0`` and one at ``t1``, and compares them concept by concept. A snapshot at ``t``
reads only records dated on or before ``t``; with ``lookback_days`` it also leaves out records dated ``lookback_days`` or more before ``t``.

``delta_kind`` is one of :data:`DELTA_KINDS`:

* ``GAINED`` / ``DROPPED`` - the concept is in one snapshot only. Without ``lookback_days`` a snapshot only grows, so ``DROPPED`` cannot happen.
* ``NEWLY_OBSERVED`` / ``NEWLY_MISSING`` - the concept is in both, with a number in one only. ``NEWLY_MISSING`` needs ``lookback_days`` too.
* ``UNIT_CHANGED`` - both have a number, in different units (or one without a unit). No difference is given, because it would mean nothing.
* ``CHANGED`` / ``UNCHANGED`` - the same number or not; for concepts without a number, ``UNCHANGED``.

What it does not do:

* It goes by the date of the event, not by the day the record was entered. A diagnosis coded after discharge but dated at admission is in every
  snapshot from admission on. So "on or before ``t``" alone does not prove that something was known at ``t``.
* Dates only. A record of day ``t`` counts, whatever its time of day.
* It returns rows about one patient: keep the result private.
"""

from __future__ import annotations

import datetime as dt
from typing import Any, Sequence

import pandas as pd

from omop_etl._duckdb_compat import fetchone

__all__ = ["DELTA_KINDS", "SNAPSHOT_DOMAINS", "snapshot_delta"]

DELTA_KINDS = ("GAINED", "DROPPED", "NEWLY_OBSERVED", "NEWLY_MISSING", "UNIT_CHANGED", "CHANGED", "UNCHANGED")
#: domain: (table, prefix of its concept and id columns, date column, column with the time of day, has numbers)
SNAPSHOT_DOMAINS = {
    "condition": ("condition_occurrence", "condition", "condition_start_date", "condition_start_datetime", False),
    "drug": ("drug_exposure", "drug", "drug_exposure_start_date", "drug_exposure_start_datetime", False),
    "procedure": ("procedure_occurrence", "procedure", "procedure_date", "procedure_datetime", False),
    "measurement": ("measurement", "measurement", "measurement_date", "measurement_datetime", True),
    "observation": ("observation", "observation", "observation_date", "observation_datetime", True),
}


def _day(value: Any, name: str) -> dt.date:
    stamp = pd.Timestamp(value)
    if pd.isna(stamp):
        raise ValueError(f"{name} is missing.")
    if stamp.tzinfo is not None or stamp != stamp.normalize():
        raise ValueError(f"{name} must be a date without a time of day or time zone: snapshots compare dates.")
    return stamp.date()


def _one_site(con: Any) -> None:
    """A pooled database is refused: person numbers repeat across sites, so a number alone would mix people up."""
    tables = ", ".join(f"'{d[0]}'" for d in SNAPSHOT_DOMAINS.values())
    for table, column in con.execute("SELECT table_name, column_name FROM information_schema.columns WHERE column_name IN ('site', 'site_id', 'site_source', "
                                     f"'site_anon') AND table_name IN ({tables})").fetchall():
        if fetchone(con.execute(f"SELECT count(DISTINCT {column}) FROM {table}"))[0] > 1:
            raise ValueError(f"{table} holds several sites, and person numbers repeat across sites: open one site's database.")


def _events_sql(con: Any, domains: Sequence[str], people: str | None = None) -> str:
    """One SELECT per domain, all with the same columns. A column that decides units or order is NULL where the table lacks it. For the patient
    ``$person``, or with ``people``, a relation with a ``person_id``, for all of them and with their ``person_id``."""
    who, first = ("person_id = $person", "") if people is None else (f"person_id IN (SELECT person_id FROM {people})", "CAST(person_id AS BIGINT) AS person_id, ")
    parts = []
    for domain in domains:
        table, prefix, date, time, numeric = SNAPSHOT_DOMAINS[domain]
        have = {r[0].lower() for r in con.execute(f"DESCRIBE {table}").fetchall()}

        def col(name: str, kind: str) -> str:
            return f"CAST({name} AS {kind})" if name in have else f"CAST(NULL AS {kind})"

        value = "CAST(value_as_number AS DOUBLE)" if numeric else "CAST(NULL AS DOUBLE)"
        unit = col("unit_concept_id", "BIGINT") if numeric else "CAST(NULL AS BIGINT)"
        parts.append(f"SELECT {first}'{domain}' AS domain, CAST({prefix}_concept_id AS BIGINT) AS concept_id, CAST({date} AS DATE) AS day, "
                     f"{col(time, 'TIMESTAMP')} AS stamp, {col(f'{table}_id', 'BIGINT')} AS record_id, {value} AS value, {unit} AS unit "
                     f"FROM {table} WHERE {who} AND {prefix}_concept_id <> 0")
    return "\nUNION ALL\n".join(parts)


def snapshot_delta(con: Any, person_id: int, t0: Any, t1: Any, *, lookback_days: int | None = None, domains: Sequence[str] = tuple(SNAPSHOT_DOMAINS),
                   rollup_to: Sequence[int] = ()) -> pd.DataFrame:
    """Compare the record of ``person_id`` at ``t0`` with the one at ``t1`` (``t0 <= t1``), one row per domain and concept.

    ``con`` is a DuckDB connection to an OMOP database; nothing is written. Columns: ``domain, concept_id, delta_kind, value0, value1, unit0, unit1,
    delta_value, delta_days``. The number of a concept is its latest one in the snapshot; on the same day the later time counts, then the larger
    record id. Unmapped records (concept 0) are left out.

    ``rollup_to`` lists ancestor concepts: a record below one of them in ``concept_ancestor`` is counted as that ancestor (below two, as both), and
    without its number, because numbers of different concepts cannot be compared. Other records keep their own concept.
    """
    d0, d1 = _day(t0, "t0"), _day(t1, "t1")
    if d0 > d1:
        raise ValueError("t0 must not be after t1.")
    if lookback_days is not None and (isinstance(lookback_days, bool) or int(lookback_days) != lookback_days or lookback_days < 1):
        raise ValueError("lookback_days must be a whole number of at least 1, or None for the whole history.")
    names = [domains] if isinstance(domains, str) else list(dict.fromkeys(domains))
    unknown = [d for d in names if d not in SNAPSHOT_DOMAINS]
    if unknown or not names:
        raise ValueError(f"domains must be some of {', '.join(SNAPSHOT_DOMAINS)}; got {unknown or 'none'}.")

    ancestors = ", ".join(str(int(c)) for c in rollup_to)
    if ancestors:
        rolled = f"""
        up AS (SELECT DISTINCT descendant_concept_id AS below, ancestor_concept_id AS top FROM concept_ancestor WHERE ancestor_concept_id IN ({ancestors})
               UNION SELECT unnest([{ancestors}]), unnest([{ancestors}])),
        events AS (SELECT r.domain, coalesce(up.top, r.concept_id) AS concept_id, r.day, r.stamp, r.record_id,
                          CASE WHEN up.top IS NULL THEN r.value END AS value, CASE WHEN up.top IS NULL THEN r.unit END AS unit
                   FROM raw r LEFT JOIN up ON up.below = r.concept_id)"""
    else:
        rolled = "events AS (SELECT * FROM raw)"

    def snapshot(name: str, day: str) -> str:
        since = "" if lookback_days is None else f"AND day > ${day} - {int(lookback_days)}"
        return f"""{name} AS (
            SELECT domain, concept_id, first(value ORDER BY number DESC, day DESC, stamp DESC NULLS LAST, record_id DESC NULLS LAST, value DESC) AS value,
                   first(unit ORDER BY number DESC, day DESC, stamp DESC NULLS LAST, record_id DESC NULLS LAST, value DESC) AS unit
            FROM (SELECT domain, concept_id, day, stamp, record_id, number, CASE WHEN number THEN value END AS value, CASE WHEN number THEN unit END AS unit
                  FROM (SELECT *, coalesce(isfinite(value), FALSE) AS number FROM events))
            WHERE day <= ${day} {since} GROUP BY domain, concept_id)"""

    return con.execute(f"""
        WITH raw AS ({_events_sql(con, names)}),
        {rolled},
        {snapshot("s0", "d0")},
        {snapshot("s1", "d1")}
        SELECT domain, concept_id,
               CASE WHEN s0.domain IS NULL THEN 'GAINED'
                    WHEN s1.domain IS NULL THEN 'DROPPED'
                    WHEN s0.value IS NULL AND s1.value IS NOT NULL THEN 'NEWLY_OBSERVED'
                    WHEN s0.value IS NOT NULL AND s1.value IS NULL THEN 'NEWLY_MISSING'
                    WHEN s0.unit IS DISTINCT FROM s1.unit THEN 'UNIT_CHANGED'
                    WHEN s0.value <> s1.value THEN 'CHANGED'
                    ELSE 'UNCHANGED' END AS delta_kind,
               s0.value AS value0, s1.value AS value1, s0.unit AS unit0, s1.unit AS unit1,
               CASE WHEN s0.unit IS NOT DISTINCT FROM s1.unit THEN s1.value - s0.value END AS delta_value,
               date_diff('day', $d0, $d1) AS delta_days
        FROM s0 FULL OUTER JOIN s1 USING (domain, concept_id)
        ORDER BY domain, concept_id""", {"person": int(person_id), "d0": d0, "d1": d1}).df()
