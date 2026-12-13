"""LT-04(b): the canonical study cohort (``define_study_cohort``) against the portable SQL / Circe definitions on a site database,
read-only, with every membership difference attributed to a documented rule.

    python scripts/validation/cohort_path_comparison.py --db <omop site.duckdb> --vocab <central_vocabulary.duckdb> \
        --run-json <run>/Study_run.json --out <private>.json
    python scripts/validation/cohort_path_comparison.py --pool <site1>.json <site2>.json ... [--min-cell 11]

Membership is compared per patient over the whole history (no study window, every eligible stay; the portable files have no
window and keep the earliest stay, the canonical cohort a random one, so a stay-level comparison would only show the draw).
The canonical settings are the run's ``cohort_params`` from ``Study_run.json``, with its ``observation_period_cap`` and
``transfer_source_values`` applied as read-time views, exactly as the study run reads the database.

1. Target cohort (CO-07). The canonical cohort is relaxed one documented rule at a time, in this order, towards the portable
   definition (``validation/phenotypes/readmission_study_cohort.md`` section 3): diabetes rule; length of stay; wash-in;
   transfer and "SH" exclusions; age (year difference); follow-up (observation period or a death). At each step the patient
   set is compared with ``inst/cohorts/target_cohort.sql`` and with ``target_cohort.circe.json`` (via
   ``omop_etl.circe_definitions.target_cohort_circe``). The drop in the number of differing patients at a step is the part of
   the difference attributed to that rule (sequential attribution: the order is fixed above, and a step can be negative); what is
   left after the last step is the residual (index date, stay choice and the cases Circe cannot express).
2. Diabetes definition (CO-05). Among the canonical cohort without its diabetes rule, a patient is in the portable diabetes
   cohort when ``diabetes_phenotype.circe.json``'s entry date is on or before one of their index admissions. That set is compared
   with the canonical cohort. The difference is split into: the medication arm (``diabetes_drug_rule`` "names" against
   "atc_a10", the portable rule); HbA1c raw value against the NGSP % scale (review F4: a person who enters the portable cohort
   only through an HbA1c whose raw value is >= 6.5 but whose NGSP % value is not); and the rest (diagnosis arm code lists, HbA1c
   concept lists and the portable cohort's age-at-entry rule).

The per-site JSON holds per-site counts and is PRIVATE. ``--pool`` prints only totals across sites (under ``--min-cell`` as
``<11``). Nothing is written to the database (in-memory views, ``_site_views.open_site``).
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import warnings
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "python"))
sys.path.insert(0, str(HERE))

from _site_views import min_cell, open_site
from omop_etl.circe import execute_circe_cohort
from omop_etl.circe_definitions import (
    _HBA1C,
    diabetes_phenotype_circe,
    target_cohort_circe,
)
from omop_etl.cohort import _hba1c_percent_sql, define_study_cohort
from omop_etl.cohort_sql import run_cohort_sql
from omop_etl.study_run import PROTOCOL_COHORT_PARAMS

# cumulative relaxations from the canonical cohort towards the portable target definition
LADDER: tuple[tuple[str, dict[str, Any]], ...] = (
    ("diabetes rule", {"require_diabetes": False, "exclude_metformin_only_prediabetes_pcos": False}),
    ("length of stay", {"min_los_days": 0}),
    ("wash-in", {"washin_days": None}),
    ("transfer and SH exclusions", {"transfer_discharge_concept_ids": [], "still_in_hospital_status": []}),
    ("age (year difference)", {"age_method": "year_difference"}),
    ("follow-up (observation period or death)", {"followup_evidence": ["observation_period", "death"],
                                                 "readmission_estimand": "population"}),
)
# keys of cohort_params that do not belong to a whole-history, every-stay patient set
_DROP = {"sample_stay_rule", "sampling_rule", "random_state", "random_seed", "materialise", "attrition", "min_admit_date",
         "max_admit_date", "study_window", "table_name", "schema", "persist_keys"}


def _patients(df) -> set[int]:
    col = "subject_id" if "subject_id" in df else "person_id"
    return {int(x) for x in df[col].dropna()}


def canonical(con, params: dict[str, Any]):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return define_study_cohort(con, materialise=False, attrition=False, sample_stay_rule="all", **params)


def _diff(a: set[int], b: set[int]) -> dict[str, int]:
    return {"canonical_only": len(a - b), "portable_only": len(b - a), "both": len(a & b)}


def compare(con, params: dict[str, Any]) -> dict[str, Any]:
    t0 = time.time()
    con.execute("CREATE TABLE main.lt_cohort (cohort_definition_id INTEGER, subject_id BIGINT, cohort_start_date DATE, "
                "cohort_end_date DATE)")
    run_cohort_sql(con, ROOT / "inst" / "cohorts" / "target_cohort.sql", target_cohort_id=1, cdm_database_schema="main",
                   target_database_schema="main", target_cohort_table="lt_cohort", followup_days=int(params.get("followup_days", 30)),
                   min_age=int(params.get("min_age", 18)))
    sql = {int(r[0]) for r in con.execute("SELECT subject_id FROM lt_cohort WHERE cohort_definition_id = 1").fetchall()}
    circe = _patients(execute_circe_cohort(con, target_cohort_circe(min_age=int(params.get("min_age", 18)),
                                                                    followup_days=int(params.get("followup_days", 30))),
                                           target_cohort_id=3, cohort_table="lt_cohort", cdm_schema="main"))
    timings = {"portable": round(time.time() - t0, 1)}

    # 1. target cohort ladder
    steps = []
    p = dict(params)
    cur = canonical(con, p)
    base = cur
    sets = [("canonical", _patients(cur))]
    for name, change in LADDER:
        p = {**p, **change}
        cur = canonical(con, p)
        if name == "diabetes rule":
            no_diab = cur
        sets.append((name, _patients(cur)))
    timings["ladder"] = round(time.time() - t0 - timings["portable"], 1)
    for i, (name, s) in enumerate(sets):
        row = {"step": name, "patients": len(s), "vs_sql": _diff(s, sql), "vs_circe": _diff(s, circe)}
        if i:
            prev = steps[-1]
            for k in ("vs_sql", "vs_circe"):
                before = prev[k]["canonical_only"] + prev[k]["portable_only"]
                after = row[k]["canonical_only"] + row[k]["portable_only"]
                row[k]["attributed"] = before - after
        steps.append(row)

    # 2. diabetes definition
    t1 = time.time()
    canon = _patients(base)
    try:
        atc = _patients(canonical(con, {**params, "diabetes_drug_rule": "atc_a10"}))
        atc_error = None
    except ValueError as exc:  # no usable concept_ancestor for the ATC A10 rule
        atc, atc_error = None, str(exc).splitlines()[0]
    execute_circe_cohort(con, diabetes_phenotype_circe(), target_cohort_id=4, cohort_table="lt_cohort", cdm_schema="main")
    con.register("lt_stays", no_diab[["subject_id", "cohort_start_date"]] if "subject_id" in no_diab
                 else no_diab[["person_id", "cohort_start_date"]].rename(columns={"person_id": "subject_id"}))
    port = {int(r[0]) for r in con.execute(
        "SELECT DISTINCT s.subject_id FROM lt_stays s JOIN lt_cohort d ON d.cohort_definition_id = 4 AND d.subject_id = s.subject_id "
        "AND d.cohort_start_date <= CAST(s.cohort_start_date AS DATE)").fetchall()}
    hb = ", ".join(str(c) for c in _HBA1C)
    # people of the portable set who qualify through an HbA1c raw value >= 6.5 that is not >= 6.5 on the NGSP % scale
    raw_only = {int(r[0]) for r in con.execute(f"""
        SELECT DISTINCT s.subject_id FROM lt_stays s JOIN measurement m ON m.person_id = s.subject_id
        WHERE m.measurement_concept_id IN ({hb}) AND m.measurement_date <= CAST(s.cohort_start_date AS DATE)
          AND m.value_as_number >= 6.5 AND COALESCE(({_hba1c_percent_sql('m')}) >= 6.5, FALSE) = FALSE""").fetchall()}
    con.unregister("lt_stays")
    total = _diff(canon, port)
    parts: dict[str, Any] = {"total": total}
    if atc is not None:
        after_drug = _diff(atc, port)
        parts["medication arm (names vs ATC A10)"] = (total["canonical_only"] + total["portable_only"]
                                                      - after_drug["canonical_only"] - after_drug["portable_only"])
        rest_port_only = port - atc
        rest_canon_only = atc - port
    else:
        parts["medication arm (names vs ATC A10)"] = None
        rest_port_only = port - canon
        rest_canon_only = canon - port
    f4 = rest_port_only & raw_only
    parts["HbA1c raw value vs NGSP % (F4)"] = len(f4)
    parts["other (diagnosis codes, HbA1c concept list, age at entry)"] = len(rest_port_only - f4) + len(rest_canon_only)
    timings["diabetes"] = round(time.time() - t1, 1)
    return {"target_ladder": steps, "diabetes": parts, "atc_a10_error": atc_error, "portable_sizes": {"sql": len(sql), "circe": len(circe)},
            "timings_seconds": timings}


def run(db: Path, vocab: Path | None, run_json: Path | None) -> dict[str, Any]:
    t0 = time.time()
    rj = json.loads(run_json.read_text(encoding="utf-8")) if run_json else {}
    params = {k: v for k, v in (rj.get("cohort_params") or PROTOCOL_COHORT_PARAMS).items() if k not in _DROP}
    cap = (rj.get("observation_period_cap") or {}).get("cap")
    tsv = rj.get("transfer_source_values") or ()
    con = open_site(db, vocab=vocab, observation_period_cap=cap, transfer_source_values=tsv)
    try:
        res = compare(con, params)
    finally:
        con.close()
    return {"kind": "cohort_path_comparison", "version": 1, "cohort_params_from": "run json" if rj.get("cohort_params") else "protocol",
            "observation_period_cap": cap, "transfer_source_values": list(tsv), **res, "seconds": round(time.time() - t0, 1)}


def pool(paths: list[Path], k: int) -> str:
    res = [json.loads(p.read_text(encoding="utf-8")) for p in paths]
    def c(n) -> str:  # a total, small ones hidden; an attributed part can be negative
        n = int(n)
        return "-" + min_cell(-n, k) if n < 0 else min_cell(n, k)

    head = ("Canonical vs portable cohort definitions, patients over the whole history, pooled over "
            f"{len(res)} site(s) (totals across sites only).")
    lines = [head, "", ("Target cohort: patients differing at each relaxation step (canonical only / portable only), and the "
                        "part of the difference attributed to the step."), "",
             ("| step | vs SQL: canonical only | vs SQL: SQL only | attributed (SQL) | vs Circe: canonical only | "
              "vs Circe: Circe only | attributed (Circe) |"),
             "| --- | --- | --- | --- | --- | --- | --- |"]
    for i, step in enumerate(res[0]["target_ladder"]):
        rows = [r["target_ladder"][i] for r in res]
        cells = []
        for key in ("vs_sql", "vs_circe"):
            cells += [c(sum(r[key]["canonical_only"] for r in rows)), c(sum(r[key]["portable_only"] for r in rows)),
                      "" if i == 0 else c(sum(r[key]["attributed"] for r in rows))]
        lines.append(f"| {step['step']} | " + " | ".join(cells) + " |")
    last = [r["target_ladder"][-1] for r in res]
    resid = {key: c(sum(r[key]["canonical_only"] + r[key]["portable_only"] for r in last)) for key in ("vs_sql", "vs_circe")}
    lines += ["", ("Residual after the last step (index date, stay choice, Circe-only cases): "
                   f"SQL {resid['vs_sql']}, Circe {resid['vs_circe']}."), "",
              "Diabetes definition (canonical cohort vs portable diabetes Circe on the same stays):", "",
              "| part | patients |", "| --- | --- |"]
    tot = {f: sum(r["diabetes"]["total"][f] for r in res) for f in ("canonical_only", "portable_only", "both")}
    lines += [f"| in both | {c(tot['both'])} |", f"| canonical only | {c(tot['canonical_only'])} |",
              f"| portable only | {c(tot['portable_only'])} |"]
    for key in ("medication arm (names vs ATC A10)", "HbA1c raw value vs NGSP % (F4)",
                "other (diagnosis codes, HbA1c concept list, age at entry)"):
        vals = [r["diabetes"].get(key) for r in res]
        shown = "not run at every site" if any(v is None for v in vals) else c(sum(vals))
        lines.append(f"| attributed: {key} | {shown} |")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db")
    ap.add_argument("--vocab")
    ap.add_argument("--run-json", type=Path, help="Study_run.json of the run whose cohort settings to use (default: protocol)")
    ap.add_argument("--out", help="private per-site JSON")
    ap.add_argument("--pool", nargs="+", type=Path)
    ap.add_argument("--min-cell", type=int, default=11)
    a = ap.parse_args(argv)
    if a.pool:
        print(pool(a.pool, a.min_cell))
        return 0
    if not (a.db and a.out):
        ap.error("--db and --out are needed (or --pool)")
    res = run(Path(a.db), Path(a.vocab) if a.vocab else None, a.run_json)
    Path(a.out).write_text(json.dumps(res, indent=2, default=str), encoding="utf-8")
    print(f"wrote {a.out} (private): {len(res['target_ladder'])} ladder steps, {res['seconds']} s "
          f"(portable {res['timings_seconds']['portable']}, ladder {res['timings_seconds']['ladder']}, "
          f"diabetes {res['timings_seconds']['diabetes']})" + (f"; ATC A10 rule not run: {res['atc_a10_error']}" if res["atc_a10_error"] else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
