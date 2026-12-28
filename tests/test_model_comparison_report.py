"""0.50.0: run records (schema 2) and the deep-model comparison report (spec testing/deep-model-report-spec.md).

Synthetic data only: random scores, made-up model names and the fake site names of the test cohorts. No real result is used."""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "python"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
pytest.importorskip("sklearn")
pytest.importorskip("matplotlib")

from omop_etl import model_comparison_report as M  # noqa: E402
from omop_etl import registry as R  # noqa: E402
from omop_etl import run_record as RR  # noqa: E402
from omop_etl.study_run import RunPrivacyError  # noqa: E402

CUTOFF = "2021-08-01"
FAKE_SITES = ["Hospital 1", "Hospital 2", "Hospital 3", "Hospital 4", "Hospital 5"]


def _heldout(n=4000, seed=0):
    rng = np.random.default_rng(seed)
    x = rng.normal(size=n)
    y = (rng.random(n) < 1 / (1 + np.exp(-(-2.0 + 0.9 * x)))).astype(int)
    months = pd.Timestamp(CUTOFF) + pd.to_timedelta(rng.integers(0, 365, n), unit="D")
    sites = np.array([f"Site {'ABCDE'[i % 5]}" for i in range(n)])
    sub = {"sex": rng.choice(["F", "M"], n), "age_band": rng.choice(["<45", "45-64", "65-79", "80+"], n, p=[0.1, 0.3, 0.4, 0.2]),
           "race": np.where(rng.random(n) < 0.01, "tiny", rng.choice(["g1", "g2"], n))}
    return rng, x, y, months, sites, sub


def _score(rng, x, signal, shift=0.0):
    z = signal * x + rng.normal(scale=1.0, size=len(x)) - 2.0 + shift
    return 1 / (1 + np.exp(-z))


def _record(name, y, p, pc, *, months, sites, sub, inputs, family, seconds=12.0, tuned=False):
    gate = R.check_promotion(y, pc, p, sites=sites, subgroups=sub, criteria={"n_boot": 50})
    h = {name: {"n": int(len(y)), "event_rate": float(y.mean()), "auroc": 0.0}, "champion": {}}
    from omop_etl.challenger import heldout_report

    h = {name: heldout_report(y, p), "champion": heldout_report(y, pc)}
    return {"package_version": "test", "arch": name, "seeds": [42, 43], "epochs": 3, "heldout": h, "gate_passed": gate["passed"],
            "gate": gate["checks"].to_dict(orient="records"), "criteria": gate["criteria"], "subgroup_columns": sorted(sub), "seconds": seconds,
            "provenance": {"name": name, "cutoff": CUTOFF, "feature_spec_sha256": "ab" * 32, "n_features": 96},
            **RR.record_fields(y, p, pc, gate, inputs=inputs, family=family, cutoff=CUTOFF, n_train=12000, fit_seconds=seconds, tuned=tuned,
                               months=months, sites=sites, subgroups=sub, n_boot=50)}


@pytest.fixture(scope="module")
def records(tmp_path_factory):
    """Two synthetic run folders with schema-2 records, a tune file, a pairwise file and an attribution file."""
    rng, x, y, months, sites, sub = _heldout()
    pc = _score(rng, x, 0.9)
    root = tmp_path_factory.mktemp("records")
    spec = {"R1": [("mlp", 0.8, ["manuscript features"], "deep_tabular"), ("xgboost", 1.0, ["manuscript features"], "trees"),
                   ("seq", 1.1, ["manuscript features", "intra-stay tokens"], "deep_extra_inputs")],
            "R2": [("blend_seq", 1.3, ["manuscript features", "intra-stay tokens"], "blend"),
                   ("study_xgb", 0.9, ["manuscript features"], "manuscript"),
                   ("sard", 1.0, ["manuscript features", "prior-visit history"], "deep_extra_inputs")]}
    scores = {}
    for run, models in spec.items():
        d = root / run
        d.mkdir()
        for name, sig, inputs, fam in models:
            p = _score(rng, x, sig)
            scores[f"{run}/{name}"] = p
            rec = _record(name, y, p, pc, months=months, sites=sites, sub=sub, inputs=inputs, family=fam, tuned=(name == "mlp"))
            if name in ("mlp", "xgboost", "blend_seq"):
                perm = {"labs": _score(rng, x, 0.5), "demographics": _score(rng, x, 0.75)}
                attr = {"arch": name, "groups": RR.grouped_permutation_importance(y, p, perm, n_boot=30, n_columns={"labs": 12, "demographics": 6})}
                if name == "blend_seq":
                    attr["masking"] = RR.grouped_permutation_importance(y, p, {"intra-stay tokens: drug": _score(rng, x, 0.6)}, n_boot=30)
                if name in ("xgboost", "blend_seq"):
                    feats = [{"feature": f"feat_{k}", "group": "labs", "mean_abs": 0.5 / (k + 1), "direction": 0.4 if k % 2 else -0.3,
                              "n_nonmissing": 1500} for k in range(30)]
                    attr["tree_shap"] = [{"part": "trees", "weight": 1.0, "method": "TreeSHAP (log-odds)", "n_sample": 2000, "features": feats}]
                    attr["champion_tree_shap"] = [{"part": "xgb", "weight": 1.0, "method": "TreeSHAP (log-odds)", "n_sample": 2000, "features": feats[:25]}]
                (d / f"{name}_attribution.json").write_text(json.dumps(attr))
                rec["attribution"] = f"{name}_attribution.json"
            (d / f"{name}_report.json").write_text(json.dumps(rec, default=str))
        if run == "R1":
            (d / "mlp_tune.json").write_text(json.dumps({"tuning_cutoff": "2021-03-01", "trials": [{"trial": 0, "auroc": 0.61}, {"trial": 1, "dropout": 0.3,
                                                         "auroc": 0.63}], "best_trial": 1, "best": {"dropout": 0.3}}))
            (d / "pairwise.json").write_text(json.dumps({"pairs": [{"a": "mlp", "b": "seq", "metric": "auroc", "delta": 0.03, "delta_lo": 0.01, "delta_hi": 0.05}]}))
    return root


@pytest.fixture(scope="module")
def registry_dir(tmp_path_factory):
    """A registry folder written by hand (no model is loaded by the report): a champion and a newer challenger."""
    root = tmp_path_factory.mktemp("registry")
    for mid, comps in (("champion-v1", [{"name": "xgb", "kind": "xgboost", "file": "gbdt_xgb.json", "weight": 1}]),
                       ("blend-v2", [{"name": "xgb", "kind": "xgboost", "file": "gbdt_xgb.json", "weight": 0.5},
                                     {"name": "seq", "kind": "torchscript", "file": "seq.pt.ts", "weight": 0.5, "input": "dense_tokens"}])):
        d = root / "models" / mid
        d.mkdir(parents=True)
        (d / "blend.json").write_text(json.dumps({"components": comps, "risk_tiers": [{"name": "low", "min": 0.0}, {"name": "high", "min": 0.18}]}))
        (d / "feature_spec.json").write_text(json.dumps({"features": [{"name": f"f{i}"} for i in range(5)]}))
        (d / "gbdt_xgb.json").write_text("{}")
    reg = {"schema": 1, "champion": "champion-v1",
           "models": {"champion-v1": {"status": "champion", "path": "models/champion-v1", "registered": "2026-12-02T00:00:00Z", "name": "c1", "version": "1"},
                      "blend-v2": {"status": "challenger", "path": "models/blend-v2", "registered": "2026-12-05T00:00:00Z", "name": "b2", "version": "2"}},
           "events": [{"at": "2026-12-02T01:00:00Z", "action": "promote", "model": "champion-v1"}]}
    (root / "registry.json").write_text(json.dumps(reg))
    return root


