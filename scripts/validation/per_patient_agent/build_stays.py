#!/usr/bin/env python3
"""Per-patient agent test, step 2 (where the study frame is): draws the stays and writes each one as text. Fits nothing.

Stays admitted before the cut-off ("dev") choose the prompt and the calibration; later ones ("held") judge. Each set has as many readmitted
as other stays, drawn at random; ``truth.parquet`` holds the outcomes and the weights that restore the real rate. ``--part 2`` draws
the following held-out stays of the same random order, so the parts never overlap.

A case holds only model inputs (the columns of ``prepare_model_matrix``, so no id, date, site or outcome) and the daily events up to
discharge. DRG and MDC codes, race and ethnicity are left out. Both output folders are patient-level: keep them private. Only totals are printed.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "python"))
LEAVE_OUT = re.compile(r"^(mdc|drg)_|race|ethnic|hispanic", re.I)
SKIP = re.compile(r"(?<!principal_dx)_missing$|^proc_any$")  # an indicator that a value is missing: the case says "not recorded" or nothing
ADMIT_SOURCE = {"AF": "adult foster home", "AL": "assisted living", "AV": "ambulatory visit", "ED": "emergency department", "HH": "home health",
                "HO": "home", "HS": "hospice", "IP": "other hospital (inpatient)", "NH": "nursing home", "RH": "rehabilitation facility",
                "RS": "residential facility", "SN": "skilled nursing facility", "OTHER": "other"}
KEYS = ["site_anon", "visit_occurrence_id"]
PART1 = 300
KINDS = (("lab:H", "high"), ("lab:L", "low"), ("lab:N", "in range"), ("labtrend:up", "rising"), ("labtrend:down", "falling"),
         ("drug", "drugs started"), ("procedure", "procedures"))


def short(name: str) -> str:
    """A lab's concept name without property, specimen and method."""
    return re.sub(r"\s*\[[^\]]*\]|\s+in (Serum|Plasma|Blood|Venous|Arterial|Capillary|Body|Red)\b.*| by .*", "", name).strip() or name


def day_lines(tokens: np.ndarray, vocab: list[str], names: dict[str, str]) -> tuple[list[str], int, int]:
    """One line per day with events; also how many events there were and how many had no name."""
    out, n, unnamed = [], 0, 0
    for d, row in enumerate(tokens):
        got: dict[str, list[str]] = {}
        for t in row:
            m = re.match(r"(\d+) - (.+)$", vocab[int(t)])
            if not m:  # padding and other special entries
                continue
            n += 1
            name = names.get(m.group(1))
            if name is None:
                unnamed += 1
                name = "(name not available)"
            kind = m.group(2)
            got.setdefault(kind, []).append(short(name) if kind.startswith("lab") else name)
        if got:
            out.append(f"Day {d + 1}: " + "; ".join(f"{label}: {', '.join(dict.fromkeys(got[k]))}" for k, label in KINDS if k in got))
    return out, n, unnamed


