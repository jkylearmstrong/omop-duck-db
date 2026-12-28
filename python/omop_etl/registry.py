"""Champion-challenger model registry (deep-model plan, work item 3).

A registry is a private directory::

    registry.json            models {id: status, bundle path, manifest hash, registered, evaluation}, champion id, event log
    models/<id>/             a copy of each registered bundle (see :mod:`omop_etl.model_bundle`)

* :func:`register` copies a bundle in (it must load and verify), as a ``challenger`` or for ``research``, with an optional evaluation record
  and the risks it gives to 64 made-up rows, so that any machine can repeat that check.
* A ``research`` model can be loaded and scored but never promoted, not even with ``force``. :func:`nominate` makes it a challenger, if it was
  fitted on all stays and reads only what is known at discharge.
* :func:`check_promotion` compares a challenger's predictions with the champion's on the same stays (for example the temporal
  hold-out) against :data:`DEFAULT_CRITERIA`: paired-bootstrap AUROC gain, Brier, calibration slope, O/E and expected calibration
  error, sensitivity when the top 10% are flagged, AUROC and O/E in the worst site and the worst subgroup, and (0.49.0) drift of the
  challenger's scores and of the features between a reference period and the judged stays. It returns aggregate rows only (check,
  value, threshold, pass, blocking).
* :func:`promote` makes a challenger the champion. It refuses unless a passing :func:`check_promotion` result is given (or
  ``force=True`` with a reason); the old champion becomes ``retired`` and stays in the registry.
* :func:`bundle_fingerprint` and :func:`verify_copy` check a bundle that was copied to another machine: the same files, and the same
  risks there. Fit the champion once and copy it; a second fit of the same recipe is another model.
* :func:`rollback` restores the previous champion; :func:`verify` re-checks every bundle's hashes.

One process changes the registry at a time (``registry.lock``, an operating-system lock that goes away with the process).
Every change appends to the event log (who, when, what, why). Thresholds are the study team's to set: pass ``criteria=``.
Bundles are fitted on patient data, so keep the registry private; ``registry.json`` itself holds no row-level value.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import re
import shutil
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

import numpy as np
import pandas as pd

from omop_etl.model_labels import TRACKS, check_filters, check_labels, labels_of, matches

__all__ = ["DEFAULT_CRITERIA", "RegistryError", "register", "set_labels", "nominate", "load_registered", "list_models", "champion", "check_promotion", "feature_drift", "promote", "rollback",
           "verify", "load_registry", "bundle_fingerprint", "verify_copy"]

#: Proposed promotion thresholds (plan of 2026-12-02); the study team sets the final numbers.
DEFAULT_CRITERIA: dict[str, Any] = {
    "auroc_delta_lo_min": 0.0,      # lower 95% bound of challenger - champion AUROC must exceed this
    "brier_delta_max": 0.002,       # challenger Brier may be worse by at most this
    "slope_range": (0.9, 1.1),      # challenger calibration slope
    "oe_range": (0.9, 1.1),         # challenger observed / expected
    "top_fraction": 0.10,           # capacity for the sensitivity check
    "sensitivity_delta_min": 0.0,   # challenger sensitivity at that capacity minus champion's
    "site_auroc_drop_max": 0.02,    # worst site: champion AUROC - challenger AUROC at most this
    "subgroup_auroc_drop_max": 0.02,  # worst subgroup, same rule
    "min_group_events": 30,         # sites / subgroups with fewer events (or non-events) are not judged
    "ece_max": 0.02,                # 0.49.0: challenger expected calibration error (10 risk bins)
    "group_oe_range": (0.8, 1.25),  # 0.49.0: challenger observed / expected in the worst site and the worst subgroup
    "score_psi_max": 0.25,          # 0.49.0 drift: challenger scores, reference period vs judged stays (with reference_scores=)
    "feature_psi_max": 0.25,        # 0.49.0 drift: worst feature, reference vs judged stays (with feature_frames=)
    "feature_missing_delta_max": 0.10,  # 0.49.0 drift: worst change in a feature's missing share
    "drift_blocks": False,          # drift describes the data, not the challenger: reported, blocking only when True
    "n_boot": 1000,
    "seed": 42,
}

REGISTRY_SCHEMA_VERSION = 2  # 2: research status, stored risks of made-up rows
LOCK_TIMEOUT = 60.0  # seconds to wait for another process that is changing the registry
RISK_TOLERANCE = 1e-5  # largest accepted difference of a made-up row's risk between two machines

_LABEL_COLUMNS = ("family", "method", "training", "inputs", "available_at", "track", "run")

_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class RegistryError(RuntimeError):
    """A registry operation that would leave it inconsistent (unknown id, failed gate, tampered bundle)."""


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")


def _file_sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _retry_open(action: Any, *, seconds: float = 5.0) -> Any:
    """``action()``, repeated for a while on ``PermissionError``: on Windows a file cannot be replaced while another process has it open."""
    end = time.monotonic() + seconds
    while True:
        try:
            return action()
        except PermissionError:
            if time.monotonic() > end:
                raise
            time.sleep(0.05)


@contextmanager
def _locked(root: Path, *, timeout: float | None = None) -> Iterator[None]:
    """Holds the registry's write lock. The lock belongs to the open file, so it is released when the process ends, however it ends."""
    root.mkdir(parents=True, exist_ok=True)
    end = time.monotonic() + (LOCK_TIMEOUT if timeout is None else timeout)
    with open(root / "registry.lock", "a+b") as fh:
        while True:
            try:
                if os.name == "nt":  # pragma: no cover - Windows
                    import msvcrt

                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if time.monotonic() > end:
                    raise RegistryError("another process is changing the registry; try again when it has finished.") from exc
                time.sleep(0.05)
        try:
            yield
        finally:
            if os.name == "nt":  # pragma: no cover - Windows
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def load_registry(root: str | Path) -> dict[str, Any]:
    p = Path(root) / "registry.json"
    if not p.exists():
        return {"schema": REGISTRY_SCHEMA_VERSION, "champion": None, "models": {}, "events": []}
    reg = json.loads(_retry_open(lambda: p.read_text(encoding="utf-8")))
    if int(reg.get("schema", 1)) > REGISTRY_SCHEMA_VERSION:
        raise RegistryError(f"this registry has version {reg['schema']}; this package reads up to {REGISTRY_SCHEMA_VERSION}. Update omop-duck-db.")
    return reg