CONFIG = {"champion_id": "champion v1", "primary_comparisons": ["R2/blend_seq"],
          "registry_ids": {"R2/study_xgb": "champion-v1", "R2/blend_seq": "blend-v2"},
          "pairs": [{"name": "tokens on top of the MLP", "kind": "inputs", "a": "R1/mlp", "b": "R1/seq"},
                    {"name": "trees vs network, same inputs", "kind": "architecture", "a": "R1/xgboost", "b": "R1/mlp"}],
          "known_issues": [{"model": "R1/old", "what": "labels shifted by one day", "fixed": "yes"}],
          "loso": {"model": "comparator", "mean_auroc": 0.70, "worst_auroc": 0.66}, "next_steps": ["refit the blend on every stay"]}


# ---- run records -----------------------------------------------------------------------------------------------------
def test_inputs_and_family():
    assert RR.model_inputs(extra_columns=["drg_weight", "proc_grp_12"], tokens=True) == [
        "manuscript features", "encounter fields", "procedure groups", "intra-stay tokens"]
    assert RR.model_family("study_xgb") == "manuscript" and RR.model_family("xgboost") == "trees"
    assert RR.model_family("xgboost", ["manuscript features", "encounter fields"]) == "trees_extra_inputs"
    assert RR.model_family("tabm") == "deep_tabular" and RR.model_family("seq", ["manuscript features", "intra-stay tokens"]) == "deep_extra_inputs"
    assert RR.model_family("blend_all") == "blend" and RR.model_family("v3_bundle") == "blend" and RR.model_family("odd") == "other"
    assert "host" not in json.dumps(RR.platform_info({"torch": "x", "checked_device": "cpu", "devices": []})).lower()


def test_curves_are_aggregate_without_site_labels_or_counts():
    rng, x, y, months, sites, sub = _heldout()
    p, pc = _score(rng, x, 1.1), _score(rng, x, 0.9)
    c = RR.aggregate_curves(y, p, pc, months=months, sites=sites, subgroups=sub, n_boot=20)
    text = json.dumps(c)
    assert "Site " not in text and set(c["site_range"]) >= {"n_sites", "n_judged", "auroc_range", "oe_range", "drop_range"}
    assert len(c["calibration"]["model"]) == 10 and len(c["capacity"]) == 30 and c["monthly"]
    assert {r["threshold"] for r in c["net_benefit_delta"]["rows"]} == {0.10, 0.15, 0.20}
    dc = pd.DataFrame(c["decision_curve"])
    assert dc["threshold"].min() == 0.01 and {"tp", "fp", "net_benefit", "net_benefit_champion"} <= set(dc.columns)
    assert c["subgroups"]["race"]["hidden"] == 1 and "tiny" not in text  # a group under min_group_events is not shown


def test_feature_groups_and_grouped_permutation():
    g = RR.feature_groups(["age", "lab_glucose_last", "prior_ip_count", "charlson_index", "drg_weight", "proc_grp_3", "zzz"], ["drg_weight", "proc_grp_3"])
    assert g["demographics"] == [0] and g["labs"] == [1] and g["prior utilisation"] == [2] and g["diagnoses and comorbidity"] == [3]
    assert g["encounter fields"] == [4] and g["procedure groups"] == [5] and g["other features"] == [6]
    A = np.arange(20, dtype=float).reshape(10, 2)
    B = RR.permute_matrix(A, [1], 0)
    assert (B[:, 0] == A[:, 0]).all() and sorted(B[:, 1]) == sorted(A[:, 1])
    rng, x, y, *_ = _heldout(2000)
    p = _score(rng, x, 1.2)
    rows = RR.grouped_permutation_importance(y, p, {"useless": p, "key": rng.random(len(p))}, n_boot=20)
    assert rows[0]["group"] == "key" and rows[0]["auroc_drop"] > 0.1 and abs(rows[1]["auroc_drop"]) < 1e-9


def test_tree_shap_summary_is_aggregate_and_hides_rare_features():
    xgb = pytest.importorskip("xgboost")
    from omop_etl.study_report import study_fit_predict  # noqa: F401  (the fitted-model hook is tested end to end below)

    rng = np.random.default_rng(1)
    X = rng.normal(size=(1500, 4))
    X[:, 3] = np.nan
    X[:5, 3] = 1.0  # seen in 5 stays only: under min_cell
    y = (rng.random(1500) < 1 / (1 + np.exp(-(1.5 * X[:, 0] - 1.0 * X[:, 1])))).astype(int)
    m = xgb.XGBClassifier(n_estimators=40, max_depth=3).fit(X, y)
    s = RR.tree_shap_summary([{"model": m, "transform": None}], X[:500], ["lab_a", "age", "noise", "rare"])
    feats = [f["feature"] for f in s["features"]]
    assert s["method"].startswith("TreeSHAP") and feats[0] == "lab_a" and "rare" not in feats
    top = s["features"][0]
    assert top["direction"] > 0.5 and set(top) == {"feature", "group", "mean_abs", "direction", "n_nonmissing"} and top["group"] == "labs"
    assert next(f for f in s["features"] if f["feature"] == "age")["direction"] < -0.5
    from sklearn.linear_model import LogisticRegression

    lr = LogisticRegression().fit(np.nan_to_num(X[:, :3]), y)
    s2 = RR.tree_shap_summary([{"model": lr, "transform": lambda a: np.nan_to_num(a[:, :3])}], X[:500], ["lab_a", "age", "noise", "rare"])
    assert s2["method"].startswith("linear") and s2["features"][0]["feature"] == "lab_a"


def test_token_domains_and_masking():
    voc = ["[BOS]", "[EOS]", "[SEP]", "[PAD]", "[UNK]", "11 - lab:H", "12 - labtrend:up", "13 - drug", "14 - condition - Some name"]
    d = RR.token_domains(voc)
    assert {k: v.tolist() for k, v in d.items()} == {"lab": [5], "labtrend": [6], "drug": [7], "condition": [8]}
    t = np.array([[[5, 7, 3], [8, 4, 3]]])
    assert RR.mask_tokens(t, d["drug"]).tolist() == [[[5, 3, 3], [8, 4, 3]]]
    assert (RR.mask_tokens(t, None) == 3).all() and t[0, 0, 1] == 7  # a copy


def test_check_promotion_keeps_both_bounds_and_drift():
    rng, x, y, *_ = _heldout(2000)
    ref = pd.DataFrame({"a": rng.normal(size=500), "b": rng.normal(size=500)})
    cur = pd.DataFrame({"a": rng.normal(1, 1, size=500), "b": np.where(rng.random(500) < 0.3, np.nan, rng.normal(size=500))})
    gate = R.check_promotion(y, _score(rng, x, 0.9), _score(rng, x, 1.1), criteria={"n_boot": 30}, feature_frames=(ref, cur))
    comp = RR.comparison_records(gate["comparison"])
    auc = next(c for c in comp if c["metric"] == "auroc")
    assert auc["delta_lo"] < auc["delta"] < auc["delta_hi"]
    assert gate["drift"]["by_psi"][0]["feature"] == "a" and gate["drift"]["by_missing_change"][0]["feature"] == "b"


# ---- the ledger --------------------------------------------------------------------------------------------------------
def test_collect_results_builds_the_ledger(records):
    led = M.collect_results([f"R1={records / 'R1'}", f"R2={records / 'R2'}"])
    assert list(led.columns) == M.LEDGER_COLUMNS and len(led) == 6
    r = led.set_index("model_id")
    assert r.loc["R1/seq", "family"] == "deep_extra_inputs" and "intra-stay tokens" in r.loc["R1/seq", "inputs"]
    assert r.loc["R1/mlp", "tuned"] and r.loc["R1/mlp", "auroc_lo95"] < r.loc["R1/mlp", "auroc"] < r.loc["R1/mlp", "auroc_hi95"]
    assert (led["auroc_delta_lo95"] < led["auroc_delta_hi95"]).all() and (led["inferred"] == "").all()
    assert not any("Site " in str(v) for v in led["failing_checks"])
    assert led.attrs["pairwise"][0]["a"] == "R1/mlp" and "R1/mlp" in led.attrs["tune"] and "R1/mlp" in led.attrs["attribution"]
    with pytest.raises(ValueError, match="row-level"):
        M.collect_results([records / "R1" / "x_heldout_scores.parquet"])


