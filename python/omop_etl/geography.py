"""Area-level social/geographic features (RUCA, SDI) for model replication at another OMOP site.

OMOP CDM v5.4 stores only raw address fields (``location``); it defines no RUCA or SDI. A model that uses them as
predictors therefore needs three things at the replicating site, all supplied here or by the model release:

* a dated address history, so the address *in effect at the index admission* can be chosen (:func:`load_location` fills
  ``person_address_history``; without it :func:`derive_geography_features` falls back to ``person.location_id``);
* a ZIP -> RUCA crosswalk (USDA) and a ZCTA -> SDI score table (Robert Graham Center), both supplied by the caller;
* the **fixed SDI quintile cut points** of the training cohort (``sdi_cut_points``, four ascending scores). Cutting at
  quantiles of the local population would change every patient's quintile whenever the local SDI distribution differs
  from the training one ("quintile drift"), so :func:`derive_geography_features` refuses to run without cut points
  unless ``fit_cut_points=True`` is passed explicitly (training-site use only; the fitted cuts are returned in
  ``frame.attrs["sdi_cut_points"]`` so they can be published with the model).

Address rule (reference study): the address whose period contains the admission date; else the most recent address that
started before admission; else the earliest address that started after it. Addresses with a ZIP always beat those
without. Ties: ``preferred = 'Y'``, then the nearest start date, then the later start, then the lowest ZIP (so the result is
reproducible: addresses that tie on every earlier key, for example two periods that share their boundary date, otherwise
pick one at random).

RUCA labels follow the reference coding: primary code 1 = Metropolitan, 2 = Micropolitan, 3 and above = Small Town / Rural.
USDA code 99 ("not coded": unpopulated tracts, PO-box ZIPs) is "RUCA: Missing / Unknown" since 0.34.2 (Kyle's review: it is
not a rural place); the reference put it in Small Town / Rural, which ``code_99_missing=False`` restores (only for a model
trained that way).
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Sequence

import duckdb
import numpy as np
import pandas as pd

from omop_etl.custom_covariates import DERIVED_VALUE_TYPE_CONCEPT_ID, write_custom_covariates
from omop_etl._duckdb_compat import fetchone

__all__ = [
    "RUCA_MISSING", "SDI_MISSING", "SDI_LABELS", "SDI_PROBS",
    "ruca_category", "fit_sdi_cut_points", "assign_sdi_quintile", "validate_sdi_cut_points",
    "read_ruca_crosswalk", "read_sdi_table", "derive_geography_features", "write_geography_measurements",
    "GEOGRAPHY_CONCEPT_IDS", "find_address_tables", "resolve_address_table",
]

RUCA_MISSING = "RUCA: Missing / Unknown"
SDI_MISSING = "SDI: Missing / Unknown"
SDI_LABELS = ["SDI Quintile 1 (Least Deprived)", "SDI Quintile 2", "SDI Quintile 3", "SDI Quintile 4",
              "SDI Quintile 5 (Most Deprived)"]
SDI_PROBS = (0.2, 0.4, 0.6, 0.8)
_ADDRESS_TABLE = "person_address_history"


def zip5_sql(expr: str) -> str:
    """SQL turning a stored ZIP text into its 5-digit ZIP, or NULL (0.34.2): the first five digits of a 5- or 9-digit ZIP
    ("02108", "02108-1234", "021081234"); a 4-digit ZIP or an 8-digit ZIP+4 that lost its leading zero is padded ("8101" ->
    "08101", "21081234" -> "02108"). A 3-digit value is left out: in a de-identified extract it is a ZIP3, which the ZIP3
    fallback reads. Before, readers took the first run of five digits and a 4-digit ZIP was lost."""
    t = f"NULLIF(TRIM(CAST({expr} AS VARCHAR)), '')"
    return (f"CASE WHEN regexp_matches({t}, '^[0-9]{{5}}([^0-9]|$)') OR regexp_matches({t}, '^[0-9]{{9}}$') THEN substr({t}, 1, 5) "
            f"WHEN regexp_matches({t}, '^[0-9]{{4}}$') THEN lpad({t}, 5, '0') "
            f"WHEN regexp_matches({t}, '^[0-9]{{8}}$') THEN substr(lpad({t}, 9, '0'), 1, 5) END")


def ruca_category(code: Any, *, code_99_missing: bool = True) -> str:
    """Primary RUCA code -> model category (secondary digits, e.g. 4.2, are ignored)."""
    try:
        if code is None or pd.isna(code):
            return RUCA_MISSING
        p = int(float(code))
    except (TypeError, ValueError):
        return RUCA_MISSING
    if p < 1 or (code_99_missing and p == 99):
        return RUCA_MISSING
    return {1: "RUCA: Metropolitan (1.0)", 2: "RUCA: Micropolitan (2.0)"}.get(p, "RUCA: Small Town / Rural (3+)")


def validate_sdi_cut_points(cut_points: Sequence[float]) -> list[float]:
    cuts = [float(c) for c in cut_points]
    if len(cuts) != 4 or not all(math.isfinite(c) for c in cuts) or any(b <= a for a, b in zip(cuts, cuts[1:])):
        raise ValueError(f"sdi_cut_points must be four finite, strictly ascending SDI scores; got {list(cut_points)!r}.")
    return cuts


def fit_sdi_cut_points(scores: Any) -> list[float]:
    """Quintile boundaries (20/40/60/80th percentiles) of the known SDI scores - run once on the training cohort."""
    s = pd.to_numeric(pd.Series(scores), errors="coerce").dropna()
    if len(s) < 5:
        raise ValueError("Need at least 5 non-missing SDI scores to fit quintile cut points.")
    return validate_sdi_cut_points(np.quantile(s.to_numpy(float), SDI_PROBS).tolist())


def assign_sdi_quintile(scores: Any, cut_points: Sequence[float]) -> pd.Series:
    """Bin SDI scores against fixed cut points; a score equal to a cut point goes to the higher quintile."""
    cuts = validate_sdi_cut_points(cut_points)
    s = pd.to_numeric(pd.Series(scores), errors="coerce")
    out = pd.Series(SDI_MISSING, index=s.index, dtype=object)
    known = s.notna()
    out[known] = np.array(SDI_LABELS, dtype=object)[np.searchsorted(cuts, s[known].to_numpy(float), side="right")]
    return out


def _read_table(source: Any, aliases: dict[str, tuple[str, ...]], what: str) -> pd.DataFrame:
    df = source.copy() if isinstance(source, pd.DataFrame) else pd.read_csv(Path(source), dtype=str)
    lower = {c.lower(): c for c in df.columns}
    out = {}
    for target, names in aliases.items():
        hit = next((lower[n] for n in names if n in lower), None)
        if hit is None:
            raise ValueError(f"{what} needs a column named one of {list(names)}; found {list(df.columns)}.")
        out[target] = df[hit]
    return pd.DataFrame(out)


def _zip5(s: pd.Series) -> pd.Series:
    return s.astype("string").str.extract(r"(\d{5})", expand=False)


def _numeric(values: pd.Series, what: str) -> pd.Series:
    """``pd.to_numeric(errors="coerce")`` that says so when it turns given values into NaN (a decimal comma, "N/A" ...)."""
    out = pd.to_numeric(values, errors="coerce")
    given = values.notna() & values.astype("string").str.strip().ne("")
    lost = float((given & out.isna()).sum() / max(int(given.sum()), 1))
    if lost > 0.01:
        import warnings

        warnings.warn(f"{what}: {lost:.1%} of the values given are not numbers and are read as missing.", UserWarning, stacklevel=3)
    return out


def read_ruca_crosswalk(source: Any) -> pd.DataFrame:
    """USDA ZIP -> RUCA crosswalk (CSV path or DataFrame) as ``zip5, ruca_code``; first row wins on duplicate ZIPs."""
    df = _read_table(source, {"zip5": ("zipcode", "zip", "zip5", "zip_code"),
                              "ruca_code": ("ruca_code", "ruca", "ruca1", "primary_ruca")}, "RUCA crosswalk")
    df["zip5"] = _zip5(df["zip5"].astype("string").str.strip().str.zfill(5))
    df["ruca_code"] = _numeric(df["ruca_code"], "RUCA crosswalk ruca_code")
    return df.dropna(subset=["zip5"]).drop_duplicates("zip5").reset_index(drop=True)


def read_sdi_table(source: Any) -> pd.DataFrame:
    """Robert Graham Center ZCTA SDI table (CSV path or DataFrame) as ``zip5, sdi_score``."""
    df = _read_table(source, {"zip5": ("zcta5_fips", "zcta5", "zcta", "zip", "zip5"),
                              "sdi_score": ("sdi_score", "sdi")}, "SDI table")
    df["zip5"] = _zip5(df["zip5"].astype("string").str.strip().str.zfill(5))
    df["sdi_score"] = _numeric(df["sdi_score"], "SDI table sdi_score")
    return df.dropna(subset=["zip5"]).drop_duplicates("zip5").reset_index(drop=True)


def _has_table(con, name: str) -> bool:
    return bool(fetchone(con.execute("SELECT count(*) FROM information_schema.tables WHERE table_schema = current_schema() "
                            "AND table_name = ?", [name]))[0])


_ADDRESS_COLUMNS = ("person_id", "zip5", "address_start", "address_end", "preferred")
PERSON_LOCATION = "person.location_id"


def find_address_tables(con) -> list[dict[str, Any]]:
    """Tables and views in the current schema whose name contains ``address``: ``table``, ``missing_columns`` (of
    ``person_id, zip5, address_start, address_end, preferred``) and ``rows`` (None when columns are missing)."""
    names = [r[0] for r in con.execute(
        "SELECT DISTINCT table_name FROM information_schema.tables WHERE table_catalog = current_database() "
        "AND table_schema = current_schema() AND lower(table_name) LIKE '%address%' ORDER BY 1").fetchall()]
    out = []
    for t in names:
        if not t.replace("_", "").isalnum():
            continue
        cols = {r[0].lower() for r in con.execute(f'DESCRIBE "{t}"').fetchall()}
        missing = [c for c in _ADDRESS_COLUMNS if c not in cols]
        rows = None if missing else int(fetchone(con.execute(f'SELECT count(*) FROM "{t}"'))[0])
        out.append({"table": t, "missing_columns": missing, "rows": rows})
    return out


def _describe_candidates(cands: Sequence[dict[str, Any]]) -> str:
    if not cands:
        return "no table or view with 'address' in its name"
    parts = []
    for c in cands:
        if c["missing_columns"]:
            parts.append(f"{c['table']} (lacks {', '.join(c['missing_columns'])})")
        else:
            parts.append(f"{c['table']} ({'empty' if not c['rows'] else 'usable'})")
    return "; ".join(parts)


def _location_has_zip(con) -> bool:
    if not (_has_table(con, "person") and _has_table(con, "location")):
        return False
    try:
        return fetchone(con.execute("SELECT 1 FROM person p JOIN location l ON l.location_id = p.location_id "
                           f"WHERE {zip5_sql('l.zip')} IS NOT NULL LIMIT 1")) is not None
    except duckdb.Error:
        return False


def resolve_address_table(con, address_table: str | None = "auto") -> str | None:
    """The dated address table to use, or None for ``person.location_id``. Raises ``ValueError`` instead of guessing.

    ``"auto"`` looks at every table or view whose name contains ``address`` and has the columns ``person_id, zip5,
    address_start, address_end, preferred`` (``person_address_history`` from :func:`omop_etl.build_omop_cdm.load_location`,
    or a study's own table such as ``<study>_address_history``). Exactly one non-empty table: it is used. More than one: an
    error naming them (pass ``address_table=``). None: ``person.location_id`` when some person has a ZIP there, else an error
    naming what was looked at, because every stay would get no ZIP and SDI / RUCA would be silently missing. A name given
    explicitly must exist and have those columns. ``None`` always means ``person.location_id``.
    """
    if address_table is None:
        return None
    if address_table != "auto":
        if not str(address_table).replace("_", "").isalnum():
            raise ValueError(f"invalid address table name {address_table!r}.")
        if not _has_table(con, address_table):
            raise ValueError(f"address table {address_table!r} does not exist in this database. Tables with 'address' in "
                             f"their name: {_describe_candidates(find_address_tables(con))}.")
        cols = {r[0].lower() for r in con.execute(f"DESCRIBE {address_table}").fetchall()}
        missing = [c for c in _ADDRESS_COLUMNS if c not in cols]
        if missing:
            raise ValueError(f"address table {address_table!r} lacks column(s) {missing}; it needs {list(_ADDRESS_COLUMNS)}.")
        return address_table
    cands = find_address_tables(con)
    usable = [c["table"] for c in cands if not c["missing_columns"] and c["rows"]]
    if len(usable) == 1:
        return usable[0]
    if len(usable) > 1:
        raise ValueError(f"address_table='auto' found more than one dated address table ({', '.join(usable)}); pass "
                         "address_table= (--address-table) the one the study uses.")
    if _location_has_zip(con):
        return None
    raise ValueError("address_table='auto' found no dated address table and person.location_id holds no ZIP, so every stay "
                     f"would have no SDI / RUCA. Looked at: {_describe_candidates(cands)}. Pass address_table= (--address-table) "
                     "the table that holds person_id, zip5, address_start, address_end, preferred, or address_table=None "
                     "(--address-table person_location) to accept no geography.")


UNDATED = ("last", "first")
TIE_BREAKS = ("deterministic", "highest_zip", "ambiguous_missing", "arbitrary", "first_listed")


def _index_addresses(con, stays_sql: str, address_table: str | None, tie_break: str = "deterministic", undated: str = "last") -> pd.DataFrame:
    """One address row per stay, selected by the reference rule. ``stays_sql`` yields (person_id, stay_id, admit_date).

    Addresses that tie on every rule key (two periods sharing a boundary date, neither preferred) are resolved by ``tie_break``:
    ``deterministic`` the later start, then the lowest ZIP; ``highest_zip`` the later start, then the highest ZIP;
    ``ambiguous_missing`` no ZIP at all (rule ``ambiguous``) when the tied addresses have different ZIPs; ``arbitrary`` whichever the
    engine returns first (what a pipeline without a final key does: not reproducible run to run); ``first_listed`` the address stored first in the
    address table (its ``location_id``, else its row order): what a pandas pipeline gets from a stable sort of the merged
    addresses, so it reproduces such a pipeline exactly and, unlike ``arbitrary``, the same way on every run."""
    if tie_break not in TIE_BREAKS:
        raise ValueError(f"tie_break must be one of {TIE_BREAKS}.")
    if undated not in UNDATED:
        raise ValueError(f"undated must be one of {UNDATED}.")
    if address_table is None:
        return con.execute(f"""
            SELECT person_id, stay_id, zip5, CASE WHEN zip5 IS NULL THEN 'no_zip' ELSE 'person_location' END AS rule
            FROM (
                SELECT s.person_id, s.stay_id, {zip5_sql('l.zip')} AS zip5
                FROM ({stays_sql}) s
                LEFT JOIN person p ON p.person_id = s.person_id
                LEFT JOIN location l ON l.location_id = p.location_id
            )
        """).df()
    cols = {r[0] for r in con.execute(f"DESCRIBE {address_table}").fetchall()}
    listed = "a.location_id" if "location_id" in cols else "a.rowid"
    undated_dist = 1000000 if undated == "last" else -1000000
    keys = f"""nozip,
                     CASE rule0 WHEN 'in_effect' THEN 0 WHEN 'latest_before' THEN 1 ELSE 2 END,
                     CASE WHEN upper(coalesce(preferred, '')) = 'Y' THEN 0 ELSE 1 END,
                     CASE WHEN rule0 = 'earliest_after' THEN date_diff('day', admit_date, st)
                          ELSE coalesce(date_diff('day', st, admit_date), {undated_dist}) END,
                     st DESC NULLS LAST"""
    head = f"""
        WITH m AS (
            SELECT s.person_id, s.stay_id, s.admit_date, {zip5_sql('a.zip5')} AS zip5, {listed} AS listed, a.address_start AS st, a.address_end AS en, a.preferred,
                   ({zip5_sql('a.zip5')} IS NULL) AS nozip,
                   (a.address_start IS NULL OR a.address_start <= s.admit_date) AS started,
                   (a.address_end IS NULL OR a.address_end >= s.admit_date) AS ongoing
            FROM ({stays_sql}) s LEFT JOIN {address_table} a ON a.person_id = s.person_id
        ), r AS (
            SELECT *, CASE WHEN started AND ongoing THEN 'in_effect' WHEN started THEN 'latest_before'
                           ELSE 'earliest_after' END AS rule0 FROM m
        )"""
    if tie_break == "ambiguous_missing":
        return con.execute(head + f""", k AS (SELECT *, RANK() OVER (PARTITION BY stay_id ORDER BY {keys}) AS rk FROM r)
        SELECT person_id, stay_id,
               CASE WHEN count(DISTINCT zip5) > 1 THEN NULL ELSE min(zip5) END AS zip5,
               CASE WHEN count(DISTINCT zip5) > 1 THEN 'ambiguous' WHEN min(zip5) IS NULL THEN 'no_zip' ELSE min(rule0) END AS rule
        FROM k WHERE rk = 1 GROUP BY person_id, stay_id
        """).df()
    final = {"deterministic": ", zip5", "highest_zip": ", zip5 DESC", "arbitrary": "", "first_listed": ", listed"}[tie_break]
    return con.execute(head + f"""
        SELECT person_id, stay_id, zip5, CASE WHEN zip5 IS NULL THEN 'no_zip' ELSE rule0 END AS rule
        FROM r
        QUALIFY ROW_NUMBER() OVER (PARTITION BY stay_id ORDER BY {keys}{final}) = 1
    """).df()


def derive_geography_features(
    con: duckdb.DuckDBPyConnection,
    ruca_crosswalk: Any,
    sdi_table: Any,
    sdi_cut_points: Sequence[float] | None = None,
    *,
    stays: pd.DataFrame | None = None,
    address_table: str | None = "auto",
    tie_break: str = "deterministic",
    undated: str = "last",
    fit_cut_points: bool = False,
    code_99_missing: bool = True,
) -> pd.DataFrame:
    """RUCA category and SDI quintile for each index stay.

    ``stays`` is a DataFrame with ``person_id`` and ``admit_date`` (plus an optional unique ``stay_id``, else its row
    index is used); the default is every inpatient/ED-inpatient visit (concepts 9201, 262) in ``visit_occurrence``,
    with ``stay_id = visit_occurrence_id``. ``address_table='auto'`` uses the one non-empty dated address table it finds
    (:func:`resolve_address_table`: ``person_address_history`` or a study's own ``*address*`` table with the same columns), else
    ``person.location_id`` when it holds ZIPs, and raises otherwise; pass a table name to force one, or ``None`` for the person's
    location. ``result.attrs["address_table"]`` names the source used.
    ``undated`` ranks an address with no start date among those in effect at admission: ``"last"`` (default; a dated address wins,
    the nearest start first) or ``"first"`` (an undated address wins, which is what the study's pandas pipeline does through an
    operator-precedence quirk and what the delivered 2026-11-11 geography reflects).
    ``tie_break`` decides between addresses that tie on every rule key: ``"deterministic"`` (default: later start, lowest ZIP),
    ``"highest_zip"``, ``"ambiguous_missing"`` (no ZIP, rule ``ambiguous``, when the tied ZIPs differ) or ``"arbitrary"`` (engine
    order, not reproducible).

    Returns ``person_id, stay_id, zip5, rule, ruca_code, ruca_category, sdi_score, sdi_quintile``. ``rule`` records how the
    address was chosen (``in_effect``, ``latest_before``, ``earliest_after``, ``person_location``, ``no_zip``).
    """
    if sdi_cut_points is None and not fit_cut_points:
        raise ValueError(
            "sdi_cut_points is required: SDI quintiles must use the training cohort's fixed cut points, not quantiles of the "
            "local population. Pass fit_cut_points=True only when building the training reference.")
    cuts = validate_sdi_cut_points(sdi_cut_points) if sdi_cut_points is not None else None
    ruca, sdi = read_ruca_crosswalk(ruca_crosswalk), read_sdi_table(sdi_table)

    if stays is None:
        stays_df = con.execute("SELECT person_id, visit_occurrence_id AS stay_id, visit_start_date AS admit_date "
                               "FROM visit_occurrence WHERE visit_concept_id IN (9201, 262)").df()
    else:
        stays_df = stays.copy()
        if "stay_id" not in stays_df:
            stays_df["stay_id"] = np.arange(len(stays_df))
        missing = {"person_id", "admit_date"} - set(stays_df.columns)
        if missing:
            raise ValueError(f"stays is missing column(s) {sorted(missing)}.")
        if stays_df["stay_id"].duplicated().any():
            raise ValueError("stays.stay_id must be unique.")
        stays_df = stays_df[["person_id", "stay_id", "admit_date"]]
        stays_df["admit_date"] = pd.to_datetime(stays_df["admit_date"])
    con.register("_geo_stays", stays_df)
    try:
        table = resolve_address_table(con, address_table)
        picked = _index_addresses(con, "SELECT person_id, stay_id, CAST(admit_date AS DATE) AS admit_date FROM _geo_stays", table, tie_break, undated)
    finally:
        con.unregister("_geo_stays")

    g = picked.merge(ruca, on="zip5", how="left").merge(sdi, on="zip5", how="left")
    g = g.merge(stays_df[["stay_id", "admit_date"]], on="stay_id", how="left")
    g["ruca_category"] = g["ruca_code"].map(lambda c: ruca_category(c, code_99_missing=code_99_missing))
    if cuts is None:
        cuts = fit_sdi_cut_points(g["sdi_score"])
    g["sdi_quintile"] = assign_sdi_quintile(g["sdi_score"], cuts).to_numpy()
    g = g[["person_id", "stay_id", "zip5", "rule", "ruca_code", "ruca_category", "sdi_score", "sdi_quintile", "admit_date"]]
    g.attrs["sdi_cut_points"] = cuts
    g.attrs["address_table"] = table or PERSON_LOCATION
    return g


# Area-level values stored as MEASUREMENT rows so OHDSI tools (FeatureExtraction, PatientLevelPrediction, ATLAS) see them
# as ordinary covariates. Local concept ids (>= 2,000,000,000 is the OMOP convention for site-defined concepts).
GEOGRAPHY_CONCEPT_IDS = {"sdi_score": 2000100001, "sdi_quintile": 2000100002, "ruca_code": 2000100003}
_GEOGRAPHY_CONCEPT_NAMES = {
    "sdi_score": "Social Deprivation Index score of the residence ZIP at admission",
    "sdi_quintile": "Social Deprivation Index quintile (1 least to 5 most deprived) of the residence ZIP at admission",
    "ruca_code": "Rural-Urban Commuting Area primary code of the residence ZIP at admission",
}


def write_geography_measurements(
    con: duckdb.DuckDBPyConnection,
    geography: pd.DataFrame,
    *,
    concept_ids: dict[str, int] | None = None,
    visit_ids: bool = True,
    register_concepts: bool = True,
    type_concept_id: int = DERIVED_VALUE_TYPE_CONCEPT_ID,
) -> int:
    """Writes the derived area-level values as ``measurement`` rows (the result of :func:`derive_geography_features`).

    One row per stay and value, dated the admission date: SDI score and RUCA code as they are, SDI quintile as 1-5 (from
    the fixed cut points). Missing values write no row. Re-running replaces the rows of the same concepts for the same
    persons. ``visit_ids=True`` links each row to ``visit_occurrence_id = stay_id`` (right when the stays are
    ``visit_occurrence`` rows, the default of :func:`derive_geography_features`). ``register_concepts`` adds the three local
    concepts to ``concept`` (Measurement domain) when that table exists, so covariate names resolve. ``unit_concept_id`` is 0
    (the values have no unit): FeatureExtraction joins measurement covariates on the unit and skips rows where it is NULL.
    Returns the rows written.

    FeatureExtraction then reads them with ``createCovariateSettings(useMeasurementValueLongTerm = TRUE,
    includedCovariateConceptIds = c(2000100001, 2000100002, 2000100003))``.
    """
    ids = {**GEOGRAPHY_CONCEPT_IDS, **(concept_ids or {})}
    need = {"person_id", "stay_id", "admit_date", "sdi_score", "sdi_quintile", "ruca_code"}
    if need - set(geography.columns):
        raise ValueError(f"geography is missing column(s) {sorted(need - set(geography.columns))}; pass the result of derive_geography_features().")
    g = geography.copy()
    quint = {label: i + 1 for i, label in enumerate(SDI_LABELS)}
    g["sdi_quintile_n"] = g["sdi_quintile"].map(quint)
    g["ruca_primary"] = np.floor(pd.to_numeric(g["ruca_code"], errors="coerce"))        # secondary digits (4.2) are not part of the primary code
    parts = []
    for col, key in (("sdi_score", "sdi_score"), ("sdi_quintile_n", "sdi_quintile"), ("ruca_primary", "ruca_code")):
        p = g[["person_id", "stay_id", "admit_date", col]].rename(columns={col: "value", "admit_date": "date", "stay_id": "visit_occurrence_id"})
        p["feature"] = key
        parts.append(p)
    return write_custom_covariates(con, pd.concat(parts, ignore_index=True),
                                   {k: (int(ids[k]), _GEOGRAPHY_CONCEPT_NAMES[k]) for k in ids},
                                   source="omop_etl.geography", visit_ids=visit_ids,
                                   register_concepts=register_concepts, type_concept_id=type_concept_id)
