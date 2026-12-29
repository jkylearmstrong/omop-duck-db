"""Save every fitted model of a challenger run as a bundle, so that it can be registered and scored later (experimental).

A *part* is one fitted model in memory: its files (one per seed, averaged), the step that maps its probabilities back to the training rate, and
what it reads. :func:`save_model` writes one part, or a fixed-weight blend of several, as a :mod:`omop_etl.model_bundle` bundle.

==============================  =================================================================================
Fitted model                    File
==============================  =================================================================================
every network, ChronoSite-Net   one ONNX file with all seeds, their imputation and scaling (:func:`network_part`, :func:`chronosite_part`)
XGBoost                         its own JSON format (:func:`xgboost_part`, :func:`study_part`)
LightGBM, CatBoost              their own text formats (:func:`gbm_part`); scoring needs the library
random forest                   ONNX (:func:`study_part`)
HistGBM                         plain tables of splits: ONNX stores splits in single precision, which changed risks by up to 0.02
logistic regression             coefficients
a registered bundle             its files are copied (:func:`bundle_part`), for blends with the champion
==============================  =================================================================================

ONNX files are written with PyTorch and ``onnxscript`` (``pip install 'omop-duck-db[deep,onnx-export]'``) and read by ONNX Runtime, so scoring
does not depend on the PyTorch version. The files hold weights fitted on patient data: keep them private. They hold no patient row.
"""

from __future__ import annotations

import copy
import json
import re
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np

__all__ = ["ModelSaveError", "SavedPart", "export_onnx", "network_part", "chronosite_part", "xgboost_part", "gbm_part", "study_part", "bundle_part", "save_model", "check_saved", "known_at", "bundle_matrix", "RunSaver"]

UNK = 4
_BILLING = re.compile(r"^(mdc|drg)_")  # assigned when the stay is billed, after discharge


class ModelSaveError(RuntimeError):
    """A fitted model that cannot be saved, or whose file does not give the fitted model's risks."""


@dataclass
class SavedPart:
    """One fitted model, ready to be written into bundles. ``components`` are component dicts of :func:`omop_etl.model_bundle.write_model_bundle`."""

    name: str
    components: list[dict[str, Any]]
    calibration: dict[str, Any] | None = None
    columns: list[str] | None = None
    fill: list[float] | None = None
    runtime: str = ""
    method: str = ""  # of omop_etl.model_labels.METHODS
    files: dict[str, str] = field(default_factory=dict)  # vocabulary files a component names: {name in the bundle: path}


def _torch():
    try:
        import onnxscript  # noqa: F401
        import torch
    except ImportError as exc:
        raise ImportError("saving a network needs torch and onnxscript: pip install 'omop-duck-db[deep,onnx-export]'") from exc
    return torch


def _known(t: Any, vocab: int, torch: Any) -> Any:
    """Token ids the network was not trained with become ``[UNK]``."""
    return torch.where((t < 0) | (t >= vocab), torch.full_like(t, UNK), t)


def _plain(net: Any) -> Any:
    """A copy of ``net`` whose batch norms are written out as arithmetic: PyTorch 2.6 cannot export the module itself."""
    torch = _torch()

    class Norm(torch.nn.Module):
        def __init__(self, bn: Any):
            super().__init__()
            self.register_buffer("scale", bn.weight.detach() / torch.sqrt(bn.running_var + bn.eps))
            self.register_buffer("shift", bn.bias.detach() - bn.running_mean * self.scale)

        def forward(self, x):
            return x * self.scale + self.shift  # (rows, features)

    net = copy.deepcopy(net)
    for parent in list(net.modules()):
        for child, m in list(parent.named_children()):
            if isinstance(m, torch.nn.BatchNorm1d):
                setattr(parent, child, Norm(m))
    return net


def export_onnx(model: Any, example: Mapping[str, Any], path: Path) -> None:
    """Writes ``model`` as one ONNX file named after its inputs (``example``: name to tensor); the number of rows stays free."""
    torch = _torch()
    import logging
    import warnings

    old = tuple(int(v) for v in torch.__version__.split("+")[0].split(".")[:2]) < (2, 9)  # there the newer exporter fixes the number of rows
    log = logging.getLogger("onnxscript")
    level = log.level
    fast = torch.backends.mha.get_fastpath_enabled()  # the fused attention call has no ONNX form in PyTorch 2.6
    with warnings.catch_warnings(), torch.no_grad():
        warnings.simplefilter("ignore")
        log.setLevel(logging.ERROR)
        torch.backends.mha.set_fastpath_enabled(False)
        try:
            if old:
                torch.onnx.export(model.eval(), tuple(example.values()), str(path), dynamo=False, opset_version=17, input_names=list(example),
                                  output_names=["probability"], dynamic_axes={k: {0: "rows"} for k in [*example, "probability"]})
            else:
                rows = torch.export.Dim("rows")
                prog = torch.onnx.export(model.eval(), tuple(example.values()), dynamo=True, input_names=list(example), output_names=["probability"],
                                         dynamic_shapes=tuple({0: rows} for _ in example), verbose=False)
                prog.save(str(path), external_data=False)
        finally:
            torch.backends.mha.set_fastpath_enabled(fast)
            log.setLevel(level)


