"""Tokenize what happens between admission and discharge for every stay of a finished study run (input of deep arm B).

Reads ``features_<site>.parquet`` from the run's private folder and ``omop_<site>.duckdb`` (read-only) from the database folder, and writes
``intra_stay_tokens.npz`` (row-level: keep private) and ``intra_stay_vocabulary.json`` (token list and hash) to ``--out-dir``. Tokens are
daily lab flags and trends, drug starts and procedures, from admission to discharge and never after. Use ``--limit`` for a smoke run.

Example:

    python scripts/extract_intra_stay.py --db-dir derived/omop_duckdb --sites SiteA SiteB SiteC SiteD SiteE \
        --private-dir run_C380_private --out-dir run_C383_private/intra_stay
"""
import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))
from omop_etl import __version__  # noqa: E402
from omop_etl.intra_stay import extract_stay_tokens, save_stay_tokens  # noqa: E402


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--db-dir", required=True, help="folder with omop_<site>.duckdb")
    p.add_argument("--sites", nargs="+", required=True)
    p.add_argument("--private-dir", required=True, help="the run's private folder (features_<site>.parquet)")
    p.add_argument("--out-dir", required=True, help="private output folder")
    p.add_argument("--max-days", type=int, default=14); p.add_argument("--max-tokens-per-day", type=int, default=30)
    p.add_argument("--include", nargs="+", default=["lab", "drug", "procedure"], choices=["lab", "drug", "procedure"])
    p.add_argument("--limit", type=int, help="first N stays of each site only (smoke run)")
    a = p.parse_args(argv)
    t0 = time.time()
    table = extract_stay_tokens(a.db_dir, a.private_dir, a.sites, max_days=a.max_days, max_tokens_per_day=a.max_tokens_per_day,
                                include=a.include, limit=a.limit)
    man = save_stay_tokens(a.out_dir, table)
    t = table["tokens"]
    print(f"omop-duck-db {__version__}; {len(t):,} stays x {t.shape[1]} days x {t.shape[2]} tokens; vocabulary {man['vocab_size']:,} "
          f"(sha256 {man['sha256'][:12]}); {100 * table['n_events_share']:.1f}% of stays have at least one token; "
          f"mean tokens per stay {float((t != 3).sum(axis=(1, 2)).mean()):.1f}; {round(time.time() - t0, 1)} s")
    print(f"tokens (private, row-level): {a.out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
