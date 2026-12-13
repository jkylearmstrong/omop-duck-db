"""The deep-model comparison report (0.50.0; spec ``testing/deep-model-report-spec.md``, decisions C1-C8).

**Not part of the manuscript.** The manuscript covers the shallow models only. This report compares the experimental models (networks,
blends, stronger tree controls, models with extra inputs) on the temporal hold-out, from the aggregate run records alone:

* :func:`collect_results` reads ``<name>_report.json`` files written by ``scripts/run_challenger.py`` and the two blend export
  scripts (schema 2 since 0.50.0; schema 1 records load too, with the missing columns marked as inferred), plus ``<arch>_tune.json``,
  ``pairwise.json`` and ``<name>_attribution.json`` next to them, into one **results ledger** (one row per model and run).
  :func:`load_ledger_csv` loads the hand-built ``heldout_metrics_all.csv`` layout of 2026-12-09 as a ledger.
* :func:`registry_summary` lists the registered models (status, dates, components, inputs at scoring, bundle size, risk tiers).
* :func:`comparison_facts` writes the numbers the text quotes (``deep_report_facts.json``).
* :func:`render_model_comparison_report` writes ``DeepReport_<label>.md`` / ``.html``, ``tables/`` (D1-D13, A1, A2),
  ``figures/`` (F1-F9), ``deep_report_facts_<label>.json`` and ``deep_report_manifest_<label>.json``.

Privacy rules the renderer enforces (spec section 2): aggregate values only (a table with an identifier column or too many rows is
refused); no site letter beside a site-level value (site results are a range or "worst site"; any ``Site X`` left in the output is a
failure); counts under ``min_cell`` are shown as ``<min_cell``; subgroups under ``min_group_events`` are not shown (the run records
already leave them out); and, with ``site_names``, the output must pass :func:`omop_etl.run_privacy.scan_files`. The report is built
in a staging folder and copied to ``out_dir`` only when every check passes; otherwise :class:`omop_etl.study_run.RunPrivacyError` is
raised and nothing is written.
"""
from __future__ import annotations

import base64
import datetime as _dt
import hashlib
import html
import json
import math
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import numpy as np
import pandas as pd

from omop_etl.manuscript_report import _check_aggregate, _md_table, _suppress_small
from omop_etl.run_record import FAMILIES, INPUT_SETS, model_family

__all__ = ["LEDGER_COLUMNS", "BANNER", "collect_results", "load_ledger_csv", "merge_ledgers", "registry_summary", "comparison_facts", "check_findings",
           "scrub_site_labels", "render_model_comparison_report"]

LEDGER_COLUMNS = ["run", "model_id", "family", "arch", "inputs", "feature_set_hash", "n_features", "seeds", "tuned", "platform", "n_heldout",
                  "event_rate", "auroc", "auroc_lo95", "auroc_hi95", "auprc", "brier", "slope", "intercept", "oe", "ece", "sens_top10",
                  "ppv_top10", "champion_id", "champion_auroc", "auroc_delta", "auroc_delta_lo95", "auroc_delta_hi95", "gate_passed",
                  "failing_checks", "registry_status", "fit_seconds", "score_seconds", "inferred"]

BANNER = ("NOT PART OF THE MANUSCRIPT. The manuscript covers the shallow models only. This is an internal comparison of experimental "
          "models on the temporal hold-out; nothing here goes into the manuscript unless the study lead says so. Aggregate results only.")

FAMILY_LABELS = {"manuscript": "Manuscript models (refitted pre-cutoff)", "trees": "Gradient-boosted trees (shallow controls)",
                 "trees_extra_inputs": "Trees with extra inputs", "deep_tabular": "Networks, manuscript features",
                 "deep_extra_inputs": "Networks with extra inputs", "blend": "Blends", "stacker": "Stackers", "other": "Other"}

#: categorical slots in fixed order (one per family; markers add a second encoding)
_COLORS = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"]
_MARKERS = ["o", "s", "D", "^", "v", "P", "X", "*"]
_INK, _INK2, _GRID = "#191919", "#666666", "#e6e6e6"

_SITE_TOKEN = re.compile(r"\bSite\s+[A-Z]\b")


# ---------------------------------------------------------------------------------------------------------------------
# privacy helpers
# ---------------------------------------------------------------------------------------------------------------------
def scrub_site_labels(text: Any) -> Any:
    """Takes the site label out of a gate check name (decision C3): ``Worst site: AUROC drop (Site C)`` becomes ``Worst site: AUROC
    drop``; ``Worst site: observed / expected (Site C; 95% CI ...)`` keeps the interval and drops the label. Any other ``Site X`` token
    becomes ``a site``."""
    if not isinstance(text, str):
        return text
    m = re.match(r"^(Worst site:[^()]*?)\s*\(([^;()]*)((?:;[^()]*)?)\)\s*$", text)
    if m:
        rest = m.group(3).lstrip("; ").strip()
        text = f"{m.group(1).rstrip()}" + (f" ({rest})" if rest else "")
    return _SITE_TOKEN.sub("a site", text)


def _generic_check(name: str) -> str:
    """A gate check name without the group it fell on (for the criteria table D2)."""
    return re.sub(r"\s*\([^()]*\)\s*$", "", str(name)).strip()


def _round_count(v: Any, min_cell: int, base: int = 5) -> Any:
    """A count rounded to ``base``; magnitudes under ``min_cell`` shown as ``<min_cell``."""
    if v is None or (isinstance(v, float) and not math.isfinite(v)):
        return None
    v = int(v)
    if abs(v) < min_cell:
        return f"<{min_cell}" if v >= 0 else f"-<{min_cell}"
    return int(base * round(v / base))


# ---------------------------------------------------------------------------------------------------------------------
# reading the run records
# ---------------------------------------------------------------------------------------------------------------------
def _arch_key(rec: Mapping[str, Any]) -> str:
    h = rec.get("heldout", {})
    arch = rec.get("arch")
    if arch in h:
        return arch
    return next((k for k in h if k != "champion"), arch)


def _gate_value(gate: Sequence[Mapping[str, Any]], prefix: str) -> Any:
    return next((g.get("value") for g in gate or [] if str(g.get("check", "")).startswith(prefix)), None)


def _num(x: Any) -> float | None:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _ledger_row(rec: Mapping[str, Any], run: str, *, tuned_hint: bool = False) -> dict[str, Any]:
    key = _arch_key(rec)
    h = rec.get("heldout", {}).get(key, {})
    ch = rec.get("heldout", {}).get("champion", {})
    prov = rec.get("provenance") or {}
    inferred = []
    inputs = rec.get("inputs")
    if not inputs:
        extra = prov.get("extra_features") or []
        inputs = ["manuscript features"] + (["extra inputs (not recorded)"] if extra else [])
        if str(rec.get("arch", "")).lower() in ("seq", "fused") or "seq" in str(key):
            inputs.append("intra-stay tokens")
        if str(rec.get("arch", "")).lower() in ("sard",):
            inputs.append("prior-visit history")
        inferred.append("inputs")
    family = rec.get("family")
    if not family:
        family = model_family(str(key), inputs)
        inferred.append("family")
    tuned = rec.get("tuned")
    if tuned is None:
        tuned = bool(tuned_hint)
        inferred.append("tuned")
    plat = rec.get("platform")
    if plat:
        platform = f"{plat.get('device') or 'cpu'} ({plat.get('system', '')} {plat.get('machine', '')})".strip()
    else:
        platform = None
        inferred.append("platform")
    comp = {c.get("metric"): c for c in rec.get("comparison") or []}
    ac = comp.get("auroc", {})
    ci = (rec.get("auroc_ci") or {}).get("model") or {}
    if not ci:
        inferred.append("auroc_ci")
    delta = _num(ac.get("delta"))
    if delta is None and _num(h.get("auroc")) is not None and _num(ch.get("auroc")) is not None:
        delta = float(h["auroc"]) - float(ch["auroc"])
    gate = rec.get("gate") or []
    failing = [scrub_site_labels(_generic_check(g["check"]) if str(g.get("check", "")).startswith("Worst site") else g["check"])
               for g in gate if g.get("passed") is False and g.get("blocking", True)]
    seeds = rec.get("seeds")
    return {
        "run": run, "model_id": f"{run}/{key}", "family": family, "arch": key, "inputs": "; ".join(inputs),
        "feature_set_hash": str(prov.get("full_feature_spec_sha256") or prov.get("feature_spec_sha256") or "")[:12] or None,
        "n_features": prov.get("n_features"), "seeds": " ".join(str(s) for s in seeds) if isinstance(seeds, list) else seeds,
        "tuned": bool(tuned), "platform": platform, "n_heldout": h.get("n") or rec.get("n_heldout"), "event_rate": h.get("event_rate"),
        "auroc": _num(h.get("auroc")), "auroc_lo95": _num(ci.get("lo")), "auroc_hi95": _num(ci.get("hi")), "auprc": _num(h.get("auprc")),
        "brier": _num(h.get("brier")), "slope": _num(h.get("slope")), "intercept": _num(h.get("intercept")), "oe": _num(h.get("oe_ratio")),
        "ece": _num(_gate_value(gate, "Expected calibration error")), "sens_top10": _num(h.get("sensitivity_top10")),
        "ppv_top10": _num(h.get("ppv_top10")), "champion_id": None, "champion_auroc": _num(ch.get("auroc")), "auroc_delta": delta,
        "auroc_delta_lo95": _num(ac.get("delta_lo")) if ac else _num(_gate_value(gate, "AUROC gain, lower 95% bound")),
        "auroc_delta_hi95": _num(ac.get("delta_hi")), "gate_passed": rec.get("gate_passed"), "failing_checks": "; ".join(failing),
        "registry_status": None, "fit_seconds": _num(rec.get("fit_seconds", rec.get("seconds"))) or None,
        "score_seconds": _num(rec.get("score_seconds_per_1000")), "inferred": ", ".join(inferred),
    }


