"""Several sites whose person ids overlap: scores and Table 1 stay within a site, and survival is a real Cox / Fine-Gray fit.

Test register: FD-06 to FD-08, SV-05 to SV-08, CR-07. The survival reference values come from R 4.5 (``survival::coxph``,
``survfit``, ``cmprsk::crr``) on ``fixtures/survival_three_sites.csv``; ``tests/testthat/test-multisite.R`` compares live.
"""

from __future__ import annotations

from pathlib import Path

import duckdb
import numpy as np
import pandas as pd
import pytest

from omop_etl.build_omop_cdm import build_schema
from omop_etl.federated_survival import _blocks, _cox_binary, consortium_survival_meta_analysis
from omop_etl.federation import FederatedConsortium
from omop_etl.risk_scores import calculate_bedside_scores
from omop_etl.table1 import generate_table1

ROWS = pd.read_csv(Path(__file__).parent / "fixtures" / "survival_three_sites.csv")


def _site(path: Path, sodium: float, prior_visits: int, births: tuple[int, ...]) -> str:
    """Persons 1, 2, ... (the same ids at every site), one index stay each, one sodium, some earlier admissions."""
    con = duckdb.connect(str(path))
    build_schema(con)
    for pid, year in enumerate(births, 1):
        con.execute(f"INSERT INTO person (person_id, gender_concept_id, year_of_birth, race_concept_id, ethnicity_concept_id) "
                    f"VALUES ({pid}, {8507 if pid % 2 else 8532}, {year}, 0, 0)")
        for k in range(prior_visits + 1):
            day = "DATE '2023-06-01'" if k == 0 else f"DATE '2023-01-01' + {k * 10}"
            con.execute("INSERT INTO visit_occurrence (visit_occurrence_id, person_id, visit_concept_id, visit_start_date, visit_end_date, "
                        f"visit_type_concept_id) VALUES ({pid * 100 + k}, {pid}, 9201, {day}, {day} + 3, 32817)")
        con.execute("INSERT INTO measurement (measurement_id, person_id, measurement_concept_id, measurement_date, measurement_type_concept_id, "
                    f"value_as_number, measurement_source_value) VALUES ({pid}, {pid}, 3019550, DATE '2023-06-02', 32817, {sodium}, '2951-2')")
    con.execute("INSERT INTO cohort SELECT 1, person_id, visit_start_date, visit_end_date FROM visit_occurrence "
                "WHERE visit_start_date = DATE '2023-06-01'")
    con.close()
    return str(path)


@pytest.fixture()
def sites(tmp_path):
    return {"Site A": _site(tmp_path / "a.duckdb", 140.0, 0, (1950, 1960)),
            "Site B": _site(tmp_path / "b.duckdb", 125.0, 3, (1980, 1990, 2000))}


@pytest.fixture()
def hub(sites):
    fc = FederatedConsortium(sites)
    yield fc
    fc.close()


def test_each_site_scores_as_it_does_alone(sites, hub):
    res = hub.calculate_scores(scores=("lace", "hospital"))
    assert len(res.scores) == 5
    hub.close()  # DuckDB opens a file once per process
    for label, path in sites.items():
        with duckdb.connect(path) as con:
            alone = calculate_bedside_scores(con, scores=("lace", "hospital")).sort_values("person_id")
        got = res.scores[res.scores["site"] == label].sort_values("person_id")
        for c in ("los_days", "lace_score", "hospital_score"):
            assert got[c].tolist() == alone[c].tolist(), (label, c)
    a, b = (res.scores.loc[res.scores["site"] == s, "hospital_score"].unique() for s in ("Site A", "Site B"))
    assert len(a) == len(b) == 1 and b[0] == a[0] + 3  # low sodium (1) and three earlier admissions (2), at Site B only


