"""Snapshot run_study outputs on the fake-site fixtures of the test suite, for a before/after refactor check.

Usage: python snap_run_study.py <repo> <out.pkl>. The clock is frozen, so timings are 0 and every file is comparable."""
import hashlib, json, pickle, sys, tempfile, time, warnings, zipfile
from pathlib import Path
REPO = Path(sys.argv[1]); OUT = sys.argv[2]
sys.path.insert(0, str(REPO / "python")); sys.path.insert(0, str(REPO / "scripts")); sys.path.insert(0, str(REPO / "tests"))
import pandas as pd
import pytest
time.time = lambda: 1_800_000_000.0

import test_multisite_anonymous as M
import test_data_gaps as G
from omop_etl.study_run import run_study


def norm(x, root):
    if isinstance(x, (str, Path)):
        return str(x).replace(str(root), "<T>")
    if isinstance(x, dict):
        return {norm(k, root): norm(v, root) for k, v in x.items() if k not in ("environment", "software_versions")}
    if isinstance(x, (list, tuple)):
        return [norm(v, root) for v in x]
    return x


def files_of(d, root):
    snap = {}
    if not Path(d).exists():
        return snap
    for p in sorted(Path(d).rglob("*")):
        if p.is_dir():
            continue
        rel = str(p.relative_to(root))
        suf = p.suffix.lower()
        if suf == ".json":
            snap[rel] = norm(json.loads(p.read_text(encoding="utf-8")), root)
            # xlsx / docx embed their creation time, so their hashes (and the run record that quotes a compared workbook's hash)
            # differ between two runs of the same code; their contents are compared cell by cell / as document XML instead
            if isinstance(snap[rel], dict) and isinstance(snap[rel].get("outputs"), dict):
                snap[rel]["outputs"] = {k: ("<hash>" if k.endswith((".xlsx", ".docx", "_run.json")) else v) for k, v in snap[rel]["outputs"].items()}
            if isinstance(snap[rel], dict) and isinstance((snap[rel].get("inputs") or {}).get("compare_to"), dict):
                snap[rel]["inputs"]["compare_to"]["sha256"] = "<hash>"
        elif suf in (".csv", ".qmd", ".bib", ".txt", ".md"):
            snap[rel] = p.read_text(encoding="utf-8").replace(str(root), "<T>")
        elif suf == ".parquet":
            snap[rel] = pd.read_parquet(p)
        elif suf == ".xlsx":
            import openpyxl
            try:
                wb = openpyxl.load_workbook(p)
                snap[rel] = {ws.title: [[c.value for c in row] for row in ws.iter_rows()] for ws in wb.worksheets}
            except Exception as ex:
                snap[rel] = ("unreadable xlsx", type(ex).__name__, hashlib.sha256(p.read_bytes()).hexdigest())
        elif suf == ".docx":
            with zipfile.ZipFile(p) as z:
                snap[rel] = z.read("word/document.xml").decode("utf-8", "replace")
        elif suf == ".png":
            snap[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
        else:
            snap[rel] = ("bytes", p.stat().st_size)
    return snap


def result_of(r, root):
    if not isinstance(r, dict):
        return r
    keep = {}
    for k, v in r.items():
        if k == "data":
            keep[k] = v.reset_index(drop=True)
        elif k == "tables":
            keep[k] = {n: (t.reset_index(drop=True) if isinstance(t, pd.DataFrame) else norm(t, root)) for n, t in v.items()}
        elif k == "comparison":
            keep[k] = None if v is None else [x.reset_index(drop=True) for x in v]
        elif k == "summary":
            keep[k] = repr(norm(v, root))
        else:
            keep[k] = norm(v, root)
    return keep


def call(root, db, out, **kw):
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        try:
            r = ("ok", result_of(run_study(db, out, **kw), root))
        except Exception as ex:
            r = ("err", type(ex).__name__, norm(str(ex), root))
    return r, sorted({(x.category.__name__, norm(str(x.message), root)) for x in w})


res = {}
def case(name, fixture, runs):
    mp = pytest.MonkeyPatch()
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        try:
            db, keys = fixture(root, mp)
            outs = []
            for kw_fn in runs:
                out, kw = kw_fn(root, keys)
                outs.append(call(root, db, out, **kw))
            res[name] = (outs, files_of(root, root))
        finally:
            mp.undo()

ms = lambda k: (lambda root, mp: M._study(root, mp, k))
base = dict(n_bootstraps=3, loso=False, figures=False, profile=None)
case("three_sites_random_labels_loso_figures_doc", ms(3), [
    lambda r, k: (r / "o", dict(sites=k, site_labels="random", label_seed=3, labels_out=r / "labels.json", n_bootstraps=3, loso=True,
                                figures=True, profile=None, document_formats=["docx"], site_names=M.NAMES[:3]))])
case("reuse_and_compare", ms(2), [
    lambda r, k: (r / "o", dict(sites=k, document=False, **base)),
    lambda r, k: (r / "o", dict(sites=k, document=False, reuse_features=True, private_dir=r / "o_private", **base)),
    lambda r, k: (r / "o2", dict(sites=k, document=False, compare_to=r / "o" / "Study_Manuscript_Tables.xlsx", **base))])
case("unlabelled_site", ms(3), [lambda r, k: (r / "o", dict(sites=k, site_labels={k[0]: "Site A"}, document=False, **base))])
case("privacy_hit", ms(2), [lambda r, k: (r / "o", dict(sites=k, document_title=f"{M.NAMES[0]} study", document_formats=["docx"],
                                                         site_names=M.NAMES[:2], **base))])
case("benchmark_private_dir", ms(2), [lambda r, k: (r / "o", dict(sites=k, document=False, save_benchmark=True, private_dir=r / "p", **base))])
case("check_only", ms(2), [lambda r, k: (r / "o", dict(sites=k, check_only=True, **base))])
case("private_is_out", ms(2), [lambda r, k: (r / "o", dict(sites=k, private_dir=r / "o", document=False, **base))])
case("bad_allow_name", ms(2), [lambda r, k: (r / "o", dict(sites=k, allow_data_gaps=["nope"], document=False, **base))])
case("op_cap_too_early", ms(2), [lambda r, k: (r / "o", dict(sites=k, observation_period_cap="2022-09-30", document=False, **base))])
case("legacy_preset", ms(2), [lambda r, k: (r / "o", dict(sites=k, preset="delivered_2026_11_11", document=False, **base))])
case("pinned_stray_site", ms(2), [lambda r, k: (r / "o", dict(sites=k, document=False, pinned_stays=pd.DataFrame(
    {"site_source": ["elsewhere"], "visit_occurrence_id": [1]}), **base))])
gs = lambda **a: (lambda root, mp: G._gapped_study(root, mp, **a))
case("gap_fails", gs(sdoh_missing_at=1), [lambda r, k: (r / "o", dict(sites=k, document=False, **base)),
                                          lambda r, k: (r / "o2", dict(sites=k, document=False, allow_data_gaps=["sdoh"], run_args={"sites": k}, **base))])
case("gap_check_only", gs(sdoh_missing_at=1), [lambda r, k: (r / "o", dict(sites=k, check_only=True, **base))])
case("gap_clean_reuse", gs(), [lambda r, k: (r / "o", dict(sites=k, document=False, **base)),
                               lambda r, k: (r / "o", dict(sites=k, document=False, reuse_features=True, private_dir=r / "o_private", **base))])

def old_layout(r, k):
    import shutil
    for f in list((r / "o_private").glob("features_*")) + list((r / "o_private").glob("attrition_*")):
        if not f.name.endswith(".meta.json"):
            shutil.move(str(f), r / "o" / f.name)
    return r / "o", dict(sites=k, document=False, reuse_features=True, private_dir=r / "o_private", **base)
case("old_layout_reuse", ms(2), [lambda r, k: (r / "o", dict(sites=k, document=False, **base)), old_layout])
case("stale_settings_reuse", ms(2), [lambda r, k: (r / "o", dict(sites=k, document=False, **base)),
     lambda r, k: (r / "o", dict(sites=k, document=False, reuse_features=True, private_dir=r / "o_private", start="2016-01-01", **base))])
case("sensitivity", ms(2), [lambda r, k: (r / "o", dict(sites=k, document=False, sensitivity=True, sensitivity_seeds=(1, 2), **base)),
     lambda r, k: (r / "o", dict(sites=k, document=False, sensitivity=True, sensitivity_seeds=(1, 2), reuse_features=True, private_dir=r / "o_private", **base))])
case("sensitivity_reuse_missing", ms(2), [lambda r, k: (r / "o", dict(sites=k, document=False, **base)),
     lambda r, k: (r / "o", dict(sites=k, document=False, sensitivity=True, reuse_features=True, private_dir=r / "o_private", **base))])
case("op_cap_ok_known_gaps", gs(sdoh_missing_at=1), [lambda r, k: (r / "o", dict(sites=k, document=False, observation_period_cap="2023-06-30",
     known_source_gaps={"sdoh": "confirmed extract gap"}, **base))])
case("export_champion_no_xgb", ms(2), [lambda r, k: (r / "o", dict(sites=k, document=False, export_champion=True, **base))])
pickle.dump(res, open(OUT, "wb"))
for k, v in res.items():
    print(k, [o[0][0] for o in v[0]], len(v[1]), "files")
