"""The private record of each stay's responses, its pages, and the copy without identifiers. All stays are made up."""

from __future__ import annotations

import csv
import http.client
import json
import sqlite3
import sys
import threading
from pathlib import Path

import pytest

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parent.parent / "python")]

from omop_etl import cli  # noqa: E402
from omop_etl import model_records as MR  # noqa: E402

TOKEN = "t" * 40
DETAILS = {"base_model": "sha256:abc", "settings": {"temperature": 0}, "text_read": "A made-up stay with <b>two</b> drugs.", "raw_answer": "not a number at all",
           "facts_for": ["two earlier stays"], "facts_against": ["short stay"],
           "tool_calls": [{"tool": "count_labs", "arguments": {"lab": "bun"}, "result": "3", "ms": 4, "error": None}]}


def _stay(**features):
    return {"features": {"age_at_index": 71.0, "lab_bun_last": None, **features}, "daily_events": [["3004410 - lab:N"], []],
            "earlier_visits": [{"days_before": 30, "events": ["201826 - condition - made-up condition"]}], "site": "Site B"}


def _answer(model_id="m1", role="research", **kw):
    return {"model_id": model_id, "role": role, "version": "1-pre_2021-08-01", "fingerprint": "sha256:f", "labels": {"family": "tree", "run": "T1"}, "status": "ok",
            "risk": 0.123456789012345, "inputs_used": ["features"], "values_missing": 1, "reason": None, "ms": 3, "details": None, **kw}


@pytest.fixture
def rec(tmp_path):
    return MR.ModelRecords(tmp_path / "rec")


def test_everything_written_is_read_back(rec):
    answers = [_answer("champ", "champion"), _answer(status="failed", risk=None, reason="unreadable answer", details=DETAILS)]
    [i] = rec.write("/score/patient", [_stay()], [answers], ["ref"])
    r = rec.read(i)
    assert r["input"] == _stay() and r["models"] == answers and r["request_ref"] == "ref" and r["package_version"] and len(i) == 32
    assert rec.ids(refs=["ref"]) == [i] and rec.ids(refs=["x"]) == [] and rec.ids(before="2020-01-01") == [] and rec.ids(before="2999-01-01") == [i]
    with pytest.raises(MR.RecordError):
        rec.read("nobody")
    for bad in ({"thoughts": "x"}, {"raw_answer": 3}, {"tool_calls": [{"arguments": {}}]}, "text"):
        with pytest.raises(MR.RecordError):
            rec.write("r", [_stay(), _stay()], [[_answer()], [_answer(details=bad)]])
    assert rec.ids() == [i]  # all or none


def test_a_folder_in_a_git_repository_is_refused(tmp_path):
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    inside = tmp_path / "repo" / "a" / "b"
    for make in (lambda: MR.ModelRecords(inside), lambda: MR.StayKey(inside / "key.sqlite")):
        with pytest.raises(MR.RecordError, match="git repository"):
            make()
    assert not inside.exists()
    rec = MR.ModelRecords(tmp_path / "rec")
    rec.write("r", [_stay()], [[_answer()]])
    for make in (lambda: MR.write_pages(rec, out=inside), lambda: MR.copy_without_identifiers(rec, inside, names=["x"])):
        with pytest.raises(MR.RecordError, match="git repository"):
            make()


def test_pages_show_every_model_and_run_nothing(rec, tmp_path):
    key = MR.StayKey(tmp_path / "key.sqlite")
    evil = "<script>alert(1)</script>"
    answers = [_answer("r1"), _answer("champ", "champion", risk=0.2), _answer("bad", status="missing_inputs", risk=None, reason=evil),
               _answer("agent", details={**DETAILS, "raw_answer": evil})]
    rec.write("r", [_stay()], [answers], [key.new("visit-77")])
    index = MR.write_pages(rec, key=key)
    page = next(index.parent.glob("stay_*.html")).read_text(encoding="utf-8")
    assert "Stay visit-77" in page and "Stay visit-77" in index.read_text(encoding="utf-8") and "20.0%" in index.read_text(encoding="utf-8")
    assert all(m["model_id"] in page for m in answers) and page.index(">champ<") < page.index(">r1<")
    assert "<script" not in page and "&lt;script&gt;" in page and "&lt;b&gt;two" in page and "count_labs" in page and "Input missing" in page
    assert "BUN (last value)" in page and "not recorded" in page and "not a recommendation for care" in page
    rows = list(csv.DictReader((index.parent / "responses.csv").open(encoding="utf-8")))
    assert [r["model"] for r in rows] == ["r1", "champ", "bad", "agent"] and float(rows[0]["risk"]) == answers[0]["risk"]


