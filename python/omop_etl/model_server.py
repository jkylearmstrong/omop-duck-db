"""Model server: one patient in, one object per registered model out (experimental, outside the 1.0.0 API).

A single process on this computer that loads models from a :mod:`omop_etl.registry` and answers JSON requests::

    export OMOP_MODEL_SERVER_TOKEN=$(python -c "import secrets; print(secrets.token_urlsafe(32))")
    omop-duckdb model-server --registry <registry> --log <file>

==========================  ==========================================================================================
Request                     Answer
==========================  ==========================================================================================
``GET /health``             versions and the models in memory
``GET /models``             id, role, labels, file hash and headline results; no site results. ``?family=tree&track=deep``
                            picks by the labels of :mod:`omop_etl.model_labels`
``POST /score/patient``     one stay in; one object per registered model out, whatever happened to it
``POST /score``             many stays, one model (``model_id`` or ``"champion"``)
``POST /load``, ``/unload`` load a model early, or free its memory
==========================  ==========================================================================================

Rules: risks only, never a tier, a flag or a recommendation. Every answer names the model, its role and its fingerprint; research models answer
only with ``allow_research``. The registry is read at every request, so a promotion or rollback applies at once. An input group that was left out was *not supplied* and is never treated as empty.

Missing-data rule, for comparing models (shadow scoring) and for every other request: a model that fails, lacks an input or may not score has
``risk: null``, a ``status`` other than ``ok`` and a ``reason``. Its risk is missing. It is never the champion's or another model's risk, and there is
no setting that changes this. A comparison has to count such stays as missing for that model and not fill them. A caller that wants to fall back
to the champion asks for the champion, and the answer then says so. ``POST /score`` gives an error when its one model cannot score at all.

Privacy: it listens on localhost only, always needs the token, blocks outgoing connections of its Python code (a library written in another
language could bypass that: add a firewall rule), and logs totals only. Neither the log nor an error message holds a value of a request.
Only with ``--records <folder>`` does it keep each stay with every model's response, in a private folder (:mod:`omop_etl.model_records`).

It is not a tool for language models: patients' risks would enter a model's conversation.
"""

from __future__ import annotations

import hmac
import json
import math
import os
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.parse import parse_qs

import numpy as np

from omop_etl.model_labels import LabelError, check_filters, labels_of, matches

__all__ = ["ModelServerError", "ModelService", "make_server", "serve", "block_outgoing_connections", "build_stay", "score_patient", "TOKEN_ENV"]

TOKEN_ENV = "OMOP_MODEL_SERVER_TOKEN"
MIN_TOKEN_LENGTH = 32
MAX_BODY = 64 * 1024 * 1024
MAX_STAYS = 10_000
GROUPS = ("features", "encounter_fields", "daily_events", "earlier_visits", "site", "daily_values")
_PAD, _UNK, _SPECIALS = 3, 4, 5
#: a stay with at least this many different events, more than half of them unknown to the model, is not scored
MIN_EVENTS_FOR_UNKNOWN_CHECK, MAX_UNKNOWN_SHARE = 10, 0.5
_NEEDS = {"stay_tokens": "daily_events", "history_tokens": "earlier_visits", "history_days": "earlier_visits", "site": "site", "daily_values": "daily_values"}


