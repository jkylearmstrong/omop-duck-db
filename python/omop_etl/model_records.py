"""A private record of every patient's model responses (experimental, outside the 1.0.0 API), for a later look at what each model answered.

The :mod:`omop_etl.model_server` writes it when it is started with ``--records <folder>`` (or ``$OMOP_MODEL_RECORDS``); it is off otherwise::

    omop-duckdb model-server --registry <registry> --records <private folder>
    omop-duckdb model-responses page --records <private folder> --key <key file> --stay <stay>      # a readable page per stay
    omop-duckdb model-responses copy --records <private folder> --names <file> --out <new folder>   # a checked copy to hand over

What is kept, in one SQLite file: per stay the time, the package version and the exact input; per model its id, role, version, fingerprint, labels,
status, risk, inputs used, reason and time taken; for an agent also what it read, its raw answer, the facts it named and its tool calls.

* **It is patient data.** The folder must be private: a folder inside a git repository is refused, and nothing of the record goes to the server's log.
* **No patient identifier is asked for.** The server knows a stay by a random number. :class:`StayKey`, a separate file on the client's side, links
  that number to the stay.
* **No answer without a record.** When the entry cannot be written, the request fails.
* :func:`copy_without_identifiers` writes a copy for reviewers elsewhere. It leaves out what could point to a person and refuses when its check
  finds something. The check knows patterns and the names it is given; it cannot promise that a free text names nobody.
"""

from __future__ import annotations

import csv
import hashlib
import html
import io
import json
import re
import secrets
import sqlite3
from contextlib import closing
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

__all__ = ["RECORDS_ENV", "RecordError", "ModelRecords", "StayKey", "check_details", "write_pages", "find_identifiers", "copy_without_identifiers"]

RECORDS_ENV = "OMOP_MODEL_RECORDS"
#: what an agent may add to its response, all optional
DETAIL_FIELDS = {"base_model": str, "adapter": str, "prompt_sha256": str, "settings": dict, "text_read": str, "raw_answer": str, "facts_for": list,
                 "facts_against": list, "tool_calls": list}
TOOL_CALL_FIELDS = {"tool", "arguments", "result", "ms", "error"}
_RESPONSE = ("model_id", "role", "version", "fingerprint", "labels", "status", "risk", "inputs_used", "values_missing", "reason", "ms", "details")
_JSON = {"labels", "inputs_used", "details"}


class RecordError(RuntimeError):
    """The record cannot be written or read. The message holds no value of a stay."""


def _private(folder: Path) -> Path:
    """``folder``, refused when it is inside a git repository."""
    full = folder.expanduser().resolve()
    if any((p / ".git").exists() for p in (full, *full.parents)):
        raise RecordError("this folder is inside a git repository; patient records need a private folder outside of it.")
    return full


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _open(path: Path, schema: str) -> sqlite3.Connection:
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch(mode=0o600)
    con = sqlite3.connect(path, timeout=30)
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("PRAGMA secure_delete = ON")  # deleted rows are overwritten in the file
    con.executescript(schema)
    return con


def check_details(details: Any) -> dict[str, Any] | None:
    """An agent's details, or :class:`RecordError` when they have an unknown field or a wrong type."""
    if details is None:
        return None
    if not isinstance(details, dict) or not all(k in DETAIL_FIELDS and isinstance(v, DETAIL_FIELDS[k]) for k, v in details.items()):
        raise RecordError(f"details may have only: {', '.join(DETAIL_FIELDS)}.")
    if not all(isinstance(c, dict) and "tool" in c and set(c) <= TOOL_CALL_FIELDS for c in details.get("tool_calls", [])):
        raise RecordError(f"a tool call has: {', '.join(sorted(TOOL_CALL_FIELDS))}.")
    return details


