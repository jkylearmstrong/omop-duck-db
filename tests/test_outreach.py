"""omop_etl.outreach on made-up patients: the daily list, contacts, corrections, opt-outs, missed days, the champion rule and the totals."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path[:0] = [str(Path(__file__).resolve().parent.parent / "python"), str(Path(__file__).resolve().parent)]

from omop_etl import outreach as O  # noqa: E402
from omop_etl import registry as R  # noqa: E402
from omop_etl.cli import main as cli  # noqa: E402
from omop_etl.model_bundle import write_model_bundle  # noqa: E402

SPEC = {"features": [{"name": "a", "dtype": "float", "impute": 0.0}]}


@pytest.fixture()
def reg(tmp_path):
    for m, c in (("champ", 1.0), ("other", 0.5)):
        b = write_model_bundle(tmp_path / m, name=m, version="1", feature_spec=SPEC, risk_tiers=[{"name": "standard", "min": 0.0}, {"name": "high", "min": 0.2}],
                               components=[{"kind": "logistic", "filename": "glm.json", "content": {"intercept": -2.0, "coef": [c]}}])
        R.register(tmp_path / "reg", b, model_id=m, by="k")
    R.promote(tmp_path / "reg", "champ", by="k", reason="first")
    return tmp_path / "reg"


@pytest.fixture()
def go(tmp_path, reg):
    rec = O.OutreachRecord(tmp_path / "private")

    def daily(day, rows=(), capacity=10, model_id="champ", **rules):
        df = pd.DataFrame(list(rows), columns=["stay", "person", "discharge_date", "risk"])
        return rec.daily(df, registry=reg, model_id=model_id, capacity=capacity, day=day, rules=rules)["stay"].tolist()

    daily.rec = rec
    return daily


THREE = [("s1", "p1", "2024-03-01", 0.5), ("s2", "p2", "2024-03-01", 0.3), ("s3", "p3", "2024-03-01", 0.1)]


def test_who_is_listed_from_day_to_day(go):
    rec = go.rec
    assert go("2024-03-01", THREE) == ["s1", "s2"]  # s3 is not in the high tier
    rec.contact("s1", when="2024-03-01 10:30", how="phone", by="nurse", result="reached")
    rec.contact("s2", when="2024-03-01", how="phone", by="nurse", result="no_answer")
    assert go("2024-03-02") == []  # one was reached, the other is tried again after two days
    assert go("2024-03-03") == ["s2"] and rec.list_of("2024-03-03").loc[0, ["reason", "tries"]].tolist() == ["try_again", 1]
    rec.contact("s2", when="2024-03-03", how="phone", by="nurse", result="reached", next_date="2024-03-10")
    assert go("2024-03-09") == []
    assert go("2024-03-10", [("s4", "p4", "2024-03-10", 0.9)]) == ["s2", "s4"]  # an agreed follow-up comes before a higher risk
    assert go("2024-03-11") == ["s2", "s4"]  # nobody entered a contact: both are due again
    rec.close("s4", when="2024-03-11", by="nurse", reason="readmitted")
    assert go("2024-03-31") == ["s2"] and go("2024-04-01") == []  # day 30 is the last one
    assert rec.history("s1")["time"].tolist() == ["10:30"]


def test_the_same_day_gives_the_same_list_and_missed_days_are_counted(go):
    first = go("2024-03-01", THREE, capacity=1)
    assert first == ["s1"] and go("2024-03-01", [("s9", "p9", "2024-03-01", 0.99)], capacity=5) == first
    assert go("2024-03-05", capacity=5) == ["s1", "s2"]  # what waited is caught up
    t = go.rec.totals()
    assert (t["runs"], t["missed_days"], t["waiting_after_last_run"]) == (2, 3, 0) and go.rec.totals("2024-03-01")["waiting_after_last_run"] == "<11"
    with pytest.raises(O.OutreachError, match="not made for the past"):
        go("2024-03-04")


def test_three_tries_a_new_stay_and_opting_out(go):
    rec = go.rec
    go("2024-03-01", THREE)
    for d in ("01", "03", "05"):
        rec.contact("s1", when=f"2024-03-{d}", how="phone", by="nurse", result="no_answer")
    assert go("2024-03-08") == ["s2"]  # three tries are enough
    assert go("2024-03-09", [("s1b", "p1", "2024-03-09", 0.6)]) == ["s1b", "s2"]  # a new stay starts again
    e = rec.contact("s1b", when="2024-03-09", how="phone", by="nurse", result="opted_out")
    assert go("2024-03-12", [("s1c", "p1", "2024-03-12", 0.9)]) == ["s2"]  # holds for the person, not for the stay
    rec.take_back(e, when="2024-03-12", by="nurse")  # it was entered for the wrong patient
    assert go("2024-03-13") == ["s1c", "s2"] and rec.history("s1b")["kind"].tolist() == ["contact", "take_back"]
    with pytest.raises(O.OutreachError, match="taken back before"):
        rec.take_back(e, when="2024-03-13", by="nurse")
    rec.close("s2", when="2024-03-13", by="nurse", reason="died")
    assert go("2024-03-14", [("s2b", "p2", "2024-03-14", 0.9)]) == ["s1c"]


def test_a_promised_call_survives_a_newer_stay(go):
    rec = go.rec
    go("2024-03-01", THREE)
    rec.contact("s1", when="2024-03-01", how="phone", by="nurse", result="reached", next_date="2024-03-10")
    rec.contact("s2", when="2024-03-01", how="phone", by="nurse", result="reached", next_date="2024-03-10")
    new = [("s1b", "p1", "2024-03-05", 0.1), ("s2b", "p2", "2024-03-05", 0.9)]  # one newer stay of low risk, one of high risk
    assert go("2024-03-05", new) == ["s2b"]  # the high one is called at once
    assert go("2024-03-10") == ["s1", "s2"]  # the promised calls; nobody is listed twice
    rec.contact("s1", when="2024-03-10", how="phone", by="nurse", result="no_answer")
    rec.contact("s2", when="2024-03-10", how="phone", by="nurse", result="reached")
    assert go("2024-03-11") == ["s2b"]  # s2's promise is settled, so the newest stay is next
    assert go("2024-03-12") == ["s2b", "s1"]  # no answer does not end a promise: it is tried again, in the order of the risk
    rec.contact("s1b", when="2024-03-12", how="phone", by="nurse", result="reached")
    assert go("2024-03-14") == ["s2b"]  # reached about the newer stay: settled too


def test_a_promise_ends_with_a_close_or_the_window(go):
    rec = go.rec
    go("2024-03-01", THREE)
    for s in ("s1", "s2"):
        rec.contact(s, when="2024-03-01", how="phone", by="nurse", result="reached", next_date="2024-03-10")
    go("2024-03-05", [("s1b", "p1", "2024-03-05", 0.1), ("s2b", "p2", "2024-03-05", 0.1)])
    rec.close("s1", when="2024-03-06", by="nurse", reason="other")
    assert go("2024-03-31") == ["s2"] and go("2024-04-01") == []


def test_only_the_champion_lists_a_stay(go):
    with pytest.raises(O.OutreachError, match="Only the champion"):
        go("2024-03-01", THREE, model_id="other")
    with pytest.raises(O.OutreachError, match="no list"):
        go.rec.list_of("2024-03-01")


def test_nothing_is_overwritten(go):
    go("2024-03-01", THREE)
    go.rec.contact("s1", when="2024-03-01", how="phone", by="nurse", result="reached")
    con = sqlite3.connect(go.rec.path)
    for q in ("DELETE FROM events", "UPDATE events SET result = 'declined'", "DELETE FROM lists", "UPDATE stays SET risk = 0", "DELETE FROM runs"):
        with pytest.raises(sqlite3.IntegrityError, match="only added"):
            con.execute(q)
    con.close()


def test_wrong_input_changes_nothing(go):
    for bad in ([("s1", "p1", "2024-03-02", 0.5)], [("s1", "p1", None, 0.5)], [("s1", "p1", "2024-03-01", 1.5)], [("s1", "p1", "2024-03-01", None)], [THREE[0], THREE[0]]):
        with pytest.raises(O.OutreachError):
            go("2024-03-01", bad)
    with pytest.raises(O.OutreachError, match="tiers"):
        go("2024-03-01", THREE, tiers=["very high"])
    with pytest.raises(O.OutreachError, match="unknown rule"):
        go("2024-03-01", THREE, windw_days=3)
    go("2024-03-01", THREE)
    with pytest.raises(O.OutreachError, match="another person") as e:
        go("2024-03-02", [("s7", "p7", "2024-03-02", 0.9), ("s1", "p8", "2024-03-01", 0.5)])
    assert "s1" not in str(e.value) and len(go.rec.contacted()) == 3  # nothing of this batch was kept
    for kw in (dict(how="fax"), dict(result="fine"), dict(by=" "), dict(when="2024-02-28"), dict(when="2999-01-01"), dict(next_date="2024-03-01")):
        with pytest.raises(O.OutreachError):
            go.rec.contact("s1", **{**dict(when="2024-03-01", how="phone", by="nurse", result="reached"), **kw})
    with pytest.raises(O.OutreachError, match="not in the record"):
        go.rec.contact("s99", when="2024-03-01", how="phone", by="nurse", result="reached")


def test_random_order_is_fixed_and_does_not_follow_the_risk(go):
    rows = [(f"s{i}", f"p{i}", "2024-03-01", 0.2 + i / 1000) for i in range(400)]
    got = go("2024-03-01", rows, capacity=100, first="random")
    risk = np.array([int(s[1:]) for s in got])
    assert abs(risk.mean() - 199.5) < 35 and got != sorted(got, key=lambda s: -int(s[1:]))
    assert go("2024-03-02", capacity=100, first="random") == got  # nobody was contacted, so the queue is the same


def test_contacted_and_totals_hold_what_an_evaluation_needs(go):
    go("2024-03-01", THREE)
    go.rec.contact("s1", when="2024-03-01", how="phone", by="nurse", result="no_answer")
    go.rec.contact("s1", when="2024-03-03", how="portal", by="nurse", result="reached")
    c = go.rec.contacted().set_index("stay")
    assert c.loc["s1"].tolist() == [True, "2024-03-01", "2024-03-03", 2] and c.loc["s3", "listed"] == False and c.loc["s2", "tries"] == 0  # noqa: E712
    t = json.dumps(go.rec.totals())
    assert '"stays_listed": "<11"' in t and "s1" not in t and "p1" not in t


def test_a_folder_in_a_repository_is_refused(tmp_path):
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    with pytest.raises(Exception, match="git repository"):
        O.OutreachRecord(tmp_path / "repo" / "outreach")


def test_command_line(tmp_path, reg, capsys):
    pd.DataFrame(THREE, columns=["stay", "person", "discharge_date", "risk"]).to_csv(tmp_path / "d.csv", index=False)
    rec = ["--record", str(tmp_path / "private")]
    assert cli(["outreach", "report", *rec]) == 2
    daily = ["outreach", "daily", *rec, "--registry", str(reg), "--discharges", str(tmp_path / "d.csv"), "--capacity", "5", "--day", "2024-03-01"]
    assert cli([*daily, "--model-id", "other"]) == 2 and cli([*daily, "--model-id", "champ"]) == 0
    assert pd.read_csv(tmp_path / "private" / "list_2024-03-01.csv")["stay"].tolist() == ["s1", "s2"]
    out = capsys.readouterr()
    assert "s1" not in out.out + out.err
    assert cli(["outreach", "contact", *rec, "--day", "2024-03-01", "--time", "09:15", "--stay", "s1", "--how", "phone", "--by", "nurse", "--result", "reached"]) == 0
    entry = capsys.readouterr().out.strip()
    assert cli(["outreach", "take-back", *rec, "--day", "2024-03-01", "--entry", entry, "--by", "nurse"]) == 0
    assert cli(["outreach", "close", *rec, "--day", "2024-03-02", "--stay", "s1", "--by", "nurse", "--reason", "other"]) == 0
    assert cli(["outreach", "report", *rec]) == 0 and '"runs": 1' in capsys.readouterr().out


def test_an_opt_out_during_the_day_leaves_the_list_already_made(go):
    rec = go.rec
    assert go("2024-03-01", THREE) == ["s1", "s2"]
    wrong = rec.contact("s1", when="2024-03-01", how="phone", by="nurse", result="opted_out")
    assert go("2024-03-01") == rec.list_of("2024-03-01")["stay"].tolist() == ["s2"]
    assert rec.list_of("2024-03-01", as_made=True)["stay"].tolist() == ["s1", "s2"]
    rec.take_back(wrong, when="2024-03-01", by="nurse")
    rec.close("s2", when="2024-03-01", by="nurse", reason="readmitted")
    assert go("2024-03-01") == ["s1"]


def lean_list(stays, log, day):
    """``eligible``, ``due``, ``blocked`` and the order of formal/Outreach.lean, restated. ``log``: tuples (kind, stay, day, result, next), or
    ("take_back", number of the entry)."""
    counting = [e for i, e in enumerate(log) if ("take_back", i) not in log and e[0] != "take_back"]
    person = {s: p for s, p, _, _ in stays}
    promise = {}  # the person's open promise: the last agreed date, until they are reached without a new one
    for e in counting:
        if e[0] == "contact" and e[4] is not None:
            promise[person[e[1]]] = e[1]
        elif e[0] == "contact" and e[3] in ("reached", "declined"):
            promise.pop(person[e[1]], None)
    ready = {}
    for s, p, left, risk in stays:
        mine = [e for e in counting if e[1] == s and e[0] == "contact" and e[3] != "opted_out"]
        if not mine:
            due = True
        elif mine[-1][4] is not None:
            due = mine[-1][4] <= day
        else:
            due = mine[-1][3] == "no_answer" and mine[-1][2] + 2 <= day and len(mine) < 3
        blocked = any(person[e[1]] == p and e[3] in ("opted_out", "died") for e in counting)
        if risk >= 0.2 and 0 <= day - left <= 30 and not blocked and due and not any(e[0] == "close" and e[1] == s for e in counting):
            ready[s] = (not (mine and mine[-1][4] is not None), -risk, s)  # agreed follow-ups first, then the highest risk
    out = []
    for s, p, left, _ in stays:
        newest = all((o[2], o[0]) <= (left, s) for o in stays if o[1] == p and o[2] <= day)
        if s in ready and (promise.get(p) == s or (newest and promise.get(p) not in ready)):
            out.append(ready[s])
    return [x[2] for x in sorted(out)]


@pytest.mark.parametrize("seed", range(6))
def test_the_list_follows_the_rules_of_the_lean_model(go, seed):
    """Forty days of random discharges and entries: each day's list is the one the restated rules give."""
    rng = np.random.default_rng(seed)
    start = pd.Timestamp("2024-01-01")
    at = lambda k: start + pd.Timedelta(days=int(k))  # noqa: E731
    rec, stays, log, ids, listed_any = go.rec, [], [], [], 0
    capacity = 3 if seed % 2 else 100
    for day in range(40):
        new = []
        for _ in range(int(rng.integers(0, 4))):
            p = f"p{rng.integers(0, 25)}"
            stays.append((f"s{len(stays):03d}", p, day, float(rng.choice([0.1, 0.3, 0.6]))))
            new.append((stays[-1][0], p, at(day), stays[-1][3]))
        got = go(at(day), new, capacity=capacity)
        assert got == lean_list(stays, log, day)[:capacity]
        listed_any += len(got)
        for s in got:
            u = rng.random()
            if u < 0.5:
                result = str(rng.choice(["reached", "declined", "no_answer", "no_answer", "no_answer"]))
                nxt = int(day + rng.integers(1, 8)) if rng.random() < 0.3 else None
                ids.append(rec.contact(s, when=at(day), how="phone", by="nurse", result=result, next_date=None if nxt is None else at(nxt)))
                log.append(("contact", s, day, result, nxt))
            elif u < 0.56:
                ids.append(rec.contact(s, when=at(day), how="phone", by="nurse", result="opted_out"))
                log.append(("contact", s, day, "opted_out", None))
            elif u < 0.62:
                reason = str(rng.choice(["died", "readmitted"]))
                ids.append(rec.close(s, when=at(day), by="nurse", reason=reason))
                log.append(("close", s, day, reason, None))
        if ids and rng.random() < 0.2:
            i = int(rng.integers(0, len(ids)))
            if log[i][0] != "take_back" and ("take_back", i) not in log:
                ids.append(rec.take_back(ids[i], when=at(day), by="nurse"))
                log.append(("take_back", i))
    assert listed_any > 50 and any(e[0] == "take_back" for e in log)


def test_two_sites_need_two_records(go, reg):
    df = pd.DataFrame(THREE, columns=["stay", "person", "discharge_date", "risk"])
    run = lambda d: go.rec.daily(d, registry=reg, model_id="champ", capacity=5, day="2024-03-01")  # noqa: E731
    with pytest.raises(O.OutreachError, match="more than one site"):
        run(df.assign(site_source=["a", "a", "b"]))
    assert len(run(df.assign(site_source="a"))) == 2
