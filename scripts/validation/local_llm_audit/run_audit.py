#!/usr/bin/env python3
"""A01 step 2 (Spark): let the local model read each case and write tickets. Needs only duckdb and a vLLM server on this machine.

    python run_audit.py --dir <folder with cases.jsonl and concept.parquet> --out <private folder> --model <served name> [--limit 20]

Two calls at most per finding, never an open loop: (1) read the case, answer in a fixed JSON form; (2) for a mapping finding, choose from
the concepts that the vocabulary search returned. Record numbers and concepts that do not exist cannot be answered. Finished cases are
skipped on a restart. Only totals are printed.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import threading
import time
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from pathlib import Path

import duckdb

from a01_common import TYPES, line_text

SYSTEM = """You check how one patient's records were converted to the OMOP data model. Each line is a group of identical records:
number | table | source value | concept it was mapped to [domain, standard or not] | how often, ages | value and unit.

Report only defects of the conversion:
- UNMAPPED: concept 0 although the source value names or codes something. A blank source, or NI, UN, OT, is not a defect.
- WRONG_CONCEPT: the source value means something else than the concept.
- WRONG_DOMAIN: the concept's domain does not fit the table, or the concept is not standard.
- UNIT_OR_VALUE: the unit is missing, or the values are impossible for the unit shown.
- TIME: records before birth (negative age) or long after death.
- CONTRADICTION: a drug or lab result that nearly always means a disease, and no diagnosis of that disease on any line. Many drugs have several uses: when unsure, do not report.

