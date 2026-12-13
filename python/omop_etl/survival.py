"""Kaplan-Meier Survival and Fine-Gray Competing Risks Cumulative Incidence (CIF) Estimator.

Consumes cohort survival datasets (such as prepare_competing_risks_data output)
and computes Kaplan-Meier survival curves, Greenwood standard errors, confidence
intervals, and non-parametric Aalen-Johansen / Fine-Gray CIF for competing risks.
"""

from __future__ import annotations

from statistics import NormalDist
from typing import Any, Sequence
import numpy as np
import pandas as pd


class SurvivalResult:
    """Encapsulates survival curve and cumulative incidence estimates."""

    def __init__(
        self,
        timeline: pd.DataFrame,
        summary_stats: dict[str, Any],
        has_competing_risks: bool = False,
    ):
        self._timeline = timeline
        self._summary_stats = summary_stats
        self._has_competing_risks = has_competing_risks

    @property
    def timeline(self) -> pd.DataFrame:
        """Tidy DataFrame containing event timeline, survival, and CIF."""
        return self._timeline

    @property
    def has_competing_risks(self) -> bool:
        """Whether competing risks were detected and estimated."""
        return self._has_competing_risks

    def to_dataframe(self) -> pd.DataFrame:
        """Returns the tidy survival timeline DataFrame."""
        return self._timeline.copy()

    def summary(self) -> dict[str, Any]:
        """Summary metrics including median survival, total events, and rates."""
        return dict(self._summary_stats)

    def predict_at_time(self, time_point: float) -> dict[str, float]:
        """Evaluates survival and cumulative incidence at a specific time point."""
        sub = self._timeline[self._timeline["time"] <= time_point]
        if len(sub) == 0:
            res = {
                "time": float(time_point),
                "survival": 1.0,
                "std_err": 0.0,
                "ci_lower": 1.0,
                "ci_upper": 1.0,
            }
            if self._has_competing_risks:
                res["cif_primary"] = 0.0
                res["cif_competing"] = 0.0
            return res

        last_row = sub.iloc[-1]
        res = {
            "time": float(time_point),
            "survival": float(last_row["survival"]),
            "std_err": float(last_row["std_err"]),
            "ci_lower": float(last_row["ci_lower"]),
            "ci_upper": float(last_row["ci_upper"]),
        }
        if self._has_competing_risks:
            res["cif_primary"] = float(last_row["cif_primary"])
            res["cif_competing"] = float(last_row["cif_competing"])
            if "naive_km_primary" in last_row:
                res["naive_km_primary"] = float(last_row["naive_km_primary"])
        return res

    def plot(
        self,
        title: str | None = None,
        output_path: str | None = None,
        show: bool = False,
    ) -> Any:
        """Generates a publication-quality survival / CIF curve plot.

        Uses matplotlib if available. Can save to file or return the figure.
        """
        try:
            import matplotlib.pyplot as plt
        except ImportError:
            # Fallback if matplotlib is not installed
            return None

        fig, ax = plt.subplots(figsize=(8, 5))
        df = self._timeline

        if self._has_competing_risks:
            ax.step(df["time"], df["cif_primary"], where="post", label="Primary Event (CIF)", color="#1f77b4", lw=2)
            ax.step(df["time"], df["cif_competing"], where="post", label="Competing Event (CIF)", color="#d62728", lw=2)
            if "naive_km_primary" in df.columns:
                ax.step(
                    df["time"],
                    df["naive_km_primary"],
                    where="post",
                    label="Naive (1 - KM)",
                    color="#1f77b4",
                    linestyle="--",
                    alpha=0.6,
                )
            ax.set_ylabel("Cumulative Incidence")
            ax.set_title(title or "Fine-Gray Cumulative Incidence Functions (Competing Risks)")
            ax.set_ylim(0, max(1.0, float(df[["cif_primary", "cif_competing"]].max().max() * 1.15)))
        else:
            ax.step(df["time"], df["survival"], where="post", label="Kaplan-Meier Survival S(t)", color="#1f77b4", lw=2)
            ax.fill_between(
                df["time"],
                df["ci_lower"],
                df["ci_upper"],
                step="post",
                alpha=0.2,
                color="#1f77b4",
                label=f"{_level_text(self._summary_stats.get('conf_level', 0.95))}% CI",
            )
            ax.set_ylabel("Survival Probability S(t)")
            ax.set_title(title or "Kaplan-Meier Survival Curve")
            ax.set_ylim(0, 1.05)

        ax.set_xlabel("Time (Days)")
        ax.grid(True, linestyle=":", alpha=0.6)
        ax.legend(loc="best")
        plt.tight_layout()

        if output_path:
            fig.savefig(output_path, dpi=300)
        if show:
            plt.show()
        return fig


def _level_text(conf_level: float) -> str:
    """``0.95`` -> ``"95"``, ``0.8`` -> ``"80"``, ``0.975`` -> ``"97.5"``: the level as used in labels and summary keys."""
    return f"{round(100.0 * float(conf_level), 6):g}"


