"""Versioned model bundles: ship a trained model next to its feature contract and score a cohort (FR-A1).

Bundle layout (a directory)::

    manifest.json      name, version, created, feature_spec_sha256, model_sha256 {file: sha256}, license, intended_use
    feature_spec.json  ordered features, dtypes, physiologic bounds, imputation values, units
    blend.json         components [{name, kind, file, weight[, calibration, input, token_shape, vocabulary]}], calibration, risk_tiers
    <component files>  gbdt_xgb.json (XGBoost native JSON), *.onnx, *.pt.ts (TorchScript), glm.json (logistic)
    <extra files>      e.g. intra_stay_vocabulary.json: listed in model_sha256 and hash-verified like the components

Security: no ``pickle`` / ``joblib`` / ``skops`` files are ever deserialised: such files in a bundle are refused, and every
file the blend reads must be listed in ``manifest.json`` with a matching SHA-256, else :func:`load_model_bundle` raises
:class:`BundleIntegrityError`. XGBoost JSON, ONNX and TorchScript need the optional ``xgboost`` / ``onnxruntime`` /
``torch`` packages (``pip install omop-duck-db[bundle]``); ``glm.json`` (logistic regression) needs only NumPy.

Scoring: each component's probability first goes through its own optional ``calibration`` (0.47.0; Platt only, for example the
prevalence step of a model trained on a 50/50 sample), then components are blended as ``sum(w_i * p_i) / sum(w_i)``; the optional
bundle calibration (Platt on the blended logit, or isotonic by linear interpolation) is applied last; tiers are ``[min, next_min)`` on
the final probability.

Stay-token components (0.47.0): a TorchScript component with ``"input": "dense_tokens"`` is called as ``model(X, tokens)`` with the
dense features (float32, in ``feature_names`` order, missing values already filled) and the stay's intra-stay tokens (an integer
``(N, days, tokens_per_day)`` array, ``token_shape``), tokenised with the bundle's own ``vocabulary`` file
(:func:`omop_etl.blend_bundle.bundle_stay_tokens`). Such a bundle refuses to score without tokens. TorchScript files need torch<2.16.
Every file listed in ``model_sha256`` is hash-verified on load, not only the components.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import hmac
import json
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np
import pandas as pd

from omop_etl.jsonio import strict_dumps
from omop_etl.feature_contract import FeatureValidationReport, load_feature_spec, validate_feature_frame

__all__ = ["BundleIntegrityError", "ModelBundle", "load_model_bundle", "score_cohort", "write_model_bundle",
           "sha256_file", "DEFAULT_RISK_TIERS", "export_to_onnx"]

BUNDLE_SCHEMA_VERSION = 1
DEFAULT_RISK_TIERS = [{"name": "low", "min": 0.0}, {"name": "moderate", "min": 0.10}, {"name": "high", "min": 0.25}]
_FORBIDDEN_SUFFIXES = (".pkl", ".pickle", ".joblib", ".skops", ".dill", ".npy", ".npz")
_KIND_SUFFIX = {"logistic": (".json",), "xgboost_json": (".json", ".ubj"), "onnx": (".onnx",),
                "torchscript": (".ts", ".torchscript", ".pt"),
                "deep_residual": (".pt", ".ts", ".onnx", ".json")}


class BundleIntegrityError(RuntimeError):
    """A bundle file is missing, unlisted, tampered with, or of a refused (pickle-like) type."""


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _sigmoid(z):
    return 1.0 / (1.0 + np.exp(-np.clip(z, -500, 500)))


def _logit(p):
    p = np.clip(p, 1e-12, 1 - 1e-12)
    return np.log(p / (1 - p))


def load_xgboost_model(path: str | Path) -> Any:
    """The ``xgboost.Booster`` of a native JSON (or UBJ) file, scoring as in the version that wrote it.

    XGBoost 3.1 and later write the starting value as a list (``"base_score": "[4.8E-1]"``). Older versions load such a file without an error
    but use 0.5 instead, which shifts every risk. The value in use is therefore compared with the one in the file, and the file is loaded
    again with the old spelling when they differ. A UBJ file is loaded as it is."""
    import xgboost as xgb

    def in_use(b: Any) -> str:
        return json.loads(b.save_config())["learner"]["learner_model_param"]["base_score"]

    p = Path(path)
    booster = xgb.Booster()
    booster.load_model(str(p))
    if p.suffix.lower() != ".json":
        return booster
    model = json.loads(p.read_text(encoding="utf-8"))
    param = model["learner"]["learner_model_param"]
    want = [float(v) for v in str(param["base_score"]).strip("[]").split(",")]

    def ok(b: Any) -> bool:
        got = [float(v) for v in in_use(b).strip("[]").split(",")]
        return len(got) == len(want) and bool(np.allclose(got, want, rtol=1e-6, atol=1e-9))

    if ok(booster):
        return booster
    if len(want) == 1:
        param["base_score"] = repr(want[0])
        booster = xgb.Booster()
        booster.load_model(bytearray(json.dumps(model), "utf-8"))
        if ok(booster):
            return booster
    raise BundleIntegrityError(f"{p.name}: XGBoost {xgb.__version__} does not read this file's base_score ({param['base_score']}); it was "
                               "written by another version. Use the version that fitted the model.")


def _made_up_tokens(shape: tuple[int, ...], n_vocab: int, rng: np.random.Generator) -> np.ndarray:
    """Random token ids with about half the places empty (id 3), and the first row empty."""
    t = rng.integers(4, max(5, n_vocab), size=shape)
    t[rng.random(shape) < 0.5] = 3
    t[0] = 3
    return t


def load_torchscript(path: str | Path) -> Any:
    """The TorchScript network at ``path``, on the CPU in eval mode. A file that is not TorchScript is refused, never unpickled: a pickle can
    run code when it is opened, and the bundle's hashes only show that the file has not changed since it was packed."""
    import torch

    p = Path(path)
    load = getattr(getattr(torch, "jit", None), "load", None)
    if load is None:
        raise ImportError(f"{p.name}: PyTorch {torch.__version__} cannot open TorchScript files (support was removed in 2.16). Score this "
                          "bundle with torch<2.16, or save the model again as ONNX.")
    try:
        return load(str(p), map_location="cpu").eval()
    except (RuntimeError, ValueError) as exc:
        raise BundleIntegrityError(f"{p.name} is not a TorchScript file that PyTorch {torch.__version__} can open. Pickled PyTorch models are "
                                   "refused, because opening one can run code.") from exc


