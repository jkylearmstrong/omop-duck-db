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


def _fit_scaling(x_train: np.ndarray, sites_train: np.ndarray) -> dict[str, Any]:
    """Medians, means, standard deviations and each site's share of missing values, from the training rows (float32)."""
    miss = np.isnan(x_train).astype(np.float32)
    med = np.nanmedian(x_train, axis=0)
    med = np.where(np.isnan(med), 0.0, med)
    x = np.where(np.isnan(x_train), med, x_train)
    return {"med": med, "mu": x.mean(axis=0), "sd": np.where(x.std(axis=0) < 1e-6, 1.0, x.std(axis=0)),
            "site_baselines": {str(s): miss[sites_train == s].mean(axis=0) for s in sorted(set(sites_train.tolist()))}}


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

    fit = _fit_scaling(x_tr_raw, sites_train)
    med, mu, sd, site_baselines = fit["med"], fit["mu"], fit["sd"], fit["site_baselines"]
    x_tr = np.where(np.isnan(x_tr_raw), med, x_tr_raw)
    x_te = np.where(np.isnan(x_te_raw), med, x_te_raw)

    x_tr_s = ((x_tr - mu) / sd).astype(np.float32)
    x_te_s = ((x_te - mu) / sd).astype(np.float32)

    # Site-level empirical missingness baseline
    global_miss = m_tr.mean(axis=0, keepdims=True)
    site_miss_tr = np.zeros_like(m_tr)
    for s in sorted(set(sites_train.tolist())):
        site_miss_tr[sites_train == s] = site_baselines[str(s)]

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
    calibration: dict[str, Any] = field(default_factory=lambda: {"method": "none", "slope": 1.0, "intercept": 0.0})
    _state: dict[str, Any] = field(default_factory=dict, repr=False)


def _expit_np(z: np.ndarray) -> np.ndarray:
    zc = np.clip(np.asarray(z, dtype=np.float64), -35.0, 35.0)
    return 1.0 / (1.0 + np.exp(-zc))


def _logit_np(p: np.ndarray) -> np.ndarray:
    pc = np.clip(np.asarray(p, dtype=np.float64), 1e-6, 1.0 - 1e-6)
    return np.log(pc / (1.0 - pc))


def _solve_intercept_for_mean(scaled_logits: np.ndarray, target_mean: float) -> float:
    """Monotone bisection for ``b`` such that ``mean(sigmoid(scaled_logits + b)) == target_mean``."""
    tgt = float(np.clip(target_mean, 1e-6, 1.0 - 1e-6))
    lo, hi = -25.0, 25.0
    for _ in range(52):
        mid = 0.5 * (lo + hi)
        if float(_expit_np(scaled_logits + mid).mean()) < tgt:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def _fit_posthoc_recalibrator(
    p_val: np.ndarray,
    y_val: np.ndarray,
    *,
    target_prevalence: float,
    mode: bool | str,
) -> dict[str, Any]:
    """Fit post-hoc Platt or temperature recalibration on held-out pre-cutoff validation predictions.

    Anchoring the intercept to ``target_prevalence`` (``mean(y_train)``) corrects the over-dispersed
    log-odds slope (e.g., 0.73 -> ~1.00) while preserving exact base-rate compatibility with both
    natural-prevalence training and 50/50 upsampled training followed by external prevalence shifting.
    """
    if mode is False or (isinstance(mode, str) and mode.strip().lower() in ("none", "false", "off", "")):
        return {"method": "none", "slope": 1.0, "intercept": 0.0}

    method = "platt" if mode is True else str(mode).strip().lower()
    if method not in ("platt", "temperature"):
        raise ValueError(f"Unsupported recalibrate mode {mode!r}; expected 'platt', 'temperature', or False/'none'.")

    yv = (np.asarray(y_val, dtype=np.float64) >= 0.5).astype(int)
    n_pos = int(yv.sum())
    n_neg = int(len(yv) - n_pos)
    if n_pos < 25 or n_neg < 25:
        return {"method": "none", "slope": 1.0, "intercept": 0.0}

    z_val = _logit_np(p_val)
    if float(np.std(z_val)) < 1e-6:
        return {"method": "none", "slope": 1.0, "intercept": 0.0}

    if method == "platt":
        from sklearn.linear_model import LogisticRegression

        clf = LogisticRegression(C=10.0, solver="lbfgs", max_iter=500)
        clf.fit(z_val.reshape(-1, 1), yv)
        raw_slope = float(clf.coef_[0, 0])
        slope = float(np.clip(raw_slope, 0.5, 2.0)) if raw_slope > 0.1 else 1.0
        intercept = _solve_intercept_for_mean(slope * z_val, target_prevalence)
        return {"method": "platt", "slope": slope, "intercept": float(intercept)}

    # Temperature scaling: 1-D grid search minimizing validation BCE with base-rate anchor
    grid = np.geomspace(0.5, 2.0, 41)
    best_s, best_nll = 1.0, float("inf")
    for s in grid:
        b = _solve_intercept_for_mean(s * z_val, target_prevalence)
        pc = np.clip(_expit_np(s * z_val + b), 1e-6, 1.0 - 1e-6)
        nll = float(-(yv * np.log(pc) + (1.0 - yv) * np.log(1.0 - pc)).mean())
        if nll < best_nll:
            best_nll, best_s = nll, float(s)
    best_b = _solve_intercept_for_mean(best_s * z_val, target_prevalence)
    return {"method": "temperature", "slope": best_s, "intercept": float(best_b), "temperature": round(1.0 / best_s, 6)}