def _z_critical(alpha: float) -> float:
    """Two-sided standard-normal critical value for a (1 - alpha) confidence interval."""
    try:
        a = float(alpha)
    except (TypeError, ValueError):
        raise ValueError(f"alpha must be a number strictly between 0 and 1, not {alpha!r}.") from None
    if not (0.0 < a < 1.0):
        raise ValueError(f"alpha must be strictly between 0 and 1, not {alpha!r}.")
    return float(NormalDist().inv_cdf(1.0 - a / 2.0))


def _validated_time_status(df: pd.DataFrame, time_col: str, status_col: str, allowed: tuple[int, ...]) -> tuple[np.ndarray, np.ndarray]:
    """Follow-up times and status codes, refusing what would otherwise be dropped or miscounted without a word:
    missing or non-finite times, negative times, missing or non-integer status, and status codes outside ``allowed``."""
    for c in (time_col, status_col):
        if c not in df.columns:
            raise ValueError(f"Column {c!r} not found. Available columns: {list(df.columns)}")
    times = pd.to_numeric(df[time_col], errors="coerce").to_numpy(dtype=np.float64)
    bad = ~np.isfinite(times)
    if bad.any():
        raise ValueError(f"{int(bad.sum())} row(s) have a missing or non-finite follow-up time in {time_col!r}.")
    if (times < 0).any():
        raise ValueError(f"{int((times < 0).sum())} row(s) have a negative follow-up time in {time_col!r}; "
                         f"follow-up must start at 0 (time zero) or later.")
    raw = pd.to_numeric(df[status_col], errors="coerce").to_numpy(dtype=np.float64)
    if (~np.isfinite(raw)).any() or (raw != np.round(raw)).any():
        raise ValueError(f"Status column {status_col!r} must hold whole-number codes with no missing values.")
    statuses = raw.astype(np.int64)
    other = sorted(set(statuses.tolist()) - set(allowed))
    if other:
        raise ValueError(f"Status column {status_col!r} has unsupported code(s) {other}; allowed: {sorted(set(allowed))}.")
    return times, statuses


