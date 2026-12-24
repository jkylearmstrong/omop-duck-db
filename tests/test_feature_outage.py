"""omop_etl.feature_outage and scripts/simulate_feature_outage.py: features that stop arriving."""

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

from omop_etl import feature_outage as fo  # noqa: E402


def test_outage_looks_like_the_pipelines_own_missing_values():
    from omop_etl.encounter_fields import encode_encounter_fields

    raw = pd.DataFrame({"specialty": ["207R", "208D", None], "los_hours": [1.0, 2.0, 3.0]})
    enc, cats = encode_encounter_fields(raw)
    X = enc.assign(lab_albumin=[3.0, np.nan, 4.0], lab_albumin_missing=[0.0, 1.0, 0.0])
    gone, cols = fo.apply_outage(X, "^spec_")
    want, _ = encode_encounter_fields(raw.assign(specialty=None), categories=cats)
    pd.testing.assert_frame_equal(gone[want.columns], want)
    assert set(cols) == {c for c in X.columns if c.startswith("spec_")}
    lab, _ = fo.apply_outage(X, "^lab_albumin")
    assert lab["lab_albumin"].isna().all() and (lab["lab_albumin_missing"] == 1).all() and lab["los_hours"].equals(X["los_hours"])
    assert X["lab_albumin"].notna().sum() == 2                       # the input is not changed


def test_report_matches_direct_computation_and_names_no_site():
    rng = np.random.default_rng(1)
    n = [3000, 3000, 3000, 30]
    site = np.repeat(["Site A", "Site B", "Site C", "Site D"], n)
    X = pd.DataFrame({"a": rng.normal(size=sum(n)), "lab_albumin": rng.normal(size=sum(n))})
    X.loc[site == "Site B", "lab_albumin"] = np.nan                 # this site never sent it
    z = -2 + X["a"] - X["lab_albumin"].fillna(0)
    y = (rng.random(len(z)) < 1 / (1 + np.exp(-z))).astype(int).to_numpy()
    full = lambda M: 1 / (1 + np.exp(-(-2 + M["a"] - M["lab_albumin"].fillna(0)))).to_numpy()   # noqa: E731
    plain = lambda M: 1 / (1 + np.exp(-(-2 + M["a"]))).to_numpy()                               # noqa: E731
    rep = fo.outage_report(y, site, X, {"plain": plain, "full": full}, {"albumin": "^lab_albumin"}, comparator="plain", n_boot=50)
    r = {(x["model"], x["outage"]): x for x in rep["rows"]}
    p0, p1 = full(X), plain(X)
    f = r[("full", "albumin")]
    assert f["auroc_change"] == pytest.approx(roc_auc_score(y, p1) - roc_auc_score(y, p0), abs=1e-4)
    assert f["auroc_change_ci"][0] < f["auroc_change"] < f["auroc_change_ci"][1] < 0
    by_site = [roc_auc_score(y[site == s], p1[site == s]) - roc_auc_score(y[site == s], p0[site == s]) for s in ("Site A", "Site B", "Site C")]
    assert f["site_auroc_change"] == {"mean": pytest.approx(np.mean(by_site), abs=1e-4), "worst": pytest.approx(min(by_site), abs=1e-4)}
    oe = [y[site == s].mean() / p1[site == s].mean() for s in ("Site A", "Site B", "Site C")]
    assert f["site_oe_after"] == pytest.approx([min(oe), max(oe)], abs=1e-3)
    cut = np.quantile(p0, 0.9)
    assert f["flagged"] == pytest.approx((p1 >= cut).mean(), abs=1e-4) and f["still_flagged"] == pytest.approx((p1 >= cut)[p0 >= cut].mean(), abs=1e-3)
    assert f["rows_changed"] == pytest.approx(np.mean(site != "Site B"), abs=1e-3)
    assert r[("plain", "albumin")]["auroc_change"] == 0 == r[("plain", "albumin")]["rows_changed"]
    assert r[("full", "none")]["gain"] > 0 == f["gain"] and rep["sites_judged"] == "3 of 4" and "Site" not in json.dumps(rep)
    with pytest.raises(ValueError, match="no feature matches"):
        fo.outage_report(y, site, X, {"full": full}, {"x": "^nothing"})
    with pytest.raises(ValueError, match="no model named"):
        fo.outage_report(y, site, X, {"full": full}, {"albumin": "^lab_albumin"}, comparator="other")