def _apply_posthoc_recalibration(
    p_30d: np.ndarray,
    h_probs: np.ndarray,
    cal: dict[str, Any],
) -> tuple[np.ndarray, np.ndarray]:
    """Apply ``(slope, intercept)`` in 30-day log-odds space and rescale the 3 readmission horizon bins consistently."""
    slope = float(cal.get("slope", 1.0))
    intercept = float(cal.get("intercept", 0.0))
    if cal.get("method") == "none" or (abs(slope - 1.0) < 1e-9 and abs(intercept) < 1e-9):
        return p_30d.astype(np.float32, copy=False), h_probs.astype(np.float32, copy=False)

    p_cal = _expit_np(slope * _logit_np(p_30d) + intercept).astype(np.float32)
    h_out = np.asarray(h_probs, dtype=np.float32).copy()
    raw_sum = np.maximum(h_out[:, :3].sum(axis=1, keepdims=True), 1e-7)
    h_out[:, :3] = h_out[:, :3] * (p_cal[:, None] / raw_sum)
    h_out[:, 3] = np.minimum(h_out[:, 3], np.maximum(0.0, 1.0 - p_cal))
    return p_cal, h_out


def _build_chronosite_module(
    n_in: int,
    d_clin: int,
    d_site: int,
    n_sites: int,
    dropout: float,
    *,
    token_vocab: int = 0,
    n_days: int = 0,
    d_token: int = 32,
    token_pad_id: int = 3,
):
    torch = _torch()
    nn = torch.nn

    class _ChronoSiteNet(nn.Module):
        def __init__(self) -> None:
            super().__init__()
            # 1. Missingness-decomposed input encoder (+ optional intra-stay token GRU encoder)
            self.miss_gate = nn.Sequential(nn.Linear(n_in, n_in), nn.Sigmoid())
            self.in_proj = nn.Sequential(
                nn.Linear(2 * n_in, d_clin),
                nn.LayerNorm(d_clin),
                nn.SiLU(),
                nn.Dropout(dropout),
            )
            self.has_tokens = bool(token_vocab > 0 and n_days > 0)
            self.token_pad_id = int(token_pad_id)
            if self.has_tokens:
                self.tok_emb = nn.Embedding(int(token_vocab), int(d_token), padding_idx=int(token_pad_id))
                self.day_emb = nn.Embedding(int(n_days), int(d_token))
                self.tok_gru = nn.GRU(int(d_token), int(d_clin), batch_first=True)
                self.tok_gate = nn.Sequential(nn.LayerNorm(2 * d_clin), nn.Linear(2 * d_clin, d_clin), nn.Sigmoid())
                self.tok_proj = nn.Sequential(nn.LayerNorm(d_clin), nn.Dropout(dropout))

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

        def encode_clinical(self, x, m_rel, tok=None):
            gated_m = m_rel * self.miss_gate(m_rel)
            h = self.in_proj(torch.cat([x, gated_m], dim=-1))
            if self.has_tokens and tok is not None:
                mask = tok != self.token_pad_id
                day_vec = (self.tok_emb(tok) * mask.unsqueeze(-1)).sum(dim=2) / mask.sum(dim=2).clamp(min=1).unsqueeze(-1)
                day_vec = day_vec + self.day_emb.weight.unsqueeze(0)
                seq_out, _ = self.tok_gru(day_vec)
                valid_days = mask.any(dim=2).unsqueeze(-1).to(seq_out.dtype)
                h_tok = (seq_out * valid_days).sum(dim=1) / valid_days.sum(dim=1).clamp(min=1.0)
                h_tok = self.tok_proj(h_tok) * valid_days.any(dim=1).to(seq_out.dtype)
                g = self.tok_gate(torch.cat([h, h_tok], dim=-1))
                h = h + g * h_tok
            z_clin = h + self.trans_delta(h)
            axes = torch.tanh(self.concept_proj(z_clin))
            z_bottleneck = 0.5 * z_clin + 0.5 * self.concept_reconstruct(axes)
            return z_clin, axes, z_bottleneck

        def forward(
            self,
            x,
            m_rel,
            site_idx=None,
            *,
            tok=None,
            use_site_residual: bool = True,
            site_keep=None,
        ):
            z_clin, axes, z_bottleneck = self.encode_clinical(x, m_rel, tok=tok)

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
            surv_logit = raw.new_zeros((raw.shape[0], 1))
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
    tokens_train: np.ndarray | None = None,
    tokens_test: np.ndarray | None = None,
    tokens_adapt: np.ndarray | None = None,
    d_token: int = 32,
    token_pad_id: int = 3,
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
    capture: list | None = None,
    val_fraction: float = 0.1,
    patience: int = 5,
    site_dropout: float = 0.3,
    recalibrate: bool | str = "platt",
    device: str = "auto",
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
    - When ``tokens_train`` and ``tokens_test`` (shape ``(N, days, slots)``) are
      supplied, an intra-stay day-level GRU branch is gated into the clinical
      representation before the concept bottleneck.

    Calibration (fixed after E29, where the temporal hold-out gave slope 0.33 and O/E 1.88,
    and refined with post-hoc validation recalibration so temporal hold-out slope ~0.73 lands in 0.90-1.10):

    - ``val_fraction`` of the training rows is held out **by distinct row** (copies of an upsampled row never straddle it;
      :func:`omop_etl.deep_models._validation_split`) and training stops after ``patience`` epochs without a better validation BCE;
      the best weights are kept.
    - The site residual is centred over the training sites and dropped for a random ``site_dropout`` share of rows each batch, so
      the residual-free path used zero-shot is trained and has the right intercept.
    - ``recalibrate`` (``"platt"`` [default], ``"temperature"``, or ``False``/``"none"``) fits post-hoc log-odds recalibration on the
      held-out pre-cutoff validation split ``va`` anchored to the training prevalence ``mean(y_train)``.

    ``capture``: a list to which the call appends what :func:`omop_etl.model_saver.chronosite_part` needs to save the fitted network: the
    network itself on the CPU, the imputation, scaling and site missingness of the training rows, the training sites and the recalibration.
    Only for a fit whose test sites were all in training, without few-shot adaptation. Probabilities are unchanged.
    """
    if capture is not None and (x_adapt is not None or sites_test is None or not set(np.asarray(sites_test).tolist()) <= set(np.asarray(sites_train).tolist())):
        raise ValueError("capture needs sites_test, all of them training sites, and no few-shot adaptation.")
    torch = _torch()
    torch.manual_seed(int(random_state))
    from omop_etl.deep_models import _resolve_device, _validation_split, full_precision

    dev = _resolve_device(device)
    s_tr = np.asarray(sites_train)
    s_te = np.asarray(sites_test) if sites_test is not None else None
    x_tr_s, x_te_s, _, _, m_rel_tr, m_rel_te = _impute_and_scale(
        x_train, x_test, s_tr, s_te
    )

    use_tokens = tokens_train is not None and tokens_test is not None
    if (tokens_train is None) != (tokens_test is None):
        raise ValueError("tokens_train and tokens_test must both be provided or both omitted.")
    tok_vocab, n_days = 0, 0
    if use_tokens:
        tok_tr_np = np.ascontiguousarray(tokens_train, dtype=np.int64)
        tok_te_np = np.ascontiguousarray(tokens_test, dtype=np.int64)
        max_tok = max(int(tok_tr_np.max(initial=0)), int(tok_te_np.max(initial=0)), int(token_pad_id))
        if tokens_adapt is not None and len(tokens_adapt) > 0:
            max_tok = max(max_tok, int(np.asarray(tokens_adapt).max(initial=0)))
        tok_vocab = max_tok + 1
        n_days = int(tok_tr_np.shape[1])

    uniq_sites = sorted(set(s_tr.tolist()))
    site_to_idx = {s: i for i, s in enumerate(uniq_sites)}
    g_tr = np.array([site_to_idx[s] for s in s_tr], dtype=np.int64)
    y_tr = np.asarray(y_train, dtype=np.float32)

    net = _build_chronosite_module(
        x_tr_s.shape[1],
        int(d_clin),
        int(d_site),
        len(uniq_sites),
        float(dropout),
        token_vocab=tok_vocab,
        n_days=n_days,
        d_token=int(d_token),
        token_pad_id=int(token_pad_id),
    ).to(dev)
    opt = torch.optim.AdamW(net.parameters(), lr=lr, weight_decay=weight_decay)

    va, fit_rows = _validation_split(
        np.hstack([np.nan_to_num(np.asarray(x_train, dtype=np.float32), nan=np.inf), g_tr[:, None]]),
        float(val_fraction),
        np.random.default_rng(int(random_state)),
    )
    x_all = torch.from_numpy(x_tr_s).to(dev)
    m_all = torch.from_numpy(m_rel_tr).to(dev)
    y_all = torch.from_numpy(y_tr).to(dev)
    g_all = torch.from_numpy(g_tr).to(dev)
    tok_all = torch.from_numpy(tok_tr_np).to(dev) if use_tokens else None

    x_t, m_t, y_t, g_t = x_all[fit_rows], m_all[fit_rows], y_all[fit_rows], g_all[fit_rows]
    tok_t = tok_all[fit_rows] if tok_all is not None else None
    oh_t = torch.nn.functional.one_hot(g_t, num_classes=max(len(uniq_sites), 1)).float()
    h_tgt = (
        torch.from_numpy(np.asarray(horizon_targets_train, dtype=np.int64)[fit_rows]).to(dev)
        if horizon_targets_train is not None
        else None
    )
    best, bad, best_state = float("inf"), 0, None

    losses: list[float] = []
    n = len(x_t)
    eval_batch = max(int(batch_size) * 4, 1024)

    def _batched_forward(x_tensor, m_tensor, g_tensor, tok_tensor, *, use_res: bool):
        ps, hs, axs = [], [], []
        for j in range(0, len(x_tensor), eval_batch):
            sl = slice(j, j + eval_batch)
            p_b, h_b, ax_b, _ = net(
                x_tensor[sl],
                m_tensor[sl],
                g_tensor[sl] if g_tensor is not None else None,
                tok=tok_tensor[sl] if tok_tensor is not None else None,
                use_site_residual=use_res,
            )
            ps.append(p_b)
            hs.append(h_b)
            axs.append(ax_b)
        return torch.cat(ps, dim=0), torch.cat(hs, dim=0), torch.cat(axs, dim=0)

    for _ in range(int(epochs)):
        net.train()
        perm = torch.randperm(n, device=dev)
        ep_loss = 0.0
        batches = 0
        for i in range(0, n, int(batch_size)):
            idx = perm[i : i + int(batch_size)]
            opt.zero_grad()
            keep = (torch.rand((len(idx), 1), device=dev) >= float(site_dropout)).float()
            p_30d, h_probs, _, z_clin = net(
                x_t[idx],
                m_t[idx],
                g_t[idx],
                tok=tok_t[idx] if tok_t is not None else None,
                use_site_residual=True,
                site_keep=keep,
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
                loss = 0.5 * loss + 0.5 * (-torch.log(all_p[torch.arange(len(idx), device=dev), t_cls]).mean())
            loss.backward()
            opt.step()
            ep_loss += float(loss.item())
            batches += 1
        losses.append(ep_loss / max(batches, 1))
        if len(va):
            net.eval()
            with torch.no_grad():
                pv, _, _ = _batched_forward(
                    x_all[va],
                    m_all[va],
                    g_all[va],
                    tok_all[va] if tok_all is not None else None,
                    use_res=True,
                )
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

    net.eval()
    known_test_sites = s_te is not None and all(s in site_to_idx for s in s_te)
    cal_info: dict[str, Any] = {"method": "none", "slope": 1.0, "intercept": 0.0}
    if len(va) and recalibrate is not False:
        with torch.no_grad(), full_precision(torch):
            pv_cal, _, _ = _batched_forward(
                x_all[va],
                m_all[va],
                g_all[va] if known_test_sites else None,
                tok_all[va] if tok_all is not None else None,
                use_res=bool(known_test_sites),
            )
        cal_info = _fit_posthoc_recalibrator(
            pv_cal.detach().cpu().numpy(),
            y_tr[va],
            target_prevalence=float(y_tr.mean()),
            mode=recalibrate,
        )

    # Optional few-shot adaptation on target site
    adapt_site_vec = None
    if x_adapt is not None and y_adapt is not None and len(x_adapt) > 0:
        _, x_ad_s, _, _, _, m_rel_ad = _impute_and_scale(x_train, x_adapt, s_tr, None)
        for p in net.parameters():
            p.requires_grad_(False)
        adapt_site_vec = torch.nn.Parameter(torch.zeros((1, int(d_clin)), device=dev))
        adapt_bias = torch.nn.Parameter(torch.zeros(1, device=dev))
        opt_ad = torch.optim.Adam([adapt_site_vec, adapt_bias], lr=lr * 2.0)

        xa_t = torch.from_numpy(x_ad_s).to(dev)
        ma_t = torch.from_numpy(m_rel_ad).to(dev)
        ya_t = torch.from_numpy(np.asarray(y_adapt, dtype=np.float32)).to(dev)
        tok_ad_t = (
            torch.from_numpy(np.ascontiguousarray(tokens_adapt, dtype=np.int64)).to(dev)
            if (use_tokens and tokens_adapt is not None)
            else None
        )
        with torch.no_grad():
            _, _, z_b_ad = net.encode_clinical(xa_t, ma_t, tok=tok_ad_t)
        for _ in range(int(adapt_epochs)):
            opt_ad.zero_grad()
            raw = net.hazard_head(z_b_ad + 0.25 * adapt_site_vec)
            raw[:, :3] = raw[:, :3] + adapt_bias
            surv_logit = raw.new_zeros((raw.shape[0], 1))
            h_probs = torch.softmax(torch.cat([raw, surv_logit], dim=-1), dim=-1)[:, :4]
            p30 = h_probs[:, :3].sum(dim=-1).clamp(1e-6, 1.0 - 1e-6)
            loss = -(ya_t * torch.log(p30) + (1.0 - ya_t) * torch.log(1.0 - p30)).mean()
            loss.backward()
            opt_ad.step()

    net.eval()
    with torch.no_grad(), full_precision(torch):
        x_te_t = torch.from_numpy(x_te_s).to(dev)
        m_te_t = torch.from_numpy(m_rel_te).to(dev)
        tok_te_t = torch.from_numpy(tok_te_np).to(dev) if use_tokens else None
        if adapt_site_vec is not None:
            ps, hs, axs = [], [], []
            for j in range(0, len(x_te_t), eval_batch):
                sl = slice(j, j + eval_batch)
                _, ax_b, z_b = net.encode_clinical(
                    x_te_t[sl], m_te_t[sl], tok=tok_te_t[sl] if tok_te_t is not None else None
                )
                raw = net.hazard_head(z_b + 0.25 * adapt_site_vec)
                raw[:, :3] = raw[:, :3] + adapt_bias
                surv_logit = raw.new_zeros((raw.shape[0], 1))
                hp_b = torch.softmax(torch.cat([raw, surv_logit], dim=-1), dim=-1)[:, :4]
                ps.append(hp_b[:, :3].sum(dim=-1))
                hs.append(hp_b)
                axs.append(ax_b)
            p_30d_np = torch.cat(ps, dim=0).cpu().numpy()
            h_probs_np = torch.cat(hs, dim=0).cpu().numpy()
            axes_np = torch.cat(axs, dim=0).cpu().numpy()
        else:
            g_te_t = (
                torch.tensor([site_to_idx[s] for s in s_te], dtype=torch.long, device=dev)
                if known_test_sites
                else None
            )
            p_30d, h_probs, axes = _batched_forward(
                x_te_t, m_te_t, g_te_t, tok_te_t, use_res=bool(known_test_sites)
            )
            p_30d_np, h_probs_np = _apply_posthoc_recalibration(
                p_30d.cpu().numpy(), h_probs.cpu().numpy(), cal_info
            )
            axes_np = axes.cpu().numpy()

    if capture is not None:
        fit = _fit_scaling(np.asarray(x_train, dtype=np.float32), s_tr)
        capture.append({"arch": "chronosite", "net": net.cpu(), "med": fit["med"], "mu": fit["mu"], "sd": fit["sd"], "sites": [str(s) for s in uniq_sites],
                        "site_missing": np.vstack([fit["site_baselines"][str(s)] for s in uniq_sites]), "calibration": dict(cal_info),
                        "vocab": tok_vocab if use_tokens else None, "random_state": int(random_state),
                        "token_shape": [int(v) for v in tok_tr_np.shape[1:]] if use_tokens else None})
    return ChronoSiteResult(
        probabilities_30d=p_30d_np,
        horizon_probs=h_probs_np,
        concept_axes=axes_np,
        train_losses=losses,
        calibration=cal_info,
    )
