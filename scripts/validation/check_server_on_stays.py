#!/usr/bin/env python3
"""Checks the model server on held-out stays of a finished refit: every registered model of the run must answer with the risk that the run itself computed
for the same stay. Prints totals only (no stay, no site, no risk).

    python check_server_on_stays.py --registry REG --run-label LABEL --scores OUT --private-dir RUN --run-json RUN_JSON --extra ENC PROC \\
        --tokens TOKENS --history HISTORY [--daily-values VALUES] [--db-map FILE.json] [--faults NEW_PRIVATE_FOLDER] --n 20

--scores is the refit's OUT folder (<stage>/<name>_heldout_scores.parquet). Without --db-map the daily events, earlier visits and daily values come from the
run's own extraction folders. With it, a private JSON file {"<site_source>": "<path of its OMOP DuckDB file>"}, they are read from the databases (opened
read-only).

--faults also checks on one stay that the server fails the right way: a stay without an input group gets "missing_inputs" from the models that use the group
and the same risk as before from the others, a request with a wrong token is refused, and a damaged model file fails alone. For the last one the registry is
copied to NEW_PRIVATE_FOLDER and one file of the copy is changed. The registry itself is only read."""

import argparse
import json
import secrets
import shutil
import sys
import tempfile
import threading
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "python"))
from omop_etl import model_server as S  # noqa: E402
from omop_etl import registry as R  # noqa: E402
from omop_etl.challenger import load_study_frame  # noqa: E402
from omop_etl.study_report import prepare_model_matrix  # noqa: E402


def plain(row):
    return {str(k): None if pd.isna(v) else float(v) for k, v in row.items()}


def words(folder, name):
    return json.loads((Path(folder) / name).read_text(encoding="utf-8"))["tokens"]


def rows_of(z):
    return {(str(s), int(v)): i for i, (s, v) in enumerate(zip(z["site_source"], z["visit_occurrence_id"]))}


