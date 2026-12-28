#!/usr/bin/env python3
"""Nameless-patient tests: the filter between a patient's local agent and an outside model. Standard library only, no network code.

The agent never writes the text that leaves. It fills in a form, ``{"question_type": ..., "concepts": [...]}``, and this file writes the question
from a fixed sentence. A form passes only if

* it has these two fields and nothing else,
* the question type and every concept are, letter for letter, on the lists of ``question_form.json``,
* it names one to three different concepts, and at least 11 patients have all of them. Count them on earlier patients, never on the stays being scored.

What passes goes into an outbox: equal questions are merged, each gets a random number, and the order is shuffled. ``outbox.jsonl`` holds only
number and text, and is what a person reads before anything is sent. Which patient asked what, and every blocked form, stay in the private folder.

Limits: the filter controls the words. It cannot hide that a question was asked at all, and with few patients that alone can say something.
Sending is not part of this file, on purpose.
"""
from __future__ import annotations

import hashlib
import json
import secrets
from collections import Counter
from datetime import datetime, timezone
from itertools import combinations
from pathlib import Path
from typing import Any, Iterable

FORM = Path(__file__).with_name("question_form.json")
FIELDS = {"question_type", "concepts"}


class Blocked(ValueError):
    """The form may not leave. The message is a fixed reason and never repeats what the agent wrote."""


def load_form(path: Path = FORM) -> dict:
    form = json.loads(Path(path).read_text(encoding="utf-8"))
    if form["min_patients"] < 11:
        raise ValueError("min_patients must be at least 11")
    for text in form["questions"].values():
        if text.count("{concepts}") != 1:
            raise ValueError("each question needs {concepts} exactly once")
    return form


def count_combinations(patients: Iterable[Iterable[str]], form: dict) -> Counter:
    """In how many patients each set of one to ``max_concepts`` approved concepts occurs. One entry per patient, not per stay."""
    allowed, out = set(form["concepts"]), Counter()
    for concepts in patients:
        have = sorted(allowed & set(concepts))
        for n in range(1, form["max_concepts"] + 1):
            out.update(frozenset(c) for c in combinations(have, n))
    return out


def check(answer: Any, form: dict, counts: Counter) -> str:
    """The question for this form, or :class:`Blocked`."""
    if not isinstance(answer, dict):
        raise Blocked("not a form")
    if set(answer) != FIELDS:
        raise Blocked("fields missing" if set(answer) < FIELDS else "extra or wrong fields")
    kind, concepts = answer["question_type"], answer["concepts"]
    if not isinstance(kind, str) or kind not in form["questions"]:
        raise Blocked("question type not on the list")
    if not isinstance(concepts, list) or not concepts:
        raise Blocked("no concepts")
    if any(not isinstance(c, str) or c not in form["concepts"] for c in concepts):
        raise Blocked("concept not on the list")
    if len(set(concepts)) != len(concepts) or len(concepts) > form["max_concepts"]:
        raise Blocked("repeated or too many concepts")
    if counts[frozenset(concepts)] < form["min_patients"]:
        raise Blocked("too few patients with this combination")
    order = [c for c in form["concepts"] if c in concepts]  # always the list's order: the agent's order would be a free channel
    words = order[0] if len(order) == 1 else ", ".join(order[:-1]) + " and " + order[-1]
    return form["questions"][kind].format(concepts=words)


class Outbox:
    """Collects forms, then writes the merged questions (``share``) and the logs (``private``)."""

    def __init__(self, form: dict, counts: Counter):
        self.form, self.counts = form, counts
        self.passed: dict[str, list[str]] = {}
        self.blocked: list[dict] = []

    def submit(self, case: str, answer: Any) -> str | None:
        """The question if it passed. A blocked form is kept for the private log."""
        try:
            text = check(answer, self.form, self.counts)
        except Blocked as why:
            self.blocked.append({"case": case, "why": str(why), "answer": answer})
            return None
        self.passed.setdefault(text, []).append(case)
        return text

    def write(self, share: Path, private: Path) -> list[dict]:
        share, private = Path(share), Path(private)
        if share.resolve() == private.resolve():
            raise ValueError("the outbox and the private log must be two folders")
        for d in (share, private):
            d.mkdir(parents=True, exist_ok=True)
        if (share / "outbox.jsonl").exists():
            raise FileExistsError("there is an outbox already. Nothing was written.")
        ids: set[str] = set()
        while len(ids) < len(self.passed):
            ids.add(secrets.token_hex(8))
        questions = [{"id": i, "text": t} for i, t in zip(ids, self.passed)]
        secrets.SystemRandom().shuffle(questions)
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        _lines(share / "outbox.jsonl", questions)
        _lines(private / "asked_by.jsonl", ({"id": q["id"], "time": now, "sha256": hashlib.sha256(q["text"].encode()).hexdigest(),
                                             "cases": self.passed[q["text"]]} for q in questions))
        _lines(private / "blocked.jsonl", ({"time": now, **b} for b in self.blocked))
        return questions


def _lines(path: Path, rows: Iterable[dict]) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        fh.writelines(json.dumps(r) + "\n" for r in rows)
