"""Every model type of a challenger run gives the same risks from its saved bundle as in memory, on made-up data."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "python"))

torch = pytest.importorskip("torch")
for _m in ("onnx", "onnxscript", "onnxruntime", "xgboost", "sklearn"):
    pytest.importorskip(_m)

from omop_etl import model_saver as MS  # noqa: E402
from omop_etl import registry as R  # noqa: E402
from omop_etl.challenger import prevalence_shift  # noqa: E402
from omop_etl.chronosite_net import fit_predict_chronosite  # noqa: E402
from omop_etl.deep_models import make_mlp_fit_predict  # noqa: E402
from omop_etl.gbm_models import make_gbm_fit_predict  # noqa: E402
from omop_etl.model_bundle import BundleIntegrityError, load_model_bundle, score_cohort  # noqa: E402
from omop_etl.model_labels import LabelError  # noqa: E402
from omop_etl.study_report import study_fit_predict  # noqa: E402

N, F, TR = 700, 9, 500
rng = np.random.default_rng(0)
X = np.round(rng.normal(size=(N, F)), 2)
X[:, 2] = np.round(X[:, 2] * 3)
X[rng.random(X.shape) < 0.15] = np.nan
Y = (rng.random(N) < 1 / (1 + np.exp(-np.nan_to_num(X)[:, 0] - 0.5 * np.nan_to_num(X)[:, 1]))).astype(int)
TOK = rng.integers(5, 60, size=(N, 6, 7))
TOK[rng.random(TOK.shape) < 0.5] = 3
TOK[:20] = TOK[-20:] = 3  # stays without any event
HIST = rng.integers(5, 40, size=(N, 5, 4))
HIST[rng.random(HIST.shape) < 0.6] = 3
HIST[-30:] = 3
DAYS = np.where((HIST != 3).any(axis=2), rng.integers(0, 700, size=(N, 5)), 0)
SITE = np.array(list("ABC"))[rng.integers(0, 3, N)]
NAMES = [f"f{i}" for i in range(F)]
SPEC = {"features": [{"name": n, "dtype": "float", "impute": 0.0} for n in NAMES]}
INPUTS = {"stay_tokens": TOK[TR:], "history_tokens": HIST[TR:], "history_days": DAYS[TR:], "site": SITE[TR:]}
CAL = {"method": "platt", "slope": 1.0, "intercept": float(np.log(0.1 / 0.9))}


@pytest.fixture(scope="module")
def vocab(tmp_path_factory):
    d = tmp_path_factory.mktemp("voc")
    for name in ("stay", "history"):
        (d / f"{name}.json").write_text(json.dumps({"tokens": [f"{i} - lab" for i in range(80)]}))
    return {"stay_vocabulary": d / "stay.json", "history_vocabulary": d / "history.json"}


def _network(arch, seeds=(1, 2), **kw):
    caps, ps = [], []
    arrays = {"seq": dict(tokens=TOK), "sard": dict(tokens=HIST, visit_days=DAYS), "fused": dict(tokens=TOK, history=HIST, history_days=DAYS)}.get(arch, {})
    A = np.hstack([X, np.arange(N)[:, None]]) if arrays else X
    for s in seeds:
        ps.append(make_mlp_fit_predict(arch=arch, epochs=2, hidden=(16,), width=16, d_token=8, d_model=16, n_layers=1, k=3, npools=2, device="cpu",
                                       random_state=s, capture=caps, **arrays, **kw)(A[:TR], Y[:TR], A[TR:]))
    return caps, np.mean(ps, axis=0)


def _saved(tmp_path, part, expected, method, tol=1e-6):
    part.method = method
    b = MS.save_model(tmp_path / "b", [(part, 1.0)], feature_spec=SPEC, name="demo", version="1")
    p, diff = MS.check_saved(b, expected, X[TR:], INPUTS, tol=tol)
    assert diff <= tol and len(p) == N - TR
    one = np.array([b.predict_proba(X[TR + i:TR + i + 1], inputs={k: v[i:i + 1] for k, v in INPUTS.items()})[0] for i in (0, 50, N - TR - 1)])
    assert np.allclose(one, p[[0, 50, -1]], atol=1e-6)  # one patient alone, as the server scores
    return b


@pytest.mark.parametrize("arch", ["mlp", "resnet", "tabm", "ft", "seq", "sard", "fused"])
def test_networks(tmp_path, vocab, arch):
    caps, p = _network(arch)
    b = _saved(tmp_path, MS.network_part("net", caps, tmp_path, **vocab), p, arch)
    assert b.needs == {"seq": ["stay_tokens"], "sard": ["history_tokens", "history_days"],
                       "fused": ["stay_tokens", "history_tokens", "history_days"]}.get(arch, [])
    assert b.manifest["bundle_schema_version"] == 2 and "torch" not in json.dumps(b.record).lower()
    for need in b.needs:
        with pytest.raises(ValueError, match="needs the input"):
            b.predict_proba(X[TR:], inputs={k: v for k, v in INPUTS.items() if k != need})
    if "stay_tokens" in b.needs:  # an event the model does not know is an unknown event, not an error
        odd = TOK[TR:].copy()
        odd[odd != 3] = 79
        assert np.isfinite(b.predict_proba(X[TR:], inputs={**INPUTS, "stay_tokens": odd})).all()
    R.register(tmp_path / "reg", tmp_path / "b", model_id="a", by="t", status="research")
    assert R.load_registered(tmp_path / "reg", "a")[1] == "files and risks"


@pytest.mark.parametrize("extra", [dict(pretrain_epochs=1), dict(distill=0.15, distill_epochs=1)])
def test_networks_with_pretraining_or_a_teacher(tmp_path, vocab, extra):
    caps, p = _network("fused", seeds=(3,), **extra)
    _saved(tmp_path, MS.network_part("net", caps, tmp_path, **vocab), p, "fused")


def test_captured_networks_hold_no_patient_rows():
    for arch in ("seq", "fused"):
        caps, _ = _network(arch, seeds=(1,))
        assert all(N not in t.shape for t in caps[0]["net"].state_dict().values())


@pytest.mark.parametrize("tokens", [False, True])
def test_chronosite(tmp_path, vocab, tokens):
    caps, ps = [], []
    kw = dict(tokens_train=TOK[:TR], tokens_test=TOK[TR:]) if tokens else {}
    for s in (1, 2):
        plain = fit_predict_chronosite(X[:TR], Y[:TR], SITE[:TR], X[TR:], sites_test=SITE[TR:], epochs=2, random_state=s, device="cpu", **kw)
        r = fit_predict_chronosite(X[:TR], Y[:TR], SITE[:TR], X[TR:], sites_test=SITE[TR:], epochs=2, random_state=s, device="cpu", capture=caps, **kw)
        assert np.array_equal(plain.probabilities_30d, r.probabilities_30d)
        ps.append(r.probabilities_30d)
    b = _saved(tmp_path, MS.chronosite_part("chronosite", caps, tmp_path, stay_vocabulary=vocab["stay_vocabulary"]), np.mean(ps, axis=0), "chronosite")
    assert b.sites == ["A", "B", "C"] and ("stay_tokens" in b.needs) == tokens
    with pytest.raises(ValueError, match="not trained on every site"):
        b.predict_proba(X[TR:], inputs={**INPUTS, "site": np.full(N - TR, "Z")})
    with pytest.raises(ValueError, match="capture needs"):
        fit_predict_chronosite(X[:TR], Y[:TR], SITE[:TR], X[TR:], epochs=1, device="cpu", capture=[])


@pytest.mark.parametrize("arch", ["mlp", "seq", "chronosite"])
def test_low_precision_gpu_mode_does_not_reach_the_scores(tmp_path, vocab, arch):
    """NVIDIA's containers round the inputs of matrix products (TF32), and 8 of 11 networks then missed the limit of 1e-5 on a DGX Spark. Simulated on
    the CPU: fitting may use it, scoring must not, and the setting is as before afterwards."""
    from torch.utils._python_dispatch import TorchDispatchMode

    rounded = []

    def short(t):
        if t.dtype != torch.float32:
            return t
        m, e = torch.frexp(t)
        return torch.ldexp(torch.round(m * 2048) / 2048, e)

    class TF32(TorchDispatchMode):
        def __torch_dispatch__(self, func, types, args=(), kwargs=None):
            name = func.overloadpacket.__name__
            if name in ("mm", "bmm", "matmul", "linear", "addmm", "baddbmm") and torch.get_float32_matmul_precision() != "highest":
                k = int(name in ("addmm", "baddbmm"))
                args = [short(v) if k <= i < k + 2 else v for i, v in enumerate(args)]
                rounded.append(name)
            return func(*args, **(kwargs or {}))

    old, fast = torch.get_float32_matmul_precision(), torch.backends.mha.get_fastpath_enabled()
    torch.set_float32_matmul_precision("high")
    torch.backends.mha.set_fastpath_enabled(False)  # the fused attention call would hide its matrix products
    try:
        with TF32():
            if arch == "chronosite":
                caps: list = []
                p = fit_predict_chronosite(X[:TR], Y[:TR], SITE[:TR], X[TR:], sites_test=SITE[TR:], epochs=2, random_state=1, device="cpu", capture=caps).probabilities_30d
            else:
                caps, p = _network(arch)
        assert rounded and torch.get_float32_matmul_precision() == "high"
    finally:
        torch.set_float32_matmul_precision(old)
        torch.backends.mha.set_fastpath_enabled(fast)
    part = MS.chronosite_part("net", caps, tmp_path) if arch == "chronosite" else MS.network_part("net", caps, tmp_path, **vocab)
    _saved(tmp_path, part, p, arch)


@pytest.mark.parametrize("model, config, tol", [("Logistic Regression", "C=0.1", 1e-12), ("Random Forest", "depth 16", 1e-6),
                                                ("HistGBM", "300 iter, lr 0.05, depth 6", 1e-12), ("XGBoost", "300 trees, lr 0.05, depth 6", 1e-6)])
def test_the_studys_own_models(tmp_path, model, config, tol):
    f = study_fit_predict(model, config)
    p = f(X[:TR], Y[:TR], X[TR:])
    b = _saved(tmp_path, MS.study_part("study", [f.fitted], tmp_path), p, "logistic_regression", tol=tol)
    assert b.needs == [] and b.groups[0]["fill"] is not None


def test_a_blend_keeps_each_members_own_steps(tmp_path, vocab):
    """Seeds are averaged first, then mapped back to the training rate, then blended; members read their own columns and fill their own gaps."""
    caps_x: list = []
    p_x = np.mean([make_gbm_fit_predict("xgboost", random_state=s, capture=caps_x)(X[:TR], Y[:TR], X[TR:]) for s in (1, 2)], axis=0)
    caps_s, p_s = _network("seq")
    lr = study_fit_predict("Logistic Regression", "C=0.1")
    p_l = lr(X[:TR, 3:], Y[:TR], X[TR:, 3:])
    parts = [MS.xgboost_part("xgb", caps_x, tmp_path), MS.network_part("seq", caps_s, tmp_path, **vocab), MS.study_part("lr", [lr.fitted], tmp_path)]
    for part, method in zip(parts, ("xgboost", "seq", "logistic_regression")):
        part.calibration, part.method = dict(CAL), method
    parts[2].columns = NAMES[3:]
    want = 0.5 * prevalence_shift(p_x, 0.1, 0.5) + 0.25 * prevalence_shift(p_s, 0.1, 0.5) + 0.25 * prevalence_shift(p_l, 0.1, 0.5)
    b = MS.save_model(tmp_path / "b", list(zip(parts, (2, 1, 1))), feature_spec=SPEC, name="demo", version="1", record={"fit": "all stays"})
    p, _ = MS.check_saved(b, want, X[TR:], INPUTS, tol=1e-6)
    import pandas as pd

    df = pd.DataFrame(X[TR:], columns=NAMES)
    assert np.allclose(score_cohort(b, df, key_columns=[], inputs=INPUTS)["prob"], p) and np.allclose(score_cohort(b, df, key_columns=[], X_seq=INPUTS["stay_tokens"])["prob"], p)
    assert b.record["runtime"] == ["NumPy", "ONNX Runtime", "XGBoost"] and b.record["known_at"] == {"study features": "discharge", "daily events": "discharge"}
    assert b.record["labels"]["family"] == "blend" and [(m["name"], m["weight"], m["family"]) for m in b.record["labels"]["members"]] == [("xgb", 0.5, "tree"), ("seq", 0.25, "sequence"), ("lr", 0.25, "linear")]
    parts[0].method = ""
    with pytest.raises(LabelError, match="must be one of"):  # a model without labels is not saved
        MS.save_model(tmp_path / "c", [(parts[0], 1.0)], feature_spec=SPEC, name="demo", version="1")
    with pytest.raises(MS.ModelSaveError, match="differs from the fitted model"):
        MS.check_saved(b, want + 0.01, X[TR:], INPUTS)
    with pytest.raises(MS.ModelSaveError, match="already saved"):
        MS.save_model(tmp_path / "b", [(parts[0], 1.0)], feature_spec=SPEC, name="demo", version="1")
    m = tmp_path / "b" / "manifest.json"
    m.write_text(json.dumps({**json.loads(m.read_text()), "bundle_schema_version": 9}))
    with pytest.raises(BundleIntegrityError, match="Update omop-duck-db"):
        load_model_bundle(tmp_path / "b")


def test_billing_codes_are_not_known_at_discharge():
    spec = {"features": [{"name": "age"}, {"name": "drg_1", "source": "extra"}]}
    assert MS.known_at(spec)["encounter fields"] == "billing"
    assert MS.known_at({"features": [{"name": "age"}, {"name": "payer", "source": "extra"}]}, ["site"]) == {
        "study features": "discharge", "encounter fields": "discharge", "site": "discharge"}