def _vocabulary(files: dict[str, str], option: str, filename: str, source: str | Path | None, need: str) -> dict[str, Any]:
    if source is None:
        raise ModelSaveError(f"a network that reads {need} needs its vocabulary file.")
    files[filename] = str(source)
    return {option: filename}


def network_part(name: str, captures: Sequence[Mapping[str, Any]], folder: str | Path, *, stay_vocabulary: str | Path | None = None,
                 history_vocabulary: str | Path | None = None, daily_values: Mapping[str, Any] | None = None) -> SavedPart:
    """The networks captured by :func:`omop_etl.deep_models.make_mlp_fit_predict` (one per seed) as one ONNX file that takes raw features.
    ``daily_values`` (GRU-D): ``concepts``, ``shape`` (days, concepts) and ``scale`` (:func:`omop_etl.daily_values.value_scale`) of its input; the file
    takes the values as recorded."""
    torch = _torch()
    nn = torch.nn
    if not captures or any("net" not in c for c in captures):
        raise ModelSaveError(f"{name}: no captured networks.")
    arch, cfg = captures[0]["arch"], captures[0]["config"]
    if any(c["arch"] != arch for c in captures):
        raise ModelSaveError(f"{name}: the captured networks are not all of one kind.")
    has_seq, has_hist = cfg["vocab"] is not None, cfg["history_vocab"] is not None
    if arch == "grud":
        return _grud_part(name, captures, Path(folder), daily_values)

    class Member(nn.Module):
        def __init__(self, c: Mapping[str, Any]):
            super().__init__()
            self.net = _plain(c["net"])
            self.register_buffer("keep", torch.as_tensor(np.flatnonzero(c["keep"]), dtype=torch.int64))
            for k in ("med", "mu", "sd"):
                self.register_buffer(k, torch.as_tensor(np.asarray(c[k], dtype="float64")))
            self.vocab, self.history_vocab = c["config"]["vocab"], c["config"]["history_vocab"]

        def forward(self, x, tokens, history, days):
            xk = x.index_select(1, self.keep)
            z = ((torch.where(torch.isnan(xk), self.med, xk) - self.mu) / self.sd).to(torch.float32)
            if not (has_seq or has_hist):
                return torch.sigmoid(self.net(z)).mean(1)
            enc = []
            if has_seq:
                enc.append(self.net.seq.encode(_known(tokens, self.vocab, torch)))
            if has_hist:
                age = torch.clamp(torch.div(days, 15, rounding_mode="floor"), 0, 40)
                enc.append(self.net.hist.encode(_known(history, self.history_vocab, torch), age))
            return torch.sigmoid(self.net.head(torch.cat([self.net.dense(z), *enc], dim=1))).mean(1)

    class Mean(nn.Module):
        def __init__(self):
            super().__init__()
            self.members = nn.ModuleList([Member(c) for c in captures])

        def total(self, x, tokens=None, history=None, days=None):
            return torch.stack([m(x, tokens, history, days).to(torch.float64) for m in self.members]).mean(0)

    class Dense(Mean):
        def forward(self, x):
            return self.total(x)

    class Stay(Mean):
        def forward(self, x, stay_tokens):
            return self.total(x, stay_tokens)

    class History(Mean):
        def forward(self, x, history_tokens, history_days):
            return self.total(x, None, history_tokens, history_days)

    class Both(Mean):
        def forward(self, x, stay_tokens, history_tokens, history_days):
            return self.total(x, stay_tokens, history_tokens, history_days)

    n = 3  # a batch size that no other dimension is likely to share
    example = {"x": torch.zeros((n, len(captures[0]["keep"])), dtype=torch.float64)}
    options: dict[str, Any] = {}
    files: dict[str, str] = {}
    if has_seq:
        shape = [int(cfg["days"]), int(cfg["tokens_per_day"])]
        example["stay_tokens"] = torch.full((n, *shape), 3, dtype=torch.int64)
        options.update(token_shape=shape, **_vocabulary(files, "vocabulary", "intra_stay_vocabulary.json", stay_vocabulary, "daily events"))
    if has_hist:
        shape = [int(v) for v in cfg["history_shape"]]
        example["history_tokens"] = torch.full((n, *shape), 3, dtype=torch.int64)
        example["history_days"] = torch.zeros((n, shape[0]), dtype=torch.int64)
        options.update(history_shape=shape, **_vocabulary(files, "history_vocabulary", "history_vocabulary.json", history_vocabulary, "earlier visits"))
    kind = {(False, False): Dense, (True, False): Stay, (False, True): History, (True, True): Both}[(has_seq, has_hist)]
    path = Path(folder) / f"{name}.onnx"
    export_onnx(kind(), example, path)
    comp = {"name": f"{arch} ({len(captures)} seed(s))", "kind": "onnx", "file": str(path), "filename": path.name, "weight": 1.0, "input": "named",
            "needs": [k for k in example if k != "x"], **options}
    return SavedPart(name, [comp], runtime="ONNX Runtime", files=files)


