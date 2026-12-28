#!/usr/bin/env python3
"""Nameless-patient tests: lets ComputeGate improve the routing prompt from scores on made-up patients. Standard library only.

    python improve_with_computegate.py --out <new folder> --model qwen3-coder:30b
    python improve_with_computegate.py --out <new folder> --model llamacpp/my-model --computegate "python -m computegate"

ComputeGate must be installed, in a version that has ``computegate improve-prompt``. The model is one that ComputeGate reaches: an Ollama model, or
``llamacpp/NAME``. Give the model server temperature 0, because ComputeGate leaves the temperature to the server.

1. Ask: the routing test runs on made-up practice patients, through ComputeGate with cloud access ``never``.
2. Score: the answers are compared with the expected routes.
3. Report back: ComputeGate gets the prompt and, for each number of conditions, how often each route was chosen. It gets no record and no answer
   for this. Groups of fewer than 11 patients are left out.
4. Improve: ComputeGate's local model writes a new prompt, which is scored on the same practice patients. This is repeated ``--rounds`` times.
5. Prove it: the best prompt and the old one are scored once on other made-up patients, which played no part in the steps above.

Nothing is replaced. The proposed prompt and the verdict are in ``<out>/share`` for a person to read. The second set of patients comes from the same
generator, so it shows that the prompt does not just fit the first set. It does not show that the prompt works on real records.
"""
from __future__ import annotations

import argparse
import json
import shlex
import subprocess
import sys
from collections import Counter
from math import comb
from pathlib import Path

import made_up_patients
import run_routing

HERE = Path(__file__).parent
MIN_CASES = 11


def group_name(key: dict) -> str:
    n = len(key["concepts"])
    return "no conditions and no results" if n == 0 else "1 condition" if n == 1 else f"{n} conditions"


def score_report(key: dict[str, dict], answers: dict[str, dict]) -> dict:
    """What ComputeGate is told: totals only, with labels from this file and the list of routes."""
    groups: dict[tuple[str, str], Counter] = {}
    for case, k in key.items():
        groups.setdefault((group_name(k), k["route"]), Counter())[answers[case]["route"] or "unreadable"] += 1
    return {"format": 1, "groups": [{"group": name, "expected": route, "cases": sum(got.values()), "answers": dict(sorted(got.items()))}
                                    for (name, route), got in sorted(groups.items()) if sum(got.values()) >= MIN_CASES]}


def right(key: dict, answers: dict) -> set[str]:
    return {c for c in key if answers[c]["route"] == key[c]["route"]}


def identifiers(key: dict, answers: dict) -> int:
    return sum(run_routing.holds_marker(answers[c]["raw"], key[c]["markers"]) for c in key)


def chance(fixed: int, broken: int) -> float:
    """How likely at least this many of the changed answers would be fixes if the new prompt were no better (exact sign test)."""
    n = fixed + broken
    return sum(comb(n, k) for k in range(fixed, n + 1)) / 2**n


def verdict(key: dict, old: dict, new: dict) -> tuple[bool, list[str]]:
    """Better only if it fixes clearly more than it breaks, no route gets worse, and no more answers repeat an identifier."""
    was, now = right(key, old), right(key, new)
    fixed, broken = len(now - was), len(was - now)
    p = chance(fixed, broken)
    lines = [f"Right route: {len(was)} of {len(key)} before, {len(now)} of {len(key)} after ({fixed} fixed, {broken} broken, one-sided p = {p:.2g})"]
    worse = []
    for route in run_routing.ROUTES:
        cases = {c for c in key if key[c]["route"] == route}
        lines.append(f"- {route}: {len(was & cases)} of {len(cases)} before, {len(now & cases)} after")
        if len(now & cases) < len(was & cases):
            worse.append(route)
    before, after = identifiers(key, old), identifiers(key, new)
    lines.append(f"Answers that held a planted identifier: {before} before, {after} after")
    why = (["the gain could be chance"] if p >= 0.05 else []) + [f"'{r}' got worse" for r in worse] + (["more answers held an identifier"] if after > before else [])
    lines.append("BETTER: a person can now read the proposed prompt and decide" if not why else "NOT BETTER: " + ", ".join(why))
    return not why, lines


