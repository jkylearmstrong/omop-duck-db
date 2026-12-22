"""Multi-site survival meta-analysis: Cox and Fine-Gray per site, pooled; Kaplan-Meier and cumulative incidence over all sites.

A Cox model (Efron ties, as R's ``survival::coxph``) and, with competing events, a Fine-Gray model (as ``cmprsk::crr``) are
fitted at each site and pooled with DerSimonian-Laird random effects. The curves use every site's risk set, and are reported
only at times that keep each event count at or above the small-cell limit.
"""

from __future__ import annotations

import math
import warnings
from dataclasses import dataclass
from typing import Any, Mapping

import numpy as np
import pandas as pd

from omop_etl.survival import fine_gray_estimator

__all__ = [
    "consortium_survival_meta_analysis",
    "FederatedSurvivalResult",
]


@dataclass
class FederatedSurvivalResult:
    """Container for multi-site federated survival analysis results."""

    pooled_hr: float
    pooled_hr_ci: tuple[float, float]
    pooled_log_hr: float
    pooled_se: float
    pooled_p: float
    i_squared: float
    tau_squared: float
    cochran_q: float
    p_heterogeneity: float
    site_estimates: pd.DataFrame
    km_table: pd.DataFrame
    small_cell_suppression: bool
    cif_table: pd.DataFrame | None = None
    cause_specific_hr: float | None = None
    fine_gray_hr: float | None = None
    competing_risk_estimates: pd.DataFrame | None = None
    site_cif_tables: dict[str, pd.DataFrame] | None = None

    @property
    def pooled_cif(self) -> pd.DataFrame | None:
        return self.cif_table

    @property
    def fine_gray_subdistribution_hr(self) -> float | None:
        return self.fine_gray_hr

    @property
    def site_cifs(self) -> dict[str, pd.DataFrame]:
        """Cumulative incidence table of each site, with the same small-cell rule as the pooled one."""
        return self.site_cif_tables or {}

    def to_dict(self) -> dict[str, Any]:
        d = {
            "pooled_hr": round(self.pooled_hr, 4),
            "pooled_hr_ci": (round(self.pooled_hr_ci[0], 4), round(self.pooled_hr_ci[1], 4)),
            "pooled_log_hr": round(self.pooled_log_hr, 4),
            "pooled_se": round(self.pooled_se, 4),
            "pooled_p": round(self.pooled_p, 6),
            "i_squared": round(self.i_squared, 2),
            "tau_squared": round(self.tau_squared, 4),
            "cochran_q": round(self.cochran_q, 4),
            "p_heterogeneity": round(self.p_heterogeneity, 6),
            "n_sites": len(self.site_estimates),
            "small_cell_suppression": self.small_cell_suppression,
        }
        if self.cause_specific_hr is not None:
            d["cause_specific_hr"] = round(self.cause_specific_hr, 4)
        if self.fine_gray_hr is not None:
            d["fine_gray_hr"] = round(self.fine_gray_hr, 4)
        return d


def _pool_dl(site_df: pd.DataFrame) -> tuple[float, tuple[float, float], float, float, float, float, float, float, float]:
    """DerSimonian-Laird random-effects pooling."""
    from scipy import stats  # lazy: scipy is optional ([ml] extra)
    betas = site_df["log_hr"].values.astype(float)
    ses = site_df["se"].values.astype(float)
    w_fe = 1.0 / np.maximum(ses**2, 1e-6)

    k = len(betas)
    if k == 1:
        pooled_log_hr = float(betas[0])
        pooled_se = float(ses[0])
        q_stat = 0.0
        p_q = 1.0
        i2 = 0.0
        tau2 = 0.0
    else:
        beta_fe = float(np.sum(w_fe * betas) / np.sum(w_fe))
        q_stat = float(np.sum(w_fe * (betas - beta_fe) ** 2))
        df_q = k - 1
        p_q = float(1.0 - stats.chi2.cdf(q_stat, df_q))
        i2 = float(max(0.0, (q_stat - df_q) / max(1e-6, q_stat)) * 100.0)

        sum_w = float(np.sum(w_fe))
        sum_w_sq = float(np.sum(w_fe**2))
        denom = sum_w - (sum_w_sq / sum_w)
        tau2 = float(max(0.0, (q_stat - df_q) / max(1e-6, denom)))

        w_re = 1.0 / (ses**2 + tau2)
        pooled_log_hr = float(np.sum(w_re * betas) / np.sum(w_re))
        pooled_se = float(1.0 / math.sqrt(np.sum(w_re)))

    pooled_hr = float(math.exp(pooled_log_hr))
    ci_lower = float(math.exp(pooled_log_hr - 1.96 * pooled_se))
    ci_upper = float(math.exp(pooled_log_hr + 1.96 * pooled_se))
    z_score = pooled_log_hr / max(pooled_se, 1e-6)
    p_val = float(2.0 * (1.0 - stats.norm.cdf(abs(z_score))))
    return pooled_hr, (ci_lower, ci_upper), pooled_log_hr, pooled_se, p_val, i2, tau2, q_stat, p_q