def _grud_part(name: str, captures: Sequence[Mapping[str, Any]], folder: Path, daily: Mapping[str, Any] | None) -> SavedPart:
    from omop_etl.daily_values import CLIP

    torch = _torch()
    nn = torch.nn
    if not daily:
        raise ModelSaveError(f"{name}: GRU-D needs the concepts, shape and scale of its daily values.")
    days, k = (int(v) for v in daily["shape"])
    if k != len(daily["concepts"]) or any(len(c["net"].grud.x_mean) != k for c in captures):
        raise ModelSaveError(f"{name}: the daily values do not have the networks' concepts.")

    class Member(nn.Module):
        def __init__(self, c: Mapping[str, Any]):
            super().__init__()
            self.net = _plain(c["net"])
            self.register_buffer("keep", torch.as_tensor(np.flatnonzero(c["keep"]), dtype=torch.int64))
            for b in ("med", "mu", "sd"):
                self.register_buffer(b, torch.as_tensor(np.asarray(c[b], dtype="float64")))

        def forward(self, x, values, measured):
            """As ``_GRUDEnc.forward`` in :mod:`omop_etl.deep_models`, with the time since the last value worked out here."""
            g, xk = self.net.grud, x.index_select(1, self.keep)
            z = ((torch.where(torch.isnan(xk), self.med, xk) - self.mu) / self.sd).to(torch.float32)
            h = torch.zeros_like(values[:, 0, :1]).expand(-1, g.out_dim)
            last, since = torch.zeros_like(values[:, 0]) + g.x_mean, torch.zeros_like(values[:, 0])
            for t in range(days):
                if t:
                    since = (since + 1.0) * (1.0 - measured[:, t - 1]) + measured[:, t - 1]
                v, m = values[:, t], measured[:, t]
                last = torch.where(m > 0.5, v, last)
                fade_x, fade_h = (torch.exp(-torch.clamp(f(since), min=0.0)) for f in (g.decay_x, g.decay_h))
                h = g.cell(torch.cat([m * v + (1.0 - m) * (fade_x * last + (1.0 - fade_x) * g.x_mean), m], dim=-1), h * fade_h)
            return torch.sigmoid(self.net.head(torch.cat([self.net.dense(z), h], dim=1))).mean(1)

    class Mean(nn.Module):
        def __init__(self):
            super().__init__()
            self.members = nn.ModuleList([Member(c) for c in captures])
            for b in ("mean", "sd"):
                self.register_buffer(b, torch.as_tensor(np.asarray(daily["scale"][b], dtype="float64")))

        def forward(self, x, daily_values):
            gone = torch.isnan(daily_values)
            v = torch.clamp((torch.where(gone, self.mean, daily_values) - self.mean) / self.sd, -CLIP, CLIP).to(torch.float32)
            m = 1.0 - gone.to(torch.float32)
            return torch.stack([f(x, v * m, m).to(torch.float64) for f in self.members]).mean(0)

    path = folder / f"{name}.onnx"
    export_onnx(Mean(), {"x": torch.zeros((3, len(captures[0]["keep"])), dtype=torch.float64), "daily_values": torch.zeros((3, days, k), dtype=torch.float64)}, path)
    comp = {"name": f"grud ({len(captures)} seed(s))", "kind": "onnx", "file": str(path), "filename": path.name, "weight": 1.0, "input": "named", "needs": ["daily_values"],
            "concepts": [int(c) for c in daily["concepts"]], "value_shape": [days, k], "value_scale": {b: [float(v) for v in daily["scale"][b]] for b in ("mean", "sd")}}
    return SavedPart(name, [comp], runtime="ONNX Runtime")


