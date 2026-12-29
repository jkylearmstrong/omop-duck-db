"""omop_etl.patient_distance on made-up patients."""

from __future__ import annotations

import datetime as dt
import random
import sys
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "python"))

import omop_etl  # noqa: E402
from omop_etl import patient_distance as pdist  # noqa: E402
from omop_etl.snapshot_delta import snapshot_delta  # noqa: E402

START = dt.date(2021, 1, 1)


def site(seed, people=12, records=40):
    rng, con = random.Random(seed), duckdb.connect()
    con.execute("""
        CREATE TABLE person (person_id BIGINT, gender_concept_id INTEGER, year_of_birth INTEGER);
        CREATE TABLE condition_occurrence (condition_occurrence_id BIGINT, person_id BIGINT, condition_concept_id BIGINT, condition_start_date DATE);
        CREATE TABLE drug_exposure (drug_exposure_id BIGINT, person_id BIGINT, drug_concept_id BIGINT, drug_exposure_start_date DATE);
        CREATE TABLE procedure_occurrence (procedure_occurrence_id BIGINT, person_id BIGINT, procedure_concept_id BIGINT, procedure_date DATE);
        CREATE TABLE measurement (measurement_id BIGINT, person_id BIGINT, measurement_concept_id BIGINT, measurement_date DATE,
                                  measurement_datetime TIMESTAMP, value_as_number DOUBLE, unit_concept_id BIGINT);
        CREATE TABLE observation (observation_id BIGINT, person_id BIGINT, observation_concept_id BIGINT, observation_date DATE);""".replace(
        "observation_date DATE)", "observation_date DATE, value_as_number DOUBLE)"))
    for p in range(1, people + 1):
        con.execute("INSERT INTO person VALUES (?, ?, ?)", [p, rng.choice([8507, 8532]), rng.randrange(1930, 2000)])
        for i in range(records):
            day, concept = START + dt.timedelta(rng.randrange(200)), rng.randrange(0, 9)
            if rng.random() < .5:
                con.execute("INSERT INTO condition_occurrence VALUES (?, ?, ?, ?)", [p * 1000 + i, p, concept, day])
            else:
                con.execute("INSERT INTO measurement VALUES (?, ?, ?, ?, NULL, ?, ?)",
                            [p * 1000 + i, p, concept, day, rng.choice([None, 1.0, 2.5, 400.0, float("nan")]), rng.choice([None, 0, 5])])
    return con


@pytest.fixture(scope="module")
def con():
    c = site(1)
    yield c
    c.close()


def who(*pairs):
    return pd.DataFrame(pairs, columns=["person_id", "t"])


def random_vectors(con, n=14, seed=2):
    rng = random.Random(seed)
    snaps = pdist.patient_snapshots(con, who(*[(rng.randrange(1, 13), START + dt.timedelta(rng.randrange(0, 200))) for _ in range(n)]))
    return pdist.patient_vectors(snaps, pdist.number_scales(snaps))


@pytest.mark.parametrize("lookback", [None, 40])
def test_one_patient_at_two_times_gives_the_snapshot_delta(con, lookback):
    kinds = set()
    for p in range(1, 13):
        a, b = START + dt.timedelta(60 + p), START + dt.timedelta(100 + 5 * p)
        want = snapshot_delta(con, p, a, b, lookback_days=lookback).drop(columns="delta_days")
        got = pdist.patient_delta(pdist.patient_snapshots(con, who((p, a), (p, b)), lookback_days=lookback), 0, 1)
        pd.testing.assert_frame_equal(got.astype(object).where(got.notna(), None), want.astype(object).where(want.notna(), None), check_dtype=False)
        kinds |= set(want["delta_kind"])
    assert kinds >= {"GAINED", "NEWLY_OBSERVED", "UNIT_CHANGED", "CHANGED", "UNCHANGED"}


def test_it_is_a_distance(con):
    weights = dict(zip(pdist.KINDS, (1, .5, 2, 3, .7, 4)))
    v = random_vectors(con)
    d = pdist.record_distances(v, v, weights)
    assert np.allclose(d, d.T) and (np.diag(d) == 0).all() and (d >= 0).all()
    assert (d[:, None, :] <= d[:, :, None] + d[None, :, :] + 1e-9).all()
    coords = [frozenset(map(tuple, g.drop(columns="row").itertuples(index=False))) for _, g in v.groupby("row")]
    for i in range(len(d)):
        for j in range(len(d)):
            assert (d[i, j] == 0) == (coords[i] == coords[j])
            assert d[i, j] == pytest.approx(pdist.vector_steps(v, i, j, weights)["contribution"].sum())


def test_steps_add_up_over_time(con):
    snaps = pdist.patient_snapshots(con, who(*[(3, START + dt.timedelta(x)) for x in (50, 100, 180)]))
    v = pdist.patient_vectors(snaps, pdist.number_scales(snaps))
    step = lambda i, j: pdist.vector_steps(v, i, j).set_index(["kind", "domain", "concept_id", "unit"])["step"]  # noqa: E731
    total = step(0, 1).add(step(1, 2), fill_value=0.0)
    direct = step(0, 2).reindex(total.index, fill_value=0.0)
    assert len(total) and np.allclose(total, direct)


