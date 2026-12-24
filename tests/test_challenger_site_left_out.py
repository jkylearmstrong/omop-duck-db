"""run_challenger.py --loso, --mean-of, --exclude-features, --expect-champion-auroc and the ChronoSite-Net archs, with the functions behind them
(fit_site_left_out, site_left_out_report)."""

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
pytest.importorskip("xgboost")
pytest.importorskip("pyarrow")

from sklearn.metrics import roc_auc_score  # noqa: E402

from omop_etl import challenger as ch  # noqa: E402
from omop_etl import study_report as sr  # noqa: E402
from omop_etl.champion import export_study_bundle  # noqa: E402
from test_study_report import make_cohort  # noqa: E402

CUTOFF = "2020-01-01"
CONFIG = "300 trees, lr 0.05, depth 6"


@pytest.fixture(scope="module")
def cohort():
    return make_cohort(n=1500)


def test_each_site_is_scored_by_a_model_that_never_saw_it(cohort):
    d = cohort.reset_index(drop=True)
    site, seen = d["site_anon"].to_numpy(), []
    before = (d["admit_date"] < pd.Timestamp(CUTOFF)).to_numpy()

    def fp(xtr, ytr, xte):
        i, j = xtr[:, -1].astype(int), xte[:, -1].astype(int)
        assert before[i].all() and not before[j].any()          # fitted before the cutoff, scored after it
        assert len(set(site[j])) == 1 and set(site[i]) == set(site) - set(site[j])
        seen.append(site[j][0])
        return xte[:, -1] / 1e6                                  # the row number, to check the order of the result

    p = ch.fit_site_left_out(d, fp, cutoff=CUTOFF, row_ids=True, calibration=None)
    assert sorted(seen) == sorted(set(site))
    assert np.array_equal(np.rint(p * 1e6).astype(int), np.flatnonzero(~before))


def test_site_left_out_needs_sites(cohort):
    with pytest.raises(ch.ChallengerError, match="site_anon"):
        ch.fit_site_left_out(cohort.drop(columns="site_anon"), lambda a, b, c: c[:, 0], cutoff=CUTOFF)
    with pytest.raises(ch.ChallengerError, match="three sites"):
        ch.fit_site_left_out(cohort[cohort["site_anon"].isin(["Site A", "Site B"])], lambda a, b, c: c[:, 0], cutoff=CUTOFF)


def test_report_matches_per_site_aurocs_and_names_no_site():
    rng = np.random.default_rng(1)
    site = np.repeat(["Site A", "Site B", "Site C", "Site D"], [900, 700, 500, 20])  # Site D is too small to judge
    y = (rng.random(len(site)) < 0.3).astype(int)
    good, noise = y + rng.normal(0, 1.0, len(y)), y + rng.normal(0, 4.0, len(y))
    good, noise = 1 / (1 + np.exp(-good)), np.round(1 / (1 + np.exp(-noise)), 1)       # rounding makes ties
    rep = ch.site_left_out_report(y, site, {"base": noise, "new": good, "same": noise}, comparator="base", n_boot=100)
    rows = {r["model"]: r for r in rep["models"]}
    for name, p in (("base", noise), ("new", good)):
        by_site = [roc_auc_score(y[site == s], p[site == s]) for s in ("Site A", "Site B", "Site C")]
        assert rows[name]["mean_auroc"] == pytest.approx(np.mean(by_site), abs=1e-4)
        assert rows[name]["worst_auroc"] == pytest.approx(min(by_site), abs=1e-4)
        assert rows[name]["sites_judged"] == "3 of 4"
    assert rows["new"]["delta"] == pytest.approx(rows["new"]["mean_auroc"] - rows["base"]["mean_auroc"], abs=2e-4)
    assert 0 < rows["new"]["delta_lo"] < rows["new"]["delta"] < rows["new"]["delta_hi"] and rows["new"]["sites_better"] == 3
    assert rows["same"]["delta"] == rows["same"]["delta_lo"] == rows["same"]["delta_hi"] == 0 and rows["same"]["sites_better"] == 0
    assert "Site" not in json.dumps(rep)
    with pytest.raises(ValueError, match="comparator"):
        ch.site_left_out_report(y, site, {"new": good}, comparator="base")
    with pytest.raises(ValueError, match="finite"):
        ch.site_left_out_report(y, site, {"base": np.where(y == 1, np.nan, 0.1)}, comparator="base")


