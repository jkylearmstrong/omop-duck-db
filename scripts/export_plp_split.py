"""Write a finished run's modelling matrix with the temporal split, for trainers outside the package (0.45.0).

The frame is the one ``scripts/run_challenger.py`` fits on (same rows, same feature hash), with pre-cutoff medians filled in, every
column standardised with pre-cutoff statistics, a 0/1 missing indicator per feature that has missing values, and ``split_index``:
``-1`` for the held-out stays (admitted on or after ``--cutoff``) and a stratified fold ``1..--folds`` for the others, the ``index`` of
PatientLevelPrediction's ``createExistingSplitSettings``. ``scripts/run_deepplp_challenger.R`` reads it, trains OHDSI
DeepPatientLevelPrediction models on the pre-cutoff stays and writes their held-out probabilities, which
``run_challenger.py --external NAME=PATH`` judges against the champion.

Row-level output: ``--out`` must be a private folder. ``split_meta.json`` beside it is aggregate (column map, feature hash, cutoff).

    python scripts/export_plp_split.py --private-dir run_C380_private --run-json run_C380/Study_run.json \
        --benchmark run_C380_private/benchmark/Study_benchmark_manifest.json --cutoff 2021-08-01 --out run_D04_private/plp_split
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--private-dir", required=True); p.add_argument("--run-json", required=True)
    p.add_argument("--benchmark", help="Study_benchmark_manifest.json: refuse a frame whose feature hash or size differs")
    p.add_argument("--cutoff", default="2021-08-01"); p.add_argument("--folds", type=int, default=3)
    p.add_argument("--random-state", type=int, default=42)
    p.add_argument("--out", required=True, help="private folder for split.parquet and split_meta.json")
    a = p.parse_args(argv)

    from omop_etl.challenger import ChallengerError, export_split_frame, load_study_frame

    df = load_study_frame(a.private_dir, a.run_json)
    frame, meta = export_split_frame(df, a.cutoff, n_folds=a.folds, random_state=a.random_state)
    if a.benchmark:
        bm = json.loads(Path(a.benchmark).read_text(encoding="utf-8"))
        if bm.get("feature_spec_sha256") != meta["feature_spec_sha256"] or (bm.get("n") is not None and int(bm["n"]) != len(frame)):
            raise ChallengerError("the frame is not the benchmark's (feature hash or number of stays).")
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    frame.to_parquet(out / "split.parquet", index=False)
    (out / "split_meta.json").write_text(json.dumps(meta, indent=1), encoding="utf-8")
    n_feat = sum(c.startswith("f") and c[1:5].isdigit() for c in frame.columns)
    print(f"N={len(frame):,}; held out {100 * meta['heldout_share']:.0f}%; {meta['n_features']} features -> {n_feat} columns "
          f"(with missing indicators); feature hash {meta['feature_spec_sha256'][:12]}; written to {out.name}/split.parquet")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
