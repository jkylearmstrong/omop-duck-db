"""Cross-site transportability & domain-adaptation trainers for OMOP models.

Provides three PyTorch strategies for multi-site EHR generalization:
1. ``fit_predict_groupdro``: GroupDRO (Sagawa et al. 2020), optimizing worst-site
   binary cross-entropy across health systems via exponentiated-gradient weights.
2. ``fit_predict_dann``: Domain-Adversarial Neural Network (Ganin et al. 2016)
   with a gradient-reversal layer to learn site-invariant representations.
3. ``fit_predict_site_adapters``: Shared backbone frozen/adapted with
   lightweight per-site affine calibration heads for minimal local adaptation.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Sequence

import numpy as np


def _torch():
    try:
        import torch
    except ImportError as exc:
        raise ImportError(
            "Domain adaptation trainers require PyTorch (`pip install 'omop-duck-db[deep]'`)."
        ) from exc
    return torch


def _prep_xy(
    x_train: np.ndarray,
    x_test: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    x_tr = np.asarray(x_train, dtype=np.float32)
    x_te = np.asarray(x_test, dtype=np.float32)
    med = np.nanmedian(x_tr, axis=0)
    med = np.where(np.isnan(med), 0.0, med)
    x_tr = np.where(np.isnan(x_tr), med, x_tr)
    x_te = np.where(np.isnan(x_te), med, x_te)
    mu = x_tr.mean(axis=0)
    sd = np.where(x_tr.std(axis=0) < 1e-6, 1.0, x_tr.std(axis=0))
    return ((x_tr - mu) / sd).astype(np.float32), ((x_te - mu) / sd).astype(np.float32)


@dataclass
class DomainAdaptResult:
    """Predictions and diagnostics from a domain-adaptation run."""

    probabilities: np.ndarray
    site_weights: dict[str, float] = field(default_factory=dict)
    train_losses: list[float] = field(default_factory=list)


def fit_predict_groupdro(
    x_train: np.ndarray,
    y_train: np.ndarray,
    sites_train: Sequence[str] | np.ndarray,
    x_test: np.ndarray,
    *,
    hidden: Sequence[int] = (64, 32),
    dropout: float = 0.1,
    epochs: int = 30,
    lr: float = 1e-3,
    group_eta: float = 0.1,
    random_state: int = 42,
) -> DomainAdaptResult:
    """Train an MLP with GroupDRO across sites to optimize worst-site loss."""
    torch = _torch()
    nn = torch.nn
    torch.manual_seed(int(random_state))

    x_tr_s, x_te_s = _prep_xy(x_train, x_test)
    y_tr = np.asarray(y_train, dtype=np.float32)
    sites_arr = np.asarray(sites_train)
    uniq_sites = sorted(set(sites_arr.tolist()))
    site_to_idx = {s: i for i, s in enumerate(uniq_sites)}
    g_tr = np.array([site_to_idx[s] for s in sites_arr], dtype=np.int64)

    layers: list = []
    in_dim = x_tr_s.shape[1]
    for h in hidden:
        layers.extend([nn.Linear(in_dim, int(h)), nn.ReLU(), nn.Dropout(dropout)])
        in_dim = int(h)
    layers.append(nn.Linear(in_dim, 1))
    net = nn.Sequential(*layers)

    opt = torch.optim.Adam(net.parameters(), lr=lr)
    bce = nn.BCEWithLogitsLoss(reduction="none")
    x_t = torch.from_numpy(x_tr_s)
    y_t = torch.from_numpy(y_tr)
    g_t = torch.from_numpy(g_tr)

    n_groups = len(uniq_sites)
    q = torch.ones(n_groups, dtype=torch.float32) / max(n_groups, 1)
    losses: list[float] = []

    net.train()
    for _ in range(int(epochs)):
        opt.zero_grad()
        per_ex = bce(net(x_t).squeeze(-1), y_t)
        group_losses = torch.zeros(n_groups, dtype=torch.float32)
        for gi in range(n_groups):
            mask = g_t == gi
            if bool(mask.any()):
                group_losses[gi] = per_ex[mask].mean()
        with torch.no_grad():
            q = q * torch.exp(float(group_eta) * group_losses.detach())
            q = q / q.sum().clamp(min=1e-12)
        loss = (q * group_losses).sum()
        loss.backward()
        opt.step()
        losses.append(float(loss.item()))

    net.eval()
    with torch.no_grad():
        probs = torch.sigmoid(net(torch.from_numpy(x_te_s)).squeeze(-1)).cpu().numpy()

    return DomainAdaptResult(
        probabilities=probs,
        site_weights={s: float(q[i].item()) for i, s in enumerate(uniq_sites)},
        train_losses=losses,
    )


def fit_predict_dann(
    x_train: np.ndarray,
    y_train: np.ndarray,
    sites_train: Sequence[str] | np.ndarray,
    x_test: np.ndarray,
    *,
    hidden: Sequence[int] = (64, 32),
    dropout: float = 0.1,
    epochs: int = 30,
    lr: float = 1e-3,
    lambda_adv: float = 0.5,
    random_state: int = 42,
) -> DomainAdaptResult:
    """Train a Domain-Adversarial Neural Network (DANN) with gradient reversal."""
    torch = _torch()
    nn = torch.nn
    torch.manual_seed(int(random_state))

    class _GradReverse(torch.autograd.Function):
        @staticmethod
        def forward(ctx, x, alpha):
            ctx.alpha = alpha
            return x.view_as(x)

        @staticmethod
        def backward(ctx, grad_output):
            return -ctx.alpha * grad_output, None

    x_tr_s, x_te_s = _prep_xy(x_train, x_test)
    y_tr = np.asarray(y_train, dtype=np.float32)
    sites_arr = np.asarray(sites_train)
    uniq_sites = sorted(set(sites_arr.tolist()))
    site_to_idx = {s: i for i, s in enumerate(uniq_sites)}
    g_tr = np.array([site_to_idx[s] for s in sites_arr], dtype=np.int64)

    enc_layers: list = []
    in_dim = x_tr_s.shape[1]
    for h in hidden:
        enc_layers.extend([nn.Linear(in_dim, int(h)), nn.ReLU(), nn.Dropout(dropout)])
        in_dim = int(h)
    encoder = nn.Sequential(*enc_layers)
    task_head = nn.Linear(in_dim, 1)
    site_head = nn.Sequential(nn.Linear(in_dim, max(16, in_dim // 2)), nn.ReLU(), nn.Linear(max(16, in_dim // 2), len(uniq_sites)))

    params = list(encoder.parameters()) + list(task_head.parameters()) + list(site_head.parameters())
    opt = torch.optim.Adam(params, lr=lr)
    bce = nn.BCEWithLogitsLoss()
    ce = nn.CrossEntropyLoss()

    x_t = torch.from_numpy(x_tr_s)
    y_t = torch.from_numpy(y_tr)
    g_t = torch.from_numpy(g_tr)

    losses: list[float] = []
    encoder.train()
    task_head.train()
    site_head.train()
    for _ in range(int(epochs)):
        opt.zero_grad()
        z = encoder(x_t)
        y_loss = bce(task_head(z).squeeze(-1), y_t)
        s_loss = ce(site_head(_GradReverse.apply(z, float(lambda_adv))), g_t)
        loss = y_loss + s_loss
        loss.backward()
        opt.step()
        losses.append(float(loss.item()))

    encoder.eval()
    task_head.eval()
    with torch.no_grad():
        probs = torch.sigmoid(task_head(encoder(torch.from_numpy(x_te_s))).squeeze(-1)).cpu().numpy()

    return DomainAdaptResult(probabilities=probs, train_losses=losses)


def fit_predict_site_adapters(
    x_train: np.ndarray,
    y_train: np.ndarray,
    x_adapt: np.ndarray,
    y_adapt: np.ndarray,
    x_test: np.ndarray,
    *,
    hidden: Sequence[int] = (64, 32),
    epochs_base: int = 25,
    epochs_adapt: int = 15,
    lr: float = 1e-3,
    random_state: int = 42,
) -> DomainAdaptResult:
    """Train a shared backbone on ``x_train``, then adapt a lightweight head on ``x_adapt``."""
    torch = _torch()
    nn = torch.nn
    torch.manual_seed(int(random_state))

    x_tr_s, x_te_s = _prep_xy(x_train, x_test)
    _, x_ad_s = _prep_xy(x_train, x_adapt)

    enc_layers: list = []
    in_dim = x_tr_s.shape[1]
    for h in hidden:
        enc_layers.extend([nn.Linear(in_dim, int(h)), nn.ReLU()])
        in_dim = int(h)
    encoder = nn.Sequential(*enc_layers)
    head = nn.Linear(in_dim, 1)

    opt_base = torch.optim.Adam(list(encoder.parameters()) + list(head.parameters()), lr=lr)
    bce = nn.BCEWithLogitsLoss()
    x_t = torch.from_numpy(x_tr_s)
    y_t = torch.from_numpy(np.asarray(y_train, dtype=np.float32))

    losses: list[float] = []
    for _ in range(int(epochs_base)):
        opt_base.zero_grad()
        loss = bce(head(encoder(x_t)).squeeze(-1), y_t)
        loss.backward()
        opt_base.step()
        losses.append(float(loss.item()))

    for p in encoder.parameters():
        p.requires_grad_(False)
    adapter = nn.Linear(in_dim, 1)
    with torch.no_grad():
        adapter.weight.copy_(head.weight)
        adapter.bias.copy_(head.bias)

    opt_ad = torch.optim.Adam(adapter.parameters(), lr=lr * 2.0)
    x_a = torch.from_numpy(x_ad_s)
    y_a = torch.from_numpy(np.asarray(y_adapt, dtype=np.float32))
    with torch.no_grad():
        z_a = encoder(x_a)
    for _ in range(int(epochs_adapt)):
        opt_ad.zero_grad()
        loss = bce(adapter(z_a).squeeze(-1), y_a)
        loss.backward()
        opt_ad.step()
        losses.append(float(loss.item()))

    encoder.eval()
    adapter.eval()
    with torch.no_grad():
        probs = torch.sigmoid(adapter(encoder(torch.from_numpy(x_te_s))).squeeze(-1)).cpu().numpy()

    return DomainAdaptResult(probabilities=probs, train_losses=losses)