class CaseWriter:
    """Turns rows of the study frame into text."""

    def __init__(self, df, X, tokens, vocab, names, groups):
        from omop_etl.manuscript_tables import feature_label

        self.tokens, self.vocab, self.names = tokens, vocab, names["concepts"]
        # text columns of the frame keep their own value; their one-hot columns in X would hide the reference level
        self.text = {c: df[c].reset_index(drop=True) for c in df.columns if df[c].dtype.kind not in "biufMm" and not LEAVE_OUT.search(c)
                     and c not in X.columns and any(str(x).startswith(c + "_") for x in X.columns)}
        num = [c for c in X.columns if not LEAVE_OUT.search(c) and not SKIP.search(c) and not any(c.startswith(t + "_") for t in self.text)]
        self.X = X
        self.binary = [c for c in num if set(X[c].dropna().unique()) <= {0.0, 1.0}]
        self.number = [c for c in num if c not in set(self.binary)]
        self.binary = [c for c in self.binary if c not in ("female", "male", "sex_unknown")]
        self.label = {}
        for c in num:
            if c.startswith("proc_grp_"):
                self.label[c] = groups.get(c[9:], "procedure group without a name")
            elif c.startswith("admit_src_"):
                self.label[c] = "Admitted from: " + ADMIT_SOURCE.get(c[10:].upper(), c[10:])
            elif c.startswith("spec_"):
                self.label[c] = "Provider specialty: " + names["specialties"].get(c[5:], c[5:])
            elif c.startswith("payer_"):
                self.label[c] = "Payer: " + c[6:].replace("_", " ")
            else:
                self.label[c] = feature_label(c)
        self.events = self.unnamed = 0

    def __call__(self, i: int) -> str:
        r = self.X.iloc[i]
        sex = "female" if r.get("female") == 1 else "unknown" if r.get("sex_unknown") == 1 else "male" if "female" in r else "not recorded"
        lines = [f"Sex: {sex}"]
        lines += [f"{self._title(c)}: {v.iloc[i]}" for c, v in self.text.items() if pd.notna(v.iloc[i])]
        missing = []
        for c in self.number:
            if pd.isna(r[c]):
                missing.append(self.label[c])
            else:
                v = min(float(r[c]), 90.0) if c in ("age_at_index", "age") else float(r[c])
                lines.append(f"{self.label[c]}: {v:.1f}".removesuffix(".0"))
        flags = [c for c in self.binary if r[c] == 1]
        lines.append("Recorded: " + (", ".join(self.label[c] for c in flags if not c.startswith("proc_grp_")) or "nothing from the study's list"))
        proc = [self.label[c] for c in flags if c.startswith("proc_grp_")]
        if proc:
            lines.append("Procedure and test groups during the stay: " + ", ".join(proc))
        if missing:
            lines.append("Not measured or not recorded: " + ", ".join(missing))
        days, n, u = day_lines(self.tokens[i], self.vocab, self.names)
        self.events, self.unnamed = self.events + n, self.unnamed + u
        return "\n".join(lines + [f"Events by day (at most the first {self.tokens.shape[1]} days and {self.tokens.shape[2]} events a day):"] + (days or ["none recorded"]))

    @staticmethod
    def _title(c):
        return c.replace("_", " ").capitalize()