def estimate_km_survival(
    df_or_tuple: Any,
    time_col: str | None = None,
    status_col: str | None = None,
    ci_type: str = "log-log",
    alpha: float = 0.05,
) -> SurvivalResult:
    r"""Estimates Kaplan-Meier survival curves and Fine-Gray competing risk CIF.

    Computes non-parametric Kaplan-Meier survival:

    .. math::
        \hat{S}(t) = \prod_{t_i \le t} \left(1 - \frac{d_i}{n_i}\right)

    With Greenwood standard error confidence intervals:

    .. math::
        \widehat{\text{Var}}(\hat{S}(t)) = \hat{S}(t)^2 \sum_{t_i \le t} \frac{d_i}{n_i (n_i - d_i)}

    For 3-state competing risks (status 0 = censored, 1 = primary, 2 = competing):
    computes cause-specific Aalen-Johansen / Fine-Gray Cumulative Incidence Functions:

    .. math::
        \hat{I}_k(t) = \sum_{t_i \le t} \hat{S}_{\text{overall}}(t_{i-1}) \frac{d_{ki}}{n_i}

    Args:
        df_or_tuple: DataFrame or tuple `(df, summary)` from `prepare_competing_risks_data()`.
        time_col: Name of time column (auto-detected if None).
        status_col: Name of status column (auto-detected if None).
        ci_type: Confidence interval type ('log-log' or 'linear').
        alpha: Significance level (default 0.05 for 95% CI).

    Returns:
        SurvivalResult: Object with tidy timeline, summary statistics, and plotting hooks.
    """
    if isinstance(df_or_tuple, tuple):
        df = df_or_tuple[0]
    elif isinstance(df_or_tuple, dict) and "data" in df_or_tuple:
        df = df_or_tuple["data"]
    elif isinstance(df_or_tuple, pd.DataFrame):
        df = df_or_tuple
    else:
        raise TypeError(f"Unsupported input type for estimate_km_survival: {type(df_or_tuple)}")

    if len(df) == 0:
        raise ValueError("Input DataFrame is empty.")

    # Auto-detect time_col
    if time_col is None:
        candidates = ["time_days", "time", "followup_days", "duration", "days"]
        for c in candidates:
            if c in df.columns:
                time_col = c
                break
        if time_col is None:
            raise ValueError(f"Could not auto-detect time column. Available columns: {list(df.columns)}")

    # Auto-detect status_col
    if status_col is None:
        candidates = ["status", "event", "composite_event", "outcome"]
        for c in candidates:
            if c in df.columns:
                status_col = c
                break
        if status_col is None:
            raise ValueError(f"Could not auto-detect status column. Available columns: {list(df.columns)}")

    if ci_type not in ("log-log", "linear"):
        raise ValueError(f"ci_type must be 'log-log' or 'linear', not {ci_type!r}.")
    times, statuses = _validated_time_status(df, time_col, status_col, (0, 1, 2))

    # Competing-risk columns whenever a competing event (2) is observed, with or without primary events (1).
    # With no 2s, the primary CIF is 1 - KM (estimate_cif fills it in).
    has_competing = bool(np.any(statuses == 2))

    n_total = len(times)
    unique_times = np.sort(np.unique(times))

    z_crit = _z_critical(alpha)

    # The row before any follow-up (S = 1) is shown at time 0 unless someone has time 0, whose own row then is time 0:
    # events at time 0 count, as in survival::survfit.
    start = 0 if np.any(times == 0) else 1
    t_list = [0.0][:start]
    at_risk_list = [n_total][:start]
    events_list = [0][:start]
    censored_list = [0][:start]
    surv_list = [1.0][:start]
    se_list = [0.0][:start]
    ci_lower_list = [1.0][:start]
    ci_upper_list = [1.0][:start]

    # For competing risks:
    events_1_list = [0][:start]
    events_2_list = [0][:start]
    cif_1_list = [0.0][:start]
    cif_2_list = [0.0][:start]
    naive_km_1_list = [0.0][:start]

    current_surv = 1.0
    greenwood_sum = 0.0

    current_overall_surv = 1.0
    cif_1 = 0.0
    cif_2 = 0.0
    naive_km_surv_1 = 1.0
    naive_greenwood_1 = 0.0

    for t in unique_times:
        # Risk set at time t: individuals with time >= t
        n_at_risk = int(np.sum(times >= t))
        if n_at_risk <= 0:
            continue

        # Events at time t
        mask_t = times == t
        st_at_t = statuses[mask_t]

        if has_competing:
            d_1 = int(np.sum(st_at_t == 1))
            d_2 = int(np.sum(st_at_t == 2))
            d_all = d_1 + d_2
            c_t = int(np.sum(st_at_t == 0))

            # Update overall survival
            prev_overall = current_overall_surv
            if d_all > 0:
                current_overall_surv *= (1.0 - d_all / n_at_risk)

            # Update CIFs
            cif_1 += prev_overall * (d_1 / n_at_risk)
            cif_2 += prev_overall * (d_2 / n_at_risk)

            # Update naive 1 - KM for primary
            if d_1 > 0:
                naive_km_surv_1 *= (1.0 - d_1 / n_at_risk)

            # Composite event survival
            d_t = d_all
        else:
            d_t = int(np.sum(st_at_t > 0))
            c_t = int(np.sum(st_at_t == 0))
            d_1 = d_t
            d_2 = 0

        # Update standard KM
        if d_t > 0:
            hazard = d_t / n_at_risk
            current_surv *= (1.0 - hazard)
            denom = n_at_risk * (n_at_risk - d_t)
            if denom > 0:
                greenwood_sum += d_t / denom

        var_s = (current_surv ** 2) * greenwood_sum
        se_s = np.sqrt(max(0.0, var_s))

        # Confidence intervals
        if current_surv >= 1.0:
            ci_low = 1.0
            ci_high = 1.0
        elif current_surv <= 0.0:
            ci_low = 0.0
            ci_high = 0.0
        elif ci_type == "log-log":
            # Kalbfleisch and Prentice log-log transform
            log_s = np.log(current_surv)
            if log_s == 0:
                ci_low = ci_high = current_surv
            else:
                w = z_crit * se_s / (current_surv * np.abs(log_s))
                ci_low = float(np.clip(current_surv ** np.exp(w), 0.0, 1.0))
                ci_high = float(np.clip(current_surv ** np.exp(-w), 0.0, 1.0))
        else:  # Linear Wald
            ci_low = float(np.clip(current_surv - z_crit * se_s, 0.0, 1.0))
            ci_high = float(np.clip(current_surv + z_crit * se_s, 0.0, 1.0))

        t_list.append(float(t))
        at_risk_list.append(n_at_risk)
        events_list.append(d_t)
        censored_list.append(c_t)
        surv_list.append(float(current_surv))
        se_list.append(float(se_s))
        ci_lower_list.append(ci_low)
        ci_upper_list.append(ci_high)

        if has_competing:
            events_1_list.append(d_1)
            events_2_list.append(d_2)
            cif_1_list.append(float(cif_1))
            cif_2_list.append(float(cif_2))
            naive_km_1_list.append(float(1.0 - naive_km_surv_1))

    timeline_data = {
        "time": t_list,
        "n_at_risk": at_risk_list,
        "n_events": events_list,
        "n_censored": censored_list,
        "survival": surv_list,
        "std_err": se_list,
        "ci_lower": ci_lower_list,
        "ci_upper": ci_upper_list,
    }

    if has_competing:
        timeline_data["events_primary"] = events_1_list
        timeline_data["events_competing"] = events_2_list
        timeline_data["cif_primary"] = cif_1_list
        timeline_data["cif_competing"] = cif_2_list
        timeline_data["naive_km_primary"] = naive_km_1_list

    timeline_df = pd.DataFrame(timeline_data)

    # Calculate summary statistics
    # Median survival: first time where survival <= 0.5
    under_half = timeline_df[timeline_df["survival"] <= 0.5]
    median_time = float(under_half.iloc[0]["time"]) if len(under_half) > 0 else None

    summary_stats = {
        "n_total": n_total,
        "n_events": int(np.sum(events_list)),
        "n_censored": int(np.sum(censored_list)),
        "median_survival_time": median_time,
        "has_competing_risks": has_competing,
        "final_survival": float(surv_list[-1]),
        "conf_level": 1.0 - float(alpha),
    }
    if has_competing:
        summary_stats["final_cif_primary"] = float(cif_1_list[-1])
        summary_stats["final_cif_competing"] = float(cif_2_list[-1])

    return SurvivalResult(
        timeline=timeline_df,
        summary_stats=summary_stats,
        has_competing_risks=has_competing,
    )