def _save(root: Path, reg: dict[str, Any]) -> None:
    reg["schema"] = REGISTRY_SCHEMA_VERSION
    tmp = root / "registry.json.tmp"
    tmp.write_text(json.dumps(reg, indent=1, default=str), encoding="utf-8")
    _retry_open(lambda: tmp.replace(root / "registry.json"))


def _event(reg: dict[str, Any], action: str, model_id: str | None, by: str, reason: str, **extra: Any) -> None:
    reg["events"].append({"at": _now(), "action": action, "model": model_id, "by": by, "reason": reason, **extra})


def _not_eligible(record: Mapping[str, Any] | None) -> str | None:
    """Why a bundle with this manifest ``record`` cannot be a challenger, or ``None``."""
    if not record:
        return "its manifest does not record on which stays it was fitted and when its inputs are known"
    if record.get("fit") != "all stays":
        return f"it was fitted on {record.get('fit') or 'stays that are not recorded'}, not on all stays"
    known = record.get("known_at") or {}
    late = sorted(k for k, v in known.items() if v != "discharge")
    if late or not known:
        return f"not all its inputs are known at discharge ({', '.join(late) or 'not recorded'})"
    return None


def _own_labels(manifest: Mapping[str, Any]) -> dict[str, Any] | None:
    """The labels sealed in a bundle, with its run; ``None`` for a bundle from before the labels."""
    rec = manifest.get("record") or {}
    if not rec.get("labels"):
        return None
    check_labels(rec["labels"])
    return {**rec["labels"], "run": (rec.get("origin") or {}).get("run")}


def _add(root: Path, reg: dict[str, Any], bundle_dir: str | Path, *, model_id: str, by: str, reason: str, evaluation: Mapping[str, Any] | None,
         status: str, track: str | None = None) -> dict[str, Any]:
    """Copies and records one bundle in ``reg``; the caller holds the lock and saves."""
    from omop_etl.model_bundle import load_model_bundle

    if not _ID.match(model_id):
        raise ValueError("model_id: letters, digits, '.', '_' or '-', at most 64 characters.")
    if status not in ("challenger", "research"):
        raise ValueError("status must be 'challenger' or 'research'.")
    if track not in (None, *TRACKS):
        raise ValueError(f"track must be one of {TRACKS}.")
    if model_id in reg["models"]:
        raise RegistryError(f"{model_id!r} is already registered.")
    dest, incoming = root / "models" / model_id, root / "models" / f".incoming-{model_id}"
    if dest.exists():
        raise RegistryError(f"{dest} exists but is not in registry.json: clean it up first.")
    load_model_bundle(bundle_dir)  # raises BundleIntegrityError on a tampered or incomplete bundle
    if incoming.exists():  # left by a process that died while copying
        shutil.rmtree(incoming)
    try:
        shutil.copytree(bundle_dir, incoming)
        bundle = load_model_bundle(incoming)
        manifest = bundle.manifest
        why = _not_eligible(manifest.get("record")) if status == "challenger" and manifest.get("record") else None
        if why:
            raise RegistryError(f"{model_id!r} cannot be a challenger: {why}. Register it for research.")
        try:
            probe = _probe_scores(bundle)
        except ImportError:  # the library that runs this model is not installed here
            probe = None
        if probe is not None and not np.isfinite(probe).all():
            raise RegistryError(f"{model_id!r} gives risks that are not numbers to made-up rows.")
        _retry_open(lambda: incoming.replace(dest))
    except BaseException:
        shutil.rmtree(incoming, ignore_errors=True)
        raise
    reg["models"][model_id] = {"status": status, "path": f"models/{model_id}", "manifest_sha256": _file_sha(dest / "manifest.json"),
                               "name": manifest.get("name"), "version": manifest.get("version"),
                               "feature_spec_sha256": manifest.get("feature_spec_sha256"), "registered": _now(), "evaluation": evaluation,
                               "probe_scores": probe, "labels": _own_labels(manifest), "track": track}
    _event(reg, "register", model_id, by, reason, status=status, track=track)
    return reg["models"][model_id]