def test_two_patients_who_differ_only_in_sex_are_its_weight_apart():
    c = site(5, people=2, records=0)
    c.execute("DELETE FROM person; INSERT INTO person VALUES (1, 8507, 1950), (2, 8532, 1950)")
    c.execute("INSERT INTO condition_occurrence VALUES (1, 1, 4, '2021-01-01'), (2, 2, 4, '2021-01-01')")
    v = pdist.patient_vectors(pdist.patient_snapshots(c, who((1, "2021-02-01"), (2, "2021-02-01"))), pdist.number_scales(pdist.patient_snapshots(c, who((1, "2021-02-01")))))
    d = pdist.record_distances(v, v, {**dict.fromkeys(pdist.KINDS, 1.0), "sex": 7.0})
    assert d[0, 1] == pytest.approx(7.0) and set(pdist.vector_steps(v, 0, 1)["kind"]) == {"sex"}


def test_later_records_and_other_patients_change_no_vector(con):
    ask = who((1, START + dt.timedelta(90)))
    before = pdist.patient_snapshots(con, ask)
    con.execute("BEGIN")
    con.execute("INSERT INTO condition_occurrence VALUES (1, 1, 77, ?), (2, 2, 78, ?)", [START + dt.timedelta(91), START])
    after = pdist.patient_snapshots(con, ask)
    con.execute("ROLLBACK")
    pd.testing.assert_frame_equal(before, after)
    assert not set(before) & {"person_id"}


def test_patients_of_two_sites(con):
    other = site(9)
    ask = who((1, "2021-05-01"), (2, "2021-05-01"))
    snaps = pdist.stack_snapshots([pdist.patient_snapshots(con, ask), pdist.patient_snapshots(other, ask)])
    v = pdist.patient_vectors(snaps, pdist.number_scales(snaps))
    d = pdist.record_distances(v, v)
    assert d.shape == (4, 4) and d[0, 2] > 0                         # person 1 of one site is not person 1 of the other
    con2 = site(1)
    con2.execute("ALTER TABLE measurement ADD COLUMN site VARCHAR; UPDATE measurement SET site = person_id")
    with pytest.raises(ValueError, match="several sites"):
        pdist.patient_snapshots(con2, ask)


def test_a_patient_without_records_is_still_a_point():
    c = site(5, people=2, records=0)
    snaps = pdist.patient_snapshots(c, who((1, "2021-01-01"), (2, "2021-01-01"), (1, "2021-01-01")))
    v = pdist.patient_vectors(snaps, pdist.number_scales(snaps))
    d = pdist.record_distances(v, v)
    assert d.shape == (3, 3) and d[0, 2] == 0 and d[0, 1] > 0


def test_risk_distance_and_missing_risks():
    a = np.array([[.1, .2], [.4, np.nan]])
    d = pdist.risk_distances(a, a, [1, 2])
    assert d[0, 0] == 0 and np.isnan(d[0, 1]) and np.isnan(d[1, 1])
    assert pdist.risk_distances([[.1, .2]], [[.3, .1]], [1, 2])[0, 0] == pytest.approx(.4)
    for bad in (([[.1]], [[.1, .2]], None), ([[1.1]], [[.1]], None), ([[.1]], [[.1]], [0])):
        with pytest.raises(ValueError):
            pdist.risk_distances(*bad)


def test_refused_input(con):
    for bad in (who((99, "2021-01-01")), who((1, None))):
        with pytest.raises(ValueError):
            pdist.patient_snapshots(con, bad)
    v = random_vectors(con, 2)
    for w in ({"sex": 1}, {**dict.fromkeys(pdist.KINDS, 1.0), "sex": 0}):
        with pytest.raises(ValueError):
            pdist.record_distances(v, v, w)


def test_outside_the_stable_api():
    assert not set(pdist.__all__) & set(omop_etl.__all__)


def test_the_check_on_study_stays(tmp_path, capsys):
    """scripts/validation/patient_distance/live_check.py from raw made-up files through the package's own ETL and study run."""
    for lib in ("sklearn", "openpyxl", "statsmodels", "pyarrow", "xgboost", "scipy"):
        pytest.importorskip(lib)
    root = Path(__file__).resolve().parent.parent
    sys.path[:0] = [str(root / "scripts" / "validation" / "patient_distance"), str(root / "tests")]
    import _headline_study as made_up_study
    import live_check

    made_up_study.build_sites(tmp_path)
    out = made_up_study.run(tmp_path)
    private = next(tmp_path.rglob("features_northtest.parquet")).parent
    live_check.main(["--private-dir", str(private), "--run-json", str(out / "Study_run.json"), "--db-dir", str(tmp_path / "db"), "--share", str(tmp_path / "share"),
                     "--cutoff", "2020-06-01", "--judge", "60", "--pool", "300", "--boot", "50", "--threads", "2"])
    text = (tmp_path / "share" / "patient_distance.md").read_text(encoding="utf-8")
    assert "Laws: hold for 60 stays" in text and "the same as snapshot_delta for 20 stays" in text and "| Brier |" in text and "nan" not in text
    assert text.count("| overlap |") == 2 and "Gain over their average" in text and "## 9." in text
    assert not any(s in text + capsys.readouterr().out for s in made_up_study.SITES)


