"""Who was contacted after discharge, when and how, and whom to contact next (experimental, outside the 1.0.0 API).

A record of contacts and a daily list for the team that makes them. It contacts nobody itself::

    omop-duckdb outreach daily --record <private folder> --registry <registry> --discharges scored.csv --capacity 40
    omop-duckdb outreach contact --record <private folder> --stay <stay> --how phone --by "transition nurse" --result reached
    omop-duckdb outreach close --record <private folder> --stay <stay> --reason readmitted
    omop-duckdb outreach report --record <private folder>        # totals only

* **Only the champion puts a stay on the list.** The risks must carry the id of the registry's champion; any other model is refused.
* **Nothing is overwritten.** Contacts, lists and stays are only added, which the database itself enforces. A wrong entry is taken back with
  :meth:`OutreachRecord.take_back`, and both stay visible.
* **One list per day.** Asking again for the same day gives the same list, without the stays that were closed and the people who opted out or died
  since it was made. Days without a run are counted and reported; the next run catches up.
* **A promised call is kept.** When a next date was agreed, a newer stay of the person does not end it: on the day it is due, that call is listed in
  place of the newer stay. It is settled when somebody reaches the person, also about another stay, or by a close. The other rules still hold: the days
  after discharge (``window_days``) and the capacity.
* **One record per site.** Every site numbers its patients and stays itself, so the same number at two sites is two people. Discharges with a
  ``site_source`` column that names more than one site are refused; keep one folder per site.
* **It is patient data.** The folder must be private and outside any git repository. :meth:`OutreachRecord.totals` gives numbers only, and those from
  1 to 10 as ``<11``.
* **Contact changes the outcome.** A readmission that a call prevented looks like a wrong prediction. :meth:`OutreachRecord.contacted` gives the first
  contact of each stay, so that a later evaluation or refit can keep these stays apart. Never use it as a model input.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

import pandas as pd

from omop_etl.model_records import RecordError, _open, _private

__all__ = ["HOW", "RESULTS", "CLOSE_REASONS", "RULES", "OutreachError", "OutreachRecord"]

HOW = ("phone", "portal", "letter", "visit", "text")
RESULTS = ("reached", "no_answer", "message_left", "wrong_number", "declined", "opted_out")
CLOSE_REASONS = ("readmitted", "died", "referred", "other")
#: the rules of the daily list, to be set by the team: ``tiers`` that are contacted, days after discharge that a stay stays open, days between two
#: tries, tries without an answer before it stops, and who comes first when there are more stays than ``capacity``: ``risk`` or ``random``. With
#: ``random``, chance decides within the tier, so stays that were not reached for lack of capacity can serve as a comparison group.
RULES: dict[str, Any] = {"tiers": ("high",), "window_days": 30, "retry_days": 2, "max_tries": 3, "first": "risk", "seed": 0}
_ENDS = {"reached", "declined"}  # after these a stay is listed again only if a next date was given
_COLUMNS = ["stay", "person", "discharge_date", "risk"]


class OutreachError(RecordError):
    """The record or the daily list cannot be written. The message names no patient."""


def _day(v: Any, what: str) -> date:
    t = pd.to_datetime(v, errors="coerce")
    if pd.isna(t):
        raise OutreachError(f"{what} is not a date.")
    return t.date()


def _few(n: int) -> int | str:
    return "<11" if 0 < n < 11 else int(n)


class OutreachRecord:
    """The record in ``folder``."""

    _SCHEMA = """
    CREATE TABLE IF NOT EXISTS stays(stay TEXT PRIMARY KEY, person TEXT NOT NULL, discharge_date TEXT NOT NULL, risk REAL NOT NULL, tier TEXT NOT NULL,
        model_id TEXT NOT NULL, fingerprint TEXT NOT NULL, added_on TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS runs(day TEXT PRIMARY KEY, time TEXT NOT NULL, package_version TEXT NOT NULL, capacity INTEGER NOT NULL, rules TEXT NOT NULL,
        missed_days INTEGER NOT NULL, waiting INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS lists(day TEXT NOT NULL REFERENCES runs, position INTEGER NOT NULL, stay TEXT NOT NULL REFERENCES stays, reason TEXT NOT NULL,
        tries INTEGER NOT NULL, PRIMARY KEY(day, position), UNIQUE(day, stay));
    CREATE TABLE IF NOT EXISTS events(event_id TEXT PRIMARY KEY, written TEXT NOT NULL, day TEXT NOT NULL, time TEXT, stay TEXT NOT NULL REFERENCES stays,
        kind TEXT NOT NULL, how TEXT, by_whom TEXT NOT NULL, result TEXT NOT NULL, next_date TEXT, takes_back TEXT UNIQUE REFERENCES events);
    """ + "".join(f"""
    CREATE TRIGGER IF NOT EXISTS {t}_{a} BEFORE {a} ON {t} BEGIN SELECT RAISE(ABORT, 'entries are only added'); END;"""
                  for t in ("stays", "runs", "lists", "events") for a in ("UPDATE", "DELETE"))

    def __init__(self, folder: str | Path):
        self.path = _private(Path(folder)) / "outreach.sqlite"
        with closing(self._connect()):
            pass

    def _connect(self) -> sqlite3.Connection:
        try:
            con = _open(self.path, self._SCHEMA)
        except (sqlite3.Error, OSError) as exc:
            raise OutreachError(f"the record cannot be opened: {type(exc).__name__}.") from None
        con.row_factory = sqlite3.Row
        return con

    # -- what staff enter

    def _add(self, stay: Any, day: Any, *, kind: str, by: str, result: str, time: str | None = None, how: str | None = None, next_date: Any = None,
             takes_back: str | None = None) -> str:
        if not str(by).strip():
            raise OutreachError("say which role or team made the entry.")
        d = _day(day, "the day")
        nxt = None if next_date is None else _day(next_date, "the next date")
        if nxt is not None and nxt <= d:
            raise OutreachError("the next date must be after the contact.")
        if d > date.today():
            raise OutreachError("the day is in the future.")
        eid = secrets.token_hex(8)
        with closing(self._connect()) as con, con:
            known = con.execute("SELECT discharge_date FROM stays WHERE stay = ?", (str(stay),)).fetchall()
            if not known:
                raise OutreachError("this stay is not in the record.")
            if d.isoformat() < known[0]["discharge_date"]:
                raise OutreachError("the day is before the discharge.")
            con.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (eid, datetime.now(timezone.utc).isoformat(timespec="seconds"), d.isoformat(), time, str(stay), kind, how, str(by).strip(), result,
                         nxt.isoformat() if nxt else None, takes_back))
        return eid

    def contact(self, stay: Any, *, when: Any, how: str, by: str, result: str, next_date: Any = None) -> str:
        """One contact or try: ``when`` (a day or a day with a time), ``how`` (:data:`HOW`), ``by`` (role or team), ``result`` (:data:`RESULTS`) and,
        if one was agreed, the ``next_date``. ``opted_out`` ends contact for the person, also after later stays. Returns the entry's id."""
        if how not in HOW or result not in RESULTS:
            raise OutreachError(f"how is one of {', '.join(HOW)}; result is one of {', '.join(RESULTS)}.")
        if result == "opted_out" and next_date is not None:
            raise OutreachError("a person who opted out has no next date.")
        t = pd.to_datetime(when, errors="coerce")
        clock = None if pd.isna(t) or t == t.normalize() else t.strftime("%H:%M")
        return self._add(stay, when, kind="contact", by=by, result=result, time=clock, how=how, next_date=next_date)

    def close(self, stay: Any, *, when: Any, by: str, reason: str) -> str:
        """Ends the follow-up of a stay (:data:`CLOSE_REASONS`)."""
        if reason not in CLOSE_REASONS:
            raise OutreachError(f"reason is one of {', '.join(CLOSE_REASONS)}.")
        return self._add(stay, when, kind="close", by=by, result=reason)

    def take_back(self, event_id: str, *, when: Any, by: str) -> str:
        """Marks an entry as wrong. It no longer counts, and it stays in the record."""
        with closing(self._connect()) as con:
            row = con.execute("SELECT stay, kind FROM events WHERE event_id = ?", (event_id,)).fetchall()
        if not row or row[0]["kind"] == "take_back":
            raise OutreachError("there is no such entry to take back.")
        try:
            return self._add(row[0]["stay"], when, kind="take_back", by=by, result="wrong_entry", takes_back=event_id)
        except sqlite3.IntegrityError:
            raise OutreachError("this entry was taken back before.") from None

    # -- the daily run

    def daily(self, discharges: pd.DataFrame, *, registry: str | Path, model_id: str, capacity: int, day: Any = None,
              rules: Mapping[str, Any] | None = None) -> pd.DataFrame:
        """Adds new ``discharges`` (columns ``stay``, ``person``, ``discharge_date``, ``risk``) and returns the list of ``day`` (default today).

        ``model_id`` is the model that gave the risks and must be the registry's champion; its bundle gives the tiers. A stay that is known already
        keeps its first risk. A person's newer stay replaces the older one, except on a day when a call agreed for the older one is due. The list holds agreed follow-ups first, then the other open stays, at
        most ``capacity``; what does not fit waits and is considered again in the next run."""
        from omop_etl import __version__
        from omop_etl.registry import champion, load_registered, load_registry
        from omop_etl.risk_tiers import map_risk_tiers

        d = date.today() if day is None else _day(day, "the day")
        r = self._rules(rules)
        if isinstance(capacity, bool) or int(capacity) != capacity or capacity < 0:
            raise OutreachError("capacity must be a whole number, 0 or more.")
        with closing(self._connect()) as con:
            last = con.execute("SELECT max(day) FROM runs").fetchall()[0][0]
            done = con.execute("SELECT 1 FROM runs WHERE day = ?", (d.isoformat(),)).fetchall()
        if done:
            return self.list_of(d)
        if last and d.isoformat() < last:
            raise OutreachError(f"the record has a later run ({last}). Lists are not made for the past.")
        if model_id != champion(registry):
            raise OutreachError("these risks are not the champion's. Only the champion puts a stay on the list.")
        bundle, _ = load_registered(registry, model_id)
        names = {t["name"] for t in bundle.risk_tiers}
        if not set(r["tiers"]) <= names:
            raise OutreachError(f"the champion has the tiers {', '.join(sorted(names))}, not all of {', '.join(r['tiers'])}.")
        mark = load_registry(registry)["models"][model_id]["manifest_sha256"]
        new = self._check(discharges, d)
        new["tier"] = map_risk_tiers(new["risk"], bundle.risk_tiers) if len(new) else []
        try:
            with closing(self._connect()) as con, con:
                con.execute("BEGIN IMMEDIATE")
                for s in new.itertuples(index=False):
                    old = con.execute("SELECT person, discharge_date FROM stays WHERE stay = ?", (s.stay,)).fetchall()
                    if old and (old[0]["person"], old[0]["discharge_date"]) != (s.person, s.discharge_date):
                        raise OutreachError("a stay is in the record with another person or discharge date. Nothing was written.")
                    if not old:
                        con.execute("INSERT INTO stays VALUES (?,?,?,?,?,?,?,?)", (s.stay, s.person, s.discharge_date, s.risk, s.tier, model_id, mark, d.isoformat()))
                due = self._due(con, d, r)
                missed = (d - date.fromisoformat(last)).days - 1 if last else 0
                con.execute("INSERT INTO runs VALUES (?,?,?,?,?,?,?)", (d.isoformat(), datetime.now(timezone.utc).isoformat(timespec="seconds"), __version__,
                                                                        int(capacity), json.dumps(r, sort_keys=True), missed, max(0, len(due) - int(capacity))))
                con.executemany("INSERT INTO lists VALUES (?,?,?,?,?)",
                                [(d.isoformat(), i + 1, s["stay"], s["reason"], s["tries"]) for i, s in enumerate(due[:int(capacity)])])
        except sqlite3.IntegrityError:  # another process made this day's list first
            return self.list_of(d)
        return self.list_of(d)

    @staticmethod
    def _rules(rules: Mapping[str, Any] | None) -> dict[str, Any]:
        unknown = set(rules or {}) - set(RULES)
        if unknown:
            raise OutreachError(f"unknown rule: {', '.join(sorted(unknown))}.")
        r = {**RULES, **(rules or {})}
        r["tiers"] = [r["tiers"]] if isinstance(r["tiers"], str) else list(r["tiers"])
        if r["first"] not in ("risk", "random") or any(int(r[k]) < 1 for k in ("window_days", "retry_days", "max_tries")):
            raise OutreachError("first is 'risk' or 'random'; window_days, retry_days and max_tries are at least 1.")
        return r

    @staticmethod
    def _check(df: pd.DataFrame, d: date) -> pd.DataFrame:
        absent = [c for c in _COLUMNS if c not in df]
        if absent:
            raise OutreachError(f"the discharges have no column {', '.join(absent)}.")
        if "site_source" in df and df["site_source"].nunique(dropna=False) > 1:
            raise OutreachError("the discharges are from more than one site. Ids can repeat between sites, so each site needs its own record. Nothing was written.")
        out = df[_COLUMNS].copy()
        when = pd.to_datetime(out["discharge_date"], errors="coerce")
        risk = pd.to_numeric(out["risk"], errors="coerce")
        if out[["stay", "person"]].isna().any().any() or when.isna().any() or not risk.between(0, 1).all():
            raise OutreachError("a discharge has no id, no date or no risk between 0 and 1. Nothing was written.")
        if (when.dt.date > d).any():
            raise OutreachError("a discharge is after the day of the list. Nothing was written.")
        out = out.assign(stay=out["stay"].astype(str), person=out["person"].astype(str), discharge_date=when.dt.strftime("%Y-%m-%d"), risk=risk.astype(float))
        if out["stay"].duplicated().any():
            raise OutreachError("a stay appears twice in the discharges. Nothing was written.")
        return out.reset_index(drop=True)

    @staticmethod
    def _events(con: sqlite3.Connection, until: date) -> list[sqlite3.Row]:
        """Entries up to a day that were not taken back, oldest first."""
        return con.execute("SELECT * FROM events WHERE day <= ? AND kind <> 'take_back' AND event_id NOT IN "
                           "(SELECT takes_back FROM events WHERE takes_back IS NOT NULL) ORDER BY day, coalesce(time, ''), written, rowid", (until.isoformat(),)).fetchall()

    @staticmethod
    def _ended(events: list[sqlite3.Row], person: Mapping[str, str]) -> tuple[set[str], set[str]]:
        """Stays that were closed, and people who are never to be contacted again."""
        return ({e["stay"] for e in events if e["kind"] == "close"},
                {person[e["stay"]] for e in events if e["result"] == "opted_out" or (e["kind"] == "close" and e["result"] == "died")})

    @staticmethod
    def _promises(events: list[sqlite3.Row], person: Mapping[str, str]) -> dict[str, str]:
        """Per person, the stay with their open promise: the last agreed next date, until somebody reaches them without agreeing a new one."""
        open_: dict[str, str] = {}
        for e in events:
            if e["kind"] != "contact":
                continue
            if e["next_date"]:
                open_[person[e["stay"]]] = e["stay"]
            elif e["result"] in _ENDS:
                open_.pop(person[e["stay"]], None)
        return open_

    def _due(self, con: sqlite3.Connection, d: date, r: Mapping[str, Any]) -> list[dict[str, Any]]:
        stays = [dict(s) for s in con.execute("SELECT * FROM stays ORDER BY discharge_date, added_on, stay").fetchall()]
        newest = {s["person"]: s["stay"] for s in stays}
        person = {s["stay"]: s["person"] for s in stays}
        by_stay: dict[str, list[sqlite3.Row]] = {}
        events = self._events(con, d)
        for e in events:
            by_stay.setdefault(e["stay"], []).append(e)
        closed, out_for_good = self._ended(events, person)
        promises = self._promises(events, person)
        ready = []
        for s in stays:
            seen = by_stay.get(s["stay"], [])
            left = date.fromisoformat(s["discharge_date"])
            if s["tier"] not in r["tiers"] or s["person"] in out_for_good or (d - left).days > r["window_days"] or s["stay"] in closed:
                continue
            tries = [e for e in seen if e["kind"] == "contact"]
            reason = "new"
            if tries:
                e = tries[-1]
                if e["next_date"]:
                    if e["next_date"] > d.isoformat():
                        continue
                    reason = "follow_up"
                elif e["result"] in _ENDS or len(tries) >= r["max_tries"] or d - date.fromisoformat(e["day"]) < timedelta(days=r["retry_days"]):
                    continue
                else:
                    reason = "try_again"
            chance = hashlib.sha256(f"{r['seed']}|{s['stay']}".encode()).hexdigest()  # the same place in the queue every day
            ready.append({**s, "reason": reason, "tries": len(tries), "order": (reason != "follow_up", chance if r["first"] == "random" else -s["risk"], s["stay"])})
        kept = {s["person"] for s in ready if promises.get(s["person"]) == s["stay"]}  # their promised call is due today
        due = [s for s in ready if s["stay"] == (promises if s["person"] in kept else newest)[s["person"]]]
        return sorted(due, key=lambda s: s["order"])

    # -- reading

    def list_of(self, day: Any, *, as_made: bool = False) -> pd.DataFrame:
        """The list that was made for ``day``: one row per stay, with why it is listed and how often it was tried before. Stays closed since then,
        and people who opted out or died since then, are left out, so that a list read again never asks for a contact they refused;
        ``as_made=True`` gives the list as it was made, for looking back. Patient data."""
        d = _day(day, "the day").isoformat()
        with closing(self._connect()) as con:
            if not con.execute("SELECT 1 FROM runs WHERE day = ?", (d,)).fetchall():
                raise OutreachError("there is no list for this day.")
            rows = con.execute("SELECT l.position, l.stay, s.person, s.discharge_date, s.risk, s.tier, l.reason, l.tries FROM lists l JOIN stays s USING (stay) "
                               "WHERE l.day = ? ORDER BY l.position", (d,)).fetchall()
            if not as_made:
                person = {x[0]: x[1] for x in con.execute("SELECT stay, person FROM stays").fetchall()}
                ended = self._ended(self._events(con, date.max), person)
                rows = [x for x in rows if x["stay"] not in ended[0] and x["person"] not in ended[1]]
        return pd.DataFrame([tuple(x) for x in rows], columns=["position", "stay", "person", "discharge_date", "risk", "tier", "reason", "tries"])

    def history(self, stay: Any) -> pd.DataFrame:
        """Every entry about one stay, also those taken back. Patient data."""
        with closing(self._connect()) as con:
            rows = con.execute("SELECT event_id, day, time, kind, how, by_whom, result, next_date, takes_back FROM events WHERE stay = ? ORDER BY day, coalesce(time, ''), written, rowid",
                               (str(stay),)).fetchall()
        return pd.DataFrame([tuple(x) for x in rows], columns=["event_id", "day", "time", "kind", "how", "by", "result", "next_date", "takes_back"])

    def contacted(self) -> pd.DataFrame:
        """Per stay: ``listed`` (was on a list), ``first_try``, ``first_reached`` (days, or empty) and ``tries``. For evaluation, never as a model
        input. Patient data."""
        with closing(self._connect()) as con:
            stays = [x[0] for x in con.execute("SELECT stay FROM stays ORDER BY stay").fetchall()]
            listed = {x[0] for x in con.execute("SELECT DISTINCT stay FROM lists").fetchall()}
            ev = [e for e in self._events(con, date.max) if e["kind"] == "contact"]
        rows = {s: {"stay": s, "listed": s in listed, "first_try": None, "first_reached": None, "tries": 0} for s in stays}
        for e in ev:
            x = rows[e["stay"]]
            x["tries"] += 1
            x["first_try"] = x["first_try"] or e["day"]
            if e["result"] in ("reached", "declined", "opted_out"):
                x["first_reached"] = x["first_reached"] or e["day"]
        return pd.DataFrame(list(rows.values()), columns=["stay", "listed", "first_try", "first_reached", "tries"])

    def totals(self, day: Any = None) -> dict[str, Any]:
        """Numbers only, for one ``day`` or (default) for the whole record; 1 to 10 is given as ``<11``."""
        last = "9999-12-31" if day is None else _day(day, "the day").isoformat()
        first = "" if day is None else last
        with closing(self._connect()) as con:
            runs = con.execute("SELECT * FROM runs WHERE day BETWEEN ? AND ? ORDER BY day", (first, last)).fetchall()
            listed = con.execute("SELECT day, stay FROM lists WHERE day BETWEEN ? AND ?", (first, last)).fetchall()
            ev = [e for e in self._events(con, date.fromisoformat(last)) if e["day"] >= first]
            over = con.execute("SELECT count(*) FROM (SELECT 1 FROM lists l WHERE l.day BETWEEN ? AND ? AND NOT EXISTS "
                               "(SELECT 1 FROM events e WHERE e.stay = l.stay AND e.day >= l.day AND e.kind <> 'take_back' AND e.event_id NOT IN "
                               "(SELECT takes_back FROM events WHERE takes_back IS NOT NULL)) GROUP BY l.stay)", (first, last)).fetchall()[0][0]
        contacts = [e for e in ev if e["kind"] == "contact"]
        return {"runs": len(runs), "missed_days": sum(x["missed_days"] for x in runs), "stays_listed": _few(len({x["stay"] for x in listed})),
                "stays_tried": _few(len({e["stay"] for e in contacts})), "listed_without_an_entry": _few(over),
                "waiting_after_last_run": _few(runs[-1]["waiting"]) if runs else 0,
                "contacts_by_result": {k: _few(sum(e["result"] == k for e in contacts)) for k in RESULTS},
                "contacts_by_how": {k: _few(sum(e["how"] == k for e in contacts)) for k in HOW},
                "closed": {k: _few(sum(e["kind"] == "close" and e["result"] == k for e in ev)) for k in CLOSE_REASONS}}