def register(root: str | Path, bundle_dir: str | Path, *, model_id: str, by: str, reason: str = "",
             evaluation: Mapping[str, Any] | str | Path | None = None, status: str = "challenger", track: str | None = None) -> dict[str, Any]:
    """Copy ``bundle_dir`` into the registry as ``model_id``, a ``challenger`` or (``status="research"``) a research model. The bundle must
    load with its hashes verified. A bundle whose manifest says that it was fitted on part of the stays, or needs inputs that are not known at
    discharge, is refused as a challenger. ``track`` is ``traditional`` or ``deep`` (:mod:`omop_etl.model_labels`)."""
    root = Path(root)
    ev = json.loads(Path(evaluation).read_text(encoding="utf-8")) if isinstance(evaluation, (str, Path)) else (dict(evaluation) if evaluation else None)
    with _locked(root):
        reg = load_registry(root)
        rec = _add(root, reg, bundle_dir, model_id=model_id, by=by, reason=reason, evaluation=ev, status=status, track=track)
        _save(root, reg)
    return rec


def check_run(run_dir: str | Path, *, expect: int | None = None) -> dict[str, dict[str, Any]]:
    """The models that ``scripts/run_challenger.py --save-models`` left in ``run_dir``: ``{model_id: {"bundle", "evaluation", "sha"}}``. Every
    bundle must load with its hashes verified and have its evaluation file beside it, and with ``expect`` there must be exactly that many;
    otherwise :class:`RegistryError` lists everything that is wrong."""
    from omop_etl.model_bundle import load_model_bundle

    d = Path(run_dir)
    folders = {p.name for p in d.iterdir() if p.is_dir() and not p.name.startswith(".")} if d.is_dir() else set()
    notes = {p.stem for p in d.glob("*.json")} if d.is_dir() else set()
    bad = [f"{n}: no evaluation file, so its check did not finish" for n in sorted(folders - notes)] + [f"{n}: no bundle" for n in sorted(notes - folders)]
    found: dict[str, dict[str, Any]] = {}
    for n in sorted(folders & notes):
        try:
            doc = json.loads((d / f"{n}.json").read_text(encoding="utf-8"))
            if doc.get("model_id") != n or not _ID.match(n):
                raise ValueError("the evaluation file names another model")
            if _own_labels(load_model_bundle(d / n).manifest) is None or doc.get("track") not in TRACKS:
                raise ValueError("the model has no labels")
            found[n] = {"bundle": d / n, "sha": _file_sha(d / n / "manifest.json"), "track": doc["track"],
                        "evaluation": {**doc["evaluation"], "max_difference_from_fitted": doc.get("max_difference_from_fitted")}}
        except Exception as exc:  # a damaged file of any kind: listed with the others
            bad.append(f"{n}: {exc}")
    if expect is not None and len(folders | notes) != expect:
        bad.append(f"{len(folders | notes)} models found, {expect} expected")
    if bad or not found:
        raise RegistryError("this run cannot be registered: " + ("; ".join(bad) or "it holds no saved model") + ".")
    return found


def register_run(root: str | Path, run_dir: str | Path, *, by: str, reason: str = "", expect: int | None = None) -> dict[str, list[str]]:
    """Registers every model of a run for research, all or none. Returns ``{"registered": [...], "already": [...]}``: a model that is
    registered with the same files is left alone, so a repeated call adds nothing; the same id with other files is an error."""
    found = check_run(run_dir, expect=expect)
    root = Path(root)
    with _locked(root):
        reg = load_registry(root)
        same = [n for n, m in found.items() if n in reg["models"] and reg["models"][n]["manifest_sha256"] == m["sha"]]
        other = [n for n in found if n in reg["models"] and n not in same]
        if other:
            raise RegistryError(f"already registered with other files: {', '.join(other)}. Nothing was registered.")
        added: list[str] = []
        try:
            for n, m in found.items():
                if n not in same:
                    _add(root, reg, m["bundle"], model_id=n, by=by, reason=reason, evaluation=m["evaluation"], status="research", track=m["track"])
                    added.append(n)
            if added:
                _save(root, reg)
        except BaseException:
            for n in added:  # copied a moment ago under this lock and not in registry.json
                shutil.rmtree(root / "models" / n, ignore_errors=True)
            raise
    return {"registered": added, "already": same}


