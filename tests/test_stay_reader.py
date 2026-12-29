"""scripts/validation/stay_reader: groups, texts, rules, and the whole path with a tiny random language model."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "python"), str(ROOT / "scripts" / "validation" / "stay_reader"), str(ROOT / "scripts" / "validation" / "per_patient_agent"),
                str(Path(__file__).resolve().parent)]
pytest.importorskip("duckdb")
pytest.importorskip("pyarrow")
pytest.importorskip("sklearn")

import build_texts  # noqa: E402
import gate1  # noqa: E402
import reader_common as rc  # noqa: E402
from test_per_patient_agent import CUTOFF, study  # noqa: E402, F401


class Words:
    """A tokenizer with one token per word."""

    def encode(self, s, add_special_tokens=False):
        return [len(w) for w in s.split()]


@pytest.fixture(autouse=True)
def more_readmissions(monkeypatch):
    monkeypatch.setattr(build_texts, "OTHERS", 1)  # the made-up stays have too many readmissions for three others each


def _build(tmp, args):
    i = args.index("--scores-dir")
    build_texts.main([*args[:i], "--cutoff", CUTOFF, "--out", str(tmp / "reader")])
    return tmp / "reader"


def test_groups_follow_the_dates_and_outcomes_stay_out_of_the_texts(study, capsys):  # noqa: F811
    tmp, args, _, frame = study
    out = _build(tmp, args)
    fit, tune, check = (rc.read_jsonl(out / f) for f in ("fit/fit.jsonl", "texts/tune.jsonl", "texts/check.jsonl"))
    truth, meta = pd.read_parquet(out / "truth" / "truth.parquet"), json.loads((out / "truth" / "meta.json").read_text())
    assert set(tune[0]) == set(check[0]) == {"stay", "text"} and set(fit[0]) == {"stay", "text", "y"}
    d = pd.to_datetime(frame["admit_date"]).to_numpy()[truth["row"]]
    t = (truth["set"] == "tune").to_numpy()
    assert d[t].min() >= np.datetime64(meta["tune_from"]) and d[t].max() < np.datetime64(meta["check_from"]) <= d[~t].min()
    assert d.max() < np.datetime64(CUTOFF)  # no held-out stay
    before = pd.to_datetime(frame["admit_date"]) < CUTOFF
    assert sum(meta["n"].values()) == before.sum() and 0.80 < meta["n"]["fit"] / before.sum() < 0.90
    assert np.array_equal(truth["y"], frame["readmitted_30d"].to_numpy()[truth["row"]])
    y = {s["stay"]: s["y"] for s in fit}
    seeds = [json.loads((out / "fit" / f"seed_{s}.json").read_text()) for s in rc.SEEDS]
    ones = {s for s, v in y.items() if v}
    for s in seeds:
        assert ones < set(s) and len(s) == len(set(s)) == 2 * len(ones)
    assert set(seeds[0]) != set(seeds[1]) and set().union(*seeds) == set(y)
    text = "\n".join(s["text"] for s in fit + tune + check)
    assert not re.search(r"Hospital \d|Site [A-E]|\b20\d\d-\d\d|race|readmitted|mdc|drg", text, re.I)
    known = pd.read_csv(out / "share" / "inputs.csv")
    assert not known["input"].str.contains("race|mdc|drg", case=False).any() and known["known"].notna().all()
    assert "Hospital" not in capsys.readouterr().out
    with pytest.raises(SystemExit, match="not empty"):
        _build(tmp, args)


def test_an_id_may_repeat_between_sites_but_not_within_one(study):  # noqa: F811
    tmp, args, _, frame = study
    files = sorted(tmp.glob("features_*.parquet"))
    for f in files:
        d = pd.read_parquet(f)
        d.assign(person_id=range(len(d))).to_parquet(f)  # every site counts from 0
    assert len(files) > 1 and (_build(tmp, args) / "fit" / "fit.jsonl").exists()
    d.assign(person_id=[0, *range(len(d) - 1)]).to_parquet(files[-1])
    (tmp / "reader").rename(tmp / "first")
    with pytest.raises(SystemExit, match="more than one stay"):
        _build(tmp, args)


def test_shared_ids_are_told_apart_from_shared_people():
    sys.path.insert(0, str(ROOT / "scripts" / "validation"))
    from shared_person_ids import LIMIT, shared

    rng = np.random.default_rng(0)
    d = pd.DataFrame({"site_source": np.repeat(["a", "b", "c"], 4000), "person_id": np.tile(np.arange(4000), 3), "admit_date": pd.Timestamp("2020-01-01"),
                      "age_at_index": rng.integers(20, 90, 12000), "female": rng.integers(0, 2, 12000)})
    r = shared(d)
    assert r["pairs"] == 12000 and r["same"] < LIMIT and 0.01 < r["chance"] < 0.05
    b = (d["site_source"] == "b") & (d["person_id"] < 400)
    d.loc[b, ["age_at_index", "female"]] = d.loc[:399, ["age_at_index", "female"]].to_numpy()
    assert 0.02 < shared(d)["same"] < 0.05  # one pair in 30 is the same person


def test_diagnoses_are_marked_as_coded_late():
    late = [c for c in ("elix_chf", "ederri_elix_chf", "n_secondary_dx", "principal_dx_missing", "elix_total_conditions", "age_at_index", "lab_bun", "prior_ed_count")
            if build_texts.timing(c, set())[1] == "coded around discharge or later"]
    assert late == ["elix_chf", "ederri_elix_chf", "n_secondary_dx", "principal_dx_missing", "elix_total_conditions"]


def test_wrong_number_of_stays_is_refused(study):  # noqa: F811
    tmp, args, _, _ = study
    with pytest.raises(SystemExit, match="Nothing was written"):
        build_texts.main([*args[:args.index("--scores-dir")], "--cutoff", CUTOFF, "--out", str(tmp / "r2"), "--expect", "1", "2"])
    assert not (tmp / "r2").exists()


def test_long_stays_lose_their_oldest_days_first():
    text = "Age: 70\n" + "\n".join(f"Day {d}: drugs started: a b c d" for d in range(1, 9))
    fixed = len(Words().encode(rc.HEAD)) + len(Words().encode(rc.TAIL))
    full, cut = rc.encode(Words(), text)
    assert cut == 0 and len(full) == fixed + 2 + 8 * 8
    ids, cut = rc.encode(Words(), text, fixed + 20)
    assert cut == 1 and len(ids) == fixed + 2 + 2 * 8  # the last two days stay
    ids, cut = rc.encode(Words(), "x " * 100, fixed + 20)
    assert cut == 2 and len(ids) == fixed + 20 and ids[-3:] == Words().encode(rc.TAIL)[-3:]


def test_batches_hold_every_stay_once_within_the_budget():
    n = np.random.default_rng(0).integers(10, 400, 700)
    for rng in (None, np.random.default_rng(1)):
        b = rc.batches(n, 1000, rng)
        assert sorted(np.concatenate(b)) == list(range(700)) and all(len(i) * n[i].max() <= 1000 for i in b)


def test_names_of_the_results():
    assert [gate1.name_result(*x) for x in ((0.001, 0.01), (-0.02, -0.001), (-0.009, 0.004), (-0.02, 0.004))] == ["BETTER", "WORSE", "TIE", "UNCLEAR"]
    assert [gate1.passes(*x) for x in ((0.003, 0.0001), (0.004, -0.001), (0.004, 0.0), (0.002, 0.001))] == [True, False, False, False]


def _fake_scores(tmp, good):
    """Truth, comparison models and scores for made-up stays, with frozen settings; ``good`` is the strength of the reader."""
    rng = np.random.default_rng(5)
    t, s = tmp / "truth", tmp / "scores"
    t.mkdir()
    s.mkdir()
    rows = [{"stay": f"{g[0]}{k:06d}", "set": g, "row": k, "y": int(rng.random() < 0.15)} for g in ("tune", "check") for k in range(6000)]
    truth = pd.DataFrame(rows)
    truth.to_parquet(t / "truth.parquet")
    (t / "meta.json").write_text(json.dumps({"prompt_sha256": rc.prompt_hash(), "inputs_sha256": "x"}))
    y = truth["y"].to_numpy()
    c = truth[["stay", "set", "y"]].copy()
    for m in ("champion", "xgboost", "equal_mean"):
        c[f"p_{m}"] = rc.expit(-2 + 0.8 * y + rng.normal(size=len(y)))
    c.to_parquet(t / "comparators.parquet")
    for g in ("tune", "check"):
        k = (truth["set"] == g).to_numpy()
        for seed in rc.SEEDS:
            for p in range(1, rc.POINTS + 1):
                strength = good if p == 3 else 0.2
                z = 1 + 2 * (strength * y[k] + rng.normal(size=k.sum()))
                (s / f"{g}_seed_{seed}_point_{p}.jsonl").write_text("\n".join(json.dumps({"stay": a, "z": b}) for a, b in zip(truth["stay"][k], z)))
    for seed in rc.SEEDS:
        for p in range(1, rc.POINTS + 1):
            f = tmp / "ad" / f"seed_{seed}" / f"point_{p}"
            f.mkdir(parents=True)
            (f / "done.json").write_text(json.dumps({"prompt_sha256": rc.prompt_hash(), "code_sha256": rc.code_hash()}))
    (tmp / "model").mkdir()
    (tmp / "model" / "config.json").write_text("{}")
    return ["--truth", str(t), "--scores", str(s)]


@pytest.mark.parametrize("good, code, word", [(1.3, 0, "PASSED"), (0.3, 3, "NOT PASSED")])
def test_rules_on_known_scores(tmp_path, capsys, good, code, word):
    base = _fake_scores(tmp_path, good)
    assert gate1.main(["first", *base]) == code
    gate1.main(["freeze", *base, "--model", str(tmp_path / "model"), "--adapters", str(tmp_path / "ad")])
    fz = json.loads((tmp_path / "scores" / "frozen.json").read_text())
    if good > 1:
        assert [v["point"] for v in fz["seeds"].values()] == [3, 3, 3]
    with pytest.raises(SystemExit, match="frozen before"):
        gate1.main(["freeze", *base, "--model", str(tmp_path / "model"), "--adapters", str(tmp_path / "ad")])
    judge = ["judge", *base, "--out", str(tmp_path / "s.md"), "--n-boot", "100"]
    gate1.main(judge)
    s = (tmp_path / "s.md").read_text()
    assert f"Gate 1: {word}." in s and "c000" not in s
    row = next(x for x in s.splitlines() if x.startswith("| Stay reader, mean"))
    y = pd.read_parquet(tmp_path / "truth" / "truth.parquet").groupby("set")["y"].mean()
    # O/E after the correction of each seed: right on Tune, so on Check it is the ratio of the two readmission rates
    assert float(row.split("|")[6]) == pytest.approx(y["check"] / y["tune"], abs=0.05)
    with pytest.raises(SystemExit, match="judged once"):
        gate1.main(judge)


def test_changed_prompt_is_not_judged(tmp_path, monkeypatch):
    base = _fake_scores(tmp_path, 1.3)
    gate1.main(["freeze", *base, "--model", str(tmp_path / "model"), "--adapters", str(tmp_path / "ad")])
    monkeypatch.setattr(rc, "TAIL", "another question")
    with pytest.raises(SystemExit, match="not the frozen one"):
        gate1.main(["judge", *base, "--out", str(tmp_path / "s.md")])
    assert not (tmp_path / "scores" / "judged.json").exists()


@pytest.fixture()
def tiny(study):  # noqa: F811
    """A two-layer model of the same family with random weights, and a tokenizer made from the texts."""
    torch = pytest.importorskip("torch")
    pytest.importorskip("peft")
    tf = pytest.importorskip("transformers")
    tk = pytest.importorskip("tokenizers")
    tmp, args, _, _ = study
    out = _build(tmp, args)
    # a signal that a tiny model can learn
    rows = rc.read_jsonl(out / "fit" / "fit.jsonl")
    for r in rows:
        r["text"] = ("alpha " if r["y"] else "beta ") * 6 + r["text"][:150]
    (out / "fit" / "fit.jsonl").write_text("\n".join(map(json.dumps, rows)))
    truth = pd.read_parquet(out / "truth" / "truth.parquet").set_index("stay")["y"]
    for g in ("tune", "check"):
        t = rc.read_jsonl(out / "texts" / f"{g}.jsonl")
        for r in t:
            r["text"] = ("alpha " if truth[r["stay"]] else "beta ") * 6 + r["text"][:150]
        (out / "texts" / f"{g}.jsonl").write_text("\n".join(map(json.dumps, t)))
    t = tk.Tokenizer(tk.models.BPE())
    t.pre_tokenizer = tk.pre_tokenizers.ByteLevel(add_prefix_space=False)
    t.decoder = tk.decoders.ByteLevel()
    t.train_from_iterator([rc.HEAD + r["text"] + rc.TAIL + a for r in rows[:200] for a in rc.ANSWERS] * 2,
                          tk.trainers.BpeTrainer(vocab_size=600, special_tokens=["<pad>"], initial_alphabet=tk.pre_tokenizers.ByteLevel.alphabet()))
    tf.PreTrainedTokenizerFast(tokenizer_object=t, pad_token="<pad>").save_pretrained(tmp / "model")
    torch.manual_seed(0)
    cfg = tf.Qwen3Config(vocab_size=600, hidden_size=48, intermediate_size=96, num_hidden_layers=2, num_attention_heads=4, num_key_value_heads=2, head_dim=12)
    tf.Qwen3ForCausalLM(cfg).save_pretrained(tmp / "model")
    return tmp, out


def test_padding_does_not_change_a_score(tiny):
    import torch
    import train

    tmp, out = tiny
    tok, model = train.load_base(str(tmp / "model"), "cpu")
    ids = [rc.encode(tok, s["text"][:n])[0] for s, n in zip(rc.read_jsonl(out / "texts" / "tune.jsonl", 3), (40, 90, 150))]
    w = rc.answer_ids(tok)
    with torch.no_grad():
        together = train.yes_no_logits(model.eval(), ids, w, 0, "cpu")
        alone = torch.cat([train.yes_no_logits(model, [i], w, 0, "cpu") for i in ids])
        direct = torch.stack([model(torch.tensor([i])).logits[0, -1, list(w)] for i in ids])
    assert torch.allclose(together, alone, atol=1e-4) and torch.allclose(alone, direct, atol=1e-4)


def test_whole_path_with_a_tiny_model(tiny, monkeypatch, capsys):
    import score
    import train

    monkeypatch.setattr(train, "LR", 1e-2)
    tmp, out = tiny
    m = ["--model", str(tmp / "model"), "--device", "cpu"]
    fit = [*m, "--fit", str(out / "fit"), "--batch-tokens", "4000"]
    train.main([*fit, "--seed", "42", "--out", str(tmp / "smoke"), "--smoke", "40"])
    assert "SMOKE" in capsys.readouterr().out and not (tmp / "smoke").exists()
    for s in rc.SEEDS:
        train.main([*fit, "--seed", str(s), "--out", str(tmp / "ad")])
    # a restart after point 2 ends in the same adapter
    from safetensors.torch import load_file

    ref = load_file(tmp / "ad" / "seed_42" / "point_4" / "adapter_model.safetensors")
    from peft import PeftModel

    keep = PeftModel.save_pretrained

    def break_at_3(self, folder, *x, **k):
        if str(folder).endswith("point_3"):
            raise KeyboardInterrupt
        return keep(self, folder, *x, **k)

    with monkeypatch.context() as c, pytest.raises(KeyboardInterrupt):
        c.setattr(PeftModel, "save_pretrained", break_at_3)
        train.main([*fit, "--seed", "42", "--out", str(tmp / "ad2")])
    train.main([*fit, "--seed", "42", "--out", str(tmp / "ad2")])
    again = load_file(tmp / "ad2" / "seed_42" / "point_4" / "adapter_model.safetensors")
    assert "goes on after saved point 2" in capsys.readouterr().out
    assert all(np.allclose(ref[k].numpy(), again[k].numpy(), atol=1e-5) for k in ref)
    train.main([*fit, "--seed", "42", "--out", str(tmp / "ad")])
    assert "finished" in capsys.readouterr().out and any(v.abs().sum() > 0 for k, v in ref.items() if "lora_B" in k)
    sc = [*m, "--texts", str(out / "texts"), "--out", str(tmp / "sc")]
    ad = ["--adapters", str(tmp / "ad")]
    for s in rc.SEEDS:
        for p in range(1, 5):
            assert score.main([*sc, *ad, "--set", "tune", "--seed", str(s), "--point", str(p)]) == 0
    score.main([*sc, "--set", "tune"])
    with pytest.raises(SystemExit):
        score.main([*sc, *ad, "--set", "check", "--seed", "42"])  # nothing is frozen
    truth = pd.read_parquet(out / "truth" / "truth.parquet")
    rng = np.random.default_rng(0)
    truth.assign(**{f"p_{c}": rc.expit(-2 + truth["y"] + rng.normal(size=len(truth))) for c in ("champion", "xgboost", "equal_mean")}).to_parquet(out / "truth" / "comparators.parquet")
    base = ["--truth", str(out / "truth"), "--scores", str(tmp / "sc")]
    assert gate1.main(["first", *base]) == 0
    gate1.main(["freeze", *base, "--model", str(tmp / "model"), "--adapters", str(tmp / "ad")])
    f = ["--set", "check", "--frozen", str(tmp / "sc" / "frozen.json")]
    for s in rc.SEEDS:
        score.main([*sc, *ad, *f, "--seed", str(s)])
    gate1.main(["judge", *base, "--out", str(tmp / "s.md"), "--n-boot", "50"])
    text = (tmp / "s.md").read_text()
    assert "Gate 1: PASSED" in text and "Effect of the fine-tuning" in text
    assert "alpha" not in capsys.readouterr().out
    # another adapter in the frozen place is refused
    p = json.loads((tmp / "sc" / "frozen.json").read_text())["seeds"]["43"]["point"]
    (tmp / "ad" / "seed_43" / f"point_{p}" / "adapter_config.json").write_text("{}")
    with pytest.raises(SystemExit, match="adapter is not"):
        score.main([*sc[:-1], str(tmp / "sc2"), *ad, *f, "--seed", "43"])


def test_comparison_models_use_the_fit_group_only(study):  # noqa: F811
    pytest.importorskip("torch")
    pytest.importorskip("xgboost")
    import compare

    tmp, args, _, _ = study
    out = _build(tmp, args)
    (tmp / "bench.json").write_text(json.dumps({"selected": {"XGBoost": {"best_by_f1": "300 trees, lr 0.1, depth 4"}}}))
    (tmp / "tune.json").write_text(json.dumps({"best": {}}))
    shared = args[:args.index("--procedure-groups")] + ["--tokens", args[args.index("--tokens") + 1]]
    before = pd.read_parquet(out / "truth" / "truth.parquet").sort_values("row")
    assert compare.main([*shared, "--benchmark", str(tmp / "bench.json"), "--tabm-tune", str(tmp / "tune.json"), "--seq-tune", str(tmp / "tune.json"), "--truth", str(out / "truth"),
                         "--seeds", "42", "--epochs", "1", "--device", "cpu", "--out", str(tmp / "cmp")]) == 0
    c = pd.read_parquet(tmp / "cmp" / "comparators.parquet")
    assert c["stay"].tolist() == before["stay"].tolist() and c["y"].tolist() == before["y"].tolist()
    p = c[["p_champion", "p_xgboost", "p_tabm", "p_seq", "p_equal_mean"]]
    assert p.notna().all().all() and ((p > 0) & (p < 1)).all().all()
    assert np.allclose(c["p_equal_mean"], c[["p_xgboost", "p_tabm", "p_seq"]].mean(axis=1))


FAKE_DOCKER = '''#!{py}
"""docker run for the test: runs the script on this machine, with the container's paths replaced by the mounted folders."""
import subprocess, sys
a, m = sys.argv[1:], {{}}
assert a[0] == "run" and a[a.index("--network") + 1] == "none"
for i, x in enumerate(a):
    if x == "-v":
        host, box = a[i + 1].split(":")[:2]
        m[box] = host
