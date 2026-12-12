"""Federated PyTorch training with Flower (``flwr``) and local FedAvg/FedProx fallback.

Addresses federated deep-model training across OMOP sites:
- Checks the sites' run manifests before training when ``manifests`` is given
  (:func:`omop_etl.run_manifest.check_pooling_compatibility`).
- Provides ``OmopFlowerClient`` (subclassing ``flwr.client.NumPyClient`` when
  ``flwr`` is installed) for networked or simulated Flower runs.
- Provides ``run_flower_simulation`` supporting ``backend="flower"`` (via
  ``flwr.simulation.start_simulation``) or ``backend="local"`` (in-process
  FedAvg/FedProx across site PyTorch datasets, used automatically if ``flwr``
  is not installed).
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence

import numpy as np


def _torch():
    try:
        import torch
    except ImportError as exc:
        raise ImportError(
            "Federated deep training requires PyTorch (`pip install 'omop-duck-db[deep]'`)."
        ) from exc
    return torch


def _flwr():
    try:
        import flwr  # type: ignore
    except ImportError:
        return None
    return flwr


def _has_flwr_simulation() -> bool:
    import importlib.util

    return importlib.util.find_spec("flwr") is not None and importlib.util.find_spec("ray") is not None


def _weighted_metrics(pairs: Sequence[tuple[int, Mapping[str, Any]]]) -> dict[str, float]:
    """Weighted-average client fit/evaluate metrics dictionary for Flower strategies."""
    tot = sum(int(n) for n, _ in pairs)
    if tot <= 0:
        return {}
    keys = {k for _, m in pairs if isinstance(m, Mapping) for k in m.keys()}
    out: dict[str, float] = {}
    for k in keys:
        vals = [
            (int(n), float(m[k]))
            for n, m in pairs
            if isinstance(m, Mapping) and k in m and m[k] is not None and np.isfinite(float(m[k]))
        ]
        denom = sum(n for n, _ in vals)
        if denom > 0:
            out[k] = float(sum(n * v for n, v in vals) / denom)
    return out


@dataclass
class FederatedRoundMetric:
    """Per-round federated training/evaluation summary."""

    round_num: int
    train_loss: float
    val_loss: float
    val_auroc: float | None
    total_examples: int


@dataclass
class FlowerSimulationResult:
    """Result of a multi-site federated PyTorch training run."""

    backend: str
    global_weights: list[np.ndarray]
    history: list[FederatedRoundMetric] = field(default_factory=list)
    site_names: list[str] = field(default_factory=list)


def get_model_parameters(model: Any) -> list[np.ndarray]:
    """Extract PyTorch model parameters as a list of NumPy arrays."""
    return [val.detach().cpu().numpy().copy() for _, val in model.state_dict().items()]


def set_model_parameters(model: Any, parameters: Sequence[np.ndarray]) -> None:
    """Load NumPy parameter arrays into a PyTorch model's state_dict."""
    torch = _torch()
    keys = list(model.state_dict().keys())
    if len(keys) != len(parameters):
        raise ValueError(f"Expected {len(keys)} parameter arrays, got {len(parameters)}.")
    state = OrderedDict(
        (k, torch.tensor(v)) for k, v in zip(keys, parameters)
    )
    model.load_state_dict(state, strict=True)


def _binary_auroc(y_true: np.ndarray, y_prob: np.ndarray) -> float | None:
    y = np.asarray(y_true, dtype=int)
    p = np.asarray(y_prob, dtype=float)
    pos = y == 1
    neg = y == 0
    if not pos.any() or not neg.any():
        return None
    from scipy.stats import rankdata

    ranks = rankdata(p)  # tied scores share their mean rank, so the value does not depend on the row order
    n_pos = float(pos.sum())
    n_neg = float(neg.sum())
    return float((ranks[pos].sum() - n_pos * (n_pos + 1.0) / 2.0) / (n_pos * n_neg))


