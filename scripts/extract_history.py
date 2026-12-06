"""Tokenize the prior-visit history of every stay of a finished study run (input of deep arm C, a labelled extra arm).

Reads ``features_<site>.parquet`` from the run's private folder and ``omop_<site>.duckdb`` (read-only) from the database folder, and writes
``history_tokens.npz`` (row-level: keep private) and ``history_vocabulary.json`` to ``--out-dir``. Conditions and drugs of up to
``--max-visits`` prior visits within ``--lookback-days`` before admission (nothing on or after admission). Use ``--limit`` for a smoke run.
"""
import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))
from omop_etl import __version__  # noqa: E402
from omop_etl.history import extract_history_tokens, save_history_tokens  # noqa: E402


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--db-dir", required=True, help="folder with omop_<site>.duckdb")
    p.add_argument("--sites", nargs="+", required=True)
    p.add_argument("--private-dir", required=True, help="the run's private folder (features_<site>.parquet)")
    p.add_argument("--out-dir", required=True, help="private output folder")
    p.add_argument("--lookback-days", type=int, default=365); p.add_argument("--max-visits", type=int, default=25)
    p.add_argument("--max-visit-len", type=int, default=15); p.add_argument("--min-patient-freq", type=int, default=25)
    p.add_argument("--domains", nargs="+", default=["condition", "drug"], choices=["condition", "drug", "procedure"])
    p.add_argument("--limit", type=int, help="first N stays of each site only (smoke run)")
    a = p.parse_args(argv)
    t0 = time.time()
    table = extract_history_tokens(a.db_dir, a.private_dir, a.sites, lookback_days=a.lookback_days, max_visits=a.max_visits,
                                   max_visit_len=a.max_visit_len, min_patient_freq=a.min_patient_freq, domains=a.domains, limit=a.limit)
    man = save_history_tokens(a.out_dir, table)
    t = table["tokens"]
    nvis = (t != 3).any(axis=2).sum(axis=1)
    print(f"omop-duck-db {__version__}; {len(t):,} stays x {t.shape[1]} visits x {t.shape[2]} concepts; vocabulary {man['vocab_size']:,} "
          f"(sha256 {man['sha256'][:12]}); {100 * table['n_with_history']:.1f}% of stays have prior history; "
          f"visits per stay mean {float(nvis.mean()):.1f}, median {float(sorted(nvis)[len(nvis) // 2]):.0f}; "
          f"{100 * float((nvis >= t.shape[1]).mean()):.1f}% fill every visit slot; {round(time.time() - t0, 1)} s")
    print(f"tokens (private, row-level): {a.out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