def test_schema1_records_load_with_inferred_columns(records, tmp_path):
    rec = json.loads((records / "R1" / "seq_report.json").read_text())
    for k in ("schema", "family", "inputs", "tuned", "platform", "auroc_ci", "comparison", "curves", "drift", "attribution", "n_train",
              "n_heldout", "fit_seconds", "score_seconds_per_1000", "tune_trials", "n_extra_features", "cutoff"):
        rec.pop(k, None)
    (tmp_path / "seq_report.json").write_text(json.dumps(rec))
    led = M.collect_results([f"OLD={tmp_path}"])
    row = led.iloc[0]
    assert row["family"] == "deep_extra_inputs" and "intra-stay tokens" in row["inputs"]
    assert {"inputs", "family", "tuned", "platform", "auroc_ci"} <= {c.strip() for c in row["inferred"].split(",")}
    assert row["auroc_delta_lo95"] is not None and pd.isna(row["auroc_delta_hi95"])


def test_hand_built_csv_loads_and_gives_the_same_headline(tmp_path):
    cols = ["run", "model", "seeds", "tuned", "extra_inputs", "n_heldout", "auroc", "auprc", "brier", "slope", "intercept", "oe", "sens_top10",
            "ppv_top10", "champion_auroc", "auroc_delta", "auroc_delta_lo95", "gate_passed", "failing_checks"]
    rows = [["X1", "mlp", "42", "no", "none", 5000, 0.61, 0.2, 0.09, 0.5, -1.0, 0.95, 0.2, 0.2, 0.64, -0.03, -0.04, False,
             "AUROC gain, lower 95% bound;Worst site: AUROC drop"],
            ["X1", "blend_mlp", "42 43", "no", "none", 5000, 0.65, 0.21, 0.088, 1.0, 0.0, 1.0, 0.22, 0.22, 0.64, 0.01, 0.002, True, ""],
            ["X2", "seq [t64]", "42", "yes", "encounter fields", 5000, 0.66, 0.22, 0.087, 0.98, 0.0, 1.01, 0.23, 0.23, 0.64, 0.02, 0.01, True, ""]]
    pd.DataFrame(rows, columns=cols).to_csv(tmp_path / "heldout_metrics_all.csv", index=False)
    led = M.load_ledger_csv(tmp_path / "heldout_metrics_all.csv")
    assert list(led.columns) == M.LEDGER_COLUMNS
    assert led["family"].tolist() == ["deep_tabular", "blend", "deep_extra_inputs"] and led.loc[2, "arch"] == "seq" and led.loc[2, "tuned"]
    assert "encounter fields" in led.loc[2, "inputs"] and "intra-stay tokens" in led.loc[2, "inputs"]
    out = M.render_model_comparison_report(led, tmp_path / "rep", label="H1", figures=False)
    d1 = pd.read_csv(out["tables"] / "D1a_leaderboard_all_H1.csv", dtype=str)
    assert "Run ID" in d1.columns and list(d1.columns[:2]) == ["Model", "Run ID"]
    got = dict(zip(d1["Run ID"], d1["AUROC (95% CI)"].astype(str)))
    assert got == {"X1/mlp": "0.610", "X1/blend_mlp": "0.650", "X2/seq [t64]": "0.660"}
    assert all("/" not in m for m in d1["Model"])
    facts = json.loads(out["facts"].read_text())
    assert facts["n_passed"] == 2 and facts["best_passing"]["model_id"] == "X2/seq [t64]" and "family" in facts["inferred_columns"]


# ---- the report ----------------------------------------------------------------------------------------------------------
def test_synthetic_ledger_renders_every_table_and_figure(records, registry_dir, tmp_path):
    led = M.collect_results([f"R1={records / 'R1'}", f"R2={records / 'R2'}"])
    out = M.render_model_comparison_report(led, tmp_path / "rep", registry=registry_dir, config=CONFIG, label="T01",
                                           site_names=FAKE_SITES, generated="2026-12-12")
    tables = {p.name for p in out["tables"].iterdir()}
    for key in ("D1_leaderboard", "D1a_leaderboard_all", "D2_gate_criteria", "D3_gate_detail", "D4_architecture_vs_inputs", "D5_registry",
                "D6_subgroups", "D7_transport", "D8_capacity", "D9_drift", "D10_running", "D11_net_benefit", "D12_top_features",
                "D13_group_importance", "A0a_feature_guide", "A0b_model_guide", "A1_tuning",
                "A2_operational_notes", "ledger"):
        assert f"{key}_T01.csv" in tables, key
    figs = {p.name for p in out["figures"].iterdir()}
    assert {f"F{i}_{n}_T01.png" for i, n in ((1, "forest"), (2, "calibration"), (3, "capacity"), (4, "auroc_oe"), (5, "monthly"),
                                               (6, "subgroups"), (7, "decision_curve"), (8, "top_features"), (9, "group_importance"))} <= figs
    facts = json.loads(out["facts"].read_text())
    nmap = facts["display_names"]
    d12 = pd.read_csv(out["tables"] / "D12_top_features_T01.csv")
    assert d12.groupby("Model").size().max() == 20 and {"Comparator (Champion v1)", nmap["R2/blend_seq"]} <= set(d12["Model"])
    assert set(d12["Higher value"].dropna()) <= {"raises risk", "lowers risk"} and "n_nonmissing" not in d12.columns
    d13 = pd.read_csv(out["tables"] / "D13_group_importance_T01.csv")
    assert {"permutation", "masking"} <= set(d13["Method"])
    every = [p for p in (tmp_path / "rep").rglob("*") if p.is_file()]
    assert all("_T01." in p.name for p in every)  # every file carries the run label
    md, html_ = out["md"].read_text(), out["html"].read_text()
    # Single subtle scope note at top (no duplicate bottom banner, no loud red #ec4647 banner box)
    assert md.count(M.BANNER) == 1 and html_.count(M.BANNER) == 1
    assert "scope-note" in html_ and "#ec4647" not in html_ and "data:image/png;base64," in html_
    app_md, app_html = out["appendix_md"].read_text(), out["appendix_html"].read_text()
    # the report holds the questions; guides and reference tables are in the appendix only
    assert "## Do the new models tell patients apart better than champion v1?" in md and "## Are the predicted risks right?" in md
    assert "## D1." not in md and "## D8." not in md and "Run ID" not in md
    assert "## D1." in app_md and "## D8." in app_md and "## Model & Feature Guide (A0)" in app_md and "Model &amp; Feature Guide (A0)" in app_html
    assert all("Site " not in t for t in (md, html_, app_md, app_html))
    for k in ("primary_comparisons", "generated", "package_version", "cutoff", "n_train", "n_heldout", "heldout_event_rate", "champion_id",
              "champion_auroc", "n_models", "n_passed", "best_passing", "best_alone_by_family", "progression", "display_names",
              "registered", "ceiling_range"):
        assert k in facts, k
    assert facts["primary_comparisons"] == ["R2/blend_seq"] and facts["n_exploratory"] == 5 and facts["cutoff"] == CUTOFF
    d4 = pd.read_csv(out["tables"] / "D4_architecture_vs_inputs_T01.csv")
    assert d4.loc[0, "Keep / drop (interval above 0)"] == "keep" and d4.loc[1, "Keep / drop (interval above 0)"] == "not judged"
    assert d4.loc[0, "Without (a)"] == nmap["R1/mlp"] and d4.loc[0, "With (b)"] == nmap["R1/seq"]
    d5 = pd.read_csv(out["tables"] / "D5_registry_T01.csv")
    assert set(d5["Run ID"]) == {"R2/study_xgb", "R2/blend_seq"} and set(d5["Model"]) == {nmap["R2/study_xgb"], nmap["R2/blend_seq"]}
    assert "intra-stay tokens" in d5.set_index("registry_id").loc["blend-v2", "inputs_at_scoring"]
    d1 = pd.read_csv(out["tables"] / "D1_leaderboard_T01.csv")
    assert "Run ID" not in d1.columns  # D1 shows clean human-readable names; Run ID lives in D1a
    assert f"AUROC vs {nmap['R2/blend_seq']} (point)" in d1.columns  # C1: the newest registered challenger in a second column
    assert d1.set_index("Model").loc[nmap["R2/blend_seq"], "Comparison"] == "primary"
    d1a = pd.read_csv(out["tables"] / "D1a_leaderboard_all_T01.csv")
    assert list(d1a.columns[:2]) == ["Model", "Run ID"] and set(d1a["Run ID"]) == set(led["model_id"])
    a2 = pd.read_csv(out["tables"] / "A2_operational_notes_T01.csv")
    assert list(a2.columns) == ["Model / Scope", "Operational note"] and "fixed" not in a2.columns
    d7 = pd.read_csv(out["tables"] / "D7_transport_T01.csv")
    assert not d7.astype(str).apply(lambda c: c.str.contains(r"\bSite [A-E]\b")).any().any()
    man = json.loads(out["manifest"].read_text())
    assert man["privacy_findings"] == 0 and man["privacy"]["checked_site_names"] and len(man["input_records_sha256"]) == 6