@dataclass
class _Component:
    name: str
    kind: str
    path: Path
    weight: float
    options: dict[str, Any]
    _model: Any = None

    def predict(self, X: np.ndarray, feature_names: list[str], X_seq: np.ndarray | None = None) -> np.ndarray:
        if self.kind == "logistic":
            if self._model is None:
                spec = json.loads(self.path.read_text(encoding="utf-8"))
                coef = np.asarray(spec["coef"], dtype="float64")
                if coef.shape[0] != len(feature_names):
                    raise BundleIntegrityError(f"{self.path.name}: {coef.shape[0]} coefficients for {len(feature_names)} features.")
                self._model = (float(spec.get("intercept", 0.0)), coef,
                               np.asarray(spec.get("mean", np.zeros_like(coef)), dtype="float64"),
                               np.asarray(spec.get("scale", np.ones_like(coef)), dtype="float64"))
            b, coef, mean, scale = self._model
            return _sigmoid(((X - mean) / scale) @ coef + b)
        if self.kind == "xgboost_json":
            try:
                import xgboost as xgb
            except ImportError as exc:
                raise ImportError("xgboost is required for 'xgboost_json' components: pip install 'omop-duck-db[bundle]'") from exc
            if self._model is None:
                self._model = load_xgboost_model(self.path)
            return np.asarray(self._model.predict(xgb.DMatrix(X, feature_names=None)), dtype="float64")
        if self.kind == "onnx":
            try:
                import onnxruntime as ort
            except ImportError as exc:
                raise ImportError("onnxruntime is required for 'onnx' components: pip install 'omop-duck-db[bundle]'") from exc
            if self._model is None:
                self._model = ort.InferenceSession(str(self.path), providers=["CPUExecutionProvider"])
            sess = self._model
            outs = sess.run(None, {sess.get_inputs()[0].name: X.astype("float32")})
            names = [o.name for o in sess.get_outputs()]
            out = outs[names.index("probabilities")] if "probabilities" in names else outs[-1]
            if isinstance(out, list):  # ZipMap
                out = np.array([[d[k] for k in sorted(d)] for d in out])
            out = np.asarray(out, dtype="float64")
            return out[:, -1] if out.ndim == 2 and out.shape[1] > 1 else out.reshape(-1)
        if self.kind in ("torchscript", "deep_residual"):
            try:
                import torch
            except ImportError as exc:
                raise ImportError("torch is required for torchscript / deep_residual components.") from exc
            if self._model is None:
                self._model = load_torchscript(self.path)
            inp_data = X_seq if (self.options.get("input") in ("sequence_tensor", "tensor") and X_seq is not None) else X
            with torch.no_grad():
                inp_tensor = torch.as_tensor(inp_data, dtype=torch.float32)
                out = self._model(inp_tensor)
                if hasattr(out, "logits"):
                    out = out.logits
                out = out.detach().cpu().numpy().astype("float64").reshape(-1)
            return _sigmoid(out) if self.options.get("output", "prob") == "logit" else out
        raise BundleIntegrityError(f"unknown component kind {self.kind!r}")

    def _predict_dense_tokens(self, X: np.ndarray, X_seq: np.ndarray | None) -> np.ndarray:
        try:
            import torch
        except ImportError as exc:  # pragma: no cover - torch is installed wherever a token bundle is built
            raise ImportError("torch is required for stay-token components: pip install 'omop-duck-db[deep]'") from exc
        if X_seq is None:
            raise ValueError(f"component {self.name!r} needs the stays' intra-stay tokens (X_seq): see omop_etl.blend_bundle.bundle_stay_tokens.")
        tok = np.asarray(X_seq)
        shape = tuple(int(v) for v in self.options.get("token_shape", tok.shape[1:]))
        if tok.ndim != 3 or tok.shape[0] != X.shape[0] or tuple(tok.shape[1:]) != shape:
            raise ValueError(f"component {self.name!r}: tokens must be (N={X.shape[0]}, {shape[0]}, {shape[1]}); got {tok.shape}.")
        if self._model is None:
            self._model = load_torchscript(self.path)
        out = []
        with torch.no_grad():
            for i in range(0, len(X), 4096):
                xb = torch.as_tensor(np.ascontiguousarray(X[i:i + 4096]), dtype=torch.float64)
                tb = torch.as_tensor(np.ascontiguousarray(tok[i:i + 4096]), dtype=torch.int64)
                out.append(self._model(xb, tb).detach().cpu().numpy().astype("float64").reshape(-1))
        p = np.concatenate(out) if out else np.zeros(0)
        return _sigmoid(p) if self.options.get("output", "prob") == "logit" else p

    def predict_calibrated(self, X: np.ndarray, feature_names: list[str], X_seq: np.ndarray | None = None) -> np.ndarray:
        """The component's probability after its own ``calibration`` (if any)."""
        if self.options.get("input") == "dense_tokens":
            p = self._predict_dense_tokens(X, X_seq)
        else:
            p = self.predict(X, feature_names, X_seq=X_seq)
        cal = self.options.get("calibration")
        if cal:
            if cal.get("method") != "platt":
                raise BundleIntegrityError(f"component {self.name!r}: only 'platt' component calibration is supported.")
            p = _sigmoid(float(cal["slope"]) * _logit(p) + float(cal["intercept"]))
        return np.asarray(p, dtype="float64")