class ModelRecords:
    """The record in ``folder``."""

    _SCHEMA = """
    CREATE TABLE IF NOT EXISTS stays(response_id TEXT PRIMARY KEY, time TEXT NOT NULL, package_version TEXT NOT NULL, request TEXT NOT NULL,
        request_ref TEXT, input TEXT NOT NULL, input_sha256 TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS responses(response_id TEXT NOT NULL REFERENCES stays ON DELETE CASCADE, position INTEGER NOT NULL, model_id TEXT NOT NULL,
        role TEXT, version TEXT, fingerprint TEXT, labels TEXT, status TEXT NOT NULL, risk REAL, inputs_used TEXT, values_missing INTEGER, reason TEXT,
        ms INTEGER, details TEXT, PRIMARY KEY(response_id, position));
    CREATE TABLE IF NOT EXISTS copies(code TEXT PRIMARY KEY, time TEXT NOT NULL, response_id TEXT NOT NULL REFERENCES stays ON DELETE CASCADE);
    """

    def __init__(self, folder: str | Path):
        self.folder = _private(Path(folder))
        self.path = self.folder / "responses.sqlite"
        with closing(self._connect()):
            pass

    def _connect(self) -> sqlite3.Connection:
        try:
            return _open(self.path, self._SCHEMA)
        except (sqlite3.Error, OSError) as exc:
            raise RecordError(f"the record cannot be opened: {type(exc).__name__}.") from None

    def write(self, request: str, stays: Sequence[Mapping[str, Any]], responses: Sequence[Sequence[Mapping[str, Any]]],
              refs: Sequence[str | None] | None = None) -> list[str]:
        """Adds each stay with its models' ``responses``, all or none, and returns their random numbers (``response_id``)."""
        from omop_etl import __version__

        ids = [secrets.token_hex(16) for _ in stays]
        refs = list(refs) if refs is not None else [None] * len(ids)
        if not len(ids) == len(responses) == len(refs):
            raise RecordError("one list of responses per stay is needed.")
        now, heads, rows = _now(), [], []
        for rid, stay, answers, ref in zip(ids, stays, responses, refs):
            text = json.dumps(stay, sort_keys=True, ensure_ascii=False)
            heads.append((rid, now, __version__, request, ref, text, hashlib.sha256(text.encode("utf-8")).hexdigest()))
            for i, a in enumerate(answers):
                check_details(a.get("details"))
                rows.append((rid, i, *[json.dumps(a[k], ensure_ascii=False) if k in _JSON and a.get(k) is not None else a.get(k) for k in _RESPONSE]))
        try:
            with closing(self._connect()) as con, con:
                con.executemany("INSERT INTO stays VALUES (?,?,?,?,?,?,?)", heads)
                con.executemany(f"INSERT INTO responses VALUES ({','.join('?' * (2 + len(_RESPONSE)))})", rows)
        except (sqlite3.Error, OSError) as exc:
            raise RecordError(f"the record could not be written: {type(exc).__name__}.") from None
        return ids

    def ids(self, *, refs: Iterable[str] | None = None, before: str | None = None) -> list[str]:
        """The ``response_id`` of every stay, oldest first; only those with these ``refs``, or recorded before a date (``YYYY-MM-DD``, UTC)."""
        with closing(self._connect()) as con:
            rows = con.execute("SELECT response_id, request_ref, time FROM stays ORDER BY time, rowid").fetchall()
        wanted = None if refs is None else set(refs)
        limit = None if before is None else date.fromisoformat(before).isoformat()
        return [r for r, ref, t in rows if (wanted is None or ref in wanted) and (limit is None or t[:10] < limit)]

    def read(self, response_id: str) -> dict[str, Any]:
        """One stay: what was sent, and every model's response."""
        with closing(self._connect()) as con:
            con.row_factory = sqlite3.Row
            head = con.execute("SELECT * FROM stays WHERE response_id = ?", (response_id,)).fetchall()
            rows = con.execute("SELECT * FROM responses WHERE response_id = ? ORDER BY position", (response_id,)).fetchall()
        if not head:
            raise RecordError("there is no such entry in the record.")
        models = [{k: json.loads(r[k]) if k in _JSON and r[k] is not None else r[k] for k in _RESPONSE} for r in rows]
        return {**dict(head[0]), "input": json.loads(head[0]["input"]), "models": models}

    def delete(self, response_ids: Iterable[str]) -> int:
        """Removes these stays from the record and their pages from its ``pages`` folder. Copies made elsewhere are not reached."""
        ids = list(response_ids)
        with closing(self._connect()) as con:
            with con:
                n = sum(con.execute("DELETE FROM stays WHERE response_id = ?", (r,)).rowcount for r in ids)
            con.execute("VACUUM")
        for r in ids:
            (self.folder / "pages" / f"stay_{r}.html").unlink(missing_ok=True)
        if ids and (self.folder / "pages").is_dir():
            for name in ("index.html", "responses.csv"):  # they list all stays: written again with the next pages
                (self.folder / "pages" / name).unlink(missing_ok=True)
        return n

    def _new_codes(self, ids: Sequence[str]) -> dict[str, str]:
        """A new random code per stay for a copy; the record keeps which stay it stands for."""
        out = {r: secrets.token_hex(4) for r in ids}
        with closing(self._connect()) as con, con:
            con.executemany("INSERT INTO copies VALUES (?,?,?)", [(c, _now(), r) for r, c in out.items()])
        return out

    def find_code(self, code: str) -> str:
        """The ``response_id`` behind the code of a stay in a copy."""
        with closing(self._connect()) as con:
            row = con.execute("SELECT response_id FROM copies WHERE code = ?", (code,)).fetchall()
        if not row:
            raise RecordError("no copy has this code.")
        return row[0][0]