def _train_local_epoch(
    model: Any,
    x: np.ndarray,
    y: np.ndarray,
    *,
    epochs: int,
    batch_size: int,
    lr: float,
    proximal_mu: float,
    global_params: Sequence[np.ndarray] | None,
) -> float:
    torch = _torch()
    nn = torch.nn
    x_t = torch.from_numpy(np.asarray(x, dtype=np.float32))
    y_t = torch.from_numpy(np.asarray(y, dtype=np.float32)).view(-1, 1)
    opt = torch.optim.Adam(model.parameters(), lr=lr)
    loss_fn = nn.BCEWithLogitsLoss()
    # by name: global_params follows state_dict(), which also holds buffers (batch norm) that parameters() leaves out
    ref_tensors = (
        {k: torch.tensor(p) for k, p in zip(model.state_dict().keys(), global_params)}
        if proximal_mu > 0.0 and global_params is not None
        else None
    )

    model.train()
    last_loss = 0.0
    n = len(x_t)
    for _ in range(int(epochs)):
        perm = torch.randperm(n)
        ep_loss = 0.0
        batches = 0
        for i in range(0, n, int(batch_size)):
            idx = perm[i : i + int(batch_size)]
            opt.zero_grad()
            logits = model(x_t[idx])
            if logits.ndim == 1:
                logits = logits.unsqueeze(-1)
            loss = loss_fn(logits, y_t[idx])
            if ref_tensors is not None:
                prox = sum(
                    ((p - ref_tensors[k]) ** 2).sum()
                    for k, p in model.named_parameters()
                )
                loss = loss + 0.5 * float(proximal_mu) * prox
            loss.backward()
            opt.step()
            ep_loss += float(loss.item())
            batches += 1
        last_loss = ep_loss / max(batches, 1)
    return last_loss


def _eval_local(model: Any, x: np.ndarray, y: np.ndarray) -> tuple[float, float | None]:
    torch = _torch()
    nn = torch.nn
    x_t = torch.from_numpy(np.asarray(x, dtype=np.float32))
    y_t = torch.from_numpy(np.asarray(y, dtype=np.float32)).view(-1, 1)
    model.eval()
    with torch.no_grad():
        logits = model(x_t)
        if logits.ndim == 1:
            logits = logits.unsqueeze(-1)
        loss = float(nn.BCEWithLogitsLoss()(logits, y_t).item())
        probs = torch.sigmoid(logits).squeeze(-1).cpu().numpy()
    return loss, _binary_auroc(y, probs)


def make_omop_flower_client(
    model_factory: Callable[[], Any],
    x_train: np.ndarray,
    y_train: np.ndarray,
    x_val: np.ndarray,
    y_val: np.ndarray,
    *,
    local_epochs: int = 2,
    batch_size: int = 128,
    lr: float = 1e-3,
    proximal_mu: float = 0.0,
) -> Any:
    """Create a Flower ``NumPyClient`` wrapping a local site's OMOP dataset."""
    flwr = _flwr()
    if flwr is None:
        raise ImportError("Flower (`flwr`) is not installed. Use backend='local' or `pip install flwr`.")

    class _OmopClient(flwr.client.NumPyClient):  # type: ignore[misc]
        def __init__(self) -> None:
            self.model = model_factory()

        def get_parameters(self, config: dict[str, Any]) -> list[np.ndarray]:
            return get_model_parameters(self.model)

        def fit(
            self, parameters: list[np.ndarray], config: dict[str, Any]
        ) -> tuple[list[np.ndarray], int, dict[str, float]]:
            set_model_parameters(self.model, parameters)
            loss = _train_local_epoch(
                self.model,
                x_train,
                y_train,
                epochs=local_epochs,
                batch_size=batch_size,
                lr=lr,
                proximal_mu=proximal_mu,
                global_params=parameters,
            )
            return get_model_parameters(self.model), int(len(x_train)), {"train_loss": float(loss)}

        def evaluate(
            self, parameters: list[np.ndarray], config: dict[str, Any]
        ) -> tuple[float, int, dict[str, float]]:
            set_model_parameters(self.model, parameters)
            val_loss, auroc = _eval_local(self.model, x_val, y_val)
            metrics: dict[str, float] = {"val_loss": float(val_loss)}
            if auroc is not None:
                metrics["val_auroc"] = float(auroc)
            return float(val_loss), int(len(x_val)), metrics

    return _OmopClient()