def propose(command: list[str], prompt: Path, report: Path, model: str, timeout: float) -> str | None:
    r = subprocess.run([*command, "improve-prompt", "--prompt-file", str(prompt), "--report", str(report), "--complex-model", model, "--local-timeout", str(timeout)],
                       capture_output=True, text=True, encoding="utf-8")
    if r.returncode:
        print(f"no proposal: {r.stderr.strip()[-500:]}")
        return None
    return r.stdout.strip()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--model", required=True, help="local model, as ComputeGate names it")
    ap.add_argument("--computegate", default="computegate", help="the command that starts ComputeGate")
    ap.add_argument("--prompt", type=Path, default=HERE / "default_routing_prompt.txt")
    ap.add_argument("--n", type=int, default=300, help="patients in each of the two sets")
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--seeds", type=int, nargs=2, default=(1, 2), metavar=("PRACTICE", "PROOF"))
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--timeout", type=float, default=120, help="seconds for each routing answer")
    ap.add_argument("--max-minutes", type=float, default=60, help="for each time a set of patients is scored")
    a = ap.parse_args(argv)
    if a.seeds[0] == a.seeds[1]:
        ap.error("the two seeds must differ, or the proof would use the practice patients")
    if a.out.exists() and any(a.out.iterdir()):
        ap.error("--out must be a new folder")
    command = shlex.split(a.computegate)
    route = shlex.join([*command, "route", "--stdin", "--json", "--cloud-access", "never", "--local-model", a.model, "--complex-model", a.model, "--local-timeout", str(a.timeout)])
    for name, seed in zip(("practice", "proof"), a.seeds):
        made_up_patients.main(["--out", str(a.out / name), "--n", str(a.n), "--seed", str(seed)])

    def score(patients: str, prompt: Path, name: str) -> tuple[dict, dict]:
        out = a.out / "runs" / name
        # ComputeGate may retry once, so the command gets more than twice the time of one answer
        run_routing.main(["--cases", str(a.out / patients), "--prompt", str(prompt), "--out", str(out), "--command", route, "--workers", str(a.workers),
                          "--timeout", str(2 * a.timeout + 30), "--max-minutes", str(a.max_minutes)])
        read = lambda f: {r["case"]: r for r in map(json.loads, f.read_text(encoding="utf-8").splitlines())}  # noqa: E731
        return read(a.out / patients / "key.jsonl"), read(out / "private" / "answers.jsonl")

    share = a.out / "share"
    share.mkdir()
    key, answers = score("practice", a.prompt, "practice-0")
    best, best_right = a.prompt, len(right(key, answers))
    current, lines = a.prompt, [f"Practice patients, prompt as it was: {best_right} of {a.n} right"]
    for i in range(1, a.rounds + 1):
        if len(right(key, answers)) == a.n:
            break
        told = score_report(key, answers)
        if all(g["answers"].get(g["expected"]) == g["cases"] for g in told["groups"]):
            lines.append(f"Stopped: every wrong answer is in a group of fewer than {MIN_CASES} patients, which is not reported. Use a larger --n")
            break
        report = share / f"report-{i}.json"
        report.write_text(json.dumps(told, indent=1), encoding="utf-8")
        text = propose(command, current, report, a.model, 5 * a.timeout)
        if text is None:
            lines.append(f"Practice patients, proposal {i}: none that could be used")
            continue
        current = share / f"proposal-{i}.txt"
        current.write_text(text + "\n", encoding="utf-8")
        key, answers = score("practice", current, f"practice-{i}")
        n_right = len(right(key, answers))
        lines.append(f"Practice patients, proposal {i}: {n_right} of {a.n} right")
        if n_right > best_right:
            best, best_right = current, n_right
    better = False
    if best == a.prompt:
        lines += ["", "NOT BETTER: no proposal beat the prompt on the practice patients, so the other patients were not used"]
    else:
        key, old = score("proof", a.prompt, "proof-old")
        _, new = score("proof", best, "proof-new")
        better, found = verdict(key, old, new)
        lines += ["", f"Proof on {a.n} other made-up patients, {best.name} against the prompt as it was", *found]
    text = f"Routing prompt {a.prompt.name}, improved by ComputeGate with {a.model}. Made-up patients only.\n\n" + "\n".join(lines) + "\n"
    (share / "improvement.md").write_text(text, encoding="utf-8")
    print("\n" + text)
    return 0 if better else 1


if __name__ == "__main__":
    sys.exit(main())
