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
import warnings
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import numpy as np
import pandas as pd

from omop_etl.manuscript_report import _check_aggregate, _md_table, _suppress_small
from omop_etl.run_record import FAMILIES, INPUT_SETS, model_family

__all__ = ["LEDGER_COLUMNS", "BANNER", "DEFAULT_ALLOWED_NUMBERS", "ARCH_DISPLAY_NAMES", "format_model_name", "build_display_names", "collect_results", "load_ledger_csv",
           "merge_ledgers", "registry_summary", "comparison_facts", "check_findings", "scrub_site_labels", "render_model_comparison_report"]

LEDGER_COLUMNS = ["run", "model_id", "family", "arch", "inputs", "feature_set_hash", "n_features", "seeds", "tuned", "platform", "n_heldout",
                  "event_rate", "auroc", "auroc_lo95", "auroc_hi95", "auprc", "brier", "slope", "intercept", "oe", "ece", "sens_top10",
                  "ppv_top10", "champion_id", "champion_auroc", "auroc_delta", "auroc_delta_lo95", "auroc_delta_hi95", "gate_passed",
                  "failing_checks", "registry_status", "fit_seconds", "score_seconds", "inferred"]

BANNER = ("Scope note (not part of the shallow-models manuscript): The primary study manuscript reports prespecified shallow models only. "
          "This companion report summarizes experimental deep, multi-modal, and expanded-feature models on the temporal hold-out from aggregate records.")

FAMILY_LABELS = {"manuscript": "Manuscript models (refitted pre-cutoff)", "trees": "Gradient-boosted trees (shallow controls)",
                 "trees_extra_inputs": "Trees with extra inputs", "deep_tabular": "Networks, manuscript features",
                 "deep_extra_inputs": "Networks with extra inputs", "blend": "Blends", "stacker": "Stackers", "other": "Other"}

ARCH_DISPLAY_NAMES: dict[str, str] = {
    "study_lr": "Logistic Regression (Manuscript)",
    "study_rf": "Random Forest (Manuscript)",
    "study_hgb": "HistGBM (Manuscript)",
    "study_xgb": "XGBoost (Manuscript)",
    "xgboost": "XGBoost",
    "lightgbm": "LightGBM",
    "catboost": "CatBoost",
    "histgbm": "HistGBM",
    "mlp": "MLP",
    "resnet": "ResNet-MLP",
    "realmlp": "RealMLP",
    "tabm": "TabM",
    "ft": "FT-Transformer",
    "seq": "Seq (Intra-Stay Tokens)",
    "seq_alone": "Seq (Intra-Stay Tokens)",
    "sard": "SARD (Prior-Visit History)",
    "fused": "Fused (Tabular + Tokens + History)",
    "grud": "GRU-D (Irregular Lab/Vital Decay)",
    "omop_learn_lr": "omop-learn Multi-Window Sparse L1",
    "omop_learn_vtf": "omop-learn SARD VisitTransformer",
    "plp_lasso": "OHDSI PLP Cyclops Sparse Concept LASSO",
    "tidymodels_glmnet": "R tidymodels / glmnet Sparse Concept LASSO",
    "plp_concepts_hybrid": "R glmnet Hybrid (365d Concepts + Clinical)",
    "groupdro": "GroupDRO (Worst-Site Robust MLP)",
    "dann": "DANN (Domain-Adversarial Network)",
    "site_adapters": "Site-Adapter Network",
    "deephit": "DeepHit (Competing-Risks Readmission vs. Mortality)",
    "deepsurv": "DeepSurv (Neural Cox PH)",
    "chronosite": "ChronoSite-Net (Recalibrated)",
    "mean_of": "Equal Mean of the Fitted Models",
    "chronosite_net": "ChronoSite-Net",
    "chronosite_net_ef463": "ChronoSite-Net",
    "chronosite_net_ef464": "ChronoSite-Net",
    "chronosite_recal": "ChronoSite-Net (Recalibrated)",
    "chronosite_tokens": "ChronoSite-Net (Recalibrated + Tokens)",
    "deepplp_mlp": "OHDSI DeepPLP (MLP)",
    "deepplp_resnet": "OHDSI DeepPLP (ResNet)",
    "deepplp_realmlp": "OHDSI DeepPLP (RealMLP)",
    "deepplp_transformer": "OHDSI DeepPLP (Transformer)",
    "v3_bundle": "Champion v3 Blend (XGBoost + TabM + Seq)",
    "blend_bundle": "Champion v2 Blend (XGBoost + Seq)",
    "blend_all": "Multi-Model Blend",
    "stack_s1": "Logistic Stacker",
    "e01_base_96": "XGBoost (96f Baseline)",
    "e01_enc_114": "XGBoost (114f, +Encounter Core)",
    "e01_enc_134": "XGBoost (134f, +Encounter no-DRG)",
    "e01_enc_135": "XGBoost (135f, +Encounter & DRG)",
    "meds_pretrained_mlp": "MEDS-Pretrained GRU + MLP",
    "meds_pretrained_tabm": "MEDS-Pretrained GRU + TabM",
}

_SHORT_BLEND_PART: dict[str, str] = {
    "study_lr": "Logistic Regression",
    "study_rf": "Random Forest",
    "study_hgb": "HistGBM",
    "study_xgb": "Manuscript XGBoost",
    "xgboost": "XGBoost",
    "lightgbm": "LightGBM",
    "catboost": "CatBoost",
    "mlp": "MLP",
    "resnet": "ResNet-MLP",
    "realmlp": "RealMLP",
    "tabm": "TabM",
    "ft": "FT-Transformer",
    "seq": "Seq",
    "sard": "SARD",
    "fused": "Fused",
    "grud": "GRU-D",
    "omop_learn_lr": "omop-learn Windowed L1",
    "omop_learn_vtf": "omop-learn VisitTransformer",
    "plp_lasso": "OHDSI PLP LASSO",
    "tidymodels_glmnet": "R tidymodels glmnet",
    "plp_concepts_hybrid": "Hybrid Concepts + Clinical",
    "groupdro": "GroupDRO",
    "dann": "DANN",
    "site_adapters": "Site-Adapters",
    "deephit": "DeepHit",
    "deepsurv": "DeepSurv",
    "chronosite": "ChronoSite-Net",
    "chronosite_net": "ChronoSite-Net",
    "chronosite_recal": "ChronoSite-Net",
    "chronosite_tokens": "ChronoSite-Net + Tokens",
    "deepplp_mlp": "DeepPLP MLP",
    "deepplp_resnet": "DeepPLP ResNet",
    "deepplp_realmlp": "DeepPLP RealMLP",
    "deepplp_transformer": "DeepPLP Transformer",
}

FEATURE_GUIDE_ROWS: tuple[dict[str, str], ...] = (
    {"Input Set": "Manuscript Features (96 / 98 columns)",
     "Available At": "Hospital discharge",
     "Plain-English Description": "Prespecified index-stay demographics, vital signs, 14 inpatient lab panels, Elixhauser comorbidities, active medication classes, prior utilization counts, and area SDOH (98 columns in C520 with explicit unknown-sex and missing-principal-diagnosis indicators)."},
    {"Input Set": "Intra-Stay Clinical Tokens",
     "Available At": "Hospital discharge",
     "Plain-English Description": "Day-by-day discrete event sequences recorded during the index hospitalization (up to 14 stay days x 30 daily tokens covering labs, lab trends, medications, conditions, and procedures)."},
    {"Input Set": "Prior-Visit History",
     "Available At": "Hospital admission",
     "Plain-English Description": "Longitudinal sequence of encounters and coded diagnoses/medications preceding the index admission (relaxes the shallow manuscript's index-stay-only constraint)."},
    {"Input Set": "Encounter Fields (+39 columns; 134 no-DRG / 135 with DRG)",
     "Available At": "Discharge (except billing DRG)",
     "Plain-English Description": "Structured admission source, care-site specialty, payer category, discharge disposition, and MS-DRG/MDC severity weights. Because final DRG assignment occurs at post-discharge coding/billing, discharge-only ablations exclude DRG/MDC fields."},
    {"Input Set": "Expanded 464-Feature Matrix (+Procedure Groups)",
     "Available At": "Discharge (437-438f no-DRG) / Billing (464f)",
     "Plain-English Description": "Combines the manuscript baseline, structured encounter fields, and 331 CCSR/ICD inpatient procedure-group indicators plus total procedure volume."},
)

