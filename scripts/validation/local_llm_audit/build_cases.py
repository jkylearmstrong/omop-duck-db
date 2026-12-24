#!/usr/bin/env python3
"""A01 step 1 (CBE): choose people and write their records for the local model. Read-only on the databases.

    python build_cases.py --db-dir <dir> --sites a b c --out <private folder>

to_spark/   cases.jsonl (case number, ages instead of dates, no person id, no site) and concept.parquet (vocabulary only)
stay_here/  truth.jsonl (person, site, stratum, planted defect, what plain SQL already flags). Never copy this one to the Spark.

A record group is every row of one person with the same table, source value, concept and unit, over the whole history. "Clean" people
go in twice: as they are, and with one planted defect whose right answer is known.
"""
from __future__ import annotations

import argparse
import json
import random
import re
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

import duckdb

from a01_common import PLANTED, line_text

NULLS = "('', 'NI', 'UN', 'OT', 'NULL', 'NONE', 'UNKNOWN', 'NO INFORMATION', 'OTHER')"
NAMES = "(insulin|metformin|glipizide|glyburide|glimepiride|sitagliptin|empagliflozin|dapagliflozin|liraglutide|semaglutide)"
T = {"Condition": ("condition_occurrence", "condition_concept_id", "condition_source_value", "condition_start_date"),
     "Drug": ("drug_exposure", "drug_concept_id", "drug_source_value", "drug_exposure_start_date"),
     "Procedure": ("procedure_occurrence", "procedure_concept_id", "procedure_source_value", "procedure_date"),
     "Measurement": ("measurement", "measurement_concept_id", "measurement_source_value", "measurement_date")}
VOCABS = {"Condition": "'ICD10CM','ICD9CM'", "Drug": "'RxNorm','NDC'", "Procedure": "'CPT4','HCPCS','ICD10PCS','ICD9Proc'", "Measurement": "'LOINC'"}
#: concept, unit concept, possible low and high, and the same value in the other unit
LABS = [(3004410, 8554, 3, 20, lambda v: (v - 2.152) / 0.09148), (3004501, 8840, 10, 2000, lambda v: v / 18.016),
        (3016723, 8840, 0.1, 30, lambda v: v * 88.42), (3000963, 8713, 2, 25, lambda v: v * 10), (3024561, 8713, 0.5, 7, lambda v: v * 10)]
QUOTA = {"words": 40, "code": 40, "drug_code": 30, "gap": 40, "unit": 30}
PER_KIND = 20
MAX_LINES = 130
COMMON = set("oral tablet capsule injection injectable solution release extended blood serum plasma mass volume moles presence disorder with without other "
             "unspecified disease".split())


def words(text):
    return set(re.findall(r"[a-z]{4,}", text.lower())) - COMMON


def vocab_table(con, name):
    for ref in (f"central_vocab.{name}", name):
        try:
            if con.execute(f"SELECT 1 FROM {ref} LIMIT 1").fetchall():
                return ref
        except duckdb.Error:
            continue
    return None


