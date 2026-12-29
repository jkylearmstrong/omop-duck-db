#!/usr/bin/env python3
"""Is a person_id that appears at two sites the same person, or only the same number? Read-only, totals only.

    python shared_person_ids.py <private folder with features_<site>.parquet>

Every site numbers its patients itself, so a patient is site_source plus person_id. If one person had the same id at two sites, splits by patient
would still let that person into two groups. This compares sex and year of birth (from age and admission date, one year apart allowed) between the
two stays that share an id, and between stays that are paired at random across the same sites. Same people would agree nearly always.
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

LIMIT = 0.02  # share of the shared ids that may be the same person


def shared(d: pd.DataFrame, seed: int = 0) -> dict[str, float]:
    d = d.drop_duplicates(["site_source", "person_id"]).copy()
    d["born"] = pd.to_datetime(d["admit_date"]).dt.year - d["age_at_index"]
    pairs = d.merge(d, on="person_id", suffixes=("", "_b"))
    pairs = pairs[pairs["site_source"].astype(str) < pairs["site_source_b"].astype(str)]
    if len(pairs) < 100:
        return {"rows": len(d), "ids": d["person_id"].nunique(), "pairs": len(pairs)}
    agree = lambda f, b: float(((f == pairs["female"]) & ((b - pairs["born"]).abs() <= 1)).mean())  # noqa: E731
    rng = np.random.default_rng(seed)
    mixed = pairs.groupby(["site_source", "site_source_b"])[["female_b", "born_b"]]
    chance = float(np.mean([agree(m["female_b"], m["born_b"]) for m in
                            (mixed.transform(lambda s, o=int(rng.integers(1, 10**6)): s.sample(frac=1, random_state=o).to_numpy()) for _ in range(20))]))
    seen = agree(pairs["female_b"], pairs["born_b"])
    return {"rows": len(d), "ids": d["person_id"].nunique(), "pairs": len(pairs), "seen": seen, "chance": chance, "same": max(0.0, (seen - chance) / (1 - chance))}


def main() -> int:
    files = sorted(p for p in Path(sys.argv[1]).glob("features_*.parquet") if not p.name.startswith("features_all_"))
    if not files:
        raise SystemExit("no features_<site>.parquet in this folder.")
    r = shared(pd.concat([pd.read_parquet(f, columns=["site_source", "person_id", "admit_date", "age_at_index", "female"]) for f in files], ignore_index=True))
    print(f"{r['rows']:,} patients by site and id; {r['ids']:,} different ids")
    if "same" not in r:
        print("fewer than 100 pairs of sites share an id: nothing to compare")
        return 0
    print(f"{r['pairs']:,} pairs share an id: sex and year of birth agree in {100 * r['seen']:.1f}%, and in {100 * r['chance']:.1f}% of random pairs")
    print(f"about {100 * r['same']:.1f}% of the pairs may be the same person: " + ("OK, only the same number" if r["same"] <= LIMIT else "STOP, some ids stand for the same person"))
    return 0 if r["same"] <= LIMIT else 3


if __name__ == "__main__":
    raise SystemExit(main())
