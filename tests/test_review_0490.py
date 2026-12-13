"""Findings of the 0.49.0 consolidated review: person loader, cohorts, data quality, the OMCP guard, the leakage linter, site drift,
MEDS, AIPW, conformal sets, GRU-D means, PatientGenerator and the Flower backend. Functional checks on toy data."""
import datetime
import types
import warnings

import duckdb
import numpy as np
import pandas as pd
import pytest

from omop_etl import build_schema, create_cohort, load_person, provenance, run_dqd
from omop_etl.build_omop_cdm import load_macros


# ---- person loader, cohort, data quality, provenance ----------------------------------------------------------------

def _person_db(tmp_path, rows):
    (tmp_path / "demographic.csv").write_text("PATID,SEX,BIRTH_DATE,RACE,HISPANIC,PROVIDERID\n" + "\n".join(rows) + "\n", encoding="utf-8")
    con = duckdb.connect()
    build_schema(con)
    load_macros(con, skip_unresolved=True)
    return con


def test_person_without_a_birth_date_is_counted_not_fatal(tmp_path):
    con = _person_db(tmp_path, ["p1,F,1970-01-02,05,N,", "p2,M,,03,N,", "p3,M,not-a-date,03,N,", "p4,X,1980-01-01,99,Q,", "p5,F,2999-01-01,05,N,"])
    with pytest.warns(UserWarning) as rec:
        load_person(con, str(tmp_path))
    text = " ".join(str(w.message) for w in rec)
    assert "2 patient(s) without a usable BIRTH_DATE" in text and "1 patient(s) with a BIRTH_DATE in the future" in text
    assert "SEX=1, RACE=1, HISPANIC=1" in text
    assert [r[0] for r in con.execute("SELECT person_source_value FROM person ORDER BY 1").fetchall()] == ["p1", "p4", "p5"]


def test_person_audit_is_silent_on_valid_codes(tmp_path, recwarn):
    load_person(_person_db(tmp_path, ["p1,F,1970-01-02,05,N,", "p2,UN,1970-01-02,NI,R,", "p3,,1970-01-02,,,"]), str(tmp_path))
    assert not [w for w in recwarn if "DEMOGRAPHIC" in str(w.message)]


def test_create_cohort_keeps_an_exact_duplicate_once():
    con = duckdb.connect()
    create_cohort(con, 1, "dup", entry_sql="SELECT 1 AS person_id, DATE '2021-06-01' AS start_date FROM range(2) "
                                           "UNION ALL SELECT 1, DATE '2021-07-01'")
    assert con.execute("SELECT count(*) FROM cohort").fetchall() == [(2,)]


def test_headline_dqd_checks_the_year_of_birth():
    con = duckdb.connect()
    con.execute("CREATE TABLE person (person_id INT, gender_concept_id INT, year_of_birth INT)")
    con.execute("INSERT INTO person VALUES (1, 0, 1970), (2, 0, 1849), (3, 0, ?)", [datetime.date.today().year + 1])
    res = {r["check_id"]: r for r in run_dqd(con, check_levels=("FIELD",))["CheckResults"]}
    got = res["FIELD_PLAUSIBLE_YEAR_OF_BIRTH_PERSON"]
    assert got["failed"] and got["num_violated_rows"] == 2


def test_provenance_has_no_commit_outside_a_checkout(monkeypatch, tmp_path):
    from omop_etl import integrity

    monkeypatch.setattr(integrity, "__file__", str(tmp_path / "site-packages" / "omop_etl" / "integrity.py"))
    assert provenance()["git_commit"] is None


# ---- OMCP -----------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("sql", [
    "SELECT ALL * FROM person",
    "SELECT/**/ * FROM person",
    "SELECT person_id, * FROM person",
    "SELECT address_1, city, zip, count(*) AS n FROM location GROUP BY ALL",
    "SELECT year_of_birth, month_of_birth, day_of_birth, count(*) FROM person GROUP BY ALL",
    "SELECT max(\"birth_datetime\") FROM person",
    "SELECT person_id, max(death_date) FROM death GROUP BY 1",
])
def test_omcp_refuses_identifying_columns(sql):
    from omop_etl.omcp_server import OmcpSecurityError, validate_omcp_sql

    with pytest.raises(OmcpSecurityError):
        validate_omcp_sql(sql)