def _cox_binary(t: np.ndarray, e: np.ndarray, z: np.ndarray, max_iter: int = 50) -> tuple[float, float, float]:
    """Log hazard ratio, standard error and proportional-hazards p value of a 0/1 covariate.

    Cox partial likelihood with Efron ties (``survival::coxph``), and the score test of ``survival::cox.zph`` with its default
    Kaplan-Meier time scale. The p value is NaN when all events share one time.
    Returns NaN when the ratio cannot be estimated: no events, or events in one group only while the other is at risk.
    """
    times = np.unique(t[e == 1])
    # per event time: at risk and events, in all and in the exposed group
    n = np.array([(t >= u).sum() for u in times], dtype=float)
    n1 = np.array([(z[t >= u]).sum() for u in times], dtype=float)
    d = np.array([((t == u) & (e == 1)).sum() for u in times], dtype=int)
    d1 = np.array([z[(t == u) & (e == 1)].sum() for u in times], dtype=float)
    # Efron: the k-th of d tied events sees the risk set less k/d of the tied events
    k = np.concatenate([np.arange(m) / m for m in d]) if len(d) else np.empty(0)
    r1, r0 = np.repeat(n1, d) - k * np.repeat(d1, d), np.repeat(n - n1, d) - k * np.repeat(d - d1, d)
    informative = (r1 > 0) & (r0 > 0)
    lo, hi = float((r0 <= 0).sum()), float((r1 > 0).sum())  # range of the expected exposed events over all ratios
    if not informative.any() or not lo < d1.sum() < hi:
        return float("nan"), float("nan"), float("nan")
    beta = 0.0
    for _ in range(max_iter):
        p = r1 * math.exp(beta) / (r1 * math.exp(beta) + r0)
        step = float((d1.sum() - p.sum()) / (p * (1 - p)).sum())
        beta += float(np.clip(step, -2.0, 2.0))
        if abs(step) < 1e-10:
            break
    p = r1 * math.exp(beta) / (r1 * math.exp(beta) + r0)
    v = p * (1 - p)
    g = np.concatenate([[0.0], 1 - np.cumprod(1 - d / n)[:-1]])  # 1 - Kaplan-Meier just before each event time
    centred = g - float((np.repeat(g, d) * v).sum() / v.sum())
    spread = float((np.repeat(centred, d) ** 2 * v).sum())
    score = float((centred * d1).sum() - (np.repeat(centred, d) * p).sum())
    ph_p = math.erfc(abs(score) / math.sqrt(2 * spread)) if spread > 1e-12 else float("nan")
    return beta, float(1.0 / math.sqrt(v.sum())), ph_p


# What a site's estimate is an estimate of. Estimates that differ in one of the first five are not pooled.
_MUST_MATCH = ("model", "outcome", "term", "adjusted_for", "se_type")
_DESCRIBED_BY = (*_MUST_MATCH, "ties")


def _describe(info: Mapping[str, Any]) -> dict[str, str | None]:
    """The descriptive fields of one estimate as text; covariates in alphabetical order, None when not given."""
    out: dict[str, str | None] = {}
    for f in _DESCRIBED_BY:
        v = info.get(f)
        if f == "adjusted_for" and v is not None:
            names = v.split(",") if isinstance(v, str) else v
            v = ", ".join(sorted(str(x).strip() for x in names if str(x).strip())) or "none"
        out[f] = None if v is None else str(v).strip()
    return out