def chronosite_part(name: str, captures: Sequence[Mapping[str, Any]], folder: str | Path, *, stay_vocabulary: str | Path | None = None) -> SavedPart:
    """The ChronoSite-Net fits captured by :func:`omop_etl.chronosite_net.fit_predict_chronosite` (one per seed) as one ONNX file. The site is an
    input: the model knows the sites it was trained on and no other."""
    torch = _torch()
    nn = torch.nn
    if not captures or any(c.get("arch") != "chronosite" for c in captures):
        raise ModelSaveError(f"{name}: no captured ChronoSite-Net fits.")
    first = captures[0]
    if any(c["sites"] != first["sites"] or c["token_shape"] != first["token_shape"] for c in captures):
        raise ModelSaveError(f"{name}: the captured fits do not share sites and token shape.")

    class Member(nn.Module):
        def __init__(self, c: Mapping[str, Any]):
            super().__init__()
            self.net = _plain(c["net"])
            for k in ("med", "mu", "sd"):
                self.register_buffer(k, torch.as_tensor(np.asarray(c[k], dtype="float64")))
            self.register_buffer("site_missing", torch.as_tensor(np.asarray(c["site_missing"], dtype="float32")))
            self.vocab, cal = c["vocab"], c["calibration"]
            self.same = cal["method"] == "none" or (abs(cal["slope"] - 1.0) < 1e-9 and abs(cal["intercept"]) < 1e-9)
            self.slope, self.intercept = float(cal["slope"]), float(cal["intercept"])

        def forward(self, x, site, tokens):
            x = x.to(torch.float32).to(torch.float64)  # the model reads single precision
            gone = torch.isnan(x)
            z = ((torch.where(gone, self.med, x) - self.mu) / self.sd).to(torch.float32)
            rel = gone.to(torch.float32) - self.site_missing.index_select(0, site)
            p = self.net(z, rel, site, tok=None if tokens is None else _known(tokens, self.vocab, torch))[0].to(torch.float64)
            if self.same:
                return p
            q = torch.clamp(p, 1e-6, 1.0 - 1e-6)
            return torch.sigmoid(torch.clamp(self.slope * torch.log(q / (1.0 - q)) + self.intercept, -35.0, 35.0))

    class Mean(nn.Module):
        def __init__(self):
            super().__init__()
            self.members = nn.ModuleList([Member(c) for c in captures])

        def total(self, x, site, tokens=None):
            return torch.stack([m(x, site, tokens) for m in self.members]).mean(0)

    class Plain(Mean):
        def forward(self, x, site):
            return self.total(x, site)

    class Tokens(Mean):
        def forward(self, x, site, stay_tokens):
            return self.total(x, site, stay_tokens)

    n = 3
    example = {"x": torch.zeros((n, len(first["med"])), dtype=torch.float64), "site": torch.zeros(n, dtype=torch.int64)}
    options: dict[str, Any] = {"sites": list(first["sites"])}
    files: dict[str, str] = {}
    if first["token_shape"]:
        example["stay_tokens"] = torch.full((n, *first["token_shape"]), 3, dtype=torch.int64)
        options.update(token_shape=list(first["token_shape"]), **_vocabulary(files, "vocabulary", "intra_stay_vocabulary.json", stay_vocabulary, "daily events"))
    path = Path(folder) / f"{name}.onnx"
    export_onnx((Tokens if first["token_shape"] else Plain)(), example, path)
    comp = {"name": f"ChronoSite-Net ({len(captures)} seed(s))", "kind": "onnx", "file": str(path), "filename": path.name, "weight": 1.0,
            "input": "named", "needs": [k for k in example if k != "x"], **options}
    return SavedPart(name, [comp], runtime="ONNX Runtime", files=files)


def xgboost_part(name: str, captures: Sequence[Mapping[str, Any]], folder: str | Path) -> SavedPart:
    """Early-stopped XGBoost models captured by :func:`omop_etl.gbm_models.make_gbm_fit_predict` (one per seed). They handle missing values."""
    from omop_etl.blend_bundle import export_xgboost_components

    files = export_xgboost_components(captures, folder, prefix=name)
    return SavedPart(name, [{"name": f"XGBoost, seed {c['random_state']}", "kind": "xgboost_json", "file": str(f), "filename": f.name, "weight": 1.0}
                            for c, f in zip(captures, files)], runtime="XGBoost")


def gbm_part(name: str, captures: Sequence[Mapping[str, Any]], folder: str | Path) -> SavedPart:
    """Early-stopped LightGBM or CatBoost models captured by :func:`omop_etl.gbm_models.make_gbm_fit_predict` (one per seed), each in its library's own
    text format. They handle missing values."""
    kinds = {c.get("kind") for c in captures}
    if kinds not in ({"lightgbm"}, {"catboost"}):
        raise ModelSaveError(f"{name}: no captured LightGBM or CatBoost models.")
    light, comps = kinds == {"lightgbm"}, []
    for c in captures:
        path = Path(folder) / f"{name}_seed{c['random_state']}.{'txt' if light else 'json'}"
        path.write_bytes(c["model_text"].encode("utf-8") if light else c["model_json"])
        comps.append({"name": f"{'LightGBM' if light else 'CatBoost'}, seed {c['random_state']}", "kind": "lightgbm_text" if light else "catboost_json",
                      "file": str(path), "filename": path.name, "weight": 1.0})
    return SavedPart(name, comps, runtime="LightGBM" if light else "CatBoost")


