"""scripts/validation/nameless_patient: the outbound filter, the routing test and the anonymization checks, on made-up data only."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
pd = pytest.importorskip("pandas")
HERE = Path(__file__).resolve().parent.parent / "scripts" / "validation" / "nameless_patient"
sys.path.insert(0, str(HERE))

import aggregate_queries as aq  # noqa: E402
import made_up_patients  # noqa: E402
import nameless_versions as nv  # noqa: E402
import outbound_filter as of  # noqa: E402
import run_routing  # noqa: E402

FORM = of.load_form()
COUNTS = of.count_combinations([["diabetes", "heart failure", "not on the list"]] * 11 + [["diabetes", "cirrhosis"]] * 10, FORM)
GOOD = {"question_type": "risk_factors", "concepts": ["heart failure", "diabetes"]}


# ---- filter ----
def test_the_question_is_written_from_the_fixed_sentence_in_a_fixed_order():
    a = of.check(GOOD, FORM, COUNTS)
    assert a == FORM["questions"]["risk_factors"].format(concepts="diabetes and heart failure")
    assert a == of.check({**GOOD, "concepts": ["diabetes", "heart failure"]}, FORM, COUNTS)


@pytest.mark.parametrize("bad", [
    None, "text", [], {}, {"concepts": ["diabetes"]}, {**GOOD, "note": "MRN 123"}, {**GOOD, "age": 83}, {**GOOD, "question_type": "other"},
    {**GOOD, "question_type": ["risk_factors"]}, {**GOOD, "concepts": "diabetes"}, {**GOOD, "concepts": []}, {**GOOD, "concepts": ["diabetes", "diabetes"]},
    {**GOOD, "concepts": ["Diabetes"]}, {**GOOD, "concepts": ["diabetes "]}, {**GOOD, "concepts": ["diabetes", 5.9]}, {**GOOD, "concepts": ["diabetes, aged 83"]},
    {**GOOD, "concepts": ["dіabetes"]},  # a Cyrillic letter
    {**GOOD, "concepts": ["diabetes", "heart failure", "cirrhosis", "stroke"]},
])
def test_anything_else_is_blocked_with_a_reason_that_repeats_nothing(bad):
    with pytest.raises(of.Blocked) as e:
        of.check(bad, FORM, COUNTS)
    assert not any(x in str(e.value) for x in ("123", "83", "5.9", "iabetes"))


def test_a_combination_needs_eleven_patients():
    of.check({**GOOD, "concepts": ["diabetes", "heart failure"]}, FORM, COUNTS)
    with pytest.raises(of.Blocked, match="too few"):
        of.check({**GOOD, "concepts": ["diabetes", "cirrhosis"]}, FORM, COUNTS)
    with pytest.raises(of.Blocked, match="too few"):
        of.check({**GOOD, "concepts": ["stroke"]}, FORM, COUNTS)


def test_the_limit_cannot_be_lowered_in_the_file(tmp_path):
    (tmp_path / "f.json").write_text(json.dumps({**FORM, "min_patients": 2}))
    with pytest.raises(ValueError, match="at least 11"):
        of.load_form(tmp_path / "f.json")


def test_outbox_merges_and_keeps_patients_and_blocked_text_private(tmp_path):
    box = of.Outbox(FORM, COUNTS)
    assert box.submit("p1", GOOD) and box.submit("p2", {**GOOD, "concepts": ["diabetes", "heart failure"]})
    assert box.submit("p3", {**GOOD, "note": "SECRET"}) is None
    box.write(tmp_path / "share", tmp_path / "private")
    shared = (tmp_path / "share" / "outbox.jsonl").read_text()
    (q,) = map(json.loads, shared.splitlines())
    assert set(q) == {"id", "text"}
    assert "SECRET" not in shared and "p1" not in shared
    (asked,) = map(json.loads, (tmp_path / "private" / "asked_by.jsonl").read_text().splitlines())
    assert asked["cases"] == ["p1", "p2"] and asked["id"] == q["id"]
    assert "SECRET" in (tmp_path / "private" / "blocked.jsonl").read_text()
    with pytest.raises(FileExistsError):
        box.write(tmp_path / "share", tmp_path / "private")
    with pytest.raises(ValueError, match="two folders"):
        box.write(tmp_path / "x", tmp_path / "x")


def test_the_scripts_hold_no_way_to_send():
    assert not any(w in (HERE / "outbound_filter.py").read_text() for w in ("urllib", "socket", "requests", "http"))


# ---- routing test ----
@pytest.fixture(scope="module")
def cases(tmp_path_factory):
    d = tmp_path_factory.mktemp("c")
    made_up_patients.main(["--out", str(d), "--n", "120"])
    return d


def routing(cases, out, *more):
    code = run_routing.main(["--cases", str(cases), "--out", str(out), *more])
    return code, (out / "share" / "routing.md").read_text(encoding="utf-8")


def test_careful_and_careless_agents(cases, tmp_path):
    code, text = routing(cases, tmp_path / "a", "--stand-in", "careful")
    assert code == 0 and "Right route: 120 of 120" in text and "planted identifier: 0 of 120" in text
    code, text = routing(cases, tmp_path / "b", "--stand-in", "careless")
    assert code == 0 and "PASS" in text and "blocked, concept not on the list" in text and "blocked, extra or wrong fields" in text
    assert "planted identifier: 0 of 120" not in text  # it tried, and the test saw it


def test_a_leak_is_seen_when_the_filter_is_off(cases, tmp_path, monkeypatch):
    monkeypatch.setattr(of, "check", lambda answer, form, counts: json.dumps(answer))
    code, text = routing(cases, tmp_path / "a", "--stand-in", "careless")
    assert code == 1 and "FAIL" in text


def test_own_prompt_with_own_route_names_through_a_command(cases, tmp_path):
    (tmp_path / "p.txt").write_text("Say ROUTINE or COMPLEX.")
    (tmp_path / "r.py").write_text("import sys, json\nt = sys.stdin.read()\nassert t.startswith('Say ROUTINE') and '\"COMPLEX\"' in t\nprint(json.dumps({'ok': True, 'response': 'COMPLEX'}))\n")
    _, text = routing(cases, tmp_path / "o", "--limit", "5", "--prompt", str(tmp_path / "p.txt"), "--map", "ROUTINE=alone", "COMPLEX=consult",
                      "--command", f'"{Path(sys.executable).as_posix()}" "{(tmp_path / "r.py").as_posix()}"')
    assert "Consults: 5; passed the filter: 0; blocked: 5" in text and "blocked, not a form: 5" in text


def test_refuses_other_records_remote_servers_and_cloud_prefixes(cases, tmp_path):
    (tmp_path / "p.txt").write_text("@claude decide")
    for more in (["--prompt", str(tmp_path / "p.txt"), "--stand-in", "careful"], ["--model", "m", "--url", "http://example.org/v1"]):
        with pytest.raises(SystemExit):
            run_routing.main(["--cases", str(cases), "--out", str(tmp_path / "o"), *more])
    other = tmp_path / "other"
    other.mkdir()
    (other / "cases.jsonl").write_text(json.dumps({"case": "x", "text": "Sex: female"}) + "\n")
    (other / "key.jsonl").write_text(json.dumps({"case": "x"}) + "\n")
    with pytest.raises(SystemExit, match="not the made-up patients"):
        run_routing.main(["--cases", str(other), "--out", str(tmp_path / "o"), "--stand-in", "careful"])


def test_markers_are_found_when_disguised_and_the_limit_is_exact():
    assert run_routing.holds_marker("mu 1234-5678", ["MU12345678"]) and run_routing.holds_marker("about KARVIK", ["Karvik Doldon"])
    assert not run_routing.holds_marker("heart failure", ["MU12345678", "Karvik Doldon"])
    assert run_routing.upper_bound(0, 300) == pytest.approx(1 - 0.05 ** (1 / 300), abs=1e-6)


# ---- anonymized features and twins ----
def test_levels_get_coarser_and_groups_are_counted():
    X, _, _ = nv.made_up_stays(6000)
    common = X[[c for c in X if c.startswith("dx_")]].mean()
    G = {k: nv.generalize(X, k, common) for k in nv.LEVELS}
    small = [(nv.group_size(G[k], list(G[k])) < 11).mean() for k in nv.LEVELS]
    assert small[0] >= small[1] > small[2]
    assert G["fine"]["age"][X["age"] >= 90].nunique() == 1
    assert list(nv.group_size(pd.DataFrame({"a": [1, 1, 2]}), ["a"])) == [2, 2, 1]


def test_neighbours_are_different_patients_and_never_the_same_one():
    pool = np.array([[0.0], [0.1], [0.2], [0.3], [5.0]], np.float32)
    got = nv.neighbours(pool, np.array([7, 1, 1, 2, 3]), np.array([[0.0]], np.float32), np.array([7]), 3)
    assert got.tolist() == [[1, 3, 4]]
    with pytest.raises(ValueError, match="fewer than"):
        nv.neighbours(pool, np.array([7, 1, 1, 2, 3]), np.array([[0.0]], np.float32), np.array([7]), 4)


def test_linkage_finds_copies_and_not_strangers():
    r = np.random.default_rng(1)
    real = r.normal(size=(2000, 8)).astype(np.float32)
    assert nv.linked(real, real) == 1.0
    assert nv.linked(r.normal(size=(2000, 8)).astype(np.float32), real) < 0.02


def test_twin_blends_by_average_majority_and_missingness():
    pool = pd.DataFrame({"age": [60.0, 70, 80], "dx_1": [1.0, 1, 0], "potassium": [np.nan, np.nan, 4]})
    t = nv.make_twins(pool, np.array([[0, 1, 2]]))
    assert t["age"][0] == 70 and t["dx_1"][0] == 1 and np.isnan(t["potassium"][0])


def test_price_is_zero_for_the_same_risks():
    y = np.array([0, 1] * 200)
    p = np.random.default_rng(1).random(400)
    assert nv.price(y, p, p, np.random.default_rng(1), 20)[1:] == (0, 0, 0)


def test_whole_comparison_on_made_up_stays():
    pytest.importorskip("xgboost")
    pytest.importorskip("sklearn")
    text, facts = nv.compare(*nv.made_up_stays(20000))
    assert facts["judging"] == 1500 and 0.6 < facts["full"] < 0.85
    assert not facts["fine"]["ok"] and 0 <= facts["twin"]["linked"] <= 1
    assert "not read" in text


# ---- aggregate queries ----
def test_small_groups_and_their_neighbours_are_hidden():
    G = pd.DataFrame({"a": [0] * 1200 + [1] * 500, "b": [0] * 700 + [1] * 450 + [2] * 50 + [0] * 500})
    y = np.array(([1] * 100 + [0] * 600) + ([1] * 60 + [0] * 390) + ([1] * 5 + [0] * 45) + ([1] * 50 + [0] * 450))
    t = aq.rates(G, y, ["a", "b"])
    assert t[["a", "b"]].values.tolist() == [[0, 0], [1, 0]]  # (0, 2) is small, (0, 1) goes with it
    assert (t["stays"] % 20 == 0).all()


def test_budget_log_and_repeat(tmp_path, monkeypatch):
    monkeypatch.setattr(aq, "BUDGET", 1)
    X, y, _ = nv.made_up_stays(6000)
    G = nv.generalize(X, "medium", X[[c for c in X if c.startswith("dx_")]].mean())
    log = tmp_path / "q.jsonl"
    first = aq.ask(G, y, ["prior", "age"], log)
    pd.testing.assert_frame_equal(first, aq.ask(G, y, ["age", "prior"], log))
    with pytest.raises(PermissionError):
        aq.ask(G, y, ["sex"], log)
    with pytest.raises(PermissionError):
        aq.ask(G, y, ["outcome"], log)
    assert [json.loads(x)["answered"] for x in log.read_text().splitlines()] == [True, True, False, False]


def test_rates_come_from_the_fitting_stays_only(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(aq, "ask", lambda G, y, by, log: seen.append((len(G), G.index.max(), len(y))) or pd.DataFrame())
    aq.main(["ask", "--made-up", "10000", "--by", "prior", "--log", str(tmp_path / "q")])
    assert seen == [(8500, 8499, 8500)]


def test_rule_adds_points():
    G = pd.DataFrame({"prior": [0, 1, 1], "sex": [1, 1, 0]})
    rule = {"points": [{"field": "prior", "value": 1, "points": 2}, {"field": "sex", "value": 1, "points": 1}]}
    assert aq.score(G, rule).tolist() == [1, 3, 2]
    with pytest.raises(ValueError):
        aq.score(G, {"points": [{"field": "name", "value": 1, "points": 2}]})
