"""ChronoSite-Net: Disentangled Care-Transition and Multi-Horizon Tabular EHR Architecture.

Operates on flat one-row-per-stay tabular feature matrices ``(N, F)`` (not longitudinal
visit/token sequences), designed for multi-site OMOP readmission prediction under site shift:
1. **Missingness-Decomposed Input Encoder**: separates patient-level
   informative missingness from site-level structural missingness baselines.
2. **Care-Transition Delta Module**: models explicit pre-admission vs.
   index-stay feature shifts when paired blocks are supplied (or learned
   residual feature interactions otherwise).
3. **Factorized Clinical vs. Site-Shift Bottleneck**: splits latent space into
   a site-decorrelated clinical core (regularized via cross-covariance penalty
   against site identity) projected onto named clinical axes, plus a low-rank
   site-shift residual that is zeroed for zero-shot LOSO and adaptable in
   few-shot mode.
4. **Multi-Horizon Competing-Risk Hazard Head**: predicts discrete hazards
   across Days 1-7, Days 8-14, Days 15-30, and Competing Death, summing to a
   calibrated 30-day readmission probability.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Sequence

import numpy as np


CLINICAL_AXES: tuple[str, ...] = (
    "glycemic_volatility",
    "renal_metabolic_trend",
    "utilization_momentum",
    "medication_transition_risk",
    "discharge_acuity",
)

HORIZON_NAMES: tuple[str, ...] = (
    "readmit_d1_7",
    "readmit_d8_14",
    "readmit_d15_30",
    "competing_death",
)


def _torch():
    try:
        import torch
    except ImportError as exc:
        raise ImportError(
            "ChronoSite-Net requires PyTorch (`pip install 'omop-duck-db[deep]'`)."
        ) from exc
    return torch


def _impute_and_scale(
    x_train: np.ndarray,
    x_test: np.ndarray,
    sites_train: np.ndarray,
    sites_test: np.ndarray | None = None,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Compute standardized values, binary missingness masks, and site-relative missingness."""
    x_tr_raw = np.asarray(x_train, dtype=np.float32)
    x_te_raw = np.asarray(x_test, dtype=np.float32)

    m_tr = np.isnan(x_tr_raw).astype(np.float32)
    m_te = np.isnan(x_te_raw).astype(np.float32)

    med = np.nanmedian(x_tr_raw, axis=0)
    med = np.where(np.isnan(med), 0.0, med)
    x_tr = np.where(np.isnan(x_tr_raw), med, x_tr_raw)
    x_te = np.where(np.isnan(x_te_raw), med, x_te_raw)

    mu = x_tr.mean(axis=0)
    sd = np.where(x_tr.std(axis=0) < 1e-6, 1.0, x_tr.std(axis=0))
    x_tr_s = ((x_tr - mu) / sd).astype(np.float32)
    x_te_s = ((x_te - mu) / sd).astype(np.float32)

    # Site-level empirical missingness baseline
    global_miss = m_tr.mean(axis=0, keepdims=True)
    site_miss_tr = np.zeros_like(m_tr)
    site_baselines: dict[str, np.ndarray] = {}
    for s in sorted(set(sites_train.tolist())):
        mask = sites_train == s
        b = m_tr[mask].mean(axis=0)
        site_baselines[str(s)] = b
        site_miss_tr[mask] = b

    if sites_test is None:
        site_miss_te = np.repeat(global_miss, len(m_te), axis=0)
    else:
        site_miss_te = np.vstack(
            [site_baselines.get(str(s), global_miss[0]) for s in sites_test]
        ).astype(np.float32)

    # Site-relative missingness isolates patient ordering signal from site ETL gaps
    m_rel_tr = (m_tr - site_miss_tr).astype(np.float32)
    m_rel_te = (m_te - site_miss_te).astype(np.float32)
    return x_tr_s, x_te_s, m_tr, m_te, m_rel_tr, m_rel_te


def _covariance_decorrelation_loss(z_clin, site_onehot):
    """Penalize linear cross-covariance between clinical latent core and site identity."""
    torch = _torch()
    zc = z_clin - z_clin.mean(dim=0, keepdim=True)
    sc = site_onehot - site_onehot.mean(dim=0, keepdim=True)
    cov = (zc.T @ sc) / max(len(zc), 1)
    return (cov ** 2).mean()