class ModelServerError(RuntimeError):
    """A request that cannot be answered. The message never holds a value of the request."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


class _Missing(Exception):
    """Inputs a model needs and did not get."""


class _Refused(Exception):
    """A stay that the model should not score."""


def _number(v: Any) -> float:
    if v is None:
        return math.nan
    try:
        if isinstance(v, (bool, int, float)) and math.isfinite(float(v)):
            return float(v)
    except OverflowError:
        pass
    raise ModelServerError("features, encounter_fields and the days of daily_values must map names to numbers, true, false or null.")


def _check_stay(stay: Any) -> dict[str, Any]:
    """The stay with its numbers as floats; a wrong shape is refused for all models at once."""
    if not isinstance(stay, dict):
        raise ModelServerError("a stay must be an object.")
    if set(stay) - set(GROUPS):
        raise ModelServerError(f"a stay has only these groups: {', '.join(GROUPS)}.")
    out = dict(stay)
    for g in ("features", "encounter_fields"):
        if g in stay:
            if not isinstance(stay[g], dict):
                raise ModelServerError(f"{g} must be an object. Leave a group out when it was not supplied.")
            out[g] = {k: _number(v) for k, v in stay[g].items()}

    def texts(v: Any) -> bool:
        return isinstance(v, list) and all(isinstance(t, str) for t in v)

    if "daily_events" in stay and not (isinstance(stay["daily_events"], list) and all(texts(d) for d in stay["daily_events"])):
        raise ModelServerError("daily_events must be a list with one list of texts per day, from admission.")
    if "earlier_visits" in stay:
        v = stay["earlier_visits"]
        if not (isinstance(v, list) and all(isinstance(x, dict) and set(x) == {"days_before", "events"} and texts(x["events"])
                                            and type(x["days_before"]) is int and 0 <= x["days_before"] <= 40_000 for x in v)):
            raise ModelServerError("earlier_visits must be a list of {days_before: whole number, events: [texts]}.")
    if "daily_values" in stay:
        v = stay["daily_values"]
        if not (isinstance(v, list) and all(isinstance(d, dict) and all(c.isascii() and c.isdigit() for c in d) for d in v)):
            raise ModelServerError("daily_values must be a list with one object per day, from admission: {concept id: value}.")
        out["daily_values"] = [{int(c): _number(x) for c, x in d.items()} for d in v]
    if "site" in stay and not isinstance(stay["site"], str):
        raise ModelServerError("site must be a text.")
    return out


def _known_enough(events: set[str], ids: Mapping[str, int], what: str) -> None:
    if len(events) >= MIN_EVENTS_FOR_UNKNOWN_CHECK and sum(e not in ids for e in events) > MAX_UNKNOWN_SHARE * len(events):
        raise _Refused(f"too_many_unknown_events: the model does not know most of the {what}")


def _day_tokens(days: Sequence[Sequence[str]], shape: tuple[int, int], ids: Mapping[str, int]) -> np.ndarray:
    """As :func:`omop_etl.deep_dataset.extract_intra_stay_tokens`: the first days, each event once a day, in the order of the ids."""
    out = np.full(shape, _PAD, dtype="int64")
    days = days[: shape[0]]
    _known_enough({e for d in days for e in d}, ids, "daily events")
    for i, d in enumerate(days):
        row = sorted(ids.get(e, _UNK) for e in set(d))[: shape[1]]
        out[i, : len(row)] = row
    return out


def _visit_tokens(visits: Sequence[Mapping[str, Any]], shape: tuple[int, int], ids: Mapping[str, int]) -> tuple[np.ndarray, np.ndarray]:
    """As :func:`omop_etl.history.extract_history_tokens`: the most recent visits, oldest first; concepts outside the vocabulary are left out,
    and a visit without any known concept with them."""
    _known_enough({e for v in visits for e in v["events"]}, ids, "events of earlier visits")
    kept = [(v["days_before"], sorted({ids[e] for e in v["events"] if e in ids})) for v in visits]
    kept = sorted((k for k in kept if k[1]), key=lambda k: -k[0])[-shape[0]:]
    tokens, before = np.full(shape, _PAD, dtype="int64"), np.zeros(shape[0], dtype="int64")
    for i, (days, row) in enumerate(kept):
        tokens[i, : len(row[: shape[1]])] = row[: shape[1]]
        before[i] = days
    return tokens, before


def _day_values(days: Sequence[Mapping[int, float]], shape: tuple[int, int], concepts: Sequence[int]) -> np.ndarray:
    """As :func:`omop_etl.daily_values.extract_daily_values`: the first days, the model's concepts, NaN where nothing was measured."""
    given = {c for d in days for c, v in d.items() if not math.isnan(v)}
    if given and not given & set(concepts):
        raise _Refused("no_known_daily_value: the model knows none of the measured concepts")
    out = np.full(shape, np.nan)
    for i, d in enumerate(days[: shape[0]]):
        out[i] = [d.get(c, math.nan) for c in concepts]
    return out


