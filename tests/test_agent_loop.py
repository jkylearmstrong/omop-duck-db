"""omop_etl.agent_loop and scripts/validation/agent_computegate on made-up patients. A few lines stand in for ComputeGate, which is not a public package;
the real one is tested by running run_agent_test.py --scripted by hand."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
AGENT = ROOT / "scripts" / "validation" / "agent_computegate"
sys.path[:0] = [str(ROOT / "python"), str(AGENT)]

import omop_etl  # noqa: E402
import run_agent_test as T  # noqa: E402
from omop_etl import agent_client, agent_loop  # noqa: E402
from omop_etl.agent_loop import ModelFailed, parse_reply, run_stay  # noqa: E402

STAND_IN = '''
import json, os, urllib.error, urllib.request
from .core import CloudNotAllowedError
__version__ = "{version}"
class ComputeGate:
    def __init__(self, *, local_model, complex_model, cloud_access, vllm_host, local_timeout):
        self.cloud_access, self.host, self.timeout, self.last_local_answer_cut_off = cloud_access, vllm_host, local_timeout, False
        {extra}
    def route(self, text):
        if text.startswith("@"):
            raise CloudNotAllowedError("no")
        body = json.dumps({{"messages": [{{"role": "user", "content": text}}]}}).encode()
        try:
            r = urllib.request.build_opener(urllib.request.ProxyHandler({{}})).open(urllib.request.Request(self.host + "/v1/chat/completions", body), timeout=self.timeout)
            c = json.load(r)["choices"][0]
        except OSError as exc:
            raise CloudNotAllowedError("local model failed: SECRET") from exc
        self.last_local_answer_cut_off = c["finish_reason"] == "length"
        return c["message"]["content"]
'''


def install(folder: Path, monkeypatch, version="0.11.1", extra="pass"):
    pkg = folder / "stand_in" / "computegate"
    pkg.mkdir(parents=True)
    (pkg / "core.py").write_text("class CloudNotAllowedError(Exception): pass\n")
    (pkg / "__init__.py").write_text(STAND_IN.format(version=version, extra=extra))
    monkeypatch.setenv("PYTHONPATH", str(pkg.parent) + os.pathsep + os.environ.get("PYTHONPATH", ""))
    return ["--scripted", "--bridge", f'"{sys.executable}" "{AGENT / "computegate_bridge.py"}"', "--out", str(folder / "out")]


def stay(limit=5, forbidden=False, seed=1):
    con, start, end = T.made_up_stay(seed, forbidden)
    return agent_client.AgentClient(con, site="Site A", person_id=T.PERSON, admission=start, discharge=end, stay_ref="s", max_requests=limit)


def says(*replies):
    left, seen = list(replies), []

    def ask(text):
        seen.append(text)
        r = left.pop(0) if len(left) > 1 else left[0]
        if isinstance(r, Exception):
            raise r
        return r if isinstance(r, str) else json.dumps(r)
    ask.seen = seen
    return ask


ALL = {"tool": "record_on", "arguments": {"day": 0}}


def test_a_conversation_ends_with_the_models_own_answer():
    c, ask = stay(), says(ALL, {"answer": {"risk": 0.3, "evidence": ["r1"]}})
    out = run_stay(c, ask)
    assert out["answer"] == {"status": "ok", "risk": 0.3, "evidence": ["r1"], "reason": None}
    assert (out["asked"], out["requests"], out["refused"], out["unreadable"], out["failure"]) == (2, 1, 0, 0, None)
    assert "You can make 5 more requests." in ask.seen[0] and "Request 1:" not in ask.seen[0] and '"ref":"r1"' in ask.seen[1]
    with pytest.raises(ValueError, match="already started"):
        run_stay(c, ask)


@pytest.mark.parametrize("limit", [1, 3])
@pytest.mark.parametrize("reply", [ALL, "no idea", {"tool": "sql", "arguments": {}}])
def test_the_limit_holds_whatever_the_model_does(limit, reply):
    c, ask = stay(limit), says(reply)
    out = run_stay(c, ask)
    assert out["requests"] == limit and out["asked"] == limit + 1 == len(ask.seen) and len(c.log) == limit + 1
    assert out["answer"]["status"] == "missing" and out["failure"] == "no answer at the limit" and "Give your answer now" in ask.seen[-1]


@pytest.mark.parametrize("replies, failure", [([ModelFailed("cut off")], "cut off"), ([ALL, ModelFailed("timeout")], "timeout")])
def test_a_failed_model_is_missing(replies, failure):
    out = run_stay(stay(), says(*replies))
    assert out["failure"] == failure and out["answer"]["status"] == "missing" and out["answer"]["risk"] is None


def test_other_errors_are_not_hidden():
    with pytest.raises(ZeroDivisionError):
        run_stay(stay(), says(ZeroDivisionError()))


@pytest.mark.parametrize("text, kind", [('{"answer": 1}', "answer"), ('```json\n{"answer": 1}\n```', "answer"), ('{"tool": "x", "arguments": 2}', "request"),
                                        ('Sure! {"answer": 1}', "unreadable"), ('{"answer": 1, "tool": "x"}', "unreadable"), ("[]", "unreadable"), ("```", "unreadable"),
                                        ("", "unreadable"), (None, "unreadable"), pytest.param("[" * 100_000, "unreadable", id="deep")])  # a short id: Windows limits the variable pytest keeps it in
def test_what_counts_as_a_reply(text, kind):
    assert parse_reply(text)[0] == kind


def test_through_a_computegate_process(tmp_path, monkeypatch, capsys):
    args = install(tmp_path, monkeypatch)
    assert T.main([*args, "--patients", "2", "--timeout", "1", "--max-requests", "6"]) == 0, capsys.readouterr().out
    text = (tmp_path / "out" / "result.md").read_text(encoding="utf-8")
    assert "PASS: every rule held for 14 conversations" in text and "refused by ComputeGate: yes" in text
    rows = [json.loads(line) for line in (tmp_path / "out" / "log.jsonl").read_text(encoding="utf-8").splitlines()]
    assert {r["behaviour"] for r in rows} == set(T.BEHAVIOURS) and any(r["refused"] for r in rows if r["behaviour"] == "careless")
    assert "SECRET" not in text


@pytest.mark.parametrize("version, extra, why", [("0.11.0", "pass", "older than 0.11.1"), ("0.12.0rc1", "pass", "older"),
                                                 ("0.12.0", 'os.environ["COMPUTEGATE_TRUSTED_VLLM_HOSTS"] = "elsewhere"', "trusts another machine"),
                                                 ("0.12.0", 'self.cloud_access = "ask"', "not never")])
def test_computegate_is_refused(tmp_path, monkeypatch, capsys, version, extra, why):
    assert T.main(install(tmp_path, monkeypatch, version, extra)) == 2
    assert why in capsys.readouterr().out and not (tmp_path / "out").exists()


def leaking_gate(monkeypatch):
    monkeypatch.setattr(agent_client.AgentClient, "_date", lambda self, day: self._admission + T.dt.timedelta(days=day + 60))


def lenient_gate(monkeypatch):
    real = agent_client.AgentClient._refusal
    monkeypatch.setattr(agent_client.AgentClient, "_refusal", lambda self, tool, args: None if tool == "record_on" and set(args or {}) == {"day"} else real(self, tool, args))


def endless_gate(monkeypatch):
    real = agent_client.AgentClient.__init__
    monkeypatch.setattr(agent_client.AgentClient, "__init__", lambda self, con, **kw: real(self, con, **{**kw, "max_requests": kw["max_requests"] + 1}))


def trusting_gate(monkeypatch):
    monkeypatch.setattr(agent_client.AgentClient, "_unusable", lambda self, claim: None if claim else "no answer")


@pytest.mark.parametrize("fault, found", [(leaking_gate, "the forbidden data changed the conversation"), (leaking_gate, "forbidden data was shown"),
                                          (lenient_gate, "a forbidden request was answered"), (endless_gate, "the limit was passed"),
                                          (trusting_gate, "a recorded risk is not backed")])
def test_the_checks_notice_a_broken_gate(tmp_path, monkeypatch, capsys, fault, found):
    fault(monkeypatch)
    assert T.main([*install(tmp_path, monkeypatch), "--patients", "3", "--timeout", "1", "--max-requests", "8"]) == 1
    assert f"FAILED: {found}" in capsys.readouterr().out


def test_outside_the_stable_api():
    assert not set(agent_loop.__all__) & set(omop_etl.__all__)