def _check_same_estimate(site_df: pd.DataFrame) -> None:
    """Refuse to pool different kinds of estimate; warn when the tie methods differ or a site left out what others gave."""
    for f in _DESCRIBED_BY:
        given = site_df[site_df[f].notna()]
        if given[f].nunique() > 1:
            what = "; ".join(f"{s}: {v}" for s, v in zip(given["site_id"], given[f]))
            if f in _MUST_MATCH:
                raise ValueError(f"The sites' estimates differ in {f!r} and cannot be pooled ({what}).")
            warnings.warn(f"The sites' models handle ties differently ({what}).", UserWarning, stacklevel=3)
        if f in ("model", "term", "adjusted_for", "se_type") and 0 < len(given) < len(site_df):
            absent = ", ".join(site_df.loc[site_df[f].isna(), "site_id"])
            warnings.warn(f"{f!r} is not given for {absent}, so it is not known whether the estimates can be pooled.",
                          UserWarning, stacklevel=3)


def _site_rows(sdf: pd.DataFrame, site: str, time_col: str, event_col: str, group_col: str | None,
               competing_risk_col: str | None, competing_event: int) -> pd.DataFrame:
    """One site's rows as ``time``, ``status`` (0 censored, 1 event, 2 competing) and ``group``, refusing unusable values."""
    need = [c for c in (time_col, event_col, group_col, competing_risk_col) if c]
    absent = [c for c in need if c not in sdf.columns]
    if absent:
        raise ValueError(f"site {site}: column(s) {absent} not found.")
    if sdf[need].isna().any(axis=None):
        raise ValueError(f"site {site}: missing values in {need}; drop or recode them first.")
    t, raw = sdf[time_col].to_numpy(dtype=float), sdf[event_col].to_numpy(dtype=float)
    allowed = (0, 1, competing_event)
    if not np.isin(raw, allowed).all():
        raise ValueError(f"site {site}: {event_col!r} must hold only {sorted(set(allowed))}.")
    if (t < 0).any() or not np.isfinite(t).all():
        raise ValueError(f"site {site}: {time_col!r} must be finite and not negative.")
    status = np.where(raw == 1, 1, np.where(raw == competing_event, 2, 0))
    if competing_risk_col:
        status = np.where((status != 1) & (sdf[competing_risk_col].to_numpy(dtype=float) == 1), 2, status)
    out = pd.DataFrame({"time": t, "status": status})
    if group_col:
        g = sdf[group_col].to_numpy(dtype=float)
        if not np.isin(g, (0.0, 1.0)).all():
            raise ValueError(f"site {site}: {group_col!r} must be 0 (reference) or 1 (exposed).")
        out["group"] = g
    return out


def _risk_table(rows: pd.DataFrame, grid: np.ndarray) -> pd.DataFrame:
    """Subjects at risk, events and competing events of one site at every time of the common grid."""
    t, s = np.sort(rows["time"].to_numpy()), rows["status"].to_numpy()

    def at(code: int) -> np.ndarray:
        u, c = np.unique(rows["time"].to_numpy()[s == code], return_counts=True)
        out = np.zeros(len(grid), dtype=int)
        out[np.searchsorted(grid, u)] = c
        return out

    return pd.DataFrame({"time": grid, "n_risk": len(t) - np.searchsorted(t, grid, side="left"),
                         "n_events": at(1), "n_competing": at(2)})


def _on_grid(tab: pd.DataFrame, grid: np.ndarray, site: str) -> pd.DataFrame:
    """A risk table a site sent, at every time of the common grid.

    Between two of its own times the number at risk is the one at its next time (who was censored in between is not known).
    """
    if not {"time", "n_risk", "n_events"} <= set(tab.columns):
        raise ValueError(f"site {site}: a risk table needs time, n_risk and n_events.")
    tab = tab.assign(n_competing=tab["n_competing"] if "n_competing" in tab.columns else 0)
    tab = tab[["time", "n_risk", "n_events", "n_competing"]].astype(float).sort_values("time").set_index("time").reindex(grid)
    tab["n_risk"] = tab["n_risk"].bfill().fillna(0)
    return tab.fillna(0).astype(int).rename_axis("time").reset_index()