# -----------------------------------------------------------------------------
# Competing Risks Cumulative Incidence Function (CIF) & Fine-Gray Estimator
# -----------------------------------------------------------------------------

class CIFResult:
    """Cause-specific Cumulative Incidence Function (CIF) result under competing risks."""

    def __init__(
        self,
        cif_table: pd.DataFrame,
        summary_stats: dict[str, Any],
    ):
        self._cif_table = cif_table
        self._summary_stats = summary_stats

    @property
    def cif_table(self) -> pd.DataFrame:
        """Tidy timeline containing time, at-risk, primary CIF, competing CIF, and CIs."""
        return self._cif_table

    def summary(self) -> dict[str, Any]:
        """Summary metrics including 30-day CIF estimates and event counts."""
        return dict(self._summary_stats)

    def to_dataframe(self) -> pd.DataFrame:
        return self._cif_table.copy()

    def predict_at_time(self, time_point: float) -> dict[str, float]:
        """Evaluates CIF point estimates and confidence intervals at a specific time (e.g. 30 days)."""
        sub = self._cif_table[self._cif_table["time"] <= time_point]
        if len(sub) == 0:
            return {
                "time": float(time_point),
                "cif_primary": 0.0,
                "cif_primary_ci_lower": 0.0,
                "cif_primary_ci_upper": 0.0,
                "cif_competing": 0.0,
                "naive_km_primary": 0.0,
            }
        last_row = sub.iloc[-1]
        return {
            "time": float(time_point),
            "cif_primary": float(last_row["cif_primary"]),
            "cif_primary_ci_lower": float(last_row["cif_primary_ci_lower"]),
            "cif_primary_ci_upper": float(last_row["cif_primary_ci_upper"]),
            "cif_competing": float(last_row["cif_competing"]),
            "naive_km_primary": float(last_row.get("naive_km_primary", last_row["cif_primary"])),
        }

    def __getitem__(self, key: str) -> Any:
        if key == "cif_table":
            return self._cif_table
        elif key in self._cif_table.columns:
            return self._cif_table[key]
        elif key in self._summary_stats:
            return self._summary_stats[key]
        raise KeyError(key)

    def plot(
        self,
        title: str | None = None,
        output_path: str | None = None,
        show: bool = False,
    ) -> Any:
        """Generates a publication-quality Competing Risks CIF plot."""
        return plot_cif(self, title=title, output_path=output_path, show=show)

    def __repr__(self) -> str:
        s = self._summary_stats
        p30 = s.get("cif_primary_30d", 0.0)
        c30 = s.get("cif_competing_30d", 0.0)
        return (
            f"<CIFResult: {len(self._cif_table)} timepoints, "
            f"30d Readmission CIF = {p30:.2%}, 30d Mortality CIF = {c30:.2%}>"
        )