def run_flower_simulation(
    site_datasets: Mapping[str, tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]],
    model_factory: Callable[[], Any],
    *,
    num_rounds: int = 3,
    local_epochs: int = 2,
    batch_size: int = 128,
    lr: float = 1e-3,
    proximal_mu: float = 0.0,
    backend: str = "auto",
    random_state: int = 42,
    manifests: Mapping[str, Any] | None = None,
    allow_mismatch: Sequence[str] = (),
) -> FlowerSimulationResult:
    """Run multi-site federated PyTorch training (FedAvg / FedProx).

    ``site_datasets`` maps ``site_name -> (x_train, y_train, x_val, y_val)``.
    Uses Flower simulation when ``backend="flower"`` (or ``"auto"`` with ``flwr``
    installed), falling back cleanly to an identical in-process FedAvg/FedProx
    PyTorch loop when ``flwr`` is absent or ``backend="local"``.

    ``manifests`` (``{site: run manifest or its path}``, one per site) are compared before training; a difference not named in
    ``allow_mismatch`` raises :class:`omop_etl.run_manifest.PoolingCompatibilityError`.
    """
    if not site_datasets:
        raise ValueError("site_datasets must contain at least one site.")
    if manifests is not None:
        from .run_manifest import check_pooling_compatibility

        missing = sorted(set(site_datasets) - set(manifests))
        if missing:
            raise ValueError(f"manifests: no manifest for site(s) {missing}")
        check_pooling_compatibility(manifests, allow=allow_mismatch)
    torch = _torch()
    torch.manual_seed(int(random_state))

    flwr = _flwr() if backend in ("auto", "flower") else None
    if backend == "flower" and (flwr is None or not _has_flwr_simulation()):
        raise ImportError(
            "backend='flower' requested, but Flower simulation dependencies (`flwr[simulation]>=1.8` / `ray`) "
            "are not installed. Install with `pip install 'omop-duck-db[flower]'` or use backend='local'."
        )

    site_names = list(site_datasets.keys())
    global_model = model_factory()
    global_weights = get_model_parameters(global_model)
    history: list[FederatedRoundMetric] = []

    use_flower = flwr is not None and (
        backend == "flower" or (backend == "auto" and _has_flwr_simulation())
    )
    if use_flower:
        def _client_fn(cid: str) -> Any:
            name = site_names[int(cid)]
            x_tr, y_tr, x_va, y_va = site_datasets[name]
            return make_omop_flower_client(
                model_factory,
                x_tr,
                y_tr,
                x_va,
                y_va,
                local_epochs=local_epochs,
                batch_size=batch_size,
                lr=lr,
                proximal_mu=proximal_mu,
            ).to_client()

        captured_weights: list[np.ndarray] = list(global_weights)
        fit_round_stats: dict[int, tuple[float, int]] = {}
        aggregated: list[int] = []

        class _CaptureFedAvg(flwr.server.strategy.FedAvg):
            def aggregate_fit(self, server_round, results, failures):
                agg_params, metrics = super().aggregate_fit(server_round, results, failures)
                if agg_params is not None:
                    captured_weights[:] = flwr.common.parameters_to_ndarrays(agg_params)
                    aggregated.append(int(server_round))
                tr_loss = (
                    float(metrics.get("train_loss", float("nan")))
                    if isinstance(metrics, Mapping)
                    else float("nan")
                )
                fit_n = int(sum(int(getattr(fit_res, "num_examples", 0)) for _, fit_res in results))
                fit_round_stats[int(server_round)] = (tr_loss, fit_n)
                return agg_params, metrics

            def aggregate_evaluate(self, server_round, results, failures):
                agg_loss, metrics = super().aggregate_evaluate(server_round, results, failures)
                if agg_loss is not None:
                    tr_loss, fit_n = fit_round_stats.get(int(server_round), (float("nan"), 0))
                    eval_n = int(sum(int(getattr(eval_res, "num_examples", 0)) for _, eval_res in results))
                    total_n = fit_n if fit_n > 0 else eval_n
                    raw_auc = (
                        metrics.get("val_auroc", metrics.get("auroc"))
                        if isinstance(metrics, Mapping)
                        else None
                    )
                    val_auc = (
                        float(raw_auc)
                        if raw_auc is not None and np.isfinite(float(raw_auc))
                        else None
                    )
                    history.append(
                        FederatedRoundMetric(
                            round_num=int(server_round),
                            train_loss=tr_loss,
                            val_loss=float(agg_loss),
                            val_auroc=val_auc,
                            total_examples=total_n,
                        )
                    )
                return agg_loss, metrics

        strategy = _CaptureFedAvg(
            fraction_fit=1.0,
            fraction_evaluate=1.0,
            min_fit_clients=len(site_names),
            min_evaluate_clients=len(site_names),
            min_available_clients=len(site_names),
            fit_metrics_aggregation_fn=_weighted_metrics,
            evaluate_metrics_aggregation_fn=_weighted_metrics,
        )
        flwr.simulation.start_simulation(
            client_fn=_client_fn,
            num_clients=len(site_names),
            config=flwr.server.ServerConfig(num_rounds=int(num_rounds)),
            strategy=strategy,
        )
        if not aggregated:
            raise RuntimeError("Flower finished without aggregating any client update: no trained weights to return.")
        return FlowerSimulationResult(
            backend="flower",
            global_weights=captured_weights,
            history=history,
            site_names=site_names,
        )

    for r in range(1, int(num_rounds) + 1):
        client_updates: list[tuple[list[np.ndarray], int, float]] = []
        for name in site_names:
            x_tr, y_tr, _, _ = site_datasets[name]
            local_model = model_factory()
            set_model_parameters(local_model, global_weights)
            tr_loss = _train_local_epoch(
                local_model,
                x_tr,
                y_tr,
                epochs=local_epochs,
                batch_size=batch_size,
                lr=lr,
                proximal_mu=proximal_mu,
                global_params=global_weights,
            )
            client_updates.append((get_model_parameters(local_model), int(len(x_tr)), tr_loss))

        total_n = sum(n for _, n, _ in client_updates)
        new_weights: list[np.ndarray] = []
        for layer_idx in range(len(global_weights)):
            weighted = sum(
                w[layer_idx] * (n / total_n) for w, n, _ in client_updates
            )
            new_weights.append(weighted.astype(global_weights[layer_idx].dtype))
        global_weights = new_weights
        set_model_parameters(global_model, global_weights)

        avg_tr_loss = sum(l * (n / total_n) for _, n, l in client_updates)
        val_losses: list[float] = []
        val_aurocs: list[tuple[int, dict[str, float]]] = []
        val_ns: list[int] = []
        for name in site_names:
            _, _, x_va, y_va = site_datasets[name]
            v_loss, v_auc = _eval_local(global_model, x_va, y_va)
            val_losses.append(v_loss)
            val_ns.append(len(x_va))
            if v_auc is not None:
                val_aurocs.append((len(x_va), {"val_auroc": v_auc}))
        tot_val = max(sum(val_ns), 1)
        avg_val_loss = sum(l * (n / tot_val) for l, n in zip(val_losses, val_ns))
        mean_auc = _weighted_metrics(val_aurocs).get("val_auroc")  # weighted by site size, as in the Flower backend

        history.append(
            FederatedRoundMetric(
                round_num=r,
                train_loss=float(avg_tr_loss),
                val_loss=float(avg_val_loss),
                val_auroc=mean_auc,
                total_examples=total_n,
            )
        )

    return FlowerSimulationResult(
        backend="local_fedavg",
        global_weights=global_weights,
        history=history,
        site_names=site_names,
    )