class StayKey:
    """The client's private file that links a request's random number (``request_ref``) to a stay. Without it the record names nobody."""

    _SCHEMA = "CREATE TABLE IF NOT EXISTS stay_key(request_ref TEXT PRIMARY KEY, stay TEXT NOT NULL, time TEXT NOT NULL);"

    def __init__(self, path: str | Path):
        path = Path(path)
        self.path = _private(path.parent) / path.name

    def new(self, stay: Any) -> str:
        """A random number for ``stay``, saved before the request is sent."""
        ref = secrets.token_hex(16)
        with closing(_open(self.path, self._SCHEMA)) as con, con:
            con.execute("INSERT INTO stay_key VALUES (?,?,?)", (ref, str(stay), _now()))
        return ref

    def stays(self) -> dict[str, str]:
        """``{request_ref: stay}``"""
        if not self.path.is_file():
            raise RecordError("the key file does not exist.")
        with closing(_open(self.path, self._SCHEMA)) as con:
            return dict(con.execute("SELECT request_ref, stay FROM stay_key").fetchall())

    def delete(self, refs: Iterable[str]) -> None:
        with closing(_open(self.path, self._SCHEMA)) as con:
            with con:
                con.executemany("DELETE FROM stay_key WHERE request_ref = ?", [(r,) for r in refs])
            con.execute("VACUUM")


# -- readable pages -----------------------------------------------------------------------------------------------------------------------

_STATUS = {"ok": "Scored", "missing_inputs": "Input missing", "failed": "Failed", "not_scored": "Not scored"}
_ROLES = ("champion", "challenger", "research")
_CSS = """body{font:16px/1.5 system-ui,sans-serif;color:#1c2430;background:#fff;max-width:1100px;margin:0 auto;padding:24px 16px}
h1{font-size:1.5rem;margin:0 0 4px}h2{font-size:1.15rem;margin:32px 0 8px}h3{font-size:1rem;margin:20px 0 4px}p{margin:4px 0 12px}
.note{border:1px solid #b9c2cf;border-radius:6px;padding:10px 14px;margin:16px 0}.quiet{color:#566172}
.wide{overflow-x:auto}table{border-collapse:collapse;width:100%}th,td{text-align:left;padding:6px 10px;border-bottom:1px solid #dde2e9;vertical-align:top}
th{font-weight:600}th.n,td.n{text-align:right;font-variant-numeric:tabular-nums}pre{white-space:pre-wrap;overflow-wrap:anywhere;border:1px solid #dde2e9;border-radius:6px;padding:10px}
summary{cursor:pointer;margin:8px 0}a{color:#1a5fb4}"""
_NOTE = ("Research record. It shows what each model answered and is not a recommendation for care. Only the champion has been "
         "promoted; challengers and research models are being tested.")


def _e(v: Any) -> str:
    return html.escape("" if v is None else str(v))


def _table(head: Sequence[str], rows: Iterable[Sequence[Any]], numbers: Sequence[int] = ()) -> str:
    """``rows`` hold text; a cell that is already HTML comes as a ``("html", text)`` pair."""
    def cell(i, v):
        return f"<td{' class=n' if i in numbers else ''}>{v[1] if isinstance(v, tuple) else _e(v)}</td>"

    body = "".join("<tr>" + "".join(cell(i, v) for i, v in enumerate(r)) + "</tr>" for r in rows)
    return f"<div class=wide><table><thead><tr>{''.join(f"<th{' class=n' if i in numbers else ''}>{_e(h)}</th>" for i, h in enumerate(head))}</tr></thead><tbody>{body}</tbody></table></div>"


