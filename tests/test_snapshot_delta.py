"""omop_etl.snapshot_delta on made-up OMOP rows."""

from __future__ import annotations

import datetime as dt
import random
import sys
from pathlib import Path

import duckdb
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "python"))

import omop_etl  # noqa: E402
from omop_etl.snapshot_delta import DELTA_KINDS, snapshot_delta  # noqa: E402

DIABETES, HEART_FAILURE, HBA1C, ALBUMIN = 201820, 316139, 3004410, 3024561
PERCENT, MMOL_MOL = 8554, 9579


@pytest.fixture()
def con():
    c = duckdb.connect()
    c.execute("""
        CREATE TABLE condition_occurrence (condition_occurrence_id BIGINT, person_id BIGINT, condition_concept_id BIGINT, condition_start_date DATE);
        CREATE TABLE drug_exposure (drug_exposure_id BIGINT, person_id BIGINT, drug_concept_id BIGINT, drug_exposure_start_date DATE);
        CREATE TABLE procedure_occurrence (procedure_occurrence_id BIGINT, person_id BIGINT, procedure_concept_id BIGINT, procedure_date DATE);
        CREATE TABLE measurement (measurement_id BIGINT, person_id BIGINT, measurement_concept_id BIGINT, measurement_date DATE,
                                  measurement_datetime TIMESTAMP, value_as_number DECIMAL(18, 3), unit_concept_id BIGINT);
        CREATE TABLE observation (observation_id BIGINT, person_id BIGINT, observation_concept_id BIGINT, observation_date DATE,
                                  value_as_number DOUBLE, unit_concept_id BIGINT);
        CREATE TABLE concept_ancestor (ancestor_concept_id BIGINT, descendant_concept_id BIGINT, min_levels_of_separation INT,
                                       max_levels_of_separation INT);""")
    yield c
    c.close()


def lab(con, record_id, concept, day, value, unit=PERCENT, time=None, person=1):
    con.execute("INSERT INTO measurement VALUES (?, ?, ?, ?, ?, ?, ?)", [record_id, person, concept, day, time and f"{day} {time}", value, unit])


def condition(con, concept, day, person=1):
    con.execute("INSERT INTO condition_occurrence VALUES (1, ?, ?, ?)", [person, concept, day])


def kinds(frame):
    return dict(zip(frame["concept_id"], frame["delta_kind"]))


def test_the_sketched_example(con):
    condition(con, DIABETES, "2021-01-10")
    condition(con, HEART_FAILURE, "2021-06-18")
    condition(con, 999, "2021-01-10", person=2)                      # another patient
    condition(con, 0, "2021-01-10")                                  # not mapped
    lab(con, 1, HBA1C, "2021-01-12", 7.4)
    lab(con, 2, HBA1C, "2021-06-20", 8.9)
    lab(con, 3, ALBUMIN, "2021-06-20", 2.8, unit=8713)
    out = snapshot_delta(con, 1, "2021-02-01", dt.date(2021, 7, 1))
    assert kinds(out) == {DIABETES: "UNCHANGED", HEART_FAILURE: "GAINED", HBA1C: "CHANGED", ALBUMIN: "GAINED"}
    a1c = out.set_index("concept_id").loc[HBA1C]
    assert (a1c["value0"], a1c["value1"], a1c["delta_days"]) == (7.4, 8.9, 150)
    assert a1c["delta_value"] == pytest.approx(1.5)
    con.register("still_free", out)                                  # the connection is left without a pending result
    assert snapshot_delta(con, 3, "2021-02-01", "2021-07-01").empty


def test_the_query_day_counts_and_the_day_after_does_not(con):
    condition(con, DIABETES, "2021-02-01")
    condition(con, HEART_FAILURE, "2021-02-02")
    assert kinds(snapshot_delta(con, 1, "2021-02-01", "2021-02-01")) == {DIABETES: "UNCHANGED"}
    assert kinds(snapshot_delta(con, 1, "2021-02-01", "2021-02-02")) == {DIABETES: "UNCHANGED", HEART_FAILURE: "GAINED"}


def test_dropped_and_newly_missing_need_a_lookback(con):
    condition(con, DIABETES, "2021-01-01")
    lab(con, 1, HBA1C, "2021-01-01", 7.0)
    lab(con, 2, HBA1C, "2021-03-01", None)
    assert kinds(snapshot_delta(con, 1, "2021-01-30", "2021-03-01")) == {DIABETES: "UNCHANGED", HBA1C: "UNCHANGED"}
    assert kinds(snapshot_delta(con, 1, "2021-01-30", "2021-03-01", lookback_days=30)) == {DIABETES: "DROPPED", HBA1C: "NEWLY_MISSING"}
    # the window is the 30 days that end with the query day: Jan 1 is in the one of Jan 30, not in the one of Jan 31
    assert kinds(snapshot_delta(con, 1, "2021-01-30", "2021-01-31", lookback_days=30)) == {DIABETES: "DROPPED", HBA1C: "DROPPED"}


def test_newly_observed_and_values_that_are_not_numbers(con):
    con.execute("INSERT INTO observation VALUES (1, 1, 50, '2021-01-01', 'nan', NULL), (2, 1, 50, '2021-02-01', 3, NULL)")
    out = snapshot_delta(con, 1, "2021-01-15", "2021-02-15").iloc[0]
    assert out["delta_kind"] == "NEWLY_OBSERVED" and out["value1"] == 3


