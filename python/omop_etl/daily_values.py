"""Laboratory and vital values per day of a stay: the input of GRU-D (experimental).

One number per concept and day, the last one recorded that day, from admission to discharge and never after. Values are kept as recorded; each model
brings its own centre and scale, taken from its training stays. A value that was not measured stays missing, which GRU-D reads as such.

* :func:`stay_daily_values`     - the values of some stays of one OMOP DuckDB database.
* :func:`extract_daily_values`  - every site's stays of a finished study run in one table, with the concepts that most training stays have.
* :func:`save_daily_values` / :func:`load_daily_values` - ``daily_values.npz`` (row-level: keep private).
* :func:`align_daily_values`    - the ``(stays, days, concepts)`` array for a frame.
* :func:`value_scale` / :func:`scale_values` - centre and scale per concept, and what the network is given.

Units: the values of a concept are taken as they are, so a site that records a concept in another unit has to be converted before.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np
import pandas as pd

__all__ = ["DailyValueError", "stay_daily_values", "extract_daily_values", "save_daily_values", "load_daily_values", "align_daily_values", "value_scale",
           "scale_values"]

_KEYS = ["site_source", "visit_occurrence_id"]
CLIP = 10.0  # standard deviations; a wrong entry cannot dominate


class DailyValueError(RuntimeError):
    """A table of daily values that is not usable, or does not belong to the frame."""


def stay_daily_values(con: Any, stays: pd.DataFrame, *, concept_ids: Sequence[int] | None = None, max_days: int = 14) -> pd.DataFrame:
    """``row, day, concept_id, value`` for ``stays`` (``person_id``, ``index_date``, ``discharge_date``; ``row`` is the position). Day 0 is the day of
    admission. The last value of a day counts; without a time of day, or at the same time, the larger ``measurement_id`` is the later one."""
    frame = pd.DataFrame({"row_idx": np.arange(len(stays), dtype="int64"), "person_id": stays["person_id"].astype("int64").to_numpy(),
                          "admit": pd.to_datetime(stays["index_date"]).dt.normalize().to_numpy(), "disch": pd.to_datetime(stays["discharge_date"]).dt.normalize().to_numpy()})
    have = {r[0].lower() for r in con.execute("SELECT column_name FROM information_schema.columns WHERE table_name = 'measurement'").fetchall()}
    order = [f"m.{c} DESC NULLS LAST" for c in ("measurement_datetime", "measurement_id") if c in have] + ["m.value_as_number DESC"]
    only = "" if concept_ids is None else f"AND m.measurement_concept_id IN ({', '.join(str(int(c)) for c in concept_ids) or 'NULL'})"
    con.register("_daily_value_stays", frame)
    try:
        return con.execute(f"""
            SELECT row_idx AS "row", CAST(day AS INTEGER) AS day, concept_id, value FROM (
                SELECT s.row_idx, date_diff('day', CAST(s.admit AS DATE), CAST(m.measurement_date AS DATE)) AS day, m.measurement_concept_id AS concept_id,
                       CAST(m.value_as_number AS DOUBLE) AS value,
                       row_number() OVER (PARTITION BY s.row_idx, m.measurement_concept_id, CAST(m.measurement_date AS DATE) ORDER BY {', '.join(order)}) AS k
                FROM _daily_value_stays s JOIN measurement m ON m.person_id = s.person_id
                WHERE m.measurement_concept_id <> 0 {only} AND m.value_as_number IS NOT NULL AND isfinite(CAST(m.value_as_number AS DOUBLE))
                  AND CAST(m.measurement_date AS DATE) BETWEEN CAST(s.admit AS DATE) AND CAST(s.disch AS DATE))
            WHERE k = 1 AND day < {int(max_days)} ORDER BY 1, 2, 3""").df()
    finally:
        con.unregister("_daily_value_stays")


def extract_daily_values(db_dir: str | Path, private_dir: str | Path, sites: Sequence[str], *, cutoff: str, concept_ids: Sequence[int] | None = None,
                         top_concepts: int = 50, max_days: int = 14, limit: int | None = None, features_pattern: str = "features_{site}.parquet",
                         db_pattern: str = "omop_{site}.duckdb") -> dict[str, Any]:
    """The daily values of every stay of ``private_dir/features_<site>.parquet`` from ``db_dir/omop_<site>.duckdb`` (opened read-only):
    ``keys``, ``values`` ``(stays, days, concepts)`` with NaN where nothing was measured, and ``concepts``.

    Without ``concept_ids``, the ``top_concepts`` that most stays admitted before ``cutoff`` have, so that no held-out stay takes part in the choice."""
    import duckdb

    parts, keys, n = [], [], 0
    for site in sites:
        f = Path(private_dir) / features_pattern.format(site=site)
        if not f.is_file():
            raise DailyValueError(f"{f.name} not found in the private folder.")
        feat = pd.read_parquet(f)
        feat = feat.head(int(limit)) if limit else feat
        need = {"person_id", *_KEYS, "admit_date", "discharge_date"} - set(feat.columns)
        if need:
            raise DailyValueError(f"{f.name} lacks {sorted(need)}.")
        con = duckdb.connect(str(Path(db_dir) / db_pattern.format(site=site)), read_only=True)
        try:
            v = stay_daily_values(con, feat.rename(columns={"admit_date": "index_date"}), concept_ids=concept_ids, max_days=max_days)
        finally:
            con.close()
        parts.append(v.assign(row=v["row"] + n))
        keys.append(feat[[*_KEYS, "admit_date"]])
        n += len(feat)
    if not parts:
        raise DailyValueError("no sites given.")
    long, key = pd.concat(parts, ignore_index=True), pd.concat(keys, ignore_index=True)
    if concept_ids is None:
        train = np.flatnonzero((pd.to_datetime(key["admit_date"]) < pd.Timestamp(cutoff)).to_numpy())
        seen = long.loc[long["row"].isin(train), ["row", "concept_id"]].drop_duplicates()["concept_id"].value_counts()
        concept_ids = sorted(seen.index, key=lambda c: (-seen[c], c))[: int(top_concepts)]
    concepts = [int(c) for c in concept_ids]
    if not concepts or len(set(concepts)) != len(concepts):
        raise DailyValueError("no concept with a number was found, or one is listed twice.")
    at = {c: i for i, c in enumerate(concepts)}
    long = long[long["concept_id"].isin(at)]
    values = np.full((n, int(max_days), len(concepts)), np.nan, dtype="float64")
    values[long["row"].to_numpy(), long["day"].to_numpy(), long["concept_id"].map(at).to_numpy(dtype="int64")] = long["value"].to_numpy()
    return {"keys": key[_KEYS], "values": values, "concepts": concepts}


def save_daily_values(out_dir: str | Path, table: Mapping[str, Any]) -> Path:
    """Writes ``daily_values.npz`` (row-level: keep private)."""
    out, k = Path(out_dir), table["keys"]
    out.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(out / "daily_values.npz", site_source=k["site_source"].astype(str).to_numpy().astype("U"),
                        visit_occurrence_id=k["visit_occurrence_id"].astype("int64").to_numpy(), values=table["values"], concepts=np.asarray(table["concepts"], dtype="int64"))
    return out / "daily_values.npz"


def load_daily_values(path: str | Path) -> dict[str, Any]:
    """The table written by :func:`save_daily_values`; ``path`` is its folder."""
    z = np.load(Path(path) / "daily_values.npz", allow_pickle=False)
    keys = pd.DataFrame({"site_source": z["site_source"].astype(str), "visit_occurrence_id": z["visit_occurrence_id"].astype("int64")})
    return {"keys": keys, "values": z["values"], "concepts": [int(c) for c in z["concepts"]]}


def align_daily_values(df: pd.DataFrame, table: Mapping[str, Any], *, max_missing_share: float = 0.01) -> tuple[np.ndarray, float]:
    """``(values of df's rows, share of df's stays that are not in the table)``. More than ``max_missing_share`` raises: it is then another run's table."""
    def index(d: pd.DataFrame) -> pd.MultiIndex:
        return pd.MultiIndex.from_arrays([d["site_source"].astype(str), d["visit_occurrence_id"].astype("int64")])

    if not set(_KEYS) <= set(df.columns):
        raise DailyValueError(f"the frame needs {_KEYS}.")
    key = index(table["keys"])
    if key.has_duplicates:
        raise DailyValueError("the table has a stay twice.")
    pos = key.get_indexer(index(df))
    missing = float((pos < 0).mean())
    if missing > max_missing_share:
        raise DailyValueError(f"{100 * missing:.1f}% of the frame's stays are not in the table of daily values (limit {100 * max_missing_share:.1f}%).")
    out = np.full((len(df), *table["values"].shape[1:]), np.nan)
    out[pos >= 0] = table["values"][pos[pos >= 0]]
    return out, missing


def value_scale(values: np.ndarray) -> dict[str, list[float]]:
    """``{"mean", "sd"}`` per concept. Give the training stays only."""
    flat = values.reshape(-1, values.shape[-1])
    seen = ~np.isnan(flat)
    n = np.maximum(seen.sum(axis=0), 1)
    mean = np.where(seen, flat, 0.0).sum(axis=0) / n
    sd = np.sqrt((np.where(seen, flat - mean, 0.0) ** 2).sum(axis=0) / n)
    return {"mean": mean.tolist(), "sd": np.where(sd > 0, sd, 1.0).tolist()}


def scale_values(values: np.ndarray, scale: Mapping[str, Sequence[float]]) -> tuple[np.ndarray, np.ndarray]:
    """``(values in standard deviations, measured)`` as ``obs`` and ``obs_mask`` of :func:`omop_etl.deep_models.make_mlp_fit_predict`."""
    z = np.clip((values - np.asarray(scale["mean"])) / np.asarray(scale["sd"]), -CLIP, CLIP)
    seen = ~np.isnan(values)
    return np.where(seen, z, 0.0).astype("float32"), seen.astype("float32")
