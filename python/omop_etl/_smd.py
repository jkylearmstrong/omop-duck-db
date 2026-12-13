"""One convention for standardized mean differences when the pooled within-group SD is 0 (review 2026-12-13, F1).

A variable constant within each group has a pooled SD of 0. Following ``cobalt::col_w_smd`` (cobalt 5.1.0), the denominator is
then the SD of both groups together: n - 1 variance for continuous variables, p(1 - p) of the combined proportion for binary
ones. Equal constants give 0; different constants give a large SMD, never 0 and never NaN. Used by ``propensity``,
``reconciliation``, ``table1``, ``table1_pooled`` and ``parity``; R twins in ``R/propensity.R`` (``.smd_*``).
"""

from __future__ import annotations

import math

_TOL = 1e-12


def _finite(x) -> bool:
    return x is not None and not (isinstance(x, float) and math.isnan(x))


def whole_sample_var(m1: float, s1: float, n1: float, m0: float, s0: float, n0: float) -> float:
    """n - 1 variance of two groups combined, from each group's mean, SD (n - 1) and size."""
    n = n1 + n0
    if n <= 1:
        return 0.0
    s1 = 0.0 if not _finite(s1) else s1
    s0 = 0.0 if not _finite(s0) else s0
    ss = (n1 - 1) * s1 ** 2 + (n0 - 1) * s0 ** 2 + n1 * n0 / n * (m1 - m0) ** 2
    return max(ss / (n - 1), 0.0)


def ratio(diff: float, denom: float) -> float:
    """``diff / denom``; 0 when ``diff`` is 0, +/-inf when only the denominator is 0 (a guard: callers fall back first)."""
    if abs(diff) <= _TOL:
        return 0.0
    if not _finite(denom) or denom <= _TOL:
        return math.copysign(math.inf, diff)
    return diff / denom


def smd_continuous(m1: float, s1: float, n1: float, m0: float, s0: float, n0: float) -> float:
    """Signed ``(m1 - m0) / sqrt((s1^2 + s0^2) / 2)``, with the whole-sample SD when that is 0."""
    s1z = 0.0 if not _finite(s1) else s1
    s0z = 0.0 if not _finite(s0) else s0
    pooled = math.sqrt((s1z ** 2 + s0z ** 2) / 2.0)
    if pooled <= _TOL:
        pooled = math.sqrt(whole_sample_var(m1, s1z, n1, m0, s0z, n0))
    return ratio(m1 - m0, pooled)


def smd_binary(p1: float, n1: float, p0: float, n0: float) -> float:
    """Signed ``(p1 - p0) / sqrt((p1(1-p1) + p0(1-p0)) / 2)``, with ``sqrt(p(1-p))`` of the combined proportion when that is 0."""
    d = math.sqrt(max((p1 * (1 - p1) + p0 * (1 - p0)) / 2.0, 0.0))
    if d <= _TOL and (n1 + n0) > 0:
        p = (p1 * n1 + p0 * n0) / (n1 + n0)
        d = math.sqrt(max(p * (1 - p), 0.0))
    return ratio(p1 - p0, d)
