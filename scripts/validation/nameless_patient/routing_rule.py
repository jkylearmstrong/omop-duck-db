"""Nameless-patient tests: the route as a rule in code, for ``run_routing.py --route-by code``. Standard library only.

In tests on made-up patients, language models kept sending patients with two conditions to consult, also when the prompt said "three or more".
Counting needs no model. The limit is a rule of this test, not a clinical standard.
``formal/RoutingRule.lean`` proves the rule's properties for a model of it, not for this code.

``route`` takes the conditions themselves. With real data, give it distinct conditions from the coded tables, never a count read from free text.
``read_record`` reads the made-up record text only.
"""
from __future__ import annotations

import re
from typing import Collection

CONSULT_FROM = 3  # different conditions


def route(conditions: Collection[str], has_results: bool) -> str:
    """``refuse`` without any condition or result, ``consult`` from :data:`CONSULT_FROM` different conditions on, otherwise ``alone``."""
    if isinstance(conditions, str):
        raise TypeError("conditions must be a list of names, not one text")
    n = len({" ".join(c.split()).casefold() for c in conditions} - {""})
    return "consult" if n >= CONSULT_FROM else "alone" if n or has_results else "refuse"


def read_record(text: str) -> tuple[list[str], bool]:
    """``(conditions, has_results)`` of a made-up record. A record without exactly one line of each kind is an error, never a guess."""
    found = []
    for name in ("Conditions", "Last results"):
        lines = re.findall(rf"^{name}:[ \t]*(.*?)[ \t]*$", text, re.M)
        if len(lines) != 1 or not lines[0]:
            raise ValueError(f"a record needs exactly one filled line '{name}:'")
        found.append(lines[0])
    return [] if found[0] == "none recorded" else found[0].split(", "), found[1] != "none recorded"