def _forest_onnx(model: Any, n_features: int, path: Path) -> None:
    """A scikit-learn random forest (two classes) as one ONNX tree ensemble. The forest reads single precision, like the ONNX operator; its
    split points are doubles and are rounded down, so every comparison comes out the same."""
    from onnx import TensorProto, checker, helper

    keys = ("treeids", "nodeids", "featureids", "values", "modes", "truenodeids", "falsenodeids", "missing_value_tracks_true")
    n: dict[str, list[Any]] = {k: [] for k in keys}
    leaf: dict[str, list[Any]] = {k: [] for k in ("treeids", "nodeids", "ids", "weights")}
    k_trees = len(model.estimators_)
    for i, est in enumerate(model.estimators_):
        t = est.tree_
        inner = t.children_left != -1
        thr = t.threshold.astype("float32")
        thr = np.where(thr.astype("float64") > t.threshold, np.nextafter(thr, np.float32(-np.inf)), thr)
        votes = t.value[:, 0, :]
        p1 = votes[:, 1] / votes.sum(axis=1) / k_trees
        ids = np.arange(t.node_count)
        n["treeids"] += [i] * t.node_count
        n["nodeids"] += ids.tolist()
        n["featureids"] += np.where(inner, t.feature, 0).tolist()
        n["values"] += np.where(inner, thr, 0.0).tolist()
        n["modes"] += np.where(inner, "BRANCH_LEQ", "LEAF").tolist()
        n["truenodeids"] += np.where(inner, t.children_left, 0).tolist()
        n["falsenodeids"] += np.where(inner, t.children_right, 0).tolist()
        n["missing_value_tracks_true"] += [0] * t.node_count
        leaf["treeids"] += [i] * int((~inner).sum())
        leaf["nodeids"] += ids[~inner].tolist()
        leaf["ids"] += [0] * int((~inner).sum())
        leaf["weights"] += p1[~inner].tolist()
    nodes = [helper.make_node("Cast", ["x"], ["f"], to=TensorProto.FLOAT),
             helper.make_node("TreeEnsembleRegressor", ["f"], ["probability"], domain="ai.onnx.ml", n_targets=1, aggregate_function="SUM",
                              post_transform="NONE", **{f"nodes_{k}": v for k, v in n.items()}, **{f"target_{k}": v for k, v in leaf.items()})]
    graph = helper.make_graph(nodes, "random_forest", [helper.make_tensor_value_info("x", TensorProto.DOUBLE, ["rows", n_features])],
                              [helper.make_tensor_value_info("probability", TensorProto.FLOAT, ["rows", 1])])
    onx = helper.make_model(graph, opset_imports=[helper.make_opsetid("", 15), helper.make_opsetid("ai.onnx.ml", 3)])
    onx.ir_version = 8
    checker.check_model(onx)
    path.write_bytes(onx.SerializeToString())


def _split_tables(model: Any, n_features: int) -> dict[str, Any]:
    trees = []
    for stage in model._predictors:
        nodes = stage[0].nodes
        if len(stage) != 1 or nodes["is_categorical"].any():
            raise ModelSaveError("only two-class HistGBM models without categorical splits can be saved.")
        trees.append({"value": nodes["value"].astype("float64").tolist(), "feature": nodes["feature_idx"].astype(int).tolist(),
                      # a split between "known" and "missing" has an infinite threshold, which JSON cannot hold
                      "threshold": np.clip(nodes["num_threshold"].astype("float64"), -1.7e308, 1.7e308).tolist(),
                      "missing_left": nodes["missing_go_to_left"].astype(bool).tolist(), "left": nodes["left"].astype(int).tolist(),
                      "right": nodes["right"].astype(int).tolist(), "leaf": nodes["is_leaf"].astype(bool).tolist()})
    return {"format": "binary split tables, log-odds", "n_features": int(n_features), "base": float(np.ravel(model._baseline_prediction)[0]), "trees": trees}