@dataclass
class ModelBundle:
    path: Path
    manifest: dict[str, Any]
    feature_spec: dict[str, Any]
    components: list[_Component]
    calibration: dict[str, Any] | None = None
    risk_tiers: list[dict[str, Any]] = field(default_factory=lambda: list(DEFAULT_RISK_TIERS))

    @property
    def feature_names(self) -> list[str]:
        return [f["name"] for f in self.feature_spec["features"]]

    @property
    def needs_tokens(self) -> bool:
        """True when a component reads the stays' intra-stay tokens (``"input": "dense_tokens"``)."""
        return any(c.options.get("input") == "dense_tokens" for c in self.components)

    @property
    def token_shape(self) -> tuple[int, int] | None:
        for c in self.components:
            if c.options.get("input") == "dense_tokens" and c.options.get("token_shape"):
                return tuple(int(v) for v in c.options["token_shape"])  # type: ignore[return-value]
        return None

    @property
    def vocabulary_path(self) -> Path | None:
        for c in self.components:
            if c.options.get("vocabulary"):
                return self.path / str(c.options["vocabulary"])
        return None

    def made_up_inputs(self, rows: int, seed: int = 1) -> dict[str, Any]:
        """Made-up values of everything :meth:`predict_proba` needs besides the features, for checks without patient data."""
        if not self.needs_tokens:
            return {}
        if self.vocabulary_path is None or self.token_shape is None:
            raise BundleIntegrityError("a stay-token component lacks its vocabulary or token_shape.")
        n_vocab = len(json.loads(self.vocabulary_path.read_text(encoding="utf-8"))["tokens"])
        return {"X_seq": _made_up_tokens((rows, *self.token_shape), n_vocab, np.random.default_rng(seed))}

    def predict_proba(self, X: np.ndarray, X_seq: np.ndarray | None = None) -> np.ndarray:
        """Blend + calibrate a matrix already ordered as ``feature_names``. NaN are refused unless the spec says ``"missing": "native"``:
        trees fitted on filled values score NaN without complaint, and wrongly. :func:`score_cohort` fills them from the feature spec."""
        if self.feature_spec.get("missing") != "native":
            bad = np.isnan(np.asarray(X, dtype="float64")).any(axis=0)
            if bad.any():
                names = [n for n, b in zip(self.feature_names, bad) if b]
                raise ValueError(f"{len(names)} feature(s) have missing values, e.g. {names[:3]}: predict_proba() needs them filled with the "
                                 "feature spec's 'impute' values. Use score_cohort(), which does that.")
        w = np.array([c.weight for c in self.components], dtype="float64")
        p = sum(wi * c.predict_calibrated(X, self.feature_names, X_seq=X_seq) for wi, c in zip(w, self.components)) / w.sum()
        cal = self.calibration
        if cal:
            m = cal.get("method")
            if m == "platt":
                p = _sigmoid(float(cal["slope"]) * _logit(p) + float(cal["intercept"]))
            elif m == "isotonic":
                p = np.interp(p, np.asarray(cal["x"], dtype="float64"), np.asarray(cal["y"], dtype="float64"))
            else:
                raise BundleIntegrityError(f"unknown calibration method {m!r}")
        return np.asarray(p, dtype="float64")

    def tier(self, prob: np.ndarray) -> np.ndarray:
        tiers = sorted(self.risk_tiers, key=lambda t: t["min"])
        mins = np.array([t["min"] for t in tiers], dtype="float64")
        idx = np.clip(np.searchsorted(mins, prob, side="right") - 1, 0, len(tiers) - 1)
        return np.array([tiers[i]["name"] for i in idx], dtype=object)


