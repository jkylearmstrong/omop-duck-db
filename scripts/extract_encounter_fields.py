"""Encounter features (payer, DRG -> MDC, admission / discharge time, admitting source, provider specialty) for every stay of a finished study
run: an opt-in extra-feature table for the deep-model / champion-challenger track (0.47.0). The shallow-models paper never uses it.

Reads ``features_<site>.parquet`` from the run's private folder and ``omop_<site>.duckdb`` from the database folder (attached read-only: the
stays' rows are copied into memory and any backfill is done there, so the site database is never changed). Sites whose databases were
built before these fields were loaded need their raw PCORnet files: ``--encounter SITE=PATH`` (repeatable; a glob is expanded and, with
several files for one site, the one that matches the most stays is used; every candidate is read in full, so pass one file per site
when the version is known, or ``--match-enough``) and ``--provider SITE=PATH`` for the specialty. Writes
``encounter_fields.parquet`` (row-level: keep private) and ``encounter_fields.json`` (categories and pooled shares) to ``--out-dir``.
Use the folder with ``run_challenger.py --extra-features`` or ``export_challenger.py --extra-features``. ``--limit`` for a smoke run.

Example:

    python scripts/extract_encounter_fields.py --db-dir derived/omop_duckdb --sites SiteA SiteB --private-dir run_C380_private \
        --encounter "SiteA=raw/SiteA/*ENCOUNTER*.csv" --provider SiteA=raw/SiteA/PROVIDER.csv --out-dir run_E10_private/encounter_fields
"""
import argparse
import glob
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))
from omop_etl import __version__  # noqa: E402
from omop_etl.encounter_fields import extract_site_encounter_fields, save_encounter_fields  # noqa: E402


def _pairs(specs, p, *, many: bool):
    out: dict = {}
    for spec in specs or []:
        if "=" not in spec:
            p.error(f"expected SITE=PATH, got {spec!r}")
        site, path = spec.split("=", 1)
        files = sorted(glob.glob(path)) or [path]
        if many:
            out.setdefault(site, []).extend(files)
        else:
            out[site] = files[0]
    return out


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--db-dir", required=True, help="folder with omop_<site>.duckdb (opened read-only)")
    p.add_argument("--sites", nargs="+", required=True)
    p.add_argument("--private-dir", required=True, help="the run's private folder (features_<site>.parquet)")
    p.add_argument("--out-dir", required=True, help="private output folder")
    p.add_argument("--encounter", action="append", metavar="SITE=PATH", help="raw PCORnet ENCOUNTER file(s) of a site (glob allowed; repeatable)")
    p.add_argument("--provider", action="append", metavar="SITE=PATH", help="raw PCORnet PROVIDER file of a site")
    p.add_argument("--min-share", type=float, default=0.01, help="keep a category with at least this share of the pooled stays")
    p.add_argument("--vocabulary-db", default="auto", help="central vocabulary DuckDB ('auto': central_vocabulary.duckdb next to the site files)")
    p.add_argument("--limit", type=int, help="first N stays of each site only (smoke run)")
    p.add_argument("--match-enough", type=float, help="stop trying a site's raw versions at the first that matches this share of stays (e.g. 0.99)")
    a = p.parse_args(argv)
    t0 = time.time()
    res = extract_site_encounter_fields(a.db_dir, a.private_dir, a.sites, encounter=_pairs(a.encounter, p, many=True),
                                        provider=_pairs(a.provider, p, many=False), min_share=a.min_share, limit=a.limit,
                                        vocabulary_db=None if a.vocabulary_db == "none" else a.vocabulary_db,
                                        match_enough=a.match_enough, progress=lambda m: print(m, flush=True))
    save_encounter_fields(a.out_dir, res)
    t, s = res["table"], res["summary"]
    print(f"omop-duck-db {__version__}; {len(t):,} stays, {t.shape[1] - 2} feature columns; {round(time.time() - t0, 1)} s")
    print("pooled fill share: " + ", ".join(f"{k} {100 * v:.0f}%" for k, v in s["fill_share"].items()))
    shares = [x["match_share"] for x in s["sites"] if x["match_share"] is not None]
    if shares:
        print(f"raw ENCOUNTER match: {len(shares)} of {len(s['sites'])} sites backfilled; lowest site match {100 * min(shares):.0f}%")
    print("categories kept: " + "; ".join(f"{k} {len(v)}" for k, v in res["categories"].items()))
    print(f"encounter features (private, row-level): {a.out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