def _iter_inputs(paths: Iterable[str | Path] | str | Path) -> list[tuple[str, Path]]:
    if isinstance(paths, (str, Path)):
        paths = [paths]
    out = []
    for p in paths:
        s = str(p)
        run, path = (s.split("=", 1) if "=" in s and not Path(s).exists() else (None, s))
        path = Path(path)
        out.append((run or (path.name if path.is_dir() else path.parent.name), path))
    return out


def _cutoff_text(c: Any) -> str:
    """One cutoff as itself; records that disagree are named, not hidden behind the first record's value."""
    if isinstance(c, (list, tuple)):
        return "different cutoffs in the run records (" + ", ".join(str(x) for x in c) + ")"
    return str(c)


def merge_ledgers(parts: Sequence[pd.DataFrame]) -> pd.DataFrame:
    """Concatenate ledgers and merge their ``attrs`` (records, tune, attribution by key; pairwise rows appended), so a
    ledger CSV given with run records loses nothing whichever comes first (item 28)."""
    parts = list(parts)
    if not parts:
        raise ValueError("no ledger to merge")
    out = parts[0].copy() if len(parts) == 1 else pd.concat(parts, ignore_index=True)
    attrs: dict[str, Any] = {"records": {}, "tune": {}, "pairwise": [], "attribution": {}}
    for p_ in parts:
        for k, v in (p_.attrs or {}).items():
            if isinstance(v, Mapping):
                attrs.setdefault(k, {}).update(v)
            elif isinstance(v, list):
                attrs.setdefault(k, []).extend(v)
            elif v is not None:
                attrs[k] = v
    out.attrs = attrs
    return out


def collect_results(paths: Iterable[str | Path] | str | Path, *, champion_id: str = "champion v1") -> pd.DataFrame:
    """The results ledger from run-record folders or files. Each entry is a folder (its ``*_report.json`` files are read, not its
    subfolders), a single report file, or ``RUN=path`` to name the run (default: the folder's name). ``<arch>_tune.json``,
    ``pairwise.json`` and ``<name>_attribution.json`` in the same folders are kept in ``ledger.attrs`` for the report
    (``records``, ``tune``, ``pairwise``, ``attribution``). Row-level files (``*_heldout_scores.parquet``) are never opened."""
    rows, records, tune, pairwise, attribution = [], {}, {}, [], {}
    for run, path in _iter_inputs(paths):
        if path.suffix.lower() in (".parquet", ".csv", ".feather"):
            raise ValueError(f"{path.name}: the report reads aggregate run records (<name>_report.json) only, never row-level files.")
        files = sorted(path.glob("*_report.json")) if path.is_dir() else [path]
        folder = path if path.is_dir() else path.parent
        tunes = {f.name[: -len("_tune.json")]: json.loads(f.read_text(encoding="utf-8")) for f in sorted(folder.glob("*_tune.json"))}
        for arch, t in tunes.items():
            tune[f"{run}/{arch}"] = t
        pw = folder / "pairwise.json"
        if pw.is_file():
            pairwise += [{**p_, "a": f"{run}/{p_['a']}", "b": f"{run}/{p_['b']}"} for p_ in json.loads(pw.read_text(encoding="utf-8")).get("pairs", [])]
        for f in files:
            rec = json.loads(f.read_text(encoding="utf-8"))
            if "heldout" not in rec:
                continue
            row = _ledger_row(rec, run, tuned_hint=_arch_key(rec) in tunes)
            row["champion_id"] = champion_id
            rows.append(row)
            records[row["model_id"]] = rec
            if rec.get("attribution"):
                af = folder / str(rec["attribution"])
                if af.is_file():
                    attribution[row["model_id"]] = json.loads(af.read_text(encoding="utf-8"))
    ledger = pd.DataFrame(rows, columns=LEDGER_COLUMNS)
    ledger.attrs.update({"records": records, "tune": tune, "pairwise": pairwise, "attribution": attribution})
    return ledger


def load_ledger_csv(path: str | Path, *, champion_id: str = "champion v1") -> pd.DataFrame:
    """A ledger from the hand-built 2026-12-09 table (columns ``run, model, seeds, tuned, extra_inputs, n_heldout, auroc, auprc, brier,
    slope, intercept, oe, sens_top10, ppv_top10, champion_auroc, auroc_delta, auroc_delta_lo95, gate_passed, failing_checks``), or a
    ledger CSV written by this module. Family and inputs of the hand-built table are inferred and marked so."""
    t = pd.read_csv(path)
    if "model_id" in t.columns:
        return t.reindex(columns=LEDGER_COLUMNS)
    rows = []
    for r in t.to_dict(orient="records"):
        arch = re.sub(r"\s*\[.*\]\s*$", "", str(r["model"])).strip()
        extra = str(r.get("extra_inputs") or "none").strip()
        inputs = ["manuscript features"] + ([] if extra.lower() in ("none", "nan", "") else [extra])
        if arch in ("seq", "fused") or arch.endswith("_seq"):
            inputs.append("intra-stay tokens")
        if arch in ("sard",) or arch.endswith("_sard"):
            inputs.append("prior-visit history")
        failing = [scrub_site_labels(x.strip()) for x in str(r.get("failing_checks") or "").split(";") if x.strip() and x.strip() != "nan"]
        gp = r.get("gate_passed")
        rows.append({"run": str(r["run"]), "model_id": f"{r['run']}/{r['model']}", "family": model_family(arch, inputs), "arch": arch,
                     "inputs": "; ".join(dict.fromkeys(inputs)), "seeds": str(r.get("seeds")), "tuned": str(r.get("tuned")).lower() in ("yes", "true", "1"),
                     "n_heldout": r.get("n_heldout"), "auroc": _num(r.get("auroc")), "auprc": _num(r.get("auprc")), "brier": _num(r.get("brier")),
                     "slope": _num(r.get("slope")), "intercept": _num(r.get("intercept")), "oe": _num(r.get("oe")),
                     "sens_top10": _num(r.get("sens_top10")), "ppv_top10": _num(r.get("ppv_top10")), "champion_id": champion_id,
                     "champion_auroc": _num(r.get("champion_auroc")), "auroc_delta": _num(r.get("auroc_delta")),
                     "auroc_delta_lo95": _num(r.get("auroc_delta_lo95")),
                     "gate_passed": (str(gp).lower() == "true") if gp is not None and str(gp) != "nan" else None,
                     "failing_checks": "; ".join(failing), "inferred": "family, inputs, platform, auroc_ci, auroc_delta_hi95"})
    ledger = pd.DataFrame(rows, columns=LEDGER_COLUMNS)
    ledger.attrs.update({"records": {}, "tune": {}, "pairwise": [], "attribution": {}})
    return ledger


# ---------------------------------------------------------------------------------------------------------------------
# registry
# ---------------------------------------------------------------------------------------------------------------------
def registry_summary(root: str | Path) -> pd.DataFrame:
    """One row per registered model: ``registry_id, status, registered, promoted, name, version, components, inputs_at_scoring,
    n_features, bundle_mb, risk_tiers``. Reads ``registry.json`` and each bundle's ``blend.json`` / ``feature_spec.json`` as text;
    no model is loaded."""
    from omop_etl.registry import load_registry

    root = Path(root)
    reg = load_registry(root)
    promoted = {}
    for e in reg.get("events", []):
        if e.get("action") == "promote":
            promoted[e.get("model")] = str(e.get("at", ""))[:10]
    rows = []
    for mid, m in reg.get("models", {}).items():
        d = root / str(m.get("path", f"models/{mid}"))
        blend = json.loads((d / "blend.json").read_text(encoding="utf-8")) if (d / "blend.json").is_file() else {}
        spec = json.loads((d / "feature_spec.json").read_text(encoding="utf-8")) if (d / "feature_spec.json").is_file() else {}
        comps = blend.get("components", [])
        ins = ["manuscript features"] + (["intra-stay tokens"] if any(c.get("input") == "dense_tokens" for c in comps) else [])
        names = [f.get("name", "") for f in spec.get("features", [])]
        if any(str(n).startswith("proc_grp_") for n in names):
            ins.append("procedure groups")
        size = sum(f.stat().st_size for f in d.rglob("*") if f.is_file()) if d.is_dir() else None
        tiers = blend.get("risk_tiers") or []
        rows.append({"registry_id": mid, "status": m.get("status"), "registered": str(m.get("registered", ""))[:10], "promoted": promoted.get(mid),
                     "name": m.get("name"), "version": m.get("version"),
                     "components": ", ".join(f"{c.get('name', c.get('file'))} ({c.get('kind')}, w {float(c.get('weight', 1)):.2g})" for c in comps),
                     "inputs_at_scoring": "; ".join(ins), "n_features": len(names) or None,
                     "bundle_mb": round(size / 2**20, 1) if size is not None else None,
                     "risk_tiers": ", ".join(f"{t.get('name')} >= {float(t.get('min')):.3f}" for t in tiers if t.get("min") is not None)})
    out = pd.DataFrame(rows, columns=["registry_id", "status", "registered", "promoted", "name", "version", "components", "inputs_at_scoring",
                                      "n_features", "bundle_mb", "risk_tiers"])
    out.attrs["champion"] = reg.get("champion")
    return out