def load_model_bundle(path: str | Path, *, verify: bool = True) -> ModelBundle:
    """Loads and verifies a bundle directory. Hash mismatches, unlisted or pickle-like files raise
    :class:`BundleIntegrityError`. ``verify=False`` is intentionally not exposed for pickles: it only skips hashing."""
    root = Path(path)
    mp = root / "manifest.json"
    if not mp.is_file():
        raise BundleIntegrityError(f"{root}: manifest.json not found.")
    manifest = json.loads(mp.read_text(encoding="utf-8"))
    for key in ("name", "version", "feature_spec_sha256", "model_sha256"):
        if key not in manifest:
            raise BundleIntegrityError(f"manifest.json lacks '{key}'.")
    bad = [p.name for p in root.iterdir() if p.is_file() and p.suffix.lower() in _FORBIDDEN_SUFFIXES]
    if bad:
        raise BundleIntegrityError(f"Refusing bundle with pickle-like / opaque binary files: {bad}")
    spec_path = root / "feature_spec.json"
    if verify and not hmac.compare_digest(sha256_file(spec_path), manifest["feature_spec_sha256"]):
        raise BundleIntegrityError("feature_spec.json hash does not match manifest.json (tampered or stale).")
    spec = load_feature_spec(spec_path)
    blend_path = root / "blend.json"
    blend = json.loads(blend_path.read_text(encoding="utf-8")) if blend_path.is_file() else None
    listed: dict[str, str] = dict(manifest["model_sha256"])
    if blend is not None:
        if blend_path.name not in listed:
            raise BundleIntegrityError("blend.json is not listed in manifest model_sha256.")
        if verify and not hmac.compare_digest(sha256_file(blend_path), listed[blend_path.name]):
            raise BundleIntegrityError("blend.json hash does not match manifest.json.")
    for f, digest in listed.items():  # every listed file (components, blend.json, vocabularies) must exist and match
        if "/" in f or "\\" in f or f.startswith("."):
            raise BundleIntegrityError(f"listed file {f!r} must be a plain file name inside the bundle.")
        if not (root / f).is_file():
            raise BundleIntegrityError(f"listed file {f!r} is missing.")
        if verify and not hmac.compare_digest(sha256_file(root / f), digest):
            raise BundleIntegrityError(f"{f}: SHA-256 mismatch with manifest.json (file changed after packaging).")
    comps_cfg = (blend or {}).get("components")
    if not comps_cfg:
        raise BundleIntegrityError("blend.json must list at least one component.")
    comps: list[_Component] = []
    for c in comps_cfg:
        f = str(c["file"])
        if "/" in f or "\\" in f or f.startswith("."):
            raise BundleIntegrityError(f"component file {f!r} must be a plain file name inside the bundle.")
        fp = root / f
        if f not in listed:
            raise BundleIntegrityError(f"component {f!r} is not listed in manifest model_sha256.")
        if not fp.is_file():
            raise BundleIntegrityError(f"component file {f!r} is missing.")
        if verify and not hmac.compare_digest(sha256_file(fp), listed[f]):
            raise BundleIntegrityError(f"{f}: SHA-256 mismatch with manifest.json (file changed after packaging).")
        kind = c["kind"]
        if kind not in _KIND_SUFFIX or not f.lower().endswith(_KIND_SUFFIX[kind]):
            raise BundleIntegrityError(f"component {f!r} is not a valid '{kind}' file.")
        w = float(c.get("weight", 1.0))
        if not np.isfinite(w) or w <= 0:
            raise BundleIntegrityError(f"component {f!r}: weight must be > 0.")
        if c.get("input") == "dense_tokens":
            if kind != "torchscript":
                raise BundleIntegrityError(f"component {f!r}: 'dense_tokens' input needs a 'torchscript' component.")
            voc = c.get("vocabulary")
            if not voc or str(voc) not in listed:
                raise BundleIntegrityError(f"component {f!r}: its vocabulary file must be named and listed in manifest model_sha256.")
            shp = c.get("token_shape")
            if not (isinstance(shp, list) and len(shp) == 2 and all(int(v) > 0 for v in shp)):
                raise BundleIntegrityError(f"component {f!r}: token_shape must be [days, tokens_per_day].")
        comps.append(_Component(c.get("name", f), kind, fp, w, {k: v for k, v in c.items() if k not in
                                                                ("name", "kind", "file", "weight")}))
    return ModelBundle(root, manifest, spec, comps, (blend or {}).get("calibration"),
                       (blend or {}).get("risk_tiers") or list(DEFAULT_RISK_TIERS))


