"""Fit the two federated models across a study's sites, save them as model bundles and score the temporal hold-out.

Two models on the study's own features, fitted on the stays admitted before ``--cutoff``:

* ``federated_lr``: ridge logistic regression (:func:`omop_etl.federated_learning.federated_logistic_regression`). Each round a site shares
  sums only (log-likelihood, gradient, Hessian); the result is the fit one pooled table would give.
* ``fedprox``: a small neural network (:func:`omop_etl.flower_federation.run_flower_simulation`, in-process backend). Each round a site
  shares its model weights. The number of rounds is fixed in advance; the held-out stays choose nothing.

Missing values are filled with the mean over sites, and features are scaled, from each site's counts, sums and sums of squares.

This runs every site in ONE process, so it needs one team that may hold all sites' data. It shows what the methods give on this study; it moves
nothing between hospitals.

Written to ``--out-dir`` (keep it private: weights and scores come from patient rows):

* ``federated_lr/``, ``fedprox/``: bundles fitted before the cutoff, the ones that are judged; ``<name>_all_stays/`` with ``--full``;
* ``<name>_heldout.parquet``: row-level probabilities for ``run_challenger.py --external <name>=<file>``, which runs the usual comparison and gate;
* ``federated_summary.json``: aggregate only, no site label and no per-site count.

Example:
    python scripts/fit_federated.py --private-dir run_C380_private --run-json run_C380/Study_run.json --cutoff 2021-08-01 --out-dir federated
    python scripts/run_challenger.py ... --archs --external federated_lr=federated/federated_lr_heldout.parquet \\
        --external fedprox=federated/fedprox_heldout.parquet --out-dir federated/judged
"""
import argparse
import json
import sys
import tempfile
import time
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))
from omop_etl import __version__  # noqa: E402
from omop_etl.challenger import heldout_report, load_study_frame, temporal_split_rows  # noqa: E402
from omop_etl.champion import _dtype  # noqa: E402
from omop_etl.federated_learning import federated_logistic_regression  # noqa: E402
from omop_etl.model_bundle import load_model_bundle, write_model_bundle  # noqa: E402
from omop_etl.model_labels import labels_for, run_origin  # noqa: E402
from omop_etl.study_report import prepare_model_matrix  # noqa: E402

LICENSE = "UNLICENSED (private: fitted on patient data)"
USE = "30-day readmission risk at discharge from an index inpatient stay; research only."
CHECK_TOL = 1e-5  # largest accepted difference between a written bundle and the model in memory (the network computes in float32)


def federated_scaling(parts):
    """Mean and standard deviation of every column over all sites, from per-site aggregates (count, sum, sum of squares of the known values).
    A column no site has values for gets mean 0; a constant column gets scale 1."""
    n = sum((~np.isnan(x)).sum(axis=0) for x in parts)
    total = sum(np.nansum(x, axis=0) for x in parts)
    mean = np.divide(total, n, out=np.zeros(len(total)), where=n > 0)
    ss = sum(np.nansum((x - mean) ** 2, axis=0) for x in parts)  # second round: squares around the shared mean, which keeps precision
    sd = np.sqrt(np.divide(ss, n, out=np.zeros(len(ss)), where=n > 0))
    return mean, np.where(sd > 1e-12, sd, 1.0)


def scaled(x, mean, sd):
    return np.where(np.isnan(x), 0.0, (x - mean) / sd)  # a missing value becomes the mean


def fit_lr(parts, l2):
    """``parts``: one ``(scaled features, outcome)`` per site. Returns ``(intercept and coefficients, facts)``."""
    names = [f"x{i}" for i in range(parts[0][0].shape[1])]
    frames = [pd.DataFrame(x, columns=names).assign(y=y) for x, y in parts]
    fit = federated_logistic_regression(frames, names, "y", l2=l2)
    if not fit.converged:
        raise SystemExit("the federated logistic regression did not converge; nothing is written.")
    b = fit.coefficients["estimate"].to_numpy()
    return {"intercept": float(b[0]), "coef": [float(v) for v in b[1:]]}, {"l2": l2, "rounds": int(fit.n_iter), "converged": True}


