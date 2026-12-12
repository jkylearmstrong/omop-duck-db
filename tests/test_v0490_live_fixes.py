"""Regression tests for 0.49.0 live-test fixes (conformal rank, Flower simulation metrics, LOSO ordering)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pandas as pd
import pytest

import omop_etl.flower_federation as ff
from omop_etl.conformal import MondrianConformalClassifier
from omop_etl.loso_arena import run_loso_arena


def test_conformal_exact_finite_sample_rank_on_small_calibration_sets():
    """_finite_sample_quantile selects exact rank ceil((n+1)*(1-alpha)) without +1 overshoot."""
    alpha = 0.10
    assert MondrianConformalClassifier._finite_sample_quantile(np.array([]), alpha) == 1.0

    for n in (5, 8, 9, 10, 15, 19, 20, 50):
        scores = np.arange(1, n + 1, dtype=float) / float(n + 10)
        shuffled = np.random.default_rng(n).permutation(scores)
        qhat = MondrianConformalClassifier._finite_sample_quantile(shuffled, alpha)
        k = int(np.ceil((n + 1) * (1.0 - alpha)))
        if k > n:
            assert qhat == 1.0
        else:
            # Previously, np.quantile(scores, k/n, method="higher") selected scores[k] (+1 rank)
            # whenever k < n (e.g., n=19, k=18 picked scores[18] instead of scores[17]).
            assert qhat == pytest.approx(scores[k - 1])


def test_pyproject_flower_extra_includes_simulation():
    pyproject = (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8")
    assert 'flower = ["flwr[simulation]>=1.8,<2"]' in pyproject


def test_flower_federation_flower_backend_captures_weights_and_round_metrics(monkeypatch):
    """backend='flower' records total_examples, train_loss, val_auroc, and trained weights."""
    torch = pytest.importorskip("torch")
    import torch.nn as nn

    rng = np.random.default_rng(7)
    x = rng.normal(size=(60, 4)).astype(np.float32)
    y = (x[:, 0] > 0.0).astype(np.float32)
    sites = {
        "site_a": (x[:20], y[:20], x[20:30], y[20:30]),
        "site_b": (x[30:50], y[30:50], x[50:60], y[50:60]),
    }

    def _factory():
        torch.manual_seed(123)
        return nn.Sequential(nn.Linear(4, 6), nn.ReLU(), nn.Linear(6, 1))

    # 1. Without simulation deps, backend="flower" raises clear ImportError while "auto" falls back cleanly
    monkeypatch.setattr(ff, "_has_flwr_simulation", lambda: False)
    with pytest.raises(ImportError, match="flwr\\[simulation\\]"):
        ff.run_flower_simulation(sites, _factory, num_rounds=1, backend="flower")
    auto_res = ff.run_flower_simulation(sites, _factory, num_rounds=1, backend="auto")
    assert auto_res.backend == "local_fedavg"

    # 2. Stub Flower runtime to exercise _CaptureFedAvg.aggregate_fit + aggregate_evaluate end-to-end
    class _StubNumPyClient:
        def to_client(self):
            return self

    class _StubFedAvg:
        def __init__(self, *, fit_metrics_aggregation_fn=None, evaluate_metrics_aggregation_fn=None, **_kwargs):
            self.fit_agg = fit_metrics_aggregation_fn
            self.eval_agg = evaluate_metrics_aggregation_fn

        def aggregate_fit(self, _server_round, results, _failures):
            tot = sum(r.num_examples for _, r in results)
            ndarrays = [
                sum(w * (r.num_examples / tot) for _, r in results for w in [r.parameters[idx]])
                for idx in range(len(results[0][1].parameters))
            ]
            metrics = self.fit_agg([(r.num_examples, r.metrics) for _, r in results]) if self.fit_agg else {}
            return ndarrays, metrics

        def aggregate_evaluate(self, _server_round, results, _failures):
            tot = sum(r.num_examples for _, r in results)
            loss = sum(r.loss * (r.num_examples / tot) for _, r in results)
            metrics = self.eval_agg([(r.num_examples, r.metrics) for _, r in results]) if self.eval_agg else {}
            return loss, metrics

    def _stub_start_simulation(*, client_fn, num_clients, config, strategy):
        clients = [client_fn(str(i)) for i in range(num_clients)]
        params = clients[0].get_parameters({})
        for rnd in range(1, config.num_rounds + 1):
            fit_results = []
            for c in clients:
                new_p, n_tr, m_tr = c.fit(params, {})
                fit_results.append((None, SimpleNamespace(parameters=new_p, num_examples=n_tr, metrics=m_tr)))
            params, _ = strategy.aggregate_fit(rnd, fit_results, [])
            eval_results = []
            for c in clients:
                loss_va, n_va, m_va = c.evaluate(params, {})
                eval_results.append((None, SimpleNamespace(loss=loss_va, num_examples=n_va, metrics=m_va)))
            strategy.aggregate_evaluate(rnd, eval_results, [])

    stub_flwr = SimpleNamespace(
        client=SimpleNamespace(NumPyClient=_StubNumPyClient),
        common=SimpleNamespace(parameters_to_ndarrays=lambda p: list(p)),
        server=SimpleNamespace(
            strategy=SimpleNamespace(FedAvg=_StubFedAvg),
            ServerConfig=lambda num_rounds: SimpleNamespace(num_rounds=num_rounds),
        ),
        simulation=SimpleNamespace(start_simulation=_stub_start_simulation),
    )
    monkeypatch.setattr(ff, "_flwr", lambda: stub_flwr)
    monkeypatch.setattr(ff, "_has_flwr_simulation", lambda: True)

    init_weights = ff.get_model_parameters(_factory())
    res = ff.run_flower_simulation(sites, _factory, num_rounds=2, local_epochs=2, lr=1e-2, backend="flower")
    assert res.backend == "flower"
    assert len(res.history) == 2
    assert res.history[-1].total_examples == 40
    assert np.isfinite(res.history[-1].train_loss)
    assert res.history[-1].val_auroc is not None and 0.0 <= res.history[-1].val_auroc <= 1.0
    max_delta = max(float(np.max(np.abs(w1 - w0))) for w0, w1 in zip(init_weights, res.global_weights))
    assert max_delta > 0.0


def test_flower_federation_live_ray_if_available():
    """End-to-end Flower simulation test when both flwr and ray are installed."""
    torch = pytest.importorskip("torch")
    pytest.importorskip("flwr")
    pytest.importorskip("ray")
    import torch.nn as nn

    rng = np.random.default_rng(1)
    x = rng.normal(size=(80, 4)).astype(np.float32)
    y = (x[:, 0] > 0.0).astype(np.float32)
    sites = {
        "site_a": (x[:30], y[:30], x[30:40], y[30:40]),
        "site_b": (x[40:70], y[40:70], x[70:], y[70:]),
    }

    def _factory():
        torch.manual_seed(99)
        return nn.Sequential(nn.Linear(4, 6), nn.ReLU(), nn.Linear(6, 1))

    init_w = ff.get_model_parameters(_factory())
    res = ff.run_flower_simulation(sites, _factory, num_rounds=2, local_epochs=2, lr=1e-2, backend="flower")
    assert res.backend == "flower"
    assert len(res.history) == 2
    assert res.history[-1].total_examples == 60
    assert np.isfinite(res.history[-1].train_loss)
    assert res.history[-1].val_auroc is not None and 0.0 <= res.history[-1].val_auroc <= 1.0
    assert max(float(np.max(np.abs(w1 - w0))) for w0, w1 in zip(init_w, res.global_weights)) > 0.0


def test_loso_arena_shuffles_chronologically_ordered_target_site():
    """shuffle_eval=True prevents an all-positive prefix in target-site order from biasing chronosite_fewshot."""
    pytest.importorskip("torch")
    rng = np.random.default_rng(2026)
    rows: list[pd.DataFrame] = []
    for s_idx, site in enumerate(("site_a", "site_b", "site_c")):
        n = 150
        x1 = rng.normal(size=n)
        x2 = rng.normal(size=n)
        p = 1.0 / (1.0 + np.exp(-(-1.8 + 0.9 * x1 - 0.5 * x2 + 0.1 * s_idx)))
        y = (rng.random(n) < p).astype(int)
        part = pd.DataFrame({"site": site, "x1": x1, "x2": x2, "readmitted_30d": y})
        if site == "site_c":
            # Adversarial chronological order: all positives placed first so [:fewshot_n] has ~100% positives
            part = part.sort_values("readmitted_30d", ascending=False).reset_index(drop=True)
        rows.append(part)
    df = pd.concat(rows, ignore_index=True)

    res_shuffled = run_loso_arena(
        df,
        ["x1", "x2"],
        models=("chronosite_fewshot",),
        fewshot_n=25,
        random_state=42,
        shuffle_eval=True,
    )
    res_unshuffled = run_loso_arena(
        df,
        ["x1", "x2"],
        models=("chronosite_fewshot",),
        fewshot_n=25,
        random_state=42,
        shuffle_eval=False,
    )
    oe_shuf = float(res_shuffled.per_site.loc[res_shuffled.per_site["site"] == "site_c", "oe_ratio"].iloc[0])
    oe_unshuf = float(res_unshuffled.per_site.loc[res_unshuffled.per_site["site"] == "site_c", "oe_ratio"].iloc[0])
    # Unshuffled adapts on ~100% positives then scores a ~0-5% positive tail (severe over-prediction -> tiny O/E),
    # whereas shuffle_eval=True draws an exchangeable adaptation sample and stays much closer to O/E ~ 1.0.
    assert abs(np.log(max(oe_shuf, 1e-3))) < abs(np.log(max(oe_unshuf, 1e-3)))