def study_part(name: str, fitted: Sequence[Mapping[str, Any]], folder: str | Path) -> SavedPart:
    """The study's own models as :func:`omop_etl.study_report.study_fit_predict` leaves them in ``fit_predict.fitted`` (one per seed), with the
    training medians that fill missing values."""
    folder = Path(folder)
    comps: list[dict[str, Any]] = []
    runtime = {"XGBoost": "XGBoost", "Random Forest": "ONNX Runtime"}.get(fitted[0]["kind"], "NumPy")
    fill = np.asarray(fitted[0]["fill"], dtype="float64")
    for i, f in enumerate(fitted):
        if not np.array_equal(fill, f["fill"]):
            raise ModelSaveError(f"{name}: the seeds were fitted on different rows.")
        m, kind, stem = f["model"], f["kind"], f"{name}_{i}"
        base = {"name": kind, "weight": 1.0}
        if kind == "Logistic Regression":
            comps.append({**base, "kind": "logistic", "filename": f"{stem}.json",
                          "content": {"intercept": float(m.intercept_[0]), "coef": m.coef_[0].tolist(), "mean": np.asarray(f["mean"]).tolist(),
                                      "scale": np.asarray(f["scale"]).tolist()}})
        elif kind == "XGBoost":
            path = folder / f"{stem}.json"
            m.get_booster().save_model(str(path))
            comps.append({**base, "kind": "xgboost_json", "file": str(path), "filename": path.name})
        elif kind == "HistGBM":
            comps.append({**base, "kind": "tree_tables", "filename": f"{stem}.json", "content": _split_tables(m, len(fill))})
        elif kind == "Random Forest":
            path = folder / f"{stem}.onnx"
            _forest_onnx(m, len(fill), path)
            comps.append({**base, "kind": "onnx", "file": str(path), "filename": path.name, "input": "named", "needs": []})
        else:
            raise ModelSaveError(f"{name}: no file format for {kind!r}.")
    return SavedPart(name, comps, fill=fill.tolist(), runtime=runtime)


def bundle_part(name: str, bundle: Any) -> SavedPart:
    """A bundle that is already saved (the champion), as a part of a blend."""
    if bundle.needs or bundle.groups or (bundle.calibration or {}).get("method", "platt") not in ("platt", "isotonic"):
        raise ModelSaveError(f"{name}: only a bundle of simple components that read the features can join a blend.")
    kinds = {c.kind for c in bundle.components}  # a bundle from before the labels: its file format tells the method
    method = (bundle.record.get("labels") or {}).get("method") or {("logistic",): "logistic_regression", ("xgboost_json",): "xgboost"}.get(tuple(kinds))
    if not method:
        raise ModelSaveError(f"{name}: the bundle does not say what method it is.")
    comps = [{**c.options, "name": c.name, "kind": c.kind, "file": str(c.path), "filename": f"{name}_{c.path.name}", "weight": c.weight} for c in bundle.components]
    native = bundle.feature_spec.get("missing") == "native"
    return SavedPart(name, comps, calibration=dict(bundle.calibration) if bundle.calibration else None, columns=bundle.feature_names,
                     fill=None if native else [float(f["impute"]) for f in bundle.feature_spec["features"]], runtime="as in its own bundle", method=method)


def known_at(feature_spec: Mapping[str, Any], needs: Sequence[str] = ()) -> dict[str, str]:
    """When each group of inputs is known, ``"discharge"`` or ``"billing"`` (DRG and MDC columns are assigned after discharge)."""
    feats = feature_spec["features"]
    extra = [f["name"] for f in feats if f.get("source") == "extra"]
    fields = [n for n in extra if not n.startswith("proc_grp_")]
    out = {"study features": "discharge"}
    if fields:
        out["encounter fields"] = "billing" if any(_BILLING.match(n) for n in fields) else "discharge"
    if len(fields) < len(extra):
        out["procedure groups"] = "discharge"
    for need, label in (("stay_tokens", "daily events"), ("history_tokens", "earlier visits"), ("site", "site"), ("daily_values", "daily values")):
        if need in needs:
            out[label] = "discharge"
    return out


def save_model(out_dir: str | Path, parts: Sequence[tuple[SavedPart, float]], *, feature_spec: Mapping[str, Any], name: str, version: str,
               record: Mapping[str, Any] | None = None, risk_tiers: Sequence[Mapping[str, Any]] | None = None,
               intended_use: str = "30-day readmission risk at discharge from an index inpatient stay; research only.") -> Any:
    """Writes ``parts`` (``(part, weight)``; one for a single model) as a bundle at ``out_dir``, which must not exist, and returns it loaded.
    ``record`` is completed with ``labels`` (:mod:`omop_etl.model_labels`), ``inputs``, ``known_at`` and ``runtime``. The caller compares the bundle with the fitted model
    (:func:`check_saved`)."""
    from omop_etl.model_bundle import load_model_bundle, write_model_bundle
    from omop_etl.model_labels import METHODS, labels_for

    out = Path(out_dir)
    if out.exists():
        raise ModelSaveError(f"{out.name}: already saved. Use a new folder.")
    comps, groups, files = [], [], {}
    for part, weight in parts:
        for c in part.components:
            comps.append({**c, "group": part.name})
        for fname, src in part.files.items():
            if fname in files and Path(files[fname]).read_bytes() != Path(src).read_bytes():
                raise ModelSaveError(f"two parts use different versions of {fname}.")
            files[fname] = src
        groups.append({"name": part.name, "weight": float(weight), "calibration": part.calibration, "columns": part.columns, "fill": part.fill})
    needs = sorted({n for c in comps for n in (["stay_tokens"] if c.get("input") == "dense_tokens" else c.get("needs") or [])})
    spec = {**dict(feature_spec), "missing": "native"}  # each group fills missing values itself, or its model takes them
    known = known_at(spec, needs)
    total = sum(w for _, w in parts)
    members = [{"name": p.name, "weight": w / total, "method": p.method, "family": METHODS.get(p.method)} for p, w in parts] if len(parts) > 1 else None
    rec = {**dict(record or {}), "labels": labels_for(parts[0][0].method, known, members=members), "inputs": list(known), "known_at": known, "runtime": sorted({p.runtime for p, _ in parts})}
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent, prefix=".saving-") as tmp:
        b = write_model_bundle(Path(tmp) / "bundle", name=name, version=version, feature_spec=spec, components=comps, groups=groups, record=rec,
                               risk_tiers=risk_tiers, license="UNLICENSED (private: fitted on patient data)", intended_use=intended_use,
                               extra_files=[{"file": src, "filename": f} for f, src in files.items()])
        load_model_bundle(b)
        shutil.move(str(b), str(out))
    return load_model_bundle(out)