@pytest.fixture(scope="module")
def run_dir(tmp_path_factory):
    cohort = make_cohort(n=3500)  # enough held-out events at each site to judge all five
    d = tmp_path_factory.mktemp("run")
    export_study_bundle(cohort, d / "bundle", config=CONFIG, holdout_cutoff=CUTOFF, check_rows=300)
    for site, g in cohort.groupby("site_source"):
        g.to_parquet(d / f"features_{site.replace(' ', '')}.parquet")
    (d / "Study_run.json").write_text(json.dumps({"decisions": {}}))
    X, y = sr.prepare_model_matrix(cohort)
    (d / "manifest.json").write_text(json.dumps({"feature_spec_sha256": ch._feature_sha(X), "n": len(y), "selected": {"XGBoost": {"best_by_f1": CONFIG}}}))
    rng = np.random.default_rng(3)
    keys = cohort[["site_source", "visit_occurrence_id"]].reset_index(drop=True)
    (d / "enc").mkdir()
    keys.assign(los_hours=rng.normal(size=len(keys)), mdc_5=rng.integers(0, 2, len(keys)).astype(float),
                drg_severity=cohort["readmitted_30d"].to_numpy() + rng.normal(0, 0.05, len(keys))).to_parquet(d / "enc" / "encounter_fields.parquet")
    (d / "toks").mkdir()
    np.savez_compressed(d / "toks" / "intra_stay_tokens.npz", site_source=keys["site_source"].to_numpy().astype("U"),
                        visit_occurrence_id=keys["visit_occurrence_id"].to_numpy("int64"), tokens=rng.integers(3, 12, (len(keys), 3, 4)).astype("int32"))
    return d


def _args(d, out, *extra):
    return ["--private-dir", str(d), "--run-json", str(d / "Study_run.json"), "--champion-bundle", str(d / "bundle"), "--benchmark", str(d / "manifest.json"),
            "--cutoff", CUTOFF, "--n-boot", "50", "--curve-boot", "20", "--out-dir", str(out), *extra]


def test_runner_site_left_out_mean_and_exclusion(run_dir, tmp_path):
    pytest.importorskip("torch")
    import run_challenger

    out = tmp_path / "out"
    assert run_challenger.main(_args(run_dir, out, "--archs", "xgboost", "chronosite", "chronosite_tokens", "study_xgb", "--epochs", "3", "--device", "cpu",
                                     "--tokens", str(run_dir / "toks"), "--extra-features", str(run_dir / "enc"), "--exclude-features", "^(mdc|drg)_",
                                     "--mean-of", "xgboost", "chronosite", "--blend", "--loso")) == 0
    rep = {n: json.loads((out / f"{n}_report.json").read_text()) for n in ("xgboost", "chronosite", "chronosite_tokens", "mean_of")}
    assert rep["xgboost"]["provenance"]["extra_features"] == ["los_hours"]     # the two billing-time columns are gone (drg_severity leaks y here)
    assert rep["xgboost"]["heldout"]["xgboost"]["auroc"] < 0.95
    champs = {json.dumps(r["heldout"]["champion"], sort_keys=True) for r in rep.values()}
    assert len(champs) == 1                                                       # one comparator for every arch
    assert rep["chronosite"]["family"] == "deep_extra_inputs" and "intra-stay tokens" in rep["chronosite_tokens"]["inputs"]
    sc = {n: pd.read_parquet(out / f"{n}_heldout_scores.parquet")["p_challenger"].to_numpy() for n in ("xgboost", "chronosite", "mean_of")}
    assert np.allclose(sc["mean_of"], (sc["xgboost"] + sc["chronosite"]) / 2)
    assert not (out / "blend_mean_of_report.json").exists() and (out / "blend_all_report.json").exists()

    loso = json.loads((out / "loso.json").read_text())
    rows = {r["model"]: r for r in loso["models"]}
    assert set(rows) == {"champion_config", "champion_saw_site", "xgboost", "chronosite", "chronosite_tokens", "study_xgb", "mean_of"}
    assert loso["comparator"] == "champion_config" and rows["xgboost"]["sites_judged"] == "5 of 5"
    assert "Site " not in json.dumps(loso) and "Hospital" not in json.dumps(loso)
    priv = pd.read_parquet(out / "loso_scores.parquet")
    assert np.allclose(priv["p_mean_of"], (priv["p_xgboost"] + priv["p_chronosite"]) / 2)
    assert not np.allclose(priv["p_champion_config"], priv["p_champion_saw_site"])

    from omop_etl.model_comparison_report import _transport_table

    assert len(_transport_table({}, [], loso["models"], {})) == len(rows)          # loso.json's models are the report config's "loso"


