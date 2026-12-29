"""The test of tuning from patients' outcomes (scripts/validation/patient_tuning), on made-up stays."""
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

pytest.importorskip("scipy")
pytest.importorskip("sklearn")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "validation" / "patient_tuning"))
import tune_test as tt  # noqa: E402
import tuning_core as core  # noqa: E402


def made_up(patients=5000, person_sd=0.0, drift=0.0, seed=0):
    """Repeat stays from 2017 on. ``person_sd``: a trait of the patient that no input shows. ``drift``: one input starts to matter in February 2020."""
    rng = np.random.default_rng(seed)
    person = np.repeat(np.arange(patients), rng.integers(1, 9, patients))
    n = len(person)
    admit = pd.Timestamp("2017-01-01") + pd.to_timedelta(rng.integers(0, 1670, n), unit="D")
    X = pd.DataFrame(rng.normal(size=(n, 5)), columns=[f"x{i}" for i in range(5)])
    X.loc[rng.random(n) < 0.1, "x4"] = np.nan
    trait = rng.normal(0, person_sd, patients)[person] if person_sd else 0
    z = -1.4 + 0.7 * X["x0"] + 0.4 * X["x1"] + trait + drift * X["x2"] * (admit >= pd.Timestamp("2020-02-01"))
    stays = pd.DataFrame({"person": person, "admit": admit, "known": admit + pd.Timedelta(days=4 + core.FOLLOW_UP), "y": (rng.random(n) < core.expit(z)).astype(int)})
    return stays, X


def gain(text, model, part, version):
    section = text.split(f"## {model}")[1].split(f"**{part}**")[1]
    return float(next(x for x in section.splitlines() if x.startswith(f"| {version}")).split("|")[3].split()[0])


ALL, SEEN = "All judged stays", "Stays with a known earlier outcome"


def test_each_correction_finds_only_what_it_should(tmp_path):
    kinds = ["logistic"]
    kw = dict(n_boot=50, quick=True, threads=2)
    a = tt.run(*made_up(drift=1.0), tmp_path / "drift", kinds, **kw)
    assert gain(a, "Logistic", ALL, "A:") > 0.02 and abs(gain(a, "Logistic", SEEN, "B:")) < 0.01
    b = tt.run(*made_up(person_sd=1.2), tmp_path / "trait", kinds, **kw)
    assert gain(b, "Logistic", SEEN, "B:") > 0.03 and abs(gain(b, "Logistic", ALL, "A:")) < 0.01
    c = tt.run(*made_up(), tmp_path / "nothing", kinds, **kw)
    assert gain(c, "Logistic", ALL, "A:") < 0.003 and gain(c, "Logistic", SEEN, "B:") < 0.003


def test_shallow_and_deep_models_in_one_space(tmp_path):
    pytest.importorskip("xgboost")
    pytest.importorskip("torch")
    stays, X = made_up(2500, person_sd=1.0)
    rng = np.random.default_rng(1)
    for kind in tt.MODELS:
        S = core.fit_model(kind, X.to_numpy(), stays["y"].to_numpy(), quick=True, threads=2)(X.to_numpy())
        assert abs(sum(float((m.multiply(m) if hasattr(m, "multiply") else m * m).sum()) for m in S.phi) / len(S.phi) / len(X) - 1) < 0.05
        i = rng.integers(0, len(X), 50)
        assert np.allclose(S.near(i, i), 1, atol=1e-5)
        d = core.tune_step(S, stays["y"].to_numpy(), S.zero(), 100.0)
        assert core.loss(stays["y"].to_numpy(), S.risk(d)) < core.loss(stays["y"].to_numpy(), S.risk())
        assert np.allclose(S.risk(core.tune_step(S, stays["y"].to_numpy(), S.zero(), 1e12)), S.risk(), atol=1e-6)
    text = tt.run(stays, X, tmp_path / "o", list(tt.MODELS), n_boot=20, quick=True, threads=2)
    head = text.split("- Everything else")[0]
    assert head.count("- **A:") == 2 and head.count("- **B:") == 2 and "Rank correlation between XGBoost and TabM" in text
    assert "nan" not in text.lower()
    with pytest.raises(SystemExit, match="STOPPED"):
        (tmp_path / "o" / "judge_tabm_4.parquet").unlink()
        tt.run(stays, X, tmp_path / "o", list(tt.MODELS), n_boot=20, quick=True, threads=2, limit_h=-1)
    assert tt.run(stays, X, tmp_path / "o", list(tt.MODELS), n_boot=20, quick=True, threads=2) == text
    with pytest.raises(SystemExit, match="other code"):
        tt.run(stays.assign(y=1 - stays["y"]), X, tmp_path / "o", ["logistic"], n_boot=20, quick=True)


