# Routing prompt, rules in code and proofs: status on 2026-12-28

**Status: Executed on made-up patients, not reviewed.** No study data was used in any run on this page. It records two attempts to improve a
prompt that did not count as an improvement, what was changed instead, and what the Lean proofs cover. Dates are US Eastern.

## Can a local model improve the routing prompt?

`scripts/validation/nameless_patient/improve_with_computegate.py` (#264) tests the routing prompt on made-up practice patients, gives
[ComputeGate](https://github.com/jkylearmstrong/ComputeGate) the totals, and lets a local model write a new prompt. The best new prompt and the
old one are then compared once on 100 other made-up patients. The verdict is BETTER only if a one-sided test on the patients whose result changed
gives p of 0.05 or less and no route gets worse.

| Local model | Practice: old prompt, best new one | Proof: old prompt | Proof: new prompt | Fixed / broken | p | Verdict |
| --- | --- | --- | --- | --- | --- | --- |
| Qwen3 4B (llama.cpp) | 72, 80 of 100 | 74 of 100 | 75 of 100 | 9 / 8 | 0.5 | **NOT BETTER** |
| `qwen3-coder:30b` (Ollama) | 88, 92 of 100 | 87 of 100 | 91 of 100 | 4 / 0 | 0.062 | **NOT BETTER** |

- The two runs used different made-up patients, so their rows are not a comparison of the two models.
- With the 30B model, every error on the proof patients was a patient with exactly two conditions who was sent to consult, with both prompts. The
  prompts said "three or more".
- No answer held a planted identifier. The default prompt was not changed.

ComputeGate 0.11.0 is its first release with `improve-prompt` and with support for models served by vLLM. These runs used versions from before that
release. Its release notes say that vLLM support has not been tried with a real server.

## What was done instead

- **The count is made in code** (#269): `run_routing.py --route-by code`. The model only fills in the question form of a consult. The default stays
  `--route-by model`, which measures whether a model can follow the rule; a `code` run does not measure that. Tried once with the 4B model on 40
  made-up patients: 21 of 23 forms passed the filter. Not tried with the 30B model.
- **Outreach keeps a promised call** when the person has a newer stay, and **gate 1 of the stay reader** also needs a 95% interval above 0 (#269).

## What the proofs cover

`formal/RoutingRule.lean` and `formal/Outreach.lean` (#269) are checked in CI with the other files in `formal/`. For any language model: a consult
means at least three different conditions, text in the record cannot change the route, and only a fixed sentence with approved conditions can leave.
A newer stay cannot take a promised call off the stays that may be listed.

The proofs are about small models of the rules, not about the Python code, which is tested on made-up patients. They do not show that three is the
right limit or that a question is useful. They also prove two limits of the filter, which are follow-ups FU-04 and FU-05.

## Planned, not run

The stay reader has not been trained. Before a run on the DGX Spark come a rehearsal there with made-up patients, the check in FU-09, and the
maintainer's separate approval to use study stays.

Open points: FU-04 to FU-10 in [`FOLLOW_UPS.md`](../FOLLOW_UPS.md).