def test_human_readable_model_name_mapping():
    assert "TabM" in M.format_model_name("c490_deep_ef464_tabm/tabm", {"n_features": 464, "seeds": "42 43 44 45 46"})
    assert "464f" in M.format_model_name("c490_deep_ef464_tabm/tabm", {"n_features": 464, "seeds": "42 43 44 45 46"})
    assert "Champion v3 Blend" in M.format_model_name("D07_v3/v3_bundle", {"n_features": 463, "seeds": "42,43,44,45,46"})
    assert "135f" in M.format_model_name("E01/e01_enc_135", {"inputs": "manuscript features; encounter fields"})
    assert "no-DRG" in M.format_model_name("ablation_nodrg/tabm", {"n_features": 438, "seeds": "42 43 44 45 46"})
    assert "omop-learn" in M.format_model_name("c520_parity/omop_learn_vtf", {"seeds": "42,43,44"})
    assert "OHDSI PLP" in M.format_model_name("c520_parity/plp_lasso", {"seeds": "42"})
    assert "GRU-D" in M.format_model_name("c520_parity/grud", {"seeds": "42,43,44,45,46"})


def test_headline_models_surfaces_additional_architectures_in_d1(records, tmp_path):
    led = M.collect_results([f"R1={records / 'R1'}", f"R2={records / 'R2'}"])
    # Without headline_models, non-best-in-family entries live only in D1a; with headline_models, every listed entry appears in D1
    all_ids = list(led["model_id"])
    out = M.render_model_comparison_report(
        led,
        tmp_path / "rep_hl",
        label="HL",
        figures=False,
        config={"primary_comparisons": ["R1/mlp"], "headline_models": all_ids},
    )
    nmap = json.loads(out["facts"].read_text())["display_names"]
    d1 = pd.read_csv(out["tables"] / "D1_leaderboard_HL.csv")
    assert set(d1["Model"]) == {nmap[m] for m in all_ids}


def test_warns_on_missing_headline_model_and_mismatched_champion_auroc(records, tmp_path):
    led = M.collect_results([f"R1={records / 'R1'}", f"R2={records / 'R2'}"])
    # 1. Missing headline_models entry emits a UserWarning
    with pytest.warns(UserWarning, match=r"headline_models.*not found.*NO_SUCH/model"):
        M.render_model_comparison_report(
            led,
            tmp_path / "rep_miss",
            label="M1",
            figures=False,
            config={"primary_comparisons": ["R1/mlp"], "headline_models": ["NO_SUCH/model"]},
        )
    # 2. Differing champion_auroc values across runs emit a UserWarning listing the values
    led_mix = led.copy()
    led_mix.attrs = led.attrs
    led_mix.loc[led_mix["run"] == "R2", "champion_auroc"] = led_mix.loc[led_mix["run"] == "R2", "champion_auroc"].fillna(0.713) - 0.030
    with pytest.warns(UserWarning, match=r"different champion_auroc values"):
        M.render_model_comparison_report(
            led_mix,
            tmp_path / "rep_mix",
            label="M2",
            figures=False,
            config={"primary_comparisons": ["R1/mlp"]},
        )


def test_small_counts_are_suppressed(records, tmp_path):
    led = M.collect_results([f"R1={records / 'R1'}"])
    rec = led.attrs["records"]["R1/mlp"]
    for row in rec["curves"]["capacity_counts"]:
        row["caught_champion"] = row["caught_model"] - 3  # 3 extra readmissions caught: under min_cell
    out = M.render_model_comparison_report(led, tmp_path / "rep", label="S", figures=False, config={"primary_comparisons": ["R1/mlp"]})
    nmap = json.loads(out["facts"].read_text())["display_names"]
    d8 = pd.read_csv(out["tables"] / "D8_capacity_S.csv")
    assert set(d8.loc[d8["Model"] == nmap["R1/mlp"], "Extra readmissions caught vs comparator (rounded to 5)"].astype(str)) == {"<11"}


def test_a_planted_site_name_or_letter_fails_and_writes_nothing(records, tmp_path):
    led = M.collect_results([f"R1={records / 'R1'}"])
    rec = led.attrs["records"]["R1/mlp"]
    rec["curves"]["subgroups"]["sex"]["groups"][0]["group"] = "Hospital 3"
    with pytest.raises(RunPrivacyError, match="nothing written"):
        M.render_model_comparison_report(led, tmp_path / "a", label="P", figures=False, site_names=FAKE_SITES, config={"primary_comparisons": ["R1/mlp"]})
    assert not (tmp_path / "a").exists()
    led2 = M.collect_results([f"R1={records / 'R1'}"])
    with pytest.raises(RunPrivacyError, match="site letter"):
        M.render_model_comparison_report(led2, tmp_path / "b", label="P", figures=False,
                                         config={"findings": ["Site C had no labs."]})
    assert not (tmp_path / "b").exists()
    # in a table cell the letter is taken out instead (decision C3), and True/False column is dropped
    out = M.render_model_comparison_report(led2, tmp_path / "c", label="P", figures=False,
                                           config={"known_issues": [{"model": "R1/x", "what": "Site C had no labs", "fixed": False}]})
    a2_txt = (out["tables"] / "A2_operational_notes_P.csv").read_text()
    assert "a site had no labs" in a2_txt and "False" not in a2_txt


def test_row_level_ledger_and_unbacked_findings_are_refused(records, tmp_path):
    led = M.collect_results([f"R1={records / 'R1'}"])
    bad = led.assign(person_id=1)
    bad.attrs = led.attrs
    with pytest.raises(ValueError, match="identifier"):
        M.render_model_comparison_report(bad, tmp_path / "x", figures=False)
    facts = M.comparison_facts(led)
    best = facts["best_alone_by_family"]["trees"]["auroc"]
    assert M.check_findings([f"Trees reach {best:.3f}."], facts) == []
    assert M.check_findings(["A gain of 0.123456 was seen."], facts) == ["0.123456"]
    with pytest.raises(ValueError, match="facts file"):
        M.render_model_comparison_report(led, tmp_path / "y", figures=False, config={"findings": ["AUROC 0.98765 everywhere."]})


def test_scrub_site_labels():
    assert M.scrub_site_labels("Worst site: AUROC drop (Site C)") == "Worst site: AUROC drop"
    assert M.scrub_site_labels("Worst site: observed / expected (Site C; 95% CI 0.9-1.2; champion 1.1)") == \
        "Worst site: observed / expected (95% CI 0.9-1.2; champion 1.1)"
    assert M.scrub_site_labels("Worst sex group: AUROC drop (F)") == "Worst sex group: AUROC drop (F)"
    assert M.scrub_site_labels("Site B only") == "a site only"


