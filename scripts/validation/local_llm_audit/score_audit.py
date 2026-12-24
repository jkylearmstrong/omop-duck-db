#!/usr/bin/env python3
"""A01 step 3 (CBE): score the model's tickets against the planted defects, against plain SQL, and against Kyle's review.

    python score_audit.py --truth stay_here/truth.jsonl --answers answers.jsonl --private <folder> --out <summary.md>

Writes review.csv (private) once: where the model and plain SQL disagree, at most 45 findings of the model alone and 15 of SQL alone, in random
order and without saying which is which (review_key.csv has that: open it afterwards). Fill in `verdict` with y (real defect), n (not a
defect) or u (cannot tell), then run the same command again. review_cases.txt has the whole record for the contradiction rows.
The summary holds totals over all sites only. Counts of real records from 1 to 10 print as "<11". The model's own words are never copied.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import random
import sys
from collections import Counter, defaultdict
from pathlib import Path

from a01_common import PLANTED, STRATA, TYPES, line_text

FLAG = {"unmapped": "concept 0 with a source value", "nonstandard": "concept is not standard", "domain": "concept of another domain",
        "code_maps_elsewhere": "the source code officially maps to another concept", "unit_missing": "number without a unit",
        "value": "impossible value for the unit", "time": "before birth or long after death"}

CLAIM = {"unmapped": "UNMAPPED", "nonstandard": "WRONG_DOMAIN", "domain": "WRONG_DOMAIN", "code_maps_elsewhere": "WRONG_CONCEPT", "unit_missing": "UNIT_OR_VALUE",
         "value": "UNIT_OR_VALUE", "time": "TIME"}


def small(n):
    return "0" if n == 0 else "<11" if n < 11 else f"{n:,}"


def pct(n, d):
    return "" if not d else "small" if 0 < n < 11 or 0 < d - n < 11 else f"{100 * n / d:.0f}%"


def ci(n, d):
    if not d:
        return "not measured"
    z, p = 1.96, n / d
    m, h = (p + z * z / 2 / d) / (1 + z * z / d), z * math.sqrt(p * (1 - p) / d + z * z / 4 / d / d) / (1 + z * z / d)
    return f"{100 * p:.0f}% ({100 * max(0, m - h):.0f} to {100 * min(1, m + h):.0f})"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    for k in ("--truth", "--answers", "--private", "--out"):
        ap.add_argument(k, required=True, type=Path)
    a = ap.parse_args(argv)
    truth = {t["case"]: t for t in map(json.loads, open(a.truth, encoding="utf-8"))}
    ans = {x["case"]: x for x in map(json.loads, open(a.answers, encoding="utf-8"))}
    a.private.mkdir(parents=True, exist_ok=True)

    def found(case, lines, kind):
        fs = [f for f in ans[case]["findings"] if set(f["lines"]) & set(lines)]
        return [f for f in fs if f["type"] == "CONTRADICTION"] if kind == "contradiction" else fs

    out = ["# A01 local model data audit", "", f"{len(ans)} of {len(truth)} cases answered.", "", "## Planted defects (one per case, made up from clean records)", "",
           "Found = the model reports the planted record and did not report it in the untouched copy of the same person. 95% intervals in brackets.", "",
           "| Planted defect | Cases | Model | Plain SQL |", "| --- | --- | --- | --- |"]
    pl = [t for t in truth.values() if t.get("planted") and t["case"] in ans and t["twin"] and t["case"] != t["twin"]]
    untouched = {t["case"]: t for t in truth.values() if t["stratum"] == "clean" and not t.get("planted")}
    pl = [t for t in pl if t["twin"] in ans]
    hit = {t["case"]: bool(found(t["case"], t["hit"], t["planted"])) and not found(t["twin"], t["hit"], t["planted"]) for t in pl}
    def row(name, g):
        return f"| {name} | {len(g)} | {ci(sum(hit[t['case']] for t in g), len(g))} | {ci(sum(t['sql_catches'] for t in g), len(g))} |"
    out += [row(v, [t for t in pl if t["planted"] == k]) for k, v in PLANTED.items()] + [row("**all**", pl)]
    blind = [t for t in pl if not t["sql_catches"]]
    out += [row("**those plain SQL cannot see**", blind), ""]
    fix = [t for t in pl if t.get("right") and t["planted"] in ("unmapped", "wrong_concept", "wrong_words") and hit[t["case"]]]
    good = [t for t in fix if any(f.get("suggested") == t["right"] for f in found(t["case"], t["hit"], t["planted"]))]
    out += [f"Right concept proposed, when a removed or swapped mapping was found: {ci(len(good), len(fix))}.", ""]
    un = [c for c in untouched if c in ans]
    alarm = [c for c in un if ans[c]["findings"]]
    out += ["## False alarms", "", f"Untouched clean people with at least one ticket: {ci(len(alarm), len(un))} of {len(un)}. "
            "These records passed every SQL check, so a ticket is a false alarm unless the review below says otherwise.", ""]
    real = {c: t for c, t in truth.items() if t["stratum"] != "clean" and c in ans}
    out += ["## Known problems in real records", "", "| What plain SQL flags | Record groups | Reported by the model |", "| --- | --- | --- |"]
    tot, got = Counter(), Counter()
    for c, t in real.items():
        named = {r for f in ans[c]["findings"] for r in f["lines"]}
        for r, fl in t["sql"].items():
            for k in fl:
                tot[k] += 1
                got[k] += r in named
    out += [f"| {v} | {small(tot[k])} | {pct(got[k], tot[k]) if tot[k] >= 11 else ''} |" for k, v in FLAG.items()]
    gap = [c for c, t in real.items() if t["gap"]]
    g2 = sum(bool(found(c, real[c]["dm_lines"], "contradiction")) for c in gap)
    out += [f"| diabetes drug or HbA1c 6.5+ without a diagnosis (people) | {small(len(gap))} | {pct(g2, len(gap)) if len(gap) >= 11 else ''} |", ""]
    miss = [c for c, t in real.items() if t["dm_drug"] and not t["dm_name"]]
    see = sum(ans[c]["diabetes_drug"] for c in miss)
    no = [c for c, t in {**real, **{k: truth[k] for k in un}}.items() if not t["dm_drug"]]
    wrong = sum(ans[c]["diabetes_drug"] for c in no)
    out += ["## Diabetes drugs that the name rule misses", "", f"People whose diabetes drug is on record by code only: {small(len(miss))}; the model says they have one: {pct(see, len(miss))}. "
            f"People without such a drug: {small(len(no))}; the model says they have one: {pct(wrong, len(no)) or '0%'}.", ""]
    # tickets beyond SQL, one row per distinct mapping
    new, n_all, n_known = defaultdict(lambda: {"cases": 0}), 0, 0
    for c, t in {**real, **{k: truth[k] for k in un}}.items():
        by = {x["r"]: x for x in t["lines"]}
        for f in ans[c]["findings"]:
            n_all += 1
            if any(r in t["sql"] for r in f["lines"]) or (f["type"] == "CONTRADICTION" and t["gap"] and set(f["lines"]) & set(t["dm_lines"])):
                n_known += 1
                continue
            x = by[f["lines"][0]]
            e = new[(f["type"], x["table"], x["source"], x["concept_id"])]
            e["cases"] += 1
            e.setdefault("row", {"type": f["type"], "case": c, "record": line_text(x), "reason": f["reason"], "search": f["search"], "suggested": f.get("suggested"),
                                 "common": int(x["common"])})
    out += ["## Tickets on real records", "", "| | Tickets |", "| --- | --- |", f"| All, untouched people | {small(n_all)} |",
            f"| on something plain SQL already flags | {small(n_known)} |", f"| on something plain SQL does not flag | {small(n_all - n_known)} |",
            f"| the same, as distinct mappings | {small(len(new))} |", ""]
    path, key_path = a.private / "review.csv", a.private / "review_key.csv"
    alone = {}  # what SQL flags and the model left out, as the same kind of claim
    for c, t in real.items():
        named = {r for f in ans[c]["findings"] for r in f["lines"]}
        for x in t["lines"]:
            for k in t["sql"].get(x["r"], []) if x["r"] not in named else []:
                e = alone.setdefault((CLAIM[k], x["table"], x["source"], x["concept_id"]), {"cases": 0, "row": {"type": CLAIM[k], "case": c, "record": line_text(x), "common": int(x["common"])}})
                e["cases"] += 1
    if not path.exists():
        # every type gets its turn, the most frequent mappings first
        q = {k: sorted((e for key, e in new.items() if key[0] == k), key=lambda e: (-e["cases"], e["row"]["case"], e["row"]["record"])) for k in TYPES}
        pick = [q[k][n] for n in range(60) for k in TYPES if n < len(q[k])][:45]
        rng = random.Random(1)
        lone = [alone[k] for k in sorted(alone, key=str)]
        pick = [("model", e) for e in pick] + [("sql", e) for e in rng.sample(lone, min(15, len(lone)))]
        rng.shuffle(pick)
        for p, cols in ((key_path, ["id", "found_by", "cases", "reason", "search", "suggested", "common"]), (path, ["id", "verdict", "claim", "record", "case"])):
            with open(p, "w", newline="", encoding="utf-8-sig") as fh:
                w = csv.DictWriter(fh, cols, extrasaction="ignore")
                w.writeheader()
                w.writerows({"id": n, "found_by": by, "claim": e["row"]["type"], "cases": e["cases"], **e["row"]} for n, (by, e) in enumerate(pick, 1))
        with open(a.private / "review_cases.txt", "w", encoding="utf-8") as fh:
            for c in dict.fromkeys(e["row"]["case"] for _, e in pick if e["row"]["type"] == "CONTRADICTION"):
                fh.write(f"{c}\n" + "\n".join(line_text(x) for x in truth[c]["lines"]) + "\n\n")
        print(f"review.csv written with {len(pick)} rows")
    key = {r["id"]: r for r in csv.DictReader(open(key_path, encoding="utf-8-sig"))}
    seen = [{**r, **{k: v for k, v in key[r["id"]].items()}} for r in csv.DictReader(open(path, encoding="utf-8-sig"))]
    judged = {by: Counter((r["verdict"] or "").strip().lower()[:1] for r in seen if r["found_by"] == by) for by in ("model", "sql")}
    v, w = judged["model"], judged["sql"]
    out += ["## Blind review: where the model and SQL disagree", ""]
    if v["y"] + v["n"]:
        out += ["| Found by | Real | Not a defect | Cannot tell | Open | Real among those decided |", "| --- | --- | --- | --- | --- | --- |"]
        out += [f"| {name} | {j['y']} | {j['n']} | {j['u']} | {j['']} | {ci(j['y'], j['y'] + j['n'])} |" for name, j in (("the model alone", v), ("SQL alone", w))] + [""]
        ex = [r for r in seen if r["found_by"] == "model" and (r["verdict"] or "").strip().lower()[:1] == "y" and r["common"] == "1"][:10]
        if ex:  # only official codes seen in 11 or more people at two or more sites
            out += ["Examples (official codes only, each seen in at least 11 people at two or more sites):", "", "| Finding | Source and concept |", "| --- | --- |"]
            out += [f"| {r['claim']} | {' / '.join(p.strip() for p in r['record'].split(' | ')[2:4])} |" for r in ex] + [""]
    else:
        out += ["Not done yet.", ""]
    k = sum(hit.values())
    lim = [("planted defects found: at least 70%", k >= 0.7 * len(pl) if pl else None),
           ("planted defects that SQL cannot see: at least 50% found", sum(hit[t["case"]] for t in blind) >= 0.5 * len(blind) if len(blind) >= 10 else None),
           ("untouched clean people with a ticket: at most 20%", len(alarm) <= 0.2 * len(un) if un else None),
           ("reviewed tickets beyond SQL: at least half real", v["y"] >= v["n"] if v["y"] + v["n"] >= 10 else None),
           ("at least 5 real defects that SQL did not flag", v["y"] >= 5 if v["y"] + v["n"] and not v[""] else None)]
    out += ["## Limits set before the run", "", "| Limit | Result |", "| --- | --- |"] + [f"| {n} | {'too few to tell, or not done yet' if r is None else 'met' if r else 'NOT met'} |" for n, r in lim]
    a.out.write_text("\n".join(out) + "\n", encoding="utf-8")
    print("summary written")
    return 0


if __name__ == "__main__":
    sys.exit(main())
