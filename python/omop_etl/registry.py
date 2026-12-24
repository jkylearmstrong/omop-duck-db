"""Champion-challenger model registry (deep-model plan, work item 3).

A registry is a private directory::

    registry.json            models {id: status, bundle path, manifest hash, registered, evaluation}, champion id, event log
    models/<id>/             a copy of each registered bundle (see :mod:`omop_etl.model_bundle`)

* :func:`register` copies a bundle in (it must load and verify), as a ``challenger``, with an optional evaluation record.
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

Every change appends to the event log (who, when, what, why). Thresholds are the study team's to set: pass ``criteria=``.
Bundles are fitted on patient data, so keep the registry private; ``registry.json`` itself holds no row-level value.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import re
import shutil
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np
import pandas as pd

__all__ = ["DEFAULT_CRITERIA", "RegistryError", "register", "list_models", "champion", "check_promotion", "feature_drift", "promote", "rollback",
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

_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class RegistryError(RuntimeError):
    """A registry operation that would leave it inconsistent (unknown id, failed gate, tampered bundle)."""


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")


def _file_sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def load_registry(root: str | Path) -> dict[str, Any]:
    p = Path(root) / "registry.json"
    if not p.exists():
        return {"schema": 1, "champion": None, "models": {}, "events": []}
    return json.loads(p.read_text(encoding="utf-8"))


def _save(root: Path, reg: Mapping[str, Any]) -> None:
    root.mkdir(parents=True, exist_ok=True)
    tmp = root / "registry.json.tmp"
    tmp.write_text(json.dumps(reg, indent=1, default=str), encoding="utf-8")
    tmp.replace(root / "registry.json")


def _event(reg: dict[str, Any], action: str, model_id: str | None, by: str, reason: str, **extra: Any) -> None:
    reg["events"].append({"at": _now(), "action": action, "model": model_id, "by": by, "reason": reason, **extra})


def register(root: str | Path, bundle_dir: str | Path, *, model_id: str, by: str, reason: str = "",
             evaluation: Mapping[str, Any] | str | Path | None = None) -> dict[str, Any]:
    """Copy ``bundle_dir`` into the registry as challenger ``model_id``. The bundle must load with its hashes verified."""
    from omop_etl.model_bundle import load_model_bundle

    root = Path(root)
    if not _ID.match(model_id):
        raise ValueError("model_id: letters, digits, '.', '_' or '-', at most 64 characters.")
    reg = load_registry(root)
    if model_id in reg["models"]:
        raise RegistryError(f"{model_id!r} is already registered.")
    load_model_bundle(bundle_dir)  # raises BundleIntegrityError on a tampered or incomplete bundle
    dest = root / "models" / model_id
    if dest.exists():
        raise RegistryError(f"{dest} exists but is not in registry.json: clean it up first.")
    shutil.copytree(bundle_dir, dest)
    ev = json.loads(Path(evaluation).read_text(encoding="utf-8")) if isinstance(evaluation, (str, Path)) else (dict(evaluation) if evaluation else None)
    manifest = json.loads((dest / "manifest.json").read_text(encoding="utf-8"))
    reg["models"][model_id] = {"status": "challenger", "path": f"models/{model_id}", "manifest_sha256": _file_sha(dest / "manifest.json"),
                               "name": manifest.get("name"), "version": manifest.get("version"),
                               "feature_spec_sha256": manifest.get("feature_spec_sha256"), "registered": _now(), "evaluation": ev}
    _event(reg, "register", model_id, by, reason)
    _save(root, reg)
    return reg["models"][model_id]


def _probe_scores(bundle: Any, rows: int = 64) -> list[float] | None:
    """Risks of made-up rows (each feature's fill value plus noise; some values missing when the bundle takes missing values). No patient
    row is used. ``None`` for a bundle that also needs stay tokens."""
    if bundle.needs_tokens:
        return None
    fill = np.array([float(f.get("impute") or 0.0) for f in bundle.feature_spec["features"]])
    rng = np.random.default_rng(0)
    X = fill + (4.0 * rng.random((rows, len(fill))) - 2.0) * np.maximum(1.0, np.abs(fill))
    if bundle.feature_spec.get("missing") == "native":
        X[rng.random(X.shape) < 0.2] = np.nan
    return [round(float(v), 9) for v in bundle.predict_proba(X)]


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


def verify_copy(bundle_dir: str | Path, expected: Mapping[str, Any] | str | Path, *, tol: float = 1e-5) -> dict[str, Any]:
    """Check that ``bundle_dir`` is the bundle ``expected`` describes and gives the same risks on this machine; :class:`RegistryError` if not.

    ``expected`` is a :func:`bundle_fingerprint` (a dict or its JSON file), or the manifest's SHA-256 (at least 12 characters), which checks
    the files only. Returns this machine's fingerprint with ``"check"``: ``"files and risks"`` or ``"files only"`` (a bare hash, or a bundle
    that needs stay tokens), and ``"max_abs_diff"`` of the made-up rows' risks."""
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
    diff = float(np.max(np.abs(np.asarray(ref) - np.asarray(got["probe_scores"]))))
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


def list_models(root: str | Path) -> pd.DataFrame:
    reg = load_registry(root)
    rows = [{"model": k, "status": v["status"], "name": v.get("name"), "version": v.get("version"), "registered": v.get("registered")}
            for k, v in reg["models"].items()]
    return pd.DataFrame(rows, columns=["model", "status", "name", "version", "registered"])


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
    reg = load_registry(root)
    if model_id not in reg["models"]:
        raise RegistryError(f"{model_id!r} is not registered.")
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


def _verify_one(root: Path, model_id: str, rec: Mapping[str, Any]) -> None:
    from omop_etl.model_bundle import load_model_bundle

    d = root / rec["path"]
    load_model_bundle(d)
    if _file_sha(d / "manifest.json") != rec["manifest_sha256"]:
        raise RegistryError(f"{model_id}: manifest.json changed after registration.")


def verify(root: str | Path) -> pd.DataFrame:
    """Re-check every registered bundle (hashes, manifest unchanged). One row per model: ok / error."""
    root = Path(root)
    reg = load_registry(root)
    rows = []
    for k, rec in reg["models"].items():
        try:
            _verify_one(root, k, rec)
            rows.append({"model": k, "status": rec["status"], "ok": True, "error": ""})
        except Exception as exc:  # noqa: BLE001 - report every model
            rows.append({"model": k, "status": rec["status"], "ok": False, "error": str(exc)})
    return pd.DataFrame(rows, columns=["model", "status", "ok", "error"])
