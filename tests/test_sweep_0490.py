"""Fixes from the pre-release sweep of 0.49.0: manifests, the release script, the OMCP guard, the leakage linter, site drift,
federated training, DeepSurv ties and small fixtures. Functional checks on toy data."""
import importlib.util
import json
import subprocess
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd
import pytest

from omop_etl.run_manifest import PoolingCompatibilityError, check_pooling_compatibility, run_provenance

ROOT = Path(__file__).resolve().parents[1]


# ---- manifests ------------------------------------------------------------------------------------------------------

def _man(vocab="v5.0 29-AUG-26", **options):
    return {"provenance": {"package_version": "0.49.0", "duckdb_version": "2.0.1", "vocabulary_version": vocab, "cdm_version": "5.4"},
            "options": options or {"window": 30}}


def test_unknown_vocabulary_is_unrecorded_not_a_shared_release():
    with pytest.raises(PoolingCompatibilityError, match="vocabulary_version was not recorded by any site"):
        check_pooling_compatibility({"A": _man("Unknown"), "B": _man("unknown ")})
    rep = check_pooling_compatibility({"A": _man("Unknown"), "B": _man("unknown ")}, allow=["vocabulary_version"])
    assert rep["allowed"] == ["vocabulary_version"]
    assert rep["unrecorded"] == ["vocabulary_version"]
    with pytest.raises(ValueError, match="vocabulary_version"):
        check_pooling_compatibility({"A": _man("Unknown"), "B": _man()})

    con = duckdb.connect()
    con.execute("CREATE TABLE cdm_source (vocabulary_version VARCHAR, cdm_version VARCHAR)")
    con.execute("INSERT INTO cdm_source VALUES ('Unknown', '5.4')")
    assert run_provenance(con)["vocabulary_version"] is None


def test_option_numbers_compare_by_value_and_an_empty_set_is_an_error():
    check_pooling_compatibility({"python": _man(window=30.0, cuts=[1.0, 2]), "r": _man(window=30, cuts=[1, 2])})
    with pytest.raises(ValueError, match="options"):
        check_pooling_compatibility({"A": _man(window=30.5), "B": _man(window=30)})
    with pytest.raises(ValueError, match="empty"):
        check_pooling_compatibility({})


def test_meta_analysis_warns_when_a_pooled_site_has_no_manifest():
    from omop_etl.federation import federated_meta_analysis

    kw = {"estimates": [0.2, 0.3], "std_errors": [0.1, 0.1], "sites": ["A", "B"]}
    with pytest.warns(UserWarning, match="not checked"):
        federated_meta_analysis(**kw, manifests={"A": _man()})


# ---- release --------------------------------------------------------------------------------------------------------

def test_release_script_never_moves_a_tag(tmp_path):
    text = (ROOT / "scripts" / "release.py").read_text(encoding="utf-8")
    assert '"--force"' not in text and '"-f"' not in text and '"add", "."' not in text

    spec = importlib.util.spec_from_file_location("release_script", ROOT / "scripts" / "release.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    def git(*args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.org", *args], cwd=tmp_path, check=True,
                       capture_output=True)

    git("init", "-q")
    git("commit", "-q", "--allow-empty", "-m", "x")
    assert not mod.tag_exists("v1.0.0", cwd=tmp_path)
    git("tag", "v1.0.0")
    assert mod.tag_exists("v1.0.0", cwd=tmp_path)