@pytest.mark.parametrize("sql", [
    "SELECT count(*) FROM visit_occurrence GROUP BY person_id",
    "SELECT person_id AS p, count(*) AS n FROM visit_occurrence GROUP BY 1",
    "SELECT person_id, count(*) FROM visit_occurrence GROUP BY ALL",
    "SELECT hash(v.person_id) AS h, count(*) FROM visit_occurrence v GROUP BY h",
    "SELECT p, count(*) FROM (SELECT person_id AS p FROM visit_occurrence) GROUP BY p",
    "WITH a(p) AS (SELECT person_id FROM visit_occurrence) SELECT p, count(*) FROM a GROUP BY p",
    "SELECT p, count(*) FROM (SELECT person_id FROM visit_occurrence) AS t(p) GROUP BY p",
    "SELECT n FROM (SELECT person_id, count(*) AS n FROM visit_occurrence GROUP BY person_id)",
    "SELECT visit_occurrence_id, count(*) FROM visit_occurrence GROUP BY 1",
    "SELECT rowid, count(*) FROM visit_occurrence GROUP BY 1",
    "SELECT max(person_id) FROM visit_occurrence",
])
def test_omcp_allows_one_row_per_person(sql):
    from omop_etl.omcp_server import validate_omcp_sql

    assert validate_omcp_sql(sql) == sql


@pytest.mark.parametrize("sql", [
    "SELECT c FROM person AS t(a, b, c)",
    "SELECT max(t.c) FROM person t(a, b, c)",
    "SELECT #3 FROM person",
    "SELECT main.person FROM person",
    "SELECT x FROM (FROM person) AS q(a, b, x)",
    "WITH q(a, b, x) AS (FROM person) SELECT x FROM q",
    "SELECT k FROM (person JOIN visit_occurrence USING (person_id)) AS t(a, b, k)",
    "SELECT x FROM person UNPIVOT (x FOR n IN (COLUMNS('per.*value')))",
])
def test_omcp_refuses_blocked_columns_reached_without_their_name(sql):
    from omop_etl.omcp_server import OmcpSecurityError, validate_omcp_sql

    with duckdb.connect() as con:  # each one would return the source value
        con.execute("CREATE TABLE person AS SELECT 1 AS person_id, 2 AS gender_concept_id, 'S' AS person_source_value")
        con.execute("CREATE TABLE visit_occurrence AS SELECT 1 AS person_id, 3 AS visit_concept_id")
        try:
            assert "'S'" in str(con.execute(sql).fetchall())
        except duckdb.BinderException:  # DuckDB 1.5 does not rename the columns of a parenthesised join
            assert duckdb.__version__.startswith("1.")
            return
    with pytest.raises(OmcpSecurityError):
        validate_omcp_sql(sql)


def test_omcp_caps_the_rows_and_says_so(tmp_path, monkeypatch):
    import sys
    import types

    from omop_etl import omcp_server

    path = tmp_path / "c.duckdb"
    with duckdb.connect(str(path)) as con:
        con.execute("CREATE TABLE person AS SELECT range AS person_id FROM range(1005)")
    ask = omcp_server.OmcpToolkit(path).safe_aggregate_query
    sql = "SELECT person_id FROM person ORDER BY 1"
    with pytest.warns(UserWarning, match="first 1000 rows"):
        assert len(ask(sql, max_rows=10**6)) == 1000
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert len(ask(sql + " LIMIT 200")) == 200

    tools = {}

    class FastMCP:
        def __init__(self, name):
            pass

        def tool(self):
            return lambda f: tools.setdefault(f.__name__, f)

    monkeypatch.setitem(sys.modules, "mcp", types.ModuleType("mcp"))
    monkeypatch.setitem(sys.modules, "mcp.server", types.ModuleType("mcp.server"))
    fake = types.ModuleType("mcp.server.fastmcp")
    fake.FastMCP = FastMCP
    monkeypatch.setitem(sys.modules, "mcp.server.fastmcp", fake)
    monkeypatch.setitem(sys.modules, "mcp.server.mcpserver", None)  # an installed mcp 2.x would be found first
    omcp_server.build_fastmcp_server(path)
    out = tools["read_only_query"](sql)
    assert len(out["rows"]) == 200 and "first 200 rows" in out["notes"][0]
    assert "individual-level" in tools["read_only_query"].__doc__
    assert tools["read_only_query"]("SELECT count(*) AS n FROM person") == {"rows": [{"n": 1005}], "notes": []}


@pytest.mark.parametrize("sql", [
    "SELECT visit_concept_id, count(DISTINCT person_id) AS n FROM visit_occurrence GROUP BY 1",
    "SELECT avg(n) FROM (SELECT person_id, count(*) AS n FROM visit_occurrence GROUP BY person_id)",
    "WITH a(p, k) AS (SELECT person_id, count(*) FROM visit_occurrence GROUP BY 1) SELECT k, count(*) FROM a GROUP BY k",
    "SELECT gender_concept_id, count(*) FROM person p JOIN visit_occurrence v ON v.person_id = p.person_id GROUP BY 1",
])
def test_omcp_allows_groups_of_people(sql):
    from omop_etl.omcp_server import validate_omcp_sql

    assert validate_omcp_sql(sql) == sql