k = next(i for i, x in enumerate(a) if x.startswith("/code/"))
def real(x):
    root = "/" + x.split("/")[1] if x.startswith("/") else ""
    if root and root not in m:
        sys.exit(f"{{x}} is not mounted")
    return m[root] + x[len(root):] if root else x
extra = [] if a[k].endswith("gate1.py") else ["--device", "cpu"]
sys.exit(subprocess.run([sys.executable, *map(real, a[k:]), *extra]).returncode)
'''


@pytest.mark.skipif(sys.platform == "win32", reason="the runner is for Linux")
def test_the_runner_stops_by_its_rules_and_goes_on(tiny):
    tmp, out = tiny
    w = tmp / "work"
    w.mkdir()
    out.rename(w / "reader")
    bin_ = tmp / "bin"
    bin_.mkdir()
    (bin_ / "docker").write_text(FAKE_DOCKER.format(py=sys.executable))
    (bin_ / "docker").chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}", "WORK": str(w), "CODE": str(ROOT), "MODEL": str(tmp / "model"), "IMAGE": "x", "STUDY": "y"}
    run = lambda **k: subprocess.run(["bash", str(ROOT / "scripts/validation/stay_reader/run_to_gate1.sh")], env={**env, **k}).returncode  # noqa: E731
    status = lambda: (w / "status.txt").read_text()  # noqa: E731
    assert run() == 1 and "comparators.parquet is missing" in status()
    truth = pd.read_parquet(w / "reader" / "truth" / "truth.parquet")
    truth = truth.assign(**{f"p_{c}": truth["y"] * 0.8 + 0.1 for c in ("champion", "xgboost", "equal_mean")})
    truth.to_parquet(w / "reader" / "truth" / "comparators.parquet")  # comparison models that are always right
    assert run(LIMIT_H="-1") == 3 and "STOPPED: more than -1 hours" in status() and not any((w / "adapters").iterdir())
    assert run() == 3 and "STOPPED: first" in status() and not (w / "adapters" / "seed_43").exists()
    truth.assign(**{f"p_{c}": 0.9 - 0.8 * truth["y"] for c in ("champion", "xgboost", "equal_mean")}).to_parquet(w / "reader" / "truth" / "comparators.parquet")
    rc_ = run()
    assert rc_ in (0, 1)  # a random tiny model may rank Tune the wrong way round, which freeze refuses
    if rc_ == 0:
        assert "Gate 1" in (w / "share" / "stay_reader_gate1.md").read_text() and run() == 0 and "judged before" in status()