def _vocabulary(path: Path | None) -> dict[str, int]:
    if path is None:
        raise ValueError("no vocabulary")
    words = json.loads(Path(path).read_text(encoding="utf-8"))["tokens"]
    return {w: i for i, w in enumerate(words) if i >= _SPECIALS}  # a text that spells a special token is an unknown event


class _Model:
    """A loaded bundle and what it takes from a stay."""

    def __init__(self, bundle: Any, check: str):
        self.bundle, self.check = bundle, check
        feats = bundle.feature_spec["features"]
        self.group = {f["name"]: "encounter_fields" if f.get("source") == "extra" else "features" for f in feats}
        self.fill = None if bundle.feature_spec.get("missing") == "native" else np.array([float(f["impute"]) for f in feats])
        self.uses = list(dict.fromkeys([*[g for g in GROUPS if g in self.group.values()], *[_NEEDS[n] for n in bundle.needs]]))
        self.stay_ids = _vocabulary(bundle.vocabulary_path) if "stay_tokens" in bundle.needs else {}
        self.visit_ids = _vocabulary(bundle.history_vocabulary_path) if "history_tokens" in bundle.needs else {}

    def inputs(self, stay: Mapping[str, Any]) -> tuple[np.ndarray, dict[str, Any]]:
        """The arrays of one stay (without the row axis)."""
        gone = [f"{g} not supplied" for g in self.uses if g not in stay]
        for g in ("features", "encounter_fields"):
            if g in stay:
                cols = [n for n, where in self.group.items() if where == g and n not in stay[g]]
                if cols:
                    gone.append(f"{g}: {', '.join(cols[:10])}{f' and {len(cols) - 10} more' if len(cols) > 10 else ''} not supplied")
        if "site" in self.uses and "site" in stay and stay["site"] not in (self.bundle.sites or []):
            gone.append("site: the model was not trained on this site")
        if gone:
            raise _Missing("; ".join(gone))
        x = np.array([stay[g][n] for n, g in self.group.items()], dtype="float64")
        more: dict[str, Any] = {}
        if "stay_tokens" in self.bundle.needs:
            more["stay_tokens"] = _day_tokens(stay["daily_events"], self.bundle.token_shape, self.stay_ids)
        if "history_tokens" in self.bundle.needs:
            more["history_tokens"], more["history_days"] = _visit_tokens(stay["earlier_visits"], self.bundle.history_shape, self.visit_ids)
        if "daily_values" in self.bundle.needs:
            more["daily_values"] = _day_values(stay["daily_values"], self.bundle.value_shape, self.bundle.concepts)
        if "site" in self.uses:
            more["site"] = stay["site"]
        return x, more

    def risks(self, rows: Sequence[tuple[np.ndarray, dict[str, Any]]]) -> np.ndarray:
        X = np.vstack([x for x, _ in rows])
        if self.fill is not None:
            X = np.where(np.isnan(X), self.fill, X)
        p = self.bundle.predict_proba(X, inputs={k: np.array([m[k] for _, m in rows], dtype=object if k == "site" else None) for k in rows[0][1]})
        if not (np.isfinite(p).all() and (p >= 0).all() and (p <= 1).all()):
            raise ValueError("a risk is not a probability")
        return p


def _headline(evaluation: Any) -> dict[str, float] | None:
    """The pooled held-out results of a registration record, without sites or subgroups."""
    held = evaluation.get("heldout") if isinstance(evaluation, dict) else None
    row = next((v for k, v in held.items() if k != "champion" and isinstance(v, dict)), None) if isinstance(held, dict) else None
    out = {k: row[k] for k in ("auroc", "brier", "slope") if isinstance(row.get(k), (int, float))} if row else {}
    return out or None