# ---------------------------------------------------------------------------------------------------------------------
# facts and text
# ---------------------------------------------------------------------------------------------------------------------
def _r3(x: Any) -> Any:
    return None if _num(x) is None else round(float(x), 3)


def _apply_registry(ledger: pd.DataFrame, registry: pd.DataFrame | None, ids: Mapping[str, str]) -> pd.DataFrame:
    led = ledger.copy()
    led.attrs = ledger.attrs
    if registry is not None and len(registry):
        status = dict(zip(registry["registry_id"], registry["status"]))
        led["registry_status"] = led["model_id"].map(lambda m: status.get(ids.get(m)) if ids.get(m) else None)
    return led


def comparison_facts(ledger: pd.DataFrame, *, config: Mapping[str, Any] | None = None, registry: pd.DataFrame | None = None,
                     package_version: str | None = None, generated: str | None = None) -> dict[str, Any]:
    """The numbers the report's text quotes (spec section 4, facts file). Aggregate only."""
    from omop_etl import __version__

    cfg = dict(config or {})
    led = ledger
    passing = led[led["gate_passed"] == True]  # noqa: E712
    best = passing.sort_values("auroc", ascending=False).iloc[0] if len(passing) else None
    recs = ledger.attrs.get("records", {})

    def _one_or_all(values):  # the value every record agrees on, else the sorted distinct values (never the first record's)
        vals = sorted({str(v) for v in values if v is not None and str(v) not in ("", "nan")})
        return None if not vals else vals[0] if len(vals) == 1 else vals
    cutoffs = _one_or_all([r.get("cutoff") or (r.get("provenance") or {}).get("cutoff") for r in recs.values()])
    n_trains = _one_or_all([r.get("n_train") for r in recs.values()])
    if isinstance(n_trains, str):
        n_trains = int(float(n_trains))
    elif isinstance(n_trains, list):
        n_trains = sorted(int(float(x)) for x in n_trains)
    n_heldout = sorted({int(x) for x in led["n_heldout"].dropna()})
    by_family = {}
    for fam, g in led.groupby("family"):
        b = g.sort_values("auroc", ascending=False).iloc[0]
        by_family[fam] = {"model_id": b["model_id"], "auroc": _r3(b["auroc"]), "auroc_delta": _r3(b["auroc_delta"]),
                          "auroc_delta_lo95": _r3(b["auroc_delta_lo95"]), "auroc_delta_hi95": _r3(b["auroc_delta_hi95"]),
                          "gate_passed": None if pd.isna(b["gate_passed"]) else bool(b["gate_passed"])}
    primaries = [m for m in cfg.get("primary_comparisons", []) if m in set(led["model_id"])]
    facts = {
        "banner": BANNER, "generated": generated or _dt.date.today().isoformat(), "package_version": package_version or __version__,
        "label": cfg.get("label"), "primary_comparisons": primaries, "n_exploratory": int(len(led) - len(primaries)),
        "cutoff": cutoffs if cutoffs is not None else cfg.get("cutoff"),
        "n_train": n_trains, "n_heldout": n_heldout[0] if len(n_heldout) == 1 else n_heldout,
        "heldout_event_rate": _r3(led["event_rate"].dropna().iloc[0]) if led["event_rate"].notna().any() else None,
        "champion_id": cfg.get("champion_id", "champion v1"),
        "champion_auroc": _r3(led["champion_auroc"].dropna().median()) if led["champion_auroc"].notna().any() else None,
        "n_models": int(len(led)), "n_passed": int(len(passing)),
        "best_passing": None if best is None else {"model_id": best["model_id"], "auroc": _r3(best["auroc"]), "auroc_delta": _r3(best["auroc_delta"]),
                                                   "auroc_delta_lo95": _r3(best["auroc_delta_lo95"]), "auroc_delta_hi95": _r3(best["auroc_delta_hi95"])},
        "best_alone_by_family": by_family,
        "registered": [] if registry is None else registry[["registry_id", "status"]].to_dict(orient="records"),
        "ceiling_range": [_r3(passing["auroc"].min()), _r3(passing["auroc"].max())] if len(passing) else None,
        "inferred_columns": sorted({c.strip() for v in led["inferred"].dropna() for c in str(v).split(",") if c.strip()}),
    }
    return facts


