"""scripts/validation/per_patient_agent: the whole path on made-up stays, with a stand-in for the language model."""

from __future__ import annotations

import json
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "python"))
sys.path.insert(0, str(ROOT / "scripts" / "validation" / "per_patient_agent"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
duckdb = pytest.importorskip("duckdb")
pytest.importorskip("pyarrow")
pytest.importorskip("sklearn")

import build_stays  # noqa: E402
import export_names  # noqa: E402
import run_agent  # noqa: E402
import score_agent  # noqa: E402
from test_study_report import make_cohort  # noqa: E402

CUTOFF = "2019-06-01"
VOCAB = ["[CLS]", "[SEP]", "[UNK]", "[PAD]", "3000 - lab:H", "3000 - labtrend:up", "500 - drug", "600 - procedure"]


class Model(BaseHTTPRequestHandler):
    """Stated risk = 5 points per earlier inpatient stay, plus 3; the reviewer moves the shown risk a little. Every 97th answer is broken on request."""

    seen: list[dict] = []
    broken = 0

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).seen.append(body)
        text = body["messages"][1]["content"]
        prior = float(re.search(r"Prior Inpatient Stays \(12 Months\): ([\d.]+)", text).group(1))
        risk = min(3 + 5 * prior, 95)
        shown = re.search(r"model's estimate: ([\d.]+)%", text)
        if shown:
            risk = min(float(shown.group(1)) + (1 if prior > 1 else 0), 100)
        out = {"risk_percent": f"{risk:.1f}"}
        if "raise" in body["response_format"]["json_schema"]["schema"]["properties"]:
            out = {"raise": ["earlier stays"], "lower": [], **out}
        content = json.dumps(out) if not (self.broken and len(self.seen) % self.broken == 0) else '{"risk_percent": "'
        data = json.dumps({"choices": [{"message": {"content": content}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 100, "completion_tokens": 10}}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


class Server(ThreadingHTTPServer):
    request_queue_size = 64  # the default of 5 refuses some of the 16 callers on Windows


@pytest.fixture()
def server():
    Model.seen, Model.broken = [], 0
    s = Server(("127.0.0.1", 0), Model)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{s.server_port}/v1"
    s.shutdown()


@pytest.fixture()
def study(tmp_path):
    rng = np.random.default_rng(3)
    df = make_cohort(n=2500).rename(columns={"age": "age_at_index"}).drop(columns=["sex", "index_los_days"])
    df["female"] = rng.integers(0, 2, len(df))
    df["race_concept_id"] = rng.choice([8527, 8516], len(df))
    df["tobacco"] = rng.choice(["Current user", "Never user"], len(df))
    for site, d in df.groupby("site_source"):
        d.to_parquet(tmp_path / f"features_{site.replace(' ', '')}.parquet")
    (tmp_path / "run.json").write_text(json.dumps({"decisions": {}}))
    from omop_etl.challenger import load_study_frame, temporal_split_rows

    keys = df[["site_source", "visit_occurrence_id"]]
    enc = tmp_path / "enc"
    enc.mkdir()
    keys.assign(drg_severity=2.0, mdc_05=1.0, spec_2084n0400x=1.0, admit_src_ed=1.0, payer_medicare=0.0, payer_missing=1.0).to_parquet(enc / "encounter_fields.parquet")
    prc = tmp_path / "proc"
    prc.mkdir()
    keys.assign(proc_n=2.0, proc_any=1.0, proc_grp_77=1.0).to_parquet(prc / "procedure_groups.parquet")
    (prc / "procedure_groups.json").write_text(json.dumps({"spec": {"groups": [{"group_id": 77, "name": "Dialysis procedure"}]}}))
    tok = tmp_path / "tok"
    tok.mkdir()
    t = np.full((len(df), 3, 4), 3, dtype="int32")
    t[:, 0, :3], t[:, 1, 0] = (4, 5, 6), 7
    np.savez_compressed(tok / "intra_stay_tokens.npz", site_source=keys["site_source"].to_numpy().astype("U"), visit_occurrence_id=keys["visit_occurrence_id"].to_numpy(), tokens=t)
    (tok / "intra_stay_vocabulary.json").write_text(json.dumps({"tokens": VOCAB}))
    con = duckdb.connect(str(tmp_path / "voc.duckdb"))
    con.execute("CREATE TABLE concept(concept_id BIGINT, concept_name VARCHAR, vocabulary_id VARCHAR, concept_code VARCHAR)")
    con.execute("INSERT INTO concept VALUES (3000, 'Glucose [Mass/volume] in Serum or Plasma', 'LOINC', '2345-7'), (500, 'insulin glargine', 'RxNorm', '1'), "
                "(9, 'Neurology', 'NUCC', '2084N0400X')")
    con.close()
    f = load_study_frame(tmp_path, tmp_path / "run.json").reset_index(drop=True)
    _, te = temporal_split_rows(f, CUTOFF)
    h = f.iloc[te]
    p = 1 / (1 + np.exp(-(-2 + 0.03 * (h["age_at_index"] - 65) + 0.5 * h["prior_ip_count"])))
    s = pd.DataFrame({"person_id": h["person_id"], "visit_occurrence_id": h["visit_occurrence_id"], "site_anon": h["site_anon"], "y": h["readmitted_30d"],
                      "p_champion": 0.5 * p, "p_challenger": p}).sample(frac=1, random_state=1)
    sd = tmp_path / "scores"
    sd.mkdir()
    for m in ("xgboost", "mean_of"):
        s.to_parquet(sd / f"{m}_heldout_scores.parquet")
    from sklearn.metrics import roc_auc_score

    export_names.main(["--vocabulary", str(tok / "intra_stay_vocabulary.json"), "--db", str(tmp_path / "voc.duckdb"), "--out", str(tmp_path / "names")])
    args = ["--private-dir", str(tmp_path), "--run-json", str(tmp_path / "run.json"), "--extra-features", str(enc), str(prc), "--procedure-groups", str(prc / "procedure_groups.json"),
            "--tokens", str(tok), "--names", str(tmp_path / "names" / "names.json"), "--scores-dir", str(sd), "--cutoff", CUTOFF, "--cases", str(tmp_path / "cases"), "--truth", str(tmp_path / "truth")]
    auc = roc_auc_score(s["y"], s["p_challenger"])
    return tmp_path, args, ["--expect", f"{auc:.4f}", f"{auc:.4f}"], f


def _cases(d, part=1):
    return [json.loads(x) for x in open(d / "cases" / f"cases_part{part}.jsonl", encoding="utf-8")]


def test_cases_hold_no_identifier_date_site_outcome_race_or_billing_code(study, capsys):
    tmp, args, expect, frame = study
    build_stays.main(args + expect + ["--per-class", "40"])
    cases = _cases(tmp)
    truth = pd.read_parquet(tmp / "truth" / "truth_part1.parquet")
    assert len(cases) == 160 and truth.groupby(["set", "y"]).size().tolist() == [40] * 4
    assert set(cases[0]) == {"case", "set", "text", "xgboost"} and [c["case"] for c in cases] == truth["case"].tolist()
    allowed = {"case", "set", "part", "y", "rate", "age", "female", "p_xgboost", "p_champion", "p_mean_of"}
    assert set(truth.columns) == allowed  # the file with the outcomes has no id, date or site either
    text = "\n".join(c["text"] for c in cases)
    assert not re.search(r"Hospital \d|Site [A-E]|\b20\d\d-\d\d|race|readmitted|mdc|drg", text, re.I)
    assert all(c["xgboost"] is None for c in cases if c["set"] == "dev")
    one = cases[0]["text"]
    assert "Provider specialty: Neurology" in one and "Admitted from: emergency department" in one and "Dialysis procedure" in one
    assert "Day 1: high: Glucose; rising: Glucose; drugs started: insulin glargine" in one and "Day 2: procedures: (name not available)" in one
    assert re.search(r"Tobacco: (Current|Never) user", one) and re.search(r"Sex: (fe)?male", one) and "Payer" not in one
    ages = [float(re.search(r"Age at Index Admission \(years\): ([\d.]+)", c["text"]).group(1)) for c in cases]
    assert max(ages) <= 90
    assert "Hospital" not in capsys.readouterr().out
    # same outcome, neighbouring numbers: the order says nothing about the outcome
    assert 0.3 < truth["y"].iloc[:80].mean() < 0.7


def test_parts_do_not_overlap_and_guards_hold(study):
    tmp, args, expect, frame = study
    with pytest.raises(SystemExit, match="expected champion"):
        build_stays.main(args + ["--per-class", "40"])
    rows, y = np.arange(1000), np.arange(1000) % 2
    a = build_stays.draw(rows, y, 100, 0, np.random.default_rng([7, 2]))
    b = build_stays.draw(rows, y, 200, 100, np.random.default_rng([7, 2]))
    assert all(not set(a[k]) & set(b[k]) and len(b[k]) == 200 for k in (0, 1))
    build_stays.main(args + expect + ["--per-class", "20"])
    with pytest.raises(SystemExit, match="built before"):
        build_stays.main(args + expect + ["--per-class", "20"])


def test_whole_path_with_a_stand_in_model(study, server, capsys):
    tmp, args, expect, _ = study
    build_stays.main(args + expect + ["--per-class", "120"])
    cases, ans = str(tmp / "cases" / "cases_part1.jsonl"), tmp / "ans"
    run = lambda *x: run_agent.main(["--cases", cases, "--out", str(ans), "--model", "local", "--url", server, *x])  # noqa: E731
    with pytest.raises(SystemExit):
        run("--form", "reasons", "--set", "held")  # nothing is chosen yet
    assert not Model.seen
    assert run("--form", "reasons", "--set", "dev", "--limit", "20") == 0 and len(Model.seen) == 20
    assert run("--form", "reasons", "--set", "dev") == 0 and len(Model.seen) == 240  # goes on, asks nobody twice
    with pytest.raises(SystemExit, match="no answers"):
        score_agent.main(["choose", "--truth", str(tmp / "truth"), "--answers", str(ans), "--model", "local"])
    run("--form", "direct", "--set", "dev")
    score_agent.main(["choose", "--truth", str(tmp / "truth"), "--answers", str(ans), "--model", "local"])
    fz = json.loads((ans / "frozen.json").read_text())
    assert fz["form"] == "reasons" and fz["slope"] > 0  # the two forms tie here
    with pytest.raises(SystemExit, match="chosen before"):
        score_agent.main(["choose", "--truth", str(tmp / "truth"), "--answers", str(ans), "--model", "local"])
    f = ["--set", "held", "--frozen", str(ans / "frozen.json")]
    with pytest.raises(SystemExit, match="not chosen"):
        run("--form", "direct", *f)
    Model.seen.clear()
    run("--form", "chosen", *f)
    assert not any("estimate:" in b["messages"][1]["content"] for b in Model.seen)  # the agent alone never sees the other model's risk
    run("--form", "review", *f)
    out = capsys.readouterr().out
    assert "Glucose" not in out and "earlier stays\"" not in out  # no patient text on the screen
    score_agent.main(["judge", "--truth", str(tmp / "truth"), "--answers", str(ans), "--out", str(tmp / "s.md"), "--n-boot", "100"])
    s = (tmp / "s.md").read_text()
    assert "part 1" in s and "Agent alone:" in s and "Reviewer:" in s and "p1-0" not in s


def test_changed_prompt_or_model_is_refused(study, server, monkeypatch, tmp_path):
    fz = tmp_path / "frozen.json"
    fz.write_text(json.dumps({"form": "reasons", "model": "local", "prompts_sha256": run_agent.prompt_hash()}))
    base = ["--cases", "x", "--out", str(tmp_path), "--form", "chosen", "--set", "held", "--frozen", str(fz), "--url", server]
    with pytest.raises(SystemExit, match="model is not"):
        run_agent.main(base + ["--model", "other"])
    monkeypatch.setitem(run_agent.PROMPTS, "review", "another")
    with pytest.raises(SystemExit, match="prompts are not"):
        run_agent.main(base + ["--model", "local"])
    with pytest.raises(SystemExit):
        run_agent.main(base[:-2] + ["--model", "local", "--url", "http://example.org/v1"])


def test_unreadable_answers_count_as_the_average_risk(study, server, capsys):
    tmp, args, expect, _ = study
    build_stays.main(args + expect + ["--per-class", "100"])
    Model.broken = 90
    cases, ans = str(tmp / "cases" / "cases_part1.jsonl"), tmp / "ans"
    run_agent.main(["--cases", cases, "--out", str(ans), "--model", "local", "--url", server, "--form", "direct", "--set", "dev"])
    assert "2 unreadable" in capsys.readouterr().out
    d, p, bad = score_agent.load(tmp / "truth", ans, "dev", "direct", 0.02)
    assert bad == 2 and np.allclose(p[d["risk"].isna()], d["rate"].iloc[0])
    with pytest.raises(SystemExit, match="unreadable"):
        score_agent.load(tmp / "truth", ans, "dev", "direct", 0.005)


def test_weighted_metrics_match_the_whole_population():
    """Half readmitted, half not, weighted back: the figures of the population the stays were drawn from."""
    from omop_etl.challenger import heldout_report

    rng = np.random.default_rng(0)
    p = 1 / (1 + np.exp(-rng.normal(-2.6, 0.9, 200_000)))
    y = (rng.random(len(p)) < p).astype(int)
    full = heldout_report(y, p)
    i = np.concatenate([rng.choice(np.flatnonzero(y == k), 8000, replace=False) for k in (0, 1)])
    m = score_agent.metrics(y[i], p[i], score_agent.class_weights(y[i], y.mean()))
    for a, b, tol in (("AUROC", "auroc", 0.01), ("AUPRC", "auprc", 0.02), ("Brier", "brier", 0.003), ("Slope", "slope", 0.05), ("O/E", "oe_ratio", 0.03),
                      ("Sensitivity, top 10%", "sensitivity_top10", 0.02), ("PPV, top 10%", "ppv_top10", 0.02)):
        assert m[a] == pytest.approx(full[b], abs=tol), a
    # everyone the same risk: flagging 10% finds 10%
    assert score_agent.top_share(y[i], np.full(len(i), 0.1), np.ones(len(i))) == pytest.approx((0.1, 0.5))
