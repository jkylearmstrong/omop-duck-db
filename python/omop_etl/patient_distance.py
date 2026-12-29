"""How far apart are two patients, or one patient at two times? (experimental, outside the 1.0.0 API)

Three steps, each on many patients at once::

    who = pd.DataFrame({"person_id": [1, 2], "t": ["2021-03-05", "2021-06-30"]})
    snaps = patient_snapshots(con, who)              # one row per patient and concept, from records dated on or before t
    patient_delta(snaps, 0, 1)                       # what differs, in the words of omop_etl.snapshot_delta
    vecs = patient_vectors(snaps, number_scales(snaps))
    vector_steps(vecs, 0, 1)["contribution"].sum()   # the distance, with every step that makes it up
    record_distances(vecs, vecs)                     # the distance of every pair

**The vector.** Per concept: recorded (0 or 1), recency (days before ``t``), has a number in this unit (0 or 1) and that number; then age and sex.
A number is centred and scaled per concept and unit. Numbers and days are then bent into a fixed range (``z / (1 + |z|)``), so that one wrong entry
cannot dominate, while different values stay different. Two units of a concept are two coordinates, so 7 % and 53 mmol/mol are never subtracted.
The vector has no person number, so patients of two sites can be compared (:func:`stack_snapshots`).

**The distance** is the sum of the absolute differences, each times the weight of its kind (:data:`KINDS`). It is a distance in the strict sense: never
negative, the same both ways, and a detour is never shorter. It is zero exactly when the vectors are the same. ``formal/PatientDistance.lean`` proves
this for whole numbers. :func:`risk_distances` is the second distance, between the risks that models give. :func:`overlap_distances` is a simpler one between
records: which concepts they share, whatever the numbers and days. :func:`neighbour_calibration` asks whether a model's risks are right among close patients.

What it does not say: that close patients are clinically alike, or that a small distance gives a small change in risk. Equal vectors do not mean equal
records, because only the latest number and date of a concept are in the vector. Records count by their date, not by the day they were entered.
Everything here is about single patients: keep it private.
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

import numpy as np
import pandas as pd

from omop_etl.snapshot_delta import SNAPSHOT_DOMAINS, _events_sql, _one_site

__all__ = ["KINDS", "patient_snapshots", "stack_snapshots", "patient_delta", "number_scales", "patient_vectors", "vector_steps", "record_distances", "risk_distances",
           "overlap_distances", "neighbour_calibration"]

#: the kinds of coordinates
KINDS = ("recorded", "recency", "has_number", "number", "age", "sex")
_KEY = ["domain", "concept_id"]
_COORDINATE = ["kind", "domain", "concept_id", "unit"]
_NO_UNIT = -1
_YEAR, _DECADE = 365.25, 10.0


def patient_snapshots(con: Any, who: pd.DataFrame, *, lookback_days: int | None = None) -> pd.DataFrame:
    """``row, domain, concept_id, days, value, unit`` for every row of ``who`` (``person_id``, ``t``; ``row`` is the position). ``days`` is from the latest
    record to ``t``; ``value`` the latest number and its unit, as in :func:`omop_etl.snapshot_delta.snapshot_delta`. Two more rows per patient hold
    the age (year of ``t`` minus year of birth) and the sex. ``con`` holds one site's database; nothing is written to its tables."""
    _one_site(con)
    if lookback_days is not None and (isinstance(lookback_days, bool) or int(lookback_days) != lookback_days or lookback_days < 1):
        raise ValueError("lookback_days must be a whole number of at least 1, or None for the whole history.")
    t = pd.to_datetime(who["t"])
    if t.isna().any() or who["person_id"].isna().any():
        raise ValueError("a person_id or t is missing.")
    frame = pd.DataFrame({"row": np.arange(len(who), dtype="int64"), "person_id": who["person_id"].astype("int64").to_numpy(), "t": t.dt.normalize().to_numpy()})
    since = "" if lookback_days is None else f"AND e.day > CAST(w.t AS DATE) - {int(lookback_days)}"
    order = "ORDER BY number DESC, day DESC, stamp DESC NULLS LAST, record_id DESC NULLS LAST, value DESC"
    con.register("_snapshot_who", frame)
    try:
        people = con.execute("SELECT w.row, CAST(year(w.t) - p.year_of_birth AS DOUBLE) AS age, CAST(p.gender_concept_id AS BIGINT) AS sex "
                             "FROM _snapshot_who w JOIN person p USING (person_id) ORDER BY 1").df()
        if len(people) != len(frame) or people.isna().any().any():
            raise ValueError("a patient is not in the person table exactly once, or has no year of birth or sex.")
        out = con.execute(f"""
            SELECT "row", domain, concept_id, min(days) AS days, first(CASE WHEN number THEN value END {order}) AS value,
                   first(CASE WHEN number THEN unit END {order}) AS unit
            FROM (SELECT w.row, e.*, date_diff('day', e.day, CAST(w.t AS DATE)) AS days, coalesce(isfinite(e.value), FALSE) AS number
                  FROM _snapshot_who w JOIN ({_events_sql(con, list(SNAPSHOT_DOMAINS), "_snapshot_who")}) e
                    ON e.person_id = w.person_id AND e.day <= CAST(w.t AS DATE) {since})
            GROUP BY ALL ORDER BY ALL""").df()
    finally:
        con.unregister("_snapshot_who")
    extra = pd.concat([pd.DataFrame({"row": people["row"], "domain": "person", "concept_id": 0, "days": 0, "value": people["age"]}),
                       pd.DataFrame({"row": people["row"], "domain": "sex", "concept_id": people["sex"], "days": 0, "value": np.nan})])
    out = pd.concat([out.astype({"value": "float64", "unit": "Int64"}), extra.astype({"value": "float64"}).assign(unit=pd.array([pd.NA] * len(extra), "Int64"))],
                    ignore_index=True)
    out.attrs["patients"] = len(frame)
    return out