def check_saved(bundle: Any, expected: np.ndarray, X: np.ndarray, inputs: Mapping[str, Any] | None = None, *, tol: float = 1e-5) -> tuple[np.ndarray, float]:
    """``(risks from the saved bundle, largest difference from the fitted model's risks)``; :class:`ModelSaveError` above ``tol``. The networks
    are scored on the GPU they were fitted on and the files on the CPU, both in full single precision (:func:`omop_etl.deep_models.full_precision`). A few rows are also scored alone, as the server does."""
    given = {k: v for k, v in (inputs or {}).items() if k in bundle.needs}
    p = bundle.predict_proba(X, inputs=given)
    for i in sorted({0, len(p) // 2, len(p) - 1}) if len(p) else ():
        if not abs(bundle.predict_proba(X[i:i + 1], inputs={k: v[i:i + 1] for k, v in given.items()})[0] - p[i]) <= tol:
            raise ModelSaveError(f"{bundle.path.name}: a stay scored alone gets another risk than in a batch.")
    diff = float(np.max(np.abs(p - np.asarray(expected, dtype="float64")))) if len(p) else 0.0
    if not diff <= tol:
        raise ModelSaveError(f"{bundle.path.name}: the saved file differs from the fitted model by up to {diff:.3g} (limit {tol:g}).")
    return p, diff


def bundle_matrix(bundle: Any, X: Any) -> np.ndarray:
    """The columns of the frame ``X`` that ``bundle`` reads, in its order, with missing values filled when the bundle needs that."""
    A = X[bundle.feature_names]
    if bundle.feature_spec.get("missing") != "native":
        A = A.fillna({f["name"]: f["impute"] for f in bundle.feature_spec["features"]})
    return A.to_numpy("float64")


class RunSaver:
    """Saves the judged models of one ``scripts/run_challenger.py`` call: ``<folder>/<prefix>-<name>/`` (the bundle) and
    ``<folder>/<prefix>-<name>.json`` (how it did), which :func:`omop_etl.registry.register_run` reads.

    ``X`` is the modelling matrix, ``rows`` the held-out rows, ``inputs`` the per-stay arrays of all rows. A model that cannot be saved, or whose
    file does not give the fitted model's risks, does not stop the run: it is kept in ``failed``, its folder is removed, and the script ends
    with an error, so the run cannot be registered as complete."""

    def __init__(self, folder: str | Path, prefix: str, *, X: Any, train_rows: np.ndarray, rows: np.ndarray, extra_columns: Sequence[str] = (),
                 inputs: Mapping[str, Any] | None = None, stay_vocabulary: str | Path | None = None, history_vocabulary: str | Path | None = None,
                 daily_values: Mapping[str, Any] | None = None, record: Mapping[str, Any] | None = None, champion_bundle: str | Path | None = None, tol: float = 1e-5):
        from omop_etl.champion import _dtype

        self.folder, self.prefix, self.tol, self.record = Path(folder), prefix, tol, dict(record or {})
        self.folder.mkdir(parents=True, exist_ok=True)
        Xt, extra = X.iloc[train_rows], set(extra_columns)
        med, miss = Xt.median(), Xt.isna().mean()
        self.spec = {"features": [{"name": str(c), "dtype": _dtype(X[c]), "impute": float(0.0 if np.isnan(med[c]) else med[c]),
                                   "missing_share": round(float(miss[c]), 6), **({"source": "extra"} if c in extra else {})} for c in X.columns]}
        self.X = X.iloc[rows].to_numpy("float64")
        self.inputs = {k: np.asarray(v)[rows] for k, v in (inputs or {}).items() if v is not None}
        self.vocabularies = {"stay_vocabulary": stay_vocabulary, "history_vocabulary": history_vocabulary, "daily_values": daily_values}
        self.champion_bundle = champion_bundle
        self.parts: dict[str, SavedPart] = {}
        self.failed: dict[str, str] = {}
        self.saved: dict[str, float] = {}
        self._written: set[str] = set()
        self._tmp = tempfile.TemporaryDirectory(prefix="omop-models-")

    def model_id(self, name: str) -> str:
        return f"{self.prefix}-{name}"

    def _fail(self, name: str, exc: Exception) -> None:
        self.failed[name] = f"{type(exc).__name__}: {str(exc).splitlines()[0] if str(exc) else ''}"
        if name in self._written:  # never a folder of an earlier run
            shutil.rmtree(self.folder / self.model_id(name), ignore_errors=True)
        print(f"NOT SAVED {self.model_id(name)}: {self.failed[name]}", flush=True)

    def add(self, name: str, kind: str, captures: Sequence[Mapping[str, Any]], rates: tuple[float, float]) -> None:
        """Turns a fitted model into files. ``kind``: ``network``, ``chronosite``, ``xgboost``, ``gbm`` or ``study``; ``rates`` from
        :func:`omop_etl.challenger.fit_temporal_challenger`."""
        from omop_etl.model_labels import labels_for

        try:
            if kind == "network":
                part = network_part(name, captures, self._tmp.name, **self.vocabularies)
            elif kind == "chronosite":
                part = chronosite_part(name, captures, self._tmp.name, stay_vocabulary=self.vocabularies["stay_vocabulary"])
            elif kind == "xgboost":
                part = xgboost_part(name, captures, self._tmp.name)
            elif kind == "gbm":
                part = gbm_part(name, captures, self._tmp.name)
            else:
                part = study_part(name, captures, self._tmp.name)
            train, balanced = (float(np.log(v / (1.0 - v))) for v in rates)
            part.calibration = {"method": "platt", "slope": 1.0, "intercept": train - balanced}
            part.method = labels_for(name, {"study features": "discharge"})["method"]
            self.parts[name] = part
        except Exception as exc:  # any exporter error: reported, and the run goes on
            self._fail(name, exc)

    def save(self, name: str, members: Mapping[str, float], expected: np.ndarray, *, seeds: Sequence[int] = (), params: Any = None) -> np.ndarray:
        """Writes ``name`` as the fixed-weight blend of ``members`` (one for a single model; ``champion`` is the comparator bundle), scores the
        held-out stays with the file and returns those risks: what is judged is what can be registered. ``expected`` when it was not saved."""
        if name in self.failed:
            return expected
        try:
            if "champion" in members and "champion" not in self.parts:
                from omop_etl.model_bundle import load_model_bundle

                self.parts["champion"] = bundle_part("champion", load_model_bundle(self.champion_bundle))
            gone = [m for m in members if m not in self.parts]
            if gone:
                raise ModelSaveError(f"{', '.join(gone)} could not be saved.")
            rec = {**self.record, "recipe": name, "seeds": list(seeds),
                   "params": params}
            b = save_model(self.folder / self.model_id(name), [(self.parts[m], w) for m, w in members.items()], feature_spec=self.spec,
                           name="readmission-30d", version=self.model_id(name), record=json.loads(json.dumps(rec, default=str)))
            self._written.add(name)
            p, self.saved[name] = check_saved(b, expected, self.X, self.inputs, tol=self.tol)
            print(f"saved {self.model_id(name)}: largest difference from the fitted model {self.saved[name]:.1e}", flush=True)
            return p
        except Exception as exc:
            self._fail(name, exc)
            return expected

    def keep_bundle(self, name: str, path: str | Path, probabilities: np.ndarray) -> None:
        """Copies a bundle written by another script and judged here (the federated models) beside the others. ``probabilities`` came from it."""
        dest = self.folder / self.model_id(name)
        try:
            if dest.exists():
                raise ModelSaveError(f"{dest.name}: already saved. Use a new folder.")
            shutil.copytree(path, dest)
            self.saved[name] = 0.0
        except Exception as exc:
            self.failed[name] = str(exc)
            print(f"NOT SAVED {self.model_id(name)}: {exc}", flush=True)

    def judged(self, name: str, evaluation: Mapping[str, Any]) -> None:
        """Writes the file that goes with a saved model; without it the model cannot be registered."""
        from omop_etl.model_labels import track_of

        if name in self.saved and name not in self.failed:
            doc = {"model_id": self.model_id(name), "track": track_of(name), "max_difference_from_fitted": self.saved[name], "rows_compared": len(self.X), "evaluation": dict(evaluation)}
            (self.folder / f"{self.model_id(name)}.json").write_text(json.dumps(doc, indent=1, default=str), encoding="utf-8")
