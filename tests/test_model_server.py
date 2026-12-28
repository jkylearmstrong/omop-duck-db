"""The model server. Main acceptance test: one made-up patient in, one object per registered model out."""

from __future__ import annotations

import http.client
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parent.parent / "python")]
for _m in ("torch", "onnx", "onnxscript", "onnxruntime", "xgboost", "sklearn", "pyarrow", "scipy"):
    pytest.importorskip(_m)

import duckdb  # noqa: E402
from all_models_run import saved_run  # noqa: E402
from omop_etl import model_server as S  # noqa: E402
from omop_etl import registry as R  # noqa: E402
from omop_etl.model_bundle import load_model_bundle  # noqa: E402

TOKEN = "made-up-token-" + "x" * 30
ENCOUNTER = {"payer_medicare": 1.0, "los_hours": 71.123457}
MARK = "MARKER"


@pytest.fixture(scope="module")
def con():
    """One patient: a stay from 2020-05-10 to 05-12, two visits in the year before it, one older visit."""
    c = duckdb.connect()
    c.execute("CREATE TABLE person(person_id BIGINT)")
    c.execute("INSERT INTO person VALUES (1), (2)")
    c.execute("CREATE TABLE concept(concept_id BIGINT, concept_name VARCHAR, domain_id VARCHAR, vocabulary_id VARCHAR, standard_concept VARCHAR)")
    c.execute("INSERT INTO concept VALUES (201,'made-up drug','Drug','X','S'), (401,'made-up condition','Condition','X','S'), (402,'another','Condition','X','S'),"
              "(499,'never seen in training','Condition','X','S')")
    c.execute("CREATE TABLE visit_occurrence(visit_occurrence_id BIGINT, person_id BIGINT, visit_start_date DATE)")
    c.execute("INSERT INTO visit_occurrence VALUES (10,1,'2020-05-10'), (9,1,'2020-04-10'), (8,1,'2020-01-11'), (7,1,'2017-01-01'), (6,1,'2020-03-01')")
    c.execute("CREATE TABLE condition_occurrence(person_id BIGINT, condition_concept_id BIGINT, condition_start_date DATE, visit_occurrence_id BIGINT)")
    c.execute("INSERT INTO condition_occurrence VALUES (1,401,'2020-04-10',9), (1,402,'2020-01-11',8), (1,401,'2017-01-01',7), (1,499,'2020-03-01',6), (1,402,'2020-05-10',10)")
    c.execute("CREATE TABLE drug_exposure(person_id BIGINT, drug_concept_id BIGINT, drug_exposure_start_date DATE, visit_occurrence_id BIGINT)")
    c.execute("INSERT INTO drug_exposure VALUES (1,201,'2020-04-10',9), (1,201,'2020-05-10',10), (1,299,'2020-05-11',10), (1,201,'2020-05-13',10)")
    c.execute("CREATE TABLE measurement(person_id BIGINT, measurement_concept_id BIGINT, measurement_date DATE, value_as_number DOUBLE, range_low DOUBLE, range_high DOUBLE)")
    c.execute("INSERT INTO measurement VALUES (1,101,'2020-05-10',5,1,10), (1,101,'2020-05-11',50,1,10)")
    c.execute("CREATE TABLE procedure_occurrence(person_id BIGINT, procedure_concept_id BIGINT, procedure_date DATE)")
    c.execute("INSERT INTO procedure_occurrence VALUES (1,301,'2020-05-12')")
    return c


@pytest.fixture(scope="module")
def world(tmp_path_factory, con):
    """A registry with the champion, all 28 models of a run, a challenger, a retired model and a damaged one; and the server over HTTP."""
    run, root = saved_run(), tmp_path_factory.mktemp("registry")
    for k in ("old-champion", "champion-now", "challenger"):
        R.register(root, run.root / "champion", model_id=k, by="t")
    R.promote(root, "old-champion", by="t", reason="test", force=True)
    R.promote(root, "champion-now", by="t", reason="test", force=True)
    R.register_run(root, run.models, by="t", expect=28)
    R.register(root, run.models / "T1-study-study_lr", model_id="broken", by="t", status="research")
    f = next((root / "models" / "broken").glob("*study_lr*.json"))
    f.write_text(f.read_text() + " ")
    log = root.parent / "server.log"
    service = S.ModelService(root, log=log)
    server = S.make_server(service, TOKEN)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    features = run.X.iloc[5].fillna(1.0)
    stay = S.build_stay(con, person_id=1, admit_date="2020-05-10", discharge_date="2020-05-12", features=features, encounter_fields=ENCOUNTER,
                        site=sorted(run.frame["site_anon"].astype(str).unique())[0])
    yield dict(run=run, root=root, log=log, service=service, port=server.server_port, stay=stay)
    server.shutdown()
    server.server_close()


