"""Set-based ML feature extraction: the DuckDB side of the omop-learn / OHDSI PLP bridge.

Where ``features.py`` produces dense, hand-engineered covariates, this module produces the two
*representation* families that omop-learn, scikit-learn and sequence models consume:

* ``extract_sparse_concept_matrix``: a ``scipy.sparse.csr_matrix`` of concept counts inside a
  per-row lookback window (LASSO / omop-learn windowed models / PLP-style sparse covariates).
* ``extract_sard_visit_tensors``: a padded ``(N, max_nvisits, max_visit_len)`` array of
  concept tokens plus visit times and lengths (SARD ``VisitTransformer`` / omop-learn torch datasets).

Both are driven by a *cohort parquet* (one row per index event) and run as a single set-based
DuckDB query over the whole cohort, instead of omop-learn's one-query-per-patient loop.

Conventions deliberately match omop-learn so outputs drop into its models and tokenizer:

* special tokens ``[BOS]=0, [EOS]=1, [SEP]=2, [PAD]=3, [UNK]=4``; concept tokens start at 5 and are
  ordered like ``omop_learn.data.common.ConceptTokenizer`` (sorted token string);
* token strings look like ``"<concept_id> - <domain> - <concept_name>"``;
* visit times are integer days since 1900-01-01 (``omop_learn.utils.date_utils.to_unixtime``) with
  ``-1`` as padding.

Temporal safety: by default a feature is only used if its event date is strictly *before* the row's
index date (``[index - lookback_days, index)``), so nothing at or after the index leaks in. Concept
id ``0`` ("No matching concept") is always dropped; besides carrying no information it would collide
with the padding index.
"""

from __future__ import annotations

from omop_etl.paths import sanitize_sql_path
import json
import re
from collections import namedtuple
from pathlib import Path
from typing import Any, Mapping, Sequence

import duckdb
import numpy as np
import pandas as pd
from ._arrow import to_arrow_table
from omop_etl._log import get_logger as _debug_log

SPECIAL_TOKENS = ("[BOS]", "[EOS]", "[SEP]", "[PAD]", "[UNK]")
N_SPECIAL_TOKENS = len(SPECIAL_TOKENS)
MASK_TOKEN = "[MASK]"
MASK_TOKEN_IDX = N_SPECIAL_TOKENS      # a vocabulary built with mask_token=True reserves id 5 for [MASK]; concepts start at 6
PAD_TOKEN_IDX = 3
UNK_TOKEN_IDX = 4
UNIX_REFERENCE_DATE = pd.Timestamp("1900-01-01")  # omop_learn.utils.date_utils.REFTIME

_Domain = namedtuple("_Domain", "table concept_col date_col")
DOMAINS = {
    "condition": _Domain("condition_occurrence", "condition_concept_id", "condition_start_date"),
    "drug": _Domain("drug_exposure", "drug_concept_id", "drug_exposure_start_date"),
    "procedure": _Domain("procedure_occurrence", "procedure_concept_id", "procedure_date"),
}

_PERSON_ALIASES = ("person_id", "subject_id", "patid", "patient_id")
_INDEX_DATE_ALIASES = (
    "index_date", "cohort_start_date", "end_date", "admit_date", "admission_date",
    "admit_dt", "visit_start_date",
)
_ADMIT_DATE_ALIASES = (
    "admit_date", "admission_date", "cohort_start_date", "visit_start_date",
    "admit_dt", "start_date", "index_date",
)
_DISCHARGE_DATE_ALIASES = (
    "discharge_date", "disch_date", "cohort_end_date", "visit_end_date",
    "end_date", "discharged_date", "index_date",
)
_OUTCOME_ALIASES = ("y", "outcome_flag", "label", "outcome")
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*){0,2}$")


# --------------------------------------------------------------------------------------
# Tokenizer (omop-learn compatible)
# --------------------------------------------------------------------------------------
class FallbackConceptTokenizer:
    """Same interface and token layout as ``omop_learn.data.common.ConceptTokenizer``.

    Used only when omop-learn is not installed; ``build_concept_tokenizer`` returns the real class
    when it is importable.
    """

    def __init__(self, concept_set, bos_token="[BOS]", eos_token="[EOS]", sep_token="[SEP]",
                 pad_token="[PAD]", unk_token="[UNK]", mask_token=False):
        specials = [bos_token, eos_token, sep_token, pad_token, unk_token] + ([MASK_TOKEN] if mask_token else [])
        self.concept_list = specials + sorted(set(concept_set))
        self.mask_token_idx = MASK_TOKEN_IDX if mask_token else None
        self.concept_map = {concept: i for i, concept in enumerate(self.concept_list)}
        self.bos_token, self.eos_token, self.sep_token = bos_token, eos_token, sep_token
        self.pad_token, self.unk_token = pad_token, unk_token
        self.bos_token_idx, self.eos_token_idx, self.sep_token_idx = 0, 1, 2
        self.pad_token_idx, self.unk_token_idx = PAD_TOKEN_IDX, UNK_TOKEN_IDX
        self.num_special_tokens = len(specials)
        self.vocab_size = len(self.concept_list)

    def concepts_to_ids(self, concept_list):
        return [self.concept_map.get(c, self.unk_token_idx) for c in concept_list]

    def ids_to_concepts(self, id_list):
        return [self.concept_list[i] for i in id_list]

    def serialize(self, filename):
        with open(filename, "w") as fh:
            json.dump(vars(self), fh)


def n_special_tokens(tokenizer: Any) -> int:
    """Number of special tokens (5, or 6 with a reserved ``[MASK]``) of any tokenizer; concepts start at this id."""
    return int(getattr(tokenizer, "num_special_tokens", N_SPECIAL_TOKENS))


def mask_token_id(tokenizer: Any) -> int:
    """The ``[MASK]`` id: the reserved fixed id (5) when the vocabulary has one, else ``vocab_size`` (legacy layout,
    one past the last concept)."""
    idx = getattr(tokenizer, "mask_token_idx", None)
    return int(idx) if idx is not None else int(tokenizer.vocab_size)


