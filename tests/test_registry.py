"""Champion-challenger registry (deep-model plan, work item 3): register, gate, promote, rollback, verify, CLI."""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "python"))

from omop_etl import registry as R  # noqa: E402
from omop_etl.cli import main as cli  # noqa: E402
from omop_etl.model_bundle import BundleIntegrityError, write_model_bundle  # noqa: E402

SPEC = {"features": [{"name": "a", "dtype": "float", "impute": 0.0}, {"name": "b", "dtype": "float", "impute": 0.0}]}


def _bundle(path, coef, version="1"):
    return write_model_bundle(path, name="demo", version=version, feature_spec=SPEC,
                              components=[{"kind": "logistic", "filename": "glm.json", "content": {"intercept": -2.0, "coef": coef}}])


def _data(n=6000, seed=0):
    rng = np.random.default_rng(seed)
    x = rng.normal(size=(n, 2))
    lin = -2.2 + 1.0 * x[:, 0] + 0.8 * x[:, 1]
    y = (rng.random(n) < 1 / (1 + np.exp(-lin))).astype(int)
    weak = 1 / (1 + np.exp(-(-2.2 + 1.0 * x[:, 0])))          # champion ignores b
    strong = 1 / (1 + np.exp(-lin))                             # challenger is the true model
    sites = np.array(list("ABCDE"))[np.arange(n) % 5]
    sex = np.where(rng.random(n) < 0.5, "F", "M")
    return y, weak, strong, sites, sex


def test_gate_passes_a_better_calibrated_model_and_blocks_a_worse_one():
    y, weak, strong, sites, sex = _data()
    good = R.check_promotion(y, weak, strong, sites=sites, subgroups={"sex": sex}, criteria={"n_boot": 200})
    assert good["passed"], good["checks"]
    names = good["checks"]["check"].tolist()
    assert any(n.startswith("Worst site") for n in names) and any(n.startswith("Worst sex group") for n in names)
    bad = R.check_promotion(y, strong, weak, criteria={"n_boot": 200})
    assert not bad["passed"]
    assert not bad["checks"].set_index("check").loc["AUROC gain, lower 95% bound", "passed"]
    # aggregate only: one row per check, no per-row output
    assert len(good["checks"]) <= 10


def test_small_groups_are_not_judged():
    y, weak, strong, sites, _ = _data(n=400)
    res = R.check_promotion(y, weak, strong, sites=sites, criteria={"n_boot": 50, "min_group_events": 1000})
    row = res["checks"][res["checks"]["check"].str.startswith("Worst site")].iloc[0]
    assert row["passed"] is None


def test_register_promote_rollback_and_audit_log(tmp_path):
    reg = tmp_path / "reg"
    R.register(reg, _bundle(tmp_path / "v1", [1.0, 0.0]), model_id="xgb-c370", by="kyle", reason="C370 champion v1")
    R.register(reg, _bundle(tmp_path / "v2", [1.0, 0.8], "2"), model_id="mlp-1", by="kyle")
    assert set(R.list_models(reg)["status"]) == {"challenger"}
    R.promote(reg, "xgb-c370", by="kyle", reason="first champion")       # first champion needs no evidence
    with pytest.raises(R.RegistryError, match="passing check_promotion"):
        R.promote(reg, "mlp-1", by="kyle", reason="looks better")
    y, weak, strong, *_ = _data()
    ev = R.check_promotion(y, weak, strong, criteria={"n_boot": 200})
    R.promote(reg, "mlp-1", by="kyle", reason="passed the gate", evidence=ev)
    st = R.list_models(reg).set_index("model")["status"]
    assert st["mlp-1"] == "champion" and st["xgb-c370"] == "retired" and R.champion(reg) == "mlp-1"
    R.rollback(reg, by="kyle", reason="shadow drift")
    assert R.champion(reg) == "xgb-c370" and R.list_models(reg).set_index("model")["status"]["mlp-1"] == "retired"
    log = R.load_registry(reg)["events"]
    assert [e["action"] for e in log] == ["register", "register", "promote", "promote", "rollback"]
    assert log[3]["evidence"] and log[3]["previous"] == "xgb-c370"
    with pytest.raises(R.RegistryError, match="already registered"):
        R.register(reg, tmp_path / "v1", model_id="mlp-1", by="kyle")


def test_force_needs_a_reason_and_is_logged(tmp_path):
    reg = tmp_path / "reg"
    R.register(reg, _bundle(tmp_path / "v1", [1.0, 0.0]), model_id="a", by="k")
    R.register(reg, _bundle(tmp_path / "v2", [1.0, 0.5]), model_id="b", by="k")
    R.promote(reg, "a", by="k", reason="first")
    with pytest.raises(R.RegistryError, match="needs a reason"):
        R.promote(reg, "b", by="k", reason=" ", force=True)
    R.promote(reg, "b", by="k", reason="study team override", force=True)
    assert R.load_registry(reg)["events"][-1]["forced"] is True