def stack_snapshots(parts: Sequence[pd.DataFrame]) -> pd.DataFrame:
    """The snapshots of several sites in one table; the rows of the second part follow those of the first, and so on."""
    out, n = [], 0
    for p in parts:
        out.append(p.assign(row=p["row"] + n))
        n += p.attrs["patients"]
    both = pd.concat(out, ignore_index=True)
    both.attrs["patients"] = n
    return both


def patient_delta(snaps: pd.DataFrame, row0: int, row1: int) -> pd.DataFrame:
    """The change from the snapshot ``row0`` to ``row1``, of one patient or two, in the columns of :func:`omop_etl.snapshot_delta.snapshot_delta` (without
    ``delta_days``). For two patients, ``GAINED`` means that only the second has the concept, ``DROPPED`` that only the first has it."""
    a, b = (snaps[(snaps["row"] == r) & ~snaps["domain"].isin(["person", "sex"])].set_index(_KEY)[["value", "unit"]] for r in (row0, row1))
    m = a.add_suffix("0").join(b.add_suffix("1"), how="outer").reset_index().sort_values(_KEY, ignore_index=True)
    at = pd.MultiIndex.from_frame(m[_KEY])
    in0, in1, has0, has1 = at.isin(a.index), at.isin(b.index), m["value0"].notna().to_numpy(), m["value1"].notna().to_numpy()
    same_unit = (m["unit0"].fillna(_NO_UNIT) == m["unit1"].fillna(_NO_UNIT)).to_numpy(bool)
    m["delta_kind"] = np.select([~in0, ~in1, ~has0 & has1, has0 & ~has1, has0 & has1 & ~same_unit, has0 & has1 & (m["value0"] != m["value1"]).to_numpy()],
                                ["GAINED", "DROPPED", "NEWLY_OBSERVED", "NEWLY_MISSING", "UNIT_CHANGED", "CHANGED"], "UNCHANGED")
    m["delta_value"] = (m["value1"] - m["value0"]).where(same_unit)
    return m[[*_KEY, "delta_kind", "value0", "value1", "unit0", "unit1", "delta_value"]]


def number_scales(snaps: pd.DataFrame) -> pd.DataFrame:
    """``centre`` (median) and ``spread`` (half the distance between the quartiles) per concept and unit. Give snapshots that take no part in what is
    judged later. A spread of 0 is replaced by the size of the centre, at least 1."""
    s = snaps[snaps["value"].notna() & (snaps["domain"] != "person")]
    q = s.assign(unit=s["unit"].fillna(_NO_UNIT).astype("int64")).groupby([*_KEY, "unit"])["value"].quantile([0.25, 0.5, 0.75]).unstack()
    if q.empty:
        return pd.DataFrame(columns=[*_KEY, "unit", "centre", "spread"])
    spread = (q[0.75] - q[0.25]) / 2
    return pd.DataFrame({"centre": q[0.5], "spread": spread.where(spread > 0, q[0.5].abs().clip(lower=1.0))}).reset_index()


def _bend(z: Any) -> Any:
    return z / (1 + np.abs(z))