Rules: a source value that is only a code is normal when a sensible concept was found. Do not judge the care. A clean record is common: then return no findings.
Put lines with the same defect and the same cause in one finding. In "reason", at most 25 words. In "search", for UNMAPPED and WRONG_CONCEPT, the plain medical name of the right concept, otherwise "".
"diabetes_drug": true if any line is a drug for diabetes."""


class Unusable(Exception):
    """An answer that cannot be read. Holds why, in numbers only: never any of its text."""

    def __init__(self, choice, tokens):
        t = choice["message"].get("content") or ""
        blank = 100 * sum(c.isspace() for c in t) / max(len(t), 1)
        self.tokens = tokens
        super().__init__(f"answer {'cut off at the token limit' if choice.get('finish_reason') == 'length' else 'is not valid JSON'}, "
                         f"{'mostly blank space' if blank > 50 else 'mostly text'}")


def ask(url, model, messages, schema, max_tokens, timeout=300):
    body = {"model": model, "messages": messages, "temperature": 0, "seed": 1, "max_tokens": max_tokens,
            "chat_template_kwargs": {"enable_thinking": False},
            "response_format": {"type": "json_schema", "json_schema": {"name": "answer", "schema": schema}}}
    req = urllib.request.Request(url + "/chat/completions", json.dumps(body).encode(), {"Content-Type": "application/json"})
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=timeout) as r:
        d = json.load(r)
    u = d.get("usage") or {}
    try:
        ans = json.loads(d["choices"][0]["message"]["content"])
    except (TypeError, ValueError):
        raise Unusable(d["choices"][0], (u.get("prompt_tokens", 0), u.get("completion_tokens", 0))) from None
    return ans, u.get("prompt_tokens", 0), u.get("completion_tokens", 0)


def schema(rs):
    f = {"type": {"type": "string", "enum": TYPES}, "lines": {"type": "array", "items": {"type": "string", "enum": rs}, "minItems": 1, "maxItems": 15},
         "reason": {"type": "string", "maxLength": 250}, "search": {"type": "string", "maxLength": 80}}
    obj = lambda p: {"type": "object", "properties": p, "required": list(p), "additionalProperties": False}
    return obj({"diabetes_drug": {"type": "boolean"}, "findings": {"type": "array", "maxItems": 10, "items": obj(f)}})


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dir", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--model", required=True)
    ap.add_argument("--url", default="http://127.0.0.1:8000/v1")
    ap.add_argument("--workers", type=int, default=16)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--max-minutes", type=float, default=60)
    a = ap.parse_args(argv)
    if not re.match(r"http://(127\.0\.0\.1|localhost)[:/]", a.url):
        sys.exit("the model must run on this machine (127.0.0.1)")
    a.out.mkdir(parents=True, exist_ok=True)
    out, t0, lock = a.out / "answers.jsonl", time.time(), threading.Lock()
    done = {json.loads(x)["case"] for x in out.read_text(encoding="utf-8").splitlines()} if out.exists() else set()
    todo = [json.loads(x) for x in open(a.dir / "cases.jsonl", encoding="utf-8")]
    total = len(todo)
    todo = [c for c in (todo[:a.limit] if a.limit else todo) if c["case"] not in done]
    con = duckdb.connect()
    con.execute(f"""CREATE TABLE v AS SELECT concept_id, concept_name, lower(concept_name) AS low, domain_id, vocabulary_id
        FROM read_parquet('{(a.dir / 'concept.parquet').as_posix()}')""")
    stats = Counter()

    def search(text, table):
        words = list(dict.fromkeys(re.findall(r"[a-z0-9.]{3,}", text.lower())))[:8]
        if not words:
            return []
        score = " + ".join(["CAST(contains(low, ?) AS INTEGER)"] * len(words))
        cur = con.cursor()
        return cur.execute(f"""SELECT concept_id, concept_name FROM (SELECT *, {score} AS s FROM v WHERE domain_id = ?) WHERE s > 0
            ORDER BY s DESC, low = ? DESC, length(low), concept_id LIMIT 10""", [*words, table, text.lower()]).fetchall()

    def one(c):
        by = {x["r"]: x for x in c["lines"]}
        head = f"{len(by)} lines" + (f" ({c['hidden']} less frequent ones left out)" if c["hidden"] else "") + ". Ages in years, 90 means 90 or older."
        ans, p, g = ask(a.url, a.model, [{"role": "system", "content": SYSTEM}, {"role": "user", "content": head + "\n" + "\n".join(map(line_text, c["lines"]))}],
                        schema(list(by)), 2500)
        for f in ans["findings"]:
            f["suggested"] = None
            if f["type"] in ("UNMAPPED", "WRONG_CONCEPT") and f["search"]:
                x = by[f["lines"][0]]
                found = search(f["search"], x["table"])
                if found:
                    opts = "\n".join(f"{i}: {n}" for i, n in found)
                    q = f"Table {x['table']}, source value: {x['source']}\nLooking for: {f['search']}\nWhich concept means the same? Answer 0 if none does.\n{opts}"
                    got, p2, g2 = ask(a.url, a.model, [{"role": "user", "content": q}], {"type": "object", "properties": {"concept_id":
                                      {"type": "integer", "enum": [0] + [i for i, _ in found]}}, "required": ["concept_id"], "additionalProperties": False}, 50)
                    f["suggested"], p, g = got["concept_id"], p + p2, g + g2
        return {"case": c["case"], **ans}, p, g

    def safe(c):
        for k in range(2):
            try:
                return one(c)
            except Unusable as exc:  # the same question gives the same answer, so no second try
                return None, str(exc), exc.tokens
            except Exception as exc:  # counted and shown by kind, never with its text: it may hold patient records
                err = type(exc).__name__ + (f" {exc.code}" if hasattr(exc, "code") else "")
        return None, err, (0, 0)

    stopped, it = False, iter(todo)
    with ThreadPoolExecutor(a.workers) as pool, open(out, "a", encoding="utf-8") as fh:
        running = {pool.submit(safe, c) for _, c in zip(range(a.workers), it)}
        while running:
            ready, running = wait(running, return_when=FIRST_COMPLETED)
            for r in ready:
                ans, p, g = r.result()
                if ans is None:
                    stats["failed"] += 1
                    stats[f"failed: {p}"] += 1
                    stats["prompt"] += g[0]
                    stats["generated"] += g[1]
                else:
                    stats["ok"] += 1
                    stats["prompt"] += p
                    stats["generated"] += g
                    fh.write(json.dumps(ans) + "\n")
                    fh.flush()
                if stats["failed"] >= 10 and stats["failed"] > stats["ok"]:
                    stopped = True
                if time.time() - t0 > a.max_minutes * 60:
                    stopped = True
                nxt = None if stopped else next(it, None)
                if nxt is not None:
                    running.add(pool.submit(safe, nxt))
    sec = time.time() - t0
    left = total - len(done) - stats["ok"]
    print(f"{stats['ok']} cases answered, {stats['failed']} failed, {left} of {total} left, {sec / 60:.1f} minutes")
    print(f"{stats['prompt']} prompt and {stats['generated']} generated tokens; {(stats['prompt'] + stats['generated']) / sec:.0f} tokens per second")
    for k in stats:
        if k.startswith("failed: "):
            print(f"{k}: {stats[k]}")
    if stats["ok"] and left:
        print(f"projected for the rest: {left * sec / stats['ok'] / 60:.0f} minutes")
    if stopped:
        print("STOPPED at a limit; run it again with the same --out to go on")
    return 2 if stopped else 0


if __name__ == "__main__":
    sys.exit(main())