def score_cohort(
    bundle: ModelBundle | str | Path,
    features: pd.DataFrame | str | Path,
    *,
    key_columns: Sequence[str] | None = None,
    on_violation: str = "raise",
    return_validation: bool = False,
    X_seq: np.ndarray | None = None,
    check_concepts: Any = None,
    unit_check: bool = False,
    empty_check: str = "raise",
    empty_min_rows: int = 20,
) -> pd.DataFrame | tuple[pd.DataFrame, FeatureValidationReport]:
    """Scores a feature table (DataFrame, ``.parquet`` or ``.csv``) with a bundle.

    Returns the key columns (default: non-feature columns ending in ``_id``), ``prob`` and ``risk_tier``. The frame is
    validated against the bundle's feature contract first (``on_violation`` raise|clip|nullify, see
    :func:`omop_etl.feature_contract.validate_feature_frame`); remaining NaN are filled with each feature's ``impute``
    value (error if a NaN has none), unless the spec says ``"missing": "native"`` (0.49.0, :func:`omop_etl.blend_bundle.compose_components_bundle`):
    then NaN reach the components, which handle them as they did in training.

    ``check_concepts`` (a DuckDB connection, a registry mapping or a registry JSON file) first checks the custom concept ids recorded in the
    bundle's feature spec against this site's (:func:`omop_etl.bundle_concepts.validate_bundle_concepts`) and raises on a mismatch.
    ``unit_check=True`` warns when a lab's median is >3x off the reference median (:func:`omop_etl.unit_guard.check_unit_sanity`).

    ``empty_check`` (raise|warn|off): a feature whose ``missing_share`` in the spec (training) is at most 0.5 but that is missing in
    every scored row (at least ``empty_min_rows`` rows) means its source table did not reach the frame, for example an extra-feature
    table that was not joined; imputing the whole column would score silently wrong. Bundles without ``missing_share`` are not checked.
    """
    if empty_check not in ("raise", "warn", "off"):
        raise ValueError("empty_check must be 'raise', 'warn' or 'off'.")
    b = bundle if isinstance(bundle, ModelBundle) else load_model_bundle(bundle)
    if check_concepts is not None:
        from omop_etl.bundle_concepts import validate_bundle_concepts
        validate_bundle_concepts(b, check_concepts)
    if isinstance(features, (str, Path)):
        fp = Path(features)
        df = pd.read_parquet(fp) if fp.suffix.lower() == ".parquet" else pd.read_csv(fp)
    else:
        df = features
    if unit_check:  # before bounds clipping hides a mmol/L-vs-mg/dL feed
        from omop_etl.unit_guard import check_unit_sanity
        check_unit_sanity(df, warn=True)
    rep = validate_feature_frame(df, b.feature_spec, on_violation)
    X = rep.frame.copy()
    if empty_check != "off" and len(X) >= empty_min_rows:
        empty = [f["name"] for f in b.feature_spec["features"]
                 if f.get("missing_share") is not None and float(f["missing_share"]) <= 0.5 and X[f["name"]].isna().all()]
        if empty:
            extra = [n for n in empty if any(f["name"] == n and f.get("source") == "extra" for f in b.feature_spec["features"])]
            msg = (f"{len(empty)} feature(s) are missing in every scored row but were mostly filled in training "
                   f"({len(extra)} from an extra-feature table): {empty[:5]}. Was a feature table left out?")
            if empty_check == "raise":
                raise ValueError(msg)
            import warnings
            warnings.warn(msg, stacklevel=2)
    native = b.feature_spec.get("missing") == "native"  # 0.49.0: the components handle missing values themselves, as in training
    for f in ([] if native else b.feature_spec["features"]):
        n = f["name"]
        if X[n].isna().any():
            if f.get("impute") is None:
                raise ValueError(f"feature {n!r} has missing values and no 'impute' value in the feature spec.")
            X[n] = X[n].fillna(f["impute"])
    names = b.feature_names
    prob = b.predict_proba(X[names].to_numpy(dtype="float64"), X_seq=X_seq)
    keys = list(key_columns) if key_columns is not None else [c for c in df.columns if c.endswith("_id") and c not in names]
    out = df[keys].reset_index(drop=True).copy()
    out["prob"] = prob
    out["risk_tier"] = b.tier(prob)
    return (out, rep) if return_validation else out


