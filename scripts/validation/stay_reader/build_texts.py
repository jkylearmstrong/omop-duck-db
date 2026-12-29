#!/usr/bin/env python3
"""Stay reader, step 1 (Spark, CPU): splits the stays admitted before the cut-off by date and writes each one as text. Fits nothing.

    Fit    the earliest 85%: fit/fit.jsonl with outcomes, fit/seed_<n>.json with each seed's stays (every readmitted one, three others for each)
    Tune   the next 7.5%:    texts/tune.jsonl, no outcomes
    Check  the last 7.5%:    texts/check.jsonl, no outcomes

``truth/truth.parquet`` holds the outcomes and row numbers of Tune and Check; only gate1.py and compare.py read it. The text is the one of the per-patient
agent test (per_patient_agent/build_stays.py): no id, date, site, race, DRG or MDC. Held-out stays are never written. All folders are
patient-level: keep them private. Only totals are printed.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parents[2] / "python"), str(HERE), str(HERE.parent / "per_patient_agent")]
from reader_common import SEEDS, prompt_hash, sha  # noqa: E402

OTHERS = 3  # stays without readmission for each readmitted one


def split_dates(dates: pd.Series, late: float = 0.15) -> tuple[pd.Timestamp, pd.Timestamp]:
    """First admission date of Tune and of Check. Whole days, so no day is in two groups."""
    a = pd.Timestamp(dates.quantile(1 - late)).normalize()
    b = pd.Timestamp(dates[dates >= a].quantile(0.5)).normalize()
    if not dates.min() < a < b <= dates.max():
        raise SystemExit("the dates leave an empty group. Nothing was written.")
    return a, b


def timing(column: str, extra: set[str]) -> tuple[str, str]:
    """Where an input comes from and when it is known."""
    if column not in extra:
        if re.match(r"(ederri_)?(elix|charlson|dx|cci|n_secondary|principal|sh_)", column) or "diabetes" in column:
            return "study feature, diagnosis", "coded around discharge or later"
        return "study feature", "by discharge"
    if column.startswith("proc_"):
        return "procedure groups of the stay", "by discharge; codes may be entered later"
    return "encounter fields", "admission" if column.startswith(("admit_", "payer_")) else "by discharge"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--private-dir", required=True)
    ap.add_argument("--run-json", required=True)
    ap.add_argument("--extra-features", nargs="+", required=True)
    ap.add_argument("--procedure-groups", required=True, type=Path)
    ap.add_argument("--tokens", required=True, type=Path)
    ap.add_argument("--names", required=True, type=Path)
    ap.add_argument("--cutoff", default="2021-08-01")
    ap.add_argument("--expect", type=int, nargs=2, metavar=("BEFORE", "HELD_OUT"), help="numbers of stays before and after the cut-off; stops if they differ")
    ap.add_argument("--seed", type=int, default=20261229, help="order of the stays in the files")
    ap.add_argument("--out", required=True, type=Path, help="new private folder")
    a = ap.parse_args(argv)
    from build_stays import LEAVE_OUT, CaseWriter

    from omop_etl.challenger import load_study_frame, temporal_split_rows
    from omop_etl.intra_stay import align_stay_tokens, load_stay_tokens
    from omop_etl.study_report import prepare_model_matrix

    if a.out.exists() and any(a.out.iterdir()):
        raise SystemExit("the output folder is not empty. Use a new one.")
    df = load_study_frame(a.private_dir, a.run_json, extra_features=a.extra_features).reset_index(drop=True)
    extra = set(df.attrs.get("extra_columns", []))
    X, y = prepare_model_matrix(df)
    y = y.to_numpy().astype(int)
    tr, te = temporal_split_rows(df, a.cutoff)
    if a.expect and (len(tr), len(te)) != tuple(a.expect):
        raise SystemExit(f"{len(tr):,} stays before the cut-off and {len(te):,} after it, not {a.expect[0]:,} and {a.expect[1]:,}. Nothing was written.")
    if df.duplicated(["site_source", "person_id"]).any():  # each site numbers its own patients: the id alone repeats between sites
        raise SystemExit("a patient has more than one stay, so the groups could share patients. Nothing was written.")
    dates = pd.to_datetime(df["admit_date"]).iloc[tr]
    d_tune, d_check = split_dates(dates)
    v = dates.to_numpy()
    sets = {"fit": tr[v < d_tune], "tune": tr[(v >= d_tune) & (v < d_check)], "check": tr[v >= d_check]}
    vocab = json.loads((a.tokens / "intra_stay_vocabulary.json").read_text(encoding="utf-8"))["tokens"]
    tokens, absent = align_stay_tokens(df, load_stay_tokens(a.tokens))
    if tokens.max() >= len(vocab):
        raise SystemExit("the daily events do not belong to this vocabulary. Nothing was written.")
    groups = {str(g["group_id"]): g["name"] for g in json.loads(a.procedure_groups.read_text(encoding="utf-8"))["spec"]["groups"]}
    write = CaseWriter(df, X, tokens, vocab, json.loads(a.names.read_text(encoding="utf-8")), groups)
    shown = [*write.text, *write.number, *write.binary, *(c for c in ("female", "sex_unknown") if c in X)]
    if any(LEAVE_OUT.search(c) for c in shown):
        raise SystemExit("an input that must be left out would be shown. Nothing was written.")

    rng = np.random.default_rng(a.seed)
    for d in ("fit", "texts", "truth", "share"):
        (a.out / d).mkdir(parents=True, exist_ok=True)
    fit = sets["fit"]
    cases, others = fit[y[fit] == 1], fit[y[fit] == 0]
    if len(others) < OTHERS * len(cases):
        raise SystemExit("too few stays without readmission. Nothing was written.")
    drawn = {s: np.concatenate([cases, np.random.default_rng([a.seed, s]).choice(others, OTHERS * len(cases), replace=False)]) for s in SEEDS}
    used = rng.permutation(np.unique(np.concatenate(list(drawn.values()))))
    name = {int(r): f"f{k:06d}" for k, r in enumerate(used)}
    with open(a.out / "fit" / "fit.jsonl", "w", encoding="utf-8") as fh:
        for r in used:
            fh.write(json.dumps({"stay": name[int(r)], "text": write(int(r)), "y": int(y[r])}) + "\n")
    for s, rows in drawn.items():
        (a.out / "fit" / f"seed_{s}.json").write_text(json.dumps(sorted(name[int(r)] for r in rows)), encoding="utf-8")
    truth = []
    for g in ("tune", "check"):
        with open(a.out / "texts" / f"{g}.jsonl", "w", encoding="utf-8") as fh:
            for k, r in enumerate(rng.permutation(sets[g])):  # neither the number nor the place of a stay tells its outcome or date
                stay = f"{g[0]}{k:06d}"
                fh.write(json.dumps({"stay": stay, "text": write(int(r))}) + "\n")
                truth.append({"stay": stay, "set": g, "row": int(r), "y": int(y[r])})
    pd.DataFrame(truth).to_parquet(a.out / "truth" / "truth.parquet")
    table = pd.DataFrame([(c, *timing(c, extra)) for c in shown] + [("events by day", "daily labs, drugs and procedures", "during the stay")],
                         columns=["input", "source", "known"])
    table.to_csv(a.out / "share" / "inputs.csv", index=False)
    meta = {"cutoff": a.cutoff, "tune_from": str(d_tune.date()), "check_from": str(d_check.date()), "inputs_sha256": sha("\n".join(map(str, table["input"]))),
            "prompt_sha256": prompt_hash(), "n": {g: int(len(r)) for g, r in sets.items()}, "rate": {g: float(y[r].mean()) for g, r in sets.items()}}
    (a.out / "truth" / "meta.json").write_text(json.dumps(meta, indent=1), encoding="utf-8")
    print(f"{len(tr):,} stays before {a.cutoff}; {len(te):,} held-out stays were not written")
    for g, r in sets.items():
        print(f"{g}: {len(r):,} stays, {100 * y[r].mean():.1f}% readmitted")
    print(f"training: {len(drawn[SEEDS[0]]):,} stays per seed, {100 / (1 + OTHERS):.0f}% readmitted; {len(used):,} different stays for {len(SEEDS)} seeds")
    print(f"daily events without a name: {100 * write.unnamed / max(write.events, 1):.1f}%; stays without an entry in the events table: {100 * absent:.2f}%")
    print(f"{len(table)} inputs; by when they are known:\n" + table.groupby(["source", "known"]).size().to_string())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