def test_release_goes_through_a_branch_and_a_pull_request(tmp_path, monkeypatch):
    text = (ROOT / "scripts" / "release.py").read_text(encoding="utf-8")
    assert '"push", "origin", "main"' not in text
    spec = importlib.util.spec_from_file_location("release_script", ROOT / "scripts" / "release.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    for k in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(k, "t")
    for k in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(k, "t@example.org")

    repo = tmp_path / "repo"
    def git(*args):
        return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()

    subprocess.run(["git", "init", "-q", "--bare", str(tmp_path / "origin.git")], check=True)
    repo.mkdir()
    git("init", "-q", "-b", "main")
    git("remote", "add", "origin", str(tmp_path / "origin.git"))
    (repo / "DESCRIPTION").write_text("Version: 1.0.0\n", encoding="utf-8")
    git("add", "DESCRIPTION")
    git("commit", "-q", "-m", "x")
    git("push", "-q", "origin", "main")
    main = git("rev-parse", "main")

    gh, real = [], mod.run_cmd
    monkeypatch.setattr(mod, "run_cmd", lambda cmd, **kw: gh.append(cmd) if cmd[0] == "gh" else real(cmd, **kw))
    (repo / "DESCRIPTION").write_text("Version: 1.1.0\n", encoding="utf-8")
    (repo / "stray.txt").write_text("x", encoding="utf-8")
    mod.open_release_pr("1.1.0", cwd=repo)
    assert git("ls-remote", "origin", "refs/heads/main").split()[0] == main  # main did not move
    assert git("diff", "--name-only", "main", "release/v1.1.0") == "DESCRIPTION"
    assert git("ls-remote", "--heads", "origin", "release/v1.1.0") and gh[0][:3] == ["gh", "pr", "create"]
    with pytest.raises(SystemExit):
        mod.open_release_pr("1.1.0", cwd=repo)

    with pytest.raises(SystemExit):
        mod.tag_release("1.1.0", cwd=repo)  # not merged yet
    assert git("tag") == ""
    git("push", "-q", "origin", "release/v1.1.0:main")  # stands in for the merge
    mod.tag_release("1.1.0", cwd=repo)
    assert git("tag") == "v1.1.0" and git("ls-remote", "--tags", "origin") == ""

    for bad in (["--bump", "2.0.0", "--tag"], ["--tag", "--push"], ["--push", "--publish"]):
        monkeypatch.setattr("sys.argv", ["release.py", *bad])
        with pytest.raises(SystemExit):
            mod.main()


# ---- OMCP -----------------------------------------------------------------------------------------------------------

@pytest.fixture()
def toolkit(tmp_path):
    from omop_etl.omcp_server import OmcpToolkit

    path = tmp_path / "cdm.duckdb"
    con = duckdb.connect(str(path))
    con.execute("CREATE TABLE person (person_id BIGINT, birth_datetime TIMESTAMP, gender_concept_id INT, race_concept_id INT)")
    con.execute("INSERT INTO person SELECT range, TIMESTAMP '1950-01-01', CASE WHEN range < 3 THEN 1 ELSE 2 END, "
                "CASE WHEN range < 2 THEN NULL ELSE 0 END FROM range(20)")
    con.close()
    (tmp_path / "x.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    return OmcpToolkit(path)


@pytest.mark.parametrize("sql", [
    "SELECT person_id, birth_datetime FROM person",
    "SELECT DISTINCT birth_datetime FROM person",
    "SELECT person_id, birth_datetime FROM person GROUP BY 1, 2",
    "SELECT person_id, * FROM person",
    "SELECT COLUMNS('.*') FROM person",
    "SELECT p FROM person p",
    "SELECT max(p) FROM person p",
    "SELECT list(person_id) FROM person",
    "SELECT string_agg(person_id::VARCHAR) FROM person",
    "SELECT max(location_id) FROM person",
    "SELECT max(provider_id) FROM person",
    "SELECT count(*) FROM read_csv_auto/**/('x.csv')",
])
def test_omcp_refuses_blocked_columns_and_collected_rows(toolkit, sql):
    from omop_etl.omcp_server import OmcpSecurityError

    with pytest.raises(OmcpSecurityError):
        toolkit.safe_aggregate_query(sql)


def test_omcp_cannot_reach_a_file_even_past_the_text_checks(toolkit):
    with pytest.raises(duckdb.Error, match="(?i)cannot access|disabled"):
        toolkit.safe_aggregate_query(f"SELECT max(a) FROM/**/'{(toolkit.db_path.parent / 'x.csv').as_posix()}'")


@pytest.mark.parametrize("sql, want", [
    ("SELECT count(*) AS x FROM person WHERE gender_concept_id = 1", [{"x": "<5"}]),
    ("SELECT gender_concept_id AS g, count(*) AS size FROM person GROUP BY 1 ORDER BY 1", [{"g": 1, "size": "<5"}, {"g": 2, "size": 17}]),
    ("WITH a AS (SELECT gender_concept_id AS g, count(*) AS k FROM person GROUP BY 1) SELECT g, k AS z FROM a ORDER BY g",
     [{"g": 1, "z": "<5"}, {"g": 2, "z": 17}]),
    ("SELECT sum(CASE WHEN gender_concept_id = 1 THEN 1 ELSE 0 END) AS f FROM person", [{"f": "<5"}]),
    # a share over another count is not a count (a count divided by a constant is, and is refused: tests/test_omcp_cast_suppression.py)
    ("SELECT count(*) * 1.0 / (SELECT count(*) FROM person) AS share, avg(gender_concept_id) AS m FROM person", [{"share": 1.0, "m": 1.85}]),
])
def test_omcp_suppresses_small_counts_under_any_name(toolkit, sql, want):
    assert toolkit.safe_aggregate_query(sql) == want


def test_omcp_missing_rate_does_not_give_back_a_suppressed_count(toolkit):
    small = toolkit.site_missingness_summary("person", "race_concept_id")
    assert small["n_null"] == "<5" and small["missing_rate"] is None
    assert toolkit.site_missingness_summary("person", "gender_concept_id")["missing_rate"] == 0.0


# ---- leakage linter -------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("where, leaks", [
    ("d >= index_date - INTERVAL '365 days' AND d <= index_date", False),
    ("d >= date_add(index_date, INTERVAL -30 DAY)", False),
    ("d >= date_add(index_date, INTERVAL 30 DAY)", True),
    ("m.d >= c.index_date", True),
    ("m.d > cohort.discharge_date", True),
    ("d <= c.index_date", False),
    ("d <= c.index_date + INTERVAL 30 DAY", True),
])
def test_linter_lookback_windows_and_aliases(where, leaks):
    from omop_etl.leakage_linter import lint_feature_sql

    assert bool(lint_feature_sql(f"SELECT 1 FROM m WHERE {where}")) is leaks


