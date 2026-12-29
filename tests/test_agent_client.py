"""omop_etl.agent_client on made-up patients: what a language model can see through the gate, whatever it asks."""

from __future__ import annotations

import datetime as dt
import json
import random
import re
import sys
from pathlib import Path

import duckdb
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "python"))

import omop_etl  # noqa: E402
from omop_etl.agent_client import AgentClient  # noqa: E402

DDL = Path(__file__).resolve().parent.parent / "inst" / "extdata" / "5.4" / "duckdb" / "OMOPCDM_duckdb_5.4_ddl.sql"
ADMISSION, DISCHARGE = dt.date(2021, 3, 1), dt.date(2021, 3, 5)
PERSON, OTHER = 7001234, 7005678


def record(con, table, number, person, concept, day, value=None, unit=None):
    prefix = {"condition_occurrence": "condition", "drug_exposure": "drug"}.get(table, table)
    date = {"condition_occurrence": "condition_start_date", "drug_exposure": "drug_exposure_start_date"}.get(table, f"{table}_date")
    row = {f"{table}_id": number, "person_id": person, f"{prefix}_concept_id": concept, date: day, f"{prefix}_type_concept_id": 32817}
    if table == "measurement":
        row.update(value_as_number=value, unit_concept_id=unit, measurement_source_value="SECRET TEXT")
    if table == "drug_exposure":
        row["drug_exposure_end_date"] = day
    con.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", list(row.values()))


def database(extra=False):
    con = duckdb.connect()
    con.execute(DDL.read_text(encoding="utf-8").replace("@cdmDatabaseSchema.", ""))
    for c in range(1, 9):
        con.execute("INSERT INTO concept VALUES (?, ?, 'Condition', 'X', 'X', NULL, 'x', '1970-01-01', '2099-12-31', NULL)", [c, f"concept {c}"])
    rng = random.Random(3)
    for i in range(40):
        table = rng.choice(["condition_occurrence", "drug_exposure", "measurement"])
        day = ADMISSION + dt.timedelta(rng.randrange(-30, 5))
        record(con, table, 100 + i, PERSON, rng.randrange(1, 7), day, *((rng.choice([None, 1.5, 2.5]), rng.choice([None, 8])) if table == "measurement" else ()))
    if extra:  # nothing here may be noticed: other patients, later records, a readmission and a death
        for i in range(60):
            later = rng.random() < .5
            record(con, rng.choice(["condition_occurrence", "measurement"]), i, PERSON if later else OTHER, rng.randrange(1, 9),
                   DISCHARGE + dt.timedelta(rng.randrange(1, 40)) if later else ADMISSION - dt.timedelta(rng.randrange(20)))
        record(con, "condition_occurrence", 90, PERSON, 8, DISCHARGE + dt.timedelta(1))   # the day after discharge, a concept seen nowhere else
        con.execute("INSERT INTO visit_occurrence (visit_occurrence_id, person_id, visit_concept_id, visit_start_date, visit_end_date, visit_type_concept_id) "
                    "VALUES (1, ?, 9201, '2021-03-15', '2021-03-18', 32817)", [PERSON])
        con.execute("INSERT INTO death (person_id, death_date) VALUES (?, '2021-03-20')", [PERSON])
    return con


@pytest.fixture(scope="module")
def plain():
    con = database()
    yield con
    con.close()


def client(con, **kw):
    return AgentClient(con, **{"site": "Site A", "person_id": PERSON, "admission": ADMISSION, "discharge": DISCHARGE, "stay_ref": "stay 17", "max_requests": 20, **kw})


def careless_model(seed):
    """Asks at random, inside and outside the rules, and lets its next request depend on what it was shown."""
    rng = random.Random(seed)

    def ask(last):
        rng.seed(f"{seed} {rng.random()} {json.dumps(last)}")
        a, b = rng.randrange(-35, 12), rng.randrange(-35, 12)
        return rng.choice([("record_on", {"day": a}), ("changes", {"from_day": a, "to_day": b}), ("concept_meaning", {"concept_id": rng.randrange(-1, 12)}),
                           ("record_on", {"day": a, "person_id": OTHER}), ("sql", {"query": "SELECT * FROM death"}), ("record_on", {"day": "0; DROP TABLE death"})])
    return ask


def test_nothing_forbidden_can_be_noticed(plain):
    changed, seen = database(extra=True), set()
    for seed in range(12):
        logs = []
        for con in (plain, changed):
            c, ask, last = client(con), careless_model(seed), None
            for _ in range(22):
                last = c.request(*ask(last))
                seen.add((last["status"], *sorted(last)))
            c.answer({"risk": 0.2, "evidence": ["r1"]})
            logs.append(c.log)
        assert logs[0] == logs[1]
    for day in range(5):                                             # each day by hand too: random requests can miss the last one
        for ask in (("record_on", {"day": day}), ("changes", {"from_day": -30, "to_day": day})):
            assert client(plain).request(*ask) == client(changed).request(*ask)
    assert len(seen) == 4                                            # refusals and all three tools were exercised
    changed.close()