def test_fitted_xgboost_and_tabm_keep_their_own_risks():
    xgb = pytest.importorskip("xgboost")
    pytest.importorskip("torch")
    from omop_etl.deep_models import make_mlp_fit_predict
    from omop_etl.gbm_models import make_gbm_fit_predict

    stays, X = made_up(800)
    A, y = X.to_numpy(), stays["y"].to_numpy()
    assert xgb and np.allclose(core.fit_model("xgboost", A, y, quick=True)(A).risk(), make_gbm_fit_predict("xgboost", n_estimators=60, num_threads=8)(A, y, A), atol=1e-5)
    p = make_mlp_fit_predict(arch="tabm", hidden=(32, 16), dropout=0.2, epochs=8, batch_size=256, lr=2e-3, weight_decay=1e-4, patience=5, k=4, random_state=42,
                             device="cpu", num_threads=8)(A, y, A)
    assert np.allclose(core.fit_model("tabm", A, y, quick=True)(A).risk(), p, atol=1e-5)


def test_only_known_earlier_outcomes_count():
    day = lambda s: np.array(s, "datetime64[D]")  # noqa: E731
    person = np.array([1, 1, 1, 2, 1])
    admit = day(["2020-01-01", "2020-02-05", "2020-02-06", "2020-01-01", "2021-01-01"])
    known = admit + np.array([5, 5, 5, 5, 5]) + core.FOLLOW_UP          # the first stay's outcome is known on 2020-02-06
    which, before = core.earlier_pairs(person, admit, known, np.array([1, 2, 3, 4]))
    assert list(zip(which, before)) == [(1, 0), (3, 0), (3, 1), (3, 2)]
    s = core.patient_shift(np.array([0, 1, 1]), np.zeros(3), np.array([1, 1, 1]), 3, 0.3)
    assert 0 < s[0] < s[1] and s[2] == 0
    assert np.allclose(core.patient_shift(np.array([0]), np.zeros(1), np.array([1]), 1, 0.3, np.array([0.0])), 0)
    assert core.fit_recalibration(np.zeros(0), np.zeros(0)) == (0.0, 1.0)


def test_no_later_outcome_is_used():
    """Changing the outcomes that become known after a judged month leaves that month's risks as they were."""
    stays, X = made_up(1500, person_sd=1.0, seed=3)
    group = np.random.default_rng(0).permutation(1500)[stays["person"]] % 5
    args = (X.to_numpy(), group, 0, "logistic", "2020-08-01", "2021-02-01", (100.0,), (0.3,), (0.3,))
    a = tt.one_group(stays, *args, refit=True, seed=1)
    late = stays["known"] > pd.Timestamp("2020-11-01")
    b = tt.one_group(stays.assign(y=np.where(late, 1 - stays["y"], stays["y"])), *args, refit=True, seed=1)
    cols = ["none", "recal", "a_100.0", "b_0.3", "bnear_0.3", "ab", "refit"]
    first = a["month"] < 3
    assert np.allclose(a.loc[first, cols], b.loc[first, cols]) and not np.allclose(a.loc[~first, cols], b.loc[~first, cols])


def test_auroc_matches_sklearn_with_ties_and_weights():
    from sklearn.metrics import roc_auc_score

    rng = np.random.default_rng(0)
    y, p, w = rng.integers(0, 2, 400), rng.integers(0, 20, 400) / 20, rng.integers(0, 4, 400).astype(float)
    assert abs(tt.auroc(y, *tt._sorted(p), w) - roc_auc_score(y, p, sample_weight=w)) < 1e-12


def test_reads_the_features_the_package_builds(tmp_path, capsys, monkeypatch):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    headline = pytest.importorskip("_headline_study")
    headline.build_sites(tmp_path)
    out = headline.run(tmp_path, sensitivity=True)
    private = next(p.parent for p in tmp_path.rglob("features_all_*.parquet"))
    run_json = next(out.rglob("Study_run.json"))
    monkeypatch.setattr(tt, "CUTOFF", "2020-06-01")
    stays, X = tt.load(private, run_json)
    study = pd.concat([pd.read_parquet(p) for p in private.glob("features_*.parquet") if "features_all_" not in p.name])
    every = pd.concat([pd.read_parquet(p) for p in private.glob("features_all_*.parquet")])
    held = set(map(tuple, study.loc[pd.to_datetime(study["admit_date"]) >= "2020-06-01", ["site_source", "person_id"]].to_numpy()))
    keep = [(s, p) not in held and pd.Timestamp(d) < pd.Timestamp("2020-06-01") for s, p, d in zip(every["site_source"], every["person_id"], every["admit_date"])]
    assert len(stays) == len(X) == sum(keep) > 100 and stays["admit"].max() < pd.Timestamp("2020-06-01")
    who = [(s, p) for (s, p), k in zip(zip(every["site_source"], every["person_id"]), keep) if k]
    assert stays["person"].nunique() == len(set(who)) > len({p for _, p in who})  # ids repeat between sites and stay different patients
    assert set(X.columns) <= set(json.loads(run_json.read_text())["model_features"])
    assert "inputs" in capsys.readouterr().out