def set_labels(root: str | Path, model_id: str, *, by: str, reason: str, track: str | None = None, labels: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Changes a model's ``track``, or gives ``labels`` (``family``, ``method``, ``training``, ``inputs``, ``available_at``) to a bundle whose
    file has none; those are marked ``added_later``. Labels in the file cannot be changed. The change is logged, the files are not touched."""
    root = Path(root)
    if track is None and labels is None:
        raise ValueError("give a track or labels.")
    if track not in (None, *TRACKS):
        raise ValueError(f"track must be one of {TRACKS}.")
    with _locked(root):
        reg = load_registry(root)
        rec = reg["models"].get(model_id)
        if rec is None:
            raise RegistryError(f"{model_id!r} is not registered.")
        if labels is not None:
            if set(labels) - {"family", "method", "training", "inputs", "available_at"}:
                raise ValueError("labels: family, method, training, inputs and available_at.")
            check_labels(labels)
            if rec.get("labels") and not rec["labels"].get("added_later"):
                raise RegistryError(f"{model_id!r} has its labels in its file; they cannot be changed.")
            rec["labels"] = {**dict(labels), "added_later": True}
        if track is not None:
            rec["track"] = track
        _event(reg, "label", model_id, by, reason, track=rec.get("track"), labels=dict(labels) if labels else None)
        _save(root, reg)
    return rec


def nominate(root: str | Path, model_id: str, *, by: str, reason: str) -> dict[str, Any]:
    """Make a research model a challenger. Its manifest must say that it was fitted on all stays and that all its inputs are known at discharge."""
    root = Path(root)
    if not reason.strip():
        raise RegistryError("nominating a research model needs a reason.")
    with _locked(root):
        reg = load_registry(root)
        rec = reg["models"].get(model_id)
        if rec is None:
            raise RegistryError(f"{model_id!r} is not registered.")
        if rec["status"] != "research":
            raise RegistryError(f"{model_id!r} is not a research model (status {rec['status']}).")
        why = _not_eligible(_verify_one(root, model_id, rec).manifest.get("record"))
        if why:
            raise RegistryError(f"{model_id!r} cannot be a challenger: {why}.")
        rec["status"] = "challenger"
        _event(reg, "nominate", model_id, by, reason)
        _save(root, reg)
    return rec


def _probe_scores(bundle: Any, rows: int = 64) -> list[float]:
    """Risks of made-up rows: each feature's fill value plus noise (some values missing when the bundle takes missing values), with made-up
    daily events and other inputs where the model reads them. No patient row is used."""
    fill = np.array([float(f.get("impute") or 0.0) for f in bundle.feature_spec["features"]])
    rng = np.random.default_rng(0)
    X = fill + (4.0 * rng.random((rows, len(fill))) - 2.0) * np.maximum(1.0, np.abs(fill))
    if bundle.feature_spec.get("missing") == "native":
        X[rng.random(X.shape) < 0.2] = np.nan
    return [round(float(v), 9) for v in bundle.predict_proba(X, inputs=bundle.made_up_inputs(rows))]


def bundle_fingerprint(bundle_dir: str | Path) -> dict[str, Any]:
    """What identifies a bundle and how it scores here: ``manifest_sha256`` (the manifest lists the hash of every other file),
    ``feature_spec_sha256``, the XGBoost version that fitted it (``provenance.json``, if there) and the one installed, and the risks of 64
    made-up rows. Write it where the bundle was fitted and give it to :func:`verify_copy` on the other machine. It holds no patient row, but
    it does hold outputs of a private model: keep it with the bundle."""
    from omop_etl.model_bundle import load_model_bundle

    root = Path(bundle_dir)
    b = load_model_bundle(root)  # raises BundleIntegrityError on a tampered or incomplete bundle
    prov = json.loads((root / "provenance.json").read_text(encoding="utf-8")) if (root / "provenance.json").is_file() else {}
    try:
        import xgboost

        here = str(xgboost.__version__)
    except ImportError:
        here = None
    return {"schema": 1, "name": b.manifest["name"], "version": b.manifest["version"], "manifest_sha256": _file_sha(root / "manifest.json"),
            "feature_spec_sha256": b.manifest["feature_spec_sha256"], "holdout_cutoff": prov.get("holdout_cutoff"),
            "fitted_with_xgboost": prov.get("xgboost_version"), "scored_with_xgboost": here, "probe_scores": _probe_scores(b)}


def _risk_difference(expected: Sequence[float], got: Sequence[float]) -> float:
    return float(np.max(np.abs(np.asarray(expected, dtype=float) - np.asarray(got, dtype=float))))


def verify_copy(bundle_dir: str | Path, expected: Mapping[str, Any] | str | Path, *, tol: float = RISK_TOLERANCE) -> dict[str, Any]:
    """Check that ``bundle_dir`` is the bundle ``expected`` describes and gives the same risks on this machine; :class:`RegistryError` if not.

    ``expected`` is a :func:`bundle_fingerprint` (a dict or its JSON file), or the manifest's SHA-256 (at least 12 characters), which checks
    the files only. Returns this machine's fingerprint with ``"check"``: ``"files and risks"`` or ``"files only"`` (a bare hash, or a
    fingerprint of an earlier version for a bundle that needs stay tokens), and ``"max_abs_diff"`` of the made-up rows' risks."""
    if isinstance(expected, (str, Path)) and not re.fullmatch(r"[0-9a-fA-F]{12,64}", str(expected)):
        if not Path(expected).is_file():
            raise RegistryError(f"{expected}: neither a fingerprint file nor a manifest SHA-256 (12 to 64 hexadecimal characters).")
        expected = json.loads(Path(expected).read_text(encoding="utf-8"))
    want = str(expected["manifest_sha256"] if isinstance(expected, Mapping) else expected).lower()
    got = bundle_fingerprint(bundle_dir)
    if not got["manifest_sha256"].startswith(want):
        raise RegistryError(f"this is not the expected bundle: manifest {got['manifest_sha256'][:12]}, expected {want[:12]}. A second fit of the same "
                            "recipe is another model: copy the bundle from the machine that fitted it.")
    ref = expected.get("probe_scores") if isinstance(expected, Mapping) else None
    if ref is None or got["probe_scores"] is None:
        return {**got, "check": "files only", "max_abs_diff": None}
    if len(ref) != len(got["probe_scores"]):
        raise RegistryError("the fingerprint holds another number of made-up rows: write it again with this version of the package.")
    diff = _risk_difference(ref, got["probe_scores"])
    if not diff <= tol:
        raise RegistryError(f"the files are the expected ones, but the risks differ by up to {diff:.3g} (limit {tol:g}): XGBoost "
                            f"{expected.get('scored_with_xgboost')} there, {got['scored_with_xgboost']} here. Use the same version on both machines.")
    return {**got, "check": "files and risks", "max_abs_diff": diff}


