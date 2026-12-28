"""The lab and vital values per day of every stay of a finished study run (input of arch grud of run_challenger.py).

Reads ``features_<site>.parquet`` from the run's private folder and ``omop_<site>.duckdb`` (read-only) from the database folder, and writes
``daily_values.npz`` (row-level: keep private) to ``--out-dir``. Values are from admission to discharge and never after. The concepts are those that
most stays admitted before ``--cutoff`` have. Use ``--limit`` for a smoke run.

Example:

    python scripts/extract_daily_values.py --db-dir derived/omop_duckdb --sites SiteA SiteB SiteC SiteD SiteE \
        --private-dir run_C380_private --cutoff 2021-08-01 --out-dir run_C383_private/daily_values
"""
import argparse
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))
from omop_etl import __version__  # noqa: E402
from omop_etl.daily_values import extract_daily_values, save_daily_values  # noqa: E402


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--db-dir", required=True, help="folder with omop_<site>.duckdb")
    p.add_argument("--sites", nargs="+", required=True)
    p.add_argument("--private-dir", required=True, help="the run's private folder (features_<site>.parquet)")
    p.add_argument("--out-dir", required=True, help="private output folder")
    p.add_argument("--cutoff", required=True, help="the run's cutoff: later stays do not take part in the choice of concepts")
    p.add_argument("--max-days", type=int, default=14); p.add_argument("--top-concepts", type=int, default=50)
    p.add_argument("--concept-ids", type=int, nargs="+", help="these measurement concepts instead of the most common ones")
    p.add_argument("--limit", type=int, help="first N stays of each site only (smoke run)")
    a = p.parse_args(argv)
    t0 = time.time()
    table = extract_daily_values(a.db_dir, a.private_dir, a.sites, cutoff=a.cutoff, concept_ids=a.concept_ids, top_concepts=a.top_concepts, max_days=a.max_days,
                                 limit=a.limit)
    save_daily_values(a.out_dir, table)
    v = table["values"]
    print(f"omop-duck-db {__version__}; {len(v):,} stays x {v.shape[1]} days x {v.shape[2]} concepts; "
          f"{100 * (~np.isnan(v)).any(axis=(1, 2)).mean():.1f}% of stays have at least one value; {round(time.time() - t0, 1)} s")
    print(f"daily values (private, row-level): {a.out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
