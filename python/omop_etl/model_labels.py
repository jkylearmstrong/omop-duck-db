"""Labels that organize the registered models (experimental): the registry stores them, the model server shows them and picks models by them.

==============  ==========================================================================  =============================
Label           Values                                                                      Kept in
==============  ==========================================================================  =============================
``family``      :data:`FAMILIES`                                                            the bundle's manifest
``method``      :data:`METHODS`                                                             the bundle's manifest
``training``    ``pooled`` or ``federated``                                                 the bundle's manifest
``inputs``      :data:`INPUTS`, all that the model reads                                    the bundle's manifest
``available_at`` ``discharge``, or ``billing`` when one input is known only after billing   the bundle's manifest
``run``         the label of the run that fitted it                                         the bundle's manifest
``role``        champion, challenger, research, retired                                     the registry (its ``status``)
``track``       ``traditional`` or ``deep``                                                 the registry
==============  ==========================================================================  =============================

What is in the manifest is sealed by its hash and never changes. ``track`` only sorts models: it does not allow a result into a manuscript.
A bundle written before the labels existed can be labelled in the registry, marked ``added_later`` (:func:`omop_etl.registry.set_labels`).
"""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import numpy as np

__all__ = ["FAMILIES", "METHODS", "INPUTS", "TRACKS", "ROLES", "NOT_LABELLED", "LabelError", "labels_for", "labels_of", "track_of", "check_filters",
           "matches", "run_origin"]

FAMILIES = ("linear", "tree", "network", "sequence", "blend", "agent")
#: method -> family; ``sequence`` is a network that reads events in their order
METHODS = {"logistic_regression": "linear", "random_forest": "tree", "hist_gbm": "tree", "xgboost": "tree", "lightgbm": "tree", "catboost": "tree",
           "mlp": "network", "resnet": "network", "tabm": "network", "ft": "network", "fedprox": "network", "chronosite": "network",
           "seq": "sequence", "sard": "sequence", "fused": "sequence", "grud": "sequence", "chronosite_tokens": "sequence",
           "weighted_mean": "blend", "language_model": "agent"}
INPUTS = ("study features", "encounter fields", "procedure groups", "daily events", "daily values", "earlier visits", "site", "case text")
TRAINING = ("pooled", "federated")
AVAILABLE_AT = ("discharge", "billing")
TRACKS = ("traditional", "deep")
ROLES = ("champion", "challenger", "research", "retired")
NOT_LABELLED = "not labelled"
#: names used by the run scripts for a method with another name
_ALIASES = {"study_lr": "logistic_regression", "study_rf": "random_forest", "study_hgb": "hist_gbm", "study_xgb": "xgboost", "federated_lr": "logistic_regression"}
_CLOSED = {"role": ROLES, "family": FAMILIES, "method": tuple(METHODS), "training": TRAINING, "inputs": INPUTS, "available_at": AVAILABLE_AT, "track": TRACKS}
FILTERS = (*_CLOSED, "run")


class LabelError(ValueError):
    """A model that cannot be labelled, or a filter with an unknown label or value. The message never repeats what was asked for."""


def labels_for(name: str, known_at: Mapping[str, str], *, training: str = "pooled", members: Sequence[Mapping[str, Any]] | None = None) -> dict[str, Any]:
    """The labels of a model for its manifest. ``name`` is a method or the run script's name of one; ``known_at`` maps every input to
    ``discharge`` or ``billing``; ``members`` (``{name, weight, family, method}``) makes it a blend."""
    method = "weighted_mean" if members else _ALIASES.get(name, name)
    out = {"family": METHODS.get(method), "method": method, "training": training, "inputs": list(known_at),
           "available_at": "billing" if "billing" in known_at.values() else "discharge"}
    if members:
        out["members"] = [{k: m[k] for k in ("name", "weight", "family", "method")} for m in members]
    if not known_at or not set(known_at.values()) <= set(AVAILABLE_AT):
        raise LabelError("a model needs its inputs, each known at discharge or billing.")
    check_labels(out)
    return out


