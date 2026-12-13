"""Snapshot run_dqd results on four databases and many options. Usage: snap_dqd.py <repo> <out.pkl> <bad.sql>"""
import json, pickle, sys, tempfile, warnings
from pathlib import Path
REPO = Path(sys.argv[1]); OUT = sys.argv[2]; BAD = Path(sys.argv[3]).read_text()
sys.path.insert(0, str(REPO / "python")); sys.path.insert(0, str(REPO / "tests"))
import duckdb
from omop_etl.build_omop_cdm import build_schema
from omop_etl.dqd import run_dqd
import test_define_study_cohort as T

def db(kind):
    con = duckdb.connect(":memory:")
    if kind == "nothing":
        return con
    build_schema(con)
    if kind == "fixture":
        for t in T.CDM_TABLES:
            con.execute(f"INSERT INTO {t} BY NAME SELECT * FROM read_csv('{(T.CDM_DIR / (t + '.csv')).as_posix()}', header = true)")
    elif kind == "bad":
        con.execute(BAD)
    return con

opts = [dict(), dict(check_levels="field"), dict(check_levels=("TABLE",)), dict(check_levels=["CONCEPT"]), dict(check_levels=["temporal"]),
        dict(check_levels=("TABLE", "BOGUS")), dict(plausible_date_range=("1900-01-01", "2025-12-31")), dict(plausible_date_range=(None, "2019-06-01")),
        dict(date_fail_threshold_pct=30), dict(observation_period_min="1800-01-01"), dict(cdm_version="5.3")]
res = {}
with tempfile.TemporaryDirectory() as t:
    for kind in ("fixture", "bad", "empty", "nothing"):
        con = db(kind)
        for i, o in enumerate(opts + [dict(output_json=Path(t) / kind / "sub" / "dqd.json")]):
            with warnings.catch_warnings(record=True) as w:
                warnings.simplefilter("always")
                try:
                    r = run_dqd(con, **o)
                    r["Metadata"]["execution_timestamp"] = "<ts>"
                    out = ("ok", json.dumps(r, default=str))   # key order included
                except Exception as ex:
                    out = ("err", type(ex).__name__, str(ex))
            if "output_json" in o:
                j = json.loads(Path(o["output_json"]).read_text()); j["Metadata"]["execution_timestamp"] = "<ts>"
                out = out + (json.dumps(j),)
            res[f"{kind}{i}"] = (out, [(x.category.__name__, str(x.message)) for x in w])
pickle.dump(res, open(OUT, "wb"))
print(len(res), "cases;", sum(1 for v in res.values() if v[0][0] == "err"), "errors;",
      sum(json.loads(v[0][1])["Overview"]["count_failed"] for v in res.values() if v[0][0] == "ok"), "failed checks in total")