def test_a_cohort_without_a_site_is_refused_when_ids_repeat(hub):
    hub.execute("CREATE TABLE my_cohort AS SELECT subject_id, cohort_start_date, cohort_end_date FROM v_cohort")
    with pytest.raises(ValueError, match="more than one site"):
        hub.calculate_scores("my_cohort")
    hub.execute("CREATE TABLE labelled AS SELECT *, 'Site Z' AS site FROM my_cohort")
    with pytest.raises(ValueError, match="not sites of this consortium"):
        hub.calculate_scores("labelled")
    hub.execute("CREATE TABLE one_site AS SELECT * FROM v_cohort WHERE site_anon = 'Site B'")
    summary = hub.calculate_scores("one_site").summary().set_index("site")
    assert summary["n_patients"].tolist() == [0, 3, 3] and np.isnan(summary.loc["Site A", "mean_lace_score"])
    hub.execute("CREATE TABLE nobody AS SELECT * FROM v_cohort WHERE false")
    with pytest.raises(ValueError, match="no rows at any site"):
        hub.calculate_scores("nobody")
    # the hub is as it was: its own tables are the default again, and nothing temporary is left
    assert hub.query("SELECT count(*) AS n FROM person")["n"][0] == 5
    assert hub.query("SELECT count(*) AS n FROM information_schema.tables WHERE table_name = '_one_site_cohort'")["n"][0] == 0


def test_table1_counts_stays_and_patients_and_keeps_sites_apart(hub):
    t = hub.generate_table1(stratify_by="site")["table1"].set_index(["Variable", "Category"])
    assert t.loc[("Total Stays", "Count")].tolist()[:3] == ["14 (100.0%)", "2 (14.3%)", "12 (85.7%)"]
    assert t.loc[("Distinct Patients", "Count")].tolist()[:3] == ["5", "2", "3"]  # ids 1 and 2 exist at both sites
    assert {"age", "sex"} <= set(t.index.get_level_values(0))
    assert list(t.columns)[1:3] == ["Site A (N=2)", "Site B (N=12)"]
    t = hub.generate_table1("cohort", domain={"labs": {"sodium": ["2951-2"]}, "conditions": {"ckd": ["N18"]}}, stratify_by="site",
                            compute_smd=False, compute_pvalues=False)["table1"].set_index(["Variable", "Category"])
    assert t.loc[("Total Patients", "Count")].iloc[0] == "5 (100.0%)"
    assert [v.split()[0] for v in t.loc[("sodium", "Mean (SD)")]] == ["131.0", "140.0", "125.0"]
    assert [v.split()[0] for v in t.loc[("age", "Mean (SD)")]][1:] == ["68.0", "33.0"]


def test_central_vocabulary_is_used_inside_a_site(sites, tmp_path):
    p = str(tmp_path / "vocab.duckdb")
    with duckdb.connect(p) as con:
        con.execute("CREATE TABLE concept AS SELECT 1 AS concept_id, 'x' AS concept_name, 'LOINC' AS vocabulary_id, 'c' AS concept_code")
    fc = FederatedConsortium(sites, central_vocabulary=p)
    try:
        assert [fc.query("SELECT count(*) AS n FROM concept")["n"][0] for _ in fc._each_site("cohort")] == [1, 1]
        assert fc.query("SELECT count(*) AS n FROM information_schema.tables WHERE table_catalog = 'temp'")["n"][0] == 0
    finally:
        fc.close()


def test_generate_table1_header_when_patients_repeat():
    once = generate_table1(pd.DataFrame({"subject_id": [1, 2, 3], "x": [1.0, 2.0, 9.0]}), continuous_vars=["x"])["table1"]
    assert once["Variable"].tolist()[0] == "Total Patients" and "Distinct Patients" not in once["Variable"].tolist()
    twice = generate_table1(pd.DataFrame({"subject_id": [1, 1, 3], "x": [1.0, 2.0, 9.0]}), continuous_vars=["x"])["table1"]
    assert twice["Variable"].tolist()[:2] == ["Total Stays", "Distinct Patients"] and twice.iloc[1, 2] == "2"


# --- survival ------------------------------------------------------------------------------------------------------------