def test_omcp_suppresses_counts_not_measures(tmp_path):
    from omop_etl.omcp_server import OmcpToolkit

    path = tmp_path / "c.duckdb"
    with duckdb.connect(str(path)) as con:
        con.execute("CREATE TABLE drug_exposure AS SELECT 3 AS days_supply, 3.0 AS cost FROM range(2)")
    ask = OmcpToolkit(path).safe_aggregate_query
    assert ask("SELECT max(days_supply) AS n_days_supply, avg(cost) AS total_cost, count(*) AS size FROM drug_exposure") == [
        {"n_days_supply": 3, "total_cost": 3.0, "size": "<5"}]
    assert ask("WITH a(d, k) AS (SELECT days_supply, count(*) FROM drug_exposure GROUP BY 1) SELECT k FROM a") == [{"k": "<5"}]
    assert ask("SELECT x FROM (SELECT count(*) FROM drug_exposure) AS t(x)") == [{"x": "<5"}]
    assert list(ask('SELECT "count_star()" FROM (SELECT count(*) FROM drug_exposure)')[0].values()) == ["<5"]


# ---- leakage linter -------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("where, leaks", [
    ("DATEDIFF(day, index_date, m.d) > 0", True),
    ("date_diff('day', c.index_date, d) BETWEEN 1 AND 30", True),
    ("date_diff('day', d, index_date) < 0", True),
    ("date_diff('day', index_date, d) <= 0", False),
    ("date_diff('day', d, c.index_date) BETWEEN 0 AND 365", False),
    ("date_diff('day', index_date, d) >= -30", False),
    ("d - index_date > 0", True),
    ("(d - c.index_date) BETWEEN 1 AND 30", True),
    ("index_date - d < 0", True),
    ("index_date - d BETWEEN 0 AND 365", False),
    ("d - index_date <= 0", False),
    ("d > DATEADD(day, 30, index_date)", True),
    ("d >= DATEADD(day, -30, index_date) AND d <= index_date", False),
    ("d BETWEEN index_date AND discharge_date", True),
    ("d BETWEEN index_date - INTERVAL 30 DAY AND index_date", False),
    ("d >= cohort_end_date", True),
    ("m.d > v.visit_end_date", True),
    ("d >= observation_period_end_date", True),
    ("c.index_date > v.visit_end_date", False),
    ("v.visit_end_date < c.index_date", False),
])
def test_linter_sql_forms(where, leaks):
    from omop_etl.leakage_linter import lint_feature_sql

    assert bool(lint_feature_sql(f"SELECT 1 FROM m WHERE {where}")) is leaks


def test_linter_names_and_open_window():
    from omop_etl.leakage_linter import lint_feature_spec

    rep = lint_feature_spec({"features": ["death_30d", "mort_30d", "death", "creatinine_max"]})
    assert [f.feature for f in rep.findings] == ["death_30d", "mort_30d", "death"]
    assert not lint_feature_spec({"f": {"window_start_days": 1}}).passed
    assert lint_feature_spec({"f": {"window_start_days": -30}}).passed


# ---- site drift -----------------------------------------------------------------------------------------------------

def test_small_empty_and_unshared_columns_are_reported():
    from omop_etl.site_drift import audit_site_missingness_and_prevalence as audit

    peer = pd.DataFrame({"bin": [0, 1] * 50})
    tiny = audit({"a": pd.DataFrame({"bin": [1]}), "b": peer, "c": peer})
    assert tiny.passed and tiny.small_sites == {"a": 1} and "a" in set(tiny.summary["site"])
    assert not audit({"a": pd.DataFrame({"bin": [1] * 5}), "b": peer, "c": peer}, min_n=5).passed

    rep = audit({"a": peer.assign(med=1), "b": peer, "c": peer.iloc[:0]})
    assert {(f.site, f.feature, f.metric) for f in rep.flags} == {("b", "med", "not_captured"), ("c", "*", "no_rows")}


def test_drift_names_the_missing_column():
    from omop_etl.site_drift import compute_covariate_drift

    with pytest.raises(ValueError, match="current data.*'b'"):
        compute_covariate_drift(pd.DataFrame({"a": [1], "b": [1]}), pd.DataFrame({"a": [1]}), columns=["a", "b"])


# ---- MEDS, AIPW, conformal, GRU-D -----------------------------------------------------------------------------------

