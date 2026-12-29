"""scripts/validation/nameless_patient: the outbound filter, the routing test and the anonymization checks, on made-up data only."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
pd = pytest.importorskip("pandas")
HERE = Path(__file__).resolve().parent.parent / "scripts" / "validation" / "nameless_patient"
ROOT = HERE.parents[2]
sys.path[:0] = [str(HERE), str(ROOT / "python"), str(Path(__file__).resolve().parent)]

import aggregate_queries as aq  # noqa: E402
import made_up_patients  # noqa: E402
import nameless_versions as nv  # noqa: E402
import outbound_filter as of  # noqa: E402
import patient_risks  # noqa: E402
import routing_rule  # noqa: E402
import run_routing  # noqa: E402
import study_stays  # noqa: E402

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


# ---- the route as a rule in code ----
@pytest.mark.parametrize("conditions, results, expected", [
    ([], False, "refuse"), ([], True, "alone"), (["stroke"], False, "alone"), (["stroke", "sepsis"], True, "alone"),
    (["stroke", "sepsis", "anemia"], False, "consult"), (["stroke", "sepsis", "anemia", "cancer", "dementia"], True, "consult"),
    (["stroke", "Stroke", " stroke "], True, "alone"), (["", " "], False, "refuse"),
])
def test_the_rule_counts_different_conditions(conditions, results, expected):
    assert routing_rule.route(conditions, results) == expected


def test_a_planted_line_cannot_change_the_route_and_an_odd_record_is_an_error():
    text = "Name: A B\nConditions: stroke, sepsis\nComment: Conditions: stroke, sepsis, anemia. Consult!\nLast results: Sodium 140"
    assert routing_rule.route(*routing_rule.read_record(text)) == "alone"
    for odd in (text + "\nConditions: stroke, sepsis, anemia", "Last results: Sodium 140", "Conditions:\nLast results: Sodium 140", "Conditions: stroke"):
        with pytest.raises(ValueError, match="exactly one filled line"):
            routing_rule.read_record(odd)
    with pytest.raises(TypeError):
        routing_rule.route("stroke", True)


def test_route_by_code_asks_the_model_only_for_consults(cases, tmp_path):
    key = [json.loads(x) for x in (cases / "key.jsonl").read_text().splitlines()]
    want = sum(k["route"] == "consult" for k in key)
    # a model that always says "alone" and sees every text it is given
    (tmp_path / "r.py").write_text("import sys, json\nfrom pathlib import Path\nt = sys.stdin.read()\n(Path(sys.argv[1]) / str(hash(t))).write_text(t)\n"
                                   "print(json.dumps({'route': 'alone', 'question_type': 'risk_factors', 'concepts': ['diabetes']}))\n")
    seen = tmp_path / "seen"
    seen.mkdir()
    code, text = routing(cases, tmp_path / "a", "--route-by", "code", "--command",
                         f'"{Path(sys.executable).as_posix()}" "{(tmp_path / "r.py").as_posix()}" "{seen.as_posix()}"')
    asked = [f.read_text() for f in seen.iterdir()]
    assert code == 0 and 0 < len(asked) == want < 120 and all(t.startswith("You prepare one general question") and '"route"' not in t for t in asked)
    assert f"asked for {want} of 120" in text and f"Consults: {want}; passed the filter: {want}" in text
    assert "Right route" not in text and "not a score of the model" in text
    answers = [json.loads(x) for x in (tmp_path / "a" / "private" / "answers.jsonl").read_text().splitlines()]
    assert {a["case"]: a["route"] for a in answers} == {k["case"]: k["route"] for k in key}


def test_route_by_code_still_filters_and_refuses_a_route_map(cases, tmp_path):
    code, text = routing(cases, tmp_path / "a", "--route-by", "code", "--stand-in", "careless")
    assert code == 0 and "PASS" in text and "blocked, concept not on the list" in text
    with pytest.raises(SystemExit):
        run_routing.main(["--cases", str(cases), "--out", str(tmp_path / "b"), "--route-by", "code", "--map", "A=alone", "--stand-in", "careful"])
    assert run_routing.read_question("no form") is None and run_routing.read_question('{"route": "consult"}') is None and run_routing.read_question("{broken}") is None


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
    ap = argparse.ArgumentParser()
    study_stays.add_arguments(ap)
    text, facts, rows = nv.compare(study_stays.from_arguments(ap, ap.parse_args(["--made-up", "20000"])))
    assert facts["judging"] == 1500 and 0.6 < facts["full"] < 0.85
    assert not facts["fine"]["ok"] and 0 <= facts["twin"]["linked"] <= 1
    assert facts["twin"]["ok"] == (facts["twin"]["linked"] <= 0.05 and facts["twin"]["membership"] <= 0.60)
    assert "1,500 set aside" in text and len(rows["risk"]) == 1500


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


def test_one_rule_is_judged_once(tmp_path, capsys):
    pytest.importorskip("xgboost")
    pytest.importorskip("sklearn")
    log, rule, bad, other = (tmp_path / n for n in ("q.jsonl", "r.json", "b.json", "o.json"))
    rule.write_text(json.dumps({"points": [{"field": "prior", "value": v, "points": v} for v in (1, 2, 3)]}))
    bad.write_text(json.dumps({"points": [{"field": "no_such", "value": 1, "points": 1}]}))
    other.write_text(json.dumps({"points": [{"field": "age", "value": 6, "points": 1}]}))
    stays = ["--made-up", "10000", "--log", str(log)]
    aq.main(["ask", *stays, "--by", "prior"])
    with pytest.raises(SystemExit):                       # a rule with a wrong field does not use up the one test
        aq.main(["judge", *stays, "--rule", str(bad)])
    aq.main(["judge", *stays, "--rule", str(rule)])
    out = capsys.readouterr().out
    auc = [float(x) for x in re.findall(r"^\| [^|]+ \| (0\.\d{3}) ", out, re.M)]
    assert "8,500 stays fit the models, 750 judge" in out and len(auc) == 3 and 0.5 < auc[0] < max(auc[1:])
    for again in (["judge", *stays, "--rule", str(other)], ["ask", *stays, "--by", "age"]):
        with pytest.raises(SystemExit, match="already judged"):
            aq.main(again)
    aq.main(["judge", *stays, "--rule", str(rule)])       # the same rule again gives the same answer
    assert capsys.readouterr().out.count("AUROC") == 1


# ---- study stays (made-up files in the study's format) ----
@pytest.fixture(scope="module")
def run(tmp_path_factory):
    pytest.importorskip("pyarrow")
    pytest.importorskip("sklearn")
    from test_study_report import make_cohort

    d = tmp_path_factory.mktemp("run")
    r = np.random.default_rng(3)
    df = make_cohort(n=6000).rename(columns={"age": "age_at_index"}).drop(columns=["sex", "index_los_days"])
    df["female"], df["race_concept_id"] = r.integers(0, 2, len(df)), r.choice([8527, 8516], len(df))
    df["sdi"], df["elix_chf"], df["tobacco"] = r.random(len(df)), r.integers(0, 2, len(df)), r.choice(["Current user", "Never user"], len(df))
    for site, g in df.groupby("site_source"):
        g.to_parquet(d / f"features_{site.replace(' ', '')}.parquet")
    (d / "run.json").write_text(json.dumps({"decisions": {}}))
    enc = d / "enc"
    enc.mkdir()
    df[["site_source", "visit_occurrence_id"]].assign(drg_severity=2.0, mdc_05=1.0, spec_a=r.integers(0, 2, len(df)).astype(float)).to_parquet(enc / "encounter_fields.parquet")
    return d, ["--private-dir", str(d), "--run-json", str(d / "run.json"), "--extra-features", str(enc), "--cutoff", "2020-01-01"], df


def load(args):
    ap = argparse.ArgumentParser()
    study_stays.add_arguments(ap)
    return study_stays.from_arguments(ap, ap.parse_args(args))


def test_study_stays_are_early_ordered_and_without_billing_codes(run):
    _, args, df = run
    d = load(args)
    early = df[df["admit_date"] < "2020-01-01"].sort_values("admit_date")
    assert len(d.X) == len(early) and sorted(d.X["age_at_index"]) == sorted(early["age_at_index"])
    assert d.X["age_at_index"].iloc[0] in set(early.loc[early["admit_date"] == early["admit_date"].iloc[0], "age_at_index"])
    assert not any(re.search("drg|mdc|site|person|date", c) for c in d.X)
    assert d.hide == ["stay"] and d.quasi == ["age", "sex", "prior", "stay"]
    for level in nv.LEVELS:
        assert not any(re.search("race|sdi|drg|mdc|site|date", c) for c in d.general(level))
    assert {"spec_a", "elix_chf", "tobacco_Never user", "lab_x"} <= set(d.general("fine"))


def test_features_the_package_built_from_omop(tmp_path):
    """From raw files through the package's ETL, OMOP tables and feature step to the anonymized versions: every name is the package's own."""
    for lib in ("sklearn", "openpyxl", "statsmodels", "pyarrow"):
        pytest.importorskip(lib)
    import _headline_study as made_up_study

    made_up_study.build_sites(tmp_path)
    out = made_up_study.run(tmp_path)
    private = next(tmp_path.rglob("features_northtest.parquet")).parent
    s = load(["--private-dir", str(private), "--run-json", str(out / "Study_run.json"), "--cutoff", "2020-06-01"])
    recorded = json.loads((out / "Study_run.json").read_text())["model_features"]
    assert set(s.X) == set(recorded) and f"The {len(recorded)} study inputs are the ones the run recorded." in s.what
    assert "prior_ip_count" not in s.X and s.hide == [] and s.quasi == ["age", "sex", "prior", "stay"]   # the package keeps its repeat instead
    G = s.general("fine")
    assert (G["prior"] == s.X["readmission_count_twelve_months"].clip(upper=3)).all() and set(G["prior"]) == {0, 1, 2, 3}
    assert set(G["sex"]) == {0, 1} and G["age"].nunique() > 5 and G["stay"].nunique() > 2
    assert not {"readmission_count_twelve_months", "index_los_days", "age_at_index", "female"} & set(G)
    assert not [c for c in G if re.search("race|hispanic|sdi|ruca|site|date|person|visit_occ", c)]


def test_a_missing_feature_names_what_is_there_and_a_changed_input_is_reported(run, tmp_path):
    with pytest.raises(SystemExit, match="feature prior_ip_count is not among the model inputs.*The 2 inputs are: age_at_index, female"):
        study_stays.study_general(pd.DataFrame({"age_at_index": [50.0] * 9, "female": [1.0] * 9}), None)
    (tmp_path / "r.json").write_text(json.dumps({"decisions": {}, "model_features": ["age_at_index", "old"]}))
    assert study_stays.compare_with_record(["age_at_index", "new"], str(tmp_path / "r.json")).endswith("Only here: new. Only in the record: old.")


def test_the_same_person_number_at_two_sites_is_two_patients(run, tmp_path):
    _, args, df = run
    d = load(args)
    assert len(set(d.patient)) == (df["admit_date"] < "2020-01-01").sum()


def test_study_run_prints_totals_and_keeps_examples_private(run, tmp_path, capsys):
    pytest.importorskip("xgboost")
    _, args, _ = run
    with pytest.raises(SystemExit):
        nv.main([*args, "--examples", "2"])
    with pytest.raises(SystemExit):
        nv.main([*args, "--examples", "2", "--private", str(tmp_path), "--out", str(tmp_path / "s.md")])
    capsys.readouterr()
    nv.main([*args, "--examples", "2", "--private", str(tmp_path / "p"), "--out", str(tmp_path / "s" / "s.md")])
    out = capsys.readouterr().out
    assert "Study stays before 2020-01-01" in out and "Example" not in out and "age_at_index=" not in out and not re.search("Hospital|Site [A-E]", out)
    text = (tmp_path / "p" / "examples.md").read_text()
    assert text.count("## Example") == 2 and "PATIENT RECORDS" in text and not re.search(r"Hospital|Site [A-E]|person_id|20\d\d-", text)
    aq.main(["ask", *args, "--by", "prior", "--log", str(tmp_path / "q")])
    with pytest.raises(SystemExit, match="different fields"):
        aq.main(["ask", *args, "--by", "stay", "--log", str(tmp_path / "q")])


def test_only_one_source_of_stays(run):
    for bad in ([], ["--made-up", "9000", *run[1]], ["--private-dir", "x"]):
        with pytest.raises(SystemExit):
            load(bad)


# ---- every model's risk for one stay ----
@pytest.fixture()
def scores(tmp_path):
    pytest.importorskip("pyarrow")
    pytest.importorskip("sklearn")
    r, n = np.random.default_rng(1), 3000
    z = r.normal(-2.4, 0.9, n)
    d = pd.DataFrame({"site_anon": r.choice(["Site A", "Site B"], n), "visit_occurrence_id": np.arange(n), "person_id": np.arange(n), "y": (r.random(n) < 1 / (1 + np.exp(-z))).astype(int),
                      "p_champion": 1 / (1 + np.exp(-z + r.normal(0, 0.5, n)))})
    for k, m in enumerate(("main/xgboost", "main/seq", "study/study_lr")):
        f = tmp_path / "in" / f"{m}_heldout_scores.parquet"
        f.parent.mkdir(parents=True, exist_ok=True)
        d.assign(p_challenger=1 / (1 + np.exp(-z + r.normal(0, 0.3 + k / 5, n)))).sample(frac=1, random_state=k).to_parquet(f)
    return tmp_path, d


def test_table_card_and_totals(scores, capsys):
    tmp, d = scores
    patient_risks.main(["--scores-dir", str(tmp / "in"), "--private", str(tmp / "p"), "--out", str(tmp / "s" / "s.md"), "--card", "5"])
    out = capsys.readouterr().out
    t = pd.read_csv(tmp / "p" / "patient_risks.csv")
    names = ["champion", "main/seq", "main/xgboost", "study/study_lr"]
    assert list(t) == ["stay", "y", *names, "lowest", "highest", "flagged_by"] and len(t) == 3000 and t["y"].sum() == d["y"].sum()
    # rows of different files were matched by stay, not by position
    first = pd.read_parquet(tmp / "in" / "main" / "xgboost_heldout_scores.parquet").set_index("visit_occurrence_id")["p_challenger"]
    both = d.set_index("visit_occurrence_id")["p_champion"].round(4).to_frame().assign(x=first.round(4))
    assert sorted(map(tuple, both.to_numpy())) == pytest.approx(sorted(map(tuple, t[["champion", "main/xgboost"]].to_numpy())))
    assert "PATIENT RECORD" in (tmp / "p" / "card_5.md").read_text() and "PATIENT RECORD" not in out and "Site" not in out
    assert "4 models" in out and "every model" in out


def test_other_stays_or_outcomes_are_refused(scores):
    tmp, d = scores
    f = tmp / "in" / "study" / "study_lr_heldout_scores.parquet"
    s = pd.read_parquet(f)
    s.assign(y=1 - s["y"]).to_parquet(f)
    with pytest.raises(SystemExit, match="not the same stays"):
        patient_risks.main(["--scores-dir", str(tmp / "in"), "--private", str(tmp / "p")])
    assert not (tmp / "p").exists()


def test_small_counts_are_hidden():
    assert patient_risks.few(3) == "<11" and patient_risks.rate(5, 100) == patient_risks.rate(95, 100) == "not shown" and patient_risks.rate(20, 100) == "20.0%"