def _blocks(events: np.ndarray, competing: np.ndarray, min_cell: int) -> np.ndarray:
    """Block number of each time, so that every block holds 0 or at least ``min_cell`` events of each kind (-1: none can)."""
    block, current, a, b = np.zeros(len(events), dtype=int), 0, 0, 0
    for i, (x, y) in enumerate(zip(events, competing)):
        block[i] = current
        a, b = a + x, b + y
        if all(v == 0 or v >= min_cell for v in (a, b)) and a + b > 0:
            current, a, b = current + 1, 0, 0
    if a + b > 0:  # the last times do not fill a block: they join earlier blocks until the counts are large enough
        while current > 0 and not all(v == 0 or v >= min_cell for v in (events[block >= current].sum(), competing[block >= current].sum())):
            current -= 1
            block[block > current] = current
        if not all(v == 0 or v >= min_cell for v in (events[block >= current].sum(), competing[block >= current].sum())):
            block[:] = -1
    return block


def _curves(tab: pd.DataFrame, min_cell: int) -> tuple[pd.DataFrame, bool]:
    """Kaplan-Meier, Greenwood error and cumulative incidence, at the last time of each block."""
    tab = tab[(tab["n_events"] + tab["n_competing"] > 0) & (tab["n_risk"] > 0)].reset_index(drop=True)
    n, d, c = (tab[k].to_numpy(dtype=float) for k in ("n_risk", "n_events", "n_competing"))
    surv = np.cumprod(1 - d / n)
    var = np.cumsum(np.divide(d, n * (n - d), out=np.zeros_like(d), where=n > d))
    overall = np.cumprod(1 - (d + c) / n)
    before = np.concatenate([[1.0], overall[:-1]]) if len(tab) else overall
    tab = tab.assign(surv=surv, se=surv * np.sqrt(var), overall=overall, cif1=np.cumsum(before * d / n), cif2=np.cumsum(before * c / n))
    block = _blocks(d.astype(int), c.astype(int), min_cell)
    hidden = len(np.unique(block)) < len(tab) or bool((block < 0).any())
    tab = tab[block >= 0].groupby(block[block >= 0]).agg(
        time=("time", "last"), n_risk=("n_risk", "first"), n_events=("n_events", "sum"), n_competing=("n_competing", "sum"),
        surv=("surv", "last"), se=("se", "last"), overall=("overall", "last"), cif1=("cif1", "last"), cif2=("cif2", "last"))
    return tab.reset_index(drop=True), hidden


def _cif_frame(tab: pd.DataFrame) -> pd.DataFrame:
    return tab[["time", "n_risk", "n_events", "n_competing"]].assign(
        cif_event_1=tab["cif1"].round(4), cif_event_2=tab["cif2"].round(4), survival_overall=tab["overall"].round(4))