def fit_fedprox(parts, a):
    """The network after ``a.rounds`` rounds. The newest 10% of each site's fitting stays only show the loss per round."""
    import torch

    from omop_etl.flower_federation import run_flower_simulation, set_model_parameters

    n_in = parts[0][0].shape[1]

    def net():
        return torch.nn.Sequential(torch.nn.Linear(n_in, 64), torch.nn.ReLU(), torch.nn.Dropout(0.2), torch.nn.Linear(64, 32), torch.nn.ReLU(),
                                   torch.nn.Linear(32, 1))

    data = {}
    for i, (x, y) in enumerate(parts):  # rows are in order of admission
        cut = int(0.9 * len(y))
        data[f"s{i}"] = (x[:cut].astype("float32"), y[:cut].astype("float32"), x[cut:].astype("float32"), y[cut:].astype("float32"))
    res = run_flower_simulation(data, net, num_rounds=a.rounds, local_epochs=a.local_epochs, batch_size=a.batch_size, lr=a.lr, proximal_mu=a.mu,
                                backend="local", random_state=a.seed)
    model = net()
    set_model_parameters(model, res.global_weights)
    facts = {"rounds": a.rounds, "local_epochs": a.local_epochs, "batch_size": a.batch_size, "lr": a.lr, "proximal_mu": a.mu, "seed": a.seed,
             "validation_loss_per_round": [round(h.val_loss, 5) for h in res.history]}
    return model.eval(), facts


def save_network(model, mean, sd, path):
    """The network with its scaling as ONNX: raw features in, probability out."""
    import torch

    from omop_etl.model_saver import export_onnx

    class Scorer(torch.nn.Module):
        def __init__(self):
            super().__init__()
            self.register_buffer("mean", torch.as_tensor(mean, dtype=torch.float64))
            self.register_buffer("sd", torch.as_tensor(sd, dtype=torch.float64))
            self.net = model

        def forward(self, x):
            return torch.sigmoid(self.net(((x - self.mean) / self.sd).to(torch.float32)))[:, 0]

    export_onnx(Scorer(), {"x": torch.zeros((3, len(mean)), dtype=torch.float64)}, path)


def fit_and_save(name, X, y, sites, dates, rows, out, a, version, origin):
    """Fits model ``name`` on ``rows``, writes the bundle to ``out`` and checks that it gives the fitted model's probabilities."""
    order = rows[np.argsort(dates[rows], kind="stable")]
    raw = [X.iloc[order[sites[order] == s]].to_numpy("float64") for s in sorted(set(sites[rows]))]
    ys = [y[order[sites[order] == s]] for s in sorted(set(sites[rows]))]
    mean, sd = federated_scaling(raw)
    parts = [(scaled(x, mean, sd), t) for x, t in zip(raw, ys)]
    probe = parts[0][0][:5000]
    miss = X.iloc[rows].isna().mean()
    spec = {"features": [{"name": str(c), "dtype": _dtype(X[c]), "impute": float(m), "missing_share": round(float(miss[c]), 6)}
                         for c, m in zip(X.columns, mean)]}
    kw = dict(name="readmission-30d", version=version, feature_spec=spec, license=LICENSE, intended_use=USE)
    with tempfile.TemporaryDirectory() as tmp:
        if name == "federated_lr":
            content, facts = fit_lr(parts, a.l2)
            content.update(mean=[float(v) for v in mean], scale=[float(v) for v in sd])
            expect = 1 / (1 + np.exp(-(probe @ np.asarray(content["coef"]) + content["intercept"])))
            comp = {"name": "federated logistic regression", "kind": "logistic", "content": content, "filename": "glm.json"}
        else:
            import torch

            model, facts = fit_fedprox(parts, a)
            with torch.no_grad():
                expect = torch.sigmoid(model(torch.as_tensor(probe, dtype=torch.float32))).numpy().reshape(-1).astype("float64")
            file = Path(tmp) / "fedprox.onnx"
            save_network(model, mean, sd, file)
            comp = {"name": "FedProx network", "kind": "onnx", "file": str(file), "filename": "fedprox.onnx", "input": "named"}
        known = {"study features": "discharge"}
        record = {"recipe": name, "labels": labels_for(name, known, training="federated"), "params": {k: v for k, v in facts.items() if k != "validation_loss_per_round"},
                  "seeds": [a.seed], "runtime": ["NumPy" if name == "federated_lr" else "ONNX Runtime"], "inputs": list(known), "known_at": known,
                  "fit": "all stays" if len(rows) == len(y) else f"stays admitted before {a.cutoff}", "origin": origin}
        write_model_bundle(out, components=[comp], record=record, **kw)
    diff = float(np.max(np.abs(score(out, pd.DataFrame(raw[0][:5000], columns=X.columns)) - expect)))
    if diff > CHECK_TOL:
        raise SystemExit(f"{name}: the written bundle differs from the fitted model by {diff:.3g}. Do not use it.")
    prov = {"package_version": __version__, "model": name, "n_train": int(len(rows)), "n_sites": len(raw), "n_features": int(X.shape[1]), "settings": facts,
            "check": {"rows": int(len(probe)), "max_abs_diff": diff}}
    (out / "provenance.json").write_text(json.dumps(prov, indent=1), encoding="utf-8")
    return prov