def _fact_numbers(obj: Any) -> set[str]:
    out: set[str] = set()
    if isinstance(obj, Mapping):
        for v in obj.values():
            out |= _fact_numbers(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            out |= _fact_numbers(v)
    elif isinstance(obj, bool) or obj is None:
        pass
    elif isinstance(obj, (int, float)):
        v = float(obj)
        for fmt in ("{:.3f}", "{:.2f}", "{:.1f}", "{:,.0f}", "{:.0f}", "{:.1%}", "{:.0%}"):
            out.add(fmt.format(v).rstrip("%"))
        out.add(str(obj))
    return out


def check_findings(findings: Sequence[str], facts: Mapping[str, Any]) -> list[str]:
    """Numbers quoted in the person-written findings (T3) that are not in the facts file (like ``check_manuscript_text.py`` does for
    the manuscript). Returns the unmatched numbers; an empty list means every number is backed."""
    known = _fact_numbers(facts)
    bad = []
    for text in findings:
        for n in re.findall(r"(?<![\w.])-?\d[\d,]*\.?\d*%?", str(text)):
            core = n.rstrip("%").rstrip(".")
            if core in known or core.replace(",", "") in {k.replace(",", "") for k in known}:
                continue
            bad.append(n)
    return bad


def _summary_sentences(f: Mapping[str, Any]) -> list[str]:
    s = []
    nh = f.get("n_heldout")
    if isinstance(nh, int):
        rate = f" and a 30-day readmission rate of {100 * f['heldout_event_rate']:.1f}%" if f.get("heldout_event_rate") is not None else ""
        s.append(f"The temporal hold-out (stays admitted on or after {_cutoff_text(f.get('cutoff'))}) has {nh:,} stays{rate}.")
    elif nh:
        s.append(f"The records do not share one hold-out size ({', '.join(f'{x:,}' for x in nh)}): read the comparisons with care.")
    if f.get("champion_auroc") is not None:
        s.append(f"The comparator, {f['champion_id']}, has a held-out AUROC of {f['champion_auroc']:.3f}.")
    s.append(f"{f['n_models']} models were compared; {f['n_passed']} passed the promotion gate.")
    b = f.get("best_passing")
    if b:
        ci = (f" (95% CI {b['auroc_delta_lo95']:.3f} to {b['auroc_delta_hi95']:.3f})" if b.get("auroc_delta_lo95") is not None
              and b.get("auroc_delta_hi95") is not None else "")
        s.append(f"The best passing model, {b['model_id']}, has an AUROC of {b['auroc']:.3f}, a gain of {b['auroc_delta']:.3f}{ci} over the comparator.")
    if f.get("primary_comparisons"):
        s.append(f"Primary comparisons named in advance: {', '.join(f['primary_comparisons'])}; the other {f['n_exploratory']} are exploratory.")
    else:
        s.append(f"No primary comparison was named in advance: all {f['n_models']} comparisons are exploratory.")
    return s


# ---------------------------------------------------------------------------------------------------------------------
# tables
# ---------------------------------------------------------------------------------------------------------------------
def _ci(v: Any, lo: Any, hi: Any, d: int = 3) -> str:
    if _num(v) is None:
        return ""
    if _num(lo) is None and _num(hi) is None:
        return f"{float(v):.{d}f}"
    lo_s = f"{float(lo):.{d}f}" if _num(lo) is not None else "?"
    hi_s = f"{float(hi):.{d}f}" if _num(hi) is not None else "?"
    return f"{float(v):.{d}f} ({lo_s} to {hi_s})"


def _f(v: Any, d: int = 3) -> str:
    return "" if _num(v) is None else f"{float(v):.{d}f}"


def _family_order(led: pd.DataFrame) -> pd.DataFrame:
    order = {f: i for i, f in enumerate(FAMILIES)}
    return led.assign(_o=led["family"].map(lambda x: order.get(x, 99))).sort_values(["_o", "auroc"], ascending=[True, False]).drop(columns="_o")


def _labelled_inputs(inputs: str) -> str:
    extra = [i.strip() for i in str(inputs or "").split(";") if i.strip() and i.strip() != "manuscript features"]
    return "manuscript features" + ("" if not extra else " + " + ", ".join(extra))


def _leaderboard(led: pd.DataFrame, *, primaries: Sequence[str], newest: str | None) -> pd.DataFrame:
    newest_auc = None
    if newest is not None and newest in set(led["model_id"]):
        newest_auc = float(led.loc[led["model_id"] == newest, "auroc"].iloc[0])
    rows = []
    for r in _family_order(led).to_dict(orient="records"):
        rows.append({"Model": r["model_id"], "Family": FAMILY_LABELS.get(r["family"], r["family"]), "Inputs": _labelled_inputs(r["inputs"]),
                     "AUROC (95% CI)": _ci(r["auroc"], r["auroc_lo95"], r["auroc_hi95"]), "AUPRC": _f(r["auprc"]), "Brier": _f(r["brier"]),
                     "Slope": _f(r["slope"], 2), "O/E": _f(r["oe"], 2), "ECE": _f(r["ece"]), "Sens top 10%": _f(r["sens_top10"]),
                     "PPV top 10%": _f(r["ppv_top10"]),
                     "AUROC gain vs comparator (95% CI)": _ci(r["auroc_delta"], r["auroc_delta_lo95"], r["auroc_delta_hi95"]),
                     **({f"AUROC vs {newest} (point)": _f(None if newest_auc is None or _num(r["auroc"]) is None else r["auroc"] - newest_auc)}
                        if newest else {}),
                     "Gate": {True: "pass", False: "fail"}.get(r["gate_passed"], "not judged"), "Failing checks": r["failing_checks"] or "",
                     "Comparison": "primary" if r["model_id"] in primaries else "exploratory"})
    return pd.DataFrame(rows)


def _criteria_table(recs: Mapping[str, Mapping[str, Any]]) -> pd.DataFrame:
    rec = next((r for r in recs.values() if r.get("gate")), None)
    if rec is None:
        return pd.DataFrame(columns=["Criterion", "Threshold", "Blocking"])
    seen, rows = set(), []
    for g in rec["gate"]:
        name = scrub_site_labels(_generic_check(g["check"]))
        if name in seen:
            continue
        seen.add(name)
        rows.append({"Criterion": name, "Threshold": g.get("threshold"), "Blocking": "yes" if g.get("blocking", True) else "reported only"})
    c = rec.get("criteria") or {}
    rows.append({"Criterion": "Groups judged only with at least this many events and non-events", "Threshold": c.get("min_group_events"),
                 "Blocking": "-"})
    rows.append({"Criterion": "Bootstrap draws (paired)", "Threshold": c.get("n_boot"), "Blocking": "-"})
    return pd.DataFrame(rows)


def _gate_detail(led: pd.DataFrame, recs: Mapping[str, Mapping[str, Any]], show: Sequence[str]) -> pd.DataFrame:
    rows = []
    for mid in show:
        for g in (recs.get(mid) or {}).get("gate", []):
            rows.append({"Model": mid, "Check": scrub_site_labels(g["check"]), "Value": _f(g.get("value"), 4), "Threshold": g.get("threshold"),
                         "Pass": {True: "yes", False: "no"}.get(g.get("passed"), "not judged"), "Blocking": "yes" if g.get("blocking", True) else "no"})
    return pd.DataFrame(rows, columns=["Model", "Check", "Value", "Threshold", "Pass", "Blocking"])


def _pairs_table(led: pd.DataFrame, pairs_cfg: Sequence[Mapping[str, Any]], pairwise: Sequence[Mapping[str, Any]]) -> pd.DataFrame:
    auc = dict(zip(led["model_id"], led["auroc"]))
    rows = []
    for p in pairs_cfg:
        a, b = p.get("a"), p.get("b")
        rec = next((x for x in pairwise if x["a"] == a and x["b"] == b), None)
        sign = 1
        if rec is None:
            rec = next((x for x in pairwise if x["a"] == b and x["b"] == a), None)
            sign = -1
        if rec is not None:
            d, lo, hi = sign * rec["delta"], (sign * rec["delta_lo"] if sign == 1 else -rec["delta_hi"]), (sign * rec["delta_hi"] if sign == 1 else -rec["delta_lo"])
            rule = "keep" if lo > 0 else "drop"
            gain = _ci(d, lo, hi)
        else:
            d = None if a not in auc or b not in auc or _num(auc[a]) is None or _num(auc[b]) is None else auc[b] - auc[a]
            gain, rule = (f"{d:.3f} (interval not recorded)" if d is not None else "not in the ledger"), "not judged"
        rows.append({"Comparison": p.get("name", f"{b} vs {a}"), "Kind": p.get("kind", ""), "Without (a)": a, "With (b)": b,
                     "AUROC gain b - a (95% CI)": gain, "Keep / drop (interval above 0)": rule})
    return pd.DataFrame(rows, columns=["Comparison", "Kind", "Without (a)", "With (b)", "AUROC gain b - a (95% CI)", "Keep / drop (interval above 0)"])


def _subgroup_table(recs: Mapping[str, Mapping[str, Any]], show: Sequence[str]) -> pd.DataFrame:
    rows = []
    champ_done = set()
    for mid in show:
        sg = ((recs.get(mid) or {}).get("curves") or {}).get("subgroups") or {}
        for name, block in sg.items():
            for g in block.get("groups", []):
                if (name, g["group"]) not in champ_done and g.get("auroc_champion") is not None:
                    rows.append({"Model": "comparator", "Subgroup": name, "Group": g["group"], "AUROC": _f(g.get("auroc_champion")),
                                 "O/E": _f(g.get("oe_champion"), 2)})
                    champ_done.add((name, g["group"]))
                rows.append({"Model": mid, "Subgroup": name, "Group": g["group"], "AUROC": _f(g.get("auroc")), "O/E": _f(g.get("oe"), 2)})
            if block.get("hidden"):
                rows.append({"Model": mid, "Subgroup": name, "Group": f"{block['hidden']} group(s) hidden (too few events)", "AUROC": "", "O/E": ""})
    t = pd.DataFrame(rows, columns=["Model", "Subgroup", "Group", "AUROC", "O/E"])
    return t.sort_values(["Subgroup", "Group", "Model"], kind="stable").reset_index(drop=True) if len(t) else t


def _transport_table(recs: Mapping[str, Mapping[str, Any]], show: Sequence[str], loso: Mapping[str, Any] | None) -> pd.DataFrame:
    rows = []
    for mid in show:
        r = recs.get(mid) or {}
        sr = (r.get("curves") or {}).get("site_range") or {}
        drop = _gate_value(r.get("gate"), "Worst site: AUROC drop")
        rows.append({"Model": mid, "Worst-site AUROC drop vs comparator": _f(drop), "AUROC range over sites": " to ".join(_f(x) for x in sr.get("auroc_range", []) if x is not None),
                     "O/E range over sites": " to ".join(_f(x, 2) for x in sr.get("oe_range", []) if x is not None),
                     "Sites judged": f"{sr['n_judged']} of {sr['n_sites']}" if sr else ""})
    if loso:
        rows.append({"Model": f"leave-one-site-out arena ({loso.get('model', 'comparator')})", "Worst-site AUROC drop vs comparator": "",
                     "AUROC range over sites": f"mean {_f(loso.get('mean_auroc'))}, worst {_f(loso.get('worst_auroc'))}", "O/E range over sites": "", "Sites judged": ""})
    return pd.DataFrame(rows, columns=["Model", "Worst-site AUROC drop vs comparator", "AUROC range over sites", "O/E range over sites", "Sites judged"])


def _capacity_table(recs: Mapping[str, Mapping[str, Any]], show: Sequence[str], min_cell: int) -> pd.DataFrame:
    rows = []
    for mid in show:
        c = (recs.get(mid) or {}).get("curves") or {}
        cap = {round(float(x["share"]), 2): x for x in c.get("capacity", [])}
        cnt = {round(float(x["share"]), 2): x for x in c.get("capacity_counts", [])}
        for s in (0.05, 0.10, 0.20):
            k = cap.get(s, {})
            n = cnt.get(s, {})
            extra = None if "caught_champion" not in n else n["caught_model"] - n["caught_champion"]
            rows.append({"Model": mid, "Share flagged": f"{s:.0%}", "Sensitivity": _f(k.get("sensitivity_model")), "PPV": _f(k.get("ppv_model")),
                         "Comparator sensitivity": _f(k.get("sensitivity_champion")), "Comparator PPV": _f(k.get("ppv_champion")),
                         "Extra readmissions caught vs comparator (rounded to 5)": _round_count(extra, min_cell)})
    return pd.DataFrame(rows, columns=["Model", "Share flagged", "Sensitivity", "PPV", "Comparator sensitivity", "Comparator PPV",
                                       "Extra readmissions caught vs comparator (rounded to 5)"])


def _drift_table(recs: Mapping[str, Mapping[str, Any]]) -> pd.DataFrame:
    d = next(((r.get("drift") or None) for r in recs.values() if r.get("drift")), None)
    rows = []
    if d:
        for x in d.get("by_psi", []):
            rows.append({"Ranked by": "PSI", "Feature": x["feature"], "PSI": _f(x.get("psi")), "Missing share before": _f(x.get("missing_ref")),
                         "Missing share after": _f(x.get("missing_cur")), "Missing-share change": _f(x.get("missing_delta"))})
        for x in d.get("by_missing_change", []):
            rows.append({"Ranked by": "missing-share change", "Feature": x["feature"], "PSI": _f(x.get("psi")), "Missing share before": _f(x.get("missing_ref")),
                         "Missing share after": _f(x.get("missing_cur")), "Missing-share change": _f(x.get("missing_delta"))})
    return pd.DataFrame(rows, columns=["Ranked by", "Feature", "PSI", "Missing share before", "Missing share after", "Missing-share change"])


def _running_table(led: pd.DataFrame, show: Sequence[str], registry: pd.DataFrame | None, ids: Mapping[str, str]) -> pd.DataFrame:
    rows = []
    size = {} if registry is None else dict(zip(registry["registry_id"], registry["bundle_mb"]))
    for mid in show:
        r = led.loc[led["model_id"] == mid]
        if not len(r):
            continue
        r = r.iloc[0]
        ins = [i.strip() for i in str(r["inputs"]).split(";") if i.strip()]
        rows.append({"Model": mid, "Platform": r["platform"] or "not recorded", "Fit time (s)": _f(r["fit_seconds"], 1) or "not recorded",
                     "Scoring time per 1,000 stays (ms)": _f(None if _num(r["score_seconds"]) is None else 1000 * r["score_seconds"], 1) or "not recorded",
                     "Inputs and when each is available": "; ".join(f"{i}: {INPUT_SETS.get(i, 'not recorded')}" for i in ins),
                     "Bundle (MB)": _f(size.get(ids.get(mid)), 1) if ids.get(mid) else "not registered"})
    return pd.DataFrame(rows, columns=["Model", "Platform", "Fit time (s)", "Scoring time per 1,000 stays (ms)", "Inputs and when each is available", "Bundle (MB)"])


def _decision_table(recs: Mapping[str, Mapping[str, Any]], show: Sequence[str]) -> pd.DataFrame:
    rows = []
    for mid in show:
        nb = ((recs.get(mid) or {}).get("curves") or {}).get("net_benefit_delta") or {}
        for x in nb.get("rows", []):
            rows.append({"Model": mid, "Threshold": f"{x['threshold']:.2f}", "Net benefit": _f(x.get("net_benefit"), 4),
                         "Comparator net benefit": _f(x.get("net_benefit_champion"), 4),
                         "Difference (95% CI)": _ci(x.get("delta"), x.get("delta_lo"), x.get("delta_hi"), 4)})
    return pd.DataFrame(rows, columns=["Model", "Threshold", "Net benefit", "Comparator net benefit", "Difference (95% CI)"])


def _attribution_table(attr: Mapping[str, Mapping[str, Any]]) -> pd.DataFrame:
    """D13: AUROC drop per feature group (grouped permutation) and per masked token domain or prior-visit set (masking)."""
    rows = []
    champ = None
    for mid, a in attr.items():
        for method, key in (("permutation", "groups"), ("masking", "masking")):
            for g in a.get(key) or []:
                rows.append({"Model": mid, "Method": method, "Feature group": g["group"], "Columns": "" if g.get("n_columns") is None else str(int(g["n_columns"])),
                             "AUROC drop (95% CI)": _ci(g.get("auroc_drop"), g.get("lo"), g.get("hi"), 4), "_drop": g.get("auroc_drop"),
                             "_lo": g.get("lo"), "_hi": g.get("hi")})
        if champ is None and a.get("champion_groups"):
            champ = a["champion_groups"]
    for g in champ or []:
        rows.append({"Model": "comparator", "Method": "permutation", "Feature group": g["group"],
                     "Columns": "" if g.get("n_columns") is None else str(int(g["n_columns"])),
                     "AUROC drop (95% CI)": _ci(g.get("auroc_drop"), g.get("lo"), g.get("hi"), 4), "_drop": g.get("auroc_drop"),
                     "_lo": g.get("lo"), "_hi": g.get("hi")})
    return pd.DataFrame(rows, columns=["Model", "Method", "Feature group", "Columns", "AUROC drop (95% CI)", "_drop", "_lo", "_hi"])


def _combine_parts(parts: Sequence[Mapping[str, Any]], top: int) -> list[dict[str, Any]]:
    """Weighted mean |SHAP| over the tree parts of a model (one part for a tree model; several for a blend)."""
    acc: dict[str, dict[str, Any]] = {}
    for prt in parts:
        w = float(prt.get("weight", 1.0))
        for f in prt.get("features", []):
            a = acc.setdefault(f["feature"], {"feature": f["feature"], "group": f.get("group"), "score": 0.0, "best": -1.0, "direction": None, "parts": []})
            c = w * float(f.get("mean_abs") or 0.0)
            a["score"] += c
            a["parts"].append(str(prt.get("part")))
            if c > a["best"]:
                a["best"], a["direction"] = c, f.get("direction")
    return sorted(acc.values(), key=lambda r: -r["score"])[:top]


def _shap_table(attr: Mapping[str, Mapping[str, Any]], *, top: int = 20) -> pd.DataFrame:
    """D12: the ``top`` features by (weighted) mean |SHAP| for each model with tree parts, and for the comparator."""
    rows = []
    champ = None
    for mid, a in attr.items():
        parts = a.get("tree_shap") or []
        if champ is None and a.get("champion_tree_shap"):
            champ = a["champion_tree_shap"]
        for k, r in enumerate(_combine_parts(parts, top), 1):
            rows.append({"Model": mid, "Rank": k, "Feature": r["feature"], "Feature group": r["group"], "Mean |SHAP| (log-odds)": _f(r["score"], 4),
                         "Higher value": "" if r["direction"] is None else ("raises risk" if r["direction"] > 0 else "lowers risk"),
                         "Tree parts": ", ".join(dict.fromkeys(r["parts"])), "Method": (parts[0].get("method") if parts else "")})
    for k, r in enumerate(_combine_parts(champ or [], top), 1):
        rows.append({"Model": "comparator", "Rank": k, "Feature": r["feature"], "Feature group": r["group"], "Mean |SHAP| (log-odds)": _f(r["score"], 4),
                     "Higher value": "" if r["direction"] is None else ("raises risk" if r["direction"] > 0 else "lowers risk"),
                     "Tree parts": ", ".join(dict.fromkeys(r["parts"])), "Method": "TreeSHAP (log-odds)"})
    return pd.DataFrame(rows, columns=["Model", "Rank", "Feature", "Feature group", "Mean |SHAP| (log-odds)", "Higher value", "Tree parts", "Method"])


def _tuning_table(tune: Mapping[str, Mapping[str, Any]]) -> pd.DataFrame:
    rows = []
    for mid, t in tune.items():
        trials = t.get("trials", [])
        keys = sorted({k for tr in trials for k in tr if k not in ("trial", "auroc", "slope", "seconds")})
        best = t.get("best_trial")
        b = next((tr for tr in trials if tr.get("trial") == best), {})
        rows.append({"Network": mid, "Searched": ", ".join(keys) or "(command-line setting only)", "Trials": len(trials),
                     "Chosen setting": json.dumps(t.get("best") or {}, sort_keys=True) if t.get("best") else "command-line setting",
                     "Tuning-slice AUROC": _f(b.get("auroc")), "Tuning slice from": t.get("tuning_cutoff")})
    return pd.DataFrame(rows, columns=["Network", "Searched", "Trials", "Chosen setting", "Tuning-slice AUROC", "Tuning slice from"])


# ---------------------------------------------------------------------------------------------------------------------
# figures
# ---------------------------------------------------------------------------------------------------------------------
def _fig(w: float, h: float):
    from omop_etl.study_report import _figure

    fig = _figure((w, h))
    return fig


def _style(ax) -> None:
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    for s in ("left", "bottom"):
        ax.spines[s].set_color(_INK2)
    ax.tick_params(colors=_INK2, labelsize=8)
    ax.grid(True, color=_GRID, linewidth=0.6)
    ax.set_axisbelow(True)


def _fam_style(fam: str) -> tuple[str, str]:
    i = FAMILIES.index(fam) if fam in FAMILIES else len(FAMILIES) - 1
    return _COLORS[i % len(_COLORS)], _MARKERS[i % len(_MARKERS)]


def _save_fig(fig, path: Path) -> Path:
    """Save a figure with every text it draws (titles, axis labels, ticks, legend) also written into the PNG's text chunk,
    so the privacy check reads what the pixels show (item 28: PNGs were not text-scanned)."""
    from matplotlib.text import Text

    path.parent.mkdir(parents=True, exist_ok=True)
    drawn = sorted({t.get_text() for t in fig.findobj(Text) if t.get_visible() and t.get_text().strip()})
    fig.savefig(str(path), dpi=150, bbox_inches="tight", facecolor="white", metadata={"Description": "\n".join(drawn)})
    return path


def _model_colors(models: Sequence[str]) -> dict[str, tuple[str, str]]:
    out = {"comparator": (_INK, "o")}
    k = 0
    for m in models:
        if m not in out:
            out[m] = (_COLORS[k % len(_COLORS)], _MARKERS[k % len(_MARKERS)])
            k += 1
    return out


def _figures(led: pd.DataFrame, recs: Mapping[str, Mapping[str, Any]], focus: Sequence[str], best_pair: str | None,
             d6: pd.DataFrame, fig_dir: Path, label: str, tiers: Sequence[float]) -> list[tuple[str, Path]]:
    out: list[tuple[str, Path]] = []
    sfx = f"_{label}" if label else ""
    led_o = _family_order(led).reset_index(drop=True)
    colors = _model_colors(focus)

    # F1 forest plot
    f1 = led_o[led_o["auroc_delta"].notna()]
    if len(f1):
        fig = _fig(7.0, 0.32 * len(f1) + 1.2)
        ax = fig.add_subplot(111)
        ys = np.arange(len(f1))[::-1]
        seen = set()
        for y, r in zip(ys, f1.to_dict(orient="records")):
            c, m = _fam_style(r["family"])
            lo, hi = r["auroc_delta_lo95"], r["auroc_delta_hi95"]
            if _num(lo) is not None and _num(hi) is not None:
                ax.plot([lo, hi], [y, y], color=c, linewidth=2, solid_capstyle="round")
            lab = FAMILY_LABELS.get(r["family"], r["family"]) if r["family"] not in seen else None
            seen.add(r["family"])
            ax.scatter([r["auroc_delta"]], [y], color=c if r["gate_passed"] is True else "white", edgecolor=c, marker=m, s=46, zorder=3,
                       linewidth=1.5, label=lab)
        ax.axvline(0, color=_INK2, linewidth=1)
        ax.set_yticks(ys)
        ax.set_yticklabels(f1["model_id"], fontsize=7, color=_INK)
        ax.set_xlabel("AUROC gain vs comparator (95% CI); filled = gate passed", fontsize=8, color=_INK2)
        _style(ax)
        ax.legend(fontsize=7, frameon=False, loc="lower right")
        out.append(("F1. AUROC gain over the comparator, by family", _save_fig(fig, fig_dir / f"F1_forest{sfx}.png")))

    def per_model(kind: str):
        for mid in focus:
            c = (recs.get(mid) or {}).get("curves") or {}
            if kind in c:
                yield mid, c

    # F2 calibration
    items = list(per_model("calibration"))
    if items:
        fig = _fig(5.0, 4.6)
        ax = fig.add_subplot(111)
        ch = items[0][1]["calibration"].get("champion")
        series = ([("comparator", ch)] if ch else []) + [(m, c["calibration"]["model"]) for m, c in items]
        hi = max(max(x["mean_predicted"], x["observed"]) for _, s in series for x in s)
        ax.plot([0, hi], [0, hi], color=_INK2, linewidth=1, linestyle="--")
        for m, s in series:
            col, mk = colors[m]
            ax.plot([x["mean_predicted"] for x in s], [x["observed"] for x in s], color=col, marker=mk, markersize=5, linewidth=2, label=m)
        ax.set_xlabel("Mean predicted risk (decile)", fontsize=8, color=_INK2)
        ax.set_ylabel("Observed readmission rate", fontsize=8, color=_INK2)
        _style(ax)
        ax.legend(fontsize=7, frameon=False)
        out.append(("F2. Calibration by decile of predicted risk", _save_fig(fig, fig_dir / f"F2_calibration{sfx}.png")))

    # F3 sensitivity vs share flagged
    items = list(per_model("capacity"))
    if items:
        fig = _fig(5.4, 4.0)
        ax = fig.add_subplot(111)
        cap0 = items[0][1]["capacity"]
        if cap0 and "sensitivity_champion" in cap0[0]:
            col, mk = colors["comparator"]
            ax.plot([100 * x["share"] for x in cap0], [x["sensitivity_champion"] for x in cap0], color=col, linewidth=2, label="comparator")
        for m, c in items:
            col, mk = colors[m]
            ax.plot([100 * x["share"] for x in c["capacity"]], [x["sensitivity_model"] for x in c["capacity"]], color=col, linewidth=2, label=m)
        ax.axvline(10, color=_INK2, linewidth=1, linestyle=":")
        ax.set_xlabel("Share of stays flagged (%)", fontsize=8, color=_INK2)
        ax.set_ylabel("Sensitivity", fontsize=8, color=_INK2)
        _style(ax)
        ax.legend(fontsize=7, frameon=False)
        out.append(("F3. Sensitivity against the share flagged (10% capacity marked)", _save_fig(fig, fig_dir / f"F3_capacity{sfx}.png")))

    # F4 AUROC vs O/E
    f4 = led_o[led_o["auroc"].notna() & led_o["oe"].notna()]
    if len(f4):
        fig = _fig(5.4, 4.2)
        ax = fig.add_subplot(111)
        for fam, g in f4.groupby("family", sort=False):
            col, mk = _fam_style(fam)
            ax.scatter(g["oe"], g["auroc"], color=col, marker=mk, s=40, edgecolor="white", linewidth=1, label=FAMILY_LABELS.get(fam, fam))
        if f4["champion_auroc"].notna().any():
            ax.axhline(float(f4["champion_auroc"].median()), color=_INK2, linewidth=1, linestyle="--")
        ax.axvline(1.0, color=_INK2, linewidth=1)
        ax.set_xlabel("Observed / expected (1 = calibrated in the large)", fontsize=8, color=_INK2)
        ax.set_ylabel("Held-out AUROC (dashed: comparator)", fontsize=8, color=_INK2)
        _style(ax)
        ax.legend(fontsize=7, frameon=False)
        out.append(("F4. Discrimination against calibration in the large", _save_fig(fig, fig_dir / f"F4_auroc_oe{sfx}.png")))

    # F5 monthly
    mon = ((recs.get(best_pair) or {}).get("curves") or {}).get("monthly") if best_pair else None
    if mon:
        fig = _fig(7.0, 4.8)
        ax1, ax2 = fig.add_subplot(211), fig.add_subplot(212, sharex=None)
        x = np.arange(len(mon))
        for ax, key, ylab in ((ax1, "auroc", "AUROC"), (ax2, "oe", "O/E")):
            ax.plot(x, [m.get(f"{key}_champion") for m in mon], color=_INK, linewidth=2, marker="o", markersize=4, label="comparator")
            col, mk = colors.get(best_pair, (_COLORS[0], "s"))
            ax.plot(x, [m.get(key) for m in mon], color=col, linewidth=2, marker=mk, markersize=4, label=best_pair)
            ax.set_ylabel(ylab, fontsize=8, color=_INK2)
            _style(ax)
        ax2.axhline(1.0, color=_INK2, linewidth=1)
        step = max(1, len(mon) // 12)
        for ax in (ax1, ax2):
            ax.set_xticks(x[::step])
            ax.set_xticklabels([m["month"] for m in mon][::step], fontsize=7, rotation=45, ha="right")
        ax1.legend(fontsize=7, frameon=False)
        out.append(("F5. Monthly AUROC and O/E after the cutoff (months with too few events left out)", _save_fig(fig, fig_dir / f"F5_monthly{sfx}.png")))

    # F6 subgroup dot plot
    sg = d6[(d6["AUROC"] != "")] if len(d6) else d6
    if len(sg):
        sg = sg.assign(label=sg["Subgroup"] + ": " + sg["Group"].astype(str))
        labels = list(dict.fromkeys(sg["label"]))
        fig = _fig(6.0, 0.3 * len(labels) + 1.2)
        ax = fig.add_subplot(111)
        ys = {lab: i for i, lab in enumerate(labels[::-1])}
        for m, g in sg.groupby("Model", sort=False):
            col, mk = colors.get(m, (_COLORS[0], "o"))
            ax.scatter(g["AUROC"].astype(float), [ys[lab] for lab in g["label"]], color=col, marker=mk, s=36, edgecolor="white", linewidth=1, label=m)
        ax.set_yticks(list(ys.values()))
        ax.set_yticklabels(list(ys.keys()), fontsize=7, color=_INK)
        ax.set_xlabel("AUROC within the group", fontsize=8, color=_INK2)
        _style(ax)
        ax.legend(fontsize=7, frameon=False)
        out.append(("F6. AUROC by subgroup (groups with too few events not shown)", _save_fig(fig, fig_dir / f"F6_subgroups{sfx}.png")))

    # F7 decision curve
    items = list(per_model("decision_curve"))
    if items:
        fig = _fig(5.6, 4.2)
        ax = fig.add_subplot(111)
        dc0 = items[0][1]["decision_curve"]
        t = [x["threshold"] for x in dc0]
        top = max(x["net_benefit"] for _, c in items for x in c["decision_curve"])
        ax.plot(t, [x["net_benefit_all"] for x in dc0], color=_INK2, linewidth=1.5, linestyle="--", label="treat all")
        ax.axhline(0, color=_INK2, linewidth=1, label="treat none")
        if "net_benefit_champion" in dc0[0]:
            ax.plot(t, [x["net_benefit_champion"] for x in dc0], color=_INK, linewidth=2, label="comparator")
        for m, c in items:
            col, mk = colors[m]
            ax.plot([x["threshold"] for x in c["decision_curve"]], [x["net_benefit"] for x in c["decision_curve"]], color=col, linewidth=2, label=m)
        for v in tiers:
            ax.axvline(v, color=_INK2, linewidth=0.8, linestyle=":")
        ax.set_xlim(0.05, 0.35)
        ax.set_ylim(-0.01, max(0.02, top * 1.1))
        ax.set_xlabel("Decision threshold (dotted: risk-tier cut-points)", fontsize=8, color=_INK2)
        ax.set_ylabel("Net benefit", fontsize=8, color=_INK2)
        _style(ax)
        ax.legend(fontsize=7, frameon=False)
        out.append(("F7. Decision curve (net benefit against the threshold)", _save_fig(fig, fig_dir / f"F7_decision_curve{sfx}.png")))
    return out


def _attribution_figures(d12: pd.DataFrame, d13: pd.DataFrame, fig_dir: Path, label: str, *, max_models: int = 4) -> list[tuple[str, Path]]:
    """F8 (dot plot of D12) and F9 (bar chart of D13), one small panel per model, at most ``max_models`` panels."""
    out: list[tuple[str, Path]] = []
    sfx = f"_{label}" if label else ""
    if len(d12):
        models = list(dict.fromkeys(d12["Model"]))[:max_models]
        fig = _fig(4.2 * len(models), 0.26 * d12.groupby("Model").size().max() + 1.4)
        for i, m in enumerate(models):
            g = d12[d12["Model"] == m].sort_values("Rank")
            ax = fig.add_subplot(1, len(models), i + 1)
            ys = np.arange(len(g))[::-1]
            col = _COLORS[i % len(_COLORS)]
            vals = g["Mean |SHAP| (log-odds)"].astype(float)
            ax.hlines(ys, 0, vals, color=_GRID, linewidth=2)
            ax.scatter(vals, ys, color=col, s=34, zorder=3, edgecolor="white", linewidth=1)
            ax.set_yticks(ys)
            ax.set_yticklabels(g["Feature"], fontsize=6.5, color=_INK)
            ax.set_title(m, fontsize=8, color=_INK)
            ax.set_xlabel("Mean |SHAP| (log-odds)", fontsize=7, color=_INK2)
            _style(ax)
        fig.tight_layout()
        out.append(("F8. Top features by mean |SHAP| (tree models and tree parts of blends)", _save_fig(fig, fig_dir / f"F8_top_features{sfx}.png")))
    if len(d13):
        models = list(dict.fromkeys(d13["Model"]))[:max_models]
        fig = _fig(4.2 * len(models), 0.28 * d13.groupby("Model").size().max() + 1.6)
        for i, m in enumerate(models):
            g = d13[d13["Model"] == m].copy()
            g["_drop"] = g["_drop"].astype(float)
            g = g.sort_values("_drop")
            ax = fig.add_subplot(1, len(models), i + 1)
            ys = np.arange(len(g))
            for mt, col in (("permutation", _COLORS[0]), ("masking", _COLORS[1])):
                k = (g["Method"] == mt).to_numpy()
                if k.any():
                    ax.barh(ys[k], g["_drop"][k], color=col, height=0.6, label=mt if i == 0 else None)
            lo, hi = g["_lo"].astype(float), g["_hi"].astype(float)
            ax.errorbar(g["_drop"], ys, xerr=[g["_drop"] - lo, hi - g["_drop"]], fmt="none", ecolor=_INK2, elinewidth=1, capsize=2)
            ax.axvline(0, color=_INK2, linewidth=1)
            ax.set_yticks(ys)
            ax.set_yticklabels(g["Feature group"], fontsize=6.5, color=_INK)
            ax.set_title(m, fontsize=8, color=_INK)
            ax.set_xlabel("AUROC drop (95% CI)", fontsize=7, color=_INK2)
            _style(ax)
            if i == 0:
                ax.legend(fontsize=7, frameon=False, loc="lower right")
        fig.tight_layout()
        out.append(("F9. Importance by feature group (permutation) and by token domain or prior visits (masking)",
                    _save_fig(fig, fig_dir / f"F9_group_importance{sfx}.png")))
    return out


# ---------------------------------------------------------------------------------------------------------------------
# rendering
# ---------------------------------------------------------------------------------------------------------------------
def _privacy_check(folder: Path, tables: Mapping[str, pd.DataFrame], site_names: Sequence[str]) -> dict[str, Any]:
    from omop_etl.run_privacy import scan_files

    from omop_etl.run_privacy import png_text

    findings = []
    for f in sorted(folder.rglob("*")):
        if f.is_file() and f.suffix.lower() in (".md", ".html", ".csv", ".json", ".png"):
            # a PNG's text chunk holds every text the figure draws (_save_fig), so a site letter on an axis is found
            text = png_text(f.read_bytes()) if f.suffix.lower() == ".png" else f.read_text(encoding="utf-8")
            if _SITE_TOKEN.search(text):
                findings.append(f"{f.relative_to(folder).as_posix()}: a site letter")
    for name, t in tables.items():
        for c in t.columns:
            if re.search(r"\bsite\b", str(c), re.I) and re.search(r"\b(n|count|stays|patients)\b", str(c), re.I):
                findings.append(f"table {name}: a per-site count column {c!r}")
    hits, skipped = scan_files(sorted(folder.rglob("*")), list(site_names), root=folder) if site_names else ([], [])
    findings += [f"{h[0]}: site name #{h[1] + 1} ({h[2]})" for h in hits]
    return {"checked_site_names": bool(site_names), "n_names": len(site_names), "findings": findings,
            "not_scanned": [s for s in skipped if not s.split(" (")[0].lower().endswith(".png")],
            "png_note": "figure text is scanned through the PNG text chunk written by _save_fig; pixels are not OCR-read"}


def render_model_comparison_report(ledger: pd.DataFrame, out_dir: str | Path, *, registry: str | Path | pd.DataFrame | None = None,
                                   config: Mapping[str, Any] | str | Path | None = None, figures: bool = True, min_cell: int = 11,
                                   label: str = "", site_names: Sequence[str] | str | Path | None = None, generated: str | None = None,
                                   max_rows: int = 500, strict_findings: bool = True) -> dict[str, Path]:
    """Writes the deep-model report under ``out_dir`` (see the module docstring). ``config`` (dict or JSON file): ``champion_id``,
    ``primary_comparisons`` (1-3 ledger model ids, C2), ``registry_ids`` ({ledger model id: registry id}), ``pairs`` (D4: ``[{name, kind,
    a, b}]``), ``findings`` (T3 text; every number must be in the facts file, else :class:`ValueError` with ``strict_findings``),
    ``known_issues`` (A2: ``[{model, what, fixed}]``), ``loso`` (D7), ``next_steps`` (T5), ``title``, ``attribution`` ({ledger model id:
    an attribution JSON, for example one written by ``scripts/backfill_attribution.py`` for a registered model}). ``site_names``: real names (list
    or a names file) the output is scanned for. Returns ``{kind: path}``."""
    from omop_etl import __version__
    from omop_etl.study_run import RunPrivacyError

    cfg: dict[str, Any] = dict(json.loads(Path(config).read_text(encoding="utf-8")) if isinstance(config, (str, Path)) else (config or {}))
    cfg.setdefault("label", label)
    _check_aggregate("ledger", ledger, max_rows)  # refuses an identifier column (person_id, visit id, ...) or a row-level size
    if isinstance(site_names, (str, Path)):
        from omop_etl.run_privacy import read_names_file

        site_names = read_names_file(site_names)
    names = [n for n in (site_names or []) if str(n).strip()]
    reg = registry_summary(registry) if isinstance(registry, (str, Path)) else registry
    ids: dict[str, str] = dict(cfg.get("registry_ids") or {})
    inv = {v: k for k, v in ids.items()}
    led = _apply_registry(ledger, reg, ids)
    recs = ledger.attrs.get("records", {})
    primaries = [m for m in cfg.get("primary_comparisons", []) if m in set(led["model_id"])]
    if len(cfg.get("primary_comparisons", [])) > 3:
        raise ValueError("name one to three primary comparisons in advance (decision C2).")
    unknown = sorted(set(cfg.get("primary_comparisons", [])) - set(led["model_id"]))
    if unknown:
        raise ValueError(f"primary comparisons not in the ledger: {unknown}")
    led["champion_id"] = cfg.get("champion_id", "champion v1")

    newest = None
    if reg is not None and len(reg):
        ch = reg[reg["status"] == "challenger"].sort_values("registered")
        if len(ch) and ch["registry_id"].iloc[-1] in inv:
            newest = inv[ch["registry_id"].iloc[-1]]
    registered = [inv[r] for r in (reg["registry_id"] if reg is not None else []) if r in inv]
    best_by_family = [g.sort_values("auroc", ascending=False)["model_id"].iloc[0] for _, g in _family_order(led).groupby("family", sort=False)]
    focus = list(dict.fromkeys(primaries + registered + best_by_family))
    focus_rec = [m for m in focus if m in recs]
    ranked = led.sort_values("auroc", ascending=False)["model_id"].tolist()
    gate_show = list(dict.fromkeys(registered + primaries + [m for m in ranked if m not in registered][:3]))

    facts = comparison_facts(led, config=cfg, registry=reg, package_version=__version__, generated=generated)
    bad = check_findings(cfg.get("findings", []), facts)
    if bad and strict_findings:
        raise ValueError(f"numbers in the findings that the facts file does not hold: {bad}")

    tables: dict[str, tuple[str, pd.DataFrame]] = {}
    lb = _leaderboard(led, primaries=primaries, newest=newest)
    short = lb.loc[[i for i, m in enumerate(lb["Model"]) if m in set(best_by_family) | set(primaries) | set(registered)]].reset_index(drop=True)
    tables["D1_leaderboard"] = ("D1. Held-out leaderboard: best per family, registered and primary models (all models in appendix D1a)", short)
    tables["D2_gate_criteria"] = ("D2. Promotion gate criteria", _criteria_table(recs))
    tables["D3_gate_detail"] = ("D3. Gate detail: registered and primary models and the top three others", _gate_detail(led, recs, gate_show))
    tables["D4_architecture_vs_inputs"] = ("D4. Architecture against inputs: comparisons fixed in advance",
                                           _pairs_table(led, cfg.get("pairs", []), ledger.attrs.get("pairwise", [])))
    if reg is not None:
        d5 = reg.copy()
        d5.insert(1, "ledger model", d5["registry_id"].map(lambda r: inv.get(r, "")))
        auc = dict(zip(led["model_id"], led["auroc"]))
        d5.insert(4, "held-out AUROC", d5["ledger model"].map(lambda m: _f(auc.get(m)) if m else ""))
        tables["D5_registry"] = ("D5. Champion lineage and registry", d5)
    sg_show = list(dict.fromkeys(registered + primaries)) or focus_rec[:3]
    d6 = _subgroup_table(recs, sg_show)
    tables["D6_subgroups"] = ("D6. Subgroups (groups with fewer than the gate's minimum events hidden)", d6)
    tables["D7_transport"] = ("D7. Transport over sites (no site labels, no site counts)", _transport_table(recs, focus_rec, cfg.get("loso")))
    tables["D8_capacity"] = (f"D8. Capacity (counts rounded; under {min_cell} shown as <{min_cell})", _capacity_table(recs, focus_rec, min_cell))
    tables["D9_drift"] = ("D9. Data drift before and after the cutoff (the same for every model)", _drift_table(recs))
    tables["D10_running"] = ("D10. Running it", _running_table(led, focus, reg, ids))
    tables["D11_net_benefit"] = ("D11. Net benefit at fixed thresholds, difference from the comparator (paired bootstrap)", _decision_table(recs, focus_rec))
    attr_all = dict(ledger.attrs.get("attribution", {}))
    for mid, path in (cfg.get("attribution") or {}).items():  # backfilled files (scripts/backfill_attribution.py)
        attr_all[mid] = json.loads(Path(path).read_text(encoding="utf-8")) if isinstance(path, (str, Path)) else dict(path)
    attr = {m: a for m, a in attr_all.items() if m in set(focus) or m in set(cfg.get("attribution") or {})}
    d12 = _shap_table(attr)
    tables["D12_top_features"] = ("D12. Top 20 features by mean |SHAP| (TreeSHAP of the tree models and of the tree parts of blends)", d12)
    d13 = _attribution_table(attr)
    tables["D13_group_importance"] = ("D13. Importance by feature group (grouped permutation) and by token domain or prior visits (masking)",
                                      d13.drop(columns=["_drop", "_lo", "_hi"]))
    tables["D1a_leaderboard_all"] = ("D1a (appendix). Held-out leaderboard, every model", lb)
    tables["A1_tuning"] = ("A1 (appendix). Tuning", _tuning_table(ledger.attrs.get("tune", {})))
    tables["A2_known_issues"] = ("A2 (appendix). Models that failed or were found broken",
                                 pd.DataFrame(cfg.get("known_issues", []), columns=["model", "what", "fixed"]))

    clean: dict[str, pd.DataFrame] = {}
    for key, (title, t) in tables.items():
        t = t.map(scrub_site_labels) if len(t) else t
        _check_aggregate(key, t, max_rows)
        clean[key] = _suppress_small(t, min_cell)

    sfx = f"_{label}" if label else ""
    stage = Path(tempfile.mkdtemp(prefix="deep_report_"))
    try:
        tdir, fdir = stage / "tables", stage / "figures"
        tdir.mkdir()
        for key, t in clean.items():
            t.to_csv(tdir / f"{key}{sfx}.csv", index=False)
        tiers = []
        if reg is not None and len(reg):
            champ_row = reg[reg["status"] == "champion"]
            if len(champ_row) and champ_row["risk_tiers"].iloc[0]:
                tiers = [float(x) for x in re.findall(r">= ([\d.]+)", champ_row["risk_tiers"].iloc[0]) if 0.05 <= float(x) <= 0.35]
        best_pair = (facts["best_passing"] or {}).get("model_id") or (ranked[0] if ranked else None)
        figs = _figures(led, recs, focus_rec, best_pair if best_pair in recs else None, d6, fdir, label, tiers) if figures else []
        if figures:
            figs += _attribution_figures(d12, d13, fdir, label)
        facts["figures"] = [p.name for _, p in figs]
        facts["findings_unbacked_numbers"] = bad
        (stage / f"deep_report_facts{sfx}.json").write_text(json.dumps(facts, indent=1, default=str), encoding="utf-8")
        led.to_csv(tdir / f"ledger{sfx}.csv", index=False)

        title = cfg.get("title", "Deep-model comparison on the temporal hold-out")
        sent = _summary_sentences(facts)
        t2 = [f"Every model was fitted on the stays admitted before {_cutoff_text(facts.get('cutoff'))} and judged on the stays admitted on or after it "
              f"({facts['n_heldout'] if isinstance(facts['n_heldout'], int) else 'see D1'} held-out stays).",
              f"Each model is compared with {facts['champion_id']}, the manuscript's XGBoost refitted before the cutoff, on the same stays (paired bootstrap).",
              "A model that uses inputs outside the manuscript's feature definition is labelled with them in every table and figure.",
              "Networks were tuned only on a late pre-cutoff slice, never on the held-out stays; several seeds are averaged where stated.",
              "The gate criteria are in D2; a change of threshold shows there."]
        caveats = [f"{facts['n_models']} models were compared on one hold-out, and the best was picked after seeing the results: "
                   f"only the primary comparisons named in advance are confirmatory."]
        if any("prior-visit history" in str(x) for x in led["inputs"]):
            caveats.append("Models with prior-visit history see visits before admission: they break the manuscript's index-stay-only rule (decision C4).")
        if any("encounter fields" in str(x) for x in led["inputs"]):
            caveats.append("Encounter fields include the DRG, which is assigned at billing, after discharge: not available at the time of a discharge prediction.")
        plats = sorted({str(p).split(" ")[0] for p in led["platform"].dropna()})
        if len(plats) > 1:
            caveats.append(f"Models were fitted on different devices ({', '.join(plats)}); GPU and CPU results differ in the last digits.")
        if facts["inferred_columns"]:
            caveats.append(f"Some ledger columns were inferred, not recorded (older run records): {', '.join(facts['inferred_columns'])}.")
        if not isinstance(facts["n_heldout"], int):
            caveats.append("The records do not share one hold-out size: some were judged on different stays.")
        status = []
        if reg is not None and len(reg):
            for r in reg.to_dict(orient="records"):
                status.append(f"{r['registry_id']}: {r['status']}; inputs at scoring: {r['inputs_at_scoring']}.")
        status += [str(x) for x in cfg.get("next_steps", [])]

        md = [f"# {title}", "", f"> **{BANNER}**", "",
              f"Generated {facts['generated']} with omop-duck-db {facts['package_version']}; comparator {facts['champion_id']}"
              + (f"; run label {label}" if label else "") + ".", "", "## Summary", "", " ".join(sent), "", "## How every model was judged", "",
              *[f"- {x}" for x in t2], "", "## Findings", ""]
        md += ([f"- {x}" for x in cfg.get("findings", [])] or ["- _(to be written by the study team; every number must be in the facts file)_"])
        md += ["", "## Caveats", "", *[f"- {x}" for x in caveats], "", "## Status", "", *([f"- {x}" for x in status] or ["- no registry given"]), ""]
        for key, t in clean.items():
            md += [f"## {tables[key][0]}", "", _md_table(t), ""]
        for cap, p in figs:
            md += [f"## {cap}", "", f"![{cap}](figures/{p.name})", ""]
        md += ["", f"_{BANNER}_", ""]
        (stage / f"DeepReport{sfx}.md").write_text("\n".join(md), encoding="utf-8")

        style = ("body{font-family:Arial,Helvetica,sans-serif;max-width:1200px;margin:2em auto;color:#191919;font-size:14px}"
                 "table.t{border-collapse:collapse;font-size:12px;margin-bottom:1em}table.t td,table.t th{border-bottom:1px solid #e6e6e6;"
                 "padding:3px 8px;text-align:left}.banner{border:2px solid #ec4647;padding:.6em 1em;font-weight:bold;margin:1em 0}"
                 "figcaption{color:#666;font-size:12px}")
        esc = html.escape
        body = [f"<h1>{esc(title)}</h1>", f"<div class='banner'>{esc(BANNER)}</div>",
                f"<p>Generated {esc(str(facts['generated']))} with omop-duck-db {esc(str(facts['package_version']))}; comparator {esc(str(facts['champion_id']))}.</p>",
                "<h2>Summary</h2>", f"<p>{esc(' '.join(sent))}</p>", "<h2>How every model was judged</h2><ul>",
                *[f"<li>{esc(x)}</li>" for x in t2], "</ul><h2>Findings</h2><ul>",
                *([f"<li>{esc(x)}</li>" for x in cfg.get("findings", [])] or ["<li><em>to be written by the study team</em></li>"]),
                "</ul><h2>Caveats</h2><ul>", *[f"<li>{esc(x)}</li>" for x in caveats], "</ul><h2>Status</h2><ul>",
                *[f"<li>{esc(x)}</li>" for x in status], "</ul>"]
        for key, t in clean.items():
            body += [f"<h2>{esc(tables[key][0])}</h2>", t.astype(object).where(t.notna(), "").to_html(index=False, border=0, classes="t", escape=True)
                     if len(t) else "<p><em>(empty)</em></p>"]
        for cap, p in figs:
            src = "data:image/png;base64," + base64.b64encode(p.read_bytes()).decode()
            body.append(f'<figure><img style="max-width:100%" src="{src}" alt="{esc(cap)}"><figcaption>{esc(cap)}</figcaption></figure>')
        body.append(f"<div class='banner'>{esc(BANNER)}</div>")
        (stage / f"DeepReport{sfx}.html").write_text(f"<!doctype html><meta charset='utf-8'><title>{esc(title)}</title><style>{style}</style>"
                                                       + "\n".join(body), encoding="utf-8")

        privacy = _privacy_check(stage, clean, names)
        inputs = {m: hashlib.sha256(json.dumps(r, sort_keys=True, default=str).encode()).hexdigest()[:16] for m, r in recs.items()}
        manifest = {"package_version": __version__, "generated": facts["generated"], "label": label, "min_cell": min_cell,
                    "input_records_sha256": inputs, "privacy": {k: v for k, v in privacy.items() if k != "findings"},
                    "privacy_findings": len(privacy["findings"]), "files": sorted(p.relative_to(stage).as_posix() for p in stage.rglob("*") if p.is_file())}
        if privacy["findings"]:
            where = "; ".join(privacy["findings"][:10])
            raise RunPrivacyError(f"{len(privacy['findings'])} privacy finding(s) in the deep-model report, nothing written: {where}.")
        (stage / f"deep_report_manifest{sfx}.json").write_text(json.dumps(manifest, indent=1, default=str), encoding="utf-8")

        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        for f in sorted(stage.rglob("*")):
            if f.is_file():
                dest = out / f.relative_to(stage)
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, dest)
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    paths = {"md": out / f"DeepReport{sfx}.md", "html": out / f"DeepReport{sfx}.html", "facts": out / f"deep_report_facts{sfx}.json",
             "manifest": out / f"deep_report_manifest{sfx}.json", "tables": out / "tables", "ledger": out / "tables" / f"ledger{sfx}.csv"}
    if figures:
        paths["figures"] = out / "figures"
    return paths