def test_meds_export_without_events_is_an_error(tmp_path):
    from omop_etl.meds_femr import export_omop_to_meds

    con = duckdb.connect()
    build_schema(con)
    with pytest.raises(ValueError, match="No events"):
        export_omop_to_meds(con, tmp_path / "out")
    con.execute("INSERT INTO condition_occurrence (condition_occurrence_id, person_id, condition_concept_id, condition_start_date, "
                "condition_type_concept_id) VALUES (1, 1, 1, DATE '2020-01-01', 0)")
    with pytest.raises(ValueError, match="subject_ids"):
        export_omop_to_meds(con, tmp_path / "out", subject_ids=[999])
    assert not (tmp_path / "out").exists()
    assert export_omop_to_meds(con, tmp_path / "out").n_events == 1


@pytest.mark.parametrize("treatment", [[1, 2], [0.2, 0.7], [0, np.nan], [1, 1]])
def test_aipw_refuses_a_treatment_that_is_not_0_1(treatment):
    from omop_etl.causal_audit import estimate_ate_aipw

    df = pd.DataFrame({"t": treatment * 10, "y": range(20), "x": range(20)})
    with pytest.raises(ValueError, match="coded 0/1"):
        estimate_ate_aipw(df, treatment_col="t", outcome_col="y", confounder_cols=["x"])


def test_aipw_folds_keep_the_treated_share_and_the_event_share():
    from sklearn.model_selection import StratifiedKFold

    from omop_etl.causal_audit import _fold_strata, estimate_ate_aipw

    rng = np.random.default_rng(0)
    a = np.r_[np.ones(12), np.zeros(288)].astype(int)
    y = np.r_[np.ones(6), np.zeros(6), np.ones(144), np.zeros(144)]
    strata = _fold_strata(a, y, 3)
    for _, va in StratifiedKFold(3, shuffle=True, random_state=1).split(a, strata):
        assert a[va].sum() == 4 and y[va][a[va] == 1].sum() == 2
    # a continuous outcome is cut at its quartiles, and an arm too small for that is stratified as a whole
    strata = _fold_strata(a, rng.normal(size=300), 3)
    assert len(set(strata[a == 0])) == 4 and len(set(strata[a == 1])) < 5
    assert len(set(_fold_strata(np.r_[np.ones(4), np.zeros(96)].astype(int), np.r_[1, np.zeros(99)], 3)[:4])) == 1

    df = pd.DataFrame({"x": rng.normal(size=600)})
    df["t"] = (rng.random(600) < 1 / (1 + np.exp(-df["x"]))).astype(int)
    df["y"] = 2.0 * df["t"] + df["x"] + rng.normal(size=600)
    res = estimate_ate_aipw(df, treatment_col="t", outcome_col="y", confounder_cols=["x"])
    assert res.ate == pytest.approx(2.0, abs=0.3)


def test_aipw_and_slices_check_their_sizes():
    from omop_etl.causal_audit import discover_error_slices, estimate_ate_aipw

    df = pd.DataFrame({"t": [0, 1], "y": [0, 1], "x": [0, 1]})
    with pytest.raises(ValueError, match="at least 2"):
        estimate_ate_aipw(df, treatment_col="t", outcome_col="y", confounder_cols=["x"])
    with pytest.raises(ValueError, match="same length"):
        discover_error_slices(df, np.array([0]), np.array([0.5]), slice_cols=["x"])


def test_conformal_refuses_a_missing_probability():
    from omop_etl.conformal import MondrianConformalClassifier

    y = np.array([0, 1] * 25)
    p = np.where(y == 1, 0.8, 0.2)
    with pytest.raises(ValueError, match="1 of 50"):
        MondrianConformalClassifier().fit(np.r_[np.nan, p[1:]], y)
    with pytest.raises(ValueError, match="missing or infinite"):
        MondrianConformalClassifier().fit(p, y).predict_sets(np.array([np.nan, 0.5]))


def test_grud_does_not_look_at_test_measurements():
    pytest.importorskip("torch")
    from omop_etl.deep_models import make_mlp_fit_predict

    rng = np.random.default_rng(0)
    x = np.hstack([rng.normal(size=(60, 2)), np.arange(60)[:, None]])
    y = np.array([0, 1] * 30)
    obs = rng.normal(size=(60, 4, 2)).astype("float32")
    mask = (rng.random(obs.shape) < 0.6).astype("float32")
    shifted = obs.copy()
    shifted[55:] += 100  # only stays 55 to 59 change, and stays 50 to 54 are scored
    preds = [make_mlp_fit_predict(arch="grud", obs=o, obs_mask=mask, epochs=2, random_state=1)(x[:50], y[:50], x[50:55])
             for o in (obs, shifted)]
    np.testing.assert_allclose(preds[0], preds[1])


