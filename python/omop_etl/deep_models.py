"""Deep-learning models scored in the same tables as the traditional ones (unreleased; needs ``pip install 'omop-duck-db[deep]'``).

* :func:`device_report`           - what torch sees (CUDA devices, bf16, versions): run it first on a new machine such as a DGX Spark.
* :func:`make_mlp_fit_predict`    - a ``fit_predict(x_train, y_train, x_test) -> probabilities`` for a torch multilayer perceptron:
  median imputation and scaling fitted on the training rows, early stopping on a held-out slice of them, GPU when available.
  It plugs into :func:`omop_etl.transport.evaluate_loso_transport` (``model_type="mlp"``) and :func:`deep_oof_predictions`.
* :func:`deep_oof_predictions`    - out-of-fold probabilities on the folds of :func:`omop_etl.study_report.study_folds` with the 50/50
  training sample of :func:`omop_etl.study_report.balanced_training_indices`, so a network is scored on exactly the stays the
  traditional models were.
* :func:`deep_study_tables`       - the ``Model_Performance`` row (bootstrap CI) for the network and, with a site column, its
  leave-one-site-out table, both ready to append to :func:`omop_etl.study_report.build_study_tables` output.

Tabular only. Sequence models over visit tokens (SARD, DeepPLP via omop-learn) use the tensors of
:func:`omop_etl.deep_dataset.extract_multimodal_deep_dataset`; wrap their training loop as a ``fit_predict`` callable to reuse the
folds, the leave-one-site-out evaluation and the tables here.
"""

from __future__ import annotations

import time
from typing import Any, Callable, Mapping, Sequence

import numpy as np
import pandas as pd

__all__ = ["device_report", "make_mlp_fit_predict", "deep_oof_predictions", "deep_study_tables"]


def _torch():
    try:
        import torch
    except ImportError as exc:  # pragma: no cover
        raise ImportError("torch is required: pip install 'omop-duck-db[deep]' (on a DGX Spark use the NGC PyTorch image, see Dockerfile.dgx).") from exc
    return torch


def device_report() -> dict[str, Any]:
    """Torch / CUDA facts as a dict (also printed by ``scripts/dgx_smoke_test.py``): versions, CUDA availability, device names and
    memory, bf16 support, and a small matrix multiplication timed on the chosen device."""
    torch = _torch()
    out: dict[str, Any] = {"torch": torch.__version__, "cuda_available": bool(torch.cuda.is_available()), "cuda_version": getattr(torch.version, "cuda", None),
                           "devices": []}
    if out["cuda_available"]:
        for i in range(torch.cuda.device_count()):
            pr = torch.cuda.get_device_properties(i)
            out["devices"].append({"index": i, "name": pr.name, "capability": f"{pr.major}.{pr.minor}", "memory_gb": round(pr.total_memory / 2**30, 1)})
        out["bf16"] = bool(torch.cuda.is_bf16_supported())
    dev = "cuda" if out["cuda_available"] else "cpu"
    a = torch.randn(2048, 2048, device=dev)
    t0 = time.time()
    for _ in range(5):
        b = a @ a
    if dev == "cuda":
        torch.cuda.synchronize()
    out["matmul_2048_x5_seconds"] = round(time.time() - t0, 4)
    out["checked_device"] = dev
    return out


def _resolve_device(device: str):
    torch = _torch()
    return torch.device("cuda" if (device == "auto" and torch.cuda.is_available()) else ("cpu" if device == "auto" else device))


def _validation_split(x: np.ndarray, val_fraction: float, rng: np.random.Generator) -> tuple[np.ndarray, np.ndarray]:
    """``(validation_rows, training_rows)`` for early stopping, drawn by distinct row rather than by position. The 50/50 training sample
    repeats minority rows, and a copy of a training row in the validation slice makes the validation loss reward memorising it
    (0.39.1; C381 networks had a calibration slope near 0.2). Every copy of a row lands on the same side."""
    _, unit = np.unique(pd.util.hash_pandas_object(pd.DataFrame(x), index=False).to_numpy(), return_inverse=True)
    n_units = int(unit.max()) + 1 if len(unit) else 0
    n_val_units = max(1, int(round(val_fraction * n_units))) if len(x) > 20 else 0
    is_val = np.isin(unit, rng.permutation(n_units)[:n_val_units])
    return np.flatnonzero(is_val), np.flatnonzero(~is_val)


