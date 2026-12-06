"""0.40.0: intra-stay token tables across sites (shared vocabulary, alignment to the study frame) and deep arm B end to end."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "python"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
duckdb = pytest.importorskip("duckdb")
pytest.importorskip("pyarrow")
pytest.importorskip("sklearn")

from omop_etl import intra_stay as ist  # noqa: E402


def _site(db_dir: Path, parq_dir: Path, name: str, labs: dict[int, int], n: int = 40, seed: int = 0):
    """A tiny OMOP database and its features parquet: stay i of person i, admitted on 2020-01-0x, 3 days long."""
    rng = np.random.default_rng(seed)
    persons = np.arange(1, n + 1) + (1000 if name == "B" else 0)
    admit = pd.Timestamp("2020-01-01") + pd.to_timedelta(rng.integers(0, 5, n), unit="D")
    feat = pd.DataFrame({"person_id": persons, "visit_occurrence_id": persons * 10, "site_source": f"src_{name}", "site_anon": f"Site {name}",
                         "admit_date": admit, "discharge_date": admit + pd.Timedelta(days=3), "readmitted_30d": (rng.random(n) < 0.3).astype(int),
                         "age": rng.normal(65, 10, n)})
    feat.to_parquet(parq_dir / f"features_{name}.parquet")
    meas = [(int(p), cid, (a + pd.Timedelta(days=1)).date(), float(v), 0.0, 5.0) for p, a in zip(persons, admit) for cid, v in labs.items()]
    meas += [(int(persons[0]), 3000, (admit[0] + pd.Timedelta(days=30)).date(), 99.0, 0.0, 5.0)]  # a month after discharge: must not appear
    con = duckdb.connect(str(db_dir / f"omop_{name}.duckdb"))
    con.execute("CREATE TABLE measurement(person_id BIGINT, measurement_concept_id BIGINT, measurement_date DATE, value_as_number DOUBLE, "
                "range_low DOUBLE, range_high DOUBLE)")
    con.executemany("INSERT INTO measurement VALUES (?,?,?,?,?,?)", meas)
    con.execute("CREATE TABLE drug_exposure(person_id BIGINT, drug_concept_id BIGINT, drug_exposure_start_date DATE)")
    con.executemany("INSERT INTO drug_exposure VALUES (?,?,?)", [(int(p), 500 + (1 if name == "B" else 0), a.date()) for p, a in zip(persons, admit)])
    con.execute("CREATE TABLE procedure_occurrence(person_id BIGINT, procedure_concept_id BIGINT, procedure_date DATE)")
    con.close()
    return feat


@pytest.fixture()
def study(tmp_path):
    db, priv = tmp_path / "db", tmp_path / "priv"
    db.mkdir(); priv.mkdir()
    a = _site(db, priv, "A", {3000: 9, 3001: 1})   # lab 3000 high (range 0-5), 3001 normal
    b = _site(db, priv, "B", {3000: 2, 3002: 7}, seed=1)
    return db, priv, pd.concat([a, b], ignore_index=True)


def test_extract_shares_one_vocabulary_and_stays_inside_the_stay(study):
    db, priv, frame = study
    t = ist.extract_stay_tokens(db, priv, ["A", "B"], max_days=6, max_tokens_per_day=8)
    assert t["tokens"].shape == (len(frame), 6, 8) and len(t["keys"]) == len(frame)
    names = list(t["tokenizer"].concept_list)
    assert "3000 - lab:H" in names and "3000 - lab:N" in names and "500 - drug" in names and "501 - drug" in names  # both sites' tokens
    used = (t["tokens"] != 3).any(axis=2)
    assert not used[:, 4:].any()                      # nothing after the 3-day stay (days 0..3)
    assert not any("99" in n for n in names)          # the post-discharge value is not tokenised
    # the same concept carries the same id at both sites
    ids = t["tokenizer"].concept_map
    a_rows = t["tokens"][: 40]
    assert (a_rows == ids["3000 - lab:H"]).any() and not (t["tokens"][40:] == ids["3000 - lab:H"]).any()
    assert t["n_events_share"] == 1.0


def test_limit_and_errors(study, tmp_path):
    db, priv, _ = study
    assert len(ist.extract_stay_tokens(db, priv, ["A"], limit=5)["tokens"]) == 5
    with pytest.raises(ist.StayTokenError, match="not found"):
        ist.extract_stay_tokens(db, priv, ["Z"])
    with pytest.raises(ist.StayTokenError, match="no sites"):
        ist.extract_stay_tokens(db, priv, [])


def test_save_load_align(study, tmp_path):
    db, priv, frame = study
    t = ist.extract_stay_tokens(db, priv, ["A", "B"], max_days=6, max_tokens_per_day=8)
    man = ist.save_stay_tokens(tmp_path / "out", t)
    assert man["vocab_size"] == len(t["tokenizer"].concept_list) and len(man["sha256"]) == 64
    loaded = ist.load_stay_tokens(tmp_path / "out")
    shuffled = frame.sample(frac=1.0, random_state=0).reset_index(drop=True)
    tok, missing = ist.align_stay_tokens(shuffled, loaded)
    assert missing == 0.0 and tok.shape == (len(frame), 6, 8)
    back = pd.Series(range(len(loaded["keys"])), index=pd.MultiIndex.from_frame(loaded["keys"]))
    for i in (0, 7, 41):
        r = shuffled.iloc[i]
        np.testing.assert_array_equal(tok[i], loaded["tokens"][back[(r["site_source"], r["visit_occurrence_id"])]])
    extra = pd.concat([frame, frame.head(1).assign(visit_occurrence_id=-5)], ignore_index=True)   # one unknown stay: padded
    tok2, miss2 = ist.align_stay_tokens(extra, loaded, max_missing_share=0.05)
    assert (tok2[-1] == 3).all() and 0 < miss2 < 0.05
    with pytest.raises(ist.StayTokenError, match="not in the token table"):
        ist.align_stay_tokens(extra, loaded, max_missing_share=0.0)
    with pytest.raises(ist.StayTokenError, match="duplicate"):
        ist.align_stay_tokens(frame, {"keys": pd.concat([loaded["keys"], loaded["keys"].head(1)], ignore_index=True),
                                      "tokens": np.concatenate([loaded["tokens"], loaded["tokens"][:1]])})


def test_extract_script_runs(study, tmp_path, capsys):
    db, priv, _ = study
    import extract_intra_stay

    rc = extract_intra_stay.main(["--db-dir", str(db), "--sites", "A", "B", "--private-dir", str(priv), "--out-dir", str(tmp_path / "o"),
                                  "--max-days", "5", "--limit", "10"])
    assert rc == 0 and (tmp_path / "o" / "intra_stay_tokens.npz").is_file()
    assert "20 stays" in capsys.readouterr().out
    assert json.loads((tmp_path / "o" / "intra_stay_vocabulary.json").read_text())["vocab_size"] > 5