class ModelService:
    """What the server answers, without HTTP. ``log`` is a file for one JSON line of totals per request; ``records`` is a private folder for
    each stay's input and responses (:class:`omop_etl.model_records.ModelRecords`)."""

    def __init__(self, registry: str | Path, *, log: str | Path | None = None, records: str | Path | None = None):
        from omop_etl.model_records import ModelRecords, RecordError
        from omop_etl.registry import load_registry

        self.root, self.log_path = Path(registry), Path(log) if log else None
        if not (self.root / "registry.json").is_file():
            raise ModelServerError("there is no registry.json in this folder.")
        load_registry(self.root)
        try:
            self.records = ModelRecords(records) if records else None
        except RecordError as exc:
            raise ModelServerError(str(exc)) from None
        self._loaded: dict[tuple[str, str], _Model] = {}
        self._lock = threading.RLock()  # one request at a time: models use all cores
        self._log_lock = threading.Lock()

    # -- the registry -------------------------------------------------------------------------------------------------
    def _records(self) -> dict[str, Any]:
        from omop_etl.registry import load_registry

        reg = load_registry(self.root)
        return dict(reg["models"])

    def _model(self, model_id: str, rec: Mapping[str, Any]) -> _Model:
        from omop_etl.registry import load_registered

        key = (model_id, rec["manifest_sha256"])
        if key not in self._loaded:
            self._loaded[key] = _Model(*load_registered(self.root, model_id))
        return self._loaded[key]

    @staticmethod
    def _identity(model_id: str, rec: Mapping[str, Any]) -> dict[str, Any]:
        return {"model_id": model_id, "role": rec["status"], "version": rec.get("version"), "fingerprint": f"sha256:{rec['manifest_sha256']}"}

    @staticmethod
    def _pick(records: Mapping[str, Any], wanted: str) -> str:
        if wanted == "champion":
            wanted = next((k for k, r in records.items() if r["status"] == "champion"), "")
            if not wanted:
                raise ModelServerError("the registry has no champion.", 404)
        if wanted not in records:
            raise ModelServerError("a requested model is not in the registry.", 404)
        return wanted

    # -- answers ------------------------------------------------------------------------------------------------------
    def health(self) -> dict[str, Any]:
        from omop_etl import __version__

        return {"status": "ok", "experimental": True, "package_version": __version__, "registered": len(self._records()),
                "loaded": sorted(k for k, _ in self._loaded)}

    def _choose(self, records: Mapping[str, Any], filters: Mapping[str, Any]) -> list[str]:
        try:
            chosen = check_filters(filters, records.values())
        except LabelError as exc:
            raise ModelServerError(str(exc)) from None
        return [k for k, rec in records.items() if matches(rec, chosen)]

    def models(self, filters: Mapping[str, Any] | None = None) -> dict[str, Any]:
        rows, records = [], self._records()
        for k in self._choose(records, filters or {}):
            rec = records[k]
            try:
                note = json.loads((self.root / rec["path"] / "manifest.json").read_text(encoding="utf-8")).get("record") or {}
            except (OSError, ValueError):
                note = {}
            rows.append({**self._identity(k, rec), "labels": labels_of(rec), "members": (rec.get("labels") or {}).get("members"),
                         "fit": note.get("fit", "not recorded"), "known_at": note.get("known_at", "not recorded"),
                         "results": _headline(rec.get("evaluation")), "loaded": (k, rec["manifest_sha256"]) in self._loaded})
        return {"experimental": True, "counts": {"registered": len(records), "chosen": len(rows)}, "models": rows}

    def _one(self, model_id: str, rec: Mapping[str, Any], stays: Sequence[Mapping[str, Any]], allow_research: bool) -> list[dict[str, Any]]:
        """One result per stay: ``status``, ``risk``, ``inputs_used``, ``values_missing``, ``reason``, and ``details`` (what an agent read and
        said; ``None`` for every other model)."""
        def result(status, reason=None, risk=None, used=(), missing=None):
            return {"status": status, "risk": risk, "inputs_used": list(used), "values_missing": missing, "reason": reason, "details": None}

        if rec["status"] not in ("champion", "challenger", "research"):
            return [result("not_scored", str(rec["status"]))] * len(stays)
        if rec["status"] == "research" and not allow_research:
            return [result("not_scored", "research model: needs allow_research")] * len(stays)
        try:
            model = self._model(model_id, rec)
        except Exception as exc:  # a damaged file, a failed check, a library that is not installed: this model's object says so
            return [result("failed", f"load_failed: {type(exc).__name__}")] * len(stays)
        out: list[dict[str, Any]] = []
        rows, at = [], []
        for i, stay in enumerate(stays):
            try:
                rows.append(model.inputs(stay))
                at.append(i)
                out.append(result("ok", used=model.uses, missing=int(np.isnan(rows[-1][0]).sum())))
            except _Missing as exc:
                out.append(result("missing_inputs", str(exc)))
            except _Refused as exc:
                out.append(result("failed", str(exc)))
        if rows:
            try:
                for i, p in zip(at, model.risks(rows)):
                    out[i]["risk"] = float(p)
            except Exception as exc:
                for i in at:
                    out[i] = result("failed", f"score_failed: {type(exc).__name__}")
        return out

    def _record(self, request: str, stays: Sequence[Any], answers: Sequence[Sequence[Mapping[str, Any]]], refs: Sequence[str | None]) -> list[str | None]:
        """The number of each stay in the record. An answer that cannot be recorded is not given."""
        from omop_etl.model_records import RecordError

        if self.records is None:
            return [None] * len(stays)
        try:
            return list(self.records.write(request, stays, answers, refs))
        except RecordError as exc:
            raise ModelServerError(f"{exc} No answer is given without a record.", 500) from None

    def score_patient(self, body: Mapping[str, Any]) -> dict[str, Any]:
        _fields(body, {"request_ref", "models", "allow_research", "stay"}, {"stay"})
        ref, allow, wanted = body.get("request_ref"), _flag(body, "allow_research"), body.get("models", "all")
        if ref is not None and not (isinstance(ref, str) and len(ref) <= 100):
            raise ModelServerError("request_ref must be a text of at most 100 characters.")
        stay = _check_stay(body["stay"])
        with self._lock:
            records = self._records()
            if wanted == "all":
                ids = list(records)
            elif isinstance(wanted, list) and wanted and all(isinstance(w, str) for w in wanted):
                ids = list(dict.fromkeys(self._pick(records, w) for w in wanted))
            elif isinstance(wanted, dict) and wanted:
                ids = self._choose(records, wanted)
            else:
                raise ModelServerError('models must be "all", a list of model ids, or labels such as {"family": ["tree"]}.')
            rows = []
            for k in ids:
                t0 = time.perf_counter()
                answer = self._one(k, records[k], [stay], allow)[0]
                rows.append({**self._identity(k, records[k]), "labels": labels_of(records[k]), **answer, "ms": round(1000 * (time.perf_counter() - t0))})
            number = self._record("/score/patient", [body["stay"]], [rows], [ref])[0]
        counts = {s: sum(r["status"] == s for r in rows) for s in ("ok", "missing_inputs", "failed", "not_scored")}
        return {"request_ref": ref, "response_id": number, "experimental": True, "counts": {"registered": len(records), "chosen": len(rows), **counts}, "models": rows}

    def score(self, body: Mapping[str, Any]) -> dict[str, Any]:
        _fields(body, {"model_id", "allow_research", "stays", "request_refs"}, {"model_id", "stays"})
        if not isinstance(body["model_id"], str) or not isinstance(body["stays"], list) or not 1 <= len(body["stays"]) <= MAX_STAYS:
            raise ModelServerError(f"model_id must be a text, and stays a list of 1 to {MAX_STAYS} stays.")
        refs = body.get("request_refs") or [None] * len(body["stays"])
        if not isinstance(refs, list) or len(refs) != len(body["stays"]) or not all(r is None or (isinstance(r, str) and len(r) <= 100) for r in refs):
            raise ModelServerError("request_refs must be a list with one text of at most 100 characters per stay.")
        allow, stays = _flag(body, "allow_research"), [_check_stay(s) for s in body["stays"]]
        with self._lock:
            records = self._records()
            k = self._pick(records, body["model_id"])
            rows = self._one(k, records[k], stays, allow)
        whole = rows[0]["reason"] or ""
        if rows[0]["status"] == "not_scored":
            raise ModelServerError(f"{k} is not scored: {whole}.", 403)
        if whole.startswith(("load_failed", "score_failed")):
            raise ModelServerError(f"{k} could not score: {whole}. No other model was used.", 500)
        who = {**self._identity(k, records[k]), "labels": labels_of(records[k])}
        numbers = self._record("/score", body["stays"], [[{**who, **row}] for row in rows], refs)
        return {**who, "experimental": True, "results": [{"response_id": n, **row} for n, row in zip(numbers, rows)]}

    def load(self, body: Mapping[str, Any]) -> dict[str, Any]:
        _fields(body, {"model_id"}, {"model_id"})
        with self._lock:
            records = self._records()
            k = self._pick(records, body["model_id"] if isinstance(body["model_id"], str) else "")
            try:
                m = self._model(k, records[k])
            except Exception as exc:
                raise ModelServerError(f"{k} did not load: {type(exc).__name__}.", 500) from None
        return {**self._identity(k, records[k]), "loaded": True, "check": m.check}

    def unload(self, body: Mapping[str, Any]) -> dict[str, Any]:
        _fields(body, {"model_id"}, {"model_id"})
        with self._lock:
            gone = [key for key in self._loaded if key[0] == body["model_id"]]
            for key in gone:
                del self._loaded[key]
        return {"unloaded": len(gone)}

    # -- the log ------------------------------------------------------------------------------------------------------
    def write_log(self, what: str, code: int, seconds: float, answer: Mapping[str, Any] | None) -> None:
        """Totals only: no risk of a stay, no input, no ``request_ref`` and no name of a missing input."""
        if self.log_path is None:
            return
        line: dict[str, Any] = {"time": datetime.now(timezone.utc).isoformat(timespec="seconds"), "request": what, "code": code, "ms": round(1000 * seconds)}
        if answer and what == "/score/patient":
            line["models"] = answer["counts"]
        if answer and what == "/score":
            risks = [r["risk"] for r in answer["results"] if r["risk"] is not None]
            line.update(model=answer["model_id"], role=answer["role"], fingerprint=answer["fingerprint"], rows=len(risks) if len(risks) >= 11 else "<11")
            if len(risks) >= 110:  # at least 11 stays in every tenth
                line["risk_deciles"] = [round(float(q), 3) for q in np.quantile(risks, np.arange(0.1, 1.0, 0.1))]
        with self._log_lock, self.log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(line) + "\n")