def test_no_difference_across_units(con):
    lab(con, 1, HBA1C, "2021-01-01", 7.0)
    lab(con, 2, HBA1C, "2021-02-01", 53, unit=MMOL_MOL)
    lab(con, 3, ALBUMIN, "2021-01-01", 3.0, unit=None)
    lab(con, 4, ALBUMIN, "2021-02-01", 3.0, unit=8713)
    out = snapshot_delta(con, 1, "2021-01-15", "2021-02-15")
    assert set(out["delta_kind"]) == {"UNIT_CHANGED"} and out["delta_value"].isna().all()


def test_latest_value_of_a_day_with_its_own_unit(con):
    lab(con, 9, HBA1C, "2021-01-01", 60, unit=MMOL_MOL, time="08:00")
    lab(con, 1, HBA1C, "2021-01-01", 7.5, time="20:00")
    lab(con, 10, HBA1C, "2021-01-01", 99, unit=None)                 # no time of day
    lab(con, 3, ALBUMIN, "2021-01-01", 3.0)
    lab(con, 4, ALBUMIN, "2021-01-01", 4.0)
    out = snapshot_delta(con, 1, "2021-01-01", "2021-01-01").set_index("concept_id")
    assert (out.loc[HBA1C, "value1"], out.loc[HBA1C, "unit1"]) == (7.5, PERCENT)
    assert out.loc[ALBUMIN, "value1"] == 4.0


def test_rollup_counts_descendants_as_the_ancestor_without_numbers(con):
    con.execute("INSERT INTO concept_ancestor VALUES (100, 11, 1, 1), (100, 12, 1, 2), (200, 12, 1, 1)")
    condition(con, 11, "2021-01-01")
    condition(con, 12, "2021-02-01")
    condition(con, 13, "2021-02-01")
    lab(con, 1, 100, "2021-01-01", 5.0)
    assert kinds(snapshot_delta(con, 1, "2021-01-15", "2021-02-15", domains="condition")) == {11: "UNCHANGED", 12: "GAINED", 13: "GAINED"}
    out = snapshot_delta(con, 1, "2021-01-15", "2021-02-15", domains="condition", rollup_to=[100, 200])
    assert kinds(out) == {100: "UNCHANGED", 200: "GAINED", 13: "GAINED"}
    itself = snapshot_delta(con, 1, "2021-01-15", "2021-02-15", domains=["measurement"], rollup_to=[100])
    assert len(itself) == 1 and itself["value1"].isna().all()        # an ancestor rolls up to itself, also without its own concept_ancestor row


@pytest.mark.parametrize("bad", [dict(t0="2021-03-01"), dict(t0="2021-01-01 10:00"), dict(t0=None), dict(t0="2021-01-01T00:00Z"),
                                 dict(lookback_days=0), dict(lookback_days=1.5), dict(domains=["visit"]), dict(domains=[])])
def test_refused_input(con, bad):
    with pytest.raises(ValueError):
        snapshot_delta(con, **{"person_id": 1, "t0": "2021-01-01", "t1": "2021-02-01", **bad})


def test_random_records_against_plain_python(con):
    """The SQL against a direct reading of the rules, with and without a lookback; and records after t1 change nothing."""
    rng, start = random.Random(7), dt.date(2021, 1, 1)
    rows = [(i, 1, rng.randint(1, 12), start + dt.timedelta(rng.randrange(60)), None, rng.choice([None, 1, 2, 3]), rng.choice([None, 5, 6]))
            for i in range(60)]
    con.executemany("INSERT INTO measurement VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
    seen = set()

    def view(t, lookback):
        latest = {}
        for i, _, concept, day, _, value, unit in sorted(rows, key=lambda r: (r[3], r[0])):
            if day <= t and (lookback is None or (t - day).days < lookback):
                latest.setdefault(concept, (None, None))
                if value is not None:
                    latest[concept] = (value, unit)
        return latest

    for lookback in (None, 7, 20):
        for _ in range(25):
            a, b = sorted(start + dt.timedelta(rng.randrange(60)) for _ in range(2))
            s0, s1, want = view(a, lookback), view(b, lookback), {}
            for c in s0.keys() | s1.keys():
                if c not in s0 or c not in s1:
                    want[c] = "GAINED" if c in s1 else "DROPPED"
                    continue
                (v0, u0), (v1, u1) = s0[c], s1[c]
                want[c] = ("NEWLY_OBSERVED" if v0 is None and v1 is not None else "NEWLY_MISSING" if v0 is not None and v1 is None
                           else "UNIT_CHANGED" if u0 != u1 else "CHANGED" if v0 != v1 else "UNCHANGED")
            before = snapshot_delta(con, 1, a, b, lookback_days=lookback)
            assert kinds(before) == want
            seen |= set(want.values())
            if lookback is None:
                assert not {"DROPPED", "NEWLY_MISSING"} & set(want.values())
            con.execute("BEGIN")
            con.execute("INSERT INTO measurement SELECT 1000 + i, 1, 1 + i % 14, CAST(? AS DATE) + CAST(1 + i AS INTEGER), NULL, 9, 6 FROM range(20) t(i)", [b])
            assert snapshot_delta(con, 1, a, b, lookback_days=lookback).equals(before)
            con.execute("ROLLBACK")
    assert seen == set(DELTA_KINDS)


def test_outside_the_stable_api():
    assert "snapshot_delta" not in omop_etl.__all__
