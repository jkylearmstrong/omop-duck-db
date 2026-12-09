"""In-stay procedure groups (counts plus one flag per vocabulary group) for every stay of a finished study run: an opt-in
extra-feature table for the deep-model / champion-challenger track (0.49.0). The shallow-models paper never uses it.

Reads ``features_<site>.parquet`` from the run's private folder and ``omop_<site>.duckdb`` (attached read-only; nothing is written to
it). Groups come from the vocabulary hierarchy and are chosen on the stays admitted before ``--cutoff`` (the temporal hold-out's
cut-off), so held-out stays never choose a group. Writes ``procedure_groups.parquet`` (row-level: keep private) and
``procedure_groups.json`` (groups, settings, pooled shares) to ``--out-dir``. Use the folder with
``run_challenger.py --extra-features`` (several folders allowed, e.g. with the encounter fields). ``--limit`` for a smoke run.

Example:

    python scripts/extract_procedure_groups.py --db-dir derived/omop_duckdb --sites SiteA SiteB --private-dir run_C380_private \\
        --cutoff 2021-08-01 --out-dir run_E23_private/procedure_groups
"""
import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))
from omop_etl import __version__  # noqa: E402
from omop_etl.procedure_groups import PROCEDURE_CLASSES, extract_site_procedure_groups, save_procedure_groups  # noqa: E402


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--db-dir", required=True, help="folder with omop_<site>.duckdb (opened read-only)")
    p.add_argument("--sites", nargs="+", required=True)
    p.add_argument("--private-dir", required=True, help="the run's private folder (features_<site>.parquet)")
    p.add_argument("--cutoff", required=True, help="groups are chosen on stays admitted before this date (YYYY-MM-DD)")
    p.add_argument("--out-dir", required=True, help="private output folder")
    p.add_argument("--classes", nargs="+", default=list(PROCEDURE_CLASSES), choices=PROCEDURE_CLASSES)
    p.add_argument("--min-share", type=float, default=0.01); p.add_argument("--max-share", type=float, default=0.60)
    p.add_argument("--max-jaccard", type=float, default=0.95, help="drop a group whose stays overlap a kept group's this much")
    p.add_argument("--vocabulary-db", default="auto", help="central vocabulary DuckDB ('auto': central_vocabulary.duckdb next to the site files)")
    p.add_argument("--limit", type=int, help="first N stays of each site only (smoke run)")
    a = p.parse_args(argv)
    t0 = time.time()
    res = extract_site_procedure_groups(a.db_dir, a.private_dir, a.sites, cutoff=a.cutoff, classes=a.classes, min_share=a.min_share,
                                        max_share=a.max_share, max_jaccard=a.max_jaccard, limit=a.limit,
                                        vocabulary_db=None if a.vocabulary_db == "none" else a.vocabulary_db,
                                        progress=lambda m: print(m, flush=True))
    save_procedure_groups(a.out_dir, res)
    s = res["summary"]
    print(f"omop-duck-db {__version__}; {len(res['table']):,} stays, {s['n_columns']} feature columns; {round(time.time() - t0, 1)} s")
    print(f"stays with any procedure: {100 * s['any_procedure_share']:.0f}%; groups kept: {s['n_groups']}")
    print(f"procedure groups (private, row-level): {a.out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