def _aalen_johansen_se(times: np.ndarray, statuses: np.ndarray, grid: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Infinitesimal-jackknife standard errors of the two Aalen-Johansen CIFs (status 1 and 2) at each ``grid`` time.

    Subjects with the same time and status have the same influence, so the sum runs over those groups: memory and time are
    (number of distinct time/status pairs) x (grid length), done in blocks. Matches ``survival::survfit`` on multi-state data."""
    u = np.asarray(grid, dtype=float)
    order = np.sort(times)
    Y = (len(times) - np.searchsorted(order, u, side="left")).astype(float)
    by_time = pd.DataFrame({"t": times, "s": statuses})
    d1 = (by_time["s"] == 1).groupby(by_time["t"]).sum().reindex(u, fill_value=0).to_numpy(dtype=float)
    d2 = (by_time["s"] == 2).groupby(by_time["t"]).sum().reindex(u, fill_value=0).to_numpy(dtype=float)
    d = d1 + d2
    Ys = np.where(Y > 0, Y, 1.0)
    S = np.cumprod(np.where(Y > 0, 1.0 - d / Ys, 1.0))
    Sm = np.r_[1.0, S[:-1]]
    den = Y - d
    dens = np.where(den > 0, den, 1.0)
    keys, cnt = np.unique(np.c_[times, statuses], axis=0, return_counts=True)
    out = []
    for k, dk in ((1, d1), (2, d2)):
        lam = dk / Ys
        var = np.zeros(len(u))
        for lo in range(0, len(keys), 512):
            tg, sg, ng = keys[lo:lo + 512, 0][:, None], keys[lo:lo + 512, 1][:, None], cnt[lo:lo + 512][:, None]
            Yg = (u[None, :] <= tg).astype(float)
            at = (u[None, :] == tg).astype(float)
            dMk = at * (sg == k) - Yg * dk / Ys
            dM = at * (sg > 0) - Yg * d / Ys
            r = np.where(den > 0, dM / dens, 0.0)
            cum_r = np.cumsum(r, axis=1)
            ifs_minus = -Sm * np.c_[np.zeros((len(tg), 1)), cum_r[:, :-1]]
            IF = np.cumsum(Sm * dMk / Ys + lam * ifs_minus, axis=1)
            var += np.sum(ng * IF ** 2, axis=0)
        out.append(np.sqrt(var))
    return out[0], out[1]


def _log_ci(f: np.ndarray, se: np.ndarray, z: float) -> tuple[np.ndarray, np.ndarray]:
    """Log-transformed interval f * exp(+-z se / f), clipped to [0, 1]; (0, 0) where f is 0."""
    f = np.asarray(f, dtype=float)
    pos = f > 0
    w = np.where(pos, z * se / np.where(pos, f, 1.0), 0.0)
    return np.where(pos, np.clip(f * np.exp(-w), 0.0, 1.0), 0.0), np.where(pos, np.clip(f * np.exp(w), 0.0, 1.0), 0.0)


def _as_frame(data: Any) -> pd.DataFrame:
    if isinstance(data, tuple):
        return data[0]
    if isinstance(data, dict) and "data" in data:
        return data["data"]
    if isinstance(data, pd.DataFrame):
        return data
    raise TypeError(f"Unsupported input type: {type(data)}")


def _detect(df: pd.DataFrame, candidates: list[str], what: str) -> str:
    for c in candidates:
        if c in df.columns:
            return c
    raise ValueError(f"Could not auto-detect {what} column. Available columns: {list(df.columns)}")


def estimate_cif(
    data: Any,
    time_col: str | None = None,
    status_col: str | None = None,
    event_code: int = 1,
    competing_code: int = 2,
    alpha: float = 0.05,
) -> CIFResult:
    """Estimates Cumulative Incidence Functions (CIF) for primary events and competing risks.

    In 30-day readmission studies, in-hospital or out-of-hospital death within 30 days is a
    formal competing risk. Standard Kaplan-Meier (1 - KM) overestimates the event rate by
    treating death as non-informative censoring. This function computes cause-specific
    Aalen-Johansen CIF curves out of the box.

    Args:
        data: DataFrame or tuple `(df, summary)` from `prepare_competing_risks_data()`.
        time_col: Column name for follow-up duration (auto-detected if None).
        status_col: Column name for event status (auto-detected if None).
            0 = censored, event_code = primary event, competing_code = competing risk.
        event_code: Integer indicator for primary event of interest (default 1).
        competing_code: Integer indicator for competing risk event (default 2).
        alpha: Significance level for confidence intervals (default 0.05 for 95% CI).

    Returns:
        CIFResult: Encapsulates CIF table, 30-day point estimates, and plotting hooks.
    """
    df = _as_frame(data)
    time_col = time_col or _detect(df, ["time_days", "time", "followup_days", "duration", "days"], "time")
    status_col = status_col or _detect(df, ["status", "event", "composite_event", "outcome"], "status")
    if int(event_code) == int(competing_code) or 0 in (int(event_code), int(competing_code)):
        raise ValueError("event_code and competing_code must differ from each other and from 0 (censored).")
    _, raw = _validated_time_status(df, time_col, status_col, (0, int(event_code), int(competing_code)))
    # Recode to 0 / 1 (primary) / 2 (competing) so the codes the caller named are the ones counted.
    coded = df[[time_col]].copy()
    coded["status"] = np.select([raw == int(event_code), raw == int(competing_code)], [1, 2], 0)
    surv_res = estimate_km_survival(
        coded,
        time_col=time_col,
        status_col="status",
        alpha=alpha,
    )
    tl = surv_res.timeline.copy()

    if not surv_res.has_competing_risks:
        # Fallback if no competing risks in sample
        tl["cif_primary"] = 1.0 - tl["survival"]
        tl["cif_competing"] = 0.0
        tl["cif_primary_ci_lower"] = 1.0 - tl["ci_upper"]
        tl["cif_primary_ci_upper"] = 1.0 - tl["ci_lower"]
        tl["naive_km_primary"] = tl["cif_primary"]
        tl["events_primary"] = tl["n_events"]
        tl["events_competing"] = 0
    else:
        # Aalen-Johansen standard errors by the infinitesimal jackknife (as survival::survfit for multi-state data),
        # with log-transformed intervals (survfit's default for multi-state curves).
        z_crit = _z_critical(alpha)
        se_1, se_2 = _aalen_johansen_se(coded[time_col].to_numpy(dtype=float), coded["status"].to_numpy(), tl["time"].to_numpy())
        for col, se in (("cif_primary", se_1), ("cif_competing", se_2)):
            f = tl[col].to_numpy()
            tl[f"{col}_se"] = se
            tl[f"{col}_ci_lower"], tl[f"{col}_ci_upper"] = _log_ci(f, se, z_crit)

    summary_stats = surv_res.summary()

    # Evaluate at day 30
    sub30 = tl[tl["time"] <= 30.0]
    if len(sub30) > 0:
        r30 = sub30.iloc[-1]
        summary_stats["cif_primary_30d"] = float(r30["cif_primary"])
        summary_stats["cif_primary_30d_ci_lower"] = float(r30["cif_primary_ci_lower"])
        summary_stats["cif_primary_30d_ci_upper"] = float(r30["cif_primary_ci_upper"])
        summary_stats["cif_competing_30d"] = float(r30["cif_competing"])
        summary_stats["naive_km_30d"] = float(r30.get("naive_km_primary", r30["cif_primary"]))
        summary_stats["km_overestimation_bias_30d"] = float(
            summary_stats["naive_km_30d"] - summary_stats["cif_primary_30d"]
        )
    else:
        summary_stats["cif_primary_30d"] = 0.0
        summary_stats["cif_primary_30d_ci_lower"] = 0.0
        summary_stats["cif_primary_30d_ci_upper"] = 0.0
        summary_stats["cif_competing_30d"] = 0.0
        summary_stats["naive_km_30d"] = 0.0
        summary_stats["km_overestimation_bias_30d"] = 0.0

    return CIFResult(cif_table=tl, summary_stats=summary_stats)


class FineGrayResult:
    """Fine-Gray Subdistribution Hazard model estimation result."""

    def __init__(
        self,
        shr: float,
        log_shr: float,
        std_err: float,
        ci_lower: float,
        ci_upper: float,
        p_value: float,
        z_stat: float,
        n_samples: int,
        n_events: int,
        n_competing: int,
        group_name: str,
        conf_level: float = 0.95,
    ):
        self.conf_level = conf_level
        self.shr = shr
        self.log_shr = log_shr
        self.std_err = std_err
        self.ci_lower = ci_lower
        self.ci_upper = ci_upper
        self.p_value = p_value
        self.z_stat = z_stat
        self.n_samples = n_samples
        self.n_events = n_events
        self.n_competing = n_competing
        self.group_name = group_name

    def summary(self) -> dict[str, Any]:
        """Estimates and counts. The interval is under ``ci_lower`` / ``ci_upper`` and, for continuity with earlier releases,
        under level-named keys (``ci_lower_95`` at the default, ``ci_lower_80`` for ``alpha=0.2``); ``conf_level`` says which."""
        lvl = _level_text(self.conf_level)
        return {
            "group": self.group_name,
            "subdistribution_hazard_ratio": self.shr,
            "log_shr": self.log_shr,
            "std_err": self.std_err,
            "ci_lower": self.ci_lower,
            "ci_upper": self.ci_upper,
            f"ci_lower_{lvl}": self.ci_lower,
            f"ci_upper_{lvl}": self.ci_upper,
            "conf_level": self.conf_level,
            "z_statistic": self.z_stat,
            "p_value": self.p_value,
            "n_samples": self.n_samples,
            "n_primary_events": self.n_events,
            "n_competing_events": self.n_competing,
        }

    def to_dataframe(self) -> pd.DataFrame:
        return pd.DataFrame([self.summary()])

    def __repr__(self) -> str:
        return (
            f"<FineGrayResult: {self.group_name} sHR = {self.shr:.3f} "
            f"({_level_text(self.conf_level)}% CI: [{self.ci_lower:.3f}, {self.ci_upper:.3f}]), p = {self.p_value:.4e}>"
        )


def _fine_gray_fit(times: np.ndarray, statuses: np.ndarray, z: np.ndarray, ev: int, cr: int,
                   tol: float = 1e-12, max_iter: int = 100) -> tuple[float, float, float]:
    """``(beta, sandwich SE, model-based SE)`` of the Fine-Gray model with one covariate ``z``, as ``cmprsk::crr``.

    Subjects with the same time, status and covariate have the same contributions, so sums run over those groups. Returns
    ``(0, nan, nan)`` when the covariate does not vary among the subjects at risk or there is no primary event."""
    times = np.asarray(times, dtype=float)
    z = np.asarray(z, dtype=float)
    keys, cnt = np.unique(np.c_[times, statuses, z], axis=0, return_counts=True)
    tg, sg, zg, ng = keys[:, 0], keys[:, 1].astype(int), keys[:, 2], cnt.astype(float)
    evt = np.unique(tg[sg == ev])
    if len(evt) == 0 or np.unique(zg).size < 2:
        return 0.0, float("nan"), float("nan")
    # censoring Kaplan-Meier, read just before a time: G(x-)
    ut = np.unique(tg)
    at_risk = np.array([ng[tg >= u].sum() for u in ut])
    n_cens = np.array([ng[(tg == u) & (sg == 0)].sum() for u in ut])
    G = np.cumprod(1.0 - n_cens / at_risk)

    def g_minus(x: np.ndarray) -> np.ndarray:
        i = np.searchsorted(ut, x, side="left")
        return np.where(i > 0, G[np.maximum(i - 1, 0)], 1.0)

    comp = sg == cr
    W = (tg[None, :] >= evt[:, None]).astype(float)
    later = (tg[None, :] < evt[:, None]) & comp[None, :]
    W = np.where(later, g_minus(evt)[:, None] / g_minus(tg)[None, :], W)
    is_ev = (sg == ev)[None, :] & (tg[None, :] == evt[:, None])
    D = (is_ev * ng[None, :]).sum(1)
    Zd = (is_ev * (ng * zg)[None, :]).sum(1)

    def sums(beta: float) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        e = np.exp(beta * zg)
        return e, W @ (ng * e), W @ (ng * e * zg), W @ (ng * e * zg * zg)

    beta = 0.0
    for _ in range(max_iter):
        e, S0, S1, S2 = sums(beta)
        info = float(np.sum(D * (S2 / S0 - (S1 / S0) ** 2)))
        if info <= 0:
            return 0.0, float("nan"), float("nan")
        step = float(np.sum(Zd - D * S1 / S0)) / info
        beta += step
        if abs(step) < tol:
            break
    e, S0, S1, S2 = sums(beta)
    zbar = S1 / S0
    info = float(np.sum(D * (S2 / S0 - zbar ** 2)))
    dL = D / S0
    # eta: score residual of each subject
    eta = ((zg[None, :] - zbar[:, None]) * (is_ev - W * e[None, :] * dL[:, None])).sum(0)
    # psi: the part from estimating G, over censoring times u
    A = (zg[None, :] - zbar[:, None]) * W * (e * ng * comp)[None, :] * dL[:, None]
    psi = np.zeros(len(tg))
    for u in np.unique(tg[sg == 0]):
        pi_u = ng[tg >= u].sum()
        q = A[np.ix_(evt >= u, tg < u)].sum()
        dlc = ng[(tg == u) & (sg == 0)].sum() / pi_u
        psi += (q / pi_u) * (((tg == u) & (sg == 0)).astype(float) - (tg >= u) * dlc)
    var = float(np.sum(ng * (eta + psi) ** 2)) / info ** 2
    return float(beta), float(np.sqrt(var)), float(1.0 / np.sqrt(info))


def fine_gray_estimator(
    data: Any,
    time_col: str | None = None,
    status_col: str | None = None,
    group_col: str | None = None,
    event_code: int = 1,
    competing_code: int = 2,
    alpha: float = 0.05,
) -> FineGrayResult:
    """Estimates Fine-Gray Subdistribution Hazard Ratio (sHR) under competing risks.

    In presence of competing risks (e.g. readmission vs in-hospital death), evaluates
    the subdistribution hazard ratio between groups:

    .. math::
        \\bar{\\lambda}_1(t; Z) = \\bar{\\lambda}_{10}(t) \\exp(\\beta Z)

    Args:
        data: DataFrame containing survival follow-up.
        time_col: Follow-up duration column.
        status_col: 3-state status column (0=censor, 1=primary event, 2=competing risk).
        group_col: Binary exposure or group column (0 vs 1, or string/factor) with exactly two values and no missing
            values; the second sorted value is the exposed group. Anything else is refused.
        event_code: Integer indicator for primary event (default 1).
        competing_code: Integer indicator for competing risk (default 2).
        alpha: Significance level for the confidence interval (default 0.05 for a 95% CI).

    Returns:
        FineGrayResult: Object holding sHR, standard error, (1 - alpha) CI, and p-value.
    """
    if isinstance(data, tuple):
        df = data[0]
    elif isinstance(data, dict) and "data" in data:
        df = data["data"]
    elif isinstance(data, pd.DataFrame):
        df = data
    else:
        raise TypeError(f"Unsupported data type: {type(data)}")

    if len(df) == 0:
        raise ValueError("DataFrame is empty.")

    # Auto-detect time_col
    if time_col is None:
        for c in ["time_days", "time", "followup_days", "duration"]:
            if c in df.columns:
                time_col = c
                break
    # Auto-detect status_col
    if status_col is None:
        for c in ["status", "event", "composite_event", "outcome"]:
            if c in df.columns:
                status_col = c
                break

    if time_col is None or status_col is None:
        raise ValueError(f"Could not auto-detect the time and status columns. Available columns: {list(df.columns)}")
    if int(event_code) == int(competing_code) or 0 in (int(event_code), int(competing_code)):
        raise ValueError("event_code and competing_code must differ from each other and from 0 (censored).")
    z_crit = _z_critical(alpha)
    times, statuses = _validated_time_status(df, time_col, status_col, (0, int(event_code), int(competing_code)))

    n_samples = len(times)
    n_events = int(np.sum(statuses == event_code))
    n_competing = int(np.sum(statuses == competing_code))

    if group_col is not None:
        if group_col not in df.columns:
            raise ValueError(f"group_col {group_col!r} not found. Available columns: {list(df.columns)}")
        group_raw = df[group_col]
        n_missing = int(group_raw.isna().sum())
        if n_missing:
            raise ValueError(f"group_col {group_col!r} has {n_missing} missing value(s); drop or recode them first.")
        u_vals = np.unique(group_raw.to_numpy())
        if len(u_vals) != 2:
            raise ValueError(
                f"group_col {group_col!r} must hold exactly two values (reference and exposed); it has {len(u_vals)}. "
                "Make a binary column for the contrast you want (or filter to two groups) rather than pooling levels."
            )
        # The second sorted value is the exposed group, the first the reference.
        z_cov = (group_raw.to_numpy() == u_vals[1]).astype(float)
        group_name = f"{group_col} ({u_vals[1]} vs {u_vals[0]})"
    else:
        # Default indicator for high risk
        z_cov = np.ones(n_samples, dtype=float)
        group_name = "Overall"

    # Fine and Gray (1999) proportional subdistribution hazards for one covariate, as cmprsk::crr: competing-event
    # subjects stay in the risk set with weight G(t-) / G(X-) (G = Kaplan-Meier of censoring), Breslow ties, Newton-Raphson,
    # and crr's sandwich variance with the censoring-estimation term.
    log_shr, se_beta, se_model = _fine_gray_fit(times, statuses, z_cov, int(event_code), int(competing_code))

    z_stat = log_shr / se_beta if np.isfinite(se_beta) and se_beta > 0 else float("nan")
    # Two-sided p-value
    import math
    p_val = float(math.erfc(abs(z_stat) / math.sqrt(2.0))) if np.isfinite(z_stat) else float("nan")

    shr = float(np.exp(log_shr))
    ci_low = float(np.exp(log_shr - z_crit * se_beta))
    ci_high = float(np.exp(log_shr + z_crit * se_beta))

    return FineGrayResult(
        shr=shr,
        log_shr=float(log_shr),
        std_err=float(se_beta),
        ci_lower=ci_low,
        ci_upper=ci_high,
        p_value=p_val,
        z_stat=float(z_stat),
        n_samples=n_samples,
        n_events=n_events,
        n_competing=n_competing,
        group_name=group_name,
        conf_level=1.0 - float(alpha),
    )


def plot_cif(
    cif_result: CIFResult,
    title: str | None = None,
    output_path: str | None = None,
    show: bool = False,
) -> Any:
    """Plots competing risk cumulative incidence curves for readmission and death."""
    try:
        import matplotlib.pyplot as plt
    except ImportError:
        return None

    fig, ax = plt.subplots(figsize=(8, 5))
    df = cif_result.cif_table

    ax.step(df["time"], df["cif_primary"], where="post", color="#1f77b4", lw=2.2, label="30-day Readmission (CIF)")
    if "cif_primary_ci_lower" in df.columns:
        ax.fill_between(
            df["time"],
            df["cif_primary_ci_lower"],
            df["cif_primary_ci_upper"],
            step="post",
            alpha=0.18,
            color="#1f77b4",
            label=f"{_level_text(cif_result.summary().get('conf_level', 0.95))}% CI (Readmission)",
        )

    if "cif_competing" in df.columns and df["cif_competing"].max() > 0:
        ax.step(df["time"], df["cif_competing"], where="post", color="#d62728", lw=2.0, label="Competing Mortality (CIF)")

    if "naive_km_primary" in df.columns:
        ax.step(
            df["time"],
            df["naive_km_primary"],
            where="post",
            color="#1f77b4",
            linestyle="--",
            lw=1.5,
            alpha=0.65,
            label="Naive (1 - KM, Biased)",
        )

    ax.set_xlabel("Follow-up Time (Days)")
    ax.set_ylabel("Cumulative Incidence")
    ax.set_title(title or "Fine-Gray Competing Risks Cumulative Incidence (CIF)")
    ax.set_xlim(0, max(30, float(df["time"].max())))
    ax.set_ylim(0, max(0.25, float(df["cif_primary"].max() * 1.3)))
    ax.grid(True, linestyle=":", alpha=0.6)
    ax.legend(loc="upper left")
    plt.tight_layout()

    if output_path:
        fig.savefig(output_path, dpi=300)
    if show:
        plt.show()
    return fig