def champion_identity(bundle_dir: str | Path, expected: Mapping[str, Any] | str | Path | None = None) -> dict[str, Any]:
    """The comparator bundle as the run reports record it (hash, XGBoost versions, what was checked), printed in one line. With ``expected``
    it goes through :func:`verify_copy`, and a mismatch stops the script."""
    try:
        fp = verify_copy(bundle_dir, expected) if expected is not None else {**bundle_fingerprint(bundle_dir), "check": "not checked"}
    except RegistryError as exc:
        raise SystemExit(f"champion bundle: {exc} Nothing was fitted.") from exc
    print(f"champion bundle {fp['manifest_sha256'][:12]}, fitted with XGBoost {fp['fitted_with_xgboost'] or 'not recorded'}, scored here with "
          f"{fp['scored_with_xgboost']}; check: {fp['check']}" + (" (give --expect-champion to check it)" if expected is None else ""))
    return {k: fp[k] for k in ("manifest_sha256", "fitted_with_xgboost", "scored_with_xgboost", "check")}


def list_models(root: str | Path, **filters: Any) -> pd.DataFrame:
    """One row per model with its labels. ``filters`` picks by :data:`omop_etl.model_labels.FILTERS`, for example ``family="tree"`` or
    ``role=["champion", "challenger"]``; an unknown label or value raises."""
    models = load_registry(root)["models"]
    chosen = check_filters(filters, models.values())
    rows = []
    for k, v in models.items():
        if matches(v, chosen):
            lab = labels_of(v)
            rows.append({"model": k, "status": v["status"], "name": v.get("name"), "version": v.get("version"), "registered": v.get("registered"),
                         **{c: ", ".join(lab[c]) if isinstance(lab[c], list) else lab[c] for c in _LABEL_COLUMNS}})
    return pd.DataFrame(rows, columns=["model", "status", "name", "version", "registered", *_LABEL_COLUMNS])


def champion(root: str | Path) -> str | None:
    return load_registry(root).get("champion")


def _auroc(y: np.ndarray, p: np.ndarray) -> float:
    from omop_etl.model_ablation import _auroc as a

    return float(a(y, p))


def _enough(y: np.ndarray, k: int) -> bool:
    return int(y.sum()) >= k and int(len(y) - y.sum()) >= k


