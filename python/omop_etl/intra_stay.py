"""Intra-stay token tables for the sequence model (deep arm B, plan work item 5).

The analysed frame of a study run (:func:`omop_etl.challenger.load_study_frame`) has one row per index stay and no event sequences. This
module builds them from the per-site OMOP DuckDB files, day by day from admission to discharge and never beyond
(:func:`omop_etl.deep_dataset.extract_intra_stay_tokens`), shares one frozen vocabulary across sites, and aligns the result to the frame's
rows by ``(site_source, visit_occurrence_id)``:

* :func:`extract_stay_tokens`     - every site's tokens in one table (``keys`` + ``tokens`` array + vocabulary), written to a private folder.
* :func:`save_stay_tokens` / :func:`load_stay_tokens` - ``intra_stay_tokens.npz`` (row-level, private) and ``intra_stay_vocabulary.json``
  (token list and hash; no patient data).
* :func:`align_stay_tokens`       - the ``(N, days, tokens)`` array for a frame, padding stays that have no entry; returns the share missing.

Token ids are concept ids with a kind (``<concept> - lab:H``, ``- labtrend:up``, ``- drug``, ``- procedure``), so the table holds no value
that identifies a patient, but it is keyed by stay: keep it private like every other row-level file of a run.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np
import pandas as pd

__all__ = ["extract_stay_tokens", "save_stay_tokens", "load_stay_tokens", "align_stay_tokens", "StayTokenError"]

PAD = 3
_KEYS = ["site_source", "visit_occurrence_id"]


class StayTokenError(RuntimeError):
    """A token table that does not match the frame it is aligned to, or an unusable vocabulary."""


def extract_stay_tokens(db_dir: str | Path, private_dir: str | Path, sites: Sequence[str], *, max_days: int = 14, max_tokens_per_day: int = 30,
                        include: Sequence[str] = ("lab", "drug", "procedure"), limit: int | None = None,
                        features_pattern: str = "features_{site}.parquet", db_pattern: str = "omop_{site}.duckdb") -> dict[str, Any]:
    """Tokens of every stay of ``private_dir/features_<site>.parquet`` from ``db_dir/omop_<site>.duckdb`` (opened read-only).

    ``limit`` keeps the first rows of each site (a smoke run). The returned ``tokens`` are ``(n, max_days, max_tokens_per_day)`` int32 with
    one shared vocabulary (``tokenizer``): each site is tokenised on its own, then the sites' vocabularies are merged and every site's ids
    are remapped, so a token has the same id everywhere. ``keys`` holds ``site_source`` and ``visit_occurrence_id`` per row.
    ``n_events_share`` is the share of stays with at least one token (aggregate)."""
    import duckdb

    from omop_etl.deep_dataset import extract_intra_stay_tokens
    from omop_etl.ml_features import build_concept_tokenizer, n_special_tokens

    parts: list[dict[str, Any]] = []
    for site in sites:
        f = Path(private_dir) / features_pattern.format(site=site)
        if not f.is_file():
            raise StayTokenError(f"{f.name} not found in the private folder.")
        feat = pd.read_parquet(f)
        if limit:
            feat = feat.head(int(limit))
        need = {"person_id", "visit_occurrence_id", "site_source", "admit_date", "discharge_date"} - set(feat.columns)
        if need:
            raise StayTokenError(f"{f.name} lacks {sorted(need)}.")
        frame = pd.DataFrame({"person_id": feat["person_id"].astype("int64"), "index_date": pd.to_datetime(feat["admit_date"]),
                              "discharge_date": pd.to_datetime(feat["discharge_date"])})
        con = duckdb.connect(str(Path(db_dir) / db_pattern.format(site=site)), read_only=True)
        try:
            res = extract_intra_stay_tokens(con, frame, max_days=max_days, max_tokens_per_day=max_tokens_per_day, include=include)
        finally:
            con.close()
        parts.append({"keys": feat[_KEYS].reset_index(drop=True), "tensor": res["intra_tensor"], "tokenizer": res["tokenizer"]})
    if not parts:
        raise StayTokenError("no sites given.")
    ns = n_special_tokens(parts[0]["tokenizer"])
    union = sorted({t for p in parts for t in list(p["tokenizer"].concept_list)[ns:]})
    shared = build_concept_tokenizer(union)
    ids = shared.concept_map
    tensors = []
    for p in parts:
        names = list(p["tokenizer"].concept_list)
        lut = np.array([ids[t] for t in names], dtype="int32")  # specials share their ids across tokenizers, so PAD stays 3
        if lut[PAD] != PAD:
            raise StayTokenError("the padding id moved when the vocabularies were merged.")
        tensors.append(lut[p["tensor"]])
    tokens = np.concatenate(tensors, axis=0)
    keys = pd.concat([p["keys"] for p in parts], ignore_index=True)
    return {"keys": keys, "tokens": tokens, "tokenizer": shared, "max_days": int(max_days), "max_tokens_per_day": int(max_tokens_per_day),
            "n_events_share": float((tokens != PAD).any(axis=(1, 2)).mean())}


def save_stay_tokens(out_dir: str | Path, table: Mapping[str, Any]) -> dict[str, Any]:
    """Write ``intra_stay_tokens.npz`` (keys and tokens; row-level, keep private) and ``intra_stay_vocabulary.json`` (no patient data).
    Returns the vocabulary manifest."""
    from omop_etl.deep_dataset import export_concept_vocabulary

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    k = table["keys"]
    np.savez_compressed(out / "intra_stay_tokens.npz", site_source=k["site_source"].astype(str).to_numpy().astype("U"),
                        visit_occurrence_id=k["visit_occurrence_id"].astype("int64").to_numpy(), tokens=table["tokens"])
    return export_concept_vocabulary(table["tokenizer"], out / "intra_stay_vocabulary.json", name="intra_stay")


def load_stay_tokens(path: str | Path) -> dict[str, Any]:
    """The table written by :func:`save_stay_tokens` (``path`` is its folder): ``keys`` and ``tokens``."""
    z = np.load(Path(path) / "intra_stay_tokens.npz", allow_pickle=False)
    keys = pd.DataFrame({"site_source": z["site_source"].astype(str), "visit_occurrence_id": z["visit_occurrence_id"].astype("int64")})
    return {"keys": keys, "tokens": z["tokens"]}


def align_stay_tokens(df: pd.DataFrame, table: Mapping[str, Any], *, max_missing_share: float = 0.01) -> tuple[np.ndarray, float]:
    """``(tokens aligned to df's rows, share of df's stays without an entry)``. A stay absent from the table is all padding; more than
    ``max_missing_share`` absent raises :class:`StayTokenError`, because the table is then not from this frame."""
    if not set(_KEYS) <= set(df.columns):
        raise StayTokenError(f"the frame needs {_KEYS}.")
    tok = table["tokens"]
    key = pd.MultiIndex.from_frame(table["keys"][_KEYS].assign(site_source=lambda d: d["site_source"].astype(str)))
    if key.has_duplicates:
        raise StayTokenError("the token table has duplicate (site_source, visit_occurrence_id) keys.")
    want = pd.MultiIndex.from_frame(df[_KEYS].assign(site_source=lambda d: d["site_source"].astype(str),
                                                     visit_occurrence_id=lambda d: d["visit_occurrence_id"].astype("int64")))
    pos = key.get_indexer(want)
    missing = float((pos < 0).mean())
    if missing > max_missing_share:
        raise StayTokenError(f"{100 * missing:.1f}% of the frame's stays are not in the token table (limit {100 * max_missing_share:.1f}%).")
    out = np.full((len(df),) + tok.shape[1:], PAD, dtype=tok.dtype)
    ok = pos >= 0
    out[ok] = tok[pos[ok]]
    return out, missing
