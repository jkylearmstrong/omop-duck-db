#!/usr/bin/env python3
"""Per-patient agent test, step 3 (Spark): a local model reads one stay at a time and gives a 30-day readmission risk. Standard library only.

    python run_agent.py --cases <folder>/cases_part1.jsonl --out <private folder> --model <served name> --form direct|reasons|review --set dev|held

One call per stay, never an open loop. ``direct`` asks for the risk alone, ``reasons`` for reasons first, ``review`` shows another model's risk
and asks for a final one. Held-out stays need ``--frozen`` (written by score_agent.py): it holds the chosen form and the hash of the prompts,
so nothing can be changed after the choice. Finished stays are skipped on a restart. Only totals are printed, never patient text.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import threading
import time
import urllib.request
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

ROLE = """You estimate the risk that an adult with diabetes has an unplanned return to hospital within 30 days after discharge.
You read one record: the patient's background, the last test results of the stay, and what happened on each day until discharge.
Values are in conventional US units, temperature in degrees Celsius. "In range", "high" and "low" are against the laboratory's own range.
Something that is not listed was not recorded; that does not prove that it is absent. There are no clinical notes.
Of 100 such patients, about 10 come back within 30 days. Use the whole range: most patients are below 10%, some far above.
Give the risk as a percentage with one decimal."""
PROMPTS = {
    "direct": ROLE + "\nAnswer with the risk only.",
    "reasons": ROLE + "\nFirst name up to three facts in this record that raise the risk and up to three that lower it, each in at most 12 words. Then give the risk.",
    "review": ROLE + "\nA statistical model, trained on earlier patients of the same hospitals, has already estimated this patient's risk. It saw the same record. "
              "Review its estimate. First name up to three facts in this record that raise the risk and up to three that lower it, each in at most 12 words. "
              "Then give your final risk: keep the model's estimate unless the record gives you a clear reason to change it.",
}
RISK = {"type": "string", "pattern": r"^(100\.0|[1-9]?[0-9]\.[0-9])$"}
FACTS = {"type": "array", "maxItems": 3, "items": {"type": "string", "maxLength": 120}}


def schema(form: str) -> dict:
    p = {"risk_percent": RISK} if form == "direct" else {"raise": FACTS, "lower": FACTS, "risk_percent": RISK}
    return {"type": "object", "properties": p, "required": list(p), "additionalProperties": False}


def prompt_hash() -> str:
    """Changes when a prompt or an answer form changes."""
    return hashlib.sha256(json.dumps([PROMPTS, {f: schema(f) for f in PROMPTS}], sort_keys=True).encode()).hexdigest()


def ask(url: str, model: str, form: str, case: dict, timeout: float) -> tuple[dict, int, int]:
    text = case["text"] + (f"\n\nThe statistical model's estimate: {case['xgboost']:.1f}%" if form == "review" else "")
    body = {"model": model, "messages": [{"role": "system", "content": PROMPTS[form]}, {"role": "user", "content": text}], "temperature": 0, "seed": 1,
            "max_tokens": 30 if form == "direct" else 500, "chat_template_kwargs": {"enable_thinking": False},
            "response_format": {"type": "json_schema", "json_schema": {"name": "answer", "schema": schema(form)}}}
    req = urllib.request.Request(url + "/chat/completions", json.dumps(body).encode(), {"Content-Type": "application/json"})
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=timeout) as r:
        d = json.load(r)
    u = d.get("usage") or {}
    c = d["choices"][0]
    out = {"case": case["case"], "risk": None}
    try:
        got = json.loads(c["message"]["content"])
        v = float(got["risk_percent"])
        if not 0 <= v <= 100:
            raise ValueError
        out.update(risk=v, **{k: got[k] for k in ("raise", "lower") if k in got})
    except (TypeError, ValueError, KeyError):  # the same question gives the same answer: recorded as unreadable, not asked again
        out["why"] = "cut off" if c.get("finish_reason") == "length" else "not in the asked form"
    return out, u.get("prompt_tokens", 0), u.get("completion_tokens", 0)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--cases", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--model", required=True)
    ap.add_argument("--form", required=True, choices=[*PROMPTS, "chosen"], help="chosen: the form named in --frozen")
    ap.add_argument("--set", required=True, choices=("dev", "held"))
    ap.add_argument("--frozen", type=Path)
    ap.add_argument("--url", default="http://127.0.0.1:8000/v1")
    ap.add_argument("--workers", type=int, default=16)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--max-minutes", type=float, default=45)
    ap.add_argument("--timeout", type=float, default=300)
    a = ap.parse_args(argv)
    if not re.match(r"http://(127\.0\.0\.1|localhost)[:/]", a.url):
        ap.error("the model must run on this machine (127.0.0.1)")
    form = a.form
    if a.set == "held":
        if not a.frozen:
            ap.error("held-out stays need --frozen")
        fz = json.loads(a.frozen.read_text(encoding="utf-8"))
        if fz["prompts_sha256"] != prompt_hash():
            sys.exit("the prompts are not the frozen ones. Nothing was asked.")
        if fz["model"] != a.model:
            sys.exit("the model is not the frozen one. Nothing was asked.")
        form = fz["form"] if form == "chosen" else form
        if form not in (fz["form"], "review"):
            sys.exit("this form was not chosen. Nothing was asked.")
    elif form in ("review", "chosen"):
        ap.error("the earlier stays have no risk to review and no chosen form yet")
    a.out.mkdir(parents=True, exist_ok=True)
    out = a.out / f"{a.cases.stem}_{a.set}_{'review' if form == 'review' else 'alone' if a.set == 'held' else form}.jsonl"
    done = {json.loads(x)["case"] for x in out.read_text(encoding="utf-8").splitlines()} if out.exists() else set()
    todo = [c for c in map(json.loads, open(a.cases, encoding="utf-8")) if c["set"] == a.set]
    total = len(todo)
    todo = [c for c in (todo[:a.limit] if a.limit else todo) if c["case"] not in done]
    stats, t0, stop = Counter(), time.time(), threading.Event()

    def one(c):
        err = ""
        for k in range(3):
            if k:
                time.sleep(2 * k)  # a dropped connection: give the server a moment
            try:
                return ask(a.url, a.model, form, c, a.timeout)
            except Exception as exc:  # shown by kind, never with its text: it may hold patient records
                err = type(exc).__name__ + (f" {exc.code}" if hasattr(exc, "code") else "")
        return None, err, 0

    it = iter(todo)
    with ThreadPoolExecutor(a.workers) as pool, open(out, "a", encoding="utf-8") as fh:
        running = {pool.submit(one, c) for _, c in zip(range(a.workers), it)}
        while running:
            ready, running = wait(running, return_when=FIRST_COMPLETED)
            for r in ready:
                ans, p, g = r.result()
                if ans is None:
                    stats["not answered"] += 1
                    stats[f"error: {p}"] += 1
                else:
                    stats["answered" if ans["risk"] is not None else "unreadable"] += 1
                    if "why" in ans:
                        stats[f"unreadable: {ans['why']}"] += 1
                    stats["prompt"] += p
                    stats["generated"] += g
                    fh.write(json.dumps(ans) + "\n")
                    fh.flush()
                bad = stats["not answered"] + stats["unreadable"]
                if (bad >= 10 and bad > stats["answered"]) or time.time() - t0 > a.max_minutes * 60:
                    stop.set()
                nxt = None if stop.is_set() else next(it, None)
                if nxt is not None:
                    running.add(pool.submit(one, nxt))
    sec = max(time.time() - t0, 1e-9)
    n = stats["answered"] + stats["unreadable"]
    left = total - len(done) - n
    print(f"{a.set}, {form}: {stats['answered']} answered, {stats['unreadable']} unreadable, {stats['not answered']} not answered, {left} of {total} left, {sec / 60:.1f} minutes")
    print(f"{stats['prompt']} prompt and {stats['generated']} generated tokens, {(stats['prompt'] + stats['generated']) / sec:.0f} a second")
    for k in stats:
        if k.startswith(("error: ", "unreadable: ")):
            print(f"{k}: {stats[k]}")
    if n and left:
        print(f"projected for the rest of this set: {left * sec / n / 60:.0f} minutes")
    if stop.is_set():
        print("STOPPED at a limit; the same command goes on where it ended")
    return 2 if stop.is_set() else 0


if __name__ == "__main__":
    sys.exit(main())