def check_promotion(y: Any, p_champion: Any, p_challenger: Any, *, sites: Any = None, subgroups: Mapping[str, Any] | None = None,
                    criteria: Mapping[str, Any] | None = None, reference_scores: Any = None,
                    feature_frames: tuple[pd.DataFrame, pd.DataFrame] | None = None) -> dict[str, Any]:
    """Judge a challenger against the champion on the same stays (rows aligned). ``sites``: a label per row for the worst-site check;
    ``subgroups``: ``{name: labels per row}`` (sex, race/ethnicity, age band). Returns ``{"passed", "checks": DataFrame, "criteria", "n",
    "comparison": DataFrame of paired-bootstrap differences (metric, delta, delta_lo, delta_hi, p_boot), "drift": top-10 drifting features
    or None}``;
    a check that cannot be judged (too few events) is reported with ``passed = None`` and does not block.

    Drift (0.49.0): ``reference_scores`` are the challenger's scores on a reference period it was not fitted on (for example a
    validation slice); ``feature_frames`` is ``(reference, judged)`` with the model's features (the judged frame row-aligned or not).
    Drift rows block only with ``criteria={"drift_blocks": True}``; otherwise they are reported (``blocking`` False)."""
    from omop_etl.model_ablation import compare_model_runs
    from omop_etl.monitoring import calibration_summary
    from omop_etl.transport import evaluate_at_capacity

    c = {**DEFAULT_CRITERIA, **dict(criteria or {})}
    yv = np.asarray(y).astype(int)
    pa, pb = np.asarray(p_champion, dtype=float), np.asarray(p_challenger, dtype=float)
    if not (len(yv) == len(pa) == len(pb)):
        raise ValueError("y, p_champion and p_challenger must have the same length.")
    ids = np.arange(len(yv))
    cmp_ = compare_model_runs(pd.DataFrame({"person_id": ids, "pred": pa, "outcome": yv}), pd.DataFrame({"person_id": ids, "pred": pb}),
                              names=("champion", "challenger"), n_boot=int(c["n_boot"]), seed=int(c["seed"]),
                              top_fraction=float(c["top_fraction"]))
    d = cmp_["difference"].set_index("metric")
    rows: list[dict[str, Any]] = []

    def add(check: str, value: Any, threshold: str, ok: bool | None, blocking: bool = True) -> None:
        rows.append({"check": check, "value": value, "threshold": threshold, "passed": ok, "blocking": blocking})

    add("AUROC gain, lower 95% bound", float(d.loc["auroc", "delta_lo"]), f"> {c['auroc_delta_lo_min']}",
        bool(d.loc["auroc", "delta_lo"] > c["auroc_delta_lo_min"]))
    add("Brier change", float(d.loc["brier", "delta"]), f"<= {c['brier_delta_max']}", bool(d.loc["brier", "delta"] <= c["brier_delta_max"]))
    cal = calibration_summary(yv, pb, min_events=int(c["min_group_events"]))
    lo, hi = c["slope_range"]
    add("Calibration slope", cal["slope"], f"{lo} to {hi}", None if cal["slope"] is None else bool(lo <= cal["slope"] <= hi))
    lo, hi = c["oe_range"]
    add("Observed / expected", cal["oe_ratio"], f"{lo} to {hi}", None if cal["oe_ratio"] is None else bool(lo <= cal["oe_ratio"] <= hi))
    add("Expected calibration error", cal["ece"], f"<= {c['ece_max']}", None if cal["ece"] is None else bool(cal["ece"] <= c["ece_max"]))
    tf = float(c["top_fraction"])
    sa, sb = evaluate_at_capacity(yv, pa, tf)["sensitivity"], evaluate_at_capacity(yv, pb, tf)["sensitivity"]
    add(f"Sensitivity change, top {tf:.0%} flagged", float(sb - sa), f">= {c['sensitivity_delta_min']}", bool(sb - sa >= c["sensitivity_delta_min"]))

    def worst(labels: Any, name: str, limit: float) -> None:
        lab = np.asarray(labels)
        if len(lab) != len(yv):
            raise ValueError(f"{name}: one label per row.")
        drops = {}
        for g in pd.unique(lab):
            m = lab == g
            if _enough(yv[m], int(c["min_group_events"])):
                drops[str(g)] = _auroc(yv[m], pa[m]) - _auroc(yv[m], pb[m])
        glo, ghi = c["group_oe_range"]
        if not drops:
            add(f"Worst {name}: AUROC drop", None, f"<= {limit}", None)
            add(f"Worst {name}: observed / expected", None, f"{glo} to {ghi}", None)
            return
        g = max(drops, key=drops.get)
        add(f"Worst {name}: AUROC drop ({g})", float(drops[g]), f"<= {limit}", bool(drops[g] <= limit))
        # calibration per group. A group fails only when the 95% interval of its O/E lies wholly outside the band (log scale, standard
        # error 1/sqrt(observed events)): small groups have noisy O/E, and on real data the incumbent champion's point O/E fell outside
        # the band in a group of ~100 events (E27). The row names the group whose challenger O/E is furthest from 1 (or the worst failing
        # one) and gives the champion's O/E in that group beside it.
        oes, cis, champ = {}, {}, {}
        for gg in drops:
            m = lab.astype(str) == gg
            obs, exp_b, exp_a = float(yv[m].sum()), float(pb[m].sum()), float(pa[m].sum())
            oes[gg] = obs / exp_b if exp_b > 0 else float("inf")
            champ[gg] = obs / exp_a if exp_a > 0 else float("inf")
            half = 1.96 / np.sqrt(obs) if obs > 0 else np.inf
            cis[gg] = (oes[gg] * np.exp(-half), oes[gg] * np.exp(half)) if np.isfinite(oes[gg]) else (np.inf, np.inf)

        def dist(k: str) -> float:
            return abs(np.log(oes[k])) if np.isfinite(oes[k]) and oes[k] > 0 else np.inf

        failing = [k for k in oes if cis[k][1] < glo or cis[k][0] > ghi]
        w = max(failing or list(oes), key=dist)
        add(f"Worst {name}: observed / expected ({w}; 95% CI {cis[w][0]:.3f}-{cis[w][1]:.3f}; champion {champ[w]:.3f})", oes[w],
            f"95% CI overlaps {glo} to {ghi}", not failing)

    if sites is not None:
        worst(sites, "site", float(c["site_auroc_drop_max"]))
    for name, labels in (subgroups or {}).items():
        worst(labels, f"{name} group", float(c["subgroup_auroc_drop_max"]))
    drift_blocks = bool(c["drift_blocks"])
    drift_top: dict[str, Any] | None = None
    if reference_scores is not None:
        from omop_etl.monitoring import population_stability_index

        psi = population_stability_index(np.asarray(reference_scores, dtype=float), pb)
        add("Score drift (PSI, reference vs judged)", psi, f"<= {c['score_psi_max']}", bool(psi <= c["score_psi_max"]), drift_blocks)
    if feature_frames is not None:
        fd = feature_drift(*feature_frames)
        if len(fd):
            fdm = fd.assign(abs_missing=fd["missing_delta"].abs())
            drift_top = {"by_psi": fd.sort_values("psi", ascending=False).head(10).round(4).to_dict(orient="records"),
                         "by_missing_change": fdm.sort_values("abs_missing", ascending=False).drop(columns="abs_missing").head(10)
                         .round(4).to_dict(orient="records")}
            top = fd.sort_values("psi", ascending=False).iloc[0]
            add(f"Data drift (same for every model), worst feature PSI ({top['feature']})", float(top["psi"]), f"<= {c['feature_psi_max']}",
                bool(top["psi"] <= c["feature_psi_max"]), drift_blocks)
            top = fd.assign(a=fd["missing_delta"].abs()).sort_values("a", ascending=False).iloc[0]
            add(f"Data drift (same for every model), worst missing-share change ({top['feature']})", float(top["missing_delta"]),
                f"|x| <= {c['feature_missing_delta_max']}", bool(abs(top["missing_delta"]) <= c["feature_missing_delta_max"]), drift_blocks)
    checks = pd.DataFrame(rows)
    judged = checks.loc[checks["blocking"], "passed"].dropna()
    # 0.50.0: the paired-bootstrap differences (both bounds) and the top drifting features, for the run record (aggregate only)
    return {"passed": bool(len(judged) and judged.all()), "checks": checks, "criteria": {k: v for k, v in c.items()},
            "n": cmp_["n"], "comparison": cmp_["difference"], "drift": drift_top}