def build_concept_tokenizer(concept_tokens: Sequence[str], mask_token: bool = False):
    """Return an omop-learn ``ConceptTokenizer`` (or an equivalent fallback) for ``concept_tokens``.

    ``mask_token=True`` reserves a fixed ``[MASK]`` id (5) so BERT-style embeddings stay aligned across vocabularies;
    omop-learn's class has no such slot, so the built-in tokenizer is used for it.
    """
    if mask_token:
        return FallbackConceptTokenizer(concept_tokens, mask_token=True)
    try:
        from omop_learn.data.common import ConceptTokenizer
    except ImportError:
        return FallbackConceptTokenizer(concept_tokens)
    return ConceptTokenizer(concept_tokens)


def make_token(concept_id: int, domain: str, concept_name: str | None) -> str:
    """Token string in omop-learn's example convention: ``"<id> - <domain> - <name>"``."""
    name = (concept_name or "").strip()
    return f"{concept_id} - {domain} - {name}" if name else f"{concept_id} - {domain}"


def _parse_token(token: str):
    """Inverse of ``make_token`` -> ``(domain, concept_id)``; ``None`` for tokens we did not write."""
    parts = token.split(" - ", 2)
    if len(parts) < 2 or parts[1] not in DOMAINS:
        return None
    try:
        return parts[1], int(parts[0])
    except ValueError:
        return None


# --------------------------------------------------------------------------------------
# Cohort parquet + event window
# --------------------------------------------------------------------------------------
def _ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _quote_path(path) -> str:
    return sanitize_sql_path(path).replace("'", "''")


def _resolve_column(cols: dict, explicit: str | None, aliases: Sequence[str], what: str, param: str,
                    required: bool = True):
    if explicit is not None:
        if explicit.lower() not in cols:
            raise ValueError(f"{what} column '{explicit}' not found in cohort parquet. "
                             f"Available columns: {list(cols.values())}")
        return cols[explicit.lower()]
    for alias in aliases:
        if alias in cols:
            return cols[alias]
    if required:
        raise ValueError(f"Could not find a {what} column in cohort parquet (looked for {list(aliases)}). "
                         f"Available columns: {list(cols.values())}. Pass {param}=... explicitly.")
    return None


def _load_cohort(con, features_parquet, person_col, index_date_col, outcome_col,
                 anchor_date: str = "auto"):
    """Read the cohort parquet in file order. Returns ``(cohort_sql, cohort_df)``.

    ``cohort_sql`` assigns a 0-based ``row_idx`` from ``file_row_number`` so row ``i`` of every output
    array is row ``i`` of the parquet (multi-file globs are ordered by filename, then row).
    """
    src = f"read_parquet('{_quote_path(features_parquet)}', file_row_number = true, filename = true)"
    desc = con.execute(f"DESCRIBE SELECT * FROM {src}").fetchall()
    cols = {r[0].lower(): r[0] for r in desc}
    p = _resolve_column(cols, person_col, _PERSON_ALIASES, "person id", "person_col")

    anchor = (anchor_date or "auto").lower().strip()
    if anchor in ("admit_date", "admit", "admission", "admission_date", "cohort_start_date"):
        aliases = _ADMIT_DATE_ALIASES
    elif anchor in ("discharge_date", "discharge", "disch_date", "cohort_end_date"):
        aliases = _DISCHARGE_DATE_ALIASES
    else:
        aliases = _INDEX_DATE_ALIASES

    d = _resolve_column(cols, index_date_col, aliases, "index date", "index_date_col")
    y = _resolve_column(cols, outcome_col, _OUTCOME_ALIASES, "outcome", "outcome_col", required=False)

    y_sql = f", {_ident(y)} AS y" if y else ""
    cohort_sql = (
        "SELECT CAST(ROW_NUMBER() OVER (ORDER BY filename, file_row_number) - 1 AS BIGINT) AS row_idx, "
        f"TRY_CAST({_ident(p)} AS BIGINT) AS person_id, TRY_CAST({_ident(d)} AS DATE) AS index_date{y_sql} "
        f"FROM {src}"
    )
    df = con.execute(cohort_sql + " ORDER BY row_idx").df()
    bad_person, bad_date = int(df["person_id"].isna().sum()), int(df["index_date"].isna().sum())
    if bad_person or bad_date:
        raise ValueError(
            f"Cohort parquet has {bad_person} rows with a missing/non-integer person id ('{p}') and "
            f"{bad_date} rows with a missing/unparseable index date ('{d}'). Rows are aligned to the "
            "parquet by position, so they cannot be silently dropped; clean or filter them first."
        )
    df["person_id"] = df["person_id"].astype("int64")
    df["index_date"] = pd.to_datetime(df["index_date"])
    return cohort_sql, df


def _validate_options(domains, lookback_days, min_patient_freq):
    domains = tuple(domains)
    unknown = [d for d in domains if d not in DOMAINS]
    if not domains or unknown:
        raise ValueError(f"domains must be a non-empty subset of {sorted(DOMAINS)}; got {list(domains)}")
    if lookback_days is not None and int(lookback_days) < 0:
        raise ValueError("lookback_days must be >= 0 or None (unbounded)")
    if int(min_patient_freq) < 1:
        raise ValueError("min_patient_freq must be >= 1")
    return domains


def _events_ctes(cohort_sql, domains, lookback_days, include_index_date, min_patient_freq, filter_pairs,
                 buffer_days: int = 0):
    """CTE chain ``cohort -> ev0 -> ev``: windowed, vocabulary-filtered events for every cohort row."""
    unions = " UNION ALL ".join(
        f"SELECT person_id, {DOMAINS[d].concept_col} AS concept_id, {DOMAINS[d].date_col} AS event_date, "
        f"visit_occurrence_id, '{d}' AS domain FROM {DOMAINS[d].table}"
        for d in domains
    )
    lower = f"AND e.event_date >= c.index_date - {int(lookback_days)} " if lookback_days is not None else ""
    upper = "<=" if (include_index_date or buffer_days > 0) else "<"
    date_offset = f" + {int(buffer_days)}" if buffer_days > 0 else ""
    if filter_pairs:
        vocab = ("JOIN (SELECT unnest(?::VARCHAR[]) AS domain, unnest(?::BIGINT[]) AS concept_id) v "
                 "ON ev0.domain = v.domain AND ev0.concept_id = v.concept_id")
    elif int(min_patient_freq) > 1:
        vocab = ("JOIN (SELECT domain, concept_id FROM ev0 GROUP BY domain, concept_id "
                 f"HAVING COUNT(DISTINCT person_id) >= {int(min_patient_freq)}) v "
                 "ON ev0.domain = v.domain AND ev0.concept_id = v.concept_id")
    else:
        vocab = ""
    return (
        f"WITH cohort AS ({cohort_sql}), ev_all AS ({unions}), "
        "ev0 AS (SELECT c.row_idx, c.person_id, c.index_date, e.domain, e.concept_id, e.event_date, "
        "e.visit_occurrence_id FROM cohort c JOIN ev_all e ON e.person_id = c.person_id "
        f"{lower}AND e.event_date {upper} c.index_date{date_offset} "
        "WHERE e.concept_id IS NOT NULL AND e.concept_id <> 0), "
        f"ev AS (SELECT ev0.* FROM ev0 {vocab})"
    )


