"""Reproducible 5-site synthetic EHR benchmark with controllable site shift.

Allows external researchers to run LOSO transportability, GroupDRO, Mondrian
conformal prediction, site-drift auditing, and Flower federation end-to-end
without access to institutional PHI.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

import numpy as np
import pandas as pd


@dataclass
class MultisiteBenchmark:
    """Synthetic 5-site clinical prediction dataset with realistic site shifts."""

    data: pd.DataFrame
    feature_cols: list[str]
    target_col: str = "readmitted_30d"
    site_col: str = "site"


def generate_multisite_synthetic_benchmark(
    *,
    n_per_site: int = 400,
    seed: int = 42,
    site_names: tuple[str, ...] = ("site_a", "site_b", "site_c", "site_d", "site_e"),
) -> MultisiteBenchmark:
    """Generate a 5-site synthetic cohort with realistic coding/missingness shifts.

    Includes:
    - ``site_b``: elevated ``discharge_status`` unknown rate (~45%) and lower
      ``med_metformin`` prevalence (mimicking site-level coding differences).
    - ``site_d``: shifted ``hba1c`` distribution (+1.0) and higher baseline risk.
    """
    rng = np.random.default_rng(int(seed))
    frames: list[pd.DataFrame] = []

    for s_idx, site in enumerate(site_names):
        n = int(n_per_site)
        age = rng.normal(62.0 + 1.5 * s_idx, 12.0, size=n).clip(18, 95)
        hba1c = rng.normal(7.6 + (1.0 if site == "site_d" else 0.0), 1.4, size=n).clip(4.5, 15.0)
        bmi = rng.normal(31.0, 6.0, size=n).clip(16.0, 55.0)
        prior_visits = rng.poisson(1.8 + 0.2 * s_idx, size=n)

        met_prob = 0.06 if site == "site_b" else 0.38
        med_metformin = rng.binomial(1, met_prob, size=n)
        med_insulin = rng.binomial(1, 0.35 + 0.04 * s_idx, size=n)

        unk_rate = 0.45 if site == "site_b" else 0.08
        is_unk = rng.random(size=n) < unk_rate
        discharge_status = np.where(is_unk, "Unknown", "Home")

        logit = (
            -3.0
            + 0.025 * (age - 60.0)
            + 0.32 * (hba1c - 7.5)
            + 0.22 * prior_visits
            + 0.35 * med_insulin
            - 0.25 * med_metformin
            + (0.35 if site == "site_d" else 0.0)
        )
        prob = 1.0 / (1.0 + np.exp(-logit))
        y = rng.binomial(1, prob, size=n)

        # Inject realistic lab missingness
        miss_mask = rng.random(size=n) < (0.18 if site == "site_e" else 0.05)
        hba1c_obs = np.where(miss_mask, np.nan, hba1c)

        frames.append(
            pd.DataFrame(
                {
                    "site": site,
                    "age": age,
                    "hba1c": hba1c_obs,
                    "bmi": bmi,
                    "prior_visits": prior_visits.astype(float),
                    "med_metformin": med_metformin.astype(float),
                    "med_insulin": med_insulin.astype(float),
                    "discharge_status": discharge_status,
                    "readmitted_30d": y.astype(int),
                }
            )
        )

    full = pd.concat(frames, ignore_index=True)
    return MultisiteBenchmark(
        data=full,
        feature_cols=["age", "hba1c", "bmi", "prior_visits", "med_metformin", "med_insulin"],
    )
