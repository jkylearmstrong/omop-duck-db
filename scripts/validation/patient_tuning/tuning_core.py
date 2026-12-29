"""Two ways to tune a readmission model from what its patients turn out to do, in one common space for shallow and deep models.

Near its output every model here reads log odds = base + phi(stay) x d. ``phi`` is the features (logistic regression), the leaves the stay reaches
(XGBoost) or the last hidden layer (TabM, once per member), scaled so that a stay has length 1 on average; ``d`` starts at 0 and is what A tunes.
The gradient of the cost J for one stay is (risk - outcome) x phi.

A  one step a month for the shared model: the d that lowers J on the stays whose outcome became known, held close to the last d by ``lam``.
B  the shared model stays; a patient gets a shift in log odds from the outcomes of their own earlier stays, held close to 0 by its variance ``tau2``.
   In B-near an earlier stay counts by how close its phi is to today's stay, so a patient who has changed a lot gets less of a correction.
"""
from __future__ import annotations

from typing import Any, NamedTuple

import numpy as np
from scipy import sparse
from scipy.optimize import minimize
from scipy.special import expit

FOLLOW_UP = 31  # an outcome is known on this day after discharge: a return on day 30 still counts
EPS = 1e-6


def logit(p: Any) -> np.ndarray:
    q = np.clip(np.asarray(p, float), EPS, 1 - EPS)
    return np.log(q / (1 - q))


def loss(y: np.ndarray, p: np.ndarray) -> float:
    q = np.clip(p, EPS, 1 - EPS)
    return float(-np.mean(np.where(y == 1, np.log(q), np.log(1 - q))))


class Space(NamedTuple):
    """Stays in the common space of one fitted model: ``base`` (stays x members) and one ``phi`` per member."""
    base: np.ndarray
    phi: list[Any]

    def take(self, rows: np.ndarray) -> "Space":
        return Space(self.base[rows], [m[rows] for m in self.phi])

    def risk(self, d: list[np.ndarray] | None = None) -> np.ndarray:
        z = self.base if d is None else self.base + np.column_stack([np.asarray(m @ v).ravel() for m, v in zip(self.phi, d)])
        return expit(z).mean(axis=1)

    def zero(self) -> list[np.ndarray]:
        return [np.zeros(m.shape[1]) for m in self.phi]

    def near(self, i: np.ndarray, j: np.ndarray) -> np.ndarray:
        """Cosine between phi of the stays ``i`` and ``j`` (0 to 1; opposite counts as 0), averaged over the members."""
        out = np.zeros(len(i))
        for m in self.phi:
            length = np.sqrt(np.asarray(m.multiply(m).sum(axis=1)).ravel() if sparse.issparse(m) else np.einsum("ij,ij->i", m, m))
            for s in range(0, len(i), 20000):
                a, b = i[s:s + 20000], j[s:s + 20000]
                dot = np.asarray(m[a].multiply(m[b]).sum(axis=1)).ravel() if sparse.issparse(m) else np.einsum("ij,ij->i", m[a], m[b])
                out[s:s + 20000] += np.clip(dot / np.maximum(length[a] * length[b], 1e-12), 0, 1)
        return out / len(self.phi)


def tune_step(batch: Space, y: np.ndarray, d: list[np.ndarray], lam: float) -> list[np.ndarray]:
    """A: the next ``d`` after one batch. Each member is tuned on its own risk, as it was trained."""
    out = []
    for k, (m, old) in enumerate(zip(batch.phi, d)):
        start = batch.base[:, k] + np.asarray(m @ old).ravel()

        def cost(step: np.ndarray, m=m, start=start) -> tuple[float, np.ndarray]:
            z = start + np.asarray(m @ step).ravel()
            grad = np.asarray(m.T @ (expit(z) - y)).ravel()
            return float(np.sum(np.logaddexp(0, z) - y * z) + lam / 2 * step @ step), grad + lam * step

        out.append(old + minimize(cost, np.zeros(len(old)), jac=True, method="L-BFGS-B", options={"maxiter": 200}).x)
    return out


def fit_recalibration(p: np.ndarray, y: np.ndarray, lam: float = 10.0) -> tuple[float, float]:
    """Level and spread, held to 'no change' by ``lam``. Without stays there is no change."""
    if len(y) == 0:
        return 0.0, 1.0
    z = logit(p)

    def cost(v: np.ndarray) -> tuple[float, np.ndarray]:
        q = v[0] + v[1] * z
        r = expit(q) - y
        return (float(np.sum(np.logaddexp(0, q) - y * q) + lam / 2 * (v[0] ** 2 + (v[1] - 1) ** 2)),
                np.array([r.sum() + lam * v[0], r @ z + lam * (v[1] - 1)]))

    a, b = minimize(cost, np.array([0.0, 1.0]), jac=True, method="L-BFGS-B").x
    return float(a), float(b)


def recalibrate(p: np.ndarray, ab: tuple[float, float]) -> np.ndarray:
    return expit(ab[0] + ab[1] * logit(p))