def test_run_challenger_writes_schema2_records_that_render(tmp_path):
    pytest.importorskip("torch")
    pytest.importorskip("xgboost")
    pytest.importorskip("pyarrow")
    from omop_etl.champion import export_study_bundle
    from test_study_report import make_cohort

    cohort = make_cohort(n=1500)
    export_study_bundle(cohort, tmp_path / "bundle", config="300 trees, lr 0.05, depth 6", holdout_cutoff="2020-01-01", check_rows=300)
    for site, d in cohort.groupby("site_source"):
        d.to_parquet(tmp_path / f"features_{site.replace(' ', '')}.parquet")
    (tmp_path / "Study_run.json").write_text(json.dumps({"decisions": {}}))
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import render_deep_report
    import run_challenger

    from omop_etl import study_report as sr
    from test_challenger import _tokens_for

    _, yy = sr.prepare_model_matrix(cohort)
    np.savez_compressed(tmp_path / "intra_stay_tokens.npz", site_source=cohort["site_source"].to_numpy().astype("U"),
                        visit_occurrence_id=cohort["visit_occurrence_id"].to_numpy("int64"), tokens=_tokens_for(cohort, yy))
    (tmp_path / "intra_stay_vocabulary.json").write_text(json.dumps({"tokens": ["[BOS]", "[EOS]", "[SEP]", "[PAD]", "[UNK]", "9 - drug", "1 - lab:H",
                                                                                "2 - drug", "3 - procedure"]}))
    out = tmp_path / "out"
    assert run_challenger.main(["--private-dir", str(tmp_path), "--run-json", str(tmp_path / "Study_run.json"), "--champion-bundle", str(tmp_path / "bundle"),
                                "--cutoff", "2020-01-01", "--archs", "mlp", "xgboost", "seq", "--epochs", "2", "--hidden", "16", "--d-token", "8",
                                "--d-model", "8", "--tokens", str(tmp_path), "--device", "cpu", "--n-boot", "30", "--curve-boot", "20", "--blend",
                                "--out-dir", str(out)]) == 0
    seq = json.loads((out / "seq_attribution.json").read_text())
    masks = {m["group"]: m["auroc_drop"] for m in seq["masking"]}
    assert set(masks) == {"intra-stay tokens: lab", "intra-stay tokens: drug", "intra-stay tokens: procedure", "intra-stay tokens: all"}
    assert masks["intra-stay tokens: drug"] > 0.05 > masks["intra-stay tokens: procedure"]  # the outcome signal is in token 7, a drug
    xg = json.loads((out / "xgboost_attribution.json").read_text())
    assert xg["tree_shap"][0]["method"].startswith("TreeSHAP") and xg["champion_tree_shap"][0]["features"]
    bl = json.loads((out / "blend_xgboost_attribution.json").read_text())
    assert {p_["weight"] for p_ in bl["tree_shap"]} == {0.5} and json.loads((out / "blend_seq_attribution.json").read_text())["masking"]
    for n in ("mlp", "xgboost", "seq", "blend_seq"):
        assert json.loads((out / f"{n}_report.json").read_text())["score_seconds_per_1000"] > 0
    rec = json.loads((out / "mlp_report.json").read_text())
    assert rec["schema"] == 2 and rec["family"] == "deep_tabular" and rec["inputs"] == ["manuscript features"] and rec["tuned"] is False
    assert {"model", "champion"} == set(rec["auroc_ci"]) and {"auroc", "auprc", "brier"} == {c["metric"] for c in rec["comparison"]}
    assert rec["curves"]["decision_curve"] and "Site " not in json.dumps(rec["curves"]) and rec["attribution"] == "mlp_attribution.json"
    attr = json.loads((out / "mlp_attribution.json").read_text())
    assert {g["group"] for g in attr["groups"]} >= {"labs", "demographics"} and attr["champion_groups"]
    assert json.loads((out / "blend_all_report.json").read_text())["family"] == "blend" and (out / "blend_all_attribution.json").is_file()
    assert json.loads((out / "pairwise.json").read_text())["pairs"][0]["a"] == "mlp"
    names = tmp_path / "names.txt"
    names.write_text("\n".join(FAKE_SITES))
    rep = tmp_path / "rep"
    import backfill_attribution

    bf = tmp_path / "bf"
    assert backfill_attribution.main(["--private-dir", str(tmp_path), "--run-json", str(tmp_path / "Study_run.json"), "--cutoff", "2020-01-01",
                                      "--bundle", f"champion-v1={tmp_path / 'bundle'}", "--n-boot", "20", "--out-dir", str(bf)]) == 0
    back = json.loads((bf / "champion-v1_attribution.json").read_text())
    assert back["groups"] and back["tree_shap"][0]["features"] and back["score_seconds_per_1000"] > 0 and "source" in back
    (tmp_path / "cfg.json").write_text(json.dumps({"attribution": {"C1/study_xgb (backfilled)": str(bf / "champion-v1_attribution.json")}}))
    assert render_deep_report.main(["--reports", f"C1={out}", "--out", str(rep), "--label", "E2E", "--site-names", str(names),
                                    "--config", str(tmp_path / "cfg.json")]) == 0
    assert (rep / "DeepReport_E2E.html").is_file() and "Site " not in (rep / "DeepReport_E2E.md").read_text()
    e2e_nmap = json.loads((rep / "deep_report_facts_E2E.json").read_text())["display_names"]
    d12 = pd.read_csv(rep / "tables" / "D12_top_features_E2E.csv")
    assert {e2e_nmap["C1/xgboost"], "Comparator (Champion v1)", e2e_nmap["C1/study_xgb (backfilled)"]} <= set(d12["Model"])
    d10 = pd.read_csv(rep / "tables" / "D10_running_E2E.csv", dtype=str)
    assert (d10["Scoring time per 1,000 stays (ms)"] != "not recorded").all()
    assert (rep / "figures" / "F8_top_features_E2E.png").is_file() and (rep / "figures" / "F9_group_importance_E2E.png").is_file()


# --- running list item 28: report-generator minors --------------------------------------------------------------------

def test_figure_text_is_written_into_the_png_and_scanned(tmp_path):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    from omop_etl.run_privacy import png_text

    fig, ax = plt.subplots()
    ax.set_title("AUROC by group")
    ax.set_xticks([0, 1], ["Site B", "overall"])
    p = M._save_fig(fig, tmp_path / "figures" / "f.png")
    plt.close(fig)
    assert "Site B" in png_text(p.read_bytes()) and "AUROC by group" in png_text(p.read_bytes())
    found = M._privacy_check(tmp_path, {}, [])
    assert any("f.png: a site letter" in x for x in found["findings"])


def test_merge_ledgers_keeps_every_part_attrs(records, tmp_path):
    a = M.collect_results([f"R1={records / 'R1'}"])
    b = M.collect_results([f"R2={records / 'R2'}"])
    for parts in ((a, b), (b, a)):
        m = M.merge_ledgers(parts)
        assert set(m.attrs["records"]) == set(a.attrs["records"]) | set(b.attrs["records"])
        assert len(m) == len(a) + len(b)


def test_facts_name_disagreeing_cutoffs_instead_of_the_first(records):
    led = M.collect_results([f"R1={records / 'R1'}", f"R2={records / 'R2'}"])
    recs = list(led.attrs["records"].values())
    for i, r in enumerate(recs):
        r["cutoff"], r["n_train"] = ("2021-08-01", 1000) if i == 0 else ("2022-01-01", 1200)
    f = M.comparison_facts(led)
    assert f["cutoff"] == ["2021-08-01", "2022-01-01"] and f["n_train"] == [1000, 1200]
    assert "different cutoffs" in M._cutoff_text(f["cutoff"])