MODEL_GUIDE_ROWS: tuple[dict[str, str], ...] = (
    {"Architecture": "Logistic Regression & Random Forest",
     "Family": "Manuscript baselines",
     "Plain-English Description": "L2-regularized linear log-odds baseline and bagged decision-tree ensemble refitted on the pre-cutoff training window."},
    {"Architecture": "XGBoost / HistGBM / LightGBM / CatBoost",
     "Family": "Gradient-boosted trees",
     "Plain-English Description": "Sequential decision-tree ensembles that natively partition non-linear clinical interactions and missing lab/vital patterns; Champion v1 is an F1-selected XGBoost model on the manuscript features."},
    {"Architecture": "MLP / ResNet-MLP / RealMLP",
     "Family": "Deep tabular networks",
     "Plain-English Description": "Feed-forward and residual multilayer perceptrons with median imputation, standardization, smooth outlier clipping (RealMLP), and distinct-stay early stopping."},
    {"Architecture": "TabM",
     "Family": "Deep tabular networks",
     "Plain-English Description": "Parameter-efficient BatchEnsemble tabular network averaging k=8 implicit sub-models in a single forward pass; strongest standalone deep tabular model."},
    {"Architecture": "FT-Transformer",
     "Family": "Deep tabular networks",
     "Plain-English Description": "Feature Tokenizer Transformer projecting every tabular column to a token embedding and applying multi-head self-attention across columns."},
    {"Architecture": "OHDSI DeepPLP",
     "Family": "Deep tabular / OHDSI",
     "Plain-English Description": "Patient-Level Prediction neural backbones (MLP, ResNet, RealMLP, Transformer) evaluated under the OHDSI PLP benchmark protocol."},
    {"Architecture": "Seq (Intra-Stay Token Network)",
     "Family": "Multi-modal sequence",
     "Plain-English Description": "Embeds daily inpatient clinical tokens, runs a day-level gated recurrent unit (GRU) over the stay trajectory, and fuses the trajectory state with tabular features."},
    {"Architecture": "GRU-D (Irregular Lab/Vital Decay)",
     "Family": "Multi-modal sequence",
     "Plain-English Description": "Che et al. (2018) gated recurrent unit with learned exponential input decay toward empirical channel means and hidden-state decay across daily inpatient lab and vital trajectories."},
    {"Architecture": "SARD & Fused",
     "Family": "Longitudinal / multi-modal",
     "Plain-English Description": "SARD applies self-attention with reverse linear distillation over prior hospital visits; Fused jointly combines tabular features, intra-stay daily tokens, and prior-visit history."},
    {"Architecture": "Upstream omop-learn (Windowed L1 & SARD VisitTransformer)",
     "Family": "Parity-bridged OMOP concept models",
     "Plain-English Description": "Kodialam et al. omop-learn estimators executed via omop-duck-db's DuckDBBackend: multi-window sparse L1 logistic regression (OMOPLogisticRegression) and BERT-backed VisitTransformer + AdaptiveLinear multi-pool VisitClassifier."},
    {"Architecture": "OHDSI PLP & R tidymodels Sparse Concept LASSO",
     "Family": "Parity-bridged OHDSI / R ecosystems",
     "Plain-English Description": "High-dimensional L1/Elastic-Net logistic regression over thousands of 365-day standard OMOP condition, drug, and procedure concepts via as_plp_data() (OHDSI Cyclops PLP) and as_tidymodels_data() (R parsnip/glmnet)."},
    {"Architecture": "Cross-site domain adaptation (GroupDRO / DANN / Site-Adapters)",
     "Family": "Cross-site invariance",
     "Plain-English Description": "Worst-site exponentiated-gradient optimization (GroupDRO), gradient-reversal site-invariant representations (DANN), and shared backbones with per-site affine calibration heads."},
    {"Architecture": "DeepHit & DeepSurv",
     "Family": "Competing-risks & neural survival",
     "Plain-English Description": "Discrete-time competing-risks cumulative incidence network separating 30-day readmission from competing post-discharge mortality (DeepHit), and neural Cox proportional-hazards scoring (DeepSurv)."},
    {"Architecture": "ChronoSite-Net",
     "Family": "Domain-disentangled tabular + sequence",
     "Plain-English Description": "Separates patient-level informative missingness from site-level ETL missingness, projects onto 5 clinical concept axes with site-decorrelation and low-rank few-shot site adaptation, predicts multi-horizon competing-risk hazards, and applies validation Platt/temperature recalibration."},
    {"Architecture": "MEDS-Pretrained Encoder",
     "Family": "Self-supervised foundation",
     "Plain-English Description": "Autoregressive next-event GRU pretrained across all qualifying inpatient stays exported in Medical Event Data Standard (MEDS) format, then fine-tuned for 30-day readmission."},
    {"Architecture": "Blends & Stackers (Champion v2 / v3)",
     "Family": "Multi-family ensembles",
     "Plain-English Description": "Probability averages or regularized logistic meta-learners combining tree ensembles with tabular and sequence neural networks. Champion v3 weights early-stopped XGBoost, TabM, and Seq equally (1/3 each)."},
)


def format_model_name(model_id: str, row: Mapping[str, Any] | None = None) -> str:
    """Map a raw ``run/arch`` ledger identifier to a clear, human-readable model display name."""
    mid = str(model_id or "").strip()
    if not mid:
        return ""
    if mid.lower() == "comparator":
        return "Comparator (Champion v1)"

    run_part, arch_part = mid.split("/", 1) if "/" in mid else ("", mid)
    note_match = re.search(r"(\s*\[[^\]]+\]|\s*\([^()]+\))\s*$", arch_part)
    trailing_tag = note_match.group(1).strip() if note_match else ""
    clean_arch = arch_part[: note_match.start()].strip() if note_match else arch_part.strip()
    arch_low = clean_arch.lower()
    run_low = run_part.lower()

    if arch_low in ARCH_DISPLAY_NAMES:
        base = ARCH_DISPLAY_NAMES[arch_low]
    elif arch_low.startswith("blend_"):
        sub = arch_low[len("blend_") :]
        sub_label = _SHORT_BLEND_PART.get(sub, ARCH_DISPLAY_NAMES.get(sub, sub.replace("_", " ").title()))
        base = f"Blend: Comparator + {sub_label}"
    elif arch_low.startswith("chronosite"):
        base = "ChronoSite-Net"
    elif arch_low.startswith("stack"):
        base = "Logistic Stacker"
    elif arch_low.startswith("meds"):
        base = "MEDS-Pretrained Encoder"
    else:
        base = clean_arch.replace("_", " ").title()

    qualifiers: list[str] = []
    r = dict(row or {})
    n_feat = _num(r.get("n_features"))
    inputs_str = str(r.get("inputs") or "").lower()

    has_no_drg = any(tag in run_low or tag in arch_low for tag in ("nodrg", "no_drg", "discharge_only"))
    if "recal" in run_low or ("recal" in arch_low and "Recalibrated" not in base):
        qualifiers.append("Recalibrated")
    if has_no_drg and "no-DRG" not in base:
        qualifiers.append(f"{int(n_feat)}f no-DRG" if n_feat else "no-DRG")
    elif n_feat is not None and not re.search(r"\b\d+f\b", base):
        qualifiers.append(f"{int(n_feat)}f")
    elif not re.search(r"\b\d+f\b", base):
        if "464" in run_low:
            qualifiers.append("464f")
        elif "463" in run_low:
            qualifiers.append("463f")
        elif "98f" in run_low or "c520" in run_low:
            qualifiers.append("98f")
        elif "96f" in run_low:
            qualifiers.append("96f")
        elif "encounter fields" in inputs_str and "procedure groups" in inputs_str:
            qualifiers.append("Expanded Features")
        elif "encounter fields" in inputs_str:
            qualifiers.append("+Encounter")

    if "intra-stay tokens" in inputs_str and not any(k in base for k in ("Tokens", "Champion v2", "Champion v3")):
        qualifiers.append("+ tokens")
    if "prior-visit history" in inputs_str and "History" not in base:
        qualifiers.append("+ history")

    seeds_raw = str(r.get("seeds") or "").strip()
    if seeds_raw and seeds_raw.lower() != "nan":
        seed_tokens = [s for s in re.split(r"[\s,]+", seeds_raw) if s]
        if len(seed_tokens) > 1:
            qualifiers.append(f"{len(seed_tokens)}-seed")

    plat = str(r.get("platform") or "").lower()
    if plat.startswith("cpu"):
        qualifiers.append("CPU")

    if trailing_tag:
        t_clean = trailing_tag.strip(" []()")
        if t_clean and t_clean.lower() not in base.lower():
            qualifiers.append(t_clean)

    if qualifiers:
        return f"{base} ({', '.join(qualifiers)})"
    return base