def earlier_pairs(person: np.ndarray, admit: np.ndarray, known: np.ndarray, rows: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """``(which, before)``: for each of ``rows`` (by its place in ``rows``) every other stay of the person whose outcome was known by its admission."""
    order = np.lexsort((known, person))
    sorted_person = person[order]
    first = np.searchsorted(sorted_person, person[rows], "left")
    last = np.searchsorted(sorted_person, person[rows], "right")
    which, before = [], []
    for k, (r, a, b) in enumerate(zip(rows, first, last)):
        own = order[a:b]
        own = own[known[own] <= admit[r]]
        which.append(np.full(len(own), k))
        before.append(own)
    return (np.concatenate(which) if which else np.zeros(0, int)).astype(int), (np.concatenate(before) if before else np.zeros(0, int)).astype(int)


def patient_shift(which: np.ndarray, z_before: np.ndarray, y_before: np.ndarray, n: int, tau2: float, weight: np.ndarray | None = None) -> np.ndarray:
    """B: the shift of each of ``n`` stays, from the log odds and outcomes of the person's earlier stays. No earlier stay gives 0."""
    w = np.ones(len(which)) if weight is None else weight
    shift = np.zeros(n)
    for _ in range(50):
        p = expit(z_before + shift[which])
        grad = np.bincount(which, w * (p - y_before), n) + shift / tau2
        step = grad / (np.bincount(which, w * p * (1 - p), n) + 1 / tau2)
        step = np.clip(step, -1, 1)
        shift -= step
        if np.abs(step).max(initial=0) < 1e-8:
            break
    return shift


# ---------------------------------------------------------------- the models, each as a function from features to a Space
def fit_model(kind: str, X: np.ndarray, y: np.ndarray, *, seed: int = 42, device: str = "cpu", threads: int = 8, quick: bool = False):
    """Fits on ``X`` as it is (no 50/50 sample, so the risks need no shift back) and returns ``space(X) -> Space``."""
    return {"logistic": _logistic, "xgboost": _xgboost, "tabm": _tabm}[kind](X, y, seed, device, threads, quick)


def _scale(phi: Any) -> float:
    return float(1 / np.sqrt(max(np.asarray(phi.multiply(phi).sum() if sparse.issparse(phi) else np.sum(np.square(phi, dtype="float64"))) / phi.shape[0], 1e-12)))


def _logistic(X, y, seed, device, threads, quick):
    from sklearn.linear_model import LogisticRegression

    med = np.nan_to_num(np.nanmedian(X, axis=0))
    A = np.where(np.isnan(X), med, X)
    mu, sd = A.mean(axis=0), A.std(axis=0)
    sd = np.where(sd < 1e-8, 1.0, sd)
    prep = lambda Z: np.clip((np.where(np.isnan(Z), med, Z) - mu) / sd, -10, 10).astype("float32")  # noqa: E731
    m = LogisticRegression(C=0.1, max_iter=2000).fit(prep(X), y)
    c = _scale(prep(X))

    def space(Z: np.ndarray) -> Space:
        Q = prep(Z)
        return Space(m.decision_function(Q).reshape(-1, 1).astype(float), [Q * c])

    return space


def _xgboost(X, y, seed, device, threads, quick):
    import xgboost as xgb

    from omop_etl.gbm_models import make_gbm_fit_predict

    kept: list = []
    make_gbm_fit_predict("xgboost", n_estimators=60 if quick else 1000, random_state=seed, num_threads=threads, capture=kept)(X, y, X[:1])
    b = xgb.Booster()
    b.load_model(bytearray(kept[0]["model_json"]))
    b.set_param({"nthread": threads})
    trees = b.trees_to_dataframe()
    size = trees.groupby("Tree")["Node"].max().to_numpy() + 1
    start = np.concatenate([[0], np.cumsum(size)])
    c = 1 / np.sqrt(len(size))

    def space(Z: np.ndarray) -> Space:
        D = xgb.DMatrix(np.asarray(Z, float))
        leaf = b.predict(D, pred_leaf=True).reshape(len(Z), -1).astype("int64") + start[:-1]
        phi = sparse.csr_matrix((np.full(leaf.size, c, "float32"), leaf.ravel(), np.arange(0, leaf.size + 1, leaf.shape[1])), shape=(len(Z), start[-1]))
        return Space(b.predict(D, output_margin=True).reshape(-1, 1).astype(float), [phi])

    return space


def _tabm(X, y, seed, device, threads, quick):
    import torch

    from omop_etl.deep_models import make_mlp_fit_predict

    kept: list = []
    make_mlp_fit_predict(arch="tabm", hidden=(32, 16) if quick else (256, 128), dropout=0.2, epochs=8 if quick else 40, batch_size=256, lr=2e-3, weight_decay=1e-4,
                         patience=5, k=4 if quick else 8, random_state=seed, device=device, num_threads=threads, capture=kept)(X, y, X[:1])
    s = kept[0]
    net, keep, med, mu, sd = s["net"].eval(), s["keep"], s["med"], s["mu"], s["sd"]

    def hidden(Z: np.ndarray) -> np.ndarray:
        Q = np.asarray(Z, float)[:, keep]
        Q = ((np.where(np.isnan(Q), med, Q) - mu) / sd).astype("float32")
        with torch.no_grad():
            return np.concatenate([net.body(torch.from_numpy(Q[i:i + 8192]).unsqueeze(1) * net.r[None]).numpy() for i in range(0, len(Q), 8192)])

    w, b = net.w_out.detach().numpy().astype(float), net.b_out.detach().numpy().astype(float)
    sample = hidden(X[np.random.default_rng(0).permutation(len(X))[:20000]])
    c = _scale(sample.reshape(-1, sample.shape[-1]))

    def space(Z: np.ndarray) -> Space:
        h = hidden(Z)
        return Space(np.einsum("nkw,kw->nk", h, w) + b, [h[:, k] * np.float32(c) for k in range(h.shape[1])])

    return space
