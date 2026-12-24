"""Decision utility, seed spread and group calibration (omop_etl.decision_utility) against direct computation, and compare_decision_utility.py end to end."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parent.parent
for d in ("python", "scripts", "tests"):
    sys.path.insert(0, str(ROOT / d))
pytest.importorskip("sklearn")

from sklearn.metrics import roc_auc_score  # noqa: E402

from omop_etl import decision_utility as du  # noqa: E402


def _expit(z):
    return 1 / (1 + np.exp(-z))


@pytest.fixture(scope="module")
def data():
    rng = np.random.default_rng(0)
    n = 6000
    site = np.repeat(["Site A", "Site B", "Site C"], [3000, 2000, 1000])
    z = rng.normal(size=n)
    y = (rng.random(n) < _expit(-2.2 + z)).astype(int)
    return {"y": y, "site": site, "good": _expit(-2.2 + z + rng.normal(0, 0.3, n)), "poor": _expit(-2.2 + 0.7 * z + rng.normal(0, 1.2, n)), "z": z}


def test_capacity_curve_and_contrasts_equal_direct_computation(data):
    y, p, q = data["y"], data["good"], data["poor"]
    r = du.decision_utility_report(y, {"good": p, "poor": q}, [("good", "poor")], n_boot=200)
    c = r["contrasts"][0]
    cap = {(x["model"], x["share"]): x for x in r["capacity"]}
    for s in (0.05, 0.10, 0.20):
        k = round(s * len(y))
        f, g = np.argsort(-p)[:k], np.argsort(-q)[:k]
        assert cap[("good", s)]["ppv"] == pytest.approx(y[f].mean(), abs=1e-4)
        assert cap[("good", s)]["sensitivity"] == pytest.approx(y[f].sum() / y.sum(), abs=1e-4)
        assert cap[("good", s)]["caught_per_1000"] == pytest.approx(1000 * y[f].sum() / len(y), abs=0.01)
        row = next(x for x in c["capacity"] if x["share"] == s)
        assert row["both_flagged"] == pytest.approx(len(set(f) & set(g)) / k, abs=1e-3)
        assert row["rate_only_new"] == pytest.approx(y[list(set(f) - set(g))].mean(), abs=1e-3)
        assert row["ppv"] == pytest.approx(y[f].mean() - y[g].mean(), abs=2e-4) and row["ppv_ci"][0] < row["ppv"] < row["ppv_ci"][1]
    for x in r["curve"]:
        t = x["threshold"]
        nb = ((p >= t) & (y == 1)).mean() - ((p >= t) & (y == 0)).mean() * t / (1 - t)
        assert x["good"] == pytest.approx(1000 * nb, abs=0.011)
        assert x["all"] == pytest.approx(1000 * (y.mean() - (1 - y.mean()) * t / (1 - t)), abs=0.011)
    assert c["changes_decisions"] is True
    assert du.decision_utility_report(y, {"a": p, "b": p}, [("a", "b")], n_boot=20)["contrasts"][0]["changes_decisions"] is False


def test_bootstrap_draw_equals_a_resampled_table():
    """The weighted arithmetic behind the intervals: equal scores in two copies of a stay count as two stays."""
    rng = np.random.default_rng(1)
    y, p, q = (rng.random(400) < 0.3).astype(int), rng.random(400), rng.random(400)
    r = du.decision_utility_report(y, {"p": p, "q": q}, [("p", "q")], n_boot=1, seed=5, min_events=5)
    replay = np.random.default_rng(5)
    for _ in range(2):
        replay.random(400)                                     # the tie-breaking draws of the two models
    i = replay.integers(0, 400, 400)
    want = y[i][np.argsort(-p[i], kind="stable")[:40]].mean() - y[i][np.argsort(-q[i], kind="stable")[:40]].mean()
    got = next(x for x in r["contrasts"][0]["capacity"] if x["share"] == 0.10)["ppv_ci"][0]
    assert got == pytest.approx(want, abs=1e-4)


def test_sites_flag_their_own_share_and_count_the_same(data):
    y, site, p = data["y"], data["site"], data["good"]
    r = du.decision_utility_report(y, {"good": p, "poor": data["poor"]}, [("good", "poor")], sites=site, n_boot=20)
    want = np.mean([y[site == s][np.argsort(-p[site == s])[: round(0.1 * (site == s).sum())]].mean() for s in np.unique(site)])
    assert next(x for x in r["capacity"] if x["model"] == "good" and x["share"] == 0.10)["ppv"] == pytest.approx(want, abs=1e-4)
    assert r["sites_judged"] == "3 of 3" and "Site " not in json.dumps(r)
    # a shift of one site's risks costs net benefit but not a site's own ranking
    shifted = np.where(site == "Site A", _expit(np.log(p / (1 - p)) + 1.5), p)
    s = du.decision_utility_report(y, {"good": p, "shifted": shifted}, [("shifted", "good")], sites=site, n_boot=20)["contrasts"][0]
    assert all(x["ppv"] == 0 and x["both_flagged"] == 1 and x["rate_only_new"] is None for x in s["capacity"])
    assert s["net_benefit"][0]["net_benefit_per_1000"] < 0


def test_seed_spread(data):
    y, z = data["y"], data["z"]
    rng = np.random.default_rng(2)
    noisy = [_expit(-2.2 + z + rng.normal(0, 1.0, len(y))) for _ in range(5)]
    r = du.seed_spread_report(y, data["poor"], {"same": [data["good"]] * 5, "noisy": noisy}, [("same", "champion"), ("noisy", "champion"), ("noisy", "same")], n_boot=200)
    rows = {(x["new"], x["reference"]): x for x in r["contrasts"]}
    same, nz = rows[("same", "champion")], rows[("noisy", "champion")]
    base = roc_auc_score(y, data["poor"])
    assert same["seed_se"] == same["single_sd"] == 0 and same["gain"] == pytest.approx(roc_auc_score(y, data["good"]) - base, abs=1e-4)
    single = np.array([roc_auc_score(y, p) for p in noisy]) - base
    assert nz["single_mean"] == pytest.approx(single.mean(), abs=1e-4) and nz["single_sd"] == pytest.approx(single.std(ddof=1), abs=1e-5)
    assert nz["gain"] == pytest.approx(roc_auc_score(y, np.mean(noisy, axis=0)) - base, abs=1e-4) and nz["gain"] > nz["single_range"][1]
    loo = np.array([roc_auc_score(y, np.mean([p for j, p in enumerate(noisy) if j != i], axis=0)) for i in range(5)])
    assert nz["seed_se"] == pytest.approx(np.sqrt(0.8 * ((loo - loo.mean()) ** 2).sum()), abs=1e-5) and nz["seed_se"] > 0
    assert nz["both_ci"][1] - nz["both_ci"][0] >= 1.96 * 2 * nz["stay_se"] - 2e-4
    with pytest.raises(ValueError, match="same number of seeds"):
        du.seed_spread_report(y, data["poor"], {"a": noisy, "b": noisy[:4]}, [("a", "b")])


def test_group_calibration_separates_the_group_from_the_site(data):
    y, site, z = data["y"], data["site"], data["z"]
    rng = np.random.default_rng(3)
    p = _expit(-2.2 + z)
    half = np.where(rng.random(len(y)) < 0.5, "a", "b")
    low = np.where(half == "b", _expit(-2.2 + z - 0.8), p)                         # risks of group b are too low everywhere
    level = np.where(site == "Site A", np.minimum(1, 2 * p), p)                     # one site's risks are twice too high, in both groups
    g = {"half": half, "one_site": np.where(site == "Site C", "only here", "elsewhere"), "rare": np.where(np.arange(len(y)) < 40, "few", "many")}
    r = du.group_calibration_report(y, site, {"low": low, "level": level}, g, n_boot=100)
    rows = {(x["group"], x["model"]): x for x in r["groups"]}
    k = half == "b"
    assert rows[("b", "low")]["oe"] == pytest.approx(y[k].mean() / low[k].mean(), abs=1e-3)
    assert rows[("b", "low")]["oe_level_corrected"] > 1.25 and {"model": "low", "by": "half", "group": "b"} in r["outside_band"]
    fixed = level * np.array([y[site == s].mean() / level[site == s].mean() for s in site])
    assert rows[("b", "level")]["oe"] < 0.8 and rows[("b", "level")]["oe_level_corrected"] == pytest.approx(y[k].mean() / fixed[k].mean(), abs=1e-3)
    assert abs(rows[("b", "level")]["oe_level_corrected"] - 1) < 0.12              # the site's level is gone, chance is left
    assert r["hidden"]["one_site"] == {"too_few": 0, "mostly_one_site": 1} and r["hidden"]["rare"]["too_few"] == 1
    assert "only here" not in json.dumps(r) and "Site " not in json.dumps(r)


def test_one_hot_labels():
    d = pd.DataFrame({"payer_medicare": [1.0, 0, 0, np.nan], "payer_private": [0.0, 1, 0, np.nan], "payer_missing": [0.0, 0, 0, np.nan], "payer_secondary_any": [1.0, 1, 0, 0]})
    assert list(du.one_hot_labels(d, "payer", exclude=["payer_secondary_any"])) == ["medicare", "private", "other", "missing"]
    assert du.one_hot_labels(d, "admit_src") is None
    with pytest.raises(ValueError, match="more than one"):
        du.one_hot_labels(d, "payer")


def test_bad_inputs_are_refused(data):
    y, p = data["y"], data["good"]
    with pytest.raises(ValueError, match="without probabilities"):
        du.decision_utility_report(y, {"a": p}, [("a", "b")])
    with pytest.raises(ValueError, match="one probability per stay"):
        du.decision_utility_report(y, {"a": p, "b": np.where(y == 1, np.nan, p)}, [("a", "b")])
    with pytest.raises(ValueError, match="between 0 and 1"):
        du.decision_utility_report(y, {"a": p}, [], shares=[1.0])


def test_script_end_to_end(tmp_path, capsys):
    pytest.importorskip("xgboost")
    pytest.importorskip("torch")
    pytest.importorskip("pyarrow")
    import compare_decision_utility as cdu
    import export_challenger
    import export_full_blend
    import run_challenger
    from test_blend_bundle_0470 import _vocab
    from test_challenger import _tokens_for
    from test_study_report import make_cohort

    from omop_etl import challenger as ch
    from omop_etl import study_report as sr
    from omop_etl.champion import export_study_bundle

    cutoff, config = "2020-01-01", "300 trees, lr 0.05, depth 6"
    d = make_cohort(n=3500).rename(columns={"age": "age_at_index"})                   # the study frame's names
    d["female"] = (d.pop("sex") == "F").astype(int)
    for s, g in d.groupby("site_source"):
        g.to_parquet(tmp_path / f"features_{s.replace(' ', '')}.parquet")
    (tmp_path / "Study_run.json").write_text(json.dumps({"decisions": {}}))
    frame = ch.load_study_frame(tmp_path, tmp_path / "Study_run.json")
    X, y = sr.prepare_model_matrix(frame)
    (tmp_path / "manifest.json").write_text(json.dumps({"feature_spec_sha256": ch._feature_sha(X), "n": len(y), "selected": {"XGBoost": {"best_by_f1": config}}}))
    export_study_bundle(frame, tmp_path / "champion", config=config, holdout_cutoff=cutoff, check_rows=300)
    keys = frame[["site_source", "visit_occurrence_id"]].reset_index(drop=True)
    pay = np.random.default_rng(4).integers(0, 3, len(keys))
    (tmp_path / "enc").mkdir()
    keys.assign(payer_medicare=(pay == 0) * 1.0, payer_private=(pay == 1) * 1.0, payer_missing=(pay == 2) * 1.0, payer_secondary_any=1.0,
                drg_severity=1.0 * pay).to_parquet(tmp_path / "enc" / "encounter_fields.parquet")
    toks = tmp_path / "tokens"
    toks.mkdir()
    np.savez_compressed(toks / "intra_stay_tokens.npz", site_source=frame["site_source"].to_numpy().astype("U"),
                        visit_occurrence_id=frame["visit_occurrence_id"].to_numpy("int64"), tokens=_tokens_for(frame, y))
    _vocab(toks / "intra_stay_vocabulary.json")
    extra = ["--extra-features", str(tmp_path / "enc"), "--exclude-features", "^(mdc|drg)_"]
    base = ["--private-dir", str(tmp_path), "--run-json", str(tmp_path / "Study_run.json"), "--champion-bundle", str(tmp_path / "champion"), "--benchmark",
            str(tmp_path / "manifest.json"), *extra]
    fit = [*base, "--cutoff", cutoff, "--n-boot", "20"]
    net = ["--epochs", "2", "--batch-size", "256", "--device", "cpu", "--tokens", str(toks)]
    small = ["--hidden", "16", "--d-token", "8", "--d-model", "8", "--k", "2"]
    assert run_challenger.main([*fit, *net, *small, "--archs", "xgboost", "tabm", "seq", "--mean-of", "xgboost", "tabm", "seq", "--seeds", "1", "2", "3", "--loso",
                                "--loso-seeds", "1", "--no-attribution", "--no-pairwise", "--curve-boot", "5", "--out-dir", str(tmp_path / "scores")]) == 0
    assert export_challenger.main([*fit, "--tree-seeds", "1", "2", "3", "--skip-full", "--out-dir", str(tmp_path / "xgb")]) == 0
    prm = json.dumps({"hidden": [16], "d_token": 8, "d_model": 8, "k": 2})
    assert export_full_blend.main([*fit, *net, "--tabm-params", prm, "--seq-params", prm, "--seeds", "1", "2", "3", "--tree-seeds", "1", "2", "3", "--skip-full",
                                   "--out-dir", str(tmp_path / "blend")]) == 0
    args = [*base, "--scores-dir", str(tmp_path / "scores"), "--challenger-bundle", str(tmp_path / "xgb" / f"pre_{cutoff}"), "--n-boot", "20", "--out-dir", str(tmp_path / "out")]
    capsys.readouterr()
    assert cdu.main([*args, "--blend-dir", str(tmp_path / "blend"), "--tokens", str(toks)]) == 0
    text = capsys.readouterr().out
    rep = json.loads((tmp_path / "out" / "decision_utility.json").read_text())
    assert rep["refit"] == {"auroc_difference": rep["refit"]["auroc_difference"], "same_champion": True, "reproduces": True}
    assert rep["seeds"]["n_seeds"] == 3 and len(rep["seeds"]["contrasts"]) == 5
    assert rep["left_out_sites"]["sites_judged"] == "5 of 5"
    assert {g["by"] for g in rep["groups_left_out_sites"]["groups"]} >= {"sex", "age_band", "payer"}
    assert {g["model"] for g in rep["groups_same_sites"]["groups"]} == {"champion", "xgboost", "mean_of"}
    c = rep["cost"]["models"]
    assert c["mean_of"]["daily_tokens"] and c["mean_of"]["fits"] == 9 and c["mean_of"]["size_mb"] > c["xgboost"]["size_mb"] and c["champion"]["fits"] == 1
    assert c["xgboost"]["features"] == c["champion"]["features"] + 4
    for name in ("Site ", "Hospital"):
        assert name not in json.dumps(rep) and name not in text
    # without the refit there is no seed table; scores of other stays are refused
    assert cdu.main(args) == 0 and "seeds" not in json.loads((tmp_path / "out" / "decision_utility.json").read_text())
    f = tmp_path / "scores" / "mean_of_heldout_scores.parquet"
    s = pd.read_parquet(f)
    s.assign(y=1 - s["y"]).to_parquet(f)
    with pytest.raises(SystemExit, match="not the same stays"):
        cdu.main(args)


def test_default_subgroups_find_sex_and_age_in_the_study_frame():
    """The study frame has ``female`` and ``age_at_index``: before this the gate's default subgroups were race only."""
    from run_challenger import _subgroups

    d = pd.DataFrame({"female": [0, 1, 0, 1], "sex_unknown": [0, 0, 1, 0], "age_at_index": [30, 50, 70, 90], "race_concept_id": [8527, 8516, 8527, 8515]})
    g = _subgroups(d, np.array([3, 2, 1, 0]), [])
    assert set(g) == {"sex", "race_concept_id", "age_band"}
    assert list(g["sex"]) == ["female", "unknown", "female", "male"] and list(g["age_band"]) == ["80+", "65-79", "45-64", "<45"]
    assert set(_subgroups(d.drop(columns="sex_unknown"), np.arange(4), [])["sex"]) == {"male", "female"}
    assert set(_subgroups(pd.DataFrame({"sex": ["F", "M"], "age": [40, 70]}), np.arange(2), [])) == {"sex", "age_band"}
    assert set(_subgroups(d, np.arange(4), ["female"])) == {"female"}


def test_default_age_bands_start_at_the_age_they_name():
    from run_challenger import _subgroups

    g = _subgroups(pd.DataFrame({"age_at_index": [44, 45, 64, 65, 79, 80]}), np.arange(6), [])
    assert list(g["age_band"]) == ["<45", "45-64", "45-64", "65-79", "65-79", "80+"]