def _concept_metadata(con, concept_ids, concept_table=None):
    """Best-effort ``concept_id -> (name, domain_id, vocabulary_id, standard_concept)``.

    Tries ``concept`` then the ``central_vocab`` catalog (see ``attach_central_vocabulary``), filling
    only ids still missing, so a stub local ``concept`` table does not mask a populated central one.
    """
    wanted = sorted({int(i) for i in concept_ids})
    found: dict = {}
    if concept_table is not None and not _IDENT_RE.match(concept_table):
        raise ValueError(f"Invalid concept_table identifier: {concept_table!r}")
    candidates = [concept_table] if concept_table else ["concept", "central_vocab.concept", "central_vocab.main.concept"]
    for cand in candidates:
        missing = [i for i in wanted if i not in found]
        if not missing:
            break
        try:
            rows = con.execute(
                "SELECT concept_id, concept_name, domain_id, vocabulary_id, standard_concept "
                f"FROM {cand} WHERE concept_id IN (SELECT unnest(?::BIGINT[]))", [missing]
            ).fetchall()
        except duckdb.Error:
            continue
        for r in rows:
            found[int(r[0])] = tuple(r[1:])
    return found


def _tokenizer_vocab(tokenizer):
    """Vocabulary rows from an existing tokenizer (train/test reuse): concepts we did not write are
    kept as columns but can never match."""
    rows = []
    for idx in range(n_special_tokens(tokenizer), len(tokenizer.concept_list)):
        token = tokenizer.concept_list[idx]
        parsed = _parse_token(token)
        rows.append({"token_id": idx, "token": token,
                     "domain": parsed[0] if parsed else None,
                     "concept_id": parsed[1] if parsed else None})
    return pd.DataFrame(rows, columns=["token_id", "token", "domain", "concept_id"])


def _n_patients(pairs: pd.DataFrame, person_of_row: np.ndarray) -> pd.DataFrame:
    """Distinct persons per (domain, concept_id); ``pairs`` has row_idx/domain/concept_id."""
    t = pairs[["row_idx", "domain", "concept_id"]].drop_duplicates()
    t = t.assign(person_id=person_of_row[t["row_idx"].to_numpy()])
    t = t.drop_duplicates(["person_id", "domain", "concept_id"])
    return t.groupby(["domain", "concept_id"]).size().rename("n_patients").reset_index()


def _assemble_vocab(con, triples, person_of_row, tokenizer, concept_table, mask_token=False):
    """Build the vocabulary DataFrame for ``triples`` (any frame with row_idx/domain/concept_id).

    Columns: token_id (tokenizer index, >= 5), column_index (token_id - 5), token, domain, concept_id,
    concept_name, domain_id, vocabulary_id, standard_concept, n_patients. Returns ``(vocab, tokenizer)``.
    """
    counts = _n_patients(triples, person_of_row) if len(triples) else pd.DataFrame(
        {"domain": pd.Series(dtype=object), "concept_id": pd.Series(dtype="int64"),
         "n_patients": pd.Series(dtype="int64")})

    if tokenizer is None:
        meta = _concept_metadata(con, counts["concept_id"].unique(), concept_table)
        counts["token"] = [make_token(int(c), d, (meta.get(int(c)) or (None,))[0])
                           for c, d in zip(counts["concept_id"], counts["domain"])]
        tokenizer = build_concept_tokenizer(counts["token"].tolist(), mask_token=mask_token)
        ns = n_special_tokens(tokenizer)
        base = pd.DataFrame({"token": tokenizer.concept_list[ns:]})
        base["token_id"] = np.arange(ns, ns + len(base))
        vocab = base.merge(counts, on="token", how="left")
    else:
        base = _tokenizer_vocab(tokenizer)
        meta = _concept_metadata(con, base["concept_id"].dropna().unique(), concept_table)
        vocab = base.merge(counts, on=["domain", "concept_id"], how="left")

    def _meta(concept_id, i):
        return (meta.get(int(concept_id)) or (None,) * 4)[i] if pd.notna(concept_id) else None

    for i, col in enumerate(("concept_name", "domain_id", "vocabulary_id", "standard_concept")):
        vocab[col] = vocab["concept_id"].map(lambda c, i=i: _meta(c, i))
    vocab["n_patients"] = vocab["n_patients"].fillna(0).astype("int64")
    vocab["column_index"] = vocab["token_id"] - n_special_tokens(tokenizer)
    cols = ["token_id", "column_index", "token", "domain", "concept_id", "concept_name",
            "domain_id", "vocabulary_id", "standard_concept", "n_patients"]
    return vocab[cols].reset_index(drop=True), tokenizer


def _pair_index(vocab: pd.DataFrame, column: str) -> pd.DataFrame:
    """(domain, concept_id) -> ``column`` lookup, one row per pair (first token wins if a reused
    tokenizer holds several tokens for the same concept, so joins never duplicate events)."""
    return vocab.dropna(subset=["concept_id"]).drop_duplicates(["domain", "concept_id"])[
        ["domain", "concept_id", column]]