def feature_drift(reference: pd.DataFrame, current: pd.DataFrame, *, bins: int = 10) -> pd.DataFrame:
    """Per shared numeric column: PSI of the non-missing values (reference-quantile bins) and the change in missing share
    (current - reference). Aggregate only: ``feature``, ``psi``, ``missing_ref``, ``missing_cur``, ``missing_delta``."""
    from omop_etl.monitoring import population_stability_index

    out = []
    for col in [c_ for c_ in reference.columns if c_ in current.columns]:
        a = pd.to_numeric(reference[col], errors="coerce")
        b = pd.to_numeric(current[col], errors="coerce")
        if a.isna().all() and b.isna().all():
            continue
        ma, mb = float(a.isna().mean()), float(b.isna().mean())
        av, bv = a.dropna().to_numpy(float), b.dropna().to_numpy(float)
        psi = population_stability_index(av, bv, bins=bins) if len(av) and len(bv) else float("nan")
        out.append({"feature": str(col), "psi": psi, "missing_ref": ma, "missing_cur": mb, "missing_delta": mb - ma})
    return pd.DataFrame(out, columns=["feature", "psi", "missing_ref", "missing_cur", "missing_delta"])


def promote(root: str | Path, model_id: str, *, by: str, reason: str, evidence: Mapping[str, Any] | None = None,
            force: bool = False) -> dict[str, Any]:
    """Make ``model_id`` the champion. Needs ``evidence`` from :func:`check_promotion` with ``passed`` true, unless ``force=True``
    (the reason is then required and the override is logged). The first champion of an empty registry needs no evidence."""
    root = Path(root)
    with _locked(root):
        reg = load_registry(root)
        if model_id not in reg["models"]:
            raise RegistryError(f"{model_id!r} is not registered.")
        if reg["models"][model_id]["status"] == "research":
            raise RegistryError(f"{model_id!r} is a research model and is never promoted. nominate() makes it a challenger, if it qualifies.")
        if reg["models"][model_id]["status"] == "champion":
            raise RegistryError(f"{model_id!r} is already the champion.")
        first = reg.get("champion") is None
        passed = bool(evidence and evidence.get("passed"))
        if not (first or passed or force):
            raise RegistryError("promotion needs a passing check_promotion() result (or force=True with a reason).")
        if force and not reason.strip():
            raise RegistryError("force=True needs a reason.")
        _verify_one(root, model_id, reg["models"][model_id])
        old = reg.get("champion")
        if old:
            reg["models"][old]["status"] = "retired"
        reg["models"][model_id]["status"] = "champion"
        reg["champion"] = model_id
        checks = evidence.get("checks") if evidence else None
        summary = checks.to_dict(orient="records") if isinstance(checks, pd.DataFrame) else checks
        _event(reg, "promote", model_id, by, reason, previous=old, forced=bool(force and not passed and not first), evidence=summary)
        _save(root, reg)
    return reg