def build_display_names(
    ledger: pd.DataFrame,
    overrides: Mapping[str, str] | None = None,
    extra_ids: Sequence[str] = (),
) -> dict[str, str]:
    """Build a collision-free ``{raw_model_id: human_readable_name}`` map across a ledger."""
    custom = {str(k): str(v) for k, v in (overrides or {}).items() if str(v).strip()}
    provisional: dict[str, tuple[str, str]] = {"comparator": ("Comparator (Champion v1)", "")}
    for r in ledger.to_dict(orient="records"):
        mid = str(r["model_id"])
        run = str(r.get("run") or (mid.split("/", 1)[0] if "/" in mid else ""))
        name = custom.get(mid) or format_model_name(mid, r)
        provisional[mid] = (name, run)
    for mid in extra_ids:
        s_mid = str(mid)
        if s_mid not in provisional:
            run = s_mid.split("/", 1)[0] if "/" in s_mid else ""
            provisional[s_mid] = (custom.get(s_mid) or format_model_name(s_mid), run)

    counts: dict[str, int] = {}
    for name, _ in provisional.values():
        counts[name] = counts.get(name, 0) + 1

    resolved: dict[str, str] = {}
    seen_final: set[str] = set()
    for mid, (name, run) in provisional.items():
        cand = f"{name} [{run}]" if (counts.get(name, 0) > 1 and run and mid not in custom) else name
        if cand in seen_final and mid != "comparator":
            cand = f"{name} [{mid}]"
        seen_final.add(cand)
        resolved[mid] = cand
    return resolved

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
    ins_low = led["inputs"].fillna("").astype(str).str.lower()
    has_extra_ef = ins_low.str.contains("encounter fields") | ins_low.str.contains("procedure groups")
    has_tok_hist = ins_low.str.contains("intra-stay tokens") | ins_low.str.contains("prior-visit history")
    base_only = ~has_extra_ef & ~has_tok_hist

    def _max_auc(mask: pd.Series) -> Any:
        sub = led.loc[mask, "auroc"].dropna()
        return _r3(sub.max()) if len(sub) else None

    progression = {
        "base_trees_max_auroc": _max_auc(base_only & led["family"].isin(["manuscript", "trees"])),
        "base_deep_max_auroc": _max_auc(base_only & led["family"].isin(["deep_tabular", "other"])),
        "base_blend_max_auroc": _max_auc((~has_extra_ef) & led["family"].isin(["blend", "stacker"])),
        "tokens_or_history_alone_max_auroc": _max_auc((~has_extra_ef) & has_tok_hist & ~led["family"].isin(["blend", "stacker"])),
        "expanded_trees_max_auroc": _max_auc(has_extra_ef & led["family"].isin(["trees_extra_inputs"])),
        "expanded_deep_max_auroc": _max_auc(has_extra_ef & led["family"].isin(["deep_extra_inputs", "other"])),
        "expanded_blend_max_auroc": _max_auc(has_extra_ef & led["family"].isin(["blend", "stacker"])),
    }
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
        "progression": progression,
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


DEFAULT_ALLOWED_NUMBERS: tuple[str, ...] = ("30-day", "365-day", "95% CI", "top 5%", "top 10%", "top 20%")


def _strip_allowed_phrases(text: str, allowed_numbers: Sequence[str]) -> str:
    """Blank out exact whole-phrase matches from ``allowed_numbers`` before checking numeric tokens."""
    out = str(text)
    phrases = sorted({str(p).strip() for p in allowed_numbers if str(p).strip()}, key=len, reverse=True)
    for ph in phrases:
        pat = re.compile(r"(?<![A-Za-z0-9_])" + re.escape(ph) + r"(?![A-Za-z0-9_%])", re.IGNORECASE)
        out = pat.sub(" ", out)
    return out


def check_findings(findings: Sequence[str], facts: Mapping[str, Any], *, allowed_numbers: Sequence[str] | None = None) -> list[str]:
    """Numbers quoted in the person-written findings (T3) that are not in the facts file (like ``check_manuscript_text.py`` does for
    the manuscript). Whole phrases in ``allowed_numbers`` (defaults to :data:`DEFAULT_ALLOWED_NUMBERS`) are ignored; bare numbers
    such as ``30`` or ``95%`` must still appear in ``facts``. Returns the unmatched numbers; an empty list means every number is backed."""
    known = _fact_numbers(facts)
    known_nocomma = {k.replace(",", "") for k in known}
    phrases = list(DEFAULT_ALLOWED_NUMBERS) + ([str(x) for x in allowed_numbers] if allowed_numbers else [])
    bad = []
    for text in findings:
        cleaned = _strip_allowed_phrases(str(text), phrases)
        for n in re.findall(r"(?<![\w.])-?\d[\d,]*\.?\d*%?", cleaned):
            core = n.rstrip("%").rstrip(".")
            if core in known or core.replace(",", "") in known_nocomma:
                continue
            bad.append(n)
    return bad


def _summary_sentences(f: Mapping[str, Any], name_map: Mapping[str, str] | None = None) -> list[str]:
    nm = name_map or {}
    disp = lambda m: nm.get(str(m), str(m))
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
        s.append(f"The best passing model, {disp(b['model_id'])}, has an AUROC of {b['auroc']:.3f}, a gain of {b['auroc_delta']:.3f}{ci} over the comparator.")
    if f.get("primary_comparisons"):
        p_disp = [disp(m) for m in f["primary_comparisons"]]
        s.append(f"Primary comparisons named in advance: {', '.join(p_disp)}; the other {f['n_exploratory']} are exploratory.")
    else:
        s.append(f"No primary comparison was named in advance: all {f['n_models']} comparisons are exploratory.")
    return s


def _executive_narrative(f: Mapping[str, Any], cfg: Mapping[str, Any], name_map: Mapping[str, str]) -> list[str]:
    """Concise scientific narrative tying the modelling progression together."""
    custom = cfg.get("executive_narrative")
    if custom:
        return [str(custom)] if isinstance(custom, str) else [str(x) for x in custom if str(x).strip()]

    prog = f.get("progression") or {}
    ch_auc = f.get("champion_auroc")
    bt = prog.get("base_trees_max_auroc")
    bd = prog.get("base_deep_max_auroc")
    bb = prog.get("base_blend_max_auroc")
    th = prog.get("tokens_or_history_alone_max_auroc")
    et = prog.get("expanded_trees_max_auroc")
    ed = prog.get("expanded_deep_max_auroc")
    eb = prog.get("expanded_blend_max_auroc")
    best = f.get("best_passing")
    disp = lambda m: name_map.get(str(m), str(m))

    paras: list[str] = []
    if bt is not None or bd is not None:
        t_txt = f" (best tree baseline AUROC {bt:.3f}" + (f" vs comparator {ch_auc:.3f})" if ch_auc is not None else ")") if bt is not None else ""
        d_txt = f" and standalone deep tabular networks reach AUROC {bd:.3f}" if bd is not None else ""
        paras.append(
            f"1. Baseline manuscript features hit an information ceiling across model families: On the prespecified index-stay summary features alone{t_txt}{d_txt}. "
            "Swapping gradient-boosted trees for deep tabular backbones (TabM, FT-Transformer, ResNet-MLP, MLP, OHDSI DeepPLP) yields virtual parity rather than a step-change gain, showing that flat stay-level summaries constrain discrimination more than model architecture."
        )
    if th is not None or bb is not None:
        seq_txt = f" (standalone sequence/history models reach AUROC {th:.3f}" if th is not None else " ("
        bl_txt = f", and blending with the tree comparator reaches AUROC {bb:.3f})" if bb is not None else ")"
        paras.append(
            f"2. Intra-stay clinical tokens and prior-visit history add orthogonal trajectory signal: Incorporating day-by-day inpatient event tokens (Seq) and longitudinal prior-admission timelines (SARD, Fused) captures acute clinical trajectory dynamics{seq_txt.rstrip('(')}{bl_txt if (th is not None or bb is not None) else ''}. "
            "Even where standalone sequence networks require regularization against calibration drift, their predictions diversify tree ensembles and improve top-decile sensitivity."
        )
    if et is not None or ed is not None:
        et_s = f"standalone boosted trees to AUROC {et:.3f}" if et is not None else "standalone boosted trees"
        ed_s = f" and standalone deep tabular networks (TabM) to AUROC {ed:.3f}" if ed is not None else ""
        paras.append(
            f"3. Expanded encounter and procedure-group features drive the largest standalone lift: Extending the input representation with structured encounter context and inpatient procedure rollups lifts {et_s}{ed_s}, clearing blocking promotion-gate checks without ensembling."
        )
    if best is not None:
        eb_txt = f"AUROC {best['auroc']:.3f} (+{best['auroc_delta']:.3f} over {f['champion_id']})" if best.get("auroc_delta") is not None else f"AUROC {best['auroc']:.3f}"
        paras.append(
            f"4. Multi-family blends and operational deployment caveats: Combining complementary inductive biases—gradient-boosted trees, TabM, and intra-stay token encoders—produces the top gate-passing model ({disp(best['model_id'])}, {eb_txt}{f', expanded blend ceiling {eb:.3f}' if eb is not None and eb != best['auroc'] else ''}). "
            "For real-time bedside deployment at discharge, models relying on post-discharge billing DRG codes must be separated from discharge-available clinical features, and temporal missingness or subgroup calibration shifts require ongoing post-deployment monitoring."
        )
    if not paras:
        paras.append(
            "This report tracks the progression from prespecified manuscript baselines on flat stay summaries to intra-stay token encoders, expanded encounter and procedure features, and multi-family ensembles under the frozen temporal promotion gate."
        )
    return paras