def _fields(body: Any, known: set[str], needed: set[str]) -> None:
    if not isinstance(body, dict) or set(body) - known or needed - set(body):
        raise ModelServerError(f"the request must be an object with {', '.join(sorted(needed))}; it may have {', '.join(sorted(known))}.")


def _flag(body: Mapping[str, Any], name: str) -> bool:
    if not isinstance(body.get(name, False), bool):
        raise ModelServerError(f"{name} must be true or false.")
    return body.get(name, False)


def _no_constant(_: str) -> None:
    raise ValueError


def make_server(service: ModelService, token: str | None = None, *, port: int = 0) -> ThreadingHTTPServer:
    """The HTTP server on 127.0.0.1 (``port=0`` takes a free one); there is no option for another address. ``token`` defaults to
    ``$OMOP_MODEL_SERVER_TOKEN`` and is always required."""
    token = os.environ.get(TOKEN_ENV) if token is None else token
    if not token or token != token.strip() or len(token) < MIN_TOKEN_LENGTH or not token.isascii():
        raise ModelServerError(f"set ${TOKEN_ENV} to a token of at least {MIN_TOKEN_LENGTH} characters: "
                               "python -c \"import secrets; print(secrets.token_urlsafe(32))\"")
    expected = b"Bearer " + token.encode("ascii")
    routes = {("GET", "/health"): lambda _: service.health(), ("GET", "/models"): service.models,
              ("POST", "/score/patient"): service.score_patient, ("POST", "/score"): service.score, ("POST", "/load"): service.load,
              ("POST", "/unload"): service.unload}

    class Handler(BaseHTTPRequestHandler):
        timeout = 60
        server_version, sys_version = "omop-model-server", ""

        def _send(self, code: int, doc: Mapping[str, Any]) -> None:
            data = json.dumps(doc, allow_nan=False).encode("utf-8")
            self.send_response(code)
            for k, v in (("Content-Type", "application/json"), ("Content-Length", str(len(data))), ("Cache-Control", "no-store")):
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def _body(self) -> Any:
            size = self.headers.get("Content-Length", "")
            if not (size.isascii() and size.isdigit()):
                raise ModelServerError("the request needs a Content-Length.", 411)
            if int(size) > MAX_BODY:
                raise ModelServerError("the request is too large.", 413)
            try:
                return json.loads(self.rfile.read(int(size)).decode("utf-8"), parse_constant=_no_constant)
            except (ValueError, RecursionError):
                raise ModelServerError("the request is not valid JSON.") from None

        def _handle(self, method: str) -> None:
            t0, answer = time.perf_counter(), None
            got = self.headers.get_all("Authorization") or []
            path, _, query = self.path.partition("?")
            route = routes.get((method, path)) if not query or path == "/models" else None
            if len(got) != 1 or not hmac.compare_digest(got[0].encode("latin-1", "replace"), expected):
                code, doc = 401, {"error": "unauthorized"}
            elif route is None:
                code, doc = 404, {"error": "no such request"}
            else:
                try:
                    code, doc = 200, route(self._body() if method == "POST" else parse_qs(query, keep_blank_values=True))
                    answer = doc
                except ModelServerError as exc:
                    code, doc = exc.status, {"error": str(exc)}
                except Exception as exc:  # the text of an unexpected error could hold a value: only its type is given
                    code, doc = 500, {"error": f"internal error: {type(exc).__name__}"}
            service.write_log(path if route is not None else "other", code, time.perf_counter() - t0, answer)
            self._send(code, doc)

        def do_GET(self) -> None:
            self._handle("GET")

        def do_POST(self) -> None:
            self._handle("POST")

        def log_message(self, *args: Any) -> None:  # the default writes request lines to the console
            pass

    class Server(ThreadingHTTPServer):
        daemon_threads = True

        def handle_error(self, request: Any, client_address: Any) -> None:  # the default prints a traceback
            pass

    return Server(("127.0.0.1", port), Handler)


