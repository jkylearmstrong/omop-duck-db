"""Blend bundles: a tree champion and an intra-stay sequence network scored as one hash-verified bundle (champion v2, 0.47.0).

Stage 2 on the DGX Spark found that the champion XGBoost blended with the sequence network of deep arm B (index-stay tokens only, no
prior visits) passes the promotion gate. This module turns that blend into a :mod:`omop_etl.model_bundle` bundle the registry can hold:

* :func:`export_seq_scorer` rebuilds the fitted sequence networks (one per seed, captured with ``make_mlp_fit_predict(capture=...)``)
  as one TorchScript file that takes the dense features and the stay's tokens and returns the seed-averaged probability. Imputation
  columns and scaling are inside it; the per-stay token table the networks trained on is **not** (only weights).
* :func:`compose_blend_bundle` writes the bundle: the champion's own XGBoost component (copied from its bundle, keeping its prevalence
  calibration as a component calibration and its feature spec), the sequence component with its own prevalence calibration, the token
  vocabulary (hash-listed), fixed weights, and capacity risk tiers.
* :func:`choose_blend_weight` picks the champion's weight on a grid from probabilities of a tuning slice (never the held-out stays).
* :func:`export_tabm_scorer` (0.49.0) does the same for captured ``arch="tabm"`` networks (dense features only), and
  :func:`export_xgboost_components` writes captured early-stopped XGBoost boosters (:func:`omop_etl.gbm_models.make_gbm_fit_predict`).
* :func:`compose_components_bundle` (0.49.0) writes a bundle from any list of such components with fixed weights, for champion v3 (tree
  seeds + TabM + sequence network on the study features plus extra-feature tables). Its feature spec says ``"missing": "native"``: every
  component handles missing values itself, as it did in training (XGBoost natively, the networks with their own medians), so
  :func:`omop_etl.model_bundle.score_cohort` passes NaN through instead of filling it.
* :func:`bundle_stay_tokens` tokenises new stays with the bundle's vocabulary (unseen concepts become ``[UNK]``), for scoring.

A blend bundle holds weights fitted on patient data: keep it private, like every bundle.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np

__all__ = ["export_seq_scorer", "export_tabm_scorer", "export_xgboost_components", "compose_blend_bundle", "compose_components_bundle",
           "choose_blend_weight", "bundle_stay_tokens", "BlendBundleError"]

PAD, UNK = 3, 4


class BlendBundleError(RuntimeError):
    """The captured networks, the champion bundle and the vocabulary do not fit together."""


def _build_scorer(captures: Sequence[Mapping[str, Any]], n_features: int):
    import torch
    from torch import nn

    class _Seq(nn.Module):
        def __init__(self, n_emb: int, d_token: int, days: int, d_model: int):
            super().__init__()
            self.emb = nn.Embedding(n_emb, d_token, padding_idx=PAD)
            self.day = nn.Embedding(days, d_token)
            self.gru = nn.GRU(d_token, d_model, batch_first=True)

    class _Member(nn.Module):
        """One seed of the arch='seq' network of :func:`omop_etl.deep_models.make_mlp_fit_predict`, eval mode, tokens as an input."""

        def __init__(self, cap: Mapping[str, Any]):
            super().__init__()
            cfg = cap["config"]
            keep = np.flatnonzero(np.asarray(cap["keep"], dtype=bool))
            self.register_buffer("keep", torch.as_tensor(keep, dtype=torch.int64))
            self.register_buffer("med", torch.as_tensor(np.asarray(cap["med"], dtype="float64")))
            self.register_buffer("mu", torch.as_tensor(np.asarray(cap["mu"], dtype="float64")))
            self.register_buffer("sd", torch.as_tensor(np.asarray(cap["sd"], dtype="float64")))
            self.n_vocab = int(cfg["vocab"])
            self.pad_id, self.unk_id = int(PAD), int(UNK)
            n_emb = self.n_vocab + (1 if cfg["with_mask"] else 0)
            h = int(cfg["hidden"][0]) if cfg["hidden"] else 128
            self.seq = _Seq(n_emb, int(cfg["d_token"]), int(cfg["days"]), int(cfg["d_model"]))
            self.dense = nn.Sequential(nn.Linear(len(keep), h), nn.ReLU(), nn.Dropout(0.0))
            self.head = nn.Sequential(nn.Linear(h + int(cfg["d_model"]), h), nn.ReLU(), nn.Dropout(0.0), nn.Linear(h, 1))
            state = {k: v for k, v in cap["state"].items()}
            missing, unexpected = self.load_state_dict({**state, "keep": self.keep, "med": self.med, "mu": self.mu, "sd": self.sd}, strict=False)
            if missing or unexpected:
                raise BlendBundleError(f"captured weights do not fit the scorer: missing {missing}, unexpected {unexpected}.")

        def forward(self, x: torch.Tensor, t: torch.Tensor) -> torch.Tensor:
            xk = x.index_select(1, self.keep)
            xk = torch.where(torch.isnan(xk), self.med.unsqueeze(0).expand_as(xk), xk)  # 0.49.0: raw features with NaN, as in training
            z = ((xk - self.mu) / self.sd).to(torch.float32)
            t = torch.where((t >= self.n_vocab) | (t < 0), torch.full_like(t, self.unk_id), t)
            m = t != self.pad_id
            mf = m.to(torch.float32)
            e = (self.seq.emb(t) * mf.unsqueeze(-1)).sum(2) / mf.sum(2).clamp(min=1.0).unsqueeze(-1) + self.seq.day.weight.unsqueeze(0)
            out, _ = self.seq.gru(e)
            valid = m.any(2).unsqueeze(-1).to(out.dtype)
            pool = (out * valid).sum(1) / valid.sum(1).clamp(min=1.0)
            return torch.sigmoid(self.head(torch.cat([self.dense(z), pool], dim=1)).squeeze(1))

    class _Scorer(nn.Module):
        """Mean probability of the seeds (as ``scripts/run_challenger.py`` averages them), before any prevalence step."""

        def __init__(self):
            super().__init__()
            self.members = nn.ModuleList([_Member(c) for c in captures])
            self.n_features = int(n_features)

        def forward(self, x: torch.Tensor, t: torch.Tensor) -> torch.Tensor:
            if x.size(1) != self.n_features:
                raise ValueError("wrong number of dense features")
            acc = torch.zeros(x.size(0), dtype=torch.float32, device=x.device)
            for mem in self.members:
                acc = acc + mem(x, t)
            return acc / float(len(self.members))

    return _Scorer().eval()


def export_seq_scorer(captures: Sequence[Mapping[str, Any]], path: str | Path, *, n_features: int,
                      impute: Sequence[float] | None = None, tol: float = 1e-9) -> Path:
    """Write the captured arch='seq' networks as one TorchScript file at ``path`` (``model(x float64 [N, n_features], tokens int64
    [N, days, tokens_per_day]) -> probability``). With ``impute`` (the bundle's per-feature fill values) each network's fitted medians
    must equal them on the columns it kept, so the bundle's imputation is the network's own; else :class:`BlendBundleError`."""
    import torch

    if not captures:
        raise BlendBundleError("no captured networks.")
    if any(c.get("arch") != "seq" for c in captures):
        raise BlendBundleError("only arch='seq' networks are exported (index-stay tokens only).")
    shapes = {(c["config"]["days"], c["config"]["tokens_per_day"], c["config"]["vocab"]) for c in captures}
    if len(shapes) != 1:
        raise BlendBundleError("the captured networks do not share one token shape and vocabulary.")
    for c in captures:
        if len(c["keep"]) != n_features:
            raise BlendBundleError(f"a network was fitted on {len(c['keep'])} features, not {n_features}.")
        if impute is not None:
            keep = np.asarray(c["keep"], dtype=bool)
            diff = np.abs(np.asarray(c["med"], dtype="float64") - np.asarray(impute, dtype="float64")[keep])
            if diff.size and float(diff.max()) > tol:
                raise BlendBundleError(f"a network's medians differ from the bundle's imputation values (max |diff| {float(diff.max()):.3g}): "
                                       "they were fitted on different training rows.")
    import warnings

    with warnings.catch_warnings():  # torch >= 2.10 marks TorchScript deprecated; it is still the bundle's loadable, pickle-free format
        warnings.simplefilter("ignore", FutureWarning)
        scripted = torch.jit.script(_build_scorer(captures, n_features))
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    scripted.save(str(out))
    return out


def _build_tabm_scorer(captures: Sequence[Mapping[str, Any]], n_features: int):
    import torch
    from torch import nn

    class _Member(nn.Module):
        """One seed of the arch='tabm' network of :func:`omop_etl.deep_models.make_mlp_fit_predict`, eval mode, NaN filled with its medians."""

        def __init__(self, cap: Mapping[str, Any]):
            super().__init__()
            keep = np.flatnonzero(np.asarray(cap["keep"], dtype=bool))
            self.register_buffer("keep", torch.as_tensor(keep, dtype=torch.int64))
            self.register_buffer("med", torch.as_tensor(np.asarray(cap["med"], dtype="float64")))
            self.register_buffer("mu", torch.as_tensor(np.asarray(cap["mu"], dtype="float64")))
            self.register_buffer("sd", torch.as_tensor(np.asarray(cap["sd"], dtype="float64")))
            st = cap["state"]
            kk, n_in = (int(v) for v in st["r"].shape)
            if n_in != len(keep):
                raise BlendBundleError(f"a TabM network takes {n_in} inputs but kept {len(keep)} columns.")
            self.r = nn.Parameter(torch.zeros(kk, n_in))
            layers: list[Any] = []
            w = n_in
            for h in cap["config"]["hidden"]:
                layers += [nn.Linear(w, int(h)), nn.ReLU(), nn.Dropout(0.0)]
                w = int(h)
            self.body = nn.Sequential(*layers)
            self.w_out = nn.Parameter(torch.zeros(kk, w))
            self.b_out = nn.Parameter(torch.zeros(kk))
            missing, unexpected = self.load_state_dict({**st, "keep": self.keep, "med": self.med, "mu": self.mu, "sd": self.sd}, strict=False)
            if missing or unexpected:
                raise BlendBundleError(f"captured TabM weights do not fit the scorer: missing {missing}, unexpected {unexpected}.")

        def forward(self, x: torch.Tensor) -> torch.Tensor:
            xk = x.index_select(1, self.keep)
            xk = torch.where(torch.isnan(xk), self.med.unsqueeze(0).expand_as(xk), xk)
            z = ((xk - self.mu) / self.sd).to(torch.float32)
            h = self.body(z.unsqueeze(1) * self.r.unsqueeze(0))
            return torch.sigmoid((h * self.w_out.unsqueeze(0)).sum(-1) + self.b_out.unsqueeze(0)).mean(1)

    class _Scorer(nn.Module):
        def __init__(self):
            super().__init__()
            self.members = nn.ModuleList([_Member(c) for c in captures])
            self.n_features = int(n_features)

        def forward(self, x: torch.Tensor) -> torch.Tensor:
            if x.size(1) != self.n_features:
                raise ValueError("wrong number of dense features")
            x = x.to(torch.float64)
            acc = torch.zeros(x.size(0), dtype=torch.float32, device=x.device)
            for mem in self.members:
                acc = acc + mem(x)
            return acc / float(len(self.members))

    return _Scorer().eval()


def export_tabm_scorer(captures: Sequence[Mapping[str, Any]], path: str | Path, *, n_features: int) -> Path:
    """Write captured ``arch="tabm"`` networks (one per seed) as one TorchScript file at ``path``: ``model(x [N, n_features], raw
    features, NaN allowed) -> seed-averaged probability`` before any prevalence step. Each network fills NaN with its own training
    medians and standardises as in training."""
    import warnings

    import torch

    if not captures:
        raise BlendBundleError("no captured networks.")
    if any(c.get("arch") != "tabm" for c in captures):
        raise BlendBundleError("export_tabm_scorer takes arch='tabm' networks only.")
    for c in captures:
        if len(c["keep"]) != n_features:
            raise BlendBundleError(f"a network was fitted on {len(c['keep'])} features, not {n_features}.")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", FutureWarning)
        scripted = torch.jit.script(_build_tabm_scorer(captures, n_features))
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    scripted.save(str(out))
    return out


def export_xgboost_components(captures: Sequence[Mapping[str, Any]], folder: str | Path, *, prefix: str = "gbdt_xgb") -> list[Path]:
    """Write captured early-stopped XGBoost boosters (``make_gbm_fit_predict(kind="xgboost", capture=...)``) as JSON files
    ``<prefix>_<seed>.json`` in ``folder``; returns their paths in capture order."""
    if not captures or any(c.get("kind") != "xgboost" for c in captures):
        raise BlendBundleError("export_xgboost_components takes captured kind='xgboost' boosters.")
    out = Path(folder)
    out.mkdir(parents=True, exist_ok=True)
    paths = []
    for i, c in enumerate(captures):
        fp = out / f"{prefix}_{c.get('random_state', i)}.json"
        fp.write_bytes(c["model_json"])
        paths.append(fp)
    return paths


def compose_components_bundle(out_dir: str | Path, components: Sequence[Mapping[str, Any]], feature_spec: Mapping[str, Any], *,
                              name: str = "readmission-30d", version: str = "3", risk_tiers: Sequence[Mapping[str, Any]] | None = None,
                              vocabulary: str | Path | None = None, intended_use: str | None = None) -> Path:
    """Write a bundle at ``out_dir`` from ``components`` (dicts with ``name``, ``kind`` (``xgboost_json`` or ``torchscript``), ``file``,
    ``filename``, ``weight`` > 0, optional ``calibration`` (platt) and, for a stay-token network, ``input="dense_tokens"`` and
    ``token_shape``). ``feature_spec`` is the study's spec (``features`` with ``name``, ``dtype``, ``impute``, ...); it is written with
    ``"missing": "native"``, so scoring passes missing values to the components, which handle them as in training. A ``vocabulary`` is
    required when a component reads tokens. No bundle-level calibration. The bundle is loaded back (hashes verified) before returning."""
    from omop_etl.model_bundle import load_model_bundle, write_model_bundle

    if not components:
        raise BlendBundleError("no components.")
    comps = []
    needs_tokens = False
    for c in components:
        if c.get("kind") not in ("xgboost_json", "torchscript"):
            raise BlendBundleError(f"component {c.get('name')!r}: kind must be 'xgboost_json' or 'torchscript'.")
        if not float(c.get("weight", 0)) > 0:
            raise BlendBundleError(f"component {c.get('name')!r}: weight must be positive.")
        d = {k: v for k, v in c.items() if v is not None}
        if c.get("input") == "dense_tokens":
            needs_tokens = True
            d["vocabulary"] = "intra_stay_vocabulary.json"
        comps.append(d)
    if needs_tokens and vocabulary is None:
        raise BlendBundleError("a component reads stay tokens: give the vocabulary.")
    spec = {**dict(feature_spec), "missing": "native"}
    extra = [{"file": str(vocabulary), "filename": "intra_stay_vocabulary.json"}] if needs_tokens else None
    write_model_bundle(out_dir, name=name, version=str(version), feature_spec=spec, components=comps, calibration=None,
                       risk_tiers=risk_tiers, license="UNLICENSED (private: fitted on patient data)",
                       intended_use=intended_use or "30-day readmission risk at discharge from an index inpatient stay; research and shadow scoring only.",
                       **({"extra_files": extra} if extra else {}))
    load_model_bundle(out_dir)
    return Path(out_dir)


def choose_blend_weight(y: Any, p_champion: Any, p_other: Any, *, grid: Sequence[float] | None = None) -> dict[str, Any]:
    """The champion's weight ``w`` (the other component gets ``1 - w``) with the highest AUROC of ``w * p_champion + (1 - w) * p_other``
    on the rows given; ties go to the weight nearest 0.5. Pass a **tuning slice** (for example the latest pre-cutoff stays from
    :func:`omop_etl.challenger.inner_cutoff`), never the held-out stays. Returns ``{"weight", "table"}`` (aggregate only)."""
    yv = np.asarray(y).astype(int)
    pa, pb = np.asarray(p_champion, dtype="float64"), np.asarray(p_other, dtype="float64")
    if not (yv.ndim == pa.ndim == pb.ndim == 1 and len(yv) == len(pa) == len(pb)):
        raise BlendBundleError(f"y, p_champion and p_other must be 1-D and the same length (got {len(yv)}, {len(pa)}, {len(pb)}).")
    if not set(np.unique(yv).tolist()) <= {0, 1}:
        raise BlendBundleError("y must be binary (0/1).")
    n_pos = int(yv.sum())
    if n_pos == 0 or n_pos == len(yv):
        raise BlendBundleError("the tuning slice holds only one outcome class, so AUROC is undefined and no weight can be chosen; "
                               "use a larger or later tuning slice that holds both events and non-events.")
    if not (np.isfinite(pa).all() and np.isfinite(pb).all()):
        raise BlendBundleError("p_champion and p_other must be finite (no NaN or inf).")
    grid = [round(float(g), 4) for g in (grid if grid is not None else np.linspace(0.0, 1.0, 11))]
    if not any(0.0 < g < 1.0 for g in grid):
        raise BlendBundleError(f"grid {grid} has no weight strictly between 0 and 1; a blend needs a positive weight on both parts.")
    if any(not 0.0 <= g <= 1.0 for g in grid):
        raise BlendBundleError(f"grid weights must lie in [0, 1] (got {grid}).")
    from sklearn.metrics import log_loss, roc_auc_score

    table = []
    for w in grid:
        p = np.clip(w * pa + (1 - w) * pb, 1e-7, 1 - 1e-7)
        table.append({"weight_champion": w, "auroc": float(roc_auc_score(yv, p)), "log_loss": float(log_loss(yv, p))})
    best = max(table, key=lambda r: (round(r["auroc"], 4), -abs(r["weight_champion"] - 0.5)))
    if not 0.0 < best["weight_champion"] < 1.0:  # a bundle component needs a positive weight: keep both parts
        inner = [r for r in table if 0.0 < r["weight_champion"] < 1.0]
        best = max(inner, key=lambda r: (round(r["auroc"], 4), -abs(r["weight_champion"] - 0.5)))
    return {"weight": best["weight_champion"], "table": table}


def compose_blend_bundle(out_dir: str | Path, champion_bundle: str | Path, seq_scorer: str | Path, vocabulary: str | Path, *,
                         weight_champion: float, seq_calibration: Mapping[str, Any] | None, token_shape: Sequence[int],
                         name: str = "readmission-30d", version: str = "2", risk_tiers: Sequence[Mapping[str, Any]] | None = None,
                         seq_name: str = "seq (deep arm B, intra-stay tokens)") -> Path:
    """Write a blend bundle at ``out_dir``: the XGBoost component of ``champion_bundle`` (its file, weight ``weight_champion``, its
    bundle calibration as a component calibration, its feature spec) and the TorchScript ``seq_scorer`` (weight ``1 - weight_champion``,
    ``seq_calibration``, ``"input": "dense_tokens"``) with ``vocabulary`` hash-listed. No bundle-level calibration. ``risk_tiers``
    default to the champion's. The written bundle is loaded back (hashes verified) before returning."""
    from omop_etl.model_bundle import load_model_bundle, write_model_bundle

    if not 0.0 < float(weight_champion) < 1.0:
        raise BlendBundleError("weight_champion must be strictly between 0 and 1.")
    champ = load_model_bundle(champion_bundle)
    if len(champ.components) != 1 or champ.components[0].kind != "xgboost_json":
        raise BlendBundleError("the champion bundle must hold one XGBoost component (not a blend).")
    voc = json.loads(Path(vocabulary).read_text(encoding="utf-8"))
    if voc.get("format") is None or "tokens" not in voc:
        raise BlendBundleError(f"{Path(vocabulary).name} is not a concept vocabulary manifest.")
    c0 = champ.components[0]
    w = float(weight_champion)
    comps = [{"name": f"champion: {c0.name}", "kind": "xgboost_json", "file": str(c0.path), "filename": "gbdt_xgb.json", "weight": w,
              "calibration": dict(champ.calibration) if champ.calibration else None},
             {"name": seq_name, "kind": "torchscript", "file": str(seq_scorer), "filename": "seq_net.ts", "weight": round(1.0 - w, 6),
              "input": "dense_tokens", "token_shape": [int(v) for v in token_shape], "vocabulary": "intra_stay_vocabulary.json",
              "calibration": dict(seq_calibration) if seq_calibration else None}]
    write_model_bundle(out_dir, name=name, version=str(version), feature_spec=champ.feature_spec, components=comps, calibration=None,
                       risk_tiers=risk_tiers or champ.risk_tiers, license="UNLICENSED (private: fitted on patient data)",
                       intended_use="30-day readmission risk at discharge from an index inpatient stay, from the stay's features and its "
                                    "intra-stay tokens (no prior visits); research and shadow scoring only.",
                       extra_files=[{"file": str(vocabulary), "filename": "intra_stay_vocabulary.json"}])
    load_model_bundle(out_dir)
    return Path(out_dir)


def bundle_stay_tokens(con: Any, stays: Any, bundle: Any) -> np.ndarray:
    """Intra-stay tokens of ``stays`` (``person_id``, ``index_date`` = admission, ``discharge_date``) from an OMOP DuckDB connection,
    tokenised with the bundle's own vocabulary and shape, ready for ``score_cohort(..., X_seq=...)``. Unseen concepts map to ``[UNK]``."""
    from omop_etl.deep_dataset import extract_intra_stay_tokens, import_concept_vocabulary
    from omop_etl.model_bundle import ModelBundle, load_model_bundle

    b = bundle if isinstance(bundle, ModelBundle) else load_model_bundle(bundle)
    if not b.needs_tokens or b.vocabulary_path is None or b.token_shape is None:
        raise BlendBundleError("this bundle has no stay-token component.")
    days, per_day = b.token_shape
    tok = import_concept_vocabulary(b.vocabulary_path)
    res = extract_intra_stay_tokens(con, stays, max_days=days, max_tokens_per_day=per_day, tokenizer=tok)
    return np.asarray(res["intra_tensor"])