def _note_text(item: Mapping[str, Any]) -> str:
    """The text of one A2 entry, from ``operational_notes`` (``note``) or ``known_issues`` (``what``)."""
    return str(item.get("note") or item.get("what") or "").strip()


def _operational_notes_table(cfg: Mapping[str, Any], name_map: Mapping[str, str]) -> pd.DataFrame:
    """A2: Plain-English operational and methodological notes (replaces raw True/False bug-tracker columns)."""
    raw_notes = list(cfg.get("operational_notes") or [])
    rows: list[dict[str, str]] = []
    for item in raw_notes:
        scope_raw = str(item.get("scope") or item.get("model") or "General").strip()
        scope = name_map.get(scope_raw, format_model_name(scope_raw) if "/" in scope_raw else scope_raw)
        note = _note_text(item)
        if note:
            rows.append({"Model / Scope": scope, "Operational note": note})
    for item in cfg.get("known_issues") or []:
        scope_raw = str(item.get("model") or item.get("scope") or "General").strip()
        scope = name_map.get(scope_raw, format_model_name(scope_raw) if "/" in scope_raw else scope_raw)
        note = _note_text(item)
        if note:
            rows.append({"Model / Scope": scope, "Operational note": note})
    return pd.DataFrame(rows, columns=["Model / Scope", "Operational note"])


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


def _leaderboard(
    led: pd.DataFrame,
    *,
    primaries: Sequence[str],
    newest: str | None,
    name_map: Mapping[str, str],
    include_run_id: bool = False,
) -> pd.DataFrame:
    newest_auc = None
    if newest is not None and newest in set(led["model_id"]):
        newest_auc = float(led.loc[led["model_id"] == newest, "auroc"].iloc[0])
    newest_col = f"AUROC vs {name_map.get(newest, str(newest))} (point)" if newest else None
    rows = []
    for r in _family_order(led).to_dict(orient="records"):
        mid = r["model_id"]
        row_out: dict[str, Any] = {"Model": name_map.get(mid, mid)}
        if include_run_id:
            row_out["Run ID"] = mid
        row_out.update({
            "Family": FAMILY_LABELS.get(r["family"], r["family"]),
            "Inputs": _labelled_inputs(r["inputs"]),
            "AUROC (95% CI)": _ci(r["auroc"], r["auroc_lo95"], r["auroc_hi95"]),
            "AUPRC": _f(r["auprc"]),
            "Brier": _f(r["brier"]),
            "Slope": _f(r["slope"], 2),
            "O/E": _f(r["oe"], 2),
            "ECE": _f(r["ece"]),
            "Sens top 10%": _f(r["sens_top10"]),
            "PPV top 10%": _f(r["ppv_top10"]),
            "AUROC gain vs comparator (95% CI)": _ci(r["auroc_delta"], r["auroc_delta_lo95"], r["auroc_delta_hi95"]),
            **({newest_col: _f(None if newest_auc is None or _num(r["auroc"]) is None else r["auroc"] - newest_auc)} if newest_col else {}),
            "Gate": {True: "pass", False: "fail"}.get(r["gate_passed"], "not judged"),
            "Failing checks": _format_gate_check(r["failing_checks"] or ""),
            "Comparison": "primary" if mid in primaries else "exploratory",
        })
        rows.append(row_out)
    return pd.DataFrame(rows)


def _criteria_table(recs: Mapping[str, Mapping[str, Any]]) -> pd.DataFrame:
    rec = next((r for r in recs.values() if r.get("gate")), None)
    if rec is None:
        return pd.DataFrame(columns=["Criterion", "Threshold", "Blocking"])
    seen, rows = set(), []
    for g in rec["gate"]:
        name = _format_gate_check(_generic_check(g["check"]))
        if name in seen:
            continue
        seen.add(name)
        rows.append({"Criterion": name, "Threshold": g.get("threshold"), "Blocking": "yes" if g.get("blocking", True) else "reported only"})
    c = rec.get("criteria") or {}
    rows.append({"Criterion": "Groups judged only with at least this many events and non-events", "Threshold": c.get("min_group_events"),
                 "Blocking": "-"})
    rows.append({"Criterion": "Bootstrap draws (paired)", "Threshold": c.get("n_boot"), "Blocking": "-"})
    return pd.DataFrame(rows)


#: OMOP standard race concepts. 0 is "No matching concept": the source value was empty or did not map.
_RACE_CONCEPT_LABELS: dict[str, str] = {
    "0": "Unknown / No matching concept",
    "8515": "Asian",
    "8516": "Black or African American",
    "8522": "Other race",
    "8527": "White",
    "8552": "Unknown",
    "8557": "Native Hawaiian or Other Pacific Islander",
    "8657": "American Indian or Alaska Native",
}
_SUBGROUP_LABELS: dict[str, str] = {"race_concept_id": "race", "age_band": "age band"}


def _format_subgroup_group(subgroup: str, group: Any) -> str:
    """A race concept id as its name (also when it was read as a float, ``8527.0``); any other group unchanged."""
    txt = str(group)
    return _RACE_CONCEPT_LABELS.get(re.sub(r"\.0$", "", txt), txt) if subgroup == "race_concept_id" else txt


def _format_gate_check(check: Any) -> str:
    """Gate check names, one or several joined by ``;``, without site labels, column names or race concept ids. Only a race check's own
    brackets are translated: ``Worst sex group: ... (0)`` is not a race."""
    txt = re.sub(r"(Worst race_concept_id group:[^();]*\()(\d+(?:\.0)?)(?=[;)])",
                 lambda m: m.group(1) + _format_subgroup_group("race_concept_id", m.group(2)), str(scrub_site_labels(check) or ""))
    for col, label in _SUBGROUP_LABELS.items():
        txt = txt.replace(f"Worst {col} group", f"Worst {label} group")
    return txt


def _gate_detail(led: pd.DataFrame, recs: Mapping[str, Mapping[str, Any]], show: Sequence[str], name_map: Mapping[str, str]) -> pd.DataFrame:
    rows = []
    for mid in show:
        for g in (recs.get(mid) or {}).get("gate", []):
            rows.append({"Model": name_map.get(mid, mid), "Check": _format_gate_check(g["check"]), "Value": _f(g.get("value"), 4), "Threshold": g.get("threshold"),
                         "Pass": {True: "yes", False: "no"}.get(g.get("passed"), "not judged"), "Blocking": "yes" if g.get("blocking", True) else "no"})
    return pd.DataFrame(rows, columns=["Model", "Check", "Value", "Threshold", "Pass", "Blocking"])


def _pairs_table(led: pd.DataFrame, pairs_cfg: Sequence[Mapping[str, Any]], pairwise: Sequence[Mapping[str, Any]], name_map: Mapping[str, str]) -> pd.DataFrame:
    auc = dict(zip(led["model_id"], led["auroc"]))
    disp = lambda m: name_map.get(str(m), format_model_name(str(m))) if m is not None else ""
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
        a_disp, b_disp = disp(a), disp(b)
        rows.append({"Comparison": p.get("name", f"{b_disp} vs {a_disp}"), "Kind": p.get("kind", ""), "Without (a)": a_disp, "With (b)": b_disp,
                     "AUROC gain b - a (95% CI)": gain, "Keep / drop (interval above 0)": rule})
    return pd.DataFrame(rows, columns=["Comparison", "Kind", "Without (a)", "With (b)", "AUROC gain b - a (95% CI)", "Keep / drop (interval above 0)"])


def _subgroup_table(recs: Mapping[str, Mapping[str, Any]], show: Sequence[str], name_map: Mapping[str, str]) -> pd.DataFrame:
    rows = []
    champ_done = set()
    comp_label = name_map.get("comparator", "Comparator (Champion v1)")
    for mid in show:
        m_disp = name_map.get(mid, mid)
        sg = ((recs.get(mid) or {}).get("curves") or {}).get("subgroups") or {}
        for name, block in sg.items():
            for g in block.get("groups", []):
                grp_label = _format_subgroup_group(name, g["group"])
                if (name, grp_label) not in champ_done and g.get("auroc_champion") is not None:
                    rows.append({"Model": comp_label, "Subgroup": name, "Group": grp_label, "AUROC": _f(g.get("auroc_champion")),
                                 "O/E": _f(g.get("oe_champion"), 2)})
                    champ_done.add((name, grp_label))
                rows.append({"Model": m_disp, "Subgroup": name, "Group": grp_label, "AUROC": _f(g.get("auroc")), "O/E": _f(g.get("oe"), 2)})
            if block.get("hidden"):
                rows.append({"Model": m_disp, "Subgroup": name, "Group": f"{block['hidden']} group(s) hidden (too few events)", "AUROC": "", "O/E": ""})
    t = pd.DataFrame(rows, columns=["Model", "Subgroup", "Group", "AUROC", "O/E"])
    return t.sort_values(["Subgroup", "Group", "Model"], kind="stable").reset_index(drop=True) if len(t) else t