def test_deleted_stays_are_gone(rec, tmp_path, capsys):
    key = MR.StayKey(tmp_path / "key.sqlite")
    stays = [_stay(marker_a=1.0), _stay(marker_b=1.0)]
    a, b = rec.write("r", stays, [[_answer()], [_answer()]], [key.new("A1"), key.new("B1")])
    index = MR.write_pages(rec, key=key)
    base = ["model-responses", "delete", "--records", str(rec.folder), "--key", str(key.path)]
    assert cli.main([*base, "--stay", "A1"]) == 0 and "1 stay(s) would be deleted" in capsys.readouterr().out and len(rec.ids()) == 2
    assert cli.main([*base, "--stay", "A1", "--yes"]) == 0
    assert rec.ids() == [b] and set(key.stays().values()) == {"B1"} and b"marker_a" not in rec.path.read_bytes() and b"marker_b" in rec.path.read_bytes()
    assert not (index.parent / f"stay_{a}.html").exists() and (index.parent / f"stay_{b}.html").exists() and not index.exists()
    with sqlite3.connect(rec.path) as con:
        assert con.execute("SELECT count(*) FROM responses").fetchall() == [(1,)]
    assert cli.main([*base, "--yes"]) == 2 and cli.main([*base, "--stay", "A1", "--before", "2999-01-01", "--yes"]) == 2
    assert cli.main([*base, "--before", "2999-01-01", "--yes"]) == 0 and rec.ids() == []


@pytest.mark.parametrize("change, kind", [
    ({"daily_events": [["1 - seen on 2021-03-04"]]}, "date"), ({"daily_events": [["1 - seen March 4, 2021"]]}, "date"), ({"daily_events": [["1 - 03/04/21"]]}, "date"),
    ({"earlier_visits": [{"days_before": 1, "events": ["2 - Dr. Smith"]}]}, "name of a person"), ({"daily_events": [["1 - call 555-123-4567"]]}, "phone or social security number"),
    ({"daily_events": [["1 - a@b.org"]]}, "e-mail or web address"), ({"daily_events": [["1 - record 12345678"]]}, "long number"),
    ({"daily_events": [["1 - North example hospital ward"]]}, "listed name"), ({"features": {"patient_id": 5.0}}, "field named like an identifier"),
    ({"features": {"admitted": 20210304.0}}, "date"), ({"daily_events": [["1 - a 93-year-old"]]}, "age over 89"), ({"daily_events": [["1 - visit-77"]]}, "identifier of a stay"),
])
def test_the_check_finds(rec, tmp_path, change, kind):
    key = MR.StayKey(tmp_path / "key.sqlite")
    [i, _] = rec.write("r", [{**_stay(), **change}, _stay()], [[_answer()]] * 2, [key.new("visit-77"), key.new("visit-78")])
    names = ["north EXAMPLE hospital"]
    got = MR.copy_without_identifiers(rec, tmp_path / "copy", names=names, key=key)
    assert kind in got["findings"] and got["stays_copied"] == 0 and got["stays_with_findings"] == 1 and not (tmp_path / "copy").exists()
    assert json.loads((rec.folder / "last_copy_findings.json").read_text())[0]["response_id"] == i
    got = MR.copy_without_identifiers(rec, tmp_path / "copy", names=names, key=key, leave_out_findings=True)
    assert got["stays_copied"] == 1 and len(list((tmp_path / "copy").glob("stay_*.html"))) == 1


def test_a_clean_copy_leads_back_only_through_the_record(rec, tmp_path, capsys):
    key = MR.StayKey(tmp_path / "key.sqlite")
    stay = _stay(age_at_index=94.0, site_b=1.0, race_concept_id=38003564.0)
    [i] = rec.write("r", [stay], [[_answer(details=DETAILS)]], [key.new("visit-77")])
    (tmp_path / "names.txt").write_text("Example Hospital\n")
    args = ["model-responses", "copy", "--records", str(rec.folder), "--key", str(key.path), "--names", str(tmp_path / "names.txt")]
    assert cli.main([*args, "--out", str(tmp_path / "copy")]) == 0
    got = json.loads(capsys.readouterr().out)
    assert got["findings"] == {} and got["removed"] == {"site of the stay": 1, "fields that name a site": 1, "ages over 89, shown as 90": 1, "agents' texts and tool calls": 1,
                                                        "time of scoring and numbers that link to the stay": 1}
    text = "".join(f.name + f.read_text(encoding="utf-8") for f in (tmp_path / "copy").iterdir())
    code = next((tmp_path / "copy").glob("stay_*.html")).stem[5:]
    text = text.replace(code, "")  # a random code can contain "94" by chance; everything else must not
    r = rec.read(i)
    for secret in (i, i[:8], r["request_ref"], r["input_sha256"], r["time"][:10], "visit-77", "Site B", "94", "Example Hospital", "made-up stay", "count_labs"):
        assert secret not in text, secret
    assert rec.find_code(code) == i and rec.read(i)["input"] == stay  # the record itself is unchanged
    assert cli.main([*args, "--out", str(tmp_path / "copy")]) == 2  # never over an earlier copy
    assert cli.main([*args, "--include-text", "--out", str(tmp_path / "copy2")]) == 0
    assert "count_labs" in next((tmp_path / "copy2").glob("stay_*.html")).read_text(encoding="utf-8")
    (tmp_path / "names.txt").write_text("\n")
    assert cli.main([*args, "--out", str(tmp_path / "copy3")]) == 2  # no names, no check


