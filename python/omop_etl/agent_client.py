"""The gate between a language model and one patient's OMOP record (experimental, outside the 1.0.0 API).

The site's program opens an :class:`AgentClient` for one stay and passes the model's requests to :meth:`AgentClient.request`. The model may ask for
anything; it gets only this patient's records dated up to discharge, and the names of concepts::

    client = AgentClient(con, site="Site A", person_id=1, admission="2021-03-01", discharge="2021-03-05", stay_ref="stay 17", max_requests=limit,
                         on_log=write_to_private_file)
    client.request("record_on", {"day": 0})                       # records dated up to the day of admission
    client.request("changes", {"from_day": 0, "to_day": 4})       # what changed between two days
    client.request("concept_meaning", {"concept_id": 201820})
    client.answer({"risk": 0.12, "evidence": ["r3"]})             # {"status": "ok", "risk": 0.12, ...}, or a missing risk with a reason

Rules (``formal/AgentClient.lean`` proves the main ones for a model of this gate, not for this code):

* A patient is a site and a person number, because numbers repeat across sites: ``con`` holds one site's database, and a pooled one is refused.
* No request can name a patient, a table or a query. Anything that is not one of :data:`TOOLS` is refused.
* A refusal depends on the request, the stay's length and the requests so far, never on what the database holds.
* Days count from admission (0). No date, no person, visit, record or provider number and no source text is returned.
* At most ``max_requests`` requests are considered; refused ones count. There is no default: the limit is to be set from measured use.
* Every request, refused ones too, is one entry in ``log``. With ``on_log``, the entry is handed over first: if that fails, the model gets nothing.
* An answer that is unusable, or cites a record that was not shown, has a missing risk. It is never replaced by another model's.

Limits: a record counts by its date, not by the day it was entered, so a diagnosis coded after discharge and dated at admission is shown. Nothing
behind the gate can notice that, because the database does not hold the day of entry; the Lean file states this limit too. The gate does not judge
whether an answer is right. The log holds patient data: keep it private. This file sends nothing and has no language model in it.
"""

from __future__ import annotations

import datetime as dt
import math
from typing import Any, Callable, Mapping

from omop_etl._duckdb_compat import fetchone
from omop_etl.snapshot_delta import SNAPSHOT_DOMAINS, _day, _events_sql, snapshot_delta

__all__ = ["TOOLS", "AgentClient"]

#: tool: its arguments, all whole numbers
TOOLS = {"record_on": ("day",), "changes": ("from_day", "to_day"), "concept_meaning": ("concept_id",)}
_EARLIEST = -365 * 150