# ---- PatientGenerator -----------------------------------------------------------------------------------------------

def test_patient_generator_is_all_or_nothing(tmp_path):
    from omop_etl.patient_generator import generate_patient_generator_fixture, load_patient_generator

    src, db = generate_patient_generator_fixture(tmp_path / "pg", n_persons=5, file_format="csv"), tmp_path / "cdm.duckdb"

    def n_person():
        with duckdb.connect(str(db), read_only=True) as con:
            return con.execute("SELECT count(*) FROM person").fetchall()[0][0]

    load_patient_generator(src, db)
    with pytest.raises(ValueError, match="already in"):
        load_patient_generator(src, db, overwrite=False)
    assert n_person() == 5

    visits = (src / "visit_occurrence.csv").read_text(encoding="utf-8")
    (src / "visit_occurrence.csv").write_text(visits + '"broken\n', encoding="utf-8")
    with pytest.raises(Exception):
        load_patient_generator(src, db)
    (src / "visit_occurrence.csv").write_text(visits + visits.splitlines()[1] + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="repeated visit_occurrence_id"):
        load_patient_generator(src, db)
    (src / "visit_occurrence.csv").write_text(visits.replace("9201", "abc"), encoding="utf-8")
    with pytest.raises(duckdb.Error):  # fails inside the load: the earlier database is kept, no partial file is left
        load_patient_generator(src, db)
    assert n_person() == 5 and sorted(p.name for p in tmp_path.iterdir()) == ["cdm.duckdb", "pg"]
    with pytest.raises(FileNotFoundError, match="No table file"):
        load_patient_generator(tmp_path, tmp_path / "new.duckdb")


# ---- Flower ---------------------------------------------------------------------------------------------------------

def _fake_flwr(rounds_run):
    """The part of Flower the simulation backend uses, in process: the real one needs Ray."""
    class FedAvg:
        def __init__(self, **kw):
            pass

        def aggregate_fit(self, server_round, results, failures):
            n = sum(r.num_examples for _, r in results)
            return [sum(r.parameters[i] * (r.num_examples / n) for _, r in results) for i in range(len(results[0][1].parameters))], {}

        def aggregate_evaluate(self, server_round, results, failures):
            return 0.5, {}

    class NumPyClient:
        def to_client(self):
            return self

    def start_simulation(*, client_fn, num_clients, config, strategy):
        clients = [client_fn(str(i)) for i in range(num_clients)]
        params = clients[0].get_parameters({})
        for r in range(1, rounds_run + 1):
            fits = [c.fit(params, {}) for c in clients]
            res = [(None, types.SimpleNamespace(parameters=w, num_examples=n)) for w, n, _ in fits]
            params, _ = strategy.aggregate_fit(r, res, [])
            strategy.aggregate_evaluate(r, res, [])

    return types.SimpleNamespace(
        client=types.SimpleNamespace(NumPyClient=NumPyClient), simulation=types.SimpleNamespace(start_simulation=start_simulation),
        common=types.SimpleNamespace(parameters_to_ndarrays=lambda p: p),
        server=types.SimpleNamespace(strategy=types.SimpleNamespace(FedAvg=FedAvg), ServerConfig=lambda num_rounds: num_rounds))


def test_flower_backend_returns_the_trained_weights(monkeypatch):
    torch = pytest.importorskip("torch")
    from omop_etl import flower_federation as ff

    x = np.random.default_rng(0).normal(size=(40, 3)).astype("float32")
    y = (x[:, 0] > 0).astype("float32")
    start = {}

    def factory():
        torch.manual_seed(0)
        net = torch.nn.Linear(3, 1)
        start["w"] = ff.get_model_parameters(net)
        return net

    monkeypatch.setattr(ff, "_has_flwr_simulation", lambda: True)
    monkeypatch.setattr(ff, "_flwr", lambda: _fake_flwr(2))
    res = ff.run_flower_simulation({"a": (x, y, x, y), "b": (x, y, x, y)}, factory, num_rounds=2, lr=0.05, backend="flower")
    assert res.backend == "flower" and len(res.history) == 2
    assert not np.allclose(res.global_weights[0], start["w"][0])

    monkeypatch.setattr(ff, "_flwr", lambda: _fake_flwr(0))
    with pytest.raises(RuntimeError, match="without aggregating"):
        ff.run_flower_simulation({"a": (x, y, x, y)}, factory, num_rounds=2, backend="flower")
