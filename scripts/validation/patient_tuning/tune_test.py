"""Does tuning a readmission model from its patients' outcomes help? Compared month by month on stays before the cut-off.

    python tune_test.py --private run_X_private --run-json out/Study_run.json --out run_T_private --share share [--device cuda]

Input: the features of every qualifying stay (``features_all_<site>.parquet``), not one stay per patient. Patients with a held-out stay are left
out with all their stays. Patients are split into five groups; a group is judged by models fitted and tuned on the other four. The strength of
each correction is chosen on the six months before the judged year. ``--out`` holds patient rows and stays private; ``--share`` gets totals only.
A finished group is saved, so the same command goes on where it stopped.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tuning_core as core  # noqa: E402

CUTOFF, JUDGE, CHOOSE = "2021-08-01", "2020-08-01", "2020-02-01"  # held-out stays start; judged year starts; months that choose the strengths start
GROUPS, REFIT_EVERY = 5, 3
LAMS, TAUS = (10.0, 100.0, 1000.0, 10000.0), (0.03, 0.1, 0.3, 1.0)
MODELS = {"logistic": "Logistic regression", "xgboost": "XGBoost", "tabm": "TabM (deep)"}
VERSIONS = {"none": "No change", "recal": "Recalibration only", "a": "A: shared model tuned monthly", "b": "B: correction per patient",
            "bnear": "B-near: earlier stays count by similarity", "ab": "A and B together", "refit": "Full refit every 3 months"}
MARGIN, CAL = 0.003, 0.02
DECIDE = ("xgboost", "tabm")


def load(private: Path, run_json: Path) -> tuple[pd.DataFrame, pd.DataFrame]:
    """``(stays, X)``: who, when and the outcome; and the same model inputs as the study, one row per qualifying stay."""
    from omop_etl.study_report import prepare_model_matrix
    from omop_etl.study_run import _canonical_order, apply_lab_decisions, drop_duplicate_predictors

    run = json.loads(run_json.read_text(encoding="utf-8"))
    every = sorted(private.glob("features_all_*.parquet"))
    one = sorted(p for p in private.glob("features_*.parquet") if not p.name.startswith("features_all_"))
    if not every or len(every) != len(one):
        raise SystemExit(f"{len(every)} files with every stay and {len(one)} with the study's stays. Nothing was computed.")
    key = ["site_source", "person_id"]
    study = pd.concat([pd.read_parquet(p, columns=[*key, "admit_date"]) for p in one], ignore_index=True)
    held = study[pd.to_datetime(study["admit_date"]) >= pd.Timestamp(CUTOFF)][key].drop_duplicates()
    d = _canonical_order([pd.read_parquet(p) for p in every])
    if d.duplicated(["site_source", "visit_occurrence_id"]).any():
        raise SystemExit("a stay appears twice. Nothing was computed.")
    for c in ("admit_date", "discharge_date"):
        d[c] = pd.to_datetime(d[c])
    n = len(d)
    d = d[d["admit_date"] < pd.Timestamp(CUTOFF)]
    held_out = pd.MultiIndex.from_frame(d[key]).isin(pd.MultiIndex.from_frame(held))
    d = d[~held_out].reset_index(drop=True)
    if d[["admit_date", "discharge_date"]].isna().any().any():
        raise SystemExit("a stay has no date. Nothing was computed.")
    print(f"{n:,} qualifying stays; {len(d):,} used, after leaving out {len(held):,} held-out patients and every stay from {CUTOFF} on")
    X, y = prepare_model_matrix(apply_lab_decisions(drop_duplicate_predictors(d), dict(run["decisions"])))
    recorded, got = set(run.get("model_features") or []), set(X.columns)
    if recorded:
        # with other stays a rare category can appear or be absent, so a few may differ; an input the study did not have is never used
        extra, gone = sorted(got - recorded), sorted(recorded - got)
        print(f"{len(got & recorded)} of the study's {len(recorded)} inputs" + (f"; missing: {', '.join(gone)}" if gone else "") + (f"; left out: {', '.join(extra)}" if extra else ""))
        if len(extra) > 5 or len(gone) > 5:
            raise SystemExit("the inputs differ too much from the study's. Nothing was computed.")
        X = X.drop(columns=extra)
    bad = [c for c in X if any(t in c.lower() for t in ("readmitted_30d", "admit_date", "discharge_date", "person_id", "visit_occurrence"))]
    if bad:
        raise SystemExit(f"not allowed as an input: {', '.join(bad)}. Nothing was computed.")
    stays = pd.DataFrame({"person": d.groupby(key, sort=False).ngroup().to_numpy(), "admit": d["admit_date"].to_numpy(),
                          "known": (d["discharge_date"].dt.normalize() + pd.Timedelta(days=core.FOLLOW_UP)).to_numpy(), "y": y.to_numpy()})
    return stays, X.astype(float)


def one_group(stays: pd.DataFrame, X: np.ndarray, group: np.ndarray, g: int, kind: str, start: str, end: str, lams, taus, near_taus, *,
              refit: bool, seed: int, **fit_kw) -> pd.DataFrame:
    """Fits on the other groups' stays whose outcome was known at ``start``, then goes month by month to ``end``. One row per judged stay."""
    admit, known, y, person = (stays[c].to_numpy() for c in ("admit", "known", "y", "person"))
    months = pd.date_range(start, end, freq="MS", inclusive="left")
    others = np.flatnonzero(group != g)
    first = np.datetime64(months[0])
    last = np.datetime64(pd.Timestamp(end))
    fit_rows = others[known[others] <= first]
    model = core.fit_model(kind, X[fit_rows], y[fit_rows], seed=seed, **fit_kw)
    own = np.flatnonzero((group == g) & (admit < last))             # the judged group: its stays are never fitted on
    later = others[(known[others] > first) & (known[others] <= last)]  # the other groups' stays, tuned on once their outcome is known
    S_own, S_later = model(X[own]), model(X[later])
    place = np.full(len(y), -1)
    place[own] = np.arange(len(own))
    tuned = {lam: S_own.zero() for lam in lams}
    pool = {k: ([], []) for k in ("none", *lams)}  # risks given before the outcome was used, and the outcomes: what recalibration sees
    before, out, renewed = first, [], model
    for i, month in enumerate(months):
        now, until = np.datetime64(month), np.datetime64(month + pd.offsets.MonthBegin(1))
        rows = np.flatnonzero((known[later] > before) & (known[later] <= now))
        if len(rows):
            batch, yb = S_later.take(rows), y[later[rows]]
            for name in pool:
                pool[name][0].append(batch.risk(None if name == "none" else tuned[name]))
                pool[name][1].append(yb)
            for lam in lams:
                tuned[lam] = core.tune_step(batch, yb, tuned[lam], lam)
        cal = {k: core.fit_recalibration(np.concatenate(p) if p else np.zeros(0), np.concatenate(o) if o else np.zeros(0)) for k, (p, o) in pool.items()}
        if refit and i and i % REFIT_EVERY == 0:
            r = others[known[others] <= now]
            renewed = core.fit_model(kind, X[r], y[r], seed=seed, **fit_kw)
        before = now
        judged = own[(admit[own] >= now) & (admit[own] < until)]
        if not len(judged):
            continue
        J = S_own.take(place[judged])
        which, prior = core.earlier_pairs(person, admit, known, judged)
        P = S_own.take(place[prior])
        base = J.risk()
        rec = {"row": judged, "month": i, "none": base, "recal": core.recalibrate(base, cal["none"]), "n_before": np.bincount(which, minlength=len(judged))}
        zp = core.logit(core.recalibrate(P.risk(), cal["none"]))
        z = core.logit(rec["recal"])
        near = S_own.near(place[judged][which], place[prior])
        for t in taus:
            rec[f"b_{t}"] = core.expit(z + core.patient_shift(which, zp, y[prior], len(judged), t))
        for t in near_taus:
            rec[f"bnear_{t}"] = core.expit(z + core.patient_shift(which, zp, y[prior], len(judged), t, near))
        for lam in lams:
            pa = core.recalibrate(J.risk(tuned[lam]), cal[lam])
            rec[f"a_{lam}"] = pa
            if refit:  # the judged year, with one strength each
                rec["ab"] = core.expit(core.logit(pa) + core.patient_shift(which, core.logit(core.recalibrate(P.risk(tuned[lam]), cal[lam])), y[prior],
                                                                          len(judged), taus[0]))
        if refit:
            rec["refit"] = renewed(X[judged]).risk() if i >= REFIT_EVERY else base
            # one line per patient and model: how far they moved since their last known stay, and which way that stay pulled the model
            latest = np.full(len(judged), -1)
            latest[which] = np.arange(len(which))   # pairs run by the day the outcome became known, so the last one stays
            has = latest >= 0
            for name in ("moved", "risk_change", "pull"):
                rec[name] = np.full(len(judged), np.nan)
            rec["moved"][has] = 1 - near[latest[has]]
            rec["risk_change"][has] = z[has] - zp[latest[has]]
            rec["pull"][has] = y[prior[latest[has]]] - core.expit(zp[latest[has]])
        out.append(pd.DataFrame(rec))
    if not out:
        raise SystemExit("a group has no stay to judge. Stopped.")
    return pd.concat(out, ignore_index=True)