def _page(title: str, body: str) -> str:
    return (f"<!DOCTYPE html>\n<html lang=en><head><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<meta name=robots content=noindex><title>{_e(title)}</title><style>{_CSS}</style></head><body>{body}</body></html>\n")


def _risk(v: Any) -> str:
    return "" if v is None else f"{100 * v:.1f}%"


def _family(m: Mapping[str, Any]) -> str:
    return str((m.get("labels") or {}).get("family") or "")


def _agent(m: Mapping[str, Any]) -> str:
    d, out = m["details"], [f"<h3>{_e(m['model_id'])}</h3>"]
    for k, title in (("facts_for", "Facts it named for a readmission"), ("facts_against", "Facts it named against")):
        if d.get(k):
            out.append(f"<p>{title}:</p><ul>{''.join(f'<li>{_e(x)}</li>' for x in d[k])}</ul>")
    for k, title in (("raw_answer", "Its answer, word for word"), ("text_read", "The text it read")):
        if d.get(k) is not None:
            out.append(f"<details><summary>{title}</summary><pre>{_e(d[k])}</pre></details>")
    if d.get("tool_calls"):
        def text(v):
            return v if isinstance(v, str) or v is None else json.dumps(v, ensure_ascii=False)

        out.append("<details><summary>Tool calls</summary>" + _table(["", "Tool", "Asked", "Got", "ms", "Error"], [
            (i, c["tool"], text(c.get("arguments")), text(c.get("result")), c.get("ms"), text(c.get("error"))) for i, c in enumerate(d["tool_calls"], 1)]) + "</details>")
    made = {k: d[k] for k in ("base_model", "adapter", "prompt_sha256", "settings") if d.get(k)}
    if made:
        out.append(f"<details><summary>How it was run</summary><pre>{_e(json.dumps(made, indent=1, ensure_ascii=False))}</pre></details>")
    return "".join(out)


def _stay_page(r: Mapping[str, Any], name: str) -> str:
    from omop_etl.manuscript_tables import feature_label

    ms = sorted(r["models"], key=lambda m: _ROLES.index(m["role"]) if m["role"] in _ROLES else len(_ROLES))
    ok = sum(m["status"] == "ok" for m in ms)
    out = [f"<p><a href=index.html>All stays</a></p><h1>{_e(name)}</h1>",
           f"<p class=quiet>{'Scored ' + _e(r['time'][:16].replace('T', ' ')) + ' UTC. ' if r.get('time') else ''}{ok} of {len(ms)} models gave a risk.</p>",
           f"<p class=note>{_NOTE}</p><h2>What each model answered</h2>",
           _table(["Model", "Role", "Family", "30-day readmission risk", "Result", "Values missing", "Why not"],
                  [(m["model_id"], m["role"], _family(m), _risk(m["risk"]), _STATUS.get(m["status"], m["status"]), m["values_missing"], m["reason"]) for m in ms], (3, 5))]
    agents = [m for m in ms if m.get("details")]
    if agents:
        out.append("<h2>What the agents read and said</h2>" + "".join(_agent(m) for m in agents))
    s = r["input"]
    out.append("<h2>What the models were given</h2>")
    for g, title in (("features", "Study features"), ("encounter_fields", "Encounter fields")):
        if g in s:
            rows = [(feature_label(k), "not recorded" if v is None else f"{v:g}" if isinstance(v, (int, float)) and not isinstance(v, bool) else v) for k, v in s[g].items()]
            out.append(f"<details{' open' if g == 'features' else ''}><summary>{title} ({len(rows)})</summary>{_table(['Feature', 'Value'], rows)}</details>")
    if "daily_events" in s:
        rows = [(f"Day {i}", "; ".join(d) or "no events") for i, d in enumerate(s["daily_events"], 1)]
        out.append(f"<details><summary>Events per day of the stay</summary>{_table(['Day', 'Events'], rows)}</details>")
    if "daily_values" in s:
        rows = [(f"Day {i}", c, "" if v is None else f"{v:g}") for i, d in enumerate(s["daily_values"], 1) for c, v in d.items()]
        out.append(f"<details><summary>Lab and vital values per day ({len(rows)})</summary>{_table(['Day', 'OMOP concept', 'Value'], rows)}</details>")
    if "earlier_visits" in s:
        rows = [(v["days_before"], "; ".join(v["events"])) for v in s["earlier_visits"]]
        out.append(f"<details><summary>Earlier visits ({len(rows)})</summary>{_table(['Days before admission', 'Events'], rows, (0,))}</details>")
    if "site" in s:
        out.append(f"<p>Site: {_e(s['site'])}</p>")
    out.append("<details><summary>Exact model files</summary>" + _table(["Model", "Version", "Fingerprint", "ms"], [
        (m["model_id"], m["version"], m["fingerprint"], m["ms"]) for m in ms], (3,)) + "</details>")
    return _page(name, "".join(out))


