"""Registry: write lock, research status, and the risks of made-up rows stored at registration."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "python"))

from omop_etl import registry as R  # noqa: E402
from omop_etl.cli import main as cli  # noqa: E402
from omop_etl.model_bundle import load_model_bundle, sha256_file, write_model_bundle  # noqa: E402

SPEC = {"features": [{"name": "a", "dtype": "float", "impute": 0.0}, {"name": "b", "dtype": "float", "impute": 0.0}]}
READY = {"fit": "all stays", "known_at": {"study features": "discharge"}}


def _bundle(path, coef=(1.0, 0.5), record=None):
    write_model_bundle(path, name="demo", version="1", feature_spec=SPEC,
                       components=[{"kind": "logistic", "filename": "glm.json", "content": {"intercept": -2.0, "coef": list(coef)}}])
    if record is not None:
        m = path / "manifest.json"
        m.write_text(json.dumps({**json.loads(m.read_text()), "record": record}))
    return path


def test_a_research_model_is_never_promoted(tmp_path, capsys):
    reg = tmp_path / "reg"
    R.register(reg, _bundle(tmp_path / "a"), model_id="a", by="k", status="research")
    for kw in ({}, {"force": True}, {"evidence": {"passed": True}}):  # also not as the first champion of an empty registry
        with pytest.raises(R.RegistryError, match="research model"):
            R.promote(reg, "a", by="k", reason="r", **kw)
    assert R.champion(reg) is None
    with pytest.raises(ValueError, match="status"):
        R.register(reg, tmp_path / "a", model_id="b", by="k", status="champion")
    assert cli(["registry", "promote", "--registry", str(reg), "--id", "a", "--by", "k", "--reason", "r", "--force"]) == 2


@pytest.mark.parametrize("record, reason", [
    (None, "does not record"),
    ({"fit": "admitted before 2021-08-01", "known_at": {"study features": "discharge"}}, "not on all stays"),
    ({"fit": "all stays", "known_at": {"study features": "discharge", "encounter fields": "billing"}}, "encounter fields"),
])
def test_nominate_refuses_a_model_that_does_not_qualify(tmp_path, record, reason):
    reg = tmp_path / "reg"
    b = _bundle(tmp_path / "a", record=record)
    R.register(reg, b, model_id="a", by="k", status="research")
    with pytest.raises(R.RegistryError, match=reason):
        R.nominate(reg, "a", by="k", reason="try")
    if record:  # registering it as a challenger is no way around the rule
        with pytest.raises(R.RegistryError, match=reason):
            R.register(reg, b, model_id="a2", by="k")
        assert not (reg / "models" / "a2").exists() and not list((reg / "models").glob(".incoming*"))


def test_nominate_then_promote_is_logged(tmp_path):
    reg = str(tmp_path / "reg")
    b = str(_bundle(tmp_path / "a", record=READY))
    assert cli(["registry", "register", "--registry", reg, "--bundle", b, "--id", "a", "--by", "k", "--status", "research"]) == 0
    assert cli(["registry", "nominate", "--registry", reg, "--id", "a", "--by", "k", "--reason", "good on new stays"]) == 0
    assert cli(["registry", "nominate", "--registry", reg, "--id", "a", "--by", "k", "--reason", "again"]) == 2
    R.promote(reg, "a", by="k", reason="first")
    assert [e["action"] for e in R.load_registry(reg)["events"]] == ["register", "nominate", "promote"]


def test_two_processes_register_at_once_and_no_entry_is_lost(tmp_path):
    reg = tmp_path / "reg"
    _bundle(tmp_path / "b")
    code = ("import sys; sys.path.insert(0, sys.argv[1]); from omop_etl import registry as R\n"
            "for i in range(8): R.register(sys.argv[2], sys.argv[3], model_id=f'{sys.argv[4]}{i}', by='k')")
    ps = [subprocess.Popen([sys.executable, "-c", code, str(ROOT / "python"), str(reg), str(tmp_path / "b"), w]) for w in ("x", "y")]
    assert [p.wait(timeout=120) for p in ps] == [0, 0]
    r = R.load_registry(reg)
    assert set(r["models"]) == {f"{w}{i}" for w in "xy" for i in range(8)} and len(r["events"]) == 16


def test_a_held_lock_is_waited_for_and_then_named(tmp_path, monkeypatch):
    reg = tmp_path / "reg"
    monkeypatch.setattr(R, "LOCK_TIMEOUT", 0.2)
    with R._locked(reg):
        with pytest.raises(R.RegistryError, match="another process"):
            R.register(reg, _bundle(tmp_path / "b"), model_id="a", by="k")
    R.register(reg, tmp_path / "b", model_id="a", by="k")  # released


def test_stored_risks_catch_a_model_that_scores_differently(tmp_path):
    reg = tmp_path / "reg"
    rec = R.register(reg, _bundle(tmp_path / "b"), model_id="a", by="k")
    assert len(rec["probe_scores"]) == 64 and R.load_registered(reg, "a")[1] == "files and risks"
    assert R.verify(reg)["check"].tolist() == ["files and risks"]
    f = reg / "registry.json"
    r = json.loads(f.read_text())
    r["models"]["a"]["probe_scores"][3] += 0.01
    f.write_text(json.dumps(r))
    with pytest.raises(R.RegistryError, match="differ by up to 0.01"):
        R.load_registered(reg, "a")
    assert not R.verify(reg)["ok"].any()


def test_an_earlier_registry_opens_and_a_later_one_is_refused(tmp_path):
    reg = tmp_path / "reg"
    R.register(reg, _bundle(tmp_path / "b"), model_id="a", by="k")
    f = reg / "registry.json"
    r = json.loads(f.read_text())
    del r["models"]["a"]["probe_scores"]
    f.write_text(json.dumps({**r, "schema": 1}))
    assert R.load_registered(reg, "a")[1] == "files only" and R.verify(reg)["ok"].all()
    R.promote(reg, "a", by="k", reason="first")
    assert json.loads(f.read_text())["schema"] == 2
    f.write_text(json.dumps({**r, "schema": 99}))
    with pytest.raises(R.RegistryError, match="Update omop-duck-db"):
        R.load_registry(reg)


def test_a_model_that_reads_daily_events_gets_made_up_events(tmp_path):
    torch = pytest.importorskip("torch")
    if not hasattr(getattr(torch, "jit", None), "load"):
        pytest.skip("this PyTorch has no TorchScript")

    class Net(torch.nn.Module):
        def forward(self, x: torch.Tensor, t: torch.Tensor) -> torch.Tensor:
            return torch.sigmoid(x[:, 0] + (t != 3).to(torch.float64).mean(2).mean(1))

    net, voc = tmp_path / "net.ts", tmp_path / "v.json"
    torch.jit.script(Net()).save(str(net))
    voc.write_text(json.dumps({"tokens": [f"t{i}" for i in range(20)]}))
    write_model_bundle(tmp_path / "b", name="s", version="1", feature_spec=SPEC, extra_files=[{"file": str(voc), "filename": "v.json"}],
                       components=[{"kind": "torchscript", "file": str(net), "filename": "net.ts", "input": "dense_tokens", "token_shape": [4, 5],
                                    "vocabulary": "v.json"}])
    fp = R.bundle_fingerprint(tmp_path / "b")
    assert len(set(fp["probe_scores"])) > 32
    assert R.verify_copy(tmp_path / "b", fp)["check"] == "files and risks"
    assert R.verify_copy(tmp_path / "b", {**fp, "probe_scores": None})["check"] == "files only"  # a fingerprint of an earlier version
    tok = load_model_bundle(tmp_path / "b").made_up_inputs(10)["stay_tokens"]
    assert tok.shape == (10, 4, 5) and (tok[0] == 3).all() and tok.max() < 20
    assert sha256_file(tmp_path / "b" / "manifest.json") == fp["manifest_sha256"]
