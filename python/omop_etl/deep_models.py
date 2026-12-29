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
from contextlib import contextmanager
from typing import Any, Callable, Mapping, Sequence

import numpy as np
import pandas as pd

__all__ = ["ARCHS", "device_report", "make_mlp_fit_predict", "deep_oof_predictions", "deep_study_tables"]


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


ARCHS = ("mlp", "resnet", "seq", "sard", "ft", "tabm", "fused", "grud")


def _teacher_probs(dense: np.ndarray, rows: np.ndarray | None, arrays: Sequence[np.ndarray], y: np.ndarray, fit_rows: np.ndarray, c: float,
                   random_state: int) -> np.ndarray:
    """Probabilities of a logistic-regression teacher for every row of ``dense`` (SARD's reverse distillation, Kodialam et al. 2021).

    The teacher sees the standardised dense features and, for each integer array in ``arrays`` (indexed by ``rows``), a multi-hot bag of
    the concept tokens of the stay (pad and special ids 0-3 left out). It is fitted on ``fit_rows`` only (the training slice, never the
    early-stopping slice), with L2 strength ``1 / c``."""
    from scipy import sparse
    from sklearn.linear_model import LogisticRegression

    blocks = [sparse.csr_matrix(dense)]
    for arr in arrays:
        flat = np.asarray(arr)[rows.astype("int64")].reshape(len(rows), -1).astype("int64")
        r_idx = np.repeat(np.arange(len(rows)), flat.shape[1])
        keep = flat.ravel() > 3
        m = sparse.csr_matrix((np.ones(int(keep.sum())), (r_idx[keep], flat.ravel()[keep])), shape=(len(rows), int(np.asarray(arr).max()) + 1))
        m.data[:] = 1.0
        m.sum_duplicates()
        m.data = np.minimum(m.data, 1.0)
        blocks.append(m)
    Z = sparse.hstack(blocks).tocsr()
    lr = LogisticRegression(C=c, max_iter=300, random_state=random_state)
    lr.fit(Z[fit_rows], y[fit_rows])
    return lr.predict_proba(Z)[:, 1].astype("float32")


@contextmanager
def full_precision(torch: Any) -> Any:
    """Matrix products in full single precision inside the block. NVIDIA's PyTorch containers switch on TF32, which rounds their inputs to about 3
    digits. That is fine for fitting, but it moves risks by up to about 3e-4, so a network is scored without it: the same on every machine."""
    old = torch.get_float32_matmul_precision()
    torch.set_float32_matmul_precision("highest")
    try:
        yield
    finally:
        torch.set_float32_matmul_precision(old)