def patient_vectors(snaps: pd.DataFrame, scales: pd.DataFrame) -> pd.DataFrame:
    """``row, kind, domain, concept_id, unit, value``: the coordinates that are not 0. A concept and unit that ``scales`` lacks has centre 0 and spread 1."""
    if len(scales) and not (scales["spread"] > 0).all():
        raise ValueError("a spread is not positive.")
    s = snaps.assign(unit=snaps["unit"].fillna(_NO_UNIT).astype("int64"))
    c = s[~s["domain"].isin(["person", "sex"])]
    n = c[c["value"].notna()].merge(scales.astype({"concept_id": "int64", "unit": "int64"}), on=[*_KEY, "unit"], how="left")
    age, sex = s[s["domain"] == "person"], s[s["domain"] == "sex"]
    parts = [c.assign(kind="recorded", unit=_NO_UNIT, value=1.0), c.assign(kind="recency", unit=_NO_UNIT, value=_bend(c["days"] / _YEAR)),
             n.assign(kind="has_number", value=1.0), n.assign(kind="number", value=_bend((n["value"] - n["centre"].fillna(0.0)) / n["spread"].fillna(1.0))),
             age.assign(kind="age", unit=_NO_UNIT, value=age["value"] / _DECADE),
             sex.assign(kind="sex", unit=_NO_UNIT, value=0.5)]  # one coordinate per sex: another sex moves two of them by a half
    v = pd.concat([p[["row", *_COORDINATE, "value"]] for p in parts], ignore_index=True)
    v = v[v["value"] != 0].reset_index(drop=True)
    v.attrs["patients"] = snaps.attrs["patients"]
    return v


def _weights(weights: Mapping[str, float] | None) -> dict[str, float]:
    w = {k: 1.0 for k in KINDS} if weights is None else {k: float(x) for k, x in weights.items()}
    if set(w) != set(KINDS) or not all(np.isfinite(x) and x > 0 for x in w.values()):
        raise ValueError(f"weights needs a positive number for each of {', '.join(KINDS)}.")
    return w


def vector_steps(vecs: pd.DataFrame, row0: int, row1: int, weights: Mapping[str, float] | None = None) -> pd.DataFrame:
    """Every coordinate that differs, with its ``step`` from ``row0`` to ``row1`` and its ``contribution`` (weight times size), largest first. The distance is
    the sum of the contributions."""
    w = _weights(weights)
    a, b = (vecs[vecs["row"] == r].set_index(_COORDINATE)["value"] for r in (row0, row1))
    step = b.sub(a, fill_value=0.0)
    out = step[step != 0].rename("step").reset_index()
    out["contribution"] = out["step"].abs() * out["kind"].map(w).astype("float64")
    return out.sort_values(["contribution", *_COORDINATE], ascending=[False, True, True, True, True], ignore_index=True)


def record_distances(a: pd.DataFrame, b: pd.DataFrame, weights: Mapping[str, float] | None = None, *, by_kind: bool = False) -> Any:
    """The distance of every patient of ``a`` to every one of ``b`` as an array, or with ``by_kind`` one array per kind before the weights."""
    import duckdb

    w, shape = _weights(weights), (a.attrs["patients"], b.attrs["patients"])
    con = duckdb.connect()
    try:
        con.register("a", a)
        con.register("b", b)
        # |x - y| = |x| + |y| + (|x - y| - |x| - |y|), and the last part is 0 unless both have the coordinate
        shared = con.execute("SELECT kind, a.row AS i, b.row AS j, sum(abs(a.value - b.value) - abs(a.value) - abs(b.value)) AS s "
                             "FROM a JOIN b USING (kind, domain, concept_id, unit) GROUP BY ALL").fetchnumpy()
    finally:
        con.close()
    kind, out = np.asarray(shared["kind"]).astype(str), {}
    for k in KINDS:
        size = [np.bincount(v["row"][v["kind"] == k], weights=v["value"][v["kind"] == k].abs(), minlength=n).astype("float64") for v, n in zip((a, b), shape)]
        d = size[0][:, None] + size[1][None, :]
        at = kind == k
        d[shared["i"][at], shared["j"][at]] += shared["s"][at]
        out[k] = np.maximum(d, 0.0)
        out[k][out[k] < 1e-9] = 0.0  # rounding of the sums
    return out if by_kind else sum(w[k] * out[k] for k in KINDS)


