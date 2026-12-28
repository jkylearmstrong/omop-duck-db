"""Every saved model carries its labels; the registry and the server pick models by them."""

from __future__ import annotations

import http.client
import json
import sys
import threading
from collections import Counter
from pathlib import Path

import pandas as pd
import pytest

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parent.parent / "python")]
for _m in ("torch", "onnx", "onnxscript", "onnxruntime", "xgboost", "sklearn", "pyarrow", "scipy"):
    pytest.importorskip(_m)

from all_models_run import saved_run  # noqa: E402
from omop_etl import cli  # noqa: E402
from omop_etl import model_labels as ML  # noqa: E402
from omop_etl import model_server as S  # noqa: E402
from omop_etl import registry as R  # noqa: E402
from omop_etl.model_bundle import load_model_bundle  # noqa: E402

TOKEN = "t" * 40
LINEAR = {"T1-study-study_lr", "T1-federated-federated_lr"}
TREE = {"T1-study-study_rf", "T1-study-study_hgb", "T1-study-study_xgb", "T1-main-xgboost"}


@pytest.fixture(scope="module")
def reg(tmp_path_factory):
    """The 28 models of a run, and one from before the labels."""
    run, root = saved_run(), tmp_path_factory.mktemp("labels")
    R.register_run(root, run.models, by="t", expect=28)
    R.register(root, run.root / "champion", model_id="old", by="t")
    return run, root


def test_all_28_models_are_labelled(reg):
    _, root = reg
    t = R.list_models(root).set_index("model").drop("old")
    assert Counter(t["family"]) == {"blend": 10, "network": 7, "sequence": 5, "tree": 4, "linear": 2}
    assert set(t.index[t["family"] == "linear"]) == LINEAR and set(t.index[t["family"] == "tree"]) == TREE
    assert set(t.index[t["track"] == "traditional"]) == {k for k in t.index if "-study_" in k} and len(t[t["track"] == "traditional"]) == 4
    assert set(t.index[t["training"] == "federated"]) == {k for k in t.index if k.startswith("T1-federated-")}
    assert set(t["run"]) == {"T1"} and set(t["available_at"]) == {"discharge"}
    assert t.loc["T1-sequence96-fused", "inputs"] == "study features, daily events, earlier visits"


def test_labels_and_origin_are_sealed_in_the_file(reg):
    run, root = reg
    recs = {k: load_model_bundle(root / "models" / k).record for k in R.load_registry(root)["models"] if k != "old"}
    origins = [r["origin"] for r in recs.values()]
    assert all({"run", "package_version", "commit", "cutoff", "data_sha256"} <= set(o) and len(o["data_sha256"]) == 64 for o in origins)
    blend = recs["T1-sequence96-blend_all"]["labels"]["members"]
    assert abs(sum(m["weight"] for m in blend) - 1) < 1e-12 and {m["family"] for m in blend} <= set(ML.FAMILIES)
    with pytest.raises(R.RegistryError, match="labels in its file"):
        R.set_labels(root, "T1-main-seq", by="t", reason="r", labels={k: recs["T1-main-seq"]["labels"][k] for k in ("family", "method", "training", "inputs", "available_at")})


def test_the_data_hash_changes_with_the_data():
    X, y = pd.DataFrame({"a": [1.0, 2.0], "b": [0, 1]}), [0, 1]
    h = lambda X, y: ML.run_origin("r", "c", X, y)["data_sha256"]  # noqa: E731
    assert h(X, y) == h(X.set_index(pd.Index([5, 6])), y)
    assert len({h(X, y), h(X, [1, 1]), h(X.rename(columns={"a": "c"}), y), h(X.assign(a=[1.0, 2.5]), y)}) == 4
    assert ML.run_origin("r", "c", X, y)["commit"] is None


def test_one_billing_input_makes_the_model_a_billing_model():
    from omop_etl.model_saver import known_at

    spec = lambda *extra: {"features": [{"name": "age"}, *({"name": n, "source": "extra"} for n in extra)]}  # noqa: E731
    assert known_at(spec("los_hours", "proc_grp_1"), []) == {"study features": "discharge", "encounter fields": "discharge", "procedure groups": "discharge"}
    assert ML.labels_for("xgboost", known_at(spec("los_hours"), []))["available_at"] == "discharge"
    assert ML.labels_for("xgboost", known_at(spec("los_hours", "drg_470"), []))["available_at"] == "billing"
    for name, known in (("unheard_of", {"study features": "discharge"}), ("xgboost", {}), ("xgboost", {"tea leaves": "discharge"}), ("xgboost", {"study features": "later"})):
        with pytest.raises(ML.LabelError):
            ML.labels_for(name, known)