def make_mlp_fit_predict(*, hidden: Sequence[int] = (256, 128), dropout: float = 0.2, epochs: int = 40, batch_size: int = 256, lr: float = 2e-3,
                         weight_decay: float = 1e-4, patience: int = 5, val_fraction: float = 0.1, device: str = "auto", random_state: int = 42,
                         num_threads: int | None = None, arch: str = "mlp", blocks: int = 2, width: int = 128,
                         expansion: int = 2, tokens: np.ndarray | None = None, d_token: int = 32,
                         d_model: int = 64, visit_days: np.ndarray | None = None, n_layers: int = 2, n_heads: int = 2,
                         npools: int = 4, k: int = 8, history: np.ndarray | None = None, history_days: np.ndarray | None = None,
                         distill: float = 0.0, distill_epochs: int = 0, teacher_c: float = 0.1, pretrain_epochs: int = 0,
                         mask_rate: float = 0.15, obs: np.ndarray | None = None, obs_mask: np.ndarray | None = None,
                         obs_deltas: np.ndarray | None = None, capture: list | None = None) -> Callable[[np.ndarray, np.ndarray, np.ndarray], np.ndarray]:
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
    like the MLP and ResNet; the dense features are the 96 study features.

    ``arch="tabm"`` (0.45.0) is TabM-mini (Gorishniy et al. 2025): ``k`` MLPs that share the ``hidden`` layers and differ by a per-member
    multiplicative adapter on the input (initialised to random signs) and their own output layer. The members train together on the mean of
    their losses; the prediction is the mean of their probabilities (an ensemble in one network). Tabular only.

    ``arch="fused"`` (0.45.0) joins the dense MLP, the stay encoder of ``seq`` (``tokens``) and the prior-visit encoder of ``sard``
    (``history``, ``history_days``) in one network; either sequence may be left out. With ``history`` it sees visits before admission, so
    it is reported with deep arm C, apart from the index-stay-only arms.

    Options for any architecture (0.45.0), defaults off:

    * ``distill`` / ``distill_epochs`` - SARD's reverse distillation: a logistic-regression teacher (dense features plus a multi-hot bag of
      every token array the network sees, L2 strength ``1 / teacher_c``) is fitted on the training slice; the network first trains
      ``distill_epochs`` epochs to reproduce the teacher's probabilities, then trains on ``(1 - distill) * BCE(label) + distill *
      BCE(teacher)``. Early stopping watches the label loss of the second stage only.
    * ``pretrain_epochs`` (``seq`` and ``fused`` with ``tokens``) - self-supervised pretraining of the stay encoder before supervised
      training: ``mask_rate`` of the stay tokens are replaced by a mask token and predicted from the GRU state of their day. Only the
      training rows' tokens are used (no held-out stay is seen).

    ``capture`` (0.47.0): a list to which each call appends what a bundle needs to rebuild the fitted network without the training data:
    ``state`` (the weights, on the CPU, without the per-stay token buffers), ``keep`` (the columns kept), ``med`` / ``mu`` / ``sd`` (the
    imputation and scaling fitted on the training rows), ``config`` and ``net``, the network itself on the CPU without those buffers. Probabilities are unchanged; see :mod:`omop_etl.blend_bundle`."""
    if arch not in ARCHS:
        raise ValueError("arch must be one of " + ", ".join(repr(a) for a in ARCHS) + ".")
    if arch in ("seq", "sard") and (tokens is None or np.asarray(tokens).ndim != 3):
        raise ValueError(f"arch='{arch}' needs tokens, a 3-d integer array.")
    if arch == "sard" and (visit_days is None or np.asarray(visit_days).shape != np.asarray(tokens).shape[:2]):
        raise ValueError("arch='sard' needs visit_days with shape (N, visits).")
    if arch == "fused":
        if tokens is None and history is None:
            raise ValueError("arch='fused' needs tokens, history or both.")
        if tokens is not None and np.asarray(tokens).ndim != 3:
            raise ValueError("arch='fused' needs tokens as a 3-d integer array.")
        if history is not None and (np.asarray(history).ndim != 3 or history_days is None
                                    or np.asarray(history_days).shape != np.asarray(history).shape[:2]):
            raise ValueError("arch='fused' needs history as a 3-d integer array and history_days with shape (N, visits).")
    if arch == "grud":
        if obs is None or np.asarray(obs).ndim != 3:
            raise ValueError("arch='grud' needs obs, a 3-d float array (N, steps, channels).")
        if obs_mask is None or np.asarray(obs_mask).shape != np.asarray(obs).shape:
            raise ValueError("arch='grud' needs obs_mask with the same shape as obs.")
        if obs_deltas is not None and np.asarray(obs_deltas).shape != np.asarray(obs).shape:
            raise ValueError("arch='grud' obs_deltas must have the same shape as obs.")
    if pretrain_epochs and not (arch == "seq" or (arch == "fused" and tokens is not None)):
        raise ValueError("pretrain_epochs needs arch='seq' or arch='fused' with tokens.")
    if not 0.0 <= float(distill) < 1.0:
        raise ValueError("distill must be in [0, 1).")
    if arch == "tabm" and int(k) < 1:
        raise ValueError("k must be at least 1.")
    row_arch = arch in ("seq", "sard", "fused", "grud")
    seq_arr = tokens if arch in ("seq", "fused") else None
    hist_arr, hist_days = (tokens, visit_days) if arch == "sard" else ((history, history_days) if arch == "fused" else (None, None))
    torch = _torch()
    nn = torch.nn

    class _Block(nn.Module):
        def __init__(self, d: int, mult: int, p: float):
            super().__init__()
            self.f = nn.Sequential(nn.BatchNorm1d(d), nn.Linear(d, d * mult), nn.ReLU(), nn.Dropout(p), nn.Linear(d * mult, d), nn.Dropout(p))

        def forward(self, x):
            return x + self.f(x)

    class _SeqEnc(nn.Module):
        """Per-day token averages + day embedding, GRU over days, mean over days that have tokens."""

        def __init__(self, arr: np.ndarray, with_mask: bool):
            super().__init__()
            tok = torch.from_numpy(np.ascontiguousarray(arr, dtype="int32"))
            self.register_buffer("tok", tok)
            self.vocab = int(tok.max()) + 1
            self.mask_id = self.vocab if with_mask else None
            self.emb = nn.Embedding(self.vocab + (1 if with_mask else 0), int(d_token), padding_idx=3)
            self.day = nn.Embedding(tok.shape[1], int(d_token))
            self.gru = nn.GRU(int(d_token), int(d_model), batch_first=True)
            self.out_dim = int(d_model)

        def states(self, t):
            m = t != 3
            e = (self.emb(t) * m.unsqueeze(-1)).sum(2) / m.sum(2).clamp(min=1).unsqueeze(-1) + self.day.weight[None]
            out, _ = self.gru(e)
            return out, m

        def forward(self, rows):
            return self.encode(self.tok[rows].long())

        def encode(self, t):
            out, m = self.states(t)                                      # (B, days, d_model)
            valid = m.any(2).unsqueeze(-1).to(out.dtype)
            return (out * valid).sum(1) / valid.sum(1).clamp(min=1)

    class _HistEnc(nn.Module):
        """Visit = sum of concept embeddings + age embedding; transformer over visits; ``npools`` learned poolings."""

        def __init__(self, arr: np.ndarray, vdays: np.ndarray):
            super().__init__()
            tok = torch.from_numpy(np.ascontiguousarray(arr, dtype="int32"))
            self.register_buffer("tok", tok)
            self.register_buffer("age", torch.from_numpy(np.minimum(np.ascontiguousarray(vdays, dtype="int64") // 15, 40)))
            d = int(d_model)
            self.emb = nn.Embedding(int(tok.max()) + 1, d, padding_idx=3)
            self.age_emb = nn.Embedding(41, d)
            self.norm = nn.LayerNorm(d)
            layer = nn.TransformerEncoderLayer(d, int(n_heads), dim_feedforward=2 * d, dropout=dropout, batch_first=True)
            self.enc = nn.TransformerEncoder(layer, int(n_layers), enable_nested_tensor=False)
            self.pool = nn.Linear(d, int(npools))
            self.out_dim = d * int(npools)

        def forward(self, rows):
            return self.encode(self.tok[rows].long(), self.age[rows])

        def encode(self, t, age):
            m = t != 3                                                   # (B, visits, concepts)
            valid = m.any(2)                                             # (B, visits)
            v = self.norm((self.emb(t) * m.unsqueeze(-1)).sum(2) + self.age_emb(age))
            # a stay with no history keeps one (zeroed) slot, no NaN
            pad = torch.cat([torch.zeros_like(valid[:, :1]), ~valid[:, 1:]], dim=1)
            z = self.enc(v, src_key_padding_mask=pad)
            w = self.pool(z).masked_fill(~valid.unsqueeze(-1), -1e4).softmax(dim=1)   # (B, visits, npools)
            return torch.einsum("bvp,bvd->bpd", w, z).flatten(1) * valid.any(1, keepdim=True).to(z.dtype)

    class _GRUDEnc(nn.Module):
        """GRU-D (Che et al. 2018): exponential input & hidden-state decay for irregular measurements."""

        def __init__(self, x_arr: np.ndarray, m_arr: np.ndarray, dt_arr: np.ndarray | None):
            super().__init__()
            x_np = np.nan_to_num(np.ascontiguousarray(x_arr, dtype="float32"), nan=0.0)
            m_np = np.ascontiguousarray(m_arr, dtype="float32")
            n_rows, steps, n_chan = x_np.shape
            if dt_arr is None:
                dt_np = np.zeros_like(x_np, dtype="float32")
                for t in range(1, steps):
                    dt_np[:, t, :] = (dt_np[:, t - 1, :] + 1.0) * (1.0 - m_np[:, t - 1, :]) + m_np[:, t - 1, :]
            else:
                dt_np = np.ascontiguousarray(dt_arr, dtype="float32")
            self.register_buffer("x_obs", torch.from_numpy(x_np))
            self.register_buffer("m_obs", torch.from_numpy(m_np))
            self.register_buffer("dt", torch.from_numpy(dt_np))
            self.register_buffer("x_mean", torch.zeros(n_chan))
            self.decay_x = nn.Linear(n_chan, n_chan)
            self.decay_h = nn.Linear(n_chan, int(d_model))
            self.cell = nn.GRUCell(2 * n_chan, int(d_model))
            self.out_dim = int(d_model)

        def set_means(self, rows: np.ndarray) -> None:
            """Channel means over the given stays: the training ones, so that nothing of a validation or test stay is used."""
            i = torch.from_numpy(np.unique(rows.astype("int64")))
            x, m = self.x_obs[i], self.m_obs[i]
            self.x_mean.copy_((x * m).sum(dim=(0, 1)) / m.sum(dim=(0, 1)).clamp(min=1.0))

        def forward(self, rows):
            x = self.x_obs[rows]
            m = self.m_obs[rows]
            dt = self.dt[rows]
            bsz, steps, n_chan = x.shape
            h = x.new_zeros(bsz, self.out_dim)
            x_last = self.x_mean.unsqueeze(0).expand(bsz, n_chan)
            for t in range(steps):
                m_t = m[:, t, :]
                x_t = x[:, t, :]
                dt_t = dt[:, t, :]
                x_last = torch.where(m_t > 0.5, x_t, x_last)
                gamma_x = torch.exp(-torch.clamp(self.decay_x(dt_t), min=0.0))
                gamma_h = torch.exp(-torch.clamp(self.decay_h(dt_t), min=0.0))
                x_hat = m_t * x_t + (1.0 - m_t) * (gamma_x * x_last + (1.0 - gamma_x) * self.x_mean)
                h = self.cell(torch.cat([x_hat, m_t], dim=-1), h * gamma_h)
            return h

    class _RowNet(nn.Module):
        """Dense MLP joined with sequence encoders that look up the stay by the last input column (``seq``, ``sard``, ``fused``, ``grud``)."""

        def __init__(self, n_dense: int):
            super().__init__()
            if seq_arr is not None:
                self.seq = _SeqEnc(seq_arr, with_mask=bool(pretrain_epochs))
            if hist_arr is not None:
                self.hist = _HistEnc(hist_arr, hist_days)
            if arch == "grud":
                self.grud = _GRUDEnc(obs, obs_mask, obs_deltas)
            enc_dim = sum(e.out_dim for e in self._encoders())
            h = int(hidden[0]) if len(hidden) else 128
            self.dense = nn.Sequential(nn.Linear(n_dense, h), nn.ReLU(), nn.Dropout(dropout))
            self.head = nn.Sequential(nn.Linear(h + enc_dim, h), nn.ReLU(), nn.Dropout(dropout), nn.Linear(h, 1))
            self.n_dense = n_dense

        def _encoders(self):
            return [e for e in (getattr(self, "seq", None), getattr(self, "hist", None), getattr(self, "grud", None)) if e is not None]

        def forward(self, x):
            dense, rows = x[:, :self.n_dense], x[:, self.n_dense].long()
            enc = [e(rows) for e in self._encoders()]                   # encoders first: keeps the dropout draws of 0.40/0.41 seeded runs
            return self.head(torch.cat([self.dense(dense), *enc], dim=1))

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
            z = self.enc(torch.cat([self.cls.expand(x.shape[0], -1, -1), t], dim=1))
            return self.out(z[:, 0])

    class _TabM(nn.Module):
        """TabM-mini: k members share the MLP body; each has a sign-initialised input adapter and its own output layer."""

        def __init__(self, n_in: int):
            super().__init__()
            kk = int(k)
            self.r = nn.Parameter(torch.randint(0, 2, (kk, n_in)).float() * 2 - 1)
            layers: list[Any] = []
            w = n_in
            for h in hidden:
                layers += [nn.Linear(w, int(h)), nn.ReLU(), nn.Dropout(dropout)]
                w = int(h)
            self.body = nn.Sequential(*layers)
            self.w_out = nn.Parameter(torch.randn(kk, w) * w ** -0.5)
            self.b_out = nn.Parameter(torch.zeros(kk))

        def forward(self, x):
            z = self.body(x.unsqueeze(1) * self.r[None])                 # (B, k, width)
            return (z * self.w_out[None]).sum(-1) + self.b_out[None]     # (B, k) logits, one per member

    def _build(n_in: int):
        if arch == "ft":
            return _FTNet(n_in)
        if arch == "tabm":
            return _TabM(n_in)
        if row_arch:
            return _RowNet(n_in - 1)
        if arch == "resnet":
            return nn.Sequential(nn.Linear(n_in, int(width)), *[_Block(int(width), int(expansion), dropout) for _ in range(int(blocks))],
                                 nn.BatchNorm1d(int(width)), nn.ReLU(), nn.Linear(int(width), 1))
        layers: list[Any] = []
        w = n_in
        for h in hidden:
            layers += [nn.Linear(w, int(h)), nn.ReLU(), nn.Dropout(dropout)]
            w = int(h)
        return nn.Sequential(*layers, nn.Linear(w, 1))

    def _pretrain(enc, rows_np: np.ndarray, dev, gen) -> None:
        """Masked-token pretraining of the stay encoder on the given stays (unique rows)."""
        proj = nn.Linear(enc.out_dim, enc.vocab).to(dev)
        opt = torch.optim.Adam(list(enc.parameters()) + list(proj.parameters()), lr=lr)
        ce = nn.CrossEntropyLoss()
        rows_all = torch.from_numpy(np.unique(rows_np.astype("int64")))
        for _ in range(int(pretrain_epochs)):
            enc.train()
            perm = rows_all[torch.randperm(len(rows_all), generator=gen)]
            for i in range(0, len(perm), batch_size):
                rows = perm[i:i + batch_size].to(dev)
                t = enc.tok[rows].long()
                sel = (torch.rand(t.shape, generator=gen) < float(mask_rate)).to(dev) & (t != 3)
                if not bool(sel.any()):
                    continue
                h, _ = enc.states(t.masked_fill(sel, enc.mask_id))
                b_idx, d_idx, _ = sel.nonzero(as_tuple=True)
                opt.zero_grad()
                ce(proj(h[b_idx, d_idx]), t[sel]).backward()
                opt.step()

    def _logits(net, x):
        o = net(x)
        return o.squeeze(1) if o.shape[1] == 1 else o

    def _bce(loss_fn, o, t):
        return loss_fn(o, t.unsqueeze(1).expand_as(o)) if o.dim() == 2 else loss_fn(o, t)

    def _prob(o):
        p = torch.sigmoid(o)
        return p.mean(1) if p.dim() == 2 else p

    def fit_predict(xtr: np.ndarray, ytr: np.ndarray, xte: np.ndarray) -> np.ndarray:
        t_fit = time.time()
        if num_threads:
            torch.set_num_threads(int(num_threads))
        dev = _resolve_device(device)
        xtr, xte = np.asarray(xtr, dtype="float64"), np.asarray(xte, dtype="float64")
        ytr = np.asarray(ytr, dtype="float32")
        row_tr = row_te = None
        if row_arch:  # the last column is the row number into the token arrays: kept out of imputation and scaling
            (xtr, row_tr), (xte, row_te) = (xtr[:, :-1], xtr[:, -1:]), (xte[:, :-1], xte[:, -1:])
        keep = ~np.all(np.isnan(xtr), axis=0)
        xtr, xte = xtr[:, keep], xte[:, keep]
        med = np.where(np.isnan(np.nanmedian(xtr, axis=0)), 0.0, np.nanmedian(xtr, axis=0))
        xtr, xte = np.where(np.isnan(xtr), med, xtr), np.where(np.isnan(xte), med, xte)
        mu, sd = xtr.mean(axis=0), xtr.std(axis=0)
        sd = np.where(sd < 1e-8, 1.0, sd)
        xtr, xte = ((xtr - mu) / sd).astype("float32"), ((xte - mu) / sd).astype("float32")
        if row_arch:
            xtr, xte = np.hstack([xtr, row_tr.astype("float32")]), np.hstack([xte, row_te.astype("float32")])
        rng = np.random.default_rng(random_state)
        va, tr = _validation_split(xtr, val_fraction, rng)
        n_val = len(va)
        teacher = None
        if distill > 0 or distill_epochs > 0:
            dense = xtr[:, :-1] if row_arch else xtr
            arrays = [a for a in (seq_arr, hist_arr) if a is not None]
            teacher = _teacher_probs(dense, row_tr[:, 0] if row_arch else None, arrays if row_arch else [], ytr.astype(int), tr, teacher_c,
                                     random_state)
        torch.manual_seed(random_state)
        net = _build(xtr.shape[1])
        if arch == "grud":
            net.grud.set_means(row_tr[tr, 0])
        net = net.to(dev)
        gen = torch.Generator().manual_seed(random_state)
        if pretrain_epochs:
            _pretrain(net.seq, row_tr[tr, 0], dev, gen)
        opt = torch.optim.Adam(net.parameters(), lr=lr, weight_decay=weight_decay)
        loss_fn = nn.BCEWithLogitsLoss()
        Xt, Yt = torch.from_numpy(xtr[tr]).to(dev), torch.from_numpy(ytr[tr]).to(dev)
        Tt = torch.from_numpy(teacher[tr]).to(dev) if teacher is not None else None
        Xv, Yv = (torch.from_numpy(xtr[va]).to(dev), torch.from_numpy(ytr[va]).to(dev)) if n_val else (None, None)
        best, best_state, bad = np.inf, None, 0
        for ep in range(int(distill_epochs) + int(epochs)):
            stage1 = ep < int(distill_epochs)
            net.train()
            perm = torch.randperm(len(Xt), generator=gen)
            for i in range(0, len(perm), batch_size):
                b = perm[i:i + batch_size].to(dev)
                opt.zero_grad()
                o = _logits(net, Xt[b])
                if Tt is not None and stage1:
                    loss = _bce(loss_fn, o, Tt[b])
                elif Tt is not None and distill > 0:
                    loss = (1 - distill) * _bce(loss_fn, o, Yt[b]) + distill * _bce(loss_fn, o, Tt[b])
                else:
                    loss = _bce(loss_fn, o, Yt[b])
                loss.backward()
                opt.step()
            if Xv is not None and not stage1:
                net.eval()
                with torch.no_grad():
                    if arch == "tabm":
                        pv = torch.cat([_prob(_logits(net, Xv[j:j + 8192])) for j in range(0, len(Xv), 8192)]).clamp(1e-7, 1 - 1e-7)
                        v = float(nn.functional.binary_cross_entropy(pv, Yv))
                    else:
                        v = float(loss_fn(_logits(net, Xv), Yv))
                if v < best - 1e-5:
                    best, bad = v, 0
                    best_state = {kk: t.detach().clone() for kk, t in net.state_dict().items()}
                else:
                    bad += 1
                    if bad >= patience:
                        break
        if best_state is not None:
            net.load_state_dict(best_state)
        net.eval()
        if capture is not None:
            seq_enc, hist_enc = getattr(net, "seq", None), getattr(net, "hist", None)
            capture.append({"arch": arch, "state": {kk: t.detach().cpu().clone() for kk, t in net.state_dict().items()
                                                    if not kk.endswith((".tok", ".age", ".x_obs", ".m_obs", ".dt"))},
                            "keep": keep.copy(), "med": med.copy(), "mu": mu.copy(), "sd": sd.copy(), "random_state": random_state,
                            "config": {"hidden": [int(h) for h in hidden], "d_token": int(d_token), "d_model": int(d_model), "dropout": float(dropout),
                                       "history_vocab": int(hist_enc.emb.num_embeddings) if hist_enc is not None else None,
                                       "history_shape": [int(v) for v in hist_arr.shape[1:]] if hist_arr is not None else None,
                                       "vocab": int(seq_enc.vocab) if seq_enc is not None else None,
                                       "with_mask": bool(seq_enc is not None and seq_enc.mask_id is not None),
                                       "days": int(seq_arr.shape[1]) if seq_arr is not None else None,
                                       "tokens_per_day": int(seq_arr.shape[2]) if seq_arr is not None else None}})
            captured = capture[-1]
        else:
            captured = None
        out = []
        t_score = time.time()
        with torch.no_grad(), full_precision(torch):
            for i in range(0, len(xte), 8192):
                out.append(_prob(_logits(net, torch.from_numpy(xte[i:i + 8192]).to(dev))).cpu().numpy())
        if dev.type == "cuda":
            torch.cuda.synchronize()
        if captured is not None:  # the network itself, without the per-stay arrays it was trained on (they are patient rows)
            for enc, names in ((getattr(net, "seq", None), ("tok",)), (getattr(net, "hist", None), ("tok", "age")),
                               (getattr(net, "grud", None), ("x_obs", "m_obs", "dt"))):
                for b_name in names if enc is not None else ():
                    delattr(enc, b_name)
            captured["net"] = net.cpu()
        # 0.50.0: fit and scoring time of the last call (scoring = the forward passes over x_test, after preprocessing)
        fit_predict.timing = {"fit_seconds": round(t_score - t_fit, 3), "score_seconds": round(time.time() - t_score, 4), "n_scored": int(len(xte))}
        return np.concatenate(out).astype("float64") if out else np.zeros(0)

    fit_predict.timing = None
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
