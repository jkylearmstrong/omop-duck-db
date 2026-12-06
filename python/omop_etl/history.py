"""Prior-visit history tensors for the SARD-style model (deep arm C, a labelled extra arm).

Arms A and B see only the index stay. Arm C also sees what happened **before** admission: the conditions and drugs of up to ``max_visits`` prior
visits inside a lookback window (default 365 days), taken with the package's :func:`omop_etl.ml_features.extract_sard_visit_tensors` anchored on
the admission date (nothing on or after admission). Results that use it must be reported separately from the index-stay-only results.

* :func:`extract_history_tokens`  - every site's ``(n, visits, concepts)`` token tensor and ``(n, visits)`` days-before-admission array, one
  shared vocabulary across sites.
* :func:`save_history_tokens` / :func:`load_history_tokens` - ``history_tokens.npz`` (row-level, private) and ``history_vocabulary.json``.
* :func:`align_history_tokens`    - both arrays aligned to a frame by ``(site_source, visit_occurrence_id)``.
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np
import pandas as pd

from omop_etl.intra_stay import PAD, StayTokenError, _KEYS, align_stay_tokens

__all__ = ["extract_history_tokens", "save_history_tokens", "load_history_tokens", "align_history_tokens"]


def extract_history_tokens(db_dir: str | Path, private_dir: str | Path, sites: Sequence[str], *, lookback_days: int = 365, max_visits: int = 25,
                           max_visit_len: int = 15, min_patient_freq: int = 25, domains: Sequence[str] = ("condition", "drug"),
                           limit: int | None = None, features_pattern: str = "features_{site}.parquet",
                           db_pattern: str = "omop_{site}.duckdb") -> dict[str, Any]:
    """History tensors of every stay of ``private_dir/features_<site>.parquet`` from ``db_dir/omop_<site>.duckdb`` (opened read-only).

    Each site is tokenised on its own (concepts seen in at least ``min_patient_freq`` of its patients), then the vocabularies are merged and the
    ids remapped so a token means the same everywhere (padding stays 3). ``days_before`` is the number of days from each visit to admission
    (padding 0 in the returned array; use the token mask to tell it from a visit on the day before). Needs ``person_id``, ``admit_date``,
    ``site_source`` and ``visit_occurrence_id`` in the features file."""
    import duckdb

    from omop_etl.ml_features import build_concept_tokenizer, extract_sard_visit_tensors, n_special_tokens

    parts: list[dict[str, Any]] = []
    for site in sites:
        f = Path(private_dir) / features_pattern.format(site=site)
        if not f.is_file():
            raise StayTokenError(f"{f.name} not found in the private folder.")
        feat = pd.read_parquet(f)
        if limit:
            feat = feat.head(int(limit))
        need = {"person_id", "visit_occurrence_id", "site_source", "admit_date"} - set(feat.columns)
        if need:
            raise StayTokenError(f"{f.name} lacks {sorted(need)}.")
        con = duckdb.connect(str(Path(db_dir) / db_pattern.format(site=site)), read_only=True)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                pq = Path(tmp) / "cohort.parquet"
                feat[["person_id", "admit_date"]].assign(person_id=lambda d: d["person_id"].astype("int64")).to_parquet(pq)
                res = extract_sard_visit_tensors(con, str(pq), lookback_days=lookback_days, min_patient_freq=min_patient_freq, domains=domains,
                                                 max_nvisits=max_visits, max_visit_len=max_visit_len, anchor_date="admit_date",
                                                 dtype=np.int32)
        finally:
            con.close()
        parts.append({"keys": feat[_KEYS].reset_index(drop=True), "tensor": res["concept_tensor"], "tokenizer": res["tokenizer"],
                      "days": np.where(res["visit_days_before_index"] < 0, 0, res["visit_days_before_index"]).astype("int32")})
    if not parts:
        raise StayTokenError("no sites given.")
    ns = n_special_tokens(parts[0]["tokenizer"])
    union = sorted({t for p in parts for t in list(p["tokenizer"].concept_list)[ns:]}, key=str)
    shared = build_concept_tokenizer(union)
    ids = shared.concept_map
    tensors = []
    for p in parts:
        lut = np.array([ids[t] for t in list(p["tokenizer"].concept_list)], dtype="int32")
        if lut[PAD] != PAD:
            raise StayTokenError("the padding id moved when the vocabularies were merged.")
        tensors.append(lut[p["tensor"]])
    tokens = np.concatenate(tensors, axis=0)
    return {"keys": pd.concat([p["keys"] for p in parts], ignore_index=True), "tokens": tokens,
            "days_before": np.concatenate([p["days"] for p in parts], axis=0), "tokenizer": shared, "lookback_days": int(lookback_days),
            "n_with_history": float((tokens != PAD).any(axis=(1, 2)).mean())}


def save_history_tokens(out_dir: str | Path, table: Mapping[str, Any]) -> dict[str, Any]:
    """Write ``history_tokens.npz`` (row-level, keep private) and ``history_vocabulary.json`` (no patient data); returns the manifest."""
    from omop_etl.deep_dataset import export_concept_vocabulary

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    k = table["keys"]
    np.savez_compressed(out / "history_tokens.npz", site_source=k["site_source"].astype(str).to_numpy().astype("U"),
                        visit_occurrence_id=k["visit_occurrence_id"].astype("int64").to_numpy(), tokens=table["tokens"],
                        days_before=table["days_before"])
    return export_concept_vocabulary(table["tokenizer"], out / "history_vocabulary.json", name="history")


def load_history_tokens(path: str | Path) -> dict[str, Any]:
    """The table written by :func:`save_history_tokens` (``path`` is its folder)."""
    z = np.load(Path(path) / "history_tokens.npz", allow_pickle=False)
    keys = pd.DataFrame({"site_source": z["site_source"].astype(str), "visit_occurrence_id": z["visit_occurrence_id"].astype("int64")})
    return {"keys": keys, "tokens": z["tokens"], "days_before": z["days_before"]}


def align_history_tokens(df: pd.DataFrame, table: Mapping[str, Any], *, max_missing_share: float = 0.01) -> tuple[np.ndarray, np.ndarray, float]:
    """``(tokens, days_before, share missing)`` aligned to ``df``'s rows; stays without an entry are all padding / zero days."""
    tok, missing = align_stay_tokens(df, {"keys": table["keys"], "tokens": table["tokens"]}, max_missing_share=max_missing_share)
    days, _ = align_stay_tokens(df, {"keys": table["keys"], "tokens": table["days_before"]}, max_missing_share=max_missing_share)
    days = np.where((tok != PAD).any(axis=2), days, 0).astype("int32")  # padding visits carry no time
    return tok, days, missing