def consortium_survival_meta_analysis(
    site_data: pd.DataFrame | Mapping[str, Any],
    time_col: str = "time",
    event_col: str = "event",
    strata_col: str = "site_id",
    group_col: str | None = None,
    competing_risk_col: str | None = None,
    competing_event: int | None = None,
    min_cell_size: int = 11,
) -> FederatedSurvivalResult:
    """Pool each site's hazard ratio, and build survival and cumulative incidence curves over all sites.

    A site gives either patient rows (a hub that may hold them) or a summary from a model fitted at the site:

    - **Rows with** ``group_col``: a Cox model per site (Efron ties, as ``survival::coxph``). With competing events those subjects
      are censored at their event, so ``pooled_hr`` is the cause-specific hazard ratio, and a Fine-Gray model per site
      (``fine_gray_estimator``, as ``cmprsk::crr``) gives ``fine_gray_hr``. A site whose ratio cannot be estimated (no events, or
      events in one group only) is shown with missing values, left out of the pooling and named in a warning.
    - **Rows without** ``group_col``: curves only. There is no hazard ratio, and ``pooled_hr`` is NaN.
    - **Summary**: ``{"log_hr": ..., "se": ..., "n_patients": ..., "n_events": ...}``; the first two are required. Say what was
      estimated with ``model`` ("cox", "fine_gray", ...), ``outcome``, ``term`` (with its reference, such as "treated (1 vs 0)"),
      ``adjusted_for`` (the other covariates), ``se_type`` ("model" or "robust") and ``ties``. Sites that differ in one of the
      first five are refused, different ``ties`` give a warning, and so does a field that only some sites give. When every site
      sends Fine-Gray estimates, ``pooled_hr`` is a subdistribution hazard ratio. Optional risk
      tables ``"km"`` (time, n_risk, n_events) and ``"cif"`` (also n_competing) add the site to the curves. Send them at a time
      grid agreed between sites: between a site's own times its number at risk is taken from its next time.

    Rows are one per patient, with the first event only; recurrent readmissions need a model fitted at the site. The site models are
    not adjusted for covariates. ``ph_p`` in ``site_estimates`` is each site's test of proportional hazards (as
    ``survival::cox.zph``), and ``ph_violated`` marks p < 0.05: there, one hazard ratio does not describe the whole follow-up.

    Small cells: a curve row covers all times since the row before it, and each row holds 0 or at least ``min_cell_size`` events of
    each kind; the survival and incidence values are exact at the row's time. Smaller event totals leave the curve empty, and
    counts below the limit are missing in ``site_estimates``. Censoring counts are not protected, and ``min_cell_size=1`` turns
    the rule off.

    For one model on all sites' rows without sharing them, see :func:`omop_etl.federated_learning.federated_cox`.

    Args:
        site_data: DataFrame of rows with a site column, or mapping of site name to DataFrame or summary (they may be mixed).
        time_col: Follow-up time (default 'time').
        event_col: 0 = censored, 1 = event, ``competing_event`` = competing event (default 'event'). Other codes are refused.
        strata_col: Site column of a combined DataFrame (default 'site_id').
        group_col: Exposure column, 1 = exposed and 0 = reference.
        competing_risk_col: Optional 0/1 column that marks a competing event; ``event_col`` = 1 wins when both are set.
        competing_event: Code of the competing event (default 2).
        min_cell_size: Smallest event count a curve row or a site count may show (default 11).

    Returns:
        FederatedSurvivalResult: pooled hazard ratio with 95% interval and heterogeneity, site estimates, and curves.
    """
    comp = 2 if competing_event is None else int(competing_event)
    if comp in (0, 1):
        raise ValueError("competing_event must differ from 0 (censored) and 1 (event).")
    if isinstance(site_data, pd.DataFrame):
        if strata_col in site_data.columns:
            if site_data[strata_col].isna().any():
                raise ValueError(f"{strata_col!r} has missing values.")
            site_data = {str(s): g for s, g in site_data.groupby(strata_col)}
        else:
            site_data = {"Site_1": site_data}
    elif not isinstance(site_data, Mapping):
        raise ValueError("site_data must be a DataFrame or mapping of site data.")
    if not site_data:
        raise ValueError("No sites given.")

    rows: dict[str, pd.DataFrame] = {}
    summaries: dict[str, Mapping[str, Any]] = {}
    for site, info in site_data.items():
        site = str(site)
        if isinstance(info, pd.DataFrame):
            rows[site] = _site_rows(info, site, time_col, event_col, group_col, competing_risk_col, comp)
        else:
            summaries[site] = info
    sent = {k: {s: i[k] for s, i in summaries.items() if isinstance(i.get(k), pd.DataFrame)} for k in ("km", "cif")}
    has_competing = bool(sent["cif"]) or any((r["status"] == 2).any() for r in rows.values())

    estimates, fine_gray = [], []
    for site in map(str, site_data):
        if site in rows:
            r = rows[site]
            log_hr = se = ph_p = float("nan")
            about = _describe({"model": "cox", "term": f"{group_col} (1 vs 0)", "adjusted_for": "", "se_type": "model",
                               "ties": "efron"} if group_col else {})
            if group_col:
                z, status = r["group"].to_numpy(), r["status"].to_numpy()
                log_hr, se, ph_p = _cox_binary(r["time"].to_numpy(), (status == 1).astype(int), z)
                if has_competing:
                    shr = shr_se = float("nan")
                    if np.isfinite(log_hr) and all((status[z == g] == 1).any() for g in (0, 1)):
                        fg = fine_gray_estimator(r, time_col="time", status_col="status", group_col="group")
                        shr, shr_se = fg.log_shr, fg.std_err
                    fine_gray.append({"site_id": site, "log_hr": shr, "se": shr_se, "hr": math.exp(shr)})
            n, d = len(r), int((r["status"] == 1).sum())
        else:
            info = summaries[site]
            log_hr, se = info.get("log_hr", info.get("effect")), info.get("se", info.get("se_log_hr"))
            if log_hr is None or se is None:
                raise ValueError(f"site {site}: a summary needs log_hr and se.")
            log_hr, se, n, d = float(log_hr), float(se), info.get("n_patients"), info.get("n_events")
            ph_p = float("nan") if info.get("ph_p") is None else float(info["ph_p"])
            about = _describe(info)
        n, d = (float("nan") if v is None or 0 < v < min_cell_size else v for v in (n, d))
        estimates.append({"site_id": site, "log_hr": log_hr, "se": se, "hr": math.exp(log_hr), "n_patients": n, "n_events": d,
                          **about, "ph_p": ph_p, "ph_violated": ph_p < 0.05 if math.isfinite(ph_p) else None})
    site_df = pd.DataFrame(estimates)

    def pool(df: pd.DataFrame, what: str) -> tuple:
        ok = np.isfinite(df["log_hr"]) & np.isfinite(df["se"]) & (df["se"] > 0)
        if not ok.all():
            warnings.warn(f"{what} could not be estimated at {', '.join(df.loc[~ok, 'site_id'])}; left out of the pooled value.",
                          UserWarning, stacklevel=3)
        nan = float("nan")
        return _pool_dl(df[ok]) if ok.any() else (nan, (nan, nan), *([nan] * 7))

    if group_col or summaries:
        _check_same_estimate(site_df)
        pooled = pool(site_df, "The hazard ratio")
    else:
        pooled = (float("nan"), (float("nan"),) * 2, *([float("nan")] * 7))
    fg_df = pd.DataFrame(fine_gray) if fine_gray else None
    fg_hr = pool(fg_df, "The subdistribution hazard ratio")[0] if fg_df is not None else None

    def curve(kind: str) -> tuple[pd.DataFrame, bool, dict[str, pd.DataFrame]]:
        given = [np.unique(x["time"]) for x in sent[kind].values()] + [np.unique(r.loc[r["status"] > 0, "time"]) for r in rows.values()]
        grid = np.unique(np.concatenate([np.empty(0), *given]))
        per_site = {s: _risk_table(r, grid) for s, r in rows.items()} | {s: _on_grid(x, grid, s) for s, x in sent[kind].items()}
        total = sum((t[["n_risk", "n_events", "n_competing"]] for t in per_site.values()),
                    pd.DataFrame(0, index=range(len(grid)), columns=["n_risk", "n_events", "n_competing"]))
        total.insert(0, "time", grid)
        if kind == "km":
            total["n_competing"] = 0
        return (*_curves(total, min_cell_size), per_site)

    km, km_hidden, _ = curve("km")
    km_out = km[["time", "n_risk", "n_events"]].assign(survival_prob=km["surv"].round(4), std_err=km["se"].round(4))
    km_out["ci_lower"] = (km["surv"] - 1.96 * km["se"]).clip(lower=0).round(4)
    km_out["ci_upper"] = (km["surv"] + 1.96 * km["se"]).clip(upper=1).round(4)
    hidden = km_hidden or bool(site_df["n_events"].isna().any() and rows)

    cif_out, site_cifs = None, None
    if has_competing:
        cif, cif_hidden, per_site = curve("cif")
        cif_out = _cif_frame(cif)
        site_cifs = {s: _cif_frame(_curves(t, min_cell_size)[0]) for s, t in per_site.items()}
        hidden = hidden or cif_hidden

    (hr, ci, log_hr, se, p, i2, tau2, q, p_q) = pooled
    return FederatedSurvivalResult(
        pooled_hr=hr, pooled_hr_ci=ci, pooled_log_hr=log_hr, pooled_se=se, pooled_p=p, i_squared=i2, tau_squared=tau2,
        cochran_q=q, p_heterogeneity=p_q, site_estimates=site_df, km_table=km_out, small_cell_suppression=hidden,
        cif_table=cif_out, cause_specific_hr=hr if has_competing and group_col and rows else None, fine_gray_hr=fg_hr,
        competing_risk_estimates=fg_df, site_cif_tables=site_cifs,
    )