def test_narrative_banner_recommendation_formalizations_and_leads(records, tmp_path):
    led = M.collect_results([f"R1={records / 'R1'}", f"R2={records / 'R2'}"])
    extra_banner = "Parent study context note."
    cfg = {
        "champion_id": "champion v1",
        "banner": extra_banner,
        "recommendation": {"title": "Recommendation", "paragraphs": ["Keep the baseline comparator."]},
        "narrative_chapter": {
            "title": "How we got here",
            "sections": [{"heading": "Step one", "paragraphs": ["We started from baseline features."]}],
        },
        "formalizations": {
            "title": "Formalizations",
            "intro": "Exact mathematical definitions.",
            "items": [{"name": "Gate", "formula": "delta > 0", "parameters": "paired bootstrap", "interpretation": "blocks regressions"}],
        },
        "section_leads": {
            "D1_leaderboard": "What led the benchmark? See the leaderboard below.",
            "A0a_feature_guide": "This key is not a main table key and should warn.",
        },
    }
    with pytest.warns(UserWarning, match="Unknown section_leads key"):
        out = M.render_model_comparison_report(led, tmp_path / "rep", config=cfg, figures=False, label="HOOKS")
    md = out["md"].read_text(encoding="utf-8")
    html = out["html"].read_text(encoding="utf-8")
    app_md, app_html = out["appendix_md"].read_text(encoding="utf-8"), out["appendix_html"].read_text(encoding="utf-8")
    # BANNER always printed and custom banner appended (not replacing it)
    assert M.BANNER in md and extra_banner in md
    assert M.BANNER in html and extra_banner in html
    # Recommendation appears right after Summary and before the first question
    assert md.index("## Summary") < md.index("## Recommendation") < md.index("## Do the new models")
    assert html.index("<h2>Summary</h2>") < html.index("<h2>Recommendation</h2>") < html.index("<h2>Do the new models")
    # Narrative chapter, formalizations, and valid section lead rendered in the appendix
    assert "## How we got here" in app_md and "## Formalizations" in app_md and "What led the benchmark?" in app_md
    assert "<h2>How we got here</h2>" in app_html and "<h2>Formalizations</h2>" in app_html


def test_findings_number_check_covers_narrative_leads_and_recommendation(records, tmp_path):
    led = M.collect_results([f"R1={records / 'R1'}"])
    # Standard whole phrases pass in every checked field, including custom allowed_numbers
    ok_cfg = {
        "findings": ["30-day readmission with 95% CI at top 10% capacity."],
        "banner": "30-day readmission and 365-day lookback with top 5% and top 20% tiers.",
        "executive_narrative": ["Tracks 30-day readmission across 95% CI bounds (v99.1)."],
        "narrative_chapter": {"title": "Story", "sections": [{"heading": "A", "paragraphs": ["30-day readmission at top 10%."]}]},
        "formalizations": {
            "title": "Math",
            "intro": "30-day readmission formulation.",
            "items": [{"name": "Gate", "formula": "x", "parameters": "p", "interpretation": "Evaluates 30-day readmission (95% CI)."}],
        },
        "section_leads": {"D1_leaderboard": "30-day readmission overview over 365-day history."},
        "recommendation": {"title": "Rec", "paragraphs": ["Evaluate 30-day readmission at top 10%."]},
        "operational_notes": [{"scope": "Timing", "note": "Known at discharge for the 30-day outcome."}],
        "known_issues": [{"model": "R1/old", "what": "Used a 365-day lookback."}],
        "next_steps": ["Repeat the 30-day comparison."],
        "allowed_numbers": ["v99.1"],
    }
    M.render_model_comparison_report(led, tmp_path / "ok", config=ok_cfg, figures=False, strict_findings=True)

    # Bare "30" or bare "95%" are NOT exempted by "30-day" / "95% CI"
    with pytest.raises(ValueError, match="findings: 30"):
        M.render_model_comparison_report(led, tmp_path / "bare30", config={"findings": ["Flagged 30 stays."]}, figures=False, strict_findings=True)
    with pytest.raises(ValueError, match="findings: 95%"):
        M.render_model_comparison_report(led, tmp_path / "bare95", config={"findings": ["Reached 95% coverage."]}, figures=False, strict_findings=True)

    # An unbacked "AUROC 0.98765" fails in every checked field and names the section
    field_cases = [
        ("findings", {"findings": ["AUROC 0.98765."]}),
        ("banner", {"banner": "AUROC 0.98765."}),
        ("executive_narrative", {"executive_narrative": ["AUROC 0.98765."]}),
        ("narrative_chapter", {"narrative_chapter": {"title": "Story", "sections": [{"heading": "A", "paragraphs": ["AUROC 0.98765."]}]}}),
        ("formalizations.intro", {"formalizations": {"title": "Math", "intro": "AUROC 0.98765.", "items": []}}),
        ("formalizations.interpretation", {"formalizations": {"title": "Math", "items": [{"name": "G", "interpretation": "AUROC 0.98765."}]}}),
        ("section_leads.D1_leaderboard", {"section_leads": {"D1_leaderboard": "AUROC 0.98765."}}),
        ("recommendation", {"recommendation": {"title": "Rec", "paragraphs": ["AUROC 0.98765."]}}),
        ("operational_notes", {"operational_notes": [{"scope": "Timing", "note": "AUROC 0.98765."}]}),
        ("known_issues", {"known_issues": [{"model": "R1/old", "what": "AUROC 0.98765."}]}),
        ("next_steps", {"next_steps": ["AUROC 0.98765."]}),
        ("next_steps", {"next_steps": "AUROC 0.98765."}),
    ]
    for expected_section, bad_cfg in field_cases:
        with pytest.raises(ValueError) as exc_info:
            M.render_model_comparison_report(led, tmp_path / "bad", config=bad_cfg, figures=False, strict_findings=True)
        assert f"{expected_section}: 0.98765" in str(exc_info.value)


def test_differing_champion_auroc_appears_in_caveats(records, tmp_path):
    led = M.collect_results([f"R1={records / 'R1'}", f"R2={records / 'R2'}"])
    led.loc[led.index[0], "champion_auroc"] = 0.683
    led.loc[led.index[1], "champion_auroc"] = 0.713
    with pytest.warns(UserWarning, match="different champion_auroc values"):
        out = M.render_model_comparison_report(led, tmp_path / "cav", figures=False, label="CAV")
    md = out["md"].read_text(encoding="utf-8")
    caveats_block = md.split("## Caveats", 1)[1].split("## Status", 1)[0]
    assert "did not score the same in every run" in caveats_block and "0.683" in caveats_block and "0.713" in caveats_block


def test_different_champion_bundles_appear_in_caveats(records, tmp_path):
    led = M.collect_results([f"R1={records / 'R1'}", f"R2={records / 'R2'}"])
    recs = list(led.attrs["records"].values())
    for r in recs:
        r["champion_bundle"] = {"manifest_sha256": "a" * 64}
    out = M.render_model_comparison_report(led, tmp_path / "one", figures=False, label="ONE")
    assert "different champion bundles" not in out["md"].read_text(encoding="utf-8")
    recs[0]["champion_bundle"] = {"manifest_sha256": "b" * 64}
    with pytest.warns(UserWarning, match="different champion bundles"):
        out = M.render_model_comparison_report(led, tmp_path / "two", figures=False, label="TWO")
    caveats = out["md"].read_text(encoding="utf-8").split("## Caveats", 1)[1].split("## Status", 1)[0]
    assert "different champion bundles (aaaaaaaaaaaa, bbbbbbbbbbbb)" in caveats


def test_legends_of_the_curve_figures_sit_outside_the_axes(records, tmp_path, monkeypatch):
    figs = {}
    save = M._save_fig
    monkeypatch.setattr(M, "_save_fig", lambda fig, path: figs.setdefault(path.name.split("_")[0], fig) and save(fig, path))
    led = M.collect_results([f"R1={records / 'R1'}", f"R2={records / 'R2'}"])
    M.render_model_comparison_report(led, tmp_path / "legend", config=CONFIG)
    for key in ("F2", "F3", "F7"):
        ax = figs[key].axes[0]
        assert ax.get_legend().get_window_extent().x0 >= ax.get_window_extent().x1, key