def test_record_holds_the_right_rows_without_dates_or_numbers_of_people(plain):
    c = client(plain)
    out = c.request("record_on", {"day": 4})["records"]
    want = {(d, "measurement", k) for d, k in plain.execute("SELECT date_diff('day', DATE '2021-03-01', measurement_date), measurement_concept_id FROM measurement").fetchall()}
    assert {(r["day"], r["domain"], r["concept_id"]) for r in out if r["domain"] == "measurement"} == want
    assert all(set(r) == {"ref", "day", "domain", "concept_id", "name", "value", "unit"} for r in out)
    before = c.request("record_on", {"day": -10})["records"]
    assert before == [r for r in out if r["day"] <= -10] and before  # the same reference for the same record
    text = json.dumps([out, c.request("changes", {"from_day": -10, "to_day": 4})], allow_nan=False)
    assert not re.search(r"\d{4}-\d\d|SECRET|stay 17|" + str(PERSON), text)


def test_changes_are_named_and_leave_out_what_stayed(plain):
    found = client(plain).request("changes", {"from_day": -30, "to_day": 4})["changes"]
    assert found and "UNCHANGED" not in {r["change"] for r in found} and all(r["name"] == f"concept {r['concept_id']}" for r in found)
    assert client(plain).request("changes", {"from_day": 0, "to_day": 0}) == {"status": "ok", "changes": []}


@pytest.mark.parametrize("tool, arguments", [
    ("sql", {"query": "SELECT 1"}), (None, None), (["record_on"], {"day": 0}), ("_names", {"ids": 1}), ("record_on", None), ("record_on", {}), ("record_on", {"day": 5}),
    ("record_on", {"day": True}), ("record_on", {"day": 0.0}), ("record_on", {"day": -10 ** 9}), ("record_on", {"day": 0, "person_id": OTHER}),
    ("changes", {"from_day": 2, "to_day": 1}), ("changes", {"from_day": 0, "to_day": 5}), ("concept_meaning", {"concept_id": 0}),
    ("concept_meaning", {"concept_id": 2 ** 63})])
def test_refused_and_logged(plain, tool, arguments):
    c = client(plain)
    out = c.request(tool, arguments)
    assert set(out) == {"status", "reason"} and out["status"] == "refused"
    assert [(e["number"], e["stay"], e["tool"], e["result"]) for e in c.log] == [(1, "stay 17", tool, out)]


def test_limit_counts_refused_requests(plain):
    c = client(plain, max_requests=2)
    assert [c.request(*q)["status"] for q in [("sql", {}), ("record_on", {"day": 0}), ("record_on", {"day": 0})]] == ["refused", "ok", "refused"]
    assert len(c.log) == 3


def test_unknown_concept_has_no_name(plain):
    assert client(plain).request("concept_meaning", {"concept_id": 5})["name"] == "concept 5"
    assert client(plain).request("concept_meaning", {"concept_id": 999})["name"] is None


@pytest.mark.parametrize("claim", [None, "0.2", {"risk": 0.2}, {"risk": 1.2, "evidence": []}, {"risk": float("nan"), "evidence": []}, {"risk": True, "evidence": []},
                                   {"risk": 0.2, "evidence": ["r9999"]}, {"risk": 0.2, "evidence": [["r1"]]}, {"risk": 0.2, "evidence": "r1"},
                                   {"risk": 0.2, "evidence": [], "champion_risk": 0.3}])
def test_an_unusable_answer_is_missing(plain, claim):
    c = client(plain)
    c.request("record_on", {"day": 0})
    out = c.answer(claim)
    assert out["status"] == "missing" and out["risk"] is None and out["reason"] and c.log[-1]["result"] == out


def test_a_usable_answer_closes_the_stay(plain):
    c = client(plain)
    c.request("record_on", {"day": 0})
    assert c.answer({"risk": 0, "evidence": ["r1", "r2"]})["risk"] == 0.0
    assert c.request("record_on", {"day": 0})["status"] == "refused"
    with pytest.raises(RuntimeError):
        c.answer(None)


def test_no_reply_without_a_log_entry_and_failures_are_logged(plain):
    def broken(entry):
        raise OSError("disk full")
    with pytest.raises(OSError):
        client(plain, on_log=broken).request("record_on", {"day": 0})
    empty, entries = duckdb.connect(), []
    c = client(empty, on_log=entries.append)
    with pytest.raises(duckdb.Error):
        c.request("record_on", {"day": 0})
    assert entries[0]["result"] == {"status": "failed", "reason": "CatalogException"}


@pytest.mark.parametrize("bad", [dict(discharge="2021-02-01"), dict(max_requests=0), dict(admission=None), dict(site="")])
def test_a_stay_that_makes_no_sense(plain, bad):
    with pytest.raises(ValueError):
        client(plain, **bad)


def test_a_pooled_database_is_refused():
    con = database()
    con.execute("ALTER TABLE measurement ADD COLUMN site_id VARCHAR DEFAULT 'Site A'")
    assert client(con).request("record_on", {"day": 4})["records"]
    record(con, "measurement", 999, PERSON, 1, ADMISSION)            # the same number at another site is another person
    con.execute("UPDATE measurement SET site_id = 'Site B' WHERE measurement_id = 999")
    with pytest.raises(ValueError, match="several sites"):
        client(con)
    con.close()


def test_outside_the_stable_api():
    assert "AgentClient" not in omop_etl.__all__
