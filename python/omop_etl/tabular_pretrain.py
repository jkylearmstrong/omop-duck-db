"""Recent tabular deep learning (RealMLP, TabPFN adapter) & MEDS pretraining.

1. ``fit_predict_realmlp``: RealMLP-style tabular network (Holzmueller et al.
   2024) with learned periodic/linear-embedding scaling, SiLU residual blocks,
   and cosine-annealed weight decay.
2. ``fit_predict_tabpfn``: Wrapper around ``tabpfn.TabPFNClassifier`` when
   installed (e.g. for few-shot site adaptation).
3. ``pretrain_next_event_encoder``: Self-supervised autoregressive next-code
   pretraining over MEDS event streams (enabling pretraining on all qualifying
   stays before fine-tuning on index stays).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

import numpy as np
import pandas as pd


def _torch():
    try:
        import torch
    except ImportError as exc:
        raise ImportError(
            "Tabular DL and pretraining require PyTorch (`pip install 'omop-duck-db[deep]'`)."
        ) from exc
    return torch


def _prep(x_train: np.ndarray, x_test: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    x_tr = np.asarray(x_train, dtype=np.float32)
    x_te = np.asarray(x_test, dtype=np.float32)
    med = np.nanmedian(x_tr, axis=0)
    med = np.where(np.isnan(med), 0.0, med)
    x_tr = np.where(np.isnan(x_tr), med, x_tr)
    x_te = np.where(np.isnan(x_te), med, x_te)
    mu = x_tr.mean(axis=0)
    sd = np.where(x_tr.std(axis=0) < 1e-6, 1.0, x_tr.std(axis=0))
    return ((x_tr - mu) / sd).astype(np.float32), ((x_te - mu) / sd).astype(np.float32)


def fit_predict_realmlp(
    x_train: np.ndarray,
    y_train: np.ndarray,
    x_test: np.ndarray,
    *,
    width: int = 128,
    n_blocks: int = 2,
    dropout: float = 0.15,
    epochs: int = 30,
    batch_size: int = 256,
    lr: float = 2e-3,
    weight_decay: float = 1e-4,
    random_state: int = 42,
    val_fraction: float = 0.1,
    patience: int = 5,
) -> np.ndarray:
    """Fit a RealMLP-style tabular network and return predicted probabilities.

    Inputs are median-imputed, standardised and smoothly clipped (``x / sqrt(1 + (x / 3)^2)``, as RealMLP's robust preprocessing), so one
    heavy-tailed column cannot saturate the stem. ``val_fraction`` of the training rows is held out **by distinct row** (copies of an
    upsampled row never straddle it; :func:`omop_etl.deep_models._validation_split`) for early stopping with ``patience`` epochs, and the
    best-validation weights predict ``x_test``: without it the network memorised the repeated minority rows of a 50/50 training sample
    (E29 held-out: AUROC 0.651, calibration slope 0.10)."""
    torch = _torch()
    nn = torch.nn
    torch.manual_seed(int(random_state))

    x_tr_s, x_te_s = _prep(x_train, x_test)
    x_tr_s = (x_tr_s / np.sqrt(1.0 + (x_tr_s / 3.0) ** 2)).astype(np.float32)
    x_te_s = (x_te_s / np.sqrt(1.0 + (x_te_s / 3.0) ** 2)).astype(np.float32)
    y_tr = np.asarray(y_train, dtype=np.float32)
    n_in = x_tr_s.shape[1]
    from omop_etl.deep_models import _validation_split

    va, tr_rows = _validation_split(x_tr_s, float(val_fraction), np.random.default_rng(int(random_state)))

    class _RealBlock(nn.Module):
        def __init__(self, d: int, p: float) -> None:
            super().__init__()
            self.net = nn.Sequential(
                nn.LayerNorm(d),
                nn.Linear(d, d),
                nn.SiLU(),
                nn.Dropout(p),
                nn.Linear(d, d),
                nn.Dropout(p),
            )

        def forward(self, x):
            return x + self.net(x)

    class _RealMLP(nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.scale = nn.Parameter(torch.ones(n_in))
            self.stem = nn.Sequential(nn.Linear(n_in, int(width)), nn.SiLU())
            self.blocks = nn.Sequential(*[_RealBlock(int(width), dropout) for _ in range(int(n_blocks))])
            self.head = nn.Sequential(nn.LayerNorm(int(width)), nn.Linear(int(width), 1))

        def forward(self, x):
            return self.head(self.blocks(self.stem(x * self.scale))).squeeze(-1)

    net = _RealMLP()
    opt = torch.optim.AdamW(net.parameters(), lr=lr, weight_decay=weight_decay)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=max(int(epochs), 1))
    bce = nn.BCEWithLogitsLoss()

    x_t = torch.from_numpy(x_tr_s[tr_rows])
    y_t = torch.from_numpy(y_tr[tr_rows])
    x_v = torch.from_numpy(x_tr_s[va]) if len(va) else None
    y_v = torch.from_numpy(y_tr[va]) if len(va) else None
    n = len(x_t)
    best, bad, best_state = float("inf"), 0, None

    for _ in range(int(epochs)):
        net.train()
        perm = torch.randperm(n)
        for i in range(0, n, int(batch_size)):
            idx = perm[i : i + int(batch_size)]
            opt.zero_grad()
            loss = bce(net(x_t[idx]), y_t[idx])
            loss.backward()
            opt.step()
        sched.step()
        if x_v is not None:
            net.eval()
            with torch.no_grad():
                v = float(bce(net(x_v), y_v))
            if v < best - 1e-5:
                best, bad = v, 0
                best_state = {k: t.detach().clone() for k, t in net.state_dict().items()}
            else:
                bad += 1
                if bad >= int(patience):
                    break
    if best_state is not None:
        net.load_state_dict(best_state)

    net.eval()
    with torch.no_grad():
        return torch.sigmoid(net(torch.from_numpy(x_te_s))).cpu().numpy()


def fit_predict_tabpfn(
    x_train: np.ndarray,
    y_train: np.ndarray,
    x_test: np.ndarray,
    *,
    device: str = "auto",
) -> np.ndarray:
    """Fit TabPFNClassifier when ``tabpfn`` is installed (great for small-N site adaptation)."""
    try:
        from tabpfn import TabPFNClassifier  # type: ignore
    except ImportError as exc:
        raise ImportError(
            "TabPFN is not installed. Install via `pip install tabpfn`."
        ) from exc

    x_tr_s, x_te_s = _prep(x_train, x_test)
    clf = TabPFNClassifier(device=device)
    clf.fit(x_tr_s, np.asarray(y_train, dtype=int))
    return clf.predict_proba(x_te_s)[:, 1]


@dataclass
class NextEventPretrainResult:
    """Trained autoregressive event encoder and code vocabulary."""

    vocab: dict[str, int]
    embeddings: np.ndarray
    train_losses: list[float]
    n_sequences: int
    max_len: int = 32
    _gru_state: dict[str, Any] | None = None

    def encode_sequences(
        self,
        token_sequences: Sequence[Sequence[str | int]],
        *,
        batch_size: int = 1024,
        device: str = "auto",
    ) -> np.ndarray:
        """Encode variable-length MEDS code sequences into ``(N, d_model)`` latent representations.

        Uses the final valid GRU hidden state when ``_gru_state`` is available, falling back to
        mean-pooled pretrained token embeddings otherwise.
        """
        d_model = int(self.embeddings.shape[1])
        if len(token_sequences) == 0:
            return np.zeros((0, d_model), dtype=np.float32)

        unk_id = self.vocab.get("<UNK>", 0)
        arr = np.zeros((len(token_sequences), int(self.max_len)), dtype=np.int64)
        lengths = np.zeros(len(token_sequences), dtype=np.int64)
        for i, seq in enumerate(token_sequences):
            tail_seq = list(seq)[-int(self.max_len) :]
            mapped = [
                int(tok) if isinstance(tok, (int, np.integer)) else int(self.vocab.get(str(tok), unk_id))
                for tok in tail_seq
            ]
            mapped = [t for t in mapped if 0 < t < len(self.embeddings)]
            if mapped:
                arr[i, : len(mapped)] = mapped
                lengths[i] = len(mapped)

        if self._gru_state is None:
            out = np.zeros((len(token_sequences), d_model), dtype=np.float32)
            for i, ln in enumerate(lengths):
                if ln > 0:
                    out[i] = self.embeddings[arr[i, :ln]].mean(axis=0)
            return out

        torch = _torch()
        from omop_etl.deep_models import _resolve_device

        dev = _resolve_device(device)
        emb = torch.nn.Embedding.from_pretrained(torch.from_numpy(self.embeddings.astype(np.float32)), freeze=True, padding_idx=0).to(dev)
        gru = torch.nn.GRU(d_model, d_model, batch_first=True).to(dev)
        gru.load_state_dict({k: v.to(dev) for k, v in self._gru_state.items()})
        gru.eval()

        out_parts: list[np.ndarray] = []
        with torch.no_grad():
            for j in range(0, len(arr), int(batch_size)):
                sl = slice(j, j + int(batch_size))
                xb = torch.from_numpy(arr[sl]).to(dev)
                lb = lengths[sl]
                h, _ = gru(emb(xb))
                vec = torch.zeros((len(xb), d_model), dtype=h.dtype, device=dev)
                nz = np.flatnonzero(lb > 0)
                if len(nz):
                    nz_t = torch.from_numpy(nz).to(dev)
                    last_idx = torch.from_numpy(lb[nz] - 1).to(dev)
                    vec[nz_t] = h[nz_t, last_idx]
                out_parts.append(vec.cpu().numpy().astype(np.float32))
        return np.vstack(out_parts)


def pretrain_next_event_encoder(
    meds_df: pd.DataFrame,
    *,
    max_len: int = 32,
    d_model: int = 32,
    epochs: int = 5,
    batch_size: int = 64,
    lr: float = 2e-3,
    random_state: int = 42,
    max_vocab: int | None = None,
    tail: bool = False,
    device: str = "auto",
) -> NextEventPretrainResult:
    """Autoregressive next-code pretraining on a MEDS event DataFrame."""
    torch = _torch()
    nn = torch.nn
    torch.manual_seed(int(random_state))
    from omop_etl.deep_models import _resolve_device

    if meds_df.empty:
        raise ValueError("meds_df cannot be empty.")

    dev = _resolve_device(device)
    df = meds_df.sort_values(["subject_id", "time", "code"], kind="mergesort")
    code_series = df["code"].astype(str)
    if max_vocab is not None and int(max_vocab) > 0:
        top_codes = code_series.value_counts().head(int(max_vocab)).index.tolist()
        vocab: dict[str, int] = {"<PAD>": 0, "<UNK>": 1, **{c: i + 2 for i, c in enumerate(sorted(top_codes))}}
        unk = 1
    else:
        codes = sorted(code_series.unique().tolist())
        vocab = {"<PAD>": 0, **{c: i + 1 for i, c in enumerate(codes)}}
        unk = 0

    seqs: list[list[int]] = []
    win = int(max_len) + 1
    for _, grp in df.groupby("subject_id", sort=False):
        raw_codes = grp["code"].astype(str).tolist()
        sliced = raw_codes[-win:] if tail else raw_codes[:win]
        toks = [vocab.get(c, unk) for c in sliced if vocab.get(c, unk) > 0]
        if len(toks) >= 2:
            seqs.append(toks)

    if not seqs:
        raise ValueError("Need at least one subject with >= 2 events for next-event pretraining.")

    arr = np.zeros((len(seqs), win), dtype=np.int64)
    for r, s in enumerate(seqs):
        arr[r, : len(s)] = s

    x_in = torch.from_numpy(arr[:, :-1]).to(dev)
    y_out = torch.from_numpy(arr[:, 1:]).to(dev)

    emb = nn.Embedding(len(vocab), int(d_model), padding_idx=0).to(dev)
    gru = nn.GRU(int(d_model), int(d_model), batch_first=True).to(dev)
    proj = nn.Linear(int(d_model), len(vocab)).to(dev)

    params = list(emb.parameters()) + list(gru.parameters()) + list(proj.parameters())
    opt = torch.optim.Adam(params, lr=lr)
    ce = nn.CrossEntropyLoss(ignore_index=0)

    losses: list[float] = []
    n = len(x_in)
    for _ in range(int(epochs)):
        perm = torch.randperm(n, device=dev)
        ep_loss = 0.0
        batches = 0
        for i in range(0, n, int(batch_size)):
            idx = perm[i : i + int(batch_size)]
            opt.zero_grad()
            h, _ = gru(emb(x_in[idx]))
            logits = proj(h).reshape(-1, len(vocab))
            loss = ce(logits, y_out[idx].reshape(-1))
            loss.backward()
            opt.step()
            ep_loss += float(loss.item())
            batches += 1
        losses.append(ep_loss / max(batches, 1))

    return NextEventPretrainResult(
        vocab=vocab,
        embeddings=emb.weight.detach().cpu().numpy().copy(),
        train_losses=losses,
        n_sequences=len(seqs),
        max_len=int(max_len),
        _gru_state={k: v.detach().cpu().clone() for k, v in gru.state_dict().items()},
    )
