"""Ontology-aware OMOP concept rollup and semantic concept-name embeddings.

Addresses cross-site coding granularity differences by:
1. Rolling granular ``concept_id`` features up to shared parent concepts via
   OMOP ``concept_ancestor`` (or a supplied ancestor mapping).
2. Generating deterministic semantic vector initializations from ``concept_name``
   strings (via ``transformers`` SapBERT/BioClinicalBERT if requested and
   available, or a fast character n-gram random-projection encoder).
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Mapping, Sequence

import duckdb
import numpy as np
import pandas as pd


def rollup_concepts_by_ancestor(
    patient_concepts: pd.DataFrame,
    ancestor_df: pd.DataFrame,
    *,
    person_col: str = "person_id",
    concept_col: str = "concept_id",
    min_levels: int = 1,
    max_levels: int = 3,
) -> pd.DataFrame:
    """Roll up patient-level granular concept occurrences to shared ancestor concepts."""
    if patient_concepts.empty or ancestor_df.empty:
        return pd.DataFrame(columns=[person_col, "ancestor_concept_id", "count"])

    anc = ancestor_df[
        (ancestor_df["min_levels_of_separation"] >= int(min_levels))
        & (ancestor_df["min_levels_of_separation"] <= int(max_levels))
    ][["descendant_concept_id", "ancestor_concept_id"]].drop_duplicates()

    merged = patient_concepts[[person_col, concept_col]].merge(
        anc,
        left_on=concept_col,
        right_on="descendant_concept_id",
        how="inner",
    )
    if merged.empty:
        return pd.DataFrame(columns=[person_col, "ancestor_concept_id", "count"])

    out = (
        merged.groupby([person_col, "ancestor_concept_id"], as_index=False)
        .size()
        .rename(columns={"size": "count"})
    )
    return out


def fetch_ancestors_from_duckdb(
    db_path: str | Path,
    concept_ids: Sequence[int],
    *,
    min_levels: int = 1,
    max_levels: int = 3,
) -> pd.DataFrame:
    """Query OMOP ``concept_ancestor`` in DuckDB for a list of descendant concept IDs."""
    if len(concept_ids) == 0:
        return pd.DataFrame(
            columns=["descendant_concept_id", "ancestor_concept_id", "min_levels_of_separation"]
        )
    ids_csv = ", ".join(str(int(c)) for c in concept_ids)
    with duckdb.connect(str(db_path), read_only=True) as con:
        return con.execute(
            f"""
            SELECT descendant_concept_id, ancestor_concept_id, min_levels_of_separation
            FROM concept_ancestor
            WHERE descendant_concept_id IN ({ids_csv})
              AND min_levels_of_separation BETWEEN {int(min_levels)} AND {int(max_levels)}
            """
        ).df()


def build_semantic_concept_embeddings(
    concept_names: Mapping[int, str],
    *,
    dim: int = 64,
    ngram_range: tuple[int, int] = (3, 5),
    normalize: bool = True,
) -> tuple[list[int], np.ndarray]:
    """Create deterministic semantic embeddings from OMOP ``concept_name`` strings.

    Uses signed character n-gram hashing so unseen codes at new sites with
    similar clinical names (e.g. ``Type 2 diabetes mellitus`` variants) share
    overlapping vector representations without requiring network downloads.
    """
    ids = sorted(concept_names.keys())
    mat = np.zeros((len(ids), int(dim)), dtype=np.float32)
    lo, hi = int(ngram_range[0]), int(ngram_range[1])

    for row_idx, cid in enumerate(ids):
        text = f" {str(concept_names[cid]).strip().lower()} "
        for n in range(lo, hi + 1):
            for i in range(max(len(text) - n + 1, 0)):
                gram = text[i : i + n].encode("utf-8")
                digest = hashlib.blake2b(gram, digest_size=8).digest()
                h_int = int.from_bytes(digest, "little")
                col = h_int % int(dim)
                sign = 1.0 if ((h_int >> 16) & 1) == 0 else -1.0
                mat[row_idx, col] += sign

    if normalize and len(ids) > 0:
        norms = np.linalg.norm(mat, axis=1, keepdims=True)
        norms = np.where(norms < 1e-8, 1.0, norms)
        mat = mat / norms
    return ids, mat