def running(registry, folder, token):
    """A server on a free port of this computer."""
    server = S.make_server(S.ModelService(registry, log=Path(folder) / "totals.log"), token)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def faults(registry, folder, stay, ids):
    """The lines and whether every fault was answered the right way."""
    token, lines, good = secrets.token_urlsafe(32), [], True

    def ask(server, one, key=token):
        got = S.score_patient(one, port=server.server_port, token=key, models=ids, allow_research=True)
        return {m["model_id"]: m for m in got["models"]}

    def note(ok, text):
        nonlocal good
        good = good and ok
        lines.append(f"{'ok' if ok else 'WRONG'}: {text}")

    def same(a, b):
        return a["status"] == b["status"] == "ok" and abs(a["risk"] - b["risk"]) <= 1e-9

    Path(folder).mkdir(parents=True)
    server = running(registry, folder, token)
    try:
        whole = ask(server, stay)
        note(all(m["status"] == "ok" for m in whole.values()), f"the whole stay: {sum(m['status'] == 'ok' for m in whole.values())} of {len(ids)} models answer")
        for g in [g for g in stay if any(g in m["inputs_used"] for m in whole.values())]:
            got = ask(server, {k: v for k, v in stay.items() if k != g})
            users = [k for k in ids if g in whole[k]["inputs_used"]]
            right = all(got[k]["status"] == "missing_inputs" and got[k]["risk"] is None if k in users else same(got[k], whole[k]) for k in ids)
            note(right, f"without {g}: {len(users)} models use it and answer missing_inputs, {len(ids) - len(users)} answer as before")
        try:
            ask(server, stay, secrets.token_urlsafe(32))
            note(False, "a wrong token was accepted")
        except S.ModelServerError as exc:
            note(exc.status == 401, "a wrong token is refused")
    finally:
        server.shutdown()
        server.server_close()
    copy = Path(folder) / "registry"
    shutil.copytree(registry, copy)
    hurt = sorted(ids)[0]
    file = max((f for f in (copy / R.load_registry(copy)["models"][hurt]["path"]).rglob("*") if f.is_file() and f.name != "manifest.json"), key=lambda f: f.stat().st_size)
    raw = bytearray(file.read_bytes())
    raw[len(raw) // 2] ^= 1
    file.write_bytes(raw)
    server = running(copy, folder, token)
    try:
        got = ask(server, stay)
        note(got[hurt]["status"] == "failed" and got[hurt]["risk"] is None and all(same(got[k], whole[k]) for k in ids if k != hurt),
             f"one damaged file: its model fails without a risk, {len(ids) - 1} answer as before")
    finally:
        server.shutdown()
        server.server_close()
    return lines, good


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    for k in ("registry", "run-label", "scores", "private-dir", "run-json", "tokens", "history"):
        p.add_argument(f"--{k}", required=True)
    p.add_argument("--extra", nargs="+", required=True)
    p.add_argument("--daily-values", help="folder written by extract_daily_values.py: needed when a model of the run reads them")
    p.add_argument("--db-map")
    p.add_argument("--faults", metavar="NEW_PRIVATE_FOLDER")
    p.add_argument("--cutoff", default="2021-08-01")
    p.add_argument("--n", type=int, default=20)
    p.add_argument("--tolerance", type=float, default=1e-5)
    a = p.parse_args(argv)
    if a.faults and Path(a.faults).exists():
        p.error("--faults needs a new folder")

    df = load_study_frame(a.private_dir, a.run_json, extra_features=a.extra)
    extra = list(df.attrs["extra_columns"])
    X, _ = prepare_model_matrix(df.drop(columns=extra))
    held = np.flatnonzero((pd.to_datetime(df["admit_date"]) >= pd.Timestamp(a.cutoff)).to_numpy())
    pick = np.random.default_rng(540).choice(held, size=min(a.n, len(held)), replace=False)

    mine = [k for k, r in R.load_registry(a.registry)["models"].items() if S.labels_of(r)["run"] == a.run_label]
    want = {}
    for k in mine:  # <label>-<stage>-<name>
        stage, name = k[len(a.run_label) + 1:].split("-", 1)
        folder = Path(a.scores) / (stage if stage != "federated" or (Path(a.scores) / stage / f"{name}_heldout_scores.parquet").exists() else "federated_judged")
        sc = pd.read_parquet(folder / f"{name}_heldout_scores.parquet")
        want[k] = dict(zip(zip(sc["site_anon"].astype(str), sc["visit_occurrence_id"].astype("int64")), sc["p_challenger"]))

    dbs = json.loads(Path(a.db_map).read_text(encoding="utf-8")) if a.db_map else None
    if not dbs:
        T, H = np.load(Path(a.tokens) / "intra_stay_tokens.npz"), np.load(Path(a.history) / "history_tokens.npz")
        tw, hw = words(a.tokens, "intra_stay_vocabulary.json"), words(a.history, "history_vocabulary.json")
        ti, hi, tt, ht, hd = rows_of(T), rows_of(H), T["tokens"], H["tokens"], H["days_before"]
        if a.daily_values:
            V = np.load(Path(a.daily_values) / "daily_values.npz")
            vi, vv, vc = rows_of(V), V["values"], [str(int(c)) for c in V["concepts"]]

    token = secrets.token_urlsafe(32)
    with tempfile.TemporaryDirectory() as tmp:
        server = running(a.registry, tmp, token)
        ok, worst, over, why, ms = {k: 0 for k in mine}, {k: 0.0 for k in mine}, {k: 0 for k in mine}, {}, {k: [] for k in mine}
        for i in pick:
            r = df.iloc[i]
            src, visit = str(r["site_source"]), int(r["visit_occurrence_id"])
            feats, enc = X.iloc[i], plain(r[extra])
            if dbs:
                import duckdb

                con = duckdb.connect(dbs[src], read_only=True)
                try:
                    stay = S.build_stay(con, person_id=int(r["person_id"]), admit_date=r["admit_date"], discharge_date=r["discharge_date"], features=feats,
                                        encounter_fields=enc, site=str(r["site_anon"]))
                finally:
                    con.close()
            else:
                t, h, d = tt[ti[src, visit]], ht[hi[src, visit]], hd[hi[src, visit]]
                stay = {"features": plain(feats), "encounter_fields": enc, "site": str(r["site_anon"]),
                        "daily_events": [[tw[w] for w in day if w != 3] for day in t],
                        "earlier_visits": [{"days_before": max(0, int(b)), "events": [hw[w] for w in v if w != 3]} for v, b in zip(h, d) if (v != 3).any()]}
                if a.daily_values:
                    stay["daily_values"] = [{c: float(x) for c, x in zip(vc, day) if not np.isnan(x)} for day in vv[vi[src, visit]]]
            answer = S.score_patient(stay, port=server.server_port, token=token, models=mine, allow_research=True)
            for m in answer["models"]:
                k = m["model_id"]
                if m["status"] != "ok":
                    why[k, m["status"]] = why.get((k, m["status"]), 0) + 1
                    continue
                gap = abs(m["risk"] - float(want[k][str(r["site_anon"]), visit]))
                ok[k] += 1
                worst[k] = max(worst[k], gap)
                over[k] += gap > a.tolerance
                ms[k].append(m["ms"])
        server.shutdown()
        server.server_close()

    print(f"{len(pick)} stays, {len(mine)} models of run {a.run_label}; events from {'the databases' if dbs else 'the run'}")
    print("model | answered | stays off by more than the tolerance | largest difference | median ms")
    for k in sorted(mine):
        print(f"{k} | {ok[k]} | {over[k]} | {worst[k]:.1e} | {np.median(ms[k]) if ms[k] else float('nan'):.0f}")
    for (k, s), n in sorted(why.items()):
        print(f"not scored: {k}: {s} ({n})")
    good = bool(mine) and not why and not any(over.values()) and all(ok[k] == len(pick) for k in mine)
    if a.faults and mine and len(pick):
        lines, right = faults(a.registry, a.faults, stay, sorted(mine))
        print("\n".join(lines))
        good = good and right
    print("PASS" if good else "NOT EQUAL: see above")
    return 0 if good else 1


if __name__ == "__main__":
    raise SystemExit(main())