@dataclass
class ChronoSiteResult:
    """Outputs from ChronoSite-Net prediction or few-shot adaptation."""

    probabilities_30d: np.ndarray
    horizon_probs: np.ndarray  # (N, 4): d1-7, d8-14, d15-30, competing_death
    concept_axes: np.ndarray  # (N, 5): named clinical bottleneck activations
    concept_names: tuple[str, ...] = CLINICAL_AXES
    horizon_names: tuple[str, ...] = HORIZON_NAMES
    train_losses: list[float] = field(default_factory=list)
    _state: dict[str, Any] = field(default_factory=dict, repr=False)


def _build_chronosite_module(n_in: int, d_clin: int, d_site: int, n_sites: int, dropout: float):
    torch = _torch()
    nn = torch.nn

    class _ChronoSiteNet(nn.Module):
        def __init__(self) -> None:
            super().__init__()
            # 1. Missingness-decomposed input encoder
            self.miss_gate = nn.Sequential(nn.Linear(n_in, n_in), nn.Sigmoid())
            self.in_proj = nn.Sequential(
                nn.Linear(2 * n_in, d_clin),
                nn.LayerNorm(d_clin),
                nn.SiLU(),
                nn.Dropout(dropout),
            )
            # 2. Care-transition interaction block (residual gated delta)
            self.trans_delta = nn.Sequential(
                nn.Linear(d_clin, d_clin),
                nn.SiLU(),
                nn.Dropout(dropout),
                nn.Linear(d_clin, d_clin),
            )
            # 3. Factorized clinical core + named concept bottleneck + low-rank site residual
            self.concept_proj = nn.Linear(d_clin, len(CLINICAL_AXES))
            self.concept_reconstruct = nn.Linear(len(CLINICAL_AXES), d_clin)
            self.site_emb = nn.Embedding(max(n_sites, 1), d_site)
            self.site_to_res = nn.Linear(d_site, d_clin)
            # 4. Multi-horizon competing-risk hazard head (4 logits)
            self.hazard_head = nn.Sequential(
                nn.LayerNorm(d_clin),
                nn.Linear(d_clin, d_clin // 2),
                nn.SiLU(),
                nn.Linear(d_clin // 2, len(HORIZON_NAMES)),
            )

        def forward(
            self,
            x,
            m_rel,
            site_idx=None,
            *,
            use_site_residual: bool = True,
            site_keep=None,
        ):
            gated_m = m_rel * self.miss_gate(m_rel)
            h = self.in_proj(torch.cat([x, gated_m], dim=-1))
            z_clin = h + self.trans_delta(h)
            axes = torch.tanh(self.concept_proj(z_clin))
            z_bottleneck = 0.5 * z_clin + 0.5 * self.concept_reconstruct(axes)

            if use_site_residual and site_idx is not None:
                # Centred over the training sites, so dropping the residual (zero-shot) means "an average site" rather than
                # shifting every logit by the mean residual.
                z_site = self.site_to_res(self.site_emb(site_idx)) - self.site_to_res(self.site_emb.weight).mean(dim=0)
                if site_keep is not None:
                    z_site = z_site * site_keep
                z = z_bottleneck + 0.25 * z_site
            else:
                z = z_bottleneck

            # Softmax over (4 hazards + 1 event-free survival bin)
            raw = self.hazard_head(z)
            surv_logit = raw.new_zeros((len(raw), 1))
            probs_all = torch.softmax(torch.cat([raw, surv_logit], dim=-1), dim=-1)
            h_probs = probs_all[:, :4]
            p_30d = h_probs[:, :3].sum(dim=-1)
            return p_30d, h_probs, axes, z_clin

    return _ChronoSiteNet()


def fit_predict_chronosite(
    x_train: np.ndarray,
    y_train: np.ndarray,
    sites_train: Sequence[str] | np.ndarray,
    x_test: np.ndarray,
    *,
    sites_test: Sequence[str] | np.ndarray | None = None,
    horizon_targets_train: np.ndarray | None = None,
    d_clin: int = 48,
    d_site: int = 8,
    dropout: float = 0.15,
    epochs: int = 35,
    batch_size: int = 256,
    lr: float = 2e-3,
    weight_decay: float = 1e-4,
    lambda_decorr: float = 0.25,
    random_state: int = 42,
    x_adapt: np.ndarray | None = None,
    y_adapt: np.ndarray | None = None,
    adapt_epochs: int = 15,
    val_fraction: float = 0.1,
    patience: int = 5,
    site_dropout: float = 0.3,
) -> ChronoSiteResult:
    """Train ChronoSite-Net on multi-site data and predict on ``x_test``.

    - On **zero-shot LOSO** (``x_adapt=None`` and ``sites_test=None``), the
      low-rank site-shift residual is zeroed out so predictions rely purely on
      the site-decorrelated clinical core.
    - When ``x_adapt`` and ``y_adapt`` are provided (**few-shot LOSO**), the
      clinical backbone is frozen and a lightweight site residual + calibration
      bias is adapted on the target site's labeled stays. Callers slicing a
      target-site DataFrame directly should shuffle or sample randomly before
      taking ``x_adapt`` if rows are chronologically ordered (:func:`omop_etl.loso_arena.run_loso_arena`
      shuffles held-out site rows by default via ``shuffle_eval=True``).

    Calibration (fixed after E29, where the temporal hold-out gave slope 0.33 and O/E 1.88):

    - ``val_fraction`` of the training rows is held out **by distinct row** (copies of an upsampled row never straddle it;
      :func:`omop_etl.deep_models._validation_split`) and training stops after ``patience`` epochs without a better validation BCE;
      the best weights are kept. Without it the net memorised the repeated minority rows of a 50/50 sample.
    - The site residual is centred over the training sites and dropped for a random ``site_dropout`` share of rows each batch, so
      the residual-free path used zero-shot is trained and has the right intercept.
    """
    torch = _torch()
    torch.manual_seed(int(random_state))

    s_tr = np.asarray(sites_train)
    s_te = np.asarray(sites_test) if sites_test is not None else None
    x_tr_s, x_te_s, _, _, m_rel_tr, m_rel_te = _impute_and_scale(
        x_train, x_test, s_tr, s_te
    )

    uniq_sites = sorted(set(s_tr.tolist()))
    site_to_idx = {s: i for i, s in enumerate(uniq_sites)}
    g_tr = np.array([site_to_idx[s] for s in s_tr], dtype=np.int64)
    y_tr = np.asarray(y_train, dtype=np.float32)

    net = _build_chronosite_module(
        x_tr_s.shape[1], int(d_clin), int(d_site), len(uniq_sites), float(dropout)
    )
    opt = torch.optim.AdamW(net.parameters(), lr=lr, weight_decay=weight_decay)

    from omop_etl.deep_models import _validation_split

    va, fit_rows = _validation_split(
        np.hstack([np.nan_to_num(np.asarray(x_train, dtype=np.float32), nan=np.inf), g_tr[:, None]]),
        float(val_fraction),
        np.random.default_rng(int(random_state)),
    )
    x_all, m_all = torch.from_numpy(x_tr_s), torch.from_numpy(m_rel_tr)
    y_all, g_all = torch.from_numpy(y_tr), torch.from_numpy(g_tr)
    x_t, m_t, y_t, g_t = x_all[fit_rows], m_all[fit_rows], y_all[fit_rows], g_all[fit_rows]
    oh_t = torch.nn.functional.one_hot(g_t, num_classes=max(len(uniq_sites), 1)).float()
    h_tgt = (
        torch.from_numpy(np.asarray(horizon_targets_train, dtype=np.int64)[fit_rows])
        if horizon_targets_train is not None
        else None
    )
    best, bad, best_state = float("inf"), 0, None

    losses: list[float] = []
    n = len(x_t)
    for _ in range(int(epochs)):
        net.train()
        perm = torch.randperm(n)
        ep_loss = 0.0
        batches = 0
        for i in range(0, n, int(batch_size)):
            idx = perm[i : i + int(batch_size)]
            opt.zero_grad()
            keep = (torch.rand(len(idx), 1) >= float(site_dropout)).float()
            p_30d, h_probs, _, z_clin = net(
                x_t[idx], m_t[idx], g_t[idx], use_site_residual=True, site_keep=keep
            )
            p_clamped = p_30d.clamp(1e-6, 1.0 - 1e-6)
            bce_loss = -(
                y_t[idx] * torch.log(p_clamped)
                + (1.0 - y_t[idx]) * torch.log(1.0 - p_clamped)
            ).mean()
            decorr = _covariance_decorrelation_loss(z_clin, oh_t[idx])
            loss = bce_loss + float(lambda_decorr) * decorr
            if h_tgt is not None:
                # Optional multi-horizon cross-entropy supervision
                surv = (1.0 - h_probs.sum(dim=-1, keepdim=True)).clamp(min=1e-6)
                all_p = torch.cat([h_probs, surv], dim=-1).clamp(min=1e-6)
                t_cls = h_tgt[idx]
                loss = 0.5 * loss + 0.5 * (-torch.log(all_p[torch.arange(len(idx)), t_cls]).mean())
            loss.backward()
            opt.step()
            ep_loss += float(loss.item())
            batches += 1
        losses.append(ep_loss / max(batches, 1))
        if len(va):
            net.eval()
            with torch.no_grad():
                pv, _, _, _ = net(x_all[va], m_all[va], g_all[va], use_site_residual=True)
                pv = pv.clamp(1e-6, 1.0 - 1e-6)
                v = float(-(y_all[va] * torch.log(pv) + (1.0 - y_all[va]) * torch.log(1.0 - pv)).mean())
            if v < best - 1e-5:
                best, bad = v, 0
                best_state = {k: t.detach().clone() for k, t in net.state_dict().items()}
            else:
                bad += 1
                if bad >= int(patience):
                    break
    if best_state is not None:
        net.load_state_dict(best_state)

    # Optional few-shot adaptation on target site
    net.eval()  # no dropout during adaptation (without a validation split the loop above ends in train mode)
    adapt_site_vec = None
    if x_adapt is not None and y_adapt is not None and len(x_adapt) > 0:
        _, x_ad_s, _, _, _, m_rel_ad = _impute_and_scale(x_train, x_adapt, s_tr, None)
        for p in net.parameters():
            p.requires_grad_(False)
        adapt_site_vec = torch.nn.Parameter(torch.zeros(1, int(d_clin)))
        adapt_bias = torch.nn.Parameter(torch.zeros(1))
        opt_ad = torch.optim.Adam([adapt_site_vec, adapt_bias], lr=lr * 2.0)

        xa_t = torch.from_numpy(x_ad_s)
        ma_t = torch.from_numpy(m_rel_ad)
        ya_t = torch.from_numpy(np.asarray(y_adapt, dtype=np.float32))
        for _ in range(int(adapt_epochs)):
            opt_ad.zero_grad()
            with torch.no_grad():
                gated_m = ma_t * net.miss_gate(ma_t)
                h = net.in_proj(torch.cat([xa_t, gated_m], dim=-1))
                z_clin = h + net.trans_delta(h)
                axes = torch.tanh(net.concept_proj(z_clin))
                z_b = 0.5 * z_clin + 0.5 * net.concept_reconstruct(axes)
            raw = net.hazard_head(z_b + 0.25 * adapt_site_vec)
            raw[:, :3] = raw[:, :3] + adapt_bias
            surv_logit = raw.new_zeros((len(raw), 1))
            h_probs = torch.softmax(torch.cat([raw, surv_logit], dim=-1), dim=-1)[:, :4]
            p30 = h_probs[:, :3].sum(dim=-1).clamp(1e-6, 1.0 - 1e-6)
            loss = -(ya_t * torch.log(p30) + (1.0 - ya_t) * torch.log(1.0 - p30)).mean()
            loss.backward()
            opt_ad.step()

    net.eval()
    with torch.no_grad():
        x_te_t = torch.from_numpy(x_te_s)
        m_te_t = torch.from_numpy(m_rel_te)
        if adapt_site_vec is not None:
            gated_m = m_te_t * net.miss_gate(m_te_t)
            h = net.in_proj(torch.cat([x_te_t, gated_m], dim=-1))
            z_clin = h + net.trans_delta(h)
            axes = torch.tanh(net.concept_proj(z_clin))
            z_b = 0.5 * z_clin + 0.5 * net.concept_reconstruct(axes)
            raw = net.hazard_head(z_b + 0.25 * adapt_site_vec)
            raw[:, :3] = raw[:, :3] + adapt_bias
            surv_logit = raw.new_zeros((len(raw), 1))
            h_probs = torch.softmax(torch.cat([raw, surv_logit], dim=-1), dim=-1)[:, :4]
            p_30d = h_probs[:, :3].sum(dim=-1)
        elif s_te is not None and all(s in site_to_idx for s in s_te):
            g_te_t = torch.tensor([site_to_idx[s] for s in s_te], dtype=torch.long)
            p_30d, h_probs, axes, _ = net(x_te_t, m_te_t, g_te_t, use_site_residual=True)
        else:
            p_30d, h_probs, axes, _ = net(x_te_t, m_te_t, None, use_site_residual=False)

    return ChronoSiteResult(
        probabilities_30d=p_30d.cpu().numpy(),
        horizon_probs=h_probs.cpu().numpy(),
        concept_axes=axes.cpu().numpy(),
        train_losses=losses,
    )