def _transport_table(recs: Mapping[str, Mapping[str, Any]], show: Sequence[str], loso: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
                     name_map: Mapping[str, str]) -> pd.DataFrame:
    rows = []
    for mid in show:
        r = recs.get(mid) or {}
        sr = (r.get("curves") or {}).get("site_range") or {}
        drop = _gate_value(r.get("gate"), "Worst site: AUROC drop")
        rows.append({"Model": name_map.get(mid, mid), "Worst-site AUROC drop vs comparator": _f(drop),
                     "AUROC range over sites": " to ".join(_f(x) for x in sr.get("auroc_range", []) if x is not None),
                     "O/E range over sites": " to ".join(_f(x, 2) for x in sr.get("oe_range", []) if x is not None),
                     "Sites judged": f"{sr['n_judged']} of {sr['n_sites']}" if sr else ""})
    loso_items = [loso] if isinstance(loso, Mapping) else list(loso or [])
    for item in loso_items:
        m_raw = str(item.get("model", "Comparator"))
        m_disp = name_map.get(m_raw, m_raw)
        oe_txt = ""
        if item.get("oe_range"):
            oe_txt = " to ".join(_f(x, 2) for x in item["oe_range"] if x is not None)
        elif item.get("mean_oe") is not None:
            oe_txt = f"mean {_f(item.get('mean_oe'), 2)}"
        rows.append({"Model": f"LOSO Arena: {m_disp}", "Worst-site AUROC drop vs comparator": "",
                     "AUROC range over sites": f"mean {_f(item.get('mean_auroc'))}, worst {_f(item.get('worst_auroc'))}",
                     "O/E range over sites": oe_txt, "Sites judged": str(item.get("sites_judged", ""))})
    return pd.DataFrame(rows, columns=["Model", "Worst-site AUROC drop vs comparator", "AUROC range over sites", "O/E range over sites", "Sites judged"])


