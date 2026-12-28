"""LightGBM, CatBoost and GRU-D: extracted, fitted, saved, registered and served. All stays are made up."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parent.parent / "python"), str(Path(__file__).resolve().parent.parent / "scripts")]

import duckdb  # noqa: E402

from omop_etl import daily_values as DV  # noqa: E402


@pytest.fixture
def con():
    """Person 1: in hospital from 5 to 7 March 2020."""
    c = duckdb.connect()
    c.execute("CREATE TABLE measurement(measurement_id BIGINT, person_id BIGINT, measurement_concept_id BIGINT, measurement_date DATE, measurement_datetime TIMESTAMP, value_as_number DOUBLE)")
    c.executemany("INSERT INTO measurement VALUES (?,?,?,?,?,?)", [
        (1, 1, 10, "2020-03-05", "2020-03-05 08:00", 5.0), (2, 1, 10, "2020-03-05", "2020-03-05 20:00", 7.0), (3, 1, 10, "2020-03-05", "2020-03-05 12:00", 9.0),
        (4, 1, 11, "2020-03-07", None, 1.0), (5, 1, 11, "2020-03-07", None, 2.0), (6, 1, 10, "2020-03-04", None, 99.0), (7, 1, 10, "2020-03-08", None, 99.0),
        (8, 1, 0, "2020-03-06", None, 99.0), (9, 1, 12, "2020-03-06", None, None), (10, 2, 10, "2020-03-06", None, 99.0)])
    yield c
    c.close()


STAY = pd.DataFrame({"person_id": [1], "index_date": ["2020-03-05"], "discharge_date": ["2020-03-07"]})


def test_the_last_value_of_a_day_counts_and_nothing_outside_the_stay(con):
    rows = lambda **k: DV.stay_daily_values(con, STAY, **k)[["row", "day", "concept_id", "value"]].values.tolist()  # noqa: E731
    assert rows() == [[0, 0, 10, 7.0], [0, 2, 11, 2.0]]
    assert rows(max_days=2) == [[0, 0, 10, 7.0]] and rows(concept_ids=[11]) == [[0, 2, 11, 2.0]] and rows(concept_ids=[]) == []


def test_extraction_shares_concepts_and_ignores_held_out_stays_in_the_choice(tmp_path):
    for s, value in (("SiteA", 1.0), ("SiteB", 2.0)):
        with duckdb.connect(str(tmp_path / f"omop_{s}.duckdb")) as c:
            c.execute("CREATE TABLE measurement(measurement_id BIGINT, person_id BIGINT, measurement_concept_id BIGINT, measurement_date DATE, value_as_number DOUBLE)")
            c.executemany("INSERT INTO measurement VALUES (?,?,?,?,?)", [(1, 1, 10, "2020-03-05", value), (2, 2, 77, "2022-03-05", 5.0), (3, 3, 77, "2022-03-05", 5.0)])
        pd.DataFrame({"person_id": [1, 2, 3], "visit_occurrence_id": [1, 2, 3], "site_source": s, "admit_date": pd.to_datetime(["2020-03-05", "2022-03-05", "2022-03-05"]),
                      "discharge_date": pd.to_datetime(["2020-03-06", "2022-03-06", "2022-03-06"])}).to_parquet(tmp_path / f"features_{s}.parquet")
    import extract_daily_values

    assert extract_daily_values.main(["--db-dir", str(tmp_path), "--private-dir", str(tmp_path), "--sites", "SiteA", "SiteB", "--cutoff", "2021-08-01",
                                      "--max-days", "3", "--out-dir", str(tmp_path / "out")]) == 0
    t = DV.load_daily_values(tmp_path / "out")
    assert t["concepts"] == [10] and t["values"].shape == (6, 3, 1)  # 77 was measured in held-out stays only
    df = pd.DataFrame({"site_source": ["SiteB", "SiteA"], "visit_occurrence_id": [1, 1]})
    v, missing = DV.align_daily_values(df, t)
    assert missing == 0 and v[:, 0, 0].tolist() == [2.0, 1.0] and np.isnan(v[:, 1:]).all()
    with pytest.raises(DV.DailyValueError, match="not in the table"):
        DV.align_daily_values(df.assign(visit_occurrence_id=9), t)
    scale = DV.value_scale(np.array([[[1.0, np.nan]], [[3.0, np.nan]]]))
    assert scale == {"mean": [2.0, 0.0], "sd": [1.0, 1.0]}
    z, m = DV.scale_values(np.array([[[1000.0, np.nan]]]), scale)
    assert z.tolist() == [[[10.0, 0.0]]] and m.tolist() == [[[1.0, 0.0]]]


@pytest.fixture(scope="module")
def run(tmp_path_factory):
    """The three models of one small run, judged and saved by the script."""
    for m in ("torch", "onnx", "onnxscript", "onnxruntime", "xgboost", "sklearn", "pyarrow", "scipy", "lightgbm", "catboost"):
        pytest.importorskip(m)
    import run_challenger
    from all_models_run import saved_run

    base, out = saved_run(), tmp_path_factory.mktemp("older")
    df, rng = base.frame, np.random.default_rng(4)
    values = np.round(rng.normal([5.0, 140.0, 0.9], [1.0, 9.0, 0.2], size=(len(df), 4, 3)), 3)
    values[rng.random(values.shape) < 0.5] = np.nan
    DV.save_daily_values(out / "values", {"keys": df[["site_source", "visit_occurrence_id"]], "values": values, "concepts": [3004410, 3019550, 3016723]})
    assert run_challenger.main(["--private-dir", str(base.root), "--run-json", str(base.root / "Study_run.json"), "--cutoff", "2020-01-01", "--champion-bundle",
                                str(base.root / "champion"), "--benchmark", str(base.root / "manifest.json"), "--n-boot", "10", "--curve-boot", "2", "--no-attribution",
                                "--no-pairwise", "--device", "cpu", "--epochs", "2", "--seeds", "1", "2", "--hidden", "16", "--d-model", "8", "--num-threads", "1",
                                "--archs", "lightgbm", "catboost", "grud", "--daily-values", str(out / "values"), "--blend", "--mean-of", "lightgbm", "grud",
                                "--save-models", str(out / "models"), "--save-prefix", "T2-older", "--out-dir", str(out / "judged")]) == 0
    return base, out, values


def test_the_run_saves_registers_and_serves_them(run, tmp_path):
    from omop_etl import model_server as S
    from omop_etl import registry as R
    from omop_etl.model_bundle import load_model_bundle

    base, out, values = run
    R.register_run(tmp_path, out / "models", by="t", expect=8)
    t = R.list_models(tmp_path).set_index("model")
    assert {k: t.loc[f"T2-older-{k}", "family"] for k in ("lightgbm", "catboost", "grud", "mean_of")} == {"lightgbm": "tree", "catboost": "tree", "grud": "sequence", "mean_of": "blend"}
    assert t.loc["T2-older-grud", "inputs"] == "study features, daily values" and (t["available_at"] == "discharge").all() and R.verify(tmp_path)["ok"].all()
    held = pd.read_parquet(out / "judged" / "grud_heldout_scores.parquet")
    at = {k: i for i, k in enumerate(base.frame["visit_occurrence_id"])}
    service = S.ModelService(tmp_path)
    for row in range(3):
        i = at[held["visit_occurrence_id"].iloc[row]]
        stay = {"features": {k: None if pd.isna(v) else float(v) for k, v in base.X.iloc[i].items()},
                "daily_values": [{str(c): (None if np.isnan(x) else x) for c, x in zip((3004410, 3019550, 3016723), d)} for d in values[i]]}
        doc = service.score_patient({"stay": stay, "allow_research": True})
        assert doc["counts"]["ok"] == 8, doc["models"]
        for m in doc["models"]:
            name = m["model_id"].removeprefix("T2-older-")
            assert abs(m["risk"] - pd.read_parquet(out / "judged" / f"{name}_heldout_scores.parquet")["p_challenger"].iloc[row]) < 1e-6, name
    gone = service.score_patient({"stay": {"features": stay["features"]}, "allow_research": True})
    assert {m["model_id"] for m in gone["models"] if m["status"] == "missing_inputs"} == {"T2-older-grud", "T2-older-mean_of", "T2-older-blend_grud", "T2-older-blend_all"}
    assert all(m["reason"] == "daily_values not supplied" for m in gone["models"] if m["status"] == "missing_inputs")
    ask = lambda v: next(m for m in service.score_patient({"stay": {**stay, "daily_values": v}, "allow_research": True, "models": ["T2-older-grud"]})["models"])  # noqa: E731
    assert ask([])["status"] == "ok" and ask([{"1": 5.0}])["reason"].startswith("no_known_daily_value")
    assert ask([*stay["daily_values"], {"3004410": 50.0}])["risk"] == ask(stay["daily_values"])["risk"]  # days after the model's last are not read
    for bad in ([{"glucose": 1}], [{"1": "x"}], {"1": 2}, [[1]]):
        with pytest.raises(S.ModelServerError):
            ask(bad)
    b = load_model_bundle(tmp_path / "models" / "T2-older-grud")
    assert b.concepts == [3004410, 3019550, 3016723] and b.value_shape == (4, 3)
    with pytest.raises(ValueError, match="needs the input"):
        b.predict_proba(np.zeros((1, len(b.feature_names))))


def test_the_files_hold_no_stay(run):
    base, out, values = run
    scale = json.loads(next((out / "models" / "T2-older-grud").glob("blend.json")).read_text())["components"][0]["value_scale"]
    train = (pd.to_datetime(base.frame["admit_date"]) < "2020-01-01").to_numpy()
    assert np.allclose(scale["mean"], np.nanmean(values[train].reshape(-1, 3), axis=0)) and not np.allclose(scale["mean"], np.nanmean(values.reshape(-1, 3), axis=0), rtol=1e-9)
    import onnx

    model = onnx.load(str(next((out / "models" / "T2-older-grud").glob("*.onnx"))))
    assert max(int(np.prod(t.dims)) for t in model.graph.initializer) < 1000  # weights and scales; one number per stay would be more


def test_the_client_reads_daily_values(con):
    from omop_etl.model_server import _day_values

    got = DV.stay_daily_values(con, STAY)
    days = [{int(c): v for c, v in zip(d["concept_id"], d["value"])} for d in (got[got["day"] == i] for i in range(3))]
    assert np.array_equal(_day_values(days, (2, 2), [11, 10]), [[np.nan, 7.0], [np.nan, np.nan]], equal_nan=True)
