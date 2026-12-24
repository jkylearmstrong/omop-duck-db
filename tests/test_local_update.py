"""local_update_report and scripts/recalibrate_left_out_sites.py: recalibration of a left-out-site model on a few local stays."""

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

from sklearn.metrics import roc_auc_score  # noqa: E402

from omop_etl import local_update as lu  # noqa: E402
from omop_etl.challenger import site_left_out_report  # noqa: E402
from omop_etl.telemetry import calibration_fit  # noqa: E402
from omop_etl.transport import platt_scaling_apply, platt_scaling_fit  # noqa: E402


def _expit(z):
    return 1 / (1 + np.exp(-z))


@pytest.fixture(scope="module")
def data():
    """Four sites whose risks are off by a known shift, and one too small to judge; the first half of each site's stays is local."""
    rng = np.random.default_rng(4)
    n = [4000, 4000, 4000, 4000, 40]
    site = np.repeat(["Site A", "Site B", "Site C", "Site D", "Site E"], n)
    shift = np.repeat([-0.6, 0.0, 0.3, 0.8, 0.0], n)
    z = rng.normal(-1.6, 0.8, len(site))
    y = (rng.random(len(site)) < _expit(z + shift)).astype(int)
    local = np.concatenate([np.arange(k) < k // 2 for k in n])
    return y, site, _expit(z), local


def test_intercept_fit_matches_the_score_equation_and_the_prior_shrinks():
    rng = np.random.default_rng(0)
    p = _expit(rng.normal(-2, 1, 400))
    y = (rng.random(400) < _expit(np.log(p / (1 - p)) + 0.7)).astype(int)
    a = lu.intercept_update_fit(y, p)
    assert _expit(np.log(p / (1 - p)) + a).sum() == pytest.approx(y.sum(), abs=1e-6)     # observed = expected after the update
    s = lu.intercept_update_fit(y, p, prior_sd=0.1)
    assert 0 < s < a and lu.intercept_update_fit(y, p, prior_sd=1e4) == pytest.approx(a, abs=1e-4)
    none = np.zeros(50)
    assert lu.intercept_update_fit(none, p[:50]) is None                                  # no event: no finite estimate
    assert -1 < lu.intercept_update_fit(none, p[:50], prior_sd=0.2) < 0
    with pytest.raises(ValueError, match="prior_sd"):
        lu.intercept_update_fit(y, p, prior_sd=0)


def test_report_matches_direct_computation_and_names_no_site(data):
    y, site, p, local = data
    rep = lu.local_update_report(y, site, {"m": p}, local, ~local, sizes=(50, 1000, 5000), n_draws=60)
    assert rep["sites_judged"] == "4 of 5" and rep["sizes"] == [50, 1000] and rep["sizes_skipped"] == [5000]
    m = rep["models"][0]
    rows = {(r["update"], r["n"]): r for r in m["after"]}
    keep = ["Site A", "Site B", "Site C", "Site D"]
    late = {s: ~local & (site == s) for s in keep}
    early = {s: local & (site == s) for s in keep}
    oe = [y[k].mean() / p[k].mean() for k in late.values()]
    assert m["before"]["oe_range"] == pytest.approx([min(oe), max(oe)], abs=1e-3)
    assert m["before"]["mean_auroc"] == pytest.approx(np.mean([roc_auc_score(y[k], p[k]) for k in late.values()]), abs=1e-4)

    # every local stay, Platt scaling: O/E, slope and Brier are those of the rescaled probabilities, computed the long way
    q = {s: platt_scaling_apply(p[late[s]], platt_scaling_fit(y[early[s]], p[early[s]])) for s in keep}
    oe_q = [y[late[s]].mean() / q[s].mean() for s in keep]
    row = rows[("platt", "all")]
    assert row["oe_range"] == pytest.approx([min(oe_q), max(oe_q)], abs=1e-3)
    assert row["slope"] == pytest.approx(np.median([calibration_fit(y[late[s]], q[s])["slope"] for s in keep]), abs=1e-3)
    assert row["brier_change"] == pytest.approx(np.mean([np.mean((q[s] - y[late[s]]) ** 2) - np.mean((p[late[s]] - y[late[s]]) ** 2) for s in keep]), abs=1e-5)
    assert row["range_removed"] == pytest.approx(1 - np.ptp(np.log(oe_q)) / np.ptp(np.log(oe)), abs=1e-3)
    assert "range_removed_ci" not in row

    for u in ("intercept", "intercept_shrunk"):                                           # a shift cannot touch the ranking or the slope
        for n in (50, 1000, "all"):
            assert rows[(u, n)]["mean_auroc"] == m["before"]["mean_auroc"] and rows[(u, n)]["slope"] == m["before"]["slope"]
    assert rows[("intercept", 1000)]["range_removed"] > 0.6 > rows[("intercept", 50)]["range_removed"]
    width = {n: np.diff(rows[("intercept", n)]["site_oe_ci"])[0] for n in (50, 1000)}
    assert width[1000] < width[50]
    assert "Site" not in json.dumps(rep)
    assert rep == lu.local_update_report(y, site, {"m": p}, local, ~local, sizes=(50, 1000, 5000), n_draws=60)


def test_the_shrunken_update_never_uses_the_sites_own_shift(data):
    """With the other sites well calibrated the prior is at its floor, whatever this site's own shift is."""
    y, site, p, local = data
    rng = np.random.default_rng(7)
    p2 = p.copy()
    fine = site != "Site D"
    y2 = np.where(fine, rng.random(len(y)) < p, y).astype(int)
    rep = lu.local_update_report(y2, site, {"m": p2}, local, ~local, sizes=(50,), n_draws=20)
    r = {(x["update"], x["n"]): x for x in rep["models"][0]["after"]}
    assert r[("intercept_shrunk", 50)]["oe_range"][1] > 0.95 * rep["models"][0]["before"]["oe_range"][1]   # Site D is left nearly as it was


def test_smallest_n_needs_every_larger_size_to_pass(data):
    y, site, p, local = data
    rep = lu.local_update_report(y, site, {"m": p}, local, ~local, sizes=(50, 1500), n_draws=60)
    assert rep["smallest_n"]["m"]["intercept"] == 1500


def test_bad_input(data):
    y, site, p, local = data
    with pytest.raises(ValueError, match="both local"):
        lu.local_update_report(y, site, {"m": p}, local, np.ones(len(y), bool))
    with pytest.raises(ValueError, match="m: one probability"):
        lu.local_update_report(y, site, {"m": p + 1}, local, ~local)
    with pytest.raises(ValueError, match="three sites"):
        k = np.isin(site, ["Site A", "Site B"])
        lu.local_update_report(y[k], site[k], {"m": p[k]}, local[k], ~local[k])


@pytest.fixture()
def loso_run(data, tmp_path):
    y, site, p, local = data
    rng = np.random.default_rng(2)
    days = np.where(local, rng.integers(0, 180, len(y)), rng.integers(180, 400, len(y)))
    f = pd.DataFrame({"site_anon": site, "site_source": site, "person_id": np.arange(len(y)), "visit_occurrence_id": np.arange(len(y)),
                      "admit_date": pd.Timestamp("2021-08-01") + pd.to_timedelta(days, unit="D"), "readmitted_30d": y})
    priv, loso = tmp_path / "priv", tmp_path / "loso"
    priv.mkdir()
    loso.mkdir()
    for k, (_, g) in enumerate(f.groupby("site_source")):
        g.to_parquet(priv / f"features_s{k}.parquet")
    (tmp_path / "Study_run.json").write_text(json.dumps({"decisions": {}}))
    probs = {"champion_config": np.clip(p * 0.9, 0, 1), "xgboost": p}
    sc = f[["person_id", "visit_occurrence_id", "site_anon"]].assign(y=y, **{f"p_{m}": v for m, v in probs.items()}).sample(frac=1, random_state=0)
    sc.to_parquet(loso / "loso_scores.parquet")
    rep = site_left_out_report(y, site, probs, comparator="champion_config", n_boot=0)
    (loso / "loso.json").write_text(json.dumps({"cutoff": "2021-08-01", **rep}))
    return tmp_path


def _args(d, *extra):
    return ["--loso-dir", str(d / "loso"), "--private-dir", str(d / "priv"), "--run-json", str(d / "Study_run.json"), "--out-dir", str(d / "out"),
            "--sizes", "50", "500", "--n-draws", "20", *extra]


def test_script_splits_by_admission_date(loso_run, data, capsys):
    pytest.importorskip("pyarrow")
    import recalibrate_left_out_sites as script

    y, site, p, local = data
    assert script.main(_args(loso_run)) == 0
    rep = json.loads((loso_run / "out" / "local_update.json").read_text())
    assert [m["model"] for m in rep["models"]] == ["xgboost", "champion_config"]
    assert rep["local_share"] == pytest.approx(0.5, abs=0.01) and 0.35 < rep["later_share"] < 0.45      # 45 of the last 220 days are left out
    text = capsys.readouterr().out
    assert "as in loso.json" in text and "Site " not in text and "Site " not in json.dumps(rep)
    assert sorted(f.name for f in (loso_run / "out").iterdir()) == ["local_update.json"]


def test_script_refuses_scores_that_are_not_the_recorded_ones(loso_run):
    pytest.importorskip("pyarrow")
    import recalibrate_left_out_sites as script

    f = loso_run / "loso" / "loso_scores.parquet"
    good = pd.read_parquet(f)
    good.assign(p_xgboost=good["p_xgboost"] * 0.8).to_parquet(f)
    with pytest.raises(SystemExit, match="Nothing was computed"):
        script.main(_args(loso_run))
    good.assign(visit_occurrence_id=good["visit_occurrence_id"] + 1).to_parquet(f)
    with pytest.raises(SystemExit, match="another run"):
        script.main(_args(loso_run))
    good.to_parquet(f)
    for bad in (["--models", "tabm"], ["--gap-days", "10"]):
        with pytest.raises(SystemExit):
            script.main(_args(loso_run, *bad))