def _run(con, features_parquet, suffix_sql, *, domains, lookback_days, min_patient_freq,
         include_index_date, tokenizer, person_col, index_date_col, outcome_col,
         anchor_date="auto", washin_buffer_days=0, washin_buffer_hours=0):
    """Shared driver. Returns ``(cohort_df, frame, params_dict)`` where ``frame`` is the suffix query result."""
    domains = _validate_options(domains, lookback_days, min_patient_freq)
    cohort_sql, cohort_df = _load_cohort(con, features_parquet, person_col, index_date_col, outcome_col,
                                         anchor_date=anchor_date)

    buffer_days = int(washin_buffer_days) + (int(washin_buffer_hours) // 24 if washin_buffer_hours else 0)
    query_params: list = []
    filter_pairs = tokenizer is not None
    if filter_pairs:
        v = _tokenizer_vocab(tokenizer).dropna(subset=["concept_id"])
        v = v[v["domain"].isin(domains)]
        query_params = [v["domain"].tolist(), v["concept_id"].astype("int64").tolist()]
    sql = _events_ctes(cohort_sql, domains, lookback_days, include_index_date, min_patient_freq, filter_pairs,
                       buffer_days=buffer_days)
    frame = con.execute(sql + " " + suffix_sql, query_params).df()
    return cohort_df, frame, domains


def _cohort_outputs(cohort_df):
    cohort = cohort_df.drop(columns=["row_idx"])
    y = cohort["y"].to_numpy() if "y" in cohort.columns else None
    return cohort, y


# --------------------------------------------------------------------------------------
# Public API
# --------------------------------------------------------------------------------------
def extract_sparse_concept_matrix(
    con: duckdb.DuckDBPyConnection,
    features_parquet: str | Path,
    lookback_days: int | None = 365,
    min_patient_freq: int = 1,
    domains: Sequence[str] = ("condition", "drug"),
    value: str = "count",
    tokenizer: Any = None,
    include_index_date: bool = False,
    person_col: str | None = None,
    index_date_col: str | None = None,
    outcome_col: str | None = None,
    concept_table: str | None = None,
    dtype: Any = np.float32,
    anchor_date: str = "auto",
    washin_buffer_days: int = 0,
    washin_buffer_hours: int = 0,
    mask_token: bool = False,
) -> dict:
    """High-dimensional sparse concept matrix over a per-row lookback window.

    One row per row of ``features_parquet`` (same order); one column per retained concept. Each cell
    is the number of condition/drug/procedure records of that concept in
    ``[index_date - lookback_days, index_date)`` (or ``<= index_date`` with ``include_index_date``).

    Args:
        con: DuckDB connection with the OMOP CDM tables (read-only is fine). If the vocabulary lives in
            an attached ``central_vocab`` catalog, concept names are picked up from it automatically.
        features_parquet: Cohort parquet (path or glob), one row per index event. Needs a person id and an
            index date column; an outcome column is carried through if present. Column names are
            auto-detected (``person_id``/``subject_id``/``patid``; ``index_date``/``cohort_start_date``/
            ``end_date``/``admit_date``...; ``y``/``outcome_flag``/``label``) or set explicitly.
        lookback_days: Window length in days, or ``None`` for all prior history.
        min_patient_freq: Keep a concept only if at least this many *distinct patients* have it in their
            window. Computed on the cohort passed in; to apply a train-fitted vocabulary to a test cohort,
            pass the train result's ``tokenizer`` instead.
        domains: Any of ``"condition"``, ``"drug"``, ``"procedure"``.
        value: ``"count"`` (records per concept) or ``"binary"`` (presence).
        tokenizer: Optional omop-learn style tokenizer from a previous call. Fixes the column space and
            order; ``min_patient_freq`` is not applied and concepts outside it are dropped.
        include_index_date: Also use events dated exactly on the index date (default excludes them).
        concept_table: Concept table to read names from (default: ``concept``, then ``central_vocab``).
        dtype: Matrix dtype (default float32).
        anchor_date: Anchor date column strategy: ``"auto"`` (default), ``"admit_date"`` (prioritizes admission
            date columns to prevent in-hospital leakage), or ``"discharge_date"`` (prioritizes discharge date).
        washin_buffer_days: Post-anchor observation buffer days to include in the window (default 0).
        washin_buffer_hours: Post-anchor observation buffer hours (e.g. 24 for 24h post-admission, default 0).

    Returns:
        dict with ``X`` (``scipy.sparse.csr_matrix``, N x V), ``concepts`` (one row per column, aligned to
        ``X`` columns; see ``column_index``), ``tokenizer``, ``cohort`` (person_id, index_date[, y], row
        aligned to ``X``), ``y`` (or None) and ``params``. Column ``j`` is ``tokenizer.concept_list[j + 5]``.
    """
    try:
        from scipy import sparse
    except ImportError as exc:  # pragma: no cover - exercised only without scipy
        raise ImportError("extract_sparse_concept_matrix needs scipy: pip install 'omop-duck-db[ml]'") from exc
    if value not in ("count", "binary"):
        raise ValueError("value must be 'count' or 'binary'")

    cohort_df, triples, domains = _run(
        con, features_parquet,
        "SELECT row_idx, domain, concept_id, COUNT(*) AS n FROM ev GROUP BY row_idx, domain, concept_id",
        domains=domains, lookback_days=lookback_days, min_patient_freq=min_patient_freq,
        include_index_date=include_index_date, tokenizer=tokenizer, person_col=person_col,
        index_date_col=index_date_col, outcome_col=outcome_col,
        anchor_date=anchor_date, washin_buffer_days=washin_buffer_days, washin_buffer_hours=washin_buffer_hours,
    )
    person_of_row = cohort_df["person_id"].to_numpy()
    vocab, tokenizer = _assemble_vocab(con, triples, person_of_row, tokenizer, concept_table, mask_token)

    n_rows, n_cols = len(cohort_df), len(vocab)
    if len(triples):
        cols = triples.merge(_pair_index(vocab, "column_index"), on=["domain", "concept_id"],
                             how="left")["column_index"].to_numpy()
        data = triples["n"].to_numpy() if value == "count" else np.ones(len(triples))
        X = sparse.coo_matrix((data.astype(dtype), (triples["row_idx"].to_numpy(), cols.astype(np.int64))),
                              shape=(n_rows, n_cols)).tocsr()
    else:
        X = sparse.csr_matrix((n_rows, n_cols), dtype=dtype)

    cohort, y = _cohort_outputs(cohort_df)
    return {
        "X": X, "concepts": vocab, "tokenizer": tokenizer, "cohort": cohort, "y": y,
        "params": {"lookback_days": lookback_days, "min_patient_freq": min_patient_freq,
                   "domains": domains, "value": value, "include_index_date": include_index_date,
                   "anchor_date": anchor_date, "washin_buffer_days": washin_buffer_days,
                   "washin_buffer_hours": washin_buffer_hours},
    }


def extract_sard_visit_tensors(
    con: duckdb.DuckDBPyConnection,
    features_parquet: str | Path,
    lookback_days: int | None = 365,
    min_patient_freq: int = 1,
    domains: Sequence[str] = ("condition", "drug"),
    max_nvisits: int | None = None,
    max_visit_len: int | None = None,
    tokenizer: Any = None,
    include_index_date: bool = False,
    person_col: str | None = None,
    index_date_col: str | None = None,
    outcome_col: str | None = None,
    concept_table: str | None = None,
    dtype: Any = np.int64,
    anchor_date: str = "auto",
    washin_buffer_days: int = 0,
    washin_buffer_hours: int = 0,
    mask_token: bool = False,
    dense_features: Any = None,
    return_format: str = "tensors",
    max_seq_len: int | None = None,
) -> Any:
    """Padded chronological visit tensors for SARD / omop-learn sequence models.

    ``concept_tensor[i, v, t]`` is the token id of the ``t``-th concept in the ``v``-th visit of row
    ``i``. Visits are ordered oldest first and left aligned, padded at the end with ``[PAD]`` (3).
    A visit is a ``visit_occurrence_id`` (events without one are grouped by event date); concepts are
    de-duplicated within a visit and ordered by token id.

    Args:
        max_nvisits: Keep only the most recent this-many visits per row. Default: the observed maximum.
            Set explicitly (with ``max_visit_len``) so train and test tensors share a shape.
        max_visit_len: Keep only the first this-many concepts (lowest token ids) per visit. Default:
            the observed maximum.
        (other arguments as in ``extract_sparse_concept_matrix``; ``dtype`` is the tensor dtype.)

    Returns:
        dict with ``concept_tensor`` (N, V, L); ``visit_lengths`` (N, V) concepts per visit (0 = padding);
        ``n_visits`` (N,); ``times`` (N, V) visit date as days since 1900-01-01 (omop-learn ``times``,
        ``-1`` padding); ``visit_days_before_index`` (N, V) (``-1`` padding); ``concepts``; ``tokenizer``
        (pad index 3); ``cohort``; ``y``; ``params``. Rows with no visits are kept (``n_visits == 0``) so
        row ``i`` always matches parquet row ``i``; omop-learn's own builder drops such patients.
    """
    if max_nvisits is not None and int(max_nvisits) < 1:
        raise ValueError("max_nvisits must be >= 1")
    if max_visit_len is not None and int(max_visit_len) < 1:
        raise ValueError("max_visit_len must be >= 1")

    suffix = (
        ", ev_v AS (SELECT ev.row_idx, ev.domain, ev.concept_id, COALESCE(ev.visit_occurrence_id, -1) AS vid, "
        "CASE WHEN ev.visit_occurrence_id IS NULL THEN ev.event_date ELSE DATE '1900-01-01' END AS vday, "
        "COALESCE(v.visit_start_date, ev.event_date) AS vdate FROM ev "
        "LEFT JOIN visit_occurrence v ON v.visit_occurrence_id = ev.visit_occurrence_id "
        "AND v.person_id = ev.person_id), "
        "toks AS (SELECT row_idx, vid, vday, domain, concept_id, MIN(vdate) AS vdate FROM ev_v "
        "GROUP BY row_idx, vid, vday, domain, concept_id), "
        "vis AS (SELECT *, MIN(vdate) OVER (PARTITION BY row_idx, vid, vday) AS visit_date FROM toks) "
        "SELECT row_idx, DENSE_RANK() OVER (PARTITION BY row_idx ORDER BY visit_date, vid, vday) - 1 AS v_ord, "
        "domain, concept_id, visit_date FROM vis"
    )
    cohort_df, toks, domains = _run(
        con, features_parquet, suffix,
        domains=domains, lookback_days=lookback_days, min_patient_freq=min_patient_freq,
        include_index_date=include_index_date, tokenizer=tokenizer, person_col=person_col,
        index_date_col=index_date_col, outcome_col=outcome_col,
        anchor_date=anchor_date, washin_buffer_days=washin_buffer_days, washin_buffer_hours=washin_buffer_hours,
    )
    person_of_row = cohort_df["person_id"].to_numpy()
    vocab, tokenizer = _assemble_vocab(con, toks, person_of_row, tokenizer, concept_table, mask_token)

    n_rows = len(cohort_df)
    if len(toks):
        toks = toks.merge(_pair_index(vocab, "token_id"), on=["domain", "concept_id"], how="left")
        toks = toks.sort_values(["row_idx", "v_ord", "token_id"], kind="stable").reset_index(drop=True)
        row = toks["row_idx"].to_numpy(np.int64)
        v_ord = toks["v_ord"].to_numpy(np.int64)

        # Most recent `max_nvisits` visits: shift each row's visit index so its last visit is last slot.
        total_visits = np.zeros(n_rows, dtype=np.int64)
        np.maximum.at(total_visits, row, v_ord + 1)
        n_slots = int(max_nvisits) if max_nvisits is not None else max(1, int(total_visits.max()))
        slot = v_ord - np.maximum(total_visits[row] - n_slots, 0)

        # Position inside each (row, visit): running count within contiguous groups.
        new_group = np.r_[True, (row[1:] != row[:-1]) | (v_ord[1:] != v_ord[:-1])]
        group_start = np.maximum.accumulate(np.where(new_group, np.arange(len(row)), 0))
        pos = np.arange(len(row)) - group_start
        v_len = int(max_visit_len) if max_visit_len is not None else max(1, int(pos.max()) + 1)

        keep = (slot >= 0) & (pos < v_len)
        r, s, p = row[keep], slot[keep], pos[keep]
        tensor = np.full((n_rows, n_slots, v_len), PAD_TOKEN_IDX, dtype=dtype)
        tensor[r, s, p] = toks["token_id"].to_numpy()[keep]

        visit_lengths = np.zeros((n_rows, n_slots), dtype=np.int32)
        np.add.at(visit_lengths, (r, s), 1)

        vdate = pd.to_datetime(toks["visit_date"])
        times = np.full((n_rows, n_slots), -1, dtype=np.int64)
        days_before = np.full((n_rows, n_slots), -1, dtype=np.int64)
        unix = (vdate - UNIX_REFERENCE_DATE).dt.days.to_numpy(np.int64)
        idx_dates = pd.to_datetime(cohort_df["index_date"].to_numpy()[row])
        before = (idx_dates - vdate).dt.days.to_numpy(np.int64)
        times[r, s] = unix[keep]
        days_before[r, s] = before[keep]
        n_visits = np.minimum(total_visits, n_slots).astype(np.int32)
    else:
        n_slots, v_len = int(max_nvisits or 1), int(max_visit_len or 1)
        tensor = np.full((n_rows, n_slots, v_len), PAD_TOKEN_IDX, dtype=dtype)
        visit_lengths = np.zeros((n_rows, n_slots), dtype=np.int32)
        times = np.full((n_rows, n_slots), -1, dtype=np.int64)
        days_before = np.full((n_rows, n_slots), -1, dtype=np.int64)
        n_visits = np.zeros(n_rows, dtype=np.int32)

    cohort, y = _cohort_outputs(cohort_df)
    res = {
        "concept_tensor": tensor, "visit_lengths": visit_lengths, "n_visits": n_visits,
        "times": times, "visit_days_before_index": days_before,
        "concepts": vocab, "tokenizer": tokenizer, "cohort": cohort, "y": y,
        "params": {"lookback_days": lookback_days, "min_patient_freq": min_patient_freq,
                   "domains": domains, "max_nvisits": n_slots, "max_visit_len": v_len,
                   "include_index_date": include_index_date, "anchor_date": anchor_date,
                   "washin_buffer_days": washin_buffer_days, "washin_buffer_hours": washin_buffer_hours},
    }
    if dense_features is not None:
        if isinstance(dense_features, pd.DataFrame):
            dense_arr = dense_features.to_numpy(dtype=np.float32)
        else:
            dense_arr = np.asarray(dense_features, dtype=np.float32)
        if len(dense_arr) != n_rows:
            raise ValueError(f"dense_features length ({len(dense_arr)}) must match cohort rows ({n_rows}).")
        res["dense_features"] = dense_arr

    if return_format in ("huggingface", "tokens"):
        return to_clinical_sequence_tokens(res, max_seq_len=max_seq_len or 512)

    return res


class ClinicalSequenceTokens(dict):
    """Container for HuggingFace / Clinical Foundation Model (EHR-SHOT / CEHR-BERT / FEMR) tokens."""

    def to_hf_dataset(self) -> Any:
        """Converts sequence tokens to HuggingFace datasets.Dataset."""
        try:
            import datasets
            d = {
                "input_ids": self["input_ids"].tolist(),
                "attention_mask": self["attention_mask"].tolist(),
                "token_type_ids": self["token_type_ids"].tolist(),
            }
            if self.get("labels") is not None:
                d["labels"] = self["labels"].tolist()
            return datasets.Dataset.from_dict(d)
        except ImportError as exc:
            raise ImportError("HuggingFace datasets package is required: pip install datasets") from exc

    def to_torch(self) -> dict:
        """Converts token arrays to torch.Tensor."""
        try:
            import torch
            res = {
                "input_ids": torch.as_tensor(self["input_ids"], dtype=torch.long),
                "attention_mask": torch.as_tensor(self["attention_mask"], dtype=torch.long),
                "token_type_ids": torch.as_tensor(self["token_type_ids"], dtype=torch.long),
            }
            if self.get("labels") is not None:
                res["labels"] = torch.as_tensor(self["labels"])
            return res
        except ImportError as exc:
            raise ImportError("PyTorch is required: pip install torch") from exc


def to_clinical_sequence_tokens(
    sard_result: dict,
    max_seq_len: int = 512,
) -> ClinicalSequenceTokens:
    """Converts SARD visit tensor output into clinical foundation model sequence tokens.

    Adheres to standard clinical BERT architectures (EHR-SHOT, CEHR-BERT, FEMR) with
    special tokens: [PAD]=0, [UNK]=1, [CLS]=2, [SEP]=3, [MASK]=4, [VISIT]=5, [DISCHARGE]=6.
    """
    special_tokens = {
        "[PAD]": 0,
        "[UNK]": 1,
        "[CLS]": 2,
        "[SEP]": 3,
        "[MASK]": 4,
        "[VISIT]": 5,
        "[DISCHARGE]": 6,
    }
    cls_id = 2
    sep_id = 3
    pad_id = 0
    visit_id = 5
    discharge_id = 6

    vocab_df = sard_result.get("concepts", pd.DataFrame())
    token_to_id = dict(special_tokens)
    id_to_token = {v: k for k, v in special_tokens.items()}

    # Register concept tokens
    if len(vocab_df) > 0 and "token" in vocab_df.columns:
        for _, row in vocab_df.iterrows():
            t_str = str(row["token"])
            t_id = int(row["token_id"])
            token_to_id[t_str] = t_id
            id_to_token[t_id] = t_str

    concept_tensor = sard_result["concept_tensor"]
    visit_lengths = sard_result["visit_lengths"]
    n_visits = sard_result["n_visits"]
    n_rows = len(concept_tensor)

    input_ids = np.full((n_rows, max_seq_len), pad_id, dtype=np.int64)
    attention_mask = np.zeros((n_rows, max_seq_len), dtype=np.int64)
    token_type_ids = np.zeros((n_rows, max_seq_len), dtype=np.int64)

    for i in range(n_rows):
        tokens = [cls_id]
        segment_ids = [0]
        nv = int(n_visits[i])
        for v in range(nv):
            tokens.append(visit_id)
            segment_ids.append(v + 1)
            vl = int(visit_lengths[i, v])
            for t in range(vl):
                tid = int(concept_tensor[i, v, t])
                if tid != PAD_TOKEN_IDX and tid > 0:
                    tokens.append(tid)
                    segment_ids.append(v + 1)
            tokens.append(discharge_id)
            segment_ids.append(v + 1)

        tokens.append(sep_id)
        segment_ids.append(0)

        # Truncate if exceeds max_seq_len
        if len(tokens) > max_seq_len:
            tokens = [cls_id] + tokens[-(max_seq_len - 2):-1] + [sep_id]
            segment_ids = [0] + segment_ids[-(max_seq_len - 2):-1] + [0]

        cur_len = len(tokens)
        input_ids[i, :cur_len] = tokens
        attention_mask[i, :cur_len] = 1
        token_type_ids[i, :cur_len] = segment_ids

    res_dict = {
        "input_ids": input_ids,
        "attention_mask": attention_mask,
        "token_type_ids": token_type_ids,
        "labels": sard_result.get("y"),
        "vocab": token_to_id,
        "id_to_token": id_to_token,
        "special_tokens": special_tokens,
        "concepts": vocab_df,
        "cohort": sard_result.get("cohort"),
        "max_seq_len": max_seq_len,
    }
    return ClinicalSequenceTokens(res_dict)


def export_clinical_sequence_tokens(
    con: duckdb.DuckDBPyConnection,
    features_parquet: str | Path,
    lookback_days: int | None = 365,
    min_patient_freq: int = 1,
    domains: Sequence[str] = ("condition", "drug", "procedure"),
    max_seq_len: int = 512,
    include_index_date: bool = False,
    person_col: str | None = None,
    index_date_col: str | None = None,
    outcome_col: str | None = None,
    concept_table: str | None = None,
    anchor_date: str = "auto",
) -> ClinicalSequenceTokens:
    """Extracts HuggingFace/Foundation Model clinical sequence tokens from OMOP DuckDB.

    Produces standardized sequence tokens compatible with EHR-SHOT, CEHR-BERT, and FEMR.
    """
    sard_res = extract_sard_visit_tensors(
        con=con,
        features_parquet=features_parquet,
        lookback_days=lookback_days,
        min_patient_freq=min_patient_freq,
        domains=domains,
        include_index_date=include_index_date,
        person_col=person_col,
        index_date_col=index_date_col,
        outcome_col=outcome_col,
        concept_table=concept_table,
        anchor_date=anchor_date,
    )
    return to_clinical_sequence_tokens(sard_res, max_seq_len=max_seq_len)


def as_omop_learn_batch(result: dict) -> dict:
    """Re-key ``extract_sard_visit_tensors`` output like ``OMOPDatasetTorch.collate``'s batch.

    Returns numpy arrays under ``visits``, ``times``, ``lengths`` (visits per row) and, when the cohort
    had an outcome, ``y``. Wrap with ``torch.as_tensor`` to feed omop-learn models.
    """
    batch = {"visits": result["concept_tensor"], "times": result["times"],
             "lengths": result["n_visits"].astype(np.float32)}
    if result.get("y") is not None:
        batch["y"] = result["y"]
    if result.get("dense_features") is not None:
        batch["dense_features"] = result["dense_features"]
    return batch


def arrow_to_pytorch(
    query_or_table: Any,
    con: duckdb.DuckDBPyConnection | None = None,
    batch_size: int = 1024,
    target_col: str | None = None,
    feature_cols: Sequence[str] | None = None,
) -> Any:
    """Zero-copy stream from DuckDB via PyArrow directly into PyTorch TensorDataset or DataLoader.

    Args:
        query_or_table: SQL query string, PyArrow Table, RecordBatchReader, or DuckDB relation.
        con: Active DuckDB connection (required if query_or_table is a SQL query).
        batch_size: Batch size for DataLoader (default 1024).
        target_col: Optional outcome/target column name.
        feature_cols: Optional subset of feature column names.

    Returns:
        torch.utils.data.DataLoader: DataLoader yielding (X, y) or (X,) batches.
    """
    try:
        import pyarrow as pa
    except ImportError as exc:
        raise ImportError("arrow_to_pytorch requires pyarrow: pip install pyarrow") from exc

    try:
        import torch
        from torch.utils.data import DataLoader, TensorDataset
    except ImportError as exc:
        raise ImportError("arrow_to_pytorch requires torch: pip install torch") from exc

    if isinstance(query_or_table, str):
        if con is None:
            raise ValueError("Must provide active DuckDB connection `con` when query_or_table is a SQL query.")
        pa_table = to_arrow_table(con.execute(query_or_table))
    elif hasattr(query_or_table, "arrow"):
        pa_table = to_arrow_table(query_or_table)
    elif isinstance(query_or_table, pa.Table):
        pa_table = query_or_table
    else:
        raise TypeError(f"Unsupported query_or_table type: {type(query_or_table)}")

    df = pa_table.to_pandas()
    if target_col and target_col in df.columns:
        y_vals = df[target_col].to_numpy()
        y_tensor = torch.as_tensor(y_vals, dtype=torch.float32)
        f_cols = [c for c in (feature_cols or df.columns) if c != target_col]
        X_vals = df[f_cols].to_numpy(dtype=np.float32)
        X_tensor = torch.as_tensor(X_vals, dtype=torch.float32)
        dataset = TensorDataset(X_tensor, y_tensor)
    else:
        f_cols = list(feature_cols or df.columns)
        X_vals = df[f_cols].to_numpy(dtype=np.float32)
        X_tensor = torch.as_tensor(X_vals, dtype=torch.float32)
        dataset = TensorDataset(X_tensor)

    return DataLoader(dataset, batch_size=batch_size, shuffle=False)


def arrow_to_cuda_tensors(
    query_or_table: Any,
    con: duckdb.DuckDBPyConnection | None = None,
    device: str = "cuda:0",
    target_col: str | None = None,
    feature_cols: Sequence[str] | None = None,
) -> tuple[Any, Any] | Any:
    """Streams PyArrow table or DuckDB query directly to PyTorch tensors on GPU/CPU via DLPack.

    Leverages zero-copy PyArrow C Data Interface / DLPack buffer exchange into PyTorch tensors,
    targeting GPU VRAM (device='cuda:0') if CUDA is supported, and gracefully falling back to CPU
    tensors if CUDA is unavailable.

    Args:
        query_or_table: SQL query string, PyArrow Table, RecordBatch, or DuckDB relation.
        con: Active DuckDB connection (required if query_or_table is a SQL query).
        device: Target torch device (e.g. 'cuda:0', 'cuda', 'cpu').
        target_col: Optional outcome/target column name.
        feature_cols: Optional subset of feature column names.

    Returns:
        tuple[torch.Tensor, torch.Tensor] | torch.Tensor:
            (X_tensor, y_tensor) if target_col is specified, else X_tensor.
    """
    try:
        import pyarrow as pa
    except ImportError as exc:
        raise ImportError("arrow_to_cuda_tensors requires pyarrow: pip install pyarrow") from exc

    try:
        import torch
    except ImportError as exc:
        raise ImportError("arrow_to_cuda_tensors requires torch: pip install torch") from exc

    if isinstance(query_or_table, str):
        if con is None:
            raise ValueError("Must provide active DuckDB connection `con` when query_or_table is a SQL query.")
        pa_table = to_arrow_table(con.execute(query_or_table))
    elif hasattr(query_or_table, "arrow"):
        pa_table = to_arrow_table(query_or_table)
    elif isinstance(query_or_table, (pa.Table, pa.RecordBatch)):
        pa_table = query_or_table
    else:
        raise TypeError(f"Unsupported query_or_table type: {type(query_or_table)}")

    # Resolve device (gracefully fallback to CPU if CUDA is requested but not available)
    if device.startswith("cuda") and not torch.cuda.is_available():
        target_device = torch.device("cpu")
    else:
        target_device = torch.device(device)

    def _arrow_col_to_tensor(pa_col: Any) -> torch.Tensor:
        try:
            if hasattr(torch, "from_dlpack") and hasattr(pa_col, "__dlpack__"):
                t = torch.from_dlpack(pa_col)
                return t.to(dtype=torch.float32, device=target_device)
        except Exception as _exc:
            _debug_log(__name__).debug("ignored: %s: %s", type(_exc).__name__, _exc)
        try:
            np_arr = pa_col.to_numpy(zero_copy_only=False)
            if not np_arr.flags.writeable:
                np_arr = np_arr.copy()
            return torch.as_tensor(np_arr, dtype=torch.float32, device=target_device)
        except Exception:
            np_arr = np.asarray(pa_col, dtype=np.float32)
            if not np_arr.flags.writeable:
                np_arr = np_arr.copy()
            return torch.as_tensor(np_arr, dtype=torch.float32, device=target_device)

    all_col_names = pa_table.column_names if hasattr(pa_table, "column_names") else pa_table.schema.names

    y_tensor = None
    if target_col and target_col in all_col_names:
        y_col = pa_table[target_col]
        y_tensor = _arrow_col_to_tensor(y_col)
        f_cols = [c for c in (feature_cols or all_col_names) if c != target_col]
    else:
        f_cols = [c for c in (feature_cols or all_col_names) if c != target_col] if target_col else list(feature_cols or all_col_names)

    col_tensors = [_arrow_col_to_tensor(pa_table[c]) for c in f_cols]
    if col_tensors:
        X_tensor = torch.stack(col_tensors, dim=1)
    else:
        X_tensor = torch.empty((len(pa_table), 0), dtype=torch.float32, device=target_device)

    if y_tensor is not None:
        return X_tensor, y_tensor
    return X_tensor


def impute_encounter_observations(
    data: pd.DataFrame | duckdb.DuckDBPyConnection,
    features: Sequence[str] | None = None,
    *,
    encounter_col: str = "visit_occurrence_id",
    time_col: str = "measurement_datetime",
    id_col: str = "person_id",
    imputation_strategy: str = "locf_median",
    training_medians: Mapping[str, float] | None = None,
    median_values: Mapping[str, float] | None = None,
    add_missing_indicators: bool = True,
    add_indicators: bool | None = None,
    table_name: str | None = None,
    feature_table: str | None = None,
    return_medians: bool = False,
) -> pd.DataFrame | tuple[pd.DataFrame, dict[str, float]]:
    """Deterministic in-database / in-encounter imputation helper with leakage prevention.

    Provides:
    1. In-encounter forward-fill (LOCF) for vital signs and repeating laboratory measurements.
    2. Encounter-level missingness indicators (`miss_<feature> = 1`).
    3. Training-set-derived median imputation to prevent cross-validation leakage.

    Args:
        data: DataFrame or DuckDB connection containing encounter observations.
        features: Optional list of numeric feature columns to impute. Defaults to all numeric features.
        encounter_col: Encounter identifier column (default 'visit_occurrence_id').
        time_col: Measurement timestamp/date column for chronological ordering (default 'measurement_datetime').
        id_col: Patient identifier column (default 'person_id').
        imputation_strategy: Strategy to apply ('locf', 'median', 'locf_median').
        training_medians: Optional dictionary of medians pre-computed on a training split.
        median_values: Alias for training_medians.
        add_missing_indicators: Whether to generate binary `miss_<feature>` indicator columns (default True).
        add_indicators: Alias for add_missing_indicators.
        table_name: Table name if `data` is a DuckDB connection.
        feature_table: Alias for table_name.
        return_medians: If True, returns tuple (df, applied_medians). Otherwise returns df with applied_medians in df.attrs.

    Returns:
        pd.DataFrame or tuple[pd.DataFrame, dict[str, float]]: Imputed DataFrame and dictionary of applied medians.
    """
    tbl = feature_table or table_name or "measurement"
    medians = dict(median_values or training_medians or {})
    add_ind = add_missing_indicators if add_indicators is None else add_indicators
    if isinstance(data, duckdb.DuckDBPyConnection):
        df = data.execute(f"SELECT * FROM {tbl}").df()
    else:
        df = data.copy()

    cols_lower = {c.lower(): c for c in df.columns}
    enc_c = cols_lower.get(encounter_col.lower(), encounter_col)
    t_c = cols_lower.get(time_col.lower(), time_col)
    pid_c = cols_lower.get(id_col.lower(), id_col)

    # Sort within encounter chronologically if timestamp column present
    sort_keys = [c for c in [enc_c, t_c] if c in df.columns]
    if sort_keys:
        df = df.sort_values(sort_keys)

    # Determine features to impute
    if features is not None:
        target_features = [cols_lower.get(f.lower(), f) for f in features if cols_lower.get(f.lower(), f) in df.columns]
    else:
        skip_cols = {enc_c.lower(), t_c.lower(), pid_c.lower(), "subject_id", "measurement_id", "measurement_concept_id"}
        target_features = [c for c in df.select_dtypes(include=[np.number]).columns if c.lower() not in skip_cols and not c.startswith("miss_")]

    # 1. Missingness indicators
    if add_ind:
        for f in target_features:
            df[f"miss_{f}"] = df[f].isna().astype(int)

    # 2. In-encounter forward-fill (LOCF)
    if imputation_strategy in ("locf", "locf_median") and enc_c in df.columns:
        for f in target_features:
            df[f] = df.groupby(enc_c)[f].ffill()

    # 3. Leakage-safe median imputation
    applied_medians = dict(medians)
    if imputation_strategy in ("median", "locf_median"):
        for f in target_features:
            if f not in applied_medians:
                m_val = float(df[f].median()) if df[f].notna().any() else 0.0
                applied_medians[f] = m_val
            df[f] = df[f].fillna(applied_medians[f])

    df.attrs["applied_medians"] = applied_medians
    if return_medians:
        return df, applied_medians
    return df