def test_rows_give_the_cox_and_fine_gray_models_of_r():
    r = consortium_survival_meta_analysis(ROWS, group_col="group", min_cell_size=1)
    est, fg = r.site_estimates.set_index("site_id"), r.competing_risk_estimates.set_index("site_id")
    np.testing.assert_allclose(est["log_hr"], [0.393263867, 0.6521007928, 0.1726132445], atol=1e-7)
    np.testing.assert_allclose(est["se"], [0.2125696181, 0.2330942733, 0.1858987457], atol=1e-7)
    np.testing.assert_allclose(fg["log_hr"], [0.2532429417, 0.6405076524, 0.1219372872], atol=1e-7)
    np.testing.assert_allclose(fg["se"], [0.2017937165, 0.22378962, 0.1774123322], atol=1e-7)
    np.testing.assert_allclose(est["ph_p"], [0.4936334684, 0.2171308013, 0.5392876415], atol=1e-7)  # survival::cox.zph
    assert not est["ph_violated"].any() and set(est["term"]) == {"group (1 vs 0)"} and set(est["ties"]) == {"efron"}
    assert r.cause_specific_hr == r.pooled_hr != r.fine_gray_hr
    assert r.pooled_hr == pytest.approx(1.4600, abs=1e-4) and r.fine_gray_hr == pytest.approx(1.3708, abs=1e-4)


def test_curves_use_every_site_at_every_time():
    r = consortium_survival_meta_analysis(ROWS, min_cell_size=1)
    last = r.km_table.tail(3)
    assert last["n_risk"].tolist() == [15, 11, 2]
    np.testing.assert_allclose(last["survival_prob"], [0.15251109, 0.13864644, 0.06932322], atol=5.1e-5)
    np.testing.assert_allclose(last["std_err"], [0.02763533, 0.02838873, 0.05103268], atol=5.1e-5)
    cif = r.cif_table.tail(3)
    np.testing.assert_allclose(cif["cif_event_1"], [0.72947299, 0.72947299, 0.76595237], atol=5.1e-5)
    np.testing.assert_allclose(cif["cif_event_2"], [0.18844841, 0.19756826, 0.19756826], atol=5.1e-5)
    # a site's event time that no other site has: the others still count as at risk
    a, b = pd.DataFrame({"time": [1, 5], "event": [1, 1]}), pd.DataFrame({"time": [2, 6], "event": [1, 1]})
    km = consortium_survival_meta_analysis({"A": a, "B": b}, min_cell_size=1).km_table
    assert km["n_risk"].tolist() == [4, 3, 2, 1] and km["survival_prob"].tolist() == [0.75, 0.5, 0.25, 0.0]


def test_small_cells_are_merged_not_masked():
    full = consortium_survival_meta_analysis(ROWS, min_cell_size=1)
    r = consortium_survival_meta_analysis(ROWS)
    assert r.small_cell_suppression and not full.small_cell_suppression
    assert (r.km_table["n_events"] >= 11).all() and r.km_table["n_events"].sum() == full.km_table["n_events"].sum()
    for c in ("n_events", "n_competing"):
        assert all(v == 0 or v >= 11 for t in (r.cif_table, *r.site_cifs.values()) for v in t[c])
    joined = r.km_table.merge(full.km_table, on="time")
    assert len(joined) == len(r.km_table) and (joined["survival_prob_x"] == joined["survival_prob_y"]).all()
    few = consortium_survival_meta_analysis(ROWS[ROWS["site_id"] == "Site A"].head(15))
    assert few.km_table.empty and few.small_cell_suppression and few.site_estimates["n_events"].isna().all()


@pytest.mark.parametrize("events,competing,want", [
    ([3, 9, 2, 12], [0, 0, 0, 0], [0, 0, 1, 1]), ([12, 3], [0, 0], [0, 0]), ([12, 12], [0, 3], [-1, -1]),
    ([4, 5], [0, 0], [-1, -1]), ([12, 12, 0], [0, 11, 2], [0, 1, 1]), ([], [], [])])
def test_blocks(events, competing, want):
    assert _blocks(np.array(events, dtype=int), np.array(competing, dtype=int), 11).tolist() == want


def test_without_a_group_there_is_no_hazard_ratio():
    r = consortium_survival_meta_analysis(ROWS)
    assert np.isnan(r.pooled_hr) and r.cause_specific_hr is None and r.fine_gray_hr is None and not r.km_table.empty