def test_empty_d4_omitted_from_rendered_report_and_race_concepts_labeled(records, tmp_path):
    led = M.collect_results([f"R1={records / 'R1'}", f"R2={records / 'R2'}"])
    for rec in led.attrs["records"].values():
        rec["curves"]["subgroups"]["race_concept_id"] = {
            "groups": [
                {"group": "8527", "auroc": 0.72, "oe": 1.01, "auroc_champion": 0.71, "oe_champion": 1.03},
                {"group": "8516", "auroc": 0.71, "oe": 0.99, "auroc_champion": 0.70, "oe_champion": 1.00},
                {"group": "0", "auroc": 0.69, "oe": 1.05, "auroc_champion": 0.68, "oe_champion": 1.10},
            ],
            "hidden": 0,
        }
        rec["gate"].append({"check": "Worst race_concept_id group: observed / expected (8515; 95% CI 0.56-1.05)", "value": 0.77,
                            "threshold": "95% CI overlaps 0.8 to 1.25", "passed": True, "blocking": True})
    out = M.render_model_comparison_report(led, tmp_path / "nopairs", config={}, figures=False, label="NP")
    assert (out["tables"] / "D4_architecture_vs_inputs_NP.csv").exists()
    md = out["appendix_md"].read_text(encoding="utf-8")
    assert "## D4." not in md and "nothing for: D4" in md
    assert "White" in md and "Black or African American" in md and "Unknown / No matching concept" in md
    checks = pd.read_csv(out["tables"] / "D3_gate_detail_NP.csv")["Check"]  # the appendix shows only the checks that were not passed
    assert checks.str.contains("Worst race group: observed / expected (Asian;", regex=False).any() and not checks.str.contains("race_concept_id").any()


def test_f1_forest_filters_to_focus_when_many_models(records, tmp_path, monkeypatch):
    figs = {}
    save = M._save_fig
    monkeypatch.setattr(M, "_save_fig", lambda fig, path: figs.setdefault(path.name.split("_")[0], fig) and save(fig, path))
    led = M.collect_results([f"R1={records / 'R1'}", f"R2={records / 'R2'}"])
    extra = pd.concat([led] + [led.assign(model_id=led["model_id"] + f"_dup{i}") for i in range(10)], ignore_index=True)
    extra.attrs.update(led.attrs)
    M.render_model_comparison_report(extra, tmp_path / "many", config=CONFIG, label="MANY")
    ax = figs["F1"].axes[0]
    assert len(ax.get_yticklabels()) <= 40
    assert "selected models; full ledger in D1a" in ax.get_xlabel()


def test_failing_race_checks_are_labelled_and_other_groups_left_alone():
    both = "Worst race_concept_id group: AUROC drop (0); Worst sex group: AUROC drop (0); Worst race_concept_id group: observed / expected (8527.0; 95% CI 0.7-0.9)"
    assert M._format_gate_check(both) == ("Worst race group: AUROC drop (Unknown / No matching concept); Worst sex group: AUROC drop (0); "
                                          "Worst race group: observed / expected (White; 95% CI 0.7-0.9)")
    assert M._format_gate_check("") == "" and M._format_subgroup_group("sex", "8527") == "8527"


def test_lead_text_of_an_empty_table_is_not_called_an_unknown_key(records, tmp_path, recwarn):
    led = M.collect_results([f"R1={records / 'R1'}"])
    M.render_model_comparison_report(led, tmp_path / "r", figures=False, config={"section_leads": {"D4_architecture_vs_inputs": "Trees or networks?"}})
    assert not [w for w in recwarn if "section_leads" in str(w.message)]


def test_inputs_of_old_records_come_from_columns_and_model_name():
    ms = "manuscript features"
    assert M._infer_inputs("xgboost", {"extra_features": ["drg_missing", "proc_grp_3"]}) == [ms, "encounter fields", "procedure groups"]
    assert M._infer_inputs("xgboost", {}) == [ms] and M._infer_inputs("xgboost", {"extra_features": 39}) == [ms, "extra inputs (not recorded)"]
    assert M._infer_inputs("blend_fused", {}) == [ms, "intra-stay tokens", "prior-visit history"]
    assert M._infer_inputs("v3_bundle", {}) == [ms, "extra inputs (not recorded)", "intra-stay tokens"]


def test_registered_bundle_corrects_inferred_inputs_and_the_study_feature_ceiling(records, registry_dir, tmp_path):
    root = tmp_path / "registry"
    shutil.copytree(registry_dir, root)
    feats = [{"name": "f0"}, {"name": "payer_medicare", "source": "extra"}, {"name": "proc_grp_1", "source": "extra"}]
    (root / "models" / "blend-v2" / "feature_spec.json").write_text(json.dumps({"features": feats}))
    reg = M.registry_summary(root)
    want = "manuscript features; encounter fields; procedure groups; intra-stay tokens"
    assert reg.set_index("registry_id").loc["blend-v2", "inputs_at_scoring"] == want
    led = M.collect_results([f"R2={records / 'R2'}"])
    i = led.index[led["model_id"] == "R2/blend_seq"][0]
    led.loc[i, ["inputs", "inferred"]] = ["manuscript features", "inputs"]
    out = M._apply_registry(led, reg, {"R2/blend_seq": "blend-v2"})
    assert out.loc[i, "inputs"] == want and led.loc[i, "inputs"] == "manuscript features"
    assert M.comparison_facts(led)["progression"]["base_blend_max_auroc"] is not None  # the mislabelled blend counted as study features only
    prog = M.comparison_facts(out)["progression"]
    assert prog["base_blend_max_auroc"] is None and prog["expanded_blend_max_auroc"] is not None


def test_curve_figures_draw_at_most_four_models_and_the_comparator(records, tmp_path, monkeypatch):
    figs = {}
    save = M._save_fig
    monkeypatch.setattr(M, "_save_fig", lambda fig, path: figs.setdefault(path.name.split("_")[0], fig) and save(fig, path))
    led = M.collect_results([f"R1={records / 'R1'}", f"R2={records / 'R2'}"])
    M.render_model_comparison_report(led, tmp_path / "few", config={"headline_models": list(led["model_id"])})
    lines = [ln for ln in figs["F2"].axes[0].lines if not ln.get_label().startswith("_")]
    assert len(lines) == 5 and len({ln.get_color() for ln in lines}) == 5
    for key in ("F1", "F6"):  # the legend is under the axes, not on the points
        ax = figs[key].axes[0]
        assert ax.get_legend() is None or ax.get_legend().get_window_extent().y1 <= ax.get_window_extent().y0, key


def test_one_sided_intervals_say_which_bound():
    assert M._ci(0.012, 0.009, None) == "0.012 (lower bound 0.009)" and M._ci(0.012, 0.009, 0.02) == "0.012 (0.009 to 0.020)" and M._ci(0.012, None, None) == "0.012"


@pytest.mark.parametrize("model, name, known", [("ablation_nodrg_trees_451f/xgboost", None, True), ("D16_discharge/tabm", None, True), ("D08_main/tabm", None, False),
                                                ("D08_main/tabm", "TabM (450f, Discharge-Only)", True), ("trees_ef464/xgboost", "XGBoost (464f, +DRG)", False)])
def test_a_model_counts_as_known_at_discharge_only_if_it_says_so(model, name, known):
    assert M._fitted_without_billing_codes(model, name) is known


def _text(blocks):
    return "\n".join(str(b) if not isinstance(b[1], pd.DataFrame) else b[1].to_csv(index=False) for b in blocks)