def test_tampering_is_caught(tmp_path):
    reg = tmp_path / "reg"
    R.register(reg, _bundle(tmp_path / "v1", [1.0, 0.0]), model_id="a", by="k")
    assert R.verify(reg)["ok"].all()
    glm = reg / "models" / "a" / "glm.json"
    glm.write_text(glm.read_text().replace("-2.0", "-1.0"))
    rep = R.verify(reg)
    assert not rep["ok"].any() and "SHA-256" in rep["error"].iloc[0]
    with pytest.raises(BundleIntegrityError):
        R.promote(reg, "a", by="k", reason="first")
    bad = tmp_path / "bad"
    _bundle(bad, [1.0, 0.0])
    (bad / "blend.json").write_text("{}")
    with pytest.raises(BundleIntegrityError):
        R.register(reg, bad, model_id="c", by="k")


def test_cli_round_trip(tmp_path, capsys):
    reg = str(tmp_path / "reg")
    _bundle(tmp_path / "v1", [1.0, 0.0]); _bundle(tmp_path / "v2", [1.0, 0.8])
    assert cli(["registry", "register", "--registry", reg, "--bundle", str(tmp_path / "v1"), "--id", "a", "--by", "k"]) == 0
    assert cli(["registry", "register", "--registry", reg, "--bundle", str(tmp_path / "v2"), "--id", "b", "--by", "k"]) == 0
    assert cli(["registry", "promote", "--registry", reg, "--id", "a", "--by", "k", "--reason", "first"]) == 0
    y, weak, strong, sites, _ = _data()
    scores = tmp_path / "s.csv"
    pd.DataFrame({"outcome": y, "p_champion": weak, "p_challenger": strong, "site": sites}).to_csv(scores, index=False)
    crit = tmp_path / "c.json"; crit.write_text(json.dumps({"n_boot": 100}))
    ev = tmp_path / "ev.json"
    assert cli(["registry", "check", "--scores", str(scores), "--site-col", "site", "--criteria", str(crit), "--out", str(ev)]) == 0
    assert json.loads(ev.read_text())["passed"] is True
    assert cli(["registry", "promote", "--registry", reg, "--id", "b", "--by", "k", "--reason", "gate", "--evidence", str(ev)]) == 0
    assert cli(["registry", "verify", "--registry", reg]) == 0
    assert cli(["registry", "rollback", "--registry", reg, "--by", "k", "--reason", "r"]) == 0
    capsys.readouterr()
    assert cli(["registry", "list", "--registry", reg]) == 0
    assert "champion" in capsys.readouterr().out


def test_gate_calibration_group_oe_and_drift_checks():
    """0.49.0: expected calibration error, worst-group O/E, and drift (reported; blocking only on request)."""
    y, weak, strong, sites, sex = _data()
    ok = R.check_promotion(y, weak, strong, sites=sites, subgroups={"sex": sex}, criteria={"n_boot": 100})
    names = list(ok["checks"]["check"])
    assert any(n.startswith("Expected calibration error") for n in names)
    assert any(n.startswith("Worst site: observed / expected") for n in names)
    assert any(n.startswith("Worst sex group: observed / expected") for n in names)
    assert ok["passed"] and "blocking" in ok["checks"].columns
    # a challenger that is well ranked but 1.6x too high at one site fails the group O/E check (overall O/E may still pass)
    shifted = strong.copy()
    shifted[sites == "C"] = np.clip(shifted[sites == "C"] * 1.6, 0, 0.99)
    bad = R.check_promotion(y, weak, shifted, sites=sites, criteria={"n_boot": 100})
    row = bad["checks"][bad["checks"]["check"].str.startswith("Worst site: observed / expected")].iloc[0]
    assert row["passed"] is False or row["passed"] == False  # noqa: E712
    assert "(C;" in row["check"] and "champion" in row["check"] and not bad["passed"]
    # a small group whose point O/E is outside the band but whose interval overlaps it does not block (noise, not miscalibration)
    rng = np.random.default_rng(7)
    n = 4000
    p = np.full(n, 0.1)
    yy = (rng.random(n) < p).astype(int)
    grp = np.where(np.arange(n) < 300, "small", "big")
    yy[:300] = 0
    yy[:22] = 1                          # 22 events where 30 are expected: O/E 0.73, interval ~0.48-1.11
    small = R.check_promotion(yy, p, p, subgroups={"g": grp}, criteria={"n_boot": 50, "min_group_events": 10})
    r = small["checks"][small["checks"]["check"].str.startswith("Worst g group: observed / expected")].iloc[0]
    assert "(small;" in r["check"] and r["value"] < 0.8 and r["passed"] == True  # noqa: E712
    # drift: scores and features of a reference period vs the judged stays
    rng = np.random.default_rng(1)
    ref = pd.DataFrame({"a": rng.normal(size=3000), "b": rng.normal(size=3000)})
    cur = pd.DataFrame({"a": rng.normal(loc=1.0, size=len(y)), "b": np.where(rng.random(len(y)) < 0.3, np.nan, rng.normal(size=len(y)))})
    fd = R.feature_drift(ref, cur)
    assert list(fd["feature"]) == ["a", "b"] and fd.set_index("feature").loc["a", "psi"] > 0.25
    assert fd.set_index("feature").loc["b", "missing_delta"] == pytest.approx(0.3, abs=0.03)
    rep = R.check_promotion(y, weak, strong, criteria={"n_boot": 100}, reference_scores=strong[:3000] * 0.5, feature_frames=(ref, cur))
    drift = rep["checks"][rep["checks"]["check"].str.contains("drift")]
    assert len(drift) == 3 and not drift["blocking"].any() and (drift["passed"] == False).all()  # noqa: E712
    assert "(a)" in drift.iloc[1]["check"] and rep["passed"]  # reported, not blocking
    blocked = R.check_promotion(y, weak, strong, criteria={"n_boot": 100, "drift_blocks": True}, feature_frames=(ref, cur))
    assert not blocked["passed"]