def make_mlp_fit_predict(*, hidden: Sequence[int] = (256, 128), dropout: float = 0.2, epochs: int = 40, batch_size: int = 256, lr: float = 2e-3,
                         weight_decay: float = 1e-4, patience: int = 5, val_fraction: float = 0.1, device: str = "auto", random_state: int = 42,
                         num_threads: int | None = None, arch: str = "mlp", blocks: int = 2, width: int = 128,
                         expansion: int = 2, tokens: np.ndarray | None = None, d_token: int = 32,
                         d_model: int = 64, visit_days: np.ndarray | None = None, n_layers: int = 2, n_heads: int = 2,
                         npools: int = 4) -> Callable[[np.ndarray, np.ndarray, np.ndarray], np.ndarray]:
    """A ``fit_predict(x_train, y_train, x_test)`` for a multilayer perceptron (``hidden`` widths, ReLU, dropout, Adam, binary cross entropy).

    Inside each call: columns that are NaN throughout the training rows are dropped, remaining NaN are filled with training medians, features
    are standardised with training statistics, ``val_fraction`` of the training rows is held out for early stopping (``patience`` epochs),
    and the best-validation weights predict ``x_test``. Seeded: the same data and ``random_state`` give the same probabilities on a device.

    ``arch="resnet"`` (0.39.0) swaps the stack for a tabular residual network: a linear embedding to ``width``, ``blocks`` pre-normalised
    residual blocks (batch norm, linear to ``width * expansion``, ReLU, dropout, linear back, dropout) and a normalised head. The default
    ``arch="mlp"`` is unchanged. The validation slice keeps every copy of a row on one side (0.39.1).

    ``arch="seq"`` (0.40.0, deep arm B) adds the stay itself: ``tokens`` is an ``(N, days, tokens_per_day)`` integer array of intra-stay
    concept tokens (:func:`omop_etl.deep_dataset.extract_intra_stay_tokens`, pad id 3) with one row per stay of the frame, and the
    **last column** of the matrices handed to ``fit_predict`` is the stay's row number into it (``fit_temporal_challenger(row_ids=True)``
    appends it). A day's tokens are averaged (token embedding of ``d_token``) and given a day embedding, a GRU of ``d_model`` runs over the
    days, its outputs are mean-pooled over days that have tokens, and the pool is joined with an MLP of the dense features (``hidden``)
    before the output layer. Everything else (imputation, scaling, early stopping, seeding) is as for the other architectures.

    ``arch="sard"`` (0.41.0, deep arm C, a labelled extra arm that sees prior visits) is a SARD-style visit transformer: ``tokens`` is an
    ``(N, visits, concepts)`` array of prior-visit concepts and ``visit_days`` an ``(N, visits)`` array of days from each visit to admission
    (:mod:`omop_etl.history`; the row number is again the last input column). A visit is the sum of its concept embeddings (``d_model``) plus an
    embedding of its age in 15-day steps; ``n_layers`` transformer layers with ``n_heads`` heads (padding visits masked) are followed by
    ``npools`` learned linear poolings over visits; the pooled vectors join an MLP of the dense features before the output layer. Stays with
    no prior visit contribute a zero history vector. No class weighting, so probabilities need no recalibration.

    ``arch="ft"`` (0.43.0) is the FT-Transformer of Gorishniy et al. (2021), the transformer estimator of OHDSI's DeepPatientLevelPrediction: every
    standardised feature becomes a token (the value times a learned vector plus a learned bias, ``d_token`` wide), a learned CLS token is
    prepended, ``n_layers`` pre-norm transformer layers with ``n_heads`` heads follow, and the output layer reads the CLS token. Tabular only,
    like the MLP and ResNet; the dense features are the 96 study features."""
    if arch not in ("mlp", "resnet", "seq", "sard", "ft"):
        raise ValueError("arch must be 'mlp', 'resnet', 'seq', 'sard' or 'ft'.")
    if arch in ("seq", "sard") and (tokens is None or np.asarray(tokens).ndim != 3):
        raise ValueError(f"arch='{arch}' needs tokens, a 3-d integer array.")
    if arch == "sard" and (visit_days is None or np.asarray(visit_days).shape != np.asarray(tokens).shape[:2]):
        raise ValueError("arch='sard' needs visit_days with shape (N, visits).")
    torch = _torch()
    nn = torch.nn

    class _Block(nn.Module):
        def __init__(self, d: int, mult: int, p: float):
            super().__init__()
            self.f = nn.Sequential(nn.BatchNorm1d(d), nn.Linear(d, d * mult), nn.ReLU(), nn.Dropout(p), nn.Linear(d * mult, d), nn.Dropout(p))

        def forward(self, x):
            return x + self.f(x)

    class _SeqNet(nn.Module):
        """Dense MLP + GRU over per-day token averages; the last input column indexes the stay's token array."""

        def __init__(self, n_dense: int):
            super().__init__()
            tok = torch.from_numpy(np.ascontiguousarray(tokens, dtype="int32"))
            self.register_buffer("tok", tok)
            self.emb = nn.Embedding(int(tok.max()) + 1, int(d_token), padding_idx=3)
            self.day = nn.Embedding(tok.shape[1], int(d_token))
            self.gru = nn.GRU(int(d_token), int(d_model), batch_first=True)
            h = int(hidden[0]) if len(hidden) else 128
            self.dense = nn.Sequential(nn.Linear(n_dense, h), nn.ReLU(), nn.Dropout(dropout))
            self.head = nn.Sequential(nn.Linear(h + int(d_model), h), nn.ReLU(), nn.Dropout(dropout), nn.Linear(h, 1))
            self.n_dense = n_dense

        def forward(self, x):
            dense, rows = x[:, :self.n_dense], x[:, self.n_dense].long()
            t = self.tok[rows].long()                                    # (B, days, tokens)
            m = t != 3
            e = (self.emb(t) * m.unsqueeze(-1)).sum(2) / m.sum(2).clamp(min=1).unsqueeze(-1) + self.day.weight[None]
            out, _ = self.gru(e)
            valid = m.any(2).unsqueeze(-1).to(out.dtype)
            pooled = (out * valid).sum(1) / valid.sum(1).clamp(min=1)
            return self.head(torch.cat([self.dense(dense), pooled], dim=1))

    class _SardNet(nn.Module):
        """Dense MLP + visit transformer over prior-visit concept sums; the last input column indexes the stay's history."""

        def __init__(self, n_dense: int):
            super().__init__()
            tok = torch.from_numpy(np.ascontiguousarray(tokens, dtype="int32"))
            self.register_buffer("tok", tok)
            self.register_buffer("age", torch.from_numpy(np.minimum(np.ascontiguousarray(visit_days, dtype="int64") // 15, 40)))
            d = int(d_model)
            self.emb = nn.Embedding(int(tok.max()) + 1, d, padding_idx=3)
            self.age_emb = nn.Embedding(41, d)
            self.norm = nn.LayerNorm(d)
            layer = nn.TransformerEncoderLayer(d, int(n_heads), dim_feedforward=2 * d, dropout=dropout, batch_first=True)
            self.enc = nn.TransformerEncoder(layer, int(n_layers), enable_nested_tensor=False)
            self.pool = nn.Linear(d, int(npools))
            h = int(hidden[0]) if len(hidden) else 128
            self.dense = nn.Sequential(nn.Linear(n_dense, h), nn.ReLU(), nn.Dropout(dropout))
            self.head = nn.Sequential(nn.Linear(h + d * int(npools), h), nn.ReLU(), nn.Dropout(dropout), nn.Linear(h, 1))
            self.n_dense = n_dense

        def forward(self, x):
            dense, rows = x[:, :self.n_dense], x[:, self.n_dense].long()
            t = self.tok[rows].long()                                    # (B, visits, concepts)
            m = t != 3
            valid = m.any(2)                                             # (B, visits)
            v = self.norm((self.emb(t) * m.unsqueeze(-1)).sum(2) + self.age_emb(self.age[rows]))
            pad = ~valid
            pad[:, 0] = False                                            # a stay with no history keeps one (zeroed) slot, no NaN
            z = self.enc(v, src_key_padding_mask=pad)
            w = self.pool(z).masked_fill(~valid.unsqueeze(-1), -1e4).softmax(dim=1)   # (B, visits, npools)
            pooled = torch.einsum("bvp,bvd->bpd", w, z).flatten(1) * valid.any(1, keepdim=True).to(z.dtype)
            return self.head(torch.cat([self.dense(dense), pooled], dim=1))

    class _FTNet(nn.Module):
        """FT-Transformer: per-feature affine tokens, CLS token, pre-norm transformer, head on CLS."""

        def __init__(self, n_in: int):
            super().__init__()
            d = int(d_token)
            self.w = nn.Parameter(torch.randn(n_in, d) * 0.02)
            self.b = nn.Parameter(torch.zeros(n_in, d))
            self.cls = nn.Parameter(torch.randn(1, 1, d) * 0.02)
            layer = nn.TransformerEncoderLayer(d, int(n_heads), dim_feedforward=2 * d, dropout=dropout, activation="gelu", batch_first=True,
                                               norm_first=True)
            self.enc = nn.TransformerEncoder(layer, int(n_layers), enable_nested_tensor=False)
            self.out = nn.Sequential(nn.LayerNorm(d), nn.ReLU(), nn.Linear(d, 1))

        def forward(self, x):
            t = x.unsqueeze(-1) * self.w[None] + self.b[None]               # (B, features, d_token)
            z = self.enc(torch.cat([self.cls.expand(len(x), -1, -1), t], dim=1))
            return self.out(z[:, 0])

    def _build(n_in: int):
        if arch == "ft":
            return _FTNet(n_in)
        if arch == "sard":
            return _SardNet(n_in - 1)
        if arch == "seq":
            return _SeqNet(n_in - 1)
        if arch == "resnet":
            return nn.Sequential(nn.Linear(n_in, int(width)), *[_Block(int(width), int(expansion), dropout) for _ in range(int(blocks))],
                                 nn.BatchNorm1d(int(width)), nn.ReLU(), nn.Linear(int(width), 1))
        layers: list[Any] = []
        w = n_in
        for h in hidden:
            layers += [nn.Linear(w, int(h)), nn.ReLU(), nn.Dropout(dropout)]
            w = int(h)
        return nn.Sequential(*layers, nn.Linear(w, 1))

    def fit_predict(xtr: np.ndarray, ytr: np.ndarray, xte: np.ndarray) -> np.ndarray:
        if num_threads:
            torch.set_num_threads(int(num_threads))
        dev = _resolve_device(device)
        xtr, xte = np.asarray(xtr, dtype="float64"), np.asarray(xte, dtype="float64")
        ytr = np.asarray(ytr, dtype="float32")
        row_tr = row_te = None
        if arch in ("seq", "sard"):  # the last column is the row number into ``tokens``: kept out of imputation and scaling
            (xtr, row_tr), (xte, row_te) = (xtr[:, :-1], xtr[:, -1:]), (xte[:, :-1], xte[:, -1:])
        keep = ~np.all(np.isnan(xtr), axis=0)
        xtr, xte = xtr[:, keep], xte[:, keep]
        med = np.where(np.isnan(np.nanmedian(xtr, axis=0)), 0.0, np.nanmedian(xtr, axis=0))
        xtr, xte = np.where(np.isnan(xtr), med, xtr), np.where(np.isnan(xte), med, xte)
        mu, sd = xtr.mean(axis=0), xtr.std(axis=0)
        sd = np.where(sd < 1e-8, 1.0, sd)
        xtr, xte = ((xtr - mu) / sd).astype("float32"), ((xte - mu) / sd).astype("float32")
        if arch in ("seq", "sard"):
            xtr, xte = np.hstack([xtr, row_tr.astype("float32")]), np.hstack([xte, row_te.astype("float32")])
        rng = np.random.default_rng(random_state)
        va, tr = _validation_split(xtr, val_fraction, rng)
        n_val = len(va)
        torch.manual_seed(random_state)
        net = _build(xtr.shape[1]).to(dev)
        opt = torch.optim.Adam(net.parameters(), lr=lr, weight_decay=weight_decay)
        loss_fn = nn.BCEWithLogitsLoss()
        Xt, Yt = torch.from_numpy(xtr[tr]).to(dev), torch.from_numpy(ytr[tr]).to(dev)
        Xv, Yv = (torch.from_numpy(xtr[va]).to(dev), torch.from_numpy(ytr[va]).to(dev)) if n_val else (None, None)
        best, best_state, bad = np.inf, None, 0
        gen = torch.Generator().manual_seed(random_state)
        for _ in range(int(epochs)):
            net.train()
            perm = torch.randperm(len(Xt), generator=gen)
            for i in range(0, len(perm), batch_size):
                b = perm[i:i + batch_size].to(dev)
                opt.zero_grad()
                loss_fn(net(Xt[b]).squeeze(1), Yt[b]).backward()
                opt.step()
            if Xv is not None:
                net.eval()
                with torch.no_grad():
                    v = float(loss_fn(net(Xv).squeeze(1), Yv))
                if v < best - 1e-5:
                    best, bad = v, 0
                    best_state = {k: t.detach().clone() for k, t in net.state_dict().items()}
                else:
                    bad += 1
                    if bad >= patience:
                        break
        if best_state is not None:
            net.load_state_dict(best_state)
        net.eval()
        out = []
        with torch.no_grad():
            for i in range(0, len(xte), 8192):
                out.append(torch.sigmoid(net(torch.from_numpy(xte[i:i + 8192]).to(dev)).squeeze(1)).cpu().numpy())
        return np.concatenate(out).astype("float64") if out else np.zeros(0)

    fit_predict.__name__ = arch
    return fit_predict


def deep_oof_predictions(fit_predict: Callable, X: pd.DataFrame | np.ndarray, y: Any, *, folds: Sequence[tuple[np.ndarray, np.ndarray]] | None = None,
                         n_splits: int = 5, groups: Any = None, balanced: bool = True, random_state: int = 42) -> np.ndarray:
    """Out-of-fold probabilities of any ``fit_predict`` (a network from :func:`make_mlp_fit_predict`, or your own). ``folds`` defaults to
    :func:`omop_etl.study_report.study_folds`; each training fold is upsampled to 50/50 with
    :func:`omop_etl.study_report.balanced_training_indices` exactly as the traditional models are."""
    from omop_etl.study_report import balanced_training_indices, study_folds

    yv = np.asarray(y).astype(int)
    A = X.to_numpy("float64") if isinstance(X, pd.DataFrame) else np.asarray(X, dtype="float64")
    folds = list(folds) if folds is not None else study_folds(yv, n_splits=n_splits, groups=groups, random_state=random_state)
    out = np.zeros(len(yv))
    for tr, va in folds:
        keep = balanced_training_indices(yv[tr], random_state=random_state) if balanced else np.arange(len(tr))
        out[va] = fit_predict(A[tr][keep], yv[tr][keep], A[va])
    return out


def deep_study_tables(fit_predict: Callable, X: pd.DataFrame, y: Any, *, model_name: str = "MLP", sites: Any = None, n_bootstraps: int = 100,
                      folds: Sequence[tuple[np.ndarray, np.ndarray]] | None = None, groups: Any = None, random_state: int = 42,
                      loso_kwargs: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Scores a network the way :func:`omop_etl.study_report.build_study_tables` scores the traditional models.

    Returns ``{"performance": one Model_Performance row, "oof": probabilities, "loso": per-site leave-one-site-out table or None,
    "seconds": {...}}``. ``sites`` (a site label per row) adds the leave-one-site-out evaluation
    (:func:`omop_etl.transport.evaluate_loso_transport`, ``loso_kwargs`` passed on)."""
    from omop_etl.study_report import performance_from_predictions
    from omop_etl.transport import evaluate_loso_transport

    t0 = time.time()
    oof = deep_oof_predictions(fit_predict, X, y, folds=folds, groups=groups, random_state=random_state)
    t1 = time.time()
    perf = performance_from_predictions(y, oof, model_name=model_name, n_bootstraps=n_bootstraps, groups=groups, random_state=random_state)
    loso = None
    if sites is not None:
        feats = pd.DataFrame(np.asarray(X, dtype="float64"), columns=list(X.columns) if isinstance(X, pd.DataFrame) else None)
        feats["__y"], feats["__site"] = np.asarray(y).astype(int), np.asarray(sites)
        loso = evaluate_loso_transport(feats, site_col="__site", model_type=fit_predict, label_col="__y", n_bootstraps=n_bootstraps,
                                       random_state=random_state, **dict(loso_kwargs or {})).per_site
    return {"performance": perf, "oof": oof, "loso": loso, "seconds": {"oof": round(t1 - t0, 1), "total": round(time.time() - t0, 1)}}
