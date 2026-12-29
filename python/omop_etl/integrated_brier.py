"""Is a model right about whether **and when** patients come back? (experimental, outside the 1.0.0 API)

The Brier score judges one question: readmitted within 30 days or not. The integrated Brier score asks it for every day ``t`` from 1 to 30 and averages::

    score = mean over the days t of  mean over the stays i of  weight_i(t) * (risk_i(t) - y_i(t)) ** 2

``risk_i(t)`` is the model's risk of a readmission by day ``t``; ``y_i(t)`` is 1 from the day of the readmission on, and 0 before. Lower is better.

**Deaths.** A patient who dies before a readmission counts as not readmitted on every later day. Dying does not make a model look wrong for a low risk.

**Patients who leave the data early** count up to their last known day. The others are weighted up for them: ``weight_i(t) = 1 / G(min(end_i, t))``, where
``end_i`` is the day of the readmission or death and ``G(s)`` the share still followed on day ``s`` (Kaplan-Meier for leaving; on a shared day,
readmissions and deaths come first). A stay that left before day ``t`` has weight 0 on day ``t``. If nobody leaves early, every weight is 1 and day 30 is
the ordinary Brier score. The weights are right only if leaving has nothing to do with the risk, which these data cannot show.

A readmission that the data do not contain, for example at another hospital, counts as none. Compare scores of models on the same stays only, and never
with a day-30 Brier score: the integrated one is lower by nature, because few patients are back in the first days.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

__all__ = ["LEFT", "READMITTED", "DIED", "IntegratedBrier", "integrated_brier", "readmitted_by_day", "spread_risks"]

#: the ways a stay's follow-up ends, as in :func:`omop_etl.cohort.prepare_competing_risks_data` (``status``)
LEFT, READMITTED, DIED = 0, 1, 2


@dataclass(frozen=True)
class IntegratedBrier:
    """``score`` of the model, ``same_for_all`` the score when every stay gets the observed share of each day, and one row per day in ``days``."""

    score: float
    same_for_all: float
    days: pd.DataFrame


def _weights(day: Any, status: Any, horizon: int) -> tuple[np.ndarray, np.ndarray]:
    """``y`` and the weights, both stays by days 1 to ``horizon``."""
    if isinstance(horizon, bool) or int(horizon) != horizon or horizon < 1:
        raise ValueError("horizon must be a whole number of days, at least 1.")
    day, status, t = np.asarray(day, dtype="float64"), np.asarray(status, dtype="float64"), np.arange(1, int(horizon) + 1)
    if day.ndim != 1 or day.shape != status.shape or not len(day):
        raise ValueError("day and status must have one entry for every stay.")
    if not np.isfinite(day).all() or (day < 0).any() or (day != np.floor(day)).any():
        raise ValueError("a day is missing, negative or not whole.")
    if not np.isin(status, (LEFT, READMITTED, DIED)).all():
        raise ValueError("status must be 0 (left the data, or still followed at the end), 1 (readmitted) or 2 (died first).")
    ended = status != LEFT
    followed, g = np.ones(int(horizon) + 1), 1.0  # G(s) for s = 0 to horizon: the share followed on day s
    for s in range(int(horizon)):
        still = np.sum((day > s) | ((day == s) & ~ended))
        g *= 1 - np.sum((day == s) & ~ended) / still if still else 1.0
        followed[s + 1] = g
    past = ended[:, None] & (day[:, None] <= t)  # readmitted or dead by t
    known = past | (day[:, None] >= t)
    if not known.any(axis=0).all() or (followed[1:] <= 0).any():
        raise ValueError("nobody is followed to the last day. Use a shorter horizon.")
    at = np.minimum(np.where(ended, day, horizon)[:, None], t).astype(int)
    return ((status == READMITTED)[:, None] & past).astype(float), np.where(known, 1 / followed[at], 0.0)


def readmitted_by_day(day: Any, status: Any, horizon: int = 30) -> np.ndarray:
    """The share readmitted by day 1, 2, ... ``horizon``, with the same weights (the Aalen-Johansen estimate)."""
    y, w = _weights(day, status, horizon)
    return (w * y).mean(axis=0)


def integrated_brier(day: Any, status: Any, risks: Any, horizon: int = 30) -> IntegratedBrier:
    """``day``: whole days from discharge to the readmission, the death or the last day in the data, whichever is first. ``status``: 1 readmitted, 2 died
    first, 0 left the data or followed to the end (then ``day`` is at least ``horizon``). ``risks``: one row per stay and one column per day 1 to
    ``horizon``, never falling along a row. A missing risk is refused, not filled in."""
    y, w = _weights(day, status, horizon)
    r = np.asarray(risks, dtype="float64")
    if r.shape != y.shape:
        raise ValueError(f"risks must have {y.shape[0]} rows (stays) and {y.shape[1]} columns (days).")
    if not (np.isfinite(r).all() and (r >= 0).all() and (r <= 1).all()):
        raise ValueError("a risk is missing or not from 0 to 1.")
    if (np.diff(r, axis=1) < -1e-12).any():
        raise ValueError("a risk of a readmission by day t falls from one day to the next.")
    share = (w * y).mean(axis=0)
    by_day = (w * (r - y) ** 2).mean(axis=0)
    same = (w * (share - y) ** 2).mean(axis=0)
    days = pd.DataFrame({"day": np.arange(1, int(horizon) + 1), "brier": by_day, "same_for_all": same, "readmitted": share, "known": (w > 0).mean(axis=0)})
    return IntegratedBrier(float(by_day.mean()), float(same.mean()), days)


def spread_risks(risk: Any, earlier: Any) -> np.ndarray:
    """A curve for a model that gives only one risk, for the last day: every stay's ``risk`` times the same course over the days. ``earlier`` is
    :func:`readmitted_by_day` of other, earlier stays. Such a curve says nothing about **which** patients come back early."""
    p, c = np.asarray(risk, dtype="float64"), np.asarray(earlier, dtype="float64")
    if p.ndim != 1 or not (np.isfinite(p) & (p >= 0) & (p <= 1)).all():
        raise ValueError("a risk is missing or not from 0 to 1.")
    if c.ndim != 1 or not len(c) or not np.isfinite(c).all() or c[0] < 0 or (np.diff(c) < 0).any() or c[-1] <= 0:
        raise ValueError("earlier must be shares that never fall and end above 0.")
    return p[:, None] * (c / c[-1])[None, :]
