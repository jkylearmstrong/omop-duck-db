"""Snapshot define_study_cohort outputs (df, attrs, warnings, errors, written tables) for a before/after refactor check."""
import sys, pickle, warnings, tempfile, os
from pathlib import Path
REPO = Path(sys.argv[1]); out = sys.argv[2]
sys.path.insert(0, str(REPO / "python")); sys.path.insert(0, str(REPO / "tests"))
import duckdb, pandas as pd
import test_define_study_cohort as T
from omop_etl.cohort import define_study_cohort

con = duckdb.connect(":memory:"); T.load_fixture_cdm(con)
scen = T.read_csv_rows(T.FIXTURES / "study_cohort_define_scenarios.csv")
cases = []
for i, row in enumerate(scen):
    kw = T.define_kwargs(row); kw["attrition"] = True
    cases.append((f"scen{i}", kw))
base = dict(T.RFC_EXAMPLE) if hasattr(T, "RFC_EXAMPLE") else dict(visit_type="inpatient", study_window=("2017-01-01","2020-12-31"), min_age=18, min_los_days=1, washin_days=365, followup_days=30, exclude_in_hospital_death=True, target_outcome="all_cause_readmission_30d")
extra = [
  dict(), dict(materialise=True, outcome_cohort_id=77), dict(materialise="auto"),
  dict(one_per_patient=False), dict(sample_stay_rule="all"), dict(sample_stay_rule="random", random_seed=9),
  dict(sample_stay_rule="earliest"), dict(sample_stay_rule="latest"),
  dict(min_admit_date="2017-01-01", max_admit_date="2019-12-31", study_window=None),
  dict(min_admit_date="2017-01-01", study_window=("2017-01-01", None)),
  dict(merge_episodes_days=0), dict(merge_episodes_days=3),
  dict(still_in_hospital_status="SH"), dict(still_in_hospital_status=["sh", " ", "x"]),
  dict(transfer_discharge_concept_ids=[8717]), dict(transfer_discharge_concept_ids=[]),
  dict(require_diabetes=True), dict(exclude_metformin_only_prediabetes_pcos=True), dict(exclude_metformin_only_prediabetes_pcos="both"),
  dict(age_method="year_difference"), dict(target_outcome="none", followup_days=None, require_verified_followup=False),
  dict(target_outcome="mortality", mortality_type="in_hospital", exclude_in_hospital_death="auto"),
  dict(target_outcome="readmission_or_death"), dict(table_name="snap_tbl", materialise=True),
  dict(cohort_name="X", cohort_description="Y", materialise=True),
  dict(visit_type="inpatient_only"), dict(death_sources="death_table"), dict(followup_evidence=["visit"]),
  # invalid inputs: compare error type + message
  dict(sample_stay_rule="bogus"), dict(min_admit_date="2018-01-01"), dict(max_admit_date="2030-01-01"),
  dict(one_per_patient=False, persist_keys="x.csv"), dict(sampling_rule="nope"), dict(age_method="bad"),
  dict(schema="a;b"), dict(table_name="a.b.c.d"), dict(target_outcome="mortality", mortality_type="in_hospital", exclude_in_hospital_death=True),
  dict(target_outcome="mortality", exclude_in_hospital_death=False), dict(followup_days=None), dict(gap_days=40),
  dict(target_outcome="none", gap_days=2), dict(target_outcome="none", followup_days=None, require_verified_followup=True),
  dict(outcome_cohort_id=1), dict(target_outcome="none", outcome_cohort_id=5), dict(exclude_metformin_only_prediabetes_pcos="zzz"),
  dict(min_los_days=-1), dict(merge_episodes_days=-2),
]
for j, e in enumerate(extra):
    kw = dict(base); kw.update(e); cases.append((f"extra{j}", kw))

res = {}
tmp = tempfile.mkdtemp()
for name, kw in cases:
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        try:
            df = define_study_cohort(con, **kw)
            r = ("ok", df.reset_index(drop=True), {k: (v if not hasattr(v, "to_dict") else v.to_dict()) for k, v in df.attrs.items()})
        except Exception as ex:
            r = ("err", type(ex).__name__, str(ex))
    tabs = {}
    for t in ("cohort", "cohort_definition", "snap_tbl"):
        try: tabs[t] = con.execute(f"SELECT * FROM {t} ORDER BY ALL").df()
        except Exception: pass
    res[name] = (r, [(x.category.__name__, str(x.message), Path(x.filename).name) for x in w], tabs)
# persist_keys round trip
pk = os.path.join(tmp, "keys.csv")
for k in range(2):
    df = define_study_cohort(con, **dict(base, persist_keys=pk, random_state=k))
    res[f"persist{k}"] = (df.reset_index(drop=True), open(pk).read())
pickle.dump(res, open(out, "wb"))
print(len(res), "cases;", sum(1 for v in res.values() if isinstance(v[0], tuple) and v[0][0]=="err"), "errors")