def test_a_copied_bundle_is_checked_by_files_and_by_risks(tmp_path, capsys):
    src, copy, refit = tmp_path / "src", tmp_path / "copy", tmp_path / "refit"
    _bundle(src, [1.0, 0.8])
    shutil.copytree(src, copy)
    _bundle(refit, [1.01, 0.8])
    fp = tmp_path / "fp.json"
    assert cli(["registry", "fingerprint", "--bundle", str(src), "--out", str(fp)]) == 0
    assert cli(["registry", "verify-copy", "--bundle", str(copy), "--expect", str(fp)]) == 0
    assert "files and risks" in capsys.readouterr().out
    want = json.loads(fp.read_text())
    assert R.verify_copy(copy, want["manifest_sha256"][:12])["check"] == "files only"
    # a second fit of the same recipe is another bundle
    assert cli(["registry", "verify-copy", "--bundle", str(refit), "--expect", str(fp)]) == 1
    assert "another model" in capsys.readouterr().err
    # the right files, but other risks on this machine
    want["probe_scores"][0] += 1e-3
    with pytest.raises(R.RegistryError, match="risks differ by up to 0.001"):
        R.verify_copy(copy, want)
    with pytest.raises(R.RegistryError, match="neither a fingerprint file nor"):
        R.verify_copy(copy, "no-such-file.json")
    # a damaged copy
    (copy / "glm.json").write_text("{}")
    assert cli(["registry", "verify-copy", "--bundle", str(copy), "--expect", str(fp)]) == 1


def test_xgboost_file_scores_the_same_whatever_way_its_starting_value_is_written(tmp_path, monkeypatch):
    """XGBoost before 3.1 reads the list spelling of 3.1 and later as 0.5, without an error."""
    xgb = pytest.importorskip("xgboost")
    from omop_etl.model_bundle import load_xgboost_model

    rng = np.random.default_rng(0)
    x = rng.normal(size=(400, 3))
    y = (rng.random(400) < 0.2).astype(int)
    fit = xgb.train({"objective": "binary:logistic", "max_depth": 2, "base_score": 0.2}, xgb.DMatrix(x, label=y), num_boost_round=5)
    fit.save_model(str(tmp_path / "m.json"))
    want = fit.predict(xgb.DMatrix(x))
    model = json.loads((tmp_path / "m.json").read_text())
    param = model["learner"]["learner_model_param"]
    value = param["base_score"].strip("[]")
    for name, text in (("list", f"[{value}]"), ("plain", value)):
        param["base_score"] = text
        (tmp_path / f"{name}.json").write_text(json.dumps(model))
        assert np.allclose(load_xgboost_model(tmp_path / f"{name}.json").predict(xgb.DMatrix(x)), want, atol=1e-7), name

    class OldBooster(xgb.Booster):
        """Reads the list spelling as 0.5, as XGBoost 2.1.1 does."""

        def load_model(self, src):
            text = Path(src).read_text() if isinstance(src, str) else bytes(src).decode()
            m = json.loads(text)
            if m["learner"]["learner_model_param"]["base_score"].startswith("["):
                m["learner"]["learner_model_param"]["base_score"] = "5E-1"
            super().load_model(bytearray(json.dumps(m), "utf-8"))

    monkeypatch.setattr(xgb, "Booster", OldBooster)
    wrong = OldBooster()
    wrong.load_model(str(tmp_path / "list.json"))
    assert np.abs(wrong.predict(xgb.DMatrix(x)) - want).max() > 0.05
    assert np.allclose(load_xgboost_model(tmp_path / "list.json").predict(xgb.DMatrix(x)), want, atol=1e-7)