def score(bundle_dir, X):
    b = load_model_bundle(bundle_dir)
    filled = X.fillna({f["name"]: f["impute"] for f in b.feature_spec["features"]})
    return b.predict_proba(filled[b.feature_names].to_numpy("float64"))


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--private-dir", required=True, help="the run's private folder (features_<site>.parquet)")
    p.add_argument("--run-json", required=True, help="the run's Study_run.json")
    p.add_argument("--cutoff", default="2021-08-01", help="stays admitted on or after this date are held out")
    p.add_argument("--models", nargs="+", default=["federated_lr", "fedprox"], choices=["federated_lr", "fedprox"])
    p.add_argument("--l2", type=float, default=1.0, help="ridge penalty of the logistic regression, on scaled features")
    p.add_argument("--rounds", type=int, default=20)
    p.add_argument("--local-epochs", type=int, default=1)
    p.add_argument("--batch-size", type=int, default=512)
    p.add_argument("--lr", type=float, default=1e-3)
    p.add_argument("--mu", type=float, default=0.01, help="FedProx strength; 0 is FedAvg")
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--full", action="store_true", help="also save both models fitted on every stay (not judged: no held-out stays are left)")
    p.add_argument("--run-label", help="the run's name, sealed into the bundles (default: the name of --out-dir)")
    p.add_argument("--out-dir", required=True, help="private folder for bundles, scores and the summary")
    a = p.parse_args(argv)
    out = Path(a.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    df = load_study_frame(a.private_dir, a.run_json)
    if "site_anon" not in df.columns or df["site_anon"].nunique() < 2:
        p.error("a federated fit needs the site_anon column with at least two sites")
    X, y = prepare_model_matrix(df)
    y = y.to_numpy().astype(int)
    tr, te = temporal_split_rows(df, a.cutoff)
    sites, dates = df["site_anon"].astype(str).to_numpy(), pd.to_datetime(df["admit_date"]).to_numpy()
    summary = {"package_version": __version__, "cutoff": a.cutoff, "n_heldout": int(len(te)), "models": {}}
    keys = [c for c in ("site_anon", "visit_occurrence_id") if c in df.columns]
    origin = run_origin(a.run_label or out.resolve().name, a.cutoff, X, y, Path(__file__).resolve().parents[1])
    for name in a.models:
        t0 = time.time()
        prov = fit_and_save(name, X, y, sites, dates, tr, out / name, a, f"1-pre_{a.cutoff}", origin)
        prob = score(out / name, X.iloc[te])
        df.iloc[te][keys].reset_index(drop=True).assign(p=prob).to_parquet(out / f"{name}_heldout.parquet")  # row-level: private
        if a.full:
            fit_and_save(name, X, y, sites, dates, np.arange(len(y)), out / f"{name}_all_stays", a, "1", origin)
        summary["models"][name] = {**prov, "heldout": heldout_report(y[te], prob), "seconds": round(time.time() - t0, 1)}
        print(f"{name}: held-out AUROC {summary['models'][name]['heldout']['auroc']:.3f}, {summary['models'][name]['seconds']} s", flush=True)
    (out / "federated_summary.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")
    print(f"bundles and scores (private): {out}; nothing registered or promoted")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