def test_information_table_separates_scores_known_at_discharge_from_billing_codes(records):
    led = M.collect_results([f"R1={records / 'R1'}", f"R2={records / 'R2'}"])
    tree = led[led["model_id"] == "R1/xgboost"].iloc[0].copy()
    extra = {"family": "trees_extra_inputs", "inputs": "manuscript features; encounter fields; procedure groups"}
    rows = []
    for mid, auroc in (("Z_ef464/xgboost", 0.725), ("Z_nodrg/xgboost", 0.723)):
        r = tree.copy()
        r["model_id"], r["run"], r["auroc"], r["family"], r["inputs"] = mid, mid.split("/")[0], auroc, extra["family"], extra["inputs"]
        rows.append(r)
    base = led.assign(auroc=led["auroc"].where(led["model_id"] != "R1/xgboost", 0.717))
    base = base[~base["model_id"].isin(["R2/study_xgb"])]
    empty = {k: pd.DataFrame(columns=c) for k, c in {"D4": ["Model"], "D8": ["Share flagged", "PPV", "Model"], "D13": ["Model"]}.items()}

    def body(ledger):
        return _text(M._question_sections(M.comparison_facts(ledger), ledger, {}, ["R1/xgboost"], empty, {}, None, {}, {}))

    both = body(pd.concat([base, pd.DataFrame(rows)], ignore_index=True))
    assert "known at discharge changes their best AUROC by +0.006 (+0.008 if billing codes are allowed)" in both
    assert '"+ encounter fields and procedure groups, known at discharge",0.723' in both and "DRG),0.725" in both.replace('"', "")
    drg = body(pd.concat([base, pd.DataFrame(rows[:1])], ignore_index=True))
    assert "which can include billing codes, changes their best AUROC by +0.008" in drg and "known at discharge" not in drg and "no model in this report is named" in drg
    assert "DRG" not in body(base)


def test_importance_of_another_model_is_not_passed_off_as_the_best_one(records):
    led = M.collect_results([f"R1={records / 'R1'}"])
    d13 = pd.DataFrame({"Model": ["R1/mlp"] * 2, "Method": ["permutation"] * 2, "Feature group": ["labs", "stay"], "_drop": [0.03, 0.01]})
    tables = {"D4": pd.DataFrame(), "D8": pd.DataFrame(columns=["Share flagged", "PPV", "Model"]), "D13": d13}
    facts = M.comparison_facts(led, config={"primary_comparisons": ["R1/seq"]})
    body = lambda t: _text(M._question_sections(facts, led, {}, ["R1/seq", "R1/mlp"], {**tables, "D13": t}, {}, None, {}, {}))
    assert "No such analysis was recorded for R1/seq. R1/mlp loses most when these are scrambled: labs, stay." in body(d13)
    assert "No such analysis" not in body(d13.assign(Model="R1/seq"))


def _many(records, label="R1"):
    """More than 20 rows: R1 counts as fitted for this report, the rest as stored results."""
    led = M.collect_results([f"R1={records / 'R1'}", f"R2={records / 'R2'}"])
    more = pd.concat([led] + [led.assign(model_id=led["model_id"] + f"_dup{i}", run="OLD") for i in range(4)], ignore_index=True)
    more.attrs.update(led.attrs)
    return more


def test_report_says_what_a_result_is_and_which_were_fitted_for_it(records, tmp_path):
    out = M.render_model_comparison_report(_many(records), tmp_path / "prov", config=CONFIG, label="R1")
    md = out["md"].read_text(encoding="utf-8")
    assert "30 results were judged on one hold-out: 3 were fitted for this report and 27 are stored results" in md
    assert "Naming them does not undo earlier use of the same hold-out" in md and "are confirmatory" not in md
    assert "of 30 results, selected: named in advance" in md  # the caption of F1, not only its axis
    head = md.split("## Do the new models")[0]
    assert "| Fitted |" in head and "| earlier |" in head
    facts = json.loads(out["facts"].read_text(encoding="utf-8"))
    assert (facts["n_this_run"], facts["n_models"]) == (3, 30)
    assert M._in_this_run(pd.DataFrame({"run": ["C53", "C531", "C531_x", "C5312"]}), "C531").tolist() == [False, True, True, False]
    assert not M._in_this_run(pd.DataFrame({"run": ["C531", None]}), "").any()


def test_short_report_holds_net_benefit_and_the_rule_for_hidden_groups(records, tmp_path):
    led = M.collect_results([f"R1={records / 'R1'}", f"R2={records / 'R2'}"])
    md = M.render_model_comparison_report(led, tmp_path / "nb", config=CONFIG, label="NB")["md"].read_text(encoding="utf-8")
    block = md.split("## Is that worth acting on?", 1)[1].split("## ", 1)[0]
    x = led.attrs["records"]["R2/blend_seq"]["curves"]["net_benefit_delta"]["rows"][0]
    assert f"{1000 * x['delta']:+.1f} at a threshold of 10% ({1000 * x['delta_lo']:.1f} to {1000 * x['delta_hi']:.1f})" in block
    assert "does not show that a change of model pays off" in block and "Comparator net benefit" in block
    assert "at least 30 readmissions and 30 stays without one; groups not shown: 1 for race" in md
    assert "Fitted |" not in md.split("## Do the new models")[0]  # no run carries the label, so nothing is claimed


def test_left_out_sites_are_named_in_words_and_poor_calibration_is_said(records, tmp_path):
    led = M.collect_results([f"R1={records / 'R1'}", f"R2={records / 'R2'}"])
    rows = [{"model": m, "mean_auroc": 0.7, "worst_auroc": 0.66, "oe_range": oe}
            for m, oe in (("champion_config", [0.94, 1.44]), ("xgboost", [0.9, 1.1]), ("champion_saw_site", [0.5, 2.0]))]
    md = M.render_model_comparison_report(led, tmp_path / "loso", config={**CONFIG, "loso": rows}, label="L", figures=False)["md"].read_text(encoding="utf-8")
    assert "for 1 of 2 models (Comparator's settings, refitted without the site)" in md
    assert "Comparator itself, fitted with the site (for reference)" in md and "champion_saw_site" not in md
    fine = M.render_model_comparison_report(led, tmp_path / "ok", config={**CONFIG, "loso": rows[1:]}, label="K", figures=False)["md"].read_text(encoding="utf-8")
    assert "left the range" not in fine


def test_billing_codes_are_marked_on_the_first_page(records):
    led = M.collect_results([f"R1={records / 'R1'}"])
    led["inputs"] = "manuscript features; encounter fields"
    led["gate_passed"] = led["model_id"] == "R1/seq"
    facts = M.comparison_facts(led, config={"primary_comparisons": ["R1/mlp"]})
    names = {"R1/mlp": "MLP (Discharge-Only)", "R1/seq": "Seq"}
    t = M._headline_table(led, ["R1/mlp", "R1/seq"], {}, facts, names).set_index("Model")["Information used"]
    assert "DRG" not in t["MLP (Discharge-Only)"] and "may include the DRG" in t["Seq"]
    assert "may use billing codes (DRG)" in M._summary_bullets(facts, led, names, names)[-1]


def test_caveats_count_the_rows_and_other_package_versions_warn(records, tmp_path):
    led = M.collect_results([f"R1={records / 'R1'}", f"R2={records / 'R2'}"])
    led.loc[led.index[:2], "inferred"] = "family, inputs"
    led.loc[led.index[:2], ["auroc_lo95", "auroc_delta_hi95", "platform"]] = None
    with pytest.warns(UserWarning, match=r"name other package versions.*0\.0\.7"):
        out = M.render_model_comparison_report(led, tmp_path / "cav", config={"recommendation": {"paragraphs": ["The 0.0.7 re-run."]}, "allowed_numbers": ["0.0.7"]},
                                               label="CV", figures=False)
    md = out["md"].read_text(encoding="utf-8")
    assert "model family (2), inputs (2)" in md and "Not recorded: AUROC interval (2), upper bound of the gain (2), device (2)" in md
    assert "Search budget: 2 trials per tuned network" in md
    assert M._other_versions(["0.53.1 and 0.53.0, AUROC 0.713, 2021-08-01, 1.2.3.4"], "0.53.1") == ["0.53.0"]
