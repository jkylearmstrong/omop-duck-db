#!/usr/bin/env python3
"""Per-patient agent test, step 1 (machine with the vocabulary): names for the concept ids in the stays' daily events. No patient data.

    python export_names.py --vocabulary <tokens folder>/intra_stay_vocabulary.json --db <vocabulary.duckdb> --out <folder>

Writes ``names.json``: ``concepts`` (id -> name) and ``specialties`` (NUCC code -> name). The database is opened read-only.
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

import duckdb


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--vocabulary", required=True, type=Path)
    ap.add_argument("--db", required=True, type=Path)
    ap.add_argument("--schema", default="main", help="schema that holds the concept table")
    ap.add_argument("--out", required=True, type=Path)
    a = ap.parse_args(argv)
    if not re.fullmatch(r"\w+", a.schema):
        ap.error("--schema must be a plain name")
    tokens = json.loads(a.vocabulary.read_text(encoding="utf-8"))["tokens"]
    ids = sorted({int(m.group(1)) for m in (re.match(r"(\d+) - ", t) for t in tokens) if m})
    con = duckdb.connect(str(a.db), read_only=True)
    concepts = dict(con.execute(f"SELECT concept_id, concept_name FROM {a.schema}.concept WHERE concept_id IN (SELECT unnest(?::BIGINT[]))", [ids]).fetchall())
    nucc = dict(con.execute(f"SELECT lower(concept_code), concept_name FROM {a.schema}.concept WHERE vocabulary_id = 'NUCC'").fetchall())
    con.close()
    a.out.mkdir(parents=True, exist_ok=True)
    (a.out / "names.json").write_text(json.dumps({"concepts": {str(k): v for k, v in concepts.items()}, "specialties": nucc}), encoding="utf-8")
    print(f"{len(concepts):,} of {len(ids):,} concepts have a name; {len(nucc):,} specialties")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
