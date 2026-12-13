"""Snapshot extract_medication_classes on the test fixtures, for a before/after refactor check. Usage: snap_med.py <repo> <out.pkl>"""
import pickle, sys, tempfile, warnings
from pathlib import Path
REPO = Path(sys.argv[1]); OUT = sys.argv[2]
sys.path.insert(0, str(REPO / "python")); sys.path.insert(0, str(REPO / "tests"))
import duckdb, pandas as pd
import test_v064b_medication_quality as Q
import test_issue106_0350 as I
from omop_etl.medication_classes import extract_medication_classes

def beta():
    gen = Q.mock_med_cdm.__wrapped__()
    return next(gen)

def combo():
    con = duckdb.connect(); I._drug_vocab(con); I._cohort(con)
    con.execute("""CREATE TABLE drug_exposure AS SELECT * FROM (VALUES
        (1, 1, 40000010, DATE '2020-03-01', 0, 'LISINOPRIL HCTZ', 4132161), (2, 2, 40000011, DATE '2020-03-01', 0, 'zestoretic', 4132161),
        (3, 3, 40000012, DATE '2020-03-01', 0, 'old lisinopril', NULL), (4, 4, 1308217, DATE '2020-06-03', 0, 'lisinopril 10', 4132161),
        (5, 1, 974166, DATE '2020-06-05', 32838, 'hctz', 4132161))
        t(drug_exposure_id, person_id, drug_concept_id, drug_exposure_start_date, drug_type_concept_id, drug_source_value, route_concept_id)""")
    return con

B = dict(cohort_table="v_cohort", medication_specs={"bb": {"atc_codes": ["C07AA"], "source_values": ["855332", "313299"]},
                                                   "abx": {"source_values": ["308182"]}, "none": []})
C = dict(cohort_table="coh", medication_specs={"ace": [21600001], "thiazide": {"ancestor_concept_ids": [21600002], "source_values": ["HCTZ"]}},
         person_col="subject_id")
xw = pd.DataFrame({"source_value": ["ZESTORETIC", "LISINOPRIL 10", "X"], "drug_class": ["ace", "ace", "unknown_class"]})
opts = [dict(), dict(strategy="source"), dict(strategy="standard"), dict(window="pre_admission"), dict(window="inpatient"),
        dict(window="discharge"), dict(lookback_days=200, lookahead_days=5), dict(offset_anchor="visit_end_date", lookback_days=10),
        dict(anchor="discharge"), dict(route_concept_ids=[4132161]), dict(drug_type_concept_ids=[38000177, 32838]), dict(by_type=True),
        dict(disaggregate_combinations=True), dict(is_combination=True, by_type=True), dict(exclude_forms=["Ophthalmic"]),
        dict(exclude_forms=["ophthalmic", "902"], apply_exclude_to_source=True), dict(exclude_dose_form_concept_ids=[1347390]),
        dict(exclude_dose_form_concept_ids=[1347390], exclude_forms_source=True), dict(combination_ingredients=False),
        dict(on_unresolved="warn"), dict(on_unresolved="raise"), dict(cohort_definition_id=1), dict(site_col="site"),
        dict(return_audit=True), dict(crosswalk=xw), dict(strategy="bogus"), dict(return_audit=True, strategy="source"),
        dict(on_unresolved="loud"), dict(window="week"), dict(person_col="nope")]
res = {}
for dbname, mk, base in (("beta", beta, B), ("combo", combo, C)):
    for i, o in enumerate(opts):
        con = mk()
        kw = dict(base); kw.update(o)
        if dbname == "combo" and kw.get("cohort_definition_id") is not None:
            kw.pop("cohort_definition_id")
            kw["window"] = "inpatient"
        with warnings.catch_warnings(record=True) as w:
            warnings.simplefilter("always")
            try:
                r = extract_medication_classes(con, **kw)
                if isinstance(r, tuple):
                    out = ("ok", r[0].reset_index(drop=True), dict(r[0].attrs), repr(r[1]))
                else:
                    out = ("ok", r.reset_index(drop=True), dict(r.attrs))
            except Exception as ex:
                out = ("err", type(ex).__name__, str(ex))
        temps = con.execute("SELECT table_name, table_type FROM information_schema.tables WHERE table_name LIKE '\\_med%' ESCAPE '\\' ORDER BY 1").fetchall()
        res[f"{dbname}{i}"] = (out, [(x.category.__name__, str(x.message), Path(x.filename).name) for x in w], temps)
        con.close()
pickle.dump(res, open(OUT, "wb"))
print(len(res), "cases;", sum(1 for v in res.values() if v[0][0] == "err"), "errors;",
      sum(int(v[0][1].select_dtypes("number").to_numpy().sum()) for v in res.values() if v[0][0] == "ok"), "flag sum")
