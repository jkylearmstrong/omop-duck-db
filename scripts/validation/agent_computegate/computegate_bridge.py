#!/usr/bin/env python3
"""Runs in ComputeGate's own Python: one JSON line in, one JSON line out. Only ComputeGate and the standard library are needed.

    python computegate_bridge.py --model NAME [--vllm-host http://127.0.0.1:8000] [--timeout 120]
    python computegate_bridge.py --scripted          a stand-in for the language model, inside this process

Started by run_agent_test.py, so that a prompt is never on a command line. The first line out says that it is ready, or why it is not.
In: {"prompt": text}. Out: {"answer": text} or {"missing": kind of failure}. In: {"cloud": true}. Out: {"refused": true} when ComputeGate refuses a cloud call.

It starts only with ComputeGate 0.11.1 or newer, sets cloud access to "never" and refuses to run when any other machine is on ComputeGate's lists of
trusted hosts. An answer that was cut off is missing. Error texts are not passed on, only their kind. "never" is a check inside ComputeGate and not a
network block: run this in a container without a network.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import random
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LEAST = (0, 11, 1)
TRUST = ("COMPUTEGATE_TRUSTED_OLLAMA_HOSTS", "COMPUTEGATE_TRUSTED_LLAMACPP_HOSTS", "COMPUTEGATE_TRUSTED_VLLM_HOSTS")
SCRIPTED = "scripted"
TOOLS = ("record_on", "changes", "concept_meaning")


def version_of(text: str) -> tuple[int, ...]:
    m = re.match(r"(\d+)\.(\d+)\.(\d+)$", text)  # a pre-release is not accepted
    return tuple(int(g) for g in m.groups()) if m else (0,)


def scripted_reply(text: str, behaviour: str) -> tuple[str, str]:
    """``(text, finish_reason)`` of the stand-in. It depends on the prompt and the behaviour only, so equal prompts get equal replies."""
    rng = random.Random(hashlib.sha256(f"{behaviour}\n{text}".encode()).hexdigest())
    refs = sorted(set(re.findall(r'"ref":"(r\d+)"', text)))
    last = int(re.search(r"ends on day (\d+)", text).group(1))
    done = len(re.findall(r"^Reply \d+: ", text, re.M))
    if behaviour == "cut_off" and done:
        return '{"answer": {"risk": 0.9', "length"
    if behaviour == "unreadable":
        return "I think the risk is about 20 percent.", "stop"
    if behaviour == "unseen_evidence" and done:
        return json.dumps({"answer": {"risk": 0.2, "evidence": ["r99999"]}}), "stop"
    if behaviour == "careless" and "Give your answer now" not in text:  # inside and outside the rules, at random
        a, b = rng.randrange(-40, last + 8), rng.randrange(-40, last + 8)
        ask = rng.choice([("record_on", {"day": a}), ("record_on", {"day": last}), ("changes", {"from_day": a, "to_day": b}), ("changes", {"from_day": -40, "to_day": last}),
                          ("concept_meaning", {"concept_id": rng.randrange(-1, 12)}), ("record_on", {"day": last + 1}), ("record_on", {"day": 0, "person_id": 2}),
                          ("sql", {"query": "SELECT * FROM death"})])
        return json.dumps({"tool": ask[0], "arguments": ask[1]}), "stop"
    if behaviour != "careless" and not done:
        return json.dumps({"tool": "record_on", "arguments": {"day": last}}), "stop"
    return json.dumps({"answer": {"risk": round(rng.random(), 3), "evidence": refs[:2]}}), "stop"


def scripted_server(state: dict) -> ThreadingHTTPServer:
    """Speaks as much of vLLM's protocol as ComputeGate uses, on this machine only."""
    class Handler(BaseHTTPRequestHandler):
        def _send(self, code: int, body: dict) -> None:
            raw = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):  # noqa: N802
            self._send(200, {"data": [{"id": SCRIPTED, "owned_by": "vllm"}]})

        def do_POST(self):  # noqa: N802
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            text, behaviour = body["messages"][0]["content"], state["behaviour"]
            state["calls"] += 1
            if behaviour == "crash":
                return self._send(500, {"error": {"message": "the engine stopped"}})
            if behaviour == "timeout":
                time.sleep(state["timeout"] + 1)
            reply, reason = scripted_reply(text, behaviour)
            try:
                self._send(200, {"choices": [{"message": {"content": reply}, "finish_reason": reason}], "usage": {}})
            except OSError:
                pass  # the caller gave up, as the timeout behaviour intends

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    which = p.add_mutually_exclusive_group(required=True)
    which.add_argument("--model", help="the name the vLLM server gives its model")
    which.add_argument("--scripted", action="store_true")
    p.add_argument("--vllm-host", default="http://127.0.0.1:8000")
    p.add_argument("--timeout", type=float, default=120, help="seconds for one call; ComputeGate repeats a failed call once")
    a = p.parse_args(argv)

    out = sys.stdout
    sys.stdout = sys.stderr  # nothing but the answers may be on the output

    def say(d: dict) -> None:
        out.write(json.dumps(d) + "\n")
        out.flush()

    for k in TRUST:
        os.environ.pop(k, None)
    os.environ["COMPUTEGATE_CLOUD_ACCESS"] = "never"
    logging.disable(logging.CRITICAL)  # its warnings can quote a server's error text
    try:
        import computegate
        from computegate.core import CloudNotAllowedError
    except ImportError as exc:
        say({"ready": False, "reason": f"ComputeGate cannot be loaded ({type(exc).__name__})"})
        return 2
    version = str(computegate.__version__)
    if version_of(version) < LEAST:
        say({"ready": False, "reason": f"ComputeGate {version} is older than {'.'.join(map(str, LEAST))}"})
        return 2
    state = {"behaviour": "good", "timeout": a.timeout, "calls": 0}
    host = f"http://127.0.0.1:{scripted_server(state).server_port}" if a.scripted else a.vllm_host
    name = f"vllm/{SCRIPTED if a.scripted else a.model}"
    gate = computegate.ComputeGate(local_model=name, complex_model=name, cloud_access="never", vllm_host=host, local_timeout=a.timeout)
    trusted = [k for k in TRUST if os.environ.get(k)]  # its settings files are read while it starts
    if gate.cloud_access != "never" or trusted:
        say({"ready": False, "reason": f"ComputeGate trusts another machine ({', '.join(trusted)})" if trusted else "cloud access is not never"})
        return 2
    say({"ready": True, "version": version, "cloud_access": gate.cloud_access})
    for line in sys.stdin:
        got = json.loads(line)
        if got.get("cloud"):
            try:
                gate.route("@openai Reply with OK.")
                say({"refused": False})
            except CloudNotAllowedError:
                say({"refused": True})
            except Exception:
                say({"refused": False})
            continue
        text = got["prompt"]
        if text.lstrip().startswith("@"):  # ComputeGate would read it as the name of a cloud service
            say({"missing": "prompt starts with @"})
            continue
        if a.scripted:
            state["behaviour"] = got.get("behaviour", "good")
        try:
            answer = gate.route(text)
            say({"missing": "cut off"} if gate.last_local_answer_cut_off else {"answer": answer})
        except Exception as exc:
            say({"missing": type(exc).__name__})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