def test_runner_stops_on_a_wrong_comparator_and_bad_options(run_dir, tmp_path):
    pytest.importorskip("torch")
    import run_challenger

    r = ch.fit_temporal_challenger(ch.load_study_frame(run_dir, run_dir / "Study_run.json"), None, cutoff=CUTOFF, champion_bundle=run_dir / "bundle")
    auroc = r["report"]["champion"]["auroc"]
    with pytest.raises(SystemExit, match="Nothing was fitted"):
        run_challenger.main(_args(run_dir, tmp_path / "a", "--archs", "xgboost", "--expect-champion-auroc", str(auroc + 0.03)))
    assert not list((tmp_path / "a").glob("*_report.json"))
    r["scores"].rename(columns={"p_champion": "p"})[["site_anon", "visit_occurrence_id", "p"]].to_parquet(tmp_path / "ext.parquet")
    assert run_challenger.main(_args(run_dir, tmp_path / "b", "--archs", "--external", f"stored={tmp_path / 'ext.parquet'}", "--no-attribution",
                                     "--expect-champion-auroc", str(auroc))) == 0   # stored scores judged again, nothing fitted
    for bad in (["--archs", "xgboost", "--mean-of", "xgboost"], ["--archs", "xgboost", "--mean-of", "xgboost", "tabm"], ["--archs", "--loso"],
                ["--archs", "chronosite_tokens"], ["--archs", "xgboost", "--extra-features", str(run_dir / "enc"), "--exclude-features", "^age$"]):
        with pytest.raises(SystemExit):
            run_challenger.main(_args(run_dir, tmp_path / "c", *bad))


def test_a_bundle_refuses_unfilled_missing_values(run_dir):
    from omop_etl.model_bundle import load_model_bundle

    bundle = load_model_bundle(run_dir / "bundle")
    X, _ = sr.prepare_model_matrix(ch.load_study_frame(run_dir, run_dir / "Study_run.json"))
    assert X["lab_x"].isna().any()
    with pytest.raises(ValueError, match="lab_x.*score_cohort"):
        bundle.predict_proba(X[bundle.feature_names].to_numpy("float64"))
    filled = X.fillna({f["name"]: f["impute"] for f in bundle.feature_spec["features"]})
    assert np.isfinite(bundle.predict_proba(filled[bundle.feature_names].to_numpy("float64"))).all()


def test_export_of_averaged_tree_seeds_is_the_model_the_runner_judged(run_dir, tmp_path):
    pytest.importorskip("torch")
    import export_challenger
    import run_challenger

    from omop_etl import registry as R
    from omop_etl.model_bundle import load_model_bundle, score_cohort

    enc = ["--extra-features", str(run_dir / "enc"), "--exclude-features", "^(mdc|drg)_", "--num-threads", "1"]
    judged = []
    for seed in ("1", "2"):
        assert run_challenger.main(_args(run_dir, tmp_path / seed, "--archs", "xgboost", "--seeds", seed, "--no-attribution", *enc)) == 0
        judged.append(pd.read_parquet(tmp_path / seed / "xgboost_heldout_scores.parquet")["p_challenger"].to_numpy())
    common = [x for x in _args(run_dir, tmp_path / "exp") if x not in ("--curve-boot", "20")]
    assert export_challenger.main([*common, "--tree-seeds", "1", "2", *enc]) == 0
    exported = pd.read_parquet(tmp_path / "exp" / "heldout_scores.parquet")["p_challenger"].to_numpy()
    assert np.allclose(exported, np.mean(judged, axis=0), atol=1e-6)      # each seed calibrated, then averaged

    full = load_model_bundle(tmp_path / "exp" / "full")
    assert [c.kind for c in full.components] == ["xgboost_json"] * 2 and full.feature_spec["missing"] == "native" and full.risk_tiers
    assert "los_hours" in full.feature_names and not {"mdc_5", "drg_severity"} & set(full.feature_names)
    df, _ = ch.drop_extra_columns(ch.load_study_frame(run_dir, run_dir / "Study_run.json", extra_features=run_dir / "enc"), "^(mdc|drg)_")
    X, _ = sr.prepare_model_matrix(df)
    scored = score_cohort(full, X, key_columns=[], on_violation="clip")
    assert np.allclose(scored["prob"], full.predict_proba(X.to_numpy("float64")))                                 # missing values reach the trees
    R.register(tmp_path / "reg", tmp_path / "exp" / "full", model_id="xgb-test", by="test", evaluation=tmp_path / "exp" / "challenger_evidence.json")
    assert R.champion(tmp_path / "reg") is None and R.verify(tmp_path / "reg")["ok"].all()