def _whole(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _clean(value: Any) -> Any:
    return None if value is None or value != value else value


class AgentClient:
    """One stay's gate. ``site`` is the site's anonymous label and ``stay_ref`` its own name for the stay; both are written to the log
    and never returned to the model."""

    def __init__(self, con: Any, *, site: str, person_id: int, admission: Any, discharge: Any, stay_ref: str, max_requests: int,
                 on_log: Callable[[dict[str, Any]], None] | None = None):
        self._admission, last = _day(admission, "admission"), _day(discharge, "discharge")
        if last < self._admission:
            raise ValueError("discharge must not be before admission.")
        if not _whole(max_requests) or max_requests < 1:
            raise ValueError("max_requests must be a whole number of at least 1.")
        if not isinstance(site, str) or not site:
            raise ValueError("site must be the site's label.")
        for table, column in con.execute(f"""SELECT table_name, column_name FROM information_schema.columns WHERE column_name IN ('site', 'site_id',
                'site_source', 'site_anon') AND table_name IN ({', '.join(f"'{d[0]}'" for d in SNAPSHOT_DOMAINS.values())})""").fetchall():
            if fetchone(con.execute(f"SELECT count(DISTINCT {column}) FROM {table}"))[0] > 1:
                raise ValueError(f"{table} holds several sites, and person numbers repeat across sites: open one site's database.")
        self._site = site
        self._con, self._person, self._last_day = con, int(person_id), (last - self._admission).days
        self._stay_ref, self._max, self._on_log = stay_ref, max_requests, on_log
        self._refs: dict[tuple, str] = {}
        self._answered = False
        self.log: list[dict[str, Any]] = []

    def request(self, tool: Any, arguments: Any = None) -> dict[str, Any]:
        """``{"status": "ok", ...}`` or ``{"status": "refused", "reason": ...}``. An error of the database is raised to the caller, after it was logged."""
        reason = self._refusal(tool, arguments)
        if reason is not None:
            return self._logged("request", {"tool": tool, "arguments": arguments}, {"status": "refused", "reason": reason})
        try:
            result = {"status": "ok", **getattr(self, f"_{tool}")(**arguments)}
        except Exception as exc:
            self._logged("request", {"tool": tool, "arguments": arguments}, {"status": "failed", "reason": type(exc).__name__})
            raise
        return self._logged("request", {"tool": tool, "arguments": arguments}, result)

    def answer(self, claim: Any) -> dict[str, Any]:
        """The recorded answer: ``status`` ``ok`` with the claimed risk, or ``missing`` with ``risk: None`` and a reason. Closes the stay. Give ``None``
        when the model crashed or said nothing."""
        if self._answered:
            raise RuntimeError("this stay already has its answer.")
        self._answered = True
        reason = self._unusable(claim)
        ok = {"status": "ok", "risk": float(claim["risk"]), "evidence": list(claim["evidence"]), "reason": None} if reason is None else None
        return self._logged("answer", {"claim": claim}, ok or {"status": "missing", "risk": None, "evidence": [], "reason": reason})

    def _logged(self, kind: str, asked: Mapping[str, Any], result: dict[str, Any]) -> dict[str, Any]:
        entry = {"number": len(self.log) + 1, "site": self._site, "stay": self._stay_ref, "last_day": self._last_day, "kind": kind, **asked, "result": result}
        self.log.append(entry)
        if self._on_log is not None:
            self._on_log(entry)
        return result

    def _refusal(self, tool: Any, arguments: Any) -> str | None:
        if self._answered:
            return "the answer was already given"
        if len(self.log) >= self._max:
            return f"the limit of {self._max} requests is reached"
        if not isinstance(tool, str) or tool not in TOOLS:
            return f"the tools are {', '.join(TOOLS)}"
        names = TOOLS[tool]
        if not isinstance(arguments, dict) or set(arguments) != set(names) or not all(_whole(v) for v in arguments.values()):
            return f"{tool} takes {' and '.join(names)}, as whole numbers"
        if tool == "concept_meaning":
            return None if 0 < arguments["concept_id"] < 2 ** 63 else "concept_id is out of range"
        if not all(_EARLIEST <= v <= self._last_day for v in arguments.values()):
            return f"days count from admission (0) and end with the day of discharge ({self._last_day})"
        if tool == "changes" and arguments["from_day"] > arguments["to_day"]:
            return "from_day must not be after to_day"
        return None

    def _unusable(self, claim: Any) -> str | None:
        if claim is None:
            return "no answer"
        if not isinstance(claim, dict) or set(claim) != {"risk", "evidence"} or not isinstance(claim["evidence"], list):
            return "an answer has a risk and a list of evidence, and nothing else"
        risk = claim["risk"]
        if isinstance(risk, bool) or not isinstance(risk, (int, float)) or not math.isfinite(risk) or not 0 <= risk <= 1:
            return "the risk is not a number from 0 to 1"
        shown = set(self._refs.values())
        if not all(isinstance(r, str) and r in shown for r in claim["evidence"]):
            return "the evidence names a record that was not shown"
        return None

    def _date(self, day: int) -> dt.date:
        return self._admission + dt.timedelta(days=day)

    def _names(self, ids: set[int]) -> dict[int, str]:
        if not ids:
            return {}
        return dict(self._con.execute(f"SELECT concept_id, concept_name FROM concept WHERE concept_id IN ({', '.join(map(str, sorted(ids)))})").fetchall())

    def _record_on(self, day: int) -> dict[str, Any]:
        # ordered by what is shown, not by record number
        rows = self._con.execute(f"""
            SELECT DISTINCT date_diff('day', CAST($admission AS DATE), day) AS on_day, domain, concept_id,
                   CASE WHEN isfinite(value) THEN value END AS number, CASE WHEN isfinite(value) THEN unit END AS unit
            FROM ({_events_sql(self._con, list(SNAPSHOT_DOMAINS))}) WHERE day <= $until ORDER BY ALL""",
                                 {"person": self._person, "admission": self._admission, "until": self._date(day)}).fetchall()
        names = self._names({r[2] for r in rows} | {r[4] for r in rows if r[4]})
        return {"records": [{"ref": self._refs.setdefault(r, f"r{len(self._refs) + 1}"), "day": r[0], "domain": r[1], "concept_id": r[2],
                             "name": names.get(r[2]), "value": r[3], "unit": names.get(r[4])} for r in rows]}

    def _changes(self, from_day: int, to_day: int) -> dict[str, Any]:
        found = snapshot_delta(self._con, self._person, self._date(from_day), self._date(to_day)).astype(object).to_dict("records")
        found = [{k: _clean(v) for k, v in r.items()} for r in found if r["delta_kind"] != "UNCHANGED"]
        names = self._names({int(r[k]) for r in found for k in ("concept_id", "unit0", "unit1") if r[k]})
        return {"changes": [{"domain": r["domain"], "concept_id": int(r["concept_id"]), "name": names.get(int(r["concept_id"])), "change": r["delta_kind"],
                             "value_before": r["value0"], "value_after": r["value1"], "unit_before": names.get(r["unit0"]), "unit_after": names.get(r["unit1"])}
                            for r in found]}

    def _concept_meaning(self, concept_id: int) -> dict[str, Any]:
        row = fetchone(self._con.execute("SELECT concept_name, domain_id FROM concept WHERE concept_id = ?", [concept_id]))
        return {"concept_id": concept_id, "name": row[0] if row else None, "domain": row[1] if row else None}
