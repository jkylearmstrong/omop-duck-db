"""omop_etl.conformal_coverage and scripts/check_conformal_coverage.py: where the calibration stays come from, and sites the model never saw."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "python"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
pytest.importorskip("sklearn")

from omop_etl import conformal_coverage as cc  # noqa: E402
from omop_etl.challenger import site_left_out_report  # noqa: E402
from omop_etl.conformal import MondrianConformalClassifier  # noqa: E402
from omop_etl.local_update import intercept_update_fit  # noqa: E402


def _expit(z):
    return 1 / (1 + np.exp(-z))


def _logit(p):
    return np.log(p / (1 - p))


def test_fitted_stays_give_sets_that_cover_too_little():
    rng = np.random.default_rng(0)
    n = 30000
    period = np.repeat(["fitted", "early", "gap", "later"], [n, n, 500, n])
    y = (rng.random(len(period)) < 0.15).astype(int)
    sep = np.where(period == "fitted", 1.4, 0.8)                     # the model separates the stays it was fitted on better than new ones
    p = _expit(rng.normal(-2, 1, len(y)) + sep * y)
    rep = cc.calibration_source_report(y, p, period == "fitted", period == "early", period == "later", n_splits=20)
    r = {(x["calibrated_on"], x["judged_on"]): x for x in rep["sources"]}
    assert r[("random_half", "other half")]["coverage"] == pytest.approx(0.90, abs=0.01)
    assert r[("early", "later")]["coverage_y1"] == pytest.approx(0.90, abs=0.015)
    assert r[("fitted_stays", "later")]["coverage_y1"] < 0.80
    assert rep["auroc"]["fitted"] > rep["auroc"]["later"] + 0.05
    for x in rep["sources"]:
        assert x["both"] + x["only_no"] + x["only_yes"] + x["empty"] == pytest.approx(1, abs=3e-4)
    # one row the long way, with thresholds per group
    g = np.where(rng.random(len(y)) < 0.3, "a", "b")
    rg = cc.calibration_source_report(y, p, period == "fitted", period == "early", period == "later", groups=g, n_splits=2)
    e, la = period == "early", period == "later"
    sets = MondrianConformalClassifier(alpha=0.1).fit(p[e], y[e], g[e]).predict_sets(p[la], g[la])
    want = sets.evaluate_coverage(y[la]).iloc[0]
    assert rg["grouped"] and rg["sources"][-1]["coverage"] == pytest.approx(want["coverage"], abs=1e-4)
    with pytest.raises(ValueError, match="only one of"):
        cc.calibration_source_report(y, p, period == "fitted", period != "later", period == "later")
    with pytest.raises(ValueError, match="needs readmitted"):
        cc.calibration_source_report(np.where(period == "early", 0, y), p, period == "fitted", period == "early", period == "later")


@pytest.fixture(scope="module")
def data():
    """Four sites whose risks are off by a known shift, and one too small to judge; the first half of each site's stays is early."""
    rng = np.random.default_rng(4)
    n = [8000, 8000, 8000, 8000, 40]
    site = np.repeat(["Site A", "Site B", "Site C", "Site D", "Site E"], n)
    shift = np.repeat([-0.5, 0.0, 0.3, 1.0, 0.0], n)
    z = rng.normal(-1.6, 0.8, len(site))                              # what the model says
    y = (rng.random(len(site)) < _expit(z)).astype(int)
    return y, site, _expit(z - shift), np.concatenate([np.arange(k) < k // 2 for k in n])


def test_site_methods_match_the_classifier(data):
    y, site, p, early = data
    rep = cc.left_out_site_coverage(y, site, {"m": p}, early, ~early, sizes=(50, 2000, 9000), n_draws=40)
    assert rep["sites_judged"] == "4 of 5" and rep["sizes"] == [50, 2000] and rep["sizes_skipped"] == [9000]
    rows = {(r["method"], r["n"]): r for r in rep["models"][0]["rows"]}
    keep = ["Site A", "Site B", "Site C", "Site D"]
    judged = np.isin(site, keep)
    shift = {s: intercept_update_fit(y[early & (site == s)], p[early & (site == s)]) for s in keep}

    def direct(cal_rows, q):
        """mean over sites of the classifier's own coverage; cal_rows(s): calibration rows; q(s): the risks used at site s"""
        out = []
        for s in keep:
            c, la = cal_rows(s), ~early & (site == s)
            v = q(s)
            out.append(MondrianConformalClassifier(alpha=0.1).fit(v[c], y[c]).predict_sets(v[la]).evaluate_coverage(y[la]).iloc[0])
        return pd.DataFrame(out)

    for method, n, d in (("other_sites", 0, direct(lambda s: early & judged & (site != s), lambda s: p)),
                         ("local", "all", direct(lambda s: early & (site == s), lambda s: p))):
        r = rows[(method, n)]
        for c in ("coverage", "coverage_y1", "coverage_y0"):
            assert r[c] == pytest.approx(d[c].mean(), abs=1e-4)
        assert r["worst_y1"] == pytest.approx(d["coverage_y1"].min(), abs=1e-4)
        assert r["both"] + r["empty"] == pytest.approx(d["abstention_rate"].mean(), abs=2e-4)
    moved = _expit(_logit(p) + np.array([shift.get(s, 0.0) for s in site]))
    d = direct(lambda s: early & judged & (site != s), lambda s: moved)
    assert rows[("shifted_other_sites", "all")]["coverage"] == pytest.approx(d["coverage"].mean(), abs=5e-3)   # the shift is barely shrunk with 4,000 stays
    # a site far from the others is covered badly by their thresholds, better by the most cautious one, and well with its own stays
    assert rows[("other_sites", 0)]["ok_share"] < 1 and rows[("other_sites", 0)]["worst_y1"] < 0.8 < rows[("local", 2000)]["worst_y1"]
    assert rows[("highest_site", 0)]["worst_y1"] > rows[("other_sites", 0)]["worst_y1"]
    assert rows[("shifted_other_sites", 2000)]["ok_share"] > rows[("other_sites", 0)]["ok_share"]
    assert rows[("local", 50)]["ok_share"] < rows[("local", 2000)]["ok_share"]
    assert "Site" not in json.dumps(rep)
    assert rep == cc.left_out_site_coverage(y, site, {"m": p}, early, ~early, sizes=(50, 2000, 9000), n_draws=40)


def test_too_few_stays_of_an_outcome_keep_it_in_every_set():
    z, y = np.arange(20.0), np.r_[np.zeros(12), np.ones(8)].astype(int)
    t0, t1 = cc._z_thresholds(z, y, 0.1)
    assert t0 == 11 and t1 == -np.inf                                 # 8 readmitted stays cannot give a 90% threshold; the 12th of 12 others can
    assert cc._z_thresholds(z, np.zeros(20, int), 0.1)[1] == -np.inf


def test_bad_input(data):
    y, site, p, early = data
    with pytest.raises(ValueError, match="both early"):
        cc.left_out_site_coverage(y, site, {"m": p}, early, np.ones(len(y), bool))
    with pytest.raises(ValueError, match="m: one probability"):
        cc.left_out_site_coverage(y, site, {"m": p + 1}, early, ~early)
    with pytest.raises(ValueError, match="three sites"):
        k = np.isin(site, ["Site A", "Site B"])
        cc.left_out_site_coverage(y[k], site[k], {"m": p[k]}, early[k], ~early[k])


def test_script_on_a_bundle_and_left_out_scores(tmp_path, capsys):
    pytest.importorskip("pyarrow")
    pytest.importorskip("xgboost")
    import check_conformal_coverage as script
    from test_study_report import make_cohort

    from omop_etl.champion import export_study_bundle

    d = make_cohort(n=3500).reset_index(drop=True)
    cut = "2020-01-01"
    export_study_bundle(d, tmp_path / "pre", config="300 trees, lr 0.05, depth 6", holdout_cutoff=cut, check_rows=300)
    for k, (_, g) in enumerate(d.groupby("site_source")):
        g.to_parquet(tmp_path / f"features_s{k}.parquet")
    (tmp_path / "Study_run.json").write_text(json.dumps({"decisions": {}}))
    held = d[pd.to_datetime(d["admit_date"]) >= cut]
    rng = np.random.default_rng(0)
    y = held["readmitted_30d"].to_numpy().astype(int)
    probs = {"xgboost": _expit(rng.normal(-1, 1, len(y)) + y)}
    (tmp_path / "loso").mkdir()
    held[["site_anon", "visit_occurrence_id"]].assign(y=y, p_xgboost=probs["xgboost"]).to_parquet(tmp_path / "loso" / "loso_scores.parquet")
    rep = site_left_out_report(y, held["site_anon"], probs, comparator="xgboost", min_events=5, n_boot=0)
    (tmp_path / "loso" / "loso.json").write_text(json.dumps({"cutoff": cut, **rep}))
    args = ["--private-dir", str(tmp_path), "--run-json", str(tmp_path / "Study_run.json"), "--cutoff", cut, "--bundle", f"champion={tmp_path / 'pre'}",
            "--loso-dir", str(tmp_path / "loso"), "--models", "xgboost", "--sizes", "20", "--n-draws", "5", "--n-splits", "5", "--group-col", "sex",
            "--out-dir", str(tmp_path / "out")]
    assert script.main(args) == 0
    text = capsys.readouterr().out
    got = json.loads((tmp_path / "out" / "conformal_coverage.json").read_text())
    r = {(x["calibrated_on"], x["judged_on"]): x for x in got["bundles"][0]["per_outcome"]["sources"]}
    assert r[("fitted_stays", "later")]["coverage"] < r[("random_half", "other half")]["coverage"]
    assert got["left_out_sites"]["models"][0]["model"] == "xgboost" and got["left_out_sites"]["sizes"] == [20]
    assert "Site " not in json.dumps(got) and "Site A" not in text and "check: champion held-out AUROC" in text
    with pytest.raises(SystemExit, match="expected AUROC"):
        script.main([*args, "--expect-auroc", "0.99"])
    prov = json.loads((tmp_path / "pre" / "provenance.json").read_text())
    (tmp_path / "pre" / "provenance.json").write_text(json.dumps({**prov, "n_train": len(d)}))      # a bundle fitted on every stay
    with pytest.raises(SystemExit, match="not fitted on"):
        script.main(args)