_blocking = False


def block_outgoing_connections() -> None:
    """From now on this Python process can connect to this computer only. It cannot be undone. Connections made by compiled libraries on their
    own are not seen."""
    global _blocking
    if _blocking:
        return

    def local(host: Any) -> bool:
        host = host.decode("ascii", "replace") if isinstance(host, bytes) else host
        return host in (None, "", "localhost", "::1") or str(host).startswith("127.")

    def hook(event: str, args: tuple[Any, ...]) -> None:
        if event in ("socket.connect", "socket.sendto", "socket.sendmsg"):
            address = args[1] if len(args) > 1 else None
            if isinstance(address, tuple) and not local(address[0]):
                raise PermissionError("the model server makes no outgoing connections")
        elif event in ("socket.getaddrinfo", "socket.gethostbyname") and not local(args[0]):
            raise PermissionError("the model server makes no outgoing connections")

    sys.addaudithook(hook)
    _blocking = True


def serve(registry: str | Path, *, port: int = 8765, log: str | Path | None = None, records: str | Path | None = None) -> None:
    """Runs the server until it is interrupted (``omop-duckdb model-server``)."""
    server = make_server(ModelService(registry, log=log, records=records), port=port)
    block_outgoing_connections()
    print(f"model server (experimental) on http://127.0.0.1:{server.server_port}; token from ${TOKEN_ENV}; Ctrl+C stops it", flush=True)
    print("each stay and every response are recorded in the private folder" if records else "responses are not recorded", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


# -- the client ---------------------------------------------------------------------------------------------------------------------------


def build_stay(con: Any, *, person_id: int, admit_date: Any, discharge_date: Any, features: Mapping[str, Any],
               encounter_fields: Mapping[str, Any] | None = None, site: str | None = None, lookback_days: int = 365, max_days: int = 14,
               history_domains: Sequence[str] = ("condition", "drug")) -> dict[str, Any]:
    """The ``stay`` of a request, for one patient of an OMOP DuckDB database. ``features`` (and ``encounter_fields``) is the stay's row of the
    modelling matrix (:func:`omop_etl.study_report.prepare_model_matrix`); daily events, daily values and earlier visits are read here with the
    code that built the training data. Leave ``encounter_fields`` out for a patient who was just discharged and whose fields are not complete yet."""
    import tempfile

    import pandas as pd

    from omop_etl.daily_values import stay_daily_values
    from omop_etl.deep_dataset import extract_intra_stay_tokens
    from omop_etl.ml_features import extract_sard_visit_tensors

    def plain(row: Mapping[str, Any]) -> dict[str, Any]:
        return {str(k): None if pd.isna(v) else float(v) for k, v in dict(row).items()}

    # wide limits: the server applies each model's own
    this = pd.DataFrame({"person_id": [person_id], "index_date": [admit_date], "discharge_date": [discharge_date]})
    measured = stay_daily_values(con, this, max_days=max_days)
    stay = extract_intra_stay_tokens(con, this,
                                     max_days=max_days, max_tokens_per_day=2000)
    words, days = list(stay["tokenizer"].concept_list), stay["intra_tensor"][0]
    with tempfile.TemporaryDirectory() as tmp:
        cohort = Path(tmp) / "cohort.parquet"
        pd.DataFrame({"person_id": [int(person_id)], "admit_date": [pd.Timestamp(admit_date)]}).to_parquet(cohort)
        past = extract_sard_visit_tensors(con, str(cohort), lookback_days=lookback_days, min_patient_freq=1, domains=history_domains, anchor_date="admit_date")
    names, visits, before = list(past["tokenizer"].concept_list), past["concept_tensor"][0], past["visit_days_before_index"][0]
    out: dict[str, Any] = {"features": plain(features), "daily_events": [[words[t] for t in d if t != _PAD] for d in days],
                           "earlier_visits": [{"days_before": max(0, int(b)), "events": [names[t] for t in v if t != _PAD]}
                                              for v, b in zip(visits, before) if (v != _PAD).any()],
                           "daily_values": [{str(int(c)): float(x) for c, x in zip(d["concept_id"], d["value"])}
                                            for d in (measured[measured["day"] == i] for i in range(max_days))]}
    if encounter_fields is not None:
        out["encounter_fields"] = plain(encounter_fields)
    if site is not None:
        out["site"] = site
    return out


def score_patient(stay: Mapping[str, Any], *, port: int = 8765, token: str | None = None, models: str | Sequence[str] | Mapping[str, Any] = "all",
                  allow_research: bool = False, request_ref: str | None = None, timeout: float = 600.0,
                  key: Any = None, stay_id: Any = None) -> dict[str, Any]:
    """Sends one stay to the server on this computer and returns its answer. ``models`` is ``"all"``,
    a list of ids, or labels such as ``{"family": ["tree", "blend"], "track": "deep"}``. Do not use a patient identifier as ``request_ref``.

    To find the responses again in the server's record, give ``key`` (a :class:`omop_etl.model_records.StayKey`) and ``stay_id``: the link is
    saved in the key file here, and the server gets a random number only."""
    import http.client

    if (key is None) != (stay_id is None) or (key is not None and request_ref is not None):
        raise ValueError("give key and stay_id together, and no request_ref with them.")
    if key is not None:
        request_ref = key.new(stay_id)

    body = json.dumps({"request_ref": request_ref, "models": models if isinstance(models, (str, dict)) else list(models), "allow_research": allow_research,
                       "stay": dict(stay)}, allow_nan=False)
    con = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)  # not urllib: it would send the stay to a configured proxy
    try:
        con.request("POST", "/score/patient", body, {"Authorization": f"Bearer {token or os.environ.get(TOKEN_ENV, '')}", "Content-Type": "application/json"})
        res = con.getresponse()
        doc = json.loads(res.read())
    finally:
        con.close()
    if res.status != 200:
        raise ModelServerError(doc.get("error", "the server refused the request"), res.status)
    return doc
