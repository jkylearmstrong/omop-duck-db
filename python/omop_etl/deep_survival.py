"""Deep survival and competing-risks models (DeepSurv and DeepHit).

Complements ``omop_etl.survival`` (classical KM / Aalen-Johansen / Fine-Gray)
and ``omop_etl.deep_models`` (binary classifiers) by supporting:
1. **DeepSurv** (Katzman et al. 2018): neural Cox proportional-hazards model
   trained with negative partial log-likelihood.
2. **DeepHit** (Lee et al. 2018): discrete-time neural competing-risks model
   producing cause-specific cumulative incidence functions (e.g., 30-day
   readmission vs. out-of-hospital mortality).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

import numpy as np


def _torch():
    try:
        import torch
    except ImportError as exc:
        raise ImportError(
            "Deep survival models require PyTorch (`pip install 'omop-duck-db[deep]'`)."
        ) from exc
    return torch


def _standardize(
    x_train: np.ndarray,
    x_test: np.ndarray | None = None,
) -> tuple[np.ndarray, np.ndarray | None, np.ndarray, np.ndarray]:
    x_tr = np.asarray(x_train, dtype=np.float32)
    med = np.nanmedian(x_tr, axis=0)
    med = np.where(np.isnan(med), 0.0, med)
    x_tr = np.where(np.isnan(x_tr), med, x_tr)
    mu = x_tr.mean(axis=0)
    sd = x_tr.std(axis=0)
    sd = np.where(sd < 1e-6, 1.0, sd)
    x_tr_s = ((x_tr - mu) / sd).astype(np.float32)
    if x_test is None:
        return x_tr_s, None, mu, sd
    x_te = np.asarray(x_test, dtype=np.float32)
    x_te = np.where(np.isnan(x_te), med, x_te)
    x_te_s = ((x_te - mu) / sd).astype(np.float32)
    return x_tr_s, x_te_s, mu, sd


@dataclass
class DeepSurvResult:
    """Fitted DeepSurv model and predicted log-risk / risk scores."""

    risk_scores: np.ndarray
    train_losses: list[float]


def fit_predict_deepsurv(
    x_train: np.ndarray,
    time_train: np.ndarray,
    event_train: np.ndarray,
    x_test: np.ndarray,
    *,
    hidden: Sequence[int] = (64, 32),
    dropout: float = 0.1,
    epochs: int = 30,
    lr: float = 1e-3,
    weight_decay: float = 1e-4,
    random_state: int = 42,
) -> DeepSurvResult:
    """Fit DeepSurv (neural Cox PH) and return predicted log-risk scores on ``x_test``."""
    torch = _torch()
    nn = torch.nn
    torch.manual_seed(int(random_state))

    x_tr_s, x_te_s, _, _ = _standardize(x_train, x_test)
    t_tr = np.asarray(time_train, dtype=np.float32)
    e_tr = (np.asarray(event_train) > 0).astype(np.float32)

    order = np.argsort(-t_tr, kind="mergesort")
    x_ord = torch.from_numpy(x_tr_s[order])
    e_ord = torch.from_numpy(e_tr[order])
    # Breslow ties: everyone with the same time is in the risk set, so use the cumulative sum at the last row of each tied time
    risk_end = torch.from_numpy(np.searchsorted(-t_tr[order], -t_tr[order], side="right").astype(np.int64) - 1)

    layers: list = []
    in_dim = x_tr_s.shape[1]
    for h in hidden:
        layers.extend([nn.Linear(in_dim, int(h)), nn.ReLU(), nn.Dropout(dropout)])
        in_dim = int(h)
    layers.append(nn.Linear(in_dim, 1))
    net = nn.Sequential(*layers)

    opt = torch.optim.Adam(net.parameters(), lr=lr, weight_decay=weight_decay)
    losses: list[float] = []

    net.train()
    for _ in range(int(epochs)):
        opt.zero_grad()
        log_risk = net(x_ord).squeeze(-1)
        log_risk = torch.clamp(log_risk, -20.0, 20.0)
        exp_risk = torch.exp(log_risk)
        cum_exp = torch.cumsum(exp_risk, dim=0)[risk_end]
        log_cum_exp = torch.log(cum_exp.clamp(min=1e-8))
        n_events = e_ord.sum().clamp(min=1.0)
        loss = -((log_risk - log_cum_exp) * e_ord).sum() / n_events
        loss.backward()
        opt.step()
        losses.append(float(loss.item()))

    net.eval()
    with torch.no_grad():
        pred = net(torch.from_numpy(x_te_s)).squeeze(-1).cpu().numpy()
    return DeepSurvResult(risk_scores=pred, train_losses=losses)


@dataclass
class DeepHitResult:
    """Fitted DeepHit competing-risks model and predicted CIFs."""

    cif: np.ndarray  # shape (n_test, n_causes, n_bins)
    time_bins: np.ndarray
    train_losses: list[float]


def fit_predict_deephit(
    x_train: np.ndarray,
    time_train: np.ndarray,
    event_train: np.ndarray,
    x_test: np.ndarray,
    *,
    n_bins: int = 10,
    hidden: Sequence[int] = (64, 32),
    dropout: float = 0.1,
    epochs: int = 30,
    batch_size: int = 256,
    lr: float = 1e-3,
    weight_decay: float = 1e-4,
    random_state: int = 42,
) -> DeepHitResult:
    """Fit a discrete-time DeepHit competing-risks network.

    ``event_train`` uses ``0`` for censoring and ``1..K`` for competing event
    causes (e.g., ``1 = readmission``, ``2 = out-of-hospital death``).
    Returns cumulative incidence ``cif`` of shape ``(N_test, K, n_bins)``.

    Time bins are quantiles of the **event** times (censored times would
    collapse them when most stays are censored at the horizon), with the last
    edge at the largest training time; duplicate edges are dropped, so the
    returned ``time_bins`` may hold fewer than ``n_bins`` bins. The network has
    one extra output for "no event by the last bin", so a stay's cumulative
    incidence at the horizon is a probability below 1, not a constant.
    """
    torch = _torch()
    nn = torch.nn
    torch.manual_seed(int(random_state))

    x_tr_s, x_te_s, _, _ = _standardize(x_train, x_test)
    t_tr = np.asarray(time_train, dtype=np.float32)
    e_tr = np.asarray(event_train, dtype=np.int64)
    n_causes = max(int(e_tr.max()), 1)

    t_ev = t_tr[e_tr > 0] if bool((e_tr > 0).any()) else t_tr
    edges = np.unique(np.quantile(t_ev, np.linspace(0.0, 1.0, int(n_bins) + 1)))
    edges[0] = min(float(edges[0]), float(t_tr.min()))
    edges = np.unique(np.append(edges[:-1], float(t_tr.max()) + 1e-4)) if len(edges) > 1 else np.array([edges[0], float(t_tr.max()) + 1e-4])
    n_bins = len(edges) - 1
    bin_idx = np.clip(np.digitize(t_tr, edges[1:-1], right=False), 0, int(n_bins) - 1)

    in_dim = x_tr_s.shape[1]
    layers: list = []
    for h in hidden:
        layers.extend([nn.Linear(in_dim, int(h)), nn.ReLU(), nn.Dropout(dropout)])
        in_dim = int(h)
    layers.append(nn.Linear(in_dim, n_causes * int(n_bins) + 1))  # + "no event by the last bin"
    net = nn.Sequential(*layers)

    opt = torch.optim.Adam(net.parameters(), lr=lr, weight_decay=weight_decay)
    x_tensor = torch.from_numpy(x_tr_s)
    b_tensor = torch.from_numpy(bin_idx.astype(np.int64))
    e_tensor = torch.from_numpy(e_tr)

    losses: list[float] = []
    n = len(x_tr_s)
    net.train()
    for _ in range(int(epochs)):
        perm = torch.randperm(n)
        ep_loss = 0.0
        n_batches = 0
        for i in range(0, n, int(batch_size)):
            idx = perm[i : i + int(batch_size)]
            logits = net(x_tensor[idx])  # (B, K * T + 1)
            probs = torch.softmax(logits, dim=-1)[:, :-1].reshape(-1, n_causes, int(n_bins))

            ev = e_tensor[idx]
            tb = b_tensor[idx]
            loss_terms = []

            uncens = ev > 0
            if bool(uncens.any()):
                p_ev = probs[uncens, ev[uncens] - 1, tb[uncens]].clamp(min=1e-7)
                loss_terms.append(-torch.log(p_ev).sum())

            cens = ev == 0
            if bool(cens.any()):
                p_c = probs[cens]  # (Bc, K, T)
                # Survival beyond tb: 1 - sum_{k, t <= tb} P(k, t)
                t_mask = torch.arange(int(n_bins)).unsqueeze(0) <= tb[cens].unsqueeze(1)
                cif_at_t = (p_c.sum(dim=1) * t_mask.float()).sum(dim=1)
                surv = (1.0 - cif_at_t).clamp(min=1e-7)
                loss_terms.append(-torch.log(surv).sum())

            loss = sum(loss_terms) / len(idx)  # per-stay mean: summing the two group means over-weighted the (rarer) events
            opt.zero_grad()
            loss.backward()
            opt.step()
            ep_loss += float(loss.item())
            n_batches += 1
        losses.append(ep_loss / max(n_batches, 1))

    net.eval()
    with torch.no_grad():
        te_probs = torch.softmax(net(torch.from_numpy(x_te_s)), dim=-1)[:, :-1].reshape(
            len(x_te_s), n_causes, int(n_bins)
        )
        cif = torch.cumsum(te_probs, dim=-1).cpu().numpy()

    return DeepHitResult(cif=cif, time_bins=edges[1:], train_losses=losses)
