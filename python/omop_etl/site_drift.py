"""Multi-site data-quality outlier detection and feature-level covariate drift.

Complements ``omop_etl.monitoring`` (which tracks predicted-score PSI and
calibration) and ``omop_etl.quality`` (which checks single-site plausibility and
lab-panel missingness) with:

1. ``audit_site_missingness_and_prevalence``: library-level cross-site outlier
   detection for missingness spikes (e.g., unknown discharge status) and
   prevalence drops (e.g., site-specific medication/coding gaps).
2. ``compute_covariate_drift``: feature-by-feature covariate PSI and missingness
   delta between a reference cohort and a temporal/target cohort.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

import numpy as np
import pandas as pd

from omop_etl.monitoring import population_stability_index


@dataclass(frozen=True)
class SiteQualityFlag:
    """Single cross-site missingness or prevalence outlier."""

    site: str
    feature: str
    metric: str  # "missingness_outlier" | "prevalence_outlier" | "all_missing" | "not_captured" | "no_rows"
    site_value: float
    peer_median: float
    detail: str


@dataclass
class SiteQualityAuditReport:
    """Cross-site missingness and prevalence audit results."""

    summary: pd.DataFrame
    flags: list[SiteQualityFlag] = field(default_factory=list)
    small_sites: dict[str, int] = field(default_factory=dict)  # rows of the sites below min_n, which were not compared

    @property
    def passed(self) -> bool:
        return len(self.flags) == 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "n_flags": len(self.flags),
            "flags": [vars(f) for f in self.flags],
            "summary_rows": len(self.summary),
            "small_sites": dict(self.small_sites),
        }


def audit_site_missingness_and_prevalence(
    site_frames: Mapping[str, pd.DataFrame],
    *,
    columns: Sequence[str] | None = None,
    missing_gap_threshold: float = 0.20,
    prevalence_ratio_threshold: float = 2.0,
    unknown_tokens: Sequence[str] = ("unknown", "missing", "ni", "ot", "un", ""),
    min_n: int = 20,
) -> SiteQualityAuditReport:
    """Compare per-site missingness and binary prevalence across health systems.

    Counts both NaN/None and explicit ``unknown_tokens`` (case-insensitive) on
    object/string columns as missing, catching issues like high unknown
    ``discharge_status`` or site-level medication prevalence drops.

    Missingness is compared with the median of the *other* sites. Prevalence is compared with the median of all sites, or with
    the other site when there are only two (both are then flagged: two sites cannot show which one is off).

    A site with fewer than ``min_n`` rows is summarised but not compared, nor used as a peer: ``small_sites`` lists it. A site
    with no rows is flagged ``no_rows``, and a column some sites have and another lacks is flagged ``not_captured`` there.
    """
    if not site_frames:
        return SiteQualityAuditReport(summary=pd.DataFrame(), flags=[])

    if columns is None:
        target_cols = sorted(set().union(*(df.columns for df in site_frames.values())))
    else:
        target_cols = list(columns)

    unknown_set = {t.lower() for t in unknown_tokens}
    rows: list[dict[str, Any]] = []

    for site, df in site_frames.items():
        n = len(df)
        for col in target_cols:
            if col not in df.columns or n == 0:
                continue
            s = df[col]
            is_na = s.isna()
            if pd.api.types.is_object_dtype(s) or pd.api.types.is_string_dtype(s):
                lowered = s.astype(str).str.strip().str.lower()
                is_na = is_na | lowered.isin(unknown_set)
            miss_rate = float(is_na.mean())

            prev: float | None = None
            non_na = s[~is_na]
            if len(non_na) > 0 and pd.api.types.is_numeric_dtype(s):
                uniq = set(pd.to_numeric(non_na, errors="coerce").dropna().unique())
                if uniq.issubset({0, 1, 0.0, 1.0}):
                    prev = float(pd.to_numeric(non_na, errors="coerce").mean())

            rows.append(
                {
                    "site": site,
                    "feature": col,
                    "n_rows": n,
                    "missing_rate": miss_rate,
                    "prevalence": prev,
                }
            )

    summary = pd.DataFrame(rows)
    flags = [
        SiteQualityFlag(site=str(site), feature="*", metric="no_rows", site_value=0.0, peer_median=float("nan"),
                        detail=f"{site} has no rows")
        for site, df in site_frames.items() if len(df) == 0
    ]
    small = {str(s): len(df) for s, df in site_frames.items() if 0 < len(df) < min_n} if len(site_frames) > 1 else {}
    if summary.empty:
        return SiteQualityAuditReport(summary=summary, flags=flags, small_sites=small)

    for site, df in site_frames.items():
        for col in target_cols:
            if len(df) and col not in df.columns:
                have = [str(s) for s, d in site_frames.items() if col in d.columns]
                flags.append(SiteQualityFlag(site=str(site), feature=str(col), metric="not_captured", site_value=1.0,
                                             peer_median=float("nan"),
                                             detail=f"{site} has no column {col!r} (present at: {', '.join(have) or 'no site'})"))

    for feat, grp in summary[~summary["site"].astype(str).isin(small)].groupby("feature", sort=True):
        for i, r in grp.iterrows():
            miss = float(r["missing_rate"])
            # without the site itself: with two sites its own value would halve the gap
            med_miss = float(grp["missing_rate"].drop(i).median()) if len(grp) > 1 else miss
            if miss >= 1.0:
                flags.append(
                    SiteQualityFlag(
                        site=str(r["site"]),
                        feature=str(feat),
                        metric="all_missing",
                        site_value=miss,
                        peer_median=med_miss,
                        detail=f"100% missing at {r['site']} (peer median {med_miss:.1%})",
                    )
                )
            elif len(grp) >= 2 and (miss - med_miss) >= missing_gap_threshold:
                flags.append(
                    SiteQualityFlag(
                        site=str(r["site"]),
                        feature=str(feat),
                        metric="missingness_outlier",
                        site_value=miss,
                        peer_median=med_miss,
                        detail=(
                            f"Missingness {miss:.1%} exceeds peer median {med_miss:.1%} "
                            f"by {miss - med_miss:.1%}"
                        ),
                    )
                )

        prev_valid = grp["prevalence"].dropna()
        if len(prev_valid) >= 2:
            for i, r in grp.dropna(subset=["prevalence"]).iterrows():
                med_prev = float((prev_valid.drop(i) if len(prev_valid) == 2 else prev_valid).median())
                if med_prev > 0.01:
                    p = float(r["prevalence"])
                    ratio = (med_prev / max(p, 1e-6)) if p < med_prev else (p / med_prev)
                    if ratio >= prevalence_ratio_threshold:
                        flags.append(
                            SiteQualityFlag(
                                site=str(r["site"]),
                                feature=str(feat),
                                metric="prevalence_outlier",
                                site_value=p,
                                peer_median=med_prev,
                                detail=(
                                    f"Prevalence {p:.1%} deviates {ratio:.1f}x from "
                                    f"peer median {med_prev:.1%}"
                                ),
                            )
                        )

    return SiteQualityAuditReport(summary=summary, flags=flags, small_sites=small)


@dataclass
class CovariateDriftReport:
    """Feature-level covariate PSI and missingness shift report."""

    features: pd.DataFrame
    psi_warn: float
    psi_fail: float
    missing_delta_warn: float

    @property
    def flagged_features(self) -> list[str]:
        if self.features.empty:
            return []
        mask = self.features["status"].isin(["warn", "fail"])
        return self.features.loc[mask, "feature"].astype(str).tolist()

    @property
    def passed(self) -> bool:
        if self.features.empty:
            return True
        return not bool((self.features["status"] == "fail").any())

    def to_frame(self) -> pd.DataFrame:
        return self.features.copy()

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "n_features": len(self.features),
            "flagged_features": self.flagged_features,
            "features": self.features.to_dict(orient="records"),
        }


def _category_labels(s: pd.Series) -> np.ndarray:
    """Category labels that do not depend on the dtype: 0/1 stored as int, float (after a NaN) or bool give the same labels."""
    out = np.full(len(s), "<NA>", dtype=object)
    known = s.notna().to_numpy()
    vals = pd.Series(list(s[known])).infer_objects()
    if len(vals):
        out[known] = (vals.astype(float) if pd.api.types.is_numeric_dtype(vals) else vals).astype(str).to_numpy(dtype=object)
    return out


def _categorical_psi(ref: pd.Series, cur: pd.Series, eps: float = 1e-6) -> float:
    ref_vc = pd.Series(_category_labels(ref), dtype=object).value_counts(normalize=True)
    cur_vc = pd.Series(_category_labels(cur), dtype=object).value_counts(normalize=True)
    cats = sorted(set(ref_vc.index) | set(cur_vc.index))
    psi = 0.0
    for c in cats:
        p = max(float(ref_vc.get(c, 0.0)), eps)
        q = max(float(cur_vc.get(c, 0.0)), eps)
        psi += (q - p) * float(np.log(q / p))
    return float(psi)


def compute_covariate_drift(
    reference_df: pd.DataFrame,
    current_df: pd.DataFrame,
    *,
    columns: Sequence[str] | None = None,
    bins: int = 10,
    psi_warn: float = 0.10,
    psi_fail: float = 0.25,
    missing_delta_warn: float = 0.05,
) -> CovariateDriftReport:
    """Compute per-feature PSI and missingness shift between reference and current cohorts."""
    target_cols = (
        list(columns)
        if columns is not None
        else sorted(set(reference_df.columns) & set(current_df.columns))
    )
    for label, frame in (("reference", reference_df), ("current", current_df)):
        missing = [c for c in target_cols if c not in frame.columns]
        if missing:
            raise ValueError(f"columns not in the {label} data: {missing}")

    records: list[dict[str, Any]] = []
    for col in target_cols:
        r = reference_df[col]
        c = current_df[col]
        ref_miss = float(r.isna().mean()) if len(r) else 0.0
        cur_miss = float(c.isna().mean()) if len(c) else 0.0
        miss_delta = cur_miss - ref_miss

        if pd.api.types.is_numeric_dtype(r) and pd.api.types.is_numeric_dtype(c):
            r_num = pd.to_numeric(r, errors="coerce").dropna().to_numpy(dtype=float)
            c_num = pd.to_numeric(c, errors="coerce").dropna().to_numpy(dtype=float)
            if len(r_num) >= 2 and len(c_num) >= 2 and np.unique(r_num).size > 2:
                psi = float(population_stability_index(r_num, c_num, bins=bins))
            else:
                psi = _categorical_psi(r, c)
        else:
            psi = _categorical_psi(r, c)

        if psi >= psi_fail:
            status = "fail"
        elif psi >= psi_warn or abs(miss_delta) >= missing_delta_warn:
            status = "warn"
        else:
            status = "ok"

        records.append(
            {
                "feature": col,
                "psi": psi,
                "ref_missing_rate": ref_miss,
                "cur_missing_rate": cur_miss,
                "missing_delta": miss_delta,
                "status": status,
            }
        )

    df_out = pd.DataFrame(records)
    return CovariateDriftReport(
        features=df_out,
        psi_warn=psi_warn,
        psi_fail=psi_fail,
        missing_delta_warn=missing_delta_warn,
    )