def _ask(world, stay, **kw):
    return S.score_patient(stay, port=world["port"], token=TOKEN, **{"allow_research": True, **kw})


def _raw(world, method, path, body=None, token=TOKEN, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", world["port"], timeout=60)
    c.request(method, path, body if isinstance(body, (str, bytes)) or body is None else json.dumps(body),
              {**({"Authorization": f"Bearer {token}"} if token else {}), **(headers or {})})
    r = c.getresponse()
    out = r.status, json.loads(r.read())
    c.close()
    return out


def _status(doc):
    return {m["model_id"]: m["status"] for m in doc["models"]}


def _reads(world, *groups):
    """The models that read any of these inputs."""
    out = set()
    for k in R.load_registry(world["root"])["models"]:
        if k not in ("broken", "old-champion"):
            b = load_model_bundle(world["root"] / "models" / k)
            uses = {S._NEEDS[n] for n in b.needs} | ({"encounter_fields"} if any(f.get("source") == "extra" for f in b.feature_spec["features"]) else set())
            out |= {k} if uses & set(groups) else set()
    return out


def _direct(world, model_id, stay):
    """The risk from the bundle itself, with inputs prepared here."""
    b = load_model_bundle(world["root"] / "models" / model_id)
    both = {**stay["features"], **stay.get("encounter_fields", {})}
    X = np.array([[np.nan if both[n] is None else both[n] for n in b.feature_names]], dtype=float)
    if b.feature_spec.get("missing") != "native":
        X = np.where(np.isnan(X), [[f["impute"] for f in b.feature_spec["features"]]], X)
    x = {}
    words, visit_words = world["run"].stay_words, world["run"].visit_words
    if b.token_shape:
        t = np.full((1, *b.token_shape), 3)
        for d, ev in enumerate(stay["daily_events"][: b.token_shape[0]]):
            for i, v in enumerate(sorted(words.index(e) if e in words else 4 for e in ev)[: b.token_shape[1]]):
                t[0, d, i] = v
        x["stay_tokens"] = t
    if b.history_shape:
        t, days = np.full((1, *b.history_shape), 3), np.zeros((1, b.history_shape[0]), dtype=int)
        rows = [(v["days_before"], sorted(visit_words.index(e) for e in v["events"] if e in visit_words)) for v in stay["earlier_visits"]]
        for i, (d, ids) in enumerate([r for r in rows if r[1]]):
            t[0, i, : len(ids)], days[0, i] = ids, d
        x.update(history_tokens=t, history_days=days)
    if b.sites:
        x["site"] = np.array([stay["site"]], dtype=object)
    return b.predict_proba(X, inputs=x)[0]


def test_the_client_reads_the_stay_as_in_training(world, con):
    s = world["stay"]
    assert s["daily_events"][:3] == [["101 - lab:N", "201 - drug"], ["101 - lab:H", "101 - labtrend:up", "299 - drug"], ["301 - procedure"]]
    assert not any(s["daily_events"][3:])  # nothing after discharge
    # the last 365 days without the stay itself, oldest first
    assert s["earlier_visits"] == [{"days_before": 120, "events": ["402 - condition - another"]}, {"days_before": 70, "events": ["499 - condition - never seen in training"]},
                                   {"days_before": 30, "events": ["201 - drug - made-up drug", "401 - condition - made-up condition"]}]
    # the server's arrays are those of the extraction code with the model's vocabulary
    from omop_etl.deep_dataset import extract_intra_stay_tokens
    from omop_etl.ml_features import build_concept_tokenizer, extract_sard_visit_tensors

    words, visit_words = world["run"].stay_words, world["run"].visit_words
    tok, vtok = build_concept_tokenizer(words[5:]), build_concept_tokenizer(visit_words[5:])
    want = extract_intra_stay_tokens(con, pd.DataFrame({"person_id": [1], "index_date": ["2020-05-10"], "discharge_date": ["2020-05-12"]}), max_days=4,
                                     max_tokens_per_day=2, tokenizer=tok)["intra_tensor"][0]
    assert np.array_equal(S._day_tokens(s["daily_events"], (4, 2), {w: tok.concept_map[w] for w in words[5:]}), want)
    f = world["root"].parent / "c.parquet"
    pd.DataFrame({"person_id": [1], "admit_date": [pd.Timestamp("2020-05-10")]}).to_parquet(f)
    for shape in ((4, 5), (1, 1)):
        res = extract_sard_visit_tensors(con, str(f), lookback_days=365, domains=("condition", "drug"), max_nvisits=shape[0], max_visit_len=shape[1],
                                         anchor_date="admit_date", tokenizer=vtok)
        t, d = S._visit_tokens(s["earlier_visits"], shape, {w: vtok.concept_map[w] for w in visit_words[5:]})
        assert np.array_equal(t, res["concept_tensor"][0]) and np.array_equal(d, np.maximum(res["visit_days_before_index"][0], 0))


def test_one_patient_in_one_object_per_model_out(world):
    doc = _ask(world, world["stay"], request_ref="demo-1")
    models = R.load_registry(world["root"])["models"]
    assert doc["request_ref"] == "demo-1" and doc["experimental"] is True
    assert [m["model_id"] for m in doc["models"]] == list(models) and len(models) == 32
    st = _status(doc)
    assert {k for k, s in st.items() if s != "ok"} == {"broken", "old-champion"}, [m for m in doc["models"] if m["status"] == "failed"]
    assert doc["counts"] == {"registered": 32, "chosen": 32, "ok": 30, "missing_inputs": 0, "failed": 1, "not_scored": 1}
    for m in doc["models"]:
        assert set(m) == {"model_id", "role", "version", "fingerprint", "labels", "status", "risk", "inputs_used", "values_missing", "reason", "details", "ms"}
        assert m["role"] == models[m["model_id"]]["status"] and m["fingerprint"] == "sha256:" + models[m["model_id"]]["manifest_sha256"]
        if m["status"] == "ok":
            assert abs(m["risk"] - _direct(world, m["model_id"], world["stay"])) < 1e-6 and m["values_missing"] == 0 and m["reason"] is None
        else:
            assert m["risk"] is None
    by = {m["model_id"]: m for m in doc["models"]}
    assert by["champion-now"]["role"] == "champion" and by["T1-main-seq"]["role"] == "research" and by["broken"]["reason"] == "load_failed: BundleIntegrityError"
    assert by["old-champion"]["reason"] == "retired"
    assert by["T1-sequence96-fused"]["inputs_used"] == ["features", "daily_events", "earlier_visits"]


@pytest.mark.parametrize("change, readers, word", [
    ({"daily_events": None}, ["daily_events"], "daily_events not supplied"),
    ({"earlier_visits": None}, ["earlier_visits"], "earlier_visits not supplied"),
    ({"encounter_fields": None}, ["encounter_fields"], "encounter_fields not supplied"),
    ({"encounter_fields": {"payer_medicare": 1}}, ["encounter_fields"], "los_hours not supplied"),
    ({"site": "Site Z"}, ["site"], "not trained on this site"),
])
def test_a_missing_input_is_reported_and_the_others_score(world, change, readers, word):
    stay = {k: v for k, v in {**world["stay"], **change}.items() if v is not None}
    doc = _ask(world, stay)
    want = _reads(world, *readers)
    assert want and {k for k, s in _status(doc).items() if s == "missing_inputs"} == want and doc["counts"]["ok"] == 30 - len(want)
    assert all(word in m["reason"] and m["risk"] is None for m in doc["models"] if m["status"] == "missing_inputs")


def test_empty_is_not_missing_and_unmeasured_values_are_counted(world):
    empty = _ask(world, {**world["stay"], "daily_events": [], "earlier_visits": []})
    assert empty["counts"]["ok"] == 30
    names = list(world["stay"]["features"])[:3]
    gone = {**world["stay"], "features": {**world["stay"]["features"], **dict.fromkeys(names)}}
    doc = _ask(world, gone)
    assert doc["counts"]["ok"] == 30 and all(m["values_missing"] == 3 for m in doc["models"] if m["status"] == "ok")
    for k in ("champion-now", "T1-sequence96-blend_all", "T1-study-study_hgb"):
        assert abs(next(m["risk"] for m in doc["models"] if m["model_id"] == k) - _direct(world, k, gone)) < 1e-6
    odd = _ask(world, {**world["stay"], "daily_events": [[f"unknown event {i}" for i in range(12)]]})
    bad = {m["model_id"]: m["reason"] for m in odd["models"] if m["status"] == "failed" and m["model_id"] != "broken"}
    assert set(bad) == _reads(world, "daily_events") and all(r.startswith("too_many_unknown_events") for r in bad.values())


def test_many_stays_get_the_risks_they_get_alone(world):
    stays = [world["stay"], {**world["stay"], "daily_events": []}, {k: v for k, v in world["stay"].items() if k != "daily_events"}] * 50
    code, doc = _raw(world, "POST", "/score", {"model_id": "T1-main-mean_of", "allow_research": True, "stays": stays})
    assert code == 200 and [r["status"] for r in doc["results"][:3]] == ["ok", "ok", "missing_inputs"] and len(doc["results"]) == 150
    alone = [next(m["risk"] for m in _ask(world, s, models=["T1-main-mean_of"])["models"]) for s in stays[:2]]
    assert np.allclose([doc["results"][i]["risk"] for i in (0, 1)], alone, atol=1e-6)
    assert json.loads(world["log"].read_text().splitlines()[-3])["rows"] == 100 and "risk_deciles" not in world["log"].read_text().splitlines()[-3]
    assert _raw(world, "POST", "/score", {"model_id": "champion", "stays": stays[:120]})[1]["model_id"] == "champion-now"
    assert len(json.loads(world["log"].read_text().splitlines()[-1])["risk_deciles"]) == 9
    _raw(world, "POST", "/score", {"model_id": "champion", "stays": stays[:3]})
    assert json.loads(world["log"].read_text().splitlines()[-1])["rows"] == "<11"


def test_research_models_need_permission_and_failures_have_no_substitute(world):
    doc = _ask(world, world["stay"], allow_research=False)
    assert {k for k, s in _status(doc).items() if s == "ok"} == {"champion-now", "challenger"} and doc["counts"]["not_scored"] == 30
    code, err = _raw(world, "POST", "/score", {"model_id": "T1-main-seq", "stays": [world["stay"]]})
    assert code == 403 and "allow_research" in err["error"]
    code, err = _raw(world, "POST", "/score", {"model_id": "broken", "allow_research": True, "stays": [world["stay"]]})
    assert code == 500 and "No other model was used" in err["error"]
    assert _raw(world, "POST", "/score", {"model_id": "nobody", "stays": [world["stay"]]})[0] == 404


def test_a_failed_model_is_missing_and_never_scored_by_the_champion(world, monkeypatch):
    """The missing-data rule of shadow comparisons."""
    before = {m["model_id"]: m for m in _ask(world, world["stay"])["models"]}
    real = S._Model.risks

    def breaks(*names):
        gone = [world["service"]._loaded[k] for k in world["service"]._loaded if k[0] in names]
        assert len(gone) == len(names)

        def risks(self, rows):
            if any(self is m for m in gone):
                raise RuntimeError(MARK)
            return real(self, rows)

        monkeypatch.setattr(S._Model, "risks", risks)

    for names in (("T1-main-seq", "challenger"), ("champion-now",)):  # models under comparison, then the champion itself
        breaks(*names)
        doc = _ask(world, world["stay"])
        assert doc["counts"]["ok"] == 30 - len(names) and doc["counts"]["failed"] == 1 + len(names) and MARK not in json.dumps(doc)
        for m in doc["models"]:
            if m["model_id"] in names:
                assert m["status"] == "failed" and m["risk"] is None and m["reason"] == "score_failed: RuntimeError"
                assert (m["role"], m["fingerprint"]) == (before[m["model_id"]]["role"], before[m["model_id"]]["fingerprint"])
            else:
                assert m["status"] == before[m["model_id"]]["status"] and m["risk"] == before[m["model_id"]]["risk"]
        code, err = _raw(world, "POST", "/score", {"model_id": names[0], "allow_research": True, "stays": [world["stay"]]})
        assert code == 500 and set(err) == {"error"} and "No other model was used" in err["error"]
    code, err = _raw(world, "POST", "/score", {"model_id": "champion", "stays": [world["stay"]]})
    assert code == 500 and set(err) == {"error"}  # the champion fails: no challenger steps in


def test_promotion_and_rollback_apply_to_the_next_request(world):
    ask = lambda: _raw(world, "POST", "/score", {"model_id": "champion", "stays": [world["stay"]]})[1]["model_id"]  # noqa: E731
    assert ask() == "champion-now"
    R.promote(world["root"], "challenger", by="t", reason="test", force=True)
    assert ask() == "challenger" and _status(_ask(world, world["stay"]))["champion-now"] == "not_scored"
    R.rollback(world["root"], by="t", reason="test")
    assert ask() == "champion-now"


def test_no_value_of_a_request_reaches_the_log_or_an_error(world, capfd):
    stay = {**world["stay"], "daily_events": [[MARK + "-event"]], "site": MARK + "-site",
            "features": {**world["stay"]["features"], list(world["stay"]["features"])[0]: 98765.4321, MARK + "-name": 1}}
    _ask(world, stay, request_ref=MARK + "-ref")
    errors = [_raw(world, "POST", p, b)[1] for p, b in (
        ("/score/patient", {"stay": {**stay, "features": {"a": MARK}}}), ("/score/patient", {"stay": {**stay, MARK: 1}}),
        ("/score/patient", {"stay": stay, MARK: 1}), ("/score/patient", {"stay": stay, "models": [MARK]}), ("/score/patient", '{"stay": "' + MARK),
        ("/score/patient", '{"stay": {"features": {"a": NaN}}}'), ("/score", {"model_id": MARK, "stays": [stay]}), ("/load", {"model_id": MARK}),
        ("/score/patient", {"stay": {**stay, "daily_events": [MARK]}}), ("/score/patient", {"stay": {**stay, "earlier_visits": [{"days_before": MARK, "events": []}]}}),
        ("/score/patient", {"stay": {**stay, "features": {"a": 10 ** 400}}}), ("/" + MARK, {}))]
    assert all(set(e) == {"error"} and MARK not in json.dumps(e) for e in errors)
    text, console = world["log"].read_text(), capfd.readouterr()
    assert MARK not in text and "98765" not in text and "not supplied" not in text and MARK not in console.out + console.err
    allowed = {"time", "request", "code", "ms", "models", "model", "role", "fingerprint", "rows", "risk_deciles"}
    assert all(set(json.loads(line)) <= allowed for line in text.splitlines())


def test_token_address_and_plain_requests(world, monkeypatch):
    for token in (None, "wrong", TOKEN + "x"):
        assert _raw(world, "GET", "/models", token=token) == (401, {"error": "unauthorized"})
    monkeypatch.delenv(S.TOKEN_ENV, raising=False)
    for bad in (None, "", "short", " " + TOKEN):
        with pytest.raises(S.ModelServerError, match="at least 32 characters"):
            S.make_server(world["service"], bad)
    assert "host" not in S.make_server.__code__.co_varnames and S.make_server(world["service"], TOKEN).server_address[0] == "127.0.0.1"
    rows = _raw(world, "GET", "/models")[1]["models"]
    assert len(rows) == 32 and "worst" not in json.dumps(rows) and "Site" not in json.dumps(rows)
    seq = next(r for r in rows if r["model_id"] == "T1-main-seq")
    assert set(seq["results"]) == {"auroc", "brier", "slope"} and seq["labels"]["inputs"] == ["study features", "encounter fields", "daily events"]
    assert next(r for r in rows if r["role"] == "champion")["labels"]["inputs"] == "not labelled"
    assert _raw(world, "POST", "/load", {"model_id": "T1-main-seq"})[1]["check"] == "files and risks"
    assert "T1-main-seq" in _raw(world, "GET", "/health")[1]["loaded"]
    assert _raw(world, "POST", "/unload", {"model_id": "T1-main-seq"})[1] == {"unloaded": 1}
    assert _raw(world, "POST", "/load", {"model_id": "broken"})[0] == 500
    assert _raw(world, "GET", "/nothing")[0] == 404


def test_the_server_process_makes_no_outgoing_connection(world):
    code = ("import socket, urllib.request, omop_etl.model_server as S\nS.block_outgoing_connections()\n"
            "for f in (lambda: socket.create_connection(('192.0.2.1', 80), 1), lambda: socket.getaddrinfo('example.org', 80),\n"
            "          lambda: urllib.request.urlopen('http://192.0.2.1', timeout=1), lambda: socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendto(b'x', ('192.0.2.1', 9))):\n"
            "    try:\n        f(); print('OPEN')\n    except Exception as e:\n        print('blocked' if 'no outgoing connections' in str(e) else repr(e))\n"
            f"s = socket.create_connection(('127.0.0.1', {world['port']}), 5); print('local ok')")
    env = {**{k: v for k, v in os.environ.items() if "proxy" not in k.lower()}, "PYTHONPATH": str(Path(S.__file__).resolve().parents[1])}
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=60)
    assert out.stdout.split("\n")[:5] == ["blocked"] * 4 + ["local ok"], out.stdout + out.stderr


def test_the_command_line_starts_a_server(world):
    env = {**os.environ, S.TOKEN_ENV: TOKEN, "PYTHONPATH": str(Path(S.__file__).resolve().parents[1])}
    cmd = [sys.executable, "-m", "omop_etl.cli", "model-server", "--registry", str(world["root"]), "--port", "0"]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True, env=env)
    try:
        port = int(p.stdout.readline().split("127.0.0.1:")[1].split(";")[0])
        assert S.score_patient(world["stay"], port=port, token=TOKEN, models=["champion"])["counts"]["ok"] == 1
    finally:
        p.terminate()
        p.wait(20)
    env.pop(S.TOKEN_ENV)
    assert subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=60).returncode == 2