def test_linter_reads_a_plain_list_of_names():
    from omop_etl.leakage_linter import lint_feature_spec

    rep = lint_feature_spec({"features": ["hba1c_mean", "readmitted_30d"]})
    assert rep.n_features_checked == 2 and [f.feature for f in rep.findings] == ["readmitted_30d"]


# ---- site drift -----------------------------------------------------------------------------------------------------

def test_drift_does_not_depend_on_the_dtype():
    from omop_etl.site_drift import compute_covariate_drift

    ref = [0, 1] * 200
    cur = pd.Series([0.0, 1.0] * 200)
    cur[:4] = np.nan
    same = {"float": cur, "Int64": cur.astype("Int64"), "object": cur.map({0.0: False, 1.0: True}).astype(object)}
    for name, c in same.items():
        psi = compute_covariate_drift(pd.DataFrame({"f": ref}), pd.DataFrame({"f": c})).features["psi"][0]
        assert psi < 0.1, name
    cat = pd.DataFrame({"f": pd.Categorical(["a", "b", None] * 20)})
    assert compute_covariate_drift(cat, cat).features["psi"][0] == 0


def test_two_site_gap_is_measured_against_the_other_site():
    from omop_etl.site_drift import audit_site_missingness_and_prevalence

    a = pd.DataFrame({"x": [1.5] * 100, "med": [1] * 40 + [0] * 60})
    b = pd.DataFrame({"x": [1.5] * 70 + [np.nan] * 30, "med": [1] * 15 + [0] * 85})
    flags = {(f.site, f.feature, f.metric) for f in audit_site_missingness_and_prevalence({"a": a, "b": b}).flags}
    assert ("b", "x", "missingness_outlier") in flags and ("a", "x", "missingness_outlier") not in flags
    assert ("b", "med", "prevalence_outlier") in flags


# ---- federated training, survival, small ones -----------------------------------------------------------------------