def rows(con, sql):
    cur = con.execute(sql)
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db-dir", required=True, type=Path)
    ap.add_argument("--sites", required=True, nargs="+")
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--pool", type=int, default=5000, help="random inpatients per database to choose from")
    ap.add_argument("--seed", type=int, default=20261224)
    ap.add_argument("--max-minutes", type=float, default=20)
    a = ap.parse_args(argv)
    t0, rng = time.time(), random.Random(a.seed)
    spark, here = a.out / "to_spark", a.out / "stay_here"
    spark.mkdir(parents=True, exist_ok=True), here.mkdir(parents=True, exist_ok=True)
    cases, truth, seen, notes = [], [], defaultdict(Counter), Counter()
    vocab_written = False
    for i, s in enumerate(a.sites):
        if time.time() - t0 > a.max_minutes * 60:
            print("STOPPED at the time limit: nothing usable was written")
            return 2
        con = duckdb.connect()
        v = a.db_dir / "central_vocabulary.duckdb"
        if v.exists():
            con.execute(f"ATTACH '{v.as_posix()}' AS central_vocab (READ_ONLY)")
        con.execute(f"ATTACH '{(a.db_dir / f'omop_{s}.duckdb').as_posix()}' AS site_db (READ_ONLY)")
        c, ca, cr = (vocab_table(con, f"site_db.{t}") or vocab_table(con, t) for t in ("concept", "concept_ancestor", "concept_relationship"))
        if not (c and ca):
            print("no concept or concept_ancestor table: stopping")
            return 1
        con.execute("USE site_db")
        # the vocabulary the model may search, and what each source code maps to officially
        maps = f"""LEFT JOIN (SELECT concept_id_1, list(DISTINCT concept_id_2) AS to_ids FROM {cr} WHERE relationship_id = 'Maps to'
                  AND COALESCE(invalid_reason, '') = '' GROUP BY 1) m ON m.concept_id_1 = c.concept_id""" if cr else ""
        if not cr:
            notes["no concept_relationship table: SQL cannot check source codes"] += 1
        all_v = ",".join(VOCABS.values())
        con.execute(f"""CREATE TEMP TABLE code AS SELECT c.concept_id, c.vocabulary_id, upper(replace(c.concept_code, '.', '')) AS code,
            {'m.to_ids' if cr else 'CAST(NULL AS INTEGER[])'} AS to_ids FROM {c} c {maps} WHERE c.vocabulary_id IN ({all_v})""")
        if not vocab_written:
            con.execute(f"""COPY (SELECT concept_id, concept_name, domain_id, vocabulary_id, concept_code FROM {c} WHERE standard_concept = 'S'
                AND COALESCE(invalid_reason, '') = '' AND vocabulary_id IN ('SNOMED','LOINC','RxNorm','CPT4','HCPCS','ICD10PCS','ICD9Proc','CVX'))
                TO '{(spark / 'concept.parquet').as_posix()}' (FORMAT PARQUET)""")
            vocab_written = True
        con.execute(f"""CREATE TEMP TABLE pool AS SELECT person_id FROM (SELECT DISTINCT person_id FROM visit_occurrence
            WHERE visit_concept_id IN (9201, 262)) ORDER BY hash(person_id + {a.seed}), person_id LIMIT {a.pool}""")
        con.execute("""CREATE TEMP TABLE who AS SELECT p.person_id, make_date(p.year_of_birth, COALESCE(NULLIF(p.month_of_birth, 0), 1),
            COALESCE(NULLIF(p.day_of_birth, 0), 1)) AS born, d.dead FROM person p JOIN pool USING (person_id)
            LEFT JOIN (SELECT person_id, min(death_date) AS dead FROM death GROUP BY 1) d USING (person_id) WHERE p.year_of_birth IS NOT NULL""")
        parts = []
        for name, (t, cid, src, day) in T.items():
            m = name == "Measurement"
            parts.append(f"""SELECT x.person_id, '{name}' AS tbl, regexp_replace(trim(COALESCE(CAST({src} AS VARCHAR), '')), '[|\\s]+', ' ', 'g') AS source,
                COALESCE({cid}, 0) AS concept_id, {'COALESCE(unit_concept_id, 0)' if m else '0'} AS unit_id,
                {"trim(COALESCE(CAST(unit_source_value AS VARCHAR), ''))" if m else "''"} AS unit_source, count(*) AS n,
                min(date_diff('day', w.born, CAST({day} AS DATE))) AS d1, max(date_diff('day', w.born, CAST({day} AS DATE))) AS d2,
                max(date_diff('day', w.dead, CAST({day} AS DATE))) AS after_death,
                {'CAST(min(value_as_number) AS DOUBLE), CAST(median(value_as_number) AS DOUBLE), CAST(max(value_as_number) AS DOUBLE)' if m else 'NULL, NULL, NULL'}
                FROM {t} x JOIN who w ON w.person_id = x.person_id GROUP BY ALL""")
        a10 = f"SELECT descendant_concept_id FROM {ca} WHERE ancestor_concept_id = 21600712"
        dm = f"SELECT descendant_concept_id FROM {ca} WHERE ancestor_concept_id = 201820"
        rng_sql = " OR ".join(f"(l.concept_id = {k} AND l.unit_id = {u} AND (l.lo < {lo} OR l.hi > {hi}))" for k, u, lo, hi, _ in LABS)
        cond_v = " OR ".join(f"(l.tbl = '{t}' AND k.vocabulary_id IN ({vs}))" for t, vs in VOCABS.items())
        con.execute(f"CREATE TEMP TABLE l(person_id, tbl, source, concept_id, unit_id, unit_source, n, d1, d2, after_death, lo, med, hi) AS {' UNION ALL '.join(parts)}")
        con.execute(f"""CREATE TEMP TABLE known AS SELECT l.tbl, l.source, flatten(list(k.to_ids) FILTER (WHERE k.to_ids IS NOT NULL)) AS to_ids, true AS is_code
            FROM (SELECT DISTINCT tbl, source FROM l WHERE source <> '') l JOIN code k ON k.code = upper(replace(l.source, '.', '')) AND ({cond_v}) GROUP BY 1, 2""")
        con.execute(f"""CREATE TEMP TABLE f AS SELECT l.*, COALESCE(c.concept_name, 'No matching concept') AS concept, COALESCE(c.domain_id, '') AS domain,
            COALESCE(c.standard_concept, '') AS standard, CASE WHEN l.unit_id > 0 THEN COALESCE(u.concept_name, l.unit_source)
                WHEN upper(l.unit_source) NOT IN {NULLS} THEN l.unit_source ELSE '' END AS unit, COALESCE(k.is_code, false) AS is_code, len(COALESCE(k.to_ids, [])) > 0 AS has_map,
            l.concept_id = 0 AND upper(l.source) NOT IN {NULLS} AS f_unmapped, l.concept_id > 0 AND COALESCE(c.standard_concept, '') <> 'S' AS f_nonstandard,
            l.concept_id > 0 AND COALESCE(c.domain_id, '') <> l.tbl AS f_domain,
            l.concept_id > 0 AND len(COALESCE(k.to_ids, [])) > 0 AND NOT list_contains(k.to_ids, l.concept_id) AS f_code_maps_elsewhere,
            l.med IS NOT NULL AND l.unit_id = 0 AND upper(l.unit_source) IN {NULLS} AS f_unit_missing, COALESCE({rng_sql}, false) AS f_value,
            l.d1 < -31 OR COALESCE(l.after_death, 0) > 60 AS f_time, l.tbl = 'Drug' AND l.concept_id IN ({a10}) AS dm_drug,
            l.tbl = 'Condition' AND l.concept_id IN ({dm}) AS dm_dx, l.concept_id = 3004410 AND l.unit_id = 8554 AND l.hi >= 6.5 AND l.hi <= 20 AS dm_lab,
            l.tbl = 'Drug' AND regexp_matches(lower(l.source), '{NAMES}') AS dm_name
            FROM l LEFT JOIN {c} c ON c.concept_id = l.concept_id LEFT JOIN {c} u ON u.concept_id = l.unit_id LEFT JOIN known k ON k.tbl = l.tbl AND k.source = l.source""")
        for r in rows(con, "SELECT tbl, source, concept_id, count(DISTINCT person_id) AS k FROM f WHERE is_code GROUP BY 1, 2, 3"):
            seen[(r["tbl"], r["source"], r["concept_id"])][i] = r["k"]
        lab_ids = ", ".join(f"({q[0]}, {q[1]})" for q in LABS)
        people = rows(con, f"""SELECT person_id, count(*) AS n, bool_or(f_unmapped AND regexp_matches(upper(source), '[A-Z]{{4,}}')) AS words,
            bool_or(f_unmapped AND NOT regexp_matches(upper(source), '[A-Z]{{4,}}')) AS code, bool_or(dm_drug) AND NOT bool_or(dm_name) AS drug_code,
            (bool_or(dm_drug) OR bool_or(dm_lab)) AND NOT bool_or(dm_dx) AS gap, bool_or(f_unit_missing OR f_value) AS unit,
            bool_or(dm_drug) AND bool_or(dm_dx) AS diabetic,
            bool_or((concept_id, unit_id) IN ({lab_ids}) AND med > 0 AND source <> '' AND NOT f_value AND NOT f_time AND NOT f_code_maps_elsewhere) AS lab,
            bool_or(standard = 'S' AND domain = tbl AND NOT has_map AND NOT f_time AND regexp_matches(upper(source), '[A-Z]{{4,}}')) AS text FROM f GROUP BY 1 HAVING count(*) >= 15""")
        people.sort(key=lambda p: p["person_id"])
        rng.shuffle(people)
        n_sites, used, chosen = len(a.sites), set(), []
        share = lambda q: q // n_sites + (1 if i < q % n_sites else 0)
        for st, q in QUOTA.items():
            picks = [p for p in people if p[st] and p["person_id"] not in used][:share(q)]
            if len(picks) < share(q):
                notes[f"fewer people than planned: {st}"] += 1
            used |= {p["person_id"] for p in picks}
            chosen += [(p, st, None) for p in picks]
        free = [p for p in people if p["person_id"] not in used and not p["gap"]]
        for kind in PLANTED:
            want = share(PER_KIND)
            for p in [p for p in free if p[{"contradiction": "diabetic", "unit": "lab", "wrong_words": "text"}.get(kind, "n")]]:
                if want and p["person_id"] not in used:
                    used.add(p["person_id"])
                    chosen.append((p, "clean", kind))
                    want -= 1
        ids = ",".join(str(p["person_id"]) for p, _, _ in chosen) or "NULL"
        lines = defaultdict(list)
        for r in rows(con, f"SELECT * FROM f WHERE person_id IN ({ids}) ORDER BY person_id, tbl, d1, source, concept_id, unit_id, unit_source"):
            lines[r["person_id"]].append(r)
        donors = defaultdict(list)
        for r in rows(con, """SELECT tbl, concept_id, any_value(concept) AS concept, any_value(domain) AS domain FROM f WHERE standard = 'S' AND domain = tbl
                AND NOT f_code_maps_elsewhere GROUP BY 1, 2 HAVING count(DISTINCT person_id) >= 11 ORDER BY count(*) DESC, 2 LIMIT 4000"""):
            donors[r["tbl"]].append(r)
        con.close()
        flags = lambda x: [k[2:] for k in ("f_unmapped", "f_nonstandard", "f_domain", "f_code_maps_elsewhere", "f_unit_missing", "f_value", "f_time") if x[k]]
        for p, st, kind in chosen:
            L = lines[p["person_id"]]
            if st == "clean":
                L = [x for x in L if not flags(x)]
            order = sorted(L, key=lambda x: (not (flags(x) or x["dm_drug"] or x["dm_dx"] or x["dm_lab"]), x["tbl"] != "Condition", -x["n"]))
            keep = {id(x) for x in order[:MAX_LINES]}
            hidden, L = len(L) - len(keep & {id(x) for x in L}), [x for x in L if id(x) in keep]
            show = [{"r": f"r{k}", "table": x["tbl"], "source": x["source"][:60], "concept_id": x["concept_id"], "concept": x["concept"], "domain": x["domain"],
                     "standard": x["standard"], "n": x["n"], "first": round(min(x["d1"] / 365.25, 90.0), 1), "last": round(min(x["d2"] / 365.25, 90.0), 1),
                     "after_death": x["after_death"] if (x["after_death"] or 0) > 0 else None, "lo": x["lo"], "med": x["med"], "hi": x["hi"], "unit": x["unit"]}
                    for k, x in enumerate(L, 1)]
            sql = {f"r{k}": flags(x) for k, x in enumerate(L, 1) if flags(x)}
            isc = {f"r{k}": bool(x["is_code"]) for k, x in enumerate(L, 1)}
            dm_l = [f"r{k}" for k, x in enumerate(L, 1) if x["dm_drug"] or x["dm_lab"]]
            base = {"person_id": p["person_id"], "site": i, "stratum": st, "sql": sql, "is_code": isc, "dm_drug": any(x["dm_drug"] for x in L),
                    "dm_name": any(x["dm_name"] for x in L), "gap": bool(p["gap"]), "dm_lines": dm_l, "hidden": hidden}
            if kind is None:
                cases.append((show, hidden)), truth.append(base)
                continue
            bad, hit, right, caught = json.loads(json.dumps(show, default=float)), None, None, True
            idx = list(range(len(L)))
            rng.shuffle(idx)
            ok = [k for k in idx if L[k]["standard"] == "S" and L[k]["domain"] == L[k]["tbl"] and L[k]["source"]]
            if kind == "contradiction":
                gone = [k for k in idx if L[k]["dm_dx"] or re.search("diabet", L[k]["concept"] + L[k]["source"], re.I)]
                hit = [show[k]["r"] for k in idx if L[k]["dm_drug"] and k not in gone]
                bad = [x for k, x in enumerate(bad) if k not in gone]
                if not gone or not hit:
                    hit = None
            elif kind == "unit":
                for k in ok:
                    lab = next((q for q in LABS if (q[0], q[1]) == (L[k]["concept_id"], L[k]["unit_id"]) and L[k]["med"]), None)
                    if lab:
                        for z in ("lo", "med", "hi"):
                            bad[k][z] = round(lab[4](L[k][z]), 2)
                        hit, caught = [show[k]["r"]], bad[k]["lo"] < lab[2] or bad[k]["hi"] > lab[3]
                        break
            elif kind == "time":
                k = idx[0]
                bad[k]["first"] = bad[k]["last"] = -round(rng.uniform(1, 6), 1)
                hit = [show[k]["r"]]
            elif ok:
                if kind == "wrong_words":
                    ok = [k for k in ok if not L[k]["has_map"] and re.search("[A-Za-z]{4,}", L[k]["source"])] or ok
                elif kind == "wrong_concept":
                    ok = [k for k in ok if L[k]["has_map"]] or ok
                k = ok[0]
                x, right = L[k], L[k]["concept_id"]  # the first that fits; a source without a dissimilar concept is counted as a note
                hit, caught = [show[k]["r"]], True
                if kind == "unmapped":
                    new = {"concept_id": 0, "concept": "No matching concept", "domain": "", "standard": ""}
                else:
                    word = words(x["concept"] + " " + x["source"])
                    pick = [d for t in donors if (t == x["tbl"]) == (kind != "wrong_domain") for d in donors[t]
                            if d["concept_id"] != x["concept_id"] and not word & words(d["concept"])]
                    if not pick:
                        hit = None
                    else:
                        d = rng.choice(pick)
                        new = {"concept_id": d["concept_id"], "concept": d["concept"], "domain": d["domain"], "standard": "S"}
                    caught = kind == "wrong_domain" or bool(x["has_map"])
                if hit:
                    bad[k].update(new)
            if not hit:
                notes[f"no record group fits the planted defect: {kind}"] += 1
                continue
            twin = len(truth)
            cases.append((show, hidden)), truth.append({**base, "twin": twin})
            cases.append((bad, hidden)), truth.append({**base, "twin": twin, "planted": kind, "hit": hit, "right": right, "sql_catches": bool(caught)})
        print(f"database {i + 1} of {len(a.sites)} done at {time.time() - t0:.0f} s", flush=True)
    order = list(range(len(cases)))
    rng.shuffle(order)  # the case number says nothing about site, stratum or planting
    num = {old: f"c{new:04d}" for new, old in enumerate(order, 1)}
    with open(spark / "cases.jsonl", "w", encoding="utf-8") as fc, open(here / "truth.jsonl", "w", encoding="utf-8") as ft:
        for old in order:
            show, hidden = cases[old]
            fc.write(json.dumps({"case": num[old], "hidden": hidden, "lines": show}, default=float) + "\n")
            t = truth[old]
            t.update(case=num[old], twin=num[t["twin"]] if "twin" in t else None, lines=show)
            for x in t["lines"]:
                k = seen[(x["table"], x["source"], x["concept_id"])]
                x["common"] = len(k) >= 2 and sum(k.values()) >= 11
            ft.write(json.dumps(t, default=float) + "\n")
    chars = sum(len(line_text(x)) for show, _ in cases for x in show)
    print(f"{len(cases)} cases, {sum('planted' in t for t in truth)} of them planted, about {chars // 3000} thousand tokens; cut to {MAX_LINES} lines: "
          f"{'yes' if any(h for _, h in cases) else 'no'}")
    for k, n in notes.items():
        print(f"note: {k}")
    print(f"run time {(time.time() - t0) / 60:.1f} minutes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