def auroc(y: np.ndarray, order: np.ndarray, new: np.ndarray, w: np.ndarray) -> float:
    """Weighted, ties count half. ``order`` sorts the risks; ``new`` marks where a new value starts in that order."""
    yo, wo = y[order], w[order]
    at = np.cumsum(new) - 1
    pos, neg = np.bincount(at, wo * yo), np.bincount(at, wo * (1 - yo))
    below = np.cumsum(neg) - neg
    return float((pos * (below + neg / 2)).sum() / (pos.sum() * neg.sum()))


def _sorted(p: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    order = np.argsort(p, kind="stable")
    s = p[order]
    return order, np.concatenate([[True], s[1:] != s[:-1]])


def gains(y, person, risks: dict[str, np.ndarray], base: str, n_boot: int, seed: int = 42) -> dict[str, dict]:
    """AUROC of every version and its gain over ``base`` with a 95% interval from drawing patients, not stays."""
    code = pd.factorize(person)[0]
    k = code.max() + 1
    s = {v: _sorted(p) for v, p in risks.items()}
    rng = np.random.default_rng(seed)
    draws = {v: [] for v in risks}
    for _ in range(n_boot):
        w = np.bincount(rng.integers(0, k, k), minlength=k)[code].astype(float)
        for v in risks:
            draws[v].append(auroc(y, *s[v], w))
    ones, once = np.ones(len(y)), 1 / np.bincount(code)[code]  # each patient counted once: a patient's stays share a weight of 1
    out = {}
    for v in risks:
        diff = np.array(draws[v]) - np.array(draws[base])
        out[v] = {"auroc": auroc(y, *s[v], ones), "gain": auroc(y, *s[v], ones) - auroc(y, *s[base], ones),
                  "low": float(np.quantile(diff, 0.025)), "high": float(np.quantile(diff, 0.975)),
                  "gain_once": auroc(y, *s[v], once) - auroc(y, *s[base], once)}
    return out


def verdict(g: dict, cal: dict, cal_base: dict) -> str:
    worse = [n for n, k in (("O/E", "oe_ratio"), ("slope", "slope")) if abs(cal[k] - 1) > abs(cal_base[k] - 1) + CAL]
    if g["gain"] >= MARGIN and g["low"] > 0 and not worse:
        return "keep"
    why = [t for t, no in ((f"gain below {MARGIN}", g["gain"] < MARGIN), ("interval reaches 0", g["low"] <= 0), (f"worse {' and '.join(worse)}", bool(worse))) if no]
    return "do not keep (" + ", ".join(why) + ")"


def report(stays: pd.DataFrame, res: dict[str, pd.DataFrame], chosen: dict, n_boot: int, note: str) -> str:
    from omop_etl.challenger import heldout_report

    some = next(iter(res.values()))
    seen = some["n_before"].to_numpy() > 0
    yj = stays["y"].to_numpy()[some["row"]]
    if min(yj[seen].sum(), (1 - yj[seen]).sum()) < 30:
        raise SystemExit("fewer than 30 judged stays with a known earlier outcome of each kind. No report.")
    L = ["# Tuning from patients' outcomes: A (shared, monthly) and B (per patient)", "", note, "",
         f"Judged: {len(some):,} stays of {stays['person'].iloc[some['row']].nunique():,} patients, "
         f"{100 * yj.mean():.1f}% readmitted. {int(seen.sum()):,} of them have a known earlier outcome ({100 * yj[seen].mean():.1f}% readmitted).", "",
         f"Kept only with a gain of at least {MARGIN} AUROC over recalibration, a 95% interval above 0, and O/E and slope no more than {CAL} further from 1.", "",
         "## Decisions", ""]
    body: list[str] = []
    for kind, r in res.items():
        r = r.sort_values("row")
        y, person = stays["y"].to_numpy()[r["row"]], stays["person"].to_numpy()[r["row"]]
        has = r["n_before"].to_numpy() > 0
        body += ["", f"## {MODELS[kind]}", "", f"Strengths chosen before the judged year: A {chosen[kind]['a']:g}, B {chosen[kind]['b']:g}, B-near {chosen[kind]['bnear']:g}."]
        for title, m in (("All judged stays", np.ones(len(y), bool)), ("Stays with a known earlier outcome", has)):
            risks = {v: r[v].to_numpy()[m] for v in VERSIONS}
            g = gains(y[m], person[m], risks, "recal", n_boot)
            h = {v: heldout_report(y[m], p) for v, p in risks.items()}
            body += ["", f"**{title}**", "", "| Version | AUROC | Gain over recalibration (95% interval) | Gain, each patient once | O/E | Slope | Brier | PPV, top 10% |",
                     "| --- | --- | --- | --- | --- | --- | --- | --- |"]
            for v, label in VERSIONS.items():
                gain = "" if v == "recal" else f"{g[v]['gain']:+.4f} ({g[v]['low']:+.4f} to {g[v]['high']:+.4f})"
                once = "" if v == "recal" else f"{g[v]['gain_once']:+.4f}"
                body.append(f"| {label} | {g[v]['auroc']:.3f} | {gain} | {once} | {h[v]['oe_ratio']:.2f} | {h[v]['slope']:.2f} | {h[v]['brier']:.3f} | {h[v]['ppv_top10']:.3f} |")
            v = "a" if title.startswith("All") else "b"
            if kind in DECIDE:
                L.append(f"- **{VERSIONS[v]}, {MODELS[kind]}:** {verdict(g[v], h[v], h['recal'])}")
    L += ["- Everything else below is descriptive.", *body, "", "## The same patient in the shallow and the deep model", ""]
    frames = {k: r.sort_values("row").reset_index(drop=True) for k, r in res.items()}
    if {"xgboost", "tabm"} <= set(frames):
        a, b = frames["xgboost"], frames["tabm"]
        m = a["moved"].notna().to_numpy()
        for name, what in (("moved", "how far the patient moved in the model's space"), ("risk_change", "change in log odds"), ("pull", "pull of the last known outcome on the model")):
            L.append(f"- Rank correlation between XGBoost and TabM, {what}: {a.loc[m, name].corr(b.loc[m, name], method='spearman'):.2f}")
    L += ["", "Stays with a known earlier outcome, in three equal groups by how far the patient moved since then (recalibrated risks):", "",
          "| Model | Moved | Stays | Expected | Readmitted |", "| --- | --- | --- | --- | --- |"]
    for kind, r in frames.items():
        m = r["moved"].notna()
        third = pd.qcut(r.loc[m, "moved"].rank(method="first"), 3, labels=["least", "middle", "most"])
        for t, part in r[m].groupby(third, observed=True):
            L.append(f"| {MODELS[kind]} | {t} | {len(part):,} | {100 * part['recal'].mean():.1f}% | {100 * stays['y'].to_numpy()[part['row']].mean():.1f}% |")
    return "\n".join(L) + "\n"


def run(stays: pd.DataFrame, X: pd.DataFrame, out: Path, kinds, *, n_boot: int = 1000, seed: int = 42, limit_h: float = 1e9, note: str = "", **fit_kw) -> str:
    t0 = time.time()
    out.mkdir(parents=True, exist_ok=True)
    code = b"".join((Path(__file__).resolve().parent / n).read_bytes().replace(b"\r\n", b"\n") for n in ("tuning_core.py", "tune_test.py"))
    frozen = hashlib.sha256(code + pd.util.hash_pandas_object(X, index=False).to_numpy().tobytes() + pd.util.hash_pandas_object(stays, index=False).to_numpy().tobytes()
                            + json.dumps([seed, bool(fit_kw.get("quick"))]).encode()).hexdigest()[:12]
    mark = out / "frozen.txt"
    if mark.exists() and mark.read_text() != frozen:
        raise SystemExit("the folder holds results of other code, settings or data. Use a new folder.")
    mark.write_text(frozen)
    A = X.to_numpy("float64")
    people = np.random.default_rng(seed).permutation(int(stays["person"].max()) + 1) % GROUPS
    group = people[stays["person"].to_numpy()]
    y = stays["y"].to_numpy()
    res, chosen = {}, {}

    def stage(kind: str, name: str, *a, **k) -> pd.DataFrame:
        parts = []
        for g in range(GROUPS):
            f = out / f"{name}_{kind}_{g}.parquet"
            if not f.exists():
                if (time.time() - t0) / 3600 > limit_h:
                    raise SystemExit(f"STOPPED: more than {limit_h:g} hours. The same command goes on from here.")
                t = time.time()
                r = one_group(stays, A, group, g, kind, *a, seed=seed, **k, **fit_kw)
                tmp = f.with_suffix(".part")
                r.to_parquet(tmp)
                tmp.replace(f)
                print(f"{MODELS[kind]}, {name}, group {g + 1} of {GROUPS}: {(time.time() - t) / 60:.1f} minutes", flush=True)
            parts.append(pd.read_parquet(f))
        return pd.concat(parts, ignore_index=True)

    for kind in kinds:
        c = stage(kind, "choose", CHOOSE, JUDGE, LAMS, TAUS, TAUS, refit=False)
        yc, has = y[c["row"]], c["n_before"].to_numpy() > 0
        pick = {"a": min(LAMS, key=lambda v: core.loss(yc, c[f"a_{v}"].to_numpy()))}
        for b in ("b", "bnear"):
            pick[b] = min(TAUS, key=lambda v, b=b: core.loss(yc[has], c.loc[has, f"{b}_{v}"].to_numpy()))
        chosen[kind] = pick
        (out / f"chosen_{kind}.json").write_text(json.dumps(pick))
        print(f"{MODELS[kind]}: chosen A {pick['a']:g}, B {pick['b']:g}, B-near {pick['bnear']:g}", flush=True)
        r = stage(kind, "judge", JUDGE, CUTOFF, (pick["a"],), (pick["b"],), (pick["bnear"],), refit=True)
        res[kind] = r.rename(columns={f"a_{pick['a']}": "a", f"b_{pick['b']}": "b", f"bnear_{pick['bnear']}": "bnear"})
    return report(stays, res, chosen, n_boot, note)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--private", type=Path, required=True)
    ap.add_argument("--run-json", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--share", type=Path, required=True)
    ap.add_argument("--models", nargs="+", choices=list(MODELS), default=list(MODELS))
    ap.add_argument("--device", default="cpu")
    ap.add_argument("--threads", type=int, default=8)
    ap.add_argument("--limit-hours", type=float, default=6)
    a = ap.parse_args()
    stays, X = load(a.private, a.run_json)
    text = run(stays, X, a.out, a.models, limit_h=a.limit_hours, device=a.device, threads=a.threads,
               note="Exploratory, deep-models work only. Every qualifying stay before the cut-off; no held-out patient.")
    a.share.mkdir(parents=True, exist_ok=True)
    (a.share / "patient_tuning.md").write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