def test_close_pairs_of_low_risk_stays_are_not_taken_for_agreement():
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "validation" / "patient_distance"))
    import live_check

    def rows(outcome_a, outcome_b, d):
        got = [r.split("|") for r in live_check.agreement(d, outcome_a, outcome_b, 200, np.random.default_rng(0))[2:]]
        return [(float(c[4]), [float(x) for x in c[6].replace("(", " ").replace(")", " ").replace("to", " ").split()]) for c in got]

    rng = np.random.default_rng(3)
    # the distance is the length of the two records, and only the length carries risk: close pairs differ less, and are not alike beyond that
    la, lb = rng.random(600), rng.random(2000)
    a, b = (rng.random(600) < 0.4 * la).astype(int), (rng.random(2000) < 0.4 * lb).astype(int)
    short = rows(a, b, la[:, None] + lb[None, :])
    assert short[1][0] < 0.5 * short[4][0] and short[1][1][1] <= 0 <= short[1][1][2]
    # here close pairs share their cause
    a, b = (rng.random(600) < np.where(la > 0.5, 0.6, 0.05)).astype(int), (rng.random(2000) < np.where(lb > 0.5, 0.6, 0.05)).astype(int)
    alike = rows(a, b, np.abs(la[:, None] - lb[None, :]))
    assert alike[1][1][1] > 0 and alike[2][1][1] > 0


def concepts(vecs, row):
    v = vecs[(vecs["row"] == row) & (vecs["kind"] == "recorded")]
    return set(zip(v["domain"], v["concept_id"]))


def test_overlap_is_the_share_of_concepts_only_one_has(con):
    snaps = pdist.patient_snapshots(con, who(*[(p, START + dt.timedelta(d)) for p in range(1, 11) for d in (0, 9, 60)]))
    vecs = pdist.patient_vectors(snaps, pdist.number_scales(snaps))
    d, n = pdist.overlap_distances(vecs, vecs), vecs.attrs["patients"]
    own = [concepts(vecs, i) for i in range(n)]
    assert any(not o for o in own) and any(own)
    want = [[len(a ^ b) / len(a | b) if a | b else 0.0 for b in own] for a in own]
    assert np.allclose(d, want)
    assert (d[:, None, :] <= d[:, :, None] + d[None, :, :] + 1e-12).all()
    only = pdist.overlap_distances(vecs, vecs, ["condition"])
    own = [{c for c in o if c[0] == "condition"} for o in own]
    assert np.allclose(only, [[len(a ^ b) / len(a | b) if a | b else 0.0 for b in own] for a in own])
    for bad in ("condition", [], ["sex"]):
        with pytest.raises(ValueError):
            pdist.overlap_distances(vecs, vecs, bad)


def test_neighbour_gap_of_a_right_model_is_chance_and_of_a_wrong_one_is_not():
    rng = np.random.default_rng(5)
    x = rng.uniform(-2, 2, 800)
    p = 1 / (1 + np.exp(-(x - 1.5)))
    y = (rng.random(800) < p).astype(int)
    d = np.abs(x[:, None] - x[None, :])
    right = pdist.neighbour_calibration(d, y, p)
    assert 0.02 < right["chance"] < right["chance_high"] and right["gap"] < right["chance_high"]
    # right on average, wrong for patients who are alike
    wrong = pdist.neighbour_calibration(d, y, np.full(800, y.mean()))
    assert wrong["gap"] > 2 * wrong["chance_high"]


def test_neighbours_leave_out_the_patient():
    d = np.array([[0.0, 1, 5], [1, 0, 5], [5, 4, 0]])
    got = pdist.neighbour_calibration(d, [1, 0, 0], [0.5, 0.5, 0.5], k=1)
    assert got["gap"] == 0.5  # each nearest other is wrong by a half
    d2 = pdist.neighbour_calibration(d, [1, 0, 0], [1.0, 0.0, 0.0], k=1)
    assert d2["gap"] == 0 == d2["chance"]
    for bad in (dict(k=0), dict(k=3), dict(draws=0)):
        with pytest.raises(ValueError):
            pdist.neighbour_calibration(d, [1, 0, 0], [0.5, 0.5, 0.5], **{"k": 1, **bad})
    with pytest.raises(ValueError):
        pdist.neighbour_calibration(d, [1, 0, 0], [0.5, np.nan, 0.5], k=1)


def test_blend_split_of_the_proof_holds():
    rng = np.random.default_rng(1)
    p, r, y = rng.random(500), rng.random(500), rng.integers(0, 2, 500)
    brier = lambda q: np.mean((q - y) ** 2)  # noqa: E731
    for w in (0, 0.3, 1):
        assert np.isclose(brier((1 - w) * p + w * r) + w * (1 - w) * np.mean((p - r) ** 2), (1 - w) * brier(p) + w * brier(r))