def rollback(root: str | Path, *, by: str, reason: str) -> dict[str, Any]:
    """Restore the champion before the current one (from the event log); the current one becomes ``retired``."""
    root = Path(root)
    with _locked(root):
        reg = load_registry(root)
        cur = reg.get("champion")
        prev = next((e.get("previous") for e in reversed(reg["events"]) if e["action"] in ("promote", "rollback") and e["model"] == cur), None)
        if not cur or not prev:
            raise RegistryError("no earlier champion to roll back to.")
        _verify_one(root, prev, reg["models"][prev])
        reg["models"][cur]["status"] = "retired"
        reg["models"][prev]["status"] = "champion"
        reg["champion"] = prev
        _event(reg, "rollback", prev, by, reason, previous=cur)
        _save(root, reg)
    return reg


def _verify_one(root: Path, model_id: str, rec: Mapping[str, Any]) -> Any:
    """The registered bundle, after checking its files against the manifest and the manifest against the registry."""
    from omop_etl.model_bundle import load_model_bundle

    d = root / rec["path"]
    b = load_model_bundle(d)
    if _file_sha(d / "manifest.json") != rec["manifest_sha256"]:
        raise RegistryError(f"{model_id}: manifest.json changed after registration.")
    return b


def load_registered(root: str | Path, model_id: str, *, tol: float = RISK_TOLERANCE) -> tuple[Any, str]:
    """``(bundle, check)`` of a registered model that is ready to score: its files are the registered ones, and it gives the risks stored at
    registration to the made-up rows (``check`` is then ``"files and risks"``). A model registered before the risks were stored, or without
    the library that runs it, is checked by its files only (``"files only"``)."""
    root = Path(root)
    rec = load_registry(root)["models"].get(model_id)
    if rec is None:
        raise RegistryError(f"{model_id!r} is not registered.")
    b = _verify_one(root, model_id, rec)
    got = _probe_scores(b)
    if not rec.get("probe_scores"):
        return b, "files only"
    diff = _risk_difference(rec["probe_scores"], got)
    if not diff <= tol:
        raise RegistryError(f"{model_id}: the files are the registered ones, but risks of made-up rows differ by up to {diff:.3g} (limit {tol:g}).")
    return b, "files and risks"


def verify(root: str | Path) -> pd.DataFrame:
    """Re-check every registered bundle: its files, and the risks of made-up rows where they were stored and the model can run here. One row per
    model: ok / error, and what was checked."""
    root = Path(root)
    reg = load_registry(root)
    rows = []
    for k, rec in reg["models"].items():
        row = {"model": k, "status": rec["status"], "ok": True, "error": "", "check": "files only"}
        try:
            _verify_one(root, k, rec)
            try:
                row["check"] = load_registered(root, k)[1]
            except ImportError as exc:  # the files are right; this machine lacks the library that runs the model
                row["error"] = f"not run here: {exc}"
        except Exception as exc:  # noqa: BLE001 - report every model
            row.update(ok=False, error=str(exc), check="failed")
        rows.append(row)
    return pd.DataFrame(rows, columns=["model", "status", "ok", "error", "check"])