def test_a_site_without_an_estimate_is_named_and_left_out():
    one_sided = pd.DataFrame({"time": [1, 2, 3, 4], "event": [1, 1, 0, 0], "group": [1, 1, 0, 0]})
    assert np.isnan(_cox_binary(np.array([1.0, 2, 3, 4]), np.array([1, 1, 0, 0]), np.array([1.0, 1, 0, 0]))[0])
    sites = {s: g for s, g in ROWS.assign(event=(ROWS["event"] == 1).astype(int)).groupby("site_id")}
    want = consortium_survival_meta_analysis(sites, group_col="group").pooled_hr
    with pytest.warns(UserWarning, match="Site D"):
        got = consortium_survival_meta_analysis({**sites, "Site D": one_sided}, group_col="group")
    assert got.pooled_hr == want and got.site_estimates["log_hr"].isna().sum() == 1


def test_rows_and_summaries_can_be_mixed_and_unusable_input_is_refused():
    a = ROWS[ROWS["site_id"] == "Site A"].assign(event=lambda d: (d["event"] == 1).astype(int))
    b = {"log_hr": 0.3, "se": 0.1, "n_patients": 400, "n_events": 5}
    with pytest.warns(UserWarning, match="not given for Site B"):
        r = consortium_survival_meta_analysis({"Site A": a, "Site B": b}, group_col="group")
    assert r.site_estimates["site_id"].tolist() == ["Site A", "Site B"] and np.isnan(r.site_estimates["n_events"][1])
    for bad, msg in (({"Site B": {"log_hr": 0.3}}, "needs log_hr and se"), ({"A": a.assign(event=7)}, "must hold only"),
                     ({"A": a.assign(group=2)}, "must be 0"), ({"A": a.assign(time=np.nan)}, "missing values")):
        with pytest.raises(ValueError, match=msg):
            consortium_survival_meta_analysis(bad, group_col="group")


FULL = {"log_hr": 0.3, "se": 0.1, "model": "cox", "outcome": "readmission_30d", "term": "treated (1 vs 0)",
        "adjusted_for": "sex, age", "se_type": "model", "ties": "efron"}


def test_unlike_estimates_are_not_pooled():
    r = consortium_survival_meta_analysis({"A": FULL, "B": {**FULL, "adjusted_for": ["age", "sex"], "ph_p": 0.01}})
    assert r.site_estimates["adjusted_for"].tolist() == ["age, sex"] * 2 and r.site_estimates["ph_violated"].tolist() == [None, True]
    for field, other in (("model", "fine_gray"), ("outcome", "death"), ("term", "treated (0 vs 1)"), ("adjusted_for", ""),
                         ("se_type", "robust")):
        with pytest.raises(ValueError, match=f"differ in '{field}'"):
            consortium_survival_meta_analysis({"A": FULL, "B": {**FULL, field: other}})
    with pytest.warns(UserWarning, match="ties differently"):
        consortium_survival_meta_analysis({"A": FULL, "B": {**FULL, "ties": "breslow"}})
    with pytest.warns(UserWarning, match="'se_type' is not given for B"):
        consortium_survival_meta_analysis({"A": FULL, "B": {k: v for k, v in FULL.items() if k != "se_type"}})


def test_ph_check_finds_a_reversing_effect():
    # exposed events come first, then reference events: the hazard ratio changes over time
    t, z = np.arange(1.0, 81.0), np.repeat([1.0, 0.0, 0.0, 1.0], 20)
    assert _cox_binary(t, np.ones(80, dtype=int), z)[2] < 0.001
    assert np.isnan(_cox_binary(np.ones(4), np.ones(4, dtype=int), np.array([1.0, 0, 1, 0]))[2])  # one event time only


def test_site_risk_tables_give_the_curve_of_the_rows():
    grid = np.arange(1, 41)

    def table(d):
        return pd.DataFrame({"time": grid, "n_risk": [(d["time"] >= t).sum() for t in grid],
                             "n_events": [((d["time"] == t) & (d["event"] == 1)).sum() for t in grid],
                             "n_competing": [((d["time"] == t) & (d["event"] == 2)).sum() for t in grid]})

    sent = {s: {"log_hr": 0.1, "se": 0.1, "km": table(g), "cif": table(g)} for s, g in ROWS.groupby("site_id")}
    a, b = consortium_survival_meta_analysis(sent), consortium_survival_meta_analysis(ROWS)
    pd.testing.assert_frame_equal(a.km_table, b.km_table, check_dtype=False)
    pd.testing.assert_frame_equal(a.cif_table, b.cif_table, check_dtype=False)
