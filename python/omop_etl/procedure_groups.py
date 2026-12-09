"""In-stay procedure groups for the deep-model / champion-challenger track (not the shallow-models paper).

Test E20 (2026-12-09) took every ``procedure_occurrence`` row of each index stay, rolled its standard concept up the vocabulary's
own hierarchy and kept the groups that cover 1% to 60% of the stays admitted before the temporal cut-off. On the frozen hold-out,
the groups lifted early-stopped XGBoost from 0.720 to 0.725 AUROC on top of the encounter fields (paired 95% CI +0.003 to +0.007;
LightGBM +0.004). This module builds that table:

* :func:`stay_procedures` - one row per (stay, procedure concept, date): a procedure counts when it carries the stay's
  ``visit_occurrence_id``, or the stay's person and a date within the stay.
* :func:`fit_procedure_groups` - the groups, chosen on the training stays only: ancestors of each standard procedure concept in
  ``concept_ancestor`` from the same vocabulary (standard or classification, 1 or 2 levels up; ``concept_relationship`` 'Is a' when
  the vocabulary has no such rows), kept when they cover ``min_share`` to ``max_share`` of the training stays, with near-duplicates
  (Jaccard of their stay sets >= ``max_jaccard``) dropped in favour of the more general one. Each group is labelled ``lab_order``
  when its own concept, or at least half of its member rows, are in the ``Measurement`` domain, else ``intervention``.
* :func:`encode_procedure_groups` - ``proc_n`` (distinct concept-days), ``proc_rows`` (``procedure_occurrence`` rows), ``proc_n_distinct``, ``proc_any``, ``proc_days_last_to_discharge`` and one 0/1
  ``proc_grp_<concept_id>`` flag per group, for any stays, with the fitted groups (so a new site gets the same columns).
* :func:`extract_site_procedure_groups` - all of the above for every site of a run's private folder (site databases opened
  read-only); ``save`` / ``load`` handle the row-level table (keep it private).

No code list is written by hand: the groups come from the vocabulary and the training stays.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np
import pandas as pd

__all__ = ["stay_procedures", "fit_procedure_groups", "encode_procedure_groups", "extract_site_procedure_groups",
           "save_procedure_groups", "load_procedure_groups", "PROCEDURE_CLASSES", "ProcedureGroupsError"]

#: Group classes; ``classes=`` of :func:`encode_procedure_groups` / :func:`extract_site_procedure_groups` takes a subset.
PROCEDURE_CLASSES = ("lab_order", "intervention")
_KEYS = ["site_source", "visit_occurrence_id"]
_COUNTS = ["proc_n", "proc_rows", "proc_n_distinct", "proc_any", "proc_days_last_to_discharge"]


class ProcedureGroupsError(RuntimeError):
    """Missing tables or columns, or groups that do not match the stays."""


def _tables(con) -> set[str]:
    return {r[0].lower() for r in con.execute("SELECT table_name FROM duckdb_tables() UNION SELECT view_name FROM duckdb_views()").fetchall()}


def stay_procedures(con, stays: pd.DataFrame) -> pd.DataFrame:
    """``[visit_occurrence_id, concept_id, procedure_date, visit_end_date, n_rows]`` for the procedures of ``stays``
    (``visit_occurrence_id``) in ``con`` (a connection with ``visit_occurrence`` and ``procedure_occurrence``): one row per stay,
    concept and date, ``n_rows`` counting the distinct ``procedure_occurrence`` rows behind it. Rows without a standard concept keep
    ``concept_id`` 0 (they count in ``proc_n`` / ``proc_rows`` only)."""
    if not {"visit_occurrence", "procedure_occurrence"} <= _tables(con):
        raise ProcedureGroupsError("the database needs visit_occurrence and procedure_occurrence.")
    con.register("_pg_stays", pd.DataFrame({"vid": stays["visit_occurrence_id"].astype("int64").to_numpy()}))
    try:
        return con.execute("""
            WITH v AS (SELECT v.visit_occurrence_id AS vid, v.person_id AS pid, v.visit_start_date AS vsd, v.visit_end_date AS ved
                       FROM visit_occurrence v JOIN _pg_stays s ON s.vid = v.visit_occurrence_id),
                 p AS (SELECT v.vid, coalesce(p.procedure_concept_id, 0) AS concept_id, p.procedure_date, v.ved,
                              p.procedure_occurrence_id AS poid
                       FROM procedure_occurrence p JOIN v ON p.visit_occurrence_id = v.vid
                       UNION ALL
                       SELECT v.vid, coalesce(p.procedure_concept_id, 0), p.procedure_date, v.ved, p.procedure_occurrence_id
                       FROM procedure_occurrence p JOIN v ON p.person_id = v.pid AND p.procedure_date BETWEEN v.vsd AND v.ved
                       WHERE p.visit_occurrence_id IS NULL OR p.visit_occurrence_id <> v.vid)
            SELECT vid AS visit_occurrence_id, CAST(concept_id AS BIGINT) AS concept_id, procedure_date, ved AS visit_end_date,
                   count(DISTINCT poid) AS n_rows
            FROM p GROUP BY 1, 2, 3, 4
            """).df()
    finally:
        con.unregister("_pg_stays")


def _ancestors(con, concept_ids: Sequence[int], levels: tuple[int, int]) -> pd.DataFrame:
    """``[concept_id, group_id]``: ancestors in the same vocabulary, standard or classification, ``levels`` up; 'Is a' walk for
    concepts whose vocabulary has no such ``concept_ancestor`` rows."""
    have = _tables(con)
    if "concept" not in have:
        raise ProcedureGroupsError("the database (or its vocabulary) needs the concept table.")
    ids = pd.DataFrame({"cid": pd.Series(sorted({int(c) for c in concept_ids if int(c) > 0}), dtype="int64")})
    if ids.empty:
        return pd.DataFrame({"concept_id": pd.Series(dtype="int64"), "group_id": pd.Series(dtype="int64"), "lvl": pd.Series(dtype="int64")})
    lo, hi = levels
    con.register("_pg_ids", ids)
    try:
        parts = []
        if "concept_ancestor" in have:
            parts.append(con.execute(f"""SELECT ca.descendant_concept_id AS concept_id, ca.ancestor_concept_id AS group_id,
                    ca.max_levels_of_separation AS lvl
                FROM concept_ancestor ca JOIN _pg_ids i ON i.cid = ca.descendant_concept_id
                JOIN concept d ON d.concept_id = ca.descendant_concept_id
                JOIN concept a ON a.concept_id = ca.ancestor_concept_id AND a.vocabulary_id = d.vocabulary_id AND a.standard_concept IN ('S', 'C')
                WHERE ca.max_levels_of_separation BETWEEN {lo} AND {hi}""").df())
        done = set(parts[0]["concept_id"]) if parts else set()
        if "concept_relationship" in have:
            rest = ids[~ids["cid"].isin(done)]
            if len(rest):
                con.register("_pg_rest", rest)
                try:
                    parts.append(con.execute(f"""WITH RECURSIVE up(start, cid, depth) AS (
                            SELECT cid, cid, 0 FROM _pg_rest
                            UNION ALL
                            SELECT u.start, r.concept_id_2, u.depth + 1 FROM up u
                            JOIN concept_relationship r ON r.concept_id_1 = u.cid AND r.relationship_id = 'Is a' AND r.invalid_reason IS NULL
                                 AND r.concept_id_2 <> u.cid
                            WHERE u.depth < {hi})
                        SELECT u.start AS concept_id, u.cid AS group_id, max(u.depth) AS lvl FROM up u
                        JOIN concept d ON d.concept_id = u.start
                        JOIN concept a ON a.concept_id = u.cid AND a.vocabulary_id = d.vocabulary_id AND a.standard_concept IN ('S', 'C')
                        WHERE u.depth BETWEEN {lo} AND {hi} GROUP BY 1, 2""").df())
                finally:
                    con.unregister("_pg_rest")
    finally:
        con.unregister("_pg_ids")
    if not parts:
        return pd.DataFrame({"concept_id": pd.Series(dtype="int64"), "group_id": pd.Series(dtype="int64"), "lvl": pd.Series(dtype="int64")})
    out = pd.concat(parts, ignore_index=True).groupby(["concept_id", "group_id"], as_index=False)["lvl"].max()
    return out.astype({"concept_id": "int64", "group_id": "int64", "lvl": "int64"})


def fit_procedure_groups(con, procedures: pd.DataFrame, train_stays: Sequence[int], *, min_share: float = 0.01, max_share: float = 0.60,
                         max_jaccard: float = 0.95, levels: tuple[int, int] = (1, 2)) -> dict[str, Any]:
    """The groups, chosen on ``train_stays`` (visit ids, e.g. the stays admitted before the temporal cut-off) of ``procedures``
    (:func:`stay_procedures`). ``con`` gives the vocabulary. Returns ``{"groups": [{"group_id", "name", "vocabulary_id", "class",
    "train_share"}, ...], "members": {concept_id: [group_id, ...]}, "settings": {...}, "n_train": int}`` (JSON-ready; no counts
    per site)."""
    train = pd.Index(pd.Series(list(train_stays), dtype="int64").unique())
    if not len(train):
        raise ProcedureGroupsError("no training stays.")
    prc = procedures[procedures["visit_occurrence_id"].isin(train) & (procedures["concept_id"] > 0)]
    anc = _ancestors(con, prc["concept_id"].unique().tolist(), levels)
    hits = prc[["visit_occurrence_id", "concept_id"]].drop_duplicates().merge(anc, on="concept_id")
    stay_grp = hits[["visit_occurrence_id", "group_id"]].drop_duplicates()
    share = stay_grp.groupby("group_id").size() / len(train)
    cand = share[(share >= min_share) & (share <= max_share)]
    # near-duplicates: keep the more general group: larger share first, then the one further above its members, then by id
    lvl = anc.groupby("group_id")["lvl"].max()
    cand = (pd.DataFrame({"share": cand, "lvl": lvl.reindex(cand.index).fillna(0)}).rename_axis("group_id").reset_index()
            .sort_values(["share", "lvl", "group_id"], ascending=[False, False, True], kind="mergesort").set_index("group_id")["share"])
    # pairwise overlaps of the candidates' stay sets in one sparse product (E23: a set loop took about 3 minutes for 500 groups)
    from scipy import sparse

    sg = stay_grp[stay_grp["group_id"].isin(cand.index)]
    col = pd.Series(np.arange(len(cand)), index=cand.index)
    row = pd.Series(np.arange(len(train)), index=train)
    m = sparse.csc_matrix((np.ones(len(sg), dtype=np.float32), (row.reindex(sg["visit_occurrence_id"]).to_numpy(),
                                                                col.reindex(sg["group_id"]).to_numpy())), shape=(len(train), len(cand)))
    inter = (m.T @ m).toarray()
    size = np.diag(inter).copy()
    kept_idx: list[int] = []
    for j in range(len(cand)):
        if kept_idx:
            k_ = np.asarray(kept_idx)
            jac = inter[j, k_] / (size[j] + size[k_] - inter[j, k_])
            if (jac >= max_jaccard).any():
                continue
        kept_idx.append(j)
    kept = [int(cand.index[j]) for j in kept_idx]
    info = con.execute(f"SELECT concept_id, concept_name, vocabulary_id, domain_id FROM concept WHERE concept_id IN ({', '.join(map(str, kept)) or 'NULL'})"
                       ).df().set_index("concept_id") if kept else pd.DataFrame(columns=["concept_name", "vocabulary_id", "domain_id"])
    # class from the vocabulary's own domain: the group concept's domain, else the domain of most of its member rows
    rows = prc.merge(anc[anc["group_id"].isin(kept)], on="concept_id")
    if len(rows):
        dom = con.execute(f"SELECT concept_id, domain_id FROM concept WHERE concept_id IN ({', '.join(map(str, rows['concept_id'].unique()))})"
                          ).df().set_index("concept_id")["domain_id"]
        rows = rows.assign(meas=rows["concept_id"].map(dom).eq("Measurement"))
        meas_share = rows.groupby("group_id")["meas"].mean()
    else:
        meas_share = pd.Series(dtype=float)
    groups = []
    for g in kept:
        own = info["domain_id"].get(g) if g in info.index else None
        cls = "lab_order" if own == "Measurement" or float(meas_share.get(g, 0.0)) >= 0.5 else "intervention"
        groups.append({"group_id": g, "name": str(info["concept_name"].get(g, "")) if g in info.index else "",
                       "vocabulary_id": str(info["vocabulary_id"].get(g, "")) if g in info.index else "", "class": cls,
                       "train_share": round(float(cand[g]), 4)})
    members = anc[anc["group_id"].isin(kept)].groupby("concept_id")["group_id"].apply(lambda s: sorted(int(x) for x in s)).to_dict()
    return {"groups": groups, "members": {int(k): v for k, v in members.items()},
            "settings": {"min_share": min_share, "max_share": max_share, "max_jaccard": max_jaccard, "levels": list(levels)},
            "n_train": int(len(train))}


def encode_procedure_groups(procedures: pd.DataFrame, stays: pd.DataFrame, spec: Mapping[str, Any], *,
                            classes: Sequence[str] = PROCEDURE_CLASSES) -> pd.DataFrame:
    """One row per stay of ``stays`` (``visit_occurrence_id``; order kept): the counts over the procedures of ``classes`` and a
    ``proc_grp_<id>`` flag for each fitted group of ``classes``. With both classes the counts cover every procedure row (rows without a
    standard concept included); with one class only the rows in a group of that class."""
    bad = set(classes) - set(PROCEDURE_CLASSES)
    if bad or not classes:
        raise ProcedureGroupsError(f"classes must be a non-empty subset of {PROCEDURE_CLASSES}.")
    groups = [g for g in spec["groups"] if g["class"] in classes]
    gids = [int(g["group_id"]) for g in groups]
    members = {int(k): [int(x) for x in v if int(x) in set(gids)] for k, v in spec["members"].items()}
    vid = stays["visit_occurrence_id"].astype("int64").to_numpy()
    prc = procedures[procedures["visit_occurrence_id"].isin(vid)]
    if set(classes) != set(PROCEDURE_CLASSES):
        prc = prc[prc["concept_id"].map(lambda c: bool(members.get(int(c)))).astype(bool)]
    out = pd.DataFrame({"visit_occurrence_id": vid})
    g = prc.groupby("visit_occurrence_id")
    n = g.size()
    nd = prc[prc["concept_id"] > 0].groupby("visit_occurrence_id")["concept_id"].nunique()
    last = g["procedure_date"].max()
    end = g["visit_end_date"].max()
    out["proc_n"] = out["visit_occurrence_id"].map(n).fillna(0).astype(float)
    rows = g["n_rows"].sum() if "n_rows" in prc.columns else n
    out["proc_rows"] = out["visit_occurrence_id"].map(rows).fillna(0).astype(float)
    out["proc_n_distinct"] = out["visit_occurrence_id"].map(nd).fillna(0).astype(float)
    out["proc_any"] = (out["proc_n"] > 0).astype(float)
    days = (pd.to_datetime(end) - pd.to_datetime(last)).dt.days
    out["proc_days_last_to_discharge"] = out["visit_occurrence_id"].map(days).astype(float)
    pairs = [(v, gid) for v, c in prc[["visit_occurrence_id", "concept_id"]].drop_duplicates().itertuples(index=False)
             for gid in members.get(int(c), ())]
    flags = np.zeros((len(out), len(gids)), dtype=np.float32)
    if pairs and gids:
        row = pd.Series(np.arange(len(out)), index=out["visit_occurrence_id"])
        col = {g_: i for i, g_ in enumerate(gids)}
        pv = pd.DataFrame(pairs, columns=["v", "g"]).drop_duplicates()
        r = row.reindex(pv["v"]).to_numpy()
        ok = ~np.isnan(r.astype(float))
        flags[r[ok].astype(int), pv["g"].map(col).to_numpy()[ok]] = 1.0
    out = pd.concat([out, pd.DataFrame(flags, columns=[f"proc_grp_{g_}" for g_ in gids])], axis=1)
    return out


def extract_site_procedure_groups(db_dir: str | os.PathLike, private_dir: str | os.PathLike, sites: Sequence[str], *, cutoff: str,
                                  classes: Sequence[str] = PROCEDURE_CLASSES, min_share: float = 0.01, max_share: float = 0.60,
                                  max_jaccard: float = 0.95, limit: int | None = None, features_pattern: str = "features_{site}.parquet",
                                  db_pattern: str = "omop_{site}.duckdb", vocabulary_db: str | os.PathLike | None = "auto",
                                  progress=None) -> dict[str, Any]:
    """Procedure-group features for every stay of ``private_dir/features_<site>.parquet``, keyed by ``site_source`` and
    ``visit_occurrence_id``. Site databases are attached read-only. Groups are fitted on the pooled stays admitted before ``cutoff``
    (``YYYY-MM-DD``; the temporal hold-out's cut-off, so held-out stays never choose a group). Returns ``{"table", "spec", "summary"}``
    (summary: pooled shares only)."""
    import time

    import duckdb

    from omop_etl.paths import sql_path_literal

    t0, cut = time.time(), pd.Timestamp(cutoff)
    con = duckdb.connect()
    longs, stays_all, vocab_ready = [], [], False
    try:
        for k, site in enumerate(sites, 1):
            f = Path(private_dir) / features_pattern.format(site=site)
            if not f.is_file():
                raise ProcedureGroupsError(f"{f.name} not found in the private folder.")
            feat = pd.read_parquet(f, columns=["site_source", "visit_occurrence_id"])
            if limit:
                feat = feat.head(int(limit))
            db = Path(db_dir) / db_pattern.format(site=site)
            con.execute(f"ATTACH {sql_path_literal(str(db))} AS s{k} (READ_ONLY)")
            src = {r[0].lower() for r in con.execute(
                f"SELECT table_name FROM duckdb_tables() WHERE database_name = 's{k}' UNION SELECT view_name FROM duckdb_views() WHERE database_name = 's{k}'").fetchall()}
            if not vocab_ready:
                vdb = vocabulary_db
                if vdb == "auto":
                    cand = db.with_name("central_vocabulary.duckdb")
                    vdb = cand if cand.is_file() else None
                if vdb is not None:
                    con.execute(f"ATTACH {sql_path_literal(str(vdb))} AS vocab (READ_ONLY)")
                for v in ("concept", "concept_relationship", "concept_ancestor"):
                    if vdb is not None:
                        con.execute(f"CREATE VIEW {v} AS SELECT * FROM vocab.main.{v}")
                    elif v in src:
                        con.execute(f"CREATE VIEW {v} AS SELECT * FROM s{k}.main.{v}")
                vocab_ready = True
            for t in ("visit_occurrence", "procedure_occurrence"):
                if t not in src:
                    raise ProcedureGroupsError(f"site {k} of {len(sites)} has no {t} table.")
                con.execute(f"CREATE OR REPLACE TEMP VIEW {t} AS SELECT * FROM s{k}.main.{t}")
            lng = stay_procedures(con, feat)
            con.register("_pg_feat", feat[["visit_occurrence_id"]].astype("int64"))
            vsd = con.execute("SELECT visit_occurrence_id, visit_start_date FROM visit_occurrence WHERE visit_occurrence_id IN "
                              "(SELECT visit_occurrence_id FROM _pg_feat)").df().set_index("visit_occurrence_id")["visit_start_date"]
            con.unregister("_pg_feat")
            st = feat.assign(_site=k, visit_start_date=feat["visit_occurrence_id"].map(vsd))
            # visit ids are unique within a site only: key the long rows by (site position, visit)
            longs.append(lng.assign(_site=k))
            stays_all.append(st)
            if progress:
                progress(f"site {k} of {len(sites)}: procedures read ({time.time() - t0:.0f} s)")
        stays = pd.concat(stays_all, ignore_index=True)
        stays["_row"] = np.arange(len(stays))
        lng = pd.concat(longs, ignore_index=True).merge(stays[["_site", "visit_occurrence_id", "_row"]], on=["_site", "visit_occurrence_id"])
        lng = lng.drop(columns=["visit_occurrence_id", "_site"]).rename(columns={"_row": "visit_occurrence_id"})
        train = stays.loc[pd.to_datetime(stays["visit_start_date"]) < cut, "_row"]
        spec = fit_procedure_groups(con, lng, train, min_share=min_share, max_share=max_share, max_jaccard=max_jaccard)
    finally:
        con.close()
    enc = encode_procedure_groups(lng, stays.rename(columns={"visit_occurrence_id": "_vid", "_row": "visit_occurrence_id"}), spec,
                                  classes=classes)
    table = pd.concat([stays[["site_source"]].astype(str).reset_index(drop=True),
                       stays[["visit_occurrence_id"]].astype("int64").reset_index(drop=True),
                       enc.drop(columns=["visit_occurrence_id"]).reset_index(drop=True)], axis=1)
    spec = {**spec, "cutoff": cutoff, "classes": list(classes)}
    by_class = {c: sum(g["class"] == c for g in spec["groups"]) for c in PROCEDURE_CLASSES}
    summary = {"n_sites": len(sites), "any_procedure_share": round(float(table["proc_any"].mean()), 3), "n_groups": by_class,
               "n_columns": int(table.shape[1] - 2), "seconds": round(time.time() - t0, 1)}
    if progress:
        progress(f"procedure groups fitted: {by_class}; {summary['n_columns']} columns ({summary['seconds']:.0f} s)")
    return {"table": table, "spec": spec, "summary": summary}


def save_procedure_groups(out_dir: str | os.PathLike, result: Mapping[str, Any]) -> Path:
    """``procedure_groups.parquet`` (row-level: keep private) and ``procedure_groups.json`` (groups, members, settings, pooled
    shares; no row-level data)."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    result["table"].to_parquet(out / "procedure_groups.parquet", index=False)
    meta = {"spec": result["spec"], "summary": result.get("summary", {})}
    (out / "procedure_groups.json").write_text(json.dumps(meta, indent=1, default=str), encoding="utf-8")
    return out


def load_procedure_groups(path: str | os.PathLike) -> pd.DataFrame:
    """The table written by :func:`save_procedure_groups` (``path`` is its folder or the parquet file)."""
    p = Path(path)
    return pd.read_parquet(p / "procedure_groups.parquet" if p.is_dir() else p)