def _capacity_table(recs: Mapping[str, Mapping[str, Any]], show: Sequence[str], min_cell: int, name_map: Mapping[str, str]) -> pd.DataFrame:
    rows = []
    for mid in show:
        c = (recs.get(mid) or {}).get("curves") or {}
        cap = {round(float(x["share"]), 2): x for x in c.get("capacity", [])}
        cnt = {round(float(x["share"]), 2): x for x in c.get("capacity_counts", [])}
        for s in (0.05, 0.10, 0.20):
            k = cap.get(s, {})
            n = cnt.get(s, {})
            extra = None if "caught_champion" not in n else n["caught_model"] - n["caught_champion"]
            rows.append({"Model": name_map.get(mid, mid), "Share flagged": f"{s:.0%}", "Sensitivity": _f(k.get("sensitivity_model")), "PPV": _f(k.get("ppv_model")),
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


def _running_table(led: pd.DataFrame, show: Sequence[str], registry: pd.DataFrame | None, ids: Mapping[str, str], name_map: Mapping[str, str]) -> pd.DataFrame:
    rows = []
    size = {} if registry is None else dict(zip(registry["registry_id"], registry["bundle_mb"]))
    for mid in show:
        r = led.loc[led["model_id"] == mid]
        if not len(r):
            continue
        r = r.iloc[0]
        ins = [i.strip() for i in str(r["inputs"]).split(";") if i.strip()]
        rows.append({"Model": name_map.get(mid, mid), "Platform": r["platform"] or "not recorded", "Fit time (s)": _f(r["fit_seconds"], 1) or "not recorded",
                     "Scoring time per 1,000 stays (ms)": _f(None if _num(r["score_seconds"]) is None else 1000 * r["score_seconds"], 1) or "not recorded",
                     "Inputs and when each is available": "; ".join(f"{i}: {INPUT_SETS.get(i, 'not recorded')}" for i in ins),
                     "Bundle (MB)": _f(size.get(ids.get(mid)), 1) if ids.get(mid) else "not registered"})
    return pd.DataFrame(rows, columns=["Model", "Platform", "Fit time (s)", "Scoring time per 1,000 stays (ms)", "Inputs and when each is available", "Bundle (MB)"])


def _decision_table(recs: Mapping[str, Mapping[str, Any]], show: Sequence[str], name_map: Mapping[str, str]) -> pd.DataFrame:
    rows = []
    for mid in show:
        nb = ((recs.get(mid) or {}).get("curves") or {}).get("net_benefit_delta") or {}
        for x in nb.get("rows", []):
            rows.append({"Model": name_map.get(mid, mid), "Threshold": f"{x['threshold']:.2f}", "Net benefit": _f(x.get("net_benefit"), 4),
                         "Comparator net benefit": _f(x.get("net_benefit_champion"), 4),
                         "Difference (95% CI)": _ci(x.get("delta"), x.get("delta_lo"), x.get("delta_hi"), 4)})
    return pd.DataFrame(rows, columns=["Model", "Threshold", "Net benefit", "Comparator net benefit", "Difference (95% CI)"])


def _attribution_table(attr: Mapping[str, Mapping[str, Any]], name_map: Mapping[str, str]) -> pd.DataFrame:
    """D13: AUROC drop per feature group (grouped permutation) and per masked token domain or prior-visit set (masking)."""
    rows = []
    champ = None
    comp_label = name_map.get("comparator", "Comparator (Champion v1)")
    for mid, a in attr.items():
        m_disp = name_map.get(mid, format_model_name(mid))
        for method, key in (("permutation", "groups"), ("masking", "masking")):
            for g in a.get(key) or []:
                rows.append({"Model": m_disp, "Method": method, "Feature group": g["group"], "Columns": "" if g.get("n_columns") is None else str(int(g["n_columns"])),
                             "AUROC drop (95% CI)": _ci(g.get("auroc_drop"), g.get("lo"), g.get("hi"), 4), "_drop": g.get("auroc_drop"),
                             "_lo": g.get("lo"), "_hi": g.get("hi")})
        if champ is None and a.get("champion_groups"):
            champ = a["champion_groups"]
    for g in champ or []:
        rows.append({"Model": comp_label, "Method": "permutation", "Feature group": g["group"],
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


def _shap_table(attr: Mapping[str, Mapping[str, Any]], name_map: Mapping[str, str], *, top: int = 20) -> pd.DataFrame:
    """D12: the ``top`` features by (weighted) mean |SHAP| for each model with tree parts, and for the comparator."""
    rows = []
    champ = None
    comp_label = name_map.get("comparator", "Comparator (Champion v1)")
    for mid, a in attr.items():
        m_disp = name_map.get(mid, format_model_name(mid))
        parts = a.get("tree_shap") or []
        if champ is None and a.get("champion_tree_shap"):
            champ = a["champion_tree_shap"]
        for k, r in enumerate(_combine_parts(parts, top), 1):
            rows.append({"Model": m_disp, "Rank": k, "Feature": r["feature"], "Feature group": r["group"], "Mean |SHAP| (log-odds)": _f(r["score"], 4),
                         "Higher value": "" if r["direction"] is None else ("raises risk" if r["direction"] > 0 else "lowers risk"),
                         "Tree parts": ", ".join(dict.fromkeys(r["parts"])), "Method": (parts[0].get("method") if parts else "")})
    for k, r in enumerate(_combine_parts(champ or [], top), 1):
        rows.append({"Model": comp_label, "Rank": k, "Feature": r["feature"], "Feature group": r["group"], "Mean |SHAP| (log-odds)": _f(r["score"], 4),
                     "Higher value": "" if r["direction"] is None else ("raises risk" if r["direction"] > 0 else "lowers risk"),
                     "Tree parts": ", ".join(dict.fromkeys(r["parts"])), "Method": "TreeSHAP (log-odds)"})
    return pd.DataFrame(rows, columns=["Model", "Rank", "Feature", "Feature group", "Mean |SHAP| (log-odds)", "Higher value", "Tree parts", "Method"])


def _tuning_table(tune: Mapping[str, Mapping[str, Any]], name_map: Mapping[str, str]) -> pd.DataFrame:
    rows = []
    for mid, t in tune.items():
        trials = t.get("trials", [])
        keys = sorted({k for tr in trials for k in tr if k not in ("trial", "auroc", "slope", "seconds")})
        best = t.get("best_trial")
        b = next((tr for tr in trials if tr.get("trial") == best), {})
        rows.append({"Network": name_map.get(mid, format_model_name(mid)), "Run ID": mid,
                     "Searched": ", ".join(keys) or "(command-line setting only)", "Trials": len(trials),
                     "Chosen setting": json.dumps(t.get("best") or {}, sort_keys=True) if t.get("best") else "command-line setting",
                     "Tuning-slice AUROC": _f(b.get("auroc")), "Tuning slice from": t.get("tuning_cutoff")})
    return pd.DataFrame(rows, columns=["Network", "Run ID", "Searched", "Trials", "Chosen setting", "Tuning-slice AUROC", "Tuning slice from"])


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


def _legend_outside(ax) -> None:
    """Legend to the right of the axes, so that a long list of models does not cover the curves (``_save_fig`` saves the full width)."""
    ax.legend(fontsize=7, frameon=False, loc="upper left", bbox_to_anchor=(1.02, 1.0), borderaxespad=0)


def _save_fig(fig, path: Path) -> Path:
    """Save a figure with every text it draws (titles, axis labels, ticks, legend) also written into the PNG's text chunk,
    so the privacy check reads what the pixels show (item 28: PNGs were not text-scanned)."""
    from matplotlib.text import Text

    path.parent.mkdir(parents=True, exist_ok=True)
    drawn = sorted({t.get_text() for t in fig.findobj(Text) if t.get_visible() and t.get_text().strip()})
    fig.savefig(str(path), dpi=150, bbox_inches="tight", facecolor="white", metadata={"Description": "\n".join(drawn)})
    return path


def _model_colors(models: Sequence[str], name_map: Mapping[str, str]) -> dict[str, tuple[str, str]]:
    comp_label = name_map.get("comparator", "Comparator (Champion v1)")
    out: dict[str, tuple[str, str]] = {"comparator": (_INK, "o"), comp_label: (_INK, "o")}
    k = 0
    for m in models:
        if m not in out:
            col_mk = (_COLORS[k % len(_COLORS)], _MARKERS[k % len(_MARKERS)])
            out[m] = col_mk
            out[name_map.get(m, m)] = col_mk
            k += 1
    return out


def _figures(led: pd.DataFrame, recs: Mapping[str, Mapping[str, Any]], focus: Sequence[str], best_pair: str | None,
             d6: pd.DataFrame, fig_dir: Path, label: str, tiers: Sequence[float], name_map: Mapping[str, str], *,
             forest: Sequence[str]) -> list[tuple[str, Path]]:
    out: list[tuple[str, Path]] = []
    sfx = f"_{label}" if label else ""
    led_o = _family_order(led).reset_index(drop=True)
    colors = _model_colors(focus, name_map)
    comp_label = name_map.get("comparator", "Comparator (Champion v1)")

    # F1 forest plot
    f1 = led_o[led_o["auroc_delta"].notna()]
    f1_filtered = False
    if len(f1) > 40:
        f1 = f1[f1["model_id"].isin(set(forest))]
        f1_filtered = True
    if len(f1):
        fig = _fig(7.4, 0.32 * len(f1) + 1.2)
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
        ax.set_yticklabels([name_map.get(m, m) for m in f1["model_id"]], fontsize=7, color=_INK)
        xlabel = "AUROC gain vs comparator (95% CI); filled = gate passed"
        if f1_filtered:
            xlabel += " (selected models; full ledger in D1a)"
        ax.set_xlabel(xlabel, fontsize=8, color=_INK2)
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
        fig = _fig(5.2, 4.6)
        ax = fig.add_subplot(111)
        ch = items[0][1]["calibration"].get("champion")
        series = ([(comp_label, ch)] if ch else []) + [(m, c["calibration"]["model"]) for m, c in items]
        hi = max(max(x["mean_predicted"], x["observed"]) for _, s in series for x in s)
        ax.plot([0, hi], [0, hi], color=_INK2, linewidth=1, linestyle="--")
        for m, s in series:
            col, mk = colors.get(m, (_COLORS[0], "o"))
            ax.plot([x["mean_predicted"] for x in s], [x["observed"] for x in s], color=col, marker=mk, markersize=5, linewidth=2,
                    label=name_map.get(m, m))
        ax.set_xlabel("Mean predicted risk (decile)", fontsize=8, color=_INK2)
        ax.set_ylabel("Observed readmission rate", fontsize=8, color=_INK2)
        _style(ax)
        _legend_outside(ax)
        out.append(("F2. Calibration by decile of predicted risk", _save_fig(fig, fig_dir / f"F2_calibration{sfx}.png")))

    # F3 sensitivity vs share flagged
    items = list(per_model("capacity"))
    if items:
        fig = _fig(5.6, 4.0)
        ax = fig.add_subplot(111)
        cap0 = items[0][1]["capacity"]
        if cap0 and "sensitivity_champion" in cap0[0]:
            col, _ = colors[comp_label]
            ax.plot([100 * x["share"] for x in cap0], [x["sensitivity_champion"] for x in cap0], color=col, linewidth=2, label=comp_label)
        for m, c in items:
            col, _ = colors.get(m, (_COLORS[0], "o"))
            ax.plot([100 * x["share"] for x in c["capacity"]], [x["sensitivity_model"] for x in c["capacity"]], color=col, linewidth=2,
                    label=name_map.get(m, m))
        ax.axvline(10, color=_INK2, linewidth=1, linestyle=":")
        ax.set_xlabel("Share of stays flagged (%)", fontsize=8, color=_INK2)
        ax.set_ylabel("Sensitivity", fontsize=8, color=_INK2)
        _style(ax)
        _legend_outside(ax)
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
            ax.plot(x, [m.get(f"{key}_champion") for m in mon], color=_INK, linewidth=2, marker="o", markersize=4, label=comp_label)
            col, mk = colors.get(best_pair, (_COLORS[0], "s"))
            ax.plot(x, [m.get(key) for m in mon], color=col, linewidth=2, marker=mk, markersize=4, label=name_map.get(best_pair, str(best_pair)))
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
        fig = _fig(6.2, 0.3 * len(labels) + 1.2)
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
        fig = _fig(5.8, 4.2)
        ax = fig.add_subplot(111)
        dc0 = items[0][1]["decision_curve"]
        t = [x["threshold"] for x in dc0]
        top = max(x["net_benefit"] for _, c in items for x in c["decision_curve"])
        ax.plot(t, [x["net_benefit_all"] for x in dc0], color=_INK2, linewidth=1.5, linestyle="--", label="treat all")
        ax.axhline(0, color=_INK2, linewidth=1, label="treat none")
        if "net_benefit_champion" in dc0[0]:
            ax.plot(t, [x["net_benefit_champion"] for x in dc0], color=_INK, linewidth=2, label=comp_label)
        for m, c in items:
            col, _ = colors.get(m, (_COLORS[0], "o"))
            ax.plot([x["threshold"] for x in c["decision_curve"]], [x["net_benefit"] for x in c["decision_curve"]], color=col, linewidth=2,
                    label=name_map.get(m, m))
        for v in tiers:
            ax.axvline(v, color=_INK2, linewidth=0.8, linestyle=":")
        ax.set_xlim(0.05, 0.35)
        ax.set_ylim(-0.01, max(0.02, top * 1.1))
        ax.set_xlabel("Decision threshold (dotted: risk-tier cut-points)", fontsize=8, color=_INK2)
        ax.set_ylabel("Net benefit", fontsize=8, color=_INK2)
        _style(ax)
        _legend_outside(ax)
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
    ``primary_comparisons`` (1-3 ledger model ids, C2), ``headline_models`` (extra ledger model ids to include in D1),
    ``display_names`` ({ledger model id: readable label}), ``registry_ids`` ({ledger model id: registry id}), ``pairs`` (D4:
    ``[{name, kind, a, b}]``), ``findings`` (T3 text; every number must be in the facts file, else :class:`ValueError` with
    ``strict_findings``; the same check covers the other texts below, including the A2 notes and ``next_steps``), ``allowed_numbers`` (extra whole-phrase terms ignored by :func:`check_findings`, extending
    :data:`DEFAULT_ALLOWED_NUMBERS`), ``banner`` (extra scope-note text appended after :data:`BANNER`, never replacing it), ``executive_narrative``
    (custom narrative paragraphs), ``narrative_chapter`` (``{title, sections: [{heading, paragraphs}]}`` placed before A0),
    ``formalizations`` (``{title, intro, items: [{name, formula, parameters, interpretation}]}`` placed before A0),
    ``section_leads`` (``{table_key: lead_text}`` shown under each main table heading D1-D13, D1a, A1, A2; warns on unknown keys),
    ``recommendation`` (``{title, paragraphs}`` placed right after Summary), ``operational_notes`` (A2: ``[{scope, note}]``),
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
    headline_cfg = list(cfg.get("headline_models") or [])
    known_ids = set(led["model_id"])
    missing_headline = [m for m in headline_cfg if m not in known_ids]
    if missing_headline:
        warnings.warn(
            f"headline_models entry(ies) not found in the ledger and omitted from D1: {missing_headline}",
            UserWarning,
            stacklevel=2,
        )
    champ_aucs = sorted({round(float(x), 3) for x in led["champion_auroc"].dropna()})
    if len(champ_aucs) > 1:
        warnings.warn(
            f"Runs in this report use different champion_auroc values ({champ_aucs}); "
            "verify that every model is judged against the same comparator.",
            UserWarning,
            stacklevel=2,
        )
    champ_bundles = sorted({str(r["champion_bundle"]["manifest_sha256"])[:12] for r in recs.values() if (r.get("champion_bundle") or {}).get("manifest_sha256")})
    bundle_text = (f"Runs in this report were judged against different champion bundles ({', '.join(champ_bundles)}): their gains and gate results "
                   "cannot be compared with each other.")
    if len(champ_bundles) > 1:
        warnings.warn(bundle_text, UserWarning, stacklevel=2)
    headline_extra = [m for m in headline_cfg if m in known_ids]
    focus = list(dict.fromkeys(primaries + registered + best_by_family + headline_extra))
    focus_rec = [m for m in focus if m in recs]
    ranked = led.sort_values("auroc", ascending=False)["model_id"].tolist()
    gate_show = list(dict.fromkeys(registered + primaries + [m for m in ranked if m not in registered][:3]))

    facts = comparison_facts(led, config=cfg, registry=reg, package_version=__version__, generated=generated)
    nav_chap = cfg.get("narrative_chapter") or None
    form_block = cfg.get("formalizations") or None
    sec_leads: Mapping[str, str] = dict(cfg.get("section_leads") or {})
    rec_block = cfg.get("recommendation") or None
    allowed_cfg = cfg.get("allowed_numbers")
    extra_allowed = [str(allowed_cfg)] if isinstance(allowed_cfg, str) else [str(x) for x in (allowed_cfg or [])]

    section_texts: list[tuple[str, str]] = [("findings", str(x)) for x in cfg.get("findings", [])]
    if str(cfg.get("banner") or "").strip():
        section_texts.append(("banner", str(cfg["banner"])))
    custom_exec = cfg.get("executive_narrative")
    if custom_exec:
        exec_list = [str(custom_exec)] if isinstance(custom_exec, str) else [str(x) for x in custom_exec if str(x).strip()]
        section_texts.extend(("executive_narrative", p) for p in exec_list)
    if nav_chap:
        for sec in nav_chap.get("sections", []):
            section_texts.extend(("narrative_chapter", str(p)) for p in sec.get("paragraphs", []))
    if form_block:
        if form_block.get("intro"):
            section_texts.append(("formalizations.intro", str(form_block["intro"])))
        for item in form_block.get("items", []):
            if item.get("interpretation"):
                section_texts.append(("formalizations.interpretation", str(item["interpretation"])))
    if sec_leads:
        for lead_k, lead_v in sec_leads.items():
            if lead_v:
                section_texts.append((f"section_leads.{lead_k}", str(lead_v)))
    if rec_block:
        section_texts.extend(("recommendation", str(p)) for p in rec_block.get("paragraphs", []))
    for notes_key in ("operational_notes", "known_issues"):
        section_texts.extend((notes_key, _note_text(item)) for item in cfg.get(notes_key) or [])
    steps_cfg = cfg.get("next_steps") or []
    next_steps = [steps_cfg] if isinstance(steps_cfg, str) else [str(x) for x in steps_cfg]
    section_texts.extend(("next_steps", x) for x in next_steps)

    bad: list[str] = []
    for sec_name, sec_text in section_texts:
        for num in check_findings([sec_text], facts, allowed_numbers=extra_allowed):
            bad.append(f"{sec_name}: {num}")
    if bad and strict_findings:
        raise ValueError(f"numbers in the report text that the facts file does not hold: {bad}")

    extra_attr_ids = list((cfg.get("attribution") or {}).keys()) + list((ledger.attrs.get("tune") or {}).keys())
    name_map = build_display_names(led, overrides=cfg.get("display_names"), extra_ids=extra_attr_ids)
    facts["display_names"] = {k: v for k, v in name_map.items() if k != "comparator"}

    tables: dict[str, tuple[str, pd.DataFrame]] = {}
    lb_all = _leaderboard(led, primaries=primaries, newest=newest, name_map=name_map, include_run_id=True)
    focus_ids = set(best_by_family) | set(primaries) | set(registered) | set(headline_extra)
    short = lb_all.loc[lb_all["Run ID"].isin(focus_ids)].drop(columns=["Run ID"]).reset_index(drop=True)
    tables["D1_leaderboard"] = ("D1. Held-out leaderboard: best per family, registered and primary models (full ledger with Run IDs in appendix D1a)", short)
    tables["D2_gate_criteria"] = ("D2. Promotion gate criteria", _criteria_table(recs))
    tables["D3_gate_detail"] = ("D3. Gate detail: registered and primary models and the top three others", _gate_detail(led, recs, gate_show, name_map))
    tables["D4_architecture_vs_inputs"] = ("D4. Architecture against inputs: comparisons fixed in advance",
                                           _pairs_table(led, cfg.get("pairs", []), ledger.attrs.get("pairwise", []), name_map))
    if reg is not None:
        d5 = reg.copy()
        d5.insert(1, "Model", d5["registry_id"].map(lambda r: name_map.get(inv[r], inv[r]) if r in inv else ""))
        d5.insert(2, "Run ID", d5["registry_id"].map(lambda r: inv.get(r, "")))
        auc = dict(zip(led["model_id"], led["auroc"]))
        d5.insert(5, "held-out AUROC", d5["Run ID"].map(lambda m: _f(auc.get(m)) if m else ""))
        tables["D5_registry"] = ("D5. Champion lineage and registry", d5)
    sg_show = list(dict.fromkeys(registered + primaries)) or focus_rec[:3]
    d6 = _subgroup_table(recs, sg_show, name_map)
    tables["D6_subgroups"] = ("D6. Subgroups (groups with fewer than the gate's minimum events hidden)", d6)
    tables["D7_transport"] = ("D7. Transport over sites (no site labels, no site counts)", _transport_table(recs, focus_rec, cfg.get("loso"), name_map))
    tables["D8_capacity"] = (f"D8. Capacity (counts rounded; under {min_cell} shown as <{min_cell})", _capacity_table(recs, focus_rec, min_cell, name_map))
    tables["D9_drift"] = ("D9. Data drift before and after the cutoff (the same for every model)", _drift_table(recs))
    tables["D10_running"] = ("D10. Running it", _running_table(led, focus, reg, ids, name_map))
    tables["D11_net_benefit"] = ("D11. Net benefit at fixed thresholds, difference from the comparator (paired bootstrap)", _decision_table(recs, focus_rec, name_map))
    attr_all = dict(ledger.attrs.get("attribution", {}))
    for mid, path in (cfg.get("attribution") or {}).items():  # backfilled files (scripts/backfill_attribution.py)
        attr_all[mid] = json.loads(Path(path).read_text(encoding="utf-8")) if isinstance(path, (str, Path)) else dict(path)
    attr = {m: a for m, a in attr_all.items() if m in set(focus) or m in set(cfg.get("attribution") or {})}
    d12 = _shap_table(attr, name_map)
    tables["D12_top_features"] = ("D12. Top 20 features by mean |SHAP| (TreeSHAP of the tree models and of the tree parts of blends)", d12)
    d13 = _attribution_table(attr, name_map)
    tables["D13_group_importance"] = ("D13. Importance by feature group (grouped permutation) and by token domain or prior visits (masking)",
                                      d13.drop(columns=["_drop", "_lo", "_hi"]))
    tables["A0a_feature_guide"] = ("A0a (guide). Input feature sets and clinical availability", pd.DataFrame(list(FEATURE_GUIDE_ROWS)))
    tables["A0b_model_guide"] = ("A0b (guide). Model architectures and inductive biases", pd.DataFrame(list(MODEL_GUIDE_ROWS)))
    tables["D1a_leaderboard_all"] = ("D1a (appendix). Held-out leaderboard, every model (with raw Run ID)", lb_all)
    tables["A1_tuning"] = ("A1 (appendix). Tuning", _tuning_table(ledger.attrs.get("tune", {}), name_map))
    tables["A2_operational_notes"] = ("A2 (appendix). Operational and methodological notes", _operational_notes_table(cfg, name_map))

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
        figs = _figures(led, recs, focus_rec, best_pair if best_pair in recs else None, d6, fdir, label, tiers, name_map, forest=focus) if figures else []
        if figures:
            figs += _attribution_figures(d12, d13, fdir, label)
        facts["figures"] = [p.name for _, p in figs]
        facts["findings_unbacked_numbers"] = bad
        (stage / f"deep_report_facts{sfx}.json").write_text(json.dumps(facts, indent=1, default=str), encoding="utf-8")
        led.to_csv(tdir / f"ledger{sfx}.csv", index=False)

        title = cfg.get("title", "Deep-model comparison on the temporal hold-out")
        sent = _summary_sentences(facts, name_map)
        exec_paras = _executive_narrative(facts, cfg, name_map)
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
        if len(champ_aucs) > 1:
            caveats.append(
                f"Runs in this report use different champion_auroc values ({champ_aucs}): "
                "verify that every model is judged against the same comparator."
            )
        if len(champ_bundles) > 1:
            caveats.append(bundle_text)
        if not isinstance(facts["n_heldout"], int):
            caveats.append("The records do not share one hold-out size: some were judged on different stays.")
        status = []
        if reg is not None and len(reg):
            for r in reg.to_dict(orient="records"):
                status.append(f"{r['registry_id']}: {r['status']}; inputs at scoring: {r['inputs_at_scoring']}.")
        status += next_steps

        guide_keys = ("A0a_feature_guide", "A0b_model_guide")
        main_table_keys = [
            k for k in clean
            if k not in guide_keys and not (k in ("A2_operational_notes", "D4_architecture_vs_inputs") and len(clean[k]) == 0)
        ]
        unknown_leads = sorted(set(sec_leads) - (set(clean) - set(guide_keys)))  # a lead of an empty table is known, only not printed
        if unknown_leads:
            warnings.warn(
                f"Unknown section_leads key(s) ignored (only main table keys are rendered): {unknown_leads}",
                UserWarning,
                stacklevel=2,
            )

        banner_extra = str(cfg.get("banner") or "").strip()
        banner_text = f"{BANNER} {banner_extra}".strip() if banner_extra else BANNER

        md = [f"# {title}", "", f"> *{banner_text}*", "",
              f"Generated {facts['generated']} with omop-duck-db {facts['package_version']}; comparator {facts['champion_id']}"
              + (f"; run label {label}" if label else "") + ".", "", "## Summary", "", " ".join(sent), ""]
        if rec_block:
            md += [f"## {rec_block.get('title', 'Recommendation')}", ""]
            for p in rec_block.get("paragraphs", []):
                md += [str(p), ""]
        md += ["## Executive Narrative", ""]
        for para in exec_paras:
            md += [para, ""]
        if nav_chap:
            md += [f"## {nav_chap.get('title', 'How we got here')}", ""]
            for sec in nav_chap.get("sections", []):
                if sec.get("heading"):
                    md += [f"### {sec['heading']}", ""]
                for p in sec.get("paragraphs", []):
                    md += [str(p), ""]
        if form_block:
            md += [f"## {form_block.get('title', 'Parameterizations and Mathematical Formalizations')}", ""]
            if form_block.get("intro"):
                md += [str(form_block["intro"]), ""]
            for item in form_block.get("items", []):
                md += [f"### {item.get('name', '')}", ""]
                if item.get("formula"):
                    md += ["```text", str(item["formula"]), "```", ""]
                if item.get("parameters"):
                    md += [f"**Parameterization:** {item['parameters']}", ""]
                if item.get("interpretation"):
                    md += [f"**Clinical / statistical role:** {item['interpretation']}", ""]
        md += ["## Model & Feature Guide (A0)", "",
               f"### {tables['A0a_feature_guide'][0]}", "", _md_table(clean["A0a_feature_guide"]), "",
               f"### {tables['A0b_model_guide'][0]}", "", _md_table(clean["A0b_model_guide"]), "",
               "## How every model was judged", "", *[f"- {x}" for x in t2], "", "## Findings", ""]
        md += ([f"- {x}" for x in cfg.get("findings", [])] or ["- _(to be written by the study team; every number must be in the facts file)_"])
        md += ["", "## Caveats", "", *[f"- {x}" for x in caveats], "", "## Status", "", *([f"- {x}" for x in status] or ["- no registry given"]), ""]
        for key in main_table_keys:
            md += [f"## {tables[key][0]}", ""]
            if key in sec_leads and sec_leads[key]:
                md += [str(sec_leads[key]), ""]
            md += [_md_table(clean[key]), ""]
        for cap, p in figs:
            md += [f"## {cap}", "", f"![{cap}](figures/{p.name})", ""]
        (stage / f"DeepReport{sfx}.md").write_text("\n".join(md), encoding="utf-8")

        style = ("body{font-family:Arial,Helvetica,sans-serif;max-width:1240px;margin:2em auto;color:#191919;font-size:14px;line-height:1.55}"
                 "table.t{border-collapse:collapse;font-size:12px;margin-bottom:1.2em;width:100%}table.t td,table.t th{border-bottom:1px solid #e6e6e6;"
                 "padding:4px 8px;text-align:left;vertical-align:top}table.t th{background:#f8f9fa;font-weight:600}"
                 ".scope-note{background:#f6f8fa;border-left:3px solid #8c959f;color:#57606a;padding:.6em .95em;font-size:12.5px;margin:.75em 0 1.25em 0}"
                 ".narrative{background:#fafbfc;border:1px solid #e6e8eb;border-radius:4px;padding:.9em 1.2em;margin:1em 0}"
                 ".formal-card{background:#f9fafb;border-left:3px solid #257de0;padding:.65em 1em;margin:.8em 0;border-radius:0 4px 4px 0}"
                 ".formula{background:#f1f3f5;border:1px solid #e2e6ea;border-radius:3px;padding:.5em .8em;font-family:'Cascadia Mono','Consolas','Courier New',monospace;font-size:12.5px;white-space:pre-wrap;margin:.4em 0}"
                 ".lead{color:#343a40;font-style:italic;margin:.1em 0 .6em 0}"
                 ".rec-box{background:#f0f6ff;border:1px solid #b8d4f8;border-left:4px solid #257de0;border-radius:4px;padding:1em 1.25em;margin:1em 0}"
                 "figcaption{color:#666;font-size:12px}")
        esc = html.escape
        body = [f"<h1>{esc(title)}</h1>", f"<div class='scope-note'>{esc(banner_text)}</div>",
                f"<p>Generated {esc(str(facts['generated']))} with omop-duck-db {esc(str(facts['package_version']))}; comparator {esc(str(facts['champion_id']))}.</p>",
                "<h2>Summary</h2>", f"<p>{esc(' '.join(sent))}</p>"]
        if rec_block:
            body.append(f"<div class='rec-box'><h2>{esc(str(rec_block.get('title', 'Recommendation')))}</h2>")
            for p in rec_block.get("paragraphs", []):
                body.append(f"<p>{esc(str(p))}</p>")
            body.append("</div>")
        body += ["<h2>Executive Narrative</h2><div class='narrative'>",
                 *[f"<p>{esc(para)}</p>" for para in exec_paras],
                 "</div>"]
        if nav_chap:
            body.append(f"<h2>{esc(str(nav_chap.get('title', 'How we got here')))}</h2>")
            for sec in nav_chap.get("sections", []):
                if sec.get("heading"):
                    body.append(f"<h3>{esc(str(sec['heading']))}</h3>")
                for p in sec.get("paragraphs", []):
                    body.append(f"<p>{esc(str(p))}</p>")
        if form_block:
            body.append(f"<h2>{esc(str(form_block.get('title', 'Parameterizations and Mathematical Formalizations')))}</h2>")
            if form_block.get("intro"):
                body.append(f"<p>{esc(str(form_block['intro']))}</p>")
            for item in form_block.get("items", []):
                body.append("<div class='formal-card'>")
                body.append(f"<h3>{esc(str(item.get('name', '')))}</h3>")
                if item.get("formula"):
                    body.append(f"<div class='formula'>{esc(str(item['formula']))}</div>")
                if item.get("parameters"):
                    body.append(f"<p><strong>Parameterization:</strong> {esc(str(item['parameters']))}</p>")
                if item.get("interpretation"):
                    body.append(f"<p><strong>Clinical / statistical role:</strong> {esc(str(item['interpretation']))}</p>")
                body.append("</div>")
        body += ["<h2>Model &amp; Feature Guide (A0)</h2>",
                 f"<h3>{esc(tables['A0a_feature_guide'][0])}</h3>",
                 clean["A0a_feature_guide"].to_html(index=False, border=0, classes="t", escape=True),
                 f"<h3>{esc(tables['A0b_model_guide'][0])}</h3>",
                 clean["A0b_model_guide"].to_html(index=False, border=0, classes="t", escape=True),
                 "<h2>How every model was judged</h2><ul>",
                 *[f"<li>{esc(x)}</li>" for x in t2], "</ul><h2>Findings</h2><ul>",
                 *([f"<li>{esc(x)}</li>" for x in cfg.get("findings", [])] or ["<li><em>to be written by the study team</em></li>"]),
                 "</ul><h2>Caveats</h2><ul>", *[f"<li>{esc(x)}</li>" for x in caveats], "</ul><h2>Status</h2><ul>",
                 *[f"<li>{esc(x)}</li>" for x in status], "</ul>"]
        for key in main_table_keys:
            t = clean[key]
            body.append(f"<h2>{esc(tables[key][0])}</h2>")
            if key in sec_leads and sec_leads[key]:
                body.append(f"<p class='lead'>{esc(str(sec_leads[key]))}</p>")
            body.append(t.astype(object).where(t.notna(), "").to_html(index=False, border=0, classes="t", escape=True)
                        if len(t) else "<p><em>(empty)</em></p>")
        for cap, p in figs:
            src = "data:image/png;base64," + base64.b64encode(p.read_bytes()).decode()
            body.append(f'<figure><img style="max-width:100%" src="{src}" alt="{esc(cap)}"><figcaption>{esc(cap)}</figcaption></figure>')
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
