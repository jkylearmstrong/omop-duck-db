"""Write the two medication fixtures of snapshot_extract_medication_classes.py to DuckDB files for the R snapshot. Usage: <repo> <out_dir>"""
import sys
from pathlib import Path
REPO = Path(sys.argv[1]); OUT = Path(sys.argv[2]); OUT.mkdir(parents=True, exist_ok=True)
sys.path.insert(0, str(REPO / "python")); sys.path.insert(0, str(REPO / "tests"))
import test_v064b_medication_quality as Q, test_issue106_0350 as I, duckdb
def save(con, name):
    p = OUT / f"{name}.duckdb"
    if p.exists(): p.unlink()
    con.execute(f"ATTACH '{p.as_posix()}' AS f")
    for (t, kind) in con.execute("SELECT table_name, table_type FROM information_schema.tables WHERE table_catalog = current_database() AND table_schema = 'main'").fetchall():
        if kind == "VIEW":
            continue  # views are recreated below, after every table exists
        else:
            con.execute(f'CREATE TABLE f."{t}" AS SELECT * FROM "{t}"')
    for (t, sql) in con.execute("SELECT view_name, sql FROM duckdb_views() WHERE database_name = current_database() AND NOT internal").fetchall():
        con.execute("USE f"); con.execute(sql); con.execute("USE memory")
    con.execute("DETACH f")
con = next(Q.mock_med_cdm.__wrapped__()); save(con, "beta")
con = duckdb.connect(); I._drug_vocab(con); I._cohort(con)
con.execute("""CREATE TABLE drug_exposure AS SELECT * FROM (VALUES
    (1, 1, 40000010, DATE '2020-03-01', 0, 'LISINOPRIL HCTZ', 4132161), (2, 2, 40000011, DATE '2020-03-01', 0, 'zestoretic', 4132161),
    (3, 3, 40000012, DATE '2020-03-01', 0, 'old lisinopril', NULL), (4, 4, 1308217, DATE '2020-06-03', 0, 'lisinopril 10', 4132161),
    (5, 1, 974166, DATE '2020-06-05', 32838, 'hctz', 4132161))
    t(drug_exposure_id, person_id, drug_concept_id, drug_exposure_start_date, drug_type_concept_id, drug_source_value, route_concept_id)""")
save(con, "combo")
print("ok")