def test_auroc_ties_do_not_depend_on_row_order():
    from omop_etl.flower_federation import _binary_auroc

    assert _binary_auroc(np.array([0, 0, 1, 1]), np.full(4, 0.5)) == 0.5
    assert _binary_auroc(np.array([1, 1, 0, 0]), np.full(4, 0.5)) == 0.5


def test_fedprox_with_batch_norm_and_manifest_check():
    torch = pytest.importorskip("torch")
    from omop_etl.flower_federation import run_flower_simulation

    rng = np.random.default_rng(0)
    x = rng.normal(size=(40, 3)).astype("float32")
    y = (x[:, 0] > 0).astype("float32")
    sites = {"A": (x[:15], y[:15], x[15:20], y[15:20]), "B": (x[20:35], y[20:35], x[35:], y[35:])}

    def factory():
        return torch.nn.Sequential(torch.nn.Linear(3, 4), torch.nn.BatchNorm1d(4), torch.nn.ReLU(), torch.nn.Linear(4, 1))

    kw = {"num_rounds": 1, "local_epochs": 1, "proximal_mu": 0.1, "backend": "local"}
    res = run_flower_simulation(sites, factory, manifests={"A": _man(), "B": _man()}, **kw)
    assert len(res.history) == 1 and np.isfinite(res.history[0].train_loss)
    with pytest.raises(ValueError, match="no manifest"):
        run_flower_simulation(sites, factory, manifests={"A": _man()}, **kw)
    with pytest.raises(ValueError, match="vocabulary_version"):
        run_flower_simulation(sites, factory, manifests={"A": _man(), "B": _man("v5.0 01-JAN-20")}, **kw)


def test_deepsurv_loss_with_tied_times_does_not_depend_on_row_order():
    pytest.importorskip("torch")
    from omop_etl.deep_survival import fit_predict_deepsurv

    x = np.random.default_rng(1).normal(size=(30, 3)).astype("float32")
    time = np.full(30, 7.0)
    event = np.array([1, 0] * 15)
    perm = np.random.default_rng(2).permutation(30)
    kw = {"epochs": 1, "hidden": (4,), "dropout": 0.0}
    a = fit_predict_deepsurv(x, time, event, x, **kw).train_losses[0]
    b = fit_predict_deepsurv(x[perm], time[perm], event[perm], x, **kw).train_losses[0]
    assert a == pytest.approx(b, rel=1e-5)


def test_ancestor_lookup_takes_an_array_and_fixture_visits_end_after_they_start(tmp_path):
    from omop_etl.concept_graph import fetch_ancestors_from_duckdb
    from omop_etl.patient_generator import generate_patient_generator_fixture

    path = tmp_path / "v.duckdb"
    con = duckdb.connect(str(path))
    con.execute("CREATE TABLE concept_ancestor AS SELECT 1 AS ancestor_concept_id, 2 AS descendant_concept_id, 1 AS min_levels_of_separation")
    con.close()
    assert len(fetch_ancestors_from_duckdb(path, np.array([2, 3]))) == 1
    assert fetch_ancestors_from_duckdb(path, np.array([], dtype=int)).empty

    out = generate_patient_generator_fixture(tmp_path / "pg", n_persons=60, file_format="csv")
    v = pd.read_csv(out / "visit_occurrence.csv", parse_dates=["visit_start_date", "visit_end_date"])
    assert (v["visit_end_date"] > v["visit_start_date"]).all()


def test_python_manifest_outputs_are_checked(tmp_path):
    from omop_etl.run_manifest import ManifestVerificationError, RunManifest, verify_manifest

    out = tmp_path / "out.csv"
    out.write_text("a\n1\n", encoding="utf-8")
    m = RunManifest("t", outputs=[out])
    path = m.write(tmp_path / "m.json")
    assert json.loads(path.read_text(encoding="utf-8"))["outputs"]
    verify_manifest(path)
    out.write_text("a\n2\n", encoding="utf-8")
    with pytest.raises(ManifestVerificationError, match="SHA-256"):
        verify_manifest(path)
