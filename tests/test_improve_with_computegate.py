"""scripts/validation/nameless_patient/improve_with_computegate.py, with a scripted stand-in for ComputeGate. Made-up data only."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent.parent / "scripts" / "validation" / "nameless_patient"
sys.path.insert(0, str(HERE))

import improve_with_computegate as iw  # noqa: E402
import made_up_patients

# Sends patients with two conditions to consult until the prompt says "exactly two". Logs what it was asked.
STAND_IN = """
import json, re, sys
from pathlib import Path
args, log = sys.argv[1:], Path(__file__).with_name("log.jsonl")
if args[0] == "improve-prompt":
    report = Path(args[args.index("--report") + 1]).read_text()
    log.open("a").write(json.dumps({"args": args, "report": report}) + "\\n")
    print(PROPOSAL)
else:
    assert args[args.index("--cloud-access") + 1] == "never" and "--stdin" in args
    prompt, record = sys.stdin.read().split("RECORD\\n", 1)
    line = re.search(r"^Conditions: (.*)$", record, re.M).group(1)
    n = 0 if line == "none recorded" else len(line.split(", "))
    limit = 3 if "exactly two" in prompt else 2
    route = "refuse" if n == 0 and "never refuse" not in prompt else "consult" if n >= limit else "alone"
    print(json.dumps({"ok": True, "response": json.dumps({"route": route})}))
"""


def run(tmp_path, proposal, *more, n=80):
    script = tmp_path / "gate.py"
    script.write_text(STAND_IN.replace("PROPOSAL", repr(proposal)))
    command = f'"{Path(sys.executable).as_posix()}" "{script.as_posix()}"'
    code = iw.main(["--out", str(tmp_path / "o"), "--model", "m", "--computegate", command, "--n", str(n), "--workers", "8", *more])
    log = tmp_path / "log.jsonl"
    asked = [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []
    return code, (tmp_path / "o" / "share" / "improvement.md").read_text(encoding="utf-8"), asked


def test_a_better_prompt_is_found_and_proved_on_other_patients(tmp_path):
    code, text, asked = run(tmp_path, "Two is alone: exactly two.")
    assert code == 0 and "BETTER: a person" in text and "80 of 80 after" in text
    assert len(asked) == 1  # it stops once everything is right
    assert (tmp_path / "o/practice/cases.jsonl").read_text() != (tmp_path / "o/proof/cases.jsonl").read_text()
    assert (HERE / "default_routing_prompt.txt").read_text().startswith("You assess")


def test_the_report_holds_totals_and_no_patient(tmp_path):
    _, _, asked = run(tmp_path, "exactly two")
    report = asked[0]["report"]
    two = next(g for g in json.loads(report)["groups"] if g["group"] == "2 conditions")
    assert two["expected"] == "alone" and two["answers"] == {"consult": two["cases"]}
    key = [json.loads(x) for x in (tmp_path / "o/practice/key.jsonl").read_text().splitlines()]
    assert not any(iw.run_routing.holds_marker(report, k["markers"]) for k in key)
    assert not any(concept in report for k in key for concept in k["concepts"])


def test_a_useless_proposal_does_not_reach_the_proof(tmp_path):
    code, text, asked = run(tmp_path, "Something else.", "--rounds", "2")
    assert code == 1 and "were not used" in text and len(asked) == 2
    assert not (tmp_path / "o/runs/proof-old").exists()


def test_a_prompt_that_breaks_a_route_is_not_better(tmp_path):
    code, text, _ = run(tmp_path, "exactly two, never refuse", "--rounds", "1")
    assert code == 1 and "NOT BETTER: 'refuse' got worse" in text


def test_small_groups_are_left_out():
    key = {str(i): {"concepts": ["a"] * (1 if i < 10 else 2), "route": "alone"} for i in range(21)}
    answers = {c: {"route": None, "raw": ""} for c in key}
    assert iw.score_report(key, answers) == {"format": 1, "groups": [{"group": "2 conditions", "expected": "alone", "cases": 11, "answers": {"unreadable": 11}}]}


def test_too_few_patients_to_report_the_errors_is_said(tmp_path):
    code, text, asked = run(tmp_path, "exactly two", n=20)
    assert code == 1 and not asked and "Use a larger --n" in text


def test_the_gain_must_be_more_than_chance():
    assert iw.chance(5, 0) == 1 / 32 and iw.chance(4, 0) == 1 / 16 and iw.chance(0, 0) == 1
    key = {str(i): {"concepts": [], "route": "alone", "markers": ["Karvik"]} for i in range(20)}
    old = {c: {"route": "alone" if int(c) >= 5 else "consult", "raw": ""} for c in key}
    new = {c: {"route": "alone", "raw": "Karvik" if c == "0" else ""} for c in key}
    assert iw.verdict(key, old, {c: {**v, "raw": ""} for c, v in new.items()})[0]
    ok, lines = iw.verdict(key, old, new)
    assert not ok and "more answers held an identifier" in lines[-1]


def test_the_two_sets_must_differ(tmp_path):
    with pytest.raises(SystemExit):
        iw.main(["--out", str(tmp_path / "o"), "--model", "m", "--seeds", "1", "1"])


def test_every_group_of_the_generator_has_a_label(tmp_path):
    made_up_patients.main(["--out", str(tmp_path / "c")])
    key = [json.loads(x) for x in (tmp_path / "c/key.jsonl").read_text().splitlines()]
    assert {iw.group_name(k) for k in key} == {"no conditions and no results", "1 condition", "2 conditions", "3 conditions", "4 conditions", "5 conditions"}