def draw(rows: np.ndarray, y: np.ndarray, n: int, skip: int, rng: np.random.Generator) -> dict[int, np.ndarray]:
    """``n`` rows of each outcome after the first ``skip`` of a fixed random order."""
    out = {}
    for k in (1, 0):
        order = rng.permutation(rows[y[rows] == k])
        out[k] = order[skip:skip + n]
        if not len(out[k]):
            raise SystemExit("no stays left to draw. Nothing was written.")
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--private-dir", required=True)
    ap.add_argument("--run-json", required=True)
    ap.add_argument("--extra-features", nargs="+", required=True)
    ap.add_argument("--procedure-groups", required=True, type=Path, help="procedure_groups.json, for the names of the groups")
    ap.add_argument("--tokens", required=True, type=Path)
    ap.add_argument("--names", required=True, type=Path, help="names.json of export_names.py")
    ap.add_argument("--scores-dir", required=True, type=Path, help="folder with xgboost_ and mean_of_heldout_scores.parquet")
    ap.add_argument("--cutoff", default="2021-08-01")
    ap.add_argument("--part", type=int, choices=(1, 2), default=1)
    ap.add_argument("--per-class", type=int, default=None, help="stays per outcome (default 300 in part 1, 1,700 in part 2)")
    ap.add_argument("--seed", type=int, default=20261228)
    ap.add_argument("--expect", type=float, nargs=2, default=(0.713, 0.722), metavar=("CHAMPION", "XGBOOST"), help="held-out AUROCs the stored risks must give")
    ap.add_argument("--cases", required=True, type=Path, help="folder the agent reads")
    ap.add_argument("--truth", required=True, type=Path, help="folder with the outcomes; the agent's container must not see it")
    a = ap.parse_args(argv)
    from sklearn.metrics import roc_auc_score

    from omop_etl.challenger import load_study_frame, temporal_split_rows
    from omop_etl.intra_stay import align_stay_tokens, load_stay_tokens
    from omop_etl.study_report import prepare_model_matrix

    if a.cases.resolve() == a.truth.resolve():
        ap.error("--cases and --truth must be two folders")
    df = load_study_frame(a.private_dir, a.run_json, extra_features=a.extra_features).reset_index(drop=True)
    X, y = prepare_model_matrix(df)
    y = y.to_numpy()
    tr, te = temporal_split_rows(df, a.cutoff)
    # stored risks, in the frame's row order
    key = pd.MultiIndex.from_frame(df.iloc[te][KEYS].astype({"site_anon": str, "visit_occurrence_id": "int64"}))
    ref = {}
    for name in ("xgboost", "mean_of"):
        s = pd.read_parquet(a.scores_dir / f"{name}_heldout_scores.parquet")
        pos = pd.MultiIndex.from_frame(s[KEYS].astype({"site_anon": str, "visit_occurrence_id": "int64"})).get_indexer(key)
        if len(s) != len(te) or (pos < 0).any() or not np.array_equal(s["y"].to_numpy()[pos], y[te]):
            raise SystemExit(f"{name}: not the same stays or outcomes as the study frame. Nothing was written.")
        ref[name] = s["p_challenger"].to_numpy()[pos]
        if name == "xgboost":
            ref["champion"] = s["p_champion"].to_numpy()[pos]
    auc = {m: roc_auc_score(y[te], p) for m, p in ref.items()}
    print(f"check: {len(te):,} held-out stays, {100 * y[te].mean():.1f}% readmitted; AUROC " + ", ".join(f"{m} {auc[m]:.3f}" for m in ("champion", "xgboost", "mean_of")))
    if abs(auc["champion"] - a.expect[0]) > 0.002 or abs(auc["xgboost"] - a.expect[1]) > 0.003:
        raise SystemExit(f"expected champion {a.expect[0]} and xgboost {a.expect[1]}. Nothing was written.")
    vocab = json.loads((a.tokens / "intra_stay_vocabulary.json").read_text(encoding="utf-8"))["tokens"]
    tokens, absent = align_stay_tokens(df, load_stay_tokens(a.tokens))
    if tokens.max() >= len(vocab):
        raise SystemExit("the daily events do not belong to this vocabulary. Nothing was written.")
    groups = {str(g["group_id"]): g["name"] for g in json.loads(a.procedure_groups.read_text(encoding="utf-8"))["spec"]["groups"]}
    write = CaseWriter(df, X, tokens, vocab, json.loads(a.names.read_text(encoding="utf-8")), groups)

    n = a.per_class or (PART1 if a.part == 1 else 1700)
    dev_rng, held_rng, id_rng = (np.random.default_rng([a.seed, k]) for k in (1, 2, 10 + a.part))
    sets = {"held": (te, draw(te, y, n, 0 if a.part == 1 else PART1, held_rng))}
    if a.part == 1:
        sets["dev"] = (tr, draw(tr, y, n, 0, dev_rng))
    place = pd.Series(np.arange(len(te)), index=te)
    age_col = next((c for c in ("age_at_index", "age") if c in X), None)
    cases, truth = [], []
    for name, (rows, got) in sets.items():
        for k, idx in got.items():
            for i in idx:
                t = {"set": name, "part": a.part, "y": k, "rate": float(y[rows].mean()), "age": float(X[age_col].iloc[i]) if age_col else np.nan,
                     "female": float(X["female"].iloc[i]) if "female" in X else np.nan}
                t.update({f"p_{m}": float(p[place[i]]) if name == "held" else np.nan for m, p in ref.items()})
                cases.append({"set": name, "text": write(int(i)), "xgboost": round(100 * t["p_xgboost"], 1) if name == "held" else None})
                truth.append(t)
    order = id_rng.permutation(len(cases))  # neither the number nor the place of a case tells its outcome
    a.cases.mkdir(parents=True, exist_ok=True)
    a.truth.mkdir(parents=True, exist_ok=True)
    f, g = a.cases / f"cases_part{a.part}.jsonl", a.truth / f"truth_part{a.part}.parquet"
    if f.exists() or g.exists():
        raise SystemExit("this part was built before. Use new folders, or remove it yourself.")
    ids = [f"p{a.part}-{j:05d}" for j in range(len(order))]
    with open(f, "w", encoding="utf-8") as fh:
        for j, i in zip(ids, order):
            fh.write(json.dumps({"case": j, **cases[i]}) + "\n")
    pd.DataFrame([truth[i] for i in order]).assign(case=ids).to_parquet(g)
    chars = np.array([len(c["text"]) for c in cases])
    print("cases: " + ", ".join(f"{s} {sum(c['set'] == s for c in cases):,}" for s in sets) + ", half of them readmitted")
    print(f"length in characters: median {np.median(chars):.0f}, longest {chars.max()}")
    print(f"daily events without a name: {100 * write.unnamed / max(write.events, 1):.1f}%; stays without an entry in the events table: {100 * absent:.2f}%")
    print(f"inputs shown: {len(write.text)} text, {len(write.number)} numbers, {len(write.binary)} yes/no")
    print("numbers shown as: " + "; ".join(write.label[c] for c in write.number))
    print("yes/no, without procedure groups: " + "; ".join(write.label[c] for c in write.binary if not c.startswith("proc_grp_")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