def test_the_server_records_all_it_answers_or_does_not_answer(tmp_path, monkeypatch):
    for m in ("torch", "onnx", "onnxscript", "onnxruntime", "xgboost", "sklearn", "pyarrow", "scipy"):
        pytest.importorskip(m)
    from all_models_run import saved_run
    from omop_etl import model_server as S
    from omop_etl import registry as R

    run, reg = saved_run(), tmp_path / "reg"
    R.register(reg, run.root / "champion", model_id="old", by="t")
    for n in ("T1-study-study_lr", "T1-main-seq"):
        R.register(reg, run.models / n, model_id=n, by="t", status="research")
    log = tmp_path / "server.log"
    service = S.ModelService(reg, log=log, records=tmp_path / "rec")
    real = service._one

    def one(k, rec, stays, allow):  # one model answers like an agent that could not be read
        return [{**r, "status": "failed", "risk": None, "reason": "unreadable answer", "details": DETAILS} if k == "T1-main-seq" else r for r in real(k, rec, stays, allow)]

    monkeypatch.setattr(service, "_one", one)
    server = S.make_server(service, TOKEN)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def post(path, body):
        c = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=60)
        c.request("POST", path, json.dumps(body), {"Authorization": f"Bearer {TOKEN}"})
        r = c.getresponse()
        return r.status, json.loads(r.read())

    try:
        key = MR.StayKey(tmp_path / "key.sqlite")
        stay = {"features": {**{k: float(v) for k, v in run.X.iloc[5].fillna(1.0).items()}, "PLANTED": 98765.25}, "daily_events": [["PLANTED event"]]}
        doc = S.score_patient(stay, port=server.server_port, token=TOKEN, allow_research=True, key=key, stay_id="visit-77")
        got = service.records.read(doc["response_id"])
        assert got["input"] == stay and got["models"] == [{k: m[k] for k in got["models"][0]} for m in doc["models"]] and len(got["models"]) == 3
        assert {m["model_id"]: m["status"] for m in got["models"]} == {"old": "ok", "T1-study-study_lr": "ok", "T1-main-seq": "failed"}
        assert key.stays()[got["request_ref"]] == "visit-77" and b"visit-77" not in service.records.path.read_bytes()
        code, many = post("/score", {"model_id": "old", "stays": [stay, {}], "request_refs": ["a", "b"]})
        rows = [service.records.read(r["response_id"]) for r in many["results"]]
        assert code == 200 and [r["models"][0]["status"] for r in rows] == ["ok", "missing_inputs"] and [r["request_ref"] for r in rows] == ["a", "b"]
        assert post("/score", {"model_id": "old", "stays": [stay], "request_refs": ["a", "b"]})[0] == 400
        n = len(service.records.ids())
        monkeypatch.setattr(service.records, "_connect", lambda: (_ for _ in ()).throw(sqlite3.OperationalError("disk full PLANTED")))
        for path, body in (("/score/patient", {"stay": stay}), ("/score", {"model_id": "old", "stays": [stay]})):
            code, err = post(path, body)
            assert code == 500 and set(err) == {"error"} and "No answer is given without a record" in err["error"] and "PLANTED" not in err["error"]
        monkeypatch.undo()
        assert len(service.records.ids()) == n
        text = log.read_text()
        assert "PLANTED" not in text and "98765" not in text and doc["response_id"] not in text and got["request_ref"] not in text and "unreadable" not in text
        off = S.ModelService(reg).score_patient({"stay": stay})
        assert off["response_id"] is None
    finally:
        server.shutdown()
        server.server_close()
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    with pytest.raises(S.ModelServerError, match="git repository"):
        S.ModelService(reg, records=tmp_path / "repo" / "x")
    with pytest.raises(ValueError, match="together"):
        S.score_patient(stay, key=key)