def risk_distances(a: Any, b: Any, weights: Sequence[float] | None = None) -> np.ndarray:
    """The second distance: the weighted sum over the models of the differences in risk, for every row of ``a`` with every row of ``b`` (rows are patients,
    columns the same models). A missing risk gives a missing distance; it is never filled in."""
    x, y = np.atleast_2d(np.asarray(a, dtype="float64")), np.atleast_2d(np.asarray(b, dtype="float64"))
    w = np.ones(x.shape[1]) if weights is None else np.asarray(weights, dtype="float64")
    if x.shape[1] != y.shape[1] or w.shape != (x.shape[1],) or not (np.isfinite(w) & (w > 0)).all():
        raise ValueError("both need the same models, and one positive weight for each.")
    if ((x < 0) | (x > 1)).any() or ((y < 0) | (y > 1)).any():
        raise ValueError("a risk is not from 0 to 1.")
    return sum(w[m] * np.abs(x[:, m][:, None] - y[:, m][None, :]) for m in range(len(w)))


def overlap_distances(a: pd.DataFrame, b: pd.DataFrame, domains: Sequence[str] | None = None) -> np.ndarray:
    """The Jaccard distance of every patient of ``a`` to every one of ``b`` (vectors from :func:`patient_vectors`): of the concepts that at least one of the
    two has, the share that only one has. From 0 (the same concepts) to 1 (none in common); two patients without concepts are 0 apart. Numbers, units, days,
    age and sex do not count. ``domains`` keeps only these, for example ``["condition"]``."""
    import duckdb

    if isinstance(domains, str) or (domains is not None and (not len(domains) or set(domains) - set(SNAPSHOT_DOMAINS))):
        raise ValueError(f"domains must be a list from {', '.join(SNAPSHOT_DOMAINS)}.")
    shape = (a.attrs["patients"], b.attrs["patients"])
    x, y = (v[(v["kind"] == "recorded") & (True if domains is None else v["domain"].isin(domains))][["row", *_KEY]] for v in (a, b))
    con = duckdb.connect()
    try:
        con.register("x", x)
        con.register("y", y)
        n = con.execute("SELECT x.row AS i, y.row AS j, count(*) AS n FROM x JOIN y USING (domain, concept_id) GROUP BY ALL").fetchnumpy()
    finally:
        con.close()
    both = np.zeros(shape)
    both[n["i"], n["j"]] = n["n"]
    size = [np.bincount(v["row"], minlength=m) for v, m in zip((x, y), shape)]
    either = size[0][:, None] + size[1][None, :] - both
    return np.where(either > 0, 1 - both / np.maximum(either, 1), 0.0)


def neighbour_calibration(d: Any, y: Any, p: Any, k: int = 50, *, draws: int = 200, seed: int = 0) -> dict[str, float]:
    """Is a model right among patients who are alike? ``d`` holds the distances between the same patients both ways, ``y`` their outcomes (0 or 1), ``p``
    their risks. For every patient, the ``k`` closest others: ``gap`` is the mean size of (share with the outcome - mean risk).

    **A gap is above 0 for a perfect model too**, because ``k`` outcomes are few. ``chance`` is the mean gap when outcomes are drawn from the risks
    themselves, and ``chance_high`` the gap that 5% of the draws exceed. Only a gap above ``chance_high`` is a sign of wrong risks. Use patients who took
    no part in fitting the model. Ties go to the earlier row."""
    d, y, p = np.asarray(d, dtype="float64"), np.asarray(y, dtype="float64"), np.asarray(p, dtype="float64")
    n = len(y)
    if d.shape != (n, n) or p.shape != (n,) or y.shape != (n,):
        raise ValueError("d, y and p must be about the same patients.")
    if not (np.isfinite(d).all() and np.isin(y, (0, 1)).all() and ((p >= 0) & (p <= 1)).all()):
        raise ValueError("a distance or a risk is missing, or an outcome is not 0 or 1.")
    if not 1 <= k < n or draws < 1:
        raise ValueError("k must be from 1 to the number of the other patients, and draws at least 1.")
    d = d.copy()
    np.fill_diagonal(d, np.inf)
    near = np.argsort(d, axis=1, kind="stable")[:, :k]
    expected, rng = p[near].mean(axis=1), np.random.default_rng(seed)
    by_chance = [float(np.abs((rng.random(n) < p)[near].mean(axis=1) - expected).mean()) for _ in range(draws)]
    return {"k": k, "gap": float(np.abs(y[near].mean(axis=1) - expected).mean()), "chance": float(np.mean(by_chance)),
            "chance_high": float(np.quantile(by_chance, 0.95))}