def check_labels(labels: Mapping[str, Any]) -> None:
    """Raises :class:`LabelError` unless every label of the manifest is there with a known value."""
    for k in ("family", "method", "training", "available_at"):
        if labels.get(k) not in _CLOSED[k]:
            raise LabelError(f"the label {k} must be one of: {', '.join(_CLOSED[k])}.")
    if METHODS[labels["method"]] != labels["family"]:
        raise LabelError("the method does not belong to the family.")
    if not isinstance(labels.get("inputs"), list) or not labels["inputs"] or not set(labels["inputs"]) <= set(INPUTS):
        raise LabelError(f"the label inputs must be a list of: {', '.join(INPUTS)}.")


def track_of(name: str) -> str:
    """The track of a model of the run scripts: the study's own four models are traditional, everything else is deep."""
    return "traditional" if name.startswith("study_") else "deep"


def labels_of(entry: Mapping[str, Any]) -> dict[str, Any]:
    """All labels of a registry entry, ``"not labelled"`` where there is none."""
    own = entry.get("labels") or {}
    out = {k: own.get(k, NOT_LABELLED) for k in ("family", "method", "training", "inputs", "available_at")}
    out.update(track=entry.get("track") or NOT_LABELLED, run=own.get("run") or NOT_LABELLED)
    if own.get("added_later"):
        out["added_later"] = True
    return out


def check_filters(filters: Mapping[str, Any], entries: Iterable[Mapping[str, Any]] = ()) -> dict[str, list[str]]:
    """``{label: [values]}`` with single values made lists. An unknown label or value is an error, so that a typing mistake does not look
    like an empty registry; ``run`` must be the run of one of ``entries``."""
    out: dict[str, list[str]] = {}
    for k, v in filters.items():
        if k not in FILTERS:
            raise LabelError(f"models can be chosen by: {', '.join(FILTERS)}.")
        values = [v] if isinstance(v, str) else v
        if not isinstance(values, list) or not values or not all(isinstance(x, str) for x in values):
            raise LabelError(f"{k} must be a text or a list of texts.")
        known = _CLOSED.get(k) or sorted({labels_of(e)["run"] for e in entries} - {NOT_LABELLED})
        if not set(values) <= {*known, *(() if k == "role" else (NOT_LABELLED,))}:
            raise LabelError(f"unknown {k}." + (f" Known: {', '.join(known)}." if k != "run" else ""))
        out[k] = values
    return out


def matches(entry: Mapping[str, Any], filters: Mapping[str, Sequence[str]]) -> bool:
    """Whether a registry entry has, for every label in ``filters``, one of the values given (for ``inputs``: reads one of them)."""
    have = {**labels_of(entry), "role": entry["status"]}
    return all(bool(({*have[k]} if isinstance(have[k], list) else {have[k]}) & set(v)) for k, v in filters.items())


def run_origin(run: str, cutoff: str, X: Any, y: Any, repository: str | Path | None = None) -> dict[str, Any]:
    """Where a model comes from: run label, package version, code commit (``None`` outside a git checkout; ``+changes`` when files differ from
    it), cutoff, and a hash of the study matrix with its outcomes (not of extra columns or events), which tells whether two runs used the same stays."""
    import pandas as pd

    from omop_etl import __version__

    h = hashlib.sha256("\n".join(f"{c}:{X[c].dtype}" for c in X.columns).encode("utf-8"))
    h.update(pd.util.hash_pandas_object(X.reset_index(drop=True), index=False).to_numpy().tobytes())
    h.update(np.asarray(y, dtype="int64").tobytes())
    commit = None
    if repository is not None:
        def git(*args: str) -> str:
            return subprocess.run(["git", "-C", str(repository), *args], capture_output=True, text=True, timeout=30, check=True).stdout.strip()

        try:
            commit = git("rev-parse", "HEAD") + ("+changes" if git("status", "--porcelain", "--untracked-files=no") else "")
        except (OSError, subprocess.SubprocessError):
            pass
    return {"run": run, "package_version": __version__, "commit": commit, "cutoff": cutoff, "data_sha256": h.hexdigest()}