def test_script_scores_both_kinds_of_bundle(tmp_path, capsys):
    pytest.importorskip("pyarrow")
    pytest.importorskip("xgboost")
    import simulate_feature_outage as script
    from export_challenger import export_tree_seeds
    from test_study_report import make_cohort

    from omop_etl.challenger import load_study_frame, temporal_split_rows
    from omop_etl.champion import export_study_bundle
    from omop_etl.study_report import prepare_model_matrix

    d = make_cohort(n=3500).reset_index(drop=True)
    cut, rng = "2020-01-01", np.random.default_rng(0)
    for k, (_, g) in enumerate(d.groupby("site_source")):
        g.to_parquet(tmp_path / f"features_s{k}.parquet")
    (tmp_path / "Study_run.json").write_text(json.dumps({"decisions": {}}))
    known = rng.random(len(d)) < 0.7
    one = np.where(d["readmitted_30d"] == 1, rng.random(len(d)) < 0.8, rng.random(len(d)) < 0.2) & known
    (tmp_path / "enc").mkdir()
    d[["site_source", "visit_occurrence_id"]].assign(spec_207r=one.astype(float), spec_208d=(known & ~one).astype(float), spec_missing=(~known).astype(float)
                                                     ).to_parquet(tmp_path / "enc" / "encounter_fields.parquet")
    df = load_study_frame(tmp_path, tmp_path / "Study_run.json", extra_features=[tmp_path / "enc"])
    export_study_bundle(d, tmp_path / "champ", config="300 trees, lr 0.05, depth 6", holdout_cutoff=cut, check_rows=300)
    X, y = prepare_model_matrix(df)
    export_tree_seeds(X, y, temporal_split_rows(df, cut)[0], tmp_path / "chal", [1], name="t", version="1", extra_columns=df.attrs["extra_columns"], num_threads=1)
    lab = next(c for c in X.columns if c.startswith("lab_"))
    args = ["--private-dir", str(tmp_path), "--run-json", str(tmp_path / "Study_run.json"), "--extra-features", str(tmp_path / "enc"), "--cutoff", cut,
            "--bundle", f"champion={tmp_path / 'champ'}", "--bundle", f"challenger={tmp_path / 'chal'}", "--outage", f"lab=^{lab}$",
            "--outage", "specialty=^spec_", "--n-boot", "20", "--out-dir", str(tmp_path / "out")]
    assert script.main(args) == 0
    text = capsys.readouterr().out
    rep = json.loads((tmp_path / "out" / "feature_outage.json").read_text())
    r = {(x["model"], x["outage"]): x for x in rep["rows"]}
    assert r[("champion", "specialty")]["rows_changed"] == 0                       # it does not use the field
    assert r[("challenger", "specialty")]["auroc_change"] < -0.05 and r[("challenger", "none")]["gain"] > 0.05
    guard = {(g["model"], g["outage"]): g for g in rep["guard"]}
    assert guard[("champion", "specialty")] == {"model": "champion", "outage": "specialty", "features_used": 0, "scoring_stops": None}
    assert guard[("challenger", "specialty")]["scoring_stops"] is False             # indicator columns are never empty, so the check cannot see it
    assert guard[("champion", "lab")]["scoring_stops"] is True
    assert "Site A" not in text and "Site " not in json.dumps(rep)
    with pytest.raises(SystemExit, match="expected AUROC"):
        script.main([*args, "--expect-auroc", "0.99", "0.99"])