def write_model_bundle(
    out_dir: str | Path,
    *,
    name: str,
    version: str,
    feature_spec: Mapping[str, Any],
    components: Sequence[Mapping[str, Any]],
    calibration: Mapping[str, Any] | None = None,
    risk_tiers: Sequence[Mapping[str, Any]] | None = None,
    license: str = "UNLICENSED",
    intended_use: str = "",
    extra_files: Sequence[Mapping[str, Any]] | None = None,
) -> Path:
    """Packages a bundle and writes ``manifest.json`` with the hashes.

    Each component is ``{"name", "kind", "weight", "file": <existing path to copy> | "content": <dict for logistic>,
    "filename": <name inside the bundle>}``, optionally with ``output``, ``calibration``, ``input``, ``token_shape`` and ``vocabulary``
    (0.47.0). ``extra_files`` (0.47.0) are ``{"file": <path>, "filename": <name>}`` copied in and hash-listed (a vocabulary).
    """
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    spec = load_feature_spec(dict(feature_spec))
    (out / "feature_spec.json").write_text(strict_dumps(spec, indent=2, sort_keys=True), encoding="utf-8")
    blend_comps = []
    for c in components:
        fname = c["filename"]
        if "content" in c:
            (out / fname).write_text(strict_dumps(c["content"], indent=2, sort_keys=True), encoding="utf-8")
        else:
            shutil.copyfile(c["file"], out / fname)
        blend_comps.append({"name": c.get("name", fname), "kind": c["kind"], "file": fname, "weight": c.get("weight", 1.0),
                            **{k: c[k] for k in ("output", "calibration", "input", "token_shape", "vocabulary") if c.get(k) is not None}})
    extras = []
    for e in extra_files or []:
        shutil.copyfile(e["file"], out / e["filename"])
        extras.append(str(e["filename"]))
    blend = {"components": blend_comps, "calibration": dict(calibration) if calibration else None,
             "risk_tiers": [dict(t) for t in (risk_tiers or DEFAULT_RISK_TIERS)]}
    (out / "blend.json").write_text(strict_dumps(blend, indent=2, sort_keys=True), encoding="utf-8")
    hashes = {c["file"]: sha256_file(out / c["file"]) for c in blend_comps}
    hashes.update({f: sha256_file(out / f) for f in extras})
    hashes["blend.json"] = sha256_file(out / "blend.json")
    manifest = {
        "bundle_schema_version": BUNDLE_SCHEMA_VERSION, "name": name, "version": version,
        "created": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
        "feature_spec_sha256": sha256_file(out / "feature_spec.json"), "model_sha256": hashes,
        "license": license, "intended_use": intended_use,
    }
    (out / "manifest.json").write_text(strict_dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")
    return out


def export_to_onnx(bundle: ModelBundle | str | Path, output_path: str | Path, *, opset: int = 13) -> Path:
    """Serialise a bundle to one standalone ONNX file for C++ / Java / Go / .NET runtimes (no Python at scoring time).

    The graph takes ``float32 [N, n_features]`` in ``bundle.feature_names`` order and returns ``probabilities``
    (``float32 [N, 1]``) - the same blended, calibrated probability as :meth:`ModelBundle.predict_proba`. Supported:

    * ``logistic`` components (any number, weighted blend) with ``platt`` calibration or none - needs only ``onnx``;
    * a single ``onnx`` component with no calibration (copied through);
    * a single ``xgboost_json`` component with no calibration (needs ``onnxmltools``).

    Anything else (isotonic calibration, torchscript, mixed blends) raises ``NotImplementedError`` rather than
    exporting a model whose output differs from the bundle's. Feature validation (bounds clipping, imputation) is *not*
    in the graph: ``<output>.features.json`` beside it lists the ordered features with their bounds and ``impute``
    values, and the risk tiers, for the host to apply. The graph also carries ``feature_names`` / ``risk_tiers`` as
    ONNX metadata. Returns the written path.
    """
    b = bundle if isinstance(bundle, ModelBundle) else load_model_bundle(bundle)
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    cal = b.calibration
    method = (cal or {}).get("method")
    kinds = {c.kind for c in b.components}
    if method not in (None, "platt"):
        raise NotImplementedError(f"ONNX export of {method!r} calibration is not supported.")
    if b.needs_tokens or any(c.options.get("calibration") for c in b.components):
        raise NotImplementedError("ONNX export of stay-token components or per-component calibration is not supported.")
    names = b.feature_names

    if kinds == {"logistic"}:
        try:
            import onnx
            from onnx import TensorProto, helper, numpy_helper
        except ImportError as exc:
            raise ImportError("onnx is required for export_to_onnx: pip install onnx") from exc
        nodes, inits = [], []

        def const(name, arr):
            inits.append(numpy_helper.from_array(np.asarray(arr, dtype=np.float32), name))
            return name

        probs, weights = [], []
        for i, c in enumerate(b.components):
            spec = json.loads(c.path.read_text(encoding="utf-8"))
            coef = np.asarray(spec["coef"], dtype="float64")
            if coef.shape[0] != len(names):
                raise BundleIntegrityError(f"{c.path.name}: {coef.shape[0]} coefficients for {len(names)} features.")
            mean = np.asarray(spec.get("mean", np.zeros_like(coef)), dtype="float64")
            scale = np.asarray(spec.get("scale", np.ones_like(coef)), dtype="float64")
            w_eff = coef / scale  # ((x - mean) / scale) @ coef + b  ==  x @ w_eff + (b - mean @ w_eff)
            bias = float(spec.get("intercept", 0.0)) - float(mean @ w_eff)
            nodes += [helper.make_node("MatMul", ["X", const(f"W{i}", w_eff.reshape(-1, 1))], [f"z{i}"]),
                      helper.make_node("Add", [f"z{i}", const(f"b{i}", [bias])], [f"zb{i}"]),
                      helper.make_node("Sigmoid", [f"zb{i}"], [f"p{i}"])]
            probs.append(f"p{i}")
            weights.append(c.weight)
        wsum = float(sum(weights))
        acc = None
        for i, (pn, w) in enumerate(zip(probs, weights)):
            nodes.append(helper.make_node("Mul", [pn, const(f"w{i}", [w / wsum])], [f"wp{i}"]))
            if acc is None:
                acc = f"wp{i}"
            else:
                nodes.append(helper.make_node("Add", [acc, f"wp{i}"], [f"acc{i}"]))
                acc = f"acc{i}"
        if method == "platt":  # sigmoid(slope * logit(clip(p)) + intercept)
            nodes += [helper.make_node("Clip", [acc, const("eps", [1e-7]), const("one_m_eps", [1 - 1e-7])], ["pc"]),
                      helper.make_node("Sub", [const("one", [1.0]), "pc"], ["q"]),
                      helper.make_node("Div", ["pc", "q"], ["odds"]),
                      helper.make_node("Log", ["odds"], ["lg"]),
                      helper.make_node("Mul", ["lg", const("slope", [float(cal["slope"])])], ["ls"]),
                      helper.make_node("Add", ["ls", const("icpt", [float(cal["intercept"])])], ["lc"]),
                      helper.make_node("Sigmoid", ["lc"], ["probabilities"])]
        else:
            nodes.append(helper.make_node("Identity", [acc], ["probabilities"]))
        graph = helper.make_graph(
            nodes, "omop_duck_db_bundle",
            [helper.make_tensor_value_info("X", TensorProto.FLOAT, ["N", len(names)])],
            [helper.make_tensor_value_info("probabilities", TensorProto.FLOAT, ["N", 1])], inits)
        model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", opset)])
        model.ir_version = min(model.ir_version, 8)
        for k, v in (("feature_names", json.dumps(names)), ("risk_tiers", json.dumps(b.risk_tiers)),
                     ("bundle_name", str(b.manifest.get("name"))), ("bundle_version", str(b.manifest.get("version")))):
            entry = model.metadata_props.add()
            entry.key, entry.value = k, v
        onnx.checker.check_model(model)
        out.write_bytes(model.SerializeToString())
    elif len(b.components) == 1 and cal is None and kinds == {"onnx"}:
        shutil.copyfile(b.components[0].path, out)
    elif len(b.components) == 1 and cal is None and kinds == {"xgboost_json"}:
        try:
            import onnxmltools
            import xgboost as xgb
            from onnxmltools.convert.common.data_types import FloatTensorType
        except ImportError as exc:
            raise ImportError("onnxmltools and xgboost are required to export xgboost_json: "
                              "pip install onnxmltools xgboost") from exc
        clf = xgb.XGBClassifier()
        clf.load_model(load_xgboost_model(b.components[0].path).save_raw("json"))
        clf.get_booster().feature_names = [f"f{i}" for i in range(len(names))]
        onnxmltools.utils.save_model(
            onnxmltools.convert_xgboost(clf, initial_types=[("X", FloatTensorType([None, len(names)]))]), str(out))
    else:
        raise NotImplementedError("export_to_onnx supports logistic blends (optionally Platt-calibrated), or a single "
                                  f"uncalibrated onnx / xgboost_json component; this bundle has {sorted(kinds)} "
                                  f"with calibration {method!r}.")
    sidecar = out.with_name(out.name + ".features.json")
    sidecar.write_text(strict_dumps({"features": b.feature_spec["features"], "risk_tiers": b.risk_tiers,
                                     "input": "X", "output": "probabilities"}, indent=2, sort_keys=True), encoding="utf-8")
    return out


def explain_rows(bundle: ModelBundle | str | Path, features: pd.DataFrame, *, top_k: int = 5) -> list[list[dict[str, Any]]]:
    """Local, model-agnostic risk-driver attribution for each row of a feature table.

    Each feature is swapped for its reference value (the feature spec's ``impute``, else 0) and the change in the
    final calibrated probability is the feature's ``impact`` (positive = pushes risk up). It is exact for any
    component kind (logistic, xgboost, onnx, torch) because it only calls ``predict_proba``; it is a one-at-a-time
    occlusion, not interaction-aware TreeSHAP. Returns, per row, the ``top_k`` drivers by absolute impact.
    """
    b = bundle if isinstance(bundle, ModelBundle) else load_model_bundle(bundle)
    if b.needs_tokens:
        raise NotImplementedError("explain_rows does not occlude stay tokens: this bundle has a stay-token component.")
    names = b.feature_names
    spec = {f["name"]: f for f in b.feature_spec["features"]}
    ref = np.array([float(spec[n].get("impute") if spec[n].get("impute") is not None else 0.0) for n in names])
    X = features[names].to_numpy(dtype="float64")
    base = b.predict_proba(X)
    deltas = np.zeros_like(X)
    for j in range(len(names)):
        Xo = X.copy()
        Xo[:, j] = ref[j]
        deltas[:, j] = base - b.predict_proba(Xo)
    out = []
    for i in range(X.shape[0]):
        order = np.argsort(-np.abs(deltas[i]))[:top_k]
        out.append([{"feature": spec[names[j]].get("label") or names[j], "name": names[j], "value": float(X[i, j]),
                     "impact": float(deltas[i, j])} for j in order if deltas[i, j] != 0.0])
    return out