def test_filters_are_exact_and_mistakes_are_errors(reg, capsys):
    _, root = reg
    pick = lambda **f: set(R.list_models(root, **f)["model"])  # noqa: E731
    assert pick(family="tree") == TREE and pick(family=["tree", "linear"]) == TREE | LINEAR
    assert pick(family="tree", track="traditional") == TREE - {"T1-main-xgboost"}
    assert pick(role="challenger") == {"old"} == pick(family=ML.NOT_LABELLED) and pick(family="agent") == set()
    assert sum(len(pick(family=f)) for f in (*ML.FAMILIES, ML.NOT_LABELLED)) == 29 == len(pick())
    for bad in ({"family": "trees"}, {"colour": "red"}, {"run": "T2"}, {"family": []}, {"family": 1}):
        with pytest.raises(ML.LabelError):
            pick(**bad)
    assert cli.main(["registry", "list", "--registry", str(root), "--family", "tree", "--track", "deep"]) == 0
    out = capsys.readouterr().out
    assert "T1-main-xgboost" in out and "study_xgb" not in out
    assert cli.main(["registry", "list", "--registry", str(root), "--family", "trees"]) == 2


def test_an_older_model_is_labelled_once_in_the_registry(reg, tmp_path):
    run, _ = reg
    root = tmp_path
    R.register(root, run.root / "champion", model_id="old", by="t")
    before = {f.name: f.read_bytes() for f in (root / "models" / "old").iterdir()}
    base = ["registry", "label", "--registry", str(root), "--id", "old", "--by", "t", "--reason", "from the C380 report"]
    assert cli.main([*base, "--method", "xgboost"]) == 2 and cli.main(base) == 2
    assert cli.main([*base, "--track", "traditional", "--method", "xgboost", "--inputs", "study features", "--available-at", "discharge"]) == 0
    entry = R.load_registry(root)["models"]["old"]
    lab = ML.labels_of(entry)
    assert lab["family"] == "tree" and lab["track"] == "traditional" and lab["added_later"] is True and lab["run"] == ML.NOT_LABELLED
    assert {f.name: f.read_bytes() for f in (root / "models" / "old").iterdir()} == before and R.verify(root)["ok"].all()
    e = R.load_registry(root)["events"][-1]
    assert e["action"] == "label" and e["by"] == "t" and e["reason"] == "from the C380 report" and e["track"] == "traditional"


def test_the_server_picks_by_label(reg):
    run, root = reg
    server = S.make_server(S.ModelService(root), TOKEN)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def ask(method, path, body=None):
        c = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=60)
        c.request(method, path, json.dumps(body) if body else None, {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"})
        r = c.getresponse()
        return r.status, json.loads(r.read())

    try:
        code, doc = ask("GET", "/models?family=tree&family=linear&available_at=discharge")
        assert code == 200 and {m["model_id"] for m in doc["models"]} == TREE | LINEAR and doc["counts"] == {"registered": 29, "chosen": 6}
        assert ask("GET", "/models?inputs=earlier%20visits")[1]["counts"]["chosen"] == sum("earlier visits" in i for i in R.list_models(root)["inputs"])
        for path in ("/models?family=trees", "/models?colour=red", "/models?family="):
            code, err = ask("GET", path)
            assert code == 400 and "trees" not in err["error"] and "red" not in err["error"].split()
        assert ask("GET", "/health?family=tree")[0] == 404
        stay = {"features": {k: float(v) for k, v in run.X.iloc[5].fillna(1.0).items()}}
        code, doc = ask("POST", "/score/patient", {"stay": stay, "models": {"family": "linear"}, "allow_research": True})
        assert code == 200 and {m["model_id"] for m in doc["models"]} == LINEAR and doc["counts"]["chosen"] == 2 and doc["counts"]["registered"] == 29
        assert all(m["labels"]["family"] == "linear" and m["status"] == "ok" for m in doc["models"])
        assert ask("POST", "/score/patient", {"stay": stay, "models": {"family": "agent"}})[1]["models"] == []
        assert ask("POST", "/score/patient", {"stay": stay, "models": {"family": "trees"}})[0] == 400
    finally:
        server.shutdown()
        server.server_close()