def _csv(rows: Iterable[Sequence[Any]]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    for r in rows:
        w.writerow(["'" + v if isinstance(v, str) and v[:1] in ("=", "+", "-", "@") else v for v in r])  # a spreadsheet would run it as a formula
    return buf.getvalue()


def _write_folder(out: Path, entries: Sequence[tuple[str, str, Mapping[str, Any]]]) -> Path:
    """``entries``: file key, name to show, stay. Writes a page per stay, ``index.html`` and the table ``responses.csv``."""
    out.mkdir(parents=True, exist_ok=True)
    index, table = [], [("stay", "model", "role", "family", "method", "available_at", "track", "status", "risk", "values_missing", "reason", "version", "fingerprint")]
    for key, name, r in entries:
        (out / f"stay_{key}.html").write_text(_stay_page(r, name), encoding="utf-8")
        champion = next((m for m in r["models"] if m["role"] == "champion"), None)
        row = [("html", f"<a href='stay_{_e(key)}.html'>{_e(name)}</a>"), _risk(champion["risk"]) if champion else "",
               f"{sum(m['status'] == 'ok' for m in r['models'])} of {len(r['models'])}"]
        index.append(row + ([r["time"][:16].replace("T", " ")] if r.get("time") else []))
        for m in r["models"]:
            lab = m.get("labels") or {}
            table.append((name, m["model_id"], m["role"], *(lab.get(k) for k in ("family", "method", "available_at", "track")), m["status"], m["risk"],
                          m["values_missing"], m["reason"], m["version"], m["fingerprint"]))
    head = ["Stay", "Champion's risk", "Models that gave a risk"] + (["Scored (UTC)"] if entries and entries[0][2].get("time") else [])
    (out / "index.html").write_text(_page("Model responses", f"<h1>Model responses</h1><p class=note>{_NOTE}</p>"
                                          f"<p>The same answers as one table: <a href=responses.csv>responses.csv</a></p>{_table(head, index, (1,))}"), encoding="utf-8")
    (out / "responses.csv").write_text(_csv(table), encoding="utf-8")
    return out / "index.html"


def write_pages(records: ModelRecords, *, response_ids: Sequence[str] | None = None, key: StayKey | None = None, out: str | Path | None = None) -> Path:
    """Private pages for a clinical reviewer: one per stay, an index and a table, by default in the record's ``pages`` folder. With ``key`` the
    pages show which stay it is. They hold patient data like the record itself."""
    ids = records.ids() if response_ids is None else list(response_ids)
    names = key.stays() if key else {}
    entries = []
    for i in ids:
        r = records.read(i)
        entries.append((i, f"Stay {names.get(r['request_ref'], i[:8])}", r))
    return _write_folder(_private(Path(out)) if out else records.folder / "pages", entries)


# -- a copy without identifiers ----------------------------------------------------------------------------------------------------------

_MONTH = r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
_PATTERNS = {k: re.compile(v) for k, v in {
    "date": r"\b(?:19|20)\d{2}[-/.](?:0?[1-9]|1[0-2])[-/.](?:0?[1-9]|[12]\d|3[01])(?!\d)|\b(?:0?[1-9]|1[0-2])[-/](?:0?[1-9]|[12]\d|3[01])[-/](?:19|20)?\d{2}\b"
            r"|\b(?:0?[1-9]|[12]\d|3[01])[-/.](?:0?[1-9]|1[0-2])[-/.](?:19|20)\d{2}\b|\b(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\b"
            rf"|(?i:\b{_MONTH}\.? \d{{1,2}}(?:st|nd|rd|th)?\b|\b\d{{1,2}}(?:st|nd|rd|th)? {_MONTH}\b|\b{_MONTH}\.?,? (?:19|20)\d{{2}}\b)",
    "e-mail or web address": r"\S+@\S+\.\w+|(?i:\bhttps?://|\bwww\.)",
    "network address": r"\b(?:\d{1,3}\.){3}\d{1,3}\b",
    "phone or social security number": r"\(?\b\d{3}\)?[-. ]\d{3}[-. ]\d{4}\b|\b\d{3}-\d{2}-\d{4}\b",
    "long number": r"\b\d{7,}\b",
    "name of a person": r"\b(?:Dr|Mr|Mrs|Ms|Miss|Prof)\b\.? ?[A-Z][\w'-]+|(?i:\b(?:patient|name|physician|provider|attending|surgeon|mrn)\s*[:=]\s*\S)",
    "age over 89": r"(?i:\b(?:9\d|1[01]\d)[- ]?(?:years?|yrs?|y/?o)\b)",
}.items()}
_ID_FIELD = re.compile(r"(?i)(?:^|_)(?:(?:person|patient|visit|visit_occurrence|encounter|account|provider|medical_record)_?(?:id|num|number)|mrn|ssn|dob|zip|zipcode|postcode|"
                       r"address|phone|fax|email|name|birth_?(?:date|day)|date|datetime|timestamp)(?:$|_)")
_SITE_FIELD = re.compile(r"(?i)(?:^|_)(?:site|hospital|facility)(?:$|_)")
_AGES = ("age", "age_at_index")
_CONCEPT_ID = re.compile(r"^\d+ - ")  # an event starts with its public OMOP concept id


def _texts(v: Any, where: str) -> Iterable[tuple[str, str]]:
    if isinstance(v, str):
        yield where, v
    elif isinstance(v, Mapping):
        for k, x in v.items():
            yield where, str(k)
            yield from _texts(x, where)
    elif isinstance(v, (list, tuple)):
        for x in v:
            yield from _texts(x, where)
    elif isinstance(v, (int, float)) and not isinstance(v, bool) and float(v).is_integer():
        yield where, str(int(v))


def find_identifiers(stay: Mapping[str, Any], names: Sequence[str], stay_ids: Iterable[str] = ()) -> list[dict[str, str]]:
    """What in a stay of :meth:`ModelRecords.read` could point to a person or an institution: ``{kind, where}``, never the text itself. ``names``
    are matched as whole words in any case; ``stay_ids`` are identifiers that must not appear."""
    found: list[dict[str, str]] = []

    def note(kind: str, where: str) -> None:
        if {"kind": kind, "where": where} not in found:
            found.append({"kind": kind, "where": where})

    words = [n.strip() for n in names if n.strip()]
    listed = re.compile(rf"(?i)(?<!\w)(?:{'|'.join(re.escape(w) for w in words)})(?!\w)") if words else None
    known = [str(s) for s in stay_ids if len(str(s)) >= 4]
    ids = re.compile(rf"(?<!\w)(?:{'|'.join(re.escape(s) for s in known)})(?!\w)") if known else None

    def check(text: str, where: str) -> None:
        for kind, pattern in _PATTERNS.items():
            if pattern.search(text):
                note(kind, where)
        if listed and listed.search(text):
            note("listed name", where)
        if ids and ids.search(text):
            note("identifier of a stay", where)

    s = stay["input"]
    for g in ("features", "encounter_fields"):
        for k, v in (s.get(g) or {}).items():
            if _ID_FIELD.search(k):
                note("field named like an identifier", f"{g}: {k}")
            if listed and listed.search(k.replace("_", " ")):
                note("listed name", f"{g}, a field's name")
            for _, text in _texts(v, g) if not k.endswith("_concept_id") else ():  # a public OMOP code
                check(text, f"{g}: {k}")
    for e in (e for d in s.get("daily_events") or [] for e in d):
        check(_CONCEPT_ID.sub("", e), "daily events")
    for e in (e for v in s.get("earlier_visits") or [] for e in v["events"]):
        check(_CONCEPT_ID.sub("", e), "earlier visits")
    for v in (v for d in s.get("daily_values") or [] for v in d.values()):  # their names are public OMOP codes
        for _, text in _texts(v, ""):
            check(text, "daily values")
    for m in stay["models"]:
        for k in ("model_id", "version", "labels"):  # they name the model: a version may hold the run's cutoff date
            for _, text in _texts(m.get(k), k):
                if listed and listed.search(text.replace("_", " ")):
                    note("listed name", f"model's {k}")
        for k in ("reason", "details"):
            for _, text in _texts(m.get(k), k):
                check(text, "agent's text" if k == "details" else "model's reason")
    return found


def _without_identifiers(r: Mapping[str, Any], include_text: bool, removed: dict[str, int]) -> dict[str, Any]:
    def count(what: str, n: int = 1) -> None:
        if n:
            removed[what] = removed.get(what, 0) + n

    s = {k: v for k, v in r["input"].items() if k != "site"}
    count("site of the stay", "site" in r["input"])
    for g in ("features", "encounter_fields"):
        if g in s:
            keep = {k: v for k, v in s[g].items() if not _SITE_FIELD.search(k)}
            count("fields that name a site", len(s[g]) - len(keep))
            for a in _AGES:
                if isinstance(keep.get(a), (int, float)) and keep[a] > 89:
                    keep[a] = 90
                    count("ages over 89, shown as 90")
            s[g] = keep
    models = []
    for m in r["models"]:
        m = dict(m)
        if m.get("details") is not None and not include_text:
            m["details"] = None
            count("agents' texts and tool calls")
        models.append(m)
    count("time of scoring and numbers that link to the stay")
    return {"input": s, "models": models}


def copy_without_identifiers(records: ModelRecords, out: str | Path, *, names: Sequence[str], response_ids: Sequence[str] | None = None,
                             key: StayKey | None = None, include_text: bool = False, leave_out_findings: bool = False) -> dict[str, Any]:
    """Pages and table for reviewers elsewhere, in the new folder ``out``; returns what was removed, checked and found.

    Always left out: the link to the stay, the time of scoring, the site, and agents' texts unless ``include_text``; ages over 89 become 90. The
    rest is searched for identifiers (:func:`find_identifiers`); ``names`` (institutions, clinicians, computers) is needed because this package
    cannot know them. One finding stops the copy, unless ``leave_out_findings`` leaves those stays out. Stays get a random code;
    :meth:`ModelRecords.find_code` leads back. The function sends nothing anywhere."""
    names = [n.strip() for n in names if n.strip()]
    if not names:
        raise RecordError("the check needs a list of names that must not appear (institutions, clinicians, computers).")
    out = _private(Path(out))
    if out.exists() and any(out.iterdir()):
        raise RecordError("the folder for the copy must be new or empty.")
    ids = records.ids() if response_ids is None else list(response_ids)
    stay_ids = set(key.stays().values()) if key else set()
    removed: dict[str, int] = {}
    kept, kinds, bad = [], {}, []
    for i in ids:
        mine: dict[str, int] = {}
        r = _without_identifiers(records.read(i), include_text, mine)
        found = find_identifiers(r, names, stay_ids)
        if found:
            bad.append({"response_id": i, "found": found})
            for f in found:
                kinds.setdefault(f["kind"], {}).setdefault(f["where"], 0)
                kinds[f["kind"]][f["where"]] += 1
        else:
            kept.append((i, r))
            for k, n in mine.items():
                removed[k] = removed.get(k, 0) + n
    report = {"stays_checked": len(ids), "stays_with_findings": len(bad), "stays_copied": 0, "removed": removed, "findings": kinds,
              "searched_for": [*_PATTERNS, "field named like an identifier", f"{len(names)} listed names", f"{len(stay_ids)} identifiers from the key file" if key
                               else "identifiers of stays: not searched, no key file was given"],
              "limits": "The check finds patterns and listed names. It cannot promise that a free text names nobody."}
    if bad:  # which stays: only in the private folder
        (records.folder / "last_copy_findings.json").write_text(json.dumps(bad, indent=1), encoding="utf-8")
    if (bad and not leave_out_findings) or not kept:
        return report
    codes = records._new_codes([i for i, _ in kept])
    kept.sort(key=lambda e: codes[e[0]])  # not in the order of scoring
    _write_folder(out, [(codes[i], f"Stay {codes[i]}", r) for i, r in kept])
    report["stays_copied"] = len(kept)
    (out / "identifier_check.json").write_text(json.dumps({**report, "findings": {k: sum(v.values()) for k, v in kinds.items()}}, indent=1), encoding="utf-8")
    return report

